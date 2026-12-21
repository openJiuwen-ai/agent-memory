# 演进安全

**规约文档**　[S10 安全横切契约](../../../../docs/specs/S10-security.md) · [S07 公共组件](../../../../docs/specs/S07-common.md)

## 模块地图

- `inheritance.py` 为派生记忆合并来源的敏感等级和检测依据。

## 行为铁律

- 仅完整 Scope 相等的来源参与合并。当前记忆等级也参与比较，按已有等级策略取最高有效等级。
- 规则名与类别分别去重、排序并截断到原上限。继承不读取片段原文，不赋予查看权限。

## 与其他子目录的边界

构建和演进流程沿用 PrivacyProtection 接口。等级排序复用 `write_sec/detection` 的策略，
诊断字段复用 `basic_sec/privacy` 的元数据定义。
