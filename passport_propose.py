#!/usr/bin/env python3
"""Propose product associations for unassociated catalog items.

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
        "new", "upgraded", "prof", "professional", "size"}
SIZE = {"twin", "twinxl", "full", "queen", "king", "calking", "cal", "small", "medium",
        "large", "xl", "xlarge", "mini", "tall", "short", "wide", "narrow", "long"}
COLOR = {"black", "white", "blue", "gray", "grey", "red", "navy", "beige", "brown",
         "green", "pink", "purple", "silver", "clear", "tan", "teal"}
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


def build(bps, parents, skus):
    bp_tok = {b["id"]: (toks(b["name"]) | toks(b["short_name"])) for b in bps}
    bp_var = {b["id"]: variants(b["name"]) for b in bps}
    short = {b["id"]: norm_sku(b["short_name"]) for b in bps}
    sib = {b["id"]: any(o != b["id"] and len(short[o]) > len(short[b["id"]])
                        and short[o].startswith(short[b["id"]]) for o in short) for b in bps}

    def score(ci):
        names = [norm_sku(x) for x in skus.get(ci["id"], [])]
        tt, tv = toks(ci["name"]), variants(ci["name"])
        out = {}
        for b in bps:
            sn = short[b["id"]]
            conf, why = 0.0, ""
            if sn:
                for n in names:
                    if n == sn:
                        conf, why = 1.0, "SKU matches product code"
                        break
                    if n.startswith(sn) and n[len(sn):] in CHANNEL:
                        conf, why = 0.88, "SKU plus channel suffix"
                        break
            bt = bp_tok[b["id"]]
            if tt and bt:
                inter = len(tt & bt)
                if inter >= 2 and inter / len(bt) >= 0.6:
                    bv = bp_var[b["id"]]
                    if not (bv and tv and not (bv & tv)):
                        tc = 0.92 if (bv and tv and (bv & tv)) else 0.85
                        if tc > conf:
                            conf, why = tc, ("Title and variant agree" if (bv & tv) else "Title matches")
            if not conf:
                continue
            if why.startswith("SKU") and sib[b["id"]] and not (tv & bp_var[b["id"]]):
                conf = min(conf, 0.75)
                why += ", but a sibling variant exists"
            out[b["id"]] = (conf, why)
        if not out:
            return None
        ranked = sorted(out.items(), key=lambda kv: -kv[1][0])
        pid, (conf, why) = ranked[0]
        if len(ranked) > 1 and ranked[0][1][0] - ranked[1][1][0] < 0.05:
            return pid, 0.75, "Two products fit equally well"
        return pid, conf, why

    return score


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
    bp_by_id = {b["id"]: b for b in bps}
    score = build(bps, parents, skus)
    app = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                          password=os.environ["CXAPP_DB_PASSWORD"],
                          database=os.environ["CXAPP_DB_NAME"], read_timeout=60,
                          autocommit=False)
    ac = app.cursor()
    ac.execute(DDL)
    # The app must not query the source database, so the Change picker's two
    # catalogues are mirrored here: all 703 business products (code + name +
    # parent) and the country codes. Refreshed on every proposal run.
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
    rows = []
    for ci in todo:
        s = score(ci)
        if not s:
            continue
        pid, conf, why = s
        b = bp_by_id.get(pid, {})
        sku = sorted(skus.get(ci["id"], []))[0] if skus.get(ci["id"]) else None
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
    app.commit()
    ac.execute("SELECT COUNT(*), SUM(confidence>=0.9) FROM passport_proposals WHERE status='pending'")
    total, high = ac.fetchone()
    ac.execute("SELECT COUNT(*) FROM passport_proposals WHERE status<>'pending'")
    decided = ac.fetchone()[0]
    print("  unassociated catalog items : %d" % len(todo))
    print("  proposals stored          : %d" % total)
    print("  high confidence (>=0.90)  : %d" % (high or 0))
    print("  already decided by a person: %d" % decided)
    app.close()


if __name__ == "__main__":
    main()
