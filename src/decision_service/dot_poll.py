"""Run one scheduled Dot audit sweep with the two authorized MCP connections."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .storage import canonical


class PollError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class PollState:
    """Keep interrupted scans, pending reports and external send claims across runs."""

    def __init__(self, path, caller_scope):
        self.path = path
        self.caller_scope = caller_scope
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS poll_runs (
                    caller TEXT NOT NULL, project_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    body TEXT NOT NULL, reported INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (caller, project_id, run_id)
                );
                CREATE TABLE IF NOT EXISTS native_send_claims (
                    caller TEXT NOT NULL, project_id TEXT NOT NULL, handoff_id TEXT NOT NULL,
                    digest TEXT NOT NULL, PRIMARY KEY (caller, project_id, handoff_id)
                );
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    def begin(self, project_id, run_id, now):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT body FROM poll_runs WHERE caller=? AND project_id=? AND run_id=?",
                                  (self.caller_scope, project_id, run_id)).fetchone()
            rows = db.execute("""
                SELECT run_id, body FROM poll_runs WHERE caller=? AND project_id=? AND reported=0
            """, (self.caller_scope, project_id)).fetchall()
            for old_id, raw in rows:
                if old_id == run_id:
                    continue
                body = json.loads(raw)
                if body.get("finished_at") is None:
                    body.update(finished_at=now, problem="interrupted")
                    db.execute("UPDATE poll_runs SET body=? WHERE caller=? AND project_id=? AND run_id=?",
                               (canonical(body), self.caller_scope, project_id, old_id))
            prior = json.loads(existing[0]) if existing else None
            if prior and prior.get("finished_at"):
                return prior
            report = {"run_id": run_id, "started_at": now, "audit_list_complete": False,
                      "registration_list_complete": False}
            if prior:
                report["started_at"] = prior["started_at"]
            db.execute("""
                INSERT INTO poll_runs(caller,project_id,run_id,body) VALUES (?,?,?,?)
                ON CONFLICT(caller,project_id,run_id) DO UPDATE SET body=excluded.body
            """, (self.caller_scope, project_id, run_id, canonical(report)))
        return report

    def save(self, project_id, report):
        with self.connect() as db:
            db.execute("UPDATE poll_runs SET body=? WHERE caller=? AND project_id=? AND run_id=?",
                       (canonical(report), self.caller_scope, project_id, report["run_id"]))

    def pending_reports(self, project_id):
        with self.connect() as db:
            rows = db.execute("SELECT body FROM poll_runs WHERE caller=? AND project_id=? AND reported=0 ORDER BY rowid",
                              (self.caller_scope, project_id)).fetchall()
        return [body for row in rows if (body := json.loads(row[0])).get("finished_at")]

    def confirm_report(self, project_id, run_id):
        with self.connect() as db:
            db.execute("UPDATE poll_runs SET reported=1 WHERE caller=? AND project_id=? AND run_id=?",
                       (self.caller_scope, project_id, run_id))

    def last_complete(self, project_id):
        with self.connect() as db:
            row = db.execute("""
                SELECT json_extract(body, '$.finished_at') FROM poll_runs WHERE caller=? AND project_id=?
                    AND json_extract(body, '$.audit_list_complete') = 1
                    AND json_extract(body, '$.registration_list_complete') = 1
                    AND json_extract(body, '$.finished_at') IS NOT NULL
                ORDER BY rowid DESC LIMIT 1
            """, (self.caller_scope, project_id)).fetchone()
        return row[0] if row else None

    def bind_native_send(self, project_id, handoff_id, arguments):
        scope = self.caller_scope, project_id, handoff_id
        digest = sha256(canonical(arguments).encode()).hexdigest()
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO native_send_claims VALUES (?,?,?,?)", (*scope, digest))
            original = db.execute("""
                SELECT digest FROM native_send_claims WHERE caller=? AND project_id=? AND handoff_id=?
            """, scope).fetchone()[0]
            if original != digest:
                raise PollError("native_send_input_conflict")


async def pages(call, name, arguments, *, item_key="items"):
    """Collect a complete scan. An unknown page never becomes an empty success."""
    cursor = None
    seen = set()
    items = []
    while True:
        result = await call(name, {**arguments, **({"cursor": cursor} if cursor else {})})
        if (not isinstance(result.get(item_key), list) or "next_cursor" not in result
                or not all(isinstance(item, dict) for item in result[item_key])):
            raise PollError("invalid_page")
        items.extend(result[item_key])
        cursor = result["next_cursor"]
        if cursor is None:
            return items
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise PollError("invalid_cursor")
        seen.add(cursor)


def operation_id(audit_id, action, key):
    return "dot-" + sha256(canonical([audit_id, action, key]).encode()).hexdigest()


async def advance_audit(call, project_id, audit, action, data, key):
    audit_id = audit["audit_id"]
    operation = operation_id(audit_id, action, key)
    arguments = {"project_id": project_id, "audit_id": audit_id}
    body = {"operation_id": operation, "expected_revision": audit["revision"], "action": action, "data": data}
    if any(item["operation_id"] == operation for item in audit["events"]):
        return audit
    try:
        await call("advance_v2_audit", {**arguments, "body": body})
    except PollError:
        # A lost acknowledgement may follow a commit. Re-read the exact
        # operation in native audit history before any later action.
        current = await call("get_v2_audit", arguments)
        if not any(item["operation_id"] == operation for item in current["events"]):
            raise
        return current
    current = await call("get_v2_audit", arguments)
    if not any(item["operation_id"] == operation for item in current["events"]):
        raise PollError("audit_operation_unconfirmed")
    return current


def thread_arguments(thread):
    return {"instance_id": thread["instance_id"], "workspace_id": thread["workspace_id"],
            "project_id": thread["project_id"], "issue_id": thread["issue_id"],
            "thread_id": thread["parent_comment_id"]}


async def thread_comments(multica, arguments):
    page = await multica("read_issue_thread", arguments)
    if (page.get("complete") is not True or any(page.get(key) != value for key, value in arguments.items())
            or not isinstance(page.get("comments"), list)
            or any(not isinstance(item, dict) or item.get("issue_id") != arguments["issue_id"]
                   for item in page["comments"])):
        raise PollError("incomplete_thread")
    anchors = [item for item in page["comments"] if item.get("id") == arguments["thread_id"]
               and item.get("type") == "comment" and item.get("deleted_at") is None]
    if len(anchors) != 1:
        raise PollError("incomplete_thread")
    return page["comments"]


def original_comment(item, actor, parent_id):
    return (item.get("type") == "comment" and item.get("deleted_at") is None
            and item.get("parent_id") == parent_id and item.get("author_type") == actor["kind"]
            and item.get("author_id") == actor["id"] and isinstance(item.get("content"), str))


def comment_reference(handoff, comment):
    thread = handoff["thread"]
    return {"thread": thread, "comment_id": comment["id"], "parent_comment_id": comment["parent_id"],
            "author": {"kind": comment["author_type"], "id": comment["author_id"]},
            "source_ref": f"multica:{thread['issue_id']}#comment-{comment['id']}@{comment['revision']}"}


def matching_delivery(comments, handoff, known_id):
    marker = f"`audit-handoff:{handoff['handoff_id']}:"
    target = f"[@审计接手人](mention://{handoff['target']['kind']}/{handoff['target']['id']})"
    candidates = []
    for item in comments:
        if not original_comment(item, handoff["sender"], handoff["thread"]["parent_comment_id"]):
            continue
        header, separator, body = item["content"].partition("\n\n")
        mention, _, tag = header.partition("\n")
        if (separator and mention == target and body == handoff["body"]
                and tag.startswith(marker) and tag.endswith("`")):
            try:
                UUID(tag[len(marker):-1])
            except ValueError:
                continue
            candidates.append(item)
    if len(candidates) != 1 or candidates[0]["id"] != known_id:
        raise PollError("delivery_evidence_unconfirmed")
    return candidates[0]


def acknowledgement(comments, handoff, delivered_id):
    matches = []
    prefix = "audit-handoff-accepted "
    for item in comments:
        if not original_comment(item, handoff["target"], delivered_id):
            continue
        first_line = item["content"].partition("\n")[0]
        if not first_line.startswith(prefix):
            continue
        try:
            receipt = json.loads(first_line[len(prefix):])
        except ValueError:
            continue
        if (not isinstance(receipt, dict) or set(receipt) != {"handoff_id", "action", "version", "next_step"}
                or (receipt["handoff_id"], receipt["action"], receipt["version"])
                != (handoff["handoff_id"], handoff["action_id"], handoff["action_version"])
                or not isinstance(receipt["next_step"], str) or not receipt["next_step"].strip()):
            continue
        matches.append((item, receipt["next_step"].strip()))
    if len({next_step for _, next_step in matches}) > 1:
        raise PollError("conflicting_acknowledgements")
    return matches[0] if matches else None


async def follow_handoff(decision, multica, state, project_id, audit, native_sender):
    audit_id = audit["audit_id"]
    handoff_id = audit["active_handoff_id"]
    status = {"audit_id": audit_id, "revision": audit["revision"], "audit_status": audit["status"]}
    if handoff_id is None:
        return {**status, "status": "needs_judgment"}
    handoff = next(item for item in audit["handoffs"] if item["handoff_id"] == handoff_id)
    thread = handoff["thread"]
    arguments = thread_arguments(thread)
    binding = {key: handoff[key] for key in ("handoff_id", "action_id", "action_version")}
    stage = ("delivery_pending" if handoff["delivery"] is None else
             "reply_pending" if handoff["acknowledgement"] else "ack_pending")
    try:
        if arguments["project_id"] != project_id or multica is None:
            raise PollError("multica_scope_unavailable")
        comments = await thread_comments(multica, arguments)
        if handoff["acknowledgement"]:
            sent_id = handoff["delivery"]["comment_id"]
            ack_id = handoff["acknowledgement"]["receipt"]["comment_id"]
            parents = (thread["parent_comment_id"], sent_id, ack_id)
            replies = [comment_reference(handoff, item) for item in comments
                       if item["id"] != ack_id and any(
                           original_comment(item, handoff["target"], parent) for parent in parents
                       )]
            return {**status, "status": "needs_judgment", "handoff_id": handoff_id,
                    "acknowledgement": handoff["acknowledgement"]["receipt"], "maintainer_replies": replies}
        if handoff["delivery"] is None:
            if handoff["sender"] != native_sender:
                raise PollError("native_sender_mismatch")
            try:
                if str(UUID(handoff_id)) != handoff_id:
                    raise ValueError
            except ValueError:
                raise PollError("invalid_native_handoff_id") from None
            write_arguments = {**arguments, "parent_id": thread["parent_comment_id"], "request_id": handoff_id,
                               "target_type": handoff["target"]["kind"], "target_id": handoff["target"]["id"],
                               "content": handoff["body"]}
            current = await decision("get_v2_audit", {"project_id": project_id, "audit_id": audit_id})
            if (current["revision"] != audit["revision"] or current["assigned_to"] != state.caller_scope
                    or current["active_handoff_id"] != handoff_id):
                raise PollError("audit_changed_before_delivery")
            state.bind_native_send(project_id, handoff_id, write_arguments)
            # The gateway owns the original write claim and idempotency key.
            # Calling with the same request only reconciles an unknown gateway write.
            response = await multica("reply_issue_thread", write_arguments)
            receipt = response.get("receipt")
            if (response.get("status") != "confirmed" or response.get("request_id") != handoff_id
                    or response.get("action") != "reply_issue_thread"
                    or any(response.get(key) != value for key, value in arguments.items() if key != "thread_id")
                    or not isinstance(receipt, dict)
                    or any(receipt.get(key) != write_arguments[key]
                           for key in ("thread_id", "parent_id", "target_type", "target_id"))
                    or receipt.get("author_type") != handoff["sender"]["kind"]
                    or receipt.get("author_id") != handoff["sender"]["id"]):
                raise PollError("gateway_delivery_unconfirmed")
            comments = await thread_comments(multica, arguments)
            sent = matching_delivery(comments, handoff, receipt.get("comment_id"))
            if sent.get("revision") != receipt.get("comment_revision"):
                raise PollError("delivery_revision_changed")
            audit = await advance_audit(decision, project_id, audit, "handoff_sent",
                                        {**binding, "receipt": comment_reference(handoff, sent)},
                                        [handoff_id, sent["id"], sent["revision"]])
            if audit["active_handoff_id"] != handoff_id or audit["assigned_to"] != state.caller_scope:
                raise PollError("audit_changed_after_delivery")
        else:
            sent = matching_delivery(comments, handoff, handoff["delivery"]["comment_id"])
        stage = "ack_pending"
        accepted = acknowledgement(comments, handoff, sent["id"])
        if accepted is None:
            return {**status, "revision": audit["revision"], "status": stage, "handoff_id": handoff_id,
                    "owner": handoff["target"], "review_condition": handoff["review_condition"]}
        comment, next_step = accepted
        audit = await advance_audit(decision, project_id, audit, "handoff_ack",
                                    {**binding, "receipt": comment_reference(handoff, comment), "next_step": next_step,
                                     "review_condition": handoff["review_condition"]},
                                    [handoff_id, comment["id"], comment["revision"]])
        return {**status, "revision": audit["revision"], "audit_status": audit["status"],
                "status": "needs_judgment", "handoff_id": handoff_id,
                "acknowledgement": comment_reference(handoff, comment), "next_step": next_step}
    except PollError as error:
        reason = error.code
        try:
            if stage != "reply_pending" and reason not in {"audit_changed_before_delivery", "audit_changed_after_delivery"}:
                audit = await advance_audit(decision, project_id, audit, "handoff_pending",
                                            {"handoff_id": handoff_id, "owner": audit["assigned_to"], "reason": reason,
                                             "review_condition": handoff["review_condition"]}, [handoff_id, reason])
        except PollError:
            # Do not replace the known original reference with a guessed receipt.
            pass
        return {**status, "revision": audit["revision"], "status": stage, "reason": reason, "handoff_id": handoff_id}


def native_evidence_ref(ref, issue_id, *, instance_id=None):
    """Parse registered comment links as identifiers. Never follow their URLs."""
    prefixes = ("multica:comment:", f"multica:{issue_id}#comment-", f"multica:issue:{issue_id}#comment-")
    if instance_id is not None:
        prefixes += (f"multica:{instance_id}:{issue_id}:comment:",)
    value = next((ref[len(prefix):] for prefix in prefixes if ref.startswith(prefix)), None)
    if value is None:
        try:
            url = urlsplit(ref)
        except ValueError:
            return None
        if (url.scheme in {"http", "https"} and url.path.rstrip("/").endswith(f"/issues/{issue_id}")
                and url.fragment.startswith("comment-")):
            value = url.fragment[len("comment-"):]
    if value is None:
        return None
    comment_id, separator, revision = value.partition("@")
    try:
        if str(UUID(comment_id)) != comment_id or separator and (
            not revision.isascii() or not revision.isdecimal() or len(revision) > 19 or int(revision) < 1
        ):
            return None
    except ValueError:
        return None
    return comment_id, int(revision) if separator else None


def in_thread(comment_id, comments, anchor):
    visited = set()
    while comment_id in comments and comment_id not in visited and comment_id != anchor:
        visited.add(comment_id)
        comment_id = comments[comment_id]["parent_id"]
    return comment_id == anchor


def registration_evidence(registration, comments):
    origin = registration["origin"]
    by_id = {row["id"]: row for row in comments}
    if len(by_id) != len(comments):
        raise PollError("duplicate_comment_in_thread")
    author_type, _, author_id = registration["assignee"].partition(":")
    can_match_author = author_type in {"agent", "member"} and bool(author_id)
    expected = {event["kind"]: event["event_id"] for event in registration["expected_events"]}
    sections = {key: [] for key in ("registration", "node", "application", "result")}
    for kind in sections:
        section = registration if kind == "registration" else registration.get(kind)
        if section is None or (kind in {"application", "result"} and (
                section["event_id"] != expected.get(kind)
                or section["artifact_version"] != registration["artifact_version"])):
            continue
        for ref in section["evidence_refs"]:
            parsed = native_evidence_ref(ref, origin["issue_id"])
            if parsed is None:
                continue
            comment_id, revision = parsed
            row = by_id.get(comment_id)
            if (not row or row["type"] != "comment" or row.get("deleted_at") is not None
                    or row["author_type"] not in {"agent", "member"} or not row["author_id"]):
                continue
            # The gateway verifies the complete root tree. The registration can
            # point at a narrower subtree, so also check that anchor's lineage.
            if not in_thread(comment_id, by_id, origin["parent_comment_id"]):
                continue
            source = comment_reference({"thread": origin}, row)
            expected_marker = {"registration_id": registration["registration_id"], "kind": kind,
                               "node_id": registration["node"]["node_id"],
                               "artifact_version": registration["artifact_version"],
                               "event_id": expected.get(kind)}
            marker = None
            first_line = row["content"].partition("\n")[0]
            prefix = "decision-feedback-evidence "
            if first_line.startswith(prefix):
                try:
                    marker = json.loads(first_line[len(prefix):])
                except ValueError:
                    pass
            author_matches = (row["author_type"], row["author_id"]) == (author_type, author_id)
            sections[kind].append({
                **source, "registered_ref": ref,
                "author_matches_registration": author_matches if can_match_author else None,
                "registered_revision_matches": row["revision"] == revision if revision is not None else None,
                "status": ("structured_match" if kind != "registration" and can_match_author and author_matches
                           and row["revision"] == revision and marker == expected_marker
                           else "located_semantics_unconfirmed"),
            })
    return sections


async def due_audit(decision, project_id, registration, event, evidence, follow_up):
    registration_id = registration["registration_id"]
    query = {"project_id": project_id, "registration_id": registration_id}

    async def equivalent():
        audits = await pages(decision, "list_v2_audits", query)
        matches = [row for row in audits if row.get("project_id") == project_id
                   and row.get("registration_id") == registration_id and row.get("claim", {}).get("scope") == follow_up]
        if len(matches) > 1:
            raise PollError("due_audit_ambiguous")
        return matches[0] if matches else None

    prior = await equivalent()
    if prior or not evidence:
        return prior
    current = await decision("get_v2_registration", query)
    if (current["project_id"] != project_id or current["registration_id"] != registration_id
            or current["revision"] != registration["revision"]
            or {**event, "due": True} not in current["outstanding_events"]):
        raise PollError("feedback_due_state_changed")
    body = {
        "operation_id": follow_up, "registration_id": registration_id, "seen_revision": registration["revision"],
        "source": "sample",
        "claim": {"step": "feedback_" + event["kind"], "scope": follow_up,
                  "statement": "Review the overdue feedback against the original execution evidence.",
                  "evidence_refs": sorted({ref["source_ref"] for ref in evidence})},
        "reason": "The original thread matches the registered evidence and the receipt is still outstanding.",
    }
    try:
        opened = await decision("open_v2_audit", {"project_id": project_id, "body": body})
    except PollError:
        prior = await equivalent()
        if prior is None:
            raise
        return prior
    confirmed = await decision("get_v2_audit", {"project_id": project_id, "audit_id": opened["audit_id"]})
    if (confirmed["project_id"] != project_id or confirmed["registration_id"] != registration_id
            or confirmed["claim"]["scope"] != follow_up):
        raise PollError("due_audit_unconfirmed")
    return confirmed


async def reconcile_due_feedback(decision, multica, project_id, registration, events):
    result = {"registration_id": registration["registration_id"], "revision": registration["revision"],
              "assignee": registration["assignee"], "node": registration["node"], "events": []}
    origin = registration.get("origin")
    evidence = {}
    problem = None
    if not origin or origin["project_id"] != project_id:
        problem = "original_thread_not_registered"
    elif multica is None:
        problem = "multica_scope_unavailable"
    else:
        try:
            evidence = registration_evidence(registration, await thread_comments(multica, thread_arguments(origin)))
        except (PollError, KeyError, TypeError, AttributeError) as error:
            problem = error.code if isinstance(error, PollError) else "invalid_evidence_readback"
    result["original_evidence"] = evidence
    if problem:
        result["evidence_problem"] = problem
    for event in events:
        kind = event["kind"]
        follow_up = operation_id(result["registration_id"], "due-feedback", [project_id, kind, event["event_id"]])
        matched = {section: [ref for ref in evidence.get(section, []) if ref["status"] == "structured_match"]
                   for section in ("node", kind)}
        missing = [section for section, refs in matched.items() if not refs]
        item = {**event, "follow_up_id": follow_up, "owner": result["assignee"],
                "review_condition": result["node"]["recheck_condition"], "missing": missing,
                "status": "needs_evidence" if missing else "needs_judgment"}
        try:
            if origin and origin["project_id"] == project_id:
                sources = [] if missing or problem else matched["node"] + matched[kind]
                audit = await due_audit(decision, project_id, registration, event, sources, follow_up)
                if audit:
                    item.update(audit_id=audit["audit_id"], audit_status=audit["status"])
        except (PollError, KeyError, TypeError) as error:
            item["audit_problem"] = error.code if isinstance(error, PollError) else "invalid_due_audit"
        result["events"].append(item)
    return result


def native_time(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError("Native event time lacks an offset")
    return instant


def outcome_marker(comment):
    content = comment["content"].strip()
    if content.startswith("/note\n"):
        content = content[len("/note\n"):].lstrip()
    marker = "FANREN-ADR005\n"
    payload = content[len(marker):] if content.startswith(marker) else content.rpartition("\n" + marker)[2]
    try:
        fields = json.loads(payload)
    except ValueError:
        return None
    return fields if isinstance(fields, dict) else None


def immutable_outcome_comment(comment):
    created = native_time(comment["created_at"])
    return (comment["type"] == "comment" and comment.get("deleted_at") is None
            and comment["author_type"] == "agent" and comment["revision"] == 1
            and native_time(comment["updated_at"]) == created)


def original_outcome_event(refs, comments, origin, *, kind, author, unit_id, version):
    matching = {}
    for ref in refs:
        parsed = native_evidence_ref(ref, origin["issue_id"], instance_id=origin["instance_id"])
        if parsed is None:
            continue
        comment_id, revision = parsed
        comment = comments.get(comment_id)
        if not comment or comment["author_id"] != author or not immutable_outcome_comment(comment):
            continue
        if revision is not None and revision != comment["revision"]:
            continue
        marker = outcome_marker(comment)
        if marker and (marker.get("kind"), marker.get("unit_id"), marker.get("artifact_version")) == (
            kind, unit_id, version
        ):
            matching[comment_id] = (comment, marker)
    if len(matching) != 1:
        raise PollError(f"original_outcome_{kind}_unconfirmed")
    return next(iter(matching.values()))


async def reconcile_due_outcome(decision, multica, project_id, registration):
    target = registration["due_outcome"]
    registration_id = registration["registration_id"]
    origin = registration.get("origin")
    result = {
        "registration_id": registration_id, "revision": registration["revision"], "target": target,
        "follow_up_id": operation_id(registration_id, "due-outcome", [project_id, target["registration_revision"]]),
        "status": "needs_evidence",
    }
    try:
        if not origin or origin["project_id"] != project_id:
            raise PollError("original_thread_not_registered")
        if multica is None:
            raise PollError("multica_scope_unavailable")
        rows = await thread_comments(multica, thread_arguments(origin))
        by_id = {row["id"]: row for row in rows}
        if len(by_id) != len(rows):
            raise PollError("duplicate_comment_in_thread")
        comments = {key: row for key, row in by_id.items() if in_thread(key, by_id, origin["parent_comment_id"])}
        unit_id, version = registration["subject_ref"]["unit_id"], target["artifact_version"]
        assignee = target["assignee"]
        owner_kind, _, owner = target["frozen_assignee"].partition(":")
        if owner_kind != "agent" or not owner or assignee != target["frozen_assignee"]:
            raise PollError("original_outcome_owner_unconfirmed")
        preparation, scope = original_outcome_event(
            target["evidence_refs"], comments, origin, kind="prepare", author=owner, unit_id=unit_id, version=version,
        )
        producer, reviewer = scope["producer_id"], scope["reviewer_id"]
        if (str(UUID(producer)) != producer or str(UUID(reviewer)) != reviewer or reviewer in {producer, owner}
                or scope.get("execution_started") is not False or scope.get("acceptance_node") != target["node_id"]
                or (scope.get("goal_scope"), scope.get("criterion")) !=
                   (registration["goal"]["goal_id"], registration["goal"]["criterion"])):
            raise PollError("original_outcome_preparation_mismatch")
        frozen_at = native_time(target["frozen_at"])
        action = target["first_effective_action"]
        execution_at = native_time(action["occurred_at"])
        execution, executed = original_outcome_event(
            action["evidence_refs"], comments, origin, kind="execution", author=producer, unit_id=unit_id, version=version,
        )
        execution_revision = executed.get("registration_revision", target["registration_revision"])
        if (not native_time(preparation["created_at"]) <= frozen_at < execution_at
                or native_time(execution["created_at"]) != execution_at
                or executed.get("occurred_at") is not None and native_time(executed["occurred_at"]) != execution_at
                or executed.get("registration_id", registration_id) != registration_id
                or type(execution_revision) is not int
                or not target["registration_revision"] <= execution_revision <= registration["revision"]):
            raise PollError("original_outcome_execution_mismatch")
        thread = {"thread": origin}
        result.update(origin=origin, prepare=comment_reference(thread, preparation),
                      execution=comment_reference(thread, execution))
        candidates = []
        ambiguous = False
        for row in comments.values():
            if row["type"] != "comment" or row.get("deleted_at") is not None:
                continue
            marker = outcome_marker(row)
            if not marker:
                ambiguous |= row["author_id"] == reviewer and native_time(row["created_at"]) > execution_at
                continue
            if marker.get("kind") == "verification" and (
                marker.get("execution_comment_id") == execution["id"]
                or marker.get("registration_id") == registration_id
            ):
                candidates.append((row, marker))
        if not candidates and not ambiguous:
            return {**result, "status": "awaiting_verification", "owner": f"agent:{reviewer}"}
        if len(candidates) != 1:
            raise PollError("original_outcome_verification_ambiguous")
        verification, verified = candidates[0]
        revision = verified.get("registration_revision")
        if (verification["author_id"] != reviewer or not immutable_outcome_comment(verification)
                or native_time(verification["created_at"]) <= execution_at
                or verified.get("occurred_at") is not None
                   and native_time(verified["occurred_at"]) != native_time(verification["created_at"])
                or (verified.get("unit_id"), verified.get("artifact_version"), verified.get("registration_id"),
                    verified.get("execution_comment_id")) != (unit_id, version, registration_id, execution["id"])
                or type(revision) is not int or not execution_revision <= revision <= registration["revision"]
                or verified.get("outcome") not in {"met", "not_met"}
                or not isinstance(verified.get("reason"), str) or not verified["reason"].strip()
                or not isinstance(verified.get("evidence_refs"), list) or not verified["evidence_refs"]
                or not all(isinstance(ref, str) and ref.strip() for ref in verified["evidence_refs"])):
            raise PollError("original_outcome_verification_unconfirmed")
        observed = await decision("get_v2_registration", {
            "project_id": project_id, "registration_id": registration_id, "revision": revision,
        })
        if (observed["project_id"], observed["registration_id"], observed["revision"], observed["artifact_version"],
            observed["first_effective_action"]) != (project_id, registration_id, revision, version, action):
            raise PollError("verification_registration_mismatch")
        return {**result, "status": "awaiting_owner_reconciliation", "owner": assignee,
                "verification": comment_reference(thread, verification)}
    except PollError as error:
        result["evidence_problem"] = error.code
    except (AttributeError, KeyError, TypeError, ValueError):
        result["evidence_problem"] = "invalid_outcome_readback"
    return result


async def scan_project(decision, multica, state, project_id, run_id, limit, *, native_sender=None):
    report = state.begin(project_id, run_id, timestamp())
    result = {"project_id": project_id, "run_id": run_id, "new": [], "in_progress": [],
              "due_feedback": [], "due_outcomes": [], "work": []}
    if report.get("finished_at"):
        return {**result, "poll": report, "already_finished": True, "last_complete_at": state.last_complete(project_id),
                "unconfirmed_poll_reports": await sync_reports(decision, state, project_id)}
    try:
        audits = await pages(decision, "list_v2_audits",
                             {"project_id": project_id, "assigned_to_me": True, "pending_only": True, "limit": limit})
        identities = [audit["audit_id"] for audit in audits]
        if len(set(identities)) != len(identities):
            raise PollError("duplicate_audit_in_scan")
        for audit in audits:
            if not matches_assignment(audit, state.caller_scope) or audit["project_id"] != project_id:
                raise PollError("audit_scope_mismatch")
            group = "new" if awaiting_claim(audit) else "in_progress"
            result[group].append(audit["audit_id"])
        report["audit_list_complete"] = True
        state.save(project_id, report)
    except (PollError, KeyError, TypeError):
        report["problem"] = "audit_scan_interrupted"
        result.update(new=[], in_progress=[])
        audits = []
    due_registrations, due_outcomes = [], []
    try:
        registrations = await pages(decision, "list_v2_registrations",
                                    {"project_id": project_id, "feedback_missing": True,
                                     "include_due_outcome": True, "limit": limit})
        identities = [registration["registration_id"] for registration in registrations]
        if len(set(identities)) != len(identities):
            raise PollError("duplicate_registration_in_scan")
        for registration in registrations:
            if registration["project_id"] != project_id:
                raise PollError("registration_scope_mismatch")
            due = [event for event in registration["outstanding_events"] if event.get("due") is True]
            if due:
                due_registrations.append((registration, due))
            target = registration.get("due_outcome")
            if target is not None:
                if (not isinstance(target, dict) or target.get("status") != "pending"
                        or type(target.get("registration_revision")) is not int or target["registration_revision"] < 1):
                    raise PollError("invalid_due_outcome")
                due_outcomes.append(registration)
        report["registration_list_complete"] = True
        state.save(project_id, report)
    except (PollError, KeyError, TypeError):
        report["problem"] = "registration_scan_interrupted" if "problem" not in report else "both_scans_interrupted"
        due_registrations, due_outcomes = [], []

    pending_multica = 0
    for registration, due_events in due_registrations:
        result["due_feedback"].append(
            await reconcile_due_feedback(decision, multica, project_id, registration, due_events)
        )
    for registration in due_outcomes:
        result["due_outcomes"].append(await reconcile_due_outcome(decision, multica, project_id, registration))
    for audit in audits:
        audit_id = audit["audit_id"]
        try:
            audit = await decision("get_v2_audit", {"project_id": project_id, "audit_id": audit_id})
            if (audit["audit_id"] != audit_id or audit["project_id"] != project_id
                    or not matches_assignment(audit, state.caller_scope)):
                raise PollError("audit_scope_mismatch")
            ordinary = [row["opinion_id"] for row in audit["opinions"] if not row["claimed_at"]]
            if not audit["claimed_at"] or ordinary:
                reassignment = next((event["revision"] for event in reversed(audit["events"])
                                     if event["action"] == "reassign"), None)
                key = sorted(ordinary) if reassignment is None else [reassignment, sorted(ordinary)]
                audit = await advance_audit(decision, project_id, audit, "claim", {}, key)
            for opinion in (audit["priority"] or {}).get("opinions", []):
                if not opinion["claimed_at"]:
                    audit = await advance_audit(decision, project_id, audit, "claim",
                                                {"opinion_id": opinion["opinion_id"]}, opinion["opinion_id"])
            if audit["assigned_to"] != state.caller_scope:
                raise PollError("audit_scope_mismatch")
            progress = await follow_handoff(decision, multica, state, project_id, audit, native_sender)
        except PollError as error:
            progress = {"audit_id": audit_id, "status": "needs_evidence", "reason": error.code}
        except (KeyError, TypeError, StopIteration):
            progress = {"audit_id": audit_id, "status": "needs_evidence", "reason": "invalid_audit_readback"}
        result["work"].append(progress)
        pending_multica += progress["status"] in {"delivery_pending", "ack_pending", "reply_pending"}

    report.update(finished_at=timestamp(), multica_pending=pending_multica)
    state.save(project_id, report)
    result.update(poll=report, last_complete_at=state.last_complete(project_id),
                  unconfirmed_poll_reports=await sync_reports(decision, state, project_id))
    return result


async def sync_reports(decision, state, project_id):
    from .v2_polls import PollReport

    unsent = []
    for previous in state.pending_reports(project_id):
        try:
            receipt = await decision("record_v2_poll", {"project_id": project_id, "body": previous})
            if not isinstance(receipt, dict) or receipt.get("caller_scope") != state.caller_scope:
                raise PollError("poll_receipt_unconfirmed")
            report = {key: value for key, value in receipt.items() if key != "caller_scope"}
            if PollReport.model_validate(report) != PollReport.model_validate(previous):
                raise PollError("poll_receipt_unconfirmed")
            state.confirm_report(project_id, previous["run_id"])
        except (PollError, ValueError):
            unsent.append(previous["run_id"])
    return unsent


def scan_confirmed(result):
    poll = result["poll"]
    return (poll["audit_list_complete"] is True and poll["registration_list_complete"] is True
            and not result["unconfirmed_poll_reports"])


def matches_assignment(audit, caller_scope):
    return audit["assigned_to"] == caller_scope or (
        audit["assigned_to"] is None and (audit.get("audit_route") or {}).get("caller_scope") == caller_scope
    )


def awaiting_claim(audit):
    opinions = audit["opinions"] + (audit["priority"] or {}).get("opinions", [])
    return not audit["claimed_at"] or any(not opinion["claimed_at"] for opinion in opinions)


@asynccontextmanager
async def mcp_connection(url, token, timeout):
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.exceptions import MCPError

    address = urlsplit(url)
    if (address.scheme != "https" and not (address.scheme == "http" and address.hostname in {"127.0.0.1", "::1"})):
        raise PollError("invalid_mcp_url")
    if not address.hostname or address.username or address.password or address.query or address.fragment:
        raise PollError("invalid_mcp_url")
    endpoint = httpx2.URL(url)

    async def exact_endpoint(request):
        if request.url != endpoint:
            raise httpx2.RequestError("unexpected MCP request URL")

    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token},
                                follow_redirects=False, max_redirects=0, timeout=timeout,
                                trust_env=address.scheme == "https",
                                event_hooks={"request": [exact_endpoint]}) as client:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                try:
                    await asyncio.wait_for(session.initialize(), timeout)
                except (TimeoutError, httpx2.HTTPError, MCPError, RuntimeError, OSError):
                    raise PollError("mcp_connection_unavailable") from None

                async def call(name, args):
                    try:
                        result = await asyncio.wait_for(session.call_tool(name, args), timeout)
                    except (TimeoutError, httpx2.HTTPError, MCPError, RuntimeError, OSError):
                        raise PollError("mcp_call_unconfirmed") from None
                    body = result.structured_content
                    if not isinstance(body, dict):
                        raise PollError("invalid_mcp_response")
                    if result.is_error or "error" in body:
                        error = body.get("error")
                        code = error.get("code") if isinstance(error, dict) else None
                        safe = {"invalid_request", "unauthenticated", "forbidden_scope", "not_found",
                                "input_conflict", "revision_conflict", "request_in_progress", "unavailable",
                                "incomplete_thread", "incomplete_response", "request_conflict"}
                        raise PollError(code if isinstance(code, str) and code in safe else "mcp_call_rejected")
                    return body

                yield call


async def run(args, state):
    decision_token = os.environ.get("DECISION_DOT_TOKEN", "")
    multica_token = os.environ.get("MULTICA_DOT_TOKEN", "")
    for token in (decision_token, multica_token):
        if not token or any(not 33 <= ord(char) <= 126 for char in token):
            raise PollError("dot_role_credentials_unavailable")
    async with AsyncExitStack() as stack:
        async def connect(url, secret):
            try:
                return await stack.enter_async_context(mcp_connection(url, secret, args.timeout))
            except (PollError, OSError, TimeoutError, ValueError, RuntimeError, ExceptionGroup):
                return None

        async def decision_unavailable(name, arguments):
            raise PollError("decision_connection_unavailable")

        decision = await connect(args.decision_url, decision_token)
        multica = await connect(args.multica_url, multica_token) if decision is not None else None
        output = []
        project_ids = args.project_id
        directory = None
        if not project_ids:
            try:
                assignments = await (decision or decision_unavailable)("list_v2_audit_projects", {})
                if assignments["caller_scope"] != state.caller_scope:
                    raise PollError("audit_scope_mismatch")
                projects = assignments["projects"]
                directory = assignments.get("workspace_directory")
                if directory is not None and directory["status"] not in {"complete", "unavailable"}:
                    raise PollError("invalid_mcp_response")
                if any(project["caller_scope"] != state.caller_scope for project in projects):
                    raise PollError("audit_scope_mismatch")
                project_ids = [project["project_id"] for project in projects]
            except (PollError, KeyError, TypeError) as error:
                reason = error.code if isinstance(error, PollError) else "invalid_mcp_response"
                return {"projects": [], "workspace_directory": {"status": "unavailable", "reason": reason}}
        for project_id in dict.fromkeys(project_ids):
            output.append(await scan_project(decision or decision_unavailable, multica, state, project_id,
                                             args.run_id, args.limit,
                                             native_sender={"kind": "member", "id": args.multica_member_id}))
    return {"projects": output, **({"workspace_directory": directory} if directory is not None else {})}


def main(argv=None):
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decision-url", required=True, help="Exact Decision Service MCP endpoint")
    parser.add_argument("--multica-url", required=True, help="Exact Multica Backend MCP endpoint")
    parser.add_argument("--multica-member-id", required=True, help="The authorized Multica writer's native member ID")
    parser.add_argument("--caller-scope", required=True, help="Registered Decision Service identity of this Dot")
    projects = parser.add_mutually_exclusive_group(required=True)
    projects.add_argument("--project-id", action="append")
    projects.add_argument("--all-assigned-projects", action="store_true")
    parser.add_argument("--state", type=Path, required=True, help="Persistent private SQLite state path")
    parser.add_argument("--run-id", default=None, help="Unique existing scheduled run identifier")
    parser.add_argument("--limit", type=int, choices=range(1, 101), default=50, metavar="1..100")
    parser.add_argument("--timeout", type=int, choices=range(1, 121), default=30, metavar="1..120")
    args = parser.parse_args(argv)
    args.run_id = args.run_id or str(uuid4())
    try:
        os.umask(0o077)
        args.state.parent.mkdir(parents=True, exist_ok=True)
        with args.state.with_name(args.state.name + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PollError("poll_already_running") from None
            result = asyncio.run(run(args, PollState(args.state, args.caller_scope)))
        print(canonical(result))
        if ((result.get("workspace_directory") or {}).get("status") == "unavailable"
                or not all(scan_confirmed(project) for project in result["projects"])):
            return 1
    except (PollError, OSError, ValueError, KeyError, TypeError, RuntimeError, ExceptionGroup, sqlite3.Error) as error:
        print(canonical({"status": "interrupted",
                         "reason": error.code if isinstance(error, PollError) else "poll_connection_or_state_failed"}),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
