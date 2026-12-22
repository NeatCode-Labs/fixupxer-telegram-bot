"""SSRF connect-time IP pinning and network isolation tests (BOT-01)."""
import asyncio
import socket

import httpcore
import httpx
import pytest

import fixupxer_bot as bot


def _run(coro):
    return asyncio.run(coro)


def _addrinfo(ip: str, port: int = 443):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


class _FakeStream(httpcore.AsyncNetworkStream):
    """Minimal in-memory HTTP/1.1 stream capturing TLS SNI and raw HTTP bytes."""

    def __init__(self, response_bytes: bytes) -> None:
        self._buf = response_bytes
        self.written = bytearray()
        self.tls_server_hostnames: list[str | None] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self._buf:
            return b""
        chunk, self._buf = self._buf[:max_bytes], self._buf[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written.extend(buffer)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tls_server_hostnames.append(server_hostname)
        return self

    def get_extra_info(self, info: str):
        return None


class _FakeInnerBackend(httpcore.AsyncNetworkBackend):
    """Records exact TCP targets; fails specified IPs to test fallback."""

    def __init__(
        self,
        response_bytes: bytes = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nOK",
        *,
        fail_ips: set[str] | None = None,
    ) -> None:
        self._response_bytes = response_bytes
        self._fail_ips = fail_ips or set()
        self.calls: list[tuple[str, int]] = []
        self.streams: list[_FakeStream] = []

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None,
        local_address: str | None = None, socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        self.calls.append((host, port))
        if host in self._fail_ips:
            raise httpcore.ConnectError(f"Simulated connect error on {host}")
        stream = _FakeStream(self._response_bytes)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
        raise AssertionError("connect_unix_socket must never be called")

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


# ---- _is_public_ip policy (Python 3.10-3.12 consistent) ---------------------

@pytest.mark.parametrize("ip", [
    "127.0.0.1",
    "127.255.255.254",
    "0.0.0.0",
    "10.0.0.1",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",        # AWS/GCP/Azure metadata
    "100.64.0.1",             # CGNAT
    "192.0.0.1",              # IETF protocol
    "192.0.2.1",              # TEST-NET-1
    "198.18.0.1",             # Benchmarking
    "198.51.100.1",           # TEST-NET-2
    "203.0.113.1",            # TEST-NET-3
    "224.0.0.1",              # IPv4 multicast (is_global=True in Python 3.12!)
    "240.0.0.1",              # Reserved
    "255.255.255.255",        # Broadcast
    "::",
    "::1",
    "fe80::1",
    "fe80::1%eth0",
    "fec0::1",                # Deprecated site-local (RFC 3879)
    "fc00::1",
    "fd12:3456::1",
    "ff02::1",                # IPv6 multicast (is_global=True in Python 3.12!)
    "64:ff9b::127.0.0.1",     # NAT64 well-known (is_global=True in Python 3.12!)
    "64:ff9b::93.184.216.34", # NAT64 well-known rejected consistently with is_reserved
    "64:ff9b:1::1",           # NAT64 local-use
    "::ffff:127.0.0.1",       # IPv4-mapped loopback
    "::ffff:169.254.169.254", # IPv4-mapped metadata
    "::ffff:10.0.0.1",        # IPv4-mapped RFC1918
    "::ffff:224.0.0.1",       # IPv4-mapped multicast
    "2002:7f00:0001::1",      # 6to4 embedding 127.0.0.1
    "2001:db8::1",            # Documentation
    "100::1",                 # Discard-only
])
def test_non_public_ips_are_rejected(ip: str) -> None:
    assert bot._is_public_ip(ip) is False


@pytest.mark.parametrize("ip", [
    "93.184.216.34",
    "1.1.1.1",
    "2606:2800:220:1:248:1893:25c8:1946",
    "::ffff:93.184.216.34",
])
def test_public_ips_are_accepted(ip: str) -> None:
    assert bot._is_public_ip(ip) is True


# ---- Pre-flight URL & proxy roster checks -----------------------------------

@pytest.mark.parametrize("bad_url", [
    "http://localhost/p/1",
    "https://sub.localhost/p/1",
    "https://printer.local/p/1",
    "https://metadata.google.internal/computeMetadata/v1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://127.0.0.1/admin",
    "http://[::1]/admin",
    "http://[::ffff:127.0.0.1]/admin",
    "http://[64:ff9b::127.0.0.1]/admin",
    "https://93.184.216.34:8443/p/1",
    "http://93.184.216.34:6379/",
    "https://user:pass@proxy.example/p/1",
    "file:///etc/passwd",
])
def test_validate_probe_url_blocks_ssrf_and_non_standard_ports(bad_url: str) -> None:
    with pytest.raises(ValueError):
        bot._validate_probe_url(bad_url)


def test_parse_proxy_order_rejects_local_domains() -> None:
    order = bot._parse_proxy_order(
        "foo.localhost, service.local, metadata.google.internal, validproxy.example",
        bot._DEFAULT_IG_PROXIES,
        platform="instagram",
    )
    assert order == ["validproxy.example"]


# ---- Connect-time IP pinning, DNS rebinding, mixed DNS & IPv4 fallback ------

def test_positive_integration_pins_validated_ip_and_preserves_host_and_sni(
    real_async_http_handle,
) -> None:
    """Exercise full _SafeAsyncHTTPTransport -> AsyncConnectionPool -> _SafeAsyncNetworkBackend.

    Explicitly bypasses only the conftest AsyncHTTPTransport.handle_async_request block
    on this single transport instance while socket.getaddrinfo / anyio.connect_tcp /
    socket.create_connection / loop.create_connection remain independently blocked.
    """
    import types

    inner = _FakeInnerBackend(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 45\r\n\r\n"
        b'<meta property="og:image" content="https://i">'
    )
    resolved_calls: list[tuple[str, int]] = []

    def fake_resolver(host: str, port: int):
        resolved_calls.append((host, port))
        return [_addrinfo("93.184.216.34", port)]

    backend = bot._SafeAsyncNetworkBackend(inner_backend=inner, resolver=fake_resolver)
    transport = bot._SafeAsyncHTTPTransport(verify=True, network_backend=backend)
    assert transport._pool._network_backend is backend
    transport.handle_async_request = types.MethodType(
        real_async_http_handle, transport,
    )

    async def _run_req():
        async with (
            httpx.AsyncClient(
                transport=transport, follow_redirects=False, trust_env=False,
            ) as client,
            bot._probe_stream(
                client, "https://proxy.example/p/ABC/", headers={"Accept-Encoding": "identity"},
            ) as resp,
        ):
            assert resp.status_code == 200
            body = await resp.aread()
            assert b"og:image" in body

    _run(_run_req())

    assert resolved_calls == [("proxy.example", 443)]
    assert inner.calls == [("93.184.216.34", 443)]
    assert len(inner.streams) == 1
    assert inner.streams[0].tls_server_hostnames == ["proxy.example"]
    assert b"Host: proxy.example\r\n" in bytes(inner.streams[0].written)


@pytest.mark.parametrize("bad_ips", [
    ["127.0.0.1"],
    ["169.254.169.254"],
    ["10.0.0.5"],
    ["100.64.0.1"],
    ["224.0.0.1"],
    ["ff02::1"],
    ["64:ff9b::127.0.0.1"],
    ["::ffff:127.0.0.1"],
    ["93.184.216.34", "127.0.0.1"],  # mixed public + private DNS must fail closed
    [],                               # empty DNS result
])
def test_backend_rejects_non_public_and_mixed_dns_with_zero_tcp_calls(bad_ips: list[str]) -> None:
    inner = _FakeInnerBackend()
    backend = bot._SafeAsyncNetworkBackend(
        inner_backend=inner,
        resolver=lambda host, port: [_addrinfo(ip, port) for ip in bad_ips],
    )
    with pytest.raises(httpcore.ConnectError):
        _run(backend.connect_tcp("evil.example", 443, timeout=2.0))
    assert inner.calls == []


def test_dns_rebinding_second_connect_is_blocked_with_zero_tcp_on_private_ip() -> None:
    """First resolution returns public IP, second rebinds to metadata IP -> blocked before TCP."""
    answers = iter([
        [_addrinfo("93.184.216.34", 443)],
        [_addrinfo("169.254.169.254", 443)],
    ])
    inner = _FakeInnerBackend()
    backend = bot._SafeAsyncNetworkBackend(
        inner_backend=inner,
        resolver=lambda host, port: next(answers),
    )
    stream = _run(backend.connect_tcp("rebind.example", 443, timeout=2.0))
    assert inner.calls == [("93.184.216.34", 443)]
    _run(stream.aclose())

    with pytest.raises(httpcore.ConnectError, match="Blocked non-public probe IP"):
        _run(backend.connect_tcp("rebind.example", 443, timeout=2.0))
    # Private IP was never dialed.
    assert inner.calls == [("93.184.216.34", 443)]


def test_backend_falls_back_to_ipv4_when_ipv6_connect_fails() -> None:
    inner = _FakeInnerBackend(fail_ips={"2606:2800:220:1:248:1893:25c8:1946"})
    backend = bot._SafeAsyncNetworkBackend(
        inner_backend=inner,
        resolver=lambda host, port: [
            _addrinfo("2606:2800:220:1:248:1893:25c8:1946", port),
            _addrinfo("93.184.216.34", port),
        ],
    )
    stream = _run(backend.connect_tcp("dualstack.example", 443, timeout=2.0))
    assert inner.calls == [
        ("2606:2800:220:1:248:1893:25c8:1946", 443),
        ("93.184.216.34", 443),
    ]
    _run(stream.aclose())


def test_backend_blocks_non_standard_ports_and_unix_sockets() -> None:
    inner = _FakeInnerBackend()
    backend = bot._SafeAsyncNetworkBackend(
        inner_backend=inner,
        resolver=lambda host, port: [_addrinfo("93.184.216.34", port)],
    )
    with pytest.raises(httpcore.ConnectError, match="Blocked probe port"):
        _run(backend.connect_tcp("proxy.example", 6379, timeout=2.0))
    with pytest.raises(httpcore.ConnectError, match="Unix sockets"):
        _run(backend.connect_unix_socket("/var/run/docker.sock", timeout=2.0))
    assert inner.calls == []


def test_redirect_and_og_video_ssrf_never_contact_private_targets(monkeypatch) -> None:
    """Neither a 302 Location nor an HTML og:video pointing at metadata IP is ever fetched."""
    fetched: list[str] = []
    rejected_urls: list[str] = []
    orig_validate = bot._validate_probe_url

    def spy_validate(url: str):
        try:
            return orig_validate(url)
        except ValueError:
            rejected_urls.append(url)
            raise

    monkeypatch.setattr(bot, "_validate_probe_url", spy_validate)

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        if request.url.path == "/p/redir/":
            return httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        if request.url.path == "/p/vid/":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                stream=httpx.ByteStream(
                    b'<meta property="og:video" '
                    b'content="http://127.0.0.1:6379/secret.mp4">'
                ),
            )
        raise AssertionError(f"Unexpected request to {request.url}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(bot, "_probe_http_client", client)

    passed_r, _, _ = _run(bot._IG_HEALTH.probe("proxy.example", "/p/redir/"))
    passed_v, _, _ = _run(bot._IG_HEALTH.probe("proxy.example", "/p/vid/"))
    _run(client.aclose())

    assert passed_r is False
    assert passed_v is False
    assert fetched == ["https://proxy.example/p/redir/", "https://proxy.example/p/vid/"]
    assert rejected_urls == [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:6379/secret.mp4",
    ]


def test_probe_client_uses_safe_transport_and_trust_env_false() -> None:
    client = _run(bot._get_probe_http_client())
    try:
        assert client is not None
        assert isinstance(client._transport, bot._SafeAsyncHTTPTransport)
        assert isinstance(client._transport._pool._network_backend, bot._SafeAsyncNetworkBackend)
        assert client.follow_redirects is False
        assert client._trust_env is False
    finally:
        _run(client.aclose())
        bot._probe_http_client = None
