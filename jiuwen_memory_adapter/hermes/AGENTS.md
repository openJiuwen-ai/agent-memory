# Hermes adapter

## 模块地图

- `__init__.py` 注册 Hermes MemoryProvider。`provider.py` 中的 HermesBridge 核对当前配置和安装后，通过 `__main__.py` 在记忆服务解释器中执行单次回调，使用标准输入传递参数。JiuwenMemoryProvider 负责访问本机服务。
- `plugin.yaml`：Hermes 插件元数据，provider 名为 `jiuwen_memory`。

## 行为铁律

- 只读写已运行的本机服务，不启动服务，不直接访问内核存储；失败返回空/None，不中断宿主。
- 未显式给 `install_id` 时按 profile 选择安装：`default`（或未设置）选未绑定 profile 的已连接安装，其他值精确匹配该 profile；只认 `state=connected`，0 个或多个匹配都不选（不取第一条）。
- 轮次 ID 由 prefetch 生成并在 sync_turn 复用；没有会话 ID 时也不抛异常。
- prefetch 返回的注入文本包在 `<agent-memory-context>…</agent-memory-context>` 中，条目正文里的标记字面量先中和（S11「召回注入标记」）；无条目时返回空串。
- `on_memory_write(action, target, content, metadata)` 独立于对话轮次。新增和替换按安装记录的 profile 将最新完整条目转发到 `/local/sync/mirror`，失败静默。旧条目是否删除由授权的完整扫描决定。镜像不创建独立安装，也不在适配器内判重。

## 与其他子目录的边界

- 安装、替换 provider 与卸载由 `jiuwen_memory_entry.local.hosts.hermes` 负责，插件目录本身不写宿主配置。
- MCP 配置同时接受 `mcp_servers` 与 `mcpServers` 两种键；按 profile 安装时只改该 profile 的配置，不覆盖用户原有 provider。
- 历史导入由 Local 的 Hermes reader 在授权后读取所选 profile 的 state.db。新对话的采集只处理主会话，同轮召回和写入共用 turn_id。
- 新对话和历史会话共用 Hermes 工具结果解析。先读结果 JSON 的错误标记和终端退出码，再截短正文。宿主追加的循环告警本身不作为工具失败依据。
