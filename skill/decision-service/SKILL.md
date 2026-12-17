---
name: decision-service
description: Recall past decisions and capture verified outcomes with Decision Service. Use bounded choices, predicates or scores when authorized. Prepare bounded inputs, read back decisions, and report application or result through the original executor.
---

# Decision Service

For native replies, verify the original question, full direct answer and revisions in the authorized project. Use local interpretation for clear replies. For complex wording use the existing v1 choice route with recall=skip and a stable request ID. Distinguish approval, choice, adoption, feedback, stop and continuation. Keep conditions and negatives. A pause or revocation stops the affected action. A suggestion never binds a grant, overwrites evidence, consumes quota or substitutes for independent review. Recheck the original after evaluation. Missing permission, ambiguity or service failure leaves the dependent step unresolved.

Approval witnessing, separately delegated decisions and business execution licenses are distinct. Only an explicitly enrolled confidential connection may forward decide_delegation to Guard. Do not infer approval or execution rights from tool access.

Start with relevant prior decisions and counterexamples. For an enrolled project and scene use the authorized v2 decision-outcomes route, check eligible_for_reuse and exact revisions, and keep conflicting conditions visible. Record actual influence via outcome-uses only after use. If the available connection lacks that route, report the gap. Never infer access from tool visibility. Keep the same source once across native results and Hindsight mirrors. Prefer the original and retain independent evidence, corrections and exceptions. Do not republish a second copy.

Record selection, actual application and verified result separately. A qualified representative or completed run does not establish business success. Keep unverified results pending. After evidence arrives, link the original registration, version, execution and independent observation so the next authorized decision can retrieve it. Recover missing feedback by stable event ID without rerunning the action.

Use the connected Decision Service MCP tools. Inspect the tool schema before calling. When working in the Decision Service repository through an established HTTP client, follow `docs/api-contract.md` and use the caller credential configured by the host. If the connection is missing, direct the user to plugin connection settings and keep credentials out of the conversation.

- `evaluate_decision` accepts the v1 decision request, including `schema_version: 1`, `kind`, `question` and `context`. For a choice, provide the frozen candidates. For a score, provide the ordered levels.
- For cross-role history use `get_v2_registration(project_id, registration_id, revision?)`. A verified linked_decision exposes v1 status and disposition only by the authorized registration. Missing or null means unverified. Read the separate outcome observation for actual results. Never infer execution permission from either.
- `get_decision` reads a **v1** evaluation in the original caller scope using exactly one of `decision_id` or `request_id`. A registration UUID, approval ID or observed execution is not a lookup key for this tool.
- `record_decision_feedback` accepts the original executor's v1 application, result, or correction event.

- Call when a new decision is needed and its options or rubric are known. Follow an already determined rule directly. Give the service only the question, relevant context and currently legal candidates. For role models, filter the candidate list by real host capability first. Use `recall: skip` when the inputs suffice, or choose only authorized banks. Keep credentials out of payloads and omit model-call prices and cash cost estimates from usage.
- Save the stable `request_id` and full input before requesting a decision that may be applied. On missing response, query by that ID. If it is processing, read back later at the original workflow boundary. On a conflict, compare the frozen input; a changed decision needs a new request ID.
- For executable choices, recheck the original task and snapshot before applying the exact frozen candidate through the existing executor. Only a complete, suggested response with a still valid candidate can be applied. Follow the original fallback for stale inputs, refusals, unavailable or unknown decisions, and requests for review or replanning. A decision is neither authorization nor proof of execution.
- Record application and execution result from the original system, with stable event IDs and actual readback. Keep recommended, launch and effective model configurations separate; unknown effective values remain unknown. Report result coverage from source observations, including known missing results, and preserve unknown scope. Usage can be omitted.
- Keep pending feedback in the original checkpoint. Retry the same event and revision until its receipt is known; send quality updates as later complete revisions. A receipt only confirms storage. Readback and feedback retry do not replay work, create a role, or advance a workflow.
- For authorized full audit sweeps on a managed host with both MCP credentials and persistent state, use the [Dot audit worker](https://github.com/CF-FE/decision-service/blob/main/docs/v2/dot-worker.md) under the registered Dot identity. Read the original audit and thread evidence before judging a finding or disposition.
- For a workspace audit sweep, start with the read-only `list_v2_audit_projects` call with no arguments. Use the returned project UUIDs as the worklist for this identity. If `workspace_directory.status` is `unavailable`, continue any returned explicit assignments, report the incomplete workspace sweep, and retry the directory next time. Use the worker's `--all-assigned-projects` option when its host has both configured transports. The explicit `--project-id` mode remains available for authorized fixed-project sweeps.
- Follow the service's current project assignment. Keep explicit project auditors and use the workspace default for projects without one. Project-specific overrides require the project's approved appointment and the service operator's configuration. If an assigned auditor changes, the authorized reviewer uses the existing `reassign` action on the original audit. Preserve prior opinions and the original handoff; an audit read does not claim it or submit a reviewer opinion.

## Read-only v2 recall

Use the ordinary Decision Service connection with project read or audit access. No cross-version or cross-account fallback. A missing tool, denied scope, missing target and an empty page have different meanings.

1. Use `list_v2_decision_outcomes(project_id, scene_id)` for an exact scene. Default sample_kind is natural, limit 20 (1–100). Keep exercise data separate. Follow next_cursor with unchanged filters until null. The order is by registration ID. Retain not_met counterexamples. A registration without a frozen outcome target will not appear.
2. Use `get_v2_registration(project_id, registration_id, revision?)` for the registered choice, application and feedback. Use `get_v2_decision_outcome(project_id, registration_id)` for the current assessment. Follow reference.revision as **observation_revision** to read the exact observation. Check current, eligible_for_reuse, scope, evidence and conflicts before reuse. Registration and observation revisions are independent. Do not infer business success from pending, missing or superseded evidence.
3. Use `get_v2_guard_reference(project_id, source_id)` only for a mirrored authorization observation. source_id is the original Multica approval comment UUID. Check observed_at and sequence. A stale mirror never authorizes execution. For current diagnostic status and a specific execution use the authorized Guard reader.
4. For not_found, verify the object kind, original account, project and revision against the source. Never invent a registration from a v1 ID or silently switch credentials. All three recall tools are read-only and record no usage or approval.

## Authorization Guard and execution

- Record a decision once. Link the original question, answer and verified source by stable decision or request ID. A recommendation, assignment or recorded choice grants no new rights. Apply a short answer only to the action, executor, project, resource, purpose, version, validity and quota it actually covers. Continue approved work across shifts and sessions. Recheck a changed executor. Ask the authority only for material gaps, together in one short question.
- Use the trusted execution handler's policy. L0 scoped reads and L1 routine reversible work normally use native Multica permissions. For enrolled L2 restricted operations and L3 high-impact changes the writer must revalidate current evidence, native identity, scope and remaining quota, then consume a short-lived ticket atomically with the protected effect. L3 requires its additional approval or independent review. Missing bindings, conflicting evidence, unavailable checks or stale versions stop that action. Never downgrade it or fall back to a legacy writer.
- Keep one execution ID per intended effect. On timeout or handoff, reconcile the receipt by that ID before retrying. Expiry alone calls for revalidation of the existing authorization. Reuse approved batch scope within its remaining limits. Stop new work immediately on pause or revocation, check in-flight effects and never require the revoked ticket to stop. Report only verified outcomes through the original executor. Keep tickets and credentials out of prompts, comments, logs and memory.
- Resolve the current grant identifier from Guard within the approved scope. Never infer it from a project name, reuse retired identifiers or substitute a decision ID. The first scoped integration is `representative.register` on CLOU-121. Sample choice does not authorize recording the remaining four turns or releasing an episode. Other projects retain their existing controls. Verify actual deployment and enforcement before claiming coverage.
- For that scope, Multica supplies the original decision and native revocation evidence. Authorized project readers can reconcile the last imported observation through GET `/v2/projects/{project_id}/guard-references/{decision_id}` using the original member comment UUID. Compare `observed_at` and the original execution ID. Missing or stale data means current status is unknown. Check Guard directly, repair only missing receipts and never use a snapshot, recommendation or registration as permission.
- Authorization Guard alone owns the grant ledger and enforces current status, revocation, version, scope and quota. Decision Service records decisions and reconciles references and receipts only. Neither a v2 approval reply nor a stored recommendation grants execution. P023 retains its native evidence. For signed chat evidence handled by Guard, preserve the original question, reply, versions, digests, respondent and explicit scope. No unsigned or ambiguous reply can substitute for a required signature. Never reuse a reply for another grant. Agents, models and Decision Service cannot sign or issue grants.

## v2 managed polling from a scheduled Dot

Use `run_v2_poll` through the original authorized workspace audit OAuth connection. Tool discovery alone does not activate a plan or grant authority to act. Keep a documented CLI sweep on the host that has the two credentials, private shared state, and scheduler run identifier.

- Use `mode: preview` for read-only checks. Choose `view: projects` for authorized projects or provide `project_id` with `view: audits` or `view: feedback`. Continue with each returned `next_cursor` until it is null, including empty feedback pages with a non-null cursor. A directory outage can leave explicit projects visible while the workspace remains incomplete. On a service that supports due outcome recovery, feedback pages include ordinary `outstanding_events` and any `due_outcome`. A `due_outcome` requires confirmed execution, a pending independent result, and either the recheck deadline or the acceptance node to have been reached.
- In the original work-hours and rest-hours plans, follow `due_outcome` on the same native thread. Ask the original registration owner to backfill an existing, attributable independent verification with the same registration and original event. When the original thread has no valid verification, follow up once with the reviewer designated before execution. A current `met` or `not_met` independent observation resolves the gap after ledger readback. If the source is inaccessible, keep the gap open. Check previous follow-ups for the same registration, execution, and frozen goal across both plans before contacting anyone. Report scan coverage separately from cases actually recovered. See [the due outcome recovery steps](https://github.com/CF-FE/decision-service/blob/main/docs/v2/dot-worker.md#已执行但缺独立核验的到期追收) for earlier-service fallback and scheduled-run verification.
- In an authorized scheduled claim step, `mode: prepare` freezes up to 25 ordinary opinions for one project without claiming them. Use automatic paging for recurring work, taking each cursor from the previous automatic prepare. Use explicit `targets` with `audit_id`, `opinion_id`, and `registration_revision` for an approved fixed set. Save the returned `poll_id` in the run's own durable record before `mode: execute`.
- Use the registration revision originally seen by the opinion. A new registration revision can coexist with unresolved older opinions. The service checks the original snapshot and claims only the frozen opinion, reporting its original revision.
- Managed execute is disabled by default. In pilot mode use only the approved fixed targets, even if preview shows other pending opinions. Use automatic execute only after the service operator enables the assigned scope. If execution is blocked, status can still read the original ticket.
- If prepare's reply is lost, recover with the same saved `idempotency_key` and identical input when available. An unresolved prepare cannot claim an opinion. If the execute reply is lost, use `mode: status` with the saved `poll_id` first and replay execute only with that same ID when needed. Keep work read-only when the run cannot recover a stable poll ID or prepare key. Do not infer a ticket from the most recent run or a claimed outcome from a missing reply.
- Keep the plan ID, actual platform run reference, and service-issued `poll_id` in the original scheduled output. Retain each result's counts and coverage. A completed ticket covers only the frozen opinion claims. Existing feedback, Multica thread evidence, and full-sweep reports stay with their established workflows. For plugin validation, discover the tool and use preview or read an authorized existing status without running claims.

## v2 project rules and source registration

Use this workflow on a configured execution host with Decision Service installed. The project owner supplies the trusted binding, role assignment and activation window. The source adapter must read the workspace, project, issue, unit, proposal and evidence from the original authorized workflow. Supply them as JSON to the executable. Keep the binding file, transport credential and checkpoint under host control and separate from task payloads.

### Maintain and preview

Confirm the rule owner, current behavior and intended effect. Keep rules in the project repository. Each scene is a JSON file named `<scene>.json` under the bound directory. A project-wide file may be configured through `project_file`; omit its `scene` property. Stable rule IDs identify required evidence and candidate exclusions. Required conditions support presence, `equals` and `equals_field`; exclusions are applied after required evidence is satisfied. `target_version` in conditions comes from the frozen candidate version. The same parser and filter serve preview and the published branch. Only legal candidates can be compared by the model; preferences describe the trade-off among them.

Example `decisions/cover.internal_review.json`:

```json
{
  "scene": "cover.internal_review",
  "required": [
    {"id": "same-version", "field": "sample_version", "equals_field": "target_version"},
    {"id": "display-size", "field": "sample_px", "equals_field": "display_px"},
    {"id": "assessment", "field": "recognizable"}
  ],
  "exclude": [
    {"id": "legibility", "candidate_id": "adopt", "when": {"field": "recognizable", "equals": false}}
  ],
  "preferences": ["Preserve the parts that already passed review."],
  "retests": [
    {
      "audit_id": "original-audit-id",
      "missing_required": "same-version",
      "evidence_refs": ["multica:comment:approved-retest-condition"]
    }
  ]
}
```

Each optional `retests` entry names the original `audit_id` and one trigger. Use `missing_required` with a published required rule ID to match when that requirement is unmet. Use `when` with the existing condition form to match a native fact, for example `{"field":"recognizable","equals":false}`. The evidence includes the frozen snapshot's `native_ref` and `evidence_refs`, plus any approved references specified by the rule. A matched snapshot records `triggered:true`. A loaded rule whose trigger did not match records `triggered:false`.

Preview and registration evaluate the same declarations. The project-wide and scene files use each audit ID once across their combined rules. An explicit source link for a different audit stays intact. For a declared audit, matching explicit links add evidence and conflicting trigger values reject registration. Inspect the effective `retest_links` at the top level of the saved record. Preserve the original input for replay. When a same-version sample arrives, use a new question key and `prior_registration_id` to retain the original trigger, actual action and eventual signed result on one unit. The audit owner checks the original evidence and the designated workflow reviewer signs acceptance.

The host binding file takes a `bindings` array. Each entry binds one workspace, project and scene to a local repository, fully qualified published Git ref, directory and activation window. Commit rule drafts on a branch so the preview can load both snapshots. Retain older activation windows when a scene returns to v2; record a concrete `disabled_at` on the previous window and use a new `route_version`.

```json
{
  "bindings": [{
    "workspace_id": "10000000-0000-4000-8000-000000000001",
    "project_id": "10000000-0000-4000-8000-000000000002",
    "scene": "cover.internal_review",
    "repository": "/absolute/path/to/project-checkout",
    "repository_id": "organization/project",
    "multica_instance_id": "prod",
    "ref": "refs/heads/main",
    "directory": "decisions",
    "enabled_at": "2026-12-01T09:00:00+08:00",
    "route_version": "cover-pilot-1"
  }]
}
```

```sh
python -m decision_service.project_rules --config /private/bindings.json \
  --checkpoint /private/project.sqlite3 preview --draft-ref refs/heads/review-rules < snapshot.json
```

Compare `before` and `after` alongside both evaluated paths using a missing sample, a same-version sample that fails, and a compliant sample. Resolve conflicting hard requirements with the project owner. Publish through the project's existing review process.

### Register, record and recover

With the same global arguments in the example, invoke the following subcommands:

| Subcommand | Input and output |
| --- | --- |
| `register` | Read the assessment JSON below. Freeze route, commit, facts, candidates and pending operations in SQLite before returning. `needs_evidence` asks the original workflow to supply the stated evidence. `blocked` requires a new legal route. `direct` returns the only candidate. `needs_model` keeps the decision pending. A completed model suggestion reports `suggested`; an unusable model record reports `unresolved`. Recheck current authorization and the exact candidate in the source workflow before acting. |
| `inspect REGISTRATION_ID` | Read local state. Reuse the original stable question key and complete input on retry. New evidence gets a new question key and `prior_registration_id`, with the same unit, goal and node. |
| `record REGISTRATION_ID` | Read one native observation JSON. Use native evidence and the next full revision, starting at 1 for each observation kind. Result can be recorded before application. |
| `recover REGISTRATION_ID result` | Read an array of the source workflow's native observations. Only a unique match for the original task, unit, version, goal and known action can be recorded. Otherwise keep `needs_check` visible in local state and have the source owner check the originals. The same command supports `node` and `application`. |
| `pending` / `flush` | Inspect pending deliveries or reconcile them using the original configured producer credential. Preserve the private checkpoint across restarts. A reopened checkpoint keeps its original service URL. |
| `legacy-feedback CHECKPOINT_KEY` | When `register` returns `route=legacy`, continue the old workflow. If recovering its feedback through this tool, submit the already-frozen v1 event body using its original identifiers and producer. The command uses the original v1 decision and does not create a v2 registration. Existing hosts may keep using their original recovery command. |

Example `snapshot.json` (use `sample_kind: "exercise"` for isolated cases):

```json
{
  "workspace_id": "10000000-0000-4000-8000-000000000001",
  "project_id": "10000000-0000-4000-8000-000000000002",
  "scene": "cover.internal_review",
  "task_id": "10000000-0000-4000-8000-000000000003",
  "unit_id": "internal-cover-1",
  "unit_id_source": "adapter",
  "question_key": "internal-cover-r1",
  "question": "Which authorized route should the owner take for the internal cover?",
  "target_version": "r1",
  "goal_scope": "internal-assembly",
  "success_criteria": "The same cover version is accepted for internal assembly",
  "owner_ref": "native-owner-id",
  "acceptance_node": "cover-review-complete",
  "recheck_condition": "When the native reviewer publishes the same-version result",
  "native_ref": "multica:issue:10000000-0000-4000-8000-000000000003",
  "sample_kind": "exercise",
  "observed_at": "2026-12-01T10:00:00+08:00",
  "facts": {"display_px": 160},
  "evidence_refs": ["multica:comment:10000000-0000-4000-8000-000000000004"],
  "choices": [
    {"candidate_id": "adopt", "description": "Adopt for internal assembly", "parameters": {}},
    {"candidate_id": "revise", "description": "Revise the cover", "parameters": {}}
  ],
  "origin": {
    "instance_id": "prod", "workspace_id": "10000000-0000-4000-8000-000000000001",
    "project_id": "10000000-0000-4000-8000-000000000002", "issue_id": "10000000-0000-4000-8000-000000000003", "parent_comment_id": "10000000-0000-4000-8000-000000000004"
  }
}
```

- `observed_at` is the timestamp of the source's first assessment snapshot, captured by the trusted host. Keep it across retries and late sync. Optional `recheck_at` schedules a follow-up. Use `evidence_ready_at` only with native time evidence. An optional `native_action_ref` identifies the expected result action when already available. For audit handoff, use `origin` from the verified native Multica thread. Use the four lowercase, hyphenated UUIDs returned by Multica and the instance configured as `multica_instance_id` on the trusted host. Issue labels such as CLOU-200 can appear in evidence references. When no verified native thread is available, leave `origin` empty. For retest links supplied by the source, use `audit_id`, `triggered` and `evidence_refs`. Registration also freezes links determined by published retest declarations. For `case_refs`, use the v2 case verifier's bank, document and audit IDs, both `audit_revision` and `case_revision`, the verified `original_sha256`, evidence references and the `applied_effect`. Submit only fields and references approved for disclosure.
- All observations carry `kind`, `task_id`, `unit_id`, `artifact_version`, `revision`, `observed_at` and nonempty `evidence_refs`. A `node` observation adds `node_id` and uses the native occurrence time. An `application` adds `selection`, `effective_candidate_id` and `reason`. When a manual choice precedes the model's recommendation, use `selection: "unknown"` and retain its actual candidate ID and reason. A `result` adds `goal_id`, `action_ref`, `outcome`, `execution_status`, `quality_status` and `result_refs`. Use `outcome: "pending"` when the goal has no signed conclusion. Record the reached node before a definitive `met` or `not_met` outcome. A late sign-off updates the same action and result with the next full revision. Optionally attach `first_effective_action` with `occurred_at` and `evidence_refs` to an application or result when both ends of the time interval are known.
- Configure `DECISION_PROJECT_SERVICE_URL` and `DECISION_PROJECT_TOKEN` in the host. Use HTTPS for a remote service and plain HTTP only for isolated loopback tests. With both values, write commands attempt delivery after the local transaction. Use `--offline` to stage without network. An unresolved online delivery returns exit status 2 with the original local data and pending entries. Recover via `pending` and `flush`; keep the original project and producer. The original workflow owns native reads, actual execution, authorization and sign-off. Ask its owner to follow up on ambiguous observations or unresolved delivery.
