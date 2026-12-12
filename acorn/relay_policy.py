"""Read-only advertised relay policy. Never grants permission to authenticate."""
import asyncio
import json
import math
from urllib.parse import urlsplit, urlunsplit

import httpx

from acorn.relay_access import auth_relays, relay_identity

MAX_DOCUMENT_BYTES = 65536


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def parse_policy(document):
    """Validate the supported extension; no extension is not an open policy."""
    if not isinstance(document, dict):
        raise ValueError('Invalid information document')
    nips = document.get('supported_nips')
    support = 42 in nips if isinstance(nips, list) and all(type(n) is int for n in nips) else None
    limits = document.get('limitation')
    required = limits.get('auth_required') if isinstance(limits, dict) else None
    required = required if type(required) is bool else None
    result = {'policy': 'unknown', 'reason': 'Protected-kind policy not advertised',
              'nip42_advertised': support, 'global_auth_required': required,
              'protected_kinds': None, 'challenge_on_connect': None}
    extension = document.get('spurline_access')
    if extension is None:
        return result
    if not isinstance(extension, dict) or type(extension.get('version')) is not int or extension['version'] != 1:
        result['reason'] = 'Unsupported or invalid policy extension version'
        return result
    enforcement = extension.get('enforcement')
    kinds = extension.get('protected_kinds')
    challenge = extension.get('challenge_on_connect')
    valid = enforcement in ('off', 'enforced') and isinstance(kinds, list) and type(challenge) is bool
    seen = set()
    if valid:
        for row in kinds:
            if (not isinstance(row, dict) or type(row.get('kind')) is not int
                    or not 0 <= row['kind'] <= 65535 or row['kind'] in seen
                    or row.get('read') != 'author' or row.get('authentication') != 'nip42'):
                valid = False
                break
            seen.add(row['kind'])
    if not valid or (enforcement == 'off' and kinds) or (enforcement == 'enforced' and support is not True):
        result['reason'] = 'Invalid, conflicting or unsupported protected-kind policy'
        return result
    result.update(policy=enforcement, reason='Advertised policy only; enforcement not verified',
                  challenge_on_connect=challenge,
                  protected_kinds=[{'kind': k, 'read': 'author', 'authentication': 'nip42'} for k in sorted(seen)])
    return result


async def discover_relay_policy(relay, *, timeout=5, relay_auth_relays=None):
    """Fetch an explicitly selected relay; no redirects, signer, cookies or writes.

    Callers must choose trusted destinations; this is not an arbitrary-URL proxy.
    Explicit ws endpoints use HTTP and therefore lack TLS authenticity.
    """
    identity = relay_identity(relay)
    if not math.isfinite(timeout) or not 0 < timeout <= 30:
        raise ValueError('Discovery timeout must be greater than zero and at most 30 seconds')
    configured = identity in auth_relays(relay_auth_relays)
    parts = urlsplit(identity)
    url = urlunsplit(('https' if parts.scheme == 'wss' else 'http', parts.netloc, parts.path or '/', '', ''))
    result = {'policy': 'unknown', 'reason': 'Relay information unavailable or invalid',
              'nip42_advertised': None, 'global_auth_required': None,
              'protected_kinds': None, 'challenge_on_connect': None}
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
                async with client.stream('GET', url, headers={'Accept': 'application/nostr+json'}) as response:
                    if response.status_code != 200:
                        raise ValueError('Unexpected response status')
                    if response.headers.get('content-type', '').split(';')[0].strip().lower() not in ('application/nostr+json', 'application/json'):
                        raise ValueError('Unexpected response content type')
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=4096):
                        body.extend(chunk)
                        if len(body) > MAX_DOCUMENT_BYTES:
                            raise ValueError('Information document too large')
                    result = parse_policy(json.loads(body, object_pairs_hook=_unique_object))
    except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError):
        pass
    result.update(relay=identity, information_url=url, authentication_opt_in=configured,
                  enforcement_verified=False)
    needs_auth = result['global_auth_required'] is True or bool(result['protected_kinds'])
    result['warning'] = ('Authentication is advertised as required but is not explicitly enabled for this relay'
                         if needs_auth and not configured else None)
    return result
