"""Single-host encrypted outbox for Cash and Clear sweeps and funding."""
from contextlib import closing
from dataclasses import asdict
from functools import partial
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from stroma import BasicKeySigner, Event, Keys

from acorn.stroma_compat import KindOtherGiftWrap
from acorn.sweep import SweepLeg
from acorn import funding, sweep_restore
from acorn.token_codec import decode_cashu_token


def _digest(*items):
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()


class TransferJournal:
    """One persistent file and one separately managed Fernet key per deployment."""

    def __init__(self, path, key, *, create=False):
        self._uri = Path(path).absolute().as_uri() + "?mode=rw"
        self._cipher = Fernet(key)
        if create:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with closing(self._connect()) as db, db:
                db.execute("CREATE TABLE info (seal BLOB NOT NULL)")
                db.execute("INSERT INTO info VALUES (?)",
                           (self._cipher.encrypt(b'acorn-outbox-v1'),))
                db.execute("""CREATE TABLE transfers (
                    reference TEXT PRIMARY KEY, inputs TEXT UNIQUE NOT NULL,
                    active_keyset TEXT UNIQUE, payload BLOB NOT NULL)""")
        with closing(self._connect()) as db:
            self._check(db)

    def _connect(self):
        db = sqlite3.connect(self._uri, uri=True)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def _check(self, db):
        seal, = db.execute("SELECT seal FROM info").fetchone()
        if self._cipher.decrypt(seal) != b'acorn-outbox-v1':
            raise ValueError("Wrong transfer journal")

    def _save(self, row):
        return self._cipher.encrypt(json.dumps(row, sort_keys=True).encode())

    def _read(self, db, ref):
        self._check(db)
        item = db.execute("SELECT inputs,payload FROM transfers WHERE reference=?", (ref,)).fetchone()
        if item is None:
            return None
        row = json.loads(self._cipher.decrypt(item[1]))
        if (row['reference'], row['inputs']) != (ref, item[0]):
            raise ValueError("Transfer record mismatch")
        return row

    def _get(self, ref):
        with closing(self._connect()) as db:
            row = self._read(db, ref)
            if row is None:
                raise KeyError("No recorded transfer")
            return row

    def _reserve(self, ref, intent, *, before_reserve=None):
        # Commit before export. Only the successful inserter may touch the mint.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._read(db, ref)
            if row is not None:
                _check_intent(row, intent)
                return row, False
            leg = intent['leg']
            inputs = _digest(intent['source'], leg['mint'], leg['unit'], leg['_snapshot'])
            row = dict(reference=ref, inputs=inputs, intent=intent, state='exporting',
                       nonce='sweep-v1-' + secrets.token_hex(16))
            try:
                active = _digest(intent['source'], leg['mint'], leg['unit'], leg['input_keyset'])
                db.execute("INSERT INTO transfers VALUES (?,?,?,?)",
                           (ref, inputs, active, self._save(row)))
            except sqlite3.IntegrityError as exc:
                raise ValueError("Inputs already reserved by a different transfer") from exc
            # Only the winning insert runs the guard. A veto rolls back the
            # tentative row before any mint swap or bearer token export.
            if before_reserve is not None:
                allowed = before_reserve()
                if inspect.iscoroutine(allowed):
                    allowed.close()
                if allowed is not True:
                    raise PermissionError("Transfer reservation denied")
            return row, True

    def _advance(self, row, state, **data):
        # Concurrent resumers must adopt the same randomly wrapped event.
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            ref = row['reference']
            current = self._read(db, ref)
            if current is None or current['intent'] != row['intent']:
                raise ValueError("Transfer record missing or changed")
            if current['state'] != row['state']:
                # Confirmation may race a relay acknowledgment for the same event.
                if not (state == 'confirmed' and current['state'] == 'submitted'
                        and current['event_id'] == row['event_id']):
                    return current
            current.update(state=state, **data)
            if state == 'exported':
                current.pop('swap', None)
            if state == 'prepared':
                del current['token']
            if state == 'confirmed':
                del current['event']
                db.execute("UPDATE transfers SET active_keyset=NULL WHERE reference=?", (ref,))
            db.execute("UPDATE transfers SET payload=? WHERE reference=?", (self._save(current), ref))
            return current

    def status(self, wallet, operation_id):
        """Return public progress only. An interrupted export requires review."""
        return _result(self._get(_reference(wallet, operation_id)))

    def checked_status(self, wallet, operation_id, leg, *, recipient, relay):
        """Check the complete approved quote or sweep and return only public progress.

        Return None for an absent operation. A mismatch raises ValueError.
        Absence alone never proves that it is safe to submit a new debit.
        """
        ref = _reference(wallet, operation_id)
        intent = _intent(wallet, leg, recipient, relay, isinstance(leg, funding.FundingQuote))
        with closing(self._connect()) as db:
            row = self._read(db, ref)
        if row is None:
            return None
        _check_intent(row, intent)
        return _result(row)


def _reference(wallet, operation_id):
    if not isinstance(operation_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', operation_id):
        raise ValueError("Invalid operation ID")
    return _digest(wallet.pubkey_hex, operation_id)


def _result(row):
    return dict(state=row['state'], event_id=row.get('event_id'),
                recipient_amount=row['intent']['leg']['recipient_amount'])


def _intent(wallet, leg, recipient, relay, exact_amount):
    if exact_amount:
        if not isinstance(leg, funding.FundingQuote):
            raise ValueError("Expected an exact funding quote")
    elif not isinstance(leg, SweepLeg) or leg.blocked_reason:
        raise ValueError("An executable sweep leg is required")
    if not isinstance(recipient, str) or not recipient:
        raise ValueError("A recipient public key is required")
    destination = Keys(pub_k=recipient).public_key_hex()
    url = urlsplit(relay)
    if (url.scheme != 'wss' or not url.hostname or url.username is not None or url.fragment
            or url.query or url.port == 0 or any(c.isspace() for c in relay)):
        raise ValueError("Use a trusted secure recipient relay")
    intent = dict(source=wallet.pubkey_hex, recipient=destination, relay=relay, leg=asdict(leg))
    if exact_amount:
        intent["funding"] = True
    return intent


def _check_intent(row, intent):
    # Distinguish boolean and numeric terms even where Python equality does not.
    if json.dumps(row['intent'], sort_keys=True) != json.dumps(intent, sort_keys=True):
        raise ValueError("Transfer reference already bound to different terms")


def _reserve_transfer(journal, ref, intent, guard):
    if guard is None:
        # Preserve the original two-argument contract for existing adapters.
        return journal._reserve(ref, intent)
    return journal._reserve(ref, intent, before_reserve=guard)


async def submit(wallet, journal, operation_id, leg, recipient, relay, *, exact_amount=False,
                 before_reserve=None):
    ref = _reference(wallet, operation_id)
    intent = _intent(wallet, leg, recipient, relay, exact_amount)
    destination = intent['recipient']
    guard = None if before_reserve is None else partial(before_reserve, operation_id)
    try:
        row = journal._get(ref)
    except KeyError:
        await wallet._require_reachable_transfer_relays([relay])
        await sweep_restore.require_restore(wallet, leg)
        if exact_amount:
            row = await funding.export(wallet, journal, ref, intent, leg, guard=guard)
            return await _deliver(wallet, journal, row)
        row, owner = _reserve_transfer(journal, ref, intent, guard)
    else:
        _check_intent(row, intent)
        owner = False
    if owner:
        def checkpoint(inputs, messages, blinded):
            nonlocal row
            row = sweep_restore.checkpoint(wallet, journal, row, inputs, messages, blinded)
            return row["swap"]["outputs"]

        if leg.unit == 'sat':
            token = await wallet.issue_token(leg.recipient_amount, fee_quote=leg.fee_quote(),
                                             _sweep=leg, comment=row['nonce'], _checkpoint=checkpoint)
        else:
            exported = await wallet.export_clear_token(
                mint=leg.mint, unit=leg.unit, amount=leg.recipient_amount,
                keyset=leg.input_keyset, counterparty=destination, memo=row['nonce'], _sweep=leg,
                _checkpoint=checkpoint)
            token = exported['token']
        row = journal._advance(row, 'exported', token=token)
    return await _deliver(wallet, journal, row)


async def _wrap(wallet, row):
    from acorn.acorn import ECASH_TRANSFER_KIND, CLEAR_TRANSFER_KIND, ECASH_TRANSFER_GIFT_WRAP_KIND

    intent = row['intent']
    leg = funding.read_leg(intent)
    token = decode_cashu_token(row['token'])
    if (list(token.get_mints()) != [leg.mint] or token.unit != leg.unit
            or token.get_amount() != leg.token_amount
            or set(token.get_keysets()) != {leg.output_keyset}
            or sorted(p.amount for p in token.get_proofs()) != leg.fee_quote()['denominations']):
        raise ValueError("Export differs from approved sweep. Review required.")
    cash = leg.unit == 'sat'
    kind = ECASH_TRANSFER_KIND if cash else CLEAR_TRANSFER_KIND
    protocol = 'acorn-ecash-transfer' if cash else 'clear-token-transfer'
    payload = dict(version=1, token=row['token'], mint=leg.mint, unit=leg.unit,
                   amount=leg.token_amount, nonce=row['nonce'], comment='Wallet funding' if intent.get('funding') else 'Wallet sweep')
    if cash:
        payload.update(type='cashu-token', payment_mode='confirmed', settlement='mint-confirmed',
                       fee_payer='sender', recipient_amount=leg.recipient_amount,
                       receiver_fee=leg.receiver_fee)
    else:
        payload.update(type='clear-token', keyset_ids=[leg.output_keyset])
    recipient = intent['recipient']
    inner = Event(kind=kind, content=json.dumps(payload), pub_key=wallet.pubkey_hex,
                  tags=[['p', recipient], ['protocol', protocol], ['v', '1']])
    wrapper = KindOtherGiftWrap(BasicKeySigner(wallet.k), kind_gift_wrap=ECASH_TRANSFER_GIFT_WRAP_KIND,
                                preserve_rumour_kind=True)
    event, _ = await wrapper.wrap(inner, to_pub_k=recipient)
    return event


async def _deliver(wallet, journal, row):
    if row['state'] == 'exported':
        event = await _wrap(wallet, row)
        row = journal._advance(row, 'prepared', event=event.data(), event_id=event.id)
    if row['state'] == 'prepared':
        event = Event.load(row['event'], validate=True)
        if (event is None or event.id != row['event_id']
                or event.tags.get_tag_value_pos('p') != row['intent']['recipient']):
            raise ValueError("Invalid prepared transfer event")
        async with wallet._client_pool([row['intent']['relay']]) as client:
            client.publish(event)
        row = journal._advance(row, 'submitted')
    return _result(row)


async def resume(wallet, journal, operation_id):
    """Recover only the original outputs. Never submit a replacement swap."""
    row = journal._get(_reference(wallet, operation_id))
    if row['state'] == 'swapping':
        row = await sweep_restore.restore(wallet, journal, row)
    return await _deliver(wallet, journal, row)


async def reconcile(wallet, journal, operation_id, receiver):
    """Check independent receipt evidence without touching either balance."""
    row = journal._get(_reference(wallet, operation_id))
    intent = row['intent']
    if receiver.pubkey_hex != intent['recipient']:
        raise ValueError("Wrong receiving wallet")
    if row['state'] not in ('prepared', 'submitted'):
        return _result(row)
    leg = funding.read_leg(intent)
    cash = leg.unit == 'sat'
    receipts = await (receiver.get_continuity_receipts() if cash else receiver.get_clear_receipts())
    found = [r for r in receipts if r.get('event_id') == row['event_id']]
    if not found:
        return _result(row)
    expected = dict(mint=leg.mint, unit=leg.unit, amount=leg.token_amount,
                    sender_pubkey=wallet.pubkey_hex, nonce=row['nonce'])
    if cash:
        expected.update(recipient_amount=leg.recipient_amount, receiver_fee=leg.receiver_fee)
    else:
        expected.update(keyset_ids=[leg.output_keyset])
    if len(found) != 1 or any(found[0].get(k) != v for k, v in expected.items()):
        raise ValueError("Conflicting transfer evidence. Review required.")
    receipt = found[0]
    if receipt.get('status') == ('provisional' if cash else 'pending'):
        return _result(row)
    if cash:
        valid = (receipt.get('status') == 'mint-confirmed'
                 and receipt.get('confirmed_amount') == leg.recipient_amount)
    else:
        valid = (receipt.get('status') == 'accepted' and receipt.get('proof_event_ids')
                 and receipt.get('history_event_id'))
    if not valid:
        raise ValueError("Unverified transfer outcome. Review required.")
    return _result(journal._advance(row, 'confirmed'))
