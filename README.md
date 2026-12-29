# 应门 · 松果 CAM（`L2` · 声明式自进化）

> **无需写一行代码、无需重启设备：飞书一句话，让相机自己“学会”开门播报实时天气**  
> 本分支在 L1 出厂基座之上落地了完整的 **L2 声明式自进化闭环**，并归档了实机上由 **MiniCPM5-15B-A2.5B** 亲手生成的技能产物与零硬件一键复现脚本。

![Hardware](https://img.shields.io/badge/Hardware-MaixCAM2-0A7EA4?style=flat-square)
![Models](https://img.shields.io/badge/Models-MiniCPM5--15B%20%2B%20MiniCPM--o%205.5-6C5CE7?style=flat-square)
![Branch](https://img.shields.io/badge/Branch-L2%20Declarative%20Evolution-3498DB?style=flat-square)
![Tests](https://img.shields.io/badge/Offline%20Tests-39%20Passing-2ECC71?style=flat-square)
![License](https://img.shields.io/badge/License-CC%20BY--NC--SA%204.0-E67E22?style=flat-square)

---

## 仓库分支导航

| 分支 | 定位 | 核心成果与实机验证范围 |
|---|---|---|
| [`main`](https://github.com/Rakan-LX/pineacam-agent/tree/main) | **L1 · 出厂基座** | 出厂唯一原生技能 `skills/delivery/`（门口收件、上门取件、尾号核验与原声录像回传） |
| **`L2`**（当前） | **L2 · 声明式自进化** | 飞书自然语言 → MiniCPM5-15B 编排纯 JSON 工作流 → 静音全分支验收 → 审批免重启热上线 + 实机南京天气产物归档 |
| [`L3`](https://github.com/Rakan-LX/pineacam-agent/tree/L3) | **L3 · 代码级自进化 + 实时语音中枢** | 非安防米家设备发现/授权 → 读协议自主写受限 Python → 多重沙箱与黑盒验收 → 热挂载至 MiniCPM-o 5.5 实时语音中枢 |
| [`app`](https://github.com/Rakan-LX/pineacam-agent/tree/app) | **Android 应门伴侣** | 开发板 1080p30 H.264 RTSP 推流 + Android 平板硬解分屏伴侣 App |

---

## L2 声明式自进化闭环（真机全链路跑通）

L2 解决的核心问题是：**当设备已具备基础工具（如门磁事件、公开天气预报、设备语音），如何让 Agent 根据主人一句话，安全、可验证地组合出一个长期运行的新技能？**

```mermaid
sequenceDiagram
    participant O as 主人（飞书私聊）
    participant A as MiniCPM5-15B（自进化开发引擎）
    participant H as 板端技能宿主（校验 & 热加载）
    participant D as 实机门磁 + 扬声器

    O->>H: 下发自然语言需求（触发条件、生效时段、三套温度话术）
    H->>A: 注入当前可用工具清单与权限边界
    A-->>H: 产出纯数据候选包（SKILL.md + workflow.json）
    H->>H: 静音自动化验收（模拟时钟 + 模拟天气，遍历有雨/阵雨/晴天/不可用）
    H->>O: 发送待审批卡片（展示模拟播报台词、权限清单、生效时段）
    O->>H: 回复「上线 编号」→ 回复「启用 技能@版本 天数」
    H->>H: 写入独立运行时版本目录并原子热切换（不中断相机预览）
    D->>H: 真实推开入户门
    H->>D: 查询南京实时天气并清晰播报完整问候与带伞提醒
```

---

## L2 关键架构与实机工程亮点

1. **严格区分「出厂代码」与「进化产物」**
   - 仓库 [`skills/`](skills/) 目录依然只保留 L1 快递技能 [`skills/delivery/`](skills/delivery/SKILL.md)，自进化引擎被机制禁止修改出厂源码。
   - L2 新技能作为独立版本化产物写入设备运行时目录，支持按版本启停、热更新与随时回滚。
2. **纯数据声明式边界（零可执行代码风险）**
   - 模型在 L2 阶段只能生成声明式 JSON 工作流（`workflow.json`），所有条件分支、字段取值与工具调用均由受限解释器按白名单校验执行，绝不允许执行任意脚本或越权外发消息/录像。
3. **上线前强制静音全分支验收**
   - 候选技能必须先通过平台内置的静音回放门禁：在无网络、无外放的隔离环境中遍历「有雨 / 阵雨降温 / 晴天无雨 / 预报不可用」全部路径，校验话术合法性与异常兜底，未通过则自动退回模型重做，绝不向主人提交坏草稿。
4. **实机体验深度打磨**
   - **工具与业务时段解耦**：入户门磁工具保持全天可用，具体生效时段与播报频次（单次 / 不限次）完全由主人下发需求时动态指定。
   - **预览共存热上线**：采用独立忙锁与声卡冲突检测，板端开着「应门」实时画面预览时即可直接热上线并正常语音播报，无需重启或退出预览。
   - **清晰首字播报**：在音频播放链路中加入首尾静音缓冲，解决端侧功放冷唤醒导致的首字模糊问题。

---

## 实机生成产物归档（`docs/demos/l2-door-weather/`）

以下文件全部提取自 MaixCAM2 实机运行中由 **MiniCPM5-15B-A2.5B** 自主生成并实拍通过的真实 L2 技能包（已脱敏）：

| 归档路径 | 说明 |
|---|---|
| [`docs/demos/l2-door-weather/door_weather_report/SKILL.md`](docs/demos/l2-door-weather/door_weather_report/SKILL.md) | 模型生成的技能说明 |
| [`docs/demos/l2-door-weather/door_weather_report/workflow.json`](docs/demos/l2-door-weather/door_weather_report/workflow.json) | 模型生成的真实声明式工作流（含 `23:00-23:55` 自定义时段、三分支条件判断与自定义问候语） |
| [`docs/demos/l2-door-weather/replay.py`](docs/demos/l2-door-weather/replay.py) | 直接调用仓库核心校验器与工作流解释器的零硬件离线复现脚本 |
| [`docs/demos/l2-door-weather/credentials/.gitkeep`](docs/demos/l2-door-weather/credentials/.gitkeep) | 凭据目录占位（配合 `.gitignore` 防止真实密钥误提交） |
| [`docs/demos/l2-door-weather/runtime/.gitkeep`](docs/demos/l2-door-weather/runtime/.gitkeep) | 运行时状态目录占位 |

### 实机生成技能的真实行为摘要
- **触发事件**：`contact_entry_opened`（入户门打开）
- **生效时段**：`23:00 - 23:55`（`Asia/Shanghai`），`once_per_day: false`（不限播报次数）
- **权限范围**：仅限 `contact_entry`、`city_weather`、`speak`（禁止录像、禁止外发飞书消息）

---

## 零硬件、零凭据一键离线复现

克隆本分支后，在仓库根目录直接执行（无需开发板、无需飞书或米家账号、无需网络）：

```bash
# 1. 离线复现实机生成的 L2 南京天气技能（校验权限并回放 4 种天气场景）
python -B docs/demos/l2-door-weather/replay.py

# 2. 运行 L2 全套核心单元测试（39 项测试）
python -B -m unittest tests.test_agent_city tests.test_skill_inbox tests.test_skill_hot_reload tests.test_contact
```

### `replay.py` 预期复现输出

```text
[OK] Skill package verified: door_weather_report (level=2)
[OK] Capabilities: city_weather, contact_entry, speak
[OK] Window: {'end': '23:55', 'start': '23:00', 'timezone': 'Asia/Shanghai'} | once_per_day=False

--- Offline Scenario Replay ---
  [有雨（默认样本）] (23:00 开门) -> 你好，我是你的应门管家松果。南京今天多云，最低8度，最高16度，16点左右有雨，出门记得带伞，一路顺风。
  [阵雨降温] (23:00 开门) -> 你好，我是你的应门管家松果。南京今天阵雨，最低-3度，最高10度，19点左右有雨，出门记得带伞，一路顺风。
  [晴天无雨] (23:00 开门) -> 你好，我是你的应门管家松果。南京今天晴，最低0度，最高9度，今天不用带伞，祝你诸事顺遂，一路顺风。
  [天气不可用] (23:00 开门) -> 你好，我是你的应门管家松果。暂时没查到南京天气，出门前记得看一眼窗外，一路顺风。

ALL L2 OFFLINE REPLAY CHECKS PASSED.
```

---

## 致谢与第三方开源许可

本项目的实现依托以下优秀的开源项目与数据服务（本仓库**未包含**第三方源码，运行与部署时请同时遵守各依赖项自身的开源许可或服务条款）：

- **模型与硬件平台**：[OpenBMB / 面壁智能](https://github.com/OpenBMB)（MiniCPM5-15B-A2.5B、MiniCPM-o 5.5）、[Sipeed MaixPy / MaixCDK](https://github.com/sipeed/MaixPy)（Apache-2.0）
- **消息通道与智能家居协议**：[BotMux](https://github.com/deepcoldy/botmux)、[Xiaomi Home / MIoT](https://github.com/XiaoMi/ha_xiaomi_home)（BSD-3-Clause）
- **公开气象数据源**：Weather data by [Open-Meteo.com](https://open-meteo.com/)（CC BY 4.0，非商业免费使用）
- **音视频与基础库**：[SpeexDSP](https://github.com/xiph/speexdsp)（BSD-3-Clause）、[libjpeg-turbo](https://github.com/libjpeg-turbo/libjpeg-turbo)（BSD-3-Clause / IJG）、[PyAV](https://github.com/PyAV-Org/PyAV)（BSD-3-Clause）、[FFmpeg](https://ffmpeg.org/)（运行时外部依赖，LGPL / GPL）、[NumPy](https://numpy.org/)（BSD-3-Clause）、[Pillow](https://python-pillow.org/)（MIT-CMU）、[websockets](https://github.com/python-websockets/websockets)（BSD-3-Clause）

---

## 开源协议

本项目采用 **[CC BY-NC-SA 4.0（署名-非商业性使用-相同方式共享 4.0 国际）](LICENSE)** 协议开源：允许个人学习、研究与非商业用途使用及修改（需署名并以相同协议分享），**明确禁止任何形式的商业用途**。如需商业授权，请联系项目作者。
