"""Concurrent SQLite repository smoke test across isolated customer scopes."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

import db


@pytest.mark.slow
def test_sqlite_concurrent_run_and_decision_writes_are_isolated(monkeypatch, tmp_path):
    workers = 20
    writes_per_worker = 4
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "concurrency.db")
    monkeypatch.setenv("DATABASE_URL", "")

    # Create the schema before releasing all workers to avoid making initial
    # schema setup itself the race under test.
    db.log_run("bootstrap", {}, {"ready": True}, scope_id="bootstrap")
    barrier = Barrier(workers)
    run_tag = uuid4().hex

    def exercise_scope(worker_id: int):
        scope_id = f"{run_tag}-scope-{worker_id}"
        barrier.wait(timeout=15)
        run_ids = []
        for sequence in range(writes_per_worker):
            run_id = db.log_run(
                "concurrency_probe",
                {"worker": worker_id, "sequence": sequence},
                {"value": f"{worker_id}:{sequence}"},
                scope_id=scope_id,
            )
            run_ids.append(run_id)
            visible = db.get_runs([run_id], scope_id=scope_id)
            assert set(visible) == {run_id}
            assert visible[run_id]["result"] == {"value": f"{worker_id}:{sequence}"}
            db.save_decision(
                f"{run_tag}-decision-{worker_id}-{sequence}",
                "accepted",
                scope_id=scope_id,
            )
        return scope_id, run_ids

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(exercise_scope, worker) for worker in range(workers)]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result(timeout=60))
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower():
                    pytest.fail(f"SQLite write/read contention raised database locked: {exc}")
                raise

    all_ids = [run_id for _, ids in outcomes for run_id in ids]
    assert len(all_ids) == workers * writes_per_worker
    assert len(set(all_ids)) == len(all_ids)

    scope_ids = {scope for scope, _ in outcomes}
    for scope_id, run_ids in outcomes:
        visible = db.get_runs(run_ids, scope_id=scope_id)
        assert set(visible) == set(run_ids), f"lost run record in {scope_id}"
        decisions = db.list_decisions(scope_id)
        assert len(decisions) == writes_per_worker
        assert all(decision["status"] == "accepted" for decision in decisions)
        assert all(
            not db.get_runs(run_ids, scope_id=other_scope)
            for other_scope in scope_ids
            if other_scope != scope_id
        )
