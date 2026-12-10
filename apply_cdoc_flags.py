#!/usr/bin/env python3
"""Flag the two grouping problems in the pulled CDOC data.

Neither is deleted. Both are marked so a count cannot quietly include them:

  dup_key / dup_count     the sheet's own duplicate key
                          (source+country+product+complaint+order+ticket). 62 rows
                          sit in 30 duplicate groups; the sheet flags these itself.

  category_conflict       the sheet's Category Name disagrees with the category our
                          code carries. 118 rows, and they are not random: the same
                          complaint name is filed under a different category in the
                          two systems (Flattening Material vs Quality, Cracked/Damaged
                          Damage vs Material, and so on). One of the two is wrong and
                          that is Chadia's call, not a silent match.

Run after cdoc_import.py. Idempotent.
"""
import os
import pymysql

COLUMNS = [
    "ALTER TABLE cdoc_complaints ADD COLUMN dup_key VARCHAR(255) NULL",
    "ALTER TABLE cdoc_complaints ADD COLUMN dup_count INT NOT NULL DEFAULT 1",
    "ALTER TABLE cdoc_complaints ADD COLUMN category_conflict TINYINT NOT NULL DEFAULT 0",
]


def main():
    conn = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                           password=os.environ["CXAPP_DB_PASSWORD"],
                           database=os.environ["CXAPP_DB_NAME"], read_timeout=120,
                           autocommit=True)
    cur = conn.cursor()
    for stmt in COLUMNS:
        try:
            cur.execute(stmt)
        except Exception as e:
            if "Duplicate column" not in str(e):
                raise
    cur.execute("UPDATE cdoc_complaints SET dup_key="
                "CONCAT_WS('|',source,country,product,complaint_raw,order_id,zd_ticket)")
    cur.execute("UPDATE cdoc_complaints d "
                "JOIN (SELECT dup_key k, COUNT(*) n FROM cdoc_complaints GROUP BY dup_key) t "
                "ON t.k = d.dup_key SET d.dup_count = t.n")
    cur.execute("UPDATE cdoc_complaints d JOIN complaint_codes cc ON cc.code = d.code "
                "SET d.category_conflict = (TRIM(COALESCE(d.category_raw,'')) <> '' "
                "  AND TRIM(COALESCE(cc.category,'')) <> '' "
                "  AND TRIM(d.category_raw) <> TRIM(cc.category))")
    cur.execute("SELECT SUM(dup_count>1), SUM(category_conflict=1), COUNT(*) FROM cdoc_complaints")
    dup, conf, n = cur.fetchone()
    print("  rows             : %d" % n)
    print("  duplicate rows   : %d" % (dup or 0))
    print("  category clashes : %d" % (conf or 0))
    conn.close()


if __name__ == "__main__":
    main()
