# JustSimpleChat2API

将 `https://justsimple.chat/chat` 包装为 OpenAI Chat Completions API，并提供账号注册、配额探活、账号池和管理 dashboard。

## 启动

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python main.py
```

## 部署 PyPasser API

本项目依赖带 REST API 服务的维护分支：

```text
https://github.com/avilliai/PyPasser
```

不要直接部署原版 `xHossein/PyPasser`：原版主要作为 Python 库使用，没有本项目需要的 `/turnstile`、`/result` API 模式。Windows 下部署维护分支：

```powershell
cd C:\Users\Administrator\PycharmProjects
git clone https://github.com/avilliai/PyPasser.git
cd PyPasser
.\deploy.bat
```

单独启动有头浏览器 API 服务：

```powershell
cd C:\Users\Administrator\PycharmProjects\PyPasser
.\start.bat
```

默认监听 `http://127.0.0.1:5073`。可用以下命令检查：

```powershell
Invoke-RestMethod http://127.0.0.1:5073/
```

本项目默认配置为：

```env
PYPASSER_ENABLED=true
PYPASSER_URL=http://127.0.0.1:5073/
PYPASSER_PATH=C:\Users\Administrator\PycharmProjects\PyPasser
```

程序不会自动拉起本地 PyPasser / Turnstile 求解器进程，需自行通过 `start.bat` 启动；未检测到运行中的本地或远程求解器时，注册流程会自动暂停并交由用户在管理台手动提交人机验证 token。

打开 `http://127.0.0.1:8000/admin/dashboard`。API 地址为 `POST /v1/chat/completions`，模型列表为 `GET /v1/models`。

正式注册可在管理台选择 Outlook OAuth 邮箱池或 Cloudflare Worker 临时邮箱。Worker 模式使用当前项目 `.env` 的 `WORKER_DOMAIN`、`EMAIL_DOMAIN`、`ADMIN_PASSWORD`；未填写时自动读取相邻 `artingai2api/.env`。账号 Cookie 和密码保存在 `data/accounts.json`，该文件已被 git 忽略。

## 行为

- 程序不会自动拉起本机 Turnstile Solver 进程；如已手动运行本地 PyPasser（`127.0.0.1:5073`）、原 5072 Solver 或配置了远程 `TURNSTILE_SOLVER_URL` 则自动调用，否则在注册任务中暂停并把人机验证环节交由用户手动完成。
- 正式注册从 `OUTLOOK_ACCOUNT_FILE` 读取 `邮箱----密码----client_id----refresh_token`，通过 OAuth2 + IMAP（失败时使用 Outlook REST）读取 Clerk 验证码；仅在注册成功、邮箱已被注册或邮箱本身不可用（OAuth/IMAP 鉴权失效）时才写入 `data/outlook_used.json`，其它失败会自动释放邮箱回到号池。
- 注册请求通过 `email_mode=outlook` 或 `email_mode=worker` 切换邮箱来源；默认值由 `REGISTER_EMAIL_MODE` 控制。
- Clerk 正式账号在注册完成及探活/聊天时会自动完成 `choose-organization` 组织激活，并通过 `__client` 自动签发与按需续期 60 秒有效期的 `__session` JWT；后台保活同时追踪 7 天会话到期时间，到期前 6 小时或会话失效时会自动使用邮箱密码 + Outlook OAuth 验证码重登续期（无需 Turnstile）。
- `GET /v1/models` 会动态拉取并缓存上游 `justsimple.chat/api/models` 当前可用的免费模型列表，上游不可达时回退到内置默认列表。

- `GET /api/rate-limit/check` 用于探活、配额同步和周期保活；额度为 0 的账号不会参与调度。后台保活采用单并发平滑分散调度（按 `KEEP_ALIVE_MINUTES / 账号数` 均摊，复用底层 TCP/TLS/DNS 连接池，避免集中大批量探活触发 DNS 限流），瞬态网络/DNS 报错会自动退避重试且单次抖动不误杀健康账号。
- `PROXY_POOL_ENABLED=false` 为默认值。代理池支持 **三种模式**（可在 `.env` 或管理台「代理池」页热切换）：
  - `manual`（手动模式）：仅使用 `PROXY_POOL_FILE`（默认 `data/proxies.txt`，已被 git 忽略）与 `PROXY_POOL_LIST`，适合自备独享/付费代理；每行支持 `ip:port:user:pass`、`user:pass@ip:port`、`http://...`、`socks5://...`、`ip:port`。
  - `auto`（自动模式）：对接独立的开源代理池服务（如 [open-proxy-pool](https://github.com/avilliai/open-proxy-pool) 的 `/proxies.txt?protocol=http,socks5&target=justsimple`，默认不限条数返回全部匹配存活代理），后台按 `PROXY_POOL_REFRESH_SECONDS` 自动拉取最新健康节点，低水位时提前触发刷新，并自动回传使用结果至 `/api/v1/feedback`。
  - `hybrid`（混合模式）：同时启用手动代理列表与自动抓取代理池，支持 `manual_first`（优先使用手动节点，冷却或满额后自动切到免费池补位）与 `merge`（混合打分调度）。
- 调度策略支持 `adaptive`（基于成功率、延迟与来源权重动态选优）、`round_robin`（严格轮询分散单 IP 限额）和 `sticky`（按账号粘性绑定）；对话流尚未输出首包前如遇代理超时/断连或单 IP 429，会自动剔除故障代理并无感切换其他代理重试，管理台与接口响应均对代理认证信息脱敏。
- 支持 **多模态图片上传与识图**：兼容 OpenAI `image_url`（base64 `data:image/...` 与 `https://`/`http://` 外链）、`input_image`、Anthropic `image` 与 `file` 消息段（支持 PNG/JPEG/WebP/GIF/PDF 及单轮多图、多轮对话去重缓存与 SSRF 防护）。由于上游 `/api/chat` 要求附件为 `https://` URL，程序按以下优先级自动解析：`https://` 外链直通 → 若配置了 `PUBLIC_BASE_URL=https://...` 则由本机 `/media/{token}` 短期自托管 → 尝试上游原生 `POST /api/files/upload`（带 5xx 自动熔断）→ 自动回退至短期匿名 HTTPS 图床（`envs.sh` / `qu.ax`）；同时管理台「在线反代实测」页支持选图或 `Ctrl+V` 粘贴图片直接测试识图。
- 聊天和伪函数调用均按 `CHAT_MAX_RETRIES` 重试，使用指数退避和 10% 抖动。函数参数缺失也会重新生成。
- dashboard 支持正式/Guest 注册任务、Cookie 导入、单账号探活、启停、删除、注册任务状态和代理池刷新。

上游接口和 Clerk 注册协议可能随站点发布变化。dashboard 的错误信息会保留最近注册失败原因，便于定位协议变化。

