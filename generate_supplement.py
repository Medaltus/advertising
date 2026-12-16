#!/usr/bin/env python3
"""
generate_supplement.py
Converts ads_data.js (output of fetch_ads_data.py) into api_supplement.json,
which the deployed Vercel dashboard reads from /data/api_supplement.json.

Run this immediately AFTER fetch_ads_data.py:
    python3 fetch_ads_data.py
    python3 deploy/generate_supplement.py

The script:
  - Reads ads_data.js from the parent directory (same folder as fetch_ads_data.py)
  - Groups daily timeline data into monthly buckets per brand
  - Packages campaign data under the most recent month in the window
  - Writes deploy/data/api_supplement.json

Then commit and push — Vercel auto-deploys.
"""

import calendar
import json
import re
import sys
import time
import unicodedata   # accent-stripping for branded search-term detection

# A re-fetch must return at least this fraction of the stored value to replace it.
# Deliberately loose — a genuine halving of a month is rare but possible, whereas the
# measurement failures seen on this pipeline land at 12-20%.
REFETCH_COLLAPSE_FLOOR = 0.5
from pathlib import Path
from collections import defaultdict
from datetime import datetime, date, timedelta, timezone

MONTH_NAMES = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December',
]


def month_key(date_str: str) -> str:
    """'2026-05-15' → 'May 2026'"""
    dt = datetime.strptime(date_str, '%Y-%m-%d')
    return f"{MONTH_NAMES[dt.month - 1]} {dt.year}"


def safe_div(a, b):
    return round(a / b, 4) if b else None


def acos_pct(spend, sales):
    if not sales or sales == 0:
        return None
    return round((spend / sales) * 100, 1)


def parse_ads_js(path: Path) -> dict:
    content = path.read_text()
    # Strip the JS variable wrapper
    content = re.sub(r'^/\*.*?\*/\s*const ADS_DATA\s*=\s*', '', content, flags=re.DOTALL)
    content = content.rstrip(';\n').strip()
    return json.loads(content)


def build_daily_archive(data: dict) -> dict:
    """
    Store per-brand per-day ad rows (+ per-campaign breakdown) for date-range queries.
    Structure: {"YYYY-MM-DD": {"brands": {"BrandName": {spend, adSales, orders, clicks,
                impressions, campaigns: {"CampaignName": {spend, adSales, orders, ...}}}}}}
    NOTE: totalSales is NOT included — it's a monthly SP-API metric, not a true daily value.
    Merged into medaltus_daily_archive.json — new data wins, old days preserved.
    """
    entries: dict = {}

    for brand in data.get('brands', []):
        name            = brand.get('name', '')
        timeline        = brand.get('timeline', [])
        camp_timeline   = brand.get('campaign_timeline', [])

        # Build per-date campaign lookup from campaign_timeline
        camp_by_date: dict = {}
        for ct in camp_timeline:
            d = ct.get('date')
            if not d:
                continue
            camp_by_date[d] = {
                c['name']: {
                    'spend':       round(float(c.get('spend', 0) or 0), 2),
                    'adSales':     round(float(c.get('sales', 0) or 0), 2),
                    'orders':      int(c.get('purchases', 0) or 0),
                    'clicks':      int(c.get('clicks', 0) or 0),
                    'impressions': int(c.get('impressions', 0) or 0),
                }
                for c in ct.get('campaigns', [])
                if c.get('name')
            }

        for row in timeline:
            d = row.get('date')
            if not d:
                continue
            if d not in entries:
                entries[d] = {'brands': {}}
            brand_entry = {
                'spend':       round(float(row.get('spend', 0) or 0), 2),
                'adSales':     round(float(row.get('sales', 0) or 0), 2),
                'orders':      int(row.get('purchases', 0) or 0),
                'clicks':      int(row.get('clicks', 0) or 0),
                'impressions': int(row.get('impressions', 0) or 0),
            }
            if d in camp_by_date:
                brand_entry['campaigns'] = camp_by_date[d]
            entries[d]['brands'][name] = brand_entry

    return entries


# ── Branded search terms ──────────────────────────────────────────────────────
# Top Performing and Opportunities are prospecting columns: their job is to surface
# NON-branded terms worth targeting. Own-brand terms crowd them out and tell you
# nothing you didn't know -- Skinuva's Top Performing was 8 of 10 branded
# ("skinuva scar cream", "skinuva", "skinuva scar gel", ...), leaving two ASIN rows.
#
# Filtering happens BEFORE the top-10 trim, so the columns are refilled with the next
# best non-branded terms rather than just being left short.
#
# Only the brand's OWN names are filtered. Competitor terms ("arnicare bruise pills",
# "amica bruise pills") are deliberately kept -- those are conquesting targets and
# often the most valuable rows in the list. ASIN rows are kept too.
#
# Aliases exist because real queries are messy. Observed in live data:
#   spaced      "skin uva scar cream for eyelids"   -> skinuva
#   accented    "clöud café bt21 matcha latte"      -> cloud cafe
#   reordered   "cafe cloud cold brew"              -> cloud cafe
#   reversed    "scar cream skinuva"                -> skinuva
#   misspelled  "bjord collagen"                    -> just bjorn
#   sub-brand   "skinuva brite"                     -> skinuva
BRAND_QUERY_ALIASES = {
    'Skinuva':        ['skinuva', 'skin uva', 'skinuva brite', 'skinuvabrite'],
    'eraclea':        ['eraclea', 'eraclia', 'erakleia'],
    'Cloud Cafe':     ['cloud cafe', 'cloud café', 'cloud coffee', 'cafe cloud'],
    'Just Bjorn':     ['just bjorn', 'bjorn', 'bjord', 'bjorne'],
    'The Creme Shop': ['creme shop', 'cremeshop', 'the creme shop'],
    'dearcloud':      ['dearcloud', 'dear cloud'],
    'evolis':         ['evolis'],
    'Hillside':       ['hillside'],
    'HighOnLove':     ['highonlove', 'high on love'],
    'MiGuard':        ['miguard', 'mi guard'],
    'PB & Jay':       ['pb & jay', 'pb and jay', 'pbjay', 'pb jay'],
    'Amala':          ['amala'],
    'Collagelee':     ['collagelee', 'collagelée'],
    'Skinside':       ['skinside', 'skin side'],
    'Cosmette':       ['cosmette'],
    'Beautility':     ['beautility'],
}


def _norm_query(s):
    """
    Lowercase, strip accents, drop everything that isn't a letter or digit.

    Collapsing separators is what makes 'skin uva' and 'clöud café' match 'skinuva'
    and 'cloudcafe' -- the two most common ways a branded query fails a naive
    substring test.
    """
    s = unicodedata.normalize('NFKD', str(s or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]', '', s)


def _brand_tokens(alias):
    return [t for t in re.split(r'[^a-z0-9]+', _strip_accents_lower(alias)) if t]


def _strip_accents_lower(s):
    s = unicodedata.normalize('NFKD', str(s or '').lower())
    return ''.join(c for c in s if not unicodedata.combining(c))


def is_branded_query(query, brand_name) -> bool:
    """
    True when `query` contains the brand's own name in any of its observed forms.

    Two tests, both needed:
      1. Normalised substring — catches exact, reversed, spaced and accented forms.
      2. All-tokens-present (any order) — catches reordering, e.g. 'cafe cloud cold
         brew' against 'cloud cafe', which substring matching misses.

    Requiring ALL of a multi-word brand's tokens is what keeps this from firing on
    generic queries: 'cloud' or 'cafe' alone is not enough, so 'collagen coffee
    creamer' and 'sugar free latte' stay in the list.
    """
    aliases = BRAND_QUERY_ALIASES.get(brand_name)
    if not aliases:
        # Unknown brand: fall back to its own name so a newly-onboarded brand still
        # gets filtered rather than silently reverting to the old behaviour.
        aliases = [brand_name]
    nq = _norm_query(query)
    if not nq:
        return False
    q_tokens = set(t for t in re.split(r'[^a-z0-9]+', _strip_accents_lower(query)) if t)
    for alias in aliases:
        na = _norm_query(alias)
        if na and na in nq:
            return True
        a_tokens = _brand_tokens(alias)
        if len(a_tokens) > 1 and set(a_tokens).issubset(q_tokens):
            return True
    return False


def build_search_term_insights(search_terms: list, brand_name: str = None) -> dict:
    """
    Categorize a brand's search terms into 3 buckets, top 10 each.
    - top_performing:  ACOS < 40%, spend >= $5, sales > 0  → sorted by sales desc
    - wasted_spend:    spend >= $5, sales == 0 or ACOS > 100% → sorted by spend desc
    - opportunities:   CVR > 3%, spend < $30, sales > 0    → sorted by cvr desc

    `brand_name` enables own-brand filtering on top_performing and opportunities —
    see BRAND_QUERY_ALIASES. wasted_spend and cpc_changes are NOT filtered: branded
    spend with no sales, or a branded CPC spiking, is exactly what you want to see.
    """
    top, wasted, opps = [], [], []

    for t in search_terms:
        spend = t.get('spend', 0) or 0
        sales = t.get('sales', 0) or 0
        acos  = t.get('acos')
        cvr   = t.get('cvr') or 0

        if spend >= 5 and sales > 0 and acos is not None and acos <= 40:
            top.append(t)
        if spend >= 5 and (sales == 0 or (acos is not None and acos > 100)):
            wasted.append(t)
        if cvr > 0.03 and spend < 30 and sales > 0:
            opps.append(t)

    # Drop own-brand terms from the two prospecting buckets, BEFORE the top-10 trim,
    # so the columns refill with the next best non-branded terms instead of coming out
    # short. wasted_spend and cpc_changes are left alone on purpose.
    if brand_name:
        _t0, _o0 = len(top), len(opps)
        top  = [t for t in top  if not is_branded_query(t.get('query'), brand_name)]
        opps = [t for t in opps if not is_branded_query(t.get('query'), brand_name)]
        _td, _od = _t0 - len(top), _o0 - len(opps)
        if _td or _od:
            print(f"    ℹ  {brand_name}: filtered {_td} branded from top_performing, "
                  f"{_od} from opportunities ({len(top)}/{len(opps)} non-branded remain)")

    top.sort(key=lambda x: x.get('sales', 0) or 0, reverse=True)
    wasted.sort(key=lambda x: x.get('spend', 0) or 0, reverse=True)
    opps.sort(key=lambda x: x.get('cvr', 0) or 0, reverse=True)

    # CPC changes: scan ALL search terms for biggest CPC increases vs 30-day avg
    cpc_changes = []
    for t in search_terms:
        daily = t.get('daily', [])
        if len(daily) < 2:
            continue
        avg_cpc = t.get('cpc') or 0
        if avg_cpc <= 0:
            continue
        latest_cpc = daily[-1].get('cpc', 0) or 0
        if latest_cpc <= 0:
            continue
        pct_change = (latest_cpc - avg_cpc) / avg_cpc * 100
        if pct_change > 0:
            cpc_changes.append({**t, '_latest_cpc': latest_cpc, '_cpc_change_pct': pct_change})

    cpc_changes.sort(key=lambda x: x.get('_cpc_change_pct', 0), reverse=True)

    def trim(terms):
        keys = ('query', 'spend', 'sales', 'acos', 'impressions',
                'clicks', 'ctr', 'cpc', 'purchases', 'cvr')
        return [
            {**{k: t.get(k) for k in keys}, 'daily': t.get('daily', [])}
            for t in terms[:10]
        ]

    def trim_cpc(terms):
        keys = ('query', 'spend', 'sales', 'acos', 'impressions',
                'clicks', 'ctr', 'cpc', 'purchases', 'cvr')
        return [
            {**{k: t.get(k) for k in keys},
             'daily':          t.get('daily', []),
             'latest_cpc':     round(t.get('_latest_cpc', 0), 4),
             'cpc_change_pct': round(t.get('_cpc_change_pct', 0), 1)}
            for t in terms[:10]
        ]

    return {
        'top_performing': trim(top),
        'wasted_spend':   trim(wasted),
        'opportunities':  trim(opps),
        'cpc_changes':    trim_cpc(cpc_changes),
    }


def build_asin_insights(asins: list) -> dict:
    """Categorize ASIN data into performance buckets, top 10 each."""
    top, wasted, opps = [], [], []

    for a in asins:
        spend = a.get('spend', 0) or 0
        sales = a.get('sales', 0) or 0
        acos  = a.get('acos')
        cvr   = a.get('cvr') or 0

        if spend >= 5 and sales > 0 and acos is not None and acos <= 35:
            top.append(a)
        if spend >= 5 and (sales == 0 or (acos is not None and acos > 100)):
            wasted.append(a)
        if cvr > 0.05 and spend < 50 and sales > 0:
            opps.append(a)

    top.sort(key=lambda x: x.get('sales', 0) or 0, reverse=True)
    wasted.sort(key=lambda x: x.get('spend', 0) or 0, reverse=True)
    opps.sort(key=lambda x: x.get('cvr', 0) or 0, reverse=True)

    def trim(items):
        keys = ('asin', 'sku', 'title', 'impressions', 'clicks', 'spend',
                'sales', 'purchases', 'acos', 'ctr', 'cpc', 'cvr')
        return [{k: a.get(k) for k in keys} for a in items[:10]]

    return {
        'top_performers': trim(top),
        'wasted_spend':   trim(wasted),
        'opportunities':  trim(opps),
        'all':            trim(asins[:50]),
    }


def build_placement_insights(placements: list) -> list:
    """Pass placement data through — already aggregated by fetch_ads_data.py."""
    return placements


def build_supplement(data: dict) -> dict:
    supplement = {}

    for brand in data.get('brands', []):
        name         = brand['name']
        timeline     = brand.get('timeline', [])
        campaigns    = brand.get('campaigns', [])
        search_terms = brand.get('search_terms', [])
        asins        = brand.get('asins', [])
        placements   = brand.get('placements', [])

        # ── Aggregate timeline into monthly buckets ─────────────────────────
        # NOTE: We do NOT aggregate the Amazon Ads 'totalSales' field.
        # That field is a rolling attribution-window metric, not a true daily
        # value — summing it across days inflates the number massively.
        # Real Total Sales (from SP-API via Easy-Insight) lives in the Google
        # Sheet and is preserved by the dashboard's merge logic.
        monthly: dict = defaultdict(lambda: {
            'spend': 0.0, 'sales': 0.0,
            'impressions': 0, 'clicks': 0, 'purchases': 0,
        })

        for row in timeline:
            mk = month_key(row['date'])
            m  = monthly[mk]
            m['spend']       += float(row.get('spend', 0) or 0)
            m['sales']       += float(row.get('sales', 0) or 0)
            m['impressions'] += int(row.get('impressions', 0) or 0)
            m['clicks']      += int(row.get('clicks', 0) or 0)
            m['purchases']   += int(row.get('purchases', 0) or 0)

        if not monthly:
            continue

        # Determine the latest month so we can attach campaigns to it
        sorted_months = sorted(monthly.keys(),
                               key=lambda x: datetime.strptime(x, '%B %Y'))
        latest_month  = sorted_months[-1]

        for mk, m in monthly.items():
            spend     = round(m['spend'], 2)
            sales     = round(m['sales'], 2)
            impr      = m['impressions']
            clicks    = m['clicks']
            purchases = m['purchases']

            # Campaign data: aggregate from campaign_timeline for this month only.
            # Using the full 'campaigns' list (31-day window aggregate) would inflate
            # the latest-month campaign totals to include prior-month dates.
            brand_campaigns = []
            if mk == latest_month:
                camp_timeline = brand.get('campaign_timeline', [])
                camp_by_id: dict = {}
                for ct_entry in camp_timeline:
                    if month_key(ct_entry.get('date', '')) != latest_month:
                        continue
                    for c in ct_entry.get('campaigns', []):
                        cid = c.get('id') or c.get('name', '')
                        if cid not in camp_by_id:
                            camp_by_id[cid] = {
                                'name': c.get('name', ''), 'spend': 0.0, 'sales': 0.0,
                                'impressions': 0, 'clicks': 0, 'purchases': 0,
                            }
                        camp_by_id[cid]['spend']       += float(c.get('spend', 0) or 0)
                        camp_by_id[cid]['sales']       += float(c.get('sales', 0) or 0)
                        camp_by_id[cid]['impressions'] += int(c.get('impressions', 0) or 0)
                        camp_by_id[cid]['clicks']      += int(c.get('clicks', 0) or 0)
                        camp_by_id[cid]['purchases']   += int(c.get('purchases', 0) or 0)
                for c in sorted(camp_by_id.values(), key=lambda x: x['spend'], reverse=True):
                    cspend = round(c['spend'], 2)
                    csales = round(c['sales'], 2)
                    brand_campaigns.append({
                        'name':        c['name'],
                        'source':      'AMAZON',
                        'spend':       cspend,
                        'adSales':     csales,
                        'acos':        acos_pct(cspend, csales),
                        'impressions': c['impressions'],
                        'clicks':      c['clicks'],
                        'orders':      c['purchases'] if c['purchases'] else None,
                    })

            if mk not in supplement:
                supplement[mk] = {'brands': []}

            supplement[mk]['brands'].append({
                'name':              name,
                'spend':             spend,
                'adSales':           sales,
                'acos':              acos_pct(spend, sales),
                'totalSales':        None,
                'tacos':             None,
                'impressions':       impr,
                'clicks':            clicks,
                'ctr':               safe_div(clicks * 100, impr),
                'cpc':               safe_div(spend, clicks),
                'cr':                None,
                'orders':            purchases if purchases else None,
                'aov':               round(sales / purchases, 2) if purchases and sales else None,
                'pctFromAds':        None,
                'salesVolume':       None,
                'momAcos':           None,
                'momTacos':          None,
                'campaigns':         brand_campaigns,
                # brand name passed so own-brand terms can be filtered out of the
                # prospecting buckets (see BRAND_QUERY_ALIASES).
                'searchTermInsights': build_search_term_insights(search_terms, name) if mk == latest_month else None,
                'productInsights':    build_asin_insights(asins) if mk == latest_month else None,
                'placementInsights': build_placement_insights(placements) if mk == latest_month else None,
            })

    # ── Compute month-level portfolio totals ────────────────────────────────
    for mk, entry in supplement.items():
        brands = entry['brands']
        t_spend  = round(sum(b['spend'] or 0 for b in brands), 2)
        t_sales  = round(sum(b['adSales'] or 0 for b in brands), 2)
        t_impr   = sum(b['impressions'] or 0 for b in brands)
        t_clicks = sum(b['clicks'] or 0 for b in brands)
        t_orders = sum(b['orders'] or 0 for b in brands)

        entry.update({
            'spend':       t_spend,
            'adSales':     t_sales,
            'acos':        acos_pct(t_spend, t_sales),
            'totalSales':  None,
            'tacos':       None,
            'impressions': t_impr,
            'clicks':      t_clicks,
            'ctr':         safe_div(t_clicks * 100, t_impr),
            'cpc':         safe_div(t_spend, t_clicks),
            'cr':          None,
            'orders':      t_orders if t_orders else None,
            'aov':         None,
        })
        # Sort brands by spend descending
        entry['brands'].sort(key=lambda b: b['spend'] or 0, reverse=True)

    # ── Sort months chronologically ─────────────────────────────────────────
    return dict(sorted(
        supplement.items(),
        key=lambda x: datetime.strptime(x[0], '%B %Y')
    ))


def enrich_with_sp_sales(supplement: dict, cfg: dict, existing: dict = None) -> None:
    """
    Populate totalSales and tacos in the supplement using SP-API data.
    Calls SP-API once per calendar month that appears in the supplement.

    `existing` is the previously-committed api_supplement.json (if any). If the
    SP-API call fails outright, or comes back without a value for a given brand,
    we fall back to the last known-good totalSales/tacos for that month/brand
    instead of leaving it None. Without this, a single transient SP-API failure
    (rate limit, timeout, auth hiccup) silently zeroes out Total Sales/TACOS on
    the live dashboard, even though yesterday's real numbers were fine.
    """
    # Support both local dev (script in deploy/ subdir) and CI (script at repo root)
    for p in [str(Path(__file__).parent.parent), str(Path(__file__).parent)]:
        if p not in sys.path:
            sys.path.insert(0, p)
    from fetch_total_sales import fetch_brand_sales_for_period  # noqa

    # Months before this date use the Google Sheet for totalSales.
    # June 2026 and later always use SP-API.
    API_ERA_START = (2026, 6)

    today = date.today()
    existing = existing or {}

    for mk, entry in supplement.items():
        month_dt  = datetime.strptime(mk, '%B %Y')
        if (month_dt.year, month_dt.month) < API_ERA_START:
            # Pre-API era: totalSales comes from the Google Sheet.
            continue

        prev_entry  = existing.get(mk) or {}
        prev_brands = {b['name']: b for b in prev_entry.get('brands', [])}

        first_day = date(month_dt.year, month_dt.month, 1)

        if month_dt.year == today.year and month_dt.month == today.month:
            last_day = today - timedelta(days=1)
        else:
            _, last_num = calendar.monthrange(month_dt.year, month_dt.month)
            last_day = date(month_dt.year, month_dt.month, last_num)

        start_str = first_day.isoformat()
        end_str   = last_day.isoformat()

        print(f"\n  [{mk}] Fetching SP-API sales {start_str} → {end_str}…")
        try:
            brand_sales = fetch_brand_sales_for_period(cfg, start_str, end_str)
        except Exception as exc:
            print(f"  ⚠  SP-API failed for {mk}: {exc}")
            if prev_entry.get('totalSales') is not None:
                print(f"  ↩  Falling back to last known totalSales for {mk}: "
                      f"${prev_entry['totalSales']:,.2f} (SP-API fetch failed — not overwriting with null)")
                entry['totalSales'] = prev_entry.get('totalSales')
                entry['tacos']      = prev_entry.get('tacos')
                # Carry the ORIGINAL measurement time forward, and say plainly that
                # this figure is recycled. Without these two fields the fallback is
                # indistinguishable from a successful fetch that returned the same
                # number, which is exactly how this went unnoticed for two weeks.
                entry['totalSalesAsOf'] = prev_entry.get('totalSalesAsOf')
                entry['totalSalesStale'] = True
                for b in entry['brands']:
                    pb = prev_brands.get(b['name'])
                    if pb:
                        b['totalSales'] = pb.get('totalSales')
                        b['tacos']      = pb.get('tacos')
            else:
                print(f"  ⚠  No previous data to fall back to for {mk} — totalSales will be None")
            continue

        # Brand-level totalSales + tacos — only overwrite when SP-API actually
        # returned a value for this brand. If it's missing from the response,
        # fall back to the last known value rather than zeroing it out.
        for b in entry['brands']:
            ts = brand_sales.get(b['name'])
            pb_guard = prev_brands.get(b['name']) or {}
            prev_ts  = pb_guard.get('totalSales')
            # Never let a re-fetch destroy a known-good month. A completed month's
            # revenue does not fall 80%+ on a later re-fetch while ad spend holds —
            # that is the measurement breaking, not the business. Happened twice:
            # the Canada ASIN-cache incident, then again from 2026-08-20 when Skinuva
            # fell from ~$132K to ~$17K. Both times correct history was overwritten
            # and served for weeks. See REFETCH_COLLAPSE_FLOOR.
            if (ts is not None and isinstance(prev_ts, (int, float)) and prev_ts > 0
                    and ts < prev_ts * REFETCH_COLLAPSE_FLOOR):
                print(f"  ✗ [{mk}] {b['name']}: re-fetch returned ${ts:,.2f} against a "
                      f"stored ${prev_ts:,.2f} ({ts / prev_ts * 100:.1f}%) — REJECTED, "
                      f"keeping the stored value.")
                try:
                    from fetch_total_sales import record_integrity_failure
                    record_integrity_failure(
                        f"{b['name']} {mk}: re-fetched totalSales ${ts:,.2f} is only "
                        f"{ts / prev_ts * 100:.1f}% of the stored ${prev_ts:,.2f} — kept "
                        f"the stored value, investigate the SP-API brand split")
                except Exception:
                    pass
                ts = None   # fall through to the "reuse previous" branch below

            if ts is not None:
                b['totalSales'] = ts
                b['tacos']      = acos_pct(b['spend'], ts) if ts else None
            else:
                pb = prev_brands.get(b['name'])
                if pb and pb.get('totalSales') is not None:
                    b['totalSales'] = pb.get('totalSales')
                    b['tacos']      = pb.get('tacos')

        # Portfolio-level totalSales = sum of brand totals; tacos = spend / totalSales
        t_total = sum(b['totalSales'] or 0 for b in entry['brands'])
        entry['totalSales'] = round(t_total, 2) if t_total else None
        entry['tacos']      = acos_pct(entry['spend'], entry['totalSales'])

        # Record WHEN this month's revenue was actually measured. Ad spend refreshes
        # from a different API, so a failing revenue fetch does not stop the file
        # changing — it just recycles the old revenue under a new spend. December 2026
        # sat at exactly $32,202.69 for sixteen consecutive refreshes while spend went
        # from $7.4K to $15.2K, and TACOS drifted from 16.6% to 47.1% with nothing
        # anywhere reporting a problem. This stamp is what makes that detectable.
        entry['totalSalesAsOf'] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        entry.pop('totalSalesStale', None)

        apply_refunds_to_entry(entry, mk)


_REFUNDS_CACHE = {}


def _load_refunds():
    """data/refunds_by_month.json -> {month: {brand: amount}}. Cached, never raises."""
    if _REFUNDS_CACHE:
        return _REFUNDS_CACHE
    path = Path(__file__).parent / 'data' / 'refunds_by_month.json'
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text()) or {}
        except Exception as e:
            print(f"  ⚠  could not read refunds_by_month.json: {e}")
            data = {}
    _REFUNDS_CACHE['_'] = data
    return _REFUNDS_CACHE


def apply_refunds_to_entry(entry: dict, mk: str) -> None:
    """
    Attach Amazon refunds and net sales to one month, per brand and portfolio-wide.

    totalSales is SP-API orderedProductSales — measured when the order is PLACED, with
    nothing deducted for returns. Refunds run 2-5% of revenue every month, so the
    headline figure overstates realised revenue and TACOS reads better than reality.
    The Ozlee dashboard has surfaced this for a while; Medaltus never had it, even
    though refunds_by_month.json already carries every Medaltus brand (August 2026:
    dearcloud $570, The Creme Shop $414, evolis $299, ...).

    Written as separate fields rather than netted into totalSales, so the gross number
    stays comparable with Seller Central and with anything previously reported.

    Attributed to the month the REFUND POSTED, not the month of the original order —
    a December sale refunded in January lands in January. So net sales means "sales
    this month minus refunds processed this month", not a restatement.

    A month with no refunds entry is left with refunds=None (unknown), NOT 0. The
    dashboard then falls back to gross rather than claiming zero returns.
    """
    all_refunds = (_load_refunds() or {}).get('_') or {}
    month_refunds = all_refunds.get(mk)
    if not month_refunds:
        return

    total_ref = 0.0
    any_brand = False
    for b in entry['brands']:
        amt = month_refunds.get(b['name'])
        if amt is None:
            continue
        amt = round(float(amt), 2)
        b['refunds'] = amt
        b['refundsSource'] = 'sp-api-finances'
        ts = b.get('totalSales')
        b['netTotalSales'] = round(ts - amt, 2) if ts is not None else None
        b['netTacos'] = (acos_pct(b['spend'], b['netTotalSales'])
                         if b.get('netTotalSales') else None)
        total_ref += amt
        any_brand = True

    if not any_brand:
        return
    entry['refunds'] = round(total_ref, 2)
    entry['refundsSource'] = 'sp-api-finances'
    ts = entry.get('totalSales')
    entry['netTotalSales'] = round(ts - total_ref, 2) if ts is not None else None
    entry['netTacos'] = (acos_pct(entry['spend'], entry['netTotalSales'])
                         if entry.get('netTotalSales') else None)
    print(f"  ✓ [{mk}] refunds ${total_ref:,.2f} applied "
          f"({sum(1 for b in entry['brands'] if 'refunds' in b)} brands) — "
          f"net sales ${entry['netTotalSales']:,.2f}"
          if entry.get('netTotalSales') is not None else
          f"  ✓ [{mk}] refunds ${total_ref:,.2f} applied (totalSales unknown)")


def fetch_daily_brand_sales(cfg: dict, dates: list) -> dict:
    """
    For each date in dates, fetch per-brand total sales via SP-API.
    Returns {date: {brand_name: total_sales_float}}.
    Only call for dates missing totalSales or within the last 3 days.
    """
    for p in [str(Path(__file__).parent.parent), str(Path(__file__).parent)]:
        if p not in sys.path:
            sys.path.insert(0, p)
    import fetch_total_sales as _fts
    from fetch_total_sales import fetch_brand_sales_for_period  # noqa

    result = {}
    total = len(dates)
    for i, date_str in enumerate(sorted(dates), 1):
        remaining = _fts.budget_remaining()
        if remaining is not None and remaining <= 0:
            print(f"  ⏹  SP-API time budget used up — skipping remaining "
                  f"{total - i + 1} day(s), including {date_str}")
            break
        print(f"  [{i}/{total}] SP-API brand sales for {date_str}…")
        try:
            brand_sales = fetch_brand_sales_for_period(cfg, date_str, date_str)
            result[date_str] = brand_sales
        except Exception as exc:
            print(f"  ⚠  SP-API failed for {date_str}: {exc}")
        # GET_SALES_AND_TRAFFIC_REPORT has a tight quota — submitting one report
        # per day back-to-back exhausts it after ~2-3 calls (seen as an
        # immediate 429 QuotaExceeded on every subsequent day). fetch_total_sales
        # now retries on 429 with backoff, but spacing requests out here too
        # means most days succeed on the first try instead of needing to wait
        # out a penalty every time.
        if i < total:
            time.sleep(10)
    return result


def main():
    script_dir = Path(__file__).parent.resolve()
    # ads_data.js lives next to fetch_ads_data.py, one level above deploy/
    ads_js  = script_dir.parent / 'ads_data.js'
    if not ads_js.exists():
        ads_js = script_dir / 'ads_data.js'  # CI fallback: repo root = deploy/
    out_dir = script_dir / 'data'
    out_json = out_dir / 'api_supplement.json'

    if not ads_js.exists():
        print(f"✗ ads_data.js not found at {ads_js}")
        print("  Run fetch_ads_data.py first.")
        sys.exit(1)

    print(f"Reading {ads_js} ...")
    data = parse_ads_js(ads_js)
    fetched_at = data.get('fetched_at', 'unknown')
    print(f"  Fetched at: {fetched_at}  |  {len(data.get('brands', []))} brands")

    supplement = build_supplement(data)

    # ── Load config once for all SP-API enrichment ──────────────────────────
    cfg_path = script_dir.parent / 'config.json'
    if not cfg_path.exists():
        cfg_path = script_dir / 'config.json'  # CI fallback: repo root = deploy/
    cfg = None
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text())
        except Exception as exc:
            print(f"\n⚠  Could not read config.json: {exc}")
    else:
        print(f"\n⚠  config.json not found at {cfg_path} — skipping all SP-API enrichment")

    # ── Load existing (last-committed) supplement early ─────────────────────
    # Used both as a fallback source if SP-API enrichment fails below, and
    # later to preserve historical months outside the current lookback window.
    existing = {}
    if out_json.exists():
        try:
            existing = json.loads(out_json.read_text())
        except Exception as exc:
            print(f"\n⚠  Could not read existing supplement: {exc}")

    # Enrich supplement with SP-API total sales per calendar month
    if cfg:
        # Shared time budget for EVERY SP-API call made below (monthly
        # enrichment here, plus the daily backfill loop further down). Without
        # this, a rate-limited account makes each of the ~32 possible report
        # calls (2 months + up to 30 days) retry its own full ~11 minutes
        # before giving up, so one slow account can turn this step into an
        # hours-long grind instead of the ~5 minutes it normally takes. 8
        # minutes total is generous enough to ride out a real transient
        # blip but bounded enough that the step can't run away.
        for p in [str(Path(__file__).parent.parent), str(Path(__file__).parent)]:
            if p not in sys.path:
                sys.path.insert(0, p)
        import fetch_total_sales as _fts
        _fts.set_sp_api_time_budget(8 * 60)
        try:
            print("\nEnriching with SP-API total sales… (max 8 min total across all SP-API calls)")
            enrich_with_sp_sales(supplement, cfg, existing)
        except Exception as exc:
            print(f"\n⚠  SP-API enrichment failed: {exc}")
            print("   totalSales will be None — check config.json and SP-API credentials")

    out_dir.mkdir(parents=True, exist_ok=True)

    # ── Merge with existing data to preserve historical months ──────────────
    # Months outside the current lookback window are kept from the existing
    # file untouched; months inside the window are updated with fresh data.
    if existing:
        try:
            merged = {**existing, **supplement}  # fresh data wins for overlapping months
            supplement = dict(sorted(
                merged.items(),
                key=lambda x: datetime.strptime(x[0], '%B %Y')
            ))
            print(f"\n  Merged with existing file: {len(supplement)} total months retained")
        except Exception as exc:
            print(f"\n⚠  Could not merge with existing data: {exc} — writing fresh supplement")

    # NOTE: supplement is written after the daily archive is built and
    # archive-corrected below — do not write it here.

    # ── Build and merge medaltus_daily_archive.json ──────────────────────────
    daily_path = out_dir / 'medaltus_daily_archive.json'
    new_daily = build_daily_archive(data)

    existing_daily = {}
    if daily_path.exists():
        try:
            existing_daily = json.loads(daily_path.read_text())
        except Exception:
            pass

    # Merge per-day: fresh ad-spend fields win, but merge into the existing
    # record rather than replacing it wholesale. entry['brands'] (this run's
    # ads-data-only payload) never contains 'totalSales' — it's bolted on
    # separately below by the SP-API step. A plain dict.update() at the
    # brand-record level would blow away that 'totalSales' every run (since
    # the fresh record simply doesn't have the key), forcing every day in the
    # lookback window to be re-fetched from SP-API from scratch each time
    # instead of accumulating. Merging preserves it.
    for d, entry in new_daily.items():
        if d not in existing_daily:
            existing_daily[d] = {'brands': {}}
        for brand_name, fresh_brand_data in entry['brands'].items():
            if brand_name in existing_daily[d]['brands']:
                existing_daily[d]['brands'][brand_name].update(fresh_brand_data)
            else:
                existing_daily[d]['brands'][brand_name] = fresh_brand_data

    merged_daily = dict(sorted(existing_daily.items()))

    # ── Fetch per-brand daily SP-API total sales ─────────────────────────────
    # Fetch days that are missing totalSales OR within the last 3 days
    # (recent days may not yet be finalized in the SP-API).
    # After the first backfill run, only ~3 days are fetched per daily refresh.
    if cfg:
        try:
            today = date.today()
            lookback = cfg.get('lookback_days', 30)
            cutoff       = (today - timedelta(days=lookback)).isoformat()
            refresh_from = (today - timedelta(days=3)).isoformat()

            dates_to_fetch = [
                d for d in sorted(merged_daily.keys())
                if d >= cutoff and (
                    d >= refresh_from or
                    any('totalSales' not in v
                        for v in merged_daily[d]['brands'].values())
                )
            ]

            if dates_to_fetch:
                print(f"\nFetching SP-API daily brand sales for {len(dates_to_fetch)} days…")
                daily_sp = fetch_daily_brand_sales(cfg, dates_to_fetch)
                for d_str, brand_sales in daily_sp.items():
                    if d_str in merged_daily:
                        for brand, sales in brand_sales.items():
                            if brand in merged_daily[d_str]['brands']:
                                merged_daily[d_str]['brands'][brand]['totalSales'] = \
                                    round(float(sales), 2)
                print(f"✓ SP-API daily brand sales stored for {len(daily_sp)} days")
            else:
                print("\n✓ Daily archive SP-API data is up to date")
        except Exception as exc:
            print(f"\n⚠  Daily SP-API brand sales fetch failed: {exc}")

    daily_path.write_text(json.dumps(merged_daily, indent=2))
    print(f"✓ Updated {daily_path} ({len(merged_daily)} days)")

    # ── Correct supplement totals for completed months from the complete archive ─
    # The fresh ads_data.js covers only the last N days (lookback_days window).
    # When running in a new month (e.g. July), the early days of the prior month
    # (e.g. June 1-5) fall outside the window, causing the supplement to under-
    # count completed months. We re-derive brand and portfolio totals from the
    # complete daily archive, which accumulates every day permanently.
    print("\nCorrecting supplement month totals from complete daily archive…")
    today_month_str = date.today().strftime('%B %Y')

    # Aggregate archive into monthly brand totals (metrics + campaigns)
    archive_monthly: dict = defaultdict(lambda: defaultdict(lambda: {
        'spend': 0.0, 'adSales': 0.0, 'orders': 0, 'clicks': 0, 'impressions': 0,
    }))
    # { month: { brand: { campaign_name: {spend, adSales, orders, clicks, impressions} } } }
    archive_monthly_camps: dict = defaultdict(
        lambda: defaultdict(lambda: defaultdict(lambda: {
            'spend': 0.0, 'adSales': 0.0, 'orders': 0, 'clicks': 0, 'impressions': 0,
        }))
    )
    for d_str, day_entry in merged_daily.items():
        mk = month_key(d_str)
        for brand_name, brand_day in day_entry.get('brands', {}).items():
            b = archive_monthly[mk][brand_name]
            b['spend']       += float(brand_day.get('spend', 0) or 0)
            b['adSales']     += float(brand_day.get('adSales', 0) or 0)
            b['orders']      += int(brand_day.get('orders', 0) or 0)
            b['clicks']      += int(brand_day.get('clicks', 0) or 0)
            b['impressions'] += int(brand_day.get('impressions', 0) or 0)
            for camp_name, camp_data in brand_day.get('campaigns', {}).items():
                c = archive_monthly_camps[mk][brand_name][camp_name]
                c['spend']       += float(camp_data.get('spend', 0) or 0)
                c['adSales']     += float(camp_data.get('adSales', 0) or 0)
                c['orders']      += int(camp_data.get('orders', 0) or 0)
                c['clicks']      += int(camp_data.get('clicks', 0) or 0)
                c['impressions'] += int(camp_data.get('impressions', 0) or 0)

    # Apply archive-derived totals to supplement for all completed months
    for mk, entry in supplement.items():
        if mk == today_month_str:
            continue  # Current partial month: fresh data is the best available
        if mk not in archive_monthly:
            continue  # No archive data for this month — leave as-is
        arch_brands = archive_monthly[mk]
        for b in entry.get('brands', []):
            ab = arch_brands.get(b['name'])
            if not ab:
                continue
            b['spend']       = round(ab['spend'], 2)
            b['adSales']     = round(ab['adSales'], 2)
            b['orders']      = ab['orders'] if ab['orders'] else None
            b['clicks']      = ab['clicks']
            b['impressions'] = ab['impressions']
            b['acos']        = acos_pct(b['spend'], b['adSales'])
            b['ctr']         = safe_div(b['clicks'] * 100, b['impressions'])
            b['cpc']         = safe_div(b['spend'], b['clicks'])
            b['aov']         = (round(b['adSales'] / b['orders'], 2)
                                if b['orders'] and b['adSales'] else None)
            b['tacos']       = acos_pct(b['spend'], b.get('totalSales'))
            # Populate campaigns from daily archive
            arch_camps = archive_monthly_camps.get(mk, {}).get(b['name'], {})
            if arch_camps:
                b['campaigns'] = sorted([
                    {
                        'name':        cname,
                        'source':      'AMAZON',
                        'spend':       round(cd['spend'], 2),
                        'adSales':     round(cd['adSales'], 2),
                        'orders':      cd['orders'] or None,
                        'acos':        acos_pct(cd['spend'], cd['adSales']),
                        'clicks':      cd['clicks'],
                        'impressions': cd['impressions'],
                    }
                    for cname, cd in arch_camps.items()
                    if cd['spend'] > 0
                ], key=lambda c: c['spend'], reverse=True)
        # Recompute portfolio totals from corrected brand data
        brands = entry.get('brands', [])
        t_spend  = round(sum(b['spend'] or 0 for b in brands), 2)
        t_sales  = round(sum(b['adSales'] or 0 for b in brands), 2)
        t_impr   = sum(b['impressions'] or 0 for b in brands)
        t_clicks = sum(b['clicks'] or 0 for b in brands)
        t_orders = sum(b['orders'] or 0 for b in brands)
        entry.update({
            'spend':       t_spend,
            'adSales':     t_sales,
            'acos':        acos_pct(t_spend, t_sales),
            'impressions': t_impr,
            'clicks':      t_clicks,
            'ctr':         safe_div(t_clicks * 100, t_impr),
            'cpc':         safe_div(t_spend, t_clicks),
            'orders':      t_orders if t_orders else None,
            'tacos':       acos_pct(t_spend, entry.get('totalSales')),
        })
        print(f"  [{mk}] Archive-corrected: spend=${t_spend:,.2f}, "
              f"sales=${t_sales:,.2f}, orders={t_orders}")

    out_json.write_text(json.dumps(supplement, indent=2))
    print(f"\n✓ Wrote {out_json}")
    for mk, entry in supplement.items():
        print(f"  {mk}: {len(entry.get('brands', []))} brands | "
              f"spend=${entry['spend']:,.0f} | "
              f"adSales=${entry['adSales']:,.0f} | "
              f"acos={entry['acos']}%")

    print("\nNext steps:")
    print("  git add deploy/data/api_supplement.json deploy/data/medaltus_daily_archive.json")
    print("  git commit -m 'chore: refresh ad supplement data'")
    print("  git push  →  Vercel auto-deploys")


if __name__ == '__main__':
    main()
