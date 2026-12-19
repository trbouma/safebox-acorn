"""One home-relay WebSocket per Clear withdrawal, with Stroma handling Nostr."""

import asyncio
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar

import aiohttp
from stroma import ClientPool, RelayClient, RelayError

from .issue_timing import stage_time
from .relay_access import options

_current = ContextVar("withdrawal_relay", default=None)


@asynccontextmanager
async def withdrawal_session(wallet):
    """Nested calls share only the same wallet's home connection."""
    current = _current.get()
    if current is not None and current.wallet is wallet:
        yield
        return
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        connection = _Connection(wallet, session)
        token = _current.set(connection)
        try:
            yield
        finally:
            _current.reset(token)
            await connection.disconnect()


def current_connection(wallet):
    connection = _current.get()
    if (connection is not None and connection.wallet is wallet
            and connection.url == wallet.home_relay):
        return connection
    return None


def home_pool(wallet, relays, factory, timeout=None):
    connection = _current.get()
    if (connection is not None and connection.wallet is wallet
            and factory is ClientPool and relays == [connection.url]
            and wallet.home_relay == connection.url):
        return _Pool(connection, timeout)
    return None


class _Connection:
    def __init__(self, wallet, session):
        self.wallet = wallet
        self.url = wallet.home_relay
        self.session = session
        self.socket = None
        self.verified_lease = None
        self.lock = asyncio.Lock()

    async def disconnect(self):
        socket, self.socket = self.socket, None
        if socket is not None:
            with suppress(aiohttp.ClientError, OSError, TimeoutError):
                await socket.close()

    @asynccontextmanager
    async def ws_connect(self, url, **kwargs):
        # RelayClient owns the operation deadline and checks redirect identity.
        if url != self.url:
            raise RelayError("Unexpected withdrawal relay")
        yield self.socket

    @asynccontextmanager
    async def borrow(self, *, timeout):
        yield self

    async def run(self, operation, value, timeout):
        # One reader at a time. A successful required-AUTH operation establishes
        # the gate only for this socket. Reconnects always use the original policy.
        async with self.lock:
            policy = options(self.wallet, self.url)
            try:
                async with asyncio.timeout(timeout):
                    if self.socket is None or self.socket.closed:
                        with stage_time("relay_connect"):
                            self.socket = await self.session.ws_connect(
                                self.url, max_msg_size=4 * 1024 * 1024
                            )
                    elif policy:
                        policy["require_auth"] = False
                    client = RelayClient(
                        self.url, timeout=timeout, session_factory=self.borrow, **policy
                    )
                    return await getattr(client, operation)(value)
            except BaseException:
                # A timeout may leave a partial reply. Never replay a write.
                await self.disconnect()
                raise


class _Pool:
    """A single operation scope. Drain every publish before read-back."""

    def __init__(self, connection, timeout):
        self.connection = connection
        self.timeout = timeout or 10.0
        self.pending = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self.pending:
            await asyncio.gather(*self.pending)

    def publish(self, event):
        task = asyncio.create_task(self.connection.run("publish", event, self.timeout))
        self.pending.append(task)
        return task

    async def query(self, filters, *, timeout=None):
        return await self.connection.run("query", filters, timeout or self.timeout)
