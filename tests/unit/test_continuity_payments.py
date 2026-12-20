from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock

import pytest
from stroma import Keys, Event

from acorn.acorn import (
    Acorn,
    SwapRejectedCleanupError,
    CLEAR_RECEIPTS_LABEL,
    CLEAR_TRANSFER_CURSOR_LABEL,
    CLEAR_TRANSFER_KIND,
    CONTINUITY_RECEIPTS_LABEL,
    ECASH_TRANSFER_CURSOR_LABEL,
    ECASH_TRANSFER_GIFT_WRAP_KIND,
    ECASH_TRANSFER_KIND,
)
from acorn.models import Proof, TokenV3, TokenV3Token, TokenV4


KEYSET = "00f300c64b950282"
MINT = "https://mint.example"


def proof(amount: int, suffix: str) -> Proof:
    return Proof(
        amount=amount,
        id=KEYSET,
        secret=f"secret-{suffix}",
        C="02" + suffix.zfill(64),
    )


def wallet() -> Acorn:
    result = object.__new__(Acorn)
    result.k = Keys(priv_k="11" * 32)
    result.pubkey_hex = result.k.public_key_hex()
    result.privkey_hex = result.k.private_key_hex()
    result.home_relay = "ws://home:7777"
    result.known_mints = {KEYSET: MINT}
    result.proofs = []
    result.balance = 0
    result.logger = logging.getLogger("continuity-payment-test")
    result.acquire_lock = AsyncMock()
    result.release_lock = AsyncMock()
    result._reconcile_spent_proofs_locked = AsyncMock(
        return_value={"removed": 0, "amount": 0, "balance": 0}
    )
    result._load_proofs = AsyncMock()
    result.write_proofs = AsyncMock()
    result.add_tx_history = AsyncMock()
    result.get_wallet_info = AsyncMock(return_value=None)
    result.set_wallet_info = AsyncMock(return_value={"status": "OK"})
    return result


@pytest.mark.asyncio
async def test_abandon_receipt_preserves_other_receipts_and_recovery():
    acorn = wallet()
    target = {"event_id": "ab" * 32, "amount": 21, "unit": "sat", "status": "provisional", "token": "secret-token"}
    other = {"event_id": "cd" * 32, "amount": 5, "status": "mint-confirmed", "token": "other-token"}
    state = [target, other]
    acorn.get_wallet_info = AsyncMock(side_effect=lambda label: json.dumps(state))
    async def save(label, data, **kwargs):
        assert label == CONTINUITY_RECEIPTS_LABEL
        assert kwargs["verify"] is True
        state[:] = json.loads(data)
    acorn.set_wallet_info = AsyncMock(side_effect=save)
    result = await acorn.abandon_continuity_receipt(target["event_id"], confirm_amount=21, reason="testing")
    assert result["status"] == "abandoned" and "token" not in result
    stored = next(r for r in state if r["event_id"] == target["event_id"])
    assert stored["token"] is None and stored["abandonment_reason"] == "testing"
    assert stored["abandoned_by"] == acorn.pubkey_hex
    assert other in state
    assert await acorn.get_continuity_receipts(status="provisional") == []
    assert all(call.args[0] == CONTINUITY_RECEIPTS_LABEL for call in acorn.get_wallet_info.call_args_list)
    acorn.write_proofs.assert_not_awaited()
    acorn.add_tx_history.assert_not_awaited()
    assert acorn.balance == 0
    await acorn.abandon_continuity_receipt(target["event_id"], confirm_amount=21, reason="retry")
    assert acorn.set_wallet_info.await_count == 1
    assert acorn.release_lock.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "duplicate", "amount", "confirmed", "unreadable", "publish_failure"])
async def test_abandon_receipt_refuses_unsafe_changes(case):
    acorn = wallet()
    receipt = {"event_id": "ab" * 32, "amount": 21, "status": "provisional", "token": "secret"}
    if case == "amount": receipt["amount"] = 22
    if case == "confirmed": receipt["status"] = "mint-confirmed"
    rows = [] if case == "missing" else [receipt, receipt] if case == "duplicate" else [receipt]
    acorn.get_wallet_info = AsyncMock(return_value="not-json" if case == "unreadable" else json.dumps(rows))
    if case == "publish_failure": acorn.set_wallet_info = AsyncMock(side_effect=RuntimeError("unverified"))
    with pytest.raises(RuntimeError):
        await acorn.abandon_continuity_receipt("ab" * 32, confirm_amount=21, reason="testing")
    if case != "publish_failure": acorn.set_wallet_info.assert_not_awaited()
    acorn.release_lock.assert_awaited_once()


def serialized_token(proofs: list[Proof]) -> str:
    return TokenV4.from_tokenv3(
        TokenV3(
            token=[TokenV3Token(mint=MINT, proofs=proofs)],
            memo="continuity",
            unit="sat",
        )
    ).serialize()


def clear_token(proofs: list[Proof], *, unit: str = "cmu-test") -> str:
    return TokenV3(
        token=[TokenV3Token(mint="http://clear.example", proofs=proofs)],
        memo="clear",
        unit=unit,
    ).serialize()


def incoming_transfer_event(
    acorn: Acorn,
    *,
    event_id: str,
    created_at: int,
    amount: int = 1,
    comment: str = "",
) -> Event:
    return Event(
        id=event_id,
        sig="00" * 64,
        kind=ECASH_TRANSFER_KIND,
        content=json.dumps(
            {
                "type": "cashu-token",
                "token": serialized_token([proof(amount, event_id[:1])]),
                "amount": amount,
                "unit": "sat",
                "comment": comment,
                "payment_mode": "confirmed",
            }
        ),
        tags=[["p", acorn.pubkey_hex]],
        pub_key="22" * 32,
        created_at=created_at,
    )


def install_filtering_transfer_pool(monkeypatch, events: list[Event]) -> list[dict]:
    from acorn import acorn as acorn_module

    observed_filters: list[dict] = []

    class FilteringPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, filters):
            query_filter = dict(filters[0])
            observed_filters.append(query_filter)
            def event_timestamp(event: Event) -> int:
                value = event.created_at
                return int(value.timestamp()) if hasattr(value, "timestamp") else int(value)

            candidates = [
                event
                for event in events
                if int(query_filter.get("since", 0)) <= event_timestamp(event)
                and event_timestamp(event) <= int(query_filter.get("until", 2**63 - 1))
            ]
            candidates.sort(
                key=lambda event: (event_timestamp(event), str(event.id)),
                reverse=True,
            )
            return candidates[: int(query_filter.get("limit", len(candidates)))]

    class PlaintextNip44:
        def __init__(self, _keys):
            pass

        def decrypt(self, content, _pubkey):
            return content

    class NoGiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def unwrap(self, _event):
            raise ValueError("not gift wrapped")

    monkeypatch.setattr(acorn_module, "ClientPool", FilteringPool)
    monkeypatch.setattr(acorn_module, "NIP44Encrypt", PlaintextNip44)
    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", NoGiftWrap)
    return observed_filters


def test_transfer_cursor_scope_is_stable_and_changes_with_relay_set() -> None:
    acorn = wallet()

    first = acorn._scoped_transfer_cursor_label(
        ECASH_TRANSFER_CURSOR_LABEL,
        receive_pubkey=acorn.pubkey_hex,
        relays=["wss://relay.one.example", "wss://relay.two.example"],
    )
    reordered = acorn._scoped_transfer_cursor_label(
        ECASH_TRANSFER_CURSOR_LABEL,
        receive_pubkey=acorn.pubkey_hex,
        relays=["wss://relay.two.example", "wss://relay.one.example"],
    )
    changed = acorn._scoped_transfer_cursor_label(
        ECASH_TRANSFER_CURSOR_LABEL,
        receive_pubkey=acorn.pubkey_hex,
        relays=["wss://relay.three.example"],
    )

    assert first == reordered
    assert first.startswith(f"{ECASH_TRANSFER_CURSOR_LABEL}:wallet:")
    assert changed != first


@pytest.mark.asyncio
async def test_sweep_retires_mint_confirmed_spent_replay(monkeypatch) -> None:
    acorn = wallet()
    event = incoming_transfer_event(
        acorn,
        event_id="9" * 64,
        created_at=123,
        amount=5,
    )
    install_filtering_transfer_pool(monkeypatch, [event])
    acorn._store_continuity_receipt = AsyncMock(
        return_value={
            "event_id": event.id,
            "amount": 5,
            "status": "provisional",
            "token": serialized_token([proof(5, "9")]),
        }
    )
    acorn.accept_token = AsyncMock(
        side_effect=RuntimeError(
            'swap failed: {"detail":"proofs already spent","code":11001}'
        )
    )
    acorn._record_terminal_continuity_error = AsyncMock(
        return_value={
            "event_id": event.id,
            "amount": 5,
            "reason": "proofs already spent",
            "status": "terminal-error",
        }
    )

    result = await acorn.sweep_ecash_transfers()

    assert result["accepted_count"] == 0
    assert result["provisional_count"] == 0
    assert result["terminal_errors"] == [
        {
            "event_id": event.id,
            "amount": 5,
            "reason": "proofs already spent",
            "status": "terminal-error",
        }
    ]
    acorn._record_terminal_continuity_error.assert_awaited_once()


@pytest.mark.asyncio
async def test_sweep_skips_receipt_already_confirmed_by_event_id(monkeypatch) -> None:
    acorn = wallet()
    event = incoming_transfer_event(
        acorn,
        event_id="8" * 64,
        created_at=123,
        amount=5,
    )
    install_filtering_transfer_pool(monkeypatch, [event])
    acorn._store_continuity_receipt = AsyncMock(
        return_value={
            "event_id": event.id,
            "amount": 5,
            "status": "mint-confirmed",
            "token": None,
        }
    )
    acorn.accept_token = AsyncMock()

    result = await acorn.sweep_ecash_transfers()

    assert result["accepted_count"] == 0
    assert result["provisional_count"] == 0
    assert result["skipped"][0]["reason"] == "already_finalized"
    acorn.accept_token.assert_not_awaited()


def test_exact_proof_subset_is_exact_and_deterministic() -> None:
    proofs = [proof(1, "1"), proof(2, "2"), proof(4, "4"), proof(8, "8")]

    selected = Acorn._exact_proof_subset(proofs, 11)

    assert selected is not None
    assert [item.amount for item in selected] == [8, 2, 1]


def test_nearest_proof_amounts_reports_attainable_totals() -> None:
    proofs = [proof(2, "2"), proof(4, "4"), proof(8, "8")]

    lower, higher = Acorn._nearest_proof_amounts(proofs, 11)

    assert lower == 10
    assert higher == 12


@pytest.mark.asyncio
async def test_incoming_preview_includes_sender_comment(monkeypatch) -> None:
    acorn = wallet()
    event = incoming_transfer_event(
        acorn,
        event_id="a" * 64,
        created_at=123,
        amount=5,
        comment="Emergency supplies",
    )
    install_filtering_transfer_pool(monkeypatch, [event])

    result = await acorn.sweep_ecash_transfers(preview_only=True)

    assert result["previewed_count"] == 1
    assert result["previewed"][0]["amount"] == 5
    assert result["previewed"][0]["comment"] == "Emergency supplies"
    acorn.set_wallet_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_issue_continuity_token_removes_exact_proofs_without_mint_call() -> None:
    acorn = wallet()
    acorn.proofs = [proof(1, "1"), proof(2, "2"), proof(4, "4")]
    acorn.balance = 7

    token = await acorn.issue_continuity_token(5, comment="local supplies")

    parsed = TokenV4.deserialize(token)
    assert parsed.amount == 5
    assert [item.amount for item in acorn.proofs] == [2]
    assert acorn.balance == 2
    acorn.write_proofs.assert_awaited_once()
    acorn.add_tx_history.assert_awaited_once()
    acorn.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_issue_continuity_token_leaves_wallet_unchanged_without_exact_amount() -> None:
    acorn = wallet()
    acorn.proofs = [proof(2, "2"), proof(4, "4")]
    acorn.balance = 6

    with pytest.raises(RuntimeError) as exc_info:
        await acorn.issue_continuity_token(5)

    assert "nearest lower amount: 4 sats" in str(exc_info.value)
    assert "nearest higher amount: 6 sats" in str(exc_info.value)
    assert "No funds were changed" in str(exc_info.value)
    assert [item.amount for item in acorn.proofs] == [2, 4]
    assert acorn.balance == 6
    acorn.write_proofs.assert_not_awaited()
    acorn.add_tx_history.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_store_continuity_receipt_quarantines_token_idempotently(legacy) -> None:
    acorn = wallet()
    stored = []
    async def save(_label, value, **_kwargs):
        stored[:] = json.loads(value)
        return {"status": "OK"}

    acorn.set_wallet_info = AsyncMock(side_effect=save)
    token = serialized_token([proof(1, "1"), proof(4, "4")])
    if legacy:
        token = TokenV4.deserialize(token).to_tokenv3().serialize()
    payload = {"amount": 5, "comment": "market", "nonce": "abc"}

    receipt = await acorn._store_continuity_receipt(
        event_id="event-1",
        sender_pubkey="22" * 32,
        token=token,
        payload=payload,
        timestamp=123,
    )

    assert receipt["status"] == "provisional"
    assert receipt["amount"] == 5
    assert receipt["payment_mode"] == "confirmed"
    assert len(stored) == 1
    acorn.set_wallet_info.assert_awaited_once_with(
        CONTINUITY_RECEIPTS_LABEL,
        json.dumps(stored, separators=(",", ":")),
        verify=True,
    )
    assert acorn.acquire_lock.await_count == 1
    assert acorn.release_lock.await_count == 1


@pytest.mark.asyncio
async def test_store_continuity_receipt_refuses_unreadable_existing_journal() -> None:
    acorn = wallet()
    acorn.get_wallet_info = AsyncMock(return_value="not-json")
    token = serialized_token([proof(1, "1")])

    with pytest.raises(RuntimeError, match="journal is unreadable"):
        await acorn._store_continuity_receipt(
            event_id="event-1",
            sender_pubkey="22" * 32,
            token=token,
            payload={"amount": 1},
            timestamp=123,
        )

    acorn.set_wallet_info.assert_not_awaited()
    acorn.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_continuity_receipts_hides_bearer_tokens_and_sorts_newest() -> None:
    acorn = wallet()
    acorn.get_wallet_info = AsyncMock(
        return_value=json.dumps(
            [
                {"event_id": "older", "amount": 2, "timestamp": 10, "token": "secret-a"},
                {"event_id": "newer", "amount": 4, "timestamp": 20, "token": "secret-b"},
            ]
        )
    )

    receipts = await acorn.get_continuity_receipts()

    assert [receipt["event_id"] for receipt in receipts] == ["newer", "older"]
    assert all("token" not in receipt for receipt in receipts)

    receipts_with_tokens = await acorn.get_continuity_receipts(include_tokens=True)
    assert receipts_with_tokens[0]["token"] == "secret-b"


@pytest.mark.asyncio
async def test_update_continuity_receipts_batch_uses_one_verified_write() -> None:
    acorn = wallet()
    existing = [
        {"event_id": "event-1", "status": "provisional", "token": "secret-a"},
        {"event_id": "event-2", "status": "provisional", "token": "secret-b"},
        {"event_id": "event-3", "status": "provisional", "token": "secret-c"},
    ]
    acorn.get_wallet_info = AsyncMock(return_value=json.dumps(existing))

    updated = await acorn._update_continuity_receipts_batch(
        ["event-1", "event-2"],
        status="mint-confirmed",
        token=None,
    )

    assert {item["event_id"] for item in updated} == {"event-1", "event-2"}
    written = json.loads(acorn.set_wallet_info.await_args.args[1])
    assert written[0]["status"] == "mint-confirmed"
    assert written[0]["token"] is None
    assert written[1]["status"] == "mint-confirmed"
    assert written[1]["token"] is None
    assert written[2] == existing[2]
    assert acorn.set_wallet_info.await_count == 1
    assert acorn.set_wallet_info.await_args.kwargs["verify"] is True


@pytest.mark.asyncio
async def test_reconcile_continuity_receipts_confirms_and_clears_bearer_token() -> None:
    acorn = wallet()
    receipt = {
        "event_id": "event-1",
        "amount": 5,
        "unit": "sat",
        "comment": "market",
        "status": "provisional",
        "token": "cashuB-test",
    }
    acorn.get_continuity_receipts = AsyncMock(return_value=[receipt])
    acorn.accept_token = AsyncMock(return_value=("accepted", 5))
    acorn._update_continuity_receipt = AsyncMock(return_value={})

    result = await acorn.reconcile_continuity_receipts()

    assert result["confirmed_count"] == 1
    assert result["confirmed_amount"] == 5
    assert result["pending_count"] == 0
    acorn.accept_token.assert_awaited_once_with(
        cashu_token="cashuB-test",
        comment="continuity payment confirmed: market",
        tendered_amount=5,
        tendered_currency="SAT",
    )
    update = acorn._update_continuity_receipt.await_args
    assert update.args == ("event-1",)
    assert update.kwargs["status"] == "mint-confirmed"
    assert update.kwargs["token"] is None


@pytest.mark.asyncio
async def test_accept_continuity_token_batch_uses_one_swap_and_proof_write() -> None:
    acorn = wallet()
    receipts = [
        {
            "event_id": "event-1",
            "amount": 5,
            "token": serialized_token([proof(1, "1"), proof(4, "4")]),
        },
        {
            "event_id": "event-2",
            "amount": 2,
            "token": serialized_token([proof(2, "2")]),
        },
    ]
    refreshed = [proof(1, "new-1"), proof(2, "new-2"), proof(4, "new-4")]
    acorn.swap_proofs = AsyncMock(return_value=refreshed)
    acorn.add_proofs_obj = AsyncMock(return_value={"verified": True})

    result = await acorn.accept_continuity_token_batch(receipts)

    assert result["receipt_count"] == 2
    assert result["amount"] == 7
    assert result["receipt_amounts"] == {"event-1": 5, "event-2": 2}
    assert acorn.balance == 7
    assert acorn.swap_proofs.await_count == 1
    assert len(acorn.swap_proofs.await_args.args[0]) == 3
    acorn.add_proofs_obj.assert_awaited_once_with(refreshed, verify=True)
    acorn.acquire_lock.assert_awaited_once()
    acorn.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_accept_continuity_token_batch_allocates_aggregate_mint_fee() -> None:
    acorn = wallet()
    receipts = [
        {
            "event_id": "event-1",
            "amount": 5,
            "token": serialized_token([proof(1, "1"), proof(4, "4")]),
        },
        {
            "event_id": "event-2",
            "amount": 2,
            "token": serialized_token([proof(2, "2")]),
        },
    ]
    refreshed = [proof(2, "new-2"), proof(4, "new-4")]
    acorn.swap_proofs = AsyncMock(return_value=refreshed)
    acorn.add_proofs_obj = AsyncMock(return_value={"verified": True})

    result = await acorn.accept_continuity_token_batch(receipts)

    assert result["amount"] == 6
    assert result["mint_fee"] == 1
    assert result["receipt_amounts"] == {"event-1": 4, "event-2": 2}
    assert result["receipt_fees"] == {"event-1": 1, "event-2": 0}
    assert acorn.balance == 6


@pytest.mark.asyncio
async def test_reconcile_continuity_receipts_batches_same_mint() -> None:
    acorn = wallet()
    receipts = [
        {
            "event_id": "event-1",
            "sender_pubkey": "22" * 32,
            "amount": 5,
            "unit": "sat",
            "comment": "first",
            "payment_mode": "confirmed",
            "status": "provisional",
            "token": serialized_token([proof(1, "1"), proof(4, "4")]),
        },
        {
            "event_id": "event-2",
            "sender_pubkey": "33" * 32,
            "amount": 2,
            "unit": "sat",
            "comment": "second",
            "payment_mode": "confirmed",
            "status": "provisional",
            "token": serialized_token([proof(2, "2")]),
        },
    ]
    acorn.get_continuity_receipts = AsyncMock(return_value=receipts)
    acorn.accept_continuity_token_batch = AsyncMock(
        return_value={
            "status": "OK",
            "mint": MINT,
            "receipt_count": 2,
            "amount": 7,
            "receipt_amounts": {"event-1": 5, "event-2": 2},
        }
    )
    acorn._update_continuity_receipts_batch = AsyncMock(return_value=receipts)
    acorn.accept_token = AsyncMock()

    result = await acorn.reconcile_continuity_receipts()

    assert result["confirmed_count"] == 2
    assert result["confirmed_amount"] == 7
    assert result["pending_count"] == 0
    acorn.accept_continuity_token_batch.assert_awaited_once_with(receipts)
    batch_update = acorn._update_continuity_receipts_batch.await_args
    assert batch_update.args[0] == ["event-1", "event-2"]
    assert batch_update.kwargs["status"] == "mint-confirmed"
    assert batch_update.kwargs["token"] is None
    acorn.accept_token.assert_not_awaited()
    assert acorn.add_tx_history.await_count == 2


@pytest.mark.asyncio
async def test_reconcile_batch_mint_outage_keeps_entire_group_pending() -> None:
    acorn = wallet()
    receipts = [
        {
            "event_id": "event-1",
            "amount": 5,
            "unit": "sat",
            "status": "provisional",
            "token": serialized_token([proof(1, "1"), proof(4, "4")]),
        },
        {
            "event_id": "event-2",
            "amount": 2,
            "unit": "sat",
            "status": "provisional",
            "token": serialized_token([proof(2, "2")]),
        },
    ]
    acorn.get_continuity_receipts = AsyncMock(return_value=receipts)
    acorn.accept_continuity_token_batch = AsyncMock(
        side_effect=RuntimeError("mint gateway unavailable")
    )
    acorn._update_continuity_receipts_batch = AsyncMock()
    acorn.accept_token = AsyncMock()

    result = await acorn.reconcile_continuity_receipts()

    assert result["confirmed_count"] == 0
    assert result["pending_count"] == 2
    assert result["pending_amount"] == 7
    assert all("mint gateway unavailable" in item["reason"] for item in result["pending"])
    acorn._update_continuity_receipts_batch.assert_not_awaited()
    acorn.accept_token.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_pending", [False, True])
async def test_reconcile_spent_batch_falls_back_to_individual_isolation(cleanup_pending) -> None:
    acorn = wallet()
    receipts = [
        {
            "event_id": "event-valid",
            "amount": 5,
            "unit": "sat",
            "status": "provisional",
            "token": serialized_token([proof(1, "1"), proof(4, "4")]),
        },
        {
            "event_id": "event-spent",
            "amount": 2,
            "unit": "sat",
            "status": "provisional",
            "token": serialized_token([proof(2, "2")]),
        },
    ]
    acorn.get_continuity_receipts = AsyncMock(return_value=receipts)
    failure = RuntimeError("Token already spent (code 11001)")
    if cleanup_pending:
        failure.__cause__ = SwapRejectedCleanupError("Token already spent (code 11001); cleanup pending")
    acorn.accept_continuity_token_batch = AsyncMock(side_effect=failure)
    acorn.accept_token = AsyncMock(
        side_effect=[("accepted", 5), RuntimeError("Token already spent")]
    )
    acorn._update_continuity_receipt = AsyncMock(return_value={})
    acorn.get_tx_history = AsyncMock(return_value=[])

    result = await acorn.reconcile_continuity_receipts()

    if cleanup_pending:
        assert result["pending_count"] == 2
        assert result["terminal_error_count"] == 0
        assert result["confirmed_count"] == 0
        acorn.accept_token.assert_not_awaited()
        acorn._update_continuity_receipt.assert_not_awaited()
        return
    assert result["confirmed_count"] == 1
    assert result["confirmed_amount"] == 5
    assert result["terminal_error_count"] == 1
    assert result["terminal_error_amount"] == 2
    assert acorn.accept_token.await_count == 2


@pytest.mark.asyncio
async def test_reconcile_continuity_receipts_keeps_unavailable_mint_pending() -> None:
    acorn = wallet()
    acorn.get_continuity_receipts = AsyncMock(
        return_value=[
            {
                "event_id": "event-1",
                "amount": 5,
                "unit": "sat",
                "status": "provisional",
                "token": "cashuB-test",
            }
        ]
    )
    acorn.accept_token = AsyncMock(side_effect=RuntimeError("mint unavailable"))
    acorn._update_continuity_receipt = AsyncMock()

    result = await acorn.reconcile_continuity_receipts()

    assert result["confirmed_count"] == 0
    assert result["pending_count"] == 1
    assert result["pending_amount"] == 5
    assert "mint unavailable" in result["pending"][0]["reason"]
    acorn._update_continuity_receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_spent_token_records_terminal_error_and_clears_receipt() -> None:
    acorn = wallet()
    receipt = {
        "event_id": "event-spent",
        "amount": 21,
        "unit": "sat",
        "status": "provisional",
        "token": "cashuB-spent",
    }
    acorn.get_continuity_receipts = AsyncMock(return_value=[receipt])
    acorn.accept_token = AsyncMock(
        side_effect=RuntimeError(
            'Unable to accept token safely: {"detail":"Token already spent.","code":11001}'
        )
    )
    acorn.get_tx_history = AsyncMock(return_value=[])
    acorn.add_tx_history = AsyncMock()
    acorn._update_continuity_receipt = AsyncMock(return_value={})

    result = await acorn.reconcile_continuity_receipts()

    assert result["confirmed_count"] == 0
    assert result["pending_count"] == 0
    assert result["terminal_error_count"] == 1
    assert result["terminal_error_amount"] == 21
    history = acorn.add_tx_history.await_args.kwargs
    assert history["tx_type"] == "X"
    assert history["amount"] == 21
    assert "were not credited" in history["comment"]
    assert history["description_hash"] == "cashu-receipt-error:event-spent"
    update = acorn._update_continuity_receipt.await_args
    assert update.args == ("event-spent",)
    assert update.kwargs["status"] == "terminal-error"
    assert update.kwargs["token"] is None


@pytest.mark.asyncio
async def test_reconcile_spent_token_does_not_duplicate_existing_error_history() -> None:
    acorn = wallet()
    receipt = {
        "event_id": "event-spent",
        "amount": 21,
        "unit": "sat",
        "status": "provisional",
        "token": "cashuB-spent",
    }
    acorn.get_continuity_receipts = AsyncMock(return_value=[receipt])
    acorn.accept_token = AsyncMock(side_effect=RuntimeError("Token already spent"))
    acorn.get_tx_history = AsyncMock(
        return_value=[{"description_hash": "cashu-receipt-error:event-spent"}]
    )
    acorn.add_tx_history = AsyncMock()
    acorn._update_continuity_receipt = AsyncMock(return_value={})

    result = await acorn.reconcile_continuity_receipts()

    assert result["terminal_error_count"] == 1
    acorn.add_tx_history.assert_not_awaited()
    assert acorn._update_continuity_receipt.await_args.kwargs["token"] is None


@pytest.mark.asyncio
async def test_reconcile_spent_replay_restores_confirmed_status_from_history() -> None:
    acorn = wallet()
    receipt = {
        "event_id": "event-confirmed",
        "amount": 21,
        "unit": "sat",
        "status": "provisional",
        "token": "cashuB-spent",
    }
    acorn.get_continuity_receipts = AsyncMock(return_value=[receipt])
    acorn.accept_token = AsyncMock(side_effect=RuntimeError("Token already spent"))
    acorn.get_tx_history = AsyncMock(
        return_value=[{"description_hash": "cashu-receipt:event-confirmed"}]
    )
    acorn.add_tx_history = AsyncMock()
    acorn._update_continuity_receipt = AsyncMock(return_value={})

    result = await acorn.reconcile_continuity_receipts()

    assert result["status"] == "OK"
    assert result["terminal_error_count"] == 0
    assert result["already_confirmed_count"] == 1
    acorn.add_tx_history.assert_not_awaited()
    update = acorn._update_continuity_receipt.await_args
    assert update.args == ("event-confirmed",)
    assert update.kwargs["status"] == "mint-confirmed"
    assert update.kwargs["token"] is None


@pytest.mark.asyncio
async def test_reconcile_standard_receipt_keeps_unavailable_mint_pending() -> None:
    acorn = wallet()
    acorn.get_continuity_receipts = AsyncMock(
        return_value=[
            {
                "event_id": "event-1",
                "sender_pubkey": "22" * 32,
                "amount": 5,
                "unit": "sat",
                "comment": "invoice payment",
                "payment_mode": "confirmed",
                "status": "provisional",
                "token": "cashuB-test",
            }
        ]
    )
    acorn.accept_token = AsyncMock(side_effect=RuntimeError("mint unavailable"))
    acorn._update_continuity_receipt = AsyncMock()

    result = await acorn.reconcile_continuity_receipts()

    assert result["confirmed_count"] == 0
    assert result["pending_count"] == 1
    assert result["pending_amount"] == 5
    acorn.accept_token.assert_awaited_once_with(
        cashu_token="cashuB-test",
        comment="funds transfer received from 222222222222: invoice payment",
        tendered_amount=5,
        tendered_currency="SAT",
    )
    acorn._update_continuity_receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_persists_standard_payment_before_unavailable_mint(
    monkeypatch,
) -> None:
    from acorn import acorn as acorn_module

    acorn = wallet()
    token = serialized_token([proof(1, "1"), proof(4, "4")])
    event = Event(
        id="a" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_KIND,
        content=json.dumps(
            {
                "type": "cashu-token",
                "token": token,
                "amount": 5,
                "unit": "sat",
                "comment": "invoice payment",
                "payment_mode": "confirmed",
                "settlement": "mint-confirmed",
            }
        ),
        tags=[["p", acorn.pubkey_hex]],
        pub_key="22" * 32,
        created_at=123,
    )
    operations = []

    class MemoryPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, _filters):
            return [event]

    class PlaintextNip44:
        def __init__(self, _keys):
            pass

        def decrypt(self, content, _pubkey):
            return content

    class NoGiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def unwrap(self, _event):
            raise ValueError("not gift wrapped")

    async def save(label, value, **_kwargs):
        operations.append(("store", label, value))
        return {"status": "OK"}

    async def unavailable_mint(**_kwargs):
        operations.append(("mint",))
        raise RuntimeError("mint unavailable")

    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
    monkeypatch.setattr(acorn_module, "NIP44Encrypt", PlaintextNip44)
    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", NoGiftWrap)
    acorn.set_wallet_info = AsyncMock(side_effect=save)
    acorn.accept_token = AsyncMock(side_effect=unavailable_mint)
    acorn._update_continuity_receipt = AsyncMock()

    result = await acorn.sweep_ecash_transfers()

    assert result["status"] == "OK"
    assert result["confirmed_count"] == 0
    assert result["provisional_count"] == 1
    assert result["provisional_amount"] == 5
    assert result["failed"] == []
    assert operations[0][0:2] == ("store", CONTINUITY_RECEIPTS_LABEL)
    stored_receipts = json.loads(operations[0][2])
    assert stored_receipts[0]["payment_mode"] == "confirmed"
    assert stored_receipts[0]["token"] == token
    assert operations[1] == ("mint",)
    assert operations[2][0] == "store"
    assert operations[2][1].startswith(f"{ECASH_TRANSFER_CURSOR_LABEL}:wallet:")
    assert json.loads(operations[2][2]) == {
        "version": 2,
        "created_at": 123,
        "event_id": "a" * 64,
    }
    acorn._update_continuity_receipt.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_sweep_can_collect_standard_payment_without_contacting_mint(
    monkeypatch, legacy,
) -> None:
    from acorn import acorn as acorn_module

    acorn = wallet()
    token = serialized_token([proof(1, "1")])
    if legacy:
        token = TokenV4.deserialize(token).to_tokenv3().serialize()
    event = Event(
        id="b" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_KIND,
        content=json.dumps(
            {
                "type": "cashu-token",
                "token": token,
                "amount": 1,
                "unit": "sat",
                "payment_mode": "confirmed",
            }
        ),
        tags=[["p", acorn.pubkey_hex]],
        pub_key="22" * 32,
        created_at=124,
    )

    class MemoryPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, _filters):
            return [event]

    class PlaintextNip44:
        def __init__(self, _keys):
            pass

        def decrypt(self, content, _pubkey):
            return content

    class NoGiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def unwrap(self, _event):
            raise ValueError("not gift wrapped")

    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
    monkeypatch.setattr(acorn_module, "NIP44Encrypt", PlaintextNip44)
    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", NoGiftWrap)
    acorn._store_continuity_receipt = AsyncMock(
        return_value={"amount": 1, "status": "provisional"}
    )
    acorn.accept_token = AsyncMock()

    result = await acorn.sweep_ecash_transfers(finalize=False)

    assert result["finalize"] is False
    assert result["confirmed_count"] == 0
    assert result["provisional_count"] == 1
    acorn._store_continuity_receipt.assert_awaited_once()
    acorn.accept_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_skips_clear_7379_gift_wrap_without_breaking_ecash(
    monkeypatch,
) -> None:
    from acorn import acorn as acorn_module

    acorn = wallet()
    outer = Event(
        id="9" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_GIFT_WRAP_KIND,
        content="encrypted-clear-transfer",
        tags=[["p", acorn.pubkey_hex]],
        pub_key="44" * 32,
        created_at=130,
    )
    inner = Event(
        id="8" * 64,
        sig=None,
        kind=7379,
        content=json.dumps(
            {
                "type": "clear-token",
                "token": "cashuA-clear-token",
                "amount": 25,
                "unit": "cmu-test",
                "keyset_ids": ["keyset-id"],
            }
        ),
        tags=[["p", acorn.pubkey_hex], ["protocol", "clear-token-transfer"]],
        pub_key="55" * 32,
        created_at=130,
    )

    class MemoryPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, _filters):
            return [outer]

    class PlaintextNip44:
        def __init__(self, _keys):
            pass

        def decrypt(self, content, _pubkey):
            return content

    class GiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def unwrap(self, _event):
            return inner

    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
    monkeypatch.setattr(acorn_module, "NIP44Encrypt", PlaintextNip44)
    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", GiftWrap)
    acorn._store_continuity_receipt = AsyncMock()
    acorn.accept_token = AsyncMock()

    result = await acorn.sweep_ecash_transfers(finalize=False)

    assert result["status"] == "OK"
    assert result["accepted_count"] == 0
    assert result["failed"] == []
    assert result["skipped"] == [
        {
            "event_id": outer.id,
            "reason": "unsupported_inner_kind",
            "timestamp": 130,
            "outer_kind": ECASH_TRANSFER_GIFT_WRAP_KIND,
            "inner_kind": 7379,
            "expected_inner_kind": ECASH_TRANSFER_KIND,
        }
    ]
    assert result["latest_checkpoint"] == {
        "created_at": 130,
        "event_id": "9" * 64,
    }
    acorn._store_continuity_receipt.assert_not_awaited()
    acorn.accept_token.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [False, True])
async def test_store_clear_receipt_uses_separate_journal(compact) -> None:
    acorn = wallet()
    stored = []

    async def save(_label, value, **_kwargs):
        stored[:] = json.loads(value)
        return {"status": "OK"}

    acorn.set_wallet_info = AsyncMock(side_effect=save)
    token = clear_token([proof(16, "16"), proof(8, "8"), proof(1, "1")])
    if compact:
        token = TokenV4.from_tokenv3(TokenV3.deserialize(token)).serialize()

    receipt = await acorn._store_clear_receipt(
        event_id="e" * 64,
        sender_pubkey="55" * 32,
        token=token,
        payload={
            "type": "clear-token",
            "token": token,
            "amount": 25,
            "unit": "cmu-test",
            "keyset_ids": [KEYSET],
            "memo": "test CMU",
        },
        timestamp=131,
        outer_kind=ECASH_TRANSFER_GIFT_WRAP_KIND,
        inner_kind=CLEAR_TRANSFER_KIND,
    )

    assert receipt["status"] == "pending"
    assert receipt["mint"] == "http://clear.example"
    assert receipt["unit"] == "cmu-test"
    assert receipt["amount"] == 25
    assert receipt["keyset_ids"] == [KEYSET]
    acorn.set_wallet_info.assert_awaited_once()
    assert acorn.set_wallet_info.await_args.args[0] == CLEAR_RECEIPTS_LABEL
    assert stored[0]["token"] == token


@pytest.mark.asyncio
async def test_delete_pending_clear_receipt_erases_token_and_hides_tombstone() -> None:
    acorn = wallet()
    event_id = "e" * 64
    receipts = [
        {
            "event_id": event_id,
            "status": "pending",
            "token": "cashuAsecret",
            "amount": 25,
            "unit": "cmu-test",
        }
    ]

    async def load(_label):
        return json.dumps(receipts)

    async def save(_label, value, **_kwargs):
        receipts[:] = json.loads(value)
        return {"status": "OK"}

    acorn.get_wallet_info = AsyncMock(side_effect=load)
    acorn.set_wallet_info = AsyncMock(side_effect=save)

    result = await acorn.delete_pending_clear_receipt(event_id)

    assert result == {"status": "OK", "event_id": event_id, "deleted": True}
    assert receipts[0]["event_id"] == event_id
    assert receipts[0]["status"] == "deleted"
    assert "token" not in receipts[0]
    assert await acorn.get_clear_receipts() == []
    assert (await acorn.get_clear_receipts(include_deleted=True))[0]["status"] == "deleted"
    acorn.set_wallet_info.assert_awaited_once()
    assert acorn.set_wallet_info.await_args.kwargs["verify"] is True


@pytest.mark.asyncio
async def test_delete_clear_receipt_rejects_non_pending_receipt() -> None:
    acorn = wallet()
    event_id = "f" * 64
    acorn.get_wallet_info = AsyncMock(
        return_value=json.dumps([{"event_id": event_id, "status": "finalized"}])
    )
    acorn.set_wallet_info = AsyncMock()

    with pytest.raises(ValueError, match="Only pending"):
        await acorn.delete_pending_clear_receipt(event_id)

    acorn.set_wallet_info.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleted_clear_receipt_is_not_restored_by_targeted_rescan(
    monkeypatch,
) -> None:
    from acorn import acorn as acorn_module

    acorn = wallet()
    token = clear_token([proof(1, "deleted")])
    outer = Event(
        id="7" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_GIFT_WRAP_KIND,
        content="encrypted-clear-transfer",
        tags=[["p", acorn.pubkey_hex]],
        pub_key="44" * 32,
        created_at=132,
    )
    inner = Event(
        id="6" * 64,
        sig=None,
        kind=CLEAR_TRANSFER_KIND,
        content=json.dumps(
            {
                "type": "clear-token",
                "token": token,
                "amount": 1,
                "unit": "cmu-test",
                "keyset_ids": [KEYSET],
            }
        ),
        tags=[],
        pub_key="55" * 32,
        created_at=131,
    )

    class FakeClientPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def query(self, _filters):
            return [outer]

    async def unwrap(_self, _event):
        return inner

    monkeypatch.setattr(acorn_module, "ClientPool", FakeClientPool)
    monkeypatch.setattr(acorn_module.KindOtherGiftWrap, "unwrap", unwrap)
    acorn._store_clear_receipt = AsyncMock(
        return_value={
            "event_id": outer.id,
            "status": "deleted",
            "deleted_at": 133,
        }
    )

    result = await acorn.sweep_clear_transfers(
        relays=["wss://relay.example"],
        event_id=outer.id,
    )

    assert result["status"] == "OK"
    assert result["stored_count"] == 0
    assert result["failed"] == []
    assert result["skipped"] == [
        {
            "event_id": outer.id,
            "reason": "pending_receipt_deleted",
            "timestamp": 132,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [False, True])
async def test_sweep_clear_transfers_stores_pending_without_ecash_accept(
    monkeypatch, compact,
) -> None:
    from acorn import acorn as acorn_module

    acorn = wallet()
    token = clear_token([proof(16, "16"), proof(8, "8"), proof(1, "1")])
    if compact:
        token = TokenV4.from_tokenv3(TokenV3.deserialize(token)).serialize()
    outer = Event(
        id="7" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_GIFT_WRAP_KIND,
        content="encrypted-clear-transfer",
        tags=[["p", acorn.pubkey_hex]],
        pub_key="44" * 32,
        created_at=132,
    )
    inner = Event(
        id="6" * 64,
        sig=None,
        kind=CLEAR_TRANSFER_KIND,
        content=json.dumps(
            {
                "type": "clear-token",
                "token": token,
                "amount": 25,
                "unit": "cmu-test",
                "keyset_ids": [KEYSET],
                "memo": "test CMU",
            }
        ),
        tags=[["p", acorn.pubkey_hex], ["protocol", "clear-token-transfer"]],
        pub_key="55" * 32,
        created_at=132,
    )
    operations = []

    class MemoryPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, _filters):
            return [outer]

    class GiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def unwrap(self, _event):
            return inner

    async def save(label, value, **_kwargs):
        operations.append((label, value))
        return {"status": "OK"}

    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", GiftWrap)
    acorn.set_wallet_info = AsyncMock(side_effect=save)
    acorn.accept_token = AsyncMock()
    acorn._store_continuity_receipt = AsyncMock()

    result = await acorn.sweep_clear_transfers()

    assert result["status"] == "OK"
    assert result["stored_count"] == 1
    assert result["stored_amount"] == 25
    assert result["stored"][0]["unit"] == "cmu-test"
    assert result["stored"][0]["keyset_ids"] == [KEYSET]
    assert operations[0][0] == CLEAR_RECEIPTS_LABEL
    assert operations[1][0].startswith(f"{CLEAR_TRANSFER_CURSOR_LABEL}:wallet:")
    acorn.accept_token.assert_not_awaited()
    acorn._store_continuity_receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_clear_transfers_accepts_nut18_nip17_payment_payload(
    monkeypatch,
) -> None:
    from acorn import acorn as acorn_module

    acorn = wallet()
    incoming_proofs = [proof(16, "16"), proof(8, "8"), proof(1, "1")]
    outer = Event(
        id="5" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_GIFT_WRAP_KIND,
        content="encrypted-nut18-payment",
        tags=[["p", acorn.pubkey_hex]],
        pub_key="44" * 32,
        created_at=133,
    )
    inner = Event(
        id="4" * 64,
        sig=None,
        kind=14,
        content=json.dumps(
            {
                "id": "request-1234",
                "memo": "NUT-18 CMU transfer",
                "mint": "http://clear.example",
                "unit": "cmu-test",
                "proofs": [item.model_dump() for item in incoming_proofs],
            }
        ),
        tags=[["p", acorn.pubkey_hex]],
        pub_key="55" * 32,
        created_at=133,
    )
    operations = []

    class MemoryPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, _filters):
            return [outer]

    class GiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def unwrap(self, _event):
            return inner

    async def save(label, value, **_kwargs):
        operations.append((label, value))
        return {"status": "OK"}

    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", GiftWrap)
    acorn.set_wallet_info = AsyncMock(side_effect=save)
    acorn.accept_token = AsyncMock()
    acorn._store_continuity_receipt = AsyncMock()

    result = await acorn.sweep_clear_transfers()

    assert result["status"] == "OK"
    assert result["stored_count"] == 1
    assert result["stored_amount"] == 25
    assert result["stored"][0]["unit"] == "cmu-test"
    assert result["stored"][0]["payment_request_id"] == "request-1234"
    assert result["stored"][0]["protocol"] == "cashu-nut18-nip17"
    assert operations[0][0] == CLEAR_RECEIPTS_LABEL
    assert operations[1][0].startswith(f"{CLEAR_TRANSFER_CURSOR_LABEL}:wallet:")
    acorn.accept_token.assert_not_awaited()
    acorn._store_continuity_receipt.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_journals_malformed_event_and_continues_to_later_transfer(
    monkeypatch,
) -> None:
    from acorn import acorn as acorn_module

    acorn = wallet()
    malformed = Event(
        id="c" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_KIND,
        content="not-json",
        tags=[["p", acorn.pubkey_hex]],
        pub_key="22" * 32,
        created_at=125,
    )
    valid = Event(
        id="d" * 64,
        sig="00" * 64,
        kind=ECASH_TRANSFER_KIND,
        content=json.dumps(
            {
                "type": "cashu-token",
                "token": serialized_token([proof(1, "1")]),
                "amount": 1,
                "unit": "sat",
                "payment_mode": "confirmed",
            }
        ),
        tags=[["p", acorn.pubkey_hex]],
        pub_key="33" * 32,
        created_at=126,
    )

    class MemoryPool:
        def __init__(self, _relays):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def query(self, _filters):
            return [valid, malformed]

    class PlaintextNip44:
        def __init__(self, _keys):
            pass

        def decrypt(self, content, _pubkey):
            return content

    class NoGiftWrap:
        def __init__(self, *_args, **_kwargs):
            pass

        async def unwrap(self, _event):
            raise ValueError("not gift wrapped")

    monkeypatch.setattr(acorn_module, "ClientPool", MemoryPool)
    monkeypatch.setattr(acorn_module, "NIP44Encrypt", PlaintextNip44)
    monkeypatch.setattr(acorn_module, "KindOtherGiftWrap", NoGiftWrap)
    acorn.get_tx_history = AsyncMock(return_value=[])
    acorn._store_continuity_receipt = AsyncMock(
        return_value={"amount": 1, "status": "provisional"}
    )

    result = await acorn.sweep_ecash_transfers(finalize=False)

    assert result["status"] == "PARTIAL"
    assert result["accepted_count"] == 1
    assert len(result["failed"]) == 1
    assert result["failed"][0]["event_id"] == malformed.id
    assert result["failed"][0]["status"] == "terminal-error"
    assert result["failed"][0]["error_logged"] is True
    assert result["latest_processed"] == 126
    history = acorn.add_tx_history.await_args.kwargs
    assert history["tx_type"] == "X"
    assert history["amount"] == 0
    assert history["description_hash"] == f"cashu-transfer-error:{malformed.id}"
    assert "malformed and was skipped" in history["comment"]
    acorn._store_continuity_receipt.assert_awaited_once()
    cursor_write = acorn.set_wallet_info.await_args_list[-1]
    assert cursor_write.args[0].startswith(f"{ECASH_TRANSFER_CURSOR_LABEL}:wallet:")
    assert json.loads(cursor_write.args[1]) == {
        "version": 2,
        "created_at": 126,
        "event_id": "d" * 64,
    }


def test_transfer_checkpoint_migrates_legacy_timestamp_without_replaying_second() -> None:
    acorn = wallet()

    assert acorn._parse_ecash_transfer_checkpoint("123") == (123, "f" * 64)
    assert acorn._parse_ecash_transfer_checkpoint(None) == (0, "")


def test_transfer_checkpoint_round_trips_versioned_value() -> None:
    acorn = wallet()
    checkpoint = (456, "a" * 64)

    encoded = acorn._serialize_ecash_transfer_checkpoint(checkpoint)

    assert json.loads(encoded) == {
        "version": 2,
        "created_at": 456,
        "event_id": "a" * 64,
    }
    assert acorn._parse_ecash_transfer_checkpoint(encoded) == checkpoint


@pytest.mark.asyncio
async def test_sweep_uses_event_id_to_resume_within_same_second(monkeypatch) -> None:
    acorn = wallet()
    events = [
        incoming_transfer_event(acorn, event_id="a" * 64, created_at=200),
        incoming_transfer_event(acorn, event_id="b" * 64, created_at=200),
        incoming_transfer_event(acorn, event_id="c" * 64, created_at=200),
    ]
    observed_filters = install_filtering_transfer_pool(monkeypatch, events)
    acorn.get_wallet_info = AsyncMock(
        return_value=acorn._serialize_ecash_transfer_checkpoint((200, "b" * 64))
    )
    acorn._store_continuity_receipt = AsyncMock(
        return_value={"amount": 1, "status": "provisional"}
    )

    result = await acorn.sweep_ecash_transfers(finalize=False, limit=10)

    transfer_filters = [
        query
        for query in observed_filters
        if ECASH_TRANSFER_KIND in query.get("kinds", [])
    ]
    assert transfer_filters[0]["since"] == 200
    assert result["accepted_count"] == 1
    assert result["accepted"][0]["event_id"] == "c" * 64
    assert result["cursor_checkpoint"] == {
        "created_at": 200,
        "event_id": "b" * 64,
    }
    assert result["latest_checkpoint"] == {
        "created_at": 200,
        "event_id": "c" * 64,
    }


@pytest.mark.asyncio
async def test_sweep_pages_with_inclusive_boundaries_and_deduplicates(monkeypatch) -> None:
    acorn = wallet()
    events = [
        incoming_transfer_event(acorn, event_id="a" * 64, created_at=101),
        incoming_transfer_event(acorn, event_id="b" * 64, created_at=102),
        incoming_transfer_event(acorn, event_id="c" * 64, created_at=103),
    ]
    observed_filters = install_filtering_transfer_pool(monkeypatch, events)
    acorn._store_continuity_receipt = AsyncMock(
        return_value={"amount": 1, "status": "provisional"}
    )

    result = await acorn.sweep_ecash_transfers(
        since=100,
        finalize=False,
        limit=2,
        max_pages=10,
    )

    assert result["accepted_count"] == 3
    assert [entry["event_id"] for entry in result["accepted"]] == [
        "a" * 64,
        "b" * 64,
        "c" * 64,
    ]
    assert result["queried"] == 3
    assert result["page_count"] == 3
    transfer_filters = [
        query
        for query in observed_filters
        if ECASH_TRANSFER_KIND in query.get("kinds", [])
    ]
    assert transfer_filters[1]["until"] == 102
    assert transfer_filters[2]["until"] == 101
    assert result["latest_checkpoint"] == {
        "created_at": 103,
        "event_id": "c" * 64,
    }


@pytest.mark.asyncio
async def test_sweep_stops_safely_when_same_second_page_is_saturated(monkeypatch) -> None:
    acorn = wallet()
    events = [
        incoming_transfer_event(acorn, event_id="a" * 64, created_at=500),
        incoming_transfer_event(acorn, event_id="b" * 64, created_at=500),
        incoming_transfer_event(acorn, event_id="c" * 64, created_at=500),
    ]
    install_filtering_transfer_pool(monkeypatch, events)

    with pytest.raises(RuntimeError, match="saturated same-second page"):
        await acorn.sweep_ecash_transfers(
            since=499,
            finalize=False,
            limit=2,
            max_pages=10,
        )

    acorn.set_wallet_info.assert_not_awaited()


def fee_wallet(monkeypatch, *, count=1, ppk=100):
    """Use the real swap fee calculation and an in-memory receipt journal."""
    import httpx

    acorn = wallet()
    state = [{"event_id": f"event-{i}", "amount": 1, "unit": "sat",
              "status": "provisional", "token": serialized_token([proof(1, str(i))])}
             for i in range(1, count + 1)]

    async def save(label, value, *, verify):
        assert label == CONTINUITY_RECEIPTS_LABEL and verify
        state[:] = json.loads(value)

    acorn.get_wallet_info.side_effect = lambda label: json.dumps(state)
    acorn.set_wallet_info.side_effect = save
    acorn._preflight_proof_persistence = AsyncMock()
    acorn._load_pending_swaps = AsyncMock(return_value=[])
    acorn._upsert_pending_swap = AsyncMock()
    acorn.add_proofs_obj = AsyncMock()
    response = httpx.Response(200, request=httpx.Request("GET", MINT + "/v1/keysets"),
                              json={"keysets": [{"id": KEYSET, "unit": "sat",
                                                "active": True, "input_fee_ppk": ppk}]})
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=AssertionError("unexpected swap")))
    return acorn, state


@pytest.mark.asyncio
@pytest.mark.parametrize("count,ppk", [(1, 100), (2, 1000), (1, 2000)])
async def test_fee_consumed_receipts_wait_without_losing_proofs(monkeypatch, count, ppk):
    acorn, state = fee_wallet(monkeypatch, count=count, ppk=ppk)
    original = [row["token"] for row in state]
    result = await acorn.reconcile_continuity_receipts()
    assert result["status"] == "PARTIAL"
    assert result["deferred_count"] == result["deferred_amount"] == count
    assert result["pending_count"] == result["confirmed_count"] == result["terminal_error_count"] == 0
    assert all(row["reason"] == "input_fee_consumes_value" for row in result["deferred"])
    assert all(token not in json.dumps(result) for token in original)
    assert [row["token"] for row in state] == original
    assert all(row["status"] == "provisional" for row in state)
    assert acorn.balance == 0 and not acorn.proofs
    acorn.add_tx_history.assert_not_awaited()
    acorn.add_proofs_obj.assert_not_awaited()
    acorn._upsert_pending_swap.assert_not_awaited()
    assert await acorn.reconcile_continuity_receipts() == result
    acorn._load_pending_swaps.assert_awaited_once()
    acorn.set_wallet_info.assert_awaited_once()
    # The next fee check can succeed after a mint fee change.
    monkeypatch.setattr("acorn.acorn.time", lambda: result["deferred"][0]["retry_at"])
    acorn.swap_proofs = AsyncMock(return_value=[proof(count, "8")])
    result = await acorn.reconcile_continuity_receipts()
    assert result["confirmed_amount"] == count and result["deferred_count"] == 0
    assert all(row["status"] == "mint-confirmed" and row["token"] is None
               and not row.get("fee_deferral") for row in state)


@pytest.mark.asyncio
async def test_new_same_mint_receipt_reuses_deferred_proof(monkeypatch):
    acorn, state = fee_wallet(monkeypatch)
    await acorn.reconcile_continuity_receipts()
    state.append({"event_id": "new", "amount": 2, "unit": "sat",
                  "status": "provisional", "token": serialized_token([proof(2, "2")])})
    acorn.swap_proofs = AsyncMock(return_value=[proof(2, "3")])
    result = await acorn.reconcile_continuity_receipts()
    assert result["confirmed_count"] == 2 and result["confirmed_amount"] == 2
    assert result["deferred_count"] == result["pending_count"] == 0
    assert len(acorn.swap_proofs.await_args.args[0]) == 2
    assert acorn.balance == 2
    assert (await acorn.reconcile_continuity_receipts())["examined_count"] == 0
    acorn.swap_proofs.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["journal", "lookalike", "recovery", "sender", "sweep"])
async def test_only_verified_fee_deferrals_leave_pending_retries(monkeypatch, case):
    acorn, state = fee_wallet(monkeypatch)
    if case == "journal":
        acorn.set_wallet_info.side_effect = RuntimeError("verification failed")
    elif case == "lookalike":
        acorn.swap_proofs = AsyncMock(side_effect=RuntimeError(
            "Incoming proofs total 1 sats cannot cover the mint's 1 sat input fee"))
    elif case == "recovery":
        acorn._load_pending_swaps.return_value = [{"input_fingerprint": "unresolved"}]
    elif case == "sender":
        state[0].update(fee_payer="sender", recipient_amount=1, receiver_fee=0)
    else:
        state[0]["nonce"] = "sweep-v1-test"
    before = json.dumps(state)
    result = await acorn.reconcile_continuity_receipts()
    assert result["pending_count"] == 1
    assert result["deferred_count"] == result["confirmed_count"] == 0
    assert json.dumps(state) == before
    acorn.add_tx_history.assert_not_awaited()
    acorn.add_proofs_obj.assert_not_awaited()


@pytest.mark.asyncio
async def test_unrelated_mint_can_settle_while_fee_deferred(monkeypatch):
    acorn, state = fee_wallet(monkeypatch)
    result = await acorn.reconcile_continuity_receipts()
    other = "https://other.example"
    token = TokenV3(token=[TokenV3Token(mint=other, proofs=[proof(4, "4")])],
                    unit="sat").serialize()
    state.append({"event_id": "other", "amount": 4, "unit": "sat",
                  "status": "provisional", "token": token})
    acorn.accept_token = AsyncMock(return_value=("ok", 4))
    second = await acorn.reconcile_continuity_receipts()
    assert second["deferred"] == result["deferred"]
    assert second["confirmed_amount"] == 4 and second["pending_count"] == 0
    acorn.accept_token.assert_awaited_once()
    assert acorn.accept_token.await_args.kwargs["cashu_token"] == token
    assert state[0]["status"] == "provisional" and state[0]["token"]
