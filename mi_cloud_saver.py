#!/usr/bin/env python3
"""
门锁可视门铃视频下载服务 —— 直连小米云版（完全不依赖 Home Assistant）

功能：
  - 用米家账号登录小米云（协议同 xiaomi_miot / micloud 库）
  - 拉取门锁摄像头的事件视频列表（历史可回溯，补漏）
  - 下载、解密 HLS、转 mp4 保存

用法：
  python mi_cloud_saver.py login                 # 登录（交互输入账号密码）
  python mi_cloud_saver.py backfill [天数]       # 把云端近 N 天的事件视频全部下载
  python mi_cloud_saver.py daemon                # 常驻监控（每 60 秒检查新事件，自动补漏）
  python mi_cloud_saver.py list [天数]           # 只列出事件清单不下

配置（环境变量，均可被命令行覆盖）：
  MI_USER / MI_PASS   米家账号密码
  MI_DID              设备 did（默认 1148013541）
  MI_MODEL            设备型号（默认 loock.lock.t3pul）
  SAVE_DIR            保存目录（默认 ./lock_videos）
  POLL_INTERVAL       daemon 轮询间隔（默认 60 秒）
"""
import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------- 可调配置 ----------------

DID = int(os.environ.get("MI_DID", "1148013541"))
MODEL = os.environ.get("MI_MODEL", "loock.lock.t3pul")
SAVE_DIR = os.path.abspath(os.environ.get("SAVE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "lock_videos_mi")))
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "60"))

ACCOUNT_BASE = "https://account.xiaomi.com"
API_HOST = "https://business.smartcamera.api.io.mi.com"
UA = "Android-7.1.1-1.0.0-ONEPLUS A3010-136-%s APP/xiaomi.smarthome APPV/62830"

CLIENT_ID = "".join(random.choice("0123456789abcdef") for _ in range(16))
USERAGENT = UA % CLIENT_ID

AUTH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mi_cloud_auth.json")

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def log(msg):
    line = time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg
    print(line, flush=True)

def http_req(url, data=None, headers=None, opener=None, timeout=25):
    req = urllib.request.Request(url, data=data, headers=headers or {"User-Agent": USERAGENT})
    op = opener or urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_jar), https_handler)
    return op.open(req, timeout=timeout), op

_jar = http.cookiejar.CookieJar()
https_handler = urllib.request.HTTPSHandler(context=ctx)
_global_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_jar), https_handler)

def open_url(url, data=None, headers=None, timeout=25, opener=None):
    req = urllib.request.Request(url, data=data, headers=headers or {"User-Agent": USERAGENT})
    return (opener or _global_opener).open(req, timeout=timeout)

# ---------------- RC4 / 签名 ----------------

class RC4:
    def __init__(self, pwd):
        cnt = len(pwd)
        ksa = list(range(256))
        j = 0
        for i in range(256):
            j = (j + ksa[i] + pwd[i % cnt]) & 255
            ksa[i], ksa[j] = ksa[j], ksa[i]
        self.ksa = ksa
        self.i = 0
        self.j = 0

    def crypt(self, data):
        if isinstance(data, str):
            data = data.encode()
        ksa, i, j = self.ksa, self.i, self.j
        out = []
        for b in data:
            i = (i + 1) & 255
            j = (j + ksa[i]) & 255
            ksa[i], ksa[j] = ksa[j], ksa[i]
            out.append(b ^ ksa[(ksa[i] + ksa[j]) & 255])
        self.i, self.j, self.ksa = i, j, ksa
        return bytearray(out)

    def init1024(self):
        self.crypt(bytes(1024))
        return self

def rc4_encrypt(pwd, data):
    return base64.b64encode(RC4(base64.b64decode(pwd)).init1024().crypt(data)).decode()

def rc4_decrypt(pwd, data):
    return RC4(base64.b64decode(pwd)).init1024().crypt(base64.b64decode(data))

def gen_nonce():
    millis = int(round(time.time() * 1000))
    b = (random.getrandbits(64) - 2**63).to_bytes(8, "big", signed=True)
    part2 = int(millis / 60000)
    b += part2.to_bytes((part2.bit_length() + 7) // 8, "big")
    return base64.b64encode(b).decode("utf-8")

def signed_nonce(ssecurity, nonce):
    m = hashlib.sha256()
    m.update(base64.b64decode(ssecurity))
    m.update(base64.b64decode(nonce))
    return base64.b64encode(m.digest()).decode("utf-8")

def sha1_sign(method, url, dat: dict, sn):
    path = urllib.parse.urlparse(url).path
    if path[:5] == "/app/":
        path = path[4:]
    arr = [str(method).upper(), path]
    for k, v in dat.items():
        arr.append(f"{k}={v}")
    arr.append(sn)
    raw = hashlib.sha1("&".join(arr).encode("utf-8")).digest()
    return base64.b64encode(raw).decode()

# ---------------- 小米云登录 ----------------

_auth = {}  # service_token, ssecurity, user_id

def parse_account_json(text):
    return json.loads(text.replace("&&&START&&&", ""))

def load_auth():
    try:
        _auth.update(json.load(open(AUTH_FILE, encoding="utf-8")))
    except Exception:
        pass
    return bool(_auth.get("service_token") and _auth.get("ssecurity"))

def save_auth():
    json.dump(_auth, open(AUTH_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

def mi_login(username, password):
    """登录小米云，成功后 _auth 里保存 service_token / ssecurity / user_id。"""
    cookies = {"sdkVersion": "3.8.6", "deviceId": CLIENT_ID}
    req = urllib.request.Request(
        ACCOUNT_BASE + "/pass/serviceLogin?sid=xiaomiio&_json=true",
        headers={"User-Agent": USERAGENT,
                 "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
    auth = parse_account_json(_global_opener.open(req, timeout=20).read().decode())

    if auth.get("code") != 0:
        post = urllib.parse.urlencode({
            "user": username,
            "hash": hashlib.md5(password.encode()).hexdigest().upper(),
            "callback": "",
            "sid": "xiaomiio",
            "qs": auth.get("qs", ""),
            "_sign": auth.get("_sign", ""),
        }).encode()
        req = urllib.request.Request(
            ACCOUNT_BASE + "/pass/serviceLoginAuth2?_json=true", data=post,
            headers={"User-Agent": USERAGENT, "Content-Type": "application/x-www-form-urlencoded",
                     "Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())})
        auth = parse_account_json(_global_opener.open(req, timeout=20).read().decode())

    if auth.get("captchaUrl"):
        raise RuntimeError("小米云要求验证码登录，请在常用设备浏览器登录米家后再试")
    if auth.get("notificationUrl"):
        raise RuntimeError("小米云要求二次验证（新设备登录），请打开该链接完成验证后重试: "
                           + (ACCOUNT_BASE + auth["notificationUrl"] if auth["notificationUrl"].startswith("/") else auth["notificationUrl"]))
    location = auth.get("location")
    if not location:
        raise RuntimeError(f"登录失败，小米云返回: {json.dumps(auth, ensure_ascii=False)[:400]}")

    # 跟随跳转获取 serviceToken
    req = urllib.request.Request(location, headers={"User-Agent": USERAGENT})
    _global_opener.open(req, timeout=20)

    token = ""
    ssecurity = auth.get("ssecurity", "")
    for c in _jar:
        if c.name == "serviceToken":
            token = c.value
        if c.name == "userId":
            _auth["user_id"] = c.value
    if not token:
        raise RuntimeError("未获取到 serviceToken")
    _auth.update({"service_token": token, "ssecurity": ssecurity,
                  "username": username, "client_id": CLIENT_ID,
                  "login_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    save_auth()
    log(f"登录成功: userId={_auth.get('user_id')}")
    return True

# ---------------- 加密 API 请求 ----------------

def api_cookies():
    st = _auth["service_token"]
    return {"userId": str(_auth.get("user_id", "")),
            "yetAnotherServiceToken": st, "serviceToken": st,
            "locale": "zh_CN", "timezone": "GMT+08:00",
            "is_daylight": "0", "dst_offset": "0", "channel": "MI_APP_STORE"}

def api_headers(extra=None):
    h = {"X-XIAOMI-PROTOCAL-FLAG-CLI": "PROTOCAL-HTTP2",
         "Content-Type": "application/x-www-form-urlencoded",
         "User-Agent": USERAGENT,
         "Cookie": "; ".join(f"{k}={v}" for k, v in api_cookies().items())}
    if extra:
        h.update(extra)
    return h

def rc4_params(method, url, params: dict):
    nonce = gen_nonce()
    sn = signed_nonce(_auth["ssecurity"], nonce)
    params = dict(params)
    params["rc4_hash__"] = sha1_sign(method, url, params, sn)
    for k, v in params.items():
        params[k] = rc4_encrypt(sn, v)
    params.update({
        "signature": sha1_sign(method, url, params, sn),
        "ssecurity": _auth["ssecurity"],
        "_nonce": nonce,
    })
    return params

def api_get(api_path, payload: dict, method="GET"):
    """调用 business.smartcamera.api.io.mi.com 的加密接口，返回解析后的 dict。"""
    url = f"{API_HOST}/{api_path.lstrip('/')}"
    params = rc4_params(method, url, {"data": json.dumps(payload, separators=(",", ":"))})
    headers = api_headers({"MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4", "Accept-Encoding": "identity"})
    body = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        rsp = _global_opener.open(req, timeout=25).read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        rsp = e.read().decode(errors="replace")
        log(f"API HTTP {e.code}: {rsp[:200]}")
        return None
    if not rsp or "error" in rsp or "invalid" in rsp:
        log(f"API 异常响应: {rsp[:300]}")
        return None
    if "message" not in rsp:
        try:
            sn = signed_nonce(_auth["ssecurity"], params["_nonce"])
            rsp = bytes(rc4_decrypt(sn, rsp)).decode(errors="replace")
        except Exception as e:
            log(f"响应解密失败: {e}; 原文: {rsp[:200]}")
            return None
    try:
        return json.loads(rsp)
    except Exception:
        log(f"响应解析失败: {rsp[:300]}")
        return None

# ---------------- 事件列表与下载 ----------------

def list_events(days=7, limit=50, begin_ms=None):
    end = int(time.time() * 1000 + 999)
    begin = begin_ms if begin_ms else end - days * 86400_000
    payload = {
        "did": DID, "model": MODEL, "doorBell": True,
        "eventType": "Default", "needMerge": True, "sortType": "DESC",
        "region": "CN", "language": "zh_CN",
        "beginTime": begin, "endTime": end, "limit": limit,
    }
    rdt = api_get("common/app/get/eventlist", payload, "GET")
    if not rdt:
        return []
    units = (rdt.get("data") or {}).get("thirdPartPlayUnits") or []
    events = []
    for u in units:
        events.append({
            "fileId": u.get("fileId"),
            "createTime": u.get("createTime", 0),
            "eventType": u.get("eventType") or u.get("tags"),
            "raw": u,
        })
    return [e for e in events if e["fileId"]]

def build_m3u8_url(file_id, video_codec="H265"):
    payload = {"did": str(DID), "model": MODEL, "fileId": file_id,
               "isAlarm": False, "videoCodec": video_codec}
    url = f"{API_HOST}/common/app/m3u8"
    pms = rc4_params("GET", url, {"data": json.dumps(payload, separators=(",", ":"))})
    pms["yetAnotherServiceToken"] = _auth["service_token"]
    return f"{url}?{urllib.parse.urlencode(pms)}"

def fetch_retry(url, retries=3, headers=None):
    last = None
    for i in range(retries):
        try:
            return open_url(url, headers=headers).read()
        except Exception as e:
            last = e
            log(f"  下载重试 {i+1}/{retries}: {type(e).__name__}: {str(e)[:120]}")
            time.sleep(8)
    raise last

def strip_pkcs7(data):
    if not data:
        return data
    pad = data[-1]
    if 0 < pad <= 16 and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data

def aes_decrypt(key_hex, iv_hex, data):
    try:
        from Crypto.Cipher import AES
        return strip_pkcs7(AES.new(bytes.fromhex(key_hex), AES.MODE_CBC, bytes.fromhex(iv_hex)).decrypt(data))
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(bytes.fromhex(key_hex)), modes.CBC(bytes.fromhex(iv_hex))).decryptor()
        return strip_pkcs7(dec.update(data) + dec.finalize())
    except ImportError:
        pass
    with tempfile.NamedTemporaryFile(delete=False, suffix=".enc") as fe:
        fe.write(data)
        enc_path = fe.name
    dec_path = enc_path + ".dec"
    try:
        r = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", key_hex, "-iv", iv_hex,
                            "-in", enc_path, "-out", dec_path], capture_output=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError("openssl 解密失败: " + r.stderr.decode(errors="replace")[-200:])
        return open(dec_path, "rb").read()
    finally:
        for p in (enc_path, dec_path):
            try: os.remove(p)
            except OSError: pass

def parse_m3u8(text):
    key_uri = key_iv = None
    segs = []
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        m = re.search(r'#EXT-X-KEY:METHOD=AES-128,URI="([^"]+)"', ln)
        if m:
            key_uri = m.group(1)
            m2 = re.search(r'IV=0x([0-9A-Fa-f]+)', ln)
            key_iv = m2.group(1).lower() if m2 else None
        if ln.startswith("#EXTINF"):
            url = None
            for nxt in lines[i + 1:]:
                if nxt and not nxt.startswith("#"):
                    url = nxt
                    break
            if not url:
                continue
            m3 = re.search(r'segmentIv=0x([0-9A-Fa-f]{32})', url)
            segs.append((url, m3.group(1).lower() if m3 else key_iv))
    return key_uri, segs

def download_event(file_id, out_path):
    """按 fileId 构造 m3u8 地址并下载解密，返回最终文件路径。"""
    tmp = tempfile.mkdtemp(prefix="lockvideo_")
    try:
        body = None
        for attempt, codec in enumerate(("H265", "H264")):
            m3u8_url = build_m3u8_url(file_id, codec)
            try:
                for i in range(3):
                    body = open_url(m3u8_url).read()
                    if body and b"#EXTM3U" in body:
                        break
                    time.sleep(8)
                if body and b"#EXTM3U" in body:
                    break
            except Exception as e:
                log(f"  清单获取失败({codec}): {e}")
        if not body or b"#EXTM3U" not in body:
            raise RuntimeError("无法获取有效 m3u8 清单")

        key_uri, segs = parse_m3u8(body.decode(errors="replace"))
        key_hex = fetch_retry(key_uri).hex() if key_uri else ""
        log(f"  {len(segs)} 个分段")

        ts_parts = []
        for idx, (url, iv) in enumerate(segs):
            data = fetch_retry(url)
            if key_hex and iv:
                data = aes_decrypt(key_hex, iv, data)
            p = os.path.join(tmp, f"seg{idx}.ts")
            open(p, "wb").write(data)
            ts_parts.append(p)

        full_ts = os.path.join(tmp, "full.ts")
        with open(full_ts, "wb") as fo:
            for p in ts_parts:
                shutil.copyfileobj(open(p, "rb"), fo)

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", full_ts,
                                "-c", "copy", "-bsf:a", "aac_adtstoasc", out_path],
                               capture_output=True, timeout=120)
            if r.returncode != 0:
                out_path += ".ts" if not out_path.endswith(".ts") else ""
                shutil.copy(full_ts, out_path)
        else:
            out_path += ".ts" if not out_path.endswith(".ts") else ""
            shutil.copy(full_ts, out_path)
        return out_path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def save_event(event):
    tim = event["createTime"] / 1000
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(tim))
    day = time.strftime("%Y-%m-%d", time.localtime(tim))
    day_dir = os.path.join(SAVE_DIR, day)
    os.makedirs(day_dir, exist_ok=True)
    out = os.path.join(day_dir, f"lock_{stamp}.mp4")
    if os.path.exists(out) or os.path.exists(out[:-4] + ".ts"):
        return "exists"
    final = download_event(event["fileId"], out)
    log(f"已保存: {final} ({os.path.getsize(final)} bytes)")
    return "saved"

STATE_FILE = os.path.join(SAVE_DIR, ".mi_state.json")

def load_state():
    try:
        return json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        return {}

def save_state(st):
    os.makedirs(SAVE_DIR, exist_ok=True)
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

# ---------------- 命令入口 ----------------

def ensure_login(username=None, password=None):
    if load_auth():
        return True
    username = username or os.environ.get("MI_USER")
    password = password or os.environ.get("MI_PASS")
    if not username or not password:
        username = username or input("米家账号: ").strip()
        import getpass
        password = password or getpass.getpass("米家密码: ").strip()
    mi_login(username, password)
    return True

def cmd_list(days):
    events = list_events(days=days, limit=200)
    log(f"云端近 {days} 天共 {len(events)} 条事件:")
    for e in events[:50]:
        log(f"  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(e['createTime']/1000))}  {e['eventType']}  fileId={e['fileId']}")

def cmd_backfill(days):
    events = list_events(days=days, limit=500)
    log(f"云端近 {days} 天共 {len(events)} 条事件，开始逐条下载")
    n = 0
    for e in events:
        try:
            r = save_event(e)
            n += r == "saved"
        except Exception as ex:
            log(f"失败 {e['fileId']}: {ex}")
    log(f"完成: 新下载 {n} 条（其余已存在或失败）")

def cmd_daemon():
    log(f"启动直连小米云监控: did={DID} 保存到={SAVE_DIR} 间隔={POLL_INTERVAL}s")
    state = load_state()
    while True:
        try:
            events = list_events(days=2, limit=20)
            if state.get("last_create_time"):
                new = [e for e in events if e["createTime"] > state["last_create_time"]]
            else:
                new = events[:1]
            if new:
                log(f"发现 {len(new)} 条新事件")
                for e in sorted(new, key=lambda x: x["createTime"]):
                    try:
                        save_event(e)
                    except Exception as ex:
                        log(f"下载失败（下轮重试）: {ex}")
                        continue
                    state["last_create_time"] = e["createTime"]
                    save_state(state)
        except Exception as ex:
            log(f"轮询异常: {type(ex).__name__}: {str(ex)[:200]}")
        time.sleep(POLL_INTERVAL)

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    os.makedirs(SAVE_DIR, exist_ok=True)
    if cmd == "login":
        ensure_login()
    elif cmd == "list":
        ensure_login()
        cmd_list(int(sys.argv[2]) if len(sys.argv) > 2 else 7)
    elif cmd == "backfill":
        ensure_login()
        cmd_backfill(int(sys.argv[2]) if len(sys.argv) > 2 else 7)
    elif cmd == "daemon":
        ensure_login()
        cmd_daemon()
    else:
        print(__doc__)

if __name__ == "__main__":
    main()
