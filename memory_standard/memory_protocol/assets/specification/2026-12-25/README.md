# Memory Interoperability Standard 2026-12-25 (draft)

本目录是 `mp spec build` 从工作区标准正文生成的版本化规范包。

- `text/`：规范正文副本，只读使用，不反向定义标准。
- `schemas/`：JSON Schema 2020-12，按持久对象、请求、响应、错误、
  平台规范、实现声明、报告、导出清单、同步记录与交换配置分开。
- `vocabulary/`：类别、默认敏感度与扩展规则。
- `examples/`：带预期结果与 JSON Pointer 的合法/非法样例。
- `obligations/`：强制义务覆盖表（`CF-03`/`CF-05`）。
- `vectors/`：可执行一致性场景与证据要求。
- `manifest.json`：协议版本、状态及每个文件的路径、SHA-256、大小。
- `manifest.sha256`：`manifest.json` 自身摘要，单独保存。

校验：`mp spec verify-package --package .`。
Schema 仅表达结构；授权、身份、时间与状态判定由执行器、Inspector 和
独立证据完成。格式正确不代表来源真实、口令正确或操作获准。

工具版本：`0.1.0`。工具版本与协议版本分别记录。
