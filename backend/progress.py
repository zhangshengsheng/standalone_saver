"""转码 / AI 识别统一进度管理：排队中、进行中、已完成、失败记录与实时进度。"""
import os
import threading
import time

from .config import CONF, runtime_load, runtime_save

KINDS = ("transcode", "ai")
DONE_STATUSES = ("done", "skipped", "degraded", "failed")
MAX_COMPLETED = 100
LOCK = threading.RLock()
_RECORDS = {k: {} for k in KINDS}
_CONTROL = {"ai_paused": False, "transcode_paused": False, "cancel": set()}
_LAST_SAVE = 0.0
_RESTORED = False


def set_paused(kind, paused):
    with LOCK:
        _CONTROL[kind + "_paused"] = bool(paused)


def is_paused(kind):
    with LOCK:
        return bool(_CONTROL.get(kind + "_paused"))


def cancel(rel):
    """标记取消（排队中直接移除，进行中由任务循环检查后中止）。"""
    rel = str(rel).replace("\\", "/")
    with LOCK:
        _CONTROL["cancel"].add(rel)
        for kind in KINDS:
            rec = _RECORDS[kind].get(rel)
            if rec and rec.get("status") == "queued":
                rec["status"] = "failed"
                rec["stage"] = "已取消"
                rec["detail"] = "用户取消"
                rec["finished_at"] = int(time.time())
        _save(force=False)


def is_cancelled(rel):
    with LOCK:
        return str(rel).replace("\\", "/") in _CONTROL["cancel"]


def clear_cancel(rel):
    with LOCK:
        _CONTROL["cancel"].discard(str(rel).replace("\\", "/"))


def cancel_queued(kind):
    """取消该管线全部排队任务，返回被取消的 rel 列表。"""
    with LOCK:
        rels = [r for r, v in _RECORDS[kind].items() if v.get("status") == "queued"]
        for rel in rels:
            _CONTROL["cancel"].add(rel)
            rec = _RECORDS[kind][rel]
            rec.update(status="failed", stage="已取消", detail="用户取消队列",
                       finished_at=int(time.time()))
        if rels:
            _save()
        return rels


def pending_rels(kind):
    """返回重启后需要恢复的排队/进行中任务（断点恢复）。"""
    _restore()
    with LOCK:
        return [r for r, v in _RECORDS[kind].items() if v.get("status") in ("queued", "running")]


def _restore():
    """仅恢复历史完成记录；重启后旧排队/进行中状态由各模块重新调度。"""
    global _RESTORED
    if _RESTORED:
        return
    _RESTORED = True
    try:
        data = runtime_load("progress", {})
        for kind in KINDS:
            for rec in data.get(kind) or []:
                if not isinstance(rec, dict) or not rec.get("rel"):
                    continue
                if rec.get("status") not in DONE_STATUSES:
                    continue
                _RECORDS[kind][rec["rel"]] = rec
    except Exception:
        pass


def _save(force=True):
    global _LAST_SAVE
    now = time.time()
    if not force and now - _LAST_SAVE < 0.8:
        return
    _LAST_SAVE = now
    try:
        payload = {}
        for kind in KINDS:
            done = [r for r in _RECORDS[kind].values() if r.get("status") in DONE_STATUSES]
            done.sort(key=lambda r: r.get("finished_at") or 0, reverse=True)
            payload[kind] = done[:MAX_COMPLETED]
        runtime_save("progress", payload)
    except Exception:
        pass


def _blank(kind, rel):
    return {
        "kind": kind,
        "rel": rel,
        "name": os.path.basename(rel),
        "status": "queued",
        "progress": 0,
        "stage": "排队等待",
        "engine": "",
        "device": "",
        "queued_at": int(time.time()),
        "started_at": 0,
        "finished_at": 0,
        "elapsed": 0,
        "detail": "",
    }


def register(kind, rel, engine="", device=""):
    """登记一条排队任务（已在队列中的不重复计时）。"""
    _restore()
    rel = str(rel).replace("\\", "/")
    with LOCK:
        rec = _RECORDS[kind].get(rel)
        if rec and rec.get("status") in ("queued", "running"):
            if engine:
                rec["engine"] = engine
            if device:
                rec["device"] = device
            return rec
        rec = _blank(kind, rel)
        rec["engine"] = engine
        rec["device"] = device
        _RECORDS[kind][rel] = rec
        _save()
        return dict(rec)


def start(kind, rel, engine=None, device=None, stage="准备中"):
    """标记任务开始执行。"""
    _restore()
    rel = str(rel).replace("\\", "/")
    with LOCK:
        rec = _RECORDS[kind].get(rel) or _blank(kind, rel)
        _RECORDS[kind][rel] = rec
        rec["status"] = "running"
        rec["progress"] = 1
        rec["stage"] = stage
        rec["started_at"] = int(time.time())
        rec["finished_at"] = 0
        rec["elapsed"] = 0
        rec["detail"] = ""
        if engine:
            rec["engine"] = engine
        if device:
            rec["device"] = device
        _save()
        return dict(rec)


def update(kind, rel, progress=None, stage=None, engine=None, device=None):
    """更新进度百分比与阶段描述（写盘做节流）。"""
    _restore()
    rel = str(rel).replace("\\", "/")
    with LOCK:
        rec = _RECORDS[kind].get(rel)
        if not rec or rec.get("status") != "running":
            return
        changed = False
        if progress is not None:
            p = max(0, min(99, int(progress)))
            if p != rec["progress"]:
                rec["progress"] = p
                changed = True
        if stage and stage != rec["stage"]:
            rec["stage"] = stage
            changed = True
        if engine and engine != rec["engine"]:
            rec["engine"] = engine
            changed = True
        if device and device != rec["device"]:
            rec["device"] = device
            changed = True
        if changed:
            _save(force=False)


def finish(kind, rel, status="done", detail="", engine=None, device=None):
    """任务结束：done / skipped / degraded / failed。"""
    _restore()
    rel = str(rel).replace("\\", "/")
    with LOCK:
        rec = _RECORDS[kind].get(rel) or _blank(kind, rel)
        _RECORDS[kind][rel] = rec
        now = int(time.time())
        rec["status"] = status
        rec["stage"] = {"done": "已完成", "skipped": "已跳过",
                        "degraded": "降级完成", "failed": "失败"}.get(status, status)
        rec["progress"] = 100 if status in ("done", "skipped", "degraded") else rec.get("progress", 0)
        rec["finished_at"] = now
        rec["elapsed"] = max(0, now - (rec.get("started_at") or now))
        rec["detail"] = str(detail)[:220]
        if engine:
            rec["engine"] = engine
        if device:
            rec["device"] = device
        _save()
        return dict(rec)


def drop(kind, rel):
    """录像被删除时移除其进度记录。"""
    _restore()
    rel = str(rel).replace("\\", "/")
    with LOCK:
        if _RECORDS[kind].pop(rel, None) is not None:
            _save(force=False)


def clear_completed(kind=None):
    """清理已完成记录，保留排队/进行中。"""
    _restore()
    with LOCK:
        for k in (kind,) if kind else KINDS:
            for rel in [r for r, v in _RECORDS[k].items() if v.get("status") in DONE_STATUSES]:
                _RECORDS[k].pop(rel, None)
        _save()


def snapshot(kind=None, limit=40):
    """按管线返回进行中 / 排队中 / 已完成明细与统计、预计剩余时间。"""
    _restore()
    out = {}
    for k in (kind,) if kind else KINDS:
        with LOCK:
            records = list(_RECORDS[k].values())
        running = sorted((r for r in records if r["status"] == "running"),
                         key=lambda r: r.get("started_at") or 0)
        queued = sorted((r for r in records if r["status"] == "queued"),
                        key=lambda r: r.get("queued_at") or 0)
        completed = sorted((r for r in records if r["status"] in DONE_STATUSES),
                           key=lambda r: r.get("finished_at") or 0, reverse=True)
        counts = {
            "running": len(running), "queued": len(queued),
            "done": sum(1 for r in completed if r["status"] in ("done", "skipped", "degraded")),
            "failed": sum(1 for r in completed if r["status"] == "failed"),
            "completed": len(completed),
        }
        # 用最近 10 条成功耗时估算剩余时间
        samples = [r["elapsed"] for r in completed
                   if r["status"] in ("done", "degraded") and r.get("elapsed")]
        avg = (sum(samples[:10]) / len(samples[:10])) if samples else 0
        workers = max(1, int(CONF.get("transcode_workers" if k == "transcode"
                                      else "ai_workers", 1)))
        eta = int(avg * (len(running) + len(queued)) / workers) if avg else 0
        out[k] = {
            "running": running,
            "queued": queued[:limit],
            "completed": completed[:limit],
            "counts": counts,
            "eta_seconds": eta,
            "avg_seconds": round(avg, 1),
            "workers": workers,
        }
    return out
