"""Serve a sandboxed command's localhost port on an inherited Unix socket.

``python -m mograder.core.uds_bridge FD -- CMD...`` runs *CMD* (``marimo edit``),
waits for the ``URL: http://127.0.0.1:PORT`` line it prints, then accepts
connections on the listening Unix socket *FD* and relays each to that port.
Every line *CMD* prints is passed on, the URL line only once the relay is up.

This lets the grader reach an editor that runs without any network (bubblewrap
``--unshare-net``, where even localhost is the sandbox's own). The socket is
created by the grader in a directory the sandbox cannot see, and handed over
as an open file descriptor, so nothing inside the sandbox can swap the path
the grader connects to.
"""

from __future__ import annotations

import asyncio
import re
import socket
import sys
from urllib.parse import urlparse

_URL = re.compile(r"URL:\s+(https?://\S+)")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _serve(listener: socket.socket, port: int) -> asyncio.base_events.Server:
    async def handle(reader, writer):
        try:
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            writer.close()
            return
        await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))

    return await asyncio.start_unix_server(handle, sock=listener)


async def main(fd: int, cmd: list[str]) -> int:
    listener = socket.socket(fileno=fd)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
    )
    server = None
    assert proc.stdout is not None
    while line := await proc.stdout.readline():
        text = line.decode(errors="replace")
        m = _URL.search(text)
        if m and server is None:
            server = await _serve(listener, urlparse(m.group(1)).port or 2718)
        sys.stdout.write(text)
        sys.stdout.flush()
    return await proc.wait()


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) < 3 or args[1] != "--":
        sys.exit("usage: python -m mograder.core.uds_bridge FD -- CMD...")
    sys.exit(asyncio.run(main(int(args[0]), args[2:])))
