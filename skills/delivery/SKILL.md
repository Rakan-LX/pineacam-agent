
# delivery · 快递自主接待

出厂唯一 L1 技能。依据已绑定主人授权的完整任务持续观察、接待和核实，向平台提交一次来访摘要及获授权的素材引用。完整产品设计见[整体架构设计方案](../../docs/architecture.md)第六节。

## 实时接待

BotMux 实机入口先验证配对，再由 `intent.py` 向 MiniCPM5-15B-A2.5B 提交替换了数字的主人任务。含糊、矛盾或模型不可用时拒绝创建新任务。每日授权在北京时间次日零点到期。现场接待使用 `realtime.py` 的持续值守指令。

- 收件保留主人任务原文。确认当次快递已经放到指定位置就结束任务，无需等访客离开。指向某处、口头承诺、画面中原有物品或被遮挡的放件动作都不能单独证明成功。
- 上门取件只保留安全的位置或物品描述。同一条 MiniCPM-o 5.5 全双工会话决定如何接待、追问和观察。模型把在场访客刚说出的尾号交给板端核验，通过后同一会话才获取主人提供的取件码并逐位播报。授权一次有效，凭据不进入任务状态。模型核实实际拿取及取走后的变化后请求完成，板端负责回传有声视频和结束值守。证据不足或授权未完成时不能标记成功。见[取件联调说明](../../docs/delivery-pickup.md)。

下文是独立的收件事件回放接口。

## 平台接入

支持 Python 3.12 和 3.13，仅依赖标准库。用 DeliverySkill 注入同步模型适配器，平台串行传入事件并保存每次返回的 JSON 状态及动作请求。平台应在同一事务持久化新状态与待处理动作，之后按 action_id 幂等执行并回传结果。如有进程重启，从已保存状态和动作队列恢复。

    from skills.delivery.main import DeliverySkill

    skill = DeliverySkill(decide)
    result = skill.step(task, prior_state, event)
    state = result["state"]
    action_requests = result["actions"]

- task 包含 task_id、original_text、从 1 起单调递增的 revision、expires_at 和 permissions。可带 starts_at、revision_text、instructions 和其他已授权的结构化任务资料。original_text 逐字保留，改变有效主人指令时生成新 revision；当前有效权限以本次 task.permissions 为准。平台把“今天”等时间约束解释为主人所在地的次日零点，传入带时区偏移的 ISO 8601 时间。区间为左闭右开。
- event 必需 event_id、kind、at。event_id 在任务内唯一。observation 可带平台分配的 session_id、frame_ref、previous_frame_ref、baseline_ref、访客转写 speech、通用现场信息 observation 和 media_refs。帧与素材句柄为不透明非空字符串。缺少 session_id 时只允许请求观察，平台为每次独立来访分配新会话标识。平台按采样顺序投递观察，按完成时刻回传动作结果。
- action_result 包含 action_id 和 status，可带 session_id、detail 和 media_refs。结果支持 succeeded、failed、unknown。unknown 可在后续改为 succeeded 或 failed；摘要此时仍只有一个 action_id，平台核对后决定是否需要重投。speak 的 succeeded 表示实际播放完毕。主人新修订生效后，先前仍待执行的请求标记为 superseded；迟到的回执可记录已经发生的结果，但不会触发新的模型决策。平台应取消旧修订仍排队的动作。mark_media 的 succeeded 才许可纳入该回执中的素材句柄。
- 每项动作含 action_id、kind、task_id、revision、session_id、payload。observe、listen、speak、mark_media 和 submit_summary 分别需要 observe、listen、speak、record 和 notify 权限。语音 payload.text 是待播内容，其余动作可含 payload.reason。平台按动作执行前的最新授权、时限、会话和技能版本再次核对，并分配前台对话权。技能没有收件人字段或设备调用。
- submit_summary.payload 包含 text、status、reason、evidence_refs、media_refs。状态为 confirmed（已确认按要求放置）、incomplete（有证据显示未按要求完成）或 unconfirmed（位置无法确认）。摘要的 action_id 按任务与来访标识固定。平台管理发送、勿扰、延迟投递、素材权限、回执与去重。技能在授权不足时仍可在会话内保留复核结果。

## 模型适配器

decide(request) 返回一个可 JSON 序列化的决策对象。request.system_prompt 来自 [prompts.md](prompts.md)。适配器将它绑定为系统提示。request.task、task_revisions、session_id、event、frames 和 memory 放入结构化数据消息。frames 有 baseline、previous 和 current 三个键，每项为平台已授权的帧句柄或 null。适配器按键绑定实际图像，附上各句柄供模型引用。读取图像失败时应告知模型，且应在请求数据中移除不可用引用。

memory 区分观测、访客转写、模型解读、已请求动作和实际回执。每个会话保存最近 40 条观察及更早的至多 20 条访客发言。动作记录保留最近 40 项动作、较早的至多 20 条播报、待执行动作及摘要。平台可独立保存需要审计的完整日志。运行时保存最近 256 个事件 ID，并拒绝早于本会话最新观察时刻的观测。平台持续投递允许的观察结果，模型再根据现场选择对话、继续观察、素材动作和复核。模型请求失败时，技能保留观察和异常类型并在下一事件继续。

仅当模型在同一会话看见访客，随后从一张新画面确认实际离场时，技能才接受最终汇报。中途观察因短暂遮挡变为 uncertain 仍可在新画面复核离场。verification.position 可为 at_target、elsewhere、not_left、unknown。confirmed 要求目标位置可见（target_visible）、目标物可见（item_visible）、目标物可归属到本次任务（item_matches_task），并有当前离场画面与基准或前序对比画面引用。incomplete 可来自当前画面中的明确错误位置，或由前后画面证实访客带走了本次货件。缺失的证据、遮挡或仅出现新增物会改为 unconfirmed，摘要相应使用无法确认的文案。
