"""Select a working address, stage the change, verify DNS and roll back on failure."""

import asyncio
import re
from ipaddress import IPv4Address, IPv4Network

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
    if reply.rcode() != dns.rcode.NOERROR:
        raise RouterError
    return {
        item.address
        for rr in reply.answer
        if rr.rdtype == dns.rdatatype.A
        for item in rr
    }


async def discover(session, host):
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
                    return []
                body = await resp.json(content_type=None)
                if not isinstance(body, dict) or body.get("Status") != 0:
                    return []
                for item in body.get("Answer", []):
                    if item.get("type") == 1:
                        try:
                            result.append(address(item["data"]))
                        except ValueError:
                            continue
        except (*NETWORK_ERRORS, KeyError, TypeError, AttributeError):
            return []
        return result

    answers = await asyncio.gather(*(fetch(url) for url in DOH))
    return list(dict.fromkeys(ip for group in answers for ip in group))[:16]


async def probe(session, c, ip):
    """Connect to the candidate itself. Host and TLS identity stay on the hostname."""
    host = name(c["hostname"])
    scheme = c["scheme"]
    port = c.get("port", 0) or (443 if scheme == "https" else 80)
    authority = host if port == (443 if scheme == "https" else 80) else f"{host}:{port}"
    for path, marker in (
        (c["path"] or "/", c.get("marker", "")),
        (c.get("asset", ""), ""),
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
                    return False
                data = bytearray()
                async for chunk in resp.content.iter_chunked(8192):
                    data.extend(chunk)
                    if not marker or marker.encode() in data or len(data) >= 65536:
                        break
                if not data or marker.encode() not in data:
                    return False
        except NETWORK_ERRORS:
            return False
    return True


async def transaction(router, old, new, verify):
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


async def check(c, router, web):
    host = name(c["hostname"])
    old = await router.current()
    limit = c.get("max_active", 1)
    result = {
        "current_ips": list(old),
        "candidate_ips": [],
        "current_ip": old[0] if old else None,
        "candidate_ip": None,
        "dns_ips": [],
        "max_active": limit,
    }
    manual = items(c.get("candidates", ""))
    if (len(old) > 1 and "max_active" not in c) or any(
        ip == c["router"] or (not IPv4Address(ip).is_global and ip not in manual)
        for ip in old
    ):
        return result | {"status": "protected"}
    excluded = []
    for item in items(c.get("avoid", "")):
        try:
            excluded.append(IPv4Network(item))
        except ValueError:
            resolved = await router_dns(c["router"], item)
            if not resolved:
                raise RouterError from None
            excluded.extend(IPv4Network(ip) for ip in resolved)

    def allowed(ip):
        return not any(IPv4Address(ip) in block for block in excluded)

    async def dns_matches(ips):
        answers = await router_dns(c["router"], host)
        result["dns_ips"] = sorted(answers)
        return bool(answers) and (
            answers == set(ips) if c.get("strict_dns") else answers.issubset(ips)
        )

    async def verify(ips):
        if not await dns_matches(ips):
            return False
        for ip in ips:
            if not await probe(web, c, ip):
                return False
        return True

    healthy = []
    for ip in old:
        if allowed(ip) and (await probe(web, c, ip) or await probe(web, c, ip)):
            healthy.append(ip)
    follow = c.get("follow", False)
    choices = manual.copy()
    if c["discover"] and (follow or len(healthy) < limit):
        choices.extend(await discover(web, host))
    target = [ip for ip in healthy if not follow or not choices or ip in choices][
        :limit
    ]
    for ip in dict.fromkeys(choices):
        if len(target) >= limit:
            break
        if ip not in old and allowed(ip) and await probe(web, c, ip):
            target.append(ip)
    if not target:
        return result | {"status": "no_candidate"}
    if set(target) == set(old):
        matches = await dns_matches(old) or await dns_matches(old)
        return result | {"status": "healthy" if matches else "dns_mismatch"}
    result.update(candidate_ips=target, candidate_ip=target[0])
    if not c["apply"]:
        return result | {"status": "proposed"}
    if await router.current() != old:
        return result | {"status": "changed_externally"}
    state = await transaction(router, old, tuple(target), verify)
    if state == "updated":
        actual = router.recoverable[-1]
        result.update(current_ips=list(actual), current_ip=actual[0])
    elif state == "rollback_failed":
        result.update(current_ips=None, current_ip=None, dns_ips=None)
    else:
        result["dns_ips"] = None
    return result | {"status": state}


async def run(c):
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
        return await check(c, router, web)
