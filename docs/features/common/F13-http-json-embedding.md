# 可配置的 HTTPS JSON 向量化

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-17 |
| 影响范围 | jiuwen_memory/common/embedder、S07、S08 |
| 测试基线 | tests/unit/common/test_http_json_embedder.py |
| Refs | #485 |

## 背景

部分模型网关只接受单条文本，且各自规定鉴权头、正文键名和返回向量的路径。已有 OpenAI 客户端依赖其 SDK 协议，只配置地址与模型无法处理这些差异。构建和检索两侧只要求输入顺序、向量空间和输出维度一致。

## 决策

新增可选的 `http_json` 实现。调用方在实例参数中声明固定字段、动态字段名、业务状态和向量位置。按输入顺序逐条发送，整批使用同一个端点快照。只重试发送前的建连错误，证书校验失败直接终止。任一条失败不返回部分结果。

插件按 S09 声明向 `embedder_base_url` 发送查询和文档文本。运行时可通过 ConfigSource 轮换密钥。变更目标地址时须重新装配，避免把现有凭据发送给新端点。

以下示例将文本放入 sentence，使用动态模型名与逐条生成的请求 ID，读取 result.values。模型密钥由运行环境提供，静态请求头只放非敏感值。

```yaml
memory_api:
  globals:
    embedder_base_url: https://gateway.example/v2/encode
    embedder_model: example-v1
    embedder_api_key: ${EMBEDDING_KEY}
    embedder_dim: 1024
  embedder:
    default:
      target: http_json
      params:
        skip_tls_verify: false
        api_key_header: X-Token
        headers: {X-Client: memory}
        body: {task: search}
        fields: {text: sentence, model: engine, request_id: trace}
        success: {path: [meta, code], equals: 200}
        response: {path: [result, values], decode_json_string: true, unwrap_single_row: true}
```

若另一个服务接受 input，返回 items 数组首项的 embedding，替换 params 即可。

```yaml
params:
  fields: {text: input}
  response: {path: [items, 0, embedding]}
```

## 受控环境的证书联调

默认使用系统信任库。指定私有 CA 时设置 `embedder_ssl_verify: true` 和 `embedder_ssl_ca_cert`。单独设置 `embedder_ssl_verify: false` 仍会校验证书。

仅当无法及时补齐测试网关证书链时，才可在该实例的 `params` 中显式设置 `skip_tls_verify: true`。此时生成独立的 TLS 上下文，跳过证书链与主机名校验，并发出运行时警告。仍只允许 HTTPS。无法确认服务端身份可能导致凭据及文本泄露，只用短期测试凭据与合成数据。

开关只接受布尔值，不从 globals 继承，开启时拒绝非空的 `embedder_ssl_ca_cert`。删除开关或改回 `false`，按需配置受信 CA 并重新装配。其他实例及进程默认上下文不变。

## 拒绝的方案

按模型名推断协议会使同一模型的不同部署互相影响。每个站点注册专用实现会将业务字段引入共享库。自由执行模板脚本难以约束可访问的数据和凭据，首版只支持声明式映射，JSON 序列化器负责转义输入。

## 验证

单元测试覆盖 YAML 装配、768 维向量、外发地址声明、不同字段映射、根数组与嵌套路径、单行字符串解码、顺序、维度、有限数值、字段冲突、超时、证书错误、凭据轮换、实例隔离、错误类型、CA 冲突及恢复校验。协议测试独立于部署资源。

## 已知遗留

每条文本一次 HTTPS POST，不合并请求。动态签名、复杂嵌套请求体及异步任务协议需要独立实现。更换模型前须确认维度与存量向量是否兼容，必要时重新生成向量。
