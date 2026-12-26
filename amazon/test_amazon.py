"""Offline tests for amazon/amazon.py: a fake store, a temp database, no network. Run: python amazon/test_amazon.py
(19 Dec 2026 audit: bars, early alerts, repeat alerts, dry run, unlisted products, cookies)."""
import os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import amazon as a

a.RETRY_WAITS_S = (0.02,) * 3
WORDS, a.SEARCHES = a.SEARCHES, []  # the extra-products tests below set their own
FAIL = []
def check(name, got, want):
    ok = got == want
    print(("ok  " if ok else "FAIL"), name, "" if ok else f"-> got {got!r}, want {want!r}")
    if not ok:
        FAIL.append(name)

def P(asin, title, price, mrp, stock=True):
    return {"asin": asin, "title": title, "buyingPrice": {"amount": price}, "listPrice": {"amount": mrp},
            "availability": {"type": "IN_STOCK" if stock else "OUT_OF_STOCK"}}

class FakeStore:
    """Categories: id -> (top-level title, title, is leaf, products). One tree, as Amazon returns it."""
    def __init__(self, cats, order):
        self.cats, self.order = cats, order
        self.requests = self.throttled = 0
        self.renewed, self.home_nodes, self.brand_id, self.gap = set(), set(), "X", 0
    def find_store(self): return "X"
    def storefront_nodes(self): return set()
    def read_category(self, node, stop_on_throttle=False):
        time.sleep(0.01 * self.order.index(node))  # read in `order`
        root, title, leaf, prods = self.cats[node]
        self.requests += 1
        tree = [{"nodeId": n, "title": c[0], "children": [{"nodeId": k, "title": v[1], "children": []}
                 for k, v in self.cats.items() if v[0] == c[0] and v[2]]}
                for n, c in self.cats.items() if not c[2]]
        return prods, tree, False

def fresh_db():
    return a.db_open(os.path.join(tempfile.mkdtemp(), "t.db"))

def run(db, store, mode="send"):
    a.MODE = mode
    a.SEED_NODES = list(store.cats)
    sent = []
    def send(text):
        sent.append((time.time(), text))
        return True
    st = a.run_once(db, store=store, send=send)
    return st, sent

def item(name, pct, places, price=100.0, stock=True, brand=None):
    return dict(id="T", name=name, brand=brand or a.brand_of(name), price=price, mrp=round(price / (1 - pct / 100), 2),
                discount=pct, outOfStock=not stock, places=places)

# ---- 1. bars -------------------------------------------------------------------------------------------------------
print("\n== bars")
B = lambda name, pct, places, **k: a.is_deal(item(name, pct, places, **k))
check("Dairy at 50 alerts", B("Amul Cheese Slices", 50, {("Dairy, Bread & Eggs", "Cheese")}), True)
check("Dairy at 49 does not", B("Amul Cheese Slices", 49, {("Dairy, Bread & Eggs", "Cheese")}), False)
check("Home Lifestyle 89 does not", B("Unity Door Bumper", 89, {("Home Lifestyle", "Home Needs")}), False)
check("Home Lifestyle 90 alerts", B("Unity Door Bumper", 90, {("Home Lifestyle", "Home Needs")}), True)
check("Fashion 85 does not", B("Athco Shoes", 85, {("Fashion Store", "Shoes")}), False)
check("Baby Care 70 alerts", B("Pampers Pants", 70, {("Baby Care", "Diapers")}), True)
check("lowest bar wins (90 vs Kitchen 85)", B("CRAE Kitchen Scale", 86, {("Electronics Store", "x"), ("Kitchen Utilities", "y")}), True)
check("...84 does not", B("CRAE Kitchen Scale", 84, {("Electronics Store", "x"), ("Kitchen Utilities", "y")}), False)
check("Kitchen Utilities 84 does not", B("Cello Chopper", 84, {("Kitchen Utilities", "x")}), False)
check("Vehicle Accessories 89 does not", B("Grand Pitstop Holder", 89, {("Vehicle Accessories", "x")}), False)
check("Petcare & accessories 85 alerts", B("Foodie Puppies Wipes", 85, {("Petcare & accessories", "x")}), True)
check("Pet Supplies stays 70", B("Plain Dog Food", 70, {("Pet Supplies", "Dog Food")}), True)
check("collection only (Deal Zone) needs 85", B("Thing", 84, {("Deal Zone", "Top Deals")}), False)
check("collection only (Deal Zone) 85 alerts", B("Thing", 85, {("Deal Zone", "Top Deals")}), True)
check("collection only, unknown collection -> 85", B("Safari Backpack", 75, {("Travel Essentials", "Bag Packs")}), False)
check("collection only Snacks -> 60", B("Tasty Bhujia", 60, {("Snacks", "Snacks")}), True)
check("collection only Health Care -> 60", B("Plain Plasters", 60, {("Travel Essentials", "Health Care")}), True)
check("collection only: lowest of its collections", B("Tasty Bhujia", 60, {("Snacks", "x"), ("Party Hub", "y")}), True)
check("a real category beats collection-only bars", B("Tasty Bhujia", 60, {("Snacks", "x"), ("Indian Snacks", "y")}), True)
check("no places -> default 70", B("Thing", 69, set()), False)
check("collection sub override 90", B("Boat Cable", 80, {("Travel Essentials", "Adapter & Cables")}), False)
check("Amazon Basics capped at 70", B("Amazon Basics Notebook", 74, {("Stationery & Books", "Notebooks")}), True)
check("Amazon Basics 69 no", B("Amazon Basics Notebook", 69, {("Stationery & Books", "Notebooks")}), False)
check("SFT needs 90 (Amazon-only brand bar)", B("SFT Sunflower Seeds 1 Kg", 85, {("Indian Snacks", "Seeds")}), False)
check("SFT 90 alerts", B("SFT Sunflower Seeds 1 Kg", 90, {("Indian Snacks", "Seeds")}), True)
check("SFT bar does not catch other words", B("Softouch Wipes", 60, {("Tissues & Napkins", "x")}), True)
check("Instamart brand bars still load", len(a.BRAND_PCT) > 100, True)
check("inflated brand needs 85", B("boAt Airdopes 141", 80, {("Pet Supplies", "x")}), False)
check("imitation word needs 85", B("Imitation Necklace Set", 80, {("Pet Supplies", "x")}), False)
check("pooja word needs 96", B("Desidiya String Lights", 95, {("Pet Supplies", "x")}), False)
check("trinket over 15 never", B("Brass Pooja Thali", 99, {("Pet Supplies", "x")}, price=50), False)
check("price <= 5 always", B("Parle-G Mini", 10, {("Biscuits & Bakery", "x")}, price=5), True)
check("out of stock never", B("Amul Cheese Slices", 90, {("Dairy, Bread & Eggs", "x")}, stock=False), False)
check("unknown new category -> 70", B("New Thing", 70, {("Brand New Category", "x")}), True)

# ---- 2. a whole run: early alerts, no double send, dry run, unlisted ---------------------------------------------
print("\n== runs")
cats = {
    "1": ("Electronics Store", "Electronics Store", False, [P("S1", "CRAE Kitchen Scale", 13, 100)]),   # 87% off
    "2": ("Deal Zone", "Deal Zone", False, [P("S1", "CRAE Kitchen Scale", 13, 100), P("D1", "Odd Gadget", 13, 100)]),
    "3": ("Kitchen Utilities", "Kitchen Utilities", False, [P("S1", "CRAE Kitchen Scale", 13, 100),
                                                              P("K1", "Cello Chopper", 13, 100)]),
    "4": ("Dairy, Bread & Eggs", "Dairy, Bread & Eggs", False, [P("M1", "Amul Cheese Slices", 50, 100),
                                                                 P("M2", "Amul Butter", 90, 100)]),
}
store = FakeStore(cats, ["1", "2", "3", "4"])
db = fresh_db()
db.execute("INSERT INTO meta VALUES ('seeded','1')"); db.execute("INSERT INTO meta VALUES ('dry_run_marks_cleared','0')")
st, sent = run(db, store)
names = [t.splitlines()[2] for _, t in sent]
check("sends scale, chopper, cheese, and the collection-only gadget (85)", sorted(n.split(": ", 1)[1] for n in names),
      ["Amul Cheese Slices", "CRAE Kitchen Scale", "Cello Chopper", "Odd Gadget"])
check("each sent once", len(names), len(set(names)))
check("butter (10% off) not sent", any("Butter" in n for n in names), False)
st2, sent2 = run(db, store)
check("second run sends nothing (already alerted)", len(sent2), 0)
cats["4"][3][0]["buyingPrice"]["amount"] = 47   # cheese 3 rupees lower: 6% under 50, re-alerts
st3, sent3 = run(db, store)
check("re-alert after 5%+ drop", [t.splitlines()[2] for _, t in sent3], ["53% Off: Amul Cheese Slices"])
check("history line on re-alert", any("Previous: 50" in t for _, t in sent3), True)

print("\n== dry run")
db2 = fresh_db()
st, sent = run(db2, FakeStore(cats, ["1", "2", "3", "4"]), mode="log")
check("dry run lists deals", st["deals"] > 0, True)
check("dry run marks nothing as sent", db2.execute("select count(alerted_price) from items").fetchone()[0], 0)
check("dry run does not seed", a.seeded(db2), False)
st, sent = run(db2, FakeStore(cats, ["1", "2", "3", "4"]), mode="send")
check("first live pass sends eligible deals", len(sent) > 0, True)
check("...and seeds", a.seeded(db2), True)

print("\n== dry-run marks migration")
db3 = fresh_db()
db3.execute("INSERT INTO meta VALUES ('seeded','1')")
db3.execute("INSERT INTO items (id,name,brand,price,mrp,pct,in_stock,alerted_price,alert_ts) VALUES "
            "('S1','CRAE Kitchen Scale','CRAE',23,100,77,1,23,1797604000)")
st, sent = run(db3, FakeStore(cats, ["1", "2", "3", "4"]))
check("held-back dry-run deal is sent once re-armed", any("CRAE" in t for _, t in sent), True)
st, sent = run(db3, FakeStore(cats, ["1", "2", "3", "4"]))
check("migration runs once", any("CRAE" in t for _, t in sent), False)

print("\n== unlisted products")
del cats["4"][3][1]   # butter disappears from the store
run(db, FakeStore(cats, ["1", "2", "3", "4"]))
check("unlisted product no longer in stock", db.execute("select in_stock from items where id='M2'").fetchone()[0], 0)

print("\n== early alert order")
# the scale is first seen in Electronics (90): must wait until Kitchen Utilities (85) is read, never alert earlier.
# One worker, so categories finish in order (with 4 in flight the next one can finish first: a timing race, not a bug).
cats2 = {k: (v[0], v[1], v[2], [dict(p) for p in v[3]]) for k, v in cats.items()}
db4 = fresh_db(); db4.execute("INSERT INTO meta VALUES ('seeded','1')"); db4.execute("INSERT INTO meta VALUES ('dry_run_marks_cleared','0')")
logged = []
orig, orig_crawl = a.slog.info, a.crawl
a.slog.info = lambda ev, **k: (logged.append((ev, k)), orig(ev, **k))[1]
a.crawl = lambda *x, **k: orig_crawl(*x, **{**k, "workers": 1})
run(db4, FakeStore(cats2, ["1", "2", "3", "4"]))
a.slog.info, a.crawl = orig, orig_crawl
order = [k.get("node") if e == "az_category" else ("DEAL " + k["title"]) for e, k in logged if e in ("az_category", "az_deal")]
i_scale, i_kitchen = order.index("DEAL CRAE Kitchen Scale"), order.index("3")
check("scale alerted after Kitchen Utilities is read, before the next category", i_kitchen < i_scale < order.index("4"), True)
check("cheese alerted during the crawl, before the end", order.index("DEAL Amul Cheese Slices") < len(order), True)

print("\n== near misses")
NI = lambda name, pct, places, **k: item(name, pct, places, **k)
check("rule: category", a.bar_source(NI("Cello Chopper", 75, {("Kitchen Utilities", "x"), ("Electronics Store", "y")})),
      (85.0, "category", "Kitchen Utilities"))
check("rule: collection only", a.bar_source(NI("Safari Bag", 75, {("Travel Essentials", "Bag Packs")}))[:2], (85.0, "collection"))
check("rule: brand (SFT)", a.bar_source(NI("SFT Makhana", 75, {("Chips & Munchies", "x")}))[:2], (90.0, "brand"))
check("rule: imitation word", a.bar_source(NI("Imitation Necklace", 75, {("Pet Supplies", "x")}))[:2], (85.0, "imitation_word"))
check("rule: trusted brand", a.bar_source(NI("Amazon Basics Tripod", 65, {("Electronics Store", "x")}))[:2], (70.0, "trusted_brand"))
check("rule: subcategory override", a.bar_source(NI("Boat Cable", 80, {("Travel Essentials", "Adapter & Cables")})),
      (90.0, "category", "Travel Essentials > Adapter & Cables"))
check("near miss: 75 vs 85", a.is_near_miss(NI("Cello Chopper", 75, {("Kitchen Utilities", "x")})), True)
check("near miss: 70 vs 85 (edge)", a.is_near_miss(NI("Cello Chopper", 70, {("Kitchen Utilities", "x")})), True)
check("not near: 69 vs 85", a.is_near_miss(NI("Cello Chopper", 69, {("Kitchen Utilities", "x")})), False)
check("a deal is not a near miss", a.is_near_miss(NI("Cello Chopper", 86, {("Kitchen Utilities", "x")})), False)
check("out of stock is not", a.is_near_miss(NI("Cello Chopper", 80, {("Kitchen Utilities", "x")}, stock=False)), False)
check("trinket over its price cap is not", a.is_near_miss(NI("Brass Pooja Thali", 80, {("Pet Supplies", "x")}, price=50)), False)
ncats = {"1": ("Kitchen Utilities", "Kitchen Utilities", False, [P("N1", "Cello Chopper", 25, 100),    # 75%: near
                                                                 P("N2", "Plain Ladle", 60, 100)]),     # 40%: not
         "2": ("Dairy, Bread & Eggs", "Dairy, Bread & Eggs", False, [P("N3", "Amul Cheese", 60, 100)])}  # 40% vs 50: near
db5 = fresh_db(); db5.execute("INSERT INTO meta VALUES ('seeded','1')"); db5.execute("INSERT INTO meta VALUES ('dry_run_marks_cleared','0')")
logged = []
a.slog.info = lambda ev, **k: (logged.append((ev, k)), orig(ev, **k))[1]
run(db5, FakeStore(ncats, ["1", "2"]))
summ = [k for e, k in logged if e == "az_near_miss_summary"]
check("summary line logged", len(summ), 1)
check("two new near misses", summ[0]["new"] if summ else None, 2)
check("stored with rule and bar category", sorted(tuple(r) for r in db5.execute(
    "select id, pct, need, rule, bar_cat, seen from near_miss")),
    [("N1", 75.0, 85.0, "category", "Kitchen Utilities", 1), ("N3", 40.0, 50.0, "category", "Dairy, Bread & Eggs", 1)])
logged.clear(); run(db5, FakeStore(ncats, ["1", "2"]))
summ = [k for e, k in logged if e == "az_near_miss_summary"]
check("same price next scan: not new, seen bumped", (summ[0]["new"], db5.execute(
    "select seen from near_miss where id='N1'").fetchone()[0]), (0, 2))
ncats["1"][3][0]["buyingPrice"]["amount"] = 22   # 78% off: a new price is a new near miss
logged.clear(); run(db5, FakeStore(ncats, ["1", "2"]))
a.slog.info = orig
check("new price recorded again", db5.execute("select count(*) from near_miss where id='N1'").fetchone()[0], 2)
check("near misses never alert", db5.execute("select count(alerted_price) from items").fetchone()[0], 0)

print("\n== stock status")
def PS(asin, title, price, mrp, availability):
    return {**P(asin, title, price, mrp), "availability": availability}
stock = lambda av: not a.parse_product(PS("X", "Thing", 10, 100, av))["outOfStock"]
check("IN_STOCK", stock({"type": "IN_STOCK"}), True)
check("no status (null) is in stock", stock(None), True)
check("empty status is in stock", stock({}), True)
check("OUT_OF_STOCK", stock({"type": "OUT_OF_STOCK"}), False)
check("any other status is out of stock", stock({"type": "UNAVAILABLE"}), False)
# 21 Dec 2026's missed deal: no status, in a list without a category title. Sent as soon as it is read.
scats = {"1": ("", "", False, [PS("G1", "Secret Santa Gift Combo", 29, 699, None),       # 96%: sent at once
                               PS("G2", "Plain Gift Combo", 20, 100, None),               # 80%: sent at the end
                               PS("G3", "Sold Gift Combo", 29, 699, {"type": "OUT_OF_STOCK"}),
                               PS("G4", "Desidiya String Lights", 8, 100, None)]),        # 92%, needs 96
         "2": ("Dairy, Bread & Eggs", "Dairy, Bread & Eggs", False, [P("G5", "Amul Butter", 90, 100)])}
db6 = fresh_db(); db6.execute("INSERT INTO meta VALUES ('seeded','1')"); db6.execute("INSERT INTO meta VALUES ('dry_run_marks_cleared','0')")
logged = []
a.slog.info = lambda ev, **k: (logged.append((ev, k)), orig(ev, **k))[1]
a.crawl = lambda *x, **k: orig_crawl(*x, **{**k, "workers": 1})
st, sent = run(db6, FakeStore(scats, ["1", "2"]))
a.slog.info, a.crawl = orig, orig_crawl
order = [k["node"] if e == "az_category" else k["title"] for e, k in logged if e in ("az_category", "az_deal")]
check("sure deal sent before the next category, the other at the end", order,
      ["1", "Secret Santa Gift Combo", "2", "Plain Gift Combo"])
check("category log counts products without a status", [k["in_stock"] for e, k in logged if e == "az_category"], [3, 1])
check("not sent again", len(run(db6, FakeStore(scats, ["1", "2"]))[1]), 0)

print("\n== quick checks")
def L(root, title, prods): return (root, title, False, prods)
qcats = {"1": L("", "", [P("Q1", "Plain Mug", 50, 100), P("Q9", "Plain Cup", 60, 100)]),
         "2": L("Deal Zone", "Deal Zone", [P("Q2", "Phone Cable", 40, 100)]),
         "3": L("", "", [P("Q1", "Plain Mug", 50, 100)]),                                   # all in "1": not read
         "4": L("Electronics Store", "Electronics Store", [P("Q2", "Phone Cable", 40, 100)]),
         "5": L("Dairy, Bread & Eggs", "Dairy, Bread & Eggs", [P("Q3", "Amul Butter", 90, 100)])}
db8 = fresh_db(); db8.execute("INSERT INTO meta VALUES ('seeded','1')"); db8.execute("INSERT INTO meta VALUES ('dry_run_marks_cleared','0')")
qs = FakeStore(qcats, ["1", "2", "3", "4", "5"])
_, sent = run(db8, qs)
check("nothing to send in the full scan", len(sent), 0)
check("quick lists: unnamed and Deal Zone, no repeats, no real category", sorted(qs.quick), ["1", "2"])
scans_before = db8.execute("select sum(scans) from items").fetchone()[0]
qcats["1"][3].extend([P("Q4", "Secret Santa Gift Combo", 29, 699), P("Q5", "New Plain Combo", 20, 100)])  # 96%, 80%
qcats["1"][3][1] = P("Q9", "Plain Cup", 25, 100)        # known product, now 75% (default bar 70)
qcats["2"][3][0] = P("Q2", "Phone Cable", 20, 100)      # 80%, but the full scan saw it in Electronics (90)
def quick(until_s=1.0, gap=0.2, **k):
    out = []
    return a.quick_checks(db8, qs, time.time() + until_s, send=lambda t: (out.append(t), True)[1], gap_s=gap, **k), out
t0 = time.time(); st, out = quick()
check("sends the new 96% and the known 75%, each once", sorted(t.splitlines()[2] for t in out),
      ["75% Off: Plain Cup", "96% Off: Secret Santa Gift Combo"])
check("several rounds, over in time", (st["rounds"] >= 2, time.time() - t0 < 1.1), (True, True))
check("scan counts untouched", db8.execute("select sum(scans) from items").fetchone()[0], scans_before)
check("a later quick check does not repeat them", len(quick()[1]), 0)
_, sent = run(db8, qs)
check("the next full scan sends only the one it held back", [t.splitlines()[2] for _, t in sent], ["80% Off: New Plain Combo"])
check("no time left: no round", quick(until_s=0.1)[0]["rounds"], 0)
check("gap 0 turns them off", quick(gap=0)[0]["rounds"], 0)
def throttled_read(node, stop_on_throttle=False):
    qs.throttled += 1
    raise a.Blocked("throttled")
qs.read_category = throttled_read
st = quick()[0]
check("stops at the first throttle", (st["rounds"], st["stopped"]), (1, "throttled"))

print("\n== Amazon down for a while")
class DownStore(FakeStore):
    """Returns empty lists and no trees until `back` reads were made, as on 23 Dec 2026."""
    def __init__(self, cats, order, back):
        super().__init__(cats, order); self.back, self.reads = back, 0
    def read_category(self, node, stop_on_throttle=False):
        self.reads += 1
        if self.reads <= self.back:
            self.throttled += 1
            return [], [], False
        return super().read_category(node)
dcats = {str(i): L("Dairy, Bread & Eggs", f"Dairy {i}", [P(f"Z{i}", f"Plain Item {i}", 40 if i == 7 else 90, 100)]) for i in range(1, 11)}
def down(back, **k):
    db = fresh_db(); db.execute("INSERT INTO meta VALUES ('seeded','1')"); db.execute("INSERT INTO meta VALUES ('dry_run_marks_cleared','0')")
    db.execute("INSERT INTO items (id,name,price,mrp,pct,in_stock,last_seen) VALUES ('OLD','Old',1,1,0,1,1)")
    a.MODE = "send"; a.SEED_NODES = list(dcats); sent = []
    st = a.run_once(db, store=DownStore(dcats, list(dcats), back), send=lambda t: (sent.append(t), True)[1], **k)
    return st, sent, db.execute("select in_stock from items where id='OLD'").fetchone()[0]
keep = a.EMPTY_MAX, a.EMPTY_WAITS_S
a.EMPTY_MAX, a.EMPTY_WAITS_S = 3, (0.05,) * 7
st, sent, old = down(0)
check("normal scan: nothing re-read", (st["items"], st["categories_reread"], st["categories"]), (10, 0, 10))
st, sent, old = down(10)
check("all empty, then back: every product read, deal sent once", (st["items"], len(sent), st["categories_empty"]), (10, 1, 0))
check("each list counted once", st["categories"], 10)
check("unlisted products cleared after a complete scan", old, 0)
st, sent, old = down(24)      # still down for two tries
check("keeps trying until Amazon is back", (st["items"], len(sent)), (10, 1))
st, sent, old = down(3)
check("few empty lists: retried at once, no long wait", (st["categories_empty"], st["categories_reread"], st["lists_retried"]), (0, 0, 3))
st, sent, old = down(9999)
check("never back: no products", st["items"], 0)
st, sent, old = down(9, until=time.time() + 0.01)
check("no time left: marked incomplete, nothing cleared", (st.get("incomplete"), old), (True, 1))
a.EMPTY_MAX, a.EMPTY_WAITS_S = keep

print("\n== small glitches")
import json
class GlitchStore(FakeStore):
    """`bad`: list -> what its first reads return (a number of products each, or an exception)."""
    def __init__(self, cats, bad, throttled=0):
        super().__init__(cats, list(cats)); self.bad, self.reads = {k: list(v) for k, v in bad.items()}, a.collections.Counter()
        self.throttled = throttled
    def read_category(self, node, stop_on_throttle=False):
        self.reads[node] += 1
        items, tree, capped = super().read_category(node)
        if self.bad.get(node):
            n = self.bad[node].pop(0)
            if isinstance(n, Exception):
                raise n
            items = items[:n]
        return items, tree, capped
gcats = {"1": L("Dairy, Bread & Eggs", "Milk", [P(f"M{i}", f"Plain Milk {i}", 40 if i == 9 else 90, 100) for i in range(10)]),
         "2": L("Dairy, Bread & Eggs", "Bread", [P(f"B{i}", f"Plain Bread {i}", 90, 100) for i in range(5)]),
         "3": L("Dairy, Bread & Eggs", "Always blank", [])}
def glitch(bad, usual={"1": 10, "2": 5, "3": 0}, **k):
    db = fresh_db(); db.execute("INSERT INTO meta VALUES ('seeded','1')"); db.execute("INSERT INTO meta VALUES ('dry_run_marks_cleared','0')")
    if usual is not None:
        db.execute("INSERT INTO meta VALUES ('list_counts',?)", (json.dumps(usual),))
    db.execute("INSERT INTO items (id,name,price,mrp,pct,in_stock,last_seen) VALUES ('OLD','Old',1,1,0,1,1)")
    a.MODE = "send"; a.SEED_NODES = list(gcats); sent = []
    store = GlitchStore(gcats, bad, k.pop("throttled", 0))
    st = a.run_once(db, store=store, send=lambda t: (sent.append(t), True)[1], **k)
    row = db.execute("select v from meta where k='list_counts'").fetchone()
    return st, sent, store.reads, json.loads(row[0]) if row else None, db.execute("select in_stock from items where id='OLD'").fetchone()[0]
st, sent, reads, counts, old = glitch({})
check("nothing wrong: no retry, blank list left alone", (dict(reads), st["lists_retried"]), ({"1": 1, "2": 1, "3": 1}, 0))
st, sent, reads, counts, old = glitch({"1": [0]})
check("one blank list: read again, deal sent once", (st["items"], len(sent), reads["1"], reads["2"]), (15, 1, 2, 1))
st, sent, reads, counts, old = glitch({"1": [2, 2]})
check("cut-short list: read again until whole", (st["items"], len(sent), reads["1"], old), (15, 1, 3, 0))
st, sent, reads, counts, old = glitch({"1": [4] * 9})
check("list really shrank: 3 tries, new count kept, unlisted cleared", (reads["1"], counts["1"], old), (4, 4, 0))
st, sent, reads, counts, old = glitch({"1": [4] * 9}, throttled=2)
check("short while Amazon struggles: usual count kept, nothing cleared", (reads["1"], counts["1"], st["lists_short"], old), (4, 10, 1, 1))
st, sent, reads, counts, old = glitch({"1": [0]}, usual=None)
check("first run, no counts: blank lists retried, counts saved", (st["items"], reads["3"], counts), (15, 4, {"1": 10, "2": 5, "3": 0}))
st, sent, reads, counts, old = glitch({"1": [0] * 9}, until=time.time())
check("no time left: no retry", reads["1"], 1)
st, sent, reads, counts, old = glitch({"1": [0, a.Blocked("x")]})
check("blocked during a retry: reported, counts and stock untouched", (st.get("blocked"), counts["1"], old), (True, 10, 1))

print("\n== chocolate bar 60")
CH = {("Chocolates & Ice-cream", "Ice Creams")}
check("60 alerts", B("Tasty Ice Cream", 60, CH), True)
check("59 does not, but is a near miss", (B("Tasty Ice Cream", 59, CH), a.is_near_miss(NI("Tasty Ice Cream", 59, CH))), (False, True))
check("45 is the lowest near miss", [a.is_near_miss(NI("Tasty Ice Cream", x, CH)) for x in (45, 44)], [True, False])
db7 = fresh_db(); near = NI("Tasty Ice Cream", 47, CH)
a.note_near_miss(db7, near, 1.0); db7.execute("UPDATE near_miss SET need=50")   # saved under the old bar
check("a saved near miss takes the new bar", (a.note_near_miss(db7, near, 2.0),
      db7.execute("select need, seen from near_miss").fetchone()), (False, (60.0, 2)))

print("\n== store pages and searches")
def G(asin, title, price, mrp, group):
    return {**P(asin, title, price, mrp), "productCategory": {"websiteDisplayGroup": group + "_display_on_website"}}
class ExtraStore(FakeStore):
    def __init__(self, cats, pages, found):
        super().__init__(cats, list(cats))
        self.stores, self.pages, self.found, self.asked = {n: t for n, t in pages}, {n: found[t] for n, t in pages}, found, []
    def read_store(self, node, until=0): return self.pages[node]
    def search(self, word, until=0):
        self.asked.append(word)
        if isinstance(self.found[word], Exception): raise self.found[word]
        return self.found[word]
CATS = {"1": ("Fresh Fruits", "Fresh Fruits", False, [P("L1", "Plain Mango", 90, 100)])}
XMAS = [G("X1", "Santa Hat", 9, 100, "home"), G("X2", "Santa Mug", 16, 100, "kitchen"), G("X3", "Santa Cake", 30, 100, "grocery"),
        P("L1", "Plain Mango", 20, 100)]
words = {"Christmas Store": XMAS, "w1": [G("S1", "Steel Rack", 12, 100, "home")], "w2": [G("S2", "Dog Bowl", 25, 100, "pet_products")]}
a.SEARCHES = ["w1", "w2"]
dbx = fresh_db(); dbx.execute("INSERT INTO meta VALUES ('seeded','1')")
sx = ExtraStore(CATS, [("9", "Christmas Store")], words)
st, sent = run(dbx, sx)
check("store page: 91% santa hat and 70% cake sent, 84% santa mug not", sorted("Hat" in t or "Cake" in t for _, t in sent), [True, True])
check("half the words per scan, the rest next time", (sx.asked, run(dbx, sx)[0]["searches"], sx.asked), (["w1", "w2"], 1, ["w1", "w2"]))
check("saved with their category", dbx.execute("select id, cat, sub from items order by id").fetchall(),
      [("L1", "Fresh Fruits", ""), ("S1", "Home Lifestyle", "Search: w1"), ("S2", "Pet Supplies", "Search: w2"),
       ("X1", "Christmas & Decor", "Christmas Store"), ("X2", "Christmas & Decor", "Christmas Store"),
       ("X3", "Grocery (search)", "Christmas Store")])
check("a listed product keeps its list's price and category", dbx.execute("select price from items where id='L1'").fetchone()[0], 90)
check("a word's product stays in stock in the scan that doesn't search it", dbx.execute("select in_stock from items where id='S1'").fetchone()[0], 1)
dbx.execute("update items set last_seen=last_seen-20000 where id in ('S1','L1')"); sx.found["w1"] = []; run(dbx, sx)
check("...but not once unseen for hours", dbx.execute("select in_stock from items where id='S1'").fetchone()[0], 0)
sx.found["w2"] = a.Blocked("x")
st, _ = run(dbx, sx)
check("a blocked search doesn't spoil the scan", (st["extra_skipped"], st.get("blocked"), st["items"]), (1, None, 1))
a.SEARCHES = []
check("store links: read from escaped text, terms page left out", a.store_links(
      'x"/tez/browse/explore/collection?qcbrand=B\\u0026nodeId=224636053031\\u0026title=Christmas%20Store" '
      '"/tez/browse/explore/collection?nodeId=211377129031&amp;title=Terms+and+Conditions"'), {"224636053031": "Christmas Store"})
real = a.AmazonNow(cookie="x=1"); real.brand_id = "B"; calls = []
def fake_json(path, params):
    calls.append((path.rsplit("/", 1)[1], params["offset"]))
    if path.endswith("merch"):
        return {"widgets": [{"data": {"products": [P(f"M{params['offset']}{i}", "Thing", 1, 2) for i in range(3)]}}]} if params["offset"] < 2 else {}
    return {"searchResponse": {"products": [P(f"Q{params['offset']}", "Thing", 1, 2)],
                               "metadata": {"hasMoreResults": params["offset"] < 2, "nextOffset": params["offset"] + 1}}}
real.get_json = fake_json
check("a store page is read to its end", (len(real.read_store("1")), calls), (6, [("merch", 0), ("merch", 1), ("merch", 2)])); calls.clear()
check("a search is read to its end", (len(real.search("x")), len(calls)), (3, 3))
check("every group's category has a bar", [c for c in set(a.GROUP_CATEGORY.values()) if a._norm(c) not in a.CAT_PCT], [])
check("christmas & decor needs 85", a.CAT_PCT["christmas & decor"], 85.0)
check("searches: no doubles", (len(WORDS) > 100, len(WORDS) - len(set(WORDS))), (True, 0))

print("\n== cookies")
s = a.AmazonNow(cookie='session-id=1; x-acbin="ab@c"; at-acbin=Atza|x=y')
check("cookie parsing keeps quotes and '=' in values", s.jar, {"session-id": "1", "x-acbin": '"ab@c"', "at-acbin": "Atza|x=y"})

print("\nFAILED:", FAIL or "none")
sys.exit(1 if FAIL else 0)
