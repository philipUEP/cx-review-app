"""The CDOC tab: the email complaints logged in the CX - CDOC sheet.

These are NOT reviews. They live in cdoc_complaints, they are read through
v_cdoc_complaints, and this page never touches v_ai_complaints. A complaint
emailed in and a review scraped from Amazon are different evidence with
different provenance, so they are counted and shown apart. Nothing on this page
feeds a review total.

Markup follows the app's own classes (grid, kpi .n/.l, frow, pill, card) so the
page cannot drift into looking like a second product.
"""
import urllib.parse

PAGE_SIZE = 200


def _tup(r):
    """The app's cursor returns dict rows; this page indexes by position."""
    if r is None:
        return None
    return tuple(r.values()) if isinstance(r, dict) else tuple(r)


def _one(cur, sql, args=()):
    cur.execute(sql, args)
    return _tup(cur.fetchone())


def _all(cur, sql, args=()):
    cur.execute(sql, args)
    return [_tup(r) for r in cur.fetchall()]


def _sel(fid, label, name, opts, cur_val):
    out = [f'<div><label for="{fid}">{label}</label><select id="{fid}" name="{name}">',
           '<option value="">All</option>']
    for v, n in opts:
        sel = " selected" if str(cur_val) == str(v) else ""
        out.append(f'<option value="{v}"{sel}>{n}</option>')
    out.append("</select></div>")
    return "".join(out)


def p_cdoc(cur, q, msg, ctx, page, esc):
    tab = (q.get("tab") or "").strip()
    flag = (q.get("flag") or "").strip()
    mapping = (q.get("mapping") or "").strip()
    product = (q.get("product") or "").strip()
    text = (q.get("q") or "").strip()

    where, args = ["1=1"], []
    if tab:
        where.append("tab = %s")
        args.append(tab)
    if flag:
        where.append("flag = %s")
        args.append(flag)
    if mapping:
        where.append("mapping = %s")
        args.append(mapping)
    if product:
        where.append("product = %s")
        args.append(product)
    if text:
        where.append("(complaint_raw LIKE %s OR feedback LIKE %s OR order_id LIKE %s)")
        args += ["%" + text + "%"] * 3
    w = " AND ".join(where)

    tot = _one(cur, f"SELECT COUNT(*) FROM v_cdoc_complaints WHERE {w}", tuple(args))[0]
    by_flag = dict(_all(cur, f"SELECT flag, COUNT(*) FROM v_cdoc_complaints WHERE {w} GROUP BY flag",
                        tuple(args)))
    clean = by_flag.get("clean", 0)
    conflict = by_flag.get("conflict", 0) + by_flag.get("conflict+duplicate", 0)
    dupe = by_flag.get("duplicate", 0) + by_flag.get("conflict+duplicate", 0)
    matched = _one(cur, f"SELECT COUNT(*) FROM v_cdoc_complaints WHERE {w} AND mapping='matched'",
                   tuple(args))[0]

    tabs = [r[0] for r in _all(cur, "SELECT DISTINCT tab FROM v_cdoc_complaints ORDER BY tab")]
    prods = [(r[0], r[0]) for r in _all(cur, "SELECT DISTINCT product FROM v_cdoc_complaints "
                                             "WHERE product<>'' ORDER BY product")]

    rows = _all(cur, f"""SELECT id, tab, source, country, product, complaint_raw, category_raw,
                                our_category, order_id, zd_ticket, flag, mapping, entered_by
                         FROM v_cdoc_complaints WHERE {w}
                         ORDER BY id DESC LIMIT {PAGE_SIZE}""", tuple(args))

    cats = _all(cur, f"""SELECT COALESCE(NULLIF(TRIM(category_raw),''),'(none)') c, COUNT(*)
                         FROM v_cdoc_complaints WHERE {w} GROUP BY c ORDER BY 2 DESC""",
                tuple(args))
    unmapped = _all(cur, f"""SELECT complaint_raw, COUNT(*) FROM v_cdoc_complaints
                             WHERE {w} AND mapping='unmapped' AND complaint_raw<>''
                             GROUP BY complaint_raw ORDER BY 2 DESC LIMIT 12""", tuple(args))

    def kpi(n, label):
        return f'<div class="kpi"><div class="n">{n:,}</div><div class="l">{label}</div></div>'

    def badge(f):
        cls = {"clean": "ok", "conflict": "new", "duplicate": "bad",
               "conflict+duplicate": "bad"}.get(f, "")
        return f'<span class="pill {cls}">{esc(f)}</span>'

    body = [f"""<h1>CDOC entries</h1>
<div class="sub">Complaints logged by the CX team in the <b>CX - CDOC</b> sheet, and by direct
entry. Kept apart from the reviews: nothing here is counted in any review total.</div>
<div class="grid">{kpi(tot, "entries in view")}{kpi(clean, "clean")}
{kpi(conflict, "category clash")}{kpi(dupe, "duplicate")}{kpi(matched, "mapped to a code")}</div>
<form class="filters" method="get" action="/cdoc">
  <div class="frow">
    {_sel("cdoc-tab", "Month", "tab", [(t, t) for t in tabs], tab)}
    {_sel("cdoc-prod", "Product", "product", prods, product)}
    {_sel("cdoc-flag", "State", "flag", [("clean", "clean"),
          ("conflict", "category clash"), ("duplicate", "duplicate")], flag)}
    {_sel("cdoc-map", "Mapping", "mapping", [("matched", "mapped"),
          ("unmapped", "unmapped")], mapping)}
    <div class="fq"><label for="cdoc-q">Search</label>
      <input id="cdoc-q" name="q" value="{esc(text)}" placeholder="complaint or order"></div>
    <div><button class="primary">Filter</button></div>
    <div><a href="/cdoc">clear</a></div>
  </div>
</form>"""]

    if unmapped:
        body.append('<div class="card"><h2>Names with no code yet</h2><div class="sub">The sheet '
                    'records these complaints; our 141 codes have no match. Kept as written, not '
                    'guessed and not merged.</div><table><tr><th>sheet complaint</th>'
                    '<th style="text-align:right">entries</th></tr>')
        for n, c in unmapped:
            body.append(f'<tr><td>{esc(n)}</td><td style="text-align:right">{c:,}</td></tr>')
        body.append("</table></div>")

    body.append('<div class="card"><h2>Categories as the sheet records them</h2><table><tr>'
                '<th>category</th><th style="text-align:right">entries</th></tr>')
    for c, n in cats:
        body.append(f'<tr><td>{esc(c)}</td><td style="text-align:right">{n:,}</td></tr>')
    body.append("</table></div>")

    body.append('<div class="card"><h2>Entries</h2><table><tr>'
                '<th>#</th><th>month</th><th>source</th><th>country</th><th>product</th>'
                '<th>complaint</th><th>category</th><th>order</th><th>ticket</th>'
                '<th>state</th><th>by</th></tr>')
    for (rid, tb, src, ctry, prod, comp, cat, our, order_id, zd, fl, mp, who) in rows:
        catcell = esc(cat)
        if fl.startswith("conflict") and our:
            catcell = f'{esc(cat)} <span class="pill prov">{esc(our)}</span>'
        body.append(
            f'<tr><td>{rid}</td><td>{esc(tb)}</td><td>{esc(src)}</td>'
            f'<td>{esc(ctry)}</td><td class="prod">{esc(prod)}</td><td>{esc(comp)}</td>'
            f'<td>{catcell}</td><td>{esc(order_id)}</td><td>{esc(zd)}</td>'
            f'<td>{badge(fl)}</td><td>{esc(who) or "sheet"}</td></tr>')
    if not rows:
        body.append('<tr><td colspan="11" class="empty">No entries match that filter.</td></tr>')
    body.append("</table>")
    if tot > len(rows):
        body.append(f'<div class="sub" style="padding:10px 12px">Showing the newest '
                    f'{len(rows):,} of {tot:,}. Narrow the filter to see the rest.</div>')
    body.append("</div>")

    return page("CDOC entries", "".join(body), "/cdoc", msg, False, ctx)
