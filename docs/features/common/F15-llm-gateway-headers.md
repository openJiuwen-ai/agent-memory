# F15 — 按模型实例配置网关附加请求头

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-21 |
| 影响范围 | 公共 LLM、配置和出站请求 |
| 测试基线 | tests/unit/common/test_anthropic_llm.py、tests/integration/construction/test_anthropic_messages.py |
| Refs | [#455](https://gitcode.com/openJiuwen/agent-memory/issues/455) |

## 背景

多个团队可以共用一个模型网关。网关通过租户、路由或会话字段区分调用方。
为避免把一组请求头发送给另一个实例，附加字段只绑定到指定的模型实例和网关。
本次覆盖 [Anthropic Messages 客户端](F14-anthropic-messages.md)。

## 按实例配置

按需为单个实例配置附加头和认证方式。以下示例保留已有的模型、API Key 和 HTTPS 网关地址。

```yaml
memory_api:
  llm:
    default:
      target: anthropic
      params:
        llm_headers_env: MODEL_GATEWAY_HEADERS
        llm_auth_mode: x_api_key
```

`MODEL_GATEWAY_HEADERS` 是由部署环境注入的变量名。它的值是一个 JSON 对象，例如
`{"X-Tenant":"team-a","session_token":"example-session"}`。实际值通过凭据管理系统注入。
AM 只从对应实例的 `params` 读取变量名，在装配时解析一次。轮换附加头后需重新装配实例。
健康检查、提取和演进使用同一组头。实例未指定变量时沿用原有行为，不继承全局同名配置。

### 兼容只接收 X-Api-Key 的网关

`llm_auth_mode` 和 `llm_headers_env` 可单独使用。实例省略认证模式或选择 `sdk` 时，
保留 SDK 的默认认证方式。选择 `x_api_key` 时，客户端在每次发送前检查 SDK 生成的头。
已有唯一匹配的 `X-Api-Key` 时直接发送。若只有与本次密钥匹配的 Bearer 头，则将其转换为
`X-Api-Key`。凭据缺失、重复或不匹配时终止发送。未知配置值在装配时拒绝。
这两种模式都只使用当次绑定的 `llm_api_key`，适用于 `anthropic` 和 `agent_core`。
升级 SDK 时仍需核对网关能否处理 SDK 的 `anthropic-version` 和消息格式。

### 凭据与附加头

客户端显式传入 `api_key`，SDK 不再从 `ANTHROPIC_AUTH_TOKEN` 获取认证令牌。
集成测试在宿主设置该变量时逐项核对探活与业务请求发出的认证头及其值。
实例附加头若含 `Authorization` 或 `X-Api-Key`，装配时即报错，字段名不区分大小写。
即使密钥通过配置源延迟绑定，也执行相同检查。SDK 还会读取进程级
`ANTHROPIC_CUSTOM_HEADERS`，在加载 SDK 前和每次请求前检查保留字段、重复字段和非法字符。
进程级与实例级配置出现同名字段时，装配或请求失败，包括大小写不同的拼写。
装配后加入的进程级头也只能发往原先显式指定的 HTTPS 网关。
协议版本及传输控制字段由客户端管理。
变量缺失、JSON 格式错误、重复字段名或非法字段会让装配失败。非空附加头要求在加载 SDK 前验证显式 HTTPS 地址和主机名，地址不能含空白或控制字符。请求头和启动时的
`llm_base_url` 绑定，运行时切换主机或路径会在发送前报错。网关迁移需同时更新地址和头配置。

## 取舍

环境变量将部署凭据和配置文件分开。实例装配后保持同一份请求头，调用参数不能覆盖它。
适配器校验各实例字段并将其传给请求专属
SDK 客户端的默认头，避免将会话信息放入 SDK 调试日志记录的请求参数。禁止跟随重定向。
实例仍可轮换密钥。改变网关主机或路径时需重新装配，防止误发给其他地址。
使用请求级 HTTP 认证回调，让首次请求和 SDK 重试遵循同一规则。收到 401 时不改用另一种认证方式重发。

## 验证

```sh
python -m pytest tests/unit/common/test_anthropic_llm.py tests/integration/construction/test_anthropic_messages.py
```

通过真实 Anthropic SDK 和模拟 HTTP 传输验证多实例隔离、健康检查、提取、演进、
认证冲突拦截、密钥轮换、兼容模式重试、换址拦截和调试日志。未使用真实网关或部署凭据。
