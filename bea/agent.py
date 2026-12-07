"""An AI data analyst for the building energy warehouse: ask a question in plain English, and Claude answers it by writing and
running SQL against the warehouse, drawing charts, and checking its own numbers.

    python -m bea.agent "Which building types use the most electricity per square metre?"

Claude runs in a loop on the Messages API: it may call a tool, sees the result, and decides what to do next, until it answers.
The loop and the tools run here, next to the data. What the model can touch is limited by design:

  - SQL runs on a read-only connection with access to other files switched off and the settings locked, so a query can
    neither change the warehouse nor read anything outside it. One statement per call, a time limit, and at most MAX_ROWS
    rows and MAX_CHARS characters back.
  - Charts are drawn by this code from a query's result; the model never runs code of its own on this machine.
  - At most MAX_STEPS model calls per question, and every step is recorded in runs/<time>/trace.json.

Credentials: `ant auth login`, or set ANTHROPIC_API_KEY. Each question is billed by Anthropic.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import duckdb

log = logging.getLogger("bea.agent")

ROOT = Path(__file__).resolve().parents[1]
WAREHOUSE = ROOT / "data" / "warehouse.duckdb"
RUNS = ROOT / "runs"

MODEL = "claude-opus-5-5"
EFFORT = "medium"
MAX_STEPS = 12
MAX_ROWS = 100
MAX_CHARS = 8000
QUERY_TIMEOUT_S = 30.0

# Tables the model is told about, in this order (the schema text is built from the warehouse, so it stays correct).
TABLES = ("dim_building", "dim_site", "dim_meter", "dim_time", "fact_weather", "reading_checked", "v_ok",
          "building_coverage", "site_check", "quality_summary")

GUIDE = """You are a data analyst answering questions about two years (2016 and 2017) of hourly building energy meter data
from the Building Data Genome 2 data set: electricity from 1,578 buildings and chilled water from 555, at 19 sites. All
meter values are kWh per hour. Timestamps are local time.

Every reading carries one quality flag in reading_checked.quality: ok, missing, invalid, negative, spike, zero, zero_run,
daily (a daily total spread over 24 hours), stuck, or site_unit (the whole site's meter has a unit error: the Eagle site's
chilled water, quarantined). Use only ok readings for analysis: the view v_ok holds exactly those. building_coverage gives
each building's share of ok hours per meter and year; treat a building-year below 0.75 as too incomplete to use.

How to work:
- Answer only from query results. Never invent or estimate a number you did not compute.
- Explore before you conclude: check row counts, coverage and units, and verify a surprising result with a second query.
- Say briefly how you got the answer (which tables, filters and assumptions), give the key numbers, and name any caveat,
  such as low coverage or a quality flag that affects the result.
- If the data cannot answer the question, say so and say what would be needed.
- Keep queries efficient: aggregate in SQL rather than fetching raw rows; results are cut off after {max_rows} rows.

The warehouse (DuckDB SQL):
{schema}"""

TOOLS = [
    {
        "name": "run_sql",
        "description": (
            "Run one read-only DuckDB SQL query against the building energy warehouse and get the result as CSV text, "
            f"at most {MAX_ROWS} rows. Only SELECT, WITH, DESCRIBE and SUMMARIZE work; the connection cannot write or read "
            f"other files. Queries are stopped after {QUERY_TIMEOUT_S:.0f} seconds."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "One SQL statement."},
                "purpose": {"type": "string", "description": "In a few words, what this query is meant to find out."},
            },
            "required": ["sql", "purpose"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "make_chart",
        "description": (
            "Draw a chart from a read-only SQL query and save it as a PNG for the person asking. The query must return the "
            "x column and one or more y columns. Returns the file path; you cannot see the image, so describe what the "
            "numbers show."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "One SQL statement returning the chart's data, at most 2,000 rows."},
                "kind": {"type": "string", "enum": ["bar", "line", "scatter"]},
                "x": {"type": "string", "description": "Column for the x axis."},
                "y": {"type": "array", "items": {"type": "string"}, "description": "One to three columns for the y axis."},
                "title": {"type": "string"},
                "y_label": {"type": "string", "description": "Axis label, with units."},
            },
            "required": ["sql", "kind", "x", "y", "title", "y_label"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


class ToolError(Exception):
    """A tool call the agent should be told about, so it can correct itself."""


def connect(path: Path | str = WAREHOUSE) -> duckdb.DuckDBPyConnection:
    """Read-only, no access to other files, settings locked: a query cannot change the warehouse or read anything else."""
    return duckdb.connect(str(path), read_only=True,
                          config={"enable_external_access": False, "lock_configuration": True})


def schema_text(con) -> str:
    lines = []
    present = {r[0] for r in con.execute("select table_name from information_schema.tables").fetchall()}
    for t in TABLES:
        if t not in present:
            continue
        cols = con.execute("select column_name, data_type from information_schema.columns where table_name = ? "
                           "order by ordinal_position", [t]).fetchall()
        lines.append(f"- {t}(" + ", ".join(f"{c} {d}" for c, d in cols) + ")")
    return "\n".join(lines)


def system_prompt(con) -> str:
    return GUIDE.format(max_rows=MAX_ROWS, schema=schema_text(con))


def _one_statement(sql: str) -> str:
    s = sql.strip().rstrip(";").strip()
    if not s:
        raise ToolError("The query is empty.")
    if ";" in s:
        raise ToolError("Send one statement per call (no ';' inside the query).")
    return s


def query(con, sql: str, max_rows: int = MAX_ROWS, timeout_s: float = QUERY_TIMEOUT_S) -> tuple[list[str], list[tuple], bool]:
    """Run one statement with a time limit. Returns column names, at most max_rows rows, and whether more rows existed."""
    s = _one_statement(sql)
    timer = threading.Timer(timeout_s, con.interrupt)
    timer.start()
    try:
        cur = con.execute(s)
        if cur.description is None:
            raise ToolError("The statement returned no result set.")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(max_rows + 1)
    except duckdb.InterruptException as e:
        raise ToolError(f"The query took longer than {timeout_s:.0f} seconds and was stopped. Aggregate more or filter first.") from e
    except duckdb.Error as e:
        raise ToolError(f"{type(e).__name__}: {e}") from e
    finally:
        timer.cancel()
    return cols, rows[:max_rows], len(rows) > max_rows


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:.6g}"
    return "" if v is None else str(v)


def as_csv(cols, rows, truncated: bool) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    w.writerows([[_fmt(v) for v in r] for r in rows])
    text = buf.getvalue()
    notes = []
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit("\n", 1)[0] + "\n"
        notes.append(f"output cut at {MAX_CHARS} characters")
    if truncated:
        notes.append(f"only the first {len(rows)} rows are shown; aggregate or add LIMIT to see the rest")
    return text + (f"[{'; '.join(notes)}]" if notes else f"[{len(rows)} rows]")


@dataclass
class Step:
    tool: str
    input: dict
    ok: bool
    result: str
    ms: int


@dataclass
class Answer:
    question: str
    text: str
    stop: str  # end_turn, refusal, step_limit, max_tokens
    steps: list[Step] = field(default_factory=list)
    charts: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0})


class Analyst:
    """One question at a time. `client` is an anthropic.Anthropic (or a stand-in with the same messages API, for tests)."""

    def __init__(self, client, con, model: str = MODEL, effort: str = EFFORT, max_steps: int = MAX_STEPS, out: Path | None = None):
        self.client, self.con, self.model, self.effort, self.max_steps = client, con, model, effort, max_steps
        self.system = system_prompt(con)
        self.out = out or RUNS / datetime.now().strftime("%Y%m%d-%H%M%S")

    # --- tools ----------------------------------------------------------------------------------------------------------

    def run_sql(self, sql: str, purpose: str = "") -> str:
        return as_csv(*query(self.con, sql))

    def make_chart(self, sql: str, kind: str, x: str, y: list[str], title: str, y_label: str, answer: Answer) -> str:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        cols, rows, more = query(self.con, sql, max_rows=2000)
        missing = [c for c in [x, *y] if c not in cols]
        if missing:
            raise ToolError(f"Columns not in the result: {missing}. The query returned {cols}.")
        if not rows:
            raise ToolError("The query returned no rows to plot.")
        if not 1 <= len(y) <= 3:
            raise ToolError("Give one to three y columns.")
        xi, yis = cols.index(x), [cols.index(c) for c in y]
        xs = [r[xi] for r in rows]
        fig, ax = plt.subplots(figsize=(8, 4.5))
        for c, i in zip(y, yis):
            ys = [r[i] for r in rows]
            if kind == "bar":
                ax.bar([str(v) for v in xs], ys, label=c, alpha=0.85 if len(y) > 1 else 1)
            elif kind == "line":
                ax.plot(xs, ys, label=c)
            else:
                ax.scatter(xs, ys, s=10, label=c)
        if kind == "bar" and len(xs) > 8:
            ax.tick_params(axis="x", rotation=60, labelsize=8)
        ax.set(title=title, xlabel=x, ylabel=y_label)
        if len(y) > 1:
            ax.legend(frameon=False)
        fig.tight_layout()
        self.out.mkdir(parents=True, exist_ok=True)
        path = self.out / f"chart_{len(answer.charts) + 1}.png"
        fig.savefig(path, dpi=130)
        plt.close(fig)
        answer.charts.append(str(path))
        return f"Saved {path.name}: {kind} chart of {len(rows)} rows{' (cut at 2,000)' if more else ''}."

    def _call_tool(self, name: str, args: dict, answer: Answer) -> tuple[str, bool]:
        try:
            if name == "run_sql":
                return self.run_sql(args["sql"], args.get("purpose", "")), True
            if name == "make_chart":
                return self.make_chart(args["sql"], args["kind"], args["x"], list(args["y"]), args["title"],
                                       args["y_label"], answer), True
            return f"Unknown tool {name!r}.", False
        except ToolError as e:
            return str(e), False
        except (KeyError, TypeError) as e:
            return f"Missing or malformed input: {e}", False

    # --- the loop -------------------------------------------------------------------------------------------------------

    def _request(self, messages: list) -> object:
        return self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
            tools=TOOLS,
            messages=messages,
            output_config={"effort": self.effort},
            # If a safety classifier declines, the API re-runs the request on a fallback model it picks by category.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )

    def ask(self, question: str) -> Answer:
        answer = Answer(question, "", "step_limit")
        messages: list = [{"role": "user", "content": question}]
        for _ in range(self.max_steps):
            resp = self._request(messages)
            u = getattr(resp, "usage", None)
            for k in answer.usage:
                answer.usage[k] += getattr(u, k, 0) or 0
            # The whole content goes back unchanged, thinking blocks included, as the API requires.
            messages.append({"role": "assistant", "content": resp.content})
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if resp.stop_reason == "refusal":
                details = getattr(resp, "stop_details", None)
                answer.text, answer.stop = text or f"The model declined to answer ({getattr(details, 'category', None)}).", "refusal"
                break
            if resp.stop_reason == "pause_turn":
                continue
            uses = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason == "max_tokens" and not uses:
                answer.text, answer.stop = text + "\n\n[The answer was cut off at the length limit.]", "max_tokens"
                break
            if not uses:
                answer.text, answer.stop = text, "end_turn"
                break
            results = []
            for b in uses:  # every result goes back in one message, so parallel calls stay paired with their ids
                t0 = time.perf_counter()
                result, ok = self._call_tool(b.name, dict(b.input), answer)
                answer.steps.append(Step(b.name, dict(b.input), ok, result[:500], round(1000 * (time.perf_counter() - t0))))
                log.info("%s %s (%d ms)", b.name, "ok" if ok else "error", answer.steps[-1].ms)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": result, **({} if ok else {"is_error": True})})
            messages.append({"role": "user", "content": results})
        else:
            answer.text = (answer.text or "") + f"\n\n[Stopped after {self.max_steps} steps without a final answer.]"
        self._save(answer)
        return answer

    def _save(self, answer: Answer) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        record = {"question": answer.question, "model": self.model, "effort": self.effort, "stop": answer.stop,
                  "answer": answer.text, "charts": answer.charts, "usage": answer.usage,
                  "steps": [s.__dict__ for s in answer.steps]}
        (self.out / "trace.json").write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")


def main() -> None:
    import anthropic

    p = argparse.ArgumentParser(description="Ask the building energy warehouse a question.")
    p.add_argument("question")
    p.add_argument("--effort", default=EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    analyst = Analyst(anthropic.Anthropic(), connect(), effort=args.effort)
    try:
        a = analyst.ask(args.question)
    except anthropic.AuthenticationError:
        raise SystemExit("No valid credentials. Run `ant auth login`, or set ANTHROPIC_API_KEY.")
    except anthropic.BadRequestError as e:
        raise SystemExit(f"The API refused the request: {e.message}")
    except anthropic.RateLimitError:
        raise SystemExit("Rate limited after retries; try again shortly.")
    except anthropic.APIStatusError as e:
        raise SystemExit(f"API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        raise SystemExit("Could not reach the API; check the connection.")
    print(a.text)
    for c in a.charts:
        print("chart:", c)
    print(f"\n[{len(a.steps)} tool calls, stop: {a.stop}, tokens in/out {a.usage['input_tokens']}/{a.usage['output_tokens']}, "
          f"trace in {analyst.out / 'trace.json'}]")


if __name__ == "__main__":
    main()
