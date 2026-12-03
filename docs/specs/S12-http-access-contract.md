# HTTP 访问契约

| 项 | 值 |
|---|---|
| 最近一次修订日期 | 2026-12-02 |
| 关联模块 | `jiuwen_memory_entry/http_server`、`jiuwen_memory_entry/core` |

## 范围与接口

`GET /openapi.json` 公开当前服务版本的 OpenAPI 3.1 文档。范围包括 JSON RPC、运行配置、探针和主体凭据管理。Portal 页面、浏览器会话及人审协议由各自的入口维护。

| 路径 | 请求与响应 |
|---|---|
| `POST /v1/<方法名>` | 方法集合取自 MemoryAPI 的公开抽象方法。请求为对象，允许的字段及必填参数来自接入层签名。 |
| `POST /v1/read_config` | 以 JSON 空对象读取配置。 |
| `POST /v1/save_config` | 以版本号提交修改或恢复字段，或单独提交 `{"retry":true}` 重试配置发布。 |
| `GET /healthz`、`GET /readyz` | 公开进程存活及服务就绪状态。 |
| `POST /v1/admin/keys`、`GET /v1/admin/keys`、`POST /v1/admin/keys/revoke` | 由 api_key 认证器逐实例显式配置 `params.enable_key_management: true` 时启用，缺省或关闭时在凭据和请求体校验前返回 404。启用后由 ROOT 签发和撤销主体凭据。注册表支持枚举时同时发布 GET，否则 GET 返回 404。认证与审计见 S10。 |

## 不变量

业务请求中的调用者身份由认证边界注入。签发凭据请求中的 `actor` 表示新凭据所属主体。API key 认证支持 Bearer 或 X-API-Key 请求头。公共探针和契约文档可匿名读取。

OpenAPI 按已装配认证器实例发布请求凭据要求。固定开发身份无需凭据；映射开发身份、API key 与本机 token 接受 Bearer 或 X-API-Key。受信网关需提供已注册主体的 X-Org-Id、X-Principal-Type、X-Principal-Id，配置网关密钥时还须提供凭据头。认证器未声明输入时，文档标记 `x-credential-requirements-declared: false`，调用方须查阅部署配置。

业务成功响应沿用原有 JSON 序列化。启用请求跟踪时，对象响应可增加 `trace`，其他结果可包装为 `result` 与 `trace`。错误响应含 `error`、`message`、`retryable`；服务处理器提供的请求标识、跟踪和部分完成信息按情形附加。成功响应的具体语义由对应的 MemoryAPI 方法定义。

请求描述从签名、数据类及传输层的特殊字段映射生成。任意类型、未解析的类型和递归展开边界使用开放 schema。领域校验以运行时为准。

## 相关规约

- [MemoryAPI 方法与参数](S02-memory-api.md)
- [认证、权限和审计](S10-security.md)
- [接入面错误语义](../features/api/F07-access-surface-error-semantics.md)
- [HTTP 服务生命周期](../features/api/F11-http-serving-hardening.md)
