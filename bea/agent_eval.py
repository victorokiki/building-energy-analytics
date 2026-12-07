"""Check the analyst against questions whose answers are computed directly from the warehouse.

    python -m bea.agent_eval            # calls the Claude API once per question (billed); writes results/agent_eval.json

A numeric answer passes when a number in the reply is within TOLERANCE of the computed one; a text answer passes when the
reply names it. This checks the facts, not the explanation around them.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from .agent import MODEL, RUNS, Analyst, connect
from .run import RESULTS

TOLERANCE = 0.02

# question, SQL that computes the answer, kind
CASES = [
    ("How many buildings have at least one good chilled-water reading?",
     "select count(distinct building_id) from v_ok where meter = 'chilledwater'", "number"),
    ("What percentage of electricity readings are flagged ok?",
     "select 100.0 * avg((quality = 'ok')::integer) from reading_checked where meter = 'electricity'", "number"),
    ("Which site's chilled-water data is quarantined as a unit error? Give the site name.",
     "select site_id from site_check where meter = 'chilledwater' order by median_wh_m2 desc limit 1", "text"),
    ("What is the median 2017 electricity use intensity, in kWh per square metre per year, of office buildings that have at "
     "least 90% good electricity hours in 2017? Estimate each building's yearly use as its mean good hourly reading times 8,760.",
     """with ids as (select building_id from building_coverage where meter = 'electricity' and year = 2017 and ok_share >= 0.9),
        e as (select r.building_id, avg(r.kwh) * 8760 / any_value(b.sqm) eui from v_ok r join ids using (building_id)
              join dim_building b using (building_id)
              where r.meter = 'electricity' and year(r.ts) = 2017 and b.primary_use = 'Office' group by r.building_id)
        select median(eui) from e""", "number"),
    ("Among building types with at least 10 buildings, which has the highest median electricity use per square metre in 2017? "
     "Use buildings with at least 90% good electricity hours that year.",
     """with ids as (select building_id from building_coverage where meter = 'electricity' and year = 2017 and ok_share >= 0.9),
        e as (select b.primary_use, r.building_id, avg(r.kwh) / any_value(b.sqm) i from v_ok r join ids using (building_id)
              join dim_building b using (building_id) where r.meter = 'electricity' and year(r.ts) = 2017
              group by b.primary_use, r.building_id)
        select primary_use from e group by 1 having count(*) >= 10 order by median(i) desc limit 1""", "text"),
    ("In which calendar month of 2017 was the total of good chilled-water readings highest? Give the month number.",
     """select month(ts) from v_ok where meter = 'chilledwater' and year(ts) = 2017
        group by 1 order by sum(kwh) desc limit 1""", "number"),
]


def numbers(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in re.findall(r"-?\d[\d,]*\.?\d*", text)]


def passes(reply: str, expected, kind: str) -> bool:
    if kind == "text":
        return str(expected).lower() in reply.lower()
    e = float(expected)
    return any(abs(n - e) <= TOLERANCE * max(abs(e), 1e-9) for n in numbers(reply))


def main() -> None:
    import anthropic

    con = connect()
    out = RUNS / ("eval-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    rows = []
    for i, (q, sql, kind) in enumerate(CASES, 1):
        expected = con.execute(sql).fetchone()[0]
        try:
            a = Analyst(anthropic.Anthropic(), con, out=out / f"q{i}").ask(q)
        except anthropic.AuthenticationError:
            raise SystemExit("No valid credentials. Run `ant auth login`, or set ANTHROPIC_API_KEY.")
        except anthropic.BadRequestError as e:
            raise SystemExit(f"The API refused the request: {e.message}")
        except anthropic.APIStatusError as e:
            raise SystemExit(f"API error {e.status_code}: {e.message}")
        except anthropic.APIConnectionError:
            raise SystemExit("Could not reach the API; check the connection.")
        ok = a.stop == "end_turn" and passes(a.text, expected, kind)
        rows.append({"question": q, "expected": expected, "passed": ok, "stop": a.stop, "tool_calls": len(a.steps),
                     "input_tokens": a.usage["input_tokens"], "output_tokens": a.usage["output_tokens"]})
        print(f"{'PASS' if ok else 'FAIL'}  q{i}  expected {expected!r}  ({len(a.steps)} tool calls)")
    summary = {"model": MODEL, "passed": sum(r["passed"] for r in rows),
               "total": len(rows), "cases": rows}
    (RESULTS / "agent_eval.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(f"{summary['passed']} of {summary['total']} passed")


if __name__ == "__main__":
    main()
