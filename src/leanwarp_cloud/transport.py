"""HTTP transport that checks polling deadlines at each network read, including headers."""

from __future__ import annotations

import ipaddress
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.request import getproxies

import httpcore
import httpx

from .endpoints import LOOPBACK_HOSTS
from .errors import ConfigurationError

_deadline: ContextVar[float | None] = ContextVar("leanwarp_deadline", default=None)


def _remaining(timeout: float | None) -> float | None:
    deadline = _deadline.get()
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpcore.ReadTimeout("poll deadline reached")
    return remaining if timeout is None else min(timeout, remaining)


class _Stream(httpcore.NetworkStream):
    def __init__(
        self, stream: httpcore.NetworkStream, secured: tuple[ssl.SSLContext, str] | None = None
    ) -> None:
        self.stream = stream
        # The TLS context and server name a connection opened early is already secured
        # with: the TLS the pool then starts is that one.
        self.secured = secured

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        result = self.stream.read(max_bytes, timeout=_remaining(timeout))
        _remaining(timeout)
        return result

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.stream.write(buffer, timeout=_remaining(timeout))
        _remaining(timeout)

    def close(self) -> None:
        self.stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        if self.secured is not None and self.secured == (ssl_context, server_hostname):
            self.secured = None
            return self
        stream = self.stream.start_tls(ssl_context, server_hostname, _remaining(timeout))
        try:
            _remaining(timeout)
        except httpcore.TimeoutException:
            stream.close()
            raise
        return _Stream(stream)

    def get_extra_info(self, info: str) -> Any:
        return self.stream.get_extra_info(info)


# How long a connection opened early waits for the request it was opened for: well
# within the time the API edge keeps an idle connection open.
EARLY_SECONDS = 30.0


class _Early:
    """A connection to one host opened on its own thread, before any request needs it:
    TCP and TLS, as the pool would open it. It sends nothing, so no credential.
    Only the thread that began it takes it: the one whose request it is for, not a
    request another thread sends meanwhile."""

    def __init__(
        self,
        backend: httpcore.NetworkBackend,
        host: str,
        port: int,
        timeout: float | None,
        tls: ssl.SSLContext,
    ) -> None:
        self.host, self.port, self.tls = host, port, tls
        self.opened = time.monotonic()
        self.owner = threading.get_ident()
        self.done = threading.Event()
        self.stream: httpcore.NetworkStream | None = None
        self._lock = threading.Lock()
        # Set once a request takes it or it is dropped: the thread's end.
        self._released = threading.Event()
        self.thread = threading.Thread(
            target=self._open, args=(backend, timeout), name="leanwarp-connect", daemon=True
        )
        self.thread.start()

    def _open(self, backend: httpcore.NetworkBackend, timeout: float | None) -> None:
        stream: httpcore.NetworkStream | None = None
        try:
            stream = backend.connect_tcp(self.host, self.port, timeout)
            # As the pool sets it before its own TLS.
            self.tls.set_alpn_protocols(["http/1.1"])
            stream = stream.start_tls(self.tls, self.host, timeout)
        except Exception:
            if stream is not None:
                stream.close()
            stream = None
        with self._lock:
            if self._released.is_set() and stream is not None:
                stream.close()
                stream = None
            self.stream = stream
            self.done.set()
        # One no request takes in time closes itself, as in a long-lived client a
        # command may end before its first request.
        if stream is not None and not self._released.wait(EARLY_SECONDS):
            self.drop()

    def take(self, timeout: float | None) -> _Stream | None:
        """The connection, waiting for it as long as the request may still connect; None
        where it failed, so the request makes its own with the time left, or has waited
        too long for a request. Still opening once that time ends, it is the request's
        connect timeout."""
        if not self.done.wait(timeout):
            self.drop()
            raise httpcore.ConnectTimeout("connection timed out")
        stream = self._release()
        if stream is None:
            return None
        if time.monotonic() - self.opened > EARLY_SECONDS:
            stream.close()
            return None
        return _Stream(stream, (self.tls, self.host))

    def drop(self) -> None:
        """Close the connection, now or as soon as it opens."""
        if (stream := self._release()) is not None:
            stream.close()

    def _release(self) -> httpcore.NetworkStream | None:
        """The connection, if it opened, now no longer this one's: one opening later is
        closed (see `_open`)."""
        with self._lock:
            stream, self.stream = self.stream, None
            self._released.set()
        return stream


class _Backend(httpcore.NetworkBackend):
    def __init__(self, backend: httpcore.NetworkBackend) -> None:
        self.backend = backend
        self._early: _Early | None = None
        self._lock = threading.Lock()

    def open_early(self, host: str, port: int, timeout: float | None, tls: ssl.SSLContext) -> None:
        """Begin a connection the next one to ``host`` and ``port`` takes (see `_Early`),
        unless one begun for it is still young enough to take."""
        with self._lock:
            previous = self._early
            if (
                previous is not None
                and (previous.host, previous.port) == (host, port)
                and time.monotonic() - previous.opened < EARLY_SECONDS / 2
            ):
                return
            self._early = _Early(self.backend, host, port, timeout, tls)
        if previous is not None:
            previous.drop()

    def drop_early(self) -> None:
        with self._lock:
            early, self._early = self._early, None
        if early is not None:
            early.drop()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        with self._lock:
            early = self._early
            if early is not None and (
                host,
                port,
                local_address,
                socket_options,
                threading.get_ident(),
            ) == (early.host, early.port, None, None, early.owner):
                self._early = None
            else:
                early = None
        if early is not None:
            try:
                taken = early.take(_remaining(timeout))
            except BaseException:
                early.drop()
                raise
            if taken is not None:
                return taken
        stream = self.backend.connect_tcp(
            host, port, _remaining(timeout), local_address, socket_options
        )
        try:
            _remaining(timeout)
        except httpcore.TimeoutException:
            stream.close()
            raise
        return _Stream(stream)


# Keep httpcore failures in the SDK's existing HTTPX exception contract.
_ERRORS = {
    httpcore.ConnectTimeout: httpx.ConnectTimeout,
    httpcore.ReadTimeout: httpx.ReadTimeout,
    httpcore.WriteTimeout: httpx.WriteTimeout,
    httpcore.PoolTimeout: httpx.PoolTimeout,
    httpcore.ConnectError: httpx.ConnectError,
    httpcore.ReadError: httpx.ReadError,
    httpcore.WriteError: httpx.WriteError,
    httpcore.ProxyError: httpx.ProxyError,
    httpcore.UnsupportedProtocol: httpx.UnsupportedProtocol,
    httpcore.LocalProtocolError: httpx.LocalProtocolError,
    httpcore.RemoteProtocolError: httpx.RemoteProtocolError,
}


@contextmanager
def _request_context(deadline: float | None) -> Iterator[None]:
    token = _deadline.set(deadline)
    try:
        yield
    except tuple(_ERRORS) as error:
        mapped = next(target for source, target in _ERRORS.items() if isinstance(error, source))
        raise mapped(str(error)) from error
    finally:
        _deadline.reset(token)


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, response: httpcore.Response, deadline: float | None) -> None:
        self.response, self.deadline = response, deadline

    def __iter__(self) -> Iterator[bytes]:
        with _request_context(self.deadline):
            yield from self.response.iter_stream()

    def close(self) -> None:
        self.response.close()


def _environment_proxy(url: httpx.URL) -> str | None:
    """Match HTTPX's environment proxy forms for this fixed API origin. A service on
    this machine is reached directly: no proxy can reach it, nor gets its key."""
    proxies = getproxies()
    proxy = proxies.get(url.scheme) or proxies.get("all")
    if url.host in LOOPBACK_HOSTS or not proxy:
        return None
    try:
        address = ipaddress.ip_address(url.host)
    except ValueError:
        address = None
    for entry in proxies.get("no", "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        if entry == "*":
            return None
        if "://" in entry:
            pattern = httpx.URL(entry)
        else:
            # An address or a range, as `::1`, `[::1]`, `10.0.0.0/8` or `fd00::/8`.
            try:
                network = ipaddress.ip_network(entry.strip("[]"), strict=False)
            except ValueError:
                # A host, or a bracketed address with a port, as `[::1]:8443`.
                prefix = "" if entry.lower() == "localhost" or entry[0] == "[" else "*"
                pattern = httpx.URL(f"all://{prefix}{entry}")
            else:
                if address is not None and address in network:
                    return None
                continue
        if pattern.scheme not in {"all", "", url.scheme}:
            continue
        if pattern.port is not None and pattern.port != url.port:
            continue
        host = pattern.host
        if not host or host == "*":
            matches = True
        elif host.startswith("*."):
            matches = url.host.endswith(host[1:])
        elif host.startswith("*"):
            matches = url.host == host[1:] or url.host.endswith("." + host[1:])
        else:
            matches = not host or url.host == host
        if matches:
            return None
    return proxy if "://" in proxy else f"http://{proxy}"


# How long an idle connection to the API is kept for the next request: an agent
# pauses between calls, and a new connection costs TCP and TLS round trips. Under
# the API edge's own 60 s idle close; a request that meets a connection closed
# meanwhile is resent like any lost one (idempotent requests only).
KEEPALIVE_SECONDS = 55.0


class DeadlineTransport(httpx.BaseTransport):
    """One origin, normal TLS/environment proxies, no private hooks; its one thread
    opens a connection early (see `open_early`).

    Deadlines are request-local even when connections are pooled. Platform DNS
    resolution and injected custom transports retain their own timeout behavior.
    """

    def __init__(
        self, origin: str, *, network_backend: httpcore.NetworkBackend | None = None
    ) -> None:
        url = httpx.URL(origin)
        options: dict[str, Any] = {
            "ssl_context": httpx.create_ssl_context(),
            "max_connections": 100,
            "max_keepalive_connections": 20,
            "keepalive_expiry": KEEPALIVE_SECONDS,
            "network_backend": _Backend(network_backend or httpcore.SyncBackend()),
        }
        self._backend: _Backend = options["network_backend"]
        self._origin = url
        self._ssl_context: ssl.SSLContext = options["ssl_context"]
        self._proxied = False
        self.pool: httpcore.ConnectionPool
        # Every proxy setting is parsed here, so a malformed one is a configuration
        # error that names no value, not an exception from the HTTP library.
        try:
            proxy_url = _environment_proxy(url)
            proxy = httpx.Proxy(proxy_url) if proxy_url else None
            if proxy is not None:
                if proxy.url.scheme not in {"http", "https"}:
                    raise ValueError("not an HTTP or HTTPS proxy")
                self.pool = httpcore.HTTPProxy(
                    proxy_url=str(proxy.url), proxy_auth=proxy.raw_auth, **options
                )
                self._proxied = True
        except (ValueError, httpx.InvalidURL) as error:
            raise ConfigurationError(
                "the proxy settings in the environment are not a valid HTTP or HTTPS proxy URL"
            ) from error
        if proxy is None:
            self.pool = httpcore.ConnectionPool(**options)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        deadline = request.extensions.get("leanwarp_deadline")
        with _request_context(deadline):
            response = self.pool.handle_request(
                httpcore.Request(
                    method=request.method,
                    url=httpcore.URL(
                        scheme=request.url.raw_scheme,
                        host=request.url.raw_host,
                        port=request.url.port,
                        target=request.url.raw_path,
                    ),
                    headers=request.headers.raw,
                    content=request.stream,
                    extensions=request.extensions,
                )
            )
        return httpx.Response(
            response.status,
            headers=response.headers,
            stream=_ResponseStream(response, deadline),
            extensions=response.extensions,
        )

    def open_early(self, timeout: float | None) -> None:
        """Begin the connection the caller's next request will need, on its own thread,
        while the caller does other work: only over HTTPS, and none through a proxy, to
        this machine, where connecting costs nothing, nor while the pool keeps one. That
        request takes it if it opened, and makes its own if it failed (see `_Early`)."""
        url = self._origin
        host = url.raw_host.decode("ascii")
        if (
            url.scheme != "https"
            or self._proxied
            or host in LOOPBACK_HOSTS
            or any(
                connection.is_idle() and not connection.has_expired()
                for connection in self.pool.connections
            )
        ):
            return
        self._backend.open_early(host, url.port or 443, timeout, self._ssl_context)

    def drop_early(self) -> None:
        """Close a connection begun early that no request took."""
        self._backend.drop_early()

    def close(self) -> None:
        self._backend.drop_early()
        self.pool.close()
