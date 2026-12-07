"""Flag every reading, so analysis uses only the good ones and the raw values stay in the warehouse.

Each reading gets one flag, the first that applies:
  missing    no value
  invalid    text that is not a number
  negative   below zero: these meters only count consumption
  implausible  more than MAX_WH_M2_H per square metre of floor in one hour: no building meter delivers that
  spike      more than SPIKE_X times the building's own 99th percentile (of its plausible readings)
  zero       an electricity reading of exactly zero: a whole building never uses nothing
  zero_run   zero for ZERO_RUN_H hours or more in a row on other meters (a chiller off for a night is normal; a day is not)
  daily      the same non-zero value for whole days from midnight (24, 48, ... hours): a daily total spread over the hours,
             fine for daily totals but not hourly analysis
  stuck      the same non-zero value for STUCK_H hours or more in a row otherwise: the meter stopped updating
  site_unit  the whole site's meter is implausible per square metre (a unit conversion error), see SITE_MAX_WH_M2
  ok
"""

from __future__ import annotations

import logging

log = logging.getLogger("bea")

SPIKE_X = 3.0
ZERO_RUN_H = 24
STUCK_H = 24
# A site's median reading per square metre above this cannot be real (Wh per m2 per hour, assumed). Office buildings peak at
# about 100 W/m2 of cooling load; a median above 150 for either meter means the units are wrong.
SITE_MAX_WH_M2 = {"electricity": 150.0, "chilledwater": 150.0}
# No reading can exceed this per square metre of floor in one hour (Wh, assumed): ten times a typical office's peak cooling
# load, and data-centre level for electricity. Added after one building's chilled water read 194,000 Wh/m2 for most of a
# month: sustained faults like that raise the building's own 99th percentile, so the spike test alone missed them.
MAX_WH_M2_H = 1000.0
USABLE_SHARE = 0.75  # a building's meter is used for a year when at least this share of its hours are ok


def flag(con) -> None:
    con.execute(f"""
        create or replace table reading_checked as
        with a as (select building_id, sqm from dim_building),
        p as (select r.meter, r.building_id, quantile_cont(r.kwh, 0.99) p99 from fact_reading r join a using (building_id)
              where r.kwh > 0 and r.kwh * 1000 / a.sqm <= {MAX_WH_M2_H} group by all),
        x as (select r.*, case when kwh is not distinct from lag(kwh) over w then 0 else 1 end chg
              from fact_reading r window w as (partition by meter, building_id order by ts)),
        y as (select *, sum(chg) over (partition by meter, building_id order by ts rows unbounded preceding) run_id from x),
        z as (select *, count(*) over (partition by meter, building_id, run_id) run_len,
                        min(ts) over (partition by meter, building_id, run_id) run_start from y)
        select z.meter, z.building_id, z.ts, z.kwh,
               case when z.raw is null then 'missing'
                    when z.kwh is null then 'invalid'
                    when z.kwh < 0 then 'negative'
                    when z.kwh * 1000 / a.sqm > {MAX_WH_M2_H} then 'implausible'
                    when z.kwh > {SPIKE_X} * p.p99 then 'spike'
                    when z.kwh = 0 and z.meter = 'electricity' then 'zero'
                    when z.kwh = 0 and z.run_len >= {ZERO_RUN_H} then 'zero_run'
                    when z.kwh > 0 and z.run_len >= 24 and z.run_len % 24 = 0 and hour(z.run_start) = 0 then 'daily'
                    when z.kwh > 0 and z.run_len >= {STUCK_H} then 'stuck'
                    else 'ok' end quality
        from z left join p using (meter, building_id) left join a using (building_id)
        order by z.meter, z.building_id, z.ts""")

    # Sites whose meter is implausible per square metre
    con.execute("""
        create or replace table site_check as
        select r.meter, b.site_id, count(distinct r.building_id) buildings, median(r.kwh / b.sqm) * 1000 median_wh_m2
        from reading_checked r join dim_building b using (building_id)
        where r.quality in ('ok', 'implausible') and r.kwh > 0 group by all order by all""")  # a unit error makes most of a site implausible
    limits = " or ".join(f"(meter = '{m}' and median_wh_m2 > {v})" for m, v in SITE_MAX_WH_M2.items())
    bad = con.execute(f"select meter, site_id, median_wh_m2 from site_check where {limits}").fetchall()
    for meter, site, wh in bad:
        log.warning("%s at site %s: median %.0f Wh/m2 per hour, quarantined as a unit error", meter, site, wh)
        con.execute("""update reading_checked set quality = 'site_unit'
                       where meter = ? and quality <> 'missing'
                         and building_id in (select building_id from dim_building where site_id = ?)""", [meter, site])

    con.execute("""
        create or replace table building_coverage as
        select meter, building_id, year(ts)::integer as year, avg((quality = 'ok')::integer) ok_share, count(*) as hours
        from reading_checked group by all order by all""")
    con.execute("""
        create or replace table quality_summary as
        select meter, quality, count(*) as readings, count(*) / sum(count(*)) over (partition by meter) as share
        from reading_checked group by meter, quality order by meter, readings desc""")
    con.execute("create or replace view v_ok as select meter, building_id, ts, kwh from reading_checked where quality = 'ok'")
    for meter, quality, n, share in con.execute("select * from quality_summary").fetchall():
        log.info("%s %-9s %10d  %5.1f%%", meter, quality, n, 100 * share)


def usable(con, meter: str, years: tuple[int, ...], share: float = USABLE_SHARE) -> list[str]:
    """Buildings whose meter has at least `share` good hours in every one of `years`."""
    marks = ",".join("?" * len(years))
    return [r[0] for r in con.execute(f"""
        select building_id from building_coverage where meter = ? and year in ({marks}) and ok_share >= ?
        group by building_id having count(*) = ? order by building_id""", [meter, *years, share, len(years)]).fetchall()]
