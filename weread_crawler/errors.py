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


AUTH_CODES = {-2010, -2012, -2013}
RISK_CODES = {-2014, -2041}
# 服务端瞬时错误码（如网关 "timeout of 3000ms exceeded"），可原地重试
TRANSIENT_CODES = {-10100}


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
    raise WeReadError(f"{prefix}{code} {message}", code=code)
