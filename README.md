# Decision Service · 决策召回与经验沉淀

Decision Service 帮助项目召回历史决定和反例，比较本轮合法选项，再把实际采用、执行结果与独立核验沉淀为下次可查的经验。[隔离验收与权限边界](docs/outcome-feedback.md#决策召回与经验沉淀)。Guard 统一管理授权账本。推荐与实际采用分别记录，用量仅附实测值，缺失留空。项目负责人发布规则，执行方在原工作流行动，指定验收人沿原卡签认。

| 能力 | 什么时候使用 | 入口 |
| --- | --- | --- |
| **v1 有限判断与反馈** | 比较当前获准的几种做法或回答明确的是非题。常用预设是下一步动作 `workflow_next_action` 和 Herdr 角色的模型及推理强度 `role_model_selection`。可按需召回获准的 Hindsight 经验 | HTTP `/v1/…` 或 MCP `evaluate_decision`、`get_decision`、`record_decision_feedback`。[v1 公共合同](docs/api-contract.md) · [调用 Skill](skill/decision-service/SKILL.md) |
| **v2 项目规则、登记与审计** | 先按已发布的项目规则核证据、筛候选，必要时再调用 v1。把当时规则、实际采用、结果和原卡证据留在项目账，支持 Web 意见、审计和后续复验 | HTTP `/v2/…`、获准的 v2 MCP 工具及 Web 工作台。[项目规则](docs/v2/project-decision-rules.md#按项目和场景加载规则) · [登记合同](docs/v2/registration-contract.md) · [审计合同](docs/v2/audit-contract.md) |

- **项目负责人**从[规则的维护与发布](docs/v2/project-decision-rules.md#规则的维护与发布)开始，确认项目、场景、维护人、生效分支和执行入口。Herdr 仍由原适配器应用下一步或模型配置，并从原检查点续办反馈。[Herdr 跨仓联调](docs/development.md#herdr-跨仓联调)
- **审阅人**使用项目 Web 身份打开部署方提供的 `/review`。工作台有「决策登记」「审计与重点」「已归档」三个入口。当前项目登记默认看最近七天，超过七天的记录可在全局归档按有权项目找回，未办审计继续留在审计页。在当前或归档登记的详情中可原地打开关联审计，按所见登记修订和权限办理。[Web 交互说明](docs/v2/web-review-archive-ux.md)
- **工程维护人**从[本地运行与隔离验证](docs/development.md)开始。服务路径为 `/health`、`/mcp`、`/review`、`/v1/…` 和 `/v2/…`。HTTPS 反向代理可按部署模板加统一前缀。本地 Codex 和私有云端插件沿既有 OAuth 连接安装，MCP 工具按身份发现。[本地与云端插件](docs/plugin-installation.md#v1-与-v2-工具发现) · [部署与回退清单](docs/v2/deployment-runbook.md)

## 部署架构

```mermaid
flowchart TB
    Project["项目仓库"] -->|"规则"| Runner["执行端 / Herdr"]
    Reviewer["Web 审阅人"] -->|"项目身份"| Edge["Caddy HTTPS"]
    Runner -->|"原调用身份"| Edge
    Dot["云端 Dot 原计划"] -->|"审计 OAuth"| Edge

    subgraph Entry["Vultr 公网入口"]
        Edge --> Forward["私网转发"]
    end

    subgraph Host["jp-vps"]
        API["Decision Service<br/>HTTP · MCP · Web"] --> DB[("SQLite 账本")]
        Gateway["Multica MCP 网关"]
        Mail["Task Mailbox"]
        Knowledge["Hindsight MCP 网关"]
        Handoff["T5 签收与对账"] -.->|"只读审批"| DB
        Guard["Guard 引用同步"] --> DB
        Directory["目录同步"] -->|"项目与任命"| API
    end

    Forward --> API
    Forward --> Gateway
    Forward --> Mail
    Forward --> Knowledge
    Handoff -.->|"受管 OAuth"| Edge
    Win["Win-work 本地调用"] -->|"SSH 隧道"| API
    Directory -->|"只读同步"| Native["Multica<br/>原卡与 Run"]
    API -.-> Upstream["按需调用上游"]
    Upstream -.->|"有限判断"| Model["OpenAI Decisions API"]
    Upstream -.->|"私网召回"| Memory["Hindsight 受限 reader"]
    Knowledge -.->|"受限 SSH"| WinMemory["Win-work Hindsight"]
    Mail -.->|"平台观测"| PG["Win-work PostgreSQL"]
    Gateway -.->|"查证与回程"| Native
```

目录同步以只读身份核对 Multica 项目与任命。服务端逐项目核验 `read`、`register`、`review`、`audit` 等权限。v1 的决定和反馈归原调用作用域，v2 只关联获准披露的摘要和回执。调用方经服务访问 SQLite，业务原件留在原工作流。Hindsight reader 使用独立凭据，按获准 bank 召回或精确读回。案例写入由有权的项目知识维护流程办理。[身份与部署边界](docs/v2/deployment-runbook.md#宿主路由和凭据边界) · [Hindsight 私网 reader](docs/v2/hindsight-private-reader.md) · [上游服务接入](docs/provider-integration.md)

## 一笔项目决策怎样走完

```mermaid
flowchart TD
    Start["原任务：项目、场景、工作单元"] --> Binding{"有生效的 v2 绑定？"}
    Binding -->|"无"| Legacy["route=legacy：沿原工作流"]
    Binding -->|"有"| Freeze["加载规则，核对现场<br/>本地冻结登记并排队同步"]
    Freeze --> Choose{"证据与合法候选"}
    Choose -->|"缺证"| Hold["登记缺项，补证后关联原登记"]
    Choose -->|"无合法候选"| Block["登记阻止，交负责人重拟"]
    Choose -->|"规则确定"| Apply["原工作流执行与签认"]
    Choose -->|"需有限比较"| Suggest["固定 request_id 调用 v1<br/>按需召回获准经验"]
    Suggest -->|"修订关联服务建议"| Apply
    Apply --> Result["回传实际采用和同版结果"]
    Freeze -.->|"同步后可复核"| Review["Web 意见或 Dot 选案"]
    Result -.->|"到期欠项"| Follow["Dot 凭权限追查原卡与具名回件"]
    Review -.->|"按审计需要"| Follow
    Follow -.->|"整改生效且新任务适用"| Retest["自然复验，关联原审计"]
```

例如，某项目要求封面以内审指定尺寸核对关键内容。缺同版实测时先登记补证。有实测且未达标时按项目规则排除采用。若退修是唯一合法动作，直接记录规则结论。若所有候选均被排除，登记阻止并交负责人重拟。适用尺寸和达标条件由项目规则确定。

需比较时，本地先冻结登记和 `request_id`，可预同步登记，取得建议后按修订关联。原工作流按已生效的规则和授权继续，待传项留在本地检查点。虚线表示按授权和现场条件触发的复核、跟进和复验。反馈回包未知时先读回原事件，再按需沿原号补传。[结果回收与恢复](docs/outcome-feedback.md) · [含正式送审、重点处置与复验的详细流程图](docs/v2/project-decision-rules.md)

## 最小本地验证

准备 Python 3.11+、`uv` 和 `curl`，在仓库根目录执行。示例使用临时 SQLite、仅回环监听和虚拟凭据。单一候选可直接确定，跳过召回，无需上游 API 密钥。

```sh
uv sync --locked --no-cache --python 3.11
decision_dev_dir="$(mktemp -d)"
cat > "$decision_dev_dir/config.json" <<EOF_CONFIG
{
  "db_path": "$decision_dev_dir/decision.sqlite3",
  "callers": {
    "local-test-only": {"caller_scope": "local-test", "project_ids": ["demo"], "bank_ids": []}
  },
  "service_bank_ids": [],
  "default_banks": {}
}
EOF_CONFIG
DECISION_SERVICE_CONFIG="$decision_dev_dir/config.json" \
DECISION_SERVICE_OPENAI_API_KEY= DECISION_SERVICE_HINDSIGHT_API_KEY= \
.venv/bin/python -m uvicorn decision_service.app:create_app \
  --factory --host 127.0.0.1 --port 8765 --workers 1 --no-access-log
```

在另一个终端检查健康、提交一次判断并按原请求读回。

```sh
curl -fsS http://127.0.0.1:8765/health
curl -fsS http://127.0.0.1:8765/v1/decisions/evaluate \
  -H 'Authorization: Bearer local-test-only' -H 'Content-Type: application/json' \
  -d '{"schema_version":1,"request_id":"demo-1","project_id":"demo","kind":"choice","question":"继续到下一步？","context":{},"recall":"skip","choices":[{"candidate_id":"continue","description":"继续","parameters":{"step":"next"}}]}'
curl -fsS 'http://127.0.0.1:8765/v1/decisions?request_id=demo-1' \
  -H 'Authorization: Bearer local-test-only'
```

两次响应应显示同一个 `decision_id`，所选候选为 `continue`。在启动终端按 Ctrl+C 停止服务，按需清理临时目录。其余接口、隔离测试及浏览器联验见 [本地开发](docs/development.md) · [v2 验证](docs/v2/local-verification.md#浏览器联验)。

## 部署与验收

- 2026-12-23 起，服务发布、目录同步和账本备份在 jp-vps 执行。Vultr 保留公网入口和转发。见[跨主机切换与回退](docs/v2/deployment-runbook.md#跨主机切换与回退)。

- v1 判断与反馈、v2 登记和 Web 复核均有部署及验证记录。隔离环境回归、生产只读、原计划执行和原卡业务验收各自留证。受管写入按授权范围和窗口开放，签收以原计划回执与原意见事件核对。[部署与回退清单](docs/v2/deployment-runbook.md) · [Dot 巡查与接续](docs/v2/dot-worker.md) · [受管签收验收](docs/v2/dot-mcp-poll-feasibility.md#里程碑与反证)
- 业务派发、撤回、状态迁移和验收沿原工作流授权。进展和结果以 Multica 原 Issue 及具名原件为准。[迁移、统计与回退](docs/v2/migration-and-cutover.md)

## 历史与其他文档

- v1 的协议、Herdr 和结果回收。[v1 架构](docs/architecture.md) · [结果及反馈语义](docs/outcome-feedback.md) · [实现分工与阶段路线](docs/implementation-plan.md) · [路线图](docs/roadmap.md)
- 生产取证和试点。[历史运行证据与待验证事项](docs/evidence-and-open-questions.md) · [Hindsight 集成](docs/hindsight-integration.md) · [上游拒答与能力边界](docs/hindsight-decision-models.md)
- 决策过程。[讨论记录](docs/discussion-record.md) · [ADR-001 共享服务](docs/decisions/001-shared-decision-service.md) · [ADR-002 首版与 SQLite](docs/decisions/002-mvp-deliverables-and-sqlite.md) · [ADR-003 v2 审计草案](docs/decisions/003-project-decision-audit-loop.md) · [ADR-004 受管轮询草案](docs/decisions/004-managed-dot-poll-mcp.md)

### T5 标准请示有效范围

经办身份可用 get_t5_enrollment 查询原卡对应的 project_id、workspace_id、instance_id。只有在该项目同时获 approval_open 和 approval_read 时才返回最小经办范围。项目不明、试点、排除、无核证资格或不可核实的配置均不放行。该查询不签发业务批准。

宿主通过 t5_relay_policy_file 指向受保护的原登记，不能和内联 t5_relay、分类或工作区规则叠加。仅通过受管切换入口在原路由锁内更新，先阻止旧投影写入，再更换登记。工作区继承需可信 formal 分类及已授权工作区规则，不能凭项目名称或负责人继承。新增工作区仍需独立身份、正式审批来源和巡查停写证明。原 G8 逐事项核证职责不变。

### T5.6 工作区委托

T5.5 的 formal 条件只适用于旧 workspaces 规则。新版 t5_relay_policy_file 顶层 workspace_relays 按工作区 UUID 标识单独委托，项目用途不参与判断。原显式登记和禁用优先。核对受信实例、成员和当前经办身份后，get_t5_enrollment 返回 delegation_id 和 eligible_after。工作区标准请求和原资格摘要同事务保存到 v2_approval_requests 与 v2_t5_workspace_approvals。G8 专用原连接 get_approval_connection 支持同时传 workspace_id 与 project_id。仅核证该范围内的逐笔原决定。工作区专用新客户端可用 t5_workspace_only，不需项目列表。旧试点不增加写权。原卡和成员权限缺失时停止，沿原号核查，禁止从信箱推导权限。
