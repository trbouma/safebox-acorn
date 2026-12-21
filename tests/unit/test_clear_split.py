"""Offline Clear payment/change recovery with real signatures and disposable keys."""

import asyncio
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet, InvalidToken

from acorn import clear_split
from acorn.b_dhke import hash_to_curve, verify
from acorn.clear_split import ClearSplitJournal, SplitPendingError
from acorn.models import Proof, TokenV3, TokenV3Token
from acorn.secp import PublicKey
from acorn.token_codec import decode_cashu_token, encode_cashu_token
from tests.unit.test_sweep_restore import CLEAR, Account, lab  # noqa: F401

pytestmark = pytest.mark.asyncio


def notes(mint, amounts, prefix="input"):
    proofs = []
    for i, amt in enumerate(amounts):
        secret = f"{prefix}-{i}"
        c = hash_to_curve(secret.encode()).mult(mint.key)
        proofs.append(Proof(id=mint.id, secret=secret, amount=amt, C=c.serialize().hex()))
    return proofs


def token(mint, proofs):
    return encode_cashu_token(
        TokenV3(token=[TokenV3Token(mint=mint.url, proofs=proofs)], unit=mint.unit), "cashuB"
    )


@pytest.fixture
def case(lab, tmp_path):  # noqa: F811
    mint = lab[0][CLEAR]
    mint.id = "01" + "ab" * 32
    mint.interrupt = False
    account = Account()
    path = tmp_path / "split.db"
    key = Fernet.generate_key()
    ClearSplitJournal(path, key, create=True)

    def reopen():
        return ClearSplitJournal(path, key)

    tender = token(mint, notes(mint, [8, 2]))

    async def pay(op="order", raw=tender, receiver=account, **kwargs):
        args = {
            "mint": mint.url,
            "unit": CLEAR,
            "keyset": mint.id,
            "price": 1,
            "max_tender": 10,
            "request_digest": "a" * 64,
        }
        return await receiver.open().accept_clear_payment_with_change(
            reopen(), op, raw, **(args | kwargs)
        )

    return SimpleNamespace(
        mint=mint, account=account, path=path, reopen=reopen, pay=pay, tender=tender
    )


async def test_split_and_spend_change(case):
    m = case.mint
    provider = case.account.open()
    existing = notes(m, [4], "existing")
    await provider.add_clear_proof_event(mint=m.url, unit=CLEAR, proofs=existing)
    result = await case.pay()
    assert (result.received, result.charged, result.change) == (10, 1, 9)
    assert result.change_token.startswith("cashuB") and result.change_token not in repr(result)
    returned = decode_cashu_token(result.change_token)
    assert returned.unit == CLEAR and returned.get_mints() == [m.url]
    earned = await provider.get_clear_proofs(m.url, CLEAR)
    assert sorted(p.amount for p in earned) == [1, 4]
    assert provider.balance == 0 and not provider.proofs
    assert sum(p.amount for p in returned.get_proofs()) == 9
    assert not {p.secret for p in returned.get_proofs()}.intersection(p.secret for p in earned)
    for p in earned + returned.get_proofs():
        assert p.id == m.id and verify(m.key, PublicKey(bytes.fromhex(p.C), raw=True), p.secret)
    assert (await provider.get_clear_transaction_history())[0]["amount"] == 1
    assert case.reopen().status(provider, "order") == "complete"
    for value in [case.tender, result.change_token, *[p.secret for p in returned.get_proofs()]]:
        assert value.encode() not in case.path.read_bytes()
    other = Account()
    next_result = await case.pay("second", result.change_token, receiver=other, price=2)
    assert next_result.change == 7
    assert sum(p.amount for p in await other.open().get_clear_proofs(m.url, CLEAR)) == 2
    assert await case.pay() == result and m.count == 2


@pytest.mark.parametrize("damage", [None, "partial", "duplicate", "amount", "state"])
async def test_lost_swap_response(case, damage):
    m = case.mint
    m.interrupt = True
    with pytest.raises(SplitPendingError):
        await case.pay(price=5)
    assert case.reopen().status(case.account.open(), "order") == "swapping"
    assert case.tender.encode() not in case.path.read_bytes()
    if damage:
        m.damage = damage
        with pytest.raises(SplitPendingError):
            await case.pay(price=5)
        assert not await case.account.open().get_clear_proofs(m.url, CLEAR)
        m.damage = None
    result = await case.pay(price=5)
    assert result.change == 5 and await case.pay(price=5) == result
    assert m.count == 1
    returned = decode_cashu_token(result.change_token).get_proofs()
    earned = await case.account.open().get_clear_proofs(m.url, CLEAR)
    assert sorted(p.amount for p in earned) == [1, 4]
    assert len({p.secret for p in earned + returned}) == 4


@pytest.mark.parametrize("failure", [1, 2])
async def test_reopen_after_relay_commit(case, monkeypatch, failure):
    real = clear_split._publish
    published = []

    async def interrupt(wallet, event):
        await real(wallet, event)
        published.append(event["id"])
        if len(published) == failure:
            raise TimeoutError()

    monkeypatch.setattr(clear_split, "_publish", interrupt)
    with pytest.raises(SplitPendingError):
        await case.pay()
    assert case.reopen().status(case.account.open(), "order") == "publishing"
    result = await case.pay()
    assert result.proof_event_id == published[0] and case.mint.count == 1
    assert len(await case.account.open().get_clear_transaction_history()) == 1
    assert len(await case.account.open().get_clear_proofs(case.mint.url, CLEAR)) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"price": 0},
        {"price": True},
        {"price": 10, "max_tender": 11},
        {"price": 11, "max_tender": 12},
        {"max_tender": 9},
        {"mint": "https://elsewhere.invalid"},
        {"unit": "sat"},
        {"keyset": "01" + "cd" * 32},
        {"request_digest": ""},
        {"raw": "cashuBbroken"},
    ],
)
async def test_bad_offer(case, changes):
    with pytest.raises(ValueError):
        await case.pay(**changes)
    assert case.mint.count == 0
    assert case.reopen().status(case.account.open(), "order") is None


async def test_fees_restore_and_duplicates(case):
    m = case.mint
    m.fee = 1
    with pytest.raises(ValueError, match="zero-fee"):
        await case.pay()
    m.fee = 0
    m.supported = False
    with pytest.raises(ValueError, match="restore"):
        await case.pay()
    m.supported = True
    with pytest.raises(ValueError, match="Duplicate"):
        await case.pay(raw=token(m, notes(m, [2]) * 2))
    own = notes(m, [8])
    await case.account.open().add_clear_proof_event(mint=m.url, unit=CLEAR, proofs=own)
    with pytest.raises(ValueError, match="existing"):
        await case.pay()
    assert m.count == 0


async def test_bind_request_and_proofs(case, monkeypatch):
    result = await case.pay()
    for changes in [{"price": 2}, {"request_digest": "b" * 64}, {"max_tender": 15}]:
        with pytest.raises(ValueError, match="original"):
            await case.pay(**changes)
    # Even if a mint returns stale UNSPENT data, overlapping batches cannot reserve.
    case.mint.spent.clear()
    with pytest.raises(ValueError, match="reserved"):
        await case.pay("overlap", token(case.mint, notes(case.mint, [8])))
    assert await case.pay() == result and case.mint.count == 1
    with pytest.raises(InvalidToken):
        ClearSplitJournal(case.path, Fernet.generate_key())


async def test_two_submitters(case, monkeypatch):
    prepare = clear_split._prepare
    barrier = asyncio.Barrier(2)

    async def together(*args):
        plan = await prepare(*args)
        await barrier.wait()
        return plan

    monkeypatch.setattr(clear_split, "_prepare", together)
    results = await asyncio.gather(case.pay(), case.pay(), return_exceptions=True)
    assert sum(isinstance(r, SplitPendingError) for r in results) == 1
    assert await case.pay() in results and case.mint.count == 1


async def test_agent_accepts_change_once_via_normal_receipt_path(case):
    agent = Account()
    result = await case.pay()
    wallet = agent.open()
    receipt = await wallet.stage_pasted_clear_token(result.change_token)
    accepted = await wallet.accept_pending_clear_receipt(receipt["event_id"])
    assert accepted["accepted"] and accepted["amount"] == 9
    replay = await case.pay()
    retry = agent.open()
    same = await retry.stage_pasted_clear_token(replay.change_token)
    assert same["event_id"] == receipt["event_id"]
    assert (await retry.accept_pending_clear_receipt(same["event_id"]))["already_accepted"]
    assert sum(p.amount for p in await retry.get_clear_proofs(case.mint.url, CLEAR)) == 9
    assert case.mint.count == 2


async def test_checkpoint_failure_prevents_swap(case, monkeypatch):
    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(ClearSplitJournal, "_save", fail)
    with pytest.raises(OSError):
        await case.pay()
    assert case.mint.count == 0 and case.reopen().status(case.account.open(), "order") is None


async def test_unconfirmed_submission_never_resubmits(case, monkeypatch):
    import httpx

    original = case.mint.handle
    attempts = []

    def drop(req):
        if req.url.path == "/v1/swap":
            attempts.append(1)
            raise httpx.ReadTimeout("lost before commitment")
        return original(req)

    monkeypatch.setattr(case.mint, "handle", drop)
    for _ in range(2):
        with pytest.raises(SplitPendingError):
            await case.pay()
    assert len(attempts) == 1 and case.mint.count == 0
    assert case.reopen().status(case.account.open(), "order") == "swapping"
