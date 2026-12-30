"""OpenVINO GPU 推理引擎：YuNet 人脸检测 + SFace 特征提取。

针对 openvinotoolkit/openvino#36831（Gen11/Jasper Lake 核显上动态 shape 卷积模型
GPU 输出乱码的已知 bug，https://github.com/JanitorHead/openvino-36831-repro）：

1. 所有模型在编译 GPU 前 reshape 成静态 shape（检测 1x3x640x640，特征 1x3x112x112），
   官方复现证明静态 shape 下 GPU 与 CPU 结果完全一致（diff ≈ 1e-6）；
2. 探测（probe）时用同一输入分别跑 GPU 与 CPU 插件，输出一致才认定 GPU 可用，
   防止"设备在但结果是错的"这类静默错误；
3. 预处理与解码逻辑逐行对齐 OpenCV 官方实现
   （modules/objdetect/src/face_detect.cpp 与 face_recognize.cpp，4.x）：
   - YuNet: BGR 0-255、右/下补边到 640x640；score = sqrt(clamp(cls)*clamp(obj))；
     bbox = (c+dx)*stride / (r+dy)*stride / exp(dw)*stride / exp(dh)*stride；
     kps = (k+c)*stride / (k+r)*stride；NMS 与 cv::dnn::NMSBoxes 行为一致。
   - SFace: 对齐图 blobFromImage(scale=1, swapRB=true) → RGB 0-255 不归一化。
   对齐（alignCrop）仍使用 OpenCV CPU 实现，保证 GPU 特征与既有特征库同一空间。

模型路径与 OpenCV 后端共用同一份 ONNX（backend.ai.MODELS），无重复文件。
"""
import io
import json
import math
import os
import threading
import time

import numpy as np

_STRIDES = (8, 16, 32)
_DET_SIZE = 640      # 静态检测输入首选边长（letterbox/补边后）
_DET_SIZES = (640, 480, 320)  # 编译失败时逐级降档重试
_FEAT_SIZE = 112     # SFace 静态输入
_DET_IN_NAME = None  # 运行时从模型读取
_FP16_TOL = 0.10     # GPU(fp16) 与 CPU 输出最大绝对差容忍度（乱码 bug 差异远大于此）

_engine = None
_engine_lock = threading.Lock()
_tls = threading.local()  # 每线程独立 infer request


class OvError(RuntimeError):
    pass


def _compile_configs():
    """Gen11（Jasper Lake）等老架构上，默认 fp16 编译可能触发
    [GPU] ProgramBuilder build failed（IGC 老编译器对部分 fp16 kernel /
    Winograd 卷积不支持）。逐个尝试编译配置，成功的会被记住。"""
    cfgs = [("默认编译", None)]
    try:
        from openvino.properties import hint
        from openvino import Type
        # FP32 推理精度：避免老 IGC 编译 fp16 kernel 失败（Gen11 常见）
        cfgs.append(("FP32 精度", {hint.inference_precision: Type.f32}))
    except Exception:
        pass
    cfgs.append(("禁用 Winograd 卷积", {"GPU_DISABLE_WINOGRAD_CONVOLUTION": "YES"}))
    return cfgs


def _err_tail(e, limit=1400):
    """编译报错原样取尾部：OpenVINO 的 ProgramBuilder 异常消息通常以
    "Program build log: <OpenCL 编译日志>" 结尾，尾部正是定位关键。
    之前的按行过滤会把不含 error/[gpu] 的 build log 行丢掉。"""
    return str(e)[-limit:]


def _gpu_device_info(core, dev="GPU"):
    """GPU 插件实际看到的设备信息（用于编译失败时判断驱动枚举是否正确）。"""
    info = []
    try:
        from openvino.properties import device as devprops
    except Exception:
        devprops = None
    for label in ("full_name", "arch"):
        try:
            v = getattr(devprops, label, None) if devprops else None
            if v is not None:
                info.append(f"{label}={core.get_property(dev, v)}")
        except Exception:
            pass
    for prop in ("OPENCL_VERSION", "GPU_DEVICE_TOTAL_MEM_SIZE"):
        try:
            info.append(f"{prop}={core.get_property(dev, prop)}")
        except Exception:
            pass
    return "; ".join(info)


def _cache_dir():
    from .config import DATA_DIR
    d = os.path.join(DATA_DIR, ".ov_cache")
    os.makedirs(d, exist_ok=True)
    return d


def _blob_key(model_dir, yunet_file, sface_file, device):
    """编译缓存键：模型内容 + OpenVINO 版本 + 设备。任何一项变化都会重新编译。"""
    import hashlib
    h = hashlib.sha256()
    for f in (yunet_file, sface_file):
        p = os.path.join(model_dir, f)
        with open(p, "rb") as fh:
            h.update(fh.read(1 << 20))
        h.update(str(os.path.getsize(p)).encode())
    h.update((ov_installed()[1] or "?").encode())
    h.update(device.encode())
    return h.hexdigest()[:16]


def _compile_pair_removed():
    """编译逻辑已内联至 OvEngine.__init__（含 blob 缓存导入/导出）。"""


def ov_installed():
    """openvino 包是否可用（不触发 GPU 初始化）。"""
    try:
        import openvino as ov  # noqa: F401
        return True, getattr(ov, "__version__", "")
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:160]}"


def available():
    """静态前提检查：openvino 已安装 + 两个模型文件存在。返回 (ok, 原因)。"""
    ok, ver = ov_installed()
    if not ok:
        return False, f"未安装 openvino 运行库：{ver}"
    from . import ai as _ai  # 循环引用延迟到函数内
    for key in ("yunet", "arcface"):
        p = os.path.join(_ai.MODEL_DIR, _ai.MODELS[key]["file"])
        if not os.path.isfile(p):
            return False, f"缺少模型文件 {os.path.basename(p)}"
    return True, ver


class OvEngine:
    """一次编译、多线程复用的 OpenVINO 推理引擎。"""

    def __init__(self, model_dir, yunet_file, sface_file, device="GPU", feat_mode="sface"):
        """feat_mode: "sface"（OpenCV Zoo，RGB 0-255 不归一化）或
        "arcface"（insightface，RGB (x-127.5)/127.5）。对齐模板两者一致。"""
        import openvino as ov
        self.device = device
        self.feat_mode = feat_mode
        self.ov_version = getattr(ov, "__version__", "")
        core = ov.Core()
        try:
            avail = core.get_available_devices()
        except Exception:
            avail = []
        if device.upper() not in [d.upper() for d in avail]:
            raise OvError(f"OpenVINO 未发现 {device} 设备（可用: {', '.join(avail) or '无'}）")
        self.devices = avail

        self.yunet_src = core.read_model(os.path.join(model_dir, yunet_file))
        self.sface_src = core.read_model(os.path.join(model_dir, sface_file))
        self.sface_src.reshape({self.sface_src.inputs[0].any_name:
                                [1, 3, _FEAT_SIZE, _FEAT_SIZE]})
        t0 = time.perf_counter()
        self.compile_tries = []
        self.from_cache = False
        self.det_size = _DET_SIZE
        key = _blob_key(model_dir, yunet_file, sface_file, device)
        cache_dir = _cache_dir()
        cfgs = _compile_configs()
        yunet_gpu = sface_gpu = None
        chosen_cfg = None
        for idx, (name, cfg) in enumerate(cfgs):
            tag = os.path.join(cache_dir, f"{key}_cfg{idx}")
            yb, sb = tag + "_yunet.blob", tag + "_sface.blob"
            # 1) 已有编译缓存 → 直接导入，跳过 ProgramBuilder 编译（毫秒级启动）
            if os.path.isfile(yb) and os.path.isfile(sb):
                try:
                    with open(yb, "rb") as f:
                        yunet_gpu = core.import_model(f.read(), device)
                    with open(sb, "rb") as f:
                        sface_gpu = core.import_model(f.read(), device)
                    chosen_cfg = f"{name}（编译缓存）"
                    self.from_cache = True
                    # blob 是按某个检测尺寸编译的，导入时必须恢复同一尺寸
                    try:
                        with open(tag + "_meta.json", encoding="utf-8") as mf:
                            self.det_size = int(json.load(mf).get("det_size") or _DET_SIZE)
                    except Exception:
                        self.det_size = _DET_SIZE  # 旧版缓存（v2.4.8 前）固定 640
                    self.compile_tries.append(
                        f"{name}: blob 缓存导入成功（检测输入 {self.det_size}）")
                    break
                except Exception as e:
                    self.compile_tries.append(
                        f"{name}: blob 缓存导入失败({type(e).__name__})，改现场编译")
                    try:
                        os.remove(yb)
                        os.remove(sb)
                    except OSError:
                        pass
            # 2) 现场编译；检测输入尺寸逐级降档（640→480→320）——Gen11 老 IGC
            #    对大输入的卷积编译可能失败，小尺寸通常能过（代价是检测精度略降）。
            #    成功后导出 blob 供下次免编译启动。
            for det_size in _DET_SIZES:
                self.yunet_src.reshape({self.yunet_src.inputs[0].any_name:
                                        [1, 3, det_size, det_size]})
                try:
                    if cfg:
                        yunet_gpu = core.compile_model(self.yunet_src, device, cfg)
                        sface_gpu = core.compile_model(self.sface_src, device, cfg)
                    else:
                        yunet_gpu = core.compile_model(self.yunet_src, device)
                        sface_gpu = core.compile_model(self.sface_src, device)
                    chosen_cfg = f"{name}（检测输入 {det_size}）"
                    self.det_size = det_size
                    self.compile_tries.append(f"{name}@{det_size}: 成功")
                    for obj, path in ((yunet_gpu, yb), (sface_gpu, sb)):
                        try:
                            buf = io.BytesIO()
                            obj.export_model(buf)
                            with open(path, "wb") as f:
                                f.write(buf.getvalue())
                        except Exception:
                            pass  # 导出失败不影响使用，只是下次要重编译
                    try:
                        with open(tag + "_meta.json", "w", encoding="utf-8") as mf:
                            json.dump({"det_size": det_size, "config": name}, mf)
                    except Exception:
                        pass
                    break
                except Exception as e:
                    self.compile_tries.append(f"{name}@{det_size}: {_err_tail(e, 500)}")
            if yunet_gpu is not None:
                break
        if yunet_gpu is None:
            try:
                devinfo = _gpu_device_info(core, device)
            except Exception:
                devinfo = ""
            raise OvError("GPU 编译全部失败（" + device
                          + (f"；设备: {devinfo}" if devinfo else "")
                          + "）。各配置报错："
                          + " ◆ ".join(self.compile_tries))
        self.yunet_gpu, self.sface_gpu = yunet_gpu, sface_gpu
        self.compile_config = chosen_cfg
        self.compile_ms = round((time.perf_counter() - t0) * 1000, 1)
        # CPU 插件编译仅用于交叉校验（惰性）
        self._cpu_pair = None

        self._yunet_in = self.yunet_gpu.inputs[0].any_name
        self._sface_in = self.sface_gpu.inputs[0].any_name
        self._yunet_outs = [o.any_name for o in self.yunet_gpu.outputs]
        self._sface_out = self.sface_gpu.outputs[0].any_name

    # ---------- infer request 管理 ----------
    def _req(self, model):
        cache = getattr(_tls, "reqs", None)
        if cache is None:
            cache = _tls.reqs = {}
        r = cache.get(id(model))
        if r is None:
            r = model.create_infer_request()
            cache[id(model)] = r
        return r

    def _cpu_models(self):
        if self._cpu_pair is None:
            import openvino as ov
            core = ov.Core()
            self._cpu_pair = (core.compile_model(self.yunet_src, "CPU"),
                              core.compile_model(self.sface_src, "CPU"))
        return self._cpu_pair

    # ---------- 预处理（对齐 OpenCV 官方实现） ----------
    def _prep_detect(self, img):
        """BGR uint8 图 → 右/下补边到 det_size×det_size → NCHW float32（BGR，0-255，
        不归一化）。等价 cv::dnn::blobFromImage(pad_image) 默认参数 + padWithDivisor。
        超出边长（竖屏视频等）先等比缩小再补边，返回缩放系数用于坐标还原。
        """
        det_size = self.det_size
        h, w = img.shape[:2]
        scale = 1.0
        if h > det_size or w > det_size:
            scale = det_size / max(h, w)
            img = _resize(img, int(round(w * scale)), int(round(h * scale)))
            h, w = img.shape[:2]
        pad = np.zeros((det_size, det_size, 3), dtype=np.float32)
        pad[:h, :w] = img
        blob = pad.transpose(2, 0, 1)[None]  # NCHW
        return np.ascontiguousarray(blob), scale

    @staticmethod
    def _prep_feat(aligned, feat_mode="sface"):
        """112x112 BGR 对齐图 → NCHW float32。
        sface: RGB 0-255 不归一化（blobFromImage swapRB=true, scale=1）；
        arcface: RGB (x-127.5)/127.5（insightface 标准预处理）。"""
        b = aligned.astype(np.float32).transpose(2, 0, 1)[None]  # (1,3,H,W) BGR
        b = b[:, ::-1, :, :]  # BGR → RGB
        if feat_mode == "arcface":
            b = (b - 127.5) / 127.5
        return np.ascontiguousarray(b)

    # ---------- YuNet 解码（对齐 face_detect.cpp postProcess） ----------
    def _decode(self, outs, score_thr, nms_thr, top_k):
        det_w = self.det_size
        faces = []
        for i, s in enumerate(_STRIDES):
            cols = det_w // s
            rows = det_w // s
            try:
                cls = np.asarray(outs[self._yunet_outs[i]])
                obj = np.asarray(outs[self._yunet_outs[i + 3]])
                bbox = np.asarray(outs[self._yunet_outs[i + 6]])
                kps = np.asarray(outs[self._yunet_outs[i + 9]])
            except (KeyError, IndexError):
                # 输出名缺失时按 C++ 请求顺序的兜底（位置序）
                order = list(outs.values()) if isinstance(outs, dict) else outs
                cls, obj = np.asarray(order[i]), np.asarray(order[i + 3])
                bbox, kps = np.asarray(order[i + 6]), np.asarray(order[i + 9])
            cls = cls.reshape(rows * cols)
            obj = obj.reshape(rows * cols)
            bbox = bbox.reshape(rows * cols, 4)
            kps = kps.reshape(rows * cols, 10)
            score = np.sqrt(np.clip(cls, 0.0, 1.0) * np.clip(obj, 0.0, 1.0))
            idxs = np.nonzero(score >= score_thr)[0]
            if not len(idxs):
                continue
            b = bbox[idxs]
            r_, c_ = np.divmod(idxs, cols)
            cx = (c_ + b[:, 0]) * s
            cy = (r_ + b[:, 1]) * s
            bw = np.exp(b[:, 2]) * s
            bh = np.exp(b[:, 3]) * s
            k = kps[idxs].reshape(-1, 5, 2)
            kx = (k[:, :, 0] + c_[:, None]) * s
            ky = (k[:, :, 1] + r_[:, None]) * s
            row = np.concatenate([
                (cx - bw / 2)[:, None], (cy - bh / 2)[:, None],
                bw[:, None], bh[:, None],
                np.stack([kx, ky], axis=2).reshape(len(idxs), 10),
                score[idxs][:, None]], axis=1)
            faces.append(row)
        if not faces:
            return np.zeros((0, 15), dtype=np.float32)
        faces = np.concatenate(faces, axis=0)
        # cv::dnn::NMSBoxes：框取整，按分数降序贪心保留，IoU>nms_thr 抑制
        boxes = faces[:, :4].astype(np.int64)  # x1,y1,w,h（Rect2i 截断语义）
        scores = faces[:, 14]
        order = np.argsort(-scores)[: max(1, top_k)]
        keep = []
        for oi in order:
            bx, by, bw_, bh_ = boxes[oi]
            if bw_ <= 0 or bh_ <= 0:
                continue
            ok_keep = True
            for ki in keep:
                kx, ky, kw, kh = boxes[ki]
                ix = max(0, min(bx + bw_, kx + kw) - max(bx, kx))
                iy = max(0, min(by + bh_, ky + kh) - max(by, ky))
                inter = ix * iy
                iou = inter / float(bw_ * bh_ + kw * kh - inter or 1.0)
                if iou > nms_thr:
                    ok_keep = False
                    break
            if ok_keep:
                keep.append(oi)
        if not keep:
            return np.zeros((0, 15), dtype=np.float32)
        return faces[np.sort(keep)].astype(np.float32)

    # ---------- 对外接口 ----------
    def detect(self, img, score_thr=0.6, nms_thr=0.3, top_k=5000):
        """BGR uint8 图 → Nx15 检测结果（与 cv2.FaceDetectorYN.detect 输出同构）。"""
        blob, scale = self._prep_detect(img)
        req = self._req(self.yunet_gpu)
        outs = req.infer({self._yunet_in: blob})
        faces = self._decode(outs, score_thr, nms_thr, top_k)
        if scale != 1.0 and len(faces):
            faces[:, :14] /= scale  # 坐标映射回原图（含关键点）
        return faces

    def feature(self, aligned):
        """112x112 BGR 对齐图 → 特征向量（SFace 128 维 / ArcFace 512 维）。"""
        blob = self._prep_feat(aligned, self.feat_mode)
        req = self._req(self.sface_gpu)
        out = req.infer({self._sface_in: blob})[self._sface_out]
        return np.asarray(out, dtype=np.float32).flatten()

    # ---------- 探测：GPU 输出必须与 CPU 一致 ----------
    def probe(self):
        """真实推理实测。返回 (ok, info, reasons)。

        - YuNet：同一随机纹理输入，GPU 与 CPU 插件 12 路输出最大绝对差 < 容忍度；
        - SFace：GPU 特征与 OpenCV CPU SFace 特征余弦相似度 >= 0.99（同时校验
          预处理正确性与 #36831 乱码 bug）。
        """
        reasons = []
        info = {"device": self.device, "ov_version": self.ov_version,
                "devices": self.devices, "compile_ms": self.compile_ms,
                "det_size": self.det_size}
        rng = np.random.RandomState(20261230)
        # 1) YuNet GPU vs OpenVINO CPU（原始输出逐项对比）
        blob = rng.randint(0, 256, (1, 3, self.det_size, self.det_size)).astype(np.float32)
        req_g = self._req(self.yunet_gpu)
        req_c = self._req(self._cpu_models()[0])
        out_g = req_g.infer({self._yunet_in: blob})
        out_c = req_c.infer({self._yunet_in: blob})
        max_diff = 0.0
        for name in self._yunet_outs:
            a, b = np.asarray(out_g[name], dtype=np.float64), np.asarray(out_c[name], dtype=np.float64)
            if a.shape != b.shape:
                reasons.append(f"YuNet 输出 {name} 形状不一致 GPU{a.shape} CPU{b.shape}")
                continue
            d = float(np.max(np.abs(a - b))) if a.size else 0.0
            if not np.isfinite(a).all() or not np.isfinite(b).all():
                reasons.append(f"YuNet 输出 {name} 存在非有限值（乱码特征）")
            max_diff = max(max_diff, d)
        info["yunet_gpu_cpu_max_diff"] = round(max_diff, 5)
        if max_diff > _FP16_TOL:
            reasons.append(f"YuNet GPU/CPU 输出差异 {max_diff:.4f} 超限（疑似 #36831 乱码）")
        # 2) 特征模型 GPU vs CPU（端到端特征一致）
        #    sface 模式额外与 OpenCV CPU 实现对照（校验预处理正确性）；
        #    arcface 模式与 OpenVINO CPU 对照（OpenCV 不支持 ArcFace）。
        img = rng.randint(0, 256, (_FEAT_SIZE, _FEAT_SIZE, 3), dtype=np.uint8)
        feat_g = self.feature(img)
        if self.feat_mode == "sface":
            import cv2
            sf = cv2.FaceRecognizerSF.create(
                os.path.join(self.model_dir, self.sface_file), "", 0, 0)  # CPU
            feat_c = np.array(sf.feature(img), dtype=np.float32).flatten()
            tag = "SFace"
        else:
            req_c = self._req(self._cpu_models()[1])
            feat_c = np.asarray(req_c.infer(
                {self._sface_in: self._prep_feat(img, "arcface")})[self._sface_out],
                dtype=np.float32).flatten()
            tag = "ArcFace"
        denom = float(np.linalg.norm(feat_g) * np.linalg.norm(feat_c))
        sim = float(np.dot(feat_g, feat_c) / denom) if denom else -1.0
        info["feat_cosine"] = round(sim, 5)
        info["feat_norm"] = round(float(np.linalg.norm(feat_g)), 4)
        if not np.isfinite(feat_g).all() or np.max(np.abs(feat_g)) > 100:
            reasons.append(f"{tag} GPU 特征存在异常值（疑似 #36831 乱码）")
        elif sim < 0.99:
            reasons.append(f"{tag} GPU/CPU 特征余弦相似度 {sim:.4f} < 0.99")
        if reasons:
            return False, info, reasons
        info["yunet_score_note"] = "静态 shape + GPU/CPU 交叉校验通过"
        return True, info, []

    def close(self):
        pass


def _resize(img, w, h):
    import cv2
    return cv2.resize(img, (max(1, w), max(1, h)), interpolation=cv2.INTER_AREA)


def get_engine(model_dir, yunet_file, sface_file, refresh=False, feat_mode="sface"):
    """获取（并缓存）已编译引擎；refresh=True 时强制重建。
    sface_file 参数即特征模型文件（可为 SFace 或 ArcFace onnx）。"""
    global _engine
    with _engine_lock:
        if _engine is not None and not refresh:
            return _engine
        if refresh and _engine is not None:
            try:
                _engine.close()
            except Exception:
                pass
            _engine = None
        eng = OvEngine(model_dir, yunet_file, sface_file, device="GPU",
                       feat_mode=feat_mode)
        eng.model_dir = model_dir
        eng.sface_file = sface_file
        ok, info, reasons = eng.probe()
        if not ok:
            raise OvError("；".join(reasons) or "OpenVINO GPU 探测失败")
        info["compile_config"] = getattr(eng, "compile_config", "")
        info["compile_tries"] = getattr(eng, "compile_tries", [])
        eng.probe_info = info
        _engine = eng
        return _engine


def drop_engine():
    """配置/模型变更或运行异常后丢弃缓存引擎，下次调用重新编译与探测。"""
    global _engine
    with _engine_lock:
        if _engine is not None:
            try:
                _engine.close()
            except Exception:
                pass
            _engine = None


def probe_report(model_dir, yunet_file, sface_file, feat_mode="sface"):
    """独立探测（不缓存），返回 (ok, info, reasons)；供状态接口调用。"""
    try:
        eng = OvEngine(model_dir, yunet_file, sface_file, device="GPU",
                       feat_mode=feat_mode)
        eng.model_dir = model_dir
        eng.sface_file = sface_file
        return eng.probe()
    except Exception as e:
        return False, {"ov_version": ov_installed()[1]}, [f"{type(e).__name__}: {str(e)[:200]}"]
