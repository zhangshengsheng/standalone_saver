"""全局配置与持久化（读取 web_config.json，敏感字段只在服务端使用）。"""
import json
import os
import threading

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("WB_DATA_DIR") or APP_DIR
BASE_DIR = DATA_DIR
CONF_FILE = os.path.join(DATA_DIR, "web_config.json")
AUTH_FILE = os.path.join(DATA_DIR, "mi_cloud_auth.json")
DAEMON_STATE_FILE = os.path.join(DATA_DIR, "daemon_state.json")

# 运行期生成的私有数据文件（不要提交到仓库）
RUNTIME_FILES = {
    "notifications": os.path.join(DATA_DIR, "notifications.json"),
    "storage_log": os.path.join(DATA_DIR, "storage_log.json"),
    "shares": os.path.join(DATA_DIR, "shares.json"),
    "op_log": os.path.join(DATA_DIR, "op_log.json"),
    "progress": os.path.join(DATA_DIR, "progress.json"),
    "gpu_issues": os.path.join(DATA_DIR, "gpu_issues.json"),
}

DEFAULT_CONF = {
    "did": "",
    "model": "",
    "save_dir": os.path.join(DATA_DIR, "lock_videos_web"),
    "poll_interval": 60,
    "autodl": False,
    "backfill_days": 3,
    "web_password": "",
    "mi_client_id": "",
    # 展示与运维
    "system_name": "智能锁视频监控中心",
    "nas_label": "飞牛 NAS",
    # 存储策略
    "retention_days": 0,  # 0 表示永久保存，不自动清理
    "keep_recycle_days": 30,
    "space_warn_percent": 90,
    # 通知
    "notify_web": True,
    "notify_desktop": False,
    "notify_webhook": "",
    # 低电量提醒
    "battery_warn_enabled": True,
    "battery_warn_threshold": 20,
    # 媒体转码：新录像保存后自动转为浏览器可直接播放的 H.264 MP4
    "auto_transcode": True,
    "transcode_mode": "auto",        # auto=优先 GPU；gpu=仅硬件编码；cpu/software=仅 libx264
    "transcode_workers": 2,          # 并行转码任务数
    "transcode_cpu_threads": 2,      # 单个 ffmpeg 任务的 CPU 线程数
    # AI 识别
    "ai_match_threshold": 0.363,
    "ai_recycle_empty": False,
    "ai_auto_analyze": False,
    "ai_backend": "auto",            # auto=OpenVINO GPU→OpenCL→CPU 自动探测；cpu/gpu/openvino=指定后端
    "ai_workers": 2,                 # 并行 AI 分析线程数
    "ai_cpu_threads": 2,             # OpenCV 推理线程数
    "cpu_load_limit": 80,            # 系统负载超过此百分比(%)时暂停派发新任务；0=不限载
}

LOCK = threading.RLock()


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


CONF = {**DEFAULT_CONF, **_read_json(CONF_FILE, {})}


def conf_save():
    with LOCK:
        _write_json(CONF_FILE, CONF)


def conf_update(**kv):
    with LOCK:
        CONF.update({k: v for k, v in kv.items() if v is not None})
        conf_save()
    return CONF


def runtime_load(key, default):
    return _read_json(RUNTIME_FILES[key], default)


def runtime_save(key, data):
    _write_json(RUNTIME_FILES[key], data)


def ensure_dirs():
    os.makedirs(CONF.get("save_dir") or DEFAULT_CONF["save_dir"], exist_ok=True)
