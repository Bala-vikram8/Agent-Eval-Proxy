"""End to end tests: client -> proxy subprocess -> mock upstream subprocess -> Postgres."""
import json
import time

import httpx
import openai
import pytest

from conftest import AUTH, PROXY_KEY, fetch, free_port, wait_for_traces

TICKET = [{"role": "user", "content": "User cannot login, password reset email not arriving."}]
BILLING = [{"role": "user", "content": "Billing discrepancy on my last invoice for account 4471."}]
TOOL = {"type": "function", "function": {"name": "lookup_account", "parameters": {
    "type": "object", "properties": {"account_id": {"type": "string"}}}}}


def client_for(proxy_url: str, key: str = PROXY_KEY, **options) -> openai.OpenAI:
    return openai.OpenAI(base_url=f"{proxy_url}/v1", api_key=key, max_retries=0, **options)


def seen(mock_upstream: str) -> list[dict]:
    """What the mock saw: authorization, run id header and user text per request."""
    return httpx.get(f"{mock_upstream}/mock/seen").json()["requests"]


def seen_total(mock_upstream: str) -> int:
    return httpx.get(f"{mock_upstream}/mock/seen").json()["total"]


def sse_events(response: httpx.Response) -> list[tuple[float, str]]:
    """Read a streamed response and return (arrival time, data payload) per event."""
    events, buffer = [], ""
    for text in response.iter_text():
        buffer += text
        while "\n\n" in buffer:
            event, buffer = buffer.split("\n\n", 1)
            if event.startswith("data: "):
                events.append((time.perf_counter(), event[6:]))
    return events


def test_completion_is_forwarded_and_logged(proxy, db):
    reply = client_for(proxy).chat.completions.create(model="gpt-4o-mini", messages=TICKET)
    assert reply.choices[0].message.content.startswith("Priority: urgent")

    [row] = wait_for_traces(db, 1)
    assert row["model"] == "gpt-4o-mini"
    assert row["status_code"] == 200
    assert row["streamed"] is False
    assert row["messages"] == TICKET
    assert row["response"]["choices"][0]["message"]["content"] == reply.choices[0].message.content
    assert row["prompt_tokens"] == reply.usage.prompt_tokens
    assert row["completion_tokens"] == reply.usage.completion_tokens
    assert row["latency_ms"] >= 0
    assert row["eval_status"] == "pending"
    assert row["run_id"] is None and row["started_at"] is not None and row["redacted"] is True


def test_upstream_error_is_returned_and_logged(proxy, db):
    with pytest.raises(openai.NotFoundError):
        client_for(proxy).chat.completions.create(model="gpt-does-not-exist", messages=TICKET)
    [row] = wait_for_traces(db, 1)
    assert row["status_code"] == 404
    assert row["response"]["error"]["code"] == "model_not_found"
    assert row["prompt_tokens"] is None


def test_stream_reaches_client_incrementally(proxy, db):
    """The mock waits 100 ms between chunks; the first chunk must not wait for the last."""
    body = {"model": "gpt-4o-mini", "messages": TICKET, "stream": True}
    start = time.perf_counter()
    with httpx.stream("POST", f"{proxy}/v1/chat/completions", json=body, headers=AUTH, timeout=30) as response:
        assert response.status_code == 200
        events = sse_events(response)
    end = time.perf_counter()

    payloads = [json.loads(data) for _, data in events if data != "[DONE]"]
    first_content_at = next(t for (t, data) in events
                            if data != "[DONE]" and json.loads(data)["choices"][0]["delta"].get("content"))
    assert end - start > 0.6, "the mock sleeps 100 ms before each of several chunks"
    assert first_content_at - start < (end - start) / 2, "proxy buffered the stream"
    # The proxy asked upstream for usage, but the caller did not, so it must not see that chunk.
    assert all(p["choices"] for p in payloads)
    assert events[-1][1] == "[DONE]"

    streamed_text = "".join(p["choices"][0]["delta"].get("content") or "" for p in payloads)
    [row] = wait_for_traces(db, 1)
    assert row["streamed"] is True
    assert row["response"]["choices"][0]["message"]["content"] == streamed_text
    assert row["response"]["stream_completed"] is True
    assert row["prompt_tokens"] > 0 and row["completion_tokens"] > 0
    assert 0 <= row["ttft_ms"] < row["latency_ms"]


def test_started_at_is_the_request_time_not_the_write_time(proxy, db):
    """A stream takes the better part of a second; the row is written when it ends, but
    started_at must point at the moment the request went upstream."""
    list(client_for(proxy).chat.completions.create(model="gpt-4o-mini", messages=TICKET, stream=True))
    [row] = wait_for_traces(db, 1)
    assert row["started_at"] <= row["created_at"]
    assert (row["created_at"] - row["started_at"]).total_seconds() >= 0.5
    assert abs((row["created_at"] - row["started_at"]).total_seconds() * 1000 - row["latency_ms"]) < 1000


def test_usage_chunk_is_kept_when_caller_asks_for_it(proxy, db):
    stream = client_for(proxy).chat.completions.create(
        model="gpt-4o-mini", messages=TICKET, stream=True, stream_options={"include_usage": True})
    chunks = list(stream)
    assert chunks[-1].choices == [] and chunks[-1].usage.total_tokens > 0
    [row] = wait_for_traces(db, 1)
    assert row["total_tokens"] == chunks[-1].usage.total_tokens


def test_streamed_tool_call_is_rebuilt(proxy, db):
    stream = client_for(proxy).chat.completions.create(
        model="gpt-4o-mini", messages=BILLING, tools=[TOOL], stream=True)
    list(stream)
    [row] = wait_for_traces(db, 1)
    [call] = row["tool_calls"]
    assert call["function"]["name"] == "lookup_account"
    assert json.loads(call["function"]["arguments"]) == {"account_id": "4471"}
    assert row["response"]["choices"][0]["finish_reason"] == "tool_calls"


def test_upstream_dying_mid_stream_is_recorded_as_502(proxy, db):
    """The 200 status is already on the wire when upstream dies, but the trace must not say
    the call succeeded, and the caller must see a broken stream rather than a quiet end."""
    body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "[upstream-dies] ping"}], "stream": True}
    with pytest.raises(httpx.RemoteProtocolError):
        with httpx.stream("POST", f"{proxy}/v1/chat/completions", json=body, headers=AUTH, timeout=30) as response:
            assert response.status_code == 200
            for _ in response.iter_raw():
                pass
    [row] = wait_for_traces(db, 1)
    assert row["status_code"] == 502
    assert row["streamed"] is True
    assert row["response"]["stream_completed"] is False
    assert "RemoteProtocolError" in row["response"]["proxy_error"]
    assert row["response"]["choices"][0]["message"]["content"], "the partial reply is kept"


def test_upstream_error_event_mid_stream_is_recorded_as_502(proxy, db):
    """OpenAI reports a failure after the 200 status line as an error event inside the
    stream and then ends the body cleanly. The OpenAI client raises on it; the trace must
    say 502, not 200."""
    with pytest.raises(openai.APIError):
        list(client_for(proxy).chat.completions.create(
            model="gpt-4o-mini", messages=[{"role": "user", "content": "[upstream-error-event] ping"}], stream=True))
    [row] = wait_for_traces(db, 1)
    assert row["status_code"] == 502
    assert "error event" in row["response"]["proxy_error"]
    assert row["response"]["error"]["type"] == "server_error"
    assert row["response"]["stream_completed"] is False
    assert row["response"]["choices"][0]["message"]["content"], "the partial reply is kept"


def test_stream_ending_before_the_reply_finished_is_recorded_as_502(proxy, db):
    """A clean end of the body with no finish_reason and no [DONE] is not a finished reply."""
    body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "[upstream-no-finish] ping"}], "stream": True}
    with httpx.stream("POST", f"{proxy}/v1/chat/completions", json=body, headers=AUTH, timeout=30) as response:
        assert response.status_code == 200
        events = sse_events(response)
    assert events and events[-1][1] != "[DONE]"
    [row] = wait_for_traces(db, 1)
    assert row["status_code"] == 502
    assert "before the reply finished" in row["response"]["proxy_error"]
    assert row["response"]["stream_completed"] is False


def test_malformed_stream_options_do_not_crash_the_proxy(proxy, db):
    body = {"model": "gpt-4o-mini", "messages": TICKET, "stream": True, "stream_options": "yes"}
    with httpx.stream("POST", f"{proxy}/v1/chat/completions", json=body, headers=AUTH, timeout=30) as response:
        assert response.status_code == 200
        events = sse_events(response)
    assert events[-1][1] == "[DONE]"
    [row] = wait_for_traces(db, 1)
    assert row["status_code"] == 200 and row["response"]["stream_completed"] is True


def test_other_endpoints_are_forwarded_but_not_logged(proxy, db):
    models = client_for(proxy).models.list()
    assert "gpt-4o-mini" in [m.id for m in models.data]
    time.sleep(0.3)
    assert fetch(db, "SELECT count(*) AS n FROM traces")[0]["n"] == 0


def test_run_id_header_is_stored_on_every_call_and_never_forwarded(proxy, mock_upstream, db):
    client = client_for(proxy, default_headers={"x-run-id": "run-abc.1"})
    client.chat.completions.create(model="gpt-4o-mini", messages=TICKET)
    list(client.chat.completions.create(model="gpt-4o-mini", messages=TICKET, stream=True))
    client_for(proxy, default_headers={"x-run-id": "not valid: spaces"}).chat.completions.create(
        model="gpt-4o-mini", messages=TICKET)
    rows = wait_for_traces(db, 3)
    assert [row["run_id"] for row in rows] == ["run-abc.1", "run-abc.1", None]
    assert [request["run_id"] for request in seen(mock_upstream)[-3:]] == [None, None, None]
    assert fetch(db, "SELECT count(*) AS n FROM traces WHERE run_id = 'run-abc.1'")[0]["n"] == 2


def test_proxy_key_is_enforced_and_replaced(start_proxy, database, mock_upstream, db):
    url = start_proxy(DATABASE_URL=database, UPSTREAM_BASE=mock_upstream,
                      UPSTREAM_API_KEY="upstream-key", PROXY_API_KEY="other-secret")
    with pytest.raises(openai.AuthenticationError):
        client_for(url, key="wrong").chat.completions.create(model="gpt-4o-mini", messages=TICKET)
    client_for(url, key="other-secret").chat.completions.create(model="gpt-4o-mini", messages=TICKET)

    keys = [request["authorization"] for request in seen(mock_upstream)]
    assert keys[-1] == "Bearer upstream-key"
    assert "Bearer wrong" not in keys and "Bearer other-secret" not in keys
    assert len(wait_for_traces(db, 1)) == 1  # the rejected call never reached upstream


def test_non_ascii_authorization_header_is_a_401_not_a_500(proxy, db):
    headers = {b"authorization": "Bearer t\xebam-secret".encode("latin-1")}
    response = httpx.post(f"{proxy}/v1/chat/completions", json={"model": "gpt-4o-mini", "messages": TICKET},
                          headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_proxy_refuses_to_start_as_an_open_relay(start_proxy, database, mock_upstream):
    """Holding an upstream key without requiring a proxy key would bill every caller to it."""
    with pytest.raises(RuntimeError, match="PROXY_API_KEY is not set"):
        start_proxy(DATABASE_URL=database, UPSTREAM_BASE=mock_upstream, UPSTREAM_API_KEY="upstream-key")


def test_proxy_refuses_a_proxy_key_without_an_upstream_key(start_proxy, database, mock_upstream):
    """One Authorization header cannot be both the proxy secret and the caller's upstream key."""
    with pytest.raises(RuntimeError, match="holds no upstream key"):
        start_proxy(DATABASE_URL=database, UPSTREAM_BASE=mock_upstream, PROXY_API_KEY="orphan-secret")


def test_non_ascii_authorization_is_a_401_in_pass_through_mode_too(start_proxy, database, mock_upstream):
    url = start_proxy(DATABASE_URL=database, UPSTREAM_BASE=mock_upstream)
    headers = {b"authorization": "Bearer t\xebam".encode("latin-1")}
    response = httpx.post(f"{url}/v1/chat/completions", json={"model": "gpt-4o-mini", "messages": TICKET}, headers=headers)
    assert response.status_code == 401
    assert client_for(url, key="plain-ascii-key").chat.completions.create(model="gpt-4o-mini", messages=TICKET).choices


def test_non_ascii_header_values_are_forwarded_byte_for_byte(proxy, mock_upstream, db):
    headers = {**AUTH, "x-note": "caf\xe9".encode("latin-1")}
    response = httpx.post(f"{proxy}/v1/chat/completions", json={"model": "gpt-4o-mini", "messages": TICKET}, headers=headers)
    assert response.status_code == 200
    assert seen(mock_upstream)[-1]["note"] == "caf\xe9"


def test_openai_key_is_never_sent_to_another_upstream(start_proxy, database, mock_upstream):
    """With no UPSTREAM_API_KEY, the caller's own key is passed through, and OPENAI_API_KEY
    is ignored because the upstream is not api.openai.com. Nothing is injected, so no
    proxy key is needed."""
    url = start_proxy(DATABASE_URL=database, UPSTREAM_BASE=mock_upstream, OPENAI_API_KEY="sk-real-openai-key")
    client_for(url, key="callers-own-key").chat.completions.create(model="gpt-4o-mini", messages=TICKET)
    keys = [request["authorization"] for request in seen(mock_upstream)]
    assert keys[-1] == "Bearer callers-own-key"
    assert "Bearer sk-real-openai-key" not in keys


def test_oversized_bodies_are_refused_before_reaching_upstream(start_proxy, database, mock_upstream, db):
    url = start_proxy(DATABASE_URL=database, UPSTREAM_BASE=mock_upstream, UPSTREAM_API_KEY="upstream-key",
                      PROXY_API_KEY=PROXY_KEY, MAX_BODY_BYTES="2048")
    before = seen_total(mock_upstream)
    big = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "x" * 3000}]}
    # With a Content-Length header the body is refused before it is read.
    assert httpx.post(f"{url}/v1/chat/completions", json=big, headers=AUTH).status_code == 413
    # Chunked, with no Content-Length, it is refused as soon as the limit is crossed.
    raw = json.dumps(big).encode()
    chunked = httpx.post(f"{url}/v1/chat/completions", content=iter([raw[:1500], raw[1500:]]),
                         headers={**AUTH, "content-type": "application/json"})
    assert chunked.status_code == 413
    small = {"model": "gpt-4o-mini", "messages": TICKET}
    assert httpx.post(f"{url}/v1/chat/completions", json=small, headers=AUTH).status_code == 200
    assert seen_total(mock_upstream) == before + 1, "only the small request reached upstream"
    assert len(wait_for_traces(db, 1)) == 1


def test_stored_traces_are_redacted_but_upstream_sees_the_original(proxy, mock_upstream, db):
    text = ("Contact me at jane.doe@example.com or (415) 555-0199, card 4111 1111 1111 1111, "
            "ssn 123-45-6789, key sk-abcdefghijklmnopqrstuvwxyz. Account 4471, $12.50 fee.")
    client_for(proxy).chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": text}])
    assert seen(mock_upstream)[-1]["user"] == text[:300], "redaction applies to storage, not to the request"
    [row] = wait_for_traces(db, 1)
    stored = row["messages"][0]["content"]
    assert row["redacted"] is True
    for placeholder in ("[redacted email]", "[redacted phone]", "[redacted card]", "[redacted ssn]", "[redacted api_key]"):
        assert placeholder in stored
    for secret in ("jane.doe", "555-0199", "4111", "123-45-6789", "sk-abcdef"):
        assert secret not in stored
    assert "Account 4471, $12.50 fee." in stored, "short ids and money are not personal data"


def test_redaction_can_be_switched_off(start_proxy, database, mock_upstream, db):
    url = start_proxy(DATABASE_URL=database, UPSTREAM_BASE=mock_upstream, UPSTREAM_API_KEY="upstream-key",
                      PROXY_API_KEY=PROXY_KEY, REDACT_TRACES="0")
    client_for(url).chat.completions.create(model="gpt-4o-mini",
                                            messages=[{"role": "user", "content": "mail jane.doe@example.com"}])
    [row] = wait_for_traces(db, 1)
    assert row["redacted"] is False and "jane.doe@example.com" in row["messages"][0]["content"]


def test_unreachable_upstream_gives_502_and_is_logged(start_proxy, database, db):
    url = start_proxy(DATABASE_URL=database, UPSTREAM_BASE=f"http://127.0.0.1:{free_port()}")
    response = httpx.post(f"{url}/v1/chat/completions", json={"model": "gpt-4o-mini", "messages": TICKET})
    assert response.status_code == 502
    [row] = wait_for_traces(db, 1)
    assert row["status_code"] == 502 and "ConnectError" in row["response"]["proxy_error"]
    assert row["started_at"] is not None


def test_database_outage_does_not_break_requests(start_proxy, mock_upstream):
    url = start_proxy(DATABASE_URL=f"postgresql://nobody@127.0.0.1:{free_port()}/none",
                      UPSTREAM_BASE=mock_upstream, UPSTREAM_API_KEY="upstream-key", PROXY_API_KEY=PROXY_KEY)
    for _ in range(3):
        reply = client_for(url).chat.completions.create(model="gpt-4o-mini", messages=TICKET)
        assert reply.choices[0].message.content
    assert httpx.get(f"{url}/health").json() == {"status": "ok"}


def test_client_disconnect_mid_stream_is_still_logged(proxy, db):
    body = {"model": "gpt-4o-mini", "messages": TICKET, "stream": True}
    with httpx.stream("POST", f"{proxy}/v1/chat/completions", json=body, headers=AUTH, timeout=30) as response:
        next(response.iter_raw())  # read the first bytes, then hang up
    [row] = wait_for_traces(db, 1)
    assert row["streamed"] is True
    assert row["response"]["stream_completed"] is False
    assert row["status_code"] == 200, "a caller hanging up is not an upstream failure"
