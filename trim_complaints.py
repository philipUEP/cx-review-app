"""Remove the 68,170-row catalog expansion, keeping only the complaint rows the AI tags use.

The insert of 137 labels under all 508 parents made /outer/ 7.46 MB and CXGetAllComplaints
time out, which hangs the legacy Complaints manager. The tags only use 797 of the new rows.
This deletes the other 67,373 rows (and their 'Created' history rows) in batches, keeping
the 797 in use. Nothing in cx_reviews_complaints_rel or _log references a deleted row.

Usage: trim_complaints.py [--dry-run]
"""
import json
import os
import sys

import pymysql

BATCH = 1000
DRY = "--dry-run" in sys.argv


def main():
    m = pymysql.connect(host=os.environ["AMZ_WRITE_HOST"], user=os.environ["AMZ_WRITE_USER"],
                        password=os.environ["AMZ_WRITE_PASSWORD"], database="amzmanager",
                        charset="utf8mb4", autocommit=False, read_timeout=300)
    mc = m.cursor()
    mc.execute("SELECT @@hostname, @@read_only")
    host, ro = mc.fetchone()
    if "mariadb01" not in host or ro != 0:
        sys.exit("ABORT: not the write master")

    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_rel WHERE complaint_id>2889")
    n_tags = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_log WHERE complaint_id>2889")
    n_log = mc.fetchone()[0]
    mc.execute("SELECT DISTINCT complaint_id FROM cx_reviews_complaints_rel WHERE complaint_id>2889")
    used = sorted(r[0] for r in mc.fetchall())
    mc.execute("SELECT id FROM cx_complaints WHERE id>2889 ORDER BY id")
    all_ids = [r[0] for r in mc.fetchall()]
    used_set = set(used)
    drop = [i for i in all_ids if i not in used_set]
    print("new complaints %d, used by tags %d, to delete %d" % (len(all_ids), len(used), len(drop)))
    print("rel rows on new complaints %d, log rows %d" % (n_tags, n_log))

    # safety: every tag row on a new complaint must point at one of the kept ids
    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_rel WHERE complaint_id>2889 AND complaint_id NOT IN (%s)"
               % ",".join(str(x) for x in used))
    orphan = mc.fetchone()[0]
    if orphan:
        sys.exit("ABORT: %d tag rows point at rows outside the used set" % orphan)
    if len(used) != 797:
        sys.exit("ABORT: expected 797 used ids, got %d" % len(used))

    if DRY:
        print("dry run; deleting", len(drop)); return

    mc.execute("SELECT COUNT(*), SUM(deleted=0) FROM cx_complaints")
    before = mc.fetchone()
    mc.execute("SELECT COUNT(*) FROM cx_view_complaints")
    view_before = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_complaints_history")
    hist_before = mc.fetchone()[0]
    print("before: complaints %r  view %d  history %d" % (before, view_before, hist_before))

    with open("/opt/data/backups/deleted_complaints_trim.json", "w") as f:
        json.dump({"ids": drop, "kept_used": used}, f)

    done = 0
    for i in range(0, len(drop), BATCH):
        chunk = drop[i:i + BATCH]
        ph = ",".join(["%s"] * len(chunk))
        mc.execute("START TRANSACTION")
        mc.execute("DELETE FROM cx_complaints_history WHERE complaint_id IN (%s)" % ph, chunk)
        d1 = mc.rowcount
        mc.execute("DELETE FROM cx_complaints WHERE id IN (%s)" % ph, chunk)
        d2 = mc.rowcount
        if d1 != len(chunk) or d2 != len(chunk):
            m.rollback()
            sys.exit("ABORT batch %d: deleted history %d complaints %d expected %d" % (i // BATCH + 1, d1, d2, len(chunk)))
        m.commit()
        done += len(chunk)
        if (i // BATCH) % 10 == 0 or done == len(drop):
            print("batch %02d  deleted %d / %d" % (i // BATCH + 1, done, len(drop)), flush=True)

    mc.execute("SELECT COUNT(*), SUM(deleted=0) FROM cx_complaints")
    after = mc.fetchone()
    mc.execute("SELECT COUNT(*) FROM cx_view_complaints")
    view_after = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_complaints_history")
    hist_after = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_rel")
    rel_after = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_rel WHERE complaint_id>2889")
    tags_after = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_reviews_complaints_rel WHERE tag_source='AI'")
    ai_after = mc.fetchone()[0]
    mc.execute("SELECT COUNT(*) FROM cx_complaints WHERE id>2889 AND deleted=0")
    left_new = mc.fetchone()[0]
    print("after: complaints %r  view %d  history %d  rel %d  AI %d  new live %d"
          % (after, view_after, hist_after, rel_after, ai_after, left_new))
    ok = (after[1] == before[1] - len(drop) and view_after == view_before - len(drop)
          and hist_after == hist_before - len(drop) and rel_after == 591986
          and ai_after == 30000 and tags_after == 8825 and left_new == 797)
    print("RESULT", "OK" if ok else "CHECK FAILED")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
