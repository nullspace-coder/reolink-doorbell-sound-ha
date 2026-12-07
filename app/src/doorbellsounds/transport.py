"""The only module that touches reolink_aio, including the private internals the protocol needs.

reolink_aio has no public API for raw Baichuan frames, so (like the original app) this adapter uses
Baichuan._mess_id, _aes_encrypt, _decrypt, _connection.send and the protocol push callback. These are
private, so the version is pinned; a different version is refused unless explicitly allowed.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
from typing import AsyncIterator, Protocol

from .protocol import ProtocolError, full_message_id

TESTED_REOLINK_AIO = "0.21.18"
_LOG = logging.getLogger(__name__)

Response = tuple[bytes, int, bytes]  # (header + encrypted body, header size, plain binary payload)


class Transport(Protocol):
    async def open(self) -> None: ...
    async def close(self) -> None: ...
    def next_full_id(self) -> int: ...
    def encrypt(self, data: bytes) -> bytes: ...
    def decrypt(self, packet: bytes, header_size: int, cmd: int) -> str: ...
    async def send(self, frame: bytes, cmd: int, full_id: int) -> Response: ...
    def capture(self, cmd: int) -> contextlib.AbstractAsyncContextManager[asyncio.Queue]: ...


def resolve_private_ipv4(host: str, allow_public: bool = False) -> str:
    """The doorbell must be on the local network: resolve and require an RFC1918 IPv4 address."""
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError:
        try:
            addr = ipaddress.IPv4Address(socket.gethostbyname(host))
        except (OSError, ValueError) as exc:
            raise ProtocolError(f"Cannot resolve doorbell host {host!r}") from exc
    if not allow_public and not any(addr in ipaddress.IPv4Network(n)
                                    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ProtocolError(f"{addr} is not a private (RFC1918) address; refusing to send credentials or audio")
    return str(addr)


class ReolinkTransport:
    def __init__(self, host: str, username: str, password: str, port: int = 9000,
                 allow_untested_reolink_aio: bool = False, allow_public_address: bool = False):
        self.host = resolve_private_ipv4(host, allow_public_address)
        self.username = username
        self._password = password
        self.port = port
        self.allow_untested = allow_untested_reolink_aio
        self._host_obj = None
        self._bc = None

    async def open(self) -> None:
        from importlib.metadata import version

        installed = version("reolink_aio")
        if installed != TESTED_REOLINK_AIO:
            if not self.allow_untested:
                raise ProtocolError(f"reolink_aio {installed} is installed; this tool is tested with "
                                    f"{TESTED_REOLINK_AIO}. Install it, or set allow_untested_reolink_aio.")
            _LOG.warning("Using untested reolink_aio %s", installed)
        from reolink_aio.api import Host
        from reolink_aio.enums import ConnectionEnum

        self._host_obj = Host(self.host, self.username, self._password, bc_port=self.port, bc_only=True,
                              bc_connection=ConnectionEnum.tcp)
        self._bc = self._host_obj.baichuan
        await self._bc.login()

    async def close(self) -> None:
        if self._host_obj is None:
            return
        with contextlib.suppress(Exception):
            if self._bc._connection is not None:
                await self._bc._connection.close()
        with contextlib.suppress(Exception):
            await self._host_obj._aiohttp_session.close()
        self._host_obj = self._bc = None

    def next_full_id(self) -> int:
        self._bc._mess_id = (self._bc._mess_id + 1) % 16_777_216
        return full_message_id(self._bc._mess_id)

    def encrypt(self, data: bytes) -> bytes:
        return self._bc._aes_encrypt(data)

    def decrypt(self, packet: bytes, header_size: int, cmd: int) -> str:
        return self._bc._decrypt(packet, header_size, cmd)

    async def send(self, frame: bytes, cmd: int, full_id: int) -> Response:
        try:
            return await self._bc._connection.send(frame, cmd, full_id, 0)
        except Exception as exc:
            status = getattr(exc, "rspCode", None)
            if isinstance(status, int):
                raise ProtocolError(f"Command {cmd} returned API status {status}") from None
            raise

    @contextlib.asynccontextmanager
    async def capture(self, cmd: int) -> AsyncIterator[asyncio.Queue]:
        """Route unsolicited frames for `cmd` (the rest of a 410 stream) into a queue."""
        await self._bc._connect_if_needed()
        protocol = self._bc._connection._protocol
        original = protocol._push_callback
        queue: asyncio.Queue = asyncio.Queue(maxsize=16)

        def receive(rec_cmd, packet, header_size, payload):
            if rec_cmd == cmd:
                try:
                    queue.put_nowait((packet, header_size, payload))
                except asyncio.QueueFull:
                    queue.overflow = True  # type: ignore[attr-defined]
            elif original is not None:
                original(rec_cmd, packet, header_size, payload)

        protocol._push_callback = receive
        try:
            yield queue
        finally:
            protocol._push_callback = original
