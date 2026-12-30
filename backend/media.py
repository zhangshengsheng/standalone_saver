"""录像媒体服务：视频元数据、缩略图、回收站、存储统计、通知、分享与日志。"""
import glob
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse

from .config import CONF, LOCK, runtime_load, runtime_save
from . import resources as res

META_NAME = ".meta.json"
THUMB_SUBDIR = ".thumbs"
RECYCLE_DIRNAME = "recycle_bin"
TRANSCODE_DIRNAME = ".transcode"
VIDEO_EXTS = (".mp4", ".ts")
TRANSCODE_LOCK = threading.Lock()

EVENT_LABELS = {
    "doorbell": "门铃呼叫", "ring": "门铃呼叫", "door_bell": "门铃呼叫",
    "motion": "人体检测", "human": "人体检测", "person": "人体检测", "pir": "人体检测",
    "unlock": "开门事件", "open": "开门事件",
    "lock": "关门事件", "close": "关门事件",
    "alarm": "异常告警", "tamper": "防撬告警", "forced": "异常开锁",
    "low_battery": "低电量", "offline": "设备离线", "online": "设备上线",
    "record": "录像", "video": "录像",
}


# ---------------- 基础工具 ----------------

def fmt_dt(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""


def parse_name_ts(name):
    """lock_20261202_194331.mp4 → 时间戳（秒）；解析不到返回 None。"""
    m = re.search(r"(\d{8})[_-](\d{6})", name)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"))
    except Exception:
        return None


def safe_join(rel):
    root = os.path.abspath(CONF["save_dir"])
    p = os.path.abspath(os.path.join(root, rel.replace("\\", "/")))
    if os.path.commonpath([root, p]) != root:
        raise ValueError("非法路径")
    return p


def probe_duration(path):
    ff = shutil.which("ffprobe")
    if not ff:
        return None
    try:
        r = subprocess.run([ff, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", path],
                           capture_output=True, text=True, timeout=25)
        if r.returncode == 0 and r.stdout.strip():
            return round(float(r.stdout.strip()), 2)
    except Exception:
        pass
    return None


class PlaybackError(Exception):
    """录像无法在浏览器直接播放且转码失败。"""


def probe_stream(path):
    """一次探测视频编码、像素格式与容器格式；失败返回 (None, None, None)。"""
    ff = shutil.which("ffprobe")
    if not ff:
        return None, None, None
    try:
        r = subprocess.run([ff, "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=codec_name,pix_fmt:format=format_name",
                            "-of", "json", path],
                           capture_output=True, text=True, timeout=25)
        if r.returncode != 0:
            return None, None, None
        d = json.loads(r.stdout or "{}")
        s = (d.get("streams") or [{}])[0]
        return (str(s.get("codec_name") or "").lower() or None,
                str(s.get("pix_fmt") or "").lower() or None,
                (d.get("format") or {}).get("format_name") or None)
    except Exception:
        return None, None, None


def probe_codec(path):
    """探测视频编码（h264 / hevc / ...）；失败返回 None。"""
    return probe_stream(path)[0]


def browser_playable(path, info=None):
    """浏览器 <video> 能否直接播放：H.264 + 8bit 4:2:0 + MP4 容器。"""
    codec, pix_fmt, fmt = info if info is not None else probe_stream(path)
    if os.path.splitext(path)[1].lower() != ".mp4" or codec != "h264":
        return False
    if pix_fmt and pix_fmt not in ("yuv420p", "yuvj420p"):
        return False
    if fmt and "mp4" not in str(fmt).split(","):
        return False
    return True


def needs_transcode(rel_or_path):
    """该录像是否需要转换后才能被浏览器播放。"""
    p = rel_or_path if os.path.isabs(rel_or_path) else safe_join(rel_or_path)
    return not browser_playable(p)


_HW_ENCODER = None          # 缓存探测到的编码器名
_HW_BLACKLIST = set()       # 实测不可用的硬件编码器，避免反复踩坑
_LAST_PROBE = 0.0           # 上次硬件探测时间（失败时冷却，避免反复刷屏）
_TRANSCODE_SEM = None       # 转码并发槽位（配置可变）
_SEM_VALUE = 0


def _transcode_mode():
    m = str(CONF.get("transcode_mode") or "auto").lower()
    return "cpu" if m == "software" else m   # 兼容旧配置值 software


def _encoder_threads():
    try:
        return max(1, min(16, int(CONF.get("transcode_cpu_threads") or 2)))
    except (TypeError, ValueError):
        return 2


def _thread_args():
    n = _encoder_threads()
    return ["-threads", str(n), "-filter_threads", str(n)]


def sync_workers():
    """系统设置保存后调用，即时调整转码并发数。"""
    global _TRANSCODE_SEM, _SEM_VALUE
    with TRANSCODE_LOCK:
        try:
            n = max(1, min(8, int(CONF.get("transcode_workers") or 2)))
        except (TypeError, ValueError):
            n = 2
        if _TRANSCODE_SEM is None or n != _SEM_VALUE:
            _TRANSCODE_SEM = threading.Semaphore(n)
            _SEM_VALUE = n


def _sem():
    sync_workers()
    return _TRANSCODE_SEM


def encoder_device(name=None):
    """返回编码器运行所在设备：gpu / cpu。"""
    name = name or pick_encoder()
    return "gpu" if name in ("h264_vaapi", "h264_qsv") else "cpu"


def engine_status():
    """当前转码引擎与 CPU/GPU 分工状态（含 GPU 异常详情）。"""
    enc = pick_encoder()
    mode = _transcode_mode()
    return {
        "mode": mode,
        "encoder": enc,
        "device": encoder_device(enc),
        "fallback": mode == "gpu" and encoder_device(enc) == "cpu",
        "workers": max(1, min(8, int(CONF.get("transcode_workers") or 2))),
        "cpu_threads": _encoder_threads(),
        "devices": res.gpu_devices(),
        "issues": res.issues("transcode"),
    }


# 硬件编码器的专属 ffmpeg 参数（各自独立，互不影响）：
#   - VAAPI 需先初始化 DRM 硬件设备，并把软件帧上传到显存（hwupload），
#     输出已是显存帧，不能再强制 -pix_fmt yuv420p
#   - QSV 由 oneVPL 运行时自动发现设备，无需额外参数
_HW_PRE_ARGS = {
    "h264_vaapi": ["-vaapi_device", "/dev/dri/renderD128"],
}
_HW_IN_ARGS = {
    "h264_vaapi": ["-vf", "format=nv12,hwupload"],
}
_HW_NO_PIXFMT = {"h264_vaapi"}
_HW_NEED = {
    "h264_vaapi": "需映射 /dev/dri 且镜像内置 intel-media-va-driver（iHD 驱动）",
    "h264_qsv": "需映射 /dev/dri 且镜像内置 libmfx-gen1.2 / libvpl2（oneVPL 运行时）",
}


def _hw_encoder_candidates():
    """Intel 核显硬件编码器，按验证优先级：VAAPI → QSV。

    二者状态独立：VAAPI 失败不阻断 QSV 测试，QSV 失败也不影响 VAAPI。
    """
    return (
        ("h264_vaapi", ["-c:v", "h264_vaapi", "-qp", "23"]),
        ("h264_qsv", ["-c:v", "h264_qsv", "-global_quality", "23"]),
    )


def _encoder_args(name):
    for k, args in (("libx264", ["-c:v", "libx264", "-preset", "fast", "-crf", "23"]),) + _hw_encoder_candidates():
        if k == name:
            return args
    return ["-c:v", "libx264", "-preset", "fast", "-crf", "23"]


def pick_encoder(refresh=False):
    """按 transcode_mode 选择编码器：auto 优先 GPU，gpu 仅硬件，cpu 仅 libx264。

    不仅看 ffmpeg -encoders 是否编译支持，还会用极短测试片实测驱动是否真的可用。
    任何 GPU 调用失败都会记录具体原因、输出日志并推送告警。
    """
    global _HW_ENCODER, _LAST_PROBE
    mode = _transcode_mode()
    if mode == "cpu":
        return "libx264"
    if _HW_ENCODER is not None and not refresh:
        if not (mode == "gpu" and encoder_device(_HW_ENCODER) == "cpu"):
            return _HW_ENCODER
        if time.time() - _LAST_PROBE < 60:
            return _HW_ENCODER
        _HW_ENCODER = None
    _LAST_PROBE = time.time()

    res.diagnose_devices()
    failures = []
    ff = shutil.which("ffmpeg")
    if not ff:
        reason = "未找到 ffmpeg，无法进行任何硬件或软件转码"
        res.check("transcode", "ffmpeg", "error", reason, "请在镜像中安装 ffmpeg")
        res.record_issue("transcode", "ffmpeg_missing", "转码引擎异常", reason,
                         hint="请确认镜像构建成功且 PATH 中包含 ffmpeg", level="error")
        _HW_ENCODER = "libx264"
        return "libx264"
    res.check("transcode", "ffmpeg", "ok", ff)

    try:
        encs = subprocess.run([ff, "-hide_banner", "-encoders"],
                              capture_output=True, text=True, timeout=15).stdout or ""
    except Exception as e:
        encs = ""
        res.check("transcode", "ffmpeg -encoders", "error", str(e)[:200])

    for name, args in _hw_encoder_candidates():
        need = _HW_NEED.get(name, "Intel /dev/dri/renderD*（docker-compose 取消 /dev/dri 映射注释）")
        has_dev = bool(glob.glob("/dev/dri/renderD*"))
        if not has_dev:
            reason = f"{name} 缺少设备节点"
            failures.append((name, reason, need))
            res.check("transcode", name, "warn", reason, need)
            continue
        if name not in encs:
            reason = f"{name} 未被当前 ffmpeg 编译支持"
            failures.append((name, reason, "需使用包含硬件编码器的 ffmpeg 构建"))
            res.check("transcode", name, "warn", reason)
            continue
        if name in _HW_BLACKLIST and not refresh:
            failures.append((name, "运行期实测失败，已临时拉黑", "查看上方转码失败详情"))
            continue
        # 实测短编码：只有真实编码成功才认定该后端可用（驱动存在 ≠ 编码可用）
        if name in _HW_PRE_ARGS:
            probe = [ff, "-hide_banner", "-loglevel", "error", *_HW_PRE_ARGS[name],
                     "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10:duration=0.3",
                     *_HW_IN_ARGS[name], *args, "-frames:v", "30", "-f", "null", "-"]
        else:
            probe = [ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                     "-i", "testsrc2=size=320x240:rate=10:duration=0.3",
                     *args, "-pix_fmt", "yuv420p", "-f", "null", "-"]
        try:
            r = subprocess.run(probe, capture_output=True, text=True,
                               errors="replace", timeout=20)
            if r.returncode == 0:
                res.check("transcode", name, "ok", "短片实测编码成功")
                res.resolve_issue(f"transcode_hw_{name}")
                res.resolve_issue("transcode_gpu_unavailable")
                _HW_ENCODER = name
                return name
            detail = _ffmpeg_error_detail(r.stderr)
            reason = f"{name} 实测编码失败（退出码 {r.returncode}）"
            failures.append((name, reason, detail))
            res.check("transcode", name, "error", reason + "：" + detail, need)
            _HW_BLACKLIST.add(name)
        except Exception as e:
            reason = f"{name} 探测异常：{type(e).__name__}: {str(e)[:160]}"
            failures.append((name, reason, need))
            res.check("transcode", name, "error", reason, need)
            _HW_BLACKLIST.add(name)

    _HW_ENCODER = "libx264"
    if mode == "gpu":
        reasons = "；".join(f"{n}: {r} {d}".strip() for n, r, d in failures) or "无可用硬件编码器"
        hint = "；".join(dict.fromkeys(d for _, _, d in failures if d)) or \
               "请确认设备节点已映射且驱动正常；可临时切回「自动」或「软件编码」"
        res.record_issue("transcode", "transcode_gpu_unavailable",
                         "GPU 转码调用失败，未启用硬件编码",
                         "已指定 GPU 编码模式，但硬件编码器均不可用",
                         detail=reasons[:400], hint=hint[:300], level="error")
    elif failures and res.gpu_devices().get("has_render_node"):
        reasons = "；".join(f"{n}: {r} {d}".strip() for n, r, d in failures)
        res.record_issue("transcode", "transcode_gpu_unavailable",
                         "GPU 转码不可用，已回退 CPU（libx264）",
                         "检测到 GPU 设备但硬件编码器实测失败",
                         detail=reasons[:400],
                         hint="请检查设备映射/驱动；转码仍可正常进行，只是速度较慢")
    else:
        res.resolve_issue("transcode_gpu_unavailable")
    return "libx264"


def _ffmpeg_transcode_cmd(src, dst, encoder=None):
    enc = encoder or pick_encoder()
    ff = shutil.which("ffmpeg")
    cmd = [ff, "-y", "-nostats", "-progress", "pipe:1",
           "-err_detect", "ignore_err",   # 容忍损坏的 NAL 单元，尽力解出可用画面
           "-fflags", "+genpts+discardcorrupt"]
    cmd += _HW_PRE_ARGS.get(enc, [])       # VAAPI 等需在 -i 前初始化硬件设备
    cmd += ["-i", src]
    cmd += _HW_IN_ARGS.get(enc, [])        # VAAPI 需 format=nv12,hwupload 上显存
    cmd += _encoder_args(enc)
    if enc in _HW_NO_PIXFMT:
        cmd += ["-r", "20"]                # 硬件帧输出，不能强制 -pix_fmt yuv420p
    else:
        cmd += _thread_args() + ["-r", "20", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "aac", "-b:a", "64k", "-ac", "1",
            "-movflags", "+faststart",     # moov 前置，支持边下边播
            dst]
    return cmd


_ERR_KEYS = ("error", "invalid", "corrupt", "failed", "moov atom", "no space",
             "permission denied", "could not", "truncated", "unsupported",
             "non monotonically", "packet")
_STAT_KEYS = ("frame=", "fps=", "kb/s:", "qavg:", "size=", "time=", "speed=",
              "conversion failed!", "starting second pass", "built with",
              "configuration:", "libavutil", "libavcodec", "libavformat",
              "ffmpeg version")


def _ffmpeg_error_detail(stderr, max_lines=3):
    """抽取 ffmpeg 真正的报错行，避免只报末尾 kb/s、Qavg 等统计信息。"""
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    errs = []
    for l in lines:
        low = l.lower()
        if any(k in low for k in _STAT_KEYS):
            continue
        if any(k in low for k in _ERR_KEYS) and l not in errs:
            errs.append(l)
    picked = errs[:max_lines] or [l for l in lines if l.lower() not in _STAT_KEYS][-max_lines:]
    return "；".join(x[-180:] for x in picked)[:320] or "ffmpeg 未输出错误信息"


def _transcode_variants(src, dst, timeout=600, rel=None, duration=0):
    """按可靠性与转码模式给出方案：首选 →（auto 时软件回退）→ 无音频 → 保守容错。

    gpu 模式只用硬件编码；cpu 模式只用 libx264；auto 模式硬件失败回退软件。
    小米云录像偶有损坏的包，去掉音频或放宽解码容错常能救回可播放画面。
    """
    mode = _transcode_mode()
    enc = pick_encoder()
    eargs = _encoder_args(enc)
    ff = shutil.which("ffmpeg")
    base_pre = [ff, "-y", "-nostats", "-progress", "pipe:1",
                "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt"]
    audio = ["-c:a", "aac", "-b:a", "64k", "-ac", "1"]

    def make(encoder_args, extra, to, pre=(), vin=(), hw=False):
        """组装命令：硬件参数（设备初始化/显存上传）只跟对应编码器走。"""
        out = base_pre + list(pre) + ["-i", src] + list(vin) + encoder_args
        out += (["-r", "20"] if hw else _thread_args() + ["-r", "20", "-pix_fmt", "yuv420p"])
        return (out + extra + ["-movflags", "+faststart", dst], to)

    # 首选（可能是硬件编码器）
    yield make(_encoder_args(enc), audio, timeout,
               _HW_PRE_ARGS.get(enc, []), _HW_IN_ARGS.get(enc, []), enc in _HW_NO_PIXFMT)
    # auto 模式：硬件失败回退软件编码（不带任何硬件专属参数）
    if mode == "auto" and enc != "libx264":
        yield make(_encoder_args("libx264"), audio, timeout)
    # gpu 模式沿用同一硬件编码器；auto/cpu 模式回退 libx264
    fall_enc = enc if (mode == "gpu" and enc != "libx264") else "libx264"
    fall_args = _encoder_args(fall_enc)
    fpre, fvin = _HW_PRE_ARGS.get(fall_enc, []), _HW_IN_ARGS.get(fall_enc, [])
    fhwo = fall_enc in _HW_NO_PIXFMT
    yield make(fall_args, ["-an"], min(timeout, 420), fpre, fvin, fhwo)
    # 保守容错变体
    tail = ["-r", "15"] if fhwo else _thread_args() + ["-r", "15", "-pix_fmt", "yuv420p"]
    yield (base_pre + ["-max_error_rate", "1"] + list(fpre) + ["-i", src] + list(fvin)
           + fall_args + tail +
           ["-an", "-avoid_negative_ts", "make_zero",
            "-max_muxing_queue_size", "1024", "-movflags", "+faststart", dst],
           min(timeout, 420))


def _run_ffmpeg_progress(cmd, rel=None, duration=0, timeout=600):
    """运行 ffmpeg，stderr 收集诊断信息，stdout 的 -progress 实时更新进度。"""
    from . import progress as prog
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, errors="replace")
    err_lines = []

    def read_err():
        try:
            for line in p.stderr:
                err_lines.append(line)
        finally:
            try:
                p.stderr.close()
            except Exception:
                pass

    def read_out():
        try:
            for line in p.stdout:
                if rel and duration and line.startswith("out_time="):
                    val = line.split("=", 1)[1].strip()
                    parts = val.split(":")
                    if len(parts) == 3:
                        try:
                            sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
                            pct = min(98, max(1, int(sec / duration * 100)))
                            prog.update("transcode", rel, pct,
                                        stage=f"转码中 {int(sec)}s / {int(duration)}s")
                        except (ValueError, ZeroDivisionError):
                            pass
        finally:
            try:
                p.stdout.close()
            except Exception:
                pass

    te = threading.Thread(target=read_err, daemon=True)
    to = threading.Thread(target=read_out, daemon=True)
    te.start()
    to.start()
    start = time.time()
    while p.poll() is None:
        if rel and prog.is_cancelled(rel):
            try:
                p.terminate()
            except Exception:
                pass
            try:
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
                p.wait()
            te.join(timeout=2)
            to.join(timeout=2)
            raise InterruptedError("任务已取消")
        if time.time() - start > timeout:
            try:
                p.kill()
            except Exception:
                pass
            p.wait()
            te.join(timeout=2)
            to.join(timeout=2)
            raise subprocess.TimeoutExpired(cmd, timeout)
        time.sleep(0.4)
    rc = p.returncode
    te.join(timeout=5)
    to.join(timeout=5)
    return subprocess.CompletedProcess(cmd, rc, "", "".join(err_lines))


def _run_transcode(src, dst, timeout=600, rel=None):
    """依次尝试多套转码参数；返回最佳结果并附带 detail / encoder 属性。

    若所有尝试都非零退出，但其中某次已解出可播 H.264 片段，则保留该片段，
    交给调用方降级使用（稍后从云端重新下载完整文件修复）。
    """
    duration = probe_duration(src) or 0
    last = None
    best = None      # (size, completed_process)
    best_path = dst + ".best.mp4"
    for cmd, to in _transcode_variants(src, dst, timeout, rel, duration):
        _safe_remove(dst)
        try:
            r = _run_ffmpeg_progress(cmd, rel, duration, to)
        except subprocess.TimeoutExpired:
            _safe_remove(best_path)
            raise
        used = cmd[cmd.index("-c:v") + 1] if "-c:v" in cmd else "unknown"
        r.detail = _ffmpeg_error_detail(r.stderr)
        r.encoder = used
        last = r
        if (r.returncode == 0 and os.path.isfile(dst)
                and os.path.getsize(dst) >= 4096 and browser_playable(dst)):
            _safe_remove(best_path)
            return r
        if os.path.isfile(dst) and os.path.getsize(dst) >= 4096 and browser_playable(dst):
            size = os.path.getsize(dst)
            if best is None or size > best[0]:
                _safe_remove(best_path)
                try:
                    shutil.copyfile(dst, best_path)
                    best = (size, r)
                except OSError:
                    pass
        if r.returncode != 0 and used == "h264_qsv":
            _HW_BLACKLIST.add(used)
            res.check("transcode", used + " 实际转码", "error",
                      f"退出码 {r.returncode}：{r.detail}")
            res.record_issue("transcode", "transcode_hw_" + used,
                             f"GPU 编码器 {used} 调用失败",
                             "硬件转码实际运行报错",
                             detail=r.detail,
                             hint="已自动改用软件编码 / 其它方案完成转码；可检查驱动、显存与设备映射",
                             level="warning")
            pick_encoder(refresh=True)
    if best:
        _safe_remove(dst)
        try:
            os.replace(best_path, dst)
            return best[1]
        except OSError:
            _safe_remove(best_path)
    return last


def _decode_ok(path):
    """完整解码校验，避免把转坏的文件替换掉源文件。"""
    ff = shutil.which("ffmpeg")
    if not ff:
        return True
    try:
        r = subprocess.run([ff, "-v", "error", "-i", path, "-f", "null", "-"],
                           capture_output=True, text=True, errors="replace", timeout=180)
        return r.returncode == 0
    except Exception:
        return False


def transcode_cache_path(rel):
    """转码产物放在隐藏目录，避免被录像列表当成重复录像。"""
    name = rel.replace("\\", "/").replace("/", "__")
    return os.path.join(CONF["save_dir"], TRANSCODE_DIRNAME, name)


def drop_transcode_cache(rel):
    try:
        p = transcode_cache_path(rel)
        if os.path.isfile(p):
            os.remove(p)
    except Exception:
        pass


def ensure_web_playable(rel):
    """确保浏览器可播放：H.264 直接返回原文件，否则按需转码为 H.264 缓存。

    返回 (可播放文件路径, 是否使用了转码产物)；失败抛 PlaybackError。
    """
    rel = rel.replace("\\", "/")
    src = safe_join(rel)
    # 权限位 0000 的源文件任何进程都读不了，先归一为 644
    try:
        if not os.access(src, os.R_OK):
            os.chmod(src, 0o644)
    except OSError:
        pass

    codec, pix_fmt, fmt = probe_stream(src)
    if codec is None and not shutil.which("ffprobe"):
        return src, False  # 未装 ffprobe 时无法判定，直接交给浏览器尝试
    if browser_playable(src, (codec, pix_fmt, fmt)):
        return src, False

    cache = transcode_cache_path(rel)
    try:
        if (os.path.isfile(cache) and os.path.getsize(cache) > 0
                and os.path.getmtime(cache) >= os.path.getmtime(src)):
            return cache, True
    except OSError:
        pass

    ff = shutil.which("ffmpeg")
    if not ff:
        raise PlaybackError("该录像为 " + (codec or "非 H.264").upper() +
                            " 编码，浏览器无法直接播放；服务器未安装 ffmpeg，无法自动转码")

    os.makedirs(os.path.dirname(cache), exist_ok=True)
    tmp = cache + "." + str(int(time.time() * 1000)) + ".part.mp4"
    with _sem():
        # 双重检查：并发请求时可能已被其它线程转好
        try:
            if (os.path.isfile(cache) and os.path.getsize(cache) > 0
                    and os.path.getmtime(cache) >= os.path.getmtime(src)):
                return cache, True
        except OSError:
            pass
        try:
            r = _run_transcode(src, tmp, timeout=300)
        except subprocess.TimeoutExpired:
            _safe_remove(tmp)
            raise PlaybackError("录像转码超时，请稍后重试")
        except Exception as e:
            _safe_remove(tmp)
            raise PlaybackError("录像转码失败: " + str(e)[:160])
        degraded = False
        if r.returncode != 0:
            # 源文件数据部分损坏（如云端下载中断）：只要解出了可播放的 H.264
            # 片段就降级接受，而不是直接报错
            if (os.path.isfile(tmp) and os.path.getsize(tmp) > 4096
                    and browser_playable(tmp)):
                degraded = True
            else:
                _safe_remove(tmp)
                raise PlaybackError("录像转码失败（源文件数据可能已损坏，建议重新下载）: "
                                    + (r.detail or ("ffmpeg 退出码 %s" % r.returncode)))
        if not (os.path.isfile(tmp) and os.path.getsize(tmp) >= 4096 and browser_playable(tmp)):
            _safe_remove(tmp)
            raise PlaybackError("录像转码输出异常: " + (r.detail or "未能生成可播的 H.264 文件"))
        try:
            os.chmod(tmp, 0o644)
            os.replace(tmp, cache)
        except OSError as e:
            _safe_remove(tmp)
            raise PlaybackError("转码缓存写入失败: " + str(e)[:160])
        if degraded:
            try:
                notify("warning", "录像转码降级",
                       f"{rel} 源文件数据部分损坏，已转出可播放片段，正在自动重新下载…")
            except Exception:
                pass
            threading.Thread(target=_auto_redownload, args=(rel,), daemon=True).start()
    return cache, True


def _auto_redownload(rel):
    """后台自动重新下载损坏的云端录像，成功后重新 AI 识别。"""
    try:
        time.sleep(2)  # 先让本次播放请求拿到响应
        from . import cloud as cloudsvc
        cloudsvc.redownload_video(rel)
    except Exception:
        pass


def transcode_saved_video(rel, force=False):
    """把已保存录像转成浏览器可直接播放的 H.264 MP4，并原子替换原文件。

    下载完成后后台调用，避免用户点开播放时才等待转码；受转码并发槽位控制，
    全过程写入进度管理（排队中 / 进行中 / 已完成）。
    返回 {"status": "converted" | "skipped" | "failed", ...}。
    """
    from . import progress as prog
    rel = rel.replace("\\", "/")
    enc = pick_encoder()
    dev = encoder_device(enc)
    prog.register("transcode", rel, engine=enc, device=dev)
    src = safe_join(rel)
    if not os.path.isfile(src):
        prog.finish("transcode", rel, "failed", "文件不存在")
        return {"status": "failed", "reason": "文件不存在"}
    info = probe_stream(src)
    if not force and browser_playable(src, info):
        # 已是可播格式：仅补时长元数据，不动文件
        if info[0] == "h264":
            d = probe_duration(src)
            if d and not (meta_load().get(rel) or {}).get("duration"):
                meta_set(rel, duration=d, codec="h264")
        prog.finish("transcode", rel, "skipped", "已是浏览器可播格式", enc, dev)
        return {"status": "skipped", "reason": "已是浏览器可播格式"}
    if not shutil.which("ffmpeg"):
        prog.finish("transcode", rel, "failed", "未安装 ffmpeg", enc, dev)
        return {"status": "failed", "reason": "未安装 ffmpeg"}

    tmp = src + f".transcode_{int(time.time() * 1000)}.mp4"
    degraded = False
    degrade_detail = ""
    try:
        # 暂停与 CPU 动态限载：此时状态保持 queued，负载回落后继续
        while prog.is_paused("transcode"):
            time.sleep(0.6)
        if prog.is_cancelled(rel):
            raise InterruptedError("任务已取消")
        res.wait_capacity(lambda: prog.is_paused("transcode"))
        # 等待并发槽位：此时进度状态为 queued；获取后进入 running
        with _sem():
            prog.start("transcode", rel, engine=enc, device=dev, stage="启动转码")
            # 双重检查：并发任务可能已经转好
            if not force and browser_playable(src):
                prog.finish("transcode", rel, "skipped", "已是浏览器可播格式", enc, dev)
                return {"status": "skipped", "reason": "已是浏览器可播格式"}
            r = _run_transcode(src, tmp, timeout=600, rel=rel)
            used = getattr(r, "encoder", enc)
            used_dev = encoder_device(used)
            prog.update("transcode", rel, 96, stage="解码校验", engine=used, device=used_dev)
            usable = (os.path.isfile(tmp) and os.path.getsize(tmp) >= 4096
                      and browser_playable(tmp))
            if not usable:
                raise RuntimeError("转码输出异常: "
                                   + (r.detail or ("ffmpeg 退出码 %s" % r.returncode)))
            # 源片部分损坏时 ffmpeg 可能返回非零，但只要解出了可播 H.264 就先保存，
            # 再后台从云端重新下载完整文件修复，避免整个录像不可用
            degraded = r.returncode != 0 or not _decode_ok(tmp)
            degrade_detail = r.detail if r.returncode != 0 else "输出解码校验未完全通过"
            with TRANSCODE_LOCK:
                os.chmod(tmp, 0o644)
                os.replace(tmp, src)
            tmp = None  # 已被 os.replace 接管
        drop_transcode_cache(rel)
        d = probe_duration(src)
        fields = {"size": os.path.getsize(src), "codec": "h264", "transcoded": True}
        if d:
            fields["duration"] = d
        meta_set(rel, **fields)
        slog("transcode", rel, True,
             f"已转为 H.264（{(info[0] or '未知').upper()} → h264 · {used}）"
             + (" · 源文件部分损坏，已自动重下修复" if degraded else ""))
        prog.finish("transcode", rel, "degraded" if degraded else "done",
                    degrade_detail if degraded else f"{used} · {used_dev.upper()}",
                    used, used_dev)
        if degraded:
            notify("warning", "录像转码降级",
                   f"{rel} 源文件数据部分损坏，已保留可播放片段并尝试重新下载修复：{degrade_detail}")
            threading.Thread(target=_auto_redownload, args=(rel,), daemon=True).start()
        return {"status": "converted", "from": info[0], "size": fields["size"],
                "degraded": degraded, "encoder": used}
    except InterruptedError:
        prog.finish("transcode", rel, "failed", "用户取消", enc, dev)
        return {"status": "cancelled", "reason": "用户取消"}
    except Exception as e:
        slog("transcode", rel, False, str(e)[:160])
        prog.finish("transcode", rel, "failed", str(e)[:180], enc, dev)
        return {"status": "failed", "reason": str(e)[:160]}
    finally:
        prog.clear_cancel(rel)
        if tmp:
            _safe_remove(tmp)


def _safe_done(rel, done_cb):
    if done_cb:
        try:
            done_cb(rel)
        except Exception:
            pass


def _auto_transcode_job(rel, done_cb=None):
    try:
        r = transcode_saved_video(rel)
        if r["status"] == "failed":
            notify("warning", "录像自动转码失败", f"{rel}: {r['reason']}")
    except Exception as e:
        notify("warning", "录像自动转码异常", f"{rel}: {str(e)[:120]}")
    _safe_done(rel, done_cb)


def auto_transcode_async(rel, done_cb=None):
    """下载/重下保存后异步预转码；完成后可选回调（如触发 AI 识别）。"""
    from . import progress as prog
    if not CONF.get("auto_transcode", True):
        _safe_done(rel, done_cb)
        return
    enc = pick_encoder()
    prog.register("transcode", rel, engine=enc, device=encoder_device(enc))
    threading.Thread(target=_auto_transcode_job, args=(rel, done_cb), daemon=True).start()


def batch_transcode_pending():
    """批量把历史非 H.264 录像转为可播格式（按配置并发执行）。"""
    from concurrent.futures import ThreadPoolExecutor
    from . import progress as prog
    pending = [x["rel"] for x in list_saved() if needs_transcode(x["rel"])]
    enc = pick_encoder()
    dev = encoder_device(enc)
    for rel in pending:
        prog.register("transcode", rel, engine=enc, device=dev)
    workers = max(1, min(8, int(CONF.get("transcode_workers") or 2)))
    converted = failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for r in pool.map(lambda rel: transcode_saved_video(rel), pending):
            if r["status"] == "converted":
                converted += 1
            elif r["status"] == "failed":
                failed += 1
    notify("info", "批量转码完成",
           f"共 {len(pending)} 条需要转码，成功 {converted} 条，失败 {failed} 条")
    return {"pending": len(pending), "converted": converted, "failed": failed}


def transcode_stats():
    """统计待转码的历史录像数量、当前生效编码器与 CPU/GPU 分工。"""
    items = list_saved()
    return {"pending": sum(1 for x in items if needs_transcode(x["rel"])),
            "total": len(items), **engine_status()}


def _safe_remove(path):
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def event_label(raw):
    if not raw:
        return "门前录像"
    k = str(raw).lower()
    if k.strip() in ("undefined", "undefine", "unknown", "none", "default"):
        return "门前录像"
    for key, label in EVENT_LABELS.items():
        if key in k:
            return label
    return str(raw)


def event_category(label):
    if "门铃" in label:
        return "doorbell"
    if "人体" in label or "有人" in label:
        return "motion"
    if "开门" in label:
        return "unlock"
    if "关门" in label:
        return "close"
    if "异常" in label or "撬" in label or "告警" in label:
        return "alarm"
    return "record"


CATEGORY_LABELS = {
    "doorbell": "门铃", "motion": "人体检测", "unlock": "开门",
    "close": "关门", "alarm": "异常", "record": "录像",
}


# ---------------- 视频元数据 ----------------

def meta_path():
    return os.path.join(CONF["save_dir"], META_NAME)


def meta_load():
    try:
        with open(meta_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def meta_save(m):
    p = meta_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, p)


def meta_set(rel, **fields):
    rel = rel.replace("\\", "/")
    with LOCK:
        m = meta_load()
        cur = dict(m.get(rel) or {})
        cur.update(fields)
        cur["updated_at"] = int(time.time())
        m[rel] = cur
        meta_save(m)
    return cur


def meta_del(rel):
    rel = rel.replace("\\", "/")
    with LOCK:
        m = meta_load()
        if m.pop(rel, None) is not None:
            meta_save(m)


def meta_backfill():
    """给既有视频补元数据（产生时间取自文件名，保存时间取文件时间）。"""
    root = CONF["save_dir"]
    if not os.path.isdir(root):
        return 0
    m = meta_load()
    added = 0
    for day in os.listdir(root):
        d = os.path.join(root, day)
        if not os.path.isdir(d) or day.startswith(".") or day == RECYCLE_DIRNAME:
            continue
        for f in os.listdir(d):
            if not f.endswith(VIDEO_EXTS):
                continue
            rel = f"{day}/{f}"
            if rel in m:
                continue
            st = os.stat(os.path.join(d, f))
            ts = parse_name_ts(f)
            m[rel] = {
                "event_ts": int(ts * 1000) if ts else None,
                "event_time": fmt_dt(ts) if ts else "",
                "saved_at": int(st.st_mtime),
                "size": st.st_size,
                "source": "filename" if ts else "file",
            }
            added += 1
    if added:
        with LOCK:
            meta_save(m)
    return added


def meta_probe_durations():
    root = CONF["save_dir"]
    m = meta_load()
    found = {}
    for rel, it in m.items():
        if it.get("duration"):
            continue
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            d = probe_duration(p)
            if d:
                found[rel] = d
    if found:
        with LOCK:
            m2 = meta_load()
            for rel, d in found.items():
                m2.setdefault(rel, {})["duration"] = d
            meta_save(m2)
    return len(found)


def list_saved():
    root = CONF["save_dir"]
    items = []
    meta = meta_load()
    if os.path.isdir(root):
        for day in sorted(os.listdir(root), reverse=True):
            d = os.path.join(root, day)
            if not os.path.isdir(d) or day.startswith(".") or day == RECYCLE_DIRNAME:
                continue
            for f in sorted(os.listdir(d), reverse=True):
                if not f.endswith(VIDEO_EXTS):
                    continue
                p = os.path.join(d, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                rel = (day + "/" + f).replace("\\", "/")
                mi = meta.get(rel) or {}
                ets = mi.get("event_ts")
                if not ets:
                    ts = parse_name_ts(f)
                    ets = int(ts * 1000) if ts else None
                label = event_label(mi.get("event_type"))
                q = urllib.parse.quote(rel)
                items.append({
                    "rel": rel, "name": f, "size": st.st_size, "day": day,
                    "event_ts": ets,
                    "event_time": mi.get("event_time") or fmt_dt((ets or 0) / 1000),
                    "prod_day": time.strftime("%Y-%m-%d", time.localtime(ets / 1000)) if ets else day,
                    "saved_ts": mi.get("saved_at") or int(st.st_mtime),
                    "saved_time": fmt_dt(mi.get("saved_at") or st.st_mtime),
                    "file_id": mi.get("file_id"),
                    "duration": mi.get("duration"),
                    "event_type": mi.get("event_type") or "",
                    "event_label": label,
                    "category": event_category(label),
                    "source": mi.get("source") or "",
                    "media_url": "/media/" + q,
                    "thumb_url": "/thumb?f=" + q,
                    "download_url": "/download/" + q,
                })
    items.sort(key=lambda x: (x["event_ts"] or 0, x["name"]), reverse=True)
    return items


def find_saved(rel):
    rel = rel.replace("\\", "/")
    return next((x for x in list_saved() if x["rel"] == rel), None)


def query_videos(date="", date_from="", date_to="", category="", q=""):
    items = list_saved()
    if date:
        items = [x for x in items if x["prod_day"] == date]
    if date_from:
        items = [x for x in items if x["prod_day"] >= date_from]
    if date_to:
        items = [x for x in items if x["prod_day"] <= date_to]
    if category and category != "all":
        items = [x for x in items if x["category"] == category]
    if q:
        ql = q.lower()
        items = [x for x in items if ql in x["name"].lower() or ql in x["event_label"].lower()
                 or ql in x["rel"].lower() or ql in str(x.get("file_id") or "").lower()]
    return items


# ---------------- 缩略图 ----------------

def _thumb_dir():
    d = os.path.join(CONF["save_dir"], THUMB_SUBDIR)
    os.makedirs(d, exist_ok=True)
    return d


def thumb_file(rel):
    key = hashlib.md5(rel.encode("utf-8")).hexdigest()
    return os.path.join(_thumb_dir(), key + ".jpg")


def ensure_thumb(rel):
    root = os.path.abspath(CONF["save_dir"])
    src = os.path.abspath(os.path.join(root, rel.replace("\\", "/")))
    if os.path.commonpath([root, src]) != root or not os.path.isfile(src):
        return None
    tp = thumb_file(rel)
    if os.path.isfile(tp) and os.path.getsize(tp) > 0 and os.path.getmtime(tp) >= os.path.getmtime(src):
        return tp
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    for args in (["-ss", "1.5"], ["-ss", "0.5"], []):
        try:
            r = subprocess.run(
                [ff, "-y", "-loglevel", "error", *args, "-i", src,
                 "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "4", tp],
                capture_output=True, timeout=40)
            if r.returncode == 0 and os.path.isfile(tp) and os.path.getsize(tp) > 0:
                return tp
        except Exception:
            continue
    return None


PLACEHOLDER_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="480" height="360" viewBox="0 0 480 360">
<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#1b2130"/><stop offset="1" stop-color="#0f131c"/></linearGradient></defs>
<rect width="480" height="360" fill="url(#g)"/>
<circle cx="240" cy="168" r="44" fill="none" stroke="#3a465c" stroke-width="3"/>
<circle cx="240" cy="168" r="15" fill="#3a465c"/>
<text x="240" y="262" font-family="sans-serif" font-size="18" fill="#64708a" text-anchor="middle">无缩略图</text>
</svg>""".encode("utf-8")


# ---------------- 回收站 ----------------

def recycle_dir():
    d = os.path.join(CONF["save_dir"], RECYCLE_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


def _recycle_index_path():
    return os.path.join(recycle_dir(), "index.json")


def recycle_load():
    try:
        data = json.load(open(_recycle_index_path(), encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _recycle_save(items):
    json.dump(items, open(_recycle_index_path(), "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def move_to_recycle(rel_path, reason="手动删除"):
    src = safe_join(rel_path)
    if not os.path.isfile(src):
        raise FileNotFoundError("文件不存在: " + rel_path)
    ts = time.strftime("%Y%m%d_%H%M%S")
    bin_name = f"{ts}_{os.path.basename(rel_path)}"
    dst = os.path.join(recycle_dir(), bin_name)
    shutil.move(src, dst)
    try:
        tf = thumb_file(rel_path.replace("\\", "/"))
        if os.path.isfile(tf):
            os.remove(tf)
    except Exception:
        pass
    drop_transcode_cache(rel_path)
    try:
        from . import progress as prog
        prog.drop("transcode", rel_path)
        prog.drop("ai", rel_path)
    except Exception:
        pass
    items = recycle_load()
    rel_norm = rel_path.replace("\\", "/")
    items.append({"id": bin_name, "orig": rel_norm,
                  "file": RECYCLE_DIRNAME + "/" + bin_name,
                  "deleted_at": int(time.time()),
                  "size": os.path.getsize(dst),
                  "reason": str(reason or "手动删除")[:60],
                  "meta": meta_load().get(rel_norm)})
    _recycle_save(items)
    meta_del(rel_norm)
    slog("delete", rel_norm, True, "移入回收站")
    notify("info", "录像已移入回收站", rel_norm)
    return bin_name


def restore_from_recycle(item_id):
    items = recycle_load()
    entry = next((x for x in items if x["id"] == item_id), None)
    if not entry:
        raise FileNotFoundError("回收站条目不存在")
    src = safe_join(entry["file"])
    dst = safe_join(entry["orig"])
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    _recycle_save([x for x in items if x["id"] != item_id])
    it = dict(entry.get("meta") or {})
    if it:
        it["saved_at"] = int(os.path.getmtime(dst))
        it["size"] = os.path.getsize(dst)
        meta_set(entry["orig"], **it)
    slog("restore", entry["orig"], True, "从回收站恢复")


def permanent_delete(item_id):
    items = recycle_load()
    entry = next((x for x in items if x["id"] == item_id), None)
    if not entry:
        raise FileNotFoundError("回收站条目不存在")
    try:
        os.remove(safe_join(entry["file"]))
    except OSError:
        pass
    _recycle_save([x for x in items if x["id"] != item_id])
    slog("purge", entry["orig"], True, "彻底删除")


def purge_recycle(keep_days=None):
    keep_days = keep_days if keep_days is not None else int(CONF.get("keep_recycle_days", 30))
    items = recycle_load()
    now = time.time()
    kept, removed = [], 0
    for x in items:
        if now - x["deleted_at"] > keep_days * 86400:
            try:
                os.remove(safe_join(x["file"]))
                removed += 1
            except OSError:
                pass
        else:
            kept.append(x)
    if removed:
        _recycle_save(kept)
    return removed


def recycle_list():
    now = time.time()
    keep = int(CONF.get("keep_recycle_days", 30))
    out = []
    for x in reversed(recycle_load()):
        out.append({**x,
                    "reason": x.get("reason") or "（旧条目，未记录原因）",
                    "size_text": human_size(x.get("size") or 0),
                    "deleted_time": fmt_dt(x.get("deleted_at")),
                    "days_left": max(0, keep - int((now - x["deleted_at"]) / 86400))})
    return out


def recycle_file_path(item_id):
    """返回回收站条目的绝对路径与文件名，用于预览。防止路径穿越。"""
    entry = next((x for x in recycle_load() if x["id"] == item_id), None)
    if not entry:
        raise FileNotFoundError("回收站条目不存在")
    bin_dir = recycle_dir()
    p = os.path.realpath(os.path.join(bin_dir, entry["id"]))
    if os.path.dirname(p) != os.path.realpath(bin_dir) or not os.path.isfile(p):
        raise FileNotFoundError("回收站文件不存在")
    return p


# ---------------- 存储统计 / 保留策略 ----------------

def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def recording_usage():
    root = CONF["save_dir"]
    total = 0
    count = 0
    if os.path.isdir(root):
        for day in os.listdir(root):
            d = os.path.join(root, day)
            if not os.path.isdir(d) or day.startswith(".") or day == RECYCLE_DIRNAME:
                continue
            for f in os.listdir(d):
                if f.endswith(VIDEO_EXTS):
                    try:
                        total += os.path.getsize(os.path.join(d, f))
                        count += 1
                    except OSError:
                        pass
    return total, count


def storage_stats():
    root = CONF["save_dir"]
    os.makedirs(root, exist_ok=True)
    total, used, free = shutil.disk_usage(root)
    rec_size, rec_count = recording_usage()
    recycle_items = recycle_load()
    recycle_size = sum(x.get("size") or 0 for x in recycle_items)
    warn = int(CONF.get("space_warn_percent", 90))
    days = int(CONF.get("retention_days", 0))
    percent = round(used / total * 100, 1) if total else 0
    return {
        "save_dir": root,
        "nas_label": CONF.get("nas_label", "NAS"),
        "total": total, "used": used, "free": free,
        "percent": percent,
        "recordings_size": rec_size, "recordings_count": rec_count,
        "recycle_size": recycle_size, "recycle_count": len(recycle_items),
        "retention_days": days,
        "retention_forever": days <= 0,
        "space_warn_percent": warn,
        "warning": percent >= warn,
        "total_text": human_size(total), "used_text": human_size(used),
        "free_text": human_size(free),
        "recordings_text": human_size(rec_size), "recycle_text": human_size(recycle_size),
        "connected": os.path.isdir(root),
    }


def cleanup_expired(days=None):
    """把超过保留期的录像移入回收站；0 表示永久保存，不清理。"""
    days = int(days if days is not None else CONF.get("retention_days", 0))
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    moved = 0
    for item in list_saved():
        ts = (item.get("event_ts") or item["saved_ts"] * 1000) / 1000
        if ts < cutoff:
            try:
                move_to_recycle(item["rel"], f"超过 {days} 天保留期（自动清理）")
                moved += 1
            except Exception:
                pass
    if moved:
        slog("cleanup", "", True, f"自动清理 {moved} 个超过 {days} 天的录像")
        notify("warning", "已自动清理过期录像", f"共 {moved} 个超过 {days} 天的录像已移入回收站")
    return moved


def integrity_check():
    root = CONF["save_dir"]
    meta = meta_load()
    missing, empty = [], []
    for rel in meta:
        p = os.path.join(root, rel)
        if not os.path.isfile(p):
            missing.append(rel)
        elif os.path.getsize(p) == 0:
            empty.append(rel)
    return {"missing": missing, "empty": empty, "ok": not missing and not empty,
            "checked": len(meta)}


# ---------------- 通知 ----------------

def notify(level, title, message="", kind="system", force=False):
    # GPU 等关键异常不受「站内通知」开关影响，必须送达
    if not force and not CONF.get("notify_web", True):
        return
    items = runtime_load("notifications", [])
    items.insert(0, {"id": secrets.token_hex(8), "level": level, "title": title,
                     "message": message, "kind": kind, "ts": int(time.time()),
                     "time": fmt_dt(time.time()), "read": False})
    runtime_save("notifications", items[:300])


def notifications_list():
    items = runtime_load("notifications", [])
    return items, sum(1 for x in items if not x.get("read"))


def notifications_mark(ids=None, all_flag=False):
    items = runtime_load("notifications", [])
    if all_flag:
        for x in items:
            x["read"] = True
    else:
        ids = set(ids or [])
        for x in items:
            if x["id"] in ids:
                x["read"] = True
    runtime_save("notifications", items)


def notifications_clear():
    runtime_save("notifications", [])


# ---------------- 存储日志 / 操作日志 ----------------

def slog(action, rel, ok, msg=""):
    items = runtime_load("storage_log", [])
    items.insert(0, {"ts": int(time.time()), "time": fmt_dt(time.time()), "action": action,
                     "rel": rel, "ok": bool(ok), "msg": msg})
    runtime_save("storage_log", items[:1000])


def storage_logs(limit=200):
    return runtime_load("storage_log", [])[:limit]


def op_log(action, detail="", ip=""):
    items = runtime_load("op_log", [])
    items.insert(0, {"ts": int(time.time()), "time": fmt_dt(time.time()),
                     "action": action, "detail": detail, "ip": ip})
    runtime_save("op_log", items[:1000])


# ---------------- 分享链接 ----------------

def create_share(rel, hours=24):
    if not find_saved(rel):
        raise FileNotFoundError("录像不存在")
    token = secrets.token_urlsafe(16)
    data = runtime_load("shares", {})
    data[token] = {"rel": rel.replace("\\", "/"), "created": int(time.time()),
                   "expire": int(time.time() + hours * 3600)}
    runtime_save("shares", data)
    return token


def resolve_share(token):
    data = runtime_load("shares", {})
    item = data.get(token)
    if not item:
        return None
    if item["expire"] < time.time():
        data.pop(token, None)
        runtime_save("shares", data)
        return None
    return item
