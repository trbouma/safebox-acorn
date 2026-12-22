"""Offline sat split tests with disposable signatures, relay and encrypted journal."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet, InvalidToken

from acorn import clear_split, incoming
from acorn.cash_split import CashSplitJournal, SplitPendingError
from acorn.clear_split import ClearSplitJournal
from acorn.token_codec import decode_cashu_token
from tests.unit.test_clear_split import notes, token
from tests.unit.test_sweep_restore import CASH, CLEAR, Account, MemoryPool, lab  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture
def case(lab, tmp_path):  # noqa: F811
    m = lab[0][CASH]
    m.id = "01" + "ab" * 32
    m.rate = 100
    m.interrupt = False
    account = Account()
    path = tmp_path / "sat.db"
    key = Fernet.generate_key()
    CashSplitJournal(path, key, create=True)

    def reopen():
        return CashSplitJournal(path, key)

    def wallet(receiver=account):
        w = receiver.open()
        w.max_proof_event_size = 16384
        # Use the normal NIP-60 proof reader against the in-memory relay.
        del w._load_proofs
        del w.get_tx_history
        return w

    tender = token(m, notes(m, [64, 32, 4]))

    async def pay(op="first", raw=tender, w=None, **kwargs):
        offer = {
            "mint": m.url,
            "keyset": m.id,
            "price": 21,
            "max_tender": 100,
            "max_fee": 1,
            "request_digest": "a" * 64,
        }
        return await (w or wallet()).accept_cash_payment_with_change(
            reopen(), op, raw, **(offer | kwargs)
        )

    return SimpleNamespace(
        m=m,
        reopen=reopen,
        path=path,
        key=key,
        wallet=wallet,
        tender=tender,
        pay=pay,
        clear=lab[0][CLEAR],
    )


async def test_roundtrip_and_reuse(case):
    m = case.m
    w = case.wallet()
    w.known_mints[m.id] = m.url
    existing = notes(m, [8], "old")
    MemoryPool.events.append(
        incoming.validate_event(w, incoming.proofs_event(w, existing), 7375)
    )
    original = MemoryPool.events[0].id
    result = await case.pay(w=w)
    assert (result.received, result.charged, result.fee, result.change) == (
        100,
        21,
        1,
        78,
    )
    assert w.balance == 29 and original in w.proof_event_ids
    assert set(result.proof_event_ids).issubset(w.proof_event_ids)
    change = decode_cashu_token(result.change_token)
    assert change.unit == "sat" and change.get_mints() == [m.url]
    assert sum(p.amount for p in change.get_proofs()) == 78
    assert not {p.secret for p in w.proofs}.intersection(
        p.secret for p in change.get_proofs()
    )
    assert result.change_token not in repr(result)
    assert result.change_token.encode() not in case.path.read_bytes()
    assert case.tender.encode() not in case.path.read_bytes()
    assert case.reopen().status(w, "first") == "complete"
    history = await w.get_tx_history()
    assert len(history) == 1
    assert history[0]["amount"] == 21 and history[0]["fees"] == 1
    assert history[0]["tx_type"] == "C"
    other = case.wallet(Account())
    again = await case.pay("second", result.change_token, w=other)
    assert (again.received, again.fee, again.change, other.balance) == (78, 1, 56, 21)
    assert await case.pay() == result and m.count == 2
    await w._load_proofs()
    assert w.balance == 29


@pytest.mark.parametrize(
    "rate,fee", [(0, 0), (1, 1), (100, 1), (333, 1), (334, 2), (1000, 3)]
)
async def test_round_once_per_swap(case, rate, fee):
    case.m.rate = rate
    result = await case.pay(max_fee=fee)
    assert result.fee == fee and result.change == 79 - fee


@pytest.mark.parametrize(
    "args",
    [
        {"max_fee": 0},
        {"max_fee": -1},
        {"max_fee": True},
        {"max_fee": None},
        {"price": 99},
        {"price": 100, "max_tender": 101},
        {"price": 0},
        {"max_tender": 99},
        {"keyset": "0011223344556677"},
        {"mint": "https://other.invalid"},
        {"request_digest": ""},
        {"raw": "cashuBbroken"},
    ],
)
async def test_invalid_offer_never_reserves(case, args):
    with pytest.raises(ValueError):
        await case.pay(**args)
    assert case.m.count == 0 and case.reopen().status(case.wallet(), "first") is None


async def test_wrong_asset_duplicates_owned_and_unrestorable(case):
    m = case.m
    for raw in (
        token(case.clear, notes(case.clear, [32])),
        token(m, notes(m, [32]) * 2),
        token(m, notes(m, [33])),
    ):
        with pytest.raises(ValueError):
            await case.pay(raw=raw)
    w = case.wallet()
    w.known_mints[m.id] = m.url
    owned = incoming.proofs_event(w, notes(m, [64]))
    MemoryPool.events.append(incoming.validate_event(w, owned, 7375))
    with pytest.raises(ValueError, match="existing"):
        await case.pay()
    MemoryPool.events.clear()
    m.supported = False
    with pytest.raises(ValueError, match="restore"):
        await case.pay()
    assert m.count == 0


@pytest.mark.parametrize("damage", ["partial", "duplicate", "amount", "state"])
async def test_committed_swap_lost_response(case, damage):
    m = case.m
    m.interrupt = True
    # Equal price and change must recover into separate sets even if reordered.
    args = {"raw": token(m, notes(m, [32, 8, 2, 1]))}
    with pytest.raises(SplitPendingError):
        await case.pay(**args)
    assert case.reopen().status(case.wallet(), "first") == "swapping"
    m.damage = damage
    with pytest.raises(SplitPendingError):
        await case.pay(**args)
    assert not MemoryPool.events
    m.damage = None
    m.rate = 1000
    recovered = await case.pay(**args)
    assert recovered.fee == 1 and recovered.change == 21 and m.count == 1
    w = case.wallet()
    await w._load_proofs()
    assert w.balance == 21
    returned = decode_cashu_token(recovered.change_token).get_proofs()
    assert len({p.secret for p in w.proofs + returned}) == 6
    assert await case.pay(**args) == recovered


@pytest.mark.parametrize("lost", [7375, 7377])
async def test_interrupted_relay_commit(case, monkeypatch, lost):
    real = clear_split._publish

    async def interrupt(w, event):
        await real(w, event)
        if event["kind"] == lost:
            raise TimeoutError

    monkeypatch.setattr(clear_split, "_publish", interrupt)
    with pytest.raises(SplitPendingError):
        await case.pay()
    assert case.reopen().status(case.wallet(), "first") == "publishing"
    monkeypatch.setattr(clear_split, "_publish", real)
    w = case.wallet()
    result = await case.pay(w=w)
    assert w.balance == 21 and result.change == 78 and case.m.count == 1
    assert len([e for e in MemoryPool.events if e.kind == 7375]) == 1
    assert len(await w.get_tx_history()) == 1


async def test_overlap_and_intent_binding(case):
    result = await case.pay()
    for args in [
        {"max_fee": 2},
        {"price": 22},
        {"request_digest": "b" * 64},
        {"raw": token(case.m, notes(case.m, [64]))},
    ]:
        with pytest.raises(ValueError, match="original"):
            await case.pay(**args)
    case.m.spent.clear()
    with pytest.raises(ValueError, match="reserved"):
        await case.pay("overlap", token(case.m, notes(case.m, [64])))
    assert await case.pay() == result and case.m.count == 1
    with pytest.raises(InvalidToken):
        CashSplitJournal(case.path, Fernet.generate_key())
    with pytest.raises(ValueError, match="Wrong split journal"):
        ClearSplitJournal(case.path, case.key)


async def test_ambiguous_request_does_not_resubmit(case, monkeypatch):
    handle = case.m.handle
    attempts = []

    def drop(req):
        if req.url.path == "/v1/swap":
            attempts.append(1)
            raise httpx.ReadTimeout("lost")
        return handle(req)

    monkeypatch.setattr(case.m, "handle", drop)
    for _ in range(2):
        with pytest.raises(SplitPendingError):
            await case.pay()
    assert attempts == [1] and case.m.count == 0
    assert case.reopen().status(case.wallet(), "first") == "swapping"


async def test_concurrent_submissions(case, monkeypatch):
    real = clear_split._prepare_swap
    barrier = asyncio.Barrier(2)

    async def together(*args, **kwargs):
        plan = await real(*args, **kwargs)
        await barrier.wait()
        return plan

    monkeypatch.setattr(clear_split, "_prepare_swap", together)
    results = await asyncio.gather(case.pay(), case.pay(), return_exceptions=True)
    assert sum(isinstance(x, SplitPendingError) for x in results) == 1
    assert await case.pay() in results and case.m.count == 1


async def test_spent_before_publication_ack_stays_pending(case, monkeypatch):
    real = clear_split._publish

    async def lose_ack(w, event):
        await real(w, event)
        raise TimeoutError

    monkeypatch.setattr(clear_split, "_publish", lose_ack)
    with pytest.raises(SplitPendingError):
        await case.pay()
    w = case.wallet()
    await w._load_proofs()
    assert w.balance == 21
    case.m.spent.update(w._canonical_proof_y(p) for p in w.proofs)
    MemoryPool.events.clear()
    monkeypatch.setattr(clear_split, "_publish", real)
    with pytest.raises(SplitPendingError):
        await case.pay()
    assert not MemoryPool.events and case.m.count == 1
    assert case.reopen().status(w, "first") == "publishing"


async def test_legacy_keyset_and_small_relay_batches(case):
    m = case.m
    m.id = "0011223344556677"
    w = case.wallet()
    w.max_proof_event_size = 500
    result = await case.pay(raw=token(m, notes(m, [64, 32, 4])), keyset=m.id, w=w)
    assert len(result.proof_event_ids) == 3
    assert w.balance == 21 and result.change == 78


async def test_tiny_event_limit_rejected_before_swap(case):
    w = case.wallet()
    w.max_proof_event_size = 50
    with pytest.raises(ValueError, match="payload"):
        await case.pay(w=w)
    assert case.m.count == 0 and case.reopen().status(w, "first") is None


async def test_checkpoint_failure_never_spends(case, monkeypatch):
    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(CashSplitJournal, "_save", fail)
    with pytest.raises(OSError):
        await case.pay()
    assert case.m.count == 0 and case.reopen().status(case.wallet(), "first") is None
