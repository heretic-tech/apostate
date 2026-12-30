"""A loopback SOCKS5 relay that logs in to an upstream SOCKS5 proxy.

The browser holds one proxy credential, the launch's, and Playwright refuses a
SOCKS5 credential on a context: "Browser does not support socks5 proxy
authentication". So a context whose SOCKS5 proxy needs a login is pointed at a
port on 127.0.0.1, and the relay behind that port logs in and passes the bytes
through. Hostnames still go to the proxy to resolve, and UDP ASSOCIATE still
works: its reply names the proxy's own relay address, which the browser then
sends to directly.

All relays share one daemon thread, because the sync API runs no event loop
that would serve them while the caller's code is busy.
"""

from __future__ import annotations

import asyncio
import ipaddress
import threading
from typing import Any
from urllib.parse import urlsplit

from .errors import ConfigurationError

_CONNECT_TIMEOUT_SECONDS = 30.0
_GENERAL_FAILURE = b"\x05\x01\x00\x01" + bytes(6)

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None


def _relay_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="apostate-socks-relay", daemon=True).start()
        return _loop


async def _read_address(reader: asyncio.StreamReader, kind: int) -> bytes:
    """The address and port of a SOCKS5 request or reply, as sent."""
    if kind == 3:
        length = await reader.readexactly(1)
        return length + await reader.readexactly(length[0] + 2)
    if kind not in (1, 4):
        raise ConnectionError(f"unknown SOCKS5 address type {kind}")
    return await reader.readexactly((4 if kind == 1 else 16) + 2)


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


class SocksRelay:
    """One listening port, for one upstream proxy and login."""

    def __init__(self, server: str, username: str, password: str) -> None:
        parsed = urlsplit(server)
        self._upstream = (parsed.hostname, parsed.port or 1080)
        login = [item.encode("utf-8") for item in (username, password)]
        if any(len(item) > 255 for item in login):
            raise ConfigurationError("a SOCKS5 username or password is at most 255 bytes of UTF-8")
        self._login = b"\x01" + b"".join(bytes([len(item)]) + item for item in login)
        self._connections: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._event_loop = _relay_loop()
        self._server = asyncio.run_coroutine_threadsafe(self._listen(), self._event_loop).result()
        self.url = f"socks5://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def _listen(self) -> asyncio.Server:
        return await asyncio.start_server(self._serve, "127.0.0.1", 0)

    def close(self, *_: Any) -> None:
        """Stop listening and drop the open connections. Safe from any thread."""
        if not self._closed:
            self._closed = True
            self._event_loop.call_soon_threadsafe(self._shut_down)

    def _shut_down(self) -> None:
        self._server.close()
        for task in self._connections:
            task.cancel()

    async def _log_in(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection(*self._upstream)
        try:
            writer.write(b"\x05\x01\x02")
            if await reader.readexactly(2) != b"\x05\x02":
                raise ConnectionError("the proxy does not take a SOCKS5 username and password")
            writer.write(self._login)
            if (await reader.readexactly(2))[1] != 0:
                raise ConnectionError("the proxy refused the login")
        except BaseException:
            writer.close()
            raise
        return reader, writer

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        upstream: asyncio.StreamWriter | None = None
        try:
            count = (await reader.readexactly(2))[1]
            if 0 in await reader.readexactly(count):
                writer.write(b"\x05\x00")
            else:
                # The browser offers only the launch's own login. It is not
                # this proxy's, so accept it and pass nothing of it on.
                writer.write(b"\x05\x02")
                await reader.readexactly((await reader.readexactly(2))[1])
                await reader.readexactly((await reader.readexactly(1))[0])
                writer.write(b"\x01\x00")
            head = await reader.readexactly(4)
            request = head + await _read_address(reader, head[3])
            try:
                proxy, upstream = await asyncio.wait_for(self._log_in(), _CONNECT_TIMEOUT_SECONDS)
            except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                writer.write(_GENERAL_FAILURE)
                await writer.drain()
                return
            upstream.write(request)
            reply = await proxy.readexactly(4)
            address = await _read_address(proxy, reply[3])
            if reply[3] in (1, 4) and not any(address[:-2]):
                # RFC 1928's "same host as the proxy". The browser would read
                # that as this relay, so name the proxy.
                peer = ipaddress.ip_address(upstream.get_extra_info("peername")[0].split("%")[0])
                reply = reply[:3] + (b"\x01" if peer.version == 4 else b"\x04")
                address = peer.packed + address[-2:]
            writer.write(reply + address)
            await asyncio.gather(_pipe(reader, upstream), _pipe(proxy, writer))
        except (OSError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        finally:
            self._connections.discard(task)
            writer.close()
            if upstream is not None:
                upstream.close()
