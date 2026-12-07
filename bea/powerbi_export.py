"""The tables behind the Power BI report (powerbi/), small enough to keep in the repository.

    python -m bea.powerbi_export        # needs the warehouse and results/ from python -m bea.run

Only readings flagged ok are summed. Everything here is derived from the Building Data Genome 2 data, so it carries the same
CC BY-SA 4.0 licence.
"""

import duckdb
import pandas as pd

from .run import RESULTS, ROOT, WAREHOUSE

OUT = ROOT / "powerbi" / "data"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(WAREHOUSE), read_only=True)

    buildings = con.execute("""
        select b.building_id, b.site_id, coalesce(b.primary_use, 'Unknown') as primary_use, b.sqm, b.year_built,
               max(c.ok_share) filter (where c.meter = 'electricity' and c.year = 2017) as electricity_ok_share_2017,
               max(c.ok_share) filter (where c.meter = 'chilledwater' and c.year = 2017) as chilledwater_ok_share_2017
        from dim_building b left join building_coverage c using (building_id)
        group by all order by b.building_id""").df()
    eui = con.execute("""
        select r.building_id, avg(r.kwh) * 8760 / any_value(b.sqm) as electricity_eui_2017
        from v_ok r join dim_building b using (building_id)
        join building_coverage c on c.building_id = r.building_id and c.meter = 'electricity' and c.year = 2017
        where r.meter = 'electricity' and year(r.ts) = 2017 and c.ok_share >= 0.9 group by r.building_id""").df()
    base = pd.read_csv(RESULTS / "baseload_2017.csv")[["building_id", "ratio"]].rename(columns={"ratio": "night_to_midday_ratio"})
    cp = pd.read_csv(RESULTS / "chilled_water_changepoint_2017.csv")[["building_id", "balance_c", "slope_wh_m2_k", "r2"]]
    cp = cp.rename(columns={"balance_c": "chw_balance_point_c", "slope_wh_m2_k": "chw_slope_wh_m2_k", "r2": "chw_fit_r2"})
    fc = pd.read_csv(RESULTS / "forecast_scores_2017.csv")[["building_id", "baseline_cvrmse", "model_cvrmse", "model_nmbe"]]
    fc["meets_guideline_14"] = ((fc.model_cvrmse <= 0.30) & (fc.model_nmbe.abs() <= 0.10)).map({True: "Yes", False: "No"})
    for t in (eui, base, cp, fc):
        buildings = buildings.merge(t, on="building_id", how="left")
    buildings["year_built"] = buildings["year_built"].astype("Int64")
    buildings.round(4).to_csv(OUT / "buildings.csv", index=False)
    con.execute("""
        select s.site_id, s.timezone, count(b.building_id) as buildings from dim_site s
        left join dim_building b using (site_id) group by all order by s.site_id""").df().to_csv(OUT / "sites.csv", index=False)

    con.execute("""
        select building_id, meter, date_trunc('month', ts)::date as month, sum(kwh) as kwh_ok, count(*) as hours_ok
        from v_ok group by all order by all""").df().round({"kwh_ok": 2}).to_csv(OUT / "monthly.csv", index=False)

    con.execute("""
        with w as (select site_id, ts::date as day, avg(air_temp) as mean_temp_c from fact_weather group by all),
        d as (select b.site_id, r.meter, r.ts::date as day, sum(r.kwh) as kwh_ok, count(distinct r.building_id) as buildings
              from v_ok r join dim_building b using (building_id) group by all)
        select d.*, w.mean_temp_c from d left join w using (site_id, day) order by all""").df().round({"kwh_ok": 2, "mean_temp_c": 2}).to_csv(OUT / "daily_site.csv", index=False)

    con.execute("""
        select r.meter, b.site_id, r.quality, count(*) as readings
        from reading_checked r join dim_building b using (building_id) group by all order by all""").df().to_csv(OUT / "quality.csv", index=False)

    runs = pd.read_csv(RESULTS / "excess_runs_2017.csv").drop(columns=["building_key"])
    runs.round(3).to_csv(OUT / "excess_runs.csv", index=False)
    for f in sorted(OUT.glob("*.csv")):
        print(f.name, sum(1 for _ in open(f, encoding="utf-8")) - 1, "rows", f.stat().st_size // 1024, "KB")


if __name__ == "__main__":
    main()
