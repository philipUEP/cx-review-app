#!/usr/bin/env python3
"""Propose product associations for unassociated catalog items.

Rule from Chadia (2026-12-09): a bundle is its own product. A listing whose title
names two products (e.g. "Mattress Protector with Pillow Protector") maps to the
bundle SKU, never to either component. So a multi-product title is resolved by
composing its parts ("MP-K" + "PP-K" -> "MP-K&PP-K"); when that bundle does not
exist the proposal names the product that has to be created first, instead of
guessing one of the components.

Reads the amzmanager replica (read-only) and writes proposals to the app DB.
Nothing is written to AmzManager. A person confirms or rejects each proposal
in the app; only confirmed rows are exported for import.

Run:  set -a; . /opt/data/.env; set +a; /opt/data/venvs/gws/bin/python passport_propose.py
"""
import os
import re
import unicodedata
import pymysql
from collections import defaultdict

STOP = {"everlasting", "comfort", "the", "with", "and", "for", "of", "a", "set", "pack",
        "new", "upgraded", "prof", "professional", "size", "bundle", "piece"}
SIZE = {"twin", "twinxl", "full", "queen", "king", "calking", "cal", "small", "medium",
        "large", "xl", "xlarge", "mini", "tall", "short", "wide", "narrow", "long",
        "single", "double"}
COLOR = {"black", "white", "blue", "gray", "grey", "red", "navy", "beige", "brown",
         "green", "pink", "purple", "silver", "clear", "tan", "teal", "mint", "sky"}
CHANNEL = {"FBA", "FBM", "AMZ", "AMZN", "US", "CA", "UK", "DE", "EU", "MF", "PO"}

# title phrase -> the family code its products carry. A title naming two of these
# is a bundle listing, and Chadia's rule applies: its own product, not a component.
FAMILY = [
    ("mattress protector", "MP"),
    ("pillow protector", "PP"),
    ("seat cushion", "SC"),
    ("back cushion", "BC"),
    ("lumbar support pillow", "BC"),
    ("lumbar cushion", "BC"),
    ("knee pillow", "KP"),
    ("draft stopper", "DDS"),
    ("travel umbrella", "RTU"),
    ("golf umbrella", "GU"),
    ("flat umbrella", "RFU"),
    ("folding chair", "EFC"),
    ("bed wedge", "BW"),
]


def toks(s):
    s = unicodedata.normalize("NFKD", (s or "")).encode("ascii", "ignore").decode().lower()
    return {t for t in re.findall(r"[a-z0-9]+", s) if t not in STOP and len(t) > 2}


def variants(s):
    s = unicodedata.normalize("NFKD", (s or "")).encode("ascii", "ignore").decode().lower()
    t = set(re.findall(r"[a-z0-9]+", s))
    return (t & SIZE) | (t & COLOR)


def fams(title):
    """Families named in the title, in order, deduplicated.

    Only phrases near the start count. Amazon titles put the product name first and
    the rest is feature copy, so "Back Cushion for Office Chair ... Car Seat Cushion"
    is one product, not a bundle. A real bundle names both products before that.
    """
    t = (title or "").lower()
    out = []
    for phrase, code in FAMILY:
        i = t.find(phrase)
        if 0 <= i < 110 and code not in out:
            out.append(code)
    return out


def norm_sku(s):
    return re.sub(r"[^A-Za-z0-9]+", "", s or "").upper()


def load():
    r = pymysql.connect(host=os.environ["MARIADB_HOST"], user=os.environ["MARIADB_USER"],
                        password=os.environ["MARIADB_PASSWORD"], database="amzmanager",
                        read_timeout=180)
    rc = r.cursor(pymysql.cursors.DictCursor)
    rc.execute("SELECT id, product_id, asin, name, country_id FROM catalog_items")
    items = rc.fetchall()
    rc.execute("SELECT catalog_item_id, sku, parent_sku FROM listing_items")
    skus = defaultdict(set)
    for row in rc.fetchall():
        if (row["sku"] or "").strip():
            skus[row["catalog_item_id"]].add(row["sku"].strip())
    rc.execute("SELECT id, short_name, name, parent_product_id FROM business_products")
    bps = rc.fetchall()
    rc.execute("SELECT id, short_name FROM business_parent_products")
    parents = {p["id"]: (p["short_name"] or "").strip() for p in rc.fetchall()}
    rc.execute("SELECT id, short_name FROM country")
    countries = rc.fetchall()
    r.close()
    return items, skus, bps, parents, countries


class Matcher:
    def __init__(self, bps):
        self.bps = bps
        self.by_id = {b["id"]: b for b in bps}
        self.tok = {b["id"]: (toks(b["name"]) | toks(b["short_name"])) for b in bps}
        self.var = {b["id"]: variants(b["name"]) for b in bps}
        self.short = {b["id"]: (b["short_name"] or "").strip() for b in bps}
        self.norm = {b["id"]: norm_sku(b["short_name"]) for b in bps}
        self.sib = {b["id"]: any(o != b["id"] and len(self.norm[o]) > len(self.norm[b["id"]])
                                 and self.norm[o].startswith(self.norm[b["id"]]) for o in self.norm)
                    for b in bps}
        self.by_family = defaultdict(list)
        self.bundles = defaultdict(list)
        for b in bps:
            sn = self.short[b["id"]].upper()
            if "&" in sn:
                self.bundles[tuple(sorted(p for p in sn.split("&") if p))].append(b["id"])
            else:
                self.by_family[sn.split("-")[0]].append(b["id"])

    def pick_component(self, family, title_tokens, title_vars):
        """The base product of this family that fits the title best."""
        best = None
        for pid in self.by_family.get(family, []):
            score = len(self.var[pid] & title_vars) * 10 + len(self.tok[pid] & title_tokens)
            if best is None or score > best[0]:
                best = (score, pid)
        return best[1] if best else None

    def resolve_bundle(self, title, title_tokens, title_vars):
        """Compose the bundle from the families named in the title."""
        codes = fams(title)
        parts = []
        for code in codes:
            pid = self.pick_component(code, title_tokens, title_vars)
            if not pid:
                return None, 0.0, "bundle: no %s product exists yet" % code
            parts.append(self.short[pid].upper())
        wanted = tuple(sorted(set(parts)))
        if wanted in self.bundles:
            return self.bundles[wanted][0], 0.9, "Bundle of %s" % " + ".join(parts)
        return None, 0.0, "bundle: create %s first" % "&".join(parts)

    def score(self, ci, skus):
        title = ci["name"] or ""
        tt, tv = toks(title), variants(title)
        if len(fams(title)) >= 2:
            return self.resolve_bundle(title, tt, tv)
        names = [norm_sku(x) for x in skus.get(ci["id"], [])]
        out = {}
        for b in self.bps:
            if "&" in self.short[b["id"]]:
                continue  # a single-product title never maps to a bundle
            sn = self.norm[b["id"]]
            conf, why = 0.0, ""
            if sn:
                for n in names:
                    if n == sn:
                        conf, why = 1.0, "SKU matches product code"
                        break
                    if n.startswith(sn) and n[len(sn):] in CHANNEL:
                        conf, why = 0.88, "SKU plus channel suffix"
                        break
            bt = self.tok[b["id"]]
            if tt and bt:
                inter = len(tt & bt)
                if inter >= 2 and inter / len(bt) >= 0.6:
                    bv = self.var[b["id"]]
                    if not (bv and tv and not (bv & tv)):
                        tc = 0.92 if (bv and tv and (bv & tv)) else 0.85
                        if tc > conf:
                            conf, why = tc, ("Title and variant agree" if (bv & tv) else "Title matches")
            if not conf:
                continue
            if why.startswith("SKU") and self.sib[b["id"]] and not (tv & self.var[b["id"]]):
                conf = min(conf, 0.75)
                why += ", but a sibling variant exists"
            out[b["id"]] = (conf, why)
        if not out:
            return None, 0.0, ""
        ranked = sorted(out.items(), key=lambda kv: -kv[1][0])
        pid, (conf, why) = ranked[0]
        if len(ranked) > 1 and ranked[0][1][0] - ranked[1][1][0] < 0.05:
            return pid, 0.75, "Two products fit equally well"
        return pid, conf, why


DDL = """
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
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def main():
    items, skus, bps, parents, countries = load()
    m = Matcher(bps)
    app = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                          password=os.environ["CXAPP_DB_PASSWORD"],
                          database=os.environ["CXAPP_DB_NAME"], read_timeout=60,
                          autocommit=False)
    ac = app.cursor()
    ac.execute(DDL)
    for stmt in CATALOG_DDL.split(";"):
        if stmt.strip():
            ac.execute(stmt)
    ac.execute("DELETE FROM passport_products")
    ac.executemany("INSERT INTO passport_products (id, short_name, name, parent_short) "
                   "VALUES (%s,%s,%s,%s)",
                   [(b["id"], (b["short_name"] or "").strip(), (b["name"] or "").strip(),
                     parents.get(b["parent_product_id"], "")) for b in bps])
    ac.execute("DELETE FROM passport_countries")
    ac.executemany("INSERT INTO passport_countries (id, code) VALUES (%s,%s)",
                   [(c["id"], (c["short_name"] or "").strip().upper()) for c in countries])

    todo = [c for c in items if not c["product_id"]]
    rows, unresolved, bundle_hit, bundle_new = [], [], 0, 0
    for ci in todo:
        pid, conf, why = m.score(ci, skus)
        sku = sorted(skus.get(ci["id"], []))[0] if skus.get(ci["id"]) else None
        if pid is None:
            if why.startswith("bundle:"):
                unresolved.append((ci["id"], why))
                if "create" in why:
                    bundle_new += 1
            continue
        if why.startswith("Bundle of"):
            bundle_hit += 1
        b = m.by_id.get(pid, {})
        rows.append((ci["id"], ci["asin"], sku, (ci["name"] or "")[:500], ci["country_id"],
                     pid, (b.get("short_name") or "").strip(), (b.get("name") or "")[:250],
                     parents.get(b.get("parent_product_id"), ""), conf, why))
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
             reason=VALUES(reason)
           """, rows)
    if unresolved:
        ac.executemany("DELETE FROM passport_proposals WHERE catalog_item_id=%s AND status='pending'",
                       [(i,) for i, _ in unresolved])
    app.commit()
    ac.execute("SELECT COUNT(*), SUM(confidence>=0.9) FROM passport_proposals WHERE status='pending'")
    total, high = ac.fetchone()
    ac.execute("SELECT COUNT(*) FROM passport_proposals WHERE status<>'pending'")
    decided = ac.fetchone()[0]
    print("  unassociated catalog items   : %d" % len(todo))
    print("  proposals stored             : %d" % total)
    print("  high confidence (>=0.90)     : %d" % (high or 0))
    print("  bundles resolved to an existing product : %d" % bundle_hit)
    print("  bundles needing a new product           : %d" % bundle_new)
    print("  already decided by a person  : %d" % decided)
    app.close()


if __name__ == "__main__":
    main()
