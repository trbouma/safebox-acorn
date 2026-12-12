import json
from unittest.mock import AsyncMock

import httpx
import pytest
from click.testing import CliRunner

from acorn import relay_policy as policy


def document(**updates):
    extension = {'version': 1, 'enforcement': 'enforced', 'challenge_on_connect': True,
                 'protected_kinds': [{'kind': 39991, 'read': 'author', 'authentication': 'nip42'}]}
    extension.update(updates)
    return {'supported_nips': [1, 42], 'limitation': {'auth_required': False}, 'spurline_access': extension}


@pytest.mark.parametrize('doc', [{}, {'supported_nips': [42]}, document(version=2),
                               document(version=True), document(protected_kinds='37375'),
                               document(protected_kinds=[{'kind': 37375, 'read': 'recipient', 'authentication': 'nip42'}]),
                               document(enforcement='off'), document(challenge_on_connect='true')])
def test_unknown_is_not_open(doc):
    result = policy.parse_policy(doc)
    assert result['policy'] == 'unknown' and result['protected_kinds'] is None


def test_valid_off_and_enforced():
    assert policy.parse_policy(document())['policy'] == 'enforced'
    result = policy.parse_policy(document(enforcement='off', protected_kinds=[], challenge_on_connect=False))
    assert result['policy'] == 'off' and result['protected_kinds'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['valid', 'off', 'missing', 'redirect', 'http-error', 'timeout', 'html', 'bad-json', 'oversize', 'duplicate'])
async def test_fetch_is_bounded_read_only_and_does_not_auth(monkeypatch, mode):
    requests = []
    real_client = httpx.AsyncClient

    def handler(request):
        requests.append(request)
        assert request.method == 'GET' and str(request.url) == 'https://relay.example/path'
        assert request.headers['accept'] == 'application/nostr+json'
        assert 'authorization' not in request.headers and 'cookie' not in request.headers
        if mode == 'timeout': raise httpx.ReadTimeout('secret server text')
        if mode == 'redirect': return httpx.Response(302, headers={'location': 'https://elsewhere.example'})
        if mode == 'http-error': return httpx.Response(503)
        if mode == 'html': return httpx.Response(200, text='<html>hello</html>')
        if mode in ('bad-json', 'oversize', 'duplicate'):
            body = {'bad-json': '{', 'oversize': ' ' * 65537,
                    'duplicate': '{"supported_nips":[],"supported_nips":[42]}'}[mode]
            return httpx.Response(200, content=body, headers={'content-type': 'application/nostr+json'})
        doc = {} if mode == 'missing' else document()
        if mode == 'off': doc = document(enforcement='off', protected_kinds=[])
        return httpx.Response(200, json=doc)

    def client(**kwargs):
        assert kwargs['follow_redirects'] is False and kwargs['trust_env'] is False
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(policy.httpx, 'AsyncClient', client)
    monkeypatch.setenv('ACORN_RELAY_AUTH_RELAYS', 'wss://relay.example/path')
    result = await policy.discover_relay_policy('wss://relay.example/path')
    assert len(requests) == 1
    assert result['authentication_opt_in'] is True and not result['enforcement_verified']
    assert result['policy'] == ('enforced' if mode == 'valid' else 'off' if mode == 'off' else 'unknown')
    if mode == 'valid':
        result = await policy.discover_relay_policy('wss://relay.example/path', relay_auth_relays=[])
        assert not result['authentication_opt_in'] and result['warning']
    assert 'secret server text' not in json.dumps(result)


@pytest.mark.asyncio
async def test_wallet_discovery_uses_explicit_policy_without_mutation(monkeypatch):
    from acorn.acorn import Acorn
    wallet = object.__new__(Acorn)
    wallet.home_relay = 'wss://home.example'
    wallet.relay_auth_relays = frozenset([wallet.home_relay])
    from stroma import Keys
    wallet.k = Keys()
    fetch = AsyncMock(return_value={'policy': 'unknown'})
    monkeypatch.setattr(policy, 'discover_relay_policy', fetch)
    result = await wallet.discover_relay_policy()
    assert result['policy'] == 'unknown' and result['authentication_mode'] == 'required'
    fetch.assert_awaited_once_with(wallet.home_relay, timeout=5, relay_auth_relays=[wallet.home_relay])
    assert wallet.relay_auth_relays == frozenset([wallet.home_relay])


def test_cli_without_wallet_unknown_json(monkeypatch):
    from acorn import cli_acorn as cli
    monkeypatch.setattr(cli, 'NSEC', None)
    monkeypatch.setattr(cli, 'CONFIG_LOAD_ERROR', RuntimeError('unrelated wallet config'))
    fetch = AsyncMock(return_value={'policy': 'unknown', 'protected_kinds': None})
    monkeypatch.setattr(policy, 'discover_relay_policy', fetch)
    result = CliRunner().invoke(cli.cli, ['relay-policy', '--relay', 'wss://example.test', '--json'])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['policy'] == 'unknown'
