#!/usr/bin/env python3
"""
小米云协议库：登录（含图形验证码/二次验证）、加密 API、事件视频下载。
协议实现参照 hass-xiaomi-miot (al-one) 与 micloud 库。
"""
import base64
import hashlib
import http.cookiejar
import json
import os
import random
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ACCOUNT_BASE = "https://account.xiaomi.com"
API_HOST = "https://business.smartcamera.api.io.mi.com"
IO_HOST = "https://api.io.mi.com/app"
UA = "Android-7.1.1-1.0.0-ONEPLUS A3010-136-%s APP/xiaomi.smarthome APPV/62830"

_ssl_ctx = ssl.create_default_context()
_ssl_ctx.check_hostname = False
_ssl_ctx.verify_mode = ssl.CERT_NONE
_https = urllib.request.HTTPSHandler(context=_ssl_ctx)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁用自动重定向，改为手动逐跳跟随，确保每一跳的 Set-Cookie 都被捕获。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _new_client():
    """生成新的客户端指纹（deviceId / UA）。"""
    client_id = "".join(random.choice("0123456789abcdef") for _ in range(16))
    return client_id, UA % client_id


class MiCloudError(Exception):
    pass


class MiCloud:
    def __init__(self):
        self._reset_session()
        self.service_token = None
        self.ssecurity = None
        self.user_id = None
        self.username = None
        self.password = None   # 仅存本机内存/凭据文件，用于记住账号与同会话重登
        self.captcha_img = None      # b64 png
        self.captcha_ick = None
        self.verify_url = None       # 二次验证 authStart 链接
        self.identity_session = None
        self.identity_options = []
        self.identity_flag = None
        self.sms_sent = False

    def _reset_session(self):
        """重置会话。keep_device=True 时保留同一设备指纹（重试不换设备）。"""
        self.cookies = {}
        self.client_id = getattr(self, "client_id", None) or _new_client()[0]
        self.useragent = UA % self.client_id

    # ---------- 底层请求（手动管理 Cookie，保证会话一致性）----------

    def _req(self, url, data=None, headers=None, timeout=25, extra_cookies=None):
        h = {"User-Agent": self.useragent}
        if headers:
            h.update(headers)
        opener = urllib.request.build_opener(_https, _NoRedirect)
        # 手动逐跳跟随重定向：requests.Session 会保留中间跳的 Cookie（userId/passToken
        # 等会话 Cookie 都在 account.xiaomi.com 的中间 302 里），flat 捕获必须每一跳都做
        for _hop in range(8):
            cookies = dict(self.cookies)
            if extra_cookies:
                cookies.update({k: v for k, v in extra_cookies.items() if v})
            # 设备标识全程锁定为同一指纹：小米会在 identity/sts 跳转里下发它自己的
            # deviceId 覆盖掉我们的值，导致「验证时是一台设备、重登时又是另一台」，
            # 从而反复触发二次验证（serviceLogin 返回 70016）。此处强制保持一致。
            if "deviceId" not in (extra_cookies or {}):
                cookies["deviceId"] = self.client_id
            cookies.setdefault("sdkVersion", "3.8.6")
            hh = dict(h)
            if cookies:
                hh["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            req = urllib.request.Request(url, data=data, headers=hh)
            try:
                rsp = opener.open(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                if e.status in (301, 302, 303, 307, 308):
                    self._capture_cookies(e.headers)
                    loc = e.headers.get("Location")
                    if loc:
                        url = urllib.parse.urljoin(url, loc)
                        data = None   # 重定向后 POST 转为 GET
                        continue
                raise
            self._capture_cookies(rsp.headers)
            return rsp
        raise MiCloudError("重定向次数过多")

    def _capture_cookies(self, headers):
        for sc in headers.get_all("Set-Cookie") or []:
            pair = sc.split(";", 1)[0]
            if "=" in pair:
                k, v = pair.split("=", 1)
                if v:
                    self.cookies[k.strip()] = v.strip()

    @staticmethod
    def _parse_json(text):
        return json.loads(text.replace("&&&START&&&", ""))

    # ---------- 登录 ----------

    @staticmethod
    def load_auth_file(path):
        try:
            return json.load(open(path, encoding="utf-8"))
        except Exception:
            return {}

    def set_client_id(self, cid):
        """继承已有设备指纹（同一 deviceId 重登，避免小米判定为新设备而反复二次验证）。"""
        if cid:
            self.client_id = str(cid)
            self.useragent = UA % self.client_id

    def restore_auth(self, data):
        # 兼容 xiaomi_miot 的 .storage/xiaomi_miot/auth-<uid>-<server>.json 字段名 device_id
        cid = data.get("client_id") or data.get("device_id")
        if cid:
            self.set_client_id(cid)
        self.username = data.get("username") or self.username
        self.password = data.get("password") or self.password
        if data.get("service_token") and data.get("ssecurity"):
            self.service_token = data["service_token"]
            self.ssecurity = data["ssecurity"]
            self.user_id = str(data.get("user_id", ""))
            self.username = data.get("username")
            return True
        return False

    def login(self, username, password):
        """登录。返回 dict:
        {status: ok} | {status: captcha, img: b64} | {status: verify, url} | {status: error, message}
        """
        self._reset_session()
        self.username = username
        self.password = password
        auth = self._service_login()
        if auth.get("code") != 0:
            auth = self._auth2(username, password)
            return self._login_result(auth, username, password)
        # 已有会话
        return self._finalize(auth)

    def login_with_captcha(self, code):
        if not self.username:
            return {"status": "error", "message": "会话丢失，请重新登录"}
        auth = self._auth2(self.username, None, captcha=code)
        return self._login_result(auth, self.username, None)

    def _service_login(self):
        rsp = self._req(ACCOUNT_BASE + "/pass/serviceLogin?sid=xiaomiio&_json=true",
                        extra_cookies={"sdkVersion": "3.8.6", "deviceId": self.client_id})
        return self._parse_json(rsp.read().decode())

    def _auth2(self, username, password, captcha=None):
        first = self._service_login()
        post = {
            "user": username,
            "hash": hashlib.md5((password or "").encode()).hexdigest().upper(),
            "callback": "",
            "sid": "xiaomiio",
            "qs": first.get("qs", ""),
            "_sign": first.get("_sign", ""),
        }
        params = {"_json": "true"}
        extra = {}
        if captcha:
            post["captCode"] = captcha
            params["_dc"] = int(time.time() * 1000)
            extra["ick"] = self.captcha_ick or ""
        rsp = self._req(
            ACCOUNT_BASE + "/pass/serviceLoginAuth2?" + urllib.parse.urlencode(params),
            data=urllib.parse.urlencode(post).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            extra_cookies=extra)
        return self._parse_json(rsp.read().decode())

    def _get_captcha(self, url):
        rsp = self._req(url if url[:4] == "http" else ACCOUNT_BASE + url)
        if self.cookies.get("ick"):
            self.captcha_ick = self.cookies["ick"]
            self.captcha_img = base64.b64encode(rsp.read()).decode()
            return True
        return False

    def _login_result(self, auth, username, password):
        if auth.get("location"):
            return self._finalize(auth)
        if auth.get("captchaUrl"):
            ok = self._get_captcha(auth["captchaUrl"])
            if ok:
                return {"status": "captcha", "img": self.captcha_img}
            return {"status": "error", "message": "验证码获取失败，请稍后重试"}
        if auth.get("notificationUrl"):
            # 中间态响应可能已带 ssecurity/userId（与 xiaomi_miot 行为一致），先保存下来，
            # 验证通过后即可直接使用，避免「拿到 serviceToken 却补不到 ssecurity」。
            if auth.get("ssecurity"):
                self.ssecurity = auth["ssecurity"]
            if auth.get("userId"):
                self.user_id = str(auth["userId"])
            ntf = auth["notificationUrl"]
            if ntf.startswith("/"):
                ntf = ACCOUNT_BASE + ntf
            self.verify_url = ntf
            return {"status": "verify", "url": ntf,
                    "message": "小米云要求二次验证（新设备登录）。可发送短信验证码到账号手机完成验证。"}
        code = auth.get("code")
        if code in (20003, 70002, 70016):
            return {"status": "error", "message": "账号或密码错误（小米云拒绝）"}
        if code == 81003:
            return {"status": "verify", "url": ACCOUNT_BASE,
                    "message": "小米云要求身份验证，请先在米家 App 或网页确认"}
        return {"status": "error", "message": f"登录失败 code={code}: {json.dumps(auth, ensure_ascii=False)[:300]}"}

    def _finalize(self, auth):
        location = auth.get("location")
        if not location:
            return {"status": "error", "message": "登录响应缺少 location"}
        self._req(location)
        token = self.cookies.get("serviceToken", "")
        if not token:
            return {"status": "error", "message": "未获取到 serviceToken"}
        self.service_token = token
        self.ssecurity = auth.get("ssecurity") or ""
        if not self.ssecurity:
            return {"status": "error", "message": "登录成功但缺少 ssecurity，请重新登录"}
        self.user_id = str(self.cookies.get("userId") or auth.get("userId", ""))
        return {"status": "ok", "user_id": self.user_id}

    # ---------- 二次验证（短信验证码，会话内完成，同 xiaomi_miot 流程）----------

    def start_verify(self, icode=None):
        """发送短信验证码到账号绑定手机。返回 {status: sms_sent} | {status: sms_captcha, img} | {status: error}"""
        if not self.verify_url:
            return {"status": "error", "message": "没有待验证的会话，请重新登录"}
        parsed = urllib.parse.urlsplit(self.verify_url)
        if parsed.hostname != "account.xiaomi.com":
            return {"status": "error", "message": "验证链接无效"}
        try:
            # 1. 获取验证方式列表 + identity_session
            list_url = urllib.parse.urlunsplit(parsed._replace(path="/identity/list"))
            rsp = self._req(list_url)
            data = self._parse_json(rsp.read().decode())
            identity_session = self.cookies.get("identity_session")
            if not identity_session:
                return {"status": "error", "message": "小米验证会话获取失败，请重新登录"}
            self.identity_session = identity_session
            options = [o for o in (data.get("options") or [data.get("flag")]) if isinstance(o, int)]
            if not options:
                return {"status": "error", "message": "该账号没有可用的验证方式（需要手机号或邮箱验证）"}
            supported = [f for f in options if f in (4, 8)]
            if not supported:
                return {"status": "error", "message": f"仅支持短信(4)/邮箱(8)验证，账号提供的选项: {options}"}
            flag = 4 if 4 in supported else supported[0]
            self.identity_flag = flag
            channel = "Phone" if flag == 4 else "Email"
            # 2. 选择验证渠道
            probe = self._req(
                ACCOUNT_BASE + f"/identity/auth/verify{channel}?" + urllib.parse.urlencode(
                    {"_flag": flag, "_json": "true"}),
                extra_cookies={"identity_session": identity_session})
            pdata = self._parse_json(probe.read().decode())
            if pdata.get("code") != 0:
                return {"status": "error", "message": f"验证渠道不可用: {json.dumps(pdata, ensure_ascii=False)[:150]}"}
            # 3. 发送验证码
            post = {"_flag": flag, "retry": 1 if self.sms_sent else 0, "_json": "true", "icode": icode or ""}
            rsp = self._req(
                ACCOUNT_BASE + f"/identity/auth/send{channel}Ticket?" +
                urllib.parse.urlencode({"_dc": int(time.time() * 1000)}),
                data=urllib.parse.urlencode(post).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                extra_cookies={"identity_session": identity_session, "ick": self.captcha_ick or ""})
            sdata = self._parse_json(rsp.read().decode())
            if sdata.get("code") == 0:
                self.sms_sent = True
                self.captcha_ick = None
                return {"status": "sms_sent"}
            if sdata.get("code") == 70022:
                return {"status": "error",
                        "message": "小米限制：今日验证码发送次数已达上限，请明天再试（不要频繁重发，可能延长限制）"}
            if sdata.get("code") == 87001 and sdata.get("captchaUrl"):
                if self._get_captcha(sdata["captchaUrl"]):
                    return {"status": "sms_captcha", "img": self.captcha_img,
                            "message": "发送验证码需要先输入图形验证码"}
                return {"status": "error", "message": "验证码图片获取失败"}
            return {"status": "error", "message": f"发送验证码失败 code={sdata.get('code')}: {json.dumps(sdata, ensure_ascii=False)[:200]}"}
        except Exception as e:
            return {"status": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}

    def submit_verify(self, code):
        """提交短信验证码完成登录。"""
        if not self.identity_session:
            return {"status": "error", "message": "验证会话丢失，请重新登录"}
        flag = self.identity_flag or 4
        channel = "Phone" if flag == 4 else "Email"
        try:
            vdata = {}
            # 与 xiaomi_miot 一致：先用 trust=false 完成本次验证（兼容性最好）；
            # 若被拒绝再用 trust=true 重试同一验证码
            for trust in ("false", "true"):
                rsp = self._req(
                    ACCOUNT_BASE + f"/identity/auth/verify{channel}?" +
                    urllib.parse.urlencode({"_dc": int(time.time() * 1000)}),
                    data=urllib.parse.urlencode(
                        {"_flag": flag, "ticket": code, "trust": trust, "_json": "true"}).encode(),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    extra_cookies={"identity_session": self.identity_session})
                vdata = self._parse_json(rsp.read().decode())
                if vdata.get("code") == 0 and vdata.get("location"):
                    break
            diag = [f"verifyPhone:code={vdata.get('code')},loc={'Y' if vdata.get('location') else 'N'}"
                    f",sec={'Y' if vdata.get('ssecurity') else 'N'}"
                    f",body={json.dumps({k: v for k, v in vdata.items() if k != 'location'}, ensure_ascii=False)[:160]}"]
            if vdata.get("code") != 0 or not vdata.get("location"):
                return {"status": "error",
                        "message": f"验证码校验失败: {json.dumps(vdata, ensure_ascii=False)[:200]}"}
            # 部分响应直接带 ssecurity
            if vdata.get("ssecurity"):
                self.ssecurity = vdata["ssecurity"]
            # 跳转 → serviceToken
            resp = self._req(vdata["location"])
            # 若落到 /fe/... 带 skipUrl，跟随跳过
            final_url = resp.geturl()
            p = urllib.parse.urlsplit(final_url)
            if p.path.startswith("/fe/"):
                skip = urllib.parse.parse_qs(p.query).get("skipUrl", [None])[0]
                if skip:
                    resp = self._req(skip)
                    diag.append("skipUrl=Y")
            diag.append(f"locGET:cookies={sorted(self.cookies.keys())}")
            # 少数情况下 sts 跳转 URL 的 query 里直接带 ssecurity
            if not self.ssecurity:
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.geturl()).query)
                if q.get("ssecurity"):
                    self.ssecurity = q["ssecurity"][0]
                    diag.append("ssecFromUrl=Y")
            if not self.cookies.get("serviceToken"):
                return {"status": "error", "message": "验证通过但未获取到 serviceToken，请重试 (" + " | ".join(diag) + ")"}
            self.service_token = self.cookies.get("serviceToken")
            auth = {}
            # 收尾顺序（同一设备指纹下），与 xiaomi_miot 完全一致：
            # 1) serviceLogin → 验证通过后通常会直接返回 ssecurity，且不带 location
            # 2) 若返回 location 则跟随跳转并再查一次
            # 3) 绝不重提密码（会重新触发二次验证）
            if not self.ssecurity:
                # 与 xiaomi_miot 一致：验证通过后重新 serviceLogin，通常直接返回 ssecurity
                auth = self._service_login()
                diag.append(f"svcLogin:code={auth.get('code')},sec={'Y' if auth.get('ssecurity') else 'N'},loc={'Y' if auth.get('location') else 'N'}"
                            f",body={json.dumps({k: v for k, v in auth.items() if k != 'notificationUrl'}, ensure_ascii=False)[:180]}")
                if not auth.get("ssecurity"):
                    # serviceLogin 未直接返回 ssecurity：用同一设备指纹补一次密码登录换回 ssecurity。
                    # 若小米再次下发 notificationUrl，则交回前端重新验证，避免死循环。
                    auth2 = self._auth2(self.username, self.password)
                    diag.append(f"auth2:code={auth2.get('code')},sec={'Y' if auth2.get('ssecurity') else 'N'}"
                                f",loc={'Y' if auth2.get('location') else 'N'}"
                                f",ntf={'Y' if auth2.get('notificationUrl') else 'N'}")
                    if auth2.get("ssecurity"):
                        auth = auth2
                    elif auth2.get("notificationUrl"):
                        ntf = auth2["notificationUrl"]
                        self.verify_url = ntf if ntf.startswith("http") else ACCOUNT_BASE + ntf
                        self.identity_session = None
                        self.sms_sent = False
                        return {"status": "verify",
                                "message": "验证码已通过，但小米仍要求二次验证（诊断: " + " | ".join(diag) + "）——请重新发送验证码"}
                    else:
                        auth = auth2
                if auth.get("location"):
                    self._req(auth["location"])
                    diag.append("followedLoc=Y")
                self.ssecurity = auth.get("ssecurity") or self.ssecurity or ""
            self.service_token = self.cookies.get("serviceToken", self.service_token)
            self.ssecurity = auth.get("ssecurity") or self.ssecurity or ""
            self.user_id = str(self.cookies.get("userId") or auth.get("userId") or self.user_id or "")
            # 诊断信息落盘，便于排查
            try:
                json.dump({"time": time.strftime("%H:%M:%S"), "steps": diag},
                          open("verify_diag.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            except Exception:
                pass
            if not (self.service_token and self.ssecurity):
                if auth.get("notificationUrl"):
                    ntf = auth["notificationUrl"]
                    self.verify_url = ntf if ntf.startswith("http") else ACCOUNT_BASE + ntf
                    # 新挑战 → 旧 identity 会话已失效，重置发码状态，下次重新取会话
                    self.identity_session = None
                    self.sms_sent = False
                    return {"status": "verify",
                            "message": "登录仍需二次验证（诊断: " + " | ".join(diag) + "）——请重新发送短信验证码再试一次"}
                return {"status": "error",
                        "message": "登录收尾失败: 拿到 serviceToken 但补不到 ssecurity（诊断: " +
                                   " | ".join(diag) + "），请重新登录"}
            return {"status": "ok", "user_id": self.user_id}
        except Exception as e:
            return {"status": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}

    # ---------- 加密 API ----------

    @staticmethod
    def gen_nonce():
        millis = int(round(time.time() * 1000))
        b = (random.getrandbits(64) - 2**63).to_bytes(8, "big", signed=True)
        part2 = int(millis / 60000)
        b += part2.to_bytes((part2.bit_length() + 7) // 8, "big")
        return base64.b64encode(b).decode("utf-8")

    def signed_nonce(self, nonce):
        if not self.ssecurity:
            raise MiCloudError("缺少 ssecurity（登录凭据不完整），请退出重新登录")
        m = hashlib.sha256()
        m.update(base64.b64decode(self.ssecurity))
        m.update(base64.b64decode(nonce))
        return base64.b64encode(m.digest()).decode("utf-8")

    @staticmethod
    def rc4_encrypt(pwd, data):
        return base64.b64encode(RC4(base64.b64decode(pwd)).init1024().crypt(data)).decode()

    @staticmethod
    def rc4_decrypt(pwd, data):
        return RC4(base64.b64decode(pwd)).init1024().crypt(base64.b64decode(data))

    @staticmethod
    def sha1_sign(method, url, dat: dict, sn):
        path = urllib.parse.urlparse(url).path
        if path[:5] == "/app/":
            path = path[4:]
        arr = [str(method).upper(), path]
        for k, v in dat.items():
            arr.append(f"{k}={v}")
        arr.append(sn)
        return base64.b64encode(hashlib.sha1("&".join(arr).encode("utf-8")).digest()).decode()

    def api_cookies(self):
        st = self.service_token
        return {"userId": str(self.user_id or ""), "yetAnotherServiceToken": st,
                "serviceToken": st, "locale": "zh_CN", "timezone": "GMT+08:00",
                "is_daylight": "0", "dst_offset": "0", "channel": "MI_APP_STORE"}

    def rc4_params(self, method, url, params: dict):
        nonce = self.gen_nonce()
        sn = self.signed_nonce(nonce)
        params = dict(params)
        params["rc4_hash__"] = self.sha1_sign(method, url, params, sn)
        for k, v in params.items():
            params[k] = self.rc4_encrypt(sn, v)
        params.update({"signature": self.sha1_sign(method, url, params, sn),
                       "ssecurity": self.ssecurity, "_nonce": nonce})
        return params

    def api_call(self, base, api_path, payload, method="GET"):
        """加密调用小米云接口。base: API_HOST 或 IO_HOST。
        注意：小米云接口真实路径是 <host>/app/<api>，签名时由 sha1_sign 去掉 /app 前缀
        （与 xiaomi_miot 的 get_api_url 一致）。"""
        url = f"{base}/{api_path.lstrip('/')}"
        params = self.rc4_params(method, url, {"data": json.dumps(payload, separators=(",", ":"))})
        headers = {"X-XIAOMI-PROTOCAL-FLAG-CLI": "PROTOCAL-HTTP2",
                   "Content-Type": "application/x-www-form-urlencoded",
                   "User-Agent": self.useragent,
                   "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
                   "Accept-Encoding": "identity"}
        try:
            if method.upper() == "GET":
                # GET 必须把参数放在 query string：放进 body 会被 urllib 变成 POST，
                # 服务端按 GET 验签就直接 signature mismatch。
                rsp = self._req(f"{url}?{urllib.parse.urlencode(params)}",
                                headers=headers, extra_cookies=self.api_cookies(),
                                timeout=25).read().decode(errors="replace")
            else:
                rsp = self._req(url, data=urllib.parse.urlencode(params).encode(),
                                headers=headers, extra_cookies=self.api_cookies(),
                                timeout=25).read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            raise MiCloudError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:200]}")
        if not rsp or "error" in rsp or "invalid" in rsp:
            raise MiCloudError(f"API 异常: {rsp[:300]}")
        if "message" not in rsp:
            sn = self.signed_nonce(params["_nonce"])
            rsp = bytes(self.rc4_decrypt(sn, rsp)).decode(errors="replace")
        return json.loads(rsp)

    def list_devices(self):
        rdt = self.api_call(IO_HOST, "home/device_list", {
            "getVirtualModel": True, "getHuamiDevices": 1,
            "get_split_device": False, "support_smart_home": True,
        }, "POST")
        result = rdt.get("result") or {}
        return result.get("list") or []

    # ---------- 门锁事件视频 ----------

    def list_events(self, did, model, days=7, limit=50, begin_ms=None, end_ms=None):
        """拉取云端事件列表。

        两个坑：
        1) 单次 limit 超过 50 会直接返回空数组（不是报错），所以固定每次 50 条；
        2) 某一页可能只返回 49 条但 isContinue=true（合并/过滤导致），
           不能因为"不足 50 条"就停止翻页，否则只能拿到最近半天到一天的数据。
           正确做法是用 data.nextTime 作为下一页的 endTime 游标。
        """
        end = end_ms or int(time.time() * 1000 + 999)
        begin = begin_ms if begin_ms else end - days * 86400_000
        want = int(limit or 50)
        out, seen = [], set()
        cur = int(end)
        for _ in range(300):  # 最多翻 300 页，防死循环
            if len(out) >= want or cur <= begin:
                break
            payload = {"did": did, "model": model, "doorBell": True,
                       "eventType": "Default", "needMerge": True, "sortType": "DESC",
                       "region": "CN", "language": "zh_CN",
                       "beginTime": begin, "endTime": cur, "limit": 50}
            rdt = self.api_call(API_HOST, "common/app/get/eventlist", payload, "GET")
            data = rdt.get("data") or {}
            units = data.get("thirdPartPlayUnits") or []
            if not units:
                break
            added = 0
            for u in units:
                fid = u.get("fileId")
                if not fid or fid in seen:
                    continue
                seen.add(fid)
                added += 1
                out.append({"fileId": fid, "createTime": u.get("createTime", 0),
                            "duration": u.get("duration"), "expireTime": u.get("expireTime"),
                            "eventType": u.get("eventType") or u.get("tags"), "raw": u})
            # 游标：优先用服务端给的 nextTime，没有就用本页最早时间往前挪 1ms
            nxt = data.get("nextTime")
            if not nxt:
                nxt = min(int(u.get("createTime") or 0) for u in units) - 1
            nxt = int(nxt)
            if nxt >= cur or (added == 0 and nxt == cur):
                break
            cur = nxt
            if not data.get("isContinue") and len(units) < 50:
                break
        return out[:want]

    def build_m3u8_url(self, did, model, file_id, video_codec="H265"):
        payload = {"did": str(did), "model": model, "fileId": file_id,
                   "isAlarm": False, "videoCodec": video_codec}
        url = f"{API_HOST}/common/app/m3u8"
        pms = self.rc4_params("GET", url, {"data": json.dumps(payload, separators=(",", ":"))})
        pms["yetAnotherServiceToken"] = self.service_token
        return f"{url}?{urllib.parse.urlencode(pms)}"

    def fetch_m3u8(self, did, model, file_id):
        body = None
        for codec in ("H265", "H264"):
            try:
                url = self.build_m3u8_url(did, model, file_id, codec)
                for _ in range(3):
                    body = self._req(url).read()
                    if body and b"#EXTM3U" in body:
                        return body.decode(errors="replace")
                    time.sleep(8)
            except Exception:
                pass
        return None

    def download_video(self, m3u8_text, out_path, log_fn=print):
        """下载解密 HLS 并转 mp4，返回最终文件路径。"""
        tmp = tempfile.mkdtemp(prefix="lockvideo_")
        try:
            key_uri = key_iv = None
            segs = []
            lines = m3u8_text.splitlines()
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
            key_hex = ""
            if key_uri:
                for _ in range(3):
                    try:
                        key_hex = self._req(key_uri).read().hex()
                        break
                    except Exception as e:
                        log_fn(f"  key 下载重试: {e}")
                        time.sleep(8)
                if not key_hex:
                    raise MiCloudError("解密密钥下载失败，无法安全保存录像")

            ts_parts = []
            for idx, (url, iv) in enumerate(segs):
                data = None
                last_err = ""
                for _ in range(4):
                    try:
                        rsp = self._req(url)
                        expect = rsp.headers.get("Content-Length")
                        raw = rsp.read()
                        # 连接中断时 read() 只返回半截数据且不报错，
                        # 用 Content-Length 校验完整性，不足则重试
                        if expect and len(raw) != int(expect):
                            last_err = f"数据不完整 {len(raw)}/{expect} 字节"
                            log_fn(f"  分段{idx}重试: {last_err}")
                            time.sleep(5)
                            continue
                        if len(raw) < 1024:
                            last_err = f"数据过小 {len(raw)} 字节"
                            log_fn(f"  分段{idx}重试: {last_err}")
                            time.sleep(5)
                            continue
                        data = raw
                        break
                    except Exception as e:
                        last_err = str(e)[:120]
                        log_fn(f"  分段{idx}重试: {last_err}")
                        time.sleep(8)
                if data is None:
                    raise MiCloudError(f"分段 {idx} 下载失败: {last_err}")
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

            # 最终校验：防止半截分段混进录像库（浏览器/AI 都会解析失败）
            if self._probe_ok(out_path):
                return out_path
            raise MiCloudError("下载校验失败（云端源或网络中断导致数据不完整），已放弃保存，请重试")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @staticmethod
    def _probe_ok(path):
        ff = shutil.which("ffprobe")
        if not ff:
            return os.path.isfile(path) and os.path.getsize(path) > 4096
        try:
            r = subprocess.run(
                [ff, "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=codec_name", "-of", "default=nw=1:nk=1", path],
                capture_output=True, text=True, timeout=25)
            return r.returncode == 0 and bool((r.stdout or "").strip())
        except Exception:
            return False


# ---------------- AES 解密辅助 ----------------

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
