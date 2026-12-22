"""Rehearse a lost swap response between disposable Acorns without network I/O."""
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from stroma import Keys

from acorn import acorn as module
from acorn.acorn import AmbiguousSwapError
from acorn.b_dhke import hash_to_curve, step2_bob, verify
from acorn.models import Proof
from acorn.outbox import TransferJournal
from acorn.secp import PrivateKey, PublicKey
from tests.unit.test_accept_token import wallet_with_key
from tests.unit.test_clear_wallet_state import MemoryPool

RELAY = "wss://test.invalid"
CASH = "sat"
CLEAR = "cmu-00aabbccddeeff11"
pytestmark = pytest.mark.asyncio


class LocalMint:
    """Single keyset, real blinded signatures, spent-state checks and NUT-09."""

    def __init__(self, unit):
        self.unit = unit
        self.id = "0011223344556677" if unit == CASH else CLEAR[4:]
        self.url = "https://" + unit + ".invalid"
        self.key = PrivateKey()
        self.fee = int(unit == CASH)
        self.rate = None
        self.spent = set()
        self.signed = {}
        self.count = 0
        self.supported = True
        self.interrupt = True
        self.damage = None

    @property
    def input_fee_ppk(self):
        return self.fee * 1000 if self.rate is None else self.rate

    def seed(self):
        secret = "disposable-" + self.unit
        point = hash_to_curve(secret.encode()).mult(self.key)
        return Proof(id=self.id, amount=16, secret=secret, C=point.serialize().hex())

    def handle(self, request):
        def response(**data):
            return httpx.Response(200, json=data)
        assert str(request.url).startswith(self.url + "/")
        path = request.url.path
        if path == "/v1/info":
            return response(nuts={"9": {"supported": self.supported}})
        if path == "/v1/keysets":
            return response(keysets=[dict(id=self.id, unit=self.unit, active=True,
                                          input_fee_ppk=self.input_fee_ppk)])
        if path == "/v1/keys/" + self.id:
            keys = {str(2**n): self.key.pubkey.serialize().hex() for n in range(8)}
            return response(keysets=[dict(id=self.id, keys=keys)])
        body = json.loads(request.content)
        if path == "/v1/checkstate":
            states = [dict(Y=y, state="SPENT" if y in self.spent else "UNSPENT")
                      for y in body["Ys"]]
            if self.damage == "state":
                states[0]["state"] = "PENDING"
            return response(states=states)
        outputs = body["outputs"]
        if path == "/v1/restore":
            assert set(body) == {"outputs"}
            assert all(set(o) == {"id", "amount", "B_"} for o in outputs)
            found = [o for o in reversed(outputs) if o["B_"] in self.signed]
            if self.damage == "partial":
                found.pop()
            if self.damage == "duplicate":
                found[-1] = found[0]
            signatures = [self.signed[o["B_"]] for o in found]
            if self.damage == "amount":
                signatures[0] = dict(signatures[0], amount=128)
            return response(outputs=found, signatures=signatures)
        assert path == "/v1/swap"
        if self.interrupt:
            assert all(set(o) == {"id", "amount", "B_"} for o in outputs)
        ys = set()
        for p in body["inputs"]:
            assert p["id"] == self.id
            assert verify(self.key, PublicKey(bytes.fromhex(p["C"]), raw=True), p["secret"])
            y = hash_to_curve(p["secret"].encode()).serialize().hex()
            assert y not in self.spent and y not in ys
            ys.add(y)
        assert sum(p["amount"] for p in body["inputs"]) == (
            sum(o["amount"] for o in outputs) + (len(ys) * self.input_fee_ppk + 999) // 1000)
        for o in outputs:
            assert o["id"] == self.id and o["B_"] not in self.signed
            point = PublicKey(bytes.fromhex(o["B_"]), raw=True)
            signature, _, _ = step2_bob(point, self.key)
            self.signed[o["B_"]] = dict(id=self.id, amount=o["amount"], C_=signature.serialize().hex())
        self.spent.update(ys)
        self.count += 1
        if self.interrupt:
            self.interrupt = False
            raise httpx.ReadTimeout("committed at mint, reply lost")
        return response(signatures=[self.signed[o["B_"]] for o in outputs])


class Account:
    """Keep disposable identity and wallet storage across Acorn restarts."""

    def __init__(self):
        self.keys = Keys()
        self.info = {}
        self.cash = []
        self.history = []

    def open(self):
        w = wallet_with_key()
        w.k = self.keys
        w.privkey_hex = self.keys.private_key_hex()
        w.privkey_bech32 = self.keys.private_key_bech32()
        w.pubkey_hex = self.keys.public_key_hex()
        w.home_relay = RELAY
        w.proofs = list(self.cash)
        w.balance = sum(p.amount for p in w.proofs)
        w.known_mints = {p.id: "https://sat.invalid" for p in w.proofs}
        del w._keyset_input_fee_ppk
        w._preflight_proof_persistence = AsyncMock()
        w._require_reachable_transfer_relays = AsyncMock(return_value=[RELAY])
        w.get_wallet_info = AsyncMock(side_effect=lambda label, **kw: self.info.get(label))
        w.set_wallet_info = AsyncMock(side_effect=lambda label, value, **kw: self.info.update({label: value}))
        w.get_tx_history = AsyncMock(side_effect=lambda: self.history)
        w.add_tx_history = AsyncMock(side_effect=lambda **entry: self.history.append(entry))
        w._load_proofs = AsyncMock(side_effect=lambda: setattr(w, 'proofs', list(self.cash)))
        w.write_proofs = AsyncMock(side_effect=lambda: setattr(self, 'cash', list(w.proofs)))
        w.add_proofs_obj = AsyncMock(side_effect=lambda proofs, **kw: self.cash.extend(proofs))
        return w


@pytest.fixture
def lab(monkeypatch, tmp_path):
    monkeypatch.setattr(module, "ClientPool", MemoryPool)
    monkeypatch.setattr(MemoryPool, "events", [])
    mints = {unit: LocalMint(unit) for unit in (CASH, CLEAR)}
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: mints[req.url.host.split('.')[0]].handle(req))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    key = Fernet.generate_key()
    path = tmp_path / "outbox"
    TransferJournal(path, key, create=True)
    return mints, lambda: TransferJournal(path, key)


async def prepare(lab, unit):
    mints, journal = lab
    mint = mints[unit]
    sender, receiver = Account(), Account()
    if unit == CASH:
        sender.cash.append(mint.seed())
        leg, = await sender.open().quote_cash_sweep(mint.url)
    else:
        await sender.open().add_clear_proof_event(mint=mint.url, unit=unit, proofs=[mint.seed()])
        leg, = await sender.open().quote_clear_sweep(mint.url, unit)
    return mint, sender, receiver, leg


async def balance(account, mint):
    w = account.open()
    if mint.unit == CASH:
        return sum(p.amount for p in w.proofs)
    return sum(p.amount for p in await w.get_clear_proofs(mint.url, mint.unit))


@pytest.mark.parametrize("unit", [CASH, CLEAR])
async def test_lost_swap_and_restarted_delivery(lab, unit):
    _, journal = lab
    mint, a, b, leg = await prepare(lab, unit)
    assert await balance(a, mint) == 16
    with pytest.raises(AmbiguousSwapError):
        await a.open().send_recoverable_sweep(journal(), "one", leg,
                                              recipient=b.open().pubkey_hex, relay=RELAY)
    assert journal().status(a.open(), "one")["state"] == "swapping"
    assert mint.count == 1 and not any(e.kind == 1059 for e in MemoryPool.events)
    sent = await a.open().resume_sweep(journal(), "one")
    assert sent["state"] == "submitted" and mint.count == 1
    assert await balance(a, mint) == 0
    assert await balance(b, mint) == 0
    receiver = b.open()
    query = dict(since=0, event_id=sent["event_id"], advance_cursor=False, relays=[RELAY])
    if unit == CASH:
        await receiver.sweep_ecash_transfers(**query, finalize=False)
        await receiver.reconcile_continuity_receipts()
    else:
        await receiver.sweep_clear_transfers(**query)
        await receiver.accept_pending_clear_receipt(sent["event_id"])
    assert (await a.open().reconcile_sweep(journal(), "one", b.open()))["state"] == "confirmed"
    assert (await a.open().resume_sweep(journal(), "one"))["state"] == "confirmed"
    assert await balance(b, mint) == (11 if unit == CASH else 16)
    assert await balance(b, mint) + leg.sender_fee + leg.receiver_fee == 16
    assert mint.count == 2  # one sender swap and one independent recipient refresh


@pytest.mark.parametrize("damage", ["partial", "duplicate", "amount", "state"])
async def test_bad_restore_keeps_journal_and_never_reswaps(lab, damage):
    _, journal = lab
    mint, a, b, leg = await prepare(lab, CASH)
    with pytest.raises(AmbiguousSwapError):
        await a.open().send_recoverable_sweep(journal(), "one", leg,
                                              recipient=b.open().pubkey_hex, relay=RELAY)
    mint.damage = damage
    with pytest.raises(RuntimeError):
        await a.open().resume_sweep(journal(), "one")
    assert mint.count == 1 and not any(e.kind == 1059 for e in MemoryPool.events)
    assert journal().status(a.open(), "one")["state"] == "swapping"
    mint.damage = None
    assert (await a.open().resume_sweep(journal(), "one"))["state"] == "submitted"
    assert mint.count == 1


async def test_no_restore_support_no_swap(lab):
    _, journal = lab
    mint, a, b, leg = await prepare(lab, CLEAR)
    mint.supported = False
    with pytest.raises(ValueError, match="NUT-09"):
        await a.open().send_recoverable_sweep(journal(), "one", leg,
                                              recipient=b.open().pubkey_hex, relay=RELAY)
    assert mint.count == 0 and await balance(a, mint) == 16
    with pytest.raises(KeyError):
        journal().status(a.open(), "one")


@pytest.mark.parametrize("action", ["redeem", "return"])
async def test_mixed_gift_round_trip(lab, action):
    mints, journal = lab
    giver, gift, holder = Account(), Account(), Account()
    giver.cash.append(mints[CASH].seed())
    await giver.open().add_clear_proof_event(
        mint=mints[CLEAR].url, unit=CLEAR, proofs=[mints[CLEAR].seed()])
    target = holder if action == "redeem" else giver

    async def transfer(a, b, mint, name):
        source = a.open()
        if mint.unit == CASH:
            leg, = await source.quote_cash_sweep(mint.url)
        else:
            leg, = await source.quote_clear_sweep(mint.url, mint.unit)
        start_count = mint.count
        mint.interrupt = True
        ref = name + "-" + mint.unit
        with pytest.raises(AmbiguousSwapError):
            await source.send_recoverable_sweep(journal(), ref, leg,
                                                recipient=b.open().pubkey_hex, relay=RELAY)
        result = await a.open().resume_sweep(journal(), ref)
        receiver = b.open()
        query = dict(event_id=result["event_id"], relays=[RELAY], since=0, advance_cursor=False)
        if mint.unit == CASH:
            await receiver.sweep_ecash_transfers(**query, finalize=True)
        else:
            await receiver.sweep_clear_transfers(**query)
            await receiver.accept_pending_clear_receipt(result["event_id"])
        assert (await a.open().reconcile_sweep(journal(), ref, b.open()))["state"] == "confirmed"
        assert await balance(a, mint) == 0
        assert await balance(b, mint) == leg.recipient_amount
        assert mint.count == start_count + 2
        return leg.sender_fee + leg.receiver_fee

    fees = {}
    for unit, mint in mints.items():
        fees[unit] = await transfer(giver, gift, mint, "fund")
    assert await balance(gift, mints[CASH]) == 11
    assert await balance(gift, mints[CLEAR]) == 16
    for unit, mint in mints.items():
        fees[unit] += await transfer(gift, target, mint, action)
        assert await balance(target, mint) + fees[unit] == 16
        assert await balance(holder if target is giver else giver, mint) == 0
        assert mint.count == 4
    assert await balance(gift, mints[CASH]) == await balance(gift, mints[CLEAR]) == 0


@pytest.mark.parametrize("unit", [CASH, CLEAR])
async def test_crash_after_source_cleanup(lab, monkeypatch, unit):
    _, journal = lab
    mint, a, b, leg = await prepare(lab, unit)
    mint.interrupt = False
    advance = TransferJournal._advance

    def crash(self, row, state, **data):
        if state == "exported":
            raise InterruptedError("crash before token commit")
        return advance(self, row, state, **data)

    with monkeypatch.context() as patch:
        patch.setattr(TransferJournal, "_advance", crash)
        with pytest.raises(InterruptedError):
            await a.open().send_recoverable_sweep(journal(), "one", leg,
                                                  recipient=b.open().pubkey_hex, relay=RELAY)
    assert await balance(a, mint) == 0
    assert (await a.open().resume_sweep(journal(), "one"))["state"] == "submitted"
    history = a.history if unit == CASH else await a.open().get_clear_transaction_history()
    assert len(history) == 1 and mint.count == 1


async def test_failed_checkpoint_prevents_submission(lab, monkeypatch):
    _, journal = lab
    mint, a, b, leg = await prepare(lab, CASH)
    def fail(*args, **kwargs):
        raise OSError("unable to persist checkpoint")
    monkeypatch.setattr(TransferJournal, "_advance", fail)
    with pytest.raises(OSError):
        await a.open().send_recoverable_sweep(journal(), "one", leg,
                                              recipient=b.open().pubkey_hex, relay=RELAY)
    assert not mint.spent and mint.count == 0
