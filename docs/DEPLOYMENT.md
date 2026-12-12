# 部署与资源参数

三平台共用 `cloud-functions/backend.py` 与 `runtime.py`，旧 API 路径/key 保留。
JM 已移除全局图片捕获、downloader 修改和自代理；图片在同请求还原后只编码一次。
账号配置为环境变量，用户 Cookie 覆盖服务账号；客户端逐请求创建。
502 根因与修复：库内置 API 域名成片失效，而库重试为 0、会话超时 4 秒、冷启动还要等
域名服务器（失败后进程内永久标记），首发必然失败。现自带候选域名列表（内置回退 +
`JM_DOMAINS` 覆盖），`JM_RETRY_TIMES=1`、`JM_TIMEOUT=6`，TLS 指纹默认 safari，
候选全挂时按 `JM_DOMAIN_RENEW_SECONDS` 冷却触发一次库的域名更新。
album 真实页数取自 `/album` 原始响应的 `total_photos`（库适配器固定写 0）；
不存在的本子/章节返回 404；搜索页数默认关闭（`SEARCH_PAGES=1` 开启，上游请求放大 10 倍）。

VPS：创建 Python 3.14 venv，`pip install -r requirements.txt`，从 `.env.example`
配置 `.env`，`set -a; . ./.env; set +a`，`gunicorn -c gunicorn.conf.py index:app`。
Vercel：导入完整仓库，Flask 入口 `index.py`，Python 3.12。
EdgeOne Makers：Python 云函数，根/catch-all 薄入口使用平台识别标记，核心在产物目录内。
Serverless 清空 `CACHE_DB`；VPS 必须设置各 worker 共用的持久路径。

缓存：每 worker 64MiB、磁盘内容 512MiB；SQLite 原子事务及所有者/90秒租约跨进程
合并相同请求，全局冷图片 2、单 worker 1。RedisURL 可选，短超时，协调失败 503，
热缓存可用；Redis 使用 noeviction，以免协调键被淘汰。SQLite 实际磁盘还含 WAL/空闲页。

图片列表返回带章节内容版本的稳定路径 `/image/chapter/<id>/<hash>/<filename>`，
封面使用 `/image/cover/<id>/cover.jpg`；旧图片接口继续可用，章节列表保留 `page_count`。
`ifLVGL=1&lvgl=8` / `ifLVGL=1&lvgl=9` 可明确输出版本；省略 `lvgl` 时按 User-Agent
识别，自动识别的二进制响应为 private,no-store，避免不同设备共用 CDN 缓存。
404/405 等 HTTP 错误统一返回 JSON，路由支持末尾斜杠。

width/w 1–2047、quality/q 1–100，LVGL > PNG > JPEG；透明白底、长图完整等比缩小。
默认下载 20MiB、解码 3200万像素、响应 4MiB，HTTP 返回完整二进制和长度。
Cookie/Authorization 响应 private,no-store；错误 no-store；公共图缓存24小时。
图床按 UA 拦截，requests 默认 UA 直接 403：图片下载统一带浏览器 UA 与 Accept 语言头，
封面按图片域名列表前 3 个回退，无封面时返回 404 而非 502。
封面与页图分车道：封面 `COVER_CONCURRENCY`/`COVER_GLOBAL_CONCURRENCY` 默认 6/12、可排队8秒，
页图 `IMAGE_CONCURRENCY`/`IMAGE_GLOBAL_CONCURRENCY` 仍为 1/2、排队1秒后 503。
诊断 `/health/runtime`、X-Cache、原始/实际尺寸。参数见 `.env.example`。

Nginx 将 `/` 转发 `http://127.0.0.1:3002`，传 Host、X-Forwarded-Host、X-Forwarded-Proto，
读超时25秒；PUBLIC_URL 可含被代理剥离的前缀。CDN 保留图片参数，鉴权跳过读写。
真实平台、Linux原生依赖、Vela/AstroBox 和 VPS P95/RSS 需上线验收。
