# 召回安全

**规约文档**　[S10 安全横切契约](../../../../docs/specs/S10-security.md) · [S07 公共组件](../../../../docs/specs/S07-common.md)

## 模块地图

- `space_predicates.py` 生成空间可见性谓词。`collective_read.py` 从可信维度和成员关系构造有界召回计划。
- `human_authentication/` 提供独立的人机证明。`disclosure.py` 协调用户访问挑战、资源判权与审计。
- `snapshots.py` 保管一次性脱敏快照。`render.py` 消费快照、核验当前版本并按等级还原。
- `agent_view.py` 提供 Agent 分级读取、受控凭据槽位发现和指定字段提取。

## 行为铁律

- 普通 get/search 保持脱敏。用户访问在开始和完成时均经资源判权，完成时复查
  ACTIVE、完整 Scope、记忆 ID、修订号与内容指纹。一次性快照有容量和时间上限。
- Agent 使用控制与用户访问控制分离。凭据槽位发现不解密，字段提取只读取指定片段，
  复核当前分类和允许还原的等级。已启用凭据保护的分级读取须排除受限片段。

## 与其他子目录的边界

资源判权由 MemoryAPI 和公共 Authorizer 完成。受控读取复用 `storage_sec` 的清单校验。
Agent 侧插件继续经公开 SDK 使用能力。
