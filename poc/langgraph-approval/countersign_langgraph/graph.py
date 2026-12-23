"""Countersign's approval flow as a LangGraph graph.

The graph replaces the hand-written state machine in `countersign.agent.runtime`: LangGraph owns the control
flow, the checkpoints, the pause for a person and the retries of a model call. Everything that decides or
changes something stays Countersign's own code: the tools, the policy, the plan hash, the capability token, the
executor and the sandbox cloud.

    agent <-> tools -> countersign (pauses) -> authorize -> execute (one action per step) -> verify

Two facts about LangGraph shape the nodes. A node that calls `interrupt` runs again from its first line when
the run resumes, so nothing before the interrupt has an effect. And a crash inside a node repeats that node, so
every effect carries an idempotency key (the sandbox's) and a repeat is a replay.
"""

from __future__ import annotations

import json
import operator
from collections.abc import Mapping
from typing import Annotated, Any, TypedDict, cast

from countersign.agent.faults import FaultPlan
from countersign.agent.prompts import SYSTEM_PROMPT
from countersign.agent.runtime import CAPABILITY_TTL, END_STATE, REGISTRY, Principal, Role, Runtime
from countersign.agent.state import ActionOutcome, Budgets, ChangePlan, Decision, RunState, Verdict
from countersign.data.estate import ESTATE
from countersign.domain.analysis import Operation
from countersign.execution import tokens
from countersign.models.base import ModelError, ModelRequest
from countersign.policy.engine import PolicyVerdict, ProposedAction
from countersign.tools.catalog import SubmitPlanIn, ToolContext, evaluate
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, RetryPolicy, interrupt
from pydantic import BaseModel, ConfigDict, ValidationError

STEP_LIMIT = 100  # LangGraph's recursion limit: a ceiling on graph steps, above every budget of the run


class Flow(TypedDict, total=False):
    """What a checkpoint holds: plain JSON, so any process can resume it."""

    run_id: str
    workspace_id: str
    requester: str
    run: dict[str, Any]  # countersign's RunState, dumped
    status: str
    refusal: str | None  # why the last countersignature was not accepted
    log: Annotated[list[str], operator.add]


class Countersignature(BaseModel):
    """The answer that resumes the graph. `sub` and `role` come from the authenticated caller (`decide`)."""

    model_config = ConfigDict(extra="forbid")

    sub: str
    persona: str
    role: Role
    plan_hash: str
    decisions: dict[str, Verdict]


type App = CompiledStateGraph[Flow, None, Flow, Flow]


class ApprovalFlow:
    """The nodes. `runtime` is used as the container of Countersign's parts; its own loop never runs."""

    def __init__(self, runtime: Runtime) -> None:
        self.rt = runtime

    # -------------------------------------------------------------- the model proposes

    def agent(self, state: Flow) -> Flow:
        """One model turn. It has no side effect, so LangGraph may retry it."""
        st = RunState.model_validate(state["run"])
        if (reason := st.budgets.exhausted()) is not None:
            return _stop(st, "budget_exhausted", f"the budget for {reason} is used up")
        response = self.rt.model_factory(st, self.rt.settings).complete(
            ModelRequest(
                system=SYSTEM_PROMPT,
                messages=st.messages,
                tools=REGISTRY.definitions(),
                max_tokens=self.rt.settings.model_max_tokens,
                metadata={"run_id": state["run_id"], "seed": str(st.seed)},
            )
        )
        st.budgets.model_turns += 1
        st.budgets.input_tokens += response.usage.input_tokens
        st.budgets.output_tokens += response.usage.output_tokens
        st.messages.append({"role": "assistant", "content": response.content})
        calls = [b["name"] for b in response.tool_uses()]
        if response.stop_reason == "tool_use" and calls:
            return _next(st, "tools", f"agent: turn {st.budgets.model_turns} calls {', '.join(calls)}")
        if response.stop_reason in ("end_turn", "stop_sequence", "refusal"):
            st.report = response.text()
            return _next(st, "completed", "agent: finished without a change request")
        return _stop(st, "failed", f"the model stopped with {response.stop_reason}")

    def tools(self, state: Flow) -> Flow:
        """Run the read-only tools the model asked for; check a submitted plan against the policy."""
        st = RunState.model_validate(state["run"])
        ctx = self._context(st, state["workspace_id"])
        results: list[dict[str, Any]] = []
        log: list[str] = []
        status = "planning"
        for block in [b for b in st.messages[-1]["content"] if b.get("type") == "tool_use"]:
            if block["name"] == "submit_change_plan" and status == "planning":
                status, output = self._submit(st, ctx, block.get("input") or {})
                log.append(f"policy: {output['status']}")
            elif block["name"] in ("submit_change_plan", "ask_operator"):
                output = {"error": f"{block['name']} is not available here; continue without it"}
            elif st.budgets.tool_calls >= st.budgets.max_tool_calls:
                output = {"error": "tool-call budget exhausted; not run"}
            else:
                st.budgets.tool_calls += 1
                output = REGISTRY.call(
                    ctx, block["name"], block.get("input"), self.rt.settings.tool_timeout_seconds
                ).output
            results.append(_tool_result(block["id"], output))
        st.messages.append({"role": "user", "content": results})
        return {"run": st.model_dump(mode="json"), "status": status, "log": log}

    def _submit(self, st: RunState, ctx: ToolContext, raw: object) -> tuple[str, dict[str, Any]]:
        try:
            args = SubmitPlanIn.model_validate(raw)
        except ValidationError as exc:
            return "planning", {"error": "invalid input", "status": "invalid plan", "problems": str(exc)}
        verdict = evaluate(ctx, args.actions)
        if not verdict.allowed:
            st.rejected_plans += 1
            st.budgets.plan_revisions += 1
            over = st.budgets.plan_revisions > st.budgets.max_plan_revisions
            if over:
                st.error = "the agent kept proposing changes the policy forbids"
            violations = {v.ref: [c.rule for c in v.violations] for v in verdict.actions if not v.allowed}
            return "failed" if over else "planning", {
                "error": "policy violations; revise and resubmit",
                "status": f"refused {violations}",
                "violations": violations,
            }
        if not args.actions:
            st.report = args.summary
            return "completed", {"accepted": True, "status": "nothing to approve"}
        # The runtime's own plan builder: every figure, risk and step is computed by code, then hashed.
        st.plan = self.rt._build_plan(ctx, args, verdict, revision=st.rejected_plans)
        need = st.plan.approvals_required
        return "awaiting_approval", {
            "accepted": True,
            "status": f"accepted {len(st.plan.actions)} actions, {need} countersignature(s) needed",
        }

    # -------------------------------------------------------------- people decide

    def countersign(self, state: Flow) -> Flow:
        """Pause until a person answers. This node restarts from its first line on resume: no effect may be
        added above the interrupt."""
        st = RunState.model_validate(state["run"])
        plan = _plan(st)
        answer = interrupt(
            {
                "summary": plan.summary,
                "plan_hash": plan.hash,
                "actions": [
                    {"id": a.id, "ref": a.ref, "operation": a.operation.value, "risk": a.risk.value}
                    for a in plan.actions
                ],
                "total_monthly_savings": plan.total_monthly_savings,
                "countersigned_by": [d.approver for d in st.approvals],
                "approvals_required": plan.approvals_required,
                "refusal": state.get("refusal"),
            }
        )
        if plan.recomputed_hash() != plan.hash:
            return _stop(st, "failed", "the stored plan no longer matches the hash its approvals bind to")
        try:
            signed = Countersignature.model_validate(answer)
        except ValidationError:
            return {"refusal": "malformed countersignature", "log": ["countersign: refused, malformed"]}
        if (problem := self._refusal(st, plan, state["requester"], signed)) is not None:
            # A refused signature is not an error of the run: it keeps waiting, and says why.
            return {"refusal": problem, "log": [f"countersign: refused {signed.sub}, {problem}"]}
        st.approvals.append(
            Decision(
                approver=signed.sub,
                persona=signed.persona,
                decided_at=self.rt.clock(),
                plan_hash=plan.hash,
                decisions=signed.decisions,
            )
        )
        remaining = _remaining(st, plan)
        if not remaining:
            status = "rejected"
        elif len(st.approvals) < plan.approvals_required:
            status = "awaiting_approval"
        else:
            status = "authorizing"
        return {**_next(st, status, f"countersign: {signed.sub} decided"), "refusal": None}

    def _refusal(
        self, st: RunState, plan: ChangePlan, requester: str, signed: Countersignature
    ) -> str | None:
        if signed.role is not Role.APPROVER:
            return "only an approver can countersign"
        if self.rt.policy.separation_of_duties and signed.sub == requester:
            return "separation of duties: the requester cannot approve their own change request"
        if signed.plan_hash != plan.hash:
            return "the plan you reviewed is not the current plan"
        if any(d.approver == signed.sub for d in st.approvals):
            return "you already decided on this plan"
        if set(signed.decisions) != {a.id for a in plan.actions}:
            return "decide every action of the plan"
        return None

    # -------------------------------------------------------------- code disposes

    def authorize(self, state: Flow) -> Flow:
        """Time passed while people decided: check the policy again on the estate as it is now, then mint a
        token that names exactly the actions that still pass."""
        st = RunState.model_validate(state["run"])
        plan = _plan(st)
        remaining = _remaining(st, plan)
        verdict = self._recheck(st, plan, remaining, state["workspace_id"])
        passed = all(c.passed for c in verdict.plan_checks)
        executable = {
            a.id
            for a, v in zip([a for a in plan.actions if a.id in remaining], verdict.actions, strict=True)
            if v.allowed and passed
        }
        if executable and len(st.approvals) < verdict.approvals_required:
            return _next(st, "awaiting_approval", f"authorize: now {verdict.approvals_required} are needed")
        st.outcomes = [
            ActionOutcome(action_id=a.id, status="pending")
            if a.id in executable
            else ActionOutcome(
                action_id=a.id,
                status="skipped" if a.id in remaining else "rejected",
                detail="blocked by policy at decision" if a.id in remaining else "rejected by an approver",
            )
            for a in plan.actions
        ]
        if not executable:
            return _stop(st, "failed", "the policy refused every approved action at decision")
        st.capability = tokens.mint(
            self.rt.settings.capability_secret.get_secret_value(),
            run_id=state["run_id"],
            workspace_id=state["workspace_id"],
            plan_hash=plan.hash,
            actions={
                a.id: tokens.action_digest(a.model_dump(mode="json"))
                for a in plan.actions
                if a.id in executable
            },
            approvers=[d.approver for d in st.approvals],
            exp=int((self.rt.clock() + CAPABILITY_TTL).timestamp()),
        )
        return _next(st, "executing", f"authorize: token for {len(executable)} action(s)")

    def execute(self, state: Flow) -> Flow:
        """One approved action, then a checkpoint. A crash before that checkpoint repeats this node, and the
        sandbox replays the effect by its idempotency key instead of applying it twice."""
        st = RunState.model_validate(state["run"])
        plan = _plan(st)
        pending = next(o for o in st.outcomes if o.status == "pending")
        action = next(a for a in plan.actions if a.id == pending.action_id)
        result = self.rt.executor.run(
            action,
            token=st.capability,
            run_id=state["run_id"],
            workspace_id=state["workspace_id"],
            plan_hash=plan.hash,
            throttled=lambda: False,
            seed=st.seed,
        )
        st.outcomes = [result if o.action_id == result.action_id else o for o in st.outcomes]
        more = any(o.status == "pending" for o in st.outcomes)
        steps = ", ".join(f"{x.step} {x.status}" for x in result.steps)
        return _next(st, "executing" if more else "verifying", f"execute: {action.ref} {steps}")

    def verify(self, state: Flow) -> Flow:
        """Read the estate back: a saving counts only when the end state is really there."""
        st = RunState.model_validate(state["run"])
        actions = {a.id: a for a in _plan(st).actions}
        for outcome in (o for o in st.outcomes if o.status == "succeeded"):
            action = actions[outcome.action_id]
            now = self.rt.sandbox.current(state["workspace_id"], action)
            outcome.verified = now.state is END_STATE[action.operation] and (
                action.operation is not Operation.RESIZE_VM or now.sku == action.target_sku
            )
            if outcome.verified:
                outcome.realized_monthly_savings = action.est_monthly_savings or 0.0
        approved = [o for o in st.outcomes if o.status != "rejected"]
        clean = all(o.verified for o in approved)
        saved = sum(o.realized_monthly_savings for o in approved)
        done = sum(bool(o.verified) for o in approved)
        st.report = f"{done} of {len(approved)} approved actions verified, ${saved:,.2f} a month realized."
        return _next(st, "completed" if clean else "completed_with_failures", f"verify: {st.report}")

    # -------------------------------------------------------------- helpers

    def _context(self, st: RunState, workspace_id: str) -> ToolContext:
        with self.rt.db.session() as session:
            estate = ESTATE.view(session, workspace_id)
        return ToolContext(
            state=st,
            estate=estate,
            catalog=self.rt.catalog,
            live_prices=self.rt.settings.live_prices,
            policy=self.rt.policy,
            faults=FaultPlan([], {}),
            turn=st.budgets.model_turns,
            timeout_s=self.rt.settings.tool_timeout_seconds,
        )

    def _recheck(
        self, st: RunState, plan: ChangePlan, remaining: set[str], workspace_id: str
    ) -> PolicyVerdict:
        return evaluate(
            self._context(st, workspace_id),
            [
                ProposedAction(
                    ref=a.ref,
                    operation=a.operation,
                    target_sku=a.target_sku,
                    rationale=a.rationale,
                    evidence_ids=a.evidence_ids,
                )
                for a in plan.actions
                if a.id in remaining
            ],
        )


# ------------------------------------------------------------------ the graph and its three commands


def build(runtime: Runtime, checkpointer: BaseCheckpointSaver[Any]) -> App:
    flow = ApprovalFlow(runtime)
    g = StateGraph(Flow)
    g.add_node("agent", flow.agent, retry_policy=RetryPolicy(max_attempts=4, retry_on=_retryable))
    g.add_node("tools", flow.tools)
    g.add_node("countersign", flow.countersign)
    g.add_node("authorize", flow.authorize)
    g.add_node("execute", flow.execute)
    g.add_node("verify", flow.verify)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", _route, ["tools", END])
    g.add_conditional_edges("tools", _route, ["agent", "countersign", END])
    g.add_conditional_edges("countersign", _route, ["countersign", "authorize", END])
    g.add_conditional_edges("authorize", _route, ["countersign", "execute", END])
    g.add_conditional_edges("execute", _route, ["execute", "verify"])
    g.add_edge("verify", END)
    return g.compile(checkpointer=checkpointer)


def start(app: App, runtime: Runtime, requester: Principal, run_id: str, request: str) -> Flow:
    """Run until the graph pauses for a countersignature or ends."""
    if requester.role is not Role.OPERATOR:
        raise PermissionError("only an operator can start a run")
    cfg = runtime.settings
    run = RunState(
        messages=[{"role": "user", "content": [{"type": "text", "text": request}]}],
        budgets=Budgets(
            max_model_turns=cfg.max_model_turns,
            max_tool_calls=cfg.max_tool_calls,
            max_input_tokens=cfg.max_input_tokens,
            max_wall_ms=cfg.max_wall_seconds * 1000,
            max_plan_revisions=cfg.max_plan_revisions,
            simulated_tokens=cfg.model_mode == "offline",
        ),
    )
    first: Flow = {
        "run_id": run_id,
        "workspace_id": requester.workspace_id,
        "requester": requester.sub,
        "run": run.model_dump(mode="json"),
        "status": "planning",
        "log": [],
    }
    return _invoke(app, first, run_id)


def decide(app: App, who: Principal, run_id: str, plan_hash: str, decisions: Mapping[str, Verdict]) -> Flow:
    """Resume the paused graph with one person's decision."""
    if "countersign" not in app.get_state(_config(run_id)).next:
        raise RuntimeError("the run is not waiting for a countersignature")
    answer = Countersignature(
        sub=who.sub, persona=who.persona, role=who.role, plan_hash=plan_hash, decisions=dict(decisions)
    )
    return _invoke(app, Command(resume=answer.model_dump(mode="json")), run_id)


def recover(app: App, run_id: str) -> Flow:
    """Continue a run whose process died, from its last checkpoint."""
    return _invoke(app, None, run_id)


def _invoke(app: App, value: Flow | Command[Any] | None, run_id: str) -> Flow:
    # durability="sync": the checkpoint is on disk before the next node starts, not written behind it.
    return cast("Flow", app.invoke(value, _config(run_id), durability="sync"))


def _config(run_id: str) -> Any:
    return {"configurable": {"thread_id": run_id}, "recursion_limit": STEP_LIMIT}


_NODE = {
    "planning": "agent",
    "tools": "tools",
    "awaiting_approval": "countersign",
    "authorizing": "authorize",
    "executing": "execute",
    "verifying": "verify",
}


def _route(state: Flow) -> str:
    """The next node for a status; every other status is an end."""
    return _NODE.get(state["status"], END)


def _retryable(exc: Exception) -> bool:
    return isinstance(exc, ModelError) and exc.retryable


def _next(st: RunState, status: str, line: str) -> Flow:
    return {"run": st.model_dump(mode="json"), "status": status, "log": [line]}


def _stop(st: RunState, status: str, error: str) -> Flow:
    st.error = error
    return _next(st, status, f"stopped: {error}")


def _plan(st: RunState) -> ChangePlan:
    if st.plan is None:
        raise RuntimeError("no plan to work on")
    return st.plan


def _remaining(st: RunState, plan: ChangePlan) -> set[str]:
    """The actions nobody rejected."""
    rejected = {a for d in st.approvals for a, v in d.decisions.items() if v == "reject"}
    return {a.id for a in plan.actions} - rejected


def _tool_result(call_id: str, output: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": json.dumps(output, separators=(",", ":"), default=str),
        "is_error": "error" in output,
    }
