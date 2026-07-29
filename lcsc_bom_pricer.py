# -*- coding: utf-8 -*-
"""
lcsc_bom_pricer.py
==================
Price a BOM against LCSC and (optionally) swap resistors/capacitors for a
cheaper drop-in from an approved manufacturer list.

INPUT  : an .xlsx / .xls / .csv BOM. Columns are auto-detected (case-insensitive,
         fuzzy). It needs, at minimum, a manufacturer part-number column, a
         quantity column and a description column. A manufacturer/brand column
         and a reference-designator column are used if present.

QUANTITY: you give the number of BOARDS you intend to build (--boards N).
         For each line, order-qty = (per-board qty) x boards, and the LCSC unit
         price is taken from the price-break ladder that order-qty falls into.

ALTERNATES: for resistors and ceramic capacitors, the script searches LCSC for a
         *strict drop-in* (same package + value; tolerance equal-or-tighter;
         power/voltage equal-or-higher; caps same dielectric-or-better) whose
         manufacturer is one of the approved brands (default: Yageo, Walsin,
         UNI-ROYAL) and whose unit price is strictly lower. Only then is it
         proposed as a swap.

OUTPUT : a styled .xlsx with per-line pricing, the chosen alternate + savings,
         and a totals summary.

Usage:
    python lcsc_bom_pricer.py BOM.xlsx --boards 100 -o priced.xlsx
    python lcsc_bom_pricer.py BOM.csv  --boards 1000 --no-alternates
    python lcsc_bom_pricer.py --make-sample sample_bom.xlsx
"""

from __future__ import annotations

import argparse
import os
import sys
import time

# make console UTF-8 safe on Windows (Ω, ±, µ ...)
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

import pandas as pd

from lcsc_client import LCSCClient, LCSCError, Product
import specs as S

DEFAULT_BRANDS = ["Yageo", "Walsin", "UNI-ROYAL"]


# --------------------------------------------------------------------------- #
#  BOM ingest
# --------------------------------------------------------------------------- #
COLUMN_HINTS = {
    "mpn": ["manufacturer part", "mfr part", "mfg part", "part number", "part no",
            "partno", "mpn", "part#", "part #"],
    "manufacturer": ["manufacturer", "mfr", "mfg", "make", "brand", "supplier"],
    "qty": ["qty", "quantity", "qnty", "count", "pcs"],
    "description": ["description", "desc", "value", "comment"],
    "refdes": ["ref", "refdes", "reference", "designator", "designation"],
}


def _match_column(columns, hints, exclude=()):
    """Pick the column whose normalised header best matches any hint."""
    norm = {c: str(c).strip().lower() for c in columns}
    # exact-ish first
    for c, low in norm.items():
        if c in exclude:
            continue
        for h in hints:
            if low == h:
                return c
    # substring
    best = None
    for c, low in norm.items():
        if c in exclude:
            continue
        for h in hints:
            if h in low:
                # prefer the most specific (longest hint) match
                if best is None or len(h) > best[1]:
                    best = (c, len(h))
    return best[0] if best else None


def load_bom(path: str) -> pd.DataFrame:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".tsv", ".txt"):
        sep = "\t" if ext == ".tsv" else None
        df = pd.read_csv(path, sep=sep, engine="python", dtype=str).fillna("")
    else:
        df = pd.read_excel(path, dtype=str).fillna("")
    df.columns = [str(c).strip() for c in df.columns]

    cols = list(df.columns)
    mpn_col = _match_column(cols, COLUMN_HINTS["mpn"])
    mfr_col = _match_column(cols, COLUMN_HINTS["manufacturer"], exclude={mpn_col})
    qty_col = _match_column(cols, COLUMN_HINTS["qty"])
    desc_col = _match_column(cols, COLUMN_HINTS["description"], exclude={mpn_col, mfr_col})
    ref_col = _match_column(cols, COLUMN_HINTS["refdes"], exclude={mpn_col})

    if mpn_col is None:
        raise SystemExit(
            f"Could not find a manufacturer part-number column in {path}.\n"
            f"Columns seen: {cols}\n"
            f"Rename one to e.g. 'Manufacturer Part No.'")
    if qty_col is None:
        raise SystemExit(f"Could not find a quantity column in {path}. Columns: {cols}")

    print(f"[columns] MPN='{mpn_col}'  Mfr='{mfr_col}'  Qty='{qty_col}'  "
          f"Desc='{desc_col}'  Ref='{ref_col}'", file=sys.stderr)

    out = pd.DataFrame()
    out["refdes"] = df[ref_col] if ref_col else ""
    out["manufacturer"] = df[mfr_col] if mfr_col else ""
    out["mpn"] = df[mpn_col]
    out["description"] = df[desc_col] if desc_col else ""
    out["qty_per_board"] = df[qty_col].map(_parse_qty)
    # drop fully-empty rows
    out = out[(out["mpn"].str.strip() != "") | (out["description"].str.strip() != "")]
    return out.reset_index(drop=True)


def _parse_qty(v) -> float:
    try:
        return float(str(v).strip().replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------- #
#  Alternate search
# --------------------------------------------------------------------------- #
def find_alternate(client: LCSCClient, orig: Product, order_qty: int,
                   allowed_brands: list, max_candidates: int = 25):
    """Return (best_alt_product, best_alt_unit_price) or (None, None)."""
    ptype = S.part_type(orig.catalog, orig.description)
    if not ptype or not orig.wm_catalog_id:
        return None, None

    orig_specs = S.extract_specs(orig, ptype)
    if ptype == "resistor" and orig_specs.get("resistance") is None:
        return None, None
    if ptype == "capacitor" and orig_specs.get("capacitance") is None:
        return None, None

    keyword = S.build_search_keyword(orig_specs, ptype)
    if not keyword.strip():
        return None, None

    allowed_norm = {b.lower().replace("-", "").replace(" ", "") for b in allowed_brands}
    orig_unit = orig.unit_price(order_qty)

    try:
        candidates = client.category_search(keyword, orig.wm_catalog_id, size=max_candidates)
    except LCSCError as e:
        print(f"    [alt] search failed: {e}", file=sys.stderr)
        return None, None

    best, best_price = None, None
    for c in candidates:
        if c.code == orig.code:
            continue
        if c.stock <= 0:
            continue
        cb = c.brand.lower().replace("-", "").replace(" ", "")
        if cb not in allowed_norm:
            continue
        cspecs = S.extract_specs(c, ptype)
        ok, _reason = S.is_drop_in(orig_specs, cspecs, ptype)
        if not ok:
            continue
        price = c.unit_price(order_qty)
        if price is None:
            continue
        if orig_unit is not None and price >= orig_unit:   # must be cheaper
            continue
        if best_price is None or price < best_price:
            best, best_price = c, price
    return best, best_price


# --------------------------------------------------------------------------- #
#  Main pricing pass
# --------------------------------------------------------------------------- #
def price_bom(client: LCSCClient, bom: pd.DataFrame, boards: int,
              allowed_brands: list, do_alternates: bool,
              should_cancel=None) -> list:
    rows = []
    total = len(bom)
    for i, r in bom.iterrows():
        if should_cancel is not None and should_cancel():
            print("[cancelled] stopping before remaining lines.", file=sys.stderr)
            break
        mpn = str(r["mpn"]).strip()
        qty_board = float(r["qty_per_board"] or 0)
        order_qty = int(round(qty_board * boards))
        print(f"[{i + 1}/{total}] {mpn}  (order {order_qty})", file=sys.stderr)

        row = {
            "refdes": r["refdes"], "manufacturer": r["manufacturer"], "mpn": mpn,
            "description": r["description"], "qty_per_board": qty_board,
            "order_qty": order_qty,
            "lcsc_code": "", "lcsc_mpn": "", "lcsc_mfr": "", "lcsc_desc": "",
            "stock": "", "unit_price": None, "price_tier": "", "line_total": None,
            "alt_code": "", "alt_mfr": "", "alt_mpn": "", "alt_unit_price": None,
            "alt_line_total": None, "savings": None,
            "chosen_source": "", "chosen_unit_price": None, "chosen_line_total": None,
            "status": "",
        }

        if not mpn:
            row["status"] = "no MPN in BOM"
            rows.append(row)
            continue

        try:
            prod = client.lookup(mpn)
        except LCSCError as e:
            row["status"] = f"lookup error: {e}"
            rows.append(row)
            continue

        if prod is None:
            row["status"] = "NOT FOUND on LCSC"
            rows.append(row)
            continue

        unit = prod.unit_price(order_qty)
        tier = _tier_for(prod, order_qty)
        row.update({
            "lcsc_code": prod.code, "lcsc_mpn": prod.mpn, "lcsc_mfr": prod.brand,
            "lcsc_desc": prod.description, "stock": prod.stock,
            "unit_price": unit, "price_tier": tier,
            "line_total": (unit * order_qty) if unit is not None else None,
        })
        if prod.stock <= 0:
            row["status"] = "out of stock"
        elif unit is None:
            row["status"] = "no price"
        else:
            row["status"] = "OK"

        # default chosen = original
        row["chosen_source"] = "original"
        row["chosen_unit_price"] = unit
        row["chosen_line_total"] = row["line_total"]

        if do_alternates and unit is not None:
            alt, alt_price = find_alternate(client, prod, order_qty, allowed_brands)
            if alt and alt_price is not None:
                alt_total = alt_price * order_qty
                row.update({
                    "alt_code": alt.code, "alt_mfr": alt.brand, "alt_mpn": alt.mpn,
                    "alt_unit_price": alt_price, "alt_line_total": alt_total,
                    "savings": (row["line_total"] - alt_total),
                    "chosen_source": "alternate",
                    "chosen_unit_price": alt_price, "chosen_line_total": alt_total,
                })
                print(f"    [alt] {alt.brand} {alt.mpn} ({alt.code}) "
                      f"${alt_price:.4f} vs ${unit:.4f} -> save ${row['savings']:.2f}",
                      file=sys.stderr)
        rows.append(row)
    return rows


def _tier_for(prod: Product, qty: int) -> str:
    if not prod.price_list:
        return ""
    applicable = prod.price_list[0][0]
    for ladder, _ in prod.price_list:
        if qty >= ladder:
            applicable = ladder
    return f"{applicable}+"


# --------------------------------------------------------------------------- #
#  Excel output
# --------------------------------------------------------------------------- #
def write_excel(rows: list, path: str, boards: int, allowed_brands: list):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "BOM Pricing"

    headers = [
        ("Ref Des", "refdes"), ("BOM Mfr", "manufacturer"), ("BOM MPN", "mpn"),
        ("Description", "description"), ("Qty/Board", "qty_per_board"),
        ("Order Qty", "order_qty"),
        ("LCSC Code", "lcsc_code"), ("LCSC MPN", "lcsc_mpn"), ("LCSC Mfr", "lcsc_mfr"),
        ("Stock", "stock"), ("Unit $", "unit_price"), ("Tier", "price_tier"),
        ("Line $", "line_total"),
        ("Alt LCSC", "alt_code"), ("Alt Mfr", "alt_mfr"), ("Alt MPN", "alt_mpn"),
        ("Alt Unit $", "alt_unit_price"), ("Alt Line $", "alt_line_total"),
        ("Savings $", "savings"),
        ("Chosen", "chosen_source"), ("Chosen Unit $", "chosen_unit_price"),
        ("Chosen Line $", "chosen_line_total"), ("Status", "status"),
    ]
    money_keys = {"unit_price", "line_total", "alt_unit_price", "alt_line_total",
                  "savings", "chosen_unit_price", "chosen_line_total"}

    head_fill = PatternFill("solid", fgColor="1F4E78")
    head_font = Font(bold=True, color="FFFFFF")
    thin = Side(style="thin", color="D0D0D0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    red_fill = PatternFill("solid", fgColor="F8CBAD")     # not found / OOS
    green_fill = PatternFill("solid", fgColor="C6EFCE")   # alternate chosen

    # title rows
    ws.cell(1, 1, "LCSC BOM Pricing").font = Font(bold=True, size=14)
    ws.cell(2, 1, f"Boards: {boards}    Approved alt brands: {', '.join(allowed_brands)}"
                  f"    Prices in USD").font = Font(italic=True, color="555555")
    header_row = 4

    for c, (title, _) in enumerate(headers, start=1):
        cell = ws.cell(header_row, c, title)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    grand_orig = 0.0
    grand_chosen = 0.0
    grand_savings = 0.0

    rownum = header_row + 1
    for row in rows:
        for c, (_, key) in enumerate(headers, start=1):
            v = row.get(key)
            cell = ws.cell(rownum, c, v)
            cell.border = border
            if key in money_keys and isinstance(v, (int, float)):
                cell.number_format = '#,##0.0000' if "Unit" in headers[c - 1][0] else '#,##0.00'
            if key in ("qty_per_board", "order_qty", "stock") and isinstance(v, (int, float)):
                cell.number_format = '#,##0'
        # row highlighting
        status = (row.get("status") or "").lower()
        if "not found" in status or "out of stock" in status or "error" in status:
            for c in range(1, len(headers) + 1):
                ws.cell(rownum, c).fill = red_fill
        elif row.get("chosen_source") == "alternate":
            for c in range(1, len(headers) + 1):
                ws.cell(rownum, c).fill = green_fill

        if isinstance(row.get("line_total"), (int, float)):
            grand_orig += row["line_total"]
        if isinstance(row.get("chosen_line_total"), (int, float)):
            grand_chosen += row["chosen_line_total"]
        if isinstance(row.get("savings"), (int, float)):
            grand_savings += row["savings"]
        rownum += 1

    # totals
    rownum += 1
    total_defs = [
        ("TOTAL (all original parts)", grand_orig),
        ("TOTAL (with chosen alternates)", grand_chosen),
        ("TOTAL SAVINGS from alternates", grand_savings),
    ]
    for label, val in total_defs:
        lc = ws.cell(rownum, 12, label)
        lc.font = Font(bold=True)
        lc.alignment = Alignment(horizontal="right")
        vc = ws.cell(rownum, 13, val)
        vc.font = Font(bold=True)
        vc.number_format = '#,##0.00'
        rownum += 1

    # column widths
    widths = [10, 16, 22, 40, 9, 10, 11, 22, 14, 10, 9, 8, 10,
              11, 12, 22, 10, 11, 10, 11, 12, 13, 20]
    for c, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = ws.cell(header_row + 1, 1)
    ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(headers))}{header_row}"

    wb.save(path)


def make_sample(path: str):
    sample = pd.DataFrame([
        {"Ref Des": "R1,R2", "Manufacturer": "YAGEO", "Manufacturer Part No.": "RC0402FR-0710KL",
         "Quantity": 2, "Description": "RES 10K 1% 1/16W 0402"},
        {"Ref Des": "R3", "Manufacturer": "Vishay", "Manufacturer Part No.": "CRCW040210K0FKED",
         "Quantity": 1, "Description": "RES 10K 1% 0.063W 0402"},
        {"Ref Des": "C1,C2,C3", "Manufacturer": "Samsung", "Manufacturer Part No.": "CL05B104KO5NNNC",
         "Quantity": 3, "Description": "CAP CER 100nF 16V X7R 0402"},
        {"Ref Des": "C4", "Manufacturer": "Murata", "Manufacturer Part No.": "GRM155R71H103KA88D",
         "Quantity": 1, "Description": "CAP CER 10nF 50V X7R 0402"},
        {"Ref Des": "U1", "Manufacturer": "STMicroelectronics", "Manufacturer Part No.": "STM32F103C8T6",
         "Quantity": 1, "Description": "MCU ARM Cortex-M3 LQFP-48"},
    ])
    if path.lower().endswith(".csv"):
        sample.to_csv(path, index=False)
    else:
        sample.to_excel(path, index=False)
    print(f"Wrote sample BOM -> {path}")


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(description="Price a BOM on LCSC with optional "
                                             "cheaper R/C drop-in alternates.")
    ap.add_argument("bom", nargs="?", help="input BOM (.xlsx/.xls/.csv)")
    ap.add_argument("--boards", type=int, default=1,
                    help="number of boards to build (default 1). "
                         "order-qty per line = qty/board x boards")
    ap.add_argument("-o", "--output", help="output .xlsx (default: <bom>_priced.xlsx)")
    ap.add_argument("--no-alternates", action="store_true",
                    help="do not search for cheaper R/C alternates")
    ap.add_argument("--brands", default=",".join(DEFAULT_BRANDS),
                    help="comma-separated approved alternate manufacturers "
                         f"(default: {','.join(DEFAULT_BRANDS)})")
    ap.add_argument("--sleep", type=float, default=2.5,
                    help="minimum seconds between LCSC requests (default 2.5)")
    ap.add_argument("--no-cache", action="store_true", help="ignore/skip the response cache")
    ap.add_argument("--make-sample", metavar="PATH",
                    help="write a sample BOM to PATH and exit")
    args = ap.parse_args(argv)

    if args.make_sample:
        make_sample(args.make_sample)
        return 0

    if not args.bom:
        ap.error("provide a BOM file (or use --make-sample PATH)")
    if not os.path.exists(args.bom):
        ap.error(f"file not found: {args.bom}")

    allowed_brands = [b.strip() for b in args.brands.split(",") if b.strip()]
    output = args.output or (os.path.splitext(args.bom)[0] + "_priced.xlsx")

    bom = load_bom(args.bom)
    print(f"Loaded {len(bom)} line item(s). Building {args.boards} board(s).", file=sys.stderr)

    cache_dir = None if args.no_cache else None  # default cache dir inside client
    client = LCSCClient(min_interval=args.sleep, verbose=True,
                        cache_dir=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                               ".lcsc_cache"))
    if args.no_cache:
        # route cache to a throwaway dir so nothing is read/written persistently
        import tempfile
        client.cache_dir = tempfile.mkdtemp(prefix="lcsc_nocache_")

    t0 = time.time()
    rows = price_bom(client, bom, args.boards, allowed_brands,
                     do_alternates=not args.no_alternates)
    write_excel(rows, output, args.boards, allowed_brands)

    found = sum(1 for r in rows if r["status"] == "OK")
    swapped = sum(1 for r in rows if r["chosen_source"] == "alternate")
    saved = sum(r["savings"] for r in rows if isinstance(r.get("savings"), (int, float)))
    print(f"\nDone in {time.time() - t0:.0f}s. "
          f"{found}/{len(rows)} priced, {swapped} cheaper alternate(s), "
          f"est. savings ${saved:,.2f}.\nWrote {output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
