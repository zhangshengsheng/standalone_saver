"""单密码访问认证：登录后下发会话 Cookie，所有受保护接口校验会话。"""
import secrets
import threading
import time

from fastapi import HTTPException, Request

from .config import CONF, conf_update

COOKIE_NAME = "wb_sess"
SESSION_TTL = 7 * 86400  # 7 天

_sessions: dict[str, float] = {}
_lock = threading.Lock()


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
