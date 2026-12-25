from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock

import pytest
from stroma import Keys, Event

from acorn import acorn as acorn_module
from acorn.acorn import (
    Acorn,
    CLEAR_HISTORY_KIND,
    CLEAR_PROOF_KIND,
    CLEAR_TRANSFER_KIND,
    _exception_detail,
)
from acorn.models import ClearProofState, Proof, TokenV3, TokenV3Token
from acorn.token_codec import decode_cashu_token, encode_cashu_token
from acorn.payment_request import (
    PaymentRequest,
    encode_payment_request,
    nostr_nip17_transport,
)


class PlaintextNip44:
    max_plaintext_size = 262143

    def conversation_key(self, pubkey):
        return pubkey

    def decrypt_with_conversation_key(self, payload, key, **kwargs):
        return self.decrypt(payload, key)

    def __init__(self, _keys):
        pass

    def encrypt(self, content, to_pub_k):
        return content

    def decrypt(self, content, _pubkey):
        return content


class MemoryPool:
    events: list[Event] = []

    def __init__(self, _relays):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def publish(self, event):
        if all(str(existing.id) != str(event.id) for existing in self.events):
            self.events.append(event)

    async def query(self, filters):
        query = filters[0]
        kinds = set(query.get("kinds") or [])
        ids = {str(event_id) for event_id in query.get("ids") or []}
        authors = set(query.get("authors") or [])
        return [
            event
            for event in self.events
            if (not kinds or event.kind in kinds)
            and (not ids or str(event.id) in ids)
            and (not authors or str(event.pub_key) in authors)
        ]


def wallet() -> Acorn:
    result = object.__new__(Acorn)
    result.k = Keys(priv_k="11" * 32)
    result.pubkey_hex = result.k.public_key_hex()
    result.privkey_hex = result.k.private_key_hex()
    result.home_relay = "ws://home:7777"
    result.logger = logging.getLogger("clear-wallet-state-test")
    result.proofs = [Proof(amount=999, id="cash-keyset", secret="cash", C="cash-C")]
    result.balance = 999
    return result


def proof(amount: int, keyset: str, suffix: str) -> Proof:
    return Proof(
        amount=amount,
        id=keyset,
        secret=f"clear-secret-{suffix}",
        C=f"02{suffix.zfill(64)}",
    )


def test_exception_detail_preserves_blank_dependency_error_type():
    assert _exception_detail(RuntimeError()) == "RuntimeError()"
    assert _exception_detail(ValueError("invalid mint response")) == (
        "invalid mint response"
    )


@pytest.mark.asyncio
async def test_swap_validates_mint_keys_before_consuming_inputs(monkeypatch):
    acorn = wallet()
    acorn.known_mints = {"incoming-keyset": "https://clear.example"}
    acorn._preflight_proof_persistence = AsyncMock(return_value={})

    class Response:
        status_code = 200
        text = ""

        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    class Client:
        post_count = 0

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, url, headers=None):
            if url.endswith("/v1/keysets"):
                return Response({
                    "keysets": [
                        {
                            "id": "incoming-keyset",
                            "unit": "cmu-example",
                            "active": False,
                            "input_fee_ppk": 0,
                        },
                        {
                            "id": "active-keyset",
                            "unit": "cmu-example",
                            "active": True,
                            "input_fee_ppk": 0,
                        },
                    ]
                })
            return Response({
                "keysets": [{
                    "id": "active-keyset",
                    "keys": {"1": "not-a-public-key"},
                }]
            })

        async def post(self, *args, **kwargs):
            type(self).post_count += 1
            raise AssertionError("swap must not be submitted with invalid mint keys")

    monkeypatch.setattr(acorn_module.httpx, "AsyncClient", Client)

    with pytest.raises(RuntimeError, match="invalid public key"):
        await acorn.swap_proofs(
            [proof(1, "incoming-keyset", "9")],
            mint_base="https://clear.example",
            unit="cmu-example",
        )

    assert Client.post_count == 0


@pytest.fixture(autouse=True)
def memory_relay(monkeypatch):
    MemoryPool.events = []
    monkeypatch.setattr(acorn_module, "NIP44Encrypt", PlaintextNip44)
    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
    monkeypatch.setattr(acorn_module.asyncio, "sleep", AsyncMock())


@pytest.mark.asyncio
async def test_clear_publications_wait_for_pool_exit_without_fixed_sleeps(monkeypatch):
    class DeferredPool(MemoryPool):
        pending = None

        def publish(self, event):
            self.pending = event

        async def __aexit__(self, *args):
            if self.pending is not None:
                super().publish(self.pending)
            return False

    monkeypatch.setattr(acorn_module, "ClientPool", DeferredPool)
    acorn = wallet()
    await acorn.set_wallet_info("test", "value", verify=True)
    await acorn.add_clear_proof_event(
        mint="https://clear.one", unit="cmu-one", proofs=[proof(1, "keyset-a", "1")],
        verify=True,
    )
    assert len(MemoryPool.events) == 2
    acorn_module.asyncio.sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_clear_balances_partition_mints_units_keysets_and_rollovers():
    acorn = wallet()
    cash_proofs = list(acorn.proofs)

    old = await acorn.add_clear_proof_event(
        mint="https://clear.one/",
        unit="cmu-one",
        proofs=[proof(1, "keyset-a", "1"), proof(2, "keyset-b", "2")],
    )
    await acorn.add_clear_proof_event(
        mint="https://clear.two",
        unit="cmu-one",
        proofs=[proof(8, "keyset-c", "3")],
    )
    await acorn.add_clear_proof_event(
        mint="https://clear.one",
        unit="cmu-two",
        proofs=[proof(4, "keyset-d", "4")],
    )
    replacement = proof(16, "keyset-b", "5")
    await acorn.add_clear_proof_event(
        mint="https://clear.one",
        unit="cmu-one",
        proofs=[replacement],
        deleted_event_ids=[old["event_id"]],
    )
    duplicate = await acorn.add_clear_proof_event(
        mint="https://clear.one",
        unit="cmu-one",
        proofs=[replacement.model_copy(deep=True)],
    )
    deleted = await acorn.add_clear_proof_event(
        mint="https://clear.three",
        unit="cmu-deleted",
        proofs=[proof(32, "keyset-e", "6")],
    )
    await acorn.delete_clear_proof_events([deleted["event_id"]])

    balances = await acorn.get_clear_balances()

    assert [(row["mint"], row["unit"], row["amount"]) for row in balances] == [
        ("https://clear.one", "cmu-one", 16),
        ("https://clear.one", "cmu-two", 4),
        ("https://clear.two", "cmu-one", 8),
    ]
    first = balances[0]
    assert first["proof_count"] == 1
    assert first["keysets"] == [
        {"keyset": "keyset-b", "amount": 16, "proof_count": 1}
    ]
    assert duplicate["event_id"] in first["event_ids"]
    assert len(await acorn.get_clear_proofs("https://clear.one", "cmu-one")) == 1
    assert acorn.balance == 999
    assert acorn.proofs == cash_proofs


@pytest.mark.asyncio
async def test_clear_history_is_append_only_sorted_and_filterable():
    acorn = wallet()
    created_id = "a" * 64
    destroyed_id = "b" * 64
    source_id = "c" * 64

    await acorn.add_clear_transaction_history(
        direction="in",
        operation="accept",
        amount=25,
        mint="https://clear.one",
        unit="cmu-one",
        memo="community supplies",
        created=[created_id],
        source_event=source_id,
        timestamp=100,
    )
    await acorn.add_clear_transaction_history(
        direction="out",
        operation="send",
        amount=5,
        mint="https://clear.one",
        unit="cmu-one",
        destroyed=[destroyed_id],
        timestamp=200,
    )
    await acorn.add_clear_transaction_history(
        direction="in",
        operation="receive",
        amount=7,
        mint="https://clear.two",
        unit="cmu-two",
        timestamp=150,
    )

    history = await acorn.get_clear_transaction_history()
    incoming = await acorn.get_clear_transaction_history(direction="in")
    one_balance = await acorn.get_clear_transaction_history(
        mint="https://clear.one/",
        unit="cmu-one",
    )

    assert [entry["timestamp"] for entry in history] == [200, 150, 100]
    assert [entry["operation"] for entry in incoming] == ["receive", "accept"]
    assert [entry["operation"] for entry in one_balance] == ["send", "accept"]
    assert history[-1]["memo"] == "community supplies"
    assert history[-1]["source_event"] == source_id
    assert len(
        [event for event in MemoryPool.events if event.kind == CLEAR_HISTORY_KIND]
    ) == 3
    assert not [event for event in MemoryPool.events if event.kind == Event.KIND_DELETE]


@pytest.mark.asyncio
@pytest.mark.parametrize("new_keyset, prefix", [("keyset-new", "cashuA"), ("0011223344556677", "cashuB")])
async def test_export_clear_token_rolls_one_exact_balance_without_touching_cash(new_keyset, prefix):
    acorn = wallet()
    acorn.known_mints = {}
    acorn.acquire_lock = AsyncMock()
    acorn.release_lock = AsyncMock()
    cash_proofs = list(acorn.proofs)
    await acorn.add_clear_proof_event(
        mint="https://clear.one",
        unit="cmu-one",
        proofs=[
            proof(8, "keyset-a", "11"),
            proof(4, "keyset-a", "12"),
            proof(16, "keyset-b", "13"),
        ],
        source_receipts=["d" * 64],
    )
    replacements = [
        proof(4, new_keyset, "21"),
        proof(1, new_keyset, "22"),
        proof(4, new_keyset, "23"),
        proof(2, new_keyset, "24"),
    ]
    acorn.swap_for_payment_multi = AsyncMock(return_value=replacements)

    exported = await acorn.export_clear_token(
        mint="https://clear.one/",
        unit="cmu-one",
        amount=5,
        memo="meeting room",
        counterparty="recipient-pubkey",
    )

    assert exported["token"].startswith(prefix)
    token = decode_cashu_token(exported["token"])
    assert token.unit == "cmu-one"
    assert token.get_mints() == ["https://clear.one"]
    assert token.get_amount() == 5
    assert exported["fee"] == 1
    assert exported["balance"] == 22
    acorn.swap_for_payment_multi.assert_awaited_once()
    assert acorn.swap_for_payment_multi.await_args.kwargs == {
        "unit": "cmu-one",
        "persist_cash": False,
    }
    assert [(row["mint"], row["unit"], row["amount"]) for row in await acorn.get_clear_balances()] == [
        ("https://clear.one", "cmu-one", 22)
    ]
    history = await acorn.get_clear_transaction_history(operation="send")
    assert len(history) == 1
    assert history[0]["amount"] == 5
    assert history[0]["counterparty"] == "recipient-pubkey"
    assert acorn.proofs == cash_proofs
    assert acorn.balance == 999
    acorn.acquire_lock.assert_awaited_once()
    acorn.release_lock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["auto", "cashuA"])
async def test_send_clear_transfer_uses_kind_7379_inside_gift_wrap(encoding):
    acorn = wallet()
    acorn.known_mints = {}
    recipient = Keys(priv_k="22" * 32)
    recipient_pubkey = recipient.public_key_hex()
    acorn._resolve_pubkey_and_relays = lambda _recipient: (
        recipient_pubkey,
        ["ws://recipient:7777"],
    )
    token = encode_cashu_token(TokenV3(
        token=[
            TokenV3Token(
                mint="https://clear.one",
                proofs=[proof(2, "0011223344556677", "31")],
            )
        ],
        memo="coffee",
        unit="cmu-one",
    ), encoding)
    acorn.export_clear_token = AsyncMock(
        return_value={
            "status": "OK",
            "token": token,
            "amount": 2,
            "mint": "https://clear.one",
            "unit": "cmu-one",
            "fee": 0,
            "history_event_id": "e" * 64,
        }
    )

    result = await acorn.send_clear_transfer(
        amount=2,
        recipient="recipient@example.com",
        mint="https://clear.one",
        unit="cmu-one",
        comment="coffee",
    )

    assert result["status"] == "OK"
    assert result["kind"] == 1059
    assert result["transfer_kind"] == 7379
    assert result["unit"] == "cmu-one"
    assert result["mint"] == "https://clear.one"
    assert result["relays"] == ["ws://recipient:7777"]
    acorn.export_clear_token.assert_awaited_once_with(
        mint="https://clear.one",
        unit="cmu-one",
        amount=2,
        memo="coffee",
        counterparty=recipient_pubkey,
    )
    assert any(event.kind == 1059 for event in MemoryPool.events)


def test_nut18_nip17_payload_adapts_to_clear_receipt_token():
    acorn = wallet()
    incoming = proof(25, "keyset-a", "41")

    payload = acorn._clear_payload_from_nut18_message(
        json.dumps(
            {
                "id": "request-123",
                "memo": "Boardroom credit",
                "mint": "https://clear.one/",
                "unit": "cmu-one",
                "proofs": [incoming.to_dict()],
            }
        )
    )

    assert payload is not None
    assert payload["payment_request_id"] == "request-123"
    assert payload["mint"] == "https://clear.one"
    assert payload["unit"] == "cmu-one"
    assert payload["amount"] == 25
    token = TokenV3.deserialize(payload["token"])
    assert token.get_amount() == 25
    assert token.get_mints() == ["https://clear.one"]


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["auto", "cashuA"])
async def test_send_payment_request_delivers_net_amount_as_nut18_nip17(
    monkeypatch, encoding,
):
    acorn = wallet()
    recipient = Keys(priv_k="22" * 32)
    recipient_pubkey = recipient.public_key_hex()
    nprofile = acorn_module.Entities.encode(
        "nprofile",
        {"pubkey": recipient_pubkey, "relay": ["ws://recipient:7777"]},
    )
    encoded_request = encode_payment_request(
        PaymentRequest(
            payment_id="request-123",
            amount=25,
            unit="cmu-one",
            single_use=True,
            mints=("https://clear.one",),
            mint_list_preferred=False,
            description="Boardroom credit",
            transports=(nostr_nip17_transport(nprofile),),
        )
    )
    acorn.get_clear_balances = AsyncMock(
        return_value=[
            {
                "mint": "https://clear.one",
                "unit": "cmu-one",
                "amount": 100,
                "proof_count": 1,
                "keysets": [
                    {"keyset": "keyset-a", "amount": 100, "proof_count": 1}
                ],
            }
        ]
    )
    acorn._keyset_input_fee_ppk = AsyncMock(return_value=1000)
    exported_token = encode_cashu_token(TokenV3(
        token=[
            TokenV3Token(
                mint="https://clear.one",
                proofs=[
                    proof(16, "0011223344556677", "51"),
                    proof(8, "0011223344556677", "52"),
                    proof(4, "0077665544332211", "53"),
                ],
            )
        ],
        memo="Paid from Safebox Web",
        unit="cmu-one",
    ), encoding)
    acorn.export_clear_token = AsyncMock(
        return_value={
            "status": "OK",
            "token": exported_token,
            "amount": 28,
            "mint": "https://clear.one",
            "unit": "cmu-one",
            "fee": 1,
            "history_event_id": "e" * 64,
        }
    )
    captured = {}

    class CapturingGiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def wrap(self, inner, *, to_pub_k, **_kwargs):
            captured["inner"] = inner
            captured["recipient"] = to_pub_k
            outer = Event(
                kind=1059,
                content="wrapped",
                pub_key=acorn.pubkey_hex,
                tags=[["p", to_pub_k]],
            )
            outer.sign(acorn.privkey_hex)
            return outer, Keys(priv_k="33" * 32)

    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", CapturingGiftWrap)

    result = await acorn.send_payment_request(
        encoded_request,
        memo="Paid from Safebox Web",
    )

    assert result["status"] == "OK"
    assert result["protocol"] == "cashu-nut18-nip17"
    assert result["transfer_kind"] == 14
    assert result["requested_amount"] == 25
    assert result["proof_amount"] == 28
    assert result["receiver_input_fee"] == 3
    assert result["fee"] == 1
    assert result["payment_request_id"] == "request-123"
    assert captured["recipient"] == recipient_pubkey
    assert captured["inner"].kind == 14
    payload = json.loads(captured["inner"].content)
    assert payload["id"] == "request-123"
    assert payload["memo"] == "Paid from Safebox Web"
    assert payload["mint"] == "https://clear.one"
    assert payload["unit"] == "cmu-one"
    assert sum(int(item["amount"]) for item in payload["proofs"]) == 28
    acorn.export_clear_token.assert_awaited_once_with(
        mint="https://clear.one",
        unit="cmu-one",
        amount=28,
        memo="Paid from Safebox Web",
        counterparty=recipient_pubkey,
        keyset="keyset-a",
    )


@pytest.mark.asyncio
async def test_malformed_clear_proof_event_fails_without_changing_cash_state():
    acorn = wallet()
    malformed = Event(
        kind=CLEAR_PROOF_KIND,
        content='{"type":"clear-proof-state","version":1,"mint":"https://clear.one"}',
        pub_key=acorn.pubkey_hex,
    )
    malformed.sign(acorn.privkey_hex)
    MemoryPool.events.append(malformed)

    with pytest.raises(RuntimeError, match="Clear proof-state event"):
        await acorn.get_clear_balances()

    assert acorn.balance == 999
    assert acorn.proofs[0].id == "cash-keyset"


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["auto", "cashuA"])
@pytest.mark.parametrize("swap", ["pending", "fresh", "restored"])
async def test_accept_pending_clear_receipt_refreshes_into_separate_state(encoding, swap, monkeypatch):
    acorn = wallet()
    acorn.known_mints = {}
    acorn.acquire_lock = AsyncMock()
    acorn.release_lock = AsyncMock()
    event_id = "d" * 64
    incoming = proof(25, "0011223344556677", "7")
    refreshed = proof(25, "active-keyset", "8")
    token = encode_cashu_token(TokenV3(
        token=[TokenV3Token(mint="https://clear.example", proofs=[incoming])],
        memo="guest passes",
        unit="cmu-example",
    ), encoding)
    receipts = [{
        "event_id": event_id,
        "sender_pubkey": "sender-pubkey",
        "token": token,
        "mint": "https://clear.example",
        "amount": 25,
        "unit": "cmu-example",
        "comment": "guest passes",
        "timestamp": 1_786_430_400,
        "status": "pending",
    }]
    written: list[list[dict]] = []

    acorn.get_wallet_info = AsyncMock(return_value=json.dumps(receipts))

    async def save_receipts(_label, value, verify):
        assert verify is True
        written.append(json.loads(value))

    acorn.set_wallet_info = AsyncMock(side_effect=save_receipts)
    acorn._load_clear_proof_state = AsyncMock(return_value=[])
    acorn.swap_proofs = AsyncMock(return_value=[refreshed])
    acorn.add_clear_proof_event = AsyncMock(
        return_value={"event_id": "e" * 64, "verified": True}
    )
    acorn.get_clear_transaction_history = AsyncMock(return_value=[])
    acorn.add_clear_transaction_history = AsyncMock(
        return_value={"event_id": "f" * 64, "verified": True}
    )
    cash_proofs = list(acorn.proofs)
    if swap != "pending":
        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        @asynccontextmanager
        async def lookup(*args):
            yield SimpleNamespace(fresh_swap=swap == "fresh")

        acorn._lock_token = "lease"
        connection = SimpleNamespace(take_receipt=lambda ignored: (json.dumps(receipts), {}))
        monkeypatch.setattr(acorn_module, "current_connection", lambda wallet: connection)
        monkeypatch.setattr(acorn_module.withdrawal_mint, "prefetch_keysets", lookup)

    result = await acorn.accept_pending_clear_receipt(event_id)
    assert acorn.get_clear_transaction_history.await_count == (0 if swap == "fresh" else 1)

    assert result["accepted"] is True
    assert result["amount"] == 25
    acorn._load_clear_proof_state.assert_awaited_once()
    records = acorn.add_clear_transaction_history.await_args.kwargs["snapshot_records"]
    assert len(records) == 1 and records[0]["state"].proofs == [refreshed]
    assert records[0]["event_id"] == "e"*64
    acorn.swap_proofs.assert_awaited_once_with(
        decode_cashu_token(token).get_proofs(),
        mint_base="https://clear.example",
        unit="cmu-example",
    )
    acorn.add_clear_proof_event.assert_awaited_once_with(
        mint="https://clear.example",
        unit="cmu-example",
        proofs=[refreshed],
        source_receipts=[event_id],
        verify=True,
    )
    acorn.add_clear_transaction_history.assert_awaited_once()
    assert written[0][0]["status"] == "accepted"
    assert "token" not in written[0][0]
    assert acorn.balance == 999
    assert acorn.proofs == cash_proofs


@pytest.mark.asyncio
async def test_stage_pasted_clear_token_creates_deterministic_pending_receipt():
    acorn = wallet()
    incoming = proof(25, "incoming-keyset", "71")
    token = TokenV3(
        token=[TokenV3Token(mint="https://clear.example", proofs=[incoming])],
        memo="community supplies",
        unit="cmu-example",
    ).serialize()
    acorn._store_clear_receipt = AsyncMock(
        return_value={
            "event_id": "placeholder",
            "status": "pending",
            "amount": 25,
            "mint": "https://clear.example",
            "unit": "cmu-example",
        }
    )

    await acorn.stage_pasted_clear_token(token)
    first_call = acorn._store_clear_receipt.await_args.kwargs
    await acorn.stage_pasted_clear_token(token)
    second_call = acorn._store_clear_receipt.await_args.kwargs

    assert first_call["event_id"] == second_call["event_id"]
    assert len(first_call["event_id"]) == 64
    assert first_call["token"] == token
    assert first_call["payload"]["amount"] == 25
    assert first_call["payload"]["unit"] == "cmu-example"
    assert first_call["payload"]["comment"] == "community supplies"
    assert first_call["sender_pubkey"] == ""
    assert first_call["outer_kind"] == 0
    assert first_call["inner_kind"] == CLEAR_TRANSFER_KIND


@pytest.mark.asyncio
async def test_stage_pasted_clear_token_accepts_a_new_mint_for_acorn_state():
    acorn = wallet()
    incoming = proof(25, "incoming-keyset", "72")
    token = TokenV3(
        token=[TokenV3Token(mint="https://unknown.example", proofs=[incoming])],
        unit="cmu-example",
    ).serialize()
    acorn._store_clear_receipt = AsyncMock(return_value={"status": "pending"})

    await acorn.stage_pasted_clear_token(token)

    assert acorn._store_clear_receipt.await_args.kwargs["payload"]["unit"] == (
        "cmu-example"
    )
    assert acorn._store_clear_receipt.await_args.kwargs["token"] == token


@pytest.mark.asyncio
async def test_accept_pending_clear_receipt_recovers_after_delayed_relay_visibility():
    acorn = wallet()
    acorn.known_mints = {}
    acorn.acquire_lock = AsyncMock()
    acorn.release_lock = AsyncMock()
    event_id = "a" * 64
    incoming = proof(25, "incoming-keyset", "41")
    refreshed = proof(25, "active-keyset", "42")
    token = TokenV3(
        token=[TokenV3Token(mint="https://clear.example", proofs=[incoming])],
        memo="delayed relay recovery",
        unit="cmu-example",
    ).serialize()
    receipts = [{
        "event_id": event_id,
        "sender_pubkey": "sender-pubkey",
        "token": token,
        "mint": "https://clear.example",
        "amount": 25,
        "unit": "cmu-example",
        "comment": "delayed relay recovery",
        "timestamp": 1_786_430_400,
        "status": "pending",
    }]
    recovered_record = {
        "event_id": "b" * 64,
        "state": ClearProofState(
            mint="https://clear.example",
            unit="cmu-example",
            proofs=[refreshed],
            source_receipts=[event_id],
        ),
    }
    written: list[list[dict]] = []

    acorn.get_wallet_info = AsyncMock(return_value=json.dumps(receipts))

    async def save_receipts(_label, value, verify):
        assert verify is True
        written.append(json.loads(value))

    acorn.set_wallet_info = AsyncMock(side_effect=save_receipts)
    # Initial lookup and first recovery poll reproduce delayed relay readback;
    # the second poll exposes the proof event created by the earlier attempt.
    acorn._load_clear_proof_state = AsyncMock(
        side_effect=[[], [], [recovered_record]]
    )
    acorn.swap_proofs = AsyncMock(
        side_effect=RuntimeError(
            'Problem with swap HTTP 400: {"detail":"proof is already spent"}'
        )
    )
    acorn.add_clear_proof_event = AsyncMock()
    acorn.get_clear_transaction_history = AsyncMock(return_value=[])
    acorn.add_clear_transaction_history = AsyncMock(
        return_value={"event_id": "c" * 64, "verified": True}
    )

    result = await acorn.accept_pending_clear_receipt(event_id)

    assert result["accepted"] is True
    assert result["amount"] == 25
    assert result["proof_event_ids"] == ["b" * 64]
    assert acorn._load_clear_proof_state.await_count == 3
    acorn.swap_proofs.assert_awaited_once()
    acorn.add_clear_proof_event.assert_not_awaited()
    acorn.add_clear_transaction_history.assert_awaited_once()
    assert acorn.add_clear_transaction_history.await_args.kwargs["snapshot_records"] is None
    assert written[0][0]["status"] == "accepted"
    assert "token" not in written[0][0]


@pytest.mark.asyncio
async def test_clear_acceptance_resumes_after_journal_failure_without_double_credit():
    acorn = wallet()
    acorn.known_mints = {}
    acorn.acquire_lock = AsyncMock()
    acorn.release_lock = AsyncMock()
    event_id = "a" * 64
    refreshed = proof(25, "active-keyset", "42")
    token = TokenV3(token=[TokenV3Token(mint="https://clear.example",
        proofs=[proof(25, "incoming-keyset", "41")])], unit="cmu-example").serialize()
    receipts = [{"event_id": event_id, "status": "pending", "token": token,
        "mint": "https://clear.example", "unit": "cmu-example", "amount": 25}]
    records = []
    history = []
    acorn.get_wallet_info = AsyncMock(side_effect=lambda *a, **kw: json.dumps(receipts))
    acorn._load_clear_proof_state = AsyncMock(side_effect=lambda: records)
    acorn.swap_proofs = AsyncMock(return_value=[refreshed])
    acorn._complete_pending_swap = AsyncMock()

    async def publish_proofs(**kwargs):
        records.append({"event_id": "b" * 64, "state": ClearProofState(
            mint=kwargs["mint"], unit=kwargs["unit"], proofs=kwargs["proofs"],
            source_receipts=kwargs["source_receipts"])})
        return {"event_id": "b" * 64}

    async def publish_history(**kwargs):
        item = {"event_id": "c" * 64, "source_event": kwargs["source_event"]}
        history.append(item)
        return item

    acorn.add_clear_proof_event = AsyncMock(side_effect=publish_proofs)
    acorn.get_clear_transaction_history = AsyncMock(side_effect=lambda **kw: history)
    acorn.add_clear_transaction_history = AsyncMock(side_effect=publish_history)
    acorn.set_wallet_info = AsyncMock(side_effect=RuntimeError("relay unavailable"))
    with pytest.raises(RuntimeError, match="relay unavailable"):
        await acorn.accept_pending_clear_receipt(event_id)
    assert receipts[0]["status"] == "pending"
    assert len(records) == len(history) == 1

    async def save_receipts(label, value, **kwargs):
        receipts[:] = json.loads(value)

    acorn.set_wallet_info = AsyncMock(side_effect=save_receipts)
    recovered = await acorn.accept_pending_clear_receipt(event_id)
    duplicate = await acorn.accept_pending_clear_receipt(event_id)
    assert recovered["accepted"] is True
    assert duplicate["already_accepted"] is True
    assert duplicate["amount"] == 25
    acorn.swap_proofs.assert_awaited_once()
    acorn.add_clear_proof_event.assert_awaited_once()
    acorn.add_clear_transaction_history.assert_awaited_once()
    assert "token" not in receipts[0]
    assert acorn.release_lock.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [1, 2])
async def test_export_uses_verified_snapshot_without_reloading_clear(amount):
    w = wallet()
    w.known_mints = {}
    w.acquire_lock = AsyncMock()
    w.release_lock = AsyncMock()
    w._cash_deferred = True
    w._load_proofs = AsyncMock()
    cached_cash = {"amount": 12, "proof_count": 2, "event_ids": ["f" * 64]}
    w.get_balance_snapshot = AsyncMock(return_value={"cash": cached_cash})
    for mint, unit, value in [("one", "a", 2), ("two", "a", 4), ("one", "b", 8)]:
        await w.add_clear_proof_event(
            mint="https://clear." + mint, unit="cmu-" + unit,
            proofs=[proof(value, "keyset-a", str(value))],
        )
    w._load_clear_proof_state = AsyncMock(wraps=w._load_clear_proof_state)
    w.swap_for_payment_multi = AsyncMock(return_value=(
        [proof(1, "keyset-a", "7"), proof(1, "keyset-a", "9")]
        if amount == 1 else [proof(2, "keyset-a", "8")]
    ))
    w.set_wallet_info = AsyncMock(return_value={})
    result = await w.export_clear_token(mint="https://clear.one", unit="cmu-a", amount=amount)
    w._load_clear_proof_state.assert_awaited_once()
    w._load_proofs.assert_not_awaited()
    snapshot = json.loads(w.set_wallet_info.await_args.args[1])
    assert snapshot["cash"] == cached_cash
    expected = {("https://clear.two", "cmu-a"): 4, ("https://clear.one", "cmu-b"): 8}
    if amount == 1:
        expected["https://clear.one", "cmu-a"] = 1
        assert snapshot["clear"][0]["event_ids"] == result["created_event_ids"]
    assert {(r["mint"], r["unit"]): r["amount"] for r in snapshot["clear"]} == expected


@pytest.mark.asyncio
async def test_deferred_cash_falls_back_on_cache_miss_and_skips_on_error():
    w = wallet()
    w._cash_deferred = True
    w._load_proofs = AsyncMock()
    w.get_balance_snapshot = AsyncMock(return_value=None)
    w.set_wallet_info = AsyncMock(return_value={})
    await w._publish_balance_snapshot_best_effort(clear_records=[])
    w._load_proofs.assert_awaited_once()
    assert json.loads(w.set_wallet_info.await_args.args[1])["cash"]["amount"] == 999
    w.get_balance_snapshot.side_effect = RuntimeError("invalid snapshot")
    await w._publish_balance_snapshot_best_effort(clear_records=[])
    w.set_wallet_info.assert_awaited_once()

@pytest.mark.asyncio
async def test_withdrawal_deletion_query_targets_loaded_proofs(monkeypatch):
    from acorn.withdrawal_relay import withdrawal_session

    w = wallet()
    old = await w.add_clear_proof_event(
        mint="https://clear.one", unit="cmu-one", proofs=[proof(2, "keyset-a", "2")],
    )
    saved = await w.add_clear_proof_event(
        mint="https://clear.one", unit="cmu-one", proofs=[proof(1, "keyset-a", "1")],
        deleted_event_ids=[old["event_id"]],
    )
    deletion = Event(kind=5, pub_key=w.pubkey_hex, content="", tags=[["e", saved["event_id"]]])
    deletion.sign(w.privkey_hex)
    MemoryPool.events.append(deletion)
    queries = []

    class Capture(MemoryPool):
        async def query(self, filters):
            queries.append(filters[0])
            return await super().query(filters)

    monkeypatch.setattr(acorn_module, "ClientPool", Capture)
    async with withdrawal_session(w):
        assert await w._load_clear_proof_state() == []
    assert queries[1]["#e"] == [saved["event_id"]]
    assert queries[1]["authors"] == [w.pubkey_hex]
    assert queries[1]["kinds"] == [5]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["both", "wrong_label", "wrong_author", "limited", "reject"])
async def test_history_combined_read_preserves_cash_and_checks_history(monkeypatch, mode):
    from acorn.withdrawal_relay import withdrawal_session

    w = wallet()
    w._cash_deferred = True
    w.get_balance_snapshot = AsyncMock(return_value={"cash": {"amount": 12, "proof_count": 1}})
    w.set_wallet_info = AsyncMock(return_value={})
    calls = []
    label = w._record_label_hash(acorn_module.BALANCE_SNAPSHOT_LABEL)
    other = Keys()
    snapshot = Event(
        kind=37376, pub_key=other.public_key_hex() if mode == "wrong_author" else w.pubkey_hex,
        tags=[["d", "other" if mode == "wrong_label" else label]],
        content=json.dumps({"type": "acorn-balance-snapshot", "version": 1,
                            "observed_at": 1, "cash": {"amount": 42, "proof_count": 1}}),
    )
    snapshot.sign(other.private_key_hex() if mode == "wrong_author" else w.privkey_hex)

    class Capture(MemoryPool):
        async def query(self, filters):
            calls.append(filters)
            events = await super().query(filters)
            if len(filters) == 1:
                return events
            if mode == "reject":
                raise RuntimeError("single filter only")
            if mode == "limited":
                return [snapshot]
            return events + [snapshot]

    monkeypatch.setattr(acorn_module, "ClientPool", Capture)
    async with withdrawal_session(w):
        result = await w.add_clear_transaction_history(
            direction="out", operation="send", amount=1, mint="https://clear.one",
            unit="cmu-one", snapshot_records=[],
        )
    assert result["verified"]
    assert calls[0][1] == w._record_lookup_filter(label, 37376)[0]
    if mode in ("limited", "reject"):
        assert calls[1] == [calls[0][0]]
    assert len(calls) == (2 if mode in ("limited", "reject") else 1)
    assert w.get_balance_snapshot.await_count == (0 if mode == "both" else 1)
    saved = json.loads(w.set_wallet_info.await_args.args[1])
    assert saved["cash"]["amount"] == (42 if mode == "both" else 12)
    assert saved["clear"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state,journal,swap", [
    ("SPENT", [], False), ("PARTIALLY_SPENT", [], False), ("PENDING", [], False),
    ("SPENT", [{"id": "recover"}], True), ("UNSPENT", [], True), (None, [], True),
])
async def test_background_clear_retries_release_lock_and_recover_late_outputs(state, journal, swap):
    acorn = wallet()
    acorn.known_mints = {}
    acorn.acquire_lock = AsyncMock()
    acorn.release_lock = AsyncMock()
    mint, unit, event_id = "https://clear.example", "cmu-example", "a" * 64
    token = TokenV3(token=[TokenV3Token(mint=mint, proofs=[
        proof(1, "incoming", "41"), proof(2, "incoming", "42"),
    ])], unit=unit).serialize()
    receipt = dict(event_id=event_id, amount=3, token=token, mint=mint, unit=unit, status="pending")
    acorn.get_wallet_info = AsyncMock(return_value=json.dumps([receipt]))
    acorn.set_wallet_info = AsyncMock()
    acorn._load_pending_swaps = AsyncMock(return_value=journal)
    acorn._load_clear_proof_state = AsyncMock(return_value=[])
    acorn.swap_proofs = AsyncMock(side_effect=RuntimeError("proof is already spent"))
    acorn.get_clear_transaction_history = AsyncMock(return_value=[])
    acorn.add_clear_transaction_history = AsyncMock(return_value={"event_id": "c"*64, "verified": True})
    acorn.add_clear_proof_event = AsyncMock()

    async def states(base, ys):
        if state is None:
            raise TimeoutError()
        values = ["SPENT", "UNSPENT"] if state == "PARTIALLY_SPENT" else [state, state]
        return {"states": [{"Y": y, "state": value} for y, value in zip(ys, values)]}

    fetch = AsyncMock(side_effect=states)
    result = await acorn.accept_pending_clear_receipt(event_id, background_fetch_states=fetch)
    fetch.assert_awaited_once()
    assert fetch.await_args.args[0] == mint
    assert result["status"] == "pending" and not result["accepted"]
    assert acorn.swap_proofs.await_count == int(swap)
    assert acorn._load_clear_proof_state.await_count == 1 + int(swap)
    acorn.release_lock.assert_awaited_once()
    acorn.set_wallet_info.assert_not_awaited()
    acorn.add_clear_transaction_history.assert_not_awaited()

    acorn._load_clear_proof_state.return_value = [{
        "event_id": "b" * 64, "state": ClearProofState(mint=mint, unit=unit,
            proofs=[proof(3, "active", "43")], source_receipts=[event_id]),
    }]
    recovered = await acorn.accept_pending_clear_receipt(event_id, background_fetch_states=fetch)
    assert recovered["accepted"] and recovered["amount"] == 3
    fetch.assert_awaited_once()
    assert acorn.swap_proofs.await_count == int(swap)
    acorn.add_clear_proof_event.assert_not_awaited()
    acorn.add_clear_transaction_history.assert_awaited_once()
    acorn.set_wallet_info.assert_awaited_once()
    assert acorn.release_lock.await_count == 2

    if journal:
        acorn._load_clear_proof_state.return_value = []
        acorn.swap_proofs.side_effect = acorn_module.AmbiguousSwapError("already spent")
        with pytest.raises(acorn_module.AmbiguousSwapError):
            await acorn.accept_pending_clear_receipt(event_id, background_fetch_states=fetch)
        assert acorn.release_lock.await_count == 3
        acorn.set_wallet_info.assert_awaited_once()
