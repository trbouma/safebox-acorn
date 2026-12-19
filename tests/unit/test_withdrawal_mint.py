import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from stroma import Keys

from acorn import withdrawal_mint as wm
from acorn.acorn import Acorn
from acorn.models import Proof

MINT = "https://mint.example"
UNIT = "cmu-0011223344556677"
KEYSET = "01" + "ab" * 32
POINT = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"


def transport(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(
        transport=httpx.MockTransport(handler), **kw,
    ))


@pytest.mark.asyncio
async def test_single_use_and_expiry(monkeypatch):
    wallet = object()
    reads = []

    def reply(request):
        reads.append(request.url.path)
        return httpx.Response(200, json={"keysets": []})

    transport(monkeypatch, reply)
    async with wm.prefetch_keysets(wallet, MINT + "/", UNIT):
        assert await wm.take_lookup(wallet, MINT, "cmu-other") is None
        assert await wm.take_lookup(wallet, "https://other.example", UNIT) is None
        assert await wm.take_lookup(object(), MINT, UNIT) is None
        lookup = await wm.take_lookup(wallet, MINT, UNIT)
        assert await wm.take_lookup(wallet, MINT, UNIT) is None
        lookup.started -= 10
        await wm.keysets(lookup, lookup.client, MINT + "/v1/keysets", {})
        assert reads == ["/v1/keysets"] * 2
    assert lookup.client.is_closed
    assert await wm.take_lookup(wallet, MINT, UNIT) is None


@pytest.mark.asyncio
async def test_cancel_unused_lookup(monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def reply(request):
        assert request.method == "GET"
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    transport(monkeypatch, reply)
    with pytest.raises(ValueError, match="balance"):
        async with wm.prefetch_keysets(object(), MINT, UNIT):
            await asyncio.wait_for(started.wait(), 1)
            raise ValueError("balance unavailable")
    assert stopped.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "unavailable", "wrong_unit", "wrong_id", "missing", "spent", "lost"])
async def test_withdrawal_checks_before_spending(monkeypatch, case):
    w = Acorn(nsec=Keys().private_key_bech32(), home_relay="wss://relay.example", mints=[MINT])
    w.known_mints = {KEYSET: MINT}
    calls = []

    async def owner():
        calls.append("owner")
        if case == "lost":
            raise RuntimeError("lost lease")

    w._withdrawal_preflight = AsyncMock(side_effect=owner)

    def reply(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/keysets":
            return httpx.Response(200, json={"keysets": [{"id": KEYSET, "active": True, "unit": UNIT}]})
        if request.url.path == "/v1/keys/" + KEYSET:
            return httpx.Response(503 if case == "unavailable" else 200, json={"keysets": [{
                "id": "other" if case == "wrong_id" else KEYSET,
                "unit": "cmu-other" if case == "wrong_unit" else UNIT,
                "keys": {"2" if case == "missing" else "1": POINT},
            }]})
        if request.url.path == "/v1/checkstate":
            return httpx.Response(200, json={"states": [{"state": "SPENT" if case == "spent" else "UNSPENT"}]})
        assert request.url.path == "/v1/swap"
        return httpx.Response(200, json={"signatures": [{"amount": 1, "C_": POINT}]})

    transport(monkeypatch, reply)
    inputs = [Proof(id=KEYSET, amount=1, secret="disposable", C=POINT)]
    async with wm.prefetch_keysets(w, MINT, UNIT):
        operation = w.swap_for_payment_multi(KEYSET, inputs, 1, unit=UNIT, persist_cash=False)
        if case == "success":
            result = await operation
            assert result[0].amount == 1
            assert calls == ["/v1/keysets", "/v1/keys/" + KEYSET, "owner", "/v1/checkstate", "/v1/swap"]
        else:
            with pytest.raises((RuntimeError, httpx.HTTPStatusError)):
                await operation
            assert "/v1/swap" not in calls
