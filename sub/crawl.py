import os
import random
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from weread_crawler.logstamp import install as _install_logstamp

# spawn 子进程不继承父进程包装过的 stdout，导入时自行安装时间戳（幂等）
_install_logstamp()

from weread_crawler.api import WeReadClient
from weread_crawler.crawler import Crawler, FileLock
from weread_crawler.errors import RiskControl
from weread_crawler.session import WeReadSession
from weread_crawler.store import open_store


def _env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


RISK_RETRY_INTERVAL = int(os.getenv("RISK_RETRY_INTERVAL", "180"))
# 全部公众号历史补完之后，每轮全量轮扫的间隔（秒），默认 1 小时
DONE_SYNC_INTERVAL = int(os.getenv("WEREAD_DONE_SYNC_INTERVAL", "3600"))
# 深夜安静时段（小时），期间暂停爬取模拟作息；起=止 表示全天不禁用。
# 默认禁用（0/0）；需要时在 .env 设 WEREAD_QUIET_START=1 / WEREAD_QUIET_END=7
QUIET_START = int(os.getenv("WEREAD_QUIET_START", "0"))
QUIET_END = int(os.getenv("WEREAD_QUIET_END", "0"))


def _in_quiet_hours(now=None):
    """是否处于深夜安静时段（支持跨零点，如 23~7）。"""
    if QUIET_START == QUIET_END:
        return False
    now = datetime.now().hour if now is None else now
    if QUIET_START < QUIET_END:
        return QUIET_START <= now < QUIET_END
    return now >= QUIET_START or now < QUIET_END


def _display_asleep():
    """主显示器是否休眠/黑屏。休眠时窗口截图和点击必然失败，视同隐藏，
    否则求解线程会对着锁屏反复截图空转。"""
    try:
        from Quartz import CGDisplayIsAsleep, CGMainDisplayID
        return bool(CGDisplayIsAsleep(CGMainDisplayID()))
    except Exception:
        return False


def _open_weread():
    """确保微信读书运行；已运行时不调用 open，避免抢走前台焦点。

    即使用户已最小化窗口，也保持最小化；需要启动时用 -g 后台打开。
    """
    try:
        result = subprocess.run(
            ["pgrep", "-f", "WeRead.app/|微信读书.app/Contents/MacOS/微信读书"],
            check=False, capture_output=True, timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return True
    except Exception:
        pass
    for name in ("微信读书", "WeRead"):
        try:
            result = subprocess.run(
                ["open", "-g", "-a", name],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            continue
        if result.returncode == 0:
            return True
    return False


class Crawl:
    """定时把微信读书书架里的公众号文章同步到 MySQL。"""

    def __init__(self, queue=None, status_queue=None, wake_event=None):
        self.queue = queue
        self.status_queue = status_queue
        self.wake_event = wake_event
        self.interval = int(os.getenv("SYNC_INTERVAL", "600"))
        self.risk_hit = False
        self._solving = False
        self._solver_thread = None
        # 连续快速再触发风控的次数：服务端风控窗口热着时指数退避冷却
        self._risk_streak = 0
        self._hidden_global_hits = 0
        self._cycle_started = 0.0
        # 全部公众号历史补完标记：补完后轮扫间隔切到 DONE_SYNC_INTERVAL
        self._all_done = False
        # 同一账号连续恢复失败（搜索页假点击、无弹窗等）时临时延后，
        # 避免一个账号堵住后面全部公众号；到期后自动重试，不标记完成。
        self._account_failures = {}
        self._deferred_until = {}
        # 自动关注：进行中的 (book_id, 新名字) 集合，防同轮重复
        self._following = set()
        # 程序启动时默认不爬取：等待用户在悬浮条/Web 点「立即同步」后再开始
        self.paused = True

    def _status(self, message):
        if self.status_queue is None:
            return
        try:
            self.status_queue.put_nowait(message)
        except Exception:
            pass

    def run(self):
        while True:
            # 启动默认暂停：阻塞等待「立即同步」唤醒，不发送任何请求
            if self.paused:
                print("[sync] 爬虫待命：点击悬浮条「立即同步」开始爬取", flush=True)
                self._status("爬虫未启动：点击「立即同步」开始")
                if self.wake_event is not None:
                    self.wake_event.wait()
                    self.wake_event.clear()
                else:
                    while self.paused:
                        time.sleep(300)
                self.paused = False
                print("[sync] 收到启动指令，开始爬取", flush=True)
                continue
            # 深夜安静时段：暂停爬取，模拟人类作息
            if _in_quiet_hours():
                print(f"[sync] 深夜休息（安静时段 {QUIET_START}~{QUIET_END} 点），"
                      "暂停爬取", flush=True)
                while _in_quiet_hours():
                    time.sleep(300)
                print("[sync] 休息结束，继续同步", flush=True)
            result = self.sync_once()
            if result and result.get("new_articles") and not self.risk_hit:
                self.repair_pending_links()
            if not self.risk_hit:
                was_done = self._all_done
                self._all_done = self._history_all_backfilled()
                if self._all_done and not was_done:
                    print(f"[sync] 全部公众号历史已补完，转入每 "
                          f"{DONE_SYNC_INTERVAL/60:.0f} 分钟全量轮扫", flush=True)
            timeout = max(60, DONE_SYNC_INTERVAL if self._all_done else self.interval)
            if self.risk_hit:
                # 风控解除前不发任何请求：只等自动作答/人工处理确认通过后唤醒。
                # 忽略过期的延迟唤醒（求解仍在进行时继续等），
                # 避免旧风险周期的重试定时器提前恢复请求
                print("[sync] 风控未解除，暂停所有请求，等待校验通过…", flush=True)
                if self.wake_event is not None:
                    # 超时兜底：即使求解线程异常退出/回调丢失/导航卡死，
                    # 也不能无限等待。到点若仍在求解，跳过本轮等待，
                    # 由下一轮 sync_once 重新检测风控并恢复。
                    wait_timeout = max(60, RISK_RETRY_INTERVAL) * 4
                    while True:
                        if self.wake_event.wait(wait_timeout):
                            self.wake_event.clear()
                            if not self._solving:
                                break
                            print("[sync] 收到唤醒但求解仍在进行，继续等待",
                                  flush=True)
                            continue
                        print(f"[sync] 等待校验结果超过 {wait_timeout}s，"
                              "检查求解线程状态", flush=True)
                        solver = self._solver_thread
                        if solver is not None and solver.is_alive():
                            # 求解仍在进行（不设轮数上限时可能较久）：
                            # 不能启动第二个求解线程，继续等它结束
                            print("[sync] 求解线程仍在运行，继续等待", flush=True)
                            continue
                        print("[sync] 求解线程已结束但未唤醒，"
                              "复位状态并重新同步", flush=True)
                        self._solving = False
                        break
                else:
                    time.sleep(max(60, RISK_RETRY_INTERVAL))
                continue
            if self.wake_event is not None:
                wait_seconds = timeout
                if result and result.get("retry_after"):
                    # 其余账号都已处理，只剩临时延后的账号：睡到最早到期，
                    # 避免每 10 分钟空转一次，也不提前发风控请求。
                    wait_seconds = max(20, min(float(result["retry_after"]) + 3,
                                              timeout))
                    print(f"[sync] 等待 {wait_seconds/60:.1f} 分钟后重试"
                          "临时延后的公众号", flush=True)
                if self.wake_event.wait(wait_seconds):
                    self.wake_event.clear()
                continue
            time.sleep(timeout)

    def _note_risk_result(self, account, ok):
        """记录某账号的恢复结果；连续失败时临时延后该账号。"""
        if not account:
            return 0.0
        now = time.time()
        if ok:
            # 弹窗通过不等于 API 已恢复；失败计数由“账号实际爬取成功”
            # 清除，避免刚点完验证码又 -2041 时把历史失败抹掉。
            return 0.0
        count = self._account_failures.get(account, 0) + 1
        self._account_failures[account] = count
        if count < 2:
            return 0.0
        delay = min(1800, 300 * 2 ** min(count - 2, 2))  # 5/10/20/30 分钟
        self._deferred_until[account] = now + delay
        print(f"[sync] 「{account}」连续 {count} 次风控恢复失败，"
              f"临时延后 {delay/60:.0f} 分钟，先处理其他公众号"
              "（不标记完成，到期自动重试）", flush=True)
        return delay

    def _start_risk_recovery(self, account=None):
        """启动/确保风控恢复流程在跑：打开客户端 -> 导航触发校验 -> 自动作答。

        每次风控触发都调用；求解线程未结束时不重复启动，
        结束后自动置 _solving=False 并唤醒主循环重试。
        """
        if self._solving:
            # 上一轮求解线程已死（异常退出且无回调）时允许重新拉起，
            # 否则会永久卡在"求解中"
            alive = bool(self._solver_thread and self._solver_thread.is_alive())
            if alive:
                print("[sync] 上一轮自动求解仍在进行，不重复启动", flush=True)
                return
            print("[sync] 检测到求解线程已结束但状态未复位，重新拉起",
                  flush=True)
            self._solving = False
        opened = _open_weread()
        if not opened:
            print("[sync] 打开微信读书失败，60s 后重试", flush=True)
            self._status({"type": "error", "message": "无法打开微信读书，稍后自动重试"})

            def _retry_open():
                time.sleep(60)
                if self.wake_event is not None:
                    self.wake_event.set()

            # _solving 保持 False：主循环收到唤醒后才会退出等待并重新同步
            threading.Thread(target=_retry_open, daemon=True).start()
            return
        if _env_bool("WEREAD_AUTO_NAVIGATE", True):
            hidden = False
            try:
                from sub.weread_ui import _find_weread_window_number
                hidden = _find_weread_window_number(onscreen_only=True) is None
            except Exception:
                hidden = False
            if not hidden and _display_asleep():
                hidden = True
            if hidden:
                # 用户策略（2026-12-08 确认）：保持最小化、绝不弹窗；
                # 触发风控时发 macOS 通知提醒手动验证。期间每 15s 检测
                # 窗口是否恢复可见（用户已打开并验证则立即继续），
                # 每 10 分钟重试一次接口探测风控是否自然解除。
                self._hidden_global_hits += 1
                now_ts = time.time()
                if now_ts - getattr(self, "_hidden_notified_at", 0) > 600:
                    self._hidden_notified_at = now_ts
                    try:
                        subprocess.run(
                            ["osascript", "-e",
                             'display notification "请唤醒屏幕并打开微信读书窗口'
                             '完成验证码，之后自动续爬" with title "公众号爬虫触发风控"'],
                            check=False, timeout=10,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        print("[sync] 已发送系统通知：风控需人工验证",
                              flush=True)
                    except Exception as exc:
                        print(f"[sync] 系统通知发送失败：{exc}", flush=True)
                print("[sync] 微信读书最小化或屏幕休眠：跳过 UI 导航和识图，"
                      "10 分钟后重试接口；窗口恢复可见会立即继续", flush=True)
                retry = self.wake_event
                self._solving = True  # 防止唤醒前重复启动多个隐藏退避线程
                # 当前账号无法验证时临时延后，不标记完成，到期自动重试。
                if account:
                    delay = 600
                    self._account_failures[account] = \
                        self._account_failures.get(account, 0) + 1
                    self._deferred_until[account] = time.time() + delay

                def _hidden_later():
                    deadline = time.time() + 600
                    while time.time() < deadline:
                        time.sleep(15)
                        try:
                            from sub.weread_ui import _find_weread_window_number
                            if (_find_weread_window_number(
                                    onscreen_only=True) is not None
                                    and not _display_asleep()):
                                print("[sync] 检测到微信读书窗口恢复可见，"
                                      "提前结束隐藏退避", flush=True)
                                break
                        except Exception:
                            pass
                    if retry is not None:
                        self._solving = False
                        # 允许下一轮 sync_once 重试接口探测风控状态；
                        # 若仍 -2014 会再次走本分支（含节流通知）。
                        self.risk_hit = False
                        retry.set()
                threading.Thread(target=_hidden_later, daemon=True).start()
                return
            try:
                from sub.weread_ui import navigate_async
                if account:
                    print(f"[sync] 自动导航将搜索公众号：{account}", flush=True)
                navigate_async(account_name=account)
            except Exception as exc:
                print(f"[sync] 自动导航不可用：{exc}", flush=True)
        if _env_bool("WEREAD_AUTO_CAPTCHA", True):
            try:
                from sub.captcha_solver import (
                    manual_mode,
                    solve_async,
                    vision_description,
                    vision_enabled,
                    vision_provider,
                )
                if manual_mode():
                    reason = ("provider=manual，已停用所有视觉模型"
                              if vision_provider() == "manual"
                              else "WEREAD_MANUAL_CAPTCHA=1")
                    print(f"[sync] 校验手动处理模式（{reason}）："
                          "请在微信读书客户端选图，脚本自动点确定", flush=True)
                elif vision_enabled():
                    rounds = os.getenv("WEREAD_CAPTCHA_ROUNDS", "0")
                    limit = "不设上限（弹窗消失+复核通过为准）" if rounds == "0" \
                        else f"{rounds}轮"
                    print(f"[sync] 自动识图作答已启动（{vision_description()}；"
                          f"每轮间隔5~10s，{limit}；"
                          f"第11轮起每10轮自检，连续2次异常停止本轮；"
                          f"模型连续失败3次转人工）", flush=True)
                else:
                    print("[sync] 云端视觉模型未配置 API key，"
                          "选图需人工，选完自动点确定", flush=True)
                wake = self.wake_event

                def _wake_sync(ok):
                    self._solving = False
                    defer = self._note_risk_result(account, bool(ok))
                    if ok and wake is not None:
                        # 弹窗已通过并复核：只做短冷却，真正拿到数据后
                        # 再重置连续风控计数。历史失败次数不能无限累积，
                        # 否则一次正常校验后也要空等 15~20 分钟。
                        base = min(45 * 2 ** min(self._risk_streak - 1, 3), 220)
                        delay = min(random.uniform(base, base * 1.4), 300)
                        print(f"[sync] 校验通过，风控冷却 {delay:.0f}s 后继续同步"
                              f"（本轮连续风控 {self._risk_streak} 次）",
                              flush=True)

                        def _later():
                            time.sleep(delay)
                            wake.set()

                        threading.Thread(target=_later, daemon=True).start()
                    elif defer and wake is not None:
                        # 短暂暂停后重新进入同步：被延后的账号会跳过，
                        # 继续处理后面的公众号，而不是睡到延后到期再卡在
                        # 同一个账号上。全部账号都被延后时，爬虫会返回
                        # retry_after，由主循环睡到最早到期时间。
                        def _deferred_wake():
                            time.sleep(20)
                            wake.set()

                        threading.Thread(target=_deferred_wake,
                                         daemon=True).start()
                    else:
                        # 求解失败（转人工也超时）：定时唤醒重试，避免死等。
                        # 最小化时无法进行真实鼠标选图，降低频率避免反复
                        # 导航/请求；用户恢复窗口后会自动按正常间隔继续。
                        hidden = False
                        try:
                            from sub.captcha_solver import LAST_BLOCKED_HIDDEN
                            hidden = bool(LAST_BLOCKED_HIDDEN)
                        except Exception:
                            pass
                        retry_interval = 600 if hidden else RISK_RETRY_INTERVAL
                        print(f"[sync] 自动作答未通过，{retry_interval}s 后重试"
                              + ("（窗口最小化，暂停鼠标操作）" if hidden else ""),
                              flush=True)
                        retry = self.wake_event

                        def _later():
                            time.sleep(retry_interval)
                            retry.set()

                        threading.Thread(target=_later, daemon=True).start()

                self._solving = True
                self._solver_thread = solve_async(
                    on_success=_wake_sync, account_name=account
                )
            except Exception as exc:
                self._solving = False
                print(f"[sync] 自动作答不可用：{exc}", flush=True)
        else:
            # 未启用自动求解：定时唤醒重试（期间不发请求）
            def _later():
                time.sleep(RISK_RETRY_INTERVAL)
                if self.wake_event is not None:
                    self.wake_event.set()

            threading.Thread(target=_later, daemon=True).start()
            print(
                "[sync] 已打开微信读书等待人机校验，完成后会自动续爬",
                flush=True,
            )
        self._status({
            "type": "error",
            "message": "需人机校验，已打开微信读书；完成后会自动继续",
        })

    def _history_all_backfilled(self):
        """书架公众号历史是否全部补完；补完后轮扫间隔切到 1 小时全量。"""
        store = None
        try:
            store = open_store()
            if not hasattr(store, "pending_backfill"):
                return False
            return store.pending_backfill() == 0
        except Exception:
            return False
        finally:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass

    def sync_once(self):
        store = None
        try:
            store = open_store()
            with FileLock():
                print("[sync] 开始同步微信读书公众号", flush=True)
                self._cycle_started = time.time()
                self._status({"type": "start"})
                result = self._sync(store)
                self.risk_hit = False
                self._maybe_follow_accounts()
                return result
        except RiskControl as exc:
            first_hit = not self.risk_hit
            print(f"[sync] 触发风控，暂停同步：{exc}", flush=True)
            self.risk_hit = True
            # 120s 内再触发视为服务端风控窗口仍热，用于指数退避冷却
            if time.time() - self._cycle_started < 120:
                self._risk_streak += 1
            else:
                self._risk_streak = 1
            crawler = getattr(self, "_crawler", None)
            account = getattr(crawler, "current_account", None) if crawler else None
            if first_hit:
                self._start_risk_recovery(account)
            else:
                # 再次触发：上次判定"通过"过早或又出了新校验，
                # 重新拉起导航+求解（上一轮线程已结束才会走到这里）
                print("[sync] 风控再次触发，重新拉起校验流程", flush=True)
                self._start_risk_recovery(account)
                self._status({"type": "error", "message": str(exc)})
            return {"new_articles": 0}
        except RuntimeError as exc:
            print(f"[sync] 跳过本次同步：{exc}", flush=True)
            self._status({"type": "idle", "message": str(exc)})
            return {"new_articles": 0}
        except Exception as exc:
            print(f"[sync] 同步失败：{exc}", flush=True)
            self._status({"type": "error", "message": str(exc)})
            return {"new_articles": 0}
        finally:
            if store is not None:
                store.close()

    def _defer_check(self, title, success=False):
        """传给 Crawler：返回账号剩余延后秒数；success 时解除延后。"""
        if success:
            self._account_failures[title] = 0
            self._deferred_until.pop(title, None)
            self._risk_streak = 0
            self._hidden_global_hits = 0
            return 0.0
        until = self._deferred_until.get(title, 0.0)
        return max(0.0, until - time.time())

    def _sync(self, store):
        crawler = Crawler(WeReadSession(), store=store)
        self._crawler = crawler
        result = crawler.sync(
            max_pages=int(os.getenv("WEREAD_MAX_PAGES", "0")),
            with_content=_env_bool("WEREAD_WITH_CONTENT", False),
            full=_env_bool("WEREAD_FULL", True),
            interactive=True,
            max_new_articles=int(os.getenv("WEREAD_MAX_NEW", "0")),
            on_progress=self._progress,
            defer_check=self._defer_check,
            on_article=self._article,
        )
        if result.get("deferred"):
            waits = [
                until - time.time()
                for until in self._deferred_until.values()
                if until > time.time()
            ]
            result["retry_after"] = min(waits) if waits else 30.0
        added = int(result.get("new_articles") or 0)
        if added and self.queue is not None:
            try:
                self.queue.put_nowait(added)
            except Exception:
                pass
        print(f"[sync] 同步结束：新增 {added} 篇", flush=True)
        self._status({"type": "done", "added": added})
        return result

    def _load_follow_targets(self):
        """dead_accounts.log 第三列填了新名字的行 = 待自动关注。

        行格式：旧名\tbook_id\t新名字（新名字留空则只记录不执行）。
        """
        path = Path.home() / ".wechat_crawler" / "logs" / "dead_accounts.log"
        targets = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                parts = [p.strip() for p in line.split("\t")]
                if len(parts) >= 3 and parts[1] and parts[2]:
                    targets.append((parts[0], parts[1], parts[2]))
        except OSError:
            pass
        return targets

    def _mark_followed(self, book_id, new_name):
        """关注成功：移除该行的新名字列，避免每轮同步重复执行。"""
        path = Path.home() / ".wechat_crawler" / "logs" / "dead_accounts.log"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            out = []
            for line in lines:
                parts = [p.strip() for p in line.split("\t")]
                if (len(parts) >= 3 and parts[1] == book_id
                        and parts[2] == new_name):
                    out.append("\t".join(parts[:2]))
                else:
                    out.append(line)
            path.write_text("\n".join(out) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"[follow] 更新 dead_accounts.log 失败：{exc}", flush=True)

    def _maybe_follow_accounts(self):
        """同步成功后检查映射表，后台线程执行自动关注。"""
        pending = [t for t in self._load_follow_targets()
                   if (t[1], t[2]) not in self._following]
        if not pending:
            return

        def _run():
            try:
                from sub.weread_ui import follow_account
            except Exception as exc:
                print(f"[follow] 自动关注不可用：{exc}", flush=True)
                return
            for old, book_id, new in pending:
                self._following.add((book_id, new))
                print(f"[follow] 自动关注：{old} -> {new}", flush=True)
                if follow_account(new):
                    self._mark_followed(book_id, new)
                    print(f"[follow] 完成：已关注「{new}」，"
                          "下轮同步会自动发现并爬取", flush=True)
                else:
                    print(f"[follow] 未能关注「{new}」，"
                          "映射保留，下轮同步后重试", flush=True)
                time.sleep(3.0)

        threading.Thread(target=_run, daemon=True).start()

    def repair_pending_links(self):
        """同步结束后，分批补齐入库时暂未写入的文章链接。"""
        limit = int(os.getenv("WEREAD_LINK_REPAIR_BATCH", "200"))
        if limit <= 0:
            return
        store = None
        try:
            store = open_store()
            ids = store.bad_link_articles(limit)
            if not ids:
                return
            session = WeReadSession()
            session.ensure(interactive=False)
            client = WeReadClient(session)
            print(f"[sync] 补录文章链接 {len(ids)} 篇", flush=True)
            fixed = 0
            for index, aid in enumerate(ids, 1):
                try:
                    link = client.article_link(aid)
                except RiskControl as exc:
                    self.risk_hit = True
                    print(f"[sync] 补链接触发风控，暂停：{exc}", flush=True)
                    self._status({"type": "error", "message": "补链接触发风控，需人机校验"})
                    return
                if link:
                    store.set_article_link(aid, link)
                    fixed += 1
                    print(f"[sync]   补链接 [{fixed}] {link}", flush=True)
                if index % 20 == 0 or index == len(ids):
                    print(f"[sync] 补链接进度 [{index}/{len(ids)}] 已补 {fixed} 篇", flush=True)
                time.sleep(1.0)
        except Exception as exc:
            print(f"[sync] 补链接失败：{exc}", flush=True)
        finally:
            if store is not None:
                store.close()

    def _article(self, account, title, position="", added=0):
        self._status({
            "type": "article",
            "account": account,
            "text": title,
            "position": position,
            "added": added,
        })

    def _progress(self, index, total, added, title=""):
        self._status({
            "type": "progress",
            "index": index,
            "total": total,
            "added": added,
            "account": title,
        })


def run_crawl(queue=None, status_queue=None, wake_event=None):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    Crawl(queue, status_queue=status_queue, wake_event=wake_event).run()


if __name__ == "__main__":
    Crawl().sync_once()
