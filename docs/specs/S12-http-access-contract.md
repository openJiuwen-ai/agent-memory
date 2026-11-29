# S12 — HTTP 访问契约（HTTP Access Contract）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | `jiuwen_memory_entry/core/{api_contract,openapi_contract}.py`、`jiuwen_memory_entry/http_server/` |
| 最近一次修订日期 | 2026-11-29 |
| 关联特性文档 | [F12 HTTP OpenAPI 契约](../features/api/F12-http-openapi-contract.md)、[F11 服务硬化](../features/api/F11-http-serving-hardening.md) |

## 范围 / 边界

本规约管 HTTP 传输契约的**形状**：路径与方法、请求体与受保留身份字段、成功/错误响应
结构、机器可读契约文档、版本化承诺。不管：方法业务语义（归 [S02](S02-memory-api.md)）、
认证与授权语义（归 [S10](S10-security.md)）、错误名的语义与映射细节（归
[F07 错误语义](../features/api/F07-access-surface-error-semantics.md)）、服务进程行为
（归 [F11](../features/api/F11-http-serving-hardening.md)）。

## 不变量

1. **方法集 ↔ 路径集机械一一对应**：`POST /v1/<method_name>` 覆盖 `MemoryAPI`
   全部抽象方法，外加 `POST /v1/read_config`、`POST /v1/save_config` 两个配置动词。
   请求 schema 由 `openapi_contract` 从方法签名机械派生（与 `api_contract._decode`
   的解码分支一一对应），单测锁定两侧集合相等——不存在第二套手工维护的契约。
2. **身份永不来自请求体**：`security` 与全部保留身份字段（`identity`、`actor`、
   `acting_user`、`principal`、`authenticated_user`、`actor_*` 前缀）由认证边界注入，
   请求校验在解析前拒绝；`/openapi.json` 的请求 schema 中不出现这些字段。
3. **响应结构**：成功响应是方法返回值的 JSON 原样序列化，**无响应外壳**（包装
   envelope 属破坏性变更，升 `/v2` 时再议）；错误响应为统一 envelope
   `{"error": <稳定错误名>, "message", "retryable", "request_id"[, "trace"]}`，
   错误名到 HTTP 状态码的映射见 [F07](../features/api/F07-access-surface-error-semantics.md)。
4. **版本化承诺**：`/v1` 前缀冻结至 1.0；被弃用的 N-1 版本自弃用公告起维持
   **≥6 个月**；弃用经响应头（`Deprecation`/`Sunset`）与公告双通道宣布。
5. **RPC 风格路径保留**：`POST /v1/<方法名>` 不迁 REST 资源化路径——客户依赖的是
   稳定承诺，不是路径美学；换形态属破坏性变更。
6. **`GET /openapi.json` 无认证只读**：文档由签名机械生成、进程内缓存；请求 schema
   忠实映射实现解码分支；响应面刻意宽松（`to_jsonable` 过滤语义不可从返回类型反推）。
   已知降级（记录于 F12）：`Any`/未知类注解、自引用类型别名与环形 dataclass 降级
   free-form；`dict` 键恒按字符串；定长 `tuple` 用 `prefixItems` 表达。
7. **key 管理端点**：`POST /v1/admin/keys`、`GET /v1/admin/keys`、
   `POST /v1/admin/keys/revoke` 不属于 MemoryAPI 方法集；仅 `Role.ROOT` 可达、动作
   全量入审计——契约细节归 [S10](S10-security.md)。

## 接口契约

| 路径 | 方法 | 说明 |
|---|---|---|
| `/v1/<MemoryAPI 方法名>` | POST | 50 个业务动词之一；请求体 = 同名方法参数的 JSON 对象 |
| `/v1/read_config` / `/v1/save_config` | POST | 配置门面动词（无签名可派生，schema 显式定义） |
| `/healthz` | GET | 存活探针（不探后端） |
| `/readyz` | GET | 就绪探针：聚合 `health()`，无认证零明细（见 F11） |
| `/openapi.json` | GET | 本契约文档（OpenAPI 3.1） |
| `/v1/admin/keys`（+ `/revoke`） | POST/GET | key 管理面，ROOT-only（见 S10） |

## 数据结构

- `ErrorEnvelope`：`error: string`（稳定错误名）、`message: string`、
  `retryable: boolean`、`request_id: string`、`trace?: object`（按请求级开关）。
- 请求体：JSON object；字段集与必填/默认关系由对应方法签名决定；可选参数缺省时
  不在 HTTP 层补值，由 API 默认值生效。

## 与其它 spec 的关系

- [S02](S02-memory-api.md)：方法语义、参数默认值与返回结构的唯一权威；本页只锁
  传输形状。
- [S10](S10-security.md)：认证边界、保留身份字段拒绝、`/v1/admin/keys` 的角色门槛
  与审计要求。
- [F05](../features/api/F05-http-memory-api-alignment.md)：对齐设计的决策记录；
  [F12](../features/api/F12-http-openapi-contract.md)：OpenAPI 化的决策记录。
