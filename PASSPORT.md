# Product association (the "product passport")

State as of 2026-12-15. Read-only analysis of the amzmanager replica plus proposals in
the app database. Nothing here writes to AmzManager.

## The model

```
listing_items        one row per Amazon listing: sku, parent_sku, fnSku, upc, status
      | catalog_item_id
      v
catalog_items        one row per ASIN + country: asin, name, Brand, parent_asin, country_id
      | product_id     <-- THE ASSOCIATION
      v
business_products    703 internal products, e.g. SC-B "Seat Cushion Black"
      | parent_product_id
business_parent_products   499 parents, e.g. SC  (brand_id -> business_brands)
```

`products` and the `all_products` view are a **mirror**, rebuilt by
`console/models/DataProcessing/Products/ProductsTable.php`:

```php
ci.product_id AS business_product_id
$p->business_product_id = $product['business_product_id'];
$p->save();
```

Writing `products.business_product_id` is pointless: the next sync overwrites it.
The only real write is `catalog_items.product_id`.

`api-v2/modules/ItsProductPassport.php` is a **different** thing: a cron that syncs a
`product_passport` table to and from a Google Sheet. Do not confuse it with the
association.

A product has no brand column: brand is read from its parent, so choosing the parent
is choosing the brand.

## The manual flow the platform owner demonstrated (15 Dec 2026)

Sasha walked through the old way of adding a product. It is three separate writes,
and the order matters.

1. **Parent** (Product Passport > Parents). The create panel takes a Parent short name
   and a Brand. Duplicates are refused: creating "Throw Blanket" fails because that
   virtual parent already exists, and the existing one covers single blankets and
   bundles. Creating a parent is the rare case.
2. **Product** (Product Passport > Products > +). Fields: Brand (derived from the
   parent), Product name (long), Product short name (the SKU, e.g. `TB-SF-50x60-G`),
   Parent (dropdown).
3. **Listing** (Product Passport > Listings, search the SKU). Open the catalog item
   for the ASIN and attach the product in the side panel. US and Mexico are separate
   catalog items; each is attached separately. After saving, the page refresh shows
   rating and the rest already filled from the database.

The SKU details a person reads while doing this come from the
`UEP Product Passport [new version]` Google Sheet (UPC, ASIN, product short name).

Parent short names do carry ampersands (`FP&CBCM`, `BUTT-W&HUM-B`); listing SKUs
generally do not. The ampersands in `business_products` belong to the family level,
which is why "no SKUs with ampersands" and the 380 ampersand product codes are both
true.

## The three write endpoints (confirmed in AmzManagerBack)

Yii2 REST controller `frontend/controllers/ProductPassportApiController.php`, route
`<controller>/<action>`, auth a session token in `?token=` or `Authorization: Bearer`:

```
POST /product-passport-api/parent-create      short_name, brand_id
POST /product-passport-api/product-create     name, short_name, parent_id
POST /product-passport-api/catalog-item-edit  id, fields[product_id]
GET  /product-passport-api/brands | parents | products | catalog-items
```

Each writes a history row with the logged-in uid. Duplicate checks are exact
case-insensitive comparisons (`LOWER(short_name)`), so punctuation variants pass:
`SC-NB` and `SCNB` are both accepted, which is how the punctuation duplicates exist.
`catalog-item-edit` does not verify that the product exists.

## The matcher: SKU crosswalk, title fallback only

Chadia's rule: every complaint maps to its SKU, and a bundle has its own SKU like any
other listing. The tooling must not compose product codes from titles. The matcher is
therefore a crosswalk learned from the links that already exist:

- a SKU already linked to a product on one listing resolves every other listing with
  that SKU, including the same listing in another country;
- a SKU no product carries goes to the creation queue (one row per SKU);
- an item with no SKU at all falls back to a title match against an existing product,
  never to a composed bundle name.

Current run over 4,454 unassociated catalog items:

```
attach proposals                                      2,351
  SKU already linked to this product (0.95)           2,266
  title match, one product (0.70 / 0.75)                17
  title fits more than one product (0.50)               39
  SKU links to two products elsewhere (0.50)            29
no candidate at all                                     295
new SKUs to create                                    1,299
  brand resolved                                      1,017
  parent suggested                                      931
  spanning more than one listing                        271
```

Parent suggestion for the creation queue: brand first (from the item, else from the
title), then the SKU family prefix (`SC-BL-BE` -> parent `SC`) and a product phrase
learned from each parent's existing children ("seat cushion" -> `SC`). 931 of 1,299
have a suggestion; 72% is the ceiling of the current signal, the rest need a person.

## Data quality problems found

**Five product records whose short names collide once punctuation is stripped**:
`SCNB` = "Seat Cushion Navy Blue" and "Seat Cushion (Black) New Design"; `BUTTTSW` =
"BUTT-TS-W" and "Clear Rear Bidet Toilet Seat"; `SCBC`; `SCBCFRP`; `RTUBRTUNB`. The same
collision appears in the CX CDOC sheet (`SC-NB` and `SCNB` both appear there).

**67 associations contradict their own SKU.** Example: ASIN `B01L135TKK` carries SKU
`RTU-B` but is assigned to `RTU-BS`.

## The review page

`/passport` is where a person confirms proposals: pending / high confidence / confirmed
/ rejected, search, confidence and status filters, Agree, Change (picker over all 703
products), Reject, bulk confirm. Every decision stamps `decided_by` and `decided_at`.
Only `passport_proposals` is written; **nothing on that page touches AmzManager**.

- `/passport.csv` — confirmed associations only, the import file.
- `/passport_new.csv` — the creation queue: one row per new SKU with title, brand,
  brand_id, suggested parent, countries, ASINs, catalog item ids and listing count.

The page reads two mirrors in the app DB, refreshed by `passport_propose.py` on every
run: `passport_products`, `passport_countries`, plus `passport_parents` and
`passport_brands` for the queue. The app never opens a connection to the source
database.

## What the creation queue feeds

When the write path is confirmed, each queue row is up to three calls:

1. `parent-create` only if the suggested parent is missing (rare, per Sasha);
2. `product-create` with `name` = title, `short_name` = SKU, `parent_id` = chosen parent;
3. `catalog-item-edit` for every catalog item id in the row (US and Mexico separately).

A SKU that spans two listings appears once in the queue with both catalog item ids.

## Scripts

```
passport_propose.py            crosswalk matcher -> passport_proposals + passport_new_skus
/opt/data/scratch/passport_match_eval*.py    the older matchers, scored against ground truth
/opt/data/scratch/passport_conflicts2.py     duplicate records and SKU contradictions
```

Run with `/opt/data/venvs/gws/bin/python` after `set -a; . /opt/data/.env; set +a`.
