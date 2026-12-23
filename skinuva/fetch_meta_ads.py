#!/usr/bin/env python3
"""
Meta Ads fetcher — Skinuva (Ozlee dashboard).

Pulls campaign-day insights from the Meta Marketing API and writes
skinuva/data/meta_ads.json, keyed by month label ("December 2026") the same way
walmart_ads.json is, so the dashboard can replace the Google Sheet's hand-typed Meta
row with API figures and fall back to the Sheet when this file has no month.

Credentials:
  META_ACCESS_TOKEN  — System User token with ads_read (GitHub secret of the same name)
  META_AD_ACCOUNT_ID — optional; defaults to Skinuva's account
  META_API_VERSION   — optional; defaults below

Attribution: "adSales" is Meta's attributed purchase value (default attribution window),
NOT Shopify revenue. Like Google's conversion value it runs high against real sales, so
the dashboard labels it as Meta-attributed. Total Sales/TACOS never use it.

Never invents numbers. A month that fails to fetch keeps whatever was stored before.
"""

import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    print("Missing dependency: pip install requests")
    sys.exit(1)

AD_ACCOUNT_ID = os.environ.get("META_AD_ACCOUNT_ID", "158641324835379").replace("act_", "")
API_VERSION   = os.environ.get("META_API_VERSION", "v25.0")
OUT_PATH      = Path(__file__).parent / "data" / "meta_ads.json"
MONTH_NAMES   = ["January", "February", "March", "April", "May", "June", "July",
                 "August", "September", "October", "November", "December"]

# First run backfills from here; later runs refresh the current and previous two months,
# because Meta restates conversions for days after the click.
BACKFILL_FROM   = date(2026, 1, 1)
REFRESH_MONTHS  = 3

# Purchase action types, best first. omni_purchase is Meta's de-duplicated count across
# pixel, CAPI and app; the others are fallbacks for accounts that report differently.
# Summing several of these double-counts, which is exactly the inflation we've fought on
# Google — so the FIRST one present per row is used, never a sum.
PURCHASE_TYPES = ["omni_purchase", "offsite_conversion.fb_pixel_purchase", "purchase"]


def month_key(d):
    return f"{MONTH_NAMES[d.month - 1]} {d.year}"


def first_of_month(d):
    return d.replace(day=1)


def shift_months(d, n):
    y, m = d.year, d.month + n
    while m <= 0:
        m += 12; y -= 1
    while m > 12:
        m -= 12; y += 1
    return date(y, m, 1)


def pick_action(rows, types=PURCHASE_TYPES):
    """Value of the first purchase type present. Never sums across types."""
    by_type = {r.get("action_type"): r.get("value") for r in (rows or [])}
    for t in types:
        if t in by_type and by_type[t] not in (None, ""):
            try:
                return float(by_type[t])
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def fetch_insights(token, since, until):
    """Campaign-day rows for [since, until]. Paginates. Raises on API error with the
    body printed, so a failure says WHY rather than a bare status code."""
    url = f"https://graph.facebook.com/{API_VERSION}/act_{AD_ACCOUNT_ID}/insights"
    params = {
        "access_token":   token,
        "level":          "campaign",
        "fields":         "campaign_id,campaign_name,spend,impressions,clicks,actions,action_values",
        "time_increment": 1,
        "time_range":     json.dumps({"since": since.isoformat(), "until": until.isoformat()}),
        "limit":          500,
    }
    rows, page = [], 0
    while url:
        for attempt in range(5):
            resp = requests.get(url, params=params, timeout=60)
            if resp.status_code in (429, 500, 502, 503) or (
                    resp.status_code == 400 and '"code":17' in resp.text):   # rate limit
                wait = 30 * (2 ** attempt)
                print(f"    ⏳ Meta throttled ({resp.status_code}) — waiting {wait}s")
                time.sleep(wait)
                continue
            break
        if not resp.ok:
            print(f"  ✗ Meta API refused: HTTP {resp.status_code}")
            print(f"    Meta's reason: {resp.text[:400]}")
            resp.raise_for_status()
        body = resp.json()
        rows.extend(body.get("data", []))
        url = (body.get("paging") or {}).get("next")
        params = None            # the "next" URL already carries every parameter
        page += 1
    print(f"  ✓ {len(rows)} campaign-day rows ({page} page(s)) for {since} → {until}")
    return rows


def summarise(rows):
    """Collapse campaign-day rows into {month: {totals, campaigns[]}} and {day: totals}."""
    months, daily = {}, {}
    for r in rows:
        d = r.get("date_start")
        if not d:
            continue
        mk = month_key(date.fromisoformat(d))
        spend  = float(r.get("spend") or 0)
        imps   = int(float(r.get("impressions") or 0))
        clicks = int(float(r.get("clicks") or 0))
        orders = pick_action(r.get("actions"))
        value  = pick_action(r.get("action_values"))

        m = months.setdefault(mk, {"spend": 0.0, "adSales": 0.0, "orders": 0.0,
                                   "impressions": 0, "clicks": 0, "_camps": {}})
        for k, v in (("spend", spend), ("adSales", value), ("orders", orders),
                     ("impressions", imps), ("clicks", clicks)):
            m[k] += v
        c = m["_camps"].setdefault(r.get("campaign_id") or r.get("campaign_name"),
                                   {"name": r.get("campaign_name", ""), "spend": 0.0,
                                    "adSales": 0.0, "orders": 0.0,
                                    "impressions": 0, "clicks": 0})
        for k, v in (("spend", spend), ("adSales", value), ("orders", orders),
                     ("impressions", imps), ("clicks", clicks)):
            c[k] += v

        dd = daily.setdefault(d, {"spend": 0.0, "adSales": 0.0, "orders": 0.0,
                                  "impressions": 0, "clicks": 0})
        for k, v in (("spend", spend), ("adSales", value), ("orders", orders),
                     ("impressions", imps), ("clicks", clicks)):
            dd[k] += v

    out = {}
    for mk, m in months.items():
        camps = sorted(m.pop("_camps").values(), key=lambda c: -c["spend"])
        for c in camps:
            for k in ("spend", "adSales"):
                c[k] = round(c[k], 2)
            c["orders"] = round(c["orders"], 2)
        out[mk] = {
            "spend":       round(m["spend"], 2),
            "adSales":     round(m["adSales"], 2),
            "orders":      round(m["orders"], 2),
            "impressions": m["impressions"],
            "clicks":      m["clicks"],
            "campaigns":   [c for c in camps if c["spend"] > 0],
        }
    for d, v in daily.items():
        for k in ("spend", "adSales"):
            v[k] = round(v[k], 2)
        v["orders"] = round(v["orders"], 2)
    return out, daily


def main():
    token = (os.environ.get("META_ACCESS_TOKEN") or "").strip()
    if not token:
        print("META_ACCESS_TOKEN not set — skipping Meta fetch; the Sheet's Meta row stays in use.")
        return 0

    existing = {}
    if OUT_PATH.exists():
        try:
            existing = json.loads(OUT_PATH.read_text()) or {}
        except Exception as e:
            print(f"  ⚠ could not read existing meta_ads.json ({e}) — starting fresh")

    today = date.today()
    until = today - timedelta(days=1)
    have_months = existing.get("months") or {}
    since = BACKFILL_FROM if not have_months else shift_months(first_of_month(today), -(REFRESH_MONTHS - 1))
    if until < since:
        print("  nothing to fetch yet (first day of the month)")
        return 0

    print(f"Meta Ads | act_{AD_ACCOUNT_ID} | {API_VERSION} | {since} → {until}")
    try:
        rows = fetch_insights(token, since, until)
    except Exception as e:
        print(f"  ✗ Meta fetch failed: {e}")
        print("  ↩ keeping every stored month untouched")
        return 1

    months, daily = summarise(rows)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    merged_months = dict(have_months)
    for mk, v in months.items():
        v["fetched_at"] = now
        merged_months[mk] = v          # refreshed months replace their stored copy
    merged_daily = dict(existing.get("daily") or {})
    merged_daily.update(daily)

    out = {
        "source":          "meta-marketing-api",
        "account_id":      f"act_{AD_ACCOUNT_ID}",
        "api_version":     API_VERSION,
        "attribution":     "Meta-attributed purchase value (account default window) — not Shopify revenue",
        "last_checked_at": now,
        "range":           {"since": since.isoformat(), "until": until.isoformat()},
        "months":          dict(sorted(merged_months.items(),
                                       key=lambda kv: (int(kv[0].split()[1]),
                                                       MONTH_NAMES.index(kv[0].split()[0])))),
        "daily":           dict(sorted(merged_daily.items())),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(out, indent=2))
    for mk in list(out["months"])[-3:]:
        m = out["months"][mk]
        roas = (m["adSales"] / m["spend"]) if m["spend"] else 0
        print(f"  {mk}: spend ${m['spend']:,.2f} | Meta-attributed sales ${m['adSales']:,.2f} "
              f"| {m['orders']:.0f} purchases | ROAS {roas:.2f}x")
    print(f"  ✓ wrote {OUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
