"""Offline outbound sweeps with stub mint quotes, swaps and in-memory relay."""
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from acorn.b_dhke import step2_bob, verify
from acorn.secp import PrivateKey, PublicKey

from acorn import sweep
from tests.unit.test_clear_wallet_state import MemoryPool, memory_relay, proof
from tests.unit.test_ecash_sender_fees import wallet, install_mint

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures('memory_relay')]
MINT = 'https://mint.example'
UNIT = 'cmu-one'
RED = '0011223344556677'
BLUE = '00aabbccddeeff11'
DEST = '22' * 32


def destination(w):
    w._resolve_transfer_destination = AsyncMock(return_value={
        'recipient_pubkey': DEST, 'relays': ['ws://recipient:7777'],
        'relay_source': 'recipient-hint'})
    w._require_reachable_transfer_relays = AsyncMock(return_value=['ws://recipient:7777'])


async def clear_wallet(monkeypatch, fee=0):
    w, _ = wallet()
    destination(w)
    w.acquire_lock = AsyncMock()
    w.release_lock = AsyncMock()
    w.swap_for_payment_multi = AsyncMock()
    rows = [dict(id=RED, active=False, unit=UNIT, input_fee_ppk=0),
            dict(id=BLUE, active=True, unit=UNIT, input_fee_ppk=fee)]
    monkeypatch.setattr(sweep, 'keysets', AsyncMock(return_value=rows))
    await w.add_clear_proof_event(
        mint=MINT, unit=UNIT, source_receipts=['d' * 64],
        proofs=[proof(4, RED, '11'), proof(4, BLUE, '12'), proof(2, BLUE, '13')])
    return w, rows


@pytest.mark.parametrize('fee,net,gross,parts', [
    (0, 16, 16, [16]), (1000, 11, 15, [1, 2, 4, 8]),
])
async def test_cash_full_debit(monkeypatch, fee, net, gross, parts):
    w, key = wallet()
    destination(w)
    install_mint(monkeypatch, key, fee)
    other = proof(1, BLUE, '44')
    w.known_mints[BLUE] = 'https://other.example'
    w.proofs.append(other)
    w._keyset_input_fee_ppk = AsyncMock(return_value=fee)
    w.write_proofs = AsyncMock()
    w.swap_for_payment_multi = AsyncMock(return_value=[
        proof(amount, key, str(i)) for i, amount in enumerate(parts)])
    leg, = await w.quote_cash_sweep(MINT)
    assert (leg.balance, leg.recipient_amount, leg.token_amount, leg.residual) == (16, net, gross, 0)
    assert net + leg.sender_fee + leg.receiver_fee == 16
    assert leg.fee_quote()['denominations'] == parts
    w.swap_for_payment_multi.assert_not_awaited()
    result = await w.send_sweep_leg(leg, recipient=DEST)
    assert result['amount'] == net and result['token_amount'] == gross
    assert w.proofs == [other] and w.balance == 1
    assert w.add_tx_history.await_args.kwargs['fees'] == 16 - net
    assert w.swap_for_payment_multi.await_args.kwargs['fee_quote'] == leg.fee_quote()
    with pytest.raises(RuntimeError, match='Missing'):
        await w.send_sweep_leg(leg, recipient=DEST)
    w.swap_for_payment_multi.assert_awaited_once()


async def test_cash_last_proof_equals_marginal_fee(monkeypatch):
    w, key = wallet()
    destination(w)
    install_mint(monkeypatch, key)
    w.proofs.append(proof(1, key, '11'))
    w.write_proofs = AsyncMock()
    w._keyset_input_fee_ppk = AsyncMock(return_value=1000)
    w.swap_for_payment_multi = AsyncMock(return_value=[
        proof(n, key, str(n)) for n in (1, 2, 4, 8)])
    leg, = await w.quote_cash_sweep(MINT)
    await w.send_sweep_leg(leg, recipient=DEST)
    assert len(w.swap_for_payment_multi.await_args.args[1]) == 2
    assert w.balance == 0 and not w.proofs


@pytest.mark.parametrize('change', ['fee', 'proof', 'net', 'duplicate'])
async def test_cash_changed_inputs_refused_before_swap(monkeypatch, change):
    w, key = wallet()
    destination(w)
    install_mint(monkeypatch, key)
    w.swap_for_payment_multi = AsyncMock()
    leg, = await w.quote_cash_sweep(MINT)
    if change == 'fee':
        install_mint(monkeypatch, key, 0)
    elif change == 'proof':
        w.proofs = [proof(16, key, '55')]
    elif change == 'duplicate':
        w.proofs *= 2
    else:
        leg = replace(leg, recipient_amount=1)
    with pytest.raises(RuntimeError, match='Sweep|duplicate'):
        await w.send_sweep_leg(leg, recipient=DEST)
    w.swap_for_payment_multi.assert_not_awaited()
    w.release_lock.assert_awaited_once()


async def test_uneconomic_inputs_blocked(monkeypatch):
    w, key = wallet()
    install_mint(monkeypatch, key)
    w.proofs = [proof(2, key, '56')]
    leg, = await w.quote_cash_sweep(MINT)
    assert leg.blocked_reason and leg.residual == 2
    with pytest.raises(ValueError):
        await w.send_sweep_leg(leg, recipient=DEST)
    w.acquire_lock.assert_not_awaited()


async def test_clear_multiple_keysets_and_cash_isolation(monkeypatch):
    w, _ = await clear_wallet(monkeypatch)
    original = list(w.proofs)
    first, second = await w.quote_clear_sweep(MINT, UNIT)
    assert [first.recipient_amount, second.recipient_amount] == [4, 6]
    assert await w.quote_clear_sweep('https://other.example', UNIT) == ()
    assert await w.quote_clear_sweep(MINT, 'cmu-other') == ()
    assert sweep.keysets.await_count == 1
    w.swap_for_payment_multi.side_effect = [
        [proof(4, BLUE, '31')], [proof(2, BLUE, '32'), proof(4, BLUE, '33')]]
    for leg in (first, second):
        result = await w.send_sweep_leg(leg, recipient=DEST)
        assert result['amount'] == leg.balance and result['unit'] == UNIT
        call = w.swap_for_payment_multi.await_args
        assert call.args[0] == leg.input_keyset and call.kwargs['persist_cash'] is False
        assert call.kwargs['fee_quote'] == leg.fee_quote()
    assert w.proofs == original
    assert await w.get_clear_balances() == []
    assert len([ev for ev in MemoryPool.events if ev.kind == 1059]) == 2


async def test_clear_changed_or_unsupported_receiver_fee(monkeypatch):
    w, rows = await clear_wallet(monkeypatch)
    first, _ = await w.quote_clear_sweep(MINT, UNIT)
    rows[1]['input_fee_ppk'] = 1
    with pytest.raises(ValueError, match='changed'):
        await w.send_sweep_leg(first, recipient=DEST)
    blocked = await w.quote_clear_sweep(MINT, UNIT)
    assert sum(leg.residual for leg in blocked) == 10
    for leg in blocked:
        with pytest.raises(ValueError):
            await w.send_sweep_leg(leg, recipient=DEST)
    w.swap_for_payment_multi.assert_not_awaited()


async def test_clear_refuses_wrong_unit_and_invalid_fees(monkeypatch):
    w, rows = await clear_wallet(monkeypatch)
    with pytest.raises(ValueError):
        await w.quote_clear_sweep(MINT, 'sat')
    rows[0]['unit'] = 'cmu-other'
    with pytest.raises(ValueError, match='mismatched'):
        await w.quote_clear_sweep(MINT, UNIT)
    rows[0].update(unit=UNIT, input_fee_ppk=-1)
    with pytest.raises(ValueError, match='fee'):
        await w.quote_clear_sweep(MINT, UNIT)
    w.swap_for_payment_multi.assert_not_awaited()


async def test_conflicting_mint_mapping_is_preserved(monkeypatch):
    w, _ = await clear_wallet(monkeypatch)
    w.known_mints[BLUE] = 'https://unrelated.example'
    first, _ = await w.quote_clear_sweep(MINT, UNIT)
    with pytest.raises(ValueError, match='different mint'):
        await w.send_sweep_leg(first, recipient=DEST)
    assert w.known_mints[BLUE] == 'https://unrelated.example'
    w.swap_for_payment_multi.assert_not_awaited()


@pytest.mark.parametrize('unit', ['sat', UNIT])
async def test_exact_swap_with_local_signer(monkeypatch, unit):
    # Exercise the production swap including blinded outputs, input fee and unblinding.
    w, source = wallet()
    del w._keyset_input_fee_ppk  # Use the real fee lookup against the simulated mint.
    destination(w)
    if unit == UNIT:
        await w.add_clear_proof_event(mint=MINT, unit=UNIT, source_receipts=['d' * 64],
                                      proofs=[proof(16, RED, '99')])
        source = RED
    w.write_proofs = AsyncMock()
    w._preflight_proof_persistence = AsyncMock()
    signer = PrivateKey(bytes.fromhex('03' * 32), raw=True)
    rows = [dict(id=source, unit=unit, input_fee_ppk=1000, active=False),
            dict(id=BLUE, unit=unit, input_fee_ppk=0, active=True)]
    swaps = []

    def mint(request):
        assert request.url.host == 'mint.example'
        path = request.url.path
        if path == '/v1/keysets':
            return httpx.Response(200, json={'keysets': rows})
        if path == '/v1/keys/' + BLUE:
            keys = {str(n): signer.pubkey.serialize().hex() for n in (1, 2, 4, 8)}
            return httpx.Response(200, json={'keysets': [{'id': BLUE, 'keys': keys}]})
        if path == '/v1/checkstate':
            return httpx.Response(200, json={'states': [{'state': 'UNSPENT'}]})
        assert path == '/v1/swap'
        body = json.loads(request.content)
        assert [p['amount'] for p in body['inputs']] == [16]
        assert [p['amount'] for p in body['outputs']] == [1, 2, 4, 8]
        swaps.append(path)
        signatures = []
        for output in body['outputs']:
            assert output['id'] == BLUE
            point = PublicKey(bytes.fromhex(output['B_']), raw=True)
            signed, _, _ = step2_bob(point, signer)
            signatures.append({'id': BLUE, 'amount': output['amount'], 'C_': signed.serialize().hex()})
        return httpx.Response(200, json={'signatures': signatures})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient',
                        lambda **kw: client(transport=httpx.MockTransport(mint), **kw))
    original = w.swap_for_payment_multi
    checked = []

    async def check_swap(*args, **kwargs):
        proofs = await original(*args, **kwargs)
        for p in proofs:
            assert verify(signer, PublicKey(bytes.fromhex(p.C), raw=True), p.secret)
            checked.append(p.amount)
        return proofs

    w.swap_for_payment_multi = check_swap
    if unit == UNIT:
        leg, = await w.quote_clear_sweep(MINT, unit)
    else:
        leg, = await w.quote_cash_sweep(MINT)
    assert leg.sender_fee == 1 and leg.recipient_amount == 15
    result = await w.send_sweep_leg(leg, recipient=DEST)
    assert result['amount'] == 15 and len(swaps) == 1
    assert checked == [1, 2, 4, 8]
    if unit == UNIT:
        assert await w.get_clear_balances() == []
        assert sum(p.amount for p in w.proofs) == 16
    else:
        assert w.proofs == [] and w.get_balance() == 0
