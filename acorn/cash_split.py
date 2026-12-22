"""Opt-in incoming Cashu sat payments with payer-funded mint fees and change."""

import time
from dataclasses import dataclass, field

import httpx

from acorn import clear_split as split
from acorn import incoming, sweep
from acorn.clear_split import SplitPendingError
from acorn.func_utils import batch_proofs_by_size, normalize_mint_url
from acorn.models import NIP60Proofs, Proof, TxHistory

__all__ = ["CashSplitJournal", "CashSplitResult", "SplitPendingError", "accept"]


class CashSplitJournal(split._SplitJournal):
    """A separate, encrypted single-host journal for incoming sat splits."""

    _seal = b"acorn-cash-split-v1"


@dataclass(frozen=True)
class CashSplitResult:
    mint: str
    unit: str
    keyset: str
    received: int
    charged: int
    fee: int
    change: int
    proof_event_ids: tuple[str, ...]
    history_event_id: str
    change_token: str = field(repr=False)


def _check_mint(wallet, intent):
    known = wallet.known_mints.get(intent["keyset"])
    if known and normalize_mint_url(known) != intent["mint"]:
        raise ValueError("Keyset belongs to another mint")


async def _prepare(wallet, intent, ys):
    _check_mint(wallet, intent)
    amounts = intent["input_amounts"]
    if any(amount & (amount - 1) for amount in amounts):
        raise ValueError("Invalid sat denomination")
    # Check both cached and persisted proofs under the wallet lease.
    for reload in (False, True):
        if reload:
            await wallet._load_proofs()
            _check_mint(wallet, intent)
        if set(ys).intersection(wallet._canonical_proof_y(p) for p in wallet.proofs):
            raise ValueError("Cannot split the receiver's existing proofs")
    rows = await sweep.keysets(intent["mint"])
    active = [r for r in rows if r.get("unit") == "sat" and r.get("active") is True]
    if (
        len(active) != 1
        or active[0]["id"] != intent["keyset"]
        or "input_fee_ppk" not in active[0]
    ):
        raise ValueError("Require one active sat keyset with an explicit input fee")
    # NUT-02 rounds once across all inputs. The receiver keeps the full price.
    rate = sweep._fee(active[0])
    fee = (rate * len(ys) + 999) // 1000
    if fee > intent["max_fee"]:
        raise ValueError("Mint fee exceeds the approved cap")
    if intent["received"] <= intent["charged"] + fee:
        raise ValueError("Payment must leave positive change after mint fees")
    swap = await split._prepare_swap(wallet, intent, ys, fee=fee, input_amounts=amounts)
    # Fail before submission if even one generated proof cannot fit a relay event.
    sample = Proof(
        id=intent["keyset"],
        amount=max(o["amount"] for o in swap["outputs"][: swap["payment_count"]]),
        secret="0" * 64,
        C="02" + "0" * 64,
    )
    batch_proofs_by_size(
        NIP60Proofs(mint=intent["mint"], proofs=[sample]), wallet.max_proof_event_size
    )
    return dict(swap, fee=fee, input_fee_ppk=rate)


def _publication(wallet, row, proofs):
    intent = row["intent"]
    fee = row["swap"]["fee"]
    earned, token = split._partition(wallet, row, proofs, fee)
    _check_mint(wallet, intent)
    wallet.known_mints[intent["keyset"]] = intent["mint"]
    batches = batch_proofs_by_size(
        NIP60Proofs(mint=intent["mint"], proofs=earned), wallet.max_proof_event_size
    )
    events = [incoming.proofs_event(wallet, batch.proofs) for batch in batches]
    incoming.validate_proofs(wallet, events, earned)
    history = incoming.history_event(
        wallet,
        TxHistory(
            create_time=int(time.time()),
            tx_type="C",
            amount=intent["charged"],
            comment="Cashu payment with change",
            tendered_amount=intent["received"],
            tendered_currency="SAT",
            fees=fee,
        ),
    )
    return {
        "ref": row["ref"],
        "intent": intent,
        "state": "publishing",
        "fee": fee,
        "change_token": token,
        "events": events,
        "history": history,
        "batch_ys": [
            [wallet._canonical_proof_y(p) for p in batch.proofs] for batch in batches
        ],
        "confirmed": 0,
    }


async def _deliver(wallet, journal, row, resumed):
    # Never rewrite the wallet inventory. Checkpoint each verified append so a
    # history retry cannot reintroduce a payment already spent by the receiver.
    for index in range(row["confirmed"], len(row["events"])):
        if resumed:
            # A process may have died after a relay accepted this event but
            # before confirmation was durable. Never re-add spent proofs.
            async with httpx.AsyncClient(timeout=15) as client:
                await split._require_unspent(
                    client, row["intent"]["mint"], row["batch_ys"][index]
                )
        await split._publish(wallet, row["events"][index])
        row = journal._save(dict(row, confirmed=index + 1), row)
    await split._publish(wallet, row["history"])
    await wallet._load_proofs()
    await wallet._publish_balance_snapshot_best_effort()
    return journal._save(
        {
            "ref": row["ref"],
            "intent": row["intent"],
            "state": "complete",
            "fee": row["fee"],
            "change_token": row["change_token"],
            "history_event_id": row["history"]["id"],
            "proof_event_ids": [e["id"] for e in row["events"]],
        },
        row,
    )


def _result(row):
    i = row["intent"]
    return CashSplitResult(
        mint=i["mint"],
        unit="sat",
        keyset=i["keyset"],
        received=i["received"],
        charged=i["charged"],
        fee=row["fee"],
        change=i["received"] - i["charged"] - row["fee"],
        proof_event_ids=tuple(row["proof_event_ids"]),
        history_event_id=row["history_event_id"],
        change_token=row["change_token"],
    )


async def accept(
    wallet,
    journal,
    operation_id,
    token,
    *,
    mint,
    keyset,
    price,
    max_tender,
    max_fee,
    request_digest,
):
    if not isinstance(journal, CashSplitJournal):
        raise TypeError("Require a Cash split journal")
    if type(max_fee) is not int or not 0 <= max_fee <= 2**53 - 1:
        raise ValueError("Require a nonnegative sat fee cap")
    return await split._execute(
        wallet,
        journal,
        operation_id,
        token,
        mint=mint,
        unit="sat",
        keyset=keyset,
        price=price,
        max_tender=max_tender,
        request_digest=request_digest,
        max_fee=max_fee,
        prepare=_prepare,
        publication=_publication,
        deliver=_deliver,
        result=_result,
    )
