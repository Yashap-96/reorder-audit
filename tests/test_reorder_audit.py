import csv
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import reorder_audit as ra  # noqa: E402

AS_OF = date(2026, 12, 1)
FIELDS = ["Name", "Email", "Phone", "Financial Status", "Currency", "Subtotal", "Total",
          "Created at", "Lineitem quantity", "Lineitem name", "Lineitem sku", "Cancelled at"]
MAG = ra.Product("Magnesium", 30, ("magnesium",))
TEA = ra.Product("Tea", 20, ("tea",))


def row(name, email, ago, item="Magnesium", qty=1, subtotal="40.00", status="paid", **extra):
    day = AS_OF - timedelta(days=ago)
    return {"Name": name, "Email": email, "Financial Status": status, "Currency": "USD",
            "Subtotal": subtotal, "Total": "99.00", "Created at": f"{day} 23:30:00 -0500",
            "Lineitem quantity": str(qty), "Lineitem name": item, **extra}


def more(name, email, ago, item, qty=1):
    """A continuation row: Shopify leaves the order-level columns blank."""
    return row(name, email, ago, item, qty, subtotal="", status="", Currency="")


@pytest.fixture
def run(tmp_path):
    def _run(rows, products=(MAG, TEA), as_of=AS_OF):
        path = tmp_path / "orders.csv"
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, FIELDS)
            w.writeheader()
            w.writerows(rows)
        return ra.audit(ra.load_orders(path), list(products), as_of)
    return _run


@pytest.mark.parametrize("supply,day", [(30, 24), (60, 50), (20, 16), (90, 80), (3, 2)])
def test_reminder_day_matches_doc_and_is_before_run_out(supply, day):
    assert ra.reminder_day(supply) == day


def test_per_product_numbers(run):
    a = run([
        row("#1", "a@example.com", 100), row("#2", "A@Example.com ", 64),   # gap 36
        row("#3", "b@example.com", 200), row("#4", "b@example.com", 160),   # gap 40
        row("#5", "b@example.com", 130),                                      # gap 30
        row("#6", "c@example.com", 90),
        row("#7", "d@example.com", 90),
    ])
    mag, tea = a.products
    assert (mag.customers, mag.repeaters, mag.median_gap) == (4, 2, 36)
    assert (tea.customers, tea.repeaters, tea.median_gap) == (0, 0, None)


def test_multi_item_orders_count_once_and_products_are_separate(run):
    a = run([
        row("#1", "a@example.com", 100), more("#1", "a@example.com", 100, "Tea"),
        row("#2", "a@example.com", 60, "Tea", subtotal="20.00"),
    ])
    mag, tea = a.products
    assert (mag.customers, mag.repeaters) == (1, 0)
    assert (tea.customers, tea.repeaters, tea.median_gap) == (1, 1, 40)
    assert (a.customers, a.one_time) == (1, 0)  # came back, so not a one-time buyer
    assert a.aov == 30  # two orders, from Subtotal and not Total


def test_window_and_earlier_history(run):
    a = run([
        row("#1", "old@example.com", 500),                                    # outside
        row("#2", "back@example.com", 400), row("#3", "back@example.com", 350),
        row("#4", "edge@example.com", 365), row("#5", "in@example.com", 364),
        row("#6", "future@example.com", -3),                                  # after as-of
    ])
    assert a.customers == 2
    assert a.one_time == 1  # "back" returned, though their first order was over a year ago
    assert a.products[0].median_gap == 50


def test_orders_that_are_not_purchases_are_left_out(run):
    a = run([
        row("#1", "a@example.com", 100),
        row("#2", "a@example.com", 50, status="refunded"),
        row("#3", "a@example.com", 40, status="voided"),
        row("#4", "a@example.com", 30, **{"Cancelled at": "2026-11-02 10:00:00 -0500"}),
        row("#5", "a@example.com", 20, subtotal="0.00"),
        row("#6", "", 10),
        row("#7", "a@example.com", 100, status="partially_refunded"),  # same day: one purchase
    ])
    assert (a.customers, a.one_time) == (1, 1)
    assert a.skipped == {"cancelled, refunded or voided": 3, "free ($0)": 1,
                         "without an email or phone": 1}


def test_phone_identifies_customer_without_email(run):
    a = run([row("#1", "", 90, Phone="'+1 555-0100"), row("#2", "", 50, Phone="+15550100")])
    assert (a.customers, a.one_time) == (1, 0)


def test_money_at_stake_and_recent_buyers(run):
    rows = [row(f"#{i}", f"c{i}@example.com", 100, subtotal="42.00") for i in range(20)]
    rows += [row("#r1", "r1@example.com", 5, subtotal="42.00"),
             row("#r2", "r2@example.com", 45, qty=2, subtotal="42.00")]  # 60 days of supply
    a = run(rows)
    assert a.one_time == 22
    assert a.not_run_out == 2
    assert a.winback_orders == pytest.approx(2.2)
    assert a.money_at_stake == pytest.approx(92.4)


def test_lateness_allows_for_quantity(run):
    a = run([row("#1", "a@example.com", 100, qty=2), row("#2", "a@example.com", 35)])
    assert a.median_late == 5  # 65-day gap on a 60-day supply


def test_unlisted_products_are_reported(run):
    a = run([row("#1", "a@example.com", 90, "Mug"), row("#2", "b@example.com", 90)])
    assert a.unlisted == {"Mug": 1}
    assert a.one_time_unlisted == 1


def test_same_product_twice_in_an_order_adds_quantity(run):
    a = run([row("#1", "a@example.com", 100), more("#1", "a@example.com", 100, "Magnesium"),
             row("#2", "a@example.com", 35)])
    assert a.median_late == 5


def test_no_customers_is_an_error(run):
    with pytest.raises(ra.AuditError, match="No customers"):
        run([row("#1", "a@example.com", 500)])


def test_mixed_currency_is_an_error(run):
    with pytest.raises(ra.AuditError, match="currency"):
        run([row("#1", "a@example.com", 50), row("#2", "b@example.com", 50, Currency="CAD")])


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_supply_matching_by_name_alias_and_sku(tmp_path, run):
    products = ra.load_supply(write(tmp_path / "s.csv",
        'product,supply_days,match\n"Magnesium, 60 capsules",30,Magnesium - 60 ct|MAG-60\nTea,20,\n'))
    a = run([row("#1", "a@example.com", 90, "magnesium  - 60 CT"),
             row("#2", "b@example.com", 90, "Old name", **{"Lineitem sku": "mag-60"}),
             row("#3", "c@example.com", 90, "Tea")], products)
    assert [p.customers for p in a.products] == [2, 1]


@pytest.mark.parametrize("body,message", [
    ("product,supply_days\nMagnesium, 60 capsules,30\n", "line 2"),   # unquoted comma
    ("product,supply_days\nTea,0\n", "line 2"),
    ("product,supply_days\nTea,\n", "line 2"),
    ("product,supply_days\nTea,20\ntea,30\n", "more than one"),
    ("product,supply_days\n", "no products"),
    ("name,days\nTea,20\n", "supply_days"),
])
def test_bad_supply_files(tmp_path, body, message):
    with pytest.raises(ra.AuditError, match=message):
        ra.load_supply(write(tmp_path / "s.csv", body))


def test_bad_order_files(tmp_path):
    with pytest.raises(ra.AuditError, match="Lineitem name"):
        ra.load_orders(write(tmp_path / "o.csv", "Name,Email\n#1,a@example.com\n"))
    head = "Name,Email,Financial Status,Subtotal,Created at,Lineitem quantity,Lineitem name\n"
    with pytest.raises(ra.AuditError, match="date"):
        ra.load_orders(write(tmp_path / "o.csv", head + "#1,a@example.com,paid,5,1/2/26 9:00,1,Tea\n"))


def test_report_reproduces_the_doc_layout():
    """The doc's own numbers should come back as the doc's own table and money line."""
    a = ra.Audit(
        as_of=AS_OF, first_order=date(2025, 1, 1), currency="USD",
        products=[ra.ProductResult("Magnesium, 60 capsules", 30, 3200, 992, 36),
                  ra.ProductResult("Vitamin D3 gummies", 60, 1900, 456, 71),
                  ra.ProductResult("Sleep tea, 20 bags", 20, 900, 171, 27)],
        customers=6000, one_time=4381, aov=42.0, median_late=7)
    text = ra.render(a, "Example Supplement Co.")
    assert text.startswith("# Reorder audit: Example Supplement Co.\n")
    for line in [
        "| Product | Supply per unit | Customers (12 months) | Bought again | Typical gap between orders | Best reminder day |",
        "| Magnesium, 60 capsules | 30 days | 3,200 | 31% | 36 days | Day 24 |",
        "| Vitamin D3 gummies | 60 days | 1,900 | 24% | 71 days | Day 50 |",
        "| Sleep tea, 20 bags | 20 days | 900 | 19% | 27 days | Day 16 |",
    ]:
        assert line in text
    assert "**The short version:** 73% of your customers" in text
    assert "4,381 of 6,000 customers bought once." in text
    assert "about 438 orders, or $18,400 a year" in text
    assert "The 1 in 10 is an assumption to test, not a promise." in text
    order = ["The short version", "| Product", "Money at stake", "Three fixes", "What I’d check"]
    assert sorted(order, key=text.index) == order


def test_report_flags_short_history_and_missing_gap(run):
    text = ra.render(run([row("#1", "a@example.com", 60)]), "S")
    assert "| n/a |" in text
    assert "only goes back to" in text


def test_warns_when_people_reorder_before_the_reminder(run):
    a = run([row("#1", "a@example.com", 60), row("#2", "a@example.com", 45)])
    assert any("reordered by day 15, before the day 24 reminder" in w for w in ra.warnings(a))


def test_two_products_wording(run):
    assert "reminders for both products:" in ra.render(run([row("#1", "a@example.com", 60)]), "S")


def test_committed_sample_report_is_current(tmp_path):
    out = tmp_path / "report.md"
    subprocess.run([sys.executable, str(ROOT / "reorder_audit.py"), str(ROOT / "sample/orders_export.csv"),
                    str(ROOT / "sample/supply_days.csv"), "--store", "Example Supplement Co. (made-up data)",
                    "-o", str(out)], check=True)
    assert out.read_text(encoding="utf-8") == (ROOT / "sample/report.md").read_text(encoding="utf-8")


def test_cli_error_is_plain(tmp_path):
    r = subprocess.run([sys.executable, str(ROOT / "reorder_audit.py"), str(tmp_path / "nope.csv"),
                        str(ROOT / "sample/supply_days.csv"), "--store", "S"], capture_output=True, text=True)
    assert r.returncode == 1 and r.stderr.startswith("Error:") and "Traceback" not in r.stderr
