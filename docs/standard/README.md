# 生态记忆互通标准（草案）

## 元信息

| 项 | 值 |
|---|---|
| 状态 | 草案 |
| 最近一次修订日期 | 2026-12-08 |
| 协议版本 | `2026-12-08` |

## 范围

本标准规定本硬件生态内，同一用户账号下的 app 与 agent 读写同一份个人记忆所需的
数据模型、协议操作、行为语义、授权、绑定与一致性要求。适用设备包括手机、平板、电脑、
穿戴、车机，以及本生态云端。

本标准不规定：

- 检索、排序、去重判定的算法；
- 记忆的存储结构、索引与向量表示；
- 从对话或行为中抽取记忆的过程。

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
| [03 协议](03-protocol.md) | 握手、write / recall / forget、错误 |
| [04 行为语义](04-behavior.md) | 去重、冲突裁决、遗忘、同步一致性 |
| [05 授权与审计](05-authorization.md) | 权限模型、用户同意、使用约束、审计 |
| [06 绑定](06-bindings.md) | 设备内 IPC、MCP、跨设备 |
| [07 一致性](07-conformance.md) | Device Host / Cloud Host / Client 的合规要求 |
| [08 安全与隐私](08-security-privacy.md) | 威胁与对应条款 |
| [09 类别词表](09-category-vocabulary.md) | 标准 category 及扩展规则 |
| [10 OMP 映射](10-omp-mapping.md) | 资料性：与 Open Memory Protocol 的字段映射 |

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
    "provenance":{"source":"com.example.takeout","origin":"stated"},
    "use_constraints":["no_persist"]}],
  "next_cursor":null}}
```

## 引用

规范性引用：

- RFC 2119 / RFC 8174：规范性用语
- JSON-RPC 2.0：消息格式
- Model Context Protocol：MCP 绑定的传输与授权，具体版本与链接尚待固定，属于发布阻断项
- RFC 3339：时间格式

资料性引用：

- Open Memory Protocol（OMP）编辑草案 v0.6，2026-11-09
- W3C AI Agent Memory Interoperability Community Group 章程，2026-06-19；draft-saihm-memory-protocol
- 《中华人民共和国个人信息保护法》
- GDPR（EU 2016/679）

## 草案发布门槛

本目录是独立生态协议设计，不表示仓库 MemoryAPI 已实现这些能力。当前修订允许用户单独授权云端敏感明文处理，并允许离线 Host 按本地有效授权服务；撤销在设备重新联网同步后生效。

正式发布前仍须完成：

- 固定 MCP 规范版本及链接，定义 MCP initialize 中客户端协议版本、扩展声明、服务端限制与能力的完整字段映射；不得使用“发布时最新版本”作为可复现依赖。
- 提供记忆、请求、响应、导出清单和同步记录的机器可验证 Schema，以及完整错误与边界夹具。
- 定义跨设备身份签名载荷、请求绑定、重放防护、密钥轮换、设备退出同步组及丢失设备撤销流程。
- 固定导出加密容器、口令派生参数、账号迁移与备份恢复的互操作配置。
- 核验 OMP 映射及外部资料性引用；隐私条款映射不构成法律合规认证。

这些缺项是发布阻断项，不能仅凭本章条款宣称跨厂商互操作合规。

## 本版范围边界

本版不定义跨账号家庭共享、代理他人授权、独立工作空间、应用内部 agent 隔离、任务执行状态迁移或系统级“不记录”开关。儿童和访客模式的专门产品流程不在本版定义；已有敏感信息要求与无登录账号禁止访问的要求仍适用。已读出副本的遗忘边界见 `AZ-18`，设备端授权粒度见 `BD-11`。
