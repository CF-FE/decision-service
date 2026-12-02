import json
from urllib.parse import urljoin
from uuid import UUID

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount

from decision_service.app import create_app
from decision_service import settings as settings_module
from decision_service.settings import Settings

from test_v2_ledger import example
from test_v2_audit import open_data
from test_workspace_audit import NATIVE_USER, WORKSPACE, directory


WEB_TOKEN = "review-login-" + "w" * 32
ORIGIN = "https://review.test"
PREFIX = "/decision-service"
PROJECT = f"{PREFIX}/v2/projects/p"
REGISTRATIONS = f"{PROJECT}/registrations"
PRODUCER = {"Authorization": "Bearer producer"}


def review_app(tmp_path):
    settings = Settings(
        db_path=tmp_path / "review.sqlite",
        callers={"producer": {"caller_scope": "executor", "project_ids": ["p"], "bank_ids": [],
                              "v2_grants": {"p": ["register"]}}},
        v2_web_logins={WEB_TOKEN: {"caller_scope": "web-reviewer", "project_ids": ["p"], "bank_ids": [],
                                  "v2_grants": {"p": ["read", "review"]}}},
    )
    # Model the path presented by Caddy, with a separate mounted API application.
    return Starlette(routes=[Mount(PREFIX, app=create_app(settings))])


def test_review_assets_are_public_and_resolve_under_proxy_prefix(tmp_path):
    with TestClient(review_app(tmp_path), base_url=ORIGIN) as client:
        page = client.get(f"{PREFIX}/review")
        assert page.status_code == 200
        assert "项目决策复核" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert WEB_TOKEN not in page.text
        for asset, tag, content_type in (
            ("review.css", 'href="./review.css"', "text/css"),
            ("review.js", 'src="./review.js"', "text/javascript"),
        ):
            assert tag in page.text
            reply = client.get(urljoin(str(page.url), f"./{asset}"))
            assert reply.status_code == 200
            assert reply.headers["content-type"].startswith(content_type)
            assert WEB_TOKEN not in reply.text


def test_review_reads_natural_pages_and_records_human_opinion_with_cookie(tmp_path):
    with TestClient(review_app(tmp_path), base_url=ORIGIN) as client:
        for index, kind in enumerate(("exercise", "natural", "exercise", "natural")):
            data = example(registration_id=f"reg-{index}", sample_kind=kind, origin=None,
                           subject_ref={"task_id": f"issue-{index}", "unit_id": "cover", "unit_id_source": "adapter"})
            written = client.post(REGISTRATIONS, headers=PRODUCER, json=data)
            assert written.status_code == 200, written.text
        login_url = f"{PREFIX}/v2/session"
        assert client.get(f"{PREFIX}/v2/projects").status_code == 401
        login = client.post(login_url, headers={"Origin": ORIGIN}, json={"token": WEB_TOKEN})
        assert login.status_code == 200
        assert WEB_TOKEN not in login.text
        assert "HttpOnly" in login.headers["set-cookie"]
        permissions = client.get(f"{PREFIX}/v2/projects").json()
        assert permissions == {"caller_scope": "web-reviewer",
                               "projects": [{"project_id": "p", "permissions": ["read", "review"]}]}
        filters = {"sample_kind": "natural", "scene_id": "cover.internal_review", "limit": 1}
        first = client.get(REGISTRATIONS, params=filters).json()
        second = client.get(REGISTRATIONS, params={**filters, "cursor": first["next_cursor"]}).json()
        assert [row["registration_id"] for page in (first, second) for row in page["items"]] == ["reg-1", "reg-3"]
        assert second["next_cursor"] is None

        opinion = {"operation_id": "web-test-opinion", "registration_id": "reg-1", "seen_revision": 1,
                   "claim": {"step": "cover.internal_review", "statement": "需要检查同版样图", "scope": "内部采用",
                             "evidence_refs": ["https://review.test/raw/source"]},
                   "source": "human", "opinion": "disapprove", "reason": "原件缺少小图"}
        opened = client.post(f"{PROJECT}/audits", headers={"Origin": ORIGIN}, json=opinion)
        assert opened.status_code == 200, opened.text
        record = opened.json()
        audit_url = f"{PROJECT}/audits/{record['audit_id']}"
        assert client.get(audit_url).json()["opinions"][0]["author"] == "web-reviewer"
        assert record["status"] == "waiting_claim"
        assert client.post(audit_url, headers={"Origin": ORIGIN}, json={
            "operation_id": "web-test-claim", "expected_revision": 1, "action": "claim", "data": {},
        }).status_code == 403
        assert client.delete(login_url, headers={"Origin": ORIGIN}).status_code == 200
        assert client.get(audit_url).status_code == 401


def test_workspace_review_tracks_live_directory_for_one_existing_cookie(tmp_path, monkeypatch):
    first, second, new, outside = [str(UUID(int=i)) for i in range(101, 105)]
    names = {first: "第一项目", second: "第二项目", new: "新项目"}
    directory_path = tmp_path / "directory.json"
    other_token = "other-review-" + "o" * 32
    settings = Settings(
        db_path=tmp_path / "review.sqlite",
        callers={"producer": {"caller_scope": "executor", "project_ids": [*names, outside], "bank_ids": [],
                              "v2_grants": {p: ["register"] for p in [*names, outside]}}},
        v2_web_logins={WEB_TOKEN: {"caller_scope": "web-reviewer", "project_ids": [first], "bank_ids": [],
                                  "v2_grants": {first: ["read", "review"]}},
                       other_token: {"caller_scope": "other-web", "project_ids": [outside], "bank_ids": [],
                                     "v2_grants": {outside: ["read"]}}},
        workspace_web_review={"caller_scope": "web-reviewer", "workspace_id": WORKSPACE,
                              "source_user_id": NATIVE_USER, "directory_path": directory_path},
    )
    directory(directory_path, {p: names[p] for p in (first, second)})
    headers = {"Origin": ORIGIN}

    def grants(client):
        return {row["project_id"]: row["permissions"] for row in client.get("/v2/projects").json()["projects"]}

    def registration_path(project):
        return f"/v2/projects/{project}/registrations"

    def archive(client):
        return {item["project_id"] for item in client.get("/v2/archived-registrations").json()["items"]}

    with (TestClient(create_app(settings), base_url=ORIGIN) as primary,
          TestClient(create_app(settings), base_url=ORIGIN) as other):
        records = {p: example(registration_id="original", origin=None, registered_at="2024-01-01T00:00:00Z")
                   for p in [*names, outside]}
        for project, record in records.items():
            primary.post(registration_path(project), headers=PRODUCER, json=record).raise_for_status()
        primary.post("/v2/session", headers=headers, json={"token": WEB_TOKEN}).raise_for_status()
        other.post("/v2/session", headers=headers, json={"token": other_token}).raise_for_status()
        assert grants(primary) == {first: ["read", "review"], second: ["read", "review"]}
        assert archive(primary) == {first, second}
        assert grants(other) == {outside: ["read"]}
        assert archive(other) == {outside}
        for project in (first, second):
            assert primary.get(registration_path(project)).status_code == 200
        for project in (new, outside):
            assert primary.get(registration_path(project)).status_code == 403

        audit_path = f"/v2/projects/{second}/audits"
        opened = primary.post(audit_path, headers=headers, json=open_data(records[second], opinion="approve"))
        assert opened.status_code == 200
        assert opened.json()["opinions"][0]["author"] == "web-reviewer"
        assert primary.get(audit_path).status_code == 200
        assert primary.post(f"{audit_path}/{opened.json()['audit_id']}", headers=headers, json={
            "operation_id": "disallowed-claim", "expected_revision": 1, "action": "claim", "data": {},
        }).status_code == 403
        assert primary.post(registration_path(second), headers=headers, json=records[second]).status_code == 403
        assert other.get(registration_path(second)).status_code == 403
        assert primary.get(registration_path(second), headers=PRODUCER).status_code == 403
        assert primary.get(registration_path(second), headers={"Authorization": "Bearer " + WEB_TOKEN}).status_code == 401

        native_directory = settings_module.load_directory

        def remove_project_after_authentication(*args, **kwargs):
            snapshot = native_directory(*args, **kwargs)
            directory(directory_path, {first: names[first]})
            return snapshot

        with monkeypatch.context() as patch:
            patch.setattr(settings_module, "load_directory", remove_project_after_authentication)
            revoked = primary.post(audit_path, headers=headers, json={
                **open_data(records[second], opinion="approve"), "operation_id": "revoked-before-review-write",
            })
        assert revoked.status_code == 403

        directory(directory_path, names)
        assert grants(primary)[new] == ["read", "review"]
        assert archive(primary) == set(names)
        directory(directory_path, {new: names[new]})
        assert grants(primary) == {new: ["read", "review"]}
        assert primary.get(registration_path(first)).status_code == 403
        assert archive(primary) == {new}

        def wrong_source():
            directory(directory_path, names)
            data = json.loads(directory_path.read_text())
            data["source_user_id"] = outside
            directory_path.write_text(json.dumps(data))

        for unavailable in (lambda: directory(directory_path, names, age=601),
                            lambda: directory(directory_path, names, workspace=outside),
                            wrong_source, directory_path.unlink):
            unavailable()
            assert grants(primary) == {}
            assert archive(primary) == set()
            assert primary.get(registration_path(new)).status_code == 403
            assert grants(other) == {outside: ["read"]}
        directory(directory_path, names)
        assert archive(primary) == set(names)
    assert settings.v2_web_logins[WEB_TOKEN].project_ids == [first]

    duplicate = settings.model_dump()
    duplicate["v2_web_logins"][other_token]["caller_scope"] = "web-reviewer"
    with pytest.raises(ValidationError, match="exactly one existing browser login"):
        Settings.model_validate(duplicate)
