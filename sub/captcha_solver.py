
# -*- coding: utf-8 -*-
"""校验弹窗自动作答：截图 -> 视觉模型识别答案编号 -> 选图 -> 确定。

通过 WEREAD_VISION_PROVIDER 切换三种模式：
  deepseek  DeepSeek 或其他 OpenAI 兼容云端视觉接口（默认）
  ollama    本地 Ollama 视觉模型，也使用 OpenAI 兼容接口
  manual    完全不调用视觉模型，人工选图，脚本负责点「确定」

DeepSeek / 通用 OpenAI 兼容配置：
  WEREAD_DEEPSEEK_API_KEY   优先读取；未设置时兼容旧 WEREAD_VISION_API_KEY
  WEREAD_DEEPSEEK_BASE_URL  优先读取；未设置时兼容旧 WEREAD_VISION_BASE_URL
  WEREAD_DEEPSEEK_MODEL     优先读取；未设置时兼容旧 WEREAD_VISION_MODEL

Ollama 配置：
  WEREAD_OLLAMA_BASE_URL    默认 http://127.0.0.1:11434/v1
  WEREAD_OLLAMA_MODEL       默认 qwen3-vl:4b（需先 ollama pull）
  WEREAD_OLLAMA_API_KEY     可选，本机 Ollama 通常留空
  WEREAD_OLLAMA_TIMEOUT     读取超时秒数，默认 180

旧配置 WEREAD_MANUAL_CAPTCHA=1 仍可只让验证码转人工，不影响 AX
不可用时的视觉导航；WEREAD_VISION_PROVIDER=manual 则停用所有模型请求。
云端未配置 API key 时验证码自动退化为手动选图。
"""
import base64
import os
import random
import re
import tempfile
import threading
import time
from pathlib import Path

import requests

# 最近一次求解是否因窗口最小化/其他桌面而暂停；调度层据此降低重试频率。
LAST_BLOCKED_HIDDEN = False

# 空截图时一次性拉起屏幕录制授权框的冷却起点（避免反复弹系统框）
_SCREEN_REQUEST_AT = 0.0

try:  # 单独运行时也加载项目 .env
    from dotenv import load_dotenv
    from weread_crawler.config import PROJECT_ROOT
    load_dotenv(PROJECT_ROOT / ".env")
except Exception:
    pass

from sub.weread_ui import (
    _find_dialog_bands,
    _ocr_text_boxes,
    captcha_dialog_present,
    captcha_dialog_title,
    find_captcha_tiles,
    find_confirm_button_in_image,
    reopen_accounts_page,
    screenshot_weread,
    select_captcha_images,
    wait_and_click_confirm_image,
)

# 保留旧模块常量，供已有调用/调试代码引用；实际请求以 vision_config() 为准。
BASE_URL = os.getenv("WEREAD_VISION_BASE_URL",
                     "https://api.deepseek.com/v1")
MODEL = os.getenv("WEREAD_VISION_MODEL", "deepseek-flash")
REQUEST_TIMEOUT = (5, 60)

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_OLLAMA_MODEL = "qwen3-vl:4b"
MANUAL_VALUES = {"1", "true", "yes", "on"}
_INVALID_PROVIDERS_WARNED = set()

PROMPT = (
    "人机验证题目：6 张图片中只有一张最符合描述词，描述词写在"
    "蓝色标题栏第二行的引号里。图片从左到右、从上到下编号 1~6。"
    "判断哪张图的内容与描述词一致，只输出那一张图的编号（一个 1~6 的数字），"
    "不要输出其他任何内容，不要列出多个编号。"
)

PROMPT_MULTI = (
    "人机验证题目（多选）：6 张图片中可能有多张符合描述词，描述词写在"
    "蓝色标题栏的引号里。图片从左到右、从上到下编号 1~6。"
    "输出所有与描述词内容相符的图片编号，用英文逗号分隔（如 1,4,6），"
    "宁缺毋滥：不确定的不要选。不要输出其他任何内容。"
)

# 标题含这些词 = 多选题（「选择所有符合描述的图片」）
_MULTI_TITLE_WORDS = ("所有", "全部", "哪些", "哪几")


def _env_flag(name):
    return os.getenv(name, "0").strip().lower() in MANUAL_VALUES


def _looks_like_ollama_url(url):
    value = (url or "").lower()
    return "11434" in value or "ollama" in value


def vision_provider():
    """返回 deepseek / ollama / manual；每次读取以支持运行期改配置。"""
    raw = (os.getenv("WEREAD_VISION_PROVIDER", "").strip().lower()
           or os.getenv("WEREAD_CAPTCHA_MODE", "").strip().lower())
    if raw == "auto":
        raw = ""
    aliases = {
        "deepseek": "deepseek",
        "cloud": "deepseek",
        "openai": "deepseek",
        "ollama": "ollama",
        "local": "ollama",
        "manual": "manual",
        "none": "manual",
        "off": "manual",
    }
    if raw:
        provider = aliases.get(raw)
        if provider is None:
            if raw not in _INVALID_PROVIDERS_WARNED:
                _INVALID_PROVIDERS_WARNED.add(raw)
                print(
                    f"[captcha] 无法识别 WEREAD_VISION_PROVIDER={raw!r}，"
                    "已安全回退 manual（不发起模型请求）；"
                    "可选值：deepseek / ollama / manual",
                    flush=True,
                )
            return "manual"
        return provider

    # 没有显式选择时根据旧版全局 BASE_URL 识别 Ollama，其余按
    # DeepSeek/OpenAI 兼容接口处理。MANUAL_CAPTCHA 只影响验证码作答，
    # 在 manual_mode() 中单独判断，不能在这里改变全局 provider。
    if _looks_like_ollama_url(os.getenv("WEREAD_VISION_BASE_URL", "")):
        return "ollama"
    return "deepseek"


def vision_config():
    """解析当前 provider 的地址、模型、密钥和超时（不打印密钥）。"""
    provider = vision_provider()
    if provider == "manual":
        return {"provider": provider, "base_url": "", "model": "",
                "api_key": "", "timeout": (5, 60)}

    if provider == "ollama":
        legacy_base = os.getenv("WEREAD_VISION_BASE_URL", "").strip()
        use_legacy_base = (
            not os.getenv("WEREAD_OLLAMA_BASE_URL", "").strip()
            and _looks_like_ollama_url(legacy_base)
        )
        base_url = (
            os.getenv("WEREAD_OLLAMA_BASE_URL", "").strip()
            or (legacy_base if use_legacy_base else "")
            or DEFAULT_OLLAMA_BASE_URL
        )
        model = (
            os.getenv("WEREAD_OLLAMA_MODEL", "").strip()
            or (os.getenv("WEREAD_VISION_MODEL", "").strip()
                if use_legacy_base else "")
            or DEFAULT_OLLAMA_MODEL
        )
        api_key = os.getenv("WEREAD_OLLAMA_API_KEY", "").strip()
        if not api_key and use_legacy_base:
            api_key = os.getenv("WEREAD_VISION_API_KEY", "").strip()
        try:
            read_timeout = float(os.getenv("WEREAD_OLLAMA_TIMEOUT", "180"))
        except ValueError:
            read_timeout = 180.0
        return {
            "provider": provider,
            "base_url": base_url,
            "model": model,
            "api_key": api_key,
            "timeout": (10, max(1.0, read_timeout)),
        }

    return {
        "provider": "deepseek",
        "base_url": (
            os.getenv("WEREAD_DEEPSEEK_BASE_URL", "").strip()
            or os.getenv("WEREAD_VISION_BASE_URL", "").strip()
            or BASE_URL
        ),
        "model": (
            os.getenv("WEREAD_DEEPSEEK_MODEL", "").strip()
            or os.getenv("WEREAD_VISION_MODEL", "").strip()
            or MODEL
        ),
        "api_key": (
            os.getenv("WEREAD_DEEPSEEK_API_KEY", "").strip()
            or os.getenv("WEREAD_VISION_API_KEY", "").strip()
        ),
        "timeout": REQUEST_TIMEOUT,
    }


def vision_description():
    cfg = vision_config()
    if cfg["provider"] == "manual":
        return "manual（人工选图，不调用视觉模型）"
    return (f"{cfg['provider']} / {cfg['model']} / {cfg['base_url']}")


def vision_enabled():
    cfg = vision_config()
    if cfg["provider"] == "manual" or _env_flag("WEREAD_MANUAL_CAPTCHA"):
        return False
    if cfg["provider"] == "ollama":
        return bool(cfg["base_url"] and cfg["model"])
    return bool(cfg["api_key"])


def manual_mode():
    """验证码是否转人工；全局 manual 与旧 MANUAL_CAPTCHA 均生效。"""
    return vision_provider() == "manual" or _env_flag("WEREAD_MANUAL_CAPTCHA")


def _compress_image(image_path, max_side=800, quality=75):
    """读图并压缩为最长边 max_side 的 JPEG；失败退回原始字节。

    压缩后再发送：整窗截图 PNG 可达数 MB，base64 后上行传输容易超时
    （此前超时元凶）。最长边 800 + JPEG 75：弹窗裁剪图 ~15KB，
    整窗兜底 ~40KB，识别精度足够。
    """
    import io

    from PIL import Image

    try:
        img = Image.open(image_path).convert("RGB")
        if max(img.size) > max_side:
            ratio = max_side / max(img.size)
            img = img.resize(
                (int(img.width * ratio), int(img.height * ratio)), Image.LANCZOS
            )
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        with open(image_path, "rb") as f:
            return f.read(), "image/png"


def vision_chat(image_path, prompt):
    """通用视觉调用：截图 + prompt -> 模型文本；失败返回 None。

    校验作答与 UI 元素定位（weread_ui._llm_locate）共用。
    provider=manual 或云端缺少 key 时不发请求；旧版
    WEREAD_MANUAL_CAPTCHA=1 只拦截 solve_once 的自动作答，不影响导航。
    """
    cfg = vision_config()
    provider = cfg["provider"]
    if provider == "manual":
        return None
    if not cfg["base_url"] or not cfg["model"]:
        print("[captcha] 视觉模型配置不完整，本次不调用模型", flush=True)
        return None
    if provider == "deepseek" and not cfg["api_key"]:
        print("[captcha] 未配置 WEREAD_DEEPSEEK_API_KEY/"
              "WEREAD_VISION_API_KEY，本次不调用云端模型", flush=True)
        return None

    payload, mime = _compress_image(image_path)
    b64 = base64.b64encode(payload).decode()
    text = None
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    else:
        # Ollama 不校验密钥，但部分 OpenAI 兼容网关要求该头存在。
        headers["Authorization"] = "Bearer ollama"

    body = {
        "model": cfg["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url",
                 "image_url": {"url": f"data:{mime};base64,{b64}"}},
                {"type": "text", "text": prompt},
            ],
        }],
        "temperature": 0.1,
        "stream": False,
    }
    thinking = os.getenv("WEREAD_OLLAMA_THINKING", "0").strip().lower()
    if provider == "ollama" and thinking not in {"", "default", "auto"}:
        # Qwen3-VL 等 thinking 模型默认可能输出长推理，既慢又会干扰
        # “只输出编号/坐标”的解析；默认关闭。设为 default 可省略该字段，
        # 用于不支持 think 参数的旧版 Ollama 或非思考模型。
        body["think"] = thinking in MANUAL_VALUES

    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    # 图片识别次数上限：Ollama 本地模型冷启动慢、偶发超时，给云端 3 倍
    max_attempts = 6 if provider == "ollama" else 2
    for attempt in range(max_attempts):
        print(
            f"[captcha] 调用 {provider} 视觉模型 {cfg['model']}"
            f"（第 {attempt + 1}/{max_attempts} 次，识别图 {len(payload) // 1024}KB）",
            flush=True,
        )
        print(f"[captcha] 请求 URL：{url}", flush=True)
        started = time.perf_counter()
        try:
            resp = requests.post(
                url,
                headers=headers,
                json=body,
                timeout=cfg["timeout"],
            )
            if not resp.ok:
                # 截断服务端错误页，避免日志中出现整页 HTML。
                detail = resp.text[:500].replace("\n", " ")
                if (resp.status_code == 400 and provider == "ollama"
                        and "think" in body
                        and ("think" in detail.lower()
                             or "unknown field" in detail.lower())):
                    print("[captcha] 当前 Ollama 不支持 think 参数，"
                          "移除后重试", flush=True)
                    body.pop("think", None)
                    resp.close()
                    continue
                raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
            data = resp.json()
            message = data["choices"][0]["message"]
            text = (message.get("content") or "").strip()
            if not text and message.get("reasoning_content"):
                # 兼容只返回推理字段、未给 content 的 OpenAI 服务。
                text = message["reasoning_content"].strip()
            if not text:
                raise RuntimeError(f"响应缺少文本内容：{str(data)[:300]}")
            print(
                f"[captcha] 视觉模型响应：HTTP {resp.status_code}，"
                f"耗时 {time.perf_counter() - started:.1f}s",
                flush=True,
            )
            break
        except Exception as exc:
            elapsed = time.perf_counter() - started
            print(
                f"[captcha] 视觉模型调用失败（耗时 {elapsed:.1f}s）：{exc}",
                flush=True,
            )
            if attempt < max_attempts - 1:
                print("[captcha] 3s 后重试", flush=True)
                time.sleep(3)
    return text


def _vision_answer(image_path, full_image=False, multi=False):
    """把截图发给多模态模型，返回答案编号列表（1~6）；失败返回 None。

    multi=True 时题目为「选择所有符合描述的图片」，取模型给出的全部编号。
    """
    if full_image:
        print("[captcha] 弹窗裁剪失败，本次发送整窗截图（压缩后）",
              flush=True)
    text = vision_chat(image_path, PROMPT_MULTI if multi else PROMPT)
    if text is None:
        return None

    # 模型可能先输出推理文字再给结论（如「答案是**2**」），取最后出现的编号
    digits = re.findall(r"[1-6]", text)
    if not digits:
        print(f"[captcha] 模型未返回有效编号：{text!r}", flush=True)
        return None
    if multi:
        uniq = sorted({int(d) for d in digits})
        # 模型偶尔无视指令复述 1~6 全部编号：视为无效，按失败重试
        if len(uniq) >= 6:
            print(f"[captcha] 多选答案异常（几乎全选）：{text!r}", flush=True)
            return None
        return uniq
    return [int(digits[-1])]


def _crop_dialog(image_path, out_path):
    """裁出校验弹窗区域（标题栏到确定按钮），减少发给模型的内容。

    确定按钮色带识别不到时（动画中间态/主题色偏差），按弹窗宽度估算
    高度兜底：作答只需要标题描述词和 6 张图网格，不需要确定按钮。
    """
    from PIL import Image
    from sub.weread_ui import _find_dialog_bands
    img = Image.open(image_path).convert("RGB")
    w, h = img.size
    header, confirm = _find_dialog_bands(img)
    if header is None:
        return False
    x0 = max(0, header[2] - 12)
    x1 = min(w, header[3] + 12)
    y0 = max(0, header[0] - 8)
    if confirm is not None:
        y1 = min(h, confirm[1] + 8)
    else:
        y1 = min(h, header[0] + int((x1 - x0) * 1.6))
    box = (x0, y0, x1, y1)
    # 蓝色带识别异常时（几何错乱）不裁剪，退回全图（压缩后发送）
    if box[2] <= box[0] or box[3] <= box[1]:
        return False
    try:
        img.crop(box).save(out_path)
    except ValueError:
        return False
    return True


def _dialog_visible(image_path):
    # 必须通过 OCR/AX 确认是真实验证码；蓝色配图不再算弹窗
    return captcha_dialog_present(image_path)


def captcha_visible_now():
    """只读检查当前是否已有真实验证码弹窗，供导航前快速让位。"""
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        if screenshot_weread(tmp) is None:
            return False
        return bool(_dialog_visible(tmp))
    except Exception:
        return False
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _confirm_gone_passed(tmp, rounds_used, answered=1):
    """弹窗疑似消失：间隔 2s 复查两次确认，再退回公众号页复核。

    返回 True 表示复核后不再弹窗，校验已通过。
    （弹窗消失常见于最后一轮答案正确、服务端直接关闭校验。）
    answered=0 表示整个流程从未成功点过候选图：弹窗多半只是被导航
    关掉/未真正触发，不能判定通过，否则会立刻续爬再次触发风控。
    """
    time.sleep(2.0)
    if screenshot_weread(tmp) is not None and _dialog_visible(tmp):
        return False
    time.sleep(2.0)
    if screenshot_weread(tmp) is not None and _dialog_visible(tmp):
        return False
    print("[captcha] 弹窗已消失，退回主界面重进公众号页复核", flush=True)
    reopened = reopen_accounts_page()
    if not reopened:
        print("[captcha] 未能确认回到公众号页，复核不通过（不判定校验成功）",
              flush=True)
        return False
    for _ in range(2):
        time.sleep(3.0)
        if screenshot_weread(tmp) and _dialog_visible(tmp):
            return False
    if answered == 0:
        print("[captcha] 全程未成功选图，弹窗可能未真正触发，"
              "不判定校验通过（将重新导航再试）", flush=True)
        return False
    print(f"[captcha] 校验通过（共 {rounds_used} 轮）", flush=True)
    return True


def _save_selfcheck_snapshot(image_path, round_no):
    """自检异常时保留当前弹窗截图，便于核对是否误判/旧图/坐标漂移。"""
    try:
        log_dir = Path.home() / ".wechat_crawler" / "logs" / "captcha_selfcheck"
        log_dir.mkdir(parents=True, exist_ok=True)
        target = log_dir / f"r{round_no:03d}_{int(time.time())}.png"
        with open(image_path, "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
        # 最多保留 20 张，避免长期运行占满磁盘
        files = sorted(log_dir.glob("*.png"), key=lambda p: p.stat().st_mtime)
        for old in files[:-20]:
            try:
                old.unlink()
            except OSError:
                pass
        return str(target)
    except Exception:
        return ""


def _save_nodialog_snapshot(image_path):
    """no_dialog/空截图时留档，便于核对 app 实际截到的像素（最多 10 张）。"""
    try:
        log_dir = Path.home() / ".wechat_crawler" / "logs" / "captcha_debug"
        log_dir.mkdir(parents=True, exist_ok=True)
        target = log_dir / f"nodialog_{int(time.time())}.png"
        with open(image_path, "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
        files = sorted(log_dir.glob("*.png"), key=lambda p: p.stat().st_mtime)
        for old in files[:-10]:
            try:
                old.unlink()
            except OSError:
                pass
        return str(target)
    except Exception:
        return ""


def _request_screen_capture_once():
    """空截图（屏幕录制权限实际失效）时一次性拉起系统授权框，10 分钟冷却。"""
    global _SCREEN_REQUEST_AT
    now = time.time()
    if now - _SCREEN_REQUEST_AT < 600:
        return
    _SCREEN_REQUEST_AT = now
    try:
        from Quartz import CGRequestScreenCaptureAccess
        CGRequestScreenCaptureAccess()
    except Exception:
        pass


def _captcha_selfcheck(image_path, round_no, answered, answers, shot_signatures):
    """超过 10 轮后的确定性自检，不再继续盲目让模型作答。

    返回 (ok, problems)。ok=True 仅表示弹窗结构、OCR、图块、按钮和
    最近截图都正常；答案本身是否正确仍由服务端校验结果决定。
    """
    problems = []
    info = []
    if not (screenshot_weread(image_path) and os.path.exists(image_path)):
        return False, ["无法截取微信读书窗口"]

    prompt_ok = _dialog_visible(image_path)
    confirm = find_confirm_button_in_image(image_path)
    tiles = find_captcha_tiles(image_path)
    if not prompt_ok:
        problems.append("OCR/AX 未能确认验证码标题")
    if confirm is None:
        problems.append("未能确认「确定」按钮")
    if not tiles or len(tiles) != 6:
        problems.append("未定位到完整 6 宫格")
    if answered == 0:
        problems.append("从未成功选图")

    # 读取标题文字用于日志证据（只记录短文本，不输出整屏）
    try:
        from PIL import Image

        with Image.open(image_path) as im:
            img = im.convert("RGB")
        header, _ = _find_dialog_bands(img)
        if header is not None:
            y0, y1, x0, x1 = header
            dw = max(1, x1 - x0)
            texts = [
                t for t, bx0, by0, bx1, by1 in _ocr_text_boxes(image_path)
                if x0 - 20 <= (bx0 + bx1) / 2 <= x1 + 20
                and y0 - 20 <= (by0 + by1) / 2 <= y1 + dw
            ]
            if texts:
                info.append("标题区=" + " / ".join(texts[:2])[:80])
    except Exception as exc:
        problems.append(f"OCR 读取异常:{type(exc).__name__}")

    recent = answers[-10:]
    if len(recent) >= 8 and len(set(recent)) == 1:
        problems.append(f"最近 {len(recent)} 轮答案完全相同({recent[0]})")

    # 最近 3 张截图完全一致：可能页面冻结、截图失败后复用旧文件，
    # 或点击根本没有作用。允许两张相同（部分题目点击后界面不变），
    # 但连续 3 张相同必须报警。
    import hashlib

    try:
        with open(image_path, "rb") as f:
            digest = hashlib.sha1(f.read()).hexdigest()
        shot_signatures.append(digest)
        del shot_signatures[:-3]
        if len(shot_signatures) >= 3 and len(set(shot_signatures)) == 1:
            problems.append("连续 3 次自检截图完全相同（疑似卡死/点击无效）")
    except OSError:
        pass

    snap = _save_selfcheck_snapshot(image_path, round_no) if problems else ""
    print(f"[captcha] 第 {round_no} 轮自检："
          f"{'通过' if not problems else '异常'}；"
          f"成功选图 {answered} 次，最近答案 {recent[-6:]}；"
          + "；".join(info)
          + ("；问题=" + " | ".join(problems) if problems else "")
          + (f"；现场={snap}" if snap else ""), flush=True)
    return not problems, problems


def _captcha_blocked_by_hidden_window():
    """窗口最小化/在其他桌面时，禁止真实鼠标答题和自动恢复窗口。"""
    try:
        from sub.weread_ui import _find_weread_window_number

        return _find_weread_window_number(onscreen_only=True) is None
    except Exception:
        return False


def _record_outcome(outcome, ok, reason, detail="", **fields):
    """记录可判断的恢复结果；outcome 为可选 dict，旧调用方不受影响。"""
    if outcome is not None:
        outcome.update({"ok": bool(ok), "reason": reason,
                        "detail": str(detail or "")[:300]})
        outcome.update(fields)
    return bool(ok)


def solve_once(max_rounds=None, wait_first=150.0, account_name=None,
               outcome=None, trigger_entry=True):
    """执行一次求解，并通过可选 outcome 返回可判断的失败原因。"""
    if outcome is not None:
        outcome.clear()
        outcome.update({"ok": False, "reason": "", "detail": ""})
    ok = _solve_once_impl(max_rounds=max_rounds, wait_first=wait_first,
                          account_name=account_name, outcome=outcome,
                          trigger_entry=trigger_entry)
    if outcome is not None:
        outcome["ok"] = bool(ok)
        if ok:
            outcome["reason"] = "solved"
        elif not outcome.get("reason"):
            outcome["reason"] = "captcha_failed"
    return ok


def _solve_once_impl(max_rounds=None, wait_first=150.0, account_name=None,
                     outcome=None, trigger_entry=True):
    """等待并自动作答校验弹窗；每轮间隔 5~10 秒。

    轮数 WEREAD_CAPTCHA_ROUNDS：默认 0 = 不设固定上限，但第 11 轮起
    每 10 轮强制自检；连续两次自检异常会重启导航/退出本轮，交回同步
    侧退避重试，不再无限盲答。设为正数时超出该轮数转人工。
    模型连续识别失败 ≥3 次转人工（避免模型故障时空转）。
    WEREAD_MANUAL_CAPTCHA=1 时手动处理：不调模型，人工选图，脚本点「确定」。
    返回 True 表示校验已通过（或本就无弹窗）。
    """
    if max_rounds is None:
        max_rounds = int(os.getenv("WEREAD_CAPTCHA_ROUNDS", "0"))
    global LAST_BLOCKED_HIDDEN
    LAST_BLOCKED_HIDDEN = False
    if manual_mode():
        print(f"[captcha] 手动处理模式（{vision_description()}）："
              "请在微信读书客户端完成选图，脚本自动点「确定」", flush=True)
        ok = wait_and_click_confirm_image(timeout=600.0)
        _record_outcome(outcome, ok, "solved" if ok else "manual_pending")
        return ok
    if not vision_enabled():
        print("[captcha] 云端视觉模型未配置 API key，选图转人工，"
              "选完后脚本自动点「确定」", flush=True)
        ok = wait_and_click_confirm_image(timeout=300.0)
        _record_outcome(outcome, ok, "solved" if ok else "manual_pending")
        return ok

    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    answered = 0  # 成功点过候选图的轮数：判定"校验通过"的必要条件
    answers = []  # 每轮模型给出的编号，供自检发现长期重复
    shot_signatures = []
    failed_selfchecks = 0
    reopen_failures = 0
    screenshot_failures = 0
    initial_screenshots_ok = 0
    selfcheck_every = max(1, int(os.getenv("WEREAD_CAPTCHA_SELFCHECK_EVERY", "10")))
    selfcheck_start = max(2, int(os.getenv("WEREAD_CAPTCHA_SELFCHECK_AFTER", "10")))
    try:
        # 先等弹窗出现（导航触发校验有延迟）。
        # 35s 仍无弹窗就主动点重试/阅读/目标条目，避免停在搜索页干等。
        wait_first = float(os.getenv("WEREAD_CAPTCHA_WAIT_FIRST", str(wait_first)))
        deadline = time.time() + wait_first
        last_trigger = time.time()
        while time.time() < deadline:
            if _captcha_blocked_by_hidden_window():
                print("[captcha] 等待弹窗期间窗口最小化：停止 UI 恢复流程，"
                      "不导航、不调模型、不点击", flush=True)
                LAST_BLOCKED_HIDDEN = True
                _record_outcome(outcome, False, "hidden",
                                "window not onscreen")
                return False
            if screenshot_weread(tmp) is not None:
                initial_screenshots_ok += 1
                if _dialog_visible(tmp):
                    break
            if trigger_entry and time.time() - last_trigger >= 35.0:
                last_trigger = time.time()
                try:
                    from sub.weread_ui import trigger_verification_entry

                    if trigger_verification_entry(account_name=account_name):
                        print("[captcha] 主动触发后检测到验证码弹窗", flush=True)
                        break
                except Exception as exc:
                    print(f"[captcha] 主动触发入口失败：{exc}", flush=True)
            time.sleep(2.0)
        else:
            if initial_screenshots_ok > 0:
                # 截图"成功"却检测不到弹窗：区分真无弹窗 vs 空截图。
                # 屏幕录制权限对重打包后的新二进制实际失效时，screencapture
                # 仍返回合法 PNG（窗框+壁纸）但微信读书窗口内容被抹空，
                # 表现为既无蓝色带也几乎无 OCR 文字。
                text_count = 0
                try:
                    text_count = len(_ocr_text_boxes(tmp))
                except Exception:
                    text_count = 0
                band_found = False
                try:
                    from PIL import Image
                    with Image.open(tmp) as im:
                        hdr, _cfm = _find_dialog_bands(im.convert("RGB"))
                        band_found = hdr is not None
                except Exception:
                    band_found = False
                saved = _save_nodialog_snapshot(tmp)
                if text_count < 5 and not band_found:
                    print(f"[captcha] 截图内容为空（OCR {text_count} 条文字、"
                          f"无蓝色带）：屏幕录制权限可能已失效，无法捕获微信读书"
                          f"窗口内容。留档={saved}；已尝试拉起系统授权框", flush=True)
                    _request_screen_capture_once()
                    try:
                        from sub import notifications
                        notifications.notify(
                            title="公众号爬虫：屏幕录制权限失效",
                            message="验证码截图内容为空。请在 系统设置→隐私与安全性"
                                    "→屏幕录制 中关闭再开启「微信公众号」，然后重启 app",
                        )
                    except Exception:
                        pass
                    _record_outcome(outcome, False, "blank_capture",
                                    f"OCR {text_count} texts, band={band_found}; "
                                    f"saved={saved}",
                                    screenshots_ok=initial_screenshots_ok)
                else:
                    print(f"[captcha] 等待校验弹窗超时：截图可用"
                          f"（OCR {text_count} 条文字、蓝带={band_found}），"
                          f"未检测到弹窗；留档={saved}", flush=True)
                    _record_outcome(outcome, False, "no_dialog",
                                    f"{initial_screenshots_ok} successful screenshots",
                                    screenshots_ok=initial_screenshots_ok)
            else:
                print("[captcha] 等待校验弹窗超时：没有一次截图成功，"
                      "不能判定为无弹窗", flush=True)
                _record_outcome(outcome, False, "screenshot_failed",
                                "no successful window screenshot",
                                screenshots_ok=0)
            # 不能把「没看到弹窗」当通过：可能是 -2041 等其他限制、
            # 导航未触发或弹窗被拦截。返回 False 让同步侧退避后重试，
            # 避免误报「校验通过」并立刻高频请求。
            return False

        round_no = 0
        model_failures = 0  # 连续识别失败次数：≥3 视为模型故障，转人工
        while True:
            round_no += 1
            if max_rounds and round_no > max_rounds:
                round_no -= 1
                break
            if round_no > 1:
                time.sleep(random.uniform(5.0, 10.0))

            # 每轮先重新截图：不能拿等待前的旧图让模型识别新题
            if screenshot_weread(tmp) is None:
                screenshot_failures += 1
                if screenshot_failures >= 3:
                    print("[captcha] 连续 3 次截图失败，停止本轮并交回同步侧退避",
                          flush=True)
                    return False
                print(f"[captcha] 本轮截图失败（连续 {screenshot_failures}/3），"
                      "2s 后重试", flush=True)
                time.sleep(2.0)
                continue
            screenshot_failures = 0
            if not _dialog_visible(tmp):
                # 弹窗消失：复查并重新进入公众号页验证是否真的通过。
                # 复核失败就回到循环顶部，绝不能继续对没有弹窗的截图答题。
                if _confirm_gone_passed(tmp, round_no - 1, answered):
                    return True
                if _captcha_blocked_by_hidden_window():
                    print("[captcha] 弹窗已消失，但窗口最小化无法完成复核；"
                          "不判定通过，结束本轮并退避，保持窗口最小化",
                          flush=True)
                    return False
                reopen_failures += 1
                if reopen_failures >= 2:
                    print("[captcha] 连续 2 次无法回到公众号页复核，"
                          "停止本轮并交回同步侧退避，不再反复重启客户端",
                          flush=True)
                    return False
                continue

            reopen_failures = 0

            # 腾讯六宫格没有可 AXPress 的图片节点，PID 定向点击实测无效，
            # 只能真实全局鼠标。用户要求最小化时绝不弹窗/不动当前桌面，
            # 因此这里不调模型、不点击、不重启，直接交回同步侧退避。
            if _captcha_blocked_by_hidden_window():
                print("[captcha] 微信读书已最小化/不在当前桌面："
                      "为避免弹窗和移动鼠标，暂停自动作答并退避；"
                      "恢复窗口可见后会自动继续", flush=True)
                LAST_BLOCKED_HIDDEN = True
                return False

            # 第 11 轮首次自检，之后每 10 轮一次（11/21/31…）。
            # 自检异常先重启客户端并重新导航；连续两次异常则结束本轮，
            # 交回同步侧退避重试，避免无限消耗模型调用和乱点鼠标。
            if (round_no > selfcheck_start
                    and (round_no - selfcheck_start - 1) % selfcheck_every == 0):
                ok, problems = _captcha_selfcheck(
                    tmp, round_no, answered, answers, shot_signatures
                )
                if not ok:
                    failed_selfchecks += 1
                    if failed_selfchecks >= 2:
                        print("[captcha] 连续两次自检异常，停止本轮自动作答，"
                              "交回同步侧退避后重新导航", flush=True)
                        return False
                    print("[captcha] 自检异常，执行恢复：重启微信读书并重新导航",
                          flush=True)
                    try:
                        from sub.weread_ui import navigate_to_verification

                        nav_ok = navigate_to_verification(
                            account_name=account_name
                        )
                    except Exception as exc:
                        print(f"[captcha] 自检后重新导航异常：{exc}", flush=True)
                        nav_ok = False
                    if not nav_ok:
                        if _confirm_gone_passed(tmp, round_no - 1, answered):
                            return True
                        print("[captcha] 自检后的恢复导航未触发校验，"
                              "结束本轮并等待同步重试", flush=True)
                        return False
                    # 新弹窗/新题目：重置轮次与答案统计，但保留失败次数，
                    # 若下一次自检仍异常就不再循环重启。
                    round_no = 0
                    answered = 0
                    answers.clear()
                    shot_signatures.clear()
                    model_failures = 0
                    continue
                failed_selfchecks = 0

            fd2, dialog = tempfile.mkstemp(suffix=".png")
            os.close(fd2)
            try:
                # 裁剪失败/异常时退回全图识别，不让单轮截图问题打断作答
                cropped = False
                try:
                    cropped = _crop_dialog(tmp, dialog)
                except Exception as exc:
                    print(f"[captcha] 裁剪弹窗异常，改用全图识别：{exc}",
                          flush=True)
                # 标题含「所有/全部」= 多选题，需要点选全部符合的图
                try:
                    title = captcha_dialog_title(dialog if cropped else tmp)
                except Exception:
                    title = ""
                multi = any(w in title for w in _MULTI_TITLE_WORDS)
                if multi:
                    print(f"[captcha] 检测到多选题：{title!r}", flush=True)
                idx = _vision_answer(dialog if cropped else tmp,
                                     full_image=not cropped, multi=multi)
            finally:
                try:
                    os.remove(dialog)
                except OSError:
                    pass

            if idx is None:
                model_failures += 1
                if model_failures >= 3:
                    print(f"[captcha] 连续 {model_failures} 轮识别失败，"
                          "模型疑似故障，转人工（选完自动点确定）",
                          flush=True)
                    return wait_and_click_confirm_image(timeout=300.0)
                print(f"[captcha] 第 {round_no} 轮识别失败"
                      f"（连续 {model_failures} 次），稍后重试", flush=True)
                continue
            model_failures = 0
            answers.append(tuple(idx))

            if _captcha_blocked_by_hidden_window():
                print("[captcha] 识别期间窗口被最小化，放弃本轮选图，"
                      "不移动鼠标/不恢复窗口", flush=True)
                LAST_BLOCKED_HIDDEN = True
                return False

            print(f"[captcha] 第 {round_no} 轮答案：图片 "
                  f"{', '.join(map(str, idx))}", flush=True)
            for _ in range(2):
                if select_captcha_images(idx, confirm=True):
                    answered += 1
                    break
                # 弹窗切换瞬间截图可能找不到网格：等 1.5s 复查，
                # 弹窗已消失就交给下一轮的复核流程，否则重试选图
                time.sleep(1.5)
                if not (screenshot_weread(tmp) and _dialog_visible(tmp)):
                    break
            time.sleep(2.0)  # 点完确定等 2s，下一轮循环判断还需不需要选图

        # 轮次用完（仅设置了 WEREAD_CAPTCHA_ROUNDS 上限时到达）：
        # 最后一轮选图后弹窗可能已直接关闭（答案其实正确），
        # 复核后再判定是否真的失败，避免误转人工
        if _confirm_gone_passed(tmp, round_no, answered):
            return True

        print(f"[captcha] {round_no} 轮自动作答未通过，转人工处理"
              "（人工选图，脚本自动点「确定」）", flush=True)
        return wait_and_click_confirm_image(timeout=300.0)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def solve_async(on_success=None, **kwargs):
    """后台线程执行 solve_once；成功后调用 on_success 通知调用方。"""

    def _run():
        try:
            ok = solve_once(**kwargs)
        except Exception as exc:
            # 求解线程兜底：任何异常都不让线程崩溃，转人工流程
            print(f"[captcha] 自动作答异常，转人工（选完自动点确定）：{exc}",
                  flush=True)
            try:
                ok = wait_and_click_confirm_image(timeout=300.0)
            except Exception:
                ok = False
        # 无论成功失败都必须回调：失败时回调方会安排重试定时器；
        # 不回调会让同步主循环一直以为求解仍在进行，永久等待。
        if on_success:
            try:
                on_success(bool(ok))
            except Exception as exc:
                print(f"[captcha] 唤醒回调失败：{exc}", flush=True)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread
