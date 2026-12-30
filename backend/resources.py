"""低功耗 NAS 资源治理：CPU 动态限载、GPU 设备诊断、异常告警与主动让出。"""
import glob
import logging
import os
import subprocess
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
    """1 分钟负载相对可用核数的百分比。

    loadavg 读到的是宿主机全局值（容器共享 /proc/loadavg），
    分母必须同为宿主核数——用 cgroup 容器配额做分母会把
    其它容器/宿主自身负载算进本容器，导致限载永久触发、
    AI 任务无限排队。"""
    try:
        return round(os.getloadavg()[0] / max(0.5, float(os.cpu_count() or 1)) * 100, 1)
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
    """负载超限时暂停新任务派发，等负载回落。

    最多等 max_wait 秒：超时后放行任务（低优先级 yield_cpu
    本身就在控制占用），避免宿主持续高负载把队列永久饿死。"""
    if not throttled():
        return not should_stop()
    waited = 0.0
    while throttled() and not should_stop() and waited < max_wait:
        time.sleep(1.5)
        waited += 1.5
    return not should_stop()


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


def _dri_pci_ids():
    """读取 renderD128 对应的 PCI vendor/device ID（Intel 应为 0x8086）。"""
    out = {}
    try:
        node = sorted(glob.glob("/dev/dri/renderD*"))[0]
        base = f"/sys/class/drm/{os.path.basename(node)}/device"
        for key in ("vendor", "device"):
            try:
                with open(os.path.join(base, key), encoding="utf-8") as f:
                    out[key] = f.read().strip()
            except OSError:
                out[key] = ""
    except (IndexError, OSError):
        pass
    return out


def gpu_devices():
    """检查 Intel /dev/dri、PCI ID、VAAPI 驱动与 OpenCL 设备（仅面向 Intel 核显）。"""
    dri = sorted(glob.glob("/dev/dri/renderD*"))
    pci = _dri_pci_ids()
    return {
        "dri_nodes": [os.path.basename(x) for x in dri],
        "has_render_node": bool(dri),
        "pci_vendor": pci.get("vendor", ""),
        "pci_device": pci.get("device", ""),
        "is_intel_gpu": pci.get("vendor", "").lower() == "0x8086",
        "vaapi_driver": sorted(glob.glob("/usr/lib/*/dri/iHD_drv_video.so"))[0]
                        if glob.glob("/usr/lib/*/dri/iHD_drv_video.so") else "",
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
    """设备层巡检：/dev/dri、PCI ID、VAAPI 驱动与 OpenCL，缺项给出明确原因与建议。"""
    d = gpu_devices()
    if d["has_render_node"]:
        check("device", "Intel /dev/dri", "ok", ", ".join(d["dri_nodes"]),
              "Linux 容器需映射 /dev/dri:/dev/dri 才能使用 VAAPI / QSV / OpenCL")
        if d["is_intel_gpu"]:
            check("device", "GPU PCI ID", "ok",
                  f"{d['pci_vendor']}:{d['pci_device']}（Intel）")
        elif d["pci_vendor"]:
            check("device", "GPU PCI ID", "warn",
                  f"{d['pci_vendor']}:{d['pci_device']}（非 Intel，硬件加速可能不可用）")
        else:
            check("device", "GPU PCI ID", "warn", "无法读取 PCI ID",
                  "容器内 sysfs 不可读；不影响已实测通过的编码器")
        if d["vaapi_driver"]:
            check("device", "Intel VAAPI 驱动（iHD）", "ok", d["vaapi_driver"],
                  "最终以 ffmpeg 实测编码为准，驱动文件存在不代表编码可用")
        else:
            check("device", "Intel VAAPI 驱动（iHD）", "warn", "未找到 iHD_drv_video.so",
                  "镜像需内置 intel-media-va-driver（当前镜像已固化，若缺失请重建镜像）")
        if _have_vainfo():
            check("device", "vainfo", "ok", "已安装，可在容器内运行 /opt/gpu/check-gpu.sh 查看详情")
        else:
            check("device", "vainfo", "warn", "vainfo 未安装",
                  "仅影响诊断能力，不影响已实测通过的编码器")
    else:
        check("device", "Intel /dev/dri", "warn", "未找到 /dev/dri/renderD*",
              "如需 Intel 核显加速，请在 docker-compose.yml 取消 - /dev/dri:/dev/dri 注释并重启容器")
    if d["opencl_available"]:
        check("device", "OpenCV OpenCL", "ok", d["opencl_device"] or "已启用")
    else:
        check("device", "OpenCV OpenCL", "warn", "OpenCV 未检测到可用 OpenCL 设备",
              "Intel OpenCL GPU Runtime 需单独安装验证，与 VAAPI 是两条独立链路；AI 推理将使用 CPU")
    return d


def _have_vainfo():
    try:
        return subprocess.run(["vainfo", "--help"], capture_output=True,
                              timeout=5).returncode in (0, 1)
    except Exception:
        return False
