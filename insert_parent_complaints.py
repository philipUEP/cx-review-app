"""Insert the approved AI label list under every parent in AmzManager's CX module.

Reads /opt/data/exports/all_parent_labels.csv, skips labels already present by name
under the parent, skips the scratch test label, and in batches of 1000:
  1. inserts cx_complaints rows
  2. inserts one cx_complaints_history 'Created' row per complaint
  3. verifies the ids returned match the rows it sent, then commits

Writes a backup of both tables first and an id list for rollback.

Usage: insert_parent_complaints.py [--dry-run]
"""
import csv
import datetime as dt
import json
import os
import sys
import time

import pymysql

CSV = "/opt/data/exports/all_parent_labels.csv"
BACKUP_DIR = "/opt/data/backups"
SKIP_LABELS = {"zz scratch code"}
BATCH = 1000
UID = 1098
DRY = "--dry-run" in sys.argv


def main():
    rows = list(csv.DictReader(open(CSV, encoding="utf-8")))
    rows = [r for r in rows if r["complaint_label"].strip().lower() not in SKIP_LABELS]
    print("csv rows to insert:", len(rows), "labels:", len({r["complaint_label"] for r in rows}))

    m = pymysql.connect(host=os.environ["AMZ_WRITE_HOST"], user=os.environ["AMZ_WRITE_USER"],
                        password=os.environ["AMZ_WRITE_PASSWORD"], database="amzmanager",
                        charset="utf8mb4", autocommit=False, read_timeout=300)
    mc = m.cursor()
    mc.execute("SELECT @@hostname, @@read_only")
    host, ro = mc.fetchone()
    if "mariadb01" not in host or ro != 0:
        sys.exit("ABORT: not the write master")

    mc.execute("SELECT COUNT(*) FROM cx_complaints WHERE deleted=0")
    n_before = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_complaints_history")
    h_before = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_view_complaints")
    v_before = mc.fetchone()[0]
    mc.execute("SELECT COALESCE(MAX(id),0) FROM cx_complaints")
    max_complaint_id = mc.fetchone()[0]
    print("before: complaints %d  history %d  view %d  max id %d" % (n_before, h_before, v_before, max_complaint_id))

    # re-check against live state, not only the file
    mc.execute("SELECT business_parent_products_id, LOWER(TRIM(name)) FROM cx_complaints WHERE deleted=0")
    have = {(p, n) for p, n in mc.fetchall()}
    mc.execute("SELECT id, name FROM cx_categories")
    catid = {n.lower(): i for i, n in mc.fetchall()}
    mc.execute("SELECT id FROM business_parent_products")
    parents = {r[0] for r in mc.fetchall()}
    todo, bad = [], []
    for r in rows:
        pid = int(r["parent_id"]); lab = r["complaint_label"].strip(); cid = int(r["category_id"])
        if (pid, lab.lower()) in have or pid not in parents or cid not in catid.values():
            bad.append(r); continue
        todo.append((lab, cid, pid))
    if bad:
        sys.exit("ABORT: %d rows no longer valid, e.g. %r" % (len(bad), bad[:3]))
    print("to insert:", len(todo), "in", (len(todo) + BATCH - 1) // BATCH, "batches")

    if DRY:
        print("dry run; top 3:", todo[:3]); return

    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = dt.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    with open(os.path.join(BACKUP_DIR, "cx_complaints_%s.csv" % stamp), "w", newline="") as f:
        w = csv.writer(f); mc.execute("SELECT id, name, category_id, business_parent_products_id, deleted FROM cx_complaints")
        w.writerow(["id", "name", "category_id", "parent_id", "deleted"]); w.writerows(mc.fetchall())
    with open(os.path.join(BACKUP_DIR, "cx_complaints_history_%s.csv" % stamp), "w", newline="") as f:
        w = csv.writer(f); mc.execute("SELECT id, old_value, new_value, event_type, complaint_id, user_id, date_creation FROM cx_complaints_history")
        w.writerow(["id", "old_value", "new_value", "event_type", "complaint_id", "user_id", "date_creation"]); w.writerows(mc.fetchall())
    print("backup written", stamp)

    inserted_ids = []
    n_done = 0
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        n = len(chunk)
        mc.execute("START TRANSACTION")
        mc.execute("INSERT INTO cx_complaints (name, category_id, business_parent_products_id, deleted) VALUES "
                   + ",".join(["(%s,%s,%s,0)"] * n), [v for lab, cid, pid in chunk for v in (lab, cid, pid)])
        first = mc.lastrowid
        mc.execute("SELECT id, name, business_parent_products_id FROM cx_complaints WHERE id BETWEEN %s AND %s ORDER BY id",
                   (first, first + n - 1))
        got = mc.fetchall()
        ok = len(got) == n and all(g[0] == first + k and g[1].strip() == chunk[k][0] and g[2] == chunk[k][2]
                                   for k, g in enumerate(got))
        if not ok:
            m.rollback()
            sys.exit("ABORT batch starting %d: returned ids do not match the rows sent" % (i // BATCH + 1))
        now = int(time.time())
        mc.execute("INSERT INTO cx_complaints_history (event_type, complaint_id, user_id, date_creation) VALUES "
                   + ",".join(["('Created',%s,%s,%s)"] * n), [v for g in got for v in (g[0], UID, now)])
        m.commit()
        inserted_ids.extend(g[0] for g in got)
        n_done += n
        if (i // BATCH) % 10 == 0 or n_done == len(todo):
            print("batch %02d  +%d  total %d" % (i // BATCH + 1, n, n_done), flush=True)

    # final checks
    mc.execute("SELECT COUNT(*), COUNT(DISTINCT CONCAT(business_parent_products_id,'|',LOWER(TRIM(name)))) FROM cx_complaints WHERE deleted=0")
    total, distinct = mc.fetchone()
    mc.execute("SELECT COUNT(*) FROM cx_complaints_history WHERE event_type='Created' AND complaint_id > %s", (max_complaint_id,))
    hist_new = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_complaints WHERE id > %s AND (name IS NULL OR category_id IS NULL OR business_parent_products_id IS NULL)", (max_complaint_id,))
    nulls = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_view_complaints")
    v_after = mc.fetchone()[0]
    print("after: complaints %d (expected %d) distinct %d, new history %d (expected %d), new nulls %d, view %d (expected %d)"
          % (total, n_before + n_done, distinct, hist_new, n_done, nulls, v_after, v_before + n_done))
    ok = (total == n_before + n_done and distinct == total and hist_new == n_done
          and nulls == 0 and v_after == v_before + n_done)
    with open(os.path.join(BACKUP_DIR, "inserted_complaints_%s.json" % stamp), "w") as f:
        json.dump({"stamp": stamp, "ids": inserted_ids, "count": n_done}, f)
    print("RESULT", "OK" if ok else "CHECK FAILED", "ids saved:", stamp)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
