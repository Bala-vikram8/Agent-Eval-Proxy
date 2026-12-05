# AgentEval Proxy

[![CI](https://github.com/Bala-vikram8/Agent-Eval-Proxy/actions/workflows/ci.yml/badge.svg)](https://github.com/Bala-vikram8/Agent-Eval-Proxy/actions/workflows/ci.yml)

**Chat Completions tracing proxy with asynchronous answer relevance scoring.**

An OpenAI compatible proxy that records successful `POST /v1/chat/completions` calls, streamed or not, in Postgres, groups the calls of one agent run under a run id, scores each text reply for relevance with a judge model after the fact, and checks a set of labelled support tickets against what the stored traces say the agent did. One Streamlit page shows error rates, latency, cost and scores. An agent using the Chat Completions API can plug in by changing its base URL and configuring authentication. This is a local engineering project, not a hosted service and not a safety control. Trace collection is best effort, not a guarantee that every request is durably recorded.

### Dashboard

Summary metrics after running the four labelled cases. Offline mode uses the mock model `mock-small` and the stub judge `mock-judge`, so replies and scores are synthetic and cost nothing.

![AgentEval summary](screenshots/traces_1.png)

Recent traces grouped by `run_id`. The table shows status, latency, token counts and the judge score for each call. Tool calls and reply text are stored but are not shown in this view. The four labelled cases all scored 1.00. The single error row is the deliberate request to a non-existent model that the demo sends at the end.

![AgentEval traces](screenshots/traces_2.png)

## What is in it

* **An evaluation queue in Postgres.** Every trace starts `pending` and ends `scored`, `skipped` with a reason (upstream error, tool call turn with no text) or `failed` after three judge attempts with exponential backoff. Workers claim rows with `SELECT ... FOR UPDATE SKIP LOCKED`, so several workers can share the queue without waiting on rows currently locked by another worker. A test proves two workers never claim the same row.
* **Tested in place upgrades.** `sql/init.sql` is idempotent and runs on every start. The test suite applies it on top of frozen copies of the two earlier schemas and checks that existing scores survive, the stored cost column is dropped, and old rows get an estimated `started_at`.
* **Run ids.** The agent sends an `x-run-id` header once per `agent.invoke()`; the proxy strips it before forwarding and stores it on every call of that run, indexed, so a run can be read back in order.
* **Labelled cases.** Four synthetic tickets whose expected tool decision and expected amount never appear in the ticket text; the account number does, because the agent has to pass it to the tool. `make eval` runs them through the proxy and checks the stored traces, printing expected versus actual per ticket and exiting non zero on a miss or an incomplete run.
* **Streaming relay.** Events reach the caller as they arrive while the proxy rebuilds the reply, including tool calls whose arguments come in pieces. Time to first token is measured at the first content or tool delta. A caller hanging up still produces a trace. An upstream that drops the connection, sends an error event inside the stream, or ends the stream before the reply finished produces a trace marked 502, not 200, and the judge skips every stream that did not complete.
* **Logging off the request path.** Trace writes run in a thread pool after the response is on its way. If Postgres is down, requests continue and the trace is dropped with a warning.
* **Redaction before storage and before the judge.** Email addresses, card numbers, phone numbers, US social security numbers, API keys and bearer tokens are replaced with labelled placeholders before a row is written, and again before any text reaches the judge.
* **Cost in SQL.** Cost is never stored. Views join token counts to a `model_prices` table, so a price fix corrects history. A model without a price shows as unpriced instead of $0, and so does a judge model without a price.
* **Judge.** A judge model grades whether the reply addresses the last user request given the system prompt and the tool results the assistant received, and whether the amounts, account numbers and dates it states appear in that context. It does not check facts it was not shown.

[docs/DESIGN.md](docs/DESIGN.md) explains each decision and its tradeoffs.

## How it works

```mermaid
flowchart LR
    A[Agent<br/>x-run-id per run] -->|OpenAI API calls| P[Proxy<br/>FastAPI]
    P -->|forwarded| U[OpenAI or any<br/>compatible upstream]
    P -.->|redact, then trace| DB[(Postgres)]
    DB <-->|claim trace, save score| W[Eval worker]
    W -->|grading prompt| J[LLM judge]
    DB -->|SQL views| D[Streamlit dashboard]
    DB -->|rows per run id| C[Case checks<br/>make eval]
```

## Quick start

Offline, no API key needed. A mock upstream plays the model and the judge:

```bash
make eval        # builds the offline stack, runs the four labelled tickets, checks them, exits non zero on a miss
```

Or step by step:

```bash
docker compose -f docker-compose.yml -f docker-compose.offline.yml up --build -d
docker compose -f docker-compose.yml -f docker-compose.offline.yml --profile demo run --rm eval-cases
```

Against OpenAI:

```bash
cp .env.example .env            # set OPENAI_API_KEY and PROXY_API_KEY
docker compose up --build -d
docker compose --profile demo run --rm eval-cases
```

Open the dashboard at http://localhost:8501. The demo is a small LangGraph support agent: for each ticket it classifies the ticket, decides whether to call a `lookup_account` tool, reads the record back, and streams a reply. It finishes with one request to a model that does not exist, so error tracking has something to show.

## The labelled cases

`demo_agent/cases.py` holds the tickets, the expectations and the three billing records the `lookup_account` tool returns. The amounts exist only in the records, never in the tickets.

| Case | Ticket | Expected tool | Account | Amount the reply must quote |
|---|---|---|---|---|
| late-fee | invoice for account 4471 is higher than usual | lookup_account | 4471 | $12.50 |
| roaming-charge | a charge on account 8820's bill the customer does not recognise | lookup_account | 8820 | $37.00 |
| no-discrepancy | account 5150 thinks it was overcharged | lookup_account | 5150 | none: the record matches the plan |
| login-not-billing | cannot log in to account 4471, reset email missing | none | | none |

`make eval` (Docker) or `make eval-local` (pytest against your own Postgres) runs them and prints, per ticket:

```
[late-fee] PASS  run 3f1c...
  ticket: My last invoice for account 4471 is higher than usual. Can you check what happened?
  ok   trace    expected 3 or more calls, all 200, one completed stream   actual 4 calls, statuses [200], 1 streamed, 1 completed
  ok   tool     expected lookup_account                                   actual lookup_account
  ok   account  expected 4471                                             actual 4471
  ok   amount   expected $12.50 quoted, nothing outside the record        actual $12.50
  ok   judge    expected reply scored, no pending or failed rows          actual reply scored 1.00
```

The checks read only the stored traces: tool calls and their arguments, the streamed customer reply, status codes and completion flags, and the judge's status. Any failed check, a run with missing calls, or a reply the judge has not scored makes the command exit with status 1. CI runs this both as a pytest job and inside the Docker stack.

## Tracing your own agent

```python
import uuid
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="your PROXY_API_KEY")  # the proxy adds the upstream key
run = client.with_options(default_headers={"x-run-id": uuid.uuid4().hex})       # one id per agent run
run.chat.completions.create(model="gpt-4o-mini", messages=[...])
```

Every call made through `run` lands with the same `run_id`. Read a run back with `SELECT * FROM traces WHERE run_id = ... ORDER BY started_at`.

## Configuration

Set these in `.env`. Every published port binds to 127.0.0.1.

| Variable | Default | Purpose |
|---|---|---|
| `OPENAI_API_KEY` | | Used for api.openai.com only, by the proxy and the judge |
| `PROXY_API_KEY` | `local-dev-key` in compose when unset | Callers send it as their API key. Required whenever the proxy holds an upstream key, refused when it holds none. In compose, set it empty (`PROXY_API_KEY=`) with no upstream key for pass through mode |
| `UPSTREAM_BASE` | `https://api.openai.com` | Any OpenAI compatible server |
| `UPSTREAM_API_KEY` | | Key for a non OpenAI upstream. With no upstream key at all, callers' own keys pass through and no proxy key is needed |
| `MAX_BODY_BYTES` | `4194304` | Largest request body accepted; bigger requests get 413 before they are read |
| `REDACT_TRACES` | `1` | Redact stored traces and judge input. `0` turns it off |
| `JUDGE_MODEL` | `gpt-4o-mini` | Judge model. It must support temperature 0 and JSON mode. The offline stack uses `mock-judge` |
| `JUDGE_BASE_URL`, `JUDGE_API_KEY` | | Point the judge at another server |
| `DEMO_MODEL` | `gpt-4o-mini` | Model the demo agent uses |
| `DASHBOARD_PASSWORD` | | When set, the dashboard asks for it before showing anything |

Prices ship for `gpt-4o-mini` and the two offline mock models. Add every other model you call, in USD per million tokens, or the dashboard flags its traces as unpriced:

```bash
docker compose exec postgres psql -U agenteval -c \
  "INSERT INTO model_prices (model, input_usd_per_mtok, output_usd_per_mtok) VALUES ('your-model', 1.00, 4.00)"
```

## Security defaults

* The proxy will not start as an open relay: if it holds an upstream key, `PROXY_API_KEY` must be set. It also refuses a proxy key without an upstream key, since one `Authorization` header cannot be both. A bad or non ASCII `Authorization` header gets a 401 in either mode; other headers are forwarded byte for byte.
* Request bodies above `MAX_BODY_BYTES` are refused with 413 before being read into memory.
* Stored traces and judge input pass through the redaction hook. It is pattern based and catches identifiers, not every kind of personal data.
* The dashboard has no authentication unless `DASHBOARD_PASSWORD` is set. Without it, anyone who can reach port 8501 can read every stored trace, so keep the port bound to 127.0.0.1, which compose does by default. The page says so when no password is configured.
* Do not send confidential or regulated data through this version. There is no retention policy, no access control on Postgres, and no encryption at rest.

## Measured

What the proxy adds, from `bench/overhead.py`: the mock upstream, the proxy, Postgres and the load generator all on one 2 vCPU Linux VM. The benchmark sends one short, non streamed request; the streaming path is not measured.

| Scenario | Direct p50 / p95 | Through proxy p50 / p95 | Throughput direct / proxy |
|---|---|---|---|
| Sequential, upstream answers instantly | 1.1 / 1.5 ms | 3.6 / 6.4 ms | |
| 50 concurrent clients, upstream takes 100 ms | 105 / 346 ms | 313 / 1,303 ms | 354 / 104 req/s |

* One request at a time, the proxy adds about 2.5 ms at p50 and 5 ms at p95.
* Under 50 concurrent clients this small VM runs out of CPU at about 100 requests per second through the proxy. Request and response bodies are parsed in Python on every call. The hand-off to the writer threads is currently the limiter under concurrency.
* All 3,050 proxied requests in the benchmark were recorded.

Numbers depend on the machine; rerun the script on yours.

## Tests

`pytest` runs against a real Postgres, with the proxy and the mock upstream as separate processes: streaming that reaches the client incrementally, a client hanging up mid stream, an upstream that drops the connection, sends an error event or never finishes, streamed tool calls, the open relay refusal and the ambiguous key refusal, non ASCII headers, oversized bodies, run ids, redaction and its cost on large blobs, judge retries and the attempt cap, tool results reaching the judge, truncated streams being skipped, two workers sharing the queue, upgrades from both earlier schemas, the dashboard rendered headlessly with and without a password, and the four labelled cases end to end. CI also builds every Docker image and runs the cases inside the offline stack (`scripts/e2e_offline.sh`).

```bash
pip install -r requirements-dev.txt
export TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres  # tests create and drop their own databases
pytest
make eval-local          # only the labelled cases, with the expected versus actual table
python bench/overhead.py
scripts/e2e_offline.sh
```

## Limitations

* Only chat completions are recorded. Other endpoints, including the Responses API, pass through without a trace.
* There is no native MCP instrumentation. The proxy can observe function calls and tool results included in intercepted model traffic, but cannot independently observe MCP discovery, tool server execution, or verify whether an external business action succeeded.
* The judge measures relevance and consistency with the context it is shown (system prompt, request, tool results). It does not establish that a reply is true, safe or compliant. Its score is not a safety guarantee, and it has not been calibrated against human labels.
* The reply being judged is part of the judge input and can attempt to manipulate the score.
* The offline judge is a stub that compares amounts, account numbers and keywords. The four synthetic cases exercise the evaluation pipeline and deterministic trace checks; they do not establish real model accuracy, judge calibration, or production reliability.
* No drift baselines, alerts or quality gates beyond the labelled case check.
* Redaction is pattern based. Retention, deletion and access control on Postgres are not implemented.
* In process trace writes have no durability guarantee or bounded queue. A database outage or an abrupt proxy shutdown loses the traces in flight.

## Before deploying anywhere

This repository is **not ready for production traffic or sensitive customer data**. In priority order, what it would need:

1. **Privacy and access:** retention and deletion, access control on Postgres, secrets management, encryption at rest, and a redaction policy reviewed for the data involved.
2. **Reliable trace ingestion:** a bounded, durable queue with backpressure, retries and visibility into dropped traces.
3. **Evaluation you can trust:** a labelled dataset from real traffic, a judge error rate measured against those labels with a judge model different from the one under test, and a regression gate on it.
4. **Operational monitoring:** per agent baselines and drift alerts, queue depth and worker health, structured logs.
5. **Delivery:** managed Postgres, private networking, least privilege, backups, load testing and cost limits.

## Open engineering questions

* How should trace ingestion balance request latency and availability against evidence loss during database outages or process termination? A bounded durable buffer is a possible design, not an implemented guarantee.
* How should changes in MCP tool contracts, descriptions or output semantics be tested against repeatable agent tasks? A separate synthetic drift benchmark could compare baseline and variant outcomes; no such benchmark or native MCP support is implemented here.
* How should evaluation evidence be consumed by a separate assurance system that independently verifies business outcomes? The proxy is observational and does not authorize financial actions or guarantee their completion. Integration with future assurance projects is a proposal, not an existing dependency.

## Related tools

For production use, [LiteLLM](https://docs.litellm.ai/) and [Langfuse](https://langfuse.com/) cover far more providers and features. This project is a small, readable implementation of the same gateway pattern, built to show how the pieces fit: a streaming relay, logging kept off the request path, an evaluation queue in Postgres, cost derived in SQL, and a labelled case check on top of the traces.

## Layout

| Path | What it is |
|---|---|
| `proxy/` | FastAPI proxy: `main.py` request path, `streaming.py` stream parser, `store.py` trace writer, `redact.py` redaction hook |
| `eval/eval_engine.py` | Judge worker |
| `dashboard/app.py` | Streamlit dashboard |
| `sql/init.sql` | Schema, upgrades, prices and views |
| `demo_agent/` | `demo.py` LangGraph support agent, `cases.py` labelled tickets and billing records, `evaluate.py` case checks |
| `mock_upstream/server.py` | Offline stand in for the OpenAI API and the stub judge, used by the demo, tests and benchmark |
| `tests/`, `bench/`, `scripts/` | Test suite, overhead benchmark, Docker end to end check |

MIT License.
