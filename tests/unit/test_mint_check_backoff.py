from unittest.mock import AsyncMock
from email.utils import formatdate

import httpx
import asyncio
import pytest

from acorn import mint_checks as checks

URL = 'https://mint.example/v1/checkstate'


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    checks._cooldowns.clear()
    now = [0.0]
    monkeypatch.setattr(checks.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(checks.time, 'time', lambda: 1000.0 + now[0])
    monkeypatch.setattr(checks.random, 'uniform', lambda *args: 0)
    async def sleep(delay): now[0] += delay
    monkeypatch.setattr(checks.asyncio, 'sleep', sleep)
    yield now
    checks._cooldowns.clear()


def response(code, retry=None):
    return httpx.Response(code, request=httpx.Request('POST', URL),
        headers={'Retry-After':retry} if retry else {}, json={'states':[]})


@pytest.mark.asyncio
@pytest.mark.parametrize('retry,expected', [('3',3), (formatdate(1004,usegmt=True),4), ('invalid',1)])
async def test_retry_after_and_fallback(clock, retry, expected):
    client = type('Client', (), {'post':AsyncMock(side_effect=[response(429,retry), response(200)])})()
    await checks.checkstate(client, url=URL, json={'Ys':[]}, headers={})
    assert clock[0] == expected
    assert client.post.await_count == 2


@pytest.mark.asyncio
async def test_long_server_delay_is_not_shortened(clock):
    client = type('Client', (), {'post':AsyncMock(return_value=response(429,'120'))})()
    for _ in range(2):
        with pytest.raises(checks.MintRateLimitedError):
            await checks.checkstate(client, url=URL, json={}, headers={})
    assert client.post.await_count == 1
    assert clock[0] == 0


@pytest.mark.asyncio
async def test_attempts_bounded_and_proofs_not_cached(clock):
    client = type('Client', (), {'post':AsyncMock(return_value=response(429))})()
    with pytest.raises(checks.MintRateLimitedError):
        await checks.checkstate(client, url=URL, json={}, headers={})
    assert client.post.await_count == 3
    assert clock[0] == 3
    checks._cooldowns.clear()
    client.post.return_value = response(200)
    for _ in range(2):
        await checks.checkstate(client, url=URL, json={}, headers={})
    assert client.post.await_count == 5


@pytest.mark.asyncio
async def test_other_http_errors_not_retried():
    client = type('Client', (), {'post':AsyncMock(return_value=response(403))})()
    with pytest.raises(httpx.HTTPStatusError):
        await checks.checkstate(client, url=URL, json={}, headers={})
    assert client.post.await_count == 1


@pytest.mark.asyncio
async def test_exhausted_checks_pause_other_wallets(clock):
    client = type('Client', (), {'post': AsyncMock(return_value=response(429))})()
    with pytest.raises(checks.MintRateLimitedError):
        await checks.checkstate(client, url=URL, json={}, headers={})
    other = type('Client', (), {'post': AsyncMock(return_value=response(200))})()
    with pytest.raises(checks.MintRateLimitedError):
        await checks.checkstate(other, url=URL, json={}, headers={})
    other.post.assert_not_awaited()
    clock[0] += 60
    await checks.checkstate(other, url=URL, json={}, headers={})
    other.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_inflight_success_preserves_new_cooldown(clock):
    async def post(**kwargs):
        checks._cooldowns[URL] = clock[0] + 120
        return response(200)
    client = type('Client', (), {'post': AsyncMock(side_effect=post)})()
    await checks.checkstate(client, url=URL, json={}, headers={})
    assert checks._cooldowns[URL] == 120


@pytest.mark.asyncio
async def test_sleep_rechecks_extended_cooldown(clock, monkeypatch):
    checks._cooldowns[URL] = 1
    async def sleep(delay):
        clock[0] += delay
        checks._cooldowns[URL] = clock[0] + 120
    monkeypatch.setattr(checks.asyncio, 'sleep', sleep)
    client = type('Client', (), {'post': AsyncMock(return_value=response(200))})()
    with pytest.raises(checks.MintRateLimitedError):
        await checks.checkstate(client, url=URL, json={}, headers={})
    client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_inflight_429_cannot_shorten_cooldown(clock):
    async def post(**kwargs):
        checks._cooldowns[URL] = clock[0] + 120
        return response(429, '1')
    client = type('Client', (), {'post': AsyncMock(side_effect=post)})()
    with pytest.raises(checks.MintRateLimitedError):
        await checks.checkstate(client, url=URL, json={}, headers={})
    assert checks._cooldowns[URL] == 120
    client.post.assert_awaited_once()


def test_report_classifies_wrapped_mint_limit(monkeypatch):
    from tests import helpers
    monkeypatch.setattr(helpers, 'RELAY_SUITABILITY_RESULTS', {})
    wrapped = RuntimeError('private')
    wrapped.__cause__ = checks.MintRateLimitedError('private')
    helpers.record_suitability_outcome({'relay':'wss://relay.example','name':'test'}, 'test', 'call', 'failed', wrapped)
    row = helpers.relay_suitability_summary_rows()[0]
    assert row['status'].startswith('Incomplete')
    assert 'Mint rate-limited' in row['observed']
    assert 'private' not in row['observed'].replace('private-record-put-get-list-delete','')


@pytest.mark.asyncio
async def test_cancellation_is_not_retried():
    client = type('Client', (), {'post':AsyncMock(side_effect=asyncio.CancelledError())})()
    with pytest.raises(asyncio.CancelledError):
        await checks.checkstate(client, url=URL, json={}, headers={})
    assert client.post.await_count == 1


@pytest.mark.asyncio
async def test_rate_limit_report_preserves_proofs(monkeypatch):
    from tests.unit.test_proof_check import make_wallet
    from acorn.models import Proof
    from acorn import acorn as module
    proof = Proof(id='key', amount=1, secret='test', C='02'+'11'*32)
    wallet = make_wallet([proof], {'key':'https://mint.example'})
    monkeypatch.setattr(module, 'checkstate', AsyncMock(side_effect=checks.MintRateLimitedError('limited')))
    result = await wallet.check_proofs()
    assert result['status'] == 'inconclusive'
    assert result['mint_rate_limited'] is True
    assert result['states']['UNKNOWN']['proof_count'] == 1
    assert wallet.proofs == [proof]


def test_live_pacing_between_tests_only(monkeypatch):
    from tests import conftest
    from types import SimpleNamespace
    now = [0.0]
    sleeps = []
    monkeypatch.setattr(conftest, '_last_live_finished', None)
    monkeypatch.setattr(conftest.time, 'monotonic', lambda:now[0])
    monkeypatch.setattr(conftest.time, 'sleep', lambda delay:sleeps.append(delay))
    monkeypatch.setenv('ACORN_LIVE_TEST_PAUSE', '10')
    request = SimpleNamespace(node=SimpleNamespace(get_closest_marker=lambda name:True))
    first = conftest.pace_live_checks.__wrapped__(request)
    next(first)
    assert sleeps == []
    with pytest.raises(StopIteration): next(first)
    now[0] = 3
    second = conftest.pace_live_checks.__wrapped__(request)
    next(second)
    assert sleeps == [7]
    with pytest.raises(StopIteration): next(second)
