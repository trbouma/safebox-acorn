"""Zero-fee Clear splits and the shared one-submission payment journal."""

import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet
from stroma import Event, NIP44Encrypt

from acorn import sweep, sweep_restore
from acorn.b_dhke import step1_alice
from acorn.func_utils import normalize_mint_url
from acorn.mint_checks import checkstate
from acorn.models import TokenV3, TokenV3Token
from acorn.token_codec import decode_cashu_token, encode_cashu_token


@dataclass(frozen=True)
class ClearSplitResult:
    mint: str
    unit: str
    keyset: str
    received: int
    charged: int
    change: int
    proof_event_id: str
    history_event_id: str
    change_token: str = field(repr=False)


class SplitPendingError(RuntimeError):
    """Keep the same operation and inputs. A swap may already have committed."""


def _digest(*values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _reference(wallet, operation_id):
    if not isinstance(operation_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_.:-]{1,128}", operation_id
    ):
        raise ValueError("Invalid split operation ID")
    return _digest(wallet.pubkey_hex, operation_id)


class _SplitJournal:
    """Single-host encrypted SQLite journal. Use one authoritative file per receiver."""

    def __init__(self, path, key, *, create=False):
        self._uri = Path(path).absolute().as_uri() + "?mode=rw"
        self._cipher = Fernet(key)
        if create:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with closing(self._connect()) as db, db:
                db.execute("CREATE TABLE info (seal BLOB NOT NULL)")
                db.execute("INSERT INTO info VALUES (?)", (self._cipher.encrypt(self._seal),))
                db.execute("CREATE TABLE splits (ref TEXT PRIMARY KEY, payload BLOB NOT NULL)")
                db.execute("CREATE TABLE claims (fingerprint TEXT PRIMARY KEY, ref TEXT NOT NULL)")
        with closing(self._connect()) as db:
            self._check(db)

    def _connect(self):
        db = sqlite3.connect(self._uri, uri=True)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def _check(self, db):
        if self._cipher.decrypt(db.execute("SELECT seal FROM info").fetchone()[0]) != self._seal:
            raise ValueError("Wrong split journal")

    def _read(self, db, ref):
        self._check(db)
        record = db.execute("SELECT payload FROM splits WHERE ref=?", (ref,)).fetchone()
        if record is None:
            return None
        row = json.loads(self._cipher.decrypt(record[0]))
        if row["ref"] != ref:
            raise ValueError("Split journal reference mismatch")
        return row

    def _get(self, ref):
        with closing(self._connect()) as db:
            return self._read(db, ref)

    def status(self, wallet, operation_id):
        """Return progress without disclosing the token or blinding material."""
        row = self._get(_reference(wallet, operation_id))
        return row["state"] if row else None

    def _save(self, row, previous):
        # A single winner may submit. Other processes must reload, even if
        # they prepared different blinded outputs for the same operation.
        ref = row["ref"]
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._read(db, ref)
            if current != previous:
                raise SplitPendingError("Split state changed. Retry the original operation.")
            payload = self._cipher.encrypt(json.dumps(row, sort_keys=True).encode())
            if previous is None:
                try:
                    db.executemany(
                        "INSERT INTO claims VALUES (?,?)",
                        [(_digest(row["intent"]["mint"], y), ref) for y in row["swap"]["inputs"]],
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("A proof is already reserved by another split") from None
                db.execute("INSERT INTO splits VALUES (?,?)", (ref, payload))
            else:
                db.execute("UPDATE splits SET payload=? WHERE ref=?", (payload, ref))
        return row


class ClearSplitJournal(_SplitJournal):
    """Authoritative encrypted journal for Clear splits."""

    _seal = b"acorn-clear-split-v1"


def _validate(wallet, token, mint, unit, keyset, price, max_tender, *, cash=False):
    if (
        type(price) is not int
        or type(max_tender) is not int
        or not 0 < price < max_tender <= 2**53 - 1
    ):
        raise ValueError("Require a positive price and a larger bounded tender limit")
    asset = "sat" if cash else "Clear"
    if not all(isinstance(v, str) for v in (mint, unit, keyset)):
        raise ValueError(f"Expected string {asset} offer identifiers")
    if cash:
        valid_asset = unit == "sat" and re.fullmatch(
            r"00[0-9a-f]{14}|01[0-9a-f]{64}", keyset
        )
    else:
        valid_asset = re.fullmatch(r"cmu-[0-9a-f]{16}", unit) and re.fullmatch(
            r"01[0-9a-f]{64}", keyset
        )
    url = urlsplit(mint)
    if (
        not url.hostname
        or re.search(r"[\s\\?#]", mint)
        or url.port == 0
        or url.username is not None
        or normalize_mint_url(mint) != mint
        or (url.scheme != "https" and url.hostname not in ("localhost", "127.0.0.1"))
        or not valid_asset
    ):
        raise ValueError(
            "Expected trusted sat mint and full keyset"
            if cash
            else "Expected trusted Clear mint, CMU and full keyset"
        )
    if (
        not isinstance(token, str)
        or len(token) > 8192
        or not re.fullmatch(r"cashuB[A-Za-z0-9_-]+={0,2}", token)
    ):
        raise ValueError("Expected a bounded cashuB token")
    try:
        decoded = decode_cashu_token(token)
    except ValueError:
        # Do not chain decoder exceptions containing bearer material.
        raise ValueError(f"Invalid {asset} token encoding") from None
    proofs = decoded.get_proofs()
    if (
        decoded.unit != unit
        or decoded.get_mints() != [mint]
        or not 1 <= len(proofs) <= 128
        or any(
            p.id != keyset
            or p.amount <= 0
            or not p.secret
            or not re.fullmatch(r"0[23][0-9a-f]{64}", p.C)
            or (cash and p.secret.lstrip().startswith("["))
            or p.witness
            for p in proofs
        )
    ):
        raise ValueError(f"Token does not match the expected {asset} offer")
    total = sum(p.amount for p in proofs)
    if not price < total <= max_tender:
        raise ValueError("Split requires overpayment within the approved limit")
    ys = [wallet._canonical_proof_y(p) for p in proofs]
    if len(set(ys)) != len(ys):
        raise ValueError("Duplicate input proof")
    return proofs, ys, total


async def _prepare(wallet, intent, ys):
    mint, unit, keyset = (intent[k] for k in ("mint", "unit", "keyset"))
    known = wallet.known_mints.get(keyset)
    if known and normalize_mint_url(known) != mint:
        raise ValueError("Keyset belongs to another mint")
    own = await wallet.get_clear_proofs(mint, unit)
    if set(ys).intersection(wallet._canonical_proof_y(p) for p in own):
        raise ValueError("Cannot split the receiver's existing proofs")
    rows = await sweep.keysets(mint)
    active = [r for r in rows if r.get("unit") == unit and r.get("active") is True]
    if (
        len(active) != 1
        or active[0]["id"] != keyset
        or "input_fee_ppk" not in active[0]
        or sweep._fee(active[0]) != 0
    ):
        raise ValueError("Require the selected active, zero-fee Clear keyset")
    swap = await _prepare_swap(wallet, intent, ys, fee=0)
    swap["proof_count_after"] = sum(p.id == keyset for p in own) + swap["payment_count"]
    return swap


async def _prepare_swap(wallet, intent, ys, *, fee, input_amounts=()):
    mint, unit, keyset = (intent[k] for k in ("mint", "unit", "keyset"))
    payment = wallet.powers_of_2_sum(intent["charged"])
    amounts = payment + wallet.powers_of_2_sum(
        intent["received"] - intent["charged"] - fee
    )
    async with httpx.AsyncClient(timeout=15) as client:
        info = await client.get(mint + "/v1/info")
        info.raise_for_status()
        if info.json().get("nuts", {}).get("9", {}).get("supported") is not True:
            raise ValueError("Split requires mint restore support")
        response = await client.get(mint + "/v1/keys/" + keyset)
        response.raise_for_status()
        keys = wallet._validated_swap_keys(response.json(), keyset, unit=unit)
        if any(str(amount) not in keys for amount in (*amounts, *input_amounts)):
            raise ValueError("Unsupported split denomination")
        await _require_unspent(client, mint, ys)
    outputs, recovery = [], []
    for amount in amounts:
        secret = secrets.token_hex(32)
        point, factor, y = step1_alice(secret)
        output = {"id": keyset, "amount": amount, "B_": point.serialize().hex()}
        outputs.append(output)
        recovery.append(
            dict(
                output, secret=secret, r=factor.private_key.hex(), Y=y.serialize().hex()
            )
        )
    if len({o["B_"] for o in outputs}) != len(outputs):
        raise RuntimeError("Duplicate blinded output")
    return {
        "mint": mint,
        "inputs": ys,
        "outputs": outputs,
        "recovery": recovery,
        "payment_count": len(payment),
    }


async def _require_unspent(client, mint, ys):
    states = await checkstate(
        client,
        url=mint + "/v1/checkstate",
        json={"Ys": ys},
        headers={"Content-Type": "application/json"},
    )
    entries = states.json()["states"]
    if len(entries) != len(ys) or {
        r["Y"]: r["state"] for r in entries
    } != dict.fromkeys(ys, "UNSPENT"):
        raise ValueError("Split inputs must all be unspent")


def _signed(wallet, kind, payload):
    content = NIP44Encrypt(wallet.k).encrypt(
        payload.model_dump_json(by_alias=True, exclude_none=True),
        to_pub_k=wallet.pubkey_hex,
    )
    event = Event(kind=kind, content=content, pub_key=wallet.pubkey_hex)
    event.sign(wallet.privkey_hex)
    return event


def _partition(wallet, row, proofs, fee):
    swap, intent = row["swap"], row["intent"]
    mint, unit = intent["mint"], intent["unit"]
    # NUT-09 may reorder even identically denominated outputs.
    by_secret = {p.secret: p for p in proofs}
    ordered = [by_secret[m["secret"]] for m in swap["recovery"]]
    cut = swap["payment_count"]
    earned, returned = ordered[:cut], ordered[cut:]
    change = intent["received"] - intent["charged"] - fee
    if (
        len(proofs) != len(ordered)
        or len(by_secret) != len(ordered)
        or sum(p.amount for p in earned) != intent["charged"]
        or sum(p.amount for p in returned) != change
        or any(p.id != intent["keyset"] for p in ordered)
    ):
        raise RuntimeError("Invalid restored split")
    token = encode_cashu_token(
        TokenV3(token=[TokenV3Token(mint=mint, proofs=returned)], unit=unit), "cashuB"
    )
    return earned, token


def _publication(wallet, row, proofs):
    from acorn.acorn import CLEAR_HISTORY_KIND, CLEAR_PROOF_KIND

    intent = row["intent"]
    mint, unit = intent["mint"], intent["unit"]
    earned, token = _partition(wallet, row, proofs, fee=0)
    state = wallet._validate_clear_proof_state(
        {"mint": mint, "unit": unit, "proofs": earned}
    )
    event = _signed(wallet, CLEAR_PROOF_KIND, state)
    entry = wallet._validate_clear_history(
        {
            "direction": "in",
            "operation": "accept",
            "mint": mint,
            "unit": unit,
            "amount": intent["charged"],
            "timestamp": int(time.time()),
            "memo": "Clear payment with change",
            "created": [event.id],
        }
    )
    history = _signed(wallet, CLEAR_HISTORY_KIND, entry)
    return {
        "ref": row["ref"],
        "intent": intent,
        "state": "publishing",
        "change_token": token,
        "events": [event.data(), history.data()],
        "proof_count_after": row["swap"].get("proof_count_after"),
    }


async def _publish(wallet, data):
    event = Event.load(data, validate=True)
    if event is None or event.id != data["id"] or event.pub_key != wallet.pubkey_hex:
        raise ValueError("Invalid split event")
    query = [
        {
            "authors": [wallet.pubkey_hex],
            "kinds": [event.kind],
            "ids": [event.id],
            "limit": 1,
        }
    ]
    async with wallet._client_pool([wallet.home_relay]) as client:
        if any(e.id == event.id for e in await client.query(query)):
            return
        client.publish(event)
    async with wallet._client_pool([wallet.home_relay]) as client:
        if not any(e.id == event.id for e in await client.query(query)):
            raise SplitPendingError("Split publication needs verification")


def _result(row):
    intent = row["intent"]
    return ClearSplitResult(
        intent["mint"],
        intent["unit"],
        intent["keyset"],
        intent["received"],
        intent["charged"],
        intent["received"] - intent["charged"],
        row["proof_event_id"],
        row["history_event_id"],
        row["change_token"],
    )


async def accept(
    wallet,
    journal,
    operation_id,
    token,
    *,
    mint,
    unit,
    keyset,
    price,
    max_tender,
    request_digest,
):
    if isinstance(journal, _SplitJournal) and not isinstance(
        journal, ClearSplitJournal
    ):
        raise TypeError("Require a Clear split journal")
    return await _execute(
        wallet,
        journal,
        operation_id,
        token,
        mint=mint,
        unit=unit,
        keyset=keyset,
        price=price,
        max_tender=max_tender,
        request_digest=request_digest,
        prepare=_prepare,
        publication=_publication,
        deliver=_deliver,
        result=_result,
    )


async def _deliver(wallet, journal, row, _resumed):
    for event in row["events"]:
        await _publish(wallet, event)
    await wallet._publish_balance_snapshot_best_effort(refresh_clear=True)
    completed = journal._save(
        {
            "ref": row["ref"],
            "intent": row["intent"],
            "state": "complete",
            "proof_event_id": row["events"][0]["id"],
            "history_event_id": row["events"][1]["id"],
            "change_token": row["change_token"],
        },
        row,
    )
    from . import clear_consolidation

    intent = row["intent"]
    clear_consolidation.schedule(
        wallet, intent["mint"], intent["unit"], intent["keyset"], row.get("proof_count_after")
    )
    return completed


async def _execute(
    wallet,
    journal,
    operation_id,
    token,
    *,
    mint,
    unit,
    keyset,
    price,
    max_tender,
    request_digest,
    prepare,
    publication,
    deliver,
    result,
    max_fee=None,
):
    """Share the one-submission state machine without changing Clear journal rows."""
    if not isinstance(request_digest, str) or not re.fullmatch(
        r"[0-9a-f]{64}", request_digest
    ):
        raise ValueError("Expected a SHA-256 request digest")
    ref = _reference(wallet, operation_id)
    proofs, ys, received = _validate(
        wallet, token, mint, unit, keyset, price, max_tender, cash=max_fee is not None
    )
    intent = {
        "mint": mint,
        "unit": unit,
        "keyset": keyset,
        "charged": price,
        "received": received,
        "max_tender": max_tender,
        "request": request_digest,
        "token_hash": _digest(token),
        "receiver": wallet.pubkey_hex,
        "relay": wallet.home_relay,
    }
    if max_fee is not None:
        intent["max_fee"] = max_fee
        intent["input_amounts"] = [p.amount for p in proofs]
    row = journal._get(ref)
    if row is not None:
        if row["intent"] != intent:
            raise ValueError("Split does not match original operation")
        if row["state"] == "complete":
            return result(row)
    await wallet.acquire_lock()
    try:
        row = journal._get(ref)
        if row is not None and row["intent"] != intent:
            raise ValueError("Split does not match original operation")
        if row is None:
            swap = await prepare(wallet, intent, ys)
            await wallet._withdrawal_preflight()
            row = journal._save(
                {"ref": ref, "intent": intent, "state": "swapping", "swap": swap}, None
            )
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    response = await client.post(
                        mint + "/v1/swap",
                        json={
                            "inputs": [p.to_dict() for p in proofs],
                            "outputs": swap["outputs"],
                        },
                    )
                    response.raise_for_status()
            except httpx.HTTPError:
                raise SplitPendingError(
                    "Swap outcome uncertain. Resume the same split."
                ) from None
        try:
            resumed_publication = row["state"] == "publishing"
            if row["state"] == "swapping":
                # Restore even on the fast path: verify the mint retained both
                # output sets and all input/output states before crediting funds.
                restored = await sweep_restore._restored(wallet, row["swap"])
                row = journal._save(publication(wallet, row, restored), row)
            if row["state"] == "publishing":
                row = await deliver(wallet, journal, row, resumed_publication)
            return result(row)
        except SplitPendingError:
            raise
        except Exception:  # noqa: BLE001 - never surface bearer material after submission
            asset = "Cash" if max_fee is not None else "Clear"
            raise SplitPendingError(
                f"Incomplete {asset} split. Resume the same operation."
            ) from None
    finally:
        await wallet.release_lock()
