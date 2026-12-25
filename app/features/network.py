import asyncio
import html
import ipaddress
import re
import socket
import subprocess
import threading
import time
from collections import deque
from urllib.parse import urljoin, urlparse

import aiohttp
import aiohttp.abc

from app.permissions import is_superuser
from app.runtime import check_group


DNS_TYPES = {"A", "AAAA", "MX", "TXT", "NS", "CNAME"}
MAX_LINES = 20
MAX_CHARS = 3000
MAX_REDIRECTS = 3
MAX_BODY_BYTES = 1024 * 1024
CONNECT_TIMEOUT = 3
READ_TIMEOUT = 3
TOTAL_TIMEOUT = 8
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
BLOCKED_HOSTNAMES = {"localhost", "metadata", "metadata.google.internal"}
NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
class BlockedURLError(Exception):
    pass
class FetchError(Exception):
    pass
def is_blocked_ip(value):
    ip = ipaddress.ip_address(value)
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in NAT64_PREFIX:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )
def is_blocked_hostname(host):
    host = host.lower().rstrip(".")
    return host in BLOCKED_HOSTNAMES or host.endswith(".localhost")
def parse_http_url(url):
    try:
        parsed = urlparse(url)
        port = parsed.port
        host = parsed.hostname
    except ValueError:
        raise BlockedURLError("invalid url")
    if parsed.scheme not in ("http", "https") or not host:
        raise BlockedURLError("invalid url")
    if parsed.username is not None or parsed.password is not None:
        raise BlockedURLError("invalid url")
    if is_blocked_hostname(host):
        raise BlockedURLError("destination not allowed")
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return host, port
async def resolve_host(host, port):
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [(info[0], info[4][0]) for info in infos]
async def resolve_public_addresses(host, port):
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    try:
        if literal is not None:
            family = socket.AF_INET6 if literal.version == 6 else socket.AF_INET
            addresses = [(family, str(literal))]
        else:
            addresses = await resolve_host(host, port)
    except (OSError, UnicodeError):
        raise FetchError("dns resolution failed")
    if not addresses:
        raise FetchError("dns resolution failed")
    for _family, address in addresses:
        try:
            blocked = is_blocked_ip(address.split("%", 1)[0])
        except ValueError:
            raise BlockedURLError("destination not allowed")
        if blocked:
            raise BlockedURLError("destination not allowed")
    return addresses
class PinnedResolver(aiohttp.abc.AbstractResolver):
    """Always returns the already validated addresses, so the connection
    cannot be redirected by a second (rebinding) DNS answer."""
    def __init__(self, addresses):
        self.addresses = addresses
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": fam,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for fam, address in self.addresses
        ]
    async def close(self):
        return None
async def read_limited(response):
    length = response.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise FetchError("response too large")
    total = 0
    async for chunk in response.content.iter_chunked(65536):
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise FetchError("response too large")
async def safe_fetch(url):
    """Fetch url with SSRF protections. Returns (status, headers)."""
    timeout = aiohttp.ClientTimeout(
        total=TOTAL_TIMEOUT,
        connect=CONNECT_TIMEOUT,
        sock_read=READ_TIMEOUT,
    )
    for hop in range(MAX_REDIRECTS + 1):
        try:
            host, port = parse_http_url(url)
        except BlockedURLError:
            if hop == 0:
                raise
            raise BlockedURLError("destination not allowed")
        addresses = await resolve_public_addresses(host, port)
        connector = aiohttp.TCPConnector(resolver=PinnedResolver(addresses))
        try:
            async with aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                trust_env=False,
            ) as session:
                async with session.get(url, allow_redirects=False) as response:
                    status = response.status
                    headers = response.headers
                    if status in REDIRECT_STATUSES:
                        location = headers.get("location")
                        if not location:
                            return status, headers
                        url = urljoin(url, location)
                        continue
                    await read_limited(response)
                    return status, headers
        except asyncio.TimeoutError:
            raise FetchError("request timed out")
        except aiohttp.ClientError:
            raise FetchError("request failed")
    raise FetchError("too many redirects")


def safe_target(value):
    return bool(value and not value.startswith("-"))


def trim_output(lines):
    text = "\n".join(lines[:MAX_LINES]).strip()
    if len(text) > MAX_CHARS:
        return text[:MAX_CHARS] + "\n..."

    return text


def escape(value):
    return html.escape(str(value))


def first_line(value, fallback):
    text = (value or fallback).strip()
    if not text:
        return fallback

    return text.splitlines()[0]


# --- /ping, /dns, /whois -------------------------------------------------
# Controlled resolver for /dns lookups by non-superusers, so the bot's own
# (possibly internal) DNS view is not exposed. Superusers use the system
# resolver for troubleshooting.
DNS_RESOLVER = "1.1.1.1"
MAX_OUTPUT_BYTES = 64 * 1024
HOSTNAME_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
METADATA_HOSTNAMES = {"metadata", "metadata.google.internal"}
METADATA_ADDRESSES = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("fd00:ec2::254"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("168.63.129.16"),
}


class TargetError(Exception):
    pass


class NotAllowedError(Exception):
    pass


def unwrap_ip(ip):
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in NAT64_PREFIX:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def parse_target(value):
    """Return ("ip", normalized) or ("host", ascii hostname); raise TargetError.

    Anything that is not a plain hostname or IP literal is rejected, so a
    value can never look like a command option (leading - or +) or a dig
    server (@).
    """
    if not value or len(value) > 255 or "%" in value:
        raise TargetError("invalid target")
    try:
        return "ip", str(ipaddress.ip_address(value))
    except ValueError:
        pass
    try:
        host = value.encode("idna").decode("ascii")
    except UnicodeError:
        raise TargetError("invalid target")
    host = host.rstrip(".").lower()
    labels = host.split(".")
    if not host or len(host) > 253:
        raise TargetError("invalid target")
    if not all(HOSTNAME_LABEL_RE.match(label) for label in labels):
        raise TargetError("invalid target")
    if labels[-1].isdigit():
        # Numeric shorthand such as 127.1 or 2130706433 is not a hostname.
        raise TargetError("invalid target")
    return "host", host


def check_hostname(host, privileged):
    if host in METADATA_HOSTNAMES:
        raise NotAllowedError
    if (host == "localhost" or host.endswith(".localhost")) and not privileged:
        raise NotAllowedError


def check_address(value, privileged):
    ip = unwrap_ip(ipaddress.ip_address(value.split("%", 1)[0]))
    if ip in METADATA_ADDRESSES:
        raise NotAllowedError
    if is_blocked_ip(str(ip)) and not privileged:
        raise NotAllowedError


def failure_reason(returncode, default):
    if returncode == 127:
        return "tool unavailable"
    if returncode == 124:
        return "timed out"
    return default


async def read_stream_limited(stream, limit, process):
    data = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        room = limit - len(data)
        data += chunk[:room]
        if len(chunk) > room:
            truncated = True
            process.kill()
            break
    return bytes(data), truncated


async def run_command(args, timeout):
    """Run args without a shell. Returns (returncode, stdout, stderr).

    Output is capped at MAX_OUTPUT_BYTES per stream and the process is killed
    on timeout, on overflow or on cancellation. Callers must not show stderr
    to users.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return 127, "", ""
    try:
        (out, truncated), (err, _) = await asyncio.wait_for(
            asyncio.gather(
                read_stream_limited(process.stdout, MAX_OUTPUT_BYTES, process),
                read_stream_limited(process.stderr, MAX_OUTPUT_BYTES, process),
            ),
            timeout,
        )
        await asyncio.wait_for(process.wait(), 2)
    except asyncio.TimeoutError:
        return 124, "", ""
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    returncode = 0 if truncated else process.returncode
    return returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def resolve_for_probe(host, privileged):
    """Resolve once and validate every address; the caller connects to the
    returned IP, not to the name, so a second DNS answer cannot redirect it."""
    try:
        addresses = await asyncio.wait_for(resolve_host(host, 0), 4)
    except (OSError, UnicodeError, asyncio.TimeoutError):
        raise TargetError("unknown host")
    if not addresses:
        raise TargetError("unknown host")
    for _family, address in addresses:
        check_address(address, privileged)
    return addresses[0][1].split("%", 1)[0]


class SlidingWindowLimiter:
    """In-memory per-key limiter with several sliding windows.

    try_acquire() checks every window and records the request in one step
    with no await in between, so concurrent handlers cannot exceed a limit.
    Rejected calls are not recorded. Entries older than the longest window
    are dropped, and idle keys are removed by a periodic sweep.
    """

    def __init__(self, limits, clock=time.monotonic, sweep_interval=60):
        self.limits = tuple(sorted(limits))  # ((window_seconds, max_requests), ...)
        self.horizon = max(window for window, _ in self.limits)
        self.clock = clock
        self.sweep_interval = sweep_interval
        self._hits = {}
        self._last_sweep = clock()
        self._lock = threading.Lock()

    def _prune(self, stamps, now):
        while stamps and now - stamps[0] >= self.horizon:
            stamps.popleft()

    def sweep(self, now=None):
        now = self.clock() if now is None else now
        for key in list(self._hits):
            stamps = self._hits[key]
            self._prune(stamps, now)
            if not stamps:
                del self._hits[key]
        self._last_sweep = now

    def try_acquire(self, key):
        """Returns 0 if the request is allowed and recorded, otherwise the
        number of seconds to wait."""
        with self._lock:
            now = self.clock()
            if now - self._last_sweep >= self.sweep_interval:
                self.sweep(now)
            stamps = self._hits.get(key)
            if stamps is None:
                stamps = deque()
            self._prune(stamps, now)
            wait = 0.0
            for window, maximum in self.limits:
                recent = [t for t in stamps if now - t < window]
                if len(recent) >= maximum:
                    wait = max(wait, recent[-maximum] + window - now)
            if wait > 0:
                if not stamps:
                    self._hits.pop(key, None)
                return max(1, int(wait) + (1 if wait % 1 else 0))
            stamps.append(now)
            self._hits[key] = stamps
            return 0


# Applies to /ping, /dns and /whois together, per Telegram user. Superusers
# are limited as well.
NETWORK_RATE_LIMITS = ((60, 5), (600, 20))
network_limiter = SlidingWindowLimiter(NETWORK_RATE_LIMITS)


async def enforce_rate_limit(update):
    """Call after input and authorization checks, before any DNS or process.
    Returns False (after replying) when the user is over the limit."""
    wait = network_limiter.try_acquire(update.effective_user.id)
    if wait:
        await update.message.reply_text(
            f"⏳ Too many requests. Try again in {wait}s."
        )
        return False
    return True


async def ping_command(update, context):
    if not await check_group(update):
        return
    if len(context.args) != 1:
        await update.message.reply_text("📘 Usage:\n/ping <host>")
        return
    privileged = is_superuser(update.effective_user.id)
    try:
        kind, target = parse_target(context.args[0])
    except TargetError:
        await update.message.reply_text(
            "⚠ Invalid target. Use a hostname or IP address.\n\n📘 Usage:\n/ping <host>"
        )
        return
    try:
        if kind == "ip":
            check_address(target, privileged)
        else:
            check_hostname(target, privileged)
        if not await enforce_rate_limit(update):
            return
        if kind == "ip":
            destination = target
        else:
            destination = await resolve_for_probe(target, privileged)
        returncode, stdout, _stderr = await run_command(
            ["ping", "-c", "1", "-W", "2", destination],
            timeout=5,
        )
        failure = None if returncode == 0 else failure_reason(returncode, "unreachable")
    except NotAllowedError:
        returncode, stdout, failure = 1, "", "destination not allowed"
    except TargetError as exc:
        returncode, stdout, failure = 1, "", str(exc)
    if failure:
        await update.message.reply_text(
            f"❌ Ping failed\n\n"
            f"target: {escape(target)}\n"
            f"reason: {failure}",
            parse_mode="HTML",
        )
        return
    match = re.search(r"time[=<]([0-9.]+)\s*ms", stdout)
    latency = f"{match.group(1)} ms" if match else "unknown"
    await update.message.reply_text(
        f"📡 Ping result\n\n"
        f"target: {escape(target)}\n"
        f"latency: {escape(latency)}\n"
        f"status: reachable",
        parse_mode="HTML",
    )


async def dns_command(update, context):
    if not await check_group(update):
        return
    if not context.args:
        await update.message.reply_text("📘 Usage:\n/dns <domain> [record_type]")
        return
    record_type = context.args[1].upper() if len(context.args) > 1 else "A"
    if len(context.args) > 2 or record_type not in DNS_TYPES:
        await update.message.reply_text("⚠ Supported DNS types: A, AAAA, MX, TXT, NS, CNAME")
        return
    privileged = is_superuser(update.effective_user.id)
    try:
        kind, domain = parse_target(context.args[0])
        if kind != "host":
            raise TargetError("invalid target")
    except TargetError:
        await update.message.reply_text(
            "⚠ Invalid domain.\n\n📘 Usage:\n/dns <domain> [record_type]"
        )
        return
    try:
        check_hostname(domain, privileged)
    except NotAllowedError:
        failure, records = "destination not allowed", []
    else:
        if not await enforce_rate_limit(update):
            return
        # Fixed dig options and no user-controlled server or flags.
        command = ["dig", "+short", "+time=2", "+tries=1"]
        if not privileged:
            command.append(f"@{DNS_RESOLVER}")
        command += [domain, record_type]
        returncode, stdout, _stderr = await run_command(command, timeout=6)
        records = [
            line.strip()
            for line in stdout.splitlines()
            if line.strip() and not line.startswith(";")
        ]
        failure = None
        if returncode != 0 or not records:
            failure = failure_reason(returncode, "no records found")
    if failure:
        await update.message.reply_text(
            f"❌ DNS lookup failed\n\n"
            f"domain: {escape(domain)}\n"
            f"type: {record_type}\n"
            f"reason: {failure}",
            parse_mode="HTML",
        )
        return
    await update.message.reply_text(
        f"🌐 DNS lookup\n\n"
        f"domain: {escape(domain)}\n"
        f"type: {record_type}\n\n"
        f"<pre>{escape(trim_output(records))}</pre>",
        parse_mode="HTML",
    )


async def http_command(update, context):
    if not await check_group(update):
        return

    if not context.args or not safe_target(context.args[0]):
        await update.message.reply_text("📘 Usage:\n/http <url>")
        return

    url = context.args[0]
    if "://" not in url:
        url = f"https://{url}"
    start = time.monotonic()
    try:
        parse_http_url(url)
        status, headers = await safe_fetch(url)
        latency = int((time.monotonic() - start) * 1000)
        server = headers.get("server", "none")
        content_type = headers.get("content-type", "none")
        await update.message.reply_text(
            f"🌐 HTTP check\n\n"
            f"url: {escape(url)}\n"
            f"status: {status}\n"
            f"latency: {latency} ms\n"
            f"server: {escape(server)}\n"
            f"content-type: {escape(content_type)}",
            parse_mode="HTML",
        )
    except BlockedURLError as exc:
        if str(exc) == "invalid url":
            await update.message.reply_text("📘 Usage:\n/http <url>")
            return
        await update.message.reply_text(
            "❌ HTTP check failed\n\n"
            "reason: destination not allowed",
        )
    except FetchError as exc:
        await update.message.reply_text(
            f"❌ HTTP check failed\n\n"
            f"reason: {escape(exc)}",
            parse_mode="HTML",
        )
    except Exception:
        await update.message.reply_text(
            "❌ HTTP check failed\n\n"
            "reason: request failed",
        )
async def whois_command(update, context):
    if not await check_group(update):
        return
    if len(context.args) != 1:
        await update.message.reply_text("📘 Usage:\n/whois <domain_or_ip>")
        return
    privileged = is_superuser(update.effective_user.id)
    try:
        kind, target = parse_target(context.args[0])
    except TargetError:
        await update.message.reply_text(
            "⚠ Invalid target. Use a domain name or IP address.\n\n"
            "📘 Usage:\n/whois <domain_or_ip>"
        )
        return
    # whois only queries registry servers and never connects to the target,
    # so hostnames are not resolved (unregistered domains stay lookup-able).
    try:
        if kind == "ip":
            check_address(target, privileged)
        else:
            check_hostname(target, privileged)
    except NotAllowedError:
        lines, failure = [], "destination not allowed"
    else:
        if not await enforce_rate_limit(update):
            return
        returncode, stdout, _stderr = await run_command(["whois", target], timeout=8)
        lines = [
            line.strip()
            for line in stdout.splitlines()
            if line.strip()
            and not line.lstrip().startswith(("%", "#", ">>>"))
        ]
        failure = None
        if returncode != 0 or not lines:
            failure = failure_reason(returncode, "no whois data found")
    if failure:
        await update.message.reply_text(
            f"❌ Whois lookup failed\n\n"
            f"target: {escape(target)}\n"
            f"reason: {failure}",
            parse_mode="HTML",
        )
        return
    await update.message.reply_text(
        f"🌐 Whois result\n\n"
        f"<pre>{escape(trim_output(lines))}</pre>",
        parse_mode="HTML",
    )
