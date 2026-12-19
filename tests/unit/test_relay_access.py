import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from stroma import Event, Keys, RelayAuthenticationError, RelayAuthorizationError

from acorn.acorn import Acorn
from acorn import acorn as module
from acorn.relay_access import auth_relays, options, pool, ScopedPool
from acorn.record_copy import inventory


def wallet(relay='wss://home.example', **kwargs):
    return Acorn(nsec=Keys().private_key_bech32(), home_relay=relay,
                 relays=[relay], **kwargs)


def test_opt_in_policy_and_normalization(monkeypatch):
    monkeypatch.delenv('ACORN_RELAY_AUTH_RELAYS', raising=False)
    w = wallet()
    assert options(w, w.home_relay)['require_auth'] is False
    monkeypatch.setenv('ACORN_RELAY_AUTH_RELAYS', 'wss://HOME.example:443/')
    w = wallet()
    assert options(w, w.home_relay)['require_auth']
    assert options(w, 'wss://other.example') == {}
    assert options(w, 'wss://home.example.evil') == {}
    assert options(w, 'ws://home.example') == {}
    assert options(w, 'wss://home.example/private') == {}
    assert options(wallet(relay_auth_relays=[]), w.home_relay)['require_auth'] is False
    assert options(wallet(relay_auth_relays=[], auto_home_relay_auth=False), w.home_relay) == {}
    assert auth_relays('["wss://home.example/"]') == frozenset(['wss://home.example'])


@pytest.mark.parametrize('value', [['https://home.example'], ['wss://u:p@home.example'],
                                  ['wss://home.example/#x'], ['wss://home.example/?token=x'],
                                  [None], 12])
def test_invalid_policy_fails_closed(value):
    with pytest.raises(ValueError):
        auth_relays(value)


@pytest.mark.asyncio
async def test_mixed_routes_never_authenticate_public_relay():
    w = wallet(relay_auth_relays=['wss://home.example'])
    calls = []
    class Pool:
        def __init__(self, routes, **kw):
            calls.append((routes, kw))
        async def query(self, filters, **kw): return []
        def end(self): pass
    async with pool(w, [w.home_relay, 'wss://external.example'], Pool) as p:
        assert isinstance(p, ScopedPool)
        assert await p.query({}) == []
    assert calls[0][0] == [w.home_relay]
    assert await calls[0][1]['signer'].get_public_key() == w.pubkey_hex
    assert calls[1] == (['wss://external.example'], {})


def test_home_optional_external_required_and_public_are_separate():
    w = wallet(relay_auth_relays=['wss://approved.example'])
    calls = []
    def factory(routes, **kwargs):
        calls.append((routes, kwargs))
        return object()
    pool(w, [w.home_relay, 'wss://approved.example', 'wss://public.example'], factory)
    mapped = {routes[0]: kwargs for routes, kwargs in calls}
    assert mapped[w.home_relay]['require_auth'] is False
    assert mapped['wss://approved.example']['require_auth'] is True
    assert mapped['wss://public.example'] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['public', 'challenge', 'late-challenge', 'denied', 'external-challenge'])
async def test_automatic_home_auth_wire_behavior(mode):
    seen = []
    url = None
    async def relay(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        challenge = 'disposable-challenge'
        authenticated = False
        if mode in ('challenge', 'denied', 'external-challenge'):
            await ws.send_json(['AUTH', challenge])
        async for message in ws:
            frame = json.loads(message.data)
            seen.append(frame[0])
            if frame[0] == 'AUTH':
                proof = Event.load(frame[1], validate=True)
                assert proof.is_valid() and proof.pub_key == w.pubkey_hex
                assert frame[1]['tags'] == [['relay', url], ['challenge', challenge]]
                authenticated = mode != 'denied'
                await ws.send_json(['OK', proof.id, authenticated, '' if authenticated else 'restricted: denied'])
            elif frame[0] == 'REQ':
                if mode not in ('public', 'external-challenge') and not authenticated:
                    await ws.send_json(['CLOSED', frame[1], 'auth-required: authenticate'])
                    if mode == 'late-challenge':
                        await ws.send_json(['AUTH', challenge])
                else:
                    await ws.send_json(['EOSE', frame[1]])
            elif frame[0] == 'CLOSE':
                pass  # CLOSE ends a subscription, not the WebSocket connection.
        return ws
    app = web.Application()
    app.router.add_get('/', relay)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    url = f'ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/'
    w = wallet('wss://different-home.example' if mode == 'external-challenge' else url, relay_auth_relays=[])
    try:
        async with w._client_pool([url], timeout=2) as client:
            if mode == 'denied':
                with pytest.raises(RelayAuthenticationError):
                    await client.query({'kinds': [37375]})
            else:
                assert await client.query({'kinds': [37375]}) == []
        assert ('AUTH' in seen) == (mode not in ('public', 'external-challenge'))
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [RelayAuthenticationError, RelayAuthorizationError])
async def test_mixed_queries_preserve_denials(error):
    a = type('Pool', (), {'query': AsyncMock(side_effect=error('denied'))})()
    b = type('Pool', (), {'query': AsyncMock(return_value=[])})()
    with pytest.raises(error):
        await ScopedPool([a, b]).query({})


@pytest.mark.asyncio
async def test_denial_is_not_empty_records_or_bootstrap(monkeypatch):
    w = wallet()
    class Pool:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def query(self, *args, **kw): raise RelayAuthorizationError('denied')
    monkeypatch.setattr(w, '_client_pool', lambda *args, **kw: Pool())
    monkeypatch.setattr(w, '_bounded_pool', lambda *args, **kw: Pool())
    w.create_instance = AsyncMock()
    for action in [w.get_user_records, w.get_user_records_page,
                   lambda: w.get_user_record(label='health/test'),
                   lambda: w.load_data(force_profile_creation=True)]:
        with pytest.raises(RelayAuthorizationError):
            await action()
    w.create_instance.assert_not_awaited()


def test_no_unsigned_fallback_for_old_adapter(monkeypatch):
    w = wallet(relay_auth_relays=['wss://home.example'])
    monkeypatch.setattr(module, 'ClientPool', lambda relays: object())
    with pytest.raises(TypeError):
        w._bounded_pool([w.home_relay])


@pytest.mark.asyncio
async def test_authenticated_record_lifecycle_copy_inventory_and_wallet_load():
    stored = {}
    seen = []
    async def relay(request):
        import secrets
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        challenge = secrets.token_hex(16)
        await ws.send_json(['AUTH', challenge])
        author = None
        async for message in ws:
            frame = json.loads(message.data)
            if frame[0] == 'AUTH':
                proof = Event.load(frame[1], validate=True)
                assert frame[1]['tags'] == [['relay', url], ['challenge', challenge]]
                assert proof.kind == 22242
                author = proof.pub_key
                seen.append(author)
                await ws.send_json(['OK', proof.id, True, ''])
            elif frame[0] == 'REQ':
                assert author is not None
                candidates = {}
                for f in frame[2:]:
                    values = [e for e in stored.values() if e.pub_key == author
                              and e.kind in f.get('kinds', [e.kind])
                              and e.pub_key in f.get('authors', [e.pub_key])
                              and e.id in f.get('ids', [e.id])
                              and int(e.created_at) <= f.get('until', 10**12)
                              and ('#d' not in f or any(t[0]=='d' and t[1] in f['#d'] for t in e.tags))]
                    values.sort(key=lambda e: (-int(e.created_at), e.id))
                    candidates.update({e.id:e for e in values[:f.get('limit',1000)]})
                for e in candidates.values():
                    await ws.send_json(['EVENT', frame[1], e.data()])
                await ws.send_json(['EOSE', frame[1]])
            elif frame[0] == 'EVENT':
                e = Event.load(frame[1], validate=True)
                assert e.pub_key == author
                if e.kind == 5:
                    for tag in e.tags:
                        if tag[0] == 'e' and tag[1] in stored and stored[tag[1]].pub_key == author:
                            stored.pop(tag[1])
                else:
                    for ident, old in list(stored.items()):
                        if old.pub_key == author and old.kind == e.kind and old.data()['tags'] == e.data()['tags']:
                            stored.pop(ident)
                    stored[e.id] = e
                await ws.send_json(['OK', e.id, True, ''])
            elif frame[0] == 'CLOSE':
                await ws.close()
        return ws
    app = web.Application()
    app.router.add_get('/', relay)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    url = f'ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/'
    first, second = [wallet(url, relay_auth_relays=[url]) for _ in range(2)]
    try:
        def record(value):
            return json.dumps({'tag':['health/test'], 'type':'generic', 'payload':value})
        await first.set_wallet_info('health/test', record('original'), verify=True)
        await second.set_wallet_info('health/test', record('other owner'), verify=True)
        results = await asyncio.gather(first.get_user_record(label='health/test'),
                                       second.get_user_record(label='health/test'))
        assert [r['payload'] for r in results] == ['original', 'other owner']
        assert len((await first.get_user_records_page())['records']) == 1
        await first.set_wallet_info('health/test', record('edited'), verify=True)
        assert (await first.get_user_record(label='health/test'))['payload'] == 'edited'
        assert all(e.pub_key == first.pubkey_hex for e in (await inventory(first)).values())
        assert all(e.pub_key == second.pubkey_hex for e in (await inventory(second)).values())
        await first.set_wallet_info('wallet', '[]', verify=True)
        first._load_proofs = AsyncMock()  # This test never touches a mint or real funds.
        await first.load_data()
        first._load_proofs.assert_awaited_once()
        await first.delete_record('health/test')
        assert await first.get_user_record(label='health/test') is None
        assert (await second.get_user_record(label='health/test'))['payload'] == 'other owner'
        assert {first.pubkey_hex, second.pubkey_hex} == set(seen)
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["public", "auto", "required", "denied", "lost_ack"])
async def test_withdrawal_session_is_bound_to_wallet_and_socket(mode):
    from acorn.withdrawal_relay import withdrawal_session, home_pool
    from stroma import ClientPool

    connections = []
    proofs = []
    writes = []

    async def relay(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        connections.append(ws)
        authenticated = mode == "public"
        if not authenticated:
            await ws.send_json(["AUTH", "challenge"])
        async for message in ws:
            frame = json.loads(message.data)
            if frame[0] == "AUTH":
                proof = Event.load(frame[1], validate=True)
                proofs.append(proof.pub_key)
                authenticated = mode != "denied"
                await ws.send_json(["OK", proof.id, authenticated, ""])
            elif frame[0] == "REQ":
                if authenticated:
                    await ws.send_json(["EOSE", frame[1]])
                else:
                    assert mode not in ("required", "lost_ack")
                    await ws.send_json(["CLOSED", frame[1], "auth-required: login"])
            elif frame[0] == "EVENT":
                assert authenticated
                writes.append(frame[1]["id"])
                if mode == "lost_ack":
                    await ws.close()
                    break
                await ws.send_json(["OK", frame[1]["id"], True, ""])
        return ws

    app = web.Application()
    app.router.add_get("/", relay)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
    w = wallet(url, relay_auth_relays=[url] if mode in ("required", "lost_ack") else [])
    try:
        async with withdrawal_session(w):
            assert home_pool(wallet(url), [url], ClientPool) is None
            assert home_pool(w, ["wss://elsewhere.example"], ClientPool) is None
            async with w._bounded_pool([url]) as client:
                if mode == "denied":
                    with pytest.raises(RelayAuthenticationError):
                        await client.query({"kinds": [1]})
                    assert not writes
                    return
                assert await client.query({"kinds": [1]}) == []
            if mode == "lost_ack":
                from stroma import RelayError

                with pytest.raises(RelayError):
                    await w.set_wallet_info("test", "disposable")
                async with w._client_pool([url]) as client:
                    assert await client.query({"kinds": [1]}) == []
                assert len(connections) == 2
                assert proofs == [w.pubkey_hex, w.pubkey_hex]
                assert len(writes) == 1
                return
            async with withdrawal_session(w):
                await w.set_wallet_info("test", "disposable")
            async with w._client_pool([url]) as client:
                assert await client.query({"kinds": [1]}) == []
            assert len(connections) == len(writes) == 1
            assert proofs == ([] if mode == "public" else [w.pubkey_hex])
        assert home_pool(w, [url], ClientPool) is None
    finally:
        await runner.cleanup()
