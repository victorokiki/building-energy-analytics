"""The analyst's loop and tools, offline: a scripted stand-in plays the model, on a small made-up warehouse."""

from types import SimpleNamespace as NS

import pytest

from bea import agent as A
from bea import pipeline, quality
from tests.test_pipeline import normal, write_raw


@pytest.fixture
def con(tmp_path):
    write_raw(tmp_path / "raw", {"Site_office_A": normal(), "Site_office_B": normal(80)}, {"Site_office_A": normal(30)})
    path = tmp_path / "w.duckdb"
    w = pipeline.run(tmp_path / "raw", path)
    quality.flag(w)
    w.close()
    c = A.connect(path)
    yield c
    c.close()


def text(t):
    return NS(type="text", text=t)


def tool(i, name, **inp):
    return NS(type="tool_use", id=i, name=name, input=inp)


def reply(*content, stop="end_turn"):
    return NS(content=list(content), stop_reason=stop, usage=NS(input_tokens=100, output_tokens=20, cache_read_input_tokens=0))


class Model:
    """Plays back scripted replies and keeps every request it was sent."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.beta = NS(messages=NS(create=self.create))

    def create(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})
        return self.replies.pop(0)


def analyst(con, model, tmp_path, **kw):
    return A.Analyst(model, con, out=tmp_path / "run", **kw)


def test_runs_sql_and_returns_the_answer(con, tmp_path):
    first = reply(text("Let me count."), tool("t1", "run_sql", sql="select meter, count(*) n from v_ok group by 1 order by 1",
                                             purpose="count"), stop="tool_use")
    m = Model(first, reply(text("Electricity has the most good readings.")))
    a = analyst(con, m, tmp_path).ask("Which meter has more good readings?")
    assert a.stop == "end_turn" and a.text == "Electricity has the most good readings."
    assert [s.tool for s in a.steps] == ["run_sql"] and a.steps[0].ok
    # second request: the assistant turn goes back unchanged, then the result paired with its id
    msgs = m.requests[1]["messages"]
    assert msgs[1] == {"role": "assistant", "content": first.content}
    result = msgs[2]["content"][0]
    assert result["tool_use_id"] == "t1" and "is_error" not in result
    assert result["content"].startswith("meter,n\nchilledwater,")
    req = m.requests[0]
    assert req["model"] == A.MODEL and req["fallbacks"] == "default" and req["output_config"] == {"effort": "medium"}
    assert "thinking" not in req  # Claude Opus 5.5: thinking is always on; it is not sent
    assert (tmp_path / "run" / "trace.json").exists()
    assert a.usage["input_tokens"] == 200


def test_a_failed_query_is_reported_so_the_model_can_fix_it(con, tmp_path):
    m = Model(reply(tool("t1", "run_sql", sql="select nope from v_ok", purpose="x"), stop="tool_use"),
              reply(text("Fixed.")))
    a = analyst(con, m, tmp_path).ask("q")
    r = m.requests[1]["messages"][2]["content"][0]
    assert r["is_error"] is True and "nope" in r["content"]
    assert a.steps[0].ok is False and a.text == "Fixed."


def test_parallel_calls_come_back_in_one_message(con, tmp_path):
    m = Model(reply(tool("a", "run_sql", sql="select 1 as x", purpose="p"), tool("b", "run_sql", sql="select 2 as y", purpose="p"),
                    stop="tool_use"), reply(text("Done.")))
    analyst(con, m, tmp_path).ask("q")
    results = m.requests[1]["messages"][2]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]


def test_step_limit(con, tmp_path):
    loop = [reply(tool(f"t{i}", "run_sql", sql="select 1 as x", purpose="p"), stop="tool_use") for i in range(3)]
    a = analyst(con, Model(*loop), tmp_path, max_steps=3).ask("q")
    assert a.stop == "step_limit" and "Stopped after 3 steps" in a.text


def test_refusal_is_reported_not_treated_as_an_answer(con, tmp_path):
    r = reply(stop="refusal")
    r.stop_details = NS(category="cyber")
    a = analyst(con, Model(r), tmp_path).ask("q")
    assert a.stop == "refusal" and "declined" in a.text


def test_chart_is_drawn_from_a_query(con, tmp_path):
    m = Model(reply(tool("c", "make_chart", sql="select building_id, avg(kwh) kwh from v_ok group by 1 order by 1", kind="bar",
                         x="building_id", y=["kwh"], title="Mean", y_label="kWh"), stop="tool_use"),
              reply(text("Chart saved.")))
    a = analyst(con, m, tmp_path).ask("q")
    assert len(a.charts) == 1 and (tmp_path / "run" / "chart_1.png").stat().st_size > 1000


def test_chart_with_a_wrong_column_is_an_error(con, tmp_path):
    m = Model(reply(tool("c", "make_chart", sql="select 1 as a", kind="line", x="a", y=["b"], title="t", y_label="u"),
                    stop="tool_use"), reply(text("ok")))
    a = analyst(con, m, tmp_path).ask("q")
    assert not a.steps[0].ok and "not in the result" in a.steps[0].result


@pytest.mark.parametrize("sql", [
    "create table x as select 1",
    "insert into dim_meter values ('a', 'b')",
    "select * from read_csv('data/raw/metadata.csv')",
    "copy (select 1) to 'out.csv'",
    "set enable_external_access = true",
    "select 1; drop table dim_meter",
])
def test_the_connection_cannot_write_or_reach_other_files(con, sql):
    with pytest.raises(A.ToolError):
        A.query(con, sql)


def test_long_results_are_cut_and_say_so(con):
    cols, rows, more = A.query(con, "select * from range(500) t(i)")
    out = A.as_csv(cols, rows, more)
    assert len(rows) == A.MAX_ROWS and more and "only the first 100 rows" in out


def test_system_prompt_lists_the_warehouse_tables(con):
    s = A.system_prompt(con)
    assert "- v_ok(" in s and "- dim_building(" in s and "quality" in s


def test_eval_scoring():
    from bea.agent_eval import passes

    assert passes("About 1,234.5 buildings", 1240, "number")  # within 2 %
    assert not passes("About 1,100 buildings", 1240, "number")
    assert passes("The Eagle site is quarantined.", "Eagle", "text")
    assert not passes("No site.", "Eagle", "text")
