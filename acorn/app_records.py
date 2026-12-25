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


class _Record(_Strict):
    record_type: Literal["report", "preferences"]
    version: int = Field(ge=1, le=MAX_WRITES)
    payload: dict


class _Receipt(_Strict):
    digest: str = Field(pattern="^[a-f0-9]{64}$")
    record_id: str
    version: int = Field(ge=1, le=MAX_WRITES)

    def result(self):
        return {"record_id": self.record_id, "version": self.version}


class _Collection(_Strict):
    schema_version: Literal[1]
    scope: str
    records: dict[str, _Record] = Field(max_length=MAX_WRITES)
    receipts: dict[str, _Receipt] = Field(max_length=MAX_WRITES)

    def check(self, scope):
        if self.scope != scope:
            raise ValueError
        expected = set()
        for name, row in self.records.items():
            _identifier(name)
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

    async def _read(self):
        w = self._wallet
        coordinate = w._record_label_hash(self._label)
        try:
            event = await w._async_get_wallet_info(w._record_lookup_filter(coordinate, KIND), coordinate)
            if event is None:
                return _Collection(schema_version=1, scope=self._scope, records={}, receipts={}), None
            if (event.kind != KIND or event.pub_key != w.pubkey_hex
                    or list(event.tags) != [["d", coordinate]] or not event.is_valid()):
                raise ValueError
            raw = NIP44Encrypt(w.k).decrypt(event.content, w.pubkey_hex)
            if len(raw.encode()) > MAX_BYTES:
                raise ValueError
            data = _Collection.model_validate_json(raw)
            data.check(self._scope)
            return data, w._event_timestamp(event)
        except Exception:
            # Never treat failed decryption, invalid signatures or relay errors as absence.
            raise AppRecordUnavailable("Cannot verify application collection") from None

    async def get(self, record_id: str):
        """Fetch one record including its content, or None for a missing ID."""
        _identifier(record_id)
        data, _ = await self._read()
        row = data.records.get(record_id)
        return {"record_id": record_id, **row.model_dump()} if row else None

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
        w = self._wallet
        # Serialize handles sharing this event loop. An external gateway must
        # serialize across workers since a relay has no conditional write.
        lock_key = (asyncio.get_running_loop(), w.pubkey_hex, self._scope)
        async with _LOCKS.setdefault(lock_key, asyncio.Lock()):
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
            data.records[record_id] = _Record(record_type=kind, version=version, payload=clean)
            data.receipts[request] = receipt
            raw = _encode(data.model_dump())
            if len(raw) > MAX_BYTES:
                raise ValueError("Application collection size limit reached")
            try:
                result = await w.set_wallet_info(
                    self._label, raw.decode(), record_kind=KIND, verify=True,
                    preflight_existing=False, previous_created_at=previous,
                )
                if not result["verified"]:
                    raise ValueError
                observed, _ = await self._read()
                if observed != data:
                    raise ValueError
            except Exception:
                raise AppRecordPending("Save unconfirmed. Retry with the same request and key") from None
            return receipt.result()
