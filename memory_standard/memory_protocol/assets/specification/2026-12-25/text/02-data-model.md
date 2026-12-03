# 02 数据模型

## 记忆对象

| 字段 | 类型 | 必选 | 填写方 | 定义 |
|---|---|---|---|---|
| `id` | string | ✅ | Host | 全局唯一，不可变 |
| `category` | string | ✅ | Client | 类别，取自 [09 类别词表](09-category-vocabulary.md) |
| `content` | string | ✅ | Client | 自然语言陈述 |
| `created_at` | RFC 3339 时间 | ✅ | Host | Host 记录该记忆的时间 |
| `valid_from` | RFC 3339 时间 | | Client | 陈述在现实中开始成立的时间 |
| `valid_until` | RFC 3339 时间 | | Client | 陈述在现实中不再成立的时间，可以是未来时间 |
| `sensitivity` | string | ✅ | Host | 敏感度，见下文 |
| `provenance` | object | ✅ | Host / Client | 来源，见下文 |
| `derived_from` | list[string] | | Client | 由哪些记忆归纳而来 |
| `supersedes` | list[string] | | Client | 本记忆显式修订的前序记忆 id；不可变且不得成环 |
| `use_constraints` | list[string] | | Host | 对读取方的使用约束，见 [05 授权与审计](05-authorization.md#使用约束) |

- `DM-01` 记忆修订**必须**以新记忆加 `supersedes` 表达，被取代的记忆不被原地修改。
- `DM-02` Host **必须**忽略 Client 写入的、表中由 Host 填写的字段；`id` **必须**以无需协调即可全局唯一的方式生成，如 UUIDv7、ULID。
- `DM-03` 实现**可以**增加扩展字段，扩展字段名**必须**带点分前缀（如 `x.com.example.tier`）；无点字段名保留给本标准。
- `DM-04` 凭据（密码、令牌、密钥、证件号）不属于记忆，Host **必须**拒绝写入。

## 来源

`provenance` 包含以下字段：

| 字段 | 填写方 | 定义 |
|---|---|---|
| `source` | Host | 写入方 Client 标识；Host 自行生成的记忆为保留值 `host` |
| `origin` | Client | 陈述的产生方式，取值见下表；属于来源声明，不构成用户确认凭据 |
| `user_confirmed` | Host | boolean，默认 false；仅可信用户界面明确确认该陈述后置 true |

| `origin` | 定义 | 声明次序（仅用于同级裁决） |
|---|---|---|
| `stated` | 用户明确表达或明确确认 | 1 |
| `observed` | 由用户行为观察得出 | 2 |
| `inferred` | 由模型推断或由其它记忆归纳 | 3 |

- `DM-05` Client 写入带 `derived_from` 的记忆时，`origin` **必须**为 `inferred`；Host 自行生成的记忆（如归纳、`BH-08` 的重新生成），`source` **必须**为 `host`，`origin` **必须**为 `inferred`。

## 敏感度

| 值 | 范围 |
|---|---|
| `normal` | 偏好、习惯等一般个人信息 |
| `personal` | 可识别或联系到用户的信息，如住址、电话 |
| `sensitive` | 个人信息保护法所列敏感个人信息：健康、宗教信仰、生物识别、金融账户、行踪轨迹、不满十四周岁未成年人信息等 |

- `DM-06` Host **必须**取 category 默认敏感度与 Host 对内容判定结果中的较高者作为 `sensitivity`。

## 墓碑

| 字段 | 定义 |
|---|---|
| `id` | 被遗忘记忆的 id |
| `forgotten_at` | 遗忘时间 |

- `DM-07` 墓碑**禁止**包含被遗忘记忆的内容、类别或其它可还原内容的信息。

## 导出包

提供迁移能力时，导出包解密后的逻辑格式为 zip 文件，包含：

| 文件 | 内容 |
|---|---|
| `manifest.json` | `protocol_version`、`account`、`exported_at`、`memory_count`、除清单自身外每个文件的 SHA-256（按解包后的原始字节计算） |
| `memories.jsonl` | 每行一个记忆对象，含被取代的历史记忆 |
| `tombstones.jsonl` | 每行一个墓碑 |

- `DM-08` 导出与导入**必须**由用户在 Host 管理界面发起，**禁止**通过 Client 协议触发。
- `DM-09` 导出包含 `sensitive` 记忆时**必须**整体加密，密钥由用户设定的口令派生。
- `DM-10` 导入时 Host 必须保留原 `id`、`created_at`；只有经可信来源验证的 provenance 才能作为有效来源保留。其余来源按 `DM-15` 降级。同 id 已存在时禁止生成重复记忆。
- `DM-11` 导入必须先合并包内与本地墓碑，并按 `BH-14` 对导入引用关系计算删除闭包，再使记录可读；禁止恢复墓碑本身及其删除闭包中的记录。

## 引用与有效时间

- `DM-12` `supersedes` 与 `derived_from` 必须引用同账号已存在、未被遗忘且调用方有权读取的记忆；墓碑不算存在的记忆，引用它与引用未知 ID 均返回 `denied`；显式修订还必须属于该 Client 自己写入的记忆，并具有目标类别的 write 授权。不满足时统一返回 `denied`，不得暴露目标存在性。Host 用户管理操作不受 Client 所有权限制。两种关系均禁止成环。
- `DM-13` 有效区间为 `[valid_from, valid_until)`；缺省下界为无穷早，缺省上界为无穷晚。有界时起点必须早于终点；比较时间必须按 UTC 时间点进行。`created_at` 表示记录时间，不代替现实有效时间。
- `DM-14` 派生记忆必须继承全部来源的最高敏感度和使用约束的并集；不得通过归纳或改变 category 降级。来源关系必须保留用于删除传播。Client 未申报来源的违规使用由 Client 合规审查覆盖，Host 不声称能自动识别全部来源。
- `DM-15` 导入必须验证账号归属及包结构、散列、引用关系；同 id 不同内容必须隔离并报告冲突，不得覆盖。未经可信来源验证的记录，其有效 provenance 必须设为 `source: host`、`origin: inferred`、`user_confirmed: false`；原声明仅可保存在标为不可信的点分扩展字段中，不参与授权、所有权或裁决。导入包不得恢复授权或开发者身份。敏感度必须重新评估，导入敏感内容须按 `BH-05` 确认。
