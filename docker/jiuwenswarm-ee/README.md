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
`echo`、`keyword` 和 64 维 `hashing`，可验证显式写入和检索。自动抽取需要返回结构化结果的模型。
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
