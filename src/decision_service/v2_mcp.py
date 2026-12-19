"""MCP projections of the v2 registration and audit services."""

from typing import Annotated, Literal

from mcp.types import Tool, ToolAnnotations
from pydantic import Field, ValidationError

from .errors import APIError
from . import delegation
from .models import NativeMulticaID, StrictModel
from .settings import Name
from .storage import canonical
from .v2_approvals import (
    APPROVAL_PERMISSIONS, ApprovalConnectionInput, LookupInput, OpenInput, ReplyInput, T5EnrollmentInput, invalid_fields,
)
from .v2_audit_models import AuditAdvance, AuditOpen, Ref, Revision
from .v2_auth import require_audit_read
from .v2_ledger import RegistrationID
from .v2_managed_poll import ManagedPoll, ManagedPollInput
from .v2_polls import PollReport


class NoInput(StrictModel):
    pass


class ProjectInput(StrictModel):
    project_id: Name


class PageInput(ProjectInput):
    limit: Annotated[int, Field(ge=1, le=100)] = 50
    cursor: Name | None = None


class RegistrationListInput(PageInput):
    scene_id: Name | None = None
    feedback_missing: bool | None = None
    include_due_outcome: bool = Field(
        default=False, description="Include overdue independent verification. With feedback_missing=true, "
                                   "include registrations with either kind of gap.",
    )
    sample_kind: Literal["natural", "exercise"] | None = None
    cursor: RegistrationID | None = None


class RegistrationInput(ProjectInput):
    registration_id: RegistrationID
    revision: Revision | None = None


class OutcomeSearch(ProjectInput):
    scene_id: Name
    sample_kind: Literal["natural", "exercise"] = "natural"
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    cursor: RegistrationID | None = None


class OutcomeInput(ProjectInput):
    registration_id: RegistrationID
    observation_revision: Revision | None = None


class GuardReferenceInput(ProjectInput):
    source_id: NativeMulticaID


def outcome_summary(item):
    # Do not copy general registration evidence or repeat the full observation on every page.
    target = item["target"]
    return {**{key: target[key] for key in ("registration_id", "registration_revision",
                                           "scene_id", "sample_kind", "artifact_version", "goal_id")},
            **{key: item[key] for key in ("status", "reference", "eligible_for_reuse",
                                         "latest_recorded_revision", "conflicting_references")}}


class AuditListInput(PageInput):
    registration_id: RegistrationID | None = None
    assigned_to_me: bool = False
    pending_only: bool = False


class AuditInput(ProjectInput):
    audit_id: Ref


class AuditOpenInput(ProjectInput):
    body: AuditOpen


class AuditAdvanceInput(AuditInput):
    body: AuditAdvance


class PollInput(ProjectInput):
    body: PollReport


class V2Tools:
    """Keep tool discovery and dispatch attached to the same service methods."""

    def __init__(self, ledger, audits, polls, settings, *, approvals=None, decision_outcomes=None):
        self._tools = {}
        self.settings = settings
        self.approvals = approvals
        if approvals is not None:
            self._add("get_delegation_receipt", delegation.Receipt, delegation.receipt, (),
                      {"guard_delegation"}, "Read the exact internal signoff receipt after a decision or timeout.")
            self._add("decide_delegation", delegation.Delegation, delegation.forward, (),
                      {"guard_delegation"}, "Forward a delegated decision to Guard for the exact request and revision. "
                      "Only internal delivery. Check get_approval_connection pending, review the exact version and independent evidence. Use revision 1. On timeout read get_delegation_receipt.", write=True)
            self._add("get_t5_enrollment", T5EnrollmentInput, approvals.t5_enrollment,
                      ("project_id",), {"t5_enrollment"},
                      "Read the effective T5 relay enrollment for a verified project, workspace and instance. "
                      "Requires the existing approval-open and approval-read permissions on that project.")
            self._add("get_approval_connection", ApprovalConnectionInput, approvals.approval_connection,
                      (), {"approval_connection"},
                      "Read this verified confidential connection's identity and approval permissions for project_id. "
                      "You may omit project_id for a single-project connection. "
                      "Project witnesses also receive authorized Multica member references from the native directory.")
            self._add("open_approval_request", OpenInput, approvals.open, ("project_id",), {"approval_open"},
                      "Freeze a project approval request before asking for a private reply.", write=True)
            self._add("record_approval_reply", ReplyInput, approvals.record_reply, ("project_id", "request_id"),
                      {"approval_attest"}, "Record an approval or decline from an original reply you actually observed. "
                      "Independently verify the responder, then supply their explicit Multica member ID as approver_id "
                      "and the original reply_ref. Confidential connections can look up project member references "
                      "with get_approval_connection.", write=True)
            self._add("get_approval_request", LookupInput, approvals.get, ("project_id", "request_id"),
                      {"approval_read"}, "Read the current project approval receipt by its original request ID.")
        self.outcomes = decision_outcomes
        if decision_outcomes is not None:
            self._add("list_v2_decision_outcomes", OutcomeSearch, self.search_outcomes,
                      ("project_id",), {"read", "audit"},
                      "Recall v2 outcomes and counterexamples by project and exact scene. Natural by default. "
                      "Follow next_cursor. Inspect the reference revision before reuse. Never grants permission.")
            self._add("get_v2_decision_outcome", OutcomeInput, self.read_outcome,
                      ("project_id", "registration_id"), {"read", "audit"},
                      "Read a v2 outcome or exact observation_revision (not a registration revision). "
                      "Historical observations may no longer be reusable.")
        if ledger is not None:
            self._add("get_v2_guard_reference", GuardReferenceInput, self.read_guard_reference,
                      ("project_id", "source_id"), {"read", "audit"},
                      "Read a mirrored Guard observation by original Multica approval comment UUID. "
                      "Not a v1 decision ID, v2 registration ID, permission or live execution check.")
            self.ledger = ledger
            self._add("list_v2_registrations", RegistrationListInput, ledger.list_registrations,
                      ("project_id",), {"read", "audit"},
                      "List project registrations. Pass feedback_missing=true for due feedback gaps, "
                      "and include_due_outcome=true to also scan for overdue independent verification.")
            self._add("get_v2_registration", RegistrationInput, ledger.get_registration,
                      ("project_id", "registration_id"), {"read", "audit"},
                      "Read an authorized registration and its receipt pointers, optionally at a specific revision.")
        if audits is not None:
            self._add("list_v2_audits", AuditListInput, audits.list_audits, ("project_id",), {"read", "audit"},
                      "List project audits. Pass assigned_to_me=true and pending_only=true for your unfinished queue.")
            self._add("get_v2_audit", AuditInput, audits.get_audit, ("project_id", "audit_id"), {"read", "audit"},
                      "Read an authorized audit, its current revision, opinions, and append-only history.")
            self._add("open_v2_audit", AuditOpenInput, audits.open_audit, ("project_id", "body"), {"audit", "review"},
                      "Open an authorized audit or reviewer opinion under a stable operation ID.", write=True)
            self._add("advance_v2_audit", AuditAdvanceInput, audits.advance_audit,
                      ("project_id", "audit_id", "body"), {"audit", "review", "curate"},
                      "Append a scoped audit action and read its revision. Business actions stay with their owners.",
                      write=True)
        if polls is not None:
            self._add("record_v2_poll", PollInput, polls.record, ("project_id", "body"), {"audit"},
                      "Record the actual extent of one audit and feedback scan under its stable run ID.", write=True)
        if settings.workspace_audit is not None:
            self._add("list_v2_audit_projects", NoInput, self.list_audit_projects, (), {"audit_projects"},
                      "List this Dot's effective project assignments from the trusted workspace directory and explicit grants.")
            if ledger is not None and audits is not None:
                self.managed_poll = ManagedPoll(audits, ledger, settings, self.list_audit_projects)
                tool = Tool(name="run_v2_poll", inputSchema=ManagedPollInput.model_json_schema(),
                            description="Preview assigned audit work and feedback gaps, including overdue independent "
                                        "verification, prepare a bounded opinion claim, "
                                        "then execute or read back the saved poll ID. Multica is outside this scope.",
                            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                                        idempotentHint=False, openWorldHint=False))
                self._tools[tool.name] = (tool, ManagedPollInput, self.managed_poll.call, (), {"managed_poll"})

    def list_audit_projects(self, caller):
        dynamic = (self.settings.workspace_audit_actor(caller) or self.settings.workspace_override_actor(caller))
        explicit = [project_id for project_id, grants in caller.v2_grants.items()
                    if "audit" in grants and self.settings.v2_auditors.get(project_id) == caller.caller_scope]
        if not dynamic and not explicit:
            raise APIError("forbidden_scope")
        directory = self.settings.audit_directory()
        project_ids = set(explicit)
        if dynamic and directory is not None:
            project_ids.update(project_id for project_id in directory
                               if self.settings.workspace_audit_granted(caller, project_id, directory=directory))
        result = {"caller_scope": caller.caller_scope,
                  "projects": [{"project_id": project_id, **self.settings.audit_route(project_id, directory),
                                **({"name": directory[project_id]} if directory and project_id in directory else {})}
                               for project_id in sorted(project_ids)]}
        if dynamic:
            result["workspace_directory"] = {"workspace_id": self.settings.workspace_audit.workspace_id,
                                             "status": "complete" if directory is not None else "unavailable"}
        return result

    def search_outcomes(self, caller, project_id, **filters):
        require_audit_read(caller, project_id, self.settings)
        page = self.outcomes.search(caller, project_id, **filters)
        return {"items": [outcome_summary(item) for item in page["items"]],
                "next_cursor": page["next_cursor"]}

    def read_outcome(self, caller, project_id, registration_id, *, observation_revision):
        require_audit_read(caller, project_id, self.settings)
        item = self.outcomes.read(caller, project_id, registration_id, revision=observation_revision)
        if observation_revision is not None:
            return item
        return {**outcome_summary(item), "target": item["target"], "decisive": item["decisive"]}

    def read_guard_reference(self, caller, project_id, source_id):
        result = self.ledger.get_guard_reference(caller, project_id, source_id)
        ref = result["reference"]
        return {"reference": {key: ref[key] for key in (
            "project_id", "issue_id", "decision_id", "scope", "source", "revision", "sequence",
            "observed_at", "state", "action", "purpose", "executions")},
                "grants_execution": False}

    def _add(self, name, model, method, positional, grants, description, *, write=False):
        tool = Tool(name=name, description=description, inputSchema=model.model_json_schema(),
                    annotations=ToolAnnotations(readOnlyHint=not write, destructiveHint=False,
                                                idempotentHint=True, openWorldHint=False))
        self._tools[name] = (tool, model, method, positional, grants)

    def __contains__(self, name):
        return name in self._tools

    def tools_for(self, caller):
        grants = {grant for project in caller.v2_grants.values() for grant in project} - APPROVAL_PERMISSIONS
        if self.approvals is not None:
            grants.update(self.approvals.available_permissions(caller))
            if delegation.credential(caller):
                grants.add("guard_delegation")
            if caller._oauth_client_id is not None:
                grants.add("approval_connection")
        if self.settings.workspace_audit is not None:
            if self.settings.workspace_audit_actor(caller) or self.settings.workspace_override_actor(caller):
                grants.update({"audit", "audit_projects"})
                if self.settings.workspace_audit_actor(caller):
                    grants.add("managed_poll")
            elif any("audit" in permissions and self.settings.v2_auditors.get(project_id) == caller.caller_scope
                     for project_id, permissions in caller.v2_grants.items()):
                grants.add("audit_projects")
        return [tool for tool, _, _, _, allowed in self._tools.values() if allowed & grants]

    def call(self, name, caller, arguments):
        _, model, method, positional, grants = self._tools[name]
        try:
            data = model.model_validate_json(canonical(arguments))
        except ValidationError as exc:
            fields = invalid_fields(exc.errors()) if (
                grants & APPROVAL_PERMISSIONS or name in {"get_approval_connection", "get_t5_enrollment"}
            ) else {}
            raise APIError("invalid_request", **fields) from None
        except (ValueError, UnicodeError):
            raise APIError("invalid_request") from None
        if name == "run_v2_poll":
            return method(caller, data)
        if name == "get_approval_connection":
            result = method(caller, **data.model_dump())
            if result.get("delegation", {}).get("state") == "active":
                result["delegation"]["server_tools"] = sorted(
                    t.name for t in self.tools_for(caller) if t.name in {"decide_delegation", "get_delegation_receipt"}
                )
            return result
        return method(caller, *(getattr(data, key) for key in positional),
                      **data.model_dump(exclude=set(positional)))
