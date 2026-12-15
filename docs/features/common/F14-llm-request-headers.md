# F14 — 模型网关附加请求头

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-15 |
| 影响范围 | common/llm、config、S07、S08 |
| 测试基线 | test_llm_headers.py、test_anthropic_llm.py、test_managed_fields.py、test_model_runtime.py |

## 背景与决策

两个团队共用模型网关时，网关可能用 `X-Tenant` 区分请求来自哪个团队。
如果整个进程共用一份请求头，两个团队的用量就可能记在同一个租户名下。

[MemOS 的 OpenAI 适配器](https://github.com/MemTensor/MemOS/blob/3a16e5fe3048a209f722806f4123fa2e533588fd/src/memos/llms/openai.py#L32-L52)
为主连接和备用连接分别设置请求头。例如，主网关要求租户名，备用网关要求应用名。

```mermaid
flowchart LR
    M["MemOS"] -->|default_headers| A["主客户端"]
    M -->|backup_headers| B["备用客户端"]
    A -->|"X-Tenant: team-a"| G["主网关"]
    B -->|"X-App: memory"| H["备用网关"]
```

AM 借鉴了按连接配置的做法。每个模型实例引用自己的环境变量，探活和记忆提取
使用同一份请求头。即使访问同一个网关，两个实例也能带上不同的租户名。

```mermaid
flowchart LR
    A["TEAM_A_HEADERS"] -->|"实例 A 读取"| C["模型实例 A"]
    B["TEAM_B_HEADERS"] -->|"实例 B 读取"| D["模型实例 B"]
    C -->|"X-Tenant: team-a"| G["同一个模型网关"]
    D -->|"X-Tenant: team-b"| G
```

| 模型实例 | `params.llm_headers_env` | 环境变量的值 |
|---|---|---|
| 团队 A | `TEAM_A_HEADERS` | `{"X-Tenant":"team-a"}` |
| 团队 B | `TEAM_B_HEADERS` | `{"X-Tenant":"team-b"}` |

## 配置

企业网关可能需要租户、路由或会话标识。OpenAI、DashScope 和 Anthropic 共用
实例参数 `llm_headers_env`，由官方 SDK 发送配置的请求头。OpenAI 和 DashScope 继续使用
原有 `llm_api_key` 鉴权，`llm_headers_env` 不能覆盖 `Authorization` 或 `X-Api-Key`。
这两个适配器保留 Python 请求级 `extra_headers` 的覆盖行为，仅供可信调用方使用。

例如，在启动服务的进程环境中设置：

```sh
export MODEL_GATEWAY_HEADERS='{"X-Tenant":"team-a","X-Route":"primary"}'
```

在需要这些头的实例上引用变量名：

```yaml
llm:
  default:
    target: openai
    params:
      llm_base_url: https://gateway.example/v1
      llm_model: example-model
      llm_api_key: ${LLM_API_KEY}
      llm_headers_env: MODEL_GATEWAY_HEADERS
```

环境变量必须是 JSON 对象。名称仅限 ASCII 字母、数字、下划线和短横线，忽略大小写，
不得重复。值须为无首尾空白的非空可打印 ASCII 字符串。缺失或格式错误时装配失败。
删除此参数可恢复默认行为。轮换附加头或切换网关时，更新宿主配置并重建实例。

## Anthropic 网关鉴权

标准服务继续通过 `llm_api_key` 发送 Bearer 凭据，也能附加租户头。对于只接受
`X-Api-Key`、自定义 `Authorization` 或会话凭据的 Messages 网关，在实例中指定
HTTPS 地址和环境变量名，凭据由部署环境注入。例如：

```yaml
llm:
  default:
    target: anthropic
    params:
      llm_base_url: https://gateway.example/claude
      llm_model: example-model
      llm_api_key: ""
      llm_headers_env: CLAUDE_HEADERS
```

`CLAUDE_HEADERS` 的值按网关要求任选一种，以下均为示例：

| 网关要求 | 环境变量中的 JSON |
|---|---|
| 旧版 API Key | `{"X-Api-Key":"example-key","X-Tenant":"team-a"}` |
| 自定义认证方案 | `{"Authorization":"Custom example-token"}` |
| 仅会话和应用标识 | `{"X-Session-Token":"example-session","X-Application-ID":"memory"}` |

示例中空字符串用于覆盖 `globals.llm_api_key`。若没有全局 Key，可以省略此字段。
使用 ConfigSource 时也需确保当前实例没有绑定非空 Key。有效 Key、`Authorization`
和 `X-Api-Key` 只能选择一种。静态配置冲突在创建实例时报错，运行时注入的 Key 与
认证头冲突时在发送前报错。三者都没有时，必须提供非空附加头，网关负责验证其内容。
多实例部署请通过 `llm_headers_env` 分别注入请求头。SDK 仍会读取进程级
`ANTHROPIC_CUSTOM_HEADERS` 中的其他字段，不要在其中放置仅限某个网关的会话信息。
这只改变认证方式，协议版本仍由 SDK 管理，旧网关需支持当前 Messages 请求及响应格式。

## 取舍与验证

直接把凭证字典写入 YAML 会使它进入配置快照。只保存环境变量名可以复用部署系统
已有的 Secret 注入，同时避免把私有字段扩散到所有模型实例。代价是附加头不支持在线轮换。
非空附加头要求显式 HTTPS 地址。创建实例时拒绝地址中的空白和 ASCII 控制字符，
避免 URL 解析时丢失字符而误判换址。请求不跟随重定向。
Portal 将配置了该参数的实例地址标为只读。单独保存模型时，地址仍由宿主提供，
避免恢复默认配置后残留旧地址。宿主提交完整连接时仍可在同一网关更新模型或
密钥，按请求指定模型也遵循这一规则。OpenAI 和 DashScope 将 SDK 自动补齐的末尾斜杠
视为等价，修改路径前缀仍需重新装配。

Anthropic SDK 的请求选项调试日志只对已知鉴权头脱敏。实例头通过客户端默认值传入，
请求级仅处理两种标准鉴权头，避免自定义会话凭据出现在该日志中。
测试检查真实 SDK 发出的凭据、调试日志、冲突拒绝、换址、重定向，以及宿主更新默认
连接后通过 Portal 单独修改模型时保留网关和凭据的行为。
本次只覆盖文本 LLM，不改变 Embedding、ASR 和 Reranker 的配置。
