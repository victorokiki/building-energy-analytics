"""Run everything: load, flag, analyse, and write the results and figures.

    python -m bea.run            # data/raw -> data/warehouse.duckdb -> results/, docs/figures/
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from . import analysis as A  # noqa: E402
from . import pipeline, quality  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
WAREHOUSE = ROOT / "data" / "warehouse.duckdb"
RESULTS = ROOT / "results"
FIGURES = ROOT / "docs" / "figures"
log = logging.getLogger("bea")

BLUE, ORANGE, GREY = "#2a6fdb", "#e8833a", "#8a94a6"


def setup_logging() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(ROOT / "logs" / "pipeline.log", encoding="utf-8")):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


def save(fig, name: str) -> None:
    fig.tight_layout()
    fig.savefig(FIGURES / name, dpi=160)
    plt.close(fig)


def main() -> None:
    setup_logging()
    RESULTS.mkdir(exist_ok=True)
    FIGURES.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    con = pipeline.run(RAW, WAREHOUSE)
    quality.flag(con)
    A.weather_filled(con)
    summary: dict = {"quality": {}, "sites_quarantined": []}

    # Data quality
    q = con.execute("select * from quality_summary").df()
    for meter, g in q.groupby("meter"):
        summary["quality"][meter] = {r.quality: {"readings": int(r.readings), "share": round(float(r.share), 4)} for r in g.itertuples()}
    summary["sites_quarantined"] = con.execute("""
        select meter, site_id, buildings, round(median_wh_m2, 1) from site_check
        where median_wh_m2 > 150 order by meter, site_id""").fetchall()
    summary["site_check"] = con.execute("select meter, site_id, buildings, round(median_wh_m2, 1) from site_check order by all").fetchall()
    colours = {"ok": BLUE, "missing": "#c9d1de", "zero": "#f2c14e", "zero_run": "#e8833a", "daily": "#9b7fd1",
               "stuck": "#5b4b8a", "implausible": "#b0306a", "spike": "#d1495b", "site_unit": "#7a1f2b", "negative": "#333333", "invalid": "#999999"}
    fig, ax = plt.subplots(figsize=(7, 3.2))
    seen = set(q.quality)
    for i, meter in enumerate(["electricity", "chilledwater"]):
        g = q[q.meter == meter].set_index("quality")["share"].reindex(list(colours)).fillna(0)
        left = 0.0
        for k, v in g.items():
            ax.barh(i, v * 100, left=left, color=colours[k], edgecolor="white",
                    label=k.replace("_", " ") if i == 0 and k in seen else None)
            left += v * 100
    ax.set_yticks([0, 1], ["Electricity", "Chilled water"])
    ax.set_xlabel("Share of hourly readings, %")
    ax.legend(ncol=5, fontsize=7, loc="upper center", bbox_to_anchor=(0.5, -0.3), frameon=False)
    save(fig, "quality.png")

    # Intensity and baseload
    e = A.eui(con)
    by_use = e.groupby("primary_use").eui_kwh_m2.agg(["count", "median"]).query("count >= 10").sort_values("median")
    summary["eui_2017"] = {"buildings": int(len(e)), "median_kwh_m2": round(float(e.eui_kwh_m2.median()), 1),
                           "by_use": {k: {"buildings": int(r["count"]), "median_kwh_m2": round(float(r["median"]), 1)} for k, r in by_use.iterrows()}}
    fig, ax = plt.subplots(figsize=(7, 3.8))
    uses = list(by_use.index)
    ax.boxplot([e.loc[e.primary_use == u, "eui_kwh_m2"] for u in uses], orientation="horizontal", showfliers=False, tick_labels=uses)
    ax.set_xlabel("Electricity use intensity, 2017, kWh/m²")
    save(fig, "eui_by_use.png")

    b = A.baseload(con)
    summary["baseload_2017"] = {"buildings": int(len(b)), "median_ratio": round(float(b.ratio.median()), 2),
                                "share_above_0_7": round(float((b.ratio > 0.7).mean()), 3)}
    fig, ax = plt.subplots(figsize=(7, 3.2))
    ax.hist(b.ratio.clip(0, 1.2), bins=48, color=BLUE)
    ax.axvline(0.7, color=ORANGE, ls="--")
    ax.set_xlabel("Weekday night use ÷ weekday midday use, offices and schools, 2017")
    ax.set_ylabel("Buildings")
    save(fig, "baseload.png")
    b.sort_values("ratio", ascending=False).to_csv(RESULTS / "baseload_2017.csv", index=False)

    # Weather sensitivity of chilled water
    cp = A.chilled_water_sensitivity(con)
    good = cp[cp.r2 >= 0.75]
    summary["chilled_water_2017"] = {"buildings": int(len(cp)), "r2_at_least_0_75": int(len(good)),
                                     "median_balance_c": round(float(good.balance_c.median()), 1),
                                     "median_slope_wh_m2_k": round(float(good.slope_wh_m2_k.median()), 1)}
    cp.to_csv(RESULTS / "chilled_water_changepoint_2017.csv", index=False)
    ex = good.sort_values("r2", ascending=False).iloc[len(good) // 4]  # a typical good fit, not the best
    d = con.execute("""
        with d as (select ts::date as day, sum(kwh) * 24.0 / count(*) kwh, count(*) n from v_ok
                   where meter = 'chilledwater' and building_id = ? and year(ts) = 2017 group by 1)
        select d.kwh, avg(w.air_temp) temp from d join dim_building b on b.building_id = ? join wx w
        on w.site_id = b.site_id and w.ts::date = d.day where d.n >= 20 group by d.day, d.kwh""", [ex.building_id, ex.building_id]).df()
    fig, axs = plt.subplots(1, 2, figsize=(9, 3.4))
    axs[0].scatter(d.temp, d.kwh / 1000, s=6, color=GREY)
    t = np.linspace(d.temp.min(), d.temp.max(), 100)
    axs[0].plot(t, (ex.base + ex.slope * np.maximum(0, t - ex.balance_c)) / 1000, color=ORANGE)
    axs[0].set(xlabel="Daily mean outdoor temperature, °C", ylabel="Chilled water, MWh/day",
               title=f"One building: balance point {ex.balance_c:.1f} °C, R² {ex.r2:.2f}")
    axs[1].hist(good.balance_c, bins=np.arange(0, 30.5, 1), color=BLUE)
    axs[1].set(xlabel="Balance point, °C", ylabel="Buildings", title=f"{len(good)} buildings with R² ≥ 0.75")
    for a in axs:
        a.title.set_fontsize(9)
    save(fig, "chilled_water_changepoint.png")

    # Forecast 2017 from 2016
    test, scores = A.forecast(con)
    scores.to_csv(RESULTS / "forecast_scores_2017.csv", index=False)
    summary["forecast_2017"] = {
        "buildings": int(len(scores)), "test_hours": int(len(test)),
        **{f"{n}_{k}": v for n in ("baseline", "model") for k, v in {
            "median_cvrmse": round(float(scores[f"{n}_cvrmse"].median()), 3),
            "median_abs_nmbe": round(float(scores[f"{n}_nmbe"].abs().median()), 3),
            "meets_g14": int(A.meets_g14(scores, n).sum())}.items()},
        "whole_set_cvrmse": {n: round(A.cv_rmse(test.kwh.to_numpy(), test[n].to_numpy()), 3) for n in ("baseline", "model")},
    }
    fig, ax = plt.subplots(figsize=(7, 3.2))
    bins = np.linspace(0, 1, 41)
    ax.hist(scores.baseline_cvrmse.clip(0, 1), bins=bins, alpha=0.6, color=GREY, label="Last year's weekly profile")
    ax.hist(scores.model_cvrmse.clip(0, 1), bins=bins, alpha=0.7, color=BLUE, label="Gradient-boosted model")
    ax.axvline(A.G14_CVRMSE, color=ORANGE, ls="--", label=f"ASHRAE Guideline 14 limit, {A.G14_CVRMSE:.0%}")
    ax.set(xlabel="CV(RMSE) of the 2017 hourly forecast, per building", ylabel="Buildings")
    ax.legend(fontsize=8, frameon=False)
    save(fig, "forecast_cvrmse.png")

    runs = A.excess_runs(test)
    keys = dict(con.execute("select building_key, building_id from dim_building").fetchall())
    runs.insert(0, "building_id", runs.building_key.map(keys))
    runs.sort_values("excess_kwh", ascending=False).to_csv(RESULTS / "excess_runs_2017.csv", index=False)
    long_runs = runs[runs.days >= 90]  # most likely a step change in the building or its 2016 record, not an episode
    summary["excess_2017"] = {"buildings": int(runs.building_key.nunique()), "runs": int(len(runs)),
                              "excess_mwh": round(float(runs.excess_kwh.sum()) / 1000, 1),
                              "runs_90_days_or_more": int(len(long_runs)),
                              "excess_mwh_in_runs_under_90_days": round(float(runs[runs.days < 90].excess_kwh.sum()) / 1000, 1)}
    episodes = runs[runs.days <= 60]
    if len(episodes):
        top = episodes.sort_values("excess_kwh", ascending=False).iloc[0]
        g = test[test.building_key == top.building_key].assign(day=lambda x: x.ts.dt.normalize()).groupby("day")[["kwh", "model"]].sum()
        fig, ax = plt.subplots(figsize=(9, 3.2))
        ax.plot(g.index, g.kwh / 1000, color=GREY, lw=1, label="Metered")
        ax.plot(g.index, g.model / 1000, color=BLUE, lw=1, label="Forecast from 2016")
        ax.axvspan(top.start, top.end, color=ORANGE, alpha=0.2, label=f"{top.days} days at {top.ratio:.2f} × forecast")
        ax.set(ylabel="Electricity, MWh/day", title=top.building_id)
        ax.title.set_fontsize(9)
        ax.legend(fontsize=8, frameon=False)
        save(fig, "excess_example.png")

    summary["runtime_s"] = round(time.time() - t0)
    (RESULTS / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    log.info("done in %d s", summary["runtime_s"])


if __name__ == "__main__":
    main()
