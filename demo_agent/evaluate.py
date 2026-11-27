"""Runs the labelled cases through the proxy and checks, from the stored traces alone,
what the agent actually did: which tool it called, with which account, which amount the
customer reply quoted, whether every call of the run was recorded, and whether the judge
scored the reply. Prints expected versus actual per ticket and exits non zero on any
failure or incomplete run.

  DATABASE_URL=... PROXY_URL=... PROXY_API_KEY=... python evaluate.py

Inside Docker: docker compose -f docker-compose.yml -f docker-compose.offline.yml --profile demo run --rm eval-cases
"""
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field

import psycopg2
from psycopg2.extras import RealDictCursor

from cases import CASES, Case, allowed_amounts

# "$12.50", "$ 1,303.00", "12.50 USD" and "12.5 dollars" all count as amounts.
AMOUNT = re.compile(r"\$\s?\d[\d,]*(?:\.\d{1,2})?|\b\d[\d,]*(?:\.\d{1,2})?(?=\s?(?:USD|dollars?)\b)", re.I)
TRACE_TIMEOUT = float(os.getenv("EVAL_TRACE_TIMEOUT", "30"))
JUDGE_TIMEOUT = float(os.getenv("EVAL_JUDGE_TIMEOUT", "120"))


@dataclass
class Check:
    name: str
    expected: str
    actual: str
    ok: bool


@dataclass
class CaseResult:
    case: Case
    run_id: str
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)


def rows_for_run(dsn: str, run_id: str) -> list[dict]:
    with psycopg2.connect(dsn) as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("""SELECT id, started_at, status_code, streamed, response, tool_calls, eval_status,
                              relevance_score, relevance_reason
                       FROM traces WHERE run_id = %s ORDER BY started_at, id""", (run_id,))
        return [dict(row) for row in cur.fetchall()]


def wait_for_run(dsn: str, run_id: str, timeout: float) -> list[dict]:
    """Trace writes are asynchronous. The streamed customer reply is the last call of a run,
    so once its row exists the run is complete; a short grace period catches writer threads
    that commit out of order."""
    deadline = time.time() + timeout
    while True:
        rows = rows_for_run(dsn, run_id)
        if any(row["streamed"] for row in rows) or time.time() > deadline:
            if rows:
                time.sleep(0.3)
                rows = rows_for_run(dsn, run_id)
            return rows
        time.sleep(0.1)


def wait_for_judge(dsn: str, run_id: str, timeout: float) -> list[dict]:
    deadline = time.time() + timeout
    while True:
        rows = rows_for_run(dsn, run_id)
        if rows and all(row["eval_status"] != "pending" for row in rows) or time.time() > deadline:
            return rows
        time.sleep(0.5)


def normalise(amount: str) -> str:
    return f"${float(re.sub(r'[^\d.]', '', amount)):.2f}"


def reply_text(rows: list[dict]) -> str:
    streamed = [row for row in rows if row["streamed"]]
    if not streamed:
        return ""
    choices = (streamed[-1]["response"] or {}).get("choices") or [{}]
    return (choices[0].get("message") or {}).get("content") or ""


def check_case(case: Case, rows: list[dict], require_judge: bool) -> list[Check]:
    checks = []

    streams = [row for row in rows if row["streamed"]]
    completed = [row for row in streams if (row["response"] or {}).get("stream_completed")]
    statuses = sorted({row["status_code"] for row in rows})
    complete = len(rows) >= 3 and statuses == [200] and len(streams) == 1 and len(completed) == 1
    checks.append(Check("trace", "3 or more calls, all 200, one completed stream",
                        f"{len(rows)} calls, statuses {statuses or 'none'}, "
                        f"{len(streams)} streamed, {len(completed)} completed", complete))

    calls = [call for row in rows for call in (row["tool_calls"] or [])]
    names = [call.get("function", {}).get("name") for call in calls]
    expected = [case.expected_tool] if case.expected_tool else []
    checks.append(Check("tool", ", ".join(expected) or "no tool call", ", ".join(names) or "no tool call",
                        names == expected))

    if case.expected_tool:
        actual_account = None
        if calls:
            try:
                raw = json.loads(calls[0].get("function", {}).get("arguments") or "{}").get("account_id")
                # A model may send the id as a number or with stray spaces; the tool accepts both.
                actual_account = str(raw).strip() if raw is not None else None
            except ValueError:
                actual_account = "unparseable arguments"
        checks.append(Check("account", case.expected_account, str(actual_account),
                            actual_account == case.expected_account))

    text = reply_text(rows)
    quoted = {normalise(a) for a in AMOUNT.findall(text)}
    allowed = allowed_amounts(case)
    shown = ", ".join(sorted(quoted)) or "no amount"
    if case.expected_amount:
        checks.append(Check("amount", f"{case.expected_amount} quoted, nothing outside the record", shown,
                            case.expected_amount in quoted and quoted <= allowed))
    else:
        checks.append(Check("amount", "no amount outside the record" if allowed else "no amount quoted", shown,
                            quoted <= allowed))

    if require_judge:
        reply_rows = [row for row in rows if row["streamed"]]
        status = reply_rows[-1]["eval_status"] if reply_rows else "missing"
        score = reply_rows[-1]["relevance_score"] if reply_rows else None
        pending = [row["id"] for row in rows if row["eval_status"] == "pending"]
        failed = [row["id"] for row in rows if row["eval_status"] == "failed"]
        actual = f"reply {status}" + (f" {float(score):.2f}" if score is not None else "")
        if pending or failed:
            actual += f", pending {pending}, failed {failed}"
        checks.append(Check("judge", "reply scored, no pending or failed rows", actual,
                            status == "scored" and not pending and not failed))
    return checks


def evaluate(dsn: str, runs: dict[str, str], require_judge: bool = True) -> list[CaseResult]:
    """runs maps case id to the run id the agent used. Returns one result per case."""
    by_id = {case.id: case for case in CASES}
    results = []
    for case_id, run_id in runs.items():
        case = by_id[case_id]
        rows = wait_for_run(dsn, run_id, TRACE_TIMEOUT)
        if require_judge and rows:
            rows = wait_for_judge(dsn, run_id, JUDGE_TIMEOUT)
        results.append(CaseResult(case, run_id, check_case(case, rows, require_judge)))
    return results


def print_report(results: list[CaseResult]) -> None:
    width = max(len(check.expected) for result in results for check in result.checks)
    for result in results:
        print(f"\n[{result.case.id}] {'PASS' if result.ok else 'FAIL'}  run {result.run_id}")
        print(f"  ticket: {result.case.ticket}")
        for check in result.checks:
            flag = "ok  " if check.ok else "FAIL"
            print(f"  {flag} {check.name:<8} expected {check.expected:<{width}}  actual {check.actual}")
    passed = sum(result.ok for result in results)
    print(f"\n{passed} of {len(results)} cases passed")


def main() -> int:
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        print("Set DATABASE_URL to the Postgres the proxy writes to.", file=sys.stderr)
        return 2
    import demo  # noqa: E402  imported here so check_case can be used without an OpenAI client
    print(f"Running {len(CASES)} labelled cases through {demo.PROXY_URL} with model {demo.MODEL}")
    runs = demo.run_demo(verbose=False)
    results = evaluate(dsn, runs, require_judge=True)
    print_report(results)
    return 0 if all(result.ok for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
