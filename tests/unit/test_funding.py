"""Exact funding with disposable balances, signed swaps and a reopened SQLite outbox."""
from dataclasses import replace

import pytest

from acorn.acorn import AmbiguousSwapError
from acorn.outbox import TransferJournal
from tests.unit.test_sweep_restore import Account, CASH, CLEAR, RELAY, balance, lab, prepare

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("unit", [CASH, CLEAR])]


async def quote(source, mint, amount, limit):
    if mint.unit == CASH:
        return await source.open().quote_cash_funding(mint.url, amount, max_fee=limit)
    return await source.open().quote_clear_funding(mint.url, mint.unit, amount, max_fee=limit)


async def send(journal, source, target, plan, ref="gift"):
    return await source.open().send_recoverable_funding(
        journal(), ref, plan, recipient=target.open().pubkey_hex, relay=RELAY)


@pytest.mark.parametrize("failure", ["none", "lost", "written"])
async def test_exact_funding(lab, unit, failure, monkeypatch):
    _, journal = lab
    mint, a, b, _ = await prepare(lab, unit)
    # Cash gross 8 split into 2,2,4 and change 7. Clear splits into two 8s.
    amount, fees, remaining = (5, 4, 7) if unit == CASH else (8, 0, 8)
    plan = await quote(a, mint, amount, fees)
    assert (plan.total_fee, plan.debit, plan.change, plan.residual) == (
        fees, amount + fees, remaining, remaining)
    assert mint.count == 0 and await balance(a, mint) == 16
    mint.interrupt = failure == "lost"
    if failure == "written":
        original = TransferJournal._advance

        def stop(self, row, state, **kw):
            if state == "exported":
                raise InterruptedError("after wallet write")
            return original(self, row, state, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(TransferJournal, "_advance", stop)
            with pytest.raises(InterruptedError):
                await send(journal, a, b, plan)
        assert await balance(a, mint) == remaining
    elif failure == "lost":
        with pytest.raises(AmbiguousSwapError):
            await send(journal, a, b, plan)
        mint.damage = "partial"
        with pytest.raises(RuntimeError):
            await a.open().resume_sweep(journal(), "gift")
        assert journal().status(a.open(), "gift")["state"] == "swapping"
        mint.damage = None
    else:
        assert (await send(journal, a, b, plan))["state"] == "submitted"

    result = await a.open().resume_sweep(journal(), "gift")
    assert result["state"] == "submitted"
    assert await send(journal, a, b, plan) == result
    assert mint.count == 1 and await balance(a, mint) == remaining
    assert await balance(b, mint) == 0
    receiver = b.open()
    query = dict(event_id=result["event_id"], since=0, relays=[RELAY], advance_cursor=False)
    if unit == CASH:
        await receiver.sweep_ecash_transfers(**query, finalize=True)
        history = a.history
        change = a.cash
    else:
        await receiver.sweep_clear_transfers(**query)
        await receiver.accept_pending_clear_receipt(result["event_id"])
        history = await a.open().get_clear_transaction_history()
        change = await a.open().get_clear_proofs(mint.url, unit)
    assert len(history) == 1
    assert not {a.open()._canonical_proof_y(p) for p in change} & mint.spent
    confirmed = await a.open().reconcile_sweep(journal(), "gift", b.open())
    assert confirmed["state"] == "confirmed"
    assert await a.open().resume_sweep(journal(), "gift") == confirmed
    assert await balance(b, mint) == amount
    assert await balance(a, mint) == remaining
    assert mint.count == 2


async def test_funding_approval(lab, unit):
    _, journal = lab
    mint, a, b, _ = await prepare(lab, unit)
    for amount, limit in [(0, 0), (True, 0), (1, -1), (17, 10), (1, False)]:
        with pytest.raises(ValueError):
            await quote(a, mint, amount, limit)
    if unit == CASH:
        with pytest.raises(ValueError):
            await quote(a, mint, 5, 3)
    plan = await quote(a, mint, 5, 4)
    with pytest.raises(ValueError):
        await send(journal, a, b, replace(plan, selected_amount=100))
    mint.fee = 1 - mint.fee
    with pytest.raises(ValueError):
        await send(journal, a, b, plan)
    assert mint.count == 0 and await balance(a, mint) == 16
    with pytest.raises(KeyError):
        journal().status(a.open(), "gift")


async def test_frozen_input_and_destination(lab, unit):
    _, journal = lab
    mint, a, b, _ = await prepare(lab, unit)
    plan = await quote(a, mint, 3, 4)
    with pytest.raises(AmbiguousSwapError):
        await send(journal, a, b, plan)
    with pytest.raises(ValueError):
        await send(journal, a, Account(), plan)
    with pytest.raises(ValueError):
        await send(journal, a, b, plan, ref="other")
    with pytest.raises(ValueError):
        await send(journal, a, b, replace(plan, max_fee=9))
    assert mint.count == 1


async def test_keep_unselected_inputs_and_reject_stale_quote(lab, unit):
    from acorn.b_dhke import hash_to_curve
    from acorn.models import Proof

    _, journal = lab
    mint, a, b, _ = await prepare(lab, unit)
    stale = await quote(a, mint, 3, 2)
    secret = "second-" + unit
    point = hash_to_curve(secret.encode()).mult(mint.key)
    small = Proof(id=mint.id, amount=8, secret=secret, C=point.serialize().hex())
    if unit == CASH:
        a.cash.append(small)
    else:
        await a.open().add_clear_proof_event(mint=mint.url, unit=unit, proofs=[small],
                                             source_receipts=["a" * 64])
    with pytest.raises(ValueError, match="changed"):
        await send(journal, a, b, stale)
    assert mint.count == 0
    plan = await quote(a, mint, 3, 2)
    assert plan.selected_amount == 8 and plan.balance == 24
    assert plan.residual == 24 - plan.debit
    with pytest.raises(AmbiguousSwapError):
        await send(journal, a, b, plan)
    # A transiently incomplete source view must not replace untouched funds.
    if unit == CASH:
        missing = a.cash.pop(0)
        with pytest.raises(RuntimeError, match="inventory"):
            await a.open().resume_sweep(journal(), "gift")
        a.cash.append(missing)
    assert (await a.open().resume_sweep(journal(), "gift"))["state"] == "submitted"
    assert await balance(a, mint) == plan.residual
    assert mint.count == 1
    if unit == CLEAR:
        records = await a.open()._load_clear_proof_state()
        assert records[0]["state"].source_receipts == ["a" * 64]


async def test_missing_restore_support(lab, unit):
    _, journal = lab
    mint, a, b, _ = await prepare(lab, unit)
    plan = await quote(a, mint, 3, 2)
    mint.supported = False
    with pytest.raises(ValueError, match="NUT-09"):
        await send(journal, a, b, plan)
    assert mint.count == 0 and await balance(a, mint) == 16
    with pytest.raises(KeyError):
        journal().status(a.open(), "gift")


async def test_spend_only_retained_change_on_next_gift(lab, unit):
    _, journal = lab
    mint, a, b, _ = await prepare(lab, unit)
    mint.interrupt = False
    remaining = 16
    for index, target in enumerate([b, Account()]):
        ref = f"gift-{index}"
        plan = await quote(a, mint, 3, 4)
        assert plan.balance == remaining
        result = await send(journal, a, target, plan, ref)
        receiver = target.open()
        query = dict(event_id=result["event_id"], since=0, relays=[RELAY], advance_cursor=False)
        if unit == CASH:
            await receiver.sweep_ecash_transfers(**query, finalize=True)
        else:
            await receiver.sweep_clear_transfers(**query)
            await receiver.accept_pending_clear_receipt(result["event_id"])
        assert (await a.open().reconcile_sweep(journal(), ref, target.open()))["state"] == "confirmed"
        remaining -= plan.debit
        assert await balance(a, mint) == remaining
        assert await balance(target, mint) == 3
    assert await balance(b, mint) == 3 and mint.count == 4
