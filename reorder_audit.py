#!/usr/bin/env python3
"""Reorder audit: a Shopify orders export + supply days per product -> a Markdown report.

    python3 reorder_audit.py orders_export.csv supply_days.csv --store "Store name" -o report.md
"""
import argparse
import csv
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from statistics import median
from typing import Optional

WINDOW_DAYS = 365
WINBACK_RATE = 0.10  # an assumption, labeled as one in the report ("1 in 10")
FEW_REPEATERS = 10   # below this, warn that the typical gap is shaky

ORDER_COLUMNS = ["Name", "Email", "Financial Status", "Subtotal", "Created at",
                 "Lineitem quantity", "Lineitem name"]
NOT_PURCHASES = {"refunded", "voided", "expired"}
SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€"}


class AuditError(Exception):
    """A problem with the input that the person running the script can fix."""


@dataclass(frozen=True)
class Product:
    name: str
    supply_days: int
    keys: tuple  # normalized line item names or SKUs


@dataclass
class Order:
    name: str
    day: date
    customer: str = ""
    status: str = ""
    cancelled: bool = False
    subtotal: Optional[float] = None
    currency: str = ""
    items: list = field(default_factory=list)  # (line item name, SKU, quantity)


@dataclass
class ProductResult:
    name: str
    supply_days: int
    customers: int
    repeaters: int
    median_gap: Optional[float]


@dataclass
class Audit:
    as_of: date
    first_order: date
    currency: str
    products: list
    customers: int
    one_time: int
    aov: float
    median_late: Optional[float] = None  # days past run-out; negative means early
    not_run_out: int = 0        # one-time buyers who should still have product left
    one_time_unlisted: int = 0  # one-time buyers of nothing in the supply file
    unlisted: Counter = field(default_factory=Counter)  # line item name -> orders in window
    skipped: Counter = field(default_factory=Counter)   # reason -> orders in window

    @property
    def winback_orders(self):
        return self.one_time * WINBACK_RATE

    @property
    def money_at_stake(self):
        return self.winback_orders * self.aov


def reminder_day(supply_days):
    """Remind with 20% of the supply left, but never more than 10 days ahead."""
    return supply_days - min(10, max(1, round(supply_days * 0.2)))


# --- Reading the files ------------------------------------------------------

def normalize(text):
    return " ".join((text or "").lower().split())


def read_rows(path, required):
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            missing = [c for c in required if c not in (reader.fieldnames or [])]
            if missing:
                raise AuditError(f"{path} is missing these columns: {', '.join(missing)}")
            return [(reader.line_num, row) for row in reader]
    except OSError as e:
        raise AuditError(f"Can't read {path}: {e.strerror}") from None
    except UnicodeDecodeError:
        raise AuditError(f"{path} is not a UTF-8 CSV file") from None


def load_supply(path):
    products, seen = [], set()
    for line, row in read_rows(path, ["product", "supply_days"]):
        name = (row["product"] or "").strip()
        days = (row["supply_days"] or "").strip()
        if not name and not days:
            continue
        if not name or not days.isdecimal() or int(days) < 2 or None in row:
            raise AuditError(f"{path} line {line}: needs a product and a whole number of supply days "
                             "(2 or more). Put quotes around a product name that contains a comma.")
        keys = tuple(normalize(k) for k in (row.get("match") or "").split("|") if k.strip())
        keys = tuple(dict.fromkeys(keys)) or (normalize(name),)
        for key in keys:
            if key in seen:
                raise AuditError(f"{path} line {line}: \"{key}\" is listed more than one time")
            seen.add(key)
        products.append(Product(name, int(days), keys))
    if not products:
        raise AuditError(f"{path} has no products in it")
    return products


def customer_key(row):
    email = normalize(row["Email"])
    if email:
        return email
    return "".join(c for c in row.get("Phone") or "" if c.isdigit())


def load_orders(path):
    """One Order per order Name. Shopify writes a row per line item and fills the
    order-level columns on the first row only."""
    orders = {}
    for line, row in read_rows(path, ORDER_COLUMNS):
        name = (row["Name"] or "").strip()
        if not name:
            continue
        order = orders.get(name)
        try:
            if order is None:
                # The first 10 characters are the date in the store's own time zone.
                day = date.fromisoformat((row["Created at"] or "").strip()[:10])
                order = orders[name] = Order(name, day)
            if (row["Subtotal"] or "").strip() and order.subtotal is None:
                order.subtotal = float(row["Subtotal"])
            quantity = int(row["Lineitem quantity"] or 0)
        except ValueError:
            raise AuditError(f"{path} line {line}: can't read the date, quantity or subtotal. Use the "
                             "file exactly as Shopify exported it (Excel changes dates when it saves).") from None
        order.customer = order.customer or customer_key(row)
        order.status = order.status or normalize(row["Financial Status"])
        order.currency = order.currency or (row.get("Currency") or "").strip()
        order.cancelled = order.cancelled or bool((row.get("Cancelled at") or "").strip())
        item = (row["Lineitem name"] or "").strip()
        if item and quantity > 0:
            order.items.append((item, normalize(row.get("Lineitem sku")), quantity))
    if not orders:
        raise AuditError(f"{path} has no orders in it")
    return list(orders.values())


# --- The numbers ------------------------------------------------------------

def skip_reason(order):
    if order.cancelled or order.status in NOT_PURCHASES:
        return "cancelled, refunded or voided"
    if not order.subtotal:
        return "free ($0)"
    if not order.customer:
        return "without an email or phone"
    return None


def audit(orders, products, as_of=None):
    """Customers are people with an order in the 365 days up to as_of. Whether they
    "bought again" looks at the whole export, so a customer whose first order was
    13 months ago is not mistaken for a one-time buyer. Orders on the same day are
    one purchase."""
    as_of = as_of or max(o.day for o in orders)
    window_start = as_of - timedelta(days=WINDOW_DAYS)  # exclusive
    orders = [o for o in orders if o.day <= as_of]

    by_key = {key: p for p in products for key in p.keys}
    skipped, unlisted = Counter(), Counter()
    store = defaultdict(set)  # customer -> purchase days
    bought = {p: defaultdict(Counter) for p in products}  # product -> customer -> day -> units
    recent = []

    for o in orders:
        in_window = o.day > window_start
        reason = skip_reason(o)
        if reason:
            skipped[reason] += in_window
            continue
        store[o.customer].add(o.day)
        if in_window:
            recent.append(o)
        names = set()
        for item, sku, quantity in o.items:
            product = by_key.get(normalize(item)) or by_key.get(sku)
            if product:
                bought[product][o.customer][o.day] += quantity
            else:
                names.add(item)
        if in_window:
            unlisted.update(names)

    if not recent:
        raise AuditError(f"No customers with a usable order in the 12 months up to {as_of}")
    currencies = {o.currency for o in recent if o.currency}
    if len(currencies) > 1:
        raise AuditError(f"Orders use more than one currency ({', '.join(sorted(currencies))}), "
                         "so an average order value would be wrong")

    results, late = [], []
    for p in products:
        customers = repeaters = 0
        gaps = []
        for units in bought[p].values():
            days = sorted(units)
            if days[-1] <= window_start:
                continue
            customers += 1
            repeaters += len(days) > 1
            for before, after in zip(days, days[1:]):
                if after > window_start:
                    gap = (after - before).days
                    gaps.append(gap)
                    late.append(gap - p.supply_days * units[before])
        results.append(ProductResult(p.name, p.supply_days, customers, repeaters,
                                     median(gaps) if gaps else None))

    active = {c: days for c, days in store.items() if max(days) > window_start}
    one_time = {c: max(days) for c, days in active.items() if len(days) == 1}
    not_run_out = one_time_unlisted = 0
    for c, day in one_time.items():
        supplies = [p.supply_days * bought[p][c][day] for p in products if c in bought[p]]
        if not supplies:
            one_time_unlisted += 1
        elif day + timedelta(days=max(supplies)) > as_of:
            not_run_out += 1

    return Audit(
        as_of=as_of, first_order=min(o.day for o in orders),
        currency=next(iter(currencies), "USD"), products=results,
        customers=len(active), one_time=len(one_time),
        aov=sum(o.subtotal for o in recent) / len(recent),
        median_late=median(late) if late else None,
        not_run_out=not_run_out, one_time_unlisted=one_time_unlisted,
        unlisted=unlisted, skipped=+skipped)


# --- The report -------------------------------------------------------------

def percent(part, whole):
    return f"{part / whole:.0%}" if whole else "n/a"


def days_text(n):
    n = int(n + 0.5)
    return f"{n} day" if n == 1 else f"{n} days"


def money(amount, currency, figures=None):
    """Exact to the cent, or rounded to some significant figures for estimates."""
    if figures:
        digits = len(str(int(amount)))
        amount = round(amount, min(0, figures - digits))
        text = f"{amount:,.0f}"
    else:
        text = f"{amount:,.2f}".removesuffix(".00")
    return SYMBOLS.get(currency, currency + " ") + text


def lateness_text(late):
    if late is None:
        return "No one has reordered a listed product yet, so there is no typical gap to show."
    if abs(late) < 1:
        return "Customers who do reorder typically do it right around the day their product runs out."
    side = "past" if late > 0 else "before"
    return f"Customers who do reorder typically do it about {days_text(abs(late))} {side} the day their product runs out."


def render(a, store):
    winback = max(1, round(a.winback_orders))
    orders_text = f"{winback:,} order" + ("" if winback == 1 else "s")
    lines = [
        f"# Reorder audit: {store}", "",
        f"**The short version:** {percent(a.one_time, a.customers)} of your customers in the last 12 months "
        f"have bought only once. {lateness_text(a.median_late)} A reminder timed before run-out, plus a "
        "subscribe-and-save option, could bring back about "
        f"{money(a.money_at_stake, a.currency, 2)} a year in orders you’re missing now, assuming it wins back "
        "1 in 10 one-time buyers.", "",
        "| Product | Supply per unit | Customers (12 months) | Bought again | Typical gap between orders | Best reminder day |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for p in a.products:
        gap = "n/a" if p.median_gap is None else days_text(p.median_gap)
        name = p.name.replace("|", "\\|")
        lines.append(f"| {name} | {p.supply_days} days | {p.customers:,} | {percent(p.repeaters, p.customers)} "
                     f"| {gap} | Day {reminder_day(p.supply_days)} |")

    top = max(a.products, key=lambda p: p.customers)
    count = len(a.products)
    which = top.name if count == 1 else {2: "both products", 3: "all three products"}.get(count, f"all {count} products")
    first = "" if count == 1 else " first"
    why = "" if count == 1 else f"it has the most buyers, and one unit lasts {top.supply_days} days. "
    start = f"start with 10% off and a {top.supply_days}-day delivery interval."
    lines += [
        "",
        f"**Money at stake:** {a.one_time:,} of {a.customers:,} customers bought once. If run-out reminders bring "
        f"back 1 in 10 of them for one more order at your {money(a.aov, a.currency)} average, that’s about "
        f"{orders_text}, or {money(a.money_at_stake, a.currency, 3)} a year. "
        "The 1 in 10 is an assumption to test, not a promise.", "",
        "**Three fixes, in order:**", "",
        f"1. **Run-out reminders for {which}:** one email on the day shown above, a second 5 days later, "
        "both skipped for anyone who already reordered.",
        f"2. **Subscribe and save on {top.name}{first}:** {why}{start if not why else start.capitalize()}",
        f"3. **Cancel saves and payment recovery:** offer a skip or a {round(top.supply_days * 1.5)}-day interval "
        "before a cancel goes through, and retry failed cards before the subscription ends.", "",
        "**What I’d check once I can see your store:** how many emails you can legally send to (your subscriber "
        "list), whether any subscriptions already fail on payment, and which product pages get the most repeat "
        "visits.", "",
        "**How I counted:**", "",
        f"- The 12 months end on {a.as_of}. “Bought again” means the same product on a later day; “bought once” "
        "means one purchase of anything.",
        "- Average order value is after discounts, before shipping and tax.",
        "- Reminder days are for one unit. Someone who buys two needs the reminder later.",
    ]
    if a.first_order > a.as_of - timedelta(days=WINDOW_DAYS - 31):
        lines.append(f"- The order export only goes back to {a.first_order}, so these numbers cover less than 12 months.")
    if a.not_run_out:
        lines.append(f"- {a.not_run_out:,} of the {a.one_time:,} one-time buyers bought so recently that their "
                     "product shouldn’t have run out yet. Some of them may still reorder on their own.")
    if a.one_time_unlisted:
        lines.append(f"- {a.one_time_unlisted:,} of the {a.one_time:,} one-time buyers bought only products that "
                     "aren’t in the table, so a run-out reminder wouldn’t reach them as things stand.")
    if a.skipped:
        lines.append("- Left out: " + ", ".join(f"{n:,} {reason}" for reason, n in sorted(a.skipped.items())) + " orders.")
    return "\n".join(lines) + "\n"


def warnings(a):
    """Things for the person running the audit to check before sending it."""
    for p in a.products:
        if not p.customers:
            yield (f"No one bought \"{p.name}\". Check that its name or `match` value is exactly the "
                   "\"Lineitem name\" or SKU in the export.")
        elif p.repeaters < FEW_REPEATERS:
            yield f"\"{p.name}\" has only {p.repeaters} repeat customers, so its typical gap is shaky."
        if p.median_gap is not None and p.median_gap <= reminder_day(p.supply_days):
            yield (f"\"{p.name}\" is typically reordered by day {days_text(p.median_gap).split()[0]}, before the "
                   f"day {reminder_day(p.supply_days)} reminder. Check its supply days against the label.")
    if a.unlisted:
        yield "These products are in the export but not in your supply file (orders in the last 12 months):"
        for name, n in a.unlisted.most_common(20):
            yield f"    {n:>6,}  {name}"
        if len(a.unlisted) > 20:
            yield f"    ...and {len(a.unlisted) - 20} more"


def main():
    parser = argparse.ArgumentParser(description="Turn a Shopify orders export into a reorder audit.")
    parser.add_argument("orders", help="Shopify orders CSV export, unedited")
    parser.add_argument("supply", help="CSV with product, supply_days and an optional match column")
    parser.add_argument("--store", required=True, help="store name for the report title")
    parser.add_argument("--as-of", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="last day of the 12 months (default: the newest order's date)")
    parser.add_argument("-o", "--output", help="report file (default: print it)")
    args = parser.parse_args()
    try:
        result = audit(load_orders(args.orders), load_supply(args.supply), args.as_of)
        report = render(result, args.store)
        if args.output:
            Path(args.output).write_text(report, encoding="utf-8")
        else:
            print(report, end="")
    except (AuditError, OSError) as e:
        sys.exit(f"Error: {e}")
    for w in warnings(result):
        print(w if w.startswith(" ") else f"Check: {w}", file=sys.stderr)


if __name__ == "__main__":
    main()
