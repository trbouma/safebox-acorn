"""In-memory relay with real Stroma encryption, signing and Acorn publication."""
import asyncio
from itertools import count
import json
from pathlib import Path
import subprocess
import sys

import pytest
from stroma import Keys, NIP44Encrypt

from acorn import acorn as runtime
from acorn.app_records import AppRecordConflict, AppRecordPending, AppRecordUnavailable, KIND
from test_relay_records import wallet_with_key


@pytest.fixture
def relay(monkeypatch):
    class Pool:
        events = []
        queries = []
        fail_ack_at = None
        fail_before = None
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
            self.queries.append(f["#d"][0])
            return [event for event in self.events if event.pub_key in f["authors"]
                    and event.kind in f["kinds"]
                    and event.tags.get_tag_value_pos("d") in f["#d"]]

        def publish(self, event):
            assert event.is_valid()
            if len(self.events) + 1 == self.fail_before:
                raise TimeoutError
            self.events.append(event)
            if len(self.events) == self.fail_ack_at:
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
    assert len(relay.events) == 4
    await scope.put("plan", REPORT, record_type="report", idempotency_key="plan")
    with pytest.raises(AppRecordConflict):
        await scope.update("plan", PREF, expected_version=1, idempotency_key="edit-report")


@pytest.mark.asyncio
async def test_lost_ack_reconciles_after_restart(relay):
    relay.fail_ack_at = 2  # index accepted but acknowledgement lost
    with pytest.raises(AppRecordPending):
        await create(wallet_with_key().app_records(*TASK))
    relay.fail_ack_at = None
    reopened = wallet_with_key().app_records(*TASK)
    assert await reopened.receipt("new") == {"record_id": "settings", "version": 1}
    assert await reopened.receipt("unknown") is None
    assert len(relay.events) == 2
    assert (await create(reopened))["version"] == 1
    assert len(relay.events) == 2


@pytest.mark.asyncio
async def test_racing_handles_cannot_both_update_version_one(relay):
    await create(wallet_with_key().app_records(*TASK))
    results = await asyncio.gather(*[
        wallet_with_key().update_app_record(*TASK, "settings", {"language": key},
                                             expected_version=1, idempotency_key=key)
        for key in ("en", "de")
    ], return_exceptions=True)
    assert sum(isinstance(r, AppRecordConflict) for r in results) == 1
    assert len(relay.events) == 4


@pytest.mark.asyncio
async def test_unreadable_or_substituted_state_is_not_empty(relay):
    w = wallet_with_key()
    scope = w.app_records(*TASK)
    relay.offline = True
    with pytest.raises(AppRecordUnavailable):
        await create(scope)
    relay.offline = False
    await create(scope)
    event = relay.events[1]  # encrypted index
    event.sig = "00"*64
    with pytest.raises(AppRecordUnavailable):
        await scope.list()
    await create(w.app_records("garden", "member-1"))
    event.content = relay.events[3].content
    event.sign(w.privkey_hex)
    with pytest.raises(AppRecordUnavailable):
        await create(scope, key="malformed")
    assert len(relay.events) == 4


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
    assert len(relay.events) == 2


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


def plaintext(wallet, event):
    return json.loads(NIP44Encrypt(wallet.k).decrypt(event.content, wallet.pubkey_hex))


def coordinate(event):
    return event.tags.get_tag_value_pos("d")


@pytest.mark.asyncio
async def test_index_is_metadata_only_and_reads_are_selective(relay):
    wallet = wallet_with_key()
    scope = wallet.app_records(*TASK)
    await create(scope)
    await scope.put("plan", REPORT, record_type="report", idempotency_key="save")
    settings, first, plan, index = relay.events
    assert coordinate(first) == coordinate(index)
    assert len({coordinate(e) for e in relay.events}) == 3
    assert plaintext(wallet, settings)["payload"] == PREF
    assert plaintext(wallet, plan)["payload"] == REPORT
    data = plaintext(wallet, index)
    assert data["schema_version"] == 2
    assert data["records"] == {
        "settings": {"record_type": "preferences", "version": 1},
        "plan": {"record_type": "report", "version": 1},
    }
    assert all(x not in json.dumps(data) for x in ("markdown", "Barbecue", "language", "payload"))
    # Model a relay that discards superseded replaceable events.
    relay.events.remove(first)
    relay.queries.clear()
    assert len(await scope.list()) == 2
    assert await scope.receipt("save") == {"record_id": "plan", "version": 1}
    assert await scope.get("unknown") is None
    assert relay.queries == [coordinate(index)] * 3
    relay.queries.clear()
    assert (await scope.get("plan"))["payload"] == REPORT
    assert relay.queries == [coordinate(index), coordinate(plan)]


@pytest.mark.asyncio
async def test_body_ack_lost_is_not_a_committed_write(relay):
    relay.fail_ack_at = 1
    with pytest.raises(AppRecordPending):
        await create(wallet_with_key().app_records(*TASK))
    scope = wallet_with_key().app_records(*TASK)
    assert await scope.receipt("new") is None
    assert not await scope.list()
    assert await scope.get("settings") is None
    with pytest.raises(AppRecordConflict):
        await create(scope, {"language": "en"})
    assert len(relay.events) == 1
    await create(scope)
    assert len(relay.events) == 2
    assert (await scope.get("settings"))["payload"] == PREF


@pytest.mark.asyncio
async def test_update_interrupted_before_index_preserves_old_version(relay):
    scope = wallet_with_key().app_records(*TASK)
    await create(scope)
    relay.fail_before = 4
    with pytest.raises(AppRecordPending):
        await scope.update("settings", {"language":"it"}, expected_version=1, idempotency_key="edit")
    assert coordinate(relay.events[0]) != coordinate(relay.events[2])
    scope = wallet_with_key().app_records(*TASK)
    assert (await scope.get("settings"))["payload"] == PREF
    assert await scope.receipt("edit") is None
    relay.fail_before = None
    await scope.update("settings", {"language":"it"}, expected_version=1, idempotency_key="edit")
    assert len(relay.events) == 4
    assert (await scope.get("settings"))["payload"] == {"language":"it"}
    assert (await scope.receipt("new"))["version"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "signature", "substitute", "changed"])
async def test_dangling_or_corrupt_record_fails_closed(relay, fault):
    wallet = wallet_with_key()
    scope = wallet.app_records(*TASK)
    await create(scope)
    await create(wallet.app_records("garden", TASK[1]))
    event = relay.events[0]
    if fault == "missing":
        relay.events.remove(event)
    elif fault == "signature":
        event.sig = "00"*64
    elif fault == "substitute":
        event.content = relay.events[2].content
        event.sign(wallet.privkey_hex)
    else:
        body = plaintext(wallet, event)
        body["payload"] = {"language": "es"}
        event.content = NIP44Encrypt(wallet.k).encrypt(json.dumps(body), to_pub_k=wallet.pubkey_hex)
        event.sign(wallet.privkey_hex)
    count_before = len(relay.events)
    assert len(await scope.list()) == 1
    with pytest.raises(AppRecordUnavailable):
        await scope.get("settings")
    with pytest.raises(AppRecordUnavailable):
        await scope.update("settings", PREF, expected_version=1, idempotency_key="edit")
    assert len(relay.events) == count_before


@pytest.mark.asyncio
async def test_reports_can_exceed_old_combined_snapshot_limit(relay):
    scope = wallet_with_key().app_records(*TASK)
    for i in range(5):
        await scope.put(f"r{i}", {"title": str(i), "markdown": "a"*12000},
                        record_type="report", idempotency_key=f"save{i}")
    assert len(await scope.list()) == 5
    assert len(relay.events) == 10
    assert (await scope.get("r0"))["payload"]["markdown"] == "a"*12000


async def legacy_wallet():
    # Original v1 wire format, independent of the v2 writer.
    import hashlib

    def digest(value):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    wallet = wallet_with_key()
    scope = digest(["acorn-connect-v1", *TASK])
    data = {"schema_version": 1, "scope": scope, "records": {}, "receipts": {}}
    for key, name, kind, payload in [("new", "settings", "preferences", PREF),
                                     ("save", "plan", "report", REPORT)]:
        data["records"][name] = dict(record_type=kind, payload=payload, version=1)
        data["receipts"][digest(key)] = dict(record_id=name, version=1,
                                              digest=digest([name,kind,payload,0]))
    await wallet.set_wallet_info("__acorn_app_v1_"+scope, json.dumps(data), record_kind=KIND, verify=True)
    return wallet


@pytest.mark.asyncio
async def test_legacy_writes_preserve_format_and_migration_preserves_receipts(relay):
    wallet = await legacy_wallet()
    scope = wallet.app_records(*TASK)
    assert (await scope.get("plan"))["payload"] == REPORT
    assert len(relay.events) == 1
    await scope.update("settings", {"compact":False}, expected_version=1, idempotency_key="edit")
    assert len(relay.events) == 2
    assert plaintext(wallet, relay.events[-1])["schema_version"] == 1
    before = await scope.list()
    await scope.migrate()
    assert len(relay.events) == 5
    assert coordinate(relay.events[0]) == coordinate(relay.events[-1])
    assert plaintext(wallet, relay.events[-1])["schema_version"] == 2
    reopened = wallet_with_key().app_records(*TASK)
    await reopened.migrate()
    assert await reopened.list() == before
    assert (await reopened.get("plan"))["payload"] == REPORT
    assert (await reopened.get("settings"))["payload"] == {"compact":False}
    assert (await create(reopened))["version"] == 1
    assert (await reopened.receipt("edit"))["version"] == 2
    assert len(relay.events) == 5
    assert (await reopened.update("settings", PREF, expected_version=2, idempotency_key="next"))["version"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_ack", [2, 3, 4])
async def test_migration_is_restartable_at_every_publication(relay, lost_ack):
    wallet = await legacy_wallet()
    relay.fail_ack_at = lost_ack
    with pytest.raises(AppRecordPending):
        await wallet.app_records(*TASK).migrate()
    scope = wallet_with_key().app_records(*TASK)
    assert (await scope.get("plan"))["payload"] == REPORT
    assert (await scope.get("settings"))["payload"] == PREF
    await scope.migrate()
    assert len(relay.events) == 4
    assert plaintext(wallet, relay.events[-1])["schema_version"] == 2


@pytest.mark.asyncio
async def test_full_index_rejects_before_staging_body(relay, monkeypatch):
    from acorn import app_records

    wallet = wallet_with_key()
    scope = wallet.app_records(*TASK)
    await create(scope)
    raw = NIP44Encrypt(wallet.k).decrypt(relay.events[-1].content, wallet.pubkey_hex)
    monkeypatch.setattr(app_records, "MAX_BYTES", len(raw.encode()))
    with pytest.raises(ValueError, match="size limit"):
        await scope.put("plan", REPORT, record_type="report", idempotency_key="save")
    assert len(relay.events) == 2
    assert await scope.receipt("save") is None
    assert (await scope.get("settings"))["payload"] == PREF


@pytest.mark.asyncio
async def test_intervening_index_replacement_is_not_overwritten(relay, monkeypatch):
    from acorn.app_records import AppRecords

    scope = wallet_with_key().app_records(*TASK)
    await create(scope)
    # Capture a valid competing update from a separate writer's timeline.
    await scope.update("settings", {"compact": False}, expected_version=1, idempotency_key="other")
    competing = relay.events[2:]
    del relay.events[2:]
    stage = AppRecords._stage

    async def interleave(self, *args):
        await stage(self, *args)
        relay.events.extend(competing)

    with monkeypatch.context() as patch:
        patch.setattr(AppRecords, "_stage", interleave)
        with pytest.raises(AppRecordConflict):
            await scope.put("plan", REPORT, record_type="report", idempotency_key="save")
    assert await scope.get("plan") is None
    assert await scope.receipt("save") is None
    assert (await scope.get("settings"))["version"] == 2
    assert len(relay.events) == 5
    await scope.put("plan", REPORT, record_type="report", idempotency_key="save")
    assert len(relay.events) == 6
    assert (await scope.get("settings"))["version"] == 2
    assert (await scope.get("plan"))["payload"] == REPORT
