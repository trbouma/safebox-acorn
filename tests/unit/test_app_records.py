"""In-memory relay with real Stroma encryption, signing and Acorn publication."""
import asyncio
from itertools import count
import json
from pathlib import Path
import subprocess
import sys

import pytest
from stroma import Keys

from acorn import acorn as runtime
from acorn.app_records import AppRecordConflict, AppRecordPending, AppRecordUnavailable, KIND
from test_relay_records import wallet_with_key


@pytest.fixture
def relay(monkeypatch):
    class Pool:
        events = []
        fail_ack = False
        offline = False

        def __init__(self, relays, **kwargs):
            assert relays == ["ws://home:7777"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def query(self, filters, **kwargs):
            await asyncio.sleep(0)
            if self.offline:
                raise ConnectionError
            f, = filters
            return [event for event in self.events if event.pub_key in f["authors"]
                    and event.kind in f["kinds"]
                    and event.tags.get_tag_value_pos("d") in f["#d"]]

        def publish(self, event):
            assert event.is_valid()
            self.events.append(event)
            if self.fail_ack:
                raise TimeoutError

    monkeypatch.setattr(runtime, "ClientPool", Pool)
    monkeypatch.setattr(runtime, "time", count(100).__next__)
    return Pool


TASK = ("taskwell", "member-1")
PREF = {"language": "fr", "compact": True}
REPORT = {"title": "Barbecue", "markdown": "# Café menu", "created_at": 100}


async def create(scope, value=PREF, key="new"):
    return await scope.put("settings", value, record_type="preferences", idempotency_key=key)


@pytest.mark.asyncio
async def test_reopen_and_isolate(relay):
    wallet = wallet_with_key()
    await wallet.set_wallet_info("settings", "personal", record_kind=37375, verify=True)
    await wallet.set_wallet_info("pending_swaps", "wallet", record_kind=37376, verify=True)
    await wallet.put_app_record(*TASK, "settings", PREF, record_type="preferences", idempotency_key="a")
    await wallet.put_app_record(*TASK, "plan", REPORT, record_type="report", idempotency_key="b")
    await create(wallet.app_records("garden", "member-1"), {"language": "en"}, key="a")
    await create(wallet.app_records("taskwell", "member-2"), {"language": "it"}, key="a")
    reopened = wallet_with_key()
    assert await reopened.list_app_records(*TASK) == [
        {"record_id": "plan", "record_type": "report", "version": 1},
        {"record_id": "settings", "record_type": "preferences", "version": 1},
    ]
    assert (await reopened.get_app_record(*TASK, "plan"))["payload"] == REPORT
    assert (await reopened.get_app_record(*TASK, "settings"))["payload"] == PREF
    assert await reopened.get_app_record(*TASK, "pending_swaps") is None
    assert await reopened.get_app_record("garden", "member-1", "plan") is None
    assert await reopened.get_app_record("taskwell", "member-2", "plan") is None
    assert await reopened.get_wallet_info("settings") == "personal"
    assert await reopened.get_wallet_info("pending_swaps", record_kind=37376) == "wallet"
    assert await reopened.get_record_catalog() is None
    other = wallet_with_key()
    other.k = Keys(priv_k="22"*32)
    other.privkey_hex = other.k.private_key_hex()
    other.pubkey_hex = other.k.public_key_hex()
    assert await other.list_app_records(*TASK) == []
    for event in relay.events[2:]:
        assert event.kind == KIND and event.is_valid()
        assert all(text not in event.serialize() for text in ("taskwell", "member-1", "Barbecue", "settings"))
        assert len(event.tags.as_list()) == 1


@pytest.mark.asyncio
async def test_conflict_and_replay_after_update(relay):
    wallet = wallet_with_key()
    scope = wallet.app_records(*TASK)
    first = await create(scope)
    assert first == {"record_id": "settings", "version": 1}
    with pytest.raises(AppRecordConflict):
        await create(scope, key="different")
    with pytest.raises(AppRecordConflict):
        await create(scope, {"compact": False})
    result = await wallet.update_app_record(*TASK, "settings", {"language": "de"},
                                            expected_version=1, idempotency_key="edit")
    assert result["version"] == 2
    assert await create(scope) == first
    assert (await scope.get("settings"))["payload"] == {"language": "de"}
    with pytest.raises(AppRecordConflict):
        await scope.update("settings", PREF, expected_version=1, idempotency_key="edit-2")
    assert len(relay.events) == 2
    await scope.put("plan", REPORT, record_type="report", idempotency_key="plan")
    with pytest.raises(AppRecordConflict):
        await scope.update("plan", PREF, expected_version=1, idempotency_key="edit-report")


@pytest.mark.asyncio
async def test_lost_ack_reconciles_after_restart(relay):
    relay.fail_ack = True
    with pytest.raises(AppRecordPending):
        await create(wallet_with_key().app_records(*TASK))
    relay.fail_ack = False
    reopened = wallet_with_key().app_records(*TASK)
    assert await reopened.receipt("new") == {"record_id": "settings", "version": 1}
    assert await reopened.receipt("unknown") is None
    assert len(relay.events) == 1
    assert (await create(reopened))["version"] == 1
    assert len(relay.events) == 1


@pytest.mark.asyncio
async def test_racing_handles_cannot_both_update_version_one(relay):
    await create(wallet_with_key().app_records(*TASK))
    results = await asyncio.gather(*[
        wallet_with_key().update_app_record(*TASK, "settings", {"language": key},
                                             expected_version=1, idempotency_key=key)
        for key in ("en", "de")
    ], return_exceptions=True)
    assert sum(isinstance(r, AppRecordConflict) for r in results) == 1
    assert len(relay.events) == 2


@pytest.mark.asyncio
async def test_unreadable_or_substituted_state_is_not_empty(relay):
    w = wallet_with_key()
    scope = w.app_records(*TASK)
    relay.offline = True
    with pytest.raises(AppRecordUnavailable):
        await create(scope)
    relay.offline = False
    await create(scope)
    event = relay.events[0]
    event.sig = "00"*64
    with pytest.raises(AppRecordUnavailable):
        await scope.list()
    await create(w.app_records("garden", "member-1"))
    event.content = relay.events[1].content
    event.sign(w.privkey_hex)
    with pytest.raises(AppRecordUnavailable):
        await create(scope, key="malformed")
    assert len(relay.events) == 2


@pytest.mark.asyncio
async def test_invalid_inputs_never_publish(relay):
    w = wallet_with_key()
    scope = w.app_records(*TASK)
    for invalid in ("", "../garden", "__acorn_private", "a:b", "a"*129):
        with pytest.raises(ValueError):
            w.app_records(invalid, "x")
        with pytest.raises(ValueError):
            await scope.get(invalid)
    for invalid in ({"secret": "no"}, {"value": "cashuB" + "a"*70}, {"nested": {}}, {"a": float("nan")}):
        with pytest.raises(ValueError):
            await create(scope, invalid)
    for invalid in ({**REPORT, "markdown": "é"*10000}, {**REPORT, "extra": "x"}, {"title": "empty"}):
        with pytest.raises(ValueError):
            await scope.put("plan", invalid, record_type="report", idempotency_key="plan")
    with pytest.raises(ValueError):
        await scope.update("settings", PREF, expected_version=True, idempotency_key="bad")
    assert not relay.events


@pytest.mark.asyncio
async def test_capacity_does_not_evict_receipts_or_write_partially(relay, monkeypatch):
    from acorn import app_records
    scope = wallet_with_key().app_records(*TASK)
    first = await create(scope)
    monkeypatch.setattr(app_records, "MAX_WRITES", 1)
    with pytest.raises(ValueError, match="write limit"):
        await scope.update("settings", PREF, expected_version=1, idempotency_key="other")
    assert await create(scope) == first
    assert len(relay.events) == 1


@pytest.mark.asyncio
async def test_fresh_interpreter_reads_signed_relay_events(relay):
    wallet = wallet_with_key()
    await create(wallet.app_records(*TASK))
    await wallet.put_app_record(*TASK, "plan", REPORT, record_type="report", idempotency_key="publish")
    await create(wallet.app_records("garden", "member-1"), {"language": "es"})
    # Only the encrypted public events cross the process boundary. Both
    # interpreters use the deterministic, disposable wallet fixture.
    child = """
import asyncio, json, sys
from stroma import Event
from unittest.mock import AsyncMock
sys.path.insert(0, 'tests/unit')
from test_relay_records import wallet_with_key

events = [Event.load(row, validate=True) for row in json.load(sys.stdin)]
async def query(filters, coordinate, **kwargs):
    return next((e for e in reversed(events) if e.tags.get_tag_value_pos('d') == coordinate), None)

async def main():
    w = wallet_with_key()
    w._async_get_wallet_info = query
    w.set_wallet_info = AsyncMock(side_effect=AssertionError)
    scope = w.app_records("taskwell", "member-1")
    assert (await scope.get("settings"))["payload"]["language"] == "fr"
    assert (await scope.get("plan"))["payload"]["title"] == "Barbecue"
    assert (await scope.receipt("publish"))["record_id"] == "plan"
    assert await w.app_records("garden", "member-1").get("plan") is None
    w.set_wallet_info.assert_not_called()

asyncio.run(main())
"""
    subprocess.run([sys.executable, "-c", child], cwd=Path(__file__).resolve().parents[2],
                   input=json.dumps([e.data() for e in relay.events]), text=True,
                   timeout=20, check=True)
