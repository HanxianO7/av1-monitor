"""Alta Via 1 rifugio booking monitor.

Runs on GitHub Actions. Checks each hut for its night under every date plan
(Plan A, plus Plan B a few days later - see trip.plans in huts.json) and sends a
Telegram alert ONLY when something actionable changes:
  - dorm beds for 2 appear on your night (engine huts, CAI Prenota Rifugi huts)
  - rooms appear on your night (Scotoni / Bukly - verify dorm)
  - a hut page starts saying 2027 bookings are open (page-watch huts)
  - a check has been broken for several runs in a row (so it never dies silently)

Never books, submits a booking, or pays. Read-only.
Usage: python monitor.py [--test-alert]
"""
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import sys
import time
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

ROOT = pathlib.Path(__file__).resolve().parent
CFG = json.loads((ROOT / "huts.json").read_text(encoding="utf-8"))
STATE_PATH = ROOT / "state" / "state.json"
HISTORY_PATH = ROOT / "state" / "history.jsonl"
STATUS_PATH = ROOT / "STATUS.md"

GUESTS = CFG["trip"]["guests"]
ALERTS = CFG["alerts"]
# Date plans: each hut's "night" is the first plan's night; other plans shift it.
PLANS = CFG["trip"].get("plans") or [{"id": "A", "label": "Plan A", "shift_days": 0}]
DATED = {"engine", "bukly", "cai", "vik"}  # checks that look at a specific night
ROME, KL = ZoneInfo("Europe/Rome"), ZoneInfo("Asia/Kuala_Lumpur")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.9,it;q=0.8",
}
CONNECT_TIMEOUT, READ_TIMEOUT = 10, 25
TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)  # give up fast on a site that's down
PAUSE = 3  # seconds between requests - be polite to small hut servers

# Status values
AVAILABLE = "AVAILABLE"            # dorm beds for your group on your night
ROOMS = "ROOMS - VERIFY DORM"      # Bukly shows rooms; may be private only
LIVE_FULL = "LIVE - your night full"
NOT_LIVE = "NOT LIVE YET"
PAGE_OPEN = "PAGE SAYS OPEN - verify"
WATCHING = "WATCHING PAGE"
NO_URL = "NO URL SET"
ERROR = "ERROR"
ALERT_STATUSES = {AVAILABLE, ROOMS, PAGE_OPEN}

NO_ROOM_RE = re.compile(
    r"do not have any room available|no rooms? available|"
    r"non (abbiamo|ci sono) (nessuna|alcuna|camere|posti)|nessuna disponibilit", re.I)
BEDS_SPLIT_RE = re.compile(r"(Number of beds|Numero (?:di )?(?:letti|posti)|"
                           r"Number of rooms|Numero (?:di )?camere)", re.I)
ROOMS_RE = re.compile(r"rooms|camere", re.I)  # count is rooms, not beds
ROOM_BEDS_RE = re.compile(r"(\d+)\s*(?:beds|letti|posti)", re.I)
DORM_RE = re.compile(r"dormitor|bunk|camerat|letti a castello|cuccett|lager", re.I)
NUMS_RE = re.compile(r"^\s*:?\s*((?:\d+\s+){0,80}\d+)")


# ---------------------------------------------------------------- helpers
def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def d(s):
    return dt.date.fromisoformat(s)


def ddmmyyyy(day):
    return day.strftime("%d-%m-%Y")


def norm_text(html):
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def fmt_night(s):
    return d(s).strftime("%a %d %b %Y")


def plan_night(hut, plan):
    return (d(hut["night"]) + dt.timedelta(days=plan["shift_days"])).isoformat()


def per_plan(hut):
    """True when a hut has its own result for each plan."""
    return hut["check"] in DATED or bool(hut.get("booked"))


def settled(prev):
    """Last real status, looking through a temporary ERROR (slow site, bot check)."""
    return prev.get("last_good") if prev.get("status") == ERROR else prev.get("status")


def state_key(hut, plan):
    """First plan keeps the plain hut id, so older state carries over as that plan."""
    return hut["id"] if plan is None or plan is PLANS[0] else f"{hut['id']}@{plan['id']}"


# ---------------------------------------------------------------- engine huts
BOTCHECK_RE = re.compile(r"sgcaptcha|One moment, please|captcha|cf-chl|Just a moment", re.I)


def parse_engine(html):
    """Return {'kind': 'none'|'rooms'|'blocked'|'unrecognized', 'dorm': n, 'private': n}."""
    if BOTCHECK_RE.search(html[:4000]):
        return {"kind": "blocked", "dorm": 0, "private": 0}
    text = norm_text(html)
    if NO_ROOM_RE.search(text):
        return {"kind": "none", "dorm": 0, "private": 0}
    parts = BEDS_SPLIT_RE.split(text)
    labels, seps = parts[0::2], parts[1::2]
    if not seps:
        return {"kind": "unrecognized", "dorm": 0, "private": 0}
    dorm = private = 0
    for i, sep in enumerate(seps):
        label = labels[i]
        if i > 0:  # drop the previous room's bed-count numbers
            label = NUMS_RE.sub("", label, count=1)
        label = label[-400:]
        m = NUMS_RE.match(labels[i + 1])
        if not m:
            continue
        mx = max(int(x) for x in m.group(1).split())
        if ROOMS_RE.search(sep):  # e.g. "Private room with 4 beds - Number of rooms: 0 1"
            beds = ROOM_BEDS_RE.findall(label)
            mx *= int(beds[-1]) if beds else 1
        if DORM_RE.search(label):
            dorm = max(dorm, mx)
        else:
            private = max(private, mx)
    return {"kind": "rooms", "dorm": dorm, "private": private}


DEBUG_DIR = ROOT / "state" / "debug"


def save_debug(name, html):
    """Keep a copy of a page the monitor can't read, so the parser can be fixed."""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        (DEBUG_DIR / f"{name}.html").write_text(html, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def post_engine(session, url, night, debug_name=None):
    arr = d(night) if isinstance(night, str) else night
    data = {"arrivo": ddmmyyyy(arr), "partenza": ddmmyyyy(arr + dt.timedelta(days=1)),
            "persone": str(GUESTS)}
    for attempt in (1, 2):  # small hut servers sometimes stall - retry once
        try:
            r = session.post(url, data=data, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            break
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 2:
                raise
            time.sleep(PAUSE * 5)
    time.sleep(PAUSE)
    res = parse_engine(r.text)
    if res["kind"] == "unrecognized" and debug_name:
        save_debug(debug_name, r.text)
    return res


def check_engine(hut, nights, prevs):
    """Light-touch check: 1 request per plan night, plus at most 1 control night
    (rotating) shared by all plans, and none once the portal is known to be live.
    nights/prevs are keyed by plan id; returns a result per plan id."""
    s = requests.Session()
    endpoints = list(hut["endpoints"])
    known = next((p.get("endpoint") for p in prevs.values() if p.get("endpoint") in endpoints), None)
    if known:  # try last known-good first
        endpoints.remove(known)
        endpoints.insert(0, known)
    last_err, unreachable = None, True
    for url in endpoints:
        dbg = f"{hut['id']}-post-{url.split('//')[-1].split('/')[0]}"
        try:
            raw = {pid: post_engine(s, url, night, debug_name=dbg) for pid, night in nights.items()}
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"[:200]
            unreachable &= isinstance(e, requests.ConnectionError)
            continue
        if any(r["kind"] == "blocked" for r in raw.values()):
            err = {"status": ERROR, "detail": "site showed a bot check (\"One moment, please\") - will retry",
                   "link": url, "blocked": True}
            return {pid: dict(err) for pid in nights}
        if any(r["kind"] == "unrecognized" for r in raw.values()):
            last_err, unreachable = "page not recognised (layout changed?)", False
            continue
        out = {"endpoint": url, "link": url}
        # a plan night showing rooms, or a portal already seen live, means no control needed
        live = (any(r["kind"] == "rooms" and (r["dorm"] or r["private"]) for r in raw.values())
                or any(settled(p) == LIVE_FULL for p in prevs.values()))
        control = {}  # fetched at most once, only if needed

        def control_result():
            if not control:
                c = CFG["control_nights"][now_utc().hour % len(CFG["control_nights"])]
                try:
                    control[c] = post_engine(s, url, c)
                except Exception:  # noqa: BLE001
                    control[c] = {"kind": "error"}
            return next(iter(control.items()))

        results = {}
        for pid, res in raw.items():
            prev = prevs.get(pid, {})
            if res["dorm"] >= GUESTS:
                results[pid] = {**out, "status": AVAILABLE,
                                "detail": f"{res['dorm']} dorm beds shown for your night"}
                continue
            note = ""
            if res["private"]:
                note = " (private rooms only)"
            elif res["kind"] == "rooms" and res["dorm"]:
                note = f" (only {res['dorm']} dorm bed)"
            if live:  # a live portal doesn't go back - skip controls
                results[pid] = {**out, "status": LIVE_FULL, "detail": "portal live, your night full" + note}
                continue
            c, cr = control_result()
            if cr["kind"] == "rooms" and (cr["dorm"] or cr["private"]):
                results[pid] = {**out, "status": LIVE_FULL, "detail": f"portal live (control {c} has space){note}"}
            elif settled(prev) == NOT_LIVE or cr["kind"] == "none":
                results[pid] = {**out, "status": NOT_LIVE, "detail": f"no space on your night or control {c}{note}"}
            else:
                results[pid] = {**out, "status": settled(prev) or NOT_LIVE,
                                "detail": f"control {c} unreadable{note}"}
        return results
    err = {"status": ERROR, "detail": last_err or "all endpoints failed", "link": hut["endpoints"][0],
           "unreachable": unreachable}
    return {pid: dict(err) for pid in nights}


# ---------------------------------------------------------------- Bukly (Averau, Scotoni)
# Bukly moved to a new app in Nov 2026: the old /it/hotel/<in>/<out>/ pages now 404.
# The new page {base}/hotel/<in>/<out> (redirects to /booking?checkin=...) embeds its
# data as Inertia JSON. calendarMinPrices.prices lists every night that can still be
# booked (a min price per date) and calendarRestrictions.unavailableDates the closed ones.
BUKLY_PAGE_RE = re.compile(r'<script data-page="app" type="application/json">(.*?)</script>', re.S)


def bukly_link(base, night):
    n = d(night)
    return f"{base}/hotel/{n.isoformat()}/{(n + dt.timedelta(days=1)).isoformat()}"


def bukly_calendar(base, night):
    """(bookable {date: EUR min price}, unavailable dates) from one booking page."""
    r = requests.get(bukly_link(base, night), headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    time.sleep(PAUSE)
    m = BUKLY_PAGE_RE.search(r.text)
    if not m:
        raise ValueError("booking page data not found")
    be = json.loads(m.group(1))["props"]["bookingEngine"]
    prices = be["calendarMinPrices"]["prices"] or {}
    if isinstance(prices, list):  # empty PHP array comes through as []
        prices = {}
    bookable = {k: (v or {}).get("EUR") for k, v in prices.items()}
    return bookable, set((be.get("calendarRestrictions") or {}).get("unavailableDates") or [])


def check_bukly(hut, nights, prevs):
    """nights/prevs are keyed by plan id; returns a result per plan id."""
    bases = list(hut.get("bases") or [hut["base"]])
    known = next((p.get("base") for p in prevs.values() if p.get("base") in bases), None)
    if known:  # try last known-good address first
        bases.remove(known)
        bases.insert(0, known)
    last = "no address worked"
    for base in bases:
        try:
            bookable, _ = bukly_calendar(base, next(iter(nights.values())))
        except Exception as e:  # noqa: BLE001
            last = f"{base.split('//')[-1].split('/')[0]}: {type(e).__name__}"
            continue
        results = {}
        for pid, night in nights.items():
            link = bukly_link(base, night)
            out = {"link": link, "base": base, "dated_link": link}
            season = [k for k in bookable if k[:4] == night[:4]]
            if night in bookable:
                price = bookable[night]
                results[pid] = {**out, "status": ROOMS, "detail": (
                    f"your night bookable (from EUR {price:g})" if price else "your night bookable")
                    + ": check if it's dorm beds for 2"}
            elif season:
                results[pid] = {**out, "status": LIVE_FULL,
                                "detail": f"{night[:4]} calendar live ({len(season)} nights open), your night closed"}
            else:
                results[pid] = {**out, "status": NOT_LIVE, "detail": f"no {night[:4]} nights open yet"}
        return results
    err = {"status": ERROR, "detail": last[:200], "link": bases[0]}
    return {pid: dict(err) for pid in nights}


# ---------------------------------------------------------------- VikBooking (Nuvolau)
# The availability page shows one month per bed type, one cell per day:
# <td data-cell-date="24/06/2027"><span data-units-booked="3" data-units-left="0">.
# Every bed type is a bed in a shared room, so units left = dorm beds left.
# Before the season opens the hut's whole month shows 0 left.
VIK_TABLE_RE = re.compile(r'data-room-table="(\d+)"(.*?)</table>', re.S)
VIK_CELL_RE = re.compile(r'data-cell-date="(\d\d)/(\d\d)/(\d{4})"[^>]*>\s*<span[^>]*'
                         r'data-units-booked="\d+"\s+data-units-left="(\d+)"')


# Since 23 Dec 2026 the site shows a SeedProd "coming soon" page ("Come back in a
# few minutes, I am working to improve this system") for every uncached URL.
VIK_MAINT_RE = re.compile(r"sp-seedprod|working to improve this system|Torna a visitarci", re.I)


class SiteMaintenance(Exception):
    pass


def vik_link(hut, month):
    ts = int(dt.datetime(int(month[:4]), int(month[5:7]), 1, tzinfo=dt.timezone.utc).timestamp())
    rooms = "".join(f"&room_ids%5B{i}%5D={r}" for i, r in enumerate(hut["room_ids"]))
    return f"{hut['base']}/en/availability/?view=availability&month={ts}{rooms}", str(ts)


def vik_month(hut, month):
    """{date: dorm beds left, summed over bed types} for one month ("YYYY-MM")."""
    url, _ = vik_link(hut, month)
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    time.sleep(PAUSE)
    # The month dropdown's values switched from UTC to Europe/Rome midnight on
    # 7 Dec 2026, so check the calendar cells' own dates instead of the dropdown.
    if not VIK_TABLE_RE.search(r.text) and VIK_MAINT_RE.search(r.text):
        raise SiteMaintenance("site is in maintenance mode (\"Come back in a few minutes, I am "
                              "working to improve this system\") - booking calendar offline")
    left = {}
    for _, table in VIK_TABLE_RE.findall(r.text):
        for dd, mm, yyyy, n in VIK_CELL_RE.findall(table):
            day = f"{yyyy}-{mm}-{dd}"
            if day[:7] != month:  # only the month asked for
                continue
            left[day] = left.get(day, 0) + int(n)
    if not left:
        raise ValueError(f"availability page didn't show {month} (layout changed?)")
    return left


def check_vik(hut, nights, prevs):
    """Your night's month every run, plus one rotating control month, so the
    season going live is seen even if your own month stays shut.
    nights/prevs are keyed by plan id; returns a result per plan id."""
    months = list(dict.fromkeys(n[:7] for n in nights.values()))
    controls = [m for m in hut.get("control_months", []) if m not in months]
    if controls:
        months.append(controls[now_utc().hour % len(controls)])
    cal = {}
    try:
        for m in months:
            cal.update(vik_month(hut, m))
    except SiteMaintenance as e:
        link = vik_link(hut, next(iter(nights.values()))[:7])[0]
        return {pid: {"status": ERROR, "detail": str(e), "maintenance": True, "link": link}
                for pid in nights}
    open_days = sorted(k for k, v in cal.items() if v)
    results = {}
    for pid, night in nights.items():
        link = vik_link(hut, night[:7])[0]
        out = {"link": link, "dated_link": link}
        beds = cal.get(night)
        if beds is None:
            results[pid] = {**out, "status": ERROR, "detail": f"{night} missing from calendar"}
        elif beds >= GUESTS:
            results[pid] = {**out, "status": AVAILABLE, "detail": f"{beds} dorm beds shown for your night"}
        elif open_days:
            note = f" (only {beds} bed left)" if beds else ""
            results[pid] = {**out, "status": LIVE_FULL, "detail": (
                f"calendar live ({len(open_days)} open nights seen, e.g. {open_days[0]}), "
                f"your night full{note}")}
        else:
            results[pid] = {**out, "status": NOT_LIVE,
                            "detail": f"all nights closed in {', '.join(months)}"}
    return results


# ---------------------------------------------------------------- CAI Prenota Rifugi
CAI_API = "https://booking.prenotarifugi.cai.it/backend/web/api/1.0/it/json/get/shelter/byAttributes"
# disponibilita.stato codes, from the site's own labels (window.disponibilitaLabels)
CAI_STATES = {0: "not enough places", 1: "not enough places", 2: "available", 3: "available on some dates only",
              4: "not yet on the booking platform", 5: "full", 6: "closed", 7: "not bookable",
              8: "these dates not bookable"}


def cai_state(hut, night):
    """The CAI search API's availability code for GUESTS people on one night."""
    a = d(night)
    rng = f"{a:%d/%m/%Y} - {a + dt.timedelta(days=1):%d/%m/%Y}"
    r = requests.get(CAI_API, timeout=TIMEOUT, headers={
        **HEADERS, "Accept": "application/json", "Referer": hut["book_url"]}, params={
        "attribute[id]": hut["cai_id"], "attribute[people]": GUESTS,
        "attribute[date]": rng, "attribute[range]": rng})
    r.raise_for_status()
    time.sleep(PAUSE)
    res = [x for x in r.json()["response"]["results"] if str(x.get("id")) == str(hut["cai_id"])]
    if not res:
        raise RuntimeError("hut missing from CAI search results")
    return (res[0].get("disponibilita") or {}).get("stato")


def check_cai(hut, nights, prevs):
    """nights/prevs are keyed by plan id; returns a result per plan id."""
    got = {n: cai_state(hut, n) for n in dict.fromkeys(nights.values())}
    live = None
    if not any(v in (0, 1, 2, 3, 5) for v in got.values()):
        for c in ["2027-07-15", "2027-08-10"]:  # is the 2027 season on the platform at all?
            if cai_state(hut, c) in (0, 1, 2, 3, 5):
                live = c
                break
    out = {}
    for pid, night in nights.items():
        st, link = got[night], hut["book_url"]
        what = CAI_STATES.get(st, f"unknown code {st}")
        if st in (2, 3):
            out[pid] = {"status": AVAILABLE, "link": link, "detail": f"CAI platform: {what} for {GUESTS}"}
        elif st in (0, 1, 5):
            out[pid] = {"status": LIVE_FULL, "link": link, "detail": f"CAI platform: {what}"}
        elif live:
            out[pid] = {"status": LIVE_FULL, "link": link, "detail": f"{what} on your night (control {live} live)"}
        else:
            out[pid] = {"status": NOT_LIVE, "link": link, "detail": f"CAI platform: {what}"}
    return out


# ---------------------------------------------------------------- page watch
KEY_RE = re.compile(r"2027|prenotazion|booking|reservation|buchung|apertur|opening|stagione|season", re.I)
OPEN_RE = re.compile(
    r"prenotazioni\s+(?:\S+\s+){0,6}aperte|aperte le prenotazioni|"
    r"booking[s]?\s+(?:\S+\s+){0,6}open|open for booking|now open|"
    r"buchungen\s+(?:\S+\s+){0,6}(?:offen|geöffnet)|prenotabil", re.I)
NEG_RE = re.compile(r"\bnot\b|\bnon\b|\bnicht\b|\bnoch nicht\b|\bnot yet\b|closed|chius", re.I)


NOISE_RE = re.compile(r"privacy|personal data|cookie|gdpr|credit card|legal|all rights|"
                      r"copyright|©|facebook|instagram|newsletter", re.I)


def page_sentences(html):
    text = norm_text(html)
    sents = re.split(r"(?<=[.!?])\s+|\s{2,}|\s\|\s", text)
    out = set()
    for x in sents:
        x = x.strip()
        if not KEY_RE.search(x[:300]) and (k := KEY_RE.search(x)):
            # keyword sits after a long menu - keep the text around it
            x = x[max(0, k.start() - 100):k.start() + 200]
        x = x[:300]
        if len(x) < 15 or not KEY_RE.search(x) or NOISE_RE.search(x):
            continue
        if len(re.findall(r"\d", x)) > len(x) * 0.4:  # calendar/number noise
            continue
        out.add(x)
    return sorted(out)


class Unreachable(RuntimeError):
    """The site couldn't be connected to at all (down, or dropping our traffic)."""


def fetch_page(url):
    """GET a page. If a site blocks GitHub's servers (e.g. Cloudflare), retry
    with a browser-like TLS fingerprint, then via the r.jina.ai reader proxy.
    Raises Unreachable if no connection can be made at all."""
    errs, no_connect = [], False
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        if r.status_code < 400:
            return r.text, "direct"
        errs.append(f"HTTP {r.status_code}")
    except requests.ConnectionError as e:  # includes connect timeouts
        errs.append(type(e).__name__)
        no_connect = True  # browser-mode uses the same network - skip it
    except Exception as e:  # noqa: BLE001
        errs.append(type(e).__name__)
    if not no_connect:
        try:
            from curl_cffi import requests as creq
            r = creq.get(url, impersonate="chrome", timeout=READ_TIMEOUT)
            if r.status_code < 400:
                return r.text, "browser-mode"
            errs.append(f"browser-mode HTTP {r.status_code}")
        except Exception as e:  # noqa: BLE001
            errs.append(f"browser-mode {type(e).__name__}")
    try:
        r = requests.get("https://r.jina.ai/" + url, timeout=45)
        if r.status_code < 400 and len(r.text) > 200:
            return r.text, "reader-proxy"
        errs.append(f"proxy HTTP {r.status_code}")
    except Exception as e:  # noqa: BLE001
        errs.append(f"proxy {type(e).__name__}")
    raise (Unreachable if no_connect else RuntimeError)(", ".join(errs))


def check_page(hut, prev):
    if not hut.get("pages"):
        return {"status": NO_URL, "detail": hut.get("todo", "add a URL in huts.json"), "link": ""}
    sents, errors, vias, banner, dead = set(), [], set(), None, set()
    for url in hut["pages"]:
        host = url.split("//")[-1].split("/")[0]
        if host in dead:  # one unreachable page means the whole site is - don't wait again
            errors.append(f"{url.split('//')[-1][:40]}: skipped, site unreachable")
            continue
        try:
            html, via = fetch_page(url)
            sents.update(page_sentences(html))
            vias.add(via)
            if hut.get("watch_banner") and not banner:
                b = re.search(re.escape(hut["watch_banner"]) + r".{0,40}", norm_text(html), re.I)
                banner = b and b.group(0).strip()
        except Unreachable as e:
            dead.add(host)
            errors.append(f"{url.split('//')[-1][:40]}: {e}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{url.split('//')[-1][:40]}: {e}")
        time.sleep(PAUSE)
    if errors and not sents:
        return {"status": ERROR, "detail": "; ".join(errors)[:200], "link": hut["pages"][0],
                "unreachable": len(dead) == len({u.split("//")[-1].split("/")[0] for u in hut["pages"]})}
    fp = hashlib.sha1("\n".join(sorted(sents)).encode()).hexdigest()[:12]
    old = set(prev.get("sentences", []))
    added = sorted(sents - old) if old else []
    removed = sorted(old - sents) if old else []
    opens = [s for s in sents if "2027" in s and OPEN_RE.search(s) and not NEG_RE.search(s)]
    out = {"link": hut["pages"][0], "sentences": sorted(sents), "fingerprint": fp, "via": sorted(vias),
           "added": added[:5], "removed": removed[:5]}
    if hut.get("watch_banner"):
        # a missing banner only counts if every page loaded
        out["banner"] = banner if banner or not errors else prev.get("banner")
    if opens:
        return {**out, "status": PAGE_OPEN, "detail": opens[0][:200]}
    changed = bool(added or removed)
    return {**out, "status": WATCHING,
            "detail": ("page text changed: " + (added[0] if added else "text removed"))[:200]
            if changed else "no booking-text change" + ("" if vias == {"direct"} else f" (via {', '.join(sorted(vias))})"),
            "changed": changed}


MANUAL = "CHECK MANUALLY"
BOOKED = "BOOKED"
NOT_TRACKED = "-"  # another plan's night is booked at this hut


def check_manual(hut, prev):
    return {"status": MANUAL, "detail": hut.get("manual_note", "site can't be checked automatically"),
            "link": hut.get("book_url", "")}


CHECKS = {"engine": check_engine, "bukly": check_bukly, "cai": check_cai, "vik": check_vik, "page": check_page, "manual": check_manual}


# ---------------------------------------------------------------- telegram
def telegram(text):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[telegram not configured]\n" + text)
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20, data={
            "chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"})
        ok = r.ok and r.json().get("ok")
        if not ok:
            print("Telegram error:", r.text[:300])
        return bool(ok)
    except Exception as e:  # noqa: BLE001
        print("Telegram exception:", e)
        return False


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def night_line(hut, plan):
    if plan:
        tag = f"{plan['label']} · " if len(PLANS) > 1 else ""
        return f"{tag}Night: {fmt_night(plan_night(hut, plan))}"
    if len(PLANS) > 1:
        return "Nights: " + " / ".join(f"{p['label']} {fmt_night(plan_night(hut, p))}" for p in PLANS)
    return f"Night: {fmt_night(hut['night'])}"


def alert_text(hut, res, plan=None, reminder=False):
    icon = {AVAILABLE: "🟢", ROOMS: "🟢", PAGE_OPEN: "🟡"}.get(res["status"], "⚠️")
    head = "Still available" if reminder else res["status"]
    lines = [f"{icon} <b>{esc(hut['name'])}</b> ({hut['role']}) - {esc(head)}",
             f"{night_line(hut, plan)} · {GUESTS} guests · dorm · half board",
             esc(res.get("detail", ""))]
    if res.get("dated_link"):
        lines.append(f'<a href="{esc(res["dated_link"])}">Open booking page for these dates</a>')
    elif res.get("link"):
        lines.append(esc(res["link"]))
        if plan and hut["check"] in DATED:  # booking form needs the dates typed in
            n = d(plan_night(hut, plan))
            lines.append(f"Enter: arrive {n:%d %b %Y}, leave {n + dt.timedelta(days=1):%d %b %Y}, {GUESTS} guests")
    lines.append("Book by hand - check deposit terms before paying.")
    return "\n".join(lines)


# ---------------------------------------------------------------- main
def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {}


def write_status(results, state, ts):
    rome, kl = ts.astimezone(ROME), ts.astimezone(KL)
    lines = ["# Alta Via 1 booking monitor", "",
             f"Last check: **{kl:%d %b %Y %H:%M} Kuala Lumpur** · {rome:%H:%M} Italy", "",
             f"Trip: {GUESTS} guests · dorm only · half board", ""]

    def res_for(hut, plan):
        k = state_key(hut, plan if per_plan(hut) else None)
        return results.get(k) or state.get(k, {})

    for plan in PLANS:
        nights = sorted({plan_night(h, plan) for h in CFG["huts"]})
        beds = sorted({plan_night(h, plan) for h in CFG["huts"]
                       if res_for(h, plan).get("status") in (AVAILABLE, ROOMS)})
        booked = sorted({plan_night(h, plan) for h in CFG["huts"] if res_for(h, plan).get("status") == BOOKED})
        where = f" ({', '.join(f'{d(n):%d %b}' for n in beds)})" if beds else ""
        done = f" · booked: {', '.join(f'{d(n):%d %b}' for n in booked)}" if booked else ""
        lines.append(f"- **{plan['label']}** ({d(nights[0]):%d %b} - {d(nights[-1]):%d %b}): "
                     f"beds showing on {len(beds)} of {len(nights)} nights{where}{done}")
    lines += ["", "| Hut | Role | " + " | ".join(f"{p['label']} night | {p['label']} status" for p in PLANS)
              + " | Detail |", "|---|---|" + "---|---|" * len(PLANS) + "---|"]
    for hut in CFG["huts"]:
        rs = [res_for(hut, p) for p in PLANS]
        link = next((r["link"] for r in rs if r.get("link")), "")
        name = f"[{hut['name']}]({link})" if link else hut["name"]
        if hut.get("booked", {}).get("confirmed"):  # a bed you actually hold, not a tagged backup
            name = "✅ " + name
        cells = " | ".join(
            (f"[{d(plan_night(hut, p)):%d %b}]({r['dated_link']})" if r.get("dated_link")
             else f"{d(plan_night(hut, p)):%d %b}") + f" | **{r.get('status', '-')}**" for p, r in zip(PLANS, rs))
        details = [str(r.get("detail", "")) for r in rs]
        if len(set(details)) > 1:
            detail = "; ".join(f"{p['id']}: {x}" for p, x in zip(PLANS, details))
        else:
            detail = details[0]
        detail = detail.replace("|", "/")[:200]
        lines.append(f"| {name} | {hut['role']} | {cells} | {detail} |")
    STATUS_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def send_reminders(state, ts):
    """One-off dated Telegram reminders from reminders.json (sent once, first run after 'at')."""
    path = ROOT / "reminders.json"
    done = list(state.get("_reminders", []))
    if not path.exists():
        return done
    cfg = json.loads(path.read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg.get("timezone", "Asia/Kuala_Lumpur"))
    for r in cfg.get("reminders", []):
        if r["id"] in done:
            continue
        due = dt.datetime.fromisoformat(r["at"]).replace(tzinfo=tz)
        if ts >= due and telegram(r["text"]):
            done.append(r["id"])
            print("Reminder sent:", r["id"])
    return done


def main():
    if "--test-alert" in sys.argv:
        ok = telegram("✅ Alta Via 1 monitor: test alert. Telegram is set up correctly.")
        print("test alert sent" if ok else "test alert FAILED")
        sys.exit(0 if ok else 1)

    ts = now_utc()
    if ts.astimezone(ROME).date() > d(CFG["trip"]["stop_after"]):
        print("Trip dates have passed - nothing to do. Disable the workflow in GitHub.")
        return

    state = load_state()
    reminders_done = send_reminders(state, ts)
    for hut in CFG["huts"]:
        for i, u in enumerate(hut.get("debug_urls", [])):
            try:
                save_debug(f"{hut['id']}-page{i}", requests.get(u, headers=HEADERS, timeout=TIMEOUT).text)
            except Exception as e:  # noqa: BLE001
                save_debug(f"{hut['id']}-page{i}", f"ERROR {e}")
    results, sent = {}, []
    for hut in CFG["huts"]:
        if hut.get("booked"):  # already booked - no requests, no alerts
            b = hut["booked"]
            keys = {p["id"]: state_key(hut, p) for p in PLANS}
            jobs = [(p, keys[p["id"]],
                     {"status": BOOKED, "detail": b.get("note", "booked")} if p["id"] == b["plan"]
                     else {"status": NOT_TRACKED, "detail": b.get("note", "booked")},
                     state.get(keys[p["id"]], {})) for p in PLANS]
        elif hut["check"] in DATED:
            keys = {p["id"]: state_key(hut, p) for p in PLANS}
            prevs = {pid: state.get(k, {}) for pid, k in keys.items()}
            try:
                by_plan = CHECKS[hut["check"]](hut, {p["id"]: plan_night(hut, p) for p in PLANS}, prevs)
            except Exception as e:  # noqa: BLE001 - never crash the whole run
                by_plan = {p["id"]: {"status": ERROR, "detail": f"{type(e).__name__}: {e}"[:200]} for p in PLANS}
            jobs = [(p, keys[p["id"]], by_plan[p["id"]], prevs[p["id"]]) for p in PLANS]
        else:
            prev = state.get(hut["id"], {})
            try:
                res = CHECKS[hut["check"]](hut, prev)
            except Exception as e:  # noqa: BLE001 - never crash the whole run
                res = {"status": ERROR, "detail": f"{type(e).__name__}: {e}"[:200]}
            jobs = [(None, hut["id"], res, prev)]

        for plan, key, res, prev in jobs:
            if hut.get("book_url"):
                res["probe_url"] = res.get("link", "")
                res["link"] = hut["book_url"]
            # compare against the last real status, so a one-off error doesn't
            # make an unchanged result look new (and re-send its alert)
            status, pstatus = res["status"], settled(prev)
            res["checked"] = ts.isoformat()
            res["since"] = prev.get("since") if status == prev.get("status") else ts.isoformat()
            res["errors"] = prev.get("errors", 0) + 1 if status == ERROR else 0
            res["alerted"] = prev.get("alerted") if status in (pstatus, ERROR) else None
            if status == ERROR:
                res["last_good"] = pstatus  # keep last real result visible
            tag = f" ({plan['label']})" if plan and len(PLANS) > 1 else ""

            send = None
            if status in ALERT_STATUSES and status != pstatus:
                send = alert_text(hut, res, plan)
            elif status in ALERT_STATUSES and res["alerted"] and ALERTS["remind_hours"]:
                last = dt.datetime.fromisoformat(res["alerted"])
                if ts - last >= dt.timedelta(hours=ALERTS["remind_hours"]):
                    send = alert_text(hut, res, plan, reminder=True)
            elif status == LIVE_FULL and pstatus == NOT_LIVE and (ALERTS["portal_live"] or hut.get("alert_live")):
                send = (f"🔵 <b>{esc(hut['name'])}</b>{esc(tag)}: 2027 portal is live, but your night is full."
                        f"\n{esc(res.get('detail', ''))}\n{esc(res.get('dated_link') or res['link'])}")
            elif status == WATCHING and res.get("changed") and (ALERTS["page_changes"] or hut.get("alert_changes")):
                send = f"📝 <b>{esc(hut['name'])}</b> booking text changed:\n{esc(res['detail'])}\n{esc(res['link'])}"
            elif (res.get("maintenance") and not prev.get("maintenance")
                  and plan in (None, PLANS[0])):  # site went into maintenance mode
                send = (f"🛠️ <b>{esc(hut['name'])}</b> booking site is in maintenance mode, "
                        f"so your night can't be checked.\nYou'll get an alert as soon as it's back "
                        f"(and at once if your night is open).\n{esc(hut.get('book_url') or res.get('link', ''))}")
            elif (status == ERROR and res["errors"] == ALERTS["error_after_runs"]
                  and not res.get("maintenance") and plan in (None, PLANS[0])):  # plans share requests - one warning is enough
                if res.get("blocked"):
                    why = "The site is blocking automated checks - check it by hand for now."
                elif res.get("unreachable"):
                    why = ("The site can't be reached (down, or blocking automated checks) - "
                           f"check it by hand for now: {esc(hut.get('book_url') or res.get('link', ''))}")
                else:
                    why = "The monitor may need fixing for this hut."
                send = (f"⚠️ <b>{esc(hut['name'])}</b> check has failed {res['errors']} runs in a row.\n"
                        f"{esc(res['detail'])}\n{why}")
            elif (status != ERROR and prev.get("status") == ERROR
                  and prev.get("errors", 0) >= ALERTS["error_after_runs"]
                  and plan in (None, PLANS[0])):  # you were warned - say it's fixed
                send = (f"✅ <b>{esc(hut['name'])}</b> check is working again "
                        f"after {prev['errors']} failed runs. Status: {esc(status)}")
            if (not send and "banner" in prev and "banner" in res
                    and res["banner"] != prev["banner"]):
                send = (f"📢 <b>{esc(hut['name'])}</b> booking banner changed:\n"
                        f"was: {esc(prev['banner'] or '(none)')}\n"
                        f"now: {esc(res['banner'] or '(removed)')}\n{esc(hut['book_url'])}")
            if send and telegram(send):
                res["alerted"] = ts.isoformat()
                sent.append(key)

            results[key] = res
            night = plan_night(hut, plan) if plan else hut["night"]
            label = plan["id"] if plan else "*"
            print(f"{night} {label} {hut['name']:<18} {status:<24} {str(res.get('detail',''))[:80]}")

    STATE_PATH.parent.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps({**results, "_reminders": reminders_done},
                                     indent=1, ensure_ascii=False), encoding="utf-8")
    with HISTORY_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"time": ts.isoformat(), "alerts": sent,
                            "status": {k: v["status"] for k, v in results.items()}}) + "\n")
    write_status(results, state, ts)
    print(f"Alerts sent: {sent or 'none'}")


if __name__ == "__main__":
    main()
