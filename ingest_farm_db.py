"""
Farm FileMaker export -> SQLite ingestion script
Reads Beth's 7 FileMaker Merge exports (.mer) and builds farm.db.

Usage:
    python3 ingest_farm_db.py --export-dir ~/FarmExports --db ~/FarmExports/farm.db

Files expected (either spelling works: "Crop Form.mer" or "Crop_Form.mer"):
    Crop Form.mer
    Seed Inventory Table.mer
    Seed Shopping.mer
    Seed Planning.mer
    Main Seeding Table.mer
    Harvest Detail.mer
    Seeding Records Table.mer

How columns are read:
  - By Beth's FileMaker field name, from the Merge header row. Column order
    doesn't matter.
  - Each farm.db column is Beth's field name in snake_case, so anything in
    farm.db can be traced back to her database (e.g. AmtFarmStandHarv ->
    amt_farm_stand_harv).
  - REQUIRED fields missing -> error, farm.db untouched.
  - Other mapped fields missing -> warning, column left empty.
  - Duplicate field names (from "Move All" pulling in linked tables): the
    first occurrence is used. A table's own fields come first.
  - Rows with no CropID# and none of this table's fields filled are rows
    from linked tables ("Move All"). They're skipped and counted.
  - Nothing is dropped silently. A warning is printed for: a record with
    data but no CropID#, a value that can't be read as a date/number/Y-N,
    a CropID# repeated in Crop Form with different details, and a record
    whose CropID# isn't in Crop Form.

Encoding: tries UTF-8 first, then Mac Roman (FileMaker's Mac default).

Safety:
  - Every file is validated before the database is touched.
  - The new database is built in farm.db.tmp and swapped in only on success.
  - Every run is a full rebuild: FileMaker is the source of truth.
  - This wipes the expenses table. Re-run ingest_expenses.py afterwards.
"""

import argparse
import csv
import io
import os
import sqlite3
import sys
from datetime import datetime


# ---------------------------------------------------------------------------
# Field maps: Beth's field name -> (farm.db column, type)
# Types: int, real, text, date, bool (Y/N)
# ---------------------------------------------------------------------------

CROPS = {
    'CropID#':          ('crop_id', 'int'),
    'CropName':         ('crop_name', 'text'),
    'Variety':          ('variety', 'text'),
    'Category':         ('category', 'text'),
    'Type':             ('type', 'text'),
    'Class':            ('class', 'text'),
    'Form':             ('form', 'text'),
    'Flower Color':     ('flower_color', 'text'),
    'Bouquet Element':  ('bouquet_element', 'text'),
    'GrowthCycle':      ('growth_cycle', 'text'),
    'HowSold':          ('how_sold', 'text'),
    'SizeOrPacked':     ('size_or_packed', 'text'),
    'PricePerUnit':     ('price_per_unit', 'real'),
    'OrganicYN':        ('organic_yn', 'bool'),
    'ReasonNonorganic': ('reason_nonorganic', 'text'),
    'Notes':            ('notes', 'text'),
}

SEED_INVENTORY = {
    'CropID#':       ('crop_id', 'int'),
    'CompanySource': ('company_source', 'text'),
    'DateInventory': ('date_inventory', 'date'),
    '#Packets':      ('packets', 'real'),
    'PacketVolume':  ('packet_volume', 'real'),
    'TotalAmtSeed':  ('total_amt_seed', 'real'),
    'SeedUnit':      ('seed_unit', 'text'),
    'YearSeed':      ('year_seed', 'int'),
    'SeedShelfLife': ('seed_shelf_life', 'int'),
    'OrgYN':         ('org_yn', 'bool'),
    'Notes':         ('notes', 'text'),
}

SEED_SHOPPING = {
    'CropID#':                   ('crop_id', 'int'),
    'VendorName':                ('vendor_name', 'text'),
    'SeedID1':                   ('seed_id_1', 'text'),
    'SeedID2':                   ('seed_id_2', 'text'),
    '#Units':                    ('units', 'real'),
    'UnitPrice':                 ('unit_price', 'real'),
    'cTotalPrice':               ('total_price', 'real'),
    'Date Contacted':            ('date_contacted', 'date'),
    'DateOrdered':               ('date_ordered', 'date'),
    'DateBackordered':           ('date_backordered', 'date'),
    'OrderThis':                 ('order_this', 'text'),
    'OrganicYN':                 ('organic_yn', 'bool'),
    'TreatedYN':                 ('treated_yn', 'bool'),
    'Treatment':                 ('treatment', 'text'),
    'NOP-Compliant Pellet':      ('nop_compliant_pellet', 'bool'),
    'OMRIApproved':              ('omri_approved', 'bool'),
    'WSDAApproved':              ('wsda_approved', 'bool'),
    'ReasonNonorganic':          ('reason_nonorganic', 'text'),
    'ReasonBuyingNonorganic':    ('reason_buying_nonorganic', 'text'),
    'ExplainBuyingNonorganic':   ('explain_buying_nonorganic', 'text'),
    'SeedOrderNote':             ('seed_order_note', 'text'),
}

SEED_PLANNING = {
    'CropID#':             ('crop_id', 'int'),
    'CustomerName':        ('customer_name', 'text'),
    'DateAvailableFrom':   ('date_available_from', 'date'),
    'DateAvailableTo':     ('date_available_to', 'date'),
    'c#Weeks':             ('weeks', 'int'),
    'AmtCustOrderPerWeek': ('amt_cust_order_per_week', 'real'),
    'SizeOrPacked':        ('size_or_packed', 'text'),
    'YieldPerRowFt':       ('yield_per_row_ft', 'real'),
    'cFeetPerYield':       ('feet_per_yield', 'real'),
    'cSupplyNeeded':       ('supply_needed', 'real'),
    'cEstRowFeet':         ('est_row_feet', 'real'),
    'AmtSeedPer100Ft':     ('amt_seed_per_100ft', 'real'),
    'cTotalSeedNeeded':    ('total_seed_needed', 'real'),
    # Positive = seed still to order; negative = more on hand than needed.
    'cAmtSeedToOrder':     ('amt_seed_to_order', 'real'),
    'SeedUnits':           ('seed_units', 'text'),
}

PLANTING_EVENTS = {
    'CropID#':                ('crop_id', 'int'),
    'Date':                   ('date', 'date'),
    'Job':                    ('job', 'text'),
    'Location/Field':         ('location_field', 'text'),
    'BedName':                ('bed_name', 'text'),
    'Destination':            ('destination', 'text'),
    '#RowsPerBed':            ('rows_per_bed', 'int'),
    'Spacing':                ('spacing', 'text'),
    'BedFeet':                ('bed_feet', 'real'),
    'BedWidth':               ('bed_width', 'real'),
    'BedPathWidth BedCenter': ('bed_path_width', 'real'),
    'EstRowFeet':             ('est_row_feet', 'real'),
    'AmtNeedFARM':            ('amt_need_farm', 'real'),
    'AmtNeedSALES':           ('amt_need_sales', 'real'),
    'cTotalAmtToSow':         ('total_amt_to_sow', 'real'),
    'PotUpSize1':             ('pot_up_size_1', 'text'),
    '#UnitsPotUp1':           ('units_pot_up_1', 'real'),
    'PotUpSize2':             ('pot_up_size_2', 'text'),
    '#UnitsPotUp2':           ('units_pot_up_2', 'real'),
    'PotUpSize3':             ('pot_up_size_3', 'text'),
    '#UnitsPotUp3':           ('units_pot_up_3', 'real'),
    'DateSOWN HGH':           ('date_sown_hgh', 'date'),
    'DateHarvestStart':       ('date_harvest_start', 'date'),
    'DateHarvestEnd':         ('date_harvest_end', 'date'),
    'DaysToMaturity':         ('days_to_maturity', 'int'),
    'DaysAdjustFactor':       ('days_adjust_factor', 'int'),
    'DaysToTransplantSowHGH': ('days_to_transplant_sow_hgh', 'int'),
    'SowFrequency':           ('sow_frequency', 'text'),
    'FieldProductionNotes':   ('field_production_notes', 'text'),
    'HGHProductionNotes':     ('hgh_production_notes', 'text'),
}

HARVEST_RECORDS = {
    'CropID#':            ('crop_id', 'int'),
    'DateOrderHarvest':   ('date_order_harvest', 'date'),
    'Location':           ('location', 'text'),
    'Units':              ('units', 'text'),
    'AmtFarmStandHarv':   ('amt_farm_stand_harv', 'real'),
    'AmtFarmStandOrder':  ('amt_farm_stand_order', 'real'),
    'AmtCSAHarv':         ('amt_csa_harv', 'real'),
    'AmtCSAOrder':        ('amt_csa_order', 'real'),
    'AmtOtherHarv':       ('amt_other_harv', 'real'),
    'AmtOtherOrder':      ('amt_other_order', 'real'),
    'AmtForProcessing':   ('amt_for_processing', 'real'),
    'cSumDistribHarv':    ('sum_distrib_harv', 'real'),   # = farm stand + CSA + other harvested
    'cTotalAmtOrder':     ('total_amt_order', 'real'),
    'cEquivalentPounds':  ('equivalent_pounds', 'real'),
    'cEstRowFt':          ('est_row_ft', 'real'),
    'cRowFt':             ('row_ft', 'real'),
    'cPercentRowFtGoal':  ('percent_row_ft_goal', 'real'),
    'HarvestNote':        ('harvest_note', 'text'),
}

SEEDING_RECORDS = {
    'CropID#':              ('crop_id', 'int'),
    'cCropName':            ('crop_name', 'text'),
    'BedName':              ('bed_name', 'text'),
    'Location/Field':       ('location_field', 'text'),
    'Destination':          ('destination', 'text'),
    'DatePropagated':       ('date_propagated', 'date'),
    'DateSownHGH':          ('date_sown_hgh', 'date'),
    'DateSownField':        ('date_sown_field', 'date'),
    'DatePotUp2':           ('date_pot_up_2', 'date'),
    'DatePotUp3':           ('date_pot_up_3', 'date'),
    'DateTransplanted':     ('date_transplanted', 'date'),
    'ActualBedFeet':        ('actual_bed_feet', 'real'),
    'ActualBedWidth':       ('actual_bed_width', 'real'),
    'ActualRowsPerBed':     ('actual_rows_per_bed', 'int'),
    'RowFeet':              ('row_feet', 'real'),
    'cActualRowFeet':       ('actual_row_feet', 'real'),
    'cActualBedSquareFeet': ('actual_bed_square_feet', 'real'),
    'cYieldPerRowFt':       ('yield_per_row_ft', 'real'),
    'cYieldPerBedSquareFt': ('yield_per_bed_square_ft', 'real'),
    '#CullUnits1':          ('cull_units_1', 'real'),
    'CullDate1':            ('cull_date_1', 'date'),
    'CullIssue1':           ('cull_issue_1', 'text'),
    '#CullUnits2':          ('cull_units_2', 'real'),
    'CullDate2':            ('cull_date_2', 'date'),
    'CullIssue2':           ('cull_issue_2', 'text'),
    '#CullUnits3':          ('cull_units_3', 'real'),
    'CullDate3':            ('cull_date_3', 'date'),
    'CullIssue3':           ('cull_issue_3', 'text'),
    '%Shrink':              ('shrink_pct', 'real'),
    'ProductionNotes':      ('production_notes', 'text'),
}

# (export name, farm.db table, field map, required fields)
TABLES = [
    ('Crop Form',             'crops',           CROPS,           ['CropID#', 'CropName']),
    ('Seed Inventory Table',  'seed_inventory',  SEED_INVENTORY,  ['CropID#']),
    ('Seed Shopping',         'seed_shopping',   SEED_SHOPPING,   ['CropID#', 'VendorName']),
    ('Seed Planning',         'seed_planning',   SEED_PLANNING,   ['CropID#']),
    ('Main Seeding Table',    'planting_events', PLANTING_EVENTS, ['CropID#', 'Date', 'Job']),
    ('Harvest Detail',        'harvest_records', HARVEST_RECORDS, ['CropID#', 'DateOrderHarvest', 'Units']),
    ('Seeding Records Table', 'seeding_records', SEEDING_RECORDS, ['CropID#']),
]

SQL_TYPES = {'int': 'INTEGER', 'real': 'REAL', 'text': 'TEXT', 'date': 'TEXT', 'bool': 'INTEGER'}

# Allowed share of non-numeric CropID# values before we call the file broken.
MAX_BAD_ID_RATIO = 0.05


# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

BLANKS = ('', '?', 'N/A')


def parse_date(val):
    """M/D/YYYY or M/D/YY -> ISO date string, else None."""
    val = (val or '').strip()
    if val in BLANKS:
        return None
    for fmt in ('%m/%d/%Y', '%m/%d/%y'):
        try:
            return datetime.strptime(val, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def parse_float(val):
    val = (val or '').strip().replace(',', '').replace('$', '')
    if val in BLANKS:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def parse_int(val):
    f = parse_float(val)
    return int(round(f)) if f is not None else None


def parse_bool(val):
    v = (val or '').strip().upper()
    return 1 if v in ('Y', 'YES') else 0 if v in ('N', 'NO') else None


def clean_text(val):
    """Strip whitespace; FileMaker uses \\x0b for in-field line breaks and
    multi-value separators, so turn those into ", "."""
    cleaned = (val or '').strip().replace('\x0b', ', ')
    return cleaned or None


PARSERS = {'int': parse_int, 'real': parse_float, 'text': clean_text,
           'date': parse_date, 'bool': parse_bool}


def unit_key(val):
    """Normalize a unit for matching harvest units to crop price units:
    'Bunches' -> 'bunch', 'Pounds' -> 'pound', 'Heads' -> 'head'."""
    s = (val or '').strip().lower()
    if s.endswith(('ches', 'shes', 'xes')):
        return s[:-2]
    if s.endswith('s') and not s.endswith('ss'):
        return s[:-1]
    return s or None


# ---------------------------------------------------------------------------
# Reading + validation
# ---------------------------------------------------------------------------

class ExportError(Exception):
    pass


def find_export(export_dir, name):
    """Accept 'Crop Form.mer' or 'Crop_Form.mer'."""
    for candidate in (name, name.replace(' ', '_')):
        path = os.path.join(export_dir, candidate + '.mer')
        if os.path.exists(path):
            return path
    raise ExportError(f"{name}.mer: file is missing from {export_dir}")


def decode(raw, name):
    for enc in ('utf-8-sig', 'mac_roman'):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            pass
    raise ExportError(f"{name}: can't decode file")  # mac_roman decodes anything; safety net


def read_export(path, field_map, required):
    """
    Read and validate one Merge export.
    Returns (records, info): records are dicts of farm.db column -> parsed value.
    Raises ExportError on any problem.
    """
    name = os.path.basename(path)
    with open(path, 'rb') as f:
        text, enc = decode(f.read(), name)

    rows = [r for r in csv.reader(io.StringIO(text, newline='')) if r]
    if not rows:
        raise ExportError(f"{name}: file is empty")

    header = [h.strip() for h in rows[0]]
    data = rows[1:]

    # First occurrence wins for duplicate names
    index = {}
    for i, h in enumerate(header):
        index.setdefault(h, i)

    missing_required = [f for f in required if f not in index]
    if missing_required:
        raise ExportError(
            f"{name}: required field(s) missing: {missing_required}. "
            f"Check the field names in the FileMaker export script."
        )
    missing_optional = [f for f in field_map if f not in index and f not in required]

    bad_rows = [i for i, r in enumerate(data, start=2) if len(r) != len(header)]
    if bad_rows:
        raise ExportError(
            f"{name}: {len(bad_rows)} rows don't match the header width of "
            f"{len(header)} columns (first at line {bad_rows[0]})"
        )

    id_col = index['CropID#']
    ids = [r[id_col].strip() for r in data if r[id_col].strip()]
    if not ids:
        raise ExportError(f"{name}: CropID# is completely empty")
    non_ids = [v for v in ids if parse_int(v) is None]
    if len(non_ids) > len(ids) * MAX_BAD_ID_RATIO:
        raise ExportError(
            f"{name}: CropID# doesn't look like IDs "
            f"({len(non_ids)} of {len(ids)} non-numeric, e.g. {non_ids[:3]})"
        )

    present = [(f, index[f], col, typ) for f, (col, typ) in field_map.items() if f in index]

    records, linked_rows, no_id_lines = [], 0, []
    unreadable = {}   # field -> (count, first few raw values)
    for line, r in enumerate(data, start=2):
        if not r[id_col].strip():
            # A row with any of this table's own fields filled is a real record
            # missing its CropID#. A row with none is from a linked table.
            if any(r[i].strip() not in BLANKS for f, i, _, _ in present if f != 'CropID#'):
                no_id_lines.append(line)
            else:
                linked_rows += 1
            continue
        rec = {}
        for field, i, column, typ in present:
            raw = r[i]
            value = PARSERS[typ](raw)
            # Something was typed but couldn't be read as a date/number/Y-N
            if value is None and raw.strip() not in BLANKS and typ != 'text':
                n, examples = unreadable.get(field, (0, []))
                unreadable[field] = (n + 1, examples + [raw.strip()] if len(examples) < 3 else examples)
            rec[column] = value
        for f, (column, _) in field_map.items():
            rec.setdefault(column, None)
        records.append(rec)

    info = {'encoding': enc, 'linked_rows': linked_rows, 'missing_optional': missing_optional,
            'no_id_lines': no_id_lines, 'unreadable': unreadable}
    return records, info


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def create_table(conn, table, field_map):
    cols = []
    for column, typ in field_map.values():
        if column == 'crop_id':
            continue
        cols.append(f"    {column} {SQL_TYPES[typ]}")
    if table == 'crops':
        head = "    crop_id INTEGER PRIMARY KEY"
        cols.append("    size_key TEXT  -- normalized size_or_packed, for price matching")
    else:
        head = ("    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                "    crop_id INTEGER REFERENCES crops(crop_id)")
        if table == 'harvest_records':
            cols.append("    units_key TEXT  -- normalized units, for price matching")
    conn.execute(f"CREATE TABLE {table} (\n{head},\n" + ",\n".join(cols) + "\n)")


# Estimated value: harvested amount x the crop's PricePerUnit, only when the
# harvest unit matches the crop's priced unit (SizeOrPacked).
HARVEST_VALUE_VIEW = """
CREATE VIEW harvest_value AS
SELECT h.*,
       c.price_per_unit,
       c.size_or_packed AS price_unit,
       CASE WHEN h.units_key = c.size_key AND c.price_per_unit IS NOT NULL
            THEN ROUND(COALESCE(h.sum_distrib_harv, 0) * c.price_per_unit, 2)
       END AS est_value
FROM harvest_records h
JOIN crops c USING (crop_id)
"""


def insert(conn, table, records, warnings):
    if table == 'crops':
        # One row per crop. An identical repeat is dropped quietly; a repeat
        # with different details keeps the first and warns.
        seen, unique, conflicts = {}, [], []
        for rec in records:
            first = seen.get(rec['crop_id'])
            if first is None:
                seen[rec['crop_id']] = rec
                rec['size_key'] = unit_key(rec['size_or_packed'])
                unique.append(rec)
            elif any(first[k] != v for k, v in rec.items() if k != 'size_key'):
                conflicts.append(rec['crop_id'])
        if conflicts:
            warnings.append(f"Crop Form: {len(conflicts)} CropID# values appear more than once with "
                            f"different details; first kept: {conflicts[:10]}")
        records = unique
    elif table == 'harvest_records':
        for rec in records:
            rec['units_key'] = unit_key(rec['units'])

    if not records:
        return 0
    cols = list(records[0].keys())
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
    conn.executemany(sql, [tuple(r[c] for c in cols) for r in records])
    return len(records)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description='Ingest farm FileMaker exports into SQLite')
    parser.add_argument('--export-dir', default='.', help='Directory containing the .mer files')
    parser.add_argument('--db', default='farm.db', help='Output SQLite database path')
    args = parser.parse_args()

    export_dir = os.path.expanduser(args.export_dir)
    db_path = os.path.expanduser(args.db)
    tmp_path = db_path + '.tmp'

    # 1. Validate every file before touching the database
    print("Validating exports...")
    loaded = []
    warnings = []
    try:
        for export, table, field_map, required in TABLES:
            path = find_export(export_dir, export)
            records, info = read_export(path, field_map, required)
            loaded.append((export, table, field_map, records))
            extra = f", {info['linked_rows']} linked-table rows skipped" if info['linked_rows'] else ""
            print(f"  OK  {os.path.basename(path):<28} {len(records):>6} records ({info['encoding']}{extra})")
            if info['missing_optional']:
                warnings.append(f"{export}: not in export, left empty: {info['missing_optional']}")
            if info['no_id_lines']:
                warnings.append(f"{export}: {len(info['no_id_lines'])} records have no CropID# and were "
                                f"skipped (lines {info['no_id_lines'][:10]})")
            for field, (n, examples) in info['unreadable'].items():
                warnings.append(f"{export}: {n} '{field}' values couldn't be read and were left "
                                f"empty, e.g. {examples}")
    except ExportError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        print("farm.db was not changed.", file=sys.stderr)
        sys.exit(1)

    # 2. Build a fresh database in a temp file
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

    print(f"\nBuilding database: {tmp_path}")
    conn = sqlite3.connect(tmp_path)
    try:
        for _, table, field_map, _ in loaded:
            create_table(conn, table, field_map)
        conn.execute(HARVEST_VALUE_VIEW)

        for export, table, _, records in loaded:
            n = insert(conn, table, records, warnings)
            print(f"  {table:<18} {n:>6} rows")

        for _, table, _, _ in loaded:
            if table == 'crops':
                continue
            orphans = conn.execute(f"""
                SELECT COUNT(*) FROM {table}
                WHERE crop_id NOT IN (SELECT crop_id FROM crops)""").fetchone()[0]
            if orphans:
                warnings.append(f"{table}: {orphans} records point to CropID#s not in Crop Form")

        empty = conn.execute("""
            SELECT COUNT(*) FROM harvest_records
            WHERE COALESCE(sum_distrib_harv, 0) = 0 AND COALESCE(total_amt_order, 0) = 0
              AND COALESCE(amt_for_processing, 0) = 0""").fetchone()[0]
        if empty:
            print(f"  note: {empty} Harvest Detail records have no harvest or order amount")

        conn.commit()
    except Exception:
        conn.close()
        os.remove(tmp_path)
        print("ERROR: ingest failed partway. farm.db was not changed.", file=sys.stderr)
        raise
    conn.close()

    # 3. Swap in atomically -- readers never see a half-built database
    os.replace(tmp_path, db_path)

    if warnings:
        print(f"\n{len(warnings)} WARNING(S) -- nothing failed, but check these:")
        for w in warnings:
            print(f"  - {w}")
    print(f"\nDone. Database written to: {db_path}")
    print("Now re-run ingest_expenses.py (this rebuild removed the expenses table).")


if __name__ == '__main__':
    main()
