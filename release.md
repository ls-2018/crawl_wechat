# 发布指南

本文档对应项目内的一键发布脚本 [release.sh](release.sh)。发布产物为 **Apple Silicon（arm64）macOS 12+** 的 DMG 安装包，不发布 Intel 版本，也不包含 Docker/MySQL。

## 1. 发布前准备

只需在首次发布或更换电脑时检查：

```bash
# GitHub CLI 已安装并登录，需要有仓库 release 权限
gh auth status

# Git 远端可用，当前分支已设置上游
git remote -v
git status

# 固定代码签名证书存在（保持 TCC 辅助功能/屏幕录制授权稳定）
security find-identity -v -p codesigning | grep WeChatMP-Crawler
```

还需要：

- macOS、`git`、`gh`、`hdiutil`、`shasum`
- 系统 Python 3 和 Pillow，用于生成 App 图标
- 能访问 GitHub；构建时可能需要下载 Python 运行时和 pip 依赖
- 当前分支没有合并冲突，并已同步远端提交

> `WeChatMP-Crawler` 是本机自签证书，不要提交 `.p12`、`.pem`、`.key` 或密码。换电脑发布时需安全迁移该证书；否则构建脚本会尝试创建新证书，系统授权可能需要重新授予。

## 2. 发布前检查

```bash
# 查看待提交内容、自动递增的版本号和发布计划（不提交、不构建、不上传）
./release.sh --dry-run

# 如有远端新提交，先 rebase
git pull --rebase
```

按本次改动完成必要自测，例如：

```bash
python3 -m py_compile weread_crawler/session.py
bash -n build_app.sh release.sh export_mp.sh

# 涉及公众号分组时
python3 wx_mp/group_mp.py --self-test
python3 wx_mp/group_mp.py --dry-run
```

确认工作区没有测试产物、数据库导出、登录态或本地配置。以下文件会被发布脚本拦截：

- `.env`、`wx.yaml`、`session.json`、`credentials.json`
- `*.p12`、`*.pem`、`*.key`
- 默认还禁止提交 `*.csv`、`*.jsonl`、`*.sql`、`*.sqlite`、`*.sqlite3`

数据导出文件只有在明确需要公开时，才使用 `--allow-data`；本地敏感配置没有放行参数。

## 3. 一键发布

### 正式发布

```bash
# 自动在最新版本标签上递增 patch，例如 v1.0.2 -> v1.0.3
./release.sh

# 指定版本和本次发布摘要（推荐）
./release.sh v1.2.0 "新增公众号分组整理，修复登录 Cookie 兼容与权限重复弹窗"

# 命名参数写法
./release.sh --version v1.2.0 --message "本次修改说明"
```

`MESSAGE` 同时用作提交说明和 Release 摘要。版本号必须是 `x.y.z`，可省略 `v` 前缀。

### 草稿或预发布

```bash
# 创建草稿，确认后再到 GitHub 公开
./release.sh v1.2.0 "本次修改说明" --draft

# 标记为 Pre-release，不作为最新正式版
./release.sh v1.2.0 "本次修改说明" --prerelease
```

### 明确允许数据导出文件

```bash
./release.sh v1.2.0 "发布说明" --allow-data
```

此参数只放行 CSV/JSONL/SQL/SQLite 等数据文件，**不会**放行密钥、登录态和本地配置。

## 4. 脚本自动完成的流程

1. `git fetch origin --tags`，检查分支是否落后、是否存在合并冲突。
2. 检查敏感文件和数据导出文件。
3. 对本次改动的 Python 文件做 AST 语法检查，并检查 Shell 脚本语法。
4. 提交所有未被忽略的改动。
5. 执行 [build_app.sh](build_app.sh)，传入：
   - `APP_VERSION=版本号`
   - `APP_BUILD=当前 Git 提交总数`
   - `DMG_PATH=dist/微信公众号-vX.Y.Z-arm64.dmg`
6. 使用固定证书 `WeChatMP-Crawler` 签名；签名失败会中止发布，不会静默退回 ad-hoc。
7. 校验 DMG，计算 SHA-256。
8. 推送分支、创建并推送 annotated tag。
9. 生成 Release Notes：发布摘要、提交记录、文件变更、安装说明、DMG 大小和 SHA-256。
10. 创建或更新 GitHub Release，并上传 DMG。

成功后会输出 Release 地址和本地 DMG 路径。

## 5. 产物与 Release 核对

发布包：

```text
dist/微信公众号-vX.Y.Z-arm64.dmg
```

单独执行 `./build_app.sh` 时，默认产物是 `dist/微信公众号.dmg`，应用版本默认取自脚本中的 `APP_VERSION`；它不会自动创建 Git 标签或 GitHub Release。

发布后检查：

```bash
gh release view vX.Y.Z --web

# 核对本地 DMG 校验值与 Release Notes 中一致
shasum -a 256 "dist/微信公众号-vX.Y.Z-arm64.dmg"
```

Release Notes 中的安装要求：

- Apple Silicon，macOS 12+
- 将「微信公众号.app」拖入「应用程序」
- 首次运行右键选择「打开」
- 按需授予辅助功能、屏幕录制权限
- Docker/MySQL 用于本地数据存储；微信读书首次使用需扫码登录

## 6. 发布脚本不会做的事

- 不会替换或重启 `/Applications/微信公众号.app`
- 不会停止正在运行的爬虫
- 不会清理 `~/.wechat_crawler` 中的配置、登录态、数据库或备份
- 不会提交被 `.gitignore` 忽略的文件，但会提交其他未忽略改动，因此发布前必须查看 `--dry-run` 的文件清单

## 7. 本机升级到刚发布的版本

确认当前没有需要保留的爬取任务后：

```bash
# 先退出正在运行的 app，再安装新包
osascript -e 'quit app "微信公众号"' 2>/dev/null || true
sleep 3

rm -rf "/Applications/微信公众号.app"
cp -R ".appbuild/app/微信公众号.app" /Applications/
open "/Applications/微信公众号.app"

# 健康检查
curl -s http://127.0.0.1:13001/health
```

`.appbuild/app/微信公众号.app` 是最近一次构建的中间产物；如果刚下载的是 Release DMG，则从 DMG 中拖入「应用程序」。

## 8. 失败处理

| 情况 | 处理方式 |
| --- | --- |
| 提示分支落后远端 | `git pull --rebase` 后重新执行发布命令 |
| 提示敏感文件或数据文件 | 将文件移出提交范围或加入 `.gitignore`；只有明确公开数据时才用 `--allow-data` |
| Python/Shell 语法检查失败 | 按报错修复后重跑；尚未构建和推送 |
| 固定证书签名失败 | 确认钥匙串已解锁且存在 `WeChatMP-Crawler`；不要为绕过问题改回 ad-hoc，否则 TCC 权限可能反复失效 |
| 构建失败 | 修正后重跑同一版本；此时尚未推送分支和标签 |
| 构建成功、推送前失败 | 修正 Git/网络问题后重跑同一版本 |
| 标签已存在 | 仅允许同一提交且无未提交改动时续发；否则换新版本号，不要覆盖已有标签 |
| Release 已存在或 DMG 上传中断 | 修复网络后用**同一版本、同一提交**重跑；脚本会更新 Notes 并通过 `--clobber` 覆盖同名 DMG |
| 想撤回发布 | 先在 GitHub 将 Release 改为草稿或删除；不要强推/删除远端标签，除非已确认没有用户依赖该版本 |

查看指定版本的发布状态：

```bash
gh release view vX.Y.Z
gh release list --limit 10
git tag --sort=-v:refname | head
```

## 9. 手动发布（仅在 release.sh 不可用时）

正常情况下优先使用一键脚本。需要手动处理时，顺序不能颠倒：**先构建并验证 DMG，再推送提交和标签，最后创建 Release**。

```bash
VERSION=1.2.3
TAG="v$VERSION"
DMG="dist/微信公众号-$TAG-arm64.dmg"

APP_VERSION="$VERSION" \
APP_BUILD="$(git rev-list --count HEAD)" \
DMG_PATH="$DMG" \
./build_app.sh

hdiutil verify "$DMG"
shasum -a 256 "$DMG"

git push origin main
git tag -a "$TAG" -m "Release $TAG"
git push origin "$TAG"

gh release create "$TAG" "$DMG" \
  --title "微信公众号 $TAG" \
  --notes "Release $TAG"
```

手动命令不会自动生成完整的提交记录、文件变更统计和 SHA-256 Notes；发布后应补齐这些信息。
