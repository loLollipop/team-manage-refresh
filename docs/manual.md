# 部署与操作手册

本文档承接主 README 中下沉的长文内容，主要覆盖：
- 本地开发部署
- Docker 部署补充说明
- 环境变量配置
- 管理员与用户操作流程
- 故障排查

## 本地开发部署

### 1. 克隆项目

```bash
git clone https://github.com/loLollipop/team-manage-refresh.git
cd team-manage-refresh
```

### 2. 创建虚拟环境

```bash
# Windows
python -m venv venv
venv\Scripts\activate

# Linux / macOS
python3 -m venv venv
source venv/bin/activate
```

### 3. 安装依赖

```bash
pip install -r requirements.txt
```

### 4. 配置环境变量

```bash
cp .env.example .env
```

`.env.example` 中当前主要配置如下：

```env
APP_NAME="GPT Team 管理系统"
# APP_VERSION 可选：默认使用项目版本，无需设置
APP_HOST="0.0.0.0"
APP_PORT=8008
DEBUG=False

DATABASE_URL="sqlite+aiosqlite:///./team_manage.db"

SECRET_KEY="your-secret-key-here-change-in-production"
SESSION_SECRET_KEY=""
ENCRYPTION_KEY=""
ADMIN_PASSWORD=""
# HTTPS 部署设为 True；本地 HTTP 调试保持 False
SESSION_COOKIE_SECURE=False

LOG_LEVEL="INFO"
DATABASE_ECHO=False

PROXY=""
PROXY_ENABLED=False

JWT_VERIFY_SIGNATURE=False
TIMEZONE=Asia/Shanghai
```

新部署建议分别配置随机的 `SESSION_SECRET_KEY` 与 `ENCRYPTION_KEY`；留空时使用原有 `SECRET_KEY`。已有数据且此前只用 `SECRET_KEY` 时，`ENCRYPTION_KEY` 应沿用原值，避免历史 Token 无法解密。

生产启动会拒绝默认、示例或不足 32 字符的 Session 密钥。用 `python -c "import secrets; print(secrets.token_urlsafe(48))"` 生成随机值，分别填写会话与加密密钥。首次初始化必须显式填写至少 12 字符的独立管理员密码；不要直接使用上面的空配置。仅本地开发可设置 `DEBUG=True` 使用调试密钥。

### 5. 初始化数据库

```bash
python init_db.py
```

该命令会创建 SQLite 数据库的父目录、建表，并在尚无 `initialized` 标记时补齐缺失的默认设置。已有该标记时会跳过默认数据插入；已有管理员密码和设置都会保留。长密码与登录服务使用相同的哈希入口。应用启动时也会自动建表、迁移并初始化缺失的管理员密码，因此全新部署也可直接启动应用。

### 6. 启动应用

```bash
# 开发模式（自动重载）
python -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8008

# 或直接运行
python -m app.main
```

### 7. 访问应用

- 用户兑换页面：`http://localhost:8008/`
- 管理员登录页面：`http://localhost:8008/login`
- 管理员控制台：`http://localhost:8008/admin`
- 福利车位管理页面：`http://localhost:8008/admin/welfare`

默认登录方式：
- 登录页只需要输入管理员密码
- 首次密码：初始化时填写的 `ADMIN_PASSWORD`，不再提供默认密码

> 旧数据库若仍使用 `admin123`，先在项目目录运行 `python reset_admin_password.py`，按本机提示两次输入新密码后再启动。工具会撤销已有登录会话，不修改账号 Token 加密密钥。正常的已有密码不会因环境变量变化而被覆盖。

## Docker 部署补充

项目默认推荐使用 Docker 部署。

### 快速启动

```bash
docker compose up -d
```

### 数据持久化

`docker-compose.yml` 默认会挂载：
- `./data:/app/data`
- `./.env:/app/.env`

也就是说：
- 数据库会保存在项目根目录的 `data/` 中
- 容器重建后，数据库不会丢失

### 端口与共享环境变量

Compose 会读取 `.env`，并将 `APP_PORT` 显式传给容器，保证宿主机映射和容器监听端口一致。更改为 `APP_PORT=9008` 后重新执行 `docker compose up -d`，访问地址即为 `http://localhost:9008/`。Dockerfile 直接部署时优先使用平台注入的 `PORT`，其次为 `APP_PORT`，都未设置时使用 `8008`。

`.env` 也可放置镜像选择变量 `IMAGE` 和 Uvicorn 配置 `FORWARDED_ALLOW_IPS` 等部署项。应用读取配置时会忽略这些额外项，`APP_PORT` 等应用字段仍按声明的类型校验。

### 常用命令

```bash
# 查看日志
docker compose logs -f

# 停止并移除容器
docker compose down

# 重建镜像并启动
docker compose up -d --build

# 重新构建镜像（不启动）
docker compose build --no-cache
```

## Zeabur 部署

### 部署方式

Zeabur 部署时直接使用仓库根目录 `Dockerfile` 即可，不使用 `docker-compose.yml`。

当前镜像会自动兼容平台注入的 `PORT`，同时保留本地 / Docker 环境使用 `APP_PORT` 的能力。

### 必填环境变量

至少配置以下变量：

```env
DATABASE_URL=sqlite+aiosqlite:////app/data/team_manage.db
SECRET_KEY=replace-with-a-random-secret
ADMIN_PASSWORD=replace-with-a-strong-password
DEBUG=False
LOG_LEVEL=INFO
```

说明：
- `DATABASE_URL` 需要明确指向 `/app/data/team_manage.db`
- `SECRET_KEY` 用于 Session 签名，必须替换为随机高强度字符串
- `ADMIN_PASSWORD` 是首次启动后的管理员密码
- `DEBUG` 生产环境建议关闭
- `PORT` 通常由 Zeabur 自动注入，不需要手动填写 `APP_PORT`

### 持久化卷

如果继续使用 SQLite，必须为以下目录挂载持久化卷：

```text
/app/data
```

不挂载时，数据库文件仍可在容器内创建，但重启或重部署后数据会丢失。

### 首次启动检查

应用启动时会自动执行：
- 创建数据库目录
- 初始化数据库表
- 执行自动迁移
- 初始化管理员密码
- 启动定时任务

部署完成后建议按以下顺序检查：

1. 查看启动日志，确认没有数据库初始化或迁移报错
2. 访问 `/health`，确认返回 HTTP 200 和 `{"status":"healthy"}`
3. 打开 `/login`，确认页面可以正常加载
4. 重启服务后再次检查数据是否仍然存在

数据库、迁移或管理员密码初始化失败时，应用会停止启动。`/health` 会执行数据库查询，无法连接数据库时返回 HTTP 503 和 `{"status":"unhealthy"}`；定时任务的实际执行情况仍需查看日志。

### 单实例要求

Zeabur 上建议保持单实例运行。

原因：
- 当前项目默认使用 SQLite，不适合多实例并发写入
- 应用启动时会注册 APScheduler 定时任务，多实例会导致重复执行

### 常见问题

1. 健康检查失败
   - 先检查日志里是否有数据库初始化异常
   - 再确认服务是否监听 Zeabur 注入的 `PORT`
   - 即使 `/health` 正常，也仍需继续检查初始化日志和登录页

2. 数据重部署后丢失
   - 检查是否已经为 `/app/data` 挂载持久化卷
   - 检查 `DATABASE_URL` 是否仍指向 `/app/data/team_manage.db`

3. 页面可访问但功能异常
   - 不要只看端口是否打开
   - 还需要确认启动日志中的初始化流程已经完成

## 配置说明

### 安全配置

生产环境部署前，至少确认以下配置：

1. `SECRET_KEY`
   - 用于 Session 签名
   - 请改成随机高强度字符串

2. `ADMIN_PASSWORD`
   - 管理员初始密码
   - 首次登录后请立即修改

3. `DEBUG`
   - 生产环境建议设置为 `False`

### 数据库配置

默认使用 SQLite：

```env
DATABASE_URL="sqlite+aiosqlite:///./team_manage.db"
```

Docker Compose 环境下会被 `docker-compose.yml` 覆盖为：

```env
DATABASE_URL=sqlite+aiosqlite:////app/data/team_manage.db
```

Zeabur 部署时也建议显式配置为同一路径，并将 `/app/data` 挂载为持久化卷。

### 代理配置

如果需要通过代理访问系统服务端出站请求，可在系统设置中配置全局代理。未配置独立代理的 Team 和 Webhook 请求使用此配置。

支持格式：
- HTTP：`http://proxy.example.com:8080`
- HTTPS：`https://proxy.example.com:8443`
- SOCKS5：`socks5://proxy.example.com:1080`
- SOCKS5H：`socks5h://proxy.example.com:1080`

上游 HTTPS 请求默认校验证书。使用自行签发证书的代理时，将受信 CA 的 PEM 文件挂载到容器，并设置 `UPSTREAM_CA_FILE=/app/certs/trusted-ca.pem`；未配置时使用默认信任库。证书错误会返回连接失败，不会自动关闭校验。

### 同邮箱 Team 代理

在常规池或福利池的任意 Team 操作区点击“代理配置”，弹窗显示邮箱及同邮箱 Team 数量。填写并保存后，常规池与福利池中同邮箱的全部 Team 同步使用该代理；后来导入的同邮箱 Team 也会沿用，其他邮箱不受影响。邮箱比较与指纹一致，忽略首尾空白及大小写，原邮箱显示不变。支持上述四种代理协议；同步、兑换邀请、成员管理、设备验证、RT/ST 刷新及编辑补齐 Token 均使用该配置。首次导入和 OAuth 没有 Team 上下文，继续使用全局代理。

已有同邮箱代理时，弹窗只显示脱敏地址，密码输入保持空白；直接空保存会保留原组配置。首次配置空保存会提示填写地址。“恢复全局代理”会明确清除同邮箱全部 Team 的配置：全局启用则继承，全局关闭则直连。已配置的邮箱代理不受全局开关影响；连接失败会报错，不会自动改用全局或直连。

同邮箱 Team 共用代理和原有随机指纹，但 HTTP 会话继续按 Team 隔离。修改或清除后，各 Team 下次请求才更新自己的会话；重复保存相同有效地址不重建会话。修改全局代理不重建使用邮箱代理的会话。

继续用现有加密服务和 `teams.proxy_url_encrypted` 列，不增加邮箱映射表。历史同邮箱记录若存有不同代理，读取最小 ID 的已配置记录；显式保存时在一个事务内统一全组，空编辑不会修改历史值。删除或移走最早配置来源时，配置会留给旧组的其余 Team。编辑邮箱切换账号后加入目标邮箱组的配置；目标组未配置则继承全局，不把旧组代理带过去。只改邮箱大小写或首尾空白仍视作同一组。

### 反向代理与登录限流

登录、API Key、兑换和公开质保接口使用共享数据库限流，计数在进程重启后保留。来源取自 `request.client.host`，IPv6 按 `/64` 聚合。Uvicorn 仅在请求来自可信代理时解析 `X-Forwarded-For`；应用不会自行信任这个头，因此直接请求更换该头无法绕过限流。阈值、升级要求和边界见[防爆破说明](bruteforce-protection-2026-12-01.md)。

Docker Compose 可在 `.env` 中指定代理连接到应用时使用的来源 IP 或网段：

```env
FORWARDED_ALLOW_IPS=192.0.2.10
```

将示例地址替换为实际代理地址，多个地址用逗号分隔，然后重新创建容器。默认只信任 `127.0.0.1`；如果代理运行在另一个容器，需填写它在容器网络中的来源地址或受控网段，否则经该代理的用户会共用一个限流计数。

本地直接运行 Uvicorn 时，可显式指定：

```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 8008 --proxy-headers --forwarded-allow-ips "192.0.2.10"
```

代理应覆盖客户端提供的转发头，并限制应用端口只能由可信代理访问。不要在公网可直连的应用上设置 `FORWARDED_ALLOW_IPS=*`，否则任意客户端都能伪造来源地址。

## 管理员操作流程

### 1. 登录后台
- 打开 `http://localhost:8008/login`
- 输入管理员密码登录
- 登录后进入 `/admin`

### 2. 导入 Team 账号
- 点击“导入 Team”
- 单个导入支持：
  - 一键获取 Token（授权链接 → 粘贴回调 → 自动解析）
  - 手动填写已有 Token
- 批量导入支持：
  - JSON 文件导入
  - 粘贴文本批量解析

### 3. 管理 Team
- 查看 Team 状态、剩余席位、成员列表
- 管理成员邀请、删除成员、设备身份验证
- 区分常规池与福利池运营

常规池内，质保兑换码与普通兑换码共用所有可用 Team，无需预先开启 Team 质保席位。历史席位标记不再影响分配，自动选车和手动选车使用同一可用范围；福利池仍独立运营。兑换码自身的质保时长、售后换车、续期和到期处理继续生效。

没有可用 Team 或您已加入所有候选时，系统会提示稍后重试或更换 Team，兑换码不会被消耗。

### 4. 生成与维护兑换码
- 批量生成兑换码
- 修改质保天数
- 导出结果
- 扫描并清理无效兑换码

### 5. 查看使用记录与售后信息
- 按邮箱、兑换码、Team ID、日期筛选
- 查询用户历史兑换记录
- 在需要时撤回邀请或排查售后问题

### 6. 系统设置
- 配置代理、浏览器指纹、日志级别
- 设置 Token 预刷新和 Team 自动同步
- 配置库存预警 Webhook
- 配置 Team 导入规则
- 设置公告与系统主题

### 指纹配置

在“系统中心 → 运行与网络 → 指纹配置”选择使用方式并保存，下次 ChatGPT 或 Token 请求生效。未配置的旧库保持 `chrome110`。网络出口默认继承全局代理，已配置的邮箱组使用共用出口；Webhook 不使用浏览器指纹。

- **固定浏览器预设**：所有账号使用所选预设，提供 `chrome110`、`chrome124`、`chrome136`、`firefox135`、`safari184`。
- **按账号随机生成并固定复用**：首次启用时保存随机种子，按邮箱派生 chrome136 的 TLS 扩展顺序，实际改变 ClientHello。相同邮箱下的多个 Team 共用指纹；Token 刷新、服务重启、重复保存及切回随机模式均复用原分配，不会每次请求更换。不同邮箱不承诺绝对唯一。

随机模式下，只带 RT/ST 且尚未识别邮箱的首次授权或刷新先使用默认 `chrome110`；识别邮箱后使用账号指纹。固定模式始终使用所选预设。配置变更只在账号下次调用时替换指纹变化的 HTTP 会话，相同配置不会重建会话。

配置与种子以原子 JSON 存于 `settings` 表的 `browser_fingerprint_config` 项中，无需修改旧 Team 数据。部署需安装 `requirements.txt` 固定的 `curl-cffi==0.17.0`，它与本轮实际 TLS 验证一致；升级该库时需重新验证扩展列表。保留数据库即可在重启后复用原分配，删除配置或重建数据库会失去随机种子。

浏览器预设仅影响 HTTP/TLS 请求特征，不会运行浏览器页面或 JavaScript；随机模式也不代表完整设备指纹，无法保证账号不会受到上游限制。本轮保留现有预设、随机种子与分配算法，修正了请求头与预设冲突、刷新分支不一致等问题。

同邮箱的远端请求在当前进程内串行执行，遇到 `429` 或带 `Retry-After` 的 `503` 按上游要求冷却；无有效等待时间时默认 60 秒。验证页/HTML 响应至少暂停 30 分钟（上游要求更长则以其为准）并提示人工检查；重定向停止跟随并暂停 5 分钟。网络故障或无效 JSON 不会被当作成功，重试耗尽后暂停 60 秒。冷却期间 Token 刷新和业务请求共用限制，清理 HTTP Session 不解除冷却。冷却仅保存在内存中，重启会丢失，多进程/多实例之间不共享；当前应按单进程、单实例运行，不应通过重启或切换出口反复重试。

临时故障不累计账号失效次数。明确拒绝的邀请会释放本次预留席位，保留未使用的兑换码；超时、服务端错误或响应损坏导致邀请结果不明时，仍保留待核对占位，避免重复发出。遇到验证页请在正常浏览器检查账号状态，系统不会尝试绕过验证。更新代码并重启应用后生效，无需修改数据库结构或重新分配指纹。

## 用户操作流程

### 1. 访问兑换页面
- 打开 `http://localhost:8008/`

### 2. 输入邮箱与兑换码
- 填写 ChatGPT 注册邮箱
- 输入兑换码

### 3. 完成兑换
- 系统自动验证兑换码
- 自动匹配可用 Team 并发送邀请邮件

### 4. 接受邀请
- 在邮箱中查收 ChatGPT Team 邀请
- 点击邮件中的链接加入 Team

### 5. 质保查询
- 在兑换页切换到“质保查询”
- 同时输入原兑换邮箱和兑换码查询，仅显示匹配的记录
- 若符合条件，可按系统指引进行重兑

## 兼容性说明

在较新的 FastAPI / Starlette 环境中，如果模板调用仍使用旧版 `TemplateResponse` 签名，访问页面时可能报错：

```text
TypeError: unhashable type: 'dict'
```

当前仓库已经统一改成新版签名：

```python
templates.TemplateResponse(request, template_name, context)
```

如果你之前部署的是旧版本，请先更新代码后再部署。

## 故障排查

### 数据库初始化失败

先查看异常日志，确认失败发生在数据库连接、迁移还是管理员密码初始化。核对实际生效的 `DATABASE_URL`、数据库目录写权限和磁盘空间；Docker 还需确认 `./data` 已挂载到 `/app/data`。修正对应原因后重新启动。

数据库目录会自动创建，管理员密码初始化失败会阻止应用启动。不要通过删除现有数据库来处理一般初始化错误，这会丢失 Team、兑换码和设置。`ADMIN_PASSWORD` 仅用于创建缺失的管理员密码；修改该变量不会覆盖已有密码。

### 无法访问 ChatGPT 接口

建议依次检查：
1. 网络连接是否正常
2. 代理配置是否正确
3. Access Token 是否有效
4. 日志中是否有明显错误提示

### 导入 Team 失败

建议依次检查：
1. Token 格式是否正确
2. Token 是否已过期
3. 该账号是否具备对应 Team 管理权限
4. Account ID / 邮箱是否匹配

### 页面打不开或样式异常

建议依次检查：
1. 容器 / 本地服务是否正常启动
2. `APP_PORT` 是否与访问端口一致
3. 浏览器缓存是否需要刷新
4. 是否使用了旧版本静态资源

## 相关文档

- [主 README](../README.md)
- [库存预警 Webhook 与自动导入对接文档](../integration_docs.md)
- [环境变量示例](../.env.example)
- [Docker Compose 配置](../docker-compose.yml)
- [Dockerfile](../Dockerfile)
