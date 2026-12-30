"""低功耗 NAS 资源治理：CPU 动态限载、GPU 设备诊断与主动让出。"""
import glob
import os
import time

from .config import CONF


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


def gpu_devices():
    """检查 Intel /dev/dri、NVIDIA 设备与 OpenCL 名称（GPU 初始化诊断）。"""
    dri = sorted(glob.glob("/dev/dri/renderD*"))
    return {
        "dri_nodes": [os.path.basename(x) for x in dri],
        "has_render_node": bool(dri),
        "nvidia": bool(glob.glob("/dev/nvidia*")),
        "opencl_device": _opencl_name(),
        "cpu_capacity": round(cpu_capacity(), 1),
        "cpu_load_pct": cpu_load_pct(),
        "cpu_load_limit": cpu_limit(),
    }
