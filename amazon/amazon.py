"""Amazon Now (amazon.in/tez) catalogue scanner, on the Amazon Now web app's own JSON API.

One pass, with a signed-in session (AZ_COOKIE, saved by amazon_login.py):
1. the Amazon Now home page gives the dark store that serves the session's address (its brandId);
2. the home widgets (/tez/browse/storefront) and SEED_NODES give starting category ids;
3. every category is read page by page through /tez/browse/category until its first empty page. The first page also
   returns that category's tree, so subcategories found there are read too: the whole tree, every run, with no
   hard-coded category list to go stale;
4. every product is recorded once (price, MRP, pack size, stock); an in-stock one at or above its discount bar alerts.
   Bars: amazon_thresholds.json per category (a product takes the lowest of the categories it sits in; a trusted
   brand caps it), raised by brand bars (instamart/thresholds.json, shared with Zepto; jairaj26's inflated-MRP
   brands at 85) and keyword bars.

18 Dec 2026 coverage test (509 category ids, 9,655 products): the category pages held every product Amazon search
found in 132 keyword checks but 436 that sit in no category (pooja items, hampers...), then left out at the user's
wish. 25 Dec 2026, at the user's request: read_extra now reads the home page's store pages and searches a list of
words (amazon_searches.json) after the categories. Pages: a category ends at its first empty page (30 sampled:
never a product after one); offsets 8-20 of the 6 largest were always empty.

Requests are spread evenly (AZ_RPS a second, AZ_WORKERS in flight); a throttle pauses every worker. The user asked
for a gentle rate ("not to call so many requests in a minute"), so AZ_RPS defaults to 2 (~10 min for ~1,200 requests).
Never logs the cookie, the store or the address: the repo's logs are public.
"""
import collections
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse as up
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent.parent  # repo root: data/, logs/
sys.path.insert(0, str(BASE / "shared"))
import logger as slog  # noqa: E402
MODE = os.getenv("AZ_MODE", os.getenv("IM_MODE", "log"))
ALERT_PCT = float(os.getenv("AZ_ALERT_PCT", "70"))
INFLATED_PCT = float(os.getenv("AZ_INFLATED_PCT", "85"))  # bar for brands whose MRPs are inflated
MAX_PRICE = float(os.getenv("AZ_MAX_PRICE", "0"))  # 0 = no price cap
NEAR_PCT = float(os.getenv("AZ_NEAR_PCT", "15"))  # a near miss: in stock, within this many points under its bar
NEAR_DAYS = 60  # near misses kept this long after last seen
TRINKET_MAX_PRICE = float(os.getenv("AZ_TRINKET_MAX_PRICE", "15"))
RPS = float(os.getenv("AZ_RPS", "2"))  # requests a second, spread evenly
WORKERS = int(os.getenv("AZ_WORKERS", "4"))  # requests in flight at once
PAGE_CAP = int(os.getenv("AZ_PAGE_CAP", "30"))  # never read more pages than this from one category
BACKOFF_S = (5, 20, 60, 120)  # a throttle pauses every worker this long (longer each time in a row)
EMPTY_MAX = int(os.getenv("AZ_EMPTY_MAX", "45"))  # more empty lists than this (usual: ~23) = Amazon had a bad spell
EMPTY_WAITS_S = (60, 60, 90, 90, 120, 120, 120)  # wait before each try to read them again
RETRY_WAITS_S = (5, 10, 20)  # wait before each of the 3 tries to read a list again that came back blank or short
SHORT_PART = 0.8  # short = fewer products than this part of its count in the last good scan
RETRY_MAX_S = 120
MAX_THROTTLE_STREAK = 8  # this many throttles in a row ends the pass
# Quick checks (user, 22 Dec 2026: a 96% off combo came and went between two scans): between full scans, the deal
# lists only (quick_nodes, ~130 requests) are read again every QUICK_GAP_S. 0 turns them off.
QUICK_GAP_S = float(os.getenv("AZ_QUICK_GAP_S", "210"))
QUICK_LISTS = {"deal zone", "gift corner", "party hub"}  # besides the lists Amazon gives no category title
DB_PATH = str(BASE / "data" / "amazon.db")
COOKIE_FILE = Path(os.getenv("AZ_COOKIE_FILE") or Path.home() / ".amazon" / "cookie.txt")  # amazon_login.py writes it
COOKIE = os.getenv("AZ_COOKIE", "").strip() or (
    COOKIE_FILE.read_text(encoding="utf-8").strip() if COOKIE_FILE.is_file() else "")
ORIGIN = "https://www.amazon.in"
UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/128.0.0.0 Mobile Safari/537.36")
NODE_RE = re.compile(r'nodeId[\\"=:]+(\d{9,})')
QCBRAND_RE = re.compile(r"qcbrand=([A-Za-z0-9]+)")

# Starting points besides the home widgets (18 Dec 2026): the 58 top-level categories, then 27 collection ids that
# have products but no category tree. Subcategories are found from these each run.
SEED_NODES = [
    "204869793031", "204869810031", "204869992031", "204869998031", "204870002031", "204870300031", "204905816031",
    "204905828031", "204905831031", "204924535031", "204924538031", "204924543031", "204924546031", "204924552031",
    "204924553031", "204924564031", "204924570031", "204952374031", "204952381031", "204952388031", "204961616031",
    "204961618031", "204961623031", "204992619031", "204992645031", "204992649031", "204992653031", "204992654031",
    "205015896031", "205015906031", "205015909031", "205022626031", "206258481031", "206260702031", "206260723031",
    "206260724031", "206261231031", "206261258031", "206261264031", "206264743031", "211421666031", "214018739031",
    "214667590031", "214982275031", "215540425031", "216389704031", "216402577031", "216402596031", "216877738031",
    "218503745031", "218876203031", "218876211031", "219564068031", "219564338031", "221533187031", "222840390031",
    "224481474031", "224481503031",
    "204870006031", "204952375031", "204952380031", "204952385031", "205015892031", "213327804031", "213327805031",
    "213327808031", "213327809031", "213327810031", "213327811031", "213327815031", "213327816031", "213451447031",
    "213451449031", "213451451031", "213451453031", "216450641031", "216450649031", "216450655031", "216877736031",
    "218833871031", "218833884031", "219564344031", "221221240031", "27060456031", "27060457031",
]

# Brands with inflated MRPs need INFLATED_PCT: github.com/jairaj26/amazon-now-deals bot/config.py's list, matched
# only as the brand at the start of the title. Left out on purpose: Amazon Basics (real discounts, a false positive
# here earlier) and the common words that start ordinary titles (Exotic fruit, Wings, Cult, Quantum, Creature, Mahi).
INFLATED_BRANDS = {b.lower() for b in [
    "Portronics", "Hira", "Boldfit", "Ambrane", "Kuber Industries", "Kuber", "Lavie", "Lavie Sport", "Desidiya",
    "boAt", "Sehaz", "Sehaz Moods", "BELLAVITA", "Bella Vita", "pTron", "Noise", "Boult Audio", "Boult", "GOBOULT",
    "Mivi", "Zebronics", "Fire-Boltt", "Fire Boltt", "Hammer", "Crossbeats", "Wings Lifestyle", "Gizmore", "Pebble",
    "TAGG", "Cultsport", "Ant Esports", "Amkette", "Nu Republic", "Ubon", "VingaJoy", "Oraimo", "Dyazo", "Kratos",
    "JioMotive", "Jio Motive", "Tygot", "Wipro", "Wipro Garnet", "Fybros", "Fur Jaden", "ZOUK", "Safari", "ADISA",
    "Destinio", "Wooum", "LEGAL BRIBE", "F Gear", "The Clownfish", "Clownfish", "Kamiliant", "Lino Perros", "Baggit",
    "Caprese", "Lymio", "KLOSIA", "ANNI Designer", "GRECIILOOKS", "Yashika", "Dervin", "Janasya", "Vaamsi", "Siril",
    "GoSriKi", "Rajnandini", "Dennis Lingo", "Highlander", "Locomotive", "Ketch", "Nermosa", "Red Tape", "RedTape",
    "Bacca Bucci", "See Designs", "Kaku Fancy Dresses", "Shining Diva Fashion", "Shining Diva", "YouBella Jewellery",
    "YouBella", "ZENEME", "Yellow Chimes", "Sukkhi", "Zaveri Pearls", "Zaveri", "Atasi International", "Voylla",
    "Karatcart", "I Jewels", "Total Fashion", "Stealodeal", "Billebon", "Sturlite", "Lifelong", "PrettyKrafts",
    "House of Quirk", "Cutting EDGE", "Story@Home", "Story at Home", "Cortina", "Swayam", "Urban Space", "HOKIPO",
    "FlyNGO", "PESCA", "Party Boomers", "Party Propz", "Boniry", "Generic", "Fitness Mantra", "BABYGO",
    "Superbottoms", "KareIn", "Kare In", "Chokola", "Oye Happy", "Strauss",
]}
# Pooja items, jewellery and the like (jairaj26's trinket list): never an alert above TRINKET_MAX_PRICE. Left out:
# "chandan" and "holy" (Chandan soaps, Holy Basil tea are ordinary products) and "kapoor" (camphor covers it).
TRINKET_RE = re.compile(
    r"\b(pooja|puja|agarbatti|incense|camphor|diya|havan|dhoop|cotton\s*wicks?|batti|sambrani|gopuram|mangalam|"
    r"rakhi|rakshabandhan|rakhee|rakshasutra|lumba|raakhee|bracelet|bangle|finger\s*rings?|earrings?|cufflinks?|"
    r"keychains?|pendant|necklace|anklet|brooch|mehendi\s*stencils?|mehndi\s*stencils?|henna\s*stencils?|"
    r"tattoo\s*(?:stencil|template)s?|dandiya)\b", re.I)
# jairaj26's "hidden" items (festive lights, rakhi, pooja threads...): need HIDDEN_PCT.
HIDDEN_PCT = float(os.getenv("AZ_HIDDEN_PCT", "96"))
HIDDEN_RE = re.compile(
    r"\b(string\s+(?:fairy\s+)?lights?|fairy\s+lights?|rakhi(?:s)?|rakhee(?:s)?|raakhee(?:s)?|raksha\s*bandhan|"
    r"rakshasutra|lumba|bracelets?|pooja|puja|cow[- ]?dung|cowdung|shagun|mehendi|mehndi|threads?|karwa|karva)\b",
    re.I)
# jairaj26's imitation / novelty words: need INFLATED_PCT.
INFLATED_WORDS_RE = re.compile(
    r"\b(fancy|fake|artificial|imitation|replica|brooch|(?:mehendi|mehndi|henna)\s+stencils?|"
    r"tattoo\s+(?:templates?|stencils?)|dandiya|garba\s+sticks?|plastic\s+storage\s+containers|"
    r"fridge\s+storage\s+boxes)\b", re.I)
# A product this % off passes every category bar (the highest is 90), so it alerts before its category is known.
SURE_PCT = float(os.getenv("AZ_SURE_PCT", "90"))
FLASH_PRICE = float(os.getenv("AZ_FLASH_PRICE", "5"))  # as Zepto: an in-stock product at or under this always alerts
# Price-history alert (user, 18 Dec 2026: "Yes" to alerting on a fall well below a product's own lowest price):
# LOW_DROP_PCT below its lowest in-stock price, once LOW_MIN_SCANS earlier scans (48 = a day at every 30 min) saw it.
LOW_DROP_PCT = float(os.getenv("AZ_LOW_DROP_PCT", "40"))
LOW_MIN_SCANS = int(os.getenv("AZ_LOW_MIN_SCANS", "48"))


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("’", "'").strip().lower())


def _load_thresholds():
    """amazon_thresholds.json (category bars) and instamart/thresholds.json's brand bars (shared with Zepto)."""
    cats, colls, subs, default, brands, caps, only = {}, set(), {}, ALERT_PCT, {}, {}, {}
    key = lambda k: " > ".join(_norm(x) for x in k.split(">"))
    az_brands = {}
    try:
        t = json.loads((Path(__file__).resolve().parent / "amazon_thresholds.json").read_text(encoding="utf-8"))
        default = float(t.get("default", ALERT_PCT))
        cats = {_norm(k): float(v) for k, v in t.get("categories", {}).items()}
        colls = {_norm(k) for k in t.get("collections", [])}
        subs = {key(k): float(v) for k, v in t.get("subcategories", {}).items()}
        caps = {_norm(k): float(v) for k, v in t.get("trusted_brands", {}).items()}
        only = {key(k): float(v) for k, v in t.get("collection_only", {}).items()}
        az_brands = {_norm(k): float(v) for k, v in t.get("brands", {}).items() if k.strip()}
    except (OSError, ValueError):
        slog.warn("az_thresholds_missing", why=f"using {ALERT_PCT}% for every category")
    try:
        im = json.loads((BASE / "instamart" / "thresholds.json").read_text(encoding="utf-8"))
        brands = {_norm(k): float(v) for k, v in im.get("brands", {}).items() if k.strip()}
    except (OSError, ValueError):
        pass
    for k, v in az_brands.items():  # Amazon-only brand bars; the higher bar wins where both lists name a brand
        brands[k] = max(v, brands.get(k, 0.0))
    return cats, colls, subs, default, brands, caps, only


CAT_PCT, COLLECTIONS, SUB_PCT, DEFAULT_PCT, BRAND_PCT, TRUSTED_PCT, ONLY_PCT = _load_thresholds()


class Blocked(Exception):
    """Amazon answered with its bot check or sign-in (the session expired), or kept throttling."""


def _clean_brand(s: str) -> str:
    return re.sub(r"[®™©�]+", "", s or "").strip(" ,;:-.")


def brand_of(title: str) -> str:
    """The brand: a known multi-word inflated brand the title starts with, else the title's first word."""
    t = _clean_brand(title).lower()
    for b in sorted(INFLATED_BRANDS, key=len, reverse=True):
        if t.startswith(b + " ") or t == b:
            return _clean_brand(title)[:len(b)]
    words = _clean_brand(title).split()
    return _clean_brand(words[0]) if words else ""


def is_inflated(brand: str) -> bool:
    return _clean_brand(brand).lower() in INFLATED_BRANDS


def _starts_with_brand(title: str, key: str) -> bool:
    t = _norm(_clean_brand(title))
    return t == key or (t.startswith(key) and not t[len(key)].isalnum())


def brand_pct(item: dict) -> float:
    """The highest brand bar that applies: Instamart's brand list (the brand at the start of the title), and
    INFLATED_PCT for the inflated-MRP brands."""
    need = INFLATED_PCT if is_inflated(item.get("brand", "")) else 0.0
    for key, pct in BRAND_PCT.items():
        if pct > need and _starts_with_brand(item["name"], key):
            need = pct
    return need


def _category_bars(places) -> list[float]:
    bars = []
    for root, title in places or ():
        r, s = _norm(root), _norm(title)
        if f"{r} > {s}" in SUB_PCT:
            bars.append(SUB_PCT[f"{r} > {s}"])
        elif r and r not in COLLECTIONS:
            bars.append(CAT_PCT.get(r, DEFAULT_PCT))
    return bars


def _collection_only_pct(places) -> float | None:
    """The bar of a product listed only in collections: the lowest 'collection_only' bar of its collections (a
    subcategory's bar first, then the collection's, then that section's 'default'). None when it has no places."""
    bars = []
    for root, title in places or ():
        r, s = _norm(root), _norm(title)
        if r:
            bars.append(ONLY_PCT.get(f"{r} > {s}", ONLY_PCT.get(r, ONLY_PCT.get("default", DEFAULT_PCT))))
    return min(bars) if bars else None


def category_pct(places) -> float:
    """The lowest bar among the categories the product sits in. places: (top-level title, category title) pairs.
    A collection gives no bar unless its subcategory has one. A product listed only in collections takes their
    'collection_only' bar; nothing to go on (or a category Amazon added since) gives the default."""
    bars = _category_bars(places)
    if bars:
        return min(bars)
    only = _collection_only_pct(places)
    return DEFAULT_PCT if only is None else only


def _amount(x) -> float | None:
    try:
        return float((x or {}).get("amount"))
    except (TypeError, ValueError):
        return None


def in_stock(p: dict) -> bool:
    """A listed product is in stock unless Amazon gives it another status. The category lists often leave the status
    out ("availability": null; about a third of products): 22 Dec 2026, the product pages of 80 random such products
    all said IN_STOCK, while a sold-out one was not listed at all. Reading null as out of stock had hidden ~4,500
    products (a missed 96% off gift combo on 21 Dec)."""
    return (p.get("availability") or {}).get("type") in (None, "IN_STOCK")


def parse_product(p: dict) -> dict | None:
    asin, title, price = p.get("asin"), (p.get("title") or "").strip(), _amount(p.get("buyingPrice"))
    if not asin or not title or not price:
        return None
    mrp = _amount(p.get("listPrice"))
    if not mrp or mrp < price:
        mrp = price
    return {
        "id": asin, "name": title, "brand": brand_of(title), "qty": (p.get("packSize") or "").strip(),
        "price": price, "mrp": mrp, "discount": round((mrp - price) / mrp * 100) if mrp > price else 0,
        "outOfStock": not in_stock(p),
        "url": f"{ORIGIN}/dp/{asin}",
    }


def _products(data: dict) -> list[dict]:
    return [p for w in data.get("widgets") or [] for p in ((w.get("data") or {}).get("products") or [])]


class AmazonNow:
    """The Amazon Now API for one session: evenly spaced requests from several threads, shared throttle pauses."""

    def __init__(self, cookie: str = COOKIE, rps: float = RPS):
        self.cookie, self.gap = cookie, 1.0 / rps if rps > 0 else 0.0
        self.brand_id = None
        self.stores: dict[str, str] = {}  # store pages linked from the home page: node id -> title
        self.requests = self.throttled = 0
        self._lock = threading.Lock()
        self._next_at = 0.0  # when the next request may leave
        self._streak = 0
        self._local = threading.local()
        self._clients: list[httpx.Client] = []
        # Live cookies, shared by all threads. Amazon renews its session cookies in replies (Set-Cookie); sending the
        # saved cookie as a fixed header ignored that, which is how Zepto's copied header "froze the login token and
        # gave 401s after ~40 min" (zepto.py). Every reply's cookies now replace the old ones, as a browser would.
        self.jar: dict[str, str] = {}
        for part in (cookie or "").split(";"):
            k, eq, v = part.strip().partition("=")
            if k and eq:
                self.jar[k] = v
        self.renewed: set[str] = set()  # cookie names Amazon renewed this run (names only: logs are public)

    def _client(self) -> httpx.Client:
        if not hasattr(self._local, "c"):
            self._local.c = httpx.Client(headers={"user-agent": UA, "accept-language": "en-IN,en;q=0.9"},
                                         timeout=25, follow_redirects=False)
            with self._lock:
                self._clients.append(self._local.c)
        return self._local.c

    def _get(self, url: str, **kw) -> httpx.Response:
        """GET with the live cookies; keeps every cookie Amazon sets in the reply (and in any redirects)."""
        with self._lock:
            header = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        r = self._client().get(url, headers={"cookie": header}, **kw)
        with self._lock:
            for resp in (*r.history, r):
                for k, v in resp.cookies.items():
                    if v and self.jar.get(k) != v:  # an empty value is Amazon clearing it: keep ours
                        self.jar[k] = v
                        self.renewed.add(k)
        return r

    def close(self) -> None:
        for c in self._clients:
            c.close()

    def _slot(self) -> None:
        with self._lock:
            at = max(self._next_at, time.time())
            self._next_at = at + self.gap
        time.sleep(max(0.0, at - time.time()))

    def _throttle(self, why: str) -> None:
        with self._lock:
            self.throttled += 1
            if self._streak >= MAX_THROTTLE_STREAK:
                raise Blocked(f"throttled {self._streak} times in a row ({why})")
            pause = BACKOFF_S[min(self._streak, len(BACKOFF_S) - 1)]
            self._streak += 1
            self._next_at = max(self._next_at, time.time() + pause)
        slog.warn("az_throttled", why=why, pause_s=pause)

    def get_json(self, path: str, params: dict) -> dict:
        """One API call; a 429/5xx/network error pauses everyone and retries; a bot check or sign-in page means the
        session is gone (Blocked) once it repeats."""
        odd = 0
        while True:
            self._slot()
            try:
                r = self._get(ORIGIN + path, params=params)
            except httpx.HTTPError as e:
                self._throttle(type(e).__name__)
                continue
            with self._lock:
                self.requests += 1
            if r.status_code == 429 or r.status_code >= 500:
                self._throttle(f"http {r.status_code}")
                continue
            data = None
            if r.status_code == 200:
                try:
                    data = r.json()
                except ValueError:
                    pass
            if data is None:  # a redirect or an HTML page: the bot check, or the sign-in ran out
                odd += 1
                if odd >= 3:
                    raise Blocked(f"http {r.status_code} {r.headers.get('location', '')[:60]}".strip())
                self._throttle(f"not json (http {r.status_code})")
                continue
            with self._lock:
                self._streak = 0
            return data.get("data") or {}

    def find_store(self) -> str:
        """The brandId of the dark store serving this session's address, from the Amazon Now home page. 18 Dec 2026:
        one bad answer at 11 PM stopped a whole run though the same cookie still worked, so it tries 3 times."""
        for attempt, wait_s in enumerate((10, 30, None), 1):
            self._slot()
            try:
                r = self._get(ORIGIN + "/tez/browse/home", follow_redirects=True)
            except httpx.HTTPError as e:
                page, status = type(e).__name__, 0
            else:
                self.requests += 1
                ids = QCBRAND_RE.findall(r.text)
                if ids:
                    break
                t = r.text.lower()
                page = ("bot check" if "captcha" in t else "sign-in" if "/ap/signin" in str(r.url) or "ap_email" in t
                        else "no store")
                status = r.status_code
            slog.warn("az_home_retry", attempt=attempt, status=status, page=page)
            if wait_s is None:
                raise Blocked(f"{page} on the home page 3 times (http {status}; signed out, bot check, or Amazon Now "
                              "does not deliver here)")
            time.sleep(wait_s)
        self.brand_id = max(set(ids), key=ids.count)
        self.home_nodes = set(NODE_RE.findall(r.text))
        self.stores.update(store_links(r.text))
        return self.brand_id

    def storefront_nodes(self) -> set[str]:
        """Category ids linked from the home widgets."""
        found, off = set(), 0
        for _ in range(40):
            d = self.get_json("/tez/browse/storefront", {"brandId": self.brand_id, "offset": off})
            text = json.dumps(d)
            found |= set(NODE_RE.findall(text))
            self.stores.update(store_links(text))
            m = d.get("metadata") or {}
            if not m.get("hasMoreWidgets") or m.get("nextOffset") is None or m["nextOffset"] <= off:
                break
            off = m["nextOffset"]
        return found

    def read_category(self, node: str, stop_on_throttle: bool = False) -> tuple[list[dict], list[dict], bool]:
        """Every product of one category, page by page to its first empty page; also its category tree (asked on
        the first page). Returns (products, tree, capped). stop_on_throttle: give up once anything was throttled."""
        prods, tree, seen = [], [], set()
        throttled = self.throttled
        for off in range(PAGE_CAP):
            if stop_on_throttle and self.throttled > throttled:
                raise Blocked("throttled")
            params = {"nodeId": node, "brandId": self.brand_id, "offset": off}
            if off == 0:
                params.update(subCatTree="true", percolateCatTree="true")
            d = self.get_json("/tez/browse/category", params)
            if off == 0:
                tree = d.get("categoryTree") or []
            page = [p for p in _products(d) if p.get("asin") and p["asin"] not in seen]
            for p in page:
                seen.add(p["asin"])
            prods += page
            m = d.get("metadata") or {}
            if not page or not m.get("hasMoreWidgets"):
                return prods, tree, False
        return prods, tree, True

    def read_store(self, node: str, until: float = float("inf")) -> list[dict]:
        """Every product of a store page (its own route, /tez/browse/merch: more products than the category route)."""
        got: dict[str, dict] = {}
        for off in range(PAGE_CAP):
            page = _asin_dicts(self.get_json("/tez/browse/merch", {"nodeId": node, "brandId": self.brand_id,
                                                                   "offset": off}), {})
            fresh = {a: p for a, p in page.items() if a not in got}
            got.update(fresh)
            if not fresh or time.time() > until:
                break
        return list(got.values())

    def search(self, word: str, until: float = float("inf")) -> list[dict]:
        """The products Amazon Now's own search finds for `word`, SEARCH_PAGES pages at most."""
        got: dict[str, dict] = {}
        off = 0
        for _ in range(SEARCH_PAGES):
            d = self.get_json("/tez/browse/searchByKeyword", {"keyword": word, "brandId": self.brand_id, "offset": off})
            r = d.get("searchResponse") or {}
            page = [p for p in r.get("products") or [] if p.get("asin")]
            for p in page:
                got.setdefault(p["asin"], p)
            m = r.get("metadata") or {}
            if not page or not m.get("hasMoreResults") or time.time() > until:
                break
            off = max(off + 1, m.get("nextOffset") or 0)
        return list(got.values())


def db_open(path: str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS items (
        id TEXT PRIMARY KEY, name TEXT, brand TEXT, qty TEXT, cat TEXT, sub TEXT,
        price REAL, mrp REAL, pct REAL, in_stock INTEGER,
        url TEXT, first_seen REAL, last_seen REAL,
        alerted_price REAL, alert_ts REAL)""")
    have = {r[1] for r in db.execute("PRAGMA table_info(items)")}
    for col, kind in (("low_price", "REAL"), ("low_ts", "REAL"), ("scans", "INTEGER DEFAULT 0")):
        if col not in have:  # price history, added 18 Dec 2026 to databases made before it
            db.execute(f"ALTER TABLE items ADD COLUMN {col} {kind}")
    db.execute("CREATE TABLE IF NOT EXISTS extra_ids (id TEXT PRIMARY KEY)")  # found on a store page or by a search
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    # as Instamart's (instamart.py): one row per stretch at the same in-stock price, not one per scan, so ~5,000
    # in-stock products x 48 scans a day stays small
    db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT, price REAL, first_ts REAL, last_ts REAL, checks INTEGER)")
    db.execute("CREATE INDEX IF NOT EXISTS runs_id ON runs (id, last_ts)")
    # near misses (user, 19 Dec 2026: log deals just under their bar, to set bars from evidence): one row per product
    # and price; bar_cat is the category whose bar applied, rule what set the bar. Report: amazon/near_miss_report.py
    db.execute("""CREATE TABLE IF NOT EXISTS near_miss (
        id TEXT, price REAL, mrp REAL, pct REAL, need REAL, rule TEXT, bar_cat TEXT, cat TEXT, sub TEXT,
        name TEXT, brand TEXT, url TEXT, first_ts REAL, seen INTEGER, last_ts REAL,
        PRIMARY KEY (id, price))""")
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
    """Instamart's wording (instamart.history_line), from in-stock prices seen before now:
    'Previous: 349 (until 1h ago), 299 (until 10d ago) | 30d low 299 / high 390 (420 checks)', or
    'Same price since 3d ago · before: ...' when today's price is the one it has been at. Empty for a new product."""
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


def load_history(db: sqlite3.Connection, item: dict) -> None:
    """item['low'], item['scans']: its lowest in-stock price over earlier scans, and how many scans saw it in stock."""
    row = db.execute("SELECT low_price, scans FROM items WHERE id=?", (item["id"],)).fetchone()
    item["low"], item["scans"] = (row[0], row[1] or 0) if row else (None, 0)


def update_history(db: sqlite3.Connection, item: dict, now: float) -> None:
    """After a scan: an in-stock price joins the history (lowest price, scan count); out of stock changes nothing."""
    if item.get("outOfStock"):
        return
    record_price(db, item["id"], item["price"], now)
    db.execute("""UPDATE items SET scans=COALESCE(scans, 0)+1,
                  low_ts=CASE WHEN low_price IS NULL OR ? < low_price THEN ? ELSE low_ts END,
                  low_price=CASE WHEN low_price IS NULL OR ? < low_price THEN ? ELSE low_price END
                  WHERE id=?""", (item["price"], now, item["price"], item["price"], item["id"]))


def seeded(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM meta WHERE k='seeded'").fetchone() is not None


def needed_pct(item: dict) -> float:
    """The % off this product needs: its category bar (lowest of its categories), raised by a brand bar, an
    imitation/novelty word (INFLATED_PCT) or a festive/pooja word (HIDDEN_PCT). A trusted brand (real MRPs) caps
    the category bar at its own."""
    cat = category_pct(item.get("places"))
    for key, pct in TRUSTED_PCT.items():
        if _starts_with_brand(item["name"], key):
            cat = min(cat, pct)
    need = max(cat, brand_pct(item))
    if INFLATED_WORDS_RE.search(item["name"]):
        need = max(need, INFLATED_PCT)
    if HIDDEN_RE.search(item["name"]):
        need = max(need, HIDDEN_PCT)
    return need


def bar_source(item: dict) -> tuple[float, str, str]:
    """(bar, rule, category) for near-miss tracking: the bar is needed_pct's, the rule is what set it ('category',
    'collection' for a product listed only in collections, 'trusted_brand', 'brand', 'imitation_word',
    'festive_word'), the category is the one whose bar applies (the lowest-bar one)."""
    places = item.get("places") or set()
    bars = []
    for root, title in places:
        r, s = _norm(root), _norm(title)
        if f"{r} > {s}" in SUB_PCT:
            bars.append((SUB_PCT[f"{r} > {s}"], f"{root} > {title}"))
        elif r and r not in COLLECTIONS:
            bars.append((CAT_PCT.get(r, DEFAULT_PCT), root))
    if bars:
        cat, where = min(bars)
        rule = "category"
    else:
        only = [(ONLY_PCT.get(f"{_norm(r)} > {_norm(t)}", ONLY_PCT.get(_norm(r), ONLY_PCT.get("default", DEFAULT_PCT))),
                 r) for r, t in places if r]
        cat, where = min(only) if only else (DEFAULT_PCT, item.get("cat") or "")
        rule = "collection" if only else "category"
    for key, pct in TRUSTED_PCT.items():
        if _starts_with_brand(item["name"], key) and pct < cat:
            cat, rule = pct, "trusted_brand"
    need = cat
    b = brand_pct(item)
    if b > need:
        need, rule = b, "brand"
    if INFLATED_WORDS_RE.search(item["name"]) and INFLATED_PCT > need:
        need, rule = INFLATED_PCT, "imitation_word"
    if HIDDEN_RE.search(item["name"]) and HIDDEN_PCT > need:
        need, rule = HIDDEN_PCT, "festive_word"
    return need, rule, where


def is_near_miss(item: dict) -> bool:
    """In stock, not a deal, and within NEAR_PCT points of its bar (trinkets over their price cap don't count: no %
    would let them through)."""
    if item.get("outOfStock") or item["discount"] <= 0 or is_deal(item):
        return False
    if TRINKET_RE.search(item["name"]) and item["price"] > TRINKET_MAX_PRICE:
        return False
    if MAX_PRICE > 0 and item["price"] > MAX_PRICE:
        return False
    return item["discount"] >= needed_pct(item) - NEAR_PCT


def note_near_miss(db: sqlite3.Connection, item: dict, now: float) -> bool:
    """Record a near miss once per product and price (later scans bump last_ts/seen and take the current bar, so a
    changed bar shows in the report). True when new."""
    need, rule, where = bar_source(item)
    cur = db.execute("UPDATE near_miss SET last_ts=?, seen=seen+1, need=?, rule=?, bar_cat=? WHERE id=? AND price=?",
                     (now, need, rule, where, item["id"], item["price"]))
    if cur.rowcount:
        return False
    db.execute("INSERT INTO near_miss (id, price, mrp, pct, need, rule, bar_cat, cat, sub, name, brand, url, first_ts, "
               "seen, last_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)",
               (item["id"], item["price"], item["mrp"], item["discount"], need, rule, where, item.get("cat") or "",
                item.get("sub") or "", item["name"], item.get("brand") or "", item.get("url") or "", now, now))
    return True


def is_deal(item: dict) -> bool:
    if item.get("outOfStock"):
        return False
    if 0 < item["price"] <= FLASH_PRICE:
        return True
    if TRINKET_RE.search(item["name"]) and item["price"] > TRINKET_MAX_PRICE:
        return False
    if MAX_PRICE > 0 and item["price"] > MAX_PRICE:
        return False
    return item["discount"] >= needed_pct(item)


def low_drop_pct(item: dict) -> float:
    """How far (%) the price is below the product's lowest in-stock price from earlier scans (0 if not below)."""
    low = item.get("low")
    return round((low - item["price"]) / low * 100) if low and item["price"] < low else 0


def is_price_low(item: dict) -> bool:
    """MRPs are often made up (18 Dec 2026 price check), so this also catches a real fall: in stock, seen in stock on
    at least LOW_MIN_SCANS earlier scans, and LOW_DROP_PCT or more below the lowest price those scans saw."""
    if item.get("outOfStock") or (item.get("scans") or 0) < LOW_MIN_SCANS:
        return False
    if TRINKET_RE.search(item["name"]) and item["price"] > TRINKET_MAX_PRICE:
        return False
    return low_drop_pct(item) >= LOW_DROP_PCT


DROP_AGAIN_PCT = 5.0
RESET_RISE_PCT = 25.0


def should_alert(db: sqlite3.Connection, item: dict) -> str | None:
    """Why this product alerts now ("mrp": clears its bar; "low": far below its own lowest price), or None.
    Again after an alert when DROP_AGAIN_PCT cheaper, OR after jumping RESET_RISE_PCT+ above alerted_price
    and dropping DROP_AGAIN_PCT+ from that peak (same rule across all 5 scanners)."""
    why = "mrp" if is_deal(item) else "low" if is_price_low(item) else None
    if not why:
        return None
    row = db.execute("SELECT alerted_price, alert_ts FROM items WHERE id=?", (item["id"],)).fetchone()
    if not row or row[0] is None:
        return why
    cut = 1 - DROP_AGAIN_PCT / 100
    if item["price"] <= row[0] * cut:
        return why
    peak_row = db.execute("SELECT MAX(price) FROM runs WHERE id=? AND last_ts>?", (item["id"], row[1] or 0)).fetchone()
    peak = peak_row[0] if peak_row else None
    if peak is not None and peak >= row[0] * (1 + RESET_RISE_PCT / 100) and item["price"] <= peak * cut:
        return why
    return None


def record(db: sqlite3.Connection, item: dict, now: float) -> None:
    db.execute("""INSERT INTO items (id, name, brand, qty, cat, sub, price, mrp, pct, in_stock, url, first_seen, last_seen)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(id) DO UPDATE SET name=excluded.name, brand=excluded.brand, qty=excluded.qty,
                  cat=excluded.cat, sub=excluded.sub, price=excluded.price, mrp=excluded.mrp, pct=excluded.pct,
                  in_stock=excluded.in_stock, url=excluded.url, last_seen=excluded.last_seen""",
               (item["id"], item["name"], item.get("brand", ""), item.get("qty", ""), item.get("cat", ""),
                item.get("sub", ""), item["price"], item["mrp"], item["discount"],
                int(not item.get("outOfStock", False)), item.get("url", ""), now, now))


def mark_alerted(db: sqlite3.Connection, item: dict, now: float) -> None:
    db.execute("UPDATE items SET alerted_price=?, alert_ts=? WHERE id=?", (item["price"], now, item["id"]))


def _rs(x: float) -> str:
    return f"{x:,.0f}" if x == int(x) else f"{x:,.2f}"


def message(item: dict, history: str = "") -> str:
    brand = item.get("brand") or item["name"].split()[0]
    lines = [
        f"{brand}|PRICE- {_rs(item['price'])}|MRP- {_rs(item['mrp'])}",
        "",
        f"{item['discount']}% Off: {item['name']}" + (f" ({item['qty']})" if item.get("qty") else ""),
        "",
    ]
    if item.get("why") == "low" and low_drop_pct(item):
        lines += [f"{low_drop_pct(item)}% below its lowest price seen before (₹{_rs(item['low'])})", ""]
    if history:  # as on Instamart's cards (user, 18 Dec 2026)
        lines += [history, ""]
    lines += [
        f"Amazon Now ({item.get('sub') or item.get('cat') or '?'})",
        "",
        item["url"],
    ]
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    import telegram_keys
    tok, chat, _ = telegram_keys.telegram_target(telegram_keys.env_file())
    if MODE != "send" or not (tok and chat):
        slog.info("az_telegram_off", mode=MODE, configured=bool(tok and chat), text=text[:300])
        return MODE != "send"
    text = telegram_keys.city_label(text)
    for attempt in range(2):
        try:
            r = httpx.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                           json={"chat_id": chat, "text": text, "disable_web_page_preview": False}, timeout=15)
            if r.status_code == 200:
                telegram_keys.mirror_deal(tok, chat, text, slog)
                return True
            slog.warn("az_telegram_error", status=r.status_code, reply=r.text[:200])
            if r.status_code != 429 and r.status_code < 500:
                return False
        except Exception as e:
            slog.warn("az_telegram_error", error=type(e).__name__)
        if attempt == 0:
            time.sleep(5)
    return False


LAST_PROGRESS = [time.time()]

# ---- products that sit in no category list: the home page's store pages and searches (25 Dec 2026) ----
# A test of 477 searches found 682 buyable products the scanner had never seen, 84 of them deals. About 90 were on
# store pages the home page links to (Christmas Store: 74 of 295), whose own route returns more than the category
# route does; the rest only in search. User: "yes, build both the store pages and searches ... Or also set a higher
# bar for Christmas and decor items".
EXTRA_ON = os.getenv("AZ_EXTRA", "true").lower() in ("true", "1", "yes")
EXTRA_MAX_S = float(os.getenv("AZ_EXTRA_MAX_S", "360"))
EXTRA_KEEP_S = 3 * 3600  # a product found this way counts as gone only after this long unseen (a word runs hourly)
SEARCH_PAGES = 8
SEARCH_PARTS = 2  # a scan searches 1/SEARCH_PARTS of the words, the next scan the next part
STORE_LINK_RE = re.compile(r"/browse/explore/collection/?\?([^\"\\ <>]+)")
FESTIVE_RE = re.compile(r"\b(christmas|x-?mas|santa|reindeer|snow(?:man|flake)?|jingle|baubles?|ornaments?|wreath|"
                        r"tree topper|decorations?|decorative|d[eé]cor|garland|showpiece|idol|figurine|balloons?)\b", re.I)
# Amazon's own product group -> the category whose bar applies. A group not named here takes "Home Lifestyle"'s.
GROUP_CATEGORY = {
    "grocery": "Grocery (search)", "pantry": "Grocery (search)", "health_and_beauty": "Health (search)",
    "beauty": "Beauty & Makeup", "prestige_beauty": "Beauty & Makeup", "kitchen": "Kitchen Utilities",
    "toy": "Kids Zone", "office_product": "Stationery & Books", "book": "Stationery & Books",
    "pet_products": "Pet Supplies", "baby_product": "Baby Care", "apparel": "Fashion Store", "jewelry": "Fashion Store",
    "shoes": "Fashion Store", "watch": "Fashion Store", "ce": "Electronics Store", "wireless": "Electronics Store",
    "pc": "Electronics Store", "photo": "Electronics Store", "automotive": "Vehicle Accessories",
    "sports": "Sports Zone", "home_improvement": "Hardware & Electricals",
}
FOOD = "Grocery (search)"


def _load_searches() -> list[str]:
    try:
        return json.loads((Path(__file__).resolve().parent / "amazon_searches.json").read_text(encoding="utf-8"))["words"]
    except (OSError, ValueError, KeyError):
        slog.warn("az_searches_missing", why="no searches this scan")
        return []


SEARCHES = _load_searches()


def store_links(text: str) -> dict[str, str]:
    """The store pages a home page or widget reply links to: node id -> title."""
    text = html.unescape(re.sub(r"\\+u0026", "&", text))
    out = {}
    for q in STORE_LINK_RE.findall(text):
        kv = dict(up.parse_qsl(q))
        title = up.unquote(kv.get("title") or "").strip()
        if kv.get("nodeId", "").isdigit() and "terms" not in title.lower():
            out.setdefault(kv["nodeId"], title or "Store")
    return out


def _asin_dicts(o, out: dict) -> dict:
    if isinstance(o, dict):
        if o.get("asin") and o.get("title"):
            out.setdefault(o["asin"], o)
        for v in o.values():
            _asin_dicts(v, out)
    elif isinstance(o, list):
        for v in o:
            _asin_dicts(v, out)
    return out


def extra_category(p: dict) -> str:
    """The category whose bar a product found only on a store page or by a search takes. Christmas and decor items
    need the festive bar, whatever group Amazon files them in, except food."""
    group = ((p.get("productCategory") or {}).get("websiteDisplayGroup") or "").replace("_display_on_website", "")
    cat = GROUP_CATEGORY.get(group, "Home Lifestyle")
    return "Christmas & Decor" if cat != FOOD and FESTIVE_RE.search(p.get("title") or "") else cat


def read_extra(store, part: int, until: float, on_products) -> dict:
    """Read the store pages, then this scan's share of the searches. on_products(products, where) runs in this thread
    after each. Whatever goes wrong, the category scan's results stand: it reports, and never raises."""
    st = {"store_pages": 0, "searches": 0, "extra_skipped": 0}
    jobs = [("store", n, t) for n, t in getattr(store, "stores", {}).items()]
    jobs += [("search", w, "Search: " + w) for w in SEARCHES[part % SEARCH_PARTS::SEARCH_PARTS]]

    def read(job):
        if time.time() > until:
            return None
        return store.read_store(job[1], until) if job[0] == "store" else store.search(job[1], until)

    with ThreadPoolExecutor(WORKERS) as ex:
        pending = {ex.submit(read, j): j for j in jobs}
        for f in as_completed(pending):
            kind, _, where = pending[f]
            LAST_PROGRESS[0] = time.time()
            if f.cancelled():
                st["extra_skipped"] += 1
                continue
            try:
                prods = f.result()
            except Exception as e:
                st["extra_skipped"] += 1
                slog.warn("az_extra_failed", kind=kind, where=where, error=f"{type(e).__name__}: {str(e)[:100]}")
                if isinstance(e, Blocked):
                    until = 0.0  # Amazon wants a rest: the jobs not started yet return at once
                continue
            if prods is None:
                st["extra_skipped"] += 1
                continue
            st["store_pages" if kind == "store" else "searches"] += 1
            on_products(prods, where)
    return st


def crawl(store: AmazonNow, seeds: list[str], expand: bool = True, workers: int = WORKERS, on_category=None,
          until: float | None = None, usual: dict[str, int] | None = None):
    """Read every category reachable from `seeds` (their trees too, when `expand`). Returns
    (products by asin, label by asin, places by asin, stats). A product's label is a subcategory of a real
    category when it has one (else of a collection, else the first category it was seen in); its places are every
    category it was listed in, for its discount bar. `on_category(asins, prods, label, places)` runs (in this
    thread) after each category, with what is known so far."""
    info: dict[str, tuple[str, str, bool]] = {}  # node -> (top-level title, title, is a leaf)
    prods: dict[str, dict] = {}
    label: dict[str, tuple[str, str, int]] = {}  # asin -> (cat, sub, rank: see below)
    places: dict[str, set] = {}  # asin -> every (top-level title, category title) it was listed in
    st = {"categories": 0, "categories_empty": 0, "categories_capped": 0, "categories_failed": 0}
    listed: dict[str, set] = {}  # node -> its asins
    queued = set(seeds)

    def learn(n: dict, root: str) -> None:
        nid = str(n.get("nodeId") or "")
        if not nid:
            return
        kids = n.get("children") or []
        info.setdefault(nid, (root, (n.get("title") or n.get("name") or "").strip(), not kids))
        for k in kids:
            learn(k, root)

    suspect: set[str] = set()  # lists read while Amazon was throttling: they may have been cut short

    def read(node: str):
        before = store.throttled
        try:
            return store.read_category(node)
        finally:
            if store.throttled != before:
                suspect.add(node)

    def read_all(nodes, limit: float | None = None) -> Blocked | None:
        """Read `nodes` and, when `expand`, every category their trees add. Starts nothing new after `limit`."""
        with ThreadPoolExecutor(workers) as ex:
            pending = {ex.submit(read, s): s for s in nodes}
            blocked = None
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for f in done:
                    node = pending.pop(f)
                    LAST_PROGRESS[0] = time.time()
                    if f.cancelled():
                        continue
                    try:
                        items, tree, capped = f.result()
                    except Blocked as e:
                        blocked = blocked or e
                        st["categories_failed"] += 1
                        continue
                    except Exception as e:  # an unexpected answer shape: skip this category, keep the pass
                        st["categories_failed"] += 1
                        slog.warn("az_category_failed", node=node, error=f"{type(e).__name__}: {str(e)[:120]}")
                        continue
                    listed[node] = listed.get(node, set()) | {p["asin"] for p in items}
                    st["categories"] = len(listed)
                    if items and st["categories"] % 50 == 0:
                        slog.info("az_progress", categories=st["categories"], queued=len(pending), products=len(prods),
                                  requests=store.requests, throttled=store.throttled)
                    if capped:
                        st["categories_capped"] += 1
                        slog.warn("az_category_capped", node=node, items=len(items), why=f"still products at page {PAGE_CAP}")
                    for t in tree:
                        learn(t, (t.get("title") or "").strip())
                    root, title, leaf = info.get(node, ("", "", False))
                    # label: a subcategory of a real category beats one of a collection, which beats anything else
                    rank = (2 if leaf else 1 if node in info else 0) + (3 if _norm(root) not in COLLECTIONS else 0)
                    before = len(prods)
                    for p in items:
                        a = p["asin"]
                        prods.setdefault(a, p)
                        places.setdefault(a, set()).add((root, title))
                        if a not in label or rank > label[a][2]:
                            label[a] = (root or "Other", title if title != root else "", rank)
                    # one line per category, as Instamart and Zepto log each subcategory
                    slog.info("az_category", n=st["categories"], cat=root or "?", sub=title if title != root else "",
                              node=node, items=len(items),
                              in_stock=sum(in_stock(p) for p in items),
                              new=len(prods) - before, total=len(prods))
                    if on_category and items:
                        on_category({p["asin"] for p in items}, prods, label, places)
                    late = limit is not None and time.time() > limit
                    if expand and not blocked and not late:
                        for nid in info:
                            if nid not in queued:
                                queued.add(nid)
                                pending[ex.submit(read, nid)] = nid
                if blocked or (limit is not None and time.time() > limit):  # let the in-flight calls finish, start none
                    for f in list(pending):
                        f.cancel()
        return blocked

    blocked = read_all(seeds)
    empty = lambda: [n for n, asins in listed.items() if not asins]
    st["categories_reread"] = 0
    st["lists_retried"], still_short = 0, []
    if expand and not blocked:
        blocked = reread_empty(read_all, empty, suspect, listed, st, until)
        if not blocked and len(empty()) <= EMPTY_MAX:
            blocked, still_short = retry_short(read_all, listed, usual or {}, st, until)
    # Amazon was struggling and some lists never came back whole: their products may still be on sale
    st["lists_short"] = len(still_short) if store.throttled else 0
    store.list_counts = {n: len(asins) for n, asins in listed.items()}
    if st["lists_short"]:  # keep the usual count of those, so the next scan can tell they are short
        store.list_counts.update({n: usual[n] for n in still_short if usual and n in usual})
    st["categories_empty"] = len(empty())
    if expand and st["categories_empty"] > EMPTY_MAX:
        st["incomplete"] = True
        slog.warn("az_incomplete", empty=st["categories_empty"], lists=len(listed),
                  why="Amazon kept returning empty lists until the time ran out")
    st["blocked"] = str(blocked) if blocked else None
    store.quick = quick_nodes(listed, info)
    return prods, label, places, st


def reread_empty(read_all, empty, suspect: set, listed: dict, st: dict, until: float | None) -> Blocked | None:
    """User, 23 Dec 2026: "if far more lists than usual come back empty, wait a minute or two and read those again".
    About 23 of 521 lists are always empty; on 21 Dec (5:30 PM) and 23 Dec (5 AM) Amazon answered 503 or with empty
    lists for 6-7 minutes and most of the store was missed. So above EMPTY_MAX: wait, try a few lists that are never
    empty, and once most of those have products again read every empty list, and every one read during throttling."""
    limit = until if until is not None else time.time() + 900
    top = set(SEED_NODES[:57])  # the top-level categories
    for wait_s in EMPTY_WAITS_S:
        nodes = empty()
        if len(nodes) <= EMPTY_MAX:
            return None
        if time.time() + wait_s > limit:
            break
        slog.warn("az_empty_lists", empty=len(nodes), lists=len(listed), wait_s=wait_s)
        LAST_PROGRESS[0] = time.time()
        time.sleep(wait_s)
        probe = ([n for n in nodes if n in top] or nodes)[:6]
        if blocked := read_all(probe, limit):
            return blocked
        back = sum(bool(listed.get(n)) for n in probe)
        if back * 2 < len(probe):
            continue  # still down
        again = [n for n in dict.fromkeys(empty() + sorted(suspect)) if n not in probe or not listed.get(n)]
        suspect.clear()
        slog.info("az_reread", lists=len(again))
        st["categories_reread"] += len(again) + len(probe)
        if blocked := read_all(again, limit):
            return blocked
    return None


def retry_short(read_all, listed: dict, usual: dict[str, int], st: dict, until: float | None):
    """User, 23 Dec 2026: retry a list that comes back empty, 3 times at most, a few seconds apart. In 42 normal scans
    20 lists were always empty, and some lists came back cut short (208, 22, 206 products), so a list is read again when
    it has under SHORT_PART of its products in the last good scan, or is empty and new. Returns (blocked, still short)."""
    def short() -> list[str]:
        return [n for n, asins in listed.items()
                if (len(asins) < SHORT_PART * usual[n] if n in usual else not asins)]
    limit = min(time.time() + RETRY_MAX_S, until if until is not None else float("inf"))
    nodes = first = short()
    for wait_s in RETRY_WAITS_S:
        if not nodes or time.time() + wait_s > limit:
            break
        LAST_PROGRESS[0] = time.time()
        time.sleep(wait_s)
        st["lists_retried"] += len(nodes)
        if blocked := read_all(nodes, limit):
            return blocked, short()
        nodes = short()
    if first:
        slog.info("az_retry", lists=len(first), recovered=len(set(first) - set(nodes)), still_short=len(nodes))
    return None, nodes


def quick_nodes(listed: dict[str, set], info: dict) -> list[str]:
    """The lists the quick checks read: those without a category title, and QUICK_LISTS' own pages. Smallest first, a
    list whose products are all in the others is dropped (Amazon repeats some lists under two ids)."""
    nodes = []
    for n, asins in listed.items():
        root, title, _ = info.get(n, ("", "", False))
        if asins and (not root or (_norm(root) in QUICK_LISTS and title == root)):
            nodes.append(n)
    count = collections.Counter(a for n in nodes for a in listed[n])
    for n in sorted(nodes, key=lambda n: (len(listed[n]), n)):
        if all(count[a] > 1 for a in listed[n]):
            nodes.remove(n)
            count.subtract(listed[n])
    return nodes


def send_deal(db: sqlite3.Connection, item: dict, now: float, send, stats: dict, sent_now: set) -> None:
    """Send `item` if it is a deal: its history line is from before this scan's price joins it."""
    why = item["why"] = should_alert(db, item)
    if not why:
        return
    history = history_line(db, item["id"], now, item["price"])
    record(db, item, now)  # the row must exist for mark_alerted
    stats["deals"] += 1
    stats["price_lows"] += why == "low"
    slog.info("az_deal", why=why, pct=item["discount"], need=needed_pct(item), price=item["price"],
              mrp=item["mrp"], low=item["low"], below_low_pct=low_drop_pct(item) or None, cat=item["cat"],
              sub=item["sub"], brand=item["brand"], title=item["name"][:80], url=item["url"])
    if send(message(item, history)):
        # 19 Dec 2026 audit: a dry run marked its 142 listed deals as sent, so 30 real ones were never sent once
        # alerts were on. Only a real send marks a product now; a dry run just lists.
        if MODE == "send":
            mark_alerted(db, item, now)
        sent_now.add(item["id"])
        stats["sent"] += 1
    else:
        stats["errors"] += 1
    db.commit()


def quick_checks(db: sqlite3.Connection, store: AmazonNow, until: float, send=send_telegram,
                 gap_s: float = QUICK_GAP_S) -> dict:
    """After a full scan: read the deal lists again, at once and then every `gap_s` seconds and send new deals, starting no round that
    could still be running at `until`. A product takes the categories the full scan found for it. One the full scan
    never saw has no known category, so it needs SURE_PCT; the next full scan decides on the rest. Stops at the first
    throttle or bot check: the next full scan matters more. Prices do not join the history (that is per full scan)."""
    stats = {"rounds": 0, "deals": 0, "price_lows": 0, "sent": 0, "errors": 0}
    nodes, label, places = store.quick, store.label, store.places
    sent_now = set(store.sent_now)
    throttled, asked, took = store.throttled, store.requests, 0.0
    next_at = time.time() if nodes and gap_s > 0 else until  # the first round at once: these lists were read first
    with ThreadPoolExecutor(WORKERS) as ex:
        # 1.5x the last round, or 120 s before the first
        while next_at + max(took * 1.5, 0 if stats["rounds"] else min(120, gap_s)) < until:
            time.sleep(max(0.0, next_at - time.time()))
            t = time.time()
            futures = [ex.submit(store.read_category, n, True) for n in nodes]
            seen: set[str] = set()
            for f in futures:
                try:
                    prods, _, _ = f.result()
                except Blocked as e:
                    stats["stopped"] = str(e)[:80]
                    continue
                except Exception as e:
                    slog.warn("az_quick_list_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
                    continue
                LAST_PROGRESS[0] = now = time.time()
                for p in prods:
                    asin = p["asin"]
                    if asin in seen or asin in sent_now:
                        continue
                    seen.add(asin)
                    item = parse_product(p)
                    if not item or item["outOfStock"] or (asin not in places and item["discount"] < SURE_PCT):
                        continue
                    item["cat"], item["sub"] = label[asin][:2] if asin in label else ("Other", "")
                    item["places"] = places.get(asin, set())
                    load_history(db, item)
                    send_deal(db, item, now, send, stats, sent_now)
            stats["rounds"] += 1
            took = time.time() - t
            slog.info("az_quick_round", n=stats["rounds"], lists=len(nodes), products=len(seen),
                      sent=stats["sent"], elapsed_s=round(took))
            if stats.get("stopped") or store.throttled > throttled:
                stats.setdefault("stopped", "throttled")
                break
            next_at = max(t + gap_s, time.time())
    stats["requests"] = store.requests - asked
    slog.info("az_quick_done", lists=len(nodes), **stats)
    return stats


def run_once(db: sqlite3.Connection, store: AmazonNow | None = None, send=send_telegram,
             only: list[str] | None = None, until: float | None = None) -> dict:
    """One whole pass over the store. `only`: category ids to limit a test run to (their trees are not followed)."""
    t0 = time.time()
    store = store or AmazonNow()
    stats = {"items": 0, "in_stock": 0, "deals": 0, "price_lows": 0, "sent": 0, "errors": 0}
    if MODE == "send" and not db.execute("SELECT 1 FROM meta WHERE k='dry_run_marks_cleared'").fetchone():
        # once: re-arm the deals the 18 Dec 2026 dry run (7:51-8:03 PM IST) marked as sent without sending, so the
        # ones that still pass are sent now
        n = db.execute("UPDATE items SET alerted_price=NULL, alert_ts=NULL WHERE alert_ts BETWEEN 1797603000 AND "
                       "1797605000").rowcount
        db.execute("INSERT OR REPLACE INTO meta VALUES ('dry_run_marks_cleared', ?)", (str(n),))
        db.commit()
        slog.info("az_dry_run_marks_cleared", products=n)
    is_seeded = seeded(db)
    if MODE != "send":
        slog.info("az_dry_run", why="alerts are listed in the log as az_deal, nothing is sent")

    try:
        store.find_store()
        if only:
            seeds = [s for s in only if s.isdigit()]
        else:
            seeds = sorted(set(SEED_NODES) | store.home_nodes | store.storefront_nodes())
    except Blocked as e:
        slog.error("az_blocked", why=str(e) + ": run amazon_login.py again and refresh AZ_COOKIE")
        stats["blocked"] = True
        slog.info("az_run_done", **stats, requests=store.requests, elapsed_s=round(time.time() - t0))
        return stats
    slog.info("az_session", store_found=True, seeds=len(seeds), rps=1 / store.gap if store.gap else "max",
              workers=WORKERS)

    sent_now: set[str] = set()  # alerted during the crawl

    def alert(item: dict, now: float) -> None:
        send_deal(db, item, now, send, stats, sent_now)

    def on_category(asins, prods, label, places) -> None:
        """User, 18 Dec 2026: "Why does Amazon now scanner doesn't send alert as soon as it's found!". A product's bar
        is the lowest of the categories it is in, so it can only fall as more of them are read: one that passes with
        the categories read so far passes at the end too, and is sent now. One that doesn't is checked again each
        time it turns up in another category. Until one of its categories gives a bar (one seen only in a
        collection so far would get the default), it waits for the end-of-scan check, unless it is SURE_PCT off
        (brand and keyword bars still apply)."""
        now = time.time()
        for asin in asins:
            if asin in sent_now:
                continue
            item = parse_product(prods[asin])
            if not item or item["outOfStock"]:
                continue
            if not _category_bars(places.get(asin)) and item["discount"] < SURE_PCT:
                continue
            item["cat"], item["sub"] = label[asin][0], label[asin][1]
            item["places"] = places.get(asin, set())
            load_history(db, item)
            alert(item, now)

    row = db.execute("SELECT v FROM meta WHERE k='list_counts'").fetchone()
    usual = json.loads(row[0]) if row else {}  # list -> its products in the last good scan
    near, near_cats = {"seen": 0, "new": 0}, collections.Counter()

    def near_miss(item: dict, now: float) -> None:
        if is_near_miss(item):
            near["seen"] += 1
            if note_near_miss(db, item, now):
                near["new"] += 1
                near_cats[bar_source(item)[2]] += 1
    raw, label, places, cst = crawl(store, seeds, expand=not only, on_category=on_category,
                                     until=until, usual=usual)
    stats.update({k: v for k, v in cst.items() if k != "blocked"})
    store.label, store.places, store.sent_now = label, places, sent_now  # for quick_checks
    now = time.time()
    for asin, p in raw.items():
        item = parse_product(p)
        if not item:
            continue
        item["cat"], item["sub"] = label[asin][0], label[asin][1]
        item["places"] = places.get(asin, set())
        stats["items"] += 1
        stats["in_stock"] += not item["outOfStock"]
        load_history(db, item)
        if asin not in sent_now:  # a last check with every category known (also retries a send that failed)
            alert(item, now)
        if not only:
            near_miss(item, now)
        record(db, item, now)
        update_history(db, item, now)
    if EXTRA_ON and not only and stats["items"] and not cst["blocked"] and not cst.get("incomplete"):
        db.commit()
        row = db.execute("SELECT v FROM meta WHERE k='search_part'").fetchone()
        part, extra = int(row[0]) if row else 0, set()

        def on_products(prods, where) -> None:
            at = time.time()
            for p in prods:
                asin = p["asin"]
                item = parse_product(p)
                if not item or asin in raw or asin in extra:  # the lists already gave it, with its real categories
                    continue
                extra.add(asin)
                item["cat"], item["sub"] = extra_category(p), where
                item["places"] = {(item["cat"], where)}
                label[asin], places[asin] = (item["cat"], where, 0), item["places"]  # for quick_checks
                load_history(db, item)
                alert(item, at)
                near_miss(item, at)
                record(db, item, at)
                db.execute("INSERT OR IGNORE INTO extra_ids VALUES (?)", (asin,))
                update_history(db, item, at)
            db.commit()

        t1 = time.time()
        stats.update(read_extra(store, part, min(t1 + EXTRA_MAX_S, until - 60 if until else float("inf")), on_products))
        stats["extra_items"], stats["extra_s"] = len(extra), round(time.time() - t1)
        db.execute("INSERT OR REPLACE INTO meta VALUES ('search_part', ?)", (str((part + 1) % SEARCH_PARTS),))
    prune_history(db, now)
    db.execute("DELETE FROM near_miss WHERE last_ts < ?", (now - NEAR_DAYS * 86400,))
    db.commit()
    if not only:
        slog.info("az_near_miss_summary", new=near["new"], in_stock_now=near["seen"], within_pct=NEAR_PCT,
                  by_category=",".join(f"{c}:{n}" for c, n in near_cats.most_common(12)) or "none")

    stats["requests"], stats["throttled"] = store.requests, store.throttled
    stats["cookies_renewed"] = ",".join(sorted(store.renewed)) or "none"  # names only, never values
    if cst["blocked"]:
        stats["blocked"] = True
        slog.error("az_blocked", why=cst["blocked"] + ": run amazon_login.py again and refresh AZ_COOKIE")
    ok = not cst["blocked"] and stats["items"] and not stats["errors"]
    whole = ok and not only and not stats.get("categories_failed") and not stats.get("incomplete")
    if whole:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('list_counts', ?)", (json.dumps(store.list_counts),))
        db.commit()
    if whole and not stats.get("lists_short"):
        # a product no longer listed anywhere can't be bought: it stops counting as in stock (19 Dec 2026 audit:
        # 137 unlisted products were still marked in stock)
        # (one found on a store page or by a search is not looked for in every scan: see EXTRA_KEEP_S)
        gone = db.execute("UPDATE items SET in_stock=0 WHERE last_seen < ? AND in_stock=1 AND (last_seen < ? OR id NOT IN "
                          "(SELECT id FROM extra_ids))", (t0, t0 - EXTRA_KEEP_S)).rowcount
        db.commit()
        if gone:
            slog.info("az_unlisted", products=gone)
    if not is_seeded and ok and not only and MODE == "send":  # a dry run is not the first pass: it marks nothing
        db.execute("INSERT OR REPLACE INTO meta VALUES ('seeded', ?)", (str(int(t0)),))
        db.commit()
        slog.info("az_seeded", items=stats["items"])
    slog.info("az_run_done", **stats, elapsed_s=round(time.time() - t0))
    return stats
