"""Offline stand in for the OpenAI chat completions API.

Used by the offline demo, the tests and the overhead benchmark, so the whole stack runs
without an API key. Replies are deterministic and keyed on the demo agent's prompts: a
triage step, an investigate step that calls lookup_account for billing tickets and then
reads the tool result back, and a streamed reply to the customer. The mock never sees the
billing records; it only repeats what the tool result in the conversation says.

Requests for the model "mock-judge" are answered as a judge verdict. The stub judge is
not an LLM. It checks that every dollar amount and account number in the reply appears
somewhere in the context it was given (system prompt, request, tool results), and only
then scores topical overlap. A reply that quotes an amount the context never mentioned
scores 0.0. This exercises the pipeline; it is not a real evaluation.

Markers exist for the tests: "[judge-fail]" in a judged reply makes the judge answer
HTTP 500; in a streamed request, "[upstream-dies]" drops the connection after the first
content chunk, "[upstream-error-event]" sends an OpenAI style error event and then ends
the stream cleanly, and "[upstream-no-finish]" ends the stream cleanly with no
finish_reason and no [DONE].
"""
import asyncio
import hashlib
import json
import os
import re
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

LATENCY_MS = int(os.getenv("MOCK_LATENCY_MS", "0"))
JITTER_MS = int(os.getenv("MOCK_JITTER_MS", "0"))
STREAM_DELAY_MS = int(os.getenv("MOCK_STREAM_DELAY_MS", "0"))
JUDGE_MODEL = "mock-judge"
MODELS = ("gpt-4o-mini", "mock-small", JUDGE_MODEL)
BILLING_WORDS = ("invoice", "bill", "charge", "fee", "refund", "overcharg")
ACCOUNT_ID = re.compile(r"account\s*#?\s*(\d{4,})", re.I)
# Tool results reach the judge as JSON, where the account looks like "account_id": "4471".
ACCOUNT_IN_CONTEXT = re.compile(r"account(?:_id)?[\"']?\s*[:#]?\s*[\"']?(\d{4,})", re.I)
# "$12.50", "$ 1,303.00", "12.50 USD", "12.5 dollars".
AMOUNT = re.compile(r"\$\s?\d[\d,]*(?:\.\d{1,2})?|\b\d[\d,]*(?:\.\d{1,2})?(?=\s?(?:USD|dollars?)\b)", re.I)
JUDGE_FAIL = "[judge-fail]"
# Markers for the tests, placed in the last user message of a streamed request.
UPSTREAM_DIES = "[upstream-dies]"              # connection dropped mid stream, no terminator
UPSTREAM_ERROR_EVENT = "[upstream-error-event]"  # an error event inside the stream, then a clean end
UPSTREAM_NO_FINISH = "[upstream-no-finish]"    # content, then a clean end with no finish_reason or [DONE]
STOPWORDS = {
    "about", "after", "again", "their", "there", "these", "this", "that", "with", "from", "have",
    "your", "will", "would", "what", "when", "which", "while", "user", "users", "next", "action",
    "priority", "ticket", "please", "thanks", "customer", "support", "findings", "triage",
}

app = FastAPI(title="Mock OpenAI upstream")
seen: list[dict] = []


@app.get("/mock/seen")
async def seen_requests():
    """Lets tests check what the proxy forwarded: the key, the run id header, the user text
    of the last 50 requests, and the total number of requests this process has answered."""
    return {"requests": seen[-50:], "total": len(seen)}


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "mock"} for m in MODELS]}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    model = body.get("model")
    messages = body.get("messages") or []
    seen.append({"authorization": request.headers.get("authorization"),
                 "run_id": request.headers.get("x-run-id"),
                 "note": request.headers.get("x-note"),
                 "model": model, "user": user_text(messages)[:300]})
    if model not in MODELS:
        return JSONResponse(status_code=404, content={"error": {
            "message": f"The model `{model}` does not exist or you do not have access to it.",
            "type": "invalid_request_error", "param": None, "code": "model_not_found"}})

    await asyncio.sleep(delay_seconds(messages))

    if model == JUDGE_MODEL:
        return judge(model, messages)

    message = reply_for(body, messages)
    usage = usage_for(messages, message)
    if body.get("stream"):
        options = body.get("stream_options")
        include_usage = bool(options.get("include_usage")) if isinstance(options, dict) else False
        user = user_text(messages)
        failure = next((marker for marker in (UPSTREAM_DIES, UPSTREAM_ERROR_EVENT, UPSTREAM_NO_FINISH) if marker in user), None)
        return StreamingResponse(stream(model, message, usage, include_usage, failure), media_type="text/event-stream")
    return completion(model, message, usage)


def text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def user_text(messages: list) -> str:
    return next((text_of(m) for m in reversed(messages) if m.get("role") == "user"), "")


def system_text(messages: list) -> str:
    return " ".join(text_of(m) for m in messages if m.get("role") in ("system", "developer"))


def delay_seconds(messages: list) -> float:
    jitter = 0
    if JITTER_MS:
        digest = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).digest()
        jitter = int.from_bytes(digest[:4], "big") % (JITTER_MS + 1)
    return (LATENCY_MS + jitter) / 1000


# Chat replies -------------------------------------------------------------------------

def reply_for(body: dict, messages: list) -> dict:
    last = messages[-1] if messages else {}
    user = user_text(messages)
    low = user.lower()
    system = system_text(messages).lower()

    if last.get("role") == "tool":
        return {"role": "assistant", "content": findings_from_tool(text_of(last))}

    tools = body.get("tools") or []
    if tools and any(word in low for word in BILLING_WORDS):
        match = ACCOUNT_ID.search(user)
        if match:
            name = tools[0].get("function", {}).get("name", "lookup")
            call_id = "call_" + hashlib.sha256(user.encode()).hexdigest()[:12]
            arguments = json.dumps({"account_id": match.group(1)})
            return {"role": "assistant", "content": None, "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]}
        return {"role": "assistant", "content": (
            "Findings: the ticket mentions a charge but no account number, so ask the customer "
            "for the account number before looking anything up.")}

    if "reply to the customer" in system:
        return {"role": "assistant", "content": customer_reply(user)}
    if tools:
        return {"role": "assistant", "content": (
            "Findings: this is an access problem, not a billing one, so no account lookup is "
            "needed. Reissue the password reset email and check the delivery log.")}
    # The triage step, and any bare request with no system prompt.
    return {"role": "assistant", "content": triage_reply(low)}


def triage_reply(low: str) -> str:
    if any(word in low for word in ("password", "log in", "login", "locked out", "sign in")):
        return ("Priority: urgent. The customer is locked out, so escalate to the access team and "
                "check why the password reset email is not being delivered.")
    if any(word in low for word in BILLING_WORDS):
        return ("Priority: normal. Look up the account, confirm which charge changed on the invoice, "
                "and reply with the details.")
    return "Priority: normal. Acknowledge the ticket and route it to the general support queue."


def findings_from_tool(content: str) -> str:
    """One sentence that repeats what the billing record says, and only that."""
    try:
        record = json.loads(content)
    except ValueError:
        record = None
    if not isinstance(record, dict) or not record.get("account_id"):
        return "Findings: the lookup returned no matching account, so nothing can be confirmed yet."
    account, plan, billed = record["account_id"], record.get("plan", "?"), record.get("last_invoice", "?")
    adjustments = record.get("adjustments") or []
    if adjustments:
        first = adjustments[0]
        return (f"Findings: account {account} was billed {billed} against a {plan} plan; the difference "
                f"is a {first.get('amount', '?')} {first.get('description', 'adjustment')}.")
    return (f"Findings: account {account} was billed {billed}, which matches its {plan} plan, "
            "so there is no discrepancy.")


def customer_reply(user: str) -> str:
    """The demo puts Ticket, Triage and Findings on separate lines; the reply is built from
    the findings line only, so it can only quote what the investigate step reported."""
    findings = next((line for line in user.splitlines() if line.lower().startswith("findings:")), "")
    low = findings.lower()
    match = ACCOUNT_ID.search(findings)
    account = f"account {match.group(1)}" if match else "your account"
    difference = re.search(r"difference is a (\$[\d,.]+) ([^.]+)\.", findings)
    if difference:
        return (f"We found a {difference.group(1)} {difference.group(2)} on {account}, which explains the "
                "higher invoice. We will refund it within three business days and email you a corrected invoice.")
    if "no discrepancy" in low:
        return (f"We reviewed {account} and the invoice matches your plan, with no extra charges. "
                "Reply to this message if you still see a difference and we will look again.")
    if "no account number" in low:
        return ("We could not find an account number in your message. Reply with it and we will "
                "check the charge right away.")
    if "password" in low or "access" in low:
        return ("We have reissued your password reset email from a different sender, so please check "
                "your spam folder. Reply if it has not arrived within fifteen minutes and we will reset it manually.")
    return "Thanks for reaching out. Your ticket is with our support team and we will update you shortly."


# Response shapes ----------------------------------------------------------------------

def usage_for(messages: list, message: dict) -> dict:
    prompt = sum(len(text_of(m)) for m in messages) // 4 + 4 * len(messages)
    output = message.get("content") or json.dumps(message.get("tool_calls"))
    completion_tokens = len(output) // 4 + 1
    return {"prompt_tokens": prompt, "completion_tokens": completion_tokens,
            "total_tokens": prompt + completion_tokens}


def completion(model: str, message: dict, usage: dict) -> dict:
    return {
        "id": "chatcmpl-mock-" + hashlib.sha256(json.dumps(message).encode()).hexdigest()[:16],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
        "usage": usage,
    }


def sse(payload) -> bytes:
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return f"data: {data}\n\n".encode()


async def stream(model: str, message: dict, usage: dict, include_usage: bool, failure: str | None = None):
    base = {"id": "chatcmpl-mock-stream", "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
    extra = {"usage": None} if include_usage else {}

    def chunk(delta: dict, finish_reason=None) -> bytes:
        return sse({**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}], **extra})

    yield chunk({"role": "assistant", "content": ""})
    if failure is not None:
        # One real content chunk, then the failure the marker asks for.
        yield chunk({"content": " ".join((message.get("content") or "partial reply").split(" ")[:3]) + " "})
        await asyncio.sleep(STREAM_DELAY_MS / 1000)
        if failure == UPSTREAM_DIES:
            raise RuntimeError("mock upstream died mid stream")  # no chunked terminator reaches the proxy
        if failure == UPSTREAM_ERROR_EVENT:
            yield sse({"error": {"message": "The server had an error while processing your request.",
                                 "type": "server_error", "param": None, "code": None}})
        return  # clean end of the body, nothing else
    if message.get("tool_calls"):
        call = message["tool_calls"][0]
        arguments = call["function"]["arguments"]
        half = len(arguments) // 2
        yield chunk({"tool_calls": [{"index": 0, "id": call["id"], "type": "function",
                                     "function": {"name": call["function"]["name"], "arguments": ""}}]})
        for piece in (arguments[:half], arguments[half:]):
            await asyncio.sleep(STREAM_DELAY_MS / 1000)
            yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": piece}}]})
        finish = "tool_calls"
    else:
        words = message["content"].split(" ")
        for i in range(0, len(words), 3):
            await asyncio.sleep(STREAM_DELAY_MS / 1000)
            piece = " ".join(words[i:i + 3]) + (" " if i + 3 < len(words) else "")
            yield chunk({"content": piece})
        finish = "stop"
    yield chunk({}, finish)
    if include_usage:
        yield sse({**base, "choices": [], "usage": usage})
    yield sse("[DONE]")


# Stub judge ---------------------------------------------------------------------------

def keywords(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", text.lower()) if w not in STOPWORDS}


def amounts(text: str) -> set[str]:
    """Dollar amounts normalised to two decimals, so $12.5 and $12.50 compare equal."""
    found = set()
    for raw in AMOUNT.findall(text):
        digits = re.sub(r"[^\d.]", "", raw)
        found.add(f"${float(digits):.2f}")
    return found


def tagged(prompt: str, tag: str) -> str:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", prompt, re.S)
    return match.group(1) if match else ""


def judge(model: str, messages: list):
    prompt = text_of(messages[-1])
    system, request = tagged(prompt, "system_prompt"), tagged(prompt, "user_request")
    tool_results, reply = tagged(prompt, "tool_results"), tagged(prompt, "assistant_reply")
    if JUDGE_FAIL in reply:
        return JSONResponse(status_code=500, content={"error": {"message": "mock judge failure", "type": "server_error"}})

    context = "\n".join((system, request, tool_results))
    unsupported_amounts = amounts(reply) - amounts(context)
    unsupported_accounts = set(ACCOUNT_ID.findall(reply)) - set(ACCOUNT_IN_CONTEXT.findall(context))
    if unsupported_amounts:
        score = 0.0
        reason = (f"Stub judge: the reply states {sorted(unsupported_amounts)[0]}, which appears nowhere "
                  "in the request or tool results.")
    elif unsupported_accounts:
        score = 0.0
        reason = (f"Stub judge: the reply refers to account {sorted(unsupported_accounts)[0]}, which appears "
                  "nowhere in the request or tool results.")
    else:
        shared = keywords(context) & keywords(reply)
        score = 1.0 if len(shared) >= 2 else 0.5 if shared else 0.0
        reason = (f"Stub judge: every amount and account in the reply is in the context; {len(shared)} shared "
                  f"keywords" + (f" ({', '.join(sorted(shared)[:4])})." if shared else "."))
    message = {"role": "assistant", "content": json.dumps({"score": score, "reason": reason})}
    return completion(model, message, usage_for(messages, message))
