#!/usr/bin/env python3
"""
seo_audit.py — dependency-free technical SEO audit (Python 3.9+ standard library only).

Part of the seo-pro skill by blackwings.dev — https://github.com/blackwings-dev/seo-pro
MIT License.

Audits a URL (and optionally crawls the site) and produces a Markdown/JSON report whose
findings cite the practice numbers in the skill's reference files.

Usage:
  python3 seo_audit.py https://example.com
  python3 seo_audit.py https://example.com --crawl 100 --output report.md --json report.json
  python3 seo_audit.py --urls critical.txt --fail-on critical        # for alerts in CI/cron
  python3 seo_audit.py http://localhost:3000 --crawl 50 --skip-variants
  python3 seo_audit.py --redirect-map redirects.csv --fail-on critical   # validate a migration map
  python3 seo_audit.py https://example.com --crawl 30 --render --html report.html   # raw vs rendered, client report

--render needs Playwright (optional): pip install playwright && python -m playwright install chromium

Exit code: 0 when there are no findings at the --fail-on level (default "none"), 1 when there are,
2 when the start URL could not be fetched, 3 on an error (missing input file, unexpected failure).
"""
from __future__ import annotations

import argparse
import hashlib
import csv
import html as htmllib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field, asdict
from html.parser import HTMLParser
from typing import Optional
from xml.etree import ElementTree

__version__ = "1.7.0"

UA_DEFAULT = ("Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36 (compatible; seo-pro-audit/1.0)")
AI_BOTS = ["Googlebot", "Bingbot", "OAI-SearchBot", "PerplexityBot", "Claude-SearchBot",
           "Google-Extended", "GPTBot", "ClaudeBot", "CCBot",
           "ChatGPT-User", "Perplexity-User", "Claude-User"]
BOT_PURPOSE = {"Googlebot": "search (also Google AI features)", "Bingbot": "search (also Copilot)",
               "OAI-SearchBot": "AI search (ChatGPT)", "PerplexityBot": "AI search (Perplexity)",
               "Claude-SearchBot": "AI search (Claude)", "Google-Extended": "training / AI use (no Search effect)",
               "GPTBot": "training (OpenAI)", "ClaudeBot": "training (Anthropic)", "CCBot": "training (Common Crawl)",
               "ChatGPT-User": "user fetch (robots may not apply)", "Perplexity-User": "user fetch (generally ignores robots)",
               "Claude-User": "user fetch (Claude)"}
SEARCH_AI_BOTS = ("OAI-SearchBot", "PerplexityBot", "Claude-SearchBot")
LOCAL_TYPES = {t.lower() for t in (
    "LocalBusiness", "Store", "AutomotiveBusiness", "AutoRepair", "AutoDealer", "ChildCare", "Dentist",
    "DryCleaningOrLaundry", "EmergencyService", "EmploymentAgency", "EntertainmentBusiness", "FinancialService",
    "FoodEstablishment", "Restaurant", "CafeOrCoffeeShop", "Bakery", "BarOrPub", "GovernmentOffice",
    "HealthAndBeautyBusiness", "BeautySalon", "HairSalon", "DaySpa", "NailSalon", "HomeAndConstructionBusiness",
    "Electrician", "GeneralContractor", "HVACBusiness", "HousePainter", "Locksmith", "MovingCompany", "Plumber",
    "RoofingContractor", "InternetCafe", "LegalService", "Attorney", "Notary", "Library", "LodgingBusiness", "Hotel",
    "MedicalBusiness", "MedicalClinic", "Optician", "Pharmacy", "Physician", "Physiotherapy", "VeterinaryCare",
    "ProfessionalService", "AccountingService", "RealEstateAgent", "SelfStorage", "ShoppingCenter",
    "SportsActivityLocation", "ExerciseGym", "TouristInformationCenter", "TravelAgency", "ClothingStore",
    "ElectronicsStore", "FurnitureStore", "GroceryStore", "HardwareStore", "BookStore", "AutoPartsStore",
    "ShoeStore", "SportingGoodsStore", "JewelryStore", "PetStore", "Florist", "MobilePhoneStore", "ToyStore",
    "BikeStore", "Campground", "AnimalShelter", "RadioStation", "RecyclingCenter")}
PRODUCT_TYPES = {"product", "productmodel", "individualproduct", "somebrands"}
ARTICLE_TYPES = {"newsarticle", "article", "blogposting", "reportagenewsarticle", "analysisnewsarticle", "liveblogposting"}
TRACKING_PARAMS = re.compile(r"^(utm_\w+|gclid|gbraid|wbraid|fbclid|msclkid|mc_cid|mc_eid|_ga|igshid|yclid)$", re.I)
SORT_PARAMS = {"sort", "order", "orderby", "sortby", "dir", "direction"}
PAGE_PARAMS = {"page", "p", "pg", "paged", "pagina", "start", "offset"}
SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
SEV_LABEL = {"critical": "🔴 Critical", "warning": "🟠 Warning", "info": "🔵 Info"}

# --------------------------------------------------------------------------------------------- HTTP


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _is_local(host: str) -> bool:
    host = (host or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "[::1]") or host.endswith(".localhost") or host.endswith(".test")


class ScopeError(ValueError):
    """An URL was excluded by the audit's network policy, not by the website."""


class ResolveError(ScopeError):
    """The name does not resolve: a real fault of the URL, not a policy decision."""


def url_origin(url: str) -> tuple[str, str, int]:
    if any(ord(c) < 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise ScopeError("unsafe character in URL")
    try:
        p = urllib.parse.urlsplit(url)
        if p.scheme.lower() not in ("http", "https") or not p.hostname or p.username is not None or p.password is not None:
            raise ScopeError("only HTTP(S) URLs without credentials are allowed")
        host = p.hostname.lower().rstrip(".").encode("idna").decode("ascii")
        port = p.port if p.port is not None else (443 if p.scheme == "https" else 80)
        if port < 1:
            raise ScopeError("invalid port")
    except (UnicodeError, ValueError) as e:
        if isinstance(e, ScopeError):
            raise
        raise ScopeError("invalid URL") from None
    return p.scheme.lower(), host, port


def resolved_addresses(host: str, port: int):
    try:
        return {ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except (OSError, ValueError):
        raise ResolveError(f"could not resolve {host}") from None


def public_address(addr) -> bool:
    # Normalize IPv4-mapped IPv6 before checking; is_global alone treats multicast as global.
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_global and not any((addr.is_loopback, addr.is_private, addr.is_link_local,
                                      addr.is_multicast, addr.is_reserved, addr.is_unspecified))


def private_address(addr) -> bool:
    """LAN, VPN and carrier-grade NAT ranges. Never loopback, link-local (cloud metadata) or special ranges."""
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return not addr.is_global and not any((addr.is_loopback, addr.is_link_local, addr.is_multicast,
                                           addr.is_reserved, addr.is_unspecified))


def uses_proxy(scheme: str, host: str) -> bool:
    """True when urllib will send this host through a configured proxy, which then resolves the name."""
    return bool(urllib.request.getproxies().get(scheme)) and not urllib.request.proxy_bypass(host)


class NetworkScope:
    """Explicit targets and their ordinary HTTP/HTTPS/www variants; never grant access from page data.

    This is a client-side guard, not an SSRF sandbox: proxies and browser DNS may resolve again.
    Run audits of hostile sites in an isolated network with no private services or credentials.
    """
    def __init__(self):
        self.origins = set()
        self.local = set()
        self.private = set()
        self._proxy_noted = set()

    def authorize(self, url: str, variants: bool = True, private: bool = False):
        """`private` lets this exact origin (not its variants) resolve to a private network address."""
        scheme, host, port = url_origin(url)
        self.origins.add((scheme, host, port))
        if private:
            self.private.add((scheme, host, port))
            if variants and port == (443 if scheme == "https" else 80):  # http -> https on the same host
                self.private.update({("http", host, 80), ("https", host, 443)})
                self.origins.update({("http", host, 80), ("https", host, 443)})
        if _is_local(host):
            self.local.add((scheme, host, port))
            return
        if variants and port == (443 if scheme == "https" else 80):
            bare = host[4:] if host.startswith("www.") else host
            for h in (bare, "www." + bare):
                self.origins.update({("http", h, 80), ("https", h, 443)})

    def check(self, url: str):
        origin = url_origin(url)
        if origin not in self.origins:
            raise ScopeError("origin outside audit scope; explicitly add --allow-origin if authorized")
        scheme, host, port = origin
        try:
            addresses = resolved_addresses(host, port)
        except ScopeError:
            # Behind a proxy the local machine often cannot resolve public names: the proxy does it.
            # The origin is already authorised; what is lost is only the local check of its address.
            if origin in self.local or not uses_proxy(scheme, host):
                raise
            if host not in self._proxy_noted:
                self._proxy_noted.add(host)
                print(f"note: {host} is resolved by the configured proxy; its address was not checked locally", file=sys.stderr)
            return origin
        if origin in self.local:
            # Local development stays on an explicitly selected loopback origin, not arbitrary private networks.
            if not addresses or not all(a.is_loopback for a in addresses):
                raise ScopeError("local target must resolve only to loopback")
        elif origin in self.private:
            if not addresses or not all(public_address(a) or private_address(a) for a in addresses):
                raise ScopeError("loopback, link-local or special address blocked")
        elif not addresses or not all(public_address(a) for a in addresses):
            raise ScopeError("non-public destination blocked; for your own private network use --allow-private")
        return origin

    def check_resource(self, url: str):
        """A file the page loads (script, style, frame): any public host will do, as in a real browser."""
        origin = url_origin(url)
        if origin in self.origins:
            return self.check(url)
        addresses = resolved_addresses(origin[1], origin[2])
        if not addresses or not all(public_address(a) for a in addresses):
            raise ScopeError("non-public destination blocked")
        return origin


_ctx = ssl.create_default_context()
_OPENER_PROXY = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=_ctx))
_OPENER_DIRECT = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler({}),
                                             urllib.request.HTTPSHandler(context=_ctx))


@dataclass
class Response:
    url: str
    status: int
    headers: dict
    body: bytes
    elapsed: float
    error: Optional[str] = None
    truncated: bool = False

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")


# Googlebot's per-file crawl limit for Google Search (uncompressed). The page does not say whether MB is 10^6 or 2^20
# bytes; the smaller value is used so a page that is already cut is not missed.
GOOGLEBOT_HTML_LIMIT = 2_000_000


def fetch(url: str, ua: str, timeout: float, method: str = "GET", extra_headers: Optional[dict] = None,
          max_bytes: int = 5_000_000, scope: Optional[NetworkScope] = None) -> Response:
    t0 = time.monotonic()
    try:
        if scope is None:
            scope = NetworkScope()
            scope.authorize(url, variants=False)
        origin = scope.check(url)
        host = origin[1]
        if method not in ("GET", "HEAD"):
            raise ScopeError("audit only permits GET/HEAD")
    except ResolveError as e:
        return Response(url, 0, {}, b"", time.monotonic() - t0, error=str(e))
    except ScopeError as e:
        return Response(url, 0, {}, b"", time.monotonic() - t0, error=f"scope: {e}")
    opener = _OPENER_DIRECT if _is_local(host) or origin in scope.private else _OPENER_PROXY
    headers = {"User-Agent": ua, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
               "Accept-Encoding": "gzip"}  # no Accept-Language: Googlebot does not send it
    if extra_headers:
        headers.update(extra_headers)
    try:
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            resp = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            resp = e  # preserve 3xx, 4xx, 5xx without following
        with resp:
            status, hdrs = resp.status, resp.headers
            raw = resp.read(max_bytes + 1)
    except (urllib.error.URLError, socket.timeout, ssl.SSLError, ConnectionError, OSError, ValueError, http.client.HTTPException) as e:
        reason = getattr(e, "reason", e)
        return Response(url, 0, {}, b"", time.monotonic() - t0, error=str(reason))
    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    hmap = {k.lower(): v for k, v in hdrs.items()} if hdrs else {}
    if hdrs and hdrs.get_all("X-Robots-Tag"):
        # Keep each field boundary: a user-agent qualifier on one line cannot leak into the next.
        hmap["x-robots-tag"] = "\n".join(hdrs.get_all("X-Robots-Tag"))
    if hmap.get("content-encoding", "").lower() == "gzip" and raw:
        try:
            raw, cut = _gunzip(raw, max_bytes)
            truncated = truncated or cut
        except ValueError as e:
            return Response(url, status, hmap, b"", time.monotonic() - t0, error=str(e), truncated=True)
    return Response(url, status, hmap, raw, time.monotonic() - t0, truncated=truncated)


def _gunzip(raw: bytes, max_bytes: int = 5_000_000) -> tuple[bytes, bool]:
    """Bound *decoded* bytes too; gzip bombs cannot allocate arbitrary decompressed memory."""
    chunks = []
    remaining = max_bytes + 1
    try:
        while raw and remaining:
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            body = dec.decompress(raw, remaining)
            chunks.append(body)
            remaining -= len(body)
            if not dec.eof:
                return b"".join(chunks)[:max_bytes], True
            raw = dec.unused_data
        return b"".join(chunks)[:max_bytes], remaining == 0
    except zlib.error:
        raise ValueError("invalid gzip body") from None


def fetch_follow(url: str, ua: str, timeout: float, max_hops: int = 10, scope: Optional[NetworkScope] = None):
    """Follow redirects manually, validating each destination; never extend scope from Location."""
    if scope is None:
        scope = NetworkScope()
        try:
            scope.authorize(url)
        except ScopeError:
            pass
    chain = []
    current = url
    seen = set()
    for _ in range(max_hops + 1):
        r = fetch(current, ua, timeout, scope=scope)
        chain.append((current, r.status if not r.error else f"ERROR: {r.error}"))
        if r.error or r.status not in (301, 302, 303, 307, 308):
            return r, chain
        loc = r.header("location")
        if not loc:
            return Response(current, r.status, r.headers, b"", r.elapsed, error="redirect without Location"), chain
        nxt = urllib.parse.urljoin(current, loc)
        seen.add(current)
        if nxt in seen:
            chain.append((nxt, "LOOP"))
            return Response(current, r.status, r.headers, b"", r.elapsed, error="redirect loop"), chain
        current = nxt
    return Response(r.url, r.status, r.headers, b"", r.elapsed, error="redirect hop limit exceeded"), chain


def decode_body(r: Response) -> str:
    ctype = r.header("content-type")
    m = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    enc = m.group(1) if m else "utf-8"
    try:
        return r.body.decode(enc, errors="replace")
    except LookupError:
        return r.body.decode("utf-8", errors="replace")

# ------------------------------------------------------------------------------------- HTML parsing


VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = None
        self._in_title = False
        self.metas = []          # attribute dicts
        self.links = []          # <link>
        self.anchors = []        # (href, rel, text)
        self.images = []         # attribute dicts
        self.headings = []       # (level, text)
        self.scripts = []        # dict(attrs, in_head, content)
        self.html_lang = None
        self.element_count = 0
        self._stack = []
        self._in_head = False
        self._head_closed = False
        self._skip_text = 0
        self._cur_heading = None
        self._cur_anchor = None
        self._cur_script = None
        self.text_parts = []
        self.content_parts = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        self.element_count += 1
        if tag == "html":
            self.html_lang = a.get("lang")
        elif tag == "head":
            self._in_head = True
        elif tag == "body":
            self._in_head = False
            self._head_closed = True
        elif tag == "title" and self.title is None:
            self._in_title = True
            self.title = ""
        elif tag == "meta":
            self.metas.append(a)
        elif tag == "link":
            self.links.append(a)
        elif tag == "img":
            a["_index"] = len(self.images)
            a["_chrome"] = any(t in ("nav", "header", "footer", "aside") for t in self._stack)
            a["_in_main"] = "main" in self._stack
            self.images.append(a)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._cur_heading = [int(tag[1]), ""]
        elif tag == "a":
            self._cur_anchor = [a.get("href"), a.get("rel", ""), ""]
        elif tag == "script":
            self._cur_script = {"attrs": a, "in_head": self._in_head and not self._head_closed, "content": ""}
            self._skip_text += 1
        elif tag in ("style", "noscript", "template", "svg"):
            self._skip_text += 1
        if tag not in VOID:
            self._stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "head":
            self._in_head = False
            self._head_closed = True
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6") and self._cur_heading:
            self.headings.append((self._cur_heading[0], " ".join(self._cur_heading[1].split())))
            self._cur_heading = None
        elif tag == "a" and self._cur_anchor:
            self.anchors.append((self._cur_anchor[0], self._cur_anchor[1], " ".join(self._cur_anchor[2].split())))
            self._cur_anchor = None
        elif tag == "script":
            if self._cur_script is not None:
                self.scripts.append(self._cur_script)
                self._cur_script = None
            self._skip_text = max(0, self._skip_text - 1)
        elif tag in ("style", "noscript", "template", "svg"):
            self._skip_text = max(0, self._skip_text - 1)
        if tag in self._stack:
            while self._stack and self._stack.pop() != tag:
                pass

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._cur_script is not None:
            self._cur_script["content"] += data
            return
        if self._skip_text:
            return
        if self._cur_heading is not None:
            self._cur_heading[1] += data
        if self._cur_anchor is not None:
            self._cur_anchor[2] += data
        if not self._in_head:
            self.text_parts.append(data)
            if not any(t in ("nav", "header", "footer", "aside") for t in self._stack):
                self.content_parts.append(data)

    def meta(self, name: str = None, prop: str = None) -> Optional[str]:
        for m in self.metas:
            if name and m.get("name", "").lower() == name.lower():
                return m.get("content", "")
            if prop and m.get("property", "").lower() == prop.lower():
                return m.get("content", "")
        return None

    def link_rel(self, rel: str):
        return [l for l in self.links if rel in l.get("rel", "").lower().split()]

    @property
    def word_count(self) -> int:
        return len(re.findall(r"\w+", " ".join(self.text_parts), re.UNICODE))

# ------------------------------------------------------------------------------------ Findings


def blocking_scripts(scripts):
    """src of <head> scripts that block rendering. async/defer, type=module (deferred) and nomodule
    (legacy polyfill that module-capable browsers never fetch, e.g. Next.js) do not block."""
    return [s["attrs"].get("src") for s in scripts
            if s["in_head"] and s["attrs"].get("src")
            and not any(k in s["attrs"] for k in ("async", "defer", "nomodule"))
            and s["attrs"].get("type", "").lower() != "module"]


def _looks_like_url(value: str) -> bool:
    v = value.strip().lower()
    return v.startswith(("/", "http://", "https://", "//", "?")) or "." in v.split("/")[0]


@dataclass
class Finding:
    severity: str
    practices: str
    message: str
    url: str = ""
    evidence: str = ""


@dataclass
class PageResult:
    url: str
    final_url: str
    status: object
    depth: int = 0
    title: str = ""
    description: str = ""
    canonical: str = ""
    noindex: bool = False
    h1: list = field(default_factory=list)
    words: int = 0
    elapsed_ms: int = 0
    internal_links: list = field(default_factory=list)
    external_links: list = field(default_factory=list)
    jsonld_types: list = field(default_factory=list)
    rendered: dict = field(default_factory=dict)
    html_parsed: bool = False
    lang: str = ""
    content_signals: dict = field(default_factory=dict)


class Renderer:
    """Optional headless Chromium (Playwright) to compare the served HTML with the rendered DOM."""

    def __init__(self, ua: str, timeout: float, wait_ms: int = 1500, scope: Optional[NetworkScope] = None):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError("--render needs Playwright: pip install playwright && python -m playwright install chromium") from None
        self.timeout_ms = int(timeout * 1000)
        self.wait_ms = wait_ms
        self._pw = sync_playwright().start()
        exe = os.environ.get("SEO_PRO_CHROMIUM") or None
        try:
            self._browser = self._pw.chromium.launch(executable_path=exe) if exe else self._pw.chromium.launch()
        except Exception as e:
            self._pw.stop()
            raise RuntimeError(f"Chromium could not start ({type(e).__name__}); install the Playwright browser or rerun without --render") from None
        self._ctx = self._browser.new_context(user_agent=ua, viewport={"width": 412, "height": 915},
                                              service_workers="block", accept_downloads=False)
        self.scope = scope or NetworkScope()
        self.blocked = 0
        self.blocked_origins: Counter = Counter()
        self._ctx.route("**/*", self._route)
        if hasattr(self._ctx, "route_web_socket"):
            self._ctx.route_web_socket("**/*", lambda ws: ws.close())

    def _route(self, route):
        """Fetch every request here, hop by hop: Chromium would follow redirects without asking again."""
        req = route.request
        try:
            if req.method not in ("GET", "HEAD"):
                self.blocked += 1
                return route.abort()
            if req.resource_type in ("media", "eventsource"):  # endless streams; they don't change the DOM
                return route.abort()
            main_page = req.is_navigation_request() and req.frame.parent_frame is None
            check = self.scope.check if main_page else self.scope.check_resource
            current = req.url
            for _ in range(11):
                try:
                    check(current)
                except ResolveError:
                    return route.abort()  # it would fail in any browser too
                except ScopeError:
                    self.blocked += 1
                    self.blocked_origins["{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(current))] += 1
                    return route.abort()
                resp = route.fetch(url=current, max_redirects=0, timeout=self.timeout_ms)
                loc = resp.headers.get("location")
                if resp.status not in (301, 302, 303, 307, 308) or not loc:
                    return route.fulfill(response=resp)
                current = urllib.parse.urljoin(current, loc)
                if main_page:
                    # The page itself must know its real address, so the browser is sent there with a
                    # new navigation, which comes back through this same check.
                    self.scope.check(current)
                    return route.fulfill(status=200, content_type="text/html", body="<script>location.replace("
                                         + json.dumps(current).replace("<", "\\u003c") + ")</script>")
            route.abort()
        except ScopeError:
            self.blocked += 1
            self.blocked_origins["{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(current))] += 1
            route.abort()
        except Exception:  # the page closed or the resource failed: same as a failed load
            try:
                route.abort()
            except Exception:
                pass

    def render(self, url: str) -> tuple[str, str]:
        self.scope.check(url)
        self.blocked = 0
        self.blocked_origins.clear()
        page = self._ctx.new_page()
        try:
            try:
                page.goto(url, wait_until="networkidle", timeout=self.timeout_ms)
            except Exception:  # analytics/long-polling never go idle: use what has rendered so far
                pass
            page.wait_for_timeout(self.wait_ms)
            self.scope.check(page.url)
            return page.content(), page.url
        finally:
            page.close()

    def close(self):
        for fn in (self._ctx.close, self._browser.close, self._pw.stop):
            try:
                fn()
            except Exception:
                pass


def page_signals(p: "PageParser", base: str, raw_html: str = "") -> dict:
    """The SEO-relevant signals of a parsed document, for raw vs rendered comparison."""
    host = urllib.parse.urlsplit(base).hostname
    links = set()
    for href, _rel, _txt in p.anchors:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            continue
        u = urllib.parse.urljoin(base, href).split("#")[0]
        if urllib.parse.urlsplit(u).hostname == host:
            links.add(norm(u))
    canon = next((l.get("href") for l in p.link_rel("canonical") if l.get("href")), "")
    robots = " ".join(filter(None, [p.meta(name="robots"), p.meta(name="googlebot")])).lower()
    types = []
    for s in p.scripts:
        if s["attrs"].get("type", "").lower() == "application/ld+json":
            try:
                types += jsonld_types(json.loads(s["content"].strip()))
            except json.JSONDecodeError:
                pass
    return {"title": " ".join((p.title or "").split()), "description": " ".join((p.meta(name="description") or "").split()),
            "canonical": norm(urllib.parse.urljoin(base, canon)) if canon else "", "noindex": bool({"noindex", "none"} & robots_directives(p, "", ("googlebot",))),
            "h1": [h for lvl, h in p.headings if lvl == 1], "words": p.word_count, "links": links,
            "jsonld": sorted(set(types))}


class Audit:
    def __init__(self, ua: str, timeout: float):
        self.ua = ua
        self.timeout = timeout
        self.findings: list[Finding] = []
        self.pages: dict[str, PageResult] = {}
        self.site: dict = {}
        self._analyzed_finals: set[str] = set()
        self._entities_checked: set[str] = set()
        self._lazy_reported: set[str] = set()
        self.delay = 0.0
        self.renderer: Optional[Renderer] = None
        self.scope = NetworkScope()
        self.content_signals = False

    def fetch(self, url, **kwargs):
        return fetch(url, self.ua, self.timeout, scope=self.scope, **kwargs)

    def fetch_follow(self, url):
        return fetch_follow(url, self.ua, self.timeout, scope=self.scope)

    def add(self, severity, practices, message, url="", evidence=""):
        self.findings.append(Finding(severity, practices, message, url, str(evidence)[:300]))

    # ------------------------------------------------------------------ site-level
    def check_variants(self, start_url: str):
        p = urllib.parse.urlsplit(start_url)
        host = p.hostname or ""
        if _is_local(host) or re.fullmatch(r"[\d.]+", host):
            return
        bare = host[4:] if host.startswith("www.") else host
        variants = [f"{s}://{h}/" for s in ("http", "https") for h in (bare, "www." + bare)]
        finals = {}
        for v in variants:
            r, chain = self.fetch_follow(v)
            hops = len(chain) - 1
            finals[v] = (r.url if not r.error else None, chain)
            if r.error:
                if v.startswith("https://"):
                    self.add("warning", "8", "HTTPS variant unreachable (certificate or DNS)", v, r.error)
                continue
            if hops > 1:
                self.add("warning", "8, 23", f"This variant needs {hops} hops to reach the canonical URL (should be 1)",
                         v, " → ".join(f"{u} [{s}]" for u, s in chain))
            if r.url.startswith("http://") and r.status == 200:
                self.add("critical", "8", "Content served over HTTP without redirecting to HTTPS", v)
        targets = {f[0].rstrip("/") for f in finals.values() if f[0]}
        if len(targets) > 1:
            self.add("critical", "8, 18, 23", "http/https/www variants do not converge on a single canonical URL",
                     start_url, "; ".join(sorted(targets)))
        self.site["variants"] = {k: [f"{u} [{s}]" for u, s in v[1]] for k, v in finals.items()}

    def check_redirect_map(self, path: str, base: str = ""):
        """Validate a migration redirect map (playbooks/migrations.md M5, M7, M8).

        CSV columns: old_url,new_url[,expected_status]. Empty new_url = page retired (expect 404/410);
        new_url equal to old_url = unchanged (expect 200). Relative URLs are resolved against base."""
        rows = []
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for rec in csv.reader(fh):
                if not rec or not rec[0].strip() or rec[0].strip().startswith("#"):
                    continue
                # Header row in any language (old_url, origen, source…): skip it if it is not a URL
                if not rows and not _looks_like_url(rec[0]) and (len(rec) < 2 or not _looks_like_url(rec[1])):
                    continue
                old = urllib.parse.urljoin(base, rec[0].strip()) if base else rec[0].strip()
                new = rec[1].strip() if len(rec) > 1 else ""
                new = urllib.parse.urljoin(base or old, new) if new else ""
                exp = rec[2].strip() if len(rec) > 2 and rec[2].strip() else ""
                rows.append((old, new, exp))
        # The supplied migration map is explicit input, unlike redirects discovered on a crawled page.
        for old, new, _exp in rows:
            self.scope.authorize(old)
            if new:
                self.scope.authorize(new)
        olds = Counter(norm_strict(o) for o, _n, _e in rows)
        dup = [o for o, c in olds.items() if c > 1]
        if dup:
            self.add("warning", "M5", f"{len(dup)} old URLs appear more than once in the redirect map", path, ", ".join(dup[:3]))
        moved = {norm_strict(o) for o, n, _e in rows if n and norm_strict(n) != norm_strict(o)}
        chained = sorted({n for o, n, _e in rows if n and norm_strict(n) in moved and norm_strict(n) != norm_strict(o)})
        if chained:
            self.add("warning", "M5, M8", f"{len(chained)} destinations are themselves old URLs in the map (planned chains)",
                     path, ", ".join(chained[:3]))
        results, counts = [], Counter()
        for old, new, exp in rows:
            r, chain = self.fetch_follow(old)
            first = chain[0][1] if chain else None
            hops = sum(1 for _u, s in chain if isinstance(s, int) and s in (301, 302, 303, 307, 308))
            loop = any(s == "LOOP" for _u, s in chain)
            final_url, final_status = (r.url, r.status) if not r.error else (old, f"ERROR {r.error}")
            problems = []
            retire = not new
            unchanged = bool(new) and norm_strict(new) == norm_strict(old)
            if loop:
                problems.append(("critical", "M8", "redirect loop"))
            elif r.error:
                problems.append(("critical", "M8", f"could not verify redirect destination: {r.error}"))
            elif retire:
                if final_status not in (404, 410) and (not exp or str(final_status) != exp):
                    if hops and urllib.parse.urlsplit(final_url).path in ("", "/"):
                        problems.append(("warning", "M7", "retired URL redirects to the home page (soft-404 risk)"))
                    elif final_status == 200 and not hops:
                        problems.append(("warning", "M7", "retired URL still returns 200"))
                    elif hops:
                        problems.append(("info", "M7", "retired URL redirects; confirm the destination is a true equivalent"))
            elif unchanged:
                if final_status != 200 or hops:
                    problems.append(("critical", "M14", f"unchanged URL no longer returns 200 directly ({first} → {final_status})"))
            else:
                if not hops:
                    problems.append(("critical", "M7", f"no redirect (returns {first})"))
                else:
                    if first in (302, 303, 307):
                        problems.append(("warning", "23, B5, M8", f"temporary redirect ({first}) for a permanent move"))
                    if hops > 1:
                        problems.append(("warning", "23, M8", f"{hops} hops instead of 1"))
                    if norm_strict(final_url) != norm_strict(new):
                        sev = "critical"
                        if urllib.parse.urlsplit(final_url).path in ("", "/") and urllib.parse.urlsplit(new).path not in ("", "/"):
                            problems.append((sev, "M7", "lands on the home page instead of the mapped destination (soft-404 risk)"))
                        else:
                            problems.append((sev, "M7", "lands on an unexpected destination"))
                    if final_status != 200:
                        problems.append(("critical", "M7, 9", f"destination returns {final_status}"))
                if exp and str(first) != exp:
                    problems.append(("warning", "M8", f"expected first status {exp}, got {first}"))
            status = "ok" if not problems else max(problems, key=lambda x: -SEVERITY_ORDER[x[0]])[0]
            counts[status] += 1
            results.append({"old": old, "expected": new or "(retired)", "first": first, "hops": hops,
                            "final": final_url, "final_status": final_status,
                            "problems": "; ".join(m for _s, _p, m in problems)})
            for sev, prac, msg in problems:
                self.add(sev, prac, f"[Redirect map] {msg}", old, f"→ {final_url} [{final_status}]")
        self.site["redirect_map"] = {"file": path, "rows": len(rows), "counts": dict(counts), "results": results}

    def check_robots(self, base: str) -> list[str]:
        url = urllib.parse.urljoin(base, "/robots.txt")
        r = self.fetch(url)
        info = {"url": url, "status": r.status or r.error}
        sitemaps: list[str] = []
        if r.error or r.status >= 500:
            self.add("critical", "4", "robots.txt returns a server error: Google may pause crawling the site", url,
                     r.error or r.status)
            self.site["robots"] = info
            return sitemaps
        if r.status in (301, 302, 307, 308):
            r, _ = self.fetch_follow(url)
        if r.status == 404:
            self.add("info", "4", "No robots.txt (Google treats this as 'allow everything')", url)
            self.site["robots"] = info
            return sitemaps
        if r.status != 200 or r.error or r.truncated:
            self.add("info", "4", "robots.txt could not be fully evaluated; access rules not verified", url, r.error or r.status)
            self.site["robots"] = info
            return sitemaps
        text = decode_body(r)
        groups = parse_robots(text)
        sitemaps = re.findall(r"(?im)^\s*sitemap\s*:\s*(\S+)", text)
        relative = [s for s in sitemaps if not re.match(r"https?://", s, re.I)]
        if relative:
            self.add("warning", "2, 4", "Sitemap line in robots.txt is not an absolute URL (the protocol requires one; some "
                     "crawlers ignore it)", url, ", ".join(relative[:3]))
            sitemaps = [urllib.parse.urljoin(url, s) for s in sitemaps]
        info["sitemaps"] = sitemaps
        star = groups.get("*", [])
        gbot = groups.get("googlebot", star)
        path = urllib.parse.urlsplit(base).path or "/"
        query = urllib.parse.urlsplit(base).query
        if query:
            path += "?" + query
        g_scope = robots_scope(gbot)
        info["verified_rules"] = True
        info["googlebot_scope"] = g_scope
        info["rules_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if g_scope == "blocked":
            self.add("critical", "4", "robots.txt blocks the ENTIRE site for Googlebot (Disallow: /)", url)
        elif g_scope == "mostly blocked":
            self.add("warning" if robots_path_allowed(gbot, path) else "critical", "4",
                     "robots.txt blocks the site for Googlebot (Disallow: /) except the paths it allows", url, allowed_paths(gbot))
        for res in ("/_next/example.js", "/static/example.css", "/assets/example.js", "/wp-content/example.js", "/wp-includes/example.js"):
            if g_scope == "allowed" and not robots_path_allowed(gbot, res):
                self.add("critical", "4", f"robots.txt may block resources needed for rendering ({res})", url)
                break
        ai = {}
        for bot in AI_BOTS:
            rules = groups.get(bot.lower(), star)
            ai[bot] = robots_scope(rules)
        info["bots"] = ai
        if g_scope == "allowed" and not robots_path_allowed(gbot, path):
            self.add("warning", "4", "robots.txt disallows the audited path for Googlebot", base, path)
        blocked_search = [b for b in SEARCH_AI_BOTS if ai.get(b) in ("blocked", "mostly blocked")]
        if blocked_search:
            self.add("warning", "37, A2", "AI search agents blocked by declared robots rules; access and citations may be limited (confirm intent and actual crawler behaviour)",
                     url, ", ".join(blocked_search))
        bbot = groups.get("bingbot", star)
        b_scope = robots_scope(bbot)
        info["bingbot_scope"] = b_scope
        if b_scope == "blocked":
            self.add("critical", "B4", "[Bing] robots.txt blocks Bingbot entirely (also removes the site from Copilot)", url)
        elif b_scope == "mostly blocked":
            self.add("warning" if robots_path_allowed(bbot, path) else "critical", "B4",
                     "[Bing] robots.txt blocks the site for Bingbot (also affects Copilot) except the paths it allows", url, allowed_paths(bbot))
        elif not robots_path_allowed(bbot, path):
            self.add("warning", "B4", "[Bing] robots.txt disallows the audited path for Bingbot", base, path)
        delays = {ua: v for ua, rules in groups.items() for k, v in rules if k == "crawl-delay"}
        for ua, v in delays.items():
            self.add("warning" if ua in ("bingbot", "*") else "info", "B6",
                     f"[Bing] crawl-delay {v} for '{ua}': Bingbot honours it and it overrides BWT Crawl Control", url)
        info["crawl_delay"] = delays
        if not sitemaps:
            self.add("warning", "2", "robots.txt does not declare the sitemap (Sitemap: line)", url)
        self.site["robots"] = info
        return sitemaps

    def check_sitemaps(self, base: str, sitemaps: list[str], sample: int = 25) -> list[str]:
        if not sitemaps:
            sitemaps = [urllib.parse.urljoin(base, "/sitemap.xml")]
        urls: list[str] = []
        seen_maps = set()
        queue = deque(sitemaps)
        while queue and len(seen_maps) < 30:
            sm = queue.popleft()
            if sm in seen_maps:
                continue
            seen_maps.add(sm)
            r, _chain = self.fetch_follow(sm)
            if r.error or r.status != 200:
                if r.error and r.error.startswith("scope:"):
                    self.add("info", "2", "Sitemap not fetched (outside allowed network scope)", sm, r.error)
                else:
                    self.add("critical" if len(seen_maps) == 1 else "warning", "2", "Sitemap unreachable", sm, r.error or r.status)
                continue
            body = r.body
            if r.truncated:
                self.add("warning", "2", "Sitemap exceeds the audit's body cap; contents not fully verified", sm)
                continue
            if body.startswith(b"\x1f\x8b"):
                try:
                    body, cut = _gunzip(body)
                except ValueError as e:
                    self.add("warning", "2", "Invalid compressed sitemap", sm, e)
                    continue
                if cut:
                    self.add("warning", "2", "Compressed sitemap exceeds audit body cap; sample incomplete", sm)
                    continue
            if re.search(br"<!\s*(DOCTYPE|ENTITY)\b", body, re.I):
                self.add("warning", "2", "Sitemap contains unsupported DTD/entity declarations; not parsed", sm)
                continue
            try:
                root = ElementTree.fromstring(body)
            except ElementTree.ParseError as e:
                self.add("critical", "2", "Sitemap is not valid XML", sm, e)
                continue
            tag = root.tag.split("}")[-1]
            locs = [el.text.strip() for el in root.iter() if el.tag.split("}")[-1] == "loc" and el.text]
            if tag == "sitemapindex":
                queue.extend(locs)
            else:
                urls.extend(locs)
                lastmods = [el.text for el in root.iter() if el.tag.split("}")[-1] == "lastmod" and el.text]
                if lastmods and len(lastmods) > 5 and len(set(d[:10] for d in lastmods)) == 1:
                    self.add("warning", "2", "Every URL in the sitemap has the same lastmod (Google stops trusting it)",
                             sm, lastmods[0])
                if any(el.tag.split("}")[-1] in ("priority", "changefreq") for el in root.iter()):
                    self.add("info", "2", "Sitemap uses priority/changefreq: Google ignores them", sm)
        self.site["sitemap"] = {"files": sorted(seen_maps), "url_count": len(urls)}
        if not urls:
            return urls
        start_host = urllib.parse.urlsplit(base).hostname
        foreign = [u for u in urls if urllib.parse.urlsplit(u).hostname != start_host]
        if foreign:
            self.add("warning", "2, 18", f"{len(foreign)} sitemap URLs are on a different host than the audited one",
                     base, foreign[0])
        bad, redirected_only = [], []
        step = max(1, len(urls) // sample)
        for u in urls[::step][:sample]:
            r = self.fetch(u)
            if r.error and r.error.startswith("scope:"):
                self.add("info", "2", "Sitemap URL not fetched (outside allowed network scope)", u, r.error)
                continue
            if r.error or r.status != 200:
                bad.append(f"{u} [{r.status or r.error}]")
                if not r.error and 300 <= r.status < 400:
                    redirected_only.append(u)
        if bad:
            sev = "critical" if len(bad) - len(redirected_only) > 2 else "warning"
            self.add(sev, "2",
                     f"{len(bad)} URLs from a sitemap sample don't return 200 (sitemaps should only list canonical 200 URLs)",
                     base, "; ".join(bad[:5]))
        return urls

    # ------------------------------------------------------------------ page-level
    def audit_page(self, url: str, depth: int = 0, deep_checks: bool = False) -> Optional[PageResult]:
        r, chain = self.fetch_follow(url)
        final = r.url
        pr = PageResult(url=url, final_url=final, status=r.status if not r.error else f"ERROR {r.error}",
                        depth=depth, elapsed_ms=int(r.elapsed * 1000))
        self.pages[url] = pr
        if r.error:
            if r.error.startswith("scope:") and depth == 0 and len(chain) > 1:
                self.add("warning", "9, 23", "The URL redirects outside the audited site, so its destination was NOT audited: "
                         "audit that URL, or add --allow-origin if it is yours", url, " → ".join(f"{u} [{st}]" for u, st in chain))
            elif r.error.startswith("scope:"):
                self.add("info", "9", "Page not fetched (outside allowed network scope)", url, r.error)
            else:
                self.add("critical", "9, 131", "Page could not be fetched", url, r.error)
            return pr
        hops = len(chain) - 1
        temp = [u for u, st in chain if st in (302, 307)]
        if temp:
            self.add("warning", "23, B5", "[Bing] Temporary redirect (302/307): Bing expects 301/308 unless the change lasts under ~2 days",
                     url, " → ".join(f"{u} [{st}]" for u, st in chain))
        if hops > 1:
            self.add("warning", "23", f"Redirect chain of {hops} hops", url, " → ".join(f"{u} [{s}]" for u, s in chain))
        if r.status >= 500:
            self.add("critical", "131", f"Server error {r.status}", url)
            return pr
        if 300 <= r.status < 400:
            self.add("warning", "23", f"Unresolved redirect response ({r.status})", url)
            return pr
        if r.status >= 400:
            if depth == 0:
                self.add("critical", "9", f"Page returns {r.status}", url)
            return pr
        if norm(final) in self._analyzed_finals:
            return pr  # already analysed via another URL (redirect): don't duplicate findings
        self._analyzed_finals.add(norm(final))
        ctype = r.header("content-type")
        if "html" not in ctype.lower():
            header_parser = PageParser()
            google = robots_directives(header_parser, r.header("x-robots-tag"), ("googlebot",))
            bing = robots_directives(header_parser, r.header("x-robots-tag"), ("bingbot", "msnbot"))
            pr.noindex = bool({"noindex", "none"} & google)
            if pr.noindex:
                self.add("warning", "21", "Non-HTML resource has X-Robots-Tag noindex for Google", url)
            if {"noindex", "none"} & bing and not pr.noindex:
                self.add("warning", "21, B4", "Non-HTML resource has X-Robots-Tag noindex for Bing", url)
            return pr
        html = decode_body(r)
        # Googlebot crawls only the first 2 MB of each file for Google Search, measured uncompressed
        # (developers.google.com/search/docs/crawling-indexing/googlebot, checked 2026-11-28).
        if len(r.body) > GOOGLEBOT_HTML_LIMIT:
            self.add("warning", "126, 6", "HTML is larger than 2 MB (uncompressed): Googlebot only crawls the first 2 MB of each "
                     "HTML file for Google Search, so what lies beyond is not considered for indexing, and the page is very heavy "
                     "for users", url)
        if r.truncated:
            self.add("info", "126", "HTML truncated at audit body cap; absence findings may be inconclusive", url)
        p = PageParser()
        try:
            p.feed(html)
            pr.html_parsed = not r.truncated
            pr.lang = (p.html_lang or "").strip().lower()
        except Exception as e:  # badly broken HTML
            self.add("warning", "25", "The HTML could not be fully parsed", url, e)

        # ---- indexability
        robots_meta = " ".join(m.get("content", "") for m in p.metas if m.get("name", "").lower() in ("robots", "googlebot"))
        xrobots = r.header("x-robots-tag")
        google = robots_directives(p, xrobots, ("googlebot",))
        bing = robots_directives(p, xrobots, ("bingbot", "msnbot"))
        pr.noindex = bool({"noindex", "none"} & google)
        if pr.noindex:
            sev = "critical" if depth == 0 else "warning"
            self.add(sev, "4, 21, 120", "Page has noindex (meta robots or X-Robots-Tag) for Google", url, robots_meta or xrobots)
        if {"noindex", "none"} & bing and not pr.noindex:
            self.add("warning", "B4, 21", "[Bing] Page has noindex for Bing only", url)
        if not ({"noindex", "none"} & bing):
            if "noarchive" in bing:
                self.add("warning", "37, B8", "[Bing] noarchive: content is excluded from Copilot answers and grounding", url)
            if "nocache" in bing:
                self.add("warning", "37, B8", "[Bing] nocache: Copilot may only use URL, title and snippet", url)
            if "nosnippet" in bing or "data-nosnippet" in html:
                self.add("info", "B8", "[Bing] nosnippet/data-nosnippet: no captions in Bing and weaker Copilot citations", url)
        canon = p.link_rel("canonical")
        if not canon:
            self.add("warning", "18", "Missing rel=canonical", url)
        else:
            href = canon[0].get("href", "")
            pr.canonical = urllib.parse.urljoin(final, href)
            if len(canon) > 1:
                self.add("critical", "18", "Multiple rel=canonical tags on the page", url)
            if not re.match(r"https?://", href):
                self.add("warning", "18", "Canonical is not an absolute URL", url, href)
            if norm(pr.canonical) != norm(final):
                self.add("info" if not pr.noindex else "warning", "18",
                         "Canonical points to another URL (only correct for an intentional duplicate)", url,
                         pr.canonical)
            if pr.canonical.startswith("http://") and final.startswith("https://"):
                self.add("critical", "8, 18", "Canonical points to http:// on an https page", url, pr.canonical)

        # ---- title / description
        title = " ".join((p.title or "").split())
        pr.title = title
        if not title:
            self.add("critical", "56", "Missing <title>", url)
        elif len(title) < 25:
            self.add("info", "56", f"Short title ({len(title)} characters): review whether it describes the page clearly; length alone is not a defect", url, title)
        elif len(title) > 65:
            self.add("info", "56", f"Long title ({len(title)} characters): truncation depends on the result layout; keep the main topic first", url, title)
        desc = " ".join((p.meta(name="description") or "").split())
        pr.description = desc
        if not desc:
            self.add("warning", "56", "Missing meta description", url)
        elif len(desc) < 50 or len(desc) > 320:
            self.add("info", "56", f"Meta description of {len(desc)} characters: review usefulness (heuristic ~140–160); engines may choose page text instead", url, desc)
        if p.meta(name="keywords"):
            self.add("info", "myths", "Uses meta keywords: ignored by Google and Bing; stuffing can be a Bing spam signal", url)

        # ---- headings
        h1s = [t for lvl, t in p.headings if lvl == 1]
        pr.h1 = h1s
        if not h1s:
            self.add("info", "43", "No H1: review whether the page has a clear main heading and outline", url)
        elif len(h1s) > 1:
            self.add("info", "43", f"{len(h1s)} H1 headings: check the outline is clear (not inherently an SEO defect)", url, " | ".join(h1s[:3]))
        prev = 0
        for lvl, txt in p.headings:
            if prev and lvl > prev + 1:
                self.add("info", "44", f"Heading level skipped H{prev} → H{lvl}", url, txt[:80])
                break
            prev = lvl

        # ---- language, viewport, hreflang, social, favicon
        if not p.html_lang:
            self.add("warning", "35, 136", "Missing lang attribute on <html>", url)
        if not p.meta(name="viewport"):
            self.add("critical", "7", "Missing meta viewport (not mobile-friendly)", url)
        elif "user-scalable=no" in (p.meta(name="viewport") or "").replace(" ", "").lower():
            self.add("warning", "7, 35", "Viewport disables zoom (user-scalable=no)", url)
        alts = [l for l in p.link_rel("alternate") if l.get("hreflang")]
        if alts:
            langs = [l["hreflang"].lower() for l in alts]
            if "x-default" not in langs:
                self.add("info", "137", "hreflang without x-default", url)
            if not any(norm(urllib.parse.urljoin(final, l.get("href", ""))) == norm(final) for l in alts):
                self.add("warning", "137", "hreflang set does not reference the page itself", url)
            for lg in langs:
                if lg in ("en-uk", "es-eu", "en-eu") or not re.fullmatch(r"x-default|[a-z]{2,3}(-[a-z]{4})?(-([a-z]{2}|\d{3}))?", lg):
                    self.add("warning", "137", f"Invalid hreflang code: {lg}", url)
        if depth == 0 and deep_checks:
            has_meta = bool(p.meta(name="msvalidate.01"))
            bsa = self.fetch(urllib.parse.urljoin(final, "/BingSiteAuth.xml"))
            has_file = bsa.status == 200 and b"<user>" in bsa.body.lower()
            self.site["bing_verification"] = {"msvalidate.01": has_meta, "BingSiteAuth.xml": has_file}
            if not (has_meta or has_file):
                self.add("info", "5, B1", "[Bing] No msvalidate.01 meta or BingSiteAuth.xml found (fine if verified by DNS or GSC import)", url)
        if depth == 0:
            if not p.meta(prop="og:title") or not p.meta(prop="og:image"):
                self.add("info", "70", "Missing Open Graph tags (og:title / og:image)", url)
            if not (p.link_rel("icon") or p.link_rel("shortcut")):
                self.add("info", "34", "No favicon declared with <link rel=icon>", url)

        # ---- JSON-LD
        jsonld_blocks = []
        for s in p.scripts:
            if s["attrs"].get("type", "").lower() == "application/ld+json":
                raw = s["content"].strip()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError as e:
                    self.add("critical", "59", "JSON-LD is invalid JSON (Google ignores it)", url, e)
                    continue
                pr.jsonld_types.extend(jsonld_types(data))
                jsonld_blocks.append(data)
        types_lower = {t.lower() for t in pr.jsonld_types}
        if jsonld_blocks:
            self.check_entities(url, jsonld_blocks, p)
        if depth == 0 and not types_lower & {"organization", "localbusiness", "corporation", "store",
                                              "professionalservice", "onlinestore", "website"}:
            self.add("info", "38", "Start page declares no Organization/WebSite JSON-LD", url)
        if "faqpage" in types_lower:
            self.add("info", "47, 59", "FAQPage markup no longer yields Google FAQ rich results (retired 7 May 2026); keep only if it accurately describes visible Q&A and serves another use", url)
        if "howto" in types_lower:
            self.add("info", "59", "HowTo: Google retired this rich result in 2023", url)

        # ---- images
        imgs = p.images
        no_alt = [i.get("src", "")[:80] for i in imgs if "alt" not in i]
        if no_alt:
            self.add("warning", "35, 58", f"{len(no_alt)} images without an alt attribute", url, ", ".join(no_alt[:3]))
        no_dims = [i.get("src", "")[:80] for i in imgs
                   if not (i.get("width") and i.get("height")) and "aspect-ratio" not in i.get("style", "")
                   and not i.get("src", "").startswith("data:")]
        if no_dims:
            self.add("warning", "14", f"{len(no_dims)} images without width/height (CLS risk)", url,
                     ", ".join(no_dims[:3]))
        content_imgs = [i for i in imgs if not i.get("src", "").startswith("data:")]
        main_imgs = [i for i in content_imgs if i.get("_in_main")]
        content_imgs = main_imgs or [i for i in content_imgs if not i.get("_chrome")]
        lazy_src = content_imgs[0].get("src", "") if content_imgs else ""
        if (content_imgs and content_imgs[0].get("loading", "").lower() == "lazy"
                and lazy_src not in self._lazy_reported):
            self._lazy_reported.add(lazy_src)
            self.add("warning", "13, 70", "The document's first image has loading=lazy (delays LCP if it is the LCP image)",
                     url, content_imgs[0].get("src", "")[:100])

        # ---- render-blocking scripts
        blocking = blocking_scripts(p.scripts)
        if blocking:
            self.add("warning", "15", f"{len(blocking)} synchronous scripts in <head> block rendering", url,
                     ", ".join(b[:80] for b in blocking[:3]))

        # ---- content without JS / DOM size
        pr.words = p.word_count
        if self.content_signals and pr.html_parsed:
            # Opt-in, bounded lexical representation of served HTML only, never raw page text.
            words = re.findall(r"[^\W\d_]{3,48}", " ".join(p.content_parts).casefold(), re.UNICODE)
            stop = set("the and for with from this that are was have has your you our can will not all more about what how when into other los las una unos unas del para por con que como sus son más este esta estos estas sobre entre desde puede todo todos nuestro nuestra tus muy sin donde quien".split())
            terms = Counter(w for w in words if w not in stop)
            pr.content_signals = {"method": "served-lexical-v1", "word_count": len(words),
                                  "terms": dict(terms.most_common(100)),
                                  "sha256": hashlib.sha256(" ".join(words).encode("utf-8")).hexdigest()}
        if pr.words < 80 and not pr.noindex:
            self.add("critical" if depth == 0 else "warning", "25, 127",
                     f"Only {pr.words} words in the served HTML: content may depend on JavaScript", url)
        if p.element_count > 1400:
            self.add("warning", "126", f"Large DOM: {p.element_count} elements", url)
        elif p.element_count > 800:
            self.add("info", "126", f"DOM of {p.element_count} elements (Lighthouse warns above ~800)", url)

        # ---- links
        host = urllib.parse.urlsplit(final).hostname
        for href, rel, text in p.anchors:
            if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
                continue
            absu = urllib.parse.urljoin(final, href).split("#")[0]
            if urllib.parse.urlsplit(absu).scheme not in ("http", "https"):
                continue
            if urllib.parse.urlsplit(absu).hostname == host:
                pr.internal_links.append((absu, text, rel))
                if "nofollow" in rel.lower():
                    self.add("info", "82", "Internal link with nofollow", url, absu)
            else:
                pr.external_links.append((absu, text, rel))
        onclick_nav = len(re.findall(r"<(?:div|span|li)[^>]+onclick=[\"'][^\"']*(?:location|navigate|push)", html, re.I))
        if onclick_nav:
            self.add("warning", "25", f"{onclick_nav} elements navigate via onclick instead of <a href> (not crawlable)", url)

        # ---- raw HTML vs rendered DOM (optional)
        if self.renderer is not None:
            self.check_render(url, final, p)

        # ---- performance / headers (start page only)
        if deep_checks:
            self.check_headers(url, r)
        if r.elapsed > 1.8:
            self.add("warning", "6, 10, 11", f"Slow response: {int(r.elapsed*1000)} ms (TTFB + download from this machine)", url)
        return pr

    def check_render(self, url: str, final: str, p_raw: "PageParser"):
        """Compare what a non-rendering crawler sees with what a rendering one sees (practices 25, 127; A8)."""
        try:
            rendered_html, rendered_url = self.renderer.render(final)
        except Exception as e:
            self.add("info", "127", "Could not render the page in headless Chromium", url, f"{type(e).__name__}: {e}")
            return
        blocked, origins = self.renderer.blocked, self.renderer.blocked_origins
        if origins:
            self.add("warning", "127", "The render blocked non-public or out-of-scope destinations the page needs: the comparison "
                     "is incomplete (if they are yours, add --allow-origin)", url, ", ".join(f"{o} ({n})" for o, n in origins.most_common(10)))
        if blocked > sum(origins.values()):
            self.add("info", "127", "The render does not send POST or other write requests; content loaded that way is missing "
                     "from the comparison", url, f"{blocked - sum(origins.values())} request(s) blocked")
        p_r = PageParser()
        try:
            p_r.feed(rendered_html)
        except Exception:
            pass
        raw, ren = page_signals(p_raw, final), page_signals(p_r, rendered_url or final)
        pr = self.pages.get(url)
        diff = {}
        if norm(rendered_url or final) != norm(final):
            self.add("warning", "25, 127", "JavaScript changes the URL after load (client-side redirect): crawlers that don't "
                     "render stay on the original URL", url, f"{final} → {rendered_url}")
        if raw["noindex"] != ren["noindex"]:
            if raw["noindex"]:
                self.add("critical", "4, 127", "Served HTML has noindex but JavaScript removes it: Google may skip rendering a "
                         "noindex page, so it stays out of the index", url)
            else:
                self.add("critical", "4, 127", "JavaScript adds noindex after load: the page can drop out of Google once rendered", url)
            diff["noindex"] = [raw["noindex"], ren["noindex"]]
        if raw["canonical"] != ren["canonical"]:
            sev = "critical" if raw["canonical"] and ren["canonical"] else "warning"
            self.add(sev, "18, 127", "Canonical differs between served HTML and rendered DOM: conflicting signals; set it "
                     "server-side only", url, f"served: {raw['canonical'] or '—'} · rendered: {ren['canonical'] or '—'}")
            diff["canonical"] = [raw["canonical"], ren["canonical"]]
        if raw["title"] != ren["title"]:
            sev = "warning" if not raw["title"] else "info"
            self.add(sev, "56, 127", "Title is set or changed by JavaScript: non-rendering crawlers and AI agents see the "
                     "served one", url, f"served: {raw['title'][:80] or '—'} · rendered: {ren['title'][:80] or '—'}")
            diff["title"] = [raw["title"], ren["title"]]
        if raw["description"] != ren["description"] and not raw["description"]:
            self.add("info", "56, 127", "Meta description only exists after JavaScript", url, ren["description"][:120])
            diff["description"] = [raw["description"], ren["description"]]
        if ren["h1"] and not raw["h1"]:
            self.add("warning", "43, 127", "The H1 only exists after JavaScript", url, ren["h1"][0][:100])
            diff["h1"] = [raw["h1"], ren["h1"]]
        if ren["words"] >= 150 and ren["words"] > 2 * max(raw["words"], 1):
            share = 1 - raw["words"] / ren["words"]
            self.add("critical" if share > 0.7 else "warning", "25, 127, A8",
                     f"{share:.0%} of the visible text needs JavaScript ({raw['words']} words served vs {ren['words']} rendered): "
                     "most AI crawlers and some search engines won't see it", url)
            diff["words"] = [raw["words"], ren["words"]]
        only_js = ren["links"] - raw["links"]
        if len(only_js) >= 5 and len(only_js) > 0.3 * max(len(ren["links"]), 1):
            self.add("warning", "25, 82, 127", f"{len(only_js)} internal links only appear after JavaScript (of "
                     f"{len(ren['links'])}): crawlers that don't render can't discover those pages", url,
                     ", ".join(sorted(only_js)[:3]))
            diff["links_only_after_js"] = len(only_js)
        js_types = sorted(set(ren["jsonld"]) - set(raw["jsonld"]))
        if js_types:
            self.add("info", "59, 127", "Structured data injected by JavaScript: Google can read it after rendering, many "
                     "other consumers can't; prefer server-side JSON-LD", url, ", ".join(js_types))
            diff["jsonld_only_after_js"] = js_types
        summary = {"served_words": raw["words"], "rendered_words": ren["words"], "served_links": len(raw["links"]),
                   "rendered_links": len(ren["links"]), "differences": diff, "blocked_requests": blocked}
        if pr is not None:
            pr.rendered = summary
        self.site.setdefault("render", {})[url] = summary

    def check_entities(self, url: str, blocks: list, p: "PageParser"):
        """LocalBusiness and Product checks (verticals/local.md L15, verticals/ecommerce.md E7-E16)."""
        canon = next((l.get("href") for l in p.link_rel("canonical") if l.get("href")), "")
        key = norm(urllib.parse.urljoin(url, canon)) if canon else norm(url.split("?", 1)[0])
        if key in self._entities_checked:
            return  # parameter/duplicate URL of a page already checked
        self._entities_checked.add(key)
        visible = " ".join(p.text_parts)
        visible_digits = re.sub(r"\D", "", visible) + " " + " ".join(
            re.sub(r"\D", "", h or "") for h, _r, _t in p.anchors if (h or "").lower().startswith("tel:"))
        product_names = Counter()
        parent = {}
        for block in blocks:
            for node in jsonld_nodes(block):
                if "productgroup" in {t.lower() for t in _types(node)}:
                    hv = node.get("hasVariant") or []
                    for v in (hv if isinstance(hv, list) else [hv]):
                        if isinstance(v, dict):
                            parent[id(v)] = node
        for block in blocks:
            names_here = set()
            for node in jsonld_nodes(block):
                if not (set(node) - {"@type", "@id", "url", "sameAs", "@context"}):
                    continue  # a reference to an entity described elsewhere (e.g. a variant URL), not a description
                grp = parent.get(id(node))
                if grp:  # variants inherit group-level properties (Google product variants docs)
                    node = {**{k: grp[k] for k in ("name", "image", "brand", "description") if k in grp}, **node}
                types = {t.lower() for t in _types(node)}
                if types & LOCAL_TYPES or any(x.endswith("store") and x != "onlinestore" for x in types):
                    self._check_local(url, node, visible_digits)
                if types & ARTICLE_TYPES:
                    self._check_article(url, node, p)
                if types & PRODUCT_TYPES:
                    nm = str(node.get("name", "")).strip()
                    if nm and nm not in names_here:
                        names_here.add(nm)
                        product_names[nm] += 1
                    self._check_product(url, node, visible)
        dup = [n for n, c in product_names.items() if c > 1]
        if dup:
            self.add("warning", "71, E13, E19", f"The same Product is declared in {product_names[dup[0]]} separate JSON-LD blocks "
                     "(theme and plugin both emitting markup?)", url, dup[0][:100])

    def _check_local(self, url: str, node: dict, visible_digits: str):
        name = str(node.get("name", ""))[:60]
        addr = node.get("address")
        if isinstance(addr, list):
            addr = addr[0] if addr else None
        if not addr:
            self.add("info", "28, L5, L15", f"LocalBusiness '{name}' has no address (fine only for a service-area business that hides it)", url)
        elif isinstance(addr, dict):
            missing = [k for k in ("streetAddress", "addressLocality", "addressCountry") if not addr.get(k)]
            if missing:
                self.add("info", "L15", f"LocalBusiness '{name}' PostalAddress missing {', '.join(missing)}", url)
        tel = str(node.get("telephone", "") or "")
        if not tel:
            self.add("info", "28, L6, L15", f"LocalBusiness '{name}' has no telephone", url)
        else:
            d = re.sub(r"\D", "", tel)
            if len(d) >= 6 and d[-9:] not in visible_digits:
                self.add("warning", "L14, L15", "LocalBusiness telephone isn't visible on the page (markup must match visible content)", url, tel)
        if not (node.get("openingHoursSpecification") or node.get("openingHours")):
            self.add("info", "L6, L15", f"LocalBusiness '{name}' declares no opening hours", url)
        if node.get("aggregateRating") or node.get("review"):
            self.add("warning", "85, L15", "Self-serving review/rating markup on a LocalBusiness isn't eligible for review stars", url, name)

    def _check_article(self, url: str, node: dict, p: "PageParser"):
        missing = [k for k in ("headline", "datePublished", "author", "image") if not node.get(k)]
        if missing:
            self.add("info", "102, 147, P14", f"Article markup missing {', '.join(missing)} (descriptive only; not required for Top Stories)", url)
        dp, dm = str(node.get("datePublished", "")), str(node.get("dateModified", ""))
        if dp and dm and dm[:10] < dp[:10]:
            self.add("warning", "147, P2", "dateModified is earlier than datePublished", url, f"{dp} / {dm}")
        robots = (p.meta(name="robots") or "").lower()
        if "max-image-preview:large" not in robots and "noindex" not in robots:
            self.add("info", "P5, P15", "Article without max-image-preview:large (needed for large Discover previews)", url)
        if str(node.get("isAccessibleForFree", "")).lower() in ("false", "0") and not node.get("hasPart"):
            self.add("warning", "P16", "isAccessibleForFree=false without hasPart/cssSelector marking the gated section (paywall vs cloaking)", url)

    def _check_product(self, url: str, node: dict, visible: str):
        name = str(node.get("name", ""))[:60]
        if not node.get("name"):
            self.add("warning", "71, E13", "Product without name", url)
        if not node.get("image"):
            self.add("warning", "71, E11, E13", f"Product '{name}' without image (required for merchant listings)", url)
        if not any(node.get(k) for k in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14", "mpn", "isbn")):
            self.add("info", "E8", f"Product '{name}' has no GTIN/MPN (fine if none exists; never invent one)", url)
        offers = node.get("offers")
        if not offers:
            if not node.get("hasVariant"):
                self.add("info", "71, E13", f"Product '{name}' has no offers: at most a Product snippet, not a merchant listing", url)
            return
        for off in (offers if isinstance(offers, list) else [offers]):
            if not isinstance(off, dict):
                continue
            spec = off.get("priceSpecification")
            spec = (spec[0] if isinstance(spec, list) and spec else spec) or {}
            spec = spec if isinstance(spec, dict) else {}
            price = next((x for x in (off.get("price"), off.get("lowPrice"), spec.get("price")) if x not in (None, "")), None)
            if price is None:
                self.add("warning", "71, E12, E13", f"Product '{name}' offer without price", url)
            elif not _price_visible(price, visible):
                self.add("info", "E12, E16", f"Product '{name}' price {price} not found in the visible text (check page, markup and feed agree)", url)
            if not (off.get("priceCurrency") or spec.get("priceCurrency")):
                self.add("warning", "71, E13", f"Product '{name}' offer without priceCurrency", url)
            if not off.get("availability"):
                self.add("info", "71, E12, E17", f"Product '{name}' offer without availability", url)

    def check_headers(self, url: str, r: Response):
        h = r.headers
        final = r.url
        sec = {
            "strict-transport-security": ("8, 30", "Missing HSTS (Strict-Transport-Security)"),
            "x-content-type-options": ("30", "Missing X-Content-Type-Options: nosniff"),
            "referrer-policy": ("30", "Missing Referrer-Policy"),
        }
        is_https = final.startswith("https://")
        for k, (practices, msg) in sec.items():
            if k == "strict-transport-security" and not is_https:
                continue
            if k not in h:
                self.add("info", practices, msg, url)
        csp = h.get("content-security-policy", "")
        if "x-frame-options" not in h and "frame-ancestors" not in csp:
            self.add("info", "30", "No clickjacking protection (X-Frame-Options or CSP frame-ancestors)", url)
        if not csp:
            self.add("info", "29", "No Content-Security-Policy", url)
        if h.get("content-encoding", "").lower() not in ("gzip", "br", "zstd", "deflate") and len(r.body) > 2000:
            rb = self.fetch(url, extra_headers={"Accept-Encoding": "br, gzip"})
            if rb.header("content-encoding").lower() not in ("gzip", "br", "zstd", "deflate"):
                self.add("warning", "12", "HTML is not served compressed (gzip/brotli)", url)
        etag, lm = h.get("etag"), h.get("last-modified")
        self.site["cache"] = {"cache-control": h.get("cache-control", ""), "etag": bool(etag),
                              "last-modified": bool(lm), "cdn": cdn_hint(h)}
        if etag or lm:
            extra = {"If-None-Match": etag} if etag else {"If-Modified-Since": lm}
            rc = self.fetch(final, extra_headers=extra)
            self.site["cache"]["conditional_304"] = rc.status == 304
            if rc.status != 304:
                self.add("info", "125", f"Conditional request returns {rc.status} instead of 304", url)
        else:
            self.add("info", "125", "No ETag or Last-Modified (304 responses impossible)", url)
        probe = urllib.parse.urljoin(final, "/this-url-should-not-exist-" + str(int(time.time())))
        rp, pchain = self.fetch_follow(probe)
        redirected = len(pchain) > 1
        if not rp.error and rp.status == 200:
            msg = "Non-existent URLs redirect to a 200 page (soft 404)" if redirected else "Non-existent URLs return 200 (soft 404)"
            self.add("critical", "9, 26", msg, probe, " → ".join(f"{u} [{s}]" for u, s in pchain))
        elif redirected and not rp.error and rp.status in (404, 410):
            self.add("info", "9, 23", f"Non-existent URLs redirect ({pchain[0][1]}) before returning {rp.status} — "
                     "usually a trailing-slash rule; fine, though a direct 404 saves a hop", probe)

    def check_indexnow(self, base: str, key: str):
        url = urllib.parse.urljoin(base, f"/{key}.txt")
        r = self.fetch(url)
        ok = r.status == 200 and decode_body(r).strip() == key
        self.site["indexnow"] = {"key_file": url, "valid": ok}
        if not ok:
            self.add("warning", "5, B2", "[Bing] IndexNow key file missing or its content doesn't match the key", url,
                     r.error or r.status)

    # ------------------------------------------------------------------ crawl
    def crawl(self, start: str, limit: int, sitemap_urls: list[str]):
        first = self.pages.get(start)
        final_start = first.final_url if first else start
        start_host = urllib.parse.urlsplit(final_start).hostname  # follow the site the start URL redirects to
        q = deque([(start, 0)])
        seen = {norm(start), norm(final_start)}
        inbound = defaultdict(set)
        while q and len(self.pages) < limit:
            url, depth = q.popleft()
            pr = self.pages.get(url)
            if pr is None:
                if self.delay:
                    time.sleep(self.delay)
                pr = self.audit_page(url, depth)
            if not pr:
                continue
            pr.depth = depth
            for link, _text, _rel in pr.internal_links:
                inbound[norm(link)].add(url)
                if norm(link) in seen:
                    continue
                if urllib.parse.urlsplit(link).hostname != start_host:
                    continue
                if re.search(r"\.(pdf|jpe?g|png|gif|webp|avif|svg|zip|docx?|xlsx?|mp4|mp3)$", link, re.I):
                    continue
                seen.add(norm(link))
                q.append((link, depth + 1))
        self.analyze_crawl(inbound, sitemap_urls, len(self.pages) >= limit)

    def analyze_crawl(self, inbound, sitemap_urls, truncated):
        pages = list(self.pages.values())
        broken = [p for p in pages if (isinstance(p.status, int) and p.status >= 400) or isinstance(p.status, str)]
        for p in broken:
            refs = list(inbound.get(norm(p.url), []))[:3]
            self.add("warning", "9, 123", f"Broken internal link ({p.status})", p.url, "Linked from: " + ", ".join(refs))
        redirected = [p for p in pages if norm(p.url) != norm(p.final_url) and p.depth > 0]
        if redirected:
            self.add("warning", "24", f"{len(redirected)} internal links point to URLs that redirect", redirected[0].url,
                     "; ".join(f"{p.url} → {p.final_url}" for p in redirected[:5]))
        ok = [p for p in pages if p.status == 200 and not p.noindex]
        for attr, practices, label in (("title", "56", "titles"), ("description", "56", "meta descriptions")):
            c = Counter(getattr(p, attr) for p in ok if getattr(p, attr))
            dups = {k: v for k, v in c.items() if v > 1}
            if dups:
                k, v = max(dups.items(), key=lambda kv: kv[1])
                self.add("warning", practices + ", 46", f"{len(dups)} duplicate {label} across pages (most repeated: {v} times)",
                         "", k[:120])
        deep = [p for p in pages if p.depth > 3]
        if deep:
            self.add("info", "17", f"{len(deep)} pages more than 3 clicks from the start page", deep[0].url)
        if sitemap_urls and not truncated:
            crawled = {norm(p.url) for p in pages} | {norm(p.final_url) for p in pages}
            orphans = [u for u in sitemap_urls if norm(u) not in crawled]
            if orphans:
                self.add("warning", "17, 82", f"{len(orphans)} sitemap URLs are not reachable by links from the start page (possible orphans)",
                         orphans[0], "; ".join(orphans[:5]))
        params = defaultdict(set)
        for p in pages:
            for link, _t, _r in p.internal_links:
                q = urllib.parse.urlsplit(link).query
                for k, _v in urllib.parse.parse_qsl(q, keep_blank_values=True):
                    params[k].add(norm(link))
        if params:
            def kind(k):
                kl = k.lower()
                return ("tracking" if TRACKING_PARAMS.match(k) else "sort" if kl in SORT_PARAMS
                        else "pagination" if kl in PAGE_PARAMS else "filter/other")
            self.site["url_parameters"] = {k: {"kind": kind(k), "distinct_urls": len(v)}
                                           for k, v in sorted(params.items(), key=lambda kv: -len(kv[1]))}
            tracking = [k for k in params if kind(k) == "tracking"]
            if tracking:
                self.add("warning", "20, E5", "Internal links carry tracking parameters (split signals, waste crawl)", "",
                         ", ".join(tracking[:5]))
            facety = {k: len(v) for k, v in params.items() if kind(k) in ("sort", "filter/other")}
            total = len(set().union(*(params[k] for k in facety))) if facety else 0
            if total:
                sev = "warning" if total >= 50 else "info"
                self.add(sev, "20, E5", f"{total} distinct parameterised internal URLs (sort/filter): confirm a crawl/index policy per parameter",
                         "", ", ".join(f"{k} ({n})" for k, n in sorted(facety.items(), key=lambda kv: -kv[1])[:6]))
        ext = Counter(link for p in pages for link, _t, _r in p.external_links)
        self.site["external_links_unique"] = len(ext)

# ------------------------------------------------------------------------------------- helpers


def norm_strict(u: str) -> str:
    """Like norm() but keeps the trailing slash: /a and /a/ are different URLs for redirect maps."""
    s = urllib.parse.urlsplit(u)
    return urllib.parse.urlunsplit((s.scheme.lower(), (s.netloc or "").lower(), s.path or "/", s.query, ""))


def norm(u: str) -> str:
    # A trailing slash can be a different resource. Do not silently deduplicate it.
    return norm_strict(u)


def jsonld_types(data) -> list[str]:
    out = []
    if isinstance(data, list):
        for d in data:
            out.extend(jsonld_types(d))
    elif isinstance(data, dict):
        t = data.get("@type")
        if isinstance(t, list):
            out.extend(str(x) for x in t)
        elif t:
            out.append(str(t))
        if "@graph" in data:
            out.extend(jsonld_types(data["@graph"]))
    return out


def _types(node: dict) -> list:
    t = node.get("@type")
    return [str(x) for x in t] if isinstance(t, list) else ([str(t)] if t else [])


def jsonld_nodes(data) -> list:
    """Every dict node with an @type, including nested ones (offers, hasVariant, @graph...)."""
    out, stack = [], [data]
    while stack:
        d = stack.pop()
        if isinstance(d, list):
            stack.extend(d)
        elif isinstance(d, dict):
            if d.get("@type"):
                out.append(d)
            stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
    return out


def _price_visible(price, text: str) -> bool:
    try:
        target = round(float(str(price).replace(",", ".")), 2)
    except ValueError:
        return True  # unparseable: don't guess
    seen = set()
    for m in re.findall(r"\d[\d.,\u00a0 ]*", text):
        s = m.strip().replace("\u00a0", "").replace(" ", "").rstrip(".,")
        for dec, th in ((".", ","), (",", ".")):
            try:
                seen.add(round(float(s.replace(th, "").replace(dec, ".")), 2))
            except ValueError:
                pass
    return target in seen


def robots_directives(parser, xrobots: str, agents: tuple[str, ...]) -> set[str]:
    names = {"robots", *agents}
    tokens = set()
    def add(value):
        value = re.sub(r"\b(max-snippet|max-image-preview|max-video-preview)\s*:\s*[^,;\s]+", "", value.lower())
        tokens.update(re.findall(r"(?:^|[\s,;])([a-z][a-z-]*)(?=[\s,;]|$)", value))
    for m in parser.metas:
        if m.get("name", "").lower() in names:
            add(m.get("content", ""))
    parameter_directives = {"max-snippet", "max-image-preview", "max-video-preview", "unavailable_after"}
    for header in xrobots.splitlines():
        target = ""
        for part in header.split(","):
            part = part.strip().lower()
            match = re.match(r"^([a-z][a-z0-9_-]*):\s*(.*)$", part)
            if match and match[1] not in parameter_directives:
                target, part = match[1], match[2]
            if not target or target in agents:
                add(part)
    return tokens


def robots_path_allowed(rules, path: str) -> bool:
    """Longest matching Allow/Disallow wins; Allow wins ties. No matching rule allows crawl."""
    matches = []
    for kind, value in rules:
        if kind not in ("allow", "disallow") or not value:
            continue
        end = value.endswith("$")
        pattern = value[:-1] if end else value
        parts = pattern.split("*")
        # No regex backtracking over attacker-supplied wildcard chains.
        if len(parts) == 1:
            applies = path == pattern if end else path.startswith(pattern)
        else:
            applies = path.startswith(parts[0])
            pos = len(parts[0])
            final = len(parts) - 1
            for index, part in enumerate(parts[1:], 1):
                if not applies:
                    break
                if end and index == final:
                    found = len(path) - len(part) if path.endswith(part) else -1
                    applies = found >= pos
                else:
                    found = path.find(part, pos)
                    applies = found >= 0
                pos = found + len(part)
        if applies:
            matches.append((len(pattern.replace("*", "")), kind == "allow"))
    return max(matches, default=(0, True))[1]


def robots_scope(rules) -> str:
    """"blocked" (whole site), "mostly blocked" (whole site except allowed paths) or "allowed".

    Excluding some paths such as /api/ is normal and still counts as "allowed". The probe is a path no
    real rule names, so only site-wide rules can match it.
    """
    if robots_path_allowed(rules, "/0seoproprobe0"):
        return "allowed"
    return "mostly blocked" if any(k == "allow" and v for k, v in rules) else "blocked"


def allowed_paths(rules) -> str:
    return "Allow: " + ", ".join(v for k, v in rules if k == "allow" and v)


def parse_robots(text: str) -> dict:
    """Return {lowercase user-agent: [(directive, value)]}. Simplified, but enough to detect blocks."""
    groups: dict[str, list] = {}
    current: list[str] = []
    last_was_ua = False
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        k, v = (x.strip() for x in line.split(":", 1))
        k = k.lower()
        if k == "user-agent":
            if not last_was_ua:
                current = []
            current.append(v.lower())
            groups.setdefault(v.lower(), [])
            last_was_ua = True
        elif k in ("allow", "disallow", "crawl-delay"):
            last_was_ua = False
            for ua in current:
                groups.setdefault(ua, []).append((k, v))
        # Unknown directives (e.g. Sitemap) do not start a new user-agent group.
    for ua, rules in groups.items():  # an explicit "Allow: /" cancels "Disallow: /"
        if ("allow", "/") in rules and ("disallow", "/") in rules:
            groups[ua] = [r for r in rules if r != ("disallow", "/")]
    return groups


def cdn_hint(h: dict) -> str:
    for key, name in (("cf-ray", "Cloudflare"), ("x-vercel-id", "Vercel"), ("x-nf-request-id", "Netlify"),
                      ("x-amz-cf-id", "CloudFront"), ("x-served-by", "Fastly")):
        if key in h:
            return name
    return h.get("server", "")

# -------------------------------------------------------------------------------------- report


def _first_num(s: str) -> int:
    m = re.match(r"\d+", s)
    return int(m.group()) if m else 999


def md_text(value) -> str:
    """Untrusted evidence remains literal text even in Markdown engines permitting raw HTML."""
    text = str(value).replace("\r", " ").replace("\n", " ")
    # Only what can become markup or break a table: the report is read as plain text too, and & or _ appear in URLs.
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([\\`[\]|])", r"\\\1", text)


def md_url(value) -> str:
    """A URL that can be copied from the report as is: percent-encode the few unsafe characters."""
    return "".join(f"%{ord(c):02X}" if c in "|<>`\\ \r\n" else c for c in str(value)).replace("](", "]%28")


def render_markdown(audit: Audit, start: str) -> str:
    f = sorted(audit.findings, key=lambda x: (SEVERITY_ORDER[x.severity], _first_num(x.practices)))
    counts = Counter(x.severity for x in f)
    lines = [f"# SEO audit — {md_url(start)}", "",
             f"_Generated {time.strftime('%Y-%m-%d %H:%M')} by seo_audit.py {__version__} (seo-pro) · pages analysed: {len(audit.pages)}_", "",
             "| Severity | Count |", "|---|---|"]
    for s in ("critical", "warning", "info"):
        lines.append(f"| {SEV_LABEL[s]} | {counts.get(s, 0)} |")
    lines.append("")
    for s in ("critical", "warning", "info"):
        items = [x for x in f if x.severity == s]
        if not items:
            continue
        lines += [f"## {SEV_LABEL[s]}", "", "| Practice | Finding | URL | Evidence |", "|---|---|---|---|"]
        for x in items:
            ev = md_text(x.evidence)
            lines.append(f"| {md_text(x.practices)} | {md_text(x.message)} | {md_url(x.url)} | {ev} |")
        lines.append("")
    rb = audit.site.get("robots", {})
    if rb.get("bots"):
        lines += ["## Crawlers (per robots.txt)", "", "| User agent | Purpose | Status |", "|---|---|---|"]
        lines += [f"| {k} | {BOT_PURPOSE.get(k, '')} | {v} |" for k, v in rb["bots"].items()]
        lines += ["", "_Decide search, training and user-fetch access separately per operator (practice 37, `engines/ai-search.md` A2). "
                  "robots.txt is public and user fetchers may ignore it: protect private content with authentication. "
                  "Also check the Search Console generative AI control (A3); it isn't visible from outside._", ""]
    bv = audit.site.get("bing_verification")
    if bv or audit.site.get("indexnow") or (rb.get("crawl_delay")):
        lines += ["## Bing & Copilot", ""]
        if bv:
            lines.append(f"- BWT verification: msvalidate.01 {'yes' if bv['msvalidate.01'] else 'no'} · BingSiteAuth.xml {'yes' if bv['BingSiteAuth.xml'] else 'no'}")
        if audit.site.get("indexnow"):
            ix = audit.site["indexnow"]
            lines.append(f"- IndexNow key file: {md_url(ix['key_file'])} → {'valid' if ix['valid'] else 'INVALID'}")
        if rb.get("crawl_delay"):
            lines.append(f"- crawl-delay: {md_text(rb['crawl_delay'])}")
        lines += ["", "_See references/engines/bing.md for B-practices._", ""]
    rm = audit.site.get("redirect_map")
    if rm:
        c = rm["counts"]
        lines += ["## Redirect map", "", f"- File: {md_text(rm['file'])} · rows: {rm['rows']} · ok: {c.get('ok', 0)} · critical: "
                  f"{c.get('critical', 0)} · warning: {c.get('warning', 0)} · info: {c.get('info', 0)}", ""]
        bad = [x for x in rm["results"] if x["problems"]]
        if bad:
            lines += ["| Old URL | Expected | First | Hops | Final | Status | Problems |", "|---|---|---|---|---|---|---|"]
            lines += ["| " + " | ".join((md_url if k in ("old", "expected", "final") else md_text)(x[k]) for k in ('old', 'expected', 'first', 'hops', 'final', 'final_status', 'problems')) + " |"
                      for x in bad[:100]]
            lines.append("")
        lines += ["_Rules: permanent single-hop 301/308 to an equivalent destination that returns 200; 404/410 for retired "
                  "pages without substitute; never the home page as a catch-all (`playbooks/migrations.md` M7–M8)._", ""]
    up = audit.site.get("url_parameters")
    if up:
        lines += ["## URL parameters in internal links", "", "| Parameter | Kind | Distinct URLs |", "|---|---|---|"]
        lines += [f"| {md_text(k)} | {md_text(v['kind'])} | {v['distinct_urls']} |" for k, v in list(up.items())[:20]]
        lines += ["", "_Decide per parameter: curated indexable facet, controlled combination, canonical-only (tracking) or 404 "
                  "(impossible filter). Don't block already-indexed facets in robots.txt before removing them "
                  "(practice 20, `verticals/ecommerce.md` E5)._", ""]
    sm = audit.site.get("sitemap")
    if sm:
        lines += ["## Sitemap", "", f"- Files: {', '.join(md_url(x) for x in sm['files'])}", f"- URLs listed: {sm['url_count']}", ""]
    if audit.site.get("cache"):
        c = audit.site["cache"]
        lines += ["## Caching and CDN", "", f"- CDN/server: {md_text(c.get('cdn') or 'unknown')}",
                  f"- Cache-Control: {md_text(c.get('cache-control') or '—')}",
                  f"- ETag: {'yes' if c.get('etag') else 'no'} · Last-Modified: {'yes' if c.get('last-modified') else 'no'}"
                  f" · conditional 304: {'yes' if c.get('conditional_304') else 'no'}", ""]
    lines += ["## Pages", "", "| URL | Status | Depth | ms | Words | Title | H1 | noindex | JSON-LD |",
              "|---|---|---|---|---|---|---|---|---|"]
    for p in sorted(audit.pages.values(), key=lambda x: (x.depth, x.url)):
        t = (p.title[:60] + "…") if len(p.title) > 60 else p.title
        h1 = (p.h1[0][:40] if p.h1 else "—").replace("|", "/")
        lines.append(f"| {md_url(p.url)} | {md_text(p.status)} | {p.depth} | {p.elapsed_ms} | {p.words} | {md_text(t)} | {md_text(h1)} | "
                     f"{'yes' if p.noindex else ''} | {md_text(', '.join(sorted(set(p.jsonld_types)))[:60])} |")
    rd = audit.site.get("render")
    if rd:
        lines += ["## Served HTML vs rendered DOM", "", "| URL | Words served → rendered | Internal links served → rendered | Differences |",
                  "|---|---|---|---|"]
        for u, s in rd.items():
            d = ", ".join(s["differences"]) or "none"
            if s.get("blocked_requests"):
                d += f" (incomplete: {s['blocked_requests']} request(s) blocked)"
            lines.append(f"| {md_url(u)} | {s['served_words']} → {s['rendered_words']} | {s['served_links']} → {s['rendered_links']} | {md_text(d)} |")
        lines += ["", "_Rendered in headless Chromium with a mobile viewport. What only exists after JavaScript is invisible to "
                  "crawlers that don't render (most AI agents) and delayed for Google (practices 25, 127)._", ""]
    js_note = ("JavaScript was rendered for comparison (--render)" if rd else
               "does not execute JavaScript unless --render is used (it measures what a non-rendering crawler sees)")
    lines += ["", "---", f"Limitations: {js_note}, does not measure field Core Web Vitals (use `search_data.py crux`/`psi`, "
              "PageSpeed Insights or Search Console), and latency depends on where it runs."]
    return "\n".join(lines) + "\n"


def render_html(audit: Audit, start: str) -> str:
    """Self-contained HTML report (no external assets) for sharing with a client or team."""
    e = htmllib.escape
    f = sorted(audit.findings, key=lambda x: (SEVERITY_ORDER[x.severity], _first_num(x.practices)))
    counts = Counter(x.severity for x in f)
    by_msg = Counter((x.severity, x.message) for x in f)
    top = sorted(((s, m, n) for (s, m), n in by_msg.items() if s != "info"),
                 key=lambda x: (SEVERITY_ORDER[x[0]], -x[2]))[:8]
    out = ["<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>",
           f"<title>SEO audit — {e(start)}</title><style>",
           ":root{--bg:#fff;--fg:#16181d;--mut:#5b616e;--line:#e3e5ea;--card:#f6f7f9;--crit:#c62828;--warn:#b26a00;--info:#1f5fbf}",
           "@media (prefers-color-scheme:dark){:root{--bg:#121417;--fg:#e8eaee;--mut:#9aa1ad;--line:#2a2e35;--card:#1a1d22;--crit:#ff6b6b;--warn:#f0a845;--info:#6aa4ff}}",
           "*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}",
           "main{max-width:1180px;margin:0 auto;padding:32px 16px 64px}h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:36px 0 12px}",
           ".mut{color:var(--mut)}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:20px 0}",
           ".card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}.card b{display:block;font-size:28px;font-variant-numeric:tabular-nums}",
           ".critical{color:var(--crit)}.warning{color:var(--warn)}.info{color:var(--info)}",
           ".wrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px}table{border-collapse:collapse;width:100%;font-size:13.5px}",
           "th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}th{background:var(--card);position:sticky;top:0}",
           "td.u,td.ev{word-break:break-all;max-width:340px}tr:last-child td{border-bottom:0}",
           "input{width:100%;max-width:420px;padding:9px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--fg);font:inherit}",
           "ol li{margin:4px 0}footer{margin-top:40px;font-size:13px}</style></head><body><main>",
           f"<h1>SEO audit</h1><div class=mut>{e(start)} · {time.strftime('%Y-%m-%d %H:%M')} · pages analysed: {len(audit.pages)}</div>",
           "<div class=cards>"]
    for s in ("critical", "warning", "info"):
        out.append(f"<div class=card><span class='{s}'>{e(SEV_LABEL[s].split(' ', 1)[1])}</span><b>{counts.get(s, 0)}</b></div>")
    out.append("</div>")
    if top:
        out.append("<h2>Fix first</h2><ol>")
        out += [f"<li><span class='{s}'>●</span> {e(m)} <span class=mut>({n} {'page' if n == 1 else 'pages'})</span></li>"
                for s, m, n in top]
        out.append("</ol>")
    out.append("<h2>All findings</h2><p><input id=q type=search placeholder='Filter findings…' aria-label='Filter findings'></p>"
               "<div class=wrap><table id=ft><thead><tr><th>Severity</th><th>Practice</th><th>Finding</th><th>URL</th><th>Evidence</th></tr></thead><tbody>")
    for x in f:
        out.append(f"<tr><td class='{x.severity}'>{e(x.severity)}</td><td>{e(x.practices)}</td><td>{e(x.message)}</td>"
                   f"<td class=u>{e(x.url)}</td><td class=ev>{e(x.evidence)}</td></tr>")
    out.append("</tbody></table></div>")
    rd = audit.site.get("render")
    if rd:
        out.append("<h2>Served HTML vs rendered DOM</h2><div class=wrap><table><thead><tr><th>URL</th><th>Words</th><th>Internal links</th>"
                   "<th>Differences</th></tr></thead><tbody>")
        for u, s in rd.items():
            out.append(f"<tr><td class=u>{e(u)}</td><td>{s['served_words']} → {s['rendered_words']}</td>"
                       f"<td>{s['served_links']} → {s['rendered_links']}</td><td>{e(', '.join(s['differences']) or 'none')}</td></tr>")
        out.append("</tbody></table></div>")
    rb = audit.site.get("robots", {})
    if rb.get("bots"):
        out.append("<h2>Crawlers (per robots.txt)</h2><div class=wrap><table><thead><tr><th>User agent</th><th>Purpose</th><th>Status</th></tr></thead><tbody>")
        out += [f"<tr><td>{e(k)}</td><td>{e(BOT_PURPOSE.get(k, ''))}</td><td>{e(str(v))}</td></tr>" for k, v in rb["bots"].items()]
        out.append("</tbody></table></div>")
    out.append("<h2>Pages</h2><div class=wrap><table><thead><tr><th>URL</th><th>Status</th><th>Depth</th><th>ms</th><th>Words</th>"
               "<th>Title</th><th>noindex</th></tr></thead><tbody>")
    for pg in sorted(audit.pages.values(), key=lambda x: (x.depth, x.url)):
        out.append(f"<tr><td class=u>{e(pg.url)}</td><td>{e(str(pg.status))}</td><td>{pg.depth}</td><td>{pg.elapsed_ms}</td>"
                   f"<td>{pg.words}</td><td>{e(pg.title[:90])}</td><td>{'yes' if pg.noindex else ''}</td></tr>")
    out.append("</tbody></table></div>")
    out.append("<footer class=mut>Practice numbers refer to the seo-pro references. Findings are prompts for review, not "
               "ranking predictions. Generated by seo_audit.py " + e(__version__) + ".</footer></main>"
               "<script>const q=document.getElementById('q'),rows=[...document.querySelectorAll('#ft tbody tr')];"
               "q.addEventListener('input',()=>{const v=q.value.toLowerCase();rows.forEach(r=>{r.hidden=v&&!r.textContent.toLowerCase().includes(v)})});"
               "</script></body></html>")
    return "\n".join(out)


def write_outputs(audit: Audit, start: str, args, include_pages: bool = True):
    report = render_markdown(audit, start)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(report)
        print(f"Report written to {args.output}")
    elif not args.html:
        print(report)
    if args.html:
        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(render_html(audit, start))
        print(f"HTML report written to {args.html}")
    if args.json:
        data = {"start": start, "version": __version__, "site": audit.site, "findings": [asdict(x) for x in audit.findings]}
        if include_pages:
            data["pages"] = [asdict(p) for p in audit.pages.values()]
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, default=lambda o: sorted(o) if isinstance(o, set) else str(o))

# ---------------------------------------------------------------------------------------- main


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):  # Windows consoles/pipes default to cp1252: don't crash on emoji labels
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Technical SEO audit (seo-pro skill by blackwings.dev)")
    ap.add_argument("url", nargs="?", help="Start URL (e.g. https://example.com)")
    ap.add_argument("--allow-origin", action="append", default=[], help="Additional explicitly authorized HTTP(S) origin (e.g. migrated host or CDN); repeatable")
    ap.add_argument("--allow-private", action="store_true", help="Let the start URL, --urls and --allow-origin origins resolve to your own private network (LAN, VPN); never cloud metadata addresses")
    ap.add_argument("--crawl", type=int, default=0, help="Crawl up to N internal pages (0 = start URL only)")
    ap.add_argument("--delay", type=float, default=0.5, help="Seconds to wait between crawled pages (default 0.5; be polite)")
    ap.add_argument("--urls", help="File with one URL per line to audit without crawling (alert mode)")
    ap.add_argument("--output", help="Write the Markdown report to this path")
    ap.add_argument("--json", help="Write findings as JSON to this path")
    ap.add_argument("--html", help="Write a self-contained HTML report to this path (for clients or the team)")
    ap.add_argument("--content-signals", action="store_true", help="Opt-in lexical signals in JSON (private report: may reveal page terms)")
    ap.add_argument("--render", action="store_true", help="Also render each page in headless Chromium and compare served "
                                                          "HTML with the rendered DOM (needs Playwright)")
    ap.add_argument("--render-wait", type=int, default=1500, help="Extra milliseconds to wait after load when rendering")
    ap.add_argument("--fail-on", choices=["critical", "warning", "none"], default="none",
                    help="Exit with code 1 if there are findings at this level or above")
    ap.add_argument("--user-agent", default=UA_DEFAULT)
    ap.add_argument("--timeout", type=float, default=20)
    ap.add_argument("--skip-variants", action="store_true", help="Don't test http/https/www variants")
    ap.add_argument("--skip-sitemap", action="store_true", help="Don't download the sitemap")
    ap.add_argument("--indexnow-key", help="IndexNow key to verify at /<key>.txt on the audited host")
    ap.add_argument("--redirect-map", help="CSV old_url,new_url[,expected_status] to validate after a migration "
                                           "(empty new_url = retired page)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    if not args.url and not args.urls and not args.redirect_map:
        ap.error("provide a URL, --urls file.txt or --redirect-map map.csv")
    if args.crawl < 0 or args.timeout <= 0 or args.delay < 0:
        ap.error("crawl and delay must be non-negative and timeout positive")
    audit = Audit(args.user_agent, args.timeout)
    audit.content_signals = args.content_signals
    # Two audits are only comparable when all of this is the same (seo_intelligence.py snapshot-compare).
    audit.site["measurement"] = {
        "user_agent": args.user_agent, "render": args.render, "render_wait": args.render_wait if args.render else None,
        "content_signals": args.content_signals, "crawl_limit": args.crawl, "explicit_urls": bool(args.urls),
        "skip_variants": args.skip_variants, "skip_sitemap": args.skip_sitemap,
        "allow_origins": sorted(args.allow_origin), "allow_private": args.allow_private}
    for origin in args.allow_origin:
        audit.scope.authorize(origin, variants=False, private=args.allow_private)
    audit.delay = 0.0 if args.delay < 0 else args.delay

    if args.redirect_map and not args.url and not args.urls:
        audit.check_redirect_map(args.redirect_map)
        start = args.redirect_map
        write_outputs(audit, start, args, include_pages=False)
        if args.fail_on == "none":
            return 0
        return 1 if any(SEVERITY_ORDER[x.severity] <= SEVERITY_ORDER[args.fail_on] for x in audit.findings) else 0

    if args.render:
        audit.renderer = Renderer(args.user_agent, args.timeout, args.render_wait, scope=audit.scope)
    try:
        return _run_site(audit, args)
    finally:
        if audit.renderer is not None:
            audit.renderer.close()


def _run_site(audit: Audit, args) -> int:
    if args.urls:
        with open(args.urls, encoding="utf-8-sig") as fh:
            urls = [l.strip() for l in fh if l.strip() and not l.lstrip().startswith("#")]
        if not urls:
            raise ValueError("URL list is empty")
        failed_targets = False
        for u in list(urls):
            try:
                audit.scope.authorize(u, private=args.allow_private)
            except ScopeError as e:  # one bad line must not stop the rest
                audit.add("critical", "9, 131", "Not a valid URL in the list", u, e)
                failed_targets = True
                urls.remove(u)
        if not urls:
            raise ValueError("no valid URL in the list")
        for i, u in enumerate(urls):
            page = audit.audit_page(u, 0, deep_checks=(i == 0))
            failed_targets |= page is None or isinstance(page.status, str)
        start = urls[0]
        if failed_targets:
            write_outputs(audit, start, args)
            return 2  # an explicitly requested URL was not verified; CI must not report success
    else:
        start = args.url if re.match(r"https?://", args.url, re.I) else "https://" + args.url
        audit.scope.authorize(start, private=args.allow_private)
        first = audit.audit_page(start, 0, deep_checks=True)
        if first is None or isinstance(first.status, str):
            write_outputs(audit, start, args)
            return 2
        base = first.final_url
        if not args.skip_variants:
            audit.check_variants(start)
        sitemaps = audit.check_robots(base)
        sm_urls = [] if args.skip_sitemap else audit.check_sitemaps(base, sitemaps)
        if args.indexnow_key:
            audit.check_indexnow(base, args.indexnow_key)
        if args.redirect_map:
            audit.check_redirect_map(args.redirect_map, base)
        if args.crawl > 1:
            audit.crawl(start, args.crawl, sm_urls)

    write_outputs(audit, start, args)
    if args.fail_on == "none":
        return 0
    level = SEVERITY_ORDER[args.fail_on]
    return 1 if any(SEVERITY_ORDER[x.severity] <= level for x in audit.findings) else 0


def _main_safe(argv=None) -> int:
    try:
        return main(argv)
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # bad input file, unexpected server response...: distinguishable from findings in CI
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(_main_safe())
