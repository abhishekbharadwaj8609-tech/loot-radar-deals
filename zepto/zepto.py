"""Zepto catalogue scanner.

Only system Chrome gets past Zepto's bot check, and Zepto keeps the delivery location in cookies.
So one headless Chrome session per run:
1. sets the delivery location with Zepto's own "Select Location" box (types the PIN, picks the
   PIN's own suggestion) and reads our store ids from the location cookie;
2. collects every subcategory from the category pages;
3. reads each subcategory page with one plain request (the products come built into the page,
   at most 32 per subcategory: Zepto's website shows no more);
4. for a subcategory that hits that cap, also runs Zepto's own search for its name in the page
   (up to ~200 results), since search lists what the page cuts off.
Products from any store not ours are dropped; a page that names none of our stores is skipped.

Never logs the PIN, coordinates, store ids, cookies or tokens: the repo's logs are public.
"""
import json
import os
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, unquote, urlencode, urlparse

BASE = Path(__file__).resolve().parent.parent  # repo root: data/, logs/
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "shared"))
import logger as slog  # noqa: E402

MODE = os.getenv("ZP_MODE", os.getenv("IM_MODE", "log"))
GAP_S = float(os.getenv("ZP_GAP_S", "1.9"))        # adaptive start-to-start floor (measured 0-429 wall)
GAP_MAX_S = max(GAP_S, float(os.getenv("ZP_GAP_MAX_S", "2.4")))  # daytime headroom ceiling
GAP_STEP_UP_S = float(os.getenv("ZP_GAP_STEP_UP_S", "0.2"))      # bump on 429
GAP_STEP_DOWN_S = float(os.getenv("ZP_GAP_STEP_DOWN_S", "0.1"))  # ease back after clean streak
GAP_CLEAN_REQS = int(os.getenv("ZP_GAP_CLEAN_REQS", "120"))      # clean reqs before easing down
SEARCH_PAGES = int(os.getenv("ZP_SEARCH_PAGES", "8"))
PAGE_CAP = 32
PAGE_GAP_S = float(os.getenv("ZP_PAGE_GAP_S", str(GAP_S)))
RATE_WAITS_S = (60, 120)  # on 429: wait, retry the same page; still 429 after both -> stop the run
NET_RETRY_WAITS_S = (5, 15)  # on a timeout or dropped connection: wait, retry the same page
ALERT_PCT = float(os.getenv("ZP_ALERT_PCT", "50"))
MAX_PRICE = float(os.getenv("ZP_MAX_PRICE", "0"))  # 0 = no price cap: alert on discount only
FLASH_PRICE = float(os.getenv("ZP_FLASH_PRICE", "5"))
DB_PATH = str(BASE / "data" / "zepto.db")
HOME = "https://www.zepto.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SUB_RE = re.compile(r"/cn/([a-z0-9-]+)/([a-z0-9-]+)/cid/([0-9a-f-]{36})/scid/([0-9a-f-]{36})")
# curated or non-grocery sections that repeat products listed elsewhere or are not deals
SKIP_CATS = {"zepto-cafe"}
SKIP_SUBS = {"top-picks", "zepto-cafe"}


LOCATION_COOKIES = {"serviceability", "user_position", "latitude", "longitude", "prev_store_id"}
PAGING_FIELDS = ("page_number", "atlas_offset", "ads_start_range", "ads_end_range", "oos_start_range",
                 "oos_end_range", "last_widget_id", "infinite_feed_widget_id", "is_continuous_feed",
                 "disable_tabs", "eta_raining")


def load_session() -> list[dict] | None:
    """The saved Zepto login: ZP_SESSION (JSON, e.g. a GitHub secret) or the file zepto_login.py wrote."""
    raw = os.getenv("ZP_SESSION", "").strip()
    if not raw:
        f = Path(os.getenv("ZP_SESSION_FILE") or Path.home() / ".zepto" / "session.json")
        raw = f.read_text(encoding="utf-8") if f.is_file() else ""
    try:
        cookies = json.loads(raw) if raw else None
    except ValueError:
        slog.warn("zp_login", state="unreadable")
        return None
    return cookies if isinstance(cookies, list) and cookies else None


def _next_params(body) -> dict | None:
    found = []

    def walk(o):
        if found:
            return
        if isinstance(o, dict):
            if isinstance(o.get("nextPageParams"), dict) and o["nextPageParams"]:
                found.append(o["nextPageParams"])
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(body)
    return found[0] if found else None


def _clean_error(e: Exception) -> str:
    """An error for the public log: Zepto's request urls carry our coordinates, so urls and numbers like them go."""
    text = re.sub(r"https?://\S+", "<url>", str(e))
    text = re.sub(r"-?\d{1,3}\.\d{3,}", "<n>", text)
    return f"{type(e).__name__}: {text[:120]}"


def _pin() -> str:
    return (os.getenv("ZP_PINCODE") or os.getenv("ZEPTO_PINCODE") or "").strip()


def _title(slug: str) -> str:
    return slug.replace("-", " ").title()


def _slug(text: str) -> str:
    return re.sub(r"[\W_]+", "-", (text or "").lower()).strip("-") or "product"


def stores_from_cookie(value: str) -> list[str]:
    """Our store ids from Zepto's 'serviceability' cookie, primary first."""
    try:
        sv = json.loads(unquote(value or ""))
    except ValueError:
        return []
    out = [(sv.get(k) or {}).get("storeId") for k in ("primaryStore", "secondaryStore")]
    out += list(sv.get("storesData") or {})
    seen = []
    for s in out:
        if isinstance(s, str) and len(s) >= 30 and s not in seen:
            seen.append(s)
    return seen


def product_from_obj(o: dict) -> dict | None:
    """One product from a Zepto product object (page data, search or API reply)."""
    pv, pr = o.get("productVariant"), o.get("product")
    if not (isinstance(pv, dict) and isinstance(pr, dict) and o.get("mrp")):
        return None
    mrp = o["mrp"] / 100
    price = (o.get("discountedSellingPrice") or o.get("sellingPrice") or o["mrp"]) / 100
    vid = pv.get("id")
    name = (pr.get("name") or "").strip()
    if not (vid and name and price > 0):
        return None
    return {
        "id": vid, "name": name, "brand": pr.get("brand") or "",
        "qty": pv.get("formattedPacksize") or "",
        "mrp": mrp, "price": price,
        "discount": round((mrp - price) / mrp * 100) if mrp > price else 0,
        "outOfStock": bool(o.get("outOfStock")) or o.get("availableQuantity") == 0,
        "storeId": o.get("storeId") or "",
        "url": f"https://www.zepto.com/pn/{_slug(name)}/pvid/{vid}",
    }


def products_from_reply(reply) -> list[dict]:
    """Every product in a JSON reply (search or API)."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            p = product_from_obj(o)
            if p:
                out.append(p)
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(reply)
    return out


def _unescape(html: str) -> str:
    return html.replace("\\\\", "\x00").replace('\\"', '"').replace("\x00", "\\")


def _obj_at(t: str, i: int) -> str | None:
    depth, in_str, esc = 0, False, False
    for k in range(i, len(t)):
        c = t[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return t[i:k + 1]
    return None


def products_from_page(html: str) -> list[dict]:
    """Products built into a subcategory page's data."""
    t = _unescape(html)
    out, seen = [], set()
    for m in re.finditer(r'"discountedSellingPrice":', t):
        depth, j = 0, m.start()
        while j > 0:
            j -= 1
            c = t[j]
            if c == "}":
                depth += 1
            elif c == "{":
                if depth == 0:
                    break
                depth -= 1
        raw = _obj_at(t, j)
        try:
            p = product_from_obj(json.loads(raw)) if raw else None
        except ValueError:
            p = None
        if p and p["id"] not in seen:
            seen.add(p["id"])
            out.append(p)
    return out


def subcategories_from_page(html: str) -> dict[str, tuple[str, str, str]]:
    """{subcategory id: (category slug, subcategory slug, path)} from links in a page."""
    out = {}
    for m in SUB_RE.finditer(html):
        cat, sub, cid, scid = m.groups()
        if cat in SKIP_CATS or sub in SKIP_SUBS:
            continue
        out.setdefault(scid, (cat, sub, m.group(0), cid))
    return out


LAST_PROGRESS = [time.time()]  # set at each subcategory; zepto_scan's watchdog exits if it stops moving


class Challenged(Exception):
    pass


class RateLimited(Exception):
    """Zepto kept answering 429 after waiting: stop the run rather than save partial subcategories."""


class ZeptoBrowser:
    """One headless system Chrome session on zepto.com with the delivery location set."""

    def __init__(self, gap_s: float = GAP_S, max_gap_s: float = GAP_MAX_S, search_pages: int = SEARCH_PAGES):
        self.gap = gap_s
        self.max_gap = max(gap_s, max_gap_s)
        self._min_gap = gap_s
        self.current_gap = gap_s
        self._last_req_ts = 0.0
        self._clean_streak = 0
        self._hits_at: dict[float, int] = {}
        self.rate_limits = 0
        self.req_count = 0
        self.search_pages = search_pages
        self._pw = self._ctx = self._page = None
        self.stores: list[str] = []
        self._replies: list = []
        self._ready = None
        self.signed_in = False
        self._last_status = None
        self._sub_call = None  # (url, headers) of one SUBCATEGORY call the app made, replayed for paging

    def start(self) -> bool:
        if self._ready is not None:
            return self._ready
        self._ready = False
        pin = _pin()
        if not pin:
            slog.error("zp_no_pin", why="set ZP_PINCODE (or ZEPTO_PINCODE): not scanning another city")
            return False
        import tempfile
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        # a fresh profile each run, so a location saved by an earlier run can never be reused
        self._ctx = self._pw.chromium.launch_persistent_context(
            tempfile.mkdtemp(prefix="zepto_"), channel="chrome", headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage"],
            user_agent=UA, viewport={"width": 1366, "height": 900})
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._page.on("response", self._on_response)
        for attempt in range(2):
            try:
                self._set_location(pin)
                break
            except Exception as e:
                slog.warn("zp_location_attempt", attempt=attempt + 1, error=_clean_error(e))
        if not self.stores:
            slog.error("zp_location_not_set", why="no store for our PIN: not scanning another city")
            return False
        slog.info("zp_location_set", stores=len(self.stores))
        self._ctx.route("https://bff-gateway.zepto.com/**", self._reroute)
        # the category pages list more subcategories before signing in, so collect them first
        self._subs = self.subcategories()
        self.signed_in = self._sign_in()
        self._ready = True
        return True

    def _sign_in(self) -> bool:
        """Loads the saved login (after the location is set, so no address is ever saved to the account)."""
        cookies = load_session()
        if cookies is None:
            slog.info("zp_login", state="none", why="no saved login: 32 products per subcategory plus search")
            return False
        self._ctx.add_cookies([c for c in cookies if c["name"] not in LOCATION_COOKIES])
        try:
            self._page.goto(HOME, wait_until="load", timeout=45000)
            self._page.wait_for_timeout(3000)
        except Exception:
            pass
        jar = {c["name"]: c["value"] for c in self._ctx.cookies()}
        ok = jar.get("isAuth", "").lower() == "true" and "accessToken" in jar
        slog.info("zp_login", state="signed_in" if ok else "expired")
        return ok

    def _store_headers(self) -> dict:
        types = ["PRIMARY_STORE", "SECONDARY_STORE"] + ["TERTIARY_STORE"] * len(self.stores)
        primary = self.stores[0]
        return {
            "store_id": primary, "storeid": primary, "store_ids": ",".join(self.stores),
            "store_etas": json.dumps({s: 10 for s in self.stores}, separators=(",", ":")),
            "store_serviceability": json.dumps(
                {"data": {s: {"cost": 500 + i, "eta": 10, "type": types[i]} for i, s in enumerate(self.stores)},
                 "version": "v1"}, separators=(",", ":")),
        }

    def _reroute(self, route):
        """Every Zepto API call asks for our stores only."""
        h = dict(route.request.headers)
        if any(k in h for k in ("store_id", "storeid", "store_ids", "store_serviceability")):
            h.update(self._store_headers())
        route.continue_(headers=h)

    def _location_debug(self, pin: str, step: str) -> None:
        """Why the location step failed: yes/no facts and counts only (the repo's logs are public, so no address text)."""
        try:
            facts = self._page.evaluate(
                """(pin) => {
                    const t = (document.body && document.body.innerText) || '';
                    const html = document.documentElement.outerHTML;
                    const lines = t.split('\\n').map(s => s.trim()).filter(Boolean);
                    const box = document.querySelector('input[placeholder*="address" i]');
                    return {
                        text_len: t.length,
                        address_box: !!box,
                        box_value_is_pin: !!box && box.value.trim() === pin,
                        lines_with_india: lines.filter(s => /India$/.test(s)).length,
                        lines_with_pin: lines.filter(s => s.includes(pin)).length,
                        lines_pin_and_india: lines.filter(s => s.includes(pin) && /India/.test(s)).length,
                        says_unavailable: /not available|unavailable|not serviceable|coming soon|outside india/i.test(t),
                        says_no_results: /no result|not found|couldn.t find/i.test(t),
                        bot_check: /awsWaf|captcha|verify you are human/i.test(html.slice(0, 20000)),
                        html_len: html.length,
                        title_has_zepto: /zepto/i.test(document.title),
                        host: location.host,
                        has_select_location: t.includes('Select Location'),
                        has_login: /\\bLogin\\b/.test(t),
                        has_categories: /Fruits|Dairy|Munchies/.test(t),
                        access_denied: /access denied|forbidden|blocked|request could not be satisfied/i.test(t),
                    };
                }""", pin)
            slog.warn("zp_location_debug", step=step, status=self._last_status, **facts)
        except Exception as e:
            slog.warn("zp_location_debug", error=_clean_error(e))

    def _set_location(self, pin: str) -> None:
        page = self._page
        resp = page.goto(HOME, wait_until="load", timeout=45000)
        self._last_status = resp.status if resp else None
        page.wait_for_timeout(3000)
        jar = {c["name"]: c["value"] for c in self._ctx.cookies()}
        if not stores_from_cookie(jar.get("serviceability", "")):
            loc = page.get_by_text("Select Location").first
            try:
                loc.wait_for(timeout=40000)
            except Exception:
                self._location_debug(pin, step="select_location_button")
                raise
            loc.click()
            box = page.get_by_placeholder("Search a new address")
            box.click()
            box.type(pin, delay=random.randint(90, 160))
            sug = page.get_by_text(re.compile(rf"\b{re.escape(pin)}, India$")).first
            try:
                sug.wait_for(timeout=20000)
            except Exception:
                self._location_debug(pin, step="pin_suggestion")
                raise
            sug.click()
            page.wait_for_timeout(random.randint(4000, 6000))
            jar = {c["name"]: c["value"] for c in self._ctx.cookies()}
        self.stores = stores_from_cookie(jar.get("serviceability", ""))

    def _on_response(self, r):
        if "page_type=SUBCATEGORY" in r.url and self._sub_call is None:
            try:
                # no 'cookie' header: replays then send the browser's live cookies, which Zepto's app keeps
                # renewed; a copied cookie header froze the login token and gave 401s after ~40 min
                self._sub_call = (r.url, {k: v for k, v in r.request.headers.items()
                                          if not k.startswith(":") and k.lower() != "cookie"})
            except Exception:
                pass
        if (("user-search-service/api/v3/search" in r.url and "/filters" not in r.url)
                or ("search-federator-service" in r.url and "/search?" in r.url)):
            try:
                self._replies.append((r.status, r.json()))
            except Exception:
                self._replies.append((r.status, None))

    def _pace(self, gap: float | None = None) -> None:
        """Start-to-start pacer: sleeps only the leftover time after the previous request's RTT."""
        target = (self.current_gap if gap is None else gap) * random.uniform(0.95, 1.10)
        now = time.monotonic()
        if self._last_req_ts > 0:
            wait = target - (now - self._last_req_ts)
            if wait > 0:
                time.sleep(wait)
        self._last_req_ts = time.monotonic()

    def _note_ok(self) -> None:
        self._clean_streak += 1
        if self.current_gap > self._min_gap and self._clean_streak >= GAP_CLEAN_REQS:
            old = self.current_gap
            self.current_gap = max(self._min_gap, round(old - GAP_STEP_DOWN_S, 2))
            self._clean_streak = 0
            slog.info("zp_gap_adjust", direction="down", old_gap=old, new_gap=self.current_gap)

    def _note_429(self) -> None:
        self.rate_limits += 1
        old = self.current_gap
        self._hits_at[old] = self._hits_at.get(old, 0) + 1
        self._clean_streak = 0
        self.current_gap = min(self.max_gap, round(old + GAP_STEP_UP_S, 2))
        if self._hits_at[old] >= 2:
            self._min_gap = max(self._min_gap, self.current_gap)
        slog.warn("zp_gap_adjust", direction="up", old_gap=old, new_gap=self.current_gap,
                  floor=self._min_gap, hits=self.rate_limits)

    def _get(self, path: str) -> str:
        """One page as plain HTML; refreshes the bot-check token by reopening the home page when challenged."""
        for attempt in range(3):
            r = self._page.request.get(HOME + path, timeout=30000)
            html = r.text()
            if r.status == 200 and "awsWafCookieDomainList" not in html:
                return html
            slog.warn("zp_page_challenged", status=r.status, attempt=attempt + 1)
            self._page.goto(HOME, wait_until="load", timeout=45000)
            self._page.wait_for_timeout(4000 + attempt * 4000)
        raise Challenged(path)

    def _ours(self, html: str) -> bool:
        return any(s in html for s in self.stores)

    def subcategories(self) -> dict:
        """Every subcategory: from the home page's category links, then each category's own page."""
        if getattr(self, "_subs", None):
            return self._subs
        home = self._get("/")
        cats = {}
        for scid, (cat, sub, path, cid) in subcategories_from_page(home).items():
            cats.setdefault(cid, path)
        subs = {}
        for cid, path in cats.items():
            self._pace()
            try:
                html = self._get(path)
            except Challenged:
                slog.warn("zp_category_page_failed", category=path.split("/")[2])
                continue
            for scid, v in subcategories_from_page(html).items():
                if v[3] == cid and v[1] != v[0]:
                    subs.setdefault(scid, v)
        slog.info("zp_subcategories", categories=len(cats), subcategories=len(subs))
        return subs

    def read_subcategory(self, path: str) -> tuple[list[dict] | None, int]:
        """(our-store products, products on the page) or (None, 0) when the page is not for our stores."""
        self._pace()
        html = self._get(path)
        self.req_count += 1
        if not self._ours(html):
            return None, 0
        prods = products_from_page(html)
        ours = set(self.stores)
        return [p for p in prods if not p["storeId"] or p["storeId"] in ours], len(prods)

    def _learn_sub_call(self, path: str) -> bool:
        """Opens one subcategory page and scrolls until the app makes its paging call; keeps its url and headers."""
        for attempt in range(2):
            try:
                self._page.goto(HOME + path, wait_until="load", timeout=40000)
            except Exception:
                continue
            for _ in range(20):
                if self._sub_call:
                    return True
                self._page.mouse.wheel(0, 4000)
                self._page.wait_for_timeout(1200)
        return False

    def _get_page(self, target: str, headers: dict, page: int):
        for wait in NET_RETRY_WAITS_S:
            try:
                return self._page.request.get(target, headers=headers, timeout=30000)
            except Exception as e:
                slog.warn("zp_page_retry", page=page, wait_s=wait, error=_clean_error(e))
                time.sleep(wait)
        return self._page.request.get(target, headers=headers, timeout=30000)

    def read_all_pages(self, path: str, cid: str, scid: str, max_pages: int = 40) -> list[dict] | None:
        """Signed in: every product of a subcategory, by asking for page after page as the app does."""
        if not self._sub_call and not self._learn_sub_call(path):
            return None
        url, headers = self._sub_call
        base = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(base.query).items()}
        for k in PAGING_FIELDS:
            q.pop(k, None)
        q.update(category_id=cid, subcategory_id=scid, filter_id=scid, subcategory_intent_id=scid)
        headers = {**headers, **self._store_headers()}
        ours = set(self.stores)
        out, params, renewed = {}, dict(q), False
        for n in range(max_pages):
            self._pace()
            target = f"{base.scheme}://{base.netloc}{base.path}?{urlencode(params)}"
            r = self._get_page(target, headers, n)
            self.req_count += 1
            for wait in RATE_WAITS_S:
                if r.status != 429:
                    break
                self._note_429()
                slog.warn("zp_rate_limited", page=n, wait_s=wait, new_gap=self.current_gap, floor=self._min_gap)
                time.sleep(wait)
                self._last_req_ts = time.monotonic()
                r = self._get_page(target, headers, n)
                self.req_count += 1
            if r.status == 429:
                raise RateLimited(path)
            if r.status == 401 and not renewed:
                # the login token in the copied headers went stale: let Zepto's app renew it, copy fresh headers
                renewed = True
                slog.info("zp_token_renew", page=n)
                self._sub_call = None
                if not self._learn_sub_call(path):
                    return None
                headers = {**self._sub_call[1], **self._store_headers()}
                self._pace()
                r = self._get_page(target, headers, n)
                self.req_count += 1
            if r.status != 200:
                slog.warn("zp_page_status", status=r.status, page=n)
                if n == 0:
                    return None
                break
            self._note_ok()
            body = r.json()
            got = products_from_reply(body)
            for p in got:
                if not p["storeId"] or p["storeId"] in ours:
                    out.setdefault(p["id"], p)
            nxt = _next_params(body)
            if not got or not nxt or '"endOfPage":true' in json.dumps(body, separators=(",", ":")):
                break
            params = dict(q)
            params.update({k: (str(v).lower() if isinstance(v, bool) else str(v))
                           for k, v in nxt.items() if not isinstance(v, (dict, list))})
        return list(out.values())

    def search(self, query: str) -> list[dict]:
        """Zepto's own search page for a query: the app makes its signed calls, one page per scroll."""
        self._pace()
        self._replies = []
        try:
            self._page.goto(f"{HOME}/search?query={quote_plus(query)}", wait_until="load", timeout=40000)
        except Exception as e:
            slog.warn("zp_search_nav_error", query=query, error=_clean_error(e))
            return []
        if not self._wait_reply(0, 15):
            self._page.wait_for_timeout(4000)
            try:
                self._page.reload(wait_until="load", timeout=40000)
            except Exception:
                pass
            self._wait_reply(0, 15)
        misses = 0
        while len(self._replies) < self.search_pages and misses < 2:
            last = self._replies[-1][1] if self._replies else None
            if last and last.get("hasReachedEnd"):
                break
            have = len(self._replies)
            self._page.mouse.wheel(0, 6000)
            if self._wait_reply(have, 6):
                misses = 0
                self._page.wait_for_timeout(random.uniform(700, 1300))
            else:
                misses += 1
        ours = set(self.stores)
        out, dropped = {}, 0
        for _, reply in self._replies:
            for p in products_from_reply(reply or {}):
                if p["storeId"] and p["storeId"] not in ours:
                    dropped += 1
                    continue
                out.setdefault(p["id"], p)
        if dropped:
            slog.warn("zp_search_other_store", query=query, dropped=dropped)
        return list(out.values())

    def _wait_reply(self, have: int, timeout_s: float) -> bool:
        end = time.time() + timeout_s
        while time.time() < end:
            if len(self._replies) > have:
                return True
            self._page.wait_for_timeout(300)
        return False

    def close(self):
        try:
            if self._ctx:
                self._ctx.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._ctx = self._page = None


def db_open(path: str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS items (
        id TEXT PRIMARY KEY, name TEXT, brand TEXT, qty TEXT, cat TEXT,
        price REAL, mrp REAL, pct REAL, in_stock INTEGER,
        url TEXT, first_seen REAL, last_seen REAL,
        alerted_price REAL, alert_ts REAL)""")
    if "sub" not in {r[1] for r in db.execute("PRAGMA table_info(items)")}:
        db.execute("ALTER TABLE items ADD COLUMN sub TEXT")
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    # Price history as in instamart.py: one row per stretch at the same price. A new table starts from each item's
    # last price seen, the only past price the items table holds.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone():
        db.execute("CREATE TABLE runs (id TEXT, price REAL, first_ts REAL, last_ts REAL, checks INTEGER)")
        db.execute("INSERT INTO runs SELECT id, price, last_seen, last_seen, 1 FROM items WHERE price > 0 AND last_seen")
    db.execute("CREATE INDEX IF NOT EXISTS runs_id ON runs (id, last_ts)")
    db.commit()
    return db


HISTORY_DAYS = 30


def _ago(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def record_price(db: sqlite3.Connection, pid: str, price: float, now: float) -> None:
    """Extend the current same-price stretch, or start a new one when the price changed."""
    row = db.execute("SELECT rowid, price FROM runs WHERE id=? ORDER BY last_ts DESC LIMIT 1", (pid,)).fetchone()
    if row and abs(row[1] - price) < 0.005:
        db.execute("UPDATE runs SET last_ts=?, checks=checks+1 WHERE rowid=?", (now, row[0]))
    else:
        db.execute("INSERT INTO runs VALUES (?,?,?,?,1)", (pid, price, now, now))


def prune_history(db: sqlite3.Connection, now: float) -> None:
    db.execute("DELETE FROM runs WHERE last_ts < ?", (now - HISTORY_DAYS * 86400,))


def history_line(db: sqlite3.Connection, pid: str, now: float, current: float, runs: int = 4) -> str:
    """Same wording as instamart.history_line: 'Previous: 349 (until 1h ago) | 30d low 299 / high 390 (42 checks)',
    or 'Same price since 3d ago · before: ...'. Empty for a product never seen before."""
    rows = db.execute("SELECT price, first_ts, last_ts, checks FROM runs WHERE id=? AND last_ts>=? AND last_ts<? "
                      "ORDER BY last_ts", (pid, now - HISTORY_DAYS * 86400, now)).fetchall()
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
    return db.execute("SELECT 1 FROM meta WHERE k='seeded'").fetchone() is not None


def _load_thresholds() -> tuple[dict, float, dict, dict]:
    """Per-category % from zepto_thresholds.json; brand bars and brand price caps from Instamart's thresholds.json."""
    cats, default, brands, brand_max = {}, ALERT_PCT, {}, {}
    try:
        z = json.loads((HERE / "zepto_thresholds.json").read_text(encoding="utf-8"))
        cats, default = z.get("categories", {}), float(z.get("default", ALERT_PCT))
    except (OSError, ValueError):
        slog.warn("zp_thresholds_missing", why=f"using {ALERT_PCT}% for every category")
    try:
        im = json.loads((BASE / "instamart" / "thresholds.json").read_text(encoding="utf-8"))
        brands = {k.lower(): float(v) for k, v in im.get("brands", {}).items()}
        brand_max = {k.lower(): float(v) for k, v in im.get("brand_max_prices", {}).items()}
    except (OSError, ValueError):
        pass
    return cats, default, brands, brand_max


CAT_PCT, DEFAULT_PCT, BRAND_PCT, BRAND_MAX_PRICE = _load_thresholds()


def needed_pct(item: dict) -> float:
    need = float(CAT_PCT.get(item.get("cat", ""), DEFAULT_PCT))
    return max(need, BRAND_PCT.get((item.get("brand") or "").lower(), 0))


def is_deal(item: dict) -> bool:
    if item.get("outOfStock"):
        return False
    cap = BRAND_MAX_PRICE.get((item.get("brand") or "").lower())
    if cap is not None and item["price"] > cap:
        return False
    if 0 < item["price"] <= FLASH_PRICE:
        return True
    return item["discount"] >= needed_pct(item) and (MAX_PRICE <= 0 or item["price"] <= MAX_PRICE)


DROP_AGAIN_PCT = 5.0
RESET_RISE_PCT = 25.0


def should_alert(db: sqlite3.Connection, item: dict) -> bool:
    """Alert once per product, again when DROP_AGAIN_PCT cheaper, OR after jumping RESET_RISE_PCT+ above
    alerted_price and dropping DROP_AGAIN_PCT+ from that peak (same rule across all 5 scanners)."""
    if not is_deal(item):
        return False
    row = db.execute("SELECT alerted_price, alert_ts FROM items WHERE id=?", (item["id"],)).fetchone()
    if not row or row[0] is None:
        return True
    cut = 1 - DROP_AGAIN_PCT / 100
    if item["price"] <= row[0] * cut:
        return True
    peak_row = db.execute("SELECT MAX(price) FROM runs WHERE id=? AND last_ts>?", (item["id"], row[1] or 0)).fetchone()
    peak = peak_row[0] if peak_row else None
    return peak is not None and peak >= row[0] * (1 + RESET_RISE_PCT / 100) and item["price"] <= peak * cut


def record(db: sqlite3.Connection, item: dict, now: float) -> None:
    db.execute("""INSERT INTO items (id, name, brand, qty, cat, sub, price, mrp, pct, in_stock, url, first_seen, last_seen)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(id) DO UPDATE SET name=excluded.name, brand=excluded.brand, qty=excluded.qty,
                  cat=excluded.cat, sub=excluded.sub, price=excluded.price, mrp=excluded.mrp, pct=excluded.pct,
                  in_stock=excluded.in_stock, url=excluded.url, last_seen=excluded.last_seen""",
               (item["id"], item["name"], item.get("brand", ""), item.get("qty", ""),
                item.get("cat", ""), item.get("sub", ""), item["price"], item["mrp"], item["discount"],
                int(not item.get("outOfStock", False)), item.get("url", ""), now, now))


def mark_alerted(db: sqlite3.Connection, item: dict, now: float) -> None:
    db.execute("UPDATE items SET alerted_price=?, alert_ts=? WHERE id=?", (item["price"], now, item["id"]))


def _rs(x: float) -> str:
    return f"{x:,.0f}" if x == int(x) else f"{x:,.2f}"


def message(item: dict, history: str = "") -> str:
    brand = item.get("brand") or item["name"].split()[0]
    name = item["name"] + (f" [ {item['qty']} ]" if item.get("qty") else "")
    where = item.get("sub") or item.get("cat") or "?"
    lines = [
        f"{brand}|PRICE- {_rs(item['price'])}|MRP- {_rs(item['mrp'])}",
        "",
        f"{item['discount']}% Off: {name}",
        "",
    ]
    if history:
        lines += [history, ""]
    lines += [f"Zepto ({where})"]
    if item.get("url"):
        lines += ["", item["url"]]
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    import httpx
    import telegram_keys
    tok, chat, _ = telegram_keys.telegram_target(telegram_keys.env_file())
    if MODE != "send" or not (tok and chat):
        slog.info("zp_telegram_off", mode=MODE, configured=bool(tok and chat), text=text[:300])
        return MODE != "send"
    text = telegram_keys.city_label(text)
    for attempt in range(2):
        try:
            r = httpx.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                           json={"chat_id": chat, "text": text, "disable_web_page_preview": False}, timeout=15)
            if r.status_code == 200:
                telegram_keys.mirror_deal(tok, chat, text, slog)
                return True
            slog.warn("zp_telegram_error", status=r.status_code, reply=r.text[:200])
            if r.status_code != 429 and r.status_code < 500:
                return False
        except Exception as e:
            slog.warn("zp_telegram_error", error=type(e).__name__)
        if attempt == 0:
            time.sleep(5)
    return False


def run_once(db: sqlite3.Connection, browser: ZeptoBrowser | None = None, send=send_telegram,
             only: list[str] | None = None) -> dict:
    """One whole pass. `only`: subcategory slugs to limit a test run to."""
    t0 = time.time()
    browser = browser or ZeptoBrowser()
    stats = {"items": 0, "deals": 0, "sent": 0, "errors": 0, "subcategories": 0,
             "subs_failed": 0, "subs_not_ours": 0, "searches": 0}
    if not browser.start():
        stats["errors"] += 1
        return stats
    stats["signed_in"] = browser.signed_in
    if not browser.signed_in and load_session() is not None:
        # a saved login exists but Zepto no longer accepts it: say so once a day, keep scanning logged out
        last = db.execute("SELECT v FROM meta WHERE k='login_warned'").fetchone()
        if not last or time.time() - float(last[0]) > 86400:
            send("Zepto login expired: the scan is limited to 32 products per subcategory.\n"
                 "Run zepto/zepto_login.py --github R0hitAhuja/rohit-deals on your PC to sign in again.")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('login_warned', ?)", (str(time.time()),))
            db.commit()
    is_seeded = seeded(db)
    if MODE != "send":
        slog.info("zp_dry_run", why="alerts are listed in the log as zp_deal, nothing is sent")

    prune_history(db, t0)
    subs = browser.subcategories()
    if only:
        subs = {k: v for k, v in subs.items() if v[1] in only}
    seen_ids: set[str] = set()

    def handle(products: list[dict], cat: str, sub: str) -> int:
        new_deals = 0
        for p in products:
            if p["id"] in seen_ids:
                continue
            seen_ids.add(p["id"])
            p["cat"], p["sub"] = cat, sub
            stats["items"] += 1
            now = time.time()
            alert = should_alert(db, p)
            history = history_line(db, p["id"], now, p["price"]) if alert else ""
            record(db, p, now)
            if not p.get("outOfStock"):
                record_price(db, p["id"], p["price"], now)
            if alert:
                new_deals += 1
                stats["deals"] += 1
                slog.info("zp_deal", pct=p["discount"], need=needed_pct(p), price=p["price"], mrp=p["mrp"],
                          cat=p["cat"], brand=p.get("brand", ""), title=p["name"][:80], history=history, url=p["url"])
                if send(message(p, history)):
                    if MODE == "send":
                        mark_alerted(db, p, now)
                    stats["sent"] += 1
                else:
                    stats["errors"] += 1
        return new_deals

    capped = []
    for n, (scid, (cat, sub, path, cid)) in enumerate(subs.items(), 1):
        LAST_PROGRESS[0] = time.time()
        if browser.signed_in:
            try:
                full = browser.read_all_pages(path, cid, scid)
            except RateLimited:
                stats["rate_limited"] = True
                slog.error("zp_rate_limit_stop", n=f"{n}/{len(subs)}", sub=sub,
                           why="still 429 after waiting: stopping, partial pass is not seeded")
                break
            except Exception as e:
                full = None
                slog.warn("zp_paging_error", sub=sub, error=_clean_error(e))
            if full is not None:
                stats["subcategories"] += 1
                deals = handle(full, _title(cat), _title(sub))
                slog.info("zp_subcategory", n=f"{n}/{len(subs)}", cat=cat, sub=sub, items=len(full), deals=deals, paged=True)
                if n % 20 == 0:
                    db.commit()
                continue
        try:
            prods, on_page = browser.read_subcategory(path)
        except Challenged:
            stats["subs_failed"] += 1
            slog.warn("zp_subcategory_failed", n=f"{n}/{len(subs)}", sub=sub)
            continue
        if prods is None:
            stats["subs_not_ours"] += 1
            slog.warn("zp_subcategory_not_ours", sub=sub)
            continue
        stats["subcategories"] += 1
        deals = handle(prods, _title(cat), _title(sub))
        slog.info("zp_subcategory", n=f"{n}/{len(subs)}", cat=cat, sub=sub, items=len(prods), deals=deals)
        if on_page >= PAGE_CAP:
            capped.append((cat, sub))
        if n % 20 == 0:
            db.commit()
    db.commit()

    # subcategories cut off at the page cap: Zepto's search lists more of them
    for cat, sub in ([] if stats.get("rate_limited") else capped):
        prods = browser.search(_title(sub))
        stats["searches"] += 1
        first_word = sub.split("-")[0]
        if len(prods) < PAGE_CAP and first_word != sub and len(first_word) > 3:
            prods += browser.search(_title(first_word))
            stats["searches"] += 1
        before = stats["items"]
        deals = handle(prods, _title(cat), _title(sub))
        slog.info("zp_search", sub=sub, results=len(prods), new_items=stats["items"] - before, deals=deals)
        db.commit()

    ok = not stats.get("rate_limited") and stats["subcategories"] and stats["subs_failed"] + stats["subs_not_ours"] <= max(5, len(subs) // 10)
    if not is_seeded and ok and not only and MODE == "send":
        db.execute("INSERT OR REPLACE INTO meta VALUES ('seeded', ?)", (str(int(t0)),))
        db.commit()
        slog.info("zp_seeded", items=stats["items"])
    stats["reqs"] = getattr(browser, "req_count", 0)
    stats["rate_limits"] = getattr(browser, "rate_limits", 0)
    stats["final_gap"] = getattr(browser, "current_gap", GAP_S)
    slog.info("zp_run_done", **stats, elapsed_s=round(time.time() - t0))
    return stats
