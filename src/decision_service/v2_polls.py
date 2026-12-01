"""Receipts for actual audit queue scans, separate from business or handoff acceptance."""

from datetime import datetime, timezone
import json

from fastapi import Depends
from pydantic import AwareDatetime, Field, field_validator, model_validator

from .errors import APIError
from .models import StrictModel
from .settings import Caller, Name
from .storage import canonical
from .v2_auth import require_project


class PollReport(StrictModel):
    run_id: Name
    started_at: AwareDatetime
    finished_at: AwareDatetime
    audit_list_complete: bool
    registration_list_complete: bool
    multica_pending: int = Field(default=0, ge=0)
    problem: str | None = Field(default=None, max_length=500)

    @field_validator("started_at", "finished_at", mode="before")
    @classmethod
    def parse_timestamp(cls, value):
        return datetime.fromisoformat(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def ordering(self):
        if self.finished_at < self.started_at:
            raise ValueError("finish precedes start")
        return self


class V2Polls:
    def __init__(self, store, settings):
        self.store, self.settings = store, settings
        with store.transaction(write=True) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS v2_poll_runs (
                project TEXT NOT NULL, actor TEXT NOT NULL, run_id TEXT NOT NULL,
                finished TEXT NOT NULL, complete INTEGER NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (project, actor, run_id))""")
            conn.execute("CREATE INDEX IF NOT EXISTS v2_poll_time ON v2_poll_runs(project, finished)")

    def record(self, caller, project_id, body):
        require_project(caller, project_id, "audit", self.settings)
        if self.settings.auditor(project_id) != caller.caller_scope:
            raise APIError("forbidden_scope")
        if not isinstance(body, PollReport):
            body = PollReport.model_validate_json(canonical(body))
        data = body.model_dump(mode="json")
        for name in ("started_at", "finished_at"):
            data[name] = getattr(body, name).astimezone(timezone.utc).isoformat(timespec="microseconds")
        data["caller_scope"] = caller.caller_scope
        identity = project_id, caller.caller_scope, body.run_id
        frozen = canonical(data)
        with self.store.transaction(write=True) as conn:
            old = conn.execute("SELECT body FROM v2_poll_runs WHERE project=? AND actor=? AND run_id=?",
                               identity).fetchone()
            if old and old["body"] != frozen:
                raise APIError("input_conflict")
            if not old:
                conn.execute("INSERT INTO v2_poll_runs VALUES (?,?,?,?,?,?)",
                             (*identity, data["finished_at"], body.audit_list_complete and body.registration_list_complete, frozen))
        return data

    def mount(self, app, authenticate):
        @app.post("/v2/projects/{project_id}/polls")
        def record(project_id: str, body: PollReport, caller: Caller = Depends(authenticate)):
            return self.record(caller, project_id, body)

        @app.get("/v2/projects/{project_id}/polls")
        def status(project_id: str, caller: Caller = Depends(authenticate)):
            require_project(caller, project_id, "read")
            with self.store.transaction() as conn:
                query = "SELECT body FROM v2_poll_runs WHERE project=? "
                order = " ORDER BY finished DESC, run_id DESC LIMIT 1"
                latest = conn.execute(query + order, (project_id,)).fetchone()
                full = conn.execute(query + "AND complete=1" + order, (project_id,)).fetchone()
            return {"latest": json.loads(latest[0]) if latest else None,
                    "last_complete": json.loads(full[0]) if full else None}
