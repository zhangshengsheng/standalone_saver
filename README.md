# 智能锁视频监控与录像管理系统

面向鹿客 / 小米生态智能锁（如 Loock 1.0.49_1032）的云端录像接入与本地归档平台。自动拉取云端事件录像并保存为 MP4，提供监控首页、录像播放与下载、事件关联、存储与保留策略、设备与电量、通知与安全防护，适合部署在家庭 NAS（如飞牛 NAS）上。

## 功能特性

- **监控首页**：设备在线状态、门锁/门铃电量、最新录像、最近事件、今日录像/事件统计、NAS 容量、录像服务状态、近 7 天趋势。
- **云端录像接入**：小米账号登录（密码 / 短信验证 / 导入登录态）、事件查询、单条下载、按天回溯，后台守护自动保存。
- **录像管理**：缩略图卡片、日期/事件/关键词筛选、网页播放（进度、暂停、倍速、全屏）、单条/批量下载 ZIP、批量删除、CSV 导出。新录像保存后自动在后台转为浏览器可直接播放的 H.264 MP4（打开即播、无需等待转码），历史录像支持一键批量转码。
- **事件记录**：门铃、人体检测、开门、关门、异常、存储/设备异常；点击事件直接定位到对应录像时间点。
- **存储管理**：总/已用/剩余容量、录像占用、保留策略（默认永久保存）、空间告警、回收站、完整性检查、存储日志。
- **设备管理**：账号下设备列表、在线状态、固件版本、切换当前设备、连接测试。
- **消息通知**：保存成功/失败、空间不足、设备离线、**低电量阈值提醒**，支持已读/清空。
- **AI 识别**：YuNet 人脸检测 + SFace 特征识别 + HOG 人体检测，无人/已知/未知/多人自动分类，人员库与待确认流程；多人画面中无法自动认定的面孔进入「待确认面孔」队列，按相似度列出已知候选供人工确认归属；模糊/过小面孔经清晰度检测过滤不入库，避免污染人脸库；识别模型已随 Docker 镜像内置（本地直接运行则首次自动下载），完全本地推理、无需联网。
- **系统设置**：系统名称、保存目录、回溯天数、通知开关、低电量阈值。
- **安全防护**：单密码访问 + 会话 Cookie；连续失败 3 次加图形验证码，6 次封禁 IP 30 分钟；所有录像接口后端鉴权。
- **回收站 / 操作日志 / 运行日志**：删除可恢复，关键操作留痕。

## 技术栈

| 模块 | 技术 |
| --- | --- |
| 后端 | Python 3.10+ / FastAPI / Uvicorn |
| 前端 | Vue 3 + Element Plus + ECharts（本地 vendor，无需 Node 构建） |
| 云端接入 | 小米云 API（HTTPS） |
| 视频处理 | ffmpeg（缩略图/时长探测/后台自动转码，随 Docker 镜像内置） |
| 存储 | 本地磁盘或 NAS 共享目录（按天分目录） |
| 部署 | 直接运行 / Docker / Docker Compose（amd64 + arm64） |

## 快速开始

```bash
# 1. 安装依赖（建议使用虚拟环境）
pip install -r requirements.txt

# 2. 启动服务
python main.py
```

打开 <http://localhost:8806>：

1. 首次访问会要求设置访问密码。
2. 进入「云端录像」登录小米账号（需与米家 App 同一账号）。
3. 在「设备管理」确认当前设备，点击「启动自动保存」。
4. 之后新产生的云端事件录像会自动下载到本机保存目录。

> 缩略图与时长依赖 `ffmpeg`。未安装时仍可正常播放和下载，只是不显示缩略图。

## Docker 部署

```bash
# 使用 GitHub Actions 构建的多架构镜像（linux/amd64 + linux/arm64）
docker compose pull
docker compose up -d
```

或本地构建：

```bash
docker compose up -d --build
```

可用 `.env` 覆盖：

```dotenv
APP_PORT=8806
DATA_DIR=./data
TZ=Asia/Shanghai
```

所有数据（配置、凭证、录像、日志、缩略图、回收站）都在 `DATA_DIR` 内；指向 NAS 共享目录即可直接归档到 NAS。

镜像已内置 ffmpeg、YuNet / SFace 两个 ONNX 识别模型（约 39 MB）与 **Intel NEO legacy1 OpenCL 运行时 + OpenVINO 2025.4.1**（amd64），构建与运行均无需再从 GitHub 下载模型或 GPU 运行库。

仅支持 **Intel 核显硬件加速**（不考虑 NVIDIA）：

- **转码**按优先级实测 `h264_vaapi`（VAAPI）→ `h264_qsv`（QSV）→ `libx264`，只有短片真实编码成功才启用该后端，且 VAAPI 与 QSV 状态独立、失败原因分别记录。
- **AI 推理**按优先级实测 **OpenVINO GPU（静态 shape + GPU/CPU 交叉校验）→ OpenCV OpenCL → CPU**。OpenVINO 后端把 YuNet/SFace 固定为静态 shape 编译 GPU（规避 Gen11 动态 shape 输出乱码的 openvino#36831 bug），且探测时用同一输入对比 GPU 与 CPU 输出（YuNet 逐项比对 + SFace 特征余弦 ≥0.99），一致才启用，防止"设备在但结果是错的"；SFace 对齐仍用 OpenCV CPU 实现，GPU 特征与既有特征库同一空间。
- 三条链路相互独立：OpenVINO/OpenCL 失败不影响硬件转码，AI GPU 失败自动回退 CPU 并推送告警。

Intel 核显（如 N5105 / N5015 / N100）启用硬件加速需取消 `docker-compose.yml` 中 `/dev/dri:/dev/dri` 的注释并重启容器（必要时按 `getent group render` 配置 `group_add`），系统设置页可查看当前生效的编码器与推理后端。容器内可执行 `/opt/gpu/check-gpu.sh` 一次输出 DRI 设备、VAAPI、ffmpeg 编码器、OpenCL、OpenVINO 与依赖库的完整链路状态。NEO/OpenVINO 组件版本与 SHA256 见 `IMAGE-VERSIONS.md`（N5105 属 Gen11，必须使用 24.35 legacy1 系列 NEO 包，26.x 常规包仅支持 Gen12+）。

### 进度管理与 CPU / GPU 分工

「任务进度」页面实时展示转码与 AI 识别两条管线的**进行中、排队中、已完成/失败**明细、实时百分比、耗时与预计剩余时间；重启后未完成 AI 队列会自动恢复，不会一直停留在排队中。

系统设置与 AI 识别 → 设置支持分别定制 CPU / GPU 资源：

| 配置 | 说明 | 默认 |
| --- | --- | --- |
| `transcode_mode` | `auto` 优先 GPU / `gpu` 仅硬件编码 / `cpu` 仅 libx264 | `auto` |
| `transcode_workers` | 并行转码任务数 | `2` |
| `transcode_cpu_threads` | 单个 ffmpeg 任务的 CPU 线程数 | `2` |
| `ai_backend` | `auto` 自动探测（OpenVINO GPU → OpenCL → CPU）/ `cpu` 强制 CPU / `gpu` 优先 Intel 核显 / `openvino` 仅 OpenVINO | `auto` |
| `ai_workers` | 并行 AI 分析线程数 | `2` |
| `ai_cpu_threads` | OpenCV 推理线程数 | `2` |
| `cpu_load_limit` | CPU 负载上限（%），超过时暂停派发新任务，`0` 不限载 | `80` |

**N5105 / N5015 等 4 核低功耗 CPU 推荐**：映射 `/dev/dri` → 转码选「GPU 硬件编码」（自动按 VAAPI → QSV 优先级实测选择）、转码并发 1、AI 后端「自动探测」（真实模型推理成功才用 OpenCL GPU，否则回退 CPU）、AI 并发 2、各 CPU 线程数 2、CPU 限载 75%。核显做转码、CPU/GPU 做识别，两条管线并行且不会长期占满 CPU，不影响 NAS 文件共享与其它容器。系统设置页可一键应用该预设。镜像已固化 VAAPI（iHD 驱动）、oneVPL（QSV）、Intel NEO legacy1 OpenCL 运行时与 OpenVINO 2025.4.1，容器重建无需重新安装；容器内可执行 `/opt/gpu/check-gpu.sh` 查看完整 GPU 链路诊断。OpenVINO/OpenCL 失败不影响 VAAPI/QSV 硬件转码。

任务进度页支持对两条管线分别**暂停 / 继续 / 取消排队 / 取消单条**，并展示 `/dev/dri` 节点、OpenCL 设备、实测推理耗时与 CPU 负载；服务重启后未完成的 AI 与转码任务会自动恢复（断点续跑）。

### GPU 异常提醒与诊断

只要 GPU 设备、驱动、硬件编码器实测或 AI 推理调用中任一步失败，系统会：

1. 在「任务进度」「系统设置」「AI 识别」页顶部显示**红色异常提醒**，列出问题标题、具体原因、ffmpeg / OpenCV 报错详情与修复建议，并可展开全部检测明细、点击「重新检测 GPU」。
2. 向「消息通知」推送告警（铃铛会有未读角标），同时在容器日志中输出 `[GPU-ERROR] ...` / `[GPU-WARNING] ...`，可直接用 `docker logs` 查看。
3. 异常记录持久化在 `DATA_DIR/gpu_issues.json`，重启后仍可追溯；告警按问题类型去重冷却，不会刷屏；恢复后可手动清除。

对应接口：`GET /api/gpu/diagnostics?refresh=1`、`POST /api/gpu/alerts/clear`。

镜像地址：`ghcr.io/zhangshengsheng/standalone_saver:latest`

## 目录结构

```
main.py                 启动入口
backend/
  main.py               FastAPI 路由与接口
  cloud.py              小米云登录、事件查询、录像下载、后台守护
  media.py              录像索引、播放、转码、下载、删除、回收站、存储统计
  progress.py           转码 / AI 统一进度管理与实时状态
  auth.py               访问密码、会话、验证码与登录封禁
  config.py             配置读写与默认值
web/
  index.html            单页应用入口
  app.js                Vue 页面与交互
  style.css             界面样式
  vendor/               Vue / Element Plus / ECharts 静态资源
models/                 内置 YuNet / SFace ONNX 识别模型（随镜像打包）
Dockerfile
docker-compose.yml
```

## 配置说明

运行时配置保存在数据目录的 `web_config.json`（已加入 `.gitignore`，不会上传）。常用项：

| 配置 | 说明 | 默认 |
| --- | --- | --- |
| `save_dir` | 录像保存目录 | `lock_videos` |
| `backfill_days` | 启动回溯天数 | `3` |
| `retention_days` | 录像保留天数，`0` 表示永久保存 | `0` |
| `space_warn_percent` | 空间不足告警阈值 | `90` |
| `keep_recycle_days` | 回收站保留天数 | `30` |
| `battery_warn_enabled` | 低电量提醒开关 | `true` |
| `battery_warn_threshold` | 低电量提醒阈值（%） | `20` |
| `notify_web` / `notify_desktop` | 站内 / 浏览器通知 | 开 / 关 |
| `auto_transcode` | 新录像保存后自动转为浏览器可播 H.264 MP4 | `true` |

环境变量：

| 变量 | 说明 |
| --- | --- |
| `WB_DATA_DIR` | 数据根目录（配置、日志、状态），默认项目目录 |
| `WB_BUILTIN_MODEL_DIR` | 内置模型目录，镜像内默认 `/app/models` |
| `WB_MODEL_DIR` | 强制指定模型目录（设置后不再使用内置目录，缺失时在此目录下载） |
| `WB_TRUST_PROXY=1` | 反向代理下按 `X-Forwarded-For` 识别真实 IP |
| `APP_PORT` / `DATA_DIR` / `TZ` | Compose 使用的端口、数据卷、时区 |

接口文档：启动后访问 <http://localhost:8806/api/docs>。

## 安全说明

- 录像属于家庭隐私数据，所有播放、下载、删除接口均在服务端校验会话，不依赖前端隐藏按钮。
- 登录连续失败 3 次启用图形验证码，连续失败 6 次封禁 IP 30 分钟。
- 分享链接可设置有效期，过期自动失效。
- `mi_cloud_auth.json`、`web_config.json`、录像与日志均在 `.gitignore` 中，不会被提交。

## 已知限制

- 录像来源为小米云端事件录像，需账号已开通云存储且设备在线。
- 云端不存在的历史录像无法补拉。
- 未安装 ffmpeg 时无缩略图，也无法自动转码非 H.264 录像（Docker 镜像已内置 ffmpeg）。
- 短信验证码发送过多会触发小米限制（`70022`），需次日再试；已有 xiaomi_miot 登录态时可直接导入，绕过短信验证。

## 免责声明

本项目仅供个人家庭环境学习与自用，请遵守小米 / 鹿客相关服务条款，勿用于未授权访问他人数据。
