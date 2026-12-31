import csv
import random
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import reorder_audit as ra  # noqa: E402

AS_OF = date(2026, 12, 1)
FIELDS = ["Name", "Email", "Phone", "Financial Status", "Currency", "Subtotal", "Total", "Created at",
          "Lineitem quantity", "Lineitem name", "Lineitem sku", "Cancelled at", "Tags", "Source", "Notes",
          "Accepts Marketing"]


def product(name, food=None, **days):
    return ra.Product(name, food or name.lower(), days or {"medium": 40}, (name.lower(),))


BIG = product("Dry 25 lb", "dry", medium=60, large=33)
SMALL = product("Dry 5 lb", "dry", small=28, medium=12)
CAT = product("Cat 6 lb", medium=50)


def row(name, email, ago, item="Dry 25 lb", qty=1, subtotal="70.00", status="paid", **extra):
    day = AS_OF - timedelta(days=ago)
    return {"Name": name, "Email": email, "Financial Status": status, "Currency": "USD", "Subtotal": subtotal,
            "Total": "99.00", "Created at": f"{day} 23:30:00 -0500", "Lineitem quantity": str(qty),
            "Lineitem name": item, "Source": "web", **extra}


def more(name, email, ago, item, qty=1):
    """A continuation row: Shopify leaves the order-level columns blank."""
    return row(name, email, ago, item, qty, subtotal="", status="", Currency="", Source="")


def history(email, agos, item="Dry 25 lb", **kw):
    return [row(f"#{email}-{ago}", email, ago, item, **kw) for ago in agos]


@pytest.fixture
def run(tmp_path):
    def _run(rows, products=(BIG, SMALL, CAT), as_of=AS_OF):
        path = tmp_path / "orders.csv"
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, FIELDS)
            w.writeheader()
            w.writerows(rows)
        return ra.audit(ra.load_orders(path), list(products), as_of)
    return _run


# --- Reading labels ---------------------------------------------------------

@pytest.mark.parametrize("text,amount,unit", [
    ("250 g", 250, "g"), ("2 kg", 2000, "g"), ("1 lb", 453.592, "g"), ("5 lbs.", 2267.962, "g"), ("1 pound", 453.592, "g"), ("3 ounces", 85.0485, "g"), ("5 grams", 5, "g"),
    ("16 oz", 453.592, "g"), ("12 x 5.5 oz", 1871.068, "g"), ("12x100g", 1200, "g"),
    ("1 cup", 1, "cup"), ("3/4 cup", .75, "cup"), ("1 1/2 cups", 1.5, "cup"), ("1-1/2 Cups", 1.5, "cup"),
    ("2½ cups", 2.5, "cup"), ("⅓ cup", 1 / 3, "cup"), (".5 cup", .5, "cup"),
    ("24 cans", 24, "can"), ("1 can", 1, "can"), ("2 pouches", 2, "pouch"), ("45 days", 45, "day"),
])
def test_amounts_as_labels_write_them(text, amount, unit):
    value, got = ra.parse_amount(text)
    assert (value, got) == (pytest.approx(amount, rel=1e-4), unit)


@pytest.mark.parametrize("text", ["", "cup", "25", "1/0 cup", "1 to 2 cups", "1-2 cups", "0 cups", "-1 cup"])
def test_unreadable_amounts(text):
    with pytest.raises(ValueError):
        ra.parse_amount(text)


HEAD = "product,food,bag,small,medium,large,kcal_per_kg,kcal_per_cup,match\n"


def labels(tmp_path, text, head=HEAD):
    path = tmp_path / "labels.csv"
    path.write_text(head + text, encoding="utf-8")
    return ra.load_labels(path)


def test_supply_days_come_from_the_label(tmp_path):
    # 330 kcal/cup at 3,400 kcal/kg is 97 g a cup, so 25 lb is 116.8 cups
    big, grams, cans, stated = labels(tmp_path,
        "Dry 25 lb,Dry,25 lb,,2 cups,3 1/2 cups,3400,330,\n"
        "Fresh,,2 kg,100 g,,250 g,,,\n"
        "Stew,,12 cans,1/2 can,1 can,,,,\n"
        "Raw,,,,30 days,,,,\n")
    assert big.supply == {"medium": 58, "large": 33}
    assert grams.supply == {"small": 20, "large": 8}
    assert cans.supply == {"small": 24, "medium": 12}
    assert stated.supply == {"medium": 30}
    assert (big.food, grams.food) == ("dry", "fresh")


@pytest.mark.parametrize("line,message", [
    ("Dry,,25 lb,,2 cups,,,,", "kcal_per_kg and kcal_per_cup"),       # cups need the calorie figures
    ("Dry,,25 lb,,2 cups,,3400,,", "kcal_per_kg and kcal_per_cup"),
    ("Dry,,25 lb,,2 cups,,330,3400,", "swapped"),
    ("Dry,,25 lb,,,,,,", "small, medium or large"),
    ("Dry,,,,2 cups,,3400,330,", "bag"),
    ("Dry,,25 lb,,1 can,,,,", "can't compare"),
    ("Dry,,25 lb,,1-2 cups,,3400,330,", "1-2 cups"),
    ("Dry,,25 lb,,2 g,,,,", "5669 days"),                              # typo in units
    ("Dry,,1 lb,,,400 g,,,", "less than 2 days"),
    ("Dry,,25 lb,400 g,200 g,,,,", "bigger pet"),                      # sizes the wrong way round
    ("Dry,,25 lb,,200 g,400 g,,,a,b", "comma"),
    (",,25 lb,,200 g,,,,", "product"),
    ("Dry,,25 lb,,200 g,,,,\ndry,,5 lb,,200 g,,,,", "more than one"),
    ("", "no products"),
])
def test_label_mistakes_are_explained(tmp_path, line, message):
    with pytest.raises(ra.AuditError, match=message):
        labels(tmp_path, line + "\n")


def test_label_file_needs_its_columns(tmp_path):
    with pytest.raises(ra.AuditError, match="medium"):
        labels(tmp_path, "Dry,40\n", head="product,supply_days\n")


def test_matching_by_name_flavor_and_sku(tmp_path, run):
    products = labels(tmp_path, '"Dry, 25 lb",,25 lb,,200 g,,,,Chicken - 25 lb|Salmon - 25 lb|DRY-25\n'
                                "Cat 6 lb,,6 lb,,60 g,,,,\n")
    a = run([row("#1", "a@example.com", 90, "chicken  - 25 LB"), row("#2", "b@example.com", 90, "Salmon - 25 lb"),
             row("#3", "c@example.com", 90, "Old name", **{"Lineitem sku": "dry-25"}),
             row("#4", "d@example.com", 90, "Cat 6 lb")], products)
    assert [p.customers for p in a.products] == [3, 1]


# --- Customers, repeats and gaps --------------------------------------------

def test_per_product_numbers(run):
    a = run(history("a@example.com", [100]) + history("A@Example.com ", [64])      # gap 36
            + history("b@example.com", [200, 160, 130])                             # gaps 40, 30
            + history("c@example.com", [90]) + history("d@example.com", [90], "Cat 6 lb"))
    big, small, cat = a.products
    assert (big.customers, big.repeaters, big.median_gap) == (3, 2, 36)
    assert (small.customers, small.repeaters, small.median_gap) == (0, 0, None)
    assert (cat.customers, cat.repeaters, cat.median_gap) == (1, 0, None)


def test_flavor_rotation_does_not_double_the_gap(run):
    chicken, salmon = product("Chicken", "dry"), product("Salmon", "dry")
    rows = [row(f"#{i}", "a@example.com", 200 - 40 * i, ["Chicken", "Salmon"][i % 2]) for i in range(5)]
    a = run(rows, [chicken, salmon])
    assert [p.median_gap for p in a.products] == [40, 40]
    assert [p.repeaters for p in a.products] == [1, 1]
    separate = run(rows, [product("Chicken"), product("Salmon")])  # not declared the same food
    assert [p.median_gap for p in separate.products] == [80, 80]


def test_trial_buyer_who_moves_to_a_full_bag_came_back_for_the_trial_only(run):
    a = run(history("a@example.com", [100], "Dry 5 lb") + history("a@example.com", [80], "Dry 25 lb"))
    big, small, _ = a.products
    assert (small.customers, small.repeaters, small.median_gap) == (1, 1, 20)
    assert (big.customers, big.repeaters, big.median_gap) == (1, 0, None)
    assert a.one_time == 0


def test_other_food_is_not_a_repeat_of_this_food_but_is_not_one_time(run):
    a = run(history("a@example.com", [100], "Cat 6 lb") + history("a@example.com", [60], "Dry 25 lb"))
    assert [p.repeaters for p in a.products] == [0, 0, 0]
    assert (a.customers, a.one_time) == (1, 0)


def test_window_and_earlier_history(run):
    a = run(history("old@example.com", [500]) + history("back@example.com", [400, 350])
            + history("edge@example.com", [365]) + history("in@example.com", [364])
            + history("future@example.com", [-3]))
    assert a.customers == a.products[0].customers == 2
    assert a.one_time == 1  # "back" returned, though their first order was over a year ago
    assert a.products[0].median_gap == 50


def test_gaps_that_ended_before_the_window_are_ignored(run):
    a = run(history("a@example.com", [600, 500, 390, 350]))
    assert a.products[0].median_gap == 40


def test_window_edge_is_the_same_for_gaps_and_customers(run):
    a = run(history("a@example.com", [405, 365, 300]))
    assert a.products[0].median_gap == 65  # the order 365 days ago is just outside


def test_removed_items_and_blank_subtotals(run):
    a = run([row("#1", "a@example.com", 100), row("#2", "a@example.com", 60, "Cat 6 lb"),
             more("#2", "a@example.com", 60, "Dry 25 lb", qty=0), row("#3", "b@example.com", 50, subtotal="")])
    assert (a.products[0].repeaters, a.customers) == (0, 1)
    assert a.skipped == {"for $0": 1}


def test_orders_that_are_not_purchases_are_left_out(run):
    a = run([
        row("#1", "a@example.com", 100),
        row("#2", "a@example.com", 50, status="refunded"),
        row("#3", "a@example.com", 40, status="voided"),
        row("#4", "a@example.com", 30, **{"Cancelled at": "2026-11-02 10:00:00 -0500"}),
        row("#5", "a@example.com", 20, subtotal="0.00"),
        row("#6", "", 10),
        row("#7", "a@example.com", 100, status="partially_refunded"),  # same day: one purchase
        row("#8", "z@example.com", 500, status="refunded"),            # outside the window: not counted
    ])
    assert (a.customers, a.one_time) == (1, 1)
    assert a.skipped == {"cancelled, refunded or voided": 3, "for $0": 1, "without an email or phone": 1}


def test_phone_identifies_customer_without_email(run):
    a = run([row("#1", "", 90, Phone="'+1 555-0100"), row("#2", "", 50, Phone="+15550100")])
    assert (a.customers, a.one_time) == (1, 0)


def test_subscription_renewals_count_as_repeats_but_not_as_customer_timing(run):
    a = run(history("a@example.com", [150], Tags="Subscription, Subscription First Order")
            + history("a@example.com", [120, 90], Tags="Subscription, Subscription Recurring Order")
            + history("b@example.com", [100]) + history("b@example.com", [70], Source="subscription_contract")
            + history("c@example.com", [100, 55]))
    big = a.products[0]
    assert (big.customers, big.repeaters) == (3, 3)
    assert big.median_gap == 45                    # only c chose when to reorder
    assert a.renewal_share == pytest.approx(3 / 7)


# --- How long a bag really lasts --------------------------------------------

def paced(days, n=12, item="Dry 25 lb", qty=1):
    return [r for i in range(n) for r in history(f"p{i}@example.com", [days + 20, 20], item, qty=qty)]


@pytest.mark.parametrize("days,size,run_out,reminder", [
    (35, "large", 33, 26),    # large dogs, a little late: remind before the label's run-out
    (30, "large", 30, 24),    # quicker than the label: trust the orders
    (64, "medium", 60, 50),
    (55, "medium", 55, 45),
])
def test_pet_size_is_read_from_the_orders(run, days, size, run_out, reminder):
    big = run(paced(days)).products[0]
    assert (big.size, big.run_out, ra.reminder_day(big.run_out)) == (size, run_out, reminder)
    assert big.from_orders


def test_two_bags_last_twice_as_long(run):
    big = run(paced(70, qty=2)).products[0]
    assert (big.median_gap, big.size, big.run_out) == (35, "large", 33)


def test_same_product_twice_in_an_order_adds_up(run):
    rows = []
    for i in range(12):
        who = f"p{i}@example.com"
        rows += [row(f"#a{i}", who, 90), more(f"#a{i}", who, 90, "Dry 25 lb"), row(f"#b{i}", who, 20)]
    assert run(rows).products[0].run_out == 33


def test_mixed_sizes_in_one_order_say_nothing_about_one_bag(run):
    rows = []
    for i in range(12):
        who = f"p{i}@example.com"
        rows += [row(f"#a{i}", who, 90), more(f"#a{i}", who, 90, "Dry 5 lb"), row(f"#b{i}", who, 20)]
    big = run(rows).products[0]
    assert big.median_gap is None and not big.from_orders


def test_too_few_reorders_falls_back_to_the_label(run):
    big, small, cat = run(paced(35, n=9)).products
    assert (big.size, big.run_out, big.from_orders) == ("medium", 60, False)
    assert run(paced(35, n=10)).products[0].from_orders
    no_medium = run(paced(35, n=1), [product("Dry 25 lb", small=90, large=33)]).products[0]
    assert no_medium.size == "large"  # the earliest run-out is the safe guess


def test_known_store_is_recovered(run):
    """Simulated dogs whose real pace is known: the audit should find it and remind in time."""
    rng = random.Random(3)
    rows, on_time = [], 0
    paces = [round(rng.gauss(34, 3)) for _ in range(300)]
    for i, pace in enumerate(paces):
        start = rng.randint(0, 360)
        rows += history(f"d{i}@example.com", list(range(start, 0, -pace)) or [start])
    big = run(rows).products[0]
    assert big.size == "large" and abs(big.median_gap - 34) <= 1
    on_time = sum(ra.reminder_day(big.run_out) < pace for pace in paces) / len(paces)
    assert on_time > 0.95


@pytest.mark.parametrize("supply,day", [(30, 24), (60, 50), (20, 16), (90, 80), (3, 2), (2, 1)])
def test_reminder_day_matches_doc_and_is_before_run_out(supply, day):
    assert ra.reminder_day(supply) == day


# --- Money at stake ---------------------------------------------------------

def test_money_counts_food_customers_only(run):
    rows = [r for i in range(20) for r in history(f"f{i}@example.com", [100], subtotal="42.00")]
    rows += [r for i in range(50) for r in history(f"t{i}@example.com", [100], "Rope toy", subtotal="9.00")]
    a = run(rows)
    assert (a.customers, a.one_time, a.aov, a.other_customers) == (20, 20, 42, 50)
    assert a.winback_orders == pytest.approx(2)
    assert a.money_at_stake == pytest.approx(84)
    assert a.unlisted == {"Rope toy": 50}


def test_average_is_per_order_from_subtotal(run):
    a = run([row("#1", "a@example.com", 100, subtotal="100.00"), more("#1", "a@example.com", 100, "Cat 6 lb"),
             row("#2", "b@example.com", 60, subtotal="20.00"), row("#3", "b@example.com", 400, subtotal="999.00")])
    assert a.aov == 60


def test_a_later_toy_order_means_not_a_one_time_buyer(run):
    a = run(history("a@example.com", [100]) + history("a@example.com", [50], "Rope toy"))
    assert (a.customers, a.one_time) == (1, 0)


def test_one_time_buyers_with_food_left(run):
    a = run(history("a@example.com", [59]) + history("b@example.com", [60])  # a medium dog's bag lasts 60 days
            + history("c@example.com", [100], qty=2) + history("d@example.com", [70, 30]))
    assert (a.one_time, a.not_run_out) == (3, 2)


def test_money_leaves_out_buyers_with_food_left(run):
    a = run(history("a@example.com", [59]) + history("b@example.com", [60]) + history("c@example.com", [100]))
    assert (a.one_time, a.run_out) == (3, 2)
    assert a.money_at_stake == pytest.approx(2 * 0.10 * 70)
    assert a.money_all_one_time == pytest.approx(3 * 0.10 * 70)


def test_emailable_buyers_agreed_and_have_run_out(run):
    yes, no = {"Accepts Marketing": "yes"}, {"Accepts Marketing": "no"}
    a = run([row("#1", "yes@example.com", 100, **yes), more("#1", "yes@example.com", 100, "Rope toy"),
             row("#2", "no@example.com", 100, **no),
             row("#3", "recent@example.com", 10, **yes),
             row("#4", "", 100, Phone="555 0100", **yes),                     # nothing to email
             row("#5", "changed@example.com", 102, status="refunded", **yes),  # the kept order says no
             row("#6", "changed@example.com", 100, **no),
             row("#7", "mixed@example.com", 130, **yes), row("#8", "mixed@example.com", 130, **no)])
    assert (a.one_time, a.run_out, a.emailable) == (6, 5, 1)
    assert a.money_if_emailable == pytest.approx(0.10 * a.aov)


def test_no_consent_column_is_unknown_not_zero(tmp_path):
    path = tmp_path / "o.csv"
    path.write_text("Name,Email,Financial Status,Subtotal,Created at,Lineitem quantity,Lineitem name\n"
                    "#1,a@example.com,paid,70,2026-01-05,1,Dry 25 lb\n")
    a = ra.audit(ra.load_orders(path), [BIG], AS_OF)
    assert a.emailable is None
    assert "agreed to marketing email" not in ra.render(a, "S")
    assert "Accepts Marketing" in "\n".join(ra.warnings(a))


def test_answer_key():
    """Every number in the hand-worked answer key for sample/test_orders.csv."""
    a = ra.audit(ra.load_orders(ROOT / "sample/test_orders.csv"), ra.load_labels(ROOT / "sample/test_labels.csv"),
                 date(2026, 12, 27))
    assert sum(a.skipped.values()) == 3
    assert (a.customers, a.one_time, a.not_run_out, a.run_out, a.emailable) == (11, 4, 1, 3, 2)
    assert [round(n, 2) for n in (a.aov, a.money_all_one_time, a.money_at_stake)] == [41.89, 16.76, 12.57]
    assert [(p.customers, p.repeaters, p.median_gap) for p in a.products] == [(6, 2, 40), (4, 4, 32), (2, 1, 53)]


# --- Bad input --------------------------------------------------------------

def test_no_food_customers_is_an_error(run):
    with pytest.raises(ra.AuditError, match="No one bought"):
        run(history("a@example.com", [500]))
    with pytest.raises(ra.AuditError, match="No one bought"):
        run(history("a@example.com", [50], "Rope toy"))


def test_mixed_currency_is_an_error(run):
    with pytest.raises(ra.AuditError, match="currency"):
        run([row("#1", "a@example.com", 50), row("#2", "b@example.com", 50, Currency="CAD")])


def test_bad_order_files(tmp_path):
    path = tmp_path / "o.csv"
    path.write_text("Name,Email\n#1,a@example.com\n")
    with pytest.raises(ra.AuditError, match="Lineitem name"):
        ra.load_orders(path)
    head = "Name,Email,Financial Status,Subtotal,Created at,Lineitem quantity,Lineitem name\n"
    path.write_text(head + "#1,a@example.com,paid,5,1/2/26 9:00,1,Tea\n")
    with pytest.raises(ra.AuditError, match="line 2.*date"):
        ra.load_orders(path)
    path.write_text(head)
    with pytest.raises(ra.AuditError, match="no orders"):
        ra.load_orders(path)
    path.write_bytes(head.encode() + "#1,a@example.com,paid,5,2026-01-01,1,Pâté\n".encode("cp1252"))
    with pytest.raises(ra.AuditError, match="UTF-8"):
        ra.load_orders(path)


def test_very_long_order_note(run):
    assert run([row("#1", "a@example.com", 50, Notes="x" * 200_000)]).customers == 1


# --- The report -------------------------------------------------------------

def result(name, supply, customers, repeaters, gap, size="medium", run_out=None, paces=()):
    return ra.ProductResult(product(name, **supply), customers, repeaters, gap, list(paces), size,
                            run_out or supply[size], True)


def make_audit(**changes):
    values = dict(
        as_of=AS_OF, first_order=date(2025, 1, 1), currency="USD",
        products=[result("Dry food, 25 lb", {"medium": 60, "large": 30}, 3200, 992, 36, "large", 30, [28, 32, 36, 60, 64]),
                  result("Cat food, 6 lb", {"medium": 60}, 1900, 456, 71),
                  result("Trial bag", {"small": 5}, 4000, 171, 27, "small")],
        customers=6000, one_time=4381, aov=42.0)
    return ra.Audit(**{**values, **changes})


def test_report_keeps_the_doc_layout():
    text = ra.render(make_audit(), "Example Pet Food Co.")
    assert text.startswith("# Reorder audit: Example Pet Food Co.\n")
    for line in [
        "| Product | Supply per unit | Customers (12 months) | Bought again | Typical gap per unit | Best reminder day |",
        "| Dry food, 25 lb | 30 days (large pet) | 3,200 | 31% | 36 days | Day 24 |",
        "| Cat food, 6 lb | 60 days | 1,900 | 24% | 71 days | Day 50 |",
    ]:
        assert line in text.splitlines()
    assert "**The short version:** 73% of your food customers" in text
    assert "about $18,000 a year" in text and "assuming they win back 1 in 10" in text
    assert ("4,381 of 6,000 food customers bought once, and 4,381 of those should have run out of food by now. If "
            "run-out reminders bring back 1 in 10 of those 4,381 for one more order at your $42 average, that’s about 438 orders, or $18,400 a year. The 1 in 10 is an assumption to "
            "test, not a promise.") in text
    order = ["The short version", "| Product", "Money at stake", "Three fixes", "What I’d check", "How I counted"]
    assert sorted(order, key=text.index) == order


def test_report_gives_reminder_days_by_pet_size():
    lines = ra.render(make_audit(), "S").splitlines()
    assert "| Product | Small pet | Medium pet | Large pet |" in lines
    assert "| Dry food, 25 lb | – | Day 50 | Day 24 |" in lines
    assert "| Trial bag | Day 4 | – | – |" in lines
    one_size = ra.render(make_audit(products=[result("Cat", {"medium": 50}, 10, 5, 50)]), "S")
    assert "Small pet" not in one_size and "by pet size" not in one_size


def test_subscription_advice_skips_trial_bags_and_uses_the_nearest_week():
    text = ra.render(make_audit(), "S")
    assert "**Subscribe and save on Dry food, 25 lb first:**" in text  # the trial bag has more buyers
    assert "every 4 weeks for a large pet and 9 weeks for a medium pet, with the option to skip one" in text
    assert "already" not in text.split("2. ")[1].split("3. ")[0]
    assert "25% of your food orders are already subscription renewals" in ra.render(make_audit(renewal_share=.25), "S")


@pytest.mark.parametrize("days,weeks", [(33, "5 weeks"), (31, "4 weeks"), (32, "5 weeks"), (50, "7 weeks"), (2, "1 week")])
def test_delivery_is_the_whole_week_nearest_to_the_supply(days, weeks):
    # 25 lb lasts a large dog 33 days: every 4 weeks would pile up bags
    assert ra.delivery_text(result("Dry", {"large": days}, 9, 9, 9, "large")) == weeks


def test_short_version_describes_the_spread():
    text = ra.render(make_audit(products=[result("Dry", {"large": 30}, 50, 20, 40, "large", 30, range(20, 81, 5))]), "S")
    assert "come within 35 days per bag, and another quarter take 65 or more" in text
    steady = ra.render(make_audit(products=[result("Dry", {"large": 30}, 50, 20, 40, "large", 30, [40] * 20)]), "S")
    assert "typically come back after 40 days per unit" in steady and "quarter" not in steady


def test_no_one_time_buyers_or_very_few():
    none = ra.render(make_audit(one_time=0), "S")
    assert "$0" not in none and "0%" not in none.split("|")[0]
    few = ra.render(make_audit(one_time=3, customers=9), "S")
    assert "less than 1 order, or $12.60 a year" in few
    assert "that’s about 1 order, or $42 a year" in ra.render(make_audit(one_time=10), "S")


def test_money_text_leads_with_run_out_buyers_and_shows_emailable():
    text = ra.render(make_audit(one_time=4000, not_run_out=1000, emailable=1500), "S")
    assert "about $13,000 a year" in text.split("| Product")[0]
    assert "3,000 of those should have run out" in text and "or $12,600 a year" in text
    assert "1,500 of the 3,000 agreed to marketing email. Counting only them, it’s $6,300 a year." in text
    assert "Counting them too would make the money at stake $16,800." in text


def test_nothing_at_stake_while_every_one_time_buyer_has_food():
    text = ra.render(make_audit(one_time=5, not_run_out=5, emailable=0), "S")
    assert "none of them should have run out of food yet" in text
    assert "$0" not in text and "could bring back" not in text


@pytest.mark.parametrize("n,words", [(1, "Food 0:**"), (2, "both products:**"), (3, "all three products:**"),
                                     (4, "all four products:**"), (5, "all 5 products:**")])
def test_wording_for_each_number_of_products(n, words):
    text = ra.render(make_audit(products=[result(f"Food {i}", {"medium": 9}, 10 - i, 5, 50) for i in range(n)]), "S")
    assert f"**Run-out reminders for {words}" in text
    assert f"**Subscribe and save on Food 0{' first' if n > 1 else ''}:** Offer delivery every 1 week, with the option to skip one, starting" in text


def test_subscribe_first_needs_two_weeks_of_food():
    def lead(days):
        text = ra.render(make_audit(products=[result("Little", {"small": days}, 90, 9, 9, "small"),
                                              result("Big", {"large": 30}, 50, 9, 9, "large")]), "S")
        return text.split("Subscribe and save on ")[1].split(" first")[0]
    assert (lead(13), lead(14)) == ("Big", "Little")


def test_history_a_month_short_of_a_year_is_still_a_year():
    days = lambda n: ra.render(make_audit(first_order=AS_OF - timedelta(days=n)), "S")
    assert "only goes back" in days(333) and "only goes back" not in days(334)


def test_notes_appear_only_when_they_apply(run):
    plain = ra.render(make_audit(), "S")
    for phrase in ["only goes back to", "Left out", "shouldn’t have run out", "didn’t buy any", "label alone"]:
        assert phrase not in plain
    text = ra.render(run(history("a@example.com", [40]) + history("t@example.com", [40], "Rope toy")
                         + [row("#r", "r@example.com", 40, status="refunded")]), "S")
    assert "only goes back to 2026-10-22" in text
    assert "1 of the 1 one-time buyers" in text
    assert "1 customer who didn’t buy any" in text
    assert "Left out: 1 order cancelled, refunded or voided." in text
    assert "label alone" in text


def test_warnings_for_the_person_running_it(run):
    def said(rows):
        return "\n".join(ra.warnings(run(rows)))
    text = said(history("a@example.com", [60]) + history("b@example.com", [60], "Mystery kibble"))
    assert '"Cat 6 lb"' in text and "No one bought" in text and "Mystery kibble" in text
    assert "only 0 usable reorders" in text
    assert "faster than the label" in said(paced(15))
    assert "slower than the label" in said(paced(120))
    assert "than the label" not in said(paced(35)) + said(paced(27)) + said(paced(85))


def test_long_list_of_unlisted_products_is_cut(run):
    base = history("a@example.com", [60])
    toys = lambda n: list(ra.warnings(run(base + [row(f"#t{i}", "t@example.com", 50, f"Toy {i}") for i in range(n)])))
    assert toys(21)[-1] == "    ...and 1 more" and sum("Toy" in w for w in toys(21)) == 20
    assert "more" not in toys(20)[-1]


def test_money_formats():
    assert [ra.money(42, "USD"), ra.money(41.6, "GBP"), ra.money(5, "CAD")] == ["$42", "£41.60", "CAD 5"]
    assert [ra.money(18400.2, "USD", 2), ra.money(18400.2, "USD", 3), ra.money(12.57, "USD", 3)] == ["$18,000", "$18,400", "$12.57"]


# --- The command ------------------------------------------------------------

def command(*args):
    return subprocess.run([sys.executable, str(ROOT / "reorder_audit.py"), *map(str, args)], capture_output=True, text=True)


def test_committed_sample_report_is_current(tmp_path):
    out = tmp_path / "report.md"
    r = command(ROOT / "sample/orders_export.csv", ROOT / "sample/bag_labels.csv",
                "--store", "Example Pet Food Co. (made-up data)", "-o", out)
    assert r.returncode == 0, r.stderr
    assert "Check: These are in the export" in r.stderr and re.search(r"\n +[\d,]+  Rope toy\n", r.stderr)
    assert out.read_text(encoding="utf-8") == (ROOT / "sample/report.md").read_text(encoding="utf-8")


def test_as_of_and_printing(tmp_path):
    r = command(ROOT / "sample/orders_export.csv", ROOT / "sample/bag_labels.csv", "--store", "S", "--as-of", "2026-11-30")
    assert r.returncode == 0 and "The 12 months end on 2026-11-30." in r.stdout


def test_errors_are_plain(tmp_path):
    r = command(tmp_path / "nope.csv", ROOT / "sample/bag_labels.csv", "--store", "S")
    assert r.returncode == 1 and r.stderr.startswith("Error:") and "Traceback" not in r.stderr
