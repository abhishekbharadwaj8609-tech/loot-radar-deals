"""Swiggy Instamart deals scanner (15 Dec 2026, user: "I want to make a Swiggy Instamart scanner for my area as well, scrap
all and alert me on deals. We can set the criteria later"; "build the scanner with "biggest discounts first"").

No login. Reads instamart.in (Instamart's own second web address; same /api/instamart/* as swiggy.com) the way the
open-source bot github.com/mehtapravinujn-glitch/swiggy-instamart-deals does: plain requests with a random `matcher`
header and the app's build version, for one store (IM_STORE_ID in .env = the store serving the user's PIN).

One pass = for each of the CATEGORIES, the category page (gives its subcategory tabs), then each subcategory sorted
"biggest discount first", IM_PAGES pages deep. Every product is recorded (price, MRP, stock); an in-stock product at
IM_ALERT_PCT % or more below its MRP is alerted once, and again only if its price falls further.

- Swiggy allows ~17-20 requests a minute from one address, then answers {"statusCode":429} (15 Dec test). Requests are
  spaced IM_GAP_S (3.5 s) apart; a 429 waits 30/60/90 s; 6 in a row ends the pass early.
- Fails closed: a product whose podId is not our store is ignored (a price from another store must never alert).
- IM_MODE=log sends nothing (alerts only go to the log). Alerts go to @deal_radar_in_bot (telegram_keys.py).
"""
import json
import os
import random
import re
import sqlite3
import sys
import time
import urllib.parse as up
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent  # repo root: data/, logs/, status/, .env
sys.path.insert(0, str(BASE / "shared"))
import logger as slog  # noqa: E402

# Playwright is used on GitHub Actions (USE_BROWSER=true); curl_cffi is the fallback for local runs.
USE_BROWSER = os.getenv("USE_BROWSER", "").lower() in ("true", "1", "yes")
ORIGIN = "https://instamart.in"
BUILD = os.getenv("IM_BUILD", "2.393.0")
GAP_S = float(os.getenv("IM_GAP_S", "8"))
PAGES = int(os.getenv("IM_PAGES", "15"))  # safety cap; a subcategory normally stops at STOP_MARGIN (below)
# 15 Dec 2026 depth test (5 categories, 12,005 products, every page sorted by discount): the sort holds, so a subcategory
# stops once a page's best discount is under ALERT_PCT - STOP_MARGIN. Simulated: all 773 deals at 60%+ found with 173
# requests (fixed 3 pages: 97% with 246; fixed 5 pages: 100% with 374; every page: 704).
STOP_MARGIN = float(os.getenv("IM_STOP_MARGIN", "5"))
ALERT_PCT = float(os.getenv("IM_ALERT_PCT", "60"))
FLASH_PRICE = float(os.getenv("IM_FLASH_PRICE", "5"))  # as other 4 scanners: in-stock <= Rs 5 always alerts
# 15 Dec 2026 (user: "Do what's recommended for both"): Fashion sent 86 of ~200 alerts, almost all small brands with
# made-up MRPs (Bersache, Neemans, Doctor Extra Soft checked: normal prices), so Fashion needs 80%+ off.
CATEGORY_ALERT_PCT = {"Fashion": 80.0}
DROP_AGAIN_PCT = 5.0  # alert the same product again only if its price is this much lower than at its last alert
RESET_RISE_PCT = 25.0  # or after it jumped at least this much above alerted_price and dropped 5%+ from that peak
MODE = os.getenv("IM_MODE", "log")
INTERVAL_S = int(os.getenv("IM_INTERVAL_MIN", "60")) * 60
DB_PATH = os.getenv("DB_PATH", str(BASE / "data" / "instamart.db"))
IMPERSONATE = os.getenv("IM_IMPERSONATE", "chrome")
SORT = "discountPercentHighToLow"
MAX_CONSEC_429 = 20  # this many throttles in a row (about 4 requests that gave up) ends the pass
BACKOFF_S = float(os.getenv("IM_BACKOFF_S", "3"))  # curl_cffi fallback only
# Browser client, 17 Dec 2026 (user: "2. this is good 3. good"): midday throttling reached 41% of requests and skipped
# categories. A throttled request now waits 3, 6, 12, then 20 s before giving up (was 3 tries ~4 s apart).
# (A throttle-driven slow-down, gap up to 6 s, was tried and removed the same day: throttling stayed ~50% and passes
# took 3-4x longer; household hit its time limit.)
THROTTLE_WAITS_S = (3, 6, 12, 20)

# curl_cffi identities (local fallback only)
_IDENTITIES = [
    "chrome152", "safari270", "firefox155", "edge101", "chrome131",
    "safari184", "firefox147", "chrome146", "safari180", "chrome136",
    "firefox144", "chrome124", "safari153", "firefox133", "chrome119",
]
_identity_idx = 0

# 34 categories (name, taxonomyType), as the open-source bot's bookmarklet lists them; each category page names its own
# subcategories, so only these need to be known.
CATEGORIES = [
    ("Fresh Vegetables", "Speciality taxonomy 1"), ("Fresh Fruits", "Speciality taxonomy 1"),
    ("Dairy, Bread and Eggs", "Speciality taxonomy 1"), ("Meat and Seafood", "Speciality taxonomy 1"),
    ("Atta, Rice and Dal", "taxonomy 5"), ("Masalas", "taxonomy 5"), ("Oils and Ghee", "taxonomy 5"),
    ("Cereals and Breakfast", "taxonomy 5"), ("Cold Drinks and Juices", "taxonomy 10"),
    ("Ice Creams and Frozen Desserts", "taxonomy 10"), ("Chips and Namkeens", "taxonomy 10"), ("Chocolates", "taxonomy 10"),
    ("Biscuits and Cakes", "taxonomy 10"), ("Tea, Coffee and Milk drinks", "taxonomy 10"), ("Sauces and Spreads", "taxonomy 10"),
    ("Sweet Corner", "taxonomy 10"), ("Noodles, Pasta, Vermicelli", "taxonomy 10"), ("Frozen Food", "taxonomy 10"),
    ("Dry Fruits and Seeds Mix", "taxonomy 10"), ("Paan Corner", "taxonomy 10"), ("Bath and Body", "taxonomy 14"),
    ("Hair Care", "taxonomy 14"), ("Skincare", "taxonomy 14"), ("Makeup", "taxonomy 14"), ("Feminine Hygiene", "taxonomy 14"),
    ("Sexual Wellness", "taxonomy 14"), ("Health and Pharma", "taxonomy 14"), ("Baby Care", "taxonomy 14"),
    ("Home and Kitchen", "IM Meatsy"), ("Puja Store", "IM Meatsy"), ("Cleaners and Repellents", "IM Meatsy"),
    ("Toys and Stationery", "IM Meatsy"), ("Electronics and Appliances", "IM Meatsy"), ("Fashion", "IM Meatsy"),
]

_ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def store_id() -> str:
    """IM_STORE_ID from the environment or .env (read lazily, like zepto._pin)."""
    sid = os.getenv("IM_STORE_ID")
    if not sid:
        try:
            for line in (BASE / ".env").read_text().splitlines():
                k, sep, v = line.partition("=")
                if sep and k.strip() == "IM_STORE_ID":
                    sid = v.strip().strip('"').strip("'")
        except OSError:
            pass
    if not sid or not sid.isdigit():
        raise RuntimeError("IM_STORE_ID is not set")
    return sid


def matcher(now_ms: int | None = None) -> str:
    """The header the web app sends: 5 random digits + the time in ms + 5 random digits, each character moved 7 places
    along a 62-character alphabet."""
    raw = f"{random.randint(10000, 99999)}{now_ms if now_ms is not None else int(time.time() * 1000)}{random.randint(10000, 99999)}"
    return "".join(_ALPHA[(_ALPHA.index(c) + 7) % 62] for c in raw)


def _units(p) -> float | None:
    try:
        return int(p["units"]) + int(p.get("nanos") or 0) / 1e9
    except (TypeError, KeyError, ValueError):
        return None


def parse_items(data, sid: str, cat: str = "", sub: str = "") -> dict:
    """{spinId: item} for every product variation in a listing response that is priced for store `sid`."""
    out: dict = {}

    def walk(o):
        if isinstance(o, dict):
            vs = o.get("variations")
            if isinstance(vs, list) and vs and isinstance(vs[0], dict) and "spinId" in vs[0]:
                for v in vs:
                    it = _item(o, v, sid, cat, sub)
                    if it:
                        out[it["spin"]] = it
                return
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(data)
    return out


def _item(prod: dict, v: dict, sid: str, cat: str, sub: str) -> dict | None:
    if str(v.get("podId") or "") != sid:
        return None
    price = v.get("price") or {}
    offer, mrp = _units(price.get("offerPrice")), _units(price.get("mrp"))
    if not offer or not mrp or not v.get("spinId"):
        return None
    inv = v.get("inventory") or {}
    in_stock = inv.get("inStock")
    if in_stock is None:
        in_stock = prod.get("inStock")
    pct = round((1 - offer / mrp) * 100, 1) if mrp > offer else 0.0
    return {"spin": v["spinId"], "pid": prod.get("productId") or "", "ppid": prod.get("parentProductId") or "",
            "name": v.get("displayName") or prod.get("displayName") or "",
            "brand": v.get("brandName") or prod.get("brand") or "", "qty": v.get("quantityDescription") or "",
            "price": offer, "mrp": mrp, "pct": pct, "in": bool(in_stock), "cat": cat, "sub": sub,
            "max_qty": (v.get("cartAllowedQuantity") or {}).get("allowedQuantity")}


def subcategories(data) -> list[tuple[str, str]]:
    """[(filterId, filterName)] from a category page's tabs."""
    t = json.dumps(data)
    out = []
    for m in re.finditer(r'"deepLink": "/api/v1/instamart/category_listing_filter\?([^"]+)"', t):
        # The link is not escaped: "filterName=Tubs+&+Party+Packs&filterId=..." -- an '&' inside the name would end it
        # early with parse_qs ("Tubs "), so the name is everything between filterName= and &filterId=.
        n = re.search(r"(?:^|&)filterName=(.*?)&filterId=([^&]+)", m.group(1))
        if n:
            pair = (up.unquote_plus(n.group(2)), up.unquote_plus(n.group(1)))
            if pair not in out:
                out.append(pair)
    return out


def next_page(data) -> tuple[int, str] | None:
    """(page, itemsOffset) of the next page, or None at the end."""
    try:
        nxt = (data.get("data") or {}).get("pageOffset") or {}
        ep = nxt.get("nextEndPoint") if isinstance(nxt, dict) else None
    except AttributeError:
        return None
    if not ep:
        return None
    q = up.parse_qs(up.urlsplit(ep).query)
    try:
        return int(q["offset"][0]), q.get("itemsOffset", ["0"])[0]
    except (KeyError, ValueError):
        return None


def _safe(data) -> str:
    """The start of a reply for the log, with any coordinates blanked (the repo's logs are public)."""
    return re.sub(r"(lat|lng|latitude|longitude)(['\"]?\s*[=:]\s*)-?[\d.]+", r"\1\2?", str(data))[:120] if data else "none"


class Throttled(Exception):
    pass


def _next_identity() -> str:
    global _identity_idx
    ident = _IDENTITIES[_identity_idx % len(_IDENTITIES)]
    _identity_idx += 1
    return ident


def _new_session(ident: str | None = None):
    from curl_cffi import requests as cr
    ident = ident or _next_identity()
    slog.info("im_identity", browser=ident)
    return cr.Session(impersonate=ident), ident


# JavaScript executed inside the browser page to make API calls.
# Runs fetch() from within the real browser session, carrying cookies and WAF tokens automatically.
_BROWSER_FETCH_JS = """
async ([method, url, bodyStr, matcherVal, buildVer]) => {
    const headers = {
        'accept': '*/*',
        'content-type': 'application/json',
        'matcher': matcherVal,
        'x-build-version': buildVer
    };
    const opts = { method, headers, credentials: 'include' };
    if (bodyStr) opts.body = bodyStr;
    try {
        const res = await fetch(url, opts);
        const text = await res.text();
        return { status: res.status, text, ok: true };
    } catch (e) {
        return { status: 0, text: e.message || String(e), ok: false };
    }
}
"""


class BrowserClient:
    """Playwright-backed client: navigates to instamart.in first to pick up session cookies and WAF tokens,
    then runs all API calls inside the browser via page.evaluate(fetch). Sub-second pacing
    because requests come from a real browser session."""

    def __init__(self, gap_s: float = GAP_S, sleep=time.sleep):
        self.gap = gap_s
        self.sleep = sleep
        self.stats = {"requests": 0, "ok": 0, "throttled": 0, "errors": 0}
        self.consec = 0
        self.last = 0.0
        self._pw = None
        self._browser = None
        self._page = None

    def _ensure_browser(self):
        if self._page is not None:
            return
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        args = ['--no-sandbox', '--disable-setuid-sandbox', '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage', '--disable-gpu']
        try:  # the machine's own Chrome (GitHub's has it), else the Chromium that Playwright installed
            self._browser = self._pw.chromium.launch(channel="chrome", headless=True, args=args)
        except Exception:
            self._browser = self._pw.chromium.launch(headless=True, args=args)
        ctx = self._browser.new_context(
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0'
        )
        # The delivery location. Without it Instamart serves its default (Bengaluru) catalogue and prices whatever
        # storeId is asked for (17 Dec 2026). The site keeps it in this plain cookie, URL-encoded JSON.
        lat, lng, addr = os.getenv("IM_LAT"), os.getenv("IM_LNG"), os.getenv("IM_ADDRESS", "")
        if lat and lng:
            loc = {"address": addr, "lat": float(lat), "lng": float(lng), "id": "", "annotation": addr, "name": ""}
            ctx.add_cookies([{"name": "userLocation", "value": up.quote(json.dumps(loc, separators=(",", ":"))),
                              "domain": "instamart.in", "path": "/"}])
            slog.info("im_location_set", set="yes")  # never the coordinates: the repo's logs are public
        else:
            slog.warn("im_location_missing", why="IM_LAT/IM_LNG not set: Instamart will use its default city")
        self._page = ctx.new_page()
        slog.info("im_browser_navigating", url=ORIGIN)
        try:
            resp = self._page.goto(ORIGIN, wait_until='domcontentloaded', timeout=35000)
            status = resp.status if resp else None
            slog.info("im_browser_loaded", status=status)
        except Exception as e:
            slog.warn("im_browser_nav_warning", error=str(e)[:120])
        self.sleep(5.5)

    def close(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._page = self._browser = self._pw = None


    def call(self, method: str, url: str, body: dict | None = None):
        self._ensure_browser()
        waits = list(THROTTLE_WAITS_S)
        for attempt in range(len(THROTTLE_WAITS_S) + 1):
            wait = self.last + self.gap * random.uniform(0.85, 1.15) - time.time()
            if wait > 0:
                self.sleep(wait)
            self.last = time.time()
            self.stats["requests"] += 1
            body_str = json.dumps(body) if body is not None else ""
            match_val = matcher()
            try:
                result = self._page.evaluate(_BROWSER_FETCH_JS, [method, url, body_str, match_val, BUILD])
            except Exception as e:
                self.stats["errors"] += 1
                slog.warn("im_browser_error", error=type(e).__name__, msg=str(e)[:120])
                self.sleep(2)
                continue
            if not result or not result.get("ok"):
                self.stats["errors"] += 1
                slog.warn("im_request_error", error=result.get("text", "unknown")[:120] if result else "no result")
                self.sleep(2)
                continue
            status = result.get("status", 0)
            text = result.get("text", "")
            if status == 200 and not text.strip():
                slog.warn("im_cloudfront_block", rule="empty reply from browser fetch")
                raise Throttled("CloudFront rate block (empty reply)")
            if status in (429, 403, 202) or '"statusCode":429' in text[:80]:
                self.stats["throttled"] += 1
                self.consec += 1
                if self.consec >= MAX_CONSEC_429:
                    slog.warn("im_throttled", in_a_row=self.consec, status=status)
                    raise Throttled(f"{self.consec} throttles in a row")
                if not waits:
                    slog.warn("im_throttled", in_a_row=self.consec, status=status, gave_up=True)
                    return None
                wait = waits.pop(0) * random.uniform(0.85, 1.15)
                slog.warn("im_throttled", in_a_row=self.consec, status=status, wait_s=round(wait))
                self.sleep(wait)
                continue
            self.consec = 0
            if status != 200:
                self.stats["errors"] += 1
                slog.warn("im_http", status=status, url=url[:120])
                return None
            try:
                self.stats["ok"] += 1
                return json.loads(text)
            except ValueError:
                self.stats["errors"] += 1
                return None
        return None


class Client:
    """curl_cffi session with pacing and 429 back-off (local fallback when USE_BROWSER is false)."""

    def __init__(self, gap_s: float = GAP_S, session=None, sleep=time.sleep):
        if session is None:
            session, self._ident = _new_session()
        else:
            self._ident = IMPERSONATE
        self.s, self.gap, self.sleep = session, gap_s, sleep
        self.stats = {"requests": 0, "ok": 0, "throttled": 0, "errors": 0}
        self.consec = 0
        self.last = 0.0

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    def _rotate(self) -> None:
        self.close()
        self.s, self._ident = _new_session()

    def call(self, method: str, url: str, body: dict | None = None):
        for attempt in range(3):
            wait = self.last + self.gap * random.uniform(0.85, 1.15) - time.time()
            if wait > 0:
                self.sleep(wait)
            self.last = time.time()
            self.stats["requests"] += 1
            h = {"accept": "*/*", "content-type": "application/json", "x-build-version": BUILD, "matcher": matcher(),
                 "referer": ORIGIN + "/", "origin": ORIGIN}
            try:
                r = self.s.request(method, url, headers=h, data=json.dumps(body) if body is not None else None, timeout=25)
                text = r.text
            except Exception as e:
                self.stats["errors"] += 1
                slog.warn("im_request_error", error=type(e).__name__)
                self.sleep(10)
                continue
            if r.status_code == 200 and not text.strip():
                slog.warn("im_cloudfront_block", rule=r.headers.get("x-rate-limit", ""))
                raise Throttled("CloudFront rate block (empty reply)")
            if r.status_code in (429, 403, 202) or '"statusCode":429' in text[:80]:
                self.stats["throttled"] += 1
                self.consec += 1
                slog.warn("im_throttled", in_a_row=self.consec, status=r.status_code)
                if self.consec >= MAX_CONSEC_429:
                    raise Throttled(f"{self.consec} throttles in a row")
                if self.consec == 3:
                    self._rotate()
                self.sleep(BACKOFF_S)
                continue
            self.consec = 0
            if r.status_code != 200:
                self.stats["errors"] += 1
                slog.warn("im_http", status=r.status_code, url=url[:120])
                return None
            try:
                self.stats["ok"] += 1
                return json.loads(text)
            except ValueError:
                self.stats["errors"] += 1
                return None
        return None


_TAXONOMY = {"st": "Speciality taxonomy 1", "imt": "IM Meatsy"}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def footer_categories(data) -> list[tuple[str, str]]:
    """[(name, taxonomyType)] from the im-footer reply: links like https://instamart.in/c/<slug>/<code>, code st / t5 /
    t10 / t14 / imt. 15 Dec 2026 (user: "are 34 categories hardcoded what if the categories changes tomorrow"): the
    footer is Instamart's own live category list (it had Pet Supplies and Sports and Fitness, which the bot's list
    lacked). Its names drop commas ("Dairy Bread and Eggs"); the API accepts them as they are."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            link, text = o.get("link"), o.get("text")
            m = re.match(r"https://instamart\.in/c/[a-z0-9\-]+/([a-z0-9]+)$", link or "") if isinstance(link, str) else None
            if m and isinstance(text, str) and text.strip():
                code = m.group(1)
                tt = _TAXONOMY.get(code) or (f"taxonomy {code[1:]}" if re.fullmatch(r"t\d+", code) else None)
                if tt:
                    out.append((text.strip(), tt))
                else:
                    slog.warn("im_unknown_taxonomy_code", category=text, code=code)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return out


def categories(client: Client) -> tuple[list[tuple[str, str]], str]:
    """This pass's categories: the live footer list plus any of CATEGORIES it does not name (e.g. Paan Corner, which
    the footer leaves out); only CATEGORIES if the footer cannot be read. Returns (list, source)."""
    live = footer_categories(client.call("GET", f"{ORIGIN}/api/instamart/im-footer") or {})
    if len(live) < 10:
        slog.warn("im_footer_categories_missing", found=len(live))
        return list(CATEGORIES), "built-in list"
    seen = {_norm(n) for n, _ in live}
    extra = [c for c in CATEGORIES if _norm(c[0]) not in seen]
    new = [n for n, _ in live if _norm(n) not in {_norm(c[0]) for c in CATEGORIES}]
    if new:
        slog.info("im_new_categories", names=new)
    return live + extra, "live"


# 15 Dec 2026 (user: "Yes both"; then "Also add macbooks, laptop, etc"): phones, laptops, tablets and monitors alert on a 5%+ drop below their lowest Instamart price, or on coming
# back in stock, never on % off MRP (Instamart's phone MRPs are far above launch prices: Galaxy M47 MRP 46,999, launch 25,999).
BLANK_USUAL = 3  # up to this many blank sections in one worker's pass is normal
BLANK_WAITS_SHORT_S = (5, 5, 5)
BLANK_WAITS_S = (15, 45, 90)
DEVICE_SUBS = {"mobiles", "laptops, tablets and monitors", "smartwatches"}
# Premium watches by SELLING price (user, 15 Dec: "Do what's recommended"): MRP can't be used, budget watches claim it
# (Fire-Boltt Vetra 1,139 with MRP 19,999). Apple Watch sells at 26,999+; budget boAt/Noise/Fire-Boltt at 815-1,399.
WATCH_MIN_PRICE = 10000
DEVICE_MIN_MRP = 3000            # skips feature phones (by MRP, so a phone crashing below 3,000 still counts)
# Loot line: this % off MRP alerts even with no price history (user, 15 Dec: "Do what's recommended"). Phones top out
# at ~60% off MRP and laptops/tablets ~50%; Zebronics monitors sit at 72-78% every day, so monitors keep 80.
DEVICE_LOOT_PCT = {"PHONE": 70, "LAPTOP": 70, "TABLET": 70, "WATCH": 70, "MONITOR": 80}
DEVICE_DROP_PCT = 5
BACK_IN_STOCK_GAP_S = 24 * 3600  # one back-in-stock alert a day at most per phone


def device_kind(it: dict, db: sqlite3.Connection | None = None) -> str:
    sub = (it.get("sub") or "").strip().lower()
    if sub == "smartwatches":
        top = it["price"]
        if db is not None and top < WATCH_MIN_PRICE:  # a premium watch that crashed in price is still premium
            row = db.execute("SELECT MAX(price) FROM runs WHERE spin=?", (it["spin"],)).fetchone()
            top = max(top, (row and row[0]) or 0)
        return "WATCH" if top >= WATCH_MIN_PRICE else ""
    top = max(it["price"], it.get("mrp") or 0)
    if db is not None and top < DEVICE_MIN_MRP and sub in DEVICE_SUBS:
        # no MRP listed and the price crashed: its past price counts (23 Dec 2026)
        top = max(top, db.execute("SELECT MAX(price) FROM runs WHERE spin=?", (it["spin"],)).fetchone()[0] or 0)
    big = top >= DEVICE_MIN_MRP
    if sub == "mobiles" and big:
        return "PHONE"
    if sub.startswith("laptops") and big:
        # user, 15 Dec: "Also add macbooks, laptop, etc" -- the whole subcategory: laptops/MacBooks, tablets, monitors
        if re.search(r"\bmonitor\b", it["name"], re.I):
            return "MONITOR"
        if re.search(r"\b(tab|tablet|i?pad)\b", it["name"], re.I):
            return "TABLET"
        return "LAPTOP"
    return ""


def retry_blank(client: Client, read_section, blank: list, report: dict | None) -> None:
    """Read the sections that came back blank again, 3 times at most, at the end of the pass (user, 23 Dec 2026: "yes, add
    blank-section retries"). At 4 PM that day 43 of 486 sections were blank for a few minutes, with no warning. About 7
    are always blank, so with only a few the waits are short."""
    first = len(blank)
    for wait_s in BLANK_WAITS_S if first > BLANK_USUAL else BLANK_WAITS_SHORT_S:
        if not blank:
            break
        client.sleep(wait_s)
        left = []
        try:
            for i, (cat, tt, fid, fname, thr, page, off) in enumerate(blank):
                at = read_section(cat, tt, fid, fname, thr, page, off)
                if at:
                    left.append((cat, tt, fid, fname, thr, *at))
        except Throttled as e:  # everything else was read: keep the pass, leave the rest for the next one
            slog.warn("im_blank_retry_stopped", reason=str(e))
            blank = left + blank[i:]
            break
        blank = left
    if first:
        slog.info("im_blank_retry", sections=first, recovered=first - len(blank), still_blank=len(blank),
                  names=[b[3][:40] for b in blank[:10]])
    if report is not None:
        report.update(sections_blank=first, sections_still_blank=len(blank))


def fetch_all(client: Client, sid: str, pages: int = PAGES, categories=None, on_item=None, sort: str = SORT,
              report: dict | None = None, plan: list[dict] | None = None) -> dict:
    """Every product seen this pass. on_item(item) is called as each one is read (so alerts go out during the pass).
    report (if given) gets the category count, where the list came from, and the categories that gave nothing.
    plan (from rules.worker_plan) limits each category to the subcategories this worker owns, and sets each one's
    minimum % off on its items as it['thr']."""
    import rules
    items: dict = {}
    if plan is not None:
        categories, source = [(p["cat"], p["tt"]) for p in plan], "plan"
    elif categories is None:
        categories, source = globals()["categories"](client)
    else:
        source = "given"
    entries = {p["cat"]: p for p in plan or []}
    failed = []
    if report is not None:  # 15 Dec 2026: for the live progress card
        report["categories_total"] = len(categories)
    blank: list = []  # sections that gave no products, or whose next page got no reply

    def read_section(cat, tt, fid, fname, thr, page=0, items_off="0") -> tuple[int, str] | None:
        """Read one subcategory from `page` on. Returns where to try again if it came back blank, else None."""
        again, new = None, 0
        for _ in range(pages):
            url = (f"{ORIGIN}/api/instamart/category-listing/filter/v2?storeId={sid}&primaryStoreId={sid}"
                   f"&secondaryStoreId=&pageNo={page}&offset={page}&page_name=category_listing_filter")
            body = {"categoryName": cat, "filterName": fname, "filterId": fid, "taxonomyType": tt,
                    "items_offset": items_off, "facets": [], "sortAttribute": sort}
            d = client.call("POST", url, body)
            got = parse_items(d, sid, cat, fname) if d else {}
            if not d or (not got and page == 0):
                again = (page, items_off)
                break
            for k, it in got.items():
                if thr is not None:
                    it["thr"] = thr
                if k not in items:
                    items[k] = it
                    new += 1
                    if on_item:
                        on_item(it)
            nxt = next_page(d)
            if not got or not nxt:
                break
            line = thr if thr is not None else CATEGORY_ALERT_PCT.get(cat, ALERT_PCT)
            if fname.strip().lower() not in DEVICE_SUBS and max(i["pct"] for i in got.values()) < line - STOP_MARGIN:
                break  # sorted biggest discount first: the rest of this subcategory is below the alert line
                # (phones and tablets are read to the end: their alerts don't use % off MRP)
            page, items_off = nxt
        if new:
            slog.info("im_subcategory_done", category=cat, subcategory=fname[:40], items=new, pages=page + 1, total_so_far=len(items))
        return again

    queue, retried, served_logged = list(enumerate(categories, 1)), set(), False
    while queue:
        ci, (cat, tt) = queue.pop(0)
        if report is not None:
            report["category_no"] = ci
        data = client.call("GET", f"{ORIGIN}/api/instamart/category-listing/v2?categoryName={up.quote(cat)}"
                                  f"&taxonomyType={up.quote(tt)}&offset=0&storeId={sid}&primaryStoreId={sid}&secondaryStoreId=")
        subs = subcategories(data) if data else []
        if not subs:
            # No reply (usually 3 throttles in a row) or an error reply without subcategories (17 Dec 2026:
            # "rpc error: code = Internal desc = error fetching collection"): try once more at the end.
            if cat not in retried:
                retried.add(cat)
                slog.warn("im_category_retry_later", category=cat, reply=_safe(data))
                queue.append((ci, (cat, tt)))
                client.sleep(8)
                continue
            slog.warn("im_category_failed", category=cat, reply=_safe(data))
            failed.append(cat)
            continue
        if not served_logged:
            served_logged = True
            m = re.search(r"latitude=(-?[\d.]+)&longitude=(-?[\d.]+)", json.dumps(data))
            want = os.getenv("IM_LAT"), os.getenv("IM_LNG")
            if m:
                far = all(want) and (abs(float(m.group(1)) - float(want[0])) > 0.2 or abs(float(m.group(2)) - float(want[1])) > 0.2)
                # Only whether it matches, never the coordinates (17 Dec 2026: the repo's logs are public)
                (slog.warn if far else slog.info)("im_served_location", wrong_city=far)
        # Phones/laptops first: a phone also shown under "Top Deals" must be filed as Mobiles, or device_kind misses it.
        subs = sorted(subs, key=lambda x: x[1].strip().lower() not in DEVICE_SUBS)
        entry = entries.get(cat)
        if entry is not None:
            subs = [(fid, fname, rules.sub_threshold(entry, fname)) for fid, fname in subs]
            skipped = [s[1] for s in subs if s[2] is None]
            subs = [s for s in subs if s[2] is not None]
            unlisted = [s[1] for s in subs if rules.norm(s[1]) not in entry["subs"]]
            if unlisted:
                slog.info("im_unlisted_subcategories", category=cat, names=unlisted[:10], min_pct=entry["fallback"])
        else:
            subs = [(fid, fname, None) for fid, fname in subs]
            skipped = []
        slog.info("im_category", n=ci, total=len(categories), category=cat, subcategories=len(subs),
                  other_workers=len(skipped))
        for fid, fname, thr in subs:
            at = read_section(cat, tt, fid, fname, thr)
            if at:
                blank.append((cat, tt, fid, fname, thr, *at))
    retry_blank(client, read_section, blank, report)
    if report is not None:
        report.update(categories=len(categories), category_source=source, failed_categories=failed)
    return items


# ---------- storage and alerts ----------

def db_open(path: str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS items (spin TEXT PRIMARY KEY, pid TEXT, name TEXT, qty TEXT, cat TEXT, sub TEXT,
                  price REAL, mrp REAL, pct REAL, in_stock INTEGER, low REAL, first_seen REAL, last_seen REAL,
                  alerted_price REAL, alert_ts REAL, ckey TEXT)""")
    if "ckey" not in {r[1] for r in db.execute("PRAGMA table_info(items)")}:
        db.execute("ALTER TABLE items ADD COLUMN ckey TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS items_ckey ON items (ckey)")
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    # 15 Dec 2026 (user chose "Amazon style" price history): one row per stretch at the same price, not one per check,
    # so ~16,000 products x 24 passes a day stays small.
    db.execute("""CREATE TABLE IF NOT EXISTS runs (spin TEXT, price REAL, first_ts REAL, last_ts REAL, checks INTEGER)""")
    db.execute("CREATE INDEX IF NOT EXISTS runs_spin ON runs (spin, last_ts)")
    return db


HISTORY_DAYS = 30


def _ago(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def record_price(db: sqlite3.Connection, spin: str, price: float, now: float) -> None:
    """Extend the current same-price stretch, or start a new one when the price changed."""
    row = db.execute("SELECT rowid, price FROM runs WHERE spin=? ORDER BY last_ts DESC LIMIT 1", (spin,)).fetchone()
    if row and abs(row[1] - price) < 0.005:
        db.execute("UPDATE runs SET last_ts=?, checks=checks+1 WHERE rowid=?", (now, row[0]))
    else:
        db.execute("INSERT INTO runs VALUES (?,?,?,?,1)", (spin, price, now, now))


def prune_history(db: sqlite3.Connection, now: float) -> None:
    db.execute("DELETE FROM runs WHERE last_ts < ?", (now - HISTORY_DAYS * 86400,))


def history_line(db: sqlite3.Connection, spin: str, now: float, current: float, runs: int = 4) -> str:
    """Same wording as the Amazon alerts (watcher.history_line), in rupees, from prices seen before now:
    'Previous: 349 (until 1h ago), 299 (until 10d ago) | 30d low 299 / high 390 (420 checks)', or
    'Same price since 3d ago · before: ...' when today's price is the one it has been at. Empty for a new product."""
    rows = db.execute("SELECT price, first_ts, last_ts, checks FROM runs WHERE spin=? AND last_ts>=? AND last_ts<? "
                      "ORDER BY last_ts", (spin, now - HISTORY_DAYS * 86400, now)).fetchall()
    if not rows:
        return ""
    steps = [[p, a, b] for p, a, b, _ in rows]
    prices = [p for p, *_ in rows]
    tail = f"{HISTORY_DAYS}d low {_rs(min(prices))} / high {_rs(max(prices))} ({sum(r[3] for r in rows)} checks)"
    if abs(steps[-1][0] - current) < 0.005:
        since = steps.pop()[1]
        head = f"Same price since {_ago(now - since)}" + ("" if steps else " (all checks)")
        if not steps:
            return f"{head} | {tail}"
        prev = ", ".join(f"{_rs(p)} (until {_ago(now - b)})" for p, _, b in reversed(steps[-(runs - 1):]))
        return f"{head} · before: {prev} | {tail}"
    prev = ", ".join(f"{_rs(p)} (until {_ago(now - b)})" for p, _, b in reversed(steps[-runs:]))
    return f"Previous: {prev} | {tail}"


def seeded(db: sqlite3.Connection) -> bool:
    """True after a completed pass."""
    return db.execute("SELECT 1 FROM meta WHERE k='seeded'").fetchone() is not None


def record(db: sqlite3.Connection, it: dict, now: float) -> None:
    import rules
    db.execute("""INSERT INTO items (spin, pid, name, qty, cat, sub, price, mrp, pct, in_stock, low, first_seen, last_seen, ckey)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(spin) DO UPDATE SET pid=excluded.pid, name=excluded.name, qty=excluded.qty, cat=excluded.cat,
                  sub=excluded.sub, price=excluded.price, mrp=excluded.mrp, pct=excluded.pct, in_stock=excluded.in_stock,
                  low=MIN(COALESCE(items.low, excluded.price), excluded.price), last_seen=excluded.last_seen,
                  ckey=excluded.ckey""",
               (it["spin"], it["pid"], it["name"], it["qty"], it["cat"], it["sub"], it["price"], it["mrp"], it["pct"],
                int(it["in"]), it["price"], now, now, rules.variant_key(it)))


def alert_pct(it: dict) -> float:
    """The item's subcategory minimum (from thresholds.json, set while scanning), else the old category default."""
    return it.get("thr") or CATEGORY_ALERT_PCT.get(it.get("cat") or "", ALERT_PCT)


def alert_block(it: dict) -> str:
    """Why an in-stock item is not a deal, or '' if it is: under its subcategory minimum, under its brand's minimum
    (brands with made-up MRPs need 85-95%), or over its brand's price cap. Items <= FLASH_PRICE always alert."""
    import rules
    cap = rules.brand_price_cap(it)
    if cap and it["price"] > cap[1]:
        return f"brand_cap:{cap[0]}"
    if 0 < it["price"] <= FLASH_PRICE:
        return ""
    if it["pct"] < alert_pct(it):
        return "below_min"
    b = rules.brand_threshold(it)
    if b and it["pct"] < b[1]:
        return f"brand_min:{b[0]}"
    return ""


def should_alert(db: sqlite3.Connection, it: dict) -> bool:
    """A deal is sent once per product (counting all sizes/colours together), and again when DROP_AGAIN_PCT cheaper
    than the cheapest alerted price (or this variant's last alert), OR when this exact variant jumped RESET_RISE_PCT+
    above its last alerted price and dropped DROP_AGAIN_PCT+ from that peak (user, 20 Dec: any qualifying comeback
    price alerts, e.g. 245 -> 350 -> 250 or 245 -> 1000 -> 250, while blocking 12 -> 13 jitter and peak repeats)."""
    import rules
    if not it["in"] or alert_block(it):
        return False
    key = (it["spin"], rules.variant_key(it))
    low = db.execute("SELECT MIN(alerted_price) FROM items WHERE alerted_price IS NOT NULL AND (spin=? OR ckey=?)",
                     key).fetchone()
    if not low or low[0] is None:
        return True
    cut = 1 - DROP_AGAIN_PCT / 100
    if it["price"] <= low[0] * cut:
        return True
    last = db.execute("SELECT alerted_price, alert_ts FROM items WHERE spin=? AND alerted_price IS NOT NULL",
                      (it["spin"],)).fetchone()
    if not last:
        return False
    if it["price"] <= last[0] * cut:
        return True
    return deal_ended(db, it["spin"], last[0], last[1] or 0, it["price"])


def deal_ended(db: sqlite3.Connection, spin: str, alerted: float, alert_ts: float, current: float | None = None) -> bool:
    """Seen RESET_RISE_PCT+ above alerted price after alert_ts, and (if current given) dropped DROP_AGAIN_PCT+ from peak."""
    row = db.execute("SELECT MAX(price) FROM runs WHERE spin=? AND last_ts>?", (spin, alert_ts)).fetchone()
    peak = row[0] if row else None
    if peak is None or peak < alerted * (1 + RESET_RISE_PCT / 100):
        return False
    if current is not None:
        return current <= peak * (1 - DROP_AGAIN_PCT / 100)
    return True


def device_alert(db: sqlite3.Connection, it: dict, now: float) -> tuple[str, float]:
    """('PRICE DROP' | 'BACK IN STOCK' | '', usual price) for a phone or tablet, from what was stored before this check."""
    if not it["in"]:
        return "", 0.0
    prev = db.execute("SELECT in_stock, alerted_price, alert_ts FROM items WHERE spin=?", (it["spin"],)).fetchone()
    rows = db.execute("SELECT price, checks FROM runs WHERE spin=? AND last_ts>=? AND last_ts<?",
                      (it["spin"], now - HISTORY_DAYS * 86400, now)).fetchall()
    usual = 0.0
    if rows:
        by_price: dict = {}
        for p, c in rows:
            by_price[p] = by_price.get(p, 0) + c
        usual = max(by_price, key=by_price.get)
        low = min(by_price)
        alerted = prev[1] if prev else None
        if it["price"] <= low * (1 - DEVICE_DROP_PCT / 100) and (
                alerted is None or it["price"] <= alerted * (1 - DEVICE_DROP_PCT / 100)):
            return "PRICE DROP", usual
    alerted = prev[1] if prev else None
    if it["pct"] >= DEVICE_LOOT_PCT.get(device_kind(it, db), 80) and (alerted is None or it["price"] <= alerted * (1 - DEVICE_DROP_PCT / 100)):
        return "LOOT DEAL", usual
    if prev and prev[0] == 0 and (prev[2] is None or now - prev[2] > BACK_IN_STOCK_GAP_S):
        return "BACK IN STOCK", usual
    return "", usual


def device_message(it: dict, sid: str, kind: str, reason: str, usual: float, history: str = "") -> str:
    """'PHONE PRICE DROP|PRICE- 25,499|USUAL- 32,299', then '21% below its usual Instamart price: name [ qty ]',
    history, PINCODE, links. No % off MRP and no 'not price-compared' line (user, 15 Dec)."""
    head = f"{kind} {reason}|PRICE- {_rs(it['price'])}" + (f"|USUAL- {_rs(usual)}" if usual > it["price"] else "")
    name = it["name"] + (f" [ {it['qty']} ]" if it.get("qty") else "")
    if reason == "LOOT DEAL" and not usual > it["price"]:
        head = f"{kind} {reason}|PRICE- {_rs(it['price'])}|MRP- {_rs(it['mrp'])}"
        name = f"{it['pct']:.0f}% Off: {name}"
    elif usual > it["price"]:
        name = f"{(1 - it['price'] / usual) * 100:.0f}% below its usual Instamart price: {name}"
    lines = [head, "", name, ""]
    if history:
        lines += [history, ""]
    lines += [f"PINCODE: {os.getenv('IM_PINCODE', '?')}", ""]
    if it.get("pid"):
        lines += [f"Web: https://www.swiggy.com/instamart/item/{it['pid']}?storeId={sid}&spin={it['spin']}", "",
                  f"App: https://www.swiggy.com/stores/instamart/item/{it['pid']}?share=true"]
    return "\n".join(lines)


def mark_alerted(db: sqlite3.Connection, it: dict, now: float) -> None:
    db.execute("UPDATE items SET alerted_price=?, alert_ts=? WHERE spin=?", (it["price"], now, it["spin"]))


def _rs(x: float) -> str:
    return f"{x:,.2f}".replace(".00", "")


def message(it: dict, sid: str, history: str = "") -> str:
    """Plain-text card in the format of the user's example (15 Dec: "Too Yumm!|PRICE- 19|MRP- 55" ...)."""
    brand = it.get("brand") or it["name"].split()[0]
    lines = [f"{brand}|PRICE- {_rs(it['price'])}|MRP- {_rs(it['mrp'])}", "",
             f"{it['pct']:.0f}% Off: {it['name']}" + (f" [ {it['qty']} ]" if it.get("qty") else ""), ""]
    if it.get("max_qty") == 1:
        lines += ["Limit: 1 per order", ""]
    if history:
        lines += [history, ""]
    lines += [f"PINCODE: {os.getenv('IM_PINCODE', '?')}", ""]  # 15 Dec: user asked for just this line, as in their example
    if it.get("pid"):
        lines += [f"Web: https://www.swiggy.com/instamart/item/{it['pid']}?storeId={sid}&spin={it['spin']}", "",
                  f"App: https://www.swiggy.com/stores/instamart/item/{it['pid']}?share=true"]
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    """To @deal_radar_in_bot (or the main bot without its keys). Never raises; the token is never logged."""
    import httpx
    import telegram_keys
    tok, chat, _ = telegram_keys.telegram_target(telegram_keys.env_file())
    if MODE != "send" or not (tok and chat):
        slog.info("telegram_off", mode=MODE, configured=bool(tok and chat), text=text[:300])
        return MODE != "send"
    text = telegram_keys.city_label(text)
    for attempt in range(2):
        try:
            r = httpx.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                           json={"chat_id": chat, "text": text, "disable_web_page_preview": False}, timeout=15)
            if r.status_code == 200:
                telegram_keys.mirror_deal(tok, chat, text, slog)
                return True
            slog.warn("telegram_error", status=r.status_code, reply=r.text[:200])
            if r.status_code != 429 and r.status_code < 500:
                return False
        except Exception as e:
            slog.warn("telegram_error", error=type(e).__name__)
        if attempt == 0:
            time.sleep(5)
    return False


def run_once(db: sqlite3.Connection, client: Client | None = None, send=send_telegram, fetch=fetch_all) -> dict:
    t0 = time.time()
    sid = store_id()
    client = client or Client()
    n = {"alerts": 0, "sent": 0, "silent": 0}
    first_pass = not seeded(db)

    last_cat = [None]
    seen: set = set()
    report: dict = {}
    full = last_full(db)

    def handle(it: dict) -> None:
        # Save at each new category (user, 15 Dec: "Yes save per category"): a restart then loses one category's prices,
        # not the whole pass.
        seen.add(it.get("spin"))
        if it.get("cat") != last_cat[0]:
            db.commit()
            last_cat[0] = it.get("cat")
            # 15 Dec 2026 (user: "Looks odd"): the card showed the last pass all through the next one; now it shows progress
            write_status(progress_text(t0, report.get("category_no", 0), report.get("categories_total", 0),
                                       it.get("cat") or "", len(seen), n["sent"], full))
        now = time.time()
        kind = device_kind(it, db)
        if kind:
            reason, usual = device_alert(db, it, now)
            history = history_line(db, it["spin"], now, it["price"]) if reason else ""
            if reason:
                n["alerts"] += 1
                if not send(device_message(it, sid, kind, reason, usual, history)):
                    # Not recorded, so next pass still sees the old price/stock and sends it then (Telegram had
                    # ConnectErrors on 15 Dec; recording first lost a drop or back-in-stock for good).
                    slog.warn("device_alert_unsent", kind=kind, reason=reason, spin=it["spin"], price=it["price"])
                    return
                n["sent"] += 1
            record(db, it, t0)
            if it["in"]:
                record_price(db, it["spin"], it["price"], now)
            if reason:
                mark_alerted(db, it, now)
                slog.info("device_alert", kind=kind, reason=reason, spin=it["spin"], price=it["price"],
                          usual=usual, title=it["name"][:60])
                db.commit()
            return
        alert = should_alert(db, it)
        history = history_line(db, it["spin"], now, it["price"]) if alert else ""
        record(db, it, t0)
        if it["in"]:
            record_price(db, it["spin"], it["price"], now)
        if alert:
            n["alerts"] += 1
            if send(message(it, sid, history)):
                n["sent"] += 1
                mark_alerted(db, it, now)
                slog.info("alert", spin=it["spin"], pct=it["pct"], price=it["price"], mrp=it["mrp"],
                          after_s=round(time.time() - t0), title=it["name"][:60])
            db.commit()

    prune_history(db, t0)
    error = ""
    try:
        items = fetch(client, sid, on_item=handle, report=report)
    except Throttled as e:
        items, error = {}, str(e)
        slog.warn("im_pass_stopped", reason=error)
    if first_pass and not error and items:
        db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('seeded', ?)", (str(t0),))
        slog.info("im_seeded", items=len(items), deals=n["silent"])
    stats = dict(client.stats, items=len(items), **n, **report, secs=round(time.time() - t0), error=error,
                 at_alert_pct=sum(1 for i in items.values() if i["in"] and i["pct"] >= alert_pct(i)))
    if not error and items:  # the numbers the status card keeps showing while a later pass is cut short
        db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('last_full', ?)",
                   (json.dumps(dict(stats, finished=time.time())),))
    db.commit()
    slog.info("run_done", **stats)
    return stats


def last_full(db: sqlite3.Connection) -> dict | None:
    row = db.execute("SELECT v FROM meta WHERE k='last_full'").fetchone()
    try:
        return json.loads(row[0]) if row else None
    except ValueError:
        return None


# 15 Dec 2026 (user: "Yes fix it i don't want bugs"): a pass cut short by Swiggy's speed limit used to wait the full hour.
# Now it retries after 10 min, then 20, 40, at most 60 if Swiggy keeps refusing.
RETRY_MIN = (10, 20, 40, 60)


def next_run(stats: dict | None, err: str, started: float, now: float, cut_streak: int) -> tuple[float, int]:
    """(when the next pass starts, passes cut short in a row). A cut pass = Swiggy refused or the pass crashed."""
    if err or stats is None or stats.get("error"):
        wait = RETRY_MIN[min(cut_streak, len(RETRY_MIN) - 1)] * 60
        return now + wait, cut_streak + 1
    return max(started + INTERVAL_S, now + 60), 0


def _pass_lines(st: dict) -> str:
    return (f"🔎 {st.get('items', 0):,} products · {st.get('at_alert_pct', 0)} at {ALERT_PCT:g}%+ off (Fashion 80%+) · "
            f"{st.get('throttled', 0)} throttled\n"
            f"📂 {st.get('categories', 0)} categories ({st.get('category_source', '?')})"
            + (f" · ⚠️ empty: {', '.join(st['failed_categories'][:3])}" if st.get('failed_categories') else "") + "\n")


def progress_text(started: float, cat_no: int, cat_total: int, cat: str, items: int, sent: int, full: dict | None) -> str:
    """The card while a pass runs (15 Dec 2026, layout B of the India status)."""
    hm = lambda t: time.strftime("%H:%M", time.localtime(t))
    of = f"{cat_no}/{cat_total}" if cat_total else "?"
    return ("🛒 Instamart\n"
            f"🔄 {of} categories · {cat[:24]} · since {hm(started)}\n"
            f"🔎 {items:,} products so far · 🔔 {sent} sent\n"
            + (f"✅ Last full pass {hm(full['finished'])} · {full.get('items', 0):,} products · 🔔 {full.get('sent', 0)} sent\n"
               if full else "⏳ First full pass still running\n"))


def status_text(stats: dict | None, finished: float, next_at: float, error: str = "", full: dict | None = None) -> str:
    """The Instamart card. A pass cut short shows why and when it retries, and keeps the last complete pass's numbers
    (it used to show '0 products · 0 categories (?)' as if the store were empty)."""
    hm = lambda t: time.strftime("%H:%M", time.localtime(t))
    head = "🛒 Instamart\n"
    last = ""
    if full:
        last = (f"✅ Last full pass {hm(full['finished'])} ({full.get('secs', 0) // 60} min)\n" + _pass_lines(full)
                + f"🔔 {full.get('sent', 0)} sent that pass\n")
    if stats is None:
        return head + f"🔴 Pass failed {hm(finished)}: {error[:80]} · retry {hm(next_at)}\n" + last
    if stats.get("error"):
        cut = (f"🟠 Pass stopped {hm(finished)}: Swiggy's speed limit (after {stats.get('requests', 0)} requests) · "
               f"retry {hm(next_at)}\n")
        sent = f"🔔 {stats.get('sent', 0)} sent before it stopped\n" if stats.get("sent") else ""
        return head + cut + sent + (last or "⏳ No complete pass yet\n")
    return (head + f"🟢 Last pass {hm(finished)} ({stats.get('secs', 0) // 60} min) · next {hm(next_at)}\n" + _pass_lines(stats)
            + (f"🤫 first pass: {stats.get('silent', 0)} current deals recorded, not sent\n" if stats.get('silent') else
               f"🔔 {stats.get('sent', 0)} sent last pass{'' if MODE == 'send' else ' (log only)'}\n"))


def write_status(text: str) -> None:
    try:
        (BASE / "status" / "status_instamart.txt").write_text(text)
    except OSError:
        pass


def main() -> None:
    slog.info("start", alert_pct=ALERT_PCT, pages=PAGES, gap_s=GAP_S, interval_min=INTERVAL_S // 60, mode=MODE)
    db = db_open()
    cut_streak = 0
    while True:
        started = time.time()
        stats, err = None, ""
        try:
            stats = run_once(db)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            slog.error("run_failed", error=err)
        nxt, cut_streak = next_run(stats, err, started, time.time(), cut_streak)
        write_status(status_text(stats, time.time(), nxt, err, last_full(db)))
        slog.info("sleeping", until=time.strftime("%H:%M", time.localtime(nxt)), cut_in_a_row=cut_streak)
        time.sleep(max(1.0, nxt - time.time()))


if __name__ == "__main__":
    main()
