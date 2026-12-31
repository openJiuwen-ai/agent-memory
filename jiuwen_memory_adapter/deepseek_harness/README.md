# @jiuwen/dsh-memory

DeepSeek Harness 插件：每轮经本机 jiuwen-memory 服务召回记忆，并在轮次结束时写回本机。

## 事件约定

| 事件 | 作用 | 载荷读取 |
|---|---|---|
| `system-prompt/assemble`（waterfall） | 召回并注入一个名为 `jiuwen-memory` 的上下文 | `prompt`、`session_id`、`turn_id`、`project`、`duty`、`top_k`、`contexts` |
| `session/event` | 供逐事件转接层收集本轮记录 | 依次保留人工输入、`assistant/message`、`tool/call` 与 `tool/result` |
| `turn/end` | 回写本轮 | 仅取人工输入和最后一条助手消息作为普通对话。已配对的工具步骤单独随 `steps` 发送 |

宿主逐条发送事件时，转接层为每个会话的每一轮建立独立的 `events` 数组，调用
`collectTurnEvent(events, event, turnId)`，结束时把该数组交给 `hooks["turn/end"]`。
单独保留工具结果会丢失调用名称和参数。已提供整轮事件的宿主直接使用原始数组。

## 安装

```bash
dsh plugin --profile desktop add @jiuwen/dsh-memory
dsh plugin --profile dsh-tui add @jiuwen/dsh-memory
```

`peerDependencies` 锁定 `@deepseek-ai/dsh` `0.2.2-rc.1`。安装前先在本机建立 DSH 安装：

```bash
jiuwen-memory connect dsh
```

插件读取 `JIUWEN_MEMORY_HOME`（缺省 `~/.jiuwen-memory`）下的 `run/service.json` 与
`installs/<id>/token`；`JIUWEN_MEMORY_INSTALL` 可显式指定安装，否则要求恰好一个已连接的
dsh 安装。服务未运行时本轮不注入、不写回。请先启动 Swarm 或执行 `jiuwen-memory service start`。

## 行为

- 每次请求前用 `/local/status` 校验 `instance_nonce`，失配视为服务不可用。
- recall 超时 2 秒；capture 失败静默；二者都不阻断该轮。
- 注入文本使用 `<agent-memory-context>` 包住服务返回的提示和记忆正文。

## 测试

```bash
cd jiuwen_memory_adapter/deepseek_harness && node --test
```

覆盖上下文注入、服务不可达、nonce 失配、输入来源、令牌解析、逐事件工具配对和跨轮隔离。

## 验证范围

DSH 桌面版 v4 会话中，调用标识位于 `tool/call.data.callId`，结果通过
`tool/result.data.message.toolCallId` 关联。只读检查可验证步骤解析。确认运行中的宿主
已加载插件并成功写入，仍需检查对应 profile 新对话的采集回执。
