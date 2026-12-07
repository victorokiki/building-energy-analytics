"""Write the Power BI project (powerbi/BuildingEnergy.pbip): the semantic model in TMDL and the report in PBIR, both plain
text, so the report lives in git and can be rebuilt. Open BuildingEnergy.pbip in Power BI Desktop.

    python -m bea.powerbi_export     # the CSV tables in powerbi/data/
    python -m bea.powerbi_project    # this project

The file layout follows what Power BI Desktop itself saves (December 2026 release). The data folder is a model parameter,
DataFolder, set to this repository's powerbi/data; change it under Transform data > Manage parameters after moving it.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from pathlib import Path

from .run import ROOT

OUT = ROOT / "powerbi"
NAME = "BuildingEnergy"
THEME = "Fluent2-CY26SU11"
THEME_SOURCE = Path(__file__).with_name("powerbi_theme") / f"{THEME}.json"
SCHEMA = "https://developer.microsoft.com/json-schemas/fabric"

# Tables: name, csv, [(column, TMDL type, M type, summarize)]
TABLES = {
    "sites": ("sites.csv", [("site_id", "string", "type text", "none"), ("timezone", "string", "type text", "none"),
                            ("buildings", "int64", "Int64.Type", "sum")]),
    "buildings": ("buildings.csv", [
        ("building_id", "string", "type text", "none"), ("site_id", "string", "type text", "none"),
        ("primary_use", "string", "type text", "none"), ("sqm", "double", "type number", "sum"),
        ("year_built", "int64", "Int64.Type", "none"), ("electricity_ok_share_2017", "double", "type number", "none"),
        ("chilledwater_ok_share_2017", "double", "type number", "none"), ("electricity_eui_2017", "double", "type number", "none"),
        ("night_to_midday_ratio", "double", "type number", "none"), ("chw_balance_point_c", "double", "type number", "none"),
        ("chw_slope_wh_m2_k", "double", "type number", "none"), ("chw_fit_r2", "double", "type number", "none"),
        ("baseline_cvrmse", "double", "type number", "none"), ("model_cvrmse", "double", "type number", "none"),
        ("model_nmbe", "double", "type number", "none"), ("meets_guideline_14", "string", "type text", "none")]),
    "monthly": ("monthly.csv", [("building_id", "string", "type text", "none"), ("meter", "string", "type text", "none"),
                                ("month", "dateTime", "type date", "none"), ("kwh_ok", "double", "type number", "sum"),
                                ("hours_ok", "int64", "Int64.Type", "sum")]),
    "daily_site": ("daily_site.csv", [("site_id", "string", "type text", "none"), ("meter", "string", "type text", "none"),
                                      ("day", "dateTime", "type date", "none"), ("kwh_ok", "double", "type number", "sum"),
                                      ("buildings", "int64", "Int64.Type", "none"), ("mean_temp_c", "double", "type number", "none")]),
    "quality": ("quality.csv", [("meter", "string", "type text", "none"), ("site_id", "string", "type text", "none"),
                                ("quality", "string", "type text", "none"), ("readings", "int64", "Int64.Type", "sum")]),
    "excess_runs": ("excess_runs.csv", [("building_id", "string", "type text", "none"), ("start", "dateTime", "type date", "none"),
                                        ("end", "dateTime", "type date", "none"), ("days", "int64", "Int64.Type", "none"),
                                        ("excess_kwh", "double", "type number", "sum"), ("ratio", "double", "type number", "none")]),
}
FORMATS = {"electricity_ok_share_2017": "0.0%", "chilledwater_ok_share_2017": "0.0%", "baseline_cvrmse": "0.0%",
           "model_cvrmse": "0.0%", "model_nmbe": "0.0%", "night_to_midday_ratio": "0.00", "electricity_eui_2017": "#,0",
           "sqm": "#,0", "kwh_ok": "#,0", "excess_kwh": "#,0", "chw_balance_point_c": "0.0", "chw_fit_r2": "0.00",
           "chw_slope_wh_m2_k": "#,0", "mean_temp_c": "0.0", "ratio": "0.00", "month": "mmm yyyy", "day": "yyyy-mm-dd",
           "start": "yyyy-mm-dd", "end": "yyyy-mm-dd"}

RELATIONSHIPS = [("buildings", "site_id", "sites", "site_id"), ("monthly", "building_id", "buildings", "building_id"),
                 ("daily_site", "site_id", "sites", "site_id"), ("quality", "site_id", "sites", "site_id"),
                 ("excess_runs", "building_id", "buildings", "building_id")]

# Measures: table, name, DAX, format
MEASURES = [
    ("buildings", "Buildings", "DISTINCTCOUNT(buildings[building_id])", "#,0"),
    ("buildings", "Median electricity intensity",
     "IF(COUNT(buildings[electricity_eui_2017]) >= 10, MEDIAN(buildings[electricity_eui_2017]))", "#,0"),
    ("buildings", "Electricity intensity", "MEDIAN(buildings[electricity_eui_2017])", "#,0"),
    ("buildings", "Intensity where night use is known",
     "IF(COUNT(buildings[night_to_midday_ratio]) > 0, MEDIAN(buildings[electricity_eui_2017]))", "#,0"),
    ("buildings", "Median night to midday", "MEDIAN(buildings[night_to_midday_ratio])", "0.00"),
    ("buildings", "Median balance point", "MEDIAN(buildings[chw_balance_point_c])", "0.0"),
    ("buildings", "Buildings forecast", "CALCULATE(COUNTROWS(buildings), NOT ISBLANK(buildings[model_cvrmse]))", "#,0"),
    ("buildings", "Meeting Guideline 14", 'CALCULATE(COUNTROWS(buildings), buildings[meets_guideline_14] = "Yes")', "#,0"),
    ("buildings", "Median forecast CV(RMSE)", "MEDIAN(buildings[model_cvrmse])", "0.0%"),
    ("monthly", "Electricity MWh", 'DIVIDE(CALCULATE(SUM(monthly[kwh_ok]), monthly[meter] = "electricity"), 1000)', "#,0"),
    ("monthly", "Chilled water MWh", 'DIVIDE(CALCULATE(SUM(monthly[kwh_ok]), monthly[meter] = "chilledwater"), 1000)', "#,0"),
    ("daily_site", "Chilled water MWh per day", 'DIVIDE(CALCULATE(SUM(daily_site[kwh_ok]), daily_site[meter] = "chilledwater"), 1000)', "#,0.0"),
    ("daily_site", "Mean temperature", "AVERAGE(daily_site[mean_temp_c])", "0.0"),
    ("quality", "Total readings", "SUM(quality[readings])", "#,0"),
    ("quality", "Good electricity readings",
     'DIVIDE(CALCULATE(SUM(quality[readings]), quality[meter] = "electricity", quality[quality] = "ok"), '
     'CALCULATE(SUM(quality[readings]), quality[meter] = "electricity"))', "0.0%"),
    ("excess_runs", "Excess MWh", "DIVIDE(SUM(excess_runs[excess_kwh]), 1000)", "#,0"),
    ("excess_runs", "Stretches", "COUNTROWS(excess_runs)", "#,0"),
]


def gid(*parts: str) -> str:
    """A stable id from a name, so regenerating the project gives the same files."""
    return hashlib.sha1("/".join(parts).encode()).hexdigest()[:20]


def guid(*parts: str) -> str:
    return str(uuid.UUID(hashlib.md5("/".join(parts).encode()).hexdigest()))


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def jwrite(path: Path, obj) -> None:
    write(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


# --- semantic model ---------------------------------------------------------------------------------------------------

def table_tmdl(name: str, csv: str, cols) -> str:
    t = [f"table {name}", f"\tlineageTag: {guid(name)}", ""]
    for m in [m for m in MEASURES if m[0] == name]:
        t += [f"\tmeasure '{m[1]}' = {m[2]}", f"\t\tformatString: {m[3]}", f"\t\tlineageTag: {guid(name, m[1])}", ""]
    for c, typ, _, summ in cols:
        t += [f"\tcolumn {c}", f"\t\tdataType: {typ}"]
        if c in FORMATS:
            t.append(f"\t\tformatString: {FORMATS[c]}")
        t += [f"\t\tlineageTag: {guid(name, c)}", f"\t\tsummarizeBy: {summ}", f"\t\tsourceColumn: {c}", "",
              "\t\tannotation SummarizationSetBy = Automatic", ""]
    types = ", ".join(f'{{"{c}", {m}}}' for c, _, m, _ in cols)
    t += [f"\tpartition {name} = m", "\t\tmode: import", "\t\tsource =", "\t\t\t\tlet",
          f'\t\t\t\t    Source = Csv.Document(File.Contents(DataFolder & "\\{csv}"),[Delimiter=",", Columns={len(cols)}, '
          'Encoding=65001, QuoteStyle=QuoteStyle.Csv]),',
          '\t\t\t\t    #"Promoted Headers" = Table.PromoteHeaders(Source, [PromoteAllScalars=true]),',
          f'\t\t\t\t    #"Changed Type" = Table.TransformColumnTypes(#"Promoted Headers",{{{types}}}, "en-US")',
          "\t\t\t\tin", '\t\t\t\t    #"Changed Type"', "", "\tannotation PBI_ResultType = Table", ""]
    return "\n".join(t)


def write_model(model: Path) -> None:
    d = model / "definition"
    jwrite(model / ".platform", {"$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
                                 "metadata": {"type": "SemanticModel", "displayName": NAME},
                                 "config": {"version": "2.0", "logicalId": guid(NAME, "model")}})
    jwrite(model / "definition.pbism", {"version": "4.2", "settings": {}})
    write(d / "database.tmdl", "database\n\tcompatibilityLevel: 1606\n")
    order = json.dumps(list(TABLES))
    write(d / "model.tmdl", "\n".join([
        "model Model", "\tculture: en-US", "\tdefaultPowerBIDataSourceVersion: powerBI_V3", "\tsourceQueryCulture: en-US",
        "\tvalueFilterBehavior: independent", "\tdataAccessOptions", "\t\tlegacyRedirects", "\t\treturnErrorValuesAsNull", "",
        "annotation __PBI_TimeIntelligenceEnabled = 0", "", f"annotation PBI_QueryOrder = {order}", "",
        'annotation PBI_ProTooling = ["DevMode"]', "", *[f"ref table {t}" for t in TABLES], "", "ref cultureInfo en-US", ""]))
    write(d / "cultures" / "en-US.tmdl", "cultureInfo en-US\n")
    folder = str((OUT / "data").resolve())
    write(d / "expressions.tmdl",
          f'expression DataFolder = "{folder}" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]\n'
          f"\tlineageTag: {guid('DataFolder')}\n\n\tannotation PBI_ResultType = Text\n")
    for name, (csv, cols) in TABLES.items():
        write(d / "tables" / f"{name}.tmdl", table_tmdl(name, csv, cols))
    rel = []
    for f, fc, t, tc in RELATIONSHIPS:
        rel += [f"relationship {guid(f, fc, t, tc)}", f"\tfromColumn: {f}.{fc}", f"\ttoColumn: {t}.{tc}", ""]
    write(d / "relationships.tmdl", "\n".join(rel))


# --- report -------------------------------------------------------------------------------------------------------------

def lit(v) -> dict:
    return {"expr": {"Literal": {"Value": v}}}


def col(table: str, column: str) -> dict:
    return {"field": {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": column}},
            "queryRef": f"{table}.{column}", "nativeQueryRef": column}


def mea(table: str, measure: str) -> dict:
    return {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": table}}, "Property": measure}},
            "queryRef": f"{table}.{measure}", "nativeQueryRef": measure}


def visual(page: str, key: str, vtype: str, pos: tuple, roles: dict | None = None, title: str | None = None,
           objects: dict | None = None, sort: tuple | None = None) -> dict:
    x, y, w, h = pos
    v: dict = {"visualType": vtype}
    if roles:
        v["query"] = {"queryState": {r: {"projections": p} for r, p in roles.items()}}
        if sort:
            proj, direction = sort
            v["query"]["sortDefinition"] = {"sort": [{"field": proj["field"], "direction": direction}], "isDefaultSort": False}
    if objects:
        v["objects"] = objects
    if title:
        v["visualContainerObjects"] = {"title": [{"properties": {"show": lit("true"), "text": lit(f"'{title}'")}}]}
    v["drillFilterOtherVisuals"] = True
    name = gid(page, key)
    return {"$schema": f"{SCHEMA}/item/report/definition/visualContainer/2.15.0/schema.json", "name": name,
            "position": {"x": x, "y": y, "z": 0, "height": h, "width": w, "tabOrder": 0}, "visual": v}


def textbox(page: str, key: str, pos: tuple, text: str, size: str = "24pt", bold: bool = True) -> dict:
    style = {"fontSize": size, **({"fontWeight": "bold"} if bold else {})}
    return visual(page, key, "textbox", pos, objects={"general": [{"properties": {"paragraphs": [
        {"textRuns": [{"value": text, "textStyle": style}]}]}}]})


def slicer(page: str, key: str, pos: tuple, table: str, column: str, title: str) -> dict:
    return visual(page, key, "slicer", pos, {"Values": [col(table, column)]}, title,
                  objects={"data": [{"properties": {"mode": lit("'Dropdown'")}}]})


def card(page: str, key: str, pos: tuple, table: str, measure: str, title: str) -> dict:
    return visual(page, key, "card", pos, {"Values": [mea(table, measure)]}, title,
                  objects={"categoryLabels": [{"properties": {"show": lit("false")}}]})


def pages() -> list[tuple[str, str, list[dict]]]:
    out = []
    p = "overview"
    out.append((p, "Overview", [
        textbox(p, "title", (40, 20, 1840, 70), "Building energy: 1,636 buildings at 19 sites, 2016 and 2017"),
        textbox(p, "sub", (40, 85, 1840, 45), "Building Data Genome 2, real hourly meter data. Only readings that passed "
                "the quality checks are summed. Electricity intensity uses buildings with at least 90% good hours in 2017, "
                "and is shown only for groups of 10 or more buildings.",
                "12pt", False),
        slicer(p, "site", (40, 150, 300, 90), "sites", "site_id", "Site"),
        slicer(p, "use", (360, 150, 300, 90), "buildings", "primary_use", "Building type"),
        card(p, "b", (700, 150, 270, 135), "buildings", "Buildings", "Buildings"),
        card(p, "ok", (990, 150, 270, 135), "quality", "Good electricity readings", "Electricity readings that pass the checks"),
        card(p, "eui", (1280, 150, 270, 135), "buildings", "Median electricity intensity", "Median kWh per m², 2017"),
        card(p, "g14", (1570, 150, 310, 135), "buildings", "Meeting Guideline 14", "Forecasts within ASHRAE Guideline 14"),
        visual(p, "euibar", "clusteredBarChart", (40, 300, 900, 740),
               {"Category": [col("buildings", "primary_use")], "Y": [mea("buildings", "Median electricity intensity")]},
               "Median electricity intensity by building type, kWh per m², 2017 (types with 10 or more buildings)",
               sort=(mea("buildings", "Median electricity intensity"), "Descending")),
        visual(p, "monthly", "lineChart", (980, 300, 900, 740),
               {"Category": [col("monthly", "month")], "Y": [mea("monthly", "Electricity MWh"), mea("monthly", "Chilled water MWh")]},
               "Good readings by month, MWh"),
    ]))
    p = "quality"
    out.append((p, "Data quality", [
        textbox(p, "title", (40, 20, 1840, 70), "Data quality: every reading flagged"),
        textbox(p, "sub", (40, 85, 1840, 45), "site_unit: the Eagle site's chilled water, about 1,000 times too high per m² "
                "(a unit error). daily: daily totals spread over 24 hours (mostly the Gator site's electricity).", "12pt", False),
        slicer(p, "meter", (40, 150, 300, 90), "quality", "meter", "Meter"),
        visual(p, "bar", "hundredPercentStackedBarChart", (40, 260, 1840, 300),
               {"Category": [col("quality", "meter")], "Y": [mea("quality", "Total readings")], "Series": [col("quality", "quality")]},
               "Share of readings by quality flag"),
        visual(p, "matrix", "pivotTable", (40, 590, 1840, 450),
               {"Rows": [col("quality", "site_id")], "Columns": [col("quality", "quality")], "Values": [mea("quality", "Total readings")]},
               "Readings by site and flag"),
    ]))
    p = "buildings"
    out.append((p, "Buildings", [
        textbox(p, "title", (40, 20, 1840, 70), "Buildings: intensity, night-time use and forecast accuracy"),
        slicer(p, "site", (40, 110, 300, 90), "sites", "site_id", "Site"),
        slicer(p, "use", (360, 110, 300, 90), "buildings", "primary_use", "Building type"),
        card(p, "night", (700, 110, 360, 110), "buildings", "Median night to midday", "Median weekday night ÷ midday use"),
        card(p, "cv", (1080, 110, 360, 110), "buildings", "Median forecast CV(RMSE)", "Median forecast CV(RMSE), 2017"),
        visual(p, "scatter", "scatterChart", (40, 250, 820, 790),
               {"Category": [col("buildings", "building_id")], "X": [mea("buildings", "Median night to midday")],
                "Y": [mea("buildings", "Intensity where night use is known")]},
               "Electricity intensity (kWh per m², 2017) against weekday night ÷ midday use, offices and schools "
               "(axes cut at 1.5 and 500)",
               objects={"categoryAxis": [{"properties": {"start": lit("0D"), "end": lit("1.5D")}}],
                        "valueAxis": [{"properties": {"start": lit("0D"), "end": lit("500D")}}]}),
        visual(p, "table", "tableEx", (900, 250, 980, 790),
               {"Values": [col("buildings", "building_id"), col("buildings", "primary_use"), col("buildings", "electricity_eui_2017"),
                           col("buildings", "night_to_midday_ratio"), col("buildings", "model_cvrmse"),
                           col("buildings", "meets_guideline_14")]},
               "Each building", sort=(col("buildings", "electricity_eui_2017"), "Descending")),
    ]))
    p = "weather"
    out.append((p, "Chilled water and weather", [
        textbox(p, "title", (40, 20, 1840, 70), "Chilled water and the weather"),
        textbox(p, "sub", (40, 85, 1840, 45), "Each point is one day at the chosen site: good chilled-water readings summed, "
                "against the day's mean outdoor temperature.", "12pt", False),
        slicer(p, "site", (40, 150, 300, 90), "sites", "site_id", "Site"),
        card(p, "bp", (380, 150, 400, 110), "buildings", "Median balance point", "Median balance point of fitted buildings, °C"),
        visual(p, "scatter", "scatterChart", (40, 290, 1840, 750),
               {"Category": [col("daily_site", "day")], "X": [mea("daily_site", "Mean temperature")],
                "Y": [mea("daily_site", "Chilled water MWh per day")]},
               "Daily chilled water against mean outdoor temperature"),
    ]))
    p = "excess"
    out.append((p, "Use above forecast", [
        textbox(p, "title", (40, 20, 1840, 70), "Weeks above the 2017 forecast"),
        textbox(p, "sub", (40, 85, 1840, 45), "Seven days or more in a row at 1.25 times the forecast or above. Stretches of "
                "90 days or more are probably a change in the building or its 2016 record, not waste.", "12pt", False),
        slicer(p, "site", (40, 150, 300, 90), "sites", "site_id", "Site"),
        card(p, "n", (380, 150, 300, 110), "excess_runs", "Stretches", "Stretches"),
        card(p, "mwh", (700, 150, 300, 110), "excess_runs", "Excess MWh", "Excess MWh"),
        visual(p, "table", "tableEx", (40, 290, 1840, 750),
               {"Values": [col("excess_runs", "building_id"), col("excess_runs", "start"), col("excess_runs", "end"),
                           col("excess_runs", "days"), col("excess_runs", "ratio"), col("excess_runs", "excess_kwh")]},
               "Each stretch", sort=(col("excess_runs", "excess_kwh"), "Descending")),
    ]))
    return out


def write_report(report: Path) -> None:
    d = report / "definition"
    jwrite(report / ".platform", {"$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
                                  "metadata": {"type": "Report", "displayName": NAME},
                                  "config": {"version": "2.0", "logicalId": guid(NAME, "report")}})
    jwrite(report / "definition.pbir", {"version": "4.0", "datasetReference": {"byPath": {"path": f"../{NAME}.SemanticModel"}}})
    dest = report / "StaticResources" / "SharedResources" / "BaseThemes" / f"{THEME}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(THEME_SOURCE, dest)
    jwrite(d / "version.json", {"$schema": f"{SCHEMA}/item/report/definition/versionMetadata/1.0.0/schema.json", "version": "2.0.0"})
    jwrite(d / "report.json", {
        "$schema": f"{SCHEMA}/item/report/definition/report/3.4.0/schema.json",
        "themeCollection": {"baseTheme": {"name": THEME, "reportVersionAtImport": {"visual": "2.15.0", "report": "3.4.0", "page": "2.3.1"},
                                          "type": "SharedResources"}},
        "objects": {"section": [{"properties": {"verticalAlignment": lit("'Top'")}}]},
        "resourcePackages": [{"name": "SharedResources", "type": "SharedResources",
                              "items": [{"name": THEME, "path": f"BaseThemes/{THEME}.json", "type": "BaseTheme"}]}],
        "settings": {"useStylableVisualContainerHeader": True, "exportDataMode": "AllowSummarized",
                     "defaultDrillFilterOtherVisuals": True, "allowChangeFilterTypes": True, "useEnhancedTooltips": True,
                     "useDefaultAggregateDisplayName": True}})
    ps = pages()
    jwrite(d / "pages" / "pages.json", {"$schema": f"{SCHEMA}/item/report/definition/pagesMetadata/1.1.0/schema.json",
                                        "pageOrder": [gid(k) for k, _, _ in ps], "activePageName": gid(ps[0][0])})
    for key, title, visuals in ps:
        pd = d / "pages" / gid(key)
        jwrite(pd / "page.json", {"$schema": f"{SCHEMA}/item/report/definition/page/2.1.0/schema.json", "name": gid(key),
                                  "displayName": title, "displayOption": "FitToPage", "height": 1080, "width": 1920})
        for z, v in enumerate(visuals):
            v["position"]["z"] = z * 1000
            v["position"]["tabOrder"] = z * 1000
            jwrite(pd / "visuals" / v["name"] / "visual.json", v)


def main() -> None:
    for sub in (f"{NAME}.Report", f"{NAME}.SemanticModel"):
        if (OUT / sub).exists():
            shutil.rmtree(OUT / sub)  # generated output only: rebuilt from this script every time
    jwrite(OUT / f"{NAME}.pbip", {"version": "1.0", "artifacts": [{"report": {"path": f"{NAME}.Report"}}],
                                  "settings": {"enableAutoRecovery": True}})
    write(OUT / ".gitignore", "**/.pbi/localSettings.json\n**/.pbi/cache.abf\n")
    write_model(OUT / f"{NAME}.SemanticModel")
    write_report(OUT / f"{NAME}.Report")
    print("wrote", OUT / f"{NAME}.pbip")


if __name__ == "__main__":
    main()
