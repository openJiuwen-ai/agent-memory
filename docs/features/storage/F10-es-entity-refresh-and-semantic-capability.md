# F10 — EntityStore 语义检索能力声明与 ES 实体索引配置治理

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-08 |
| 影响范围 | `jiuwen_memory/storage/entity_store.py`，`jiuwen_memory/storage/entity_impl/`，`jiuwen_memory/construction/index_builder_impl/entity_index_builder.py`，`docs/specs/S06-storage.md`，`jiuwen_memory/storage/AGENTS.md`，`docs/{zh,en}/API*/storage.md` |
| 测试基线 | 单测 126 passed（`test_entity_contract`/`test_entity_port`/`test_shard_routed_entity`/`test_entity_linker`/`test_hybrid_entity_wiring`/`test_storage_routing`）；真实 ES 集成测试 `test_integration_entity.py` 4 skipped（本地无 `elasticsearch` 依赖及 ES 实例，未在本地完成真实服务端实测） |
| Refs | #394 |

## 背景

1. **高并发写入下 ES 实体索引 `refresh="wait_for"` 延迟高**：
   - `ElasticsearchEntityStore.execute_operations` 为保证实体写入后可立即被 `find_by_entity_text_hash` / `find_by_linked_memory_id` 查到，固定使用 `refresh="wait_for"`。
   - 索引创建时未暴露 `refresh_interval` 配置（沿用 ES 默认 `1s`），导致每次写入最多等待 ~1s；同时 `number_of_replicas` 在工厂与构造函数中经 `or 1` 回落，单节点评测或轻量部署显式配置 `number_of_replicas: 0` 时被静默改回 `1`。
2. **hash-only 实体后端触发冗余 Embedding 计算**：
   - `ElasticsearchEntityStore` 已于 2026-08-12 退化为 hash-only（`search()` 直接抛 `UnsupportedCapabilityError`），但 `EntityLinkService._semantic_lookup()` 无法提前感知后端是否支持语义检索，仍为每个未精确命中的实体先调一次 `embedder.embed()`，再调 `search()` 捕获异常降级。
3. **`UNLINK_UPDATE` 混批响应下标错位**：
   - `ElasticsearchEntityStore.execute_operations` 的 `UNLINK_UPDATE` 分支漏写了 `action_meta.append((op.record.id, False))`，当与 `DELETE` 等其他操作混批时，`items` 与 `action_meta` 下标偏移，`404` 容忍标志错位。

## 决策

### 1. `EntityStore.supports_semantic_search` 公共能力契约

- **基类默认 `True`（向后兼容优先）**：
  - `EntityStore.supports_semantic_search` 只读属性默认返回 `True`，确保未覆写该属性的既有实现及第三方插件不改变原有语义检索行为；仅明确为 hash-only 的后端（如 `ElasticsearchEntityStore`）覆写为 `False`。
  - `LegacyEntityStoreAdapter` 透传底层 `getattr(self._legacy, "supports_semantic_search", True)`，使兼容层与新契约一致。
- **分片包装层采用全局能力交集并在 `search()` 入口统一拒绝（遵守 S09 §6）**：
  - `ShardRoutedEntityStore.supports_semantic_search` 对全部分片取 `all(...)` 交集（任意分片不支持即声明为 `False`）。
  - 为严格满足 S09 §6「声明与执行一致：未声明的能力应返回统一的不支持错误」，`ShardRoutedEntityStore.search()` 在入口处即校验 `if not self.supports_semantic_search`，统一抛出 `UnsupportedCapabilityError`，即使调用方通过 `shards` 将查询收窄到单个内存分片也不放行局部执行，避免形成「能力声明为 False、部分调用却成功、部分抛错」的分裂语义。
- **动态路由代理与 S09 §6「实例能力稳定」的关系**：
  - S09 §6 要求**单个物理插件实例**的能力集合在其生命周期内保持稳定，不得通过动态增删能力来掩盖瞬时故障。`InMemoryEntityStore`（恒 `True`）、`ElasticsearchEntityStore`（恒 `False`）及固定拓扑的 `ShardRoutedEntityStore` 均严格满足该不变量。
  - `RoutingStoreManager` 暴露的是**配置驱动的目标切换代理**，并非单个物理后端发生故障降级；当配置切换活动目标（如由 `elasticsearch` 切换至 `memory`）时，代理转发的 `supports_semantic_search` 真实反映当前活动目标实例的稳定能力。
  - 因此消费方 `EntityLinkService._semantic_lookup()` 每次按需读取该属性而不将其缓存在构造期，在 hash-only 目标下实现零次冗余 `embed()` 调用，并在路由切换后立即恢复语义检索。

### 2. `ElasticsearchEntityStore` 索引配置与校验边界

- **保留 `refresh="wait_for"`，开放可配置 `refresh_interval`**：
  - 默认 `refresh_interval=None`（或空串 / `${VAR:-}` 展开为空），建索引时不传该字段，完全沿用 ES 服务端默认 `1s`，生产零行为变化。
  - 仅接受 ASCII 正时长字符串（`^([1-9][0-9]*)(ms|s|m|h)$`，忽略首尾空白与大小写），明确拒绝 `"-1"`、`"0ms"`、小数、Unicode 数字（如全角数字）及非字符串类型。
  - 结合 `refresh="wait_for"` 与客户端 `request_timeout`（默认 `10s`，非有限数如 `inf` 回落 `10s`），构造期强制校验 `refresh_interval < request_timeout`，防止较长 `refresh_interval` 导致每次写入阻塞至超时失败。
- **整型参数统一解析与存量兼容**：
  - `_parse_int_setting` 统一处理 `list_limit`、`number_of_shards`、`number_of_replicas`，支持 YAML `${VAR:-0}` 展开后的十进制字符串与空串回落，拒绝布尔、小数、负数与非法字符串。
  - `number_of_replicas` 设 `minimum=0, zero_as_default=False` 精确透传 `0`（支持单节点关闭副本）；`list_limit` 与 `number_of_shards` 设 `minimum=1, zero_as_default=True`，保留历史传 `0` / `"0"` 回落默认值（`10000` / `32`）的兼容语义，不破坏存量配置。
- **修复 `UNLINK_UPDATE` 的 `action_meta` 记账**：
  - `UNLINK_UPDATE` 分支补齐 `action_meta.append((op.record.id, False))`，确保与 `DELETE`（`tolerant=True`）等操作混批时结果对齐，且 `UNLINK_UPDATE` 的 `404` 记入 `failed_ids` 不被静默吞掉。

## 拒绝的方案

1. **改用 `refresh="false"` + 确定性实体 ID + `409 → LINK` 状态机**：
   - 在 `refresh="false"` 下近实时读不可见，会引发 `update()` 丢链接、`delete → add` 复活旧链接、以及 `split` 分片 `_physical_exists` 探针误判丢链接等跨组件状态机漏洞，改动面大且风险高，因此放弃。保留 `wait_for` + 短 `refresh_interval`（如评测配 `100ms` + `number_of_replicas: 0`）以极小改动拿到绝大部分写入提速且不牺牲写后立即可见性。
2. **在本 PR 中引入全新 `RedisEntityStore` 后端**：
   - 新增存储插件需同步覆盖 S06/S09 契约、分片搬迁、部署与配置白名单，接入面远大于本次优化目标，留待后续独立特性评估。
3. **`ShardRoutedEntityStore` 允许按分片局部放行 `search()`**：
   - 若混合分片声明 `supports_semantic_search=False` 却允许对部分分片执行 `search()`，会违背 S09 §6 能力声明与执行一致的要求；且按分片查询能力需要额外的 per-shard capability 协议，当前并无混布单分片向量查询需求，故采用全局交集 + 统一拒绝。
4. **`EntityStore.supports_semantic_search` 默认设为 `False`**：
   - 会导致未同步覆写该属性的现有第三方向量实体存储被静默跳过语义归并，破坏向后兼容，故保持默认 `True`。

## 验证

- **单元测试**：
  - `tests/unit/storage/test_entity_contract.py`：拆分为独立用例与参数化校验，覆盖默认/自定义索引 settings、`${VAR}` 环境变量展开、`list_limit`/`number_of_shards` 历史 `0` 回落与 `number_of_replicas=0` 透传、非法 `refresh_interval`（含 Unicode 数字与 `inf` 超时上界）与非法整型拒绝、全链路 `supports_semantic_search` 透传、混合分片声明与 `search()` 统一抛 `UnsupportedCapabilityError` 一致性、`UNLINK_UPDATE`/`DELETE` 混批顺序与 `404` 容忍语义。
  - `tests/unit/construction/test_entity_linker.py`：覆盖 hash-only 短路零 `embed()` 及真实 `RoutingStoreManager` + `DictConfigSource` 动态切换 `EntityLinkService` 的端到端验证。
- **真实 ES 集成测试**：
  - `tests/integration/storage/test_integration_entity.py`：覆盖真实 ES 索引 `settings`（`refresh_interval`、`number_of_shards`、`number_of_replicas=0`）、`wait_for` 写后立即可见性，以及 `UNLINK_UPDATE` / `DELETE`（含 404）真实服务端混批返回（环境无可达 ES 时自动 `skip`）。
- **静态检查**：`ruff check` 与 openLiBing CodeCheck 本地增量预检 0 问题。

## 已知遗留

- `refresh_interval` 仅在首次创建索引时生效；已存在的历史索引不会自动执行 `indices.put_settings` 热更新，如需调整已有索引需由运维显式更新索引设置或重建索引。
- 若未来需要支持「同一分片组内部分分片具备语义检索能力并按 `shards` 局部放行」，应单独设计 per-shard capability 契约并同步更新 S06 / F09，不在本特性中隐式放开。
