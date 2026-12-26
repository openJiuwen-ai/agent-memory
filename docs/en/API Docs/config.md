# Configuration and Assembly Guide

Last revised: 2026-11-06

Agent Memory configuration is more than a way to pass YAML fields to a constructor. It is a
lightweight assembly mechanism built around a default topology, Producer registries, named
instances, and dependency references. This guide explains how configuration is organized,
merged, resolved, and assembled, as well as which fields support runtime late binding.

This document reflects the current code. The following source files are authoritative:

- [`config.py`](../../../jiuwen_memory/config/config.py)
- [`context.py`](../../../jiuwen_memory/config/context.py)
- [`defaults.py`](../../../jiuwen_memory/config/defaults.py)
- [`config_source.py`](../../../jiuwen_memory/config/config_source.py)
- [`project.py`](../../../jiuwen_memory/config/project.py)
- [`active.py`](../../../jiuwen_memory/config/active.py)
- [`binding.py`](../../../jiuwen_memory/config/binding.py)
- [`routing.py`](../../../jiuwen_memory/config/routing.py)
- [`factory.py`](../../../jiuwen_memory/common/factory/factory.py)
- [`assembly.py`](../../../jiuwen_memory/api/memory_api_impl/assembly.py)
- [`config_loader.py`](../../../jiuwen_memory_entry/core/config_loader.py)
- [`profiles.py`](../../../jiuwen_memory_entry/core/profiles.py)
- [`server.py`](../../../jiuwen_memory_entry/core/server.py)

## 1. Configuration Model Overview

Configuration falls into four main categories:

| Category | Purpose | Primary activation time |
|---|---|---|
| Assembly topology | Select component implementations, declare instances, and connect dependencies | `assemble()` |
| Global parameters | Provide capability flags and shared parameters to multiple components | Primarily during `assemble()` |
| `ConfigSource` | Late-bind models, credentials, connection addresses, and Prompts | Runtime call path |
| `PolicyManager` | Manage lifecycle, Space, and other business policies | Runtime |

The core configuration structure is:

```text
Namespace
  └── Named instance
        ├── target
        ├── params
        └── new_instance
```

For example:

```yaml
constructor:
  default:
    target: hybrid
    params:
      storage: default
      chunker: default
      embedder: default
```

In this example:

- `constructor` is `IndexBuilderProducer.TOP_NAME` and identifies the IndexBuilder configuration namespace.
- `default` is the named instance.
- `hybrid` is an implementation target registered with `IndexBuilderProducer`.
- `storage: default` references `storage.default`.
- `chunker: default` references `chunker.default`.
- `embedder: default` references `embedder.default`.

Therefore, `target` means "which implementation is selected for this abstract interface." It is
not a constructor parameter.

## 2. Complete Assembly Flow

Both SDK and service deployments eventually enter `assemble()`:

```text
SDK
  Config.from_dict / Config.from_yaml
                 ┬
                 ├─> assemble
                 │     ├─ Register every Producer target
HTTP / MCP       │     ├─ Clear the named-instance cache for this assembly
  load_layer     │     ├─ Merge default_context with user overrides
  -> load_config │     ├─ Assemble ConfigSource first
  -> memory_api ─┴     ├─ Assemble KV / Storage / IngestJob
                       ├─ Recursively assemble Engine and its dependencies from root references
                       └─ Return Kernel
```

`Kernel` currently contains:

| Field | Purpose |
|---|---|
| `api` | Surface-independent `MemoryAPI` entry point |
| `kv` | Source-of-truth KV handle assembled from `kv_store.default` |
| `storage` | Unified Storage used by upper layers; defaults to `CompositeStorage` |
| `ingest_jobs` | Controller for long-running ingestion jobs |
| `space` | SpaceManager |
| `config_source` | Runtime late-binding configuration source |

Components are not created in the order in which they appear in YAML. Assembly starts from the
root references in `ROOT_PARAMS` and follows each builder's `dep()` calls recursively. A named
instance that is not referenced by a root component or another component is not created
automatically.

## 3. Configuration Entry Points

### 3.1 SDK

The SDK can construct kernel configuration directly:

```python
from jiuwen_memory.api import assemble
from jiuwen_memory.config import Config

config = Config.from_dict(
    {
        "globals": {
            "vector_enabled": True,
            "graph_enabled": False,
        },
        "kv_store": {
            "default": {
                "target": "sqlite",
                "params": {
                    "db_path": "./data/memory.db",
                },
            }
        },
    }
)

api = assemble(config=config)
```

It can also read a YAML file that contains kernel configuration only:

```python
config = Config.from_yaml("./memory-config.yml")
api = assemble(config=config)
```

`Config.from_yaml()` parses YAML and expands `${ENV_VAR}` / `${ENV_VAR:-default}` from the process
environment. When the configuration text does not live on disk (for example it comes from a config
center or a database), use `Config.from_yaml_str(yaml_text, DASHSCOPE_API_KEY="sk-...")`. Expansion
resolution order is **explicit argument > process environment > the `:-` default**; passing `None`
as an explicit argument behaves like omitting it and falls through to the next source.
Only single-level placeholders are supported: nesting (for example `${A:-${B}}`), a `}` inside a
default value, and any escape syntax for a literal `${...}` are all unavailable. Such input raises
`ValidationError` during parsing instead of silently producing a wrong value.
`Config.from_dict()` is the pure-data entry point and does not expand anything.

### 3.2 HTTP, MCP, and Deployment Configuration

Deployment configuration adds a service-level wrapper around the kernel configuration:

```yaml
profile: docker

policies:
  scope.require_space: "true"

memory_api:
  globals:
    vector_enabled: true
    graph_enabled: false

  kv_store:
    default:
      target: redis
      params:
        url: "${REDIS_URL:-redis://redis:6379/0}"
```

| Field | Purpose |
|---|---|
| `profile` | Service startup profile; not a kernel component namespace |
| `policies` | Convenience policy configuration passed to `PolicyManager` |
| `http.dev_identities` | Test identity map read by the HTTP development launcher; not kernel configuration |
| `memory_api` | Kernel configuration actually passed to `Config.from_dict()` and `assemble()` |

HTTP/MCP startup performs the following steps:

1. Read YAML or JSON.
2. Expand `${VAR}` and `${VAR:-default}`.
3. Merge the service-level configuration layers.
4. Select only the `memory_api` section.
5. Construct the kernel `Config`.
6. Call `assemble()`.

Do not pass a complete deployment configuration containing `profile`, `policies`, and
`memory_api` directly to the kernel `Config`. Fields such as `profile` would be treated as unknown
Producer namespaces.

### 3.3 HTTP Development Tests: Multiple Identities

By default, `--auth-mode dev` ignores credentials and uses the fixed `local/developer` USER identity.
Its own scope is accessible; cross-org/user writes and searches return 403 unless separately authorized.
To test space administration, membership permissions, or multiple users, add the following fragment
to your own deployment configuration. Keep your existing `memory_api` storage, model, engine, and
permission settings; a separate test configuration file is not required:

```yaml
http:
  dev_identities:
    test-ops:
      actor:
        org: local
        user: ops
      role: admin
    test-u1:
      actor:
        org: local
        user: u1
    test-u2:
      actor:
        org: local
        user: u2
    test-agent:
      actor:
        org: local
        agent: a1
        session: s1
```

`http` is a sibling of `memory_api`, not a child of `memory_api` or `globals`.
This fragment only configures test identities; it does not create spaces, add members, or enable routing.

```bash
bash scripts/run-server.sh --auth-mode dev --host 127.0.0.1 --port 8137 /path/to/config.yml
```

Use `Authorization: Bearer test-u1` to select user u1, or `X-API-Key: test-u1`.
A non-empty Bearer value takes precedence when both are present. These values select server-defined
test identities; they are not production API keys.

| Setting | Constraints |
|---|---|
| Map key, such as `test-u1` | Non-empty string without whitespace; chosen by the tester |
| `actor` | Only `org`, `space`, `user`, `agent`, and `session`; all values must be strings, with a non-blank `org` |
| `role` | Optional; defaults to `user`; accepts `user`, `admin`, or `root` |

Behavior:

- Read only when HTTP `dev` mode is explicitly enabled; this configuration never changes `required` into dev.
- Without a map, the fixed identity remains. With a map, missing or unknown selectors return 401,
  without falling back to `developer`.
- The map must be a non-empty object, not `{}`, `null`, or a list. Invalid settings fail before binding.
- Settings are loaded at startup; restart after changes. Under the top-level merge rules in section 9,
  a later `http` section replaces the earlier section in full.
- Authentication headers select the identity. Changing `scope.user` in the body does not switch the
  caller; `scope` remains the business target.
- Fixed and mapped DEV use the real Authorizer, never allow_all. Admin remains org-bound and does not
  automatically gain space content access; acting for a user requires a valid delegation.
- Actors require a non-empty org and exactly one user or agent; business scopes are separate.
- Explicit memory_api.security takes precedence over the HTTP DEV convenience configuration.

For local cross-org administration, explicitly configure a fixed ROOT identity. HTTP, CLI, and MCP
can load this service configuration:

```yaml
memory_api:
  security:
    default:
      target: standard
      params:
        authenticator:
          target: dev
          params:
            role: root
```

The trusted configuration field `role` accepts user/admin/root and defaults to user. Invalid values,
including null, fail startup. Fixed role and identities are mutually exclusive; mapped roles belong
to individual entries. Explicit ROOT still ignores credentials: every caller able to connect shares
its privileges. Keep it loopback-only and never use it in production. Scripts relying on the former
fixed DEV ROOT default must opt in using this configuration.

#### Migrating management entry points from default USER

This change affects more than cross-principal add/search. API method names are also CLI commands
and HTTP `/v1/<method>` routes; MCP tools use the `memory_` prefix. HTTP `--auth-mode dev`, local
CLI `--auth-mode dev` / `InProcessClient(dev_authentication=True)`, and MCP
`JIUWEN_MEMORY_MCP_AUTH_MODE=dev` all default to USER when role is omitted.

| Entry point | Default USER | Migration and boundary |
|---|---|---|
| `audit` / `memory_audit` | 403 | Set `params.role: root`. READ_AUDIT has an ADMIN minimum, but this endpoint targets a system-root resource, so ADMIN also gets 403; filters cannot grant access |
| `verify_audit` / `memory_verify_audit` | 403 | Set `params.role: root`. After authorization, an absent integrity provider returns `unsupported`, not successful verification |
| `admin_get`, `admin_set`, `admin_all` | 403 | Set `params.role: root`; these use root-scope ADMINISTER_SYSTEM, not org-level MANAGE_POLICY |
| `create_space` | 403 | `params.role: admin` can create spaces in the fixed identity's local org; cross-org creation requires root |
| `get_space_policy`, `set_space_policy`, `list_space_members`, `add_space_member`, `remove_space_member`, `update_space`, `archive_space`, `delete_space` | No implicit ROOT bypass | With space authorization enabled, ownership/effective membership governance, the operation, and grant ceilings decide access. A USER with governance rights may still succeed; ADMIN alone does not replace those rights. Use explicit root only to restore global local-debug privileges |
| MANAGE_PRINCIPAL / MANAGE_POLICY actions | Rejected by the role gate | The action contracts require at least ADMIN in the same org; system-root/cross-org resources require ROOT. These are not generic published principal-management network endpoints or the actions used by the space membership/policy APIs above |

For local-org space creation only, change `role: root` in the example to `role: admin`. Audit
queries, verification, and global runtime policies require root. Do not add allow_all or payload
roles to bypass a 403; ADMIN is not a content-access superuser. Restart after changing role.
Mapped DEV identities specify role on each mapping entry, not alongside a fixed role.

Save the configuration in your existing service configuration (for example `dev-management.yaml`):

```bash
bash scripts/run-server.sh --auth-mode dev --host 127.0.0.1 dev-management.yaml
bash scripts/run-cli.sh --auth-mode dev --config dev-management.yaml audit --filters '{}'
JIUWEN_MEMORY_MCP_AUTH_MODE=dev bash scripts/run-mcp.sh dev-management.yaml
```

Programmatic local CLI uses `InProcessClient(["dev-management.yaml"], dev_authentication=True)`.
Remote CLI roles come from the HTTP server configuration; client-side dev mode cannot elevate them.

The standard HTTP launcher reads this configuration. Local CLI `--auth-mode dev` still uses its
default fixed identity and does not automatically read `http.dev_identities`. Remote CLI can send
the matching Bearer selector through `AGENT_MEMORY_API_KEY=test-u1`. Programmatic callers can use
the public `build_dev_authenticator(identities=...)` helper to construct a test authenticator.

DEV is loopback-only with no environment override. Containers requiring 0.0.0.0 must use required
with an API Key/Trusted runtime declaring remote exposure. Mapping is not production authentication.

## 4. Basic Configuration Structure

### 4.1 `globals`

`globals` stores shared parameters used across components:

```yaml
globals:
  vector_enabled: true
  graph_enabled: false
  rerank_enabled: true
  layers_index_enabled: true

  embedder_dim: 1024
  chunk_size: 512

  llm_model: qwen-plus
  llm_base_url: https://example.com/v1
  llm_api_key: ${LLM_API_KEY}
  llm_timeout: 300
  llm_max_retries: 0
  embedder_timeout: 300
  embedder_max_retries: 0
```

OpenAI-compatible LLM and Embedder calls wait for at most 300 seconds by default and do
not use SDK-internal retries; TCP connect is fixed at 5 seconds. `*_timeout` must be a finite
positive number, and `*_max_retries` must be an integer not less than 0. Increase the
relevant timeout explicitly for slow reasoning models instead of relying on the implicit
SDK default. Invalid values fail during assembly.

Components read parameters through `config.get(key, default)` with the following precedence:

```text
Current instance params
  > globals
  > implementation default
```

For example:

```yaml
globals:
  embedder_dim: 1024

embedder:
  default:
    target: hashing
    params:
      tokenizer: default
      embedder_dim: 768
```

When the Hashing Embedder builder reads `embedder_dim`, the instance-level value `768` takes
precedence over the global value.

A parameter takes effect only if a builder explicitly reads it. `globals` is not a universal
configuration center that automatically injects arbitrary fields.

### 4.2 `prompts`

Prompts use a dedicated top-level section:

```yaml
prompts:
  extract:
    preference: "Extract user preferences and return the agreed JSON format."
  consolidate:
    preference: "Decide whether the candidate should be added, updated, superseded, or ignored."
  reflect:
    preference: "Review the candidate before persistence."
```

During assembly, `prompts` is placed in `AssemblyContext.globals["prompts"]` for use by
`PromptRegistry`.

Callers normally pass only a Prompt key:

```python
system_metadata = {
    "_extract_prompt_preference": "preference",
}
```

Business APIs should not pass complete Prompt text.

### 4.3 Component Namespaces

Each Producer uses a unique `TOP_NAME` as its configuration namespace:

```yaml
kv_store:
  default:
    target: redis
    params:
      url: redis://localhost:6379/0

vector_store:
  default:
    target: milvus
    params:
      uri: http://localhost:19530
      dim: 1024

constructor:
  default:
    target: hybrid
    params:
      store_manager: default
      chunker: default
      embedder: default
```

Common namespaces include:

| Category | Namespaces |
|---|---|
| Shared components | `tokenizer`, `chunker`, `embedder`, `llm`, `reranker`, `normalizer`, `asr` |
| Ingest | `ingestor` |
| Storage | `store_manager`, `domain_store`, `recaller`, `kv_store`, `vector_store`, `fulltext_store`, `graph_store` |
| Construction | `extractor`, `classifier`, `constructor`, `dedup`, `evolver` |
| Retrieval | `query_parser`, `fuser`, `discloser`, `retriever` |
| Control | `engine`, `scheduler`, `permission`, `policy`, `lifecycle` |
| Security | `security`, `authenticator`, `authorizer`, `cryptography`, `key_provider`, `privacy`, `human_authenticator` |

See the API reference for each layer and the registered Producer targets for the available target
values.

### 4.4 Normalizer Capability Routing

The default assembly uses `normalizer.default=passthrough` and `ingestor.default=simple`. The
`simple` Ingestor references `normalizer.default` and checks the input modality against
`Normalizer.modalities()` before normalization.

Multimodal deployments can use the `routing` Normalizer to select an implementation by modality:

```yaml
normalizer:
  default:
    target: routing
    params:
      fallback: passthrough
      routes:
        video:
          target: video
          params:
            asr_port: video
            llm_port: video_text
            vlm_port: video_vision
```

During assembly, `routing` checks that every route key is included in the target Normalizer's
`modalities()`. Routing `video` to the text-oriented `passthrough` target therefore makes
`build_kernel()` raise `ValidationError`. At runtime, input outside the assembled capability set
raises `UnsupportedCapabilityError` before any MemoryUnit, Storage write, or index write is
produced. `passthrough` only supports `TEXT` and `CODE` that are already UTF-8 text. CODE input must
be source text; passthrough does not read source files. Only TEXT retains the compatibility fallback
that treats `uri` as text when `data` is empty. PDF/Office `DOCUMENT` inputs require a dedicated
parsing Normalizer. See [`examples/config_multimodal.yml`](../../../examples/config_multimodal.yml)
for the complete video dependency configuration.

### 4.5 Privacy Classification and User Access Control

User access control governs a person's access to sensitive memories. Agent-facing controls
over obtaining, processing, and using sensitive memories are called usage control. This
section covers user access control; ordinary agent calls continue to use redacted content.

Privacy protection and storage encryption have separate switches. `globals.privacy_enabled`
controls redaction and user access control; `globals.storage_encryption_enabled` protects ordinary
storage at rest. Enabling either capability does not enable the other.

The default levels are S1 public (`allow`), S2 personal data (`redact`), and S3 credentials
(`redact`). `reveal` defaults to true but still requires fresh human proof and resource
authorization. `allow` is a direct-write exemption: original text may reach ordinary models
and responses. Only `redact` fragments receive the protected processing and user access control path.

1. Install `pip install -e ".[security]"` and configure an explicit cryptography dependency
   and a private fragment state path. Use the
   [complete overlay](../../../examples/privacy-human-view.yml); inject its
   `JIUWEN_PRIVACY_MASTER_KEY` through deployment key management, never source control.
2. Merge its component definitions into the existing `memory_api` configuration, retaining
   authentication and authorization. Passing two service files can replace the entire
   top-level `memory_api` section instead of merging its components. HTTP/MCP use
   the `memory_api` envelope; direct SDK assembly receives its contents. Memories and raw
   messages in every assembled logical KV must be empty or migrated before enabling privacy.
   Changing the request Scope does not bypass validation; automatic migration is unavailable.
3. For original-text viewing, configure `human_authenticator.default` with an RP ID matching
   the public origin hostname. Only `http://localhost[:port]` permits HTTP; other origins
   require fixed HTTPS. Preserve Host through reverse proxies and disable response caching
   and body logging. The server needs neither an interactive desktop nor Windows Hello.
4. A trusted operator issues a high-entropy, one-use invitation of at least 32 characters.
   Configure only its lowercase SHA-256 digest and a fixed USER Scope in `enrollment_invites`,
   and deliver the code separately to that person. The default empty list issues no new
   invitations. Machine API keys cannot enroll people; the user still needs ordinary read access.
5. Open `/security/privacy` and enroll a device Passkey with the invitation. Use the complete
   Scope, unit ID, and current `system_metadata.privacy_revision` from a protected result to
   verify and view the current full memory text. Fragments with reveal disabled remain
   placeholders. Changes or invalid snapshots require a fresh snapshot and verification.

Ordinary SDK/MCP and retrieval flows continue to follow the configured write policy and do
not receive human decryption authority. Disabling privacy stops new protection and viewing,
preserving policies and existing placeholders. Rebuild the Runtime after policy changes.
Redacted writes and recall work without a human authenticator.

Only inline TEXT/CODE is supported; URI, asset, document, and file-watcher combinations are
rejected. Default regex rules do not detect all semantic privacy, and an explicit `rules`
list replaces all built-in rules. LLM classification and per-level cloud, sharing, and
automatic hard-deletion enforcement remain TODO. Protect private state paths, control
metadata, and backups through deployment controls; validate real devices and browsers.
See [S08](../../specs/S08-config.md#隐私配置) for defaults and
[S10](../../specs/S10-security.md#隐私保护与用户访问控制) for the protocol and trust boundary.

### 4.6 Memory Poisoning Detection

The memory guard scans memory content after privacy redaction and before persistence,
deciding allow, flag, or block by severity and source trust. It prevents injected persistent
instructions from being written to memory. It is configured independently of privacy (4.5):
privacy governs what content is retained; the guard governs whether poisoned content may
persist.

`globals.memory_guard_enabled` toggles the capability and defaults to whether a `memory_guard`
section is present. v1 offers only `memory_guard.default.target: regex` (a standard-library
detector with no extra dependencies); model detectors are reserved and not wired in.
`params.mode` selects `enforce` (default, real blocking) or `observe` (canary mode, block
downgraded to flag for assessing false positives before enforcement); `params.on_error`
controls detector failure handling (`flag` default / `allow` / `block`); `params.rule_overrides`
enables or disables rules by name — v1 accepts only `enabled: bool` per rule, e.g.
`{credential_exfiltration: {enabled: false}}`; unknown rule names are rejected at
assembly time, and the full rule-name list is in
[S08](../../specs/S08-config.md#记忆投毒检测配置).

1. Overlay [memory_guard.yml](../../../examples/security/memory_guard.yml) onto an existing
   `memory_api` configuration; no models, databases, or extra dependencies are required.
2. Verify blocking by writing poisoned content: with `build` a blocked batch is rejected
   atomically before any write (a `ValidationError` is raised and nothing persists); with
   `build_grouped` blocked units are reported as per-unit `FAILED` receipts while allowed
   units still commit, so a blocked unit can be retried safely after remediation. Flagged
   units persist with a `system_metadata["memory_guard_verdict"]` audit marker (not consumed
   by retrieval in v1).
3. Prefer `observe` canary mode before enforcing to assess false-positive impact.

See [S08](../../specs/S08-config.md#记忆投毒检测配置) for defaults and
[S10](../../specs/S10-security.md#记忆投毒检测护栏) for the protocol and decision table.

## 5. Named Instance Structure

### 5.1 Full Form

```yaml
kv_store:
  default:
    target: redis
    params:
      url: redis://localhost:6379/0
    new_instance: false
```

| Field | Required | Purpose |
|---|---:|---|
| `target` | Yes | Implementation name registered with the Producer |
| `params` | No | Implementation parameters and dependency references |
| `new_instance` | No | Whether to bypass the named-instance cache; defaults to `false` |

### 5.2 Shorthand Form

When an instance has no parameters, the target can be written directly:

```yaml
kv_store:
  default: memory

fuser:
  default: rrf
```

This is equivalent to:

```yaml
kv_store:
  default:
    target: memory

fuser:
  default:
    target: rrf
```

## 6. Dependency References

A component builder resolves dependencies through the corresponding Producer's `dep()` method.

### 6.1 Named References

A string references a named instance in another namespace:

```yaml
storage:
  default:
    target: composite
    params:
      kv_store: default
      vector_store: default
```

During assembly, these references resolve to:

```text
KvProducer.build_named("default")
VectorProducer.build_named("default")
```

References to the same name under the same Producer hit the same instance cache. This is the main
mechanism by which Construction, Retrieval, and Control share the same Storage, Embedder, and
Tokenizer instances.

### 6.2 Anonymous Inline Instances

A mapping creates an anonymous instance:

```yaml
query_parser:
  default:
    target: simple
    params:
      tokenizer:
        target: whitespace
      llm:
        target: echo
```

An anonymous instance:

- Does not need to be declared in the corresponding namespace in advance.
- Is not stored in the named-instance cache.
- Is created again every time the dependency is resolved.
- Is unsuitable for a Store, Embedder, or Tokenizer whose state must be shared across components.

### 6.3 Default Dependencies

Suppose a builder calls:

```python
EmbedderProducer.dep(config, default="hashing")
```

If `params` does not configure `embedder`, the system creates an anonymous `hashing` Embedder.

This keeps the default path runnable, but it may bypass a user-declared `embedder.default`.
Therefore, when overriding an instance with several dependencies, explicitly retain every named
dependency that should still be used.

### 6.4 A String Is Not Always a Dependency

A string in `params` represents a named reference only when a builder reads it through a
Producer's `dep()` method.

```yaml
params:
  storage: default
  collection: agent_memory_vectors
```

- `storage` is read by `StorageProducer.dep()` or `StorageProducer.resolve()` and is a named reference.
- `collection` is read by `config.get()` and is an ordinary string.

The configuration parser does not infer whether a string is a dependency from its contents.

## 7. Instance Sharing

Named instances are shared by default:

```yaml
embedder:
  default:
    target: openai
```

If both Construction and Retrieval reference:

```yaml
params:
  embedder: default
```

both receive the same `embedder.default` instance.

The default configuration uses the same sharing mechanism:

```text
Kernel
  ├── storage.default
  │    ├── kv_store.default
  │    ├── vector_store.default
  │    ├── fulltext_store.default
  │    └── graph_store.default
  │
  └── engine.default
       ├── constructor.default -> storage.default
       ├── retriever.default   -> storage.default
       ├── evolver.default     -> storage.default
       └── lifecycle.default   -> storage.default
```

By default:

- Kernel, Engine, and Retriever use the same `Storage` instance.
- Construction and Retrieval use the same underlying Embedder.
- Writes and recalls use the same set of Stores.
- Store ports exposed by `CompositeStorage` may be authorization proxies, but each proxy still
  delegates to the corresponding named Store.

### 7.1 `new_instance`

```yaml
llm:
  isolated:
    target: openai
    new_instance: true
    params:
      llm_model: qwen-plus
```

Every reference to `llm.isolated` creates a new instance and does not populate the named-instance
cache.

Use this setting only when a component explicitly requires instance isolation. Applying
`new_instance: true` to a stateful Store can cause writers and readers to connect to different
instances.

## 8. Default Configuration and User Overrides

`assemble()` first creates the built-in default configuration and then merges user
configuration over it.

The default configuration is an in-process stack that can run offline:

```text
kv_store.default       -> memory
vector_store.default   -> memory
fulltext_store.default -> memory
graph_store.default    -> memory
storage.default        -> composite

embedder.default       -> hashing
llm.default            -> echo
constructor.default    -> hybrid
retriever.default      -> pipeline
engine.default         -> in_memory
```

Users normally declare only the parts that differ from the defaults:

```yaml
kv_store:
  default:
    target: redis
    params:
      url: redis://redis:6379/0

vector_store:
  default:
    target: milvus
    params:
      uri: http://milvus:19530
      dim: 1024
```

The default `storage.default` already references `kv_store.default` and `vector_store.default`.
Replacing the Store targets is therefore sufficient; the complete Storage configuration does not
need to be declared again.

## 9. Merge Rules

### 9.1 Kernel Configuration Merge

Built-in and user configuration are merged as follows:

- `globals`: overridden by field.
- Namespace: named instances are overridden or added by instance name.
- Same named instance: the complete `RawSpec` is replaced.
- `params` inside the same named instance: not deep-merged.

For example, the default configuration contains:

```yaml
constructor:
  default:
    target: hybrid
    params:
      storage: default
      chunker: default
      embedder: default
```

The user configuration contains:

```yaml
constructor:
  default:
    target: hybrid
    params:
      layers_index_enabled: false
```

After the merge, the three default dependency references are gone and only
`layers_index_enabled` remains. The Hybrid builder may fall back to anonymous default
Chunker/Embedder instances, bypassing user-configured named instances.

The recommended form is:

```yaml
constructor:
  default:
    target: hybrid
    params:
      storage: default
      chunker: default
      embedder: default
      layers_index_enabled: false
```

If a parameter is a shared capability flag, placing it in `globals` is preferable:

```yaml
globals:
  layers_index_enabled: false
```

This avoids replacing `constructor.default` entirely.

### 9.2 Merging Multiple Deployment Files

HTTP/MCP can load several configuration files in sequence, but the service-level configuration
uses only a shallow top-level merge:

```text
base.yml
  memory_api: {...}

prod.yml
  memory_api: {...}
```

The later `prod.yml.memory_api` replaces `base.yml.memory_api` as a whole. Fields inside the two
`memory_api` sections are not merged.

Therefore:

- Do not split one kernel configuration across several deployment files.
- Multiple files are better suited to overriding service-level fields such as `profile` and
  `policies`.
- Keep kernel-specific differences together in a single `memory_api` section.

## 10. Backend Configuration Example

The following configuration uses Redis, Milvus, and Elasticsearch while disabling graph and
layered indexes:

```yaml
profile: docker

memory_api:
  globals:
    vector_enabled: true
    graph_enabled: false
    rerank_enabled: true
    layers_index_enabled: false
    embedder_dim: 1024
    chunk_size: 512

    llm_model: qwen-plus
    llm_base_url: https://dashscope.aliyuncs.com/compatible-mode/v1
    llm_api_key: "${LLM_API_KEY}"
    llm_timeout: 300
    llm_max_retries: 0

    embedder_model: bge-m3
    embedder_base_url: "${EMBEDDER_BASE_URL}"
    embedder_api_key: "${MODEL_API_TOKEN}"
    embedder_timeout: 300
    embedder_max_retries: 0

  llm:
    default:
      target: dashscope

  embedder:
    default:
      target: openai

  tokenizer:
    default:
      target: jieba

  kv_store:
    default:
      target: redis
      params:
        url: "${REDIS_URL:-redis://redis:6379/0}"

  vector_store:
    default:
      target: milvus
      params:
        uri: "${MILVUS_URI:-http://milvus:19530}"
        collection: agent_memory_vectors
        dim: 1024
        metric_type: COSINE

  fulltext_store:
    default:
      target: elasticsearch
      params:
        hosts: "${ES_HOSTS:-http://elasticsearch:9200}"
        index: agent_memory_fulltext
        text_analyzer: english
```

The following components are not explicitly overridden and continue to use the default topology:

- `storage.default=composite`
- `constructor.default=hybrid`
- `normalizer.default=passthrough`
- `ingestor.default=simple`
- `retriever.default=pipeline`
- `engine.default=in_memory`
- `scheduler.default=in_process`

Through named references, these components automatically use the overridden Redis, Milvus,
Elasticsearch, and model instances.

## 11. Multiple Named Instances

A namespace can declare several named instances:

```yaml
llm:
  default:
    target: dashscope
    params:
      llm_model: qwen-plus

  reasoning:
    target: openai
    params:
      llm_model: reasoning-model

extractor:
  default:
    target: llm
    params:
      llm: reasoning

classifier:
  default:
    target: llm
    params:
      llm: default
```

The assembled references are:

```text
Extractor  -> llm.reasoning
Classifier -> llm.default
```

Adding a named instance does not activate it automatically. Another component must reference it
explicitly. Likewise, registering a target does not mean that the implementation has been
assembled.

LLM late-binding endpoint keys are scoped to the instance:

```text
llm.default   -> llm.model / llm.api_key / llm.base_url
llm.reasoning -> llm.reasoning.model / llm.reasoning.api_key / llm.reasoning.base_url
```

OpenAI and DashScope instances derive this namespace from the instance name. `llm.reasoning`
therefore reads its own endpoint keys even when `config_namespace` is omitted. An explicit
`config_namespace` only selects a different shared or custom key family.

An explicit `config_namespace` must be set under the instance `params` and must be a non-empty
string. It never falls back to `globals`; blank, `null`, or other non-string values fail during
assembly. Projection and lookup share the effective namespace, so `config_namespace: custom.llm`
projects that instance's endpoint parameters to `custom.llm.*`.

`default` is the reserved main-instance name. `llm.default` uses the shared `llm.*` keys;
renaming the main instance to `primary` uses `llm.primary.*` and does not create an `llm.*` alias.

## 12. Runtime ConfigSource

`Config` and `AssemblyContext` determine the assembly topology. After that topology has been
constructed, selected configuration values can be late-bound through `ConfigSource`.

### 12.1 Default `yaml_defaults`

```yaml
config_source:
  default:
    target: yaml_defaults
```

This implementation projects the merged assembly configuration into a read-only `key -> str`
snapshot.

Common keys include:

```text
globals.vector_enabled
prompts.extract.preference
llm.model
llm.api_key
llm.base_url
llm.reasoning.model
llm.reasoning.api_key
llm.reasoning.base_url
embedder.model
embedder.api_key
embedder.base_url
kv_store.url
vector_store.uri
fulltext_store.hosts
```

`llm.<instance>.*` keys are generated only for the corresponding instance and only when it
does not explicitly override `config_namespace`; they do not share the default endpoint under
`llm.*`. With an explicit override, projection switches to the effective namespace and does not
generate endpoint keys under the original instance name. Only `llm` currently enables this
instance-scoped projection; Embedder, Reranker, ASR, and Store have not migrated yet.

It does not watch the YAML file for changes. After modifying the file, call `assemble()` again.

### 12.2 Mutable `dict`

```yaml
config_source:
  default:
    target: dict
    params:
      values:
        llm.model: qwen-plus
        llm.api_key: initial-key
        llm.base_url: https://example.com/v1
```

After assembly, product-side management code can update wired late-bound fields.
Public `assemble()` / `assemble_runtime()` do not return a `config_source` handle.
With the `dict` target, the deployer holds the same `DictConfigSource` instance and
calls `put`, instead of taking a port off Kernel.

```python
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

source.put("llm.model", "qwen-max")
source.put("llm.api_key", "new-key")
```

The next supported LLM call reads the new values.

`put()` is a configuration-center or product-management capability. It is not a business argument
to `MemoryAPI.add/search/evolve`.

### 12.3 `overlay`

`overlay` checks the primary source first and uses the fallback when the key is missing:

```yaml
config_source:
  mutable:
    target: dict
    params:
      values:
        llm.model: qwen-max

  snapshot:
    target: yaml_defaults

  default:
    target: overlay
    params:
      primary: mutable
      fallback: snapshot
```

This structure can overlay dynamic values from a configuration center on top of a YAML/defaults
snapshot.

The built-in `dict` target also loads the current `AssemblyContext` projection when it is created,
then applies `params.values` as overrides. The primary source in the example therefore already
contains most projected YAML keys. The fallback mainly handles keys that are genuinely absent
from the primary; it does not turn `dict` into a sparse source containing only `values`.

### 12.4 Current Late-Binding Scope

The main configuration fields currently connected to runtime late binding are:

- `model`, `api_key`, and `base_url` for LLM, Embedder, and Reranker.
- Connection fields for Redis, PostgreSQL, Milvus, Elasticsearch, FS, and related backends.
- Dynamic Prompts.

The following remain primarily assembly-time configuration:

- `target`
- The number of named instances
- Component dependency relationships
- Pipeline topology flags such as `vector_enabled`, `graph_enabled`, and `rerank_enabled`
- The internal port composition of `CompositeStorage`

Even if `globals.vector_enabled` exists in `ConfigSource`, changing it does not automatically add
or remove an already assembled Recaller/IndexBuilder. Such changes require reassembly.

### 12.5 `*.active`

The code can resolve keys such as `embedder.active`, `kv_store.active`, and `storage.active` to
select dynamically among preassembled instances.

However, the default YAML assembly does not register a generic `target: routing`. `*.active`
actually switches instances only when product code explicitly constructs and injects wrappers such
as `RoutingEmbedder` or `RoutingStorage`.

To switch an implementation in ordinary configuration:

1. Change the corresponding `default.target`.
2. Run `assemble()` again.

## 13. Boundary Between PolicyManager and ConfigSource

The following values are business policies and belong in `PolicyManager`:

```yaml
policies:
  rerank.enabled: "true"
  lifecycle.expired_active.target: "forgotten"
  lifecycle.superseded.target: "forgotten"
  scope.require_space: "true"
```

They can also be placed in kernel `globals.policies`:

```yaml
memory_api:
  globals:
    policies:
      rerank.enabled: "true"
      lifecycle.expired_active.target: "forgotten"
      lifecycle.superseded.target: "forgotten"
      scope.require_space: "true"
```

The following are technical component configuration and are suitable for `ConfigSource`:

- Models and credentials
- Store addresses
- Prompts
- Runtime endpoints
- Active selection among assembled instances

PolicyManager and ConfigSource are independent mechanisms and should not be mixed.

`rerank.enabled` and `globals.rerank_enabled` are also different settings. The former is a known
key in `PolicyManager`; the latter determines whether `PipelineRetriever` injects a Reranker during
assembly. In the current implementation, changing `rerank.enabled` at runtime does not rebuild the
retrieval pipeline automatically.

## 14. Configuration Validation and Error Timing

| Error | Detection time |
|---|---|
| Unknown top-level namespace | When `Config` is converted to `AssemblyContext` |
| Named instance without `target` | During configuration parsing |
| Reference to a missing named instance | While recursively assembling that dependency |
| Unregistered target | When the Producer builds that instance |
| Missing required parameter for Redis, Milvus, or another backend | When the corresponding builder is assembled |
| External service cannot be reached | On first connection or during `health()` |
| `*.active` references an instance that was not preassembled | When a Routing component resolves the active instance |

Assembly follows dependencies recursively from root components. A named instance that is not
referenced by any component is normally not built, so an invalid target or a missing backend
dependency in that instance may not surface during startup.

Deployment validation should explicitly call `health()` on assembled components that expose
health checks. A successful `assemble()` call alone does not prove that external services are
available.

## 15. Recommendations and Common Issues

1. Override `*.default` unless multiple named instances are genuinely required.
2. Use named references, not anonymous inline instances, for stateful Stores, Embedders, and
   Tokenizers.
3. When overriding a named instance, include every `params` dependency that must be preserved.
4. Put cross-component capability flags in `globals`.
5. Pass only the `memory_api` section of deployment configuration to the kernel.
6. `${VAR}` placeholders are expanded by `Config.from_yaml()` / `Config.from_yaml_str()`;
   `Config.from_dict()` never expands them, and nesting or a `}` inside a default raises
   `ValidationError`.
7. Do not split `memory_api` across multiple deployment files.
8. Prefer `ConfigSource` for runtime credential or connection-address changes.
9. Reassemble after changing a target, dependency topology, or instance count.
10. Do not use the string `"false"` as the Boolean value `false`.

The last point is particularly important. The configuration system does not convert every string
to a Boolean uniformly, and some builders use Python truth-value testing directly:

```yaml
globals:
  vector_enabled: "false"  # A non-empty string may be treated as True
```

Write this instead:

```yaml
globals:
  vector_enabled: false
```

When an environment variable controls a Boolean flag, the caller must convert it explicitly or
confirm that the corresponding builder uses a shared Boolean parser.

## 16. Summary of the Current Design

The current configuration approach can be summarized as:

```text
Default object topology
  + User overrides by named instance
  + Producer target registration
  + String dependency references
  + Named-instance cache sharing
  + ConfigSource runtime late binding
```

Its main characteristics are:

- The default configuration runs offline.
- A new implementation only needs to register a target.
- Backend and algorithm implementations can be replaced independently.
- Named references ensure that Construction and Retrieval share components.
- No central factory containing every implementation is required.

Users must understand that:

- Configuration contains implementation selection, dependency injection, and ordinary parameters.
- `params` for the same named instance are not deep-merged.
- A string may be either an ordinary value or an instance reference.
- Some errors surface only during recursive assembly or the first connection.
- `ConfigSource` can dynamically change only fields that are already wired for late binding; it
  cannot rebuild the object topology automatically.
- Factory named-instance caches are process-level class variables. Do not run multiple
  `assemble()` calls concurrently in the same process.
