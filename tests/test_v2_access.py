from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from decision_service.errors import APIError, ERRORS
from decision_service.settings import Caller, Settings
from decision_service.storage import Store
from decision_service.v2_auth import ReviewSessions
from decision_service.v2_polls import V2Polls


@pytest.fixture
def clients(tmp_path):
    reader = Caller(caller_scope="web", project_ids=["one"], bank_ids=[],
                    v2_grants={"one": ["read", "review"]})
    dot = Caller(caller_scope="dot", project_ids=["one"], bank_ids=[], v2_grants={"one": ["audit"]})
    settings = Settings(db_path=tmp_path/"state.db", callers={"dot-secret": dot},
                        v2_web_logins={"a"*40: reader}, v2_auditors={"one": "dot"})
    def create():
        app = FastAPI()
        store = Store(settings.db_path)
        sessions = ReviewSessions(store, settings, lambda auth: dot if auth == "Bearer dot-secret" else None)
        sessions.mount(app)
        V2Polls(store, settings).mount(app, sessions.authenticate)

        @app.exception_handler(APIError)
        def handle(request, exc):
            return JSONResponse({"error": exc.code}, status_code=ERRORS[exc.code][0])

        return TestClient(app, base_url="https://local.test")
    return create, settings


def test_browser_session_revokes_and_requires_origin(clients):
    create, settings = clients
    client = create()
    origin = {"origin": "https://local.test"}
    assert client.post("/v2/session", json={"token": "a"*40}).status_code == 403
    assert client.post("/v2/session", headers=origin, json={"token": "dot-secret"}).status_code == 401
    assert client.post("/v2/session", headers=origin, json={"token": "a"*40}).status_code == 200
    assert client.get("/v2/projects").json()["projects"] == [{"project_id": "one", "permissions": ["read", "review"]}]
    assert client.delete("/v2/session", headers={"origin":"https://other.test"}).status_code == 403
    cookie = client.cookies.get("__Host-decision-review")
    resumed = create()
    resumed.cookies.set("__Host-decision-review", cookie, domain="local.test", path="/")
    assert resumed.get("/v2/projects").status_code == 200
    assert client.delete("/v2/session", headers=origin).status_code == 200
    assert resumed.get("/v2/projects").status_code == 401


def test_polls_persist_partial_and_complete_separately(clients):
    create, _ = clients
    client = create()
    auth = {"Authorization": "Bearer dot-secret"}
    first = {"run_id": "run1", "started_at": "2026-12-01T00:00:00Z", "finished_at": "2026-12-01T00:01:00Z",
             "audit_list_complete": True, "registration_list_complete": True, "multica_pending": 1}
    uri = "/v2/projects/one/polls"
    assert client.post(uri, headers=auth, json=first).status_code == 200
    assert client.post(uri, headers=auth, json=first).status_code == 200
    assert client.post(uri, headers=auth, json=dict(first, multica_pending=2)).status_code == 409
    partial = dict(first, run_id="run2", finished_at="2026-12-01T00:06:00Z", audit_list_complete=False)
    assert client.post(uri, headers=auth, json=partial).status_code == 200
    client.post("/v2/session", headers={"origin":"https://local.test"}, json={"token":"a"*40}).raise_for_status()
    assert client.post(uri, json=first, headers={"origin":"https://local.test"}).status_code == 403
    assert client.get("/v2/projects/other/polls").status_code == 403
    out = client.get(uri).json()
    assert [out[k]["run_id"] for k in ("latest","last_complete")] == ["run2","run1"]


def test_v2_grants_require_existing_project_and_dedicated_web_credential():
    with pytest.raises(ValidationError):
        Caller(caller_scope="r", project_ids=[], bank_ids=[], v2_grants={"p":["review"]})
    reviewer = Caller(caller_scope="r", project_ids=["p"], bank_ids=[], v2_grants={"p":["review"]})
    with pytest.raises(ValidationError):
        Settings(callers={"a"*40:reviewer}, v2_web_logins={"a"*40:reviewer})
    with pytest.raises(ValidationError):
        Settings(v2_web_logins={"a"*40:reviewer.model_copy(update={"v2_grants":{"p":["audit"]}})})
