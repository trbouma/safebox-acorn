import asyncio
from unittest.mock import AsyncMock

import pytest

from acorn.acorn import Acorn
from acorn.models import Proof, TokenV3, TokenV3Token
from acorn.token_codec import encode_cashu_token

pytestmark = pytest.mark.asyncio


def token(unit="sat", fmt="cashuB", secrets=("smartthing-test", "second")):
    proofs = [Proof(id="0011223344556677", amount=2**i, secret=s, C="02"*33)
              for i, s in enumerate(secrets)]
    return encode_cashu_token(TokenV3(unit=unit, token=[
        TokenV3Token(mint="https://mint.example/", proofs=proofs)]), fmt)


@pytest.mark.parametrize("unit", ["sat", "cmu-example"])
@pytest.mark.parametrize("fmt", ["cashuA", "cashuB", "bech32m"])
@pytest.mark.parametrize("states,expected", [
    (["UNSPENT", "UNSPENT"], "UNSPENT"), (["SPENT", "SPENT"], "SPENT"),
    (["SPENT", "UNSPENT"], "PARTIALLY_SPENT"), (["PENDING", "SPENT"], "PENDING")])
async def test_check_token_status(unit, fmt, states, expected):
    async def fetch(mint, ys):
        assert mint == "https://mint.example"
        assert ys[0] == "0241ca3c79a4c9275fe9f32e3eafbe82f3d17f898ff3dcab1979741d5124594506"
        assert len(ys) == 2 and all(len(y) == 66 for y in ys)
        return {"states": [{"Y": y, "state": s} for y, s in zip(ys, states)][::-1]}
    assert await Acorn.check_token_status("cashu:" + token(unit, fmt), fetch_states=fetch) == expected


@pytest.mark.parametrize("fault", ["missing", "duplicate", "unknown", "foreign", "malformed"])
async def test_unreliable_states(fault):
    async def fetch(mint, ys):
        rows = [{"Y": y, "state": "UNSPENT"} for y in ys]
        if fault == "missing":
            rows.pop()
        elif fault == "duplicate":
            rows[1] = rows[0]
        elif fault == "unknown":
            rows[1]["state"] = "UNKNOWN"
        elif fault == "foreign":
            rows[1]["Y"] = "wrong"
        else:
            return None
        return {"states": rows}
    with pytest.raises(ValueError):
        await Acorn.check_token_status(token(), fetch_states=fetch)


async def test_duplicate_and_cancelled():
    fetch = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(ValueError):
        await Acorn.check_token_status(token(secrets=("a", "a")), fetch_states=fetch)
    fetch.assert_not_awaited()
    with pytest.raises(asyncio.CancelledError):
        await Acorn.check_token_status(token(), fetch_states=fetch)


async def test_lookup_reuses_staging_identity_without_staging():
    wallet = object.__new__(Acorn)
    wallet.get_clear_receipts = AsyncMock(return_value=[])
    wallet._store_clear_receipt = AsyncMock()
    code = token("cmu-example")
    assert await wallet.get_pasted_clear_receipt(code) is None
    wallet._store_clear_receipt.assert_not_awaited()
    await wallet.stage_pasted_clear_token(code)
    row = {"event_id": wallet._store_clear_receipt.call_args.kwargs["event_id"], "status": "pending"}
    wallet.get_clear_receipts.return_value = [row]
    assert await wallet.get_pasted_clear_receipt("cashu:" + code) == row
    wallet._store_clear_receipt.assert_awaited_once()
