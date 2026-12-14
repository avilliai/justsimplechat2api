# JustSimpleChat2API

将 `https://justsimple.chat/chat` 包装为 OpenAI Chat Completions API，并提供账号注册、配额探活、账号池和管理 dashboard。

## 启动

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python main.py
```

打开 `http://127.0.0.1:8000/admin/dashboard`。API 地址为 `POST /v1/chat/completions`，模型列表为 `GET /v1/models`。

正式注册会优先使用当前项目 `.env` 的 `WORKER_DOMAIN`、`EMAIL_DOMAIN`、`ADMIN_PASSWORD`；未填写时自动读取相邻 `artingai2api/.env`，凭据不会复制到数据文件。账号 Cookie 和密码保存在 `data/accounts.json`，该文件已被 git 忽略。

## 行为

- 启动时自动拉起本机 PyPasser Turnstile 服务（`127.0.0.1:5073`），优先尝试 PyPasser；失败后继续尝试原 5072 Solver 和配置的远程 Solver。
- 正式注册从 `OUTLOOK_ACCOUNT_FILE` 读取 `邮箱----密码----client_id----refresh_token`，通过 OAuth2 + IMAP（失败时使用 Outlook REST）读取 Clerk 验证码；仅在注册成功、邮箱已被注册或邮箱本身不可用（OAuth/IMAP 鉴权失效）时才写入 `data/outlook_used.json`，其它失败会自动释放邮箱回到号池。
- Clerk 正式账号在注册完成及探活/聊天时会自动完成 `choose-organization` 组织激活，并通过 `__client` 自动签发与按需续期 60 秒有效期的 `__session` JWT；后台保活同时追踪 7 天会话到期时间，到期前 6 小时或会话失效时会自动使用邮箱密码 + Outlook OAuth 验证码重登续期（无需 Turnstile）。
- `GET /v1/models` 会动态拉取并缓存上游 `justsimple.chat/api/models` 当前可用的免费模型列表，上游不可达时回退到内置默认列表。
- 程序**不会**自动拉起任何 Turnstile Solver 进程。如本机已手动运行 `TURNSTILE_LOCAL_URL`（默认 `http://127.0.0.1:5072/`）或 `.env` 配置了 `TURNSTILE_SOLVER_URL` 则自动调用；未检测到可用求解器时，注册任务会自动暂停并在控制台将人机验证步骤交由用户手动完成并提交 token。

- `GET /api/rate-limit/check` 用于探活、配额同步和周期保活；额度为 0 的账号不会参与调度。
- `PROXY_POOL_ENABLED=false` 为默认值。开启后才拉取代理，并按账号维持粘性绑定；不可用代理会冷却并轮换。
- 聊天和伪函数调用均按 `CHAT_MAX_RETRIES` 重试，使用指数退避和 10% 抖动。函数参数缺失也会重新生成。
- dashboard 支持正式/Guest 注册任务、Cookie 导入、单账号探活、启停、删除、注册任务状态和代理池刷新。

上游接口和 Clerk 注册协议可能随站点发布变化。dashboard 的错误信息会保留最近注册失败原因，便于定位协议变化。

