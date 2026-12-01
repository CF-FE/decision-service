from urllib.parse import urljoin

from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Mount

from decision_service.app import create_app
from decision_service.settings import Settings

from test_v2_ledger import example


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
