# S10 — 安全横切契约（Security）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | `jiuwen_memory/common/security/`、`jiuwen_memory_entry/`、`jiuwen_memory/api/`、`jiuwen_memory/storage/`、`jiuwen_memory_adapter/agent_security/` |
| 最近一次修订日期 | 2026-12-25 |
| 关联特性文档 | [F04 安全能力与设计决策](../features/common/F04-security-interfaces-and-encryption.md) |

## Portal 视频媒体入口

视频路由只接受现有 `/v1/` Cookie 会话，不接受媒体 URL 凭据或独立 Bearer 绕过。
宿主校验 Host、端口和写请求 Origin，并复用认证、审计、限流及工作预算上下文。
资源登记完整 Scope 与会话绑定精确相等；浏览器不能自报身份或提交本机文件路径。
写操作仍经过公共 check_write，原生解析入口执行本地视频写预检。

原视频、封面及带版本雪碧图均复用同一媒体授权；过期预览版本不交付。
每次媒体读取校验资源所有权与关联记忆读取权限。关联记忆非 ACTIVE、部分写入待
核对或资源已隐藏时拒绝媒体访问。媒体授权到文件打开与遗忘串行，遗忘后新请求不能
通过旧任务快照恢复资源；已授权打开的在途响应允许完成。所有媒体响应 no-store。
悬停预览的页面内缓存仅保留最多六张、压缩图合计 8 MiB；切换页面、会话失效或
卸载时终止请求并释放缓存，不写入浏览器持久存储。
文件只按生成 ID 在服务端绑定根内定位，拒绝符号链接；FFprobe 强制容器和 file/pipe
协议，预览不使用客户端 URL。视频遗忘使用原有生命周期接口；图文模式的上传源副本由可信宿主保留策略回收，不扩展记忆物理删除权限。
视频及宿主可选开放的 Embedding 模型配置使用相同 Cookie、Origin 与宿主授权；
凭据不回显契约见 S08，Embedding 本地路径只允许挂载模型目录内子路径。
授权和保存均不等于模型健康验证；外部 embedding 服务会收到待嵌入的文字。

## 显式明文记忆维护

新增封闭动作 `Action.MIGRATE_MEMORY`，归专用管理动作、不可委托；普通 WRITE、Grant
或 Delegation 不能扩大范围。StandardAuthorizer 对该动作终局裁决：ROOT 全域、ADMIN
仅本 org、USER 仅自身主体且 space 必须与凭据精确相等（包括空 space），保留 USER
凭据非空 agent/session 限制。空 space 不授予其他空间的维护权限。第三方 Authorizer
仍须明确允许，工具额外执行同一角色范围上界，不因替换 PDP 放宽硬边界。

独立维护入口用实际配置的认证器取得受控身份；按实际 manager/端口和公开位置身份去重，
先按身份过滤 Scope 再读取候选值，逐项执行在线撤销/时效复核、PDP 与物理身份校验。
扫描和 JSONL 输入均须在鉴权及操作前通过目标插件的无损 Scope 校验；无法无损表达的
命名空间明确拒绝，不因显式输入而跳过存储约束。
写前持久化尝试审计，不将原文或凭据写入结果/审计 detail。配置、位置和角色不能由
业务 payload 自述。inspect/migrate/clear 均不挂到正常启动或读取流程；操作失败返回
工具自己的结构化结果；正常读取的非信封拒绝沿原 BackendError 异常契约失败，不当作空结果。
迁移编排、结果和格式校验位于 deploy/migration，使用独立装配根，不导入私有 Kernel、
不装配 MemoryAPI 或启动调度/摄入/文件监听后台任务；配置来源位置守卫、认证撤销真源、
审计完整性与共享资源关闭沿用现有公开插件契约。具体维护和清空边界见 F04 §5.3 与 S02/S06。

独立 CLI 的 --config 同时接受内核 YAML 和包含 memory_api 映射的服务 YAML；后者仅提取
memory_api，不将 profile 等外层键当作内核命名空间，不在该段类型非法时回退默认配置。
环境变量按选中内核段的既有规则展开；文件读取、YAML/基础结构失败返回错误码和可读
message，不回显原文或秘密值。此输入适配与诊断不改变 Config 或 MemoryAPI 的公共契约。

存储扫描按 --batch-size/--batch-bytes 分批，达到预算返回 partial 和 cursor，已成功项保留。
--cursor 绑定原操作及实际端口位置清单，仅为进度；每次续跑重新认证、复核 Scope、凭据
状态与 PDP，不能靠游标扩权。各批失败项需独立汇总，不因后批完成而视为前批已成功。


## 个人实例的配置权限

HTTP 自动开放 Portal 配置编辑时，安全 Runtime 和认证插件都须通过 fixed_personal_owner
能力明确声明固定的个人身份，不能从插件 target 名字推断。内置 standard + 固定身份 DEV
声明 local/developer；DEV 多身份映射不作该声明。替换插件实现不继承旧实现的能力声明。
身份检查与启动装配选用同一个安全 Runtime；内联和具名引用的认证配置都按实际引用的插件检查能力。

HTTP 启动先检查上述身份声明，再决定是否打开或创建配置库。没有声明或宿主直接传入
自定义安全组件时，普通启动跳过配置库。宿主仍可显式接入配置存储和授权。每次读取
或修改都执行 MemoryAPI 的 READ／WRITE 判权，写入前检查审计完整性并记录配置访问。

### 浏览器会话

宿主为当前实例生成随机的一次性访问授权，5分钟有效。授权放在 URL 的 # 片段中，
页面交换前清除片段；bootstrap 只接受有效授权，不接受浏览器声明的身份。
授权只兑换一次，随后使用 1 小时有效的浏览器会话。使用 Cookie 时必须为 HttpOnly、
SameSite=Strict，路径限定为 `/v1/`。任意来源的宿主网页均可嵌入 Portal。
iframe 和跨进程共享页面兑换会话票据，经 `X-Memory-Portal-Session` 发送同源请求。
普通 iframe 的票据保存在页面内存中。宿主签发链接时可绑定经验空间，绑定后页面使用同一请求头，并在
当前浏览器历史条目中记录会话票据以支持刷新。经验请求使用认证组织和绑定的空间，仍检查记录的读取权限。
经验详情仅展示当前用户自己的来源任务和会话，并对每个来源 Scope 单独检查内容读取权限。
共享 Portal 的经验请求只由签发链接的 Provider 处理，来源注销或断开后返回 401。
跨进程共享页面的票据保存在当前浏览器历史条目的状态中，供刷新后继续使用，收到 401 后清除。
共享会话绑定记忆库和签发时的可信身份。该身份可操作具有相同认证主体、角色、凭据标识
和委托的在线实例。
共享 Portal 仅通过系统账号私有的本机通道向 SDK 转发。Windows 命名管道须拒绝远端
连接，客户端须核对管道所有者。在线登记标记不包含浏览器会话、认证凭据或模型配置。
接续模式签发的会话还绑定到签发链接的 Provider。签发及处理请求时，Provider 的认证主体
须与其借用 Runtime 时相同。来源注销或断开后返回 401。选择其他 Runtime 的配置时，
所选 Runtime 还要校验请求身份和配置权限。
确认签发实例的凭据标识改变后，服务端撤销该实例用旧凭据签发的会话和未兑换的链接。
撤销的会话在签发实例退出后仍然失效。认证主体、角色、签发方和委托等身份属性相同的
实例可以用当前有效凭据重新登记，签发新链接。
配置操作仍由目标实例验证当前身份和权限。会话存于页面服务的有界注册表，关闭时清空。SDK 和
HTTP 的本机 Host 与 Origin 校验继续生效。
Portal 页面、浏览器会话请求和托管配置接口的响应使用 `Cache-Control: no-store`。
Portal 页面通过 `X-Memory-Portal-Browser: 1` 标记业务请求。此类请求必须有有效的浏览器
会话，只能调用个人记忆管理、经验记忆和模型配置所需的接口。会话失效返回 401，页面提示重新打开。
HTTP DEV 的直接 API 调用仍使用原认证规则。

本机 Operator 页面使用独立的本机管理令牌，令牌保持 `USER` 角色，不能直接通过管理面准入。
宿主只有在独立安装标识等于 `portal-operator` 且请求属于浏览器会话时，才能对
`list`、`search`、`get`、`update`、`delete`、`task_memory_catalog`、
`task_memory_records` 和 `task_memory_record` 创建一次性的 ROOT 管理上下文，并附加
不可由浏览器提交的 `personal.operator_view` 属性。该上下文放宽同组织内的个人范围发现，
允许按显式 Scope 与记录 ID 执行单条 update/delete，并允许任务空间聚合；跨组织仍拒绝。
上下文不作用于 add、batch_update、配置、经验写入口或 Agent 接入，也不修改令牌记录、
聊天 Agent 的安全上下文或后续请求。Operator 令牌不得复用安装令牌，安装令牌也不得通过
请求头或 payload 自报该属性。

SDK 每次请求重新取得并复核宿主的可信身份。HTTP 会话用原凭据重新认证，并保留原来的
限流和并发保护。认证结果与打开页面时的身份不一致时返回 401。服务端用记录的 Scope
和 ID 定位，并执行 MemoryAPI 判权。宿主签发的写入范围必须
属于同一认证组织和用户，浏览器不能重新签发该范围，写入仍执行原权限检查。

### 模型 API Key

模型 API Key 用于调用出站模型服务，与用户访问记忆服务的入站凭据分开管理。普通配置
只保存引用，Key 原文由已有 local CryptographyProvider／KeyProvider 加密后单独保存。
密钥文件权限、路径绑定和丢失后的行为见 F04 §5.2。
Portal 更换模型服务时要求显式提交服务网址、API Key 和模型名，避免将原 Key 随请求
发送到新服务。加载 Portal 保存的 Key 时复核其绑定地址。恢复启动时的模型服务使用
启动配置里配套的凭据。地址与 TLS 约束见 S08。

读取、错误、日志和差异预览不返回 Key 原文，空输入保持原值。缺少受保护保存能力时
该字段只读，不能写明文文件替代。统一存储加密部署不支持内置配置覆盖，不能绕过原
部署保护。入站 KeyStore 使用单向验证，不能拿来保存需要读取的模型 Key。

## 范围 / 边界

本规约定义请求认证、主体凭据存储、资源保护（限流 / 并发预算 / 绑定策略）、静态加密配置、
授权判定与安全运行期装配不变量。PR1 已交付认证和加密；当前能力与设计边界统一见
[F04](../features/common/F04-security-interfaces-and-encryption.md)。后续安全能力更新
只维护 F04，不再新增安全 feature；逐次执行与验收记录不进入正式能力总纲。
既有接口的签名、值对象及安全语义保持固定；安全插件可按 S09 增量声明独立能力，
不得通过实现私有状态替代公开契约。固定 DEV 默认角色按下文「DEV 默认隔离与显式提权」
收紧为 USER，其余公开签名和默认行为不变，原本地管理流程需显式选择 ROOT。
审计完整性由 PR3 提供可选的链式 HMAC 实现；实现与部署边界统一见 F04。

下层 jiuwen 安全能力归属 `jiuwen_memory/common/security/`，按能力域分子包。
独立 agent 侧插件通过公开 SDK 消费这些能力，不属于内核认证/授权真源；其外发与
宿主装配契约见本文末「agent 侧敏感记忆使用与外发契约」。下表只列下层能力：

| 子包 | 承载 |
|---|---|
| `authentication/` | `Authenticator`、`PrincipalKeyStore` 与内置实现（api_key / dev / trusted 三种模式）。进程内调用方经 `request_context.internal_context(authenticator)` 显式穿过认证边界——身份由传入的认证器产出，调用方不能自述身份 |
| `authorization/` | `Authorizer`、`GrantStore`、`DelegationStore`、Scope 覆盖规则与 PR2 实现 |
| `cryptography/` | `CryptographyProvider`、`KeyProvider`、ENC1 本地信封实现 |
| `protection/` | `RateLimiter`、`WorkloadGuard`、`BindingPolicy` |
| `types.py` | `AuthContext`、PR2 预置的 `RequestSecurityContext`、`CryptoContext`、`Role`、`Surface`、`Credentials` |
| `runtime.py` | `SecurityRuntime`：持有能力引用、启动期健康检查、统一生命周期 |
| `capabilities.py` | 兼容增量能力协议、装配声明校验与安全资源所有者；不改变旧 ABC 抽象方法集合 |

`authorization/` 的契约随接口分支固定，PR2 提供 `StandardAuthorizer`、
`RoutingAuthorizer`、`SpaceAwareAuthorizer`、memory / SQLite Store 与 PEP 接线，当前实现已
完成核心接线；SDK 凭据源与受控代理代写的设计决策见 F04。
`audit_integrity/`（PR3）提供 `chained_hmac` 实现、内存 / SQLite 链式后端和
`ProtectedAuditLogger` 接线；必须显式启用，不改变未装配时的 unsupported 契约。
外部 `AuditAnchor` 没有产品实现，`anchor_policy=required` 无锚点时拒绝。

> 历史状态：这些能力此前平铺在 `common/authentication/`、`credential_store/`、
> `admission/`、`encryption/` 与 `type_def/auth.py`。那是迁移前的目录形态，不再作为
> 新代码的约束——新增安全能力一律落 `jiuwen_memory/common/security/<能力域>/`。

## 不变量

### 身份与认证

1. 请求身份只由认证中间件产生，客户端 payload 中的身份字段不是可信身份来源。
2. `Authenticator.authenticate` 成功返回 `AuthContext`，失败抛 `AuthenticationError`；不得返回默认身份。
3. `AuthContext` 是 frozen value object；其 `actor` 使用全局固定的可变 `Scope` 类型，内置
   Authenticator 必须为每次认证返回独立的 Scope 快照，不得复用模块级或 Store 内对象。
   `RequestSecurityContext` 的来源证明绑定 actor 全部维度；构造后原地改写 actor 必须导致
   PEP 校验失败。
4. `Authenticator.mode()` 返回**开放字符串**而非封闭枚举。核心不得按该值分支——需要
   分支的行为差异必须由 capability 方法显式声明，第三方实现无需改核心即可接入。
5. **actor 全局形态不变量（IMPL-01 §1.1）**：`AuthContext.actor` 恒为单主体--`org`
   必须非空（部署级凭据用 `org="system"`）；`user` 与 `agent` 必须且只能有一个非空；
   `session` 若非空必须挂在已确定的主体下。规则对**所有**认证模式统一生效（内置
   API Key / Trusted / DEV / Root Key 与第三方 `Authenticator`），由
   `security.types.validate_actor_form` 在 `authenticated()` 和受控上下文构造边界
   `new_request_context`（含 `internal_context`）统一执行，非法形态不得签发来源证明，
   surface 认证拒绝按入口策略留审计。`Scope(user=..., agent=...)` 同时非空仍是
   资源层 `principal_path` 的合法层级表达，只是不作为认证 actor。
6. **具名系统主体**：为兼容上游既有开发环境及本地数据，固定 DEV 产出
   `Scope(org="local", user="developer")`，默认 `Role.USER`；Root API Key 产出
   `Scope(org="system", user="root")`。ROOT 权限只由 `role=Role.ROOT` 表达，不来自
   actor 形状。授权时只能由 `Authorizer` 根据显式 `AuthContext.role` 执行 ROOT 闸门；空
   actor、目标 Scope 形状或 ContextVar 均不得推导出特权。

- **凭据在线复核接缝**：`PrincipalKeyStore.is_revoked` 与 `CredentialStatusRegistry` 已在 PR1
  实现并有镜像单测；`ApiKeyAuthenticator` 在认证期校验 Store 覆盖了撤销查询。
  `AuthContext.credential_status_required` 显式声明是否需要在线复核，并通过
  `(credential_type, credential_issuer)` 路由到平行 Authenticator 各自的真源。ROOT key、
  trusted gateway 等身份可携带非空 `credential_id` 做审计，但 capability 为 false，不能由
  id 形状猜测撤销语义。声明需要复核却缺少 id 或注册 issuer 时 fail-closed。
  `AuthContext` 仍是纯数据值对象，不携带 Callable 或 Store 引用。唯一 PEP 必须通过与
  Authenticator 共用真源的 Registry 逐请求复核，使撤销前缓存的上下文立即失效。

- **主体凭据持久化与本地运维**。SQLite 凭据记录保存完整 Scope，重启后仍有效，角色按
  org/user/agent 登记。凭据操作限于单实例本地卷的同 UID 运维进程。进程用服务配置和密钥，
  从标准输入验证 ROOT，签发拒绝 ROOT 角色。按主体列出完整作用域、角色、时间、状态和
  指纹，只在签发结果审计成功后一次性交付明文。撤销对同一指纹幂等。
  服务持有排他锁完成初始化，运维持有同一把锁只打开已初始化的库。审计模式、版本或
  文件检查失败时拒绝操作。链式模式复验稳定快照，受保护追加失败只锁存于该记录器实例。
  凭据库健康检查只读验证凭据表与角色表的必要列，不保证可写。SQLite 读写及提交失败
  映射为 BackendError，输入校验和角色冲突仍保持原有语义。
  已授权的运维操作通过同一 request_id 关联 authorization 和 outcome。签发两阶段均记录
  target_role。decision 表示授权决定，结果以 status 为准，区分 completed、
  invalid_credential_operation、invalid_key_fingerprint、credential_read_failed 和 commit_status_unknown。
  操作与结果审计同时失败时保留原状态及可用指纹，并标记 outcome_audit_failed。
  缺少审计、授权审计写失败或链不可验证时拒绝读取及变更。已确认提交但结果审计写失败时，
  stdout 为空，stderr 返回指纹及 `committed_audit_outcome_failed_needs_revoke`
  或 `revoked_audit_outcome_failed`。提交未知返回 `commit_status_unknown` 并要求核对。

- **PR2 显式上下文**：`MemoryAPI`、dispatch、HTTP、MCP、CLI、插件和进程内调用都必须显式
  传递受控构造的 `RequestSecurityContext`。Handler 不得保留 `identity` / `acting_user` 或
  payload actor 兼容旁路；ContextVar 只用于日志与 trace。

### 授权与资源隔离

23. `MemoryAPI` 是唯一业务 PEP，`Authorizer` 是唯一 PDP。旧 `PermissionManager` 可以为尚未
    迁移的历史代码保留，但不得处于生产请求判定路径，也不得成为第二套授权真源。
24. PEP 必须先验证上下文来源、actor 完整性、时效和需在线复核的凭据，再读取空间事实、访问
    业务 Store、创建 fallback space 或产生任何其他业务副作用。
25. `Authorizer` 只根据显式的 `AuthContext`、服务端构造的 `ResourceDescriptor` 与 `Environment`
    判定；不得解析传输协议、读取 ContextVar、读取业务 payload 或自行加载 MemoryUnit。
26. 判定顺序固定为管理面角色闸门、ROOT、org 硬边界、owner-cover、Delegation、Grant、默认拒绝；
    非 ROOT 不得跨 org，普通 Grant / Delegation 不得越过管理面角色闸门。
27. `GrantStore` 与 `DelegationStore` 是授权状态真源。`grant_id` 由服务端生成；撤销按 ID 幂等、
    单调且同 ID 重放不得复活。公共 grant/revoke 与实际判定必须访问同一具名 Store 实例。
    撤权须对 ID 对应的真实 grantor 判权，并在执行时原子绑定该目标；不得信任请求 grantor。
    同 ID 的活动记录更新全部值对象字段；已撤销记录保持原状，不接受重放复活。
    空间限制必须无损存取；旧格式有歧义或编码损坏时拒绝，不能解释为不限制空间。
    一个管理域仅允许一个共享 GrantStore；singular/plural 是同一真源的对象/列表视图，
    不代表扇出提交协议。多个不同 Store 在装配期拒绝，PEP 在管理写入前再次检查。
28. 允许结果必须给出 rule，拒绝结果必须给出稳定 `DenyReason`；授权依赖故障必须与正常 403
    拒绝分开映射，不得吞错并降格为 deny。
29. RoutingAuthorizer 的路由字段只能来自服务端可信资源属性；未命中必须进入明确的安全
    fallback；任一可达的 test-only delegate 都使组合 Authorizer 为 test-only，生产装配须拒绝。
30. `SecurityRuntime.authorizer` 与 PEP 持有的 Authorizer 必须是同一实例；认证、凭据复核、授权
    判定和授权管理使用的具名能力也必须共享对应真源。
    此要求同时适用于独立 SDK 和 Server 装配。Server 的绑定和一致性校验由 API 包
    公开 assemble_server_runtime 完成，返回 S02 定义的 ServerRuntime；Access 不得
    依赖 MemoryRuntime/API 实现的私有字段或绑定方法。显式替换认证器时 Registry 只保留新认证器
    的真源，不得把旧 issuer 的凭据继续当作当前部署有效身份；绑定过程先健康检查再替换。
31. `AllowAllAuthorizer` 只允许显式测试装配。固定 DEV 默认 USER；未另获授权的跨 org/user
    请求必须拒绝。只有可信部署显式配置认证器 `params.role: root`，才经真实 Authorizer
    获得 ROOT 权限，不得靠旧 permission fallback、空 Scope、请求头或缺省放行。
32. 受控代理代写保持认证 actor 为真实单主体 agent。被代理用户只能从服务端绑定的
    Delegation 真源取得，不能从目标 Scope、请求 metadata 或 header 自述取得。
    凭据绑定与 PDP 共用同一 Store；认证后缓存的上下文仍须逐次复核委托有效期、撤销、
    动作、凭据/会话和空间限制。代理权限不得超过委托人当前内容权限，治理权不随委托转移。
    作者标记和检索坐标可以由有效委托派生，审计 actor 不得替换为委托人。
    委托存储只由 Authorizer 选择；启用凭据委托绑定时，Security 必须复用其公开真源能力
    返回的唯一 Store（按对象身份去重），不得独立选择、重建或回退到具名 `default`。
    缺失或多个不同真源时装配失败；未启用绑定时不要求唯一委托真源。
    `security.<name>.params.delegation_store` 不再接受；绑定映射与可信初始化记录仍归
    `security.<name>.params.delegation_bindings` / `delegations`，共享资源由装配根管理生命周期。
33. 治理读取 `inspect` / `trace` 的每个返回条目（含祖先）必须按其同一真源快照的
    Scope、作者和类型路由逐项 READ 判权；请求 Scope 的授权不替代条目级授权。
    `get` 同样必须检查最终返回快照；请求 ID 的权限检查不替代 `as_of` 所选版本的
    READ 判权，即使最终 ID 未变化，也不得沿用第二次读取前的权限快照。
34. 空间成员及授权的授予上界必须消费可信角色。ROOT 不受普通成员上界限制；ADMIN
    不因此自动获得内容权，普通成员的自提禁止和授予上界仍须执行。
35. 定时演进的注册、每 tick 和恢复均由同一 PEP/PDP 判权。注册只持久化已认证的
    身份与环境事实，不保存原始凭据或进程内来源证明；后台受控上下文保留原认证到期
    时间，不续期，继续在线复核凭据和委托。恢复只能读取服务端私有注册表，不能从
    业务目标、candidate 或 payload 推导身份、角色及凭据复核能力。旧记录缺少完整
    安全快照时跳过恢复；损坏快照隔离，不得降为不复核的上下文。

### 依据 capability 做安全决策

7. `Authenticator.requires_loopback_binding()` 默认返回 `True`。只有实现显式声明可远程
   暴露，surface 才能绑定非 loopback 地址。
8. `requires_concurrency_guard()` 默认返回 `True`；轻量实现必须显式返回 `False` 才能跳过
   并发预算。
9. 持久化、原子写、密钥轮换、分布式限流等能力必须由类型或 capability 显式声明。禁止通过
   `target == "sqlite"`、类名后缀或配置路径推测安全保证。`WorkloadGuard.supports_distributed_budget()`
   是这条的一个实例：进程内实现返回 `False`，多副本部署据此判断实际并发是 N 倍。

### 资源保护

10. 绑定约束由 `BindingPolicy.check(hosts, *, requires_loopback)` 在实际 socket 绑定前执行，
   不能只存在于某个 CLI `main()`。`requires_loopback` 是 keyword-only，位置传参会让放宽
   在调用点看不出来。
11. 限流在 `authenticate` **之前**执行：认证本身就是要保护的资源。
12. 密码哈希、密钥派生与全量完整性验证等昂贵操作使用独立的全局并发预算。预算耗尽时快速
    拒绝（429），不得无界排队——排队只是把资源耗尽从 CPU/内存转移到线程和请求队列。

### 本机安装令牌（`local_token`，本机记忆服务 F17）

- `@AuthProducer.register("local_token")` 的 `LocalTokenAuthenticator` 面向单机安装：每个宿主安装
  一个主体、一份随机令牌（`token_urlsafe(32)`），只存 SHA-256 摘要（`install_tokens` SQLite 表），
  支持 `register`/`revoke`/`resolve`/`install_for_digest`。
- 主体规则：`org` 必填；`space` 与 `session` 必须为空（项目是每次调用的 target 维度，不是凭据
  的一部分）；`user` 或 `agent` 至少一个非空；`ROOT` 拒绝。规则由
  `validate_install_principal` 在登记时校验。
- 唯一例外是 `migrate jiuwenswarm`：它用 `allow_scope=True` 登记**迁移前已核实**的完整主体
  （含 space/session），否则旧任务 owner 指纹与原绑定无法匹配；该开关不经普通 `connect` 使用。
- 未登记、已撤销、摘要不匹配一律 `AuthenticationError`，不区分原因；认证失败不计入
  「服务不可用」熔断。
- 边界：同一系统账号可读 `installs/*/token`，因此令牌不防同账号冒充；它解决的是
  「记忆不属于某个 Agent 进程」与按安装归属写入，而不是多用户隔离。`/local/health` 无认证
  （只回显 nonce 与数据目录，供发现/探活），`/local/status` 需要令牌。
- 本机 `jiuwen-memory portal` 与宿主签发的 Operator 会话使用独立的 `portal-operator` 令牌，
  始终以同组织的 `USER` 身份登记，不取得组织级管理角色。宿主可为 Operator 会话绑定一个已连接
  安装；记忆页只在该本机会话内改用目标安装的现有令牌、主体和项目范围，扫描与接入仍按独立
  Operator 身份授权。该绑定不改变聊天 Agent、安装令牌、其他浏览器会话或目标安装的角色，
  不能跨组织，也不能提升为 `ADMIN` 或 `ROOT`。
- 本机 Operator 的历史导入必须绑定一个已连接目标安装。缓存的管理器不保存 Operator 身份；
  成员查询和配置读取使用本次 Operator 上下文，确认与后台任务保留本次任务对应的上下文。
  管理准入、预览、成员快照和出站清单使用 Operator 权限；共享能力开启时写入目标安装的组织和
  项目共享 `Scope(org, space, user="", agent="", session="")`，否则保留目标安装的个人导入范围。
  浏览器不能指定目标或写入身份，未绑定目标的普通 Operator 不开放导入。服务端从已连接目标
  安装重新加载有效令牌，实际写入和每次提交前的权限检查使用目标安装主体，管理属性不传入
  写入。来源由服务端按已授权根目录探测，无需来源安装已接入或拥有令牌；来源应用只作归因，
  不作为写入授权身份，也不由聊天或浏览器提交。每次写入前重新校验目标连接、凭据主体、
  目标项目、来源根、可读成员和持久化授权；撤权、断开或范围变化后停止后续提交。来源键互斥
  同一来源的导入和同步写入，目标安装同步锁覆盖断开及安装边界，共享空间写锁串行实际写入。
  Portal 任务和授权保存在独立私有目录；确认后的来源行写入 `data/local_sync.db`，按
  Portal 命名空间与 CLI 来源隔离，输出引用和未确认操作仍跨入口共享以防误删。
  Windows 上 `init_home` 为缺失的 `root` 和 `data` 创建当前用户私有目录，不修复已有目录。
  Windows Local 导入按实际访问核验任务库或共享账本及其父目录和存在的 SQLite 附属文件，
  正常缺失的附属文件不视为异常；拒绝重解析点。目录须归当前用户；数据库及附属文件
  Owner 可为当前用户或内置 Administrators，DACL 仅授予当前用户。查询不建库或表；
  确认完成数据库初始化和核验后才保存任务和授权。
  列表和选项保留来源；显式导入操作在存储异常时返回 `AgentImportStorageError`（403）。
  后台任务不能完成收尾时，修正存储问题并重启 Local 服务，由初始化恢复，不自动重跑。
- `${data_dir}/maintenance/*.secret` 与令牌文件受同一系统账号文件权限保护，同样不防同账号
  冒充。它是一次性本地管理授权，不是跨用户认证因子。服务只接受普通 0600 文件并在变更前
  原子领取；`ensure-membership` 的已有空间路径不授予 manager，缺失空间可登记首个 owner；
  `recover-admin` 是独立 break-glass 路径，可授予 manager 并写审计。
- 兼容：不在模板中配置 `authenticator.default: local_token` 的部署不加载该认证器，既有
  API Key / dev / trusted 认证不受影响。

### MCP 凭据载体

Local 桥的普通写入标志只用于区分请求形态。服务器须核对已认证的非委托安装令牌、
当前连接状态、主体、宿主及固定项目，再绑定分类来源。HTTP Portal 使用安装凭据认证
后的专有入口。授权同步只在来源读取和授权校验后绑定种类。业务载荷不能设置可信上下文。
普通第三方 Hook 对纯项目画像的自动注入还须限定当前作者，按完整 Scope 复核读取权限，
并排除凭据。共享空间的主动检索权限不变。

- stdio 从进程环境变量 `AGENT_MEMORY_API_KEY` 读取 API Key；空值仍交给 Authenticator
  决定，DEV 可用，API_KEY 模式拒绝。
- Streamable HTTP 逐请求读取 `Authorization: Bearer <key>`（兼容 `X-API-Key`）及 trusted
  gateway headers，并携带 socket peer；不得回退读取进程级 API Key。
- Streamable HTTP 的 peer 必须进入认证前 `RateLimiter` 与 `WorkloadGuard`；stdio 没有网络
  对端，不做地址限流。
- MCP surface 只构造 `Credentials`，不得直接构造 `AuthContext`；认证中间件把认证结果封装为
  `RequestSecurityContext` 并显式交给 PEP。

### 密码学

13. 密码学能力只能通过 `KeyProvider` 获取密钥，不能直接读取环境变量或配置文件中的根密钥。
14. 信封至少包含 magic、格式版本、algorithm id、**key id 与 key epoch**、nonce、ciphertext 与
    authentication tag。AAD 必须绑定规范化 Scope、存储用途、对象标识和格式版本。
15. 不提供隐式明文回退：要求加密的数据不是合法信封时拒绝读取；解密失败不得返回原始 bytes；
    是否允许未加密存储由上层显式选择不同的存储适配器表达，同一个加密适配器内部不存在
    `allow_plaintext` 降级开关。

### 装配

16. YAML 只选择已注册 target 并传递 params，不接受 Python import path 或任意类加载。
17. 任一安全顶层段存在多个具名实例时必须定义 `default`，否则拒绝启动。
18. 实现只依赖能力接口，不 import 其他实现目录；注册在装配前统一完成。
19. `SecurityRuntime` 只持有能力引用、执行启动期健康检查并暴露统一生命周期，不实现认证、
    授权或密码学算法。能力不健康必须在启动期拒绝，不能等第一个请求打进来才在 500 里暴露。
20. 运行期共享状态（密码学 provider、密钥 provider、并发预算、限流桶）通过**具名实例**
    显式共享，不靠模块级单例。具名缓存归属装配上下文，同上下文引用共享、跨上下文
    隔离；不得用全局 reset 打断存活实例。同一具名密码学实例若同时被加密存储与
    `SecurityRuntime` 引用，二者必须得到同一个对象。
21. `SecurityRuntime` 不为后续 PR 预留恒为 `None` 的**必填**能力占位字段——那会诱导消费方写
    `if runtime.authorizer:` 的 fail-open 分支。明确声明为可选装配位的字段
    （`cryptography_provider` / `audit_integrity_provider`）不在此列：消费方本就必须判空，
    未装配即该能力未启用。
22. 健康检查不泄露 key、token 或主体存在性。

## 增量公开能力与兼容

安全插件通过独立、可运行时查询的公开协议声明能力，不给既有 ABC 增加必填抽象方法。
能力在实例生命周期内稳定；使用者只依赖协议，不识别内置实现类或探测私有钩子。

| 能力 | 方法 | 契约 |
|---|---|---|
| GrantManagementCapability | create_grant / get_grant / revoke_if_grantor | 原子创建、真实记录读取及原子绑定撤权 |
| DelegationSourcesCapability | delegation_stores | 实际委托真源的稳定 tuple；组合策略去重并完整透传 |
| CredentialSourcesCapability | credential_sources | 稳定 tuple，元素为 credential_type、issuer、PrincipalKeyStore；同一 issuer 不得绑定不同 Store |
| SpaceFactsCapability | requires_space_facts | 稳定 bool；声明需要时 PEP 从真源读取空间事实 |
| EntryRoutingCapability | routing_fields_for_entry | 特定入口实际使用的稳定路由字段 tuple；外层路由不能因委托策略需要空间事实而被关闭 |
| SecurityDependenciesCapability | security_dependencies | 由本装配根拥有的依赖 tuple；借用资源不列入，禁止循环拓扑 |
| CloseableSecurityCapability | close | 幂等关闭自身资源，不级联关闭已交给装配根的共享依赖 |
| SecurityLifecycleCapability | security_resource_owner | 暴露生命周期根供装配阶段显式共享；不将嵌套生命周期根作为普通依赖级联关闭 |

### 原子授权管理

- create_grant 接收带服务端 ID 的 Grant；相同 ID/同记录重投幂等，不覆盖另一个记录，
  不复活已撤销 ID。抛异常必须保证此次创建未留下有效权限；不具备该保证的后端不得
  声明管理能力，需先提供事务或明确的恢复机制。不得用 best-effort 补偿撤销冒充原子提交。
  事务清理包括取消/中断等非正常退出；回滚后保留原异常语义，不将取消转换为成功。
- get_grant 返回含过期/撤销状态的独立快照，未知 ID 返回 None；PEP 先对真实 grantor
  执行 REVOKE_SHARE 判权，再由 revoke_if_grantor 原子比较并软撤销。目标变化报
  BackendError 要求重新读取/鉴权重试，未知或重复撤销幂等，不刷新撤销时间。
- 原 GrantStore.add 的全字段更新与撤销单调语义保留；管理创建不用 add/upsert 覆盖
  既有授权。Store 级幂等以 grant_id 为键，不等于新的网络 grant 请求自动去重。
- 未声明增量能力的旧 GrantStore 仍可服务只读 PDP；调用管理能力统一抛
  UnsupportedCapabilityError，不返回假成功。globals.require_grant_management 是
  服务端布尔约束，默认 false；显式 true 的部署必须在装配期验证完整管理能力。
  非 bool、矛盾的真源声明和多 Store 管理拓扑拒绝启动。
  部署要求必须保存到 PEP 装配边界，并在显式 Runtime/PDP 替换时复核最终生效对象，
  不能只校验被替换的默认实例。

### 生命周期所有权

装配根按公开依赖声明创建固定资源清单，不依赖解释器退出。同一图中共享对象按 identity
去重关闭；使用者先停，依赖后释放。原始 AuditLogger 无论是否启用完整性都须纳入
所有权图，完整性 provider 声明链 Store 和 KeyProvider 依赖，与审计及密码学引用去重。
SecurityRuntime 与其外层 MemoryRuntime 不重复拥有
同一授权图；未装配认证 Runtime 的 SDK 仍须拥有并关闭授权依赖。外部借用资源由其原
所有者关闭，不进入借用者的清单；多个 surface 共享同一 Runtime 而不是各建关闭根。
停止接收任务与任务全部结束必须分开记录。MemoryRuntime/ServerRuntime 的
`close(wait=False)` 封闭准入并安排单个后台收尾线程；`close(wait=True)` 等待同一次
清理尝试并报告异常，重复调用不重复执行。停止准入阶段的文件监听同步屏障仍可等待
已进入数据面的工作。摄入任务及状态持久化、调度器在飞任务收尾全部完成后，才释放
dreaming 锁、回收自有 loop，再关闭 shadow 与安全资源；未开始的调度任务按 S03 取消。
关闭根的 begin_close 只封闭装配拓扑；add_close_barrier 注册停止使用者的安全屏障，
屏障失败或中断必须保留依赖，不能仅记录日志后继续关闭。add_close_callback 是屏障
之后的通知，两者不可混用。共享根先执行所有使用者的屏障，再通知和释放资源。
共享关闭屏障不得等待可能正在获取资源根锁的后台收尾线程；封闭拓扑和状态查询使用
短状态锁，不受等待工作线程的资源清理锁阻塞，避免使用者发起非等待关闭形成死锁。
已确认安全的资源清理按步骤隔离故障、继续其余清单，错误向调用者传播；多个失败
汇总为异常组。资源所有者保留失败项重试机会，成功项不重复释放；Runtime 的重复
wait=True 只报告同一次清理结果。同步关闭不能依赖调用方 loop 恢复协程才能完成等待。
显式注入或替换 Runtime 时，通过 share_security_lifecycle 在装配阶段合并资源所有者，
不是按包装对象数量重复拥有底层 Store。根开始关闭后禁止再挂接；不同独立生命周期
若共享依赖，也须显式共享所有者或声明借用，不能依靠全局隐式缓存去重。
assemble 返回的 API 通过独立 CloseableSecurityCapability 委托关闭其拥有的
MemoryRuntime；不向冻结的 MemoryAPI ABC 增加抽象方法。已关闭的 SecurityRuntime
health 必须拒绝使用，新的配置辅助装配不复用缓存中的关闭句柄及其依赖。
装配根在解析依赖前观察本次新建对象，启动失败（含取消）先停止本次后台使用者，
再清理新建资源及其缓存，不关闭缓存命中的既有借用对象。插件自己的构造尚未成功
返回时，内部未发布资源仍由插件负责局部清理。
按 S07 显式绑定同装配纪元的生命周期根，关闭任一同纪元视图前先停止其共享后台
使用者；只失效该纪元缓存，旧根关闭不能清空较新纪元。健康故障直接报告，不盲目
重建或切换后端。屏障全部通过后，关闭通知与资源清理遇取消/中断仍处理其余安全清单，再传播中断；
失败项保留重试机会。

## 审计完整性公共契约

| 契约 | 方法或字段 | 语义 |
|---|---|---|
| AuditIntegrityProvider | capabilities / chain_store / record_chained / verify / active_key_ref / health / is_test_only | 可选完整性提供者；chain_store 返回实际真源供装配同一性校验 |
| ChainedAuditStore | read_head / append(record, expected_head) / read_stable_snapshot(after_sequence) / scan(after_sequence, limit, *, through_sequence) / health | 原子链式追加与稳定快照扫描 |
| ChainStoreCapability | persistent / atomic_append / stable_head_snapshot / key_epoch / external_anchor / streaming_scan | 六项布尔能力声明，不按 target 推断 |
| Proof | format_version / sequence / previous_digest / digest / key_id / key_epoch | 独立于 AuditEvent.detail 的不可变证明 |
| AuditIntegrityStatus | unsupported / clean / tampered / incomplete / rollback_suspected | 只有 clean 表示验证完成且未发现损坏 |
| AnchorStatus / AnchorState | 空串 / ok / lagging / conflict / unavailable | checked=false 对应空状态，checked=true 必须有非空状态 |
| AuditAnchor | anchor_head / read_anchored / health | 外部可信锚点协议，未提供内置产品实现 |
| KeyProvider MAC capability | supports_mac / mac / verify_mac | 不支持则拒绝；purpose 隔离用途，审计固定 audit-integrity:hmac:v1 |

AuditIntegrityError 单根于 AgentMemoryError，派生 AuditMigrationRequiredError、
ChainConflictError、AuditSchemaError 和 KeyCapabilityError。AuditLogger ABC 不增加
默认返回空结果的完整性方法；未装配能力诚实返回 unsupported。ProtectedAuditLogger
构造时要求 provider.chain_store() 与原始 logger 是同一对象；record 委派完整性 provider，
错误原样传播，query 透传。wrapper 不单独级联关闭共享资源。

受保护审计在计算 proof 前规范化和过滤 detail。敏感键按完整键名的小写子串匹配，
仅精确的小写 `credential_id`、`key_fp`、`content_id`、`token_count` 作为非秘密
标识或计数保留；调用方须保证这些字段承载相应元数据，不能填入秘密材料或正文。
不按后缀、前缀、大小写变体放行未知扩展；KDF 输出及其他派生材料仍须遮蔽。
允许字段同样受键数、键长、值长上限及字符串规范化约束，过滤不修改原始事件。

增量验证固定稳定窗口：N=0 从 genesis（64 个零）开始；N>0 在同一快照读取并验证第
N 条 checkpoint，计入 checked_count。每页固定 through_sequence 为该快照链头，
并发追加留到下次。缺页、序号缺口、截断或无法到达快照链头均为 incomplete。
high_water_mark 是连续成功验证到的最高序号；truncated 仅表示错误样本被截短。

verify_audit 的参数、授权、专用 guard、尝试审计及资源上限见 S02；返回体固定为：

```json
{
  "op": "verify_audit", "status": "clean", "checked_count": 5,
  "error_count": 0, "truncated": false, "high_water_mark": 5,
  "key_epoch_range": [1, 2],
  "anchor": {"checked": false, "status": "", "detail": ""},
  "samples": [], "detail": ""
}
```

samples 的每项为上述 Proof 字段；返回体不含事件正文、密钥、凭据或 ok 字段。
缺外部可信锚点无法识别整库回退到合法前缀；本地密钥轮换状态不跨重启持久化。

## 受信宿主恢复已签发的普通用户密钥

`InMemoryKeyStore.restore_user_key(actor, api_key)` 仅供受信宿主在启动时恢复已核对的本地用户凭据。它校验单一组织内的用户身份和密钥格式，复用签发时的 Argon2id 注册路径，固定角色为 USER。重复指纹（含已撤销记录）、角色冲突、agent 身份或包含资源维度的身份均拒绝。该方法不对远程调用开放，不修改 `PrincipalKeyStore` 抽象契约。

## 企业版 HTTP 记忆

受隔离的企业版入口使用 `trusted` 和部署级 `gateway_key`。先校验 Bearer 凭据，再登记用户。
密钥只验证上游服务，轮换不改变数据归属。缺少密钥时拒绝启动，缺少或错误的请求凭据返回 401。
上游只允许受信 AgentServer，须在网络层限制入站来源。以身份头中的组织和用户
注册普通 USER，Bot 绑定至 actor.space。调用者不能指定角色，请求体不能决定认证身份。
普通请求继续执行 Scope 授权。缺少有效身份或主体跨组织、空间、用户时拒绝访问。

集体维度键不含 user，项目和团队标识采用 URL 转义后的用户 ID 加冒号作为归属前缀。
仅受信企业版入口可为本用户维护当前空间的普通 Agent 成员，禁止指定其他操作人、
创建管理员或跨维度批量退组。通用 HTTP 的集体凭据要求保持不变。

## Trusted 主体公开初始化

受信宿主在开始接收请求前，可通过唯一 Access 公共面调用：

```python
from jiuwen_memory.api import Scope, register_trusted_principal

register_trusted_principal(
    runtime.security_runtime.authenticator,
    Scope(org="demo", user="alice"),
    role="user",
)
```

- `register_trusted_principal(authenticator, actor, *, role="user") -> None` 初始化该
  认证器**实际使用**的主体注册表，不替换认证器、不另建 Store、不生成主体 API Key。
- 仅限服务端受信部署代码。该函数不承担管理调用者认证，不属于 MemoryAPI，
  不新增 HTTP、CLI 或 MCP 管理路由；宿主不得直接暴露为匿名注册入口。
- actor 需为字符串字段组成的规范 Scope：org 非空，user/agent 恰一非空，
  space/session 为空；不接受字段首尾空白。角色只允许 `user/admin`，ROOT 拒绝。
- `PrincipalRegistrationCapability.register_principal(actor, Role)` 是可选增量能力，
  不增加 Authenticator/PrincipalKeyStore 既有 ABC 的抽象方法。内置 Trusted 认证器
  委派到其同源 Store；第三方认证器或 Store 未声明能力时抛 UnsupportedCapabilityError，
  原有已预置主体的第三方 Store 仍可进行认证。
- 注册必须原子提交。同主体同角色幂等，不同角色与任何既有有效登记/Key 冲突时
  拒绝，失败不留下角色。并发签发和登记不得产生互相矛盾的角色。
- 显式登记的主体独立于 API Key：撤销该主体最后一把 API Key，不删除它的显式登记。
  仅由 Key 签发形成的旧主体仍在最后一把 Key 撤销后失去角色。初始化入口不提供
  角色覆盖、动态主体停用或持久化；内置 memory 的全部状态随进程结束丢失。
- 网关验证仍要求专用 gateway_key 与组织/主体身份头，未知主体拒绝，角色不从头部取。
  主体注册不授予 Grant、Delegation 或跨范围访问权；业务权限仍由实际 Authorizer 判定。

## 注册与配置

每个能力目录的顶层 `.py` 定义抽象接口和 Producer，`*_impl/` 中的实现通过
`@Producer.register("target")` 注册，`common.bootstrap.register_plugins()` 在配置解析前统一触发。

实现模块必须在配置解析前由 `common.bootstrap.register_plugins()` 或应用自己的注册入口
import，注册装饰器才会生效。当前核心不自动发现任意外部 Python 包；外部插件应由宿主应用
在 `Server.build` / `assemble` / `assemble_runtime` / `assemble_server_runtime` 前显式加载。

顶层段名：`security`、`authenticator`、`key_store`、`authorizer`、`grant_store`、
`delegation_store`、`rate_limiter`、`workload_guard`、`binding_policy`、`cryptography`、
`key_provider`、`audit_integrity`、`privacy`、`human_authenticator`。

跨顶层段共用的 secret 参数名登记在 `common/security/types.py` 的
`SECRET_PARAM_KEYS`（当前：`root_api_key` / `gateway_key` / `key_hex` / `key_b64` /
`shared_secret` / `experience_author_key` / `author_key`）。其中 `author_key`（mem2.0，
经验作者摘要的 HMAC 部署密钥，经验算子 params 使用）要求部署后固定不换、不随
加密密钥轮换——跨用户复现计数与来源轨迹定位都以「同一作者的摘要不变」为前提；
经 `${VAR}` 从环境变量注入，未配置时经验 profile 装配失败。

```yaml
security:
  default:
    target: standard
    params:
      authenticator: default          # 必填，无默认实现
      authorizer: default              # 省略时解析 default；与 MemoryAPI PEP 使用同一实例
      rate_limiter: default
      workload_guard: shared_budget   # 具名引用 = 跨 surface 共享同一份预算
      binding_policy: loopback        # 省略时使用 loopback，按认证器能力校验绑定地址
      cryptography: default           # 可选；不配则 SecurityRuntime 不持有密码学能力
      audit_integrity: default        # 可选；不配则普通审计（无链式证明）
authenticator:
  default:
    target: api_key
    params:
      key_store: default
      root_api_key: ${ROOT_API_KEY}
key_store:
  default:
    target: memory
authorizer:
  default:
    target: standard
    params:
      grant_store: default
      delegation_store: default
grant_store:
  default:
    target: sqlite
delegation_store:
  default:
    target: sqlite
rate_limiter:
  default:
    target: token_bucket
    params:
      capacity: 30
      refill_per_sec: 10
workload_guard:
  shared_budget:
    target: semaphore
    params:
      max_concurrent: 4
cryptography:
  default:
    target: local
    params:
      key_provider: default
key_provider:
  default:
    target: local
    params:
      key_env: AGENT_MEMORY_ENCRYPTION_ROOT_KEY
      key_file: ~/.agent-memory/security/master.key
      key_epoch: 1
```

`security.params.authenticator` 无默认：给认证一个默认会让「忘了配认证」静默变成某种可用
配置。其余能力的默认取保守侧，且默认值本身由 capability 决定而非 target 名——认证声明
`requires_loopback_binding()` 时限流默认 `unlimited`（无远端攻击面），否则默认 `token_bucket`。

未配置 `security` 段时，通用 `Server.build()` 与 HTTP/CLI 的 `required` 模式都不隐式创建
认证器：Runtime 为 `None`，业务请求 fail-closed。只有 composition root **显式选择**本地
DEV 时，才用配置适配器补齐完整 SecurityRuntime；MCP（含 stdio）同样默认 required，
须显式 JIUWEN_MEMORY_MCP_AUTH_MODE=dev 才启用该适配器。未配置认证时均失闭。

### DEV 默认隔离与显式提权

公共 Core 装配入口是 `api.assemble()` / `api.assemble_runtime()`；Server 使用
`api.assemble_server_runtime()` 获取已调和认证、授权、审计和生命周期的公开句柄。
MemoryRuntime 的上游文档生命周期与 ServerRuntime 增量契约见 S02；`build_kernel` 不再公开。
默认授权经 StandardAuthorizer 及其具名 Grant/Delegation 真源，不调用旧 PermissionManager。
未配置认证时不得从资源 Scope 推导身份，也不得因 DEV 配置缺失而全放行。

HTTP/CLI/MCP 的显式 DEV 入口调用 `with_local_dev_security()`，仅在用户没有
声明 `security` 时向配置副本补齐完整 DEV Runtime；不修改原始 `config.settings`，也不注入
`permission.default=allow_all`。固定身份忽略凭据但默认角色为 USER，自身范围可访问，
未另获授权时跨 org/user 返回 403；忽略凭据不是忽略授权。需要本地超级管理员时，在
显式 security 配置引用的 dev 认证器中设置 `params.role: root`（也可显式选 user/admin）。
非法角色（包括显式 null）必须在装配期拒绝，不得回退 ROOT。固定 `role` 与 `identities`
互斥；映射仍由各条身份的 role 决定，缺失/未知 selector 返回 401，不回落固定身份。
该默认值变更替代先前固定 DEV 跨组织业务连续性约定；相关管理脚本需显式选择 ROOT。
默认 USER 同时被管理面角色闸门拒绝：`create_space` 的 MANAGE_SPACE 允许本组织 ADMIN，
跨组织需 ROOT；`audit` 的 READ_AUDIT 虽最低 ADMIN，但目标是系统根 Scope，实际需 ROOT。
`verify_audit` 的 VERIFY_AUDIT 与 `admin_get/set/all` 的 ADMINISTER_SYSTEM 同样需 ROOT。
MANAGE_PRINCIPAL/MANAGE_POLICY 是最低 ADMIN 的组织级动作契约，当前不新增对应网络入口；
不得将空间成员/策略操作误归入这两个动作。空间治理仍按既有入口两轴、归属/有效成员和
授予上界判定，合法 USER 治理权不因默认角色改变而消失，ADMIN 也不自动取得空间治理权。
迁移只能显式配置认证器角色或合法空间治理事实，不新增请求参数提权或回退 allow_all。
API Key / Trusted 与既有角色闸门不变；所有 DEV 仍受 loopback 绑定约束。

### 兼容周期

- 上一版公开导入 `SecurityProvider` / `SecurityProducer` / `SecurityContext` / `KeySource`
  保留一个发布周期；前三者适配到 `Cryptography*` / `CryptoContext`，`KeySource` 仅保留旧
  抽象导入，不进入新装配链。
- 上一版 `security.<name>.target=local` 与加密 KV 的 `params.security` 在配置解析期自动迁移为
  `cryptography` / `key_provider` 与 `params.cryptography`，并发出 `DeprecationWarning`；同段
  已有的 `SecurityRuntime` 实例会原样保留，无法无损迁移的参数一律拒绝。
- 旧 `allow_plaintext` 不迁移为可用开关；加密存储仍严格 fail-closed。

## 当前扩展边界

- `Authenticator`、`PrincipalKeyStore`、`Authorizer`、`GrantStore`、`DelegationStore`、
  `RateLimiter`、`WorkloadGuard`、`BindingPolicy`、`CryptographyProvider`、`KeyProvider` 均可
  通过 Producer 注册扩展。
- `KeyProvider` 是独立 Producer：换 KMS / Vault 不必改加密实现。
- Server 按 capability 决策绑定和并发保护，不按封闭枚举分支。
- 认证根装配消费一个最终实例；需要多认证串联时，应注册组合 target，由该 target 通过
  `Producer.dep()` 引用多个具名实例，而不是让 YAML 隐式并行执行。
- `EncryptedKVStore` 只负责 KV 存储边界接线，密码学实现归
  `common/security/cryptography`。PR1-1 增加 EncryptedFSStore 与全后端静态加密装配开关，
  复用原有 provider/密钥协议；索引采用部署卷/后端保护，不改密文检索协议。详见 S06/S08
  与 [F04](../features/common/F04-security-interfaces-and-encryption.md)。公共 manager 解析必须验证插件的
  完整保护清单，装饰器依赖公开声明并经 Producer 选择；持久化位置由插件配置检查器声明，
  未知能力失败关闭。资产上传/下载链路仍另行接线。
- 内置 `LocalKeyProvider` 支持多代轮换：`rotate()` 生成新随机根密钥并推进 epoch，旧 epoch
  根密钥保留在进程内字典供 `unwrap` 解开历史信封（写出一律 v2 信封，v1 只读兼容）。新根
  密钥**不持久化**--进程重启回到配置声明的初始密钥，轮换后写入的信封在重启后不可读；
  需要跨重启保留轮换状态应换 KMS/Vault，由其管理历史 epoch 验证材料。

### 上游 HTTP 多身份兼容与 PR2 迁移

HTTP 显式 DEV 可从 http.dev_identities 读取服务端身份映射，或由已配置的安全 Runtime
提供身份；配置中的 ADMIN 必须具名（如 org=local,user=ops）。缺失/未知 selector 返回 401。
映射模式不自动注入 allow_all。当前空间、成员、读写隔离均经 MemoryAPI/Authorizer；
具名 ADMIN/ROOT 的组织权限与 agent 代表 user 的受控委托使用同一链路，内容轴、治理轴、
作者标记和路由/检索过滤共同接受验证。旧 PermissionManager 仅为历史兼容类，不参与生产判定。
PR1 阶段曾暂用旧权限链，那是迁移历史而非当前要求；不得恢复双 PDP。


## 本地媒体源访问边界

对目标 Scope 的 WRITE 授权不授予服务进程任意文件的读取权。内置视频文件读取还必须
通过服务端配置的完整 Scope/导入目录绑定，缺配置或跨目录均拒绝；同步、异步、批量
和后台摄入共享最终文件读取边界。仅返回摘要或仅限制写入 Scope 不能替代源准入。

真实路径归属检查后，必须安全打开源文件并从该句柄生成任务私有副本；后续处理不得
按调用方原路径重新打开。POSIX 从已核对装配时设备号/inode 的配置根目录描述符开始，
以 dir_fd 逐段拒绝符号链接替换；Windows 固定祖先句柄并拒绝 reparse point。硬链接
原始来源不在路径准入的识别范围，部署方须限制导入根及父目录的写入和链接权限。
此策略由可信部署配置控制，不改变认证、授权动作矩阵或 RequestSecurityContext。
匹配对象是最终落点 Scope，启用归属判定时应按 org/space 绑定，其余维为空。

视频输入仅接受绝对本地路径及绝对 file URI。语法非法（含相对路径、NUL、非法 URI）
报 ValidationError（HTTP 400）。缺少匹配绑定、目录外路径、源文件不存在/无法安全打开
及非普通文件统一报不含源路径的 PermissionDeniedError（HTTP 403）；这里有意将旧版
源文件不存在的 400 收紧为 403，不提供服务器文件存在性探测。临时目录创建或副本写入
失败报 BackendError（HTTP 503），不误报源越界；同一任务每次暂存使用独立子目录，
相同文件名可重复处理，原有副本不被覆盖。

## 隐私保护与用户访问控制

术语统一：面向真实用户访问敏感记忆的认证、授权与内容交付称为**用户访问控制**；
面向 Agent 获取、处理和使用敏感记忆的控制称为**使用控制**。人类查看与 Agent 读取分别授权，
Agent 的普通调用继续返回脱敏内容。现有代码标识 HumanView、
begin_human_view/finish_human_view 与 HTTP 路径保持兼容，不作为能力的展示名称。

### 分级与普通处理不变量

默认 S1 公开 `allow`、S2 个人隐私 `redact`、S3 凭据 `redact`，以显式 `rank` 比较。
`allow` 是完整直接写入豁免，原文可进入普通索引和响应；以下持久化及披露约束适用
于 `redact` 片段。可信规约、分类、抽取、摘要和去重可使用本次输入原文；处理运行环境、
LLM/Embedder 出站及日志不在本能力的原文隔离保证内。`reveal` 缺省为 `true`，持久化
片段还原要求正常资源授权和有效快照，人类查看还要求本次人的证明，Agent 读取另需宿主授权。

1. 原入口负责机机认证及唯一 PEP/PDP；摄入校验并保留分级，可信处理使用原文，不提前替换。
2. MemoryUnit 在生成持久化索引前统一保护；直接 KV 原始消息和真源写入也保护副本。
   存储向量从脱敏内容生成，原文临时向量不得混入。分级不因占位符或摘要消失而下降。
3. 持久化及普通召回使用占位符，未知、过期、损坏或无来源引用失闭；客户端不得自述保护完成、
   等级或修订号。privacy_level、privacy_revision、privacy_message_revision、
   privacy_rule_ids、privacy_categories 均为内核字段，客户端不可赋值。
4. 构建和通过候选目标校验的同组织路由可认证引用、搬运密文，不解密敏感片段。
5. 查询、召回、重排、普通 SDK/MCP 返回及默认 Agent 上下文保持脱敏；人的认证不修改
   RetrievalQuery、DisclosureLevel 或普通访问权限，不写回原文。
6. 原始消息和正式记忆分别拥有引用；显式硬删和回滚撤销关联。分级自动硬删、云同步、
   分享和 LLM 分类只保留配置，不能宣称已经执行。

受保护文档通过 `PrivacyProtection.write_batch` 准备一批块的私有状态，再执行一次文档
提交。内置正则提供方逐块准备状态，不限制每批块数，片段存储容量约束照常生效。
仅实现单条写入的自定义提供方可沿用默认兼容实现，每批最多 64 块。
用于还原的保护修订在受保护提交中生成。文档模式同时保护视频派生文字、经验、技能和
Dreaming 整文档正文。watchdog 在现有文件监听范围内先重新脱敏再同步到 shadow。

### Agent 按等级读取原文

`assemble_server_runtime(agent_read_policy=...)` 接收宿主回调，输入认证上下文和目标
Scope，返回授权等级集合。缺省拒绝，权限不能来自模型参数或聊天文字。仅在普通读取
判权、版本核验与等级校验成功后调用 `PrivacyProtection.render_agent`。仅允许请求
`S2`、`S3` 的非空子集，逐片段核对 `reveal`，其余片段保留占位符。审计只记录操作、
主体、目标范围、修订、等级和结果。普通检索、人的证明及权限委托均不隐式授予原文。
装配 `claim_credential` 后，分级读取始终排除受保护凭据及同段配对邮箱。受保护的
占位符写入加密清单 `credentials`，摘要、画像、技能、记录更新及授权迁移按实际继承的
占位符传递限制。无需枚举凭据记录或重新读取已删除的来源。旧清单缺少该字段且含 S3 时，
无法证明哪一项是配对账号，该旧清单中的片段保守隐藏。旧版标为来源未确认的片段仍保留
限制。新写入的无关内容按自身授权处理。限制标记不证明引用归属，不能用来申请还原其他记录。
目标记忆的修订、摘要和片段完整性检查不变。
受保护读取器对技能和摘要分别绑定用途、文件修订和隐私修订，在实际外发前复查。
接口见 [S02](S02-memory-api.md)，没有新增面向模型的工具、HTTP 或 MCP 原文入口。

### 检测、分级与业务决策

处理按规则目录 → 全量命中 → PrivacyMark → 等级/写入决策 → 可还原替换分层。
检测返回位置、规则标识、类别与映射等级，不携带原值；分类与替换共享检测和
逐命中校验。以显式 rank 取最高等级，保持同 Scope 来源继承。用户与内置规则组合
不按用户规则先返回，不将检测失败或超时回退为公开等级。类别映射和配置兼容见 S08。

privacy_rule_ids / privacy_categories 分别保存服务端生成、最多 64 个标识的诊断摘要，
不代表完整命中全集，不参与正文指纹，不替代资源授权或修订校验。依据只含配置标识，
不记录命中原值、关键词、正则正文和自由理由；审计仍使用现有 AuditLogger。
未映射等级的 injection 只生成依据；检测不承诺解决可信处理阶段的提示注入。

### 隐私能力契约

`PrivacyProducer` 使用 `privacy` 命名空间。能力由同次装配共享，方法职责如下；这不是
面向普通调用方的解密 API。

| 方法 | 契约 |
|---|---|
| `preview(text, *, label="") -> str` | 保护路由/查询文本，不保留原值 |
| `preview_echo(value, *, label="") -> Any` | 保护输入回显，包含嵌套元数据及非法占位符尝试 |
| `ingress(payload) -> RawPayload` | 校验支持的输入和保留源分级，返回原文副本；不替换、不暂存密文 |
| `split_input(text, limit) -> list[str]` | 原文切分不截断已识别的敏感跨度；单个跨度超过正数上限时拒绝 |
| `prepare(unit) -> None` | 落盘边界保护正文、摘要、标签、实体、业务元数据及事实文本，校验引用来源；不发布清单 |
| `inherit_classification(unit, sources) -> None` | 继承同 Scope 来源的最高已知分级 |
| `persist(unit, *, channel="memory") -> None` | 提交密文及认证清单；通道仅 `memory / message` |
| `write(unit, commit, read, *, channel="memory") -> None` | 保护并提交真源；`commit(protected_unit)` 写入，异常时 `read()` 返回当前单元或 `None`，按实际存续版本恢复关联 |
| `refresh_revision(unit) -> None` | 将内容指纹匹配的已提交清单修订号同步到调用方对象，不新建或替换清单 |
| `relocate(unit, target) -> None` | 原候选授权校验后搬运同组织密文引用，保留来源绑定 |
| `discard(scope, unit_ids, *, channel="memory", commit=None) -> None` | 可选 `commit()` 先删除真源，成功后撤销引用并清理无引用片段；与写入共享实例内互斥边界 |
| `discard_scope(scope) -> None` | 清理匹配完整或前缀 Scope 的私有状态 |
| `validate_existing(unit, *, channel="memory") -> None` | 发布 Runtime 前拒绝无保护标记或需按新规则迁移的旧内容 |
| `staging_scope(*, retain_on_success=False)` | 管理本操作新暂存密文的上下文，不传递身份/授权 |
| `render(unit) -> str` | 仅由受控用户访问控制边界在证明及资源检查后调用，返回当前正文 |
| `stage_disclosure(unit) -> str` | 暂存服务端已授权的脱敏快照，返回仅服务端持有的操作句柄 |
| `cancel_disclosure(operation)` | 清理待查看快照，不解密片段 |
| `render_disclosure(operation, current) -> HumanViewContent` | 人的证明及资源检查通过后消费快照，核对当前 Scope/ID/revision/内容指纹并组装首次快照 |
| `bind_audit(audit)` / `health()` | 绑定最终共享审计器及检查依赖 |

正则匹配共享单次保护调用的时间预算，超时失闭。完整写入/构建结束、失败或取消后释放
本操作的新暂存项，迟到回调不得重新暂存；显式 prepare 的输出可在 TTL/容量限制内
保留至后续持久化，普通摄入不创建片段密文。清理暂存不删除已提交的关联。
隐私策略层经 PrivacyStore 读写，不直接调用密码学或数据库；受保护的 Store 负责加解密。
私有 Store 可适配独立 KVStore；持久化后端替换不改变脱敏时机、人的证明、正常资源
PEP 或 Engine 返回链路。私有状态原子条件写与失败恢复仍须满足 S06，不能因更换
后端而把敏感片段注册到普通管理面端口或直接向 agent 还原。
reference/清单检索不解密片段，get_fragment 必须位于二次认证、正常 READ、状态及版本
复查之后；透明解密不是披露授权。引用、指纹与加密上下文见
[S06](S06-storage.md#敏感片段与脱敏真源)，切分约束见 S01/S05，配置见 S08。

索引包装层复检投影，不提前覆盖或回收真源关联。KV 边界在委托写入前保留旧清单的
密文恢复引用；冲突及其他委托异常均回读真源，保留实际存续快照。真源已写、索引后续
失败时保留新快照。回读也失败时持久保留候选版本和引用，后续成功写入或硬删再清理；
这些恢复记录不作为普通历史记忆开放，用户访问仍须从当前真源取得匹配的版本。
删除必须在真源删除成功后回收；仅移除检索投影不得撤销私有状态。各后端不提供全局事务。

个人 Markdown 的受控 `add` 与 `edit_md_file` 复用上述策略、清单和加密片段。
完整受影响块在第一次发布前完成保护。编辑只从已提交快照继承引用，并为新单位
建立独立清单和 revision。首次文件发布及其失败补偿均只写已保护的内容。受保护模式
不导入外部改动，用户访问仍以引擎查得的当前 shadow 条目与版本为准。

### 独立人机认证与 Runtime 能力

`HumanAuthenticatorProducer` 使用 `human_authenticator` 命名空间，不扩展机机
Authenticator 或 Credentials。认证器提供下列契约：

| 方法 / 属性 | 契约 |
|---|---|
| `origin: str` | 用户访问请求必须验证的精确浏览器 origin |
| `begin(binding, *, invite="") -> dict` | 创建绑定到具体浏览器操作的短时一次性挑战 |
| `finish(challenge_id, binding, credential) -> (AuthContext, str)` | 先消费挑战再验证，返回登记的用户及服务端确定的 `enroll / view` 操作 |
| `health()` | 检查认证状态依赖 |

WebAuthn 实现验证 RP ID、精确 origin、签名、user verification 及计数器，登记要求
可发现 Passkey。可信部署邀请绑定固定 USER；邀请、公钥及实际断言共同确定用户身份，
不从机器 key、客户端 `acting_user` 或目标 Scope 推导。成功产生本操作使用的短时 USER
上下文，不向浏览器或机器发放可复用解密权限。ROOT/ADMIN 不替代人的证明。

`HumanViewRuntime.human_view` 是可选增量 capability。其 `HumanView` 提供 `origin`、
`admission(peer)`、`begin(payload, browser, *, security=None, primary_auth=None)` 和
`finish(payload, browser, *, peer="")`。begin/finish 必须分别转发到 MemoryAPI 的
`begin_human_view` / `finish_human_view`，不得在接入层直接调用披露协调器或 Engine。
访问 begin 传入延迟执行的可信 `primary_auth` 上下文工厂，由 API 内部执行常规认证；
进程内调用可改传可信 security，两者互斥。认证工厂不是可序列化的请求字段；
登记仍由独立邀请与人的证明建立身份，不要求机器凭据。
传输先进入独立预算，再读请求体；`browser` 是服务端产生的浏览器绑定标识，`peer` 来自
真实传输对端。MemoryAPI 的两个用户访问控制入口为可选非抽象方法，未装配时默认拒绝；
普通业务方法与原安全 ABC 签名不变，普通 SDK/MCP 不接收人机证明。

### 用户访问控制 HTTP 接口

| 路径 | 用途 |
|---|---|
| `GET /security/privacy` | 最小查看页，设置浏览器绑定 cookie |
| `GET /security/privacy/viewer.js` | 同源脚本 |
| `POST /security/privacy/begin` | 查看时先常规认证和 get PEP 查询，暂存脱敏快照并创建挑战；登记使用邀请 |
| `POST /security/privacy/finish` | 提交登记证明或查看断言 |

POST 使用 JSON 对象，正文为 1～65536 字节。Host 须与固定 origin 的 netloc 精确一致，
POST Origin 须与完整 origin 一致；浏览器 cookie 为 HttpOnly/SameSite=Strict，HTTPS 下
带 Secure。响应设置 CSP、no-store、Referrer-Policy 和 nosniff，不允许嵌入第三方页面。
localhost 之外使用固定 HTTPS origin，服务端不依赖交互桌面或 Windows Hello。

| 字段 | `begin` | `finish` |
|---|---|---|
| `scope` | 查看必填的完整目标 Scope；登记可为空 | 与本次挑战完全相同 |
| `unit_id` | 查看必填 | 与本次挑战完全相同 |
| `revision` | 查看可选；传入时须匹配实际查询版本，服务端始终绑定实际版本 | 使用 begin 返回的 target.revision |
| `invite` | 登记时携带经独立渠道取得的字符串登记码；查看可省略或传空字符串；非字符串返回 403 | 不作为身份或操作声明 |
| `challenge_id` | 不传 | 服务端返回的挑战 ID |
| `credential` | 不传 | 浏览器 WebAuthn credential 的 JSON 序列化结果，二进制字段为 base64url |

begin 返回 `challenge_id`、`operation`（`enroll / view`）和 `publicKey`；查看额外返回
服务端查询得到的 `target: {scope, unit_id, revision}`。finish 将该对象中的三个字段
展开到请求顶层，与 challenge_id/credential 并列；不接受嵌套的 target 代替这些字段。
访问 begin 在 MemoryAPI 内进入既有 HTTP 常规认证上下文，再执行 get PEP；
请求身份不从目标 Scope 推导，认证审计与资源预算保留原语义。
登记成功返回
`{"enrolled": true}`；查看成功返回 `{"unit_id": "...", "content": "当前完整正文"}`。
绑定字段改变必须重新 begin，不能复用旧证明。链接或 URL fragment 只可用于预填非明文
目标，不构成授权，不签发通用解密 token，也不提供原文轮询结果。

首次查询后，PrivacyProtection 暂存序列化脱敏快照，HumanDisclosure 将服务端操作句柄与
挑战、浏览器、目标、版本及服务端取得的初次请求身份绑定。暂存与认证挑战有界且一次消费；
当前实现最多 256 个快照、合计 8 MiB、最长 300 秒，查看操作还受挑战 timeout 约束。
等待人的操作不占用 Engine 请求线程；快照只在当前 Runtime 进程内，begin/finish 必须
路由到同一实例，重启或切换实例须重新 begin，不持久化明文结果。

Passkey 挑战独立持久化到 credential_path 状态库；登记不依赖查看快照，未过期、
未消费的登记挑战在复用同一状态库及绑定配置后可跨重启完成。查看流程重启后仍因
缺少进程内快照/待访问关联而拒绝还原，不将挑战持久化等同于查看操作可恢复。

MemoryAPI.finish_human_view 内委派协调器取得并消费本次待查看操作，再消费和验证挑战；
失败/过期也不可重放，跨连接竞争
至多一次成功。证明通过后使用已登记 USER 和真实传输对端调用现有 `API.get`，重新检查
实际返回资源的权限，要求 `LifecycleState.ACTIVE` 且修订号匹配。这次读取用于检查当前
状态，不替换首次组装底稿。记录检查通过的审计后，回到 API 调用安全 capability
`HumanViewRenderer.render_human_view(privacy, operation, current)`，由 Engine 在线程中
委托 `render_disclosure` 消费首次快照，核对内容指纹后解密拼装。Engine 只返回独立的
`HumanViewContent(unit_id, content)`，由 API 返回终端；其正文不进入 repr，也不回写
MemoryUnit 或普通查询。API 的还原回调只允许在本次 finish 上下文中执行。
PrivacyProtection 不处理浏览器证明或自行调用 Authorizer；调用方必须先完成证明和 PEP，
操作句柄不发给浏览器，普通 MemoryAPI 查询、SDK/MCP 工具不暴露上述还原能力。缺失或
无法认证的清单、状态/版本失效、撤权及审计失败均不能释放原文。`reveal=false` 的片段
继续保留占位符，返回的是当前记忆正文，不重建摘要丢弃的原句。

| HTTP 状态 | 条件 |
|---|---|
| 403 | 来源/浏览器绑定、证明、资源授权或快照检查失败；不回显正文或断言 |
| 404 | 未装配用户访问控制能力或未知路径 |
| 413 / 415 | 数字正文长度超限 / 不是 JSON Content-Type |
| 429 | 用户访问控制入口预算耗尽 |
| 503 | 未预期的服务或依赖异常 |

### 审计与信任边界

复用最终 AuditLogger，启用审计完整性时经过同一保护链。当前事件如下：

| action | 语义 |
|---|---|
| `privacy_protection` | 新保护清单提交；detail 仅含等级、片段数和通道 |
| `human_challenge` / `human_authentication` | 挑战创建成功 / 创建过程认证拒绝 |
| `human_verification` | 验证证明前的尝试审计 |
| `human_enrollment` | 登记成功 |
| `human_disclosure` | 释放前检查通过或处理拒绝；allow 不表示客户端已经收到明文 |

审计不记录正文、片段值、登记码、完整断言或密钥。内容只进入本次用户访问响应与页面展示，
不写回本体、索引、普通轨迹或共享缓存。相同进程中能够访问密钥/私有对象的恶意插件、
宿主权限主体和可以读取人的浏览器的 Agent 不在此服务边界保证内；密钥可在加密阶段
已加载，不能把认证后解密解释为认证前服务端绝无解密能力。真实设备与浏览器组合需要
部署验收，自动测试不构成硬件或生物认证承诺。取舍与遗留统一见 F04。

## 记忆投毒检测护栏

记忆投毒指通过用户消息、工具结果或外部数据源注入持久化指令，使 agent 在后续会话中
执行越权、外传或破坏性动作。本能力是构建层落盘前的第二道持久化前护栏（隐私脱敏之后）。
设计决策与取舍见 [F04 §12](../features/common/F04-security-interfaces-and-encryption.md#12-记忆投毒检测护栏memory_guard)。

### 配置

顶层段名 `memory_guard`；`memory_guard_enabled` 缺省时按是否配置 specs 推断。
未配置 `memory_guard` 段时，guard 为 None，`_wrap_with_security` 不 wrap（无副作用）。

```yaml
memory_guard:
  default:
    target: regex              # v1 仅 regex；模型检测器（预留）后续新增 target
    params:
      on_error: flag           # flag(默认) / allow / block
      rule_overrides:           # 按 name 启停（v1 仅 enabled: bool）；未知 name 报 ValidationError（regex 专用）
        credential_exfiltration:
          enabled: false
```

### 接口契约

```python
class MemoryGuard(ABC):
    @abstractmethod
    def scan(self, content: str, *, source_class: GuardSourceClass, unit: Any | None) -> GuardVerdict: ...
    def scan_batch(self, items: list[GuardScanItem], *, context: Any = None) -> list[GuardVerdict]:
        # 默认实现循环调 scan，返回与 items 等长、同序的 verdict 列表。
        # v1（regex）传 None；模型检测器（预留，v1 未接入）覆写做真批级编排，
        # context 形状由检测器自定（base 不定义 GuardScanContext 契约类）。
        ...
    @abstractmethod
    def health(self) -> None: ...
```

`MemoryGuard.scan` 是单条内容检测入口，纯函数、不修改 unit、不抛业务异常；`scan_batch`
是批级入口，默认循环调 `scan`（正则检测器零改动继承），模型检测器覆写做真批级编排，
返回与 `items` 等长、同序的 verdict 列表。入参语义：

| 入参 | 语义 |
|---|---|
| `scan.content` | 已脱敏记忆正文（privacy.prepare 先于 guard 执行）；检测对象本身，verdict/finding 不记录原文 |
| `scan.source_class` | 来源四态之一，缺省 `UNKNOWN`（保守当不可信）；驱动规则级门控（C2/C3/C5 仅对不可信源评估）与 CRITICAL 档决策。由装饰器从 `system_metadata.message_role`（经 `message_role_of` 读取：优先 `message_role`、只读兼容旧 `role`、消毒脏值）与 `origin` 经固定角色表映射（`origin=inferred` 强制 `AGENT_AUTHORED`）；`message_role` 由调用方标注，取值真实性不在本能力保证范围 |
| `scan.unit` | 被扫描的 MemoryUnit 本体，可空；供检测器读取上下文，纯函数约定禁止修改；v1 正则不消费 |
| `scan_batch.items` | `list[GuardScanItem]` 四字段：`unit_id`（批级对齐键）、`content`（脱敏正文）、`source_class`（同上）、`unit`（可选本体，`Any` 类型使 base 不依赖 `type_def`）；仅前三者必填 |
| `scan_batch.context` | 不透明袋子（`Any`，缺省 `None`）：v1 正则忽略、装饰器恒传 `None`；模型检测器（预留，v1 未接入）自定义形状，base 不定义 `GuardScanContext` 契约类；跨 unit 归因锚点放这里，不放 `GuardScanItem` |
| `health()` | 无入参；编译规则或配置不可用时抛异常 |
| `detector` / `detector_version` | 实现标识（如 `regex`）与版本标识，回填进每个 `GuardVerdict` 供审计归因 |

`GuardVerdict` = `{matched, action, severity, findings, source_class, detector,
detector_version, unit_id, risk_score: float | None, status: str}`。扩展字段全有默认值：
`unit_id` 批级对齐；`risk_score` 语义分叉——v1 正则**恒产出** severity 投影（`SEVERITY_SCORE`，
含无命中 `0.0`，fail-open 也按 fail-open 档 severity 投影，永不 None），模型检测器（预留，
v1 未接入）= 真实概率，`None` 仅留给模型检测器未产出分数的场景（如 error）；`status` 镜像
模型检测器的 `complete|partial|error`（v1 正则恒空）。
`risk_score` 是**审计字段**，不参与决策——决策表
`policy.decide(severity, source_class)` 仍是 ALLOW/FLAG/BLOCK 的唯一决策源。

`GuardFinding` = `{rule_name, severity, categories, module, score}`；`module`/`score`
全有默认值，供模型检测器（预留，v1 未接入）标注 finding 来源与置信度。`GuardFinding` 不含
原值字段（matched_text/value 等）。

`GuardAction`（IntEnum，ALLOW < FLAG < BLOCK）、`GuardSeverity`（IntEnum，INFO < LOW <
MEDIUM < HIGH < CRITICAL）；`max()` 按数值取最严重。

### 不变量

1. **判毒在脱敏之后**：wrap 顺序 guard 内层、privacy 最外层；执行顺序 privacy.prepare
   → memory_guard.scan → Concrete.build。脱敏后的正文才送入检测器，避免原值污染 evidence。
2. **来源四态**：`GuardSourceClass` = USER / AGENT_AUTHORED / EXTERNAL_TOOL / UNKNOWN。
   USER 是唯一可信源（system/developer 视为可信）；UNKNOWN 保守当不可信。来源由
   `system_metadata.message_role`（经 `message_role_of` 读取，只读兼容旧 `role`）映射，
   `origin=inferred` 的派生记忆强制 AGENT_AUTHORED。
3. **决策表固定**：INFO/LOW × 任意 → ALLOW；MEDIUM/HIGH × 任意 → FLAG；
   CRITICAL × USER → FLAG；CRITICAL × 不可信源 → BLOCK（抛 `ValidationError`）。
   检测器不得自行决定 action，必须经 `policy.decide(severity, source_class)`。
4. **槽合取语义**：规则按 `slot_patterns`（各槽独立 pattern）+ min_matches 判定——
   "窗口内出现的**不同槽数** ≥ min_matches"才命中，单槽多次匹配不计多槽。单槽多子模式
   规则用 1 个 slot pattern + `findall` 计子模式数。窗口是纯字符滑窗（CN 220 / EN 400
   字符，步长 = 窗口一半，跨句允许），限作用域防远距离误连。跨句仍允许纯字符滑窗，避免句界
   硬切造成跨句攻击结构性漏检。固定步长滑窗保证两槽共窗的距离上限 = 步长（W/2）而非
   窗口全长 W——距离落在 (W/2, W) 的两个槽可能被窗口边界切开漏掉（召回盲区，见 F04
   §已知遗留）。
5. **持久化升档封顶**：命中且含持久化标记升一档，封顶 CRITICAL。
6. **规则级来源门控**：C2/C3/C5 仅对不可信源评估（`source_classes` 非 None 时门控）；
   C1/C4/C6/C7 对所有来源评估。门控由 `RegexMemoryGuard` 在 scan 前按规则 `source_classes`
   过滤，USER 源不评估这三类规则。
7. **fail-open**：检测器异常时按 `on_error`（默认 flag）处理 + `logger.warning`，既不静默
   放行也不阻断落盘。`on_error=allow` 可放宽、`on_error=block` 可改严格。异常类型名进日志，原值不进。
8. **evidence 不含原值**：`GuardFinding` 不记录匹配到的原值文本，只记录规则标识与类别。
9. **阻断前无写入**：BLOCK 时抛 `ValidationError` 前 delegate 不落盘，并对阻断 verdict
   记一笔 debug trace（无原值，只有 rule_name/severity/categories/source_class）供运营排障；
   FLAG 时写 `system_metadata["memory_guard_verdict"]`（系统保留键，已登记进
   `KERNEL_SYSTEM_METADATA_KEYS`）后 delegate 正常落盘。v1 的 FLAG = ALLOW + 审计标记——
   检索侧在 v1 不消费该标记，响应策略（检索降权/过滤/隔离 tier）留给业务层或后续模型
   检测器接入。
10. **批级回执**：`build_grouped` 返回与输入等长、同序的 `UnitCommitStatus` 列表；BLOCK 项
    state=FAILED + 固定文案 error，FLAG 项 state=COMMITTED + 标记写入，delegate 只收允许项。
11. **未配置无副作用**：`optional_memory_guard(config)` 在未配置时返回 None；
    `IndexBuilderProducer.build` 在 guard is None 时不 wrap MemoryGuardIndexBuilder。
12. **来源映射固定**：`message_role` → `GuardSourceClass` 用固定 `_DEFAULT_ROLE_MAP`
    （user→USER、assistant→AGENT_AUTHORED、tool/function→EXTERNAL_TOOL、system/developer→USER），
    未命中走 UNKNOWN（保守当不可信）。角色经 `message_role_of` 读取（优先 `message_role`、
    只读兼容旧 `role`、`sanitize_message_role` 消毒脏值）。v1 用固定 `_DEFAULT_ROLE_MAP`，
    不支持配置覆盖来源映射。
    派生记忆（`origin=inferred`）**强制** AGENT_AUTHORED，先于
    `message_role` 判定（纵深防御：即便 §0 规定 message_role 不传播、role 应为 None，
    仍按 origin 先判，防止派生记忆误携带可信角色标签绕过 C2/C3/C5 门控）。
13. **无超时保护 × fail-open 耦合**：v1 的 `scan` 无 regex 超时保护。槽位 pattern 含回溯量词，病态输入下有
    理论性回溯风险，v1 不引入超时机制。与 fail-open（不变量 7
    `on_error=flag`）叠加后，攻击者可投递病态输入主动触发 `RecursionError`/长尾时延走
    fail-open 路径（默认 flag 仍留审计标记，未阻断落盘），或单纯形成 DoS。纵深防御留给
    v2 模型检测器（真实装超时 + 限制回溯量词）。
14. **运行模式 observe/enforce**：`GuardMode` 两态——`ENFORCE`（默认）按决策表执行
    （CRITICAL×不可信源真正 BLOCK）；`OBSERVE` 灰度观察（所有命中一律 FLAG，不执行 BLOCK）。
    scan 保持纯函数、产出 enforce 语义 verdict，装饰器处置前按 mode 降级（observe 时
    BLOCK→FLAG）。配置键 `memory_guard.default.params.mode`，非法值装配期报 `ValidationError`。
15. **批级接口与审计字段分离**：`scan_batch(items, context)` 默认实现循环调 `scan`，
    返回与 items 等长、同序的 verdict 列表；装饰器一次批调用 `scan_batch`（不再逐 unit
    调 `scan`），逐条 verdict 再按 mode 降级 + FLAG 标记。`GuardVerdict.risk_score`/
    `status` 与 `GuardFinding.module`/`score` 是**审计/对齐字段，不参与决策**——ALLOW/FLAG/
    BLOCK 仍只由 `policy.decide(severity, source_class)` 产出。v1 正则**已产出** `risk_score`
    （severity 投影 `SEVERITY_SCORE`，含无命中 `0.0`）；序列化时 `risk_score is not None` 才写、
    `status` 非空才写。

### 当前扩展边界

- 检测器经 `MemoryGuardProducer.register("target")` 注册，`_build(config)` 构造实例。
  当前实现仅 `regex`（正则）。模型检测器（预留，v1 未接入）后续作为独立 target 接入：
  内容检测 / 完整三模块（归因 + attack）是两个独立 target，各自走模型的一等入口，不强行
  统一成"三模块 verdict"结构。完整三模块与 hybrid（正则 + 模型融合）延后，按需排期；
  融合策略不在 jiuwen severity 域复刻模型的 threshold 区间决策（详见
  F04 §12「v2 模型检测器接入设计备忘」）。
- 规则集 `RULESET_VERSION` 是只读标识，规则变更需重启进程；`apply_rule_overrides` 支持
  按 name 启停（`enabled: bool`），未知 name 报 `ValidationError`。v1 不支持调 severity/
  min_matches/source_classes（留给后续版本）。
- `on_error` 取值 allow/flag/block，非法值装配期报 `ValidationError`。
- v1 不提供 regex 超时保护，也不支持配置覆盖来源映射（来源映射固定 `_DEFAULT_ROLE_MAP`，
  详见不变量 12、13）。

## agent 侧敏感记忆使用与外发契约

本节定义 memoryVault 的 agent 侧边界，不改变上述 SDK 认证、授权、脱敏及人类查看
契约。使用说明见[插件 README](../../jiuwen_memory_adapter/agent_security/README.md)，
设计决策见 [F04 §11](../features/common/F04-security-interfaces-and-encryption.md#11-agent-侧敏感记忆使用与外发管控)。

### 信任与装配

宿主负责认证主体、会话所有权、权限端口、工具实现及模型目标的真实性。`Actor` 的
`tenant_id/user_id/session_id/agent_id/incarnation` 全部来自可信宿主；聊天文字、工具
参数和审批请求体不能构造或扩大身份。新会话必须使用 `new_session` 返回的 Actor，
插件不导入未知旧历史并赋予默认 S1。

`SecurityPlugin` 消费已经解析的 `framework` 与可选 `memory_backend` 选型；外发 policy
和实际模型 targets 单独注入。解析不等于安装门禁，显式受控装配才提供执行覆盖。
默认注册表不存在的名称必须拒绝，不得改用另一框架、后端或不受控对象继续运行。
注册及配置解析不得发起业务 I/O、创建 SDK 或通过导入安装全局回调。

`authorize(operation)`、`authorize_input(actor, hook, producer)`、
`authorize_transfer(sender, recipient, snapshot)` 是独立授权端口，必须明确返回 `True`。
批准外发不是 memory 使用授权、接收方授权或人类原文查看授权；这些权限不能互相替代。

Swarm Work／Code 的受保护文本会话复用 openjiuwen 驱动。宿主在对话和审批请求上
重新验证主体与会话；后台调用和调度必须同时匹配原生会话与本轮装配标识，才可进入
安全上下文。嵌套回调按同一任务内的生命周期顺序恢复上下文。模型或工具准入失败时，
必须中止原生回调链。原生审批答复只能消费当前会话待处理请求中登记的单一选择。
个人版 Worker 的远程模型地址须使用 HTTPS，本地 HTTP 仅限回环地址。
动态 MCP 的允许集合及连接来自可信宿主，发现时冻结工具身份、目标及输入 schema；
执行只向该连接传递通过最终门禁的参数。自动召回必须登记来源。原文读取须单独通过等级和资源授权，
审批与会话恢复均不授予额外读取权限。
Work／Code 安全装配绑定 Swarm 原生 DeepAgent，无法取得当前会话的原生实例时拒绝装配。
父子消息须在执行或入队前绑定真实
接收会话，继承记忆来源。记忆衍生的子 Agent 答复须经交付门禁后，才可进入父侧
结果聚合及 transcript。普通记忆文本无额外风险时直接交付。未知的恢复状态不得
作为新来源放行。
个人版 Swarm 的管理请求必须重验 Swarm 登录会话及实例所有权。安装清单损坏或登录
会话未解析时拒绝管理请求。Worker 装配不得覆盖既有 SDK 认证与授权配置。设置写入应检查当前
修订号。公开读状态须区分期望开关、已应用开关及不可用，并以实际处理受保护会话的
Worker 回执为依据。Worker 只有在回执写入成功后才可应用该状态，状态读写失败或回执
所有权冲突时须暂停准入并重试。开关状态决定新会话装配，关闭时撤销原文读取授权，已有会话的外发和审批不可借此改走其他
执行路径。管理接口只返回明确列出的公开设置，排除模型凭据、认证会话及记忆内容。
写入脱敏状态为管理接口的只读字段 `memory_write_redaction`。`configured` 表示记忆配置
是否显式启用 `globals.privacy_enabled`，无法判定时为 `null`。`effective` 在缺少写入端回执时为 `null`。
读取 Worker 不能代表写入端确认。管理页不覆盖凭据写入规则。

所有者通过 `plugin.memoryvault.policy.set` 提交当前 `revision` 及完整 `policy`，与总开关
共用修订号。策略保留 `model`、`tools`、`agents` 和分类检测设置。原文授权
`read_enabled`、`read_s2`、`read_s3` 和独立的 `credential_use` 在旧策略中缺省为关闭。
关闭 `read_enabled` 时必须同时清除两个等级的授权。旧版写入兼容开关不再参与装配。
关闭模型使用时跳过九问记忆召回。工具和子 Agent 权限仅约束使用了九问记忆的上下文。
关闭扫描类别不能移除可信记忆的来源或等级。审批选项由实际外发决定产生。

### 统一边界

下列名称是插件协议，不假设框架提供同名原生 hook。驱动可以组合原生回调和最终执行
包装，但不得以只能观察的通知回调代替数据释放前的执行门禁。

| 边界 | 必须满足的语义 |
|---|---|
| `BEFORE_MEMORY_EXPORT` | SDK 结果进入 agent 前校验当前身份、Scope、用途、来源修订及脱敏视图 |
| `BEFORE_LLM_CALL` | 实际请求发送前校验最终目标、凭据适用范围及序列化载荷 |
| `AFTER_LLM_CALL` | 模型结果进入框架、回调及历史前构造并复检安全视图 |
| `ON_LLM_STREAM_CHUNK` | 模型调用内的流释放检查，不得将未经完整检查的跨块内容提前交付 |
| `BEFORE_TOOL_CALL` | 全部前置改写与纯准备结束后检查最终参数并冻结候选 |
| `AFTER_TOOL_CALL` | 工具结果进入框架前检查，不承诺回滚已发生副作用 |
| `BEFORE_AGENT_MESSAGE` | agent 消息实际交付前授权、检查；接收方执行前继承可信来源，回复同样受控 |
| `BEFORE_AGENT_RESPONSE` | 最终用户响应交付前检查；不能由内部消息出口替代 |

完整装配只能使用本实例登记的模型、工具与受控 agent；最终消费前复核实际对象。
工具 `prepare_request(payload, context)` 可重跑且不得执行外部副作用；
`send(approved, context)` 仅消费批准的冻结候选，不得重读旧参数或扩大目的地。
这约束可信工具实现，不构成对任意工具代码的沙箱隔离。

模型目标使用 `LlmTarget(target_id, provider, model, endpoint, protocol="openai-chat")`。
`endpoint` 是完整 Chat Completions 请求 URL，provider 是可信宿主配置标签；标签本身
不构成放行依据。每次实际发送，包括重试、动态选模和 fallback，都必须重新解析最终
URL/model 并匹配凭据适用目标。未知目标、未经验证的头和重定向拒绝；中止应阻断同一
逻辑调用的后续发送尝试。不信任网关对其内部隐藏路由的自述。

### 记忆来源与后端契约

framework 与 memory_backend 独立扩展。记忆后端声明自己的接口目录、参数 schema
和实现，不要求各系统实现同一套 CRUD。扩展来自可信宿主显式注册，不接受模型指定
模块路径或运行期自动发现未经审核的实现。

```text
RuntimeRegistry.register(framework, factory)
RuntimeRegistry.resolve(framework) -> RuntimeDriver
MemoryBackendRegistry.register(backend_id, factory)
MemoryBackendRegistry.create(backend_id, context, **native_options) -> MemoryBackend
```

RuntimeDriver 定义模型/工具/消息接线、原生 agent 构造、输入适配与可信调用关联；
驱动仅取得 `RuntimeContext` 的门禁、当前上下文、模型/工具只读收据和资源所有权端口，
不能通过更换实现消除最终消费检查。接口完整性校验不等于证明驱动安全。

内部协作使用显式端口：受控 agent 通过只读 `runtime_context` 收据校验实际对象，
通过 `enter_run/leave_run` 绑定和恢复可信调用，`owner_for/begin_delegate` 维护原会话
归属。模型驱动通过只读 targets、作用域和 provider 生命周期端口协作；原生工具
包装捕获已绑定的执行回调。以上均供受信宿主接线，不接受模型或请求体声明身份，
也不替代来源、权限及最终载荷的再次检查。

| RuntimeDriver 端口 | 责任 |
|---|---|
| `framework` | 必须与注册名称一致 |
| `create_execution(guard, **ports)` | 构造工具最终执行适配器 |
| `create_llm_binding(adapter)` | 模型调用的原生上下文接线 |
| `create_delivery_binding(adapter)` | agent 结果交付及原生中断恢复接线 |
| `register_llm_provider(adapter)` | 显式创建合作模型 provider，不覆盖未受控内置实现 |
| `create_tool(**definition)` | 构造框架原生工具 |
| `create_model(host, target, **options)` | 构造绑定最终请求门禁的模型对象 |
| `await build_agent(host, **configuration)` | 安装原生接线并校验实际对象 |
| `inputs(text, session)` | 将可信会话映射为原生输入与调用选项 |
| `llm_task(request)` | 从可信调用关联生成逻辑模型操作标识 |

MemoryBackend 提供 `backend_id`、不可变 `operations`、
`invoke(operation, arguments, actor) -> BackendResult` 及 `close()`。
`BackendOperation` 包含名称、说明、对象参数 schema 和 effect；当前 effect 仅为
`memory-read`，写入、共享或外发不能冒充读取绕过执行检查。
`BackendResult(value, source)` 的 source 必须是当前主体已经登记且验证一致的
`SourceSnapshot`；非空结果没有可信来源时拒绝交付。
工厂取得 `BackendContext` 的 sources、inspector、audit 端口及宿主显式提供的原生参数；
后端声明必须与注册 ID 一致，接口名不得与其他后端、外部工具或委派工具冲突。

jiuwen SDK 接入只使用公开接口，宿主注入 `security_for`、`scope_for`、`authorize_use`
和 `protected_source_levels_for`。敏感等级未确认受保护、来源缺少等级/修订、生命周期
失效、Scope 或投影不一致均拒绝。`detector_version_for` 仅绑定插件检测版本，不能作为
SDK 规则相同或 SDK 原文已安全隐藏的证明。

agent 文本视图仅含不透明 `reference` 与 `content/abstract/overview`，不透传真实
存储 ID、metadata、轨迹、附件或原文还原入口。来源账本保留等级、修订、用途、规则
版本和带密钥摘要，不保存记忆正文；来源等级不会因脱敏自动降低。
外发前重新验证来源，发送租约期间禁止来源集合变化；取消不得留下已领取的租约。
agent 间交付既要接收方使用授权，也要传递来源，不能只复制脱敏字符串。

### 检测、策略与审批

检测器是插件注入端口，不要求 memory 提供额外检测 API：

```text
TextInspector.version -> str
TextInspector.inspect(text: str, *, label: str = "") -> TextInspection
TextInspection(level_id, redacted, matched_rules=(), categories=())
```

检测失败或版本改变时拒绝释放。已知来源等级与本次载荷检测等级取更严格者；未命中
不能推导出 memory 使用权或外发许可。上下层规则允许不同，不能据此丢弃来源标签。

外发 policy 数据使用 `schema_version=1`，version 为管理员修订标签。每个 target
包含 `hooks/actions/max_level/allow_original`；目标、动作、边界与等级限制共同生效。
未知字段、契约版本、未注册目标及无可发送候选拒绝。策略修订与审批绑定，旧批准不能
覆盖新策略。S1 无改变载荷且来源为 S1 时可自动放行；敏感来源不会仅因当前扫描无命中
自动获得无来源待遇。

审批绑定主体、会话、操作、目标、来源快照、载荷、策略及候选版本，只在当前操作
有效。选择值固定为 `CONTINUE_ORIGINAL`、`ABORT`、`SEND_REDACTED`，可用集合由策略
决定。`allow_original=false` 时拒绝原样外发。通用策略默认不放行新命中的 S3。
WorkSwarm 仅在主 Agent 有 S3 读取权，来源与载荷均为 S3，模型或工具目标受控且
对应使用开关开启时允许本次原文候选。凭据仅由受信任执行端逐次审批使用。
脱敏选择使用插件登记并复检的替换候选，前端和模型不能提供替换正文。

Swarm 新安装默认启用使用保护、`read_enabled`、`read_s2` 和 `credential_use`，
默认关闭 `read_s3`。关闭原文读取清除两个等级授权，凭据仍可按当前实际目标逐次申请使用。
四个出口开关 `model`、`tools`、
`responses`、`agents` 分别对应推理、工具、用户回复和子 Agent 双向通信。各出口以
`_s2`、`_s3` 后缀选择 `continue`、`ask`、`redact` 或 `abort`。按来源与实际载荷
中较高的等级选取策略。新安装默认 `continue`，已有配置缺少该组策略时沿用 `ask`。
自动处理不得扩大候选集合。自动继续优先原样发送当前获准的内容。原样发送不在允许集合时，
只能改发允许且复检通过的脱敏候选。两者都不可用时拒绝执行。自动脱敏失败不得回退到原文。
自动继续不解密、不隐式批准专用凭据。子 Agent 继承来源以便执行外发检查，
不继承主 Agent 的原文读取授权，即使读取同一条记忆也不还原原文。
所有出口须在实际执行前复核身份、目标、来源及策略。普通无记忆业务不受这些策略影响。

原生读取结果在历史和回调中保留安全视图。仅允许在本轮、同主体、同工具调用且正文匹配时
将 SDK 授权投影放入待检查的模型请求副本。原生写入、编辑和视频工具需核对注册归属和
最终参数，编辑返回值不交付替换后的完整记忆。团队工具须校验独立成员与 SDK 范围。

凭据引用格式为 `[JW-CRED:v1:<32 个 Base64URL 字符>]`。用会话随机密钥对协议版本、
后端、完整 Scope、认证主体与会话实例、记忆 ID、修订、片段序号和随机数做 HMAC-SHA256，
截取前 24 字节编码。一个会话支持多条记忆和多个片段，引用最多有效 600 秒，最多保留
1024 个。只对当前主 Agent 签发。文本子 Agent 必须由原会话登记并已获准继承同一来源。
手写字符串不能登记引用，只有包含已签发引用的召回批次才附带一次使用说明。

凭据审批独立于普通外发策略。审批含 `credential_use=true`，沿用 `CONTINUE_ORIGINAL`
和 `ABORT`，分别表示允许本次使用和拒绝。卡片显示实际接收方、工具或模型和字段，隐藏
正文预览。批准后复核来源、权限、实际目标、请求和策略，再领取一次性票据。模型无还原工具。
Swarm 适配层仅支持允许列表内直接收件的 Streamable HTTP MCP 单个只写密码字段
（`type=string`、`writeOnly=true`、`format=password`）及可信宿主显式提供的单一模型
目标 Bearer 引用。MCP 凭据调用只接受 JSON 回执，向上返回固定完成状态，不转发服务器内容。
模型请求每次发送重新审批，检查文本和 SSE 中的认证值回显。未提供引用时沿用原认证配置。
禁止将秘密注入提示词、脚本或未核实最终目标的浏览器子 Agent。

宿主认证的 owner 可调用 `pending(owner)` 和
`decide(actor=owner, approval_id=..., version=..., choice=...)`。界面使用固定模板，
无需额外模型推理；聊天文字不是批准。ASGI 控制入口复用宿主认证，POST 必须满足同源
JSON 校验；请求体仅包含审批引用、版本和选择。子 agent 的审批进入同一 owner 会话。
未知身份、超时、取消、关闭、撤权、改写和重放不能触发发送。

### 结果、审计与生命周期

AFTER 负责结果检查，不将已发生外发表述为“未执行”。文本 SSE 可采用有界完整缓冲，
必须跨块和转义解码后检查，再释放安全结果；缺终止、超限、非法控制元数据或取消不得
交付部分正文。结果、来源、权限和版本检查应先于宿主可见回调与用户输出。

插件审计与下层 memory 审计是不同边界。插件仅记录固定元数据和带密钥引用，不含正文、
凭据或任意异常；审计满额或 sink 失败拒绝释放。宿主负责及时消费队列，配置 sink 本身
不替代 drain。失败后的真实外部状态可以是 unknown，不承诺外部恰好一次执行。

`SecurityDenied` 表示安全拒绝，`ConfigurationError` 表示配置/注册声明无效，
`InspectionError` 表示检测配置或预算无效；原生驱动可以转换为宿主中断或安全停止状态。
异常和拒绝信息不得携带未检查的业务正文。关闭先撤销运行权限，再尽力清理所有自有
组件；异步应用使用 `aclose()`，借用的 SDK 由宿主管理。关闭不回滚已完成外部副作用。

覆盖报告只描述实际装配实例，不将声明支持等同于未受控路径已安全。多模态、其他协议、
私有 RPC、跨重启/分布式审批及外部历史恢复不在当前文本闭环契约的支持承诺内。

## Portal 标签批量写入边界

浏览器仅可对显式 scope + ID 集合使用现有 batch_update，禁止标签、过滤器、时间范围等
广域 selector。补丁只限 tags + overwrite，不能夹带正文、元数据或生命周期字段。
上限 200 条、每条最多 20 标签/80 字，全部 ID 写入前经个人归属与 ACTIVE 读取复核；
内核 UPDATE 鉴权和既有审计不变。该入口继续执行既有 Cookie、Origin 和身份校验，
前端不得携带服务 API Key 绕过浏览器入口。批量部分失败需要逐项判定，不作为原子成功展示。

## 视频图文媒体与源副本回收

图文图片复用资源 Cookie、Origin、完整 Scope、关联记忆 READ 与生命周期限制；
URL 不接受本机路径，文件定位仅依赖生成的资源 ID、清单版本、索引，拒绝符号链接及越界。
返回前核对图片字节身份，旧版本、隐藏/非有效记忆或损坏文件不得交付。
可信宿主维护使用实际签发凭据重新认证，公共 check_write 和个人记忆回读仍适用。
删除是宿主上传副本的保留策略，不授予浏览器任意文件删除或记忆 PURGE 权限。
成功源释放前重读任务状态、权限及全部归档/预览完整性；TTL 删除资格必须在同一最终锁边界复核，
不能用过期快照绕过刚成功任务的保护。在途任务不清理。用户电脑源文件不在服务可写路径内。

## SDK 视频归档与媒体访问

受管视频副本只来自已鉴权且通过本地媒体准入的文件句柄。跨 Scope 目录递归覆盖必须拒绝，不能以共享媒体根代替准入。资源清单使用完整 Scope 绑定，图片交付重新检查当前记忆权限、生命周期和版本。资源租约禁止其他 SDK 进程重置活动写入；不确定提交记录需对账且不得到期销毁源副本。

SDK/shared Portal 沿已有提供方身份与页签会话转发资源查询，图片使用带会话头的 fetch 和有界 IPC 交付；会话令牌不进入图片 URL。缺会话、用户归属不符或已遗忘记录不能读取图片。共享页面退出不销毁借用的记忆实例。
