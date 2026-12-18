# F13 — Anthropic Messages 文本模型

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-15 |
| 影响范围 | common/llm、S07、S08 |
| 测试基线 | tests/unit/common/test_anthropic_llm.py（安装 anthropic extra） |

## 背景与决策

如果网关已经提供 OpenAI 兼容接口，继续使用 `target: openai` 即可。只接受
Messages 的服务需要单独的适配器，因为换地址无法改变请求路径和消息格式。

```mermaid
flowchart LR
    A["记忆提取器"] -->|"target: openai"| B["OpenAI 适配器"]
    A -->|"target: anthropic"| C["Anthropic 适配器"]
    B -->|"OpenAI SDK"| D["/chat/completions"]
    C -->|"Anthropic SDK"| E["/v1/messages"]
```

| 提取记忆时 | OpenAI Chat Completions | Anthropic Messages |
|---|---|---|
| 发送系统指令 | 放在 `messages` 中 | 单独放在顶层 `system` |
| 读取回答 | 读取 `choices[0].message.content` | 按顺序拼接 `content` 中的文本块 |

[Mem0](https://github.com/mem0ai/mem0/blob/50d6f4435b39a94fcc410fc25b45e237849d3bc5/mem0/llms/anthropic.py#L118-L159)
用官方 SDK 调用 Messages，在适配器中转换消息。
[Letta](https://github.com/letta-ai/letta/blob/0.16.0/letta/llm_api/anthropic_client.py#L772-L832)
还将模型停止生成的原因传回统一接口。agent-memory 把这两步都放在适配器里，提取、演进和检索
继续使用同一个文本接口。只有回答非空且模型正常结束（`end_turn` 或 `stop_sequence`）
时才返回文本，避免把截断的回答交给记忆模块。

## 配置

安装 `pip install -e ".[anthropic]"`，在现有配置中选择模型。

```yaml
llm:
  default:
    target: anthropic
    params:
      llm_model: claude-sonnet-4-6
      llm_api_key: ${ANTHROPIC_API_KEY}
      llm_base_url: https://api.anthropic.com
      llm_max_tokens: 4096
```

使用实际账号可访问的模型 ID。省略地址时使用官方端点。内网 HTTPS 代理可保留路径前缀，
私有 CA 通过 `llm_ssl_verify: true` 和 `llm_ssl_ca_cert` 指定。沿用
`llm_timeout`、`llm_max_retries`。现有部署无需安装额外依赖或修改默认模型。

## 取舍

直接复用 OpenAI 客户端无法转换消息结构。自行发送 HTTP 请求还需要跟进鉴权和版本变化。
适配器在内部检查 `stop_reason`，这样通用文本接口无需向所有调用方暴露厂商字段。
启用 SDK 严格响应校验，缺失必需字段的简化网关响应会报错。

端点始终要求 HTTPS。与 F05 的默认信任规则一致，`llm_ssl_verify: false` 表示沿用
系统信任链，不跳过证书验证。轮换凭据或关闭实例时，正在执行的调用可以继续使用旧连接，
最后一个调用结束后再释放客户端。

官方 Python SDK 管理鉴权、版本头、HTTP 连接与重试。
额外依赖仅由选择该 Provider 的部署安装。SDK 2.20.0 使用 Bearer 鉴权和
`anthropic-version: 2026-10-21`，接入旧网关前须核实支持情况。此版本移除了采样参数，
即使业务指定 `temperature=0` 也不发送，输出稳定性需要在实际模型上评估。
参见 [官方迁移指南](https://platform.claude.com/docs/en/api/migration-2026-10-21)。

## 验证与边界

测试通过真实 SDK 和内存传输检查请求、响应和错误映射。仅支持非流式文本，
不暴露工具调用或多模态能力。截断或拒答不能作为成功结果交给记忆抽取器。
使用 YAML 或 SDK 装配，Portal 不提供该模型的在线编辑。真实模型质量和网关兼容性需在部署环境验证。
