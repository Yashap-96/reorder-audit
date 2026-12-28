# reorder-audit

Turns a store's Shopify orders export into a one-page reorder audit in Markdown. Needs Python 3.9 or later and nothing else.

```
python3 reorder_audit.py orders_export.csv supply_days.csv --store "Store name" -o report.md
```

Try it on the made-up sample (its output is in [sample/report.md](sample/report.md)):

```
python3 reorder_audit.py sample/orders_export.csv sample/supply_days.csv --store "Example Supplement Co. (made-up data)"
```

## Inputs

**Orders:** in Shopify, Orders → Export → All orders, plain CSV. Use the file as exported; saving it from Excel changes the dates. More than 12 months is better: older orders show who is really a returning customer.

**Supply days:** a CSV you type in from the product labels.

| Column | What goes in it |
| --- | --- |
| `product` | Name to show in the report. Quote it if it contains a comma. |
| `supply_days` | Days one unit lasts, as a whole number. |
| `match` | Optional. The export's "Lineitem name" values or SKUs that count as this product, separated by `\|`. Leave blank if `product` is already the exact line item name. Capital letters don't matter. |

Sizes that last different lengths of time need their own rows. Flavors of the same size can share one through `match`. Each run lists any products it found in the export that aren't in your file, so you can start with one row and copy the rest from there.

## How the numbers are worked out

- **Customers:** people (by email, or phone if there's no email) who bought in the 365 days up to the newest order. Change the end date with `--as-of YYYY-MM-DD`.
- **Bought again:** bought the same product on a later day, looking at the whole export. Orders on the same day count as one purchase.
- **Typical gap:** the median of all gaps between one purchase of the product and the next.
- **Best reminder day:** when 20% of the supply is left, at most 10 days before run-out (30 days → day 24, 60 → day 50, 20 → day 16).
- **Money at stake:** customers with only one purchase of anything × 10% × average order value (Shopify's Subtotal: after discounts, before shipping and tax). The 10% is an assumption, `WINBACK_RATE` in the script; if you change it, change the "1 in 10" wording too.
- **Left out:** cancelled, fully refunded, voided and $0 orders, and orders with no email or phone.

The "Three fixes" and "What I'd check" sections are template text with the store's products and days filled in. Read them against the store before sending; for example, it may already offer subscriptions.

## Tests

```
pip install pytest
python3 -m pytest
```

`sample/make_sample.py` regenerates the sample orders. Client CSVs are ignored by git because they hold personal data; reports aren't.
