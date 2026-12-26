# Python Protocol SDK

## Client

```python
import ssl
from memory_protocol.sdk import HttpTransport, MemoryClient

transport = HttpTransport(
    "https://127.0.0.1:8443",
    "synthetic-token",
    ssl_context=ssl.create_default_context(cafile="ca.pem"),
)
client = MemoryClient(transport)
client.initialize()
client.write(items, idempotency_key="my-key")
page = client.recall(ids=["mem_..."])
client.forget(["mem_..."])
```

API：

- `initialize(shared_extensions=...)`：用 `supported_versions` 协商共同版本；无交集抛
  `UnsupportedVersionError`；成功缓存会话。`shared_extensions` 省略时不发送该字段，
  `[]` 才表示清空共享清单。
- `write(items, idempotency_key=None)`：生成安全随机键或使用显式键。
  返回 `{"items":...}`；顶层业务错误为 `RpcBusinessError`，逐项错误留在 `items`。
- `recall(...)`、`recall_all(...)`：`recall` 只发一页；`recall_all` 按 `cursor+可选 budget`
  续页。
- `forget(ids)`：返回 `forgotten` 计数。
- `retry_last_write()`：只在原 Host、原作用域用同一幂等键和同一参数重试应用未决写入，
  不自动重放读写，不切换 Host，不延长幂等期限。
- `close()`：仅释放本地会话。

`MemoryClient._require_initialized` 阻止业务方法早于 initialize。HTTPS `403` 会抛
`SessionInvalidError` 并清掉本地会话；应用须显式重新握手。网络/传输失败后的写入抛
`OutcomeUnknownError` 并保存 `last_write`，调用方自行决定是否重试。SDK 不会替用户
确认权限或敏感写入。

HTTPS Transport 强制 `https://`，SSL 上下文必须 `CERT_REQUIRED` 且验证主机名。
不能关闭校验。请求头含 `Bearer` 和 `Memory-Session-Id`，响应会话标识只在 initialize
成功时更新。

## Host

`HostDispatcher` 校验 JSON-RPC 信封、四个方法名/参数对象，并将业务失败保留为
`-32000 + message/data.reason`，标准 JSON-RPC 错误保留原 code，逐项错误交给服务。

```python
from memory_protocol.sdk import HostCallContext, HostDispatcher

dispatcher = HostDispatcher(my_handler)
response = dispatcher.handle_json(raw_bytes, HostCallContext(
    account_id="account", client_id="client", binding="https", session_id="..."
))
```

`HostCallContext` 必须由经认证的绑定层构造，禁止从请求 JSON 读取。SDK 不实现引擎、
权限和业务判定；这些由 Host 实现负责。

## Schema 校验

`validate_object(kind, doc, capabilities=...)` 与 `SchemaBundle` 暴露规范包校验。
`write-request` 逐项返回 `item_errors`（含 JSON Pointer），合法混合批次仍 `valid=true`。
`initialize-response` 的 `sync_max_seconds` 需要调用方传 `capabilities=["sync"]`。

## 绑定与扩展

- `memory_protocol.bindings.ipc`：BD-19 逻辑签名的本地模拟，OS 调用方签名由外部
  目录提供，消息中不采信自报身份。
- `memory_protocol.bindings.mcp`：MCP `tools/call` 适配器，先 `memory_initialize`。
- `memory_protocol.bindings.cross_device`：同账号设备通道、OS app 证明与确认界面路由模拟。
- `memory_protocol.reference.portability`：管理面导出/导入包，不通过 Client RPC 暴露。

这些适配器是接口/本地模拟，不等于对应的真实平台原生实现已通过。
