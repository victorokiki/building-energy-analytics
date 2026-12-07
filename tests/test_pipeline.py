"""The loader on small made-up files: contracts, incremental months, and the quality flags."""

import csv
from datetime import datetime, timedelta

import pytest

from bea import pipeline, quality

START = datetime(2016, 1, 31)  # 72 hours from here cross into February
HOURS = 72


def write_wide(path, columns: dict[str, list], start=START, hours=HOURS, timestamps=None):
    ts = timestamps or [start + timedelta(hours=h) for h in range(hours)]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", *columns])
        for i, t in enumerate(ts):
            w.writerow([t.strftime("%Y-%m-%d %H:%M:%S"), *["" if v[i] is None else v[i] for v in columns.values()]])


def write_raw(raw, elec: dict, chw: dict | None = None, extra_meta=(), sqm: dict | None = None):
    raw.mkdir(exist_ok=True)
    buildings = sorted(set(elec) | set(chw or {}) | set(extra_meta))
    with open(raw / "metadata.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["building_id", "site_id", "primaryspaceusage", "sub_primaryspaceusage", "sqm", "timezone", "lat", "lng",
                    "yearbuilt", "numberoffloors"])
        for b in buildings:
            w.writerow([b, b.split("_")[0], "Office", "Office", (sqm or {}).get(b, 1000), "US/Pacific", 49.0, -123.0, 2000, 3])
    with open(raw / "weather.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "site_id", "airTemperature", "cloudCoverage", "dewTemperature", "precipDepth1HR",
                    "precipDepth6HR", "seaLvlPressure", "windDirection", "windSpeed"])
        for site in sorted({b.split("_")[0] for b in buildings}):
            for h in range(HOURS):
                w.writerow([(START + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S"), site, 10.0, 0, 5.0, 0, "", 1013, 0, 1])
    write_wide(raw / "electricity.csv", elec)
    write_wide(raw / "chilledwater.csv", chw or {})


def normal(base=50.0):
    """A plausible hourly profile that never repeats exactly."""
    return [round(base + 10 * ((h % 24) >= 8) + 0.01 * h, 2) for h in range(HOURS)]


@pytest.fixture
def raw(tmp_path):
    write_raw(tmp_path / "raw", {"Site_office_A": normal(), "Site_office_B": normal(80)}, {"Site_office_A": normal(30)})
    return tmp_path / "raw"


def test_unpivots_every_building_and_hour(raw, tmp_path):
    con = pipeline.run(raw, tmp_path / "w.duckdb")
    assert con.execute("select count(*) from fact_reading where meter = 'electricity'").fetchone()[0] == 2 * HOURS
    v = con.execute("select kwh from fact_reading where building_id = 'Site_office_B' and ts = ?",
                    [START + timedelta(hours=10)]).fetchone()[0]
    assert v == normal(80)[10]
    assert con.execute("select count(*) from dim_time").fetchone()[0] == HOURS


def test_second_run_loads_nothing_and_a_change_reloads_only_its_month(raw, tmp_path):
    wh = tmp_path / "w.duckdb"
    con = pipeline.run(raw, wh)
    assert pipeline.load_meter(con, "electricity", raw / "electricity.csv") == []
    changed = normal(80)
    changed[60] = 999.0  # 2016-02-02 12:00
    write_wide(raw / "electricity.csv", {"Site_office_A": normal(), "Site_office_B": changed})
    assert pipeline.load_meter(con, "electricity", raw / "electricity.csv") == ["2016-02-01"]
    assert con.execute("select kwh from fact_reading where building_id = 'Site_office_B' and ts = ?",
                       [START + timedelta(hours=60)]).fetchone()[0] == 999.0
    assert con.execute("select count(*) from fact_reading where meter = 'electricity'").fetchone()[0] == 2 * HOURS


def test_contract_rejects_an_unknown_building(raw, tmp_path):
    write_wide(raw / "electricity.csv", {"Site_office_A": normal(), "Site_office_Z": normal()})
    with pytest.raises(pipeline.ContractError, match="not in the metadata"):
        pipeline.run(raw, tmp_path / "w.duckdb")


def test_contract_rejects_a_repeated_hour(raw, tmp_path):
    ts = [START + timedelta(hours=h) for h in range(HOURS)]
    ts[5] = ts[4]
    write_wide(raw / "electricity.csv", {"Site_office_A": normal()}, timestamps=ts)
    with pytest.raises(pipeline.ContractError, match="twice"):
        pipeline.run(raw, tmp_path / "w.duckdb")


def test_contract_rejects_a_gap_in_the_hours(raw, tmp_path):
    ts = [START + timedelta(hours=h) for h in range(HOURS)]
    ts[-1] += timedelta(hours=5)
    write_wide(raw / "electricity.csv", {"Site_office_A": normal()}, timestamps=ts)
    with pytest.raises(pipeline.ContractError, match="continuous"):
        pipeline.run(raw, tmp_path / "w.duckdb")


def test_a_little_text_is_flagged_but_a_lot_fails(raw, tmp_path):
    a = normal()
    a[3] = "n/a"  # 1 of 144 values (0.7 %), under the 1 % limit: loaded and flagged invalid
    write_wide(raw / "electricity.csv", {"Site_office_A": a, "Site_office_B": normal(80)})
    con = pipeline.run(raw, tmp_path / "w.duckdb")
    quality.flag(con)
    assert con.execute("select quality from reading_checked where meter = 'electricity' and building_id = 'Site_office_A' and ts = ?",
                       [START + timedelta(hours=3)]).fetchone()[0] == "invalid"
    write_wide(raw / "electricity.csv", {"Site_office_A": ["n/a"] * 5 + a[5:], "Site_office_B": normal(80)})  # 6 of 144, over the limit
    with pytest.raises(pipeline.ContractError, match="not numbers"):
        pipeline.run(raw, tmp_path / "w2.duckdb")


def flags(raw, tmp_path, elec, chw=None, sqm=None):
    write_raw(raw, elec, chw, sqm=sqm)
    con = pipeline.run(raw, tmp_path / "q.duckdb")
    quality.flag(con)
    return con, lambda meter, b, h: con.execute(
        "select quality from reading_checked where meter = ? and building_id = ? and ts = ?",
        [meter, b, START + timedelta(hours=h)]).fetchone()[0]


def test_quality_flags(tmp_path):
    e = normal()
    e[2] = None  # missing
    e[5] = -1.0  # negative
    e[9] = 5000.0  # spike: far above three times the 99th percentile; the building is 10,000 m2, so under the physical limit
    e[12] = 0.0  # zero electricity
    stuck = normal(60)
    stuck[30:56] = [61.5] * 26  # 26 hours unchanged, from 06:00
    daily = normal(70)
    daily[24:48] = [70.5] * 24  # one value from midnight to midnight: a daily total spread over the hours
    c = normal(30)
    c[0:5] = [0.0] * 5  # off for five hours: fine
    c[40:65] = [0.0] * 25  # off for 25 hours: a dead meter
    con, q = flags(tmp_path / "raw", tmp_path, {"Site_office_A": e, "Site_office_S": stuck, "Site_office_D": daily}, {"Site_office_A": c},
                   sqm={"Site_office_A": 10_000})
    assert q("electricity", "Site_office_A", 2) == "missing"
    assert q("electricity", "Site_office_A", 5) == "negative"
    assert q("electricity", "Site_office_A", 9) == "spike"
    assert q("electricity", "Site_office_A", 12) == "zero"
    assert q("electricity", "Site_office_A", 20) == "ok"
    assert q("electricity", "Site_office_S", 40) == "stuck"
    assert q("electricity", "Site_office_S", 20) == "ok"
    assert q("electricity", "Site_office_D", 30) == "daily"
    assert q("electricity", "Site_office_D", 50) == "ok"
    assert q("chilledwater", "Site_office_A", 2) == "ok"
    assert q("chilledwater", "Site_office_A", 50) == "zero_run"


def test_a_sustained_impossible_reading_is_caught_even_when_it_raises_the_percentile(tmp_path):
    # 1000 m2 buildings: 50 kWh is 50 Wh/m2. A fault of 200,000 kWh (200,000 Wh/m2) for 30 of 72 hours lifts the building's
    # own 99th percentile, so the spike test alone would pass it; the physical limit does not.
    e = normal()
    e[20:50] = [200_000.0] * 30
    con, q = flags(tmp_path / "raw", tmp_path, {"Site_office_A": e, "Site_office_B": normal(60), "Site_office_C": normal(70)})
    assert q("electricity", "Site_office_A", 30) == "implausible"
    assert q("electricity", "Site_office_A", 10) == "ok"


def test_a_site_with_impossible_readings_per_square_metre_is_quarantined(tmp_path):
    # 1000 m2 buildings: 50 kWh an hour is 50 Wh/m2 (plausible); 400 kWh every hour is possible once, but not as the median
    # of a whole site (the 150 Wh/m2 site limit): a unit error
    con, q = flags(tmp_path / "raw", tmp_path, {"Good_office_A": normal(), "Bad_office_B": normal(400)})
    assert q("electricity", "Good_office_A", 10) == "ok"
    assert q("electricity", "Bad_office_B", 10) == "site_unit"
    assert quality.usable(con, "electricity", (2016,)) == ["Good_office_A"]
