"""Explicit one-credit Clear recovery exercise. Never uses existing wallet configs."""
import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import re
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
import httpx

from acorn.acorn import Acorn, AmbiguousSwapError
from acorn.outbox import TransferJournal
from acorn.mint_checks import checkstate

OP = "clear-recovery-1"


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def wallet(config, name):
    relay = config["relay"]
    w = Acorn(nsec=config[name]["nsec"], home_relay=relay, relays=[relay],
              public_relays=[relay], mints=[config["mint"]], logging_level=60)
    w.known_mints = {}
    return w


def private_write(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


async def prepare(args):
    for value, scheme in ((args.mint, "https"), (args.relay, "wss")):
        url = urlsplit(value)
        require(url.scheme == scheme and url.hostname and url.username is None
                and not url.query and not url.fragment, "Use trusted HTTPS and WSS endpoints")
    require(re.fullmatch(r"cmu-[0-9a-f]+", args.unit), "Use the exact Clear unit")
    async with httpx.AsyncClient(timeout=15) as client:
        info = await client.get(args.mint + "/v1/info")
        info.raise_for_status()
        require(all(info.json()["nuts"][n]["supported"] is True for n in ("7", "9")),
                "Mint must support checkstate and restore")
        resp = await client.get(args.mint + "/v1/keysets")
        resp.raise_for_status()
        keys = [k for k in resp.json()["keysets"] if k["unit"] == args.unit
                and k["active"] is True and k.get("input_fee_ppk") == 0]
        require(len(keys) == 1, "Expected one active zero-fee keyset")
    config = dict(mint=args.mint, unit=args.unit, keyset=keys[0]["id"], relay=args.relay,
                  sender=Acorn.generate_recovery_material(), receiver=Acorn.generate_recovery_material())
    args.state.mkdir(mode=0o700)
    key = Fernet.generate_key()
    private_write(args.key, key)
    private_write(args.state / "pair.enc", Fernet(key).encrypt(json.dumps(config).encode()))
    TransferJournal(args.state / "transfers.db", key, create=True)
    print("One-credit funding address:", config["sender"]["npub"])
    print("Funding relay:", args.relay)


def reopen(args):
    key = args.key.read_bytes()
    config = json.loads(Fernet(key).decrypt((args.state / "pair.enc").read_bytes()))
    return config, TransferJournal(args.state / "transfers.db", key)


async def balance(w, config):
    rows = await w.get_clear_balances()
    require(all(row["mint"] == config["mint"] and row["unit"] == config["unit"]
                for row in rows), "Unexpected assets in test wallet")
    return sum(row["amount"] for row in rows)


async def verify_unspent(w, config):
    proofs = await w.get_clear_proofs(config["mint"], config["unit"])
    require(len(proofs) == 1 and proofs[0].amount == 1 and proofs[0].id == config["keyset"],
            "Expected a single one-credit proof")
    y = w._canonical_proof_y(proofs[0])
    async with httpx.AsyncClient(timeout=15) as client:
        result = await checkstate(client, url=config["mint"] + "/v1/checkstate",
                                  json={"Ys": [y]}, headers={"Content-Type": "application/json"})
    states = result.json()["states"]
    require(len(states) == 1 and states[0]["Y"] == y and states[0]["state"] == "UNSPENT",
            "Mint did not confirm the credit is unspent")


async def receive(w, config, event_id):
    require(re.fullmatch("[0-9a-f]{64}", event_id), "Expected an exact funding event ID")
    await w.sweep_clear_transfers(event_id=event_id, since=0, advance_cursor=False,
                                  relays=[config["relay"]])
    rows = [r for r in await w.get_clear_receipts() if r["event_id"] == event_id]
    require(len(rows) == 1, "Receipt not visible. Check relay and event ID.")
    receipt = rows[0]
    require(receipt["mint"] == config["mint"] and receipt["unit"] == config["unit"]
            and receipt["amount"] == 1 and receipt["keyset_ids"] == [config["keyset"]],
            "Receipt does not match the approved test credit")
    if receipt["status"] == "pending":
        require(await balance(w, config) == 0, "Destination already funded. Inspect before continuing.")
        await w.accept_pending_clear_receipt(event_id)
    else:
        require(receipt["status"] == "accepted", "Receipt needs review")


async def interrupt(sender, receiver, config, journal):
    require(await balance(sender, config) == 1 and await balance(receiver, config) == 0,
            "Expected one test credit and an empty destination")
    legs = await sender.quote_clear_sweep(config["mint"], config["unit"])
    require(len(legs) == 1 and legs[0].input_keyset == config["keyset"]
            and legs[0].recipient_amount == 1 and not legs[0].blocked_reason,
            "Expected one exact zero-fee sweep")
    await verify_unspent(sender, config)
    original = httpx.AsyncClient.post
    dropped = False

    async def lose_reply(client, url, *args, **kwargs):
        nonlocal dropped
        target = str(url) == config["mint"] + "/v1/swap"
        if target:
            require(not dropped and journal.status(sender, OP)["state"] == "swapping",
                    "Refusing swap without a durable checkpoint")
        response = await original(client, url, *args, **kwargs)
        if target and response.status_code == 200:
            dropped = True
            raise httpx.ReadTimeout("Deliberate loss of the committed swap response")
        return response

    with patch.object(httpx.AsyncClient, "post", lose_reply):
        try:
            await sender.send_recoverable_sweep(
                journal, OP, legs[0], recipient=receiver.pubkey_hex, relay=config["relay"])
        except AmbiguousSwapError:
            require(dropped, "Unexpected ambiguous result. Inspect journal.")
    require(dropped and journal.status(sender, OP)["state"] == "swapping",
            "Unexpected submission result. Inspect journal.")
    print("Dropped one successful swap response. Run resume in a fresh process.")


async def run(args):
    if args.action == "prepare":
        return await prepare(args)
    config, journal = reopen(args)
    sender, receiver = (wallet(config, name) for name in ("sender", "receiver"))
    try:
        progress = journal.status(sender, OP)
    except KeyError:
        progress = None
    if args.action == "status":
        print("Transfer:", progress["state"] if progress else "not started")
        if progress and progress["state"] != "confirmed":
            print("Unresolved. Relay balances may be stale. Keep the original journal.")
        else:
            print("Recorded sender:", await balance(sender, config),
                  "Recorded receiver:", await balance(receiver, config))
        return
    if args.action == "interrupt":
        require(progress is None, "Operation already recorded. Use resume or status.")
        await receive(sender, config, args.event)
        await interrupt(sender, receiver, config, journal)
        return
    require(progress is not None, "Missing operation. Do not create a replacement.")
    if progress["state"] == "prepared":
        progress = await sender.reconcile_sweep(journal, OP, receiver)
    if progress["state"] in ("swapping", "exported", "prepared"):
        progress = await sender.resume_sweep(journal, OP)
    if progress["state"] == "submitted":
        await receive(receiver, config, progress["event_id"])
        progress = await sender.reconcile_sweep(journal, OP, receiver)
    require(progress["state"] == "confirmed", "Unresolved transfer. Keep the journal.")
    require(await balance(wallet(config, "sender"), config) == 0
            and await balance(wallet(config, "receiver"), config) == 1,
            "Unexpected reloaded balances")
    await verify_unspent(wallet(config, "receiver"), config)
    print("Confirmed. Sender 0, receiver 1 (unspent). Keep the state directory and key.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--key", type=Path, required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("prepare")
    for name in ("mint", "unit", "relay"):
        setup.add_argument("--" + name, required=True)
    actions.add_parser("status")
    for name in ("interrupt", "resume"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--allow-one-credit", required=True, action="store_true")
        if name == "interrupt":
            cmd.add_argument("--event", required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    if any(path.resolve().is_relative_to(repo) for path in (args.key, args.state)):
        parser.error("Choose a private directory and separate key outside the repository")
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(args))
    except Exception as exc:
        # Never render server responses, wallet material or bearer tokens.
        print("Stopped:", type(exc).__name__, "Keep the state and key. Check status before continuing.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
