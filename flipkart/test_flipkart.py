"""Unit tests for flipkart/flipkart.py."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flipkart  # noqa: E402


def _rome_std_item(pid="P1", title="Fortune Oil 1L", fsp=100, mrp=250, disc=60, disp="IN_STOCK", brand="Fortune"):
    return {
        "productInfo": {
            "value": {
                "listingId": f"L_{pid}",
                "baseUrl": f"/fortune-oil/p/{pid}?pid={pid}",
                "titles": {"title": title, "superTitle": brand},
                "pricing": {
                    "finalPrice": {"value": fsp},
                    "prices": [{"priceType": "MRP", "value": mrp}],
                    "totalDiscount": disc,
                },
                "availability": {"displayState": disp},
            }
        }
    }


def _wrap_slots(items):
    return {"RESPONSE": {"slots": [{"slotData": {"widget": {"data": {"products": items}}}}]}}


class ParseTests(unittest.TestCase):
    def test_standard_format_and_oos(self):
        data = _wrap_slots([
            _rome_std_item("P1", "Oil", 100, 350, 71),
            _rome_std_item("P2", "Ghee", 100, 350, 71, disp="OUT_OF_STOCK"),
        ])
        got = flipkart.parse_products(data, cat="Ghee")
        self.assertEqual(len(got), 2)
        self.assertFalse(got[0]["outOfStock"])
        self.assertTrue(got[1]["outOfStock"])
        self.assertIn("marketplace=HYPERLOCAL", got[0]["url"])
        self.assertIn("lid=L_P1", got[0]["url"])

    def test_dls_snb_and_swatches(self):
        data = {
            "RESPONSE": {
                "slots": [{
                    "widget": {
                        "data": {
                            "dlsData": {
                                "MRCSV_0": {
                                    "value": [{
                                        "value": {
                                            "snb_hl_text_0": {
                                                "value": {
                                                    "label_0": {"value": {"text": "Tata Salt"}},
                                                    "label_2": {"value": {"text": "75% off"}},
                                                    "label_3": {"value": {"text": "₹100"}},
                                                    "label_4": {"value": {"text": "₹25"}},
                                                }
                                            },
                                            "col_0": {"action": {"url": "/tata-salt/p/itm1?pid=TS1"}},
                                            "stepperData_0": {
                                                "action": {
                                                    "params": {
                                                        "shopId": "S1",
                                                        "listingId": "L1",
                                                        "widgetData": {
                                                            "data": {
                                                                "dlsData": {
                                                                    "swatch_list_0_0": {
                                                                        "value": {
                                                                            "scrollToListData_0": {
                                                                                "value": [{
                                                                                    "value": {
                                                                                        "stepperData_0": {
                                                                                            "action": {
                                                                                                "params": {
                                                                                                    "productId": "TS2",
                                                                                                    "listingId": "L2",
                                                                                                    "attributeValue": "2 kg",
                                                                                                    "fspUnlocked": 45,
                                                                                                    "mrp": 200,
                                                                                                    "discountPercentage": "78%",
                                                                                                }
                                                                                            }
                                                                                        }
                                                                                    }
                                                                                }]
                                                                            }
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                        },
                                                    },
                                                    "tracking": {"isAvailable": "true"},
                                                }
                                            },
                                        }
                                    }]
                                }
                            }
                        }
                    }
                }]
            }
        }
        got = flipkart.parse_products(data, cat="Salt")
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["price"], 25.0)
        self.assertEqual(got[0]["mrp"], 100.0)
        self.assertEqual(got[0]["discount"], 75)
        self.assertIn("shopId=S1", got[0]["url"])
        self.assertEqual(got[1]["id"], "pid_TS2")
        self.assertIn("(2 kg)", got[1]["name"])
        self.assertEqual(got[1]["discount"], 78)

    def test_dls_product_card_case_b(self):
        data = {
            "RESPONSE": {
                "slots": [{
                    "widget": {
                        "data": {
                            "dlsData": {
                                "gridData_1": {
                                    "value": [{
                                        "value": {
                                            "hp_reco_pmu_product-card": {
                                                "value": {
                                                    "label_2": {"value": {"text": "Cadbury Dairy Milk"}},
                                                    "label_4": {"value": {"text": "₹200"}},
                                                    "label_5": {"value": {"text": "₹50"}},
                                                    "label_15": {"value": {"text": "75% off"}},
                                                    "box_5": {"action": {"url": "/cdm/p/itm9?pid=C9"}},
                                                    "button_0": {"value": {"text": "Notify Me", "actionType": "NOTIFY_ME"}},
                                                }
                                            }
                                        }
                                    }]
                                }
                            }
                        }
                    }
                }]
            }
        }
        got = flipkart.parse_products(data)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["outOfStock"])
        self.assertEqual(got[0]["price"], 50.0)
        self.assertEqual(got[0]["mrp"], 200.0)

    def test_concatenated_mrp_fix_and_missing_mrp(self):
        p = flipkart._normalize("Widget", 472, 75037, 37, "", False)
        self.assertEqual(p["mrp"], 750.0)
        self.assertEqual(p["discount"], 37)
        p2 = flipkart._normalize("Widget2", 100, 0, 50, "", False)
        self.assertEqual(p2["price"], 100.0)
        self.assertEqual(p2["mrp"], 200.0)

    def test_sanitize_and_build_page_uri(self):
        u = flipkart.build_page_uri("/grocery/pr?sid=73z/bpe&marketplace=HYPERLOCAL", 2)
        self.assertIn("sid=73z%2Fbpe", u)
        self.assertIn("page=2", u)
        self.assertIn("sort=discount", u)

    def test_extract_subcategories_keeps_all(self):
        data = {
            "RESPONSE": {
                "slots": [{
                    "widget": {
                        "type": "STICKY_NAVIGATION_CARD_WIDGET",
                        "data": {
                            "renderableComponents": [
                                {"action": {"url": "/hyperlocal/diapers/pr?sid=73z/d"}, "value": {"contentTitle": {"text": "Baby Diapers"}}},
                                {"action": {"url": "/hyperlocal/snacks/pr?sid=73z/s"}, "value": {"contentTitle": {"text": "Snacks"}}},
                            ]
                        },
                    }
                }]
            }
        }
        subs = flipkart.extract_subcategories(data)
        self.assertEqual(len(subs), 2)
        self.assertEqual(subs[0]["name"], "Baby Diapers")


class RulesAndFlowTests(unittest.TestCase):
    def test_blacklist_and_trinkets_and_flash(self):
        self.assertTrue(flipkart.is_blacklisted({"name": "Spigen Back Cover for iPhone 15"}))
        self.assertTrue(flipkart.is_blacklisted({"name": "Designer Rakhi Combo"}))
        self.assertTrue(flipkart.is_blacklisted({"name": "FKM Envelopes"}))
        self.assertTrue(flipkart.is_blacklisted({"name": "Hookah Mouth Tip"}))
        self.assertFalse(flipkart.is_blacklisted({"name": "Relish Tomato Ketchup"}))
        self.assertFalse(flipkart.is_deal({"name": "FKM Envelopes", "price": 1, "mrp": 1, "discount": 0, "cat": "Office", "brand": "", "outOfStock": False}))
        self.assertFalse(flipkart.is_deal({"name": "Nui Oxidised Studs", "price": 59, "mrp": 899, "discount": 93, "cat": "home", "brand": "Nui", "outOfStock": False}))
        self.assertTrue(flipkart.is_deal({"name": "Mystery Loot Item", "price": 3, "mrp": 100, "discount": 97, "cat": "snacks", "brand": "X", "outOfStock": False}))

    def test_inflated_and_trusted_brand_thresholds(self):
        # Fire-Boltt (95% bar): 90% blocked, 95% allowed
        fb = {"name": "Fire-Boltt Legacy Smartwatch", "brand": "Fire-Boltt", "cat": "Electronics", "price": 1999, "mrp": 21000, "outOfStock": False}
        self.assertFalse(flipkart.is_deal(dict(fb, discount=90)))
        self.assertTrue(flipkart.is_deal(dict(fb, discount=95)))
        # boAt (92% bar): 89% blocked, 92% allowed
        bt = {"name": "boAt Airdopes 141", "brand": "boAt", "cat": "Electronics", "price": 899, "mrp": 4490, "outOfStock": False}
        self.assertFalse(flipkart.is_deal(dict(bt, discount=89)))
        self.assertTrue(flipkart.is_deal(dict(bt, discount=92)))
        # Mivi / Number / Zebronics (92% bar): 85% blocked
        mv = {"name": "Mivi SuperPods Hype TWS", "brand": "Mivi", "cat": "Electronics", "price": 1199, "mrp": 5999, "discount": 85, "outOfStock": False}
        self.assertFalse(flipkart.is_deal(mv))
        # Skullcandy removed from trusted_brands: gets Electronics 90% bar
        sk = {"name": "Skullcandy Ink'D Earbuds", "brand": "Skullcandy", "cat": "Electronics", "price": 1999, "mrp": 9999, "discount": 80, "outOfStock": False}
        self.assertEqual(flipkart.needed_pct(sk), 90.0)
        self.assertFalse(flipkart.is_deal(sk))
        # Sony (trusted cap 70%) inside 90% Electronics category: 80% ALLOWED
        sn = {"name": "Sony WH-CH520 Headphones", "brand": "Sony", "cat": "Electronics", "price": 1999, "mrp": 5990, "discount": 80, "outOfStock": False}
        self.assertEqual(flipkart.needed_pct(sn), 70.0)
        self.assertTrue(flipkart.is_deal(sn))

    def test_near_miss_tracking_and_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            db = flipkart.db_open(os.path.join(td, "fk.db"))
            nm = {"id": "pid_NM", "name": "Tata Sampann Moong Dal", "brand": "Tata", "cat": "Staples",
                  "sub": "Dal", "price": 100.0, "mrp": 200.0, "discount": 50, "outOfStock": False, "url": ""}
            # Bar for Staples is 60%, NEAR_PCT=15 -> 50% IS a near miss
            self.assertTrue(flipkart.is_near_miss(nm))
            # Out of stock, deal, and >15% below bar are NOT near misses
            self.assertFalse(flipkart.is_near_miss(dict(nm, outOfStock=True)))
            self.assertFalse(flipkart.is_near_miss(dict(nm, discount=60)))
            self.assertFalse(flipkart.is_near_miss(dict(nm, discount=40)))
            is_new1, need, rule = flipkart.note_near_miss(db, nm, 1000.0)
            self.assertTrue(is_new1)
            self.assertEqual(need, 60.0)
            self.assertEqual(rule, "cat:staples")
            is_new2, _, _ = flipkart.note_near_miss(db, nm, 2000.0)
            self.assertFalse(is_new2)
            row = db.execute("SELECT seen, rule FROM near_miss WHERE id='pid_NM'").fetchone()
            self.assertEqual(row, (2, "cat:staples"))
            db.close()

    def test_preview_redirect_raises_blocked(self):
        c = flipkart.FlipkartClient(pin=421005, cookie="")
        fake = mock.Mock(status_code=200)
        fake.json.return_value = {
            "RESPONSE": {
                "slots": [],
                "pageMeta": {"redirectionObject": {"url": "https://www.flipkart.com/hyperlocal-preview-page?marketplace=HYPERLOCAL"}},
            }
        }
        with mock.patch.object(c._c, "post", return_value=fake):
            with self.assertRaises(flipkart.Blocked):
                c.fetch_page("/grocery/pr?marketplace=HYPERLOCAL")
        c.close()

    def test_dry_run_never_marks_or_seeds(self):
        class FakeClient:
            def __init__(self):
                self.requests = self.throttled = 0

            def close(self):
                pass

            def fetch_page(self, uri):
                self.requests += 1
                return _wrap_slots([_rome_std_item("D1", "Amul Ghee", 100, 400, 75, brand="Amul")])

        with tempfile.TemporaryDirectory() as td:
            db = flipkart.db_open(os.path.join(td, "fk.db"))
            sent = []
            with mock.patch.object(flipkart, "MODE", "log"), \
                 mock.patch.object(flipkart, "SOURCES", [{"name": "Ghee", "uri": "/ghee"}]), \
                 mock.patch.object(flipkart, "DISCOVER_SUBS", False):
                st = flipkart.run_once(db, client_factory=FakeClient, send=lambda t: (sent.append(t), True)[1])
            self.assertEqual(st["deals"], 1)
            self.assertEqual(st["sent"], 1)
            self.assertFalse(flipkart.seeded(db))
            row = db.execute("SELECT alerted_price FROM items WHERE id='pid_D1'").fetchone()
            self.assertIsNone(row[0])
            db.close()

    def test_first_pass_sends_only_in_stock_deals(self):
        class FakeClient:
            def __init__(self):
                self.requests = self.throttled = 0

            def close(self):
                pass

            def fetch_page(self, uri):
                self.requests += 1
                return _wrap_slots([
                    _rome_std_item("IN_DEAL", "Oil A", 100, 400, 75, disp="IN_STOCK", brand="Amul"),
                    _rome_std_item("OOS_DEAL", "Oil B", 100, 400, 75, disp="OUT_OF_STOCK", brand="Amul"),
                    _rome_std_item("NO_DEAL", "Oil C", 300, 400, 25, disp="IN_STOCK", brand="Amul"),
                ])

        with tempfile.TemporaryDirectory() as td:
            db = flipkart.db_open(os.path.join(td, "fk.db"))
            sent = []
            with mock.patch.object(flipkart, "MODE", "send"), \
                 mock.patch.object(flipkart, "SOURCES", [{"name": "Ghee", "uri": "/ghee"}]), \
                 mock.patch.object(flipkart, "DISCOVER_SUBS", False):
                st = flipkart.run_once(db, client_factory=FakeClient, send=lambda t: (sent.append(t), True)[1])
            self.assertEqual(len(sent), 1)
            self.assertEqual(st["silent"], 0)
            self.assertTrue(flipkart.seeded(db))
            rows = dict(db.execute("SELECT id, alerted_price FROM items").fetchall())
            self.assertEqual(rows["pid_IN_DEAL"], 100.0)
            self.assertIsNone(rows["pid_OOS_DEAL"])
            self.assertIsNone(rows["pid_NO_DEAL"])
            db.close()

    def test_comeback_and_jitter_rules(self):
        with tempfile.TemporaryDirectory() as td:
            db = flipkart.db_open(os.path.join(td, "fk.db"))
            db.execute("INSERT INTO meta VALUES ('seeded', '1')")
            p245 = {"id": "pid_P", "name": "Pediasure", "brand": "Pediasure", "cat": "Tea & Coffee", "sub": "",
                    "price": 245.0, "mrp": 1245.0, "discount": 80, "outOfStock": False, "url": ""}
            self.assertTrue(flipkart.should_alert(db, p245))
            flipkart.record(db, p245, 100)
            flipkart.record_price(db, p245["id"], 245.0, 100)
            flipkart.mark_alerted(db, p245, 100)
            # Same price: no repeat
            self.assertFalse(flipkart.should_alert(db, p245))
            # Jumped 25%+ to 350 (+43%, still a deal)
            p350 = dict(p245, price=350.0, discount=72)
            flipkart.record(db, p350, 200)
            flipkart.record_price(db, p350["id"], 350.0, 200)
            # Sitting at 350 (peak): must NOT alert
            self.assertFalse(flipkart.should_alert(db, p350))
            # Dropped back to 250 (5%+ below 350, still meets 60% bar): MUST alert even though 250 > 245
            p250 = dict(p245, price=250.0, discount=80)
            self.assertTrue(flipkart.should_alert(db, p250))
            # Same for big jump to 1000 then back to 250 or 245, and blocked at 600 (below 60% bar)
            flipkart.mark_alerted(db, p250, 300)
            p1000 = dict(p245, price=1000.0, discount=20)
            flipkart.record(db, p1000, 400)
            flipkart.record_price(db, p1000["id"], 1000.0, 400)
            self.assertFalse(flipkart.should_alert(db, dict(p245, price=600.0, discount=52)))
            self.assertTrue(flipkart.should_alert(db, p245))
            self.assertTrue(flipkart.should_alert(db, p250))
            # Small jitter: 12 -> 13 (+8% < 25%) -> 12 must NOT alert
            j12 = {"id": "pid_J", "name": "Snack", "brand": "X", "cat": "Snacks", "sub": "",
                   "price": 12.0, "mrp": 50.0, "discount": 76, "outOfStock": False, "url": ""}
            flipkart.record(db, j12, 100)
            flipkart.record_price(db, j12["id"], 12.0, 100)
            flipkart.mark_alerted(db, j12, 100)
            flipkart.record_price(db, j12["id"], 13.0, 200)
            self.assertFalse(flipkart.should_alert(db, j12))
            db.close()

    def test_read_all_does_not_stop_early(self):
        class Client:
            def fetch_page(self, uri, page_num=1, pagination_ctx=None):
                if page_num > 3:
                    return _wrap_slots([])
                disc = 94 if page_num == 3 else 10
                return _wrap_slots([_rome_std_item(f"P{page_num}{i}", "Gift Box", 100, 1000, disc) for i in range(8)])
        src = {"name": "Gift Boxes", "uri": "/hyperlocal/pr?sid=x"}
        self.assertEqual(len(flipkart.fetch_source(Client(), src)[0]), 8)
        got = flipkart.fetch_source(Client(), {**src, "read_all": True})[0]
        self.assertEqual(max(i["discount"] for i in got), 94)

    def test_gift_boxes_are_a_source_and_the_missed_one_alerts(self):
        src = next(s for s in flipkart.SOURCES if s["name"] == "Gift Boxes")
        self.assertTrue(src["read_all"])
        item = flipkart.parse_products(_wrap_slots([_rome_std_item(
            "FGB1", "Phool Diwali Lantern Paper Gift Box", 99, 1725, 94, brand="Phool")]), cat=src["name"])[0]
        self.assertEqual(flipkart.needed_pct(item), 70)
        self.assertTrue(flipkart.is_deal(item))

    def test_smart_discount_pagination_stops_early(self):
        class FakeClient:
            def __init__(self):
                self.pages = []

            def fetch_page(self, uri):
                self.pages.append(uri)
                if "page=2" in uri:
                    return _wrap_slots([_rome_std_item(f"B{i}", f"B{i}", 60, 100, 40) for i in range(6)])
                return _wrap_slots([_rome_std_item(f"A{i}", f"A{i}", 20, 100, 80) for i in range(6)])

        c = FakeClient()
        prods, _, n_pages = flipkart.fetch_source(c, {"name": "Snacks", "uri": "/snacks?sort=discount"}, max_pages=5)
        self.assertEqual(n_pages, 2)
        self.assertEqual(len(prods), 12)


class _Lists:
    """A fake browser client: {sid or uri: [[items of page 1], [items of page 2], ...]}."""
    def __init__(self, lists):
        self.lists, self.asked, self.requests, self.throttled = lists, [], 0, 0

    def close(self):
        pass

    def fetch_page(self, uri, page_num=1, pagination_ctx=None):
        self.requests += 1
        self.asked.append((uri, page_num))
        pages = next((v for k, v in self.lists.items() if k in uri), [])
        d = _wrap_slots(pages[page_num - 1] if page_num <= len(pages) else [])
        d["RESPONSE"]["pageData"] = {"hasMorePages": page_num < len(pages)}
        return d


class DepartmentTests(unittest.TestCase):
    def setUp(self):
        self.db = flipkart.db_open(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.db.execute("INSERT INTO meta VALUES ('seeded','1')")
        self.sent = []

    def scan(self, client, sources=(), departments=(), mode="send", **consts):
        with mock.patch.multiple(flipkart, MODE=mode, SOURCES=list(sources), DEPARTMENTS=list(departments),
                                 DISCOVER_TABS=False, DISCOVER_SUBS=False, **consts):
            return flipkart.run_once(self.db, send=lambda t: (self.sent.append(t), True)[1], browser_client=client)

    @staticmethod
    def page(tag, disc, n=8):
        return [_rome_std_item(f"{tag}{i}", f"Thing {tag}{i}", 100, 1000, disc) for i in range(n)]

    def test_deal_on_a_late_page_is_found(self):
        c = _Lists({"sid=aaa": [self.page("A", 5), self.page("B", 5), self.page("C", 94, 1)]})
        st = self.scan(c, departments=[{"name": "Stationery Dept", "sid": "aaa"}])
        self.assertEqual((st["items"], st["departments"], st["departments_left"], len(self.sent)), (17, 1, 0, 1))

    def test_known_product_keeps_its_category_and_new_ones_get_the_department(self):
        self.db.execute("INSERT INTO items (id,name,cat,sub,price,mrp,pct,in_stock,first_seen,last_seen) "
                        "VALUES ('pid_K0','K','Home','x',100,1000,10,1,1,1)")
        c = _Lists({"sid=aaa": [self.page("K", 85, 1) + self.page("N", 85, 1)]})
        self.scan(c, departments=[{"name": "Snack Dept", "sid": "aaa"}])
        self.assertEqual(self.db.execute("SELECT id, cat FROM items ORDER BY id").fetchall(),
                         [("pid_K0", "Home"), ("pid_N0", "Snack Dept")])
        self.assertEqual(len(self.sent), 1)  # Home needs 90, the default 70

    def test_product_in_two_lists_takes_the_first_lists_bar(self):
        same = self.page("S", 85, 1)
        # the first list has more pages, so it finishes last
        c = _Lists({"/one": [self.page("A", 95), same], "/two": [same]})
        self.scan(c, sources=[{"name": "Home", "uri": "/one", "read_all": True}, {"name": "Snack", "uri": "/two"}])
        self.assertEqual(self.db.execute("SELECT cat FROM items WHERE id='pid_S0'").fetchone()[0], "Home")

    def test_out_of_time_keeps_what_was_read_and_starts_with_the_rest_next_time(self):
        depts = [{"name": "One", "sid": "aaa"}, {"name": "Two", "sid": "bbb"}]
        c = _Lists({"sid=aaa": [self.page("A", 94, 1)], "sid=bbb": [self.page(f"B{i}", 5) for i in range(50)]})
        now = [1000.0]
        real = c.fetch_page

        def slow(*a, **k):
            now[0] += 100
            return real(*a, **k)
        c.fetch_page = slow
        with mock.patch.object(flipkart.time, "time", lambda: now[0]):
            st = self.scan(c, departments=depts)
        self.assertEqual((st["departments"], st["departments_left"], len(self.sent)), (1, 1, 1))
        self.assertGreater(st["items"], 8)
        self.assertEqual([s["sid"] for s in self.sources(depts)], ["bbb", "aaa"])

    def sources(self, depts):
        with mock.patch.object(flipkart, "DEPARTMENTS", depts):
            return flipkart.department_sources(self.db)

    def test_time_limit_counts_from_the_job_start(self):
        with mock.patch.dict(os.environ, {"FK_JOB_START": ""}):
            self.assertEqual(flipkart.scan_until(5000), 5000 + flipkart.SCAN_MAX_S)
        with mock.patch.dict(os.environ, {"FK_JOB_START": "4200"}):  # 800 s of setup
            self.assertEqual(flipkart.scan_until(5000), 4200 + flipkart.JOB_MAX_S)

    def test_a_failed_page_in_a_batch_is_asked_for_again(self):
        import json
        c = flipkart.FlipkartBrowserClient("1", "2")
        good = {"ok": True, "status": 200, "text": json.dumps(_wrap_slots([_rome_std_item("P1")]))}
        c._page = mock.Mock(evaluate=lambda js, a: [good, {"ok": True, "status": 429, "text": ""}]
                            if "Promise.all" in js else good)
        c.sleep = lambda s: None
        got = c.fetch_many([("/a", 1, None), ("/b", 2, {"x": 1})])
        self.assertEqual([len(flipkart.parse_products(d)) for d in got], [1, 1])
        self.assertEqual((c.requests, c.throttled), (3, 1))

    def test_gift_box_needs_70_in_any_department(self):
        box = {"id": "pid_FGBHQZXM8TZ6BW4M", "name": "Phool Loaded Diwali Delights Paper Gift Box", "brand": "Phool",
               "price": 59, "mrp": 435, "discount": 86}
        for cat in ("Mixed: All", "Party & Festive", "Gift Boxes", "Home Decor"):
            self.assertEqual(flipkart.needed_rule({**box, "cat": cat}), (70, "gift_box"))
            self.assertTrue(flipkart.is_deal({**box, "cat": cat}))
            self.assertFalse(flipkart.is_deal({**box, "cat": cat, "discount": 69}))
        self.assertEqual(flipkart.needed_pct({**box, "id": "pid_XYZ1", "cat": "Mixed: All"}), 90)

    def test_every_department_is_listed_once(self):
        sids = [d["sid"] for d in flipkart.DEPARTMENTS]
        self.assertGreater(len(sids), 25)
        self.assertEqual(len(sids), len(set(sids)))


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.db = flipkart.db_open(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.db.execute("INSERT INTO meta VALUES ('seeded','1')")
        self.sent, self.ok = [], True

    def scan(self, *items, mode="send"):
        """One whole pass over (pid, title, price, mrp, in stock) items."""
        prods = [_rome_std_item(p, t, price, mrp, round(100 * (1 - price / mrp)), "IN_STOCK" if stock else "OUT_OF_STOCK", "X")
                 for p, t, price, mrp, stock in items]

        class Client:
            requests = throttled = 0
            def fetch_page(self, uri, page_num=1, pagination_ctx=None): return _wrap_slots(prods)
            def close(self): pass

        def send(text):
            self.sent.append(text)
            return self.ok
        src = [{"name": "Mobiles", "uri": "/m?marketplace=HYPERLOCAL"}]
        n = len(self.sent)
        with mock.patch.object(flipkart, "MODE", mode), mock.patch.object(flipkart, "SOURCES", src), \
                mock.patch.object(flipkart, "DISCOVER_SUBS", False):
            self.stats = flipkart.run_once(self.db, client_factory=Client, send=send)
        return self.sent[n:]

    def phone(self, price, stock=True, pid="MOBX1", title="Apple iPhone 17 (Black, 256 GB)", mrp=99900):
        return (pid, title, price, mrp, stock)

    def test_kind(self):
        k = lambda pid, price=9000, mrp=9000: flipkart.device_kind({"id": pid, "price": price, "mrp": mrp})
        self.assertEqual([k("pid_MOBA"), k("pid_COMA"), k("pid_TABA")], ["PHONE", "LAPTOP", "TABLET"])
        self.assertEqual([k("pid_BKPLAPTOPBAG"), k("pid_PWBA"), k("pid_ACCA"), k("lid_MOB")], [""] * 4)
        self.assertEqual([k("pid_MOBA", 1200, 1800), k("pid_MOBA", 1200, 15000)], ["", "PHONE"])

    def test_price_drop(self):
        self.assertEqual(self.scan(self.phone(89100)), [])            # first sighting: nothing to compare with
        self.assertEqual(self.scan(self.phone(86000)), [])            # 3.5% down
        got = self.scan(self.phone(75000))
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].startswith("PHONE PRICE DROP|PRICE- 75,000|USUAL- 89,100"), got[0])
        self.assertIn("16% below its usual Flipkart price", got[0])
        self.assertEqual(self.scan(self.phone(75000)), [])            # once only
        self.assertEqual(self.scan(self.phone(89100)), [])
        self.assertEqual(self.scan(self.phone(75000)), [])            # not a new low
        self.assertEqual(len(self.scan(self.phone(70000))), 1)

    def test_back_in_stock_once_a_day(self):
        self.scan(self.phone(89100))
        self.assertEqual(self.scan(self.phone(89100, False)), [])
        got = self.scan(self.phone(89100))
        self.assertEqual([g.split("|")[0] for g in got], ["PHONE BACK IN STOCK"])
        self.scan(self.phone(89100, False))
        self.assertEqual(self.scan(self.phone(89100)), [])
        self.db.execute("UPDATE items SET alert_ts=alert_ts-90000, in_stock=0")
        self.assertEqual(len(self.scan(self.phone(89100))), 1)

    def test_loot_without_history(self):
        got = self.scan(self.phone(25000))
        self.assertTrue(got[0].startswith("PHONE LOOT DEAL|PRICE- 25,000|MRP- 99,900"), got)
        self.assertEqual(self.scan(self.phone(25000)), [])

    def test_crash_below_3000_without_mrp(self):
        self.scan(self.phone(49900, mrp=49900))
        got = self.scan(self.phone(2500, mrp=2500))
        self.assertTrue(got and got[0].startswith("PHONE PRICE DROP|PRICE- 2,500|USUAL- 49,900"), got)
        self.assertEqual(self.scan(self.phone(2500, mrp=2500)), [])
        self.scan(self.phone(1500, pid="MOBKEYPAD", mrp=1500))        # a basic phone stays out
        self.assertEqual(self.scan(self.phone(1200, pid="MOBKEYPAD", mrp=1500)), [])

    def test_failed_send_is_tried_again(self):
        self.scan(self.phone(89100))
        self.ok = False
        self.assertEqual(len(self.scan(self.phone(75000))), 1)
        self.assertEqual(self.stats["errors"], 1)
        self.ok = True
        self.assertEqual(len(self.scan(self.phone(75000))), 1)
        self.assertEqual(self.scan(self.phone(75000)), [])

    def test_title_words_do_not_hide_a_phone(self):
        p = lambda price: self.phone(price, title="Samsung Galaxy S25 with Gorilla Glass")
        self.scan(p(60000))
        self.assertEqual(len(self.scan(p(50000))), 1)

    def test_other_products_keep_their_bars(self):
        bag = lambda price: ("BKPX", "Gear Laptop Backpack", price, 4000, True)
        self.scan(bag(2000))
        self.assertEqual(self.scan(bag(1500)), [])                    # 25% cheaper, 62% off: under the 80% bar
        got = self.scan(bag(400))
        self.assertIn("90% Off", got[0])

    def test_dry_run_marks_nothing(self):
        self.scan(self.phone(89100))
        self.assertEqual(len(self.scan(self.phone(75000), mode="log")), 1)
        self.assertIsNone(self.db.execute("SELECT alerted_price FROM items").fetchone()[0])

    def test_device_lists_are_read_to_the_end(self):
        def page(n):
            d = _wrap_slots([_rome_std_item(f"MOB{n}{i}", "Phone", 50000, 55000, 9) for i in range(8)])
            d["RESPONSE"]["pageData"] = {"hasMorePages": n < 3}
            return d

        class Client:
            def fetch_page(self, uri, page_num=1, pagination_ctx=None): return page(page_num)
        prods, _, pages = flipkart.fetch_source(Client(), {"name": "Mobiles", "uri": "/m?sort=discount"})
        self.assertEqual((len(prods), pages), (24, 3))


if __name__ == "__main__":
    unittest.main()
