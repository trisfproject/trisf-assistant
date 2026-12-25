import asyncio
import html
import ipaddress
import re
import socket
import subprocess
import time
from urllib.parse import urljoin, urlparse

import aiohttp
import aiohttp.abc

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


async def run_command(args, timeout):
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        return 127, "", f"{args[0]} command not found"

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return 124, "", "timeout"

    return (
        process.returncode,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )


async def ping_command(update, context):
    if not await check_group(update):
        return

    if not context.args or not safe_target(context.args[0]):
        await update.message.reply_text("📘 Usage:\n/ping <host>")
        return

    target = context.args[0]
    returncode, stdout, stderr = await run_command(
        ["ping", "-c", "1", target],
        timeout=3,
    )

    if returncode != 0:
        reason = first_line(stderr or stdout, "unreachable")
        await update.message.reply_text(
            f"❌ Ping failed\n\n"
            f"target: {escape(target)}\n"
            f"reason: {escape(reason)}",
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

    if not context.args or not safe_target(context.args[0]):
        await update.message.reply_text("📘 Usage:\n/dns <domain> [record_type]")
        return

    domain = context.args[0]
    record_type = context.args[1].upper() if len(context.args) > 1 else "A"

    if record_type not in DNS_TYPES:
        await update.message.reply_text("⚠️ Supported DNS types: A, AAAA, MX, TXT, NS, CNAME")
        return

    returncode, stdout, stderr = await run_command(
        ["dig", "+short", domain, record_type],
        timeout=3,
    )

    records = [line for line in stdout.splitlines() if line.strip()]
    if returncode != 0 or not records:
        reason = first_line(stderr, "no records found")
        await update.message.reply_text(
            f"❌ DNS lookup failed\n\n"
            f"domain: {escape(domain)}\n"
            f"type: {record_type}\n"
            f"reason: {escape(reason)}",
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

    if not context.args or not safe_target(context.args[0]):
        await update.message.reply_text("📘 Usage:\n/whois <domain_or_ip>")
        return

    target = context.args[0]
    returncode, stdout, stderr = await run_command(
        ["whois", target],
        timeout=5,
    )

    lines = [
        line.strip()
        for line in stdout.splitlines()
        if line.strip()
        and not line.lstrip().startswith(("%", "#", ">>>"))
    ]

    if returncode != 0 or not lines:
        reason = first_line(stderr, "no whois data found")
        await update.message.reply_text(
            f"❌ Whois lookup failed\n\n"
            f"target: {escape(target)}\n"
            f"reason: {escape(reason)}",
            parse_mode="HTML",
        )
        return

    await update.message.reply_text(
        f"🌐 Whois result\n\n"
        f"<pre>{escape(trim_output(lines))}</pre>",
        parse_mode="HTML",
    )
