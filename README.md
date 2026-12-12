# Speed 开播监控

监控 IShowSpeed（YouTube `@IShowSpeed`）有没有开播，一开播立刻发到你的**微信 + 邮箱**。
支持同时盯多个主播，只在一场直播**刚开始**时推一次，不会刷屏。

零第三方依赖，只要 Python 3.8+，没有 API Key 也能量。

---

## 它是怎么判断"开播"的

请求 `https://www.youtube.com/@IShowSpeed/live` 这个页面：

- 正在直播 → 页面的 canonical 链接指向 `watch?v=xxxxxxxxxxx`（真实直播视频）
- 没直播 → canonical 指向 `channel/UCxxxx`（频道主页）

两种结果的页面结构完全不同，判断非常确定，也不需要 YouTube API 配额。
程序把"上次已通知的 video_id"记到 `state.json`，所以同一场直播只会响一次；下播后再开新的一场，会重新通知。

---

## 文件清单

| 文件 | 用处 |
| --- | --- |
| `speed_monitor.py` | 主程序（检测 + 推送） |
| `.env.example` | 配置模板，复制成 `.env` 再填 |
| `.github/workflows/check-live.yml` | 云端方案 A：GitHub Actions 定时运行 |
| `Dockerfile` / `docker-compose.yml` | 云端方案 B：服务器上常驻 |

---

## 第一步：本机先跑通（1 分钟）

```powershell
cd C:\Users\CAREY\Doubao\chats\2026-12-12\new-chat-10
python speed_monitor.py --once --dry-run
```

正常会打印类似：

```
[2026-12-12 21:57:52] 使用代理 http://127.0.0.1:7897
[2026-12-12 21:57:52] @IShowSpeed 正在直播：xTBW50s9SxM | irl stream in China
```

`--dry-run` = 只检测不发送，先用它确认能连上 YouTube。**国内直连 YouTube 必须挂代理**，程序会自动读取你 Windows 的系统代理（Clash 的 127.0.0.1:7897 已在用）；也可以手动指定 `$env:HTTPS_PROXY="http://127.0.0.1:7897"`。

---

## 第二步：配好通知通道

先测通道通不通，再谈上云：

```powershell
Copy-Item .env.example .env
notepad .env      # 填完保存
```

> 程序读的是环境变量。本机临时测试可以 `Get-Content .env | ForEach-Object { if ($_ -match '^([^#=]+)=(.*)$') { Set-Item "env:$($Matches[1])" $Matches[2].Trim() } }` 一次性导入，或者直接手工 `$env:SERVERCHAN_KEY="..."`。

### 微信（推荐 Server酱，最直达）

1. 打开 `sct.ftqq.com`，用微信扫码登录
2. 复制页面上的 **SendKey**（形如 `SCT123456Txxxx`）
3. 填进 `SERVERCHAN_KEY=`
4. 微信会收到一条"服务号"消息，点进去确认关注即可

PushPlus（`pushplus.plus` 扫码登录 → 复制 token）是备选，两者都填也没问题，会同时推。

### 邮箱（以 QQ 邮箱为例）

1. QQ 邮箱网页版 → 设置 → 账号 → 开启 **IMAP/SMTP 服务**
2. 按提示发短信，拿到 16 位**授权码**（不是 QQ 密码）
3. 填：`SMTP_HOST=smtp.qq.com`、`SMTP_PORT=465`、`SMTP_USER=你的QQ邮箱`、`SMTP_PASS=授权码`、`MAIL_TO=收件邮箱`

### 验证

```powershell
python speed_monitor.py --test-notify
```

看到 `✓ 邮箱: 已发送至 ...` 和 `✓ Server酱: {"code":0...}` 就成了。

---

## 第三步：放到云端（不用开电脑）

### 方案 A：GitHub Actions（推荐，免费、无需服务器）

GitHub 的机器在境外，访问 YouTube 不需要代理，这是最省心的一条路。

1. 注册/登录 GitHub，新建一个**私有**仓库，比如 `speed-live-monitor`
2. 把本文件夹里全部内容传上去（网页拖拽上传，或 `git push`）
3. 仓库 → **Settings → Secrets and variables → Actions → New repository secret**，逐个添加：
   `SMTP_HOST`、`SMTP_PORT`、`SMTP_USER`、`SMTP_PASS`、`MAIL_TO`、`SERVERCHAN_KEY`（或 `PUSHPLUS_TOKEN` / `WECOM_WEBHOOK`）
4. 同页切到 **Variables** 标签，加一个 `CHANNEL_HANDLE`，值 `@IShowSpeed`
5. 仓库 → **Actions** → 左侧 `Speed 开播监控` → 右侧 **Run workflow** 手动跑一次，看日志
6. 跑通后它自己每 5 分钟检查一遍

注意事项：

- GitHub 的定时任务**最小粒度 5 分钟**，且高峰期常延迟几分钟，所以通知会比真实开播晚大概 0–15 分钟
- 仓库连续 60 天没有任何提交，GitHub 会自动停掉定时任务 —— 这个 workflow 每次检测都会把 `state.json` 提交回去，算是自动保活
- 私有仓库的 Actions 每月有免费额度（2000 分钟），每 5 分钟跑一次、每次十几秒，一个月约 100 多分钟，够用

### 方案 B：境外 VPS + Docker（延迟最低，约 90 秒）

有一台**境外**服务器（阿里云香港/腾讯云轻量/搬瓦工都行）时：

```bash
docker compose up -d --build
docker compose logs -f      # 看实时日志
```

想改轮询间隔，改 `docker-compose.yml` 里的 `POLL_INTERVAL`（建议 60–120 秒）。
不用 Docker 也可以 `nohup python3 speed_monitor.py --loop &`，或者配个 systemd 服务开机自启。

> ⚠️ 千万别放在**中国大陆**的服务器上，YouTube 直连不通；GitHub Actions 和境外机器都可以。

---

## 常用命令

```powershell
python speed_monitor.py --once                      # 检查一次（cron / Actions 用）
python speed_monitor.py --loop --interval 90        # 常驻，每 90 秒
python speed_monitor.py --dry-run                   # 只检测，不发通知
python speed_monitor.py --test-notify               # 测试通道
python speed_monitor.py --handle "@IShowSpeed,@MrBeast"   # 同时盯多个
```

---

## 已知限制

- **抓的是公开页面**，YouTube 改版可能让正则失配。真失效时表现为一直"未开播"，看一眼日志里的 canonical 就知道。想更稳可以换 YouTube Data API v3（免费配额 1 万单位/天，每 2 分钟查一次约用 1400 单位），代码里 `detect()` 换个实现即可。
- **只报"开播"这一刻**，不报"下播"，不做直播中的重复提醒。
- 开播不到 5 分钟就结束的短直播，Actions 方案可能整个错过；对 Speed 这种动辄几小时的直播没影响。
- 标题里如果带 emoji 或特殊字符，个别老版本邮箱客户端显示会乱码，正文链接不受影响。