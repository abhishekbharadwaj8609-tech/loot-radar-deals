"""Flipkart Minutes hyperlocal deals scanner.

Uses Flipkart's Rome browse API (modeled on MIT-licensed jairaj26/flipkart-minutes-deals):
  POST https://1.rome.api.flipkart.com/api/4/page/fetch?cacheFirst=false
Plain httpx (no browser required during scanning). Requires FLIPKART_COOKIE (pinned to your delivery
location with Flipkart Minutes open) because uncookied requests redirect to HYPERLOCAL_PREVIEW_PAGE.
Run `python flipkart/flipkart_login.py` once on your PC to save ~/.flipkart/cookie.txt (and optionally
upload FLIPKART_COOKIE to GitHub Secrets with --github OWNER/REPO).

Never logs cookies, tokens, pincode, or exact coordinates.
"""
import concurrent.futures
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse as up
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent.parent  # repo root
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "shared"))
import logger as slog  # noqa: E402

MODE = os.getenv("FK_MODE", "log")
USE_BROWSER = os.getenv("FK_USE_BROWSER", "true").lower() in ("true", "1", "yes")
WORKERS = int(os.getenv("FK_WORKERS", "5"))
MAX_PAGES = int(os.getenv("FK_MAX_PAGES", "10"))
STOP_MARGIN = float(os.getenv("FK_STOP_MARGIN", "5"))
DROP_AGAIN_PCT = float(os.getenv("FK_DROP_AGAIN_PCT", "5"))
RESET_RISE_PCT = float(os.getenv("FK_RESET_RISE_PCT", "25"))
NEAR_PCT = float(os.getenv("FK_NEAR_PCT", "15"))
NEAR_DAYS = 30
PARALLEL = int(os.getenv("FK_PARALLEL", "10"))  # lists read at the same time in the browser
DEPARTMENTS_ON = os.getenv("FK_DEPARTMENTS", "true").lower() in ("true", "1", "yes")
SCAN_MAX_S = float(os.getenv("FK_SCAN_MAX_S", "1020"))  # stop starting new pages after this long, so the database is saved
JOB_MAX_S = float(os.getenv("FK_JOB_MAX_S", "1500"))  # the same, from the start of the GitHub job (FK_JOB_START)
DEPT_MAX_PAGES = 400
MAX_PRICE = float(os.getenv("FK_MAX_PRICE", "0"))
ENABLE_PRICE_ERROR = os.getenv("FK_PRICE_ERROR_SCAN", "true").lower() in ("true", "1", "yes")
DISCOVER_SUBS = os.getenv("FK_DISCOVER_SUBS", "true").lower() in ("true", "1", "yes")
DISCOVER_TABS = os.getenv("FK_DISCOVER_TABS", "true").lower() in ("true", "1", "yes")
HISTORY_DAYS = 30
DB_PATH = str(BASE / "data" / "flipkart.db")
ROME_API_URL = "https://1.rome.api.flipkart.com/api/4/page/fetch?cacheFirst=false"
ORIGIN = "https://www.flipkart.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
X_UA = ("Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Edg/153.0.0.0 Mobile Safari/537.36 FKUA/msite/0.0.4/msite/Mobile")
DEFAULT_HEADERS = {
    "accept": "*/*",
    "accept-language": "en-US,en;q=0.9",
    "content-type": "application/json",
    "flipkart_secure": "true",
    "user-agent": UA,
    "x-user-agent": X_UA,
    "origin": ORIGIN,
    "referer": ORIGIN + "/",
}

TRINKET_RE = re.compile(
    r"\b(?:bracelets?|anklets?|diyas?|pooja|puja|rakhi|earrings?|studs?|jhumkas?|nose\s*rings?|necklace|pendant|bangle|"
    r"keychains?|cables?|mouse\s*pads?|agarbatti|incense|camphor|havan|dhoop|batti)\b", re.I)
STRING_LIGHTS_RE = re.compile(r"\bstring\s+(?:fairy\s+)?lights?\b|\bfairy\s+lights?\b", re.I)
BEDDING_RE = re.compile(r"\bbed\s*sheets?\b", re.I)
PHONE_CASE_RE = re.compile(
    r"\b(back\s*cover|phone\s*case|tempered\s*glass|camera\s*lens\s*protector|screen\s*protector|"
    r"mobile\s*pouch|silicone\s*case|flip\s*cover|mobile\s*skin|bumper\s*case)\b", re.I)
PHONE_ACC_PAIR_1 = re.compile(r"\b(cover|case|glass|protector|pouch|sleeve|skin)\b", re.I)
PHONE_ACC_PAIR_2 = re.compile(
    r"\b(iphone|galaxy|samsung|redmi|oneplus|realme|vivo|oppo|pixel|moto|xiaomi|iqoo|apple|ipad|airpods)\b", re.I)
_LIGHTING = re.compile(
    r"\b(?:bulb|bulbs|batten|battens|tubelight|tube\s*light|b22|e27|e14|cfl|night\s*lamp|led\s*light|"
    r"spot\s*light|downlight|string\s*light|fairy\s*light|strip\s*light|rope\s*light)\b", re.I)


def location() -> tuple[str, str]:
    lat = (os.getenv("FK_LAT") or os.getenv("BLINKIT_LAT") or os.getenv("IM_LAT") or "").strip()
    lon = (os.getenv("FK_LON") or os.getenv("BLINKIT_LON") or os.getenv("IM_LNG") or "").strip()
    return lat, lon


def pincode() -> int:
    raw = (os.getenv("FK_PINCODE") or os.getenv("PINCODE") or "").strip()
    return int(raw) if raw.isdigit() and len(raw) == 6 else 0


def cookie_file() -> Path:
    return Path(os.getenv("FK_COOKIE_FILE") or Path.home() / ".flipkart" / "cookie.txt")


def load_cookie() -> str:
    """Read FLIPKART_COOKIE from env, else lazily from ~/.flipkart/cookie.txt (never at import time)."""
    ck = os.getenv("FLIPKART_COOKIE", "").strip()
    if ck:
        return ck
    p = cookie_file()
    try:
        return p.read_text(encoding="utf-8").strip() if p.is_file() else ""
    except OSError:
        return ""


def _pattern(key: str) -> re.Pattern:
    p = re.escape(key.strip().lower())
    p = p.replace(r"\@", r"[\s@]+").replace(r"\-", r"[\s\-]+").replace(r"\&", r"(?:&|and)").replace(r"\ ", r"[\s\-_]+")
    return re.compile(rf"(^|[^a-zA-Z0-9]){p}([^a-zA-Z0-9]|$)", re.I)


def _load_thresholds():
    cats, default, flash, trinket_max, trusted_cap = {}, 70.0, 5.0, 15.0, 70.0
    brands, brand_caps, ex_kws, ex_brands, sources, store_tabs, trusted, departments = {}, {}, [], [], [], [], [], []
    try:
        f = json.loads((HERE / "flipkart_thresholds.json").read_text(encoding="utf-8"))
        default = float(f.get("default", 70))
        flash = float(f.get("flash_price", 5))
        trinket_max = float(f.get("trinket_max_price", 15))
        trusted_cap = float(f.get("trusted_cap", 70))
        cats = {k.strip().lower(): float(v) for k, v in f.get("categories", {}).items() if k.strip()}
        ex_kws = [k.strip().lower() for k in f.get("excluded_keywords", []) if k.strip()]
        ex_brands = [b.strip().lower() for b in f.get("excluded_brands", []) if b.strip()]
        sources = list(f.get("sources", []))
        store_tabs = list(f.get("store_tabs", []))
        departments = list(f.get("departments", []))
        trusted = [b.strip() for b in f.get("trusted_brands", []) if b.strip()]
        for k, v in f.get("brands", {}).items():
            if k.strip():
                brands[k.strip()] = max(float(v), brands.get(k.strip(), 0.0))
    except (OSError, ValueError):
        slog.warn("fk_thresholds_missing", why="using defaults")
    try:
        im = json.loads((BASE / "instamart" / "thresholds.json").read_text(encoding="utf-8"))
        for k, v in im.get("brands", {}).items():
            if k.strip():
                brands[k.strip()] = max(float(v), brands.get(k.strip(), 0.0))
        for k, v in im.get("brand_max_prices", {}).items():
            if k.strip():
                brand_caps[k.strip()] = float(v)
    except (OSError, ValueError):
        pass
    compiled_brands = sorted(((k, v, _pattern(k)) for k, v in brands.items()), key=lambda x: -len(x[0]))
    compiled_caps = [(k, v, _pattern(k)) for k, v in brand_caps.items()]
    compiled_trusted = [(k, _pattern(k)) for k in trusted]
    return (cats, default, flash, trinket_max, trusted_cap, compiled_brands, compiled_caps,
            compiled_trusted, ex_kws, ex_brands, sources, store_tabs, departments)


(CAT_PCT, DEFAULT_PCT, FLASH_PRICE, TRINKET_MAX_PRICE, TRUSTED_CAP,
 _BRANDS, _CAPS, _TRUSTED, EXCLUDED_KEYWORDS, EXCLUDED_BRANDS, SOURCES, STORE_TABS, DEPARTMENTS) = _load_thresholds()
# Word-boundary patterns (allowing simple plurals) so "rice" doesn't match "Price" or "fresh" match "Fresheners".
_CAT_PATTERNS = [(k, v, re.compile(rf"(?<![a-z0-9]){re.escape(k)}(?:e?s)?(?![a-z0-9])")) for k, v in CAT_PCT.items()]


class Blocked(Exception):
    """Redirected to HYPERLOCAL_PREVIEW_PAGE (missing/expired cookie), HTTP 403/429 block, or invalid reply."""


def extract_title_from_url(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"/([a-z0-9][a-z0-9-]+[a-z0-9])/p/(?:itm|[a-z0-9]+)", url, re.I)
    if m and len(m.group(1)) > 3:
        return m.group(1).replace("-", " ").strip().title()
    return ""


def extract_price(val) -> int:
    if not val:
        return 0
    if isinstance(val, (int, float)):
        return int(val) if val > 0 else 0
    if isinstance(val, str):
        m = re.search(r"\d+", val.replace(",", ""))
        return int(m.group(0)) if m else 0
    if isinstance(val, dict):
        for k in ("text", "defaultValue"):
            if val.get(k) is not None:
                p = extract_price(val[k])
                if p > 0:
                    return p
        params = val.get("params")
        if isinstance(params, dict):
            p = extract_price(params.get("defaultValue") or params.get("price"))
            if p > 0:
                return p
        if "value" in val:
            p = extract_price(val["value"])
            if p > 0:
                return p
        for state in ("UNLOCKED", "LOCKED"):
            if state in val:
                p = extract_price(val[state])
                if p > 0:
                    return p
        tr = val.get("tracking")
        if isinstance(tr, dict):
            p = extract_price(tr.get("fsp") or tr.get("mrp"))
            if p > 0:
                return p
    return 0


def sanitize_page_uri(uri: str) -> str:
    if not uri:
        return ""
    u = uri
    if u.startswith("http"):
        parsed = up.urlparse(u)
        u = parsed.path + ("?" + parsed.query if parsed.query else "")
    return re.sub(r"([?&]sid=)([^&]+)", lambda m: m.group(1) + m.group(2).replace("/", "%2F"), u)


def build_page_uri(base_uri: str, page_num: int) -> str:
    if not base_uri:
        return ""
    parsed = up.urlparse(base_uri)
    qs = up.parse_qs(parsed.query)
    qs["page"] = [str(page_num)]
    qs.setdefault("marketplace", ["HYPERLOCAL"])
    if "sort" not in qs:
        qs["sort"] = ["discount"]
    new_q = up.urlencode(qs, doseq=True)
    return sanitize_page_uri(up.urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_q, parsed.fragment)))


def build_product_link(base_lnk: str, cval: dict | None = None, stepper_action: dict | None = None) -> str:
    if not base_lnk:
        return ""
    if not base_lnk.startswith("http"):
        base_lnk = ORIGIN + base_lnk
    cval = cval or {}
    sa = stepper_action or {}
    sp, st = sa.get("params") or {}, sa.get("tracking") or {}
    col0 = ((cval.get("col_0") or {}).get("action") or {}).get("params") or {}
    trk = ((cval.get("trackerData_0") or {}).get("tracking") or {})
    lid = (sp.get("listingId") or sp.get("lid") or st.get("lid") or st.get("listingId")
           or col0.get("listingId") or col0.get("lid") or trk.get("lid") or trk.get("listingId") or "")
    shop_id = sp.get("shopId") or st.get("shopId") or col0.get("shopId") or trk.get("shopId") or ""
    parsed = up.urlparse(base_lnk)
    qs = up.parse_qs(parsed.query)
    qs.setdefault("marketplace", ["HYPERLOCAL"])
    if lid and "lid" not in qs:
        qs["lid"] = [str(lid)]
    if shop_id and "shopId" not in qs:
        qs["shopId"] = [str(shop_id)]
    return up.urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, up.urlencode(qs, doseq=True), parsed.fragment))


def extract_uid(lnk: str, title: str, fsp: float) -> str:
    if lnk:
        m = re.search(r"[?&]pid=([a-zA-Z0-9_-]+)", lnk, re.I)
        if m:
            return f"pid_{m.group(1)}"
        m = re.search(r"/p/(itm[a-zA-Z0-9_-]+)", lnk, re.I)
        if m:
            return f"pid_{m.group(1)}"
        m = re.search(r"[?&]lid=([a-zA-Z0-9_-]+)", lnk, re.I)
        if m:
            return f"lid_{m.group(1)}"
    return f"{re.sub(r'\\s+', ' ', (title or '').lower()).strip()}_{int(fsp)}"


def _normalize(title: str, fsp: float, mrp: float, disc: int, lnk: str, is_oos: bool, cat: str = "", sub: str = "") -> dict | None:
    if not fsp or fsp <= 0:
        return None
    title = (title or "").strip()
    if not title or title == "Product":
        title = extract_title_from_url(lnk) or "Flipkart Minutes Item"
    if not mrp or mrp <= 0:
        mrp = fsp
    if fsp > mrp:
        fsp, mrp = mrp, fsp
    # Never discount fsp twice: derive MRP from selling price if missing
    if 0 < disc < 100 and mrp == fsp:
        mrp = round(fsp / (1 - disc / 100))
    if not disc or disc <= 0 or disc >= 100:
        disc = round((mrp - fsp) / mrp * 100) if mrp > fsp else 0
    # Fix concatenated discount digit bug (e.g. MRP 750 + 37% -> 75037)
    if mrp > fsp and disc > 0 and str(int(mrp)).endswith(str(disc)):
        cur_math = round((mrp - fsp) / mrp * 100)
        if abs(cur_math - disc) > 2:
            raw = str(int(mrp))[:-len(str(disc))]
            if raw.isdigit() and int(raw) > fsp:
                clean_math = round((int(raw) - fsp) / int(raw) * 100)
                if abs(clean_math - disc) <= 2:
                    mrp, disc = int(raw), clean_math
    return {
        "id": extract_uid(lnk, title, fsp),
        "name": title,
        "brand": "",
        "cat": cat,
        "sub": sub,
        "price": float(fsp),
        "mrp": float(mrp),
        "discount": int(disc),
        "outOfStock": bool(is_oos),
        "url": lnk,
    }


def parse_products(json_data, cat: str = "", sub: str = "") -> list[dict]:
    """Parse all 3 Flipkart Rome API product formats + embedded swatch variants."""
    if not isinstance(json_data, dict):
        return []
    resp = json_data.get("RESPONSE") or {}
    slots = (resp.get("slots") or json_data.get("slots")
             or ((json_data.get("multiWidgetState") or {}).get("widgetsData") or {}).get("slots")
             or ((json_data.get("multiWidgetState") or {}).get("pageDataResponse") or {}).get("slots") or [])
    out: list[dict] = []
    seen: set[str] = set()

    def add(p):
        if p and p["id"] not in seen:
            seen.add(p["id"])
            out.append(p)

    for raw_s in slots:
        s = raw_s.get("slotData", raw_s) if isinstance(raw_s, dict) else {}
        wdata = ((s.get("widget") or {}).get("data") or {})
        # Format 1: standard products / renderableComponents
        for item in (wdata.get("products") or wdata.get("renderableComponents") or []):
            try:
                v = ((item.get("productInfo") or item).get("value") or (item.get("productInfo") or item))
                pr = v.get("pricing") or {}
                fsp = extract_price((pr.get("finalPrice") or {}).get("value"))
                if fsp <= 0:
                    continue
                mrp = fsp
                for entry in (pr.get("prices") or []):
                    if str(entry.get("priceType") or "").upper() in (
                            "MRP", "MAXIMUM_RETAIL_PRICE", "LIST_PRICE", "STRIKE_OFF", "STRIKEOFF"):
                        pv = extract_price(entry.get("value"))
                        if pv > 0:
                            mrp = pv
                            break
                if mrp == fsp and pr.get("mrp"):
                    mrp = extract_price(pr.get("mrp")) or mrp
                disc = int(pr.get("totalDiscount") or 0)
                base_url = v.get("baseUrl") or v.get("smartUrl") or ""
                lnk = build_product_link(ORIGIN + base_url if base_url else "",
                                         cval={"trackerData_0": {"tracking": {"lid": v.get("listingId")}}})
                titles = v.get("titles") or {}
                title = (titles.get("title") or titles.get("newTitle") or titles.get("superTitle")
                         or v.get("productTitle") or extract_title_from_url(lnk) or "Product")
                disp = (v.get("availability") or {}).get("displayState")
                pa = (v.get("productAction") or {}).get("value") or {}
                is_oos = (disp not in (None, "", "IN_STOCK")
                          or pa.get("enabled") is False
                          or pa.get("actionType") == "NOTIFY_ME"
                          or (v.get("buyability") or {}).get("intent") == "negative"
                          or ((v.get("action") or {}).get("params") or {}).get("isAvailable") is False)
                p = _normalize(title, fsp, mrp, disc, lnk, is_oos, cat=cat, sub=sub)
                if p:
                    p["brand"] = str(titles.get("superTitle") or "").strip()
                    add(p)
            except Exception:
                continue

        # Format 2 & 3: dlsData (snb_hl_text_0 + swatches, or product-card)
        for k, wrapper in (wdata.get("dlsData") or {}).items():
            if not any(x in k for x in ("MRCSV", "carouselData", "gridData", "horizontalListData")):
                continue
            card_list = wrapper.get("value") if isinstance(wrapper, dict) else None
            if not isinstance(card_list, list):
                continue
            for cw in card_list:
                try:
                    cval = cw.get("value") or {} if isinstance(cw, dict) else {}
                    snb = (cval.get("snb_hl_text_0") or {}).get("value")
                    if snb:
                        col0 = (cval.get("col_0") or {}).get("action") or {}
                        raw_lnk = col0.get("url") or col0.get("originalUrl") or ""
                        sa = ((cval.get("stepperData_0") or {}).get("action")
                              or (((cval.get("snb_beauty_gmh_image_0") or {}).get("value") or {}).get("stepperData_0") or {}).get("action") or {})
                        lnk = build_product_link(raw_lnk, cval=cval, stepper_action=sa)
                        title = ((snb.get("label_0") or {}).get("value", {}).get("text")
                                 or (snb.get("label_1") or {}).get("value", {}).get("text")
                                 or ((cval.get("trackerData_0") or {}).get("tracking") or {}).get("contentTitle")
                                 or extract_title_from_url(lnk) or "Product")
                        p1, p2 = extract_price(snb.get("label_4")), extract_price(snb.get("label_3"))
                        if not p1 and sa:
                            p1 = extract_price((sa.get("params") or {}).get("price") or (sa.get("tracking") or {}).get("fsp"))
                        if not p2 and sa:
                            p2 = extract_price((sa.get("tracking") or {}).get("mrp"))
                        fsp, mrp = (min(p1, p2), max(p1, p2)) if (p1 and p2) else (p1 or p2 or 0, p1 or p2 or 0)
                        l2 = (snb.get("label_2") or {}).get("value", "")
                        l2_s = str(((l2.get("params") or {}).get("defaultValue") or l2.get("text", "")) if isinstance(l2, dict) else l2)
                        md = re.search(r"(\d+)%", l2_s)
                        disc = int(md.group(1)) if md else (round((mrp - fsp) / mrp * 100) if mrp > fsp else 0)
                        is_oos = ((sa.get("tracking") or {}).get("isAvailable") == "false"
                                  or sa.get("enabled") is False
                                  or ((cval.get("action") or {}).get("params") or {}).get("isAvailable") is False)
                        add(_normalize(title, fsp, mrp, disc, lnk, is_oos, cat=cat, sub=sub))
                        # Swatch variants
                        sw_list = (((((sa.get("params") or {}).get("widgetData") or {}).get("data") or {}).get("dlsData") or {})
                                   .get("swatch_list_0_0") or {}).get("value", {}).get("scrollToListData_0", {}).get("value")
                        if isinstance(sw_list, list):
                            for sw in sw_list:
                                sv = sw.get("value") or {} if isinstance(sw, dict) else {}
                                swa = (sv.get("stepperData_0") or {}).get("action") or {}
                                swp = swa.get("params") or {}
                                sfsp = extract_price(swp.get("fspUnlocked") or swp.get("fspLocked") or sv.get("label_3") or swp.get("price"))
                                if not sfsp:
                                    continue
                                smrp = extract_price(swp.get("mrp") or sv.get("label_2")) or sfsp
                                sm = re.search(r"(\d+)%", str(swp.get("discountPercentage") or ""))
                                sdisc = int(sm.group(1)) if sm else 0
                                sattr = swp.get("attributeValue") or (sv.get("label_0") or {}).get("value", {}).get("text") or ""
                                stitle = f"{title} ({sattr})" if sattr else title
                                slnk = lnk
                                if slnk and swp.get("productId"):
                                    slnk = re.sub(r"([?&]pid=)[^&]+", r"\g<1>" + str(swp["productId"]), slnk)
                                    if swp.get("listingId"):
                                        slnk = re.sub(r"([?&]lid=)[^&]+", r"\g<1>" + str(swp["listingId"]), slnk)
                                soos = swa.get("enabled") is False or (swa.get("tracking") or {}).get("isAvailable") == "false"
                                add(_normalize(stitle, sfsp, smrp, sdisc, slnk, soos, cat=cat, sub=sub))
                        continue

                    pcard = None
                    for pk, pv in cval.items():
                        if "product-card" in pk or "productCard" in pk:
                            pcard = pv.get("value") or {} if isinstance(pv, dict) else {}
                            break
                    if pcard:
                        sa = (pcard.get("stepperData_0") or {}).get("action") or {}
                        st = sa.get("tracking") or {}
                        p_sell = extract_price((sa.get("params") or {}).get("price") or st.get("fsp")) or extract_price(pcard.get("label_5"))
                        p_mrp = extract_price(st.get("mrp")) or extract_price(pcard.get("label_4"))
                        fsp, mrp = (min(p_sell, p_mrp), max(p_sell, p_mrp)) if (p_sell and p_mrp) else (p_sell or p_mrp or 0, p_sell or p_mrp or 0)
                        l15 = (pcard.get("label_15") or {}).get("value")
                        l15_s = str(((l15.get("UNLOCKED") or {}).get("value", {}).get("text")
                                     or (l15.get("LOCKED") or {}).get("value", {}).get("text")
                                     or l15.get("text", "")) if isinstance(l15, dict) else (l15 or ""))
                        md = re.search(r"(\d+)%", l15_s)
                        disc = int(md.group(1)) if md else (round((mrp - fsp) / mrp * 100) if mrp > fsp else 0)
                        raw_lnk = (((pcard.get("box_5") or {}).get("action") or {}).get("url")
                                   or ((pcard.get("col_0") or {}).get("action") or {}).get("url")
                                   or ((pcard.get("box_0") or {}).get("action") or {}).get("url") or "")
                        lnk = build_product_link(raw_lnk, cval=pcard, stepper_action=sa)
                        title = ((pcard.get("label_2") or {}).get("value", {}).get("text")
                                 or (pcard.get("label_1") or {}).get("value", {}).get("text")
                                 or (pcard.get("label_0") or {}).get("value", {}).get("text")
                                 or ((pcard.get("trackerData_0") or {}).get("tracking") or {}).get("contentTitle")
                                 or extract_title_from_url(lnk) or "Product")
                        bt = str((pcard.get("button_0") or {}).get("value", {}).get("text") or "")
                        is_oos = (sa.get("enabled") is False
                                  or (pcard.get("button_0") or {}).get("value", {}).get("actionType") == "NOTIFY_ME"
                                  or "notify" in bt.lower())
                        add(_normalize(title, fsp, mrp, disc, lnk, is_oos, cat=cat, sub=sub))
                except Exception:
                    continue
    return out


def extract_subcategories(json_data) -> list[dict]:
    """Discover all subcategories from navigation widgets (no clutter filter: scans full local catalog)."""
    out, seen = [], set()
    if not isinstance(json_data, dict):
        return out
    slots = (json_data.get("RESPONSE") or {}).get("slots") or json_data.get("slots") or []
    for raw_s in slots:
        s = raw_s.get("slotData", raw_s) if isinstance(raw_s, dict) else {}
        w = s.get("widget") or {}
        wt, vt, wn, wd = w.get("type", ""), w.get("viewType", ""), w.get("widgetName", ""), w.get("data") or {}
        if wt == "STICKY_NAVIGATION_CARD_WIDGET" or vt == "CATEGORY_FILTER_VIEW":
            for c in (wd.get("renderableComponents") or []):
                a = c.get("action") or {}
                u = sanitize_page_uri(a.get("url") or a.get("originalUrl") or "")
                t = ((c.get("value") or {}).get("contentTitle") or {}).get("text") or (a.get("tracking") or {}).get("contentTitle") or ""
                if u and u not in seen:
                    seen.add(u)
                    out.append({"name": t.strip() or "Subcategory", "uri": u})
        if vt == "vertical-sticky-navigation-side-rail" or "CATEGORY_FILTER_VIEW" in wn:
            for k, val in (wd.get("dlsData") or {}).items():
                if not any(x in k for x in ("scroll", "horizontalListData", "scrollToListData")):
                    continue
                for card in (val.get("value") if isinstance(val, dict) else []) or []:
                    cv = card.get("value") or {} if isinstance(card, dict) else {}
                    a = ((cv.get("SelectionViewData_0") or {}).get("action")
                         or (cv.get("row_0") or {}).get("action")
                         or (cv.get("col_0") or {}).get("action") or {})
                    u = sanitize_page_uri(a.get("url") or a.get("originalUrl") or "")
                    t = ((cv.get("label_0") or {}).get("value", {}).get("text")
                         or ((cv.get("trackerData_0") or {}).get("tracking") or {}).get("contentTitle") or "")
                    if u and u not in seen:
                        seen.add(u)
                        out.append({"name": t.strip() or "Subcategory", "uri": u})
    return out


def parse_cookie_str(raw: str) -> dict[str, str]:
    s = (raw or "").strip()
    if s.lower().startswith("cookie:"):
        s = s[7:].strip()
    s = s.strip(' "\'')
    out = {}
    for part in s.split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k.strip():
            out[k.strip()] = v.strip()
    return out


def _ensure_sort(uri: str, sort: str = "discount") -> str:
    parsed = up.urlparse(uri)
    qs = up.parse_qs(parsed.query)
    qs.setdefault("marketplace", ["HYPERLOCAL"])
    if "sort" not in qs:
        qs["sort"] = [sort]
    return sanitize_page_uri(up.urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, up.urlencode(qs, doseq=True), parsed.fragment)))


def extract_tab_categories(json_data, tab_name: str = "") -> list[dict]:
    """Recursively extract all /pr?sid=... HYPERLOCAL category URIs from a store tab response."""
    out, seen_sids = [], set()
    if not isinstance(json_data, dict):
        return out

    def walk(o):
        if isinstance(o, dict):
            u = o.get("url") or o.get("originalUrl") or ""
            if isinstance(u, str) and "/pr?" in u and "HYPERLOCAL" in u and "/p/" not in u and "pid=" not in u:
                su = _ensure_sort(u)
                q = up.parse_qs(up.urlparse(su).query)
                sid = (q.get("sid") or [""])[0]
                if sid and sid not in seen_sids:
                    seen_sids.add(sid)
                    t = ((o.get("tracking") or {}).get("contentTitle")
                         or (o.get("params") or {}).get("collection-tab-name")
                         or sid)
                    out.append({"name": tab_name or sid, "sub": str(t).strip()[:40], "sid": sid, "uri": su})
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(json_data.get("RESPONSE") or {})
    return out


def _make_body(clean_uri: str, pincode_val: int, page_num: int = 1, pctx: dict | None = None) -> dict:
    page_ctx = {
        "trackingContext": {"context": {"eVar51": "neo/merchandising", "eVar61": "creative_card"}},
        "networkSpeed": 1700,
    }
    if page_num > 1:
        page_ctx["pageNumber"] = page_num
        page_ctx["paginatedFetch"] = True
        page_ctx["fetchSeoData"] = False
        if pctx:
            page_ctx["paginationContextMap"] = pctx
    return {
        "pageUri": clean_uri,
        "pageContext": page_ctx,
        "requestContext": {"type": "BROWSE_PAGE"},
        "locationContext": {"pincode": pincode_val, "changed": False},
    }


class FlipkartClient:
    """Plain httpx client for Flipkart Minutes' Rome browse API."""

    def __init__(self, pin: int = 0, cookie: str = "", sleep=time.sleep):
        self.cookies = parse_cookie_str(cookie)
        cookie_pin = self.cookies.get("snPincode") or self.cookies.get("deliveryPincode") or self.cookies.get("pincode")
        if pin:
            self.pincode = int(pin)
        elif cookie_pin and cookie_pin.isdigit() and len(cookie_pin) == 6:
            self.pincode = int(cookie_pin)
        else:
            self.pincode = 0
        if self.pincode:
            ps = str(self.pincode)
            self.cookies.setdefault("snPincode", ps)
            self.cookies.setdefault("deliveryPincode", ps)
            self.cookies.setdefault("pincode", ps)
        self.sleep = sleep
        self.requests = self.throttled = 0
        self._c = httpx.Client(headers=DEFAULT_HEADERS, cookies=self.cookies, timeout=15)

    def close(self) -> None:
        self._c.close()

    def fetch_page(self, page_uri: str, page_num: int = 1, pagination_ctx: dict | None = None, _depth: int = 0) -> dict | None:
        if _depth > 3:
            return None
        clean_uri = sanitize_page_uri(page_uri)
        body = _make_body(clean_uri, self.pincode, page_num=page_num, pctx=pagination_ctx)
        for attempt in range(3):
            self.requests += 1
            try:
                r = self._c.post(ROME_API_URL, json=body)
            except httpx.HTTPError as e:
                slog.warn("fk_http_error", error=type(e).__name__)
                if attempt >= 2:
                    return None
                self.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 403:
                raise Blocked("http 403 from Flipkart Rome API")
            if r.status_code == 429 or r.status_code >= 500:
                self.throttled += 1
                if attempt >= 2:
                    return None
                self.sleep(3 * (attempt + 1))
                continue
            if r.status_code != 200:
                slog.warn("fk_http", status=r.status_code)
                return None
            try:
                data = r.json()
            except ValueError:
                raise Blocked("non-JSON reply from Flipkart Rome API")
            si = data.get("SESSION") or {}
            if si.get("sn"):
                self._c.cookies.set("SN", si["sn"])
            if si.get("at"):
                self._c.cookies.set("at", si["at"])
            resp = data.get("RESPONSE") or {}
            slots = resp.get("slots") or []
            redir = ((resp.get("pageMeta") or {}).get("redirectionObject") or {}).get("url") or ""
            if not slots and redir:
                if "hyperlocal-preview-page" in redir:
                    raise Blocked("redirected to HYPERLOCAL_PREVIEW_PAGE (FLIPKART_COOKIE missing/expired or pincode not served by Flipkart Minutes)")
                p = up.urlparse(redir)
                nxt = p.path + ("?" + p.query if p.query else "")
                if nxt and nxt != clean_uri:
                    return self.fetch_page(nxt, _depth=_depth + 1)
            return data
        return None


def is_blacklisted(item: dict) -> bool:
    title = (item.get("name") or "").strip().lower()
    if any(kw in title for kw in EXCLUDED_KEYWORDS):
        return True
    if PHONE_CASE_RE.search(title):
        return True
    if PHONE_ACC_PAIR_1.search(title) and PHONE_ACC_PAIR_2.search(title):
        return True
    for word in re.findall(r"\b[a-z]+", title):
        if word.startswith("reli") and not word.startswith("relish"):
            return True
    for eb in EXCLUDED_BRANDS:
        if title == eb or title.startswith(eb + " ") or f" by {eb}" in title or f" {eb} " in title:
            return True
    return False


def _brand_hit(key: str, pat: re.Pattern, brand: str, name: str) -> bool:
    if brand and brand.lower() == key.lower():
        return True
    return bool(pat.search(brand) or pat.search(name))


def brand_threshold(item: dict) -> tuple[str, float] | None:
    brand = (item.get("brand") or "").strip().lower()
    name = (item.get("name") or "").strip().lower()
    cat = (item.get("cat") or "").strip().lower()
    for key, thr, pat in _BRANDS:
        k = key.lower()
        if k == "capsicum" and (any(w in cat for w in ("vegetable", "produce", "fresh"))
                                or re.search(r"\b(?:green|red|yellow)\s+capsicum\b|\bshimla\s*mirch\b", name)):
            continue
        if k == "ant":
            if (re.search(r"\b(?:pest|insect|cockroach|roach|mosquito|bug|termite|lizard|rat|rodent)\b", name)
                    or re.search(r"\bant\s*(?:&|\band\b)?\s*.*?(?:killer|repellent|spray|chalk|bait|trap|powder)\b", name)
                    or "clean" in cat):
                continue
            if not (brand == "ant" or brand.startswith("ant ") or re.search(r"\bant\b", name)):
                continue
        if k == "noise" and brand != "noise" and re.search(
                r"\b(?:active\s+noise|noise\s+(?:cancellation|cancelling|reduction|isolation|maker))\b", name):
            continue
        if k == "plush" and brand != "plush" and re.search(
                r"\b(?:toy|toys|teddy|bear|cushion|pillow|blanket|velvet|fleece|plushie)\b", name):
            continue
        if k in ("philips", "bajaj", "syska", "havells", "wipro") and not _LIGHTING.search(name):
            continue
        if _brand_hit(key, pat, brand, name):
            return key, thr
    return None


def brand_price_cap(item: dict) -> tuple[str, float] | None:
    brand = (item.get("brand") or "").strip().lower()
    name = (item.get("name") or "").strip().lower()
    for key, cap, pat in _CAPS:
        if _brand_hit(key, pat, brand, name):
            return key, cap
    return None


def is_trusted_brand(item: dict) -> bool:
    brand = (item.get("brand") or "").strip().lower()
    name = (item.get("name") or "").strip().lower()
    return any(_brand_hit(key, pat, brand, name) for key, pat in _TRUSTED)


GIFT_BOX_PCT = 70  # 25 Dec 2026 (user): every gift box, whichever department lists it (pid_FGB...)


def needed_rule(item: dict) -> tuple[float, str]:
    cat = (item.get("cat") or "").strip().lower()
    need, rule = DEFAULT_PCT, "default"
    if cat in CAT_PCT:
        need, rule = CAT_PCT[cat], f"cat:{cat}"
    else:
        for k, v, pat in _CAT_PATTERNS:
            if pat.search(cat):
                if need == DEFAULT_PCT or v > need:
                    need, rule = v, f"cat:{k}"
    if str(item.get("id") or "").startswith("pid_FGB"):
        need, rule = GIFT_BOX_PCT, "gift_box"
    b = brand_threshold(item)
    if b and b[1] >= need:
        need, rule = b[1], f"brand:{b[0]}"
    elif not b and is_trusted_brand(item) and TRUSTED_CAP < need:
        need, rule = TRUSTED_CAP, "trusted"
    name = item.get("name") or ""
    if STRING_LIGHTS_RE.search(name) and 96.0 > need:
        need, rule = 96.0, "string_lights"
    if BEDDING_RE.search(name) and 90.0 > need:
        need, rule = 90.0, "bedding"
    return need, rule


def needed_pct(item: dict) -> float:
    return needed_rule(item)[0]


# 23 Dec 2026 (user: "Yes add"): phones, laptops and tablets follow Instamart's device rules, not the % off MRP bars: a
# DEVICE_DROP_PCT drop below their lowest price on record, back in stock, or DEVICE_LOOT_PCT off MRP. (An iPhone 17 at
# 89,100 of 99,900 could never reach a 70% bar.) Flipkart's product ids name the kind: pid_MOB..., pid_COM..., pid_TAB...
DEVICE_KINDS = {"pid_MOB": "PHONE", "pid_COM": "LAPTOP", "pid_TAB": "TABLET"}
DEVICE_MIN_MRP = 3000  # skips feature phones (by MRP, so a phone crashing below 3,000 still counts)
DEVICE_LOOT_PCT = 70
DEVICE_DROP_PCT = 5
BACK_IN_STOCK_GAP_S = 24 * 3600  # one back-in-stock alert a day at most per device


def device_kind(item: dict, db: sqlite3.Connection | None = None) -> str:
    kind = DEVICE_KINDS.get(str(item.get("id") or "")[:7], "")
    top = max(item["price"], item.get("mrp") or 0)
    if kind and db is not None and top < DEVICE_MIN_MRP:  # no MRP listed and the price crashed: its past price counts
        top = max(top, db.execute("SELECT MAX(price) FROM runs WHERE id=?", (item["id"],)).fetchone()[0] or 0)
    return kind if top >= DEVICE_MIN_MRP else ""


def device_alert(db: sqlite3.Connection, item: dict, now: float) -> tuple[str, float]:
    """('PRICE DROP' | 'LOOT DEAL' | 'BACK IN STOCK' | '', usual price), from what was stored before this check."""
    if item.get("outOfStock") or item["price"] <= 0:
        return "", 0.0
    prev = db.execute("SELECT in_stock, alerted_price, alert_ts FROM items WHERE id=?", (item["id"],)).fetchone()
    checks: dict[float, int] = {}
    for p, c in db.execute("SELECT price, checks FROM runs WHERE id=? AND last_ts>=?",
                           (item["id"], now - HISTORY_DAYS * 86400)):
        checks[p] = checks.get(p, 0) + c
    usual = max(checks, key=checks.get) if checks else 0.0
    cut = 1 - DEVICE_DROP_PCT / 100
    cheaper = not prev or prev[1] is None or item["price"] <= prev[1] * cut  # than the last alert
    if checks and cheaper and item["price"] <= min(checks) * cut:
        return "PRICE DROP", usual
    if cheaper and item["discount"] >= DEVICE_LOOT_PCT:
        return "LOOT DEAL", usual
    if prev and prev[0] == 0 and (prev[2] is None or now - prev[2] > BACK_IN_STOCK_GAP_S):
        return "BACK IN STOCK", usual
    return "", usual


def device_message(item: dict, kind: str, reason: str, usual: float, history: str = "") -> str:
    """As Instamart's: 'PHONE PRICE DROP|PRICE- 75,000|USUAL- 89,100', then how far below its usual price it is."""
    below = usual > item["price"]
    head, name = f"{kind} {reason}|PRICE- {_rs(item['price'])}", item["name"]
    if below:
        head += f"|USUAL- {_rs(usual)}"
        name = f"{(1 - item['price'] / usual) * 100:.0f}% below its usual Flipkart price: {name}"
    elif reason == "LOOT DEAL":
        head += f"|MRP- {_rs(item['mrp'])}"
        name = f"{item['discount']}% Off: {name}"
    lines = [head, "", name, ""] + ([history, ""] if history else []) + ["Flipkart Minutes"]
    return "\n".join(lines + (["", item["url"]] if item.get("url") else []))


def is_near_miss(item: dict) -> bool:
    """In stock, not blacklisted, not a deal, not a trinket over cap, and within NEAR_PCT points below its bar."""
    if item.get("outOfStock") or item["price"] <= 0 or device_kind(item) or is_blacklisted(item) or is_deal(item):
        return False
    cap = brand_price_cap(item)
    if cap and item["price"] > cap[1]:
        return False
    if TRINKET_RE.search(item.get("name") or "") and item["price"] > TRINKET_MAX_PRICE:
        return False
    if MAX_PRICE > 0 and item["price"] > MAX_PRICE:
        return False
    need = needed_pct(item)
    return item["discount"] > 0 and item["discount"] >= need - NEAR_PCT


def note_near_miss(db: sqlite3.Connection, item: dict, now: float) -> tuple[bool, float, str]:
    """Record a near miss in near_miss table. Returns (is_new, need, rule)."""
    need, rule = needed_rule(item)
    cur = db.execute("UPDATE near_miss SET last_ts=?, seen=seen+1 WHERE id=? AND price=?",
                     (now, item["id"], item["price"]))
    if cur.rowcount:
        return False, need, rule
    db.execute("""INSERT INTO near_miss (id, price, mrp, pct, need, rule, cat, sub, name, brand, url, first_ts, last_ts, seen)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
               (item["id"], item["price"], item["mrp"], item["discount"], need, rule,
                item.get("cat", ""), item.get("sub", ""), item.get("name", ""),
                item.get("brand", ""), item.get("url", ""), now, now))
    return True, need, rule


def is_deal(item: dict) -> bool:
    if item.get("outOfStock") or item["price"] <= 0 or is_blacklisted(item):
        return False
    cap = brand_price_cap(item)
    if cap and item["price"] > cap[1]:
        return False
    if item["price"] <= FLASH_PRICE:
        return True
    if TRINKET_RE.search(item.get("name") or "") and item["price"] > TRINKET_MAX_PRICE:
        return False
    if MAX_PRICE > 0 and item["price"] > MAX_PRICE:
        return False
    return item["discount"] >= needed_pct(item)


def db_open(path: str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS items (
        id TEXT PRIMARY KEY, name TEXT, brand TEXT, cat TEXT, sub TEXT,
        price REAL, mrp REAL, pct REAL, in_stock INTEGER, url TEXT,
        first_seen REAL, last_seen REAL, alerted_price REAL, alert_ts REAL)""")
    db.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT, price REAL, first_ts REAL, last_ts REAL, checks INTEGER)")
    db.execute("CREATE INDEX IF NOT EXISTS runs_id ON runs (id, last_ts)")
    db.execute("""CREATE TABLE IF NOT EXISTS near_miss (
        id TEXT, price REAL, mrp REAL, pct REAL, need REAL, rule TEXT,
        cat TEXT, sub TEXT, name TEXT, brand TEXT, url TEXT,
        first_ts REAL, last_ts REAL, seen INTEGER, PRIMARY KEY (id, price))""")
    db.commit()
    return db


def _ago(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def _rs(x: float) -> str:
    return f"{x:,.0f}" if x == int(x) else f"{x:,.2f}"


def record_price(db: sqlite3.Connection, pid: str, price: float, now: float) -> None:
    row = db.execute("SELECT rowid, price FROM runs WHERE id=? ORDER BY last_ts DESC LIMIT 1", (pid,)).fetchone()
    if row and abs(row[1] - price) < 0.005:
        db.execute("UPDATE runs SET last_ts=?, checks=checks+1 WHERE rowid=?", (now, row[0]))
    else:
        db.execute("INSERT INTO runs VALUES (?,?,?,?,1)", (pid, price, now, now))


def prune_history(db: sqlite3.Connection, now: float) -> None:
    db.execute("DELETE FROM runs WHERE last_ts < ?", (now - HISTORY_DAYS * 86400,))


def history_line(db: sqlite3.Connection, pid: str, now: float, current: float, runs: int = 4) -> str:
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
    db.execute("""INSERT INTO items (id, name, brand, cat, sub, price, mrp, pct, in_stock, url, first_seen, last_seen)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(id) DO UPDATE SET name=excluded.name, brand=excluded.brand, cat=excluded.cat,
                  sub=excluded.sub, price=excluded.price, mrp=excluded.mrp, pct=excluded.pct,
                  in_stock=excluded.in_stock, url=excluded.url, last_seen=excluded.last_seen""",
               (item["id"], item["name"], item.get("brand", ""), item.get("cat", ""), item.get("sub", ""),
                item["price"], item["mrp"], item["discount"], int(not item.get("outOfStock", False)),
                item.get("url", ""), now, now))


def mark_alerted(db: sqlite3.Connection, item: dict, now: float) -> None:
    db.execute("UPDATE items SET alerted_price=?, alert_ts=? WHERE id=?", (item["price"], now, item["id"]))


def message(item: dict, history: str = "") -> str:
    brand = item.get("brand") or item["name"].split()[0]
    where = f"{item.get('cat')} / {item.get('sub')}" if item.get("sub") else (item.get("cat") or "?")
    lines = [
        f"{brand}|PRICE- {_rs(item['price'])}|MRP- {_rs(item['mrp'])}",
        "",
        f"{item['discount']}% Off: {item['name']}",
        "",
    ]
    if history:
        lines += [history, ""]
    lines += [f"Flipkart Minutes ({where})"]
    if item.get("url"):
        lines += ["", item["url"]]
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    import telegram_keys
    tok, chat, _ = telegram_keys.telegram_target(telegram_keys.env_file())
    if MODE != "send" or not (tok and chat):
        slog.info("fk_telegram_off", mode=MODE, configured=bool(tok and chat), text=text[:300])
        return MODE != "send"
    text = telegram_keys.city_label(text)
    for attempt in range(2):
        try:
            r = httpx.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                           json={"chat_id": chat, "text": text, "disable_web_page_preview": False}, timeout=15)
            if r.status_code == 200:
                telegram_keys.mirror_deal(tok, chat, text, slog)
                return True
            slog.warn("fk_telegram_error", status=r.status_code, reply=r.text[:200])
            if r.status_code != 429 and r.status_code < 500:
                return False
        except Exception as e:
            slog.warn("fk_telegram_error", error=type(e).__name__)
        if attempt == 0:
            time.sleep(5)
    return False


def _source_steps(src: dict, max_pages: int, on_items=None):
    """Read one list: yields (uri, page_num, pagination_ctx) for each page it wants and is sent the reply. Returns
    (items, subcats, pages, finished). Stops early once a page is below the alert line, except "read_all" lists and devices."""
    cat_name, sub_name, uri = src.get("name", "Category"), src.get("sub", ""), src.get("uri", "")
    is_glitch = bool(src.get("is_price_error_scan") or "price_asc" in uri)
    # "read_all" in a source: no early stop. Flipkart does not return every list biggest discount first (25 Dec 2026: a
    # 94% off gift box was missed, no list the scanner read had gift boxes).
    stop_line = needed_pct({"cat": cat_name, "name": ""}) - STOP_MARGIN

    first = yield uri, 1, None
    if not first:
        return [], [], 0, False
    prods = parse_products(first, cat=cat_name, sub=sub_name)
    if on_items:
        on_items(prods)
    subcats = extract_subcategories(first)
    seen = {p["id"] for p in prods}
    pages_read, page_prods, repeats, finished = 1, prods, 0, True
    pdata = (first.get("RESPONSE") or {}).get("pageData") or {}
    has_more, pctx = pdata.get("hasMorePages"), pdata.get("paginationContextMap")

    while page_prods and has_more is not False:
        if pages_read >= max_pages:
            finished = False
            break
        if not src.get("read_all"):
            if len(page_prods) < 6:
                break
            if is_glitch:
                if max(p["price"] for p in page_prods) > FLASH_PRICE:
                    break
            elif not any(device_kind(p) for p in page_prods):  # devices: read to the end, their alerts don't use % off
                if max(p["discount"] for p in page_prods) < stop_line:
                    break
        nxt = yield uri, pages_read + 1, pctx
        if not nxt:
            finished = False
            break
        pages_read += 1
        got = parse_products(nxt, cat=cat_name, sub=sub_name)
        fresh = [p for p in got if p["id"] not in seen]
        repeats = 0 if fresh else repeats + 1
        if not fresh and (not src.get("read_all") or repeats >= 3):
            break
        seen.update(p["id"] for p in fresh)
        prods.extend(fresh)
        if on_items:
            on_items(fresh)
        page_prods = got if src.get("read_all") else fresh
        pdata = (nxt.get("RESPONSE") or {}).get("pageData") or {}
        has_more = pdata.get("hasMorePages")
        pctx = pdata.get("paginationContextMap") or pctx
    return prods, subcats, pages_read, finished


def _fetch_one(client, uri: str, page_num: int, pctx: dict | None) -> dict | None:
    if page_num == 1:
        return client.fetch_page(uri)
    try:
        return client.fetch_page(uri, page_num=page_num, pagination_ctx=pctx)
    except TypeError:
        # Backwards compatibility for simple fake clients in unit tests
        return client.fetch_page(build_page_uri(uri, page_num))


def fetch_source(client: FlipkartClient, src: dict, max_pages: int = MAX_PAGES) -> tuple[list[dict], list[dict], int]:
    """Read one list, page after page. Returns (items, subcats, pages)."""
    steps = _source_steps(src, max_pages)
    want = next(steps)
    while True:
        try:
            want = steps.send(_fetch_one(client, *want))
        except StopIteration as e:
            return e.value[:3]


def fetch_sources(client, batch: list[dict], max_pages: int = MAX_PAGES, until: float | None = None, on_items=None):
    """Read many lists, PARALLEL at a time, each from its first page to its end. Yields (src, items, subcats, pages,
    finished) as each one ends. After `until` (time.time()) no new page is asked for: open lists end unfinished, and
    lists not started yet are not yielded. on_items(items) gets each page's new products at once."""
    many = getattr(client, "fetch_many", None) or (lambda reqs: [_fetch_one(client, *r) for r in reqs])
    waiting, open_lists = list(batch), []  # open: [src, steps, next request]
    while waiting or open_lists:
        while waiting and len(open_lists) < PARALLEL:
            src = waiting.pop(0)
            steps = _source_steps(src, max_pages, on_items)
            open_lists.append([src, steps, next(steps)])
        if until is not None and time.time() >= until:
            for src, steps, _ in open_lists:
                steps.close()
                yield src, [], [], 0, False
            return
        still = []
        for entry, reply in zip(open_lists, many([e[2] for e in open_lists])):
            try:
                entry[2] = entry[1].send(reply)
                still.append(entry)
            except StopIteration as e:
                yield (entry[0], *e.value)
        open_lists = still


_BROWSER_FETCH_JS = """
async ([url, bodyObj]) => {
    try {
        const res = await fetch(url, {
            method: 'POST',
            credentials: 'include',
            headers: {
                'content-type': 'application/json',
                'accept': '*/*',
                'flipkart_secure': 'true',
                'x-user-agent': 'Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Edg/153.0.0.0 Mobile Safari/537.36 FKUA/msite/0.0.4/msite/Mobile'
            },
            body: JSON.stringify(bodyObj)
        });
        const text = await res.text();
        return { ok: true, status: res.status, text };
    } catch (e) {
        return { ok: false, status: 0, text: String(e) };
    }
}
"""

_BROWSER_FETCH_MANY_JS = ("async ([url, bodies]) => { const one = " + _BROWSER_FETCH_JS.strip()
                          + "; return Promise.all(bodies.map(b => one([url, b]))); }")


class FlipkartBrowserClient:
    """No-login Playwright client: opens Flipkart Minutes once, clicks 'Use my current location' -> 'Save'
    using .env coordinates, then runs Rome API fetch() calls inside the live browser session."""

    def __init__(self, lat: str, lon: str, pin: int = 0, sleep=time.sleep):
        self.lat, self.lon, self.pincode, self.sleep = float(lat), float(lon), int(pin or 0), sleep
        self.requests = self.throttled = self._preview_streak = 0
        self._rome_url = ROME_API_URL
        self._pw = self._browser = self._page = None

    def _ensure_browser(self) -> None:
        if self._page is not None:
            return
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(
                channel="chrome", headless=True,
                args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"])
        except Exception:
            self._browser = self._pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"])
        ctx = self._browser.new_context(
            user_agent=UA, viewport={"width": 1280, "height": 900},
            geolocation={"latitude": self.lat, "longitude": self.lon},
            permissions=["geolocation"])
        self._page = ctx.new_page()

        def _on_req(req):
            if "rome.api.flipkart.com/api/4/page/fetch" in req.url:
                self._rome_url = req.url.split("?")[0] + "?cacheFirst=false"

        self._page.on("request", _on_req)
        slog.info("fk_browser_navigating", url=ORIGIN)
        resp = self._page.goto(f"{ORIGIN}/flipkart-minutes-store?marketplace=HYPERLOCAL",
                               wait_until="domcontentloaded", timeout=45000)
        slog.info("fk_browser_loaded", status=resp.status if resp else None)
        self.sleep(4)
        for attempt in range(2):
            for sel in ("text=Use my current location", "button:has-text('location')"):
                try:
                    loc = self._page.locator(sel).first
                    if loc.is_visible(timeout=5000):
                        loc.click()
                        slog.info("fk_location_click", step="use_current", attempt=attempt + 1)
                        break
                except Exception:
                    pass
            for sel in ("text=Save", "text=Confirm", "text=Deliver here", "text=Continue"):
                try:
                    loc = self._page.locator(sel).first
                    loc.wait_for(state="visible", timeout=10000)
                    loc.click()
                    slog.info("fk_location_click", step="confirm", attempt=attempt + 1)
                    self.sleep(5)
                    break
                except Exception:
                    pass
            header = self._page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 250)") or ""
            eta_ok = "min" in header.lower() and "select delivery address" not in header.lower()
            if eta_ok:
                break
            if attempt == 0:
                self._page.goto(f"{ORIGIN}/flipkart-minutes-store?marketplace=HYPERLOCAL",
                                wait_until="domcontentloaded", timeout=45000)
                self.sleep(4)
        slog.info("fk_location_ready", served=eta_ok, host=up.urlparse(self._rome_url).netloc)

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._page = self._browser = self._pw = None

    def fetch_many(self, reqs: list[tuple[str, int, dict | None]]) -> list[dict | None]:
        """Several pages at once. Any that fails is asked for again on its own by fetch_page."""
        self._ensure_browser()
        bodies = [_make_body(sanitize_page_uri(u), self.pincode, page_num=n, pctx=ctx) for u, n, ctx in reqs]
        self.requests += len(reqs)
        try:
            replies = self._page.evaluate(_BROWSER_FETCH_MANY_JS, [self._rome_url, bodies])
        except Exception as e:
            slog.warn("fk_batch_error", error=type(e).__name__)
            replies = [None] * len(reqs)
        out = []
        for (u, n, ctx), res in zip(reqs, replies):
            data = _usable(res)
            if data is None:
                status = (res or {}).get("status", 0)
                self.throttled += status == 429 or status >= 500
                data = self.fetch_page(u, page_num=n, pagination_ctx=ctx)
            else:
                self._preview_streak = 0
            out.append(data)
        return out

    def fetch_page(self, page_uri: str, page_num: int = 1, pagination_ctx: dict | None = None, _depth: int = 0) -> dict | None:
        if _depth > 3:
            return None
        self._ensure_browser()
        clean_uri = sanitize_page_uri(page_uri)
        body = _make_body(clean_uri, self.pincode, page_num=page_num, pctx=pagination_ctx)
        for attempt in range(3):
            self.requests += 1
            res = self._page.evaluate(_BROWSER_FETCH_JS, [self._rome_url, body])
            if not res or not res.get("ok"):
                if attempt >= 2:
                    return None
                self.sleep(2 * (attempt + 1))
                continue
            status = res.get("status", 0)
            if status == 406 and attempt < 2:
                alt = "2.rome.api.flipkart.com" if "1.rome." in self._rome_url else "1.rome.api.flipkart.com"
                self._rome_url = f"https://{alt}/api/4/page/fetch?cacheFirst=false"
                continue
            if status == 403:
                raise Blocked("http 403 from Flipkart Rome API (browser)")
            if status == 429 or status >= 500:
                self.throttled += 1
                if attempt >= 2:
                    return None
                self.sleep(3 * (attempt + 1))
                continue
            if status != 200:
                slog.warn("fk_http", status=status)
                return None
            try:
                data = json.loads(res.get("text") or "{}")
            except ValueError:
                raise Blocked("non-JSON reply from Flipkart Rome API (browser)")
            resp = data.get("RESPONSE") or {}
            slots = resp.get("slots") or []
            redir = ((resp.get("pageMeta") or {}).get("redirectionObject") or {}).get("url") or ""
            if not slots and redir:
                if "hyperlocal-preview-page" in redir:
                    self._preview_streak += 1
                    slog.warn("fk_preview_redirect", uri=clean_uri[:90], streak=self._preview_streak)
                    if self._preview_streak >= 5:
                        raise Blocked("5 HYPERLOCAL_PREVIEW_PAGE redirects in a row (location not serviceable)")
                    return None
                p = up.urlparse(redir)
                nxt = p.path + ("?" + p.query if p.query else "")
                if nxt and nxt != clean_uri:
                    return self.fetch_page(nxt, _depth=_depth + 1)
            self._preview_streak = 0
            return data
        return None


def _usable(res: dict | None) -> dict | None:
    """A plain good reply from the browser, else None (then fetch_page asks again, with its retries and redirects)."""
    if not res or not res.get("ok") or res.get("status") != 200:
        return None
    try:
        data = json.loads(res.get("text") or "{}")
    except ValueError:
        return None
    resp = data.get("RESPONSE") or {}
    redir = ((resp.get("pageMeta") or {}).get("redirectionObject") or {}).get("url")
    return data if resp.get("slots") or not redir else None


def department_sources(db: sqlite3.Connection, only: list[str] | None = None) -> list[dict]:
    """Flipkart's own departments, read to the end; the ones finished longest ago first, in case time runs out."""
    row = db.execute("SELECT v FROM meta WHERE k='departments_done'").fetchone()
    done = json.loads(row[0]) if row else {}
    out = [{"name": d["name"], "sub": "", "sid": d["sid"], "read_all": True,
            "uri": f"/hyperlocal/pr?sid={up.quote(d['sid'], safe='')}&marketplace=HYPERLOCAL&sort=discount"} for d in DEPARTMENTS]
    if only:
        out = [s for s in out if any(w.strip().lower() in s["name"].lower() for w in only if w.strip())]
    return sorted(out, key=lambda s: done.get(s["sid"], 0))


def scan_until(t0: float) -> float:
    """When to stop asking for pages: SCAN_MAX_S into the scan, or JOB_MAX_S into the GitHub job if that is sooner
    (25 Dec 2026: the machine took 10 minutes to set up, and the job was cut off before the database was saved)."""
    start = os.getenv("FK_JOB_START", "")
    return min(t0 + SCAN_MAX_S, float(start) + JOB_MAX_S) if start.isdigit() else t0 + SCAN_MAX_S


def run_once(db: sqlite3.Connection, client_factory=None, send=send_telegram,
             only: list[str] | None = None, browser_client: FlipkartBrowserClient | None = None) -> dict:
    """One Flipkart Minutes pass across all 64 sources (+ discovered subcategories). Dry run never marks or seeds."""
    t0 = time.time()
    until = scan_until(t0)
    stats = {"items": 0, "in_stock": 0, "deals": 0, "sent": 0, "silent": 0, "errors": 0,
             "categories": 0, "discovered": 0, "requests": 0, "throttled": 0, "blocked": False}
    pin = pincode()
    ck = load_cookie()
    if browser_client is None and client_factory is None:
        lat, lon = location()
        if ck and not USE_BROWSER:
            client_factory = lambda: FlipkartClient(pin=pin, cookie=ck)
        elif lat and lon and USE_BROWSER:
            browser_client = FlipkartBrowserClient(lat, lon, pin=pin)
        elif ck:
            client_factory = lambda: FlipkartClient(pin=pin, cookie=ck)
        else:
            slog.error("fk_no_location", why="set FK_LAT/FK_LON (or BLINKIT_LAT/BLINKIT_LON) or FLIPKART_COOKIE")
            stats["errors"] += 1
            return stats
    owns_browser = browser_client is not None and client_factory is None

    sources = [s for s in SOURCES if ENABLE_PRICE_ERROR or not s.get("is_price_error_scan")]
    if only:
        want = [x.strip().lower() for x in only if x.strip()]
        sources = [s for s in sources if any(w in s["name"].lower() for w in want)]

    is_seeded = seeded(db)
    if MODE != "send":
        slog.info("fk_dry_run", why="alerts are listed as fk_deal; nothing is sent, marked, or seeded")

    prune_history(db, t0)
    db.execute("DELETE FROM near_miss WHERE last_ts < ?", (t0 - NEAR_DAYS * 86400,))
    near: dict = {"new": 0, "seen": 0, "cats": {}}
    seen_ids: set[str] = set()
    seen_uris: set[str] = {sanitize_page_uri(s["uri"]) for s in sources}
    discovered_queue: list[dict] = []

    def process(items: list[dict]) -> int:
        cat_deals = 0
        for it in items:
            if it["id"] in seen_ids:
                continue
            seen_ids.add(it["id"])
            now = time.time()
            stats["items"] += 1
            stats["in_stock"] += not it["outOfStock"]
            kind = device_kind(it, db)
            reason, usual = device_alert(db, it, now) if kind else ("", 0.0)
            alert = bool(reason) if kind else should_alert(db, it)
            history = history_line(db, it["id"], now, it["price"]) if alert else ""
            if reason:
                # sent before the new price is stored: if Telegram fails, the next scan sees the same change again
                cat_deals += 1
                stats["deals"] += 1
                slog.info("fk_device", kind=kind, reason=reason, price=it["price"], usual=usual, mrp=it["mrp"],
                          title=it["name"][:80], url=it["url"])
                if not send(device_message(it, kind, reason, usual, history)):
                    stats["errors"] += 1
                    continue
                stats["sent"] += 1
            record(db, it, now)
            if not it.get("outOfStock"):
                record_price(db, it["id"], it["price"], now)
            if is_near_miss(it):
                is_new, need, rule = note_near_miss(db, it, now)
                near["seen"] += 1
                if is_new:
                    near["new"] += 1
                    ck = it.get("cat") or "?"
                    near["cats"][ck] = near["cats"].get(ck, 0) + 1
                    slog.info("fk_near_miss", pct=it["discount"], need=need, rule=rule,
                              price=it["price"], mrp=it["mrp"], cat=ck, sub=it.get("sub", ""),
                              title=it["name"][:80], url=it["url"])
            if reason:
                if MODE == "send":
                    mark_alerted(db, it, now)
            elif alert:
                cat_deals += 1
                stats["deals"] += 1
                slog.info("fk_deal", pct=it["discount"], need=needed_pct(it), price=it["price"], mrp=it["mrp"],
                          cat=it["cat"], sub=it["sub"], title=it["name"][:80], url=it["url"])
                if send(message(it, history)):
                    if MODE == "send":
                        mark_alerted(db, it, now)
                    stats["sent"] += 1
                else:
                    stats["errors"] += 1
        return cat_deals

    def handle(src: dict, prods: list[dict], subs: list[dict], pages: int, collect_subs: bool) -> None:
        stats["categories"] += 1
        deals = process(prods)
        db.commit()
        slog.info("fk_category", cat=src["name"], sub=src.get("sub", ""), items=len(prods),
                  pages=pages, deals=deals, subs_found=len(subs) if collect_subs else 0)
        if collect_subs and DISCOVER_SUBS:
            for sc in subs:
                u = sanitize_page_uri(sc["uri"])
                if u and u not in seen_uris:
                    seen_uris.add(u)
                    discovered_queue.append({"name": src["name"], "sub": sc["name"], "uri": u})

    def process_department(items: list[dict]) -> None:
        # A product already on record keeps its category, so its bar doesn't depend on which list showed it this time.
        for it in items:
            if it["id"] not in seen_ids:
                row = db.execute("SELECT cat, sub FROM items WHERE id=?", (it["id"],)).fetchone()
                if row and row[0]:
                    it["cat"], it["sub"] = row[0], row[1] or ""
        before = stats["items"]
        process(items)
        stats["department_only"] += stats["items"] - before
        db.commit()

    def read_departments() -> None:
        depts = department_sources(db, only)
        row = db.execute("SELECT v FROM meta WHERE k='departments_done'").fetchone()
        done = json.loads(row[0]) if row else {}
        for src, prods, _, pages, finished in fetch_sources(browser_client, depts, max_pages=DEPT_MAX_PAGES, until=until,
                                                            on_items=process_department):
            stats["departments"] += finished
            if finished:
                done[src["sid"]] = int(time.time())
            slog.info("fk_department", dept=src["name"], sid=src["sid"], items=len(prods), pages=pages, finished=finished)
        stats["departments_left"] = len(depts) - stats["departments"]
        if MODE == "send":
            db.execute("INSERT OR REPLACE INTO meta VALUES ('departments_done', ?)", (json.dumps(done),))

    def run_batch(batch: list[dict], collect_subs: bool) -> None:
        if browser_client is not None:
            # Handled in the batch's order, not the order they finish: a product in two lists takes the first one's bar.
            place, ready, turn = {id(src): i for i, src in enumerate(batch)}, {}, 0
            for src, prods, subs, pages, _ in fetch_sources(browser_client, batch, max_pages=MAX_PAGES, until=until):
                ready[place[id(src)]] = (src, prods, subs, pages)
                while turn in ready:
                    handle(*ready.pop(turn), collect_subs)
                    turn += 1
            for i in sorted(ready):
                handle(*ready[i], collect_subs)
            return

        def worker(src: dict):
            c = client_factory()
            try:
                prods, subs, pages = fetch_source(c, src, max_pages=MAX_PAGES)
                return src, prods, subs, pages, c.requests, c.throttled, None
            except Blocked as e:
                return src, [], [], 0, c.requests, c.throttled, e
            finally:
                c.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, WORKERS)) as ex:
            for src, prods, subs, pages, reqs, thr, err in ex.map(worker, batch):
                stats["requests"] += reqs
                stats["throttled"] += thr
                if err is not None:
                    raise err
                handle(src, prods, subs, pages, collect_subs)

    try:
        # 0. Discover all live categories from the 18 Minutes store tabs (Mobiles, Beauty, Pet Store, Healthcare, etc.)
        if DISCOVER_TABS and not only and STORE_TABS and browser_client is not None:
            known_sids = set()
            for s in sources:
                q = up.parse_qs(up.urlparse(sanitize_page_uri(s["uri"])).query)
                for sid in q.get("sid", []):
                    known_sids.add(sid)
            tab_added = 0
            for tab in STORE_TABS:
                td = browser_client.fetch_page(tab["uri"])
                if not td:
                    continue
                for cat_entry in extract_tab_categories(td, tab_name=tab["name"]):
                    sid = cat_entry.get("sid", "")
                    if sid and sid not in known_sids and cat_entry["uri"] not in seen_uris:
                        known_sids.add(sid)
                        seen_uris.add(cat_entry["uri"])
                        discovered_queue.append(cat_entry)
                        tab_added += 1
            slog.info("fk_tabs_scanned", tabs=len(STORE_TABS), new_sids=tab_added)

        run_batch(sources, collect_subs=True)
        if discovered_queue and not only:
            stats["discovered"] = len(discovered_queue)
            slog.info("fk_discovered", subcategories=len(discovered_queue))
            run_batch(discovered_queue, collect_subs=False)
        # 25 Dec 2026 (user: "Yes build"): about half of what the departments listed was in no list read above.
        if browser_client is not None and DEPARTMENTS_ON and DEPARTMENTS:
            stats.update(departments=0, departments_left=0, department_only=0)
            read_departments()
    except Blocked as e:
        stats["blocked"] = True
        slog.error("fk_blocked", why=str(e))
    finally:
        if browser_client is not None:
            stats["requests"] = browser_client.requests
            stats["throttled"] = browser_client.throttled
            if owns_browser:
                browser_client.close()

    db.commit()
    ok = not stats["blocked"] and stats["items"] and not stats["errors"]
    if not is_seeded and ok and not only and MODE == "send":
        db.execute("INSERT OR REPLACE INTO meta VALUES ('seeded', ?)", (str(int(t0)),))
        db.commit()
        slog.info("fk_seeded", items=stats["items"], deals=stats["silent"])
    by_cat = ",".join(f"{k}:{v}" for k, v in sorted(near["cats"].items(), key=lambda x: -x[1])[:10]) or "none"
    slog.info("fk_near_miss_summary", new=near["new"], in_stock_now=near["seen"], within_pct=NEAR_PCT, by_category=by_cat)
    stats["near_misses"] = near["new"]
    slog.info("fk_run_done", **stats, elapsed_s=round(time.time() - t0))
    return stats
