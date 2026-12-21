#!/usr/bin/env python3
"""Propose product associations for unassociated catalog items, SKU first.

Rule from Chadia (2026-12-09): every complaint maps to a SKU, and a bundle has its
own SKU like any other listing. The tooling must not compose product codes from
titles. So the matcher is a crosswalk learned from the links that already exist:

  a SKU that is already linked to a product on one listing resolves every other
  listing that carries the same SKU, including the same listing in another country

  a SKU that no product carries is a creation item: it goes on the creation queue
  with its title, brand and a suggested parent. Nothing is created here.

  an item with no SKU at all falls back to a title match against an existing product,
  never to a composed bundle name.

Three writes exist in AmzManager (all POST, authenticated by session token):
  parent-create      short_name, brand_id
  product-create     name, short_name, parent_id
  catalog-item-edit  id, fields[product_id]
This script writes none of them. It writes proposals to the app database; a person
confirms in the app and the confirmed rows are exported.

Run:  set -a; . /opt/data/.env; set +a; /opt/data/venvs/gws/bin/python passport_propose.py
"""
import os
import re
import unicodedata
import pymysql
from collections import defaultdict, Counter

STOP = {"everlasting", "comfort", "the", "with", "and", "for", "of", "a", "set", "pack",
        "new", "upgraded", "prof", "professional", "size", "bundle", "piece"}
SIZE = {"twin", "twinxl", "full", "queen", "king", "calking", "cal", "small", "medium",
        "large", "xl", "xlarge", "mini", "tall", "short", "wide", "narrow", "long",
        "single", "double"}
COLOR = {"black", "white", "blue", "gray", "grey", "red", "navy", "beige", "brown",
         "green", "pink", "purple", "silver", "clear", "tan", "teal", "mint", "sky"}
CHANNEL = {"FBA", "FBM", "AMZ", "AMZN", "US", "CA", "UK", "DE", "EU", "MF", "PO"}


def toks(s):
    s = unicodedata.normalize("NFKD", (s or "")).encode("ascii", "ignore").decode().lower()
    return {t for t in re.findall(r"[a-z0-9]+", s) if t not in STOP and len(t) > 2}


def variants(s):
    s = unicodedata.normalize("NFKD", (s or "")).encode("ascii", "ignore").decode().lower()
    t = set(re.findall(r"[a-z0-9]+", s))
    return (t & SIZE) | (t & COLOR)


def norm_sku(s):
    return re.sub(r"[^A-Za-z0-9]+", "", s or "").upper()


def norm_name(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def words(s):
    return [w for w in re.findall(r"[a-z0-9]+", (s or "").lower())
            if w not in STOP and len(w) > 2]


def bigrams(seq):
    return {(seq[i], seq[i + 1]) for i in range(len(seq) - 1)}


def load():
    r = pymysql.connect(host=os.environ["MARIADB_HOST"], user=os.environ["MARIADB_USER"],
                        password=os.environ["MARIADB_PASSWORD"], database="amzmanager",
                        read_timeout=180)
    rc = r.cursor(pymysql.cursors.DictCursor)
    rc.execute("SELECT id, product_id, asin, name, country_id, Brand FROM catalog_items")
    items = rc.fetchall()
    rc.execute("SELECT catalog_item_id, sku FROM listing_items")
    skus = defaultdict(set)
    for row in rc.fetchall():
        if (row["sku"] or "").strip():
            skus[row["catalog_item_id"]].add(row["sku"].strip())
    rc.execute("SELECT id, short_name, name, parent_product_id FROM business_products")
    bps = rc.fetchall()
    rc.execute("SELECT id, short_name, brand_id FROM business_parent_products")
    parents = rc.fetchall()
    rc.execute("SELECT id, name FROM business_brands")
    brands = rc.fetchall()
    rc.execute("SELECT id, short_name FROM country")
    countries = rc.fetchall()
    r.close()
    return items, skus, bps, parents, brands, countries


class Crosswalk:
    """SKU to product, learned from the associations that already exist."""

    def __init__(self, items, skus):
        self.map = defaultdict(set)
        for ci in items:
            if not ci["product_id"]:
                continue
            for s in skus.get(ci["id"], ()):  # every SKU on a linked listing
                self.map[norm_sku(s)].add(ci["product_id"])

    def lookup(self, sku):
        return self.map.get(norm_sku(sku), set())


class TitleMatcher:
    """Fallback for items with no SKU. Matches existing products only."""

    def __init__(self, bps):
        self.bps = bps
        self.tok = {b["id"]: (toks(b["name"]) | toks(b["short_name"])) for b in bps}
        self.var = {b["id"]: variants(b["name"]) for b in bps}
        self.short = {b["id"]: (b["short_name"] or "").strip() for b in bps}
        self.norm = {b["id"]: norm_sku(b["short_name"]) for b in bps}

    def score(self, title):
        tt, tv = toks(title), variants(title)
        if not tt:
            return None, 0.0, ""
        out = {}
        for b in self.bps:
            if "&" in self.short[b["id"]]:
                continue  # never resolve a title to a bundle
            bt = self.tok[b["id"]]
            if not bt:
                continue
            inter = len(tt & bt)
            if inter >= 2 and inter / len(bt) >= 0.6:
                bv = self.var[b["id"]]
                if bv and tv and not (bv & tv):
                    continue
                out[b["id"]] = (0.75 if (bv and tv and (bv & tv)) else 0.7, "Title matches")
        if not out:
            return None, 0.0, ""
        ranked = sorted(out.items(), key=lambda kv: -kv[1][0])
        if len(ranked) > 1 and ranked[0][1][0] - ranked[1][1][0] < 0.05:
            return ranked[0][0], 0.5, "Title fits more than one product"
        pid, (conf, why) = ranked[0]
        return pid, conf, why


def resolve_brand(item, brands):
    """Brand as written on the item, else the brand named in the title."""
    bid = {norm_name(b["name"]): b["id"] for b in brands}
    if (item.get("Brand") or "").strip():
        return (item["Brand"] or "").strip(), bid.get(norm_name(item["Brand"]))
    t = norm_name(item.get("title"))
    for b in brands:
        n = norm_name(b["name"])
        if n and n in t:
            return (b["name"] or "").strip(), b["id"]
    return "", None


def suggest_parent(item, parents, brands, learn):
    """Pick a parent for a SKU that has no product yet.

    Brand first: a product takes its brand from its parent, so a parent from the
    wrong brand is the wrong product family however well the name matches. Then
    two signals, SKU family prefix and the product phrase learned from existing
    children of each parent ("seat cushion" for SC).
    """
    brand_name, bid = resolve_brand(item, brands)
    pool = parents
    if bid:
        pool = [p for p in parents if p["brand_id"] == bid] or parents
    sku = norm_sku(item["sku"])
    t = set(bigrams(words(item["title"] or "")))
    best = []
    for p in pool:
        sn = (p["short_name"] or "").strip()
        n = norm_sku(sn)
        score = 0
        if n and sku.startswith(n):
            score += 3
        if learn.get(p["id"]) and t & learn[p["id"]]:
            score += 2
        if score:
            best.append((score, p["id"], sn))
    if not best:
        return brand_name, bid, None, None, None
    best.sort(reverse=True)
    if len(best) > 1 and best[0][0] == best[1][0]:
        return brand_name, bid, None, None, None
    return brand_name, bid, best[0][1], best[0][2], best[0][0]


PROPOSAL_DDL = """
CREATE TABLE IF NOT EXISTS passport_proposals (
  id INT AUTO_INCREMENT PRIMARY KEY,
  catalog_item_id INT NOT NULL,
  asin VARCHAR(32) NULL,
  sku VARCHAR(128) NULL,
  title VARCHAR(512) NULL,
  country_id INT NULL,
  proposed_product_id INT NULL,
  proposed_short VARCHAR(64) NULL,
  proposed_name VARCHAR(255) NULL,
  parent_short VARCHAR(64) NULL,
  confidence DECIMAL(4,2) NULL,
  reason VARCHAR(160) NULL,
  status ENUM('pending','confirmed','rejected') NOT NULL DEFAULT 'pending',
  chosen_product_id INT NULL,
  decided_by VARCHAR(120) NULL,
  decided_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_item (catalog_item_id),
  KEY ix_status (status, confidence)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

NEW_SKU_DDL = """
CREATE TABLE IF NOT EXISTS passport_new_skus (
  sku VARCHAR(128) NOT NULL PRIMARY KEY,
  sku_norm VARCHAR(128) NOT NULL,
  title VARCHAR(512) NULL,
  brand VARCHAR(120) NULL,
  brand_id INT NULL,
  parent_id INT NULL,
  parent_short VARCHAR(64) NULL,
  parent_score INT NULL,
  parent_state VARCHAR(24) NOT NULL DEFAULT 'pending',
  asins VARCHAR(255) NULL,
  countries VARCHAR(64) NULL,
  catalog_items VARCHAR(255) NULL,
  listings INT NOT NULL DEFAULT 0,
  status ENUM('pending','created','rejected') NOT NULL DEFAULT 'pending',
  note VARCHAR(255) NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY ix_parent (parent_id), KEY ix_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

CATALOG_DDL = """
CREATE TABLE IF NOT EXISTS passport_products (
  id INT NOT NULL PRIMARY KEY,
  short_name VARCHAR(64) NULL,
  name VARCHAR(255) NULL,
  parent_short VARCHAR(64) NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS passport_countries (
  id INT NOT NULL PRIMARY KEY,
  code VARCHAR(8) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS passport_parents (
  id INT NOT NULL PRIMARY KEY,
  short_name VARCHAR(64) NULL,
  brand_id INT NULL,
  brand VARCHAR(120) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS passport_brands (
  id INT NOT NULL PRIMARY KEY,
  name VARCHAR(120) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def main():
    items, skus, bps, parents, brands, countries = load()
    cw = Crosswalk(items, skus)
    tm = TitleMatcher(bps)
    by_id = {b["id"]: b for b in bps}
    parent_short = {p["id"]: (p["short_name"] or "").strip() for p in parents}

    app = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                          password=os.environ["CXAPP_DB_PASSWORD"],
                          database=os.environ["CXAPP_DB_NAME"], read_timeout=60,
                          autocommit=False)
    ac = app.cursor()
    ac.execute(PROPOSAL_DDL)
    ac.execute(NEW_SKU_DDL)
    try:
        ac.execute("ALTER TABLE passport_new_skus ADD COLUMN parent_state VARCHAR(24) "
                   "NOT NULL DEFAULT 'pending'")
    except Exception as e:
        if "Duplicate column" not in str(e):
            raise
    for stmt in CATALOG_DDL.split(";"):
        if stmt.strip():
            ac.execute(stmt)
    ac.execute("DELETE FROM passport_products")
    ac.executemany("INSERT INTO passport_products (id, short_name, name, parent_short) "
                   "VALUES (%s,%s,%s,%s)",
                   [(b["id"], (b["short_name"] or "").strip(), (b["name"] or "").strip(),
                     parent_short.get(b["parent_product_id"], "")) for b in bps])
    ac.execute("DELETE FROM passport_countries")
    ac.executemany("INSERT INTO passport_countries (id, code) VALUES (%s,%s)",
                   [(c["id"], (c["short_name"] or "").strip().upper()) for c in countries])
    ac.execute("DELETE FROM passport_parents")
    ac.executemany("INSERT INTO passport_parents (id, short_name, brand_id, brand) "
                   "VALUES (%s,%s,%s,%s)",
                   [(p["id"], (p["short_name"] or "").strip(), p["brand_id"],
                     next((b["name"] for b in brands if b["id"] == p["brand_id"]), ""))
                    for p in parents])
    ac.execute("DELETE FROM passport_brands")
    ac.executemany("INSERT INTO passport_brands (id, name) VALUES (%s,%s)",
                   [(b["id"], (b["name"] or "").strip()) for b in brands])

    todo = [c for c in items if not c["product_id"]]
    rows = []
    queue = {}
    title_hits = 0
    unresolved = []

    for ci in todo:
        names = sorted(skus.get(ci["id"], []))
        if names:
            hits = [(s, cw.lookup(s)) for s in names]
            good = [(s, p) for s, p in hits if len(p) == 1]
            if good:
                sku, pids = good[0]
                pid = next(iter(pids))
                b = by_id.get(pid, {})
                rows.append((ci["id"], ci["asin"], sku, (ci["name"] or "")[:500], ci["country_id"],
                             pid, (b.get("short_name") or "").strip(), (b.get("name") or "")[:250],
                             parent_short.get(b.get("parent_product_id"), ""), 0.95,
                             "SKU already linked to this product"))
                continue
            amb = [(s, p) for s, p in hits if len(p) > 1]
            if amb:
                sku, pids = amb[0]
                rows.append((ci["id"], ci["asin"], sku, (ci["name"] or "")[:500], ci["country_id"],
                             None, None, None, None, 0.5,
                             "SKU links to %d products elsewhere" % len(pids)))
                continue
            # SKU never linked to any product: a creation item
            sku = sorted(names, key=lambda x: (len(x), x))[0]
            key = norm_sku(sku)
            q = queue.setdefault(key, {"sku": sku, "title": (ci["name"] or "")[:500],
                                       "brand": (ci["Brand"] or "").strip(),
                                       "asins": [], "countries": [], "items": [], "listings": 0})
            if ci["asin"]:
                q["asins"].append(ci["asin"])
            q["countries"].append(str(ci["country_id"]))
            q["items"].append(str(ci["id"]))
            q["listings"] += len(names)
            continue

        # no SKU at all: title-only fallback
        pid, conf, why = tm.score(ci["name"] or "")
        if pid:
            b = by_id.get(pid, {})
            rows.append((ci["id"], ci["asin"], None, (ci["name"] or "")[:500], ci["country_id"],
                         pid, (b.get("short_name") or "").strip(), (b.get("name") or "")[:250],
                         parent_short.get(b.get("parent_product_id"), ""), conf,
                         why or "Title matches"))
            title_hits += 1
        else:
            unresolved.append(ci["id"])

    ac.executemany(
        """INSERT INTO passport_proposals
             (catalog_item_id, asin, sku, title, country_id, proposed_product_id,
              proposed_short, proposed_name, parent_short, confidence, reason)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON DUPLICATE KEY UPDATE
             asin=VALUES(asin), sku=VALUES(sku), title=VALUES(title),
             proposed_product_id=VALUES(proposed_product_id),
             proposed_short=VALUES(proposed_short), proposed_name=VALUES(proposed_name),
             parent_short=VALUES(parent_short), confidence=VALUES(confidence),
             reason=VALUES(reason)""", rows)
    if unresolved:
        ac.executemany("DELETE FROM passport_proposals WHERE catalog_item_id=%s AND status='pending'",
                       [(i,) for i in unresolved])
    # rows proposed by an earlier run that this run no longer proposes (the SKU moved
    # to the creation queue, or the title rule changed) must not linger as pending
    keep = [r[0] for r in rows]
    if keep:
        ph = ",".join(["%s"] * len(keep))
        ac.execute("DELETE FROM passport_proposals WHERE status='pending' "
                   "AND catalog_item_id NOT IN (%s)" % ph, tuple(keep))
    else:
        ac.execute("DELETE FROM passport_proposals WHERE status='pending'")

    # phrases that existing children of each parent share ("seat cushion" -> SC)
    learn = {}
    for p in parents:
        cnt = Counter()
        for b in bps:
            if b["parent_product_id"] == p["id"]:
                cnt.update(bigrams(words(b["name"] or "")))
        learn[p["id"]] = {bg for bg, n in cnt.items() if n >= 3}

    new_rows = []
    for q in queue.values():
        item = {"sku": q["sku"], "title": q["title"], "Brand": q["brand"]}
        bname, bid, pid, pshort, pscore = suggest_parent(item, parents, brands, learn)
        # Sasha: a parent is created only when the brand has no family yet, and
        # that is the rare case. The queue says which of the three it is rather
        # than leaving a blank parent that looks like a matching failure.
        pstate = "suggested" if pid else ("new_parent_needed" if bid else "brand_unknown")
        new_rows.append((q["sku"], norm_sku(q["sku"]), q["title"], bname,
                         bid, pid, pshort, pscore, pstate,
                         ",".join(sorted(set(q["asins"])))[:255],
                         ",".join(sorted(set(q["countries"])))[:64],
                         ",".join(sorted(set(q["items"])))[:255], q["listings"]))
    ac.executemany(
        """INSERT INTO passport_new_skus
             (sku, sku_norm, title, brand, brand_id, parent_id, parent_short, parent_score,
              parent_state, asins, countries, catalog_items, listings)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON DUPLICATE KEY UPDATE
             title=VALUES(title), brand=VALUES(brand), brand_id=VALUES(brand_id),
             parent_id=VALUES(parent_id), parent_short=VALUES(parent_short),
             parent_score=VALUES(parent_score), parent_state=VALUES(parent_state),
             asins=VALUES(asins),
             countries=VALUES(countries), catalog_items=VALUES(catalog_items),
             listings=VALUES(listings)""", new_rows)
    app.commit()

    ac.execute("SELECT COUNT(*), SUM(confidence>=0.9) FROM passport_proposals WHERE status='pending'")
    total, high = ac.fetchone()
    ac.execute("SELECT COUNT(*) FROM passport_proposals WHERE status<>'pending'")
    decided = ac.fetchone()[0]
    ac.execute("SELECT COUNT(*), SUM(parent_id IS NOT NULL) FROM passport_new_skus WHERE status='pending'")
    newn, withp = ac.fetchone()
    print("  unassociated catalog items     : %d" % len(todo))
    print("  attach proposals stored        : %d" % total)
    print("  high confidence (>=0.90)       : %d" % (high or 0))
    print("  title-only matches (no SKU)    : %d" % title_hits)
    print("  no candidate at all            : %d" % len(unresolved))
    print("  new SKUs to create             : %d" % newn)
    print("  of those with a suggested parent: %d" % (withp or 0))
    ac.execute("SELECT parent_state, COUNT(*) FROM passport_new_skus WHERE status='pending' "
               "GROUP BY parent_state ORDER BY 2 DESC")
    for st, n in ac.fetchall():
        print("    %-20s %d" % (st, n))
    print("  already decided by a person    : %d" % decided)
    app.close()


if __name__ == "__main__":
    main()
