"""Writes orders_export.csv: made-up orders in Shopify's export format. Every customer is invented."""
import csv
import random
from datetime import datetime, timedelta
from pathlib import Path

COLUMNS = """Name,Email,Financial Status,Paid at,Fulfillment Status,Fulfilled at,Accepts Marketing,Currency,Subtotal,Shipping,Taxes,Total,Discount Code,Discount Amount,Shipping Method,Created at,Lineitem quantity,Lineitem name,Lineitem price,Lineitem compare at price,Lineitem sku,Lineitem requires shipping,Lineitem taxable,Lineitem fulfillment status,Billing Name,Billing Street,Billing Address1,Billing Address2,Billing Company,Billing City,Billing Zip,Billing Province,Billing Country,Billing Phone,Shipping Name,Shipping Street,Shipping Address1,Shipping Address2,Shipping Company,Shipping City,Shipping Zip,Shipping Province,Shipping Country,Shipping Phone,Notes,Note Attributes,Cancelled at,Payment Method,Payment Reference,Refunded Amount,Vendor,Outstanding Balance,Employee,Location,Device ID,Id,Tags,Risk Level,Source,Lineitem discount,Tax 1 Name,Tax 1 Value,Tax 2 Name,Tax 2 Value,Tax 3 Name,Tax 3 Value,Tax 4 Name,Tax 4 Value,Tax 5 Name,Tax 5 Value,Phone,Receipt Number,Duties,Billing Province Name,Shipping Province Name,Payment ID,Payment Terms Name,Next Payment Due At,Payment References""".split(",")

# line item name, SKU, price, customers, chance of each further order, usual gap
PRODUCTS = [
    ("Magnesium - 60 capsules", "MAG-60", 34.00, 320, 0.33, 36),
    ("Vitamin D3 gummies", "D3-GUM", 38.00, 190, 0.28, 71),
    ("Sleep tea - 20 bags", "TEA-20", 18.00, 90, 0.22, 27),
]
SHAKER = ("Shaker bottle", "SHAKER", 12.00)
END = datetime(2026, 12, 27, 18, 0)

rng = random.Random(7)
orders = []
customer = 0
for name, sku, price, buyers, again, gap in PRODUCTS:
    for _ in range(buyers):
        customer += 1
        when = END - timedelta(days=rng.uniform(0, 420))
        while when <= END:
            items = [(name, sku, price, 2 if rng.random() < 0.08 else 1)]
            if rng.random() < 0.06:
                items.append((*SHAKER, 1))
            orders.append((when, f"customer{customer:04d}@example.com", items))
            if rng.random() > again:
                break
            when += timedelta(days=max(5, rng.gauss(gap, gap * 0.2)))

orders.sort()
rows = []
for i, (when, email, items) in enumerate(orders):
    stamp = when.strftime("%Y-%m-%d %H:%M:%S -0500")
    subtotal = sum(p * q for _, _, p, q in items)
    status = rng.choices(["paid", "partially_refunded", "refunded"], [96, 1, 3])[0]
    cancelled = status == "refunded" and rng.random() < 0.5
    order_rows = []
    for n, (name, sku, price, quantity) in enumerate(items):
        row = {"Name": f"#{1001 + i}", "Email": email, "Created at": stamp, "Lineitem quantity": quantity,
               "Lineitem name": name, "Lineitem price": f"{price:.2f}", "Lineitem sku": sku,
               "Lineitem requires shipping": "true", "Lineitem taxable": "true",
               "Lineitem fulfillment status": "fulfilled", "Vendor": "Example Supplement Co.",
               "Lineitem discount": "0.00"}
        if n == 0:  # Shopify fills order-level columns on the first row only
            refund = {"paid": 0, "partially_refunded": 5, "refunded": subtotal + 5}[status]
            row.update({"Financial Status": status, "Paid at": stamp, "Fulfillment Status": "fulfilled",
                        "Fulfilled at": stamp, "Accepts Marketing": rng.choice(["yes", "no"]), "Currency": "USD",
                        "Subtotal": f"{subtotal:.2f}", "Shipping": "5.00", "Taxes": "0.00",
                        "Total": f"{subtotal + 5:.2f}", "Discount Amount": "0.00", "Shipping Method": "Standard",
                        "Cancelled at": stamp if cancelled else "", "Refunded Amount": f"{refund:.2f}",
                        "Outstanding Balance": "0.00", "Id": 5000000001 + i, "Risk Level": "Low", "Source": "web"})
        order_rows.append(row)
    rows.append(order_rows)

with open(Path(__file__).with_name("orders_export.csv"), "w", newline="", encoding="utf-8") as f:
    writer = csv.DictWriter(f, COLUMNS, lineterminator="\n")
    writer.writeheader()
    for order_rows in reversed(rows):  # newest first, as Shopify does
        writer.writerows(order_rows)
