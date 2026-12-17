# Decision Service 插件安装

云端和本地包共用 [Decision Service Skill](../skill/decision-service/SKILL.md)，通过同一 Streamable HTTP MCP 入口连接服务。三个 v1 工具沿用 [REST v1](api-contract.md) 的身份、权限和记录。v2 工具由服务根据调用者已有项目授权发现，插件包更新 Skill 与版本。

使用部署方已验证的完整 MCP URL。云端 App 和本地 Codex 分别完成 Decision Service 的原生 OAuth 授权。程序接入使用单独发放的 caller 凭据。

## 本地 Codex

从仓库根目录生成一个新的、可长期保留的本地 marketplace 目录。用实际已验证地址替换示例的 `MCP_URL`，并将 `MARKETPLACE_DIR` 设置为仓库外的新目录。

```sh
rtk proxy .venv/bin/python plugin/package_plugin.py local \
  --mcp-url "$MCP_URL" --output "$MARKETPLACE_DIR"
rtk proxy codex plugin marketplace add "$MARKETPLACE_DIR"
rtk proxy codex plugin add decision-service@cf-fe-decision-local
rtk proxy codex plugin list --marketplace cf-fe-decision-local --json
rtk proxy codex mcp login decision-service
```

本地包使用 Codex 兼容 manifest 和 `.mcp.json`。默认使用 Codex 的 OAuth 凭据存储。完成登录后，在新开的本地 Desktop 会话和 CLI 分别检查 `decision-service` 工具，并按获准的 `request_id` 运行一次 `get_decision`。CLI 安装回执、工具发现和查询结果分别核对。参见 [Codex 插件命令](https://learn.chatgpt.com/docs/developer-commands) 和 [Codex MCP 配置](https://learn.chatgpt.com/docs/extend/mcp)。

从已推送并核对的远端 `main` 提交打包。更新已安装的本地插件时，将同次构建的 manifest 和 Skill 同步到原注册 marketplace 源目录，再运行 `rtk proxy codex plugin add decision-service@cf-fe-decision-local --json`。沿用原 MCP URL、连接配置和 OAuth 登录，读回安装版本并核对 Skill 哈希。打开新会话后核对工具；仅在原连接明确要求登录时，通过该连接完成 OAuth。

对已有安全凭据注入的本地调用进程，可用 `--auth bearer` 构建环境变量版本。进程从 `DECISION_SERVICE_MCP_TOKEN` 读取 caller token。该版本的安装验证限于实际获得变量的进程。

## 私有云端插件

1. 部署方验证 HTTPS MCP 入口、OAuth 发现和允许身份。公子在 ChatGPT 打开 **插件 → ＋ → 添加自定义 MCP 服务器**，使用已验证入口和 OAuth 方式，选择 **创建为插件**。在详情页完成账号安装，并按宿主提示授权。
2. 从原生插件读取已创建的 plugin ID、当前 release ID、`.codex-plugin/plugin.json` 和 `.app.json`。确认实际 App ID 和当前发布归属，然后生成 Skill 更新包。使用 Plugin Creator 的更新入口和原 release ID 应用补丁。
3. 重新读取同一个插件，核对 App ID、连接及 Skill。用目标云端会话选择插件，发现工具后执行一次获准的 `get_decision`，并核对源记录。

```sh
rtk proxy .venv/bin/python plugin/package_plugin.py cloud-skill \
  --native-manifest "$NATIVE_MANIFEST" --native-app "$NATIVE_APP" \
  --output "$ARCHIVE_PATH"
```

这个 ZIP 用于更新同一原生插件，引用原有 `.app.json`。首次挂载 Skill 及后续更新都应从当前发布读取 manifest。兼容清单中的 `./skills` 和 `./skills/` 都可用于打包，已有路径原样保留。Task Mailbox 已在同一账号验证过原生 App 路径，其初版直接打包的 MCP 插件曾显示为仅限桌面。参见 [原生创建步骤](https://developers.openai.com/plugins/build/plugins#create-and-test-a-plugin-locally-with-an-mcp-server) 和 [Task Mailbox 接入记录](https://github.com/ghyghoo8/create-network-sh/blob/main/fastmcp/task-mailbox/clients/README.md)。

服务部署并通过 MCP 握手后，更新已安装的原生私有插件。用 Plugin Creator 读取该插件的当前发布和 App 绑定，从同一远端 `main` 提交生成 ZIP，以当前 release ID 为并发保护写回同一插件。读回新 release、Skill 和 App ID，核实旧连接和私有范围。

原生连接的工具目录由 MCP 发现。若新工具尚未显示，在 [ChatGPT 插件页](https://chatgpt.com/plugins) 打开原 **Decision Service Cloud** 的自定义 MCP 连接并选择 **Refresh**。核对刷新后显示的工具清单，在新会话中选择同一插件。若宿主提示重新授权，使用该原生连接的 OAuth。项目 Web 会话凭据供 Web 使用。[OpenAI 的工具目录刷新步骤](https://developers.openai.com/apps-sdk/deploy/connect-chatgpt#refresh-metadata)

## v1 与 v2 工具发现

| 调用身份 | 可发现工具 |
| --- | --- |
| 已有 v1 授权 | `evaluate_decision`、`get_decision`、`record_decision_feedback`。 |
| 至少一个项目具有 `read` 或 `audit` | `list_v2_registrations`、`get_v2_registration`、`list_v2_audits`、`get_v2_audit`。 |
| 至少一个项目具有 `audit` 或 `review` | `open_v2_audit`、`advance_v2_audit`。具有 `curate` 的身份也可发现 `advance_v2_audit`。 |
| 至少一个项目具有 `audit` | `record_v2_poll`。 |
| 启用工作区目录后，已登记的默认审计员、项目覆盖身份或现任显式审计员 | `list_v2_audit_projects`。该只读工具按调用身份返回有效项目 UUID。使用工作区目录的审计身份可调用上述七项 v2 项目工具，实际权限逐项目检查。 |
| 启用受管巡查后，原获准的工作区审计 OAuth 身份 | `run_v2_poll`。同一工具提供只读 `preview`、原票 `status`，以及需单独启用的 `prepare`、`execute`。执行按认证主体、项目与冻结意见范围核权。 |

工具发现根据连接身份的权限返回。调用时服务逐项目核验动作权限；审批和数据可见范围以服务端配置为准。用获准的原生连接在新会话分别调用 v1 的 `get_decision` 和 v2 的 `list_v2_registrations` 或 `list_v2_audits`，只记录所查项目、范围、结果和限制。对仅有 v1 授权的连接，三个 v1 工具为预期目录。

工作区审计接入后，原 OAuth 身份的预期目录为 3 个 v1 和 8 个 v2 工具。先在新的本地 MCP 握手验证 `list_v2_audit_projects`，按照返回的项目 UUID 分别核对只读登记。云端在服务上线和 Skill 更新完成后刷新原连接一次，再开新会话重复核对。目录不可用时继续已返回的显式项目，按 [Dot 定时巡查](v2/dot-worker.md#工作区自动接入和项目专属审计员)记录失败并等待下一次轮询。

受管巡查上线后，原工作区审计 OAuth 身份的预期目录为 3 个 v1 和 9 个 v2 工具。插件发布验收使用新 MCP 握手核对目录，用 `run_v2_poll` 的 `preview` 模式只读核项目、待办或反馈欠项；已有获准票据时可读取 `status`。原 CLI 巡查继续需要宿主两份凭据、共享私有状态和真实调度运行号。服务生成的 `poll_id` 关联有限意见签收，计划 ID 和实际平台运行证据各自保留。

已启用受管签收的原计划应先持久留存 `prepare` 返回的 `poll_id`。准备回包不明时，可使用原已留存的 `idempotency_key` 及同一输入重新读取；执行回包不明先按原 `poll_id` 查 `status`，需要续查时再沿原号 `execute`。有限签收票的完成状态只覆盖指定意见，完整分页、到期反馈、Multica 原件与完整巡查回执沿各自原流程。[受管巡查提案](v2/dot-mcp-poll-feasibility.md)

部署支持到期独立核验追收的服务后，以原计划身份只读验证 `run_v2_poll` 的 `preview`、`view: "feedback"` 能在具备条件的原登记上读回 `due_outcome`。沿现有接入方式更新云端插件 Skill，再核两条原计划的生效正文及各自真实后台回执。[原卡追收与计划复核](v2/dot-worker.md#已执行但缺独立核验的到期追收)

## 2026-12-17 普通连接只读召回

本地插件 0.1.10 使用已核实的 https://mcp.aojiang.online/decision-service/mcp ，旧 ngrok 地址曾返回 404。更正地址后本地 OAuth 成功。云端插件发行 1.0.6。服务端 1736cb7 增加三项只读入口。刷新原连接后本机和云端各发现 16 项，旧章节中的工具数仅描述当时的发布阶段。安装号与实际可调用性分别核对。

| 查什么 | 入口与参数 |
| --- | --- |
| v1 决定 | get_decision 用原调用范围的 decision_id。传 v2 登记号可能返回 not_found |
| v2 登记 | get_v2_registration 用 project_id、registration_id 和按需指定的 revision 核采用及反馈 |
| v2 结果列表 | list_v2_decision_outcomes 用 project_id、scene_id，保持筛选不变沿 next_cursor 到末页 |
| v2 结果详情 | get_v2_decision_outcome 用 project_id 和 registration_id，按 observation_revision 查精确观察版本 |
| Guard 引用 | get_v2_guard_reference 用 project_id 和原批准评论 UUID 作为 source_id。引用不授执行权 |

两端实测 audio.targeted-rework 自然样本各 17 条，分页 5 + 5 + 5 + 2。登记 01bc7e63-9eb4-5dc1-8adf-4e68f9c74aad 修订 6、观察修订 1，not_met 可复用作反例。误用 v1 查询该登记号返回 not_found。错项目返回 forbidden_scope，停止查询，不换身份重试。P023 原生引用 observed_at=2026-12-17T08:29:36.942292Z，grants_execution=false。资格登记及业务效果仍各按原件核对。

## 验证

```sh
rtk proxy .venv/bin/python -m pytest tests/test_plugin_package.py -q
```

本地格式在 Codex CLI 0.167.0-alpha.3.2 的隔离配置目录内验证。原生 CLI 注册、安装和启用读回通过。原生 app-server 携环境变量配置的测试 Bearer 凭据，连接本地运行的 Decision Service，发现三个工具，执行 `evaluate_decision` 和 `get_decision`，并与同一临时 SQLite 上的 REST 读回核对。测试使用单个确定候选并跳过 recall。目标账号的安装、OAuth 和正式入口调用各自验证。

本地插件 0.1.11 沿用原 OAuth 地址和 marketplace。按获准范围读取 Guard 当前实例标识，拒绝用项目名称或决定号代替。

本地插件 0.1.12 明确答复见证、独立受托决定和业务执行许可分别核验。

本地插件 0.1.13 复用既有 get_v2_registration 核对跨岗位历史引用。

本地插件 0.1.14 对齐原生答复解释。明确答复先在项目侧处理，复杂表达复用 v1 evaluate_decision 的 choice 和 recall=skip。未增加授权接口、MCP 工具或调用身份。
