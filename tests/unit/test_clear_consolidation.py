"""Exercise real blinded swaps against a disposable mint and in-memory relay."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from acorn import clear_consolidation as cc
from acorn.acorn import CLEAR_RECEIPTS_LABEL, PENDING_SWAPS_LABEL, Acorn
from tests.unit import test_clear_split as split
from tests.unit.test_clear_split import notes, token
from tests.unit.test_sweep_restore import CLEAR

clear_case = split.case
lab = split.lab
pytestmark = pytest.mark.asyncio


async def seed(w, m, n, prefix="balance"):
    return await w.add_clear_proof_event(
        mint=m.url, unit=m.unit, proofs=notes(m, [1] * n, prefix)
    )


async def amounts(w, m):
    return sorted(p.amount for p in await w.get_clear_proofs(m.url, m.unit))


async def test_automatic_split_at_threshold(clear_case):
    m = clear_case.mint
    w = clear_case.account.open()
    await seed(w, m, 63)
    paid = await clear_case.pay()
    await w.wait_for_clear_consolidation()
    assert await amounts(w, m) == [64]
    assert paid.change == 9 and paid.charged == 1
    assert await clear_case.pay() == paid and m.count == 2
    assert len(await w.get_clear_transaction_history()) == 1
    assert not w.proofs and w.balance == 0
    records = await w._load_clear_proof_state()
    await w.delete_clear_proof_events([r["event_id"] for r in records])
    assert not await amounts(w, m)


async def test_automatic_receipt_and_replay(clear_case):
    w, m = clear_case.account.open(), clear_case.mint
    w.clear_consolidation_threshold = 4
    await seed(w, m, 3)
    event = "b" * 64
    receipt = {
        "event_id": event,
        "status": "pending",
        "mint": m.url,
        "unit": m.unit,
        "amount": 1,
        "token": token(m, notes(m, [1], "incoming")),
    }
    clear_case.account.info[CLEAR_RECEIPTS_LABEL] = json.dumps([receipt])
    w.swap_proofs = AsyncMock(return_value=notes(m, [1], "refreshed"))
    w._complete_pending_swap = AsyncMock()
    result = await w.accept_pending_clear_receipt(event)
    assert result["accepted"]
    await w.wait_for_clear_consolidation()
    assert await amounts(w, m) == [4]
    assert (await w.accept_pending_clear_receipt(event))["already_accepted"]
    assert (await w._load_clear_proof_state())[0]["state"].source_receipts == [event]
    assert m.count == 1


async def test_interrupted_swap_restores_after_restart(clear_case):
    w, m = clear_case.account.open(), clear_case.mint
    await seed(w, m, 64)
    m.interrupt = True
    with pytest.raises(httpx.ReadTimeout):
        await w.consolidate_clear_proofs(m.url, CLEAR, m.id)
    assert m.count == 1 and json.loads(clear_case.account.info[cc.LABEL])["swap"]
    w = clear_case.account.open()
    assert await w.consolidate_clear_proofs(m.url, CLEAR, m.id) == 1
    assert m.count == 1 and await amounts(w, m) == [64]
    assert json.loads(clear_case.account.info[cc.LABEL]) == {}


async def test_backlog(clear_case, monkeypatch):
    w, m = clear_case.account.open(), clear_case.mint
    handle = m.handle

    def larger_mint(request):
        if request.url.path == "/v1/keys/" + m.id:
            keys = {str(2**i): m.key.pubkey.serialize().hex() for i in range(16)}
            return httpx.Response(200, json={"keysets": [{"id": m.id, "keys": keys}]})
        if request.url.path == "/v1/swap":
            assert len(json.loads(request.content)["inputs"]) <= 128
        return handle(request)

    monkeypatch.setattr(m, "handle", larger_mint)
    for i in range(7):
        await seed(w, m, 149, str(i))
    count = await w.consolidate_clear_proofs(m.url, CLEAR, m.id)
    result = await amounts(w, m)
    assert count >= 8 and sum(result) == 1043 and len(result) < 64
    assert await w.consolidate_clear_proofs(m.url, CLEAR, m.id) == 0


@pytest.mark.parametrize(
    "condition", ["low", "disabled", "fee", "keyset", "pending", "restore", "receipt"]
)
async def test_skip(clear_case, condition):
    w, m = clear_case.account.open(), clear_case.mint
    event = "f" * 64
    n = 63 if condition == "low" else 64
    await w.add_clear_proof_event(
        mint=m.url, unit=m.unit, proofs=notes(m, [1] * n), source_receipts=[event]
    )
    if condition == "disabled":
        w.clear_consolidation_threshold = None
    if condition == "fee":
        m.rate = 1
    if condition == "pending":
        del w._load_pending_swaps
        clear_case.account.info[PENDING_SWAPS_LABEL] = '[{"status":"pending"}]'
    if condition == "receipt":
        clear_case.account.info[CLEAR_RECEIPTS_LABEL] = json.dumps(
            [{"event_id": event, "status": "pending"}]
        )
    if condition == "restore":
        m.supported = False
    if condition == "keyset":
        m.id = "01" + "cc" * 32
    cc.schedule(w, m.url, CLEAR, m.id)
    await w.wait_for_clear_consolidation()
    assert not m.count and await amounts(w, m) == [1] * n


@pytest.mark.parametrize("value", [False, 0, 1, 1.2, "64"])
async def test_invalid_threshold(value):
    with pytest.raises(ValueError, match="clear_consolidation_threshold"):
        Acorn(nsec="", clear_consolidation_threshold=value)


async def test_publication_failure_does_not_fail_payment(clear_case, monkeypatch):
    w, m = clear_case.account.open(), clear_case.mint
    await seed(w, m, 63)
    publish = cc.clear_split._publish

    async def interrupted(wallet, data):
        if m.count == 2:
            raise RuntimeError("relay unavailable")
        await publish(wallet, data)

    with monkeypatch.context() as patch:
        patch.setattr(cc.clear_split, "_publish", interrupted)
        paid = await clear_case.pay()
        await w.wait_for_clear_consolidation()
    assert paid.charged == 1 and paid.change == 9
    assert json.loads(clear_case.account.info[cc.LABEL])["event"]
    assert await clear_case.pay() == paid
    w = clear_case.account.open()
    assert await w.consolidate_clear_proofs(m.url, CLEAR, m.id) == 1
    assert m.count == 2 and await amounts(w, m) == [64]


async def test_reserved_record_excluded(clear_case):
    w, m = clear_case.account.open(), clear_case.mint
    proofs = notes(m, [1] * 64)
    proofs[0].reserved = True
    await w.add_clear_proof_event(mint=m.url, unit=m.unit, proofs=proofs)
    assert await w.consolidate_clear_proofs(m.url, CLEAR, m.id) == 0
    assert m.count == 0


async def test_cleanup_retry_does_not_republish(clear_case, monkeypatch):
    w, m = clear_case.account.open(), clear_case.mint
    await seed(w, m, 64)
    with monkeypatch.context() as patch:
        patch.setattr(
            w, "delete_clear_proof_events", AsyncMock(side_effect=TimeoutError)
        )
        with pytest.raises(TimeoutError):
            await w.consolidate_clear_proofs(m.url, CLEAR, m.id)
    assert await amounts(w, m) == [64]
    publish = AsyncMock()
    monkeypatch.setattr(cc.clear_split, "_publish", publish)
    w = clear_case.account.open()
    assert await w.consolidate_clear_proofs(m.url, CLEAR, m.id) == 1
    publish.assert_not_awaited()
    assert m.count == 1 and await amounts(w, m) == [64]
