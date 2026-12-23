# Countersign's approval flow on LangGraph

A proof of concept: the same agent, policy, capability tokens and executor as [Countersign](../../README.md),
with [LangGraph](https://github.com/langchain-ai/langgraph) in place of the hand-written state machine. The
question it answers: what does a framework take over, and what must stay your own code?

```
agent <-> tools -> countersign (pauses) -> authorize -> execute (one action per step) -> verify
```

| Concern | In this graph |
|---|---|
| Control flow | LangGraph: a `StateGraph` with conditional edges |
| Durability | LangGraph: a SQLite checkpoint after every step, written before the next one starts |
| Waiting for a person | LangGraph: `interrupt()`, then `Command(resume=...)`, from another process if need be |
| Retrying the model | LangGraph: a `RetryPolicy` on the model's node only, for retryable errors only |
| Who may approve, and what | Countersign: roles, separation of duties, the plan hash |
| What may change | Countersign: policy as code at submission and again after the approvals |
| Doing it once | Countersign: capability token, idempotency keys, sandbox guardrails |

## Run it

Python 3.14 with [uv](https://docs.astral.sh/uv/). No key and no network at run time: the model is Countersign's
offline reference policy (with `ANTHROPIC_API_KEY` set, the same graph calls Claude; that path is not tested here).

```sh
cd poc/langgraph-approval
uv sync
uv run countersign-langgraph start                          # plans 8 actions, pauses, prints the run id
uv run countersign-langgraph countersign RUN_ID --as alex   # 1 of 2: still waiting
uv run countersign-langgraph countersign RUN_ID --as jordan # 2 of 2: executes and verifies
uv run pytest
```

Every command is its own process, so the pause is a checkpoint on disk and not a waiting program. Try
`--as sam` too: Sam asked for the change and is refused. (`--as` stands in for a login.)

## Two things worth knowing

- **A node that pauses runs again from its first line when it resumes.** So `countersign` does nothing before its
  `interrupt()`, and the effects live in another node.
- **A checkpoint is not exactly-once.** If the process dies after a cloud call and before the checkpoint, the node
  repeats. The idempotency keys turn that repeat into a replay; `resume RUN_ID` continues the run, and a test
  kills it at that exact point.

## What is tested, and what is missing

Eight tests on the full synthetic estate: the pause has no effect, two people approve from separate connections,
refused signatures, partial and full rejection, a resource that changes while people decide, the crash, and a
model overload.

Not ported from the main application: the run lease (two people resuming the same run at the same instant), the
24-hour expiry, questions to the operator, the audit chain, tracing, fault injection and the evaluation suite.
