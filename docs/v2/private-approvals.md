# G8 私聊审批回执

Decision Service 将已冻结的请示和获授权核证者转达的私聊答复保存在同一个 SQLite 记录中。Multica Backend 沿原卡交接。项目消费端读取项目回执，比对冻结范围、版本和撤销状态，然后按原槽原子认领。

## HTTP 与 MCP 契约

| MCP 工具 | 必填输入 | HTTP |
| --- | --- | --- |
| `open_approval_request` | `project_id`、`request_id`、`issue_ref`、`scope` | `POST /v2/projects/{project_id}/approvals`，正文为 `request_id`、`issue_ref`、`scope` |
| `record_approval_reply` | `project_id`、`request_id`、`decision`、`approver_id`、`reply_ref` | `POST /v2/projects/{project_id}/approvals/{request_id}/reply`，正文为 `decision`、`approver_id`、`reply_ref` |
| `get_approval_request` | `project_id`、`request_id` | `GET /v2/projects/{project_id}/approvals/{request_id}` |
| `get_approval_connection` | `project_id`，单项目专属连接可省略 | 专属连接 MCP 只读工具 |

- `project_id` 使用 Multica 项目 UUID。`request_id` 在本服务全局唯一，由发起者先分配，建议使用 UUID。接受 1–200 个 ASCII 字符，首位为字母或数字，后续还可用 `._:-`。
- `issue_ref` 采用 `<web_origin>/<workspace_slug>/issues/<标识或 UUID>[#comment-<评论 UUID>]`。卡号用原生标识的大小写。已有具体请示评论时传完整评论链接。打开请示后始终复用原链接和 scope。
- `scope` 是向批准人展示的非空原文，最多 8192 字符。答复只收 `approved` 或 `declined`。核证者对照真实答复填 `approver_id`，`reply_ref` 用固定、可定位的来源标识。若消息号只在会话内唯一，把来源、会话和消息号一同编码，例如 `dot:isolated:dm-7:message-23`。同一消息跨 Run 或渠道转发时沿用同一来源标识。
- 第一次登记与登记重放都返回原始 `pending` 回执。查当前状态用 GET。同一答复重放返回首次保存的完整回执及首次核证身份和时间。
- 越权或归属不符返回 `forbidden_scope`（HTTP 403）。有项目读权但查不到原号返回 `not_found`（404）。同号绑定、范围或答复有冲突时返回 `input_conflict`（409）。同一 `reply_ref` 只能归到服务内的一笔请示。缺项、空值和无效决定返回 `invalid_request`（400）和 `error.fields`。临时无法核对原生服务时返回 `unavailable`（503）。MCP 在 `structuredContent` 返回同一业务数据，业务错误带 `isError: true`。

以下为答复后两种入口共享的顶层回执。待答状态含 `opened_by` 和 `opened_at`，答复字段在答复入账后出现。

```json
{
  "project_id": "00000000-0000-4000-8000-000000000001",
  "request_id": "isolated-1",
  "issue_ref": "https://multica.example.test/isolated/issues/FIX-1#comment-00000000-0000-4000-8000-000000000003",
  "scope": "冻结 v2，保留原参数，补录一次",
  "opened_by": "isolated-g8",
  "opened_at": "2026-12-03T04:00:00+00:00",
  "status": "approved",
  "decision": "approved",
  "approver_id": "member-fixture",
  "reply_ref": "dot:isolated:dm-7:message-23",
  "attested_by": "isolated-g8",
  "attested_at": "2026-12-03T04:01:00+00:00"
}
```

## 项目配置

`approval_projects` 默认空白，配置项目的 `write_enabled` 默认关闭。为试点项目登记实际 Multica 工作区和 API 入口。该项目的现有角色直接继承下列审批操作。

| 已有项目权限 | 可用的审批操作 |
| --- | --- |
| `read`、`audit`，或工作区目录派生的审计权限 | 查回请示和答复 |
| `register`，含工作区原生现任负责人派生的 `register` | 查回请示和答复，写入启用时可发起请示 |
| 显式 `approval_read`、`approval_open`、`approval_attest` | 继续使用对应的查回、发起和答复核证操作，写操作仍受项目写开关约束 |

项目内换任沿用已有任命目录及其身份、排除项目、来源和有效期规则。最新受信快照生效后，新任可以查回和续办原单，旧任的派生权限随之收回。旧任具备的其他项目权限按其独立授权继续生效。只有具名 G8 或其他显式获得该项目 `approval_attest` 的核证身份可以代表原私聊答复。核证身份或允许批准人尚待确认时，可以启用项目的发起和查询，同时保留核证授权空缺或将 `approver_ids` 留空。服务从认证连接记录 `caller_scope`。HTTP 和 MCP 复用程序 Bearer 或已绑定具名调用者的 GitHub OAuth；现任负责人派生登记仍要求原登记策略认可的独立程序 Bearer。浏览器审核会话的权限范围限于审核入口。

### 预注册机密连接

同一 GitHub 登录可另配一个预注册机密客户端。保留原 `github_oauth.principals`，在 `github_oauth.confidential_clients` 中按新生成的 `decision-private-` 客户端 ID 登记 `github_principal`、独立的 `caller_scope`、试点 `project_id`、精确的 HTTPS `redirect_uri`、服务侧 `client_secret_file` 和 `permissions`。生产密钥通过独立的 systemd 凭据文件注入。新连接默认 `enabled=false`，初始权限为 `approval_read`。现有 DCR 继续使用公共客户端方式。

需要让同一专属连接访问多个已获准项目时，用 `project_grants` 取代该客户端的 `project_id` 和 `permissions`。映射键是已在 `approval_projects` 配置的原生项目 UUID，每个键显式配置本项目的权限列表。项目目录发现与负责人任命只确定项目和登记者。使用原登记器接入时，先核对目标项目归属、原生目录凭据和现任 Agent 的 `register`，待该项目审批写入启用后，由具备发起权的原身份通过 `open_approval_request` 登记原请示评论和冻结范围。专属连接的核证权限和批准人范围按项目核验后另行启用。[原生 Agent 负责人登记授权](dot-worker.md#原生-agent-负责人登记授权)

持有者在私有 MCP 连接中选择预注册 OAuth，使用独立 Client ID、通过安全通道取得的 Client Secret，以及 `client_secret_post`。从管理页拿到实际回调并精确登记，才启用该客户端。授权使用现有发行者、资源地址和 S256 PKCE。服务在换取及刷新时通过 SDK 校验客户端密钥，且使用独立签名域签发该客户端的下游令牌。只有通过签名、发行者及受众校验的专属令牌与配置的 GitHub 登录同时匹配，才取得独立项目身份。[ChatGPT OAuth 回调与客户端注册](https://developers.openai.com/plugins/build/auth#redirect-url)

目标私聊调用只读工具 `get_approval_connection`，读回独立 `caller_scope`、`connection_type=confidential_oauth`、项目 UUID 和当前审批权限。多项目连接须传原请示的 `project_id`，省略时返回带 `project_id` 的 `invalid_request`，项目未授权时返回 `forbidden_scope`。接入多项目之前，在实际目标会话刷新 MCP 工具定义并验证带项目的只读调用。仅在目标会话验明独立连接后，给该客户端增加目标项目的审批核证权限并确认项目批准人范围。

启用项目核证后，同一个工具还返回 `approver_directory`。条目来自受信 Multica 实例的工作区成员目录，并按当前项目的 `approver_ids` 过滤。每条含原生 `approver_id`，目录提供时还显示成员名和工作区角色。目录引用可在同一实例和工作区复用。每个项目的批准人与见证授权分别配置。

G8 收到答复后，从原私聊核实实际发送者，再用目录中的对应原生成员 ID 显式填写 `record_approval_reply.approver_id`，同时沿用原答复引用 `reply_ref`。显示名只辅助辨认；核证须有可核验的答复人身份。服务在首次记录专属连接的答复前再次核对该成员仍列在工作区目录。目录暂时无法核对时，项目身份回执仍可查，`approver_directory.status` 显示 `unavailable`。恢复后沿原号及原答复对账。

撤回时禁用专属客户端并重启。轮换用新 Client ID 和新凭据，使旧版专属 access 和 refresh 令牌随旧客户端停用，原公共 OAuth 连接继续使用原令牌。回退旧二进制时先恢复先前配置和凭据挂载。旧版使用原公共签名密钥，拒绝新签名域的专属令牌。

```json
{
  "db_path": "/absolute/dev/state/decision-service.sqlite3",
  "approval_projects": {
    "00000000-0000-4000-8000-000000000001": {
      "write_enabled": true,
      "web_origin": "https://multica.example.test",
      "api_origin": "http://127.0.0.1:9901",
      "workspace_id": "00000000-0000-4000-8000-000000000004",
      "workspace_slug": "isolated",
      "token_file": "/absolute/dev/state/multica-reader-token",
      "approver_ids": ["member-fixture"]
    }
  },
  "callers": {
    "<具名 G8 Bearer>": {
      "caller_scope": "isolated-g8",
      "project_ids": ["00000000-0000-4000-8000-000000000001"],
      "bank_ids": [],
      "v1_enabled": false,
      "v2_grants": {
        "00000000-0000-4000-8000-000000000001": ["approval_open", "approval_attest", "approval_read"]
      }
    },
    "<具名项目读取 Bearer>": {
      "caller_scope": "isolated-project-lead",
      "project_ids": ["00000000-0000-4000-8000-000000000001"],
      "bank_ids": [],
      "v1_enabled": false,
      "v2_grants": {
        "00000000-0000-4000-8000-000000000001": ["read"]
      }
    }
  }
}
```

`web_origin` 是原卡链接使用的实例地址。`api_origin` 是服务端固定读取地址，默认支持 HTTPS 和本机环回 HTTP。每个项目可复用同实例的凭据文件。文件应由服务账号读取，凭据须能读取该原生工作区和项目。新卡由原生目录实时核对，管理员无需逐卡配置。服务向固定地址发送工作区 UUID，对照 Issue 详情的项目和工作区。评论链接另查该 Issue 的线程并匹配存活的评论 ID。首次记答前按冻结的原生卡 UUID 再核一次。项目允许的 `approver_ids` 由服务配置管理，私聊答复的见证事实取自获授权的核证身份。[Multica Issue 查找与详情](https://github.com/multica-ai/multica/blob/cb190810a659c1a61c4a86d9f6ecfc9df4b086d8/server/internal/handler/issue.go#L1097) · [原生评论入口](https://github.com/multica-ai/multica/blob/cb190810a659c1a61c4a86d9f6ecfc9df4b086d8/server/internal/handler/comment.go#L330)

关闭新写入时保留试点项目配置，将 `write_enabled` 设为 `false` 后重启服务。保留 SQLite 文件及当前项目读、审计、登记或显式审批读取授权，即可沿原号对账。生产执行端按本项目既有撤销规则和消费开关处理在途记录。

需要限定到单笔的受控试点时，可在项目审批配置设置 `pilot_request`，将 `request_id`、原父评论的 `issue_ref`、完整冻结 `scope` 和 `opened_by` 固定为同一笔。发起及原号查回使用 `opened_by` 指定的现有独立程序身份，审批核证继续使用目标项目显式获得 `approval_attest` 的身份。该项目的通用登记、审计权限不继承审批操作。关闭项目写入后继续保留该绑定和具名读取，以便查回原回执。

同项目追加受控试点时，用 `pilot_requests` 列表取代 `pilot_request`，保留旧条目的全部冻结字段，在该条目设 `write_enabled: false` 以保留原号读取并关闭其写入。新旧条目逐笔匹配原请示号，原发起身份保有各自条目的读取权限。项目级写开关同时约束整个列表。

### jp-vps 到腾讯 Multica 的现网接入

现有 `multica-backend` 用 `http` origin 和 `allow_private_http=true` 经 EasyTier 访问腾讯 Multica。审批需要的是同一实例的原生 API，原网关的选项由原网关解释。Vultr 对外的 Decision Service 和 Multica Backend MCP HTTPS 地址分别服务各自的 MCP 路由。[`multica-backend` 拓扑与现网说明](deployment-runbook.md#宿主路由和凭据边界)

已有受信原生 API HTTPS 或受控本机转发时可复用。现有 EasyTier 私网 HTTP 路径经运维核实加密和固定对端后，可按项目配置以字面 RFC1918 IPv4 为主机的 `api_origin`，并同时配置 `private_http.source_ip` 为 jp-vps 上指定的 RFC1918 源 IPv4，`private_http.expected_user_id` 为既有读取凭据应对应的 Multica 用户 UUID。服务把连接绑定到该源地址，每次核卡前向同一 origin 用 `/api/me` 比对身份，禁止代理和重定向。运维通过系统路由确认该源地址和目标的下一跳属于已获准的加密接口。原卡使用的 `web_origin` 保留浏览器实例地址。[EasyTier 加密选项](https://easytier.rs/en/guide/network/configurations)

迁移时分别核对每个审批项目的 `private_http.source_ip` 和 T5 工作区策略中 `native.private_http.source_ip` 的绑定。使用原 G8 连接带项目 ID 调用 `get_approval_connection`，有见证权限时检查 `approver_directory.status` 为 `complete` 并比对获准成员。目录不可用时核源地址与原生身份。出现 `t5_policy_unknown` 时先核策略文件的属组、模式和服务账号读权。

**开启写入前，以 jp-vps 的 Decision Service 运行身份完成只读检查。**

1. 用待配的 `api_origin` 与独立 Multica 读取凭据调用 `GET /api/me`，核对返回的原生账号 UUID。检查 TLS 或回环转发路径，确认没有重定向。
2. 带配置中的 `X-Workspace-ID`，用 `GET /api/issues/search` 按试点项目 UUID 搜索一张获准读取的非生产样本卡，再调用 `GET /api/issues/{issue_id}`。比对工作区、项目和 Issue UUID。有原评论链接时，再调用 `GET /api/issues/{issue_id}/comments?thread={comment_id}`，核对评论 ID 与所属 Issue。回执只保留路径类型、状态码与必要的对象 ID。
3. 从同一运行身份复测凭据文件权限和重启后读回。隔离联验给出端到端证据后，再由有权人确认试点身份、项目及写开关。

复用既有目录读取凭据时，通过 systemd `LoadCredential` 将该凭据交给服务，`token_file` 指向该服务的凭据运行时路径。固定实例或接口变更后，先关闭写入并复跑上述只读检查。

## 隔离启动与复跑

从仓库根目录使用现有 Python 3.11+ `.venv`。把本地配置写到独立目录，`db_path` 指向该目录的新 SQLite 文件。原生入口可接统一联验的隔离 Multica，或者使用测试用的环回目录 fixture。重启 Uvicorn 时复用相同 `db_path`。

```bash
rtk proxy env DECISION_SERVICE_CONFIG=/absolute/dev/state/settings.json \
  .venv/bin/python -m uvicorn decision_service.app:create_app \
  --factory --host 127.0.0.1 --port 8766
rtk proxy .venv/bin/python -m pytest -q tests/test_v2_approvals.py
```

隔离回归覆盖授权配置缺省、现有角色继承、负责人换任及快照失效、跨项目卡和评论、首次答复前卡迁移或评论删除、不同渠道的同号恢复，以及并发来源去重。换成目标隔离 Multica 后需复验其路由版本、原生凭据读权和 GitHub OAuth 接入。
