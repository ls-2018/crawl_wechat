# 微信公众号文章爬取与管理系统

本项目旨在实现对微信公众号文章的自动化爬取、存储与管理，并提供可视化的Web界面进行数据浏览和操作。

同时提供一套基于**微信读书 Web 接口**的公众号自动采集实现：自动读取微信读书书架中的公众号，由 `main.py` 定时增量同步，也可选用 LaunchAgent 在本机打开「微信读书」App 时触发。

## 主要功能

- **自动化爬虫**：通过模拟请求，自动批量抓取指定微信公众号的文章信息。
- **数据存储**：将抓取到的文章、账号等信息存入本地MySQL数据库，支持断点续爬。
- **Web管理界面**：基于Flask实现的前端页面，支持文章的筛选、收藏、已读标记等操作。
- **桌面悬浮窗**：罗小黑头像在桌面右下角常驻，循环播放奔跑动画，可拖动，支持同步通知。
- **微信读书自动采集**：自动获取微信读书书架里的公众号并增量抓取文章，`main.py` 定时同步。

## 系统架构

- `main.py`：主入口，等待 MySQL 就绪后同时启动 Web 和微信读书同步进程。
- `sub/crawl.py`：定时同步进程，调用 `weread_crawler` 把文章写入 MySQL。
- `sub/server.py`：Flask Web 服务，提供 `/data` 数据接口和前端页面。
- `sub/floating.py`：桌面悬浮头像（状态、右键菜单、通知）。
- `sub/config.py`：Web 与 MySQL 连接配置，支持 `.env`。
- `weread_crawler/`：微信读书公众号自动采集模块（`session.py` 登录态、`api.py` 接口、`crawler.py` 增量抓取、`store.py` 工厂、`mysql_store.py` MySQL 存储、`qr_window.py` 居中扫码窗口）。
- `docker-compose.yml`：Docker MySQL 编排。
- `init.sql`：`article_info`、`weread_accounts` 表结构。
- `images/`：项目相关的界面截图或示意图。

## 部分界面预览

![公众号管理](images/accounts.png)

![文章列表](images/articles.png)

## 快速开始（微信读书 → MySQL → Web）

1. 启动 Docker MySQL：

```bash
docker compose up -d
```

2. 安装依赖：

```bash
python3 -m pip install -r requirements.txt
```

3. 首次扫码登录（登录态会保存，之后自动续期）：

```bash
python3 -m weread_crawler login
```

4. 启动 Web 和自动同步：

```bash
python3 main.py
```

5. 打开 <http://127.0.0.1:13001>

`main.py` 会同时启动：

- Web 服务（13001）
- 微信读书同步进程（启动时立即同步，之后每 `SYNC_INTERVAL` 秒一次）
- 悬浮头像：默认只显示罗小黑头像，鼠标悬停展开三个功能图标

首次同步会按「最新 → 更早」补全所有公众号历史，补完后自动转增量；补抓进度保存在 MySQL 的 `weread_accounts` 表中。

## 桌面悬浮头像

启动 `python3 main.py` 后，桌面右下角会出现一只悬浮的罗小黑（黑猫），默认只显示它和一个状态点：

- 循环播放罗小黑奔跑动画（`assets/luo_xiaohei.gif` 的 12 帧透明化处理后绘制）
- 鼠标移上去，三个玻璃质感的圆形按钮展开在头像四周：
  - 房子图标：打开 Web 页面
  - 循环箭头图标：立即同步
  - 叉号图标：退出
- 移开鼠标后自动收起
- 悬停按钮会放大并亮起琥珀色光晕，底部显示功能名称
- 状态点颜色：灰色空闲、黄色同步中、绿色完成、红色失败

拖动头像可以移动位置；右键菜单保留同样操作（打开 Web 页面、立即同步、退出）。同步完成/失败都会弹系统通知。

非 macOS 环境不支持该悬浮窗，系统通知也可能不可用。

## 数据存储与 Web

- MySQL：`127.0.0.1:13306`，数据库 `wechat_query`
- `article_info`：文章数据，Web 列表直接读取
- `weread_accounts`：公众号信息与断点续抓进度
- `weread_sync_state`：本轮同步的起始时间，用于风控中断后重启续传
- Web 接口：`/`（页面）、`/data`（列表数据）、`/health`（健康检查）
- 查看容器：`docker compose ps`、`docker compose logs -f mysql`
- 停止容器：`docker compose down`（数据保存在 `data/mysql`，不会丢失）

## 微信读书公众号自动采集（新）

不依赖公众号后台，基于微信读书 Web 接口自动采集书架里订阅的公众号文章。

- 自动获取微信读书书架「公众号」分组中的全部订阅
- 自动补全公众号名称
- 按公众号增量翻页、自动去重
- 抓取文章正文（可选只存标题和链接）
- 默认落地 MySQL（Docker），也可用 `WEREAD_STORE=sqlite` 切回本地 SQLite
- 可导出 JSON / CSV / Markdown
- 运行时逐篇输出文章标题、文章链接、累计计数、公众号进度（第几个/总数、剩余数量）、每次请求耗时和缓冲时间
- `main.py` 启动后定时同步；也可选装 LaunchAgent，在本机打开「微信读书」App 时立即触发

### 使用步骤

1. 安装依赖：`pip install -r requirements.txt`
2. 扫码登录（首次或登录态失效时）：

```bash
python3 -m weread_crawler login
```

会在屏幕中央弹出二维码窗口（不打开浏览器），扫码成功后自动保存登录态。

3. 查看订阅的公众号：

```bash
python3 -m weread_crawler accounts              # 自动补全公众号名称
python3 -m weread_crawler accounts --no-resolve # 只列 ID，秒出
```

4. 手动增量抓取：

```bash
python3 -m weread_crawler crawl --account 字节 --max-pages 2
```

5. 导出：

```bash
python3 -m weread_crawler export --format json,csv,md
```

### 全自动运行

推荐直接用 `main.py`：启动后同步进程会立即跑一轮，之后每隔 `SYNC_INTERVAL` 秒（默认 600 秒）同步一次，不需要额外安装。

如果需要「打开微信读书 App 就立即同步」，再安装 LaunchAgent：

```bash
# 安装开机自启 + 常驻监听：检测到微信读书启动就自动同步
python3 -m weread_crawler install-agent

# 查看登录态和抓取进度
python3 -m weread_crawler status

# 卸载监听
python3 -m weread_crawler uninstall-agent
```

自动同步默认参数：每个公众号 1 页、不限新增篇数、翻页间隔 4 秒、公众号之间间隔 2 秒（均带随机抖动）、5 分钟冷却。默认只取每个号的最新一页，且该页全部已入库时立即停止，不会自动翻历史页；使用 `--full --max-pages 0` 后会按**最新文章 → 更早文章**的顺序一直翻到最后一页，补完的号自动转增量。

将 `--max-pages` 设为 `0` 表示一直翻到最后一页；配合 `--full` 可补全历史，补完后会自动标记该号完成，后续同步恢复为增量模式。

按需调整范围：

```bash
# 只同步某个号
python3 -m weread_crawler install-agent --account 字节 --max-pages 2 --max-new 100

# 补历史：一直翻到最后一页，遇到已入库文章也继续；补完后自动转增量
python3 -m weread_crawler install-agent --full --max-pages 0 --max-new 0

# 只存标题和链接，不抓正文
python3 -m weread_crawler install-agent --no-content
```

注意：每页返回 20 个推送组，可能包含 40～50 篇文章；翻页数越大，抓取量越大，建议先用 `--account` 对单个号试跑。

### 数据与文件

| 内容 | 位置 |
| --- | --- |
| MySQL（默认） | Docker `crawl-wechat-mysql`，库 `wechat_query`，表 `article_info` / `weread_accounts` |
| SQLite（可选） | `data/weread.db` |
| 登录态 | `~/.config/weread-crawler/session.json`（权限 0600） |
| 运行日志 | `~/Library/Logs/weread-crawler.log`（LaunchAgent 模式） |
| LaunchAgent（可选） | `~/Library/LaunchAgents/com.local.weread-crawler.plist` |
| 导出目录 | `data/export/`（可用 `--out` 指定） |

### 说明

- 微信读书没有公开 API，登录态通过扫码获得；首次或登录态失效时需要扫一次码，之后会自动续期。
- 微信读书 App 仅作为启动触发器，程序不读取 App 内部数据。
- 文章按发布时间倒序获取：先最新一页，再逐页向更早翻。
- 列表请求遇到网络错误、5xx、429 会自动退避重试（最多 4 次）；同步失败会自动重试 3 轮；翻页进度按号保存，中断后从上次位置继续。
- 请求会限速；如触发风控会停止本轮同步，并自动打开微信读书客户端等待人机校验，之后每 3 分钟自动重试，校验完成后自动续爬。已完成的公众号会记录在本轮进度里，重试或重启程序后会跳过它们，从被中断的公众号继续。
- 请控制抓取频率，仅用于个人学习与备份。

## 配置（.env）

复制 `.env.example` 为 `.env` 后按需修改；不创建则使用默认值。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| DB_HOST | 127.0.0.1 | MySQL 地址 |
| DB_PORT | 13306 | Docker 映射端口 |
| DB_USER | root | MySQL 用户 |
| DB_PASSWORD | wechat123 | MySQL 密码 |
| QUERY_DB | wechat_query | 业务数据库 |
| WEREAD_STORE | mysql | 改成 `sqlite` 可切回 `data/weread.db` |
| SYNC_INTERVAL | 600 | 定时同步间隔（秒） |
| WEREAD_MAX_PAGES | 0 | 0 表示一直翻到最后一页 |
| WEREAD_FULL | 1 | 补历史；补完后自动转增量 |
| WEREAD_WITH_CONTENT | 0 | 1 才抓取正文 |
| WEREAD_MAX_NEW | 0 | 0 表示不限新增篇数 |

修改密码时同时更新 `.env` 与 `docker-compose.yml` 使用的值（compose 会自动读取 `.env`）。

如有问题请联系作者。
