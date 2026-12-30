FROM python:3.12-slim-trixie

WORKDIR /app

# ---------------------------------------------------------------------------
# Intel 核显加速环境固化（对齐 Debian 13 Trixie）：
#   - vainfo/libva2/libva-drm2/intel-media-va-driver : VAAPI 用户态驱动（iHD）
#   - libvpl2/libmfx-gen1.2                          : oneVPL，QSV 编码依赖
#   - ocl-icd-libopencl1/clinfo                      : OpenCL ICD Loader 与诊断
# 注意：ocl-icd 只是 Loader，Intel OpenCL GPU Runtime 需单独验证后再固化，
#       不混装其它发行版软件包。容器重建后无需在容器内手动安装。
# ---------------------------------------------------------------------------
ENV DEBIAN_FRONTEND=noninteractive \
    LIBVA_DRIVER_NAME=iHD \
    LIBVA_DRIVERS_PATH=/usr/lib/x86_64-linux-gnu/dri

# vainfo/libva2/libva-drm2/ocl-icd/clinfo 各架构都有；
# intel-media-va-driver、libvpl2、libmfx-gen1.2 仅 amd64 提供（Intel 核显本身在 x86 平台）
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg tzdata \
        vainfo libva2 libva-drm2 \
        ocl-icd-libopencl1 clinfo \
    && if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
           apt-get install -y --no-install-recommends \
               intel-media-va-driver libvpl2 libmfx-gen1.2; \
       fi \
    && rm -rf /var/lib/apt/lists/*

# 构建期校验：amd64 上 VAAPI 用户态驱动文件必须存在，避免"包没装上"静默失败
RUN if [ -d /usr/lib/x86_64-linux-gnu/dri ]; then \
        test -f /usr/lib/x86_64-linux-gnu/dri/iHD_drv_video.so; \
    fi

# ---------------------------------------------------------------------------
# Intel NEO OpenCL 运行时（legacy1 分支，Gen11/Jasper Lake N5105 官方支持线）
#   - intel-igc-core / intel-igc-opencl 1.0.17537.24  : IGC 编译器
#   - intel-opencl-icd-legacy1 24.35.30872.36         : Gen8/9/11 专用 OpenCL ICD
#   - libigdgmm12                                     : 用 Trixie 仓库自带版本
# 注意：
#   1) 26.x 起常规包仅支持 Gen12+，Gen11 必须用 24.35 legacy1 包（官方文档）。
#   2) icd-legacy1 依赖 libigdgmm12 (>= 22.5.0) 为非精确依赖，Debian Trixie
#      仓库自带的版本更新且已随 intel-media-va-driver 安装；若再装 vendor 里的
#      22.5.0 会构成"降级"被 apt 拒绝（-y 需要 --allow-downgrades），因此不再
#      安装 gmmlib deb，统一使用仓库版本（vendor/ 内仍保留存档）。
#   3) intel-igc-opencl 约 117MB，超 GitHub 单文件 100MB 限制无法进仓库，
#      改为构建期从官方 release 下载并用 SHA256 校验（可复现）；
#      其余包固化在 vendor/intel-neo/，校验和见 IMAGE-VERSIONS.md。
#   4) 仅 amd64 安装；arm64 构建跳过。
# ---------------------------------------------------------------------------
COPY vendor/intel-neo/ /tmp/intel-neo/
RUN if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
        apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
        && curl -fsSL --retry 3 -o /tmp/intel-neo/intel-igc-opencl_1.0.17537.24_amd64.deb \
           "https://github.com/intel/intel-graphics-compiler/releases/download/igc-1.0.17537.24/intel-igc-opencl_1.0.17537.24_amd64.deb" \
        && echo "dd016400f87fa2b6a9fa9fbcca7eb4a2629174a29de679709f9bec5cede88b0e  /tmp/intel-neo/intel-igc-opencl_1.0.17537.24_amd64.deb" | sha256sum -c - \
        && apt-get install -y --no-install-recommends \
            /tmp/intel-neo/intel-igc-core_1.0.17537.24_amd64.deb \
            /tmp/intel-neo/intel-igc-opencl_1.0.17537.24_amd64.deb \
            /tmp/intel-neo/intel-opencl-icd-legacy1_24.35.30872.36_amd64.deb \
        && { dpkg -L intel-igc-core intel-igc-opencl 2>/dev/null | grep '\.so' | xargs -r -n1 dirname; \
             find /usr/lib -name 'libigdfcl.so*' 2>/dev/null | xargs -r -n1 dirname; } \
           | sort -u | sed '/^$/d' > /etc/ld.so.conf.d/igc-fcl.conf \
        && ldconfig \
        && ldconfig -p | grep -q "libigdfcl.so.1" \
        && rm -rf /var/lib/apt/lists/* /tmp/intel-neo \
        && test -f /usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl_legacy1.so \
        && test -f /etc/OpenCL/vendors/intel_legacy1.icd \
        && dpkg -s libigdgmm12 >/dev/null \
        && echo "IGC FCL 前端 -> $(ldconfig -p | grep -m1 libigdfcl)" \
        && echo "NEO legacy1 ICD -> $(cat /etc/OpenCL/vendors/intel_legacy1.icd)"; \
    else rm -rf /tmp/intel-neo; fi

# GPU 诊断脚本：容器内执行 /opt/gpu/check-gpu.sh 输出完整链路状态
RUN mkdir -p /opt/gpu && cat > /opt/gpu/check-gpu.sh <<'EOF'
#!/bin/sh
set +e
echo "===== DRI DEVICE ====="
ls -l /dev/dri 2>&1
echo "===== VENDOR / DEVICE ID ====="
cat /sys/class/drm/renderD128/device/vendor 2>&1
cat /sys/class/drm/renderD128/device/device 2>&1
echo "===== VAAPI DRIVER ====="
LIBVA_DRIVER_NAME=iHD vainfo --display drm --device /dev/dri/renderD128 2>&1
echo "===== FFMPEG ENCODERS ====="
ffmpeg -hide_banner -encoders 2>/dev/null | grep -E 'qsv|vaapi'
echo "===== OPENCL ====="
command -v clinfo >/dev/null 2>&1 && clinfo | grep -E 'Platform Name|Device Name|Device Vendor' || echo "clinfo not installed"
echo "===== OPENVINO ====="
python -c "import openvino as ov; c=ov.Core(); print('openvino', ov.__version__); print('devices:', ', '.join(c.get_available_devices()) or '(none)')" 2>&1
echo "===== ICD LIBS MISSING CHECK ====="
ldd /usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl_legacy1.so 2>&1 | grep -i "not found" || echo "libigdrcl_legacy1.so 依赖完整"
echo "===== OPENCL TINY KERNEL COMPILE TEST ====="
python - <<'PYEOF' 2>&1
import traceback
try:
    import numpy as np
    import openvino as ov
    from openvino import opset13 as op
    core = ov.Core()
    if "GPU" not in [d.upper() for d in core.get_available_devices()]:
        print("SKIP: OpenVINO 未枚举到 GPU")
    else:
        # 1x4x8x8 输入 → ReLU → 输出的微小图：区分"驱动编译环境坏了"
        # （微小图也失败）与"模型算子不兼容"（微小图成功、真模型失败）
        p = op.parameter([1, 4, 8, 8], np.float32, "x")
        r = op.result(op.relu(p))
        model = ov.Model([r], [p], "tiny_relu")
        try:
            core.compile_model(model, "GPU")
            print("tiny kernel -> 编译成功：驱动编译环境正常，问题出在模型的算子/规模")
        except Exception as e:
            print("tiny kernel -> 编译失败：驱动编译环境本身有问题（IGC/依赖），完整报错：")
            print(str(e)[-1500:])
except Exception:
    traceback.print_exc()
PYEOF
echo "===== OPENVINO MODEL COMPILE TEST ====="
python - <<'PYEOF' 2>&1
import glob, traceback
try:
    import openvino as ov
    core = ov.Core()
    if "GPU" not in [d.upper() for d in core.get_available_devices()]:
        print("SKIP: OpenVINO 未枚举到 GPU")
    else:
        for pat, size in (("*yunet*.onnx", 640), ("*sface*.onnx", 112)):
            fs = glob.glob("/app/models/" + pat) or glob.glob("models/" + pat)
            if not fs:
                print(pat, "模型缺失"); continue
            m = core.read_model(fs[0])
            m.reshape({m.inputs[0].any_name: [1, 3, size, size]})
            try:
                core.compile_model(m, "GPU")
                print(pat, "-> 编译成功")
            except Exception as e:
                print(pat, "-> 编译失败（完整报错）：")
                print(str(e)[-1500:])
except Exception:
    traceback.print_exc()
PYEOF
echo "===== LIBRARIES ====="
ldconfig -p 2>/dev/null | grep -E 'libvpl|libmfx|libva|libOpenCL|libigdrcl|libigc|libigdfcl|libigdgmm'
EOF
RUN chmod +x /opt/gpu/check-gpu.sh

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# AI 识别模型随镜像内置，运行时无需再从 GitHub 下载
COPY models/ /app/models/

COPY . /app

ENV WB_DATA_DIR=/data \
    WB_BUILTIN_MODEL_DIR=/app/models \
    OPENCV_LOG_LEVEL=ERROR
EXPOSE 8806

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8806"]
