"""MCP over this process's stdin and stdout, switching to a newly installed
leanwarp between requests, so an update never needs the client restarted.

When a request arrives while nothing is outstanding (every request answered, no
worker thread running, no connect outcome unclaimed) and the installed leanwarp is
not the running one, the server asks the installed release, run exactly as this
server was started, whether it can take over. If so, it re-executes that command
in place: ``os.execve`` keeps the process and its pipes, so the client's
connection stays open. The new process receives the client's initialize
parameters, the negotiated protocol version and every byte read but not yet
handled, starting with that request. It replays the initialize internally,
answering only itself, tells the client that its tools changed, and then
answers the request. If the switch fails, this process keeps serving, tries
again later, and its successful tool results say so in `update_installed`.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from importlib.metadata import version
from typing import TYPE_CHECKING, Any, TypeVar

from . import updates
from ._version import __version__

if TYPE_CHECKING:
    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
    from mcp.server.fastmcp import FastMCP
    from mcp.shared.message import SessionMessage

T = TypeVar("T")

#: The handoff this release writes and reads. A release that answers the probe
#: with another number, or not at all, is never switched to.
HANDOFF = 2
# Carries the handoff into the re-executed process; removed there on arrival.
_HANDOFF_VARIABLE = "LEANWARP_MCP_HANDOFF"
# Carries the current session parameters to a candidate for a trial initialization.
_PROBE_VARIABLE = "LEANWARP_MCP_PROBE"
# The replayed initialize's request ID. Its answer is never written to the client.
_REPLAY_ID = "leanwarp-handoff"
_PROBE_SECONDS = 60.0
# A failed switch is tried again after this long: the package may have been mid-install.
_RETRY_SECONDS = 30.0
_CHUNK = 65536


class Work:
    """Work held in this process's memory: worker threads that may hold the project
    lock, write the journal or answer a build's reads, and a connect's unclaimed
    outcome. A switch closes it only while there is none; work starting then
    waits, and runs if the switch fails and the process carries on."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._running = 0
        self._closed = False

    def enter(self) -> None:
        """Count one piece of work, waiting while a switch is under way."""
        with self._changed:
            while self._closed:
                self._changed.wait()
            self._running += 1

    def leave(self) -> None:
        with self._changed:
            self._running -= 1

    @contextmanager
    def held(self) -> Iterator[None]:
        self.enter()
        try:
            yield
        finally:
            self.leave()

    def run(self, function: Callable[[], T]) -> T:
        with self.held():
            return function()

    def close(self) -> bool:
        """Stop new work from starting, if none is running."""
        with self._changed:
            if self._running:
                return False
            self._closed = True
            return True

    def reopen(self) -> None:
        with self._changed:
            self._closed = False
            self._changed.notify_all()


#: Every worker thread of this process's MCP server, and every connect job, is in it.
WORK = Work()


def installed_version() -> str | None:
    """The version of the leanwarp now installed, read afresh."""
    importlib.invalidate_caches()
    try:
        return version("leanwarp")
    except Exception:  # a source tree, or an unreadable installation, is not switched to
        return None


async def serve(server: FastMCP) -> None:
    """Serve one client over stdin and stdout until stdin ends."""
    import anyio
    from mcp.server.lowlevel import NotificationOptions

    probe = os.environ.pop(_PROBE_VARIABLE, None)
    handoff, unread = (json.loads(probe), b"") if probe is not None else _received()
    # FastMCP has no public way to serve other streams than its own stdio.
    protocol = server._mcp_server
    options = protocol.create_initialization_options(
        NotificationOptions(tools_changed=True, resources_changed=True)
    )
    connection = _Connection(server, handoff)
    incoming, received = anyio.create_memory_object_stream[Any](0)
    sent, outgoing = anyio.create_memory_object_stream[Any](0)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(connection.write, outgoing)
        tasks.start_soon(connection.read, incoming, unread, probe is not None)
        await protocol.run(received, sent, options)
        tasks.cancel_scope.cancel()


class _Connection:
    def __init__(self, server: FastMCP, handoff: dict[str, Any] | None) -> None:
        import anyio

        self.server = server
        self.handoff = handoff
        # Client requests read and not yet answered on stdout.
        self.pending: set[Any] = set()
        self.initialize: dict[str, Any] | None = None
        self.initialize_id: Any = None
        self.protocol: str | None = None
        self.initialized = False
        # Held while a message is written, so a switch never cuts one short.
        self.writing = anyio.Lock()
        # Set once the replayed initialize is answered; there is none to answer without a handoff.
        self.replayed = anyio.Event()
        if handoff is None:
            self.replayed.set()
        # The version a switch failed for, and when to try it again.
        self.failed: tuple[str, float] | None = None
        # Resolved now, while any link that names the launcher is in place.
        self.command = _command()

    async def read(
        self, incoming: MemoryObjectSendStream[Any], unread: bytes, probing: bool
    ) -> None:
        import anyio
        from mcp import types

        async with incoming:
            if self.handoff is not None:
                await self._resume(incoming, self.handoff)
                if probing:
                    _write_all(1, f"{HANDOFF} {__version__} {self.protocol}\n".encode())
                    return
                await self._notify_changes(self.handoff)
            buffer = bytearray(unread)
            ended = False
            while True:
                end = buffer.find(b"\n")
                if end < 0:
                    if ended:
                        return
                    # Off the event loop; nothing waits on this read when the process switches.
                    chunk = await anyio.to_thread.run_sync(
                        os.read, 0, _CHUNK, abandon_on_cancel=True
                    )
                    if not chunk:
                        # A last line without a newline still counts, as in mcp's transport.
                        ended = True
                        buffer += b"\n"
                    buffer += chunk
                    continue
                line = buffer[: end + 1].decode("utf-8", errors="replace").strip()
                if not line:
                    del buffer[: end + 1]
                    continue
                try:
                    message = types.JSONRPCMessage.model_validate_json(line)
                except Exception as error:  # reported to the client as mcp's transport does
                    del buffer[: end + 1]
                    await incoming.send(error)
                    continue
                request = message.root
                if isinstance(request, types.JSONRPCRequest):
                    # Returns only when this process answers the request itself.
                    await self._switch(bytes(buffer))
                    self.pending.add(request.id)
                    if request.method == "initialize":
                        self.initialize, self.initialize_id = request.params, request.id
                        self.protocol, self.initialized = None, False
                elif (
                    isinstance(request, types.JSONRPCNotification)
                    and request.method == "notifications/initialized"
                ):
                    self.initialized = True
                del buffer[: end + 1]
                await incoming.send(_message(message))

    async def write(self, outgoing: MemoryObjectReceiveStream[SessionMessage]) -> None:
        import anyio
        from mcp import types

        async with outgoing:
            async for item in outgoing:
                answer = item.message.root
                # The request this message answers; None for anything else.
                answered = (
                    answer.id
                    if isinstance(answer, types.JSONRPCResponse | types.JSONRPCError)
                    else None
                )
                if answered == _REPLAY_ID and not self.replayed.is_set():
                    # The client was answered once, by the process this one replaced.
                    if (
                        not isinstance(answer, types.JSONRPCResponse)
                        or answer.result.get("protocolVersion") != self.protocol
                    ):
                        raise ValueError(
                            "installed MCP server cannot resume the negotiated protocol"
                        )
                    self.replayed.set()
                    continue
                data = item.message.model_dump_json(by_alias=True, exclude_none=True) + "\n"
                async with self.writing:
                    await anyio.to_thread.run_sync(_write_all, 1, data.encode())
                if isinstance(answer, types.JSONRPCResponse) and answered == self.initialize_id:
                    self.protocol = answer.result.get("protocolVersion")
                # Only once it is written: a switch waits until every answer is out.
                self.pending.discard(answered)

    async def _resume(self, incoming: MemoryObjectSendStream[Any], handoff: dict[str, Any]) -> None:
        """Take over the session the replaced process initialized."""
        from mcp import types

        self.initialize = handoff["initialize"]
        self.protocol = handoff["protocol"]
        params = {**handoff["initialize"], "protocolVersion": self.protocol}
        replay = types.JSONRPCRequest(
            jsonrpc="2.0", id=_REPLAY_ID, method="initialize", params=params
        )
        await incoming.send(_message(types.JSONRPCMessage(replay)))
        await self.replayed.wait()
        initialized = types.JSONRPCNotification(jsonrpc="2.0", method="notifications/initialized")
        await incoming.send(_message(types.JSONRPCMessage(initialized)))
        self.initialized = True

    async def _notify_changes(self, handoff: dict[str, Any]) -> None:
        import anyio

        changed = ["notifications/tools/list_changed"]
        if handoff.get("resources") != await self._resources():
            changed.append("notifications/resources/list_changed")
        data = "".join(json.dumps({"jsonrpc": "2.0", "method": name}) + "\n" for name in changed)
        async with self.writing:
            await anyio.to_thread.run_sync(_write_all, 1, data.encode())

    async def _resources(self) -> str:
        listed = [item.model_dump(mode="json") for item in await self.server.list_resources()]
        return hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()

    async def _switch(self, unread: bytes) -> None:
        """Re-execute on the installed release, handing it `unread`, when nothing is
        outstanding. Returns when this process should go on serving instead."""
        if (
            os.name != "posix"
            or self.pending
            or self.initialize is None
            or self.protocol is None
            or not self.initialized
        ):
            return
        installed = installed_version()
        if installed is None or installed == __version__:
            updates.unswitched(None)
            return
        failed = self.failed
        if failed is not None and failed[0] == installed and time.monotonic() < failed[1]:
            return
        if not WORK.close():
            return
        try:
            problem = await self._probe(installed)
            if problem is None:
                resources = await self._resources()
                async with self.writing:
                    problem = self._execute(unread, resources)
        except Exception as error:  # a switch that goes wrong never stops the server
            problem = type(error).__name__
        finally:
            # Reached only when the switch did not happen.
            WORK.reopen()
        self.failed = (installed, time.monotonic() + _RETRY_SECONDS)
        updates.unswitched(installed)
        _note(
            f"the MCP server keeps running {__version__}: could not switch to the "
            f"installed {installed}: {problem}"
        )

    async def _probe(self, installed: str) -> str | None:
        """Why the installed release cannot take over, or None when it can."""
        import anyio

        try:
            with anyio.fail_after(_PROBE_SECONDS):
                probed = await anyio.run_process(
                    self.command,
                    # Never the client's stdin: the probe must not read its messages.
                    stdin=subprocess.DEVNULL,
                    check=False,
                    env={
                        **os.environ,
                        _PROBE_VARIABLE: json.dumps(
                            {"initialize": self.initialize, "protocol": self.protocol}
                        ),
                    },
                )
        except (OSError, TimeoutError):
            return "it did not start"
        if probed.returncode != 0:
            return "it did not start"
        if probed.stdout != f"{HANDOFF} {installed} {self.protocol}\n".encode():
            return "it cannot take over a running session"
        return None

    def _execute(self, unread: bytes, resources: str) -> str:
        """Replace this process with the installed release; returns only on failure."""
        with tempfile.TemporaryFile() as carried:
            carried.write(unread)
            carried.flush()
            carried.seek(0)
            os.set_inheritable(carried.fileno(), True)
            handoff = {
                "handoff": HANDOFF,
                "initialize": self.initialize,
                "protocol": self.protocol,
                "resources": resources,
                "unread": carried.fileno(),
            }
            with suppress(OSError, ValueError):
                sys.stdout.flush()
                sys.stderr.flush()
            try:
                os.execve(  # noqa: S606 - this server's own command line
                    sys.executable,
                    self.command,
                    {**os.environ, _HANDOFF_VARIABLE: json.dumps(handoff)},
                )
            except OSError as error:
                return error.strerror or "it did not start"
        raise AssertionError("unreachable")  # pragma: no cover


def _command() -> list[str]:
    """This server's own command line, run by this interpreter.

    A launcher started through a link, as `uv tool` puts one on PATH, is named by
    its target: an upgrade relinks the name after it has updated the environment,
    so the name can be missing just as the server switches.
    """
    command = [sys.executable, *sys.orig_argv[1:]]
    # The script, when one was run: the argument before the script's own arguments.
    script = len(command) - len(sys.argv)
    if script > 0 and command[script] == sys.argv[0] and os.path.islink(sys.argv[0]):
        command[script] = os.path.realpath(sys.argv[0])
    return command


def _received() -> tuple[dict[str, Any] | None, bytes]:
    """The session a replaced process handed over, and the bytes it had not handled."""
    raw = os.environ.pop(_HANDOFF_VARIABLE, None)
    if raw is None:
        return None, b""
    try:
        handoff = json.loads(raw)
        descriptor = handoff["unread"]
        # Never stdin, stdout or stderr: only the unlinked file the replaced process wrote.
        if not isinstance(descriptor, int) or descriptor <= 2:
            raise ValueError
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError
        with os.fdopen(descriptor, "rb") as carried:
            unread = carried.read()
        if (
            handoff["handoff"] != HANDOFF
            or not isinstance(handoff["initialize"], dict)
            or not isinstance(handoff["protocol"], str)
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError, OSError):
        _note("ignored an unreadable MCP handoff")
        return None, b""
    return handoff, unread


def _note(text: str) -> None:
    """Tell the client's log; MCP clients keep a server's stderr."""
    with suppress(OSError, ValueError):
        sys.stderr.write(f"leanwarp: {text}\n")
        sys.stderr.flush()


def _message(message: Any) -> SessionMessage:
    from mcp.shared.message import SessionMessage

    return SessionMessage(message)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]
