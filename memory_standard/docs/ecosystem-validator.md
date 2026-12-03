# Ecosystem Validator

## 两类问题分开

`precheck` 只看**声明配对与交换前提**：平台 profile 和实现声明是否结构合法、
profile id/version、binding/role、binding 规范、共同协议版本、必需操作/能力、
sync/portability 交换配置等。它不声称实现合规或平台接入 pass。

`validate_access` 在此基础上还要核对：

- 实现报告是否 target/协议/digest 一致，状态和 selection 是否符合 CF-04；
- 声明中的平台角色/绑定/操作/能力是否对应；
- 独立平台对端证据、测试账号隔离和所需检查项是否满足；
- 测试环境/报告是否 stale；缺证据只能 `unverified`。

`fail` 中会区分 domain（平台前置、实现违例、证据缺口等）；平台前置缺失不能被汇总
成“实现违例”，实现报告自身 fail 才进入 implementation violation。报告和 markdown/
junit 输出保持结论可追溯。

## 示例命令

```bash
mp ecosystem precheck \
  --profile memory_protocol/assets/specification/2026-12-25/examples/valid/platform-profile-valid.json \
  --implementation memory_protocol/assets/specification/2026-12-25/examples/valid/implementation-declaration-valid.json \
  --json

mp ecosystem validate \
  --profile <profile.json> --implementation <impl.json> \
  --report <implementation-report.json> \
  --peer-evidence <peer-evidence.json> \
  --package memory_protocol/assets/specification/2026-12-25 \
  --output .local/reports/ecosystem-example --json
```

无报告/无独立平台对端证据时，exit code 为 `3`、status 为 `unverified`；CLI 仍会按
`--output` 写 `ecosystem-report.json/.md/-junit.xml` 和证据文件，便于看到缺项。
07 章的 06 示例 profile/implementation 可用 `precheck` pass，但不能据此推出
`validate_access` pass。

## 证据边界

当前环境只能检查输入证据内部自洽与结构约束。真实平台账号、原生身份、真机对端、
平台业务授权和独立厂商 H2 必须由平台方提供；本环境不能验证。`peer-evidence` 中的
证明和平台测试报告若含 `approved`、账号、设备等字段，需要审查其来源和完整性，
不能仅因 JSON schema 通过而采信。

报告包含 `kind=ecosystem`，与单实现 report 分开；不与 D2 六组合矩阵报告混用。
