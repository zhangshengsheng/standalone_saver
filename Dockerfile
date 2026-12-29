FROM python:3.12-slim

WORKDIR /app

# 转码与缩略图需要 ffmpeg；tzdata 用于正确设置时区
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# AI 识别模型随镜像内置，运行时无需再从 GitHub 下载
COPY models/ /app/models/

COPY . /app

ENV WB_DATA_DIR=/data \
    WB_BUILTIN_MODEL_DIR=/app/models
EXPOSE 8806

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8806"]
