"""Local disposable Acorns against a minimal protected-record protocol harness.

Not a Spurline deployment certification. No bootstrap, mints, real Blossom,
wallet configuration, or proof events are involved.
"""
import hashlib
import json
import secrets
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from stroma import BasicKeySigner, Event, Keys, RelayAuthenticationError, RelayClient

from acorn import acorn as module
from acorn.acorn import Acorn


@pytest.mark.asyncio
async def test_disposable_personal_records_and_catalog(monkeypatch):
    events, published, queries, blobs = {}, [], [], {}
    protected = {37375, 37376}
    url = None

    def matches(event, f):
        return (('kinds' not in f or event['kind'] in f['kinds'])
                and ('authors' not in f or event['pubkey'] in f['authors'])
                and ('ids' not in f or event['id'] in f['ids'])
                and ('until' not in f or event['created_at'] <= f['until'])
                and all(any(t[0] == k[1:] and t[1] in values for t in event['tags'] if len(t) > 1)
                        for k, values in f.items() if k.startswith('#')))

    async def relay(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        challenge = secrets.token_hex(32)
        author = None
        await ws.send_json(['AUTH', challenge])
        async for message in ws:
            frame = json.loads(message.data)
            if frame[0] == 'AUTH':
                raw = frame[1]
                proof = Event.load(raw, validate=True)
                assert proof.is_valid() and raw['kind'] == 22242
                assert abs(raw['created_at'] - time.time()) < 300
                assert raw['tags'] == [['relay', url], ['challenge', challenge]]
                author = raw['pubkey']
                await ws.send_json(['OK', raw['id'], True, ''])
            elif frame[0] == 'EVENT':
                raw = frame[1]
                assert Event.load(raw, validate=True).is_valid()
                assert raw['kind'] in protected | {5}, 'Unexpected wallet/proof write'
                published.append(raw)
                if raw['kind'] == 5:
                    for tag in raw['tags']:
                        if tag[0] == 'e' and tag[1] in events and events[tag[1]]['pubkey'] == raw['pubkey']:
                            del events[tag[1]]
                else:
                    d = next(t[1] for t in raw['tags'] if t[0] == 'd')
                    previous = [e for e in events.values() if e['pubkey'] == raw['pubkey']
                                and e['kind'] == raw['kind'] and ['d', d] in e['tags']]
                    if not previous or raw['created_at'] > previous[0]['created_at']:
                        for e in previous: del events[e['id']]
                        events[raw['id']] = raw
                await ws.send_json(['OK', raw['id'], True, ''])
            elif frame[0] == 'REQ':
                sub, filters = frame[1], frame[2:]
                queries.extend(filters)
                assert all(set(f.get('kinds', [])) <= protected for f in filters), 'Unexpected proof query'
                if author is None and any(set(f.get('kinds', [])) & protected for f in filters):
                    await ws.send_json(['CLOSED', sub, 'auth-required: owner authentication required'])
                    continue
                selected = {}
                for f in filters:
                    visible = [e for e in events.values() if e['pubkey'] == author and matches(e, f)]
                    visible.sort(key=lambda e: (e['created_at'], e['id']), reverse=True)
                    selected.update({e['id']: e for e in visible[:f.get('limit', 1000)]})
                for e in selected.values(): await ws.send_json(['EVENT', sub, e])
                await ws.send_json(['EOSE', sub])
        return ws

    # Only the blob transport is substituted: Acorn still encrypts, hashes,
    # records the key, retrieves ciphertext, checks integrity and decrypts it.
    class BlobTransport:
        def __init__(self, **kwargs): pass
        def upload_blob(self, server, *, data, **kwargs):
            digest = hashlib.sha256(data).hexdigest()
            blobs[digest] = data
            return {'sha256': digest, 'url': f'{server}/{digest}'}
        def get_blob(self, *, server, sha256):
            return SimpleNamespace(get_bytes=lambda: blobs[sha256])

    monkeypatch.setattr(module, 'BlossomClient', BlobTransport)
    monkeypatch.setattr(Acorn, 'discover_blossom_service_identity', AsyncMock(return_value=None))
    monkeypatch.setattr(Acorn, 'resolve_blob_servers', AsyncMock(return_value=['https://blob.invalid']))
    app = web.Application()
    app.router.add_get('/', relay)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    url = f'ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/'
    key, other = Keys(), Keys()

    def wallet(auth=True):
        return Acorn(nsec=key.private_key_bech32(), home_relay=url, relays=[url],
                     public_relays=[], mints=['https://mint.invalid'],
                     blossom_home_server='https://blob.invalid', blossom_servers=['https://blob.invalid'],
                     relay_auth_relays=[], auto_home_relay_auth=auth, logging_level=50)

    try:
        owner = wallet()
        label = 'health/synthetic prescription'
        attachment = b'Synthetic attachment only; not personal data.'
        await owner.put_record(label, 'version one', blob_data=attachment, blob_type='text/plain')
        assert (await owner.get_record_safebox(label)).payload == 'version one'
        assert label in await owner.get_user_record_labels(relays=[url])
        await owner.rebuild_record_catalog()
        assert any(r['label'] == label for r in (await owner.get_record_catalog())['records'])
        assert blobs and all(data != attachment for data in blobs.values())
        assert (await owner.get_record_blobdata(label))[1] == attachment

        await owner.put_record(label, 'version two', preserve_existing_blob=True)
        fresh = wallet()  # New client context with the same owner key.
        assert (await fresh.get_record_safebox(label)).payload == 'version two'
        assert (await fresh.get_record_blobdata(label))[1] == attachment
        assert any(r['label'] == label for r in (await fresh.get_record_catalog())['records'])

        anonymous = RelayClient(url, timeout=2)
        stranger = RelayClient(url, timeout=2, signer=BasicKeySigner(other), require_auth=True)
        for kind in sorted(protected):
            own_events = [e for e in events.values() if e['kind'] == kind]
            assert own_events
            with pytest.raises(RelayAuthenticationError):
                await anonymous.query({'kinds': [kind], 'authors': [key.public_key_hex()]})
            assert await stranger.query({'kinds': [kind], 'authors': [key.public_key_hex()]}) == []
            for e in own_events:
                assert await anonymous.query({'ids': [e['id']]}) == []
                assert await stranger.query({'ids': [e['id']]}) == []
        # Same owner key without AUTH must raise, never become "record missing".
        unauthenticated = wallet(False)
        with pytest.raises(RelayAuthenticationError):
            await unauthenticated.get_record_safebox(label)
        with pytest.raises(RelayAuthenticationError):
            await unauthenticated.get_record_catalog()
        with pytest.raises(RelayAuthenticationError):
            await unauthenticated.get_record_blobdata(label)

        await fresh.delete_record(label)
        assert label not in await fresh.get_user_record_labels(relays=[url])
        await fresh.rebuild_record_catalog()
        assert (await fresh.get_record_catalog())['records'] == []
        await fresh.delete_record('record_catalog', record_kind=37376)
        assert await fresh.get_record_catalog() is None
        assert {e['kind'] for e in published} == {37375, 37376, 5}
        assert all('version one' not in e['content'] and 'version two' not in e['content']
                   and label not in e['content'] for e in published if e['kind'] in protected)
        assert all(not ({7375, 7380} & set(f.get('kinds', []))) for f in queries)
        assert not events
    finally:
        await runner.cleanup()
        events.clear()
        blobs.clear()
