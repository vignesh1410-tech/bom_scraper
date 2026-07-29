# -*- coding: utf-8 -*-
"""
specs.py -- parse resistor / capacitor electrical specs from LCSC descriptions
and decide whether one part is a valid *strict drop-in* replacement for another.

Spec sources (in priority order): productKeyAttributes (e.g. "CAP CER 100nF 16V
X7R 0402" / "RES 10K 1% 1/16W 0402"), then the human description string, then the
structured *ShowValue fields. Everything is normalised to SI so comparisons are
unit-agnostic.
"""

from __future__ import annotations

import re
from typing import Optional

# --------------------------------------------------------------------------- #
#  Part-type detection
# --------------------------------------------------------------------------- #
def part_type(catalog: str, description: str = "") -> Optional[str]:
    """Return 'resistor', 'capacitor', or None (alternates only apply to R/C)."""
    text = f"{catalog} {description}".lower()
    if "resistor" in text and "network" not in text and "array" not in text:
        return "resistor"
    if "capacitor" in text and ("ceramic" in text or "mlcc" in text):
        return "capacitor"
    return None


def guess_part_type(text: str) -> Optional[str]:
    """Best-effort R/C detection from a BOM description alone (no catalog).
    Used when LCSC has no exact match to tell us the category."""
    pt = part_type("", text)
    if pt:
        return pt
    low = (text or "").lower()
    if re.search(r"\bres(istor)?\b", low) or re.search(r"\bthick film\b", low):
        return "resistor"
    if re.search(r"\bcap(acitor)?\b", low) or re.search(r"\bmlcc\b", low):
        return "capacitor"
    # electrical signature: farads => cap, ohms/K-suffix => resistor
    if parse_farads(text) is not None and parse_package(text):
        return "capacitor"
    if resistance_freetext(text) is not None and ("%" in low) and parse_package(text):
        return "resistor"
    return None


# --------------------------------------------------------------------------- #
#  Numeric parsing helpers
# --------------------------------------------------------------------------- #
_OHM_MULT = {"": 1.0, "r": 1.0, "l": 1e-3, "m": 1e-3,          # milli (rare)
             "k": 1e3, "meg": 1e6, "g": 1e9}
# For resistors a bare "M" conventionally means mega-ohm (not milli).
_OHM_SUFFIX = {"r": 1.0, "k": 1e3, "m": 1e6, "g": 1e9}

_CAP_MULT = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6,
             "m": 1e-3, "f": 1.0}

# capacitor tolerance letter codes -> percent
_CAP_TOL_LETTER = {"B": 0.1, "C": 0.25, "D": 0.5, "F": 1, "G": 2, "J": 5,
                   "K": 10, "M": 20, "Z": 80}

# dielectric temperature-stability rank (higher = more stable / "better")
_DIELECTRIC_RANK = {"C0G": 5, "NP0": 5, "NP O": 5, "U2J": 4, "X8R": 4,
                    "X7R": 3, "X6S": 3, "X6T": 3, "X5R": 2, "Y5V": 1,
                    "Z5U": 1, "F": 0}


def parse_ohms(text: str) -> Optional[float]:
    """'10kΩ' -> 10000.0 ; '4.7Ω' -> 4.7 ; '1M' -> 1e6 ; '10K' -> 1e4."""
    if not text:
        return None
    t = text.replace("Ω", "").replace("ohm", "").replace("OHM", "").strip()
    # RKM code e.g. 4k7, 1R0, 10R, 2M2
    m = re.fullmatch(r"(\d+)([RKMG])(\d+)", t, re.I)
    if m:
        whole, suf, frac = m.groups()
        base = float(f"{whole}.{frac}")
        return base * _OHM_SUFFIX[suf.lower()]
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([RKMG]?)", t, re.I)
    if m:
        val, suf = m.groups()
        return float(val) * _OHM_SUFFIX.get(suf.lower(), 1.0)
    # embedded (e.g. inside a longer string) -- take first value+suffix
    m = re.search(r"(\d+(?:\.\d+)?)\s*([kKmMgG]?)\s*Ω", text)
    if m:
        return float(m.group(1)) * {"k": 1e3, "m": 1e6, "g": 1e9, "": 1.0}.get(m.group(2).lower(), 1.0)
    return None


def parse_farads(text: str) -> Optional[float]:
    """'100nF' -> 1e-7 ; '4.7uF' -> 4.7e-6 ; '10pF' -> 1e-11."""
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*([pnuµμm]?)F", text, re.I)
    if not m:
        return None
    val, suf = m.groups()
    return float(val) * _CAP_MULT.get(suf.lower(), 1.0)


def parse_voltage(text: str) -> Optional[float]:
    """First voltage rating in volts. '16V' -> 16.0 ; '6.3V' -> 6.3."""
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*V(?![A-Za-z])", text)
    return float(m.group(1)) if m else None


def parse_tolerance(text: str) -> Optional[float]:
    """Tolerance as a percentage (lower = tighter). '±1%' -> 1.0."""
    if not text:
        return None
    m = re.search(r"±?\s*(\d+(?:\.\d+)?)\s*%", text)
    if m:
        return float(m.group(1))
    return None


def parse_power_watts(text: str) -> Optional[float]:
    """Resistor power rating in watts. '62.5mW' -> 0.0625 ; '1/16W' -> 0.0625."""
    if not text:
        return None
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*W", text)          # fractional, e.g. 1/16W
    if m:
        return float(m.group(1)) / float(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*([mµμu]?)W", text)
    if m:
        val, suf = m.groups()
        return float(val) * (1e-3 if suf.lower() in ("m",) else
                             1e-6 if suf.lower() in ("µ", "μ", "u") else 1.0)
    return None


def parse_dielectric(text: str) -> Optional[str]:
    if not text:
        return None
    up = text.upper()
    for key in ("C0G", "NP0", "U2J", "X8R", "X7R", "X6S", "X6T", "X5R",
                "Y5V", "Z5U"):
        if key in up:
            return key
    return None


def dielectric_rank(d: Optional[str]) -> int:
    if not d:
        return -1
    return _DIELECTRIC_RANK.get(d.upper(), 0)


_PKG_RE = re.compile(r"\b(01005|0201|0402|0603|0805|1008|1206|1210|1812|2010|2512|2920)\b")


def parse_package(text: str) -> str:
    m = _PKG_RE.search(text or "")
    return m.group(1) if m else ""


def resistance_freetext(text: str) -> Optional[float]:
    """Robust resistance parse from a messy product title, e.g.
    '10K 1% 0402 Thick Film' -> 10000 ; '4K7 0603' -> 4700 ; '0.1Ω' -> 0.1."""
    if not text:
        return None
    t = text
    m = re.search(r"(\d+(?:\.\d+)?)\s*([kKmMgG]?)\s*(?:Ω|ohms?|OHMS?)", t)
    if m:
        return float(m.group(1)) * {"k": 1e3, "m": 1e6, "g": 1e9, "": 1.0}[m.group(2).lower()]
    m = re.search(r"\b(\d+)([RrKkMmGg])(\d+)\b", t)          # RKM: 4K7, 1R0, 2M2
    if m:
        return float(f"{m.group(1)}.{m.group(3)}") * _OHM_SUFFIX[m.group(2).lower()]
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*([KkMmGgR])(?:\b|hm)", t)   # 10K, 4.7K, 1M, 100R
    if m:
        return float(m.group(1)) * {"k": 1e3, "m": 1e6, "g": 1e9, "r": 1.0}[m.group(2).lower()]
    return None


def specs_from_text(text: str, ptype: str) -> dict:
    """Parse an R/C spec dict from an arbitrary listing title/description."""
    specs = {"package": parse_package(text).upper(),
             "tolerance": parse_tolerance(text)}
    if ptype == "resistor":
        specs["resistance"] = resistance_freetext(text)
        specs["power"] = parse_power_watts(text)
    elif ptype == "capacitor":
        specs["capacitance"] = parse_farads(text)
        specs["voltage"] = parse_voltage(text)
        specs["dielectric"] = parse_dielectric(text)
    return specs


# --------------------------------------------------------------------------- #
#  Structured spec extraction from a Product
# --------------------------------------------------------------------------- #
def extract_specs(product, ptype: str) -> dict:
    """Pull a normalised spec dict out of a Product for the given part type."""
    text = " ".join(filter(None, [product.key_attrs, product.description]))
    raw = product.raw or {}
    specs = {"package": (product.package or "").upper().strip(),
             "tolerance": parse_tolerance(raw.get("toleranceShowValue") or "")
                          or parse_tolerance(text)}
    if ptype == "resistor":
        specs["resistance"] = (parse_ohms(raw.get("resistanceShowValue") or "")
                               or parse_ohms(text))
        specs["power"] = (parse_power_watts(raw.get("powerShowValue") or "")
                          or parse_power_watts(text))
    elif ptype == "capacitor":
        specs["capacitance"] = parse_farads(text)
        specs["voltage"] = parse_voltage(text)
        specs["dielectric"] = parse_dielectric(text)
    return specs


def _close(a: Optional[float], b: Optional[float], rel: float = 0.01) -> bool:
    if a is None or b is None:
        return False
    if a == 0 or b == 0:
        return abs(a - b) < 1e-12
    return abs(a - b) / max(abs(a), abs(b)) <= rel


# --------------------------------------------------------------------------- #
#  Drop-in compatibility test
# --------------------------------------------------------------------------- #
def is_drop_in(orig_specs: dict, cand_specs: dict, ptype: str,
               strict: bool = True) -> tuple[bool, str]:
    """Drop-in rule. Returns (ok, reason_if_not).

    strict=True  (default, used for auto-swaps): a missing candidate rating
                 (power / voltage / dielectric) is treated as a fail.
    strict=False (used for informational cross-site "verify" alternates): a
                 missing rating is allowed; only an *explicitly worse* rating
                 fails. The package and the core value (R/C) must always match.
    """
    # Package must match exactly.
    if not orig_specs.get("package") or not cand_specs.get("package"):
        return False, "missing package"
    if orig_specs["package"] != cand_specs["package"]:
        return False, f"package {cand_specs['package']}!={orig_specs['package']}"

    if ptype == "resistor":
        if not _close(orig_specs.get("resistance"), cand_specs.get("resistance"), 0.005):
            return False, "resistance mismatch"
        ot, ct = orig_specs.get("tolerance"), cand_specs.get("tolerance")
        if ot is not None and ct is not None and ct > ot + 1e-9:
            return False, "tolerance looser"
        if ot is not None and ct is None and strict:
            return False, "tolerance unknown"
        op, cp = orig_specs.get("power"), cand_specs.get("power")
        if op is not None and cp is not None and cp < op - 1e-12:
            return False, "power lower"
        if op is not None and cp is None and strict:
            return False, "power unknown"
        return True, ""

    if ptype == "capacitor":
        if not _close(orig_specs.get("capacitance"), cand_specs.get("capacitance"), 0.01):
            return False, "capacitance mismatch"
        ov, cv = orig_specs.get("voltage"), cand_specs.get("voltage")
        if ov is not None and cv is not None and cv < ov - 1e-9:
            return False, "voltage lower"
        if ov is not None and cv is None and strict:
            return False, "voltage unknown"
        od, cd = orig_specs.get("dielectric"), cand_specs.get("dielectric")
        if od is not None and cd is not None and dielectric_rank(cd) < dielectric_rank(od):
            return False, "dielectric worse"
        if od is not None and cd is None and strict:
            return False, "dielectric unknown"
        ot, ct = orig_specs.get("tolerance"), cand_specs.get("tolerance")
        if ot is not None and ct is not None and ct > ot + 1e-9:
            return False, "tolerance looser"
        return True, ""

    return False, "unsupported type"


def build_search_keyword(specs: dict, ptype: str) -> str:
    """Build a broad LCSC search keyword from a part's specs."""
    parts = [specs.get("package", "")]
    if ptype == "resistor":
        r = specs.get("resistance")
        parts.append(_fmt_ohms(r))
        if specs.get("tolerance") is not None:
            parts.append(f"{_fmt_num(specs['tolerance'])}%")
    else:
        c = specs.get("capacitance")
        parts.append(_fmt_farads(c))
        if specs.get("voltage") is not None:
            parts.append(f"{_fmt_num(specs['voltage'])}V")
        if specs.get("dielectric"):
            parts.append(specs["dielectric"])
    return " ".join(p for p in parts if p)


def _fmt_num(x: float) -> str:
    if x is None:
        return ""
    return str(int(x)) if float(x).is_integer() else str(x)


def _fmt_ohms(r: Optional[float]) -> str:
    if r is None:
        return ""
    if r >= 1e6:
        return f"{_fmt_num(r / 1e6)}M"
    if r >= 1e3:
        return f"{_fmt_num(r / 1e3)}K"
    return f"{_fmt_num(r)}R"


def _fmt_farads(c: Optional[float]) -> str:
    if c is None:
        return ""
    if c >= 1e-6:
        return f"{_fmt_num(c / 1e-6)}uF"
    if c >= 1e-9:
        return f"{_fmt_num(c / 1e-9)}nF"
    return f"{_fmt_num(c / 1e-12)}pF"
