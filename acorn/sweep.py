"""Opt-in, per-keyset outbound sweeps. No automatic sends or retries."""
from dataclasses import dataclass, field
import hashlib
import json

import httpx

from acorn.func_utils import normalize_mint_url


@dataclass(frozen=True)
class SweepLeg:
    """One full input keyset. A blocked leg leaves the entire balance in place."""

    mint: str
    unit: str
    input_keyset: str
    output_keyset: str
    input_count: int
    balance: int
    input_fee_ppk: int
    output_fee_ppk: int
    sender_fee: int
    receiver_fee: int
    recipient_amount: int
    blocked_reason: str | None
    _snapshot: str = field(repr=False)

    @property
    def residual(self):
        return self.balance if self.blocked_reason else 0

    @property
    def token_amount(self):
        return self.recipient_amount + self.receiver_fee

    def fee_quote(self):
        if self.blocked_reason:
            raise ValueError(self.blocked_reason)
        gross = self.token_amount
        return dict(version=1, mint=self.mint, input_keyset=self.input_keyset,
                    output_keyset=self.output_keyset, input_fee_ppk=self.input_fee_ppk,
                    output_fee_ppk=self.output_fee_ppk, sender_fee=self.sender_fee,
                    receiver_fee=self.receiver_fee, total_fee=self.sender_fee + self.receiver_fee,
                    recipient_amount=self.recipient_amount, token_amount=gross,
                    total_amount=self.balance,
                    denominations=[1 << i for i in range(gross.bit_length()) if gross & (1 << i)])


async def keysets(mint):
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
        response = await client.get(f"{mint}/v1/keysets")
        response.raise_for_status()
        rows = response.json()["keysets"]
    if not isinstance(rows, list) or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Invalid mint keysets")
    return rows


def _fee(row):
    rate = row.get("input_fee_ppk", 0)
    if type(rate) is not int or rate < 0:
        raise ValueError("Invalid mint fee")
    return rate


def _leg(mint, unit, key, proofs, rows):
    source = next((r for r in rows if r["id"] == key), None)
    output = next((r for r in rows if r.get("active") is True and r.get("unit") == unit), None)
    if not source or source.get("unit") != unit or not output or not output["id"]:
        raise ValueError("Missing or mismatched sweep keyset")
    if not proofs or len({p.secret for p in proofs}) != len(proofs):
        raise ValueError("Missing or duplicate sweep proofs")
    if any(p.id != key or type(p.amount) is not int or p.amount <= 0 for p in proofs):
        raise ValueError("Invalid sweep input")
    snapshot = hashlib.sha256(json.dumps(sorted(
        (p.secret, p.amount, p.C) for p in proofs
    )).encode()).hexdigest()
    balance = sum(p.amount for p in proofs)
    rate, out_rate = _fee(source), _fee(output)
    sender = (rate * len(proofs) + 999) // 1000
    gross = balance - sender
    # Use the smallest possible number of binary token proofs for this fixed gross.
    receiver = (out_rate * max(0, gross).bit_count() + 999) // 1000
    reason = None
    if unit != "sat" and out_rate:
        reason = "Clear acceptance requires a zero-fee output keyset"
    elif gross <= receiver:
        reason = "Fees consume the balance"
    return SweepLeg(mint, unit, key, output["id"], len(proofs), balance, rate, out_rate,
                    sender, receiver, max(0, gross - receiver) if not reason else 0,
                    reason, snapshot)


async def _groups(wallet, mint, unit):
    groups = {}
    if unit == "sat":
        by_keyset, _ = wallet._proofs_by_keyset()
        for key, proofs in by_keyset.items():
            if not wallet.known_mints.get(key):
                raise ValueError("Cash proof has no mint mapping")
            if normalize_mint_url(wallet.known_mints[key]) == mint:
                groups[key] = proofs
    else:
        unit = wallet._normalize_clear_unit(unit)
        for proof in await wallet.get_clear_proofs(mint, unit):
            groups.setdefault(proof.id, []).append(proof)
    return groups


async def plan(wallet, mint, unit):
    """Use only the chosen wallet inventory. Never contact an unrecognized mint."""
    mint = normalize_mint_url(mint)
    groups = await _groups(wallet, mint, unit)
    if not groups:
        return ()
    rows = await keysets(mint)
    return tuple(_leg(mint, unit, key, groups[key], rows) for key in sorted(groups))


async def verify(wallet, leg, mint, unit, key, proofs, amount):
    """Regenerate from locked inputs before allowing the existing swap path."""
    if leg.blocked_reason or amount != leg.recipient_amount or (
        normalize_mint_url(mint), unit, key
    ) != (leg.mint, leg.unit, leg.input_keyset):
        raise ValueError("Invalid sweep approval")
    fresh = _leg(leg.mint, unit, key, proofs, await keysets(leg.mint))
    if fresh != leg:
        raise ValueError("Sweep inputs or fees changed. Review a new plan.")
    for candidate in (fresh.input_keyset, fresh.output_keyset):
        existing = wallet.known_mints.get(candidate)
        if existing and normalize_mint_url(existing) != fresh.mint:
            raise ValueError("Sweep keyset already belongs to a different mint")
    return fresh.fee_quote()
