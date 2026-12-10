import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from acorn import acorn as module
from acorn.acorn import AmbiguousSwapError
from acorn.models import Proof
from tests.unit.test_accept_token import wallet_with_key


def wallet():
    w = wallet_with_key()
    w.known_mints = {'00aaaaaaaaaaaaaa':'https://old.example', '00bbbbbbbbbbbbbb':'https://new.example'}
    w.proofs = [Proof(id=k, amount=n, secret=k, C='02'+'11'*32)
                for k, n in zip(w.known_mints, [1, 16])]
    w.write_proofs = AsyncMock()
    w.swap_for_payment_multi = AsyncMock()
    return w


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['metadata', 'http', 'timeout', 'fees'])
async def test_melt_preflight_tries_next_candidate(monkeypatch, failure):
    w = wallet()
    keys = list(w.known_mints)
    if failure == 'metadata':
        w._keyset_input_fee_ppk = AsyncMock(side_effect=[RuntimeError('missing keyset'), 0])
    calls = []
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def post(self, *, url, **kwargs):
            assert url.endswith('/v1/melt/quote/bolt11')
            calls.append(url)
            if 'old.example' in url and failure == 'timeout':
                raise httpx.ReadTimeout('offline')
            code = 503 if 'old.example' in url and failure == 'http' else 200
            return httpx.Response(code, request=httpx.Request('POST', url), json={
                'quote':url, 'amount':1, 'fee_reserve':2 if failure == 'fees' else 0,
                'state':'UNPAID', 'expiry':None,
            })
    monkeypatch.setattr(module.httpx, 'AsyncClient', Client)
    before = list(w.proofs)
    result = await w._select_melt_candidate('invoice', 1, *w._proofs_by_keyset(), timeout=1, headers={})
    assert result[0] == keys[1]
    assert result[-1] == 'https://new.example/v1/melt/bolt11'
    assert w.proofs == before
    w.write_proofs.assert_not_awaited()
    w.swap_for_payment_multi.assert_not_awaited()


@pytest.mark.asyncio
async def test_melt_all_candidates_fail_without_mutation():
    w = wallet()
    w._keyset_input_fee_ppk = AsyncMock(side_effect=RuntimeError('missing keyset'))
    before = list(w.proofs)
    with pytest.raises(RuntimeError, match='missing keyset'):
        await w._select_melt_candidate('invoice', 1, *w._proofs_by_keyset(), timeout=1, headers={})
    assert w._keyset_input_fee_ppk.await_count == 2
    assert w.proofs == before
    w.write_proofs.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_fallback_preserves_unusable_proof():
    w = wallet()
    old, good = w.proofs
    w._keyset_input_fee_ppk = AsyncMock(side_effect=[RuntimeError('missing keyset'), 0])
    w.swap_for_payment_multi.return_value = [Proof(id=good.id, amount=n, secret=str(n), C='02'+'22'*32) for n in [1, 8, 4, 2, 1]]
    await w.issue_token(1)
    assert w.swap_for_payment_multi.await_args.args[0] == good.id
    assert old in w.proofs


@pytest.mark.asyncio
async def test_token_ambiguous_swap_never_falls_back():
    w = wallet()
    w.swap_for_payment_multi.side_effect = AmbiguousSwapError('uncertain')
    with pytest.raises(AmbiguousSwapError):
        await w.issue_token(1)
    assert w.swap_for_payment_multi.await_count == 1
    assert w._keyset_input_fee_ppk.await_count == 1


@pytest.mark.asyncio
async def test_cancellation_does_not_try_another_candidate():
    w = wallet()
    w._keyset_input_fee_ppk = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await w._select_melt_candidate('invoice', 1, *w._proofs_by_keyset(), timeout=1, headers={})
    assert w._keyset_input_fee_ppk.await_count == 1


@pytest.mark.asyncio
async def test_token_all_candidates_fail_without_writing_proofs():
    w = wallet()
    original = list(w.proofs)
    w._keyset_input_fee_ppk = AsyncMock(side_effect=RuntimeError('missing keyset'))
    with pytest.raises(RuntimeError, match='candidate fee lookup failed'):
        await w.issue_token(1)
    assert w.proofs == original
    w.write_proofs.assert_not_awaited()
    w.swap_for_payment_multi.assert_not_awaited()


@pytest.mark.asyncio
async def test_reviewed_quote_does_not_silently_switch_mints():
    w = wallet()
    quote = {'input_keyset':w.proofs[0].id, 'token_amount':1}
    w.quote_ecash_transfer = AsyncMock(return_value=quote)
    w._keyset_input_fee_ppk = AsyncMock(side_effect=RuntimeError('offline'))
    with pytest.raises(RuntimeError, match='offline'):
        await w.issue_token(1, fee_quote=quote)
    assert w._keyset_input_fee_ppk.await_count == 1
    w.swap_for_payment_multi.assert_not_awaited()
