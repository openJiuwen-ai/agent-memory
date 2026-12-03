# Reference Host 与示例 Client

## 启动

```bash
python -m memory_protocol reference serve --port 8443
```

默认在 `127.0.0.1` 启动 HTTPS（TLS 1.2+）。若不提供 `--certfile/--keyfile`，
启动时生成仅测试用 CA/服务器证书并打印路径；TLS 证书与主机名校验由客户端保持开启。
输出包含两个合成身份 A/B、随机本地 Bearer token 和 CA 路径。它们是**测试凭据**，
不应用于生产。`--fixed-clock` 使用可控 FakeClock；`--auto-approve-sensitive` 仅用于
显式隔离演示的合成确认，默认拒绝任何需要用户确认的敏感写入。

也可以使用 `ReferenceTestbed` 在测试/脚本中创建隔离环境，它自动建立：

- 一个账号下的 `app-a`（读写 `pref.food.*`）和 `app-b`（初始无授权）；
- 回环 HTTPS 服务器、只信任本次测试 CA 的客户端上下文和原始 HTTPS 驱动；
- `ReferenceControlAdapter`：reset/grant/revoke/advance_clock/inspect/set_relations。

## 可重置状态

`ReferenceHost` 支持：

- 每账号隔离的内存记录、墓碑、显式修订边、派生边、冲突边、授权、共享扩展；
- `supercedes`/`derived_from` 引用权限和删除闭包、墓碑去内容化；
- 幂等键作用域/重放/过期与授权撤销后的拒绝；逐项错误；
- 授权的 `sensitive` 单独标志、use_constraints、确认 provider（无 provider 即未确认）；
- 固定时钟、会话失效、授权/进程内审计、隔离状态快照。

它是标准语义的参考实现，不规定检索排序、去重语义、模型或存储算法；
内容敏感度只使用透明规则和 category 默认值，不声称识别所有敏感信息。
`ReferenceHost` 不充当生产云服务或真实系统账号提供方。

## 示例 Client

`memory_protocol.reference.demo_clients.ExampleMemoryApp` 通过 SDK 公共 Client 路径完成
握手、读写、版本重试、会话失效重初始化、未知写入的同 Host 同键重试，并保留事件证据。
`ExampleClientTestAdapter` 实现 11 §7 的 Client 测试适配器：

- `capabilities()`：声明的业务操作、生命周期事件、证据类型；
- `start(run_id, config)`：隔离实例、ready 事件和启动请求记录；
- `invoke(instance, step_id, operation, input)`：业务调用、关联 ID、起止事件、脱敏结果；
- `signal(instance, step_id, event)`：cancel/disconnect/exit/resume；
- `collect(instance, run_id)`：网络调用/生命周期/退出/暂存证据；
- `stop(instance)`：释放环境（需先 collect 留存证据）。

只读实例由 `operations` 声明选择；未声明操作返回 `unsupported`，不会模拟写入。
测试覆盖无共同版本、失效会话、H1 已提交丢响应且 H2 可用、异常退出与失败路径。

## 绑定适配

- IPC：`LocalIpcBinding` 使用 BD-19 的逻辑签名
  `invoke(request: bytes, session: string | null) -> (response: bytes, session | null)`；
  OS 认证句柄在消息外提供。真实 Jiuwen/平台原生 IPC 未接入。
- 跨设备：模拟同账号设备通道使用 AES-GCM、nonce 去重与 OS app 签名证明；
  设备证明/确认界面路由必须由真实平台替换。
- MCP：`MCPMemoryBridge` 声明支持版本/规范链接/传输，`tools/call` 使用与核心方法
  相同的 params；同一 MCP 会话先调用 `memory_initialize`。
- 同步：`ReplicaGroup` 合并记忆、墓碑、修订/派生/冲突边、控制状态；T-BH-11-1 用
  `time.monotonic` 记录轮次和回执。
- 迁移：`reference.portability` 生成标准 zip/manifest，支持敏感整体加密、导入的
  墓碑闭包、散列/账号/引用校验、同 ID 不同内容隔离与来源降级。

平台原生服务注册表、真实设备池、原生授权界面、测试账号与独立厂商 Host 的运行验证
不在本地参考环境能力内，必须记录为未验证。
