# F14 — 部署接线闭环与交付物定义（C1a/C1b）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-29 |
| 影响范围 | `deploy/docker/{online,local,postgres}/`（compose / config / .env.example / Dockerfile）、`.github/workflows/compose-smoke.yml`（新增）、`deploy/delivery/`（新增）、`README.md`/`README_zh.md`、`docs/zh/安装指导/{容器化部署,部署方式概览,SDK部署}.md`、`jiuwen_memory_entry/cli/DESIGN.md`、`deploy/docker/README.md` |
| 测试基线 | 三套 profile `docker compose config` 全过；Milvus 2.4.13 本地存储（无 MinIO）healthz 实测 healthy + 19530 可达；`tests/unit/jiuwen_memory_entry/` 全绿 |
| 关联 | [F11 服务硬化](api/F11-http-serving-hardening.md)、[F12 HTTP 契约](api/F12-http-openapi-contract.md)、安全能力 F04（key 管理端点）；业界对照 `docs/design/competitor_serving_analysis.md` §部署 |

## 背景

2026-11-27 部署就绪审计（实测）：三套 Compose 按文档启动无法服务任何业务请求——
online/local 钉死的 `minio/minio:RELEASE.2023-03-20T20-16-18Z` 在 Docker Hub 已整仓
404（2026-11-27 实测），postgres profile 能起但 `config.yml` 无 `security:` 段，业务
接口全 503；文档教的 dev 验证路径（容器内 `0.0.0.0`）被 BindingPolicy 拒绝启动。既有
修复路线图 F-11 判定「开箱即坏」，但方向需拍板；本特性落地修复并补齐交付物定义。

## 决策

### 1. MinIO 以 Milvus 本地存储替代（F-11 方案 a，拍板）

Milvus standalone 2.4.13 以 `common.storageType=local`（env
`COMMON_STORAGETYPE=local` + `LOCALSTORAGE_PATH=/var/lib/milvus/data`）落盘，消除
etcd/MinIO 双依赖中的 MinIO——组件更少即部署面更小，且该形态在本机已有实测先例
（修复路线图 F-11 评估卡：C7 环境 healthy）。**不采用**换 quay 镜像源方案：它保留
一个不再受上游发布管理的旧版本依赖，且与「减少组件」的商用方向相反。

### 2. 安全装配进部署配置（api_key + sqlite）

三套 `config.yml` 内置：api_key 认证器（Root Key 来自 `${AGENT_MEMORY_ROOT_API_KEY}`）+
sqlite 主体 key 库与授权/委托 store 全部落 `/var/lib/agent-memory`（governance-data
卷，重启后凭据有效；与加密启动器 `_DATA_TARGET` 同根，at_rest 卷声明承接 F04 纪律）。`AGENT_MEMORY_ROOT_API_KEY` 必填
无默认值，缺失时 fail-closed 拒绝启动——把「起来但服务不了」提前到「起不来」。
限流按聚合流量取 300 burst / 50 rps（反代后全体共享 peer IP，见 F04 限流节）。
Dockerfile 补装 `[security]` extra（argon2-cffi）。dev 模式不得用于容器部署的既有
约束不变。

### 3. healthcheck 从 healthz 换成 readyz + stop_grace_period 35s

`/healthz` 不探后端，Redis/ES/Milvus 全挂容器仍报 healthy。compose healthcheck 换
`/readyz`（聚合认证器与存储端口，零明细）。SIGTERM 排空（F11）需要 20s join
deadline + 收尾：`stop_grace_period: 35s` 覆盖并留余量（K8s 同值
terminationGracePeriodSeconds）。

### 4. CI 每日 compose 冒烟

`compose-smoke.yml`（日调度 + 手动触发）：online profile 全栈起 → readyz 200 →
错 key 401 / Root key list 200 / 签发 key 200 / openapi.json 200 → Milvus 无
MinIO healthy。minio 404 存续数月无人发现的根因是部署面无门禁——本任务让腐化在
CI 可见。

### 5. 交付物定义（C1b）

私有化交付物 = 版本化离线包：`deploy/delivery/pack-images.sh` `docker save` 全部
镜像（含 sha256 摘要清单）+ 当前 profile 配置模板 + 安装/校验说明；compose 定位为
**开发与 OSS 漏斗入口**，离线包为政企交付形态（三专家会诊产品意见采纳）。镜像
发布（推私有 registry）属部署方动作，脚本只产出可校验的包。

### 6. 文档同步

README/README_zh 快速上手修正（8137 端口、现行契约载荷、指向 /openapi.json）；
「38 个方法」全仓改 48（实际抽象方法数，openapi 契约单测锁定 50 路径 = 48 方法 +
2 配置动词）；容器化部署 §2/§10、deploy README 验证段改为认证闭环示例。

## 拒绝的方案

- **换 quay.io/minio/minio 镜像**：旧版 MinIO 依赖仍在，组件面不减；见决策 1。
- **compose 配 dev 模式绕过认证**：dev 拒绝 0.0.0.0 绑定（BindingPolicy），且
  2026-11-27 实测文档原指引在容器内无法启动——修指引而非绕过护栏。
- **grant/delegation 继续用 memory**：授权记录重启丢失对商用不可运维；sqlite +
  at_rest 卷声明（F04 既有契约）一步到位。
- **把镜像推送/registry 凭据自动化进 CI**：推送目标是客户私有 registry，凭据与
  目标归部署方；CI 只产出可校验离线包与 compose 闭环验证。

## 验证

- 三套 profile `docker compose config` 通过（注入必需 env）。
- 本机演练：etcd + Milvus（本地存储 env）健康启动，`9091/healthz` 200、宿主机
  `19530` 可达、无 MinIO 服务（详见 features 验证记录；compose-smoke 在 CI 每日
  复验全栈）。
- `tests/unit/jiuwen_memory_entry/` 全绿（readyz/认证/openapi 单测覆盖 compose
  所引用的全部端点行为）。

## 已知遗留

- 镜像未 digest-pin（compose 用版本 tag）：离线包以 sha256 清单承接，compose 层
  pin digest 随 K8s/Helm 立项一并处理。
- K8s/Helm 清单与 GaussDB/麒麟适配未含（Roadmap V0.2.x 规划项）。
- compose-smoke 不验证模型效果（LLM/embedder 用 dummy 端点，写入走索引降级路径）；
  质量门在 evaluation 框架（GA 门清单项）。
- postgres profile 的 ES_TEXT_ANALYZER 默认 english，中文部署需按 README 换
  ik/cjk（遗留既有行为，未改动）。
