"""Advanced asynchronous proxy checker.

For each parsed proxy it:
  - first runs a protocol-independent TCP probe, so unreachable hosts are
    pruned in one short timeout instead of burning every protocol timeout;
  - races the relevant protocol(s) (http, socks4, socks5) with a staggered
    start and keeps the first that works, so the *real* protocol is detected
    regardless of what the user labelled it;
  - measures latency (ping) in milliseconds;
  - reads the exit IP + geo/ISP metadata via a judge endpoint;
  - classifies datacenter vs residential using the ISP "hosting" flag;
  - detects rotating proxies by comparing the exit IP across two requests
    (sampled concurrently).

No cooldown and no per-user limit — only MAX_CONCURRENCY bounds open sockets.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from enum import Enum

import aiohttp
from aiohttp_socks import ProxyConnector, ProxyType

import config
from parser import ParsedProxy

_global_check_semaphore: asyncio.Semaphore | None = None
_global_check_loop: asyncio.AbstractEventLoop | None = None


class Protocol(str, Enum):
    HTTP = "http"
    SOCKS4 = "socks4"
    SOCKS5 = "socks5"


@dataclass
class CheckResult:
    proxy: ParsedProxy
    working: bool = False
    protocol: Protocol | None = None
    latency_ms: int | None = None
    exit_ip: str | None = None
    country: str | None = None
    country_code: str | None = None
    city: str | None = None
    isp: str | None = None
    org: str | None = None
    is_datacenter: bool = False
    is_residential: bool = False
    is_rotating: bool = False
    error: str | None = None

    # ── formatting helpers ──
    @property
    def type_label(self) -> str:
        if self.is_rotating:
            return "rotating"
        if self.is_residential:
            return "residential"
        return "datacenter"

    def as_line(self) -> str:
        """The proxy string, prefixed with its detected scheme."""
        p = self.proxy
        scheme = self.protocol.value if self.protocol else "http"
        if p.username and p.password:
            return f"{scheme}://{p.username}:{p.password}@{p.host}:{p.port}"
        return f"{scheme}://{p.host}:{p.port}"

    def as_input_line(self) -> str:
        """The proxy exactly as supplied, including credentials."""
        return self.proxy.input_line


def _connector_for(proto: Protocol, p: ParsedProxy) -> aiohttp.BaseConnector:
    if proto is Protocol.HTTP:
        # http proxy handled via session request(proxy=...), not a connector
        raise ValueError("http uses request-level proxy")
    ptype = ProxyType.SOCKS5 if proto is Protocol.SOCKS5 else ProxyType.SOCKS4
    return ProxyConnector(
        proxy_type=ptype,
        host=p.host,
        port=p.port,
        username=p.username,
        password=p.password,
        rdns=True,
    )


def _protocols_to_try(p: ParsedProxy) -> list[Protocol]:
    """Order attempts by the user's hint, then fall back to the rest."""
    order = [Protocol.HTTP, Protocol.SOCKS5, Protocol.SOCKS4]
    if p.scheme_hint == "socks5":
        order = [Protocol.SOCKS5, Protocol.SOCKS4, Protocol.HTTP]
    elif p.scheme_hint == "socks4":
        order = [Protocol.SOCKS4, Protocol.SOCKS5, Protocol.HTTP]
    elif p.scheme_hint == "http":
        order = [Protocol.HTTP, Protocol.SOCKS5, Protocol.SOCKS4]
    return order


def _global_check_limit() -> asyncio.Semaphore:
    """Return the one process-wide socket budget shared by every user batch."""
    global _global_check_loop, _global_check_semaphore
    loop = asyncio.get_running_loop()
    if _global_check_semaphore is None or _global_check_loop is not loop:
        _global_check_loop = loop
        _global_check_semaphore = asyncio.Semaphore(config.MAX_CONCURRENCY)
    return _global_check_semaphore


def _request_timeout(total: int | None = None) -> aiohttp.ClientTimeout:
    """Build a bounded timeout that fails stalled handshakes and reads quickly."""
    total = max(1, total or config.CHECK_TIMEOUT)
    connect = min(config.CONNECT_TIMEOUT, total)
    read = min(config.READ_TIMEOUT, total)
    return aiohttp.ClientTimeout(
        total=total,
        connect=connect,
        sock_connect=connect,
        sock_read=read,
    )


async def _fetch_judge(
    session: aiohttp.ClientSession,
    url: str,
    proto: Protocol,
    p: ParsedProxy,
    *,
    timeout_total: int | None = None,
):
    """Perform one request through the proxy; return (status, json_or_text)."""
    timeout = _request_timeout(timeout_total)
    if proto is Protocol.HTTP:
        proxy_url = f"http://{p.host}:{p.port}"
        auth = None
        if p.username and p.password:
            auth = aiohttp.BasicAuth(p.username, p.password)
        async with session.get(url, proxy=proxy_url, proxy_auth=auth, timeout=timeout) as r:
            body = await r.text()
            return r.status, body
    else:
        connector = _connector_for(proto, p)
        async with aiohttp.ClientSession(connector=connector) as s:
            async with s.get(url, timeout=timeout) as r:
                body = await r.text()
                return r.status, body


def _parse_ipapi(body: str) -> dict:
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return {}
    if isinstance(data, dict) and data.get("status") == "success":
        return data
    # httpbin style {"origin": "1.2.3.4"}
    if isinstance(data, dict) and data.get("origin"):
        return {"query": data["origin"].split(",")[0].strip()}
    if isinstance(data, dict) and data.get("ip"):
        return {"query": data["ip"]}
    return {}


async def _detect_rotating(session: aiohttp.ClientSession, proto: Protocol, p: ParsedProxy) -> bool:
    """Sample the SAME IP-echo endpoint twice; a changed exit IP => rotating.

    Both samples come from one endpoint (ROTATE_ECHO_URL) so we never mistake
    two judges that report the address differently (e.g. ip-api vs ipify, or an
    IPv4/IPv6 split) for real rotation. Rotation is only reported when both
    probes return a valid IP and those IPs actually differ; any failure,
    non-200, or missing IP is treated as "not rotating" so a flaky second
    request can't produce a false positive.

    The two samples are requested concurrently: they are independent probes and
    this halves the wall-clock cost on slow proxies.
    """

    async def sample() -> str | None:
        status, body = await _fetch_judge(
            session,
            config.ROTATE_ECHO_URL,
            proto,
            p,
            timeout_total=config.ROTATION_TIMEOUT,
        )
        if status != 200:
            return None
        return _parse_ipapi(body).get("query") or None

    samples = await asyncio.gather(sample(), sample(), return_exceptions=True)
    if any(isinstance(item, BaseException) or not item for item in samples):
        return False
    return samples[0] != samples[1]


async def _tcp_probe(p: ParsedProxy) -> bool:
    """Cheap, protocol-independent reachability test for host:port."""
    writer = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(p.host, p.port),
            timeout=config.PROBE_TIMEOUT,
        )
        return True
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001 - cleanup must never raise
                pass


class _JudgeStatusError(Exception):
    """The proxy connected but the judge endpoint returned a non-200 status."""


async def _attempt_protocol(
    session: aiohttp.ClientSession, p: ParsedProxy, proto: Protocol
) -> tuple[Protocol, int, str]:
    """One protocol attempt; raises on failure, returns (proto, latency, body)."""
    start = time.perf_counter()
    status, body = await _fetch_judge(session, config.JUDGE_URLS[0], proto, p)
    latency = int((time.perf_counter() - start) * 1000)
    if status != 200:
        raise _JudgeStatusError(f"HTTP {status}")
    return proto, latency, body


async def _race_protocols(
    session: aiohttp.ClientSession, p: ParsedProxy
) -> tuple[tuple[Protocol, int, str] | None, str | None]:
    """Detect the real protocol by racing attempts with staggered starts.

    The first protocol starts immediately. When it fails, the next one starts
    right away; if it is still pending after PROTOCOL_STAGGER seconds, the next
    one starts in parallel anyway. The first successful attempt wins and the
    rest are cancelled, which makes dead-but-reachable proxies fail in roughly
    one full timeout instead of three sequential ones.
    """
    protocols = _protocols_to_try(p)
    tasks: dict[asyncio.Task, Protocol] = {}
    next_index = 0
    launch_next = True
    last_error: str | None = None

    try:
        while True:
            if launch_next and next_index < len(protocols):
                proto = protocols[next_index]
                task = asyncio.create_task(_attempt_protocol(session, p, proto))
                tasks[task] = proto
                next_index += 1
                launch_next = False
            if not tasks:
                break
            timeout = (
                config.PROTOCOL_STAGGER
                if next_index < len(protocols)
                else None
            )
            done, _pending = await asyncio.wait(
                set(tasks),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                launch_next = True
                continue
            for task in done:
                tasks.pop(task, None)
                error = task.exception()
                if error is None:
                    return task.result(), None
                if isinstance(error, _JudgeStatusError):
                    last_error = str(error)
                elif isinstance(error, (asyncio.TimeoutError, TimeoutError)):
                    last_error = "timeout"
                else:
                    last_error = type(error).__name__
            launch_next = True
        return None, last_error or "unreachable"
    finally:
        pending = set(tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def check_one(session: aiohttp.ClientSession, p: ParsedProxy) -> CheckResult:
    result = CheckResult(proxy=p)

    if config.TCP_PROBE_ENABLED and not await _tcp_probe(p):
        result.error = "connect failed"
        return result

    outcome, error = await _race_protocols(session, p)
    if outcome is None:
        result.error = error
        return result

    proto, latency, body = outcome
    info = _parse_ipapi(body)
    result.working = True
    result.protocol = proto
    result.latency_ms = latency
    result.exit_ip = info.get("query")
    result.country = info.get("country")
    result.country_code = info.get("countryCode")
    result.city = info.get("city")
    result.isp = info.get("isp")
    result.org = info.get("org")
    hosting = info.get("hosting")
    if hosting is True:
        result.is_datacenter = True
    elif hosting is False:
        result.is_residential = True
    else:
        # No hosting info (e.g. httpbin fallback) — infer from ISP keywords.
        blob = f"{info.get('isp','')} {info.get('org','')} {info.get('as','')}".lower()
        dc_kw = ("hosting", "cloud", "server", "data center", "datacenter", "vps",
                 "digitalocean", "amazon", "google", "ovh", "hetzner", "linode",
                 "leaseweb", "colo", "m247", "choopa", "vultr")
        result.is_datacenter = any(k in blob for k in dc_kw)
        result.is_residential = not result.is_datacenter and bool(result.exit_ip)

    result.is_rotating = await _detect_rotating(session, proto, p)
    return result


async def check_all(
    proxies: list[ParsedProxy],
    progress_cb=None,
    cancel_event: asyncio.Event | None = None,
) -> list[CheckResult]:
    """Check a batch without letting it monopolise the shared socket budget.

    Pass ``cancel_event`` to stop early: in-flight checks are cancelled and the
    partial results collected so far are returned.
    """
    batch_limit = min(config.BATCH_CONCURRENCY, config.MAX_CONCURRENCY)
    global_sem = _global_check_limit()
    total = len(proxies)
    results: list[CheckResult] = []
    pending = iter(proxies)
    interval = max(0.5, config.PROGRESS_INTERVAL)

    async def report():
        # Telegram latency must never hold up checking workers. Only this task
        # edits progress, so updates cannot race or build an unbounded queue.
        while True:
            await asyncio.sleep(interval)
            if progress_cb:
                try:
                    await progress_cb(len(results), total)
                except Exception:
                    pass

    connector = aiohttp.TCPConnector(
        limit=batch_limit, ssl=False, ttl_dns_cache=300,
        enable_cleanup_closed=True,
    )
    async with aiohttp.ClientSession(connector=connector) as session:
        async def worker():
            for px in pending:
                if cancel_event is not None and cancel_event.is_set():
                    break
                async with global_sem:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    res = await check_one(session, px)
                results.append(res)
                record = getattr(progress_cb, "record", None)
                if record:
                    record(res)
                # Also yield for immediately failing/cached checks.
                await asyncio.sleep(0)

        workers = [asyncio.create_task(worker())
                   for _ in range(min(batch_limit, total))]
        watcher = None
        if cancel_event is not None:
            async def stop_on_cancel():
                await cancel_event.wait()
                for task in workers:
                    task.cancel()

            watcher = asyncio.create_task(stop_on_cancel())
        reporter = asyncio.create_task(report())
        try:
            await asyncio.gather(*workers, return_exceptions=True)
        finally:
            for task in workers:
                task.cancel()
            reporter.cancel()
            if watcher is not None:
                watcher.cancel()
            cleanup = [*workers, reporter]
            if watcher is not None:
                cleanup.append(watcher)
            await asyncio.gather(*cleanup, return_exceptions=True)
        if progress_cb:
            try:
                await progress_cb(len(results), total)
            except Exception:
                pass
    return results


# ── result grouping / ranking ──

def group_and_rank(results: list[CheckResult], top_n: int | None = None):
    """Return dict of category -> latency-sorted working proxies."""
    top_n = top_n or config.TOP_N
    working = [r for r in results if r.working]
    working.sort(key=lambda r: r.latency_ms if r.latency_ms is not None else 10**9)

    groups = {
        "socks5": [r for r in working if r.protocol is Protocol.SOCKS5],
        "socks4": [r for r in working if r.protocol is Protocol.SOCKS4],
        "http": [r for r in working if r.protocol is Protocol.HTTP],
        "residential": [r for r in working if r.is_residential],
        "datacenter": [r for r in working if r.is_datacenter and not r.is_residential],
        "rotating": [r for r in working if r.is_rotating],
    }
    return groups, working
