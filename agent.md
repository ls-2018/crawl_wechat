# 项目规则（crawl_wechat 微信公众号爬虫）

## 铁律

1. **微信读书客户端所有 UI 操作必须后台化**：不能移动物理鼠标、不能抢焦点/激活窗口、不能占用键盘。
   - 点击/填词优先走 app 二进制辅助进程（`sub/ax_helper.py`，由 `Contents/MacOS/微信公众号 -c` exec 启动，AX 可信）执行 AXPress / AXValue 写入；
   - 页面加载完成后，微信读书的 AX 树是完整的：控件带有可读描述（「返回按钮」「公众号」「<账号名> 公众号」）且支持 AXPress。点击一律用辅助进程的 `press_text`（按文字匹配后 AXPress），不要用坐标找元素；
   - 判断元素是否支持某动作必须用 `AXUIElementCopyActionNames`，不能用 `AXUIElementCopyAttributeValue(el, "AXActions")`（读不到动作名，会把所有元素误判成不可按压，从而全部回退到全局鼠标点击）；
   - 只有按文字找不到元素时才允许退回全局鼠标点击，且点完必须把光标复位回原位（`_post_click` 已内置）并打印回退日志；
   - `CGEventPostToPid` 定向鼠标事件会被微信读书忽略，pid 定向的回车键有效（用于提交搜索）；聚焦输入框后用 pid 定向输入文字无效；
   - 全局鼠标点击必须带悬停等待 0.6~0.9s（阅读页工具栏悬停才浮现，立即点击会点空）。
   - 已知无法后台化的环节：校验弹窗的 6 张候选图。弹窗是腾讯验证码内嵌页，AX 树里只有标题文字和「关闭验证」「刷新验证」「确定」三个按钮，候选图不在树里；定向鼠标事件（含带 HID 事件源的写法）被忽略。候选图只能用全局鼠标点击（`select_captcha_images` 直接调 `_post_click`，光标点完复位）。**绝不能对候选图坐标做 AXPress**：会落到弹窗外层整页容器上，等同点在遮罩上，把弹窗关掉。
   - 弹窗的「确定」按钮用 `_ax_press_text("确定")` 后台按压；「关闭验证」「刷新验证」不要碰。
2. **生产运行必须用 /Applications 的 app**，不要 `python3 main.py`：终端进程没有辅助功能授权，全局事件全部被系统静默丢弃（日志里"已点击/已输入"实际无效）。
3. **部署链**：`./build_app.sh` → `codesign --force --deep --sign "WeChatMP-Crawler" ".appbuild/app/微信公众号.app"`（签名证书固定用 WeChatMP-Crawler，ad-hoc 会让 TCC 辅助功能授权失效）→ `pkill -f '微信公众号.app'` → sleep 4 → `rsync -a --delete .appbuild/app/微信公众号.app/ /Applications/微信公众号.app/` → `open -g` → 自检（4 进程 + http://127.0.0.1:13001/health）。
4. **AX 诊断禁区**：不要在爬虫 spawn 子进程里诊断 AX 错误码（-25204 是权限外因素，已定案）；不要读 TCC.db；不要装 py-spy。
5. **IDE 操作纪律**：不要用"复制/改名现有文件"的方式新建脚本（曾把 weread_ui.py 改名导致全线瘫痪；`weread_ui` 字样被全局替换误删过多次）；改动后必须 `python3 -c "import ast; ast.parse(...)"` 语法自检再构建。
6. **结论要有证据**：「走了后台路径」必须由日志或光标位置监测证明，不能因为日志里没有报错就认定成功（曾据此误报"全程后台"，实际每次点击都在回退全局鼠标）。自测 UI 自动化时同步采样光标坐标和前台应用，偏离采样点应为 0。

## 架构要点

- **风控恢复链**（crawl.py）：-2014 → 重启微信读书 → AX 等待 10s 超时 → 导航（后台填词 + 按文字后台按压）→ 校验弹窗（像素检测）→ 自动作答（视觉模型）→ 指数退避冷却（60→120→240→…→900s 封顶）→ 续爬。
- **AX 辅助进程**：爬虫 spawn 子进程内 AX 全部失效（-25204），但 app 二进制（python3.12 副本，签名 WeChatMP-Crawler，已授权）exec 出来的进程 AX 完全可用（trusted=True）。`sub/weread_ui.py` 的 `_ax_call/_ax_press_text/_ax_click/_ax_fill_search` 封装；启动辅助进程时要剔除 `PYTHON*` 和 `WEREAD_LAUNCH` 环境变量（后者会让输出带上时间戳前缀）。
- **搜索填词**：`fill_search` 写 AXValue 后回车，再回读文本框的值做校验。客户端刚重启恢复出的书架首页上首次填词不生效（回车提交空查询，微信读书用随机推荐词顶替），与等待时间无关；此时页面已落到搜索页，重填一次即生效，所以辅助进程内最多重填 3 轮。写入后立即回读一致不代表生效，必须以回车后的值为准。
- **进账号页**：搜索结果的「在书架中搜索」下直接有「<账号名> 公众号」条目，按前缀 + 包含「公众号」匹配后 AXPress，不必先切「公众号」分类。
- **视觉模型兜底**：`_llm_locate` / `_llm_locate_region`（区域裁剪放大 3 倍）只在按文字找不到元素时使用；`_at_home` 等页面判断用 `_vision_yesno`。
- **视觉模型**：`sub/captcha_solver.py` 的 `vision_chat(image_path, prompt)` 通用接口；`WEREAD_VISION_PROVIDER=deepseek|ollama|manual` 切换模式。DeepSeek 兼容旧 `WEREAD_VISION_*`，Ollama 使用独立 `WEREAD_OLLAMA_*`（默认 qwen3-vl:4b、180s 读超时）；图片压缩 800px/JPEG75，云端超时 (5,60)×2。
- **假通过防护**：求解器全程没成功选图不得判定校验通过（弹窗检测误报过书籍封面蓝色像素 → `_find_dialog_bands` 已加实心 ≥50% 校验）。
- **失效账号**：名称含"已迁移/已注销/已冻结"的条目跳过并记录到 `~/.wechat_crawler/logs/dead_accounts.log`（只记 账号名\tbook_id，按 book_id 去重）；第三列填新名字则同步成功后自动搜索+关注（`follow_account`）。
- **手动模式**：`WEREAD_VISION_PROVIDER=manual` 停用验证码和视觉导航的全部模型请求；旧 `WEREAD_MANUAL_CAPTCHA=1` 仅让验证码转人工（等待 600s），不影响 AX 不可用时的视觉导航。
- **深夜安静时段**（默认 1~7 点）暂停爬取。
- **日志**：`~/.wechat_crawler/logs/app.log`，所有行带 [HH:MM:SS] 前缀。
- **登录态三层防护**（auth-heartbeat + api._call + 主循环 catch）：
  - 层 1：`weread_crawler/api.py` `_call()` AuthExpired → `session.renew()` 自动重试 1 次（wr_rt 还有效时 wr_skey 自动续）；
  - 层 2：`sub/crawl.py` 主循环 catch AuthExpired → 弹 QR 窗口扫码 → 成功 continue 重试；
  - 层 3：auth-heartbeat daemon 线程每 `WEREAD_AUTH_RENEW_INTERVAL`（默认 1800s）调 `session.ensure(interactive=False)` 静默续期。
- **定期自动清理**（默认关闭）：`sub/crawl.py` periodic-cleanup daemon 线程每 `WEREAD_PERIODIC_CLEANUP_INTERVAL`（默认 0=关闭，可设 600 等正数）跑 context_cleanup，触发 cleanup_start/done 通知 floating 的图标亮旋转环。间隔语义 = 上一轮**结束后**再等。
- **关键消息保证投递**：`status_queue`（maxsize=100）爬虫 progress 积压时 `put_nowait` 会丢 cleanup_start/done 等关键消息 → 关键消息用 `put(timeout=5)` 重试，非关键（progress/article）才 `put_nowait`。
- **风控指数退避**（sub/crawl.py `_start_unknown_risk_backoff`）：起点 1800s，exponent 封顶 2（不是 4），总 delay 封顶 7200s（不是 21600s）。冷却完**自动试探**（`_probe_risk_clear` 每 `WEREAD_RISK_PROBE` 秒一次，默认 60s，范围 60~600s），成功立刻恢复爬；手动 wake_event 也能立刻打断。**冷却不再傻等**，每 1min 发轻量 GET `/web/shelf` 试探风控是否解除。
- **WeReadSession API**：构造函数 `__init__` 已自动 `_load()` session.json 并 `_apply_cookies()` → 实例化后直接用 `.http.get()`，不要额外调 `load()`。`WeReadSession.http` 是 `impersonate_requests.Session(impersonate="chrome")`，模拟 Chrome 指纹。类名是 **`WeReadSession` / `WeReadClient`**，不是 `WeReadAPI`。

## 关键 Bug 清单（改出来的坑）

### 风控雪球滚大（sub/crawl.py）
- **现象**：-2041 触发后冷却 30min，冷却完立刻全量爬 → 又 hit → streak++ → 60min → 120min → 240min（4h）→ 用户以为爬虫挂了手动重启。
- **根因**：`exponent = min(streak-1, 4)` 封顶 4 → delay 1800×16=4h；冷却期间零请求；冷却完直接 sync_once 不试探。
- **修了 4 版**才过：
  1. exponent 封顶 2 → 总 delay 封顶 2h（`min(7200, ...)`）；
  2. 冷却完先 `_probe_risk_clear()`；
  3. 改成**冷却期间每 probe_interval 秒试探**（不是冷却完才试探），支持 wake_event 手动唤醒立刻打断；
  4. `_probe_risk_clear()` API 改了 3 次：`WeReadAPI`（不存在）→ `WeReadSession().load()`（load 不存在）→ `WeReadSession()`（__init__ 自动 _load）。

### LLM label 误判（sub/llm_labeler.py）
- **现象**：`c++29新功能—#embed的升级` 被标成 `golang_net`，但 reason 明确写了"讨论 C++29 新功能"。
- **根因**：Prompt 把 `golang_net` 列成了**新 code 示例**（实际 catalog 已有），LLM 被引导；`#embed` 确实是 Go `//go:embed` 的标志性特性，LLM 忽略了标题里的 `c++29`。
- **修复**：新 code 示例换成不存在的（cloud_native/ai_agent/edge_computing/observability/supply_chain_security）；加第 11 条规则：多语言技术名词反例（`#embed`/coroutines/modules 是 C++/Go 共有的，以标题语言版本 C++29 为准）；加规则：已有 code 必须精确匹配（不能再造 cpp/go 等同义 code）。

### AI 任务罗小黑不动（sub/floating.py）
- **现象**：AI 分片候选标记在跑（30/100），悬浮条罗小黑定格不动。
- **根因**：`pet_active` 只在爬虫发 `article/start/progress` 消息时设 True；AI 任务走 HTTP poll `/labels/ai-candidate-job` 不走 status_queue → 没人设 pet_active。
- **修复**：floating `_poll_status` AI poll running 时也设 `self.pet_active = True`，结束/失败/中断 reset False。

### queue.Full 丢 cleanup_done（sub/crawl.py status_queue）
- **现象**：清理过程中图标一直亮着不熄灭（旋转环永远）。
- **根因**：`multiprocessing.Queue(maxsize=100)` 爬虫 progress 积压填满后，`put_nowait(cleanup_done)` 直接抛 Full 被丢了 → `_cleanup_busy` 永远 True。
- **修复**：关键消息（cleanup_start/done、auth_expired、start/done/error）用 `put(timeout=5)`，非关键（progress/article）才 `put_nowait`。

### AI 任务 stop 端点 deepcopy 炸（sub/server.py）
- **现象**：AI 任务 stop 后 deepcopy 崩溃。
- **根因**：`cancel_event` 是 `threading.Event`，有 `_thread.lock` 不能 deepcopy。
- **修复**：cancel_event 移出 dict 到模块级变量，`_ai_candidate_job` dict 里只存状态不存锁对象。

### PyInstaller bootloader /install 崩溃（build_app.sh）
- **现象**：App 安装后启动报 `ModuleNotFoundError: No module named 'encodings'`。
- **根因**：PyInstaller bootloader 在 launchd 下 fallback 到硬编码 `/install` 路径。
- **修复**：sitecustomize 里 `_fix_prefix()` 动态修正 `sys.prefix`；supervisor plist 用此 wrapper 启动。

### LinkFetcher 被 SAVE_CONTEXT 短路（sub/crawler.py）
- **现象**：LINK_WORKERS=10 但不生效，LinkFetcher 实际 0 线程。
- **根因**：`L772` 条件 `not (with_content or SAVE_CONTEXT)` 跳过 LinkFetcher。
- **修复**：解耦两个 Fetcher，LinkFetcher 轻量先跑，ContentFetcher 重量级后跑。

### 翻页 page 全局覆盖（sub/templates/index.html）
- **现象**：翻页点 2 页 UI 变但数据不变。
- **根因**：wheres 全局变量有硬编码 `page: 1`，layui reload 被覆盖。
- **修复**：wheres 删掉 page 字段 + 加 `request: {pageName, limitName}`。

## 常用 API 速查

| 类/方法 | 位置 | 注意 |
|---|---|---|
| `WeReadSession()` | `weread_crawler/session.py` | __init__ 自动 `_load()` + `_apply_cookies()`，不要额外调 load() |
| `s.http` | session.py | impersonate_requests.Session，模拟 Chrome 指纹 |
| `s.ensure(interactive=False)` | session.py L391 | verify + renew，续期登录态用这个 |
| `s.renew()` | session.py L244 | 访问 `/web/shelf` 触发 Set-Cookie 下发新 wr_skey |
| `session.json` 路径 | `~/.config/weread-crawler/session.json` | 存 vid + cookies |
| `Crawl._probe_risk_clear()` | sub/crawl.py L617 | 用 WeReadSession().http GET `/web/shelf` 试探风控 |
| `Crawl._start_unknown_risk_backoff()` | sub/crawl.py L662 | 风控冷却指数退避，封顶 7200s，exponent 封顶 2 |
| `Crawl.run()` 冷却循环 | sub/crawl.py L427-460 | 每 probe_interval 秒试探 + wake_event 手动打断 |
| `status_queue` | sub/crawl.py | multiprocessing.Queue(maxsize=100)，关键消息 put(timeout=5) |
| `AI job cancel_event` | sub/server.py | 模块级变量，不要 deepcopy |

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `WEREAD_AUTH_RENEW_INTERVAL` | 1800 | 登录态心跳续期秒数；0=关闭 |
| `WEREAD_PERIODIC_CLEANUP_INTERVAL` | 0 | 自动清理间隔秒数（上一轮结束后等）；0=关闭（默认） |
| `WEREAD_RISK_PROBE` | 60 | 风控冷却期间试探间隔秒数（60~600） |
| `WEREAD_VISION_PROVIDER` | deepseek | deepseek / ollama / manual |
| `RATE_LIMIT_BACKOFF` | 900 | -2014 限流退避基础秒数 |
| `LINK_WORKERS` | 10 | LinkFetcher 线程数 |
| `CONTENT_WORKERS` | 2 | ContentFetcher 线程数 |
| `QUIET_START` / `QUIET_END` | 1 / 7 | 深夜安静时段 |

## 数据库

- **MySQL**（默认）：host=127.0.0.1, port=37189, user=root, pwd=wechat123, db=wechat_query
- 表：app_meta / article_info / article_label / article_label_decision / article_label_override / label / mp_blacklist / weread_accounts / weread_sync_state
- label 表：id=1 技术无关, 2 Java, 3 C++, 4 Ruby, 5 PostgreSQL, 13 算法原理, 19 golang_net, 20 linux, 21 opensource_event, 22 python, 25 k8s, 31 golang
- article_label.source: auto / manual / llm / rule_fallback
- label 表 `auto_read=1` 的标签命中时才自动已读；默认新标签 auto_read=0

## 关键路径

- `build_app.sh` → `.appbuild/app/微信公众号.app` → codesign → rsync 到 /Applications
- App 启动后自动启动 daemon 线程：auth-heartbeat / periodic-cleanup / db-watchdog
- 爬虫自动续爬：启动时读 `runtime_state.backoff` + `runtime_state.sync_intent_updated_at()` 判断是否需续爬
- supervisor plist：`~/Library/LaunchAgents/com.local.wechat-mp-crawler.supervisor.plist`
- AI label job 启动：POST `/labels/ai-candidate-job` body `{"label_all_unlabeled":true, "include_read":true, "batch_size":100}`
- 健康检查：GET http://127.0.0.1:13001/health
