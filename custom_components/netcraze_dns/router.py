"""Minimal authenticated RCI client. No arbitrary command service is exposed."""

import re
from hashlib import md5, sha256
from ipaddress import IPv4Address, IPv4Network

import aiohttp

LAN = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


class RouterError(Exception):
    """Unsupported response or failed operation."""


class LoginError(RouterError):
    """Credentials rejected."""


def name(value):
    host = value.strip().lower().removesuffix(".")
    if (
        len(host) > 253
        or "." not in host
        or host.split(".")[-1].isdigit()
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )
    ):
        raise ValueError("invalid hostname")
    return host


def address(value, *, local=False):
    ip = IPv4Address(value)
    private = any(ip in net for net in LAN)
    if not (
        (ip.is_global and not ip.is_multicast and not ip.is_reserved)
        or (local and private)
    ):
        raise ValueError("unsupported address")
    return str(ip)


def router_address(value):
    ip = IPv4Address(value)
    if not any(ip in net for net in LAN):
        raise ValueError("expected LAN IPv4")
    return str(ip)


def static_ips(reply, host):
    """Read only System static_a lines, never infer state from dynamic DNS."""
    profiles = reply.get("proxy-status")
    if not isinstance(profiles, list):
        raise RouterError
    configs = [
        p.get("proxy-config")
        for p in profiles
        if isinstance(p, dict) and p.get("proxy-name") == "System"
    ]
    if len(configs) != 1 or not isinstance(configs[0], str) or not configs[0].strip():
        raise RouterError
    found = []
    for line in configs[0].splitlines():
        key, _, value = line.partition("=")
        fields = value.split()
        if not fields or fields[0].lower().rstrip(".") != name(host):
            continue
        if key.strip() in ("static_aaaa", "static_cname"):
            raise RouterError
        if key.strip() == "static_a":
            if len(fields) < 2:
                raise RouterError
            found.append(address(fields[1], local=True))
    if len(set(found)) != len(found) or len(found) > 64:
        raise RouterError
    return tuple(found)


class Router:
    def __init__(self, session, config):
        self.session = session
        self.base = ("https://" if config["tls"] else "http://") + router_address(
            config["router"]
        )
        self.host = name(config["hostname"])

    async def login(self, user, password):
        url = self.base + "/auth"
        async with self.session.get(url, allow_redirects=False) as r:
            realm = r.headers.get("X-NDM-Realm")
            challenge = r.headers.get("X-NDM-Challenge")
            if r.status != 401 or not realm or not challenge:
                raise RouterError
        # Protocol mandated by the local Web UI.
        digest = md5(
            f"{user}:{realm}:{password}".encode(), usedforsecurity=False
        ).hexdigest()
        proof = sha256((challenge + digest).encode()).hexdigest()
        async with self.session.post(
            url, json={"login": user, "password": proof}, allow_redirects=False
        ) as r:
            if r.status in (401, 403):
                raise LoginError
            if r.status != 200:
                raise RouterError

    async def _execute(self, command):
        async with self.session.post(
            self.base + "/rci/parse", json=command, allow_redirects=False
        ) as resp:
            if resp.status != 200:
                raise RouterError
            data = await resp.json(content_type=None)
        if not isinstance(data, dict):
            raise RouterError
        statuses = data.get("status", [])
        if not isinstance(statuses, list) or any(
            not isinstance(s, dict) or s.get("status") != "message" for s in statuses
        ):
            raise RouterError
        if not statuses and command != "show dns-proxy":
            raise RouterError
        return data

    async def current(self):
        return static_ips(await self._execute("show dns-proxy"), self.host)

    async def replace(self, expected, new):
        """Add first, then remove stale entries. Journal only the in-flight step."""
        target = tuple(address(ip, local=True) for ip in new)
        state = await self.current()
        if state != expected:
            raise RouterError
        for adding, ips in ((True, target), (False, expected)):
            for ip in ips:
                if (ip in state) == adding or (not adding and ip in target):
                    continue
                if await self.current() != state:
                    raise RouterError
                after = (*state, ip) if adding else tuple(x for x in state if x != ip)
                self.recoverable = (state, after)
                prefix = "" if adding else "no "
                await self._execute(f"{prefix}ip host {self.host} {ip}")
                state = await self.current()
                if set(state) != set(after):
                    raise RouterError
                self.recoverable = (state,)
        return state

    async def save(self):
        await self._execute("system configuration save")


def router_session():
    # aiohttp's unsafe flag here allows a cookie for a numeric LAN address.
    # This private cookie jar is never shared with website or DoH requests.
    return aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        timeout=aiohttp.ClientTimeout(total=8),
        trust_env=False,
    )
