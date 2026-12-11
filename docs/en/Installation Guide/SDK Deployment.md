# SDK Deployment

Last revised: 2026-12-10

SDK deployment means installing and assembling `jiuwen_memory` in the consumer's Python process.
The process can call `MemoryAPI` directly or run a local HTTP service. Storage can use the default
in-process implementations or real backends started with Docker.

> `jiuwen_memory_entry/sdk/__init__.py` is currently empty, and the project does not yet provide a separately
> packaged SDK client. This document uses `jiuwen_memory.api.assemble()` and `MemoryAPI` as the
> current stable Python integration entry points.

## 1. Deployment Combinations

| Combination | Application location | Storage location | Persistent | Suitable scenarios |
|---|---|---|---|---|
| Memory + MemoryAPI | Python process | Same process | No | Unit tests, development, and minimal feature validation |
| Memory + local HTTP | Local HTTP process | Same process | No | HTTP protocol testing and quick cross-language integration |
| Docker backends + MemoryAPI | Python process | Docker containers | Yes | Embedded Python integration without an HTTP hop |
| Docker backends + local HTTP | Local HTTP process | Docker containers | Yes | A persistent local service for cross-process or cross-language access |

```text
Direct calls: Python application ──> MemoryAPI ──> Storage interface ──> memory or Docker backends

HTTP calls: client ──> local HTTP ──> MemoryAPI ──> Storage interface ──> memory or Docker backends
```

## 2. Installation

The project requires Python 3.11 or later. In the repository development environment, run:

```bash
uv sync
```

To connect to Redis, Milvus, Elasticsearch, or PostgreSQL/pgvector, install the `deploy` extra:

```bash
uv sync --extra deploy
```

To load local BGE embedding and reranking models in the current Python process, also install:

```bash
uv sync --extra embed
```

The equivalent pip commands are:

```bash
python -m pip install -e .
python -m pip install -e '.[deploy]'
python -m pip install -e '.[embed]'
```

## 3. Option One: In-Memory Storage + Direct MemoryAPI Calls

Without a configuration, `assemble()` uses the built-in offline assembly. `CompositeStorage`
combines the in-process KV, Vector, Fulltext, and Graph Store implementations. Embedding, the LLM,
and reranking also use default implementations with no external dependencies.

> Local development: DEV defaults to the `local/developer` USER identity, without automatic space creation or cross-scope write privileges. This example explicitly selects ROOT for isolated local testing only. Roles must come from the authenticator; changing business `scope` or editing a security context with `dataclasses.replace` cannot grant privileges (the latter fails provenance validation). Use trusted authentication in production.

```python
from jiuwen_memory.api import Context, Credentials, Scope, assemble_runtime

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
scope = Scope(org="demo", user="alice")
security = runtime.authenticate(Credentials())

try:
    units = api.add(
        "The user prefers to write code in Python",
        scope,
        security=security,
        tags=["preference"],
    )
    result = api.search(
        "Which language does the user prefer?",
        Context(scope),
        security=security,
        top_k=5,
    )
    print(units[0].id)
    print([item.content for item in result.items])
finally:
    runtime.close(wait=True)
```

All data in this mode lives in the current process and is lost when the process exits. Docker and
model services are not required.

SDK `assemble_runtime(config=...)` accepts the inner configuration (`security`, `llm`, etc.); HTTP/CLI YAML wraps it under `memory_api:`. A no-argument `build_dev_authenticator()` still returns USER without management privileges. `create_space` requires ADMIN in the same org or ROOT; named-space writes also require the appropriate membership/grants. Roles do not replace space governance. Business `scope` is the operation target, not the caller identity.

### 3.1 Enable LLM Extraction and Abstraction

Configuring only `llm.default` (or an embedder) does not switch construction operators. The default `extractor.default` is `dynamic_llm`, which falls back to the `legacy` keyword extractor without a matching prompt strategy; `abstractor.default` is `concat`, which concatenates source text. Explicitly bind both operators for LLM-based EXTRACT and CONSOLIDATE in HTTP/CLI configuration:

```yaml
memory_api:
  llm:
    default:
      target: openai
      params:
        llm_base_url: "https://your-provider.example/v1"
        llm_model: "your-model"
        llm_api_key: "replace-with-your-key"
  extractor:
    default:
      target: llm
      params:
        llm: default
  abstractor:
    default:
      target: llm
      params:
        llm: default
```

Replace the endpoint, model and key before loading this configuration; never commit real keys. For SDK calls use `assemble_runtime(config=cfg["memory_api"])`, where `cfg` is the parsed YAML above, merging the earlier `security` configuration to retain authentication.
`llm: default` references the named LLM instance, not a model name. This retains offline storage and the default embedder; a vector database is not required.

Verify model request logs and job `created_ids`, then read generated content with `get`/`search`. `SUCCEEDED` means the job finished, not that it created memories; counts depend on inputs, candidate selection, deduplication and model output. Empty results do not justify forcing generation or changing default privileges. See the [Dreaming design](../../features/construction/F13-dreaming.md).

## 4. Option Two: In-Memory Storage + Local HTTP Launcher

Run the following command from the repository root:

```bash
uv run --no-sync -- ./scripts/run-server.sh --auth-mode dev --host 127.0.0.1 --port 8137
```

If you are not using uv, run the following in an environment where the dependencies are installed:

```bash
./scripts/run-server.sh --auth-mode dev --host 127.0.0.1 --port 8137
```

In another terminal, verify the health endpoint:

```bash
curl http://127.0.0.1:8137/healthz
```

`--auth-mode dev` enables an authenticator for isolated functional testing only.
Without `http.dev_identities`, it ignores authentication headers and creates the server-side USER identity
`Scope(org="local", user="developer")`, and still runs `MemoryAPI` authorization. The examples use
the same Scope as the business target. Cross-org/user requests return 403 unless separately authorized.
ROOT requires explicit dev authenticator `params.role`; see the
[configuration guide](<../API Docs/config.md#33-http-development-tests-multiple-identities>).
After upgrading, `audit`, `verify_audit`, and `admin_get/set/all` also require explicit ROOT;
`create_space` requires at least an ADMIN in the same org. Space membership/policy operations
follow actual governance rights. See the [management migration guide](<../API Docs/config.md#migrating-management-entry-points-from-default-user>);
adding `--auth-mode dev` alone does not restore management privileges.
This mode binds only to loopback and must not be used
in production. The request body keeps the parameter structure of the same-named `MemoryAPI` method:

```bash

curl -X POST http://127.0.0.1:8137/v1/add \
  -H 'Content-Type: application/json' \
  -d '{"content":"The user prefers to write code in Python","scope":{"org":"local","space":"","user":"developer","agent":"","session":""}}'

curl -X POST http://127.0.0.1:8137/v1/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"Which language does the user prefer","context":{"scope":{"org":"local","space":"","user":"developer","agent":"","session":""},"extensions":{}},"top_k":5}'
```

HTTP authentication mode is selected in this order: `--auth-mode`, the
`JIUWEN_MEMORY_HTTP_AUTH_MODE` environment variable, then `required`. Setting the environment variable
to `dev` enables development authentication even without the command-line option.
In `required` mode, the launcher builds a production `SecurityRuntime` from
`memory_api.security`; without that configuration, business endpoints fail closed with 503.
Integrating applications may also inject a trusted runtime through
`HttpServer.build(..., security_runtime=security_runtime)`. This security runtime is not the
memory-kernel runtime returned by `assemble_runtime()`. The development launcher also assembles a
complete runtime, including the shared binding policy and resource-protection capabilities.

To test administrators, space members, and multiple users, add
[`http.dev_identities`](<../API Docs/config.md#33-http-development-tests-multiple-identities>) to
your own configuration and pass its path to the startup script. With a map configured, select an
identity through `Authorization: Bearer <test-selector>` or `X-API-Key`. Missing or unknown selectors
return 401 instead of using `developer`. Changing the request body's `scope` does not switch the
caller, and roles do not bypass space authorization.

The HTTP process assembles one Kernel, so requests share state while the service is running. The
default in-memory data is lost after the service stops.

## 5. Option Three: Docker-Hosted Backends + Direct MemoryAPI Calls

Reusing the PostgreSQL profile backends is recommended because it requires only the
PostgreSQL/pgvector and Elasticsearch containers. First, start storage without starting the
agent-memory application container:

```bash
cd deploy/docker/postgres
cp .env.example .env
# Update POSTGRES_PASSWORD and other database settings in .env.
docker compose up -d postgres elasticsearch
docker compose ps
```

When the data volume is created for the first time, Compose executes
[scripts/pg_schema.sql](../../../scripts/pg_schema.sql) to create the KV and pgvector tables.

Next, create a host-side configuration such as `local-real-storage.yml`:

```yaml
profile: local-real-storage

memory_api:
  globals:
    vector_enabled: true
    graph_enabled: false
    embedder_dim: 1024

  kv_store:
    default:
      target: postgres
      params:
        dsn: "${PG_DSN}"
        schema: public
        table: agent_memory_kv
        auto_create_schema: false

  vector_store:
    default:
      target: pgvector
      params: &pgvector_params
        dsn: "${PG_DSN}"
        schema: public
        table: agent_memory_vectors
        dim: 1024
        metric_type: COSINE
        auto_create_schema: false
        create_extension: false
    layers_l0:
      target: pgvector
      params:
        <<: *pgvector_params
        table: agent_memory_vectors_l0
    layers_l1:
      target: pgvector
      params:
        <<: *pgvector_params
        table: agent_memory_vectors_l1

  fulltext_store:
    default:
      target: elasticsearch
      params: &es_params
        hosts: "${ES_HOSTS:-http://127.0.0.1:9200}"
        index: agent_memory_fulltext
        text_analyzer: cjk
    layers_l0:
      target: elasticsearch
      params:
        <<: *es_params
        index: agent_memory_fulltext_l0
    layers_l1:
      target: elasticsearch
      params:
        <<: *es_params
        index: agent_memory_fulltext_l1
```

This example continues to use the built-in hashing embedder, echo LLM, and overlap reranker. Only
storage is replaced with real backends, so no model service is required. `embedder_dim: 1024` must
match the pgvector dimension in the initialization SQL.

Set the host-side connection addresses:

```bash
export PG_DSN='postgresql://agent_memory:replace-with-password@127.0.0.1:5432/agent_memory'
export ES_HOSTS='http://127.0.0.1:9200'
```

For direct calls, `assemble()` accepts only the two-level namespace inside `memory_api`. To reuse
both the HTTP configuration format and its environment-variable expansion, load the configuration as
follows:

```python
from jiuwen_memory.api import Context, Credentials, Scope, assemble_runtime
from jiuwen_memory_entry.core.config_loader import load_layer

layer = load_layer("local-real-storage.yml")
sdk_config = dict(layer["memory_api"])
# Explicit local test role; production must use trusted authentication.
sdk_config["security"] = {
    "default": {
        "target": "standard",
        "params": {"authenticator": {"target": "dev", "params": {"role": "root"}}},
    }
}
runtime = assemble_runtime(config=sdk_config)
api = runtime.api

scope = Scope(org="demo", user="alice")
security = runtime.authenticate(Credentials())
try:
    api.add("A memory that must be persisted", scope, security=security)
    result = api.search("persisted memory", Context(scope), security=security, top_k=5)
    print([item.content for item in result.items])
finally:
    runtime.close(wait=True)
```

Do not call `Config.from_yaml()` directly on this file with the `profile` and `memory_api` wrapper.
Doing so treats the service-layer keys as kernel component namespaces.

## 6. Option Four: Docker-Hosted Backends + Local HTTP Service

Keep the PostgreSQL and Elasticsearch containers from the previous section running, and then start
the local HTTP service:

```bash
export PG_DSN='postgresql://agent_memory:replace-with-password@127.0.0.1:5432/agent_memory'
export ES_HOSTS='http://127.0.0.1:9200'

uv run --no-sync -- ./scripts/run-server.sh \
  --auth-mode dev \
  --host 127.0.0.1 \
  --port 8137 \
  local-real-storage.yml
```

The HTTP launcher reads the top-level `profile`, passes only `memory_api` to the kernel assembly, and
expands environment variables in the configuration. Exiting the application process does not delete
data in PostgreSQL or Elasticsearch. The backend containers and their data volumes must be managed
separately.

## 7. Why the Example Prefers the PostgreSQL Profile

`deploy/docker/postgres/docker-compose.yml` already maps PostgreSQL `5432` and Elasticsearch `9200`
to the host, so they can be accessed directly by a host-side Python process.

Although the Redis/Milvus profiles expose Milvus and Elasticsearch, their current Compose files do
not map Redis `6379` to the host. Therefore, a "host application + Redis/Milvus/ES" setup cannot reuse
the existing Compose files unchanged. It requires a Compose override or a storage-only Compose file
that adds a controlled Redis port mapping. Do not put container-only addresses such as
`redis://redis:6379` or `http://milvus:19530` in a host-side configuration.

## 8. Configuration Shape Comparison

### Starting Local HTTP

The HTTP launcher accepts a service-layer configuration:

```yaml
profile: local-profile
memory_api:
  globals: {}
  kv_store: {}
```

The startup command can accept one or more YAML/JSON files:

```bash
./scripts/run-server.sh --auth-mode dev config.yml
```

### Calling MemoryAPI Directly

`jiuwen_memory.config.Config` accepts the kernel configuration itself:

```yaml
globals: {}
kv_store: {}
```

To read this form without a `memory_api` wrapper directly, use:

```python
from jiuwen_memory.api import assemble
from jiuwen_memory.config import Config

api = assemble(config=Config.from_yaml("memory-api.yml"))
```

This form also expands `${VAR}` / `${VAR:-default}` placeholders from the process environment.

## 9. Choosing Between HTTP and MemoryAPI

The HTTP service exposes all 38 `MemoryAPI` methods one to one through
`POST /v1/<method_name>`. Request names, nesting, required fields, and defaults match the same-named
method. A successful response is the JSON representation of the original return value, without an
additional envelope. `security` is the only parameter not accepted from the request body; the
authentication runtime constructs and injects it.

All ordinary methods are exposed, so the choice usually depends on how the application runs:

- call `MemoryAPI` directly for in-process latency, Python type checking, and original Python
  objects;
- use HTTP for cross-language or cross-process access;
- an asynchronous HTTP route is still a normal request-response operation: the service waits for
  the same-named async method and does not create another job.

### Write Routing Coordinates: `coords`

HTTP/CLI supports request-level `system_metadata.coords` for `add`, `add_async`, `batch_add`, and
`batch_add_async`. This is transient business context, not ordinary persisted metadata. The parser
validates it separately as `dict[str, str]` and passes it unchanged to MemoryAPI; other metadata
keeps its original type validation.

After configuring `test-u1-agent` as above, for example, send this JSON to `POST /v1/add` with
`Authorization: Bearer test-u1-agent`:

```json
{
  "content": "I prefer Python, and our team requires two reviewers for code reviews",
  "scope": {
    "org": "local",
    "user": "u1",
    "agent": "a1",
    "session": "s1"
  },
  "system_metadata": {
    "infer": "true",
    "coords": {
      "team": "t"
    }
  }
}
```

This also requires a named-space-capable engine such as `cloud`, space permissions, and a `router`
declaring the `team` coordinate and memory classes. Create candidate spaces and required memberships
first. Dev identity configuration does not perform this setup. Actual routing and extraction counts
depend on the classes and model output; exactly two memories are not guaranteed.

- `coords` accepts `{}` but rejects `null`, arrays, and non-string keys or values. The kernel still
  validates coordinate and identity restrictions.
- Batch methods accept it only in the request-level `system_metadata`, not in individual `items`.
- This does not extend `user_metadata`, `MemoryPatch`, or `check_write`, or allow arbitrary nested metadata.
- Retrieval still uses `context.extensions.coords`, a different path from writes.


### CLI Uses the Same Parameters

CLI exposes all 38 API methods as same-named commands, preserves parameter names, and accepts
complex objects as JSON. For example:

```bash
uv run --no-sync -- ./scripts/run-cli.sh --auth-mode dev add \
  --content 'CLI write test' --scope '{"org":"local","user":"developer"}'
```

Local mode calls the API directly. `--server http://127.0.0.1:8137` sends the same JSON request over
HTTP and returns the original response value. Without dev mode or an injected authenticator, local
business calls return 503. Remote authentication is controlled by the server; CLI sends
`AGENT_MEMORY_API_KEY` as a Bearer credential and rejects combining `--server` with local
`--auth-mode dev`. The default in-memory backend does not persist between CLI processes; use a
`batch` session, persistent storage, or a long-running HTTP service for repeated calls.
See the [CLI guide](../../../jiuwen_memory_entry/cli/DESIGN.md) for the full parameter contract.

## 10. Runtime and Security Considerations

- The default in-memory stack is lost when the process exits. The lifecycle of real backend data is
  determined by Docker volumes.
- Local scripts do not read `.env` automatically. Use `export` in the shell or inject environment
  variables through another process manager.
- Bind the reference HTTP service to `127.0.0.1` during development instead of exposing it directly
  to the public internet.
- HTTP actors come only from the authentication context; `actor_*`, `identity`, and other identity
  claims in the request body are rejected.
- In the default `required` mode, a launcher without a production authentication runtime returns
  503 and never falls back to an empty or payload-provided identity.
- Without a map, dev defaults to the fixed `local/developer` USER identity; ROOT requires explicit
  configuration. With a map, test selectors
  choose the identity. Both still run authorization, are for isolated functional tests only,
  and require loopback binding by default.
- Production environments should provide a trusted authentication runtime together with TLS, rate
  limiting, timeouts, monitoring, backups, and reliable process management.
- Before the application exits, call `runtime.close(wait=True)` to wait for and release
  the in-process ingestion worker pool.

## 11. Related Documentation

- [Deployment Overview](<Deployment Overview.md>)
- [Containerized Deployment](<Containerized Deployment.md>)
- [Storage API documentation](<../API Docs/storage.md>)
- [Retrieval API documentation](<../API Docs/retrieval.md>)
- [HTTP startup script](../../../scripts/run-server.sh)
