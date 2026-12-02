"""单密码访问认证：登录后下发会话 Cookie，所有受保护接口校验会话。

登录防护：连续失败 3 次后要求图形验证码，6 次后封禁该 IP 一段时间。
"""
import io
import random
import secrets
import threading
import time

from fastapi import HTTPException, Request

from .config import CONF, conf_update

COOKIE_NAME = "wb_sess"
SESSION_TTL = 7 * 86400  # 7 天

CAPTCHA_AFTER = 3     # 连续失败多少次后要求验证码
BAN_AFTER = 6         # 连续失败多少次后封禁 IP
BAN_SECONDS = 1800    # 封禁时长（秒）
CAPTCHA_TTL = 180     # 验证码有效期（秒）
FAIL_WINDOW = 900     # 超过该时长没有失败则重新计数

_sessions: dict[str, float] = {}
_lock = threading.Lock()

_attempts: dict[str, dict] = {}
_attempt_lock = threading.Lock()


def initialized() -> bool:
    return bool(CONF.get("web_password"))


def create_session() -> str:
    token = secrets.token_hex(24)
    with _lock:
        _sessions[token] = time.time()
    return token


def drop_session(token: str | None):
    if not token:
        return
    with _lock:
        _sessions.pop(token, None)


def is_authed(token: str | None) -> bool:
    if not token:
        return False
    with _lock:
        ts = _sessions.get(token)
        if ts is None:
            return False
        if time.time() - ts > SESSION_TTL:
            _sessions.pop(token, None)
            return False
        _sessions[token] = time.time()
        return True


def session_token(request: Request) -> str | None:
    return request.cookies.get(COOKIE_NAME)


def require_auth(request: Request) -> None:
    if not initialized():
        raise HTTPException(status_code=403, detail="系统尚未初始化，请先设置访问密码")
    if not is_authed(session_token(request)):
        raise HTTPException(status_code=401, detail="请先登录")


def set_password(password: str) -> None:
    conf_update(web_password=password)


# ---------------- 登录失败防护 ----------------

def _rec(ip: str) -> dict:
    r = _attempts.get(ip)
    if r is None:
        r = {"fails": 0, "last_fail": 0, "captcha": "", "captcha_ts": 0, "banned_until": 0}
        _attempts[ip] = r
    return r


def check_ip(ip: str) -> dict:
    with _attempt_lock:
        r = _rec(ip)
        now = time.time()
        if r["banned_until"]:
            if now < r["banned_until"]:
                return {"banned": True, "retry_after": int(r["banned_until"] - now),
                        "need_captcha": True, "fails": r["fails"]}
            r.update(fails=0, banned_until=0, captcha="")
        if r["fails"] and now - r["last_fail"] > FAIL_WINDOW:
            r.update(fails=0, captcha="")
        return {"banned": False, "retry_after": 0,
                "need_captcha": r["fails"] >= CAPTCHA_AFTER, "fails": r["fails"]}


def record_failure(ip: str) -> dict:
    with _attempt_lock:
        r = _rec(ip)
        r["fails"] += 1
        r["last_fail"] = time.time()
        if r["fails"] >= BAN_AFTER:
            r["banned_until"] = time.time() + BAN_SECONDS
            r["captcha"] = ""
            return {"banned": True, "retry_after": BAN_SECONDS,
                    "need_captcha": True, "fails": r["fails"]}
        return {"banned": False, "retry_after": 0,
                "need_captcha": r["fails"] >= CAPTCHA_AFTER, "fails": r["fails"]}


def record_success(ip: str) -> None:
    with _attempt_lock:
        _attempts.pop(ip, None)


def captcha_image(ip: str):
    """生成 4 位图形验证码，返回 (bytes, media_type)。"""
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    text = "".join(random.choice(chars) for _ in range(4))
    with _attempt_lock:
        r = _rec(ip)
        r["captcha"] = text.lower()
        r["captcha_ts"] = time.time()
    try:
        return _render_png(text), "image/png"
    except Exception:
        return _render_svg(text), "image/svg+xml"


def _render_png(text: str) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    W, H = 150, 50
    img = Image.new("RGB", (W, H), (13, 18, 30))
    d = ImageDraw.Draw(img)
    font = None
    for path in ("arial.ttf", "DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            font = ImageFont.truetype(path, 32)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    for _ in range(6):
        d.line([(random.randint(0, W), random.randint(0, H)),
                (random.randint(0, W), random.randint(0, H))],
               fill=(random.randint(50, 90), random.randint(80, 130), random.randint(120, 180)), width=1)
    for _ in range(80):
        d.point((random.randint(0, W), random.randint(0, H)),
                fill=(random.randint(70, 150),) * 3)
    x = 14
    for ch in text:
        ci = Image.new("RGBA", (42, 46), (0, 0, 0, 0))
        cd = ImageDraw.Draw(ci)
        cd.text((7, 3), ch, font=font,
                fill=(random.randint(180, 245), random.randint(200, 250), 255))
        ci = ci.rotate(random.randint(-24, 24), expand=1)
        img.paste(ci, (x, random.randint(2, 10)), ci)
        x += 32
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _render_svg(text: str) -> bytes:
    parts = []
    for i, ch in enumerate(text):
        color = f"rgb({random.randint(180, 245)},{random.randint(200, 250)},255)"
        rot = random.randint(-18, 18)
        x, y = 24 + i * 30, random.randint(30, 40)
        parts.append(f'<text x="{x}" y="{y}" transform="rotate({rot} {x} {y})" '
                     f'font-family="monospace" font-size="30" fill="{color}">{ch}</text>')
    noise = "".join(
        f'<line x1="{random.randint(0,150)}" y1="{random.randint(0,50)}" '
        f'x2="{random.randint(0,150)}" y2="{random.randint(0,50)}" stroke="#4a6fa5" stroke-width="1"/>'
        for _ in range(6))
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="150" height="50">'
           f'<rect width="150" height="50" fill="#0d121e"/>{noise}{"".join(parts)}</svg>')
    return svg.encode("utf-8")


def verify_captcha(ip: str, code: str) -> bool:
    if not code:
        return False
    with _attempt_lock:
        r = _rec(ip)
        ok = (bool(r["captcha"]) and time.time() - r["captcha_ts"] <= CAPTCHA_TTL
              and code.strip().lower() == r["captcha"])
        if ok:
            r["captcha"] = ""
        return ok
