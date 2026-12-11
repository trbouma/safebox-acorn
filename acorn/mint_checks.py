"""Bounded retries for read-only NUT-07 checks; never retry mint mutations."""
import asyncio
import random
import time
from email.utils import parsedate_to_datetime


class MintRateLimitedError(RuntimeError):
    pass


# Shared across wallets in this process; contains no proofs or responses.
_cooldowns = {}
EXHAUSTED_COOLDOWN_SECONDS = 60.0


def retry_after_seconds(value):
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return None
        return max(0.0, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return None


async def checkstate(client, *, url, json, headers):
    """At most three requests and ten seconds of backoff per call.

    Longer server delays are retained as a cooldown, not shortened to fit the
    budget. Exhausted retries pause this endpoint for at least a minute across
    wallets in this process. Successful proof-state responses are never cached.
    """
    waited = 0.0
    for attempt in range(3):
        while (delay := max(0.0, _cooldowns.get(url, 0) - time.monotonic())):
            if delay > 10.0 - waited:
                raise MintRateLimitedError('Mint rate-limited (HTTP 429); retry after its cooldown')
            await asyncio.sleep(delay)
            waited += delay
            # Another wallet may have extended the deadline while we slept.
        response = await client.post(url=url, json=json, headers=headers)
        if getattr(response, 'status_code', None) != 429:
            response.raise_for_status()
            # An in-flight success must not clear another wallet's newer 429.
            if _cooldowns.get(url, 0) <= time.monotonic():
                _cooldowns.pop(url, None)
            return response
        supplied = retry_after_seconds(response.headers.get('Retry-After'))
        delay = max(supplied or 0.0, 2 ** attempt + random.uniform(0, 0.25))
        if attempt == 2:
            delay = max(delay, EXHAUSTED_COOLDOWN_SECONDS)
        _cooldowns[url] = max(_cooldowns.get(url, 0), time.monotonic() + delay)
    raise MintRateLimitedError('Mint rate-limited (HTTP 429); proof-state retry budget exhausted')
