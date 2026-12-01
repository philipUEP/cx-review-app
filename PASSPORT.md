# Product association (the "product passport")

State as of 2026-12-01. Read-only analysis of the amzmanager replica. Nothing here
writes to AmzManager.

## The model

```
listing_items        one row per Amazon listing: sku, parent_sku, fnSku, upc, status
      | catalog_item_id
      v
catalog_items        one row per ASIN + country: asin, name, Brand, parent_asin, country_id
      | product_id     <-- THE ASSOCIATION
      v
business_products    703 internal products, e.g. SC-B "Seat Cushion Black"
      |
business_parent_products   499 parents, e.g. SC
```

`products` and the `all_products` view are a **mirror**, rebuilt by
`console/models/DataProcessing/Products/ProductsTable.php`:

```php
ci.product_id AS business_product_id
$p->business_product_id = $product['business_product_id'];
$p->save();
```

Writing `products.business_product_id` is therefore pointless: the next sync overwrites it.
The only real write is `catalog_items.product_id`.

`api-v2/modules/ItsProductPassport.php` is a **different** thing: a cron that syncs a
`product_passport` table to and from a Google Sheet, with `listing_backend_parameters_uep`
and `amazon_categories`. Do not confuse it with the association when talking to Ab.

## The backlog

```
catalog items total                          6,950
  associated (ground truth)                  2,394
  unassociated (product_id NULL)             4,556
    with a product name                      4,366
    with a listing SKU                       4,205
    with neither                               183
    whose parent_asin is already known         237
```

`parent_asin` is a dead end for matching: it is populated during association, so the
backlog mostly does not have one yet.

## Matcher results against the 2,394 known pairs

| rule | auto-applied | precision of those |
|---|---|---|
| SKU + title, naive | 1,548 | 83.3% |
| variant-aware | 1,406 | 87.7% |
| strict (sibling and tie rules) | 734 | 92.2% |

Strict matcher over the real backlog of 4,556:

```
would auto-apply      996   (21.9%)
needs a person      2,334   (51.2%)
no candidate        1,226   (26.9%)
```

**Name and SKU alone automate about 22% of the backlog, not 90%.**

## Why it fails

1. **Variant confusion.** `EC-MPTXL` (twin XL) prefix-matches `EC-MP`; `DDS` vs `DDS-1B`;
   `RTU-B` vs `RTU-BS`; `MP-T` vs `MP-TXL`. The family is obvious, the size or colour is not.
2. **Product line confusion.** `PP-K` (Premium) vs `MP-K` (regular). Treating "premium" as
   marketing noise destroys the only signal separating two product lines.
3. **Missing data.** 1,226 backlog items produce no candidate at all: no title, no SKU.

## Data quality problems found

**Five product records whose short names collide once punctuation is stripped**, and some
pairings are different products:

```
SCNB     "Seat Cushion Navy Blue"    and  "Seat Cushion (Black) New Design"
BUTTTSW  "BUTT-TS-W"                 and  "Clear Rear Bidet Toilet Seat"
SCBC     "Back Cushion & Seat Cushion Gel Infused"  and  "SC-BC"
SCBCFRP  "SC&BC&FRP"                 and  "SC-BC-FRP"
RTUBRTUNB "RTU-B-RTU-NB"             and  "RTU-B&RTU-NB"
```

**67 associations contradict their own SKU.** Example: ASIN `B01L135TKK` carries SKU
`RTU-B` but is assigned to `RTU-BS`. Either the association or the SKU is wrong.

Together these cap any matcher at roughly 97% against today's ground truth.

## What would move automation properly

1. **Document the SKU convention**: which suffixes mean size, colour, line and channel.
   This should fix the largest error class.
2. **Use `product_passport` (UPC, backend parameters) as a hard identifier.**
3. **Propose, then confirm.** The machine proposes with a confidence, a person confirms in
   bulk, and every decision becomes labelled data for the next run.

## Open questions for Ab

1. Is there a write endpoint for `catalog_items.product_id`, or does the UI own the column?
2. The SKU suffix convention, or who can document it.
3. Who decides on the five duplicate product records and the 67 SKU contradictions.

## The review page

`/passport` in the review app is where a person confirms these proposals. It shows
the queue (pending, high confidence ≥ 0.90, confirmed, rejected), filters by search /
confidence / status, and offers Agree, Change (a picker over all 703 products), Reject
and bulk confirm. Every decision stamps `decided_by` (the signed-in user) and
`decided_at`. Only `passport_proposals` is written; **nothing on that page touches
AmzManager**.

`/passport.csv` exports the confirmed rows only — `catalog_item_id, asin, sku,
country_id, product_code, product_name, parent_code, decided_by, decided_at` — and is
the file to import once the write path is agreed.

The Change picker reads two mirrors in the app DB, refreshed by `passport_propose.py`
on every run: `passport_products` (703 business products: code, name, parent) and
`passport_countries` (id → code). The app itself never opens a connection to the
source database.

## Scripts

```
passport_propose.py                 writes proposals to passport_proposals in the app DB
/opt/data/scratch/passport_match_eval*.py    the three matchers, scored against ground truth
/opt/data/scratch/passport_errs.py           high-confidence error taxonomy
/opt/data/scratch/passport_conflicts2.py     duplicate records and SKU contradictions
/opt/data/scratch/passport_backlog_split.py  backlog: auto / review / none
```

Run with `/opt/data/venvs/gws/bin/python` after `set -a; . /opt/data/.env; set +a`.
