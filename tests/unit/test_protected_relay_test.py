from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner
from stroma import RelayAuthenticationError

from acorn import protected_relay_test as subject


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'owner', 'stranger', 'anonymous', 'publish', 'cleanup', 'auth-denial'])
async def test_canary_checks_and_always_cleans_up(monkeypatch, failure):
    clients = []
    events = []

    class Client:
        def __init__(self, url, **kwargs):
            self.index = len(clients)
            self.queries = 0
            clients.append((self, kwargs))

        async def publish(self, event):
            events.append(event)
            if failure == 'publish' and event.kind == 39991:
                raise TimeoutError()
            return SimpleNamespace(accepted=not (failure == 'cleanup' and event.kind == 5))

        async def query(self, filters):
            self.queries += 1
            if not events:
                assert filters['kinds'] == [39991] and filters['limit'] == 1
                assert len(filters['authors']) == 1 and filters['#d'][0].startswith('acorn-canary-')
                return []
            assert filters == {'ids': [events[0].id]}
            if self.index == 0:
                return [events[0]] if len(events) == 1 and failure != 'owner' else []
            if failure == ('stranger' if self.index == 1 else 'anonymous'):
                return [events[0]]
            return []

    monkeypatch.setattr(subject, 'RelayClient', Client)
    denial = AsyncMock(side_effect=TimeoutError() if failure == 'auth-denial' else None)
    monkeypatch.setattr(subject, 'expect_auth_required', denial)
    output = []
    if failure:
        with pytest.raises(RuntimeError):
            await subject.run_canary('wss://test.example', report=output.append)
        assert not any('smoke test passed' in line for line in output)
    else:
        await subject.run_canary('wss://test.example', report=output.append)
        assert 'smoke test passed' in output[-1]
        denial.assert_awaited_once_with('wss://test.example', events[0].id, 20)
    assert [event.kind for event in events] == [39991, 5]
    assert events[0].pub_key == events[1].pub_key
    assert clients[0][1]['require_auth'] is True
    assert clients[1][1]['require_auth'] is True
    assert 'signer' not in clients[2][1]


@pytest.mark.asyncio
@pytest.mark.parametrize('failed_client', [0, 1])
@pytest.mark.parametrize('error', [RelayAuthenticationError, subject.aiohttp.ClientError, TimeoutError, RuntimeError])
async def test_preflight_failure_never_publishes_or_cleans_up(monkeypatch, failed_client, error):
    clients = []

    def client(*args, **kwargs):
        index = len(clients)
        result = SimpleNamespace(query=AsyncMock(return_value=[], side_effect=error('private detail')
                                                if index == failed_client else None),
                                 publish=AsyncMock())
        clients.append(result)
        return result

    monkeypatch.setattr(subject, 'RelayClient', client)
    output = []
    with pytest.raises(RuntimeError, match='No canary publication attempted; no cleanup needed') as exc:
        await subject.run_canary('wss://test.example', report=output.append)
    assert 'INCOMPLETE' in str(exc.value) and 'private detail' not in str(exc.value)
    for instance in clients:
        instance.publish.assert_not_awaited()
    assert output == []


@pytest.mark.parametrize('url', ['https://example.com', 'wss://user:secret@example.com',
                              'wss://example.com?x=1', 'wss://example.com#x', 'wss://example.com:bad'])
def test_bad_urls(url):
    with pytest.raises(ValueError):
        subject.validate_relay(url)


def test_cli_without_wallet_confirmation_and_failure(monkeypatch, tmp_path):
    from acorn import cli_acorn as cli
    monkeypatch.setattr(cli, 'NSEC', None)
    monkeypatch.setattr(cli, 'CONFIG_LOAD_ERROR', RuntimeError('broken wallet'))
    monkeypatch.setattr(cli, 'harden_config_permissions', lambda *a, **k: pytest.fail('wallet touched'))
    run = AsyncMock()
    monkeypatch.setattr(subject, 'run_canary', run)
    args = ['--config', str(tmp_path/'absent.yml'), 'test-protected-relay', '--relay', 'wss://test.example']
    runner = CliRunner()
    assert runner.invoke(cli.cli, args, input='n\n').exit_code != 0
    run.assert_not_awaited()
    result = runner.invoke(cli.cli, args + ['--yes'])
    assert result.exit_code == 0, result.output
    run.assert_awaited_once()
    assert not (tmp_path/'absent.yml').exists()
    run.side_effect = RuntimeError('owner read failed or incomplete')
    result = runner.invoke(cli.cli, args + ['--yes'])
    assert result.exit_code != 0
    assert 'incomplete' in result.output


@pytest.mark.asyncio
@pytest.mark.parametrize('response', ['denied', 'empty', 'event', 'restricted', 'closed', 'timeout'])
async def test_expected_rejection_requires_explicit_auth_required(monkeypatch, response):
    import json
    import aiohttp
    sent = []

    class Socket:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def send_json(self, frame): sent.append(frame)
        async def receive(self):
            if not hasattr(self, 'challenged'):
                self.challenged = True
                return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(['AUTH', 'challenge']))
            if response == 'timeout': raise TimeoutError()
            if response == 'closed': return SimpleNamespace(type=aiohttp.WSMsgType.CLOSED)
            sub = sent[0][1]
            frame = {'denied': ['CLOSED', sub, 'auth-required: sign in'],
                     'empty': ['EOSE', sub], 'event': ['EVENT', sub, {}],
                     'restricted': ['CLOSED', sub, 'restricted: unavailable']}[response]
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(frame))

    class Session:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def ws_connect(self, *args, **kwargs): return Socket()

    monkeypatch.setattr(subject.aiohttp, 'ClientSession', Session)
    if response == 'denied':
        await subject.expect_auth_required('wss://test.example', 'a'*64, 1)
    else:
        with pytest.raises((RuntimeError, TimeoutError)):
            await subject.expect_auth_required('wss://test.example', 'a'*64, 1)
    assert len(sent) == 1 and sent[0][0] == 'REQ'  # Never sends AUTH.
    assert sent[0][2] == {'kinds': [39991], 'ids': ['a'*64]}
