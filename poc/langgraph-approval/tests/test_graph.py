"""The approval flow on the real fixture estate, with the offline reference policy: no key, no network."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from countersign.agent.runtime import Principal, Role, Runtime
from countersign.agent.state import RunState
from countersign.data.estate import ESTATE
from countersign.data.ingest import ingest
from countersign.data.pricing import PriceCatalog
from countersign.models.base import ModelError
from countersign.models.factory import make_model
from countersign.policy.engine import default_policy
from countersign.settings import BACKEND_ROOT, Settings
from countersign.store.db import Database
from countersign.store.schema import ExecutionRow, WorkspaceRow
from langgraph.checkpoint.sqlite import SqliteSaver
from sqlalchemy import func, select

from countersign_langgraph.graph import App, Flow, build, decide, recover, start

NOW = dt.datetime(2026, 11, 5, 9, 0, tzinfo=dt.UTC)
WS = "ws_test"
RUN = "run_1"
REQUEST = "Find idle development VMs and unattached disks and propose savings."
SAM = Principal("sam", WS, "operator", Role.OPERATOR, "Sam")
ALEX = Principal("alex", WS, "approver", Role.APPROVER, "Alex")
JORDAN = Principal("jordan", WS, "approver2", Role.APPROVER, "Jordan")


class Process:
    """One operating-system process, near enough: its own connections and graph over the same two files."""

    def __init__(self, folder: Path, model_factory: Callable[..., Any] = make_model) -> None:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            env="test",
            database_url=f"sqlite:///{folder / 'estate.sqlite3'}",
            live_prices=False,
            model_provider="offline",
        )
        self.db = Database(settings.database_url)
        self.rt = Runtime(
            self.db,
            settings,
            model_factory=model_factory,
            catalog=PriceCatalog(BACKEND_ROOT / "fixtures"),
            policy=default_policy(),
            clock=lambda: NOW,
            sleep=lambda _s: None,
        )
        self._saver = SqliteSaver.from_conn_string(str(folder / "checkpoints.sqlite3"))
        self.app: App = build(self.rt, self._saver.__enter__())

    def close(self) -> None:
        self._saver.__exit__(None, None, None)
        self.db.engine.dispose()

    def start(self) -> Flow:
        return start(self.app, self.rt, SAM, RUN, REQUEST)

    def decide(self, who: Principal, *, reject: tuple[str, ...] = (), plan_hash: str | None = None) -> Flow:
        plan = run_of(self.app.get_state({"configurable": {"thread_id": RUN}}).values).plan
        assert plan is not None
        decisions: dict[str, Any] = {a.id: "reject" if a.id in reject else "approve" for a in plan.actions}
        return decide(self.app, who, RUN, plan_hash or plan.hash, decisions)

    def effects(self) -> int:
        with self.db.session() as s:
            return s.scalar(select(func.count()).select_from(ExecutionRow)) or 0


def run_of(flow: Any) -> RunState:
    return RunState.model_validate(flow["run"])


@pytest.fixture
def spawn(tmp_path: Path) -> Iterator[Callable[..., Process]]:
    ESTATE.clear()
    alive: list[Process] = []

    def make(model_factory: Callable[..., Any] = make_model) -> Process:
        p = Process(tmp_path, model_factory)
        if not alive:
            p.db.create_all()
            ingest(p.db, p.rt.settings, now=NOW)
            with p.db.session() as s:
                s.add(WorkspaceRow(id=WS, created_at=NOW, expires_at=NOW + dt.timedelta(days=3)))
        alive.append(p)
        return p

    yield make
    for p in alive:
        p.close()
    ESTATE.clear()


def test_the_graph_pauses_with_a_plan_and_no_effect(spawn: Callable[..., Process]) -> None:
    p = spawn()
    flow = p.start()
    assert flow["status"] == "awaiting_approval"
    assert p.app.get_state({"configurable": {"thread_id": RUN}}).next == ("countersign",)
    plan = run_of(flow).plan
    assert plan is not None
    assert (len(plan.actions), plan.total_monthly_savings, plan.approvals_required) == (8, 682.0, 2)
    assert p.effects() == 0


def test_two_people_countersign_in_other_processes_and_the_changes_run_once(
    spawn: Callable[..., Process],
) -> None:
    spawn().start()
    first = spawn()
    assert first.decide(ALEX)["status"] == "awaiting_approval"
    assert first.effects() == 0
    last = spawn()
    flow = last.decide(JORDAN)
    st = run_of(flow)
    assert flow["status"] == "completed"
    assert all(o.status == "succeeded" and o.verified for o in st.outcomes)
    assert sum(o.realized_monthly_savings for o in st.outcomes) == pytest.approx(682.0)
    assert st.plan is not None
    assert last.effects() == sum(len(a.steps) for a in st.plan.actions)


def test_a_refused_signature_leaves_the_run_waiting(spawn: Callable[..., Process]) -> None:
    p = spawn()
    p.start()
    requester_as_approver = Principal("sam", WS, "approver", Role.APPROVER, "Sam")
    assert "only an approver" in (p.decide(SAM)["refusal"] or "")
    assert "separation of duties" in (p.decide(requester_as_approver)["refusal"] or "")
    assert "not the current plan" in (p.decide(ALEX, plan_hash="0" * 64)["refusal"] or "")
    assert p.decide(ALEX)["refusal"] is None
    flow = p.decide(ALEX)
    assert "already decided" in (flow["refusal"] or "")
    assert (flow["status"], len(run_of(flow).approvals), p.effects()) == ("awaiting_approval", 1, 0)


def test_only_the_approved_actions_run(spawn: Callable[..., Process]) -> None:
    p = spawn()
    p.start()
    p.decide(ALEX, reject=("act-01",))
    st = run_of(p.decide(JORDAN))
    status = {o.action_id: o.status for o in st.outcomes}
    assert status.pop("act-01") == "rejected"
    assert set(status.values()) == {"succeeded"}


def test_rejecting_everything_ends_the_run(spawn: Callable[..., Process]) -> None:
    p = spawn()
    plan = run_of(p.start()).plan
    assert plan is not None
    flow = p.decide(ALEX, reject=tuple(a.id for a in plan.actions))
    assert (flow["status"], p.effects()) == ("rejected", 0)


def test_a_resource_that_changed_while_people_decided_is_dropped(spawn: Callable[..., Process]) -> None:
    p = spawn()
    plan = run_of(p.start()).plan
    assert plan is not None
    p.decide(ALEX)
    p.rt.sandbox.drift(WS, plan.actions[0])
    flow = p.decide(JORDAN)
    st = run_of(flow)
    assert flow["status"] == "completed_with_failures"
    assert [o.action_id for o in st.outcomes if o.status == "skipped"] == [plan.actions[0].id]


def test_a_crash_after_an_effect_replays_it_instead_of_repeating_it(
    spawn: Callable[..., Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    p = spawn()
    p.start()
    p.decide(ALEX)
    real = p.rt.executor.run

    def die_after_the_effect(*args: Any, **kwargs: Any) -> Any:
        real(*args, **kwargs)
        raise RuntimeError("the process died before the checkpoint")

    monkeypatch.setattr(p.rt.executor, "run", die_after_the_effect)
    with pytest.raises(RuntimeError, match="died before the checkpoint"):
        p.decide(JORDAN)
    done = p.effects()
    assert done > 0

    q = spawn()
    flow = recover(q.app, RUN)
    st = run_of(flow)
    assert flow["status"] == "completed"
    assert st.plan is not None
    assert {x.status for x in st.outcomes[0].steps} == {"replayed"}
    assert q.effects() == sum(len(a.steps) for a in st.plan.actions)


def test_an_overloaded_model_is_retried_by_the_graph(spawn: Callable[..., Process]) -> None:
    failures = [ModelError("overloaded", "529")]

    def factory(state: Any, settings: Any) -> Any:
        if failures:
            raise failures.pop()
        return make_model(state, settings)

    flow = spawn(factory).start()
    assert (flow["status"], failures) == ("awaiting_approval", [])
    assert run_of(flow).budgets.model_turns == sum(line.startswith("agent:") for line in flow["log"])
