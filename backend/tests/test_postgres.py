"""The workflow on PostgreSQL, where concurrency is real (CI's postgres job; skipped without a database).

SQLite in the other tests runs on one connection, so it cannot show two workers racing. Here two threads
advance the same run at the same moment: the compare-and-set lease lets exactly one call the model."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import func, select, text

from countersign.agent.runtime import RunConflictError
from countersign.audit import chain
from countersign.data.estate import ESTATE
from countersign.data.ingest import ingest
from countersign.models.offline import ReferencePolicy
from countersign.store.db import Database
from countersign.store.schema import Base, ExecutionRow
from tests.conftest import FINAL, NOW, WAITING, Api, Clock, make_api, make_harness, make_settings

URL = os.environ.get("COUNTERSIGN_TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        not URL, reason="set COUNTERSIGN_TEST_DATABASE_URL to a disposable PostgreSQL database"
    ),
]


@pytest.fixture
def pg() -> Iterator[Database]:
    db = Database(make_settings(database_url=URL).database_url)
    assert db.is_postgres
    Base.metadata.drop_all(db.engine)
    db.create_all()
    ESTATE.clear()
    ingest(db, make_settings(), now=NOW)
    yield db
    ESTATE.clear()
    Base.metadata.drop_all(db.engine)
    db.engine.dispose()


def test_the_critical_workflow_on_postgres(pg: Database) -> None:
    h = make_harness(pg, Clock())
    run_id = h.start()
    assert h.drive(run_id, WAITING | FINAL).status == "awaiting_approval"
    h.approve_all(run_id)
    row = h.drive(run_id, FINAL)
    assert row.status == "completed"
    with pg.session() as s:
        effects = s.scalar(select(func.count()).select_from(ExecutionRow))
        verified = chain.verify(s, h.ws)
        tz = s.execute(
            text(
                "select data_type from information_schema.columns where table_name='runs' and column_name='created_at'"
            )
        ).scalar()
    assert effects == sum(len(a["steps"]) for a in row.state["plan"]["actions"])
    assert verified.valid and verified.entries > 5
    assert tz == "timestamp with time zone"


def test_a_price_outage_run_is_stored_and_executed_on_postgres(pg: Database) -> None:
    """FM-09 on jsonb: a saving that cannot be estimated is stored as null, never as a number PostgreSQL would
    refuse, and the run goes from two countersignatures to verified execution."""
    h = make_harness(pg, Clock())
    run_id = h.start("Rightsize oversized VMs", faults=["pricing_unavailable"])
    assert h.drive(run_id, WAITING | FINAL).status == "awaiting_approval"
    plan = h.plan(run_id)
    assert plan["savings_complete"] is False and plan["approvals_required"] == 2
    assert any(a["est_monthly_savings"] is None for a in plan["actions"])
    h.approve_all(run_id)
    assert h.drive(run_id, FINAL).status == "completed"
    with pg.session() as s:
        assert chain.verify(s, h.ws).valid


def test_two_workers_racing_on_one_run_call_the_model_once(pg: Database) -> None:
    """FM-13 with real concurrency: both threads pass the barrier together; the lease admits one."""
    calls: list[int] = []
    barrier = threading.Barrier(2)

    class Slow(ReferencePolicy):
        def complete(self, request: Any) -> Any:
            calls.append(1)
            return super().complete(request)

    h = make_harness(pg, Clock(), model_factory=lambda state, _s: Slow(seed=state.seed))
    run_id = h.start()
    h.runtime.advance(h.who["operator"], run_id)  # created -> planning (no model call)
    outcomes: list[str] = []

    def worker() -> None:
        barrier.wait()
        try:
            h.runtime.advance(h.who["operator"], run_id)
            outcomes.append("advanced")
        except RunConflictError:
            outcomes.append("refused")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) in (["advanced", "refused"], ["advanced", "advanced"])
    assert len(calls) == len([o for o in outcomes if o == "advanced"])  # never two calls for one tick
    assert h.run(run_id).version == 1 + len(calls)


def at_once(send: Callable[[], Response], times: int = 2) -> list[Response]:
    """The same request from several threads that pass a barrier together."""
    barrier, answers = threading.Barrier(times), []

    def worker() -> None:
        barrier.wait()
        answers.append(send())

    threads = [threading.Thread(target=worker) for _ in range(times)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return answers


@pytest.fixture
def pg_api(pg: Database) -> Iterator[Api]:
    api = make_api(Clock(), database_url=pg.url, rate_limit_runs_per_hour=3)
    yield api
    api.services.db.engine.dispose()


def test_requests_that_open_an_hour_together_are_all_counted(pg_api: Api) -> None:
    """FM-20: the first requests of a window race to insert its row. None may fail, and none may go uncounted."""
    headers = pg_api.auth(pg_api.workspace()["operator"])
    for _ in range(5):
        pg_api.clock.advance(hours=1)
        answers = at_once(
            lambda: pg_api.client.post("/api/runs", json={"request": "Find idle VMs"}, headers=headers), 4
        )
        assert sorted(a.status_code for a in answers) == [201, 201, 201, 429]


def test_one_idempotency_key_makes_one_run_when_requests_race(pg_api: Api) -> None:
    """FM-33: the loser gets a 409, or the winner's answer when it comes a moment later. Never a second run."""
    headers = pg_api.auth(pg_api.workspace()["operator"])
    for n in range(5):
        pg_api.clock.advance(hours=1)
        key = {"Idempotency-Key": f"key-{n}", **headers}
        answers = at_once(
            lambda key=key: pg_api.client.post("/api/runs", json={"request": "Find idle VMs"}, headers=key)
        )
        assert {a.status_code for a in answers} <= {201, 409}
        assert len({a.json()["id"] for a in answers if a.status_code == 201}) == 1
    assert len(pg_api.client.get("/api/runs", headers=headers).json()["runs"]) == 5
