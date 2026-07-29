# -*- coding: utf-8 -*-
"""
providers.py -- pluggable price sources for the BOM pricer.

Every source implements Provider.lookup(mpn, description, qty) and returns an
Offer (or None). An Offer is normalised: it always carries a native price + its
currency, an in-stock flag, and a match confidence, so the orchestrator can
convert to one display currency and pick the cheapest available part.

Sources & how they work
------------------------
  LCSC     : reuses lcsc_client (USD).            reliable.
  DigiKey  : official Product Information API v4   (USD). needs API keys.
  Mouser   : official Search API v1                (USD). needs an API key.
  Sharvi   : WooCommerce Store API (JSON)          (INR). works now.
  Sunrom   : HTML search scrape                     (INR). works, low coverage.
  Robu     : WooCommerce, but Cloudflare-guarded    (INR). usually blocked.
  Evelta   : Cloudflare-guarded                      (INR). usually blocked.

Hobby distributors (Sharvi/Sunrom/Robu/Evelta) index parts by description, not
manufacturer part number, so exact-MPN matches are hit-or-miss -- offers from
them are flagged with a `confidence` so you can judge them.
"""

from __future__ import annotations

import gzip
import html as _html
import json
import re
import ssl
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").upper() if ch.isalnum())


_BOARD_WORDS = ("board", "module", "breakout", "development", "dev kit", "kit",
                "shield", "blue pill", "adapter")


def _board_note(title: str) -> str:
    low = (title or "").lower()
    if any(w in low for w in _BOARD_WORDS):
        return "listing looks like a board/module, not the bare part — verify"
    return ""


@dataclass
class Offer:
    source: str
    found: bool = False
    unit_price: Optional[float] = None      # native currency, at the requested qty
    currency: str = "USD"
    in_stock: bool = False
    stock: Optional[int] = None
    sku: str = ""
    matched_mpn: str = ""
    title: str = ""
    url: str = ""
    moq: Optional[int] = None
    confidence: str = ""                     # "exact" | "fuzzy" | ""
    note: str = ""                           # e.g. "blocked", "no api key"
    price_breaks: list = field(default_factory=list)  # [(qty, price), ...]


class Provider:
    name = "base"
    currency = "USD"
    enabled = True

    def lookup(self, mpn: str, description: str, qty: int) -> Optional[Offer]:
        raise NotImplementedError

    def search_candidates(self, keyword: str, qty: int, limit: int = 15) -> list:
        """Return many candidate Offers for a spec keyword (for alternate search).
        Default: unsupported -> no candidates."""
        return []

    # -- shared http helpers ------------------------------------------------ #
    def _get(self, url, headers=None, timeout=25):
        h = {"User-Agent": _UA, "Accept": "*/*", "Accept-Encoding": "gzip, deflate",
             "Accept-Language": "en-US,en;q=0.9"}
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw.decode("utf-8", "ignore")

    def _post_json(self, url, payload, headers=None, timeout=25):
        h = {"User-Agent": _UA, "Content-Type": "application/json",
             "Accept": "application/json", "Accept-Encoding": "gzip, deflate"}
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers=h)
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8", "ignore"))

    @staticmethod
    def _price_at(breaks, qty):
        """Unit price for `qty` from ascending [(ladder, price), ...]."""
        if not breaks:
            return None
        applicable = None
        for ladder, price in sorted(breaks):
            if qty >= ladder:
                applicable = price
        return applicable if applicable is not None else sorted(breaks)[0][1]


# --------------------------------------------------------------------------- #
#  LCSC
# --------------------------------------------------------------------------- #
class LCSCProvider(Provider):
    name = "LCSC"
    currency = "USD"

    def __init__(self, client):
        self.client = client

    def lookup(self, mpn, description, qty):
        try:
            p = self.client.lookup(mpn)
        except Exception as e:
            return Offer(self.name, note=f"error: {e}")
        if not p:
            return Offer(self.name, note="not found")
        return Offer(self.name, found=True, unit_price=p.unit_price(qty),
                     currency="USD", in_stock=(p.stock > 0), stock=p.stock,
                     sku=p.code, matched_mpn=p.mpn, title=p.description, url=p.url,
                     moq=p.min_buy, confidence="exact", price_breaks=p.price_list)


# --------------------------------------------------------------------------- #
#  Sharvi Electronics (WooCommerce Store API)
# --------------------------------------------------------------------------- #
class SharviProvider(Provider):
    name = "Sharvi"
    currency = "INR"
    API = "https://www.sharvielectronics.com/wp-json/wc/store/v1/products"

    def __init__(self):
        self._cache = {}

    def _raw_search(self, query, per_page=10):
        key = (query.lower(), per_page)
        if key not in self._cache:
            url = self.API + "?" + urllib.parse.urlencode({"search": query, "per_page": per_page})
            self._cache[key] = json.loads(self._get(url))
        return self._cache[key]

    def search_candidates(self, keyword, qty, limit=15):
        try:
            arr = self._raw_search(keyword, per_page=limit)
        except Exception:
            return []
        out = []
        for p in arr:
            price = _money_from_wc(p.get("prices", {}) or {})
            if price is None:
                continue
            name = _html.unescape(p.get("name", ""))
            out.append(Offer(self.name, found=True, unit_price=price, currency="INR",
                             in_stock=bool(p.get("is_in_stock")), sku=p.get("sku", ""),
                             matched_mpn=name, title=name, url=p.get("permalink", ""),
                             confidence="candidate"))
        return out

    def lookup(self, mpn, description, qty):
        try:
            arr = self._raw_search(mpn, per_page=5)
        except Exception as e:
            return Offer(self.name, note=f"error: {e}")
        if not arr:
            return Offer(self.name, note="not found")
        want = _norm(mpn)
        best = None
        for p in arr:
            name = _html.unescape(p.get("name", ""))
            sku = p.get("sku", "")
            prices = p.get("prices", {}) or {}
            price = _money_from_wc(prices)
            if price is None:
                continue
            hay = _norm(name + " " + sku)
            # Hobby shops index by description, not MPN, and the same MPN string
            # often appears in the title of a *dev board* -- so never treat these
            # as authoritative "exact". MPN-in-title => "fuzzy" (verify); else weak.
            hit = bool(want and want in hay)
            offer = Offer(self.name, found=True, unit_price=price, currency="INR",
                          in_stock=bool(p.get("is_in_stock")), sku=sku,
                          matched_mpn=name, title=name,
                          url=p.get("permalink", ""),
                          confidence="fuzzy" if hit else "",
                          note=_board_note(name))
            if hit:
                return offer
            if best is None:
                best = offer
        return best or Offer(self.name, note="no usable match")


def _money_from_wc(prices: dict) -> Optional[float]:
    """WooCommerce Store API prices are integer strings in minor units."""
    p = prices.get("price")
    if p is None:
        return None
    try:
        minor = int(prices.get("currency_minor_unit", 2))
        return int(p) / (10 ** minor)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
#  Sunrom (HTML scrape)
# --------------------------------------------------------------------------- #
class SunromProvider(Provider):
    name = "Sunrom"
    currency = "INR"
    SEARCH = "https://www.sunrom.com/search?q={q}"
    _CARD = re.compile(
        r'href="(/p/[^"]+)"[^>]*>.*?Product Code:\s*</span>\s*(\d+).*?'
        r'class="pprice">\s*Rs\.?([\d,]+\.?\d*)', re.S)

    def __init__(self):
        self._cache = {}

    def _raw_search(self, query):
        q = query.lower()
        if q not in self._cache:
            self._cache[q] = self._CARD.findall(
                self._get(self.SEARCH.format(q=urllib.parse.quote(query))))
        return self._cache[q]

    def search_candidates(self, keyword, qty, limit=15):
        try:
            cards = self._raw_search(keyword)
        except Exception:
            return []
        out = []
        for href, code, price in cards[:limit]:
            try:
                pr = float(price.replace(",", ""))
            except ValueError:
                continue
            title = href.rsplit("/", 1)[-1].replace("-", " ")
            out.append(Offer(self.name, found=True, unit_price=pr, currency="INR",
                             in_stock=True, sku=code, matched_mpn=title, title=title,
                             url="https://www.sunrom.com" + href, confidence="candidate"))
        return out

    def lookup(self, mpn, description, qty):
        try:
            cards = self._raw_search(mpn)
        except Exception as e:
            return Offer(self.name, note=f"error: {e}")
        want = _norm(mpn)
        best = None
        for href, code, price in cards:
            slug = href.rsplit("/", 1)[-1]
            hit = bool(want and want in _norm(slug))
            try:
                pr = float(price.replace(",", ""))
            except ValueError:
                continue
            title = slug.replace("-", " ")
            offer = Offer(self.name, found=True, unit_price=pr, currency="INR",
                          in_stock=True, sku=code, matched_mpn=slug, title=title,
                          url="https://www.sunrom.com" + href,
                          confidence="fuzzy" if hit else "",
                          note=_board_note(title))
            if hit:
                return offer
            if best is None:
                best = offer
        # Sunrom is description-indexed; a fuzzy first hit is usually NOT the same
        # part, so only return fuzzy matches as a weak hint.
        return best or Offer(self.name, note="not found")


def _best_price(*vals):
    """Lowest strictly-positive price among the given raw values (str/num)."""
    out = []
    for v in vals:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            out.append(f)
    return min(out) if out else None


def _shop_confidence(mpn, name, code=""):
    """Confidence for description-indexed shops. Returns "exact" | "fuzzy" | ""
    (no match). "exact" only when the listing clearly leads with the MPN and is
    not a dev board/module -- otherwise the MPN merely appearing in a title
    (e.g. a Blue Pill board) stays "fuzzy" and is never trusted over a real
    MPN-authoritative source."""
    want = _norm(mpn)
    n, c = _norm(name), _norm(code)
    if not want or (want not in n and want not in c):
        return ""
    board = bool(_board_note(name))
    strong = n.startswith(want) or c.endswith(want) or c.startswith(want)
    return "exact" if (strong and not board) else "fuzzy"


# --------------------------------------------------------------------------- #
#  Robu (Next.js storefront behind Cloudflare -- reached via TLS impersonation)
# --------------------------------------------------------------------------- #
class RobuProvider(Provider):
    name = "Robu"
    currency = "INR"
    API = "https://robu.in/api/search/"
    HOME = "https://robu.in/"
    _UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
    # Cloudflare accepts some Chrome/Safari TLS fingerprints intermittently;
    # rotate through known-good impersonations, remembering the last winner.
    _IMPS = ["safari17_0", "chrome124", "chrome123", "chrome120", "chrome131"]

    def __init__(self):
        self._session = None
        self._imp = None
        self._blocked = False
        self._cache = {}
        try:
            from curl_cffi import requests as creq   # noqa
            self._creq = creq
        except Exception:
            self._creq = None

    def _headers(self):
        return {"User-Agent": self._UA, "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9", "Content-Type": "application/json",
                "Origin": "https://robu.in", "Referer": "https://robu.in/",
                "sec-ch-ua": '"Chromium";v="124", "Not-A.Brand";v="99"',
                "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "empty", "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin"}

    def _ensure_session(self):
        if self._session is None:
            self._session = self._creq.Session(impersonate="chrome124")
            try:
                self._session.get(self.HOME, headers={"User-Agent": self._UA}, timeout=30)
            except Exception:
                pass

    def _search(self, q):
        if q.lower() in self._cache:
            return self._cache[q.lower()]
        self._ensure_session()
        imps = ([self._imp] if self._imp else []) + [i for i in self._IMPS if i != self._imp]
        last = None
        for imp in imps:
            try:
                r = self._session.post(self.API, json={"q": q}, headers=self._headers(),
                                       impersonate=imp, timeout=30)
                last = r.status_code
                if r.status_code == 200:
                    self._imp = imp
                    prods = r.json().get("data", {}).get("products", []) or []
                    self._cache[q.lower()] = prods
                    return prods
            except Exception as e:
                last = repr(e)[:60]
            time.sleep(1.5)
        raise RuntimeError(f"blocked ({last})")

    def search_candidates(self, keyword, qty, limit=15):
        if self._creq is None:
            return []
        try:
            prods = self._search(keyword)
        except Exception:
            return []
        out = []
        for p in prods[:limit]:
            price = _best_price(p.get("sale_price"), p.get("price"), p.get("regular_price"))
            if price is None:
                continue
            name = _html.unescape(p.get("name", ""))
            out.append(Offer(self.name, found=True, unit_price=price, currency="INR",
                             in_stock=bool(p.get("in_stock")), sku=str(p.get("sku") or ""),
                             matched_mpn=name, title=name,
                             url=("https://robu.in/product/" + p["slug"]) if p.get("slug") else "",
                             confidence="candidate"))
        return out

    def lookup(self, mpn, description, qty):
        if self._creq is None:
            return Offer(self.name, note="needs 'curl_cffi' (pip install curl_cffi)")
        try:
            prods = self._search(mpn)
        except Exception as e:
            return Offer(self.name, note=f"unreachable: {e}")
        best = None
        for p in prods:
            name = _html.unescape(p.get("name", ""))
            code = str(p.get("sku") or "") + " " + str(p.get("mpn") or "")
            conf = _shop_confidence(mpn, name, code)
            if not conf:
                continue
            price = _best_price(p.get("sale_price"), p.get("price"), p.get("regular_price"))
            if price is None:
                continue
            offer = Offer(self.name, found=True, unit_price=price, currency="INR",
                          in_stock=bool(p.get("in_stock")), sku=str(p.get("sku") or ""),
                          matched_mpn=name, title=name,
                          url=("https://robu.in/product/" + p["slug"]) if p.get("slug") else "",
                          confidence=conf, note=_board_note(name))
            if conf == "exact":
                return offer
            best = best or offer
        return best or Offer(self.name, note="not found")


# --------------------------------------------------------------------------- #
#  Evelta (BigCommerce + hosted searchserverapi -- reachable directly)
# --------------------------------------------------------------------------- #
class EveltaProvider(Provider):
    name = "Evelta"
    currency = "INR"
    # api_key is public (embedded in Evelta's storefront search widget).
    SEARCH = "https://searchserverapi.com/getresults"
    API_KEY = "2P9F0Q7e7e"

    def __init__(self):
        self._cache = {}

    def _raw_search(self, query, max_results=6):
        key = (query.lower(), max_results)
        if key not in self._cache:
            qs = urllib.parse.urlencode({
                "api_key": self.API_KEY, "q": query, "maxResults": max_results,
                "startIndex": 0, "items": "true", "pages": "false",
                "categories": "false", "suggestions": "false", "output": "json"})
            self._cache[key] = (json.loads(self._get(self.SEARCH + "?" + qs)).get("items") or [])
        return self._cache[key]

    def search_candidates(self, keyword, qty, limit=15):
        try:
            items = self._raw_search(keyword, max_results=limit)
        except Exception:
            return []
        out = []
        for p in items:
            price = _best_price(p.get("sale_price"), p.get("price"), p.get("regular_price"))
            if price is None:
                continue
            try:
                stock = int(float(p.get("quantity", 0)))
            except (TypeError, ValueError):
                stock = 0
            title = _html.unescape(p.get("title", ""))
            out.append(Offer(self.name, found=True, unit_price=price, currency="INR",
                             in_stock=(stock > 0), stock=stock,
                             sku=str(p.get("product_code") or ""), matched_mpn=title,
                             title=title, url=p.get("link", ""), confidence="candidate"))
        return out

    def lookup(self, mpn, description, qty):
        try:
            items = self._raw_search(mpn, max_results=6)
        except Exception as e:
            return Offer(self.name, note=f"error: {e}")
        if not items:
            return Offer(self.name, note="not found")
        best = None
        for p in items:
            title = _html.unescape(p.get("title", ""))
            code = str(p.get("product_code") or "")
            conf = _shop_confidence(mpn, title, code)
            if not conf:
                continue
            price = _best_price(p.get("sale_price"), p.get("price"), p.get("regular_price"))
            if price is None:
                continue
            try:
                stock = int(float(p.get("quantity", 0)))
            except (TypeError, ValueError):
                stock = 0
            offer = Offer(self.name, found=True, unit_price=price, currency="INR",
                          in_stock=(stock > 0), stock=stock, sku=code,
                          matched_mpn=title, title=title, url=p.get("link", ""),
                          confidence=conf, note=_board_note(title))
            if conf == "exact":
                return offer
            best = best or offer
        return best or Offer(self.name, note="not found")


# --------------------------------------------------------------------------- #
#  DigiKey (official Product Information API v4)
# --------------------------------------------------------------------------- #
class DigiKeyProvider(Provider):
    name = "DigiKey"
    currency = "USD"
    TOKEN_URL = "https://api.digikey.com/v1/oauth2/token"
    SEARCH_URL = "https://api.digikey.com/products/v4/search/keyword"

    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token = None
        self._token_exp = 0

    def _get_token(self):
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        data = urllib.parse.urlencode({
            "client_id": self.client_id, "client_secret": self.client_secret,
            "grant_type": "client_credentials"}).encode()
        req = urllib.request.Request(self.TOKEN_URL, data=data,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=25, context=_ctx) as r:
            d = json.loads(r.read().decode())
        self._token = d["access_token"]
        self._token_exp = time.time() + int(d.get("expires_in", 600))
        return self._token

    def lookup(self, mpn, description, qty):
        if not (self.client_id and self.client_secret):
            return Offer(self.name, note="no API key")
        try:
            token = self._get_token()
            payload = {"Keywords": mpn, "Limit": 5, "Offset": 0}
            headers = {"Authorization": f"Bearer {token}",
                       "X-DIGIKEY-Client-Id": self.client_id,
                       "X-DIGIKEY-Locale-Site": "US", "X-DIGIKEY-Locale-Currency": "USD"}
            d = self._post_json(self.SEARCH_URL, payload, headers=headers)
        except Exception as e:
            return Offer(self.name, note=f"error: {e}")
        products = d.get("Products") or []
        want = _norm(mpn)
        for p in products:
            pn = p.get("ManufacturerProductNumber") or p.get("ManufacturerPartNumber") or ""
            if want and _norm(pn) != want:
                continue
            return self._offer_from(p, qty, "exact")
        if products:
            return self._offer_from(products[0], qty, "fuzzy")
        return Offer(self.name, note="not found")

    @staticmethod
    def _breaks(pricing):
        out = []
        for b in (pricing or []):
            try:
                out.append((int(b["BreakQuantity"]), float(b["UnitPrice"])))
            except (KeyError, ValueError, TypeError):
                pass
        return out

    def _offer_from(self, p, qty, conf):
        # DigiKey lists several packaging variations (Cut Tape / Reel / Digi-Reel)
        # with different price ladders AND minimum order quantities. Only consider
        # variations you can actually order at `qty` (MOQ <= qty); among those, take
        # the lowest unit price at qty. If every variation's MOQ exceeds qty (e.g.
        # reel-only), fall back to the cheapest and flag it.
        orderable, allv = [], []
        for v in (p.get("ProductVariations") or []):
            breaks = self._breaks(v.get("StandardPricing"))
            if not breaks:
                continue
            pr = self._price_at(breaks, qty)
            if pr is None:
                continue
            moq = int(v.get("MinimumOrderQuantity") or 1)
            allv.append((pr, breaks, moq))
            if moq <= qty:
                orderable.append((pr, breaks, moq))
        note = ""
        pool = orderable or allv
        if not orderable and allv:
            note = f"min order qty {min(m for _, _, m in allv)} exceeds your order qty"
        if pool:
            best_price, best_breaks, _ = min(pool, key=lambda x: x[0])
        else:
            best_breaks = self._breaks(p.get("StandardPricing"))
            best_price = self._price_at(best_breaks, qty)
        stock = p.get("QuantityAvailable") or 0
        return Offer(self.name, found=True, unit_price=best_price,
                     currency="USD", in_stock=(stock > 0), stock=int(stock),
                     sku=(p.get("ManufacturerProductNumber") or ""),
                     matched_mpn=(p.get("ManufacturerProductNumber") or ""),
                     title=(p.get("Description", {}) or {}).get("ProductDescription", ""),
                     url=p.get("ProductUrl", ""), confidence=conf,
                     price_breaks=best_breaks, note=note)


# --------------------------------------------------------------------------- #
#  Mouser (official Search API v1)
# --------------------------------------------------------------------------- #
class MouserProvider(Provider):
    name = "Mouser"
    currency = "USD"
    URL = "https://api.mouser.com/api/v1/search/partnumber?apiKey={key}"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def lookup(self, mpn, description, qty):
        if not self.api_key:
            return Offer(self.name, note="no API key")
        try:
            payload = {"SearchByPartRequest": {"mouserPartNumber": mpn,
                                               "partSearchOptions": "string"}}
            d = self._post_json(self.URL.format(key=self.api_key), payload)
        except Exception as e:
            return Offer(self.name, note=f"error: {e}")
        parts = ((d.get("SearchResults") or {}).get("Parts")) or []
        want = _norm(mpn)
        best_fuzzy = None
        for p in parts:
            pn = p.get("ManufacturerPartNumber", "")
            conf = "exact" if want and _norm(pn) == want else "fuzzy"
            offer = self._offer_from(p, qty, conf)
            if conf == "exact":
                return offer
            if best_fuzzy is None:
                best_fuzzy = offer
        return best_fuzzy or Offer(self.name, note="not found")

    def _offer_from(self, p, qty, conf):
        breaks = []
        for b in (p.get("PriceBreaks") or []):
            try:
                price = float(re.sub(r"[^\d.]", "", str(b.get("Price", ""))))
                breaks.append((int(b["Quantity"]), price))
            except (KeyError, ValueError, TypeError):
                pass
        avail = p.get("AvailabilityInStock") or "0"
        try:
            stock = int(re.sub(r"[^\d]", "", str(avail)) or 0)
        except ValueError:
            stock = 0
        return Offer(self.name, found=True, unit_price=self._price_at(breaks, qty),
                     currency=(p.get("PriceBreaks") or [{}])[0].get("Currency", "USD"),
                     in_stock=(stock > 0), stock=stock,
                     sku=p.get("MouserPartNumber", ""),
                     matched_mpn=p.get("ManufacturerPartNumber", ""),
                     title=p.get("Description", ""),
                     url=p.get("ProductDetailUrl", ""), confidence=conf,
                     price_breaks=breaks)


# --------------------------------------------------------------------------- #
#  Registry
# --------------------------------------------------------------------------- #
def build_providers(config: dict, lcsc_client) -> list:
    """Instantiate the enabled providers from a config dict."""
    enable = config.get("enable", {})
    dk = config.get("digikey", {}) or {}
    mo = config.get("mouser", {}) or {}
    reg = {
        "lcsc": lambda: LCSCProvider(lcsc_client),
        "digikey": lambda: DigiKeyProvider(dk.get("client_id", ""), dk.get("client_secret", "")),
        "mouser": lambda: MouserProvider(mo.get("api_key", "")),
        "sharvi": lambda: SharviProvider(),
        "sunrom": lambda: SunromProvider(),
        "robu": lambda: RobuProvider(),
        "evelta": lambda: EveltaProvider(),
    }
    out = []
    for key, factory in reg.items():
        if enable.get(key, True):
            out.append(factory())
    return out
