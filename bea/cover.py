"""The 16:10 cover picture for the website card: one building's chilled water against the weather, with its change-point fit.

    python -m bea.cover        # needs the warehouse from python -m bea.run
"""

import matplotlib

matplotlib.use("Agg")
import duckdb  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from .run import FIGURES, RESULTS, WAREHOUSE  # noqa: E402


def main() -> None:
    cp = pd.read_csv(RESULTS / "chilled_water_changepoint_2017.csv")
    good = cp[cp.r2 >= 0.75]
    ex = good.sort_values("r2", ascending=False).iloc[len(good) // 4]  # the same typical building as the README figure
    con = duckdb.connect(str(WAREHOUSE), read_only=True)
    con.execute("""
        create temp table wx as
        select site_id, ts::date as day, avg(air_temp) temp from fact_weather group by all""")
    d = con.execute("""
        with d as (select ts::date as day, sum(kwh) * 24.0 / count(*) kwh, count(*) n from reading_checked
                   where quality = 'ok' and meter = 'chilledwater' and building_id = ? and year(ts) = 2017 group by 1)
        select d.kwh, w.temp from d join dim_building b on b.building_id = ? join wx w on w.site_id = b.site_id and w.day = d.day
        where d.n >= 20""", [ex.building_id, ex.building_id]).df()
    fig, ax = plt.subplots(figsize=(8, 5))
    ax.scatter(d.temp, d.kwh / 1000, s=14, color="#8a94a6", alpha=0.8, label="One day, metered")
    t = np.linspace(d.temp.min(), d.temp.max(), 200)
    ax.plot(t, (ex.base + ex.slope * np.maximum(0, t - ex.balance_c)) / 1000, color="#2a6fdb", lw=3,
            label=f"Change-point fit, balance point {ex.balance_c:.1f} °C")
    ax.set(xlabel="Daily mean outdoor temperature, °C", ylabel="Chilled water, MWh per day")
    ax.legend(frameon=False, loc="upper left")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    fig.savefig(FIGURES / "cover.png", dpi=160)


if __name__ == "__main__":
    main()
