#!/usr/bin/env python3
"""
门锁可视门铃视频独立下载服务（不依赖 HA 自动化，只把 HA 当数据源）

工作方式：
  每 POLL_INTERVAL 秒查一次 HA 摄像头实体，发现 motion_video_time 有新事件
  就从小米云下载、解密、转 mp4，保存到 SAVE_DIR。

用法：
  python lock_video_saver.py            # 常驻轮询
  python lock_video_saver.py --once     # 只跑一轮（测试用）

配置（环境变量或命令行参数，命令行优先）：
  HA_URL          默认 http://192.168.61.160:8123
  HA_TOKEN        HA 长期访问令牌（必填）
  CAMERA_ENTITY   默认 camera.loock_t3pul_559c_video_doorbell
  POLL_INTERVAL   轮询间隔秒数，默认 60
  SAVE_DIR        保存目录，默认 ./lock_videos
  STATE_FILE      记录进度文件，默认 SAVE_DIR/.state.json

依赖：requests 或 urllib（自动回退）；AES 解密按序尝试 pycryptodome /
      cryptography / openssl 命令行；转码用 ffmpeg（可选，失败保留 .ts）。
"""
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request

# ---------------- 配置 ----------------

def cfg():
    argv = sys.argv[1:]
    once = "--once" in argv
    argv = [a for a in argv if a != "--once"]
    d = dict(
        ha_url=os.environ.get("HA_URL", "http://192.168.61.160:8123"),
        token=os.environ.get("HA_TOKEN", ""),
        entity=os.environ.get("CAMERA_ENTITY", "camera.loock_t3pul_559c_video_doorbell"),
        interval=int(os.environ.get("POLL_INTERVAL", "60")),
        save_dir=os.environ.get("SAVE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "lock_videos")),
    )
    # 命令行覆盖：python lock_video_saver.py --once [HA_URL] [TOKEN] [SAVE_DIR]
    if len(argv) > 0: d["ha_url"] = argv[0]
    if len(argv) > 1: d["token"] = argv[1]
    if len(argv) > 2: d["save_dir"] = argv[2]
    d["save_dir"] = os.path.abspath(d["save_dir"])
    d["state_file"] = os.path.join(d["save_dir"], ".state.json")
    d["once"] = once
    if not d["token"]:
        print("错误：缺少 HA_TOKEN（环境变量或命令行第 2 个参数）")
        sys.exit(1)
    return d

CONF = cfg()
os.makedirs(CONF["save_dir"], exist_ok=True)
ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def log(msg):
    line = time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg
    print(line, flush=True)
    try:
        with open(os.path.join(CONF["save_dir"], "saver.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass

# ---------------- HTTP ----------------

def http_get(url, headers=None, timeout=25):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "LockVideoSaver/1.0"})
    return urllib.request.urlopen(req, timeout=timeout, context=ctx).read()

def ha_api(path):
    return http_get(CONF["ha_url"] + path, {"Authorization": "Bearer " + CONF["token"]})

def fetch_retry(url, retries=3):
    last = None
    for i in range(retries):
        try:
            return http_get(url)
        except Exception as e:
            last = e
            log(f"  下载重试 {i+1}/{retries}: {type(e).__name__}: {str(e)[:120]}")
            time.sleep(8)
    raise last

# ---------------- AES 解密 ----------------

def strip_pkcs7(data):
    if not data:
        return data
    pad = data[-1]
    if 0 < pad <= 16 and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data

def aes_decrypt(key_hex, iv_hex, data):
    try:
        from Crypto.Cipher import AES
        return strip_pkcs7(AES.new(bytes.fromhex(key_hex), AES.MODE_CBC, bytes.fromhex(iv_hex)).decrypt(data))
    except ImportError:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(bytes.fromhex(key_hex)), modes.CBC(bytes.fromhex(iv_hex))).decryptor()
        return strip_pkcs7(dec.update(data) + dec.finalize())
    except ImportError:
        pass
    with tempfile.NamedTemporaryFile(delete=False, suffix=".enc") as fe:
        fe.write(data)
        enc_path = fe.name
    dec_path = enc_path + ".dec"
    try:
        r = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", key_hex, "-iv", iv_hex,
                            "-in", enc_path, "-out", dec_path], capture_output=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError("openssl 解密失败: " + r.stderr.decode(errors="replace")[-200:])
        return open(dec_path, "rb").read()
    finally:
        for p in (enc_path, dec_path):
            try: os.remove(p)
            except OSError: pass

# ---------------- HLS 下载 ----------------

def parse_m3u8(text):
    key_uri = key_iv = None
    segs = []
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        m = re.search(r'#EXT-X-KEY:METHOD=AES-128,URI="([^"]+)"', ln)
        if m:
            key_uri = m.group(1)
            m2 = re.search(r'IV=0x([0-9A-Fa-f]+)', ln)
            key_iv = m2.group(1).lower() if m2 else None
        if ln.startswith("#EXTINF"):
            url = None
            for nxt in lines[i + 1:]:
                if nxt and not nxt.startswith("#"):
                    url = nxt
                    break
            if not url:
                continue
            m3 = re.search(r'segmentIv=0x([0-9A-Fa-f]{32})', url)
            segs.append((url, m3.group(1).lower() if m3 else key_iv))
    return key_uri, segs

def download_video(m3u8_url, out_path):
    """下载并解密整段视频，成功返回最终文件路径（mp4 或 ts），失败抛异常。"""
    tmp = tempfile.mkdtemp(prefix="lockvideo_")
    try:
        body = None
        for i in range(4):
            try:
                body = http_get(m3u8_url)
                if body and b"#EXTM3U" in body:
                    break
            except Exception as e:
                log(f"  清单获取失败 {i+1}/4: {e}")
            time.sleep(10)
        if not body or b"#EXTM3U" not in body:
            raise RuntimeError("无法获取有效 m3u8 清单")

        key_uri, segs = parse_m3u8(body.decode(errors="replace"))
        log(f"  共 {len(segs)} 个分段")
        key_hex = fetch_retry(key_uri).hex() if key_uri else ""

        ts_parts = []
        for idx, (url, iv) in enumerate(segs):
            data = fetch_retry(url)
            if key_hex and iv:
                data = aes_decrypt(key_hex, iv, data)
            p = os.path.join(tmp, f"seg{idx}.ts")
            open(p, "wb").write(data)
            ts_parts.append(p)

        full_ts = os.path.join(tmp, "full.ts")
        with open(full_ts, "wb") as fo:
            for p in ts_parts:
                shutil.copyfileobj(open(p, "rb"), fo)

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", full_ts,
                                "-c", "copy", "-bsf:a", "aac_adtstoasc", out_path],
                               capture_output=True, timeout=120)
            if r.returncode != 0:
                log("  ffmpeg remux 失败，保留 ts: " + r.stderr.decode(errors="replace")[-200:])
                out_path += ".ts" if not out_path.endswith(".ts") else ""
                shutil.copy(full_ts, out_path)
        else:
            out_path += ".ts" if not out_path.endswith(".ts") else ""
            shutil.copy(full_ts, out_path)
        return out_path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

# ---------------- 状态与主循环 ----------------

def load_state():
    try:
        return json.load(open(CONF["state_file"], encoding="utf-8"))
    except Exception:
        return {}

def save_state(st):
    with open(CONF["state_file"], "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)

def poll_once(state):
    st = json.loads(ha_api(f"/api/states/{CONF['entity']}").decode())
    attrs = st.get("attributes", {})
    mvt = attrs.get("motion_video_time")
    url = attrs.get("stream_address")
    if not mvt or not url:
        log("摄像头无可用事件信息，跳过")
        return
    if state.get("last_motion_video_time") == mvt:
        return  # 无新事件，安静跳过
    log(f"发现新事件视频: {mvt}")
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})", str(mvt))
    stamp = "".join(m.groups()) if m else time.strftime("%Y%m%d_%H%M%S")
    day = stamp[:4] + "-" + stamp[4:6] + "-" + stamp[6:8]
    day_dir = os.path.join(CONF["save_dir"], day)
    os.makedirs(day_dir, exist_ok=True)
    out_path = os.path.join(day_dir, f"lock_{stamp}.mp4")
    try:
        final = download_video(url, out_path)
        size = os.path.getsize(final)
        log(f"已保存: {final} ({size} bytes)")
        state["last_motion_video_time"] = mvt
        save_state(state)
    except Exception as e:
        log(f"保存失败（下轮重试）: {type(e).__name__}: {str(e)[:200]}")

def main():
    log(f"启动: HA={CONF['ha_url']} 实体={CONF['entity']} 保存到={CONF['save_dir']} 间隔={CONF['interval']}s")
    state = load_state()
    if CONF["once"]:
        poll_once(state)
        return
    while True:
        try:
            poll_once(state)
        except Exception as e:
            log(f"轮询异常: {type(e).__name__}: {str(e)[:200]}")
        time.sleep(CONF["interval"])

if __name__ == "__main__":
    main()
