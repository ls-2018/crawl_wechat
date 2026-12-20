class WeReadError(Exception):
    """微信读书接口返回的业务错误。"""

    def __init__(self, message, code=None, retriable=True):
        super().__init__(message)
        self.code = code
        self.retriable = retriable


class AuthExpired(WeReadError):
    """登录态失效，需要续期或重新扫码。"""


class RiskControl(WeReadError):
    """触发了微信读书的人机校验/风控，重试无意义。"""


import re as _re

AUTH_CODES = {-2010, -2012, -2013}
RISK_CODES = {-2014, -2041}
TRANSIENT_CODES = {-10100}

# 微信读书风控/限频/校验的通用关键词（中英文都覆盖），
# 用于把"未知但看起来像风控"的 errCode 动态升级成 RiskControl。
# 这样微信读书新增 -2031/-2038 等新风控码时我们不会漏判。
_RISK_MSG_RE = _re.compile(
    r"限|频|校验|验证|访问受限|请求过|request.*(limit|denied|restricted)|"
    r"(too\s+many|rate\s+limit|access\s+denied|forbidden|captcha|verify)",
    _re.IGNORECASE,
)


def raise_for_payload(payload, where=""):
    if not isinstance(payload, dict):
        return
    raw = payload.get("errCode", payload.get("errcode", 0))
    try:
        code = int(raw or 0)
    except (TypeError, ValueError):
        code = 0
    if code == 0:
        return
    message = payload.get("errMsg") or payload.get("errmsg") or str(code)
    err_log = payload.get("errLog")
    if err_log:
        message = f"{message}（errLog={err_log}）"
    prefix = f"{where}: " if where else ""
    if code in AUTH_CODES:
        raise AuthExpired(f"{prefix}{code} {message}", code=code)
    if code in RISK_CODES:
        hint = ("需要人机校验，请稍后手动打开微信读书" if code == -2014
                else "文章接口访问受限；暂停高频请求，等待冷却后重试")
        raise RiskControl(f"{prefix}{code} {message}（{hint}）",
                          code=code, retriable=False)
    # ── 未知负数但消息像风控 → 动态升级成 RiskControl ──────────────
    # 原则：负 errCode = 业务错误；其中消息含"限/频/校验/denied"等，
    # 大概率就是微信读书新出的风控码，不能让它走普通 WeReadError 重试。
    if (code < 0
            and code not in TRANSIENT_CODES
            and _RISK_MSG_RE.search(message)):
        raise RiskControl(
            f"{prefix}{code} [未知风控码] {message}",
            code=code, retriable=False,
        )
    raise WeReadError(f"{prefix}{code} {message}", code=code)
