# -*- coding: utf-8 -*-
"""
multi_pricer.py -- price a BOM across several distributors and pick the cheapest.

Sources: LCSC, DigiKey, Mouser (official APIs), Sharvi, Sunrom, Robu, Evelta
(Indian shops). Prices from every source are converted to one display currency
(default INR) so they can be compared directly; the cheapest in-stock offer per
line is highlighted. Optionally also proposes LCSC's cheaper approved-brand
drop-in for resistors/capacitors (reuses the LCSC-only tool's logic).

    python multi_pricer.py BOM.xlsx --boards 100 -o priced_multi.xlsx

Configuration (API keys, enabled sources, currency) lives in `config.json`
(see config.example.json). The tool runs fine with no config -- it just uses the
free sources.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

from lcsc_client import LCSCClient
from lcsc_bom_pricer import load_bom, find_alternate, DEFAULT_BRANDS
import providers as P
import fx as FX
import specs as S

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE_ORDER = ["LCSC", "DigiKey", "Mouser", "Sharvi", "Sunrom", "Robu", "Evelta"]


def load_config(path=None) -> dict:
    default = {"display_currency": "INR", "usd_inr": None,
               "enable": {k: True for k in
                          ["lcsc", "digikey", "mouser", "sharvi", "sunrom", "robu", "evelta"]},
               "digikey": {"client_id": "", "client_secret": ""},
               "mouser": {"api_key": ""}}
    path = path or os.path.join(HERE, "config.json")
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                user = json.load(fh)
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(default.get(k), dict):
                    default[k].update(v)
                else:
                    default[k] = v
            print(f"[config] loaded {path}", file=sys.stderr)
        except Exception as e:
            print(f"[config] ignoring {path}: {e}", file=sys.stderr)
    else:
        print("[config] no config.json -- using free sources only "
              "(copy config.example.json to add DigiKey/Mouser keys).", file=sys.stderr)
    return default


# sites searched by description for a cheaper equivalent (LCSC handled separately)
ALT_SOURCES = ["Robu", "Evelta", "Sharvi", "Sunrom"]


def _norm_mpn(s):
    return "".join(ch for ch in (s or "").upper() if ch.isalnum())


def _brand_key(mfr):
    """(display, key) for a BOM manufacturer. 'muRata(村田)' -> ('muRata','MURATA');
    'Samsung Electro-Mechanics' -> ('Samsung Electro-Mechanics','SAMSUNG');
    'UNI-ROYAL' -> ('UNI-ROYAL','UNIROYAL'). key is used to filter candidates."""
    s = re.sub(r"\(.*?\)", "", mfr or "")               # drop non-latin parentheticals
    s = re.sub(r"[^A-Za-z0-9 &\-]", " ", s).strip()
    if not s:
        return "", ""
    first = s.split()[0]
    key = "".join(ch for ch in first.upper() if ch.isalnum())
    return s, key


def find_cheaper_alternate(provs, lcsc, lcsc_prod, bom_desc, qty, disp, usd_inr,
                           baseline, exact_mpn, mfr=""):
    """Search every site by the part's specs (from its description) for a cheaper
    drop-in equivalent (resistors/ceramic caps only), restricted to the *given
    manufacturer* (`mfr`). Returns the single cheapest compatible, in-stock
    alternate as a dict, or None. If `baseline` is given, only returns something
    strictly cheaper than it."""
    # 1) figure out part type + specs of the original
    if lcsc_prod is not None:
        ptype = S.part_type(lcsc_prod.catalog, lcsc_prod.description)
        ospecs = S.extract_specs(lcsc_prod, ptype) if ptype else None
    else:
        ptype = S.guess_part_type(bom_desc)
        ospecs = S.specs_from_text(bom_desc, ptype) if ptype else None
    if not ptype or not ospecs or not ospecs.get("package"):
        return None
    if ptype == "resistor" and ospecs.get("resistance") is None:
        return None
    if ptype == "capacitor" and ospecs.get("capacitance") is None:
        return None

    keyword = S.build_search_keyword(ospecs, ptype)
    if not keyword.strip():
        return None
    # restrict the search to the given manufacturer: bias the query with the brand
    # name and reject any candidate that isn't from that manufacturer.
    brand_display, brand_key = _brand_key(mfr)
    if brand_display:
        keyword = f"{brand_display} {keyword}"
    want = _norm_mpn(exact_mpn)

    # 2) gather candidates (LCSC via category search + hobby sites via keyword)
    cands = []   # (source, mpn, brand, price_native, currency, in_stock, url, cspecs)
    if lcsc_prod is not None and lcsc_prod.wm_catalog_id:
        try:
            for pr in lcsc.category_search(keyword, lcsc_prod.wm_catalog_id):
                cands.append((pr.brand + " " + pr.mpn if pr.brand else pr.mpn, pr.mpn,
                              pr.brand, pr.unit_price(qty), "USD", pr.stock > 0, pr.url,
                              S.extract_specs(pr, ptype), "LCSC"))
        except Exception:
            pass
    by_name = {p.name: p for p in provs}
    for sname in ALT_SOURCES:
        prov = by_name.get(sname)
        if not prov:
            continue
        try:
            for off in prov.search_candidates(keyword, qty):
                cands.append((off.title, off.matched_mpn or off.title, "",
                              off.unit_price, off.currency, off.in_stock, off.url,
                              S.specs_from_text(off.title, ptype), sname))
        except Exception:
            pass

    # 3) keep drop-in compatible, in-stock, cheaper; take the cheapest
    best = None
    for (label, cmpn, brand, price, cur, instock, url, cspecs, src) in cands:
        if price is None or not instock:
            continue
        if want and _norm_mpn(cmpn) == want:      # same as the exact part
            continue
        if brand_key:                              # must be the given manufacturer
            hay = _norm_mpn(label) + _norm_mpn(brand)
            if brand_key not in hay:
                continue
        ok, _reason = S.is_drop_in(ospecs, cspecs, ptype, strict=False)
        if not ok:
            continue
        dp = FX.Money(price, cur, usd_inr).to(disp)
        if best is None or dp < best["dp"]:
            best = {"source": src, "label": label, "mpn": cmpn, "brand": brand,
                    "dp": dp, "url": url}
    if best is None:
        return None
    if baseline is not None and best["dp"] >= baseline - 1e-9:
        return None
    best["baseline"] = baseline
    return best


def _fmt_alt_note(alt, disp):
    sym = "₹" if disp == "INR" else "$"
    label = (alt.get("label") or alt.get("mpn") or "").strip()
    if len(label) > 48:
        label = label[:47] + "…"
    txt = f"{alt['source']}: {label} @ {sym}{alt['dp']:.3f}"
    if alt.get("baseline"):
        pct = (alt["baseline"] - alt["dp"]) / alt["baseline"] * 100
        txt += f"  (−{pct:.0f}% vs exact)"
    return txt


def price_bom_multi(bom, boards, config, do_alternates=True,
                    alt_brands=None, provider_sleep=0.4, should_cancel=None):
    alt_brands = alt_brands or DEFAULT_BRANDS
    disp = (config.get("display_currency") or "INR").upper()
    usd_inr, fx_note = FX.get_usd_inr(config.get("usd_inr"))
    print(f"[fx] USD/INR = {usd_inr:.3f}  [{fx_note}]   display currency = {disp}",
          file=sys.stderr)

    lcsc = LCSCClient(min_interval=2.5, verbose=True,
                      cache_dir=os.path.join(HERE, ".lcsc_cache"))
    provs = P.build_providers(config, lcsc)
    active = [p.name for p in provs]
    print(f"[sources] {', '.join(active)}", file=sys.stderr)

    rows, source_stats = [], {p.name: {"found": 0, "note": ""} for p in provs}
    total = len(bom)
    for i, r in bom.iterrows():
        if should_cancel and should_cancel():
            print("[cancelled] stopping.", file=sys.stderr)
            break
        mpn = str(r["mpn"]).strip()
        qty_board = float(r["qty_per_board"] or 0)
        order_qty = int(round(qty_board * boards))
        print(f"[{i + 1}/{total}] {mpn}  (order {order_qty})", file=sys.stderr)

        row = {"refdes": r["refdes"], "bom_mfr": r["manufacturer"], "mpn": mpn,
               "description": r["description"], "qty_per_board": qty_board,
               "order_qty": order_qty, "offers": {}, "disp_prices": {},
               "cheapest_source": "", "cheapest_unit": None,
               "cheapest_line": None, "status": ""}

        if not mpn:
            row["status"] = "no MPN"
            rows.append(row)
            continue

        offers = {}
        for prov in provs:
            try:
                off = prov.lookup(mpn, row["description"], order_qty)
            except Exception as e:
                off = P.Offer(prov.name, note=f"error: {e}")
            offers[prov.name] = off
            if off and off.found and off.unit_price is not None:
                source_stats[prov.name]["found"] += 1
            elif off and off.note and not source_stats[prov.name]["note"]:
                source_stats[prov.name]["note"] = off.note
            time.sleep(provider_sleep)

        # optional LCSC cheaper drop-in alternate -> participates as "LCSC-Alt"
        lcsc_prod = None
        if do_alternates:
            try:
                lcsc_prod = lcsc.lookup(mpn)
                if lcsc_prod is not None:
                    alt, alt_price = find_alternate(lcsc, lcsc_prod, order_qty, alt_brands)
                    if alt and alt_price is not None:
                        offers["LCSC-Alt"] = P.Offer(
                            "LCSC-Alt", found=True, unit_price=alt_price, currency="USD",
                            in_stock=True, stock=alt.stock, sku=alt.code,
                            matched_mpn=alt.mpn, title=f"{alt.brand} {alt.mpn}",
                            url=alt.url, confidence="exact")
            except Exception as e:
                print(f"    [alt] {e}", file=sys.stderr)

        # convert to display currency, then choose the cheapest offer -- but
        # trust MPN-authoritative sources (exact) over hobby-shop fuzzy matches.
        disp_prices, cand = {}, []
        for name, off in offers.items():
            if not off or not off.found or off.unit_price is None:
                continue
            dp = FX.Money(off.unit_price, off.currency, usd_inr).to(disp)
            disp_prices[name] = dp
            cand.append((name, off, dp))

        def cheapest(pred):
            sub = [c for c in cand if pred(c)]
            return min(sub, key=lambda c: c[2]) if sub else None

        exact_in = cheapest(lambda c: c[1].confidence == "exact" and c[1].in_stock)
        exact_any = cheapest(lambda c: c[1].confidence == "exact")
        fuzzy_in = cheapest(lambda c: c[1].confidence != "exact" and c[1].in_stock)
        fuzzy_any = cheapest(lambda c: True)

        if exact_in:
            best, status = exact_in, "OK"
        elif exact_any:
            best, status = exact_any, "cheapest source OUT OF STOCK"
        elif fuzzy_in:
            best, status = fuzzy_in, "only FUZZY (hobby-shop) match — verify"
        elif fuzzy_any:
            best, status = fuzzy_any, "only FUZZY match, out of stock — verify"
        else:
            best, status = None, "not found on any source"

        row["offers"] = offers
        row["disp_prices"] = disp_prices
        row["status"] = status
        row["alt_note"] = ""
        if best:
            row["cheapest_source"] = best[0]
            row["cheapest_unit"] = best[2]
            row["cheapest_line"] = best[2] * order_qty

        # cross-site cheaper-alternate search (R/C only), reported as a note
        if do_alternates and config.get("cross_alternates", True):
            baseline = row["cheapest_unit"] if status == "OK" else None
            try:
                alt = find_cheaper_alternate(provs, lcsc, lcsc_prod, row["description"],
                                             order_qty, disp, usd_inr, baseline, mpn,
                                             mfr=row["bom_mfr"])
            except Exception as e:
                alt = None
                print(f"    [xalt] {e}", file=sys.stderr)
            if alt:
                row["alt_note"] = _fmt_alt_note(alt, disp)
                print(f"    [xalt] {row['alt_note']}", file=sys.stderr)
        rows.append(row)

    return rows, {"disp": disp, "usd_inr": usd_inr, "fx_note": fx_note,
                  "sources": SOURCE_ORDER_from(active), "stats": source_stats,
                  "active": active}


def SOURCE_ORDER_from(active):
    ordered = [s for s in SOURCE_ORDER if s in active]
    if any(o == "LCSC" for o in active):
        ordered.append("LCSC-Alt")
    return ordered


# --------------------------------------------------------------------------- #
#  Excel
# --------------------------------------------------------------------------- #
def write_excel(rows, meta, path, boards, alt_brands):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.comments import Comment
    from openpyxl.utils import get_column_letter

    disp = meta["disp"]
    sym = "₹" if disp == "INR" else "$"
    sources = meta["sources"]

    wb = Workbook()
    ws = wb.active
    ws.title = "Comparison"

    head_fill = PatternFill("solid", fgColor="1F4E78")
    src_fill = PatternFill("solid", fgColor="2E7D32")
    head_font = Font(bold=True, color="FFFFFF")
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    red = PatternFill("solid", fgColor="F8CBAD")
    green = PatternFill("solid", fgColor="C6EFCE")
    yellow = PatternFill("solid", fgColor="FFF2CC")
    best_fill = PatternFill("solid", fgColor="BDD7EE")
    orange = PatternFill("solid", fgColor="FCE4D6")

    base_cols = [("Ref Des", "refdes"), ("BOM Mfr", "bom_mfr"), ("MPN", "mpn"),
                 ("Description", "description"), ("Qty/Board", "qty_per_board"),
                 ("Order Qty", "order_qty")]
    tail_cols = [("Cheapest Source", "cheapest_source"),
                 (f"Cheapest Unit ({sym})", "cheapest_unit"),
                 (f"Cheapest Line ({sym})", "cheapest_line"),
                 ("Status", "status"),
                 ("Cheaper Alternate (verify)", "alt_note")]

    ws.cell(1, 1, "Multi-Distributor BOM Pricing").font = Font(bold=True, size=14)
    ws.cell(2, 1, f"Boards: {boards}   ·   Display: {disp}   ·   "
                  f"USD/INR: {meta['usd_inr']:.2f} [{meta['fx_note']}]   ·   "
                  f"Approved alt brands: {', '.join(alt_brands)}"
            ).font = Font(italic=True, color="555555")
    hr = 4

    col = 1
    colmap = []
    for title, key in base_cols:
        colmap.append((col, key, "base"))
        col += 1
    for s in sources:
        colmap.append((col, s, "source"))
        col += 1
    for title, key in tail_cols:
        colmap.append((col, key, "tail"))
        col += 1

    # header
    ci = 0
    headers_titles = ([t for t, _ in base_cols]
                      + [f"{s} ({sym})" for s in sources]
                      + [t for t, _ in tail_cols])
    for c, title in enumerate(headers_titles, start=1):
        cell = ws.cell(hr, c, title)
        cell.font = head_font
        cell.fill = src_fill if base_cols.__len__() < c <= base_cols.__len__() + len(sources) else head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    grand_cheapest = 0.0
    per_source_total = {s: 0.0 for s in sources}

    rownum = hr + 1
    for row in rows:
        c = 1
        # base
        for title, key in base_cols:
            v = row.get(key)
            cell = ws.cell(rownum, c, v); cell.border = border
            if key in ("qty_per_board", "order_qty") and isinstance(v, (int, float)):
                cell.number_format = '#,##0'
            c += 1
        # sources
        for s in sources:
            off = (row.get("offers") or {}).get(s)
            dp = (row.get("disp_prices") or {}).get(s)
            cell = ws.cell(rownum, c); cell.border = border
            if dp is not None:
                cell.value = round(dp, 4)
                cell.number_format = f'#,##0.0000'
                note_bits = []
                if off:
                    if off.confidence == "fuzzy":
                        note_bits.append("FUZZY match — verify")
                    if off.matched_mpn:
                        note_bits.append(f"matched: {off.matched_mpn}")
                    if off.sku:
                        note_bits.append(f"sku: {off.sku}")
                    if off.stock is not None:
                        note_bits.append(f"stock: {off.stock}")
                    if off.url:
                        note_bits.append(off.url)
                if note_bits:
                    cell.comment = Comment("\n".join(note_bits), "pricer")
                if off and not off.in_stock:
                    cell.fill = yellow          # found but out of stock
                elif off and off.confidence == "fuzzy":
                    cell.fill = yellow
                if s == row.get("cheapest_source"):
                    cell.fill = best_fill
                if isinstance(dp, (int, float)):
                    per_source_total[s] += dp * (row.get("order_qty") or 0)
            else:
                if off and off.note:
                    cell.comment = Comment(off.note, "pricer")
            c += 1
        # tail
        for title, key in tail_cols:
            v = row.get(key)
            cell = ws.cell(rownum, c, v); cell.border = border
            if key in ("cheapest_unit", "cheapest_line") and isinstance(v, (int, float)):
                cell.number_format = '#,##0.0000' if key == "cheapest_unit" else '#,##0.00'
            if key == "alt_note" and v:
                cell.fill = orange
                cell.alignment = Alignment(wrap_text=True)
            c += 1

        status = (row.get("status") or "").lower()
        if "not found on any" in status or "no mpn" in status:
            for cc in range(1, len(headers_titles) + 1):
                ws.cell(rownum, cc).fill = red
        if isinstance(row.get("cheapest_line"), (int, float)):
            grand_cheapest += row["cheapest_line"]
        rownum += 1

    # totals
    rownum += 1
    label_col = len(base_cols) + len(sources) + 1
    lc = ws.cell(rownum, label_col, f"BASKET TOTAL if each source bought alone ({sym}):")
    lc.font = Font(bold=True); rownum += 1
    # per-source basket totals row (only lines that source can supply)
    for s in sources:
        ws.cell(rownum, base_cols.__len__() + 1, f"{s}: {sym}{per_source_total[s]:,.2f}").font = Font(color="333333")
        rownum += 1
    tc = ws.cell(rownum + 1, label_col, f"OPTIMIZED TOTAL (cheapest per line) ({sym}):")
    tc.font = Font(bold=True)
    vc = ws.cell(rownum + 1, label_col + 1, round(grand_cheapest, 2))
    vc.font = Font(bold=True); vc.number_format = '#,##0.00'

    # widths
    ws.column_dimensions["A"].width = 12
    ws.column_dimensions["B"].width = 16
    ws.column_dimensions["C"].width = 22
    ws.column_dimensions["D"].width = 40
    for c in range(5, len(headers_titles) + 1):
        ws.column_dimensions[get_column_letter(c)].width = 13
    # widen Status + Cheaper-Alternate (the last two columns)
    ws.column_dimensions[get_column_letter(len(headers_titles) - 1)].width = 22
    ws.column_dimensions[get_column_letter(len(headers_titles))].width = 40
    ws.freeze_panes = ws.cell(hr + 1, 4)
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(headers_titles))}{hr}"

    # ---- Sources sheet ----
    s2 = wb.create_sheet("Sources")
    s2.append(["Source", "Lines found", "Note"])
    for cell in s2[1]:
        cell.font = head_font; cell.fill = head_fill
    for name, st in meta["stats"].items():
        s2.append([name, st["found"], st["note"]])
    s2.append([])
    s2.append(["Display currency", disp])
    s2.append(["USD/INR rate", round(meta["usd_inr"], 4), meta["fx_note"]])
    s2.append(["Note", "Prices exclude shipping, GST/customs duty, and any minimum-order effects."])
    s2.append(["Note", "Indian shops (Sharvi/Sunrom/Robu/Evelta) index by description; "
                       "FUZZY-matched cells (yellow) may not be the exact part — verify via the cell's link."])
    s2.column_dimensions["A"].width = 18
    s2.column_dimensions["C"].width = 70

    # ---- Overview / Purchase Plan sheet (first tab) ----
    _write_overview(wb, rows, meta, boards,
                    dict(head_font=head_font, head_fill=head_fill, src_fill=src_fill,
                         border=border, best_fill=best_fill, red=red))

    wb.save(path)


def _write_overview(wb, rows, meta, boards, st):
    """A vendor-wise purchase plan: for each vendor, the parts to buy and the
    total to pay it (based on the cheapest-per-line assignment). LCSC-Alt lines
    are purchased from LCSC (the alternate part)."""
    from openpyxl.styles import Font, Alignment, PatternFill
    from openpyxl.utils import get_column_letter

    disp = meta["disp"]
    sym = "₹" if disp == "INR" else "$"

    def vendor_of(src):
        return "LCSC" if src == "LCSC-Alt" else src

    plan = {}          # vendor -> list of line dicts
    unsourced = []
    for row in rows:
        src = row.get("cheapest_source")
        line = row.get("cheapest_line")
        if not src or line is None:
            unsourced.append(row)
            continue
        v = vendor_of(src)
        off = (row.get("offers") or {}).get(src)
        # the actual part you order (LCSC-Alt = a different, cheaper MPN)
        buy_mpn = row["mpn"]
        note = ""
        if src == "LCSC-Alt" and off is not None:
            buy_mpn = off.matched_mpn or row["mpn"]
            note = f"alternate for {row['mpn']}"
        plan.setdefault(v, []).append({
            "refdes": row.get("refdes", ""), "buy_mpn": buy_mpn,
            "orig_mpn": row["mpn"], "qty": row.get("order_qty", 0),
            "unit": row.get("cheapest_unit"), "line": line, "note": note,
            "url": (off.url if off else ""), "sku": (off.sku if off else "")})

    totals = {v: sum(x["line"] for x in items) for v, items in plan.items()}
    order = sorted(plan, key=lambda v: totals[v], reverse=True)
    grand = sum(totals.values())

    ws = wb.create_sheet("Overview", 0)
    title_fill = st["head_fill"]
    hf, ff = st["head_font"], st["head_font"]
    ws.cell(1, 1, "Purchase Plan — split by cheapest vendor").font = Font(bold=True, size=14)
    ws.cell(2, 1, f"Boards: {boards}   ·   {disp}   ·   USD/INR {meta['usd_inr']:.2f}   ·   "
                  f"buy each part from the vendor below to hit the optimized total"
            ).font = Font(italic=True, color="555555")

    # --- summary table ---
    r = 4
    heads = ["Vendor", "Parts", "Total Qty", f"Amount to pay ({sym})", "% of spend"]
    for c, h in enumerate(heads, 1):
        cell = ws.cell(r, c, h); cell.font = st["head_font"]
        cell.fill = st["head_fill"]; cell.border = st["border"]
        cell.alignment = Alignment(horizontal="center")
    r += 1
    for v in order:
        items = plan[v]
        amt = totals[v]
        ws.cell(r, 1, v).font = Font(bold=True)
        ws.cell(r, 2, len(items))
        ws.cell(r, 3, sum(x["qty"] for x in items)).number_format = '#,##0'
        ac = ws.cell(r, 4, round(amt, 2)); ac.number_format = '#,##0.00'
        pc = ws.cell(r, 5, (amt / grand) if grand else 0); pc.number_format = '0.0%'
        for c in range(1, 6):
            ws.cell(r, c).border = st["border"]
        r += 1
    # total row
    tf = PatternFill("solid", fgColor="DDEBF7")
    ws.cell(r, 1, "OPTIMIZED TOTAL").font = Font(bold=True)
    ws.cell(r, 2, sum(len(plan[v]) for v in plan)).font = Font(bold=True)
    tc = ws.cell(r, 4, round(grand, 2)); tc.font = Font(bold=True); tc.number_format = '#,##0.00'
    for c in range(1, 6):
        ws.cell(r, c).fill = tf; ws.cell(r, c).border = st["border"]
    if unsourced:
        r += 1
        uc = ws.cell(r, 1, f"Not sourced — verify ({len(unsourced)} line(s))")
        uc.font = Font(bold=True, color="9C0006"); uc.fill = st["red"]

    # --- per-vendor breakdown ---
    r += 3
    detail_heads = ["Ref Des", "Part to order", "Qty", f"Unit ({sym})", f"Line ({sym})", "Note / link"]
    for v in order:
        band = ws.cell(r, 1, f"▼  {v}   —   {sym}{totals[v]:,.2f}   ({len(plan[v])} part(s))")
        band.font = Font(bold=True, color="FFFFFF"); band.fill = st["src_fill"]
        for c in range(2, 7):
            ws.cell(r, c).fill = st["src_fill"]
        r += 1
        for c, h in enumerate(detail_heads, 1):
            hc = ws.cell(r, c, h); hc.font = Font(bold=True); hc.border = st["border"]
        r += 1
        for x in sorted(plan[v], key=lambda z: -(z["line"] or 0)):
            ws.cell(r, 1, x["refdes"])
            ws.cell(r, 2, x["buy_mpn"])
            ws.cell(r, 3, x["qty"]).number_format = '#,##0'
            ws.cell(r, 4, round(x["unit"], 4) if x["unit"] is not None else None).number_format = '#,##0.0000'
            ws.cell(r, 5, round(x["line"], 2) if x["line"] is not None else None).number_format = '#,##0.00'
            ws.cell(r, 6, x["note"] or x["url"] or x["sku"])
            for c in range(1, 7):
                ws.cell(r, c).border = st["border"]
            r += 1
        r += 1   # gap between vendors

    for col, w in zip("ABCDEF", [26, 30, 10, 12, 12, 46]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A5"


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(description="Compare BOM prices across LCSC, "
                                             "DigiKey, Mouser, Sharvi, Sunrom, Robu, Evelta.")
    ap.add_argument("bom", nargs="?")
    ap.add_argument("--boards", type=int, default=1)
    ap.add_argument("-o", "--output")
    ap.add_argument("--config")
    ap.add_argument("--no-alternates", action="store_true")
    ap.add_argument("--brands", default=",".join(DEFAULT_BRANDS))
    ap.add_argument("--currency", choices=["INR", "USD"], help="override display currency")
    args = ap.parse_args(argv)

    if not args.bom:
        ap.error("provide a BOM file")
    if not os.path.exists(args.bom):
        ap.error(f"file not found: {args.bom}")

    config = load_config(args.config)
    if args.currency:
        config["display_currency"] = args.currency
    alt_brands = [b.strip() for b in args.brands.split(",") if b.strip()]
    output = args.output or (os.path.splitext(args.bom)[0] + "_multi.xlsx")

    bom = load_bom(args.bom)
    print(f"Loaded {len(bom)} line(s). Building {args.boards} board(s).", file=sys.stderr)

    t0 = time.time()
    rows, meta = price_bom_multi(bom, args.boards, config,
                                 do_alternates=not args.no_alternates,
                                 alt_brands=alt_brands)
    write_excel(rows, meta, output, args.boards, alt_brands)
    priced = sum(1 for r in rows if r["status"] == "OK")
    print(f"\nDone in {time.time() - t0:.0f}s. {priced}/{len(rows)} priced.\n"
          f"Wrote {output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
