# Multi-distributor pricing

The tool can compare each BOM line across **LCSC, DigiKey, Mouser, Sharvi,
Sunrom, Robu, and Evelta**, convert everything to one currency (₹ or $), and
pick the cheapest available part.

Run it from the window (`run_gui.bat` → tick the sources you want) or the CLI:

```bash
python multi_pricer.py my_bom.xlsx --boards 100 --currency INR -o my_bom_multi.xlsx
```

## What each source gives you

| Source | Works out of the box? | How | Match quality |
|---|---|---|---|
| **LCSC** | ✅ | website API | exact (by MPN) |
| **DigiKey** | 🔑 needs free API key | official API | exact (by MPN) |
| **Mouser** | 🔑 needs free API key | official API | exact (by MPN) |
| **Robu** | ✅ (needs `curl_cffi`) | Next.js search API via TLS impersonation | exact-ish — see below |
| **Evelta** | ✅ | hosted search API (`searchserverapi.com`) | exact-ish — see below |
| **Sharvi** | ✅ | store JSON API | **fuzzy** — verify |
| **Sunrom** | ✅ | HTML scrape | **fuzzy** — verify |

**Match confidence:** LCSC/DigiKey/Mouser match on an authoritative manufacturer
part-number field → always **exact**. The Indian shops list by description, so
the tool only treats them as "exact" when the listing clearly *leads with* the
MPN and isn't a dev board/module; otherwise the match stays **fuzzy** (yellow
cell, "verify" note). This guards the classic trap where searching
`STM32F103C8T6` returns a *Blue Pill dev board* rather than the bare chip — that
listing is demoted to fuzzy and never allowed to win the "Cheapest" column.
Robu and Evelta index MPNs well and usually return the real part (their prices
are often the lowest), so they legitimately win many passive/IC lines — but
always open the cell's link to confirm before a big buy.

**Robu note:** Robu sits behind Cloudflare, which blocks plain scripts. The tool
reaches it with `curl_cffi` (impersonating a real browser's TLS fingerprint),
rotating through a few impersonation profiles with retries. This is inherently a
bit fragile — if Robu suddenly returns "unreachable", it's Cloudflare tightening;
usually a re-run or a wait clears it. `pip install curl_cffi` is required (in
`requirements.txt`); without it, Robu reports "needs curl_cffi" and the rest of
the tool works fine.

## Cheaper-alternate search (by description)

For every **resistor / ceramic capacitor** line, the tool also searches each site
by the part's *specs* (package + value + tolerance + voltage/power/dielectric,
read from the description) to find a **cheaper electrically-equivalent part** — a
different MPN that's still a drop-in. The single cheapest compatible, in-stock
alternate is shown in the **"Cheaper Alternate (verify)"** column, e.g.:

> `Robu: AC0402FR-0710KL-YAGEO … @ ₹0.090  (−25% vs exact)`

**Same manufacturer only.** The alternate search is restricted to the
manufacturer named in the BOM's *Manufacturer* column — a Yageo line only yields
a cheaper *Yageo* part (e.g. RC-series → AC-series), a Murata line only a cheaper
Murata part. The brand is added to the site query and any off-brand candidate is
rejected. If there's no cheaper part from that maker, the cell is blank.

Notes:
- Only R/C are auto-alternated — for those the description fully defines the part
  so a drop-in is determinable. For ICs/connectors/etc. a "cheaper different
  part" can't be judged safely from a description, so no alternate is suggested.
- The match is deliberately conservative (same package + exact value; tolerance
  equal-or-tighter; voltage/power/dielectric not *worse*), but hobby-site titles
  are terse — **always open the listing to confirm before buying.** That's why
  the column says "verify".
- It adds noticeable time (an extra spec search per unique value on each site,
  Robu especially). Turn it off with `"cross_alternates": false` in `config.json`
  or by unticking "Find cheaper … alternates" in the window.

## The report

The workbook has three sheets:

**Overview** (first tab) — a **purchase plan split by vendor**: a summary table of
each vendor, how many parts and the **total amount to pay that vendor** (plus % of
spend), then a per-vendor breakdown listing exactly what to order (ref des, part,
qty, unit price, line total, product link). LCSC-Alt lines are listed under LCSC
with the alternate part number. This is the "place these orders" view.

**Comparison** — the full side-by-side detail:

- One price column per source (in your display currency). Hover a cell for the
  matched part, SKU, stock, and a link.
- **Cheapest Source / Cheapest Unit / Cheapest Line** — the best *authoritative*
  (MPN-matched), in-stock price. If the exact part is out of stock everywhere,
  the status says so; if only fuzzy matches exist, it says "verify".
- A **Sources** sheet lists how many lines each source matched, plus the FX rate
  used and caveats.
- Prices exclude shipping, GST/customs duty, and minimum-order effects.

## Getting the free DigiKey & Mouser API keys

Both are free. Do this once, then paste the keys into `config.json` (copy
`config.example.json` first).

**Mouser** (simplest):
1. Go to the Mouser API portal (mouser.in/api-hub / mouser.com → "API").
2. Request a **Search API** key (instant, free). You'll get a key like
   `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`.
3. Put it in `config.json` → `"mouser": {"api_key": "YOUR_KEY"}`.

**DigiKey**:
1. Create a free account at developer.digikey.com and log in.
2. Create an **App/Organization**, then a **Production** app with the
   **Product Information V4** API enabled.
3. Copy the **Client ID** and **Client Secret** into `config.json` →
   `"digikey": {"client_id": "...", "client_secret": "..."}`.

`config.json` example:
```json
{
  "display_currency": "INR",
  "usd_inr": null,
  "enable": { "lcsc": true, "digikey": true, "mouser": true,
              "sharvi": true, "sunrom": true, "robu": true, "evelta": true },
  "digikey": { "client_id": "YOUR_ID", "client_secret": "YOUR_SECRET" },
  "mouser":  { "api_key": "YOUR_KEY" }
}
```

Until keys are added, DigiKey/Mouser columns simply stay blank (marked
"no API key" on the Sources sheet). Everything else still works.

## Currency

`display_currency` (or `--currency`) is `INR` or `USD`. USD sources are
converted at a live USD/INR rate fetched once per day (cached in `.fx_cache.json`).
Pin a fixed rate with `"usd_inr": 95.5` for offline/reproducible runs.

## Robu & Evelta — now working

Both are live and often give the **lowest prices**:

- **Evelta** — its storefront search is hosted on `searchserverapi.com` (not
  behind Cloudflare), so it's reached with a plain request. It carries real ICs
  (e.g. the bare STM32F103C8T6, not just dev boards).
- **Robu** — reached via `curl_cffi` TLS-impersonation (see the Robu note
  above). Very cheap on passives, indexes MPNs well.

If Robu intermittently says "unreachable", that's Cloudflare — re-run or wait a
minute. Everything else keeps working regardless.

