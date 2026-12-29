# JiuwenSwarm EE 独立 HTTP 镜像

镜像沿用 AgentServer 和 Gateway 的企业版 Python 公共基础镜像。流水线通过 `BASE_IMAGE` 指定对应架构的镜像，可用 `PIP_EXTRA_ARGS` 配置依赖源。已有基础镜像时直接设置 `base`。本地也可以从相邻的 agent-runtime 仓库构建，`ARCH` 使用目标架构 `arm64` 或 `amd64`。

从 agent-memory 的 `mem2.0` 仓库根目录执行以下命令。

```bash
dir=docker/jiuwenswarm-ee
base=jiuwenswarm-base:ee
image=jiuwenswarm-agent-memory:ee
# 使用流水线基础镜像时跳过这一步，并将 base 设为实际镜像引用
docker build --build-arg ARCH=arm64 -t "$base" \
  -f ../agent-runtime/docker/jiuwenswarm-ee/base/Dockerfile.base ../agent-runtime
docker build --build-arg BASE_IMAGE="$base" -f "$dir/Dockerfile" -t "$image" .
bash "$dir/smoke.sh" "$image"
```

企业版镜像预装 Anthropic Messages SDK 和 MySQL / MariaDB 驱动 PyMySQL。构建时使用服务运行用户和解释器检查依赖能否导入。启用对应后端仍需在部署配置中指定模型、数据库和凭据。

冒烟脚本离线检查 Anthropic 适配器加载和 PyMySQL 客户端初始化，并验证服务健康、缺少身份和跨 Scope 的拒绝、跨会话召回、容器重建后的数据保留及配置覆盖。

## 内网部署

设置 `JIUWEN_MEMORY_EE_INTERNAL=true`，仅允许同命名空间的 AgentServer Pod 访问 TCP 8137。
部署工具通过 Secret 向 AgentServer 主容器和 Agent Memory 注入相同的 `JIUWEN_MEMORY_API_KEY`，请勿向沙箱注入该密钥。部署前确认 CNI 执行 NetworkPolicy，限制 Pod 标签修改及其他入站规则。
同一 Pod 的沙箱共享网络，必须另行限制沙箱出站访问。不要将此服务暴露到外部网络。

镜像内置 [config.example.yml](config.example.yml)，使用 `trusted`。启动时从环境绑定 `gateway_key`，未提供密钥则拒绝启动。
非空的 `/tmp/agent-memory-config.yml` 原样覆盖默认配置，须选用 `trusted`，网关密钥由部署环境提供，不写入配置文件。配置为空时使用内置的
`echo`、`keyword` 和 64 维 `hashing`。普通写入的自动抽取默认使用 `keyword`。受管模式绑定
LLM 后切换为模型抽取，解绑后恢复默认。群体自动抽取需要返回结构化结果的模型。
数据卷挂载在 `/app/agent-memory/data`。旧版用户哈希名下的数据不会自动迁移。

AgentServer 使用 `Authorization: Bearer <gateway_key>` 验证服务身份。密钥不参与数据分区。
AgentServer 从已认证的请求绑定组织、Bot、用户，分别发送 `X-Org-Id`、`X-Space-Id` 和
`X-Principal-Id`，`X-Principal-Type` 固定为 `user`。入口只注册普通用户并绑定对应空间。
请求体中的 Scope 仍受授权检查。通用 HTTP 入口不使用企业版动态注册逻辑。

## 调整 Work 自动预取条数

首次使用时，先更新 Agent Memory EE 镜像，再升级 AgentServer 中的 JiuwenMemory 依赖。
新版适配器会给 Work 前台主检索的默认请求添加[策略标记](../../docs/specs/S02-memory-api.md#jiuwenswarm-ee-的-work-自动预取)。
旧版适配器、旧版服务端或丢弃该头的代理都会使默认预取保持在 5 条。

在挂载到 `/tmp/agent-memory-config.yml` 的**完整配置**中保留原有 `memory_api`，
在同级的 `http` 下加入以下设置。已有 `http` 时合并到原节点中。此片段不能单独作为挂载文件。

```yaml
http:
  jiuwenswarm:
    work:
      prefetch_top_k: 20
```

允许 1 至 50 的整数，省略时使用 5。无效值会使服务启动失败。变更后只需重启 Agent Memory 服务，
确认检索索引就绪，再用新一轮 Work 对话验证。INFO 日志中应出现
`policy=jiuwenswarm.work.prefetch.default.v1`、`effective_top_k=20` 和对应请求的 `returned_count`。
恢复默认行为时，移除该配置项或改回 5，重启记忆服务即可。

该值只限制单次主检索。显式指定条数、主动搜索、画像和项目补召、Code、Team 均保持原行为。
命中不足、去重或超时会减少可用记忆，额外的画像和文档也会影响最终注入条数。
调大上限时请同时观察检索耗时和模型输入长度。详见[设计与兼容矩阵](../../docs/features/retrieval/F02-retrieval-threshold-topk-design.md#jiuwenswarm-ee-的-work-自动预取)。

## 受管 Pod 的启动与更新

企业版 full 部署通过独立 Secret 向 Runtime 和 Memory 注入 `AGENT_MEMORY_CONTROL_TOKEN`。该值必须与 `JIUWEN_MEMORY_API_KEY` 不同。设置 `AGENT_RUNTIME_URL`、`POD_NAME`、`POD_UID` 和 `AGENT_MEMORY_PVC=true|false` 后启用受管模式。受管模板使用内置装配配置，取消节点文件挂载。共享存储 Deployment 须使用已配置共享存储的镜像，默认本地存储镜像应配合 StatefulSet 和 PVC 使用。

仅允许 Runtime 访问 Pod 的 8138 端口。三个接口均使用 `AGENT_MEMORY_CONTROL_TOKEN` 作为 Bearer 令牌。

| 接口 | 用途 |
|---|---|
| `GET /internal/v1/config/schema` | 读取镜像支持的受管字段与默认段，首次装配前即可用 |
| `GET /internal/v1/config/status` | 查询 `schema_hash`、向量基线、版本、待重启字段和在途计数 |
| `POST /internal/v1/config/apply` | 应用 Runtime 合并后的整份快照 |

受管模式下 `POD_NAME` 和 `POD_UID` 均须非空，缺失时拒绝启动。
推送和对账下发的快照仅包含 `release_revision`、`snapshot_hash`、`desired_config` 和当前
`pod_uid`。缺失或过期的 UID 会被拒绝。Pod 重建后请使用新 UID，原 PVC 仍可用于离线恢复。
配置校验失败时不占用版本号，修正后可重试。

首次安装后在管理台「记忆管理」发布集群默认配置，装配成功后 8137 的 `/healthz` 才会就绪。运行中每 30 秒与 Runtime 对账。重启前应确认在途请求及活跃后台任务均为零，K8s 终止宽限期为 330 秒。详见[配置规约](../../docs/specs/S08-config.md)。

冷启首先向 `AGENT_RUNTIME_URL` 下的 `/api/v1/config-plane/reconcile` 上报状态。PVC 模式在
`/app/agent-memory/data/.host` 保存加密快照，断链 15 秒后可用上次完整启动成功的配置恢复。
恢复失败时逐步延长本地重试间隔，最长 30 秒。未就绪时仍每秒尝试向 Runtime 对账。
待重启版本已接受的热更设置一并恢复，状态仍为 `restart_required`。
新配置启动失败时回退保留模型禁用限制，检查 `apply_state=apply_failed` 和实际生效版本。
无 PVC 的实例断链时保持未就绪，等待 Runtime 下发。

使用 `llm_headers_env`，或 Anthropic 使用 `ANTHROPIC_CUSTOM_HEADERS`、`skip_tls_verify: true`
时，模板须保持部署网关的完整地址，包括端口和路径。可直接轮换同址密钥和模型。
如需换址，请先在部署中调整网关和附加头、TLS 配置。

绑定向量模板前，确认写入索引、查询解析器和去重组件均配置 `params.embedder: default`。
文档模式检查 `shadow_index.default`。设置 `write_document: false` 时检查引擎和演进组件
引用的 `constructor`，无需声明影子索引。模板沿用部署的 TLS、CA 证书、超时和重试设置。
引用其他实例、内联向量模型或缺少该引用时，受管装配会拒绝绑定。未绑定时可沿用具名模型。
撤销并发或限流设置时，每个 Pod 恢复本地安全组件的部署策略。令牌桶沿用部署的 `max_tracked`。
部署为 `unlimited` 时，下发容量或补充速率可临时启用令牌桶，未提供的另一项取 Schema 默认值。
使用自定义限流器时请省略这两个字段，否则整份快照会被拒绝。检索器局部的
`rerank_enabled` 优先于全局部署值，显式下发的开关在重启后生效。
省略 `auto_extract` 和 `memory_types` 时，分别沿用部署的 `globals.auto_extract` 和检索器
`params.memory_types`。显式下发 `memory_types: []` 可清除这项白名单。

受管 Pod 使用 `http_json` 时，即使网关请求体不传模型名，也须通过 `embedder_model` 或
对应 ConfigSource 的 `model` 声明稳定模型名。默认实例读取 `embedder.model`，具名实例读取
`embedder.<实例名>.model`，显式设置 `config_namespace` 时读取该命名空间的 `model`。
无法确定向量身份时，受管数据入口保持未就绪。

本地 SQLite 按 `memory_vec` 表是否存在上报索引状态。外部存储在接管前核实索引和部署的
Embedder 身份，设置 `AGENT_MEMORY_VECTOR_INDEX=true|false`。未提供时上报未知，管理端会阻止
无法核实的首次接管。切换向量模型或维度需先完成历史索引迁移。旧 LKG 缺少向量身份和显式
向量模板时不能直接接管。快照损坏时，只有确认无向量索引才可重新下发修复。
