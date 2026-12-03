# agent-memory docker compose 部署

使用 docker compose 将 agent-memory 接入真实后端，作为常驻 HTTP 服务运行。

本目录维护三套相互独立的部署文件：

| 模式 | Compose | 镜像 | 配置 | 环境变量示例 |
|---|---|---|---|---|
| 在线模型 | `online/docker-compose.yml` | `online/Dockerfile` | `online/config.yml` | `online/.env.example` |
| 本地模型 | `local/docker-compose.yml` | `local/Dockerfile` | `local/config.yml` | `local/.env.example` |
| PostgreSQL | `postgres/docker-compose.yml` | `postgres/Dockerfile` | `postgres/config.yml` | `postgres/.env.example` |

## 选型

| 角色 | 实现 | 形态 |
|---|---|---|
| LLM | DashScope OpenAI-compatible API（默认关闭思考） | 外部，凭 `LLM_API_KEY` |
| 嵌入 | `bge-m3`（1024 维） | 在线模型：HTTP `/v1/embeddings`；本地模型：进程内 FlagEmbedding |
| 精排 | `bge-reranker-v2-m3` | 在线模型：HTTP `/rerank`；本地模型：进程内 FlagEmbedding |
| 向量召回 | Milvus；PostgreSQL profile 改用 pgvector | 容器 |
| 关键词召回 | Elasticsearch（BM25） | 容器 |
| 真源 | Redis；PostgreSQL profile 改用 PostgreSQL KVStore | 容器 |

召回采用「向量 + 关键词」双通道，图召回关闭。HTTP 以
`POST /v1/<MemoryAPI method>` 一一暴露全部公开方法，单个内核实例随进程生命周期常驻，跨请求
保持状态。

## 前置条件

- Docker + docker compose v2。
- 分配给 Docker 的内存 **≥ 20 GB**（若默认配额偏低，请在 Docker Desktop 设置中上调）。
  全栈常驻约占用 13–18 GB。
- 网络可达：拉取镜像、访问云端 LLM 端点；在线模型模式还需能访问 `EMBEDDER_BASE_URL` /
  `RERANKER_BASE_URL`。
- PostgreSQL 模式会拉取 PostgreSQL 16 + pgvector 0.8.3 镜像，并在首次创建数据卷时自动执行
  [`scripts/pg_schema.sql`](../../scripts/pg_schema.sql)。
- 本地模型模式需通过 ModelScope 下载 bge 模型（约 4 GB，详见「预下载模型」）。
- 无 GPU：本地模型模式下嵌入/精排走 CPU 推理，功能可用，但批量写入与高并发场景下吞吐受限。

## 预下载模型（仅本地模型模式必需）

嵌入/精排使用本地 bge 模型，**不在容器启动时联网下载**。直连 HuggingFace 在部分网络环境下
并不稳定，且下载失败时索引构建会静默降级（捕获嵌入异常后记录日志并继续），导致写入看似
成功、召回却为空。建议在宿主机预先通过 ModelScope 下载至 `deploy/docker/models`，再由
compose 挂载到容器 `/models-local` 离线加载。

```bash
cd deploy/docker/local
./download-models.sh
# 等价手动步骤：
#   pip install modelscope
#   modelscope download --model BAAI/bge-m3             --local_dir ../models/bge-m3
#   modelscope download --model BAAI/bge-reranker-v2-m3 --local_dir ../models/bge-reranker-v2-m3
```

下载完成后，`deploy/docker/models/` 下应包含 `bge-m3/` 与 `bge-reranker-v2-m3` 两个目录。
`local/.env` 中的 `EMBED_MODEL` / `RERANK_MODEL` 默认即指向容器内的 `/models-local/...`，
无需修改。

## 启动

PR1-1 的全后端静态加密默认关闭。若设置 `STORAGE_ENCRYPTION_ENABLED=true`，使用
[加密部署启动器](../encryption/README.md)，它检查 Linux encrypted block volume 并覆盖
全部持久化服务目录。直接修改开关不会加密现有 named volumes，也不会迁移历史数据。

### 在线模型模式

在线模型模式不安装 `torch` / `FlagEmbedding` / `transformers`，也不挂载本地模型目录。嵌入与精排
通过外部 HTTP 服务提供：

```bash
cd deploy/docker/online
cp .env.example .env
# 编辑 .env，填写 AGENT_MEMORY_ROOT_API_KEY、GOVERNANCE_VOLUME_REFERENCE、LLM_API_KEY、MODEL_API_TOKEN、EMBEDDER_BASE_URL、RERANKER_BASE_URL
# 填写 MINIO_ROOT_USER 和 MINIO_ROOT_PASSWORD。复用既有数据卷时填写原有凭据。
docker compose config --quiet
docker compose up -d --build
```

`EMBEDDER_BASE_URL` 必须包含 `/v1`，例如 `https://models.example.com/v1`；
`RERANKER_BASE_URL` 不要包含 `/rerank`，例如 `https://models.example.com`。

LLM 默认使用 `target: dashscope`。`LLM_ENABLE_THINKING=false` 会通过 DashScope
Adapter 发送 `extra_body.enable_thinking=false`；设为 `true` 可开启思考，设为
`null` 则完全不发送该厂商字段。

### PostgreSQL 模式

该模式保留在线模型 API 与 Elasticsearch，只把 Redis KV、默认 Vector、L0 Vector、
L1 Vector 替换为同一个 PostgreSQL 实例中的四张独立表。Compose 会启动
`pgvector/pgvector:0.8.3-pg16`，不再启动 Redis、Milvus、etcd 或 MinIO：

```bash
cd deploy/docker/postgres
cp .env.example .env
# 编辑 .env，填写根密钥、GOVERNANCE_VOLUME_REFERENCE、模型凭据、端点和数据库密码
docker compose config --quiet
docker compose up -d --build
```

新安装须在 `.env` 设置实际的 `POSTGRES_PASSWORD`；用户名和密码经 `PGUSER`、`PGPASSWORD` 传给 asyncpg，无需 URL 编码。密码含字面 `$` 时用 dotenv 单引号保留原值。升级已有卷时，填写数据库已使用的密码；更改 Compose 配置不会重置库内用户密码。

PostgreSQL 健康后应用才启动。扩展和四张表由 `/docker-entrypoint-initdb.d/10-agent-memory.sql`
在空数据卷的第一次启动时创建，配置因此固定 `auto_create_schema: false` /
`create_extension: false`。默认 DDL 是 `public` schema、1024 维、COSINE/HNSW；调整
schema、表名或向量维度时，应在首次启动前同步修改 `.env`、`config.yml` 和初始化脚本。
初始化脚本不会在已有数据卷上重复执行。

### 本地模型模式

```bash
cd deploy/docker/local
cp .env.example .env
# 编辑 .env，填写 AGENT_MEMORY_ROOT_API_KEY、GOVERNANCE_VOLUME_REFERENCE、LLM_API_KEY
# 填写 MINIO_ROOT_USER 和 MINIO_ROOT_PASSWORD。复用既有数据卷时填写原有凭据。
docker compose config --quiet
docker compose up -d --build
```

首次启动顺序：etcd / MinIO → Milvus、Elasticsearch、Redis 健康后，应用才会启动
（`depends_on: service_healthy`）。本地模型模式下 bge 模型从挂载的 `/models-local` 直接加载，
全程不联网；模型在**应用首次收到请求时**载入内存，该次请求耗时较长，此后常驻复用。

查看状态与日志：

```bash
docker compose ps
docker compose logs -f agent-memory
```

## 验证

三套 profile 使用 api_key 认证，并显式启用 ROOT 密钥管理。生成独立随机根密钥填入
`AGENT_MEMORY_ROOT_API_KEY`，通过安全渠道将同一值注入调用端环境。签发和撤销记录随
`governance-data` 卷持久化。配置 `GOVERNANCE_VOLUME_REFERENCE` 时填写部署方已核查的卷保护证据标识，
例如磁盘加密策略和卷标识；普通 Docker named volume 本身不提供加密。Linux 加密启动器自动生成证据。

```bash
# 健康检查（存活 / 就绪）
curl http://localhost:8137/healthz
curl http://localhost:8137/readyz

# 认证闭环：错 key 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://localhost:8137/v1/list \
  -H 'Content-Type: application/json' -H 'Authorization: Bearer wrong-key' \
  -d '{"scope":{"org":"local","space":"","user":"developer","agent":"","session":""}}'

# 根 key 签发主体 key（明文只返回一次；此后用主体 key 访问本人范围）
USER_KEY="$(curl -fsS -X POST http://localhost:8137/v1/admin/keys \
  -H 'Content-Type: application/json' -H "Authorization: Bearer $AGENT_MEMORY_ROOT_API_KEY" \
  -d '{"actor":{"org":"local","user":"developer"},"role":"user"}' |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["key"])')"

# 写入一条记忆（首次请求会触发模型载入内存，需等待数秒）
curl -X POST http://localhost:8137/v1/add \
  -H 'Content-Type: application/json' -H "Authorization: Bearer $USER_KEY" \
  -d '{"content":"用户偏好用 Python 写代码","scope":{"org":"local","space":"","user":"developer","agent":"","session":""}}'
```

其他接口参见 [S02 MemoryAPI 规约](../../docs/specs/S02-memory-api.md)；HTTP 参数名、嵌套结构、默认值和
原返回值均与同名 `MemoryAPI` 方法一致。

## 离线安装

在与目标架构一致的联网机器上，从仓库根运行下列命令。打包端需要 Docker、Python 3.11+、
PyYAML 及足够容纳全部镜像的磁盘空间。`local` 还需先运行模型下载步骤。
`online/local` 沿用已有 Milvus、etcd 和 MinIO 数据卷，保留原 MinIO 镜像版本；
公共仓库无法拉取时，设置 `MINIO_IMAGE` 指向已验证、同版本的内部镜像。
`postgres` 使用 pgvector 和 Elasticsearch。

```bash
deploy/delivery/pack-images.sh --profile postgres --output /tmp/agent-memory-bundle
```

将完整目录传到目标机，按包内 `INSTALL.md` 校验、导入并启动。模型端点仍须在目标网络内可达。
离线包携带应用镜像、依赖镜像、配置模板和对应初始化脚本；不会复制当前部署的密钥和数据卷。

### 从固定源码构建 MinIO（online、local）

现有 MinIO 数据卷沿用 `RELEASE.2023-03-20T20-16-18Z` 的对象存储拓扑。原镜像坐标不可用时，
可以在目标架构相同的联网构建机运行以下命令。需要 Docker、Git、Python 3.11+ 及 Go 1.20.14
或支持自动选择工具链的 Go 1.21+。复用内部 Git 镜像时可传 `--repository <镜像路径或 URL>`。

```bash
python3 deploy/delivery/build_minio_image.py --output /tmp/minio-source
export MINIO_IMAGE="$(cat /tmp/minio-source/image.txt)"
deploy/delivery/pack-images.sh --profile online --output /tmp/online-bundle
# local 同样使用此 MINIO_IMAGE，先准备本地模型文件。
```

随包移交 `/tmp/minio-source/`。其中 `source.json` 记录官方 tag、源码 commit、工具链、
本次二进制和镜像摘要；`minio-source.tar.gz`、`Dockerfile`、构建脚本、`LICENSE`、
`CREDITS` 和校验清单供接收方核查。MinIO 源码按 AGPLv3 分发。脚本核实 tag 对象及提交
`05444a0f6af8389b9bb85280fc31337c556d4300`，保留原版入口脚本，并在无网络容器中检查
二进制报告的 release 和 commit。该镜像由交付方构建，摘要以实际构建记录为准。
[MinIO 官方 release](https://github.com/minio/minio/releases/tag/RELEASE.2023-03-20T20-16-18Z)

## 端口

| 服务 | 端口 | 用途 |
|---|---|---|
| agent-memory | `127.0.0.1:8137`（默认宿主机发布地址） | HTTP API |
| elasticsearch | 9200 | ES REST |
| milvus | 19530 / 9091 | SDK / healthz |
| PostgreSQL（PostgreSQL profile） | `${POSTGRES_PORT:-5432}` | 数据库连接 / 排障 |

后端端口默认发布到 `127.0.0.1`。确需远程排障时，通过 `BACKEND_BIND_ADDRESS` 指定受限接口。

## 常见调整

- **换 LLM 厂商**：同时修改 `config.yml` 的 `llm.default.target` 和 `.env` 中的
  `LLM_BASE_URL` / `LLM_MODEL`。阿里云使用 `dashscope`，通用 OpenAI-compatible
  端点使用 `openai`；不要只换 URL 而保留其他厂商的专属参数。
- **换在线模型服务**：改 `online/.env` 的 `EMBEDDER_BASE_URL` / `RERANKER_BASE_URL` /
  `MODEL_API_TOKEN`。`EMBEDDER_BASE_URL` 带 `/v1`，`RERANKER_BASE_URL` 不带 `/rerank`。
- **降低内存占用（省去 Milvus 三件套）**：将 `vector_store` 改用 Milvus Lite（pymilvus 内嵌、
  文件存储），在对应模式目录的 `config.yml` 中把 `uri` 改为本地文件（如 `./milvus.db`），并从 compose 中移除
  etcd / minio / milvus 三个服务。注意 Milvus Lite 不适用于生产环境。
- **提升中文关键词检索精度**：为 Elasticsearch 安装 IK 分词插件（需自建 ES 镜像）；默认的 standard
  分析器对中文按单字切分。

## 配置文件

服务读哪个配置由两处决定：模式目录下的 `docker-compose.yml` 把宿主机文件挂到容器 `/config/config.yml`，
同目录 `Dockerfile` 的 `CMD` 把该路径作为参数传给 `__main__.py`。即**真正"用哪个文件"的开关是 compose
里的挂载源**：

```yaml
# online/docker-compose.yml → 服务 agent-memory
volumes:
  - ./config.yml:/config/config.yml:ro    # 左 = 宿主机文件，右 = 容器内固定路径
```

配置是**两级命名空间**且会**合并覆盖内置默认**（纯内存离线栈），故配置文件只需写「与默认不同」
的部分（详见 [online/config.yml](online/config.yml)、[local/config.yml](local/config.yml) 与 `jiuwen_memory/config`）。

### 新增并启用一个配置文件

1. 在对应模式目录下新建文件，例如 `online/config.lite.yml`。globals 按键覆盖，同名实例默认整体替换，需列出该实例仍要使用的参数和依赖引用。
2. 把 compose 的挂载源指过去（**整体替换**，无需改 CMD）：

   ```yaml
   volumes:
     - ./config.lite.yml:/config/config.yml:ro
   ```
3. 重新创建容器使挂载生效（改 compose 须 recreate，`restart` 不够）：

   ```bash
   docker compose up -d agent-memory
   ```

### 多文件分层（进阶）

`__main__.py` 接收**多个**配置路径，依次叠在内置 `OFFLINE` 之上、靠后覆盖靠前。可挂多个文件并用
`command:` 覆盖 `CMD` 显式指定：

```yaml
volumes:
  - ./config.yml:/config/config.yml:ro
  - ./config.prod.yml:/config/config.prod.yml:ro
command: ["python", "jiuwen_memory_entry/http_server/__main__.py",
          "--host", "0.0.0.0", "--port", "8137",
          "/config/config.yml", "/config/config.prod.yml"]
```

⚠️ 注意：**文件之间是顶层键浅合并** —— 后一个文件的 `memory_api` 会**整体替换**前一个的，不做
深合并。所以「只覆盖内核里某几项」应写在**单个文件的 `memory_api` 内**（它本就只需写与默认的差异），
而不要把 `memory_api` 拆到多个文件。分层更适合覆盖 `profile` / `policies` 这类顶层键。

> 不走 docker 直接本地功能测试：
> `scripts/run-server.sh --auth-mode dev <配置路径> [更多路径…]`。

## 关停 / 清数据

```bash
docker compose down           # 停止服务，保留数据卷
docker compose down -v        # 停止服务并删除当前 profile 声明的本地数据卷
```

在 `postgres` profile 中执行 `down -v` 会同时删除 Elasticsearch 与 PostgreSQL 数据卷，
包括所有 KV 和向量数据；仅停止服务请使用不带 `-v` 的命令。
