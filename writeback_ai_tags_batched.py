"""Write AI complaint tags into AmzManager's CX tables on the MASTER, in batches,
verifying after every batch before the next one starts.

Checks after each commit:
  - rel AI rows and log AI rows both equal the expected running total
  - total rel rows grew by exactly the AI rows written (no human row touched)
  - no AI review carries a Human tag as well
  - every AI row's complaint belongs to that review's parent
Any failed check stops the run.

Usage: writeback_ai_tags_batched.py [max_batches]
"""
import os
import sys
import time
import pymysql

BATCH = 500
MAXB = int(sys.argv[1]) if len(sys.argv) > 1 else 0

app = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                      password=os.environ["CXAPP_DB_PASSWORD"], database=os.environ["CXAPP_DB_NAME"],
                      charset="utf8mb4")
au = app.cursor(pymysql.cursors.DictCursor)
au.execute("SELECT review_id, parent, final_complaint FROM v_ai_complaints WHERE review_id > 0 ORDER BY review_id")
rows = au.fetchall()

m = pymysql.connect(host=os.environ["AMZ_WRITE_HOST"], user=os.environ["AMZ_WRITE_USER"],
                    password=os.environ["AMZ_WRITE_PASSWORD"], database="amzmanager",
                    charset="utf8mb4", read_timeout=300, autocommit=False)
mc = m.cursor()
mc.execute("SELECT @@hostname, @@read_only")
host, ro = mc.fetchone()
if "mariadb01" not in host or ro != 0:
    sys.exit("ABORT: not the write master")

mc.execute("SELECT review_id FROM cx_reviews_complaints_rel")
tagged = {r[0] for r in mc.fetchall()}
mc.execute("SELECT id, short_name FROM business_parent_products")
pid = {s.lower(): i for i, s in mc.fetchall()}
mc.execute("SELECT id, name, business_parent_products_id FROM cx_complaints WHERE deleted=0")
byp = {}
for cid, name, par in mc.fetchall():
    byp.setdefault((par, name.strip().lower()), []).append(cid)

cands = []
unres = 0
for r in rows:
    if r["review_id"] in tagged:
        continue
    ids = byp.get((pid.get((r["parent"] or "").lower()), (r["final_complaint"] or "").strip().lower()), [])
    if len(ids) != 1:
        unres += 1
        continue
    cands.append((ids[0], r["review_id"]))
print("our rows %d | already tagged %d | to write %d | unresolved %d"
      % (len(rows), len(rows) - unres - len(cands), len(cands), unres), flush=True)

mc.execute("SELECT COUNT(*), COALESCE(SUM(tag_source='AI'),0) FROM cx_reviews_complaints_rel")
tot0, ai0 = mc.fetchone()
mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_log WHERE tag_source='AI'")
log0 = mc.fetchone()[0]
print("start: rel total %d, rel AI %d, log AI %d" % (tot0, ai0, log0), flush=True)

uid = int(os.environ["AMZ_WRITE_UID"])
now = int(time.time())
expected_ai = ai0
expected_log = log0
expected_total = tot0
tot, ai, log = tot0, ai0, log0
batch_no = 0

for i in range(0, len(cands), BATCH):
    if MAXB and batch_no >= MAXB:
        break
    chunk = cands[i:i + BATCH]
    batch_no += 1
    mc.execute("START TRANSACTION")
    # one multi-row statement per table: pymysql.executemany loops per row, which
    # cost ~45s per 500 rows over the network
    n = len(chunk)
    mc.execute("INSERT IGNORE INTO cx_reviews_complaints_rel (complaint_id, review_id, tag_source) VALUES "
               + ",".join(["(%s,%s,'AI')"] * n),
               [v for pair in chunk for v in pair])
    inserted = mc.rowcount
    if inserted != len(chunk):
        m.rollback()
        sys.exit("ABORT batch %d: expected %d rel inserts, got %d" % (batch_no, len(chunk), inserted))
    mc.execute("INSERT INTO cx_reviews_complaints_log "
               "(review_id, user_id, complaint_id, date_updated, action, tag_source) VALUES "
               + ",".join(["(%s,%s,%s,%s,'CXSetComplaint','AI')"] * n),
               [v for cid, rid in chunk for v in (rid, uid, cid, now)])
    m.commit()

    expected_ai += inserted
    expected_log += inserted
    expected_total += inserted

    ids = [rid for cid, rid in chunk]
    ph = ",".join(["%s"] * len(ids))
    mc.execute("SELECT COUNT(*), COALESCE(SUM(tag_source='AI'),0) FROM cx_reviews_complaints_rel")
    tot, ai = mc.fetchone()
    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_log WHERE tag_source='AI'")
    log = mc.fetchone()[0]
    # checks restricted to this batch's 500 reviews so each one stays index-sized
    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_rel WHERE tag_source='Human' "
               "AND review_id IN (%s)" % ph, ids)
    both = mc.fetchone()[0]
    mc.execute("""SELECT COUNT(*) FROM cx_reviews_complaints_rel r
                  JOIN cx_view_reviews v ON v.id=r.review_id
                  JOIN cx_complaints cc ON cc.id=r.complaint_id
                  JOIN business_parent_products bpp ON bpp.id=cc.business_parent_products_id
                  WHERE r.review_id IN (%s) AND r.tag_source='AI'
                    AND (v.parent_shortname IS NULL OR bpp.short_name<>v.parent_shortname)""" % ph, ids)
    wrong_parent = mc.fetchone()[0]

    ok = (ai == expected_ai and log == expected_log and tot == expected_total
          and both == 0 and wrong_parent == 0)
    print("batch %02d  +%d  rel total %d  rel AI %d  log AI %d  both=%d  wrong_parent=%d  %s"
          % (batch_no, inserted, tot, ai, log, both, wrong_parent, "OK" if ok else "CHECK FAILED"),
          flush=True)
    if not ok:
        sys.exit("ABORT after batch %d: verification failed" % batch_no)

print("DONE  batches %d  rel AI %d  log AI %d  rel total %d" % (batch_no, ai, log, tot), flush=True)
