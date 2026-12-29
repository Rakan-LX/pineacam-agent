# 应门 · 松果 CAM（`L3` · 代码级自进化 + 实时语音中枢）

> **出厂不认识你家的晾衣架，也没有一行晾衣架硬编码代码**  
> 后台 **MiniCPM5-15B-A2.5B** 自主发现设备、读懂协议、现场写码过沙箱；前台 **MiniCPM-o 5.5** 实时语音中枢自动热挂载新工具，让你像跟智能音箱对话一样直接语音控制家里的米家设备。

![Hardware](https://img.shields.io/badge/Hardware-MaixCAM2-0A7EA4?style=flat-square)
![Models](https://img.shields.io/badge/Dual%20Models-MiniCPM5--15B%20%2B%20MiniCPM--o%205.5-6C5CE7?style=flat-square)
![Branch](https://img.shields.io/badge/Branch-L3%20Code%20Evolution%20%2B%20VoiceHub-9B59B6?style=flat-square)
![Tests](https://img.shields.io/badge/Offline%20Tests-50%20Passing-2ECC71?style=flat-square)
![License](https://img.shields.io/badge/License-CC%20BY--NC--SA%204.0-E67E22?style=flat-square)

---

## 仓库分支导航

| 分支 | 定位 | 核心成果与实机验证范围 |
|---|---|---|
| [`main`](https://github.com/Rakan-LX/pineacam-agent/tree/main) | **L1 · 出厂基座** | 出厂唯一原生技能 `skills/delivery/`（门口收件、上门取件、尾号核验与原声录像回传） |
| [`L2`](https://github.com/Rakan-LX/pineacam-agent/tree/L2) | **L2 · 声明式自进化** | 飞书需求 → MiniCPM5-15B 编排纯 JSON 工作流 → 静音全分支验收 → 审批热上线 |
| **`L3`**（当前） | **L3 · 代码级自进化 + 实时语音中枢** | 屏蔽安防设备后发现/授权非安防米家设备 → 读真实协议自主写受限 Python → 多重沙箱与黑盒验收 → 热挂载至 MiniCPM-o 5.5 实时语音中枢实控晾衣架 |
| [`app`](https://github.com/Rakan-LX/pineacam-agent/tree/app) | **Android 应门伴侣** | 开发板 1080p30 H.264 RTSP 推流 + Android 平板硬解分屏伴侣 App |

---

## 双模型协同架构：后台写工具，前台实时用

为了让端侧 Agent 同时具备**“深度思考写代码”**与**“低延迟全双工语音对话”**两种能力，L3 采用**双脑解耦 + 运行时热挂载**设计：

```mermaid
flowchart LR
    subgraph DevBrain["后台工程脑 · MiniCPM5-15B-A2.5B（造工具）"]
        Req["1. 飞书接收接入需求"]
        Disc["2. 屏蔽安防设备<br/>列出非安防候选"]
        Auth["3. 主人「授权设备 N」<br/>拉取脱敏 MIoT-Spec"]
        Code["4. 自主编写受限 Python<br/>transform.py + 单测"]
        Gate["5. 四重安全门禁<br/>AST + 隔离沙箱 + 黑盒探针 + 飞书审码"]
        Req --> Disc --> Auth --> Code --> Gate
    end

    Store[("运行时技能仓库<br/>版本隔离 · SHA-256 摘要 · 热切换")]

    subgraph VoiceBrain["前台感官脑 · MiniCPM-o 5.5（用工具 & 聊天）"]
        Hub["实时语音对话中枢<br/>tools/voice_hub.py"]
        Mount["启动时自动扫描并动态挂载<br/>全部已启用的 L3 技能"]
        Talk["全双工语音对话<br/>日常聊天 + 实控米家设备"]
        Hub --> Mount --> Talk
    end

    Gate -->|"主人审批上线 & 启用"| Store
    Store -.->|"零重启热发现"| Mount
```

---

## L3 端到端交互闭环（真机实拍验证）

```mermaid
sequenceDiagram
    participant O as 主人（飞书 / 语音）
    participant W as 独立凭据进程（隔离 DID 与密钥）
    participant E as MiniCPM5-15B（工程脑）
    participant S as 隔离沙箱 & 黑盒验收门禁
    participant V as MiniCPM-o 5.5（实时语音中枢）

    O->>E: 飞书发送「帮我接入家里的晾衣架，支持开灯/关灯/上升/下降」
    E->>W: 请求搜索非安防设备（门锁/摄像头/安防自动屏蔽）
    W-->>O: 返回脱敏候选列表「1. 晾衣架 (xiaomi.airer.pro3)」
    O->>W: 回复「授权设备 1」
    W-->>E: 仅返回脱敏后的公开 MIoT-Spec（绝不暴露 DID/Token）
    E->>S: 提交自主编写的 transform.py + workflow.json + 单元测试
    S->>S: AST 白名单 → Linux 隔离沙箱执行 → 隐蔽非法指令负向探针
    S->>O: 飞书展示完整源码与测试结果，请求审批
    O->>S: 回复「上线 1」→「启用 airer_ctrl@1 7天」
    O->>V: 发送「开启语音对话」，直接开口说「开灯 / 下降 / 上升 / 关灯」
    V->>W: 调用已挂载的 airer_ctrl 技能，真实控制阳台晾衣架并语音回复
```

---

## 为什么敢让 AI 现场写代码并控制真设备？

1. **零家电硬编码，纯通用协议适配**（`tools/miot_device.py`）  
   平台不写死任何具体家电逻辑，仅提供通用 MIoT 协议读写与严格 Spec 校验（类型、枚举值、数值范围、读写权限），确保模型绝不能发出越界参数。
2. **高危设备硬屏蔽 + 凭据物理隔离**（`tools/miot_device_worker.py`）  
   门锁、摄像头、安防报警、网关、传感器等高危品类在设备发现与控制层均硬编码拦截；米家凭据与真实设备标识隔离在独立低权进程中，大模型与沙箱永远接触不到任何密钥。
3. **四重安全门禁，缺一不可**（`evolution/sandbox.py`、`evolution/publisher.py`）  
   - **静态门禁**：受限 Python AST 语法白名单（禁止 `import`、文件、网络、反射与危险内置函数）；
   - **执行隔离**：独立子进程 + Linux 降权与 CPU/内存/文件描述符资源上限；
   - **独立黑盒验收**：自动注入未见非法指令与空指令探针，验证绝不会崩溃或误触发设备写入；
   - **人机审批**：将模型编写的真实源码完整发到飞书，由主人人工审码批准后方可上线。
4. **无缝融合实时语音中枢**（`tools/voice_hub.py`）  
   语音中枢与开发板「应门」相机预览界面无冲突共存，支持自然闲聊、天气查询与动态挂载的全部 L3 设备控制技能，并支持同步录音留档。

---

## 实机生成的真实 L3 源码展示（`docs/demos/l3-airer-ctrl/`）

出厂 [`skills/`](skills/) 目录始终只保留 L1 [`skills/delivery/`](skills/delivery/SKILL.md)。实机上由 **MiniCPM5-15B-A2.5B** 阅读 `xiaomi.airer.pro3` 真实 MIoT-Spec 后自主编写并实控通过的原始 `transform.py`（完整归档于 [`docs/demos/l3-airer-ctrl/v1-board-original/transform.py`](docs/demos/l3-airer-ctrl/v1-board-original/transform.py)）：

```python
def transform(data):
    cmd = data.get('command', '').strip().lower()
    if cmd in ('开灯','打开灯','晾衣架开灯','开灯 ','灯开'):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': True, 'speech': '晾衣架灯已打开'}
    if cmd in ('关灯','关闭灯','晾衣架关灯','关灯 ','灯关'):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': False, 'speech': '晾衣架灯已关闭'}
    if cmd in ('上升','上升晾衣架','晾衣架上升','上升 '):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 1, 'speech': '晾衣架正在上升'}
    if cmd in ('下降','下降晾衣架','晾衣架下降','下降 '):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 2, 'speech': '晾衣架正在下降'}
    return {'ok': False, 'speech': '不支持的指令，请说开灯、关灯、上升或下降'}
```

完整归档目录清单（按不可变版本严格分离原始产物与修复版，均带可验证 SHA-256 摘要）：
- [`v1-board-original/`](docs/demos/l3-airer-ctrl/v1-board-original/SKILL.md)：100% 原始实机生成产物（含 `bundle.json` 与原始摘要 `06e95d4f...`）
- [`v2-feedback-fix/`](docs/demos/l3-airer-ctrl/v2-feedback-fix/SKILL.md)：保留同一份模型编写的 `transform.py`，升级支持 `CONFIRMED / ACCEPTED / FAILED / UNKNOWN` 四态回执与可读属性状态回读确认
- [`airer_spec.json`](docs/demos/l3-airer-ctrl/airer_spec.json)：脱敏公开 `xiaomi.airer.pro3` MIoT-Spec（零 DID、零令牌）
- [`replay.py`](docs/demos/l3-airer-ctrl/replay.py)：一键离线复现、双版本 SHA-256 验真、四态故障注入与旧版兼容校验脚本
- `credentials/.gitkeep` & `runtime/.gitkeep`：凭据与运行时占位目录

---

## 零硬件、零凭据一键离线复现

克隆本分支后，在仓库根目录直接执行（无需开发板、无需米家账号或密钥）：

```bash
# 1. 离线复现实机 L3 晾衣架技能（AST 校验 + 5 条单测 + 端到端模拟写入 + 隐蔽黑盒负向探针）
python -B docs/demos/l3-airer-ctrl/replay.py

# 2. 运行 L3 + L2 全套核心单元测试（50 项测试，含板端超时透传、多步骤聚合、四态播报与旧版兼容）
python -B -m unittest tests.test_l3_miot tests.test_agent_city tests.test_skill_inbox tests.test_skill_hot_reload tests.test_contact
```

### `replay.py` 预期复现输出

```text
[OK] AST & subset validation passed
[OK] Loaded sanitized MIoT-Spec devices: ['airer']
--- Transform Unit Tests (archived transform-tests.json) ---
  [PASS #1] input={'command': '开灯'} -> {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': True, ...}
  [PASS #2] input={'command': '关灯'} -> {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': False, ...}
  [PASS #3] input={'command': '上升'} -> {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 1, ...}
  [PASS #4] input={'command': '下降'} -> {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 2, ...}
  [PASS #5] input={'command': '旋转'} -> {'ok': False, 'speech': '不支持的指令，请说开灯、关灯、上升或下降'}

--- End-to-End L3 Workflow Replay (Simulated MIoT Backend) ---
  cmd='开灯' -> ok=True  | miot={'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': True}
  cmd='上升' -> ok=True  | miot={'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 1}
  cmd='下降' -> ok=True  | miot={'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 2}
  cmd='关灯' -> ok=True  | miot={'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': False}
  cmd='跳舞' -> ok=False | miot=NO_DEVICE_WRITE

--- Fault & Edge-Case Replay (CONFIRMED / FAILED / UNKNOWN) ---
  [explicit_failure]      -> ok=False | status=FAILED | err=device_offline
  [silent_state_mismatch] -> ok=False | status=FAILED | err=state_mismatch
  [timeout_after_exec]    -> ok=True  | readback_confirmed=True | light_on=True
  [motor_timeout_unknown] -> ok=False | status=UNKNOWN | speech=设备响应超时，当前状态未确认，请先查看设备状态，避免重复操作。

--- Legacy v1-board-original Compatibility Under Unified WorkflowRuntime ---
  [v1_on_new_runtime]     -> feishu=执行失败（airer_ctrl@1）：设备控制失败，请稍后再试。（device_offline） | voice_ok=False status=FAILED

[OK] Independent black-box acceptance gate passed (unseen invalid & empty commands safely rejected).
ALL L3 OFFLINE REPLAY & DIGEST CHECKS PASSED.
```

---

## L4 → LN · 把未来交给 MiniCPM（开放演进愿景）

> **说明**：当前分支已完成并真机验证 **L1–L3** 全链路能力；以下 **L4 → LN** 为基于同一套「通用协议适配 + 沙箱自主写码 + 双模型语音中枢」底座的后续演进方向。

在本分支中，一台出厂不认识晾衣架的相机，已经验证了 **“发现未知设备 → 读协议 → 自主写受限代码 → 过沙箱 → 热挂载进实时语音中枢”** 的完整闭环。沿这一范式继续生长，未来的 **`LN`** 将把想象力交给 MiniCPM 与每一位主人：

- **全屋非安防设备零硬编码扩展**：从一台晾衣架延伸到灯光、窗帘、风扇、加湿器等更多标准协议设备，即说即接、即审批即语音可控；
- **多设备与视觉跨模态联动**：将门口/室内视觉理解、传感器事件与实时语音中枢打通，由模型自主编排多条件居家场景；
- **长尾个性化看护技能**：宠物行为记录、老人异常关怀、定制语音管家等无需厂商逐个开发，由主人用自然语言驱动端侧持续生长。

**出厂只有 1 个技能，其余的无限可能，交给 MiniCPM。**

---

## 致谢与第三方开源许可

本项目的实现依托以下优秀的开源项目与数据服务（本仓库**未包含**第三方源码，运行与部署时请同时遵守各依赖项自身的开源许可或服务条款）：

- **双模型与硬件平台**：[OpenBMB / 面壁智能](https://github.com/OpenBMB)（MiniCPM5-15B-A2.5B、MiniCPM-o 5.5）、[Sipeed MaixPy / MaixCDK](https://github.com/sipeed/MaixPy)（Apache-2.0）
- **消息通道与智能家居协议**：[BotMux](https://github.com/deepcoldy/botmux)、[Xiaomi Home / MIoT](https://github.com/XiaoMi/ha_xiaomi_home)（BSD-3-Clause）
- **公开气象数据源**：Weather data by [Open-Meteo.com](https://open-meteo.com/)（CC BY 4.0，非商业免费使用）
- **音视频与基础库**：[SpeexDSP](https://github.com/xiph/speexdsp)（BSD-3-Clause）、[libjpeg-turbo](https://github.com/libjpeg-turbo/libjpeg-turbo)（BSD-3-Clause / IJG）、[PyAV](https://github.com/PyAV-Org/PyAV)（BSD-3-Clause）、[FFmpeg](https://ffmpeg.org/)（运行时外部依赖，LGPL / GPL）、[NumPy](https://numpy.org/)（BSD-3-Clause）、[Pillow](https://python-pillow.org/)（MIT-CMU）、[websockets](https://github.com/python-websockets/websockets)（BSD-3-Clause）

---

## 开源协议

本项目采用 **[CC BY-NC-SA 4.0（署名-非商业性使用-相同方式共享 4.0 国际）](LICENSE)** 协议开源：允许个人学习、研究与非商业用途使用及修改（需署名并以相同协议分享），**明确禁止任何形式的商业用途**。如需商业授权，请联系项目作者。
