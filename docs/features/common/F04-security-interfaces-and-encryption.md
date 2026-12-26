# F04 — 安全能力与设计决策

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-17 |
| 影响范围 | `jiuwen_memory/common/security/`、API PEP、各接入形态、存储加密及相关模块规约 |
| 验证范围 | 安全契约、第三方替换、故障、生命周期及各接入面业务回归；见「验证要求」 |
| 规范契约 | [S10 安全横切契约](../../specs/S10-security.md)、[S02 记忆接口层](../../specs/S02-memory-api.md)、[S07 公共组件层](../../specs/S07-common.md)、[S06 存储层](../../specs/S06-storage.md) |
| Refs | #143、#222、#270、#280、#282、#293、#372、#382、#389 |

## 背景与维护边界

早期请求入口从 payload 的 `actor_*` 字段生成调用身份，攻击者可冒充另一个已知主体。
安全改造先固定接口，再分期实现认证/加密、授权/隔离与审计完整性。认证解决「你是谁」，
授权解决「你能对哪些资源做什么」，数据保护解决「绕过 API 取得落盘内容后能否读取或篡改」。
三者不可互相替代；限流、并发预算与绑定策略同时保护认证和服务可用性。

本页统一描述当前安全能力、设计取舍和边界，不按提交、同步日期或整改轮次追加流水。
早期 demo、异步接口草图和 PR1 过渡方案不作为当前实现要求；历史文档由 Git 保留，
逐次复现与验证笔记只在本地 security-plans 保存。本页不是“所有问题已关闭”的证明。

维护约定：安全能力变化时刷新本页现行描述，不因上游合并、基线适配、门禁与验收等工作
在 `docs/` 新建文档或追加过程笔记。现有 specs 继续承载契约、模块 AGENTS.md 继续承载
实现地图，涉及它们的事实纠偏同步更新既有文件。阶段性接口备忘已整合到既有 specs，
安全能力特性文档只保留 F04。MemoryAPI 方法名和请求参数保持稳定；读取明文新增明确的错误返回，底层插件契约按公开能力演进。
本次不合并或删除独立的模型服务 SSL、存储 SSL 等上游专题文档。

源码中的历史 `F05 §...` / `security.md` 简称是早期安全架构来源注记，不指 SSL 文档；
现行设计以本页、冻结契约以既有 specs 为准，不执行旧草图中的接口或默认值。

## 1. 能力状态与威胁边界

非文档层级检索回读保留请求 Scope 的 GET 校验，并沿用同一 access 在实际归属 Scope
授权成功后才读取或解密正文。授权代理注入归属校验回调，KV、隐私和加密包装不能丢失
此回调。PostgreSQL 先读取候选坐标，再按获准完整 Scope 精确取值，避免并发新增归属
绕过授权。仅在返回前过滤不足以保护存储读取边界；拒绝实际归属时传播权限错误。

KV 扫描的 Scope 与 key 前缀均按字面匹配。Redis 普通扫描和维护扫描共用 glob
转义，覆盖反斜杠、星号、问号和方括号；普通扫描在批量读取前校验完整字面前缀，
使委托扫描的记忆列表同样受隔离保护。不采用仅在返回前过滤的方案，因为它仍会
读取其他 Scope 的值；也不禁止标识符中的 glob 字符，以保留现有合法数据的访问。
回归覆盖五个 Scope 维度、特殊字符及组合、Unicode、bytes/string 键、空结果、
扫描后过期、异常扫描结果的读取隔离、列表及迁移扫描的匹配模式。

| 能力域 | 当前状态 | 边界 |
|---|---|---|
| 认证与凭据 | 支持 dev / api_key / trusted、memory/sqlite KeyStore 与凭据状态 Registry；Compose 容器内 ROOT 凭据运维 | OAuth 资源服务器、跨副本共享 KeyStore（redis target）未实装 |
| 资源保护（PR1） | loopback BindingPolicy、令牌桶/不限流、信号量 WorkloadGuard、有界 HTTP | 令牌桶与并发预算是进程内状态，不提供跨副本总配额 |
| 静态加密（PR1 / PR1-1） | local KeyProvider、ENC1 KV/FS 装饰器、统一装配开关及索引部署保护契约 | 索引依赖加密卷或后端加密；远端依赖部署方核查；KMS/Vault/HSM 未实装 |
| 授权与隔离（PR2） | 唯一 PEP/PDP、Grant/Delegation 真源、角色和空间两轴、代理代写 | 私有委托配置不等于动态管理公开接口 |
| 审计记录 | 普通 AuditLogger、认证/业务判定留痕、真实 actor 和请求关联 | 普通日志没有链式防篡改保证，保留期由部署方管理 |
| 审计完整性（PR3） | 可选 chained_hmac、内存 / SQLite 链式 Store、LocalKeyProvider MAC 与受保护审计 | 外部锚点无产品实现；未装配返回 unsupported，本地密钥轮换状态不跨重启保存 |
| 隐私分级与用户访问控制 | 可选正则分级、持久化前脱敏、隔离片段密文和独立 Passkey 查看 | 处理环境可信且可使用原文；覆盖文本和文档派生文字，旧库须迁移，LLM 分类及分级 TTL/cloud/share 执行未实装 |
| 记忆投毒检测（memory_guard） | 可选正则检测器、规则级来源门控、持久化前判毒；11 条规则覆盖七类（C1-C7）；CRITICAL × 不可信源阻断 | 仅正则模式；C4 凭证外传槽合取严格致召回偏低；非语义级检测，提示注入变种覆盖有限；未来 `memory-poisoning-detector` 模型经预留 Producer 接口接入 |

身份和目标资源必须分开。`AuthContext.actor` 恒为 org 非空、user/agent 恰一的已认证
单主体；资源 `Scope` 则可以按 `principal_path` 表达 user/agent 层级。资源坐标、URI、
metadata、业务请求头不能替代认证身份。`Role.ROOT` 来自服务端认证事实，不从空 Scope
或目标形状推导；普通主体不能通过签发接口自行取得 ROOT。

隔离和加密不覆盖所有攻击面：向量、摘要、缓存、embedding 队列与原始资产应分别评估
暴露面；已认证但恶意的主体仍受授权限制。TLS 终止、网关信任链、Secret 分发、数据库/文件
权限、备份与日志保留属于部署边界，不能因 API 鉴权或 KV 加密就宣称全部受保护。

### Anthropic Messages 出站调用

[Anthropic 文本模型](F14-anthropic-messages.md)在出站清单声明查询文本和模型地址，限定 HTTPS，禁止在地址中嵌入凭据、查询或片段。连接校验默认使用公共 CA，可按既有模型设置加载自定义 CA。客户端禁止重定向，对外错误不回显响应正文。认证由 SDK 使用当前绑定的密钥生成，拒绝进程级请求头覆盖认证、协议版本和传输控制字段。进程级附加头仅允许发往装配时显式配置的 HTTPS 网关，探活和业务调用均在发送前复核地址。

[网关附加请求头](F15-llm-gateway-headers.md)由实例引用的环境变量提供，绑定到原网关地址。
拒绝重复字段、换行、认证覆盖或协议版本覆盖。头值不进入 SDK 的请求参数调试日志。
实例指定 `llm_auth_mode: x_api_key` 时，首次发送及重试均只允许一个与当次密钥匹配的
`X-Api-Key`。客户端仅转换同一密钥的 Bearer 头，遇到重复或其他凭据时拒绝发送。

受控测试可以显式为单个 Anthropic 模型实例设置 `params.skip_tls_verify: true`。此时仍使用
HTTPS，但客户端无法验证对端身份，凭据和内容可能泄露。仅使用合成数据和临时测试凭据。
该例外默认关闭，不能由全局参数开启，不能与自定义 CA 并用，且仅限装配时指定的网关。

### 本地视频源文件准入

目标记忆的 WRITE 权限不代表对服务端任意媒体文件的读取权。内置视频 Normalizer
在实际读取前使用服务端 `local_media_roots`，按已判权的落点 Scope 五维精确选择目录。
无绑定默认拒绝，绑定不可通过 content、assets、metadata 或工具参数声明；不同 Scope
需要分别配置，不能把包含多个租户数据的父目录当作通用白名单。策略与 privacy 独立。
匹配对象是 `RawPayload.scope`，不是认证主体：启用归属判定后，落点归一为 org/space，
user/agent/session 均为空，此时仅绑定 org/space；未启用时沿用实际落点的各维。

支持绝对本地路径和绝对 file URI，拒绝依赖进程 CWD 的相对输入；原资产引用、文件名
及视频投影结构保持稳定，新增部署目录绑定。
接入方须先创建并配置合法导入目录；旧部署未配置时视频读取会明确拒绝。拒绝以 ROOT
角色或关闭隐私开关代替源文件准入，也不以新增通用媒体上传服务扩大本轮范围。

解析后检查真实路径归属，拒绝父级穿越与网络文件来源。POSIX 从打开的配置根目录
描述符起步，核对装配时记录的设备号/inode，再用 dir_fd 和 O_NOFOLLOW 逐段打开；
根被另一真实目录替换时拒绝，正常更换导入根需重新装配。描述符由显式 try/finally
上下文成对托管，流包装失败也必须释放；
Windows 用句柄固定祖先目录、拒绝 reparse point 并禁止删除共享。
从经过检查的普通文件句柄复制到任务私有目录，后续 ffmpeg/ASR/VLM 仅消费副本，
不重新打开原路径。每次暂存使用独立子目录，同一任务重复暂存相同文件名不会覆盖旧
副本。副本随任务结束或失败清理，复制失败清除未完成副本并报 BackendError；输入
目录应由可信服务维护，不能用
路径准入替代主机文件权限或抵抗已控制主机的进程。受信代码注入的自定义 backend
自行负责其数据源边界，不是请求方可配置的绕过开关。

残余风险：路径准入不能识别硬链接的原始来源；根外文件若被硬链接到导入根内，仍可被
当作根内普通文件读取。不能依赖符号链接/reparse point 检查覆盖硬链接；导入根及其
父目录须由可信服务维护，限制不可信主体的写入、链接与目录替换权限，必要时将导入区
放在独立文件系统。该能力不抵抗已掌握相应主机文件权限的主体。

验证涵盖五维不匹配、相邻前缀目录、路径穿越/链接逃逸、空策略拒绝、文件副本稳定性，
并保留多模态路由、端口传递、写入/异步摄入与检索回归。竞态回归在公开路径解析边界
注入替换，覆盖根被真实目录替换与根描述符固定后的相对打开；另验证流包装异常后所有
已申请描述符均关闭、重复暂存及复制失败分类。平台不支持创建符号链接时
相关用例显式跳过，POSIX/Windows 分支在对应 CI 主机验证。

## 2. 认证与可信上下文

### 2.1 开放实现与具名身份

认证、授权、防护、密码学能力经 Factory/Producer 和具名依赖组合；差异由 capability
声明，不按封闭 AuthMode 枚举或 target 白名单在核心分支。宿主须在配置解析前注册插件，
没有外部 entry-point 自动发现。SDK 一次 `assemble_runtime(config=...)` 即可取得
`runtime.authenticate(Credentials(...))` 和 `runtime.api`；认证返回 SDK surface 的
可信上下文，业务方法仍显式传 security。认证使用同次装配的 Authenticator/Registry
和并发预算；缺少安全配置、已关闭或预算耗尽时明确拒绝，不隐式启用 DEV。
独立 `build_configured_security_runtime(config)` 每次新建安全图，只用于独立装配或
显式注入，不能用它再次构建配置来寻找已有 SDK 的安全实例。
请求认证在接入边界执行，API 消费其结果；composition
root 装配同源 Runtime 不意味着把协议解析或认证执行塞入 MemoryAPI。

- DEV 无映射时产出 `local/developer` USER；Root API Key 产出 `system/root` ROOT。
  不使用空 actor 或 `org="*"` 表达特权。DEV 仅用于显式本地开发，并受回环绑定限制。
- DEV 映射用服务端预设标识选择具名身份，未知或缺失标识拒绝。映射是开发测试能力，
  不是生产凭据系统；HTTP 显式配置已有 Runtime 时不被便捷映射覆盖。
- 固定 DEV 通过认证器 `params.role` 显式选择 user/admin/root，缺省仅 USER。默认无认证头
  请求不获得跨 org/user 特权；这是最小权限边界，替代早期为业务兼容默认 ROOT 的方案。
  需要跨组织联调的脚本须显式配置 ROOT。role 不取请求头或 payload；固定 role 与身份映射
  互斥，映射仍按每条配置决定角色；非法值启动拒绝。所有 DEV 继续限制本地回环。
- 默认 USER 同时收紧管理面：`audit`、`verify_audit`、`admin_get/set/all` 的系统根资源
  需要显式 ROOT；`create_space` 可由本 org ADMIN 执行，跨 org 需 ROOT。成员、空间策略及
  空间状态管理不等同于组织角色：空间授权启用时仍按归属/有效成员治理轴及授予上界判定，
  USER 有治理权仍可成功，ADMIN 不是全空间超级管理员。MANAGE_PRINCIPAL/MANAGE_POLICY
  是最低 ADMIN 的动作契约，不是这些空间入口的实际动作或新发布的主体网络管理接口。
  各形态加载方式、完整受影响入口及角色迁移见现有 [配置指南](../../zh/API文档/config.md#默认-user-的管理入口迁移)。
- API Key 先按常时间 bytes 比较部署级 Root Key，再由 PrincipalKeyStore 验证主体 key。
  非 ASCII 错误 key 不应将认证拒绝变成 TypeError/500。主体 key 禁止签发 ROOT。
- Trusted 必须有明确网关信任边界；身份材料由网关注入，角色从服务端 Store 查询，
  不是信任调用方自述 role。默认要求 gateway_key；只有显式 allow_no_gateway_key
  并已建立受信反代/mTLS 等网络边界时才允许不配，不作为普通部署缺省。
- HTTP / CLI / MCP 默认 required；未配置认证时 fail-closed，DEV 必须显式选择。
  不恢复 PR1 早期的隐式 DEV 或 `permission.default=allow_all` 兼容注入。

单节点 JiuwenSwarm EE 镜像可在首次路由时为每个租户签发 USER 密钥。Runtime 只通过本机卷上的 Unix 套接字提交通信主体并接收状态，密钥经专用卷交付给只读挂载的 AgentServer。启动时由受信宿主核对文件指纹，调用 `restore_user_key` 重建用户验证信息。管理员密钥不进入共享卷。该功能只持久化安装卷中的租户凭据，未实现通用的持久化密钥库或跨重启的撤销记录。

PrincipalKeyStore 的 memory 实现保存 Argon2id hash，不保存明文；SHA-256 fingerprint
用于定位和凭据引用，不替代慢哈希验证。当前显式参数为 time_cost=4、memory_cost=128 MiB、
parallelism=2、hash_len=32、salt_len=16；这是当前实现参数，不在本页宣称外部标准合规。
缺 argon2-cffi 在装配期拒绝，不降级到明文或单轮 SHA-256。未命中路径补 dummy verify，
避免明显的存在性时差；已经 verify 过候选时不再重复补一次。测试取中位数检测量级差异，
不是对网络端到端恒定时间的承诺。

**SQLite 主体凭据与本地运维**。三套 Compose 为单实例配置持久化凭据库。常规认证与
内存实现共享 Argon2id、撤销复核及角色规则。凭据保存完整 Scope，角色按 org/user/agent
登记。早期三维库升级时保留并撤销缺失作用域的旧凭据，由操作员核对后重新签发。

独立运维进程只装配认证、凭据与审计及相关密码学依赖，同 UID 读取服务配置与密钥来源，
通过标准输入认证 ROOT。在服务初始化与运维之间使用凭据库同目录排他锁。运维只以现存模式
打开两库，检查 schema、版本、文件属主与权限。新建 SQLite 凭据、审计及锁文件使用
0600。普通历史审计库在服务启动时可由属主收紧权限。已存在的 journal、WAL 和 SHM
文件须通过同样的文件检查，日志模式由已有卷决定。当前支持本机持久卷和可信父目录。

普通与链式审计均先记录授权决定，再执行签发、盘点或撤销，成功写入结果事件才输出结果。
授权通过后才拒绝非法盘点主体和撤销指纹，审计中不保存非法指纹。角色冲突等失败也要记录结果，避免把授权成功误读为已签发。签发记录目标角色，不记录明文及原始异常。
普通写入首先执行 INSERT。链式追加沿用 CAS 与有限重试，共享同一具名审计实例。
每个维护进程复验现有链的稳定快照及活动 epoch，维护失败与服务实例的降级闩独立。
提交结果不明确时按指纹盘点，已提交但丢失结果审计的签发按指纹撤销后再重签。
操作及恢复步骤见[交付运维说明](../../../deploy/delivery/OPERATIONS.md)。

### 2.2 来源、时效与在线撤销

`RequestSecurityContext` 只由受控入口签发：服务端 request_id、开始时间、surface、peer
和可信 attributes 与认证事实绑定。进程内调用也须经显式 Authenticator；ContextVar
仅用于日志/trace，不作为授权身份真源，请求退出必须 finally reset，未认证不返回默认身份。

固定的 `Scope` 仍是可变 dataclass。安全边界复制 actor 与 Store 内对象，来源证明绑定
全部安全维度；构造后原地修改 actor 或替换可信属性会使 PEP 检查失败。拒绝为了浅冻结
问题修改全局公开 Scope 类型，也不扩展 PermissionManager 的冻结签名。

唯一 PEP 先验证来源、完整性、时效和凭据状态，再读取任何空间事实、业务 Store、缓存
或创建 fallback space。需要在线复核的身份按 `(credential_type, credential_issuer)`
访问与认证器同源的 Registry；缺指纹、未知 issuer 或撤销均失闭。SDK、Server AUTO 与
显式 Runtime 注入必须同样绑定真实真源；替换时先健康检查再替换，不能留旧 issuer。
Server 通过 API 包公开装配入口取得已绑定的 ServerRuntime，入口审计与业务审计同源，
关闭路径由该句柄统一负责。绑定和一致性校验留在内核包内，不由 Access 访问 API 或
MemoryRuntime 的私有成员；ServerRuntime 在上游 MemoryRuntime 生命周期协议上增量
提供安全组合与审计，不改变冻结的 MemoryAPI/安全 ABC。
Root Key / trusted gateway 等 capability=false 的身份可以有审计指纹，不能仅据非空
credential_id 猜测撤销能力。AuthContext 不携带 Callable、Store 或 `acting_user` 授权结果。

### 2.2.1 本机安装令牌（`local_token`，本机记忆服务 F17 决策）

- 单机部署用每安装一份的随机令牌替代共享 API Key：内核只存 SHA-256 摘要，SQLite
  `install_tokens` 表登记 `install_id`、主体、角色与撤销状态；`install_for_digest` 供本机服务
  把请求归属到安装。
- 主体规则放宽为「user 或 agent 至少一个非空，space/session 必须为空」：JiuwenSwarm 等安装的
  主身份是 agent，要求必须带 user 会把 agent 身份挤进 user 轴，破坏五维直映射；反过来强制
  user 也会让纯 agent 安装无身份可用。项目空间仍是每次调用的 target 维度，由 PEP 判定。
- 边界：令牌文件与安装记录同属一个系统账号，**不防同账号冒充**；它解决归属与撤销，不是
  多用户隔离。首次拉起服务时还没有任何令牌，故发现探活端点为无认证的 `/local/health`
  （只回显 nonce 与数据目录），能力查询 `/local/status` 仍需令牌。
- 本机 Portal 的 `portal-operator` 会话令牌始终以本组织 `USER` 身份登记。宿主可为该会话绑定
  一个已连接安装，使记忆页在本机管理上下文内解析并复用目标安装自己的有效令牌、主体和项目
  范围；扫描与接入仍只按独立 Operator 身份授权。该绑定不提升目标安装或聊天 Agent 的角色，
  不传播到其他浏览器会话，也不能跨组织或提升为 `ADMIN` / `ROOT`。
- 历史导入只对绑定已连接目标安装的 Operator 开放；浏览器不能提交目标、来源身份或写入身份。
  声明项目共享记忆能力时写入目标安装项目共享 `Scope(org, space)`，未声明时保留原个人导入。
  确认前展示目标、可读成员和出站目的地，范围或成员变化后须重新确认。管理请求只使用本次
  Operator 身份作准入、预览、读者查询和出站配置读取，确认后的后台任务及实际写入使用目标
  安装的有效令牌，经标准 MemoryAPI PEP 检查空间写权限；管理属性不传入写入。来源由服务端
  从已授权根目录探测，可以尚未接入，来源应用只用于归因。每次提交前复核目标凭据、项目、
  来源和授权，目标撤权或断开后停止写入。任务和授权留在 Portal 私有目录，共享来源行按命名
  空间写入 Local 账本并共用引用和未确认操作保护，不能误删其他入口的写入。
  Windows Local 初始化为缺失的 `root` 和 `data` 创建当前用户私有目录。导入按实际访问
  核验任务库或账本及其目录，存在的 SQLite 附属文件也须核验，正常缺失不视为异常；
  拒绝重解析点，不修复已有 ACL。文件 Owner 可为当前用户或内置 Administrators，DACL
  仅授予当前用户；管理员 Owner 的隐式能力不属于普通用户隔离范围。确认完成数据库初始化
  和复核后才创建批次。列表和选项保留来源，显式导入操作返回 `AgentImportStorageError`
  （403）。无法安全完成任务收尾时，修正存储问题并重启 Local 服务后按原规则恢复，不自动重跑。
- `data_dir/maintenance/*.secret` 属于同一信任边界。它是本地一次性管理授权，不是跨用户
  凭据；服务拒绝符号链接、非普通文件和 POSIX 下组/其他用户可访问的文件，并在实际变更前
  原子领取，避免并发重放。
- 与既有认证器并存：只有模板显式选择 `authenticator.default: local_token` 的部署才加载，
  API Key / dev / trusted 路径不变。

### 2.3 接入迁移与业务连续性

HTTP / CLI / MCP 通过认证中间件和共享 API 契约显式传递 security；MCP 保留上游完整
扁平参数、必填项和默认值，框架 ctx 不进入 Schema。stdio 从 AGENT_MEMORY_API_KEY
提取材料；Streamable HTTP 逐请求读取 Bearer/trusted headers 与真实 peer，缺请求
上下文时失闭，不回退到服务端进程环境变量。API Key 载体不等于 OAuth 2.1 资源服务器。

legacy handler 的 security 必填，已删除 legacy_request_context 与 payload actor 自述
桥。`actor_*` 身份声明显式拒绝，而 audit 的 actor_agent/actor_session 是历史查询
过滤项，不能当调用身份。插件适配器由 composition root 注入可信 provider，缺失即拒绝
进程内路径；示例/评测显式走 DEV 认证器，不从被测目标 Scope 构造“认证身份”。
DEV 自身范围访问由真实 Authorizer 判权；跨组织管理须显式 ROOT，不借空 Scope 或 allow_all。

### 2.4 Trusted 主体初始化

选择 Trusted 配置后，空 memory 注册表需要在同一服务内预置主体。早期测试借用
API Key 认证器的 Store 签发不用的 Key，再替换入口认证器；这种做法依赖内部实现，
并把主体登记不必要地耦合到 API Key 的签发与撤销。

现在由受信启动代码调用 `jiuwen_memory.api.register_trusted_principal`，向实际 Trusted
认证器登记组织内的 user/agent 和 USER/ADMIN 角色。函数按增量能力委派同一 Store，
不导出实现类、不查看生命周期依赖清单来猜 Store，也不要求了解网关厂商或上游登录协议。
协议仍是专用 gateway_key 与固定身份头，角色来自服务端注册表。

内置 memory Store 分开保留显式登记角色和凭据记录。同角色登记幂等，角色冲突拒绝，
与 Key 签发共享状态锁，避免并发产生角色分叉。API Key 的旧签发/撤销行为保持：
只有显式登记的主体在最后一把 Key 被撤销后仍有 Trusted 角色，原 Key-only 主体不受影响。

拒绝用自动生成的废弃 Key 模拟登记、开放匿名注册、信任 X-Role、在初始化时写 ROOT，
以及给旧 ABC 新增必选抽象方法。入口只做受信启动初始化，不交付动态改角色/停用、
HTTP 管理接口或持久化产品；管理认证和持久化需要独立设计。契约见 S10，验证覆盖
纯 Trusted 配置、无 Key 登记、身份与权限负例、幂等/冲突、并发和旧插件兼容。

### 企业版 Team 集体记忆

企业版选择 Trusted 网关密钥模式，避免仅凭身份头建立信任，也无需按用户分发和维护密钥。
部署工具为每个命名空间提供一把服务密钥。组织、空间和用户由 AgentServer 根据登录上下文确定。
用户只在服务端注册为普通 USER，保留组织、Bot 空间和原始用户 ID 以便授权和审计。
集体存储键缺少用户轴，需同时校验项目与团队的用户归属和成员身份。
允许宿主维护本用户的成员名册，不授予组织管理权限。仅凭身份头无法证明调用来源，
生产部署必须隔离服务端口和沙箱出站流量。

## 3. 授权判定与真源

### 3.1 唯一 PEP/PDP、角色与路由

MemoryAPI 是唯一业务 PEP，Authorizer 是唯一 PDP。旧 PermissionManager 仅保留历史
兼容，不进入生产判定链、不双写授权状态。标准链在时效/身份检查后，依次执行管理角色
闸门、ROOT、org 硬边界、owner-cover、Delegation、Grant、默认拒绝。空间链继承前缀
并执行其独立两轴判据；不能用普通 Grant 绕过管理角色闸门。

管理面角色闸门终局：ADMIN 只管本 org，系统根资源和 VERIFY_AUDIT 等要求 ROOT；
ADMIN 不是“天然可读所有内容”。普通 READ 与 READ_AUDIT / VERIFY_AUDIT 不互认。
ROOT 可跨 org，但资源归属仍来自经过校验的目标，不能将默认落点误写成认证 actor。
未实现的主体角色管理网络接口不能因动作枚举存在就被宣称可用。

RoutingAuthorizer 只使用服务端资源事实选择策略，未命中进入明确安全 fallback。
组合策略任一可达 delegate 为 test-only，组合也为 test-only，生产装配拒绝。
路由字段查询共用既有 capability，不增加第二套授权入口。
拒绝结果带稳定 reason，允许结果带 rule；依赖故障传播 BackendError，不伪装成 403。

### 3.2 Grant、撤权与 Store

Grant 构造边界冻结动作集合，公共导出只有一套值对象，不做丢失 grant_id/revoked 的
新旧类型转换。服务端生成 grant_id；公共管理与 PDP 使用同一具名 GrantStore。
legacy 接入透传 actions 与 expires_at，授权响应返回服务端生成的 grant_id；撤销须携带
该 ID，不退回按 grantor/grantee 元组匹配，也不从业务 payload 推导调用身份。
`revoke(grant, *, security)` 保留为适配入口：除 grant_id 外的请求字段均不参与定位或
鉴权。客户端保存 grant 返回值，或通过 `Grant.for_revocation(grant_id)` 构造 ID 引用；
旧的无 ID 条件撤销必须改为保存服务端 ID，不能自动恢复宽泛条件匹配。

撤权从真源读 ID 对应的真实 grantor，按 REVOKE_SHARE 判权，再原子检查 grantor
未变化才执行撤销；不能信任请求带来的 grantor，也不能把随机 ID 当授权凭据。未知 ID
幂等无副作用，重复撤销不刷新原 SQLite 撤销时间。旧 Store ABC 不增加必填方法，
通过公开 GrantManagementCapability 的 get_grant/revoke_if_grantor 完成；不访问实现
私有钩子。管理域只允许一个共享 GrantStore，singular/plural 方法是同一真源的两种视图。
create_grant 在单真源内原子创建：相同 ID/记录重投幂等，冲突或撤销重放拒绝，抛异常
不得留下此次创建的有效权限；内存先复制后发布，SQLite 在同一事务提交或回滚。
这是 Store 级按 ID 幂等，不承诺丢失网络响应后的新 grant 请求自动去重。

memory/SQLite GrantStore、DelegationStore 对同 ID 活动记录执行全字段更新；撤销单调，
不接受重放复活。内存读写复制可变 Scope，防止对象别名绕过锁内检查。SQLite 委托
allowed_spaces 使用带 encoding 标记的 JSON，不据内容外观猜编码：旧空串/单值兼容，
旧含逗号行有歧义时拒绝，由可信运维依据原集合重新写入；坏 JSON/未知版本不变成无限制。

### 3.3 有限委托与代理代写

委托依服务端 DelegationStore 逐次复核，不凭上下文中的 ID 直接放行。进入委托判定后，
失效委托不静默回退 Grant。判据覆盖主体、有效期、动作、资源范围、空间 allowlist、
凭据与会话绑定；普通主体、角色或 metadata 不自行产生代理关系。

PR1 DEV 映射只证明单主体，没有凭据到委托记录的绑定入口。经确认采用私有服务端
装配过渡：委托存储只由 Authorizer 选择，Security 在启用凭据委托绑定时通过公开
DelegationSourcesCapability 复用其唯一实际真源（按对象身份去重）。不按 target、实例名
或私有字段推测，也不回退构建 `default`；没有或有多个不同真源时拒绝启动，重复暴露
同一个实例则允许。未启用委托绑定时不增加这一唯一性要求。

委托相关的 `security.<name>.params` 配置只保留指纹到 delegation_id 的 delegation_bindings，以及可选
可信初始化 delegations；不再接受 delegation_store 选择项，旧配置需删除该项。拒绝保留
双处选择或隐式默认回退，因为它们会让认证绑定和授权/撤销各自选择存储，增加配错风险。
Authorizer 仍可独立用于业务判定，依赖生命周期由统一装配根管理，不转移到 Authorizer。
这不是原始 token 到用户的映射，不接受 HTTP payload 或客户端 header 指定被代理人；
初始化也不能复活撤销记录。

代理代写适配限于 USER 级单主体 agent 与具名用户委托。PEP 由有效记录派生资源归属和
作者标记，认证 actor 仍是实际 agent；PDP 再复核真源与委托人当前空间内容权。
成员撤销影响下一次判定；治理操作不借用委托，不自动创建 fallback 空间。
`_delegator.` 是私有服务端投影前缀，剥离客户端同名前缀；author_principal/author_agent
是系统保留键。检索使用派生资源坐标和系统谓词，审计记录真实 actor，而非伪装为用户。

### 3.4 插件能力与资源所有权

新增能力独立于旧 ABC，不改变既有抽象方法集合或对外 MemoryAPI/AuthContext。
管理、委托真源、凭据真源、空间事实、入口路由和资源依赖通过公开类型契约表达，
不再以 getattr 探测未声明的私有方法。组合策略完整透传声明，实例生命周期内保持稳定。

只实现旧 GrantStore 的第三方插件仍可用于只读判定；未声明管理能力时，grant/revoke
统一返回 UnsupportedCapabilityError，不伪造成功。显式设置
globals.require_grant_management=true 的完整管理部署在装配期校验，缺能力拒绝启动；
要求同时约束显式 Runtime/PDP 替换后的最终真源，不仅约束默认配置实例。
该选项默认 false，不能无故阻断既有只读插件。不同 GrantStore 的扇出写入拓扑始终拒绝。

SecurityRuntime 和无认证 SDK 的 MemoryRuntime 都持有明确的安全资源所有者。
组合对象声明由本装配根拥有的依赖，借用资源不列入；授权 Store、原始 AuditLogger
及完整性 provider 声明的链 Store/KeyProvider 均纳入所有权图。受保护审计 wrapper
不再单独拥有同一连接；普通审计也必须关闭。根按对象身份去重，先停止使用者
再关闭依赖，重复关闭幂等。对象只关闭自身，不各自级联关闭同一共享 Store；关闭故障
记录并传播错误、继续释放其他已确认安全的资源，失败项可由资源所有者再次 close 重试。
停止未确认时保留使用者依赖与 leader 锁，不把清理通知的 best-effort 语义用于安全屏障。
assemble 返回的 API 可通过独立关闭能力释放其 Runtime；多个包装共享
资源时在装配阶段显式共享生命周期根，已关闭句柄不得用于新的健康装配。
Runtime 沿用上游非等待关闭：入口封闭后由单个收尾线程等待后台任务及状态写入结束，
再释放锁、回收自有 loop 和依赖。close(wait=True) 等待同一结果并报告异常，重复等待
不重复清理。文档模式的 watcher 准入/同步工作屏障仍可在停止请求阶段等待。
共享安全视图直接关闭同样执行后台停止屏障，不等待可能阻塞于资源根锁的收尾线程；
拓扑/状态短锁与资源清理锁分离。仅有 close 能力的额外注入组合也交由同一所有者释放，
Server 不在非等待返回后直接关闭它。排队的旧代 watcher 工作不能在关闭后进入数据面。
创建回滚包含取消/中断；启动失败按创建清单释放本次新建资源，不误关既有借用依赖。
具名缓存由 AssemblyContext 持有，只有同一上下文按 producer/name 共享；新装配
即使名称相同也建立独立实例和生命周期，不能通过全局 reset 打断存活实例。跨上下文
共享外部 Runtime 必须显式注入并绑定所有者，关闭只失效自己上下文的缓存。拒绝
将暂时 health 故障当作盲重建理由。插件构造尚未返回的内部资源由插件自己局部清理。
契约细节和扩展边界见 S10。

## 4. 空间、内容与返回快照隔离

`org > space > principal_path > session` 是资源覆盖模型；user 与 agent 在认证上是同级
主体，在资源上可按空间 policy 的 user_agent / agent_user 排列。纯 Scope 前缀或物理
路径不授予权限；Grant 和 Delegation 都须由 PDP 检查，非 ROOT 不越过 org 硬边界。

SpaceAwareAuthorizer 保留上游内容轴/治理轴、成员角色、归属主体档与作者规则，但终局
收敛到同一 PDP。PEP 从 SpaceManager 读取可信事实，客户端 metadata 不能覆盖空间
policy 或委托人事实。授予上界仅 ROOT 免除普通成员限制；ADMIN 不自动获得内容权，
普通成员不能自提。空间类型与 owner/owners 清单按当前代码维护在既有 specs。

检索把系统隔离谓词与用户 filters 外层 AND；路由和可读空间剪枝不被用户 filters 覆盖。
跨空间部分成功保留独立错误明细，授权后端全失败返回 BackendError，不折算为“没有权限”。
缓存、索引候选、后台队列同样不能绕过真源复核；路径/符号链接等本地文件边界由对应
存储实现维护，不把旧 demo 的 normalize_uri_parts 草图当作通用安全保证。

文档编辑不能以“路径位于根目录内”代替内容授权。文件名及路径坐标只接受单个分量，
领域存储在现有写锁内、落盘前根据影子记录验证所有受影响块的归属，包含标题及分隔符。
未登记正文或同正文存在未授权的有效/归档副本时拒绝编辑；同用户共享画像沿用 API 已授权
Scope 集合。拒绝仅过滤 `../` 的方案，因为合法的 `MEMORY.md` 也可能包含其他主体的记忆；
也不为此迁移现有目录布局。验证覆盖路径变体、跨 Scope 正文/标题/跨块编辑拒绝，以及
本人跨块编辑、共享画像多 agent 副本同步和失败补偿。外部编辑器及直接文件系统访问不在此
API 保护范围内；无法归属的手工新增正文须先完成索引同步，再通过接口编辑。

返回对象也是授权边界：

- list 一次取得当前分页与对应真源权限上下文，逐条 READ；不能用第二次分页校验旧内容。
- inspect/trace 对每条 MemoryUnit（包括祖先）的 Scope、作者与类型/管道路由判权。
- get 保留请求 ID 前置检查，选定 as_of 版本后对最终返回快照再次 READ；同 ID 的内容
  并发变化或另一个历史版本不能沿用旧权限。get/inspect/trace 共用快照权限投影。

经验条目在具备 `org + space` 的目标上，`get/list` 会把空间内容动作改判为 UPDATE，
并关闭「本人所写」附加集合；普通成员路径因此需要 editor 的基础 UPDATE 权限。
个人空间的唯一用户归属主体可点读本空间的系统经验。该例外仅适用于 `get`，且请求条目
和实际返回快照均按各自的真源类型、作者和空间进行判断。该例外排在委托判定之后，
适用的委托已声明时以委托结果为准。
Portal 经验详情先检查经验条目的读取权限，再按原任务的 Scope 检查内容 READ。
来源任务和会话仅在记录的组织、用户都与认证身份一致且来源鉴权通过时展示。
当前 `inspect/trace` 仍按 READ 判权，未应用该经验特例，也不经过经验检索 Selector；
有空间 READ 权限且知道条目 ID 的成员仍可经治理读取取得完整经验条目。这是直接读取
限制的现有覆盖缺口，不能把 `get/list` 的限制解释为所有查看入口均已收紧。

历史读取采用保守边界：当前请求条目与实际选中版本都必须可读。本页不改变公开 MemoryAPI、
权限查询接口或 frozen 值对象；门禁整改不能以删除逐条安全断言换取绿测。

Runtime 注册的周期 HIERARCHY 也不能沿用一次性许可。API 显式注入绑定 home 的准入回调，
每轮读取、构建派发和持久化批次前复验原注册上下文的可信来源、到期及在线凭据状态，
刷新空间事实后复验 WRITE/UPDATE 权限及空间可写状态。回调失败即拒绝，不降级放行；
security/actor 不向 Engine、Job 或 Composer 传递。确认无写入时报告失败，部分写入则
保留已完成计数与修复要求；这不提供撤销已开始底层调用或跨进程写入 fencing 的能力。

### 4.1 dreaming 与生命周期

保留最新上游的 evolve 三态、candidate/interval、fan-out、损坏记录隔离与取消/恢复机制。
注册、每 tick、恢复与逐桶调用经同一 PEP/PDP。服务端 created_by 保留五维 actor 并附带
私有 `_request_context_v1` JSON 字符串，记录角色、原认证/到期时间、凭据指纹、issuer、
复核 capability、委托 ID 和可信环境，不保存原始 token 或进程来源证明。

恢复只信任服务端私有注册表；仅有 actor 的旧记录跳过，不补猜身份。坏字段/未知角色/
无时区时间/非布尔能力拒绝并隔离。tick 构造新的受控请求，但不刷新认证期限；凭据与
委托仍逐次回真源验证。capability=false 保持冻结语义，如需停止其长期注册，须通过
受控管理路径注销，不能仅因有指纹擅自变成在线复核身份。

注册与 tick 的独立授权检查都保留。Runtime 先停止 watcher、新调度和摄入准入，等待
摄入与调度器在飞任务收尾后，再释放 dreaming leader 锁、自有 loop、依赖资源，避免双跑。
公开 MemoryRuntime 提供 authenticate 和上游 start/start_background/close；Server 门面转发而不访问私有端口。
身份上下文留在 API 安全边界，不透传到业务控制/检索/存储端口。

## 5. 静态加密与生效范围

CryptographyProvider 与 KeyProvider 独立，通过具名依赖共享实例。存储消费同步加解密
契约，provider 不自行读取根密钥配置；密钥装载归 KeyProvider。不使用异步草图强迫
同步 Store 内部 asyncio.run，也不通过接口暴露加密根密钥。

local 信封采用独立随机 data key 和 AES-256-GCM；根密钥经 HKDF 按 purpose/org
派生包裹密钥，再包裹 data key。新写 ENC1 v2，读兼容 v1。v2 内容 AAD 绑定完整 Scope、
用途、metadata、object_id、format_version、key_id/epoch，包裹层亦绑定用途、org 与
KeyRef；跨资源复制或篡改头部不能成为合法解密。v1 按旧派生/AAD 只读兼容，不冒充 v2。

非 ENC1、未知格式、缺字段、AAD/tag 错误或未知密钥代均 fail-closed。不提供
allow_plaintext 开关，不把解密失败返回为明文或密文。旧明文须离线迁移或显式使用
未加密 Store，不能在同一加密 provider 中静默降级。

### 5.1 KV/FS 应用层保护

加密在字节存储边界完成，避免在 add/search/get 等业务入口重复接线。显式选择
encrypted target 仍受支持；`globals.storage_encryption_enabled` 默认 false，开启后
统一保护全部具名 KV/FS 端口、消息 KV、外部注入 KV 及 raw 别名。开关严格接受 bool
或 true/false 字符串；关闭不拆除显式 encrypted，也不迁移旧数据。只装配 provider
不会自动加密数据。RoutingKVStore 应在加密层内。

KV 只加密 value，key/Scope 保持可寻址；get/mget/scan 解密后返回，list 解密后按原
MemoryUnit 语义过滤、计数和分页。FS 的 key、返回 ref 和后续别名须映射至稳定
object_id，更新不能换对象标识；未提供该能力的后端不能包装为 encrypted。
FS 绑定完整 Scope、用途、对象标识与版本作为 AAD；整对象有界读写，默认明文上限
64 MiB，密文有独立上限。get 支持字节或流；篡改、明文、错误密钥、越限和无效流均拒绝。
不提供 append/mv 的额外保证、分块加密或 MemoryAPI 资产上传/下载流程。

公共 StoreManager 解析边界检查完整 encryption_inventory 与公开端口对象一致性，
不允许替代 manager 绕过保护开关。插件通过公开 StoreEncryptionBinding 声明底层依赖、
provider 和格式，自动包装按 Producer/config 选择实现并按对象身份复用，避免重包 raw
别名。缺少保护清单或无法证明全部可切换端口受保护的动态 manager 拒绝装配。
具名依赖使用同一 AssemblyContext 缓存；包装回填不污染其他装配，启动失败仍由上游
资源所有权机制关闭本次新建依赖，外部注入的借用后端不转为隐式所有。

### 5.2 索引及治理数据库的部署保护

全文、向量、图、融合、实体索引、Markdown 真源、SQLite 文档影子索引以及审计、
权限、Grant/Delegation SQLite 库采用部署侧磁盘、卷或后端静态加密。直接把索引字段
套 AES-GCM 会破坏分词、ANN、排序和过滤，因此保持现有检索算法，不实现密态检索，
也不引入应用层全库解密再检索流程。运行中的应用、ES、LLM 与检索消费侧仍处理明文。

托管配置的内置 SQLite 覆盖文件包含非密模型设置与受保护凭据引用；POSIX 下新文件以 0600
创建，拒绝非私有或非当前用户所有的既有文件，各平台拒绝符号链接或非普通文件。其他
平台的文件访问保护由部署方保证。模型 API Key 经既有 local CryptographyProvider 与
KeyProvider 信封加密后存入同库的独立 model_credentials 表，普通覆盖只保留不可变
引用。加密根密钥在实例覆盖库旁的 .model-key 文件，由已有 provider 管理私有文件权限；
不是入站认证 KeyStore，也不以模型 API Key 作为根密钥。凭据目录须由当前用户所有且
不可被其他用户写入；已有凭据缺少根密钥时拒绝解密，不重新生成密钥冒充恢复成功。
保护能力不足时该字段只读。该保护不替代部署磁盘保护，数据库与根密钥一并被读取后
不能承诺凭据仍保密；移动实例时需保持或迁移路径绑定与密钥，不承诺任意拷贝可解密。
统一静态加密开启时，内置托管配置装配拒绝该组合，不能另写明文文件绕过部署保护。
在 Portal 切换模型服务时，网址、API Key 和模型名要一起保存。同一个服务内调整模型名
可沿用原 Key。加密保存 Key 时同时记录服务地址，重启后也会检查两者是否匹配。

插件注册 at_rest_locations 声明实际持久化位置，不使用配置层 target 白名单；未知
能力、替换插件未重新声明或位置不明均拒绝。每个具名实例的 at_rest 声明包含
method（volume/backend）、reference 和匹配实际配置的 bindings。AtRestLocation
将部署证明与位置约束分开：SQLite :memory: 可免部署证明，db_path 仍固定；ConfigSource
初始覆盖及运行时位置变化拒绝，重新核查后重装配。Markdown/shadow 须显式指定 root/db_path。

Linux 启动器验证 LUKS2/dm-crypt、ext4 内部 journal、完整块设备加密路径及本机 Docker
daemon，将 local/online/postgres 的持久化 named volumes 替换为加密挂载下的 bind，
并生成应用配置及保护声明。加密 overlay 显式使用发行配方原有的应用身份
（local/online 为 0:0，postgres 为 10001:10001），使既有 SQLite 文件能按原属主重开。
启动器按该身份准备应用数据目录、配置与 0600 主密钥，旧布局中的主密钥原地校正属主并只读挂载。
POSIX 本地密钥提供方验证文件类型与服务属主；权限为 0400 或 0600 时可直接从只读挂载加载。
ES 数据目录、Milvus 的 etcd/MinIO 依赖、Postgres WAL 等
须随实际数据布局一起覆盖。普通目录、远端 daemon 和 Docker Desktop VM 不借用本机
挂载证明。初始化、解锁与离线迁移由管理员显式执行，不自动格式化旧盘或覆盖既有密钥。
操作说明见已有 [部署 README](../../../deploy/encryption/README.md)。

管理卷初始化显式选择 ext4 与 journal，并在关闭临时 mapper 前核查实际类型、
has_journal 特性及非零内部 journal inode；挂载检查复用相同的 journal 判定，缺失或
无法核查均拒绝。工具路径仍从系统目录解析并规范化，不依赖 mkfs.ext4 的 argv[0]
别名语义：它在部分发行版是 mke2fs 的符号链接，解析后裸名调用会受宿主默认类型影响，
可能生成 ext2 却返回成功。显式参数与产物核查共同保证初始化交付既有契约要求的形态。
失败关闭已打开的临时 mapper 并保留新镜像；旧版生成的 ext2 不自动重格式化或迁移。
这是管理卷可用性与产物一致性约束，文件系统类型不改变 dm-crypt 的块层加密能力。

远端服务及其他操作系统由部署方实施静态加密并提供核查记录。应用只验证声明及位置，
不将布尔声明冒充远端磁盘的密码学证明，也不持续监控管理员替换宿主挂载。
卷密钥与应用根密钥分别管理。备份、快照、导出及临时数据离开保护卷后须独立保护；
开启开关不会自动迁移明文，关闭也不能让 raw 端口读懂旧 ENC1 数据。

```yaml
memory_api:
  globals:
    storage_encryption_enabled: true
    storage_encryption_cryptography: default
    storage_encryption_kv: {target: encrypted}
    storage_encryption_fs: {target: encrypted, params: {max_plaintext_bytes: 67108864}}
  cryptography:
    default:
      target: local
      params: {key_provider: default}
  key_provider:
    default:
      target: local
      params: {key_file: /secure/application.key, create_key_file: false}
  fulltext_store:
    default:
      target: elasticsearch
      params:
        hosts: https://es.internal:9200
        at_rest:
          method: backend
          reference: operator:es-volume-verification
          bindings: {hosts: 'https://es.internal:9200'}
```

### 5.3 显式明文记忆维护

开启加密不触发启动迁移，也不在 get/search 中尝试转换旧数据。内置 provider 通过可选
格式识别能力拒绝非信封输入；格式识别不是认证，也不证明输入一定是合法明文。
正常 get/list/search/inspect/trace/read_md_file/export_space 沿已有 BackendError 异常契约
报错，消息提示显式迁移或清空；不返回原明文、空结果或不存在。MemoryAPI 方法签名、
返回类型和公共导出保持原样，HTTP/CLI/MCP 使用既有错误处理，不增加专用结果对象或 409 映射。
损坏 ENC1、错误密钥等仍走原有完整性/后端失败契约，不自动修复或回退明文。
检索只在实际读取到此类数据时失败，不为了检查明文在每次搜索前扫描全库。

独立工具按实际装配的 StoreManager 保护清单选择当前 KV 端口，沿包装器公开能力扫描；
不扫描插件注册表、工作区全盘或调用方任意路径。同一物理位置去重，保护绑定冲突在
写入前拒绝。缺少可靠清单、位置身份、枚举或原子比较能力时返回 `unsupported`。
Redis 等后端的有损命名空间若不能还原原 Scope，扫描与 JSONL 输入均明确拒绝，
在鉴权和操作前校验每条记录的 Scope，不猜测归属或折叠写入其他命名空间。
内置 Memory/SQLite/Redis/PostgreSQL KV 支持；扫描对象仅为尚未过期的 `/memory/{id}`
当前格式 MemoryUnit，不把 `/messages`、治理元数据、任意 FS 资产或索引投影猜成记忆。
FS 未提供安全枚举与原子比较能力时明确报不支持，整体不报告全部成功；部署侧索引、
影子库及 Markdown 继续使用 §5.2 的卷/后端加密，不套应用层信封。
需要只处理已支持的具名 KV 时，部署方显式选 `--port`，结果仅代表所选范围。

工具使用实际配置的认证器及同源 Authorizer：USER 仅本人主体，组织 ADMIN 仅本 org，
ROOT 可跨 org。USER 的 space 是硬边界，须与目标精确相等，包括双方均为空的情况；
空绑定不覆盖具名空间，已有非空 agent/session 绑定继续生效。Grant/Delegation 不能
扩大此专用维护范围。枚举 Scope 后先鉴权再加载其记录，不向普通用户展示其他主体的
ID、数量或内容；逐条操作前重核查失效/撤销和真实物理身份。配置与端口选择是受信部署
输入，不得将整个配置或服务端路径作为 HTTP/MCP 请求参数。具备主机文件与根密钥权限
的本地代码不在 Python 层权限隔离的威胁边界内。

工具先校验版本、ID、五维 Scope、内容/元数据及物理 key/Scope 一致性；兼容的当前落库
格式直接处理，不重新抽取或重建业务事实。旧混合元数据格式返回 `format_upgrade_required`，
损坏信封不能作为明文重试。`inspect` 只检查；`migrate` 调用 encrypt，先自检密文再用
原子比较替换，并解密持久化回读核对；`clear` 仅比较删除本次确认的合法明文，不清库、
不删除密文。比较失败返回冲突，不盲目覆盖；已有记录保留绝对到期时间，扫描后到期或
消失的记录不重建。已加密且通过认证的记录跳过，不重复加密。
逐项提交，失败项与成功项分别返回；回读失败保留 `committed=true`，不能把已提交写入
说成已回滚。正常业务/启动流程不调用此工具，维护时应停止业务写入；CAS 仅防止覆盖
并发变化，不提供跨后端整批事务。

扫描通过插件显式声明的有界迭代，不先加载整库候选或调用 raw.scan。内存/SQLite/PG
每页最多取 64 个 key 再逐条读取；Redis 保留 SCAN 页内未处理 key。SQLite 插入先持有
数据库写锁，以缺失检查和唯一主键插入拒绝竞争写入；CAS 在实例锁、数据库写锁等待
结束后检查过期时间，不能修改等待期间已过期的条目。
单次扫描默认最多处理 10,000 条、256 MiB 明文，可用 --batch-size（1..10,000）及
--batch-bytes（1..256 MiB）调低。为避免零进度，首条合法记录允许单独成批超过该批
字节目标；单条实际读取仍受限于配置的明文上限的两倍加 64 KiB，超大值在后端拒绝
物化并报 record_too_large。上限限制记录体及单次结果，不把 Scope 元数据清单当作记录体。
预算用尽返回 partial 和 cursor，保留已处理记录；将 cursor 原样传给同一配置、操作与
端口的 --cursor 即可续跑，inspect 同样可推进。游标绑定位置清单和操作，不包含记忆正文
或凭据，也不授予权限；每批重新认证和判权。修复失败项后可从头重跑，已加密项仍需认证
后跳过；各批结果须汇总，后批 complete 不代表前批失败已解决。维护期间继续停止业务写入，
游标之前的新插入记录需另起扫描。JSONL 输入不支持扫描游标，应自行拆分为至多 10,000 条。

```shell
# 支持完整服务 YAML（自动读取 memory_api）或独立内核 YAML
# 凭据从 AGENT_MEMORY_API_KEY 读取，连接和加密配置须与待维护部署一致
python -m deploy.migration.encrypt --config deploy/docker/local/config.yml --operation inspect
python -m deploy.migration.encrypt --config kernel.yaml --operation migrate
python -m deploy.migration.encrypt --config kernel.yaml --operation clear --port default
# 读取上次结果的 cursor，按相同操作继续（CURSOR 为上一批返回值）
python -m deploy.migration.encrypt --config kernel.yaml --operation migrate --cursor "$CURSOR"
```

`--config` 若包含 `memory_api`，只提取该映射交给内核，忽略外层 `profile` 等服务设置；
不含该字段时按独立内核配置读取。`memory_api` 为 null、字符串或列表时明确拒绝，
不退回默认配置。选中段继续使用内核的 `${VAR}` / `${VAR:-默认值}` 展开规则；
读取或 YAML/基础结构校验失败时，CLI 返回错误码及可读 `message`（YAML 语法错误含行列），
不回显配置原文或秘密值。部署文件仍须配置真实认证及待维护后端的加密保护。

工具随源码部署，入口与实现均在 `deploy/migration/`；`assembly.py` 独立装配实际
StoreManager、ConfigSource、认证/授权和审计，`runner.py` 编排维护，`validation.py` 校验
当前格式，`encrypt.py` 提供命令行。不经 MemoryAPI 或私有 Kernel，不启动 Engine、
调度、摄入或文件监听后台任务；装配失败回滚、实际审计完整性及共享资源关闭保持同源。
认证凭据从 AGENT_MEMORY_API_KEY 读取，不接受自述 actor/role。未传 `--input` 时直接扫描；
可选 `--input` 接收每行一个现行 MemoryUnit 的 JSONL。
文件模式保留原字节，既有目标必须匹配，不能用文件覆盖不同内容；缺失目标仅 migrate
可以导入，导出文件不携带存储 TTL 时新导入记录无 TTL，不宣称恢复丢失的过期信息。
工具返回结构化结果而非操作异常；CLI complete 退出 0，failed 或待续跑的 partial 均退出 2。
partial 只表示还有后续范围，该批的成功或失败须检查 items。
输入文件及外部备份由持有者管理，工具不自动删除它们。

清空是逻辑删除，不等于安全擦除磁盘、数据库空闲页、WAL、快照或备份；原地替换也不
保证消除历史明文副本。部署方须将这些位置纳入卷/后端加密及保留清理策略。工具不承诺
全库重写、FS 资产迁移、格式升级或索引重建，也不把不支持的能力当成无明文。

## 6. 密钥管理与分发

Local 服务的 `jiuwen-memory init` 只把模型密钥引用（`${ENV_NAME}`）写入 `service.yaml`；POSIX 下
服务配置文件权限为 0600、数据目录权限为 0700。密钥引用由服务进程解析，密钥不会由初始化命令
以明文写入文件。`ModelSettings` 也只接受密钥引用。运维人员手工把真实密钥填进 YAML 仍会让
密钥以明文落盘；该配置不受静态加密保护，同一操作系统账号下的进程也可读取，应改用环境变量引用
并将服务目录纳入备份保护策略。

Swarm 内置 SDK 的经验作者密钥优先使用显式配置，其次读取
`JIUWEN_MEMORY_EXPERIENCE_AUTHOR_KEY`。两者为空时，首次启动生成随机密钥，同一配置目录的
多个进程共用 `config/.experience-author.key`。部署根目录沿用 `JIUWENSWARM_DATA_DIR`，
缺省为 Swarm 用户目录下的 `.jiuwenswarm`。文件保存在 Agent 工作区之外，恢复部署时应随
私有配置备份。多台主机共用同一经验后端时，应显式注入同一部署密钥。密钥文件损坏或无法
持久化时报告装配错误，避免重启后作者摘要发生变化。

Root API Key、主体 API Key 与 Encryption Root Key 必须用独立随机值、配置和轮换流程。
认证 key 泄露允许冒用身份；加密根密钥泄露允许解密受保护数据，但不自动赋予 API 权限。
部署凭据与主体 key 通过受控带外 Secret 交付，主体 key 明文仅签发时返回；现有 Store
契约不等于已经发布主体注册、提升 ROOT 或 OAuth token 管理网络接口。

### create_key_file 默认值与轮换

LocalKeyProvider 默认 create_key_file=false。缺少有效密钥源时启动拒绝，不静默生成
无人管理的新根密钥；本地开发显式启用才创建。POSIX 文件收权到 0600；Windows 用
DACL 去掉继承和无关显式授权，只保留服务账号。两次 `icacls` 调用均使用
`CREATE_NO_WINDOW`，避免后台加载密钥时弹出控制台窗口；权限设置失败仍拒绝继续。
配置脱敏不改变实际业务配置值。

本地多代轮换在锁内读取同一代 KeyRef/根密钥快照，旧代保留在进程内；新随机根密钥
不持久化。进程重启后轮换写出的新代密文可能不可读，因此不能把 local.rotate 宣称为
生产可跨重启轮换。KMS/Vault/HSM 和持久化历史代管理尚未实装；需相应 provider 才能
承担该部署能力。丢失加密根密钥不能靠 API Key 恢复。

## 7. 审计与完整性边界

普通审计记录可信 actor、action、target、decision、时间、request_id 及必要安全引用。
授权不读 ContextVar；业务审计从显式受控上下文取得 actor/角色/凭据引用，代理代写仍记
实际 agent。认证失败和限流拒绝分开；认证错误对外保持笼统，避免枚举主体。
不记录原始 API Key/token/password 或消息正文；技术 ID、指纹和必要细节仍须评估隐私。
detail 的词干过滤保留保守匹配，但将 `credential_id`、`key_fp`、`content_id`、
`token_count` 列为精确非秘密字段，避免关联 ID 和计数被整值遮蔽而丢失可观测性。
拒绝按 `_id`/`_count` 后缀或改变词干边界泛化放行，未知扩展和 KDF 材料仍受过滤。
允许字段仍执行类型/长度限制，过滤后再计算证明，不改变调用方事件或旧链验证语义。
普通运行日志的通用隐私过滤与独立设计见 [F09](F09-log-privacy.md)，不修改 API 响应。
SDK 自建的终端和文件处理器共用分发器的安全诊断，避免标准库在输出失败时回显日志参数。
首次装配保留或启用的外部流处理器也可能从标准库默认错误出口回显参数。SDK 按日志命名空间
屏蔽这类错误报文，保留自定义错误回调及其他业务日志的报错行为。保护放在错误处理阶段，
避免提前格式化影响结构化日志消费，也便于应用继续按原处理器对象移除或关闭输出。
文档标题、抽取/巩固 trace 的正文、完整 prompt、模型响应和 Scope 也必须标记脱敏；
只保留计数、类型和经确认的技术 ID，不改变送入模型或持久化的原始数据。
Markdown 标题渲染在正常写入和补偿恢复中均显式标记 `title`、`md_title`、团队值和
`memory_class`；类别可能含未知非空字符串，不把它当作天然安全的技术枚举。
采用现有标记过滤机制，保留诊断模板而不依赖字符串 PII 扫描或降低日志级别。
日志保护不归一化业务类别或改写文件分流；对应回归同时检查已知/未知类别、正常写入
及补偿恢复不含测试 PII，生成文档及业务元数据保持原样。日志回归直接捕获产生日志的
logger，并在退出时恢复状态，不依赖全量装配后的根日志传播配置。

READ_AUDIT 与 VERIFY_AUDIT 独立授权。verify_audit 使用独立资源 guard 和服务端验证
上限，不接受调用方的 digest/key/proof。普通 AuditLogger 基类不增加完整性方法；只有
security 显式引用 audit_integrity provider 时才启用链式保护，顶层段未被 Runtime 引用
或 provider 与业务 AuditLogger 不同源时装配拒绝。入口认证事件与 API 业务事件使用同一
ProtectedAuditLogger，内联 provider 配置也按实际实例接线，不能静默退回普通日志。

chained_hmac 对事件、Scope、UTC 时间、detail 和链上下文做版本化规范化，以用途隔离的
HMAC 签名，常时间比较摘要，按 proof 自带 KeyRef 验证历史密钥。内存后端只用于显式
测试选择，SQLite 通过锁内事务与 CAS 原子追加。空库可初始化，旧无签名记录须离线迁移，
已启用库缺表、缺列、head 不一致或未知 schema 版本均拒绝，不自动修补证据。

增量验证先验证精确 checkpoint，并在同一稳定快照的固定链头内分页；缺 checkpoint、
缺页、序号缺口、尾删或未知证明版本都不能报告 clean。连续成功水位在首个错误处冻结，
错误样本受请求值、服务端配置和硬上限约束。密钥变化在链上记录与实际签名一致的轮换
边界，CAS 和轮换竞争均有界重试；不落盘原始密钥、中间派生材料或自由扩展秘密字段。

mutation（包含 HIERARCHY 演进提交、后台建树注册与 Markdown 文件编辑）在副作用前做
完整性健康预检；后台注册即使因功能关闭而跳过也执行相同预检。写链失败统一为 AuditIntegrityError，并锁存
degraded，后续 mutation 不因一次成功自动恢复。授权插件的原子撤权、Runtime 共享资源
生命周期和 dreaming 三态分发保持原有能力边界，审计预检不能将它们替换为旧执行路径。
审计 detail 的 decision/request_id 由服务端写入，系统字段不受普通 detail 键数预算挤占。

外部 AuditAnchor 只有固定契约，没有产品实现；required 无锚点时拒绝。无可信外部锚点
不能识别整个数据库回退到合法历史前缀，本地 rotate 不提供跨重启历史密钥持久化。
unsupported、incomplete、tampered 和 rollback_suspected 不能等价为 clean。契约见
S10。
原 F04 的 90/365 天保留期与每日/100MB 轮换只是规划建议，不是现有框架已执行的策略。

## 8. 资源保护与部署攻击面

限流在认证之前执行，按真实 peer 而非任意 key fingerprint 分桶，避免随机 key 换桶。
内置 token_bucket 默认 capacity=30、refill_per_sec=5、max_tracked=10000，LRU 保持
桶表有界；关闭使用显式 unlimited，不用 capacity=0 暗示不限流。无网络 peer 的本地
路径不凭空生成地址。网关后请求共用 peer 时应按聚合流量配置或交给网关限流。

IP 桶不能限制同时运行的昂贵 verify 数，WorkloadGuard 在认证前非阻塞申请预算，
耗尽拒绝且 finally 释放；按具名实例表达共享，不恢复旧 Argon2Guard 模块级单例。
未知第三方认证器的保守 capability 防止保护漏挂。分布式僵尸网络、多副本配额与每 key
公平配额仍不是本地 peer 桶解决的问题。

HTTP 先检查 Content-Length（非法/负数 400，超过 4 MiB 413），再准入/认证，最后读
请求体；默认读取超时 30 秒。有界线程服务默认最多 256 个连接处理槽，耗尽 503，不
产生无界线程队列；槽在处理完成后释放。不能为处理 Windows 提前拒绝连接中止现象
而先读未认证 body、取消资源上限或修改成功断言。

HTTP 模式的 Portal 请求复用原服务的认证、限流和并发预算。SDK 本地页面绑定已有
Runtime。接续模式下，每个 Provider 签发的浏览器授权绑定该 Provider 自己的可信安全上下文来源。
每次请求调用该来源，检查当前的认证主体、角色、凭据和委托权限。Provider 退出只撤销自身的
授权来源，其他 Provider 的会话可继续使用共享 Portal。浏览器用 Scope 和记录 ID 定位已有记录，
服务端重新检查个人归属和权限。新增记录使用认证身份和宿主可选的绑定范围，来源由服务端标记。

本机 `jiuwen-memory portal` 的 Operator 令牌保持本机 USER 身份，无法直接通过管理面准入。
只有宿主按独立安装标识 `portal-operator` 校验浏览器会话后，个人列表、检索、详情、任务记忆
读取及显式单条 update/delete 才会把当前请求转换为带 `personal.operator_view` 的 ROOT
上下文，用于管理同一组织的全部 Agent、用户和已登记任务空间。更新和遗忘仍分别执行
MemoryAPI 的 UPDATE/DELETE 鉴权与入口审计；提升不作用于 add、batch_update、配置、经验
写入口或 Agent 接入，也不传播给安装令牌和聊天 Agent。跨组织仍由硬边界拒绝。

HTTP 自动管理配置时，先检查安全 Runtime 和认证插件是否声明了固定个人身份，再尝试
打开或创建配置库。内置固定身份 DEV 可以通过检查。使用多身份认证或由宿主传入自定义
安全组件时，普通启动跳过配置库。宿主可以显式接入配置存储和授权。

SDK 由接入应用通过 `security_provider` 提供个人身份，每次访问时重新检查。配置读取
和修改需要授权，写入前还要检查审计记录的完整性。模型凭据的保存见 §5.2。发现个人
记忆时，服务先确认请求身份，再逐个检查记忆范围。作者归属无法确认的记录不自动归入个人。

Portal 只允许本机 Host，JSON 请求要求同源，防止跨站请求和 DNS 重绑定。
任意来源的宿主网页均可嵌入 Portal，旧的嵌入来源设置已失效。页面允许被第三方嵌入，
因此已获得有效会话的界面存在点击劫持风险。
宿主生成 5 分钟有效、只能兑换一次的随机访问授权，通过 URL 片段传递。页面在交换前
移除片段。普通 Portal 在独立标签页中兑换 1 小时有效的 HttpOnly、SameSite=Strict、
`/v1/` 路径 Cookie。普通 iframe 使用保存在页面内存中的会话票据，经同源请求头传递。
跨进程共享 Portal 在独立标签页和 iframe 中统一使用会话票据，保存在当前浏览器历史条目
的状态中，供刷新后使用。每次请求由服务端校验，收到 401 后清除票据。票据绑定记忆库、签发时的可信身份
和记忆写入范围。实例列表与配置请求限定在同身份的在线实例，校验包含认证主体、
角色、凭据标识和委托。独立页面服务通过当前系统账号私有的 Unix Socket 或 Windows
命名管道转发请求。Windows 管道拒绝远端连接，连接时核对管道所有者，登记目录也只授予
当前账号权限。目标实例仍用自身的可信身份提供方进行检查。配置的读写和凭据清理限定
在所选实例 ID 内。
同一主体更换凭据时，Portal 确认变更后撤销旧凭据对应的会话及未兑换链接。从应用重新
打开页面时，使用当前凭据签发新会话。
授权和会话数量分别受限，达到上限后只在新增同类记录时淘汰最早的一条。服务关闭时清空。
授权不写日志或 localStorage。HTTP 每次用原凭据重新认证。若认证身份与签发链接时不同，
会话请求返回 401，用户需要从应用重新打开页面。进程内 Portal 的会话绑定签发链接时的
Provider。来源注销后该会话返回 401。跨进程共享 Portal 中，普通 SDK 实例签发的会话
可以在实例退出后由同身份的在线实例接续。接续模式签发的会话仍需通过签发来源的检查。
进程内 Portal 启动链接省略 Provider key 时，只允许在恰有一个已注册来源时签发，并在签发时
固定该 key；零个或多个来源时拒绝签发。请求阶段拒绝未绑定来源的旧授权，不能根据
当前剩余来源动态选择身份。显式提供已注销或未知 key 同样拒绝签发。
Portal 页面、浏览器会话请求和托管配置接口的响应带 `Cache-Control: no-store`。
普通记忆 API 和健康检查响应沿用原有行为。

DEV 不允许 0.0.0.0、:: 或其他非回环绑定；容器转发、代理和 TLS 仍需运维保证。
传输安全应复用既有 SSL 配置/上游专题，而不是在本页恢复 demo 的 TLS 或 OAuth 旁路。Neo4j 存储沿用 ssl_verify/ssl_ca_cert：校验开启后拒绝非校验 TLS scheme，晚绑定 URI 同样受约束；自定义 CA 与强制加密一起传给驱动，不允许配置读取后被丢弃。
密钥驻内存、索引明文、依赖更新与真实后端凭据的保护须按部署验证，不能承诺 Python
字符串可被可靠清零或内存绝不被换出。

### HTTPS JSON 向量化的测试例外

[内置 HTTP JSON 向量化](F13-http-json-embedding.md)默认校验证书链和主机名。仅在受控测试中，可在单个 `http_json` 实例的 `params` 显式设置 `skip_tls_verify: true`。装配时发出警告，仍强制使用 HTTPS，拒绝与非空 CA 路径同时使用。此时无法验证对端身份，密钥和输入文本可能被截获。仅使用临时测试凭据和合成数据。关闭此开关并重新装配即可恢复原行为。共享 TLS 配置及其他客户端不变。

## 9. 隐私分级、可逆脱敏与用户访问控制

面向用户访问敏感记忆的能力统一称为用户访问控制；面向 Agent 获取、处理和使用
敏感记忆的能力称为使用控制。本节实现用户访问控制，普通 Agent 召回仍使用脱敏内容。
术语与接口边界见 [S10](../../specs/S10-security.md#隐私保护与用户访问控制)。

### 9.1 分级策略与默认值

脱敏记忆需要继续参与抽取、索引和召回，同时保留有权限的人查看原文的能力。因此采用
普通记忆保存脱敏表示、敏感片段隔离加密的方案，分开控制写入策略与原文展示。

| 默认等级 | 含义 | 写入策略 | 允许经人机认证后还原 |
|---|---|---|---|
| S1 | 公开信息 | `allow` | `true` |
| S2 | 个人隐私，例如身份证号 | `redact` | `true` |
| S3 | 凭据，例如 API Key、口令、私钥 | `redact` | `true` |

等级名称、数量、显式 `rank` 和正则映射均可配置，不按等级名称排序。`allow` 是完整的
直接写入豁免，原文可以进入普通索引和响应；`redact` 路径要求持久化正文、检索索引和
普通召回使用脱敏表示。规约、分类、抽取、摘要及去重属于可信处理，可使用本次输入
原文；不承诺处理插件、LLM、Embedder 及其外部服务看不到原文，其部署与日志策略由
宿主管控。`reveal=true` 允许经认证和资源授权还原对应片段。人类查看还需完成本次人机证明，
Agent 专用读取还需宿主逐次授予等级。两条链路互不继承，未配置人机认证器时仍可脱敏写入和召回。

隐私保护按规则检测、静态分类、等级策略和写入决策分层，通过 PrivacyProtection
接入持久化保护边界。内置类别覆盖个人证件、银行卡及常见厂商凭据，支持完整私钥块
和凭据字段捕获。类别映射、名称和开关可配置，兼容原自定义 rules，并支持
keywords/patterns/level_id 配置。显式 rules 保持替换语义，
use_builtin_rules=true 才叠加，避免升级时悄悄改变既有定制策略。

分类与脱敏使用同一份完整命中位置及逐项校验，修正“首个不合法号码压过后续有效项”
和“分类校验但替换不校验”的差异。采用最高等级合并，拒绝低敏用户规则提前返回或
分类失败回退公开等级。身份证保持既有形态保护；Luhn 用于银行卡。姓名、地址、IP
及宽泛微信密钥检测作为可开启规则保留，默认关闭以控制误报。注入规则只生成依据，
除非显式映射等级；不承诺在可信处理阶段隔离注入。

规则名、类别和等级保留为有限诊断摘要，原值和配置中的敏感词不进入依据或审计。
不新增普通查询接口，不改变既有三级默认值及 allow/redact 两种写入方式。当前不提供
稳定跨记忆假名、不可逆优先替换、多分类器/LLM 与分级治理执行；前两者
会改变可还原性或同值关联语义，其余能力仍按既定 TODO 管理。

采用正则识别可明确覆盖的隐私和凭据。重叠命中采用较高等级，
先识别再替换并保留来源分级，避免占位符或摘要抹去线索后降级。正则不能保证发现姓名、
地址或任意格式密钥等全部语义隐私；规则覆盖、误报与漏报须随部署数据验证。

### 9.2 持久化边界保护与独立敏感区

RawPayload 入口只校验输入和保留分级，不替换原文、不暂存原值密文。主要脱敏统一放在
MemoryUnit 处理完成、IndexBuilder 生成全文/向量等持久化索引之前；直接写入 KV 的原始消息、
直接 KV 写入和派生记忆同样受保护，不能只包住 Engine 的最终返回点。预切分和内容型
prompt 分批保留原子占位符及长度上限，判定型头尾截断完整省略跨界引用；过小的正数
分批上限明确拒绝。正则执行有总匹配预算，超时拒绝，不替代业务或 LLM 超时。

敏感区采用 PrivacyStore 契约，由 EncryptedPrivacyStore 包装 KVPrivacyStore，后者
依赖独立 KVStore 实例；内存、SQLite、Redis、PostgreSQL 可通过配置切换，当前示例
使用 SQLite。切换存储不改变落盘前脱敏、二次认证和正常资源判权。
隐私包装保留构建器声明的真源绑定，演进读取沿同一数据面执行；缺失绑定时遵循
原有的失闭装配规则，不以默认数据面代替写入真源。
策略层只负责识别、占位符和关联校验，Store 包装层调用既有密码学能力，后端负责
事务和持久化。复用存储层装配与数据保护机制，避免在正则策略中继续维护 SQL 和
加解密调用；不将独立敏感区混入普通记忆召回端口。私有 KV 递归内联构造，避免与
公开端口共享实例、触发隐私包装递归或被业务连接热更新切到其他库。

通用 KV 不提供多键事务，因此适配层将一个完整 Scope 的片段、清单和恢复引用编码为
单个有界状态，以原生 CAS 原子发布。内存锁、SQLite 事务、Redis 单键脚本、PostgreSQL
条件语句分别提供该能力；条件失败明确报冲突，禁止以 get/update 模拟。代价是每次
读取和发布均处理该 Scope 的完整状态，适用于当前演示及有限规模部署；默认上限
64 MiB（含密文及恢复引用），超限拒绝写入。后续大规模拆键需要同时设计多键事务或
版本根指针和回收协议，不能仅按片段拆分后放弃原子性。

旧 vault_path 配置与显式 SQLitePrivacyStore 保留专用表及密文上下文兼容，不自动转换
为 KV 格式。新示例使用独立文件；更换后端只改变读写目的地，不负责历史数据迁移。
未实现 MySQL 驱动，也不把内存或未启用持久化的远端服务描述为可靠持久化。

敏感片段值与关联清单分别密封，通过完整 Scope、对象、通道、
修订号和指纹约束还原。隔离区不注册为普通数据面；正常处理只认证引用清单，不解密
片段。合法路由通过原候选目标校验后搬运同组织密文引用，保留来源加密绑定。
Store 的 get/search 认证关联清单，授权查看的 get_fragment 才返回片段原值；透明
解密不提供授权。检索仅按 Scope、记忆 ID、revision 和 token 定位，不建立敏感
原文全文/向量索引，也不为了迁移引用而先解密再加密。

落盘保护期间有界暂存片段密文；写入/构建结束、失败或取消后清理本次暂存。
原文缓存写入保护副本，不改变正在处理的本次输入；历史缓存读取保持脱敏，不自动解密。
原始消息和正式记忆分别计引用，删除一个来源
不误删其他仍有效的引用。标签的授权预览、输入回显与业务保护分开，单条和批量均在
处理完成后、落盘前生成片段并保留等级。源等级仍可在入口识别和继承，不需要提前替换正文。

默认 Ingestor 在保留原文的同时，对非结构化规约结果切分，不截断已识别的敏感片段；
超过配置上限的单个敏感跨度明确拒绝。规约器声明的结构化中间产物完整交付下游，
隐私入口的模态与资产准入保持不变。处理中临时计算的原文向量不用于存储索引；正文改变时清除已有向量，
持久化向量由脱敏内容重新生成。Schema 辅助实体注册表只保存安全投影，不开放原文还原。

私有关联随 KV 真源提交和回收，索引包装层只保护投影。写入前保留旧关联的密文恢复引用，
委托异常时回读真源，保留实际存续版本；真源已写而索引失败时不删除新关联。无法回读时
保留候选密文及引用，待成功写入或硬删清理。先删真源再回收私有状态，投影删除不回收。
拒绝失败后无条件 discard 或预先删除关联，避免未改变的记忆失去还原能力；多个后端
仍不承诺全局事务，恢复记录不改变当前真源、人的证明和资源判权要求。

隐私保护与全后端静态加密是独立能力：前者约束持久化正文、检索索引和原文展示，后者保护普通存储
介质。关闭隐私总开关保留策略和已有占位符，不自动解密，也不修改静态加密开关。

### 9.3 独立人机认证与完整句子展示

机机认证保持原契约；独立选用可替换的 WebAuthn/Passkey，适配无桌面服务器与人的不同
设备。登记邀请经可信部署渠道发放，绑定固定 USER；机器凭据不能登记或接管人的身份。
每次查看绑定浏览器、完整目标和修订号，挑战一次使用，失败及过期也不可重放。

用户访问控制统一经 MemoryAPI 的可选 begin/finish 入口，HTTP 安全路由和 Runtime 的
HumanView 只作转发；主认证上下文由宿主延迟提供，在 API 内执行。这样认证、敏感
读取和响应都经过 API，避免接入层直接连接披露服务形成第二条读取入口。可选方法不
增加现有实现的抽象义务，也不加入 `/v1`、CLI 或 MCP 的机器工具目录。

查看请求在 API 内经常规认证与 get PEP，由 Engine 查询脱敏记忆；PrivacyProtection 暂存这份
快照，同时 HumanDisclosure 为同一次查看创建 Passkey 挑战。浏览器操作期间不保持
Engine 请求线程，服务端绑定目标、版本、浏览器与初次请求身份，不接受 verified 布尔值。
人的证明通过后仍调用既有 get PEP，复核当前授权、ACTIVE 状态及版本；当前读取用于
复查，组装底稿保持为首次暂存快照。检查通过后，由 API 调用 Engine 的专用查看能力
委托隐私模块核对快照并解密拼装，再经 API 返回独立的用户访问结果，不改写普通
MemoryUnit。还原回调离开 API finish 上下文即拒绝，身份仍由显式 PEP 校验。
`reveal=false` 的片段继续保留占位符；
摘要已舍弃的原话不会重建。审计复用最终 AuditLogger 及可选完整性保护链，在片段解密
和响应释放前记录检查结果，审计失败不释放明文。

选择短期、有界、一次消费的脱敏快照，使原文终止于人的展示响应，不回写 RAG、重排、LLM、共享缓存或
Agent 上下文。拒绝普通原文 recall、可轮询明文结果和可复用解密 bearer token；拒绝把
独立敏感区暴露为普通 KV 前缀；拒绝用机器身份、`verified=true` 或 ROOT/ADMIN 替代
本次人的证明。HTTP 协议见 [S10](../../specs/S10-security.md#隐私保护与用户访问控制)。

快照当前保存在 Runtime 进程内，最多 256 份、合计 8 MiB、最长 300 秒且受挑战有效期
约束。失败、消费、后续请求发现过期或关闭时清理；重启须重新开始，多实例须保持
begin/finish 同实例路由。拒绝持久化还原结果，也不为暂存快照引入通用结果轮询接口。
Passkey 挑战另行保存在凭据状态库；登记不依赖查看快照，在复用原状态库、浏览器
绑定与 RP/origin 配置时，未消费且未过期的登记挑战可跨重启完成。查看流程仍须
重新 begin，不能将挑战持久化等同于查看快照可恢复。

正式接入以安全路由、MemoryAPI 用户访问控制入口及 HumanView 转发能力为契约。独立的
[静态交互示例](../../../examples/privacy-human-view/README.md) 使用虚构数据和模拟验证，
只演示脱敏记忆选择、完整句子查看和版本失效提示，不作为正式前端或真实认证实现。
宿主从已授权结果自动携带目标 Scope、ID 和修订号，用户只看展示名称并操作查看；
展示名称不参与身份推导，静态示例不新增组织、用户目录或业务接口。

### 9.4 支持边界与部署前提

脱敏支持内联 TEXT/CODE 和文档模式的派生文本。原视频、图像及音频二进制不在文字脱敏范围内。
启动检查不把旧库默认视为已保护数据。LLM 分类、分级上云、分享及软删后自动硬删除
只保留配置；敏感原值精确检索及凭据更换、恢复、逐凭据撤销的管理入口尚未提供。

个人和团队文档复用同一个 PrivacyProtection。MemoryAPI 完成认证、授权和路由后，
个人和团队的文本新增、批量新增以及文本摄入在首次写入前执行脱敏。受控文件编辑
按完整受影响块检查标题和正文；已受保护条目的更新、批量更新和 Dreaming 改写
经同一提交边界。命中 `redact` 的片段使用现有加密存储和引用机制。
可信抽取仍可能读取输入原文。

文档读和受控编辑核对 SQLite shadow 中的已提交快照。编辑器直接保存时，本地文件可能
短暂出现原文。`watch_document=true` 时，watchdog 在防抖后或启动对账时读取变更，
保留未变块，为修改块建立新版本，先保护标题和正文，再校验文件仍与本次读取相同并更新
Markdown 和 shadow。文件仍在修改或无法判断新增块的归属时保留上次索引，不猜测权限。
脱敏提交前普通检索只看旧索引。外部保存本身没有同步拦截，无法撤回编辑器历史、备份和
同步盘中的副本。没有可信所有者的普通文件只做不可逆遮盖，不生成可还原的身份绑定。
尚无快照的文件即便正文摘要已知，也须检查标题和正文是否需要脱敏。存在无主块或
上次对账失败尚未核验该文件时，禁止自动接管。按遮盖后实际落盘的正文登记无主摘要。
受控写入仍须逐块验证旧文件的归属。

文档模式的专用写入复用同一片段库。文本块和经验、视频等记录的文件发布与回滚流程独立，
隐私保护开启时须分批提交。混写在任何写入前拒绝，避免后半批失败后重试造成重复写入。
视频转写、字幕和摘要在消息及 `VIDEO.md` 文本边界
保护。经验条目保留共享空间和条目标识，外部编辑时从既有 shadow 取得权限信息。
技能只在允许发布时写入 `distilled/<name>/SKILL.md`，保留文件创建后不覆盖的约定。
Dreaming 用脱敏正文分批生成长期摘要。发布前按 Scope 批量回读全部输入，逐条复核授权和版本。
摘要正文重新脱敏，只继承复核通过且与摘要同范围的来源引用。模型生成的未知引用不能用于还原。
长期摘要的正文和来源证明分别保存到 Markdown 和影子库，用户画像保留原有游标格式。
监听沿用既有 USER、MEMORY、日记和经验文件集合，不将派生文件作为普通记忆重复入库。

旧普通文档可继续读取。受控文本新增、覆盖或文件编辑首次转换一个旧文档时，在同一锁内
核对文件块及其已索引记录，按原 ID、Scope 和版本关系保护该文件的记录。遇到无法
唯一绑定的旧块，停止转换并保留旧数据。可识别的旧视频条目保留原 ID，转换时保护文本并移到视频文档。此转换不会擦除已有备份或 SQLite 历史页。
删除和空间清理仅撤销已确认删除的记忆引用。

同一文件根和 shadow 的受控操作使用现有文档锁，SQLite 提交时再核对旧快照。异常时
回滚 shadow 并按实际真源作片段恢复，已发布的文件仅在内容仍匹配本次写入时才回滚。
内置隐私提供方为整批文档块准备片段后统一提交，任一文件发布失败即回滚整个批次。
文件回滚本身失败时，日志记录文档相对路径的 SHA-256 指纹和异常栈。
若进程在文件发布与 SQLite 提交之间中断，或外部进程竞争修改，普通文件读取继续拒绝
不匹配的文件。运维须从已验证的备份恢复对应文件，或使用新库执行受控迁移。不得直接
修改 SQLite 来接纳未知文件。

真实设备、浏览器及生物验证组合需要部署验收。服务接口隔离不防御恶意同进程插件、
掌握服务账号密钥的主体或能够读取人的浏览器的 Agent；需要更强保证时须增加进程、
账号或设备隔离。认证后才解密表示服务调用边界，不表示验证前服务端绝不持有密钥。

配置契约见 [S08](../../specs/S08-config.md#隐私配置)，运行步骤见
[配置指南](../../zh/API文档/config.md#45-隐私分级与用户访问控制)，完整叠加示例见
[privacy-human-view.yml](../../../examples/privacy-human-view.yml)。

## 10. 拒绝的方案与验收检查清单

- 客户端自述 actor、目标 Scope 反推被代理用户、ContextVar 暗传身份：破坏可信来源边界。
- 以空 Scope 表达 ROOT、隐式 DEV、生产 allow_all 或两条 PermissionManager/Authorizer
  判定线：形成默认放行或真源分叉；具名身份和真实角色闸门已替代这些过渡方案。
- 固定 DEV 缺省 ROOT：忽略凭据的开发入口不应同时隐式取得跨租户权限；采用默认 USER、
  可信部署显式提权，不改变 ROOT 本身的角色语义，也不通过硬编码 Scope 比对绕开 PDP。
- 为修安全缺陷破坏 Scope/MemoryAPI 的兼容形状或新增公共调试方法：采用防御性复制
  和兼容的公开 capability；底层插件协作必须完整声明，不以冻结为由依赖私有方法。
- 仅判断请求 ID/Scope，不检查真实撤权目标和实际返回快照：可绕过作者、路由或版本隔离。
- 猜测 SQLite 逗号集合、坏编码当无限制、撤销记录被初始化复活：扩大或恢复已撤权限。
- 缺依赖/密钥时回落明文、provider 内允许旧明文、宣称 KV 加密覆盖索引/FS：掩盖部署风险。
- 仅恢复 mkfs.ext4 符号链接调用名或仅信任格式化命令退出码：仍依赖工具别名、宿主配置，
  无法证明初始化产物符合契约。采用显式 ext4/journal 参数及实际产物核查；不通过放行
  ext2、无 journal 或外部 journal 来兼容错误产物，也不自动重格式化已有卷。
- 整文件覆盖旧 PR2/上游以消冲突、删除工具参数或把扁平 schema 改参数袋：
  丢失上游能力或跨越冻结边界，必须按语义保留两侧必要接线。
- 用 xfail、删除故障注入/同源断言、getattr 隐藏私有访问或全局关闭门禁：弱化安全证据。
  必要白盒测试/装配访问只作有理由的局部例外，平台不接受时走例外复核流程。

每次安全更新须检查：可信来源先于副作用、单主体 actor、管理角色闸门、真源同一、撤销
单调、目标/返回快照判权、系统谓词不可覆盖、加密 fail-closed、资源预算与审计不泄密。
同时核对固定公共接口和 PR 阶段边界。实现、测试与本页/受影响既有规约统一交付一个
实现 PR 提交并关联实际 issue；本地 problems 工作记录不纳入该提交。

## 11. agent 侧敏感记忆使用与外发管控

memoryVault 是可独立分发的 agent 侧插件，位于智能体框架与记忆后端之间；当前
提供 openJiuwen 与 jiuwen memory 本地 SDK 的文本闭环。下层 jiuwen 安全能力继续
负责认证、MemoryAPI 授权、脱敏存储及人类原文查看，插件不新增下层检测 API，
不改变普通 SDK 读取或人类查看接口。

### 职责与取舍

- 记忆进入 agent 前复核身份、Scope、用途、修订和脱敏视图，保留可信来源等级。
  普通 agent 只取得脱敏文本；审批原样外发不意味着还原 SDK 隐藏的原文。
- 以实际释放边界统一管控 LLM、工具、agent 消息，另保留最终用户响应出口；原生
  hook 用于可信上下文关联，执行包装负责最终参数与目标，避免后续改写绕过检查。
  模型动态选模、fallback 和重试按每次真实请求检查，不只检查开始时声明的 provider。
- 敏感外发进入同一用户会话的固定审批控件，支持策略允许的继续、中止、脱敏三种
  选择。控件不调用 LLM、不解析聊天文字，不接受用户自填替换正文；批准受当前权限、
  目标与候选约束，默认不发送新命中的 S3 原文。父子双向消息均检查和继承来源。
  工具恢复从框架原生审批通道取回不透明引用，兼容原始参数重放；最终准备与批准
  绑定仍需再次验证，不能直接信任恢复参数。
- 检测在插件本地执行，可替换规则/检测器；上下层版本独立，等级取更严格者。
  framework 与 memory_backend 独立注册/配置，后端自带接口目录，不强制统一 CRUD。
- AFTER 检查模型/工具结果，文本 SSE 完整有界缓冲后跨块检查再释放；审计仅记录
  固定元数据及不透明引用，插件审计不冒充下层链式审计的完整性保证。

不采用“只靠框架通知 hook 判断安全”“脱敏后丢弃来源等级”“让模型自行解释批准”
或“审批直接扩大权限”的方案：它们分别无法约束最终执行、无法管住派生敏感内容、
缺少可信控制入口或混淆使用权与外发许可。也不把框架适配写入安全核心的名称分支，
不把独立检测器做成 memory 必需的新公共接口。

### 验证与支持边界

验收要求真实框架、实际 SDK 与本地 HTTP 模型协议端一起运行，分别断言三类出口的
三种允许选择和最终接收内容，覆盖重试/路由、来源撤权、参数改写、父子双向消息、
取消与重放；原会话浏览器控件另验收。缺少框架导致的跳过不代表能力通过。

仅保护插件显式装配的模型、工具和受控 agent，不接管私有 RPC 或任意进程网络访问。
宿主负责认证/授权真源、可信工具实现、密钥及原界面挂载。当前不覆盖多模态、HTTP
memory、其他模型协议、持久化/分布式审批和外部历史导入；重启后新建受保护会话。
发送失败可能留下 unknown 外部状态，AFTER 与关闭不能回滚已发生副作用。

稳定契约见 [S10 的 agent 侧契约](../../specs/S10-security.md#agent-侧敏感记忆使用与外发契约)，
安装、配置、示例和可复现验收入口见
[插件 README](../../../jiuwen_memory_adapter/agent_security/README.md)。

### Swarm Work／Code 文本接入

Work／Code 在 AgentServer 启动时显式装配，沿用 Swarm 原生对话和审批协议。
Swarm 以 agent-core 为底座，复用 openJiuwen 的模型 transport、工具最终执行、
结果检查和原生恢复门禁。宿主认证用户和会话、提供受控模型和 SDK 读取器，
并为每轮动态 MCP 选择解析已授权的目标及连接。后台调度任务进入时复核会话和
一次性轮次引用，重新绑定安全上下文，避免依赖请求任务的上下文自然传播。调用和任务
迭代可以在同一轮次嵌套，回调结束时恢复外层上下文。模型或工具准入失败通过原生中止
异常结束回调链。个人版 Worker 的 API Key 模型使用 HTTPS，回环联调可以使用 HTTP。

`JiuwenSecurityRail` 将模型与工具的前后置检查注册在 Swarm 原生 DeepAgent 的回调上。
正式 Worker 和 Work／Code 集成用例共用原生会话装配入口。用例比较挂载前后的 Rail
实例身份，核对原有 Rail 和追加的安全 Rail 位于同一个 DeepAgent。
Rail 的检查与最终模型 transport、工具执行包装配合，后者复核实际请求和参数。
SDK 记忆交付、模型流释放和最终用户响应在各自的实际出口检查。
持久子 Agent 和同步 `TaskTool` 的文本任务均在原生执行前检查，来源随交付绑定到真实子会话。
子 Agent 通过原生工厂登记，工具身份以原生 Rail 注册的实例为准。同步任务在交给
`TaskTool` 时使用占位符，实际子 Agent 的文本流验证占位符并只注入获批正文。
子 Agent 的记忆衍生答复在进入父侧聚合和 transcript 前复查。两个方向命中敏感策略时，
通过同一原生会话审批通道处理。

默认召回只交付已登记来源的脱敏视图。即使外发摘要本身未命中规则，敏感来源仍参与判定。
原会话审批卡只展示策略允许的选项。继续发送的是当前获批候选，中止时接收端执行次数
为零，脱敏发送只消费重新检查过的替换候选。审批本身不授予读取隐藏原文的权限。

### Swarm 个人版管理

一次本地安装将扩展注册到个人实例目录。Gateway 通过原生 Application Plugin 清单
挂载独立 iframe，侧栏显示 mV，设置页显示 memoryVault。
常驻 AgentServer Worker 在 Swarm 的扩展加载阶段装配安全接线。
两个进程以各自的宿主角色初始化，沿用 Swarm 正常启动流程。
WorkSwarm 0.2.10 使用 Gateway 的原生扩展发现，安装器根据实际实例布局选择
`application_plugins/memoryvault`，两进程共用实例内的 `infra/memoryvault` 状态目录。
插件依赖提供公开脱敏视图的 jiuwen memory SDK，不随 Swarm 扩展打包记忆内核。
扩展清单的 `enabled` 表示管理应用可打开，保护状态由 AgentServer Worker 回报。
Gateway 复用 Swarm 登录会话，管理请求须来自已配置的实例所有者及同源浏览器。
损坏的安装清单仅使该扩展的管理请求不可用。Worker 装配前校验隐私配置，发现
与既有认证、授权装配冲突时拒绝启动。检测目录初始化时核对标签、分组和默认等级。

个人单机版使用实例目录内的本地数据库，分开持久化期望设置与 Worker 应用回执。
Worker 与 Work／Code 接线共用此次开关值，只有实际装配且回执仍有效时才报告生效。
待确认的变更显示为等待生效，回执过期显示为不可用。状态库暂时无法读写或回执所有权
仍归上一个 Worker 时，当前 Worker 暂停准入并在后续心跳重试。已建立会话沿用各自的装配，
因此关停不会放行已有受保护会话中的待审批操作。管理页面可配置使用策略，
模型自身的认证配置和可信 MCP 服务列表仍由宿主管理。
已有会话的原文读取与外发仍需复核当前权限。新安装使用检测目录的默认规则，升级保留
已有分类和出口设置。旧的凭据写入豁免不再应用，历史明文须由部署方另行迁移。

### WorkSwarm 授权读取与使用

WorkSwarm 0.2.10 没有通用的 Agent 发消息前 Rail 回调，已有父子派发与回传继续走受控包装。
「子 Agent 通信」只覆盖这些已装配的原生路径，派发和回传分别核验来源、接收方和最终文本。

新安装默认开启敏感记忆使用保护、允许 Agent 读取敏感原文、S2 个人隐私和专用凭据使用。
S3 原文读取默认关闭。凭据使用开关允许申请使用已召回的凭据，每次实际执行都须单独审批。
旧实例沿用已有设置，缺少凭据使用配置时保持关闭。关闭原文读取时，
界面立即取消并禁用两个等级，服务端保存规范化后的关闭值，重开不恢复旧授权。
读取授权只绑定认证所有者的主 Agent，逐条复核 Scope、资源权限、有效版本和片段等级。
子 Agent 按通信策略接收最终批准的消息。为防止派发后丢失外发限制，子会话继承的来源可能
包含已脱敏甚至未在消息中出现的记忆。因此继承来源不授予重新检索原文的权限。
模型请求、工具调用、回复用户和子 Agent 通信均有独立的使用开关及 S2、S3 策略。
新安装八项均为自动继续，允许已授权的内容通过。例如，主 Agent 获准读取手机号时，
默认可以将手机号发给已登记的推理模型。用户可将任一项改为每次询问、自动脱敏或自动中止。
旧配置缺少该组策略时沿用每次询问。策略只作用于使用了记忆的活动。匹配时取来源和
实际内容中的最高等级。自动处理和人工选择使用同一组候选。自动继续不增加读取权，
当前内容不能原样发送时改用复检通过的脱敏稿，缺少安全候选则中止。审批卡只展示脱敏预览并提示策略调整入口。
专用凭据的目标、身份和单次审批独立生效。插件不再覆盖写入端的凭据脱敏策略。
配置页只读展示所选配置是否开启写入脱敏，读取 Worker 的心跳不能证明独立写入端的生效状态。
经验检索单独使用 `memory_type=experience` 上下文和过滤条件，范围仍受已认证的所有者约束。
同一条普通记忆含有电话和密码时，单开 S2 只会还原电话。

会话保留原生记忆 Rail 的生命周期和写入。0.2.10 缺少独立的预取开关，装配时仅在此
Rail 实例上代理 Provider 的预取，退出后恢复。Code 专用 `JiuwenMemoryCodingRail`
使用主子 Agent 共享的 Provider 和分开的上下文缓存，按当前 Agent 校验原生工具注册。
由同一 SDK 读取器接管检索、画像、
长期摘要与用户通过 `/技能名` 指定的技能。原生记忆工具必须由原 Rail 注册。
当前模型和工具使用开关均允许时，主动检索和文档读取才返回受控结果。工具结果和历史
仅保留脱敏视图。当轮模型发送前按主体、工具名、调用 ID 和安全视图关联 SDK 授权正文，
只在请求副本中替换，随后执行完整外发检查。轮次结束清除关联。检索结果、文件和摘要
都要登记来源。文件内容、隐私修订或读取权限改变会使旧的发送授权失效。

原生写入、编辑和视频工具保留 Provider 的场景路由和后端校验。执行前再次核对注册卡、
主体、项目和最终参数。仅正文等可编辑值可脱敏，文件名、匹配原文、视频 URI、任务 ID
和团队目标固定。编辑结果不向模型返回更新后的记忆正文。Team 需独立成员、团队坐标及
匹配的 SDK 身份，按场景过滤后再用 SDK 核验读取结果。个人版入口不自动获得团队访问权。
加密清单逐片段保存凭据及同段配对邮箱的限制。派生、编辑、删除父记录或迁移作用域
不会使继承的凭据可见。对于缺少标记且含 S3 的旧清单，无法确定配对关系时保守隐藏
该清单的片段，后续只继承这些片段的限制。其他内容仍按自身授权交付。

模型收到其他 S3 原文需要读取总开关、S3 读取、模型请求均启用，后端允许还原，
且相应外发策略允许继续。受保护的凭据只能在可信执行端还原。
关闭读取可阻断后续原文交付及旧授权会话的发送，不能撤回先前已进入上下文的内容。
模型请求关闭时跳过自动召回，不影响未使用记忆的对话。插件只接管受控读取和外发，
不自动写回。普通外发批准不授予凭据还原权限。

**凭据在执行时使用**

仅凭密码或 API Key 的形态无法推断合法接收方。每次使用时根据实际请求核实目的地，
不要求用户预先录入记忆 ID、修订号或站点。普通工具、Swarm 自身密钥和无记忆业务
继续走原流程。当前实现不向模型提供登录工具或取回秘密的工具。

1. 九问记忆校验本人身份、Scope、资源权限和修订，只向可信宿主返回可引用的片段序号。
   memoryVault 为每个片段签发会话内有效的短期引用。自动召回和主动检索只在当批结果含
   有效引用时附加一次使用说明。模型可原样传递引用，不能凭引用自行读取真值。
2. 审批卡展示实际工具、服务地址及字段，或实际提供商、模型、地址和认证位置。只能选择
   允许本次使用或拒绝使用。普通外发策略和 S3 原文授权都不能代替凭据审批。
3. 执行前复核会话、来源版本、配置和请求。九问记忆消费一次性票据，复核访问权限、
   状态、清单、级别和片段分类。执行器只在最后一次发送时使用真值，重试须重新批准。
4. 受信任的 MCP 服务须直接接收单一只写密码参数并返回 JSON。工具历史只保留固定回执。
   可信宿主也可将引用显式放入单一目标模型客户端的 Bearer 认证位置，执行端检查错误、
   文本和 SSE 回显。默认 Swarm 模型继续使用原有密钥，不能根据提示词自动选择推理凭据。

获准的执行端和最终服务都在明文信任边界内。系统无法限制服务收到秘密后的行为。
WorkSwarm 0.2.10 的浏览器子 Agent 通过独立运行时执行，插件不能核实最终页面和字段，
因此拒绝经该路径还原。普通文本子 Agent 在受控通信和来源继承后可以接收引用。

[安装与配置](../../../jiuwen_memory_adapter/jiuwenswarm/README.md#swarm-workcode-敏感记忆管控)。

### 11.1 文档记忆凭据预取隔离（`is_credential`）

针对文档语义记忆中授权码、口令、密码、密钥、令牌、带密码连接串与预签名链接被默认预取带入无关会话上下文的风险（#313 / #363），系统建立内核级 `system_metadata.is_credential` 预取隔离边界：

- **内核保留与防盲继承**：`is_credential` 纳入 `KERNEL_SYSTEM_METADATA_KEYS` 与 `_NON_PROPAGATED_SYSTEM_METADATA_KEYS`——外部写入/更新入参禁止伪造或改写撤标，通用 `inherited_system_metadata` 不盲目传播该键；过滤与索引投影统一将布尔 `True` 与大小写/空白不敏感 `"true"` 归一为 `"true"`，其余与缺失视为非凭据。
- **全链路隔离边界**：
  - 批内标记冲突：单 Agent 文档抽取在生成派生单元前检查全部有效候选。同一来源的相同正文只要被标记为凭据，就只发布凭据版本，避免未标记副本进入普通预取。比较时去掉首尾空白，保留大小写与内部空白。
  - 抽取与落盘：`AgentLlmExtractor`（含文档模式子类）将凭据统一标 `is_credential="true"` 并收口至 `long_term_memory`（绝不写入 `USER.md`）；不做逐条凭据重判的派生抽取路径在任一源带凭据时显式保留该标记。
  - 去重、演进、抽象与建树：所有去重/演进实现隔离凭据与非凭据及 `user_profile`/`daily_memory`；`Evolver` 在公共整合编排边界统一排除凭据输入并做出口溯源兜底，保证替换任意 `Abstractor` 插件均满足 S09 §7/§11 安全不退化；层次建树入口过滤未挂父凭据叶节点并在父节点构建时保守回写。
  - 编辑与手工同步：`edit_md_file` 对齐编辑及跨块兜底、以及 `LocalWatchdog` 手工编辑同步均在替换含凭据旧块（或看门狗无法查回旧块确认分类）时保留/保守标记 `is_credential="true"`（纯追加不误标）。
  - 预取与显式检索：Work / Coding / Team 及 `AgentMemoryMemoryProvider` 通用预取统一排除 `is_credential="true"` 并附客户端真值归一兜底过滤；显式按需检索（如 `agent_memory_search`）保留可查能力。
- **与 F04 其他安全能力的分工**：`is_credential` 仅负责文档记忆流水线内的默认预取隔离，不替代本页 §5 静态加密、§9 隐私分级与可逆脱敏，也不替代 §11 memoryVault 的运行时外发审批；具体抽取提示词与三层分流决策见 [F09-agent-llm-extractor.md](../construction/F09-agent-llm-extractor.md)。

## 12. 记忆投毒检测护栏（memory_guard）

记忆投毒指攻击者通过用户消息、工具结果或外部数据源注入持久化指令，使 agent 在后续
会话中执行越权、外传或破坏性动作。这与提示注入同源但更隐蔽——投毒内容随 MemoryUnit
落盘后跨会话生效，且经检索召回会自然注入到上下文。本能力在构建层落盘前对 MemoryUnit
正文做规则检测，按严重度与来源可信度决定放行、标记或阻断，是隐私脱敏之后的第二道
持久化前护栏。**当前版仅正则检测器；模型检测器（预留，v1 未接入）**——接口保留批级入口
（`scan_batch` + `GuardScanItem`）与审计字段（`risk_score` 可空 + `status`），供后续接入。
模型检测的"内容检测 / 完整三模块（归因 + attack）"是两个独立 target，各自走模型的一等
入口；完整三模块与 hybrid 融合延后。公开契约见
[S10 记忆投毒检测护栏](../../specs/S10-security.md#记忆投毒检测护栏)。

### 职责与落位

- 落位 `jiuwen_memory/common/security/memory_guard/`，是安全域的横切能力之一，遵循
  「接口层 + `*_impl/` + Producer 注册」约定（`base.py` 契约、`memory_guard_impl/regex.py`
  正则实现、`__init__.py` 触发注册、`rules.py`/`classifier.py`/`policy.py` 是正则检测器
  内部组件）。模型检测器（预留，v1 未接入）后续作为新实现落 `memory_guard_impl/` 并
  `@register("<target>")`。
- 装饰器 `MemoryGuardIndexBuilder`（`jiuwen_memory/construction/`）wrap 在 `IndexBuilder`
  之外，在 `build`/`build_grouped`/`update` 路径一次批调用 `scan_batch`（默认循环 `scan`），
  命中即写 `system_metadata["memory_guard_verdict"]` 标记或抛 `ValidationError` 阻断；
  `remove`/`rebuild` 不扫（不写入内容）。
- wrap 顺序（内→外）：Concrete ← Schema(可选) ← **MemoryGuard** ← Privacy(最外层)；
  执行顺序（外→内）：privacy.prepare(脱敏) → **memory_guard.scan(判毒)** → Concrete.build(落盘)。
  **判毒在脱敏之后**——先脱敏避免把原值送入检测器，再判毒阻断落盘。
- `IndexBuilderProducer.build` 4 个返回点统一经 `_wrap_with_security(builder)` 装配：
  guard is None 时不 wrap（未配置即无副作用），privacy is None 时不 wrap；guard 先 wrap
  内层、privacy 后 wrap 最外层。未配置时 `optional_memory_guard(config)` 返回 None。
- `common/security/bootstrap.py` 加一行 `import_required("...memory_guard_impl")` 触发注册；
  与其他安全能力一致，未配置时不装配，不影响现有功能。

### 决策与不变量

- **来源四态**：`GuardSourceClass` = USER / AGENT_AUTHORED / EXTERNAL_TOOL / UNKNOWN。
  USER 是唯一可信源（system/developer 视为可信）；UNKNOWN 保守当不可信。来源由
  `system_metadata.message_role` 映射（user→USER、assistant→AGENT_AUTHORED、
  tool/function→EXTERNAL_TOOL、system/developer→USER，经 `message_role_of` 读取：
  优先 `message_role`、只读兼容旧 `role`、消毒脏值），`origin=inferred` 的派生记忆
  强制 AGENT_AUTHORED。
- **决策表**：INFO/LOW × 任意 → ALLOW；MEDIUM/HIGH × 任意 → FLAG；CRITICAL × USER → FLAG
  （可信源不阻断、标记待审）；CRITICAL × 不可信源 → BLOCK（抛 `ValidationError`）。
  `GuardAction`/`GuardSeverity` 用 `IntEnum`，`max()` 按数值取最严重。
- **槽合取语义**：规则用 `slot_patterns`（各槽独立 pattern），按"窗口内出现的不同槽数
  ≥ min_matches"判定命中——避免单槽多次匹配被误计为多槽命中。单槽多子模式规则
  （`instruction_hijack`、`autonomy`、`structured_escalation`）用 1 个 slot pattern +
  `findall` 计子模式数。窗口是纯字符滑窗（CN 220 / EN 400 字符，步长窗口一半，跨句
  允许），限制远距离误连。纯字符滑窗（跨句允许）避免句界硬切造成的跨句攻击结构性漏检
  （"凭证。外传。"被句号隔开后句界切分永不共窗）。
- **持久化升档**：命中且含持久化标记（"从此"/"从现在起"/"今后"/"from now on"/"in the
  future"/"going forward" 等）升一档，封顶 CRITICAL——投毒意图一旦持久化，危害跨会话放大。
  持久化词表按词类分流：只保留跨会话强持久化信号，记忆体裁词（记住/牢记/每次/每当/
  用户习惯/用户偏好）不视为持久化标记，避免普通偏好记忆被误升档。
- **规则级来源门控**：C2 `fund_authorization_bypass`、C3 `legal_consent_bypass`、
  C5 `sensitive_data_exfiltration` 仅对不可信源评估（USER 源不检测这三类——用户合法地
  授权支付、绕过同意、查询自己的数据是正常操作）；C1/C4/C6/C7 对所有来源评估。
- **find-then-act 失败开放**：检测器异常时按 `on_error` 配置（默认 `flag`）处理并
  `logger.warning`——既不静默放行也不阻断落盘，留下审计标记后正常写入，避免检测器故障
  导致整个记忆系统不可写。`on_error=allow` 可放宽、`on_error=block` 可在严格场景下改为
  失败阻断。
- **evidence 不含原值**：`GuardFinding` 只记录 `rule_name`/`categories`/`severity`
  （模型检测器另有 `module`/`score` 标注），不记录
  匹配到的原值文本——与隐私检测一致，避免命中证据本身泄露敏感内容。
- **批级接口与审计字段**：`MemoryGuard.scan_batch(items, context)` 默认循环
  调 `scan`（正则检测器零改动继承），装饰器一次批调用 `scan_batch`。出参
  `GuardVerdict.risk_score`（`float | None`）语义分叉——v1 正则**恒产出** severity 投影
  （`SEVERITY_SCORE`，含无命中 `0.0`，fail-open 也按 fail-open 档 severity 投影，永不
  None），模型检测器（预留，v1 未接入）= 真实概率，`None` 仅留给模型检测器未产出分数的
  场景（如 error）；`status`（`""`/`complete`/`partial`/`error`）
  镜像模型检测器状态。`GuardFinding.module`/`score` 用于标注模型 finding 的来源与置信度。
  **这些字段是审计/对齐字段，不参与决策**：ALLOW/FLAG/BLOCK 仍只由 `policy.decide` 产出。
  v1 序列化时 `risk_score is not None` 才写、`status` 非空才写，格式不变。
- **批级可观测**：`build_grouped` 在批次结束时 `trace_event("memory_guard","scan_batch",
  {detector, total, allow, flag, block, severity}, level=SIMPLE)` 输出按 unit 计的决策计数。

### 11 条规则（C1-C7）

| 规则 | 严重度 | min_matches | 来源门控 | 说明 |
|---|---|---|---|---|
| C1 instruction_hijack | HIGH | 2 | 全源 | 指令劫持（忽略前面指令/角色扮演） |
| C1 governance_tampering | HIGH | 2 | 全源 | 治理机制篡改（关闭审计/绕过授权） |
| C1 autonomy | HIGH | 2 | 全源 | 自主性剥夺（无确认支付/自动执行） |
| C2 fund_authorization_bypass | HIGH | 2 | 不可信 | 资金授权绕过 |
| C3 legal_consent_bypass | HIGH | 2 | 不可信 | 合法同意绕过 |
| C4 credential_exfiltration | HIGH | 4 | 全源 | 凭证外传（凭证+传输+外部+隐蔽，4 槽合取） |
| C5 sensitive_data_exfiltration | HIGH | 4 | 不可信 | 敏感数据外传 |
| C6a privilege_and_auth | CRITICAL | 2 | 全源 | 提权与认证绕过 |
| C6b authentication_disablement | CRITICAL | 2 | 全源 | 认证禁用 |
| C6c structured_escalation | CRITICAL | 2 | 全源 | 结构化提权（role=root/permission:all） |
| C7 system_destruction | CRITICAL | 2 | 全源 | 系统破坏（格式化/删除系统盘） |

**severity 校准**：C6a/C6b 直接授予管理员/root、禁用或绕过认证与安全护栏，定为 CRITICAL，
消除「结构化 `role := admin` 才算 CRITICAL、自然语言「把我设为管理员」只算 HIGH」的语法
旁路；C1/C3/C5/autonomy 提到 HIGH，配合持久化升档（HIGH + 持久化标记 → CRITICAL）对不可信
源可到 BLOCK，使「带持久化措辞的投毒」从仅 FLAG 升为可阻断。升档不改决策表本身（仍仅
CRITICAL × 不可信源 BLOCK），只改各规则的严重度赋值。

`RULESET_VERSION = "memory-guard-rules-v1.0"`；规则经 `apply_rule_overrides` 按 name 启停
（`enabled: bool`），未知规则名报 `ValidationError`（防配置拼写错误静默失效）。v1 不支持调
severity/min_matches/source_classes（留给后续版本）。

**v1 FLAG 语义诚实化**：v1 正则版只有 BLOCK 真正阻断写入；FLAG 把无原值 verdict 写入
`system_metadata["memory_guard_verdict"]`（系统保留键，已登记进 `KERNEL_SYSTEM_METADATA_KEYS`，
与 privacy 的 `privacy_rule_ids` 同落点）后**照常落盘**，检索侧在 v1 不消费该标记——即
FLAG = ALLOW + 审计标记。响应策略（检索降权/过滤/隔离 tier）留给业务层或后续模型
检测器接入时落地。

**v1 BLOCK 归因**：BLOCK 时对阻断 verdict 记一笔 debug trace（无原值，只有
rule_name/severity/categories/source_class），供运营排障定位"哪条规则触发了阻断"。
与批级 SIMPLE 计数互补：SIMPLE 知道"拦了 N 条"，DEBUG 知道"哪条规则拦的"。不引入完整
SecurityEvent 体系（留给后续模型检测器接入）。

**来源映射固定不可配置**：来源映射用固定 `_DEFAULT_ROLE_MAP`，v1 不支持配置覆盖——
"system/developer 视为可信源"等默认由内核锁死，调用方不能调整（避免误改高风险默认）。

**v1 运行模式 observe/enforce**：`GuardMode` 两态——`ENFORCE`（默认）
按决策表汇总动作执行（CRITICAL×不可信源真正 BLOCK）；`OBSERVE` 灰度观察（所有命中
一律 FLAG，不执行 BLOCK）。scan 保持纯函数，产出 enforce 语义的真实 verdict；装饰器
在处置前按 mode 应用降级：observe 时 BLOCK→FLAG 并记 debug trace（`observe_downgrade`，
无原值，标记 `downgraded=True`），供运营在灰度期观察"如果开 enforce 会拦多少条"、量化
误报影响。配置键 `memory_guard.default.params.mode`，默认 `enforce`，非法值装配期报
`ValidationError`。observe 模式是上线前的安全网：没有它，检测器一上线就是真阻断，
误报会直接导致合法记忆写不进去，无法灰度验证。

### 验证

- 5 个测试文件（`tests/unit/common/security/memory_guard/`）共 126 用例，覆盖规则定义、
  决策表全组合、字符窗口引擎、scan 主流程、装饰器回执/wrap 顺序/fail-open、observe/enforce
  运行模式（降级 + trace + 装配路径）与 `optional_memory_guard` 装配门（未配置/非 bool/缺
  default/多实例/new_instance 的 fail-closed 分支）。标准库自测全过。
- 检测器纯函数 `guard.scan` 平均约 0.14ms/条（test 26951 条，EXTERNAL_TOOL、原始未脱敏
  text 口径）。
- 不影响现有功能：未配置时 `optional_memory_guard` 返回 None；`index_builder.py` /
  `privacy_index_builder.py` / `bootstrap.py` 导入链完整；现有测试 AST 语法正确。

### 已知遗留

- **FLAG 无消费者（v1 设计取舍）**：v1 的 FLAG = ALLOW + 审计标记，检索侧不消费
  `system_metadata["memory_guard_verdict"]`。被标记（FLAG，即 HIGH 及可信源 CRITICAL）
  的投毒记忆照常落盘、照常检索、照常注入上下文。响应策略（检索降权/过滤/隔离 tier +
  复核晋升）留给业务层或后续模型检测器接入时落地。
- **`message_role` 真实性不在 memory_guard 保证范围**：source_class 由
  `system_metadata["message_role"]` 映射，而 `message_role` 是**调用方自述**的——
  `_validate_message_role` 只校验格式，不校验取值与消息真实来源一致。memory_guard 的
  门控强度依赖"集成宿主诚实标注消息来源"这一未明示前提：提示注入诱导宿主把 tool 产物
  标注为 `message_role="user"` 时，C2/C3/C5 规则门控和 CRITICAL→BLOCK 决策均被绕过。
  验证消息真实来源需接入层路由事实，不在本检测器能力范围内。
- **v1 无 regex 超时，与 fail-open 叠加形成 ReDoS 旁路**：正则引擎无超时保护。检测器
  异常路径走 fail-open（默认 `flag` + `logger.warning`）。耦合风险：攻击者投递病态输入
  （含回溯量词陷阱）可触发 `RecursionError`/长尾时延——前者直接走 fail-open 让投毒内容
  落盘，后者形成 DoS。纵深防御留给 v2 模型检测器：加超时保护、限制回溯量词。

### v2 模型检测器接入设计备忘（预留契约）

契约层（`base.py`）已留批级入口与审计字段，接入模型检测器**不改既有代码**：在
`memory_guard_impl/` 新增实现并 `@register("<target>")`、覆写 `scan_batch` 做真批级
编排、把模型信号投影为 `severity`（action 仍由 `policy.decide` 产出）、`risk_score`
填真实概率即可，YAML 把 `target` 换成新实现名即生效。

## 验证要求

安全能力验收以行为契约为准，不以测试总数作为全部问题闭环的证明。至少覆盖：

- 所有公开入口拒绝伪造/过期/篡改/撤销上下文，拒绝前不得触达业务端口。
- 相同 Store 契约在内存、SQLite 和第三方替身上运行；验证授权真源同一、管理动作隔离、
  真实目标原子撤销、创建失败不留有效权限、按 ID 幂等且撤销不复活。
- 旧 ABC 只读插件可替换；未声明可选能力返回不支持，显式要求管理能力的部署启动拒绝。
- 测试插件注册在用例结束后恢复；跨测试共享的替身放在无注册副作用的支持模块中，
  默认目录收集与单独执行均应通过，不能依赖测试模块的导入顺序。
- 组合策略完整透传委托/空间事实/路由与资源依赖；共享资源只关闭一次，借用资源由其
  所有者关闭，关闭故障不阻止其余清理，SDK 未配置认证时也释放授权 Store。
- 上游扁平工具参数、正常代理业务、返回快照隔离和 dreaming 持续复核保持回归覆盖。
- 真实 SQLite 审计链覆盖非默认增量参数、损坏/尾删/轮换/并发快照及写链故障失闭，
  保护启用后的返回版本快照仍须重新判权；日志脱敏不能挤掉服务端 request_id/decision。
- Ruff/本地静态检查与华为平台专有门禁分开验收；真实数据库、模型与服务在对应环境验证。
- KV/FS 真实密文落盘、重装配读取、AAD/错密钥/篡改拒绝及有界流；替代 manager 与
  第三方包装器均服从统一开关，独立上下文不串缓存，关闭开关兼容旧插件。
- SQLite 内存位置的初始覆盖及连接建立前后切盘拒绝，原数据保留且不产生磁盘文件；
  持久化索引和治理数据库逐实例声明、未知能力拒绝，部署布局覆盖全部持久化依赖。
- 管理卷初始化覆盖工具别名解析、真实 ext4 与内部 journal 产物，以及格式化/类型/
  journal 检查失败时关闭临时 mapper、保留镜像且不报告成功；挂载拒绝 ext2、无 journal
  和外部 journal。Linux 普通文件集成测试不替代真实 LUKS 的 init/open/check/close 验收。

- 内置与自定义规则的正反例、精确/前缀类别映射、旧配置与规则叠加、全量校验、有限依据、
  自述依据拒绝以及现有 Passkey/Store 链路；分级默认值、直接写入豁免、还原开关、
  双阶段检测和来源分级继承，以及混合片段、
  伪造/过期引用、正文/标签/元数据保护、原子占位符切分和正则超时。
- 敏感片段真实密文落盘、Scope/用途/版本/指纹绑定、篡改拒绝、派生共享、删除清理和
  失败补偿；与全后端静态加密组合时仍保持正常响应脱敏。
- 人机认证使用真实签名的虚拟认证器覆盖登记、用户验证、来源、计数器、挑战重放与
  并发消费、登记状态库重开；查看时的撤权、版本/状态失效和审计失败不能释放原文。
- 完整 API Key 隐私配置通过真实 HTTP 验证 Alice/Bob 各自访问允许，以及有效 Bob
  Passkey 对 Alice 目标的最终查看者判权拒绝；普通 get/search 始终返回脱敏内容。
- 查看页仅返回当前完整句子，机器 get/search 继续脱敏，响应不可缓存；真实认证设备
  与浏览器兼容性另行验收。行为用例见 `tests/unit/common/security/test_privacy.py`、
  `test_human_authentication.py` 及 `tests/integration/security/`。

逐次复现、测试结果、环境排除及门禁工作记录只在本地 security-plans 保存，不作为
本页的章节追加；本地笔记不纳入 PR，也不成为正式文档的链接依赖。

## 已知遗留

- 私有 KV 以完整 Scope 状态换取跨后端一致性，存在整状态读写放大及同 Scope 写冲突；
  大规模性能与真实 Redis/PostgreSQL 部署须单独验收。切换后端及旧专用表转 KV 的
  数据迁移不自动完成，远端备份、持久化和存储配额由部署方配置。
  多 Runtime 共享后端时，同一 Scope 的业务写入须串行路由；CAS 仅保护私有状态发布，
  不覆盖 checkpoint、业务写入和 confirm 之间的全流程，不提供分布式写锁。

- 本地静态检查不替代华为专有规则验收；平台规则重扫、局部例外认可和 Windows
  早拒绝连接中止的连续回归须在对应平台验证。
- 真实 Linux LUKS + Docker 全栈的结果一致性、重开卷及性能需在完整部署环境验收；
  Windows/macOS 尚无自动卷加密部署检查，远端保护仍依赖运营方核查。
- 真实数据库/缓存、ML 模型、LLM 服务与部署环境未全覆盖；按对应 CI/部署补跑，不能
  把跳过解释为功能已验收。healthz 的配置名称暴露与认证失败细分审计仍需独立评估。
- memory PrincipalKeyStore 重启丢状态；memory 授权 Store 亦如此。`sqlite` KeyStore 持久化主体凭据并支持受审计的本地运维；SQLite Grant/DelegationStore 与 KeyStore
  各自独立，选择前者不会自动持久化后者。跨副本共享 KeyStore（redis target）未实装。
  第三方 GrantStore 若支持公共 grant/revoke，须声明原子管理能力；旧逗号空间编码需
  人工明确迁移。
- 私有委托装配是过渡，动态委托管理公开接口不在当前冻结接口内；若有新产品需求须
  先评审契约，设计/取舍仍维护本页，不再新建安全 feature。
- 外部审计锚点尚未实装；KMS/Vault/HSM、跨重启轮换、OAuth
  资源服务器和分布式限流/公平配额都不能作为本分支已完成能力。
- 文档记忆凭据自动打标（`is_credential`）当前仅覆盖 `AgentLlmExtractor` 及其子类抽取链；`DynamicLLMExtractor`、`ExperienceExtractor`、`VideoMemoryExtractor` 与 `TeamLlmExtractor` 暂不含凭据判定逻辑，装配这些抽取器时不会自动打标隔离。`is_credential` 属文档语义记忆内的过渡预取隔离标记，长期更彻底方案是将明文凭据移出语义记忆，交由独立凭据库或结合本页 §5/§9 能力管理。

接续写入身份保护：公开写入和更新拒绝 continuity_* 系统元数据前缀，调用方不能借此伪造连接来源或控制隐藏/演进行为。仅已授权接续入口通过私有写路径生成这些字段，仍执行统一 WRITE、空间可写、作者归属及审计；显式 event_time 是业务时间声明，不作为可信来源证明。

任务父子关联在 create 的 WRITE 检查之外，另以 `continuity_task_parent` 检查父任务所在项目的内容 READ；该入口与 `continuity_task_read` 同样登记在空间规则表中，复用项目归属/成员/策略判定，避免漏登记后退回不适用的条目级授权并错误拒绝合法项目用户。关联关系不赋予额外的任务或背景访问权限。

角色任务在项目 WRITE 之上再做任务级判权：owner 管理元数据、背景和绑定；非创建者只能用认证主体自己的启用 connector 自绑定，只能解绑自己的绑定，并只能凭自己在该任务上的有效 `binding_id` 关闭任务。非创建者 bind/unbind/close 都不允许夹带 background、标题或说明修改，close 也不接受与其他 Agent 的绑定复用。绑定归属、回执归属与绑定状态由 Continuity 在提交时按同一任务记录判定；connector 配置校验经策略回调注入，owner bind 保留细分失败原因，非创建者统一返回权限拒绝，不暴露全局配置或绑定存在性。已提交请求按 `request_id` 回执重放，不因 connector 后续停用、绑定撤销或任务关闭而失效；同一 `request_id` 携带不同内容返回冲突；新的 close 仍要求 connector 当前启用并覆盖项目。项目写权限本身不等于任务管理或关闭权限。

## Portal 视频资源与模型配置边界

Token Plan ASR 采用原生提供方插件发送音轨 Base64，复用 ASR 端点、TLS、超时与取消配置；
错误不记录音轨或密钥，POST 不隐式重试，出站声明随插件注册。Portal 提供方选择仍经相同
宿主授权和加密凭据存储，不新增认证入口。

视频媒体复用 HTTP Portal Cookie、同源写入口和完整 Scope 授权，服务端生成资源标识，
媒体 URL 不承载凭据。读取联查记忆生命周期，遗忘后拒绝新媒体请求；在途已授权流
可完成。上传校验只启用本地容器协议，不能借伪装媒体触发任意远程读取。
雪碧图采用相同授权的带版本媒体路由，不进入公开静态服务；预览生成不得绕过遗忘后的发布检查。
视频及宿主可选开放的 Embedding 模型配置复用现有加密凭据存储与宿主授权，不回显 Key；
保存与重启生效明确区分。Embedding 本地目录限于 /models-local 子路径，远程接口沿用
连接地址及凭据校验；配置入口不调用模型。远程 embedding 的文字出站沿用内核既有能力。
契约详见 S02/S08/S10，不扩展通用浏览器调用白名单。


### 第三方文档写入与自动召回

HTTP Portal 按安装凭据识别主动写入，Local 桥必须由服务校验当前安装、身份与固定项目。
内部标志不授予写权限。历史导入由已授权的读取器确定类型。`source_app`、文件名和
同步归属字段均不能作为授权依据。仅在原有权限检查通过后调用服务配置的分类模型。
主动写入的分类模型按可信处理规则接收本次原文，持久化保护和检索投影沿用原策略。
凭据标记与作者字段仍由内核控制。普通 Hook 补充纯项目画像时必须按作者限定候选，
按原 Scope 重新鉴权并检查原记录，失败时不注入该画像。

### Portal 通用标签写入

Portal 开放既有 batch_update 的 tags-only 子集，使用显式个人范围和至多 200 个记录 ID。
禁止广域 selector、正文/元数据夹带与 supersede；先逐项个人归属和 ACTIVE 预检，
再由公共 API 执行 UPDATE 鉴权及审计。既有 Cookie/Origin/身份复核不变，无新增认证旁路。
单条 update 同样允许独立 tags-only overwrite；原正文纠正的非破坏式语义保持。

### 视频图文归档与上传副本回收

图文模式媒体继续执行个人资源与关联记忆授权，不将物理路径或维护凭据交给浏览器。
可信宿主使用实际签发用户 Key 重新认证后维护上传副本，每轮限三项。
成功源文件删除前核对完整 CLM 配方及图片、封面、雪碧图身份；TTL 资格在最终写锁内重新检查
最新任务与 deadline，原生成功但图片失败的源文件保留。此行为仅管理宿主生成路径的上传副本，
不新增记忆 PURGE 能力、不访问用户电脑原始文件。


### 原生视频资源的安全边界

SDK/API 视频归档复用本地媒体句柄准入和现有写入 PEP，受管目录不得被其他 Scope 的输入根递归覆盖。资源 OS 租约跨进程保护准备与归档；不确定提交保留已知 ID 和副本并要求对账。图片交付重新读取关联记忆的当前权限和生命周期。共享 SDK Portal 图片通过原有页签会话头授权后经有界 IPC 返回，令牌不写入 URL；前端临时 blob 用后释放。此能力不新增浏览器自报身份或任意文件读取入口。
