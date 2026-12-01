"""Exercise the Dot worker with a real Decision MCP and an isolated Multica transport."""

import asyncio
from copy import deepcopy
import json
from uuid import uuid4

from decision_service.dot_poll import PollError, PollState, scan_project
from test_mcp import call
from test_v2_ledger import PROJECT_ID, auth, example
from test_v2_mcp import sample_claim, scoped_call, seed_registration, service


def queue_handoff(client):
    registration = seed_registration(client, node={**example()["node"], "recheck_at": "2026-12-01T09:00:00+08:00"})
    audit = scoped_call(client, "open_v2_audit", {"body": sample_claim(registration["registration_id"])})
    audit_id = audit["audit_id"]

    def advance(current, action, data):
        return scoped_call(client, "advance_v2_audit", {"audit_id": audit_id, "body": {
            "operation_id": action + "-fixture", "expected_revision": current["revision"],
            "action": action, "data": data,
        }})

    audit = advance(audit, "claim", {})
    audit = advance(audit, "conclude", {"status": "upheld", "scope": audit["claim"]["scope"], "reason": "Missing",
                                        "evidence_refs": ["source:fixture"], "needs_improvement": True,
                                        "observed_revision": 1})
    pending = {"handoff_id": str(uuid4()), "thread": registration["origin"],
               "sender": {"kind": "member", "id": "dot-member"}, "target": {"kind": "agent", "id": "maintainer"},
               "action_id": "check-evidence", "action_version": "cover-r1", "body": "Review the frozen r1 evidence.",
               "review_condition": "Next verified evidence"}
    return advance(audit, "handoff_prepare", pending), pending


class Multica:
    def __init__(self, handoff):
        self.handoff = handoff
        self.comments = []
        self.writes = []
        self.replays = []
        self.comment(handoff["thread"]["parent_comment_id"], None, handoff["sender"], "Original parent comment")

    def comment(self, comment_id, parent, actor, content, revision=1):
        self.comments.append({"id": comment_id, "issue_id": self.handoff["thread"]["issue_id"],
                              "parent_id": parent, "author_type": actor["kind"], "author_id": actor["id"],
                              "content": content, "type": "comment", "deleted_at": None, "revision": revision})

    def accept(self, comment_id, actor, *, parent="sent", version=None):
        handoff = self.handoff
        body = {"handoff_id": handoff["handoff_id"], "action": handoff["action_id"],
                "version": version or handoff["action_version"], "next_step": "Collect same-version preview"}
        self.comment(comment_id, parent, actor, "audit-handoff-accepted " + json.dumps(body))

    async def __call__(self, name, args):
        thread_keys = ("instance_id", "workspace_id", "project_id", "issue_id")
        common = {key: self.handoff["thread"][key] for key in thread_keys}
        common["thread_id"] = self.handoff["thread"]["parent_comment_id"]
        assert all(args[key] == value for key, value in common.items())
        if name == "read_issue_thread":
            return {**common, "complete": True, "comments": deepcopy(self.comments)}
        assert name == "reply_issue_thread"
        self.replays.append(deepcopy(args))
        if not self.writes:
            self.writes.append(deepcopy(args))
            mention = f"[@审计接手人](mention://{args['target_type']}/{args['target_id']})"
            marker = f"`audit-handoff:{args['request_id']}:{uuid4()}`"
            self.comment("sent", args["parent_id"], self.handoff["sender"],
                         mention + "\n" + marker + "\n\n" + args["content"])
            self.accept("wrong-author", {"kind": "agent", "id": "other"})
            self.accept("wrong-parent", self.handoff["target"], parent=common["thread_id"])
            self.accept("wrong-version", self.handoff["target"], version="cover-r0")
            raise PollError("mcp_call_unconfirmed")
        assert args == self.writes[0]
        return {**common, "request_id": args["request_id"], "action": name, "status": "confirmed",
                "receipt": {"thread_id": args["thread_id"], "parent_id": args["parent_id"], "comment_id": "sent",
                            "author_type": self.handoff["sender"]["kind"], "author_id": self.handoff["sender"]["id"],
                            "target_type": args["target_type"], "target_id": args["target_id"], "comment_revision": 1}}


def test_worker_recovers_send_and_late_acceptance_after_reopen(tmp_path):
    state_file = tmp_path / "dot.sqlite"
    with service(tmp_path) as client:
        active, handoff = queue_handoff(client)
        listed = seed_registration(client, registration_id="next", origin=None,
                                   subject_ref={"task_id": "other-card", "unit_id": "other-unit",
                                                "unit_id_source": "adapter"})
        unclaimed = scoped_call(client, "open_v2_audit", {"body": sample_claim(listed["registration_id"],
                                                                             operation_id="open-next")})
        multica = Multica(handoff)
        tool_calls = []
        lost_claim = False

        async def decision(name, args):
            nonlocal lost_claim
            tool_calls.append((name, deepcopy(args)))
            body, failed = call(client, name, args, auth=auth("dot"))
            if failed:
                raise PollError(body["error"]["code"])
            if (name == "advance_v2_audit" and args["audit_id"] == unclaimed["audit_id"]
                    and args["body"]["action"] == "claim" and not lost_claim):
                lost_claim = True
                raise PollError("mcp_call_unconfirmed")
            return body

        def sweep(run_id):
            return asyncio.run(scan_project(decision, multica, PollState(state_file, "dot"), PROJECT_ID, run_id, 1,
                                            native_sender=handoff["sender"]))

        first = sweep("one")
        assert first["new"] == [unclaimed["audit_id"]]
        assert first["in_progress"] == [active["audit_id"]]
        assert first["due_feedback"][0]["registration_id"] == active["registration_id"]
        assert first["work"][0]["status"] == "delivery_pending"
        assert first["work"][1]["status"] == "needs_judgment" and lost_claim
        assert any(name == "list_v2_audits" and args.get("cursor") for name, args in tool_calls)
        assert first["poll"]["multica_pending"] == 1

        second = sweep("two")
        assert second["work"][0]["status"] == "ack_pending"
        audit = scoped_call(client, "get_v2_audit", {"audit_id": active["audit_id"]})
        assert audit["handoffs"][0]["status"] == "delivered"

        multica.accept("valid", handoff["target"])
        third = sweep("three")
        assert third["work"][0]["acknowledgement"]["comment_id"] == "valid"
        assert third["poll"]["multica_pending"] == 0
        last = sweep("four")
        assert last["work"][0]["acknowledgement"]["comment_id"] == "valid"
        assert sweep("four")["already_finished"]
        assert len(multica.writes) == 1 and len(multica.replays) == 2
        audit = scoped_call(client, "get_v2_audit", {"audit_id": active["audit_id"]})
        assert [event["action"] for event in audit["events"]].count("handoff_ack") == 1
        assert audit["handoffs"][0]["acknowledgement"]["receipt"]["author"] == handoff["target"]


def test_worker_reports_partial_pages_and_retries_original_unsynced_report(tmp_path):
    state_path = tmp_path / "dot.sqlite"
    with service(tmp_path) as client:
        for key in ("a", "b"):
            row = seed_registration(client, registration_id=key, origin=None,
                                    subject_ref={"task_id": key, "unit_id": key, "unit_id_source": "adapter"})
            scoped_call(client, "open_v2_audit", {"body": sample_claim(row["registration_id"],
                                                                      operation_id="open-" + key)})

        interrupt = True

        async def decision(name, args):
            if interrupt and (
                (name == "list_v2_audits" and "cursor" in args) or name == "record_v2_poll"
            ):
                raise PollError("mcp_call_unconfirmed")
            body, failed = call(client, name, args, auth=auth("dot"))
            if failed:
                raise PollError(body["error"]["code"])
            return body

        first = asyncio.run(scan_project(decision, None, PollState(state_path, "dot"), PROJECT_ID, "first", 1))
        assert first["poll"]["audit_list_complete"] is False and first["poll"]["registration_list_complete"] is True
        assert not first["new"] and not first["work"] and first["last_complete_at"] is None
        assert first["unconfirmed_poll_reports"] == ["first"]
        assert PollState(state_path, "dot").pending_reports(PROJECT_ID) == [first["poll"]]

        interrupt = False
        second = asyncio.run(scan_project(decision, None, PollState(state_path, "dot"), PROJECT_ID, "second", 1))
        assert len(second["new"]) == 2 and not second["unconfirmed_poll_reports"]
        assert second["last_complete_at"]
        ledger = client.get(f"/v2/projects/{PROJECT_ID}/polls", headers=auth("reader")).raise_for_status().json()
        assert ledger["last_complete"]["run_id"] == "second"


def test_due_evidence_scan_recovers_pages_and_reuses_one_audit_after_lost_reply(tmp_path):
    state_path = tmp_path / "dot.sqlite"
    original = example()
    origin = original["origin"]
    artifact_version = original["artifact_version"]
    node_id = original["node"]["node_id"]
    author = {"kind": "agent", "id": str(uuid4())}
    comment_ids = {kind: str(uuid4()) for kind in ("node", "application", "result", "plain")}
    event_ids = {event["kind"]: event["event_id"] for event in original["expected_events"]}
    reached_at = original["registered_at"]
    multica = Multica({"thread": origin, "sender": author})

    def reference(kind):
        return f"multica:{origin['issue_id']}#comment-{comment_ids[kind]}@1"

    for kind in ("node", "application", "result"):
        marker = {"registration_id": original["registration_id"], "kind": kind, "node_id": node_id,
                  "artifact_version": "older-version" if kind == "result" else artifact_version,
                  "event_id": event_ids.get(kind)}
        multica.comment(comment_ids[kind], origin["parent_comment_id"], author,
                        "decision-feedback-evidence " + json.dumps(marker))
    multica.comment(comment_ids["plain"], origin["parent_comment_id"], author, "Original prose evidence.")
    plain_ref = "multica:comment:" + comment_ids["plain"]

    with service(tmp_path) as client:
        record = seed_registration(
            client, assignee="agent:" + author["id"], evidence_refs=[plain_ref],
            candidates=[{"candidate_id": "adopt", "description": "Proceed", "eligible": True, "reason": None}],
            missing_evidence=[], decision={"path": "service", "selected_candidate_id": None,
                                           "decision_id": None, "request_id": None},
            node={**original["node"], "reached_at": reached_at, "evidence_refs": [reference("node")]},
            application={"event_id": event_ids["application"], "revision": 1, "observed_at": reached_at,
                         "artifact_version": artifact_version, "selection": "unknown",
                         "effective_candidate_id": None, "evidence_refs": [reference("application")]},
            result={"event_id": event_ids["result"], "revision": 1, "observed_at": reached_at,
                    "artifact_version": artifact_version, "goal_id": original["goal"]["goal_id"],
                    "outcome": "pending", "evidence_refs": [reference("result")]},
        )
        no_origin = seed_registration(
            client, registration_id="unbound", origin=None,
            subject_ref={"task_id": "other-card", "unit_id": "other-unit", "unit_id_source": "adapter"},
            node={**original["node"], "reached_at": reached_at, "evidence_refs": [reference("node")]},
        )
        outbound_audits, native_reads = [], []
        interrupt_page, interrupt_native, lose_audit_reply = True, True, True

        async def decision(name, args):
            nonlocal lose_audit_reply
            if interrupt_page and name == "list_v2_registrations" and args.get("cursor"):
                raise PollError("mcp_call_unconfirmed")
            body, failed = call(client, name, args, auth=auth("dot"))
            if failed:
                raise PollError(body["error"]["code"])
            if name == "open_v2_audit":
                outbound_audits.append(deepcopy(args))
                if lose_audit_reply:
                    lose_audit_reply = False
                    raise PollError("mcp_call_unconfirmed")
            return body

        async def native(name, args):
            native_reads.append((name, deepcopy(args)))
            if interrupt_native:
                raise PollError("incomplete_thread")
            return await multica(name, args)

        def sweep(run_id):
            return asyncio.run(scan_project(decision, native, PollState(state_path, "dot"), PROJECT_ID, run_id, 1))

        first = sweep("first")
        assert not first["poll"]["registration_list_complete"]
        assert not first["due_feedback"] and not native_reads and not outbound_audits
        interrupt_page = False
        offline = sweep("offline")
        due = {row["registration_id"]: row for row in offline["due_feedback"]}
        assert due[record["registration_id"]]["evidence_problem"] == "incomplete_thread"
        assert due[no_origin["registration_id"]]["evidence_problem"] == "original_thread_not_registered"
        stable_id = due[record["registration_id"]]["events"][0]["follow_up_id"]
        assert not outbound_audits

        interrupt_native = False
        recovered = sweep("recovered")
        check = recovered["due_feedback"][0]
        items = {event["kind"]: event for event in check["events"]}
        assert check["original_evidence"]["registration"][0]["status"] == "located_semantics_unconfirmed"
        assert check["original_evidence"]["application"][0]["status"] == "structured_match"
        assert check["original_evidence"]["result"][0]["status"] == "located_semantics_unconfirmed"
        assert items["application"]["follow_up_id"] == stable_id
        assert items["application"]["missing"] == [] and items["application"]["status"] == "needs_judgment"
        assert items["result"]["missing"] == ["result"] and "audit_id" not in items["result"]
        audit_id = items["application"]["audit_id"]
        assert outbound_audits[0]["body"]["operation_id"] == stable_id
        assert len(outbound_audits) == 1 and not lose_audit_reply
        assert recovered["due_feedback"][1]["evidence_problem"] == "original_thread_not_registered"

        again = sweep("again")
        assert again["due_feedback"][0]["events"][0]["audit_id"] == audit_id
        assert len(outbound_audits) == 1
        assert {name for name, _ in native_reads} == {"read_issue_thread"}
        assert not multica.writes
