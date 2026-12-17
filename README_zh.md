<h1 align="center">agent-memory</h1>

<p align="center">
  <strong>AI Agent 长期记忆系统 — 支持 MCP 一键接入、Web Portal 管理与 Python SDK</strong>
</p>

<p align="center">
  <a href="README.md">English</a>
  ·
  <a href="#架构概览">架构概览</a>
  ·
  <a href="#快速上手">快速上手</a>
  ·
  <a href="docs/zh/">开发者文档</a>
  ·
  <a href="https://gitcode.com/openJiuwen/agent-memory">GitCode</a>
</p>

<p align="center">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-Apache--2.0-green.svg" alt="License" />
  </a>
  <img src="https://img.shields.io/badge/python-≥3.11-blue.svg" alt="Python Version" />
  <img src="https://img.shields.io/badge/os-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg" alt="OS Support" />
</p>

---

## 简介

openJiuwen **agent-memory**（又称 Jiuwen Memory）是 openJiuwen 社区开源的通用智能体长期记忆系统，为各类 AI Agent 提供持久、可检索、可持续演进的跨会话记忆。

<p align="center">
  <a href="https://openjiuwen-ci.obs.cn-north-4.myhuaweicloud.com/agent-memory/video/openjiuwen_agentmemory_zh.mp4">
    <img src="docs/resources/openjiuwen_promo_preview_zh.gif" alt="Jiuwen Memory 功能演示预览（点击下载完整视频）" width="800" />
  </a>
  <br />
  <sub>点击画面下载完整宣传视频（1080p MP4，约 34 MB）</sub>
</p>

### 核心能力

- **多形态开箱接入**：提供本机 CLI 与 Web Portal、标准 **MCP** 接入、**Python SDK** 及 **HTTP API**，所有入口共享同一套记忆接口（`MemoryAPI`）。
- **混合检索与自动演进**：融合原文、关键词（BM25）、向量与 Markdown 文档记忆，支持混合召回与精排，并能在交互过程中持续抽取、更新与遗忘记忆。
- **灵活可装配的处理流水线**：记忆构建与检索采用模块化 pipeline 设计，支持通过 YAML 配置自由组合和替换向量模型、LLM 抽取器、精排器以及存储后端（内置内存 / SQLite / Redis / Milvus / Elasticsearch / PostgreSQL / Neo4j），无需修改业务代码。
- **隔离、可观测与安全管控**：通过 `org + space` 实现多租户与多 Agent 隔离，支持检索轨迹追踪与操作审计；[memoryVault](jiuwen_memory_adapter/agent_security/README.md) 支持显式受控的 openJiuwen 智能体和[WorkSwarm Work／Code 会话](jiuwen_memory_adapter/jiuwenswarm/README.md)中的敏感记忆使用与外发管控。

---

## 架构概览

![openJiuwen AgentMemory 架构图](docs/resources/openjiuwen_architecture_zh.svg)

图示展示了记忆引擎的五层核心结构。所有接入方式（MCP、Portal、SDK、HTTP、CLI）统一汇入 `MemoryAPI`，经过记忆管理、融合检索与分层构建后落入可插拔的存储层。完整七层架构与数据模型详见 [架构设计文档](docs/design/architecture.md)。

---

## 快速上手

环境要求：**Python 3.11+**。克隆仓库、激活虚拟环境并安装依赖：

```bash
git clone https://gitcode.com/openJiuwen/agent-memory.git
cd agent-memory
python -m venv .venv
```

- **Linux / macOS（Bash）**：`source .venv/bin/activate`
- **Windows（PowerShell）**：`.\.venv\Scripts\Activate.ps1`

```bash
python -m pip install -e .           # 基础包（独立 MCP / Python SDK / HTTP 服务）
python -m pip install -e ".[local]"  # 追加本机常驻服务与 Portal 管理界面
```

按实际需求选择对应的接入方式：

- **给常用 Agent 接入记忆**：[本机一键接入 + Portal](#1-本机-agent-一键接入--portal-管理推荐) · [独立 MCP Server](#2-独立-mcp-server-接入cursor--claude-desktop--vs-code-等)
- **集成到自研应用或部署服务**：[Python SDK](#1-python-sdk-进程内集成) · [HTTP 服务与 Docker Compose](#2-http-服务与-docker-compose-部署)

---

### 在现有 AI 客户端中使用

#### 1. 本机 Agent 一键接入 + Portal 管理（推荐）

适用于 **Codex、DSH、Hermes、WorkBuddy、JiuwenSwarm** 等本机客户端（需已安装 `.[local]`），可自动完成配置写入，并提供 Web 界面集中管理记忆。

默认向量模型需要 `JIUWEN_MEMORY_EMBED_API_KEY` 才能为新增记忆建立索引。由于 `init` 扫描并接入客户端时会直接拉起后台服务，需先设置环境变量再执行初始化（若使用默认远程 LLM 做抽取或演进，可一并设置 `JIUWEN_MEMORY_LLM_API_KEY`；若服务已在运行，设置后执行 `jiuwen-memory service restart` 生效）：

- **Linux / macOS（Bash）**：`export JIUWEN_MEMORY_EMBED_API_KEY="向量模型_API_Key"`
- **Windows（PowerShell）**：`$env:JIUWEN_MEMORY_EMBED_API_KEY = "向量模型_API_Key"`

```bash
# 初始化本机配置、扫描并接入已安装的 Agent 客户端，然后打开 Web Portal
jiuwen-memory init
jiuwen-memory portal
```

- `init` 会创建本机配置目录，并按提示配置 MCP 工具及可选记忆钩子；后续可通过 `jiuwen-memory scan` 或 `jiuwen-memory connect <客户端名>` 管理接入。
- `portal` 会启动（或复用）本机服务并打印一次性访问链接，在浏览器中打开即可查看、检索、新增、修改或遗忘记忆，管理客户端连接状态，并在线调整模型配置。完整操作说明见 [Portal 使用指南](<docs/zh/Agent接入指导/Portal使用指南.md>)。

#### 2. 独立 MCP Server 接入（Cursor / Claude Desktop / VS Code 等）

需已安装基础包。提供标准 MCP 服务，支持本地命令行拉起和独立 HTTP 服务两种接入方式，接入后 Agent 可在对话中调用以下常用工具：

| MCP 工具 | 用途 |
| --- | --- |
| `memory_add` / `memory_batch_add` | 写入单条或批量记忆 |
| `memory_search` | 检索相关记忆 |
| `memory_list` / `memory_get` | 列举或按 ID 获取记忆 |
| `memory_update` / `memory_delete` | 更新或删除指定记忆 |
| `memory_evolve` | 触发记忆提炼、冲突消解与演进 |

- **本地客户端接入（默认，适合本机单人使用）**

在客户端的 MCP 配置文件中添加如下条目（将 `/path/to/agent-memory` 替换为本地仓库路径，示例中使用 `dev` 模式以便本地联调）：

```json
{
  "mcpServers": {
    "agent-memory": {
      "command": "/path/to/agent-memory/.venv/bin/python",
      "args": ["-m", "jiuwen_memory_entry.mcp_server"],
      "env": {
        "PYTHONPATH": "/path/to/agent-memory:/path/to/agent-memory/jiuwen_memory_entry/core",
        "JIUWEN_MEMORY_MCP_AUTH_MODE": "dev"
      }
    }
  }
}
```

如需在终端单独验证本地启动，可执行 `JIUWEN_MEMORY_MCP_AUTH_MODE=dev scripts/run-mcp.sh`（Bash；Windows 环境可使用 `.venv\Scripts\python.exe`，并将 `PYTHONPATH` 分隔符改为 `;`）。

- **独立 HTTP 服务接入（本机联调，Linux / macOS / Git Bash）**

启动后默认监听 `http://127.0.0.1:8138/mcp`：

```bash
JIUWEN_MEMORY_MCP_AUTH_MODE=dev MCP_TRANSPORT=http MCP_PORT=8138 scripts/run-mcp.sh
```

> 生产环境使用默认的 `required` 鉴权模式，并在启动 `scripts/run-mcp.sh` 时传入服务端鉴权配置文件，例如 [api-key.yml](examples/security/api-key.yml)。客户端通过 `AGENT_MEMORY_API_KEY` 环境变量（本地进程）或 `Authorization` 请求头（HTTP）提交凭据。完整示例见 [mcp_stdio.py](examples/security/mcp_stdio.py)。

---

### 集成到应用或部署服务

#### 1. Python SDK 进程内集成

基础安装默认使用内置纯内存模式，无需配置外部数据库或模型服务即可运行完整写入与检索流程：

> 本地开发提示：默认 DEV 身份为 `local/developer`、角色为 USER，不自动获得建空间或跨 scope 写入权限。下面示例显式选择 ROOT，仅用于隔离的本地测试。角色必须由认证器产出；修改业务 `scope` 或用 `dataclasses.replace` 改安全上下文不能提权，后者会因来源绑定校验失败而被拒绝。生产环境请使用可信认证。

```python
from jiuwen_memory.api import (
    Context,
    Scope,
    assemble_runtime,
    Credentials,
)

# 1. 初始化运行时（默认使用内置纯内存模式）
config = {
    "security": {
        "default": {
            "target": "standard",
            "params": {"authenticator": {"target": "dev", "params": {"role": "root"}}},
        }
    }
}
runtime = assemble_runtime(config=config)
api = runtime.api

# 2. 构造操作范围与本地开发身份
scope = Scope(org="local", user="developer")
security = runtime.authenticate(Credentials())

try:
    # 3. 写入记忆
    api.add("I prefer Americano without sugar.", scope, security=security, tags=["preference"])

    # 4. 检索记忆
    res = api.search("Americano", Context(scope), security=security, top_k=3)
    for item in res.items:
        print(item.content)
finally:
    runtime.close(wait=True)
```

更多鉴权方式、持久化后端配置与完整流程见 [examples/security/quickstart.py](examples/security/quickstart.py) 与 [SDK 部署指南](docs/zh/安装指导/SDK部署.md)。

#### 2. HTTP 服务与 Docker Compose 部署

- **本地 HTTP 服务（Linux / macOS / Git Bash）**：将全部 `MemoryAPI` 方法暴露为 `POST /v1/<方法名>`（健康检查为 `GET /healthz`）：

```bash
scripts/run-server.sh --auth-mode dev --port 8137
```

> `dev` 模式仅用于本机测试，运行下面的示例无需 API Key。正式部署时，请使用默认的 `required` 模式，参考 [API Key 示例](examples/security/api_key.py) 配置服务并发送带密钥的请求。

启动后，可在另一终端验证写入、检索与 CLI 调用：

```bash
# 写入记忆
curl -X POST http://127.0.0.1:8137/v1/add \
  -H "Content-Type: application/json" \
  -d '{"content":"Alice prefers Python.","scope":{"org":"local","user":"developer"}}'

# 检索记忆
curl -X POST http://127.0.0.1:8137/v1/search \
  -H "Content-Type: application/json" \
  -d '{"query":"Python","context":{"scope":{"org":"local","user":"developer"}},"top_k":3}'

# 通过 CLI 调用远程 HTTP 服务
scripts/run-cli.sh --server http://127.0.0.1:8137 search --query "Python" --context '{"scope":{"org":"local","user":"developer"}}'
```

- **Docker Compose 部署**：`deploy/docker/` 目录下提供三套预设配置：
  - `online`：远程 LLM / 向量 / 精排服务 + Redis + Milvus + Elasticsearch
  - `local`：容器内加载本地 BGE 向量与精排模型 + Redis + Milvus + Elasticsearch
  - `postgres`：远程模型服务 + PostgreSQL（KV + pgvector）+ Elasticsearch

详见 [容器化部署指南](docs/zh/安装指导/容器化部署.md) 与 [deploy/docker/README.md](deploy/docker/README.md)。

---

## 支持的集成与后端

| 类别 | 支持项 | 说明 |
| --- | --- | --- |
| **本机 Agent 客户端** | Codex, DSH, Hermes, WorkBuddy, JiuwenSwarm | 支持 `jiuwen-memory` 自动扫描、MCP 接入与记忆钩子 |
| **通用接入协议** | MCP（本地进程 / HTTP 服务）, HTTP REST, CLI, Python SDK | 全部映射至统一的 `MemoryAPI` |
| **存储后端** | SQLite + Markdown, Redis, Milvus, Elasticsearch, PostgreSQL (pgvector), Neo4j | 切换后端只需修改 YAML 配置，无需改动应用代码 |
| **可选安装扩展** | `.[local]` / `.[deploy]` / `.[embed]` / `.[security]` / `.[dev]` / `.[agent]` | 按需安装，详见 [pyproject.toml](pyproject.toml) |

通过 YAML 配置即可切换存储后端（完整模板见 [examples/config_template.yml](examples/config_template.yml)）：

```yaml
globals:
  vector_enabled: true
  graph_enabled: true
  rerank_enabled: true

kv_store:
  default: { target: redis, params: { url: "redis://localhost:6379/0", db: 0 } }
vector_store:
  default: { target: milvus, params: { uri: "http://localhost:19530" } }
```

---

## 运行评测

仓库内置基于 **LoCoMo** 与 **LongMemEval** 的两层评测框架（检索 IR 指标 + 端到端 QA）。请先按 [评测指南](evaluation/README.md) 配置模型与存储，然后运行：

```bash
# Linux / macOS (Bash, runs LongMemEval mini by default)
sh evaluation/run.sh
```

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy Bypass -File evaluation/run.ps1
```

如需切换为 LoCoMo，将 `evaluation/config.yml` 中的 `benchmark` 改为 `locomo` 后重新运行同一命令即可。

---

## 文档导航

| 文档 | 说明 |
| --- | --- |
| [部署方式概览](docs/zh/安装指导/部署方式概览.md) | 根据场景选择本机服务、SDK 或容器化部署 |
| [Portal 使用指南](<docs/zh/Agent接入指导/Portal使用指南.md>) | 本机 Agent 接入、记忆管理与模型设置 |
| [SDK 部署指南](docs/zh/安装指导/SDK部署.md) | Python SDK 接入、鉴权与持久化后端配置 |
| [容器化部署指南](docs/zh/安装指导/容器化部署.md) | Docker Compose 三套 Profile 详细步骤 |
| [WorkSwarm 接入](docs/zh/Agent接入指导/WorkSwarm接入.md) | JiuwenSwarm 智能体框架接入说明 |
| [API 文档](docs/zh/API文档/) | Config / Construction / Retrieval / Storage / Control / Security |
| [架构与愿景](docs/design/architecture.md) | 七层架构细节、[愿景](docs/design/vision.md)、[竞品调研](docs/design/competitor_analysis.md) |
| [技术规约与特性设计](docs/specs/) | 模块接口规约（`docs/specs/`）与设计取舍（`docs/features/`） |

---

## 参与贡献

欢迎通过认领开放需求、提交 Issue 或发起 Pull Request 参与 `agent-memory` 的建设：

- **开放需求共建**：查看并认领社区待建设特性与任务——[开放需求共建招募 #398](https://gitcode.com/openJiuwen/agent-memory/issues/398)
- **问题反馈与建议**：[GitCode Issues](https://gitcode.com/openJiuwen/agent-memory/issues)
- **提交代码或文档**：在 [GitCode 仓库](https://gitcode.com/openJiuwen/agent-memory) 发起合并请求，**目标分支请选择 `mem2.0`**（首次提交请先签署 [CLA](https://gitcode.com/openJiuwen/community/blob/main/cla/cla%E4%BD%BF%E7%94%A8%E6%8C%87%E5%8D%97.md)）
- **贡献规范**：提交前请阅读 [项目开发规范](AGENTS.md) 与 [openJiuwen 贡献指南](https://www.openjiuwen.com/contribute)

---

## 社区交流与联系方式

可通过以下官方渠道进行技术交流、反馈问题或探讨合作：

- **社区主页**：[openJiuwen 社区](https://www.openjiuwen.com/community)
- **代码仓库与 Issue**：[Jiuwen Memory GitCode（openJiuwen/agent-memory）](https://gitcode.com/openJiuwen/agent-memory)
- **Discord**：[Jiuwen Memory Discord](https://discord.com/channels/1579440343026372749/1579440344536449096)
- **X (Twitter)**：[Jiuwen Memory（@jiuwenmemory）](https://x.com/jiuwenmemory)
- **Reddit**：[u/openJiuwen](https://www.reddit.com/user/openJiuwen/)
- **DEV Community**：[dev.to/openjiuwen](https://dev.to/openjiuwen)
- **官方邮箱**：[jiuwenmemory@outlook.com](mailto:jiuwenmemory@outlook.com)
<!-- 后续可在此继续扩展其他平台官方账号 -->

---

## 常见问题

1. **提交 PR 前需要签署 CLA 吗？**
   是的。发起代码或文档合并请求前，需先完成 openJiuwen 社区 CLA（贡献者许可协议）签署，并确保签署邮箱与 Git 提交邮箱一致，否则 PR 合入校验将无法通过。具体流程见 [CLA 使用指南](https://gitcode.com/openJiuwen/community/blob/main/cla/cla%E4%BD%BF%E7%94%A8%E6%8C%87%E5%8D%97.md)。
2. **没有外部数据库或 LLM 时能否运行？**
   可以。默认 `assemble_runtime()` 使用纯内存模式，关键词检索即可正常工作；向量、图检索与自演进能力可在配置中按需启用。
3. **为什么核心包名是 `jiuwen_memory` 而不是 `src`？**
   仓库采用顶层包布局（`jiuwen_memory`、`jiuwen_memory_entry`、`jiuwen_memory_adapter`），以保证打包发布与源码安装的导入路径一致。更多问题见 [FAQ](docs/zh/FAQ/)。

---

## License

本项目基于 [Apache License 2.0](LICENSE) 开源。

本产品为记忆基础设施，不内置 AI 模型能力；使用方在连接 AI 模型用于特定业务场景时，需自行承担 GDPR、欧盟 AI 法案等相关合规义务。
