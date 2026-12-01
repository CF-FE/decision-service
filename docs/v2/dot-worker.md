# 云端 Dot 审计巡查接入

[项目规则及审计主方案](project-decision-rules.md) · [MCP 能力](mcp-capabilities.md) · [登记合同](registration-contract.md)

在现有定时计划的受管运行器中安装同一版 Decision Service，给原 Dot 调用身份分别配置两条 Streamable HTTP MCP 连接。Decision Service 对试点项目授予 `read`、`audit`，并将该身份登记为实际承接者。Multica 网关的原生发送账号和获准工作区、项目须与审计登记的原件相符。准备交接时将原父评论、具名目标、动作和版本冻结，保存 UUID 交接号及原正文。正文包含维护人需回复的精确签收格式。

由宿主秘密注入 `DECISION_DOT_TOKEN` 和 `MULTICA_DOT_TOKEN`。连接使用该角色各自获准的凭据。工作时段和休息时段的计划共用私有持久状态文件，复用同一宿主的排他锁。已有运行号可通过 `--run-id` 传入。省略时由程序为本轮生成 UUID。

```sh
python -m decision_service.dot_poll \
  --decision-url 'https://decision.example.invalid/mcp' \
  --multica-url 'https://multica-gateway.example.invalid/mcp' \
  --caller-scope 'registered-dot-scope' \
  --multica-member-id '00000000-0000-0000-0000-000000000001' \
  --project-id '00000000-0000-0000-0000-000000000002' \
  --state '/path/to/private/dot-audit.sqlite3'
```

程序完成以下工作。

1. 分页读取 `list_v2_audits(assigned_to_me=true, pending_only=true)` 及 `list_v2_registrations(feedback_missing=true)`。审计页完整时，区分待签收和已签未完。关闭的审计收到尚未处理的意见时，沿原件继续。到期欠项保留登记号、修订、应收项、责任人及复查条件。
2. 调用 `get_v2_audit` 核对具名承接与最新修订，按原操作号显式签收。已有交接先读完整原线程，再用 `reply_issue_thread` 原 UUID 对账或发件。使用 `read_issue_thread` 核对原评论、具名作者、原父评论、正文、目标和版本。回包未知时下一次调用沿原 UUID，由网关的原生幂等台账认领或对账。
3. 只接受目标本人在原投递评论下的明确签收。首行按下方格式填写，第二行可补说明。以评论 ID 和评论修订构造稳定操作号，调用 `advance_v2_audit` 回填并读回。第三方回复、不同版本、原生排队、启动、投递评论均保持各自的状态。具名维护人的后续材料以原件引用交有权 Dot 判断。
4. 以 `record_v2_poll` 同步本轮两项分页是否查全及原卡待核计数。中断的原记录保留，下轮沿原运行号补同步。进程异常退出时，恢复会区分同一运行号续跑和新一轮接手。查全时间只用于查证，下轮继续扫描未办事项。巡查结果里有 `unconfirmed_poll_reports` 时，服务端可能仍显示上一份已确认报告。

```text
audit-handoff-accepted {"handoff_id":"<交接 UUID>","action":"<冻结的动作 ID>","version":"<冻结版本>","next_step":"<具名接手后的下一步>"}
```

Dot 处理 `needs_judgment`、`needs_evidence` 及需要人判断的逾期项。沿所见版本核异议、补证、复验或拟定处置，并用 `advance_v2_audit` 追加核准的操作。业务结果和质量签认沿原调用方和原工作流回传。普通 Multica 和信箱巡查按各自的回执统计。

### 到期反馈的原卡核对

程序只读取登记的 `origin`，从完整线程确认已登记的原生评论及父链。普通 `multica:comment:<评论 UUID>` 或带评论锚点的原卡链接可定位原件，输出原生作者及实际评论修订，供 Dot 核查动作和版本。未登记来源、线程被截断、原件在其他分支时，保留具名责任人、复查条件与稳定追收号。

支持自动判断绑定的版本化引用形如 `multica:<Issue UUID>#comment-<评论 UUID>@<评论修订>`。将引用放在对应的 `node.evidence_refs`、`application.evidence_refs` 或 `result.evidence_refs`；登记责任人的 `assignee` 形式为 `agent:<原生 UUID>` 或 `member:<原生 UUID>`。被引用的评论首行可追加以下机器标记，普通正文可放在后续行。

```text
decision-feedback-evidence {"registration_id":"reg-cover-001","kind":"application","node_id":"cover-review-complete","artifact_version":"cover-r1","event_id":"cover.1.application"}
```

`kind` 为 `node`、`application` 或 `result`，节点标记的 `event_id` 用 `null`。只有节点以及本次到期事件的评论均核实作者、修订、节点和产物版本，且服务读回仍欠本次回执时，程序才为该追收号建立或续用样本审计。后续由有权 Dot 审阅，并由原身份处理采用、结果或验收。

如当前云端定时入口无法提供持续可达的执行器、私有持久状态或两份原身份凭据，先记录实际缺项。用一张获准的原卡验证无在途 Run 的投递、掉线后读回、目标本人签收、分页完成报告与 Web 可读记录，再纳入已生效计划。
