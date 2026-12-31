# 10 OMP 映射（资料性）

本章给出本标准记忆对象与 Open Memory Protocol 编辑草案 v0.6 记忆对象之间的字段对应，
供与外部系统交换记忆时参考。

| 本标准 | OMP v0.6 | 说明 |
|---|---|---|
| `id` | `identifier` | |
| `content` | `body` | OMP 另需 `media_type`，取 `text/plain` |
| `category` | `tags` | 映射为单个 tag |
| `created_at` | `created_at` | |
| `valid_from` / `valid_until` | `valid_from` / `valid_until` | |
| `provenance.source` | `provenance[]` 中 `kind: system` 的条目 | |
| `provenance.origin` | `evidence[].relation` | `stated`、`observed`、`inferred` 同名对应 |
| `derived_from` | `links[]`，`rel: derived_from` | |
| `supersedes[]` | `links[]`，`rel: supersedes` | 每个目标单独映射 |
| `use_constraints` | `use_constraints` | `no_share` 对应 `no_export` |
| `sensitivity` | 无 | 作为扩展字段携带 |
| 墓碑 | `tombstone: true` 的记忆对象 | |
| 导出包 `manifest.json` | OMP manifest | `exported_at` 同义 |

本表尚未完成外部草案逐字段核验，不构成无损互通保证。`user_confirmed`、冲突边、授权及开发者身份不得由外部字段直接提升为可信状态；`no_share` 与 `no_export` 的适用主体和模型服务例外需核验后方可转换，不得仅按名称等同。
