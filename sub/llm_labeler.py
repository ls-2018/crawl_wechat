# -*- coding: utf-8 -*-
"""文章标签大模型终审客户端。

业务规则只负责给出高召回建议；本模块调用本地 Ollama（默认）或 OpenAI 兼容
服务，输出最终标签、是否建议自动已读、置信度和中文理由。

该模块不直接读写 MySQL，也不依赖 Flask，便于 CLI、采集 worker 和 Web 复用。
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

import requests

# 导入配置模块会加载项目 .env 和 ~/.wechat_crawler/conf/wx.yaml。
from weread_crawler import config  # noqa: F401

PROMPT_VERSION = "article_labels_v4"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_OLLAMA_MODEL = "qwen2.5:3b"

SYSTEM_PROMPT = """你是微信公众号文章分类与“是否低兴趣可自动已读”终审助手。
请只依据文章真实主题判断，不要被比喻、关键词堆砌、页脚推广语误导。

可选标签目录（code=名称：说明，auto_read=1 表示用户明确不感兴趣、确认命中后可标记已读）：
{catalog}

判定要求：
1. labels 优先从给定 code 中选择，可多选；若文章主题不属于任何现有 code，请**大胆返回新的英文 snake_case code**（如 cloud_native、ai_agent、edge_computing、observability、supply_chain_security），系统会自动创建并标记为非系统标签，auto_read 默认为 0；确实没有任何技术或可归类主题时只选 uncategorized。已有 code 必须精确匹配，不得重新发明同义 code（例如 C++、golang、python 已存在，不要再造 cpp、go、py 作为新 code）。
新 code 命名要求：全小写、下划线分隔、以字母开头、不超过 48 字符，例如 "database_optimization"、"k8s_operator"、"llm_inference"。
2. 技术文章里出现的“之旅/旅行/镜头/焦虑/朋友圈/招聘系统/广告系统/直播带货比喻”等，若只是技术主题的比喻或系统实现，不得归入旅游、摄影、生活、招聘、广告等标签。
3. 卖课：必须有真实课程/训练营/私教/付费专栏销售或转化意图；免费公开课、技术教程、课程更新通知不算。
4. 广告推广：必须有明确商品/优惠/扫码购买/商务合作/真实带货；云服务技术文章、节日问候、营销技术实现不算。
5. 算法原理：文章核心是讲解数据结构、算法原理、复杂度、经典推导；普通 LeetCode/力扣题解不算。
6. 招聘活动：真实招聘/校招/社招/内推/宣讲/简历投递；招聘行业新闻、招聘系统技术实现不算。
7. 面试题、面试官对话、Offer、跳槽、薪资、裁员、职业复盘等归 career_talk；即使标题使用“灵魂拷问”“当场发 Offer”等夸张营销措辞，也不能仅凭标题风格判定为卖课或广告。
8. 卖课/广告必须在标题、摘要或正文中找到明确转化证据，例如付费课程/训练营/私教/报名入口/价格/购买链接/二维码/优惠/商务合作；不得推测“文章可能在推销课程”。
9. 技术框架、源码、中间件、数据库、算法题解等应按真实技术主题分类；例如 innodb_ruby 是 Ruby 工具/生态时可归 ruby，不能仅因内容讲解存储结构就改判 algorithm_principle。
10. 规则系统会提供高召回建议和命中原因，但规则可能误判；你必须独立核对文章证据。若规则建议与文章证据冲突，以文章证据为准；若证据不足，应输出 uncategorized 并给低置信度。
11. **多语言技术名词**：#embed、coroutines、modules、concepts 等是 C++ 与 Go 等多语言共有的特性；判定时以文章明确提及的语言标准（如 C++20/C++23/C++26）为准，不得仅凭某个通用特性的名字就归到特定语言。例如标题 "C++29 新功能 #embed" 归 C++，不归 golang。
12. auto_read 只有在至少一个 auto_read=1 的标签被“明确确认命中”时才为 true；不确定时为 false。
13. confidence 表示标签集合和自动已读结论的整体置信度。证据不足、边界模糊、模型输出为空或正文截断严重时必须低于 0.60；有明确文本证据时才可高于 0.80。

输出格式：
- 单篇文章：只输出一个 JSON 对象，不要 markdown 代码块：
{{"labels":["code"],"auto_read":false,"confidence":0.0,"topic":"一句话主题","reason":"简短判定理由"}}
- 多篇文章：只输出一个 JSON 对象：
{{"results":[{{"article_id":123,"labels":["code"],"auto_read":false,"confidence":0.0,"topic":"一句话主题","reason":"简短理由"}}]}}
必须为输入中的每一个 article_id 返回一条结果。"""


class LLMLabelError(RuntimeError):
    """大模型服务不可用或返回无法解析。"""


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return str(value).strip() if value is not None and str(value).strip() else default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(_env(name, str(default))))
    except (TypeError, ValueError):
        return default


def resolve_config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """解析模型配置；业务代码不要硬编码模型地址。"""
    overrides = overrides or {}
    provider = str(
        overrides.get("provider")
        or _env("LABEL_LLM_PROVIDER")
        or "ollama"
    ).strip().lower()

    if provider == "ollama":
        base_url = str(
            overrides.get("base_url")
            or _env("LABEL_OLLAMA_BASE_URL")
            or _env("WEREAD_OLLAMA_BASE_URL")
            or DEFAULT_OLLAMA_BASE_URL
        ).rstrip("/")
        model = str(
            overrides.get("model")
            or _env("LABEL_LLM_MODEL")
            or _env("LABEL_OLLAMA_MODEL")
            or DEFAULT_OLLAMA_MODEL
        ).strip()
        api_key = "ollama"
        timeout = float(overrides.get("timeout") or _env_float("LABEL_LLM_TIMEOUT", 60.0))
    else:
        base_url = str(
            overrides.get("base_url")
            or _env("LABEL_LLM_BASE_URL")
            or _env("WEREAD_DEEPSEEK_BASE_URL")
            or _env("WEREAD_VISION_BASE_URL")
            or "https://api.deepseek.com/v1"
        ).rstrip("/")
        model = str(
            overrides.get("model")
            or _env("LABEL_LLM_MODEL")
            or _env("WEREAD_DEEPSEEK_MODEL")
            or _env("WEREAD_VISION_MODEL")
            or "deepseek-chat"
        ).strip()
        api_key = (
            str(overrides.get("api_key") or "")
            or _env("LABEL_LLM_API_KEY")
            or _env("WEREAD_DEEPSEEK_API_KEY")
            or _env("WEREAD_VISION_API_KEY")
        )
        timeout = float(overrides.get("timeout") or _env_float("LABEL_LLM_TIMEOUT", 90.0))

    connect_timeout = float(
        overrides.get("connect_timeout")
        or _env_float("LABEL_LLM_CONNECT_TIMEOUT", 5.0)
    )
    concurrency = int(
        overrides.get("concurrency")
        or _env_int("LABEL_LLM_CONCURRENCY", 2)
    )
    max_tokens = int(
        overrides.get("max_tokens")
        or _env_int("LABEL_LLM_MAX_TOKENS", 0)
    )

    config = {
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "timeout": timeout,
        "connect_timeout": connect_timeout,
        "concurrency": concurrency,
        "max_tokens": max_tokens,
        "temperature": float(overrides.get("temperature") or _env_float("LABEL_LLM_TEMPERATURE", 0.05)),
        "batch_size": int(overrides.get("batch_size") or _env_int("LABEL_LLM_BATCH_SIZE", 5)),
        "min_confidence": float(
            overrides.get("min_confidence")
            or _env_float("LABEL_LLM_MIN_CONFIDENCE", 0.60)
        ),
        "max_chars": int(overrides.get("max_chars") or _env_int("LABEL_LLM_MAX_CHARS", 2200)),
        "prompt_version": PROMPT_VERSION,
    }
    if config["batch_size"] < 1:
        config["batch_size"] = 1
    if config["concurrency"] < 1:
        config["concurrency"] = 1
    elif config["concurrency"] > 4:
        config["concurrency"] = 4
    if config["connect_timeout"] <= 0 or config["connect_timeout"] >= config["timeout"]:
        config["connect_timeout"] = min(5.0, max(1.0, config["timeout"] / 4.0))
    if config["max_tokens"] < 0:
        config["max_tokens"] = 0
    if not 0 <= config["min_confidence"] <= 1:
        config["min_confidence"] = 0.60
    return config


def public_config(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """供 Web/日志展示，禁止带出 API key。"""
    cfg = config or resolve_config()
    return {
        "provider": cfg.get("provider"),
        "base_url": cfg.get("base_url"),
        "model": cfg.get("model"),
        "batch_size": cfg.get("batch_size"),
        "concurrency": cfg.get("concurrency"),
        "min_confidence": cfg.get("min_confidence"),
        "prompt_version": cfg.get("prompt_version"),
    }


def build_catalog(labels: list[dict[str, Any]]) -> str:
    lines = []
    for label in labels:
        code = label.get("code") or f"label_{label.get('id')}"
        lines.append(
            f"- {code}={label['name']}（auto_read={int(label.get('auto_read') or 0)}）："
            f"{label.get('description') or ''}"
        )
    return "\n".join(lines)


def _clean_inline(value: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


def article_payload(article: dict[str, Any], max_chars: int = 2200) -> str:
    title = _clean_inline(str(article.get("title") or "").splitlines()[0], 160)
    digest = _clean_inline(article.get("digest"), 500)
    content = _clean_inline(article.get("content_text"), max_chars)
    return f"标题：{title}\n摘要：{digest}\n正文片段：{content}"


def _rule_suggestion_text(
    article: dict[str, Any],
    rule_suggestions: dict[int, dict[str, Any]] | None = None,
) -> str:
    if not rule_suggestions:
        return ""
    suggestion = rule_suggestions.get(int(article["id"])) or {}
    codes = [str(x) for x in suggestion.get("codes") or [] if str(x).strip()]
    reasons = [str(x) for x in suggestion.get("reasons") or [] if str(x).strip()]
    if not codes and not reasons:
        return ""
    lines = ["规则系统建议（仅供核对，可能误判）："]
    if codes:
        lines.append("- 建议 labels：" + ", ".join(codes))
    if reasons:
        lines.append("- 命中原因：" + "；".join(reasons[:4])[:800])
    return "\n".join(lines) + "\n"


def build_user_content(
    articles: list[dict[str, Any]],
    max_chars: int = 2200,
    rule_suggestions: dict[int, dict[str, Any]] | None = None,
) -> str:
    blocks = []
    for article in articles:
        aid = int(article["id"])
        prefix = _rule_suggestion_text(article, rule_suggestions)
        body = f"### article_id={aid}\n{prefix}{article_payload(article, max_chars)}"
        blocks.append(body)
    if len(articles) == 1:
        return blocks[0].removeprefix("### article_id=" + str(int(articles[0]["id"])) + "\n")
    return "\n\n".join(blocks)


def parse_json_lenient(text: str) -> dict[str, Any] | list[Any]:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    start_obj, end_obj = text.find("{"), text.rfind("}")
    start_arr, end_arr = text.find("["), text.rfind("]")
    candidates = []
    if start_obj >= 0 and end_obj > start_obj:
        candidates.append(text[start_obj:end_obj + 1])
    if start_arr >= 0 and end_arr > start_arr:
        candidates.append(text[start_arr:end_arr + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    raise LLMLabelError("模型未返回可解析 JSON")


def _extract_message(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    choices = data.get("choices") or []
    if not choices:
        raise LLMLabelError("模型响应缺少 choices")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if content is None:
        # 某些兼容服务把文本放在 reasoning 字段；正常 qwen2.5 不会走到这里。
        content = message.get("reasoning") or ""
    usage = data.get("usage") or {}
    return str(content), usage


def post_chat(
    articles: list[dict[str, Any]],
    labels: list[dict[str, Any]],
    config: dict[str, Any],
    rule_suggestions: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """调用一次 chat/completions；不做业务降级。"""
    catalog = build_catalog(labels)
    body: dict[str, Any] = {
        "model": config["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT.format(catalog=catalog)},
            {
                "role": "user",
                "content": build_user_content(
                    articles,
                    int(config["max_chars"]),
                    rule_suggestions=rule_suggestions,
                ),
            },
        ],
        "temperature": float(config["temperature"]),
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    requested_max_tokens = int(config.get("max_tokens") or 0)
    if requested_max_tokens <= 0:
        # 中文 JSON 每篇约 200-300 tokens；限制异常长篇输出，但给批量结果留足空间。
        requested_max_tokens = min(4096, max(700, 220 * len(articles) + 260))
    body["max_tokens"] = requested_max_tokens
    headers = {"Content-Type": "application/json"}
    if config.get("api_key"):
        headers["Authorization"] = f"Bearer {config['api_key']}"

    url = config["base_url"].rstrip("/") + "/chat/completions"
    started = time.perf_counter()
    last_error: Exception | None = None
    data: dict[str, Any] | None = None

    for attempt in range(2):
        try:
            response = requests.post(
                url,
                headers=headers,
                json=body,
                timeout=(
                    float(config.get("connect_timeout") or 5.0),
                    float(config["timeout"]),
                ),
            )
            if response.status_code in (400, 404) and "response_format" in body:
                body.pop("response_format", None)
                continue
            if response.status_code >= 500:
                raise LLMLabelError(f"HTTP {response.status_code}: {response.text[:300]}")
            if not response.ok:
                raise LLMLabelError(f"HTTP {response.status_code}: {response.text[:500]}")
            data = response.json()
            break
        except (requests.RequestException, ValueError, LLMLabelError) as exc:
            last_error = exc
            if attempt == 0:
                time.sleep(0.8)
                continue
            raise LLMLabelError(f"{type(exc).__name__}: {exc}") from exc
    if data is None:
        raise LLMLabelError(str(last_error or "模型请求失败"))

    content, usage = _extract_message(data)
    parsed = parse_json_lenient(content)
    return {
        "parsed": parsed,
        "usage": usage,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "raw_content": content[:4000],
    }


def _decision_items(parsed: dict[str, Any] | list[Any]) -> dict[int, dict[str, Any]]:
    if isinstance(parsed, list):
        rows = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
        rows = parsed["results"]
    elif isinstance(parsed, dict):
        # 单篇对象；调用方只有在单篇时接受这种形态。
        aid = parsed.get("article_id") or parsed.get("id")
        if aid is not None:
            rows = [parsed]
        else:
            rows = []
    else:
        rows = []

    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("article_id") or row.get("id")
        try:
            aid = int(raw_id)
        except (TypeError, ValueError):
            continue
        result[aid] = row
    return result


def normalize_decision(
    article_id: int,
    row: dict[str, Any],
    labels: list[dict[str, Any]],
    config: dict[str, Any],
    *,
    latency_ms: int = 0,
    usage: dict[str, Any] | None = None,
    raw: str = "",
) -> dict[str, Any]:
    codes_by_code = {l.get("code"): l for l in labels if l.get("code")}
    raw_codes = row.get("labels")
    if raw_codes is None:
        raw_codes = row.get("label") or []
    if isinstance(raw_codes, str):
        raw_codes = [raw_codes]
    if not isinstance(raw_codes, list):
        raw_codes = []

    _SNACK_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")

    codes: list[str] = []
    valid_codes: list[str] = []
    invalid_codes: list[str] = []
    for value in raw_codes:
        code = str(value or "").strip()
        if not code:
            continue
        if code in valid_codes or code in invalid_codes:
            continue
        if code in codes_by_code:
            valid_codes.append(code)
            codes.append(code)
        elif _SNACK_RE.match(code):
            # catalog 外但合法 snake_case → 视为候选新标签，后端会 ensure 创建。
            valid_codes.append(code)
            codes.append(code)
        else:
            invalid_codes.append(code)

    if not codes:
        if "uncategorized" in codes_by_code:
            codes = ["uncategorized"]
        else:
            valid = [str(c) for c in codes_by_code.keys() if c != "uncategorized"]
            if valid:
                codes = [valid[0]]

    try:
        confidence = float(row.get("confidence") if row.get("confidence") is not None else 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    auto_read = bool(row.get("auto_read"))
    topic = _clean_inline(row.get("topic"), 500)
    reason = _clean_inline(row.get("reason"), 1000)
    # catalog 外的新 code 暂时没有 label 行，auto_read 按默认 0 兜底；
    # ensure_label_codes 在后端补建时也是 auto_read=0，口径一致。
    label_auto_read = any(
        int((codes_by_code.get(code) or {}).get("auto_read") or 0) == 1
        for code in codes
    )
    approved = bool(
        valid_codes
        and label_auto_read
        and auto_read
        and confidence >= float(config["min_confidence"])
    )
    if not raw_codes:
        decision_status = "empty_codes"
    elif invalid_codes and not valid_codes:
        decision_status = "invalid_codes"
    elif confidence < float(config["min_confidence"]):
        decision_status = "low_confidence"
    else:
        decision_status = "llm_ok"

    return {
        "article_id": int(article_id),
        "provider": config["provider"],
        "model": config["model"],
        "prompt_version": config["prompt_version"],
        "status": decision_status,
        "llm_codes": codes,
        "invalid_codes": invalid_codes,
        "llm_auto_read": auto_read,
        "label_auto_read": label_auto_read,
        "final_auto_read": approved,
        "confidence": round(confidence, 3),
        "topic": topic,
        "reason": reason,
        "latency_ms": int(latency_ms or 0),
        "usage": usage or {},
        "raw_excerpt": raw[:1000],
        "error": "",
    }


def failed_decision(article_id: int, config: dict[str, Any], error: str,
                    latency_ms: int = 0) -> dict[str, Any]:
    return {
        "article_id": int(article_id),
        "provider": config["provider"],
        "model": config["model"],
        "prompt_version": config["prompt_version"],
        "status": "failed",
        "llm_codes": [],
        "invalid_codes": [],
        "llm_auto_read": False,
        "label_auto_read": False,
        "final_auto_read": False,
        "confidence": 0.0,
        "topic": "",
        "reason": "",
        "latency_ms": int(latency_ms or 0),
        "usage": {},
        "raw_excerpt": "",
        "error": str(error)[:500],
    }


def _classify_chunk(
    chunk: list[dict[str, Any]],
    labels: list[dict[str, Any]],
    config: dict[str, Any],
    rule_suggestions: dict[int, dict[str, Any]] | None = None,
) -> dict[int, dict[str, Any]]:
    """分类一个批量分片；批量响应缺项时自动降级为单篇调用。"""
    results: dict[int, dict[str, Any]] = {}
    rows_by_id: dict[int, dict[str, Any]] = {}
    batch_error = ""
    batch_usage: dict[str, Any] = {}
    batch_latency = 0
    raw = ""

    try:
        response = post_chat(chunk, labels, config, rule_suggestions=rule_suggestions)
        batch_usage = response.get("usage") or {}
        batch_latency = int(response.get("latency_ms") or 0)
        raw = response.get("raw_content") or ""
        rows_by_id = _decision_items(response["parsed"])
    except Exception as exc:  # 批量失败后逐篇重试，避免整批丢失。
        batch_error = f"{type(exc).__name__}: {exc}"
    per_item_latency = max(1, int(batch_latency / max(1, len(chunk))))

    # 缺项兜底不应比主批量等待更久，避免个别坏请求把整个任务拖成小时级长尾。
    single_config = dict(config)
    single_config["timeout"] = min(float(config.get("timeout") or 60.0), 45.0)

    for article in chunk:
        aid = int(article["id"])
        row = rows_by_id.get(aid)
        if row is not None:
            results[aid] = normalize_decision(
                aid,
                row,
                labels,
                config,
                latency_ms=per_item_latency,
                usage=batch_usage,
                raw=raw,
            )
            continue

        # 批量结果缺这一篇：尝试单篇；若整个批量请求失败，也逐篇兜底。
        try:
            single = post_chat(
                [article],
                labels,
                single_config,
                rule_suggestions=rule_suggestions,
            )
            single_rows = _decision_items(single["parsed"])
            single_row = single_rows.get(aid)
            if single_row is None and isinstance(single["parsed"], dict):
                single_row = single["parsed"]
            if single_row is None:
                raise LLMLabelError("单篇响应缺少对应 article_id")
            results[aid] = normalize_decision(
                aid,
                single_row,
                labels,
                config,
                latency_ms=int(single.get("latency_ms") or 0),
                usage=single.get("usage") or {},
                raw=single.get("raw_content") or "",
            )
        except Exception as exc:
            error = batch_error or f"{type(exc).__name__}: {exc}"
            results[aid] = failed_decision(aid, config, error)

    return results


def classify_articles(
    articles: list[dict[str, Any]],
    labels: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
    *,
    rule_suggestions: dict[int, dict[str, Any]] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[int, dict[str, Any]]:
    """分类一批文章；多个分片可有限并发，分片内缺项再逐篇兜底。"""
    if not articles:
        return {}
    cfg = resolve_config(config)
    results: dict[int, dict[str, Any]] = {}
    total = len(articles)
    batch_size = max(1, int(cfg.get("batch_size") or 1))
    chunks = [articles[offset:offset + batch_size] for offset in range(0, total, batch_size)]
    workers = min(max(1, int(cfg.get("concurrency") or 1)), len(chunks))
    completed = 0

    def run_chunk(chunk: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        return _classify_chunk(chunk, labels, cfg, rule_suggestions=rule_suggestions)

    def emit_progress(done: int) -> None:
        if progress:
            try:
                progress(done, total)
            except Exception:
                pass

    if workers == 1:
        for chunk in chunks:
            results.update(run_chunk(chunk))
            completed += len(chunk)
            emit_progress(completed)
        return results

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="llm-batch") as executor:
        future_to_chunk = {executor.submit(run_chunk, chunk): chunk for chunk in chunks}
        for future in as_completed(future_to_chunk):
            chunk = future_to_chunk[future]
            try:
                chunk_results = future.result()
            except Exception as exc:
                chunk_results = {
                    int(article["id"]): failed_decision(
                        int(article["id"]),
                        cfg,
                        f"{type(exc).__name__}: {exc}",
                    )
                    for article in chunk
                }
            results.update(chunk_results)
            completed += len(chunk)
            emit_progress(completed)

    return results
