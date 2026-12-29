"""Writes orders_export.csv: made-up orders in Shopify's export format. Every customer is invented.

Each made-up pet eats at its own steady pace, so the audit's answers can be checked against the truth.
"""
import csv
import random
from datetime import datetime, timedelta
from pathlib import Path

COLUMNS = """Name,Email,Financial Status,Paid at,Fulfillment Status,Fulfilled at,Accepts Marketing,Currency,Subtotal,Shipping,Taxes,Total,Discount Code,Discount Amount,Shipping Method,Created at,Lineitem quantity,Lineitem name,Lineitem price,Lineitem compare at price,Lineitem sku,Lineitem requires shipping,Lineitem taxable,Lineitem fulfillment status,Billing Name,Billing Street,Billing Address1,Billing Address2,Billing Company,Billing City,Billing Zip,Billing Province,Billing Country,Billing Phone,Shipping Name,Shipping Street,Shipping Address1,Shipping Address2,Shipping Company,Shipping City,Shipping Zip,Shipping Province,Shipping Country,Shipping Phone,Notes,Note Attributes,Cancelled at,Payment Method,Payment Reference,Refunded Amount,Vendor,Outstanding Balance,Employee,Location,Device ID,Id,Tags,Risk Level,Source,Lineitem discount,Tax 1 Name,Tax 1 Value,Tax 2 Name,Tax 2 Value,Tax 3 Name,Tax 3 Value,Tax 4 Name,Tax 4 Value,Tax 5 Name,Tax 5 Value,Phone,Receipt Number,Duties,Billing Province Name,Shipping Province Name,Payment ID,Payment Terms Name,Next Payment Due At,Payment References""".split(",")

# product -> SKU, price, days one bag lasts each kind of pet
BAGS = {
    "Adult {} Recipe - 25 lb": ("DOG-{}-25", 72.00, {"medium dog": 61, "large dog": 33}),
    "Adult {} Recipe - 5 lb": ("DOG-{}-5", 21.00, {"small dog": 28}),
    "Trial bag - 1 lb": ("TRIAL-1", 6.00, {"small dog": 5, "medium dog": 2}),
    "Indoor Cat Recipe - 6 lb": ("CAT-6", 29.00, {"cat": 50}),
}
FULL, SMALL, TRIAL, CAT = BAGS
TOY = ("Rope toy", "TOY-ROPE", 9.00)
END = datetime(2026, 12, 27, 18, 0)
CUSTOMERS = 6900  # about $40,000 a month in sales


def make_orders(rng):
    """-> [(when, email, [(name, SKU, price, quantity)], tags)] and each customer's true days per bag."""
    orders, truth = [], {}
    kinds = rng.choices(["small dog", "medium dog", "large dog", "cat", "toy only"], [150, 110, 190, 120, 50], k=CUSTOMERS)
    for number, kind in enumerate(kinds, 1):
        email = f"customer{number:04d}@example.com"
        when = END - timedelta(days=rng.uniform(0, 420))
        if kind == "toy only":
            orders.append((when, email, [(*TOY, 1)], ""))
            continue
        bag = {"small dog": SMALL, "cat": CAT}.get(kind, FULL)
        appetite = rng.gauss(1, 0.1)  # this pet's own pace against the label
        truth[email] = (bag, BAGS[bag][2][kind] * appetite)
        flavor = rng.choice(["Chicken", "Salmon"])
        buying = TRIAL if kind in BAGS[TRIAL][2] and rng.random() < 0.3 else bag
        subscribed, first = False, True
        while when <= END:
            sku, price, lasts = BAGS[buying]
            quantity = 2 if buying == bag and rng.random() < 0.08 else 1
            items = [(buying.format(flavor), sku.format(flavor[:3].upper()), price, quantity)]
            if rng.random() < 0.06:
                items.append((*TOY, 1))
            orders.append((when, email, items, "Subscription, Subscription Recurring Order" if subscribed else ""))
            if not subscribed and rng.random() > (0.32 if first else 0.7):
                break
            if subscribed and rng.random() < 0.1:
                break
            days = lasts[kind] * appetite * quantity
            subscribed = subscribed or (not first and rng.random() < 0.1)
            when += timedelta(days=days // 7 * 7 if subscribed else max(1, days + rng.gauss(3, 4)))
            if rng.random() < 0.2:
                flavor = "Salmon" if flavor == "Chicken" else "Chicken"
            buying, first = bag, False
    return sorted(orders), truth


def write(orders, path, rng):
    blocks = []
    for i, (when, email, items, tags) in enumerate(orders):
        stamp = when.strftime("%Y-%m-%d %H:%M:%S -0500")
        subtotal = sum(price * quantity for _, _, price, quantity in items)
        status = rng.choices(["paid", "partially_refunded", "refunded"], [96, 1, 3])[0]
        cancelled = status == "refunded" and rng.random() < 0.5
        block = []
        for n, (name, sku, price, quantity) in enumerate(items):
            row = {"Name": f"#{1001 + i}", "Email": email, "Created at": stamp, "Lineitem quantity": quantity,
                   "Lineitem name": name, "Lineitem price": f"{price:.2f}", "Lineitem sku": sku,
                   "Lineitem requires shipping": "true", "Lineitem taxable": "true",
                   "Lineitem fulfillment status": "fulfilled", "Vendor": "Example Pet Food Co.",
                   "Lineitem discount": "0.00"}
            if n == 0:  # Shopify fills order-level columns on the first row only
                refund = {"paid": 0, "partially_refunded": 5, "refunded": subtotal + 5}[status]
                row.update({"Financial Status": status, "Paid at": stamp, "Fulfillment Status": "fulfilled",
                            "Fulfilled at": stamp, "Accepts Marketing": rng.choice(["yes", "no"]), "Currency": "USD",
                            "Subtotal": f"{subtotal:.2f}", "Shipping": "5.00", "Taxes": "0.00",
                            "Total": f"{subtotal + 5:.2f}", "Discount Amount": "0.00", "Shipping Method": "Standard",
                            "Cancelled at": stamp if cancelled else "", "Refunded Amount": f"{refund:.2f}",
                            "Outstanding Balance": "0.00", "Id": 5000000001 + i, "Tags": tags, "Risk Level": "Low",
                            "Source": "web"})
            block.append(row)
        blocks.append(block)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, COLUMNS, lineterminator="\n")
        writer.writeheader()
        for block in reversed(blocks):  # newest first, as Shopify does
            writer.writerows(block)


if __name__ == "__main__":
    rng = random.Random(7)
    write(make_orders(rng)[0], Path(__file__).with_name("orders_export.csv"), rng)
