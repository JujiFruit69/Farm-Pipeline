"""
Farm Data API
Read-only FastAPI wrapper around farm.db

Usage:
    pip install fastapi uvicorn
    uvicorn farm_api:app --reload

Then open: http://127.0.0.1:8000/docs

Column names are Beth's FileMaker field names in snake_case
(see the field maps in ingest_farm_db.py).
"""

import sqlite3
from datetime import date, timedelta
from typing import Optional
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware

DB_PATH = "farm.db"

app = FastAPI(
    title="Evergreen Farm API",
    description="Read-only access to the organic farm program database.",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


def get_db():
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)  # read-only
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------------

@app.get("/", tags=["Info"])
def root():
    return {
        "name": "Evergreen Farm API",
        "description": "Read-only farm data. See /docs for all endpoints.",
        "endpoints": [
            "/schedule/this-week",
            "/schedule/upcoming",
            "/harvest/recent",
            "/harvest/totals",
            "/seeds/to-order",
            "/crops",
            "/crops/{crop_id}",
        ]
    }


# ---------------------------------------------------------------------------
# /schedule — planting events (Main Seeding Table)
# ---------------------------------------------------------------------------

SCHEDULE_COLS = """
    p.date,
    p.job,
    c.crop_name,
    c.variety,
    c.category,
    p.location_field,
    p.bed_name,
    p.destination,
    p.rows_per_bed,
    p.spacing,
    p.est_row_feet,
    p.total_amt_to_sow,
    p.pot_up_size_1,
    p.date_harvest_start,
    p.sow_frequency,
    p.field_production_notes,
    p.hgh_production_notes
"""


@app.get("/schedule/this-week", tags=["Schedule"])
def schedule_this_week():
    """All planting jobs (sow, transplant) in the current calendar week."""
    today = date.today()
    week_start = today - timedelta(days=today.weekday())  # Monday
    week_end = week_start + timedelta(days=6)             # Sunday

    conn = get_db()
    rows = conn.execute(f"""
        SELECT {SCHEDULE_COLS}
        FROM planting_events p
        JOIN crops c USING (crop_id)
        WHERE p.date BETWEEN ? AND ?
        ORDER BY p.date, p.job
    """, (week_start.isoformat(), week_end.isoformat())).fetchall()
    conn.close()

    return {
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "count": len(rows),
        "events": [dict(r) for r in rows],
    }


@app.get("/schedule/upcoming", tags=["Schedule"])
def schedule_upcoming(days: int = Query(default=14, ge=1, le=90)):
    """Planting jobs within the next N days (default 14)."""
    today = date.today()
    end = today + timedelta(days=days)

    conn = get_db()
    rows = conn.execute(f"""
        SELECT {SCHEDULE_COLS}
        FROM planting_events p
        JOIN crops c USING (crop_id)
        WHERE p.date BETWEEN ? AND ?
        ORDER BY p.date, p.job
    """, (today.isoformat(), end.isoformat())).fetchall()
    conn.close()

    return {
        "from": today.isoformat(),
        "to": end.isoformat(),
        "count": len(rows),
        "events": [dict(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# /harvest — Harvest Detail
# est_value = harvested amount x crop PricePerUnit, only where the harvest
# unit matches the crop's priced unit. Null otherwise.
# ---------------------------------------------------------------------------

@app.get("/harvest/recent", tags=["Harvest"])
def harvest_recent(days: int = Query(default=30, ge=1, le=365)):
    """Harvest and order records from the last N days (default 30)."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()

    conn = get_db()
    rows = conn.execute("""
        SELECT
            h.date_order_harvest,
            c.crop_name,
            c.variety,
            c.category,
            h.location,
            h.units,
            h.amt_farm_stand_harv,
            h.amt_csa_harv,
            h.amt_other_harv,
            h.amt_for_processing,
            h.sum_distrib_harv,
            h.total_amt_order,
            h.price_per_unit,
            h.price_unit,
            h.est_value,
            h.harvest_note
        FROM harvest_value h
        JOIN crops c USING (crop_id)
        WHERE h.date_order_harvest >= ?
        ORDER BY h.date_order_harvest DESC
    """, (cutoff,)).fetchall()
    conn.close()

    return {
        "since": cutoff,
        "count": len(rows),
        "records": [dict(r) for r in rows],
    }


@app.get("/harvest/totals", tags=["Harvest"])
def harvest_totals(season_year: Optional[int] = None):
    """
    Harvest totals by crop and unit: amount harvested, amount ordered,
    estimated value. Optionally filter by year (e.g. ?season_year=2026).
    """
    where, params = "", ()
    if season_year:
        where, params = "WHERE strftime('%Y', h.date_order_harvest) = ?", (str(season_year),)

    conn = get_db()
    rows = conn.execute(f"""
        SELECT
            c.crop_name,
            c.variety,
            c.category,
            h.units,
            COUNT(*) AS records,
            ROUND(SUM(h.sum_distrib_harv), 2) AS total_harvested,
            ROUND(SUM(h.total_amt_order), 2) AS total_ordered,
            h.price_per_unit,
            h.price_unit,
            ROUND(SUM(h.est_value), 2) AS est_value
        FROM harvest_value h
        JOIN crops c USING (crop_id)
        {where}
        GROUP BY h.crop_id, h.units
        ORDER BY est_value DESC NULLS LAST, total_harvested DESC
    """, params).fetchall()
    conn.close()

    return {
        "season_year": season_year or "all",
        "count": len(rows),
        "totals": [dict(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# /seeds — Seed Planning
# amt_seed_to_order is Beth's cAmtSeedToOrder: positive = seed still to
# order, negative = more on hand than the plan needs.
# ---------------------------------------------------------------------------

@app.get("/seeds/to-order", tags=["Seeds"])
def seeds_to_order(customer: Optional[str] = None):
    """
    Crops where the plan needs more seed than is on hand.
    Optionally filter by customer: 'CSA', 'Campus Market Stand', 'SW WA Food Hub'
    """
    where, params = "", ()
    if customer:
        where, params = "AND sp.customer_name = ?", (customer,)

    conn = get_db()
    rows = conn.execute(f"""
        SELECT
            c.crop_name,
            c.variety,
            c.category,
            sp.customer_name,
            sp.total_seed_needed,
            sp.amt_seed_to_order,
            sp.seed_units,
            sp.date_available_from,
            sp.date_available_to
        FROM seed_planning sp
        JOIN crops c USING (crop_id)
        WHERE sp.amt_seed_to_order > 0 {where}
        ORDER BY sp.amt_seed_to_order DESC
    """, params).fetchall()
    conn.close()

    return {
        "customer_filter": customer or "all",
        "count": len(rows),
        "to_order": [dict(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# /crops — Crop Form
# ---------------------------------------------------------------------------

@app.get("/crops", tags=["Crops"])
def list_crops(
    category: Optional[str] = None,
    organic_only: bool = False,
):
    """Browse the crop catalog. Filter by category (Vegetable, Flower, Herb) and/or organic."""
    query = """
        SELECT crop_id, crop_name, variety, category, type, growth_cycle,
               how_sold, size_or_packed, price_per_unit, organic_yn
        FROM crops
        WHERE 1=1
    """
    params = []
    if organic_only:
        query += " AND organic_yn = 1"
    if category:
        query += " AND category = ?"
        params.append(category)
    query += " ORDER BY category, crop_name, variety"

    conn = get_db()
    rows = conn.execute(query, params).fetchall()
    conn.close()

    return {
        "filters": {"category": category, "organic_only": organic_only},
        "count": len(rows),
        "crops": [dict(r) for r in rows],
    }


@app.get("/crops/{crop_id}", tags=["Crops"])
def get_crop(crop_id: int):
    """
    Full detail for one crop: catalog info, seed inventory, seed purchases,
    upcoming plantings, recent harvests, and seed planning by customer.
    """
    conn = get_db()

    crop = conn.execute("SELECT * FROM crops WHERE crop_id = ?", (crop_id,)).fetchone()
    if not crop:
        conn.close()
        return {"error": f"crop_id {crop_id} not found"}

    inventory = conn.execute("""
        SELECT company_source, date_inventory, packets, packet_volume,
               total_amt_seed, seed_unit, year_seed, seed_shelf_life, notes
        FROM seed_inventory WHERE crop_id = ?
        ORDER BY date_inventory DESC
    """, (crop_id,)).fetchall()

    purchases = conn.execute("""
        SELECT vendor_name, seed_id_1, units, unit_price, total_price,
               date_contacted, date_ordered, order_this, organic_yn
        FROM seed_shopping WHERE crop_id = ?
        ORDER BY date_ordered DESC
    """, (crop_id,)).fetchall()

    upcoming = conn.execute("""
        SELECT date, job, location_field, bed_name, destination,
               est_row_feet, date_harvest_start, field_production_notes
        FROM planting_events
        WHERE crop_id = ? AND date >= date('now')
        ORDER BY date
        LIMIT 10
    """, (crop_id,)).fetchall()

    recent_harvests = conn.execute("""
        SELECT date_order_harvest, location, units, sum_distrib_harv,
               total_amt_order, est_value, harvest_note
        FROM harvest_value
        WHERE crop_id = ?
        ORDER BY date_order_harvest DESC
        LIMIT 10
    """, (crop_id,)).fetchall()

    planning = conn.execute("""
        SELECT customer_name, amt_cust_order_per_week, weeks,
               total_seed_needed, amt_seed_to_order, seed_units,
               date_available_from, date_available_to
        FROM seed_planning
        WHERE crop_id = ?
        ORDER BY customer_name
    """, (crop_id,)).fetchall()

    conn.close()

    return {
        "crop": dict(crop),
        "seed_inventory": [dict(r) for r in inventory],
        "seed_purchases": [dict(r) for r in purchases],
        "upcoming_plantings": [dict(r) for r in upcoming],
        "recent_harvests": [dict(r) for r in recent_harvests],
        "planning": [dict(r) for r in planning],
    }
