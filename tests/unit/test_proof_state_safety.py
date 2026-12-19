from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from stroma import Keys

from acorn import acorn as acorn_module
from acorn.acorn import Acorn
from acorn.b_dhke import legacy_hash_to_curve
from acorn.models import NIP60Proofs, Proof


def wallet_with_key() -> Acorn:
    wallet = object.__new__(Acorn)
    wallet.k = Keys(priv_k="11" * 32)
    wallet.pubkey_hex = wallet.k.public_key_hex()
    wallet.privkey_hex = wallet.k.private_key_hex()
    wallet.privkey_bech32 = wallet.k.private_key_bech32()
    wallet.home_relay = "ws://home:7777"
    wallet.relays = [wallet.home_relay]
    wallet.known_mints = {}
    wallet.proofs = []
    wallet.proof_event_ids = []
    wallet.balance = 0
    wallet.events = 0
    wallet.logger = logging.getLogger("proof-state-safety-test")
    wallet.handle = "proof-test-wallet"
    wallet._lock_acquired_at = None
    wallet._lock_owner = None
    wallet._lock_token = None
    wallet._lock_depth = 0
    wallet._process_wallet_lock = None
    return wallet


@pytest.mark.asyncio
async def test_discard_incompatible_proofs_preserves_wallet_and_clears_legacy_state():
    wallet = wallet_with_key()
    keyset = "legacy-keyset"
    legacy_proofs = [
        Proof(
            amount=1,
            id=keyset,
            secret="legacy-one",
            C="legacy-c-one",
            Y=legacy_hash_to_curve(b"legacy-one").serialize().hex(),
        ),
        Proof(
            amount=2,
            id=keyset,
            secret="legacy-two",
            C="legacy-c-two",
            Y=legacy_hash_to_curve(b"legacy-two").serialize().hex(),
        ),
    ]
    wallet.known_mints = {keyset: "https://mint.example"}
    wallet.acquire_lock = AsyncMock()
    wallet.release_lock = AsyncMock()
    wallet._preflight_proof_persistence = AsyncMock()
    wallet._async_delete_events_by_ids = AsyncMock(return_value={"verified": True})
    wallet.add_proofs_obj = AsyncMock()
    wallet.add_tx_history = AsyncMock()
    load_count = 0

    async def load_proofs():
        nonlocal load_count
        load_count += 1
        if load_count == 1:
            wallet.proofs = list(legacy_proofs)
            wallet.balance = 3
            wallet.proof_event_ids = ["legacy-event"]
        else:
            wallet.proofs = []
            wallet.balance = 0
            wallet.proof_event_ids = []

    wallet._load_proofs = AsyncMock(side_effect=load_proofs)

    result = await wallet.discard_incompatible_proofs(expected_amount=3)

    assert result["status"] == "OK"
    assert result["discarded"]["proof_count"] == 2
    assert result["discarded"]["amount"] == 3
    assert result["retained"] == {"proof_count": 0, "amount": 0}
    wallet.add_proofs_obj.assert_not_awaited()
    wallet._async_delete_events_by_ids.assert_awaited_once_with(
        ["legacy-event"],
        record_kind=7375,
        verify=True,
    )
    wallet.add_tx_history.assert_awaited_once()
    wallet.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_discard_incompatible_proofs_requires_exact_amount():
    wallet = wallet_with_key()
    proof = Proof(
        amount=8,
        id="legacy-keyset",
        secret="legacy-eight",
        C="legacy-c",
        Y=legacy_hash_to_curve(b"legacy-eight").serialize().hex(),
    )
    wallet.acquire_lock = AsyncMock()
    wallet.release_lock = AsyncMock()
    wallet._preflight_proof_persistence = AsyncMock()
    wallet._load_proofs = AsyncMock()
    wallet._async_delete_events_by_ids = AsyncMock()
    wallet.proofs = [proof]
    wallet.balance = 8
    wallet.proof_event_ids = ["legacy-event"]

    with pytest.raises(RuntimeError, match="expected 8 sats"):
        await wallet.discard_incompatible_proofs(expected_amount=7)

    wallet._async_delete_events_by_ids.assert_not_awaited()
    wallet.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_owned_wallet_lock_cannot_be_stolen_by_second_actor(monkeypatch):
    acorn_module._PROCESS_WALLET_LOCKS.clear()
    first = wallet_with_key()
    second = wallet_with_key()
    relay_state = {"lock": "FALSE"}

    async def get_wallet_info(label):
        return relay_state[label]

    async def set_wallet_info(label, label_info, **kwargs):
        relay_state[label] = label_info
        return {"status": "OK"}

    first.get_wallet_info = AsyncMock(side_effect=get_wallet_info)
    second.get_wallet_info = AsyncMock(side_effect=get_wallet_info)
    first.set_wallet_info = AsyncMock(side_effect=set_wallet_info)
    second.set_wallet_info = AsyncMock(side_effect=set_wallet_info)

    await first.acquire_lock(attempts=1)
    with pytest.raises(RuntimeError, match="Wallet is busy"):
        await second.acquire_lock(attempts=1)

    assert first._lock_token
    assert Acorn._parse_wallet_lock(relay_state["lock"])["active"] is True
    await first.release_lock()
    assert relay_state["lock"] == "FALSE"


@pytest.mark.asyncio
async def test_reconcile_spent_proofs_removes_only_mint_confirmed_spent(monkeypatch):
    wallet = wallet_with_key()
    keyset = "test-keyset"
    mint = "https://mint.example"
    spent = Proof(amount=2, id=keyset, secret="spent", C="spent-c", Y="spent-y")
    unspent = Proof(amount=4, id=keyset, secret="unspent", C="unspent-c", Y="unspent-y")
    wallet.proofs = [spent, unspent]
    wallet.balance = 6
    wallet.known_mints = {keyset: mint}
    wallet._load_proofs = AsyncMock()
    wallet.write_proofs = AsyncMock()
    wallet.check_proofs = AsyncMock(return_value={
        "status": "repair-recommended",
        "keysets": [{
            "keyset": keyset,
            "states": {"SPENT": {"proof_count": 1, "amount": 2}},
        }],
    })

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"states": [{"state": "SPENT"}, {"state": "UNSPENT"}]}

    class FakeHttpClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(acorn_module.httpx, "AsyncClient", FakeHttpClient)

    result = await wallet._reconcile_spent_proofs_locked()

    assert result == {"removed": 1, "amount": 2, "balance": 4}
    assert wallet.proofs == [unspent]
    wallet.write_proofs.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_stale_reconciliation_uses_narrow_locked_operation():
    wallet = wallet_with_key()
    wallet.acquire_lock = AsyncMock()
    wallet.release_lock = AsyncMock()
    wallet._require_resolved_pending_melts = AsyncMock()
    wallet._reconcile_spent_proofs_locked = AsyncMock(
        return_value={"removed": 1, "amount": 2, "balance": 4}
    )

    result = await wallet.reconcile_stale_proofs()

    assert result == {
        "status": "OK",
        "operation": "reconcile-stale-proofs",
        "removed": 1,
        "amount": 2,
        "balance": 4,
    }
    wallet.acquire_lock.assert_awaited_once()
    wallet._require_resolved_pending_melts.assert_awaited_once()
    wallet._reconcile_spent_proofs_locked.assert_awaited_once()
    wallet.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_stale_reconciliation_releases_lock_when_state_is_inconclusive():
    wallet = wallet_with_key()
    wallet.acquire_lock = AsyncMock()
    wallet.release_lock = AsyncMock()
    wallet._require_resolved_pending_melts = AsyncMock()
    wallet._reconcile_spent_proofs_locked = AsyncMock(
        side_effect=RuntimeError("Mint proof state is inconclusive; no proofs were removed")
    )

    with pytest.raises(RuntimeError, match="inconclusive"):
        await wallet.reconcile_stale_proofs()

    wallet.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_payment_pre_swap_check_ignores_incorrect_cached_proof_y(monkeypatch):
    wallet = wallet_with_key()
    keyset = "test-keyset"
    proof = Proof(
        amount=4,
        id=keyset,
        secret="legacy-proof-without-y",
        C="02" + "11" * 32,
        Y="02" + "ff" * 32,
    )
    wallet.known_mints = {keyset: "https://mint.example"}
    wallet._preflight_proof_persistence = AsyncMock()
    captured = {}

    class Response:
        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    class FakeHttpClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, url, **kwargs):
            return Response({"keysets": [{"id": keyset}]})

        async def post(self, url, **kwargs):
            captured["checkstate"] = kwargs["json"]
            return Response({"states": [{"state": "SPENT"}]})

    monkeypatch.setattr(acorn_module.httpx, "AsyncClient", FakeHttpClient)

    with pytest.raises(RuntimeError, match="Retry payment after wallet state refresh"):
        await wallet.swap_for_payment_multi(keyset, [proof], 4)

    expected_y = acorn_module.hash_to_curve(
        proof.secret.encode("utf-8")
    ).serialize().hex()
    assert captured["checkstate"] == {"Ys": [expected_y]}


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_paid", [False, True])
async def test_swap_for_payment_multi_subtracts_input_fee_from_outputs(monkeypatch, sender_paid):
    wallet = wallet_with_key()
    keyset = "fee-keyset"
    wallet.known_mints = {keyset: "https://mint.example"}
    wallet._preflight_proof_persistence = AsyncMock()
    wallet.add_proofs_obj = AsyncMock(return_value={"verified": True})
    proofs = [
        Proof(amount=64, id=keyset, secret="sixty-four", C="02" + "11" * 32),
        Proof(amount=16, id=keyset, secret="sixteen", C="02" + "22" * 32),
        Proof(amount=4, id=keyset, secret="four", C="02" + "33" * 32),
        Proof(amount=1, id=keyset, secret="one", C="02" + "44" * 32),
    ]
    captured = {}

    serialized_point = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
    dummy_point = SimpleNamespace(serialize=lambda: bytes.fromhex(serialized_point))
    monkeypatch.setattr(
        acorn_module,
        "step1_alice",
        lambda secret: (dummy_point, object(), dummy_point),
    )
    monkeypatch.setattr(acorn_module, "step3_alice", lambda *args: dummy_point)

    class Response:
        def __init__(self, payload=None, status_code=200, text=""):
            self._payload = payload or {}
            self.status_code = status_code
            self.text = text

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    lifecycle = []

    class FakeHttpClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            lifecycle.append("open")
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            lifecycle.append("close")
            return False

        async def get(self, url, **kwargs):
            lifecycle.append(url.split("/v1/")[1].split("/")[0])
            if url.endswith("/v1/keysets"):
                return Response(
                    {"keysets": [{"id": keyset, "active": True, "input_fee_ppk": 100}]}
                )
            return Response(
                {
                    "keysets": [
                        {
                            "keys": {
                                "1": serialized_point,
                                "2": serialized_point,
                                "4": serialized_point,
                                "8": serialized_point,
                                "16": serialized_point,
                                "32": serialized_point,
                            }
                        }
                    ]
                }
            )

        async def post(self, url, **kwargs):
            lifecycle.append(url.split("/v1/")[1].split("/")[0])
            if url.endswith("/v1/checkstate"):
                return Response({"states": [{"state": "UNSPENT"} for _ in proofs]})
            captured["swap"] = kwargs["json"]
            return Response(
                {
                    "signatures": [
                        {"amount": output["amount"], "C_": serialized_point}
                        for output in kwargs["json"]["outputs"]
                    ]
                }
            )

    monkeypatch.setattr(acorn_module.httpx, "AsyncClient", FakeHttpClient)

    quote = {"input_keyset":keyset,"output_keyset":keyset,"input_fee_ppk":100,
             "output_fee_ppk":100,"token_amount":21,"sender_fee":1,
             "denominations":[16,4,1]} if sender_paid else None
    replacements = await wallet.swap_for_payment_multi(keyset, proofs, 21, fee_quote=quote)
    assert lifecycle == ["open", "keysets", "checkstate", "swap", "keys", "close"]
    assert sorted(p.amount for p in replacements[:3]) == [1,4,16]
    if sender_paid:
        assert sum(p.amount for p in replacements[:3]) - 1 == 20

    assert sum(output["amount"] for output in captured["swap"]["outputs"]) == 84
    assert sum(proof.amount for proof in replacements) == 84
    wallet.add_proofs_obj.assert_awaited_once()


@pytest.mark.asyncio
async def test_write_proofs_rejects_same_balance_with_wrong_proof_identity():
    wallet = wallet_with_key()
    keyset = "test-keyset"
    expected = Proof(amount=4, id=keyset, secret="expected", C="expected-c", Y="expected-y")
    unexpected = Proof(amount=4, id=keyset, secret="unexpected", C="unexpected-c", Y="unexpected-y")
    wallet.proofs = [expected]
    wallet.balance = 4
    wallet.known_mints = {keyset: "https://mint.example"}
    wallet.add_proofs_obj = AsyncMock(return_value={"verified": True})
    wallet._async_delete_events_by_ids = AsyncMock()

    class MemoryPool:
        def __init__(self, relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, filters):
            return []

    async def load_unexpected():
        wallet.proofs = [unexpected]
        wallet.balance = 4

    wallet._load_proofs = AsyncMock(side_effect=load_unexpected)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
        monkeypatch.setattr(acorn_module.asyncio, "sleep", AsyncMock())
        with pytest.raises(RuntimeError, match="unexpected relay proofs"):
            await wallet.write_proofs()

    assert wallet.proofs == [expected]
    assert wallet.balance == 4


@pytest.mark.asyncio
async def test_load_proofs_ignores_events_referenced_by_authored_deletions(monkeypatch):
    wallet = wallet_with_key()
    keyset = "test-keyset"
    mint = "https://mint.example"
    stale = Proof(amount=32768, id=keyset, secret="stale", C="stale-c", Y="stale-y")
    current = Proof(amount=5, id=keyset, secret="current", C="current-c", Y="current-y")

    stale_event = SimpleNamespace(
        id="stale-event",
        kind=7375,
        tags=[],
        content=NIP60Proofs(mint=mint, proofs=[stale]).model_dump_json(),
    )
    current_event = SimpleNamespace(
        id="current-event",
        kind=7375,
        tags=[],
        content=NIP60Proofs(mint=mint, proofs=[current]).model_dump_json(),
    )
    deletion_event = SimpleNamespace(
        id="delete-stale",
        kind=5,
        tags=[["e", "stale-event"], ["k", "7375"]],
        content="",
    )

    class PlaintextNip44:
        def __init__(self, keys):
            pass

        def decrypt(self, content, pubkey):
            return content

    class MemoryPool:
        def __init__(self, relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, filters):
            kinds = set(filters[0].get("kinds", []))
            if kinds == {5}:
                return [deletion_event]
            return [stale_event, current_event]

    monkeypatch.setattr(acorn_module, "NIP44Encrypt", PlaintextNip44)
    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)

    await wallet._load_proofs()

    assert wallet.balance == 5
    assert [proof.secret for proof in wallet.proofs] == ["current"]
    assert wallet.proof_event_ids == ["current-event"]
    assert wallet.events == 1
    assert wallet.known_mints[keyset] == mint


@pytest.mark.asyncio
async def test_receive_maintenance_is_disabled_without_loading_or_swapping(monkeypatch):
    wallet = wallet_with_key()
    wallet._load_proofs = AsyncMock()
    wallet.swap_multi_each = AsyncMock()
    wallet.swap_multi_consolidate = AsyncMock()
    monkeypatch.setattr(acorn_module, "RECEIVE_PROOF_MAINTENANCE_ENABLED", False)

    await wallet._maybe_maintain_received_proofs("deposit", added_proof_count=3)

    wallet._load_proofs.assert_not_awaited()
    wallet.swap_multi_each.assert_not_awaited()
    wallet.swap_multi_consolidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_mint_proofs_updates_balance_after_verified_deposit(monkeypatch):
    wallet = wallet_with_key()
    wallet.home_mint = "https://mint.example"
    wallet.proofs = [
        Proof(
            amount=31,
            id="existing-keyset",
            secret="existing",
            C="existing-c",
            Y="existing-y",
        )
    ]
    wallet.balance = 31
    wallet.acquire_lock = AsyncMock()
    wallet.release_lock = AsyncMock()
    wallet._preflight_proof_persistence = AsyncMock()
    wallet.add_proofs_obj = AsyncMock(return_value={"verified": True})

    serialized_point = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
    dummy_point = SimpleNamespace(serialize=lambda: bytes.fromhex(serialized_point))
    monkeypatch.setattr(
        acorn_module,
        "step1_alice",
        lambda secret: (dummy_point, object(), dummy_point),
    )
    monkeypatch.setattr(acorn_module, "step3_alice", lambda *args: dummy_point)

    class Response:
        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    class FakeHttpClient:
        mint_payload = None

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, url, **kwargs):
            if url.endswith("/v1/keysets"):
                return Response(
                    {
                        "keysets": [
                            {
                                "id": "inactive-keyset",
                                "unit": "sat",
                                "active": False,
                            },
                            {
                                "id": "deposit-keyset",
                                "unit": "sat",
                                "active": True,
                            },
                        ]
                    }
                )
            return Response(
                {
                    "keysets": [
                        {
                            "keys": {
                                "1": serialized_point,
                                "4": serialized_point,
                                "16": serialized_point,
                            }
                        }
                    ]
                }
            )

        async def post(self, url, **kwargs):
            self.__class__.mint_payload = kwargs["json"]
            return Response(
                {
                    "signatures": [
                        {"amount": 1, "C_": serialized_point},
                        {"amount": 4, "C_": serialized_point},
                        {"amount": 16, "C_": serialized_point},
                    ]
                }
            )

    monkeypatch.setattr(acorn_module.httpx, "AsyncClient", FakeHttpClient)

    result = await wallet._mint_proofs("paid-quote", 21)

    assert result is True
    assert wallet.balance == 52
    assert sum(proof.amount for proof in wallet.proofs) == 52
    assert len(wallet.proofs) == 4
    assert wallet.known_mints["deposit-keyset"] == "https://mint.example"
    assert {output["id"] for output in FakeHttpClient.mint_payload["outputs"]} == {
        "deposit-keyset"
    }
    assert all("Y" not in output for output in FakeHttpClient.mint_payload["outputs"])
    wallet.add_proofs_obj.assert_awaited_once()
    persisted_proofs = wallet.add_proofs_obj.await_args.args[0]
    assert sum(proof.amount for proof in persisted_proofs) == 21
    assert wallet.add_proofs_obj.await_args.kwargs == {"verify": True}
    wallet.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_swap_each_persists_first_replacement_before_later_failure(monkeypatch):
    wallet = wallet_with_key()
    keyset = "test-keyset"
    mint = "https://mint.example"
    wallet.proofs = [
        Proof(amount=1, id=keyset, secret="one", C="one-c", Y="one-y"),
        Proof(amount=1, id=keyset, secret="two", C="two-c", Y="two-y"),
    ]
    wallet.known_mints = {keyset: mint}
    wallet.proof_event_ids = ["source-event"]
    wallet.acquire_lock = AsyncMock()
    wallet.release_lock = AsyncMock()
    wallet._preflight_proof_persistence = AsyncMock()
    wallet._require_resolved_pending_melts = AsyncMock()
    wallet.proof_safety_audit = AsyncMock(
        return_value={"safe_to_swap": True, "reason": "ok"}
    )
    wallet.add_proofs_obj = AsyncMock(return_value={"verified": True})
    wallet._async_delete_events_by_ids = AsyncMock()

    async def load_existing_proofs():
        wallet.proofs = [
            Proof(amount=1, id=keyset, secret="one", C="one-c", Y="one-y"),
            Proof(amount=1, id=keyset, secret="two", C="two-c", Y="two-y"),
        ]
        wallet.known_mints = {keyset: mint}
        wallet.proof_event_ids = ["source-event"]

    wallet._load_proofs = AsyncMock(side_effect=load_existing_proofs)

    serialized_point = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
    dummy_point = SimpleNamespace(serialize=lambda: bytes.fromhex(serialized_point))
    monkeypatch.setattr(
        acorn_module,
        "step1_alice",
        lambda secret: (dummy_point, object(), dummy_point),
    )
    monkeypatch.setattr(acorn_module, "step3_alice", lambda *args: dummy_point)

    class Response:
        def __init__(self, payload=None, status_code=200, text=""):
            self._payload = payload or {}
            self.status_code = status_code
            self.text = text
            self.is_error = status_code >= 400

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.is_error:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttpClient:
        swap_calls = 0

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, url, **kwargs):
            return Response({"keysets": [{"keys": {"1": serialized_point}}]})

        async def post(self, url, **kwargs):
            if url.endswith("/v1/checkstate"):
                return Response(
                    {"states": [{"state": "UNSPENT"}, {"state": "UNSPENT"}]}
                )
            self.__class__.swap_calls += 1
            if self.__class__.swap_calls == 1:
                return Response(
                    {"signatures": [{"amount": 1, "C_": serialized_point}]}
                )
            return Response({"detail": "later swap failed"}, 500, "later swap failed")

    monkeypatch.setattr(acorn_module.httpx, "AsyncClient", FakeHttpClient)

    with pytest.raises(RuntimeError, match="later swap failed"):
        await wallet.swap_multi_each()

    wallet.add_proofs_obj.assert_awaited_once()
    persisted_args, persisted_kwargs = wallet.add_proofs_obj.await_args
    assert persisted_kwargs == {"verify": True}
    assert sum(proof.amount for proof in persisted_args[0]) == 1
    wallet._async_delete_events_by_ids.assert_not_awaited()
    wallet.release_lock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["read", "publish", "verify"])
async def test_cancelled_acquisition_releases_local_lock_preserves_relay_lease(stage):
    import asyncio
    import json
    acorn_module._PROCESS_WALLET_LOCKS.clear()
    wallet = wallet_with_key()
    entered = asyncio.Event()
    relay = {"active": False}
    reads = 0

    async def block():
        entered.set()
        await asyncio.Event().wait()

    async def read():
        nonlocal reads
        reads += 1
        if stage == "read" or (stage == "verify" and reads == 2):
            await block()
        return dict(relay)

    async def publish(**kwargs):
        relay.update(json.loads(kwargs["label_info"]), active=True)
        if stage == "publish":
            await block()

    wallet._read_wallet_lock = AsyncMock(side_effect=read)
    wallet.set_wallet_info = AsyncMock(side_effect=publish)
    task = asyncio.create_task(wallet.acquire_lock())
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    lock = acorn_module._PROCESS_WALLET_LOCKS[wallet.pubkey_hex]
    assert not lock.locked()
    assert wallet._process_wallet_lock is None
    assert relay["active"] == (stage != "read")
    # The local lock is usable again, but a possibly published relay lease is
    # left intact to prevent another process spending during uncertain cleanup.
    await asyncio.wait_for(lock.acquire(), 1)
    lock.release()


@pytest.mark.asyncio
async def test_cancelled_local_wait_does_not_release_another_owner():
    import asyncio
    acorn_module._PROCESS_WALLET_LOCKS.clear()
    wallet = wallet_with_key()
    lock = asyncio.Lock()
    await lock.acquire()
    acorn_module._PROCESS_WALLET_LOCKS[wallet.pubkey_hex] = lock
    task = asyncio.create_task(wallet.acquire_lock())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert lock.locked()
    assert wallet._process_wallet_lock is None
    lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["fresh", "stale", "reconnect", "expired", "stolen"])
async def test_clear_preflight_requires_fresh_owned_lease(case):
    from acorn.withdrawal_relay import withdrawal_session, current_connection
    from acorn.issue_timing import collect

    wallet = wallet_with_key()
    wallet._lock_owner = wallet._lock_actor()
    wallet._lock_token = "disposable"
    wallet._preflight_proof_persistence = AsyncMock(return_value={"status": "OK"})
    wallet._read_wallet_lock = AsyncMock(return_value={
        "active": case != "expired",
        "token": "different" if case == "stolen" else wallet._lock_token,
    })
    async with withdrawal_session(wallet):
        connection = current_connection(wallet)
        socket = SimpleNamespace(closed=False, close=AsyncMock())
        connection.socket = socket
        connection.verified_lease = (
            wallet._lock_token, object() if case == "reconnect" else socket,
            acorn_module.monotonic() - (10 if case == "stale" else 0), "test-event",
        )
        with collect(True) as times:
            if case in ("expired", "stolen"):
                with pytest.raises(RuntimeError, match="lease lost"):
                    await wallet._withdrawal_preflight()
                wallet._preflight_proof_persistence.assert_not_awaited()
            else:
                result = await wallet._withdrawal_preflight()
                if case == "fresh":
                    assert result["relay_event_id"] == "test-event"
                    wallet._preflight_proof_persistence.assert_not_awaited()
                    await wallet._withdrawal_preflight()
                wallet._preflight_proof_persistence.assert_awaited_once()
            assert set(times) == {"preflight_owner"}
            assert connection.verified_lease is None


@pytest.mark.asyncio
async def test_lock_timing_and_timestamp_reuse(monkeypatch):
    from acorn.issue_timing import collect
    from acorn.withdrawal_relay import withdrawal_session

    wallet = wallet_with_key()
    stored = []
    queries = []

    class Pool:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def publish(self, event):
            assert event.is_valid()
            if stored:
                assert wallet._event_timestamp(event) > wallet._event_timestamp(stored[0])
            stored[:] = [event]

        async def query(self, filters, **kwargs):
            queries.append(filters)
            return list(stored)

    monkeypatch.setattr(acorn_module, "ClientPool", Pool)
    async with withdrawal_session(wallet):
        with collect(True) as times:
            await wallet.acquire_lock()
            # Exercise the ordinary later-second path deterministically.
            later = wallet._event_timestamp(stored[0]) + 1
            monkeypatch.setattr(acorn_module, "time", lambda: later)
            assert (await wallet.release_lock())["released"]
        assert len(queries) == 4
        assert set(times) == {"lock_read", "lock_timestamp_wait", "lock_publish",
                              "lock_verify", "unlock_read",
                              "unlock_timestamp_wait", "unlock_publish", "unlock_verify"}
        assert all(value >= 0 for value in times.values())
        assert not (await wallet._read_wallet_lock())["active"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "ordered", "reject", "ignored", "exhausted", "new_owner", "changed_on_retry",
    "lost_ack", "wrong_event", "expired",
])
async def test_clear_same_second_release(monkeypatch, mode):
    from acorn.issue_timing import collect
    from acorn.withdrawal_relay import withdrawal_session

    wallet = wallet_with_key()
    clock = [100.25]
    monkeypatch.setattr(acorn_module, "time", lambda: clock[0])

    async def advance(delay):
        clock[0] += delay

    monkeypatch.setattr(acorn_module.asyncio, "sleep", advance)
    wallet._lock_owner = wallet._lock_actor()
    wallet._lock_token = "mine"
    wallet._lock_depth = 1
    wallet._lease_event_id = ("0" if mode == "exhausted" else "f") * 64
    lease = dict(active=mode != "expired", token="mine", created_at=100,
                 event_id="a"*64 if mode == "wrong_event" else wallet._lease_event_id)
    other = dict(active=True, token="other", created_at=100, event_id="1"*64)
    writes = []
    reads = []

    async def read():
        reads.append(clock[0])
        if writes and mode == "ordered":
            return dict(active=False, event_id=writes[0].id, created_at=100)
        if writes and (mode == "new_owner" or (mode == "changed_on_retry" and clock[0] >= 101)):
            return other
        return lease

    class Pool:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            if mode == "reject":
                raise acorn_module.RelayRejectedError("later timestamps only")
            if mode == "lost_ack":
                raise TimeoutError("missing acknowledgement")

        def publish(self, event):
            writes.append(event)

    monkeypatch.setattr(acorn_module, "ClientPool", Pool)
    wallet._read_wallet_lock = AsyncMock(side_effect=read)
    wallet.set_wallet_info = AsyncMock()
    async with withdrawal_session(wallet):
        with collect(True) as times:
            result = await wallet.release_lock()
    fallback = mode in {"ignored", "reject", "exhausted"}
    assert result["released"] == (mode == "ordered" or fallback)
    assert len(writes) == (0 if mode in {"exhausted", "wrong_event", "expired"} else 1)
    if writes:
        event = writes[0]
        assert event.is_valid() and event.id < lease["event_id"]
        assert event.created_at == 100 and event.kind == 37375
        assert wallet._record_event_tag(event, "d") == wallet._record_label_hash("lock")
        assert acorn_module.NIP44Encrypt(wallet.k).decrypt(event.content, wallet.pubkey_hex) == "FALSE"
        assert "unlock_tiebreak" in times
    if fallback:
        assert reads[-1] >= 101 and "unlock_recheck" in times
        wallet.set_wallet_info.assert_awaited_once_with(
            label="lock", label_info="FALSE", verify=True,
            preflight_existing=False, previous_created_at=100,
        )
    else:
        wallet.set_wallet_info.assert_not_awaited()
    if mode == "ordered":
        assert clock[0] == 100.25 and "unlock_verify" in times
    assert wallet._lock_token is None and wallet._lease_event_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["both", "missing_lock", "reject", "corrupt", "foreign"])
async def test_clear_startup_reads_owned_records_under_mutex(monkeypatch, mode):
    from acorn.withdrawal_relay import withdrawal_session
    from acorn.issue_timing import collect

    wallet = wallet_with_key()
    wallet._lock_owner = None
    wallet._load_proofs = AsyncMock()
    wallet._read_wallet_lock = AsyncMock(return_value={"active": True})
    wallet.get_wallet_info = AsyncMock(return_value="[]")
    wallet.set_wallet_info = AsyncMock()
    cipher = acorn_module.NIP44Encrypt(wallet.k)

    def record(label, value):
        return acorn_module.Event(
            kind=37375, pub_key=wallet.pubkey_hex,
            tags=[["d", wallet._record_label_hash(label)]],
            content=cipher.encrypt(value, wallet.pubkey_hex),
        )

    class Pool:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def query(self, filters, **kwargs):
            assert wallet._process_wallet_lock.locked()
            assert len(filters) == 2
            if mode == "reject":
                raise RuntimeError("single filter only")
            profile = record("wallet", "[]")
            lease = record("lock", '{"version":1,"expires_at":9999999999,"token":"other"}')
            if mode == "foreign":
                lease.pub_key = "22"*32
            if mode == "corrupt":
                lease.content = "invalid"
            return [profile] if mode == "missing_lock" else [profile, lease]

    monkeypatch.setattr(wallet, "_bounded_pool", lambda *_: Pool())
    async with withdrawal_session(wallet, load_wallet=True):
        with collect(True) as times:
            with pytest.raises(ValueError if mode == "corrupt" else RuntimeError,
                               match=None if mode == "corrupt" else "Wallet is busy"):
                await wallet.acquire_lock(attempts=1)
    assert "load_wallet" in times
    assert wallet._cash_deferred
    assert wallet._process_wallet_lock is None
    assert wallet._read_wallet_lock.await_count == int(mode in ("missing_lock", "foreign", "reject"))
    assert wallet.get_wallet_info.await_count == int(mode == "reject")
    wallet.set_wallet_info.assert_not_awaited()
    wallet._load_proofs.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "changed", "mismatch", "lost_ack", "ignored"])
async def test_clear_pending_journal_requires_decrypted_canonical_readback(monkeypatch, mode):
    from acorn.withdrawal_relay import withdrawal_session
    w = wallet_with_key()
    w._lock_token = "mine"
    w._lock_owner = w._lock_actor()
    w._confirm_withdrawal_owner = AsyncMock()
    w.set_wallet_info = AsyncMock(return_value={"confirmed_at": 101, "event_id": "b"*64})
    monkeypatch.setattr(acorn_module, "time", lambda: 100.5)
    w._record_timestamp_after = AsyncMock(return_value=101)
    prior = {"event_id": "f"*64, "created_at": 100}
    events = []

    class Pool:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            if mode == "lost_ack":
                raise TimeoutError()

        def publish(self, event):
            assert event.is_valid() and event.id < prior["event_id"]
            events.append(event)

    async def read(label, _metadata):
        assert label == acorn_module.PENDING_SWAPS_LABEL
        _metadata.update(prior)
        if mode == "ignored":
            return "[{}]"
        _metadata["event_id"] = "0"*64 if mode == "changed" else events[0].id
        return "other" if mode == "mismatch" else "[]"

    w.get_wallet_info = AsyncMock(side_effect=read)
    monkeypatch.setattr(w, "_client_pool", lambda *_: Pool())
    async with withdrawal_session(w):
        operation = w._save_pending_swaps([], read={"_metadata": prior})
        if mode in ("ok", "ignored"):
            await operation
        else:
            with pytest.raises(acorn_module.RetryablePreSwapError):
                await operation
    assert w.set_wallet_info.await_count == int(mode == "ignored")
    assert w._confirm_withdrawal_owner.await_count == int(mode == "ignored")
    assert len(events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "expired", "socket", "token", "receipt", "task"])
async def test_clear_staged_journal_is_single_use(case):
    import asyncio
    from acorn.withdrawal_relay import current_connection, withdrawal_session

    w = wallet_with_key()
    w._lock_token = "owner"
    async with withdrawal_session(w):
        c = current_connection(w)
        c.socket = SimpleNamespace(closed=False, close=AsyncMock())
        c.staged_receipt = (
            "receipt", None if case == "task" else asyncio.current_task(),
            "other" if case == "token" else "owner", object() if case == "socket" else c.socket,
            acorn_module.monotonic() - (5 if case == "expired" else 0), "[]", {},
        )
        result = c.take_receipt("other" if case == "receipt" else "receipt")
        assert result == (("[]", {}) if case == "ok" else None)
        assert c.take_receipt("receipt") is None
