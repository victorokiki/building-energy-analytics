"""What the clean readings say: energy use intensity, night-time baseload, how chilled water follows the weather, a 2017
forecast from 2016 (the measurement-and-verification baseline), and buildings that ran well above it for a week or more.
Only readings flagged ok are used, and only buildings with enough of them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from .quality import usable

log = logging.getLogger("bea")

# ASHRAE Guideline 14 calibration limits for hourly models
G14_CVRMSE = 0.30
G14_NMBE = 0.10
EXCESS_RATIO = 1.25  # a day counts as excess when it used this much more than the forecast
EXCESS_DAYS = 7  # for this many days in a row
TRAIN_ROWS = 3_000_000  # random 2016 hours used to train the model, for speed


def weather_filled(con) -> None:
    """Hourly weather for every site and hour; gaps carry the last reading forward (most gaps are one or two hours)."""
    con.execute("""
        create or replace temp table wx as
        select s.site_id, t.ts,
               coalesce(w.air_temp, last_value(w.air_temp ignore nulls) over win) air_temp,
               coalesce(w.dew_temp, last_value(w.dew_temp ignore nulls) over win) dew_temp
        from dim_site s cross join dim_time t left join fact_weather w on w.site_id = s.site_id and w.ts = t.ts
        window win as (partition by s.site_id order by t.ts rows between unbounded preceding and current row)""")


# --- intensity and baseload -------------------------------------------------------------------------------------------

def eui(con, year: int = 2017, share: float = 0.9) -> pd.DataFrame:
    """Yearly electricity per square metre, from the mean of the good hours."""
    ids = usable(con, "electricity", (year,), share)
    con.execute("create or replace temp table ids as select unnest(?) building_id", [ids])
    return con.execute("""
        select r.building_id, b.primary_use, b.sqm, avg(r.kwh) * 24 * 365 / b.sqm eui_kwh_m2
        from v_ok r join ids using (building_id) join dim_building b using (building_id)
        where r.meter = 'electricity' and year(r.ts) = ? group by r.building_id, b.primary_use, b.sqm""", [year]).df()


def baseload(con, year: int = 2017, share: float = 0.9) -> pd.DataFrame:
    """Weekday night (1 to 4 am) over weekday midday (11 am to 3 pm), for offices and schools: how far the building turns down."""
    ids = usable(con, "electricity", (year,), share)
    con.execute("create or replace temp table ids as select unnest(?) building_id", [ids])
    return con.execute("""
        select r.building_id, b.primary_use,
               median(r.kwh) filter (where hour(r.ts) between 1 and 4) as night,
               median(r.kwh) filter (where hour(r.ts) between 11 and 15) as midday,
               night / nullif(midday, 0) as ratio
        from v_ok r join ids using (building_id) join dim_building b using (building_id)
        where r.meter = 'electricity' and year(r.ts) = ? and isodow(r.ts) <= 5
          and b.primary_use in ('Office', 'Education')
        group by r.building_id, b.primary_use having midday > 0""", [year]).df()


# --- weather sensitivity ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ChangePoint:
    base: float  # kWh/day below the balance point
    slope: float  # kWh/day per K above it
    balance_c: float
    r2: float
    cvrmse: float


def fit_cooling_3p(temp: np.ndarray, energy: np.ndarray, grid=np.arange(0.0, 30.01, 0.5)) -> ChangePoint | None:
    """Three-parameter cooling model, E = base + slope * max(0, T - balance), the ASHRAE Guideline 14 / Inverse Modeling
    Toolkit form: least squares at each balance point on the grid, keeping the best one with a positive slope."""
    best = None
    for tb in grid:
        x = np.maximum(0.0, temp - tb)
        if x.max() <= 0:
            continue
        a = np.column_stack([np.ones_like(x), x])
        coef, *_ = np.linalg.lstsq(a, energy, rcond=None)
        if coef[1] <= 0:
            continue
        sse = float(np.sum((energy - a @ coef) ** 2))
        if best is None or sse < best[0]:
            best = (sse, coef, tb)
    if best is None:
        return None
    sse, (b0, b1), tb = best
    sst = float(np.sum((energy - energy.mean()) ** 2))
    n = len(energy)
    return ChangePoint(float(b0), float(b1), float(tb), 1 - sse / sst if sst else 0.0, float(np.sqrt(sse / (n - 3)) / energy.mean()))


def chilled_water_sensitivity(con, year: int = 2017) -> pd.DataFrame:
    """Daily chilled water against the day's mean outdoor temperature, for every building with enough good days."""
    ids = usable(con, "chilledwater", (year,))
    con.execute("create or replace temp table ids as select unnest(?) building_id", [ids])
    daily = con.execute("""
        with d as (select r.building_id, r.ts::date as day, sum(r.kwh) * 24.0 / count(*) kwh, count(*) n
                   from v_ok r join ids using (building_id) where r.meter = 'chilledwater' and year(r.ts) = ? group by 1, 2)
        select d.building_id, d.kwh, avg(w.air_temp) temp
        from d join dim_building b using (building_id) join wx w on w.site_id = b.site_id and w.ts::date = d.day
        where d.n >= 20 group by d.building_id, d.day, d.kwh""", [year]).df()
    rows = []
    sqm = dict(con.execute("select building_id, sqm from dim_building").fetchall())
    for bid, g in daily.groupby("building_id"):
        if len(g) < 200:
            continue
        cp = fit_cooling_3p(g["temp"].to_numpy(), g["kwh"].to_numpy())
        if cp:
            rows.append({"building_id": bid, **cp.__dict__, "slope_wh_m2_k": cp.slope * 1000 / sqm[bid], "days": len(g)})
    return pd.DataFrame(rows)


# --- forecast and measurement and verification ----------------------------------------------------------------------

def cv_rmse(y: np.ndarray, yhat: np.ndarray) -> float:
    return float(np.sqrt(np.mean((y - yhat) ** 2)) / np.mean(y))


def nmbe(y: np.ndarray, yhat: np.ndarray) -> float:
    """Normalised mean bias error, positive when the model under-predicts (ASHRAE Guideline 14 sign)."""
    return float(np.sum(y - yhat) / (len(y) * np.mean(y)))


FEATURES = ["hour", "dow", "month", "air_temp", "dew_temp", "use_code", "log_sqm", "log_profile", "log_mean"]


def forecast_frame(con, ids: list[str]) -> pd.DataFrame:
    """Every good electricity hour of the chosen buildings with its features. The profile (mean by hour of the week) and the
    mean come from 2016 only, so nothing from 2017 leaks into the forecast."""
    con.execute("create or replace temp table ids as select unnest(?) building_id", [ids])
    con.execute("""
        create or replace temp table prof as
        select building_id, isodow(ts) as dow, hour(ts) as hour, avg(kwh) profile
        from v_ok join ids using (building_id) where meter = 'electricity' and year(ts) = 2016 group by 1, 2, 3""")
    con.execute("""
        create or replace temp table bmean as
        select building_id, avg(kwh) mean from v_ok join ids using (building_id)
        where meter = 'electricity' and year(ts) = 2016 group by building_id""")
    return con.execute("""
        select b.building_key, r.ts, year(r.ts) as year, r.kwh, hour(r.ts) as hour, isodow(r.ts) as dow, month(r.ts) as month,
               w.air_temp, w.dew_temp, dense_rank() over (order by b.primary_use) - 1 use_code, ln(b.sqm) log_sqm,
               p.profile, ln(1 + p.profile) log_profile, ln(1 + m.mean) log_mean
        from v_ok r join ids using (building_id) join dim_building b using (building_id)
        join prof p on p.building_id = r.building_id and p.dow = isodow(r.ts) and p.hour = hour(r.ts)
        join bmean m on m.building_id = r.building_id
        join wx w on w.site_id = b.site_id and w.ts = r.ts
        where r.meter = 'electricity' and w.air_temp is not null
        order by b.building_key, r.ts""").df()  # a fixed order, so the random training sample is the same every run


def forecast(con, seed: int = 0) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Train on 2016, predict 2017. Returns the 2017 hours with both predictions, and the per-building scores."""
    ids = usable(con, "electricity", (2016, 2017))
    df = forecast_frame(con, ids)
    train = df[df.year == 2016]
    test = df[df.year == 2017].copy()
    sample = train.sample(min(TRAIN_ROWS, len(train)), random_state=seed)
    model = HistGradientBoostingRegressor(loss="poisson", max_iter=400, learning_rate=0.1, max_leaf_nodes=63,
                                          categorical_features=[FEATURES.index("use_code")], random_state=seed)
    model.fit(sample[FEATURES], sample["kwh"])
    test["model"] = model.predict(test[FEATURES])
    test["baseline"] = test["profile"]
    log.info("forecast: %d buildings, trained on %d of %d hours of 2016, tested on %d hours of 2017",
             len(ids), len(sample), len(train), len(test))
    scores = []
    for key, g in test.groupby("building_key"):
        y = g["kwh"].to_numpy()
        if y.mean() <= 0:
            continue
        row = {"building_key": key, "hours": len(g)}
        for name in ("baseline", "model"):
            row[f"{name}_cvrmse"] = cv_rmse(y, g[name].to_numpy())
            row[f"{name}_nmbe"] = nmbe(y, g[name].to_numpy())
        scores.append(row)
    scores = pd.DataFrame(scores)
    keys = dict(con.execute("select building_key, building_id from dim_building").fetchall())
    scores.insert(0, "building_id", scores.building_key.map(keys))
    return test, scores


def meets_g14(scores: pd.DataFrame, name: str) -> pd.Series:
    return (scores[f"{name}_cvrmse"] <= G14_CVRMSE) & (scores[f"{name}_nmbe"].abs() <= G14_NMBE)


def excess_runs(test: pd.DataFrame, ratio: float = EXCESS_RATIO, days: int = EXCESS_DAYS) -> pd.DataFrame:
    """Stretches of at least `days` consecutive days on which a building used at least `ratio` times its forecast."""
    d = test.assign(day=test.ts.dt.normalize()).groupby(["building_key", "day"]).agg(
        actual=("kwh", "sum"), forecast=("model", "sum"), hours=("kwh", "size")).reset_index()
    d = d[d.hours >= 20]
    d["over"] = d.actual >= ratio * d.forecast
    out = []
    for key, g in d.groupby("building_key"):
        g = g.sort_values("day")
        # a run is a stretch of calendar days that are all over; it breaks at any day that is not over or has too few hours
        breaks = (~g.over).cumsum() + (g.day.diff() != pd.Timedelta(days=1)).cumsum()
        for _, r in g[g.over].groupby(breaks[g.over]):
            if len(r) >= days:
                out.append({"building_key": key, "start": r.day.min().date(), "end": r.day.max().date(), "days": len(r),
                            "excess_kwh": float((r.actual - r.forecast).sum()), "ratio": float(r.actual.sum() / r.forecast.sum())})
    return pd.DataFrame(out, columns=["building_key", "start", "end", "days", "excess_kwh", "ratio"])
