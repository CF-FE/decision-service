# 部署、安全与故障边界

## 当前部署

2026-12-23 起，jp-vps 运行唯一的 Decision Service 实例及目录同步器，保存 SQLite 和 OAuth 状态。Vultr 保留 HTTPS 入口和转发。更新服务时在 jp-vps 核对发行和配置，勿在 Vultr 启动旧实例。见[宿主职责](v2/deployment-runbook.md#宿主路由和凭据边界)和[切换、验收及回退](v2/deployment-runbook.md#跨主机切换与回退)。实际地址、凭据和备份位置由私有运维配置管理。

### 日常备份与旧身份

2026-12-23 启用 JP 协作服务统一备份。北京时间 08:05，JP 的 `jp-backup.timer` 通过 SQLite 在线备份读取生产账本，同时封装 OAuth、审批、Guard、目录和同机 T5 状态。08:20，Vultr 的 `jp-archive.timer` 验签并归档密文。只轮转新归档，保留最近 14 个成功日。恢复私钥由独立工作机保管。见[统一备份与隔离恢复](https://github.com/CF-FE/multica-4-dot/blob/main/deployment/jp-backup/README.md)。

Vultr 旧应用和定时器均已禁用。旧凭据、授权和迁移归档仅盘点，未在本轮撤销。轮换原生读取身份须覆盖共享该凭据的网关、目录同步器和审批读取端。恢复服务时先冻结写入，按最新账本对清审批、执行记录和签收回执，再启用唯一写者。

## 首次部署记录

2026-11-09 云端单实例服务已运行，HTTP/MCP 同记录、真实 Luna 判断、OAuth 发现及登记跨重启已验证；Mac 消费者已按固定版本安装，原生模型配置与反馈工程闭环通过。客户端授权与跨 bank 的最终结果见[交付边界](evidence-and-open-questions.md#当前交付边界)。现有 Hindsight 内部配置是独立路径。本公开文档不记录实际地址、网络拓扑、秘密配置或私有回执正文。

2026-11-09 22:09–22:12（北京时间），VPS 服务与 Mac 发布器均由主分支固定提交 `07cf3d34e6e564e0ca12e70d3a8edcced03fc45d` 构建，wheel SHA-256 为 `1a7d4e9dd906e6928c64e9381e47b4891149ce6331ea5e1e2931245b85e95284`。VPS 已切换 `current`，服务进程与健康检查通过。原配置、凭据与 OAuth 登记仍在原路径，切换前的 SQLite 一致备份及旧发布均已保留。公网 HTTP 和 MCP 读回两条原决定及相同反馈，凡人原两条 webhook 修订均为 `recorded`，待回传为零。

Mac 标准消费者已启用 Herdr 主分支发布 `5d666fcb064a114106a5f50d0c0cefedd307017c`。凡人主分支 `dd2dcb49449538be2fd4af6d71104495f5aebc19` 的普通入口从受管项目绑定生成新单元的冻结输入，读回的发布器及消费者路径指向上述固定版本。原检查点和冻结输入的摘要保持一致。切换期间只做读取验证，新生产单元仍沿原负责人和协调员入口办理。[凡人入口 PR #14](https://github.com/CF-FE/fanren-work/pull/14)

同日续进授权：公子要求云端部署、云端插件安装、本地安装、Harness 连通及全链路测试。MCP 与插件由后续选项进入本轮交付；两个原会话继续只审计复核，三个实现会话分别负责服务/MCP/部署、插件/Skill、Herdr 本地安装与 Harness 接入。代码提交、部署、插件安装、工具可见、实际调用与结果回收分别记录，不以其中一步代替全链路完成。

先复用既有云主机和认证入口，单实例 HTTP/MCP 共用核心与 SQLite；新服务使用独立 OpenAI Luna key，不迁移或合并 Hindsight 现有密钥。插件只配置本服务的调用身份，不能取得 OpenAI/Hindsight 密钥。安装后从云端与本地实际发现工具，分别验证决策、查询、反馈，再沿原 Harness 工程样例核实际应用和结果读回。已有检查不无故重跑，新增传输、安装及部署变更做对应验证。

## 推荐职责分离

先用一个进程跑通 MVP，不以前置价值对照为条件。HTTP API 作为程序入口，MCP 满足云端/本地 Agent 接入，两者共享核心和 SQLite；以私有插件分发 MCP 与轻量 Skill。密钥在服务端保管，复用现有 VPS 和 HTTPS 入口，新增独立服务路由。

- 云端 VPS：独立服务用户、release/current、持久数据目录及 systemd 单元；判断计算由 OpenAI 承担，不需要本服务 GPU。复杂缓存和高可用按使用需要增加。
- 既有协调与执行端：保留任务派发、原检查点接续和业务执行职责；Mac 的 Herdr 消费者按固定提交独立安装，已核真实工程单元的采用、配置读回及结果回传。既有在途 runner 和生产角色未切换。
- 既有 Hindsight：复用已有记忆服务，不复制第二套记忆库。
- 具体部署实例、域名、私网路由和密钥在私有运维配置中管理，不写入公开仓库。

“公共服务”指多个授权项目共享，并非匿名开放。公开源代码不意味着公开运行中的服务或业务数据。

## MVP 联调与运行准备

- 所选运行位置能够启动服务，消费者能够访问所需入口；
- 实际账户可调用 Decisions，调用预算和超时可配置；
- Hindsight 可读取首批配置的相关 bank，来源和部分失败能返回；
- 原 workflow 与角色创建者能消费所选动作/模型配置，宿主不支持的操作明确返回；
- 调用记录、适配器直传的 application/result 与人工纠正可保存、查询，并沿原任务/工作单元及可得执行引用关联，不强求不存在的原生字段；
- 原检查点能持久保留待回传事件，恢复或后续检查点补传原事件；同事件/同 revision 重复接收幂等，质量更新使用新 revision，反馈故障不重跑业务。

小规模 MVP 使用单实例、SQLite 持久记录与原端恢复补传，不先建设完整审计、全库补偿与性能评测平台。已具备的真实账户、入口和宿主工程证据逐项记录；自然任务采用、质量与效率另行观察，不因进程健康或一次样例承诺高并发、HA、端到端毫秒延迟或固定加速倍数。

消耗计量优先级低：只附带现有响应/回执中直接可得的 token、耗时等，缺省留省略/null，不补零、不新增采集或账单链路，现金费用不记录。模型类型/型号与推理强度需要记录，推荐与实际配置分开，实际不可读标未确认；缺消耗数据不影响 MVP 跑通。

## SQLite 运行边界

- 数据库位于服务主机的持久数据目录，与临时目录、代码发布目录分开；若使用容器，该目录挂载持久卷。重启和更新应保留原决策与反馈记录，首版联调核对重启后可读回，不要求搭建高可用平台。
- 多个项目和 Agent 经 HTTP/MCP 访问同一服务，不把数据库文件放到跨主机共享目录供消费者直接打开，也不向消费者分发 SQLite 副本进行写回。
- 服务短事务保存记录；模型/检索等网络等待在事务外。反馈写入成功才确认收回，同事件重投沿原幂等合同处理。
- SQLite 保存决策、已收反馈及关联，原端检查点仍保存待传事件；服务库无法替代原端未回传数据的恢复。记录种类和归属以[架构设计](architecture.md#内部存储与数据归属)为准。

服务使用 Python 标准 sqlite3，持久目录由 systemd StateDirectory 管理；配置和分开的上游/OAuth 凭据使用 LoadCredential。OAuth 登记和令牌状态在独立加密目录保存，限制 8 MiB、512 文件，超限拒绝新写且保留旧记录。单机 SQLite 不提供跨主机共享写入或自动高可用；实际出现多实例写入需求时再评估存储迁移。

## 应用与结果回传

适配器自动直传实际应用动作/模型配置或未采用原因，并在原工作单元/执行 attempt 有结果时直传其引用及已有质量、usage；人工纠正保留。decision_id 随原任务标识保存，角色跨任务按任务单元回收，不等待角色退出。服务端先持久保存再确认接收；原端沿检查点保存待回传事件，恢复或后续检查点补传，不因回传失败阻塞后续业务或重跑业务，不新建总线或独立业务状态机。

结果采用已有测试与原验收信息，不逐单增加人工评价。多项决策关联同一执行 attempt 时，执行成本只计一次，服务判断 attempt 另计；并发墙钟时间不能相加。应用回收率与已知结束单元的结果回收率分开，在途、未知与缺口另列；缺 token 或结果保持 UNKNOWN，关联不等于因果。字段、事件修订、恢复与统计口径统一见[结果回收与效果验证](outcome-feedback.md)，本页不另定义一套合同。

MVP 直传的反馈保存在 Decision Service，可独立运行。凡人 bank 已另行启用 P3 原生 webhook，验证了一条真实历史结果的回收、按文档 ID 补偿与重启读回。生产者由受控命令触发，全库遗漏扫描尚未接入。[生产回收证据](evidence-and-open-questions.md#凡人单-bank-生产回收2026-11-09)

## 隔离与权限

- 复用现有认证与入口设施，服务调用记录不混入其他服务的业务数据库；不要求首版建立动态权限或资源调度平台。
- API key 保存在服务端安全配置中，不进仓库、Skill、项目上下文或日志。
- 用静态配置限定入口/调用者可读 bank 与预算，同权限调用者可共用；问题与候选允许直接提交，不逐场景审批。project_id 或 caller_role 自报值不能扩大读取范围。
- 多 bank 只读直接入首版，不要求逐次批准或先复制共享经验；读取不自动取得 retain、删除或管理权限。MVP 的 application/result 与人工纠正保存在服务记录中，不依赖 Hindsight 混合读写权限扩展。
- 使用最小模型与接口权限；账户/key 权限仍需实施时实际验证。
- 凡人 P3 试点已为凡人 bank 启用回调、配置独立生产者和调用作用域，并向现有服务只读主体加入该 bank。实际凭据与入口配置保存在受控落点。部署前已备份配置与 SQLite，并保留原发布供回退。
- 私聊审批仅记录项目内已冻结的请示和具名核证者转达的答复。原卡交接、业务执行和额度消费由各自的项目入口承接。[私聊审批配置与读回](v2/private-approvals.md)

## 故障处理

| 故障 | 预期行为 |
| --- | --- |
| Decisions 超时/拒绝/返回异常 | 无有效建议时 unavailable / abstain / needs_review，回原路径；超时是否已推理另记处理状态 |
| Hindsight 或部分 bank 不可用 | 用已有上下文继续并注明缺口；关键证据缺失才回退，不凭空补历史 |
| 决策服务故障 | 回到原流程，不让建议服务成为全系统唯一可用路径 |
| 业务执行端离线 | 不声称已派发、执行或接续，沿原执行者恢复 |
| MVP 应用/结果直传失败或响应丢失 | 原检查点保留待回传事件，恢复或后续检查点补传原事件；服务端按事件/revision 幂等接收，缺口可见，不阻塞后续业务、不重跑业务 |
| 后续 Hindsight 写回失败 | 未知/处理中先查原 operation；确认失败后沿原失败处置，显式新尝试与旧操作关联，业务结果不回滚 |
| 输入版本过期 | 接入 workflow 时原执行器采用前复核所依赖状态，失配时按当前状态重新判断；普通问答不虚设任务版本 |
| 模型响应丢失 | 能定位时查已有记录；允许预算内留痕重算纯判断，不能冒充原答案恢复，不承诺恰好一次收费 |
| 模型配置或计划调整无法应用 | 由原创建者/执行器说明不支持的组合或变更，修正候选；不把推荐返回当成已切换/已推进 |
| 业务执行结果未知 | 原 ID 对账，不因模型建议重试而重新执行 |

本项目不承担既有执行器、消息收集器或审批通知系统的修复；这些是独立依赖，不得隐藏在决策服务上线声明中。

## 原登记的封面补证（2026-12-11）

Vultr 原实例部署版本 0.1.0-cover-ccd9ee5daeb0，旧版本 0.1.0-t56-d678f089508e 仍保留。发行 wheel SHA-256 为 ccd9ee5daeb070100f86458f9434edab1c1eb7bfe19bf4e708ef4b1a8a3d65f1。复用原运行环境的依赖锁，不安装其他依赖。核包后业务代码只有 v2_ledger.py 和 project_rules.py 两处变化。原数据文件、服务账号、OAuth 与权限配置均未更改。切换后健康 200，无身份调用返回 401。

仅对已有自然封面窗口和同一登记程序身份开放 POST /v2/projects/{project_id}/registrations/{registration_id}/cover-evidence。普通写入仍保持冻结检查。原修订必须是已冻结目标的 needs_evidence，只有一个 revise 候选，无已执行动作或既有应用。专用请求提交完整 r2，服务端比对原范围、原证据前缀、同卡原生引用、摘要、稳定事件号和规则直选结果。调用方附加真实作者、附件与规则原件核验；该接口不适用于普通 OAuth 用户。r3 起恢复正常冻结约束。失败时按原版本和完全相同的请求核对重复回执。

回退先停项目侧补证新写，核清 r2 未确认和在途请求，保留已生效的补证读取能力。只有无待发 r2 时才可原子切回上一版程序并复核健康，保留线上最新库和 OAuth 数据。历史修订禁止重写。回归覆盖 tests/test_cover_evidence_supplement.py、test_v2_ledger.py、test_v2_outcome_observations.py 与 test_project_rules*.py。

## 召回限时与原登记恢复（2026-12-11）

北京时间 18:19:52 切入 Vultr 0.1.0-recovery-b834d3afd66c。发行 wheel SHA-256 为 b834d3afd66cc3945309373c44df32f3bdb56be50e557b41266bedd46fe27f5c。复用原依赖锁，业务代码变化仅 app.py、v2_ledger.py。切前核清处理中记录和连接，切后本机及域名健康 200，匿名恢复请求 401。服务测试 253 项通过。

CLOU-125 的原决策 b2e218be-1612-4afa-826a-085c307ee7a9 首次耗时 45.008 秒，召回超时，模型未调用。原登记 eb6515e9-6c85-5dc2-8074-0f50d591d18e 于 18:22:17 发起唯一恢复尝试 9454df34-23db-4be2-be98-0889438ca677，8.971 秒完成。fanren-work 当次召回仍超时，证据数 0，模型按原输入给出 retake-segment。r1、r2 保留，r3 补建议，r4 记录采用。部署验证覆盖召回故障隔离，不保证上游始终可用。

回退先停 Mac 恢复入口，按决策号核清 processing、未知响应和待送的 r3。确认无待补选择后，将 current 原子切回保留的 0.1.0-cover-ccd9ee5daeb0，重启 decision-service 并复核健康、原登记各修订和未决项。保留最新数据，禁止重置尝试、恢复旧库或另号重算。

同日 Win 私网 DecisionService-HindsightPrivateReader 在无已建立请求时更新，仅增加超过 1 KiB 的响应协商 gzip，保持鉴权、端口、原文和压缩前限制。reader.py SHA-256 为 d843685d80eb0448c5ce6b748867ba0693b39f57a873a5b5b52cbb45520b6e28。回退可在空闲时停该计划，将部署账号目录 reader-70423b4d.pre-gzip.py 内容恢复到原文件，核 SHA-256 为 70423b4de1e75fb9c914643f14244936cb5f8f662a2ec0ea7e4d4a48436321fc，重启同一计划并复验私网读取。

独立只读查询 fanren-work「11-10 P028 Dylan 语速复核」压缩前出现 8 秒超时，另一次延长探测上限后 33.835 秒成功。压缩后实际调用 retrieve_evidence 用时 6.554 秒，取到 24 条，另一次传输测得 63179 字节压至 17023 字节，首部 5.796 秒、完整响应 7.478 秒。链路仍有抖动，小样本不可外推。该对照未回填原决策。含私网读取回归共 254 项通过。

压缩后另一独立 HTTP 传输探针仍发生 ReadTimeout（读超时设为 44 秒，非生产判断预算）。生产入口继续使用共享截止时间，不跟随探针延长等待。

### Native decision reference

Start the service first to initialize the additive SQLite tables. The trusted host sync runs as decision-service, passing one Guard JSON snapshot on stdin to
`/opt/decision-service/current/.venv/bin/python -IB -m decision_service.guard_import --db /var/lib/decision-service/decision.sqlite3`.
Only the reviewed binding in the packaged guard_source.json is enrolled. Scope is an opaque grant instance ID. For a coordinated rekey stop the pull timer, back up SQLite and verify the original source, revision, watermark and receipts. Change only the projection scope under an immediate transaction after Guard migration. Reconcile the first successful pull against the same source ID before enabling periodic pulls. Never restore a retired mapping. No HTTP import or caller impersonation. Keep the DB private. Reject nonzero exits and alert on missed sync cycles. If observed_at predates the last expected successful cycle, report stale/unknown. A failed import leaves the previous observation intact. Check native revocation and reconcile by execution ID at Guard. Reimport the latest complete observation only, never rerun the action. Sequence cannot decrease, changed snapshots require strictly newer UTC time, and receipts cannot disappear. For rollback stop the sync before reverting the release link. Retain the two additive tables and preserve newer decisions.

### Authorization ownership and rollback

Authorization Guard owns the sole grant ledger, including signed originals, pause and revocation. Decision Service retains decision references and execution observations only. The proposed DS-side importer at 7be06ed was retired before production installation. DS never held a live grant original, so no rows or signing keys require migration. Do not install those artifacts or restore them on rollback. The running HTTP service remains compatible with f5d8197. Retain the native Multica evidence for P023 and preserve both observation tables. If Guard is unavailable, stop protected operations and reconcile from Guard by the original execution ID after recovery. Never promote old approval replies or a local snapshot to an executable grant.

### Delegated decision transport (disabled by default)

The existing confidential G8 OAuth route can transport a decision only when separately enrolled. Neither approval_read nor approval_attest enables it. After independent authorization, configure a systemd drop-in with LoadCredential=guard-delegation.json:/etc/decision-service/guard-delegation.json. The root-only JSON contains exactly client_id (the existing confidential client), principal (github:login), caller_scope (that client's exact scope), project_id (the explicitly enrolled project with approval_read), and key (a dedicated 64 lowercase hex bearer mapped by Guard to this principal). Never reuse the reference reader key. Keep the Guard certificate at /opt/multica-backend/guard.pem. Do not expose secrets to the App, agent, logs or browser. Restart the unit and refresh tool discovery only after both ends are enrolled. To disable, revoke at Guard first and remove the drop-in, reload systemd and restart. Reconcile in-flight requests with Guard. Never migrate the credential to a replacement identity.


### Internal signoff via the dedicated OAuth client

Use get_approval_connection(project_id) to read the live Guard delegation and server_tools. The connector permissions remain separate. Read the original review, candidate manifest and request before deciding. For an eligible pending item use decide_delegation(request_id, revision=1, choice, reason) with approve, return or escalate. Use get_delegation_receipt(project_id, request_id) to reconcile a timeout. A decision never grants production execution. If the connection is unverified, stop this action. Detailed operator instructions are in multica-4-dot/authorization/docs/delegation.md. G8 service identities default to three calendar years from the original mandate start (Asia/Shanghai). The fixed identity_expires_at is independent of OAuth token expiry and the ongoing business mandate. Stop at expiry. No rolling, automatic or periodic manual renewal.
