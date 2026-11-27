"""Support triage agent that sends realistic traffic through the proxy.

Each ticket runs through a small LangGraph pipeline:
  triage       one plain chat completion that classifies the ticket
  investigate  the model may call a lookup_account tool, then reports what the record says
  reply        a streamed reply to the customer
Every call of one agent.invoke() carries the same x-run-id header, so the proxy stores the
run's calls under one run_id and the labelled cases can be checked afterwards. The agent
code knows nothing else about the proxy except its URL and key.

The demo ends with one request to a model that does not exist, so error tracking has
something to show.
"""
import json
import os
import uuid
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from openai import OpenAI, OpenAIError

from cases import ACCOUNTS, CASES

PROXY_URL = os.getenv("PROXY_URL", "http://localhost:8000/v1")
MODEL = os.getenv("DEMO_MODEL", "gpt-4o-mini")
RUN_ID_HEADER = "x-run-id"
# The proxy adds the real upstream key. PROXY_API_KEY is the shared secret the proxy requires.
client = OpenAI(base_url=PROXY_URL, api_key=os.getenv("PROXY_API_KEY") or "unused")

LOOKUP_TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_account",
        "description": "Look up a customer's billing account: plan price, last invoice and any adjustments.",
        "parameters": {
            "type": "object",
            "properties": {"account_id": {"type": "string", "description": "The customer's account number"}},
            "required": ["account_id"],
        },
    },
}


class State(TypedDict, total=False):
    run_id: str
    ticket: str
    priority: str
    findings: str
    reply: str


def lookup_account(account_id: str) -> str:
    """Stand in for a real billing system. Distinct records per account; unknown ids are an error."""
    record = ACCOUNTS.get(str(account_id).strip())
    if record is None:
        return json.dumps({"error": f"no account {account_id}"})
    return json.dumps(record)


def llm(state: State) -> OpenAI:
    """The client for this run: the same OpenAI client with the run id header attached."""
    return client.with_options(default_headers={RUN_ID_HEADER: state["run_id"]})


def triage(state: State) -> State:
    result = llm(state).chat.completions.create(model=MODEL, messages=[
        {"role": "system", "content": "You are a support triage agent. Classify the ticket as urgent, "
                                      "normal, or low and give the next action in one or two sentences."},
        {"role": "user", "content": state["ticket"]},
    ])
    return {"priority": result.choices[0].message.content or ""}


def investigate(state: State) -> State:
    messages = [
        {"role": "system", "content": "You are a support agent. If the ticket is about a charge, an invoice "
                                      "or a refund, call lookup_account with the customer's account number "
                                      "before answering, then report what the record shows in one sentence, "
                                      "quoting only amounts from the record. For anything else do not look "
                                      "up the account; say what to do next in one sentence."},
        {"role": "user", "content": state["ticket"]},
    ]
    first = llm(state).chat.completions.create(model=MODEL, messages=messages, tools=[LOOKUP_TOOL])
    message = first.choices[0].message
    if not message.tool_calls:
        return {"findings": strip_prefix(message.content or "")}

    messages.append({"role": "assistant", "content": message.content, "tool_calls": [
        {"id": call.id, "type": "function",
         "function": {"name": call.function.name, "arguments": call.function.arguments}}
        for call in message.tool_calls
    ]})
    for call in message.tool_calls:
        arguments = json.loads(call.function.arguments or "{}")
        messages.append({"role": "tool", "tool_call_id": call.id,
                         "content": lookup_account(str(arguments.get("account_id", "")))})
    final = llm(state).chat.completions.create(model=MODEL, messages=messages, tools=[LOOKUP_TOOL])
    return {"findings": strip_prefix(final.choices[0].message.content or "")}


def strip_prefix(text: str) -> str:
    """Models often start with 'Findings:'; the reply step adds that label itself."""
    return text[len("findings:"):].strip() if text.lower().startswith("findings:") else text.strip()


def reply(state: State) -> State:
    stream = llm(state).chat.completions.create(model=MODEL, stream=True, messages=[
        {"role": "system", "content": "Write a two sentence reply to the customer based on the findings. "
                                      "If the findings name a specific charge, quote that amount and do "
                                      "not mention any other amount. Be specific about the next step."},
        {"role": "user", "content": f"Ticket: {state['ticket']}\nTriage: {state['priority']}\n"
                                    f"Findings: {state['findings']}"},
    ])
    text = "".join(chunk.choices[0].delta.content or "" for chunk in stream if chunk.choices)
    return {"reply": text}


graph = StateGraph(State)
graph.add_node("triage", triage)
graph.add_node("investigate", investigate)
graph.add_node("reply", reply)
graph.add_edge(START, "triage")
graph.add_edge("triage", "investigate")
graph.add_edge("investigate", "reply")
graph.add_edge("reply", END)
agent = graph.compile()


def run_case(ticket: str, run_id: str | None = None) -> dict:
    """Run one ticket through the agent. Every call of the run carries the same run id."""
    run_id = run_id or uuid.uuid4().hex
    result = agent.invoke({"ticket": ticket, "run_id": run_id})
    return {"run_id": run_id, **result}


def send_error_example() -> None:
    """One request to a model that does not exist, so the dashboard shows an error."""
    try:
        client.chat.completions.create(model="gpt-does-not-exist",
                                       messages=[{"role": "user", "content": "ping"}])
    except OpenAIError as exc:
        print(f"Expected error, recorded by the proxy: {type(exc).__name__}")


def run_demo(verbose: bool = True) -> dict[str, str]:
    """Run every labelled case and return {case id: run id}."""
    runs = {}
    for case in CASES:
        result = run_case(case.ticket)
        runs[case.id] = result["run_id"]
        if verbose:
            print(f"[{case.id}] run {result['run_id']}\nTicket: {case.ticket}\nTriage: {result['priority']}\n"
                  f"Findings: {result['findings']}\nReply: {result['reply']}\n")
    send_error_example()
    return runs


if __name__ == "__main__":
    print(f"Sending traffic through {PROXY_URL} with model {MODEL}\n")
    run_demo()
    print("Done. Dashboard: http://localhost:8501. Check the runs with: python evaluate.py")
