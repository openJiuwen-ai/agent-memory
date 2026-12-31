# Codex 记忆 Adapter

## 模块地图

| 文件 | 职责 |
|---|---|
| hooks.py | Codex hook 载荷解析、注入文本渲染、输出结构、1 MiB 读取上限 |

## 行为铁律

- Hook 只访问已运行的本机服务，停服时跳过本轮。只解析事件，不做记忆决策：recall/capture 全部交给本机服务 `/local/hook/*`。
- Stop 只接受当前 Codex 的 `sessions` 目录内的 rollout。Windows 路径表示不同时核对实际目录身份。文件名必须以 `-<会话 ID>.jsonl` 或 `-<会话 ID>_<UUID>.jsonl` 结尾。首行有 `session_meta` 时核对 `payload.id`，带 UUID 后缀时必须有匹配的首行。
- Stop 检查首行后从末尾按块回读，合计最多检查 16 MiB，单条事件最多 2 MiB。只读取与当前会话、轮次匹配的工具记录，缺少轮次边界则放弃采集。与历史读取共用 Codex 结果解析。命令结果以宿主返回的状态为准，不从命令输出正文推断失败。
- 缺 `session_id`、缺 `turn_id`（Stop）、空 prompt、未知事件、超大或非法 JSON 均跳过。CLI 默认退出 2，注册给 Codex 的命令用 `--non-blocking` 将跳过映射为退出 0，避免阻止该轮。召回时 `hookSpecificOutput` 同时提供 `hookEventName` 和 `additionalContext`。
- 注入文本只含服务返回的记忆条目与提示；已见记忆以 `<!-- agent-memory: ids -->` 追加，供宿主去重。整段注入包在 `<agent-memory-context>…</agent-memory-context>` 中，条目正文里的标记字面量先中和（S11「召回注入标记」）。
- 不读取凭证、不拼接 URL、不落盘；认证与发现由 CLI 的 `hook` 子命令负责。

## 与其他子目录的边界

CLI（`jiuwen_memory_entry/local/cli.py`）负责安装解析、发现与 HTTP；本目录不导入 `jiuwen_memory` 之外的内核模块，也不实现重试或写入判定。
