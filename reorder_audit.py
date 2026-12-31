#!/usr/bin/env python3
"""Reorder audit for pet food stores: a Shopify orders export + bag labels -> a Markdown report.

    python3 reorder_audit.py orders_export.csv bag_labels.csv --store "Store name" -o report.md

How long a bag lasts depends on the pet, and orders don't say how big the pet is. So the label
gives the days for each pet size, and the store's own reorders show which size fits its buyers.
"""
import argparse
import csv
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import log
from pathlib import Path
from statistics import median, quantiles
from typing import Optional

WINDOW_DAYS = 365
WINBACK_RATE = 0.10    # an assumption, labeled as one in the report ("1 in 10")
ENOUGH_REORDERS = 10   # below this, reminder days come from the label alone
SHORTEST_TO_SUBSCRIBE = 14  # days; trial bags aren't what to put on subscription
SIZES = ("small", "medium", "large")

LABEL_COLUMNS = ["product", "bag", *SIZES]
ORDER_COLUMNS = ["Name", "Email", "Financial Status", "Subtotal", "Created at",
                 "Lineitem quantity", "Lineitem name"]
NOT_PURCHASES = {"refunded", "voided", "expired"}
SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€"}
GRAMS = {"g": 1, "gram": 1, "kg": 1000, "oz": 28.3495, "ounce": 28.3495, "lb": 453.592, "pound": 453.592}
FRACTIONS = {"¼": " 1/4", "½": " 1/2", "¾": " 3/4", "⅓": " 1/3", "⅔": " 2/3", "⅛": " 1/8"}


class AuditError(Exception):
    """A problem with the input that the person running the script can fix."""


@dataclass(frozen=True)
class Product:
    name: str
    food: str     # rows with the same food are sizes or flavors of it
    supply: dict = field(hash=False)  # pet size -> days one unit lasts, from the label
    keys: tuple   # normalized line item names or SKUs


@dataclass
class Order:
    name: str
    day: date
    customer: str = ""
    status: str = ""
    cancelled: bool = False
    renewal: bool = False  # placed by a subscription, not by the customer
    consent: Optional[bool] = None  # agreed to marketing email; None: the export doesn't say
    subtotal: Optional[float] = None
    currency: str = ""
    items: list = field(default_factory=list)  # (line item name, SKU, quantity)


@dataclass
class ProductResult:
    product: Product
    customers: int
    repeaters: int
    median_gap: Optional[float]  # days per unit
    paces: list        # days per unit, one for each usable reorder
    size: str          # the pet size whose label days fit this product's buyers best
    run_out: int       # days until a typical buyer runs out
    from_orders: bool  # False: too few reorders, so size and run_out are the label's


@dataclass
class Audit:
    """Customers here are food customers: people who bought a product in the label file."""
    as_of: date
    first_order: date
    currency: str
    products: list
    customers: int
    one_time: int
    aov: float
    renewal_share: float = 0
    not_run_out: int = 0      # one-time buyers who should still have food left
    emailable: Optional[int] = None  # of those who have run out, how many agreed to marketing email
    other_customers: int = 0  # bought only things that aren't in the label file
    unlisted: Counter = field(default_factory=Counter)  # line item name -> orders in window
    skipped: Counter = field(default_factory=Counter)   # reason -> orders in window

    @property
    def run_out(self):
        """One-time buyers whose food should be gone: the ones a reminder could win back."""
        return self.one_time - self.not_run_out

    @property
    def winback_orders(self):
        return self.run_out * WINBACK_RATE

    @property
    def money_at_stake(self):
        return self.winback_orders * self.aov

    @property
    def money_if_emailable(self):
        return self.emailable * WINBACK_RATE * self.aov

    @property
    def money_all_one_time(self):
        return self.one_time * WINBACK_RATE * self.aov


def reminder_day(supply_days):
    """Remind with 20% of the supply left, but never more than 10 days ahead."""
    return supply_days - min(10, max(1, round(supply_days * 0.2)))


# --- Reading the bag labels -------------------------------------------------

def normalize(text):
    return " ".join((text or "").lower().split())


def read_rows(path, required):
    csv.field_size_limit(10 ** 9)  # order notes can be long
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
        raise AuditError(f"{path} isn't a UTF-8 file. In Excel, save it as \"CSV UTF-8\".") from None
    except csv.Error as e:
        raise AuditError(f"{path} isn't a readable CSV file: {e}") from None


def parse_amount(text):
    """"25 lb", "12 x 5.5 oz", "1 1/2 cups", "2½ cups", "24 cans" -> (number, unit). Weights become grams."""
    clean = normalize(text)
    for symbol, fraction in FRACTIONS.items():
        clean = clean.replace(symbol, fraction)
    match = re.fullmatch(r"(?:(\d+) ?[x×] ?)?"
                         r"(?:(\d+)[ -])?(\d+)/([1-9]\d*) ?([a-z]+)\.?", clean.strip())
    if match:
        packs, whole, top, bottom, unit = match.groups()
        amount = int(whole or 0) + int(top) / int(bottom)
    else:
        match = re.fullmatch(r"(?:(\d+) ?[x×] ?)?(\d+|\d*\.\d+) ?([a-z]+)\.?", clean.strip())
        if not match:
            raise ValueError(text)
        packs, amount, unit = match.groups()
        amount = float(amount)
    amount *= int(packs or 1)
    if not amount:
        raise ValueError(text)
    if unit not in GRAMS:
        unit = re.sub(r"(?<=ch|sh)es$|s$", "", unit)
    return (amount * GRAMS[unit], "g") if unit in GRAMS else (amount, unit)


def cup_grams(row):
    """Every US label prints both kcal/kg and kcal/cup; together they give the weight of a cup."""
    try:
        per_kg, per_cup = (float((row.get(c) or "").replace(",", "")) for c in ("kcal_per_kg", "kcal_per_cup"))
    except ValueError:
        raise AuditError("feeding in cups needs kcal_per_kg and kcal_per_cup from the label") from None
    if not 0 < per_cup < per_kg:
        raise AuditError("kcal_per_kg and kcal_per_cup look swapped")
    return per_cup / per_kg * 1000


def days_per_unit(row, size):
    """Whole days one unit lasts a pet of this size, rounded down."""
    def read(column):
        try:
            return parse_amount(row[column])
        except ValueError:
            raise AuditError(f"can't read {column} \"{(row[column] or '').strip()}\". Write one amount with its "
                             "unit, such as 25 lb, 1 1/2 cups or 200 g") from None

    amount, unit = read(size)
    if unit == "day":
        days = int(amount)
    else:
        bag, bag_unit = read("bag")
        if unit == "cup" and bag_unit == "g":
            amount, unit = amount * cup_grams(row), "g"
        if unit != bag_unit:
            raise AuditError(f"can't compare the bag ({row['bag'].strip()}) with the daily amount ({row[size].strip()})")
        days = int(bag / amount + 1e-9)
    if days < 2:
        raise AuditError(f"one unit lasts a {size} pet less than 2 days. Leave {size} blank if those pets wouldn't buy it")
    if days > 400:
        raise AuditError(f"one unit would last a {size} pet {days} days. Check the units")
    return days


def load_labels(path):
    products, seen = [], set()
    for line, row in read_rows(path, LABEL_COLUMNS):
        if not any(v and v.strip() for k, v in row.items() if k):
            continue
        try:
            if None in row:
                raise AuditError("too many columns. Put quotes around anything that contains a comma")
            name = (row["product"] or "").strip()
            if not name:
                raise AuditError("needs a product name")
            supply = {size: days_per_unit(row, size) for size in SIZES if (row[size] or "").strip()}
            if not supply:
                raise AuditError("needs a daily amount for at least one of small, medium or large")
            if list(supply.values()) != sorted(supply.values(), reverse=True):
                raise AuditError("the label days say a bigger pet eats less. Check small, medium and large")
            keys = tuple(dict.fromkeys(normalize(k) for k in (row.get("match") or "").split("|") if k.strip()))
            keys = keys or (normalize(name),)
            for key in keys:
                if key in seen:
                    raise AuditError(f"\"{key}\" is listed more than one time")
                seen.add(key)
        except AuditError as e:
            raise AuditError(f"{path} line {line}: {e}") from None
        products.append(Product(name, normalize(row.get("food")) or normalize(name), supply, keys))
    if not products:
        raise AuditError(f"{path} has no products in it")
    return products


# --- Reading the orders -----------------------------------------------------

def customer_key(row):
    email = normalize(row["Email"])
    if email:
        return email
    return "".join(c for c in row.get("Phone") or "" if c.isdigit())


def is_renewal(row):
    """Subscription apps tag their orders (Recharge: "Subscription Recurring Order"), and Shopify's own
    subscriptions show in Source. A first subscription order was still the customer's own choice."""
    tags = normalize(row.get("Tags"))
    return "subscription" in tags + normalize(row.get("Source")) and "first order" not in tags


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
        if order.consent is None and (row.get("Accepts Marketing") or "").strip():
            order.consent = normalize(row["Accepts Marketing"]) in ("yes", "true")
        order.status = order.status or normalize(row["Financial Status"])
        order.currency = order.currency or (row.get("Currency") or "").strip()
        order.cancelled = order.cancelled or bool((row.get("Cancelled at") or "").strip())
        order.renewal = order.renewal or is_renewal(row)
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
        return "for $0"
    if not order.customer:
        return "without an email or phone"
    return None


def typical_buyer(supply, paces):
    """(pet size, days until run-out, whether the orders were enough to tell).

    With enough reorders, take the pet size whose label days are closest to the store's real pace, and
    the earlier of the two: reordering late doesn't make a bag last longer, and reordering early means
    it ran out sooner than the label says."""
    if len(paces) >= ENOUGH_REORDERS:
        pace = median(paces)
        size = min(supply, key=lambda s: abs(log(supply[s] / pace)))
        return size, max(2, min(supply[size], int(pace))), True
    size = "medium" if "medium" in supply else min(supply, key=supply.get)
    return size, supply[size], False


def measure(product, histories, renewals, window_start):
    """One product's row. histories: customer -> day -> units of each product of the same food."""
    customers = repeaters = 0
    paces = []
    for customer, history in histories.items():
        days = sorted(history)
        bought = [d for d in days if product in history[d]]
        if not bought or bought[-1] <= window_start:
            continue
        customers += 1
        repeaters += days[-1] > bought[0]
        for day, following in zip(days, days[1:]):
            # A renewal's date was set by the subscription, so it says nothing about how fast food goes.
            if product not in history[day] or following <= window_start or (customer, following) in renewals:
                continue
            if len(history[day]) == 1:  # with two sizes bought together, the gap can't be split between them
                paces.append((following - day).days / history[day][product])
    return ProductResult(product, customers, repeaters, median(paces) if paces else None, paces,
                         *typical_buyer(product.supply, paces))


def audit(orders, products, as_of=None):
    """Customers are people who bought food in the 365 days up to as_of. Whether they came back looks at
    the whole export, so a customer whose first order was 13 months ago is not mistaken for a one-time
    buyer. Orders on the same day are one purchase."""
    as_of = as_of or max(o.day for o in orders)
    window_start = as_of - timedelta(days=WINDOW_DAYS)  # exclusive
    orders = [o for o in orders if o.day <= as_of]

    by_key = {key: p for p in products for key in p.keys}
    skipped, unlisted = Counter(), Counter()
    visits = defaultdict(set)  # customer -> days they bought anything
    foods = {p.food: defaultdict(lambda: defaultdict(Counter)) for p in products}  # food -> customer -> day -> units
    renewals = set()     # (customer, day)
    food_orders = []     # in the window
    food_customers, all_customers = set(), set()

    for o in orders:
        in_window = o.day > window_start
        reason = skip_reason(o)
        if reason:
            skipped[reason] += in_window
            continue
        visits[o.customer].add(o.day)
        if o.renewal:
            renewals.add((o.customer, o.day))
        others, has_food = set(), False
        for item, sku, quantity in o.items:
            product = by_key.get(normalize(item)) or by_key.get(sku)
            if product:
                has_food = True
                foods[product.food][o.customer][o.day][product] += quantity
            else:
                others.add(item)
        if in_window:
            unlisted.update(others)
            all_customers.add(o.customer)
            if has_food:
                food_orders.append(o)
                food_customers.add(o.customer)

    if not food_orders:
        raise AuditError(f"No one bought a product from your label file in the 12 months up to {as_of}. Check that "
                         "its names (or match values) are exactly the export's \"Lineitem name\" or SKU")
    currencies = {o.currency for o in food_orders if o.currency}
    if len(currencies) > 1:
        raise AuditError(f"Orders use more than one currency ({', '.join(sorted(currencies))}), "
                         "so an average order value would be wrong")

    results = [measure(p, foods[p.food], renewals, window_start) for p in products]

    one_time = {c for c in food_customers if len(visits[c]) == 1}
    supplied_until = defaultdict(lambda: date.min)
    for r in results:
        for customer, history in foods[r.product.food].items():
            for day, units in history.items():
                until = day + timedelta(days=r.run_out * units[r.product])
                supplied_until[customer] = max(supplied_until[customer], until)

    # A one-time buyer can have several orders on their one day; every one has to say yes.
    run_out = {c for c in one_time if supplied_until[c] <= as_of}
    emailable = None
    if any(o.consent is not None for o in food_orders):
        refused = {o.customer for o in food_orders if not o.consent}
        emailable = sum("@" in c for c in run_out - refused)

    return Audit(
        as_of=as_of, first_order=min(o.day for o in orders), currency=next(iter(currencies), "USD"),
        products=results, customers=len(food_customers), one_time=len(one_time),
        aov=sum(o.subtotal for o in food_orders) / len(food_orders),
        renewal_share=sum(o.renewal for o in food_orders) / len(food_orders),
        not_run_out=len(one_time - run_out), emailable=emailable,
        other_customers=len(all_customers - food_customers), unlisted=unlisted, skipped=+skipped)


# --- The report -------------------------------------------------------------

def percent(part, whole):
    return f"{part / whole:.0%}" if whole else "n/a"


def count(n, noun):
    return f"{n:,} {noun}" + ("" if n == 1 else "s")


def whole(n):
    return int(n + 0.5)


def money(amount, currency, figures=None):
    """Exact to the cent, or rounded to some significant figures for estimates of $100 or more."""
    if figures and amount >= 100:
        digits = len(str(int(amount)))
        text = f"{round(amount, min(0, figures - digits)):,.0f}"
    else:
        text = f"{amount:,.2f}".removesuffix(".00")
    return SYMBOLS.get(currency, currency + " ") + text


def cell(text):
    return text.replace("|", "\\|")


def pace_text(r):
    """What the lead product's repeat buyers show about pets eating at different speeds."""
    name = r.product.name
    if r.from_orders and len(r.paces) > 1:
        early, _, late = quantiles(r.paces, n=4, method="inclusive")
        if late >= early * 1.25:
            return (f"Pets eat at different speeds: a quarter of reorders of {name} come within {whole(early)} "
                    f"days per bag, and another quarter take {whole(late)} or more, so one reminder date can’t suit "
                    "every pet.")
    if r.median_gap is None:
        return f"No reorder of {name} shows how long one unit lasts yet, so there is no typical gap to show."
    return f"Repeat buyers of {name} typically come back after {count(whole(r.median_gap), 'day')} per unit."


def days_by_size(r):
    """Label days, except where the orders show this product's typical buyer runs out sooner."""
    return {**r.product.supply, r.size: r.run_out}


def delivery_text(r):
    """The whole week nearest to the supply. Always rounding down piles up bags: 33 days would become 28."""
    weeks = [(max(1, whole(days / 7)), size) for size, days in reversed(list(days_by_size(r).items()))]
    if len(weeks) == 1:
        return count(weeks[0][0], "week")
    parts = [f"{count(n, 'week')} for a {size} pet" for n, size in weeks]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def render(a, store):
    lead = max(a.products, key=lambda r: (r.run_out >= SHORTEST_TO_SUBSCRIBE, r.customers))
    by_size = any(len(r.product.supply) > 1 for r in a.products)
    n = len(a.products)
    which = {1: lead.product.name, 2: "both products", 3: "all three products", 4: "all four products"}.get(
        n, f"all {n} products")

    opening = f"{percent(a.one_time, a.customers)} of your food customers in the last 12 months have bought only once."
    if a.run_out:
        payoff = (" Reminders timed to when the bag runs out, plus a subscribe-and-save option, could bring back about "
                  f"{money(a.money_at_stake, a.currency, 2)} a year in orders you’re missing now, assuming they win "
                  "back 1 in 10 one-time buyers whose food has run out.")
        orders = whole(a.winback_orders)
        orders_text = f"about {count(orders, 'order')}" if a.winback_orders >= 1 else "less than 1 order"
        stake = (f"{a.one_time:,} of {count(a.customers, 'food customer')} bought once, and {a.run_out:,} of those "
                 "should have run out of food by now. If run-out reminders bring "
                 f"back 1 in 10 of those {a.run_out:,} for one more order at your {money(a.aov, a.currency)} average, that’s "
                 f"{orders_text}, or {money(a.money_at_stake, a.currency, 3)} a year. "
                 "The 1 in 10 is an assumption to test, not a promise.")
        if a.emailable is not None:
            stake += (f" {a.emailable:,} of the {a.run_out:,} agreed to marketing email."
                      + (f" Counting only them, it’s {money(a.money_if_emailable, a.currency, 3)} a year."
                         if a.emailable else ""))
    elif a.one_time:
        payoff = ""
        stake = (f"{a.one_time:,} of {count(a.customers, 'food customer')} bought once, but none of them should have "
                 "run out of food yet, so there is nothing to win back so far.")
    else:
        opening, payoff = "All of your food customers in the last 12 months have bought more than once.", ""
        stake = "no one-time buyers in the last 12 months, so there is nothing to win back here."

    lines = [
        f"# Reorder audit: {store}", "",
        f"**The short version:** {opening} {pace_text(lead)}{payoff}", "",
        "| Product | Supply per unit | Customers (12 months) | Bought again | Typical gap per unit | Best reminder day |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in a.products:
        supply = f"{r.product.supply[r.size]} days" + (f" ({r.size} pet)" if len(r.product.supply) > 1 else "")
        if by_size and len(r.product.supply) == 1 and r.size != "medium":
            supply += f" ({r.size} pet)"
        gap = "n/a" if r.median_gap is None else count(whole(r.median_gap), "day")
        lines.append(f"| {cell(r.product.name)} | {supply} | {r.customers:,} | {percent(r.repeaters, r.customers)} "
                     f"| {gap} | Day {reminder_day(r.run_out)} |")

    already = (f"{a.renewal_share:.0%} of your food orders are already subscription renewals, so build on that. "
               if a.renewal_share else "")
    lines += [
        "",
        f"**Money at stake:** {stake}", "",
        "**Three fixes, in order:**", "",
        f"1. **Run-out reminders for {which}:** one email on the day shown above, a second 5 days later, "
        "both skipped for anyone who already reordered. "
        + ("Ask for the pet’s weight at signup or checkout, and use the by-size days below once you know it. "
           if by_size else "")
        + "After someone’s second order, time it to their own gap.",
        f"2. **Subscribe and save on {lead.product.name}{' first' if n > 1 else ''}:** {already}Offer delivery every "
        f"{delivery_text(lead)}, with the option to skip one, starting with 10% off.",
        "3. **Cancel saves and payment recovery:** offer a skip, a longer gap between deliveries or a smaller bag "
        "before a cancel goes through, and retry failed cards before the subscription ends.", "",
    ]
    if by_size:
        lines += ["**Reminder day by pet size:**", "",
                  "| Product | Small pet | Medium pet | Large pet |", "| --- | --- | --- | --- |"]
        for r in a.products:
            days = days_by_size(r)
            cells = [f"Day {reminder_day(days[s])}" if s in days else "–" for s in SIZES]
            lines.append(f"| {cell(r.product.name)} | {' | '.join(cells)} |")
        lines.append("")

    lines += [
        "**What I’d check once I can see your store:** how many emails you can legally send to (your subscriber "
        "list), whether you already collect each pet’s weight, whether any subscriptions already fail on payment, "
        "and which product pages get the most repeat visits.", "",
        "**How I counted:**", "",
        f"- The 12 months end on {a.as_of}. “Bought again” means a later order of the same food in any size or "
        "flavor. “Bought once” means one purchase of anything.",
        "- Supply comes from the feeding guide on the label. Your orders don’t show how big each pet is, so the "
        "size shown is the one that best fits how fast your customers reorder.",
        "- The typical gap is the days until the next order divided by the units bought, so two bags that last 80 "
        "days count as 40.",
        "- Reminder days count from the order date and are for one unit. Someone who buys two needs the reminder later.",
        "- Average order value covers orders with food in them, after discounts, before shipping and tax.",
    ]
    unsure = [r.product.name for r in a.products if not r.from_orders]
    if unsure:
        lines.append(f"- Too few reorders to tell the pet size, so these days come from the label alone: {', '.join(unsure)}.")
    if a.renewal_share:
        lines.append("- Subscription renewals count as buying again, but not toward the typical gap, because the "
                     "subscription sets their date.")
    if a.first_order > a.as_of - timedelta(days=WINDOW_DAYS - 31):
        lines.append(f"- The order export only goes back to {a.first_order}, so these numbers cover less than 12 months.")
    if a.not_run_out:
        lines.append(f"- {a.not_run_out:,} of the {a.one_time:,} one-time buyers bought so recently that their food "
                     "shouldn’t have run out yet. Some of them may still reorder on their own. Counting them too would "
                     f"make the money at stake {money(a.money_all_one_time, a.currency, 3)}.")
    if a.other_customers:
        verb = "isn’t" if a.other_customers == 1 else "aren’t"
        lines.append(f"- {count(a.other_customers, 'customer')} who didn’t buy any of these products {verb} counted.")
    if a.skipped:
        lines.append("- Left out: " + "; ".join(f"{count(k, 'order')} {why}" for why, k in sorted(a.skipped.items())) + ".")
    return "\n".join(lines) + "\n"


def warnings(a):
    """Things for the person running the audit to check before sending it."""
    for r in a.products:
        name, days = r.product.name, r.product.supply.values()
        if not r.customers:
            yield (f"No one bought \"{name}\" in the last 12 months. Check that its name or match value is exactly "
                   "the export's \"Lineitem name\" or SKU.")
        elif not r.from_orders:
            yield f"\"{name}\" has only {len(r.paces)} usable reorders, so its reminder day comes from the label alone."
        elif median(r.paces) < min(days) * 0.75:
            yield (f"\"{name}\" is reordered every {whole(median(r.paces))} days per unit, much faster than the label "
                   f"says ({min(days)} days at the quickest). Check the label numbers; homes with several pets also do this.")
        elif median(r.paces) > max(days) * 1.5:
            yield (f"\"{name}\" is reordered every {whole(median(r.paces))} days per unit, much slower than the label "
                   f"says ({max(days)} days at the longest). Check the label numbers; mixing in other food also does this.")
    if a.emailable is None:
        yield ("The export has no Accepts Marketing values, so the report can't say how many one-time buyers agreed "
               "to marketing email.")
    if a.unlisted:
        yield "These are in the export but not in your label file. Add any that are food (orders in the last 12 months):"
        for name, n in a.unlisted.most_common(20):
            yield f"    {n:>6,}  {name}"
        if len(a.unlisted) > 20:
            yield f"    ...and {len(a.unlisted) - 20} more"


def main():
    parser = argparse.ArgumentParser(description="Turn a pet food store's Shopify orders export into a reorder audit.")
    parser.add_argument("orders", help="Shopify orders CSV export, unedited")
    parser.add_argument("labels", help="CSV of what each bag's label says; see the README")
    parser.add_argument("--store", required=True, help="store name for the report title")
    parser.add_argument("--as-of", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="last day of the 12 months (default: the newest order's date)")
    parser.add_argument("-o", "--output", help="report file (default: print it)")
    args = parser.parse_args()
    try:
        result = audit(load_orders(args.orders), load_labels(args.labels), args.as_of)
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
