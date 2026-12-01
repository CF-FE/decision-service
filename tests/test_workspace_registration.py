from datetime import datetime, timedelta, timezone
import json
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from decision_service.app import create_app
from decision_service.settings import Settings
from decision_service.workspace_directory import appointment_path, load_directory, refresh
from test_service import workflow
from test_v2_ledger import auth, example


def uid(number):
    return str(UUID(int=number))


WS, USER, FIRST, NEXT, MANUAL = map(uid, range(1001, 1006))
FANREN, OLD, NEW, HIDDEN_OLD, TIED = map(uid, range(1011, 1016))
A, B = "mds_" + "a" * 50, "mds_" + "b" * 50


def test_native_refresh_pairs_appointments_and_preserves_dot_names_on_failure(tmp_path):
    output = tmp_path / "directory.json"
    now = datetime.now(timezone.utc)
    fail = False
    previously_confirmed = None

    def native(request):
        if previously_confirmed is not None:
            assert appointment_path(output).read_bytes() == previously_confirmed
        if request.url.path == "/api/me":
            return httpx.Response(200, json={"id": USER})
        if request.url.path == f"/api/workspaces/{WS}":
            return httpx.Response(200, json={"id": WS})
        if fail:
            return httpx.Response(503)
        return httpx.Response(200, json={"projects": [
            {"id": FANREN, "title": "凡人", "workspace_id": WS, "created_at": now.isoformat(),
             "lead_type": "agent", "lead_id": FIRST},
            {"id": OLD, "title": "旧项目", "workspace_id": WS, "created_at": "bad",
             "lead_type": "agent", "lead_id": "bad"},
        ], "total": 2, "has_more": False})

    def sync():
        refresh("https://native.test", WS, USER, "fixture", output, transport=httpx.MockTransport(native))

    sync()
    sidecar = json.loads(appointment_path(output).read_text())
    assert {p["project_id"]: p["lead_id"] for p in sidecar["projects"]} == {FANREN: FIRST, OLD: None}
    assert load_directory(output, WS, 100) == {FANREN: "凡人", OLD: "旧项目"}
    original = output.read_bytes()
    previously_confirmed = appointment_path(output).read_bytes()
    fail = True
    with pytest.raises(httpx.HTTPStatusError):
        sync()
    assert not appointment_path(output).exists()
    assert output.read_bytes() == original


def app_settings(tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    boundary = now - timedelta(days=2)
    output = tmp_path / "directory.json"
    policies = {
        A: {"caller_scope": "multica-agent-" + FIRST, "project_ids": [FANREN], "bank_ids": [],
            "v2_grants": {FANREN: ["read"]}},
        B: {"caller_scope": "multica-agent-" + NEXT, "project_ids": [], "bank_ids": []},
        "static-token": {"caller_scope": "manual", "project_ids": [FANREN], "bank_ids": [],
                         "v2_grants": {FANREN: ["register"]}},
    }
    settings = Settings(db_path=tmp_path / "decision.sqlite", callers=policies,
                        workspace_registration={"workspace_id": WS, "source_user_id": USER, "active_after": boundary,
                                                "existing_projects": [FANREN], "excluded_projects": [OLD],
                                                "directory_path": output, "max_age_seconds": 120})

    def snapshot(lead=FIRST, *, lead_type="agent", age=0, source=USER, mismatch=False, new_date=None):
        scope = {"workspace_id": WS, "source_user_id": source, "fetched_at": int(now.timestamp()) - age}
        dates = {FANREN: now - timedelta(days=4), OLD: now - timedelta(days=1),
                 NEW: now - timedelta(days=1), HIDDEN_OLD: now - timedelta(days=4), TIED: boundary}
        projects = [{"project_id": p, "name": "同名"} for p in dates]
        output.write_text(json.dumps({**scope, "projects": projects}))
        rows = [{**p, "created_at": dates[p["project_id"]].isoformat(), "lead_type": lead_type, "lead_id": lead}
                for p in projects]
        if new_date is not None:
            next(row for row in rows if row["project_id"] == NEW)["created_at"] = new_date
        appointment_path(output).write_text(json.dumps({
            **scope, "fetched_at": scope["fetched_at"] - int(mismatch), "projects": rows
        }))

    return settings, snapshot


def post(client, project, token, *, revision=1, key="unit"):
    payload = example(registration_id=key, origin=None, revision=revision)
    payload["subject_ref"]["task_id"] = "task-" + key
    return client.post(f"/v2/projects/{project}/registrations", json=payload, headers=auth(token))


def test_dynamic_register_is_separate_from_v1_and_revoked_on_rotation_or_unavailable_directory(tmp_path):
    settings, snapshot = app_settings(tmp_path)
    snapshot()
    with TestClient(create_app(settings)) as client:
        wrong_origin = example()
        assert client.post(f"/v2/projects/{OLD}/registrations", json=wrong_origin, headers=auth(A)).status_code == 403
        assert post(client, FANREN, A).status_code == 200
        assert post(client, FANREN, A).json()["duplicate"]
        assert post(client, NEW, A).status_code == 200
        for outside in (OLD, HIDDEN_OLD, TIED):
            assert post(client, outside, A).status_code == 403
        assert client.post("/v1/decisions/evaluate", json=workflow(project_id=NEW), headers=auth(A)).status_code == 403
        assert client.get(f"/v2/projects/{NEW}/registrations", headers=auth(A)).status_code == 403
        assert settings.callers[A].project_ids == [FANREN]
        assert settings.callers[A].v2_grants == {FANREN: ["read"]}
        projected = client.get("/v2/projects", headers=auth(A)).json()["projects"]
        assert {r["project_id"]: r["permissions"] for r in projected} == {FANREN: ["read", "register"], NEW: ["register"]}
        for malformed_or_future in ("1900000000", "2099-01-01T00:00:00Z"):
            snapshot(new_date=malformed_or_future)
            assert settings.workspace_registration_state()["projects"][NEW]["status"] == "pending_creation_time"
            assert post(client, NEW, A, key="invalid-date").status_code == 403

        snapshot(NEXT)
        assert post(client, FANREN, A, key="old").status_code == 403
        assert post(client, FANREN, B, revision=2).status_code == 404
        assert post(client, FANREN, B, key="new").status_code == 200
        assert post(client, FANREN, "static-token", key="manual").status_code == 200
        for options in ({"lead_type": "member"}, {"lead": MANUAL}, {"age": 180}, {"source": MANUAL}, {"mismatch": True}):
            snapshot(**options)
            assert post(client, FANREN, A, key="blocked").status_code == 403
            assert client.get(f"/v2/projects/{FANREN}/registrations", headers=auth(A)).status_code == 200
        assert post(client, FANREN, "static-token", key="manual-after").status_code == 200


def test_shared_or_ambiguous_identity_cannot_inherit_register(tmp_path):
    settings, snapshot = app_settings(tmp_path)
    snapshot()
    data = settings.model_dump()
    data["github_oauth"] = {
        "public_base_url": "https://gateway.test/decision-service", "principals": {"github:shared": "multica-agent-" + FIRST},
        "allowed_client_redirect_uris": ["http://127.0.0.1:*/callback"],
        "client_id": "test-client", "client_secret": "test-secret", "signing_key": "a" * 48,
    }
    with TestClient(create_app(Settings.model_validate(data))) as client:
        assert post(client, FANREN, A).status_code == 403
    data.pop("github_oauth")
    data["callers"]["mds_" + "c" * 50] = data["callers"][A]
    with TestClient(create_app(Settings.model_validate(data))) as client:
        assert post(client, FANREN, A).status_code == 403
