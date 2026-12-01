"""Verify project-owned retest links follow the published, frozen assessment."""
import json

import httpx
import pytest

from decision_service.project_rules import ProjectRules, RuleError
from test_project_rules import git, input_snapshot, observed, project_config, rule_repo
from test_project_rules_integration import AUTH, service


MISSING_SAMPLE = {"audit_id": "audit-missing-image", "missing_required": "same-version",
                  "evidence_refs": ["multica:comment:approved-retest-rule"]}
OBSERVED_FAILURE = {"audit_id": "audit-illegible-image",
                    "when": {"field": "recognizable", "equals": False}}


def publish(repo, retests):
    rule = repo / "decisions" / "cover.review.json"
    body = json.loads(rule.read_text(encoding="utf-8"))
    rule.write_text(json.dumps({**body, "retests": retests}), encoding="utf-8")
    git(repo, "commit", "-am", "publish retest links")
    return git(repo, "rev-parse", "HEAD")


def links_of(record):
    return {link["audit_id"]: link for link in record.get("retest_links", [])}


def test_cold_start_preview_published_commit_and_frozen_replay(tmp_path):
    repo = rule_repo(tmp_path)
    previous_commit = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-c", "draft")
    new_commit = publish(repo, [MISSING_SAMPLE])
    tool = ProjectRules(project_config(repo), tmp_path / "site.sqlite3")
    old = input_snapshot()
    preview = tool.preview(old, "refs/heads/draft")
    assert links_of(preview["baseline"]) == {}
    assert links_of(preview["draft"])["audit-missing-image"]["triggered"] is True
    frozen = tool.register(old)
    assert frozen["commit"] == previous_commit and links_of(frozen) == {}
    git(repo, "branch", "-f", "main", "draft")
    reopened = ProjectRules(project_config(repo), tmp_path / "site.sqlite3")
    assert reopened.register(old) == frozen
    new_unit = input_snapshot(task_id="task-2", unit_id="cover-2", native_ref="multica:issue:task-2",
                              evidence_refs=["multica:comment:no-preview-on-current-candidate"])
    first_match = reopened.register(new_unit)
    assert first_match["commit"] == new_commit and first_match["status"] == "needs_evidence"
    link = links_of(first_match)["audit-missing-image"]
    assert link["triggered"] is True
    assert set(link["evidence_refs"]) == {new_unit["native_ref"], new_unit["evidence_refs"][0],
                                         MISSING_SAMPLE["evidence_refs"][0]}
    assert links_of(reopened.inspect(first_match["registration_id"])) == links_of(first_match)

    removed = publish(repo, [])
    git(repo, "branch", "-f", "main", "draft")
    resumed = ProjectRules(project_config(repo), tmp_path / "site.sqlite3")
    assert resumed.register(new_unit) == first_match
    latest = resumed.register(input_snapshot(task_id="task-3", unit_id="cover-3"))
    assert latest["commit"] == removed and links_of(latest) == {}
    assert len(resumed.pending()) == 3


def test_same_unit_supplement_and_loaded_other_sample_reach_registration_projection(tmp_path):
    repo = rule_repo(tmp_path)
    publish(repo, [MISSING_SAMPLE, OBSERVED_FAILURE])
    tool = ProjectRules(project_config(repo), tmp_path / "site.sqlite3")
    initial = tool.register(input_snapshot(evidence_refs=["multica:comment:missing-sample"]))
    supplement = tool.register(input_snapshot(
        question_key="after-sample", prior_registration_id=initial["registration_id"],
        observed_at="2026-12-01T10:40:00+08:00",
        facts={"display_px": 160, "sample_px": 160, "sample_version": "r1", "recognizable": False},
        evidence_refs=["multica:comment:same-version-preview-failed"],
    ))
    independent = tool.register(input_snapshot(
        task_id="task-2", unit_id="cover-2", native_ref="multica:issue:task-2",
        facts={"display_px": 160, "sample_px": 160, "sample_version": "r1", "recognizable": True},
        choices=input_snapshot()["choices"][:1],
    ))
    assert supplement["status"] == independent["status"] == "direct"
    assert links_of(initial)["audit-missing-image"]["triggered"] is True
    assert links_of(supplement)["audit-missing-image"]["triggered"] is False
    assert links_of(supplement)["audit-illegible-image"]["triggered"] is True
    assert not any(link["triggered"] for link in links_of(independent).values())

    def no_model(*args):
        pytest.fail("registered rule paths must not call the model")

    with service(tmp_path, no_model) as url, httpx.Client(base_url=url, headers=AUTH) as client:
        assert tool.flush(client)["pending"] == []
        publish(repo, [])
        restarted = ProjectRules(project_config(repo), tmp_path / "site.sqlite3")
        restarted.record(supplement["registration_id"], observed("application"))
        assert restarted.flush(client)["pending"] == []
        projected = client.get("/v2/projects/p/registrations").json()["items"]
        rows = {row["registration_id"]: row for row in projected}
        assert links_of(rows[initial["registration_id"]]) == links_of(initial)
        after = rows[supplement["registration_id"]]
        assert after["revision"] == 2
        assert links_of(after) == links_of(supplement)
        assert after["previous_registration_id"] == initial["registration_id"]
        assert rows[initial["registration_id"]]["subject_ref"] == after["subject_ref"]


def test_compatible_explicit_links_merge_and_conflicts_leave_no_registration(tmp_path):
    repo = rule_repo(tmp_path)
    publish(repo, [MISSING_SAMPLE])
    tool = ProjectRules(project_config(repo), tmp_path / "site.sqlite3")
    with pytest.raises(RuleError, match="retest link conflicts"):
        tool.register(input_snapshot(retest_links=[{
            "audit_id": "audit-missing-image", "triggered": False, "evidence_refs": [],
        }]))
    assert tool.pending() == []
    state = tool.register(input_snapshot(retest_links=[
        {"audit_id": "audit-missing-image", "triggered": True, "evidence_refs": ["multica:comment:lead-detail"]},
        {"audit_id": "audit-legacy-manual", "triggered": False, "evidence_refs": []},
    ]))
    links = links_of(state)
    assert set(links) == {"audit-missing-image", "audit-legacy-manual"}
    assert "multica:comment:lead-detail" in links["audit-missing-image"]["evidence_refs"]
    assert links["audit-legacy-manual"]["evidence_refs"] == []
