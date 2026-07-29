# LCSC BOM Pricer

Price a BOM against **LCSC** and, for resistors and ceramic capacitors,
automatically propose a cheaper **drop-in** part from an approved manufacturer
list (default: **Yageo, Walsin, UNI-ROYAL**).

## What it does

1. Reads your BOM (`.xlsx` / `.xls` / `.csv`). Columns are auto-detected:
   manufacturer part number, quantity, description (and, if present,
   manufacturer and reference designator).
2. Looks up each part on LCSC and reads its **price-break ladder**
   (100+ / 1,000+ / 10,000+ …).
3. You give the **number of boards** to build. For each line
   `order qty = (qty per board) × boards`, and the **unit price is taken from
   the LCSC tier that order qty falls into**.
4. For each resistor / MLCC capacitor it searches LCSC for a **strict drop-in**:
   - same package **and** same value (resistance / capacitance)
   - tolerance equal-or-tighter
   - power (R) / voltage (C) equal-or-higher, dielectric (C) same-or-better
   - manufacturer in the approved list, **in stock**, and **strictly cheaper**

   Only then is it proposed as a swap.
5. Writes a styled Excel report: per-line pricing, the chosen alternate +
   savings, and grand totals (original vs. optimized). Not-found / out-of-stock
   lines are highlighted red; swapped lines green.

## Requirements

- **Python 3.9+** with `pandas` and `openpyxl`:
  ```bash
  pip install -r requirements.txt
  ```
- **Node.js** on your PATH (`node --version`). It's used to decode LCSC's
  category pages for the alternate search. (Exact pricing works without it; the
  alternate search needs it.)

## Usage — window (easiest)

Double-click **`run_gui.bat`** (or run `python lcsc_bom_gui.py`). A window opens:

1. **Browse…** to your BOM file.
2. Type the **number of boards**.
3. (Optional) edit the approved alternate brands or untick the alternate search.
4. Press **Run**. Progress streams live; when it finishes, **Open report** /
   **Open folder** appear.

## Usage — command line

Make a sample BOM to see the expected shape:
```bash
python lcsc_bom_pricer.py --make-sample sample_bom.xlsx
```

Price a BOM for a build of 100 boards:
```bash
python lcsc_bom_pricer.py my_bom.xlsx --boards 100 -o my_bom_priced.xlsx
```

For a 1,000-board run (cheaper unit prices at the higher tier):
```bash
python lcsc_bom_pricer.py my_bom.xlsx --boards 1000
```

### Options

| Option | Meaning |
|---|---|
| `--boards N` | Number of boards to build (default `1`). Drives order qty & price tier. |
| `-o, --output FILE` | Output `.xlsx` (default `<bom>_priced.xlsx`). |
| `--no-alternates` | Skip the resistor/capacitor alternate search. |
| `--brands "Yageo,Walsin,UNI-ROYAL"` | Approved alternate manufacturers. |
| `--sleep SECONDS` | Min delay between LCSC requests (default `2.5`). Raise if throttled. |
| `--no-cache` | Ignore the on-disk response cache. |
| `--make-sample PATH` | Write a sample BOM and exit. |

## BOM column detection

Headers are matched case-insensitively. Recognized aliases include:

- **Part number**: `Manufacturer Part No.`, `MPN`, `Part Number`, `Part No`, …
- **Manufacturer**: `Manufacturer`, `Mfr`, `Make`, `Brand`, …
- **Quantity**: `Quantity`, `Qty`, `Pcs`, …
- **Description**: `Description`, `Desc`, `Value`, `Comment`
- **Ref des** (optional): `Ref Des`, `Reference`, `Designator`

If a required column can't be found, rename it to one of the aliases above.

## Notes & caveats

- **Prices are in USD** and reflect LCSC list price at fetch time (excludes
  shipping, tax, and LCSC minimum-order effects). Reels / minimum order
  quantities are not forced into the line total — the total uses the quantity
  you actually need.
- The tool is **polite**: it rate-limits, backs off on HTTP 429/403, and caches
  responses in `.lcsc_cache/` so re-runs are fast and light. Delete that folder
  to force a fresh fetch.
- The alternate search is intentionally **conservative** (true drop-in only).
  Widen it by editing the rules in `specs.py` (`is_drop_in`).
- This uses LCSC's public website endpoints, which can change without notice.
  If lookups start failing, the request/parse logic lives in `lcsc_client.py`.

## Files

| File | Purpose |
|---|---|
| `lcsc_bom_pricer.py` | CLI entry point: BOM ingest, pricing, output. |
| `lcsc_client.py` | LCSC HTTP client (lookup, search, cache, backoff). |
| `specs.py` | Spec parsing + drop-in compatibility rules. |
| `nuxt_decode.js` | Node helper: decodes LCSC category pages to JSON. |
