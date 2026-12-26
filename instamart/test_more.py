"""More offline tests: reading Instamart replies, the browser client, the delivery location, whole passes, merging and
the workflow file. Nothing is sent and no network is used. Run: python -m unittest -v"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import urllib.parse as up
from pathlib import Path
from unittest import mock

os.environ.setdefault("LOG_DIR", tempfile.mkdtemp())
os.environ["IM_STORE_ID"] = "1"

import instamart  # noqa: E402
import merge_db  # noqa: E402
import rules  # noqa: E402

BASE = Path(__file__).resolve().parent.parent  # repo root


def prod(spin, price, mrp, pod="1", instock=True, pid="P", name=None, brand="B", qty="1 pc", nanos=0, limit=2):
    name = name or f"Thing {spin}"
    return {"productId": pid, "parentProductId": "", "displayName": name, "inStock": instock,
            "variations": [{"spinId": spin, "podId": pod, "displayName": name, "brandName": brand,
                            "quantityDescription": qty, "inventory": {"inStock": instock},
                            "cartAllowedQuantity": {"allowedQuantity": limit},
                            "price": {"mrp": {"units": str(mrp), "nanos": 0},
                                      "offerPrice": {"units": str(price), "nanos": nanos}}}]}


def page(products, nxt=None):
    d = {"data": {"cards": [{"items": products}]}}
    if nxt is not None:
        d["data"]["pageOffset"] = {"nextEndPoint": f"/api/x?offset={nxt[0]}&itemsOffset={nxt[1]}"}
    return d


def cat_page(subs, lat=10.501, lng=70.501):
    return {"cards": [{"deepLink": f"/api/v1/instamart/category_listing_filter?categoryName=C&filterName={up.quote_plus(n)}"
                                   f"&filterId={fid}&taxonomyType=t&latitude={lat}&longitude={lng}"} for fid, n in subs]}


class FakeClient:
    """Answers category pages from `cats` and subcategory pages from `pages[(sub, page_no)]`."""

    def __init__(self, cats, pages):
        self.cats, self.pages, self.calls = cats, pages, []
        self.stats = {"requests": 0, "ok": 0, "throttled": 0, "errors": 0}

    def sleep(self, s):
        pass

    def call(self, method, url, body=None):
        self.calls.append((url, body))
        if "category-listing/v2" in url:
            name = up.unquote(url.split("categoryName=")[1].split("&")[0])
            return self.cats.get(name)
        if body is None:  # e.g. the live category list (im-footer): not offered, as when it is throttled
            return None
        return self.pages.get((body["filterName"], int(up.parse_qs(up.urlsplit(url).query)["pageNo"][0])))


class Parsing(unittest.TestCase):
    def test_other_store_ignored(self):
        got = instamart.parse_items(page([prod("A", 10, 100), prod("B", 10, 100, pod="999")]), "1")
        self.assertEqual(set(got), {"A"})

    def test_price_with_paise(self):
        it = instamart.parse_items(page([prod("A", 49, 100, nanos=500000000)]), "1")["A"]
        self.assertAlmostEqual(it["price"], 49.5)
        self.assertEqual(it["pct"], 50.5)

    def test_no_discount_is_zero(self):
        self.assertEqual(instamart.parse_items(page([prod("A", 120, 100)]), "1")["A"]["pct"], 0.0)

    def test_missing_price_skipped(self):
        p = prod("A", 10, 100)
        del p["variations"][0]["price"]["mrp"]
        self.assertEqual(instamart.parse_items(page([p]), "1"), {})

    def test_stock_falls_back_to_product(self):
        p = prod("A", 10, 100, instock=False)
        del p["variations"][0]["inventory"]
        self.assertFalse(instamart.parse_items(page([p]), "1")["A"]["in"])

    def test_next_page(self):
        self.assertEqual(instamart.next_page(page([], nxt=(2, "40"))), (2, "40"))
        self.assertIsNone(instamart.next_page(page([])))
        self.assertIsNone(instamart.next_page({"data": {"pageOffset": {"nextEndPoint": "/x?foo=1"}}}))

    def test_footer_categories(self):
        data = {"a": [{"link": "https://instamart.in/c/fresh-vegetables/st", "text": "Fresh Vegetables"},
                      {"link": "https://instamart.in/c/masalas/t5", "text": "Masalas"},
                      {"link": "https://instamart.in/c/fashion/imt", "text": " Fashion "},
                      {"link": "https://instamart.in/c/odd/zz9", "text": "Odd"}]}
        self.assertEqual(instamart.footer_categories(data), [("Fresh Vegetables", "Speciality taxonomy 1"),
                                                             ("Masalas", "taxonomy 5"), ("Fashion", "IM Meatsy")])

    def test_matcher_hides_the_time(self):
        m = instamart.matcher(1797412338073)
        a = instamart._ALPHA
        raw = "".join(a[(a.index(c) - 7) % 62] for c in m)
        self.assertEqual(len(m), 23)
        self.assertEqual(raw[5:18], "1797412338073")

    def test_subcategories_no_duplicates(self):
        self.assertEqual(instamart.subcategories(cat_page([("1", "A"), ("1", "A"), ("2", "B & C")])),
                         [("1", "A"), ("2", "B & C")])


class Pass(unittest.TestCase):
    """fetch_all against a fake Instamart."""

    def test_stops_once_below_the_line(self):
        pages = {("Toys", 0): page([prod("A", 5, 100), prod("B", 50, 100)], nxt=(1, "20")),
                 ("Toys", 1): page([prod("C", 60, 100)], nxt=(2, "40")),       # best 40% < 60 - 5: stop here
                 ("Toys", 2): page([prod("D", 10, 100)])}
        c = FakeClient({"Toys and Stationery": cat_page([("9", "Toys")])}, pages)
        items = instamart.fetch_all(c, "1", categories=[("Toys and Stationery", "IM Meatsy")])
        self.assertEqual(set(items), {"A", "B", "C"})

    def test_page_cap(self):
        pages = {("Toys", n): page([prod(f"S{n}", 5, 100)], nxt=(n + 1, str(n * 20))) for n in range(50)}
        c = FakeClient({"Toys and Stationery": cat_page([("9", "Toys")])}, pages)
        self.assertEqual(len(instamart.fetch_all(c, "1", pages=4, categories=[("Toys and Stationery", "IM Meatsy")])), 4)

    def test_category_owner_leaves_other_workers_subcategories_alone(self):
        plan = [p for p in rules.worker_plan("clearance") if p["cat"] == "Fashion"]
        lifestyle_sub = next(s for s in rules.DATA["workers"]["lifestyle"]["categories"]["Fashion"])
        clearance_sub = next(s for s in rules.DATA["workers"]["clearance"]["categories"]["Fashion"])
        pages = {(clearance_sub, 0): page([prod("A", 5, 100)]), (lifestyle_sub, 0): page([prod("B", 5, 100)])}
        c = FakeClient({"Fashion": cat_page([("1", clearance_sub), ("2", lifestyle_sub)])}, pages)
        items = instamart.fetch_all(c, "1", plan=plan)
        self.assertEqual(set(items), {"A"})
        self.assertEqual(items["A"]["thr"], 89)

    def test_category_failing_twice_is_reported(self):
        c = FakeClient({}, {})
        report = {}
        instamart.fetch_all(c, "1", categories=[("Masalas", "taxonomy 5")], report=report)
        self.assertEqual(report["failed_categories"], ["Masalas"])
        self.assertEqual(len(c.calls), 2)

    def test_error_reply_retried_once(self):
        err = {"stack": None, "statusCode": 1, "statusMessage": "rpc error: code = Internal desc = error fetching collection"}
        replies = [err, cat_page([("9", "Toys")])]
        c = FakeClient({}, {("Toys", 0): page([prod("A", 5, 100)])})
        c.cats = type("Once", (), {"get": lambda self, name: replies.pop(0)})()
        report = {}
        items = instamart.fetch_all(c, "1", categories=[("Toys and Stationery", "IM Meatsy")], report=report)
        self.assertEqual((set(items), report["failed_categories"]), ({"A"}, []))

    def blank_pass(self, replies, subs=("Oats",), pages=None):
        """One pass where a section answers with `replies[(name, page)]` first, then normally."""
        full = pages or {(n, 0): page([prod(n, 5, 100)]) for n in subs}
        c = FakeClient({"Cereals": cat_page([(str(i), n) for i, n in enumerate(subs)])}, full)
        normal, waits = c.call, []

        def call(method, url, body=None):
            got = normal(method, url, body)
            if body is not None:
                left = replies.get((body["filterName"], int(up.parse_qs(up.urlsplit(url).query)["pageNo"][0])))
                if left:
                    r = left.pop(0)
                    if isinstance(r, Exception):
                        raise r
                    return r
            return got
        c.call, c.sleep = call, waits.append
        seen, report = [], {}
        items = instamart.fetch_all(c, "1", categories=[("Cereals", "taxonomy 5")], on_item=lambda i: seen.append(i["spin"]),
                                    report=report)
        reads = sum(1 for _, b in c.calls if b is not None)
        return set(items), seen, report, reads, waits

    def test_no_blank_section_no_retry(self):
        items, _, report, reads, waits = self.blank_pass({})
        self.assertEqual((items, reads, waits, report["sections_blank"]), ({"Oats"}, 1, [], 0))

    def test_blank_section_read_again(self):
        items, seen, report, reads, _ = self.blank_pass({("Oats", 0): [page([]), None]}, subs=("Oats", "Muesli"))
        self.assertEqual((items, sorted(seen), reads), ({"Oats", "Muesli"}, ["Muesli", "Oats"], 4))
        self.assertEqual((report["sections_blank"], report["sections_still_blank"]), (1, 0))

    def test_always_blank_section_tried_3_times(self):
        items, _, report, reads, waits = self.blank_pass({("Oats", 0): [page([])] * 9})
        self.assertEqual((items, reads, len(waits), report["sections_still_blank"]), (set(), 4, 3, 1))

    def test_no_reply_on_a_later_page_resumes_there(self):
        pages = {("Oats", 0): page([prod("A", 5, 100)], nxt=(1, "20")), ("Oats", 1): page([prod("B", 5, 100)])}
        items, seen, _, reads, _ = self.blank_pass({("Oats", 1): [None]}, pages=pages)
        self.assertEqual((items, seen, reads), ({"A", "B"}, ["A", "B"], 3))

    def test_empty_last_page_is_not_blank(self):
        pages = {("Oats", 0): page([prod("A", 5, 100)], nxt=(1, "20")), ("Oats", 1): page([])}
        self.assertEqual(self.blank_pass({}, pages=pages)[2]["sections_blank"], 0)

    def test_many_blank_sections_wait_longer(self):
        subs = tuple(f"S{i}" for i in range(6))
        items, _, _, _, waits = self.blank_pass({(s, 0): [page([])] for s in subs}, subs=subs)
        self.assertEqual((items, waits), (set(subs), [instamart.BLANK_WAITS_S[0]]))

    def test_throttled_during_retry_keeps_the_pass(self):
        items, _, report, _, _ = self.blank_pass({("Oats", 0): [page([]), instamart.Throttled("x")]}, subs=("Oats", "Muesli"))
        self.assertEqual((items, report["sections_still_blank"]), ({"Muesli"}, 1))

    def test_wrong_city_is_flagged(self):
        c = FakeClient({"Masalas": cat_page([("1", "A")], lat=12.909, lng=77.697)}, {})
        with mock.patch.dict(os.environ, {"IM_LAT": "10.501", "IM_LNG": "70.501"}), \
                mock.patch.object(instamart.slog, "warn") as warn:
            instamart.fetch_all(c, "1", categories=[("Masalas", "taxonomy 5")])
        served = [k for a, k in warn.call_args_list if a and a[0] == "im_served_location"]
        self.assertTrue(served and served[0]["wrong_city"])

    def test_coordinates_never_logged(self):
        """The repo's logs are public: the location may be checked but never written out."""
        bad = cat_page([], lat=10.5012345, lng=70.5012345)  # no subcategories: its reply gets logged
        c = FakeClient({"Masalas": cat_page([("1", "A")], lat=10.5012345, lng=70.5012345), "Spices": bad}, {})
        logged = []
        rec = lambda *a, **k: logged.append(repr((a, k)))
        env = {"IM_LAT": "10.5012345", "IM_LNG": "70.5012345", "IM_ADDRESS": "Test Street"}
        with mock.patch.dict(os.environ, env), mock.patch.object(instamart.slog, "info", rec), \
                mock.patch.object(instamart.slog, "warn", rec):
            instamart.fetch_all(c, "1", categories=[("Masalas", "taxonomy 5"), ("Spices", "taxonomy 5")])
            bc = instamart.BrowserClient(gap_s=0, sleep=lambda s: None)
            with mock.patch.dict(sys.modules, fake_playwright(FakePage([]), [])):
                bc._ensure_browser()
        self.assertTrue(any("im_location_set" in x for x in logged))
        self.assertTrue(any("im_category_failed" in x for x in logged))
        logged.append(instamart._safe({"a": "x?latitude=10.5012345&longitude=70.5012345", "lat": 10.5012345, "lng": 70.5012345}))
        for x in logged:
            for v in ("10.50", "70.50", "Test Street"):
                self.assertNotIn(v, x)

    def test_right_city_not_flagged(self):
        c = FakeClient({"Masalas": cat_page([("1", "A")])}, {})
        with mock.patch.dict(os.environ, {"IM_LAT": "10.5012345", "IM_LNG": "70.5012345"}), \
                mock.patch.object(instamart.slog, "info") as info:
            instamart.fetch_all(c, "1", categories=[("Masalas", "taxonomy 5")])
        served = [k for a, k in info.call_args_list if a and a[0] == "im_served_location"]
        self.assertTrue(served and not served[0]["wrong_city"])


class FakePage:
    def __init__(self, replies):
        self.replies = list(replies)

    def goto(self, url, **kw):
        return types.SimpleNamespace(status=200)

    def evaluate(self, js, args):
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def fake_playwright(page, cookies):
    ctx = types.SimpleNamespace(add_cookies=cookies.extend, new_page=lambda: page)
    browser = types.SimpleNamespace(new_context=lambda **kw: ctx, close=lambda: None)
    pw = types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda **kw: browser), stop=lambda: None)
    mod = types.ModuleType("playwright.sync_api")
    mod.sync_playwright = lambda: types.SimpleNamespace(start=lambda: pw)
    return {"playwright": types.ModuleType("playwright"), "playwright.sync_api": mod}


class Browser(unittest.TestCase):
    def client(self, replies, env=None):
        cookies = []
        c = instamart.BrowserClient(gap_s=0, sleep=lambda s: None)
        env = env if env is not None else {"IM_LAT": "10.5012345", "IM_LNG": "70.5012345", "IM_ADDRESS": "Test Street"}
        with mock.patch.dict(sys.modules, fake_playwright(FakePage(replies), cookies)), \
                mock.patch.dict(os.environ, env):
            if not env:
                os.environ.pop("IM_LAT", None), os.environ.pop("IM_LNG", None)
            c._ensure_browser()
        return c, cookies

    def test_location_cookie(self):
        _, cookies = self.client([])
        self.assertEqual(len(cookies), 1)
        ck = cookies[0]
        self.assertEqual((ck["name"], ck["domain"], ck["path"]), ("userLocation", "instamart.in", "/"))
        loc = json.loads(up.unquote(ck["value"]))
        self.assertEqual((loc["lat"], loc["lng"], loc["address"]), (10.5012345, 70.5012345, "Test Street"))
        self.assertNotIn(" ", ck["value"])  # cookie values cannot hold raw spaces

    def test_no_location_no_cookie(self):
        _, cookies = self.client([], env={})
        self.assertEqual(cookies, [])

    def ok(self, obj):
        return {"ok": True, "status": 200, "text": json.dumps(obj)}

    def test_throttle_then_ok(self):
        c, _ = self.client([{"ok": True, "status": 429, "text": ""}, {"ok": True, "status": 200, "text": '{"statusCode":429}'},
                            self.ok({"x": 1})])
        self.assertEqual(c.call("GET", "u"), {"x": 1})
        self.assertEqual((c.stats["throttled"], c.stats["ok"], c.consec), (2, 1, 0))

    def test_five_throttles_give_up_on_that_request_after_longer_waits(self):
        c, _ = self.client([{"ok": True, "status": 429, "text": ""}] * 5)
        slept = []
        c.sleep = slept.append
        self.assertIsNone(c.call("GET", "u"))
        self.assertEqual(c.consec, 5)
        backoff = [round(s) for s in slept if s >= 2.5]
        self.assertEqual(len(backoff), 4)
        for got, want in zip(backoff, (3, 6, 12, 20)):
            self.assertTrue(want * 0.8 <= got <= want * 1.2, (got, want))

    def test_speed_stays_the_same_after_throttles(self):
        c, _ = self.client([{"ok": True, "status": 429, "text": ""}] * 3 + [self.ok({})])
        c.call("GET", "u")
        self.assertEqual(c.gap, 0)

    def test_many_throttles_in_a_row_stop_the_pass(self):
        c, _ = self.client([{"ok": True, "status": 429, "text": ""}] * 20)
        with self.assertRaises(instamart.Throttled):
            for _ in range(5):
                c.call("GET", "u")

    def test_empty_reply_stops_the_pass(self):
        c, _ = self.client([{"ok": True, "status": 200, "text": "  "}])
        with self.assertRaises(instamart.Throttled):
            c.call("GET", "u")

    def test_server_error_returns_none(self):
        c, _ = self.client([{"ok": True, "status": 500, "text": "oops"}])
        self.assertIsNone(c.call("GET", "u"))

    def test_fetch_failure_retried(self):
        c, _ = self.client([{"ok": False, "status": 0, "text": "Failed to fetch"}, RuntimeError("page crashed"),
                            self.ok([1])])
        self.assertEqual(c.call("GET", "u"), [1])
        self.assertEqual(c.stats["errors"], 2)

    def test_bad_json_returns_none(self):
        c, _ = self.client([{"ok": True, "status": 200, "text": "<html>"}])
        self.assertIsNone(c.call("GET", "u"))


def item(spin, price, mrp, cat="Fashion", sub="T- Shirt", thr=89, name=None, instock=True):
    return {"spin": spin, "pid": "P" + spin, "ppid": "", "name": name or f"Tee {spin}", "brand": "Plain", "qty": "",
            "price": price, "mrp": mrp, "pct": round((1 - price / mrp) * 100, 1), "in": instock, "cat": cat, "sub": sub,
            "max_qty": 1, "thr": thr}


class WholeRun(unittest.TestCase):
    """run_once with a fake fetch: first pass, sending, repeats, failed sends, cut passes."""

    def setUp(self):
        self.db = instamart.db_open(os.path.join(tempfile.mkdtemp(), "a.db"))
        self.sent = []
        self.ok = True

    def send(self, text):
        self.sent.append(text)
        return self.ok

    def run_with(self, items, raise_=None):
        def fetch(client, sid, on_item=None, report=None):
            for it in items:
                on_item(dict(it))
            if raise_:
                raise raise_
            return {it["spin"]: it for it in items}
        client = types.SimpleNamespace(stats={"requests": 1, "ok": 1, "throttled": 0, "errors": 0})
        with mock.patch.object(instamart, "write_status"):
            return instamart.run_once(self.db, client=client, send=self.send, fetch=fetch)

    def seed(self):
        self.db.execute("INSERT INTO meta VALUES ('seeded', '1')")

    def test_first_pass_sends_then_deduplicates(self):
        st = self.run_with([item("A", 5, 100)])
        self.assertEqual((len(self.sent), st["silent"]), (1, 0))
        self.assertTrue(instamart.seeded(self.db))
        self.run_with([item("A", 5, 100)])
        self.assertEqual(len(self.sent), 1)

    def test_cut_first_pass_stays_unseeded(self):
        st = self.run_with([item("A", 5, 100)], raise_=instamart.Throttled("x"))
        self.assertTrue(st["error"])
        self.assertFalse(instamart.seeded(self.db))

    def test_sends_once(self):
        self.seed()
        self.run_with([item("A", 5, 100), item("B", 50, 100)])
        self.assertEqual(len(self.sent), 1)
        self.run_with([item("A", 5, 100)])
        self.assertEqual(len(self.sent), 1)

    def test_alert_ts_is_actual_check_time_not_run_start(self):
        """If another worker saw a higher price at t0+180s and this worker alerted at t0+300s, alert_ts must be
        t0+300s so the next run does not falsely think the deal ended during the same pass."""
        self.seed()
        times = iter([10000.0, 10300.0, 10301.0, 10302.0])
        with mock.patch.object(instamart.time, "time", side_effect=lambda: next(times, 10302.0)):
            self.run_with([item("A", 5, 100)])
        alert_ts = self.db.execute("SELECT alert_ts FROM items WHERE spin='A'").fetchone()[0]
        self.assertEqual(alert_ts, 10300.0)
        instamart.record_price(self.db, "A", 100.0, 10180.0)  # seen higher earlier in the same run
        self.assertFalse(instamart.should_alert(self.db, item("A", 5, 100)))

    def test_failed_send_retried_next_run(self):
        self.seed()
        self.ok = False
        self.run_with([item("A", 5, 100)])
        self.ok = True
        self.run_with([item("A", 5, 100)])
        self.assertEqual(len(self.sent), 2)
        self.run_with([item("A", 5, 100)])
        self.assertEqual(len(self.sent), 2)

    def test_out_of_stock_then_back(self):
        self.seed()
        self.run_with([item("A", 5, 100, instock=False)])
        self.assertEqual(self.sent, [])
        self.run_with([item("A", 5, 100)])
        self.assertEqual(len(self.sent), 1)

    def test_message_shape(self):
        self.seed()
        with mock.patch.dict(os.environ, {"IM_PINCODE": "999999"}):
            self.run_with([item("A", 5, 100)])
        msg = self.sent[0]
        self.assertTrue(msg.startswith("Plain|PRICE- 5|MRP- 100"))
        for part in ("95% Off: Tee A", "Limit: 1 per order", "PINCODE: 999999",
                     "https://www.swiggy.com/instamart/item/PA?storeId=1&spin=A"):
            self.assertIn(part, msg)

    def test_history_in_second_alert(self):
        self.seed()
        self.run_with([item("A", 10, 100)])
        time.sleep(0.01)
        self.run_with([item("A", 5, 100)])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Previous: 10", self.sent[1])

    def test_phone_crash_below_3000_without_mrp(self):
        self.seed()
        p = lambda spin, price: dict(item(spin, price, price, cat="Electronics and Appliances", sub="Mobiles", thr=70), name="Phone")
        self.run_with([p("P1", 49900), p("P2", 1500)])
        self.assertEqual(self.sent, [])
        time.sleep(0.01)
        self.run_with([p("P1", 2500), p("P2", 1200)])                 # P2 is a basic phone: stays out
        self.assertEqual(len(self.sent), 1)
        self.assertIn("PHONE PRICE DROP|PRICE- 2,500|USUAL- 49,900", self.sent[0])

    def test_phone_loot_and_price_drop(self):
        self.seed()
        phone = dict(item("P1", 9000, 40000, cat="Electronics and Appliances", sub="Mobiles", thr=70), name="Galaxy M")
        self.run_with([phone])
        self.assertIn("PHONE LOOT DEAL", self.sent[-1])
        self.run_with([phone])
        self.assertEqual(len(self.sent), 1)
        time.sleep(0.01)
        self.run_with([dict(phone, price=8000, pct=80.0)])
        self.assertEqual(len(self.sent), 2)


class Merging(unittest.TestCase):
    def make(self, path, seeded=True, rows=(), runs=()):
        db = instamart.db_open(path)
        for it, t, alerted in rows:
            instamart.record(db, it, t)
            if alerted:
                instamart.mark_alerted(db, it, t)
        for r in runs:
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?)", r)
        if seeded:
            db.execute("INSERT INTO meta VALUES ('seeded', '5')")
        db.commit()
        db.close()
        return path

    def test_seeded_kept_when_all_seeded(self):
        t = tempfile.mkdtemp()
        out = os.path.join(t, "o.db")
        self.assertTrue(merge_db.merge(out, [self.make(os.path.join(t, f"{i}.db")) for i in range(3)])["seeded"])

    def test_history_stretches_merge(self):
        t = tempfile.mkdtemp()
        a = self.make(os.path.join(t, "a.db"), runs=[("S", 10, 100, 200, 3)])
        b = self.make(os.path.join(t, "b.db"), runs=[("S", 10, 100, 300, 5), ("S", 8, 400, 400, 1)])
        out = os.path.join(t, "o.db")
        merge_db.merge(out, [a, b])
        db = sqlite3.connect(out)
        self.assertEqual(db.execute("SELECT price, first_ts, last_ts, checks FROM runs ORDER BY first_ts").fetchall(),
                         [(10.0, 100.0, 300.0, 5), (8.0, 400.0, 400.0, 1)])

    def test_low_and_first_seen_kept(self):
        t = tempfile.mkdtemp()
        a = self.make(os.path.join(t, "a.db"), rows=[(item("S", 50, 100), 100, False)])
        b = self.make(os.path.join(t, "b.db"), rows=[(item("S", 70, 100), 200, False)])
        out = os.path.join(t, "o.db")
        merge_db.merge(out, [b, a])
        db = sqlite3.connect(out)
        self.assertEqual(db.execute("SELECT price, low, first_seen, last_seen FROM items").fetchone(), (70.0, 50.0, 100.0, 200.0))

    def test_worker_that_started_empty_does_not_make_next_run_silent(self):
        """If one worker's download of the shared database fails it starts empty (unseeded). The merged file must
        still count as seeded, or the next run sends nothing at all."""
        t = tempfile.mkdtemp()
        ins = [self.make(os.path.join(t, f"{i}.db")) for i in range(8)] + [self.make(os.path.join(t, "empty.db"), seeded=False)]
        self.assertTrue(merge_db.merge(os.path.join(t, "o.db"), ins)["seeded"])


class Files(unittest.TestCase):
    def test_thresholds_consistent(self):
        d = rules.DATA
        for w, wd in d["workers"].items():
            for cat, subs in wd["categories"].items():
                self.assertIn(cat, d["taxonomy"], cat)
                for s, thr in subs.items():
                    self.assertTrue(0 < float(thr) <= 100, (w, cat, s))
        for cat, w in d["owners"].items():
            self.assertIn(w, d["workers"])
            self.assertIn(cat, d["workers"][w]["categories"], f"owner {w} does not scan {cat}")
        cats = {c for wd in d["workers"].values() for c in wd["categories"]}
        self.assertEqual(cats - set(d["owners"]), set(), "categories without an owner (their new subcategories go unscanned)")
        for b, v in list(d["brands"].items()) + list(d["brand_max_prices"].items()):
            self.assertGreater(float(v), 0, b)

    def test_each_listed_subcategory_scanned_by_exactly_one_worker(self):
        d = rules.DATA
        for cat in {c for wd in d["workers"].values() for c in wd["categories"]}:
            for w, wd in d["workers"].items():
                for sub, thr in wd["categories"].get(cat, {}).items():
                    scanners = [(o, rules.sub_threshold(e, sub)) for o in d["workers"] for e in rules.worker_plan(o)
                                if e["cat"] == cat and rules.sub_threshold(e, sub) is not None]
                    self.assertEqual(scanners, [(w, float(thr))], f"{cat}/{sub}")

    def test_every_builtin_category_has_a_worker(self):
        """Categories no worker lists (Puja Store, Paan Corner, new ones) go to the catch-all worker, even when the
        live category list cannot be read."""
        import scan
        c = FakeClient({}, {})
        plan = scan.plan_for(rules.CATCH_ALL, c)
        scanned = {rules.norm(p["cat"]) for p in plan} | rules.known_categories()
        self.assertEqual([n for n, _ in instamart.CATEGORIES if rules.norm(n) not in scanned], [])

    def test_workflow(self):
        import yaml
        wf = yaml.safe_load((BASE / ".github" / "workflows" / "scan.yml").read_text(encoding="utf-8"))
        scan = wf["jobs"]["scan"]
        self.assertEqual(scan["strategy"]["matrix"]["worker"], list(rules.DATA["workers"]))
        for k in ("IM_STORE_ID", "IM_LAT", "IM_LNG", "IM_ADDRESS", "IN_TELEGRAM_BOT_TOKEN", "IN_TELEGRAM_CHAT_ID"):
            self.assertEqual(scan["env"][k], "${{ secrets.%s }}" % k)
        self.assertEqual(scan["env"]["USE_BROWSER"], "true")
        self.assertIn("!cancelled()", wf["jobs"]["backup"]["if"])

    def test_chain_lands_on_half_hours_ist(self):
        from datetime import datetime, timedelta, timezone
        ist = timezone(timedelta(hours=5, minutes=30))
        for now in range(1797400000, 1797400000 + 3 * 86400, 337):
            nxt = (now // 1800 + 1) * 1800 + 30
            t = datetime.fromtimestamp(nxt, ist)
            self.assertEqual((t.minute % 30, t.second), (0, 30))
            self.assertTrue(0 < nxt - now <= 1830)

    def test_no_secrets_or_location_in_repo(self):
        for p in BASE.rglob("*"):
            if p.is_file() and ".git" not in p.parts and p.suffix in (".py", ".yml", ".json", ".md", ".txt"):
                t = p.read_text(encoding="utf-8", errors="ignore")
                # REAL_* are set only when running locally, so the real values never appear in this public file
                for bad in [v for v in (os.getenv("REAL_LAT"), os.getenv("REAL_LNG"), os.getenv("REAL_PIN"),
                                        os.getenv("REAL_STORE")) if v]:
                    self.assertNotIn(bad, t, f"a real location/store value is in {p.name}")


if __name__ == "__main__":
    unittest.main()
