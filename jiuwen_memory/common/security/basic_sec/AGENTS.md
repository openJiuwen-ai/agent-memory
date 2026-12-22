# 公共安全

**规约文档**　[S10 安全横切契约](../../../../docs/specs/S10-security.md) · [S07 公共组件](../../../../docs/specs/S07-common.md)

## 模块地图

- `bootstrap.py` 在配置解析前按固定顺序注册能力。`runtime.py` 管理具名能力装配、健康检查与关闭。
- `types.py`、`request_context.py` 和 `principal.py` 分别定义跨层类型、受控请求上下文与主体比较。
- `authentication/` 维护凭据、主体登记及 api_key、dev、trusted、local_token 认证。
- `authorization/` 维护 Authorizer、授权和委托真源、委托绑定、空间角色及判定规则。
- `protection/` 处理绑定策略、速率限制和工作负载并发上限。
- `capabilities.py` 与 `_assembly_lifecycle.py` 管理可选能力与资源所有权。
  `_private_sqlite.py` 和 `_sqlite_state.py` 管理私有 SQLite 打开检查及构造失败清理。
- `privacy/` 维护统一隐私契约、分类元数据和 regex 提供者的装配。
- `_compat/` 维护旧契约路径的转发。两个按需加载的入口只在调用者使用旧的
  `privacy`、`human_authentication` 路径时引入对应契约。

## 行为铁律

- 请求主体来自认证器。授权复用既有真源，受托操作不替换实际认证主体。
- 共享资源按实例身份去重，构造失败清理新建资源，关闭时保留既有依赖顺序。
- 实现注册仍通过各自的 Producer 完成。导入公共契约不提前加载实现包。

## 与其他子目录的边界

MemoryAPI 执行资源检查，Authorizer 负责裁决。空间判定属于公共授权，
召回可见集合的过滤条件由 `read_sec` 构造。业务层通过既有契约调用能力。

兼容目录仅加入安全包自身的查找路径。新旧路径混用时，带注册装饰器的实现模块
只按五域中的规范名称执行一次，复用同一组类型和工厂。仓内调用使用新路径。
