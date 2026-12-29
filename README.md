# 应门伴侣 · 松果 CAM（`app` · Android 平板伴侣）

> **无需电脑中转：平板直连开发板 1080p30 H.264 画面，双视角同屏呈现「应门」实机状态**  
> 本分支包含 MaixCAM2 开发板局域网 RTSP 实时画面转发支持与原生 Android 伴侣 App（[`android/`](android/)）。

![Platform](https://img.shields.io/badge/Android-8.0%2B-3DDC84?style=flat-square)
![Video](https://img.shields.io/badge/Stream-1080p30%20H.264%20RTSP-0A7EA4?style=flat-square)
![Branch](https://img.shields.io/badge/Branch-app%20Companion-F39C12?style=flat-square)
![License](https://img.shields.io/badge/License-CC%20BY--NC--SA%204.0-E67E22?style=flat-square)

---

## 仓库分支导航

| 分支 | 定位 | 核心成果与实机验证范围 |
|---|---|---|
| [`main`](https://github.com/Rakan-LX/pineacam-agent/tree/main) | **L1 · 出厂基座** | 出厂唯一原生技能 `skills/delivery/`（门口收件、上门取件、尾号核验与原声录像回传） |
| [`L2`](https://github.com/Rakan-LX/pineacam-agent/tree/L2) | **L2 · 声明式自进化** | 飞书需求 → MiniCPM5-15B 编排纯 JSON 工作流 → 静音全分支验收 → 审批热上线 |
| [`L3`](https://github.com/Rakan-LX/pineacam-agent/tree/L3) | **L3 · 代码级自进化 + 实时语音中枢** | 非安防米家设备发现/授权 → 读协议自主写受限 Python → 热挂载至 MiniCPM-o 5.5 实时语音中枢 |
| **`app`**（当前） | **Android 应门伴侣** | 开发板 1080p30 H.264 RTSP 推流 + Android 平板硬解分屏伴侣 App |

---

## 系统协同流程

```mermaid
flowchart LR
    subgraph Board["松果 CAM（MaixCAM2）"]
        Cam["1080p30 H.264 主路编码"]
        Pair["屏幕现场生成 6 位限时配对码"]
        State["脱敏运行状态（表情 / 声波 / 时间 / 提示）"]
    end

    subgraph Tablet["Android 平板 · 应门伴侣 App"]
        Local["左半屏 · CameraX 本机相机<br/>支持前后镜头切换"]
        Remote["右半屏 · Media3 / MediaCodec 硬解<br/>本地绘制 640×480「应门」实时 UI"]
        Mode["交互布局<br/>分屏 · 画中画 · 全屏 · 主副互换 · 无控件录制"]
    end

    Cam -->|"局域网 RTSP（配对后放行）"| Remote
    State -->|"脱敏状态同步"| Remote
    Pair -.->|"人工输入核验"| Remote
    Local --> Mode
    Remote --> Mode
```

---

## 核心功能矩阵

| 能力模块 | 详细说明 |
|---|---|
| **硬件解码直连** | 直接拉取开发板已有 1080p30 H.264 主路编码流，由安卓本机 Media3 + MediaCodec 硬件解码，保留板端时间戳与实测帧率，低延迟、低功耗 |
| **双视角多布局** | 默认左右等分（左：本机 CameraX 相机，右：开发板「应门」实时画面），横竖屏自适应；支持画中画、单画面全屏、主副画面一键互换 |
| **纯净演示录制** | 轻点主画面一键隐藏所有控制浮层，配合安卓系统录屏即可直接录制干净的双视角演示素材 |
| **脱敏状态同步** | 同步开发板当前表情、收音声波与访客提示，在平板端本地渲染高清 UI 叠加层 |
| **局域网安全配对** | 配对前拒绝任何视频流输出；6 位限时连接码仅在开发板屏幕显示且仅驻留内存不落盘；支持单设备绑定与板端一键停止推流 |

---

## 技术栈与构建指南

- **Android 技术栈**：Kotlin、Jetpack Compose、CameraX、AndroidX Media3（RTSP + MediaCodec 硬件解码）
- **构建环境**：JDK 17、Android SDK 35、Gradle 8.11.1（运行支持 Android 8.0 及以上）

在仓库根目录执行构建：

```bash
gradle -p android :app:assembleDebug
```

编译生成的安装包位于 `android/app/build/outputs/apk/debug/app-debug.apk`。  
详细配对与连接步骤参见 [`android/README.md`](android/README.md)。

---

## 致谢与第三方开源许可

本分支的板端推流与 Android 伴侣 App 依托以下优秀的开源项目（本仓库**未包含**第三方源码，构建与使用时请同时遵守各依赖项自身的开源协议）：

- **硬件平台**：[Sipeed MaixPy / MaixCDK](https://github.com/sipeed/MaixPy)（Apache-2.0）
- **Android 生态库**：[Kotlin & kotlinx.coroutines](https://github.com/JetBrains/kotlin)、[Jetpack Compose](https://developer.android.com/jetpack/compose)、[CameraX](https://developer.android.com/training/camerax)、[AndroidX Media3](https://github.com/androidx/media)、[OkHttp](https://github.com/square/okhttp)（均为 Apache-2.0）

---

## 开源协议

本项目采用 **[CC BY-NC-SA 4.0（署名-非商业性使用-相同方式共享 4.0 国际）](LICENSE)** 协议开源：允许个人学习、研究与非商业用途使用及修改（需署名并以相同协议分享），**明确禁止任何形式的商业用途**。如需商业授权，请联系项目作者。
