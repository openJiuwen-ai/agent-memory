# 本机接入记忆的来源归因归一化

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-11 |
| 影响范围 | jiuwen_memory/api/memory_api_impl/{continuity_ops,local_support,query_ops}.py，jiuwen_memory/api/personal_memory.py，jiuwen_memory/control/application/{personal_memory,source_attribution}.py，jiuwen_memory_adapter/continuity/mcp.py，jiuwen_memory_entry/local/{hooks,install}.py，docs/specs/S02-memory-api.md，docs/specs/S11-cross-agent-continuity.md |
| 测试基线 | 来源归因、个人聚合、MCP 桥和普通轮次定向测试通过；改动文件 ruff（既有 E501 除外）与 git diff --check 通过 |
| Refs | #419 |

## 背景

Local 模式接入多个 Harness 后，部分记忆能在 Portal 记忆仓库中看到，却显示“未标注来源”。
根因是不同写入路径没有统一生成 Portal 使用的 `system_metadata.source_app`：

- continuity `add` / `batch_add` 已保存可信的 `continuity_connector`，但没有同步 `source_app`。
- 普通 `add` 经 LLM 抽取后可能既没有 connector，也没有 `source_app`，只保留内核生成的
  `author_agent` 或 `author_principal`。

因此问题同时影响来源展示、来源分布枚举和来源筛选，不是单一前端渲染缺陷。

## 决策

1. 新接入路径应优先由接入装配或宿主适配器显式写入 `source_app`。本地安装的
   `continuity_connectors` 继续写入 `source_app=<host>`；普通写入不从任意 Agent 名称
   猜测来源。
2. continuity 单条和批量写入都从已认证 connector 配置补充 `source_app`，覆盖调用方
   自报同名值，避免同一任务内来源口径分裂。
3. 本地 MCP 桥和 hook 在写入前从安装记录/安装策略显式附带 host；普通 `add` /
   `batch_add` 不再根据 Agent ID 格式推断来源。格式匹配不能证明安装身份，也不是新的
   第三方接入协议。
4. Portal 的 list/get/search 读取时统一解析来源：优先 `source_app`，其次
   `continuity_connector`、`author_agent`、`author_principal`。
5. 来源解析不依赖当前 `continuity_connectors` 登记，不从正文、标题、当前页面或任意
   自定义 Agent 名称猜测。`host-<16位小写十六进制>` 兼容解析集中在
   `control/application/source_attribution.py`，不进入通用安全身份模块。
6. 历史记录不改写底层 Markdown 或 `unit_json`；在返回授权快照时补入解析后的
   `source_app`。个人来源搜索与列表、详情使用同一套记录解析语义，只有精确命中的来源
   记录计入候选预算。

## 拒绝的方案

- **前端遇到空来源时填当前登录应用**：会把历史或跨 Agent 记录误归到当前应用。
- **只改 Portal 前端显示**：列表筛选项、来源分布和语义检索仍会漏记录。
- **批量迁移所有历史 unit_json 和 Markdown**：需要重写两个存储面，风险和回滚成本远高于
  读取时归一化。
- **从任意 Agent 名称截取前缀**：普通 Agent 标识没有安装身份语义，会产生错误归因。

## 验证

- continuity 单条写入从 connector 写入 `source_app`。
- continuity `batch_add` 同样从 connector 写入 `source_app`。
- 本地 MCP 和 hook 写入显式携带安装来源；普通未登记主体不会被 ID 格式误标。
- 历史 continuity 和普通派生记录在 Personal list/get/search 中解析并返回来源。
- Portal 来源筛选与语义检索使用同一解析结果，不依赖当前 connector 登记；精确命中的
  来源才计入候选预算。
- 定向 pytest、ruff check、py_compile、git diff --check 通过。

## 已知遗留

- 历史底层数据仍可能没有物理 `source_app`；原始存储导出不会自动改写。
- 不符合 `host-<16位小写十六进制>` 约定的旧 Agent 或 connector 保持未标注，不做猜测。
- 其他仍加载旧代码的常驻 Harness 需要在正常重启后使用新的写入归因逻辑。
