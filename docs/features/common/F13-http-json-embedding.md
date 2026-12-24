# 可配置的 HTTPS JSON 向量化

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-17 |
| 影响范围 | jiuwen_memory/common/embedder、S07、S08 |
| 测试基线 | tests/unit/common/test_http_json_embedder.py |
| Refs | #485 |

## 背景

单文本向量服务可能把输入放在顶层字段、数组或嵌套对象中，返回向量的位置也可能不同。已有 OpenAI 兼容接口继续使用原客户端。对于其他同步 HTTPS JSON 接口，构建和检索共用一份映射，确保两侧使用相同模型和维度。

## 决策

内置 `http_json` 逐条发送 HTTPS POST。构建与检索共用实例，整批使用同一端点快照，结果与输入顺序一致。每条文本的 `embedder_timeout` 从首次建连前算起。建连重试、发送、接收响应头和读取完整正文共享同一个截止时间。只重试发送前的建连错误，证书校验失败或超出总时限直接终止。任一条失败不返回部分结果。

标准库 HTTPS 客户端的 socket 超时只约束单次阻塞，无法为 DNS 和持续分段返回的响应设定总时限。为此，每个实例按需启动并复用工作线程。运行和排队中的请求合计最多 8 条，满额时新请求立即返回 `BackendError`，不会继续入队。批内仍按顺序逐条提交，不预先提交整批文本。

请求超时后会尝试中断已连接的 socket。仍在系统解析或建连的任务保留名额直到退出，过期后不会发送正文。Runtime 关闭时停止接收任务并取消尚未启动的任务。独立构造实例的调用方应在用完后调用 `close()`。

`request_template` 直接描述 JSON 正文。对象和数组可嵌套，固定值保留 JSON 类型。模板至少引用一次 `text`。省略模板时发送 `{text: {$var: text}}` 对应的单字段对象。

| 变量节点 | 请求中的值 |
|---|---|
| `{$var: text}` | 当前输入文本，由 JSON 序列化器转义 |
| `{$var: model}` | 本批绑定的 `embedder_model`，引用时须非空 |
| `{$var: request_id}` | 每条请求按需生成的 UUID，同一请求内重复引用取同一值 |

装配时校验并复制模板。以根为第 0 层，变量节点按叶子计，最大深度 8。对象键必须为字符串，含 `$var` 的节点只能有这一个键。拒绝未知变量、非 JSON 常量和非有限浮点数。模板只替换变量节点，不解释字符串中的代码、函数或变量名，输入文本不再展开。

配置加载器仍会先展开 YAML 中的 `${VAR}`。将密钥放在 `embedder_api_key`，不要将凭据写入模板或静态请求头。按 S09 声明查询和文档文本的外发地址。须在实例或全局配置中显式填写完整的 `embedder_base_url`。装配时和每批调用前都将 ConfigSource 返回的地址与声明地址比对，主机、端口或路径不一致时拒绝发送。允许在同一地址下轮换密钥。更换网关时须同步更新声明地址及对应凭据并重新装配。

### 自定义字段和字符串向量

以下是服务配置中的 `memory_api` 段。SDK 使用 `Config.from_yaml_str` 时传入该段内部的 `globals` 和 `embedder`。此例向 `X-Token` 写入密钥原值，用 `meta.code` 检查业务状态，并从 `result.values` 读取编码成 JSON 字符串的单行向量。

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
        api_key_header: X-Token
        headers: {X-Client: memory}
        request_template:
          sentence: {$var: text}
          engine: {$var: model}
          task: search
          traceId: {$var: request_id}
        success: {path: [meta, code], equals: 200}
        response:
          path: [result, values]
          decode_json_string: true
          unwrap_single_row: true
```

迁移早期配置时，把固定的 `body` 键值原样移入模板，把 `fields` 的每个目标字段改写成变量节点。例如 `fields: {text: sentence}` 对应上例的 `sentence: {$var: text}`。移除旧的 `body` 和 `fields`，否则装配会报错。鉴权、状态检查和响应配置可沿用。

### 数组中的响应对象

其余示例只替换实例的 `params`。默认通过 `X-API-Key` 发送密钥。此例保留布尔值，并提取 `data` 第一项的向量。

```yaml
params:
  request_template:
    input: {$var: text}
    model: {$var: model}
    normalize: true
  success: {path: [status], equals: SUCCESS}
  response: {path: [data, 0, embedding]}
```

### 多层对象和数组输入

使用 `Authorization` 时原样发送密钥，不自动添加前缀。数组表示一条请求的数据结构，每条输入仍各自发送一次。

```yaml
params:
  api_key_header: Authorization
  request_template:
    model: {$var: model}
    input:
      texts: [{$var: text}]
    parameters:
      normalize: true
      text_type: document
  success: {path: [code], equals: 0}
  response: {path: [output, embeddings, 0, embedding]}
```

业务状态检查可选，启用时同时比较类型和值。两个响应开关默认关闭。开启后，字符串最多再解码一次，单行矩阵才会展开为向量。需要检查行数时，把响应路径指向整个矩阵。显式取第 0 项只选择该项，无法检查其他行。最终向量须通过维度与有限数值校验。

## 受控环境的证书联调

默认使用系统信任库。指定私有 CA 时设置 `embedder_ssl_verify: true` 和 `embedder_ssl_ca_cert`。单独设置 `embedder_ssl_verify: false` 仍会校验证书。

仅当无法及时补齐测试网关证书链时，才可在该实例的 `params` 中显式设置 `skip_tls_verify: true`。此时生成独立的 TLS 上下文，跳过证书链与主机名校验，并发出运行时警告。仍只允许 HTTPS。无法确认服务端身份可能导致凭据及文本泄露，只用短期测试凭据与合成数据。

开关只接受布尔值，不从 globals 继承，开启时拒绝非空的 `embedder_ssl_ca_cert`。删除开关或改回 `false`，按需配置受信 CA 并重新装配。其他实例及进程默认上下文不变。

## 拒绝的方案

逐个映射字段需要额外定义路径写入、数组合并与冲突规则。结构化模板让固定值和动态值共用同一棵 JSON 树。无需引入字符串模板引擎或按厂商增加分支。

## 验证

单测覆盖三种协议结构、768 维向量、变量复用、特殊字符、静态类型、模板快照、无效配置拒绝、响应解析、批内线程复用、连续建连超时后的容量恢复和关闭清理、建连重试与慢响应的总时限、证书校验、凭据轮换、装配前后的地址覆盖和出站声明。

## 已知遗留

每条文本一次 HTTPS POST，不合并请求。模板不支持脚本、条件、循环、动态签名、令牌刷新及异步轮询。更换模型前须确认维度与存量向量是否兼容，必要时重新生成向量。
