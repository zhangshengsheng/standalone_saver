"""FastAPI 入口：认证、监控首页、录像/事件/存储/设备/通知/设置等接口。"""
import csv
import io
import os
import tempfile
import time
import urllib.parse
import zipfile
from datetime import date, datetime, timedelta

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import ai as aimod, auth, cloud as cloudsvc, media, progress as prog, resources as res
from .config import APP_DIR, CONF, conf_update, ensure_dirs

APP_VERSION = "2.7.7"
WEB_DIR = os.path.join(APP_DIR, "web")

app = FastAPI(title="智能锁视频监控中心", version=APP_VERSION, docs_url="/api/docs")


@app.on_event("startup")
def _startup():
    ensure_dirs()
    try:
        aimod.init_db()
    except Exception:
        pass
    try:
        media.meta_backfill()
    except Exception:
        pass
    try:
        media.sync_workers()
        aimod.resume_queued()   # 重启后恢复未完成 AI 队列，避免永久排队
        for rel in prog.pending_rels("transcode"):
            media.auto_transcode_async(rel)  # 恢复未完成的转码任务
    except Exception:
        pass
    try:
        # 启动时巡检 GPU 并输出异常原因（同时写入通知与容器日志）
        media.engine_status()
        aimod.ai_engine_status()
        rep = res.report()
        if rep["issues"]:
            media.notify("warning", "GPU 启动自检发现异常",
                         "；".join(f"{x['title']}：{x['reason']} {x.get('detail', '')}".strip()
                                  for x in rep["issues"])[:600], kind="gpu", force=True)
    except Exception:
        pass
    cloudsvc.start_background()


# ---------------- 鉴权 ----------------

def authed(request: Request):
    auth.require_auth(request)


def _login_response(token: str, payload: dict):
    resp = JSONResponse(payload)
    resp.set_cookie(auth.COOKIE_NAME, token, httponly=True, samesite="lax",
                    max_age=auth.SESSION_TTL)
    return resp


@app.get("/api/auth/status")
def auth_status(request: Request):
    return {
        "initialized": auth.initialized(),
        "authed": auth.is_authed(auth.session_token(request)),
        "system_name": CONF.get("system_name", "智能锁视频监控中心"),
        "version": APP_VERSION,
        "notify_desktop": bool(CONF.get("notify_desktop", False)),
    }


@app.post("/api/auth/setup")
def auth_setup(payload: dict = Body(...)):
    if auth.initialized():
        raise HTTPException(400, "系统已初始化")
    pw = str(payload.get("password") or "")
    pw2 = str(payload.get("password2") or "")
    if len(pw) < 4:
        raise HTTPException(400, "密码至少 4 位")
    if pw != pw2:
        raise HTTPException(400, "两次输入的密码不一致")
    auth.set_password(pw)
    media.op_log("初始化", "设置访问密码")
    return _login_response(auth.create_session(), {"ok": True})


def _client_ip(request: Request) -> str:
    if os.environ.get("WB_TRUST_PROXY"):
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.get("/api/auth/captcha")
def auth_captcha(request: Request):
    data, mime = auth.captcha_image(_client_ip(request))
    return Response(data, media_type=mime, headers={"Cache-Control": "no-store"})


@app.post("/api/auth/login")
def auth_login(request: Request, payload: dict = Body(...)):
    if not auth.initialized():
        raise HTTPException(400, "系统尚未初始化")
    ip = _client_ip(request)
    st = auth.check_ip(ip)
    if st["banned"]:
        wait = max(1, (st["retry_after"] + 59) // 60)
        media.op_log("登录被封禁", f"{ip} 剩余 {st['retry_after']}s", ip)
        raise HTTPException(429, {"message": f"尝试次数过多，当前 IP 已被封禁，请约 {wait} 分钟后再试",
                                  "banned": True, "retry_after": st["retry_after"]})
    if st["need_captcha"] and not auth.verify_captcha(ip, str(payload.get("captcha") or "")):
        r = auth.record_failure(ip)
        media.op_log("登录失败", f"验证码错误（第 {r['fails']} 次）", ip)
        if r["banned"]:
            raise HTTPException(429, {"message": "尝试次数过多，当前 IP 已被封禁 30 分钟",
                                      "banned": True, "retry_after": r["retry_after"]})
        remain = max(0, auth.BAN_AFTER - r["fails"])
        raise HTTPException(400, {"message": f"验证码错误，还可尝试 {remain} 次",
                                  "need_captcha": True, "fails": r["fails"], "remaining": remain})
    if str(payload.get("password") or "") != CONF.get("web_password"):
        r = auth.record_failure(ip)
        media.op_log("登录失败", f"密码错误（第 {r['fails']} 次）", ip)
        if r["banned"]:
            raise HTTPException(429, {"message": "尝试次数过多，当前 IP 已被封禁 30 分钟",
                                      "banned": True, "retry_after": r["retry_after"]})
        remain = max(0, auth.BAN_AFTER - r["fails"])
        msg = "密码错误" + (f"，还可尝试 {remain} 次" if remain else "")
        raise HTTPException(401, {"message": msg, "need_captcha": r["need_captcha"],
                                  "fails": r["fails"], "remaining": remain})
    auth.record_success(ip)
    media.op_log("登录成功", "", ip)
    return _login_response(auth.create_session(), {"ok": True})


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    auth.drop_session(auth.session_token(request))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME)
    return resp


@app.post("/api/auth/password", dependencies=[Depends(authed)])
def auth_password(payload: dict = Body(...)):
    if str(payload.get("old") or "") != CONF.get("web_password"):
        raise HTTPException(400, "当前密码错误")
    pw = str(payload.get("new") or "")
    if len(pw) < 4:
        raise HTTPException(400, "新密码至少 4 位")
    auth.set_password(pw)
    media.op_log("修改密码", "")
    return {"ok": True}


# ---------------- 监控首页 ----------------

def _today():
    return time.strftime("%Y-%m-%d")


@app.get("/api/dashboard", dependencies=[Depends(authed)])
def dashboard():
    videos = media.list_saved()
    today = _today()
    today_videos = [v for v in videos if v["prod_day"] == today]
    storage = media.storage_stats()
    device = cloudsvc.device_status()
    recording = cloudsvc.recording_state()
    unread = media.notifications_list()[1]

    trend = []
    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        trend.append({"day": d, "label": d[5:], "count": sum(1 for v in videos if v["prod_day"] == d)})

    return {
        "device": device,
        "stats": {
            "today_videos": len(today_videos),
            "today_events": len(today_videos),
            "total_videos": len(videos),
            "total_size": sum(v["size"] for v in videos),
            "total_size_text": media.human_size(sum(v["size"] for v in videos)),
            "recycle_count": storage["recycle_count"],
            "unread": unread,
        },
        "storage": storage,
        "recording": recording,
        "latest_video": videos[0] if videos else None,
        "recent_events": videos[:6],
        "trend": trend,
        "system": {
            "name": CONF.get("system_name", "智能锁视频监控中心"),
            "version": APP_VERSION,
            "uptime": int(time.time() - cloudsvc.START_TS),
            "mi_logged_in": cloudsvc.is_logged_in(),
            "nas_connected": storage["connected"],
            "ffmpeg": bool(__import__("shutil").which("ffmpeg")),
            "encoder": media.pick_encoder(),
        },
        "tasks": cloudsvc.tasks_snapshot(),
    }


# ---------------- 录像 / 事件 ----------------

def _paginate(items, page, page_size):
    page = max(1, int(page or 1))
    page_size = max(1, min(500, int(page_size or 60)))
    start = (page - 1) * page_size
    return items[start:start + page_size], {"page": page, "page_size": page_size,
                                            "total": len(items),
                                            "pages": max(1, (len(items) + page_size - 1) // page_size)}


@app.get("/api/videos", dependencies=[Depends(authed)])
def videos(date_: str = Query("", alias="date"), date_from: str = "", date_to: str = "",
           category: str = "", q: str = "", page: int = 1, page_size: int = 60):
    items = media.query_videos(date_, date_from, date_to, category, q)
    page_items, meta_info = _paginate(items, page, page_size)
    return {**meta_info, "items": page_items, "categories": media.CATEGORY_LABELS}


@app.get("/api/video", dependencies=[Depends(authed)])
def video_detail(rel: str):
    item = media.find_saved(rel)
    if not item:
        raise HTTPException(404, "录像不存在")
    items = media.list_saved()
    idx = next((i for i, x in enumerate(items) if x["rel"] == rel), None)
    prev = items[idx + 1]["rel"] if idx is not None and idx + 1 < len(items) else None
    nxt = items[idx - 1]["rel"] if idx is not None and idx > 0 else None
    codec = media.probe_codec(media.safe_join(rel))
    need = media.needs_transcode(media.safe_join(rel))
    return {"item": item, "prev": prev, "next": nxt, "codec": codec,
            "needs_transcode": need, "playable": not need}


@app.get("/api/events", dependencies=[Depends(authed)])
def events(date_: str = Query("", alias="date"), date_from: str = "", date_to: str = "",
           category: str = "", q: str = "", page: int = 1, page_size: int = 50):
    items = media.query_videos(date_, date_from, date_to, category, q)
    page_items, meta_info = _paginate(items, page, page_size)
    out = []
    for x in page_items:
        out.append({
            "id": x["rel"], "rel": x["rel"], "time": x["event_time"],
            "prod_day": x["prod_day"], "type": x["event_label"], "category": x["category"],
            "duration": x["duration"], "size": x["size"], "size_text": media.human_size(x["size"]),
            "thumb_url": x["thumb_url"], "status": "已归档", "note": "",
        })
    return {**meta_info, "items": out, "categories": media.CATEGORY_LABELS}


@app.post("/api/videos/delete", dependencies=[Depends(authed)])
def videos_delete(payload: dict = Body(...)):
    rels = payload.get("rels") or []
    ok, failed = 0, []
    for rel in rels:
        try:
            media.move_to_recycle(rel)
            ok += 1
        except Exception as e:
            failed.append({"rel": rel, "error": str(e)[:120]})
    media.op_log("删除录像", f"成功 {ok} 个，失败 {len(failed)} 个")
    return {"ok": ok, "failed": failed}


@app.post("/api/videos/scan-corrupt", dependencies=[Depends(authed)])
def videos_scan_corrupt():
    """全量扫描损坏录像：先尝试重新下载，仍损坏则移入回收站（后台任务）。"""
    if not cloudsvc.is_logged_in():
        raise HTTPException(400, "需要先登录小米账号（损坏录像会尝试重新下载）")
    cloudsvc.run_task("损坏录像扫描修复", cloudsvc.scan_and_fix_corrupt)
    return {"ok": True, "message": "扫描任务已开始，进度见消息通知"}


@app.post("/api/videos/transcode-all", dependencies=[Depends(authed)])
def videos_transcode_all():
    """把历史非 H.264 录像批量转为浏览器可直接播放的格式（后台任务）。"""
    cloudsvc.run_task("批量转码为可播格式", media.batch_transcode_pending)
    return {"ok": True, "message": "批量转码任务已开始，进度见消息通知"}


@app.post("/api/videos/transcode", dependencies=[Depends(authed)])
def video_transcode(payload: dict = Body(...)):
    """对单条录像手动发起转码（后台任务）。"""
    rel = str(payload.get("rel") or "").replace("\\", "/")
    if not media.find_saved(rel):
        raise HTTPException(404, "录像不存在")
    force = bool(payload.get("force"))

    def job():
        r = media.transcode_saved_video(rel, force=force)
        msg = {"converted": "已转为浏览器可直接播放的 H.264 MP4",
               "skipped": "已是可播格式，无需转换"}.get(r["status"], r.get("reason", "转码失败"))
        media.notify("info" if r["status"] != "failed" else "warning", "录像转码", f"{rel}: {msg}")

    cloudsvc.run_task("转码 " + os.path.basename(rel), job)
    return {"ok": True, "message": "转码任务已开始"}


@app.post("/api/videos/share", dependencies=[Depends(authed)])
def videos_share(payload: dict = Body(...)):
    rel = payload.get("rel") or ""
    hours = int(payload.get("hours") or 24)
    try:
        token = media.create_share(rel, hours)
    except Exception as e:
        raise HTTPException(400, str(e))
    media.op_log("生成分享链接", rel)
    return {"token": token, "url": f"/share/{token}", "expire_hours": hours}


@app.post("/api/videos/zip", dependencies=[Depends(authed)])
def videos_zip(payload: dict = Body(...)):
    rels = payload.get("rels") or []
    if not rels:
        raise HTTPException(400, "请选择要下载的录像")
    tmp = tempfile.NamedTemporaryFile(prefix="lockvideos_", suffix=".zip", delete=False)
    tmp.close()
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_STORED) as zf:
        for rel in rels:
            try:
                p = media.safe_join(rel)
                if os.path.isfile(p):
                    zf.write(p, arcname=rel.replace("/", "_"))
            except Exception:
                continue
    media.op_log("批量下载", f"{len(rels)} 个录像")
    return FileResponse(tmp.name, filename=f"lock_videos_{time.strftime('%Y%m%d_%H%M%S')}.zip",
                        media_type="application/zip", background=BackgroundTask(os.remove, tmp.name))


@app.get("/api/videos/export", dependencies=[Depends(authed)])
def videos_export():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["产生时间", "事件类型", "文件名", "相对路径", "时长(秒)", "大小(字节)",
                "保存时间", "云端fileId", "记录来源"])
    for i in media.list_saved():
        w.writerow([i["event_time"], i["event_label"], i["name"], i["rel"],
                    i.get("duration") or "", i["size"], i["saved_time"],
                    i.get("file_id") or "", i.get("source") or ""])
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="lock_videos.csv"'})


# ---------------- 媒体文件 ----------------

@app.get("/media/{rel:path}")
def media_file(rel: str, request: Request):
    auth.require_auth(request)
    try:
        p = media.safe_join(urllib.parse.unquote(rel))
    except Exception:
        raise HTTPException(400, "非法路径")
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        p, _transcoded = media.ensure_web_playable(urllib.parse.unquote(rel))
    except media.PlaybackError as e:
        raise HTTPException(415, str(e))
    ext = os.path.splitext(p)[1].lower()
    ctype = {".mp4": "video/mp4", ".ts": "video/mp2t"}.get(ext, "application/octet-stream")
    return FileResponse(p, media_type=ctype)


@app.get("/download/{rel:path}")
def download_file(rel: str, request: Request):
    auth.require_auth(request)
    try:
        p = media.safe_join(urllib.parse.unquote(rel))
    except Exception:
        raise HTTPException(400, "非法路径")
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    media.op_log("下载录像", rel)
    return FileResponse(p, filename=os.path.basename(p), media_type="application/octet-stream")


@app.get("/thumb")
def thumb(f: str, request: Request):
    auth.require_auth(request)
    tp = media.ensure_thumb(urllib.parse.unquote(f))
    if tp:
        return FileResponse(tp, media_type="image/jpeg",
                            headers={"Cache-Control": "public, max-age=86400"})
    return Response(media.PLACEHOLDER_SVG, media_type="image/svg+xml")


@app.get("/share/{token}", response_class=HTMLResponse)
def share_page(token: str):
    item = media.resolve_share(token)
    if not item:
        return HTMLResponse("<h2 style='font-family:sans-serif;padding:40px'>链接已失效或已过期</h2>", status_code=404)
    rel = item["rel"]
    q = urllib.parse.quote(rel)
    expire = media.fmt_dt(item["expire"])
    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>录像分享</title>
<style>body{{margin:0;background:#0b0f17;color:#e6ecf7;font-family:system-ui,sans-serif}}
.wrap{{max-width:860px;margin:6vh auto;padding:0 16px}}video{{width:100%;border-radius:14px;background:#000;box-shadow:0 20px 60px rgba(0,0,0,.5)}}
h2{{font-weight:600}}p{{color:#8b98ad}}</style></head>
<body><div class="wrap"><h2>智能锁录像分享</h2>
<video controls autoplay src="/share-media/{token}"></video>
<p>文件名：{rel} · 有效期至 {expire}</p></div></body></html>"""


@app.get("/share-media/{token}")
def share_media(token: str):
    item = media.resolve_share(token)
    if not item:
        raise HTTPException(404, "链接已失效")
    p = media.safe_join(item["rel"])
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        p, _transcoded = media.ensure_web_playable(item["rel"])
    except media.PlaybackError as e:
        raise HTTPException(415, str(e))
    ext = os.path.splitext(p)[1].lower()
    ctype = {".mp4": "video/mp4", ".ts": "video/mp2t"}.get(ext, "application/octet-stream")
    return FileResponse(p, media_type=ctype)


# ---------------- AI 识别 ----------------

@app.get("/api/ai/status", dependencies=[Depends(authed)])
def ai_status():
    return {**aimod.models_status(), "stats": aimod.stats(),
            "queue": aimod.pending_count(),
            "engine": aimod.ai_engine_status(), "gpu": res.report(),
            "progress": prog.snapshot("ai")["ai"],
            "config": {"ai_match_threshold": float(CONF.get("ai_match_threshold", 0.363)),
                       "ai_recycle_empty": bool(CONF.get("ai_recycle_empty", False)),
                       "ai_auto_analyze": bool(CONF.get("ai_auto_analyze", False)),
                       "ai_backend": str(CONF.get("ai_backend", "auto")),
                       "ai_workers": int(CONF.get("ai_workers", 2)),
                       "ai_cpu_threads": int(CONF.get("ai_cpu_threads", 2)),
                       "ai_sample_fps": float(CONF.get("ai_sample_fps", 3)),
                       "ai_max_frames": int(CONF.get("ai_max_frames", 300)),
                       "cpu_load_limit": int(CONF.get("cpu_load_limit", 80))}}


@app.post("/api/ai/models/download", dependencies=[Depends(authed)])
def ai_models_download():
    def job():
        r = aimod.download_models()
        media.notify("info" if r.get("ok") else "warning", "AI 模型下载", r.get("message", ""))
    cloudsvc.run_task("下载 AI 模型", job)
    return {"ok": True}


@app.get("/api/ai/videos", dependencies=[Depends(authed)])
def ai_videos(category: str = "", page: int = 1, page_size: int = 30):
    aimap = aimod.video_ai_map()
    items = media.list_saved()
    out = []
    for x in items:
        a = aimap.get(x["rel"])
        if category and category != "all":
            if category == "none":
                if a:
                    continue
            elif (a or {}).get("category") != category:
                continue
        out.append({**x, "ai": a})
    page_items, meta_info = _paginate(out, page, page_size)
    return {**meta_info, "items": page_items,
            "categories": {"EMPTY": "无人", "KNOWN": "已知人员", "UNKNOWN": "未知人员",
                           "MULTIPLE": "多人", "UNCERTAIN": "无法确定", "ERROR": "分析失败",
                           "QUEUED": "排队中"}}


@app.post("/api/ai/analyze", dependencies=[Depends(authed)])
def ai_analyze(payload: dict = Body(default={})):
    aimap = aimod.video_ai_map()
    if payload.get("rels"):
        rels = list(payload["rels"])                      # 指定录像（可 redo）
    elif payload.get("all"):
        rels = [x["rel"] for x in media.list_saved()]     # 全量重析（含已分析）
    else:
        rels = [x["rel"] for x in media.list_saved()       # 全部分析未分析的
                if x["rel"] not in aimap]
    for rel in rels:
        aimod.enqueue(rel)
    return {"ok": True, "queued": len(rels)}


@app.post("/api/ai/retry_failed", dependencies=[Depends(authed)])
def ai_retry_failed():
    """把所有「分析失败」的录像一次性重新入队（跳过已在队列中的）。"""
    aimap = aimod.video_ai_map()
    rels = [rel for rel, a in aimap.items() if a and a.get("category") == "ERROR"]
    for rel in rels:
        aimod.enqueue(rel)
    media.op_log("AI 重试失败", f"重新入队 {len(rels)} 个失败录像")
    return {"ok": True, "queued": len(rels)}


@app.get("/api/ai/persons", dependencies=[Depends(authed)])
def ai_persons(status: str = ""):
    return {"items": aimod.persons_list(status or None)}


@app.get("/api/ai/samples", dependencies=[Depends(authed)])
def ai_samples(person_id: int):
    return {"items": aimod.samples_of(person_id)}


@app.get("/api/ai/snapshot", dependencies=[Depends(authed)])
def ai_snapshot(sample_id: int, request: Request):
    auth.require_auth(request)
    b64 = aimod.snapshot_b64(sample_id)
    if not b64:
        raise HTTPException(404, "快照不存在")
    import base64 as _b64
    return Response(_b64.b64decode(b64), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.post("/api/ai/persons/update", dependencies=[Depends(authed)])
def ai_person_update(payload: dict = Body(...)):
    pid = int(payload.get("id") or 0)
    if not pid:
        raise HTTPException(400, "缺少人员 ID")
    r = aimod.update_person(pid, name=payload.get("name"), status=payload.get("status"),
                            note=payload.get("note"))
    if r.get("merged_into"):
        media.op_log("AI 人员自动合并", f"id={pid} -> {r['merged_into']}（同名「{r['name']}」）")
    else:
        media.op_log("AI 人员更新", f"id={pid} {payload.get('name', '')} {payload.get('status', '')}")
    return r


@app.post("/api/ai/persons/merge", dependencies=[Depends(authed)])
def ai_person_merge(payload: dict = Body(...)):
    src, dst = int(payload.get("src") or 0), int(payload.get("dst") or 0)
    if not src or not dst or src == dst:
        raise HTTPException(400, "合并参数错误")
    aimod.merge_person(src, dst)
    media.op_log("AI 人员合并", f"{src} -> {dst}")
    return {"ok": True}


@app.get("/api/ai/person-videos", dependencies=[Depends(authed)])
def ai_person_videos(person_id: int):
    return {"items": aimod.person_videos(person_id)}


@app.get("/api/ai/video-detail", dependencies=[Depends(authed)])
def ai_video_detail(rel: str):
    return aimod.video_persons_detail(rel)


@app.post("/api/ai/persons/merge-duplicates", dependencies=[Depends(authed)])
def ai_merge_duplicates():
    r = aimod.merge_same_names()
    media.op_log("AI 同名合并", f"合并 {len(r['merged'])} 人，跳过 {len(r['skipped'])} 人")
    return r


@app.post("/api/ai/samples/delete", dependencies=[Depends(authed)])
def ai_sample_delete(payload: dict = Body(...)):
    aimod.delete_sample(int(payload.get("id") or 0))
    return {"ok": True}


@app.get("/api/ai/reviews", dependencies=[Depends(authed)])
def ai_reviews(status: str = "pending"):
    return {"items": aimod.reviews_list(status or "pending"),
            "count": aimod.reviews_pending_count()}


@app.get("/api/ai/review-snapshot", dependencies=[Depends(authed)])
def ai_review_snapshot(id: int, request: Request):
    auth.require_auth(request)
    b64 = aimod.review_snapshot_b64(int(id))
    if not b64:
        raise HTTPException(404, "快照不存在")
    import base64 as _b64
    return Response(_b64.b64decode(b64), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.post("/api/ai/reviews/resolve", dependencies=[Depends(authed)])
def ai_review_resolve(payload: dict = Body(...)):
    rid = int(payload.get("id") or 0)
    if not rid:
        raise HTTPException(400, "缺少条目 ID")
    try:
        r = aimod.resolve_review(rid,
                                 action=payload.get("action") or "confirm",
                                 pid=payload.get("pid"),
                                 name=(payload.get("name") or "").strip() or None)
    except ValueError as e:
        raise HTTPException(400, str(e))
    media.op_log("AI 人脸确认", f"条目 {rid} -> {r.get('action')} "
                                 f"pid={r.get('pid') or ''}")
    return r


@app.post("/api/ai/unlink", dependencies=[Depends(authed)])
def ai_unlink(payload: dict = Body(...)):
    pid = int(payload.get("person_id") or 0)
    rel = (payload.get("video_rel") or "").strip()
    if not pid or not rel:
        raise HTTPException(400, "缺少人员或录像参数")
    ok = aimod.unlink_video_person(pid, rel)
    media.op_log("AI 取消关联", f"人员 {pid} × {rel} -> {'ok' if ok else '不存在'}")
    return {"ok": ok}


@app.post("/api/ai/config", dependencies=[Depends(authed)])
def ai_config(payload: dict = Body(...)):
    allowed = ("ai_match_threshold", "ai_recycle_empty", "ai_auto_analyze",
               "ai_backend", "ai_workers", "ai_cpu_threads", "cpu_load_limit",
               "ai_sample_fps", "ai_max_frames")
    u = {k: payload[k] for k in allowed if k in payload}
    if "ai_backend" in u and u["ai_backend"] not in ("auto", "cpu", "gpu", "openvino"):
        raise HTTPException(400, "ai_backend 仅支持 auto / cpu / gpu / openvino")
    if "ai_sample_fps" in u:
        try:
            u["ai_sample_fps"] = min(10.0, max(0.2, float(u["ai_sample_fps"])))
        except (TypeError, ValueError):
            u.pop("ai_sample_fps")
    if "ai_max_frames" in u:
        try:
            u["ai_max_frames"] = min(1000, max(10, int(u["ai_max_frames"])))
        except (TypeError, ValueError):
            u.pop("ai_max_frames")
    conf_update(**u)
    if any(k in u for k in ("ai_backend", "ai_workers", "ai_cpu_threads")):
        aimod.sync_workers()
    return {"ok": True, "engine": aimod.ai_engine_status()}


# ---------------- 存储管理 ----------------

@app.get("/api/storage", dependencies=[Depends(authed)])
def storage():
    return {"stats": media.storage_stats(), "logs": media.storage_logs(120),
            "config": {"retention_days": int(CONF.get("retention_days", 0)),
                       "space_warn_percent": int(CONF.get("space_warn_percent", 90)),
                       "keep_recycle_days": int(CONF.get("keep_recycle_days", 30))}}


@app.post("/api/storage/cleanup", dependencies=[Depends(authed)])
def storage_cleanup(payload: dict = Body(default={})):
    moved = media.cleanup_expired(payload.get("days"))
    return {"moved": moved}


@app.post("/api/storage/integrity", dependencies=[Depends(authed)])
def storage_integrity():
    return media.integrity_check()


@app.post("/api/storage/config", dependencies=[Depends(authed)])
def storage_config(payload: dict = Body(...)):
    rd = payload.get("retention_days")
    conf_update(retention_days=int(rd) if rd is not None else 0,
                space_warn_percent=int(payload.get("space_warn_percent") or 90),
                keep_recycle_days=int(payload.get("keep_recycle_days") or 30))
    media.op_log("修改存储策略", f"保留 {'永久' if int(rd or 0) <= 0 else str(rd) + ' 天'}")
    return {"ok": True}


# ---------------- 设备管理 ----------------

@app.get("/api/devices", dependencies=[Depends(authed)])
def devices(scan: bool = False):
    current = cloudsvc.device_status()
    lst = []
    error = ""
    if cloudsvc.is_logged_in():
        try:
            lst = [{"did": str(d.get("did")), "name": d.get("name") or "智能锁",
                    "model": d.get("model") or "", "online": bool(d.get("isOnline") or d.get("online")),
                    "firmware": cloudsvc._firmware(d)} for d in cloudsvc.list_devices(force=scan)]
        except Exception as e:
            error = str(e)[:160]
    return {"current": current, "devices": lst, "error": error,
            "logged_in": cloudsvc.is_logged_in()}


@app.post("/api/devices/pick", dependencies=[Depends(authed)])
def device_pick(payload: dict = Body(...)):
    conf_update(did=str(payload.get("did") or ""), model=str(payload.get("model") or ""))
    media.op_log("选择设备", f"{CONF.get('model')} {CONF.get('did')}")
    return {"ok": True, "device": cloudsvc.device_status()}


@app.post("/api/devices/test", dependencies=[Depends(authed)])
def device_test():
    if not cloudsvc.is_logged_in():
        return {"ok": False, "message": "小米账号未登录"}
    try:
        lst = cloudsvc.list_devices(force=True)
        return {"ok": True, "count": len(lst), "message": f"连接正常，账号下 {len(lst)} 台设备"}
    except Exception as e:
        return {"ok": False, "message": str(e)[:160]}


@app.get("/api/battery", dependencies=[Depends(authed)])
def battery_status():
    return {"battery": cloudsvc.battery_status(force=True),
            "enabled": bool(CONF.get("battery_warn_enabled", True)),
            "threshold": int(CONF.get("battery_warn_threshold", 20))}


@app.post("/api/battery/check", dependencies=[Depends(authed)])
def battery_check():
    return {"alerts": cloudsvc.check_battery_alert()}


# ---------------- GPU 核显状态 ----------------

def _gpu_sysfs():
    """读取 Intel 核显运行状态（sysfs）。
    占用率为近似估算：GPU 空闲自动降频、满载趋近最大频率，
    当前频率/最大频率可作「是否在干活」的活跃度指示；
    显存来自 mem_info_vram_*（内核较新时才有）。
    频率节点命名随内核/驱动（i915/xe）变化，递归扫描卡片目录适配。"""
    import glob as _glob

    def _rd(p):
        try:
            v = open(p).read().strip()
            return int(v) if v else 0
        except (OSError, ValueError):
            return 0

    for card in sorted(_glob.glob("/sys/class/drm/card[0-9]*")):
        freq = mx = 0
        vram_u = vram_t = 0
        dev = os.path.join(card, "device")
        # 递归找频率节点：i915 老内核 gt/gt0/cur_freq_mhz，
        # 新内核/xe 可能是 gt/gt0/freq0/... 或 device/tile0/gt0/freq/...
        for root, _dirs, files in os.walk(card):
            for fn in files:
                if "cur_freq" in fn or "act_freq" in fn:
                    v = _rd(os.path.join(root, fn))
                    if v > 0 and freq == 0:
                        freq = v
                elif "max_freq" in fn or "rp0_freq" in fn or "rp0" in fn:
                    v = _rd(os.path.join(root, fn))
                    if v > mx:
                        mx = v
            if mx > 0 and freq > 0:
                break
        if mx <= 0:
            continue  # 该卡片没有频率节点（如虚拟卡），试下一张
        vram_u = _rd(os.path.join(dev, "mem_info_vram_used"))
        vram_t = _rd(os.path.join(dev, "mem_info_vram_total"))
        try:
            dev_id = (open(os.path.join(dev, "device")).read() or "").strip()
        except OSError:
            dev_id = ""
        return {"available": True, "freq_mhz": freq, "max_mhz": mx,
                "load": min(100, round(freq / mx * 100)),
                "vram_used": vram_u, "vram_total": vram_t, "device_id": dev_id}
    return {"available": False,
            "reason": "sysfs 无 GPU 频率节点（若已映射 /dev/dri 仍不显示，"
                      "请在 compose 挂载 /sys/class/drm 只读）"}


@app.get("/api/gpu", dependencies=[Depends(authed)])
def gpu_status():
    return _gpu_sysfs()


# ---------------- 小米云 ----------------

@app.get("/api/cloud/status", dependencies=[Depends(authed)])
def cloud_status():
    return {"mi": cloudsvc.mi_status(), "login_state": cloudsvc.login_state(),
            "device": cloudsvc.device_status(), "tasks": cloudsvc.tasks_snapshot(),
            "daemon": bool(CONF.get("autodl")),
            "interval": int(CONF.get("poll_interval", 60))}


@app.get("/api/cloud/events", dependencies=[Depends(authed)])
def cloud_events(days: int = 7):
    try:
        return {"items": cloudsvc.cloud_events_view(days=days)}
    except Exception as e:
        raise HTTPException(400, str(e)[:200])


@app.get("/api/cloud/captcha-image")
def cloud_captcha_image(request: Request):
    auth.require_auth(request)
    data = cloudsvc.captcha_bytes()
    if not data:
        raise HTTPException(404, "没有验证码")
    return Response(data, media_type="image/png")


@app.post("/api/cloud/login", dependencies=[Depends(authed)])
def cloud_login(payload: dict = Body(...)):
    return cloudsvc.login(payload.get("username", ""), payload.get("password", ""))


@app.post("/api/cloud/captcha", dependencies=[Depends(authed)])
def cloud_captcha(payload: dict = Body(...)):
    return cloudsvc.login_captcha(payload.get("code", ""))


@app.post("/api/cloud/verify-send", dependencies=[Depends(authed)])
def cloud_verify_send(payload: dict = Body(default={})):
    return cloudsvc.verify_send(payload.get("icode"))


@app.post("/api/cloud/verify-submit", dependencies=[Depends(authed)])
def cloud_verify_submit(payload: dict = Body(...)):
    return cloudsvc.verify_submit(payload.get("code", ""))


@app.post("/api/cloud/import", dependencies=[Depends(authed)])
def cloud_import(payload: dict = Body(...)):
    try:
        cloudsvc.import_auth(payload.get("auth", ""))
        return {"ok": True, "message": "已导入登录态"}
    except Exception as e:
        raise HTTPException(400, str(e)[:200])


@app.post("/api/cloud/logout", dependencies=[Depends(authed)])
def cloud_logout():
    cloudsvc.logout()
    return {"ok": True}


@app.post("/api/cloud/download", dependencies=[Depends(authed)])
def cloud_download(payload: dict = Body(...)):
    ev = {"fileId": payload.get("file_id"), "createTime": int(payload.get("create_ts") or 0)}
    cloudsvc.run_task(f"下载 {str(ev['fileId'])[:12]}…", lambda: cloudsvc.download_one(ev))
    return {"ok": True}


@app.post("/api/cloud/backfill", dependencies=[Depends(authed)])
def cloud_backfill(payload: dict = Body(...)):
    days = int(payload.get("days") or CONF.get("backfill_days", 7))
    conf_update(backfill_days=days)

    def job():
        events = cloudsvc.list_events(days=days, limit=500)
        cloudsvc.elog(f"回溯 {days} 天: 共 {len(events)} 条")
        for e in events:
            try:
                cloudsvc.download_one(e)
            except Exception as ex:
                cloudsvc.elog(f"回溯失败 {str(e.get('fileId'))[:12]}: {ex}")
    cloudsvc.run_task(f"回溯下载 {days} 天", job)
    return {"ok": True, "days": days}


@app.post("/api/cloud/daemon", dependencies=[Depends(authed)])
def cloud_daemon(payload: dict = Body(...)):
    act = payload.get("act")
    conf_update(autodl=(act == "on"),
                poll_interval=int(payload.get("interval") or CONF.get("poll_interval", 60)))
    cloudsvc.ensure_daemon()
    media.op_log("自动保存守护", "启动" if CONF["autodl"] else "停止")
    return {"ok": True, "daemon": CONF["autodl"]}


@app.post("/api/cloud/meta-enrich", dependencies=[Depends(authed)])
def cloud_meta_enrich():
    def job():
        media.meta_backfill()
        n = cloudsvc.meta_enrich(30)
        cloudsvc.elog(f"元数据补全完成，新增 fileId {n} 条")
    cloudsvc.run_task("补全视频元数据", job)
    return {"ok": True}


# ---------------- 通知 / 回收站 / 日志 / 设置 ----------------

@app.get("/api/notifications", dependencies=[Depends(authed)])
def notifications():
    items, unread = media.notifications_list()
    return {"items": items, "unread": unread}


@app.post("/api/notifications/read", dependencies=[Depends(authed)])
def notifications_read(payload: dict = Body(default={})):
    media.notifications_mark(payload.get("ids"), bool(payload.get("all")))
    return {"ok": True}


@app.post("/api/notifications/clear", dependencies=[Depends(authed)])
def notifications_clear():
    media.notifications_clear()
    return {"ok": True}


@app.get("/api/recycle", dependencies=[Depends(authed)])
def recycle():
    media.purge_recycle()
    return {"items": media.recycle_list(), "keep_days": int(CONF.get("keep_recycle_days", 30))}


@app.get("/api/recycle/file", dependencies=[Depends(authed)])
def recycle_file(id: str = Query(...)):
    """回收站条目预览（直接流式返回原文件，浏览器 video 标签可拖动播放）。"""
    try:
        p = media.recycle_file_path(id)
    except Exception as e:
        raise HTTPException(404, str(e))
    ext = os.path.splitext(p)[1].lower()
    ctype = {".mp4": "video/mp4", ".ts": "video/mp2t", ".mov": "video/quicktime"}.get(
        ext, "application/octet-stream")
    return FileResponse(p, media_type=ctype, filename=os.path.basename(p))


@app.post("/api/recycle/restore", dependencies=[Depends(authed)])
def recycle_restore(payload: dict = Body(...)):
    try:
        media.restore_from_recycle(payload.get("id", ""))
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/recycle/delete", dependencies=[Depends(authed)])
def recycle_delete(payload: dict = Body(...)):
    try:
        media.permanent_delete(payload.get("id", ""))
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/progress", dependencies=[Depends(authed)])
def progress_all():
    """转码与 AI 识别两条管线的进度：排队中 / 进行中 / 已完成，以及设备与负载状态。"""
    return {"transcode": prog.snapshot("transcode")["transcode"],
            "ai": prog.snapshot("ai")["ai"],
            "engine": {"transcode": media.engine_status(), "ai": aimod.ai_engine_status()},
            "gpu": res.report(),
            "devices": res.gpu_devices(),
            "paused": {"transcode": prog.is_paused("transcode"), "ai": prog.is_paused("ai")},
            "config": {k: CONF.get(k) for k in (
                "transcode_mode", "transcode_workers", "transcode_cpu_threads",
                "ai_backend", "ai_workers", "ai_cpu_threads", "cpu_load_limit")}}


@app.post("/api/progress/control", dependencies=[Depends(authed)])
def progress_control(payload: dict = Body(...)):
    """暂停 / 继续 / 取消排队或单个任务（断点继续由重启或 resume 恢复）。"""
    kind = payload.get("kind")
    action = payload.get("action")
    if kind not in ("transcode", "ai"):
        raise HTTPException(400, "kind 必须为 transcode 或 ai")
    if action == "pause":
        prog.set_paused(kind, True)
    elif action == "resume":
        prog.set_paused(kind, False)
    elif action == "cancel_queued":
        rels = prog.cancel_queued(kind)
        return {"ok": True, "cancelled": len(rels)}
    elif action == "cancel_one":
        rel = str(payload.get("rel") or "").replace("\\", "/")
        if not rel:
            raise HTTPException(400, "缺少 rel")
        prog.cancel(rel)
    else:
        raise HTTPException(400, "action 仅支持 pause / resume / cancel_queued / cancel_one")
    return {"ok": True}


@app.post("/api/progress/clear", dependencies=[Depends(authed)])
def progress_clear(payload: dict = Body(default={})):
    prog.clear_completed(payload.get("kind"))
    return {"ok": True}


@app.get("/api/gpu/diagnostics", dependencies=[Depends(authed)])
def gpu_diagnostics(refresh: int = 0):
    """GPU 设备、驱动、编码器与 AI 推理后端的完整诊断与异常原因。"""
    if refresh:
        media.pick_encoder(refresh=True)
        aimod._active_backend(refresh=True)
        res.diagnose_devices()
    return {**res.report(),
            "engine": {"transcode": media.engine_status(), "ai": aimod.ai_engine_status()}}


@app.post("/api/gpu/alerts/clear", dependencies=[Depends(authed)])
def gpu_alerts_clear(payload: dict = Body(default={})):
    res.clear_issues(payload.get("source"))
    return {"ok": True}


@app.get("/api/logs", dependencies=[Depends(authed)])
def logs():
    return {"log": cloudsvc.logs(200), "tasks": cloudsvc.tasks_snapshot(),
            "op_log": media.runtime_load("op_log", [])[:120]}


@app.get("/api/settings", dependencies=[Depends(authed)])
def settings_get():
    safe = {k: v for k, v in CONF.items() if k not in ("web_password", "mi_client_id")}
    return {"config": safe, "mi": cloudsvc.mi_status(), "login_state": cloudsvc.login_state(),
            "version": APP_VERSION, "encoder": media.pick_encoder(),
            "engine": {"transcode": media.engine_status(), "ai": aimod.ai_engine_status()},
            "gpu": res.report(), "transcode": media.transcode_stats()}


@app.post("/api/settings", dependencies=[Depends(authed)])
def settings_set(payload: dict = Body(...)):
    allowed = ("system_name", "did", "model", "save_dir", "nas_label",
               "backfill_days", "notify_web", "notify_desktop", "notify_webhook",
               "battery_warn_enabled", "battery_warn_threshold", "auto_transcode",
               "transcode_mode", "transcode_workers", "transcode_cpu_threads",
               "ai_backend", "ai_workers", "ai_cpu_threads", "cpu_load_limit")
    update = {k: payload[k] for k in allowed if k in payload}
    if "transcode_mode" in update and update["transcode_mode"] not in ("auto", "gpu", "cpu", "software"):
        raise HTTPException(400, "transcode_mode 仅支持 auto / gpu / cpu")
    if "ai_backend" in update and update["ai_backend"] not in ("auto", "cpu", "gpu", "openvino"):
        raise HTTPException(400, "ai_backend 仅支持 auto / cpu / gpu / openvino")
    if "save_dir" in update and update["save_dir"]:
        os.makedirs(update["save_dir"], exist_ok=True)
    conf_update(**update)
    if any(k in update for k in ("transcode_mode", "transcode_workers", "transcode_cpu_threads")):
        media.sync_workers()
        media.pick_encoder(refresh=("transcode_mode" in update))
    if any(k in update for k in ("ai_backend", "ai_workers", "ai_cpu_threads")):
        aimod.sync_workers()
        if "ai_backend" in update:
            aimod._active_backend(refresh=True)
    media.op_log("修改系统设置", str({k: update[k] for k in update if k != "notify_webhook"}))
    return {"ok": True, "config": {k: v for k, v in CONF.items() if k not in ("web_password", "mi_client_id")},
            "gpu": res.report()}


# ---------------- 前端静态文件 ----------------

@app.middleware("http")
async def static_revalidate(request, call_next):
    """前端 JS/CSS 每次都回源校验，避免版本更新后浏览器仍用旧缓存。"""
    resp = await call_next(request)
    p = request.url.path
    if p.startswith("/static/") and (p.endswith(".js") or p.endswith(".css")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/", response_class=HTMLResponse)
def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"),
                        headers={"Cache-Control": "no-store"})


@app.exception_handler(HTTPException)
def http_exc_handler(request: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
