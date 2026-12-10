# 微信公众号文章爬取与管理系统

本项目实现对微信公众号文章的自动化爬取、存储与管理，并提供可视化的 Web 界面进行数据浏览和操作。

核心采集基于**微信读书 Web 接口**：自动读取微信读书书架中的公众号，定时增量同步并自动补历史，中断/风控后可续爬。支持两种运行方式：

- **打包应用（推荐）**：`微信公众号.app`（内嵌 Python 运行时），双击即用，目标机器无需安装 Python/依赖
- **源码调试**：`python3 main.py`

## 主要功能

- **自动化爬虫**：自动批量抓取微信读书书架内公众号的文章信息，支持断点续爬。
- **数据存储**：文章、账号信息存入 MySQL（Docker 容器），支持补历史断点与本轮进度续传。
- **Web 管理界面**：基于 Flask 的前端页面，支持文章的筛选、收藏、已读标记等操作。
- **桌面悬浮窗**：罗小黑头像常驻桌面右下角，循环播放奔跑动画，可拖动，支持同步状态与通知。
- **风控自愈**：触发 -2014 人机校验后自动打开微信读书并导航弹校验；窗口可见时自动识图作答，最小化时发系统通知转人工，验证通过自动续爬。
- **数据库自动备份**：每小时备份，保留最近 10 份。

## 系统架构

- `main.py`：主入口，等待 MySQL 就绪后同时启动 Web、同步进程与悬浮窗；含 DB 看门狗与单实例锁。
- `sub/crawl.py`：定时同步进程，调用 `weread_crawler` 把文章写入 MySQL；含风控退避、延后重试、后台通知策略。
- `sub/server.py`：Flask Web 服务，提供 `/data` 数据接口和前端页面。
- `sub/floating.py`：桌面悬浮头像（状态、右键菜单、通知）。
- `sub/config.py`：Web 与 MySQL 连接配置（复用统一配置源注入）。
- `sub/weread_ui.py` / `sub/ax_helper.py` / `sub/captcha_solver.py`：微信读书客户端自动导航、截图与验证码自动作答（支持 DeepSeek / Ollama / 人工三种视觉模式）。
- `weread_crawler/`：采集核心模块（`config.py` 配置源、`session.py` 登录态、`api.py` 接口、`crawler.py` 增量/补历史抓取、`store.py` 工厂、`mysql_store.py` MySQL 存储、`backup.py` 定时备份、`qr_window.py` 居中扫码窗口）。
- `build_app.sh`：打包自包含 `.app` 与 DMG 安装盘（内嵌 python-build-standalone 运行时，自签证书保持 TCC 权限稳定）。
- `sync_wx_yaml.sh`：把项目 `.env` 转换为随包配置模板 `conf/wx.default.yaml`（`*_API_KEY` 自动置空）。
- `conf/wx.default.yaml`：首次启动生成 `~/.wechat_crawler/conf/wx.yaml` 的模板；已存在则不覆盖。
- `images/`：项目相关的界面截图或示意图。

## 依赖项

### 系统依赖

| 依赖 | 用途 | 必需 |
| --- | --- | --- |
| macOS 12+（arm64） | 运行环境；打包版内嵌 arm64 Python 3.12 运行时 | 是 |
| Docker | 运行 MySQL 容器 `crawl-wechat-mysql`（映射 127.0.0.1:37189，程序自动拉起） | 是 |
| 微信读书 macOS 客户端 | 触发/完成人机校验（扫码登录、验证码弹窗） | 触发风控时需要 |
| 辅助功能 + 屏幕录制权限 | 自动导航点击、验证码截图识别（首次启动引导授权） | 自动过验证码需要 |
| DeepSeek API Key 或本机 Ollama（qwen3-vl:4b） | 验证码识图自动作答；不配置则选图转人工 | 否 |

### Python 依赖（requirements.txt）

| 包 | 用途 |
| --- | --- |
| flask / flask_cors / flask_socketio | Web 管理界面与实时状态推送 |
| pymysql + cryptography | MySQL 存储与认证握手 |
| requests / curl_cffi | 微信读书接口请求（curl_cffi 提供浏览器 TLS 指纹） |
| python-dotenv | 调试模式读取项目 `.env` |
| qrcode / pillow | 居中扫码窗口二维码绘制；验证码图片压缩（800px/JPEG75） |
| pyobjc-framework-Cocoa / Quartz / ApplicationServices | 悬浮头像窗口、窗口枚举截图（Quartz）、AX 自动点击（Accessibility） |

打包版（`微信公众号.app`）已把上述运行时与依赖全部内嵌，目标机器无需安装 Python/pip；源码调试需 `python3 -m pip install -r requirements.txt`。

## 部分界面预览

![公众号管理](images/accounts.png)

![文章列表](images/articles.png)

## 配置源（wx.yaml）

运行时唯一配置源是 **`~/.wechat_crawler/conf/wx.yaml`**：

- **首次安装启动**：应用自动从随包模板 `conf/wx.default.yaml` 生成 `wx.yaml`；
- **多次安装/升级**：已存在的 `wx.yaml` **绝不覆盖**，保留用户改动；
- **开发调试**（源码 `python3 main.py`）：项目 `.env` 优先，`wx.yaml` 仅补缺失项；
- **密钥**：模板中所有 `*_API_KEY` 留空占位（明文密钥不落盘），安装后手动填入 `wx.yaml`；不填则验证码识图自动转人工。

修改 `wx.yaml` 后重启应用生效。改动模板源用：

```bash
./sync_wx_yaml.sh   # 项目 .env -> conf/wx.default.yaml
```

### 主要配置项

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| DB_HOST | 127.0.0.1 | MySQL 地址 |
| DB_PORT | 37189 | Docker 映射端口 |
| DB_USER / DB_PASSWORD | root / wechat123 | MySQL 凭据 |
| QUERY_DB | wechat_query | 业务数据库 |
| WEREAD_STORE | mysql | 改成 `sqlite` 可切回本地单文件库 |
| SYNC_INTERVAL | 600 | 定时同步间隔（秒） |
| WEREAD_DONE_SYNC_INTERVAL | 3600 | 全部历史补完后，每轮全量轮扫的间隔（秒） |
| WEREAD_MAX_PAGES | 0 | 0 表示一直翻到最后一页 |
| WEREAD_FULL | 1 | 补历史；补完后自动转增量 |
| WEREAD_WITH_CONTENT | 0 | 1 才抓取正文 |
| WEREAD_MAX_NEW | 0 | 0 表示不限新增篇数 |
| RISK_RETRY_INTERVAL | 180 | 风控后自动重试间隔（秒） |
| WEREAD_AUTO_NAVIGATE | 1 | 风控后自动导航到校验入口（需辅助功能授权） |
| WEREAD_AUTO_CAPTCHA | 1 | 校验弹窗自动作答（窗口可见时） |
| WEREAD_VISION_PROVIDER | deepseek | 视觉识别模式：`deepseek` / `ollama` / `manual` |
| WEREAD_VISION_API_KEY / BASE_URL / MODEL | — / api.deepseek.com/v1 / deepseek-flash | 云端 OpenAI 兼容接口；API_KEY 需手动填写 |
| WEREAD_OLLAMA_BASE_URL / MODEL | http://127.0.0.1:11434/v1 / qwen3-vl:4b | 本机 Ollama 视觉模型 |
| WEREAD_OLLAMA_TIMEOUT | 180 | Ollama 读超时（秒）；识别调用上限为云端 3 倍 |
| WEREAD_OLLAMA_THINKING | 0 | Qwen3 思考输出开关；`default` 不发送该参数 |
| WEREAD_USE_APP_API | 0 | 1 = 优先 App 端接口，失败回退 Web 端 |
| WEREAD_LINK_WORKERS | 20 | 入库前并发预取文章真实链接的线程数 |
| WEREAD_LINK_REPAIR_BATCH | 200 | 同步结束后每批补录旧文章链接条数，0 不补 |
| WEREAD_BACKUP_DIR | ~/.wechat_crawler/data | 数据库备份目录 |
| WEREAD_BACKUP_INTERVAL / MAX_KEEP | 3600 / 10 | 备份周期与保留份数 |

## 安装使用（打包应用）

1. 前置要求：本机安装并启动 Docker（MySQL 容器自动拉起）；首次运行右键 → 打开绕过 Gatekeeper。
2. 把「微信公众号.app」拖入「应用程序」（或直接运行 DMG 内应用）。
3. 首次启动按通知引导完成授权：
   - 系统设置 → 隐私与安全性 → **辅助功能**（自动点击验证码）
   - 系统设置 → 隐私与安全性 → **屏幕录制**（截图识别）
4. 微信读书首次使用需扫码登录（程序会弹居中二维码窗口）。
5. 如需识图自动作答，编辑 `~/.wechat_crawler/conf/wx.yaml` 填入 `WEREAD_VISION_API_KEY`（或改用本机 Ollama），重启应用。
6. 打开 <http://127.0.0.1:13001> 浏览数据；悬浮罗小黑支持立即同步/打开页面/退出。

### 构建安装包

```bash
./build_app.sh    # 产出 dist/微信公众号.dmg（arm64）
```

### 一键发布 GitHub Release

先安装并登录 GitHub CLI（`gh auth login`），然后执行：

```bash
./release.sh                                              # 自动递增补丁版本并发布
./release.sh v1.2.0 "修复多选题验证码，优化同步与链接补录"  # 指定版本和修改摘要
./release.sh -m "本次发布说明" --draft                      # 先发草稿，确认后再公开
./release.sh --dry-run                                    # 只检查，不提交/构建/发布
```

脚本会依次完成：敏感文件与 Python 语法检查、提交未忽略的改动、构建并校验带版本号的 DMG、推送分支和标签、创建 GitHub Release。Release Notes 自动包含提交记录、文件变更统计、安装说明及 DMG 的 SHA-256。发布只生成安装包，不会覆盖或重启 `/Applications` 中正在运行的应用。

## 开发调试（源码运行）

```bash
python3 -m pip install -r requirements.txt
python3 -m weread_crawler login   # 首次扫码，登录态自动续期
python3 main.py
```

调试模式配置优先级：项目 `.env` > `~/.wechat_crawler/conf/wx.yaml`。

命令行工具（同样适用于打包版内嵌运行时）：

```bash
python3 -m weread_crawler accounts              # 列书架公众号（自动补全名称）
python3 -m weread_crawler accounts --no-resolve # 只列 ID，秒出
python3 -m weread_crawler crawl --account 字节 --max-pages 2   # 手动增量
python3 -m weread_crawler crawl --full --max-pages 0           # 补历史到最后一页
python3 -m weread_crawler export --format json,csv,md          # 导出
```

## 桌面悬浮头像

启动后桌面右下角出现悬浮的罗小黑（黑猫），默认只显示头像和状态点：

- 循环播放奔跑动画（`assets/luo_xiaohei_sprite.png` 12 帧透明化处理）
- 鼠标悬停展开三个玻璃质感圆形按钮：打开 Web 页面 / 立即同步 / 退出，移开自动收起
- 状态点颜色：灰色空闲、黄色同步中、绿色完成、红色失败
- 可拖动；右键菜单同功能；同步完成/失败弹系统通知

非 macOS 环境不支持该悬浮窗。

## 数据存储与 Web

- MySQL：Docker 容器 `crawl-wechat-mysql`，映射 `127.0.0.1:37189`，库 `wechat_query`
- `article_info`：文章数据（`uk_aid`、`uk_link` 双唯一键去重），Web 列表直接读取
- `weread_accounts`：公众号信息与补历史断点（`backfilled` / `backfill_offset`）
- `weread_sync_state`：本轮同步起始时间，风控中断后重启续传
- Web 接口：`/`（页面）、`/data`（列表数据）、`/health`（健康检查，端口 13001）

| 内容 | 位置 |
| --- | --- |
| MySQL 数据 | `~/.wechat_crawler/mysql`（容器卷） |
| 运行时配置 | `~/.wechat_crawler/conf/wx.yaml` |
| 数据库备份 | `~/.wechat_crawler/data`（每小时，保留 10 份） |
| 运行日志 | `~/.wechat_crawler/logs/app.log`（打包版） |
| 失效账号记账 | `~/.wechat_crawler/logs/dead_accounts.log` |
| 登录态 | `~/.config/weread-crawler/session.json`（权限 0600） |
| 导出目录 | `data/export/`（可用 `--out` 指定） |

容器管理：`docker ps` / `docker logs -f crawl-wechat-mysql`；程序启动与运行期看门狗会自动拉起断开的 MySQL 容器。

## 同步与风控行为

- 首次同步按「最新 → 更早」补全所有公众号历史，补完自动转增量；进度落盘，重启从断点继续。
- **全部公众号历史补完后**，自动转入每小时一次的全量轮扫（`WEREAD_DONE_SYNC_INTERVAL`，默认 3600 秒），持续捕捉新文章。
- 每页返回 20 个推送组（可能 40~50 篇）；请求限速并带随机抖动与偶发「干扰行为」，模拟人类节奏。
- 列表请求遇网络错误、5xx、429 自动退避重试（最多 4 次）；单个账号异常跳过不阻塞整轮。
- 触发风控（-2014 需人机校验）后：
  - 暂停所有请求，自动打开微信读书（不抢焦点、不弹回最小化窗口）；
  - **窗口可见**：自动导航到校验弹窗并识图作答（每轮间隔 5~10s；第 11 轮起每 10 轮强制自检，连续两次异常停止盲答）；
  - **窗口最小化**：发 macOS 系统通知提醒手动打开窗口完成验证，期间每 15s 检测窗口，恢复可见立即自动继续；绝不自动弹回窗口、不移动鼠标；
  - 校验通过后指数退避冷却（最长 5 分钟）再恢复请求；反复失败的账号临时延后，先处理其他公众号。
- 已完成的公众号记录在本轮进度里，重试或重启后自动跳过，从被中断处继续。
- 书架中「已迁移/已注销/已冻结」的失效条目自动跳过并记账到 `dead_accounts.log`。

## 说明

- 微信读书没有公开 API，登录态通过扫码获得；首次或失效时扫一次码，之后自动续期。
- 请控制抓取频率，仅用于个人学习与备份。

如有问题请联系作者。
