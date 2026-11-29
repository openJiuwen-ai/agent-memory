# F11 — HTTP 服务硬化：SIGTERM 受限期排空、HTTP/1.1 与 /readyz

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-29 |
| 影响范围 | `jiuwen_memory_entry/http_server/__main__.py`、`tests/unit/jiuwen_memory_entry/test_http_serving_hardening.py`、`tests/unit/jiuwen_memory_entry/test_http_body_limits.py` |
| 测试基线 | `tests/unit/jiuwen_memory_entry/` 全绿（含 2 个真实信号子进程用例：空闲 SIGTERM <12s exit 0；慢上传在飞时排空等满 deadline 后 exit 0） |
| 关联 | HTTP 面契约见 [F05](F05-http-memory-api-alignment.md)；业界对照见 `docs/design/competitor_serving_analysis.md`；商用对齐方案见仓库工作草案（outputs/http-serving-alignment-draft.md）C2a/C5a |

## 背景

2026-11-27 部署就绪审计与三专家会诊确认四项服务层缺陷（对照业界：ASGI 传输、
`/health`+`/ready`+`/metrics` 三件套、优雅停机是 4/4 产品的共同交付形态）：

1. **SIGTERM 硬杀**：全仓无信号处理。`docker stop` 的 SIGTERM 直接终止进程，内核既有的
   排空级联（`_request_stop`/`_drain_background`，做梦锁释放、调度器与摄入池收尾）只在
   SIGINT 路径触发。四个 Dockerfile 均以 `python` 直作 PID 1，无 STOPSIGNAL——10s 宽限期
   全部浪费后 SIGKILL。
2. **HTTP/1.0 单连接**：stdlib `ThreadingHTTPServer` 默认每请求一条 TCP 连接、无线程复用；
   `_send_503` 裸写 HTTP/1.0 响应。
3. **槽位钉死**：并发额度按**连接**计——keep-alive 化后连接池常态持有的空闲连接会把 256 个
   槽位钉死，真流量反而 503（SRE 会诊容量模型修正）。
4. **healthz 伪就绪**：不探后端（FAQ 自认），Redis/ES/Milvus 全挂仍 200；无访问日志
   （`log_message` 静默），故障定位只有 request_id 返回头。

反方复核修正了叙事定位：崩溃一致性（KV 已提交/索引未建）在任何崩溃模式（SIGKILL/OOM/
断电）都存在，优雅停机只**降低频率**不消除类别——恢复语义以 `deploy/migration/backfill.py`
既有修复路径（`rebuild-index`/`repair-schema-index`/`audit-shape`）承接，GA 门配套
kill -9 演练（见方案草案 §10.2）。

## 决策

### 1. HTTP/1.1 keep-alive + 三处帧修复

- `Handler.protocol_version = "HTTP/1.1"`；所有响应路径（`send` 与裸 503）均带
  `Content-Length`。
- **HEAD 不写体**：`send()` 按 `self.command` 跳过 body 写出（`Content-Length` 照发），
  否则 keep-alive 下下一请求帧失步。
- **裸 503 升 HTTP/1.1** 并声明 `Connection: close`。
- Portal 静态服务（`portal/static.py`）自带 Content-Length，帧安全；其路径只经 GET，
  HEAD 走 MethodNotAllowed。

### 2. 两层并发额度：槽位按「在飞请求」计

- **连接层**（`process_request`）：新增 `_conn_slots`（1024）在创建线程前拒超额连接——
  防慢连接无界耗尽线程（保留原 P1-HTTP 保护）。
- **请求层**（`_admit` 包装）：`_slots`（256）按**在飞请求**计，响应完成后立即释放——
  空闲 keep-alive 连接不再钉死额度。超额请求 503 + `Connection: close`（可重试）。
- 既有验收（P1-HTTP）语义随之修订：阻塞点从 `do_POST` 移到 `handle_post`（经包装获得
  槽位），恰 2 处理 / 3 拒绝。

### 3. SIGTERM 四阶段受限期排空

信号处理器内：置位 → 启动硬退出计时器（25s `os._exit(0)` 兜底）→ **独立线程**调
`httpd.shutdown()`。关键陷阱：stdlib `BaseServer.shutdown()` 会阻塞等待
`serve_forever` 退出，而信号处理器恰好运行在被中断的主线程里——同线程调用即自死锁，
必须换线程。`serve_forever` 返回后：

1. `server_close()` 关监听 socket（停止接受新连接）；
2. 受限 join 在飞请求线程（deadline 20s；线程登记于 `_in_flight`，`daemon_threads=True`
   下 `server_close` 不会 join，必须显式）；
3. `close(wait=False)` 快速收尾（其收尾线程为 daemon，不阻塞进程退出）；
4. 到 25s 计时器强制退出（丢弃在飞响应，客户端可重试；后台任务不丢——ingest 状态持久
   于 KV `/ingest/jobs/`，周期任务重启后经 `restore_dreaming` 重装配）。

SIGINT 保持既有全量排空语义（`server_close` + `close(wait=True)`）；启动失败路径
（runtime 未起/监听建立失败）保持 `runtime.close(wait=True)` 必达。信号处理器退出时
恢复原 SIGTERM 处置（进程内嵌入宿主礼貌）。

### 4. 访问日志

`agent-memory.server.access` 单行结构化输出：`verb/path/status/request_id/actor/
auth_ms/total_ms/peer`。不含凭据（凭据面仅审计记 `credential_id`/`key_fp`）；
`auth_ms` 覆盖限流到认证完成段——Argon2 缓存（方案 C4b）的 p95 触发器由此获得 GA 期
观测仪器。

### 5. GET /readyz（无认证、零明细）

- 聚合项来自各组件**既有** `health()`：`security_runtime.authenticator.health` 与
  `StoreManager.health`（`_MemoryRuntime._kernel.storage`）；provider 晚绑定，宿主可覆盖。
- 每项检查独立 2s 超时（独立线程 join），结果 5s TTL 缓存——防单后端抖动在抓取周期上
  被放大为全副本就绪翻转。
- 响应仅 `{"status":"ready"}` / 503 `{"status":"unavailable"}`：检查名与异常细节不出
   HTTP 面（延续 healthz 配置名暴露的遗留教训，F04 已知遗留 §运维）。
- 未配置认证的部署在此如实返回不就绪——compose healthcheck 换用 readyz 后（C1a）
  「起来了但服务不了」的部署在编排层可见。

## 拒绝的方案

- **直接迁 FastAPI/uvicorn（C2b）**：2–3 周不解决当下 SIGTERM 硬杀；stdlib 路径保留为
  嵌入/测试出口，ASGI 作为 OpenAPI+SDK 里程碑随版本演进（会诊裁决 D2）。
- **SIGTERM 走全量 `close(wait=True)`**：scheduler `shutdown(wait=True)` 无整体期限，
  会吃满 Docker 宽限期后被 SIGKILL——受限期排空 + 硬退出兜底才是可交付语义。
- **readyz 回检查明细**：暴露 authenticator/后端 target 名，构成部署信息泄露。
- **槽位保持按连接**：keep-alive 下容量模型崩坏（连接池即可钉死全部额度）。
- **在信号处理器内同步 `shutdown()`**：自死锁（见决策 3）。

## 验证

- 新增 `tests/unit/jiuwen_memory_entry/test_http_serving_hardening.py`：HTTP/1.1 帧正确性
  （keep-alive 双请求、HEAD 无体、裸 503 close 声明）、两层额度（空闲连接不钉槽、在飞
  超额 503）、排空（deadline 受限 join、close(wait=False)、可结束在飞必被 join）、
  readyz（200/503/零明细/超时/TTL）、访问日志字段；2 个 `@integration` 子进程用例走真实
  SIGTERM。
- 修订 `test_http_body_limits.py` 并发验收至在飞请求语义；`tests/unit/jiuwen_memory_entry/`
  全量绿。

## 已知遗留

- `/metrics`（Prometheus，引 prometheus_client，serve extra）随 C2 演进，本期不含。
- 访问日志为同步 INFO 输出，无采样与异步化；高频部署若成瓶颈再做。
- `auth_ms` 粒度含限流与 WorkloadGuard（非纯 Argon2 verify 计时），作触发器足够、
  作精确基准不足。
- SIGTERM 排空不等待后台 scheduler 任务收尾（`close(wait=False)`）：周期任务依赖
  `restore_dreaming` 重装配语义，见 [F06 中期记忆](../control/F06-middle-term-memory.md)
  与 dreaming F13 的恢复约定。
- HTTP/1.1 下 `Expect: 100-continue` 未处理（stdlib 默认行为），4MiB 大体量客户端建议
  关闭该期望头；如成需求随 C2b 处理。
