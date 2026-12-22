# 存储安全

**规约文档**　[S10 安全横切契约](../../../../docs/specs/S10-security.md) · [S07 公共组件](../../../../docs/specs/S07-common.md)

## 模块地图

- `isolation.py` 以完整 Scope 构造私有命名空间，校验同组织迁移和按已指定维度清理的范围。
- `privacy/` 维护私有片段引用、关联清单、事务和失败回读。
- `cryptography/` 提供 CryptographyProvider、KeyProvider 和本地信封实现。
- `audit_integrity/` 提供链式审计证明、链存储契约与验证。
- `audit_integrity/_compat/` 转发旧的审计实现路径。仅导入实现包不会注册
  `chained_hmac`，加载具体模块时才注册，新旧路径共用同一个模块。

## 行为铁律

- 精确归属校验与按范围清理使用不同的匹配规则。迁移只转移已核验的不透明引用。
- 沿用原有密文格式、上下文绑定、密钥来源与审计验证规则。

## 与其他子目录的边界

用户与租户隔离仍由各存储后端按 Scope 落实。私有片段通过独立 PrivacyStore 持久化，
不接入普通检索。此处不复制存储后端或资源授权规则。
内存和 SQLite 审计后端在 [common/audit/audit_impl](../../audit/audit_impl/)，
由公共插件装配入口加载。
