#!/usr/bin/env python3
"""
Fast Sxxt price scanner.

Instead of loading the results web page for every date, it opens sxxt web page once
in a headless browser and then calls the same JSON API the page uses
(BookingService/GetOfferRecommendationsV2) for every pickup date/duration,
two at a time. ~550 searches (3 months x 6 durations) take about 4-6 minutes.

Setup:   pip install playwright && playwright install chromium
Run:     python sxxt_search.py                # one pass
         python sxxt_search.py --every 6h     # repeat
"""

import argparse, asyncio, csv, json, logging, re, time
from datetime import date, datetime, timedelta
from pathlib import Path

from playwright.async_api import async_playwright

# ----------------------------- settings ------------------------------------ #
BRANCH_ID     = "BRANCH:7399"                            # Belgrade Dunavska (permanent id;
                                                         # a temporary search id is created each run)
CAMPAIGN      = "partner-b2p-cbde-de"                    # Corporate Benefits DE
DAYS_AHEAD    = 91                                       # search window (~3 months)
DURATIONS     = [1, 2, 3, 4, 5, 6]                       # rental length, days
TIME          = "10:00"                                  # pickup and return time
CAR_FILTER    = re.compile(r"polo", re.I)                # matched against car title
AUTOMATIC     = True                                     # only automatic transmission
PARALLEL      = 2                                        # simultaneous requests
DELAY_MS      = 300                                      # pause before each request
# 5 parallel without pause triggered HTTP 403 (rate limit); 2 + 300 ms is safe.
TOP_N         = 10                     # cheapest hits shown per duration
OUT_DIR       = Path("sixt_results")
VERBOSE       = True     # True: every search is printed on screen; False: only to scan.log
                         # (retries/errors are always shown). --quiet sets this to False.
# ---------------------------------------------------------------------------- #

API_BASE = "https://grpc-prod.orange.sixt.com/com.sixt.service.rent_booking.api."

# Runs inside the sixt.de page: performs all searches with limited parallelism
# and returns only the matching offers (keeps transfer to Python small).
JS = r"""
async ({apiBase, campaign, branch, trips, parallel, delayMs, carRe, automatic}) => {
  const HEADERS = {'content-type': 'application/json', 'accept-language': 'de-DE,de',
                   'sx-platform': 'web-next', 'x-client-type': 'web', 'x-sx-tenant': '6'};
  // Sixt needs a short-lived "location selection" id for the branch; it expires,
  // so it is created at start and re-created whenever the API says it's gone.
  let location = null;
  const selectLocation = async () => {
    const r = await fetch(apiBase + 'SearchService/SelectLocation', {
      method: 'POST', headers: HEADERS,
      body: JSON.stringify({user_profile_id: '', location_purpose: 1, vehicle_type: 1,
                            auto_complete_session_id: crypto.randomUUID(), location_id: branch,
                            include_fastlane: null, sim_card_country_code: null})});
    const j = await r.json();
    if (!r.ok || !j.location_selection_id) throw new Error('SelectLocation failed: HTTP ' + r.status + ' ' + (j.message || ''));
    location = j.location_selection_id;
    await log({event: 'info', msg: `location ${branch} (${j.selected_location?.title || '?'}) → selection id ${location}`});
  };
  const re = new RegExp(carRe, 'i');
  const isAuto = o => /automat/i.test(o.car_info.subline || '') ||
                      /^..A/.test(o.offer_acriss_code || '');   // ACRISS 3rd letter A = automatic
  const sleep = ms => new Promise(s => setTimeout(s, ms));
  let pauseUntil = 0;              // shared back-off when Sixt starts refusing (403/429)
  // window.sixtLog is provided by Python (page.expose_function); every event is logged there
  const log = async ev => { try { await window.sixtLog(ev); } catch (e) {} };
  const one = async ([pu, ret]) => {
    const t0 = Date.now();
    const res = await search([pu, ret]);
    res.ms = Date.now() - t0;
    await log({event: 'result', ...res});
    return res;
  };
  const search = async ([pu, ret]) => {
    let lastStatus = null;
    for (let attempt = 0; attempt < 5; attempt++) {
      const tries = attempt + 1;
      while (Date.now() < pauseUntil) await sleep(500);
      await sleep(delayMs);
      try {
        const r = await fetch(apiBase + 'BookingService/GetOfferRecommendationsV2', {
          method: 'POST', headers: HEADERS,
          body: JSON.stringify({
            offer_matrix_id: crypto.randomUUID(), currency: 'EUR',
            trip_spec: {
              pickup_datetime: {value: pu}, return_datetime: {value: ret},
              pickup_location_selection_id: location, return_location_selection_id: location,
              vehicle_type: 10, user_profile_id: '', corporate_customer_number: '',
              campaign},
            enable_b2b_fallback: true})
        });
        lastStatus = r.status;
        if (r.status === 403 || r.status === 429) {        // rate limited: everyone waits
          const wait = 20000 * tries;
          pauseUntil = Math.max(pauseUntil, Date.now() + wait);
          await log({event: 'retry', pu, ret, tries, reason: `HTTP ${r.status} (rate limit), pausing ${wait / 1000}s`});
          continue;
        }
        if (r.status >= 500) {
          await log({event: 'retry', pu, ret, tries, reason: `HTTP ${r.status} (server error)`});
          await sleep(3000); continue;
        }
        if (!r.ok) {
          const msg = (await r.text().catch(() => '')).match(/"message":"([^"]*)"/)?.[1] || '';
          if (/LOCATION_SELECTION/.test(msg) && attempt < 4) {   // selection id expired
            await log({event: 'retry', pu, ret, tries, reason: msg + ' – creating a new one'});
            await selectLocation();
            continue;
          }
          return {pu, ret, tries, error: `HTTP ${r.status} ${msg}`.trim()};
        }
        const j = await r.json();
        const all = j.offers || [];
        // cheapest car of any kind: shows what was available when there is no match
        const anyBest = all.reduce((b, o) => {
          const v = o.price_total?.gross?.value;
          return v != null && (!b || v < b.total) ? {car: o.car_info.title, type: o.car_info.subline, total: v} : b;
        }, null);
        const offers = all
          .filter(o => re.test(o.car_info.title || '') && (!automatic || isAuto(o)))
          .map(o => ({
            car: o.car_info.title, type: o.car_info.subline, acriss: o.offer_acriss_code,
            total: o.price_total?.gross?.value, per_day: o.price_per_day?.gross?.value,
            without_discount: o.crossedout_price_total?.gross?.value,
            billed_days: o.calculated_rental_days, status: o.offer_availability_status}));
        return {pu, ret, tries, offers, cars_offered: all.length, cheapest_any: anyBest};
      } catch (e) {
        lastStatus = String(e);
        await log({event: 'retry', pu, ret, tries, reason: 'network error: ' + e});
        await sleep(3000);
      }
    }
    return {pu, ret, tries: 5, error: 'gave up after 5 tries, last: ' + lastStatus};
  };
  await selectLocation();
  const results = []; let i = 0;
  await Promise.all(Array.from({length: parallel}, async () => {
    while (i < trips.length) { const t = trips[i++]; results.push(await one(t)); }
  }));
  return results;
}
"""


def build_trips():
    trips, today = [], date.today()
    for d in range(1, DAYS_AHEAD + 1):
        pu = today + timedelta(days=d)
        for dur in DURATIONS:
            trips.append((f"{pu}T{TIME}", f"{pu + timedelta(days=dur)}T{TIME}"))
    return trips


def setup_logging():
    OUT_DIR.mkdir(exist_ok=True)
    log = logging.getLogger("sixt")
    if not log.handlers:
        log.setLevel(logging.DEBUG)
        fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = logging.FileHandler(OUT_DIR / "scan.log", encoding="utf-8")   # every run, appended
        fh.setFormatter(fmt); fh.setLevel(logging.DEBUG)
        ch = logging.StreamHandler()
        ch.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        ch.setLevel(logging.DEBUG if VERBOSE else logging.INFO)
        log.addHandler(fh); log.addHandler(ch)
    return log


def describe(r):
    """One readable line for a finished search."""
    pu, ret = datetime.fromisoformat(r["pu"]), datetime.fromisoformat(r["ret"])
    head = f"{pu:%a %Y-%m-%d %H:%M} → {ret:%a %Y-%m-%d %H:%M} ({(ret - pu).days}d)"
    if "error" in r:
        return logging.ERROR, f"{head}: ERROR {r['error']}"
    extra = f"  [{r['ms']} ms" + (f", {r['tries']} tries]" if r["tries"] > 1 else "]")
    if r["offers"]:
        cars = ", ".join(f"{o['car']} {o['type']} {o['total']:.2f} € ({o['per_day']:.2f}/day)"
                         for o in r["offers"])
        return logging.DEBUG, f"{head}: {cars}{extra}"
    any_ = r.get("cheapest_any")
    why = (f"no match among {r['cars_offered']} cars (cheapest: {any_['car']} {any_['total']:.2f} €)"
           if any_ else "no cars offered at all")
    return logging.DEBUG, f"{head}: {why}{extra}"


async def scan(trips, headful=False):
    log = logging.getLogger("sixt")
    done = {"n": 0}

    def on_event(ev):
        if ev["event"] == "info":
            log.info(ev["msg"])
            return
        if ev["event"] == "retry":
            log.warning(f"   retry {ev['pu']} → {ev['ret']} (try {ev['tries']}): {ev['reason']}")
            return
        done["n"] += 1
        level, line = describe(ev)
        log.log(level, f"[{done['n']}/{len(trips)}] {line}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not headful)
        page = await browser.new_page(locale="de-DE")
        await page.expose_function("sixtLog", on_event)
        # Open the site once so requests come from a normal sixt.de page.
        await page.goto("https://www.sixt.de/partners/corporatebenefitsde/",
                        wait_until="domcontentloaded")
        res = await page.evaluate(JS, {
            "apiBase": API_BASE, "campaign": CAMPAIGN, "branch": BRANCH_ID,
            "trips": trips, "parallel": PARALLEL, "delayMs": DELAY_MS,
            "carRe": CAR_FILTER.pattern, "automatic": AUTOMATIC})
        await browser.close()
        return res


WEEKEND_COMBOS = [("Fri", "Sun"), ("Fri", "Mon"), ("Sat", "Sun"), ("Sat", "Mon")]


def weekend_report(rows, daily, log):
    """Weekend deals: pickup Fri/Sat, return Sun/Mon. Uses the cheapest matching
    car per search (rows are sorted by total, so the first hit is the cheapest)."""
    best = {}  # (pickup date, return date) -> cheapest row
    for r in rows:
        pu = datetime.fromisoformat(r["pickup"].replace(" ", "T"))
        ret = datetime.fromisoformat(r["return"].replace(" ", "T"))
        if (f"{pu:%a}", f"{ret:%a}") in WEEKEND_COMBOS and (ret - pu).days <= 3:
            best.setdefault((pu.date(), ret.date()), r)
    if not best:
        log.info("\nWeekend deals: no matching offers")
        return

    # one line per weekend, keyed by that weekend's Friday
    weekends = {}
    for (pu, ret), r in best.items():
        friday = pu - timedelta(days=(pu.weekday() - 4) % 7)
        weekends.setdefault(friday, {})[(f"{pu:%a}", f"{ret:%a}")] = r
    log.info("\nWeekend deals (pickup Fri/Sat 10:00, return Sun/Mon 10:00; * = cheapest that weekend):")
    for fri in sorted(weekends):
        w = weekends[fri]
        cheapest = min(w.values(), key=lambda r: r["total"])
        cells = []
        for combo in WEEKEND_COMBOS:
            r = w.get(combo)
            cells.append(f"{combo[0]}→{combo[1]} " +
                         (f"{r['total']:7.2f}{'*' if r is cheapest else ' '}" if r else "      - "))
        log.info(f"  {fri:%d.%m}–{fri + timedelta(days=3):%d.%m}:  " + " | ".join(cells))

    log.info(f"\nTop {TOP_N} weekend deals:")
    for r in sorted(best.values(), key=lambda r: r["total"])[:TOP_N]:
        log.info(f'  {r["total"]:8.2f} €  ({daily(r):6.2f} €/day)  {r["weekday"]} {r["pickup"]} '
                 f'→ {datetime.fromisoformat(r["return"].replace(" ", "T")):%a} {r["return"]}  '
                 f'{r["days"]}d  {r["car"]}')


def run_once(headful=False):
    log = setup_logging()
    t0 = time.time()
    trips = build_trips()
    log.info(f"=== run start: {len(trips)} searches ({DAYS_AHEAD} days ahead, durations "
             f"{DURATIONS}, {TIME}, filter '{CAR_FILTER.pattern}', automatic={AUTOMATIC}) ===")
    results = asyncio.run(scan(trips, headful))
    results.sort(key=lambda r: (r["pu"], r["ret"]))

    rows, checks, errors, empty = [], [], 0, 0
    for r in results:
        pu = datetime.fromisoformat(r["pu"])
        days = (datetime.fromisoformat(r["ret"]) - pu).days
        base = {"pickup": r["pu"].replace("T", " "), "weekday": f"{pu:%a}",
                "return": r["ret"].replace("T", " "), "days": days}
        best = min((o["total"] for o in r.get("offers", []) if o["total"] is not None), default=None)
        any_ = r.get("cheapest_any") or {}
        checks.append({**base,
                       "result": "error" if "error" in r else ("match" if r["offers"] else "no match"),
                       "best_match_total": best, "cars_offered": r.get("cars_offered"),
                       "cheapest_any_car": any_.get("car"), "cheapest_any_total": any_.get("total"),
                       "tries": r.get("tries"), "ms": r.get("ms"), "error": r.get("error", "")})
        if "error" in r:
            errors += 1
            continue
        if not r["offers"]:
            empty += 1
        for o in r["offers"]:
            rows.append({**base, **o})
    rows.sort(key=lambda x: (x["total"] is None, x["total"]))
    log.info(f"=== run done in {time.time() - t0:.0f}s: {len(results)} searches, {len(rows)} matching "
             f"offers, {empty} without a match, {errors} errors ===")

    OUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    # every search of this run, whatever the outcome
    with open(OUT_DIR / f"checks_{stamp}.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(checks[0].keys()))
        w.writeheader(); w.writerows(checks)
    if rows:
        with open(OUT_DIR / f"prices_{stamp}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader(); w.writerows(rows)

    # compare with previous run
    last_file = OUT_DIR / "last.json"
    prev = json.loads(last_file.read_text()) if last_file.exists() else {}
    cur = {f'{r["pickup"]}|{r["days"]}|{r["car"]}': r["total"] for r in rows}
    last_file.write_text(json.dumps(cur))

    def daily(r):  # Sixt's per-day price, or total / days if missing
        return r["per_day"] if r.get("per_day") is not None else r["total"] / r["days"]

    # rows are already sorted by total price
    log.info(f"\nTop {TOP_N} cheapest per duration:")
    for d in DURATIONS:
        hits = [r for r in rows if r["days"] == d][:TOP_N]
        log.info(f"  -- {d} day{'s' if d > 1 else ''} --")
        if not hits:
            log.info("     no matching offers")
        for r in hits:
            log.info(f'     {r["total"]:8.2f} €  ({daily(r):6.2f} €/day)  {r["weekday"]} {r["pickup"]} '
                     f'→ {r["return"]}  {r["car"]} {r["type"]}')

    log.info("\nCheapest per duration:")
    for d in DURATIONS:
        best = next((r for r in rows if r["days"] == d), None)
        if best:
            log.info(f'  {d}d: {best["total"]:8.2f} € total, {daily(best):6.2f} €/day  '
                     f'pickup {best["weekday"]} {best["pickup"]}')

    weekend_report(rows, daily, log)

    drops =[(k, prev[k], v) for k, v in cur.items() if k in prev and v and v < prev[k] - 0.01]
    if drops:
        log.info(f"\nPrice drops since last run ({len(drops)}; biggest 20):")
        for k, a, b in sorted(drops, key=lambda x: x[2] - x[1])[:20]:
            pu, d, car = k.split("|")
            log.info(f"  {pu} {d}d {car}: {a:.2f} → {b:.2f} €")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--every", help="repeat interval, e.g. 30m, 6h, 1d")
    ap.add_argument("--headful", action="store_true", help="show the browser")
    ap.add_argument("--quiet", action="store_true",
                    help="don't print every search on screen (still written to scan.log)")
    a = ap.parse_args()
    global VERBOSE
    if a.quiet:
        VERBOSE = False
    secs = None
    if a.every:
        n, u = int(a.every[:-1]), a.every[-1]
        secs = n * {"m": 60, "h": 3600, "d": 86400}[u]
    while True:
        try:
            run_once(a.headful)
        except Exception as e:
            logging.getLogger("sixt").exception(f"run failed: {e}")
        if not secs:
            break
        logging.getLogger("sixt").info(f"next run at {datetime.now() + timedelta(seconds=secs):%Y-%m-%d %H:%M}")
        time.sleep(secs)


if __name__ == "__main__":
    main()
