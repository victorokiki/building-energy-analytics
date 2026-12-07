"""Extract the Building Data Genome 2 meter, weather and metadata files, check them against their contracts, and load them
into a DuckDB warehouse.

The meter files are wide: one row per hour and one column per building. They are unpivoted to one row per building and hour.
Loading is incremental by month: each month of each meter gets a fingerprint of its rows, and a month is loaded again only
when its fingerprint changes. A contract violation stops the pipeline before anything is loaded; values that are merely
suspect are loaded and flagged later by quality.py.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import duckdb

log = logging.getLogger("bea")

METERS = ("electricity", "chilledwater")
MAX_INVALID_SHARE = 0.01  # a file with more text that is not a number than this is rejected

SCHEMA = """
create table if not exists fact_reading(meter varchar, building_id varchar, ts timestamp, kwh double, raw varchar);
create table if not exists load_log(meter varchar, month date, fingerprint ubigint, rows bigint, loaded_at timestamp,
                                    primary key (meter, month));
"""


class ContractError(Exception):
    """The source data breaks a rule the rest of the pipeline relies on."""


def connect(path: Path | str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(path))
    con.execute(SCHEMA)
    return con


def _one(con, sql: str, *params):
    return con.execute(sql, list(params)).fetchone()[0]


def _sql_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace("'", "''")


def load_dimensions(con, raw: Path) -> None:
    """Sites, buildings, meters and hours, rebuilt on every run: they are small."""
    meta = _sql_path(raw / "metadata.csv")
    con.execute(f"create or replace temp table meta as select * from read_csv_auto('{meta}', sample_size=-1)")
    if _one(con, "select count(*) - count(distinct building_id) from meta") or _one(con, "select count(*) from meta where building_id is null"):
        raise ContractError("metadata: building_id must be present and unique")
    bad_area = _one(con, "select count(*) from meta where sqm is null or sqm <= 0")
    if bad_area:
        raise ContractError(f"metadata: {bad_area} buildings have no positive floor area")
    con.execute("""
        create or replace table dim_site as
        select site_id, any_value(timezone) timezone, avg(lat) lat, avg(lng) lng from meta group by site_id order by site_id""")
    con.execute("""
        create or replace table dim_building as
        select row_number() over (order by building_id)::integer building_key, building_id, site_id,
               primaryspaceusage primary_use, sub_primaryspaceusage sub_use, sqm,
               try_cast(yearbuilt as integer) year_built, try_cast(numberoffloors as integer) floors
        from meta order by building_id""")
    con.execute("create or replace table dim_meter as select * from (values ('electricity', 'kWh'), ('chilledwater', 'kWh')) t(meter, unit)")

    weather = _sql_path(raw / "weather.csv")
    con.execute(f"""
        create or replace temp table w as
        select timestamp::timestamp ts, site_id, airTemperature air_temp, dewTemperature dew_temp, windSpeed wind_speed,
               cloudCoverage cloud
        from read_csv_auto('{weather}', sample_size=-1)""")
    if _one(con, "select count(*) from (select site_id, ts from w group by all having count(*) > 1)"):
        raise ContractError("weather: a site has two readings for the same hour")
    unknown = _one(con, "select count(distinct site_id) from w anti join dim_site using (site_id)")
    if unknown:
        raise ContractError(f"weather: {unknown} sites are not in the metadata")
    out_of_range = _one(con, "select count(*) from w where air_temp not between -60 and 60 or dew_temp not between -60 and 60")
    if out_of_range:
        raise ContractError(f"weather: {out_of_range} temperatures outside -60 to 60 °C")
    con.execute("create or replace table fact_weather as select * from w order by site_id, ts")

    con.execute("""
        create or replace table dim_time as
        with bounds as (select min(ts) lo, max(ts) hi from fact_weather)
        select ts, ts::date as date, year(ts)::integer as year, month(ts)::integer as month, hour(ts)::integer as hour,
               isodow(ts)::integer as dow, isodow(ts) >= 6 as is_weekend
        from bounds, generate_series(lo, hi, interval 1 hour) g(ts)""")
    log.info("dimensions: %d sites, %d buildings, %d hours, %d weather readings",
             _one(con, "select count(*) from dim_site"), _one(con, "select count(*) from dim_building"),
             _one(con, "select count(*) from dim_time"), _one(con, "select count(*) from fact_weather"))


def _stage_meter(con, meter: str, path: Path) -> None:
    """Unpivot a wide meter file into a long staging table, reading every value as text so nothing is guessed."""
    p = _sql_path(path)
    con.execute(f"""create or replace temp view wide as
                    select timestamp, coalesce(columns(* exclude timestamp), '') from read_csv('{p}', all_varchar=true)""")
    con.execute("""
        create or replace temp table stage as
        select try_cast(timestamp as timestamp) ts, timestamp ts_text, building_id, nullif(v, '') raw
        from (unpivot wide on columns(* exclude timestamp) into name building_id value v)""")


def _check_stage(con, meter: str) -> None:
    if _one(con, "select count(*) from stage where ts is null"):
        raise ContractError(f"{meter}: timestamps that cannot be read")
    if _one(con, "select count(*) from (select building_id, ts from stage group by all having count(*) > 1)"):
        raise ContractError(f"{meter}: the same hour appears twice")
    hours, span = con.execute("select count(distinct ts), datediff('hour', min(ts), max(ts)) + 1 from stage").fetchone()
    if hours != span:
        raise ContractError(f"{meter}: hours are not continuous ({hours} distinct, {span} expected)")
    unknown = _one(con, "select count(distinct building_id) from stage anti join dim_building using (building_id)")
    if unknown:
        raise ContractError(f"{meter}: {unknown} buildings are not in the metadata")
    present, invalid = con.execute("select count(raw), count(raw) - count(try_cast(raw as double)) from stage").fetchone()
    if present and invalid / present > MAX_INVALID_SHARE:
        raise ContractError(f"{meter}: {invalid} of {present} values are not numbers")


def load_meter(con, meter: str, path: Path) -> list[str]:
    """Load the months of one meter file that are new or have changed. Returns the months loaded."""
    p = _sql_path(path)
    if len(con.execute(f"describe select * from read_csv('{p}', all_varchar=true)").fetchall()) < 2:
        log.warning("%s: no buildings in the file, nothing to load", meter)
        return []
    _stage_meter(con, meter, path)
    _check_stage(con, meter)
    months = con.execute("""
        select date_trunc('month', ts)::date m, bit_xor(hash(building_id, ts, coalesce(raw, ''))) fp, count(*) n
        from stage group by 1 order by 1""").fetchall()
    known = dict(con.execute("select month, fingerprint from load_log where meter = ?", [meter]).fetchall())
    loaded = []
    for month, fp, n in months:
        if known.get(month) == fp:
            continue
        con.execute("begin transaction")
        try:
            con.execute("delete from fact_reading where meter = ? and date_trunc('month', ts)::date = ?", [meter, month])
            con.execute("""insert into fact_reading
                           select ?, building_id, ts, try_cast(raw as double), raw from stage
                           where date_trunc('month', ts)::date = ?""", [meter, month])
            con.execute("insert or replace into load_log values (?, ?, ?, ?, ?)", [meter, month, fp, n, datetime.now()])
            con.execute("commit")
        except Exception:
            con.execute("rollback")
            log.exception("%s %s: load failed, rolled back", meter, month)
            raise
        loaded.append(str(month))
    log.info("%s: %d months loaded, %d unchanged", meter, len(loaded), len(months) - len(loaded))
    return loaded


def run(raw: Path, warehouse: Path | str, meters=METERS) -> duckdb.DuckDBPyConnection:
    con = connect(warehouse)
    load_dimensions(con, raw)
    for meter in meters:
        load_meter(con, meter, raw / f"{meter}.csv")
    return con
