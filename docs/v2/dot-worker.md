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
4. 以 `record_v2_poll` 同步本轮分页完成状态和原卡待核计数。程序在标准输出保留各项目的扫描结果。只要有项目分页未查全、有 `unconfirmed_poll_reports`，或工作区项目发现不完整，本轮退出码就是 1。完整空扫描与已确认的完整运行重放均退出 0。待补证、待人工判断或等待原卡回件属于业务状态，分页和报告确认通过时仍退出 0。

两种重试沿不同的运行号规则。

- **原号补报或恢复中断进程。** 保留相同 `--state` 和 `--run-id`。尚未结束的运行从第一页重新扫描。已经结束的运行只补发原报告，服务端按项目、执行主体和原运行号对账。若原报告两项分页均完成，补报读回成功后可退出 0。
- **重新扫描已结束的不完整运行。** 继续使用同一个 `--state`，传入新的 `--run-id`，或省略该参数生成新号。新运行扫描当前分页，同时尝试补发旧报告。用旧号运行只能确认旧报告，不会把旧的不完整记录改为完整，仍退出 1。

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

### 已执行但缺独立核验的到期追收

原工作时段和休息时段各沿原计划、原 OAuth 和原项目范围办理。用 `run_v2_poll` 的 `mode: "preview"`、`view: "projects"` 查获准项目，再对每个项目用 `view: "feedback"` 分页。空页带游标时继续，直到 `next_cursor` 为空。页内 `outstanding_events` 为普通回执欠项，可选的 `due_outcome` 表示有实际执行，复查时间或验收节点已到，冻结目标的独立核验仍为 `pending`。`due_outcome.registration_revision` 指向冻结目标的登记修订，外层 `revision` 是当前登记修订。原逐项 `list_v2_registrations` 入口可传 `feedback_missing: true` 与 `include_due_outcome: true` 查同一并集。两类欠项可同属一笔登记，分别留痕。

1. 沿原卡核登记、真实执行、产物版本、冻结标准、复查时点和事前指定核验人。已有匹配的具名核验时，只请原登记负责人按同一登记和原核验事件补传，通过项目原入口读回。尚无有效核验时，沿同一原线程请事前指定的独审人核验这次执行。身份、版本或来源无法确认时，保留缺项，记录查不到的证据和原因。
2. 工作和休息计划用同一原线程对账。对同一项目、登记、实际执行和冻结目标，先查已有追收、在途独审及本轮前的原回件，再决定是否发一次跟进。已有确认或在途就沿原号续查。掉线或发送回包不明，先读原线程和原操作回执，避免按下一轮计划新建同一事项。
3. 有效独立核验回传当前结果后，读回结果状态和观察修订。`met`（达成）和 `not_met`（未达成）都能销掉本项追收。业务结论仍按目标验收。仅查到原卡回复、制作方自测、普通结果、审计签收或计划输出时，继续等待原结果账本确认。复查仍未完成、证据冲突或无法判定时保留缺项。

先用当前工具合同或部署回执确认连接支持这项追收。服务还未提供此字段时，可手工读原登记详情和原线程，逐项核对已执行、复查到期及独立核验条件。仅对实际核过的范围回报，空的旧反馈页只覆盖普通回执欠项。缺工具版本、项目目录、分页、原卡访问或具名原件时，明确记录尚未覆盖的项目和范围。

每轮在原计划回程记录原计划标识、实际触发引用、读完页数、扫描覆盖，以及按原登记去重的到期数、有原件待补传数、待独审数、无法读取数和已入账核销数。确定平台未提供独立 Run ID 时保留原通知。更新计划后分别读回工作和休息两条生效规则，各取一次真实后台运行记录后核对。同一缺项跨时段连续出现时，原线程应只有一次交办，两轮回程各自反映实际查到的状态。

### 工作区自动接入和项目专属审计员

运维在 Decision Service 托管配置中维护 `workspace_audit`。配置字段是 Multica 原生 `workspace_id`、现有原 GitHub `oauth_principal`、它绑定的 `default_scope` 和目录文件的 `directory_path`。默认 30 分钟内的完整目录有效。Decision Service 只依据完整目录内的项目 UUID 授予原 OAuth 身份 v2 审计读取和办理权限。本地插件和云端插件沿同一 GitHub 登录适用；同名程序令牌沿已有权限运行。Web 人工审阅、v1 推理和回传、登记人业务写入及 Hindsight 沿各自原授权。

托管主机使用 `deploy/decision-service-workspace-directory.service` 和同名 `.timer`。运维根据已核验的 Multica 网关配置填写 `/etc/decision-service/workspace-directory.env` 中的 `MULTICA_DIRECTORY_ORIGIN`、`MULTICA_DIRECTORY_WORKSPACE_ID` 和 `MULTICA_DIRECTORY_EXPECTED_USER_ID`。将配套 `.sysusers` 作为 `/etc/sysusers.d/decision-service-workspace-directory.conf` 安装并运行 `systemd-sysusers`，创建专用非 root 同步账号。对于已核验的受管私网 HTTP 原点，另设 `MULTICA_DIRECTORY_HTTP_OPTION=--allow-private-http`。定时器每五分钟以单独注入的原生目录读取凭据在每次刷新核对原生 `/api/me` 身份和工作区 UUID，再执行两次完整分页，核对总量和 UUID 后原子刷新 `/var/lib/decision-service-directory/v2-workspace-directory.json`。目录读取凭据仅交给同步进程，服务日志记录成功或失败及完成时间。暂时失败时沿上一份完整、未过期快照运行。目录过期时暂停工作区派生授权，恢复后自动继续。项目移除后，下一份成功快照撤销其派生授权。改名和同名均沿 UUID 区分。主机运维可以用 `systemctl start decision-service-workspace-directory.service` 立即刷新，再用 `journalctl -u decision-service-workspace-directory.service` 和 `systemctl list-timers decision-service-workspace-directory.timer` 核对。

Dot 每轮先用相同 OAuth 身份调用 `list_v2_audit_projects`，逐个 UUID 调用原七项工具。运行器能取得该身份的受管访问令牌和 Multica 凭据时，可在上方命令中用 `--all-assigned-projects` 取代固定的 `--project-id`。云端连接用已有 OAuth 续期机制。目录不可用时，项目清单以 `workspace_directory.status=unavailable` 标明工作区部分未查全，仍返回该调用方已获准的显式项目。脚本完成这些项目后保留各自的报告，以非零退出码标明本轮工作区巡查不完整。目录恢复后按当前有效项目继续。原项目固定模式仍可用于专属 Bot 和隔离验收。

### 原生 Agent 负责人登记授权

同步器用同一凭据和双次完整分页校验原生 `created_at`、`lead_type` 和 `lead_id`，另写 `v2-workspace-directory-appointments.json`。两份文件的工作区、来源主体、刷新时间及项目名录须一致。同步器在读取上游期间保留仍有效的上一份快照，失败后清除任命快照，超期也暂停派生登记授权。遇到暂时拒绝的登记可以在刷新成功后用原操作 ID 重试。Dot 的巡查仍可使用其有效的项目名录。

服务操作员在 `workspace_registration` 配置中指定 `workspace_id`、`source_user_id`、`directory_path`（原名录路径）、带时区的切换边界 `active_after`、显式纳入的既有项目 `existing_projects` 和本轮排除的既有项目 `excluded_projects`。自动范围是显式纳入的项目和原生创建时间严格晚于边界的项目，排除项目持续按 UUID 排除。`max_age_seconds` 默认 600。先部署支持任命快照的同步器并验证完整快照，再启用策略。切换时在同一配置更新内移交已确认的临时 `register`，保留独立人工授权。轮换项目负责人以刷新后的原生 Agent UUID 为准，只有匹配独立 `multica-agent-<UUID>` 程序身份才派生 v2 `register`。Web、OAuth、v1 项目和 bank 权限沿用既有授权。

操作员可在服务有效配置及凭据环境下调用 `Settings.from_env().workspace_registration_state()` 查看各项目状态和已授予的身份；对应程序身份可通过 `GET /v2/projects` 核对自己的 `register`。若需回退，先在配置锁内移除 `workspace_registration` 并按上线记录恢复经确认的临时授权，再切回上一发布和同步器单元。已登记数据留在原账本，无需回退数据库。

项目负责人确认专属 Bot 后，由 Decision Service 托管配置维护人将它的独立调用主体加入 `workspace_audit.overrides`，键为原生项目 UUID。专属路由按目录成员资格生效。为新 Bot 配置独立程序凭据和 `v1_enabled: false`，`project_ids`、`bank_ids` 和 `v2_grants` 可留空，审计授权由该覆盖授予。原来授权给其他业务的凭据继续沿原规则使用。原有 `v2_auditors` 专属指派与静态授权继续有效。项目从默认切至专属后，新审计交专属 Bot。未指派的旧审计由有效 Bot 首次签收时原子登记。有旧接收者的在途审计由该项目的复核人使用既有 `reassign` 操作改派，沿同一审计号和冻结交接号继续，原意见和各次签收保留。接任者核对已知的原线程投递；回包不明且当前 Multica 发送身份与冻结发送者不同的，保留欠项并请原发送者核证。
