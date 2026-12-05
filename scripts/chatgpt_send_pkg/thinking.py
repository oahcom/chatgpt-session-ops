# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

_THINKING_MODEL_CACHE = {}
_DEFAULT_PREFERRED_THINKING_SLUG = "gpt-6-t-mini"
_PREFERRED_THINKING_SLUG = _DEFAULT_PREFERRED_THINKING_SLUG
_PREFERRED_THINKING_ENV = "CHATGPT_PREFERRED_THINKING"
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
def _preferred_thinking_slug():
    """优先思考模型 slug：CHATGPT_PREFERRED_THINKING > 默认 gpt-6-t-mini。

    返回 (slug, source)，source 取 "env" 或 "default"。

    非法配置直接抛 ValueError，不悄悄退回默认值：配置写错却照常选出默认模型，
    等于让操作者以为“我设的优先模型生效了”——A27 要堵的正是这种静默回退。
    """
    raw = os.environ.get(_PREFERRED_THINKING_ENV)
    if raw is None:
        return _DEFAULT_PREFERRED_THINKING_SLUG, "default"
    slug = raw.strip()
    if not slug:
        raise ValueError(
            "%s 为空：删掉该变量走默认 %s，或给一个含 -t- 的 slug"
            % (_PREFERRED_THINKING_ENV, _DEFAULT_PREFERRED_THINKING_SLUG)
        )
    if not _SLUG_RE.match(slug) or "-t-" not in slug:
        raise ValueError(
            "%s=%r 不是思考模型 slug（必须含 -t-，只允许字母数字 . _ -）"
            % (_PREFERRED_THINKING_ENV, raw)
        )
    return slug, "env"
class ThinkingModelUnavailable(RuntimeError):
    """当前账号无法满足强制思考模式要求。

    reason_code:
        AUTH_INVALID
        MODEL_ENDPOINT_UNAVAILABLE
        THINKING_MODEL_UNAVAILABLE
    """

    VALID_REASON_CODES = frozenset((
        "AUTH_INVALID",
        "MODEL_ENDPOINT_UNAVAILABLE",
        "THINKING_MODEL_UNAVAILABLE",
    ))

    def __init__(self, reason_code, account, detail, model_slug=None):
        if reason_code not in self.VALID_REASON_CODES:
            raise ValueError("invalid thinking failure reason: %r" % reason_code)

        self.reason_code = reason_code
        self.account = account
        self.detail = str(detail)
        self.model_slug = model_slug

        super().__init__(
            "%s: account=%s: %s"
            % (reason_code, account, self.detail)
        )
class RemoteSendOutcomeUnknown(RuntimeError):
    """The conversation POST may have been accepted; never rotate or replay."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status
def _cookie_domain_allowed(domain):
    """Cookie 持久化边界（DECISION-156）：只允许 OpenAI 自有域。

    精确匹配域名或其后缀，**不做字符串包含**——`notchatgpt.com`、
    `evil-openai.com`、`chatgpt.com.evil.io` 都必须被拒。
    这是「哪些凭据有资格被保存」的边界，与请求头过滤（「哪些能发出去」）是两道独立的关。
    """
    d = (domain or "").strip().lower().lstrip(".")
    if not d:
        return False
    for base in _OPENAI_COOKIE_DOMAINS:
        if d == base or d.endswith("." + base):
            return True
    return False
def _filter_openai_cookies(cookies):
    """只保留 OpenAI 域的 cookie，其余原样丢弃。保留字段不做重构。"""
    if not isinstance(cookies, list):
        return []
    return [c for c in cookies
            if isinstance(c, dict) and _cookie_domain_allowed(c.get("domain"))]
def parse_utc_epoch(raw):
    """Parse int/float/ISO/numeric-string timestamp into finite positive UTC seconds, else None."""
    from datetime import timezone
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError:
            return None
        if not math.isfinite(val) or val <= 0.0:
            return None
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            try:
                return parse_utc_epoch(float(s))
            except ValueError:
                return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        val = dt.timestamp()
        return val if math.isfinite(val) and val > 0.0 else None
    return None
_SSE_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _extract_conversation_id_from_sse(text):
    if not isinstance(text, str) or "conversation_id" not in text:
        return None
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        cid = obj.get("conversation_id")
        if not isinstance(cid, str):
            v = obj.get("v")
            if isinstance(v, dict):
                cid = v.get("conversation_id")
            elif isinstance(v, list):
                for patch in v:
                    if isinstance(patch, dict) and patch.get("p") == "/conversation_id" and isinstance(patch.get("v"), str):
                        cid = patch.get("v")
                        break
        if isinstance(cid, str) and _SSE_UUID_RE.fullmatch(cid):
            return cid.lower()
    return None


def _extract_assistant_message_id_from_sse(text):
    if not isinstance(text, str) or '"assistant"' not in text:
        return None
    last_id = None
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict):
            v = obj.get("v")
            if isinstance(v, dict):
                msg = v.get("message")
        if isinstance(msg, dict):
            author = msg.get("author")
            if isinstance(author, dict) and author.get("role") == "assistant":
                mid = msg.get("id")
                if isinstance(mid, str) and re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    mid,
                    re.IGNORECASE,
                ):
                    last_id = mid.lower()
    return last_id
