"""Recover payments and change without authorizing a second mint swap."""
import httpx

from acorn.func_utils import normalize_mint_url
from acorn.models import TokenV3, TokenV3Token
from acorn.token_codec import encode_cashu_token
from acorn.funding import FundingQuote, read_leg


async def require_restore(wallet, leg):
    mint = leg.mint
    if leg.unit == "sat":
        known = wallet.known_mints.get(leg.input_keyset)
        if not known or normalize_mint_url(known) != mint:
            raise ValueError("Unrecognized Cash sweep mint")
    elif not any(p.id == leg.input_keyset for p in await wallet.get_clear_proofs(mint, leg.unit)):
        raise ValueError("Unrecognized Clear sweep asset")
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(f"{mint}/v1/info")
        response.raise_for_status()
        if response.json().get("nuts", {}).get("9", {}).get("supported") is not True:
            raise ValueError("Recoverable sweep requires mint support for NUT-09")


def checkpoint(wallet, journal, row, inputs, messages, blinded, *, retained=None):
    """Called synchronously at the last boundary before mint submission."""
    leg = read_leg(row["intent"])
    outputs = [{k: m[k] for k in ("amount", "id", "B_")} for m in messages]
    payment = leg.fee_quote()["denominations"]
    expected = payment
    if isinstance(leg, FundingQuote):
        if len(inputs) != leg.input_count or sum(p.amount for p in inputs) != leg.selected_amount:
            raise ValueError("Unexpected funding inputs")
        expected = payment + wallet.powers_of_2_sum(leg.change)
    amounts = [m["amount"] for m in outputs]
    if not isinstance(leg, FundingQuote):
        amounts.sort()
    if (amounts != expected
            or any(m["id"] != leg.output_keyset for m in outputs)
            or len({m["B_"] for m in outputs}) != len(outputs)):
        raise ValueError("Unexpected sweep outputs")
    recovery = [
        dict(output, secret=secret, r=r.private_key.hex(), Y=message["Y"])
        for output, message, (_, r, secret) in zip(outputs, messages, blinded, strict=True)
    ]
    swap = dict(mint=leg.mint, outputs=outputs, recovery=recovery,
                inputs=[wallet._canonical_proof_y(p) for p in inputs])
    if isinstance(leg, FundingQuote):
        swap["payment_count"] = len(payment)
        swap["retained"] = retained
    return journal._advance(row, "swapping", swap=swap)


async def _restored(wallet, swap):
    """Only the mint's original signatures can complete this operation."""
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(swap["mint"] + "/v1/restore", json={"outputs": swap["outputs"]})
        response.raise_for_status()
        result = response.json()
        returned = result["outputs"]
        signatures = result["signatures"]
        expected = {m["B_"]: m for m in swap["outputs"]}
        if (len(returned) != len(expected) or len(signatures) != len(expected)
                or {m["B_"] for m in returned} != set(expected)):
            raise RuntimeError("Missing or duplicate restored outputs. Keep the sweep frozen.")
        for output, signature in zip(returned, signatures, strict=True):
            original = expected[output["B_"]]
            if any(output[k] != original[k] or signature[k] != original[k] for k in ("amount", "id")):
                raise RuntimeError("Restored outputs differ from the original plan")
        proofs = await wallet._unblind_swap_recovery(
            intent=swap, returned_outputs=returned, signatures=signatures, timeout=httpx.Timeout(30))
        # Keep input and replacement identifiers out of the same request.
        ys = [wallet._canonical_proof_y(p) for p in proofs]
        if set(ys).intersection(swap["inputs"]):
            raise RuntimeError("Recovered outputs overlap the inputs")
        for points, state in ((swap["inputs"], "SPENT"), (ys, "UNSPENT")):
            response = await client.post(swap["mint"] + "/v1/checkstate", json={"Ys": points})
            response.raise_for_status()
            rows = response.json()["states"]
            expected_states = dict.fromkeys(points, state)
            if (len(expected_states) != len(points) or len(rows) != len(points)
                    or {r["Y"]: r["state"] for r in rows} != expected_states):
                raise RuntimeError("Mint proof states do not establish a completed sweep swap")
        return proofs


def _check_inventory(wallet, proofs, expected):
    if expected:
        present = {(p.id, wallet._canonical_proof_y(p)) for p in proofs}
        if not all(tuple(pair) in present for pair in expected):
            raise RuntimeError("Incomplete source inventory. Keep funding frozen.")


async def _clear_source(wallet, leg, spent, memo, recipient, change, expected):
    records = [r for r in await wallet._load_clear_proof_state()
               if (r["state"].mint, r["state"].unit) == (leg.mint, leg.unit)]
    retained = {}
    receipts = set()
    removed = False
    for record in records:
        receipts.update(record["state"].source_receipts)
        for p in record["state"].proofs:
            if p.id == leg.input_keyset and wallet._canonical_proof_y(p) in spent:
                removed = True
            else:
                retained[(p.id, p.secret)] = p
    _check_inventory(wallet, retained.values(), expected)
    destroyed, created = [], []
    if _merge_change(retained, change) or removed:
        destroyed = sorted(r["event_id"] for r in records)
        if retained:
            result = await wallet.add_clear_proof_event(
                mint=leg.mint, unit=leg.unit, proofs=list(retained.values()),
                deleted_event_ids=destroyed, source_receipts=sorted(receipts), verify=True)
            created.append(result["event_id"])
        else:
            await wallet.delete_clear_proof_events(destroyed, verify=True)
    entries = await wallet.get_clear_transaction_history(mint=leg.mint, unit=leg.unit, direction="out")
    if not any(e.get("memo") == memo for e in entries):
        await wallet.add_clear_transaction_history(
            direction="out", operation="send", mint=leg.mint, unit=leg.unit,
            amount=leg.token_amount, memo=memo, counterparty=recipient,
            created=created, destroyed=destroyed, verify=True)


async def finish(wallet, journal, row, proofs):
    """Commit source state under the caller's lock before exposing the payment."""
    leg = read_leg(row["intent"])
    spent = set(row["swap"]["inputs"])
    expected = row["swap"].get("retained")
    change = []
    if isinstance(leg, FundingQuote):
        # Restore may return signatures in any order. The original blinded
        # messages, not amounts, distinguish payment from equal-valued change.
        materials = row["swap"]["recovery"]
        by_secret = {p.secret: p for p in proofs}
        if len(proofs) != len(materials) or len(by_secret) != len(materials):
            raise RuntimeError("Incomplete funding outputs")
        ordered = []
        for m in materials:
            p = by_secret.get(m["secret"])
            if p is None or p.id != m["id"] or p.amount != m["amount"]:
                raise RuntimeError("Funding output does not match checkpoint")
            ordered.append(p)
        count = row["swap"]["payment_count"]
        proofs, change = ordered[:count], ordered[count:]
        if sum(p.amount for p in proofs) != leg.token_amount or sum(p.amount for p in change) != leg.change:
            raise RuntimeError("Invalid funding split")
    token = encode_cashu_token(TokenV3(
        token=[TokenV3Token(mint=leg.mint, proofs=proofs)], unit=leg.unit, memo=row["nonce"]))
    if leg.unit == "sat":
        await wallet._require_resolved_pending_melts()
        await wallet._load_proofs()
        keep = [p for p in wallet.proofs if p.id != leg.input_keyset
                or wallet._canonical_proof_y(p) not in spent]
        _check_inventory(wallet, keep, expected)
        removed = len(keep) != len(wallet.proofs)
        retained = {(p.id, p.secret): p for p in keep}
        added = _merge_change(retained, change)
        if removed or added:
            wallet.proofs = list(retained.values())
            await wallet.write_proofs()
        wallet.balance = sum(p.amount for p in retained.values())
        if not any(e.get("comment") == row["nonce"] for e in await wallet.get_tx_history()):
            await wallet.add_tx_history(tx_type="D", amount=leg.recipient_amount,
                                        tendered_amount=leg.recipient_amount, comment=row["nonce"],
                                        fees=leg.sender_fee + leg.receiver_fee)
    else:
        await _clear_source(wallet, leg, spent, row["nonce"], row["intent"]["recipient"], change, expected)
    return journal._advance(row, "exported", token=token)


def _merge_change(retained, change):
    """Replaying after a verified wallet write must not credit change twice."""
    added = False
    for proof in change:
        key = (proof.id, proof.secret)
        existing = retained.get(key)
        if existing is None:
            retained[key] = proof
            added = True
        elif existing.amount != proof.amount or existing.C != proof.C:
            raise RuntimeError("Conflicting retained change")
    return added


async def restore(wallet, journal, row):
    await wallet.acquire_lock()
    try:
        row = journal._get(row["reference"])
        if row["state"] != "swapping":
            return row
        proofs = await _restored(wallet, row["swap"])
        return await finish(wallet, journal, row, proofs)
    finally:
        await wallet.release_lock()
