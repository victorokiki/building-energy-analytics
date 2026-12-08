# Building energy analytics

A data pipeline, quality checks, a warehouse, analysis, a Power BI report and an AI data analyst for two years of real hourly meter data: electricity from 1,578 buildings and chilled water from 555, at 19 sites, 2016 and 2017. The data are the Building Data Genome 2 set (Miller et al., 2020).

> **Measured data, not simulated.** The readings come from real meters, with all their gaps and faults. Building names are the data set's codes; it does not say where the buildings are.

## Results

| | |
| --- | --- |
| Readings loaded | 37.4 million hourly readings: 27.7 million electricity, 9.7 million chilled water |
| Good readings | electricity 84.1 %, chilled water 65.6 % |
| Found by the checks | electricity: 4.7 % missing, 4.2 % zero, 4.1 % daily totals spread over 24 hours, 2.8 % stuck. Chilled water: 15.5 % from one site with a unit error, 11.2 % zero for a day or more, 6.9 % missing, 0.4 % physically impossible |
| A unit error | the Eagle site's chilled water (86 buildings) has a median of 24,857 Wh/m² in an hour; the other ten sites have 2 to 92. Its source unit was mmBTU, so a kBTU reading treated as mmBTU (a factor of 1,000) would explain it. Quarantined, not corrected by guesswork |
| Faults hidden by their own length | one building's chilled water reads about 194,000 Wh/m² for most of September 2016. A fault that long raises the building's own 99th percentile, so the spike test missed it, and it showed up as a month with three times the usual chilled water. Every reading above 1,000 Wh/m² in an hour is now flagged `implausible`: 41,510 chilled-water readings in 34 buildings and 806 electricity readings |
| Daily data posing as hourly | at the Gator site, 85 % of electricity readings repeat in blocks of exactly 24, 48 or 72 hours starting at midnight: daily totals spread evenly over the hours. Flagged `daily`, kept out of the hourly analysis |
| Electricity use intensity, 2017 | median 124 kWh/m² over 1,192 buildings: offices 125, education 129, healthcare 171, residential 87 |
| Night-time baseload | in the median office or school (695 with enough data), weekday use at 1 to 4 am is 64 % of midday use; in 40 % of them it is above 70 % |
| Chilled water and the weather | 245 of 343 buildings follow a three-parameter change-point model with R² ≥ 0.75; median balance point 12.5 °C, median slope 153 Wh/m² per day per K |
| 2017 forecast from 2016 | 1,085 buildings, 9.3 million test hours. Median hourly CV(RMSE) 20.8 % against 23.6 % for last year's weekly profile; 680 buildings meet ASHRAE Guideline 14 (CV(RMSE) ≤ 30 %, \|NMBE\| ≤ 10 %), against 617 |
| Use above the forecast | 768 stretches of seven days or more at 1.25 times the forecast or above, in 285 buildings. The 16 longest (90 days or more) look like step changes in the building or its 2016 record rather than episodes; the rest add up to 11,327 MWh |

![Share of readings by quality flag](docs/figures/quality.png)

![Chilled water against outdoor temperature](docs/figures/chilled_water_changepoint.png)

![Forecast accuracy per building](docs/figures/forecast_cvrmse.png)

## How it works

- **Pipeline** ([`pipeline.py`](bea/pipeline.py)):
  - Reads the wide meter files (one column per building) as text and unpivots them to one row per building and hour, so nothing is guessed about types.
  - Loads into DuckDB month by month. Each month gets a fingerprint of its rows and is loaded again only when that changes; a second run loads nothing, and editing one value reloads one month.
  - Each month loads in a transaction that rolls back on failure. Everything is logged to `logs/pipeline.log`.
- **Contracts:** the pipeline stops before loading if a file breaks a rule the rest relies on:
  - timestamps that can't be read, a repeated hour or a gap in the hours
  - a building that isn't in the metadata, or a building without a floor area
  - more than 1 % of values that aren't numbers
  - weather with a repeated hour, an unknown site or a temperature outside −60 to 60 °C

  Two of the electricity columns are completely empty; they load as missing.
- **Quality flags** ([`quality.py`](bea/quality.py)): every reading gets one flag, and analysis uses only `ok`. The flags, in order:
  - missing, or not a number
  - negative
  - above 1,000 Wh per m² of floor in one hour: no building meter delivers that
  - a spike above three times the building's own 99th percentile
  - zero electricity
  - zero for a day or more on chilled water
  - daily totals spread over 24 hours
  - stuck at one value for a day or more
  - a whole site implausible per square metre

  A building's meter counts for a year when at least 75 % of its hours are good.
- **Warehouse:** a star schema in DuckDB:
  - `fact_reading` (raw value and text kept) and `fact_weather`
  - `dim_building`, `dim_site`, `dim_meter` and `dim_time`
  - `reading_checked`, `building_coverage`, `site_check` and `load_log`
- **Analysis** ([`analysis.py`](bea/analysis.py)):
  - Use intensity per floor area, and the night-to-midday ratio.
  - A three-parameter cooling change-point model, E = base + slope × max(0, T − balance point), fitted to daily chilled water against the daily mean outdoor temperature. This is the form used in ASHRAE Guideline 14.
  - A 2017 forecast trained only on 2016: gradient-boosted trees with a Poisson loss on hour, weekday, month, temperature, dew point, use type, floor area, and each building's 2016 weekly profile and mean. It is scored against that 2016 weekly profile, per building, with the Guideline 14 measures.
  - Stretches of seven days or more well above the forecast.

## Power BI report

[`powerbi/BuildingEnergy.pbip`](powerbi) is a five-page Power BI report on the same data:
- **Overview:** headline numbers, electricity intensity by building type, and monthly use.
- **Data quality:** every flag, by meter and by site.
- **Buildings:** intensity against night-time use, and a table of every building.
- **Chilled water and weather:** each day's chilled water against the outdoor temperature.
- **Use above forecast:** every stretch above the 2017 forecast.

There are slicers for site and building type.

![Power BI overview page](docs/powerbi/overview.png)

How it is built:
- **Tables:** [`powerbi_export.py`](bea/powerbi_export.py) writes six small tables (sites, buildings, monthly and daily use, quality counts, stretches above the forecast) from the warehouse to `powerbi/data/`. Only readings flagged ok are summed.
- **The report itself:** [`powerbi_project.py`](bea/powerbi_project.py) writes the report as a Power BI project. The data model is in TMDL: the six tables, five relationships and 17 DAX measures. The pages are in PBIR. Both are plain text, so the report lives in git and is rebuilt from the script. The file layout follows what Power BI Desktop itself saves.
- **Opening it:** open the `.pbip` file in Power BI Desktop and click Refresh. The data folder is a model parameter, `DataFolder`; change it under Transform data > Manage parameters if the repository moves.

The report found a fault the checks had missed. Its monthly chart showed three times the usual chilled water in September 2016. That came from one building reading about 194,000 Wh/m² for most of the month. A fault that long raises the building's own 99th percentile, so the spike test passed it. The checks now flag every reading above 1,000 Wh/m² in an hour as `implausible`.

![Power BI data quality page](docs/powerbi/quality.png)

## AI data analyst

[`agent.py`](bea/agent.py) answers questions about the warehouse in plain English. Claude (`claude-opus-5-5`) works in a loop: it writes SQL, runs it through a tool, reads the result, checks it, and answers with the numbers and how it got them. It can also draw charts.

```bash
.venv/bin/python -m bea.agent "Which building types use the most electricity per square metre?"
```

What the model can and cannot do is set in code, not left to the prompt:

- **Read-only:** SQL runs on a DuckDB connection opened read-only, with access to other files switched off and the settings locked. A query can't change the warehouse or read anything outside it; the tests check writes, `COPY`, `ATTACH`, file readers and settings changes.
- **Bounded:** one statement per call, a 30-second limit per query, at most 100 rows and 8,000 characters back (it is told when a result was cut), and at most 12 model calls per question.
- **No code execution here:** charts are drawn by this code from a query's result; the model never runs code of its own on this machine.
- **Recorded:** every tool call, its input, result, timing and the token use go to `runs/<time>/trace.json`.

The loop runs on the Messages API next to the data. Failed queries go back to the model as errors so it can correct them. Thinking stays on (it can't be turned off on this model), and its blocks are passed back unchanged. If a safety classifier declines a request, the API's server-side fallback re-runs it on another model.

- **Tests:** 16 of the project's 30 tests drive the loop with a scripted stand-in for the model, so they need no key and cost nothing.
- **Evaluation:** [`agent_eval.py`](bea/agent_eval.py) asks six questions whose answers are computed straight from the warehouse and checks the agent's numbers within 2 %. It calls the API, so it is billed. **It has not been run yet.**

Credentials: `ant auth login`, or set `ANTHROPIC_API_KEY`.

## Run it

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"      # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest
.venv/bin/python -m bea.run            # about three to four minutes
```

The data are not in this repository. Put these four files from [the BDG2 repository](https://github.com/buds-lab/building-data-genome-project-2) into `data/raw/`, under these names:

| File in `data/raw/` | From | Size |
| --- | --- | --- |
| `electricity.csv` | `data/meters/raw/electricity.csv` | 174 MB |
| `chilledwater.csv` | `data/meters/raw/chilledwater.csv` | 79 MB |
| `weather.csv` | `data/weather/weather.csv` | 19 MB |
| `metadata.csv` | `data/metadata/metadata.csv` | 0.3 MB |

## Limits

- Timestamps are local time, as published. The files have exactly 24 readings every day, so how each site handled daylight saving time is unknown.
- The thresholds are judgement calls, each a named constant in the code: the spike factor, the 1,000 Wh/m² per-hour limit, a day for stuck and zero runs, the 150 Wh/m² site limit and the 75 % coverage rule. The site check only catches readings that are too high. Bobcat's chilled water, at 2 Wh/m², may be too low and is not flagged.
- Gaps in the weather are filled with the last reading (most are an hour or two).
- The forecast cannot tell a real change in a building from a fault in its 2016 record; the longest stretches above the forecast are probably the latter.
- The data set's authors publish their own cleaned version. These checks were written independently and have not been compared with it.

## Data and credit

Clayton Miller, Anjukan Kathirgamanathan, Bianca Picchetti, Pandarasamy Arjunan, June Young Park, Zoltan Nagy, Paul Raftery, Brodie W. Hobson, Zixiao Shi and Forrest Meggers, "The Building Data Genome Project 2, energy meter data from the ASHRAE Great Energy Predictor III competition", *Scientific Data* 7, 368 (2020). The data are licensed under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). The raw data are not in this repository. The per-building results in `results/` and the Power BI data in `powerbi/data/` are derived from the data set, so they are shared under the same CC BY-SA 4.0 licence. The code is under the MIT licence in `LICENSE`.

## Licence

Code: MIT, see [LICENSE](LICENSE).
