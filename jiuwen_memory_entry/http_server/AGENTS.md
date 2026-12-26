# HTTP 服务入口

规约见 [S02](../../docs/specs/S02-memory-api.md)、[S08](../../docs/specs/S08-config.md)、
[S10](../../docs/specs/S10-security.md)，对齐设计见
[F05](../../docs/features/api/F05-http-memory-api-alignment.md)。

## 模块地图

- `__main__.py`：`POST /v1/<MemoryAPI 抽象方法>` 机械镜像路由、`GET /healthz`、
  Portal 专有路由的挂载与 `--auth-mode` 启动装配。
- `media_ingest.py`：`/v1/media` Provider 媒体上传协议——capabilities 能力报告、
  uploads 预约与受控引用注册表、PUT 字节传输、add 提交原生写入。
- `audio_http.py` / `human_view.py`：Portal 音频与人工视图的 HTTP 传输。
- handler 链顺序：`handle_post`/`handle_get`/`handle_unsupported` 先经各专有路由
  （audio/image/video/media）尝试认领，未认领才落入 verb 分发；PUT 走
  `send_error(501)` → `handle_unsupported`。

## 行为铁律

- 核心动词由 `MemoryAPI.__abstractmethods__` 自动派生。`audio_evidence` 显式绑定
  `AudioResourceService.evidence`，复用统一参数校验和认证。上传、媒体原件、预览和能力探测
  不进入通用 JSON 动词集合，按专用协议传输。
- media 路由只接受 Provider 凭据（Bearer / X-Api-Key）并逐请求重新认证；携带浏览器
  Portal 会话头（`X-Memory-Portal-Browser`/`X-Memory-Portal-Session`/Portal Cookie）
  一律 401，不得复用浏览器会话。
- 上传引用不是凭据：claim 校验主体归属（他人 403）、状态与有效期（未知/过期 410）；
  add 的 scope、project 必须与预约一致且 org/user 等于认证身份，否则 403；完成回执重放也需核对。相同引用并发 add 明确拒绝，不重复进入流水线。
- 引用注册表（`MediaUploads`）有界：TTL 1800 秒、每主体 8 个 pending、非视频缓冲
  256 MiB；PUT 单次完成、唯一 Content-Length、禁 Transfer-Encoding；图片/音频可校验
  `X-Upload-Sha256`，视频摘要由 VideoLibrary 落盘后计算。
- 视频上传复用 VideoLibrary 的 create/upload/submit：ffprobe 容器/编码/时长校验、
  磁盘配额、payload_id 幂等；与 Portal 上传共用同一真源，Portal 卡片自动可见。
- 错误经 `core/error_response.py` 映射并附 `detail=str(error)`（空消息退回类型名）；
  `VideoResourceError` 用自带状态码；过期/未知引用固定 410。
- HTTP 优先借用 `api.media_resources.video.archive`。归档缺省且配置了 `portal_video` 时，由 HTTP 创建并关闭独立资源服务。
- 三种模态的写入能力取 `api.media_resources.capabilities()`。video 的 `direct_available` 仅表示服务能直接受理本机视频，仍须经写入鉴权和目录准入。远程与 Local 使用的 `available` 还要求
  VideoLibrary 存在、`upload_enabled` 且调用方完整五轴 scope key 命中服务端
  `bindings`（绑定来自 `globals.local_media_roots`/`video_archive` 配置，非 URL 属性）。

## 与其他子目录的边界

- 认证上下文构造复用 `core/auth_middleware.py`；错误映射复用 `core/error_response.py`；
  本目录不实现第二套认证或脱敏。
- Portal 浏览器上传走 `portal/` 下的 image/audio/video 专有路由（浏览器会话认证）；
  `/v1/media` 只服务 Provider（如 Swarm 的 `AgentMemoryMemoryProvider`），两条链路
  共用 Engine/VideoLibrary 真源但认证主体不同，不得互通。
  Provider 上传的视频在首次提交完成后调度归档和过期清理，回执重放不重复调度。

Local 子类通过 authorize_media_scope 将协议限制到有效 JiuwenSwarm 安装和固定项目；该回调在预约、传输、提交（含重放）逐次复核，不因已持有引用而跳过安装状态检查。后续资源操作使用回调返回的项目鉴权上下文，普通 HTTP 保留原请求身份。

HTTP 媒体路由通过 handler 的 `uses_portal_session()` 复核浏览器会话，复用统一判断，不单独解析或放宽认证。
