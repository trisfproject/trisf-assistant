import asyncio
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Stub third-party/runtime modules so the tests need no network, DB or extra packages.
try:
    import aiohttp  # noqa: F401
    import aiohttp.abc  # noqa: F401
except ImportError:
    aiohttp = types.ModuleType("aiohttp")
    aiohttp.abc = types.ModuleType("aiohttp.abc")
    aiohttp.abc.AbstractResolver = type("AbstractResolver", (), {})
    aiohttp.ClientError = type("ClientError", (Exception,), {})
    aiohttp.ClientTimeout = lambda **kw: kw
    aiohttp.TCPConnector = lambda **kw: kw
    aiohttp.ClientSession = MagicMock()
    sys.modules["aiohttp"] = aiohttp
    sys.modules["aiohttp.abc"] = aiohttp.abc
if "app.runtime" not in sys.modules:
    try:
        import app.runtime  # noqa: F401
    except Exception:
        runtime = types.ModuleType("app.runtime")
        runtime.check_group = AsyncMock(return_value=True)
        sys.modules["app.runtime"] = runtime

from app.features import network  # noqa: E402

V4 = 2
V6 = 10


class FakeContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, _size):
        for chunk in self.chunks:
            yield chunk


class FakeResponse:
    def __init__(self, status=200, headers=None, chunks=(b"ok",), raises=None):
        self.status = status
        self.headers = headers or {}
        self.content = FakeContent(chunks)
        self.raises = raises

    async def __aenter__(self):
        if self.raises:
            raise self.raises
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, responses, calls):
        self.responses = responses
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def session_factory(responses, calls):
    return lambda **kwargs: FakeSession(responses, calls)


def resolver(mapping):
    async def fake(host, port):
        value = mapping[host]
        if isinstance(value, Exception):
            raise value
        return value

    return fake


PUBLIC = {"example.com": [(V4, "93.184.216.34")]}


class IPValidation(unittest.TestCase):
    def test_public_ips_allowed(self):
        for ip in ("93.184.216.34", "8.8.8.8", "2606:2800:220:1:248:1893:25c8:1946", "2001:4860:4860::8888"):
            self.assertFalse(network.is_blocked_ip(ip), ip)

    def test_blocked_ips(self):
        for ip in (
            "127.0.0.1", "::1", "10.0.0.1", "172.16.5.4", "192.168.1.1",
            "169.254.169.254", "169.254.1.1", "fe80::1", "fd00:ec2::254",
            "224.0.0.1", "ff02::1", "240.0.0.1", "0.0.0.0", "::",
            "100.64.0.1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
            "64:ff9b::7f00:1",
        ):
            self.assertTrue(network.is_blocked_ip(ip), ip)

    def test_blocked_hostnames(self):
        for url in (
            "http://localhost/", "http://foo.localhost/", "http://LOCALHOST./",
            "http://metadata.google.internal/", "ftp://example.com/",
            "http://user:pw@example.com/", "http://example.com:bad/",
        ):
            with self.assertRaises(network.BlockedURLError, msg=url):
                network.parse_http_url(url)

    def test_default_ports(self):
        self.assertEqual(network.parse_http_url("https://example.com/"), ("example.com", 443))
        self.assertEqual(network.parse_http_url("http://example.com/"), ("example.com", 80))


class Fetch(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, url, responses, mapping=PUBLIC, calls=None):
        calls = calls if calls is not None else []
        with patch.object(network, "resolve_host", resolver(mapping)), patch.object(
            network.aiohttp, "ClientSession", session_factory(responses, calls)
        ):
            return await network.safe_fetch(url)

    async def test_public_ipv4_and_ipv6(self):
        for addr in ([(V4, "93.184.216.34")], [(V6, "2606:2800:220:1:248:1893:25c8:1946")]):
            status, _ = await self.fetch(
                "https://example.com/", [FakeResponse()], {"example.com": addr}
            )
            self.assertEqual(status, 200)

    async def test_private_resolution_blocked(self):
        for ip in ("10.0.0.5", "127.0.0.1", "169.254.169.254", "192.168.0.1"):
            calls = []
            with self.assertRaises(network.BlockedURLError):
                await self.fetch("http://evil.test/", [FakeResponse()], {"evil.test": [(V4, ip)]}, calls)
            self.assertEqual(calls, [])

    async def test_any_blocked_address_blocks(self):
        mapping = {"mixed.test": [(V4, "93.184.216.34"), (V4, "10.0.0.1")]}
        with self.assertRaises(network.BlockedURLError):
            await self.fetch("http://mixed.test/", [FakeResponse()], mapping)

    async def test_ip_literals(self):
        with patch.object(network, "resolve_host", network.resolve_host):
            with self.assertRaises(network.BlockedURLError):
                await network.safe_fetch("http://169.254.169.254/latest/meta-data/")
            with self.assertRaises(network.BlockedURLError):
                await network.safe_fetch("http://[::1]/")
            with self.assertRaises(network.BlockedURLError):
                await network.safe_fetch("http://2130706433/")

    async def test_dns_failure(self):
        mapping = {"nope.test": OSError("secret resolver detail")}
        with self.assertRaises(network.FetchError) as ctx:
            await self.fetch("http://nope.test/", [], mapping)
        self.assertEqual(str(ctx.exception), "dns resolution failed")

    async def test_redirects_disabled_and_followed_manually(self):
        calls = []
        responses = [
            FakeResponse(302, {"location": "/next"}),
            FakeResponse(200, {"server": "x"}),
        ]
        status, _ = await self.fetch("https://example.com/", responses, calls=calls)
        self.assertEqual(status, 200)
        self.assertTrue(all(kw["allow_redirects"] is False for _, kw in calls))
        self.assertEqual(calls[1][0], "https://example.com/next")

    async def test_redirect_to_internal_blocked(self):
        mapping = dict(PUBLIC)
        mapping["internal.test"] = [(V4, "10.1.1.1")]
        for target in (
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost:8080/",
            "http://internal.test/",
            "http://[::1]/",
            "file:///etc/passwd",
        ):
            calls = []
            with self.assertRaises(network.BlockedURLError, msg=target):
                await self.fetch(
                    "https://example.com/", [FakeResponse(301, {"location": target})], mapping, calls
                )
            self.assertEqual(len(calls), 1)

    async def test_redirect_limit(self):
        hop = lambda: FakeResponse(302, {"location": "/again"})
        calls = []
        with self.assertRaises(network.FetchError) as ctx:
            await self.fetch("https://example.com/", [hop() for _ in range(6)], calls=calls)
        self.assertEqual(str(ctx.exception), "too many redirects")
        self.assertEqual(len(calls), 4)  # initial request + 3 redirects
        # exactly 3 redirects is fine
        status, _ = await self.fetch(
            "https://example.com/", [hop(), hop(), hop(), FakeResponse(200)]
        )
        self.assertEqual(status, 200)

    async def test_timeout(self):
        with self.assertRaises(network.FetchError) as ctx:
            await self.fetch("https://example.com/", [FakeResponse(raises=asyncio.TimeoutError())])
        self.assertEqual(str(ctx.exception), "request timed out")

    async def test_client_error_is_generic(self):
        err = network.aiohttp.ClientError("connect to 10.0.0.1:5432 refused")
        with self.assertRaises(network.FetchError) as ctx:
            await self.fetch("https://example.com/", [FakeResponse(raises=err)])
        self.assertEqual(str(ctx.exception), "request failed")

    async def test_timeouts_configured(self):
        seen = {}
        real = network.aiohttp.ClientTimeout
        network.aiohttp.ClientTimeout = lambda **kw: seen.update(kw) or kw
        try:
            await self.fetch("https://example.com/", [FakeResponse()])
        finally:
            network.aiohttp.ClientTimeout = real
        self.assertTrue(seen["connect"] and seen["sock_read"] and seen["total"])

    async def test_body_size_limit(self):
        big = [b"x" * 65536] * 17  # > 1 MB
        with self.assertRaises(network.FetchError) as ctx:
            await self.fetch("https://example.com/", [FakeResponse(chunks=big)])
        self.assertEqual(str(ctx.exception), "response too large")
        with self.assertRaises(network.FetchError):
            await self.fetch(
                "https://example.com/",
                [FakeResponse(headers={"content-length": str(network.MAX_BODY_BYTES + 1)})],
            )
        status, _ = await self.fetch(
            "https://example.com/", [FakeResponse(chunks=[b"x" * network.MAX_BODY_BYTES])]
        )
        self.assertEqual(status, 200)

    async def test_pinned_resolver_returns_only_validated_ips(self):
        r = network.PinnedResolver([(V4, "93.184.216.34")])
        result = await r.resolve("example.com", 443)
        self.assertEqual([x["host"] for x in result], ["93.184.216.34"])
        self.assertEqual(result[0]["hostname"], "example.com")


class Command(unittest.IsolatedAsyncioTestCase):
    async def run_cmd(self, arg, fetch=None, blocked=None):
        update = MagicMock()
        update.message.reply_text = AsyncMock()
        context = MagicMock(args=[arg])
        with patch.object(network, "check_group", AsyncMock(return_value=True)), patch.object(
            network, "safe_fetch", fetch or AsyncMock(return_value=(200, {"server": "nginx", "content-type": "text/html"}))
        ):
            await network.http_command(update, context)
        return update.message.reply_text.call_args[0][0]

    async def test_success_format(self):
        text = await self.run_cmd("example.com")
        self.assertIn("🌐 HTTP check", text)
        self.assertIn("url: https://example.com", text)
        self.assertIn("status: 200", text)
        self.assertIn("server: nginx", text)

    async def test_blocked_message_is_safe(self):
        text = await self.run_cmd("http://localhost/")
        self.assertIn("destination not allowed", text)
        text = await self.run_cmd(
            "example.com", AsyncMock(side_effect=network.BlockedURLError("destination not allowed"))
        )
        self.assertIn("destination not allowed", text)
        self.assertNotIn("10.", text)

    async def test_unexpected_error_hidden(self):
        text = await self.run_cmd("example.com", AsyncMock(side_effect=RuntimeError("db at 10.0.0.9")))
        self.assertIn("request failed", text)
        self.assertNotIn("10.0.0.9", text)

    async def test_bad_scheme_shows_usage(self):
        text = await self.run_cmd("ftp://example.com")
        self.assertIn("Usage", text)


if __name__ == "__main__":
    unittest.main()
