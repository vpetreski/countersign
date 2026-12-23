"""Three commands, three processes, one run: `start`, `countersign`, `show` (and `resume` after a crash).

Every command opens the two SQLite files, does its part and exits, so the pause for a person really is a
checkpoint on disk and not a waiting process. `--as` stands in for an identity provider: real callers would be
authenticated before `decide`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from countersign.agent.runtime import Principal, Role, Runtime
from countersign.agent.state import RunState, Verdict
from countersign.data.ingest import ingest
from countersign.data.pricing import PriceCatalog
from countersign.models.factory import make_model
from countersign.policy.engine import default_policy
from countersign.settings import BACKEND_ROOT, Settings
from countersign.store.db import Database
from countersign.store.migrate import upgrade
from countersign.store.schema import WorkspaceRow
from langgraph.checkpoint.sqlite import SqliteSaver

from countersign_langgraph.graph import App, Flow, build, decide, recover, start

WORKSPACE = "ws_poc"
REQUEST = "Find idle development VMs and unattached disks and propose savings."
PEOPLE = {
    "sam": Principal("sam", WORKSPACE, "operator", Role.OPERATOR, "Sam"),
    "alex": Principal("alex", WORKSPACE, "approver", Role.APPROVER, "Alex"),
    "jordan": Principal("jordan", WORKSPACE, "approver2", Role.APPROVER, "Jordan"),
}


@contextmanager
def opened(folder: Path) -> Iterator[tuple[App, Runtime]]:
    folder.mkdir(parents=True, exist_ok=True)
    settings = Settings(database_url=f"sqlite:///{folder / 'estate.sqlite3'}", live_prices=False)
    db = Database(settings.database_url)
    runtime = Runtime(
        db,
        settings,
        model_factory=make_model,
        catalog=PriceCatalog(BACKEND_ROOT / "fixtures"),
        policy=default_policy(),
    )
    upgrade(db)
    ingest(db, settings)
    with db.session() as s:
        if s.get(WorkspaceRow, WORKSPACE) is None:
            now = dt.datetime.now(dt.UTC)
            s.add(WorkspaceRow(id=WORKSPACE, created_at=now, expires_at=now + dt.timedelta(days=3)))
    try:
        with SqliteSaver.from_conn_string(str(folder / "checkpoints.sqlite3")) as saver:
            yield build(runtime, saver), runtime
    finally:
        db.engine.dispose()


def show(run_id: str, flow: Flow) -> None:
    if not flow:
        raise SystemExit(f"no run {run_id}")
    print("\n".join(flow["log"]))
    st = RunState.model_validate(flow["run"])
    print(f"\n{run_id}: {flow['status']}")
    if flow.get("refusal"):
        print(f"refused: {flow['refusal']}")
    if flow["status"] == "awaiting_approval" and st.plan is not None:
        for a in st.plan.actions:
            print(f"  {a.id}  {a.operation.value:12} {a.ref:28} risk {a.risk.value}")
        have, need = len(st.approvals), st.plan.approvals_required
        print(f"  ${st.plan.total_monthly_savings:,.2f} a month, countersigned {have} of {need}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="countersign-langgraph")
    parser.add_argument("--data", type=Path, default=Path("data"), help="folder of the two SQLite files")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("start", help="the agent plans, then the graph pauses")
    p.add_argument("request", nargs="?", default=REQUEST)
    p = sub.add_parser("countersign", help="decide on the paused plan")
    p.add_argument("run_id")
    p.add_argument("--as", dest="who", choices=PEOPLE, required=True)
    p.add_argument("--reject", nargs="*", default=[], metavar="ACTION", help="action ids to reject")
    for name, text in (("show", "print a run"), ("resume", "continue a run whose process died")):
        sub.add_parser(name, help=text).add_argument("run_id")
    args = parser.parse_args(argv)

    with opened(args.data) as (app, runtime):
        if args.command == "start":
            run_id = "run_" + secrets.token_hex(4)
            show(run_id, start(app, runtime, PEOPLE["sam"], run_id, args.request))
            return 0
        flow = cast("Flow", app.get_state({"configurable": {"thread_id": args.run_id}}).values)
        if args.command == "resume":
            flow = recover(app, args.run_id)
        elif args.command == "countersign":
            plan = RunState.model_validate(flow["run"]).plan if flow else None
            if plan is None:
                raise SystemExit(f"{args.run_id} has no plan to countersign")
            decisions: dict[str, Verdict] = {
                a.id: "reject" if a.id in args.reject else "approve" for a in plan.actions
            }
            flow = decide(app, PEOPLE[args.who], args.run_id, plan.hash, decisions)
        show(args.run_id, flow)
    return 0


if __name__ == "__main__":
    sys.exit(main())
