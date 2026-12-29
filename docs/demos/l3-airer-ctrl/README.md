# L3 实测产物归档与版本演进：`airer_ctrl`

本目录**严格分离**保存了实机原始产物与审校修复后的升级产物，并均附带可独立验真的 `bundle.json` 与 `SKILL.md` SHA-256 摘要，用于在无硬件、无凭据环境下完整复现验证。

## 目录结构

```text
docs/demos/l3-airer-ctrl/
├── v1-board-original/      # 100% 原始实机生成产物（字节级保留，摘要 06e95d4f...）
│   ├── SKILL.md
│   ├── bundle.json
│   ├── workflow.json       # 初版工作流（仅保存 device_reply，未校验回执）
│   ├── transform.py        # MiniCPM5-15B 自主编写的受限 Python 代码
│   └── transform-tests.json
├── v2-feedback-fix/        # 审校修复后的升级产物（沿用同一份 transform.py，升级四态回执工作流）
│   ├── SKILL.md            # 版本 2，含重算后的独立 SHA-256 摘要
│   ├── bundle.json
│   ├── workflow.json       # 支持 CONFIRMED / ACCEPTED / FAILED / UNKNOWN 四态回执判定
│   ├── transform.py
│   └── transform-tests.json
├── airer_spec.json         # 脱敏公开 xiaomi.airer.pro3 MIoT-Spec（不含 DID 或令牌）
├── replay.py               # 一键离线复现 + SHA-256 验真 + 四态故障注入 + v1 兼容性验证
├── credentials/.gitkeep    # 凭据占位目录（不含任何真实密钥）
└── runtime/.gitkeep        # 运行时占位目录
```

## 版本差异说明

| 版本 | 模型代码 `transform.py` | 工作流回执与状态确认 | 摘要校验 |
|---|---|---|---|
| `v1-board-original` | MiniCPM5-15B 实机原始输出 | 原始板端发布版本（在新版统一 `WorkflowRuntime` 下仍受运行时兜底保护，不误报、不误播报） | `06e95d4f...`（与实机一致） |
| `v2-feedback-fix` | 完全保留同一份 `transform.py` | 原生区分 `CONFIRMED`（可读属性回读确认）、`ACCEPTED`（只写属性已受理）、`FAILED`（拒绝或状态不匹配）、`UNKNOWN`（超时未确认，提醒避免重复机械操作） | 独立重算并验真 |

## 一键离线复现

```bash
python -B docs/demos/l3-airer-ctrl/replay.py
```
