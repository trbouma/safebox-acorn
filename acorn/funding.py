"""Opt-in, exact-net funding from one keyset. Uses the existing encrypted outbox."""
from dataclasses import dataclass, field
from itertools import accumulate

from acorn import sweep
from acorn.func_utils import normalize_mint_url


@dataclass(frozen=True)
class FundingQuote:
    mint: str
    unit: str
    input_keyset: str
    output_keyset: str
    input_fee_ppk: int
    output_fee_ppk: int
    balance: int
    input_count: int
    selected_amount: int
    recipient_amount: int
    sender_fee: int
    receiver_fee: int
    max_fee: int
    _snapshot: str = field(repr=False)

    @property
    def token_amount(self):
        return self.recipient_amount + self.receiver_fee

    @property
    def total_fee(self):
        return self.sender_fee + self.receiver_fee

    @property
    def debit(self):
        return self.recipient_amount + self.total_fee

    @property
    def change(self):
        return self.selected_amount - self.debit

    @property
    def residual(self):
        return self.balance - self.debit

    def fee_quote(self):
        from acorn.acorn import Acorn
        parts, fee = Acorn._net_transfer_denominations(self.recipient_amount, self.output_fee_ppk)
        if fee != self.receiver_fee:
            raise ValueError("Funding fee mismatch")
        return dict(version=1, mint=self.mint, input_keyset=self.input_keyset,
                    output_keyset=self.output_keyset, input_fee_ppk=self.input_fee_ppk,
                    output_fee_ppk=self.output_fee_ppk, sender_fee=self.sender_fee,
                    receiver_fee=fee, total_fee=self.total_fee, recipient_amount=self.recipient_amount,
                    token_amount=self.token_amount, total_amount=self.debit, denominations=sorted(parts))


def read_leg(intent):
    return (FundingQuote if intent.get("funding") else sweep.SweepLeg)(**intent["leg"])


async def select(wallet, mint, unit, amount, max_fee, keyset=None):
    """Prefer lower fees, then less change. Never combine keysets."""
    if type(amount) is not int or amount <= 0 or type(max_fee) is not int or max_fee < 0:
        raise ValueError("Require positive integer amount and nonnegative integer fee limit")
    mint = normalize_mint_url(mint)
    if unit != "sat":
        unit = wallet._normalize_clear_unit(unit)
    groups = await sweep._groups(wallet, mint, unit)
    if not groups or (keyset is not None and keyset not in groups):
        raise ValueError("Missing funding inventory")
    rows = await sweep.keysets(mint)
    choices = []
    for key, proofs in groups.items():
        if keyset is not None and key != keyset:
            continue
        full = sweep._leg(mint, unit, key, proofs, rows)
        if unit != "sat" and full.output_fee_ppk:
            raise ValueError("Clear acceptance requires a zero-fee output keyset")
        _, receiver_fee = wallet._net_transfer_denominations(amount, full.output_fee_ppk)
        ordered = sorted(proofs, key=lambda p: (-p.amount, p.secret))
        for count, total in enumerate(accumulate(p.amount for p in ordered), 1):
            sender_fee = wallet._input_fee_sats(full.input_fee_ppk, count)
            if sender_fee + receiver_fee > max_fee:
                break
            debit = amount + sender_fee + receiver_fee
            if total < debit:
                continue
            # The largest prefix minimizes input count. Reduce the last input
            # when a smaller denomination covers the same debit.
            remaining = debit - (total - ordered[count - 1].amount)
            last = min((p for p in ordered[count-1:] if p.amount >= remaining),
                       key=lambda p: (p.amount, p.secret))
            selected = ordered[:count-1] + [last]
            quote = FundingQuote(mint, unit, key, full.output_keyset, full.input_fee_ppk,
                                 full.output_fee_ppk, full.balance, count, sum(p.amount for p in selected),
                                 amount, sender_fee, receiver_fee, max_fee, full._snapshot)
            choices.append((quote, selected))
            break
    if not choices:
        raise ValueError("No single funding keyset covers amount within fee limit")
    return min(choices, key=lambda pair: (pair[0].total_fee, pair[0].change, pair[0].input_keyset))


async def export(wallet, journal, ref, intent, quote, *, guard=None):
    """Recheck before reserving. An existing reservation never authorizes another swap."""
    from acorn import outbox, sweep_restore
    await wallet.acquire_lock()
    try:
        if quote.unit == "sat":
            await wallet._require_resolved_pending_melts()
            await wallet._load_proofs()
        fresh, inputs = await select(wallet, quote.mint, quote.unit, quote.recipient_amount,
                                     quote.max_fee, quote.input_keyset)
        if fresh != quote:
            raise ValueError("Funding inventory or fees changed. Review a new quote.")
        for key in (quote.input_keyset, quote.output_keyset):
            known = wallet.known_mints.get(key)
            if known and normalize_mint_url(known) != quote.mint:
                raise ValueError("Funding keyset belongs to another mint")
        wallet.known_mints[quote.input_keyset] = quote.mint
        inventory = (wallet.proofs if quote.unit == "sat"
                     else await wallet.get_clear_proofs(quote.mint, quote.unit))
        selected = {(p.id, p.secret) for p in inputs}
        if not selected.issubset({(p.id, p.secret) for p in inventory}):
            raise ValueError("Missing funding inputs")
        retained = [[p.id, wallet._canonical_proof_y(p)] for p in inventory
                    if (p.id, p.secret) not in selected]
        row, owner = outbox._reserve_transfer(journal, ref, intent, guard)
        if not owner:
            return row

        def checkpoint(proofs, messages, blinded):
            nonlocal row
            row = sweep_restore.checkpoint(wallet, journal, row, proofs, messages, blinded, retained=retained)
            return row["swap"]["outputs"]

        replacements = await wallet.swap_for_payment_multi(
            quote.input_keyset, inputs, quote.token_amount, unit=quote.unit,
            fee_quote=quote.fee_quote(), persist_cash=False, _checkpoint=checkpoint)
        return await sweep_restore.finish(wallet, journal, row, replacements)
    finally:
        await wallet.release_lock()
