# F14 — 直接接入 Anthropic Messages

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-15 |
| 影响范围 | 公共 LLM、配置和出站清单 |
| 测试基线 | tests/unit/common/test_anthropic_llm.py、tests/integration/construction/test_anthropic_messages.py |
| Refs | [#454](https://gitcode.com/openJiuwen/agent-memory/issues/454) |

## 背景

部分模型服务只接收 Anthropic Messages。使用这类服务的部署需要通过相同的文本模型接口完成提取、演进、检索和探活。OpenAI 兼容后端使用的请求路径、系统指令和回复结构均与此不同。

## 方案与用法

安装可选依赖 `pip install -e ".[anthropic]"`。在模型实例选用 `anthropic` 即可。使用其他模型时不必安装 Anthropic SDK。

```yaml
memory_api:
  globals:
    llm_model: ${MODEL_ID}
    llm_api_key: ${MODEL_API_KEY}
    llm_base_url: ${MODEL_BASE_URL}
    llm_max_tokens: 4096
    llm_timeout: 300
    llm_max_retries: 0
  llm:
    default:
      target: anthropic
```

模型 ID 必须与服务端一致。使用官方服务可省略 `llm_base_url`。网关地址可以是
`https://gateway.example/claude/`，也可以包含尾部的 `/v1` 或 `/v1/messages`。
这三种写法都请求 `/claude/v1/messages`，保留路由前缀。地址在加载 SDK 前校验，
拒绝空白、控制字符、内嵌凭据、查询和片段。配置源更新后的地址在发送前再次校验。

### 网关证书校验

默认校验 HTTPS 证书和主机名。使用私有 CA 时，设置 `llm_ssl_verify: true` 和
`llm_ssl_ca_cert`。将 `llm_ssl_verify` 设为 `false` 仍使用系统信任库。

仅在受控测试中，可在单个 `llm.<实例>.params` 中设置 YAML 布尔值
`skip_tls_verify: true`，并显式配置 HTTPS 网关。该选项跳过证书链和主机名校验，
无法确认网关身份。只使用临时测试凭据和合成数据。装配时会发出警告并拒绝非空的
`llm_ssl_ca_cert`。全局同名参数无效。地址变更时须重新装配，避免将例外带到其他网关。
测试结束后删除该参数或改为 `false`，重新装配以恢复校验。健康检查和业务请求遵循相同设置。

### 请求认证

使用当前模型实例绑定的 `llm_api_key`。默认由 SDK 选择认证头。只接受 `X-Api-Key` 的网关可按
[F15](F15-llm-gateway-headers.md) 设置实例的 `llm_auth_mode: x_api_key`。宿主的认证令牌不能叠加到实例凭据。
SDK 每次创建客户端时读取 `ANTHROPIC_CUSTOM_HEADERS`。有进程级附加头时，必须显式配置 HTTPS
`llm_base_url`。即使在装配后才添加请求头，也只能发送到装配时指定的网关。
密钥可以独立轮换。更改主机、端口或路径后须重新装配模型。加载 SDK 前和每次发送前逐行检查，
拒绝认证、协议版本及传输控制字段，拒绝大小写重复、非法字段名和控制字符。
进程级配置会影响同一进程的所有实例，请勿用它传递租户凭据。

## 取舍

- 参照 OpenAI 后端在仓内实现文本适配器，直接调用 Anthropic 官方 SDK。保持通用组件与宿主框架相互独立。预览配置中的 `target: agent_core` 与 `client_provider: Anthropic` 仍可使用，两种写法都走相同实现。
- 系统指令作为独立文本块发送，按顺序合并返回的文本块。仅接受 `end_turn` 和 `stop_sequence`，防止把截断结果写入记忆。范围限于非流式文本，不透传工具、多模态或采样选项。
- 每次请求绑定当前地址、模型和密钥。请求级客户端增加建连成本，换来独立的证书策略和清理时机。业务和探活共用超时、重试和错误分类。普通装配由 `runtime.close()` 关闭模型。关闭后拒绝新请求，最后一个在途请求结束后回收专属循环线程。独立创建的模型由调用方关闭。
- 已有模型的注册和默认选型保持不变。Portal 暂无该入口的在线配置。

## 验证

```sh
python -m pytest tests/unit/common/test_anthropic_llm.py
python -m pytest tests/integration/construction/test_anthropic_messages.py
```

单元测试可在未安装 SDK 时执行。集成用例使用官方 SDK 和模拟 HTTP 传输，覆盖探活、提取与演进、网关路径、凭据轮换、认证隔离、协议字段保护、证书策略、超时、拒答、截断和空输出。真实网关连通性、协议兼容性和模型效果留给部署验收。
