# v2 本地运行与验收

本地实现包含项目规则 CLI、项目账本、审阅 Web、审计 MCP 和 Dot 单轮巡查。服务保留 v1 的原调用身份和数据；v2 使用新增的 SQLite 表及逐项目授权。部署示例只描述入口，生产授权、替换服务和修改定时计划另由对应负责人办理。

## 启动和身份

通过 `DECISION_SERVICE_CONFIG` 指向私有测试配置，给 `db_path` 指定新的隔离文件。用仓库现有环境启动服务：

```sh
.venv/bin/python -m uvicorn decision_service.app:create_app --factory --host 127.0.0.1 --port 8768
```

服务端 `callers` 的每份既有程序身份可按需新增 `v2_grants`，形如 `{"项目 UUID":["register","read"]}`。项目须已在该身份的 `project_ids` 中。缺省给予零项 v2 能力。各岗位只配置实际职责：

| 岗位 | 私有配置和入口 |
|---|---|
| 项目执行方 | `register` 写自己的登记；`read` 查项目投影。v1 决定、反馈和补传继续绑定原身份。CLI 使用受管的 Git 仓库、发布 ref、场景路由、私有宿主检查点。[项目规则 CLI](../../skill/decision-service/SKILL.md) · [登记和统计合同](registration-contract.md) |
| 云端 Dot | 为所属项目配置 `read`、`audit`，用 `v2_auditors` 将项目 UUID 映射到具名 `caller_scope`。项目实际授权的 Multica 网关另配置目标项目、原生发送成员及线程工具。`python -m decision_service.dot_poll` 每次执行一轮。沿两段已有巡查计划复用同一持久状态。[巡查参数与回执](dot-worker.md) |
| Web 审阅者 | `v2_web_logins` 的键为独立生成且长度至少 32 的登录密钥，值为专用 Caller，含独立 `caller_scope`、所辖 `project_ids`、空 `bank_ids` 及逐项目的 `["read","review"]`。通过 HTTPS 同源打开 `/review`，在部署前缀下为 `/decision-service/review`。登录交换 HttpOnly、Secure、SameSite=Strict 的八小时会话，注销后旧会话失效。Caddy 示例包含页面、两个静态资源和 v2 API。[审计操作合同](audit-contract.md) |
| 知识维护人 | 给项目配置 `read`、`curate` 和实际可操作的项目 bank。知识维护入口仍核原卡、活动 Run 和原生身份；服务的 Hindsight 凭据仅需读权。 |

项目原账、场景与切换窗取自执行端受信配置。相同检查点重启后先读冻结归属。测试用 `exercise` 样本与历史 v1 卡不进入自然统计。服务展示的是已同步的项目投影，服务端未收到的本地登记由来源端待传账追收。

## 案例归档与复用

已完成且范围明确的审计可从知识维护人的原 Run 关联案例。用 `python -m decision_service.case_link --help` 查看参数。输入包含 `native`（原有受限知识入口所收的 `comment_id` 和 `case`）与 `finding`（`scope`、`reason`、`evidence_refs`）。显式给出项目、审计 ID、已审结论修订、原 Issue UUID、检查点、现有知识 CLI 绝对路径和私有持久 `--state` 文件。服务地址和本角色凭据沿用 `DECISION_PROJECT_SERVICE_URL` 与 `DECISION_PROJECT_TOKEN`。命令复用原知识入口校验来源、核实 Hindsight 原文、发布原线程回执；用稳定的原操作号登记案例修订。审计回包丢失时重放同一输入，已确认的原生回执从检查点读回。服务或原知识入口未确认时保留待核。

项目执行方可调用 `POST /v2/projects/{project_id}/cases/recall`，输入 `{"query":"同版封面小图"}`，`bank_ids` 可选。沿 Hindsight 召回顺序，服务只返回有权读取且能匹配有效审计结论、案例修订和原文 SHA-256 的内容。在新登记的 `case_refs` 写入所用引用、原件以及它实际改变的选择或核验。另一项目的案例还须具备来源项目的 v2 访问权及对应 bank 读权。更正处理中、原文摘要改变或当前审计失效时，旧引用继续可追溯，本轮跳过未核实案例。现有 v1 的普通跨库召回仍可按原权限使用。

## 隔离复跑

在 Decision Service 仓库运行：

```sh
.venv/bin/python -B -m pytest -q
.venv/bin/python -B tests/integration/verify_v2_handoff.py
.venv/bin/python -B tests/integration/verify_cross.py
```

原卡交接演练默认使用相邻的 Multica 仓库，可用 `--multica-root` 指定检出位置。真实的 Decision Service、Dot CLI 和两套 MCP 网关接入模拟的下游原生 HTTP。演练先核对非法定位在登记前被拒，再用从服务读回的 UUID 查到原父评论。模拟评论落地后断线，核对原卡只投递一次、重启后原号找回、错误作者与版本无法签收、具名回复可读回，原业务状态及 Run 数保持。Herdr 演练核对 v1 请求与反馈回包丢失、结果修订及原动作次数。三张既有 v1 原卡仍作为历史对照。

### 浏览器联验

浏览器联验需要 OpenSSL、Python Playwright 和可运行的 Chromium。已有 Playwright 的环境可以直接执行。Playwright 装在另一套兼容的 Python 3.11 环境时，传入该环境的 `site-packages` 路径。安装了系统 Chrome 的宿主可加 `--channel chrome`。

```sh
.venv/bin/python -B tests/integration/verify_v2_web.py
.venv/bin/python -B tests/integration/verify_v2_web.py --playwright-site /path/to/playwright/site-packages
```

缺少浏览器依赖的复核环境可在临时依赖层运行，项目依赖锁文件无需修改。

```sh
uv run --locked --with 'playwright>=1.59,<2' python -m playwright install chromium
uv run --locked --with 'playwright>=1.59,<2' python -B tests/integration/verify_v2_web.py
uv run --locked --with 'playwright>=1.59,<2' python -B tests/integration/verify_v2_review_controls.py
```

复核工作台按当前项目权限显示项目原名。由已有 Multica CLI 登录身份执行 `python -B deploy/sync-project-names.py --workspace "$WORKSPACE_ID" --project "$PROJECT_ID" --output ./v2-project-names.json`，可重复给出 `--project`。脚本逐项核对返回的 workspace/project UUID，并整体写出可信名称。把输出原子安装在服务 SQLite 同目录，文件名保持 `v2-project-names.json`，供服务账号只读。刷新浏览器即重新取名。同步失败保留已发布文件，缺少可读名称时展示项目 ID。

在腾讯 `cloud-work` 启用工作区审阅时，为一个已有的独立 Web 登录设置 `workspace_web_review`。配置含 `caller_scope`、`workspace_id`、`source_user_id` 和原受管项目名录的 `directory_path`。使用原登录令牌及 Cookie。每次请求只从新鲜且工作区与来源均匹配的名录取得活动项目的 `read`、`review`。审阅写事务取得锁后再次核对范围。项目从活动名录移出或名录过期时，派生权限随之失效。`max_age_seconds` 默认为 600 秒。回退时移除此配置，恢复该登录的原静态项目范围。其他身份沿用各自原授权。

脚本启动临时 HTTPS 服务和 SQLite，用合成凭据登录，在浏览器核对跨项目拒权、自然样本翻页、三轮提交，以及认可整改与不认可后经 Dot 回件确定留档两种终审路径。原卡写回依赖独立的网关演练。最后验证 390 像素视口的列堆叠、横向溢出和退出后的读权撤销。`--artifacts` 可将截图写到指定临时目录。测试浏览器单次接受回环服务的自签证书。

### 受管服务发布前核对

1. 用现有发布脚本构建 wheel、带哈希的运行依赖和模板。记录源版本、wheel SHA-256 与已复跑证据。在独立目标目录安装 wheel，核对已打包的 Web 静态文件和运行入口。[构建与部署命令](../development.md#mcp-与部署)
2. 记录现用发布、入口和服务身份。对持久 SQLite 做一致备份并核对可读，保留原 OAuth 状态和旧发布。服务继续由 systemd 以原服务用户运行单 worker，凭据通过受管配置及 `LoadCredential` 注入。核对 v2 执行、审阅、审计和知识身份分别具备所需项目授权。
3. 在目标机验证合并进原 Caddy 路由的 HTTPS 前缀、静态文件与 v2 接口，并读回 v1 原决定、反馈与历史 OAuth/MCP 访问。新包的 Web 登录和 v2 试点身份分别走原外部入口验证。原配置和旧发布保留至目标环境签认。
4. 项目授权、网关线程契约或原账读回异常时，按受影响场景暂停新 v2 登记。保留持久库、已有 v2 待办和回执，用原号续办。需要回切发布时预先验证旧包仍可读旧账，并保持已产生 v2 事项的可核路径。[切换与回退](migration-and-cutover.md)

启用自然试点前，项目负责人需提供切换后获准的新问题与原线程，核定场景维护人、有效规则 ref、目标和业务验收人。运维需核对 HTTPS 入口、专用身份、持久库备份及恢复；云端 Dot 要用实际定时身份读回两套 MCP 和完整扫描回执。按场景回退时保留两套原账和所有原交接号，待传项沿原归属续办。[切换与回退](migration-and-cutover.md)
