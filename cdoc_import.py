#!/usr/bin/env python3
"""Pull the CX CDOC sheet into the app database. Read-only on the sheet.

Three things come across:

  cdoc_complaints      one row per logged complaint (the monthly tabs)
  cdoc_product_issues  the allowed complaint list per product ('Product Issue Source')
  cdoc_products        the product hierarchy ('True Products')

The sheet's complaint vocabulary does not match ours one to one, so each row is
matched to an existing code where a normalised match exists and left unmapped
otherwise. Nothing is guessed: an unmapped name keeps its raw text and waits.

Run:  set -a; . /opt/data/.env; set +a; /opt/data/venvs/gws/bin/python cdoc_import.py
"""
import json
import os
import re
import pymysql
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SID = "10C2fxeOSy2QkdkXgXahwLT9z2dYu6G_TPb_2osrtf3Y"
MONTHS = ["January 2026", "February 2026", "March 2026", "April 2026", "May 2026",
          "June 2026", "July 2026", "August 2026", "September 2026", "October 2026",
          "November 2026", "December 2026"]

raw = json.load(open("/opt/data/google_token.json"))
creds = Credentials(token=raw.get("token"), refresh_token=raw.get("refresh_token"),
                    token_uri=raw.get("token_uri"), client_id=raw.get("client_id"),
                    client_secret=raw.get("client_secret"), scopes=raw.get("scopes"))
sh = build("sheets", "v4", credentials=creds, cache_discovery=False)

DDL = [
    """CREATE TABLE IF NOT EXISTS cdoc_complaints (
         id INT AUTO_INCREMENT PRIMARY KEY,
         tab VARCHAR(40) NOT NULL,
         row_no INT NOT NULL,
         source VARCHAR(40) NULL,
         country VARCHAR(8) NULL,
         product VARCHAR(64) NULL,
         complaint_raw VARCHAR(160) NULL,
         category_raw VARCHAR(60) NULL,
         feedback TEXT NULL,
         order_id VARCHAR(64) NULL,
         zd_ticket VARCHAR(32) NULL,
         attachment VARCHAR(255) NULL,
         valid_flag VARCHAR(16) NULL,
         code VARCHAR(120) NULL,
         mapping ENUM('matched','unmapped') NOT NULL DEFAULT 'unmapped',
         loaded_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
         UNIQUE KEY uq_row (tab, row_no),
         KEY ix_code (code), KEY ix_product (product)
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS cdoc_product_issues (
         id INT AUTO_INCREMENT PRIMARY KEY,
         source_id INT NULL,
         product VARCHAR(64) NOT NULL,
         complaint_name VARCHAR(160) NOT NULL,
         category_name VARCHAR(60) NULL,
         UNIQUE KEY uq_pair (product, complaint_name)
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS cdoc_products (
         id INT PRIMARY KEY,
         name VARCHAR(160) NULL,
         code VARCHAR(64) NULL,
         parent_code VARCHAR(64) NULL,
         parent_id INT NULL,
         brand VARCHAR(80) NULL
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]


def cell(row, i):
    return (row[i].strip() if i < len(row) and row[i] is not None else "")


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def values(tab, rng):
    r = sh.spreadsheets().values().get(spreadsheetId=SID, range="'%s'!%s" % (tab, rng)).execute()
    return r.get("values", [])


def main():
    conn = pymysql.connect(host=os.environ["CXAPP_DB_HOST"], user=os.environ["CXAPP_DB_USER"],
                           password=os.environ["CXAPP_DB_PASSWORD"],
                           database=os.environ["CXAPP_DB_NAME"], read_timeout=120)
    cur = conn.cursor()
    for stmt in DDL:
        cur.execute(stmt)
    conn.commit()

    cur.execute("SELECT code FROM complaint_codes")
    by_norm = {}
    for (c,) in cur.fetchall():
        if c:
            by_norm.setdefault(norm(c), c)

    cur.execute("DELETE FROM cdoc_product_issues")
    rows = values("Product Issue Source", "A1:D4000")[1:]
    pi = [(int(cell(r, 0)) if cell(r, 0).isdigit() else None, cell(r, 1), cell(r, 2), cell(r, 3))
          for r in rows if cell(r, 1) and cell(r, 2)]
    cur.executemany("INSERT IGNORE INTO cdoc_product_issues (source_id,product,complaint_name,category_name) "
                    "VALUES (%s,%s,%s,%s)", pi)

    cur.execute("DELETE FROM cdoc_products")
    rows = values("True Products", "A1:F1500")[1:]
    pr = [(int(cell(r, 0)) if cell(r, 0).isdigit() else 0, cell(r, 1), cell(r, 2), cell(r, 3),
           int(cell(r, 4)) if cell(r, 4).isdigit() else None, cell(r, 5)) for r in rows if cell(r, 2)]
    cur.executemany("INSERT IGNORE INTO cdoc_products (id,name,code,parent_code,parent_id,brand) "
                    "VALUES (%s,%s,%s,%s,%s,%s)", pr)

    total = 0
    for month in MONTHS:
        rows = values(month, "A1:T1000")[1:]
        out = []
        for i, row in enumerate(rows, start=2):
            product, complaint = cell(row, 3), cell(row, 4)
            if not product and not complaint:
                continue
            code = by_norm.get(norm(complaint))
            out.append((month, i, cell(row, 1), cell(row, 2), product, complaint, cell(row, 5),
                        cell(row, 6), cell(row, 7), cell(row, 8), cell(row, 13), cell(row, 14),
                        code, "matched" if code else "unmapped"))
        cur.executemany(
            """INSERT INTO cdoc_complaints
                 (tab,row_no,source,country,product,complaint_raw,category_raw,feedback,
                  order_id,zd_ticket,attachment,valid_flag,code,mapping)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON DUPLICATE KEY UPDATE source=VALUES(source),country=VALUES(country),
                 product=VALUES(product),complaint_raw=VALUES(complaint_raw),
                 category_raw=VALUES(category_raw),feedback=VALUES(feedback),
                 order_id=VALUES(order_id),zd_ticket=VALUES(zd_ticket),
                 attachment=VALUES(attachment),valid_flag=VALUES(valid_flag),
                 code=VALUES(code),mapping=VALUES(mapping)""", out)
        total += len(out)
    conn.commit()

    cur.execute("SELECT COUNT(*), SUM(mapping='matched'), COUNT(DISTINCT product), "
                "COUNT(DISTINCT complaint_raw) FROM cdoc_complaints")
    n, m, prod, names = cur.fetchone()
    cur.execute("SELECT COUNT(*) FROM cdoc_product_issues")
    issues = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM cdoc_products")
    prods = cur.fetchone()[0]
    print("  complaints pulled          : %d" % n)
    print("  auto-matched to a code     : %d (%.1f%%)" % (int(m or 0), 100.0 * int(m or 0) / n if n else 0))
    print("  distinct products          : %d" % prod)
    print("  distinct complaint names   : %d" % names)
    print("  allowed product/complaint pairs: %d" % issues)
    print("  products in the hierarchy  : %d" % prods)
    conn.close()


if __name__ == "__main__":
    main()
