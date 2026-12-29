# 应门 · 松果 CAM（Pineacam）

> **一台运行在 MaixCAM2 端侧硬件上的自进化 AgentCamera**  
> 出厂仅内置 1 个原生技能（应门快递接待），运行中由大模型自主生成、隔离验证并经主人审批热挂载 L2 / L3 新能力。

![Hardware](https://img.shields.io/badge/Hardware-MaixCAM2-0A7EA4?style=flat-square)
![Models](https://img.shields.io/badge/Models-MiniCPM--o%205.5%20%2B%20MiniCPM5--15B-6C5CE7?style=flat-square)
![Branch](https://img.shields.io/badge/Branch-main%20(L1%20Base)-2ECC71?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.12%20%7C%203.13-3776AB?style=flat-square)
![License](https://img.shields.io/badge/License-CC%20BY--NC--SA%204.0-E67E22?style=flat-square)

---

## 为什么做松果 CAM？

传统智能硬件存在两个根本局限：
1. **能力固化**：出厂写死什么功能，生命周期内就只能做什么；一旦有新场景需求，只能等待厂商发新版固件。
2. **安全与自由难以兼得**：直接放开大模型去执行任意代码或控制家庭设备，极易引发越权、误操作与凭据泄露。

**松果 CAM（Pineacam）** 探索了一套可落地的端侧 **AgentCamera 自进化软件架构**：
- 将**只读硬件/平台底座**与**运行时自进化技能区**彻底隔离；
- 坚持**出厂最小能力集**：仓库 [`skills/`](skills/) 目录永远只保留唯一的 L1 原生技能 [`skills/delivery/`](skills/delivery/SKILL.md)；
- 通过**声明式工作流（L2）→ 受限沙箱代码生成 + 双模型语音中枢（L3）**的三阶演进，在确保高危设备硬屏蔽、凭据物理隔离与主人飞书审批的前提下，让端侧设备真正具备“持续长出新能力”的生命力。

---

## 仓库分支导航

本仓库按能力演进阶段与配套端清晰划分为 4 个分支：

| 分支 | 定位 | 核心成果与实机验证范围 | 离线复现 |
|---|---|---|---|
| **`main`**（当前） | **L1 · 出厂基座** | 门口真人送件、上门取件、手机尾号核验、MiniCPM-o 5.5 全双工实时对话、1080p30 H.264 原声视频飞书分段回传 | 单元测试 + 状态检查 |
| [`L2`](https://github.com/Rakan-LX/pineacam-agent/tree/L2) | **L2 · 声明式自进化** | 飞书一句话需求 → MiniCPM5-15B 自动编排纯 JSON 工作流 → 静音多分支验收 → 审批免重启热上线（实机验证：开门自动播报南京真实天气） | 一键 `replay.py` + 39 项单测 |
| [`L3`](https://github.com/Rakan-LX/pineacam-agent/tree/L3) | **L3 · 代码级自进化 + 实时语音中枢** | 屏蔽安防设备后发现/授权非安防米家设备 → 读真实协议自主写受限 Python → 多重沙箱与黑盒验收 → 飞书审码上线 → 热挂载至 MiniCPM-o 5.5 实时语音中枢（实机验证：阳台晾衣架语音实控） | 一键 `replay.py` + 44 项单测 |
| [`app`](https://github.com/Rakan-LX/pineacam-agent/tree/app) | **Android 应门伴侣** | 开发板 1080p30 H.264 局域网 RTSP 推流 + Android 平板硬解分屏伴侣 App（本机相机 + 开发板画面同屏预览） | Gradle 构建 APK |

---

## L1 → L2 → L3 三阶能力演进全景

| 对比维度 | L1 · 出厂原生能力 | L2 · 声明式自进化 | L3 · 代码级自进化 + 语音中枢 |
|---|---|---|---|
| **能力来源** | 开发者预置代码 `skills/delivery/` | MiniCPM5-15B 组合已有工具生成 | MiniCPM5-15B 读未知设备协议现场写码 |
| **产物形态** | 原生模块（只读基座） | 纯数据 `SKILL.md` + `workflow.json` | `workflow.json` + 受限 Python `transform.py` + 单元测试 |
| **执行边界** | 平台受控会话与权限门禁 | 受限声明式解释器（零可执行代码） | AST 白名单 + 无网无文件隔离沙箱 + 协议严格校验 |
| **验收机制** | 离线回归测试 + 真机实测 | 模拟时钟/模拟数据源静音全分支验收 | 单元测试 + 隐蔽非法指令黑盒负向探针 |
| **上线方式** | 随出厂固件发布 | 飞书审批后原子热挂载（免重启） | 飞书展示完整源码审批 → 热挂载至运行宿主与实时语音中枢 |
| **实机验证场景** | 真人快递收件 & 上门取件 | 每次开门查询南京真实天气并播报 | 自主接入米家晾衣架 + 全双工语音实时控制与闲聊 |

---

## 整体软件架构

```mermaid
flowchart TB
    Owner["主人交互入口（飞书私聊 / 语音对话）"]

    subgraph SkillLayer["业务技能层（出厂只读 vs 运行时隔离生长）"]
        L1["L1 出厂技能（只读）<br/>skills/delivery/"]
        L2L3["L2 / L3 自进化技能（独立运行时目录）<br/>按摘要版本化管理 · 热切换 · 可回滚"]
    end

    subgraph Platform["核心平台与自进化引擎"]
        Core["核心调度与权限门禁（core/）<br/>会话管理 · SQLite 状态账本 · 飞书投递"]
        Evo["自进化流水线（evolution/）<br/>规划编排 · 受限沙箱 · 黑盒验收 · 审批发布"]
        Tools["通用工具与双模型适配（tools/）<br/>协议适配 · 语音中枢 · 凭据进程隔离"]
    end

    subgraph Hardware["端侧硬件底座（MaixCAM2）"]
        Native["音视频与界面底座（native/ · ui/）<br/>1080p30 H.264 硬编 · 48kHz 实时录放 · 本地屏幕 UI"]
    end

    Owner <--> Core
    Owner <--> Evo
    Core <--> L1
    Core <--> L2L3
    Evo -->|"校验通过 + 主人审批"| L2L3
    L1 <--> Tools
    L2L3 <--> Tools
    Tools <--> Native
```

---

## L1 快递接待核心闭环（`main` 分支）

日常接待完全运行在开发板端，无需电脑中转：

```mermaid
sequenceDiagram
    participant O as 主人（飞书私聊）
    participant C as 松果 CAM（MaixCAM2）
    participant M as MiniCPM-o 5.5
    participant V as 门口访客 / 快递员

    O->>C: 下发收件位置或取件尾号/取件码，点击「开始值守」
    C->>C: 开启 1080p30 H.264 滚动缓存与 48kHz 实时收音
    V->>C: 到达门口并开口对话
    C->>M: 实时抽帧 + 现场语音流
    M-->>C: 语音引导放置 / 询问手机尾号
    C-->>V: 扬声器实时播报回应
    Note over C: 取件场景由板端独立比对尾号，<br/>核验通过后才授权模型播报取件码
    M-->>C: 视觉核实包裹放稳或已取走，触发收尾
    C->>O: 飞书回传核实结论 + 现场原声分段视频
```

### L1 已实机验证的关键特性
- **收件与取件双模式**：
  - **收件**：自动引导快递员放至指定位置，确认包裹放稳、手已松开后自动结束值守。
  - **上门取件**：访客报出寄件人手机后四位，由板端独立完成核验后才下发取件码播报，并二次视觉复核包裹已被取走。
- **原声录像智能分段回传**：主路 1080p30 H.264 硬件编码滚动缓存，完整保留对话前后上下文画面；超长视频自动按时长与大小分段回传，文本结论与每段视频送达状态分开追踪。
- **低延迟流畅对话**：音频链路采用预缓冲与提前写入策略，显著改善端侧播报断流与首字吞音；板端屏幕同步显示实时画面、表情与值守状态。
- **隐私与权限底线**：仅响应已配对主人的授权私聊；未开启值守时麦克风保持关闭；所有真实凭据、审批记录与现场录像严格保存在仓库外部。

---

## 硬件与模型栈

| 组件 | 选型 / 角色 |
|---|---|
| **端侧硬件** | MaixCAM2（板端采集、H.264 硬件编码、48 kHz 音频录放、本地触控屏） |
| **前台实时多模态脑** | **MiniCPM-o 5.5**（负责 L1 门口实时视听接待，以及 L3 全双工实时语音中枢） |
| **后台自进化工程脑** | **MiniCPM5-15B-A2.5B**（负责 L2 声明式工作流编排与 L3 受限代码自主开发） |
| **远程交互入口** | 飞书私聊机器人（任务下发、值守卡片、技能审批、启停控制与视频回传） |

---

## 仓库目录结构

```text
pineacam-agent/
├── main.py              状态查看、离线回放与无界面值守入口
├── core/                任务会话、SQLite 状态存储、事件调度、权限门禁与飞书回传
├── native/              MaixCAM2 相机采集、音频实时录放与 H.264 视频分段封装
├── tools/               模型服务接口、飞书卡片交互与公共能力适配
├── skills/
│   └── delivery/        出厂唯一 L1 原生技能（SKILL.md / 业务决策 / 实时接待指令）
├── evolution/           技能工作流解释器、受限沙箱与审批发布底座
├── ui/                  开发板本地预览界面与局域网脱敏状态同步
├── tests/               离线单元测试、模拟接待与实时播放回归测试
└── LICENSE              CC BY-NC-SA 4.0 开源协议
```

---

## 零硬件快速离线验证

在仓库根目录执行（推荐 Python 3.12 或 3.13，接待测试依赖 `numpy` 与 `pillow`）。下列命令完全基于模拟模型与合成音视频数据，**无需开发板、无需飞书账号、无需模型密钥**：

```bash
# 1. 核对出厂技能清单（确认仅预置唯一 L1 技能 delivery）
python -B main.py inspect --state ./runtime/offline.sqlite3

# 2. 运行 L1 收件、上门取件与实时播放离线回归测试
python -B -m unittest tests.test_delivery_live tests.test_delivery_pickup_live tests.test_realtime_speaker
```

正常输出示例：
- `inspect` 返回：`{"exists": false, "factory_skill": "delivery", "factory_version": "1"}`
- 单元测试全部 `OK`

---

## L4 → LN · 把未来交给 MiniCPM（开放演进愿景）

> **声明**：本仓库当前已完成并真机验证的交付范围为 **L1（出厂快递接待）、L2（声明式天气播报）、L3（自主写码接入米家晾衣架 + 实时语音中枢）**。以下 **L4 → LN** 为基于同一套自进化底座的后续开放演进方向。

松果 CAM 真正想交付的不是某几个固定功能，而是一套**让端侧硬件持续生长的底层范式**：出厂永远只保留极简的 L1 基座，随着 MiniCPM 多模态理解、自主编程与端侧推理能力的不断进化，同一台相机将在安全沙箱与主人审批边界内，向 **`LN` 的无限可能**自然生长：

```mermaid
flowchart LR
    L1["L1 · 出厂基座<br/>唯一原生快递接待<br/>（已实机验证）"]
    L2["L2 · 声明式自进化<br/>一句话编排工作流<br/>（已实机验证）"]
    L3["L3 · 代码级自进化<br/>读协议写码 + 实时语音中枢<br/>（已实机验证）"]
    LN["L4 → LN · 无限可能<br/>把未来的创意交给 MiniCPM<br/>（开放演进方向）"]

    L1 --> L2 --> L3 -.-> LN
```

- **更多非安防家居自主接入**：灯光、窗帘、加湿器、风扇、扫地机等任意标准协议设备，无需预先适配，说一句话即可发现、授权、现场写码并挂载进语音中枢；
- **跨设备场景联动**：由模型自主编排“视觉事件 + 传感器 + 多家电”协同规则（例如识别回家自动开灯拉窗帘、离家提醒忘关设备）；
- **主动式视觉关怀**：面向宠物看护、独居老人跌倒/久未活动提醒、学习专注陪伴等长尾居家场景，由主人一句话定制专属技能；
- **安全可分享的技能生态**：经过沙箱与黑盒验证的声明式/受限技能包支持脱敏归档与离线复现，让每个用户的创意都能被安全复用。

**出厂只有 1 个技能，其余的无限可能，交给 MiniCPM。**

---

## 常见问题（FAQ）

**Q：为什么 `skills/` 目录下只有 `delivery`，看不到天气和晾衣架？**  
A：这正是本项目的核心架构原则——`skills/` 是**出厂只读 L1 目录**，自进化生成的 L2/L3 技能在设备运行时写入独立数据区，不会篡改出厂源码。为了便于开源复现，实机上由模型亲手生成的 L2/L3 真实产物已脱敏归档在对应分支的 `docs/demos/` 目录中，可一键离线回放验证。

**Q：仓库里为什么没有配置文件、API Key 或米家设备 ID？**  
A：出于安全与隐私原则，所有凭据、令牌、设备标识与运行时数据库均不入库；演示归档分支中统一使用 `credentials/.gitkeep` 与 `runtime/.gitkeep` 占位。

---

## 致谢与第三方开源许可

本项目的实现依托以下优秀的开源项目与平台生态（本仓库**未包含**第三方源码，运行与部署时请同时遵守各依赖项自身的开源许可或服务条款）：

- **模型与硬件平台**：[OpenBMB / 面壁智能](https://github.com/OpenBMB)（MiniCPM-o 5.5、MiniCPM5-15B-A2.5B）、[Sipeed MaixPy / MaixCDK](https://github.com/sipeed/MaixPy)（Apache-2.0）
- **消息通道**：[BotMux](https://github.com/deepcoldy/botmux)
- **音视频与基础库**：[SpeexDSP](https://github.com/xiph/speexdsp)（BSD-3-Clause）、[libjpeg-turbo](https://github.com/libjpeg-turbo/libjpeg-turbo)（BSD-3-Clause / IJG）、[PyAV](https://github.com/PyAV-Org/PyAV)（BSD-3-Clause）、[FFmpeg](https://ffmpeg.org/)（运行时外部依赖，LGPL / GPL）、[NumPy](https://numpy.org/)（BSD-3-Clause）、[Pillow](https://python-pillow.org/)（MIT-CMU）、[websockets](https://github.com/python-websockets/websockets)（BSD-3-Clause）

---

## 开源协议

本项目采用 **[CC BY-NC-SA 4.0（署名-非商业性使用-相同方式共享 4.0 国际）](LICENSE)** 协议开源：允许个人学习、研究与非商业用途使用及修改（需署名并以相同协议分享），**明确禁止任何形式的商业用途**。如需商业授权，请联系项目作者。
