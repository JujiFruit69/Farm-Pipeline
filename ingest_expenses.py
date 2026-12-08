#!/usr/bin/env python3
"""
ingest_expenses.py - load Beth's Income and Expense Reports into farm.db

Usage:
    python3 ingest_expenses.py                      # defaults below
    python3 ingest_expenses.py path/to/farm.db report1.xlsx report2.xlsx

Defaults:
    database: ~/FarmExports/farm.db
    reports:  every .xlsx in ~/FarmExports/expense_reports/

What it does:
  - Reads each report (both layouts Beth has sent so far are handled; columns
    are found by header name, not position).
  - Checks that the rows it read add up to the report's own grand total.
    If any report doesn't match, it stops and leaves farm.db untouched.
  - Rebuilds the `expenses` table from scratch each run (the reports are the
    source of truth, same as FileMaker is for the other tables).
  - Fixes dates with an obviously wrong year (e.g. 2006 -> 2026) and flags them.
  - Sorts lines into a subcategory using the keyword rules below. These are a
    first pass: edit the rules and re-run, nothing else needs to change.

Note: ingest_farm_db.py rebuilds farm.db from scratch but copies this table
over from the previous farm.db, so it survives. Re-run this script only when
there are new expense reports.
"""

import glob
import os
import re
import sqlite3
import sys
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta

# ---------------------------------------------------------------------------
# Minimal .xlsx reader (standard library only, nothing to install).
# An .xlsx file is a zip of XML files; this reads the first sheet's cell values.
# ---------------------------------------------------------------------------

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "rel": "http://schemas.openxmlformats.org/package/2006/relationships"}


def _col_index(ref):
    """'C12' -> 2"""
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx_rows(path):
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{NS['m']}}}t")))

        # Locate the first sheet through the workbook's relationships.
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rid = wb.find("m:sheets/m:sheet", NS).get(f"{{{NS['r']}}}id")
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        target = next(r.get("Target") for r in rels.findall("rel:Relationship", NS) if r.get("Id") == rid)
        sheet_path = target.lstrip("/") if target.startswith("/") else "xl/" + target

        rows = []
        for row in ET.fromstring(z.read(sheet_path)).iter(f"{{{NS['m']}}}row"):
            cells = {}
            for c in row.findall("m:c", NS):
                t, v = c.get("t"), c.find("m:v", NS)
                if t == "s":
                    val = shared[int(v.text)]
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(f"{{{NS['m']}}}t"))
                elif v is None:
                    continue
                elif t in ("str", "e"):
                    val = v.text
                elif t == "b":
                    val = v.text == "1"
                else:
                    f = float(v.text)
                    val = int(f) if f.is_integer() else f
                if val == "":
                    continue
                cells[_col_index(c.get("r"))] = val
            if cells:
                rows.append(tuple(cells.get(i) for i in range(max(cells) + 1)))
            else:
                rows.append(())
        return rows


def excel_date(v):
    """Excel stores dates as days since 1899-12-30."""
    if isinstance(v, (int, float)):
        return datetime(1899, 12, 30) + timedelta(days=v)
    return v

DEFAULT_DB = os.path.expanduser("~/FarmExports/farm.db")
DEFAULT_REPORT_DIR = os.path.expanduser("~/FarmExports/expense_reports")

INCOME_CATEGORIES = {"sales", "revenue"}
ANIMAL_CATEGORIES = {"animals"}

# ---------------------------------------------------------------------------
# Keyword rules. First match wins, checked top to bottom. Edit freely.
# ---------------------------------------------------------------------------

# For "supplies" (and a few other mixed categories): what kind of cost it is.
SUPPLY_RULES = [
    ("animal",      r"bravecto|chicken|poultry|layer mash|animal feed|heat bulb"),
    ("amendments",  r"soil|kelp|feather meal|fertilizer|nematode|insect soap|insecticide|compost|innoculant"),
    ("seeds_plants", r"seed|bulbs|tubers|starts"),
    ("propagation", r"heat mats|nursery trays|\btrays\b"),
    ("processing",  r"pectin|sugar"),
    ("market",      r"table cover|table cloth|tent|canopy|cash|mugs, pins|aprons|flag|folding chair|folding table|pamphlet|card holder|plant info cards"),
    ("packaging",   r"\bbags?\b|box|boxes|jar|label|sticker|pouch|container|wrap|deli|hot cups|parchment|tags?\b|stacking|totes|pails"),
    ("irrigation",  r"irrigation|hose|coupling|siphon"),
    ("fuel_oil",    r"fuel|motomix|ethanol free gas|gas cans|motor oil|chain oil|3-in-one oil|\boil\b"),
    ("equipment",   r"harrow|scale|tachometer|carts|seeder|wheelbarrow|sprayer|tractor|leaf blower|hydraulic|v-belt|spark ?plug|hitch|radios"),
    ("building",    r"lumber|concrete|roof|fastener|screws?|hardware|anchors|braces|l straps|poultry wire|net posts|landscape pins|paint|latch"),
    ("office",      r"printer|toner|file folder|calendar|laminat|clipboard|rite-in-the-rain|dry erase|sharpies"),
    ("tools",       r"plier|saw|axe|screwdriver|stapler|broom|scraper|clamps|shop light|tool belt|wedge|brush|dust pan"),
    ("cleaning",    r"soap|isopropyl|vinegar|goo gone|towel"),
    ("general",     r"batteries|hooks|extension cord|straps|buckets|tape|thread"),
]

# For "sales": which channel the money came through.
SALES_CHANNEL_RULES = [
    ("cec_subsidy",   r"food m+iles|fod miles"),
    ("food_hub",      r"food hub"),
    ("transfer_2205", r"organic farm to 2205"),
    ("campus_dept",   r"^g\d"),
    ("adjustment",    r"adjustment"),
    ("market",        r"market"),
    ("on_site",       r"on.?site"),
]

# For "sales": what kind of line it is.
SALES_LINE_RULES = [
    ("produce",    r"produce|salad"),
    ("taxable",    r"taxable"),
    ("over_short", r"\bover\b|\bshort\b"),
]


def classify(text, rules, default):
    t = (text or "").lower()
    for name, pattern in rules:
        if re.search(pattern, t):
            return name
    return default


def fiscal_year(d):
    """College fiscal year: July 1 - June 30, named for the year it ends."""
    return d.year + 1 if d.month >= 7 else d.year


# ---------------------------------------------------------------------------
# Reading one report
# ---------------------------------------------------------------------------

def read_report(path):
    rows = read_xlsx_rows(path)

    header = [str(c).strip() if c is not None else "" for c in rows[0]]
    required = ["Category", "Date", "Description", "Reported Dollars"]
    missing = [h for h in required if h not in header]
    if missing:
        raise ValueError(f"{os.path.basename(path)}: header is missing {missing}. Found: {header}")
    idx = {h: header.index(h) for h in header if h}

    def get(row, name):
        i = idx.get(name)
        return row[i] if i is not None and i < len(row) else None

    records, grand_total = [], None
    for row in rows[1:]:
        if not any(c is not None for c in row):
            continue
        first = row[0]
        # Subtotal / grand total lines ("AccessTotalsReport Total:", "Text26:", "Text24:").
        # Their label isn't always in the first column, so check the first filled cell.
        label = next(c for c in row if c is not None)
        if isinstance(label, str) and (label.startswith("AccessTotalsReport") or label.startswith("Text")):
            if label.startswith("Text24"):
                grand_total = next(c for c in row if isinstance(c, (int, float)))
            continue
        amount = get(row, "Reported Dollars")
        if not isinstance(amount, (int, float)):
            raise ValueError(f"{os.path.basename(path)}: row with no dollar amount: {row}")
        d = excel_date(get(row, "Date"))
        records.append({
            "category": str(first).strip(),
            "date": d if isinstance(d, datetime) else None,
            "document": get(row, "Document"),
            "description": (str(get(row, "Description")).strip() if get(row, "Description") is not None else None),
            "vendor": get(row, "Vendor"),
            "amount": float(amount),
        })

    if grand_total is None:
        raise ValueError(f"{os.path.basename(path)}: no grand total (Text24) line found")
    total = round(sum(r["amount"] for r in records), 2)
    if abs(total - grand_total) > 0.01:
        raise ValueError(f"{os.path.basename(path)}: rows add to {total:,.2f} "
                         f"but the report's grand total is {grand_total:,.2f}")

    # The report's fiscal year = the one most of its dated rows fall in.
    fy = Counter(fiscal_year(r["date"]) for r in records if r["date"]).most_common(1)[0][0]

    for r in records:
        r["source_file"] = os.path.basename(path)
        r["fiscal_year"] = fy
        r["date_fixed"] = 0
        d = r["date"]
        if d and fiscal_year(d) not in (fy, fy + 1) and d.year < fy - 2:
            # Typo'd year (e.g. 2006): keep month/day, put it in the report's fiscal year.
            r["date"] = d.replace(year=fy - 1 if d.month >= 7 else fy)
            r["date_fixed"] = 1
        r["date"] = r["date"].strftime("%Y-%m-%d") if r["date"] else None

        cat = r["category"]
        r["kind"] = "income" if cat in INCOME_CATEGORIES else "expense"
        if cat == "sales":
            r["subcategory"] = classify(r["description"], SALES_CHANNEL_RULES, "farm_stand")
            r["line_type"] = classify(r["description"], SALES_LINE_RULES, None)
        else:
            text = " ".join(str(x) for x in (r["description"], r["vendor"]) if x)
            r["subcategory"] = classify(text, SUPPLY_RULES, "unsorted") if cat in ("supplies", "seeds", "food processing") else None
            r["line_type"] = None
        r["exclude_from_crops"] = int(cat in ANIMAL_CATEGORIES or r["subcategory"] == "animal")

    return records, grand_total, fy


# ---------------------------------------------------------------------------
# Writing to farm.db
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE expenses (
    id                 INTEGER PRIMARY KEY,
    source_file        TEXT NOT NULL,
    fiscal_year        INTEGER NOT NULL,   -- July-June, named for the end year (FY26 = Jul 2025 - Jun 2026)
    kind               TEXT NOT NULL,      -- 'income' or 'expense'
    category           TEXT NOT NULL,      -- Beth's category, as written
    subcategory        TEXT,               -- keyword rules in this script
    line_type          TEXT,               -- sales only: produce / taxable / over_short
    date               TEXT,               -- YYYY-MM-DD; NULL for salary lines
    date_fixed         INTEGER NOT NULL DEFAULT 0,
    document           TEXT,
    description        TEXT,
    vendor             TEXT,
    amount             REAL NOT NULL,      -- as reported: income +, expense -, credits +
    exclude_from_crops INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_expenses_fy_cat ON expenses (fiscal_year, category);
"""

COLS = ["source_file", "fiscal_year", "kind", "category", "subcategory", "line_type", "date",
        "date_fixed", "document", "description", "vendor", "amount", "exclude_from_crops"]


def main():
    args = sys.argv[1:]
    db = args[0] if args else DEFAULT_DB
    reports = args[1:] or sorted(glob.glob(os.path.join(DEFAULT_REPORT_DIR, "*.xlsx")))

    if not os.path.exists(db):
        sys.exit(f"Database not found: {db}")
    if not reports:
        sys.exit(f"No reports given and none found in {DEFAULT_REPORT_DIR}")

    # Read and check every report before touching the database.
    all_records = []
    for path in reports:
        try:
            recs, total, fy = read_report(path)
        except ValueError as e:
            sys.exit(f"STOPPED, farm.db not changed.\n  {e}")
        print(f"OK  {os.path.basename(path)}: {len(recs)} lines, FY{fy % 100}, total {total:,.2f}")
        all_records += recs

    fys = Counter(r["fiscal_year"] for r in all_records)
    if len(fys) != len(set(r["source_file"] for r in all_records)):
        print("WARNING: two reports look like the same fiscal year. Check for duplicates.")

    conn = sqlite3.connect(db)
    try:
        with conn:
            conn.execute("DROP TABLE IF EXISTS expenses")
            conn.executescript(SCHEMA)
            conn.executemany(
                f"INSERT INTO expenses ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                [[r[c] for c in COLS] for r in all_records],
            )
    finally:
        conn.close()

    # Summary
    print(f"\nLoaded {len(all_records)} lines into 'expenses' in {db}")
    for r in all_records:
        if r["date_fixed"]:
            print(f"  date fixed: {r['date']}  {r['description']}  {r['amount']:,.2f}")

    by = defaultdict(float)
    for r in all_records:
        by[(r["fiscal_year"], r["kind"])] += r["amount"]
    print("\nTotals by fiscal year:")
    for fy in sorted(fys):
        inc, exp = by[(fy, "income")], by[(fy, "expense")]
        print(f"  FY{fy % 100}: income {inc:,.2f}  expenses {exp:,.2f}  net {inc + exp:,.2f}")

    unsorted = [r for r in all_records if r["subcategory"] == "unsorted"]
    if unsorted:
        print(f"\n{len(unsorted)} supply lines didn't match a rule (subcategory 'unsorted'):")
        for r in unsorted:
            print(f"  {r['date']}  {r['description']}  {r['amount']:,.2f}")


if __name__ == "__main__":
    main()
