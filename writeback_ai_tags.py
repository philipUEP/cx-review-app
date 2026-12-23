"""Write AI complaint tags into AmzManager's CX tables on the MASTER.

Rules (agreed with Hager/Ab):
  - Only reviews with no existing tag are written.
  - complaint_id must exist for that review's parent (exact name match).
  - tag_source='AI'; log rows use user_id 1098 and action CXSetComplaint.
  - INSERT IGNORE + one transaction per batch, so a rerun is safe.
Never points at the replica: the script aborts unless the target is mariadb01
and read_only=0.
"""
import os
import sys
import time
import pymysql

BATCH = 500

app = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                      password=os.environ["CXAPP_DB_PASSWORD"], database=os.environ["CXAPP_DB_NAME"],
                      charset="utf8mb4")
au = app.cursor(pymysql.cursors.DictCursor)
au.execute("SELECT review_id, asin, parent, sku, review_date, final_complaint, needs_review "
           "FROM v_ai_complaints WHERE review_id > 0 ORDER BY review_id")
rows = au.fetchall()
print("our rows:", len(rows))

m = pymysql.connect(host=os.environ["AMZ_WRITE_HOST"], user=os.environ["AMZ_WRITE_USER"],
                    password=os.environ["AMZ_WRITE_PASSWORD"], database="amzmanager",
                    charset="utf8mb4", read_timeout=300, autocommit=False)
mc = m.cursor()
mc.execute("SELECT @@hostname, @@read_only")
host, ro = mc.fetchone()
print("target:", host, "read_only:", ro)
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
unres = {}
already = 0
flagged = 0
for r in rows:
    rid = r["review_id"]
    if rid in tagged:
        already += 1
        continue
    ids = byp.get((pid.get((r["parent"] or "").lower()), (r["final_complaint"] or "").strip().lower()), [])
    if len(ids) != 1:
        k = (r["parent"], r["final_complaint"])
        unres[k] = unres.get(k, 0) + 1
        continue
    if int(r["needs_review"] or 0):
        flagged += 1
    cands.append((ids[0], rid))
print("already tagged:", already, "to write:", len(cands), "of which needs_review:", flagged,
      "unresolved:", sum(unres.values()))
if len(sys.argv) > 1:
    cands = cands[:int(sys.argv[1])]
    print("LIMIT mode: writing only", len(cands))

uid = int(os.environ["AMZ_WRITE_UID"])
now = int(time.time())
written = 0
for i in range(0, len(cands), BATCH):
    chunk = cands[i:i + BATCH]
    mc.execute("START TRANSACTION")
    mc.executemany("INSERT IGNORE INTO cx_reviews_complaints_rel (complaint_id, review_id, tag_source) "
                   "VALUES (%s,%s,'AI')", chunk)
    mc.executemany("INSERT INTO cx_reviews_complaints_log "
                   "(review_id, user_id, complaint_id, date_updated, action, tag_source) "
                   "VALUES (%s,%s,%s,%s,'CXSetComplaint','AI')",
                   [(rid, uid, cid, now) for cid, rid in chunk])
    m.commit()
    written += len(chunk)
    if (i // BATCH) % 5 == 0 or written == len(cands):
        print("  wrote", written, "of", len(cands), flush=True)

with open("/opt/data/scratch/ai_write_unresolved.csv", "w") as f:
    f.write("parent,complaint,rows\n")
    for (p, c), n in sorted(unres.items(), key=lambda x: -x[1]):
        f.write('%s,"%s",%d\n' % (p, (c or "").replace('"', '""'), n))

mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_rel WHERE tag_source='AI'")
print("rel AI rows now:", mc.fetchone()[0])
mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_log WHERE tag_source='AI'")
print("log AI rows now:", mc.fetchone()[0])
