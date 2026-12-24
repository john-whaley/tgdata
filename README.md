# Texts Service

独立文本库服务，用于给多个 VPS / 多个 autosign 实例共用同一个 texts 库。

## 功能

- 网页后台查看、上传、禁用、删除 text。
- API 上传 `texts[]`，入库时按单条 `text` 存储。
- 重复 text 自动去重，首次入库 `used_count = 0`。
- API 按数量抽取文本，优先抽取低使用次数文本。
- 抽取后对应 text 的 `used_count + 1`。
- 请求数量大于库存时，会允许重复抽取补齐。
- SQLite 本地持久化，适合作为中心服务由多个客户端通过 HTTP 请求。

## 快速启动

复制环境变量：

```bash
cp .env.example .env
```

编辑 `.env`，至少修改：

```env
ADMIN_TOKEN=换成很长的随机字符串
```

Docker 启动：

```bash
docker compose up -d --build
```

默认只监听本机：

```text
http://127.0.0.1:8080
```

本地开发启动：

```bash
pip install -r requirements.txt
$env:PYTHONPATH="src"
uvicorn texts_service.app:app --reload --host 127.0.0.1 --port 8080
```

Linux/macOS：

```bash
PYTHONPATH=src uvicorn texts_service.app:app --reload --host 127.0.0.1 --port 8080
```

## 网页后台

访问：

```text
http://127.0.0.1:8080/login
```

输入 `.env` 里的 `ADMIN_TOKEN` 登录。

后台可以：

- 查看文本库。
- 批量上传 text，每行一条。
- 去重追加或覆盖整个库。
- 查看 `used_count`。
- 启用 / 禁用 / 删除单条 text。
- 手动测试抽取。

## 上传 API

请求头：

```http
Authorization: Bearer 你的_ADMIN_TOKEN
Content-Type: application/json
```

推荐的新格式是在 JSON body 里传库名：

```bash
curl -X POST https://texts.example.com/api/items \
  -H "Authorization: Bearer 你的_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"library_id":"sousuoqun_keywords","mode":"upsert","texts":["文本A","文本B","文本A"]}'
```

如果 `library_id` 不存在，会自动创建。重复 text 不会重复入库。

覆盖整个库：

```bash
curl -X POST https://texts.example.com/api/items \
  -H "Authorization: Bearer 你的_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"library_id":"sousuoqun_keywords","mode":"replace","texts":["文本A","文本B"]}'
```

旧 URL 格式也保留可用：

```bash
curl -X POST https://texts.example.com/api/libraries/sousuoqun_keywords/items \
  -H "Authorization: Bearer 你的_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mode":"upsert","texts":["文本A","文本B"]}'
```

返回示例：

```json
{
  "library_id": "sousuoqun_keywords",
  "received": 3,
  "normalized": 2,
  "inserted": 2,
  "duplicated": 0,
  "total": 2
}
```

## 抽取 API

多个 autosign 实例后续可以请求这个接口拿一轮 texts：

```bash
curl -X POST https://texts.example.com/api/libraries/sousuoqun_keywords/lease \
  -H "Authorization: Bearer 你的_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"count":20,"client_id":"vps-a-account-1","task_id":"sousuoqun-fayan"}'
```

返回示例：

```json
{
  "lease_id": 1,
  "library_id": "sousuoqun_keywords",
  "requested_count": 20,
  "returned_count": 20,
  "available_count": 12,
  "repeated": true,
  "texts": ["文本1", "文本2"]
}
```

字段说明：

- `count`: 必须大于 0。
- `client_id`: 客户端标识，建议填 VPS 或账号名。
- `task_id`: autosign 任务编号。
- `repeated`: 当请求数量大于可用文本数，或本轮存在重复 text 时为 `true`。

抽取规则：

1. 只抽取 `enabled = true` 的 text。
2. 优先从 `used_count` 最低的 text 中随机选择。
3. 每抽中一次，该 text 的 `used_count + 1`。
4. 如果请求数量大于库存，会继续从较低使用次数 text 中补齐，允许同一轮重复。
5. 返回的 `texts` 已随机打散，可直接作为 autosign 一轮 `texts[]` 使用。

## 反代访问

`docker-compose.yml` 默认配置：

```yaml
ports:
  - "127.0.0.1:8080:8080"
```

这表示服务只暴露给 VPS 本机。推荐用 Nginx/Caddy 反代到域名。

Caddy 示例：

```caddy
texts.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Nginx 示例：

```nginx
server {
    server_name texts.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

即使用了反代，也建议继续保留 `ADMIN_TOKEN`。

## 数据库

默认数据库：

```text
data/texts.sqlite3
```

Docker 下挂载为：

```text
./data:/app/data
```

更新镜像不会删除数据库，只要保留 `data/` 目录即可。

## 后续接入 autosign

autosign 后续可以新增类似配置：

```json
{
  "type": "message",
  "text_source": {
    "type": "remote_library",
    "url": "https://texts.example.com",
    "library_id": "sousuoqun_keywords",
    "count": 20,
    "token_env": "TEXTS_API_TOKEN"
  }
}
```

逻辑建议：

- 本轮 texts 用完后，请求 `/lease` 获取下一轮 texts。
- 请求成功后，本地缓存这一轮 texts，继续按原来的 `rotate` 发送。
- 请求失败或中心库繁忙时，复用上一轮 texts，避免任务中断。

## 登录验证码

后台左侧菜单「验证码」：auto-sign 实例监听 Telegram 官方服务号 777000，
只提取验证码数字上报到 `POST /api/login-codes/report`
（`Authorization: Bearer <LOGIN_CODE_REPORT_KEY>`，body 为
`{"code": "483920", "source": "india-1 · auto-sign-d"}`）。

验证码只保存在服务进程内存中 5 分钟，不写入数据库，过期自动消失，
与文本池完全隔离。可选配置 `TELEGRAM_BOT_TOKEN` 后，收到验证码会通过
bot 推送（页面上可切换「只提醒 / 只发码 / 关闭」）；首次给 bot 发
`/start` 即绑定接收账号，绑定信息保存在数据库同目录的
`login_code_settings.json`。
