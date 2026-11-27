# Design notes

Why the code is shaped the way it is, what each choice costs, and what I would change next.

## Request path

1. The agent calls `http://localhost:8000/v1/...` with any OpenAI client. Only the base URL and the API key change.
2. The proxy runs in one of two modes. Inject: it holds an upstream key, so the caller must present `PROXY_API_KEY`, which is swapped for the upstream key; it refuses to start without the proxy key, because a proxy that injects a key for anonymous callers is an open relay billed to that key. Pass through: it holds no upstream key and forwards the caller's own `Authorization`. A proxy key without an upstream key is refused at start, because one `Authorization` header cannot be both the proxy secret and the upstream key. A non ASCII `Authorization` value is a 401 in either mode, never a 500: credentials are ASCII by definition, and the comparison runs on ASCII bytes.
3. The body is read up to `MAX_BODY_BYTES` and refused with 413 beyond that, before it is held in memory.
4. The `x-run-id` header, if present and well formed, becomes the trace's `run_id`. It is dropped before forwarding, along with connection level headers and the caller's `Authorization`. Everything else is forwarded as raw bytes, byte for byte: httpx re-encodes string header values as ASCII, which is where a stray accented character used to turn into a 500.
5. Anything that is not `POST /v1/chat/completions` is forwarded and never recorded.
6. A chat completion is timed from the moment it is sent upstream. The wall clock at that instant is stored as `started_at`; the monotonic clock measures latency. For a normal response the proxy reads the body, returns it, and queues a trace. For a stream it relays each server sent event as soon as the event is complete, and queues the trace when the stream ends, fails, or the caller disconnects.

## Streaming

* Usage only arrives in a stream when the request sets `stream_options.include_usage`. The proxy adds that flag so it can record token counts. If the caller did not ask for it, the extra final chunk (empty `choices`, filled `usage`) is removed before the caller sees it, because code that reads `chunk.choices[0]` would crash on it.
* `streaming.StreamAccumulator` splits the byte stream into events, which can arrive split across reads, and rebuilds the final message, including tool calls whose arguments arrive in pieces.
* Time to first token is measured at the first content or tool call delta, not at the first byte, because the first chunk usually carries only the role.
* If the caller hangs up, the generator is cancelled. The trace is queued first and the upstream connection is then closed inside a shielded cancel scope, so a disconnect still produces a trace marked `stream_completed: false` with status 200: the upstream did nothing wrong.
* If the upstream fails mid stream, the 200 status line is already on the wire and cannot be taken back. The trace does not inherit it. Three failures are recognised and recorded as 502 with the reason and the partial reply: the connection drops (the exception is re-raised so the caller's connection is cut rather than ending in a stream that quietly stops short); the upstream sends an error event inside the stream, which OpenAI does after a 200 and which the OpenAI client raises on; and the stream ends cleanly with no `finish_reason` and no `[DONE]`. The eval worker skips non 200 rows and any stream that did not complete, so a truncated reply is never scored.

## Logging stays off the request path

* Traces are written by `store.TraceStore`, a thread pool with one Postgres connection per thread. The event loop only hands over a dict. The redaction hook runs in the writer thread for the same reason.
* Observability must not take the application down. If Postgres is unreachable the write is dropped with a warning and requests keep flowing. There is a test for exactly this.
* The cost of that choice: a trace still in the queue is lost if the proxy is killed. A durable local buffer would fix it.
* An earlier version opened a new HTTP client and wrote to Postgres synchronously inside the async handler, and collapsed under concurrency. The benchmark in the README measures the current version; the earlier numbers are not reproducible from this repository and are not quoted.

## Redaction

* `proxy/redact.py` replaces email addresses, card numbers, US social security numbers, phone numbers, API keys and bearer tokens with labelled placeholders. The proxy applies it to `messages`, `response` and `tool_calls` before the INSERT and sets `redacted = true` on the row. The eval worker applies the same function to the system prompt, request, tool results and reply before building the judge prompt, so rows written before the hook existed, or by a proxy running with `REDACT_TRACES=0`, still never reach the judge raw.
* It is pattern based on purpose: no model call, no network, deterministic, testable. The cost is that it catches identifiers, not meaning. A name in free text passes through. Treat it as a floor.
* Two deliberate trade offs: a digit run only counts as a card number when it passes the Luhn check, so millisecond timestamps and most long ids survive; and a bare ten digit number is treated as a phone number, because nothing in the text distinguishes the two. If your agents carry ten digit ids, adjust the pattern in `proxy/redact.py`.
* Every pattern is bounded, so a tool result carrying a large hex or base64 blob is scanned in linear time. The first version of the email pattern was not, and a 100 KB blob held the interpreter lock for seconds inside the writer thread, which stalled every request. There is a test with a time limit for this.
* The request itself is forwarded unchanged. Redaction is about what is stored and what the judge sees, not about what the model sees.

## Keys

* `UPSTREAM_API_KEY` is used for the upstream when set.
* `OPENAI_API_KEY` is only used when the upstream is `https://api.openai.com`, so pointing `UPSTREAM_BASE` at another server cannot leak it. The eval worker follows the same rule for the judge.
* With no upstream key configured, the caller's own `Authorization` header passes through.
* Under compose, `PROXY_API_KEY` falls back to `local-dev-key` when unset; set it empty together with no upstream key for pass through mode.
* Every published port binds to 127.0.0.1, and the dashboard takes a password through `DASHBOARD_PASSWORD`. Streamlit has no HTTP basic auth of its own; the password gate is the equivalent, checked once per session.

## Eval queue

* Every trace starts as `pending` and ends as `scored`, `skipped` or `failed`. Skipped and failed rows carry the reason in `eval_error`, so nothing silently disappears.
* A worker claims one row at a time with `SELECT ... FOR UPDATE SKIP LOCKED` inside its own transaction. Several workers can share the queue, and a row that breaks the judge cannot roll back other rows.
* Rows are skipped, not judged, when the upstream returned an error, including a stream that failed, when a stream did not complete because the caller hung up, or when the reply has no text, for example a turn that only calls a tool.
* A judge error schedules a retry with exponential backoff (`JUDGE_RETRY_BASE_SECONDS`, default 30) and gives up after `JUDGE_MAX_ATTEMPTS` (default 3). An earlier version retried failures every 30 seconds forever, and a crash on tool call turns stopped every older trace from being scored.
* To requeue failed rows after fixing the judge: `UPDATE traces SET eval_status = 'pending', eval_attempts = 0, eval_next_attempt_at = now() WHERE eval_status = 'failed';`

## Judge

* It measures whether the reply addresses the last user request, given the system prompt and the tool results the assistant received after that request, and whether the amounts, account numbers and dates it states appear in that context. It does not check facts it was not shown. The earlier version never showed the judge the tool results, so a findings turn that correctly quoted a fee from a billing record looked like an invention.
* Temperature 0, JSON mode, and a parser that rejects missing or out of range scores, so a malformed verdict is an error, not a silent 0.5.
* Inputs are cut to a little over 4,000 characters, redacted, then cut to 4,000, so redaction never scans a whole conversation history and a placeholder is never split by the cut.
* The judge's own token usage is stored and priced. Grading every call with an LLM can cost as much as the calls themselves, so the dashboard shows both, and a judge model without a price row is flagged rather than counted as free.
* The offline stub judge is selected by the model name `mock-judge`, not by matching the prompt text, so the judge prompt can change without breaking the offline stack as long as the four tag names stay. The stub checks that every amount (`$12.50`, `12.50 USD`) and account number in the reply appears in the context, including the JSON of tool results, then scores keyword overlap. A reply that quotes $99.99 where the record says $12.50 scores 0.0; the earlier stub, which only counted shared words, gave both 1.0.
* Known weakness: the reply under test is inside the judge prompt, so a reply can try to steer the score. The prompt tells the judge that tagged text is data, which helps but is not a guarantee. The judge has not been calibrated against human labels; see the last section.

## Labelled cases

* `demo_agent/cases.py` holds four tickets, the three billing records behind them, and per case expectations: the tool to call or not call, the account argument, and the amount the customer reply must quote. The amounts live only in the records, so an agent cannot pass by echoing the ticket. The fourth ticket names an account but is an access problem; calling the billing tool there is a failure.
* The agent sends one `x-run-id` per `agent.invoke()`. `demo_agent/evaluate.py` reads each run back by that id and checks the stored traces only: tool calls and arguments, the streamed reply's amounts against the record, status codes, stream completion, and the judge's status. It prints expected versus actual per ticket and exits non zero on any miss or incomplete run. The same function runs in pytest against subprocess servers and inside the Docker stack.
* What this is and is not: it is a regression check with ground truth attached, on four synthetic cases, against a deterministic mock by default. It is not a measurement of a real model's accuracy. Against a real model, the same command runs unchanged and the expected versus actual table is the point.

## Data model

* One `traces` table. Raw JSON (`messages`, `response`, `tool_calls`) sits next to typed columns for anything that gets aggregated. `started_at` is the request time, `created_at` the write time, `run_id` the agent run, `redacted` whether the hook ran.
* Cost is never stored. `traces_enriched` joins token counts to `model_prices`, so a price correction fixes history. An unknown model shows as `unpriced`, an unknown judge model as `judge_unpriced`; neither is counted as $0. Dated model ids such as `gpt-4o-mini-2024-07-18` fall back to their family price.
* `trace_summary` and `model_summary` hold every aggregate the dashboard shows, using `percentile_cont` for p50 and p95. The dashboard itself only formats numbers.
* `sql/init.sql` is idempotent and runs on every start through the `migrate` service. It upgrades databases created by the two earlier versions of this project: renames the old score columns, converts `created_at` to `timestamptz`, keeps existing scores, drops the stored cost column, and estimates `started_at` for old rows from their write time and latency.

## Performance limits

* Sequential overhead is a few milliseconds (see the README table).
* Under heavy concurrency on a small machine the proxy is CPU bound. Request and response bodies are parsed as JSON and every call passes through httpx and the ASGI stack in Python. Taking the database away did not raise throughput, so the trace writes are not the bottleneck.
* The benchmark sends one short, non streamed body. The streaming relay and realistic multi turn bodies are not measured.
* Ways to scale: more uvicorn workers or replicas behind a load balancer, or a gateway in Go or Rust when throughput matters more than readability.

## What I would do next

1. Calibrate the judge: label a few hundred real replies by hand, run the judge over them with a model other than the one under test, and publish its agreement with the labels. Until then the score is a signal, not a measurement.
2. Retention: partition `traces` by month and drop or archive old partitions. Agents resend the whole history every turn, so `messages` grows fast.
3. Sample the judge (for example 10 percent of traffic) or use a batch API, to cut judge cost.
4. Record the Responses API as well as chat completions.
5. Export spans with the OpenTelemetry GenAI conventions once they stabilise, so traces can flow into existing observability tools.
