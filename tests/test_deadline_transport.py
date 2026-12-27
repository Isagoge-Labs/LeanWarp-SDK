from __future__ import annotations

import json

import httpcore
import httpx
import pytest
from leanwarp_cloud import LeanWarpCloud, LeanWarpTransportError, OperationTimeout
from leanwarp_cloud import transport as deadline_transport
from leanwarp_cloud.transport import DeadlineTransport


class HeaderStream(httpcore.NetworkStream):
    """One header byte per read, through the real HTTP/1.1 parser."""

    def __init__(self, clock):
        body = json.dumps({"operation_id": "op-1", "state": "running", "result": None}).encode()
        headers = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        self.parts = [bytes([byte]) for byte in headers] + [body]
        self.clock, self.reads, self.closed = clock, [], False

    def read(self, max_bytes, timeout=None):
        self.reads.append((self.clock[0], timeout))
        self.clock[0] += min(1, timeout) if timeout is not None else 1
        if timeout is not None and timeout <= 1:
            raise httpcore.ReadTimeout("bounded read")
        return self.parts.pop(0) if self.parts else b""

    def write(self, buffer, timeout=None):
        pass

    def close(self):
        self.closed = True


class Backend(httpcore.NetworkBackend):
    def __init__(self, stream):
        self.stream = stream

    def connect_tcp(self, *args, **kwargs):
        return self.stream


def test_trickling_headers_stop_at_poll_deadline_and_close_connection(monkeypatch):
    clock = [1000.0]
    stream = HeaderStream(clock)
    monkeypatch.setattr(deadline_transport.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        deadline_transport.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    with (
        LeanWarpCloud(
            "test",
            base_url="http://127.0.0.1",
            retries=0,
            transport=DeadlineTransport("http://127.0.0.1", network_backend=Backend(stream)),
        ) as cloud,
        pytest.raises(OperationTimeout),
    ):
        cloud.wait("op-1", timeout=20)
    assert clock[0] == pytest.approx(1020)
    assert all(start < 1020 for start, _ in stream.reads)
    assert stream.closed


def test_core_body_errors_become_transport_errors_and_close(monkeypatch):
    monkeypatch.setattr(deadline_transport, "getproxies", dict)

    class BrokenBody(HeaderStream):
        def read(self, max_bytes, timeout=None):
            if self.parts:
                self.parts = []
                return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"
            raise httpcore.ReadError("body failed")

    stream = BrokenBody([0])
    with (
        LeanWarpCloud(
            "test",
            base_url="http://127.0.0.1",
            retries=0,
            transport=DeadlineTransport("http://127.0.0.1", network_backend=Backend(stream)),
        ) as cloud,
        pytest.raises(LeanWarpTransportError),
    ):
        cloud.versions()
    assert stream.closed


def test_default_transport_preserves_https_proxy_auth_and_bypass(monkeypatch):
    monkeypatch.setattr(
        deadline_transport,
        "getproxies",
        lambda: {"https": "http://user:pass@proxy.example:8080", "no": "direct.example"},
    )
    calls = []
    monkeypatch.setattr(
        deadline_transport.httpcore, "HTTPProxy", lambda **kwargs: calls.append(kwargs)
    )
    DeadlineTransport("https://api.example")
    assert calls[0]["proxy_url"] == "http://proxy.example:8080"
    assert calls[0]["proxy_auth"] == (b"user", b"pass")
    with DeadlineTransport("https://direct.example") as direct:
        assert isinstance(direct.pool, httpcore.ConnectionPool)
    assert len(calls) == 1
    # With no proxy set, no NO_PROXY entry is read.
    monkeypatch.setattr(deadline_transport, "getproxies", lambda: {"no": "[::1],[bad]"})
    with DeadlineTransport("https://api.example") as direct:
        assert isinstance(direct.pool, httpcore.ConnectionPool)


def test_pooled_connection_uses_new_request_deadline(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(deadline_transport.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(deadline_transport, "getproxies", dict)

    class ReusableStream(HeaderStream):
        def write(self, buffer, timeout=None):
            if buffer.startswith(b"GET "):
                body = b'{"operation_id":"op-1","state":"completed"}'
                self.parts = [
                    f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                ]

        def read(self, max_bytes, timeout=None):
            clock[0] += 0.1
            return self.parts.pop(0)

        def get_extra_info(self, name):
            return False if name == "is_readable" else None

    class CountingBackend(Backend):
        count = 0

        def connect_tcp(self, *args, **kwargs):
            self.count += 1
            return super().connect_tcp(*args, **kwargs)

    backend = CountingBackend(ReusableStream(clock))
    with LeanWarpCloud(
        "test",
        base_url="http://127.0.0.1",
        retries=0,
        transport=DeadlineTransport("http://127.0.0.1", network_backend=backend),
    ) as cloud:
        assert cloud.operation("op-1", deadline=1000.5)["state"] == "completed"
        clock[0] = 1001.0
        assert cloud.operation("op-1", deadline=1006.0)["state"] == "completed"
    assert backend.count == 1


class AnsweringStream(httpcore.NetworkStream):
    """A connection that answers each request with one JSON body, and notes its TLS."""

    def __init__(self):
        self.written, self.tls, self.closed, self.pending = [], [], False, b""

    def write(self, buffer, timeout=None):
        self.written.append(bytes(buffer))
        if buffer.endswith(b"\r\n\r\n"):
            body = b'{"toolchains": []}'
            self.pending = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            self.pending += body

    def read(self, max_bytes, timeout=None):
        answer, self.pending = self.pending, b""
        return answer

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls.append((ssl_context, server_hostname))
        return self

    def get_extra_info(self, name):
        return None

    def close(self):
        self.closed = True


class EarlyBackend(httpcore.NetworkBackend):
    """Each connection a new answering stream, made after ``gate`` opens (or fails)."""

    def __init__(self, fail=0, error=httpcore.ConnectError):
        import threading

        self.streams, self.threads, self.fail, self.error = [], [], fail, error
        self.gate = threading.Event()
        self.gate.set()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        import threading

        self.threads.append((threading.current_thread().name, host, port))
        # Slow, not stopped: opens once the gate does, whatever its timeout.
        self.gate.wait()
        if self.fail:
            self.fail -= 1
            raise self.error("refused")
        self.streams.append(AnsweringStream())
        return self.streams[-1]


def early_cloud(backend, origin="https://api.example", **options):
    transport = DeadlineTransport(origin, network_backend=backend)
    cloud = LeanWarpCloud("test", base_url=origin, retries=0, transport=transport, **options)
    cloud._own_transport = transport
    return cloud, transport


def test_the_connection_opened_early_carries_the_next_request_and_its_tls(monkeypatch):
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    backend = EarlyBackend()
    cloud, transport = early_cloud(backend)
    with cloud:
        cloud._open_early()
        transport._backend._early.done.wait()
        assert backend.threads == [("leanwarp-connect", "api.example", 443)]
        # TLS is started on the early thread, as the pool would, and never again.
        assert backend.streams[0].tls == [(transport._ssl_context, "api.example")]
        assert backend.streams[0].written == []
        assert cloud.versions() == {"toolchains": []}
    assert len(backend.threads) == 1 and backend.streams[0].tls == [backend.streams[0].tls[0]]
    assert backend.streams[0].written[0].startswith(b"GET /v1/leanwarp/versions ")
    assert backend.streams[0].closed


def test_only_the_thread_that_began_an_early_connection_takes_it(monkeypatch):
    """A request another thread sends meanwhile, as the CLI's budget note does, makes its
    own connection, and leaves the early one to the request it was opened for."""
    import threading

    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    backend = EarlyBackend()
    cloud, transport = early_cloud(backend)
    with cloud:
        cloud._open_early()
        early = transport._backend._early
        early.done.wait()
        other = threading.Thread(target=cloud.versions, name="leanwarp-note")
        other.start()
        other.join(5)
        assert transport._backend._early is early and early.stream is not None
        assert [name for name, *_ in backend.threads] == ["leanwarp-connect", "leanwarp-note"]
    assert backend.streams[0].closed and backend.streams[0].written == []


def test_no_early_connection_to_this_machine_through_a_proxy_or_beside_a_kept_one(
    monkeypatch,
):
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    backend = EarlyBackend()
    for origin in ("http://127.0.0.1:8011", "http://[::1]:8011", "https://localhost"):
        local, transport = early_cloud(backend, origin)
        with local:
            local._open_early()
            assert transport._backend._early is None and backend.threads == []
    monkeypatch.setattr(deadline_transport, "getproxies", lambda: {"https": "http://proxy:8080"})
    proxied, transport = early_cloud(backend)
    with proxied:
        proxied._open_early()
        assert transport._backend._early is None and backend.threads == []
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    cloud, transport = early_cloud(backend)
    with cloud:
        cloud.versions()
        cloud._open_early()
        assert transport._backend._early is None
        assert [name for name, *_ in backend.threads] == ["MainThread"]


def test_a_failed_early_connection_leaves_the_request_its_own(monkeypatch):
    """Also one that times out while the request awaits it."""
    import threading

    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    for error, late in ((httpcore.ConnectError, False), (httpcore.ConnectTimeout, True)):
        backend = EarlyBackend(fail=1, error=error)
        cloud, _ = early_cloud(backend, timeout=5)
        with cloud:
            if late:
                backend.gate.clear()
                threading.Timer(0.1, backend.gate.set).start()
            cloud._open_early()
            assert cloud.versions() == {"toolchains": []}
        assert [name for name, *_ in backend.threads] == ["leanwarp-connect", "MainThread"]


def test_an_early_connection_still_opening_is_the_requests_connect_timeout(monkeypatch):
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    backend = EarlyBackend()
    backend.gate.clear()
    cloud, transport = early_cloud(backend, timeout=0.2)
    with cloud, pytest.raises(LeanWarpTransportError):
        cloud._open_early()
        early = transport._backend._early
        cloud.versions()
    backend.gate.set()
    early.thread.join()
    # Only the early attempt: it timed out for the request, and closed once it opened.
    assert [name for name, *_ in backend.threads] == ["leanwarp-connect"]
    assert backend.streams[0].closed and backend.streams[0].written == []


def test_closing_while_an_early_connection_opens_closes_it_once_open(monkeypatch):
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    backend = EarlyBackend()
    backend.gate.clear()
    cloud, transport = early_cloud(backend)
    cloud._open_early()
    early = transport._backend._early
    cloud.close()
    backend.gate.set()
    early.thread.join(5)
    assert not early.thread.is_alive()
    assert backend.streams[0].closed and backend.streams[0].written == []


def test_an_early_connection_no_request_takes_in_time_is_closed(monkeypatch):
    """By its own thread, or by the request that finds it too old."""
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    for by_itself in (True, False):
        monkeypatch.setattr(deadline_transport, "EARLY_SECONDS", 0.1 if by_itself else 30.0)
        backend = EarlyBackend()
        cloud, transport = early_cloud(backend)
        with cloud:
            cloud._open_early()
            early = transport._backend._early
            early.done.wait()
            if by_itself:
                early.thread.join(5)
                assert not early.thread.is_alive() and early.stream is None
            else:
                early.opened -= deadline_transport.EARLY_SECONDS + 1
            cloud.versions()
        assert [name for name, *_ in backend.threads] == ["leanwarp-connect", "MainThread"]
        assert backend.streams[0].closed and backend.streams[0].written == []


def test_an_early_connection_sends_no_credential_and_leaves_no_thread(monkeypatch):
    """A real socket to a listener on this machine, standing for a distant one: before
    any request, all it is sent is the TLS client hello, never the key; its thread ends
    once it fails, and closing the client leaves nothing behind."""
    import socket
    import threading

    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    monkeypatch.setattr(deadline_transport, "LOOPBACK_HOSTS", frozenset())
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(5)
    port = listener.getsockname()[1]
    cloud = LeanWarpCloud("secret-key", base_url=f"https://127.0.0.1:{port}", retries=0)
    cloud._open_early()
    early = cloud._own_transport._backend._early
    accepted, _ = listener.accept()
    accepted.settimeout(5)
    hello = accepted.recv(65536)
    # A TLS handshake record, and nothing of the request.
    assert hello[:1] == b"\x16" and b"secret-key" not in hello and b"HTTP" not in hello
    accepted.close()
    early.thread.join(5)
    cloud.close()
    assert not early.thread.is_alive() and early.stream is None
    assert not any(t.name == "leanwarp-connect" for t in threading.enumerate())
    listener.close()


@pytest.mark.parametrize(
    ("origin", "bypass", "direct"),
    [
        ("http://bypass.example:7777", "bypass.example:7777", True),
        ("http://bypass.example:8888", "bypass.example:7777", False),
        # This machine's own service never goes through a proxy.
        ("http://localhost:8011", "", True),
        ("http://127.0.0.1:8011", "other.example", True),
        ("http://[::1]:8011", "", True),
        ("https://api.example", "https://api.example", True),
        ("https://api.example", "http://api.example", False),
        ("https://api.example", "example", True),
        ("https://example", ".example", False),
        ("https://api.example", ".example", True),
        ("http://10.0.0.1", "10.0.0.1", True),
        ("http://[fd00::1]", "fd00::1", True),
        ("http://[fd00::1]", "[fd00::1]", True),
        ("http://[fd00::1]", "localhost,fd00::/8", True),
        ("http://[fe80::1]", "fd00::/8", False),
        ("http://10.1.2.3", "10.0.0.0/8,::/0", True),
        ("http://10.1.2.3", "::/0", False),
        ("http://[fd00::1]:8443", "[fd00::1]:8443", True),
        ("http://[fd00::1]:8444", "[fd00::1]:8443", False),
        ("https://api.example", "*", True),
        ("https://api.example", "all://*", True),
        ("https://api.example", "https://*", True),
        ("https://api.example", "http://*", False),
    ],
)
def test_environment_proxy_normalization_and_full_origin_bypass(
    monkeypatch, origin, bypass, direct
):
    monkeypatch.setattr(
        deadline_transport, "getproxies", lambda: {"all": "proxy.example:8080", "no": bypass}
    )
    assert deadline_transport._environment_proxy(httpx.URL(origin)) == (
        None if direct else "http://proxy.example:8080"
    )


# The transport reads only the deadline; test_client checks that each cleanup action sends it.
@pytest.mark.parametrize("slow_part", ["headers", "body"])
def test_cleanup_deadline_bounds_real_transport_headers_and_body(monkeypatch, slow_part):
    clock = [1000.0]

    class BodyStream(HeaderStream):
        def __init__(self, clock):
            super().__init__(clock)
            body = b'{"workspace_id":"owned-workspace","state":"stopping"}'
            self.parts = [f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()]
            self.parts += [bytes([byte]) for byte in body]

    stream = HeaderStream(clock) if slow_part == "headers" else BodyStream(clock)
    monkeypatch.setattr(deadline_transport.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(deadline_transport, "getproxies", dict)
    with (
        LeanWarpCloud(
            "test",
            base_url="http://127.0.0.1",
            retries=1,
            transport=DeadlineTransport("http://127.0.0.1", network_backend=Backend(stream)),
        ) as cloud,
        pytest.raises(LeanWarpTransportError),
    ):
        cloud.cancel("owned-id", deadline=1020.0)
    assert clock[0] == pytest.approx(1020)
    assert all(start < 1020 for start, _ in stream.reads)
    assert stream.closed


@pytest.mark.parametrize(
    "proxies",
    [
        {"https": "ftp://127.0.0.1:80"},
        {"https": "http://127.0.0.1:99999"},
        {"https": "http://127.0.0.1:port"},
        {"https": "http://127.0.0.1:8080", "no": "[bad]"},
    ],
    ids=["scheme", "port-range", "port-text", "no-proxy"],
)
def test_a_malformed_proxy_setting_is_a_configuration_error(monkeypatch, proxies):
    from leanwarp_cloud import ConfigurationError

    monkeypatch.setattr(deadline_transport, "getproxies", lambda: proxies)
    with pytest.raises(ConfigurationError, match="proxy"):
        DeadlineTransport("https://api.example")


def test_a_proxy_asking_for_credentials_is_said_once_and_never_resent(monkeypatch, capsys):
    from leanwarp_cloud import cli

    class ProxyStream(httpcore.NetworkStream):
        """A proxy that answers the tunnel's CONNECT with a 407."""

        def read(self, max_bytes, timeout=None):
            return b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n"

        def write(self, buffer, timeout=None):
            pass

        def close(self):
            pass

    class ProxyBackend(httpcore.NetworkBackend):
        def __init__(self):
            self.connects = 0

        def connect_tcp(self, *args, **kwargs):
            self.connects += 1
            return ProxyStream()

    monkeypatch.setattr(
        deadline_transport, "getproxies", lambda: {"https": "http://p.example:3128"}
    )
    backend = ProxyBackend()

    def proxied(*args, **kwargs):
        return LeanWarpCloud(
            "test",
            base_url="https://api.example",
            retries=3,
            transport=DeadlineTransport("https://api.example", network_backend=backend),
        )

    with proxied() as cloud, pytest.raises(LeanWarpTransportError) as raised:
        cloud.versions()
    assert backend.connects == 1
    assert (raised.value.code, raised.value.retryable) == ("proxy_refused", False)
    assert str(raised.value).startswith(
        "the proxy in HTTPS_PROXY or ALL_PROXY refused the connection or asked for credentials"
    )
    assert "p.example" not in str(raised.value)
    # A held submission, as every session check sends one, is not sent again without
    # its hold, and a wait does not poll through it into a poll timeout.
    resent = []
    run = {"expected_revision": 1, "payload": {"file": "A.lean"}, "idempotency_key": "k"}
    with proxied() as cloud:
        with pytest.raises(LeanWarpTransportError) as held:
            cloud._held_submission(
                lambda: cloud.run("w", "check", **run, wait_seconds=5, _retry=False),
                lambda: cloud.run("w", "check", **run),
                lambda: resent.append(True),
            )
        assert (held.value.code, backend.connects, resent) == ("proxy_refused", 2, [])
        with pytest.raises(LeanWarpTransportError) as waited:
            cloud.wait("op", timeout=30)
        assert (waited.value.code, backend.connects) == ("proxy_refused", 3)
    # The CLI says so too, not that LeanWarp could not be reached.
    monkeypatch.setattr(cli, "signed_in", lambda: False)
    monkeypatch.setattr(cli, "LeanWarpCloud", proxied)
    assert cli.main(["versions"]) == 2
    shown = json.loads(capsys.readouterr().out)
    assert (shown["error"], shown["retryable"]) == ("proxy_refused", False)
    assert shown["message"] == str(raised.value)
    assert backend.connects == 4
