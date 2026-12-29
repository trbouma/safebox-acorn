"""Post-acceptance maintenance for zero-fee Clear balances."""

import asyncio
import contextvars
import json
import logging
from collections import Counter

import httpx
from stroma import NIP44Encrypt

from . import clear_split, sweep, sweep_restore
from .func_utils import normalize_mint_url
from .models import Proof

LABEL = "clear_consolidation_v1"
MAX_INPUTS = 128
_tasks = {}
log = logging.getLogger(__name__)


def after_receipt(wallet, mint, unit, proofs, records):
    try:
        counts = Counter(
            p.id
            for r in records or []
            if (r["state"].mint, r["state"].unit) == (mint, unit)
            for p in r["state"].proofs
        )
        for keyset in {p.id for p in proofs}:
            schedule(
                wallet,
                mint,
                unit,
                keyset,
                counts[keyset] if records is not None else None,
            )
    except Exception as exc:  # noqa: BLE001 - maintenance cannot fail a committed payment
        log.warning("Clear consolidation deferred (%s)", type(exc).__name__)


def schedule(wallet, mint, unit, keyset, count=None):
    """Coalesce work without inheriting the payment's lease or relay connection."""
    try:
        threshold = wallet.clear_consolidation_threshold
        if threshold is None or (count is not None and count < threshold):
            return
        loop = asyncio.get_running_loop()
        key = (loop, wallet.home_relay, wallet.pubkey_hex, mint, unit, keyset)
        if key in _tasks:
            return

        async def work():
            try:
                if count is None:
                    proofs = await wallet.get_clear_proofs(mint, unit)
                    if sum(p.id == keyset for p in proofs) < threshold:
                        return
                await wallet.consolidate_clear_proofs(mint, unit, keyset)
            except Exception as exc:  # noqa: BLE001 - maintenance cannot fail a committed payment
                log.warning("Clear consolidation deferred (%s)", type(exc).__name__)

        task = loop.create_task(work(), context=contextvars.Context())
        _tasks[key] = task
        task.add_done_callback(lambda _: _tasks.pop(key, None))
    except Exception as exc:  # noqa: BLE001 - maintenance cannot fail a committed payment
        log.warning("Clear consolidation scheduling skipped (%s)", type(exc).__name__)


async def wait(wallet):
    tasks = [
        task
        for key, task in _tasks.items()
        if key[:3] == (asyncio.get_running_loop(), wallet.home_relay, wallet.pubkey_hex)
    ]
    if tasks:
        await asyncio.gather(*(asyncio.shield(task) for task in tasks))


async def save(wallet, entry):
    raw = json.dumps(entry, separators=(",", ":"), sort_keys=True)
    await wallet.set_wallet_info(LABEL, raw, verify=True)
    if await wallet.get_wallet_info(LABEL) != raw:
        raise RuntimeError("Consolidation checkpoint not confirmed")


def select(records, mint, unit, keyset, threshold, pending):
    """Only supersede complete records. Keep unrelated and unsettled records intact."""
    group = [r for r in records if (r["state"].mint, r["state"].unit) == (mint, unit)]
    counts = Counter((p.id, p.secret) for r in group for p in r["state"].proofs)
    candidates = []
    for rec in group:
        state = rec["state"]
        if pending.intersection(state.source_receipts):
            continue
        if all(
            p.id == keyset
            and not p.reserved
            and not p.witness
            and not p.secret.lstrip().startswith("[")
            and counts[p.id, p.secret] == 1
            for p in state.proofs
        ):
            candidates.append(rec)
    # Drain oversized legacy records first. A compact record must not
    # prevent a later large one from reaching the mint.
    candidates.sort(key=lambda r: (-len(r["state"].proofs), r["event_id"]))
    if sum(len(r["state"].proofs) for r in candidates) < threshold:
        return None
    sources, receipts, inputs = [], set(), []
    for rec in candidates:
        state = rec["state"]
        if inputs and len(inputs) + len(state.proofs) > MAX_INPUTS:
            continue
        sources.append(rec["event_id"])
        receipts.update(state.source_receipts)
        inputs.extend(state.proofs)
        if len(inputs) >= MAX_INPUTS:
            break
    inputs = inputs[:MAX_INPUTS]
    total = sum(p.amount for p in inputs)
    if total.bit_count() >= len(inputs):
        return None
    return sources, sorted(receipts), inputs, total


def replacement(wallet, job, records, proofs):
    original = [r for r in records if r["event_id"] in job["sources"]]
    if len(original) != len(job["sources"]):
        raise RuntimeError("Consolidation source unavailable")
    spent = set(job["swap"]["inputs"])
    retained = [
        p
        for r in original
        for p in r["state"].proofs
        if wallet._canonical_proof_y(p) not in spent
    ]
    if sum(p.amount for p in retained + proofs) != sum(
        p.amount for r in original for p in r["state"].proofs
    ):
        raise RuntimeError("Consolidation would change balance")
    state = wallet._validate_clear_proof_state(
        {
            "mint": job["mint"],
            "unit": job["unit"],
            "proofs": retained + proofs,
            "source_receipts": job["receipts"],
            "deleted_event_ids": job["sources"],
        }
    )
    return state


def preflight_size(wallet, job, records):
    """Ensure the replacement and its encrypted checkpoint fit before spending."""
    from .acorn import CLEAR_PROOF_KIND

    # Compressed signatures have the same encoded length as blinded points.
    placeholders = [
        Proof(id=o["id"], amount=o["amount"], secret=o["secret"], C=o["B_"], Y=o["Y"])
        for o in job["swap"]["recovery"]
    ]
    state = replacement(wallet, job, records, placeholders)
    event = clear_split._signed(wallet, CLEAR_PROOF_KIND, state).data()
    raw = json.dumps({**job, "event": event}, separators=(",", ":"))
    NIP44Encrypt(wallet.k).encrypt(raw, to_pub_k=wallet.pubkey_hex)


async def finish(wallet, job):
    """Restore only the saved outputs. Never issue a second swap on recovery."""
    from .acorn import CLEAR_PROOF_KIND

    publish = True
    if "event" in job:
        active = {r["event_id"] for r in await wallet._load_clear_proof_state()}
        publish = job["event"]["id"] not in active
        if publish:
            if not active.issuperset(job["sources"]):
                raise RuntimeError("Consolidation source unavailable")
            # A previously published event might since have been spent.
            await sweep_restore._restored(wallet, job["swap"])
    else:
        proofs = await sweep_restore._restored(wallet, job["swap"])
        if (
            sum(p.amount for p in proofs) != job["amount"]
            or len(proofs) >= len(job["swap"]["inputs"])
            or any(p.id != job["keyset"] for p in proofs)
        ):
            raise RuntimeError("Consolidation output mismatch")
        records = await wallet._load_clear_proof_state()
        state = replacement(wallet, job, records, proofs)
        job["event"] = clear_split._signed(wallet, CLEAR_PROOF_KIND, state).data()
        await save(wallet, job)
    if publish:
        await clear_split._publish(wallet, job["event"])
        active = {r["event_id"] for r in await wallet._load_clear_proof_state()}
        if job["event"]["id"] not in active or active.intersection(job["sources"]):
            raise RuntimeError("Replacement balance not confirmed")
    # Suppression by the replacement alone ends if a relay removes that event.
    await wallet.delete_clear_proof_events(job["sources"], verify=True)
    await save(wallet, {})
    await wallet._publish_balance_snapshot_best_effort(refresh_clear=True)


async def run(wallet, mint, unit, keyset):
    mint = normalize_mint_url(mint)
    unit = wallet._normalize_clear_unit(unit)
    known = wallet.known_mints.get(keyset)
    if known and normalize_mint_url(known) != mint:
        raise ValueError("Keyset belongs to another mint")
    threshold = wallet.clear_consolidation_threshold
    batches = 0
    while True:
        await wallet.acquire_lock()
        try:
            raw = await wallet.get_wallet_info(LABEL)
            job = json.loads(raw) if raw is not None else {}
            if not isinstance(job, dict):
                raise TypeError("Unreadable consolidation checkpoint")
            if job:
                if (job["mint"], job["unit"], job["keyset"]) != (mint, unit, keyset):
                    raise RuntimeError(
                        "Another Clear balance needs consolidation recovery"
                    )
                await finish(wallet, job)
                batches += 1
                continue
            if threshold is None or await wallet._load_pending_swaps():
                return batches
            records = await wallet._load_clear_proof_state()
            pending = {
                r["event_id"] for r in await wallet.get_clear_receipts(status="pending")
            }
            plan = select(records, mint, unit, keyset, threshold, pending)
            if not plan:
                return batches
            sources, receipts, inputs, total = plan
            active = [
                r
                for r in await sweep.keysets(mint)
                if r.get("active") is True and r.get("unit") == unit
            ]
            if (
                len(active) != 1
                or active[0]["id"] != keyset
                or "input_fee_ppk" not in active[0]
                or sweep._fee(active[0]) != 0
            ):
                return batches
            ys = [wallet._canonical_proof_y(p) for p in inputs]
            if len(set(ys)) != len(inputs):
                raise ValueError("Duplicate consolidation inputs")
            intent = {
                "mint": mint,
                "unit": unit,
                "keyset": keyset,
                "received": total,
                "charged": total,
            }
            swap = await clear_split._prepare_swap(wallet, intent, ys, fee=0)
            await wallet._withdrawal_preflight()
            job = {
                "mint": mint,
                "unit": unit,
                "keyset": keyset,
                "amount": total,
                "sources": sources,
                "receipts": receipts,
                "swap": swap,
            }
            preflight_size(wallet, job, records)
            await save(wallet, job)
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    mint + "/v1/swap",
                    json={
                        "inputs": [p.to_dict() for p in inputs],
                        "outputs": swap["outputs"],
                    },
                )
                response.raise_for_status()
            await finish(wallet, job)
            batches += 1
        finally:
            await wallet.release_lock()
        # Give waiting payments priority between batches.
        await asyncio.sleep(0)
