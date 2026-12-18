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

冒烟脚本用临时 Docker 卷和离线后端验证工作目录、UID/GID 1000、健康检查、并发首次签发、匿名和跨租户请求被拒、文档读写、跨会话搜索、容器重建后的密钥复用与数据保留、外部配置覆盖与空文件回退。验证结束后删除本次创建的容器和卷。这个测试不访问真实模型。

## 离线启动

镜像自带 [config.example.yml](config.example.yml)。默认部署只需提供镜像与可写的数据卷。服务使用本地 `echo`、`keyword` 和 64 维 `hashing`，无需访问 Manager 或外部模型。适合验证记忆写入、关键词检索、跨会话召回及持久化。没有真实模型的语义抽取和语义向量检索能力。

容器以 `app` 用户在 `/app/agent-memory` 下执行 `start.sh`。启动时，`update_conf.py` 将配置写入 `config/config.yml`，文件权限为 `0600`。

- 未挂载 `/tmp/agent-memory-config.yml` 或文件为空时，使用内置配置并生成随机管理密钥。每次启动都会重新生成，密钥不写入数据卷，也不分发给 AgentServer。
- 挂载非空文件时，`update_conf.py` 检查 YAML 的 `memory_api` 为映射，然后原样复制整份文件，保留注释和自定义值。需自行提供完整的鉴权配置。文件不可读或格式错误时启动失败。
- 企业版通过 `hostPath` 将 Pod 所在节点的同名文件只读挂载到容器。文件缺失时 Kubernetes 创建空文件。确保容器用户有读取权限，修改或移除配置后重建 Pod。

HTTP 服务监听 `8137`，使用 `GET /healthz` 检查就绪状态。业务接口保持鉴权。仅在受信任的集群内网开放。独立运行时沿用原有鉴权配置。

## 单节点企业版租户密钥

Runtime 部署模板设置 `JIUWEN_MEMORY_ISSUE_TENANT_KEYS=true`，并将独立的持久卷挂到 `/run/memory-keys`。覆盖配置须使用 `api_key` 认证器和 `memory` 密钥库。无需安装前列出用户，也无需为记忆服务创建 Kubernetes Secret。

1. 首次路由成功后，Runtime 通过卷内的 Unix 套接字 `issuer/issue.sock` 提交组织、Bot 和用户 ID。只返回处理状态，没有公开的 HTTP 签发接口。
2. 单副本 Agent Memory 串行处理申请，按 JiuwenSwarm 的三元组规则计算 `tenant_key`。每个新租户只签发一把 USER 密钥，写入 `tenants/<tenant_key>`。重复申请复用原文件。AgentServer 以只读方式挂载密钥卷并使用对应文件访问 HTTP 服务。
3. 重启时，服务根据 `registry/` 中的组织和指纹核对密钥文件并重建 Argon2id 验证信息。内置管理密钥随容器启动变化，租户密钥保持不变。缺少已登记的密钥或指纹不符时启动失败，请从可信备份恢复整卷。

仅用于同节点并支持 Unix 套接字的文件系统。密钥卷包含所有租户的明文凭据，限制挂载权限并保护备份。Runtime 只挂载签发通道子目录。请勿将密钥卷挂给沙箱或写入记忆文档目录。该机制依赖 `full` 或 `routing` 模式的 Runtime 路由，`off` 模式无法为新租户触发签发。

## 随企业版安装

将镜像发布到集群可访问的仓库，或在节点预加载同名镜像。由安装包在 agent-runtime 的 `deploy/jiuwenswarm-ee/.env.custom` 中填写 `AGENT_MEMORY_IMAGE`，例如 `registry.example.org/jiuwenswarm-agent-memory:ee`。执行 `bash deploy.sh up` 即可随产品安装，也可以执行 `bash deploy.sh up agent-memory` 单独安装。

单副本服务将 Markdown 文档和 SQLite 索引写入 `/app/agent-memory/data`，需使用支持文件锁的独立卷。Kubernetes 使用 UID/GID 和 `fsGroup` 1000，OpenShift 由 SCC 分配身份。请使用新的数据卷，已有其他模型生成的向量索引不能直接混用。
