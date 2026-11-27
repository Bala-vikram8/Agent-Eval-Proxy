"""Eval worker tests against Postgres, with the mock upstream acting as the judge."""
import contextlib
import json

import psycopg2
import pytest
from psycopg2.extras import Json

from conftest import fetch

TOOL_RESULT = json.dumps({"account_id": "4471", "plan": "$40.00", "last_invoice": "$52.50",
                          "adjustments": [{"description": "late payment fee", "amount": "$12.50"}]})


def add_trace(dsn, *, user="How do I change my profile picture?", reply=None, status=200, tool_calls=None,
              tool_result=None, system="Be brief.", streamed=False, stream_completed=True):
    message = {"role": "assistant", "content": reply}
    if tool_calls:
        message["tool_calls"] = tool_calls
    response = {"choices": [{"index": 0, "message": message}]} if status == 200 else {"error": {"message": "x"}}
    if streamed:
        response["stream_completed"] = stream_completed
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    if tool_result is not None:
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "lookup_account", "arguments": '{"account_id": "4471"}'}}]})
        messages.append({"role": "tool", "tool_call_id": "c1", "content": tool_result})
    with contextlib.closing(psycopg2.connect(dsn)) as c, c, c.cursor() as cur:
        cur.execute(
            "INSERT INTO traces (model, messages, response, status_code, streamed) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            ("gpt-4o-mini", Json(messages), Json(response), status, streamed),
        )
        return cur.fetchone()[0]


def statuses(dsn) -> dict[int, dict]:
    return {r["id"]: r for r in fetch(dsn, "SELECT * FROM traces ORDER BY id")}


def test_every_trace_ends_scored_or_skipped(engine, judge, conn, db):
    good = add_trace(db, reply="Open Settings, choose Profile, then select Change picture.")
    off_topic = add_trace(db, reply="Your invoice has a $12.50 adjustment.")
    tool_only = add_trace(db, reply=None, tool_calls=[{"id": "c1", "type": "function",
                                                         "function": {"name": "lookup", "arguments": "{}"}}])
    error = add_trace(db, status=429)

    assert engine.run_once(conn, judge) == 4
    rows = statuses(db)
    assert rows[good]["eval_status"] == "scored" and float(rows[good]["relevance_score"]) == 1.0
    assert rows[off_topic]["eval_status"] == "scored" and float(rows[off_topic]["relevance_score"]) == 0.0
    assert "$12.50" in rows[off_topic]["relevance_reason"], "the stub names the amount the context never had"
    assert rows[good]["judge_prompt_tokens"] > 0 and rows[good]["judge_model"] == engine.JUDGE_MODEL
    assert rows[tool_only]["eval_status"] == "skipped" and "tool call" in rows[tool_only]["eval_error"]
    assert rows[error]["eval_status"] == "skipped" and "429" in rows[error]["eval_error"]
    assert engine.run_once(conn, judge) == 0, "nothing should be judged twice"


def test_wrong_amount_scores_zero_even_with_the_same_words(engine, judge):
    """The earlier stub scored shared keywords only, so $12.50 and $99.99 were equal."""
    context = "Ticket: invoice for account 4471 is higher.\nFindings: the difference is a $12.50 late payment fee."
    wrong = engine.judge(judge, "Reply to the customer.", context, "",
                         "We found a $99.99 late payment fee on account 4471 and will refund it.")
    right = engine.judge(judge, "Reply to the customer.", context, "",
                         "We found a $12.50 late payment fee on account 4471 and will refund it.")
    assert wrong["score"] == 0.0 and "$99.99" in wrong["reason"]
    assert right["score"] == 1.0
    worded = engine.judge(judge, "Reply to the customer.", context, "",
                          "We found a 99.99 USD late payment fee on account 4471 and will refund it.")
    assert worded["score"] == 0.0, "an amount written without a dollar sign is still an amount"


def test_account_known_only_from_the_tool_result_is_supported(engine, judge, conn, db):
    findings = "Account 4471 was billed $52.50 against a $40.00 plan; the difference is a $12.50 late payment fee."
    trace = add_trace(db, user="Why is my last invoice higher than usual?", reply=findings, tool_result=TOOL_RESULT)
    engine.run_once(conn, judge)
    assert float(statuses(db)[trace]["relevance_score"]) == 1.0


def test_incomplete_streams_are_skipped_not_scored(engine, judge, conn, db):
    """A caller that hangs up leaves a 200 row with a truncated reply; it is not judged."""
    truncated = add_trace(db, reply="Open Settings, choose", streamed=True, stream_completed=False)
    finished = add_trace(db, reply="Open Settings, choose Profile, then select Change picture.", streamed=True)
    engine.run_once(conn, judge)
    rows = statuses(db)
    assert rows[truncated]["eval_status"] == "skipped" and "did not complete" in rows[truncated]["eval_error"]
    assert rows[finished]["eval_status"] == "scored"


def test_tool_results_reach_the_judge(engine, judge, conn, db):
    """A findings turn quotes amounts that only exist in the tool result. The judge must see
    that result, otherwise every correct findings turn would score as a contradiction."""
    findings = "Account 4471 was billed $52.50 against a $40.00 plan; the difference is a $12.50 late payment fee."
    with_tool = add_trace(db, user="Why is my invoice for account 4471 higher?", reply=findings, tool_result=TOOL_RESULT)
    without_tool = add_trace(db, user="Why is my invoice for account 4471 higher?", reply=findings)
    engine.run_once(conn, judge)
    rows = statuses(db)
    assert float(rows[with_tool]["relevance_score"]) == 1.0
    assert float(rows[without_tool]["relevance_score"]) == 0.0


def test_judge_input_is_redacted(engine):
    messages = [{"role": "system", "content": "Rules"},
                {"role": "user", "content": "Mail jane.doe@example.com about account 4471"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function",
                                                                      "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "card 4111 1111 1111 1111 on file"}]
    response = {"choices": [{"message": {"content": "Done, I emailed jane.doe@example.com"}}]}
    system, user, tools, reply = engine.extract_exchange(messages, response)
    assert user == "Mail [redacted email] about account 4471"
    assert tools == "card [redacted card] on file"
    assert reply == "Done, I emailed [redacted email]"
    assert "jane.doe" not in json.dumps(engine.judge_messages(system, user, tools, reply))


def test_judge_failures_are_capped_and_do_not_block_the_queue(engine, judge, conn, db):
    failing = add_trace(db, reply="[judge-fail] this reply makes the mock judge return HTTP 500")
    behind = add_trace(db, reply="Open Settings, choose Profile, then select Change picture.")

    engine.run_once(conn, judge)
    rows = statuses(db)
    assert rows[failing]["eval_status"] == "failed"
    assert rows[failing]["eval_attempts"] == engine.MAX_ATTEMPTS
    assert "InternalServerError" in rows[failing]["eval_error"]
    assert rows[behind]["eval_status"] == "scored"


def test_retries_wait_for_backoff(engine, judge, conn, db, monkeypatch):
    monkeypatch.setattr(engine, "RETRY_BASE_SECONDS", 60)
    failing = add_trace(db, reply="[judge-fail] still failing")

    assert engine.run_once(conn, judge) == 1, "one attempt, then the row waits"
    row = statuses(db)[failing]
    assert row["eval_status"] == "pending" and row["eval_attempts"] == 1
    assert fetch(db, "SELECT eval_next_attempt_at > now() + interval '50 seconds' AS later FROM traces")[0]["later"]


def test_workers_never_claim_the_same_row(engine, judge, conn, db):
    first = add_trace(db, reply="Open Settings, choose Profile, then select Change picture.")
    second = add_trace(db, reply="Settings, then Profile, then Change picture.")
    with contextlib.closing(psycopg2.connect(db)) as other:
        with other.cursor() as cur:
            cur.execute(engine.CLAIM_SQL)  # worker A holds a lock on the first row
            assert cur.fetchone()[0] == first
            assert engine.process_one(conn, judge)  # worker B skips it
            other.rollback()
    rows = statuses(db)
    assert rows[first]["eval_status"] == "pending"
    assert rows[second]["eval_status"] == "scored"


@pytest.mark.parametrize("content, message", [
    ('{"score": 1.4, "reason": "x"}', "out of range"),
    ("not json", "Expecting value"),
    ('{"reason": "no score"}', "score"),
])
def test_bad_judge_output_is_rejected(engine, content, message):
    with pytest.raises((ValueError, KeyError), match=message):
        engine.parse_verdict(content)


def test_exchange_extraction_handles_content_parts(engine):
    messages = [{"role": "developer", "content": "Rules"},
                {"role": "user", "content": [{"type": "text", "text": "Where is my order?"}]}]
    response = {"choices": [{"message": {"content": "It ships today."}}]}
    assert engine.extract_exchange(messages, response) == ("Rules", "Where is my order?", "", "It ships today.")
    assert engine.extract_exchange(messages, {"choices": [{"message": {"content": "  "}}]}) is None
