# -*- coding: utf-8 -*-
"""
fx.py -- tiny USD<->INR helper for cross-distributor price comparison.

LCSC / DigiKey / Mouser quote in USD; Sharvi / Sunrom / Robu / Evelta quote in
INR. To compare them we normalise everything to one display currency. The rate
is fetched once from a free endpoint and cached to disk for a day; it can be
pinned in config (`usd_inr`) for fully offline / reproducible runs.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
_CACHE = os.path.join(HERE, ".fx_cache.json")
_DEFAULT_USD_INR = 90.0          # sane fallback if the network is unavailable
_TTL = 24 * 3600

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE


def get_usd_inr(pinned: float | None = None) -> tuple[float, str]:
    """Return (rate, source_note). `pinned` (from config) wins if given."""
    if pinned:
        return float(pinned), f"pinned ({pinned})"

    # disk cache
    try:
        with open(_CACHE, "r", encoding="utf-8") as fh:
            c = json.load(fh)
        if time.time() - c.get("ts", 0) < _TTL and c.get("rate"):
            return float(c["rate"]), f"cached ({c['rate']:.2f})"
    except Exception:
        pass

    try:
        req = urllib.request.Request("https://open.er-api.com/v6/latest/USD",
                                     headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20, context=_ctx) as r:
            d = json.loads(r.read().decode("utf-8"))
        rate = float(d["rates"]["INR"])
        with open(_CACHE, "w", encoding="utf-8") as fh:
            json.dump({"rate": rate, "ts": time.time()}, fh)
        return rate, f"live ({rate:.2f})"
    except Exception:
        return _DEFAULT_USD_INR, f"fallback ({_DEFAULT_USD_INR})"


class Money:
    """A price with a currency, convertible to a display currency."""
    def __init__(self, amount: float, currency: str, usd_inr: float):
        self.amount = float(amount)
        self.currency = currency.upper()
        self.usd_inr = usd_inr

    def to(self, currency: str) -> float:
        currency = currency.upper()
        if self.currency == currency:
            return self.amount
        if self.currency == "USD" and currency == "INR":
            return self.amount * self.usd_inr
        if self.currency == "INR" and currency == "USD":
            return self.amount / self.usd_inr
        return self.amount  # unknown pair -> leave as-is
