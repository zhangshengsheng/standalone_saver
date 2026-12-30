# 镜像版本与组件固化记录

> 原则：所有组件固定版本 + 来源 + SHA256，保证镜像可重复构建。
> 每次更新镜像版本号（backend/main.py `APP_VERSION`），并在此追加记录。

## 当前镜像版本

| 镜像版本 | APP_VERSION | 日期 | 变更 |
|---|---|---|---|
| 2.3.0 | 2.3.0 | 2026-12-30 | 新增 OpenVINO GPU 推理后端；固化 Intel NEO legacy1 运行时 |

## 基础镜像

| 组件 | 固定内容 |
|---|---|
| 基础镜像 | `python:3.12-slim-trixie`（Debian 13 Trixie） |
| 架构 | linux/amd64 + linux/arm64（GitHub Actions 多架构构建） |
| Python | 3.12（基础镜像内置） |

## 转码（VAAPI/QSV）用户态依赖

| 组件 | 版本 | 来源 |
|---|---|---|
| intel-media-va-driver | Debian Trixie 仓库版 | deb.debian.org |
| libvpl2 / libmfx-gen1.2 | Debian Trixie 仓库版 | deb.debian.org |
| vainfo / libva2 / libva-drm2 | Debian Trixie 仓库版 | deb.debian.org |

## AI 推理：OpenVINO + Intel NEO（OpenCL）运行时

> 关键依据：
> - N5105（Jasper Lake，Gen11，PCI 8086:4e61）自 compute-runtime 24.35.30872.22 起
>   归入 legacy 平台，**必须使用 legacy1 系列包**；26.x 常规包仅支持 Gen12+。
>   来源：intel/compute-runtime `documentation/LEGACY_PLATFORMS.md`。
> - Gen11 上动态 shape 卷积模型经 OpenVINO GPU 会输出乱码
>   （openvinotoolkit/openvino#36831）；**静态 shape 下 GPU 与 CPU 结果一致**。
>   本项目因此把 YuNet/SFace reshape 为静态 shape 并做 GPU/CPU 交叉校验。

| 组件 | 版本 | 来源 | SHA256 |
|---|---|---|---|
| openvino (pip) | 2025.4.1 | PyPI（仅 x86_64 安装） | — |
| intel-igc-core_1.0.17537.24_amd64.deb | 1.0.17537.24 | github.com/intel/intel-graphics-compiler/releases/tag/igc-1.0.17537.24 | `c1e1ecdfe2064c047c552651cfdcdafc504f2033afafba65654338b880048b67` |
| intel-igc-opencl_1.0.17537.24_amd64.deb | 1.0.17537.24 | 同上 | `dd016400f87fa2b6a9fa9fbcca7eb4a2629174a29de679709f9bec5cede88b0e` |
| libigdgmm12_22.5.0_amd64.deb | 22.5.0 | github.com/intel/compute-runtime/releases/tag/24.35.30872.36 | `cc29d14df83cff1b3c6a66baa39257f0211b168ab43a99c2dc62a3734431bc23` |
| intel-opencl-icd-legacy1_24.35.30872.36_amd64.deb | 24.35.30872.36 | 同上 | `bbe71e4f414259e06a10cde72c29a2bd78d41b2bb2f6f8463b1806797fe66e85` |

- 官方校验文件：`ww35.sum`（同步保存于 `vendor/intel-neo/ww35.sum`）。
- deb 固化位置：`vendor/intel-neo/`，仅 amd64 构建时安装。
  例外说明：
  1. `intel-igc-opencl_1.0.17537.24_amd64.deb`（约 117MB）超 GitHub 单文件
     100MB 限制，改为 **Dockerfile 构建期从官方 release 下载并 SHA256 校验**，
     校验值固化在 Dockerfile 中，构建同样可复现。
  2. `libigdgmm12_22.5.0_amd64.deb` **不再安装**：icd-legacy1 对 gmmlib 的依赖
     为 `libigdgmm12 (>= 22.5.0)` 非精确版本，Debian Trixie 仓库自带更新版本
     （已随 intel-media-va-driver 安装）；再装 22.5.0 属"降级"会被 apt 拒绝。
     vendor/ 内仅保留存档，实际使用仓库版本（gmmlib 22.x 同 soname ABI 兼容）。
- 未安装 Ubuntu 发行版的 NEO 包；未把 Mesa Rusticl 当作 Intel NEO（镜像不含
  `mesa-opencl-icd`）。

## AI 模型（随镜像内置）

| 模型 | 文件 | SHA256 |
|---|---|---|
| YuNet 人脸检测 | `models/face_detection_yunet_2023mar.onnx` | `8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4` |
| SFace 人脸特征 | `models/face_recognition_sface_2021dec.onnx` | `0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79` |

## 验证记录

- 2026-12-30：本地（OpenVINO 2025.4.1 CPU 插件）验证 ov_engine 与
  cv2.FaceDetectorYN / FaceRecognizerSF 输出一致性：
  - 640x640 检测：max diff 0.00002（逐位一致）
  - 640x400（补边差异场景）：坐标差 ≤1.74px，score 差 ≤0.0006
  - SFace 特征：与 cv2 CPU 余弦相似度 1.000000
  - 竖屏 >640 缩放还原路径：坐标在界内，无异常
- NAS 容器内待执行：`/opt/gpu/check-gpu.sh`（VAAPI + OpenCL + OpenVINO 链路一次输出）。
