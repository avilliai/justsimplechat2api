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

- `GET /api/rate-limit/check` 用于探活、配额同步和周期保活；额度为 0 的账号不会参与调度。
- `PROXY_POOL_ENABLED=false` 为默认值。开启后才拉取代理，并按账号维持粘性绑定；不可用代理会冷却并轮换。
- 聊天和伪函数调用均按 `CHAT_MAX_RETRIES` 重试，使用指数退避和 10% 抖动。函数参数缺失也会重新生成。
- dashboard 支持正式/Guest 注册任务、Cookie 导入、单账号探活、启停、删除、注册任务状态和代理池刷新。

上游接口和 Clerk 注册协议可能随站点发布变化。dashboard 的错误信息会保留最近注册失败原因，便于定位协议变化。

