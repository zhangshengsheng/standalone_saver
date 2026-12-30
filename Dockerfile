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
echo "===== LIBRARIES ====="
ldconfig -p 2>/dev/null | grep -E 'libvpl|libmfx|libva|libOpenCL'
EOF
RUN chmod +x /opt/gpu/check-gpu.sh

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# AI 识别模型随镜像内置，运行时无需再从 GitHub 下载
COPY models/ /app/models/

COPY . /app

ENV WB_DATA_DIR=/data \
    WB_BUILTIN_MODEL_DIR=/app/models
EXPOSE 8806

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8806"]
