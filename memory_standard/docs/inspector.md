# Inspector

## 启动

```bash
python -m memory_protocol inspector serve --port 8765
```

服务是 loopback HTTP；启动时生成随机 token 并打印
`http://127.0.0.1:8765/?token=...`。没有正确 token 的 `GET /` 返回 403；API 使用
`X-Inspector-Token`。不要把带 token 的 URL 写入日志或分享。

## 功能

1. **真实连接**：输入 HTTPS base URL、token、CA 文件，通过 SDK+`HttpTransport`
   连接外部 Host。连接后只发明确指定的真实请求；`write`/`forget` 必须先确认，
   `confirm=false` 时服务端返回 409 `confirmation_required`，不发送网络请求。
2. **隔离模拟**：不连网。可重置状态、A/B 初始化、授予或撤销授权、推进受控时钟、
   在合成请求文本框里构造四方法调用、查看返回。模拟使用 `ReferenceTestbed`。
3. **场景**：可载入核心向量或编辑 JSON 场景，执行后逐步显示匹配/失败、实际/预期、
   请求响应指纹。场景编辑器可以故意改坏预期以验证失败定位。
4. **时间线**：每个场景步骤前后取状态 probe（记录/授权/关系/墓碑），显示
   `changes` 的字段级变化；点击步骤切换状态面板。状态与数据均为脱敏副本。
5. **导出**：导出独立可重放的合成场景 JSON；导出脱敏 bundle 供审查。

内存/边界：

- `InspectorService` 用 `ReferenceTestbed`；真实模式连接后只持有配置的会话和 token，
  不生成平台原生服务注册表或授权页面。
- 脱敏规则覆盖记忆内容（`[REDACTED_CONTENT]`）、token、Authorization、查询词；
  证据只留长度、哈希和结构化状态。`.local/reports` 和 Inspector 导入导出均为脱敏。
- 本地 HTTP UI 的 token 是 API 保护而非完整的身份系统；不要绑定公网。

## 命令行替代

```bash
mp inspector replay --output <dir>
mp inspector export --output <vector.json>
```

`replay` 从 InspectorService 运行核心或指定向量，写 `inspector-run.json` 与
`inspector-bundle.json`，可能包含完整内容，所以默认仅写本地目录且不应直接分享。
`export` 导出的合成核心向量可再次由 `conformance` 使用。

HTTP API 前缀为 `/api/`（状态、连接、断开、真实请求、模拟请求、授权、时钟推进、
场景、导出等）；页面 HTML 与静态 JS 不依赖构建链。核心 API 测试通过 HTTP 验证了
403 保护、409 确认门、授权动作、场景运行和 bundle 导出。真实浏览器像素/人工点击
未在本环境做自动化端到端验证。
