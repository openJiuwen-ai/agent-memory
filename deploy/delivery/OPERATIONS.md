# 单实例凭据运维

三套 Compose 配置使用本地持久卷。启动依赖服务后，由 AM 原有的 GET /healthz 检查进程存活。部署平台分别检查 PostgreSQL 或 Redis、Elasticsearch，以及使用时的 Milvus、etcd 和 MinIO。安装后使用主体 Key 做认证、读写及重启恢复验收。

使用服务容器的默认 UID 执行下列操作。local 和 online 使用 UID 0，postgres 使用 UID 10001。服务先完成启动和 schema 初始化，运维进程随后使用同一配置、挂载、密钥与 epoch。编排应串行运行维护任务。运维锁忙时命令立即退出。

```sh
set +x
printf '%s\n' "$AGENT_MEMORY_ROOT_API_KEY" | docker compose exec -T agent-memory \
  python -m jiuwen_memory.api._credential_maintenance --config /config/config.yml \
  issue --org example --user alice --role user
```

ROOT 通过标准输入交付。签发仅在结果审计成功后输出一次明文，请将输出直接交给受保护的凭据接收方。用 `list --org example --user alice` 盘点同一主体的完整作用域、角色、指纹和撤销状态。核对重复凭据的作用域与时间后，用 `revoke <key_fp>` 撤销指定条目。下一次认证会重新检查撤销状态；已在途的写请求还适用服务原有的提交前复核。

| 状态 | 处置 |
|---|---|
| `committed_audit_outcome_failed_needs_revoke` | 凭据已提交，stdout 为空。审计恢复后按 stderr 中的指纹撤销并核对，随后才可重签。 |
| `revoked_audit_outcome_failed` | 撤销已提交。复核盘点记录并核对缺失的结果事件。 |
| `commit_status_unknown` | 按指纹和主体盘点，确认最终状态后再操作。 |
| `authorization_audit_failed` | 本次命令未执行凭据操作。恢复审计后重新执行。 |

若操作本身失败且结果审计也未落盘，错误报告会标记 `outcome_audit_failed=true`。先恢复审计，按原状态和指纹核对，避免重复签发。
冒烟测试会按签发时收到的指纹执行清理。若重建失败导致容器不可用，保留错误中的 `key_fp`，待服务恢复后核对并撤销该凭据。

链模式每次运维检查已存在的完整性 schema 和稳定快照，维护进程自己的审计失败不改变服务进程的降级状态。服务自身受保护审计失败仍会隔离后续变更。先由编排或代理停止导流，再发 SIGTERM。前台独立服务按 Ctrl+C（SIGINT）也会进入同一停机流程。独立服务进程用 32 秒排空请求和关闭资源，超时退出码为 1，Compose 宽限期为 35 秒。
