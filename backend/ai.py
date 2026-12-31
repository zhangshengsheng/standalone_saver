"""AI 识别服务：模型自动下载、抽帧、人体/人脸检测、特征匹配与人员库（SQLite）。

首版实现（务实方案）：
- 人脸检测: YuNet (OpenCV Zoo ONNX, cv2.FaceDetectorYN)
- 人脸特征: SFace (OpenCV Zoo ONNX, cv2.FaceRecognizerSF)
- 人体检测: OpenCV HOG 行人检测器（无需下载模型，CPU 可用；OpenVINO OMZ 模型作为后续优化）
- 分类: EMPTY(无人) / KNOWN / UNKNOWN / UNCERTAIN / ERROR
"""
import base64
import hashlib
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time

import numpy as np

from .config import APP_DIR, CONF, DATA_DIR, LOCK, runtime_save
from . import progress as prog
from . import resources as res
from . import ov_engine as ove

DB_FILE = os.path.join(DATA_DIR, "ai.db")
DATA_MODEL_DIR = os.path.join(DATA_DIR, "models")
BUILTIN_MODEL_DIR = os.environ.get("WB_BUILTIN_MODEL_DIR") or os.path.join(APP_DIR, "models")

# 优先使用随代码/镜像内置的模型；内置不完整时才回退到数据目录并按需下载
MODELS = {
    "yunet": {
        "file": "face_detection_yunet_2023mar.onnx",
        "url": "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "urls": [
            "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
            "https://raw.githubusercontent.com/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
            "https://ghfast.top/https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        ],
        "sha256": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
        "min_size": 100_000,
    },
    "sface": {
        "file": "face_recognition_sface_2021dec.onnx",
        "url": "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        "urls": [
            "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
            "https://raw.githubusercontent.com/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
            "https://ghfast.top/https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        ],
        "sha256": "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
        "min_size": 1_000_000,
        "note": "仅用于人脸五点对齐（alignCrop），不再做特征提取",
    },
    "arcface": {
        # insightface buffalo_s 包内的 MobileFaceNet（W600K 训练，512 维特征），
        # 对监控小脸/侧脸/糊脸的区分度显著优于 SFace。
        # 下载为官方 zip，运行时解压提取目标 onnx。
        "file": "w600k_mbf.onnx",
        "url": "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_s.zip",
        "urls": [
            "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_s.zip",
            "https://ghfast.top/https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_s.zip",
        ],
        "sha256": "9cc6e4a75f0e2bf0b1aed94578f144d15175f357bdc05e815e5c4a02b319eb4f",
        "min_size": 10_000_000,
    },
}


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _model_ok(d, m):
    p = os.path.join(d, m["file"])
    if not (os.path.isfile(p) and os.path.getsize(p) >= m["min_size"]):
        return False
    return not m.get("sha256") or _sha256(p) == m["sha256"]


BUILTIN_READY = all(_model_ok(BUILTIN_MODEL_DIR, m) for m in MODELS.values())
MODEL_DIR = os.environ.get("WB_MODEL_DIR") or (
    BUILTIN_MODEL_DIR if BUILTIN_READY else DATA_MODEL_DIR)


# ---- 相似度量表（ArcFace w600k_mbf，512 维余弦相似度）----
# insightface 余弦验证的经验分布：同人跨帧通常 >0.5，异人通常 <0.4。
# 换模型 = 换量表，以下阈值与旧 SFace（128 维）完全不同。
MODEL_TAG = "arcface_mbf_w600k"   # 特征空间版本标记（样本迁移判断依据）
_FEAT_DIM = 512
_MATCH_THR_DEFAULT = 0.42         # 正式匹配阈值（保守值，可配置覆盖）
_CLUSTER_THR = 0.50               # 未知人脸跨帧聚类
_AUTO_THR_MIN = 0.52              # 自动挂样本最低置信
_SECOND_THR_MIN = 0.38            # 视频级二次确认下限
# MAX_FRAMES 已改为可配置 ai_max_frames（默认 300）+ ai_sample_fps（默认 3fps）

_state = {"downloading": False, "error": "", "done_at": 0}
_work_q: "queue.Queue[str]" = queue.Queue()
_WORKERS = []
_WORK_LOCK = threading.Lock()
_cv = None  # 惰性加载的 cv2
_BACKEND_CACHE = None  # 缓存探测到的推理后端
_OV_INFO = {}  # OpenVINO 引擎探测信息（版本/交叉校验结果）


def _ai_workers():
    try:
        return max(1, min(8, int(CONF.get("ai_workers") or 2)))
    except (TypeError, ValueError):
        return 2


def _ai_threads():
    try:
        return max(1, min(16, int(CONF.get("ai_cpu_threads") or 2)))
    except (TypeError, ValueError):
        return 2


def _cv2():
    global _cv
    if _cv is None:
        import cv2
        _cv = cv2
        # OpenCV 5.x 新 DNN 引擎每帧刷 "Targets are not supported by the new
        # graph engine" WARN，且该 target 本就不生效；抑制到 ERROR 级避免刷屏
        try:
            _cv.setLogLevel(_cv.LOG_LEVEL_ERROR)
        except Exception:
            pass
    try:
        _cv.setNumThreads(_ai_threads())
    except Exception:
        pass
    return _cv


def _available_backends(mode="auto"):
    """按优先级列出可尝试的推理后端及跳过原因。

    优先级：OpenVINO GPU（静态 shape + 交叉校验）→ OpenCV OpenCL → CPU。
    只有真实存在 /dev/dri 与 OpenCL 设备时才加入 GPU 候选，避免新版 OpenCV
    忽略 backend 参数后仍误报 GPU 执行；不检测 NVIDIA/CUDA。
    """
    cv2 = _cv2()
    dnn = getattr(cv2, "dnn", None)
    devs = res.gpu_devices()
    out = []
    reasons = []
    # OpenVINO GPU：设备未映射时直接跳过（编译必然失败）
    if mode in ("auto", "gpu", "openvino") and devs.get("has_render_node"):
        ok, why = ove.available()
        if ok:
            out.append(("ov", 0, "openvino", "gpu"))
        else:
            reasons.append(("openvino", why, "确认镜像内 openvino 运行库与 Intel OpenCL 驱动"))
    # OpenCV 5.x 新 DNN 引擎不支持 target 选择（setPreferableTarget 警告且
    # 静默回退 CPU），OpenCL 后端此时是"假 GPU"，直接跳过；真 GPU 路径走 OpenVINO
    cv2_major = int(str(getattr(cv2, "__version__", "0")).split(".")[0] or 0)
    if cv2_major >= 5:
        if mode in ("auto", "gpu") and (devs.get("has_render_node") or devs.get("opencl_device")):
            reasons.append(("opencl", "OpenCV 5.x 新 DNN 引擎暂不支持 target 选择，"
                            "OpenCL 后端实际仍在 CPU 执行（假 GPU），已跳过",
                            "GPU 推理请使用 OpenVINO 后端"))
    elif (devs.get("has_render_node") or devs.get("opencl_device")) and dnn is not None and hasattr(dnn, "DNN_TARGET_OPENCL"):
        try:
            if cv2.ocl.haveOpenCL():
                cv2.ocl.setUseOpenCL(True)
                out.append((dnn.DNN_BACKEND_OPENCV, dnn.DNN_TARGET_OPENCL, "opencl", "gpu"))
            else:
                reasons.append(("opencl", "OpenCV 未检测到可用 OpenCL 设备",
                                "请映射 /dev/dri 并确认 Intel GPU 驱动"))
        except Exception as e:
            reasons.append(("opencl", f"OpenCL 初始化异常：{type(e).__name__}: {str(e)[:160]}", ""))
    elif not devs.get("has_render_node"):
        reasons.append(("opencl", "未找到 /dev/dri/renderD*，容器未映射核显",
                        "docker-compose.yml 取消 - /dev/dri:/dev/dri 注释后重启"))
    out.append((getattr(dnn, "DNN_BACKEND_OPENCV", 0),
                getattr(dnn, "DNN_TARGET_CPU", 0), "cpu", "cpu"))
    return out, reasons


def _probe_backend(bid, tid):
    """用真实模型做一次推理实测，返回 (是否可用, 耗时毫秒, 失败原因)。

    仅检测到 GPU 设备不代表模型算子都支持：必须实际加载模型并执行推理，
    检查输出无异常后才认定该后端可用。OpenVINO 后端额外做 GPU/CPU 交叉校验。
    """
    t0 = time.perf_counter()
    if bid == "ov":
        try:
            eng = ove.get_engine(MODEL_DIR, MODELS["yunet"]["file"],
                                 MODELS["arcface"]["file"], feat_mode="arcface")
        except Exception as e:
            return False, 0, f"{type(e).__name__}: {str(e)[:1800]}"
        ms = round((time.perf_counter() - t0) * 1000, 1)
        info = getattr(eng, "probe_info", {})
        global _OV_INFO
        _OV_INFO = dict(info)
        res.check("ai", "openvino-crosscheck", "ok",
                  f"GPU/CPU 交叉校验通过（编译配置：{info.get('compile_config', '默认')}）："
                  f"YuNet 最大差 {info.get('yunet_gpu_cpu_max_diff', '—')}，"
                  f"ArcFace 余弦 {info.get('feat_cosine', '—')}")
        return True, ms, ""
    cv2 = _cv2()
    try:
        # CPU 探测不传 backend/target（默认即 CPU），避免 OpenCV 5.x 新引擎刷
        # "Targets are not supported by the new graph engine" 警告
        yunet = cv2.FaceDetectorYN.create(
            os.path.join(MODEL_DIR, MODELS["yunet"]["file"]), "", (320, 320),
            score_threshold=0.6, nms_threshold=0.3, top_k=5000)
        sface = cv2.FaceRecognizerSF.create(
            os.path.join(MODEL_DIR, MODELS["sface"]["file"]), "")
        yunet.setInputSize((320, 320))
        _ok, faces = yunet.detect(np.zeros((320, 320, 3), dtype=np.uint8))
        # 空白图允许无人脸（faces is None 或形状合法），但不能抛异常或返回非法结构
        if faces is not None and len(faces.shape) != 2:
            return False, 0, "模型输出结构异常（非二维矩阵）"
        return True, round((time.perf_counter() - t0) * 1000, 1), ""
    except Exception as e:
        return False, 0, f"{type(e).__name__}: {str(e)[:220]}"


def _active_backend(refresh=False):
    """返回当前生效的 AI 推理后端（含真实探测耗时、设备信息与失败原因）。"""
    global _BACKEND_CACHE
    mode = str(CONF.get("ai_backend") or "auto").lower()
    if _BACKEND_CACHE is not None and not refresh and _BACKEND_CACHE["mode"] == mode:
        return _BACKEND_CACHE
    if refresh:
        ove.drop_engine()
    st = models_status()
    res.diagnose_devices()
    candidates, reasons = _available_backends(mode)
    if mode == "cpu":
        candidates = [c for c in candidates if c[3] == "cpu"]
    elif mode == "openvino":
        candidates = [c for c in candidates if c[0] == "ov"]
    chosen = None
    probe_ms = 0
    failures = list(reasons)
    if st["ready"]:
        for bid, tid, label, device in candidates:
            ok, ms, err = _probe_backend(bid, tid)
            res.check("ai", label, "ok" if ok else "error",
                      f"真实模型推理实测 {'通过' if ok else '失败'}，{ms} ms" if ok
                      else f"真实模型推理实测失败：{err}",
                      "" if ok else "将按配置回退 CPU 推理")
            if ok:
                chosen = (bid, tid, label, device)
                probe_ms = ms
                res.resolve_issue("ai_gpu_unavailable")
                break
            if device == "gpu":
                failures.append((label, f"{label} 模型实测失败：{err}",
                                 "模型算子可能不被该 GPU 后端支持，已安全回退 CPU"))
    elif mode in ("gpu", "auto", "openvino") and res.gpu_devices().get("has_render_node"):
        failures.append(("models", "AI 模型未就绪，尚无法执行 GPU 推理实测", "请确认镜像内置模型完整"))

    if chosen is None:
        if not candidates:  # 如 mode=openvino 但设备缺失：兜底 CPU
            dnn = getattr(_cv2(), "dnn", None)
            candidates = [(getattr(dnn, "DNN_BACKEND_OPENCV", 0),
                           getattr(dnn, "DNN_TARGET_CPU", 0), "cpu", "cpu")]
        bid, tid, label, device = candidates[-1]
        chosen = (bid, tid, label, device)
    bid, tid, label, device = chosen
    engine = "ov" if bid == "ov" else "cv2"
    devs = res.gpu_devices()

    if device != "gpu" and mode in ("gpu", "auto", "openvino") and failures:
        detail = "；".join(f"{n}: {r} {h}".strip() for n, r, h in failures)
        hint = "；".join(dict.fromkeys(h for _, _, h in failures if h))
        res.record_issue("ai", "ai_gpu_unavailable",
                         "AI GPU 推理调用失败，已回退 CPU" if mode in ("gpu", "openvino")
                         else "AI GPU 推理不可用，已使用 CPU",
                         "GPU 未能通过真实模型推理验证" if mode in ("gpu", "openvino")
                         else "检测到 GPU 设备但推理后端不可用",
                         detail=detail[:1200], hint=hint[:300] or "请检查 /dev/dri 映射与 OpenCL 驱动",
                         level="error" if mode in ("gpu", "openvino") else "warning")
    else:
        res.resolve_issue("ai_gpu_unavailable")

    _BACKEND_CACHE = {
        "backend": bid, "target": tid, "label": label, "device": device,
        "engine": engine,
        "mode": mode, "fallback": mode in ("gpu", "openvino") and device != "gpu",
        "probe_ms": probe_ms,
        "gpu_device": devs.get("opencl_device") or (
            "renderD128" if devs.get("has_render_node") else ""),
        "dri_ready": devs.get("has_render_node", False),
        "reasons": [f"{n}: {r}" for n, r, _ in failures],
        "workers": _ai_workers(), "cpu_threads": _ai_threads(),
        "ov_info": dict(_OV_INFO) if engine == "ov" else {},
        "issues": res.issues("ai"),
    }
    return _BACKEND_CACHE


def sync_workers():
    """配置变更后调用，动态调整 AI 并发线程数与 OpenCV 线程数。"""
    global _BACKEND_CACHE
    mode = str(CONF.get("ai_backend") or "auto").lower()
    if _BACKEND_CACHE is not None and _BACKEND_CACHE.get("mode") == mode:
        # 仅并发数/线程数变化时不重复做 GPU 实测，避免刷屏
        _BACKEND_CACHE["workers"] = _ai_workers()
        _BACKEND_CACHE["cpu_threads"] = _ai_threads()
    else:
        _BACKEND_CACHE = None
    _cv2()
    target = _ai_workers()
    with _WORK_LOCK:
        _WORKERS[:] = [t for t in _WORKERS if t.is_alive()]
        while len(_WORKERS) < target:
            t = threading.Thread(target=_worker_loop, daemon=True,
                                 name=f"ai-worker-{len(_WORKERS) + 1}")
            t.start()
            _WORKERS.append(t)


def ai_engine_status():
    _heal_orphan_queued()
    b = _active_backend()
    return {"backend": b["label"], "device": b["device"], "mode": b["mode"],
            "fallback": b["fallback"], "workers": b["workers"],
            "cpu_threads": b["cpu_threads"], "probe_ms": b.get("probe_ms", 0),
            "reasons": b.get("reasons", []), "issues": res.issues("ai"),
            "ov_info": b.get("ov_info", {}),
            "gpu_device": b.get("gpu_device", ""),
            "dri_ready": bool(b.get("dri_ready")),
            "running": sum(1 for r in prog.snapshot("ai")["ai"]["running"]),
            "queued": sum(1 for r in prog.snapshot("ai")["ai"]["queued"])}


def human_log(msg):
    try:
        from . import media
        media.notify("info", "AI 识别", msg)
    except Exception:
        pass


_HEAL_LAST = 0.0


def _heal_orphan_queued():
    """自愈：video_ai 表遗留 QUEUED 记录但进度队列全空（多为重启丢失内存队列）
    时，把它们重新入队，避免 AI 页永远显示「排队中」而任务页/队列里没有。"""
    global _HEAL_LAST
    now = time.time()
    if now - _HEAL_LAST < 15:
        return
    _HEAL_LAST = now
    try:
        s = prog.snapshot("ai")["ai"]["counts"]
        if s["running"] or s["queued"]:
            return  # 队列正常工作，无需自愈
        conn = db()
        rels = [r["rel"] for r in conn.execute(
            "SELECT rel FROM video_ai WHERE category='QUEUED'").fetchall()]
        conn.close()
        if not rels:
            return
        for rel in rels:
            enqueue(rel)
        print(f"[ai] 自愈：检测到 {len(rels)} 条遗留排队任务（队列已丢失），已重新入队",
              flush=True)
        try:
            from . import media as _media
            _media.notify("warning", "AI 识别",
                          f"检测到 {len(rels)} 条遗留排队任务（重启后队列丢失），已自动恢复")
        except Exception:
            pass
    except Exception:
        pass


# ---------------- 数据库 ----------------

def db():
    """打开数据库连接。
    WAL 模式：读写不互斥、并发写自动排队（配合 busy_timeout），
    批量分析多 worker 并行写库时不再抛 database is locked。"""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        pass
    return conn


def init_db():
    conn = db()
    try:  # WAL 在启动时无竞争地设置一次并持久化；运行中再设可能因锁繁忙静默失败
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        print(f"[DB] journal_mode={mode}", flush=True)
        if str(mode).lower() != "wal":
            print("[DB-WARNING] WAL 未生效（可能是存储文件系统不支持），并发写可能锁库", flush=True)
    except sqlite3.Error as e:
        print(f"[DB-WARNING] WAL 设置失败: {e}", flush=True)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS persons(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',
      note TEXT DEFAULT '',
      created_at INTEGER, updated_at INTEGER,
      merged_into INTEGER
    );
    CREATE TABLE IF NOT EXISTS face_samples(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      person_id INTEGER NOT NULL,
      video_rel TEXT DEFAULT '',
      ts REAL DEFAULT 0,
      snapshot TEXT DEFAULT '',
      quality REAL DEFAULT 0,
      embedding BLOB,
      model_version TEXT DEFAULT '',
      verified INTEGER DEFAULT 0,
      created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS video_person(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      video_rel TEXT NOT NULL,
      person_id INTEGER NOT NULL,
      confidence REAL DEFAULT 0,
      match_type TEXT DEFAULT '',
      first_seen REAL DEFAULT 0,
      last_seen REAL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS video_ai(
      rel TEXT PRIMARY KEY,
      category TEXT DEFAULT '',
      person_count INTEGER DEFAULT 0,
      face_count INTEGER DEFAULT 0,
      frames INTEGER DEFAULT 0,
      analyzed_at INTEGER,
      error TEXT DEFAULT '',
      duration REAL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS face_reviews(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      video_rel TEXT NOT NULL,
      ts REAL DEFAULT 0,
      snapshot TEXT DEFAULT '',
      quality REAL DEFAULT 0,
      embedding BLOB,
      candidates TEXT DEFAULT '[]',
      status TEXT DEFAULT 'pending',
      resolved_pid INTEGER,
      created_at INTEGER,
      resolved_at INTEGER
    );
    """)
    # 旧库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表增加新列，
    # v2.6.0 新增的 embedding/model_version 在老数据库里会缺列，
    # 导致分析时 IndexError: No item with that key
    for _tbl, _col, _decl in (
        ("face_samples", "embedding", "BLOB"),
        ("face_samples", "model_version", "TEXT DEFAULT ''"),
        ("face_reviews", "embedding", "BLOB"),
    ):
        _cols = {r[1] for r in conn.execute(f"PRAGMA table_info({_tbl})").fetchall()}
        if _col not in _cols:
            conn.execute(f"ALTER TABLE {_tbl} ADD COLUMN {_col} {_decl}")
    conn.commit()
    conn.close()


def _conf(name, default):
    return CONF.get(name, default)


def _faces_root():
    d = os.path.join(CONF.get("save_dir") or os.path.join(APP_DIR, "lock_videos_web"), ".ai_faces")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------- 模型管理 ----------------

def models_status():
    items = {}
    for key, m in MODELS.items():
        p = os.path.join(MODEL_DIR, m["file"])
        ok = _model_ok(MODEL_DIR, m)
        items[key] = {"file": m["file"], "ready": ok,
                      "size": os.path.getsize(p) if os.path.isfile(p) else 0}
    return {"models": items, "ready": all(x["ready"] for x in items.values()),
            "downloading": _state["downloading"], "error": _state["error"],
            "model_dir": MODEL_DIR, "builtin": BUILTIN_READY and MODEL_DIR == BUILTIN_MODEL_DIR,
            "opencv": _opencv_ready()}


def _opencv_ready():
    try:
        import cv2  # noqa: F401
        return True
    except Exception:
        return False


def download_models():
    """下载缺失模型（阻塞，含 SHA-256 校验、多源与重试）；镜像内置时直接返回。"""
    if _state["downloading"]:
        return {"ok": False, "message": "下载进行中"}
    if not _opencv_ready():
        return {"ok": False, "message": "未安装 opencv-python-headless"}
    if all(_model_ok(MODEL_DIR, m) for m in MODELS.values()):
        _state["done_at"] = int(time.time())
        return {"ok": True, "message": "镜像已内置识别模型，无需下载"
                if MODEL_DIR == BUILTIN_MODEL_DIR else "模型已就绪"}
    os.makedirs(MODEL_DIR, exist_ok=True)
    _state.update(downloading=True, error="")
    try:
        import urllib.request
        for key, m in MODELS.items():
            if _model_ok(MODEL_DIR, m):
                continue
            p = os.path.join(MODEL_DIR, m["file"])
            tmp = p + ".part"
            last_err = ""
            urls = m.get("urls") or [m["url"]]
            for url in urls:
                for attempt in range(2):
                    try:
                        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                            shutil.copyfileobj(r, f)
                        if url.endswith(".zip"):
                            # 压缩包源（insightface 官方发布形式）：解压提取目标 onnx
                            import zipfile
                            with zipfile.ZipFile(tmp) as z:
                                inner = [n for n in z.namelist()
                                         if n.endswith("/" + m["file"]) or n == m["file"]]
                                if not inner:
                                    raise IOError("压缩包内无目标模型 " + m["file"])
                                with z.open(inner[0]) as src, open(tmp + ".x", "wb") as dst:
                                    shutil.copyfileobj(src, dst)
                            os.replace(tmp + ".x", tmp)
                        if os.path.getsize(tmp) < m["min_size"]:
                            raise IOError("文件不完整")
                        if m.get("sha256") and _sha256(tmp) != m["sha256"]:
                            raise IOError("校验和不匹配")
                        os.replace(tmp, p)
                        last_err = ""
                        break
                    except Exception as e:
                        last_err = f"{type(e).__name__}: {str(e)[:120]}"
                        _safe_unlink(tmp)
                        if not last_err.startswith("URLError") and attempt == 0:
                            time.sleep(1)
                if not last_err:
                    break
            if last_err:
                _state["error"] = f"{m['file']} 下载失败: {last_err}"
                return {"ok": False, "message": _state["error"]}
        _state["done_at"] = int(time.time())
        # 记录 manifest（版本/校验和）；内置只读目录忽略写入失败
        try:
            manifest = {}
            for key, m in MODELS.items():
                p = os.path.join(MODEL_DIR, m["file"])
                manifest[m["file"]] = {"sha256": _sha256(p), "size": os.path.getsize(p),
                                       "downloaded_at": int(time.time())}
            with open(os.path.join(MODEL_DIR, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f, indent=1)
        except OSError:
            pass
        return {"ok": True, "message": "模型已就绪"}
    finally:
        _state["downloading"] = False


def _safe_unlink(path):
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


class _OvCpuFeat:
    """OpenVINO CPU 特征提取（非 GPU 后端时使用）。
    与 GPU 引擎共用同一份 ArcFace 模型与预处理，保证特征同一空间。"""

    def __init__(self, model_path):
        import openvino as ov
        core = ov.Core()
        self.model = core.compile_model(core.read_model(model_path), "CPU")
        self._in = self.model.inputs[0].any_name
        self._out = self.model.outputs[0].any_name

    def feature(self, aligned):
        b = aligned.astype(np.float32).transpose(2, 0, 1)[None][:, ::-1]  # BGR→RGB
        b = (b - 127.5) / 127.5  # insightface ArcFace 标准预处理
        out = self.model({self._in: np.ascontiguousarray(b)})[self._out]
        return np.asarray(out, dtype=np.float32).flatten()


def _detectors():
    """按当前后端构建推理器。返回 dict：
    {"engine": "ov"|"cv2", "ov"/"feat": 特征引擎, "yunet": 检测器,
     "sface": 对齐器(alignCrop 纯几何), "hog": 人体}
    特征提取用 ArcFace w600k_mbf（512 维）；SFace 模型仅提供五点对齐，
    其 112 对齐模板与 insightface ArcFace 标准模板一致，可安全复用。"""
    cv2 = _cv2()
    st = models_status()
    if not st["ready"]:
        raise RuntimeError("模型未就绪，请先在「AI 识别」页面下载模型")
    b = _active_backend()
    ym = os.path.join(MODEL_DIR, MODELS["yunet"]["file"])
    sm = os.path.join(MODEL_DIR, MODELS["sface"]["file"])
    am = os.path.join(MODEL_DIR, MODELS["arcface"]["file"])
    sface_cpu = cv2.FaceRecognizerSF.create(sm, "")   # 仅用 alignCrop（纯几何）
    if b.get("engine") == "ov":
        ov = ove.get_engine(MODEL_DIR, MODELS["yunet"]["file"],
                            MODELS["arcface"]["file"], feat_mode="arcface")
        return {"engine": "ov", "ov": ov, "sface": sface_cpu, "hog": _hog()}
    yunet = cv2.FaceDetectorYN.create(
        ym, "", (320, 320), score_threshold=0.6,
        nms_threshold=0.3, top_k=5000)
    return {"engine": "cv2", "yunet": yunet, "sface": sface_cpu,
            "feat": _OvCpuFeat(am), "hog": _hog()}


def _hog():
    """人体检测器。OpenCV 5.x 已把 HOGDescriptor 移出主模块，缺失时返回 None
    并跳过人体检测（人脸识别不受影响）。"""
    cv2 = _cv2()
    try:
        hog = cv2.HOGDescriptor()
        hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
        return hog
    except (AttributeError, cv2.error):
        return None


# ---------------- 抽帧 ----------------

def _extract_frames(video_path, duration):
    ff = shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("未安装 ffmpeg")
    # 抽帧密度可配：默认每秒 3 帧（短暂露脸不再落在帧间隙）；
    # 总帧数上限防止长视频失控（超限按时长摊薄 fps）
    fps = float(_conf("ai_sample_fps", 3))
    max_frames = max(10, int(_conf("ai_max_frames", 300)))
    if duration and duration > 0:
        fps = max(0.3, min(fps, max_frames / duration))
    tmpd = tempfile.mkdtemp(prefix="aiframes_")
    try:
        r = subprocess.run([ff, "-y", "-loglevel", "error",
                            # 源文件局部损坏（如云端下载中断）时容忍坏块，尽力解出可用帧
                            "-err_detect", "ignore_err", "-fflags", "+genpts",
                            "-i", video_path,
                            # 压到 640 宽会让人脸裁剪严重模糊，提高到 1280（不放大小源）
                            "-vf", f"fps={fps},scale='min(iw,1280)':-2", "-q:v", "3",
                            "-frames:v", str(max_frames),
                            os.path.join(tmpd, "f_%03d.jpg")],
                           capture_output=True, timeout=120)
        frames = sorted(os.listdir(tmpd))
        if r.returncode != 0 and not frames:
            raise RuntimeError("抽帧失败: " + r.stderr.decode(errors="replace")[:150])
        if not frames:
            raise RuntimeError("抽帧结果为空")
        return tmpd, frames
    except Exception:
        shutil.rmtree(tmpd, ignore_errors=True)
        raise


# ---------------- 人员匹配 ----------------

def _known_embeddings(conn, include_pending=True):
    rows = conn.execute(
        """SELECT s.person_id, s.embedding, s.quality, p.status
           FROM face_samples s JOIN persons p ON p.id = s.person_id
           WHERE p.merged_into IS NULL AND (? OR p.status != 'pending')""",
        (include_pending,)).fetchall()
    return [(r["person_id"], np.frombuffer(r["embedding"], dtype=np.float32), r["status"])
            for r in rows if r["embedding"]]


def _match_person(conn, feat):
    thr = float(_conf("ai_match_threshold", _MATCH_THR_DEFAULT))
    best_id, best_sim = None, -1.0
    for pid, emb, status in _known_embeddings(conn, include_pending=True):
        denom = (np.linalg.norm(feat) * np.linalg.norm(emb))
        sim = float(np.dot(feat, emb) / denom) if denom else -1.0
        if sim > best_sim:
            best_id, best_sim = pid, sim
    if best_id is not None and best_sim >= thr:
        return best_id, best_sim, True
    return best_id, best_sim, False


def _match_pending_relaxed(conn, feat, thr):
    """低于正式阈值时，尝试归并到已有待确认人员。

    用人员样本均值向量匹配（而非逐样本取最大值——样本一多，不相关人脸的
    随机相似度也能碰过宽松阈值，把两个不相干的人并成一人）；阈值收紧到
    thr*0.97，宁可多建一个待确认人员让人工确认，也不误并。
    返回 (person_id, sim) 或 (None, sim)。
    """
    loose = max(0.40, thr * 0.97)
    rows = conn.execute(
        """SELECT p.id, s.embedding FROM persons p
           JOIN face_samples s ON s.person_id = p.id
           WHERE p.status='pending' AND p.merged_into IS NULL""").fetchall()
    means = {}
    for r in rows:
        if not r["embedding"]:  # 迁移失败置空的样本不参与匹配
            continue
        e = np.frombuffer(r["embedding"], dtype=np.float32)
        if len(e):
            means.setdefault(r["id"], []).append(e)
    best, best_sim = None, -1.0
    for pid, embs in means.items():
        mean = np.mean(embs, axis=0)
        denom = np.linalg.norm(feat) * np.linalg.norm(mean)
        sim = float(np.dot(feat, mean) / denom) if denom else -1.0
        if sim > best_sim:
            best, best_sim = pid, sim
    if best is not None and best_sim >= loose:
        return best, best_sim
    return None, best_sim


def _save_face_snapshot(img, box):
    cv2 = _cv2()
    x, y, w, h = [int(v) for v in box[:4]]
    hgt, wid = img.shape[:2]
    # 外扩 25% 边距保留发型/肩部语境，便于人工辨认
    mx, my = int(w * 0.25), int(h * 0.25)
    x, y = max(0, x - mx), max(0, y - my)
    w, h = min(w + 2 * mx, wid - x), min(h + 2 * my, hgt - y)
    if w <= 0 or h <= 0:
        return None
    crop = img[y:y + h, x:x + w]
    # 小脸放大，避免缩略展示时糊成一团（插值不增加细节，但便于查看）
    if crop.shape[0] < 100:
        k = max(2, round(160 / crop.shape[0]))
        crop = cv2.resize(crop, (crop.shape[1] * k, crop.shape[0] * k),
                          interpolation=cv2.INTER_CUBIC)
    d = os.path.join(_faces_root(), str(int(time.time() * 1000)))
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "face.jpg")
    cv2.imwrite(p, crop, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    return p


def _face_clarity(img, box, min_size=40):
    """评估人脸裁剪清晰度。返回 (是否可用, 清晰度因子 0~1)。
    Laplacian 方差低说明运动模糊/离焦，这类面孔入库只会污染人脸库；
    min_size 放宽时用于「出现证据」判断（远处小脸允许记录出现，但不许挂样本）。"""
    cv2 = _cv2()
    x, y, w, h = [int(v) for v in box[:4]]
    hgt, wid = img.shape[:2]
    x, y = max(0, x), max(0, y)
    w, h = min(w, wid - x), min(h, hgt - y)
    if w < min_size or h < min_size:  # 面孔太小，裁剪必然模糊
        return False, 0.0
    crop = img[y:y + h, x:x + w]
    try:
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        # 对比度门槛：暗光/欠曝面孔灰度方差极低，特征质量差必须排除
        if float(gray.std()) < 28:
            return False, 0.0
        # 降噪后再测清晰度：暗光噪声会虚高 Laplacian 方差，让糊脸蒙混过关
        gray = cv2.medianBlur(gray, 3)
        var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    except Exception:
        return False, 0.0
    blur_f = min(1.0, var / 120.0)
    size_f = min(1.0, h / 100.0)
    return var >= 25, blur_f * size_f


# ---------------- 分析管线 ----------------

_MIGRATED = False
_MIGRATE_LOCK = threading.Lock()  # 迁移单飞：避免多 worker 并发持锁重算


def _feat_from_snapshot(det, snap):
    """从样本快照图重算特征（模型更换后的迁移）。失败返回 None。"""
    cv2 = _cv2()
    if not snap or not os.path.isfile(snap):
        return None
    img = cv2.imread(snap)
    if img is None:
        return None
    h, w = img.shape[:2]
    if det["engine"] == "ov":
        faces = det["ov"].detect(img)
    else:
        det["yunet"].setInputSize((w, h))
        _ok, faces = det["yunet"].detect(img)
    if faces is None or not len(faces):
        return None
    row = max(faces, key=lambda r: float(r[2]) * float(r[3]))
    try:
        aligned = det["sface"].alignCrop(img, row)
        feat = (det["ov"].feature(aligned) if det["engine"] == "ov"
                else det["feat"].feature(aligned))
    except Exception:
        return None
    return np.asarray(feat, dtype=np.float32).flatten()


def migrate_embeddings(det):
    """识别模型更换后（特征空间不兼容），用样本快照图重算全部 embedding。

    - 快照可识别 → 重算并标记 MODEL_TAG，确认成果不丢；
    - 快照丢失/无脸 → embedding 置空（不参与匹配，样本保留展示）；
    - pending 确认条目同样迁移，无法迁移的直接清理。
    幂等：本进程迁移过一次即跳过。完成后提醒重新分析全部录像。
    """
    global _MIGRATED
    if _MIGRATED:
        return
    with _MIGRATE_LOCK:
        if _MIGRATED:  # 等锁期间其他 worker 已完成
            return
        _migrate_embeddings_locked(det)


def _migrate_embeddings_locked(det):
    """实际迁移逻辑（由 migrate_embeddings 单飞调用）。
    逐条提交：迁移含逐样本推理、耗时较长，长事务会阻塞
    其它 worker/Web 写库导致 database is locked。"""
    global _MIGRATED
    conn = db()
    try:
        stale_sql = """{tbl}
                   WHERE {cond}"""
        sample_cond = ("model_version IS NULL OR model_version != ? "
                       "OR embedding IS NULL OR length(embedding) != ?")
        stale_n = conn.execute(
            "SELECT COUNT(*) c FROM face_samples WHERE " + sample_cond,
            (MODEL_TAG, _FEAT_DIM * 4)).fetchone()["c"]
        revs = conn.execute(
            "SELECT id, snapshot, embedding FROM face_reviews WHERE status='pending'").fetchall()
        rev_stale = [r for r in revs
                     if not r["embedding"] or len(r["embedding"]) != _FEAT_DIM * 4]
        if stale_n == 0 and not rev_stale:
            _MIGRATED = True
            return
        human_log(f"检测到识别模型变更，迁移人脸特征: 样本 {stale_n} 条, 待确认 {len(rev_stale)} 条")
        for r in conn.execute(
                "SELECT id, snapshot FROM face_samples WHERE " + sample_cond,
                (MODEL_TAG, _FEAT_DIM * 4)).fetchall():
            f = _feat_from_snapshot(det, r["snapshot"])
            if f is not None:
                conn.execute(
                    "UPDATE face_samples SET embedding=?, model_version=? WHERE id=?",
                    (f.astype(np.float32).tobytes(), MODEL_TAG, r["id"]))
            else:
                conn.execute("UPDATE face_samples SET embedding=NULL WHERE id=?", (r["id"],))
            conn.commit()  # 逐条提交，写锁只握毫秒级
        for r in rev_stale:
            f = _feat_from_snapshot(det, r["snapshot"])
            if f is not None:
                conn.execute("UPDATE face_reviews SET embedding=? WHERE id=?",
                             (f.astype(np.float32).tobytes(), r["id"]))
            else:
                _rm_review_snapshot(r["snapshot"])
                conn.execute("DELETE FROM face_reviews WHERE id=?", (r["id"],))
            conn.commit()
        _MIGRATED = True
        try:
            media.notify("info", "识别模型已升级",
                         "特征模型已切换为 ArcFace（对监控小脸/侧脸更准），旧样本特征已自动迁移。"
                         "建议到「AI 识别」对全部录像重新分析一遍，识别结果会明显变好。",
                         kind="ai")
        except Exception:
            pass
        human_log("人脸特征迁移完成")
    finally:
        conn.close()


def analyze_video(rel, progress_cb=None):
    """分析单个录像并落库。返回分类；progress_cb(stage, pct) 用于上报实时进度。"""
    def report(stage, pct):
        if progress_cb:
            try:
                progress_cb(stage, pct)
            except Exception:
                pass
    from . import media
    src = media.safe_join(rel)
    if not os.path.isfile(src):
        raise FileNotFoundError(rel)
    conn = db()
    try:
        det = _detectors()
        migrate_embeddings(det)
    except RuntimeError as e:
        conn.close()
        _mark(rel, "ERROR", 0, 0, 0, str(e), 0)
        raise

    duration = media.find_saved(rel).get("duration") if media.find_saved(rel) else None
    tmpd = frames = None
    person_hits = face_hits = 0
    thr = float(_conf("ai_match_threshold", _MATCH_THR_DEFAULT))
    now = int(time.time())
    matched = {}  # pid -> [first_seen, last_seen, conf]
    touched_pids = set()  # 匹配到的人员，循环外统一补 updated_at（循环内不持写锁）
    unknown_feats = []  # (feat, ts, quality, box, img)
    error = ""
    try:
        report("抽取视频帧", 8)
        tmpd, files = _extract_frames(src, duration)
        frames = len(files)
        report(f"抽帧完成 · {frames} 帧", 25)
        for i, fn in enumerate(files):
            if prog.is_cancelled(rel):
                raise InterruptedError("任务已取消")
            report(f"识别帧 {i + 1}/{frames}", 25 + int(68 * (i + 1) / max(1, frames)))
            res.yield_cpu(0.005)   # 低优先级让出，避免长期占满 CPU
            img = _cv2().imread(os.path.join(tmpd, fn))
            if img is None:
                continue
            ts = i / max(1.0, frames / (duration or frames))
            # 人体检测（HOG，后端缺失时跳过）；降采样到 640 宽提速，帧数×3 后很有必要
            hog = det.get("hog")
            if hog is not None:
                try:
                    hgt2, wid2 = img.shape[:2]
                    sc = 640 / wid2 if wid2 > 640 else 1.0
                    himg = _cv2().resize(img, (int(wid2 * sc), int(hgt2 * sc))) if sc < 1.0 else img
                    rects, _w = hog.detectMultiScale(himg, winStride=(8, 8), scale=1.05)
                    if len(rects):
                        person_hits += 1
                except Exception:
                    pass
            # 人脸检测（OpenVINO GPU 或 OpenCV）
            if det["engine"] == "ov":
                faces = det["ov"].detect(img)
            else:
                hgt, wid = img.shape[:2]
                det["yunet"].setInputSize((wid, hgt))
                _ok, faces = det["yunet"].detect(img)
            if faces is not None and len(faces):
                for frow in faces[:3]:
                    score = float(frow[14])
                    if score < 0.6:
                        continue
                    face_hits += 1
                    try:
                        aligned = det["sface"].alignCrop(img, frow)
                        feat = (np.asarray(det["ov"].feature(aligned), dtype=np.float32).flatten()
                                if det["engine"] == "ov"
                                else np.asarray(det["feat"].feature(aligned), dtype=np.float32).flatten())
                    except Exception:
                        continue
                    # 清晰度先行：糊脸/低对比面孔的特征不可靠，既不能作为
                    # 「本人出现过」的证据（会关联错视频），更不能入库挂样本
                    ok_c, cf = _face_clarity(img, frow, min_size=30)
                    pid, sim, is_match = _match_person(conn, feat)
                    if is_match and ok_c:
                        rec = matched.setdefault(pid, [ts, ts, sim, []])
                        rec[0] = min(rec[0], ts)
                        rec[1] = max(rec[1], ts)
                        rec[2] = max(rec[2], sim)
                        rec[3].append((feat, sim))
                        touched_pids.add(pid)  # 循环内不写库：帧推理耗时分钟级，
                        # 写事务握满全程会让另一个 worker 30 秒超时报锁
                    elif not is_match and ok_c:  # 模糊/过小面孔不入库，避免污染人脸库
                        unknown_feats.append((feat, ts, score * cf, frow, img))
        report("写入识别结果", 96)
        conn.commit()
    except InterruptedError:
        raise
    except Exception as e:
        error = f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        if tmpd:
            shutil.rmtree(tmpd, ignore_errors=True)

    if error:
        cat = "ERROR"
        _mark(rel, cat, 0, face_hits, frames or 0, error, duration or 0)
        conn.close()
        return cat

    # 未知人脸统一走「先聚类、后入库」：同一人跨帧合并成一簇（模糊/侧脸导致
    # ArcFace 余弦量表：同人跨帧通常 >0.5，异人通常 <0.4），每簇只保留最清晰代表帧——样本与确认条目
    # 都用代表帧，杜绝把一张糊脸单独建档、或用首帧糊图当人物头像
    known_cnt = conn.execute(
        "SELECT COUNT(*) c FROM persons WHERE status='known' AND merged_into IS NULL"
    ).fetchone()["c"]
    briefs = _person_briefs(conn)
    # 自动挂样本的高门槛：监控场景侧脸/糊脸下，不同人的余弦相似度 0.4~0.5
    # 很常见，只过正式阈值（0.363）就把样本挂到已知人员名下，等于把别人
    # 挂到本人头上——挂错的样本会污染均值向量，让后续匹配滚雪球式恶化
    auto_thr = max(thr + 0.10, _AUTO_THR_MIN)

    # 先做纯 CPU/文件 IO 的聚类与快照生成，再进入写事务——
    # JPEG 编码与磁盘写放在写锁内会拖长事务（>30s 引发锁库失败）
    clusters = []
    for feat, ts, q, box, img in unknown_feats:
        best = None
        for c in clusters:
            d = np.linalg.norm(feat) * np.linalg.norm(c["feat"])
            sim = float(np.dot(feat, c["feat"]) / d) if d else -1.0
            if sim >= _CLUSTER_THR and (best is None or sim > best[1]):
                best = (c, sim)
        if best is not None:
            c = best[0]
            c["members"].append((feat, ts, q, box, img))
            if q > c["q"]:
                c.update(feat=feat, ts=ts, q=q, box=box, img=img)
        else:
            clusters.append({"feat": feat, "ts": ts, "q": q, "box": box,
                             "img": img, "review": False})
    for c in clusters:  # 代表帧快照在写事务外生成
        c["snap"] = _save_face_snapshot(c["img"], c["box"]) or ""

    # 重分析时以本次结果为准：清掉该视频的旧关联、自动样本与未处理确认条目。
    # 人工确认入库的样本（verified=1）是持久资产，一律保留——只清自动产物，
    # 重分析后按剩余样本补回关联
    conn.execute("DELETE FROM video_person WHERE video_rel=?", (rel,))
    for r in conn.execute(
            "SELECT snapshot FROM face_reviews WHERE video_rel=? AND status='pending'",
            (rel,)).fetchall():
        _rm_review_snapshot(r["snapshot"])
    conn.execute("DELETE FROM face_reviews WHERE video_rel=? AND status='pending'", (rel,))
    for s in conn.execute(
            """SELECT snapshot FROM face_samples WHERE video_rel=? AND verified=0""",
            (rel,)).fetchall():
        _rm_review_snapshot(s["snapshot"])
    conn.execute("DELETE FROM face_samples WHERE video_rel=? AND verified=0", (rel,))
    conn.execute(
        """DELETE FROM persons WHERE status='pending' AND merged_into IS NULL
           AND id NOT IN (SELECT DISTINCT person_id FROM face_samples)""")
    conn.execute(
        """DELETE FROM video_person WHERE person_id NOT IN
           (SELECT id FROM persons WHERE merged_into IS NULL)""")
    conn.commit()  # 清理立即落库：写事务不跨过下方的匹配/聚类写循环

    used_snaps = set()  # 已入库/已入审查的快照；其余预生成文件最后清理
    for c in clusters:
        feat, ts, q, box, img = c["feat"], c["ts"], c["q"], c["box"], c["img"]
        pid, sim, is_match = _match_person(conn, feat)
        if is_match:
            if sim >= auto_thr:
                # 高置信匹配：每视频每人只补 1 张最清晰样本，不塞糊脸
                if pid in matched:
                    rec = matched[pid]
                    rec[0], rec[1] = min(rec[0], ts), max(rec[1], ts)
                    rec[2] = max(rec[2], sim)
                    rec[3].append((feat, sim))
                elif _add_sample(conn, pid, rel, ts, img, box, q, feat, now,
                                 snap=c["snap"]):
                    used_snaps.add(c["snap"])
                    if _person_status(conn, pid) == "pending":
                        matched[pid] = [ts, ts, max(sim, 0.0), [(feat, sim)]]
            else:
                # 勉强匹配：不自动挂样本、不记关联，转人工复核把关。
                # 样本是身份的根基，宁可让用户点一次确认，也不挂错。
                c["review"] = True
        else:
            rel_pid, rel_sim = _match_pending_relaxed(conn, feat, thr)
            if rel_pid:  # 同一人不同角度 → 归并到已有待确认人员
                if _add_sample(conn, rel_pid, rel, ts, img, box, q, feat, now,
                               snap=c["snap"]):
                    used_snaps.add(c["snap"])
                    rec = matched.setdefault(rel_pid, [ts, ts, rel_sim, []])
                    rec[0], rec[1] = min(rec[0], ts), max(rec[1], ts)
                    rec[2] = max(rec[2], rel_sim)
                    rec[3].append((feat, rel_sim))
            elif known_cnt:
                c["review"] = True   # 库里有已知人员：人工确认，不自动建档
            else:  # 库里还没有已知人员：按簇自动建档（一簇=一人）
                pid = conn.execute(
                    "INSERT INTO persons(name,status,created_at,updated_at) VALUES(?,?,?,?)",
                    (f"待确认人员_{now}", "pending", now, now)).lastrowid
                _add_sample(conn, pid, rel, ts, img, box, q, feat, now, snap=c["snap"])
                used_snaps.add(c["snap"])
                matched[pid] = [ts, ts, sim if sim > 0 else 0.0, [(feat, max(sim, 0.0))]]

    # 视频级二次确认：单帧相似度可能随机碰线（糊脸/侧脸的特征噪声），
    # 把该人员相似度最高的前 3 帧特征求均值再与样本均值比对一次；
    # 只有一帧支持时要求更高置信（thr+0.06）才保留。不过线 → 取消关联。
    confirmed = {}
    for pid, (fs, ls, cf, feats) in matched.items():
        ok, sim2 = True, cf
        mem = _person_mean_emb(conn, pid)
        if mem is not None and feats:
            top = sorted(feats, key=lambda x: -x[1])[:3]
            mean = np.mean([f for f, _ in top], axis=0)
            if len(mem) == len(mean):
                denom = float(np.linalg.norm(mean) * np.linalg.norm(mem))
                sim2 = float(np.dot(mean, mem) / denom) if denom else 0.0
                ok = sim2 >= max(_SECOND_THR_MIN, thr * 0.88)
        if ok and len(feats) == 1 and cf < thr + 0.06:
            ok = False  # 单帧弱证据不可靠
        if ok:
            confirmed[pid] = (fs, ls, max(cf, sim2))

    new_reviews = 0
    for c in clusters:
        if not c["review"]:
            continue
        cands = _top_candidates(conn, c["feat"], briefs)
        if not cands:
            continue
        snap = c["snap"]  # 快照已在写事务外生成
        used_snaps.add(snap)
        conn.execute(
            """INSERT INTO face_reviews(video_rel,ts,snapshot,quality,embedding,
               candidates,status,created_at) VALUES(?,?,?,?,?,?,?,?)""",
            (rel, round(c["ts"], 2), snap, round(float(c["q"]), 3),
             c["feat"].astype(np.float32).tobytes(),
             json.dumps(cands, ensure_ascii=False), "pending", now))
        new_reviews += 1
    for pid, (fs, ls, cf) in confirmed.items():
        conn.execute(
            """INSERT INTO video_person(video_rel,person_id,confidence,match_type,
               first_seen,last_seen) VALUES(?,?,?,?,?,?)""",
            (rel, pid, round(cf, 4),
             "known" if _person_status(conn, pid) == "known" else "pending", fs, ls))
    # 重分析只清了自动产物，人工确认的样本（verified=1）仍在该视频：
    # 按样本补回关联，保证「确认过的录像」不因重分析而丢失
    for r in conn.execute(
            """SELECT person_id FROM face_samples
               WHERE video_rel=? AND verified=1 GROUP BY person_id""", (rel,)).fetchall():
        pid2 = r["person_id"]
        if not conn.execute(
                "SELECT 1 FROM video_person WHERE video_rel=? AND person_id=?",
                (rel, pid2)).fetchone():
            conn.execute(
                """INSERT INTO video_person(video_rel,person_id,confidence,match_type,
                   first_seen,last_seen) VALUES(?,?,1.0,'sample',0,0)""", (rel, pid2))

    pcount = len(confirmed)
    if pcount:
        cat = "MULTIPLE" if pcount > 1 else "UNKNOWN"
        known = [_person_status(conn, p) == "known" for p in confirmed]
        if all(known):
            cat = "KNOWN"
        elif any(known):
            cat = "MULTIPLE"
    elif person_hits or face_hits:
        cat = "UNCERTAIN"
    else:
        cat = "EMPTY"
    for _pid in touched_pids:  # 循环阶段只读不写，写锁集中在收尾短事务里
        conn.execute("UPDATE persons SET updated_at=? WHERE id=?", (now, _pid))
    conn.commit()
    for c in clusters:  # 清理预生成但未使用的快照文件
        if c["snap"] and c["snap"] not in used_snaps:
            try:
                os.remove(c["snap"])
            except OSError:
                pass
    _mark(rel, cat, pcount, face_hits, frames, "", duration or 0)
    if new_reviews:
        try:
            media.notify("info", "AI 人脸待确认",
                         f"{rel} 检测到 {new_reviews} 个不明确面孔，"
                         "请到「AI 识别 → 待确认面孔」确认归属", kind="ai")
        except Exception:
            pass
    conn.close()

    if cat == "EMPTY" and _conf("ai_recycle_empty", False):
        try:
            with LOCK:
                media.move_to_recycle(rel, "无人（AI 自动清理）")
            human_log(f"无人录像已移入回收站: {rel}")
        except Exception:
            pass
    human_log(f"分析完成 [{cat}]: {rel}")
    return cat


def _person_status(conn, pid):
    r = conn.execute("SELECT status FROM persons WHERE id=?", (pid,)).fetchone()
    return r["status"] if r else ""


def _add_sample(conn, pid, rel, ts, img, box, quality, feat, now, snap=None):
    """样本入库。snap 为预生成的快照路径（写事务外生成），None 则现场生成。"""
    if snap is None:
        snap = _save_face_snapshot(img, box) or ""
    conn.execute(
        """INSERT INTO face_samples(person_id,video_rel,ts,snapshot,quality,
           embedding,model_version,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (pid, rel, round(ts, 2), snap, round(float(quality), 3),
         feat.astype(np.float32).tobytes(), MODEL_TAG, now))
    return True


# ---------------- 模糊面孔人工确认 ----------------

def _person_briefs(conn):
    """全部人员简要信息：候选列表展示用。"""
    rows = conn.execute(
        """SELECT p.id, p.name, p.status,
             (SELECT s.id FROM face_samples s WHERE s.person_id=p.id ORDER BY s.id LIMIT 1) sid
           FROM persons p WHERE p.merged_into IS NULL""").fetchall()
    return {r["id"]: {"name": r["name"], "status": r["status"], "sample_id": r["sid"]}
            for r in rows}


def _top_candidates(conn, feat, briefs, n=4):
    """与面孔最相似的 n 个库内人员（已知优先展示）。"""
    sims = []
    for pid, emb, status in _known_embeddings(conn, include_pending=True):
        d = np.linalg.norm(feat) * np.linalg.norm(emb)
        if d:
            sims.append((float(np.dot(feat, emb) / d), pid, status))
    sims.sort(reverse=True)
    return [{"pid": pid, "sim": round(sim, 4), "status": status,
             "name": briefs.get(pid, {}).get("name", f"#{pid}"),
             "sample_id": briefs.get(pid, {}).get("sample_id")}
            for sim, pid, status in sims[:n]]


def _rm_review_snapshot(snap):
    """删除确认条目快照及其独享目录（.ai_faces/<ts>/face.jpg）。"""
    if not snap:
        return
    try:
        d = os.path.dirname(snap)
        if os.path.isfile(snap) and os.path.basename(d) and ".ai_faces" in d:
            os.remove(snap)
            if not os.listdir(d):
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


def reviews_list(status="pending"):
    conn = db()
    rows = conn.execute(
        """SELECT fr.id, fr.video_rel, fr.ts, fr.snapshot, fr.quality, fr.status,
                  fr.created_at, fr.resolved_at, fr.resolved_pid, fr.candidates,
                  v.category
           FROM face_reviews fr
           LEFT JOIN video_ai v ON v.rel = fr.video_rel
           WHERE fr.status=? ORDER BY fr.id DESC LIMIT 200""", (status,)).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        try:
            d["candidates"] = json.loads(d.get("candidates") or "[]")
        except Exception:
            d["candidates"] = []
        items.append(d)
    conn.close()
    return items


def reviews_pending_count():
    conn = db()
    n = conn.execute("SELECT COUNT(*) c FROM face_reviews WHERE status='pending'").fetchone()["c"]
    conn.close()
    return n


def review_snapshot_b64(rid):
    conn = db()
    r = conn.execute("SELECT snapshot FROM face_reviews WHERE id=?", (rid,)).fetchone()
    conn.close()
    p = r["snapshot"] if r else None
    if p and os.path.isfile(p):
        with open(p, "rb") as f:
            return base64.b64encode(f.read()).decode()
    return None


def resolve_review(rid, action="confirm", pid=None, name=None):
    """确认/忽略一个待确认面孔。确认时指定已有人员或新建人员。

    确认后：样本入库（verified=1）、关联到该录像、复核分类，条目标记已确认。
    """
    conn = db()
    try:
        r = conn.execute("SELECT * FROM face_reviews WHERE id=?", (rid,)).fetchone()
        if not r:
            raise ValueError("确认条目不存在")
        now = int(time.time())
        if action == "dismiss":
            _rm_review_snapshot(r["snapshot"])
            conn.execute("UPDATE face_reviews SET status='dismissed', resolved_at=? WHERE id=?",
                         (now, rid))
            conn.commit()
            return {"ok": True, "action": "dismissed"}
        if name and not pid:
            pid = conn.execute(
                "INSERT INTO persons(name,status,created_at,updated_at) VALUES(?,?,?,?)",
                (name, "known", now, now)).lastrowid
        if not pid:
            raise ValueError("请选择归属人员或填写新人员名称")
        if not conn.execute("SELECT 1 FROM persons WHERE id=? AND merged_into IS NULL",
                            (pid,)).fetchone():
            raise ValueError("目标人员不存在")
        feat = np.frombuffer(r["embedding"], dtype=np.float32) if r["embedding"] else None
        sim = 0.0
        if feat is not None:
            mean_emb = _person_mean_emb(conn, pid)
            if mean_emb is not None and len(feat) == len(mean_emb):
                d = np.linalg.norm(feat) * np.linalg.norm(mean_emb)
                sim = float(np.dot(feat, mean_emb) / d) if d else 0.0
            conn.execute(
                """INSERT INTO face_samples(person_id,video_rel,ts,snapshot,quality,
                   embedding,model_version,verified,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (pid, r["video_rel"], r["ts"], r["snapshot"] or "", r["quality"],
                 feat.astype(np.float32).tobytes(), MODEL_TAG, 1, now))
        if not conn.execute("SELECT 1 FROM video_person WHERE video_rel=? AND person_id=?",
                            (r["video_rel"], pid)).fetchone():
            conn.execute(
                """INSERT INTO video_person(video_rel,person_id,confidence,match_type,
                   first_seen,last_seen) VALUES(?,?,?,?,?,?)""",
                (r["video_rel"], pid, round(max(sim, 0.0), 4), "confirmed",
                 r["ts"], r["ts"]))
        conn.execute("UPDATE face_reviews SET status='confirmed', resolved_pid=?, resolved_at=? WHERE id=?",
                     (pid, now, rid))
        # 复核该录像分类：全部已知 → KNOWN，否则 MULTIPLE
        sts = [x["status"] for x in conn.execute(
            """SELECT p.status FROM video_person vp JOIN persons p ON p.id=vp.person_id
               WHERE vp.video_rel=? AND p.merged_into IS NULL""", (r["video_rel"],)).fetchall()]
        if sts:
            conn.execute("UPDATE video_ai SET category=? WHERE rel=?",
                         ("KNOWN" if all(s == "known" for s in sts) else "MULTIPLE",
                          r["video_rel"]))
        conn.commit()
        return {"ok": True, "action": "confirmed", "pid": pid, "sim": round(sim, 4)}
    finally:
        conn.close()


def _mark(rel, category, pcount, fcount, frames, error, duration):
    conn = db()
    conn.execute(
        """INSERT INTO video_ai(rel,category,person_count,face_count,frames,
           analyzed_at,error,duration) VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(rel) DO UPDATE SET category=?,person_count=?,face_count=?,
           frames=?,analyzed_at=?,error=?,duration=?""",
        (rel, category, pcount, fcount, frames, int(time.time()), error,
         duration, category, pcount, fcount, frames, int(time.time()), error, duration))
    conn.commit()
    conn.close()


# ---------------- 查询与操作 ----------------

def video_ai_map():
    conn = db()
    rows = conn.execute("SELECT rel, category, person_count, face_count, analyzed_at, error FROM video_ai").fetchall()
    conn.close()
    return {r["rel"]: dict(r) for r in rows}


def persons_list(status=None):
    conn = db()
    q = """SELECT p.*,
             (SELECT COUNT(*) FROM face_samples s WHERE s.person_id=p.id) samples,
             (SELECT s.id FROM face_samples s WHERE s.person_id=p.id ORDER BY s.id LIMIT 1) first_sample,
             (SELECT COUNT(DISTINCT vp.video_rel) FROM video_person vp WHERE vp.person_id=p.id) videos
           FROM persons p WHERE p.merged_into IS NULL"""
    args = ()
    if status:
        q += " AND p.status=?"
        args = (status,)
    q += " ORDER BY p.updated_at DESC"
    rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    conn.close()
    return rows


def samples_of(person_id):
    conn = db()
    rows = [dict(r) for r in conn.execute(
        "SELECT id, video_rel, ts, snapshot, quality, verified, created_at FROM face_samples "
        "WHERE person_id=? ORDER BY id DESC", (person_id,)).fetchall()]
    conn.close()
    return rows


def sample_snapshot_path(sample_id):
    conn = db()
    r = conn.execute("SELECT snapshot FROM face_samples WHERE id=?", (sample_id,)).fetchone()
    conn.close()
    return r["snapshot"] if r else None


def update_person(pid, name=None, status=None, note=None):
    """更新人员。改名与已有人员重名时自动合并到该人员（家庭场景同名视为同一人）。

    返回 {"ok": True} 或 {"ok": True, "merged_into": id, "name": name}。
    """
    if name:
        name = str(name).strip()
        conn = db()
        row = conn.execute(
            "SELECT id FROM persons WHERE name=? AND id!=? AND merged_into IS NULL",
            (name, pid)).fetchone()
        if row:
            # 重名不等于同一人：先校验人脸相似度，差异过大只改名不合并
            ea, eb = _person_mean_emb(conn, pid), _person_mean_emb(conn, row["id"])
            thr = max(0.38, float(_conf("ai_match_threshold", _MATCH_THR_DEFAULT)) * 0.85)
            sim = -1.0
            if ea is not None and eb is not None:
                denom = float(np.linalg.norm(ea) * np.linalg.norm(eb))
                sim = float(np.dot(ea, eb) / denom) if denom else -1.0
            conn.close()
            if ea is None or eb is None or sim >= thr:
                merge_person(pid, row["id"])
                return {"ok": True, "merged_into": row["id"], "name": name}
        else:
            conn.close()
    conn = db()
    fields, args = [], []
    for k, v in (("name", name), ("status", status), ("note", note)):
        if v is not None:
            fields.append(f"{k}=?")
            args.append(v)
    if fields:
        fields.append("updated_at=?")
        args.append(int(time.time()))
        args.append(pid)
        conn.execute(f"UPDATE persons SET {', '.join(fields)} WHERE id=?", args)
    conn.commit()
    conn.close()
    return {"ok": True}


def merge_person(src_id, dst_id):
    conn = db()
    now = int(time.time())
    conn.execute("UPDATE face_samples SET person_id=? WHERE person_id=?", (dst_id, src_id))
    conn.execute("UPDATE video_person SET person_id=? WHERE person_id=?", (dst_id, src_id))
    # 合并双方在同一录像可能都有关联记录：按 (video_rel, person_id) 去重，
    # 每组保留置信最高的一条，避免「关联录像」列表翻倍
    conn.execute(
        """DELETE FROM video_person WHERE id IN (
             SELECT a.id FROM video_person a JOIN video_person b
               ON a.video_rel=b.video_rel AND a.person_id=b.person_id
              WHERE a.id > b.id AND a.confidence <= b.confidence)""")
    conn.execute(
        """DELETE FROM video_person WHERE id IN (
             SELECT b.id FROM video_person a JOIN video_person b
               ON a.video_rel=b.video_rel AND a.person_id=b.person_id
              WHERE a.id > b.id AND a.confidence > b.confidence)""")
    s = conn.execute("SELECT name, note FROM persons WHERE id=?", (src_id,)).fetchone()
    d = conn.execute("SELECT name, note FROM persons WHERE id=?", (dst_id,)).fetchone()
    if s and d:
        note = (d["note"] or "")
        extra = f"; 合并自「{s['name']}」" + (f"({s['note']})" if s["note"] else "")
        conn.execute("UPDATE persons SET note=?, updated_at=? WHERE id=?",
                     (note + extra, now, dst_id))
    conn.execute("UPDATE persons SET status='merged', merged_into=?, updated_at=? WHERE id=?",
                 (dst_id, now, src_id))
    conn.commit()
    conn.close()


def _person_mean_emb(conn, pid):
    rows = conn.execute(
        "SELECT embedding FROM face_samples WHERE person_id=?", (pid,)).fetchall()
    embs = [np.frombuffer(r["embedding"], dtype=np.float32)
            for r in rows if r["embedding"]]
    return np.mean(embs, axis=0) if embs else None


def merge_same_names():
    """合并同名人员（保守策略）：样本均值向量相似度低于阈值时不合并，避免误合。

    返回 {"merged": [{src,dst,name}], "skipped": [...]}。
    """
    thr = max(0.40, float(_conf("ai_match_threshold", _MATCH_THR_DEFAULT)) * 0.92)
    conn = db()
    groups = conn.execute(
        """SELECT name, COUNT(*) n, MIN(id) keep FROM persons
           WHERE merged_into IS NULL GROUP BY name HAVING n > 1""").fetchall()
    conn.close()
    merged, skipped = [], []
    for g in groups:
        name, keep = g["name"], g["keep"]
        conn = db()
        others = [x["id"] for x in conn.execute(
            "SELECT id FROM persons WHERE name=? AND id!=? AND merged_into IS NULL",
            (name, keep)).fetchall()]
        conn.close()
        for oid in others:
            conn = db()
            ea, eb = _person_mean_emb(conn, keep), _person_mean_emb(conn, oid)
            conn.close()
            if ea is None or eb is None:
                ok = True  # 一方无样本，允许合并
            else:
                denom = np.linalg.norm(ea) * np.linalg.norm(eb)
                ok = (float(np.dot(ea, eb) / denom) if denom else -1.0) >= thr
            if ok:
                merge_person(oid, keep)
                merged.append({"src": oid, "dst": keep, "name": name})
            else:
                skipped.append({"src": oid, "dst": keep, "name": name})
    return {"merged": merged, "skipped": skipped}


def unlink_video_person(person_id, video_rel):
    """取消人员与录像的关联，并按剩余关联重算该录像分类。

    用于纠错：确认归属错了、或自动匹配挂错时，先解绑再处理样本。
    """
    conn = db()
    n = conn.execute("SELECT COUNT(*) c FROM video_person WHERE video_rel=? AND person_id=?",
                     (video_rel, person_id)).fetchone()["c"]
    if not n:
        conn.close()
        return False
    conn.execute("DELETE FROM video_person WHERE video_rel=? AND person_id=?",
                 (video_rel, person_id))
    sts = [x["status"] for x in conn.execute(
        """SELECT p.status FROM video_person vp JOIN persons p ON p.id=vp.person_id
           WHERE vp.video_rel=? AND p.merged_into IS NULL""", (video_rel,)).fetchall()]
    cat = "UNKNOWN"
    if sts:
        if all(s == "known" for s in sts):
            cat = "KNOWN"
        elif any(s == "known" for s in sts):
            cat = "MULTIPLE"
    conn.execute("UPDATE video_ai SET category=? WHERE rel=?", (cat, video_rel))
    conn.commit()
    conn.close()
    return True


def person_videos(person_id):
    """某人员关联的全部录像（含 AI 分类与缩略图信息）。"""
    from . import media
    conn = db()
    rels = [r["video_rel"] for r in conn.execute(
        "SELECT DISTINCT video_rel FROM video_person WHERE person_id=? ORDER BY video_rel DESC",
        (person_id,)).fetchall()]
    conn.close()
    aimap = video_ai_map()
    items = {x["rel"]: x for x in media.list_saved()}
    return [{**items[rel], "ai": aimap.get(rel)} for rel in rels if rel in items]


def video_persons_detail(rel):
    """某条录像识别到的人员及其面孔样本（供 AI 详情编辑）。"""
    conn = db()
    rows = conn.execute(
        """SELECT DISTINCT p.id, p.name, p.status, p.note,
             (SELECT s.id FROM face_samples s WHERE s.person_id=p.id ORDER BY s.id LIMIT 1) first_sample
           FROM video_person vp JOIN persons p ON p.id = vp.person_id
           WHERE vp.video_rel=? AND p.merged_into IS NULL""", (rel,)).fetchall()
    out = []
    for p in rows:
        samples = [dict(r) for r in conn.execute(
            "SELECT id, video_rel, ts, snapshot, quality FROM face_samples "
            "WHERE person_id=? AND video_rel=? ORDER BY id", (p["id"], rel)).fetchall()]
        if not samples:  # 该视频无专属样本时回退到该人员最近样本
            samples = [dict(r) for r in conn.execute(
                "SELECT id, video_rel, ts, snapshot, quality FROM face_samples "
                "WHERE person_id=? ORDER BY id DESC LIMIT 3", (p["id"],)).fetchall()]
        out.append({**dict(p), "samples": samples})
    conn.close()
    return {"items": out}


def delete_sample(sample_id):
    conn = db()
    r = conn.execute("SELECT snapshot, person_id, video_rel FROM face_samples WHERE id=?",
                     (sample_id,)).fetchone()
    conn.execute("DELETE FROM face_samples WHERE id=?", (sample_id,))
    pid = r["person_id"] if r else None
    if pid:
        left = conn.execute(
            "SELECT COUNT(*) c FROM face_samples WHERE person_id=?", (pid,)).fetchone()["c"]
        if left == 0:
            # 样本删光：关联已失去证据支撑，一并清理；待确认人员直接删除
            conn.execute("DELETE FROM video_person WHERE person_id=?", (pid,))
            st = conn.execute("SELECT status FROM persons WHERE id=?", (pid,)).fetchone()
            if st and st["status"] == "pending":
                conn.execute("DELETE FROM persons WHERE id=?", (pid,))
        elif r["video_rel"]:
            # 删的是误挂样本：该录像下此人若已无任何样本支撑，关联一并清理
            # （逐帧匹配的证据会在下次重分析时按当前人脸库重建）
            conn.execute(
                """DELETE FROM video_person WHERE person_id=? AND video_rel=?
                   AND video_rel NOT IN
                   (SELECT DISTINCT video_rel FROM face_samples WHERE person_id=?)""",
                (pid, r["video_rel"], pid))
    conn.commit()
    conn.close()
    if r and r["snapshot"] and os.path.isfile(r["snapshot"]):
        try:
            os.remove(r["snapshot"])
        except OSError:
            pass


def stats():
    conn = db()
    cats = dict(conn.execute(
        "SELECT category, COUNT(*) FROM video_ai GROUP BY category").fetchall())
    persons = dict(conn.execute(
        "SELECT status, COUNT(*) FROM persons WHERE merged_into IS NULL GROUP BY status").fetchall())
    conn.close()
    return {"videos": cats, "persons": persons}


# ---------------- 后台任务 ----------------

def _worker_loop():
    while True:
        # 暂停与 CPU 动态限载：低优先级运行，不影响 NAS 文件共享与其它容器
        if prog.is_paused("ai"):
            time.sleep(0.6)
            continue
        if not res.wait_capacity(lambda: prog.is_paused("ai")):
            time.sleep(0.6)
            continue
        rel = _work_q.get()
        try:
            if prog.is_cancelled(rel):
                prog.finish("ai", rel, "failed", "用户取消")
                continue
            b = _active_backend()
            prog.start("ai", rel, engine=b["label"], device=b["device"], stage="准备分析")

            def cb(stage, pct):
                prog.update("ai", rel, pct, stage=stage,
                            engine=b["label"], device=b["device"])

            cat = analyze_video(rel, progress_cb=cb)
            prog.finish("ai", rel, "done", f"分类 {cat}", b["label"], b["device"])
        except InterruptedError:
            prog.finish("ai", rel, "failed", "用户取消")
        except Exception as e:
            detail = f"{type(e).__name__}: {str(e)[:220]}"
            # 只有推理链路本身的错误（cv2/OpenVINO）才按 GPU 问题处理；
            # AttributeError 等代码级错误与 GPU 无关，不误报、不重置引擎
            gpu_related = isinstance(e, getattr(_cv2(), "error", ())) or \
                "openvino" in type(e).__module__.lower()
            if b.get("device") == "gpu" and gpu_related:
                res.record_issue("ai", "ai_gpu_runtime",
                                 "AI 推理运行中 GPU 调用异常，已自动刷新后端",
                                 f"后端 {b['label']} 分析 {rel} 时报错",
                                 detail=detail,
                                 hint="已自动刷新后端探测；若持续失败请检查 /dev/dri 或改用 CPU 后端",
                                 level="warning")
                ove.drop_engine()
                try:
                    _active_backend(refresh=True)
                except Exception:
                    pass
            prog.finish("ai", rel, "failed", detail[:180])
        finally:
            prog.clear_cancel(rel)
            _work_q.task_done()
            res.yield_cpu(0.2)


def enqueue(rel):
    init_db()
    sync_workers()
    rel = str(rel).replace("\\", "/")
    # 同一录像已在队列中时不重复排队
    if rel in _work_q.queue:
        return
    b = _active_backend()
    prog.register("ai", rel, engine=b["label"], device=b["device"])
    conn = db()
    conn.execute("""INSERT INTO video_ai(rel,category,person_count,face_count,frames,
                    analyzed_at,error,duration) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(rel) DO UPDATE SET analyzed_at=?""",
                 (rel, "QUEUED", 0, 0, 0, int(time.time()), "", 0, int(time.time())))
    conn.commit()
    conn.close()
    _work_q.put(rel)


def resume_queued():
    """服务启动时把上次未完成（QUEUED）的录像重新加入队列，避免永久排队。"""
    init_db()
    sync_workers()
    conn = db()
    rels = [r["rel"] for r in conn.execute(
        "SELECT rel FROM video_ai WHERE category='QUEUED' ORDER BY analyzed_at").fetchall()]
    conn.close()
    for rel in rels:
        enqueue(rel)
    return len(rels)


def queue_size():
    return _work_q.qsize()


def pending_count():
    s = prog.snapshot("ai")["ai"]["counts"]
    return s["running"] + s["queued"]


def snapshot_b64(sample_id):
    p = sample_snapshot_path(sample_id)
    if p and os.path.isfile(p):
        with open(p, "rb") as f:
            return base64.b64encode(f.read()).decode()
    return None
