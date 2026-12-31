# DeepSeek Harness 记忆插件（npm）

## 模块地图

| 文件 | 职责 |
|---|---|
| index.js | 发现/探活（instance_nonce）、安装令牌读取、`system-prompt/assemble` 注入、`collectTurnEvent` 收集逐条事件、`turn/end` 回写 |
| test/hook.test.js | `node --test`：上下文注入、服务不可达原样返回、nonce 失配、只取人发消息、令牌解析 |
| README.md | 事件约定、安装命令、实测结论 |

## 行为铁律

- 插件仅复用已运行的服务，发现失败时跳过本轮记忆操作，不调用 `service ensure`。
- 禁止自启的回归测试直接监测 Node 子进程入口，测试结束后恢复内置模块绑定。

- 插件不持有记忆状态：每轮现读发现文件与令牌，nonce 不匹配视为不可用。
- 记忆故障不阻断该轮：探活、recall、capture 失败都返回原载荷/静默。
- `turn/end` 只取 `source === "user"` 的 `user/message` 作为 prompt、最后一条助手消息作为 answer；工具、系统与注入记忆不进入正文。
- 接收 Cordis `session/event` 时按会话和轮次独立收集，`tool/call` 与 `tool/result` 都要保留。新的人工输入重置当轮事件，过长时保留人工输入和最近事件。不能根据单独的返回值推测工具调用。
- 配对的工具步骤单独随 capture 传递。与 DSH 历史读取一致，排除 `agent_memory_` 工具，从结果及其消息的明确失败字段生成 `error`，不扫描输出正文。
- 工具返回的文本块按历史读取顺序拼接。在步骤总预算内保留完整参数和返回。超限先缩短长字段并保留首尾，再优先保留报错、带退出状态及近期的完整步骤。退出状态单独封装，按执行顺序提交，内部筛选标记不进入请求。
- `bash` 只有已配对且带结构化前台退出状态时才转交退出码。缺少退出码时不得根据 `isError=false` 或标准输出补造成功状态。
- 前台命令有明确退出状态时，即使标准输出为空也保留该步骤，沿用历史读取器的结果字段优先级。
- recall 超时 2 秒；令牌缺失或无唯一 dsh 安装时不做任何请求。
- `renderContext` 把注入文本包在 `<agent-memory-context>…</agent-memory-context>` 中，条目正文里的标记字面量先中和（S11「召回注入标记」）。

## 与其他子目录的边界

服务契约在本机 `jiuwen_memory_entry/local` 的 `/local/hook/*`；本插件只做 JS 侧发现与转发，不实现授权、去重或写入判定。npm 包名与 `peerDependencies` 版本见 `package.json`，真机事件载荷以宿主实测为准。
