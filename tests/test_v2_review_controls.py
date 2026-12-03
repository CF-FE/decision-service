from fastapi.testclient import TestClient

from decision_service import v2_audit, v2_ledger

from decision_service.app import create_app
from decision_service.settings import Settings

from test_v2_ledger import example


PROJECT = "p"
BASE = "/v2/projects/p"
REG = BASE + "/registrations"
AUDITS = BASE + "/audits"
BATCH = BASE + "/batch-approvals"


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def client(tmp_path, *, assigned=False, archive_reader=False):
    def role(scope, grants):
        return {"caller_scope": scope, "project_ids": list(grants), "bank_ids": [], "v2_grants": grants}

    callers = {
        "producer": role("source", {p: ["read", "register"] for p in ("p", "q", "r", "s")}),
        "reviewer": role("reviewer", {"p": ["read", "review"], "r": ["read", "review"],
                                      **({"s": ["read"]} if archive_reader else {})}),
        "other-reviewer": role("other-reviewer", {"p": ["read", "review"]}),
        "dot": role("dot", {"p": ["audit"]}),
    }
    return TestClient(create_app(Settings(db_path=tmp_path / "test.sqlite3", callers=callers,
                                          v2_auditors={PROJECT: "dot"} if assigned else {})))


def register(http, key, scene, *, project=PROJECT, revision=1, kind="exercise", registered_at=None,
             recheck_at=None, result_outcome=None):
    reg = example(registration_id=key, scene_id=scene, origin=None, revision=revision, sample_kind=kind,
                  subject_ref={"task_id": key, "unit_id": "unit", "unit_id_source": "adapter"})
    reg["node"]["recheck_at"] = recheck_at or ("2099-12-02T00:00:00Z" if revision == 2 else None)
    if registered_at is not None:
        reg["registered_at"] = registered_at
    if result_outcome is not None:
        [expected] = [event for event in reg["expected_events"] if event["kind"] == "result"]
        reg["result"] = {"event_id": expected["event_id"], "revision": 1, "observed_at": reg["registered_at"],
                         "artifact_version": reg["artifact_version"], "goal_id": reg["goal"]["goal_id"],
                         "outcome": result_outcome, "evidence_refs": ["fixture://result"]}
    response = http.post(f"/v2/projects/{project}/registrations", headers=auth("producer"), json=reg)
    return response.raise_for_status().json()["registration"]


def opinion(http, key, choice, reason, *, op):
    return http.post(AUDITS, headers=auth("reviewer"), json={
        "operation_id": op, "registration_id": key, "seen_revision": 1,
        "source": "human", "opinion": choice, "reason": reason,
    })


def test_review_evidence_is_taken_from_seen_version_and_unassigned_opinion_can_be_reassigned(tmp_path):
    with client(tmp_path) as http:
        snapshot = register(http, "a", "cover.internal")
        register(http, "a", "cover.internal", revision=2)
        assert opinion(http, "a", "disapprove", " \n\t ", op="blank").status_code == 400
        one = opinion(http, "a", "approve", "", op="approve-a").raise_for_status().json()
        assert opinion(http, "a", "approve", "", op="approve-a").json() == one
        assert one["assigned_to"] is None and one["status"] == "waiting_claim"
        assert one["seen_revision"] == one["seen"]["revision"] == 1
        assert one["seen"]["artifact_version"] == snapshot["artifact_version"]
        assert one["claim"]["scope"] == snapshot["goal"]["criterion"]
        assert set(snapshot["evidence_refs"]) <= set(one["claim"]["evidence_refs"])
        assert one["opinions"][0]["reason"] == ""
        two = opinion(http, "a", "approve", " 建议复看同版样图 ", op="approve-note").json()
        assert two["audit_id"] == one["audit_id"]
        assert two["opinions"][-1]["reason"] == "建议复看同版样图"
        three = opinion(http, "a", "disapprove", "同版样图不足", op="disapprove-a").json()
        assert three["opinions"][-1]["reason"] == "同版样图不足"

    with client(tmp_path, assigned=True) as http:
        key = f"{AUDITS}/{one['audit_id']}"
        stored = http.get(key, headers=auth("reviewer")).raise_for_status().json()
        assert stored == three
        assigned = http.post(key, headers=auth("reviewer"), json={
            "operation_id": "assign-existing", "expected_revision": stored["revision"], "action": "reassign",
            "data": {"scope": stored["claim"]["scope"], "reason": "正式身份已就绪", "evidence_refs": ["assignment"]},
        }).raise_for_status().json()
        assert assigned["assigned_to"] == "dot" and assigned["opinions"] == stored["opinions"]
        claimed = http.post(key, headers=auth("dot"), json={
            "operation_id": "claim-existing", "expected_revision": assigned["revision"], "action": "claim",
            "data": {"opinion_id": stored["opinions"][0]["opinion_id"]},
        }).raise_for_status().json()
        assert claimed["opinions"][0]["claimed_by"] == "dot"


def test_batch_uses_signed_filter_snapshot_and_exact_revisions(tmp_path):
    with client(tmp_path) as http:
        for key in range(33):
            register(http, f"cover-{key:02}", "cover.Five_人")
        register(http, "other-scene", "audio.route")
        register(http, "natural", "cover.Five_人", kind="natural")
        register(http, "foreign", "cover.Five_人", project="q")
        opinion(http, "cover-00", "approve", "已有认可", op="approved-first").raise_for_status()
        headers = auth("reviewer")
        filters = {"scene_query": "  FIVE_人 ", "sample_kind": "exercise", "feedback_missing": False}
        preview = http.get(BATCH, headers=headers, params=filters).raise_for_status().json()
        assert len(preview["items"]) == 33
        assert http.get(BATCH, headers=auth("producer")).status_code == 403
        assert http.post(BATCH, headers=auth("producer"), json=preview).status_code == 403
        assert http.post("/v2/projects/q/batch-approvals", headers=headers, json=preview).status_code == 403
        assert http.post(BATCH, headers=auth("other-reviewer"), json=preview).status_code == 400
        assert http.post(BATCH, headers=headers, json={**preview, "items": preview["items"][:-1]}).status_code == 400
        register(http, "cover-01", "cover.Five_人", revision=2)
        register(http, "cover-new", "cover.Five_人")
        result = http.post(BATCH, headers=headers, json=preview).raise_for_status().json()["items"]
        assert len(result) == 33
        assert result[0]["status"] == "already_approved"
        assert result[1] == {"registration_id": "cover-01", "revision": 1, "status": "changed", "current_revision": 2}
        assert all(item["status"] == "approved" and item["audit_id"] for item in result[2:])
        audits = http.get(AUDITS, headers=headers).json()["items"]
        assert {item["registration_id"] for item in audits} == {f"cover-{n:02}" for n in range(33)} - {"cover-01"}
        assert all(len(item["opinions"]) == 1 for item in audits)
        assert all(item["seen_revision"] == 1 for item in audits)

    with client(tmp_path) as http:
        replay = http.post(BATCH, headers=headers, json=preview).raise_for_status().json()["items"]
        assert [item["status"] for item in replay] == ["already_approved", "changed"] + ["already_approved"] * 31
        assert {item.get("opinion_id") for item in replay} == {item.get("opinion_id") for item in result}


def test_batch_explicit_subset_requires_signed_targets_and_keeps_unchecked_items_untouched(tmp_path):
    with client(tmp_path) as http:
        for key in ("one", "two", "three"):
            register(http, key, "cover")
        register(http, "outside-filter", "audio")
        headers = auth("reviewer")
        preview = http.get(BATCH, headers=headers, params={"scene_query": "cover"}).raise_for_status().json()
        targets = {row["registration_id"]: row for row in preview["items"]}
        one, two = targets["one"], targets["two"]
        for selection in (None, [], [one, one], [{**one, "revision": 2}],
                          [two, {"registration_id": "outside-filter", "revision": 1}]):
            assert http.post(BATCH, headers=headers, json={**preview, "selected": selection}).status_code == 400
        assert http.get(AUDITS, headers=headers).json()["items"] == []
        register(http, "two", "cover", revision=2)
        register(http, "arrived-after-preview", "cover")
        body = {**preview, "selected": [one, two]}
        first = http.post(BATCH, headers=headers, json=body).raise_for_status().json()["items"]
        second = http.post(BATCH, headers=headers, json=body).raise_for_status().json()["items"]
        assert [item["status"] for item in first] == ["approved", "changed"]
        assert [item["status"] for item in second] == ["already_approved", "changed"]
        assert first[0]["opinion_id"] == second[0]["opinion_id"]
        [audit] = http.get(AUDITS, headers=headers).json()["items"]
        assert audit["registration_id"] == one["registration_id"] and len(audit["opinions"]) == 1


def test_my_review_projects_only_latest_ordinary_opinion_for_exact_viewer_and_revision(tmp_path):
    with client(tmp_path) as http:
        for item in ("a", "b", "c", "d", "e"):
            register(http, item, "cover.Internal")
        register(http, "a", "cover.Internal", project="q")
        headers = auth("reviewer")
        for item in ("a", "b", "d"):
            opinion(http, item, "approve", "最初认可 " + item, op="approve-" + item).raise_for_status()
        register(http, "d", "cover.Internal", revision=2)
        http.post(AUDITS, headers=headers, json={
            "operation_id": "disagree-a", "registration_id": "a", "seen_revision": 1,
            "source": "human", "opinion": "disapprove", "reason": "我的异议\n保留第二行",
            "claim": {"step": "cover-check", "statement": "单独核对封面", "scope": "封面",
                      "evidence_refs": ["fixture-other-claim"]},
        }).raise_for_status()
        other = http.post(AUDITS, headers=auth("other-reviewer"), json={
            "operation_id": "foreign-position", "registration_id": "c", "seen_revision": 1,
            "source": "human", "opinion": "approve", "reason": "其他审阅人的理由",
        })
        other.raise_for_status()
        opinion(http, "e", "approve", "认可补充", op="approve-e").raise_for_status()

        filters = {"scene_query": " cover ", "sample_kind": "exercise", "feedback_missing": False}
        everything = http.get(REG, headers=headers, params=filters).raise_for_status().json()["items"]
        assert {r["registration_id"]: r["review_opinion"] for r in everything} == {
            "a": "disapprove", "b": "approve", "c": None, "d": None, "e": "approve",
        }
        assert all("review_reason" not in r for r in everything)
        for status, ids in (("approve", ["b", "e"]), ("disapprove", ["a"])):
            params = {**filters, "review_status": status}
            preview = http.get(BATCH, headers=headers, params=params).raise_for_status().json()["items"]
            page = http.get(REG, headers=headers, params={**params, "limit": 1}).raise_for_status().json()
            seen = [page["items"][0]["registration_id"]]
            if page["next_cursor"]:
                more = http.get(REG, headers=headers, params={**params, "cursor": page["next_cursor"], "limit": 1})
                seen.extend(r["registration_id"] for r in more.raise_for_status().json()["items"])
            assert seen == ids == [r["registration_id"] for r in preview]
        read = lambda key, **kw: http.get(REG + "/" + key, headers=headers, params=kw).raise_for_status().json()
        assert read("a")["review_reason"] == "我的异议\n保留第二行"
        assert read("c")["review_reason"] is None
        assert read("e")["review_reason"] == "认可补充"
        assert read("d")["review_opinion"] is None and read("d", revision=1)["review_opinion"] == "approve"
        for path in (REG, REG + "/a", "/v2/projects/q/registrations/a"):
            data = http.get(path, headers=auth("producer")).raise_for_status().json()
            assert "review_opinion" not in data and "review_reason" not in data
            assert all("review_opinion" not in row for row in data.get("items", []))
        assert http.get(REG, headers=auth("producer"), params={"review_status": "approve"}).status_code == 403


def test_batch_replay_after_newer_dissent_preserves_it_and_new_batch_can_approve(tmp_path):
    with client(tmp_path) as http:
        register(http, "cover", "cover.Internal")
        headers = auth("reviewer")
        preview = http.get(BATCH, headers=headers).raise_for_status().json()
        body = {**preview, "selected": preview["items"], "operation_id": "first"}
        first = http.post(BATCH, headers=headers, json=body).raise_for_status().json()["items"][0]
        assert first["status"] == "approved"
        opinion(http, "cover", "disapprove", "后来发现图稿有误", op="later-dissent").raise_for_status()
        replay = http.post(BATCH, headers=headers, json=body).raise_for_status().json()["items"][0]
        assert replay["status"] == "superseded" and replay["review_opinion"] == "disapprove"
        legacy = http.post(BATCH, headers=headers, json=preview).raise_for_status().json()["items"][0]
        assert legacy["status"] == "superseded"
        assert http.get(REG + "/cover", headers=headers).json()["review_reason"] == "后来发现图稿有误"
        next_body = {**body, "operation_id": "new-deliberate-batch"}
        fresh = http.post(BATCH, headers=headers, json=next_body).raise_for_status().json()["items"][0]
        assert fresh["status"] == "approved" and fresh["opinion_id"] != first["opinion_id"]
        assert http.post(BATCH, headers=headers, json=next_body).json()["items"][0]["opinion_id"] == fresh["opinion_id"]
        registry = http.get(REG + "/cover", headers=headers).json()
        assert registry["review_opinion"] == "approve" and registry["review_reason"] == ""
        audit = http.get(AUDITS + "/" + first["audit_id"], headers=headers).json()
        assert audit["status"] == "waiting_claim"
        assert [(o["opinion"], o["reason"]) for o in audit["opinions"]] == [
            ("approve", ""), ("disapprove", "后来发现图稿有误"), ("approve", ""),
        ]


def test_scene_queries_are_literal_and_filter_before_paging(tmp_path):
    with client(tmp_path) as http:
        for key, scene, kind in (("a", "audio.cut", "natural"), ("b", "Cover.Same_Size中文", "natural"),
                                 ("c", "cover.same-size中文", "natural"), ("d", "cover.other", "exercise")):
            register(http, key, scene, kind=kind)
            opinion(http, key, "approve", "", op="read-" + key).raise_for_status()
        register(http, "foreign", "cover.same-size中文", project="q")
        headers = auth("reviewer")
        filters = {"scene_query": "  cOvEr ", "limit": 1, "sample_kind": "natural", "feedback_missing": False}
        first = http.get(REG, headers=headers, params=filters).raise_for_status().json()
        second = http.get(REG, headers=headers, params={**filters, "cursor": first["next_cursor"]}).json()
        assert [p["items"][0]["registration_id"] for p in (first, second)] == ["b", "c"]
        assert second["next_cursor"] is None
        assert http.get(REG, headers=headers, params={"scene_id": "cover"}).json()["items"] == []
        assert len(http.get(REG, headers=headers, params={"scene_query": " \n "}).json()["items"]) == 4
        for endpoint in (REG, AUDITS):
            assert [item["registration_id"] for item in http.get(endpoint, headers=headers,
                                                                   params={"scene_query": "_size中文"}).json()["items"]] == ["b"]
            assert http.get(endpoint, headers=headers, params={"scene_query": "%"}).json()["items"] == []
        audit_filters = {"scene_query": " 中文 ", "pending_only": True, "limit": 1}
        first = http.get(AUDITS, headers=headers, params=audit_filters).json()
        second = http.get(AUDITS, headers=headers, params={**audit_filters, "cursor": first["next_cursor"]}).json()
        assert [p["items"][0]["registration_id"] for p in (first, second)] == ["b", "c"]
        assert http.get(AUDITS, headers=headers, params={"scene_query": "中文", "registration_id": "a"}).json()["items"] == []
        assert http.get("/v2/projects/q/registrations", headers=headers, params=filters).status_code == 403


def test_project_names_refresh_and_are_visible_only_for_granted_projects(tmp_path):
    names = tmp_path / "v2-project-names.json"
    with client(tmp_path) as http:
        headers = auth("reviewer")
        names.write_text('{"p":" 同名 ","q":"未授权","r":"同名"}')
        projects = http.get("/v2/projects", headers=headers).json()["projects"]
        assert [(row["project_id"], row["name"]) for row in projects] == [("p", "同名"), ("r", "同名")]
        names.write_text('{"p":"改名","r":" "}')
        projects = http.get("/v2/projects", headers=headers).json()["projects"]
        assert projects[0]["name"] == "改名" and "name" not in projects[1]
        names.write_text("{")
        assert all("name" not in row for row in http.get("/v2/projects", headers=headers).json()["projects"])


def test_archive_boundary_and_replay_preserve_registration_and_legacy_reads(tmp_path, monkeypatch):
    now = ["2026-12-09T00:00:00.000000Z"]
    monkeypatch.setattr(v2_ledger, "now", lambda: now[0])
    monkeypatch.setattr(v2_audit, "now", lambda: now[0])
    headers = auth("reviewer")
    with client(tmp_path) as http:
        old = "2026-12-01T23:59:59.999999Z"
        boundary = "2026-12-02T08:00:00+08:00"
        register(http, "old", "cover", registered_at=old)
        register(http, "old", "cover", revision=2, registered_at=old, recheck_at="2026-12-03T00:00:00Z")
        register(http, "edge", "cover", registered_at=boundary)
        register(http, "fresh", "cover", registered_at="2026-12-08T00:00:00Z")

        def get(path, **params):
            return http.get(path, headers=headers, params=params).raise_for_status().json()

        page = get(REG, archive_scope="current", limit=1)
        assert [row["registration_id"] for row in page["items"]] == ["edge"]
        assert page["archive_refresh_at"] == now[0]
        current = get(BATCH, archive_scope="current", archive_as_of=page["archive_as_of"])
        assert current["items"] == [{"registration_id": "edge", "revision": 1},
                                    {"registration_id": "fresh", "revision": 1}]
        assert get(REG, archive_scope="archived", feedback_missing=True)["items"][0]["revision"] == 2
        assert len(get(REG)["items"]) == 3

        now[0] = "2026-12-09T00:00:00.000001Z"
        continu = get(REG, archive_scope="current", archive_as_of=page["archive_as_of"], cursor=page["next_cursor"])
        assert [row["registration_id"] for row in continu["items"]] == ["fresh"]
        assert [row["registration_id"] for row in get(REG, archive_scope="archived")["items"]] == ["edge", "old"]
        assert http.post(BATCH, headers=headers, json={**current, "archive_scope": "archived"}).status_code == 400
        assert http.post(BATCH, headers=headers, json={k: v for k, v in current.items() if k != "archive_scope"}).status_code == 400
        body = {**current, "operation_id": "archive-crossing"}
        outcome = http.post(BATCH, headers=headers, json=body).raise_for_status().json()["items"]
        assert [item["status"] for item in outcome] == ["scope_changed", "approved"]
        retry = http.post(BATCH, headers=headers, json=body).raise_for_status().json()["items"]
        assert [item["status"] for item in retry] == ["scope_changed", "already_approved"]
        scoped_archive = get(BATCH, archive_scope="archived")
        assert [row["registration_id"] for row in scoped_archive["items"]] == ["edge", "old"]
        assert http.post(BATCH, headers=headers, json={**scoped_archive, "selected": scoped_archive["items"][:1]}
                         ).raise_for_status().json()["items"][0]["status"] == "approved"
        assert get(REG + "/edge")["review_opinion"] == "approve"
        assert get(REG + "/old", revision=1)["review_opinion"] is None
        assert len(get(AUDITS)["items"]) == 2


def test_global_archive_pagination_keeps_same_id_in_distinct_projects_and_restricts_rights(tmp_path, monkeypatch):
    monkeypatch.setattr(v2_ledger, "now", lambda: "2026-12-09T00:00:00.000000Z")
    headers = auth("reviewer")
    path = "/v2/archived-registrations"
    with client(tmp_path, archive_reader=True) as http:
        for project in ("p", "q", "r", "s"):
            register(http, "same", "Cover.X", project=project, registered_at="2026-12-01T12:00:00Z",
                     result_outcome="pending" if project in ("q", "r") else None)
        register(http, "older", "Cover.X", registered_at="2026-11-30T12:00:00Z")
        register(http, "now", "Cover.X", registered_at="2026-12-08T12:00:00Z")
        opinion(http, "same", "approve", "归档原意见", op="approved-archive").raise_for_status()
        assert http.get(path).status_code == 401
        page_params = {"limit": 1, "scene_query": "  COVER. "}
        found = []
        while True:
            page = http.get(path, headers=headers, params=page_params).raise_for_status().json()
            [item] = page["items"]
            found.append((item["project_id"], item["registration_id"], item.get("review_opinion"),
                          item["result_report_count"]))
            page_params["cursor"] = page["next_cursor"]
            page_params["archive_as_of"] = page["archive_as_of"]
            if not page_params["cursor"]:
                break
        assert found == [("s", "same", None, 0), ("r", "same", None, 1),
                         ("p", "same", "approve", 0), ("p", "older", None, 0)]
        without_reports = http.get(path, headers=headers, params={"outcome_status": "no_result"}).raise_for_status().json()
        assert [(x["project_id"], x["registration_id"], x["result_report_count"]) for x in without_reports["items"]] == [
            ("s", "same", 0), ("p", "same", 0), ("p", "older", 0),
        ]
        approved = http.get(path, headers=headers, params={"review_status": "approve"}).raise_for_status().json()
        assert [(x["project_id"], x["registration_id"]) for x in approved["items"]] == [("p", "same")]
        assert http.get(path, headers=headers, params={"cursor": "q:same"}).status_code == 400
        assert http.get("/v2/projects/s/batch-approvals", headers=headers,
                        params={"archive_scope": "archived"}).status_code == 403
