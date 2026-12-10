#!/usr/bin/env python3
"""Define the CDOC side of the app as its own view.

The sheet entries are NOT part of the review corpus. They live in
cdoc_complaints, they are read through v_cdoc_complaints, and nothing joins them
to v_ai_complaints. A complaint logged by email and a review are different
evidence with different provenance, so they are counted and displayed apart.

flag
  clean             nothing to resolve
  duplicate         same source, country, product, complaint, order and ticket as
                    another row (62 rows)
  conflict          the sheet's category disagrees with the category our code
                    carries (118 rows)
  conflict+duplicate both at once

conflict_tier
  systematic        the same complaint name clashes on 10 or more rows, so the two
                    taxonomies genuinely disagree (4 names, 109 rows)
  isolated          a one-off, most likely an entry slip in the sheet (8 names, 9 rows)

Run after cdoc_import.py and apply_cdoc_flags.py. Idempotent.
"""
import os
import pymysql

VIEW = """
CREATE OR REPLACE VIEW v_cdoc_complaints AS
SELECT d.id, d.tab, d.row_no, d.source, d.country, d.product, d.complaint_raw, d.category_raw,
       d.code, cc.category AS our_category,
       d.feedback, d.order_id, d.zd_ticket, d.attachment, d.valid_flag, d.entered_by,
       d.mapping, d.dup_count, d.category_conflict,
       CASE WHEN d.category_conflict=1 AND d.dup_count>1 THEN 'conflict+duplicate'
            WHEN d.category_conflict=1 THEN 'conflict'
            WHEN d.dup_count>1 THEN 'duplicate'
            ELSE 'clean' END AS flag,
       CASE WHEN d.category_conflict=1 THEN
            (SELECT CASE WHEN COUNT(*)>1 THEN 'systematic' ELSE 'isolated' END
               FROM cdoc_complaints x
              WHERE x.complaint_raw=d.complaint_raw AND x.category_conflict=1)
            ELSE NULL END AS conflict_tier,
       d.loaded_at
FROM cdoc_complaints d
LEFT JOIN complaint_codes cc ON cc.code = d.code
"""


def main():
    conn = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                           password=os.environ["CXAPP_DB_PASSWORD"],
                           database=os.environ["CXAPP_DB_NAME"], read_timeout=120,
                           autocommit=True)
    cur = conn.cursor()
    cur.execute(VIEW)
    cur.execute("SELECT flag, COUNT(*) FROM v_cdoc_complaints GROUP BY flag ORDER BY 2 DESC")
    print("  v_cdoc_complaints:", dict(cur.fetchall()))
    conn.close()


if __name__ == "__main__":
    main()
