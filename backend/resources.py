"""低功耗 NAS 资源治理：CPU 动态限载、GPU 设备诊断、异常告警与主动让出。"""
import glob
import logging
import os
import threading
import time

from .config import CONF, runtime_load, runtime_save

LOG = logging.getLogger("wb.gpu")
LOCK = threading.RLock()
_LAST_ALERT = {}      # code -> 上次提醒时间戳（避免重复刷屏）
_ISSUES_FILE = "gpu_issues"

# 单点检测结果：{source, name, status, detail, hint, ts}
_CHECKS = []


def cpu_capacity():
    """当前进程可用的 CPU 核数（优先读取 cgroup 配额）。"""
    n = float(os.cpu_count() or 1)
    for p in ("/sys/fs/cgroup/cpu.max", "/sys/fs/cgroup/cpu/cpu.cfs_quota_us"):
        try:
            with open(p, encoding="utf-8") as f:
                parts = f.read().strip().split()
            if p.endswith("cpu.max"):
                quota, period = int(parts[0]), int(parts[1])
                if quota > 0:
                    return max(0.5, min(n, quota / float(period)))
            else:
                quota = int(parts[0])
                if quota > 0:
                    return max(0.5, min(n, quota / 100000.0))
        except (OSError, ValueError, IndexError):
            pass
    return n


def cpu_load_pct():
    """1 分钟负载相对可用核数的百分比。"""
    try:
        return round(os.getloadavg()[0] / max(0.5, cpu_capacity()) * 100, 1)
    except Exception:
        return 0.0


def cpu_limit():
    """CPU 负载上限（0 表示不限载）。"""
    try:
        return max(0, min(100, int(CONF.get("cpu_load_limit") or 0)))
    except (TypeError, ValueError):
        return 0


def throttled():
    lim = cpu_limit()
    return bool(lim and cpu_load_pct() > lim)


def wait_capacity(should_stop=lambda: False, max_wait=30.0):
    """负载超限时暂停新任务派发，等负载回落；返回 False 表示需要停止。"""
    if not throttled():
        return not should_stop()
    waited = 0.0
    while throttled() and not should_stop() and waited < max_wait:
        time.sleep(1.5)
        waited += 1.5
    return not should_stop() and not throttled()


def yield_cpu(seconds=0.01):
    """长时间推理循环中主动让出 CPU，避免占满影响 NAS 文件共享与其它容器。"""
    time.sleep(seconds)


def _opencl_name():
    try:
        import cv2
        fn = getattr(getattr(cv2, "ocl", None), "getDeviceName", None)
        return fn() if fn else ""
    except Exception:
        return ""


def _have_opencl():
    try:
        import cv2
        return bool(cv2.ocl.haveOpenCL())
    except Exception:
        return False


def gpu_devices():
    """检查 Intel /dev/dri、NVIDIA 设备与 OpenCL 名称（GPU 初始化诊断）。"""
    dri = sorted(glob.glob("/dev/dri/renderD*"))
    return {
        "dri_nodes": [os.path.basename(x) for x in dri],
        "has_render_node": bool(dri),
        "nvidia": bool(glob.glob("/dev/nvidia*")),
        "nvidia_driver": os.path.isfile("/proc/driver/nvidia/version"),
        "opencl_device": _opencl_name(),
        "opencl_available": _have_opencl(),
        "cpu_capacity": round(cpu_capacity(), 1),
        "cpu_load_pct": cpu_load_pct(),
        "cpu_load_limit": cpu_limit(),
    }


# ---------------- GPU 诊断与异常告警 ----------------

def check(source, name, status, detail="", hint=""):
    """记录一次检测项（ok / warn / error），供诊断页输出完整过程。"""
    with LOCK:
        _CHECKS.insert(0, {"source": source, "name": name, "status": status,
                           "detail": str(detail)[:400], "hint": str(hint)[:300],
                           "ts": int(time.time())})
        del _CHECKS[60:]


def issues(source=None, active_only=True):
    """读取 GPU 异常记录（持久化，重启后仍可见）。"""
    items = runtime_load(_ISSUES_FILE, [])
    if active_only:
        items = [x for x in items if not x.get("resolved")]
    if source:
        items = [x for x in items if x.get("source") == source]
    return items


def _log_issue(level, title, message):
    """把 GPU 问题明确输出到日志（容器 stdout / docker logs 可直接看到）。"""
    line = f"[GPU-{level.upper()}] {title}: {message}"
    try:
        getattr(LOG, "warning" if level != "error" else "error")(line)
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def record_issue(source, code, title, reason, detail="", hint="", level="warning",
                 notify_user=True, cooldown=600):
    """登记 GPU 调用异常：去重持久化 + 站内通知 + 日志输出。

    同一个 code 在 cooldown 秒内不重复推送，但会更新详情与发生次数；
    恢复后调用 resolve_issue 清除。
    """
    now = int(time.time())
    message = "；".join(x for x in (reason, detail, hint) if x)[:600]
    with LOCK:
        items = runtime_load(_ISSUES_FILE, [])
        old = next((x for x in items if x.get("code") == code and not x.get("resolved")), None)
        if old:
            old["count"] = int(old.get("count") or 1) + 1
            old["reason"] = reason
            old["detail"] = detail
            old["hint"] = hint
            old["level"] = level
            old["ts"] = now
            old["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
            should_notify = notify_user and (now - int(_LAST_ALERT.get(code) or 0) > cooldown)
        else:
            items.insert(0, {
                "id": code, "code": code, "source": source, "title": title,
                "reason": reason, "detail": detail, "hint": hint,
                "level": level, "count": 1, "ts": now,
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                "resolved": False,
            })
            should_notify = notify_user
        runtime_save(_ISSUES_FILE, items[:80])
        if should_notify:
            _LAST_ALERT[code] = now
    if should_notify or old is None:
        _log_issue(level, title, message)
    if should_notify:
        try:
            from . import media
            media.notify(level, title, message, kind="gpu", force=True)
        except Exception:
            pass
    return should_notify


def resolve_issue(code):
    """GPU 恢复后清除对应告警。"""
    with LOCK:
        items = runtime_load(_ISSUES_FILE, [])
        changed = False
        for x in items:
            if x.get("code") == code and not x.get("resolved"):
                x["resolved"] = True
                x["resolved_at"] = int(time.time())
                changed = True
        if changed:
            runtime_save(_ISSUES_FILE, items[:80])
        _LAST_ALERT.pop(code, None)
    return changed


def clear_issues(source=None):
    """清理异常记录（手动清除告警）。"""
    with LOCK:
        items = runtime_load(_ISSUES_FILE, [])
        kept = [x for x in items if source and x.get("source") != source]
        runtime_save(_ISSUES_FILE, kept)
        for k in list(_LAST_ALERT):
            _LAST_ALERT.pop(k, None)


def report():
    """完整的 GPU 状态报告：设备、检测过程、当前异常与建议。"""
    devs = gpu_devices()
    with LOCK:
        checks = list(_CHECKS[:40])
    active = issues()
    return {
        "devices": devs,
        "checks": checks,
        "issues": active,
        "ok": not active,
        "checked_at": int(time.time()),
    }


def diagnose_devices():
    """设备层巡检：/dev/dri、NVIDIA、OpenCL，缺设备时给出明确原因与处理建议。"""
    d = gpu_devices()
    if d["has_render_node"]:
        check("device", "Intel /dev/dri", "ok", ", ".join(d["dri_nodes"]),
              "Linux 容器需映射 /dev/dri:/dev/dri 才能使用 QSV / OpenCL")
    else:
        check("device", "Intel /dev/dri", "warn", "未找到 /dev/dri/renderD*",
              "如需 Intel 核显加速，请在 docker-compose.yml 取消 - /dev/dri:/dev/dri 注释并重启容器")
    if d["nvidia"]:
        check("device", "NVIDIA 设备", "ok",
              "驱动已加载" if d["nvidia_driver"] else "设备节点存在，但未找到 /proc/driver/nvidia/version",
              "容器内使用 NVENC 需 nvidia-container-toolkit 并配置 devices: nvidia")
    else:
        check("device", "NVIDIA 设备", "warn", "未找到 /dev/nvidia*",
              "如需 NVENC，请安装 nvidia-container-toolkit 并启用容器 GPU")
    if d["opencl_available"]:
        check("device", "OpenCV OpenCL", "ok", d["opencl_device"] or "已启用")
    else:
        check("device", "OpenCV OpenCL", "warn", "OpenCV 未检测到可用 OpenCL 设备",
              "缺少 /dev/dri 或驱动；AI 推理将使用 CPU")
    return d
