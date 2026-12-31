# Memory Protocol Tooling

这是本目录 [`docs/standard/`](docs/standard/) 中 **2026-12-25 记忆互通标准草案** 的独立开源配套工具项目。
它不依赖、也不修改 Jiuwen Memory 内核，可用自己的记忆引擎实现标准服务。

工具版本为 `0.1.0`，协议版本为 `2026-12-25`；两者分别记录。当前规范包是 **draft**，
不表示标准已发布稳定版，也不表示任何实现已获得全量合规或生态接入结论。
当前只能表述为“工具与参考实现通过本地测试”，不能表述为“标准已通过 CF-07
独立互操作验收”。

## 六个逻辑模块

| 模块 | 目录 | 用途 | 文档 |
|---|---|---|---|
| Specification Kit | `memory_protocol/specification/` | 正文检查、示例预检、Schema、义务覆盖、规范包、版本差异 | [规范工具包](docs/specification-kit.md) |
| Protocol SDK | `memory_protocol/sdk/` | Python Client/Host 接口、HTTPS 传输、校验诊断 | [Python SDK](docs/sdk.md) |
| Reference Host | `memory_protocol/reference/` | 可重置 Reference Host、示例 Client、HTTPS、TLS、同步/迁移/示例适配 | [Reference Host](docs/reference-host.md) |
| Inspector | `memory_protocol/inspector/` | 本地交互界面、真实请求调试、隔离模拟、场景时间线、脱敏导出 | [Inspector](docs/inspector.md) |
| Conformance Suite | `memory_protocol/conformance/` | 独立原始报文驱动、场景执行、断言、四态汇总和报告 | [一致性套件](docs/conformance.md) |
| Ecosystem Validator | `memory_protocol/ecosystem/` | 平台规范与实现声明配对、报告与平台对端证据核验 | [生态验证器](docs/ecosystem-validator.md) |

平台绑定适配位于 `memory_protocol/bindings/`，第二套互测实现位于
`memory_protocol/independent/`。外部条件与未验证事项集中在
[未验证事项](docs/unverified-and-external-dependencies.md)。

## 安装与运行

要求 Python 3.11+。项目使用标准 `pyproject.toml`，先从仓库根目录进入本目录再安装：

```bash
cd memory_standard
python -m pip install -e ".[dev]"
python -m memory_protocol --help
# 安装后也可直接使用 console script：mp --help
```

也可以不安装，直接在项目目录执行 `python -m memory_protocol`。本文命令均从
`memory_standard/` 目录执行；`--source docs/standard` 指本目录的
`docs/standard/`。当前工作区的 `.venv` 未安装本项目的 console script，`mp` 不存在；
未安装时请在 `memory_standard/` 下使用 `../.venv/bin/python -m memory_protocol`。

运行时依赖是 `jsonschema`、`cryptography`；测试/开发依赖为 `pytest`、`ruff`、
`PyYAML`。PyYAML 仅用于支持可选 YAML 输入，JSON 是规范包和测试向量的唯一必需格式。

统一 CLI 的退出码：

| 退出码 | 含义 |
|---|---|
| `0` | 命令成功；对校验/判定命令表示被问的问题为真或通过 |
| `1` | 发现反例、差异、结构错误或要求的负例未出现 |
| `2` | 参数、文件、JSON 或运行错误 |
| `3` | 结论为未验证（例如生态报告缺平台对端证据） |

`--json` 输出机器可读结果。全局 `--json` 或叶子命令上的 `--json` 均可。
错误定位含文件、行号、列号或 JSON Pointer。

## 最小快速开始

```bash
# 标准正文只读检查；实际结果不写回本目录 docs/standard
python -m memory_protocol spec lint --source docs/standard
python -m memory_protocol spec validate-examples --source docs/standard
python -m memory_protocol spec coverage --source docs/standard

# 构建规范包并校验清单、Schema、示例和摘要
python -m memory_protocol spec build \
  --source docs/standard --output memory_protocol/assets/specification/2026-12-25
python -m memory_protocol spec verify-package \
  --package memory_protocol/assets/specification/2026-12-25
python -m memory_protocol spec obligations \
  --source docs/standard --package memory_protocol/assets/specification/2026-12-25

# 核心 12 项跨应用验收的 16 步可执行场景
python -m memory_protocol conformance run-core \
  --output .local/reports/core-shared

# T-BH-11-1 离线修订/墓碑同步证据
python -m memory_protocol conformance run-sync --output .local/reports/d1-sync

# CF-07 C1/C2/D × H1/H2 六组合矩阵
python -m memory_protocol conformance run-matrix \
  --output .local/reports/d2-release
```

`conformance run-core` 的报告为 `selection=partial`、`status=unverified` 是
CF-04 的正确结果：场景范围 `scope_status=pass`，但不能据此声称完整实现合规。

## Inspector

```bash
python -m memory_protocol inspector serve --port 8765
```

终端打印的 URL 带一次随机本地 API token。浏览器中可：

- 在真实 HTTPS 连接中持久化一个当前身份，发送四个核心方法，写入/遗忘前确认；
- 在隔离模拟中重置、初始化 A/B、授予/撤销授权、推进受控时钟、发送合成请求；
- 运行核心或自定义场景，逐步查看脱敏请求/响应、状态变化、授权变化、修订边和墓碑；
- 故意修改向量中的预期值，查看哪一步、哪个断言失败；
- 导出可重放的合成场景和脱敏记录。

真实模式不提供授权控制、身份切换或绕过 Host 的入口。日志、导出和场景证据中
不会出现 token、`Authorization`、查询文本或记忆正文；正文以
`[REDACTED_CONTENT]` 表示。

## 规范包

`memory_protocol/assets/specification/2026-12-25/` 是 `spec build` 生成的可审查制品：

```text
manifest.json              路径、字节数、SHA-256、协议/工具版本
manifest.sha256            清单自身摘要（不列入 manifest.files）
text/                      2026-12-25 正文副本
schemas/                   JSON Schema 2020-12 与 schema-index.json
vocabulary/                类别与默认敏感度
examples/                  正例/反例与预期 JSON Pointer 清单
obligations/               125 条款、129 条义务及多对多用例关联
vectors/                   core-shared、mandatory-cases 目录与向量清单
README.md                  规范包说明
```

清单任何字节变化都会使 `spec verify-package` 失败。`spec diff` 比较两个包，
分别列出旧 Client/新 Host 与新 Client/旧 Host 方向；同协议版本内容变更会被标记为
**必须发布新协议版本**，不能原地替换。

## Python SDK 示例

```python
import ssl
from memory_protocol.sdk import HttpTransport, MemoryClient

context = ssl.create_default_context(cafile="ca.pem")
client = MemoryClient(
    HttpTransport("https://127.0.0.1:8443", token, ssl_context=context)
)
client.initialize()
result = client.write([
    {
        "category": "pref.food.diet",
        "content": "不吃辣",
        "provenance": {"origin": "stated"},
    }
])
memory_id = result["items"][0]["id"]
client.recall(ids=[memory_id])
client.forget([memory_id])
```

SDK 不关闭证书/主机名校验，不自动跨 Host 重试写入。写入结果未知时抛出
`OutcomeUnknownError`，应用只能在原 Host 用原幂等键和原参数调用
`retry_last_write()`；是否重试由应用决定。Client 不代用户确认权限。

## 测试与证据

```bash
../.venv/bin/python -m pytest -q tests
../.venv/bin/ruff check .
```

复验命令和已知未验证项见
[测试与证据](docs/testing-and-evidence.md) 和
[未验证事项](docs/unverified-and-external-dependencies.md)。

## 边界与诚实声明

- 标准正文是唯一规范性依据；Schema、示例、SDK、参考服务、测试向量和本 README 都不创建新义务。
- `ReferenceHost` 是内存参考环境，不是生产存储、身份、云同意或硬件密钥实现。
- 测试发现规范歧义时不修改规范语义；记录于 `.local/standard-observations.md`。
- 没有真实 OS IPC 调用、平台账号、原生授权界面或厂商 Host 时，相关项必须保持未验证；
  本地模拟、HTTPS 回环或合成账号不会写成真实平台互操作通过。
- 当前行为覆盖仍有缺口；未将其写成“完成”的项目见 [未验证事项](docs/unverified-and-external-dependencies.md)。
