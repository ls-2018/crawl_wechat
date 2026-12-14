# 公众号清单导出 · 操作文档

涉及脚本：

| 文件 | 作用 |
| --- | --- |
| [export_mp.sh](export_mp.sh) | 一键入口（幂等，可反复运行）；`--clean` 恢复系统 |
| [wx_mp/run_hook.sh](wx_mp/run_hook.sh) | lldb 断点抓取本机数据库密钥（密钥缺失/失效时自动调用） |
| [wx_mp/wx_decrypt_export.py](wx_mp/wx_decrypt_export.py) | 用密钥解密微信本地库，导出关注中公众号 |
| [wx_mp/mp_blacklist_sync.py](wx_mp/mp_blacklist_sync.py) | 黑名单入库 + 生成待确认池 |
| [wx_mp/apply_lists.py](wx_mp/apply_lists.py) | 分流清单落库（黑名单）/ 订阅（微信读书）；下次运行 export_mp.sh 自动先执行 |
| [wx_mp/group_mp.py](wx_mp/group_mp.py) | 把书架公众号批量整理到指定分组；支持 dry-run、配置和离线自测 |

## 原理简述

微信 Mac 4.x 本地数据库（contact.db 等）用 SQLCipher 4 加密。导出工具链用 lldb
在副本进程上断点 `CCKeyDerivationPBKDF`，抓到 passphrase 后本地派生密钥、解密
contact.db，精确提取「关注中」的公众号（`local_type=1`，含 gh\_id 与 alias）。

- 全程 macOS 原生，无需 Windows / 第三方 dump 工具
- 原版 `/Applications/WeChat.app` **从不修改**；副本建在 `/private/tmp/WeChatA.app`，用完即删
- 钩子启动的微信副本强制中文界面（`LANG/LC_ALL=zh_CN.UTF-8`）
- 每次运行结束自动清理全部临时产物（副本、解密库、日志），密钥持久保留

## 一、使用

新机器先手动做两件事：登录一次微信桌面版（4.x）；`weread-omni login`
登录微信读书（订阅环节用，凭据存 `~/.config/weread/`）。

然后只有一条命令：

```bash
cd crawl_wechat
./export_mp.sh
```

脚本幂等，自动完成全部环节，已就绪的步骤自动跳过：

1. **环境自检**：Xcode CLT 检查；建 `.venv` 装依赖；生成 `~/.wechat_crawler/conf/wx.yaml`
   骨架（已存在不动）。数据库以配置为准：`WEREAD_STORE: mysql` 才启动/创建 MySQL 容器
   （127.0.0.1:37189，库 `wechat_query`，数据目录 `~/.wechat_crawler/mysql`）；
   `WEREAD_STORE: sqlite` 则跳过 docker，直接读写本地单文件库
   （`WEREAD_CRAWLER_DB` 或 `~/.wechat_crawler/data/weread.db`）
2. **处理上轮分流**：`删除的公众号列表.txt` / `确认的公众号列表.txt` 任一有值时，
   先自动执行 apply_lists（删除→黑名单入库，确认→微信读书订阅并移入「公众号」分组），
   处理完清空这两个文件
3. **密钥**：`~/.wechat_crawler/wx/keys.txt` 缺失时自动跑 lldb 钩子抓取；
   现有密钥解不开（改密码/换账号）时自动重抓一次。弹窗需完成登录/确认
4. **解密导出**：安全退出微信（合并 WAL）→ 解密 contact.db →
   临时清单（`/private/tmp/wx_decrypt/mp_exact_full.tsv`，用完即清，不持久保留）
5. **生成待确认池**：关注中 − 黑名单（`mp_blacklist`）− 书架已有（优先读取
   微信读书实时书架；读取失败才回退爬虫库：mysql `weread_accounts` /
   sqlite `accounts`）→ 直接写 `需要确认的公众号列表.txt`，
   旧池自动备份为 `需要确认的公众号列表.bak.txt`
6. **自动整理分组**：按 `WEREAD_MP_*` 配置把书架公众号移入目标分组；失败只告警，
   不影响清单导出，可从 app 按钮或命令单独重试
7. **清理收尾**：删除副本/解密库/日志，带中文环境重开原版微信

> 凭据不跨机：数据库密钥、weread 登录都必须在新机器重新生成（脚本会自动重抓密钥）。

## 二、产物位置

全部在 `~/.wechat_crawler/wx/`，项目目录不落数据；

运行日志追加记录在 `~/.wechat_crawler/logs/export_mp.log`（含钩子输出；密钥明文
只落 `/private/tmp` 且用后即删，不进持久日志）。

| 文件 | 说明 |
| --- | --- |
| `keys.txt` | passphrase 候选（600 权限，敏感，勿外传） |
| `需要确认的公众号列表.txt` | 待处理池：`名称<TAB>gh_id` |
| `删除的公众号列表.txt` | 手工分流：不再爬取 → 插入 `mp_blacklist` |
| `确认的公众号列表.txt` | 手工分流：微信读书关注 → 同名精确订阅 |
| `处理记录_YYYYmmdd_HHMMSS.txt` | 每轮 apply 的归档 |

## 三、清单分流与落库

1. 打开 `需要确认的公众号列表.txt`，把要处理的行**剪切**到：
   - `删除的公众号列表.txt` —— 不再爬取的号
   - `确认的公众号列表.txt` —— 要订阅到微信读书的号
2. 直接再跑一次 `./export_mp.sh` 即可——开头会自动先处理分流（订阅/入库），
   清空这两个文件，然后重新从微信导出生成新的待确认池。

也可手动单独处理（不重导）：

```bash
.venv/bin/python wx_mp/apply_lists.py --dry-run   # 先看将做什么
.venv/bin/python wx_mp/apply_lists.py             # 正式执行
```

注意：订阅只接受**完全同名**匹配，无同名会跳过并提示人工核对；处理完的条目自动从
待确认池移除，两个分流文件清空（分组失败的确认项会保留待重试），结果归档到
`处理记录_*.txt`。

订阅成功以及"书架已有"的号都会自动移入微信读书的**「公众号」分组**（已在组内的跳过），
与既有订阅保持一致；分组移动失败会计入"未处理"，对应条目会保留在确认清单，
下次运行自动重试。

## 四、一键整理到指定分组

app 悬浮条展开后点击**「整理公众号分组」**（文件夹图标），或右键菜单同名项；
后台执行，完成后系统通知新入组/剩余数量。日志：
`~/.wechat_crawler/logs/group_mp.log`。

命令行：

```bash
.venv/bin/python wx_mp/group_mp.py --dry-run   # 只统计将移动哪些号
.venv/bin/python wx_mp/group_mp.py             # 正式执行，结束后以实时书架复核
.venv/bin/python wx_mp/group_mp.py --self-test # 离线自测，不访问微信读书
```

在 `~/.wechat_crawler/conf/wx.yaml` 配置（修改后立即生效，无需重启 app）：

```yaml
WEREAD_MP_GROUP: 公众号
WEREAD_MP_GROUP_SCOPE: ungrouped
WEREAD_MP_AUTO_GROUP: 1
WEREAD_MP_GROUP_CHUNK: 20
```

- `WEREAD_MP_GROUP`：目标分组名，**必须已在微信读书中手动创建**；重名或不存在会报错。
- `WEREAD_MP_GROUP_SCOPE: ungrouped`：只移动**所有分组之外**的公众号，保留你已有的其他分类（默认）。
- `WEREAD_MP_GROUP_SCOPE: outside`：移动目标分组之外的**全部**公众号，包括位于其他分组的号。
- `WEREAD_MP_AUTO_GROUP: 1`：每次 `export_mp.sh` 完成后自动整理；改为 `0` 则只保留手动入口。
- `WEREAD_MP_GROUP_CHUNK`：每批请求数量，默认 20；网络不稳定可调小。

命令行临时覆盖范围：`--scope outside`（全部移入目标组）或 `--scope ungrouped`。
脚本最多重试一轮，并以最终书架成员为准；重复执行不会重复移动已在组内的号。

## 五、恢复系统（卸载痕迹）

```bash
./export_mp.sh --clean
```

删除：`/private/tmp` 下全部临时产物（WeChatA.app 副本、gta.plist、解密库、pbkdf2
日志）与 `keys.txt`，并重开原版微信。`~/.wechat_crawler/wx/` 的清单产物保留；
下次直接 `./export_mp.sh` 会自动重抓密钥。

> 若提示 root 属主残留（早期 sudo 产物），需手动：`sudo rm -f /private/tmp/mem_ctx.txt`

## 六、常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 微信界面是英文 | 不要用 `open` 重开微信（LaunchServices 不继承 shell 语言）；脚本已改为直接启动二进制并传 `LANG=zh_CN.UTF-8` |
| 断点 0 命中 / 密钥抓不到 | 原版微信没退净，副本启动被转交后 255 退出；脚本已内置退出等待 + pkill 兜底，仍失败就手动完全退出微信再跑 |
| 重签失败 / 无 get-task-allow | macOS 26 起 `/Applications` 受 App 管理保护，脚本自动拷到 `/private/tmp` 操作，无需 sudo；勿手动改副本属主 |
| 报找不到 `mp_exact_full.tsv` | 直接跑 `./export_mp.sh`（解密导出在同一命令内完成） |
| MySQL 连不上 | `docker start crawl-wechat-mysql`；或重跑 `./export_mp.sh`（环境自检会处理）。改用 sqlite 后端：把 wx.yaml 里 `WEREAD_STORE` 改为 `sqlite`，脚本不再碰 docker |
| 换了微信密码 / 换账号 | 无需处理：脚本检测到密钥失效会自动重抓 |
