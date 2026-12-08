#!/usr/bin/env python3
"""
build_dashboard.py — packs farm.db into ONE self-contained HTML file.

Usage:
    python3 build_dashboard.py                       # uses ~/FarmExports/farm.db
    python3 build_dashboard.py path/to/farm.db       # custom db
    python3 build_dashboard.py farm.db out.html      # custom output

Output (default): ~/Desktop/farm_dashboard_<date>.html
No installs needed: standard-library Python only. The HTML works offline,
double-click to open, no server. Data is a snapshot from build time.
"""
import json, os, sqlite3, sys, datetime

DB  = os.path.expanduser(sys.argv[1] if len(sys.argv) > 1 else "~/FarmExports/farm.db")
OUT = os.path.expanduser(sys.argv[2] if len(sys.argv) > 2 else
      f"~/Desktop/farm_dashboard_{datetime.date.today().isoformat()}.html")

# Display name: "CropName, Variety", else just CropName, else the ID.
NAME = ("COALESCE(NULLIF(TRIM(c.crop_name),'') || COALESCE(', ' || NULLIF(TRIM(c.variety),''), ''), "
        "'Crop ' || c.crop_id)")

# A harvest = a Harvest Detail record with an amount harvested
# (records with only an order amount are left out).
HARVESTED = "h.sum_distrib_harv > 0"

# Each query: id, tab title, one-line explanation, SQL, optional chart spec.
QUERIES = [
    ("overview", "Overview",
     "Snapshot of what the database holds.",
     f"""
     SELECT 'Harvests' AS item, COUNT(*) AS value FROM harvest_records h WHERE {HARVESTED}
     UNION ALL SELECT 'Crops harvested', COUNT(DISTINCT crop_id) FROM harvest_records h WHERE {HARVESTED}
     UNION ALL SELECT 'First harvest', MIN(date_order_harvest) FROM harvest_records h WHERE {HARVESTED}
     UNION ALL SELECT 'Last harvest',  MAX(date_order_harvest) FROM harvest_records h WHERE {HARVESTED}
     UNION ALL SELECT 'Harvest value at list price ($)', ROUND(SUM(est_value)) FROM harvest_value
     UNION ALL SELECT 'Planting jobs', COUNT(*) FROM planting_events
     UNION ALL SELECT 'Crops in catalog', COUNT(*) FROM crops
     UNION ALL SELECT 'Crops with a price', SUM(price_per_unit IS NOT NULL) FROM crops
     """, None),

    ("harvest_by_crop", "Harvest by crop",
     "Harvests grouped by crop and unit. Amounts are only added within the same unit. "
     "Harvest value = amount harvested x the crop's PricePerUnit, only where the harvest "
     "unit matches the unit the crop is priced in. This is not sales: it counts produce that "
     "wasn't sold, and stays until Clover item sales are loaded.",
     f"""
     SELECT {NAME} AS crop, c.category,
            COUNT(*) AS harvests,
            ROUND(SUM(h.sum_distrib_harv),1) AS total_harvested,
            h.units AS unit,
            h.price_per_unit AS price,
            h.price_unit,
            ROUND(SUM(h.est_value),2) AS est_value,
            MIN(h.date_order_harvest) AS first, MAX(h.date_order_harvest) AS last
     FROM harvest_value h JOIN crops c USING (crop_id)
     WHERE {HARVESTED}
     GROUP BY h.crop_id, h.units
     ORDER BY est_value DESC NULLS LAST, harvests DESC
     """, {"type": "bar", "label": "crop", "value": "est_value", "title": "Harvest value at list price, per crop ($)", "top": 15}),

    ("by_channel", "Harvest by channel",
     "Amount harvested for each sales channel, by unit.",
     f"""
     SELECT h.units AS unit,
            ROUND(SUM(h.amt_farm_stand_harv),1) AS farm_stand,
            ROUND(SUM(h.amt_csa_harv),1) AS csa,
            ROUND(SUM(h.amt_other_harv),1) AS other,
            ROUND(SUM(h.amt_for_processing),1) AS for_processing,
            COUNT(*) AS harvests
     FROM harvest_records h
     WHERE {HARVESTED}
     GROUP BY h.units ORDER BY harvests DESC
     """, None),

    ("harvest_by_week", "Harvest timeline",
     "Number of harvests each week (weeks start Monday).",
     f"""
     SELECT date(date_order_harvest, 'weekday 0', '-6 days') AS week_of,
            COUNT(*) AS harvests,
            COUNT(DISTINCT crop_id) AS crops
     FROM harvest_records h
     WHERE date_order_harvest IS NOT NULL AND {HARVESTED}
     GROUP BY week_of ORDER BY week_of
     """, {"type": "column", "label": "week_of", "value": "harvests", "title": "Harvests per week"}),

    ("upcoming", "Upcoming plantings",
     "Planting jobs scheduled on or after the date this file was built.",
     f"""
     SELECT pe.date, pe.job, {NAME} AS crop, pe.location_field AS location,
            pe.bed_name AS bed, pe.est_row_feet AS row_feet
     FROM planting_events pe JOIN crops c USING (crop_id)
     WHERE pe.date >= date('now')
     ORDER BY pe.date
     """, None),

    ("to_order", "Seed to order",
     "Crops where the seed plan needs more than is on hand (Beth's cAmtSeedToOrder above zero).",
     f"""
     SELECT {NAME} AS crop, p.customer_name AS customer,
            p.total_seed_needed AS needed, p.amt_seed_to_order AS to_order,
            p.seed_units AS unit, p.date_available_from AS season_start
     FROM seed_planning p JOIN crops c USING (crop_id)
     WHERE p.amt_seed_to_order > 0
     ORDER BY p.amt_seed_to_order DESC
     """, None),

    ("suppliers", "Suppliers",
     "Seed purchases by vendor, from Seed Shopping. Spent counts only rows with an order date; "
     "'priced, no order date' is money on rows marked to order that have no order date.",
     """
     SELECT vendor_name AS vendor,
            COUNT(*) AS quotes,
            SUM(date_ordered IS NOT NULL) AS ordered,
            COUNT(DISTINCT crop_id) AS different_crops,
            ROUND(SUM(CASE WHEN date_ordered IS NOT NULL THEN total_price END),2) AS total_spent,
            ROUND(SUM(CASE WHEN date_ordered IS NULL AND total_price > 0 THEN total_price END),2)
              AS priced_no_order_date
     FROM seed_shopping
     WHERE vendor_name IS NOT NULL
     GROUP BY vendor_name ORDER BY ordered DESC, quotes DESC
     """, {"type": "bar", "label": "vendor", "value": "ordered", "title": "Orders per vendor", "top": 12}),

    ("catalog", "Crops by category",
     "What the farm grows, how many crops in each category are organic, and how many have a price.",
     """
     SELECT COALESCE(NULLIF(category,''),'(none)') AS category,
            COUNT(*) AS crops, SUM(organic_yn = 1) AS organic,
            SUM(price_per_unit IS NOT NULL) AS priced
     FROM crops GROUP BY category ORDER BY crops DESC
     """, None),

    ("completeness", "Data completeness",
     "How many harvests have each input for a Wiswall-style crop budget. "
     "A harvest only gets a value when its crop has a price in the same unit.",
     f"""
     SELECT 'Amount harvested' AS field, COUNT(*) AS filled, COUNT(*) AS of_total
       FROM harvest_value h WHERE {HARVESTED}
     UNION ALL SELECT 'Unit', SUM(units IS NOT NULL), COUNT(*) FROM harvest_value h WHERE {HARVESTED}
     UNION ALL SELECT 'Location', SUM(location IS NOT NULL), COUNT(*) FROM harvest_value h WHERE {HARVESTED}
     UNION ALL SELECT 'Crop has a price', SUM(price_per_unit IS NOT NULL), COUNT(*) FROM harvest_value h WHERE {HARVESTED}
     UNION ALL SELECT 'Has a harvest value', SUM(est_value IS NOT NULL), COUNT(*) FROM harvest_value h WHERE {HARVESTED}
     """, {"type": "bar", "label": "field", "value": "filled", "max": "of_total", "title": "Inputs filled (of all harvests)"}),
]

RAW_TABLES = ["crops", "harvest_records", "planting_events", "seed_inventory",
              "seed_shopping", "seed_planning", "seeding_records"]


def run(conn, sql):
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description]
    return cols, [list(r) for r in cur.fetchall()]


def main():
    if not os.path.exists(DB):
        sys.exit(f"Can't find {DB}. Pass the path: python3 build_dashboard.py /path/to/farm.db")
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)   # read-only
    out = {"built": datetime.datetime.now().strftime("%B %-d, %Y"), "views": [], "raw": []}
    skipped = []

    for qid, title, desc, sql, chart in QUERIES:
        try:
            cols, rows = run(conn, sql)
            out["views"].append({"id": qid, "title": title, "desc": desc,
                                 "cols": cols, "rows": rows, "chart": chart})
        except sqlite3.Error as e:
            skipped.append(f"{title}: {e}")

    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in RAW_TABLES:
        if t in existing:
            cols, rows = run(conn, f"SELECT * FROM {t}")
            out["raw"].append({"id": "raw_" + t, "title": t, "cols": cols, "rows": rows})

    html = TEMPLATE.replace("__DATA__", json.dumps(out, default=str).replace("</", "<\\/"))
    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(html)

    print(f"Built {OUT}  ({os.path.getsize(OUT)//1024} KB)")
    for v in out["views"]:
        print(f"  {v['title']}: {len(v['rows'])} rows")
    for s in skipped:
        print(f"  SKIPPED {s}")


TEMPLATE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Farm Data Dashboard</title>
<style>
:root{--bg:#f6f5f0;--panel:#fff;--ink:#1f2a1f;--muted:#66705f;--line:#e2e0d6;
--accent:#3f6b3a;--accent-soft:#e3ecdf;--bar:#5a8a52;--warn:#a3471f}
@media (prefers-color-scheme:dark){:root{--bg:#161a15;--panel:#1f241e;--ink:#e6eae1;
--muted:#9aa492;--line:#30372e;--accent:#8fbf82;--accent-soft:#2a3527;--bar:#7aaa6d;--warn:#e08a63}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
header{padding:24px 24px 8px;max-width:1200px;margin:0 auto}
h1{margin:0;font-size:22px}
.sub{color:var(--muted);font-size:13px;margin-top:2px}
.wrap{display:flex;gap:20px;max-width:1200px;margin:0 auto;padding:16px 24px 40px}
nav{flex:0 0 200px}
nav h3{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:16px 8px 6px}
nav button{display:block;width:100%;text-align:left;border:0;background:none;color:var(--ink);
padding:7px 10px;border-radius:6px;cursor:pointer;font:inherit;font-size:14px}
nav button:hover{background:var(--accent-soft)}
nav button.on{background:var(--accent);color:#fff}
main{flex:1;min-width:0;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:20px}
h2{margin:0 0 4px;font-size:18px}
.desc{color:var(--muted);margin:0 0 14px;font-size:14px}
.tools{display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap}
input[type=search]{flex:1;min-width:160px;padding:7px 10px;border:1px solid var(--line);border-radius:6px;
background:var(--bg);color:var(--ink);font:inherit}
.btn{padding:7px 12px;border:1px solid var(--line);border-radius:6px;background:var(--panel);color:var(--ink);cursor:pointer;font:inherit;font-size:13px}
.btn:hover{border-color:var(--accent)}
.count{color:var(--muted);font-size:13px}
.tablewrap{overflow:auto;max-height:65vh;border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{position:sticky;top:0;background:var(--panel);cursor:pointer;user-select:none;font-weight:600}
th:hover{color:var(--accent)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
tr:hover td{background:var(--accent-soft)}
.empty{color:var(--muted);padding:20px;text-align:center}
.chart{margin:4px 0 18px}
.chart h4{margin:0 0 8px;font-size:13px;color:var(--muted);font-weight:600}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px}
.card{border:1px solid var(--line);border-radius:8px;padding:12px}
.card .k{font-size:12px;color:var(--muted)}
.card .v{font-size:22px;font-weight:600;margin-top:2px}
svg text{fill:var(--ink);font-size:11px}
svg .muted{fill:var(--muted)}
footer{max-width:1200px;margin:0 auto;padding:0 24px 30px;color:var(--muted);font-size:12px}
@media (max-width:760px){.wrap{flex-direction:column;padding:12px 16px}nav{flex:none;display:flex;flex-wrap:wrap;gap:4px}
nav h3{width:100%;margin:6px 4px 0}nav button{width:auto}}
</style></head>
<body>
<header><h1>Farm Data Dashboard</h1>
<div class="sub" id="built"></div></header>
<div class="wrap"><nav id="nav"></nav><main id="main"></main></div>
<footer>Read-only snapshot built from the farm's FileMaker exports. Nothing here changes the FileMaker database.</footer>
<script>
const DATA = __DATA__;
const $ = s => document.querySelector(s);
const esc = v => String(v ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const isNum = v => typeof v === "number";
const fmt = v => v === null || v === undefined ? "" :
  isNum(v) ? (Number.isInteger(v) ? v.toLocaleString() : v.toLocaleString(undefined,{maximumFractionDigits:2})) : v;
const pretty = c => c.replace(/_/g," ").replace(/^./, s => s.toUpperCase());

$("#built").textContent = "Data snapshot built " + DATA.built;

const views = [...DATA.views, ...DATA.raw];
let current = null, sortCol = null, sortDir = 1, filter = "";

function buildNav(){
  const nav = $("#nav");
  nav.innerHTML = "<h3>Summaries</h3>" +
    DATA.views.map(v => `<button data-id="${v.id}">${esc(v.title)}</button>`).join("") +
    (DATA.raw.length ? "<h3>Raw tables</h3>" + DATA.raw.map(v => `<button data-id="${v.id}">${esc(v.title)}</button>`).join("") : "");
  nav.onclick = e => { const b = e.target.closest("button"); if (b) show(b.dataset.id); };
}

function show(id){
  current = views.find(v => v.id === id); sortCol = null; sortDir = 1; filter = "";
  document.querySelectorAll("#nav button").forEach(b => b.classList.toggle("on", b.dataset.id === id));
  try { history.replaceState(null, "", "#" + id); } catch(e) {}
  render();
}

function rowsFor(v){
  let rows = v.rows;
  if (filter){ const f = filter.toLowerCase(); rows = rows.filter(r => r.some(x => String(x ?? "").toLowerCase().includes(f))); }
  if (sortCol !== null){
    rows = [...rows].sort((a,b) => { const x=a[sortCol], y=b[sortCol];
      if (x===null||x==="") return 1; if (y===null||y==="") return -1;
      return (isNum(x)&&isNum(y) ? x-y : String(x).localeCompare(String(y), undefined, {numeric:true})) * sortDir; });
  }
  return rows;
}

function render(){
  const v = current, m = $("#main");
  if (v.id === "overview"){
    m.innerHTML = `<h2>${esc(v.title)}</h2><p class="desc">${esc(v.desc)}</p>
      <div class="cards">${v.rows.map(r => `<div class="card"><div class="k">${esc(r[0])}</div><div class="v">${esc(fmt(r[1]))}</div></div>`).join("")}</div>`;
    return;
  }
  m.innerHTML = `<h2>${esc(v.title)}</h2>${v.desc ? `<p class="desc">${esc(v.desc)}</p>` : ""}
    <div id="chart"></div>
    <div class="tools"><input type="search" id="q" placeholder="Filter rows…" value="${esc(filter)}">
      <span class="count" id="count"></span><button class="btn" id="csv">Download CSV</button></div>
    <div class="tablewrap" id="tw"></div>`;
  if (v.chart && v.rows.length) $("#chart").innerHTML = chart(v);
  $("#q").oninput = e => { filter = e.target.value; drawTable(); };
  $("#csv").onclick = () => downloadCSV(v);
  drawTable();
}

function drawTable(){
  const v = current, rows = rowsFor(v);
  const numeric = v.cols.map((_,i) => v.rows.some(r => isNum(r[i])) && v.rows.every(r => r[i]===null||r[i]===""||isNum(r[i])));
  $("#count").textContent = `${rows.length.toLocaleString()} of ${v.rows.length.toLocaleString()} rows`;
  if (!v.rows.length){ $("#tw").innerHTML = `<div class="empty">No rows.</div>`; return; }
  const head = v.cols.map((c,i) => `<th data-i="${i}" class="${numeric[i]?"num":""}">${esc(pretty(c))}${sortCol===i?(sortDir>0?" ▲":" ▼"):""}</th>`).join("");
  const body = rows.slice(0, 3000).map(r => "<tr>" + r.map((x,i) => `<td class="${numeric[i]?"num":""}">${esc(fmt(x))}</td>`).join("") + "</tr>").join("");
  $("#tw").innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
  $("#tw thead").onclick = e => { const th = e.target.closest("th"); if (!th) return;
    const i = +th.dataset.i; sortDir = sortCol===i ? -sortDir : (numeric[i] ? -1 : 1); sortCol = i; drawTable(); };
}

function chart(v){
  const c = v.chart, li = v.cols.indexOf(c.label), vi = v.cols.indexOf(c.value), mi = c.max ? v.cols.indexOf(c.max) : -1;
  if (li < 0 || vi < 0) return "";
  if (c.type === "column") return columnChart(v, li, vi, c.title);
  let rows = v.rows.filter(r => isNum(r[vi]));
  if (mi < 0){  // merge duplicate labels (same crop in two units)
    const m = new Map(); rows.forEach(r => { const k = r[li]; const o = m.get(k);
      if (o) o[vi] += r[vi]; else m.set(k, [...r]); }); rows = [...m.values()];
  }
  if (c.top) rows = [...rows].sort((a,b) => b[vi]-a[vi]).slice(0, c.top);
  const max = mi >= 0 ? Math.max(...rows.map(r => r[mi] || 0)) : Math.max(...rows.map(r => r[vi]), 1);
  const rowH = 22, labW = 190, W = 640, barW = W - labW - 60, H = rows.length * rowH + 4;
  const bars = rows.map((r,i) => { const w = Math.max(1, barW * r[vi] / (max || 1)), y = i*rowH;
    const track = mi >= 0 ? `<rect x="${labW}" y="${y+4}" width="${barW}" height="${rowH-8}" rx="3" fill="var(--accent-soft)"/>` : "";
    return `${track}<text x="${labW-8}" y="${y+rowH/2+4}" text-anchor="end">${esc(String(r[li]).slice(0,28))}</text>
      <rect x="${labW}" y="${y+4}" width="${w}" height="${rowH-8}" rx="3" fill="var(--bar)"/>
      <text class="muted" x="${labW+w+6}" y="${y+rowH/2+4}">${fmt(r[vi])}${mi>=0?" / "+fmt(r[mi]):""}</text>`; }).join("");
  return `<div class="chart"><h4>${esc(c.title)}${c.top && v.rows.length > c.top ? ` (top ${c.top})` : ""}</h4>
    <svg viewBox="0 0 ${W} ${H}" width="100%" style="max-width:${W}px" role="img" aria-label="${esc(c.title)}">${bars}</svg></div>`;
}

function columnChart(v, li, vi, title){
  const rows = v.rows.filter(r => isNum(r[vi])), max = Math.max(...rows.map(r => r[vi]), 1);
  const W = 640, H = 180, padL = 30, padB = 34, gap = 3, n = rows.length;
  const bw = Math.max(2, (W - padL) / n - gap), ph = H - padB - 10;
  const ticks = [0, Math.round(max/2), max].map(t => { const y = 10 + ph - ph*t/max;
    return `<line x1="${padL}" x2="${W}" y1="${y}" y2="${y}" stroke="var(--line)"/><text class="muted" x="${padL-6}" y="${y+4}" text-anchor="end">${t}</text>`; }).join("");
  const every = Math.ceil(n / 8);
  const bars = rows.map((r,i) => { const h = ph * r[vi] / max, x = padL + i*(bw+gap);
    const lab = i % every === 0 ? `<text class="muted" x="${x+bw/2}" y="${H-padB+16}" text-anchor="middle">${esc(String(r[li]).slice(5))}</text>` : "";
    return `<rect x="${x}" y="${10+ph-h}" width="${bw}" height="${h}" rx="2" fill="var(--bar)"><title>Week of ${esc(r[li])}: ${r[vi]}</title></rect>${lab}`; }).join("");
  return `<div class="chart"><h4>${esc(title)}</h4><svg viewBox="0 0 ${W} ${H}" width="100%" style="max-width:${W}px" role="img" aria-label="${esc(title)}">${ticks}${bars}</svg></div>`;
}

function downloadCSV(v){
  const q = x => { const s = String(x ?? ""); return /[",\n]/.test(s) ? '"' + s.replace(/"/g,'""') + '"' : s; };
  const csv = [v.cols.map(q).join(","), ...rowsFor(v).map(r => r.map(q).join(","))].join("\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([csv], {type:"text/csv"}));
  a.download = v.title.replace(/\W+/g,"_").toLowerCase() + ".csv"; a.click();
}

buildNav();
const start = location.hash.slice(1);
show(views.some(v => v.id === start) ? start : "overview");
</script></body></html>"""

if __name__ == "__main__":
    main()
