"""Reject cross-site state-changing requests (CSRF).

Every POST in the web UI is a plain form, and some of them spend money
(Summarize / Process queue paid transcription). Without a check, any page
open in the same browser could auto-submit a form to podracer and the
browser would send it. Forms can't set custom headers, so the browser's own
provenance headers are trustworthy here:

1. ``Sec-Fetch-Site`` (all current browsers): only ``same-origin`` (our own
   pages) or ``none`` (user-initiated, e.g. typed/bookmarked) pass. This also
   rejects ``same-site``: a sibling app on another subdomain is a different
   origin and shouldn't be able to drive podracer.
2. Older browsers: ``Origin`` (or, failing that, ``Referer``) must name this
   host, as seen in ``Host`` or a proxy's ``X-Forwarded-Host``.
3. No provenance headers at all: a non-browser client (curl, the CLI,
   scripts), which CSRF can't use, so it's allowed.

Safe methods (GET/HEAD/OPTIONS) are never blocked.
"""
from collections.abc import Mapping
from urllib.parse import urlsplit

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})


def _netloc(url: str) -> str | None:
    netloc = urlsplit(url).netloc.lower()
    return netloc or None


def cross_site_reason(method: str, headers: Mapping[str, str]) -> str | None:
    """Why this request must be refused as cross-site, or None if it's fine.

    ``headers`` must be case-insensitive (Starlette's Headers is)."""
    if method.upper() not in UNSAFE_METHODS:
        return None

    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        if fetch_site.lower() in _ALLOWED_FETCH_SITES:
            return None
        return f"sec-fetch-site={fetch_site}"

    origin = headers.get("origin")
    if origin is not None:
        if origin == "null":  # opaque origin: sandboxed iframe, data: URL, ...
            return "origin=null"
        source = _netloc(origin)
    else:
        referer = headers.get("referer")
        if referer is None:
            return None  # not a browser: nothing to forge with
        source = _netloc(referer)

    own = {h.strip().lower() for h in headers.get("host", "").split(",") if h.strip()}
    own |= {h.strip().lower() for h in headers.get("x-forwarded-host", "").split(",") if h.strip()}
    if source and source in own:
        return None
    return f"source={source or '?'} not in {sorted(own)}"
