# Windows Hindsight 私网读入口

2026-12-23 已核实生产 Decision Service 从 jp-vps 访问 Win-work 独立 reader，认证召回成功。下文的 VPS 和 `VpsPrivateAddress` 指运行服务的 jp-vps。Vultr 仍提供公网入口。

换宿主时同步核对 EasyTier 请求与回包规则、Windows 防火墙的实际接口和远端地址、reader 的 `source_ip`。虚拟网卡重建后重新核对接口绑定和关联监控的最新采样时间。回退服务宿主时保留 reader，按[跨主机回退步骤](deployment-runbook.md#跨主机切换与回退)恢复原来源。

Decision Service 可以通过一条受管的私网 HTTP 连接调用 Win 上的 Hindsight。Win 原生 API 继续使用 loopback，现有公网 HTTPS／MCP 仍供其客户端使用。VPS 无需读取 Win 原生凭据，也无需为这条连接启动 SSH 子进程。

## 接口和权限

| 接口 | Win 上游 |
| --- | --- |
| `POST /v1/default/banks/{bank}/memories/recall` | 同一 bank 的原生 recall。接收非空 `query` 和 1–4096 的 `max_tokens`，使用原生响应。 |
| `GET /v1/default/banks/{bank}/documents/{document}` | 原生精确读取，保留响应中的原文与标识供 Decision Service 核对。 |

读入口核实际 TCP 来源和独立 Bearer 凭据，忽略代理转发头。只向 Win loopback 转发已登记 bank 的两种操作，直接拒绝 bank 枚举、模型反思、写入、删除、管理和未登记 bank。调用方在 Decision Service 内仍须取得项目与 bank 授权。凭据清单及 Win 上游凭据均使用私有运行配置。

生产监听限 Win 的 VPN IP 和专用端口。Windows 防火墙同时限定 VPN 接口、Win 目的和获准 VPS 源。须先确认两端现行 VPN ACL 准予这条 TCP 流及其响应。HTTP 部署需要核证传输位于加密管理网内。若需 TLS，安装时传已获准服务器证书与私钥，且确保服务实际使用的客户端能验证证书链和服务器名称。

## 安装与切换

1. 从同一主分支发布版本取得 `deploy/hindsight-private-reader.py` 和对应安装器。核对发布的 SHA-256。按现网 Decision Service 与当前网关授权的交集配置 bank；包含应用需要精确读取的已授权 bank。为私网 reader 单独生成随机凭据，并按原秘密管理方式分别保管 VPS 的明文和 Win 的 SHA-256。源仓及命令记录只保存来源和摘要。
2. 在 Windows 以获准的安装身份调用 `deploy/install-hindsight-private-reader.ps1`，提供 `ReaderPath`、`ReaderSha256`、`WinPrivateAddress`、`VpsPrivateAddress`、`VpnInterfaceAlias`、`Port`、`RequestTokenSha256` 和 `AllowedBanks`。如启用 TLS，再提供 `TlsCertFile` 和 `TlsKeyFile`。安装器创建独立任务和精确防火墙规则，以 LocalService 运行。管理员只在 Win 侧将原生凭据落入受限文件。先核 LocalService 可执行既有 Python 与读取本任务各文件，并核任务、监听地址及启动恢复。
3. 保留 VPS 的原配置和秘密文件作为回退。配置发布者切换前，在服务进程用户和网络环境中，用仅对本次进程生效的临时设置试读。使用原 45 秒预算与原查询串行读两 bank，分别核 HTTP、适配器状态和条数；对现存文档验证精确读取。核匿名、错误凭据、错误源、越权 bank 和写路径均拒绝。样本、结果和错误回执仅保留脱敏元数据。
4. 私网实测通过后，由 VPS 发布者在一个配置差异中更新 `hindsight_base_url`、`hindsight_api_mode=native` 及独立凭据来源。让该次发布加载配置，复验两 bank、现有 exact read、服务健康与公网 HTTPS／MCP。用通过后的实际结果判定切换。
5. 需回退时，由同一发布者将上述三项连同旧凭据来源一起恢复，先验原路径可管理。再按需要通过 Windows 安装器的 `-Action Remove` 移除自有任务、防火墙规则及安装文件。Win 原生 Hindsight、已有 SSH 路径与公网插件的发布独立维护。

安装器监听成功只表示本机启动。生产验收以 VPS 服务运行身份的读取和原权限边界为准。

### 独立 Python 运行目录

如果现有 Python 的目录 ACL 不允许 LocalService 执行，可为 reader 单独准备受保护的运行目录。在 Win 的 `D:\Hindsight\tmp\dsr-runtime-<8 位小写十六进制>\runtime` 放置 CPython 与固定版本的公开依赖，保留包来源和版本，并用同一 LocalService 身份执行 `python.exe -I -B` 检查解释器、依赖导入和运行目录。暂存目录由管理员和 SYSTEM 写入，LocalService 只读及执行。仅收录解释器和依赖文件，排除 Hindsight 的凭据、配置、日志、缓存和私有包。

为每个文件生成一行 `相对路径 空格 小写文件 SHA-256 LF`，相对路径用 `/`。按序数顺序排列相对路径，对合并后的 UTF-8 内容计算 SHA-256。安装时传 `RuntimeSourceDirectory` 和 `RuntimeSha256`。安装器对暂存目录和复制到 reader 目录中的运行文件分别校验，再以 LocalService 启动。验收后清理暂存目录。卸载时清理 reader 自己的运行目录，Hindsight 现有运行目录的 ACL 保持原样。
