# 03 协议

消息格式为 JSON-RPC 2.0，方法名以 `memory/` 为前缀。

| 方法 | 作用 |
|---|---|
| `memory/initialize` | 握手 |
| `memory/write` | 新增或修订记忆 |
| `memory/recall` | 检索与按 id 读取 |
| `memory/forget` | 遗忘 |

## initialize

以下示例为完整请求和对应响应，各方法的例子独立展示，不按章节顺序执行。示例 Host 已启用同步，数值是示例能力，不是统一配额。

```json
{"jsonrpc":"2.0","id":1,"method":"memory/initialize","params":{"protocol_version":"2026-12-25","shared_extensions":["x.com.example.tier"]}}
```

```json
{"jsonrpc":"2.0","id":1,"result":{
  "protocol_version":"2026-12-25",
  "grants":[{"action":"read","category":"pref.food.*","sensitive":false},
            {"action":"write","category":"pref.food.*","sensitive":false}],
  "limits":{"max_request_bytes":65536,"max_write_items":32,"max_content_bytes":4096,
            "max_ids":100,"default_items":10,"max_items":100,"default_tokens":1000,"max_tokens":16384},
  "token_counter":{"algorithm":"utf8-bytes","version":"1"},
  "cursor_ttl_seconds":300,"confirmation_timeout_seconds":60,
  "idempotency_ttl_seconds":86400,"sync_max_seconds":300,"max_transient_seconds":120,"supports_sensitive_cloud":false}}
```

请求 `protocol_version` 为必填字符串，`shared_extensions` 为可选的类别字符串数组，省略时保留已有共享声明，详见 `CV-06`。成功响应 `result` 依 `PR-17` 定义。`grants` 可为空数组；每项必须含以下三个字段：`action` 为 `read` 或 `write`，`category` 为类别模式，布尔值 `sensitive` 标识单独授权（`AZ-02`）。`supports_sensitive_cloud` 只表示能力，不代表用户同意。

- `PR-01` Client **必须**先完成 `initialize` 再调用其它方法。
- `PR-02` Host 不支持请求版本时返回 `unsupported_version` 和 `error.data.supported_versions`（支持的版本字符串数组），不得建立会话；有共同版本时 Client 必须选择共同版本重新 initialize，否则终止本次连接，成功前不得调用其它方法。
- `PR-03` `grants` **必须**是该 Client 当前生效的授权；授权变化后，Host **必须**在 Client 的下一次调用中按新授权执行。

## write

```json
{"jsonrpc":"2.0","id":2,"method":"memory/write","params":{
  "idempotency_key":"7f3a9c",
  "items":[{"category":"pref.food.diet","content":"不吃辣","provenance":{"origin":"stated"}},
           {"category":"pref.food.diet","content":"","provenance":{"origin":"observed"}}]}}
```

```json
{"jsonrpc":"2.0","id":2,"result":{"items":[{"id":"mem_01"},{"error":"invalid_params"}]}}
```

- `PR-04` 每个 item 的结果为 `{"id": ...}` 或 `{"error": <错误码>}`，结果与输入按位置一一对应。失败项不创建记忆、历史版本、索引或关系，不修改已有记忆；审计与幂等记录除外。其它项独立处理。
- `PR-05` 幂等键作用域为账号、Client、Host。首次受理时锁定参数和公布的 `idempotency_ttl_seconds`；进行中不失效。首次完成起至该秒数届满前，同键同参复用首次逐项结果（含部分失败），仅替换 JSON-RPC 请求 ID，不重复写入或延长期限。到期按新请求处理，Client 不得假定仍可安全重放。等价性见 `PR-21`，错误顺序见 `PR-22`。跨 Host 不保证幂等，结果未知时禁止自动切换 Host 重试。
- `PR-06` 带 `supersedes` 的 item，对全部引用先检查 `DM-12`，任一不合格均返回 `denied`，与数组顺序无关。全部合格后，若任一显式修订目标已有已提交且未遗忘的直接修订，则返回 `conflict`（包括未来生效的修订）。目标检查与写入必须原子执行。
- `PR-07` 用户确认结果为同意、拒绝或未确认（含超时、无法展示界面及行车限制）。只有同意允许继续提交；敏感写入确认被拒绝或未确认时返回 `denied`，仅冲突确认未通过时返回 `conflict`。两种确认均需要时优先检查敏感写入确认。首次请求在确认或超时后返回最终结果；进行中的重复请求按 `PR-19` 返回。

## recall

| 参数 | 类型 | 定义 |
|---|---|---|
| `query` | string | 自然语言查询；省略时按 `created_at` 倒序列举（范围见 `PR-11`） |
| `ids` | list[string] | 按 id 读取，与 `query` 互斥 |
| `categories` | list[string] | 类别过滤，`*` 只匹配完整的点分段后缀 |
| `valid_at` | RFC 3339 时间 | 只返回该时刻成立的记忆；省略为当前时刻 |
| `budget` | object | `max_tokens`、`max_items` |
| `cursor` | string | 分页游标 |

```json
{"jsonrpc":"2.0","id":4,"method":"memory/recall","params":{"ids":["mem_01"]}}
```

```json
{"jsonrpc":"2.0","id":4,"result":{"memories":[{"id":"mem_01","category":"pref.food.diet","content":"不吃辣","created_at":"2026-03-01T10:20:00Z","sensitivity":"normal","provenance":{"source":"com.example.takeout","origin":"stated","user_confirmed":false},"use_constraints":[]}],"next_cursor":null}}
```

响应：`memories`（记忆对象列表，按相关性降序）、`next_cursor`（无后续时为 `null`）。

- `PR-08` 按 `PR-23`、`PR-24` 计算视图。普通检索及列举的结果**必须**只包含当前授权范围内、未被遗忘、在 `valid_at` 时刻有效且属于该时刻当前视图的记忆（按 `BH-12` 计算显式修订、按 `BH-04` 裁决冲突）；
  `ids` 读取必须返回所有匹配 ID 的记录（含被修订或冲突隐藏的历史记录，按预算分页、同 ID 只返回一次），但仍须满足授权、未遗忘及指定时刻有效的条件。
- `PR-09` 结果超出 `budget` 时必须按整条分页，禁止截断 content。首条超过预算时返回 `budget_too_small`，在 `error.data.required_budget` 返回 `{"max_items":1,"max_tokens":N}`，N 为按 `PR-17` 对仅含首条可交付对象的数组计得的整数。Host 必须保证任一可交付单条（含元数据和约束）能放入会话公布的最大预算，配置须覆盖允许的最大对象及后续约束变化；无法容纳的新写入按逐项字段超限拒绝。不得通过省略可读记录满足预算，不得返回无法推进的空页游标。
- `PR-10` 请求超出授权的 `categories` 或 `ids` 时，Host **必须**按无匹配处理，**禁止**返回错误。
- `PR-11` 不带 `query` 与 `ids` 的 recall，Host **必须**只返回该 Client 自己写入的记忆。
- `PR-12` Host **应当**为每个 Client 设定读取配额（单位时间内的请求数与返回条数），超出时返回 `rate_limited`。

## forget

```json
{"jsonrpc":"2.0","id":3,"method":"memory/forget","params":{"ids":["mem_01"]}}
```

```json
{"jsonrpc":"2.0","id":3,"result":{"forgotten":1}}
```

- `PR-13` Client 只能遗忘自己写入的记忆；对其它 id **必须**按不存在处理并计入 0。`forgotten` 为请求中本次首次遗忘的自有 ID 去重数，按操作前状态计，不计未请求的级联项；重试已遗忘 ID 计 0。
- `PR-14` 按类别、按来源的批量遗忘只能由用户在 Host 管理界面执行。

## 错误码

| 错误码 | 含义 |
|---|---|
| `unsupported_version` | 版本不被支持 |
| `invalid_params` | 参数不合法，含未知 category、凭据类内容 |
| `denied` | 写入无授权，或用户拒绝确认 |
| `conflict` | 通过 `DM-12` 的目标已有修订，或写入在冲突裁决中落败（`BH-04`） |
| `rate_limited` | 超出 Host 配额 |

## 请求与会话边界

- `PR-15` JSON-RPC 信封必须包含 `jsonrpc: "2.0"` 和请求 id；本版本不支持通知与 JSON-RPC 批处理，write.items 是唯一批量写入形式。请求结构错误使整次请求失败，item 校验错误仅影响该 item；同批 items 按数组顺序执行且不保证批次原子性。
- `PR-16` write 的 `category`、`content`、`provenance.origin` 必填，`idempotency_key` 必填且非空；`supersedes`、`derived_from` 为不重复的 id 数组。非法枚举、空 content、非法有效区间返回 `invalid_params`。Host 所有字段按 `DM-02` 忽略，其余未知无点字段拒绝；点分扩展字段可忽略且不得改变核心语义。
- `PR-17` initialize 成功时 `result` 必须包含 `protocol_version`（与请求相同的字符串）、`grants`（授权对象数组）、`limits`（下列八个整数字段均必填）、`token_counter`（含 `algorithm` 和 `version` 两个必填字符串）、`cursor_ttl_seconds`、`confirmation_timeout_seconds`（整数）和 `supports_sensitive_cloud`（布尔值）。另须返回 `idempotency_ttl_seconds`（至少 86400）和 `max_transient_seconds`（`AZ-20`）。启用同步时必须返回 `sync_max_seconds`（`BH-17`），否则必须省略。`limits` 中各值及所有秒数均为正整数。`max_request_bytes` 限制 UTF-8 请求正文，`max_write_items` 限制批大小，`max_content_bytes` 限制单项正文 UTF-8 字节数，`max_ids` 限制每个 `ids` 数组。`default_items`、`default_tokens` 分别为两种分页预算的默认值，不得超过对应的 `max_items`、`max_tokens`。`cursor_ttl_seconds` 为游标寿命，`confirmation_timeout_seconds` 为确认期限。超限返回 `invalid_params`；budget 的各值必须为正整数，省略时使用公布默认值。`token_counter` 的算法和版本为非空字符串，须提供可独立复算的定义及样例。输入为 `memories` 数组按 RFC 8785 规范化的 UTF-8 字节，不含信封和游标；示例 `utf8-bytes` 版本 `1` 每字节计一单位。无匹配始终返回空数组及空游标。
- `PR-18` 无 query 时按 `created_at` UTC 时刻降序、ID 按 UTF-8 无符号字节序降序排序；有 query 时相关性相同按上述顺序。游标为不透明字符串，绑定账号、Client、Host、原始查询与排序快照；续页仅传 `cursor` 和可选 `budget`。从首个快照建立起满 `cursor_ttl_seconds`、主体不符或快照丢失返回 `invalid_cursor`。后续页不延长有效期。
- `PR-19` 用户确认必须绑定请求、Client、操作和具体内容，且只能使用一次。Host 必须公布确认超时；拒绝或超时按 `PR-07` 处理。断连不代表取消或回滚，Client 必须使用原 Host 和幂等键查询最终结果；尚未完成的同 key 请求返回 `in_progress`，不得重复弹窗。确认后提交前必须重新检查授权和目标状态。
- `PR-20` 授权申请由可信系统界面或绑定的授权流程处理，不通过 write 隐式授予。initialize 只报告现有授权及是否支持敏感云处理，不产生授权。授权变化不要求重新握手，但每次调用都必须检查当前状态。

业务错误的 JSON-RPC 顶层表示为 `error.code = -32000`、`error.message` 等于业务错误名，并在 `error.data.reason` 中使用本文业务错误名；标准 JSON-RPC 解析、请求和方法错误使用其标准数字错误码。write 单项错误使用 `{"error":"<业务错误名>"}`。新增业务错误：`budget_too_small`、`invalid_cursor`、`in_progress`。未知内部故障返回 `internal_error`，不得包含敏感内容。绑定层的传输或封装错误与上述业务错误分开处理，见 [06 绑定](06-bindings.md)。

## 幂等参数等价

- `PR-21` 仅比较通过调用级检查的 `write.params`，不含幂等键本身。先移除 `DM-02` 指定忽略的 Host 字段（保留 `provenance.origin`），再按下表处理，最后比较 RFC 8785 规范化字节。只规范化形状合法的字段；非法字段保留原 JSON 值参与比较，不能通过归一化免除逐项校验。重复对象键及不能按 RFC 8785 表达的参数在占键前按调用级 `invalid_params` 拒绝。

| 输入 | 比较规则 |
|---|---|
| `supersedes`、`derived_from` | 缺省补 `[]`；无重复字符串数组按 UTF-8 字节升序排列。重复元素仍非法，`null` 不等于缺省 |
| `valid_from`、`valid_until` | 合法时间换算成同一 UTC 时刻，保留全部有效小数精度，省略尾零；缺省不补当前时间 |
| `items`、扩展内数组 | 保持顺序；已知和未知的点分扩展均保留值，不对嵌套扩展套用核心字段规则 |
| 文本 | JSON 解码后逐码点比较，不折叠大小写、空白或 Unicode 组合形式，不做语义比较 |

## 错误优先级与重试

- `PR-22` 同一请求按下表自上而下取首个适用结果；同格按列出顺序。进入逐项阶段后每项独立判断。优先级约束输出和副作用，不规定内部算法。

| 阶段 | 判定与返回层级 | 副作用和重试 |
|---|---|---|
| 绑定入口 | HTTP 依次检查方法 405、媒体类型 415、令牌 401；其它绑定按第 06 章验证身份 | 不占键；修复入口或认证后重试 |
| 消息 | JSON 解析、信封、方法依次返回 JSON-RPC 顶层 `-32700`、`-32600`、`-32601` | 不占键；修正报文 |
| 会话 | 非初始化调用缺失或无效会话按绑定拒绝；不得返回业务数据 | 不占键；重新握手 |
| 调用参数 | `params` 非对象、缺必填键、容器类型错误用顶层 `-32602`；空幂等键、空 items、请求字节或数组数量超限、非法预算及 `PR-21` 输入错误用顶层 `invalid_params`；再检查版本及 `CV-06` 共享清单（先格式后归属） | 不占键；修正后重试 |
| 既有写入键 | 异参 `invalid_params`；同参但原受理所需授权已撤销 `denied`；仍进行中 `in_progress`；否则重放。均为调用级 | 不改原键，不重复确认；异参换新键，进行中同键重试 |
| 新请求 | 先检查适用配额 `rate_limited`，再检查游标 `invalid_cursor`。读取无匹配不报错；不足以容纳首项时 `budget_too_small` | 不占键；等待配额恢复、重新查询或扩大预算 |
| 新写入 | 原子占键；逐项检查格式及字段限制 `invalid_params`、写授权与引用资格 `denied`、修订状态 `conflict`、`PR-07` 确认，再按 `BH-01` 去重、`BH-04` 裁决和提交 | 逐项错误按 `PR-04`，缓存整个完成结果；修改参数或重新尝试已终结的失败项须用新键 |

调用级业务错误均按 `-32000` 封装。除已提交项外，拒绝不得改变业务数据；审计及限流计数不属于业务写入。提交结果不明时不得当作未提交：保留原键，恢复前同键返回 `in_progress`，恢复后只完成未提交项或重放最终结果。不得重复提交。确认后复查沿用相同资格与状态顺序。

## 读取视图与快照

- `PR-23` 首次读取先校验主体及请求资格，在同账号、同一已应用状态上依次排除已遗忘记录、按 `DM-13` 过滤有效时间、按 `BH-12` 处理显式修订、按 `BH-04` 裁决冲突，再按实际敏感度、类别、授权和使用限制过滤，最后执行查询匹配、排序、预算与分页。不得因胜者不可读而重新选入落败者。显式 `ids` 仅跳过修订隐藏与冲突淘汰，不跳过其它保护。无云端解密授权时只使用获准处理的同步关系，不得为裁决解密或输出受限内容。
- `PR-24` 首次查询固定 `valid_at`（缺省为首次读取时刻）、数据版本、修订与冲突关系、授权可见候选和顺序。翻页不加入新记录或新授权，不因普通到期、修订或新冲突重排。每页交付前按 `BH-15` 已知状态重查遗忘、撤权、敏感度及约束；从快照至交付期间失去资格的项永久跳过，约束取并集、敏感度取最高值。跳过项不计预算；按序取能容纳的最长前缀，游标指向首个尚未交付的合格项，无剩余返回 `null`。首项过大不推进，允许持原游标扩大预算重试。
