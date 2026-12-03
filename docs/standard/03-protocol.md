# 03 协议

消息格式为 JSON-RPC 2.0，方法名以 `memory/` 为前缀。

| 方法 | 作用 |
|---|---|
| `memory/initialize` | 握手 |
| `memory/write` | 新增或修订记忆 |
| `memory/recall` | 检索与按 id 读取 |
| `memory/forget` | 遗忘 |

## initialize

```jsonc
// 请求
{"method":"memory/initialize","params":{
  "protocol_version":"2026-12-08",
  "shared_extensions":["x.com.example.tier"]}}   // 可选，见 CV-05

// 响应
{"result":{
  "protocol_version":"2026-12-08",
  "grants":[{"action":"read","category":"pref.food.*"},
            {"action":"write","category":"pref.food.*"}],
  "max_tokens":4000}}
```

- `PR-01` Client **必须**先完成 `initialize` 再调用其它方法。
- `PR-02` Host 不支持请求版本时返回 `unsupported_version` 和 `supported_versions`，不得建立会话；Client 必须选择双方支持的版本重新 initialize，成功前不得调用其它方法。
- `PR-03` `grants` **必须**是该 Client 当前生效的授权；授权变化后，Host **必须**在 Client 的下一次调用中按新授权执行。

## write

```jsonc
// 请求
{"method":"memory/write","params":{
  "idempotency_key":"7f3a9c",
  "items":[{"category":"pref.food.diet","content":"不吃辣",
            "provenance":{"origin":"stated"},"valid_from":"2026-03-01T00:00:00Z"}]}}

// 响应：与 items 一一对应
{"result":{"items":[{"id":"mem_01"}]}}
```

- `PR-04` 每个 item 的结果为 `{"id": ...}` 或 `{"error": <错误码>}`，单个 item 失败不影响其它 item。
- `PR-05` 幂等键作用域为账号、Client、Host；首次完成后至少保留 24 小时。同 key 同参数的并发或重试必须复用首次结果且不重复写入，包括部分成功；同 key 不同参数返回 `invalid_params`。重放前必须检查当前授权，撤权后返回 `denied`，不得重新披露旧结果。跨 Host 不保证幂等，Client 不得无条件切换 Host 重试未确定结果的写入。
- `PR-06` 带 `supersedes` 的 item，必须先检查 `DM-12`；任一目标已被修订或遗忘时返回 `conflict`。目标检查与写入必须原子执行。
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

响应：`memories`（记忆对象列表，按相关性降序）、`next_cursor`（无后续时为 `null`）。

- `PR-08` 结果**必须**只包含当前授权范围内、未被遗忘、在 `valid_at` 时刻有效且属于该时刻当前视图的记忆（按 `BH-12` 计算显式修订、按 `BH-04` 裁决冲突）；
  `ids` 读取可返回被修订或冲突隐藏的历史记录，但仍须满足授权、未遗忘及指定时刻有效的条件。
- `PR-09` 结果超出 `budget` 时必须按整条分页，禁止截断 content。首条超过预算时返回 `budget_too_small` 与所需最小预算，不得返回无法推进的空页游标。
- `PR-10` 请求超出授权的 `categories` 或 `ids` 时，Host **必须**按无匹配处理，**禁止**返回错误。
- `PR-11` 不带 `query` 与 `ids` 的 recall，Host **必须**只返回该 Client 自己写入的记忆。
- `PR-12` Host **应当**为每个 Client 设定读取配额（单位时间内的请求数与返回条数），超出时返回 `rate_limited`。

## forget

```jsonc
{"method":"memory/forget","params":{"ids":["mem_01"]}}
// → {"result":{"forgotten":1}}
```

- `PR-13` Client 只能遗忘自己写入的记忆；对其它 id **必须**按不存在处理并计入 0。
- `PR-14` 按类别、按来源的批量遗忘只能由用户在 Host 管理界面执行。

## 错误码

| 错误码 | 含义 |
|---|---|
| `unsupported_version` | 版本不被支持 |
| `invalid_params` | 参数不合法，含未知 category、凭据类内容 |
| `denied` | 写入无授权，或用户拒绝确认 |
| `conflict` | `supersedes` 目标不是当前记忆，或写入在冲突裁决中落败（`BH-04`） |
| `rate_limited` | 超出 Host 配额 |

## 请求与会话边界

- `PR-15` JSON-RPC 信封必须包含 `jsonrpc: "2.0"` 和请求 id；本版本不支持通知与 JSON-RPC 批处理，write.items 是唯一批量写入形式。请求结构错误使整次请求失败，item 校验错误仅影响该 item；同批 items 按数组顺序执行且不保证批次原子性。
- `PR-16` write 的 `category`、`content`、`provenance.origin` 必填，`idempotency_key` 必填且非空；`supersedes`、`derived_from` 为不重复的 id 数组。非法枚举、空 content、非法有效区间返回 `invalid_params`。Host 所有字段按 `DM-02` 忽略，其余未知无点字段拒绝；点分扩展字段可忽略且不得改变核心语义。
- `PR-17` initialize 必须公布 `limits`（请求字节数、items 数量、content UTF-8 字节数、ids 数量、默认与最大分页条数）、`token_counter`（算法及版本）和 `cursor_ttl_seconds`。超限返回 `invalid_params`；budget 的各值必须为正整数，省略时使用公布默认值。token 预算按公布算法计算返回 memories 的 JSON UTF-8 表示，不含信封和游标。
- `PR-18` 无 query 时按 created_at 降序、id 降序排序；有 query 时相关性相同按上述顺序。游标绑定账号、Client、查询条件及排序快照；后续页只能改变 budget。每页重新过滤已撤权或被遗忘的记录，禁止从快照恢复已删内容。过期或不匹配游标返回 `invalid_cursor`。
- `PR-19` 用户确认必须绑定请求、Client、操作和具体内容，且只能使用一次。Host 必须公布确认超时；拒绝或超时按 `PR-07` 处理。断连不代表取消或回滚，Client 必须使用原 Host 和幂等键查询最终结果；尚未完成的同 key 请求返回 `in_progress`，不得重复弹窗。确认后提交前必须重新检查授权和目标状态。
- `PR-20` 授权申请由可信系统界面或绑定的授权流程处理，不通过 write 隐式授予。initialize 只报告现有授权及是否支持敏感云处理，不产生授权。授权变化不要求重新握手，但每次调用都必须检查当前状态。

业务错误的 JSON-RPC 顶层表示为 `error.code = -32000`、稳定 `error.message`，并在 `error.data.reason` 中使用本文业务错误名；标准 JSON-RPC 解析、请求和方法错误使用其标准数字错误码。write 单项错误使用 `{"error":"<业务错误名>"}`。新增业务错误：`budget_too_small`、`invalid_cursor`、`in_progress`。未知内部故障返回 `internal_error`，不得包含敏感内容。此映射同样适用于 MCP 工具的结构化业务结果，MCP 自身信封错误遵循所固定版本的 MCP。
