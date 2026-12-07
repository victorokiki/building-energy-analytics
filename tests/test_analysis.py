"""The analysis methods on cases with known answers."""

import numpy as np
import pandas as pd
import pytest

from bea import analysis as A


def test_change_point_recovers_a_known_building():
    rng = np.random.default_rng(1)
    t = rng.uniform(-5, 32, 365)
    e = 2000 + 150 * np.maximum(0, t - 16.5) + rng.normal(0, 50, t.size)
    cp = A.fit_cooling_3p(t, e)
    assert cp.balance_c == pytest.approx(16.5, abs=0.5)
    assert cp.slope == pytest.approx(150, rel=0.03)
    assert cp.base == pytest.approx(2000, rel=0.02)
    assert cp.r2 > 0.98


def test_change_point_rejects_a_building_that_does_not_follow_the_weather():
    t = np.linspace(-5, 30, 200)
    assert A.fit_cooling_3p(t, 1000 - 10 * t) is None  # use falls as it warms: no positive cooling slope


def test_guideline_14_metrics_by_hand():
    y = np.array([10.0, 20.0, 30.0, 40.0])
    yhat = np.array([12.0, 18.0, 33.0, 37.0])
    # errors 2, -2, 3, -3 (as y - yhat: -2, 2, -3, 3); mean 25
    assert A.cv_rmse(y, yhat) == pytest.approx(np.sqrt((4 + 4 + 9 + 9) / 4) / 25)
    assert A.nmbe(y, yhat) == pytest.approx(0.0)
    assert A.nmbe(y, y - 1) == pytest.approx(4 / (4 * 25))  # under-predicting by 1 everywhere is +4 %


def test_excess_runs_need_consecutive_days():
    days = pd.date_range("2017-03-01", periods=20, freq="D")
    ratio = np.ones(20)
    ratio[2:10] = 1.4  # eight days over: a run
    ratio[12:15] = 1.4  # three days: too short
    hours = pd.DataFrame([(d + pd.Timedelta(hours=h), 1, 10.0 * r, 10.0) for d, r in zip(days, ratio) for h in range(24)],
                         columns=["ts", "building_key", "kwh", "model"])
    runs = A.excess_runs(hours)
    assert len(runs) == 1
    r = runs.iloc[0]
    assert (str(r.start), str(r.end), r.days) == ("2017-03-03", "2017-03-10", 8)
    assert r.excess_kwh == pytest.approx(8 * 24 * 10 * 0.4)


def test_a_missing_day_breaks_a_run():
    days = list(pd.date_range("2017-03-01", periods=10, freq="D"))
    del days[5]  # no readings on 6 March
    hours = pd.DataFrame([(d + pd.Timedelta(hours=h), 1, 14.0, 10.0) for d in days for h in range(24)],
                         columns=["ts", "building_key", "kwh", "model"])
    runs = A.excess_runs(hours, days=5)
    assert list(runs.days) == [5]  # 1-5 March; 7-10 March is only four days
