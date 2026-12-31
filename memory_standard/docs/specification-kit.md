# Specification Kit

## 输入与输出

`mp spec` 读取 `--source docs/standard` 的 Markdown 源目录，只读不改正文。
本页命令从 `memory_standard/` 目录执行，`--source docs/standard` 即本目录的
`docs/standard/`。`mp` 需要先执行
`python -m pip install -e ".[dev]"`，未安装时请将 `mp` 替换为
`python -m memory_protocol`（本仓库可用 `../.venv/bin/python -m memory_protocol`）。
结构识别支持中文/英文混排标题、GitHub 风格本地锚点、条款定义、用例行和代码围栏。
围栏内的伪定义和伪引用不会进入索引。

```bash
mp spec lint --source docs/standard
mp spec validate-examples --source docs/standard --json
mp spec coverage --source docs/standard
```

- `lint`：重复条款/用例、悬空条款引用、用例指向缺失条款、坏本地文件/锚点、未闭合围栏。
- `validate-examples`：严格 JSON（拒绝重复键与非 JSON 常量）、03 章请求/响应配对、
  JSON-RPC id、`result`/`error` 互斥、initialize 与 README 版本一致。
  `jsonc` 和 `yaml`/`yml` 明确列入 `skipped`，不冒充已校验。
- `coverage`：逐条款路径、行、章节、同编号用例和待核对项；
  并明确提示“编号匹配不是实际覆盖率”。

真实 `2026-12-25` 草案当前复核：125 个条款定义、74 个主用例、11 个 `json` 围栏；
`jsonc` 和 `yaml` 各 1 个显式跳过。数字来自当次解析，不在程序中硬编码。

## Schema 与对象校验

Schema 为 JSON Schema 2020-12，分为 `memory-object`、`tombstone`、四类
request/response、`rpc-error`、`rpc-request`、`rpc-response`、
`platform-profile`、`implementation-declaration`、`report`、`export-manifest`、
`sync-record`、同步/迁移交换配置与 `vocabulary`。

```bash
mp spec validate --kind initialize-response --document response.json \
  --capability sync --json
mp spec validate-examples --package memory_protocol/assets/specification/2026-12-25 --json
```

关键语义：

- 持久对象和请求分开表达；Host 填写字段在 Client 写入项中不会变成必填要求。
- `write-request` 在 item 边界故意宽松；每个 item 单独套 `write-item`。
  非法 item 返回位置对应的 `invalid_params`，不会把整个合法混合批次拒绝。
- `initialize-response` 的必填字段由 Schema 检查；`sync_max_seconds` 由能力上下文检查：
  声明 sync 时必须为正整数，未声明 sync 时必须省略。
- 报告为 `pass` 要求非空、`selection=full`、所有适用项 pass；部分运行永远不能整体 pass。

校验输出包含 JSON Pointer、错误原因及结构诊断；结构合法不代表授权、身份、
前置状态或证据成立。

## 规范包

```bash
mp spec build --source docs/standard --output <dir>
mp spec verify-package --package <dir> --json
mp spec diff --old <old> --new <new> --json
```

- `build` 从源正文、内置 Schema/词表/示例、义务表和向量生成确定性包；
  默认只能是 `draft`。`--status stable` 会被拒绝，避免没有发布验收证据时误发稳定版。
- `manifest.json` 记录协议版本、工具版本、状态及每个文件的路径、SHA-256、字节数；
  `manifest.sha256` 是清单自身摘要（清单不把自己列入 `files`）。
- `verify-package` 检查清单、自身摘要、缺失/多余文件、文件散列、Schema 自校验和示例预期。
- `diff` 分字段、必填、枚举、默认、约束和其他义务/向量变化，分别给出
  `old_client_new_host` 与 `new_client_old_host` 的 `requires_retest`。
  相同协议版本有变化时标为 `same_version_mutation`，要求发布新版本。

## 义务覆盖

`obligations-2026-12-25.json` 为每个可独立判定动作记录：

`obligation`（稳定 slug）、`clause`、`subject`、`strength`、`roles`、`bindings`、
`requires_capabilities`、前置状态、输入、观察点、判据原文、预期/允许结果、
禁止副作用、验证方法、证据来源、`cases` 与源文件位置。

`PR-02` 固定拆为 Host 拒绝不支持版本、Client 有共同版本重试、Client 无交集终止三行；
`PR-17` 拆为响应字段、limits 默认值、sync 期限三行。其他条款至少一行，
多对多关联由 `cases` 数组表达，不靠编号前缀推断。

```bash
mp spec obligations --source docs/standard \
  --package memory_protocol/assets/specification/2026-12-25
mp spec coverage --source docs/standard \
  --package memory_protocol/assets/specification/2026-12-25 --json
```

义务标识必须是 `^[a-z][a-z0-9]*(-[a-z0-9]+)*$`，同一条款内/全局均唯一。
没有标准同编号用例的 64 个条款声明的补充用例是 `T-<clause>-1`；它们是**补充声明**，
不是第 07 章原有 74 个必测用例，也不是通过证据。

## 已知边界

义务表是工具作者根据正文生成的结构化草案，不是标准发布方批准的稳定发布覆盖；
`spec build --status stable` 故意未开放。语义行为、强制保护、证据审查和跨实现矩阵
不能由 Schema 校验或编号匹配代替。
