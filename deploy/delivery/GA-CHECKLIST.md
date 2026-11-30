# agent-memory 商用 GA 门清单（F14 / 方案草案 v3 §10.7）

> 本清单是**验收门**，不是状态报告。每一项必须由执行人填写证据（命令 + 输出摘录
> 或链接）后才能勾选。工程项由本仓库交付；带 ▲ 的项需要人或客户环境，工程侧不
> 能替勾。

## 1. 工程前置四件套 + C3-lite + 交付物（工程项）

| # | 项 | 证据 | 状态 |
|---|---|---|---|
| 1 | C1a 三套 Compose 闭环（无 MinIO、security 段、readyz healthcheck、grace period） | `docker compose config` ×3 过；2026-11-29 本机演练：Milvus（本地存储）healthy + 19530 可达 + 无 minio 服务；CI compose-smoke 待首次运行 | ☑ |
| 2 | C1b 离线交付包脚本 | `deploy/delivery/pack-images.sh` 已交付；产出 bundle 需目标环境 docker 验证 | ☑（脚本）/ ☐（打包验证） |
| 3 | C2a SIGTERM 受限期排空 + HTTP/1.1 帧修复 + 访问日志 | 2026-11-29 实测：空闲 SIGTERM 1.1s exit 0；慢上传在飞排空 ~20s exit 0（真信号子进程用例） | ☑ |
| 4 | C5a `/readyz`（聚合 health、2s 超时、TTL 缓存、零明细） | 单测绿；compose healthcheck 已实际引用 | ☑ |
| 5 | C4a sqlite KeyStore + ROOT 管理端点 + `issue()` Role 校验 | 两套单测绿（21 例）；F04/S10/中文安全文档同步；指纹提升为公共面导出 | ☑ |
| 6 | C3-lite `/openapi.json` + 版本化承诺 | 单测绿（10 例）；S12 落库；README 快速上手已指向 /openapi.json | ☑ |

## 2. 演练证据（工程可执行，需 docker 环境）

| # | 演练 | 通过标准 | 状态 |
|---|---|---|---|
| 1 | 崩溃修复演练 | kill -9 在写入中途 → 按 `deploy/migration/backfill.py`（`audit-shape` → `rebuild-index`/`repair-schema-index`）修复 → 修复前后 recall 一致 | ☐ |
| 2 | 主备切换演练（若启用 HA 配方） | leader SIGKILL → standby ≤5s 接管 dreaming 锁；管理操作仅在 leader 执行 | ☐ |
| 3 | `docker compose down && up` 后凭据仍有效 | sqlite KeyStore 卷持久化：重启前签发的 key 重启后仍认证通过 | ☐ |
| 4 | SIGTERM 优雅停机演练 | `docker stop`（非 kill）后日志出现 `draining` → `stopped (graceful)`，无 SIGKILL | ☐ |

## 3. ▲ 质量与试点（需人/客户环境）

| # | 项 | 通过标准 | 状态 |
|---|---|---|---|
| 1 | 试点数据内部基准 | 在试点（或内部灯塔）数据上跑 `evaluation/`（LoCoMo/LongMemEval 适配器），出内部数字（不出公开承诺） | ☐ |
| 2 | 试点 30 天验收 | p95 检索延迟、故障恢复演练、重启恢复语义由客户验收记录 | ☐ |
| 3 | 镜像包在目标环境安装 | `SHA256SUMS` 校验 → compose up → readyz 200 → 认证闭环（目标环境无外网假设下） | ☐ |

## 4. ▲ 商业拍板（不属工程）

| # | 项 | 说明 | 状态 |
|---|---|---|---|
| 1 | open-core 边界 | OSS 免费 vs 企业订阅（OIDC/LDAP 配方、GaussDB、加密增强、SLA 补丁）写进对外材料 | ☐ |
| 2 | 竞争叙事排序 | 「scope 五维权限 + 审计/加密 + 国产存储栈」优先于方法数；对标引实测基准 | ☐ |
| 3 | 云形态定位 | 「云为远期扩展项」+ 触发条件（≥2 家外部客户 + 华为云挂载点 + 私有化稳定一年）写入 Roadmap | ☐ |

## 状态基线（2026-11-29）

- §1 全部工程项已交付（本仓库 ga/mem2.0-serving 分支），§2-1/3/4 的演练脚本与
  语义已就绪（SIGTERM 排空、sqlite 持久化、backfill 修复路径、compose 闭环），
  等待在目标环境跑出证据。
- §2-2 主备 HA 配方：机器已有（dreaming_standby + RedisLockProvider），redis
  KeyStore target 未实现——启用 HA 前不得勾选。
- 引用：方案草案 v3（outputs/http-serving-alignment-draft.md）、
  docs/design/competitor_serving_analysis.md。
