# Conformance Suite

## 独立驱动

`memory_protocol/conformance/wire.py` 的 `RawHttpsDriver` 直接使用标准库
`http.client`/`ssl`/`json` 和测试 CA，自己构造 JSON-RPC 2.0 报文、会话头、幂等请求，
不导入 `memory_protocol.sdk` 或 Reference Host。测试以 AST 断言锁住该独立性。

驱动覆盖：

- POST `/rpc`、Bearer、`Content-Type: application/json`、`Memory-Session-Id`；
- 本地 CA 校验及错误 TLS 证书拒绝；
- HTTP 200 JSON-RPC 业务错误与 HTTP 401/403/405/415 的分层；
- 无 SDK 的报文构造、id 递增、幂等键重放、原始响应记录。

## 场景与执行

`conformance/vectors.py` 提供与工具分离的场景数据：

- `core_shared_vector()`：12 个跨应用步骤的规范核心，扩展后为 **16 步**：
  初始化、A 写入、B 读取、独立授权、用户确认、共享扩展、共享、撤回、重置后重读、
  重复遗忘、墓碑检查等；每步声明预期、断言和不变量。
- `vector_catalog()`：`mandatory-cases.json` 为 74 个第 07 章标准用例和 64 个
  `T-<clause>-1` 补充声明，共 138 个 case 条目，逐项说明对应义务、是否需要向量、
  已有 vector ids 或缺口。

`runner.py` 每一步在「发送前/执行、发送后、断言后」记录证据，失败时停止在具体步，
并保留 request/response 的脱敏副本。它不调用 SDK、不假定 Host 是 Reference Host。

```bash
mp conformance run-core --output .local/reports/core-shared --json
mp conformance validate-report \
  --report .local/reports/core-shared/core-scenario-report.json
```

实际核心结果：16/16 步 pass，16 条义务关联（`ar-01, ar-03, pr-01, pr-03, pr-04,
pr-10, pr-13, pr-20, az-01, az-03, az-06, bh-06, bh-14, dm-02, dm-07, cf-04`）。
报告 `scope_status=pass`、`selection=partial`、`status=unverified` 属于 CF-04 的正确
聚合，不是运行失败。

## 报告四态与 CF-04

每个结果只能是 `pass`、`fail`、`unverified`、`not_applicable`。聚合规则：

- 有适用项 `fail` → 总 `fail`；
- 空结果、`selection=partial`、`selection=full` 但有适用项未验证 → 总 `unverified`；
- `selection=full`、显式 `expected_case_ids` 覆盖全部必测集合且全部适用项 pass →
  总 `pass`；未给预期集合时不能通过；
- 只有声明不适用且前置证明成立才可 `not_applicable`。

`build_report` 生成稳定排序 JSON/Markdown/JUnit；`validate_report` 检查四态、空报告、
selection、报告版本和 evidence 引用。缺少必要用例、空证据、把缺失当 `not_applicable`
均不能过。

## CF-07 六组合矩阵

`memory_protocol.independent` 是专门用于互测的第二套实现，不是 Reference Host 的别名：

- H1：`reference.host.ReferenceHost` + `reference.server` HTTPS；
- H2：`independent.host2.Host2`，自己的解析、状态机、授权和业务判定；
- C1：`reference.demo_clients.ExampleMemoryApp`，经 Python SDK；
- C2：`independent.client2.Client2`，自有 HTTP/JSON 实现；
- D：`conformance.wire.RawHttpsDriver`，脱离 SDK 的原始驱动。

H2 不导入 SDK/Reference Host；C1 不导入 H2；D 不复用 SDK 判定。三者共享标准文本、
Schema 和词表，以及通用 Python/`jsonssl` 库，这是允许的共同输入/依赖。

```bash
mp conformance run-matrix --output .local/reports/d2-release --json
```

实际运行 **C1/C2/D × H1/H2 = 6 组合、每组合 13 项断言、78/78 pass**。
每组合覆盖：版本协商握手、部分失败、幂等重试、同键异参、按 id 读取、显式修订、
当前视图/历史视图、读/写授权撤销、遗忘与重复遗忘计数、墓碑后历史不可读。

矩阵产物按 CF-04 是 `selection=partial` / `report_status=unverified`，同时单独记录
`matrix_status=pass`、`scope_status=pass`：这只表示 **CF-07 本地六组合矩阵** 和
scope 内状态序列，不是“整体通过”。`scope_note` 明确不等同于标准发布方对稳定版的
外部审查，也不证明未测试的可选能力。普通实现报告的证据仍是回环 HTTPS 和合成
token，不能当作真实平台生产互操作。

## 已知覆盖缺口

规范包 `vectors/mandatory-cases.json` 明确记录：74 个标准用例中仅 **1 个**有
用例级 vector 映射、**72 个**有 test_evidence 链接，按质量 **70 个有直接证据、
3 个仅部分/helper、1 个无链接**（`T-BD-24-1`）。`T-PR-19-1` 的确认状态机
在独立 `ConfirmationCoordinator` 中验证，`T-CF-02-2` 的密文节点在独立
`UnauthorizedCloudRelay` 中验证，`T-AZ-16-1` 只验证撤销后的访问阻断；
这些 helper/子集证据不能当成 Host 端到端通过。64 个补充声明仍无 vector。
核心场景覆盖 16 条义务，不等于全部标准用例
已执行。`spec coverage` 的 `vector_coverage`、`gaps.standard_cases_without_any_evidence`
和 `gaps.standard_cases_with_only_partial_evidence` 会列出这些缺口；不得把
“有义务关联/有测试链接”写成“已验证”。

一些用例确实要求本机不可获得的平台账号、原生通道或独立厂商端；它们应保持
`unverified`，待获得环境后运行。当前没有把这些外部缺口当作 pass。
