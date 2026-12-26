# Examples

- `reference_demo.py`：不需先起进程，使用 `ReferenceTestbed` 和 SDK 的
  `MemoryClient` 经校验过的 HTTPS 做 initialize/write/recall/forget；只打印计数和 id。
- `reference_host.py`：等价于 `python -m memory_protocol reference serve`。
- `app_a_write.py`：对已有本地 Reference Host 写一条 stated 记忆。
- `app_b_read.py`：用另一个身份按 id 读取；初始 B 无授权时返回空，需由管理/控制面授权。

```bash
cd memory_standard
../.venv/bin/python -m examples.reference_demo
```

`reference serve` 会打印 token、CA、base URL。示例中的内容仅用于合成测试，
token 和测试证书不得用于生产。真实平台写入前必须取得用户确认和平台授权。
