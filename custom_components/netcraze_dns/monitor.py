"""Select a working address, stage the change, verify DNS and roll back on failure."""

import asyncio
import re
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from typing import NamedTuple

import aiohttp
import dns.asyncquery
import dns.exception
import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype

from .router import Router, RouterError, address, name, router_address, router_session

DOH = ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query")
NETWORK_ERRORS = (
    OSError,
    TimeoutError,
    aiohttp.ClientError,
    dns.exception.DNSException,
    ValueError,
)


def items(text):
    return (
        list(dict.fromkeys(re.split(r"[\s,]+", text.strip()))) if text.strip() else []
    )


def validate(c):
    router = router_address(c["router"])
    host = name(c["hostname"])
    if not 1 <= c.get("max_active", 1) <= 32:
        raise ValueError
    if not 0 <= c.get("port", 0) <= 65535:
        raise ValueError
    if c["scheme"] not in ("http", "https"):
        raise ValueError
    for path in (c["path"], c.get("asset", "")):
        if path and (
            not path.startswith("/")
            or path.startswith("//")
            or re.search(r"[\s\\#]", path)
        ):
            raise ValueError
    ips = items(c.get("candidates", ""))
    conflicts = items(c.get("avoid", ""))
    if len(ips) > 32 or len(conflicts) > 32 or (not c["discover"] and not ips):
        raise ValueError
    for ip in ips:
        if address(ip, local=True) == router:
            raise ValueError
    for item in conflicts:
        try:
            IPv4Network(item)
        except ValueError:
            if name(item) == host:
                raise ValueError from None
    if c["discover"] and host.endswith((".local", ".lan", ".internal", ".home.arpa")):
        raise ValueError


async def router_dns(router, host):
    query = dns.message.make_query(name(host) + ".", "A")
    reply = await dns.asyncquery.udp(query, router, timeout=4)
    if reply.flags & dns.flags.TC:
        reply = await dns.asyncquery.tcp(query, router, timeout=4)
    if reply.rcode() == dns.rcode.NXDOMAIN:
        return set()
    if reply.rcode() != dns.rcode.NOERROR:
        raise RouterError
    return {
        item.address
        for rr in reply.answer
        if rr.rdtype == dns.rdatatype.A
        for item in rr
    }


class Discovery(NamedTuple):
    ips: list[str]
    complete: bool


async def discover(session, host):
    """A partial answer can supply alternatives but cannot prove an IP is gone."""

    async def fetch(url):
        result = []
        try:
            async with session.get(
                url,
                params={"name": host, "type": "A"},
                headers={"Accept": "application/dns-json"},
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    return Discovery([], False)
                body = await resp.json(content_type=None)
                if (
                    not isinstance(body, dict)
                    or type(body.get("Status")) is not int
                    or body["Status"] != 0
                ):
                    return Discovery([], False)
                complete = body.get("TC", False) is False
                for item in body.get("Answer", []):
                    if type(item["type"]) is not int or not isinstance(
                        item["data"], str
                    ):
                        complete = False
                    elif item["type"] == 1:
                        try:
                            result.append(address(item["data"]))
                        except ValueError:
                            complete = False
        except (*NETWORK_ERRORS, KeyError, TypeError, AttributeError):
            return Discovery([], False)
        return Discovery(result, bool(result) and complete)

    answers = await asyncio.gather(*(fetch(url) for url in DOH))
    ips = list(dict.fromkeys(ip for answer in answers for ip in answer.ips))
    return Discovery(ips[:16], len(ips) <= 16 and all(a.complete for a in answers))


@dataclass(frozen=True)
class Probe:
    stage: str = "page"
    reason: str = "ok"
    http_status: int | None = None

    def __bool__(self):
        return self.reason == "ok"


class ExclusionError(RouterError):
    """An excluded hostname could not be checked."""


async def probe(session, c, ip):
    """Connect to the candidate itself. Host and TLS identity stay on the hostname."""
    host = name(c["hostname"])
    scheme = c["scheme"]
    port = c.get("port", 0) or (443 if scheme == "https" else 80)
    authority = host if port == (443 if scheme == "https" else 80) else f"{host}:{port}"
    for stage, path, marker in (
        ("page", c["path"] or "/", c.get("marker", "")),
        ("asset", c.get("asset", ""), ""),
    ):
        if not path:
            continue
        try:
            async with session.get(
                f"{scheme}://{ip}:{port}{path}",
                headers={"Host": authority},
                server_hostname=host if scheme == "https" else None,
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    return Probe(stage, "http_status", resp.status)
                data = bytearray()
                async for chunk in resp.content.iter_chunked(8192):
                    data.extend(chunk)
                    if not marker or marker.encode() in data or len(data) >= 65536:
                        break
                if not data:
                    return Probe(stage, "empty_body", 200)
                if marker.encode() not in data[:65536]:
                    return Probe(stage, "marker_missing", 200)
        except TimeoutError:
            return Probe(stage, "timeout")
        except (ssl.SSLError, aiohttp.ClientSSLError):
            return Probe(stage, "tls_error")
        except NETWORK_ERRORS:
            return Probe(stage, "connection_error")
    return Probe(http_status=200)


async def transaction(router, old, new, verify, *, operation=None):
    """Never overwrite an unrelated concurrent edit or blindly replay a failed write."""
    saving = False
    try:
        router.recoverable = (old,)
        written = await router.replace(old, new)
        if (
            set(written) != set(new)
            or not await verify(written)
            or await router.current() != written
        ):
            raise RouterError
        saving = True
        await router.save()
        return "updated"
    except (Exception, asyncio.CancelledError) as error:
        if saving and operation is not None:
            operation["failure"] = dict(
                reason="save_failed", stage="router", http_status=None
            )
        try:
            current = await router.current()
            if current != old:
                if current not in router.recoverable:
                    raise RouterError
                restored = await router.replace(current, old)
                # Hopper can return only the last record. Restore ordering too.
                if restored != old and set(restored) == set(old) and old:
                    first = await router.replace(restored, old[:1])
                    await router.replace(first, old)
            if await router.current() != old:
                raise RouterError
            if saving:
                await router.save()
            result = "rolled_back"
        except Exception:  # Last resort: preserve an explicit recovery alarm.
            result = "rollback_failed"
        if isinstance(error, asyncio.CancelledError):
            raise
        return result


async def _exclusions(c):
    excluded = []
    for item in items(c.get("avoid", "")):
        try:
            excluded.append(IPv4Network(item))
        except ValueError:
            try:
                resolved = await router_dns(c["router"], item)
            except (RouterError, *NETWORK_ERRORS) as exc:
                raise ExclusionError from exc
            if not resolved:
                raise ExclusionError from None
            excluded.extend(IPv4Network(ip) for ip in resolved)
    return excluded


def _record(result, ip, role, outcome, attempts):
    item = dict(
        ip=ip,
        role=role,
        ok=bool(outcome),
        attempts=attempts,
        stage=outcome.stage,
        reason=outcome.reason,
        http_status=outcome.http_status,
    )
    result["_checks"].append(item)
    if not outcome and ("reason" not in result or role == "verify"):
        result.update(
            stage=outcome.stage,
            reason=outcome.reason,
            http_status=outcome.http_status,
        )
    return bool(outcome)


async def _check_ip(web, c, excluded, result, ip, role):
    if any(IPv4Address(ip) in network for network in excluded):
        return _record(result, ip, role, Probe("policy", "excluded"), 0)
    outcome = await probe(web, c, ip)
    attempts = 1
    if not outcome and role == "current":
        outcome = await probe(web, c, ip)
        attempts = 2
    return _record(result, ip, role, outcome, attempts)


async def _select(c, host, old, manual, web, result, test_ip):
    """Keep reachable records first, then try manual and discovered candidates."""
    limit = result["max_active"]
    healthy = [ip for ip in old if await test_ip(ip, "current")]
    follow = c.get("follow", False)
    choices = manual.copy()
    if c["discover"] and (follow or len(healthy) < limit):
        discovery = await discover(web, host)
        choices.extend(discovery.ips)
        if not discovery.complete:
            result["discovery_incomplete"] = True
            follow = False
    target = [ip for ip in healthy if not follow or not choices or ip in choices][
        :limit
    ]
    for ip in dict.fromkeys(choices):
        if len(target) >= limit:
            break
        if ip not in old and await test_ip(ip, "candidate"):
            target.append(ip)
    # Record why each existing IP would be removed before verification replaces
    # the public reason. A rejected candidate never explains a successful change.
    if target and set(target) != set(old):
        causes = []
        for item in result["_checks"]:
            ip = item["ip"]
            if item["role"] != "current" or ip in target:
                continue
            if not item["ok"]:
                causes.append(
                    {k: item[k] for k in ("ip", "reason", "stage", "http_status")}
                )
            else:
                why = "follow" if follow and choices and ip not in choices else "limit"
                causes.append(
                    dict(ip=ip, reason=why, stage="selection", http_status=None)
                )
        if len(target) > len(old):
            causes.append(dict(reason="add", stage="selection", http_status=None))
        result["_causes"] = causes
    if target and set(target) != set(old) and len(healthy) == len(old):
        why = (
            "limit"
            if len(old) > limit
            else "follow"
            if set(old) - set(target)
            else "add"
        )
        result.update(stage="selection", reason=why, http_status=None)
    return target


async def check(c, router, web, guard, *, preview=False, approve=None):
    host = name(c["hostname"])
    old = await router.current()
    strict = c.get("strict_dns", False)
    if not preview and approve is None and (not strict or not c["apply"]):
        await guard.reset_strict(host)
    limit = c.get("max_active", 1)
    result = {
        "current_ips": list(old),
        "candidate_ips": [],
        "current_ip": old[0] if old else None,
        "candidate_ip": None,
        "dns_ips": [],
        "max_active": limit,
        "pinned_count": len(old),
        "dns_status": "not_checked",
        "_checks": [],
    }

    def finish(status, stage=None, reason=None):
        if reason:
            result.update(stage=stage, reason=reason, http_status=None)
        return result | {"status": status}

    manual = items(c.get("candidates", ""))
    if (len(old) > 1 and "max_active" not in c) or any(
        ip == c["router"] or (not IPv4Address(ip).is_global and ip not in manual)
        for ip in old
    ):
        return finish("protected", "policy", "protected")
    excluded = await _exclusions(c)
    result["_excluded"] = sorted(map(str, excluded))

    async def test_ip(ip, role):
        return await _check_ip(web, c, excluded, result, ip, role)

    async def dns_matches(ips):
        try:
            answers = await router_dns(c["router"], host)
        except (RouterError, *NETWORK_ERRORS):
            result.update(dns_status="error", dns_ips=[])
            return False
        result["dns_ips"] = sorted(answers)
        result["dns_status"] = "answer" if answers else "empty"
        return bool(answers) and (
            answers == set(ips) if strict else answers.issubset(ips)
        )

    strict_mismatch = False

    async def verify(ips):
        nonlocal strict_mismatch
        if approve is not None and list(ips) != target:
            result.update(stage="router", reason="order_changed")
            return False
        if not await dns_matches(ips):
            failed = result["dns_status"] == "error"
            strict_mismatch = strict and not failed
            result.update(
                stage="dns",
                reason="dns_error" if failed else "dns_mismatch",
                http_status=None,
            )
            return False
        for ip in ips:
            if not await test_ip(ip, "verify"):
                operation["failure"] = {
                    k: result["_checks"][-1][k]
                    for k in ("ip", "stage", "reason", "http_status")
                }
                return False
        operation["verified"] = True
        return True

    target = await _select(c, host, old, manual, web, result, test_ip)
    if not target:
        await dns_matches(old)
        if "reason" not in result:
            return finish("no_candidate", "discovery", "no_addresses")
        return finish("no_candidate")
    if set(target) == set(old):
        if not preview and approve is None:
            await guard.reset_strict(host)
        if await dns_matches(old) or await dns_matches(old):
            return finish("healthy", "dns", "ok")
        if result["dns_status"] == "error":
            return finish("check_failed", "dns", "dns_error")
        return finish("dns_mismatch", "dns", "dns_mismatch")
    result.update(candidate_ips=target, candidate_ip=target[0])
    # A manual request must never fall through to the automatic write path.
    if preview or guard.pending is not None or (approve is None and not c["apply"]):
        await dns_matches(old)
        return finish("proposed")
    if approve is not None:
        await dns_matches(old)
        if c["apply"] or result["dns_status"] == "error" or not approve(result):
            return finish("proposed")
    if strict and guard.strict.get(host) == [list(old), sorted(target)]:
        await dns_matches(old)
        result["strict_retry_paused"] = True
        return finish("dns_mismatch", "dns", "dns_mismatch")
    if await router.current() != old:
        return finish("changed_externally", "router", "changed_externally")
    await guard.begin(host, old, target)
    if approve is not None and not approve(result):
        await guard.finish()
        return finish("proposed")
    result.update(stage="router", reason="write_failed", http_status=None)
    operation = dict(
        old=list(old),
        target=list(target),
        mode="once" if approve is not None else "auto",
        verified=False,
        causes=result.pop("_causes"),
        failure=None,
    )
    state = await transaction(router, old, tuple(target), verify, operation=operation)
    operation["outcome"] = state
    if state != "updated" and operation["failure"] is None:
        operation["failure"] = {
            k: result[k] for k in ("stage", "reason", "http_status")
        }
    result["_operation"] = operation
    if state != "rollback_failed":
        await guard.finish(strict_mismatch=strict_mismatch)
        if strict_mismatch:
            result["strict_retry_paused"] = True
    if state == "updated":
        actual = router.recoverable[-1]
        operation["target"] = list(actual)
        result.update(
            current_ips=list(actual), current_ip=actual[0], pinned_count=len(actual)
        )
        return finish(state, "router", "updated")
    result.update(dns_ips=None, dns_status="not_checked")
    if state == "rollback_failed":
        result.update(current_ips=None, current_ip=None, pinned_count=None)
        return finish(state, "router", "rollback_failed")
    return finish(state)


def can_apply_once(data):
    return (
        data["status"] == "proposed"
        and not data.get("automatic")
        and not data.get("writes_paused")
        and data.get("dns_status") != "error"
    )


def supports_reserve(c):
    return c.get("discover") is False and c.get("max_active", 1) == 1


@asynccontextmanager
async def _connections(c):
    validate(c)
    async with (
        router_session() as private,
        aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=6),
            trust_env=False,
        ) as web,
    ):
        router = Router(private, c)
        await router.login(c["username"], c["password"])
        yield router, web


async def run(c, guard, *, preview=False, approve=None):
    async with _connections(c) as (router, web):
        return await check(c, router, web, guard, preview=preview, approve=approve)


async def check_reserve(c):
    """Read-only probe of one eligible manual alternative, never a selection plan."""
    if not supports_reserve(c):
        return {"status": "unsupported"}
    async with _connections(c) as (router, web):
        old = await router.current()
        if len(old) != 1:
            return {"status": "records"}
        primary = old[0]
        manual = items(c["candidates"])
        if primary == c["router"] or (
            not IPv4Address(primary).is_global and primary not in manual
        ):
            return {"status": "protected"}
        excluded = await _exclusions(c)
        result = {"_checks": []}
        if not await _check_ip(web, c, excluded, result, primary, "current"):
            return dict(result, status="primary_failed")
        try:
            answers = await router_dns(c["router"], c["hostname"])
        except (RouterError, *NETWORK_ERRORS):
            return dict(result, status="dns_error")
        if answers != {primary}:
            return dict(result, status="dns_mismatch")
        for ip in manual:
            if ip == primary or any(IPv4Address(ip) in network for network in excluded):
                continue
            ok = await _check_ip(web, c, excluded, result, ip, "reserve")
            if await router.current() != old:
                return {"status": "changed"}
            return dict(result, status="ready" if ok else "failed")
        return dict(result, status="missing")
