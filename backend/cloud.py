"""小米云接入：登录流程、设备/事件查询、录像下载、自动保存守护。"""
import json
import os
import shutil
import subprocess
import threading
import time
import traceback

from .config import (AUTH_FILE, CONF, DAEMON_STATE_FILE, conf_save)
from . import media
from mi_cloud import MiCloud, MiCloudError, IO_HOST

START_TS = time.time()

STATE = {
    "cloud": None,
    "login_state": None,
    "tasks": [],
    "log": [],
    "daemon_thread": None,
    "device_cache": {"ts": 0, "list": [], "error": ""},
    "battery_cache": {"ts": 0, "did": "", "data": None},
}
LOCK = threading.RLock()


def elog(msg):
    line = time.strftime("[%H:%M:%S] ") + msg
    with LOCK:
        STATE["log"].append(line)
        del STATE["log"][:-300]


def logs(limit=200):
    return STATE["log"][-limit:]


def run_task(name, fn):
    def wrap():
        task = {"name": name, "status": "运行中", "msg": "", "ts": time.time()}
        with LOCK:
            STATE["tasks"].append(task)
        try:
            fn()
            task["status"] = "完成"
        except Exception as e:
            task["status"] = f"失败: {type(e).__name__}: {str(e)[:160]}"
            elog(f"{name} 失败: {e}")
            elog("堆栈: " + traceback.format_exc()[-400:].replace("\n", " | "))
        task["ts"] = time.time()
    threading.Thread(target=wrap, daemon=True).start()


def tasks_snapshot():
    return list(reversed(STATE["tasks"][-12:]))


# ---------------- 登录态 ----------------

def cloud():
    return STATE.get("cloud")


def is_logged_in():
    c = STATE.get("cloud")
    return bool(c and c.service_token and c.ssecurity)


def mi_status():
    c = STATE.get("cloud")
    if not c:
        return {"logged_in": False, "username": "", "message": "未登录"}
    if c.service_token and c.ssecurity:
        return {"logged_in": True, "username": c.username or "", "message": "已登录"}
    return {"logged_in": False, "username": c.username or "", "message": "凭据不完整"}


def save_auth():
    c = STATE["cloud"]
    json.dump({"service_token": c.service_token, "ssecurity": c.ssecurity,
               "user_id": c.user_id, "username": c.username,
               "password": c.password, "client_id": c.client_id},
              open(AUTH_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def restore_auth():
    auth = MiCloud.load_auth_file(AUTH_FILE)
    if not auth:
        return
    c = MiCloud()
    c.restore_auth(auth)
    if not CONF.get("mi_client_id") and c.client_id:
        CONF["mi_client_id"] = c.client_id
        conf_save()
    if c.service_token and c.ssecurity:
        STATE["cloud"] = c
        elog(f"已恢复小米账号登录态: {(c.username or '')[:3]}***")


def _ensure_client():
    prev = STATE.get("cloud")
    saved = MiCloud.load_auth_file(AUTH_FILE)
    c = MiCloud()
    c.set_client_id(getattr(prev, "client_id", "") or saved.get("client_id")
                    or CONF.get("mi_client_id") or "")
    STATE["cloud"] = c
    return c


def autodetect_device():
    try:
        dvs = [d for d in list_devices(force=True) if "lock" in str(d.get("model", "")).lower()]
        if dvs:
            CONF["did"] = str(dvs[0]["did"])
            CONF["model"] = dvs[0]["model"]
            conf_save()
            elog(f"已自动识别门锁: {CONF['model']} did={CONF['did']}")
    except Exception as e:
        elog(f"自动识别设备失败: {e}")


def login(username, password):
    c = _ensure_client()
    saved = MiCloud.load_auth_file(AUTH_FILE)
    user = (username or "").strip() or saved.get("username", "")
    pwd = password or ""
    if not pwd and saved.get("password") and saved.get("username") == user:
        pwd = saved["password"]
    elog(f"尝试登录小米账号: {user[:3]}***")
    try:
        r = c.login(user, pwd)
    except Exception as e:
        r = {"status": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    STATE["login_state"] = {"step": r["status"], "img": r.get("img"),
                            "url": r.get("url"), "message": r.get("message", "")}
    elog(f"登录结果: {r.get('status')} {str(r.get('message', ''))[:120]}")
    if r["status"] == "ok":
        save_auth()
        if not CONF.get("did"):
            autodetect_device()
        ensure_daemon()
    return STATE["login_state"]


def login_captcha(code):
    c = STATE.get("cloud")
    if not c:
        return {"step": "login", "message": "请先发起登录"}
    try:
        r = c.login_with_captcha(code)
    except Exception as e:
        r = {"status": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    STATE["login_state"] = {"step": r["status"], "img": r.get("img"),
                            "url": r.get("url"), "message": r.get("message", "")}
    if r["status"] == "ok":
        save_auth()
        if not CONF.get("did"):
            autodetect_device()
        ensure_daemon()
    return STATE["login_state"]


def verify_send(icode=None):
    c = STATE.get("cloud")
    if not c:
        raise MiCloudError("请先发起登录")
    try:
        r = c.start_verify(icode=icode)
    except Exception as e:
        r = {"status": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    elog(f"发送验证码: {r.get('status')} {str(r.get('message', ''))[:120]}")
    STATE["login_state"] = {"step": "verify",
                            "stage": {"sms_sent": "sent", "sms_captcha": "sms_captcha"}.get(r["status"], "idle"),
                            "img": r.get("img"), "url": c.verify_url,
                            "message": r.get("message", "")}
    return STATE["login_state"]


def verify_submit(code):
    c = STATE.get("cloud")
    if not c:
        raise MiCloudError("请先发起登录")
    try:
        r = c.submit_verify(code)
    except Exception as e:
        r = {"status": "error", "message": f"{type(e).__name__}: {str(e)[:200]}"}
    elog(f"提交验证码: {r.get('status')} {str(r.get('message', ''))[:150]}")
    if r["status"] == "ok":
        STATE["login_state"] = None
        save_auth()
        if not CONF.get("did"):
            autodetect_device()
        ensure_daemon()
        return {"step": "ok", "message": "登录成功"}
    STATE["login_state"] = {"step": "verify",
                            "stage": "idle" if r["status"] == "verify" else "sent",
                            "url": c.verify_url, "message": r.get("message", "")}
    return STATE["login_state"]


def import_auth(raw):
    raw = (raw or "").strip()
    if raw.startswith("&&&START&&&"):
        raw = raw[len("&&&START&&&"):]
    data = json.loads(raw)
    tok, sec = data.get("service_token"), data.get("ssecurity")
    if not (tok and sec):
        raise ValueError("内容里没有 service_token / ssecurity，可能贴错文件了")
    cid = str(data.get("device_id") or data.get("client_id") or "").strip()
    c = MiCloud()
    if cid:
        c.set_client_id(cid)
        CONF["mi_client_id"] = cid
        conf_save()
    c.restore_auth({"service_token": tok, "ssecurity": sec,
                    "user_id": str(data.get("user_id") or ""),
                    "username": data.get("username") or ""})
    STATE["cloud"] = c
    STATE["login_state"] = None
    save_auth()
    elog(f"已导入 xiaomi_miot 登录态: user_id={c.user_id}")
    try:
        dvs = c.list_devices()
        elog(f"导入校验通过，账号下设备 {len(dvs)} 台")
    except Exception as e:
        STATE["cloud"] = None
        raise MiCloudError(f"导入的凭据不可用: {str(e)[:120]} —— 请在 HA 里重新加载 xiaomi_miot 生成新凭证")
    if not CONF.get("did"):
        autodetect_device()
    ensure_daemon()
    return True


def logout():
    STATE["cloud"] = None
    STATE["login_state"] = None
    if os.path.exists(AUTH_FILE):
        os.remove(AUTH_FILE)
    elog("已退出小米账号")


def login_state():
    st = STATE.get("login_state")
    if not st:
        return {"step": "idle"}
    return {"step": st.get("step"), "stage": st.get("stage"),
            "url": st.get("url"), "message": st.get("message", ""),
            "has_captcha": bool(st.get("img"))}


def captcha_bytes():
    st = STATE.get("login_state") or {}
    img = st.get("img")
    if not img:
        return None
    import base64
    return base64.b64decode(img)


# ---------------- 设备 ----------------

def list_devices(force=False):
    if not is_logged_in():
        return []
    with LOCK:
        cache = STATE["device_cache"]
        if not force and cache["list"] and time.time() - cache["ts"] < 60:
            return cache["list"]
    try:
        lst = [d for d in STATE["cloud"].list_devices() if d.get("did")]
        with LOCK:
            STATE["device_cache"] = {"ts": time.time(), "list": lst, "error": ""}
        return lst
    except Exception as e:
        with LOCK:
            STATE["device_cache"] = {"ts": time.time(), "list": STATE["device_cache"]["list"], "error": str(e)[:160]}
        raise


def _firmware(d):
    for key in ("fw_ver", "fwVersion", "fw_version", "firmware", "version"):
        if d.get(key):
            return str(d[key])
    extra = d.get("extra") or {}
    if isinstance(extra, dict):
        for key in ("fw_version", "fw_ver", "firmware_version"):
            if extra.get(key):
                return str(extra[key])
    return ""


def battery_status(force=False):
    """读取门锁/门铃电量（MIoT 属性：4.1003 门锁，10.1 门铃），带 2 分钟缓存。"""
    did = CONF.get("did")
    if not is_logged_in() or not did:
        return None
    with LOCK:
        cache = STATE["battery_cache"]
        if not force and cache["data"] and cache["did"] == did and time.time() - cache["ts"] < 120:
            return cache["data"]
    try:
        payload = {"params": [
            {"did": did, "siid": 4, "piid": 1003},
            {"did": did, "siid": 10, "piid": 1},
        ]}
        r = STATE["cloud"].api_call(IO_HOST, "miotspec/prop/get", payload, "POST")
        vals = {}
        for it in r.get("result") or []:
            if it.get("code") == 0 and it.get("value") is not None:
                vals[f"{it['siid']}.{it['piid']}"] = {
                    "value": int(it["value"]), "update": int(it.get("updateTime") or 0)}
        data = {"lock": vals.get("4.1003"), "doorbell": vals.get("10.1"),
                "ts": int(time.time())}
        with LOCK:
            STATE["battery_cache"] = {"ts": time.time(), "did": did, "data": data}
        return data
    except Exception as e:
        elog(f"读取电量失败: {e}")
        with LOCK:
            return STATE["battery_cache"]["data"] if STATE["battery_cache"]["did"] == did else None


def check_battery_alert():
    """按阈值检查门锁/门铃电量，低于阈值时发送站内通知（同一设备 12 小时内只提醒一次）。"""
    if not CONF.get("battery_warn_enabled", True):
        return []
    data = battery_status()
    if not data:
        return []
    threshold = int(CONF.get("battery_warn_threshold", 20))
    recent, _ = media.notifications_list()
    cutoff = time.time() - 12 * 3600
    alerts = []
    for key, label in (("lock", "门锁"), ("doorbell", "门铃")):
        item = data.get(key)
        if not item or item.get("value") is None:
            continue
        value = int(item["value"])
        if value > threshold:
            continue
        title = f"{label}电量不足"
        if any(n.get("kind") == "battery" and n.get("title") == title and n.get("ts", 0) > cutoff
               for n in recent):
            continue
        media.notify("warning", title,
                     f"当前电量 {value}%，已低于提醒阈值 {threshold}%，请及时更换电池",
                     kind="battery")
        elog(f"低电量提醒: {label} {value}% <= {threshold}%")
        alerts.append({"device": label, "value": value, "threshold": threshold})
    return alerts


def battery_loop():
    while True:
        try:
            if is_logged_in():
                check_battery_alert()
        except Exception as e:
            elog(f"电量检查异常: {e}")
        time.sleep(600)


def device_status():
    did, model = CONF.get("did", ""), CONF.get("model", "")
    out = {"did": did, "model": model, "name": "智能锁", "online": None,
           "firmware": "", "last_seen": "", "cloud_ready": is_logged_in(),
           "battery": None, "error": ""}
    if not is_logged_in():
        return out
    try:
        lst = list_devices()
    except Exception as e:
        out["error"] = str(e)[:120]
        return out
    if not lst:
        return out
    d = next((x for x in lst if str(x.get("did")) == str(did)), lst[0] if len(lst) == 1 else None)
    if not d:
        out["error"] = "账号下未找到该设备"
        return out
    out["name"] = d.get("name") or "智能锁"
    out["model"] = d.get("model") or model
    out["did"] = str(d.get("did") or did)
    out["firmware"] = _firmware(d)
    online = d.get("isOnline")
    if online is None:
        online = d.get("online")
    out["online"] = bool(online) if online is not None else None
    out["last_seen"] = str(d.get("lastOnline") or d.get("updateTime") or "")
    out["battery"] = battery_status()
    return out


# ---------------- 事件 / 下载 ----------------

def list_events(days=7, limit=200):
    if not is_logged_in():
        raise MiCloudError("需要先登录小米账号")
    if not CONF.get("did"):
        raise MiCloudError("尚未设置门锁设备")
    return STATE["cloud"].list_events(CONF["did"], CONF["model"], days=days, limit=limit)


def cloud_events_view(days=7, limit=800):
    events = list_events(days=days, limit=limit)
    saved_ids = {v.get("file_id") for v in media.meta_load().values() if v.get("file_id")}
    out = []
    for e in events:
        out.append({
            "file_id": e.get("fileId"),
            "create_ts": e.get("createTime", 0),
            "time": media.fmt_dt((e.get("createTime") or 0) / 1000),
            "duration": e.get("duration"),
            "event_type": e.get("eventType") or "",
            "saved": e.get("fileId") in saved_ids,
        })
    return out


def _after_download_ai(rel):
    """新录像转码完成后，按配置自动加入 AI 识别队列。"""
    if CONF.get("ai_auto_analyze"):
        try:
            from . import ai as aimod
            aimod.enqueue(rel)
        except Exception:
            pass


def download_one(event, auto_transcode=True):
    conf = CONF
    tim = event["createTime"] / 1000
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(tim))
    day = time.strftime("%Y-%m-%d", time.localtime(tim))
    day_dir = os.path.join(conf["save_dir"], day)
    os.makedirs(day_dir, exist_ok=True)
    out = os.path.join(day_dir, f"lock_{stamp}.mp4")
    rel = f"{day}/lock_{stamp}.mp4"
    if os.path.exists(out) or os.path.exists(out[:-4] + ".ts"):
        if not media.meta_load().get(rel):
            media.meta_set(rel, event_ts=int(event["createTime"]), event_time=media.fmt_dt(tim),
                           file_id=event.get("fileId"), event_type=event.get("eventType") or "",
                           did=conf.get("did"), model=conf.get("model"),
                           saved_at=int(os.path.getmtime(out if os.path.exists(out) else out[:-4] + ".ts")),
                           size=os.path.getsize(out if os.path.exists(out) else out[:-4] + ".ts"),
                           source="cloud")
        return "exists"
    m3u8 = STATE["cloud"].fetch_m3u8(conf["did"], conf["model"], event["fileId"])
    if not m3u8:
        media.slog("upload", rel, False, "无法获取 m3u8 清单")
        raise MiCloudError("无法获取 m3u8 清单")
    # 网络抖动导致的分段损坏重下即可恢复，先本地重试一次再向上抛错
    final = None
    last_err = None
    for attempt in (1, 2):
        try:
            final = STATE["cloud"].download_video(m3u8, out, log_fn=elog)
            break
        except MiCloudError as e:
            last_err = e
            if attempt == 1:
                elog(f"下载校验失败，重试第 2 次: {e}")
                time.sleep(5)
    if final is None:
        media.slog("upload", rel, False, f"下载失败: {last_err}")
        raise last_err
    rel_final = os.path.relpath(final, conf["save_dir"]).replace("\\", "/")
    media.meta_set(rel_final, event_ts=int(event["createTime"]), event_time=media.fmt_dt(tim),
                   file_id=event.get("fileId"), event_type=event.get("eventType") or "",
                   did=conf.get("did"), model=conf.get("model"),
                   saved_at=int(time.time()), size=os.path.getsize(final),
                   duration=media.probe_duration(final), source="cloud")
    media.slog("upload", rel_final, True, "已保存到存储")
    media.notify("success", "录像已保存", f"{media.fmt_dt(tim)} 的录像已保存到存储", kind="recording")
    elog(f"已保存: {rel_final}")
    if auto_transcode:
        media.auto_transcode_async(rel_final, done_cb=_after_download_ai)
    return final


def redownload_video(rel):
    """源文件损坏（转码降级）时按 file_id 强制从小米云重新下载并覆盖。

    最多自动重试 2 次（记录在 meta.auto_redl），防止云端源本身损坏导致死循环。
    """
    rel = rel.replace("\\", "/")
    m = media.meta_load().get(rel) or {}
    file_id = m.get("file_id")
    if not file_id:
        return False  # 非云端下载的录像，无从重下
    if not is_logged_in() or not CONF.get("did"):
        media.notify("warning", "自动重新下载失败",
                     f"{rel} 未登录小米账号或未设置设备，请稍后手动重新同步")
        return False
    tries = int(m.get("auto_redl") or 0)
    if tries >= 2:
        return False  # 重试过仍损坏，云端源可能本身有问题，不再循环
    ts = m.get("event_ts") or 0
    if ts and ts > 10 ** 12:
        ts //= 1000
    if not ts:
        t = media.parse_name_ts(os.path.basename(rel))
        ts = int(t) if t else 0
    if not ts:
        return False
    out = os.path.join(CONF["save_dir"], rel.replace("/", os.sep))
    bak = out + ".corrupt.bak"
    media.notify("info", "自动重新下载", f"{rel} 源文件损坏，正在从小米云重新下载…")
    try:
        os.replace(out, bak)  # 挪走坏文件，避免下载被判"已存在"跳过
    except OSError:
        return False  # 文件被占用（正在播放），下次播放时再试，不计次数
    try:
        final = download_one({"fileId": file_id, "createTime": int(ts * 1000),
                              "eventType": m.get("event_type") or ""}, auto_transcode=False)
        if final and final != "exists" and os.path.isfile(final):
            media.drop_transcode_cache(rel)
            media.meta_set(rel, size=os.path.getsize(final),
                           duration=media.probe_duration(final), saved_at=int(time.time()))
            media.notify("success", "损坏录像已修复", f"{rel} 已重新下载替换，稍后自动重新识别")
        else:
            media.notify("warning", "自动重新下载失败", f"{rel} 未获取到新文件，请手动重新同步")
        media.meta_set(rel, auto_redl=tries + 1)
        try:
            if bak and os.path.exists(bak):
                os.remove(bak)
        except OSError:
            pass
        try:
            from . import ai as aimod
            # 先完成可播转码，再对新文件重新做 AI 识别，避免读到被替换的旧句柄
            media.auto_transcode_async(rel, done_cb=lambda _r: aimod.enqueue(_r))
        except Exception:
            pass
        return True
    except Exception as e:
        try:
            if bak and os.path.exists(bak) and not os.path.exists(out):
                os.replace(bak, out)  # 失败还原坏文件，保住降级可播片段
        except OSError:
            pass
        media.meta_set(rel, auto_redl=tries + 1)
        media.notify("warning", "自动重新下载失败", f"{rel}: {str(e)[:140]}")
        return False


def _decode_ok(path):
    """完整解码校验：能发现头部正常但数据流损坏的文件。"""
    ff = shutil.which("ffmpeg")
    if not ff:
        return True
    try:
        r = subprocess.run([ff, "-v", "error", "-i", path, "-f", "null", "-"],
                           capture_output=True, text=True, errors="replace", timeout=90)
        return r.returncode == 0
    except Exception:
        return True


def scan_and_fix_corrupt():
    """全量扫描录像：解码损坏的先自动重新下载（最多 2 次），仍损坏则移入回收站。"""
    if not is_logged_in() or not CONF.get("did"):
        raise MiCloudError("需要先登录小米账号")
    m = media.meta_load()
    root = CONF["save_dir"]
    rels = [rel for rel in m
            if os.path.isfile(os.path.join(root, rel.replace("/", os.sep)))]
    media.notify("info", "损坏录像扫描", f"开始全量解码校验，共 {len(rels)} 条录像…")
    corrupt = [rel for rel in rels
               if not _decode_ok(os.path.join(root, rel.replace("/", os.sep)))]
    if not corrupt:
        media.notify("success", "损坏录像扫描", f"校验完成，{len(rels)} 条录像全部完好")
        return {"corrupt": [], "fixed": [], "recycled": []}
    media.notify("warning", "损坏录像扫描",
                 f"校验完成，发现 {len(corrupt)} 条损坏录像，开始自动修复…")
    fixed, recycled = [], []
    for rel in corrupt:
        p = os.path.join(root, rel.replace("/", os.sep))
        tries = int((m.get(rel) or {}).get("auto_redl") or 0)
        ok = _decode_ok(p)
        for _ in range(2):
            if ok or tries >= 2:
                break
            if not redownload_video(rel):
                break  # 无法重下（无 file_id / 未登录 / 文件被占用）
            tries += 1
            ok = _decode_ok(p)
        if ok:
            fixed.append(rel)
            try:
                from . import ai as aimod
                media.auto_transcode_async(rel, done_cb=lambda _r: aimod.enqueue(_r))
            except Exception:
                pass
        else:
            try:
                media.move_to_recycle(rel, "源文件损坏（重新下载无效）")
                recycled.append(rel)
                media.notify("warning", "损坏录像已移入回收站",
                             f"{rel} 云端源损坏且重新下载无效，可从回收站恢复")
            except Exception as e:
                media.notify("warning", "损坏录像处理失败", f"{rel}: {str(e)[:120]}")
    media.notify("info", "损坏录像扫描",
                 f"处理完成：损坏 {len(corrupt)} 条，重下修复 {len(fixed)} 条，"
                 f"移入回收站 {len(recycled)} 条")
    return {"corrupt": corrupt, "fixed": fixed, "recycled": recycled}


def meta_enrich(days=30):
    if not is_logged_in():
        raise MiCloudError("需要先登录小米账号")
    events = list_events(days=days, limit=500)
    by_ts = {}
    for e in events:
        by_ts.setdefault(int(e["createTime"] / 1000), e)
    m = media.meta_load()
    n = 0
    for rel, it in m.items():
        if it.get("file_id"):
            continue
        ts = int((it.get("event_ts") or 0) / 1000)
        hit = None
        for d in (0, -1, 1, -2, 2):
            if ts + d in by_ts:
                hit = by_ts[ts + d]
                break
        if hit:
            it["file_id"] = hit["fileId"]
            it["event_ts"] = int(hit["createTime"])
            it["event_time"] = media.fmt_dt(hit["createTime"] / 1000)
            it["event_type"] = hit.get("eventType") or ""
            it["did"], it["model"] = CONF.get("did"), CONF.get("model")
            it["source"] = "cloud"
            n += 1
    if n:
        with media.LOCK:
            media.meta_save(m)
        elog(f"从云端补全元数据 {n} 条")
    return n


def recording_state():
    daemon_on = bool(CONF.get("autodl"))
    active = [t for t in STATE["tasks"] if t["status"] == "运行中"]
    fails = [x for x in media.storage_logs(50) if x["action"] == "upload" and not x["ok"]
             and time.time() - x["ts"] < 600]
    if active:
        status, level = "上传中", "processing"
    elif fails:
        status, level = "上传失败", "error"
    elif daemon_on:
        status, level = "正常", "ok"
    else:
        status, level = "未开启守护", "idle"
    return {"daemon": daemon_on, "status": status, "level": level,
            "active_tasks": len(active), "recent_fail": len(fails),
            "interval": int(CONF.get("poll_interval", 60))}


# ---------------- 后台守护 ----------------

def daemon_loop():
    while CONF.get("autodl") and STATE.get("cloud"):
        try:
            state = MiCloud.load_auth_file(DAEMON_STATE_FILE)
            events = list_events(days=2, limit=20)
            new = [e for e in events if e["createTime"] > state.get("last", 0)] if state.get("last") else events[:1]
            for e in sorted(new, key=lambda x: x["createTime"]):
                try:
                    download_one(e)
                except Exception as ex:
                    elog(f"守护下载失败: {ex}")
                    media.slog("upload", e.get("fileId", ""), False, str(ex)[:160])
                    media.notify("error", "录像保存失败", str(ex)[:160], kind="recording")
                    continue
                state["last"] = e["createTime"]
                json.dump(state, open(DAEMON_STATE_FILE, "w", encoding="utf-8"))
        except Exception as ex:
            elog(f"守护轮询异常: {ex}")
        for _ in range(int(CONF.get("poll_interval", 60))):
            if not CONF.get("autodl"):
                break
            time.sleep(1)


def purge_loop():
    last_clean = 0
    while True:
        try:
            media.purge_recycle()
            if time.time() - last_clean > 3600:
                media.cleanup_expired()
                last_clean = time.time()
            if media.storage_stats().get("warning"):
                media.notify("warning", "存储空间不足", "NAS 剩余空间低于安全阈值，请及时清理", kind="storage")
        except Exception as ex:
            elog(f"后台清理异常: {ex}")
        time.sleep(3600)


def ensure_daemon():
    if CONF.get("autodl") and (STATE["daemon_thread"] is None or not STATE["daemon_thread"].is_alive()):
        STATE["daemon_thread"] = threading.Thread(target=daemon_loop, daemon=True)
        STATE["daemon_thread"].start()


def start_background():
    restore_auth()
    if not CONF.get("mi_client_id"):
        CONF["mi_client_id"] = MiCloud().client_id
        conf_save()
    ensure_daemon()
    threading.Thread(target=purge_loop, daemon=True).start()
    threading.Thread(target=battery_loop, daemon=True).start()
    threading.Thread(target=media.meta_probe_durations, daemon=True).start()
