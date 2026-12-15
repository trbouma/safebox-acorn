"""Offline restart, replay, receipt and conflict tests for outbound sweep recovery."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet, InvalidToken
from stroma import Keys

from acorn import outbox
from acorn.outbox import TransferJournal
from tests.unit.test_clear_wallet_state import MemoryPool, memory_relay, proof
from tests.unit.test_continuity_payments import wallet as receiving_wallet
from tests.unit.test_sweep import BLUE, MINT, UNIT, clear_wallet, install_mint, wallet

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures('memory_relay')]
RELAY = 'wss://test.invalid'
ID = 'gift-43-transfer-1'


@pytest.fixture
def storage(tmp_path):
    key = Fernet.generate_key()
    path = tmp_path / 'outbox.db'
    TransferJournal(path, key, create=True)
    return lambda: TransferJournal(path, key)


async def setup(monkeypatch, unit):
    monkeypatch.setattr(outbox.sweep_restore, 'require_restore', AsyncMock())
    if unit == UNIT:
        w, _ = await clear_wallet(monkeypatch)
        leg = (await w.quote_clear_sweep(MINT, UNIT))[0]
        w.swap_for_payment_multi.return_value = [proof(4, BLUE, '41')]
    else:
        w, key = wallet()
        install_mint(monkeypatch, key, 1000)
        leg, = await w.quote_cash_sweep(MINT)
        w._keyset_input_fee_ppk = AsyncMock(return_value=1000)
        w.write_proofs = AsyncMock()
        w.swap_for_payment_multi = AsyncMock(return_value=[
            proof(n, key, str(n)) for n in [1, 2, 4, 8]])
    w._require_reachable_transfer_relays = AsyncMock(return_value=[RELAY])
    r = receiving_wallet()
    r.k = Keys(priv_k='22' * 32)
    r.pubkey_hex = r.k.public_key_hex()
    r.privkey_hex = r.k.private_key_hex()
    saved = {}

    async def save(label, value, **kwargs):
        saved[label] = value

    r.get_wallet_info = AsyncMock(side_effect=lambda label: saved.get(label))
    r.set_wallet_info = AsyncMock(side_effect=save)
    return w, r, leg


async def submit(w, r, leg, journal, ref=ID):
    return await w.send_recoverable_sweep(journal, ref, leg, recipient=r.pubkey_hex, relay=RELAY)


@pytest.mark.parametrize('unit', ['sat', UNIT])
async def test_lost_ack_restart_and_independent_receipt(monkeypatch, storage, unit):
    w, r, leg = await setup(monkeypatch, unit)
    events = []
    original = MemoryPool.publish

    def lose_ack(pool, event):
        original(pool, event)
        if event.kind == 1059:
            events.append(event)
            if len(events) == 1:
                raise TimeoutError()

    monkeypatch.setattr(MemoryPool, 'publish', lose_ack)
    with pytest.raises(TimeoutError):
        await submit(w, r, leg, storage())
    assert storage().status(w, ID)['state'] == 'prepared'
    restarted = receiving_wallet()  # same sender identity, no source proof inventory
    result = await restarted.resume_sweep(storage(), ID)
    assert result['state'] == 'submitted'
    assert events[0].data() == events[1].data()
    assert result['event_id'] == events[0].id
    assert await submit(w, r, leg, storage()) == result
    assert len(events) == 2
    assert await w.reconcile_sweep(storage(), ID, r) == result
    query = dict(event_id=result['event_id'], relays=[RELAY], since=0, advance_cursor=False)
    if unit == 'sat':
        await r.sweep_ecash_transfers(**query, finalize=False)
        pending = await r.get_continuity_receipts()
    else:
        await r.sweep_clear_transfers(**query)
        pending = await r.get_clear_receipts()
    assert [receipt['event_id'] for receipt in pending] == [result['event_id']]
    assert await w.reconcile_sweep(storage(), ID, r) == result
    if unit == 'sat':
        r.accept_token = AsyncMock(return_value=('ok', 11))
        await r.reconcile_continuity_receipts()
    else:
        r.swap_proofs = AsyncMock(return_value=[proof(4, BLUE, '42')])
        r._load_clear_proof_state = AsyncMock(return_value=[])
        r.add_clear_proof_event = AsyncMock(return_value={'event_id': 'e' * 64})
        r.get_clear_transaction_history = AsyncMock(return_value=[])
        r.add_clear_transaction_history = AsyncMock(return_value={'event_id': 'a' * 64})
        await r.accept_pending_clear_receipt(events[0].id)
    confirmed = await w.reconcile_sweep(storage(), ID, r)
    assert confirmed['state'] == 'confirmed'
    assert await w.resume_sweep(storage(), ID) == confirmed
    assert len(events) == 2
    w.swap_for_payment_multi.assert_awaited_once()


@pytest.mark.parametrize('unit', ['sat', UNIT])
async def test_crash_before_wrap_resumes_encrypted_export(monkeypatch, storage, tmp_path, unit):
    w, r, leg = await setup(monkeypatch, unit)
    with monkeypatch.context() as patch:
        patch.setattr(outbox, '_wrap', AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await submit(w, r, leg, storage())
    assert storage().status(w, ID)['state'] == 'exported'
    raw = (tmp_path / 'outbox.db').read_bytes()
    for value in (b'cashuA', b'cashuB', ID.encode(), r.pubkey_hex.encode(), RELAY.encode()):
        assert value not in raw
    with pytest.raises(InvalidToken):
        TransferJournal(tmp_path / 'outbox.db', Fernet.generate_key())
    results = await asyncio.gather(w.resume_sweep(storage(), ID), w.resume_sweep(storage(), ID))
    assert results[0] == results[1] and results[0]['state'] == 'submitted'
    w.swap_for_payment_multi.assert_awaited_once()


async def test_ambiguous_swap_never_repeats(monkeypatch, storage):
    w, r, leg = await setup(monkeypatch, 'sat')
    w.swap_for_payment_multi.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await submit(w, r, leg, storage())
    assert (await submit(w, r, leg, storage()))['state'] == 'exporting'
    assert (await w.resume_sweep(storage(), ID))['state'] == 'exporting'
    with pytest.raises(ValueError, match='already reserved'):
        await submit(w, r, leg, storage(), 'another-id')
    w.proofs.append(proof(4, leg.input_keyset, '66'))
    changed, = await w.quote_cash_sweep(MINT)
    with pytest.raises(ValueError, match='already reserved'):
        await submit(w, r, changed, storage(), 'replacement')
    w.swap_for_payment_multi.assert_awaited_once()


async def test_concurrent_submission_and_conflicting_terms(monkeypatch, storage):
    w, r, leg = await setup(monkeypatch, 'sat')
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_swap(*args, **kwargs):
        started.set()
        await release.wait()
        return w.swap_for_payment_multi.return_value

    w.swap_for_payment_multi.side_effect = wait_for_swap
    first = asyncio.create_task(submit(w, r, leg, storage()))
    await asyncio.wait_for(started.wait(), 2)
    assert (await submit(w, r, leg, storage()))['state'] == 'exporting'
    with pytest.raises(ValueError, match='different terms'):
        await w.send_recoverable_sweep(storage(), ID, leg, recipient=w.pubkey_hex, relay=RELAY)
    release.set()
    result = await first
    assert result['state'] == 'submitted'
    with pytest.raises(KeyError):
        await r.resume_sweep(storage(), ID)
    with pytest.raises(ValueError, match='Wrong receiving'):
        await w.reconcile_sweep(storage(), ID, w)
    r.get_continuity_receipts = AsyncMock(return_value=[dict(event_id=result['event_id'], amount=99)])
    with pytest.raises(ValueError, match='Conflicting'):
        await w.reconcile_sweep(storage(), ID, r)
    assert storage().status(w, ID) == result
    w.swap_for_payment_multi.assert_awaited_once()


async def test_corrupt_or_missing_storage_fails_closed(monkeypatch, storage, tmp_path):
    w, r, leg = await setup(monkeypatch, 'sat')
    await submit(w, r, leg, storage())
    with sqlite3.connect(tmp_path / 'outbox.db') as db:
        db.execute("UPDATE transfers SET payload=x'00'")
    db.close()
    with pytest.raises(InvalidToken):
        await submit(w, r, leg, storage())
    with pytest.raises(sqlite3.OperationalError):
        TransferJournal(tmp_path / 'missing', Fernet.generate_key())
    w.swap_for_payment_multi.assert_awaited_once()


async def test_confirmed_wrong_net_is_never_credited(monkeypatch, storage):
    w, r, leg = await setup(monkeypatch, 'sat')
    result = await submit(w, r, leg, storage())
    r.accept_token = AsyncMock(return_value=('accepted less', 10))
    await r.sweep_ecash_transfers(event_id=result['event_id'], relays=[RELAY],
                                  since=0, advance_cursor=False, finalize=True)
    receipt, = await r.get_continuity_receipts()
    assert receipt['confirmed_amount'] == 10
    with pytest.raises(ValueError, match='Unverified'):
        await w.reconcile_sweep(storage(), ID, r)
    assert storage().status(w, ID)['state'] == 'submitted'


async def test_unreachable_relay_does_not_reserve_or_debit(monkeypatch, storage):
    w, r, leg = await setup(monkeypatch, 'sat')
    w._require_reachable_transfer_relays.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await submit(w, r, leg, storage())
    with pytest.raises(KeyError):
        storage().status(w, ID)
    w.swap_for_payment_multi.assert_not_awaited()


async def test_confirm_from_prepared_when_ack_missing(monkeypatch, storage):
    w, r, leg = await setup(monkeypatch, 'sat')
    publish = MemoryPool.publish

    def lost(pool, event):
        publish(pool, event)
        if event.kind == 1059:
            raise TimeoutError()

    monkeypatch.setattr(MemoryPool, 'publish', lost)
    with pytest.raises(TimeoutError):
        await submit(w, r, leg, storage())
    event_id = storage().status(w, ID)['event_id']
    r.accept_token = AsyncMock(return_value=('accepted', 11))
    await r.sweep_ecash_transfers(event_id=event_id, relays=[RELAY], since=0,
                                  advance_cursor=False, finalize=True)
    assert (await w.reconcile_sweep(storage(), ID, r))['state'] == 'confirmed'
    assert (await w.resume_sweep(storage(), ID))['state'] == 'confirmed'
    w.swap_for_payment_multi.assert_awaited_once()
    w.proofs = [proof(8, leg.input_keyset, '66')]
    next_leg, = await w.quote_cash_sweep(MINT)
    monkeypatch.setattr(MemoryPool, 'publish', publish)
    w.swap_for_payment_multi.return_value = [proof(n, leg.input_keyset, str(n)) for n in (1, 2, 4)]
    assert (await submit(w, r, next_leg, storage(), 'next'))['state'] == 'submitted'
