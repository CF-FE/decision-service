# Decision Service v2 部署过程与复核清单

2026-12-23 更新宿主与切换回执，时间均为北京时间。本文记录已合入并验证的发布过程，以及下一次发布可复用的清单。项目决策及范围沿用 [ADR-003 草案](../decisions/003-project-decision-audit-loop.md) 与 [ADR-004 草案](../decisions/004-managed-dot-poll-mcp.md)。涉及实际验收时，分别保留生产原件、隔离测试和待验状态。

**当前部署**见[宿主职责](#宿主路由和凭据边界)和[跨主机切换与回退](#跨主机切换与回退)。历史版本中的 Vultr 服务端操作适用于迁移前。发布时还需核验 [Guard 与 T5](#迁移后的本机依赖)。

## 发布顺序与已核版本

| 顺序 | 发布与依赖 | 已核生产事实 |
| --- | --- | --- |
| 1. Multica 原生与网关 | 先核腾讯云服务端、CLI 和 Daemon 兼容，再构建和部署 JP 网关。网关需能按工作区、项目、Issue 和原线程核验访问；原生作者、目标和写后未知状态分别取证。 | 腾讯 Multica 前后端为 `v0.13.0`（`35b54a374`）。Multica 仓库 PR #3 合并提交 `f13996f4`，Vultr 运行网关 `0.1.0-45253939224d`，后续主线差异为部署记录。12 月 1 日 15:33 验证运行。 |
| 2. Decision Service v2 与工作台 | 复用原 OAuth、Caddy 和数据库。先发布登记、审计、反馈与 Web，再为获准工作区启动目录。 | `295e08f` 发布基础 Web 和插件契约，`471283c` 发布工作区目录与默认审计员。Web 后续在 `0f8c1be`、`2ab31d0`、`caeb744` 补全选择、状态和详情更新。 |
| 3. 反馈恢复与受管轮询 | `7c24281` 修正不完整巡查的 CLI 退出码，再发布受管 MCP。公网发布后才更新原插件。 | 12 月 1 日 22:58:16 切至 `1b8fc4b`，137 项仓库测试通过，保留既有 Web 与历史数据。此版发布时受管写模式为 `disabled`、票据 0。 |
| 4. 原 Agent Skill、凡人规则及宿主 | 仓库规范与插件部署后，同步原平台 Skill，再按原生身份与已发布规则核对 Mac 正式入口。 | 平台 Skill revision `1 → 2 → 3`。凡人仓库 PR #26 合入 `c5301933`，Mac 正式入口已只读验证。 |
| 5. 负责人派生登记授权 | 先验任命快照，再于同一受管切换中移交凡人的临时静态 `register`。原云端审计、Web 人评和其他项目权限各沿其配置。 | 12 月 1 日 23:54:42 读回 `88f8df4`，服务健康 200，目录单元成功，定时器启用。原演练意见保留，受管写仍为 `disabled`。生产运行版 `0.1.0-workspace-register-88f8df451b61`。 |
| 6. ADR-005 直接结果 | Decision Service 先开单项目、单场景的自然试点，再切凡人原 Mac 启动器。 | 12 月 2 日服务 `56aeecd` 于 15:33:53.201685 开窗，凡人 `76a48bf` 于 15:35:50.517972 启用宿主。两端部署及生产只读通过，首笔自然观察和下一笔实际取用待验。 |

基础服务与网关制品按上表固定对应远端 `main` 的发布提交。旧入口收敛制品见下文。服务 wheel SHA-256，`1b8fc4b` 为 `15dc101efa961e3770302144cfc357dc2b7916e48cce1854aeb01e5a251556da`，`88f8df4` 为 `ace6c6ede5c66fa263cb136fd978960a8341aabca2aff2e2e1ccbc1763042d0b`。后一版发布包的 Python 文件与独立复核源码一致。本地及云端插件继续沿用包含受管工具说明的 `1b8fc4b` 源正文。Multica 平台 Skill 后续修订见旧入口收敛回执。

[Decision Service v2 主线](https://github.com/CF-FE/decision-service/commit/88f8df451b611bf343f5641fe2fd11158b934a75) · [腾讯 Multica 0.13.0 升级回执](https://github.com/CF-FE/multica-4-dot/blob/f13996f4c81fab6645736598fa0ec081288f7362/docs/tencent-upgrade.md#升级回执) · [Multica 网关部署与 CLOU-129 回执](https://github.com/CF-FE/multica-4-dot/blob/f13996f4c81fab6645736598fa0ec081288f7362/deployment/multica-backend/README.md#2026-12-01-decision-service-v2-网关换版回执)

## 宿主、路由和凭据边界

| 组件 | 路由、状态和权限 |
| --- | --- |
| Vultr 公网入口 | 保留域名、TLS、Caddy 路由和 OAuth 发现地址。Caddy 的回环上游仍为 `127.0.0.1:8768`，由 `decision-forward.socket` 接收，配套服务使用 `systemd-socket-proxyd` 转发到 JP。旧应用及目录定时器均已停用。 |
| jp-vps 服务 | 同名转发 socket 只在私网接收 Vultr 的请求，转到本机 `127.0.0.1:8768`。`decision-service.service` 从 `/opt/decision-service/current` 启动单个 Uvicorn worker。生产 SQLite 和 OAuth 状态在该机持久目录，服务发布和备份均在此执行。 |
| Win-work 隧道 | `Decision-Service-Tunnel.cmd` 通过 `decision-private` 直连 JP，保留本地 `127.0.0.1:18768`。固定主机公钥，专用 SSH 账号仅允许指定来源转发到服务回环端口。首次或重连后的 `/health` 返回 200 才打印 `Connected.` 或 `Reconnected.`。 |
| jp-vps 目录同步器 | 独立低权限账号运行 `decision-service-workspace-directory.service` 及同名 timer。使用受管目录读取凭据经 EasyTier 核原生 `/api/me`、工作区及两次完整分页，再原子写项目名录和任命快照。刷新周期约 5 分钟。 |
| 腾讯 Multica 与 JP 网关 | 腾讯云保留 Multica 原生项目、Agent、Issue、评论和 Run。JP 运行 `multica-backend.service` 和 `multica-mailbox-project.socket`，通过 EasyTier 访问原生实例。腾讯任命读取指向 JP。网关的线程读取和回复仍各自受项目、OAuth、工具及原生权限约束。 |
| JP 信箱与记忆网关 | `task-mailbox.service` 持有本机 SQLite，平台观测经 `task-mailbox-pg-forward.service` 连接 Win-work PostgreSQL。`hindsight-memory.service` 通过受限 SSH 调用 Win-work 上游。两条连接各用独立受限身份。 |
| win-work Hindsight | Win 的原生 Hindsight 保持回环。JP 服务账号经 EasyTier 私网访问 Win 独立 reader，使用专用凭据。reader 由 LocalService 运行，只允许获准 bank 的 recall 与按文档 ID 读取。原公网 HTTPS/MCP 继续服务已有客户端。 |
| 云端 Dot、Web 与 Mac | 云端及本地插件走原 Decision Service GitHub OAuth。Web 用独立项目审阅身份。Mac 负责人凭运行环境注入的原 Agent 凭据登记，原业务、采用、结果和签认由执行者送回原卡或原账。平台挂载和服务端授权分别核对。 |

服务端配置使用 `LoadCredential`。发布资料记录来源、摘要、作用域和结果。本机凭据、Web 登录密钥和原 Agent 令牌沿各自原安全入口管理。上线前按照 [服务部署手册](../deployment.md)、[systemd 单元](../../deploy/decision-service.service) 和 [Caddy 路由模板](../../deploy/caddy-route.example) 对照实际配置。

## 跨主机切换与回退

同一条回环健康检查在两台机器上经过的路径不同。先在 JP 查应用，再在 Vultr 查转发，最后从真实调用端复核。下表适用于 2026-12-23 切换后的部署。

| 位置 | 操作与预期 |
| --- | --- |
| JP | `systemctl is-active decision-service.service decision-forward.socket decision-service-workspace-directory.timer` 三项均为 `active`。用 `curl -fsS http://127.0.0.1:8768/health` 核应用，再核最近一次目录同步结果和两份快照时间。 |
| Vultr | `systemctl is-enabled decision-service.service decision-service-workspace-directory.timer decision-forward.socket` 应依次为 `disabled`、`disabled`、`enabled`。前两项也应为 `inactive`。在此执行同一条回环请求应通过两端转发返回健康响应。 |
| 客户端 | 从原 HTTPS 入口核健康和 OAuth 发现。普通云端插件读项目，G8 带项目 ID 核[审批人目录](private-approvals.md#jp-vps-到腾讯-multica-的现网接入)。Win-work 核 SSH 远端和本地隧道健康。JP 以生产身份核 [Hindsight 读取](hindsight-private-reader.md)。 |

### 迁移后的本机依赖

跨机转发只覆盖网络请求。以下任务还依赖运行凭据、策略和账本，发布后要分别核验。

| 任务 | 当前职责与验收 |
| --- | --- |
| JP 的 `multica-guard-reference.timer` | 经受限 TLS 入口读取腾讯 Guard，按原修订与执行号导入 JP 生产账本。Vultr 同名定时器已禁用。比对源端与 JP 的修订、序号和执行记录，并确认生产库观察时间前移。 |
| JP 的 `t5-handoff-observe.timer` | Worker 与信箱、网关和 Decision Service 同机。通过本机只读挂载核对已加载配置、原生凭据和审批账本。保持游标、路由、网关动作账和 OAuth 一致。核定时触发、最近一轮退出状态、匹配数和路由有效期，并以信箱身份读取最新摘要。 |

### 公网转发与同机对账

2026-12-23 下午完成第二批迁移。Vultr 的 Caddy 保留原插件域名、TLS、OAuth 发现路径和回环上游。各端口由 Vultr 转发到 JP 同端口私网监听，再交给 JP 本机回环服务。JP 的私网监听只接收 Vultr。两端核 `systemctl is-active` 和 `systemctl is-enabled` 时查下列 socket，配套进程按连接启动。

| 业务 | 两端 socket | 原云端入口只读核验 |
| --- | --- | --- |
| Task Mailbox | `migration-forward@8766.socket` | 核身份与用量，确认任务、事件和结果数 |
| Hindsight | `migration-forward@8767.socket` | 按授权 bank 和文档 ID 读回原文 |
| Decision Service | `decision-forward.socket` | 核项目和 G8 审批人目录 |
| Multica Backend | `migration-forward@8770.socket` | 列出实例并读回原工作区项目 |

切换前先停旧 T5 定时器并等本轮结束。排空并停止旧写入端，校验数据库和 OAuth 归档，按目标机账号重新核对路由目录权限。受 `systemd-creds` 保护的 T5 授权须通过安全通道在原机解封并在目标机同名重封，明文不得落盘或进入日志。恢复各服务与项目查询 socket 后再启用唯一的 T5 定时器。回退同样要冻结写入并移交最新状态，不能直接启动旧副本。

**第二批回执。** 信箱 34 项任务、144 条事件、97 条结果与原库一致。网关原有 6 条未知动作和 1 条待确认派发原样保留，未重放。14:04:46，JP 定时对账成功，游标 144、新事件 0、已匹配 9，信箱读取摘要成功。过渡期由 Vultr 经 SSH 读取 JP 审批的权限已撤下。跨机读取仅适用于下述中午恢复记录。

**2026-12-23 故障和恢复。** 11:49:55 起 T5 因原运行凭据挂载失效报 `226/NAMESPACE`，Guard 定时任务仍向旧库导入。两端当时修订与执行记录一致，观察时间不同。12:05 和 12:10，JP 的 Guard 定时任务连续两轮更新生产记录，修订、序号和执行记录保持一致。T5 隔离复核读到 9 条审批、1 条工作区绑定，并核对一条原生线程。12:08:15 定时任务成功，游标 144、新事件 0、已匹配 9，未补发业务动作。新单写入仍需独立验收。

### 跨服务恢复点

按[统一备份手册](https://github.com/CF-FE/multica-4-dot/blob/main/deployment/jp-backup/README.md)核对 JP 生成时间、Vultr 实际归档和独立验签。2026-12-23 首次异机恢复演练核过六个 SQLite 库及两份 T5 授权。Decision Service 副本含 65 条决策、98 条反馈、71 条登记、14 条审批，信箱和 T5 游标同为 144。恢复演练未启动新生产实例或重放业务。异机归档不包含 Win-work 和腾讯原库。

### 切换顺序

1. 盘点两端的服务、定时器、socket、挂载和独立写入者。核实 EasyTier 请求和回包规则、转发来源及 Windows 防火墙接口。重建虚拟网卡后也要核对其他节点的 Komari 最新采样时间。
2. 核发行摘要、运行账号、目录遍历权限和凭据读权。逐项核对审批项目与 T5 工作区策略的私网源地址。原子替换策略文件后保留属组和权限，复查服务账号可读。
3. 在线演练使用 SQLite 一致性备份。等传输结束、校验摘要后隔离恢复并执行 `PRAGMA integrity_check`。正式切换前排空在途请求，冻结所有写入，备份同一时点的 SQLite、OAuth 状态和配置，按原号核对记录。只启用一套生产应用及目录同步器。
4. 按上表验收，另核定时任务实际结果。切换后需要回退时，先冻结 JP 写入并备份最新账本和 OAuth 状态，核对新增记录与旧库独立写入。完成一致性恢复后，停用 Vultr 转发并确认回环端口释放，再恢复原应用、目录同步、审批绑定、reader 来源和隧道目标。复查两端身份、回执和监控。此跨机回退流程尚未实演。

### 2026-12-23 切换回执

沿用发行 `0.1.0-history-877c17e`，两端 wheel SHA-256 均为 `4856f7352040970d788939622640567a58d247d5ad93c169b1bd36db0e201b8a`。11:49:40 Vultr 转发已启用，11:49:58 JP 应用和私网监听就绪。最终归档摘要一致，SQLite 完整性检查通过。切换前后均有 65 条决策（含原有 1 条 `unknown`）、98 条反馈、71 条登记、14 条审批请求。

云端项目读取、G8 指定项目审批人目录、Win-work 隧道、JP 目录同步与 Hindsight 认证召回已通过。重启 Win-work EasyTier 时七台远端机器监控中断，重启各自 Komari Agent 后已核新指标落库。Mac 直访原公网域名出现 TCP 超时。未验证长期断连率、新推理、业务写入或完整 OAuth 重授权。定时任务的独立回执见[迁移后的本机依赖](#迁移后的本机依赖)。

## 部署操作清单

- [ ] **核源码和制品。** 读回两仓远端 `main`，记录完整 SHA。对服务使用 `rtk proxy sh deploy/build-release.sh /path/to/new-release`，确认 wheel、`requirements.lock.txt`、单元及模板齐全。目标宿主独立 venv 用 `pip install --require-hashes -r requirements.lock.txt` 安装锁定依赖，再 `pip install --no-deps` 安装该 wheel。构建和联调命令见 [MCP 与部署](../development.md#mcp-与部署)。网关按 [构建与移交](https://github.com/CF-FE/multica-4-dot/blob/f13996f4c81fab6645736598fa0ec081288f7362/deployment/multica-backend/README.md#第-2-屏--构建并移交无凭据发布目录) 完成。
- [ ] **备份并排空。** 备份原发行指针、受管配置和同一时点的 SQLite，检查恢复副本的完整性。确认 `processing` 推理和待处理反馈已排空，记下历史回执、审阅意见、待签收票据及服务实际身份。构建目录和持久数据库分别管理。复用 [受管服务发布前核对](local-verification.md#受管服务发布前核对) 和 [SQLite 运行边界](../deployment.md#sqlite-运行边界)。
- [ ] **切换服务与核公网。** 安装候选发行并切换 `current`，在 jp-vps 重启应用单元。用 `readlink -f /opt/decision-service/current`、`systemctl is-active decision-service.service` 和 `curl -fsS http://127.0.0.1:8768/health` 核版本和回环，再从原 HTTPS 地址确认健康、Web 资产摘要、OAuth 握手、旧决定和回执。匿名应为 401，越权项目按合同拒绝。检查新项目登记和近期意见仍可读。正常发布保持 `managed_poll.write_mode=disabled`，生产验收只读预览。
- [ ] **部署目录和负责人策略。** 先在当前原生查看身份验证两次完整分页和 UUID，再部署 `deploy/decision-service-workspace-directory.sysusers`、`.service`、`.timer`。以 `systemctl list-timers decision-service-workspace-directory.timer` 和 `journalctl -u decision-service-workspace-directory.service` 核自动触发、项目数及快照时间，通过原 OAuth 比对 `list_v2_audit_projects`。首轮写入项目与 Agent 权限之前，按 [工作区自动接入](dot-worker.md#工作区自动接入和项目专属审计员) 和 [负责人成员授权](dot-worker.md#原生-agent-负责人登记授权) 核目录来源、时点及排除项目。
- [ ] **部署 Hindsight 私网并验收路由。** 验证 Win 专用 Python 运行目录、受限任务恢复、EasyTier 两端 ACL 和 Win 防火墙实际接口。先用临时配置，在 JP 服务运行身份及原 45 秒预算下串行查两个 bank、精确读回一个现有文档，再切 `hindsight_base_url`、`hindsight_api_mode=native` 和独立凭据来源。确认公网连接可用。安装、参数和卸载见 [私网 reader 手册](hindsight-private-reader.md#安装与切换)。
- [ ] **分别更新平台 Skill 和两端插件。** 平台按 [管理员挂载技能](https://github.com/CF-FE/multica-4-dot/blob/f13996f4c81fab6645736598fa0ec081288f7362/skills/multica-backend/references/access.md#管理员挂载技能) 开始读 `skill get … --with-content`，比较原来源、正文、文件和 Agent。先写变更的引用文件，读回新 revision，再更新正文。用 `agent skills list` 比较上线前后每个 Agent 的挂载和启用。待匹配服务上线后，从同一已发布源码构建本地 marketplace 包和云端 overlay，分别沿原安装 ID 和原云端 release/App 更新。具体命令见 [插件安装手册](../plugin-installation.md)。
- [ ] **上线项目规则并核真实入口。** 从原卡核项目、场景及原负责人。在规则仓库预览缺证、旧版或不合规和合规三种输入，确认生效分支与提交。Mac 按实际入口的绑定和宿主版本验证本地冻结、原身份和隔离回传。正式试跑用获准的新业务问题，采集原卡、登记、采用、结果及具名验收。执行端入口与恢复步骤见 [仓库 Skill](../../skill/decision-service/SKILL.md) 和 [登记合同](registration-contract.md)。
- [ ] **核原计划及样本范围。** 从工作和休息两条原计划的原生输出分别确认触发方式、时间、原 OAuth、查全标记和真实平台引用。先做 P0 分页只读。只有后续显式开启 P1 pilot 才允许原计划对获准意见签收，发布探测只用 `preview` 或已有获准票的 `status`。[受管巡查验收和反例](dot-mcp-poll-feasibility.md#里程碑与反证)

## 生产读回与隔离覆盖

### 工作区目录、审计员和负责人

当前工作区 UUID 为 `e25be43b-82b6-419d-9085-bb5c5700b1af`。云端原 OAuth `decision-service-smoke` 是工作区默认审计身份，项目既有显式审计员优先。新指定的项目专属 Bot 使用独立 v2-only 凭据，按项目写入 `workspace_audit.overrides`。撤权后保留旧审计和签收，需换接收者时由获准复核人按同一审计 ID 办理 `reassign`。12 月 1 日普通目录从 3 项增至 4 项，23:35:35 自动刷新后临时项目可读。23:36:58 归档，23:40:41 自动刷新恢复 3 项，该项目的登记和审计查询均返回 `forbidden_scope`。原有项目路由保持一致。

负责人登记是独立权限。依据原生 `lead_type=agent`、项目 `lead_id` 和唯一 `multica-agent-<UUID>` 身份派生 v2 `register`。凡人项目显式纳入。已存在的「Multica 运行时验证」和「协作路由隔离验证」持续排除。其余新项目按原生创建时间严格晚于切换边界 `2026-12-01T23:54:38.213819+08:00` 纳入。任命快照有效期 600 秒，过期、读取失败或两份目录不一致时暂停派生登记。原有独立人工权限沿配置办理。此授权只提供项目登记动作，规则仓库同意、Agent 独立凭据、实际运行器及 Web 审阅仍逐项核查。

负责人换任用演练项目 `4d681ef7-932e-4308-ac50-547a7b88929c` 验证。12 月 1 日 23:59:44 定时快照认 A，A 的无落库登记探针穿过权限层后因修订冲突返回 409，B 为 403。12 月 2 日 00:04:54 定时快照认 B，B 为 409，A 为 403。12 月 2 日 00:10:02 定时快照确认已取消任命，A 与 B 的登记均返回 403，云端审计身份读回登记仍为空。00:11:26 原生可恢复归档成功，归档列表和项目原 ID 详情均读回相同时间。归档后的首个云端 MCP 观测仍列 4 项，包含演练项目。00:15:04 的下一份定时目录快照恢复为原 3 项，原云端 OAuth 查询演练项目的审计和登记均返回 `forbidden_scope`。全程手动刷新和业务写入均为 0，原 3 条 Dot 路由保持一致。切换及回退路径见 [负责人登记授权](dot-worker.md#原生-agent-负责人登记授权)。

### Hindsight、Web、插件及 Agent 挂载

- **Hindsight。** 私网 reader 运行代码为 `4ef8bf2`。修正 Windows 防火墙接口绑定后，12 月 1 日 19:17 在运行服务身份完成复验。私网端点为 `http://10.207.56.2:18888`，`fanren-work` 召回 44 条耗时 5.445 秒，`multica-4-dot` 召回 41 条耗时 4.075 秒。精确读取的 3401 字节文档 SHA-256 为 `ea067bff7443f9505c3fd2803b125b7c89fa90c4e28b800f843a9c394f44df85`。公网健康、原插件读取、Web 项目范围和目录 timer 均已复验。之前公网/网关路由复验遇约 45 秒超时，结果仅作切换对照。
- **Web。** [项目复核工作台](https://unbalance-presoak-pledge.ngrok-free.dev/decision-service/review) 输入原项目审阅身份，筛选项目、场景及样本后可单条或批量复核。详情保留所见修订、状态和异议。生产读取确认运行时验证项目有 6 笔演练、0 笔自然登记，可按原件追溯。跨页选中、重复提交和改版冲突另有隔离浏览器及 API 验证，生产意见由获准审阅者实际提交。[本地浏览器联验](local-verification.md#浏览器联验) · [审计合同](audit-contract.md)
- **两种插件。** 原本地 `decision-service@cf-fe-decision-local` 已升至 `0.1.4`，原云端 `Decision Service Cloud` 升至 `1.0.5`，原 App ID `asdk_app_6af145ddda7481918e29421acb333e2c`、云端 release `pluginrel_6b0ee11fa9308191bf36729d940a7810`。两端从 `1b8fc4b` 打包，Skill SHA-256 `a620eb1e957f45ae1f75f6dba0703bca55584bb621ecfd73e5c186a286e1cac2`。本地原 OAuth 新握手发现 12 工具，受管预览读回 3 项目、6 审计事项、0 到期反馈，旧 v1 和越权拒绝通过。公子已确认原云端连接刷新后可见 12 项。旧会话快照的 11 项只作发布前对照。[原云端插件](https://chatgpt.com/plugins/plugin_asdk_app_6af145ddda7481918e29421acb333e2c) · [插件安装手册](../plugin-installation.md)
- **Multica 平台 Skill。** 工作区原 ID `bc3c9391-77a7-4010-86f9-9bf199c9c1f7`。顺序写 `SOURCE.json` 后 revision 2、正文后 revision 3，平台更新读回为 12 月 1 日 23:35:27。源指针、正文和摘要匹配 `1b8fc4b`。核 23 个原 Agent，11 个原挂载保持启用（在用 10、已归档 1），Mike 和凡人负责人的原生 Agent 接口均读回。实际新 Agent Run 的加载证据按运行现场另取。

### 项目 bank 默认召回

在 jp-vps 的现行 `/etc/decision-service/config.json` 内按项目 ID 维护 `default_banks`。凡人启用时仅增加 `"be3d81b3-9bbd-4b58-98f6-6180911cea96": ["fanren-work"]`。同一映射用于 v1 决策和 v2 案例召回。省略 `bank_ids` 才使用默认项，显式空列表代表不查，v1 `recall=skip` 也不会发出召回。离线队列中新请求在服务首次受理时解析默认项，同号重放沿用首次冻结的库。服务继续检查项目权限和 bank 读权，v2 案例再检查会商权限及案例来源。配置默认项不会扩大身份权限或允许跨库查阅。

用原有发布锁及 caller 配置锁保护修改，切换前备份现行配置和 SQLite，并隔离核验备份完整性。重启后读回实际运行制品和已加载配置，确认仅新增凡人默认项。用原身份、两个合法候选和独立标识 `deployment-verification-*` 调用 v1，省略 `bank_ids` 并设置 `expects_application=false`。读回复核只选择本项目 bank、过滤后的证据及模型结果。该请求作为发布验证独立留账，避开自然登记、反馈和业务作业。再对一笔曾无默认 bank 的旧请求按原标识重放，须返回同一决定和尝试。已冻结的库列表继续受现行读权约束，异文重放返回冲突。

跨端回退先恢复 Mac 旧入口，再撤掉服务默认项。Mac 暂时不能恢复时，保留现有映射，以便已经排队且省略 bank 的新请求照常解析。撤回配置时持同一组锁，只移除该项目新增的默认项，再重启并检查已加载配置与现有读取。若需回切制品，恢复上一发行和对应默认配置，保留实时 SQLite。已入账请求继续沿原号和冻结库对账。

**2026-12-03 发布回执（北京时间）。** 11:37:36 Vultr 切至 `69d140b`。11:38:06 凡人原身份通过公网提交标注为发布验证的 P023 双候选请求，省略 `bank_ids`，关闭采用追收。服务按凡人项目 ID 只查 `fanren-work`。决定 `af4156e2-64a8-4d0a-af66-379db645dddf` 可按原号读回，送模 34 片、5,115 字符，模型调用一次，建议定点返工。新增自然登记、反馈、音频作业均为 0。固定旧样本另行复算，从 29 片、6,000 字符筛至 23 片、2,844 字符。自然任务中召回是否改变负责人选择，仍待合格样本。[服务端发布提交](https://github.com/CF-FE/decision-service/commit/69d140bac0e27afe6cd405909a470b74e1db66b1)

11:40:31 mac-work 原登记入口切至 `3315036`，实装入口的 13 项隔离回归通过，核实新请求省略库名，旧请求按冻结内容恢复。复核了五笔 P023 原登记的宿主检查点。回退点为云端 `9f62a65`、Mac `b2bad47`。win-work 新登记入口保留 Todo。[凡人发布 PR #40](https://github.com/CF-FE/fanren-work/pull/40)

### 凡人入口、原卡及反馈恢复

原 `fanren-work` 项目是 `be3d81b3-9bbd-4b58-98f6-6180911cea96`，负责人 Agent 是 `24b84d8a-54b6-4a42-8bf1-221ee61930cd`。规则 [PR #26](https://github.com/CF-FE/fanren-work/pull/26) 固定到 `c5301933f168c604570284dc9d6bbde2f4872632`。Mac 的实际入口是 `~/.config/decision-service/fanren-cover/run`，v2 wheel 使用 `1b8fc4b` 制品；[仓库 Skill 的维护与预览](../../skill/decision-service/SKILL.md) 说明运行条件。12 月 1 日 23:47:16 的正式绑定已经验证 `cover.internal_review` 离线预览返回 `needs_evidence`、没有生产 checkpoint 或写入。真实登记由原身份沿自然新卡完成。静态登记资格已在后续发布切换到原生负责人派生。

- **既有原卡反馈。** CLOU-102、116、117 的采用和结果六个 v1 事件曾只收到一笔，后沿原检查点和原事件号补齐五笔。按原调用方先查账，明确缺项才补报；回包不明保留未知。Mac 负责人原入口在 `77d58ac` 增加有界自动等待和对账，模拟服务已写而回包丢失时只写一次。v2 继续按原登记、事件号和修订恢复，结果可先于采用，原件匹配不唯一则持续待核。[原卡恢复回执](stack-and-deployment.md#凡人原卡核证) · [Mac 检查点与反馈实现](https://github.com/CF-FE/multica-4-dot/blob/f13996f4c81fab6645736598fa0ec081288f7362/docs/decision-recall-loop.md#2026-12-01凡人三张原卡的反馈补传)
- **真实演练与隔离。** CLOU-129 用真实原生线程演练唯一投递、丢回包恢复与具名签收。CLOU-130 用凡人资产完成一笔限定内部装配的演练和隔离追收。CLOU-131 至 136 在「Multica 运行时验证」以 `exercise` 登记，实际采用、结果各有六条原回执。该批演练验收时的生产自然登记基线为 0。另在隔离环境用 `natural` 验补证和同单元归并、隔离失败与同号重放，计数留在隔离库。[六卡证据](fanren-exercise-acceptance-20261201.md) · [原卡演练 CLOU-129](http://10.207.56.3:3000/cloud-work/issues/01a23082-1557-7057-9e59-a701fcb5b93a)

### 凡人首次自然样本

**12 月 2 日 07:30 巡查批次，回传后口径。** 公子巡查的 10 张卡中，2 张进入封面内部采用场景。原回报列 CLOU-121 r1–r5 共 5 笔、CLOU-122 r2–r7 共 6 笔，其余 8 张（CLOU-119、120、123、124、125、126、127、138）在此口径内无登记。CLOU-121 的 P023 分片补录和选镜小样未见对应登记。11 笔为两张原卡的版本登记，服务记录实际含 3 个 `unit_id`，两种计数各按原口径使用。另有「Multica 运行时验证」6 笔、「协作路由隔离验证」1 笔明确标为演练，两项目均无自然登记。

**08:01:18 生产只读核对。** 凡人项目完整列出 11 笔自然登记，均冻结到项目规则 `c5301933f168c604570284dc9d6bbde2f4872632` 的 `cover.internal_review`。每笔均走规则路径 `decision.path=rule`，随后读回负责人执行 `revise`、同版结果 `not_met`，业务反馈无欠项，覆盖为处置动作 11/11、结果 11/11。CLOU-122 r7 登记于 07:41:33，首次入库为 07:42:21，负责人处置及结果观察为 07:42:44，最新修订入库为 07:43:07。严格按服务接收时钟，07:30:00 库内为 10 笔，回传后才读到第 11 笔。

| 原卡 | 负责人处置与原件 |
| --- | --- |
| CLOU-121（11-06）r5 | 160px 首读未辨出关键束缚及被拖出的动作。负责人退修并要求比较其他镜头的小样，登记 `bfb909e6-1e38-5437-92b0-50be84874055`。[质量回执](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a233d2-d7aa-7575-bcda-47efee2a8dc7) · [负责人处置](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a233d4-3cc3-7b0b-a605-930b31204ae2) |
| CLOU-122（11-07）r7 | 160px 首读看出类似交接的线索，三瓶、交接方向与两格同场先后未确认。负责人退修，先取 r8 遮题小稿，登记 `451bf8d5-64e6-536a-9351-34bf86299ebd`。[质量回执](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-87b0-7b0e-a023-b9154df34c60#comment-01a233fc-28b4-7604-9e9d-89f589b37db1) · [负责人处置](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-87b0-7b0e-a023-b9154df34c60#comment-01a233fd-3d6c-7953-abde-2399773e8f52) |

07:50 原卡已见 CLOU-121 新选镜的小样 v2，07:59 已见 CLOU-122 r8 高清交件并在 08:00 发起最终同版独审。截至 08:01:18，这些后续原卡进展尚无对应新增生产登记。项目 PR #27 后续细化了剧情首读、系列装帧和角色形象三项验收，现有 11 笔的冻结规则仍为 PR #26。业务反馈到账只确认退修处置已回传，两张封面的内部采用达标均待同版回执。正式 v2 复验仍待有据样本和原审计关联，11 笔 `retest_links` 均为空。原云端 OAuth 同轮列出的凡人审计为 0，暂无该批的审计签收。[项目规则 PR #26](https://github.com/CF-FE/fanren-work/pull/26) · [封面验收细化 PR #27](https://github.com/CF-FE/fanren-work/pull/27) · [正式复验与签收](audit-contract.md)

### ADR-005 直接结果生产试点

- **Decision Service。** 远端 `main` 和生产均为 `56aeecdbbfad1e76d60ce967c7878736aec42423`，运行制品 `0.1.0-adr005-outcomes-56aeecdbbfad`，wheel SHA-256 `b9bf094ca5951d3deca1804b0a628ca79979ab5ce515571730d67a4f3617fb64`。SQLite 一致备份完整性通过，原目录计时器保持运行，原受管巡查状态和已完成票据保持一致。配置只增 `decision_outcome_pilot`。开窗为 12 月 2 日 15:33:53.201685，仅放行凡人项目 `cover.internal_review` 的新 `natural` 登记和原负责人独立程序身份。新目标与消费登记的原生登记及首次服务收件均须达到开窗边界。[服务发布提交](https://github.com/CF-FE/decision-service/commit/56aeecdbbfad1e76d60ce967c7878736aec42423)
- **凡人宿主。** 远端 `main` 和 mac-work 实装仓库均为 `76a48bf92d826c34a60410a83f9a8c08c33a698e`。原 `~/.config/decision-service/fanren-cover/run` 于 15:35:50.517972 启用，正式包装 SHA-256 `6010118684856ab410873935afcadf378260f9a9fd82d72a1a991f81eb69d40d`。离线预览同版，缺 Multica 原生注入身份时拒绝且未发送业务请求。[凡人发布提交](https://github.com/CF-FE/fanren-work/commit/76a48bf92d826c34a60410a83f9a8c08c33a698e) · [已发布的执行入口](https://github.com/CF-FE/fanren-work/blob/76a48bf92d826c34a60410a83f9a8c08c33a698e/decisions/README.md#在线直接结果试点)
- **有限权限与生产只读。** 15:33:57 用仅有 `register` 的生效原身份查自有试点结果得 200、0 条。普通登记、其他场景、演练、其他项目均为 403，匿名为 401，尚无对应结果和取用的精确资源为 404。15:36:50，独立 QA 用原 `read/review` 审阅身份读到末页，结果 0 条，健康 200，生产业务写入 0。发布时直接结果表目标、观察、取用均为 0。正式候选的 23 项专项、166 项全仓测试及 2 项关窗和回退夹具为隔离证据。
- **原执行身份签收。** 15:36:47 在 CLOU-115 原封面线程向凡人原负责人交接。原 Run `01a235af-4105-7360-afbf-48ef644b4acd` 于 15:39:28 启动，负责人于 15:48:02 在同一线程具名回复，Run 于 15:48:24 完成。原负责人从实际 mac-work Codex Run 确认已加载 `76a48bf`、原身份已注入、原启动器可识别五个 `pilot-*` 命令。这次只读核对未写试点服务。[交接](http://10.207.56.3:3000/cloud-work/issues/01a22d1a-5c41-73aa-b1f5-41c7c16f8411#comment-01a235af-40f8-7783-ae0c-11530c3fd0c4) · [负责人具名回件](http://10.207.56.3:3000/cloud-work/issues/01a22d1a-5c41-73aa-b1f5-41c7c16f8411#comment-01a235b9-8e98-72a7-9514-05f6438e32ca)
- **下一次自然触发。** 负责人盘点确认当前没有同时具备可核产物版本、实际采用和执行均尚未开始的新自然单元。已有交件、首读或采用的版本沿原流程。下一次由原排期中符合这两个条件的新封面单元触发，沿该单集原线程绑定实际版本、标准、原执行者和独立核验者。取得在线冻结回执后，分别留采用、执行及具名核验原件，再读回直接结果。下一笔确有实际影响才登记取用。[自然试点验收](decision-outcome-recall-plan.md#凡人封面内审试点运行手册)

### 凡人结果读权与音频试点扩展

本轮扩大凡人原负责人的本项目直接结果读取，并加入 `audio.targeted-rework` 自然试点。封面首发版本、原自有读权、15:33:53.201685 服务开窗和 15:35:50.517972 宿主开窗均保留。

| 环节 | 实际发布与验收回执 |
| --- | --- |
| 服务发布 | 远端 `main` 与服务均为 `5af2600b4d7d85bae9de347f6ca391e5928d7c97`，发行版 `0.1.0-fanren-expanded-5af2600b4d7d`，wheel SHA-256 `96cafef77248cf19516e444169b6be39ac5382fffc4d4bbf6b68c432059db44e`。生产配置用 `decision_outcome_project_reader` 与 `decision_outcome_pilots`，音频窗口于 16:06:22.714831 生效，仅 `natural`。SQLite 一致备份完整性通过，原 Dot 受管巡查、回执和目录计时器读回一致。[发布源码](https://github.com/CF-FE/decision-service/commit/5af2600b4d7d85bae9de347f6ca391e5928d7c97) |
| 凡人接入 | 远端 `main` 和 mac-work 实装为 `246a3cfd24cd44403904148b9dc2984fee24d44d`。16:10:12.817056 启用音频绑定，继续使用原 `~/.config/decision-service/fanren-cover/run`。离线预览封面为 `needs_evidence`，音频为 `direct`。缺原生注入身份的启动尝试被拒绝，宿主验收无业务写入。[已发布的音频入口](https://github.com/CF-FE/fanren-work/blob/246a3cfd24cd44403904148b9dc2984fee24d44d/decisions/README.md#音频定点返工) |
| 生产权限与只读 | 16:06:27 公网与回环健康 200，匿名 401。原负责人普通登记列表和详情、外项目为 403，项目原权限仍仅 `register`。封面、音频、无写窗场景及显式演练的结果专用查询均 200 并到末页，各 0 条，目标、观察和取用前后均为 0。独立 QA 于 16:09 另用原审阅身份读到封面及音频自然列表末页，各 0 条。 |
| 跨作者与音频隔离 | 服务专项 25 项、全仓 168 项通过，两端固定源码增量 8 项通过。隔离账本含两位作者，确认原负责人能精确读他人结果及引用到同场景自有消费登记，不能写他人的登记。覆盖撤任、跨场景、早于开窗、暂缓或撤销授权、原件不符及丢回包同号续传。使用真实隔离 PCM16 文件确认事前必验或保真项失败排除 `met`，无关项原状态留存。 |
| 受控回退 | 在发布及 caller 受管锁下按现行配置操作，单停音频删除 `decision_outcome_pilots` 的音频条目，保留封面窗口及独立项目读权。单撤跨作者读取删除 `decision_outcome_project_reader`，并核新的跨作者取用被拒。制品故障时先撤两处扩展配置并保留旧封面配置及现时 SQLite，再回切 `0.1.0-adr005-outcomes-56aeecdbbfad`。保留历史原号，关窗后核原业务和已授权历史读取。 |

16:11:20 已沿 CLOU-115 原音频线程交接给原负责人，原 Run `01a235ce-e101-7cb6-8cf4-da370f373791` 于 16:11:22 启动。原负责人于 16:14:11 沿该 Run 具名回签，确认 `246a3cf`、`audio.targeted-rework` 绑定及原运行身份加载。盘点未找到同时具备具体正向批准、尚未采用且尚未执行的单槽返工。收到相关 P 槽原请示的有效批准后，由原负责人复核台本、声线、缺陷、批准范围、独立核听人与未开工状态，再在单集原线程事前冻结。首笔真实音频观察与下一笔实际取用待验。[负责人原回件](http://10.207.56.3:3000/cloud-work/issues/01a22d1a-5c41-73aa-b1f5-41c7c16f8411#comment-01a235d1-7ed0-7ce7-a4d4-9ad992904bbb) · [原音频线程](http://10.207.56.3:3000/cloud-work/issues/01a22d1a-5c41-73aa-b1f5-41c7c16f8411#comment-01a235ce-e0f5-70ab-bd42-1d1ed40bbf6e) · [授权与场景操作](decision-outcome-recall-plan.md#凡人读权扩展与音频返工试点)

#### 凡人日常入口与 P023 自然业务阶段回执（12 月 2 日）

凡人原 Mac 启动器自 16:34:03 接入普通 `register --require-outcome`、`record` 和 `flush --registration-id`，两个场景沿用原开窗。发布源码从 `8affd61` 更新到 `ae9df57aca743878881c6273859af6543c0f350b`，16:38 独立核得后者与 Mac 实装一致，原 `fanren-yanyi-storytelling` Skill 已到 revision 16。已准入且必须事前冻结的业务，只有拿到在线 `target_receipt` 才能开工。待发送或回包未知时查原登记和修订，沿同号恢复。独立隔离联验 9 项通过，覆盖普通入口、两场景及权限边界。目标已入库后丢回包仍显示 `pending`、普通子进程空输出时原退出码保留，以及观察与取用同号恢复，均为隔离核验。[凡人普通入口](https://github.com/CF-FE/fanren-work/blob/ae9df57aca743878881c6273859af6543c0f350b/decisions/README.md#日常入口) · [补丁源码](https://github.com/CF-FE/fanren-work/commit/ae9df57aca743878881c6273859af6543c0f350b)

CLOU-121 的 `11-06:P023` 是 `audio.targeted-rework` 的自然单元，产物版本 `11-06-v1`。具名原批准于 16:28:18 回到原请示，限两段各一次。原负责人 16:31:04 留未开工的准备原件。登记 `15e88777-f4b4-52c0-b43b-337b093ec3a9` 的在线目标由兼容入口 `pilot-register` 在修订 2 于 16:32:50.289841 首次冻结，早于 16:33:37 的具名采用。普通 `register --require-outcome` 于 16:35:45–16:35:50 原号读回同一冻结。普通 `record` 随后送达采用，`flush` 待送为 0 时，服务直接结果仍为 `pending`、观察修订 0。[原批准](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a235de-6a1e-73fc-9a56-788a0ea8d391) · [准备原件](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a235e0-f501-72fa-98cb-c71a8798f807) · [采用原件](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a235e3-4ac7-7034-b9e2-9e82ea4056aa)

共享 GPU 交窗评论于 16:52:33 原生触发负责人实际业务投递，平台标识为 Multica Run ID `01a235f4-9eca-71d5-91ef-eabbeea5fc41`。`p023-split-v1` 用含该 Run、登记修订、片槽及次数 `1` 的稳定动作键区分两次监督生成，`T023_000_010`、`T023_010_032` 各领用一次。执行原件中的 `5892`、`30044` 为 Windows 进程 PID，平台未回传独立 Job ID。两片都正常退出并按序释放互斥，随后回拼说明和同版工件上原卡。冻结硬门槛为整轮参考字速至少 90%。执行方合件实测为 45.78%，候选未采用，保留原音，额度 2/2 用完后结束生成并交回 GPU。[原交窗和触发](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a235f4-9ea8-7dab-9594-c4cae5fa15c6) · [执行与产物原件](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a235fa-354e-7c2e-b3b5-77c1c7041e4f)

17:25:41.950687，生产已收到同号普通登记修订 6，保留 `retake-segment` 的采用修订 1，`first_effective_action` 对应 16:58:39 的执行原件及两份终态、合件和接缝摘要，普通 `result` 修订 1 为 `pending`。原负责人 17:26:21 具名确认通过日常 `record` 写回一次执行阶段，发送遇 `RemoteProtocolError` 后用 `flush --registration-id` 同号恢复，修订 5、6 均确认，出箱待送和错误均为 0。宿主读回 `execution_status=completed`、`quality_status=pending`。[执行阶段送达回执](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a23613-8fb5-7608-aba9-2de8b465be8b)

17:06:32，冻结时指定的质量审核员（win-work DSH）原 Run 因模型网关 503 终止，同一角色延时重试仍遇 503。截至 17:31，原卡未收到具名 `verification`，生产直接结果为 `pending`、观察修订 0。下一步仍按首轮合件和冻结目标核具名结论，再沿普通入口查回独立观察修订。17:10:32 收到的追加额度另属一轮，原合件和首轮 2/2 用量继续保留。自然后续实际取用以同场景自有消费登记的 `/outcome-uses` 另行验收。[原核听失败](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a23601-6b00-7cee-a2d0-d18e0a847185) · [同角色重试回件](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a2360c-e13c-705b-9010-acfd29f2ca90) · [另轮原授权](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a23605-1369-7b5b-8796-333b3762a666)

**首轮直接结果。** 18:34:42，原具名审核员在原卡补回有效核验 `01a23652-2253-7a63-99b7-a9cfb0950943`。18:35:28.349844 生产入账，原登记观察修订 1 为有效 `not_met`，采用和核验均引用登记修订 6。14.25 秒、45.78% 已独立复算，足以判定低于 90% 硬门槛。实音原词、声线和接话听感仍有待验项，未发生人耳终听；自然后续取用仍按独立回执验收。

**二轮自然执行。** [凡人 PR #29](https://github.com/CF-FE/fanren-work/pull/29) 随 `fc57e5e` 上 Mac。按原审批成员和原卡批准核定范围，G8 转达引用同一授权来源，只计一次。原负责人用普通 `register --require-outcome` 于 18:41:25.222958 冻结新登记 `2da6671f-4c9a-56da-80fb-c91b8b2cf254` 修订 2，关联首轮 `15e88777-f4b4-52c0-b43b-337b093ec3a9`，18:42:07 采用。二轮两片各实际生成一次，20:01:41 原卡收到合件与执行原件 `01a236a1-c686-76aa-87c2-f21461be0956`，生产普通登记读回修订 6。制作合件有效 8.94 秒、参考字速 **72.97%**，仍低于 90%。该测量已技术复算，二轮具名核验和独立生产观察继续按原卡读回。

**语速续额发布。** [PR #30](https://github.com/CF-FE/fanren-work/pull/30) 的 `2b58547` 将按失败片续额规则部署到 Mac，Windows 当时装槽位库，常规发票 19:23 暂停。[PR #31](https://github.com/CF-FE/fanren-work/pull/31) 的 `3b07cfa` 补冻结时长、逐槽证据和精确只读取票，部署后保持停发。[PR #32](https://github.com/CF-FE/fanren-work/pull/32) 的 `b0dc584` 在 Mac 与 Windows 部署受管执行桥及受限的二轮历史原件兼容，两端执行关闭。[PR #33](https://github.com/CF-FE/fanren-work/pull/33) 的 `c4eec36` 更新 Mac 源码及 Windows 监督器，按冻结完整指令替换旧提示，隔离请求与实际跨机只读探针均通过。20:33:06 现场读回 Mac 续额开关已启，仅限二轮登记、同一合件及慢段 `T023_010_032`。Mac、Windows 执行开关均关闭，第三轮未登记。20:33:40 生产复读二轮直接结果 `pending`、观察修订 0。须先读到二轮具名有效核验，实际执行另须正式 GPU 窗和两端受控放行。

**二轮正式结论与三轮实际取用。** [凡人 PR #35](https://github.com/CF-FE/fanren-work/pull/35) 的 `14eaccf` 部署到 Mac 后，原负责人同号送达二轮具名核验 `01a236d8-27ad-79c0-b80d-0ec80827230e`。21:21:41.946299 生产读回二轮有效 `not_met`、观察修订 1，采用和核验均引用二轮登记修订 6。普通入口将该核验、二轮登记和失败合件绑定到三轮登记 `97ca6016-bd81-5cea-812c-715a9b6b5537`（产物 v3.1），于 21:24:34.944974 冻结。线上续额实际据此只准第二片 `T023_010_032` 再做一次，首片按原摘要复用。这个业务取用有冻结和实际作业佐证。三轮 `/outcome-uses` 精确读回 404，通用取用回执仍待单独验证。

**三轮执行回执。** 原负责人在原卡 `01a236f0-3645-7454-9472-c934d9e9fe7c` 回签唯一生产票。正式 GPU 窗内，原 Mac–Windows 监督链只生成第二片一次，作业进程 PID `15472`。完成后两端执行开关均读回关闭。首片与二轮逐字节一致，生产登记修订 6 回读合件及执行原件 `01a236f5-47b8-75e9-80e5-ffb4ef76fde8`。同口径技术复算为 8.13 秒、参考字速 **80.24%**，仍低于 90%。21:34 生产直接结果 `pending`、观察修订 0。原具名独审 21:54:42 开始，正式结果另行读回。

**复用来源实装。** [凡人 PR #36](https://github.com/CF-FE/fanren-work/pull/36) 的 `4433b89` 已上 Mac，复用件须匹配冻结摘要和直接前轮已确认的执行原件。独立隔离复验通过了原合件及错登记、误用采用评论的反例。Windows 沿用已装执行桥，实际跨机只读探针通过，受管发票配置及两端执行开关保持原状态。

**其他原卡。** [凡人 PR #34](https://github.com/CF-FE/fanren-work/pull/34) 的 `3277549` 在 Mac 支持按各卡冻结口径核单槽资格。CLOU-126 的 P006、P012、P037 已读回 Windows 原卡工具。P006 已在正式窗内执行 1/1，21:51:21 原卡 `01a23706-2c25-7cb9-98f5-4cf734970e3e` 回件自测 80.28%、仍暂停采用待具名核验。P012、P037 各沿原独立窗口续办，CLOU-125 P006 的监督入口仍在原工程链续办。

### Dot 原计划、受管签收和后续验证

| 原计划 | 原计划 ID、配置版本 | 现场证据 |
| --- | --- | --- |
| 休息，每 30 分钟 | `6ae9569ea2648191b76ffd002538069a`、`0bd573b4dd9c` | P0 标称 12 月 1 日 23:00，原 Dot 回报 22:50:03 定时触发。原生通知 `Sentinel_4a379f4043748191aa2df9dc4f304690`。发生在受管 MCP 22:58:16 发布前。 |
| 工作，每 15 分钟 | `6ae9569d7e708191aa76e68dd4a92d16`、`ea43c8e0c7f4` | 12 月 1 日手动「立即运行」，23:26:23 通知，23:26:27 实际开始。通知标识 `automation-prompt:6ae9569d7e708191aa76e68dd4a92d16:2026-12-01T15:26:23.910582+00:00`。12 月 2 日 08:00 轮实际于 08:02:05 定时触发，原触发记录 `automation-prompt:6ae9569d7e708191aa76e68dd4a92d16:2026-12-02T00:00:00+00:00`。平台未提供独立 Run ID。 |

两条原计划的定时只读回执均已取得，另保留一轮工作计划手动探测。三个回执各读到 3 个授权项目，以及运行时验证项目的 3 页、6 个审计、7 条待签意见，末页游标为空。工作计划手动轮逐页为 2＋2＋2。12 月 2 日 08:02:05 定时轮全页无报错，原六条及排除的第七条均未签收。记录中的通知标识用于追溯触发。

12 月 2 日 08:09:02，服务维护方在现役 `88f8df4` 确认 `managed_poll.write_mode=pilot` 生效。只放行原 Dot OAuth 审计主体 `decision-service-smoke` 在运行时验证项目签收下表六个显式三元组。开窗基线为 6 个审计、7 条意见、0 签收、0 受管票据，08:09:30 用原云端连接再次读回七条未签。P1 由原工作与休息计划后续实际定时运行。CLOU-132 新增的第七条意见 `1c2c217c-5d42-43e2-aae7-bfc6ef3065d9` 继续待签。首轮预期新增 6，另一时段以独立 `poll_id` 复核同一六条、原签收 6、新增 0。服务票 `poll_id` 在执行前保存，丢回包先查 `status`，续办沿原号。原平台计划、实际触发引用与服务票分别留证。两轮正式写入均待现场验证。

P1 六个固定目标来自原云端 OAuth 只读核对，使用意见所见的登记修订。

| 原演练卡 | 审计 ID | 意见 ID | 登记修订 |
| --- | --- | --- | --- |
| CLOU-132 | `50a2bd42-e310-4b26-9981-e97cb9daa574` | `6bc7f98a-f498-427e-a66b-9a63e68a9cfe` | 6 |
| CLOU-133 | `d84a0226-4af2-4b44-b051-6e6372cad9e6` | `b2bfb27d-fc73-40f9-bd6e-1df6cd909dc3` | 7 |
| CLOU-134 | `3a769cac-43fb-468c-9a36-a405b8a0e810` | `f318f78d-0841-4b8b-a1e9-b9939dbf6b63` | 7 |
| CLOU-131 | `cd898332-8a6c-480d-a422-4f799e1630cf` | `640d1b40-016f-4f35-b53f-023061cea949` | 7 |
| CLOU-135 | `24831412-612f-42c1-a179-a247be011ac7` | `bc1f4702-1203-4265-be6c-c80d561803b2` | 7 |
| CLOU-136 | `d2d91481-2add-4cef-a2d6-fde8fd6e0e47` | `fb336918-974d-4aae-bb8c-2e1bebd09920` | 7 |

受管工具的 `complete` 只覆盖指定意见签收。CLI 完整巡查可取得反馈欠项、Multica 原卡和完整报告，需受管宿主、两份角色凭据、共享持久 SQLite/锁和真实调度 Run ID；现有生产 VPS 已安装 CLI，现有 G8 计划暂无这条完整 CLI 绑定的可核回执。分页未完或报告未确认时 CLI 退 1，正常空扫描可退 0。旧报告补传沿原 Run ID，结束的不完整扫描由新一轮使用新号。完整自动巡查另按 [Dot worker](dot-worker.md) 验收。

### 复用案例：跨版本旧卡复核与定时签收

1. **先冻结时间和口径。** 记录巡查批次、严格库内截止和回传后读回时间。按原卡、`unit_id`、候选版本分别计数，演练另计。观察时点、首次入库和最新修订入库各留时间。用原评论、登记及同版结果核对负责人处置，业务达标、正式复验、审计签收分别取证。
2. **逐卡核版本、证据及下一步。** CLOU-121 r6 已有退回留档，先核事发时的登记条件与原账，符合且确有缺项才沿原单元补齐。CLOU-122 r8 从现有独审线程收最终版遮题图的实际呈现格式与尺寸、首读原话和同版高清核验，再由负责人处置。CLOU-138 由负责人核实候选人获准查看、未参与制图、未看过 A/B、说明或先前答卷，按原回程取得指定后交质量队长执行 160×160 盲读。向候选人确认资格时保留盲读条件和材料隔离。先读已有回件与在途 Run，再确定待办。[CLOU-121 r6 留档](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-8464-7f12-a083-6c92e2bb12c9#comment-01a233f9-f525-77d2-9d63-c437fbe9a778) · [CLOU-122 r8 独审线程](http://10.207.56.3:3000/cloud-work/issues/01a22d2f-87b0-7b0e-a023-b9154df34c60#comment-01a2340d-a8fb-70a5-8217-6f3c1e5a2421) · [CLOU-138 人选请求](http://10.207.56.3:3000/cloud-work/issues/01a2321d-711b-73e6-ad13-0fd4516ebe0e#comment-01a232c5-6fbc-7b31-bf43-7e78ce562608)
3. **一单关联多卡，逐卡走原回程。** 本轮信箱工单 `fanren-oldcard-followup-20261202-121-122-138` 已持久化。一个交办号串起三张原 Issue，业务证据各留在原线程，沿原工单回报具名处理人、原评论或 Run、登记和结果，以及欠项与复查条件。依次核信箱落盘、Dot 具名接手、原卡回件和主会话逐卡复核。落盘仅证明已保存交办，当时尚未取得 Dot 接手与各卡完成回执。
4. **定时触发、受管票据与原意见分别核验。** 先用原计划 ID、实际触发时点、可追溯通知及读到末页的结果核 P0；再按原项目和身份核开窗及六个显式三元组。真实定时轮在执行前持久记录各自的 `poll_id`，回包未知沿原票查 `status`。最后查各审计的原意见和 `claim` 事件，核 `opinion_id`、事件 ID、签收人和时间。首轮预期六条各新增一次，另一个时段用独立票读回六条既有签收且新增为零，并核第七条无签收事件。两轮都取齐证据才可验收，随后由服务维护方关闭开窗。[受管轮询验收](dot-mcp-poll-feasibility.md) · [审计原件](audit-contract.md)

## 旧入口收敛与清理回执

切换后的新业务按 [迁移与切换规则](migration-and-cutover.md#上线与旧入口收敛) 使用新路由。已冻结的旧决定、未完 Run 和待传回执由原身份从原号恢复。先读回各工作区生效入口与 Agent 挂载，发现还在使用的旧入口时记录当前调用方、在途量、权属和接续路径，再由对应负责人办理收敛。

| 范围 | 当前状态与后续补录 |
| --- | --- |
| Multica 原生工作流、触发和项目入口 | 已完成并独立读回。Default 原本无旧转派；两个具名工作流 `4a2e1770-6805-458e-9fca-13a026a21a6d`、`422a6ad6-9fd3-4d77-bebf-f394d439fa12` 均已清除 `started_2` 转派，保留各自业务流转及独立审核。原生前后对账为 133 张卡、23 个在途 Run，数量与原记录一致。工作区状态键 `started_2` 保留，路由引用和卡片占用均为 0。 |
| cloud-work 平台 Skill 与 Agent | 12 月 2 日 00:29:14 按原 ID 读回三项 Skill 与三位岗位的新指令，17 位相关 Agent 的 Skill 和 MCP 分配与更新前一致。00:33:39 补记 decision-service 正文的来源，独立读回 revision 5。 |
| mac-work 旧运行入口 | 12 月 2 日 00:28:47，`~/.multica/decision-loop/run` 已切到专用恢复制品 `decision-loop.pyz`，入口为 `recovery_main`。切换保留原配置、凭据和 SQLite 文件，事前 SQLite 快照完整性通过。00:31:15 独立读回确认启动器指向该制品。凡人新检查点继续走项目专用入口。 |
| win-work 旧知识入口 | 00:32:25，win-work 宿主 `~/.multica/decision-loop/run.cmd` 切到同一恢复制品，保留启动器及元数据 ACL、配置、凭据和原 SQLite。00:32:49 独立确认同一哈希、启动器绑定、`recovery_main`、既有知识代理及凡人 bank 映射。 |

### 平台原位修订和制品验收

| Skill | 原 ID 与修订 | 来源 |
| --- | --- | --- |
| `decision-service` | `bc3c9391-77a7-4010-86f9-9bf199c9c1f7`，`3 → 4 → 5` | revision 4 在正文增加项目入口与旧决定恢复规则，revision 5 仅更新 `SOURCE.json`。上游为 Decision Service 仓库 `1b8fc4b`，平台覆盖段与渲染脚本来自 Multica 仓库 `9aa58f5`。两个插件的发行版本沿用上文。 |
| `workspace-coordination` | `f2d07e40-d395-4033-8090-ac15952428c5`，`18 → 20` | Multica 仓库 `skills/workspace-coordination/SKILL.md` 和 `references/decision-feedback.md`。 |
| `multica-backend` | `0699d0f7-5e3e-4a03-a0e9-1b025dcba122`，`4 → 5` | Multica 仓库 `skills/multica-backend/SKILL.md`。 |

同批原位更新凡人项目负责人 `24b84d8a-54b6-4a42-8bf1-221ee61930cd`、win-work Hermes 知识管理员 `7fe827c7-11ad-4afa-ba03-9f883deb16c4` 和 Mike `47bd6ead-eec5-4ab1-a3be-f13d9d8efd2d`。按原项目、规则和宿主选择入口，既有旧单元沿原回件补齐。岗位和 Skill 的平台读回按 API 原件核对。decision-service 生效正文 SHA-256 为 `4f99a3e18d1231655a67a60e367a7acd61c431a9ef40c913bc408f7ee4330a1e`。复做时将 `SOURCE.json` 所指上游原始 Skill 交给 `python3 deployment/decision-loop/render-cloud-work-skill.py UPSTREAM_SKILL_MD`，比较生效正文摘要，再按原 ID 与当前 revision 更新并读回。[平台覆盖来源和渲染步骤](https://github.com/CF-FE/multica-4-dot/blob/9aa58f50a3003a2941702d934a5de1b627387548/docs/decision-recall-loop.md#当前入口)

两个宿主的恢复制品源提交为 Multica 仓库 `f7f041d3118f52795f8b3d0cd01efb25cb43955a`，实际安装的 SHA-256 为 `82fa9dbae7221ec43d6467f1c88ed5c0d7b7c3c537a66b0e6a00050d130a6d68`。发布时在对应源码运行 `sh deployment/decision-loop/build-recovery.sh NEW_OUTPUT_DIRECTORY`，核制品入口和哈希，安装前保全原账本，启动器应固定到已核版本。恢复范围由原检查点、身份、项目、单元、既有采用和冻结请求确定。修复覆盖已有原生采用、无服务 `decision_id` 且尚无结果回件的旧单元。恢复首笔结果后重放应命中同一评论。[构建入口](https://github.com/CF-FE/multica-4-dot/blob/f7f041d3118f52795f8b3d0cd01efb25cb43955a/deployment/decision-loop/build-recovery.sh) · [原决策回收与恢复手册](https://github.com/CF-FE/multica-4-dot/blob/f7f041d3118f52795f8b3d0cd01efb25cb43955a/docs/decision-recall-loop.md)

独立 QA 对最终源码运行 348 项测试与 242 项子测试，1 项依赖 Windows 锁与 DPAPI 的测试在 macOS 跳过。独立 QA 从 mac-work 实际启动器读回同一 SHA-256，并用该制品对隔离 Multica、Decision Service 和 SQLite 验证新旧入口约束、旧首次回件、投递回包丢失重放及知识回件精确签收。一次反馈提交成功但回包丢失的复跑仅发出一次 HTTP 提交。win-work 从实际安装的 `run.cmd` 在隔离 HOME 演练，空新检查点退出码为 2，旧请求沿用原标识，首次采用与结果均取得回件，重放复用同一结果回件，换版本被拒绝，生产写入为 0。mac-work 原账本只读盘点有 2 笔采用尚无冻结结果，其中 1 笔无服务决定 ID，继续由原单元负责。

清退源码已随 Multica PR #4 合入 `multica-4-dot/main`，远端合并提交为 `a93bd4c797a95e87e0012fc6a6ce5cd849e7f24e`。两台宿主现场验收对应的已安装代码制品仍为 `f7f041d`。自然业务的已核登记和回件、后续复验与审计见本手册相应条目。[Multica PR #4](https://github.com/CF-FE/multica-4-dot/pull/4) · [主线合并提交](https://github.com/CF-FE/multica-4-dot/commit/a93bd4c797a95e87e0012fc6a6ce5cd849e7f24e)

## 回退与下一轮负责人

| 触发条件 | 回退动作和复核 |
| --- | --- |
| 服务或 Web 启动、权限或旧回执回归失败 | 服务维护人先停新增受影响写入，排空在途，切回上一验证通过的 `current` 和该版生效配置，复验回环、公网、原有 MCP 与 Web。已有 SQLite 使用兼容的服务版本，若必须恢复数据库，先隔离恢复副本并与切换后回执对账。 |
| 目录错误、登记误授或负责人未撤权 | 服务维护人在同一受管锁内暂停或撤下 `workspace_registration`，必要时回退目录单元。恢复任何临时静态 `register` 前，先从 Multica 核当前原生具名任命、项目范围和程序实际认证身份。只为当前任命且身份核对一致的主体按授权范围恢复。当前空缺或身份存疑时维持关闭。项目规则切换按登记时点决定归属，在途仍沿原 ID 收尾。[迁移与回退](migration-and-cutover.md#回退与切换验收) |
| Hindsight 读回失败、误授权或网络异常 | 服务维护人恢复切换前的三项配置及原凭据，核公网和原路径，再由 Win/网络维护人按原 ACL 与安装器范围处理 reader。回退独立 reader 不改上游 Hindsight 原运行目录。 |
| 网关、平台 Skill 或插件回归 | 网关维护人暂停受影响项目新写，沿原交接 ID 查证，按网关手册切上一版。Skill 用当前 revision 按原 ID 恢复已核正文及引用文件，再核 Agent。插件维护人沿同一原安装入口回到兼容发布，验证 OAuth 与旧工具，保留 App 绑定和受众。 |
| 旧恢复启动器异常 | 宿主维护人先暂停新写，保存上线后的原账本和原件。按宿主从 `releases/before-recovery-f7f041d3118f` 恢复启动器与 `release.json` 并核原制品，mac-work 基线 `77d58ac`，win-work 基线 `d3e061e`。用 SQLite 备份核对，优先沿当前账本补回，保留 Win ACL 和原知识代理。旧自动转派继续停用。 |
| ADR-005 凡人直接结果试点需停用 | 凡人维护方暂停新增 `pilot-*` 调用，保留原 `register/record/flush` 和检查点。服务维护方在发布及 caller 受管锁下，以实时配置为基线仅撤下 `decision_outcome_pilot`，重启同版并核原登记授权、受限查询 403、有独立读权角色的历史读取和不可默认取用。制品故障时可回切 `0.1.0-web-row-outline-4bbbb03ba294`，保留现时账本，高版本恢复后读回原观察和新增的普通登记。回切兼容性已在隔离副本核实。 |
| P1 出现越界、重复或缺可信触发证据 | 服务维护人先将受管写恢复 `disabled`，G8 保留旧票及原输出供对账。回查原 `poll_id` 和实际意见，核第七条及其他意见未被改变。完整巡查失败按 CLI 的原号恢复合同办理。 |

**待验与承接人。** 云端 G8 回传两条原计划的实际 P1 签收票据与逐条证据，主会话独立核验六条唯一签收、跨时段复核和第七条排除。服务维护方在证据确认后关闭 pilot，出现越界、重复或触发来源无法核证时提前关闭。原卡完整追收与写入需由网关维护方、原云端 Dot 和具名接收者在获准项目验收。凡人负责人和原独立审核角色继续核两张首批自然卡的后续同版验收和内部采用；满足条件时按原审计关联办理正式复验和签收。v1 历史、演练与自然业务各沿原口径。P0、手动探测、CLOU-129/130 和六张演练的原回执留作各自验收依据。
