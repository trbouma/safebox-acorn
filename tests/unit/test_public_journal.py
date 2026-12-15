"""Public intent checks and dispatch guards, with disposable Cash and Clear."""
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from acorn.acorn import AmbiguousSwapError
from tests.unit.test_funding import quote
from tests.unit.test_sweep_restore import CASH, CLEAR, RELAY, balance, lab, prepare

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("unit", [CASH, CLEAR])]


@pytest.mark.parametrize("funding", [True, False])
async def test_guard_and_checked_restart(lab, unit, funding):
    _, journal = lab
    mint, source, target, sweep = await prepare(lab, unit)
    exact = await quote(source, mint, 5, 4)
    leg, other = (exact, sweep) if funding else (sweep, exact)
    destination = dict(recipient=target.open().pubkey_hex, relay=RELAY)
    calls = []

    def allow(operation):
        assert mint.count == 0
        calls.append(operation)
        return True

    async def send(guard, operation="gift"):
        wallet = source.open()
        method = wallet.send_recoverable_funding if funding else wallet.send_recoverable_sweep
        return await method(journal(), operation, leg, before_reserve=guard, **destination)

    def check(expected=leg, **changes):
        return journal().checked_status(source.open(), "gift", expected, **(destination | changes))

    assert check() is None
    for denied in (False, None, 1):
        with pytest.raises(PermissionError):
            await send(lambda operation: denied)
        assert check() is None
    with pytest.raises(PermissionError):
        await send(AsyncMock(return_value=True))
    with pytest.raises(TimeoutError):
        await send(Mock(side_effect=TimeoutError))
    assert check() is None and mint.count == 0 and await balance(source, mint) == 16

    with pytest.raises(AmbiguousSwapError):
        await send(allow)
    assert calls == ["gift"] and mint.count == 1
    assert check() == {"state": "swapping", "event_id": None, "recipient_amount": leg.recipient_amount}
    assert journal().checked_status(target.open(), "gift", leg, **destination) is None
    for changed in (other, replace(leg, mint="https://other.invalid"), replace(leg, unit="other"),
                    replace(leg, input_keyset="other"), replace(leg, output_keyset="other"),
                    replace(leg, sender_fee=leg.sender_fee + 1), replace(leg, _snapshot="other"),
                    replace(leg, recipient_amount=leg.recipient_amount + 1),
                    replace(leg, input_count=True)):
        with pytest.raises(ValueError, match="different terms"):
            check(changed)
    if funding:
        with pytest.raises(ValueError, match="different terms"):
            check(replace(leg, max_fee=leg.max_fee + 1))
    with pytest.raises(ValueError, match="different terms"):
        check(recipient=source.open().pubkey_hex)
    with pytest.raises(ValueError, match="different terms"):
        check(relay="wss://other.invalid")
    never = Mock(side_effect=AssertionError("existing transfer must not reserve again"))
    assert await send(never) == check()
    sent = await source.open().resume_sweep(journal(), "gift")
    assert sent["state"] == "submitted" and sent == check()
    assert await send(never) == sent and mint.count == 1
    never.assert_not_called()


async def test_no_guard_on_invalid_quote_or_conflict(lab, unit):
    _, journal = lab
    mint, source, target, _ = await prepare(lab, unit)
    plan = await quote(source, mint, 5, 4)
    dest = dict(recipient=target.open().pubkey_hex, relay=RELAY)
    guard = Mock(return_value=True)
    with pytest.raises(ValueError):
        await source.open().send_recoverable_funding(
            journal(), "bad", replace(plan, _snapshot="stale"), before_reserve=guard, **dest)
    guard.assert_not_called()
    # Write using the original API and read through the new one after reopening.
    with pytest.raises(AmbiguousSwapError):
        await source.open().send_recoverable_funding(journal(), "original", plan, **dest)
    assert journal().checked_status(source.open(), "original", plan, **dest) == journal().status(
        source.open(), "original")
    with pytest.raises(ValueError, match="already reserved"):
        await source.open().send_recoverable_funding(
            journal(), "duplicate", plan, before_reserve=guard, **dest)
    guard.assert_not_called()
    assert mint.count == 1
