# agent-memory/docs

`agent-memory` 系统的设计归档目录。
本目录承载**三类长期文档**——总体设计（design）、跨模块规约（specs）与特性文档（features）。

模块内部约束放在对应的 `jiuwen_memory/<subdir>/AGENTS.md`，不在本目录下。

## 文档职责明确分工

| 文档类型 | 存放位置 | 记录什么 | 不记录什么 |
|---------|---------|---------|-----------|
| **spec（规约）** | `docs/specs/S*.md` | 接口契约、数据结构、不变量、注册机制——描述"接口应该是什么样" | ❌ 不列举具体实现（如"当前实现：xxx.py"） |
| **AGENTS.md（实现约束）** | `jiuwen_memory/<module>/AGENTS.md` | 模块地图、当前实现列表、行为铁律、本地约束——描述"当前有哪些实现" | ❌ 不写跨模块契约（归 specs） |
| **features（特性文档）** | `docs/features/F*.md` | 背景、决策、拒绝的方案、验证、已知遗留——描述"为什么这样改" | ❌ 不写接口签名（归 specs），不写实现细节（归 AGENTS.md） |

**核心原则**：
- spec 是契约（长期稳定），只写接口定义
- AGENTS.md 是实现地图，记录当前有哪些实现、文件职责、行为铁律
- features 是决策日志，记录为什么这样改、拒绝了什么方案

**MemoryAPI 对外接口的四处分工**（详见 [S02](specs/S02-memory-api.md)）：

| 位置 | 记什么 |
|---|---|
| `docs/design/architecture.md` §6 | 已实现接口清单 |
| `jiuwen_memory/api/` | 已实现接口代码 |
| `docs/specs/S02-memory-api.md` | 详细介绍与用法（已实现 + 已设计尚未实现，须标注）；方法总览只在此维护 |
| `docs/features/api/`（F01–F10） | 特性决策；不另建方法目录。各 F 覆盖哪些方法见 S02 方法总览 |

尚未实现的接口完成代码上库时：更新 S02（及受影响 F 文档）的尚未实现标注，并补进 architecture.md §6。

## 目录用途

| 目录 | 用途 | 关联触发 |
|---|---|---|
| `design/` | 总体架构与愿景：系统整体设计、技术选型、竞品分析。**长期有效**，描述"系统为什么是这样"。 | 架构方向或技术选型变化时同步更新 |
| `specs/` | 跨模块规约：子模块间的契约、协议、边界、不变量。**长期有效**，描述"系统接口是什么样"。 | 任何**跨模块接口或不变量变动**都必须同步更新；新规约 = 新 spec 文件 |
| `../memory_standard/docs/standard/` | 本硬件生态记忆互通标准草案：同账号下跨 app / 设备 / 云的记忆数据模型、协议、授权、绑定与一致性要求。标准正文只写条款，配套工具设计作为资料性附录，不描述本仓库实现；`README.md` 为目录页，章节按 `NN-<slug>.md` 编号。 | 标准章节或条款编号变化时同步更新 `../memory_standard/docs/standard/README.md` 索引 |
| `features/` | 特性文档：记录来龙去脉与架构决策，通常只增不删；安全能力按下方单一维护约定整合，描述"为什么这样改"。 | 影响公开接口、跨模块协调或有多方案取舍的特性提交代码前必须归档；安全更新归档到已有 F04 |

`specs/` 是状态快照（描述当前），`features/` 是特性日志（描述过程）。spec 改了必须对应一份 features 文档解释"为什么改成这样"。

## 命名规约

```
specs/    SNN-<slug>.md     （如 S01-memory-scope.md）
features/ FNN-<slug>.md     （如 F01-memory-lifecycle-manage.md）
../memory_standard/docs/standard/ NN-<slug>.md      （如 03-protocol.md；README.md 为目录页）
```

- `NN` 是两位递增序号（`01`、`02`、…）；specs 前缀 `S`，features 前缀 `F`
- **features 编号的作用域是所在目录**：顶层 `features/` 与 `features/<module>/` 各自编号，
  目录内唯一；新增文档取所属目录最大号 + 1
- **允许空号**：文档删除或搬走后留下的编号不复用，也不为填平空号重排。已有编号保持稳定，
  搬移只改目录、不改编号——编号是引用锚点，仓库外（PR、issue、收藏）也在引用它
- 搬移的唯一例外：目标目录该编号已被占用时，取目标目录最大号 + 1（编号随目录，不跨目录继承），
  同步改写引用并在目录页体现
- **跨目录引用不写裸编号**：写主题名，能加相对链接就加，如「dreaming D5」「安全能力 F04」；
  裸编号只在同一目录内使用
- 编号不承担阅读顺序：顺序与主题导航由 [`features/README.md`](features/README.md) 目录页承担；
  新增、改名、搬移或删除特性文档时同步更新该页
- 代码/配置注释引用特性文档时同守此约：同模块可写裸编号，跨模块写「主题名 FNN」
  （如 `dreaming F13`、`逻辑分片 F09`）；仓根设计文档写名称（如「文档记忆根设计」）
- `<slug>` 短横线分隔的英文小写，描述主题
- 文件名不带日期——日期写在文档元信息里，不写 commit hash

不允许：同一目录内序号重复、大写字母、空格、无序号的散落 markdown。

> 历史：2026-11-17 做过一次编号去重整理（重复编号的后来者顺延、空号一并收敛），此后按本节
> 规则只增不改，不再整体重排。

### 安全文档例外（单一维护）

安全能力的唯一特性维护页为 `features/common/F04-security-interfaces-and-encryption.md`。
原 F10（PR1）与 F11～F14（PR2）已按能力整合到本页并删除，全文由 Git 历史保留。
F04 是现有安全能力总纲，能力改变时刷新现行描述，不追加按轮次或日期排列的执行日志。
上游合并、基线更新、门禁/验收的复现与测试过程笔记放本地 `security-plans/`，不纳入 PR。
不因这些操作在 `docs/` 新增文档，也不把同一能力再次拆成按 PR 或日期编号的 feature。

安全域阶段性接口备忘已整合到既有 specs 并删除，历史由 Git 保留。安全能力特性
文档只保留 F04；MemoryAPI 的业务签名保持稳定，底层插件通过公开 capability 演进。
现有 specs/模块 AGENTS.md 继续按职责同步事实，不新建重复安全页；上游独立 SSL
文档不在此次整合范围。本地 problems 验收工作记录不纳入实现 PR。

## 内容约定

### specs/ 文档骨架

```markdown
# <Spec 名称>

## 元信息
| 项 | 值 |
|---|---|
| 关联模块 | jiuwen_memory/<path> |
| 最近一次修订日期 | <YYYY-MM-DD> |
| 关联特性文档 | FNN-<slug>.md（可选） |

## 范围 / 边界
（这个规约管什么、不管什么）

## 不变量
（系统在任意时刻必须为真的事实）

## 接口契约
（公共 API 形态、参数语义、错误语义）
❌ 不写"当前实现：xxx.py"——实现列表归 jiuwen_memory/<module>/AGENTS.md

## 数据结构
（关键状态字段及其生命周期）

## 与其它 spec 的关系
```

### features/ 文档骨架

```markdown
# <特性名称>

## 元信息
| 项 | 值 |
|---|---|
| 日期 | YYYY-MM-DD |
| 影响范围 | jiuwen_memory/<path>，docs/specs/SNN-<slug>.md（如有） |
| 测试基线 | <pytest 结果> |
| Refs | #<issue>（如有） |

## 背景
（这个改动为什么必要——上下文、历史、痛点）

## 决策
（选了什么方案，关键的权衡）

## 拒绝的方案
（评估过但没选的 + 为什么没选——避免后人重蹈覆辙）

## 验证
（测试 / lint / 行为基线）

## 已知遗留
（这次没做但应该做的 follow-up）
```

**核心是"决策"和"拒绝的方案"**——commit message 写了 what，features 文档要写 why-not。缺这两节等于没归档。


## 提交约定

每个实现 PR 最终交付**一个合并提交**，统一包含功能代码、测试及相关文档：
`features/FNN-*.md` 新增或同步更新、受影响 `specs/SNN-*.md` 修订日期更新、
受影响 `jiuwen_memory/<subdir>/AGENTS.md` 更新。不再要求拆成三个连续提交。

footer 用 `Refs: #<issue>` 关联 issue；issue 号无法确认时先询问，不要臆造。

## 反模式

- **把 commit message 复制粘贴当特性归档**：features 文档要写 commit 写不下的东西（拒绝的方案、遗留），不是 commit 的拷贝
- **靠 docs 维护代码行为**：实现行为是代码 + 单测的事；docs 描述意图与决策，不是 source of truth
- **不更新 specs**：模块契约改了但 spec 没改，下次读 spec 的人会被误导。提交前自查
- **一次变动拆成多份 features 文档**：一次连贯的设计变动归档为一份，多 commit 落地的特性也只归一份
- **在元信息里写 commit hash**：只写日期（`YYYY-MM-DD`），hash 容易过时
