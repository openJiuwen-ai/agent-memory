# 生态记忆互通标准（草案）

## 元信息

| 项 | 值 |
|---|---|
| 状态 | 草案 |
| 最近一次修订日期 | 2026-12-14 |
| 协议版本 | `2026-12-08` |

## 范围

本标准规定本硬件生态内，同一用户账号下的 app 与 agent 读写同一份个人记忆所需的
数据模型、协议操作、行为语义、授权、绑定与一致性要求。适用设备包括手机、平板、电脑、
穿戴、车机，以及本生态云端。

本标准不规定：

- 检索、排序、去重判定的算法；
- 记忆的存储结构、索引与向量表示；
- 从对话或行为中抽取记忆的过程。

## 判定原则

标准允许实现不同，但同一项要求的合法结果必须能由第三方独立判定。

| 规则类型 | 比较依据 |
|---|---|
| 固定规则 | 相同前提下比较确定的输出与副作用，例如错误层级和视图顺序 |
| 声明参数 | 先记录带版本的声明，再按其数值与边界判定；禁止事后改变本次判据 |
| 允许集合 | 只接受条款列出的分支，各分支须满足对应前提 |
| 实现自由 | 不评价模型、语义命中率、存储或内部执行顺序，只检查对外约束 |


同一协议版本、绑定、声明能力、授权、初始状态、逻辑时间、操作顺序和已知关系下，独立实现必须对规范约束的结果作出相同判定。比较响应、错误、后续可见状态及规定的证据，不比较内部算法。生成的标识符可不同，但引用、相等性和重试结果必须保持一致。

例如，两个实现可以对“喜欢清淡”和“不吃辣”是否等价持不同判断；给定等价关系和相同去重条件后，都须返回已有 ID。语义搜索的命中集合可以不同，未授权条目不得出现在任何一方的结果里。

规范性正文是判定依据。Schema 表达结构，测试向量表达给定条件下的预期行为，示例和参考实现不创建义务。冲突处理、稳定版本验收与独立互操作要求见 [07 一致性](07-conformance.md)。

## 术语

| 术语 | 定义 |
|---|---|
| 记忆 | 关于用户的一条可独立寻址的陈述，结构见 [02 数据模型](02-data-model.md) |
| Host | 持有记忆并对外提供本协议服务的系统组件，分为 Device Host 与 Cloud Host |
| Client | 通过本协议读写记忆的 app 或 agent |
| 授权 | 用户授予某个 Client 对某类记忆的读或写权限 |
| 墓碑 | 记忆被遗忘后留下的、不含内容的删除记录 |

## 规范性用语

**必须 / 禁止 / 应当 / 不应当 / 可以** 分别对应 RFC 2119 / RFC 8174 的
MUST / MUST NOT / SHOULD / SHOULD NOT / MAY。规范性条款带编号（如 `DM-01`），
[一致性](07-conformance.md) 按编号引用。

| 前缀 | 含义 | 所在章节 |
|---|---|---|
| `AR` | Architecture，架构 | 01 |
| `DM` | Data Model，数据模型 | 02 |
| `PR` | Protocol，协议 | 03 |
| `BH` | Behavior，行为语义 | 04 |
| `AZ` | Authorization，授权与审计 | 05 |
| `BD` | Binding，绑定 | 06 |
| `CF` | Conformance，一致性 | 07 |
| `CV` | Category Vocabulary，类别词表 | 09 |

## 目录

| 章节 | 内容 |
|---|---|
| [01 架构](01-architecture.md) | 角色、Host 类型、终端、部署关系 |
| [02 数据模型](02-data-model.md) | 记忆对象、来源、敏感度、墓碑、导出包 |
| [03 协议](03-protocol.md) | 握手、幂等等价、读取视图、分页与错误优先级 |
| [04 行为语义](04-behavior.md) | 去重、冲突裁决、遗忘、同步完成与期限 |
| [05 授权与审计](05-authorization.md) | 权限模型、用户同意、使用约束、审计 |
| [06 绑定](06-bindings.md) | 基础：IPC、HTTPS；可选：跨设备、MCP；平台绑定声明 |
| [07 一致性](07-conformance.md) | 实现合规、规范包一致性与独立互操作验收 |
| [08 安全与隐私](08-security-privacy.md) | 威胁与对应条款 |
| [09 类别词表](09-category-vocabulary.md) | 标准 category 及扩展规则 |
| [10 OMP 映射](10-omp-mapping.md) | 资料性：与 Open Memory Protocol 的字段映射 |
| [11 开源工具设计](11-open-source-tooling.md) | 资料性：协议 SDK、参考实现、调试与测试控制适配器 |

## 示例

```jsonc
// 请求
{"jsonrpc":"2.0","id":1,"method":"memory/recall","params":{
  "query":"用户的饮食偏好",
  "categories":["pref.food.*"],
  "budget":{"max_tokens":500}}}

// 响应
{"jsonrpc":"2.0","id":1,"result":{
  "memories":[{
    "id":"mem_01",
    "category":"pref.food.diet",
    "content":"不吃辣",
    "created_at":"2026-03-01T10:20:00Z",
    "valid_from":"2026-03-01T00:00:00Z",
    "sensitivity":"normal",
    "provenance":{"source":"com.example.takeout","origin":"stated","user_confirmed":false},
    "use_constraints":["no_persist"]}],
  "next_cursor":null}}
```

## 引用

规范性引用：

- RFC 2119 / RFC 8174：规范性用语
- JSON-RPC 2.0：消息格式
- RFC 9110、RFC 6750：HTTP 语义与 Bearer 令牌（HTTP 绑定）
- RFC 3339：时间格式

资料性引用：

- [Model Context Protocol](https://modelcontextprotocol.io/specification)：可选适配的外部协议，版本由适配声明指定

- Open Memory Protocol（OMP）编辑草案 v0.6，2026-11-09
- W3C AI Agent Memory Interoperability Community Group 章程，2026-06-19；draft-saihm-memory-protocol
- 《中华人民共和国个人信息保护法》
- GDPR（EU 2016/679）

## 互操作边界

核心协议定义记忆对象、操作、授权和行为语义，不依赖具体 Agent 框架。Device Host 的基础绑定为本机 IPC，Cloud Host 的基础绑定为 HTTPS 上的 JSON-RPC。跨设备访问与 MCP 适配按声明分别验证，不是基础合规的前提。

本草案定义了绑定声明与授权参数的逻辑契约，不指定具体平台的服务注册表、原生接口或账号入口。平台互通须提供 [06 绑定](06-bindings.md) 要求的版本化映射。跨设备证明与密钥管理、导出加密与恢复配置尚未统一。未约定相同配置的实现不能据此声称这些能力跨厂商互通。机器可读 Schema 和测试样例不替代正文；资料性映射不构成外部协议或法律合规认证。

## 本版范围边界

本版不定义跨账号家庭共享、代理他人授权、独立工作空间、应用内部 agent 隔离、任务执行状态迁移或系统级“不记录”开关。儿童和访客模式的专门产品流程不在本版定义；已有敏感信息要求与无登录账号禁止访问的要求仍适用。已读出副本的遗忘边界见 `AZ-18`，设备端授权粒度见 `BD-11`。
