# reorder-audit

Turns a pet food store's Shopify orders export into a one-page reorder audit in Markdown. Needs Python 3.9 or later and nothing else.

```
python3 reorder_audit.py orders_export.csv bag_labels.csv --store "Store name" -o report.md
```

Try it on the made-up sample (its output is in [sample/report.md](sample/report.md)):

```
python3 reorder_audit.py sample/orders_export.csv sample/bag_labels.csv --store "Example Pet Food Co. (made-up data)"
```

## Why pet food needs its own version

The same 25 lb bag lasts a large dog about a month and a medium dog about two, and an order doesn't say which dog it's for. So the script works out the days for each pet size from the label, then uses the store's own reorders to see which size fits its buyers.

## Inputs

**Orders:** in Shopify, Orders → Export → All orders, plain CSV. Use the file as exported; saving it from Excel changes the dates. More than 12 months is better: older orders show who is really a returning customer.

**Bag labels:** a CSV you type in from the bags, one row for each size of bag. Start from [sample/bag_labels.csv](sample/bag_labels.csv).

| Column | What goes in it |
| --- | --- |
| `product` | Name to show in the report. Quote it if it contains a comma. |
| `food` | Optional. Give the same word to every bag size and flavor a pet might eat *instead of* each other, so moving from the trial bag to the 25 lb bag counts as coming back. Use different words for things fed alongside, like toppers. |
| `bag` | Net weight or count: `25 lb`, `2 kg`, `12 x 5.5 oz`, `24 cans`. |
| `small`, `medium`, `large` | Daily amount from the feeding guide for one typical pet of each size, such as a 10, 30 and 70 lb dog: `1 3/4 cups`, `250 g`, `1 can`. Where the guide gives a range, use the middle. If the brand says how long a bag lasts, write that: `30 days`. Leave a size blank if those pets wouldn't buy that bag. For cat food, `medium` alone is enough. |
| `kcal_per_kg`, `kcal_per_cup` | Needed when feeding is in cups. Both are in the label's calorie statement; together they give the weight of a cup, which differs a lot between foods. |
| `match` | Optional. The export's "Lineitem name" values or SKUs that count as this product, separated by `\|`. Put flavors of the same bag size here. Leave blank if `product` is already the exact line item name. |

Each run lists products it found in the export that aren't in your file, so you can start with one row and copy the rest from there. It also warns when a label and the real reorders disagree badly.

## How the numbers are worked out

- **Customers:** people (by email, or phone if there's no email) who bought one of these foods in the 365 days up to the newest order. Change the end date with `--as-of YYYY-MM-DD`. People who only bought toys and the like aren't counted.
- **Bought again:** after buying this product, bought the same `food` on a later day, in any size or flavor. This looks at the whole export. Orders on the same day count as one purchase.
- **Typical gap:** the median days from buying this product to the next purchase of the same `food`, divided by the units bought, so two bags that last 80 days count as 40. Orders that mix two sizes of the same food are left out, because the days can't be split between them. Subscription renewals are left out, because the subscription sets their date. They're recognized by "subscription" in the order's Tags or Source.
- **Supply per unit:** the label's days for the pet size closest to the real pace (days between orders ÷ bags bought). With fewer than 10 usable reorders it assumes a medium pet, and the report says so.
- **Best reminder day:** when 20% of the supply is left, at most 10 days before run-out (30 days → day 24, 60 → day 50, 20 → day 16). If customers reorder sooner than the label suggests, their pace is used instead. Shipping time cancels out: days count from the order date, and the next bag takes about as long to arrive as the last one did.
- **Money at stake:** food customers with only one purchase of anything, whose food should have run out by the end date, × 10% × average order value (Shopify's Subtotal: after discounts, before shipping and tax). The 10% is an assumption, `WINBACK_RATE` in the script; if you change it, change the "1 in 10" wording too. The report also gives the figure for only those who agreed to marketing email, from the export's Accepts Marketing column.
- **Left out:** cancelled, fully refunded, voided and $0 orders, and orders with no email or phone.

The "Three fixes" and "What I'd check" sections are template text with the store's products and days filled in. Read them against the store before sending.

## Tests

```
pip install pytest
python3 -m pytest
```

`sample/test_orders.csv` is a small invented store whose correct numbers were worked out by hand; `test_answer_key` checks every one.

`sample/make_sample.py` regenerates the sample orders. Client CSVs are ignored by git because they hold personal data; reports aren't.
