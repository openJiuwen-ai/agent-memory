# F12 — HTTP OpenAPI 契约：机械派生与版本承诺

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-29 |
| 影响范围 | `jiuwen_memory_entry/core/openapi_contract.py`（新增）、`jiuwen_memory_entry/http_server/__main__.py`、`docs/specs/S12-http-access-contract.md`（新增） |
| 测试基线 | `tests/unit/jiuwen_memory_entry/test_openapi_contract.py` 10 例全绿；`tests/unit/jiuwen_memory_entry/` 回归全绿 |
| 关联 | [F05](F05-http-memory-api-alignment.md)（对齐设计）、[F11](F11-http-serving-hardening.md)（服务硬化）、[F07](F07-access-surface-error-semantics.md)（错误语义）；业界对照见 `docs/design/competitor_serving_analysis.md` |

## 背景

2026-11-29 业界对照确认：OpenAPI 自描述（`/docs`、`/openapi.json`）+ 生成 SDK 是
mem0 / MemOS / OpenViking / Letta / Zep 的共同交付形态；本仓库 48 个公开方法的 HTTP
契约此前只存在于 Python 签名反射中，外部消费者不可见。三专家会诊 + 反方复核把
「OpenAPI 发布 + 版本化承诺」提前进商用 GA 门（C3-lite）：试点 30 天验收期间客户
集成不能锚定在未文档化契约上，之后任何契约变更都砸首批集成者。

## 决策

1. **单一事实来源**：`openapi_contract.build_document()` 与 `api_contract` 共用
   `method_contract()`（签名 + `get_type_hints`），schema 分支与 `_decode` 解码分支
   一一对应；单测锁定「方法集 ↔ 路径集」相等。新增公开方法时契约机械更新，无需
   手工维护 spec。
2. **响应面刻意宽松**：200 响应给空 schema——`to_jsonable` 的过滤语义（跳 `_` 前缀
   与异常字段、set 按 repr 排序）不可从返回类型反推，强行反推会产出说谎的文档
   （SRE 可行性核查结论）。错误 envelope 统一描述为 `ErrorEnvelope` 组件。
3. **envelope 本期不动**：维持原样序列化 + 稳定错误名（OpenViking 式
   `{status, result}` 外壳是破坏性变更，换不来运维收益——三方会诊一致）。
4. **版本化承诺固化**（S12 不变量 4）：`/v1` 冻结至 1.0、N-1 ≥6 个月、
   `Deprecation`/`Sunset` 头 + 公告双通道。
5. **配置动词显式定义**：`read_config`/`save_config` 不是 MemoryAPI 方法、无签名可
   派生——字段集取自 `invoke_configuration` 的显式校验，类型宽松。
6. **无认证只读**：`/openapi.json` 进程内构建一次缓存；文档不含示例密钥。
7. **管理端点入档**：`/v1/admin/keys`（C4a）与运维端点（F11）进同一文档。

### 已知降级（记录在案，非隐瞒）

- `Any`/未知类注解 → free-form（对应 `_decode` 的 isinstance 兜底分支）；
- 自引用类型别名与环形 dataclass（如记忆树节点）→ 该类型降级 free-form
  （`get_type_hints` 会无限递归展开，无法静态展开）；
- `dict` 键恒按字符串（OpenAPI 对象键语义）；非字符串键解码行为仍以实现为准；
- 定长 `tuple` 用 `prefixItems` 表达，弱于实现的逐位置校验。

## 拒绝的方案

- **手工维护 OpenAPI spec 文件**：与 50 个方法的签名必然漂移——本仓库最初对外
  文档宣称 38 个方法、实际 48 个，就是手工契约漂移的实证。
- **从 `to_jsonable` 反推响应 schema**：过滤语义无法静态表达，产出说谎文档。
- **包 `{status, result}` 外壳**：破坏全部既有消费者，收益为零（见决策 3）。
- **迁 REST 资源化路径**：`POST /v1/<方法名>` 是 F05 既定决策，客户要稳定承诺。

## 验证

- `test_openapi_contract.py`：文档结构、50 路径全覆盖、`add` 字段/类型映射
  （含 `tags: list[str] | None` 的 anyOf）、`search.top_k` integer、保留字段零泄漏
  （管理端点的载荷 `actor` 除外——那是目标主体声明）、envelope 组件、运维/管理
  端点入档、响应宽松、端点服务缓存文档。
- `tests/unit/jiuwen_memory_entry/` 回归全绿；ruff 干净。

## 已知遗留

- Python SDK 生成（openapi-python-client 或等价物）属 OpenAPI+SDK 里程碑，本期不含。
- MCP 工具契约（38 工具）不在本文档；MCP 面契约由 `test_mcp.py` 锁定。
- `Sunset`/`Deprecation` 头当前无触发场景（尚无弃用方法），首个弃用发生时落地。
- 管理端点枚举无分页（试点量级 key 数有限；量大随 HA/redis target 立项补）。
