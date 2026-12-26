# 09 类别词表

## 规则

- `CV-01` category 为点分小写标识符，每段由 `[a-z0-9_]` 组成。
- `CV-02` 既非表项也非其点分子路径的类别**必须**使用 `x.<反向域名>.` 前缀，如 `x.com.example.loyalty`；其默认敏感度为 `personal`。
- `CV-03` 写入的 category **必须**是本表条目、本表条目的点分子路径，或 `x.` 扩展类别；子路径继承上级的默认敏感度。
- `CV-04` 本表条目一经发布不改变含义；废弃条目保留至少两个协议版本，并注明替代条目。
- `CV-05` 扩展类别默认私有：只有与声明方签名属于同一开发者的 Client 可读写。所有者按 `CV-06` 生效的扩展类别为共享类别，其它 Client 按 `AZ-01` 获得授权后可读写。

## 标准类别

| category | 名称 | 默认敏感度 |
|---|---|---|
| `profile.basic` | 称呼、语言、职业等基本资料 | `normal` |
| `profile.contact` | 电话、邮箱 | `personal` |
| `profile.address` | 住址、常用地址 | `personal` |
| `pref.food` | 饮食偏好 | `normal` |
| `pref.media` | 音乐、影视、阅读偏好 | `normal` |
| `pref.shopping` | 购物偏好 | `normal` |
| `pref.travel` | 出行与住宿偏好 | `normal` |
| `pref.interaction` | 与助手交互的风格偏好 | `normal` |
| `routine` | 作息与日常习惯 | `normal` |
| `relation` | 家人、朋友等关系人信息 | `personal` |
| `event` | 经历与事件 | `normal` |
| `health` | 健康状况、过敏、用药 | `sensitive` |
| `finance` | 金融账户与资产 | `sensitive` |
| `location.trace` | 行踪轨迹 | `sensitive` |
| `belief` | 宗教信仰 | `sensitive` |


- `CV-06` 扩展命名空间归属必须由生态开发者身份注册表验证；不得仅凭字符串或 initialize 声明取得所有权。只有所有者可改变共享声明，公开共享不自动授予其他 Client 权限。共享清单按账号和已验证的开发者身份保存，初始为空。仅成功握手且显式传入 `shared_extensions` 时原子替换该所有者的整个清单，空数组清空，省略、断连或会话过期均不改变清单。同一 Host 按提交顺序生效。非法类别返回调用级 `invalid_params`，越权声明返回调用级 `denied`，均不建立新会话、不修改清单。声明作用于该类别及点分子路径；取消共享立即在已知状态的 Host 上停止外部访问；启用同步时按 `BH-15` 传播，并发共享与取消以取消优先。
- `CV-07` 模式只允许精确类别或末尾 `.*`；`a.*` 匹配 `a` 的非空后代，不匹配 `a` 本身。每段至少一个字符，禁止空段。云端 Client 必须通过账号服务映射到同一注册表中的开发者身份。
