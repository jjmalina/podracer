"""Refuse requests whose Host isn't one of ours (DNS-rebinding guard).

The CSRF check in web/csrf.py compares the request's Origin with its Host,
which DNS rebinding gets past: a page on ``attacker.example:8080`` re-resolves
that name to the podracer box's LAN address, and from then on the browser
treats podracer as the attacker's own origin, so ``Origin``, ``Host`` and
``Sec-Fetch-Site: same-origin`` all agree. What gives it away is ``Host``:
it still names the attacker's domain. So only accept hosts we know:

- IP literals (``127.0.0.1``, the LAN address, ``[::1]``): a rebinding
  attack needs a domain name, and an IP can't be one;
- dotless names (``localhost``, a bare machine name): an attacker can only
  make a browser resolve a public domain they control, which has a dot;
- whatever ``[web] allowed_hosts`` lists, e.g. the public name behind the
  reverse proxy. ``"*"`` turns the check off.

Every method is checked, not just POST: a rebound page could also read the
archive. A request with no Host at all isn't from a browser, so it passes.
"""
import ipaddress
from collections.abc import Iterable

ANY_HOST = "*"


def _hostname(host: str) -> str:
    """``Host`` header value -> bare lowercase hostname (no port, no brackets)."""
    host = host.strip().lower()
    if host.startswith("["):  # [v6]:port
        return host[1:].partition("]")[0]
    if host.count(":") == 1:
        host = host.partition(":")[0]
    return host.rstrip(".")


def _is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def normalize_allowed_hosts(hosts: Iterable[str]) -> frozenset[str]:
    return frozenset(ANY_HOST if h.strip() == ANY_HOST else _hostname(h) for h in hosts)


def untrusted_host(host: str | None, allowed: frozenset[str]) -> str | None:
    """The offending hostname if this ``Host`` must be refused, else None.

    ``allowed`` comes from :func:`normalize_allowed_hosts`."""
    if host is None or ANY_HOST in allowed:
        return None
    name = _hostname(host)
    if not name:
        return None
    if _is_ip(name) or "." not in name or name in allowed:
        return None
    return name
