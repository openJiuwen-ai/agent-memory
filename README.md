<h1 align="center">agent-memory</h1>

<p align="center">
  <strong>Long-Term Memory for AI Agents — One-Click MCP Integration, Local Web Portal &amp; Python SDK</strong>
</p>

<p align="center">
  <a href="README_zh.md">简体中文</a>
  ·
  <a href="#architecture-overview">Architecture</a>
  ·
  <a href="#quick-start">Quick Start</a>
  ·
  <a href="docs/en/">Developer Docs</a>
  ·
  <a href="https://github.com/openJiuwen-ai/agent-memory">GitHub</a>
</p>

<p align="center">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-Apache--2.0-green.svg" alt="License" />
  </a>
  <img src="https://img.shields.io/badge/python-≥3.11-blue.svg" alt="Python Version" />
  <img src="https://img.shields.io/badge/os-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg" alt="OS Support" />
</p>

---

## Introduction

openJiuwen **agent-memory** (also known as Jiuwen Memory) is an open-source long-term memory system for AI agents, delivering persistent, searchable, and self-evolving memory across sessions. Whether used with local coding agents or custom AI applications, it integrates cleanly without framework lock-in.

https://github.com/user-attachments/assets/81e0cf17-dd00-42b5-9a57-9948f9b6b265

### Key Highlights

- **Multiple Integration Surfaces**: Offers a local CLI and Web Portal, standard **MCP** integration, an in-process **Python SDK**, and an **HTTP API** — all backed by a unified `MemoryAPI`.
- **Hybrid Retrieval & Self-Evolving Memory**: Combines raw text, keyword (BM25), vector, and Markdown document memory with hybrid recall, reranking, and continuous extraction, conflict resolution, and decay.
- **Modular, Configurable Pipeline**: Both memory construction and retrieval run on a composable pipeline. Swap embedding models, LLM extractors, rerankers, and storage backends (In-Memory, SQLite, Redis, Milvus, Elasticsearch, PostgreSQL, or Neo4j) via YAML configuration without changing application code.
- **Multi-Tenant Isolation & Governance**: Enforces `org + space` scope isolation, retrieval trajectory tracing, and audit logs, with [memoryVault](jiuwen_memory_adapter/agent_security/README.md) available for sensitive-memory use and egress control in managed openJiuwen agents and [WorkSwarm Work and Code sessions](jiuwen_memory_adapter/jiuwenswarm/README.md).

---

## Architecture Overview

![openJiuwen AgentMemory architecture](docs/resources/openjiuwen_architecture_en.svg)

The diagram shows the five core layers of the memory engine. All access surfaces (MCP, Portal, SDK, HTTP, CLI) converge on `MemoryAPI`, flowing through management, hybrid retrieval, and layered construction into pluggable storage backends. See [Architecture](docs/design/architecture.md) for the full seven-layer design and data model.

---

## Quick Start

Requires **Python 3.11+**. Clone the repository, activate a virtual environment, and install the package:

```bash
git clone https://github.com/openJiuwen-ai/agent-memory.git
cd agent-memory
python -m venv .venv
```

- **Linux / macOS (Bash)**: `source .venv/bin/activate`
- **Windows (PowerShell)**: `.\.venv\Scripts\Activate.ps1`

```bash
python -m pip install -e .           # Base package (standalone MCP / Python SDK / HTTP server)
python -m pip install -e ".[local]"  # Adds local resident service and Web Portal
```

Pick the setup that fits the scenario:

- **Connect existing AI agents**: [Local Agent Setup + Portal](#1-local-agent-setup--web-portal-recommended) · [Standalone MCP Server](#2-standalone-mcp-server-cursor--claude-desktop--vs-code)
- **Embed in an app or deploy a service**: [Python SDK](#1-python-sdk-in-process-integration) · [HTTP Server & Docker Compose](#2-http-server--docker-compose)

---

### Use with Existing AI Agents

#### 1. Local Agent Setup + Web Portal (Recommended)

Works with local clients such as **Codex, DSH, Hermes, WorkBuddy, and JiuwenSwarm** (requires `.[local]`), configuring client integrations automatically and providing a browser-based management UI.

The default embedding model requires `JIUWEN_MEMORY_EMBED_API_KEY` to index new memories. Because connecting local clients during `init` starts the background service, set the environment variable before running `init` (also set `JIUWEN_MEMORY_LLM_API_KEY` when using the default remote LLM for extraction or evolution; if the service is already running, apply updated keys with `jiuwen-memory service restart`):

- **Linux / macOS (Bash)**: `export JIUWEN_MEMORY_EMBED_API_KEY="embedding-api-key"`
- **Windows (PowerShell)**: `$env:JIUWEN_MEMORY_EMBED_API_KEY = "embedding-api-key"`

```bash
# Initialize local config, scan & connect installed clients, then open the Web Portal
jiuwen-memory init
jiuwen-memory portal
```

- `init` creates the local data directory and prompts to configure MCP tools and optional memory hooks; clients can also be managed later via `jiuwen-memory scan` or `jiuwen-memory connect <host>`.
- `portal` starts (or reuses) the local service and prints a one-time URL to view, search, add, edit, or forget memories, manage client connections, and update model settings. See the [Portal User Guide](<docs/en/Agent Integration Guide/Portal User Guide.md>) for full instructions.

#### 2. Standalone MCP Server (Cursor / Claude Desktop / VS Code)

Requires the base package. Exposes memory operations as standard MCP tools, runnable either as a local client command or as a standalone HTTP service:

| MCP Tool | Purpose |
| --- | --- |
| `memory_add` / `memory_batch_add` | Store single or batch memories |
| `memory_search` | Retrieve relevant memories via hybrid search |
| `memory_list` / `memory_get` | List or fetch memories by ID |
| `memory_update` / `memory_delete` | Update or remove existing memories |
| `memory_evolve` | Trigger abstraction, conflict resolution, and evolution |

- **Local client command (default, for single-user local setups)**

Add the following entry to the MCP client configuration file (replace `/path/to/agent-memory` with the local clone path; `dev` mode is enabled here for local testing):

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

To verify local startup manually in a terminal, run `JIUWEN_MEMORY_MCP_AUTH_MODE=dev scripts/run-mcp.sh` (Bash; on Windows, use `.venv\Scripts\python.exe` and `;` as the `PYTHONPATH` separator).

- **Standalone HTTP endpoint (local development, Linux / macOS / Git Bash)**

Listens on `http://127.0.0.1:8138/mcp` by default:

```bash
JIUWEN_MEMORY_MCP_AUTH_MODE=dev MCP_TRANSPORT=http MCP_PORT=8138 scripts/run-mcp.sh
```

> For production, use the default `required` mode and pass a server authentication configuration file to `scripts/run-mcp.sh`, such as [api-key.yml](examples/security/api-key.yml). Clients send credentials via `AGENT_MEMORY_API_KEY` for local commands or the `Authorization` header for HTTP. See [mcp_stdio.py](examples/security/mcp_stdio.py) for a complete example.

---

### Embed in Apps or Deploy Services

#### 1. Python SDK (In-Process Integration)

The core package defaults to an in-memory mode, requiring no external databases or model keys to run writes and searches:

> Local development: DEV defaults to the `local/developer` USER identity, without automatic space creation or cross-scope write privileges. This example explicitly selects ROOT for isolated local testing only. Roles must come from the authenticator; changing business `scope` or editing a security context with `dataclasses.replace` cannot grant privileges (the latter fails provenance validation). Use trusted authentication in production.

```python
from jiuwen_memory.api import (
    Context,
    Scope,
    assemble_runtime,
    Credentials,
)

# 1. Assemble the runtime (uses the built-in in-memory stack by default)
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

# 2. Define a target scope and local dev security context
scope = Scope(org="local", user="developer")
security = runtime.authenticate(Credentials())

try:
    # 3. Write a memory
    api.add("I prefer Americano without sugar.", scope, security=security, tags=["preference"])

    # 4. Search memories
    res = api.search("Americano", Context(scope), security=security, top_k=3)
    for item in res.items:
        print(item.content)
finally:
    runtime.close(wait=True)
```

See [examples/security/quickstart.py](examples/security/quickstart.py) and the [SDK Deployment Guide](<docs/en/Installation Guide/SDK Deployment.md>) for authentication and persistence setups.

#### 2. HTTP Server & Docker Compose

- **Local HTTP Server (Linux / macOS / Git Bash)**: Exposes every `MemoryAPI` method at `POST /v1/<method_name>` (with `GET /healthz` for health checks):

```bash
scripts/run-server.sh --auth-mode dev --port 8137
```

> The `dev` mode is for local testing. You can run the examples below without an API key. For production, use the default `required` mode and follow the [API key example](examples/security/api_key.py) to configure the server and send authenticated requests.

Verify write, search, and CLI calls from another terminal:

```bash
# Add a memory
curl -X POST http://127.0.0.1:8137/v1/add \
  -H "Content-Type: application/json" \
  -d '{"content":"Alice prefers Python.","scope":{"org":"local","user":"developer"}}'

# Search memories
curl -X POST http://127.0.0.1:8137/v1/search \
  -H "Content-Type: application/json" \
  -d '{"query":"Python","context":{"scope":{"org":"local","user":"developer"}},"top_k":3}'

# Call via the repository CLI
scripts/run-cli.sh --server http://127.0.0.1:8137 search --query "Python" --context '{"scope":{"org":"local","user":"developer"}}'
```

- **Docker Compose**: Three ready-to-run profiles are available under `deploy/docker/`:
  - `online`: Remote LLM / embedding / rerank services + Redis + Milvus + Elasticsearch
  - `local`: In-container BGE embedding & rerank models + Redis + Milvus + Elasticsearch
  - `postgres`: Remote model services + PostgreSQL (KV + pgvector) + Elasticsearch

See the [Containerized Deployment Guide](<docs/en/Installation Guide/Containerized Deployment.md>) and [deploy/docker/README.md](deploy/docker/README.md) for setup details.

---

## Supported Integrations & Backends

| Category | Supported Options | Notes |
| --- | --- | --- |
| **Local Agent Clients** | Codex, DSH, Hermes, WorkBuddy, JiuwenSwarm | Auto-configured via `jiuwen-memory` (MCP + optional memory hooks) |
| **Access Protocols** | MCP (Local Process / HTTP Service), HTTP REST, CLI, Python SDK | All map to the unified `MemoryAPI` |
| **Storage Backends** | In-Memory, SQLite + Markdown, Redis, Milvus, Elasticsearch, PostgreSQL (pgvector), Neo4j | Switchable via YAML config with no application code changes |
| **Optional Extras** | `.[local]` / `.[deploy]` / `.[embed]` / `.[security]` / `.[dev]` / `.[agent]` | Install as needed; see [pyproject.toml](pyproject.toml) |

Switch storage backends in YAML without modifying application code (full template in [examples/config_template.yml](examples/config_template.yml)):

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

## Running Evaluations

The repository includes a two-layer evaluation suite for **LoCoMo** and **LongMemEval** (retrieval IR metrics and end-to-end LLM-as-judge QA). Configure models and storage according to the [Evaluation Guide](evaluation/README.md), then run:

```bash
# Linux / macOS (Bash, runs LongMemEval mini by default)
sh evaluation/run.sh
```

```powershell
# Windows (PowerShell)
powershell -ExecutionPolicy Bypass -File evaluation/run.ps1
```

To run LoCoMo instead, set `benchmark: locomo` in `evaluation/config.yml` and re-run the same command.

---

## Documentation

| Document | Description |
| --- | --- |
| [Deployment Overview](<docs/en/Installation Guide/Deployment Overview.md>) | Choose between local service, SDK, or containerized deployments |
| [Portal User Guide](<docs/en/Agent Integration Guide/Portal User Guide.md>) | Connect local agents, manage memories, and configure models |
| [SDK Deployment](<docs/en/Installation Guide/SDK Deployment.md>) | In-process SDK setup, authentication, and persistent backends |
| [Containerized Deployment](<docs/en/Installation Guide/Containerized Deployment.md>) | Detailed Docker Compose setup for all three profiles |
| [WorkSwarm Integration](<docs/en/Agent Integration Guide/WorkSwarm Integration.md>) | Integrating with the JiuwenSwarm agent framework |
| [API Docs](<docs/en/API Docs/>) | Config, Construction, Retrieval, Storage, and Control APIs |
| [Vision & Architecture](docs/design/architecture.md) | System [Architecture](docs/design/architecture.md), [Vision](docs/design/vision.md), and [Competitor Analysis](docs/design/competitor_analysis.md) |
| [Specs & Design Notes](docs/specs/) | Technical specifications (`docs/specs/`) and feature decisions (`docs/features/`) |

---

## Contributing

Contributions are welcome via open feature tasks, Issues, and Pull Requests:

- **Open Feature Call**: Browse and claim community-open features and tasks in [Open Feature Call #817](https://github.com/openJiuwen-ai/agent-memory/issues/817)
- **Bug Reports & Ideas**: [GitHub Issues](https://github.com/openJiuwen-ai/agent-memory/issues)
- **Pull Requests**: Submit [pull requests](https://github.com/openJiuwen-ai/agent-memory/pulls) targeting the **`mem2.0`** branch (first-time contributors must sign the [CLA](https://gitcode.com/openJiuwen/community/blob/main/cla/cla%E4%BD%BF%E7%94%A8%E6%8C%87%E5%8D%97.md))
- **Guidelines**: Review [AGENTS.md](AGENTS.md) and the [openJiuwen Contribution Guide](https://www.openjiuwen.com/contribute) before submitting

---

## Community & Contact

Official channels for discussions, issue feedback, and collaboration:

- **Community Portal**: [openJiuwen Community](https://www.openjiuwen.com/en/community)
- **Repository & Issues**: [Jiuwen Memory GitHub (openJiuwen-ai/agent-memory)](https://github.com/openJiuwen-ai/agent-memory)
- **Discord**: [Jiuwen Memory Discord](https://discord.com/channels/1579440343026372749/1579440344536449096)
- **X (Twitter)**: [Jiuwen Memory (@jiuwenmemory)](https://x.com/jiuwenmemory)
- **Reddit**: [u/openJiuwen](https://www.reddit.com/user/openJiuwen/)
- **DEV Community**: [dev.to/openjiuwen](https://dev.to/openjiuwen)
- **Email**: [jiuwenmemory@outlook.com](mailto:jiuwenmemory@outlook.com)
<!-- Reserved for additional multi-platform official accounts -->

---

## FAQ

1. **Is signing the CLA required before submitting a PR?**
   Yes. Contributors must sign the openJiuwen CLA (Contributor License Agreement) before submitting pull requests, and ensure the signing email matches the Git commit email so PR checks pass. See the [CLA Guide](https://gitcode.com/openJiuwen/community/blob/main/cla/cla%E4%BD%BF%E7%94%A8%E6%8C%87%E5%8D%97.md) for instructions.
2. **Can it run without an LLM or vector database?**
   Yes. Calling `assemble_runtime()` with no arguments uses an offline in-memory stack where keyword retrieval works out of the box. Vector, graph, and self-evolution features can be enabled via configuration.
3. **Why is the core package named `jiuwen_memory` instead of `src`?**
   The repository uses a top-level package layout (`jiuwen_memory`, `jiuwen_memory_entry`, `jiuwen_memory_adapter`) for consistent wheel packaging and editable installs. See the [FAQ](docs/en/FAQ/) for more answers.

---

## License

This project is licensed under the [Apache License 2.0](LICENSE).

This product is a memory infrastructure and does not include built-in AI model capabilities. Users connecting AI models for specific business scenarios are responsible for compliance with applicable regulations such as GDPR and the EU AI Act.
