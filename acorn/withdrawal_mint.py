"""Overlap public mint reads with a single Clear operation's relay work."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from time import monotonic

import httpx

from .func_utils import normalize_mint_url
from .issue_timing import measure

_pending = ContextVar("withdrawal_mint", default=None)
_HEADERS = {"Content-Type": "application/json"}


class _Lookup:
    def __init__(self, wallet, mint, unit, client):
        self.wallet = wallet
        self.mint = mint
        self.unit = unit
        self.client = client
        self.started = monotonic()
        self.keys = None
        self.response = None
        self.used = False
        self.fresh_swap = False
        self.task = asyncio.create_task(self.fetch())

    async def fetch(self):
        response = await measure("mint_keysets", self.client.get(
            f"{self.mint}/v1/keysets", headers=_HEADERS,
        ))
        response.raise_for_status()
        rows = response.json()["keysets"]
        # Only fetch a keyset ID for the explicitly selected unit. Never use
        # a path or URL supplied by the mint, or infer a unit from a label.
        for row in rows:
            if row.get("active") is True and row.get("unit") == self.unit:
                keyset = row.get("id")
                if (isinstance(keyset, str) and len(keyset) in (16, 66)
                        and all(c in "0123456789abcdef" for c in keyset)):
                    self.keys = await measure("mint_keys", self.client.get(
                        f"{self.mint}/v1/keys/{keyset}", headers=_HEADERS,
                    ))
                    self.keys.raise_for_status()
                break
        return response


@asynccontextmanager
async def prefetch_keysets(wallet, mint, unit):
    """Cancel unused public lookups on early exit. Never schedule a swap."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5)) as client:
        lookup = _Lookup(wallet, normalize_mint_url(mint), unit, client)
        token = _pending.set(lookup)
        try:
            yield lookup
        finally:
            _pending.reset(token)
            lookup.task.cancel()
            await asyncio.gather(lookup.task, return_exceptions=True)


async def take_lookup(wallet, mint, unit):
    lookup = _pending.get()
    if (lookup is None or lookup.used or wallet is not lookup.wallet
            or mint != lookup.mint or unit != lookup.unit):
        return None
    lookup.used = True
    # Finish slow network work before the final ownership check.
    lookup.response = await measure("mint_wait", lookup.task)
    return lookup


async def keysets(lookup, client, url, headers):
    if lookup is not None:
        if monotonic() - lookup.started <= 5:
            return lookup.response
        # Lock contention may have made fee and activation data stale.
        lookup.keys = None
    return await measure("mint_keysets", client.get(url, headers=headers))
