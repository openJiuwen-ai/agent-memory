# F11 — Elasticsearch 7.10.x 存量集群兼容（api_style 双路径）

**日期**：2026-12-08
**状态**：已实现（issue #387）
**影响域**：storage（`fulltext_impl` / `entity_impl` 的 elasticsearch 后端）

## 1. 背景与问题

实际场景存在大量 Elasticsearch **7.10.x 存量集群**（承载存量业务、短期无法升级
7.17/8.x），而本仓库 ES 后端此前仅支持 8.x 服务端，强制要求 8.x 导致无法接入。

技术根因两层：

1. **客户端硬阻断**：elasticsearch-py 8.x 客户端对每个响应做 product check
   （要求 `X-elastic-product: Elasticsearch` 响应头），该头由 ES 服务端 7.14+
   才发送——8.x 客户端连 7.10 在首次请求即抛 `UnsupportedProductError`。
2. **API 签名不兼容**：两个 ES 实现类的调用面全部为 8.x 客户端签名
   （`basic_auth=`、`search(query=, source=)`、`mget(ids=, source=)`、
   `bulk(operations=)`、`indices.create(mappings=, settings=)`、
   `put_mapping(properties=)`），7.x 客户端均不接受。

关键约束：elasticsearch-py 7.x 与 8.x 是**同名 PyPI 包的两个互斥大版本**，
同一 Python 环境只能装其一。

## 2. 决策

### D1 适配层落在 client 层，不复制 Store 类

新增内部模块 `jiuwen_memory/storage/_es_client.py`，提供低版本实现类
`Es7Client`（包装 elasticsearch-py 7.x `Elasticsearch`，**对外暴露与 8.x 客户端
相同的方法签名**，内部翻译为 7.x 调用面）与 `build_es_client`（按风格构造：
`8` 直接返回 8.x 官方客户端、`7` 包 `Es7Client`）。两个 Store
（`ElasticsearchFulltextStore` / `ElasticsearchEntityStore`）的**业务逻辑
（DSL 编译、scope 隔离、bulk 脚本、响应解析）保持单份**，只把 `client`
property 的构造改经 `build_es_client`——行为等价由"同一份业务代码 +
调用面翻译"结构性保证。

### D2 7.17 客户端基线 + 依赖范围放宽

deploy 依赖 `elasticsearch>=8,<9` → `elasticsearch>=7.17,<9`。7.17 是 7.x 线
终版（bug 修复最全），连 7.10 服务端属官方认可的大版本内错配；默认 pip 解析
仍取 8.x（range 内最高），8.x 用户依赖解析结果不变。**承诺范围 7.10+**：
7.0~7.9 未验证不承诺（7.x 全程 REST API 冻结，理论上大概率可用，需要时加
镜像跑集成矩阵即可扩展）。7.17 客户端 product check 走 `GET /` body 的
tagline 回退（7.10 正常返回 `You Know, for Search`），已实证通过。

### D3 api_style 路由：`auto | 7 | 8`，缺省默认 `"8"`，显式 `auto` 才探测

fulltext_store / entity_store 的 elasticsearch 后端接受配置 `api_style`
（**缺省默认 `"8"`，不探测、装配零网络依赖**）：

- **缺省/显式 `7`/`8`**：信任声明，不做服务端探测——声明即"我知道我的
  集群版本"；缺省等价于声明 8（存量 8.x 用户不配置时行为与本特性之前
  完全一致，不引入"装配期 ES 必须可达"的新启动约束）；
- **显式 `auto`**：装配期用 **httpx** 按序探测各 host 的 `GET /` 读
  `version.number` 大版本（`7 ≤ v < 8` → 7，`>=8` → 8；**`<7` 显式报错**
  ——ES 6.x 与 OpenSearch 等兼容服务不被静默路由，评审修复）。探测必须
  独立于 elasticsearch-py——任何客户端都有 product check 偏倚（8.x 对
  7.10 直接拒绝），这是"先用某个客户端探测"方案鸡生蛋问题的唯一解法。
  探测失败（不可达/无版本信息）抛 `BackendError`，不静默选默认；
- **校验**：`verify_client_major_version` 校验已装客户端大版本与所选风格
  一致，不一致装配期 fail-fast，报错文案同时覆盖两种成因（按指引重装
  客户端 / 将 `api_style` 配置为与集群匹配的值——7.10 集群装了 7.17
  未配置时，"重装 8.x"是误导方向）。装错大版本无静默回退路径。

**默认值取舍（评审修订，2026-12-09）**：初版默认 `auto` 让所有不配置的
用户（含存量 8.x 大多数）被动获得"装配期 ES 必须可达 + httpx 必须已装"
的新启动约束——滚动发布时 ES 未就绪会让记忆服务整体装配失败。改为默认
`"8"`：存量用户零变化；7.10 用户本就需要显式安装 7.17 客户端（一次显式
动作），多配一行 `api_style` 不构成实质门槛。探测成为 opt-in。

风格是实例装配期属性；fulltext 的 ConfigSource 晚绑定重建 client 时沿用
已定风格（"同实例换地址"语义，不跨大版本重评估）。

### D4 7.x 调用面翻译表（Es7Client 全部差异面，含实现期修正）

| 对外（8.x 签名） | Es7Client 内部翻译（7.x） |
|---|---|
| `Elasticsearch(basic_auth=(u,p))` | `Elasticsearch(http_auth=(u,p))`（`api_key` 字符串两版同形透传） |
| `search(query=, size=, source=, from_=, track_total_hits=, sort=, routing=)` | `search(routing=, body={"query":…, "size":…, "_source":…, "from":…, "track_total_hits":…, "sort":…})`；`source=`/`_source=` 参数名归一到 body `_source` |
| `mget(ids=, source=)` | `mget(body={"ids": …})` + query 参数：布尔 `_source` → `_source`、字段列表 → `_source_includes`（**7.10 的 mget body 只认 `docs`/`ids`，顶层 `_source` 直接 parsing_exception**——实现期实测发现，规划期误判为 body 内字段） |
| `bulk(operations=list, refresh=, routing=)` | `bulk(body=NDJSON 字符串, refresh=, routing=)`，NDJSON 自行组装（7.x 对 list body 的序列化跨补丁版本不一致，显式字符串完全确定） |
| `indices.create(mappings=, settings=)` | `indices.create(body={"mappings":…, "settings":…})`（7.17 对 body= 发 DeprecationWarning，属官方兼容路径） |
| `indices.put_mapping(properties=)` | `indices.put_mapping(body={"properties":…})` |
| `indices.analyze(field=, text=)` | `indices.analyze(body={"field":…, "text":…})`（**7.x 不接受 field/text 顶层参数**——实现期实测发现，规划期误判为可直接透传） |

直接透传（两版签名一致）：`indices.exists / refresh / get_mapping / delete`、
`ping`。响应对象 7.17 返回 plain dict、8.x 返回 `ObjectApiResponse`（dict
子类），现有代码统一按 dict 消费，无需改动。

### D5 验证策略（三层）

- **单测**：fake 内层客户端断言翻译正确性（body 形状 / NDJSON / query 参数
  / 认证映射）；httpx `MockTransport` 断言探测行为；风格解析与版本校验的
  分支矩阵。**单测显式声明 `api_style: "8"` 且 fake 模块带 `__version__`**
  ——mock 环境不依赖网络探测与真实客户端版本（这是引入装配期探测后单测
  适配的统一原则，见 §4）。
- **集成**（双容器矩阵）：本机 Docker ES 7.10.2 与 8.13.4 各起容器，
  `AGENT_MEMORY_TEST_ES_HOSTS` 指向对应端口，fulltext 全集在两版本各跑一遍
  （7.10 侧 `AGENT_MEMORY_TEST_ES_API_STYLE=7` 直传 + builder 用例覆盖 auto
  探测）；entity 后端此前无 ES 集成用例，本次新增
  `tests/integration/storage/test_integration_entity.py`（hash 查询 / bulk
  LINK-UNLINK 生命周期 / 幂等容忍 / scope 隔离 / builder auto 冒烟）。
- **端到端**：以本地真实后端配置（PG+pgvector 真源 + 三个
  ES 命名 fulltext 实例 + 临时 entity 段），hosts 指向 7.10 容器，
  `scripts/run-server.sh` 真实装配启动，覆盖 配置加载 → 装配期探测路由
  （日志实证 `api_style auto 探测到服务端大版本 7 → 走 7 路径`）→ LLM →
  PG 真源 → ES 7.10 索引 → 关键词召回全链路。

### D6 文档落点

配置契约归 `docs/zh/API文档/storage.md`（参数表登记 `api_style`）；操作
流程归 `docs/zh/安装指导/SDK部署.md`（7.10 接入小节）；容器化部署文档不动
（compose 默认 8.13.4，与存量集群接入无关）。

## 3. 拒绝的方案

- **复制整份 `Elasticsearch7FulltextStore` / `Elasticsearch7EntityStore`**：
  约 1400 行业务代码双份，scope/FilterExpr/bulk 脚本的行为漂移要靠双份测试
  矩阵兜住；7/8 的差异根本不在业务逻辑层。
- **monkey-patch 关闭 8.x 客户端 product check**：非官方内部行为依赖，
  客户端升级即碎，治标不治本。
- **沿用 pymilvus 式"运行时能力探测 + 回退"**（见
  `vector_impl/milvus_vector.py` 的 `_resolve_index_state_fallback`）：
  该模式前提是同一个库只装一份、差异只是 API 行为；ES 7/8 是互斥大版本
  "试 8 失败回退 7"不成立（没装的库永远调不到），且阻断在握手层而非参数级
  软差异。本设计保留其"探测已装客户端版本"组成件，探测结果改为装配期
  fail-fast（无路可换）。
- **自研 httpx REST 客户端（B' 形态）**：对外 duck-typing 模仿 8.x 签名、
  内部直发 REST，用户零换装、pyproject 零改动。优点真实（装错循环彻底
  消失），但否决于**正确性归属**：自研客户端无官方背书，协议细节与 HTTP
  边缘行为验证负担自担。维护方决策（2026-12-08）：宁可让 7.10 用户承担
  一次性换装指引成本，不自研客户端层。架构留有回退余地——适配器与自研
  引擎对外签名可做成相同，将来重评估只需替换 client 层内部实现。
- **统一降级到 7.17 客户端一套代码支持两端**：8.x 用户被动降客户端、丢失
  8.x 客户端能力，将来升 8 又要改回。

## 4. 实现纪要（与规划的差异）

- **D4 两处翻译表修正**（见上表加粗）：`indices.analyze` 的 field/text 与
  `mget` 的 `_source` 在 7.x/7.10 的真实接受面与规划判断不同，均已按
  双容器实测修正，并回写 design.md 与 `_es_client` 单测。
- **单测适配原则**：引入装配期 auto 探测后，"builder 装配不连网"的旧前提
  改变——受影响单测（test_backend_preload / test_ssl_config /
  test_entity_port）统一按"显式 `api_style: "8"` + fake 模块带
  `__version__`"适配：mock 环境显式声明风格、不依赖网络探测与真实安装的
  客户端版本。
- **评审修复（2026-12-09，PR review）**：探测请求携带已配置凭据（basic
  `("user","pass")` / api_key 字符串）并对 401/403 给出安全集群专用指引
  （是否已带凭据分别提示，均指向显式 `api_style` 逃生门）；探测按序尝试
  全部 hosts（原仅取 hosts[0]，与客户端多 host 轮询语义对齐）；修正 S06
  关联列表误改的上游 F10 引用（批量 F10→F11 替换的误伤）；S06 明确
  auto 探测为装配期唯一例外网络调用、显式风格可消除（对齐既有「客户端
  连接首次使用时建立」的惰性语义）。
- **评审修复二（2026-12-09）**：api_key 探测认证头改为 ES 协议
  Authorization: ApiKey <token> 并对字符串 key 原样透传（原实现用
  自定义 ApiKey 头 + 多做一层 base64，与 elasticsearch-py 客户端
  _get_api_key_header_val 的约定不符——启用安全 + api_key 的集群
  探测必 401 且报错误导排查方向）；单测 handler 改按 ES 认证语义校验
  （原 mock 只断言头存在，把 bug 固化成绿色）。真实安全集群（7.10
  trial license + 真实 api_key）探测与全链路实证通过。
- **评审修复三（2026-12-09）**：(1) `api_style` 缺省默认由 `auto` 改为
  `"8"`（D3 修订——存量 8.x 用户不配置时保持装配零网络，滚动发布不再
  依赖 ES 先行可达；7.10 用户显式配置，反正需显式装客户端）；
  (2) auto 探测到 major < 7 显式报"不支持的 Elasticsearch 版本"（ES 6.x
  能过 tagline product check 但 REST 语义不兼容、OpenSearch 探测后会被
  客户端 product check 拒——两者此前均被静默路由到 7 路径）；
  (3) verify 错配报错文案补"配置 api_style 匹配集群"成因指引（7.10 集群
  装了 7.17 未配置时，原文案只给"重装 8.x 客户端"的误导方向）；
  (4) 集成 fixture 在 health 前先做客户端版本校验，错配 fail 而非被
  `except Exception → skip` 吞掉（§6.5）。端到端入口为本地自备的真实
  后端配置（含密钥不入库），复现需自建等价配置。
- 集成测试 fixture 增加 `AGENT_MEMORY_TEST_ES_API_STYLE` 环境变量（默认
  `"8"`），7.10 矩阵设 `7`；新增 builder 路径用例覆盖 auto 探测装配。

## 5. 验证基线

双容器矩阵（2026-12-08，客户端 elasticsearch-py 7.17.13 / 8.19.3）：

| 矩阵 | 结果 |
|---|---|
| 原始代码（基线）+ 8.13.4 + 8.x 客户端 | 4 failed / 17 passed（见已知遗留） |
| 本变更 + 8.13.4 + 8.x 客户端 | **同 4 failed**（零新失败，8.x 路径零回归） |
| 本变更 + 7.10.2 + 7.17 客户端（api_style=7 + auto） | **同 4 failed / 21 passed**（含新增 auto/entity 用例） |

两个版本的失败集合完全一致（见已知遗留 §6.1）——含失败行为在内 7.x 路径
与 8.x 路径等价。端到端（§2 D5 第三层）全链路通过。

## 6. 已知遗留

1. **4 个 metadata 过滤集成用例为存量失败**（`test_ft_metadata_filters` /
   `test_ft_distinguishes_scalar_equality_from_array_membership` /
   `test_ft_exact_match_multiword_keyword` /
   `test_ft_int_written_first_does_not_truncate_later_float`）：查询侧经
   `filter_field_metadata_key` 把裸 key 归一到 `user_metadata` 命名空间，而
   测试写入裸 key（`metadata.color`），写入/查询两侧 key 归一不一致——
   **在 8.13 + 原始代码上同样失败**（与本变更无关，7.x/8.x 路径行为一致）。
   待后续变更统一两侧归一语义后恢复。
2. **晚绑定换 hosts 不跨大版本**：fulltext 的 ConfigSource 晚绑定沿用
   "同实例换地址"语义，风格不随晚绑定重评估；跨大版本切换走重新装配。
3. **entity 的 ES 地址构造期固定**（既有约束，未变）。
4. 7.0~7.9 服务端未验证不承诺（需要时补镜像跑矩阵）。
5. **直传构造不触发客户端版本校验**（校验只在 builder 装配路径）：直传
   api_style 缺省 "8" 且环境装的是 7.17 客户端时，失败发生在**首次使用**
   且响亮但**不指向版本错配**——安全集群在 _ensure_index 的
   indices.exists（签名兼容的透传方法）即发真实请求得 401（basic_auth
   等 8.x 构造参数被 7.17 的 **kwargs 吞掉、认证丢失）；无认证集群
   exists 通过后在 create(mappings=) / search(query=) 处对 7.17 直接
   TypeError。集成 fixture 曾以 except Exception → skip 吞掉该失败
   （本机装 7.17 时 ES 集成组整体静默跳过、可能掩盖回归），已改为
   health 前先做版本校验 fail-fast。直传是测试/手工白盒路径，7.10 集群
   请显式 api_style="7" 或经 builder 装配（端到端实测发现，2026-12-09）。
