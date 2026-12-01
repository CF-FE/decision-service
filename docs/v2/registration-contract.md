# v2 项目登记 HTTP 合同

[主方案](project-decision-rules.md) · [迁移与统计口径](migration-and-cutover.md) · [v1 决策与反馈合同](../api-contract.md)

## 路由和权限

| 方法与路径 | 权限和响应 |
| --- | --- |
| `POST /v2/projects/{project_id}/registrations` | 项目 `register`。保存完整修订，返回 `{"registration": {...}, "duplicate": false}`，相同提交重放返回原修订及 `duplicate: true`。HTTP 200。 |
| `GET /v2/projects/{project_id}/registrations` | 项目 `read`，或本项目执行审计的 `audit`。可选 `scene_id`、`sample_kind`、`feedback_missing`（布尔值，是否有到期未收的应收事件）、`limit`（1 至 100，默认 50）、`cursor`（上页 `next_cursor`）。返回 `{"items": [...], "next_cursor": null, "as_of": "..."}`；结果按首次登记时间及登记号升序，一笔只展示一个最新修订。 |
| `GET /v2/projects/{project_id}/registrations/{registration_id}` | 同列表。省略 `revision` 返回当前修订；正整数 `revision` 可读历史所见。返回单个登记对象。 |
| `GET /v2/projects/{project_id}/metrics?start=…&end=…` | 项目 `read`。可选 `scene_id`、`goal_id`。开始和结束需带时区且开始早于结束，区间左闭右开。 |

授权由服务端按 URL 项目核对，v1 权限不自动给予项目账访问。项目内的 `registration_id` 使用持久、唯一且 URL 安全的标识，推荐 UUID。写入来源取认证的 `caller_scope`。同一登记由该作用域追加，其他来源即使持有登记权限也不能替代它。项目可读者同时持有其他来源的登记摘要。无效字段 400、未认证 401、无项目或操作授权 403、记录或来源关联不可见 404、同号冲突 409，错误使用 v1 的 `error.code` 结构。

## POST 请求

以下为缺证阶段的完整形状。后续修订发送完整快照。未标明可省略的字段须提供；标为可空的值用 JSON null。标识及非空自由文本使用字符串；时间使用带时区的 ISO 8601 字符串，服务归一化为 UTC。

```json
{
  "schema_version": 1,
  "registration_id": "reg-cover-001",
  "revision": 1,
  "scene_id": "cover.internal_review",
  "registered_at": "2026-12-01T09:00:00+08:00",
  "sample_kind": "natural",
  "subject_ref": {"task_id": "10000000-0000-4000-8000-000000000003", "unit_id": "cover-review", "unit_id_source": "adapter"},
  "previous_registration_id": null,
  "rule": {"repository": "CF-FE/project", "commit": "abc123", "clause_ids": ["require-small-preview"]},
  "goal": {"goal_id": "internal-assembly", "criterion": "同版封面获准内部装配"},
  "assignee": "cover-owner",
  "artifact_version": "cover-r1",
  "evidence_refs": ["multica:comment:10000000-0000-4000-8000-000000000004"],
  "missing_evidence": ["同版 160px 样图"],
  "candidates": [{"candidate_id": "adopt", "description": "内部采用", "eligible": false, "reason": "缺少同版样图"}],
  "decision": {"path": "needs_evidence", "selected_candidate_id": null, "decision_id": null, "request_id": null},
  "node": {"node_id": "cover-review-complete", "recheck_at": null, "recheck_condition": "同版内审结束", "reached_at": null, "evidence_refs": []},
  "expected_events": [{"kind": "application", "event_id": "cover.1.application"}, {"kind": "result", "event_id": "cover.1.result"}],
  "feedback": [],
  "application": null,
  "result": null,
  "evidence_ready_at": null,
  "first_effective_action": null,
  "case_refs": [],
  "origin": {"instance_id":"prod","workspace_id":"10000000-0000-4000-8000-000000000001","project_id":"10000000-0000-4000-8000-000000000002","issue_id":"10000000-0000-4000-8000-000000000003","parent_comment_id":"10000000-0000-4000-8000-000000000004"},
  "retest_links": []
}
```

| 字段 | 约束 |
| --- | --- |
| `schema_version` / `revision` | 初版合同 `schema_version: 1`；修订号为正整数。首次修订为 1，其后按序追加。重复修订规范化后同文幂等、异文冲突。 |
| `sample_kind` | `natural` 或 `exercise`。路由归属在项目检查点冻结，v2 只接已归属 v2 的登记。 |
| `subject_ref` / `previous_registration_id` | 原任务、工作单元及 `native` 或 `adapter` 来源。补证产生的新请求使用新登记号并引用上一笔。在同一项目场景内，同一任务、工作单元、目标和样本类型最多只有一个根登记；后续登记沿该线关联。 |
| `rule` / `goal` / `candidates` | 候选 ID 在登记内唯一；reason 可空。使用该请求实际冻结的规则和候选。目标 ID 标识可比的验收范围，相同单元的后续登记沿用事前目标和节点标识。 |
| `decision` | path 为 `needs_evidence`、`blocked`、`rule`、`service`。前两条 selected_candidate_id 为 null；`rule` 指向唯一合法候选；`service` 的建议可空。decision_id 和 request_id 成对提供，仅 service 可关联。初次预登记可先空置，取得 v1 记录后用新修订补齐。 |
| `node` | node_id 为稳定节点标识；recheck_at 可空。reached_at 为验收节点实际到达时刻，可空；达到时附 node.evidence_refs。recheck_at 是追收时间，本身无需改变归窗。 |
| `expected_events` | application / result 各至多一项，提前以稳定 event_id 登记；无应收事件用空数组。 |
| `feedback` | 每类至多一个当前回执指针，结构为 `{"kind":"result","event_id":"cover.1.result","revision":1,"receipt_id":"..."}`。来自对应 v1 事件原响应，需与该登记关联的 v1 决定、来源、项目、原工作单元及应收事件匹配。直选和缺证没有 v1 回执时传空数组。 |
| `application` | 可空。对象为 `{"event_id":"cover.1.application","revision":1,"observed_at":"...","artifact_version":"cover-r1","selection":"recommended","effective_candidate_id":"adopt","evidence_refs":["..."]}`。selection 为 `recommended`、`other` 或 `unknown`；effective_candidate_id 可空。 |
| `result` | 可空。对象为 `{"event_id":"cover.1.result","revision":1,"observed_at":"...","goal_id":"internal-assembly","artifact_version":"cover-r1","outcome":"met","evidence_refs":["..."]}`。outcome 为 `met`、`not_met`、`pending` 或 `unknown`。明确结论须有同版、同目标和已到节点的原件引用。 |
| `evidence_ready_at` / `first_effective_action` | 均可空。后者形状为 `{"occurred_at":"...","evidence_refs":["..."]}`。统计只使用同一明确证据区间。 |
| `case_refs` | 可为空数组。元素为 `{"bank_id":"...","document_id":"...","audit_id":"...","audit_revision":1,"case_revision":1,"original_sha256":"<原文 SHA-256>","evidence_refs":["..."],"applied_effect":"调整了哪项候选或核验"}`。来源须有 bank 权限；执行方核对现行有效审计修订后记录引用。首次登记时服务校验审计归属、结论版本、已完成的案例修订和原文摘要。历史引用保留，新的有效性核验在使用时完成。项目读者仅获得其当前可读 bank 的案例引用。 |
| `origin` | 可省略，默认 null。执行方从已核验的 Multica 原线程取得 `instance_id` 和工作区、项目、Issue、父评论的原生 UUID。四个 UUID 使用带连字符的小写格式，`project_id` 与路由项目一致，`issue_id` 与 `subject_ref.task_id` 一致。卡号如 CLOU-200 可作为展示标签或普通证据引用。省略 `origin` 时仍可登记通用任务或引用普通证据。 |
| `retest_links` | 可省略，默认空数组。元素为 `{"audit_id":"...","triggered":true,"evidence_refs":["..."]}`。同一快照内审计号唯一，已触发须附现场证据。仅声明当时观测到的复验关系，审计端独立核对原审计和原件。 |

v1 evaluate 请求须用对应项目和调用身份，`subject_ref` 至少匹配 task_id、unit_id、unit_id_source。服务端核对决定所属 scope、项目、冻结 bank 授权、请求及原工作单元，再核对 v1 回执关联。登记投影只发布上表字段及有限回执信息。对 v1 原记录的读取和反馈仍按原授权。origin、retest_links、规则、目标、现场、候选、期望事件标识和案例引用按首次修订冻结；补证改变快照时开新登记并关联原登记。反馈观察和节点证据沿原登记追加。

GET 的单个登记对象为规范化后的请求字段，加 `project_id`、服务写入时间 `received_at`、`accepted_feedback` 和 `outstanding_events`。前者每项为请求 feedback 指针加 `is_current`，反映 v1 事件当前修订；后者每项为 `{"kind":"result","event_id":"...","due":true}`，列应收但未确认的事件。缺证、阻止和直选路径以有原件的项目 application/result 销相应欠项；服务路径等待 v1 回执。现有 v1 关联的固定字段建立后保持稳定。写入权限覆盖项目方已授权的披露摘要；请勿提交原始素材、密钥或跨项目的受限正文。

源端可先提交新版原生观察，再补同修订的 v1 回执指针。此时旧指针从最新投影移除，保留在历史登记修订，欠项恢复可见。等 v1 接收并读回后，追加登记修订完成对账。

## 指标响应

```json
{
  "project_id": "p",
  "start": "2026-12-01T00:00:00Z",
  "end": "2026-12-02T00:00:00Z",
  "as_of": "2026-12-02T10:00:00Z",
  "scope": "synced_registrations",
  "groups": [{
    "scene_id": "cover.internal_review",
    "goal_id": "internal-assembly",
    "rule_commits": ["abc123"],
    "due": 10,
    "pending": 8,
    "unknown_node": 0,
    "target_attainment": {"numerator": 2, "denominator": 2, "rate": 1.0},
    "result_coverage": {"numerator": 2, "denominator": 10, "rate": 0.2},
    "selection": {"recommended": 2, "other": 0, "unknown": 8},
    "efficiency": {"sample_count": 2, "median_seconds": 25.0}
  }]
}
```

无样本时 rate 或 median_seconds 为 null。按自然单元、场景和目标归并，不因补证分支、版本修订或重试扩张分母。由同一单元最早带有明确节点时间的登记及其有效修订确定窗口；迟到的结果更新原窗。已知实际采用版本时，只计该版本的验收结论。未核实节点单列，按首次登记时间放入查询窗口用于暴露缺口。统计只覆盖已同步登记；宿主本地未同步总量由项目侧核对，服务端无法从空表推断。
