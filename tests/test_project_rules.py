import json
import subprocess

import pytest
from pydantic import ValidationError

from decision_service.project_rules import ProjectRules, RuleError


NOW = "2026-12-01T10:30:00+08:00"
OLD = "2026-11-30T10:30:00+08:00"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def rule_repo(tmp_path):
    repo = tmp_path / "rules-repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    rules = repo / "decisions"
    rules.mkdir()
    (rules / "cover.review.json").write_text(json.dumps({
        "scene": "cover.review",
        "required": [
            {"id": "same-version", "field": "sample_version", "equals_field": "target_version"},
            {"id": "display-size", "field": "sample_px", "equals_field": "display_px"},
            {"id": "assessment", "field": "recognizable"},
        ],
        "exclude": [
            {"id": "legibility", "candidate_id": "adopt", "when": {"field": "recognizable", "equals": False}},
        ],
        "preferences": ["Preserve the good composition when possible."],
    }), encoding="utf-8")
    git(repo, "add", "decisions")
    git(repo, "commit", "-m", "publish rules")
    return repo


def project_config(repo):
    return {"bindings": [{
        "workspace_id": "work", "project_id": "p", "scene": "cover.review",
        "repository": str(repo), "ref": "refs/heads/main", "directory": "decisions",
        "enabled_at": "2026-12-01T10:00:00+08:00", "route_version": "cover-pilot-1",
    }]}


def input_snapshot(**changes):
    return {
        "workspace_id": "work", "project_id": "p", "scene": "cover.review",
        "task_id": "task-1", "unit_id": "cover-r1", "unit_id_source": "native",
        "question_key": "first", "question": "Which cover route?",
        "target_version": "r1", "goal_scope": "internal-cover",
        "success_criteria": "Same cover accepted for assembly only",
        "owner_ref": "agent:owner", "acceptance_node": "internal-review-complete",
        "native_ref": "multica:issue:task-1", "observed_at": NOW,
        "facts": {"display_px": 160},
        "evidence_refs": ["multica:comment:brief"],
        "choices": [
            {"candidate_id": "adopt", "description": "Adopt", "parameters": {}},
            {"candidate_id": "revise", "description": "Revise", "parameters": {}},
        ],
        **changes,
    }


def test_ref_preview_and_frozen_replay(tmp_path):
    repo = rule_repo(tmp_path)
    published = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-c", "draft")
    rule = repo / "decisions" / "cover.review.json"
    rule.write_text('{"scene":"cover.review"}', encoding="utf-8")
    git(repo, "commit", "-am", "preview without requirements")
    tool = ProjectRules(project_config(repo), tmp_path / "checkpoint.sqlite3")
    request = input_snapshot()
    preview = tool.preview(request, "refs/heads/draft")
    assert preview["baseline"]["status"] == "needs_evidence"
    assert preview["draft"]["status"] == "needs_model"
    frozen = tool.register(request)
    assert frozen["commit"] == published
    assert frozen["status"] == "needs_evidence"
    assert frozen["decision_id"] is None
    assert len(tool.pending()) == 1

    git(repo, "branch", "-f", "main", "draft")
    restarted = ProjectRules(project_config(repo), tmp_path / "checkpoint.sqlite3")
    assert restarted.register(request) == frozen
    with pytest.raises(RuleError, match="frozen input"):
        restarted.register(input_snapshot(facts={"display_px": 480}))
    with pytest.raises(RuleError, match="frozen root"):
        restarted.register(input_snapshot(question_key="second"))
    corrected = restarted.register(input_snapshot(
        question_key="second", prior_registration_id=frozen["registration_id"],
    ))
    assert corrected["commit"] == git(repo, "rev-parse", "refs/heads/main")
    assert corrected["status"] == "needs_model"
    assert corrected["registration_id"] != frozen["registration_id"]


def test_required_evidence_and_filtered_candidates(tmp_path):
    repo = rule_repo(tmp_path)
    tool = ProjectRules(project_config(repo), tmp_path / "state.sqlite3")
    facts = {"display_px": 160, "sample_px": 160, "sample_version": "old", "recognizable": False}
    assert tool.register(input_snapshot(facts=facts))["status"] == "needs_evidence"
    facts["sample_version"] = "r1"
    direct = tool.register(input_snapshot(question_key="second", unit_id="second", facts=facts))
    assert direct["status"] == "direct"
    assert direct["recommended_candidate_id"] == "revise"
    assert direct["excluded"]["adopt"] == ["legibility"]
    blocked = tool.register(input_snapshot(question_key="third", unit_id="third", facts=facts,
                                           choices=input_snapshot()["choices"][:1]))
    assert blocked["status"] == "blocked"
    assert blocked["expected_events"] == []
    assert len(tool.pending()) == 3


def test_same_scene_is_bound_per_project_and_pre_cutover_stays_legacy(tmp_path):
    repo = rule_repo(tmp_path)
    config = project_config(repo)
    config["bindings"].append({**config["bindings"][0], "project_id": "q", "ref": "refs/heads/other"})
    git(repo, "switch", "-c", "other")
    (repo / "decisions" / "cover.review.json").write_text('{"scene":"cover.review"}', encoding="utf-8")
    git(repo, "commit", "-am", "other project")
    tool = ProjectRules(config, tmp_path / "state.sqlite3")
    assert tool.register(input_snapshot(project_id="q"))["status"] == "needs_model"
    assert tool.register(input_snapshot())["status"] == "needs_evidence"
    old = tool.register(input_snapshot(question_key="pre-cutover", observed_at=OLD))
    assert old["route"] == "legacy"
    assert old["registration_id"] is None
    assert [entry["operation"] for entry in tool.pending()].count("registration") == 2
    with pytest.raises(RuleError, match="binding"):
        tool.register(input_snapshot(project_id="unknown"))


def observed(kind, **changes):
    common = {
        "kind": kind, "task_id": "task-1", "unit_id": "cover-r1",
        "artifact_version": "r1", "observed_at": "2026-12-01T10:40:00+08:00",
        "revision": 1, "evidence_refs": ["multica:comment:owner"],
    }
    fields = {
        "node": {"node_id": "internal-review-complete"},
        "application": {"effective_candidate_id": "revise", "selection": "recommended",
                        "reason": "Current rendering is illegible."},
        "result": {"goal_id": "internal-cover", "outcome": "pending", "execution_status": "completed",
                   "quality_status": "pending", "result_refs": ["artifact:r1"], "action_ref": "action:1"},
    }
    return {**common, **fields[kind], **changes}


def test_native_observations_are_frozen_and_recover_only_a_unique_match(tmp_path):
    repo = rule_repo(tmp_path)
    tool = ProjectRules(project_config(repo), tmp_path / "state.sqlite3")
    state = tool.register(input_snapshot(facts={
        "display_px": 160, "sample_px": 160, "sample_version": "r1", "recognizable": False,
    }))
    key = state["registration_id"]
    with pytest.raises(RuleError, match="scope"):
        tool.record(key, observed("result", goal_id="whole-episode"))
    assert tool.recover(key, "result", [observed("result", artifact_version="old")])["status"] == "needs_check"
    assert tool.inspect(key)["recovery"]["result"]["matches"] == 0
    assert tool.recover(key, "result", [observed("result"), observed("result", action_ref="action:2")])["status"] == "needs_check"
    assert tool.recover(key, "result", [observed("result")])["status"] == "recorded"
    assert "result" not in tool.inspect(key)["recovery"]
    assert tool.record(key, observed("result"))["duplicate"] is True
    with pytest.raises(RuleError, match="conflict"):
        tool.record(key, observed("result", quality_status="passed"))
    with pytest.raises(RuleError, match="node"):
        tool.record(key, observed("result", revision=2, outcome="met", quality_status="passed"))
    tool.record(key, observed("node"))
    late = tool.record(key, observed(
        "result", revision=2, outcome="met", quality_status="passed",
        observed_at="2026-12-02T11:00:00+08:00",
    ))
    assert late["event_id"] == tool.inspect(key)["expected_event_ids"]["result"]
    tool.record(key, observed("application"))
    assert len(tool.pending()) == 5


def test_manual_selection_before_model_keeps_actual_candidate_without_claiming_adoption(tmp_path):
    repo = rule_repo(tmp_path)
    tool = ProjectRules(project_config(repo), tmp_path / "state.sqlite3")
    state = tool.register(input_snapshot(facts={
        "display_px": 160, "sample_px": 160, "sample_version": "r1", "recognizable": True,
    }))
    key = state["registration_id"]
    with pytest.raises(RuleError, match="settled comparison"):
        tool.record(key, observed("application", selection="other"))
    tool.record(key, observed("application", selection="unknown"))
    assert tool.inspect(key)["application"]["effective_candidate_id"] == "revise"


def test_native_origin_is_validated_before_creating_an_outbox_row(tmp_path):
    from test_v2_ledger import example

    repo = rule_repo(tmp_path)
    config = project_config(repo)
    origin = example()["origin"]
    config["bindings"][0].update(workspace_id=origin["workspace_id"], project_id=origin["project_id"],
                                 multica_instance_id=origin["instance_id"])
    tool = ProjectRules(config, tmp_path / "state.sqlite3")
    raw = input_snapshot(workspace_id=origin["workspace_id"], project_id=origin["project_id"],
                         task_id=origin["issue_id"], origin=origin)
    label = {**raw, "task_id": "CLOU-200", "origin": {**origin, "issue_id": "CLOU-200"}}
    with pytest.raises(ValidationError, match="issue_id"):
        tool.register(label)
    with pytest.raises(ValidationError, match="parent_comment_id"):
        tool.register({**raw, "origin": {**origin, "parent_comment_id": "comment-1"}})
    with pytest.raises(RuleError, match="trusted Multica instance"):
        tool.register({**raw, "origin": {**origin, "instance_id": "another-instance"}})
    assert tool.pending() == []
    state = tool.register(raw)
    assert tool.inspect(state["registration_id"])["frozen"]["origin"] == origin
    generic = tool.register({**raw, "task_id": "CLOU-200", "origin": None,
                             "evidence_refs": ["multica://CLOU-200/comment/legacy-reference"]})
    assert generic["route"] == "v2"
