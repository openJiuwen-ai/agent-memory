# 单实例 HTTP 交付验收

交付方为每个包记录目标架构、应用镜像 ID、后端镜像 ID 与验收结果。打包命令和安装步骤见
[Compose 部署指南](../docker/README.md#离线安装)。包内 `images.json` 记录实际镜像和架构，
`SHA256SUMS` 覆盖镜像归档、配置、安装说明及对应的初始化文件。

| 验收项 | 实际检查 |
|---|---|
| 离线安装 | 从可信渠道取得校验清单，`sha256sum -c SHA256SUMS` 校验后执行 `docker load -i images.tar`。在目标架构使用 `--no-build --pull never --wait` 启动。 |
| 身份与权限 | 依赖各自健康且 GET /healthz 返回 200；无效凭据返回 401；容器内 ROOT 签发并盘点主体凭据后，本人业务请求成功；重建容器后仍有效；撤销后返回 401。 |
| 模型与业务 | 使用部署方指定的模型、数据和租户完成 add/get/search，记录延迟、错误率及召回结果。 |
| 运维 | 验证终止宽限期、卷保护及备份恢复。已有 MinIO 数据的升级需保留卷，并用升级前写入的对象验证读回。 |
| 范围 | 逐一记录实测的架构、profile、模型和数据规模。应用重建覆盖凭据持久化；多实例、整机故障、灾备和长期运行需各自的演练。 |

## 凭据并发验收

默认回归在普通和链式审计下各执行 3 轮，逐请求核对认证与业务事件，逐操作核对授权与结果。
交付前在隔离的单实例环境中单独执行百轮压测，预留完整的全链核验时间。

```bash
AM_CREDENTIAL_TEST_ROUNDS=100 python -m pytest -o addopts='' --log-cli-level=INFO \
  tests/integration/jiuwen_memory_entry/test_sqlite_credential_operations.py -k live_credential_rounds
```

两种模式都必须通过，撤销后的旧凭据应返回 401，最终业务写入成功，链式审计核验为 clean。
