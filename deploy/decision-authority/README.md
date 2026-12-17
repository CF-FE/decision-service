# Decision Service 受控原件导入

仅用于已单独批准接入的正式签发者。默认签发清单为 `[]`。CLOU-121/P023 保留 Multica 原生单一来源，禁止在这里登记。v2 的经办核收、建议、看板记录和项目读权限均不授予签发权。

## 部署与隔离

在 Guard 同一 PostgreSQL 实例由可信 DBA 以 `psql -X -v ON_ERROR_STOP=1 -f schema.sql` 安装。检查新 schema 和两个表的 owner、ACL 及函数权限。仅 DBA 可调用接收已验证原件的内部函数。不要将数据库凭据或通用 SQL 入口交给签发者或 Guard。Guard 安装脚本仅授予读当前记录及对 logical_id 的行锁权限，触发器阻止改写该列。原件保存在 original，当前版本保存在 grant_record，两个表同事务更新。随主库备份并在恢复后核对最新撤销记录及凭据世代，无法证明连续性时停用相应绑定。

将 authority.py 安装到 /opt/decision-authority，固定可信 PATH，使用 Python 3.10+、OpenSSL 3 和管理员专用 psql 或受控包装程序。代码、包装程序及 /etc/decision-authority/issuers.json 均只允许管理员修改。仅 DBA 可从受控终端执行 `python3 -IB /opt/decision-authority/authority.py < signed.json`。仅供本机运维使用，无 Web 写入口，不接受调用者传入信任根。不要记录凭据或完整原件。部署空清单时用空对象验证拒绝，不做线上签发测试。

## 原件与核验

签发者在其独立安全环境中保管 Ed25519 私钥。管理员核实身份、唯一权威来源和准入范围后，清单每项仅含 logical_id、source_id、payload、confirmation、public_key。前四项精确匹配原件，最后一项为 32 字节原始公钥的标准 Base64。一个逻辑号只能有一个信任锚。移除公钥只阻止后续导入，**不撤销已有登记**。撤销时先在执行侧暂停，再登记有权签署的撤销原件、核对原执行号及回执，最后退役锚。密钥丢失或不可信时先保持执行侧停用，经独立核验后再处理换钥。

原件仅含 logical_id、source_id（UUID）、revision（从 1 连续递增）、state、payload、confirmation 和 signature。payload 字段与 Guard 的 workspace、project、issue、agent、action、purpose、candidate、policy、level、independent、max_uses、valid_from、valid_until、approver 完全一致，时间用 UTC 整秒 Z。签名输入为 ASCII 的 `decision-service/grant/v1` 加一个 LF，再接移除 signature 后用 Python json.dumps(sort_keys=True, separators=(',', ':')) 规范化的 UTF-8 字节。signature 是 Ed25519 签名的标准 Base64，evidence_sha256 为签名输入的 SHA-256 小写十六进制。签发、暂停、恢复及撤销均须独立签署。见隔离示例 [test_authority.py](../../tests/test_authority.py)。

首版仅允许 active。后续在 active 和 paused 间切换，或进入终态 revoked。锁定同一授权行直至提交。完全相同的当前版本重传返回 unchanged，旧版、跳版和换对象拒绝。执行时由 Guard 对照已绑定的版本、摘要、状态、有效期、身份及业务条件。登记成功不表示可执行，新版生效前须核对 Guard 绑定。超时或响应丢失先按原号核当前版和原件，补同一份回执或原件，禁止重做业务动作。独立签名验证测试使用临时密钥和模拟 psql，数据库联测另在隔离环境执行。

## 聊天短答

由具备独立签发资格的原授权人核实问题、简答、身份和实际范围，在外部签署整个原件。confirmation 必须同时绑定在信任清单和签名内。字段为 channel（codex、dot 或 multica）、question_id、reply_id、question_revision、reply_revision（正整数）、question_sha256、reply_sha256（原文 UTF-8 小写 SHA-256）、respondent（等于 approver）、meaning（仅 explicit_grant）。ID 须为渠道内稳定唯一标识，转述沿用原渠道及原号。原始明文不传入。缺可核验的独立签名、身份或原问答，原意不明或仅对样板表态，均不得导入。程序不解释自然语言，也不把普通聊天自动转换成许可，模型、Agent 和 DS 无签发权。

同一渠道回复在首版记录上有唯一索引，不得用于另一授权。后续状态变更保留原始确认，另签变更版本。切勿删除历史来复用答复。若旧测试库存在无 confirmation 的原件，隔离旧记录，不将其视作有效批准。
