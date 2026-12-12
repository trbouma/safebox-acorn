"""Challenge-driven home-relay AUTH; explicit authorization for other relays."""
import asyncio
import json
import os
from urllib.parse import urlsplit, urlunsplit

from stroma import BasicKeySigner, RelayAuthenticationError, RelayAuthorizationError, RelayError

ACCESS_ERRORS = (RelayAuthenticationError, RelayAuthorizationError)


def relay_identity(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        raise ValueError('Authentication relay must be an explicit ws/wss URL')
    parsed = urlsplit(value)
    if (parsed.scheme not in ('ws', 'wss') or not parsed.hostname or '*' in parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment):
        raise ValueError('Authentication relay must be an explicit ws/wss URL without credentials, query or fragment')
    port = parsed.port
    host = parsed.hostname.lower()
    if ':' in host:
        host = f'[{host}]'
    if port and port != (443 if parsed.scheme == 'wss' else 80):
        host += f':{port}'
    return urlunsplit((parsed.scheme, host, '' if parsed.path == '/' else parsed.path, '', ''))


def auth_relays(value=None):
    """None reads the explicit allowlist; home-relay authorization is separate."""
    if value is None:
        value = os.environ.get('ACORN_RELAY_AUTH_RELAYS', '')
    if isinstance(value, str):
        value = json.loads(value) if value.lstrip().startswith('[') else value.split(',')
        value = [v.strip() if isinstance(v, str) else v for v in value if v != '']
    if not isinstance(value, (list, tuple)):
        raise ValueError('relay_auth_relays must be a list of relay URLs')
    return frozenset(relay_identity(v) for v in value)


def options(wallet, relay):
    configured = getattr(wallet, 'relay_auth_relays', frozenset())
    try:
        identity = relay_identity(relay)
        if identity in configured:
            return {'signer': BasicKeySigner(wallet.k), 'require_auth': True}
        if (getattr(wallet, 'auto_home_relay_auth', False)
                and identity == relay_identity(wallet.home_relay)):
            return {'signer': BasicKeySigner(wallet.k), 'require_auth': False}
    except ValueError:
        pass
    return {}


def pool(wallet, relays, factory, **kwargs):
    routes = [relays] if isinstance(relays, str) else list(relays)
    groups = {True: [], False: [], None: []}
    for route in routes:
        option = options(wallet, route)
        groups[option['require_auth'] if option else None].append(route)
    if not groups[True] and not groups[False]:
        return factory(relays, **kwargs)
    pools = [factory(group, **kwargs, **({'signer': BasicKeySigner(wallet.k), 'require_auth': mode}
                                       if mode is not None else {}))
             for mode, group in groups.items() if group]
    # Never share the home signer with unrelated public destinations.
    return pools[0] if len(pools) == 1 else ScopedPool(pools)


class ScopedPool:
    """Two operation-scoped pools with the existing any-relay write threshold."""
    def __init__(self, pools):
        self.pools = pools
        self.tasks = set()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        try:
            if self.tasks:
                await asyncio.gather(*self.tasks)
        finally:
            self.end()
            if self.tasks:
                await asyncio.gather(*self.tasks, return_exceptions=True)

    async def query(self, filters=None, **kwargs):
        if filters is not None and not isinstance(filters, dict):
            filters = list(filters)
        outcomes = await asyncio.gather(*(p.query(filters, **kwargs) for p in self.pools),
                                        return_exceptions=True)
        for result in outcomes:
            if isinstance(result, ACCESS_ERRORS):
                raise result
        if all(isinstance(r, BaseException) for r in outcomes):
            raise RelayError('All scoped relay queries failed') from outcomes[0]
        events = {e.id: e for result in outcomes if isinstance(result, list) for e in result}
        return sorted(events.values(), key=lambda e: (e.created_at, e.id))

    def publish(self, event):
        async def send():
            results = await asyncio.gather(*(p.publish(event) for p in self.pools), return_exceptions=True)
            accepted = [r for result in results if isinstance(result, list) for r in result]
            if accepted:
                return accepted
            for result in results:
                if isinstance(result, ACCESS_ERRORS):
                    raise result
            raise RelayError('No scoped relay acknowledged publication')
        task = asyncio.create_task(send())
        self.tasks.add(task)
        return task

    async def wait_connect(self, **kwargs):
        results = await asyncio.gather(*(p.wait_connect(**kwargs) for p in self.pools), return_exceptions=True)
        if all(isinstance(r, BaseException) for r in results):
            raise RelayError('No scoped relay is reachable')

    def end(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        for p in self.pools:
            p.end()
