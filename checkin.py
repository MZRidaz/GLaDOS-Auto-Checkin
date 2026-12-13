"""
GLaDOS 自动签到脚本
支持多账号、多种推送渠道、浏览器指纹模拟、代理出口、重试机制、日志脱敏
"""
import os
import re
import sys
import time
import random
import hashlib
import hmac
import base64
import urllib.parse
import logging
from typing import List, Dict, Any, Tuple, Optional, Callable
from functools import wraps
import requests
from curl_cffi import requests as cffi_requests

# ==================== 日志配置 ====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("GLaDOS")

# ==================== 配置 ====================
BASE_URL = "https://glados.cloud"
CONSOLE_CHECKIN_URL = f"{BASE_URL}/console/checkin"
CHECKIN_URL = f"{BASE_URL}/api/user/checkin"
STATUS_URL = f"{BASE_URL}/api/user/status"
POINTS_URL = f"{BASE_URL}/api/user/points"
EXCHANGE_URL = f"{BASE_URL}/api/user/exchange"

# 使用 curl_cffi 的 chrome 指纹模拟，不再硬编码旧版 User-Agent，避免 UA 与 TLS 指纹冲突
IMPERSONATE = os.getenv("IMPERSONATE", "chrome").strip() or "chrome"
NAV_HEADERS = {
    "accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
    "referer": f"{BASE_URL}/console",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "same-origin",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
}
API_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
    "origin": BASE_URL,
    "referer": CONSOLE_CHECKIN_URL,
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}
PAYLOAD = {"token": "glados.cloud"}
TIMEOUT = (5, 15)        # 推送请求超时 (连接超时, 读取超时)
CFFI_TIMEOUT = 20        # GLaDOS API 请求超时（秒）
MAX_RETRY = 3
RETRY_MIN_WAIT = 2.0
RETRY_MAX_WAIT = 10.0
MIN_DELAY = 1.5
MAX_DELAY = 3.5
TELEGRAM_MAX_LENGTH = 4000
TELEGRAM_TRUNCATE_LENGTH = 3990
CONTENT_MAX_LENGTH = 3000
COOKIE_MASK_LENGTH = 10
COOKIE_MIN_LENGTH = 24
REPEAT_KEYWORDS = ("repeat", "already", "重复", "已签到", "签到过", "请勿")
_SESS_KEY_RE = re.compile(r"^(?P<prefix>[A-Za-z0-9_.-]+):sess$")
_SIG_KEY_RE = re.compile(r"^(?P<prefix>[A-Za-z0-9_.-]+):sess\.sig$")
AUTH_FAIL_KEYWORDS = (
    "没有权限", "权限不足", "未登录", "登录已失效",
    "unauthorized", "forbidden", "invalid token",
)
BOT_BLOCK_KEYWORDS = (
    "bot", "not allowed", "turnstile", "captcha", "cloudflare", "human",
)
COOKIE_FORMAT_HINT = (
    "期望 Cookie 格式（前缀任意，sess 与 sess.sig 必须成对出现）:\n"
    "  gld:sess=xxxxxx; gld:sess.sig=yyyyyy   （现网签发）\n"
    "  koa:sess=xxxxxx; koa:sess.sig=yyyyyy   （旧版签发）\n"
    "获取方式：登录 https://glados.cloud → F12 → Application → Cookies → 复制完整 Cookie 值"
)
EXCHANGE_PLANS = {
    "plan100": {"points": 100, "days": 10},
    "plan200": {"points": 200, "days": 30},
    "plan500": {"points": 500, "days": 100},
}


class NonJsonResponseError(Exception):
    """响应体不是合法 JSON 时抛出，供重试装饰器捕获。"""


REQUEST_EXCEPTIONS = (
    requests.exceptions.RequestException,
    cffi_requests.RequestsError,
    NonJsonResponseError,
)


# ==================== 工具函数 ====================
def safe_json(resp: Any) -> Dict[str, Any]:
    """安全解析 JSON 响应（用于推送等非关键路径，失败返回空字典）。"""
    try:
        return resp.json()
    except ValueError:
        return {}


def require_json(resp: Any) -> Dict[str, Any]:
    """严格解析 JSON 响应，非 JSON 时抛出可重试异常。"""
    try:
        return resp.json()
    except ValueError as exc:
        snippet = (resp.text or "<空响应>")[:200]
        logger.debug(
            "非 JSON 响应 (status=%s, content-type=%s): %s",
            resp.status_code,
            resp.headers.get("Content-Type"),
            snippet,
        )
        raise NonJsonResponseError(f"非 JSON 响应 (HTTP {resp.status_code})") from exc


def safe_int_str(val: Any, default: str = "-") -> str:
    """安全将值转为整数字符串，失败时返回默认值"""
    try:
        return str(int(val))
    except (TypeError, ValueError):
        try:
            return str(int(float(val)))
        except (TypeError, ValueError):
            return default


def mask_email(email: str) -> str:
    """邮箱脱敏：保留前两个字符和最后一个字符，中间用 *** 替代"""
    if not email or email == "unknown" or "@" not in email:
        return email
    try:
        name, domain = email.rsplit("@", 1)
        if not name:
            return email
        if len(name) <= 3:
            masked_name = "***"
        else:
            masked_name = f"{name[:2]}***{name[-1]}"
        return f"{masked_name}@{domain}"
    except Exception:
        return email


def mask_cookie(cookie: str) -> str:
    """Cookie 脱敏（只显示前后各10个字符）。长度不足 COOKIE_MIN_LENGTH 时整体脱敏。"""
    if not cookie or len(cookie) <= COOKIE_MIN_LENGTH:
        return "***"
    return f"{cookie[:COOKIE_MASK_LENGTH]}...{cookie[-COOKIE_MASK_LENGTH:]}"


def mask_proxy(proxy_url: str) -> str:
    """代理地址脱敏，隐藏鉴权凭证。"""
    try:
        parsed = urllib.parse.urlsplit(proxy_url)
        if parsed.username or parsed.password:
            host = parsed.hostname or ""
            port = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://***@{host}{port}"
        return proxy_url
    except Exception:
        return "***"


def _escape_markdown(text: str) -> str:
    """转义 Markdown 特殊字符，防止外部文本破坏推送格式。"""
    if not text:
        return text
    for ch in ("\\", "`", "*", "_", "#", "[", "]"):
        text = text.replace(ch, f"\\{ch}")
    return text


def parse_earned_points(message: str) -> int:
    """从签到成功响应文本中解析本次获得的积分数。"""
    if not message:
        return 0
    m = re.search(r"got\s+(\d+)\s+points?", message, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"获得\s*(\d+)\s*点", message)
    return int(m.group(1)) if m else 0


def normalize_cookie(cookie: str) -> str:
    """归一化用户粘贴的 Cookie。"""
    c = (cookie or "").strip()
    while len(c) >= 2 and c[0] == c[-1] and c[0] in ('"', "'"):
        c = c[1:-1].strip()
    if c[:7].lower() == "cookie:":
        c = c[7:].strip()
    return c


def parse_session_prefixes(cookie: str) -> Dict[str, Dict[str, bool]]:
    """解析 Cookie 中的会话字段，返回 {前缀: {"sess": bool, "sig": bool}}。"""
    found: Dict[str, Dict[str, bool]] = {}
    for part in (cookie or "").split(";"):
        key = part.strip().split("=", 1)[0].strip()
        if not key:
            continue
        m_sig = _SIG_KEY_RE.match(key)
        if m_sig:
            found.setdefault(m_sig.group("prefix"), {}).setdefault("sig", True)
            continue
        m_sess = _SESS_KEY_RE.match(key)
        if m_sess:
            found.setdefault(m_sess.group("prefix"), {}).setdefault("sess", True)
    return found


def extract_session_prefix(cookie: str) -> Optional[str]:
    """返回 Cookie 中「sess 与 sess.sig 成对」的会话前缀；无有效成对前缀时返回 None。"""
    for prefix, flags in parse_session_prefixes(cookie).items():
        if flags.get("sess") and flags.get("sig"):
            return prefix
    return None


def validate_cookie(cookie: str) -> Tuple[bool, str]:
    """验证 Cookie 是否为合法的 GLaDOS 会话（结构校验，前缀无关）。"""
    cookie = normalize_cookie(cookie)
    if not cookie:
        return False, f"Cookie 为空。{COOKIE_FORMAT_HINT}"
    groups = parse_session_prefixes(cookie)
    complete, incomplete = [], []
    for prefix, flags in groups.items():
        (complete if (flags.get("sess") and flags.get("sig")) else incomplete).append(prefix)
    if complete:
        return True, ""
    actual = ", ".join(sorted(groups.keys())) or "（未解析到任何 :sess / :sess.sig 字段）"
    if incomplete:
        return False, f"Cookie 会话字段不成对：前缀 {incomplete} 缺少 sess 或 sess.sig；实际键名: {actual}。{COOKIE_FORMAT_HINT}"
    return False, f"Cookie 缺少 <前缀>:sess 与 <前缀>:sess.sig 字段；实际键名: {actual}。{COOKIE_FORMAT_HINT}"


def load_cookies_into_session(session: cffi_requests.Session, cookie_str: str) -> None:
    """将 Cookie 写入 CookieJar，保留站点及 Cloudflare 动态下发的 Cookie。"""
    session.cookies.clear()
    for part in cookie_str.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            session.cookies.set(name, value, domain="glados.cloud", path="/")


def is_retryable(exc: Exception) -> bool:
    """判断异常是否可重试：网络异常/429/5xx/非JSON响应可重试，4xx 不可重试。"""
    if isinstance(exc, NonJsonResponseError):
        return True
    resp = getattr(exc, "response", None)
    if resp is not None:
        status = getattr(resp, "status_code", 0)
        if status == 429:
            return True
        if 400 <= status < 500:
            return False
        return 500 <= status < 600
    return isinstance(exc, (requests.exceptions.RequestException, cffi_requests.RequestsError))


def retry_on_failure(max_retries: int = MAX_RETRY, min_wait: float = RETRY_MIN_WAIT,
                     max_wait: float = RETRY_MAX_WAIT):
    """重试装饰器（指数退避，仅对可重试异常重试）"""
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except REQUEST_EXCEPTIONS as e:
                    last_exception = e
                    if attempt < max_retries and is_retryable(e):
                        wait_time = min(min_wait * (2 ** attempt), max_wait)
                        logger.warning("第 %d 次尝试失败: %s，%.1f秒后重试...",
                                       attempt + 1, e, wait_time)
                        time.sleep(wait_time)
                        continue
                    break
            raise last_exception  # type: ignore
        return wrapper
    return decorator


# ==================== 推送函数 ====================
def _push_request(
    name: str,
    url: str,
    *,
    json_payload: Optional[Dict[str, Any]] = None,
    data_payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    success_check: Callable[[Dict[str, Any], requests.Response], bool],
    fail_msg_keys: Tuple[str, ...] = ("message",),
) -> bool:
    """通用推送请求函数，返回是否推送成功。"""
    try:
        if json_payload is not None:
            r = requests.post(url, json=json_payload, headers=headers, timeout=TIMEOUT)
        else:
            r = requests.post(url, data=data_payload, headers=headers, timeout=TIMEOUT)
        if not r.ok:
            logger.warning("%s 推送失败: HTTP %d", name, r.status_code)
            return False
        resp = safe_json(r)
        if success_check(resp, r):
            logger.info("%s 推送成功", name)
            return True
        fail_msg = r.text
        for key in fail_msg_keys:
            if resp.get(key):
                fail_msg = resp[key]
                break
        if fail_msg and len(fail_msg) > 200:
            fail_msg = fail_msg[:200] + "...(已截断)"
        logger.warning("%s 推送失败: %s", name, fail_msg)
        return False
    except Exception as e:  # noqa: BLE001
        logger.warning("%s 推送异常: %s", name, e)
        return False


def push_deer(key: str, title: str, content: str) -> bool:
    """PushDeer 推送"""
    if not key:
        return False
    return _push_request(
        "PushDeer",
        "https://api2.pushdeer.com/message/push",
        json_payload={"pushkey": key, "text": f"{title}\n\n{content}", "type": "text"},
        success_check=lambda resp, r: r.ok and resp.get("code") == 0,
        fail_msg_keys=("message",),
    )


def push_serverchan(key: str, title: str, content: str) -> bool:
    """Server酱推送"""
    if not key:
        return False
    return _push_request(
        "Server酱",
        f"https://sctapi.ftqq.com/{key}.send",
        data_payload={"title": title, "desp": content},
        success_check=lambda resp, r: r.ok and resp.get("code") == 0,
        fail_msg_keys=("message",),
    )


def push_telegram(bot_token: str, chat_id: str, title: str, content: str) -> bool:
    """Telegram Bot 推送"""
    if not bot_token or not chat_id:
        return False
    text = f"{title}\n\n{content}"
    if len(text) > TELEGRAM_MAX_LENGTH:
        text = text[:TELEGRAM_TRUNCATE_LENGTH] + "\n..."
    return _push_request(
        "Telegram",
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        json_payload={"chat_id": chat_id, "text": text},
        success_check=lambda resp, r: r.ok and resp.get("ok"),
        fail_msg_keys=("description",),
    )


def push_pushplus(token: str, title: str, content: str) -> bool:
    """PushPlus 推送"""
    if not token:
        return False
    return _push_request(
        "PushPlus",
        "https://www.pushplus.plus/send",
        json_payload={"token": token, "title": title, "content": content, "template": "html"},
        success_check=lambda resp, r: r.ok and resp.get("code") == 200,
        fail_msg_keys=("msg",),
    )


def push_dingtalk(webhook_url: str, title: str, content: str) -> bool:
    """钉钉机器人推送（支持加签）"""
    if not webhook_url:
        return False
    secret = os.getenv("DINGTALK_SECRET", "")
    if secret:
        timestamp = str(round(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{secret}"
        hmac_code = hmac.new(
            secret.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        separator = "&" if "?" in webhook_url else "?"
        webhook_url = f"{webhook_url}{separator}timestamp={timestamp}&sign={sign}"
    else:
        logger.warning(
            "DINGTALK_WEBHOOK 已配置，但 DINGTALK_SECRET 缺失："
            "将发送无签名请求（若机器人启用了加签校验会失败）"
        )

    return _push_request(
        "钉钉机器人",
        webhook_url,
        json_payload={
            "msgtype": "markdown",
            "markdown": {"title": _escape_markdown(title), "text": f"### {_escape_markdown(title)}\n\n{_escape_markdown(content)}"},
        },
        headers={"Content-Type": "application/json"},
        success_check=lambda resp, r: r.ok and resp.get("errcode") == 0,
        fail_msg_keys=("errmsg",),
    )


def push_feishu(webhook_url: str, title: str, content: str) -> bool:
    """飞书机器人推送（支持加签）"""
    if not webhook_url:
        return False
    data: Dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": _escape_markdown(title)},
                "template": "blue",
            },
            "elements": [{"tag": "markdown", "content": _escape_markdown(content)}],
        },
    }

    secret = os.getenv("FEISHU_SECRET", "")
    if secret:
        timestamp = str(round(time.time()))
        string_to_sign = f"{timestamp}\n{secret}"
        hmac_code = hmac.new(
            string_to_sign.encode("utf-8"),
            b"",
            digestmod=hashlib.sha256,
        ).digest()
        sign = base64.b64encode(hmac_code).decode("utf-8")
        data["timestamp"] = timestamp
        data["sign"] = sign
    else:
        logger.warning(
            "FEISHU_WEBHOOK 已配置，但 FEISHU_SECRET 缺失："
            "将发送无签名请求（若机器人启用了加签校验会失败）"
        )

    return _push_request(
        "飞书机器人",
        webhook_url,
        json_payload=data,
        headers={"Content-Type": "application/json"},
        success_check=lambda resp, r: r.ok and resp.get("code") == 0,
        fail_msg_keys=("msg",),
    )


def push_wecom_bot(webhook_url: str, title: str, content: str) -> bool:
    """企业微信机器人推送"""
    if not webhook_url:
        return False
    return _push_request(
        "企业微信机器人",
        webhook_url,
        json_payload={
            "msgtype": "markdown",
            "markdown": {"content": f"### {_escape_markdown(title)}\n\n{_escape_markdown(content)}"},
        },
        headers={"Content-Type": "application/json"},
        success_check=lambda resp, r: r.ok and resp.get("errcode") == 0,
        fail_msg_keys=("errmsg",),
    )


def push_yunhu(token: str, recv_id: str, title: str, content: str) -> bool:
    """云湖机器人推送"""
    if not token or not recv_id:
        return False
    recv_type = os.getenv("YUNHU_RECV_TYPE", "group")
    if recv_type not in ("group", "private"):
        logger.warning("YUNHU_RECV_TYPE 值 '%s' 非法，应为 'group' 或 'private'，使用默认值 'group'", recv_type)
        recv_type = "group"
    return _push_request(
        "云湖机器人",
        "https://chat-go.jwzhd.com/open-apis/v1/bot/send-message",
        json_payload={
            "token": token,
            "recvId": recv_id,
            "recvType": recv_type,
            "contentType": 1,
            "content": f"**{title}**\n\n{content}",
        },
        headers={"Content-Type": "application/json"},
        success_check=lambda resp, r: r.ok and resp.get("code") == 1,
        fail_msg_keys=("msg", "message"),
    )


PUSH_CHANNELS: List[Tuple[str, List[str], Callable[[str, str], bool]]] = [
    ("PushDeer", ["SENDKEY"],
     lambda t, c: push_deer(os.getenv("SENDKEY", ""), t, c)),
    ("Server酱", ["SERVERCHAN_KEY"],
     lambda t, c: push_serverchan(os.getenv("SERVERCHAN_KEY", ""), t, c)),
    ("Telegram", ["TG_BOT_TOKEN", "TG_CHAT_ID"],
     lambda t, c: push_telegram(os.getenv("TG_BOT_TOKEN", ""), os.getenv("TG_CHAT_ID", ""), t, c)),
    ("PushPlus", ["PUSHPLUS_TOKEN"],
     lambda t, c: push_pushplus(os.getenv("PUSHPLUS_TOKEN", ""), t, c)),
    ("钉钉机器人", ["DINGTALK_WEBHOOK"],
     lambda t, c: push_dingtalk(os.getenv("DINGTALK_WEBHOOK", ""), t, c)),
    ("飞书机器人", ["FEISHU_WEBHOOK"],
     lambda t, c: push_feishu(os.getenv("FEISHU_WEBHOOK", ""), t, c)),
    ("企业微信机器人", ["WECOM_BOT_WEBHOOK"],
     lambda t, c: push_wecom_bot(os.getenv("WECOM_BOT_WEBHOOK", ""), t, c)),
    ("云湖机器人", ["YUNHU_TOKEN", "YUNHU_RECV_ID"],
     lambda t, c: push_yunhu(os.getenv("YUNHU_TOKEN", ""), os.getenv("YUNHU_RECV_ID", ""), t, c)),
]


def push_all(title: str, content: str) -> Tuple[int, int]:
    """推送到所有已配置的通知渠道，返回 (成功数, 已配置数)。"""
    results: List[Tuple[str, bool]] = []
    for name, env_vars, fn in PUSH_CHANNELS:
        if all(os.getenv(v, "").strip() for v in env_vars):
            try:
                ok_push = fn(title, content)
            except Exception as e:  # noqa: BLE001
                logger.warning("%s 推送异常: %s", name, e)
                ok_push = False
            results.append((name, bool(ok_push)))

    configured = [n for n, _ in results]
    success = sum(1 for _, ok_push in results if ok_push)
    if not configured:
        logger.warning("未配置任何推送服务，请在 Secrets 中设置至少一种推送渠道")
    else:
        logger.info("已推送至: %s（成功 %d/%d）", ", ".join(configured), success, len(configured))
    return success, len(configured)


# ==================== 签到逻辑 ====================
def classify_checkin(code: Any, message: str) -> str:
    """判断签到结果: ok / repeat / fail"""
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = -2
    if code == 0:
        return "ok"
    if code == 1:
        return "repeat"
    msg = (message or "").lower()
    if re.search(r"got\s+\d+\s+points?", msg):
        return "ok"
    if any(kw in msg for kw in REPEAT_KEYWORDS):
        return "repeat"
    return "fail"


@retry_on_failure()
def checkin_request(session: cffi_requests.Session) -> Dict[str, Any]:
    """执行签到请求（带重试）"""
    r = session.post(CHECKIN_URL, headers=API_HEADERS, json=PAYLOAD, timeout=CFFI_TIMEOUT)
    r.raise_for_status()
    return require_json(r)


@retry_on_failure()
def api_get(session: cffi_requests.Session, url: str) -> Dict[str, Any]:
    """查询账号状态/积分（带重试）"""
    r = session.get(url, headers=API_HEADERS, timeout=CFFI_TIMEOUT)
    r.raise_for_status()
    return require_json(r)


def warmup_checkin_page(session: cffi_requests.Session, index: int) -> None:
    """模拟浏览器先打开签到页，建立会话并接收 Cloudflare 动态 Cookie。"""
    try:
        r = session.get(CONSOLE_CHECKIN_URL, headers=NAV_HEADERS, timeout=CFFI_TIMEOUT)
        logger.debug("账号 %d 签到页预热完成: HTTP %d", index, r.status_code)
    except Exception as e:  # noqa: BLE001
        logger.debug("账号 %d 签到页预热失败（继续尝试 API）: %s", index, e)


def exchange_request(session: cffi_requests.Session, plan: str) -> Dict[str, Any]:
    """执行积分兑换请求（非幂等，不重试）。"""
    r = session.post(EXCHANGE_URL, headers=API_HEADERS, data={"planType": plan}, timeout=CFFI_TIMEOUT)
    r.raise_for_status()
    return require_json(r)


def checkin_account(
    cookie: str,
    index: int,
    exchange_plan: Optional[str] = None,
    proxies: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """执行单个账号的签到（每个账号使用独立的浏览器指纹会话）。"""
    email = "unknown"
    days = "-"
    total_points = "-"
    total_points_int = None
    earned = 0
    status = ""
    result = "fail"
    exchange_status = "-"

    try:
        with cffi_requests.Session(impersonate=IMPERSONATE, proxies=proxies) as session:
            load_cookies_into_session(session, cookie)

            # 1. 模拟浏览器访问签到页并先拉取账号状态
            warmup_checkin_page(session, index)
            time.sleep(random.uniform(1.0, 2.0))

            try:
                s = api_get(session, STATUS_URL)
                data = s.get("data") or {}
                email = data.get("email", email)
                if data.get("leftDays") is not None:
                    days = f"{safe_int_str(data['leftDays'])} 天"
            except Exception as e:  # noqa: BLE001
                logger.warning("账号 %d 预查询状态失败: %s", index, e)

            time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

            # 2. 执行签到
            j = checkin_request(session)
            code = j.get("code", -2)
            message = j.get("message", "")
            earned = parse_earned_points(message)
            result = classify_checkin(code, message)

            msg_lower = (message or "").lower()
            if result == "ok":
                status = f"✅ 成功 (+{earned}积分)"
            elif result == "repeat":
                status = "🔄 已签到"
            elif any(kw in msg_lower for kw in AUTH_FAIL_KEYWORDS):
                status = f"❌ 鉴权失败({message}) → 请重新获取 Cookie"
                logger.warning("账号 %d 鉴权失败，Cookie 可能已过期或复制不完整: %s", index, message)
            elif any(kw in msg_lower for kw in BOT_BLOCK_KEYWORDS):
                status = f"❌ 风控拦截({message})"
                logger.warning(
                    "账号 %d 触发反机器人风控 (%s)：若当前运行在 GitHub Actions 机房 IP，"
                    "请在 Secrets 配置干净的 PROXY_URL，或迁移至自有服务器定时运行",
                    index, message,
                )
            else:
                status = f"❌ 失败({message})"

            # 3. 签到成功后刷新账号状态，确保剩余天数最新
            if result == "ok" or email == "unknown":
                try:
                    s = api_get(session, STATUS_URL)
                    data = s.get("data") or {}
                    email = data.get("email", email)
                    if data.get("leftDays") is not None:
                        days = f"{safe_int_str(data['leftDays'])} 天"
                except Exception as e:  # noqa: BLE001
                    logger.warning("账号 %d 状态查询失败: %s", index, e)

            # 4. 查询总积分（放在签到后以反映最新积分）
            try:
                p = api_get(session, POINTS_URL)
                pts = p.get("points")
                if pts is None:
                    pts = (p.get("data") or {}).get("points")
                if pts is not None:
                    total_points = f"{safe_int_str(pts)} 积分"
                    try:
                        total_points_int = int(float(pts))
                    except (TypeError, ValueError):
                        total_points_int = None
            except Exception as e:  # noqa: BLE001
                resp = getattr(e, "response", None)
                if resp is not None:
                    logger.warning("账号 %d 积分查询失败 (HTTP %s)", index, getattr(resp, "status_code", "?"))
                else:
                    logger.warning("账号 %d 积分查询失败: %s", index, e)

            # 5. 积分兑换（仅显式配置 EXCHANGE_PLAN 时执行）
            if exchange_plan and exchange_plan in EXCHANGE_PLANS:
                req_pts = EXCHANGE_PLANS[exchange_plan]["points"]
                days_gain = EXCHANGE_PLANS[exchange_plan]["days"]
                if total_points_int is None:
                    exchange_status = "⚠️ 兑换跳过(积分查询失败)"
                    logger.warning("账号 %d 积分查询失败，跳过兑换", index)
                elif total_points_int < req_pts:
                    exchange_status = f"⏭️ 积分不足({total_points_int}/{req_pts})"
                    logger.info(
                        "账号 %d 积分 %d < %d，未达兑换阈值，跳过",
                        index, total_points_int, req_pts,
                    )
                else:
                    try:
                        ex = exchange_request(session, exchange_plan)
                        ex_code = ex.get("code", -2)
                        ex_msg = ex.get("message", "")
                        if ex_code == 0:
                            exchange_status = f"🎁 兑换成功(+{days_gain}天)"
                            logger.info("账号 %d 积分兑换成功: %s", index, ex_msg)
                        else:
                            exchange_status = f"⚠️ 兑换失败({ex_msg})"
                            logger.warning("账号 %d 积分兑换失败: %s", index, ex_msg)
                    except Exception as e:  # noqa: BLE001
                        exchange_status = f"⚠️ 兑换异常({type(e).__name__})"
                        logger.warning("账号 %d 积分兑换异常: %s", index, e)

    except Exception as e:  # noqa: BLE001
        logger.error("账号 %d 签到异常: %s", index, e)
        status = f"❌ 异常({type(e).__name__})"
        result = "fail"

    return {
        "index": index,
        "email": mask_email(email),
        "status": status,
        "result": result,
        "total_points": total_points,
        "remaining_days": days,
        "exchange": exchange_status,
    }


# ==================== 主流程 ====================
def main() -> int:
    # 定时触发时随机延迟 5~45 秒，避免与其它定时任务同秒并发；手动触发不等待
    if (
        os.getenv("GITHUB_EVENT_NAME") == "schedule"
        and os.getenv("DISABLE_JITTER", "").lower() != "true"
    ):
        jitter = random.uniform(5.0, 45.0)
        logger.info("定时任务随机错峰等待 %.1f 秒...", jitter)
        time.sleep(jitter)

    proxy_url = os.getenv("PROXY_URL", "").strip()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    if proxy_url:
        logger.info("已启用 GLaDOS 专用代理: %s", mask_proxy(proxy_url))

    raw = os.getenv("COOKIES", "")
    cookies = [c for c in (normalize_cookie(x) for x in re.split(r"\|\|\||[&\n]", raw)) if c]

    raw_plan = (os.getenv("EXCHANGE_PLAN") or os.getenv("GLADOS_EXCHANGE_PLAN") or "").strip()
    if raw_plan:
        if raw_plan in EXCHANGE_PLANS:
            exchange_plan = raw_plan
            logger.info(
                "已启用积分兑换计划: %s (%d 积分 → %d 天)",
                exchange_plan, EXCHANGE_PLANS[exchange_plan]["points"],
                EXCHANGE_PLANS[exchange_plan]["days"],
            )
        else:
            logger.warning(
                "EXCHANGE_PLAN 值 '%s' 无效，可选: %s；本次跳过兑换",
                raw_plan, "/".join(EXCHANGE_PLANS.keys()),
            )
            exchange_plan = None
    else:
        exchange_plan = None

    if not cookies:
        push_all("GLaDOS 签到", "❌ 未检测到 COOKIES，请配置 GitHub Secrets")
        return 1

    logger.info("检测到 %d 个账号（浏览器指纹: %s）", len(cookies), IMPERSONATE)

    ok = fail = repeat = 0
    lines = []

    for idx, cookie in enumerate(cookies, 1):
        is_valid, error_msg = validate_cookie(cookie)
        if not is_valid:
            logger.warning("账号 %d Cookie 格式异常: %s", idx, error_msg)
            logger.warning("Cookie 片段: %s", mask_cookie(cookie))
            fail += 1
            lines.append(f"{idx}. [无效Cookie] | ❌ 失败({error_msg}) | 总积分:- | 剩余:-")
            if idx < len(cookies):
                time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))
            continue

        logger.info("账号 %d 会话前缀识别为: %s:", idx, extract_session_prefix(cookie))
        logger.info("正在处理账号 %d/%d...", idx, len(cookies))
        acc = checkin_account(cookie, idx, exchange_plan, proxies=proxies)

        if acc["result"] == "ok":
            ok += 1
        elif acc["result"] == "repeat":
            repeat += 1
        else:
            fail += 1

        line = (
            f"{acc['index']}. {acc['email']} | {acc['status']} | "
            f"总积分:{acc['total_points']} | 剩余:{acc['remaining_days']}"
        )
        if acc.get("exchange") and acc["exchange"] != "-":
            line += f" | 兑换:{acc['exchange']}"
        lines.append(line)

        if idx < len(cookies):
            time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

    title = f"GLaDOS 签到完成 ✅{ok} ❌{fail} 🔄{repeat}"
    content = "\n".join(lines)

    if len(content) > CONTENT_MAX_LENGTH:
        content = content[:CONTENT_MAX_LENGTH] + "\n…(内容过长已截断)"

    logger.info("%s", "=" * 50)
    logger.info("%s", content)
    logger.info("%s", "=" * 50)

    pushed_success, pushed_configured = push_all(title, content)

    if ok == 0 and repeat == 0 and len(cookies) > 0:
        logger.error("⚠️ 全部 %d 个账号签到失败", len(cookies))
        if pushed_configured > 0 and pushed_success == 0:
            logger.error("⚠️ 且已配置推送渠道但全部发送失败，无人收到通知")
        return 1
    if pushed_configured > 0 and pushed_success == 0:
        logger.warning("⚠️ 已配置推送渠道但全部发送失败，无人收到通知（不影响运行结果）")
    return 0


if __name__ == "__main__":
    sys.exit(main())