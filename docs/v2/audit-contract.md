# v2 审计合同

[主方案](project-decision-rules.md#web-人工复核与审计回件) · [项目登记](registration-contract.md) · [MCP 能力](mcp-capabilities.md)

Web 和 MCP 共用 `V2Audit`。审计写入保存意见、回件、交接证据和最终处置。原业务执行、改派、审批及业务签认沿原工作流办理。

| HTTP | 权限及响应 |
| --- | --- |
| `GET /v2/projects/{project_id}/audits` | `read` 或项目 `audit`。可选 `registration_id`、`assigned_to_me`、`pending_only`、`limit`（1–100，默认 50）、`cursor`。返回 `{"items":[AuditRecord],"next_cursor":null}`。沿上一页游标续读，`null` 表示到达末页。 |
| `GET /v2/projects/{project_id}/audits/{audit_id}` | `read` 或项目 `audit`。返回一条 `AuditRecord`。 |
| `POST /v2/projects/{project_id}/audits` | `AuditOpen`。人评需 `review`，主动抽样需当前已配置审计身份及 `audit`。返回 `AuditRecord`。 |
| `POST /v2/projects/{project_id}/audits/{audit_id}` | `AuditAdvance`。权限随动作核对，见下表。返回 `AuditRecord`。 |

项目访问、案例 bank 访问和原件读取分别授权。审计投影在列表、详情、写入响应及原操作重放中过滤无权读取的案例、案例事件和所见登记里的案例引用。结构化原件引用仍需沿对应来源核权。实际定时 Run 核对全部页面后才登记轮询完成，两类回执各自展示。

## 发起、排序和重试

```json
{
  "operation_id": "reviewer-submit-1",
  "registration_id": "reg-cover-001",
  "seen_revision": 1,
  "source": "human",
  "opinion": "disapprove",
  "reason": "小图与候选封面版本可能不一致",
  "claim": {
    "step": "evidence",
    "statement": "采用路径使用的 160px 小图属于候选封面的同一版本",
    "scope": "同版封面内部采用",
    "evidence_refs": ["multica://CLOU-200/comment/original"]
  }
}
```

`source:human` 需 `opinion:approve|disapprove`，`source:sample` 用 `reason` 写选案依据并省略 `opinion`。同项目、登记、所见修订与主张共用一笔审计。人评及审计待办同事务落盘。相同主张已结案时可追加意见，其中新认可经 Dot 签收后留在原审计历史。登记版本变化时可另开审计。

普通人评可以省略 `claim`。服务使用 `seen_revision` 对应登记的判断、目标范围和已有出处。普通认可的 `reason` 可以是空字符串，不认可和 Dot 选案仍须提供有效文字。带 `claim` 的原调用继续使用调用方提供的主张。未配置项目审计员时意见可以落库，Web 显示「待指派」。正式审计员配置后可对原事项执行 `reassign`，原意见与作者保留。

`GET /v2/projects/{project_id}/batch-approvals` 对有复核权限的身份返回全量筛选快照 `{items:[{registration_id,revision}],snapshot}`，支持 `scene_query`、`sample_kind` 和 `feedback_missing`。同路径 `POST` 接收原快照。快照绑定项目、身份和确切登记修订，后到登记不会入批。逐项返回 `approved`、`already_approved`、`changed` 或 `unavailable`，并提供已有审计与意见编号或当前修订。批量认可沿普通人评流程写入空 `reason`。同一身份已认可同版时复用原意见。

登记、自然汇总和审计的 REST 列表支持 `scene_query`，按首尾去空白后的字面子串查询，英文不区分大小写，筛选在分页前生效。登记和汇总的 `scene_id` 保留精确匹配语义。

更新用 `{"operation_id":"stable-op","expected_revision":1,"action":"claim","data":{}}`。同项目、身份、操作号及同文重投返回原回执和当时保存的审计版本，由当前权限重新投影。同号异文报 `input_conflict`。新动作使用详情的最新 `revision`，冲突及不满足条件报 `revision_conflict`，附稳定 `reason_code`。正式提交、交接原评论、签收原评论和案例修订也按自身稳定标识去重。读取不会推进状态。

`AuditRecord` 含 `audit_id/project_id/registration_id/seen_revision/seen/claim/source/assigned_to/claimed_at/status/revision/events/opinions/handoffs/active_handoff_id/submissions/priority/disposition/retest/cases/effective_cases/conclusion/evidence_request/completion/created_at/updated_at`。按创建顺序分页。 `pending_only` 包含未结束审计，以及结案后新到、尚未领取或尚未答复的意见。初次签收由 `claim` 记录，签收和分页读取可独立核对。

状态依现场进展为 `waiting_claim`、`investigating`、`needs_evidence`、`waiting_maintainer`、`maintenance`、`reviewing`、`priority`、`awaiting_retest` 或 `completed`。每个 `events[]` 元素为 `{revision,operation_id,action,actor,created_at,data}`。事件时间与身份来自服务。项目审计读模型含原登记投影及所见版本，v1 原决定和业务回执的授权仍各自校验。

## 动作及原件

下表中「判断」为 `{scope,reason,evidence_refs}`，其中 scope 与原主张一致，证据引用至少一项。 `Thread` 为 `{instance_id,workspace_id,project_id,issue_id,parent_comment_id}`，从所见登记的 `origin` 复现，并沿用其四个原生 UUID。 `Actor` 为 `{kind:"agent"|"member",id}`。 `Comment` 为 `{thread:Thread,comment_id,parent_comment_id,author:Actor,source_ref}`，`parent_comment_id` 取原系统回复关系。Dot 须从完整原线程核验唯一匹配、原生作者、交接号、内容和版本。服务拒绝与冻结的来源、作者、父评论或行动版本不符的回件。[原线程定位合同](registration-contract.md#post-请求)

| `action` | 权限与 `data` |
| --- | --- |
| `claim` | 当前具名 Dot。可给 `opinion_id` 精确签收，未指定时签收审计及当前普通意见；终审意见单独点名。重复签收复用现有记录。 |
| `evidence_required` | Dot。可选 `opinion_id`，必填 `missing[]/owner/review_condition/evidence_refs[]`，续同一轮。 |
| `conclude` | Dot。判断，另填 `status:upheld|dismissed`、`needs_improvement`、`observed_revision`。答复异议时给 `opinion_id`。以该历史登记版本核证，原有 `seen_revision` 保留。 |
| `handoff_prepare` | Dot。填 `handoff_id/thread/sender/target/action_id/action_version/body/review_condition`。换人或换动作版本时填 `supersedes_handoff_id`。必须先冻结意图再向 Multica 发送。 |
| `handoff_pending` | Dot。填 `handoff_id/owner/review_condition/reason`，记录回包未知或未获签收。 |
| `handoff_sent` | Dot。填 `handoff_id/action_id/action_version/receipt:Comment`。评论须出自冻结的发送人，父评论是冻结的原父评论。 |
| `handoff_ack` | Dot。除发送回件字段外另填 `next_step/review_condition`。签收作者须是冻结的目标本人，回复指向投递评论。已换任的旧交接保留历史。 |
| `submit` | Dot。填 `submission_id/handoff_id/candidate_version/evidence_revision/changes/evidence_refs/receipt:Comment`。第 2、3 轮要求上轮明确失败并有维护人新提交评论和版本或证据修订。重复送审号沿原轮。 |
| `review` | Dot。判断，另填 `submission_id/verdict:pass|fail`。失败填写 `remaining[]`。第 3 轮失败须附 `proposal`，包括判断与 `mode:archive|remediate`。其他轮次不提供处置提议。 |
| `priority_claim` | 人评 `review`。空对象，登记本人接手。 |
| `final_opinion` | 已接手人评。判断，另填 `seen_disposition_revision` 与 `opinion:approve|disapprove`。认可固定当时的提议，不认可保留待答复。 |
| `final_reply` | Dot。判断，另填 `opinion_id` 与 `outcome:upheld|corrected|unresolved`。若为 `corrected`，另给包含模式与判断的完整新 `proposal`。 |
| `final_resolve` | 已接手人评。判断，另填已获答复的异议 `opinion_id`、`seen_disposition_revision` 与 `mode:archive|remediate`，确定同一重点事项的最终处置。 |
| `disposition` | Dot。判断，另填 `mode/handoff_id/receipt:Comment`。终审路径填 `disposition_revision`，由 Dot 关联处置回写评论。普通路径沿通过的送审及维护人签收查原评论。整改还需 `rule_commit/clause_ids/trigger_condition/expected_action/success_criterion`。 |
| `retest` | Dot。判断，另填 `registration_id/seen_revision/status:loaded|triggered|passed|failed`。核同项目、同场景、同目标、有据自然登记及当前整改规则提交。新样本的 `retest_links` 绑定原审计与触发现象。结果须沿已记录的首个触发样本或其补证子登记，核验收节点、实际采用、同版结果，并提供维护人 `receipt:Comment`。 |
| `archive` | Dot。判断与原线程回写 `receipt:Comment`。留档需处置及原卡回写原件，整改需当前处置版本下已达标的复验。 |
| `case_revision` | `curate` 与目标项目 bank 权限。判断，另填 `bank_id/document_id/audit_revision/case_revision/operation_ref/status:pending|failed|completed`。完成需原文 `original_sha256`。有待核的更新时暂停新引用，既有修订和历史引用保留。 |
| `reassign` | 项目人评 `review`。判断，使用部署已登记的新审计身份。原签收与回件留在历史，新任重新签收。 |

三次正式提交使用不同的稳定送审号。同一事项最多三轮，第三轮失败时原子生成唯一 `priority`。其中 `proposal.revision` 是所审终审处置版本，`opinions[]` 保存人工意见及同编号答复，`resolution` 记录最终确认的模式和范围。结果未明时继续原复验；已证失败后可登记新生效提交和复验条件，维持三轮审计历史。

交接记录区分意图、投递及本人签收。可用 `active_handoff_id` 从 `handoffs[]` 找当前项。该项另含 `status:prepared|delivery_unknown|delivered|acknowledged`、`delivery`、`acknowledgement` 与 `pending`。先读原线程再补回已发生的投递或签收。已核的具名交接及服务复验可归档，原业务验收仍按原工作流原件核证。
