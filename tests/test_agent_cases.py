"""The labelled tickets through a real proxy process, checked from the stored traces.

This is `make eval-local`. It prints the expected versus actual table (run with -s) and
fails on a wrong tool decision, a wrong account argument, a wrong or invented amount in
the customer reply, an incomplete run, or an unscored reply.
"""
import importlib
import sys

import pytest

from conftest import PROXY_KEY, ROOT, fetch

sys.path.insert(0, str(ROOT / "demo_agent"))
import evaluate  # noqa: E402
from cases import CASES  # noqa: E402


@pytest.fixture
def demo(monkeypatch, proxy):
    monkeypatch.setenv("PROXY_URL", f"{proxy}/v1")
    monkeypatch.setenv("PROXY_API_KEY", PROXY_KEY)
    monkeypatch.setenv("DEMO_MODEL", "gpt-4o-mini")
    import demo as module
    return importlib.reload(module)


def test_labelled_cases_pass_through_the_proxy(demo, engine, judge, conn, db):
    runs = {case.id: demo.run_case(case.ticket)["run_id"] for case in CASES}

    # Every call of a run carries its run id, and nothing else does.
    traces_only = evaluate.evaluate(db, runs, require_judge=False)
    assert all(result.checks[0].ok for result in traces_only), evaluate.print_report(traces_only)
    counts = {row["run_id"]: row["n"] for row in fetch(db, "SELECT run_id, count(*) AS n FROM traces GROUP BY run_id")}
    assert counts[runs["late-fee"]] == 4 and counts[runs["login-not-billing"]] == 3

    # Score everything with the stub judge, then check tool, account, amount and judge per case.
    engine.run_once(conn, judge)
    results = evaluate.evaluate(db, runs, require_judge=True)
    evaluate.print_report(results)
    failed = [f"{r.case.id}: {[c.name for c in r.checks if not c.ok]}" for r in results if not r.ok]
    assert not failed, failed
    assert all(float(c.actual.split()[-1]) == 1.0 for r in results for c in r.checks if c.name == "judge")


def rows(*, tool=None, account="4471", reply="We found a $12.50 late payment fee on account 4471.",
         statuses=(200, 200, 200), completed=True):
    """Synthetic trace rows for check_case: triage, investigate (with an optional tool call), reply."""
    import json
    calls = [{"id": "c1", "type": "function", "function": {"name": tool, "arguments": json.dumps({"account_id": account})}}] if tool else None
    return [
        {"id": 1, "status_code": statuses[0], "streamed": False, "response": {}, "tool_calls": None, "eval_status": "scored", "relevance_score": 1},
        {"id": 2, "status_code": statuses[1], "streamed": False, "response": {}, "tool_calls": calls, "eval_status": "skipped", "relevance_score": None},
        {"id": 3, "status_code": statuses[2], "streamed": True, "eval_status": "scored", "relevance_score": 1, "tool_calls": None,
         "response": {"choices": [{"message": {"content": reply}}], "stream_completed": completed}},
    ]


def failing(case_id: str, **kwargs) -> list[str]:
    case = next(c for c in CASES if c.id == case_id)
    return [check.name for check in evaluate.check_case(case, rows(**kwargs), require_judge=True) if not check.ok]


def test_check_case_catches_each_kind_of_mistake():
    assert failing("late-fee", tool="lookup_account") == []
    assert failing("late-fee", tool="lookup_account", reply="We found a $99.99 late payment fee.") == ["amount"]
    assert failing("late-fee", tool="lookup_account", reply="We found the fee and will refund it.") == ["amount"]
    assert failing("late-fee", tool="lookup_account", account="8820") == ["account"]
    assert failing("late-fee", tool=None, reply="We will look into it.") == ["tool", "account", "amount"]
    assert failing("late-fee", tool="lookup_account", statuses=(200, 502, 200)) == ["trace"]
    assert failing("late-fee", tool="lookup_account", completed=False) == ["trace"]
    assert failing("no-discrepancy", tool="lookup_account", account="5150", reply="Your invoice matches your plan.") == []
    assert failing("no-discrepancy", tool="lookup_account", account="5150", reply="We refunded $12.50.") == ["amount"]
    assert failing("login-not-billing", tool=None, reply="We reissued the reset email.") == []
    assert failing("login-not-billing", tool="lookup_account", reply="We reissued the reset email.") == ["tool"]


def test_check_case_accepts_the_formats_a_real_model_may_use():
    assert failing("late-fee", tool="lookup_account", account=4471) == [], "a numeric account id"
    assert failing("late-fee", tool="lookup_account", account=" 4471 ") == [], "padded account id"
    assert failing("late-fee", tool="lookup_account", reply="We found a 12.50 USD late payment fee on account 4471.") == []
    assert failing("late-fee", tool="lookup_account", reply="The fee was 12.5 dollars on account 4471.") == []
