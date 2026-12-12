"""Synthetic, wallet-independent protected-kind deployment smoke test."""
import asyncio
import json
import secrets
from urllib.parse import urlsplit

import aiohttp
from stroma import BasicKeySigner, Event, Keys, RelayClient

CANARY_KIND = 39991


async def expect_auth_required(relay, event_id, timeout, *, kind=CANARY_KIND):
    """Require an actual auth-required CLOSED frame, not a transport failure."""
    subscription = secrets.token_hex(16)
    async with asyncio.timeout(timeout):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.ws_connect(relay, max_msg_size=1024 * 1024) as ws:
                await ws.send_json(['REQ', subscription, {'kinds': [kind], 'ids': [event_id]}])
                while True:
                    message = await ws.receive()
                    if message.type != aiohttp.WSMsgType.TEXT:
                        raise RuntimeError('Connection ended without explicit authentication rejection')
                    frame = json.loads(message.data)
                    if isinstance(frame, list) and len(frame) == 2 and frame[0] == 'AUTH':
                        continue  # Deliberately never respond with an AUTH proof.
                    if (isinstance(frame, list) and len(frame) == 3
                            and frame[:2] == ['CLOSED', subscription]
                            and isinstance(frame[2], str) and frame[2].startswith('auth-required:')):
                        return
                    raise RuntimeError('Expected auth-required CLOSED; received another response')


def validate_relay(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ('ws', 'wss') or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or any(c.isspace() for c in url)):
        raise ValueError('Use an explicit ws:// or wss:// relay URL without credentials, query or fragment')
    parsed.port  # Reject invalid ports before any network access.
    return url


async def run_canary(relay, *, timeout=20, report=print):
    validate_relay(relay)
    owner, stranger = Keys(), Keys()
    owner_client = RelayClient(relay, timeout=timeout, signer=BasicKeySigner(owner), require_auth=True)
    stranger_client = RelayClient(relay, timeout=timeout, signer=BasicKeySigner(stranger), require_auth=True)
    anonymous = RelayClient(relay, timeout=timeout)
    label = 'acorn-canary-' + secrets.token_hex(16)
    # RelayClient requires successful AUTH before sending each read. Probe both
    # principals before any EVENT operation; no cleanup is needed on this path.
    for name, client, key in (('owner', owner_client, owner), ('other reader', stranger_client, stranger)):
        try:
            await client.query({'kinds': [CANARY_KIND], 'authors': [key.public_key_hex()],
                                '#d': [label], 'limit': 1})
        except Exception as exc:
            raise RuntimeError(
                f'INCOMPLETE: {name} authentication/read preflight could not be completed '
                f'({type(exc).__name__}). No canary publication attempted; no cleanup needed. '
                'This does not determine general relay suitability.'
            ) from None
    report('PASS: authenticated read preflight completed for both disposable keys')
    event = Event(kind=CANARY_KIND, tags=[['d', label]],
                  content='Synthetic Acorn protected-kind test; no private information.')
    event.sign(owner)
    stage = 'publication'
    failure = None
    cleanup_failure = None
    report(f'Synthetic canary event: {event.id}')
    try:
        result = await owner_client.publish(event)
        if not result.accepted:
            raise RuntimeError('Publication rejected')
        report('PASS: synthetic canary published')
        stage = 'authenticated owner read'
        rows = await owner_client.query({'ids': [event.id]})
        if [row.id for row in rows] != [event.id]:
            raise RuntimeError('Owner readback missing or incorrect')
        report('PASS: authenticated owner can read')
        stage = 'other authenticated reader isolation'
        if await stranger_client.query({'ids': [event.id]}):
            raise RuntimeError('Canary visible to another key')
        report('PASS: another authenticated key cannot read')
        stage = 'anonymous exact-ID isolation'
        if await anonymous.query({'ids': [event.id]}):
            raise RuntimeError('Canary visible anonymously')
        report('PASS: anonymous exact-ID query cannot read')
        stage = 'unauthenticated protected-kind rejection'
        await expect_auth_required(relay, event.id, timeout)
        report('PASS (expected rejection): unauthenticated kind-39991 query returned auth-required')
    except Exception as exc:
        # Do not echo arbitrary server responses, signer internals or credentials.
        failure = f'{stage} failed or incomplete ({type(exc).__name__})'
    finally:
        # Even a timed-out publication may have reached the relay.
        try:
            deletion = Event(kind=5, tags=[['e', event.id]], content='Remove synthetic Acorn canary')
            deletion.sign(owner)
            result = await owner_client.publish(deletion)
            if not result.accepted or await owner_client.query({'ids': [event.id]}):
                raise RuntimeError('Deletion not verified')
            report('PASS: cleanup acknowledged; owner readback is empty')
        except Exception as exc:
            cleanup_failure = f'Cleanup unverified ({type(exc).__name__}); synthetic event {event.id} may remain'
    if failure or cleanup_failure:
        raise RuntimeError('; '.join(part for part in (failure, cleanup_failure) if part))
    report('Canary smoke test passed. This is not full wallet or relay suitability certification.')
