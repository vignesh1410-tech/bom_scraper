# -*- coding: utf-8 -*-
"""
lcsc_client.py -- thin, polite client for looking up parts and prices on LCSC.

Two data paths (both reverse-engineered from what www.lcsc.com itself uses):

  1. Exact part lookup ->  POST https://wmsc.lcsc.com/ftps/wm/search/v3/global
     Requires a primed session cookie (a plain GET of the homepage sets
     `LCSC_LOCALE`) plus browser-like Origin/Referer headers. Returns
     `result.exactMatchResult`, a list of full product records including the
     price-break ladder (`productPriceList`).

  2. Broad spec search (for alternates) -> GET the server-rendered
     https://www.lcsc.com/category/{wmCatalogId}.html?scene=&globalKeyword=...
     The product list is embedded in a minified `window.__NUXT__` IIFE, which we
     hand to nuxt_decode.js (Node) to evaluate into clean JSON.

The client is deliberately gentle: a minimum interval between requests,
exponential backoff on 429/403/5xx, and an on-disk response cache so re-runs of
the same BOM do not hammer LCSC.
"""

from __future__ import annotations

import gzip
import hashlib
import http.cookiejar
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
NODE_DECODER = os.path.join(HERE, "nuxt_decode.js")

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

V3_GLOBAL = "https://wmsc.lcsc.com/ftps/wm/search/v3/global"
HOMEPAGE = "https://www.lcsc.com/"
CATEGORY_URL = "https://www.lcsc.com/category/{catid}.html"


# --------------------------------------------------------------------------- #
#  Normalised product record
# --------------------------------------------------------------------------- #
@dataclass
class Product:
    code: str                       # LCSC part code, e.g. C60490
    mpn: str                        # manufacturer part number
    brand: str                      # manufacturer / brand
    catalog: str                    # leaf category name
    parent_catalog: str
    wm_catalog_id: Optional[int]    # id used by the /category/{id}.html route
    description: str
    key_attrs: str                  # e.g. "CAP CER 100nF 16V X7R 0402"
    stock: int
    package: str                    # encapStandard, e.g. 0402
    packaging: str                  # productArrange, e.g. "Tape & Reel (TR)"
    min_buy: int
    min_packet: int
    is_reel: bool
    price_list: list = field(default_factory=list)  # [(ladder:int, usd:float), ...] asc
    url: str = ""
    raw: dict = field(default_factory=dict)

    # -- pricing helpers ---------------------------------------------------- #
    def unit_price(self, qty: int) -> Optional[float]:
        """Unit price ($) for ordering `qty` pieces, per LCSC's price ladders."""
        if not self.price_list:
            return None
        applicable = None
        for ladder, usd in self.price_list:      # ascending
            if qty >= ladder:
                applicable = usd
        if applicable is None:                    # qty below smallest break
            applicable = self.price_list[0][1]
        return applicable

    def order_multiple(self, qty: int) -> int:
        """Actual purchasable quantity honouring min order / packet multiples."""
        step = self.min_packet or 1
        need = max(qty, self.min_buy or 1, step)
        if step > 1 and need % step:
            need += step - (need % step)
        return need


def _to_int(v, default=0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def normalize_product(p: dict) -> Product:
    prices = []
    for row in (p.get("productPriceList") or []):
        ladder = _to_int(row.get("ladder"))
        usd = row.get("usdPrice")
        if usd is None:
            usd = row.get("currencyPrice") or row.get("productPrice")
        try:
            usd = float(usd)
        except (TypeError, ValueError):
            continue
        prices.append((ladder, usd))
    prices.sort(key=lambda x: x[0])

    code = p.get("productCode") or ""
    return Product(
        code=code,
        mpn=(p.get("productModel") or "").strip(),
        brand=(p.get("brandNameEn") or "").strip(),
        catalog=(p.get("catalogName") or "").strip(),
        parent_catalog=(p.get("parentCatalogName") or "").strip(),
        wm_catalog_id=p.get("wmCatalogId") or p.get("thirdWmCatalogId"),
        description=(p.get("productIntroEn") or p.get("productDescEn") or "").strip(),
        key_attrs=(p.get("productKeyAttributes") or "").strip(),
        stock=_to_int(p.get("stockNumber")),
        package=(p.get("encapStandard") or "").strip(),
        packaging=(p.get("productArrange") or "").strip(),
        min_buy=_to_int(p.get("minBuyNumber"), 1),
        min_packet=_to_int(p.get("minPacketNumber"), 1),
        is_reel=bool(p.get("isReel")),
        price_list=prices,
        url=(("https://www.lcsc.com" + p["url"]) if p.get("url", "").startswith("/")
             else p.get("url", "")) or (f"https://www.lcsc.com/product-detail/{code}.html" if code else ""),
        raw=p,
    )


# --------------------------------------------------------------------------- #
#  Client
# --------------------------------------------------------------------------- #
class LCSCError(RuntimeError):
    pass


class LCSCClient:
    def __init__(self, cache_dir: Optional[str] = None, min_interval: float = 2.5,
                 max_retries: int = 4, verbose: bool = True):
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.verbose = verbose
        self._last_request = 0.0
        self._primed = False

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self._cj = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx),
            urllib.request.HTTPCookieProcessor(self._cj),
        )

        self.cache_dir = cache_dir or os.path.join(HERE, ".lcsc_cache")
        os.makedirs(self.cache_dir, exist_ok=True)

    # -- low level ---------------------------------------------------------- #
    def _log(self, *a):
        if self.verbose:
            print(*a, file=sys.stderr, flush=True)

    def _cache_path(self, key: str) -> str:
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, h + ".cache")

    def _throttle(self):
        wait = self.min_interval - (time.time() - self._last_request)
        if wait > 0:
            time.sleep(wait)

    def _raw_request(self, url: str, data: Optional[dict], accept: str) -> str:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Referer": "https://www.lcsc.com/",
            "Origin": "https://www.lcsc.com",
        }
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json;charset=UTF-8"
        req = urllib.request.Request(url, data=body, headers=headers)
        self._throttle()
        try:
            with self._opener.open(req, timeout=40) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "ignore")
        finally:
            self._last_request = time.time()

    def _request(self, url: str, data: Optional[dict] = None,
                 accept: str = "application/json, text/plain, */*",
                 cache_key: Optional[str] = None) -> str:
        if cache_key:
            cp = self._cache_path(cache_key)
            if os.path.exists(cp):
                with open(cp, "r", encoding="utf-8") as fh:
                    return fh.read()

        self._prime()
        delay = 5.0
        last_err = None
        for attempt in range(self.max_retries + 1):
            try:
                text = self._raw_request(url, data, accept)
                if cache_key:
                    with open(self._cache_path(cache_key), "w", encoding="utf-8") as fh:
                        fh.write(text)
                return text
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in (429, 403, 500, 502, 503) and attempt < self.max_retries:
                    self._log(f"  [rate-limit {e.code}] backing off {delay:.0f}s "
                              f"(attempt {attempt + 1}/{self.max_retries})")
                    time.sleep(delay)
                    delay *= 3
                    self._primed = False   # re-prime the session after a block
                    continue
                raise LCSCError(f"HTTP {e.code} for {url}") from e
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = e
                if attempt < self.max_retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise LCSCError(f"network error for {url}: {e}") from e
        raise LCSCError(f"exhausted retries for {url}: {last_err}")

    def _prime(self):
        """Fetch the homepage once so the session picks up required cookies."""
        if self._primed:
            return
        try:
            self._raw_request(HOMEPAGE, None, "text/html,application/xhtml+xml")
        except Exception as e:                       # non-fatal; API may still work
            self._log(f"  [warn] session prime failed: {e}")
        self._primed = True

    # -- public API --------------------------------------------------------- #
    def search_global(self, keyword: str, page: int = 1, size: int = 25) -> dict:
        key = f"v3|{keyword.lower()}|{page}|{size}"
        text = self._request(V3_GLOBAL,
                             data={"keyword": keyword, "currentPage": page, "pageSize": size},
                             cache_key=key)
        try:
            d = json.loads(text)
        except json.JSONDecodeError as e:
            raise LCSCError(f"bad JSON from v3/global for '{keyword}': {e}")
        return d.get("result") or {}

    def lookup(self, mpn: str) -> Optional[Product]:
        """Return the LCSC product whose MPN matches `mpn` exactly (case/space
        insensitive), or None if not carried by LCSC."""
        mpn = (mpn or "").strip()
        if not mpn:
            return None
        res = self.search_global(mpn, size=10)
        candidates = list(res.get("exactMatchResult") or [])
        candidates += list(res.get("topResults") or [])
        want = _norm_key(mpn)
        for c in candidates:
            if _norm_key(c.get("productModel", "")) == want:
                return normalize_product(c)
        # Fall back to the single exact-match bucket if the site says it is exact.
        em = res.get("exactMatchResult") or []
        if len(em) == 1:
            return normalize_product(em[0])
        return None

    def category_search(self, keyword: str, wm_catalog_id: int, size: int = 25) -> list:
        """Broad, category-scoped search used to find alternates. Returns a list
        of Product built from the server-rendered category page."""
        # NB: LCSC's category router needs %20-encoded spaces, not '+'. Using the
        # default form-encoding ('+') makes the keyword match nothing.
        q = urllib.parse.urlencode({"scene": "", "globalKeyword": keyword,
                                    "s_z": f"n_q_{keyword}"},
                                   quote_via=urllib.parse.quote)
        url = CATEGORY_URL.format(catid=wm_catalog_id) + "?" + q
        key = f"cat|{wm_catalog_id}|{keyword.lower()}"
        html = self._request(url, accept="text/html,application/xhtml+xml", cache_key=key)
        products = self._decode_nuxt(html, cache_key=key)
        out = []
        for p in products[:size]:
            try:
                out.append(normalize_product(p))
            except Exception:
                continue
        return out

    def _decode_nuxt(self, html: str, cache_key: str) -> list:
        json_cache = self._cache_path(cache_key + "|json")
        if os.path.exists(json_cache):
            with open(json_cache, "r", encoding="utf-8") as fh:
                return json.load(fh)
        try:
            proc = subprocess.run(
                ["node", NODE_DECODER, "-"],
                input=html.encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
        except FileNotFoundError:
            raise LCSCError("Node.js ('node') not found on PATH -- required to "
                            "decode LCSC category pages for alternate search.")
        if proc.returncode != 0:
            self._log("  [warn] nuxt_decode:", proc.stderr.decode("utf-8", "ignore").strip())
        try:
            data = json.loads(proc.stdout.decode("utf-8", "ignore") or "[]")
        except json.JSONDecodeError:
            data = []
        with open(json_cache, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return data


def _norm_key(s: str) -> str:
    return "".join(ch for ch in (s or "").upper() if ch.isalnum())
