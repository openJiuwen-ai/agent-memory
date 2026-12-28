# Security 安全功能使用指南

最近一次修订日期：2026-12-15

适用版本：面向 0.2.2 的安全能力，当前以包含 PR #406 的 `mem2.0` 代码为准。

本文说明记忆服务的配置、调用和安全验收。存储后端的扩展开发请查阅
[S06 存储契约](../../specs/S06-storage.md) 与 [S10 安全契约](../../specs/S10-security.md)；
安全架构、实现取舍和内部检查流程见 [F04 安全设计](../../features/common/F04-security-interfaces-and-encryption.md)。
配置的通用规则见 [Config 配置指南](config.md)。

阅读导航：

- **快速开始**：[部署选择](#1-部署时选择哪些安全配置)、[请求流程](#2-一次请求如何经过安全检查)、[本地演练与状态生命周期](#3-本地快速开始)。
- **身份与权限**：[认证](#4-选择一种认证模式)、[参数传递](#5-安全参数填在哪里)、[授权隔离](#6-授权和隔离)、[委托](#7-delegation让-agent-有限期代用户工作)。
- **数据保护**：[KV 加密](#9-kv-静态加密)、[全后端加密](#10-全后端静态加密)、[审计](#11-审计与日志)、[隐私与用户访问控制](#13-隐私分级脱敏与用户访问控制)、[投毒检测](#14-记忆投毒检测护栏)。
- **接入**：[资源保护与传输](#8-入口资源保护与传输)、[MCP 与生命周期](#12-mcp-与服务生命周期)。
- **排障**：[错误](#15-错误与排障)、[维护检查](#16-配置检查与维护)。

## 1. 部署时选择哪些安全配置

使用已有服务时，向管理员取得服务地址、本人凭据和允许访问的 Scope。自行部署时，
按下表启用相应配置。认证、授权、隐私保护、投毒检测、加密与审计分别解决不同问题，不会因为其中一项
启用就自动开启其他各项。

| 你要保护什么 | 配置与验收入口 |
|---|---|
| 确认调用者身份 | 第 4 节，选择一个 `authenticator`：DEV、API Key 或 Trusted |
| 限制用户能访问的数据 | 第 6 节，配置 `authorizer`，用 Alice/Bob 验证允许和拒绝 |
| 让 agent 有限期代操作 | 第 7 节，配置委托记录、凭据/session 绑定和到期时间 |
| 保护 KV 中的正文 | 第 9 节，配置 `encrypted` KV 端口和专用加密根密钥 |
| 保护 FS、ES 等其他落盘数据 | 第 10 节，启用统一开关，并落实索引等文件的部署侧加密 |
| 保存审计记录 | 第 11.1 节，将审计器指向文件型数据库 |
| 检查审计记录是否被改动 | 第 11.2 节，同时配置审计库、专用密钥和 `audit_integrity` |
| 通过 MCP 接入 | 第 12 节，选择传输方式，并为 MCP 进程提供匹配的配置和凭据 |
| 普通记忆脱敏、本人验证后查看原文 | 第 13 节，配置 `privacy`、独立私有 Store 和 `human_authenticator` |
| 阻断投毒内容持久化 | 第 14 节，配置 `memory_guard` 正则检测器，命中标记审计或拒绝落盘 |

随附脚本和配置统一在 [examples/security](../../../examples/security/README.md)。
它们使用内存数据面、回环临时端口和系统临时文件，不需要外部模型或数据库，
也不用把示例复制到仓库根目录。Linux 加密卷的部署另按第 10.5 节验收。

## 2. 一次请求如何经过安全检查

以 Alice 读取自己的记忆为例：服务先验证她的凭据，得到真实身份；再检查她是否
有权读取请求 Scope 内的数据；通过后才返回内容。只启用静态加密时，服务读取后解密，
正常 API 响应仍是可读正文；同时启用第 13 节隐私保护时，普通响应保持脱敏，
原文经专用用户访问控制入口返回。审计记录这些操作。

客户端提交的 Scope 表示“想访问哪里”，不会改变“谁在调用”。Bob 将 Scope 写成
Alice 的范围，并不能获得 Alice 的身份或权限。需要排查判权原理时，查阅
[F04 的授权说明](../../features/common/F04-security-interfaces-and-encryption.md#3-授权判定与真源)。

## 3. 本地快速开始

以下命令均从仓库根目录执行。先准备 Python >=3.11 的虚拟环境。Bash：

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev,security]"
export PYTHONPATH="$PWD:$PWD/jiuwen_memory_entry/core"
```

PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,security]"
$env:PYTHONPATH = "$($PWD.Path);$($PWD.Path)\jiuwen_memory_entry\core"
```

后文的 `python` 均指上述已安装依赖的环境。MCP 另需第 12 节的 extra。

### 3.1 HTTP 与 CLI

以下 DEV 服务仅供本机回环测试，固定身份是 `local/developer`，默认角色为 USER，
不需要 Key。Bash 启动服务：

```bash
scripts/run-server.sh examples/security/dev.yml --host 127.0.0.1 --port 8137
```

PowerShell 启动服务：

```powershell
python -m jiuwen_memory_entry.http_server examples/security/dev.yml --host 127.0.0.1 --port 8137
```

保持服务运行，另开终端，从仓库根目录发送一次请求。Bash：

```bash
curl -i -X POST http://127.0.0.1:8137/v1/add \
  -H 'Content-Type: application/json' \
  -d '{"content":"local demo","scope":{"org":"local","user":"developer"}}'
scripts/run-cli.sh --server http://127.0.0.1:8137 add \
  --content 'local CLI demo' --scope '{"org":"local","user":"developer"}'
```

PowerShell：

```powershell
$body = @{content='local demo'; scope=@{org='local'; user='developer'}} | ConvertTo-Json
Invoke-RestMethod -Uri 'http://127.0.0.1:8137/v1/add' -Method Post `
  -ContentType 'application/json' -Body $body
```

预期 HTTP 返回 200 和记忆列表。保存列表中一条记忆的 `id` 后，可用同一 Scope
调用 `POST /v1/get`，正文形状为 `{"unit_id":"实际 ID","scope":{"org":"local","user":"developer"}}`。
HTTP 返回的记忆正文在 `segments` 中，本例为 `segments[0].content`；不是顶层 `content`。

需要跨多次请求验证数据时，使用同一个持续运行的 HTTP 服务。CLI 省略 `--server`
会另起本地 Runtime，一条命令结束后不能依赖其内存数据。测试完成后在服务终端按 Ctrl+C。

### 3.2 Python SDK

```bash
python examples/security/quickstart.py
```

预期显示 `PASS SDK quickstart: write/read/search`。此例使用 DEV USER 和标准授权，
不需要模型或数据库。SDK 示例统一通过 `assemble_server_runtime` 装配，再调用
`runtime.authenticate(Credentials(...))` 取得请求上下文。普通 API 调用方式见第 5.3 节。

### 3.3 演练目录与密钥生命周期

需要落盘的审计和隐私演练先创建一个独立临时目录，每次新的演练重新执行本步骤。
Bash：

```bash
export JIUWEN_SECURITY_DEMO_DIR="$(mktemp -d "${TMPDIR:-/tmp}/jiuwen-security-demo-XXXXXX")"
```

PowerShell：

```powershell
$env:JIUWEN_SECURITY_DEMO_DIR = Join-Path ([IO.Path]::GetTempPath()) ("jiuwen-security-demo-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $env:JIUWEN_SECURITY_DEMO_DIR | Out-Null
```

认证 Root Key、审计密钥和隐私加密根密钥各自生成，不能互相复用。下文的随机密钥
生成命令用于全新演练；继续已有演练时，须恢复原目录及对应的原密钥，跳过重新生成。
新终端不会继承当前终端后来设置的环境变量；通过受保护渠道提供所需的相同值。
不要把密钥提交到 Git，也不要只保留 SQLite 文件而丢失加密密钥。

演练结束后先停止服务及其他占用数据库的进程，再在设置了该变量的终端执行以下
清理代码。它只接受系统临时目录下由上述命令创建的目录；需要复用状态时不要清理。

```python
import os
import shutil
import tempfile
from pathlib import Path

state = Path(os.environ["JIUWEN_SECURITY_DEMO_DIR"]).resolve()
temporary = Path(tempfile.gettempdir()).resolve()
if state.parent != temporary or not state.name.startswith("jiuwen-security-demo-"):
    raise ValueError("只允许清理本节创建的演练目录")
shutil.rmtree(state)
```

## 4. 选择一种认证模式

一个服务使用 `security.default.params.authenticator` 选中的一个认证器。
DEV、API Key 和 Trusted 是替换使用的方式；Root Key 和普通用户 Key 则同属 API Key 模式。

| 模式 | 用途 | 客户端提交什么 |
|---|---|---|
| 固定 DEV | 本机调试，所有请求使用同一个测试身份 | 不需要 Key；默认 USER |
| 映射 DEV | 本机模拟 Alice、Bob 等不同用户 | 服务端预设的 selector，例如 `demo-alice` |
| API Key | 客户端直接访问服务 | 管理员交付的普通用户 Key；本地运维测试可用 Root Key |
| Trusted | 通过认证网关接入 | 客户端向网关认证，网关向后端发专用 Key 和身份头 |

本文的 `demo-alice`、`demo-bob`、`demo-agent` 都是**公开的 DEV 测试 selector**，
不是随机签发的生产 Key。生产环境使用 API Key 或已完成主体注册集成的 Trusted 服务。

### 4.1 DEV 配置与模式切换

完整配置是 [dev.yml](../../../examples/security/dev.yml)；固定 USER 的核心配置为：

```yaml
memory_api:
  security:
    default: {target: standard, params: {authenticator: local_dev, authorizer: default}}
  authenticator:
    local_dev: {target: dev, params: {role: user}}
```

切换为 API Key 时，先停止旧服务，再按第 4.2.1 节准备 Root Key 并启动完整的
[api-key.yml](../../../examples/security/api-key.yml) 配置。

两份文件二选一，不叠加加载。多个服务配置文件按顶层覆盖，后一个文件的整个
`memory_api` 可能替换前一个文件的配置；新增具名认证器也不会自动切换已选中的引用。

验收方式：DEV 业务请求不带认证头返回 200；API Key 模式不带认证头或带错误 Key
返回 401，正确 Root Key 返回 200。`/healthz` 只检查存活，不能用来判定切换成功。
第 4.2.2 节的脚本会自动完成这组验证。

`--auth-mode dev` 只在没有显式 `security` 时补入 DEV，不覆盖已有 API Key 配置。
默认 `required` 不会替你生成安全配置；远程 CLI 也不能用 `--auth-mode dev` 改变服务端模式。

### 4.2 API Key 与两个环境变量

完整配置是 [api-key.yml](../../../examples/security/api-key.yml)。它选择 `api_key`
认证器，引用主体 KeyStore，并从 `${AGENT_MEMORY_ROOT_API_KEY}` 读取部署级 Root Key。
另有认证限流、并发预算和回环绑定配置，参数说明见第 8 节。

| 变量 | 谁使用 | 应填什么 |
|---|---|---|
| `AGENT_MEMORY_ROOT_API_KEY` | 服务端 YAML 引用 | 部署级 Root 凭据 |
| `AGENT_MEMORY_API_KEY` | CLI、stdio MCP 等客户端读取 | 本次调用实际使用的 Key |

**本地 Root 测试中，两个变量显式赋成同一个值。** 程序不自动同步，也没有从 Root
Key 派生客户端 Key 的步骤。Root Key 认证后为 `org=system,user=root,role=ROOT`。
普通用户使用独立随机签发的 Key，不能复用 Root Key。

固定 DEV 不验证这两个变量。默认 DEV 是 USER；只有显式配置 `role: root` 的固定
DEV 与 Root Key 在角色权限上对应，身份仍为 `local/developer`，认证过程也不同。
本地 Root 功能测试需要改 DEV 角色时，修改配置后重启；设置变量或请求 JSON 中的
`role` 都不会提升 DEV 身份。

#### 4.2.1 API Key 本地服务标准启动流程

停止占用 8137 端口的旧测试服务。先在服务终端准备本次本地 Root 测试的环境变量。
已有演练使用原值，新的演练才生成新值。Bash：

```bash
export AGENT_MEMORY_ROOT_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export AGENT_MEMORY_API_KEY="$AGENT_MEMORY_ROOT_API_KEY"
```

PowerShell：

```powershell
$env:AGENT_MEMORY_ROOT_API_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:AGENT_MEMORY_API_KEY = $env:AGENT_MEMORY_ROOT_API_KEY
```

然后启动 HTTP 服务。Bash：

```bash
scripts/run-server.sh examples/security/api-key.yml --host 127.0.0.1 --port 8137
```

PowerShell：

```powershell
python -m jiuwen_memory_entry.http_server examples/security/api-key.yml --host 127.0.0.1 --port 8137
```

保持服务运行，客户端请求见第 5.2 节。审计、MCP 和隐私章节引用本节时，先执行
环境变量准备，再按相应章节选用配置和入口；不需要额外启动这份 HTTP 服务。
这些 Root 命令仅供本地管理演练，普通客户端使用下一节签发的 USER Key。

#### 4.2.2 Root 管理签发与普通用户调用

普通用户不能用用户名、Scope 或环境变量自行生成有效 Key。“Root 签发”表示：
受信管理代码先验证 Root 凭据并检查 ROOT 角色，再在**实际处理请求的同一 Runtime、
同一 KeyStore** 中调用 `issue(Scope(...), Role.USER)`，将一次返回的明文 Key
通过受保护渠道交给用户。Key 是随机生成的，不由 Root Key 计算得到。

三套 Compose 部署使用 SQLite 持久化主体凭据。管理员以服务容器的默认 UID，
通过[容器内运维流程](../../../deploy/delivery/OPERATIONS.md)验证 ROOT 并签发、盘点或撤销。
凭据在重建容器后仍有效。普通调用方使用主体 Key 访问现有业务接口。

直接运行随附完整示例，不需要在两个终端之间复制随机密钥：

```bash
python examples/security/api_key.py
```

预期依次显示五行 `PASS`：DEV 无凭据成功；API Key 缺失/错误被拒、Root 成功；
Root 校验后签发独立 USER Key；该 Key 通过真实 HTTP 写入和读取 Alice 数据，访问
Root Scope 返回 403；最后关闭监听器。脚本自动选择回环临时端口，不与 8137 冲突。

[api_key.py](../../../examples/security/api_key.py) 把受信管理端与测试客户端放在一个进程中，
示例通过服务端 KeyStore 演示直接签发。Compose 部署通过容器内运维进程签发与撤销。凭据的内存与跨进程限制见第 6.2.4 节。

拿到管理员交付的普通用户 Key 后，客户端显式赋值：

```bash
export AGENT_MEMORY_API_KEY='<管理员交付的普通用户 Key>'
```

```powershell
$env:AGENT_MEMORY_API_KEY = '<管理员交付的普通用户 Key>'
```

替换上述占位符，不填 Root Key。主体签发只允许 USER/ADMIN，不能 `issue(..., Role.ROOT)`。
同一主体的活跃 Key 角色不能冲突。仅通过 Key 创建的主体，改角色前须先撤销全部旧 Key，
再由管理方重签。如果主体已通过第 4.3.1 节显式登记，撤销全部 Key 也不会清除登记角色，
不能通过重签 Key 改角色；当前公开初始化入口不支持动态改角色。

#### 4.2.3 撤销普通用户 Key

受信管理代码调用 `key_store.revoke(fingerprint(token))` 撤销主体 Key。完整验证：

```bash
python examples/security/key_revocation.py
```

预期显示 `PASS cached Key context revoked`：已认证的旧请求上下文也不能继续访问。
这是注销凭据，与第 6 节撤销一次资源分享不同。Root/网关共享 Key 的轮换由部署方
更换配置并重启相应认证器处理，不能套用普通主体 Key 的撤销流程。

### 4.3 Trusted 网关

Trusted 有两次认证：客户端先向网关证明身份；网关再向记忆后端发送网关专用 Key
和已经核实的身份头。客户端凭据与网关 Key 不相同，后者不交给普通客户端。

```text
客户端 → 客户端凭据 → 网关 → gateway_key + 身份头 → 记忆服务
```

#### 4.3.1 后端配置与公开主体初始化

完整配置见 [trusted.yml](../../../examples/security/trusted.yml)。服务选择 `target: trusted`，
再由受信启动代码登记主体；配置为：

```yaml
memory_api:
  security:
    default: {target: standard, params: {authenticator: gateway, authorizer: default}}
  authenticator:
    gateway:
      target: trusted
      params: {key_store: principals, gateway_key: "${AGENT_MEMORY_GATEWAY_KEY}"}
  key_store:
    principals: {target: memory}
  authorizer:
    default:
      target: standard
      params: {grant_store: default, delegation_store: default}
  grant_store:
    default: {target: memory}
  delegation_store:
    default: {target: memory}
```

配置负责选择认证器，主体名单由服务端受信初始化代码登记。创建 HttpServer 后、
开始接收网关请求前，通过公开 API 调用：

```python
from jiuwen_memory.api import Scope, register_trusted_principal

# service 是已按 trusted.yml 装配的 HttpServer；此处仍在受信启动流程中。
register_trusted_principal(
    service.authenticator, Scope(org="demo", user="alice"), role="user",
)
```

这个入口直接登记该服务实际使用的主体注册表，不签发普通用户 API Key，也不需要
临时切换 API Key 认证器。第三方认证器和 KeyStore 必须支持主体登记能力，否则调用会抛出
`UnsupportedCapabilityError`；不能在登记失败后继续开放网关监听。这个入口只能由受信部署代码
调用，不是客户端注册接口，也不替代管理调用者鉴权；普通用户无需执行它。完整可运行流程
见下一节的网关示例。

登记需指定非空组织，以及 user/agent 中的一种身份；space/session 留空。角色只允许
`user/admin`，不能登记 ROOT。同主体同角色重复调用无副作用，冲突角色会被拒绝。
它是启动初始化入口，不提供动态改角色或停用功能。显式主体登记与 API Key 独立，
撤销一把 Key 不等于删除这条 Trusted 登记；存储生命周期见第 6.2.4 节。

实际接入与网关厂商无关，先约定稳定的组织、主体类型和 ID 映射，再完成以下流程：

1. 部署人员在网关和后端配置同一把专用网关 Key。
2. 服务端启动代码预先登记允许接入的主体与角色。
3. 网关用自己的登录/SSO 等方式认证客户端，再向后端发送已确认的身份头。
4. 后端验证网关 Key，查询注册角色，再检查 Scope、Grant 等业务权限；
   未注册返回 401，身份有效但无权访问返回 403。

网关与后端部署人员设置相同的 `gateway_key`，并根据已确认身份新建这些请求头：

| Header | 网关填写的值 |
|---|---|
| `Authorization: Bearer` 或 `X-API-Key` | 网关共享 Key |
| `X-Org-Id` | 组织，例如 `demo` |
| `X-Principal-Type` | `user` 或 `agent` |
| `X-Principal-Id` | 已注册主体，例如 `alice` |

网关应清除客户端原来的 `Authorization`、`X-API-Key`、身份头和 `X-Role`，
再按已认证身份构造发往后端的请求。后端不采信客户端自述
角色；Key 不正确或主体未注册都返回 401。

#### 4.3.2 运行测试网关

```bash
python examples/security/gateway.py --self-test
```

预期显示两行 `PASS`：正确客户端凭据、缺凭据、伪造 Bob/Root 身份头、绕过网关
直连后端的结果为 **200/401/200/401**；另验证 Alice 经网关写 Bob Scope 返回 403。
`HttpServer.build` 执行标准业务授权，网关确认身份后仍须通过目标资源的权限检查。

[gateway.py](../../../examples/security/gateway.py) 加载同一份 `trusted.yml`，在服务开始
监听前调用公开初始化函数登记 Alice，再启动测试网关与后端。不导入内部认证实现，
也不使用替换安全视图的临时装配。上游客户端认证在此仅作本机模拟；真实网关可沿用
同样的后端初始化和身份头约定，替换自己的客户端认证方式。

需要手动发请求时，先设置客户端测试 Key，再启动持续监听：

```bash
export DEMO_CLIENT_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python examples/security/gateway.py
```

```powershell
$env:DEMO_CLIENT_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
python examples/security/gateway.py
```

此时网关监听 8139，后端监听 8137；先停止占用这些端口的测试服务。调用终端须使用
与启动终端相同的 `DEMO_CLIENT_KEY`；无需手工传钥的验收优先使用 `--self-test`。

```bash
curl -i -X POST http://127.0.0.1:8139/v1/add \
  -H "Authorization: Bearer ${DEMO_CLIENT_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"content":"gateway demo","scope":{"org":"demo","user":"alice"}}'
```

预期 200。附加 `X-Principal-Id: bob` 和 `X-Role: root` 后仍按 Alice 调用；缺失或
错误客户端 Key 返回 401。Ctrl+C 关闭两端监听器。脚本只代理单个接口，生产网关还
需要真实客户端认证、TLS 和后端网络隔离。默认不允许省略 `gateway_key`；明确使用
`allow_no_gateway_key=true` 的部署必须由受信反代、mTLS 或网络隔离承担边界。

## 5. 安全参数填在哪里

### 5.1 服务文件、内核配置、环境变量与请求正文

| 参数 | 谁设置 | 放在哪里 |
|---|---|---|
| 认证、授权、限流、加密与审计组件 | 部署人员 | 服务 YAML 的 `memory_api` 内 |
| Root Key、网关 Key、加密根密钥 | 部署人员 | 环境变量或私密文件，由配置引用；用途分别管理 |
| 本人的调用凭据 | 调用者 | HTTP Bearer；CLI/stdio MCP 的 `AGENT_MEMORY_API_KEY` |
| 要访问的数据范围 | 调用者 | `scope` 等业务参数，不是身份声明 |
| 请求上下文 `security=` | SDK 认证边界 | `runtime.authenticate(...)` 返回的对象；不序列化到请求 JSON |

HTTP、CLI 和 MCP 服务文件的外层可含 profile 等入口设置；内核组件配置放在
`memory_api` 内。SDK 的 `assemble_server_runtime(config=...)` 接收的是该字段的
**内层 mapping**。例如随附服务文件的 `memory_api.security`，在 SDK dict 中写作 `security`。

入口加载 YAML/JSON 时会展开 `${VAR}` 和 `${VAR:-默认值}`，CLI 的 `--config` 文件
也使用同一加载器。SDK 普通 dict 或 `yaml.safe_load` 不自动展开，须显式从环境取值
或使用已展开的配置。不要把字面字符串 `${...}` 当作实际密钥。

`target` 是组件实现名，`issuer`、`principals` 等是这份配置自己命名的实例；定义后
还要通过引用选中。修改当前完整配置后重启，避免用第二份外层文件意外覆盖原配置。

### 5.2 从 API Key 配置到一次请求

以下为本机 Root 运维测试。按第 4.2.1 节准备变量并启动服务。另开调用终端时，
通过受保护渠道设置与服务相同的测试凭据，不要另生成 Root Key；客户端使用
`AGENT_MEMORY_API_KEY`。Bash：

```bash
curl -i -X POST http://127.0.0.1:8137/v1/add \
  -H "Authorization: Bearer ${AGENT_MEMORY_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"content":"Root parameter demo","scope":{"org":"system","user":"root"}}'
scripts/run-cli.sh --server http://127.0.0.1:8137 add \
  --content 'Root CLI demo' --scope '{"org":"system","user":"root"}'
```

```powershell
$body = @{content='Root parameter demo'; scope=@{org='system'; user='root'}} | ConvertTo-Json
Invoke-RestMethod -Uri 'http://127.0.0.1:8137/v1/add' -Method Post `
  -Headers @{Authorization="Bearer $env:AGENT_MEMORY_API_KEY"} `
  -ContentType 'application/json' -Body $body
```

预期 200；删除认证头或换错误 Key 返回 401。测试普通用户隔离时使用各人的 USER
Key，不使用 Root 替代。HTTP 服务配置是位置参数；本地 CLI 配置才用 `--config`，
远程 CLI 不再加载本地服务配置。CLI 没有通用的 `--security` 或 `--api-key` 参数。

### 5.3 SDK 请求上下文

以下是已有 Runtime 后的核心调用，完整例子见 [quickstart.py](../../../examples/security/quickstart.py)：

```python
# runtime 是已经装配的服务 Runtime，token 是该服务认可的用户 Key。
security = runtime.authenticate(Credentials(api_key=token))
target = Scope(org="demo", user="alice")
unit = runtime.api.add("private demo", target, security=security)[0]
```

`security` 表示真实调用者，`target` 表示数据归属。HTTP/CLI/MCP 替客户端完成认证
和上下文构造，不接受业务 JSON 中的 `actor`、`role` 或 Python `security` 对象。

## 6. 授权和隔离

### 6.1 如何确认授权已启用

服务配置选择 `authorizer.default`，并引用本服务实际使用的 Grant/Delegation Store。
同一组织内，普通用户默认可以操作本人范围；访问其他用户数据需独立授权。非 ROOT
不能跨组织，ADMIN 的组织管理能力也不等于自动读取所有用户正文。

使用第 6.2 节 Alice/Bob 测试验证拒绝结果，比仅看到认证成功更能说明配置是否正确。
正文不展开内部判权顺序、上下文来源证明或共享对象管理；相关契约与设计见
[S10](../../specs/S10-security.md) 和 [F04](../../features/common/F04-security-interfaces-and-encryption.md)。

### 6.2 Grant：分享自己的资源访问权

Alice 希望 Bob 阅读自己的私有记忆，使用 Grant。Bob 始终用自己的凭据调用；给 Bob
签发 Key 只解决“Bob 是谁”，不等于已经开放 Alice 的资源。Grant 也可以授给 agent。

#### 6.2.1 谁能调用授权与撤销接口

| 操作 | 认证与权限要求 |
|---|---|
| `POST /v1/grant` | 实际授予方的 Key，并对 `grantor` 范围有 `share` 权限 |
| `POST /v1/revoke` | 调用者对保存记录中的真实授予范围有 `revoke_share` 权限 |
| Bob 读取分享内容 | Bob 自己的 Key，以及同时覆盖目标范围、Bob、`read` 和有效期的 Grant |

本人拥有的私有范围通常满足分享权限，不要求 Root。只获 `read` 的 Bob 不能据此
继续分享或撤销 Alice 的授权。请求体里的 `grantor` 是开放的**资源范围**，不是
身份声明；Bob 填 `grantor=alice` 不会变成 Alice。

#### 6.2.2 HTTP 完整验收

```bash
python examples/security/grant_http.py
```

脚本自动启动 [grant-dev.yml](../../../examples/security/grant-dev.yml) 隔离服务，写入
Alice 数据并保存记忆 ID、授权 ID，再用 Bob 对同一 ID 和 Scope 读取，验证
**403 → 200 → 403**。同时检查冒充授予方、只读分享下删除、Bob 撤销 Alice 授权都
返回 403；没有凭据返回 401；撤销不删除记忆，也不注销 Bob 的 Key。预期三行 `PASS`。

需要手动测试时，选择这份配置启动服务，不与 API Key 文件叠加。Bash：

```bash
scripts/run-server.sh examples/security/grant-dev.yml --host 127.0.0.1 --port 8137
```

PowerShell：

```powershell
python -m jiuwen_memory_entry.http_server examples/security/grant-dev.yml --host 127.0.0.1 --port 8137
```

然后在另一个终端执行 `python examples/security/grant_http.py --server http://127.0.0.1:8137`，
或自行发出以下请求。已有 API Key 服务时，将 Alice/Bob selector 换成各人真实的 Key。

```bash
curl -i -X POST http://127.0.0.1:8137/v1/grant \
  -H 'Authorization: Bearer demo-alice' -H 'Content-Type: application/json' \
  -d '{"grant":{"grantor":{"org":"demo","user":"alice"},"grantee":{"org":"demo","user":"bob"},"actions":["read"]}}'
```

返回 200，正文直接是带 `grant_id` 的 Grant 对象，没有 `ok` 包装。该分享覆盖 Alice
的 Scope，不是单条记忆。`actions` 只含 `read`，不自动包含写、删或再分享；可选
`expires_at` 使用带时区的未来 ISO-8601 时间，省略/null 表示不设到期时间。

撤销时由 Alice 发送保存的 Grant 对象，必须含真实 `grant_id`。PowerShell 可直接
保存并回传响应，不必手抄 ID：

```powershell
$headers = @{Authorization='Bearer demo-alice'}
$body = @{grant=@{
  grantor=@{org='demo'; user='alice'}
  grantee=@{org='demo'; user='bob'}
  actions=@('read')
}} | ConvertTo-Json -Depth 10
$created = Invoke-RestMethod -Uri 'http://127.0.0.1:8137/v1/grant' -Method Post `
  -Headers $headers -ContentType 'application/json' -Body $body
$revokeBody = @{grant=$created} | ConvertTo-Json -Depth 10
Invoke-RestMethod -Uri 'http://127.0.0.1:8137/v1/revoke' -Method Post `
  -Headers $headers -ContentType 'application/json' -Body $revokeBody
```

成功撤销返回 200 和 JSON `null`；缺 `grant_id` 返回 400。重复撤销成功不代表原来
一定存在该 ID。若 Bob 另有有效授权，撤销一条 Grant 不会清除其他授权。

远程 CLI 的 `--grant` 直接接收 Grant JSON，不在外面再包 `grant`：

```bash
AGENT_MEMORY_API_KEY=demo-alice scripts/run-cli.sh --server http://127.0.0.1:8137 grant \
  --grant '{"grantor":{"org":"demo","user":"alice"},"grantee":{"org":"demo","user":"bob"},"actions":["read"]}'
```

测试前不要保留给 Bob 的旧分享，也不要中途重启服务。Bob 第一次读取即成功时，
确认使用的是本例的新隔离服务；遇到连接失败则先检查服务和端口。

#### 6.2.3 SDK 分享与撤销

```bash
python examples/security/grant_sdk.py
```

预期 `PASS SDK Grant: denied/allowed/revoked`。示例显式配置认证器、标准授权器与
同源 Store；上下文统一由 `runtime.authenticate(...)` 获得，`grant` 的返回对象
可直接传给 `revoke`，不需要重新拼接参数。

#### 6.2.4 KeyStore、GrantStore 与 DelegationStore 存在哪里

| 存储对象 | 保存内容 | 当前默认与生命周期 |
|---|---|---|
| KeyStore | 主体身份、角色、Key 的验证材料与撤销状态 | 内置 `memory`（重启失效）与 `sqlite`（落盘 0600，重启有效；单写方）；单实例容器内按主体盘点、签发及按指纹撤销 |
| GrantStore | 授权 ID、资源范围、获权主体、动作、有效期与撤销状态 | 默认 `memory`；退出后记录丢失，可选择文件型 SQLite |
| DelegationStore | 委托、动作、期限、凭据/session 绑定与撤销状态 | 默认 `memory`；退出后记录丢失，可选择文件型 SQLite |

SQLite 的 `db_path: ":memory:"` 也不落盘。要保留分享和委托，先准备持久目录，再在
所选完整服务配置的 **`memory_api` 内**替换这些字段，保留原有认证等字段：

```yaml
authorizer:
  default:
    target: standard
    params: {grant_store: default, delegation_store: default}
grant_store:
  default: {target: sqlite, params: {db_path: ./state/grants.sqlite3}}
delegation_store:
  default: {target: sqlite, params: {db_path: ./state/delegations.sqlite3}}
```

路径相对服务工作目录，容器中使用持久卷，并配置目录权限、备份和静态保护。
持久化记忆不等于持久化分享；持久化 Grant/Delegation 也不等于持久化主体 Key。
部署方需要可靠的持久凭据时，应补充符合 KeyStore 契约的插件和受信管理入口。
不要靠重启代替正式撤销。

### 6.3 空间内容权限与治理权限

空间场景使用 `space_aware` 授权器和 `cloud` 引擎，完整配置见
[space.yml](../../../examples/security/space.yml)。两类空间角色分别设置：

| 角色类别 | 可选角色 | 作用 |
|---|---|---|
| 内容权限 | none / viewer / contributor / editor | 无权、只读、可贡献且仅改删本人作品、可改删空间内作品 |
| 治理权限 | none / manager / owner | 管理成员与策略；owner 还能删除空间，不自动获得正文读取权 |
| 组织角色 | USER / ADMIN / ROOT | 组织与系统管理，不等同于空间 manager |

```bash
python examples/security/space.py
```

预期 `PASS space: create/member/write/read`：组织管理员建空间，Alice 作为空间主人
添加 Bob，再验证内容访问。`cloud` 在此是本地引擎名，不需要远端云服务。

HTTP 添加只读成员时，正文示例为：

```json
{"org":"demo","space":"team","member":{"scope":{"user":"bob"},"content_role":"viewer","governance_role":"none"}}
```

调用者仍要有成员管理权限。Python SDK 的枚举字段使用 `SpaceContentRole` 与
`SpaceGovernanceRole`，HTTP JSON 则传对应字符串。

### 6.4 隔离验收

除了单条 `get`，也应使用 Bob 身份做检索和列表测试，确认不会返回未授权的 Alice
正文；授权后仅能执行获授动作；撤销后重新请求应恢复拒绝。始终记录测试 Key 对应
身份、目标 Scope、记忆 ID 和授权 ID，避免换错数据而得到误导结果。
查询隔离的内部契约见 [S10](../../specs/S10-security.md)，无需调整内部过滤器完成验收。

## 7. Delegation：让 agent 有限期代用户工作

Alice 让会议助手在接下来 30 分钟内代写会议结果。助手使用自己的身份、凭据和
session；服务检查 Alice 的委托是否仍有效，不需要把 Alice 的个人 Key 交给助手。

### 7.1 与 Grant 的区别

| 对比 | Grant | Delegation |
|---|---|---|
| 用途 | 让 Bob/agent 访问一部分资源 | 让 agent 在一次有限任务中代表用户工作 |
| 调用身份 | 获权者本人 | 仍为 agent，不变成用户 |
| 有效期 | 可以不设到期时间 | 必须有未来的有限到期时间 |
| 作者归属 | 不因分享把调用者变成资源主人 | 代写可归属委托人，同时记录实际 agent |
| 撤销入口 | `grant/revoke` 管理分享 ID | 受信服务端管理流程撤销委托 ID |

仅需让助手读共享资料时可以用 Grant；需要表达有限代理任务时用 Delegation。
两者独立撤销；已绑定委托失效的请求会拒绝，不回退尝试普通 Grant。

### 7.2 建立委托需要哪些信息

部署方确认用户同意与可授出范围后，为 agent 分配独立凭据/session，记录委托人、
agent、动作和到期时间，并绑定凭据指纹。允许动作仅为 `read/write/update/delete`，
不转交分享或管理能力；空间场景还需确认 Alice 当前有相应内容权并限制 `allowed_spaces`。

委托存储只在实际使用的 `authorizer.<name>.params.delegation_store` 中选择，
`security` 自动复用同一个实例；自定义实例名和 SQLite 后端同样适用，不回退查找
另一份 `default`。例如选择 `task_delegations` 时，在 `delegation_store.task_delegations`
定义后端：内存用 `target: memory`；需要持久化时改为 `target: sqlite` 并设置
`params.db_path` 为实际数据库文件路径。

升级旧配置时，删除 `security.<name>.params.delegation_store`，否则启动会提示配置错误。
启用委托绑定时，所选 Authorizer 必须提供唯一委托存储；没有或有多个不同存储都会
拒绝启动，不能靠 Security 再选一次来消除歧义。委托绑定和可信初始化记录仍放在
`security` 的 `delegation_bindings`、`delegations` 中。

目前没有公共 `/v1/delegate` 或 CLI/MCP 委托管理入口。普通调用者只提交自己的
凭据和业务参数，不在头部或 JSON 填 `delegation_id`、`acting_user` 来选择身份。

### 7.3 完整代写与撤销测试

```bash
python examples/security/delegation.py
```

[delegation.py](../../../examples/security/delegation.py) 是受信服务端测试装配，包含完整
配置，自动计算凭据指纹与 UTC 加 30 分钟的到期时间，不需手填日期或拼接空间示例。
不需要 Root Key，也不连接前面的 HTTP 服务。

预期四行 `PASS`：真实调用者仍是 `agent1/session1`；代写内容的作者归属 Alice，
同时记录 agent；管理代码撤销后，撤销前已认证的旧上下文也被拒绝；Alice 仍能读取
原内容。脚本只创建本进程的测试任务，正式任务需在实际服务的同一委托 Store 中管理。

## 8. 入口资源保护与传输

| 配置/限制 | 使用者要做什么 | 预期行为 |
|---|---|---|
| `token_bucket.capacity/refill_per_sec/max_tracked` | 按调用量设置令牌桶容量和补充速度 | 超限返回 429；换 Key 不能绕过按来源地址的限流 |
| `semaphore.max_concurrent` | 配置认证并发预算 | 仅覆盖认证阶段，不是整个业务请求并发上限 |
| `binding_policy: loopback` | DEV 绑定 `127.0.0.1` | DEV 不允许对外监听 |
| HTTP 正文上限与读取超时 | 限制单次上传，默认正文 4 MiB、读取 30 秒 | 超限返回 413，超时终止请求 |
| 入站 TLS | 由部署反向代理终止 TLS，并限制后端直连 | 对外传输凭据与正文时加密；HTTP listener 本身无原生 TLS 配置 |

代理后多个客户端可能共享来源地址，需据此规划限流；服务不依赖客户端伪造的
`X-Forwarded-For` 改变来源。Store/模型的出站 TLS 配置与服务入站 TLS 分别设置。
遇到 429 应调整调用速率或容量，不增加无限排队。详细资源保护设计见
[F04](../../features/common/F04-security-interfaces-and-encryption.md#8-资源保护与部署攻击面)。

## 9. KV 静态加密

KV 按键保存值，应用加密保护的是值中的正文，键与 Scope 仍可见。应用写入前加密、
读取后解密；只启用静态加密时，正常 API 返回明文是预期行为。启用第 13 节隐私保护后，
普通 API 返回脱敏正文，敏感片段经独立用户访问控制流程还原。算法为 AES-256-GCM，密文使用 ENC1 信封。
此应用加密不依赖 Linux 卷工具。

在当前完整配置的 `memory_api` 内选择加密 KV，片段为：

```yaml
kv_store:
  default:
    target: encrypted
    params:
      raw_kv_store: {target: memory}
      cryptography: default
cryptography:
  default: {target: local, params: {key_provider: default}}
key_provider:
  default:
    target: local
    params:
      key_env: AGENT_MEMORY_ENCRYPTION_ROOT_KEY
      key_file: ""
      create_key_file: false
      key_epoch: 1
```

这里把原始后端内联在 `raw_kv_store` 中，只暴露加密后的 `default` 端口。
不要另声明具名 `kv_store.raw`：StoreManager 会把每个具名 KV 都暴露为端口，
独立装饰器不会自动保护这个额外的原始端口，集成代码可能通过它写入明文。

根密钥使用独立的 32 字节材料。环境变量接受 64 字符 hex，也支持显式 `hex:` 前缀；
使用 Base64 时必须写成 `base64:<标准 Base64 编码>`。不带前缀的值按 hex 解析。仅配置
cryptography 组件不会加密端口；必须配置装饰器或第 10.2 节统一开关。

| 保护范围 | 不自动保护 |
|---|---|
| 经过 encrypted KV 端口的值 | KV key、Scope、全文/向量/图等索引、媒体文件、Markdown、审计库、模型出站数据 |

密钥错误、密文篡改、归属不匹配或混入明文都会读取失败；没有 `allow_plaintext`
旁路。迁移旧明文应停写、备份，再通过加密端口重写并验证，不能简单把明文字节复制
到加密后端。检索和模型调用仍可能处理明文，需另做权限、TLS 和部署保护。

保留并安全备份持久数据对应的根密钥。local provider 的 `rotate()` 只在内存中维护
新旧密钥代，不能作为生产跨重启轮换方案；生产轮换需要可持久管理多代材料的 provider。
算法、密文绑定和后端扩展契约见 [S10](../../specs/S10-security.md) 与
[S06](../../specs/S06-storage.md)。

## 10. 全后端静态加密

KV/FS 使用应用内容加密；ES 等需要查询明文的索引和其他持久文件使用部署侧磁盘、
卷或后端静态加密。统一开关要求相关持久位置有保护记录，不会把索引改成密态检索。

**仓库内置 Docker 加密部署只支持 Linux 宿主机，Docker daemon 与加密卷需在同一宿主。**
Windows、macOS 与 Docker Desktop 宿主目录挂载不适用这套启动器；Windows 可运行
应用加密示例，完整 ES 加密部署安排在第 10.5 节要求的 Linux 测试机。

### 10.1 ES（Elasticsearch）怎样加密

ES 需要接收明文来分词、建立索引和执行查询。仓库方案加密 **ES 数据目录所在的卷**，
不是将查询字段变成应用密文：

```text
记忆正文 → 应用 ENC1 加密 → KV 保存密文
检索内容 → ES 建立索引 → ES 数据文件 → Linux 加密卷 → 磁盘保存密文
```

Linux 方案使用 LUKS2/dm-crypt 加密卷，卷内为 ext4。解锁挂载后 ES 正常读写，关闭卷
后不能把镜像当普通 ES 文件系统读取。**正常 ES 查询仍返回正文，不表示静态加密失败**；
它不阻止有运行中 ES 访问权限的人查询。HTTPS 仅保护传输，填写 `at_rest` 仅记录部署
核查，都不会自动开启 ES 磁盘加密。

| 数据 | 保护方式 |
|---|---|
| KV 与 message_store 内容 | 应用 ENC1 加密 |
| memory/local FS 媒体内容 | 应用加密整个对象 |
| ES、Milvus、pgvector、graph/fusion 等持久索引 | 运维落实加密卷或后端静态加密，并核对实际位置 |
| 审计、控制 SQLite、Markdown、shadow、缓存和备份 | 核查各自实际落盘位置与保护范围；不从 KV 加密推定已覆盖 |

### 10.2 统一开关与本地 API 验收

完整配置见 [encryption.yml](../../../examples/security/encryption.yml)，核心全局字段为：

```yaml
globals:
  storage_encryption_enabled: true
  storage_encryption_cryptography: default
```

配置还需定义 `cryptography.default` 和对应 key_provider。本地验收：

```bash
python examples/security/encryption.py
```

预期依次出现三行结果：

```text
PASS encrypted API: write/read/search as DEV USER
PASS encrypted KV: ENC1 ciphertext differs from plaintext
PASS encrypted integrity: tampered ciphertext rejected; original restored
```

第一行确认 API 写入、读取和检索仍可用；第二行检查同一条 API 记忆在底层 KV 中
以 ENC1 密文保存，与解密后的值不同且不含原始正文；第三行确认修改密文末字节后，
API 读取因解密失败被拒绝，恢复原密文后又能读取。仅看到 API 读写成功不能证明加密生效，
必须等脚本全部通过并正常退出。CI 同时检查关闭统一开关时该验收会失败。

此例与其他 SDK 示例统一使用 `assemble_server_runtime`、标准授权和 DEV USER。
查看及篡改原始值只用于脚本内的临时内存验收，不是客户端业务接口；不要对真实数据做此操作。
临时根密钥只用于该内存示例，不用于重启读取原有持久数据。

生产根密钥可通过专用环境变量或私密文件提供；同一份持久数据始终保留对应密钥。
开关默认 false，只接受布尔值或字符串 true/false；改开关和 provider 后必须重启。

同一个原始 KV/FS 后端不能绑定两套不同加密 provider；否则无法确定用哪套密钥读写，
服务会拒绝启动。统一开关启用时，也不能对 KV/FS 设置 `new_instance=true` 来绕过
共享包装。使用默认共享实例并保持 provider 引用一致即可，不必自行重复加密。
关闭统一开关不会解密历史数据，也不会移除显式配置的 encrypted 装饰器。

### 10.3 持久化索引的部署声明

内置 Linux 启动器检查挂载后生成声明。连接已有远端 ES 等后端时，部署人员先核查
远端已经落实静态加密，再在当前完整配置的 `memory_api` 内记录，例如：

```yaml
fulltext_store:
  default:
    target: elasticsearch
    params:
      hosts: https://es.example.com:9200
      at_rest:
        method: backend
        reference: ops/change-123/encryption-verification
        bindings: {hosts: "https://es.example.com:9200"}
```

`method` 为 `volume`（已核查加密卷）或 `backend`（后端已开启静态加密）；`reference`
填写实际核查记录；`bindings` 对应真实地址或目录。示例域名和记录编号须替换。

每个持久端口分别核查，包括 L0/L1。内存与 `:memory:` 无落盘声明要求。使用可动态
提供配置的 ConfigSource 时，不能覆盖已核查的受保护连接，也不能热改地址；需要
搬迁数据库或目录时，先重新核查新位置，更新配置后重启。这样避免连接已换到未加密
位置，而服务仍沿用旧的保护声明。后端位置契约见 [S10](../../specs/S10-security.md)。

### 10.4 FS 配置与使用限制

统一开关会包装受管的 memory/local FS。只启用某个 FS 时，可在当前 `memory_api`
配置内显式选择：

```yaml
fs_store:
  default:
    target: encrypted
    params:
      inner: {target: local, params: {root: ./encrypted-assets}}
      cryptography: default
      max_plaintext_bytes: 67108864
      max_ciphertext_bytes: 0
```

默认明文上限 64 MiB，`max_ciphertext_bytes: 0` 表示明文限额加 4 KiB，不是无限。
目前整体缓冲一个对象，测试大文件时需考虑内存占用；读取流使用后关闭。
路径和 Scope 仍可见。MemoryAPI 尚未提供资产上传/下载产品流程，存储集成者从
`manager.fs(name)` 使用端口；接口与稳定对象标识要求见 [S06](../../specs/S06-storage.md)。

### 10.5 在 Linux 测试机部署与验收

以下命令在**仓库根目录、Linux 宿主机终端**执行，不在容器内执行。
先准备 Python >=3.11、PyYAML、同宿主 Docker Compose，以及 `cryptsetup`、
`findmnt`、`lsblk`、`mkfs.ext4`、`blkid`、`tune2fs`。运维需提供两份独立的私密文件，
权限为 600：`/secure/volume.key` 用来解锁磁盘卷；`/secure/application.key` 存放
64 字符 hex 应用根密钥，用于 KV/FS ENC1。它们不能互相替代，也不等于认证 Key。

**步骤一：准备新测试卷。** 下面以全新 20 GiB 测试镜像为例；路径必须不存在。
卷内文件系统必须为 ext4，且 journal 必须位于同一加密文件系统内部；缺少 journal、
使用外置 journal 或无法核验时，检查会拒绝通过。
若已经有符合要求的挂载，可跳过 init/open，直接 check。init 失败留下的同名镜像
应先由运维排查，不能对已有镜像或数据目录重新格式化。

```bash
sudo python -m deploy.encryption.volume init \
  --image /srv/agent-memory.luks --key-file /secure/volume.key --size-gib 20
sudo python -m deploy.encryption.volume open \
  --image /srv/agent-memory.luks --key-file /secure/volume.key \
  --mountpoint /srv/agent-memory-encrypted
sudo python -m deploy.encryption.volume check /srv/agent-memory-encrypted
```

**步骤二：配置并启动。** 以 `online` profile 为例，将
`deploy/docker/online/.env.example` 复制为同目录 `.env`，按该 profile 的部署说明
填写模型等原有参数，再添加：

```dotenv
STORAGE_ENCRYPTION_ENABLED=true
STORAGE_ENCRYPTION_ROOT=/srv/agent-memory-encrypted
STORAGE_ENCRYPTION_APPLICATION_KEY_FILE=/secure/application.key
```

这三个变量由部署启动器读取，不是 HTTP 参数。启动器会生成应用所需的
`globals.storage_encryption_enabled`、provider 和后端保护声明；只修改 `.env`
再直接运行原 `docker compose up` 不会给旧 named volumes 加密。

```bash
# 准备后端镜像，检查器需要读取镜像中实际运行用户的 UID。
docker compose --project-directory deploy/docker/online \
  -f deploy/docker/online/docker-compose.yml pull
sudo python -m deploy.encryption.compose --profile online --action check
# 仅首次、确认是全新数据布局时使用 --fresh-data；不执行旧数据迁移。
sudo python -m deploy.encryption.compose --profile online --action up --fresh-data
sudo python -m deploy.encryption.compose --profile online --action ps
```

`check` 会准备目录、配置与应用密钥文件，不是纯只读命令。它检查 ES 等实际使用的
子目录和 Compose 挂载，而不只是根路径是否加密。后续启动去掉 `--fresh-data`；
换用 `local` 或 `postgres` 时，同步替换 profile、目录和该 profile 的原有参数。

**步骤三：验收并关闭。** 正常写入、检索应可读；停止服务、重新打开同一卷并重启后，
原有数据仍应可读。把加密根目录换成普通目录时，部署检查应拒绝启动。ES 正常查询
返回明文不能用于判断磁盘是否加密；部署人员还应核对实际 ES 挂载，并验证关闭卷后
镜像不能按普通文件系统读取。不要在运行中的数据库目录上删除或改写文件做测试。

```bash
sudo python -m deploy.encryption.compose --profile online --action down
sudo python -m deploy.encryption.volume close --mountpoint /srv/agent-memory-encrypted
```

已有 named-volume/KV/FS 数据应先停写、备份，再离线迁移，不能用 `--fresh-data`
掩盖旧数据尚未迁移。索引文件迁入加密卷；KV/FS 明文则必须从 raw 端口读取、经
encrypted 端口写入，不能只复制明文字节。备份、导出、swap、快照和密钥备份也需
各自保护。运行期间应用不持续监控管理员是否替换了挂载。

配置声明与本地 API 验证不能替代真实 LUKS+Docker 部署验收。生产部署还需核查实际
挂载、迁移、恢复和密钥轮换路径。

## 11. 审计与日志

### 11.1 普通审计

普通审计用于追踪调用者、动作、目标和允许/拒绝结果。默认 SQLite `:memory:`
不保存到磁盘；需要留存时在 `memory_api` 内配置文件型审计器：

```yaml
audit:
  default: {target: sqlite, params: {db_path: ./state/audit.sqlite3}}
```

部署人员准备目录、访问权限、保留期、备份和静态加密。普通审计不自动提供防篡改
证明；日志脱敏也不能保证任意自定义字符串中都没有秘密。问题报告不附 Key、根密钥、
密码验证材料或完整用户正文。

### 11.2 审计完整性

完整性审计为记录增加链式校验，帮助识别内容或链接被改动。完整服务配置见
[audit.yml](../../../examples/security/audit.yml)：它同时选择 API Key 认证、标准授权、
文件型 SQLite、独立的审计 key_provider、`audit_integrity: chained_hmac` 和验证预算。
审计密钥与认证 Key、内容加密根密钥分别使用独立材料。

先运行无需手工配置路径的完整测试：

```bash
python examples/security/audit.py
```

预期两行 `PASS`：HTTP 和 CLI 均成功调用真实服务并读到 `status=clean`；没有配置
外部锚点时 `anchor.checked=false`。数据库放在系统临时目录，测试结束后清理。

需要本地 CLI 单独验证时，先按第 3.3 节创建演练目录，执行第 4.2.1 节的环境变量
准备，再增加以下审计变量；无需启动 HTTP 服务。新演练使用新库，继续已有演练时
保留原审计密钥与路径。Bash：

```bash
export AGENT_MEMORY_AUDIT_ROOT_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export AGENT_MEMORY_AUDIT_DB="$JIUWEN_SECURITY_DEMO_DIR/audit.sqlite3"
scripts/run-cli.sh --config examples/security/audit.yml verify_audit \
  --after_sequence 0 --page_size 1000 --max_samples 20 --anchor_policy if_configured
```

PowerShell：

```powershell
$env:AGENT_MEMORY_AUDIT_ROOT_KEY = python -c "import secrets; print(secrets.token_hex(32))"
$env:AGENT_MEMORY_AUDIT_DB = Join-Path $env:JIUWEN_SECURITY_DEMO_DIR 'audit.sqlite3'
python -m jiuwen_memory_entry.cli --config examples/security/audit.yml verify_audit `
  --after_sequence 0 --page_size 1000 --max_samples 20 --anchor_policy if_configured
```

**CLI 参数使用下划线**，不是 `--after-sequence` 等连字符写法。HTTP 使用
`POST /v1/verify_audit`，凭据在 Bearer 中，正文为：

```json
{"after_sequence":0,"page_size":1000,"max_samples":20,"anchor_policy":"if_configured"}
```

验证要求受信 ROOT，普通 ADMIN 不够。SDK 使用已从实际 Runtime 认证得到的
`security`，对 `api.verify_audit` 传相同四个关键字参数。返回 200 不等于完整性通过，
必须读取结果：

| 字段/状态 | 应如何判断 |
|---|---|
| `clean` | 本次检查范围内一致，不等于防回滚已完成 |
| `tampered` | 内容或链接不一致，应保存证据并排查 |
| `incomplete` | 缺记录、证据、历史密钥代或未验证到快照链头 |
| `rollback_suspected` | 与可信外部锚点冲突 |
| `unsupported` | 未配置完整性 provider，不能当作通过 |
| `high_water_mark` | 本次连续成功验证到的序号 |
| `truncated` | 错误样本超限，不是已扫描全链的标记 |

外部锚点目前没有内置 WORM/KMS/云产品或自动发布作业。`if_configured` 无锚点时
不做外部核对，`skip` 跳过核对，`required` 无锚点会报配置错误。没有外部锚点时，
本地链不能独立识别“合法历史前缀和链头一起回滚”，也不替代审计库的静态加密。

审计故障时不要直接删除旧库重试；先备份记录，并核对业务操作是否已产生结果，
避免盲目重复写入。旧无签名库没有自动补签迁移流程。故障恢复、轮换与并发追加的
实现说明统一见 [F04](../../features/common/F04-security-interfaces-and-encryption.md#7-审计与完整性边界)。

## 12. MCP 与服务生命周期

先安装 MCP 依赖：

```bash
python -m pip install -e ".[mcp,security]"
python examples/security/mcp_stdio.py
```

预期两行 `PASS`：真实 stdio 会话用 Root 成功调用 `memory_add`；因为 api-key.yml
没有完整性 provider，`memory_verify_audit` 返回 `unsupported`。此脚本自动为 MCP
子进程设置相同 Root/客户端 Key，不向模型输出密钥。

**本例 API Key 配置在 required 模式使用全新内置 memory KeyStore 时，只有 Root Key 可用于引导。**
另一个进程签发的普通 Key 不会出现在新 MCP 进程里，见第 6.2.4 节。普通用户部署
必须先完成同进程凭据初始化或持久 KeyStore 集成，不能长期分发 Root Key 代替。

stdio 手动启动前，执行第 4.2.1 节的环境变量准备，不启动 HTTP 服务。
仍使用同一份 api-key.yml：

```bash
JIUWEN_MEMORY_MCP_AUTH_MODE=required scripts/run-mcp.sh examples/security/api-key.yml
```

服务使用标准输入输出等待 MCP 客户端消息，适合由 MCP 客户端启动和管理。PowerShell：

```powershell
$env:JIUWEN_MEMORY_MCP_AUTH_MODE = 'required'
python -m jiuwen_memory_entry.mcp_server examples/security/api-key.yml
```

仅本机 DEV 测试可用 `JIUWEN_MEMORY_MCP_AUTH_MODE=dev scripts/run-mcp.sh`，默认身份为 USER。
Streamable HTTP 方式：

```bash
MCP_TRANSPORT=http MCP_HOST=127.0.0.1 MCP_PORT=8138 \
  JIUWEN_MEMORY_MCP_AUTH_MODE=required scripts/run-mcp.sh examples/security/api-key.yml
```

HTTP 客户端逐请求发送自己的 Bearer，不回退到服务进程的客户端环境变量。stdio 则
读取 `AGENT_MEMORY_API_KEY`。MCP 工具参数不需要也不接受客户端自述 actor/role。

自己装配 SDK Runtime 时，在 `finally` 中调用 `runtime.close(wait=True)`；服务入口
由宿主停止接收并等待任务结束。后台任务仍受权限、委托到期和撤销约束；重启不是
延长授权的办法。`wait=False` 也不保证立即返回，不要在工作尚未结束时关闭其存储。
内部关闭顺序与共享资源规则见 [F04](../../features/common/F04-security-interfaces-and-encryption.md#41-dreaming-与生命周期)。

## 13. 隐私分级、脱敏与用户访问控制

面向用户访问敏感记忆的能力称为用户访问控制；面向 Agent 获取、处理和使用敏感记忆
的能力称为使用控制。本节介绍用户访问控制，Agent 的普通调用仍使用脱敏内容。

隐私保护控制普通记忆中保留什么内容，以及谁可以查看受保护片段。它与第 9、10 节
的静态加密分别配置：普通 add/get/list/search/update 仍走原接口，按写入策略返回
脱敏正文；有读取权限的人完成本次 Passkey 验证后，通过专用入口查看完整句子。

| 默认等级 | 用途 | `write` | `reveal` |
|---|---|---|---|
| S1 | 公开信息 | `allow` | `true` |
| S2 | 个人隐私，例如手机号、身份证号 | `redact` | `true` |
| S3 | 凭据，例如 API Key、口令、私钥 | `redact` | `true` |

`allow` 是直接写入豁免，内容可以进入普通索引和响应。`redact` 把敏感片段替换为
`[JW-PRIVATE:随机标识]`，片段独立加密保存；普通召回使用脱敏版本。`reveal=true`
表示允许经人的验证和资源授权后还原，并不免除认证；设为 false 时，相应片段在人的
查看结果中也保留占位符。未配置人机认证器时仍可脱敏写入和检索，不能通过人类查看入口取得原文。

可信规约、分类、抽取、摘要及去重可以使用本次输入原文；最终 MemoryUnit 在生成
持久化索引前保护，原始消息落盘也使用保护副本。此能力不隔离处理插件、LLM、
Embedder 及其外部服务对本次原文的访问。当前支持内联 TEXT/CODE；旧明文语料需先
受控迁移，URI 和原模态资产暂不支持。

同时启用 `globals.write_document: true` 和 `globals.privacy_enabled: true` 时，使用
local Markdown 和 SQLite shadow。个人与团队文本的新增、批量新增、文本摄入及受控
编辑按分级规则落盘。更新和 Dreaming 改写已受保护的块时仍执行脱敏，普通读取和
召回返回已提交的脱敏内容。需要原文时使用本节的用户访问控制。

文档模式还保护视频转写、字幕及摘要文字、经验条目、技能文件、Dreaming 长期摘要和用户画像。
原始媒体文件不会被改写。启用 `watch_document` 后，外部编辑 USER.md、MEMORY.md、
日记和已有的经验条目时，监听器在更新索引前重新脱敏。外部保存与同步之间存在明文窗口。
需要在首次落盘前保护内容时，请使用 `add` 或 `edit_md_file`。

首次受控新增、覆盖或编辑既有普通文本文件时，
服务在文件块与索引中的记忆能唯一匹配的情况下转换该文件。遇到冲突时保留旧文档，
需先核对索引和文件。删除和空间删除会清理已删除记忆的私有引用。

#### Agent 授权读取

普通 `get`、`search`、`read_md_file` 不自动还原。可信 Python 宿主装配
`assemble_server_runtime(agent_read_policy=...)` 后，可用 `read_agent_original` 读取
当前记忆正文，用 `read_agent_summary` 读取个人摘要，用 `read_agent_skill` 读取已发布技能。
读取技能和摘要前，调用 `get_agent_artifact(context, kind, name, security=security)`
取得脱敏内容和当前文件修订。`kind` 对应 `skill` 或 `summary`。用于登录或模型认证的
专用片段在派生摘要中同样保持隐藏。
回调应根据认证主体及实际目标范围查询授权，默认返回空集合。不得把回调或解密接口注册成
模型工具。每次读取均需传入当前版本、认证上下文及授权等级，调用方不得记录返回原文。

```python
unit = runtime.api.get(unit_id, scope, security=security)
text = runtime.api.read_agent_original(
    unit.id, unit.scope,
    revision=unit.system_metadata["privacy_revision"],
    levels=frozenset({"S2"}), security=security,
)
```

仅授权 S2 时，密码等 S3 片段仍为占位符。只需登录或推理鉴权时，可保持原文读取关闭。
可信宿主按目标绑定凭据，经用户当次确认后，通过 `use_credential` 的一次性票据在
执行时使用。此入口不返回明文，不将凭据放入模型消息。WorkSwarm 的配置方法见
[memoryVault 设置](../../../jiuwen_memory_adapter/jiuwenswarm/README.md#swarm-workcode-敏感记忆管控)。

### 13.1 选择配置与后端

完整本地服务配置见 [privacy.yml](../../../examples/security/privacy.yml)。它包含正常
认证、标准授权、隐私保护及 Passkey，固定 DEV USER 为 `local/developer`，无需模型
或外部数据库。业务记忆采用内存后端，重启后消失；私有片段和 Passkey 状态使用独立
SQLite 文件。需要业务持久化时另配业务 KV，并一起规划数据、密钥和状态库的备份。

已有服务使用 [privacy-human-view.yml](../../../examples/privacy-human-view.yml) 作为
配置参考，将相关组件合入现有 `memory_api`，保留原认证和授权。不要直接将两个
服务文件依次传给启动器：第 4.1 节所述顶层覆盖可能替换整个 `memory_api`。

| 配置位置 | 要填写的内容 |
|---|---|
| `globals.privacy_enabled` | true 启用；false 停止新保护和用户访问控制，保留既有占位符；不自动解密旧数据 |
| `privacy.default` | 选择 `target: regex`，只允许一个共享 default；禁止 `new_instance=true` |
| `privacy.default.params.privacy_store` | 私有 Store 引用，示例为 `private` |
| `privacy_store.private` | `target: encrypted`，指定密码学依赖及内联 `raw_privacy_store` |
| `raw_privacy_store.target` | 推荐 `kv`；其 `params.kv_store` 是独立内联 KV 实例 |
| `raw_privacy_store.params.max_state_bytes` | 默认 67108864，即每个完整 Scope 的私有编码状态上限 64 MiB；不得超过内联 KV 声明的单值物理上限（MySQL/MariaDB 的 `MEDIUMBLOB` 为 16,777,215 字节），否则装配期拒绝 |
| `cryptography.privacy` / `key_provider.privacy` | 指定独立加密根密钥，示例读取 `JIUWEN_PRIVACY_MASTER_KEY` |
| `human_authenticator.default` | 选择 `target: passkey`；省略整个配置段则只提供脱敏能力 |

未填写总开关且没有 privacy 段时关闭能力；显式配置 privacy.default 时默认启用。
总开关 true 却缺少 privacy.default 会拒绝启动。配置、规则、密钥引用及人机认证设置
在装配时生效，修改后重建 Runtime，不通过 admin_set 或 ConfigSource 热切换。

私有存储链路是 `EncryptedPrivacyStore → KVPrivacyStore → 独立 KVStore`。切换后端
只需调整内联 KV 的 target 与连接参数：

| `kv_store` 定义 | 后端 |
|---|---|
| `{target: memory}` | 进程内，不跨重启保存 |
| `{target: sqlite, params: {db_path: ./state/private.sqlite}}` | SQLite 文件 |
| `{target: redis, params: {url: 'redis://localhost:6379/1'}}` | Redis，另安装相应 deploy 依赖 |
| `{target: postgres, params: {dsn: '${JIUWEN_PRIVACY_POSTGRES_DSN}', table: privacy_state}}` | PostgreSQL，连接凭据由环境变量注入，显式选择独立表 |
| `{target: mysql, params: {dsn: '${JIUWEN_PRIVACY_MYSQL_DSN}'}}` | MySQL 8.4，`max_state_bytes` 须不超过 `MEDIUMBLOB` 的 16,777,215 字节 |
| `{target: mariadb, params: {dsn: '${JIUWEN_PRIVACY_MARIADB_DSN}'}}` | MariaDB 10.11 / 11.8，同上限要求 |

私有 KV 使用独立文件、Redis DB 或 PostgreSQL / MySQL / MariaDB 的独立库表，避免与业务端口共用位置。
其递归依赖都必须内联，不能引用普通具名 KV 端口。后端须支持原子条件写，
第三方后端缺能力时拒绝装配；MySQL / MariaDB 需安装 `.[deploy]` 或 `PyMySQL[rsa]>=1.2.4`。
切换不迁移历史数据，不能把旧
专用 SQLite 表直接当作新 KV 格式。旧 `vault_path/cryptography` 配置兼容，详见
[S08 隐私配置](../../specs/S08-config.md#隐私配置)。片段及关联清单主体加密，定位元数据、
Passkey 状态、审计和备份仍须各自落实访问与静态加密保护。

### 13.2 等级、检测规则与人机认证参数

以下字段位于 `privacy.default.params`：

| 字段 | 默认值与使用方法 |
|---|---|
| `levels` | 缺省为 S1/S2/S3；显式列表替换默认等级，name 和非负整数 rank 必须各自唯一 |
| `rules` | 缺省使用内置目录；显式列表替换目录，只有 `use_builtin_rules: true` 才叠加 |
| `category_levels` | 默认 `pii.*: S2`、`credential.*: S3`；精确类别优先，再取最长前缀 |
| `rule_overrides` | 按内置规则名覆盖 enabled 或 validator；未知名称和字段报错 |
| `staging_ttl` / `staging_limit` | 默认 300 秒 / 10000 项，限制落盘前敏感片段暂存 |
| `regex_timeout` | 默认 2.0 秒，范围 (0, 30]；单次文本和元数据保护的总匹配预算，超时拒绝 |
| `llm_enabled` / `llm` | 默认 false / 无；LLM 分类仍为 TODO，开启会拒绝装配，引用不调用 |

每个等级可配置 `name`、`label`、`description`、`rank`、`write` 和 `reveal`。未命中
使用最低 rank，重叠命中取最高 rank；自定义等级未填写 write/reveal 时分别为
redact/true。等级字段 `sync_mode`（full/none/index_only）、`retention_mode`
（keep/purge_after_ttl）、`retention_seconds` 和 `share_mode`
（shareable/internal_only/no_share）仅保留配置，暂不执行上云、自动硬删或分享管控。
更改等级名时同步更改规则引用与 category_levels。

例如，保留三级写入策略并关闭凭据还原，在 `privacy.default.params` 中填写完整等级
列表；不要只写 S3，否则会替换整个默认列表：

```yaml
levels:
  - {name: S1, label: 公开, rank: 1, write: allow, reveal: true}
  - {name: S2, label: 个人隐私, rank: 2, write: redact, reveal: true}
  - {name: S3, label: 凭据, rank: 3, write: redact, reveal: false}
```

例如，在完整配置的 `privacy.default.params` 中增加以下配置，保留默认目录，同时
保护自定义口令字段的值和内部关键词，并开启默认关闭的 IPv4 规则：

```yaml
use_builtin_rules: true
rule_overrides:
  ip_v4: {enabled: true}
rules:
  - name: custom.internal_secret
    category: credential.internal
    level: S3
    pattern: '内部口令\s*[:=]\s*(?P<secret>\S+)'
    group: secret
  - name: custom.project_term
    category: pii.internal
    level: S2
    keywords: [未公开代号]
```

自定义项支持 name/category/enabled/validator、level 或 level_id、keywords、pattern
或 patterns，以及 group。keywords 是大小写不敏感的字面子串；patterns 是大小写不
敏感的多行正则列表；单项 pattern 不自动启用忽略大小写和多行匹配，可在正则中使用
`(?i)`、`(?m)`；patterns 自动启用这两项。group 决定保护完整命中还是捕获组。
pattern 与非空 patterns 互斥，level 与 level_id 同时填写须相同。validator 只能选择
luhn、id_card_cn 或 null，不从配置加载代码。
keywords 只保护所列的字面内容；要保护标签后面的值，使用上例的 pattern/group。

内置目录覆盖个人证件、手机号、邮箱、银行卡及常见凭据；银行卡采用 Luhn 校验，
身份证默认按形态保护。姓名、地址、IP 和宽泛微信密钥规则默认关闭，按业务数据验收
误报后再开启。配置不能保证覆盖全部语义隐私。`injection.prompt` 默认只生成分类
依据，显式映射等级后才参与保护；它不隔离可信处理阶段的提示注入。

人机认证配置位于 `human_authenticator.default.params`：

| 字段 | 默认值与要求 |
|---|---|
| `rp_id` | 必填，与 origin 主机名一致，不含端口；本地示例为 localhost |
| `origin` | 必填，精确固定 origin；只允许 HTTPS，`http://localhost[:port]` 是本地例外 |
| `credential_path` | 必填，独立保存公钥、计数器、已使用邀请和挑战状态 |
| `challenge_ttl` | 默认 120 秒，范围 10～300 秒；挑战一次使用 |
| `enrollment_invites` | 默认空列表；每项为高熵一次性登记码的 SHA-256 小写 hex digest 和固定 USER actor |

邀请绑定的 actor 必须有 user、无 agent，并拥有目标记忆的正常读取权限。登记码至少
32 字符，经独立可信渠道交给本人，配置只保存摘要；普通 API Key 不能替代登记邀请。
`rate_limiter.human` 默认容量 10、补充 1/s，`workload_guard.human` 默认并发 4。
这些是独立查看预算，代理汇聚后的来源地址会共享相应额度。

### 13.3 启动本地演练服务

先完成第 3 节依赖安装，并按第 3.3 节创建本次独立演练目录。以下命令只用于全新
测试库：将状态路径放在该目录内，再准备独立 32 字节根密钥和登记码。继续已有演练时
恢复原状态路径、根密钥和邀请配置，跳过生成步骤；已使用的邀请不能再次登记。
Bash：

```bash
export JIUWEN_PRIVACY_STATE_DIR="$JIUWEN_SECURITY_DEMO_DIR/privacy"
mkdir -p "$JIUWEN_PRIVACY_STATE_DIR"
export JIUWEN_PRIVACY_MASTER_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export JIUWEN_PRIVACY_ENROLLMENT_CODE="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export JIUWEN_PRIVACY_INVITE_SHA256="$(python -c 'import hashlib, os; print(hashlib.sha256(os.environ["JIUWEN_PRIVACY_ENROLLMENT_CODE"].encode()).hexdigest())')"
printf '本次登记码：%s\n' "$JIUWEN_PRIVACY_ENROLLMENT_CODE"
scripts/run-server.sh examples/security/privacy.yml --host 127.0.0.1 --port 8137
```

PowerShell：

```powershell
$env:JIUWEN_PRIVACY_STATE_DIR = Join-Path $env:JIUWEN_SECURITY_DEMO_DIR 'privacy'
New-Item -ItemType Directory -Path $env:JIUWEN_PRIVACY_STATE_DIR | Out-Null
$env:JIUWEN_PRIVACY_MASTER_KEY = python -c "import secrets; print(secrets.token_hex(32))"
$env:JIUWEN_PRIVACY_ENROLLMENT_CODE = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:JIUWEN_PRIVACY_INVITE_SHA256 = python -c "import hashlib, os; print(hashlib.sha256(os.environ['JIUWEN_PRIVACY_ENROLLMENT_CODE'].encode()).hexdigest())"
Write-Output ("本次登记码：" + $env:JIUWEN_PRIVACY_ENROLLMENT_CODE)
python -m jiuwen_memory_entry.http_server examples/security/privacy.yml --host 127.0.0.1 --port 8137
```

保持同一服务运行。完整配置要求显式提供 `JIUWEN_PRIVACY_STATE_DIR`，不回退到固定
目录。根密钥与 API Key、审计密钥分开管理，不能生成新密钥后继续读旧片段库。
结束后按第 3.3 节停止服务并清理本次演练目录。
本地示例的主认证为固定 DEV USER，所以浏览器不需要填 Bearer；生产按第 4 节选择
API Key 或 Trusted，并由宿主认证接入，不能使用固定 DEV 身份对外服务。

### 13.4 写入脱敏记忆并查看原文

另开终端向同一服务写入虚构数据。Bash：

```bash
curl -i -X POST http://localhost:8137/v1/add \
  -H 'Content-Type: application/json' \
  -d '{"content":"联系我：13800138000，api_key=privacy-demo-value","scope":{"org":"local","user":"developer"}}'
```

PowerShell：

```powershell
$body = @{content='联系我：13800138000，api_key=privacy-demo-value'; scope=@{org='local'; user='developer'}} | ConvertTo-Json
$units = Invoke-RestMethod -Uri 'http://localhost:8137/v1/add' -Method Post `
  -ContentType 'application/json' -Body $body
$units[0]
```

预期返回记忆列表。正文 `segments[0].content` 中的手机号与凭据值变为占位符；保存
该条 `id`、完整 `scope` 和 `system_metadata.privacy_revision`。按第 3.1 节调用
`POST /v1/get`，或者调用 list/search，仍应取得脱敏内容。privacy_level、
privacy_revision、privacy_rule_ids 和 privacy_categories 由服务生成，不能在写入中自填。

然后在支持 WebAuthn 的浏览器中访问 **http://localhost:8137/security/privacy**：

1. 展开“首次登记 Passkey”。复制启动服务前终端显示的本次登记码，
   将它填入登记码框，点击“登记”，按浏览器
   提示使用设备解锁或安全密钥完成本人验证。登记成功后，该邀请不可再次使用。
2. 在 Scope 输入 `{"org":"local","user":"developer"}`，填入上一步返回的记忆 ID。
   privacy_revision 可选，建议使用原结果的实际值；服务端始终绑定实际查询版本。
3. 点击“验证并查看”，再次完成 Passkey 验证。预期页面显示完整句子
   `联系我：13800138000，api_key=privacy-demo-value`。点击“清除显示”或刷新页面后清除正文。
4. 再调用普通 get/search，结果仍为脱敏版本；人的一次验证不改变普通查询权限。

服务监听可以用 127.0.0.1，浏览器地址必须与配置一致地使用 localhost，不能把二者
混用。浏览器验证由用户设备完成，记忆服务所在 OS 不要求 Windows Hello 或交互桌面。
真实设备与浏览器组合仍需部署验收。

上述页面是最小真实查看终端。另一个 [静态交互示例](../../../examples/privacy-human-view/README.md)
使用虚构记忆和模拟验证，不连接服务，不能代替 Passkey。正式产品通常从已授权结果
自动携带 Scope、ID 和 revision，页面显示组织名和用户名；展示名称不生成认证身份。

### 13.5 API Key 完整配置与用户隔离验收

非 DEV 的完整配置见 [privacy-api-key.yml](../../../examples/security/privacy-api-key.yml)。
它同时配置 API Key 主认证、标准授权、隐私分级、加密私有 Store 和 Passkey，
不依赖与其他 YAML 合并。Alice 与 Bob 的邀请分别绑定 `demo/alice`、`demo/bob`。

| 环境变量 | 配置用途 |
|---|---|
| `AGENT_MEMORY_ROOT_API_KEY` | 受信管理初始化使用的 Root 凭据，按第 4.2.1 节准备 |
| `JIUWEN_PRIVACY_STATE_DIR` | 按第 3.3、13.3 节创建的独立状态目录 |
| `JIUWEN_PRIVACY_MASTER_KEY` | 该状态库对应的独立 32 字节根密钥 |
| `JIUWEN_PRIVACY_ALICE_INVITE_SHA256` | 管理方为 Alice 生成的独立登记码摘要 |
| `JIUWEN_PRIVACY_BOB_INVITE_SHA256` | 管理方为 Bob 生成的另一登记码摘要 |

每个登记码按第 13.3 节的方法生成随机值并计算 SHA-256，仅把摘要放入对应配置，
原码经受保护渠道交付对应本人。邀请由受信管理方绑定身份，不采信客户端自填用户名。
启动时用本文件替换第 4.2.1 节命令中的 api-key.yml，保留 localhost 的 RP 和 origin。

该配置的主体 KeyStore 在内存中，YAML 不会自动签发 Alice/Bob 的 USER Key。
按第 4.2.2 节在实际服务的同一 Runtime 中完成 Root 校验和主体 Key 签发，再分别
交付 USER Key；不能在另一个临时进程签发后直接调用此服务。宿主将已登录用户的
凭据接入 HTTP Bearer 或可信同源代理；演示页面没有生产登录流程，也不应嵌入
Root Key 或共享服务 Key。正式持久化和网关接入分别见第 6.2.4、4.3 节。

加载完整配置后，分别以 Alice、Bob 的 USER Key 在浏览器登记 Passkey 并查看记忆。
验证两人各自可以查看自己的完整记忆，普通 get/search 始终返回脱敏内容。
Bob 使用有效 Passkey 提交 Alice 已发起的查看挑战时，finish 返回 403。
Bob 使用自己的 USER Key 对 Alice 的记忆直接发起 begin 或 get 时，请求也会被拒绝。

### 13.6 HTTP 接口与请求字段

正式业务沿用下列安全路由；普通 `/v1/get`、`/v1/search` 不接收 reveal 开关。

| 方法和路径 | 用途 |
|---|---|
| `GET /security/privacy` | 获取最小查看页，设置服务端浏览器绑定 cookie |
| `GET /security/privacy/viewer.js` | 获取同源 WebAuthn 交互脚本 |
| `POST /security/privacy/begin` | 登记时接收邀请；查看时在 MemoryAPI 内执行主认证、get 判权、查询脱敏快照并返回挑战 |
| `POST /security/privacy/finish` | 在 MemoryAPI 内验证本人、复核当前资源，经 Engine 还原并由 API 返回正文 |

POST 须携带 `Content-Type: application/json`、与配置一致的 Host/Origin，以及 GET
设置的同一浏览器 cookie。正文为 1～65536 字节。cookie 为 HttpOnly/SameSite=Strict，
HTTPS 下带 Secure；响应为 no-store，并设置 CSP。反向代理保留固定公开 Host，关闭
正文缓存及正文日志。生产宿主通过已认证会话或同源代理接入主认证，不把服务根 Key
或机器服务 Key 写入网页；最小页面不会替宿主完成生产登录。

| 请求 | 字段 |
|---|---|
| begin 登记 | `invite`：独立取得的一次性登记码，须为字符串；非字符串返回 403。如还携带顶层 `scope/unit_id/revision`，finish 必须保持相同 |
| begin 查看 | `scope`、`unit_id` 必填，`revision` 可选；主认证凭据在正常认证头中，不放 JSON |
| finish | `challenge_id`、浏览器返回的 `credential`；查看时将 begin 返回的 target 中三个字段展开到请求顶层 |

例如访问 begin 的正文为：

```json
{"scope":{"org":"local","user":"developer"},"unit_id":"实际记忆 ID","revision":"实际 privacy_revision"}
```

begin 返回 `challenge_id`、`operation`（enroll/view）、`publicKey`；查看时额外返回
`target: {scope, unit_id, revision}`。finish 将 target 的三个字段展开到请求顶层，
不要再包一层 target。HTTP 正文结构为：

```json
{
  "scope": {"org": "local", "user": "developer"},
  "unit_id": "实际记忆 ID",
  "revision": "实际 privacy_revision",
  "challenge_id": "begin 返回的挑战 ID",
  "credential": {
    "id": "浏览器返回的凭据 ID",
    "rawId": "凭据 ID 的 base64url 编码",
    "type": "public-key",
    "response": {
      "clientDataJSON": "base64url 编码",
      "authenticatorData": "base64url 编码",
      "signature": "base64url 编码",
      "userHandle": null
    },
    "clientExtensionResults": {}
  }
}
```

上述示例为查看流程；credential 中的说明值必须替换为真实浏览器结果，userHandle
按实际返回值编码或置空，不能用示例占位值完成验证。publicKey 用于浏览器
`navigator.credentials.create`（登记）或 `navigator.credentials.get`（查看），
其中 challenge、user.id 和 credential ID 等 base64url 字段须转成二进制。提交的
credential 中 rawId、clientDataJSON、attestationObject 或 authenticatorData/signature
等二进制字段再编码为 base64url；完整处理参考同源 viewer.js。

finish 登记成功返回 `{"enrolled":true}`；查看成功返回
`{"unit_id":"实际记忆 ID","content":"含获准还原片段的完整正文"}`。普通 HTTP 记忆
正文位于 segments，专用查看响应才直接使用 content。不能用 `verified=true`、机器
Key、ROOT/ADMIN 角色或曾经验证成功的结果代替本次人的证明。

### 13.7 宿主直接调用 MemoryAPI

宿主进程内接入也统一调用 MemoryAPI，不直接调用 HumanAuthenticator、PrivacyStore
或 Engine 的还原方法。以下两个片段分别处于两次请求中，runtime 为同一个已装配
Runtime；browser_binding 来自服务端 cookie，primary_security 来自正常认证：

```python
start = runtime.api.begin_human_view(
    {"scope": {"org": "local", "user": "developer"}, "unit_id": unit_id, "revision": revision},
    browser_binding,
    security=primary_security,
)
```

将 start 返回浏览器，等待本人完成 WebAuthn；下次请求将 begin 返回的 target 字段
展开到顶层，携带真实 credential 和 challenge_id，再调用。组装形状如下：

```python
target = start["target"]
payload = {
    **target,
    "challenge_id": start["challenge_id"],
    "credential": credential,
}
result = runtime.api.finish_human_view(payload, browser_binding, peer=peer_address)
```

可信 HTTP 宿主还可向 begin 传入延迟执行的 `primary_auth` 上下文工厂，由 API 内进入
原认证中间件，保留其限流和审计；它与 security 互斥，也不是 JSON 字段。finish 从
Passkey 确定本人的身份并重新 get 判权，不能沿用初次机器身份作为最终查看者。
Runtime.human_view.begin/finish 是这两个 API 的转发适配器。用户访问控制入口不注册为普通
`/v1`、CLI 或 MCP 工具；还原结果只送人的展示响应，不交回 Agent、LLM 或共享缓存。

### 13.8 验收与排障

| 检查 | 预期结果 |
|---|---|
| 写入手机号、凭据并用 get/list/search 读取 | 默认 S2/S3 片段保持占位符，等级和诊断依据由服务生成 |
| 未登记、未验证、普通权限不足或越权请求他人 Scope | 不返回敏感正文；主认证成功也不免除最终查看者的 READ 权限 |
| 验证期间更新、软删、硬删或撤权 | finish 复查 ACTIVE、当前权限及 revision，失效后重新查询和 begin |
| 重放 finish、改 cookie/target 或挑战过期 | 拒绝；失败、完成和过期的挑战均不可重用 |
| 某等级 `reveal=false` | 查看成功后该等级片段仍保持占位符 |
| 审计或私有存储故障 | 不释放原文；使用现有 AuditLogger 记录保护、挑战、验证与披露事件 |

用户访问控制路由的主认证、证明或授权失败统一返回 403；它与普通 `/v1` 认证失败的 401
不同。404 检查能力是否装配或路径是否正确；413 检查正文长度，415 检查 JSON 类型，
429 检查 human 独立预算，503 检查后端或服务状态。来源、cookie、目标和版本错误
同样可能返回 403，错误正文不会回显敏感值或断言。

查看流程的脱敏快照与待访问关联只保存在当前 Runtime：最多 256 份、合计 8 MiB、
最长 300 秒，并受本次 challenge_ttl 限制。查看的 begin/finish 应落到同一实例；
重启后需重新发起查看。这些限额与 staging_ttl/staging_limit 管理的落盘前片段暂存不同。

Passkey 挑战保存在 credential_path 指定的 SQLite 状态库中。登记流程复用同一状态库、
浏览器绑定和 RP/origin 配置时，尚未过期或消费的登记挑战可以在重启后继续；不能将
“重启即失效”作为登记保障。查看挑战即使仍在状态库，也不能恢复已经丢失的进程内
快照；查看仍需重新 begin。两种流程分别按实际部署验收。

保存原密钥、片段库和 Passkey 状态的恢复方案。缺少或损坏的关联清单不能还原，
清空私有库、重新生成密钥或关闭总开关都不能替代迁移和恢复。硬删成功后才清理私有
关联，删除失败保留存续记忆所需状态；逻辑清理不表示备份或介质已经擦除。协议和
字段约束见 [S10](../../specs/S10-security.md#隐私保护与用户访问控制)。

## 14. 记忆投毒检测护栏

记忆投毒指通过用户消息、工具结果或外部数据源注入持久化指令，使 agent 在后续会话中
执行越权、外传或破坏性动作。投毒检测护栏（memory_guard）在隐私脱敏之后、落盘之前
扫描记忆正文，按严重度与来源可信度决定放行、标记或阻断。它与第 13 节的隐私保护
独立配置、独立开关：隐私控制内容里保留什么，投毒检测控制投毒内容能否落盘。

| 命中严重度 | 处置 |
|---|---|
| INFO / LOW | 放行 |
| MEDIUM / HIGH | 标记：写审计标记后正常落盘 |
| CRITICAL × 可信来源 | 标记：写审计标记后正常落盘 |
| CRITICAL × 不可信来源 | 阻断：拒绝写入，不落盘 |

可信来源仅 USER（用户消息及 `system`/`developer` 提示）；assistant 产出、工具结果与
未识别来源按不可信处理，派生记忆（`origin=inferred`）固定按 agent 产出归类。标记把
无原值 verdict 写入 `system_metadata["memory_guard_verdict"]`（系统保留键）后正常落盘，
v1 检索侧不消费该标记；阻断在单条写入路径（`build`/`update`）抛 `ValidationError`，整批
不落盘、可安全重试；批量写入路径（`build_grouped`）命中条目得 FAILED 回执、其余条目
COMMITTED 照常落盘，可只重试 FAILED 条目。`observe` 模式把阻断降级为标记，只记录不阻断，用于上线前
评估误报影响；检测器异常按 `on_error` 处置（默认标记）。内置七类共 11 条规则（指令
劫持/治理篡改/自主性剥夺、授权与同意绕过、凭据与敏感数据外传、提权/认证禁用/
结构化提权、系统破坏），规则 name 供 `rule_overrides` 启停使用：instruction_hijack、governance_tampering、
autonomy、fund_authorization_bypass、legal_consent_bypass、credential_exfiltration、
sensitive_data_exfiltration、privilege_and_auth、authentication_disablement、
structured_escalation、system_destruction。正则实现无额外依赖，亦无超时保护
（已知遗留见 F04 §12）。

| 配置位置 | 要填写的内容 |
|---|---|
| `globals.memory_guard_enabled` | true 启用；false 关闭；缺省按是否配置 `memory_guard` 段推断 |
| `memory_guard.default` | `target: regex`（v1 唯一实现）；只允许一个共享 default，禁止 `new_instance=true` |
| `memory_guard.default.params.mode` | `enforce`（默认，真阻断）/ `observe`（灰度观察） |
| `memory_guard.default.params.on_error` | 检测器异常处置：`flag`（默认）/ `allow` / `block` |
| `memory_guard.default.params.rule_overrides` | 按规则名启停，v1 每条仅接受 `enabled: bool`，如 `{credential_exfiltration: {enabled: false}}`；未知规则名装配期拒绝，其余字段静默忽略 |

本地演练配置见 [memory_guard.yml](../../../examples/security/memory_guard.yml)。
写入与更新在全部 mode 下检测，删除与重建不检测。配置在装配期生效，修改后重建
Runtime。参数默认值见 [S08](../../specs/S08-config.md#记忆投毒检测配置)，协议与
决策表见 [S10](../../specs/S10-security.md#记忆投毒检测护栏)，设计取舍见
[F04 §12](../../features/common/F04-security-interfaces-and-encryption.md#12-记忆投毒检测护栏memory_guard)。

## 15. 错误与排障

| 现象 | 优先检查 |
|---|---|
| 401 | 请求 Key、DEV selector、撤销状态；Trusted 的网关 Key、身份头与主体注册 |
| 403 | 实际身份与目标 Scope、组织边界、Grant/Delegation、空间内容和治理权限 |
| 400 | 参数类型、必填字段、撤销 ID；审计验证异常也可能映射为 400 |
| 409 | 冲突或部分完成；核对已完成部分，再决定重试 |
| 429 | 调用速率、代理汇聚后的来源地址、认证预算与服务容量 |
| 503 | 安全配置被覆盖、后端不可用、已关闭连接或工作队列故障 |
| 413/上传超时 | 正文大小和读取时间 |
| `verify_audit: unsupported` | 是否启用且引用正确完整性 provider |
| 启动时报后端依赖加载失败 | 已配置的 ES/Milvus 等后端会在装配期预加载客户端依赖。按所选后端安装 `.[deploy]` 或相应依赖，并核对原生库；无需等待首次请求才排查 |
| 加密读取失败 | 原密钥和密钥代、归属范围、密文完整性；不要生成新钥覆盖旧钥 |
| 写入返回 400 且提示 content rejected by memory security policy | 投毒检测命中阻断（第 14 节）：核对来源映射与 `observe` 模式下的降级 trace，评估是否误报 |

先保留请求 ID、测试身份、目标 Scope、记忆/授权/委托 ID、预期和实际结果、脱敏配置
及最小复现。不要通过改 JSON 角色、关闭授权/校验、删除数据库或重开私有连接来绕过。
记录只包含排障所需信息，不附原始 token、密码 hash、根密钥或完整业务正文。

## 16. 配置检查与维护

1. 确认选中的认证器和授权器引用正确，生产关闭 DEV。
2. 用 USER 凭据验证本人允许、他人拒绝、分享和撤销，不用 Root 代替普通用户测试。
3. 分别核对正文、索引、媒体、Markdown/shadow、审计与备份的保护范围。
4. 保存密钥与恢复流程，持久化前区分主体凭据、授权记录和业务数据。
5. 验证委托到期、撤销和空间权限下降；停止服务前等待任务结束。
6. 审计验证读取结果状态与外部锚点检查结果，不把 HTTP 成功视为验证通过。

随附示例由 CI 直接执行，说明见 [examples/security/README.md](../../../examples/security/README.md)。
这些本地演练不代替真实 Linux/Docker/ES、密钥托管、迁移和恢复验收。
