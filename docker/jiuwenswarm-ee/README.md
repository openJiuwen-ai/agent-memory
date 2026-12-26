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
