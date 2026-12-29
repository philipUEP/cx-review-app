"""Add a complaint row under a parent when an untagged review carries a label
that is approved but not yet present in that parent's CX list.

The mass insert put every label under every parent (70,899 rows); that made
/outer/ and CXGetAllComplaints too heavy, so it was trimmed to the labels the
tags actually use. This puts a label back under a parent only when a review
classified with that label needs it, so the catalog grows with real usage.

Reads label_category_map.json (137 approved labels -> CX category).
Prints one summary line; exits non-zero on a failed check.
"""
import csv
import json
import os
import sys
import time
from collections import Counter

import pymysql

MAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "label_category_map.json")
BATCH = 200
UID = 1098
MAX_PAIRS = 300


def main():
    labels = json.load(open(MAP))
    lmap = {k.lower(): v for k, v in labels.items()}

    a = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                        password=os.environ["CXAPP_DB_PASSWORD"], database=os.environ["CXAPP_DB_NAME"],
                        charset="utf8mb4")
    au = a.cursor()
    au.execute("SELECT review_id, parent, COALESCE(final_complaint,'') FROM v_ai_complaints WHERE review_id>0")
    rows = au.fetchall()

    m = pymysql.connect(host=os.environ["AMZ_WRITE_HOST"], user=os.environ["AMZ_WRITE_USER"],
                        password=os.environ["AMZ_WRITE_PASSWORD"], database="amzmanager",
                        charset="utf8mb4", autocommit=False, read_timeout=300)
    mc = m.cursor()
    mc.execute("SELECT @@hostname, @@read_only")
    host, ro = mc.fetchone()
    if "mariadb01" not in host or ro != 0:
        sys.exit("ABORT: not the write master")

    mc.execute("SELECT review_id FROM cx_reviews_complaints_rel")
    tagged = {r[0] for r in mc.fetchall()}
    mc.execute("SELECT id, short_name FROM business_parent_products")
    pid = {s.lower(): i for i, s in mc.fetchall()}
    mc.execute("SELECT business_parent_products_id, LOWER(TRIM(name)) FROM cx_complaints WHERE deleted=0")
    have = {(p, n) for p, n in mc.fetchall()}

    need = Counter()
    unknown = Counter()
    for rid, parent, code in rows:
        if rid in tagged or not code.strip():
            continue
        k = code.strip().lower()
        if k not in lmap:
            unknown[code] += 1
            continue
        p = pid.get((parent or "").lower())
        if p is None or (p, k) in have:
            continue
        need[(p, code.strip())] += 1

    print("untagged needing a new complaint row: %d pairs, %d reviews; labels outside the approved map: %d rows %s"
          % (len(need), sum(need.values()), sum(unknown.values()), unknown.most_common(3)), flush=True)
    if not need:
        return
    todo = sorted(need.items(), key=lambda kv: -kv[1])[:MAX_PAIRS]
    print("inserting", len(todo), "pairs (cap %d)" % MAX_PAIRS, flush=True)

    done = 0
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        vals = []
        for (p, code), n in chunk:
            info = lmap[code.lower()]
            vals.extend((code, info["category_id"], p))
        mc.execute("START TRANSACTION")
        mc.execute("INSERT INTO cx_complaints (name, category_id, business_parent_products_id, deleted) VALUES "
                   + ",".join(["(%s,%s,%s,0)"] * len(chunk)), vals)
        first = mc.lastrowid
        mc.execute("SELECT id, name, business_parent_products_id FROM cx_complaints WHERE id BETWEEN %s AND %s ORDER BY id",
                   (first, first + len(chunk) - 1))
        got = mc.fetchall()
        ok = len(got) == len(chunk) and all(
            got[k][0] == first + k and got[k][1].strip().lower() == chunk[k][0][1].strip().lower()
            and got[k][2] == chunk[k][0][0] for k in range(len(chunk)))
        if not ok:
            m.rollback()
            sys.exit("ABORT: inserted ids do not match the rows sent")
        now = int(time.time())
        mc.execute("INSERT INTO cx_complaints_history (event_type, complaint_id, user_id, date_creation) VALUES "
                   + ",".join(["('Created',%s,%s,%s)"] * len(got)), [v for g in got for v in (g[0], UID, now)])
        m.commit()
        done += len(got)

    mc.execute("SELECT COUNT(*) FROM cx_complaints WHERE id > %s AND deleted=0", (first,))
    print("inserted %d complaints; newest ids from %d; untagged reviews in this pass: %d"
          % (done, first, sum(need.values())), flush=True)


if __name__ == "__main__":
    main()
