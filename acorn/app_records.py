"""Scoped Acorn Connect records for a trusted gateway with one writer per collection."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Annotated, Literal, TYPE_CHECKING
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from stroma import NIP44Encrypt

if TYPE_CHECKING:
    from .acorn import Acorn

# Use the existing private state kind, never the personal record catalogue.
KIND = 37376
MAX_BYTES = 48 * 1024
MAX_WRITES = 128
_LOCKS = WeakValueDictionary()
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
_APP = re.compile(r"[a-z][a-z0-9_-]{0,62}(?:\.[a-z][a-z0-9_-]{0,62})*")
_SECRET = re.compile(r"nsec1[a-z0-9]{58}|cashu[ab][a-z0-9_-]{20,}", re.I)


class AppRecordConflict(ValueError):
    """The identifier, expected version or idempotency key conflicts."""


class AppRecordUnavailable(RuntimeError):
    """The authoritative collection could not be read safely."""


class AppRecordPending(RuntimeError):
    """Publication is uncertain. Retry only the identical request and key."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Report(_Strict):
    title: str = Field(min_length=1, max_length=240)
    markdown: str = Field(min_length=1, max_length=16384)
    created_at: int | None = Field(default=None, ge=0)


Setting = Annotated[str, Field(max_length=256)] | bool | int
_PREFERENCES = TypeAdapter(dict[str, Setting])


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value) or _SECRET.search(value):
        raise ValueError("Invalid application record identifier")
    return value


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


def _payload(kind, value):
    try:
        if kind == "report":
            clean = _Report.model_validate(value).model_dump(exclude_none=True)
        elif kind == "preferences" and isinstance(value, dict) and 1 <= len(value) <= 32:
            clean = _PREFERENCES.validate_python(value, strict=True)
            for name in clean:
                _identifier(name)
                if re.search("password|secret|token|nsec|mnemonic|private.?key|proof|journal", name, re.I):
                    raise ValueError
        else:
            raise ValueError
        raw = _encode(clean)
        if len(raw) > 16384 or _SECRET.search(raw.decode()):
            raise ValueError
        return clean
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Invalid or sensitive application record payload") from None


class _Entry(_Strict):
    record_type: Literal["report", "preferences"]
    version: int = Field(ge=1, le=MAX_WRITES)


class _Record(_Entry):
    payload: dict


class _Body(_Record):
    schema_version: Literal[2]
    scope: str
    request: str
    record_id: str


class _Receipt(_Strict):
    digest: str = Field(pattern="^[a-f0-9]{64}$")
    record_id: str
    version: int = Field(ge=1, le=MAX_WRITES)

    def result(self):
        return {"record_id": self.record_id, "version": self.version}


class _Manifest(_Strict):
    scope: str
    records: dict[str, _Entry] = Field(max_length=MAX_WRITES)
    receipts: dict[str, _Receipt] = Field(max_length=MAX_WRITES)

    def check(self, scope):
        if self.scope != scope:
            raise ValueError
        expected = set()
        for name, row in self.records.items():
            _identifier(name)
            if isinstance(row, _Record):
                _payload(row.record_type, row.payload)
            if row.record_type == "report" and row.version != 1:
                raise ValueError
            expected.update((name, v) for v in range(1, row.version + 1))
        for request, receipt in self.receipts.items():
            if not re.fullmatch("[a-f0-9]{64}", request):
                raise ValueError
            expected.remove((receipt.record_id, receipt.version))
        if expected:
            raise ValueError

    def pointer(self, name):
        # The latest receipt already binds the version and content. Reuse its
        # request hash as the locator rather than storing a second pointer.
        version = self.records[name].version
        return next(k for k, r in self.receipts.items()
                    if r.record_id == name and r.version == version)


class _Collection(_Manifest):
    schema_version: Literal[1]
    records: dict[str, _Record] = Field(max_length=MAX_WRITES)


class _Index(_Manifest):
    schema_version: Literal[2]


_MANIFEST = TypeAdapter(Annotated[_Collection | _Index, Field(discriminator="schema_version")])


def _serialize(data):
    raw = _encode(data.model_dump())
    if len(raw) > MAX_BYTES:
        raise ValueError("Application collection size limit reached")
    return raw.decode()


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class AppRecords:
    """One app and pairwise account. The gateway must authorize every operation."""

    _wallet: Acorn
    _scope: str = field(init=False)

    def __init__(self, wallet: Acorn, app_id: str, account_id: str):
        if not isinstance(app_id, str) or len(app_id) > 128 or not _APP.fullmatch(app_id):
            raise ValueError("Invalid application ID")
        scope = _digest(["acorn-connect-v1", app_id, _identifier(account_id)])
        object.__setattr__(self, "_wallet", wallet)
        object.__setattr__(self, "_scope", scope)

    @property
    def _label(self):
        return "__acorn_app_v1_" + self._scope

    def _body_label(self, request):
        return "__acorn_app_record_v2_" + _digest([self._scope, request])

    def _lock(self):
        # The gateway must still serialize writers across processes.
        key = (asyncio.get_running_loop(), self._wallet.pubkey_hex, self._scope)
        return _LOCKS.setdefault(key, asyncio.Lock())

    async def _fetch(self, label):
        w = self._wallet
        coordinate = w._record_label_hash(label)
        try:
            event = await w._async_get_wallet_info(w._record_lookup_filter(coordinate, KIND), coordinate)
            if event is None:
                return None, None
            if (event.kind != KIND or event.pub_key != w.pubkey_hex
                    or list(event.tags) != [["d", coordinate]] or not event.is_valid()):
                raise ValueError
            raw = NIP44Encrypt(w.k).decrypt(event.content, w.pubkey_hex)
            if len(raw.encode()) > MAX_BYTES:
                raise ValueError
            return raw, w._event_timestamp(event)
        except Exception:
            raise AppRecordUnavailable("Cannot verify application event") from None

    async def _read(self):
        # Keep the original collection coordinate as the single commit point.
        previous = await self._fetch(self._label)
        raw, _ = previous
        if raw is None:
            return _Index(schema_version=2, scope=self._scope, records={}, receipts={}), previous
        try:
            data = _MANIFEST.validate_json(raw)
            data.check(self._scope)
            return data, previous
        except Exception:
            raise AppRecordUnavailable("Cannot verify application collection") from None

    async def _record(self, data, name):
        entry = data.records[name]
        if isinstance(data, _Collection):
            return entry
        request = data.pointer(name)
        raw, _ = await self._fetch(self._body_label(request))
        try:
            body = _Body.model_validate_json(raw)
            if (body.scope != self._scope or body.request != request or body.record_id != name
                    or body.version != entry.version or body.record_type != entry.record_type):
                raise ValueError
            clean = _payload(body.record_type, body.payload)
            if _digest([name, entry.record_type, clean, entry.version - 1]) != data.receipts[request].digest:
                raise ValueError
            return _Record(**entry.model_dump(), payload=clean)
        except Exception:
            raise AppRecordUnavailable("Cannot verify indexed application record") from None

    async def get(self, record_id: str):
        """Fetch the committed version. A dangling index entry is an error."""
        _identifier(record_id)
        data, _ = await self._read()
        if record_id not in data.records:
            return None
        row = await self._record(data, record_id)
        return {"record_id": record_id, **row.model_dump()}

    async def list(self):
        """Return deterministic metadata only, without payloads or relay identifiers."""
        data, _ = await self._read()
        return [{"record_id": name, "record_type": row.record_type, "version": row.version}
                for name, row in sorted(data.records.items())]

    async def receipt(self, idempotency_key: str):
        """Look up an original write result without publishing or returning content."""
        request = _digest(_identifier(idempotency_key))
        data, _ = await self._read()
        found = data.receipts.get(request)
        return found.result() if found else None

    async def put(self, record_id: str, payload: dict, *, record_type: str, idempotency_key: str):
        """Create a record. An existing ID cannot be overwritten by create."""
        return await self._write(record_id, record_type, payload, 0, idempotency_key)

    async def update(self, record_id: str, payload: dict, *, expected_version: int, idempotency_key: str):
        """Replace preferences only. Completed reports are immutable in this pilot."""
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("Expected a positive record version")
        return await self._write(record_id, "preferences", payload, expected_version, idempotency_key)

    async def _write(self, record_id, kind, payload, expected, key):
        _identifier(record_id)
        request = _digest(_identifier(key))
        clean = _payload(kind, payload)
        digest = _digest([record_id, kind, clean, expected])
        async with self._lock():
            data, previous = await self._read()
            prior = data.receipts.get(request)
            if prior:
                if prior.digest != digest:
                    raise AppRecordConflict("Idempotency key already used for another request")
                return prior.result()
            row = data.records.get(record_id)
            if (row.version if row else 0) != expected or (row and row.record_type != kind):
                raise AppRecordConflict("Record already exists, is immutable or has a different version")
            if len(data.receipts) >= MAX_WRITES:
                raise ValueError("Application collection write limit reached")
            version = expected + 1
            receipt = _Receipt(digest=digest, record_id=record_id, version=version)
            if row and isinstance(data, _Index):
                # Never replace a dangling or corrupt preference.
                await self._record(data, record_id)
            record = _Record(record_type=kind, version=version, payload=clean)
            data.records[record_id] = (record if isinstance(data, _Collection)
                                       else _Entry(record_type=kind, version=version))
            data.receipts[request] = receipt
            raw = _serialize(data)  # Check capacity before staging anything.
            if isinstance(data, _Index):
                await self._stage(data, record_id, record)
            await self._commit(raw, previous)
            return receipt.result()

    async def _publish(self, label, raw, previous=None):
        try:
            result = await self._wallet.set_wallet_info(
                label, raw, record_kind=KIND, verify=True,
                preflight_existing=False, previous_created_at=previous,
            )
            if not result["verified"]:
                raise ValueError
            observed, _ = await self._fetch(label)
            if observed != raw:
                raise ValueError
        except Exception:
            raise AppRecordPending("Publication unconfirmed. Retry the identical operation") from None

    async def _stage(self, index, name, record):
        request = index.pointer(name)
        label = self._body_label(request)
        body = _Body(schema_version=2, scope=self._scope, request=request,
                     record_id=name, **record.model_dump())
        raw = _serialize(body)
        saved, _ = await self._fetch(label)
        if saved is None:
            await self._publish(label, raw)
        elif saved != raw:
            raise AppRecordConflict("Staged application record does not match request")

    async def _commit(self, raw, previous):
        # Check for intervening writes during staging. This is not relay CAS.
        if await self._fetch(self._label) != previous:
            raise AppRecordConflict("Collection changed during publication")
        await self._publish(self._label, raw, previous[1])

    async def migrate(self):
        """Explicitly convert a v1 snapshot. Safe to resume with the same collection."""
        async with self._lock():
            old, previous = await self._read()
            if isinstance(old, _Index):
                return
            index = _Index(schema_version=2, scope=self._scope, receipts=old.receipts,
                           records={name: _Entry(record_type=r.record_type, version=r.version)
                                    for name, r in old.records.items()})
            raw = _serialize(index)
            for name, row in old.records.items():
                digest = _digest([name, row.record_type, row.payload, row.version - 1])
                if index.receipts[index.pointer(name)].digest != digest:
                    raise AppRecordUnavailable("Cannot verify legacy receipt")
            for name, row in old.records.items():
                await self._stage(index, name, row)
            await self._commit(raw, previous)
