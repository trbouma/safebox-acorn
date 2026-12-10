"""Bounded retries for read-only NUT-07 checks; never retry mint mutations."""
import asyncio
import random
import time
from email.utils import parsedate_to_datetime


class MintRateLimitedError(RuntimeError):
    pass


# Shared across wallets in this process; contains no proofs or responses.
_cooldowns = {}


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
    budget. Successful proof-state responses are never cached.
    """
    waited = 0.0
    for attempt in range(3):
        delay = max(0.0, _cooldowns.get(url, 0) - time.monotonic())
        if delay > 10.0 - waited:
            raise MintRateLimitedError('Mint rate-limited (HTTP 429); retry after its cooldown')
        if delay:
            await asyncio.sleep(delay)
            waited += delay
        response = await client.post(url=url, json=json, headers=headers)
        if getattr(response, 'status_code', None) != 429:
            response.raise_for_status()
            _cooldowns.pop(url, None)
            return response
        supplied = retry_after_seconds(response.headers.get('Retry-After'))
        delay = max(supplied or 0.0, 2 ** attempt + random.uniform(0, 0.25))
        _cooldowns[url] = time.monotonic() + delay
    raise MintRateLimitedError('Mint rate-limited (HTTP 429); proof-state retry budget exhausted')
