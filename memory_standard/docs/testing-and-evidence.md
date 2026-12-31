# 测试与证据

## 本地复现命令

以下命令从 `memory_standard/` 目录执行；`--source docs/standard` 指本目录的
`docs/standard/`。`mp` 需要先执行
`python -m pip install -e ".[dev]"`，未安装时请将 `mp` 替换为
`python -m memory_protocol`。

```bash
../.venv/bin/python -m pytest -q tests
../.venv/bin/ruff check .
```

本轮最终实测（2026-12-25）：

- `pytest -q tests` → **138 passed**（约 23s）。
- `ruff check .` → `All checks passed!`
- `spec lint` → 125 条款、74 标准用例、11 JSON 围栏、0 errors。
- `spec validate-examples` → 11 JSON 检查、跳过 2、0 错误。
- `spec coverage --package memory_protocol/assets/specification/2026-12-25` →
  125 条款/129 义务，127 条强制义务有补充/标准用例关联，138 个 case id，
  `vector_coverage` 显示用例级 vector 仅 1/74、72 个 test_evidence 链接；
  按质量 **70 个直接证据、3 个仅部分/helper、1 个无链接（T-BD-24-1）**；
  不代表实际合规。
- `conformance run-core` → 16 步 pass；报告 scope pass、selection partial、
  overall unverified（CF-04 正确行为）。
- `conformance run-sync` → T-BH-11-1 pass，含真实 `time.monotonic` 轮次。
- `conformance run-matrix` → 6 组合 × 13 断言 = 78/78 矩阵断言 pass；报告整体为
  `selection=partial` / `status=unverified`，另记 `matrix_status=pass`，
  不是稳定版发布审查。
- `spec verify-package` → 清单/散列/Schema/示例校验 `ok=true`。

## 资产

```text
memory_protocol/assets/specification/2026-12-25/  规范包（manifest、sources、schemas、examples、obligations、vectors）
.local/reports/core-shared/        核心场景 report.json/.md/-junit.xml、evidence、environment、manifest
.local/reports/d1-sync/            T-BH-11-1.json
.local/reports/d2-release/         d2-release-report.json/.md/-junit.xml、matrix-evidence.json
.local/reports/coverage-2026-12-25.json  条款/义务/vector 缺口快照（生成后列出）
.local/reports/standard-case-evidence.md 74 个标准用例的 vector/测试证据与缺口矩阵
.local/reports/ecosystem-06-precheck.json  06 示例仅 precheck 的结果
.local/reports/ecosystem-06-example/        缺平台对端证据时的 ecosystem report（unverified）
```

核心证据和报告通过 `redaction.py` 脱敏：不含 `不吃辣`、`喜欢甜`、`test-token-*`。
核心报告摘要是重新生成后的当前规范包 digest，不应手工改到旧值。

## 从源码重新生成

```bash
../.venv/bin/python -m memory_protocol spec build \
  --source docs/standard --output memory_protocol/assets/specification/2026-12-25
../.venv/bin/python -m memory_protocol spec verify-package \
  --package memory_protocol/assets/specification/2026-12-25
../.venv/bin/python -m memory_protocol conformance run-core \
  --output .local/reports/core-shared
../.venv/bin/python -m memory_protocol conformance run-sync \
  --output .local/reports/d1-sync
../.venv/bin/python -m memory_protocol conformance run-matrix \
  --output .local/reports/d2-release
```

`spec build` 默认只生成 draft；`--status stable` 在缺少发布门禁证据时拒绝并返回
退出码 3，不能用来把草案包装成稳定版。报告不是证明文件本身；真实平台证据必须
另行收集和审查。

## 测试分布

- `test_spec_*`、`test_obligations.py`、`test_spec_diff.py`：A1–A3、Schema/示例、
  义务表、差异和 CLI。
- `test_reference_host.py`、`test_sdk_and_https.py`、`test_conformance_runner.py`、
  `test_core_acceptance.py`：B1–B3、SDK、HTTPS、跨应用核心场景。
- `test_client_adapter.py`、`test_inspector.py`、`test_ecosystem_validator.py`：C1–C3。
- `test_bindings_d1.py`、`test_sync.py`、`test_portability.py`：D1 的 IPC/MCP/跨设备、
  同步、迁移模拟。
- `test_interop_matrix.py`：D2 六组合矩阵。
- **未覆盖**：真实平台原生 IPC、真实账号/设备、真实 MCP 传输、真实同步组、
  硬件密钥审计和独立厂商 H2 的现场互操作。
