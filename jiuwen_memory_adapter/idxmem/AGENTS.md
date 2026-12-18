# IdxMem adapter

- 只通过 jiuwen_memory.api 访问原生记忆。保持运行时可选，主库装配不得导入 idxmem。
- 原始对话库由宿主显式授权并按完整用户作用域隔离。不要用第二次 add 保存原文。
- 查询扩展只传递候选 ID，所有 ID 必须由本域回读和复核。保留原始证据顺序、来源与预算。
- 修改后运行 tests/unit/adapter/test_idxmem.py 和 tests/unit/storage/test_graphmem_recaller.py。

- 索引通过装配注入的原子 KV 端口读写。禁止额外打开 SQLite。仅用公开 API 回读业务单元。
- 仅从审核过的离线 wheel 安装，校验 SHA-256。原生检索与证据拼接不得持有索引锁。
- 宿主清空索引后丢弃该作用域缓存。模型调用失败时仅跳过可选候选，不吞掉鉴权异常。
