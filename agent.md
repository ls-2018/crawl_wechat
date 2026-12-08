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
