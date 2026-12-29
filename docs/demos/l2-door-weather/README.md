# L2 实测产物归档：`door_weather_report`

本目录归档实机由模型生成的 L2 声明式天气播报技能产物，用于无硬件、无凭据环境下的离线复现验证。

- `door_weather_report/`：实机生成的 `SKILL.md` 与 `workflow.json`
- `replay.py`：离线复现脚本
- `credentials/.gitkeep`、`runtime/.gitkeep`：凭据与运行时占位目录（不含任何真实密钥）

## 离线复现

```bash
python -B docs/demos/l2-door-weather/replay.py
```
