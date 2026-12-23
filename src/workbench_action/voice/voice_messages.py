"""Readable user-facing messages and confirmation cards for voice workflows."""

from __future__ import annotations

from typing import Any, Mapping

ERROR_MESSAGES: dict[str, str] = {
    "invalid_transcript": "语音草稿为空或过长，未做任何匹配。",
    "no_match": "没有匹配到已注册工作流；未执行任何动作。可换一种说法或查看候选词。",
    "ambiguous": "匹配到多个候选工作流；请明确说出其中一个工作流名称或编号。",
    "ERR_CONFIRMATION_REQUIRED": "需要你明确确认这份方案后才能继续；当前未执行任何动作。",
    "ERR_CONFIRMATION_TOKEN": "确认令牌与当前方案不匹配；请重新生成方案后再确认。",
    "ERR_VOICE_PROPOSAL_EXPIRED": "这份待确认方案已过期；请重新语音匹配。",
    "ERR_VOICE_PROPOSAL_NOT_FOUND": "未找到待确认方案（可能已执行、过期或已被消费）；请重新生成方案。",
    "ERR_VOICE_GRANT_TTL": "授权有效期不合法（需在 30–3600 秒之间）。",
    "ERR_WORKFLOW_GRANT": "该 R2 工作流需要与当前方案精确绑定的有效授权；当前未执行。",
    "ERR_FORBIDDEN": "该风险级别（R3/R4）禁止自动执行；请人工处理。",
    "ERR_READBACK_FAILED": "执行已返回，但独立回读未通过，已按失败记录且不会重试。",
    "ERR_VOICE_EXECUTOR_UNAVAILABLE": "本地执行器不可用（本地 Hermass 或 Phosphene 未连接或配置被拒绝）；未执行。",
    "ERR_VOICE_WORKFLOW_UNAVAILABLE": "语音工作流服务暂不可用；未执行。",
    "bridge_unavailable": "本地语音桥未运行；请先运行 workbench-voice start。",
    "timeout": "在等待时间内没有收到语音草稿；未执行任何动作。",
    "ERR_HERMASS_UNSUPPORTED": "该工作流当前不受本地执行器支持；未执行。",
    "ERR_HERMASS_HTTP": "本地 Hermass 返回了错误响应；未完成执行或回读。",
    "ERR_HERMASS_TIMEOUT": "本地 Hermass 超时；未完成执行或回读。",
    "ERR_HERMASS_INCOMPLETE": "本地 Hermass 响应不完整，不能作为成功证明。",
    "ERR_HERMASS_VALIDATION_FAILED": "红线或预览校验未通过；未继续执行。",
    "pending_unavailable": "读取待确认方案失败；未签发任何授权。",
    "mismatches_unavailable": "读取误匹配样本失败。",
    "approve_unavailable": "授权命令暂不可用；未签发任何授权。",
    "unknown_workflow_id": "指定的工作流编号未在已签名/已注册清单中；未执行任何动作。",
    "cancelled": "已取消或未确认，未执行任何动作。",
    "ERR_VIDEO_NON_LOOPBACK": "本地视频后端地址必须是 loopback（127.0.0.1/localhost）；已拒绝非本机目标。",
    "ERR_VIDEO_PHOSPHENE_UNREACHABLE": "本地 Phosphene 服务不可达或响应异常；请确认 Phosphene 已打开且面板就绪。",
    "ERR_VIDEO_PHOSPHENE_REJECTED": "Phosphene 拒绝了本次生成请求（参数、许可或队列限制）；未重复提交。",
    "ERR_VIDEO_RENDER_FAILED": "本地视频生成任务失败或被停止/取消；已保留 job_id 供核查，不自动重试。",
    "ERR_VIDEO_SPEECH_FAILED": "本地配音生成失败；未生成有效配音文件，不自动重试。",
    "ERR_VIDEO_TIMEOUT": "本地视频/配音生成超时；已提交任务保留 job_id 供事后核查，未重复提交。",
    "ERR_VIDEO_INVALID_INPUT": "视频工作流参数不合法或超出允许范围；未执行。",
    "ERR_VIDEO_TOOL_MISSING": "本机缺少 ffmpeg/ffprobe 或调用失败；无法完成合成与独立回读。",
    "ERR_PLAN_NOT_FOUND": "未找到该多步计划（可能已过期或被清理）；未执行任何动作。",
    "ERR_PLAN_CONSUMED": "该多步计划已启动、已完成或已中止，不能重复执行；未重复产生副作用。",
    "ERR_PLAN_GRANT_REQUIRED": "多步计划尚未完成确认授权；请先在用户明确确认后调用 approve_voice_plan。",
    "ERR_PLAN_CONFIRMATION_TOKEN": "多步计划确认令牌不匹配；未执行任何步骤。",
    "ERR_PLAN_EXPIRED": "多步计划已过期；未执行任何步骤，请重新生成并确认。",
    "ERR_PLAN_TOO_MANY_STEPS": "一次多步计划最多 6 步；请拆成两段分别确认执行。",
    "ERR_PLAN_INTEGRITY": "多步计划完整性校验未通过；已拒绝执行任何步骤。",
    "ERR_PLAN_WORKFLOW_IDS_MISMATCH": "显式 workflow_ids 数量必须与识别出的步骤数一致。",
    "ERR_PLAN_STEP_UNAVAILABLE": "多步计划中某一步的待执行方案已失效或被消费；未继续执行，请重新准备整个计划。",
    "ERR_VOICE_PLAN_UNAVAILABLE": "多步计划服务暂不可用；未执行。",
    "ERR_PARAM_OVERRIDE_UNKNOWN": "计划内参数覆盖包含未声明字段；未生成方案。",
    "ERR_MEETING_AUDIO_INVALID": "会议音频路径为空、文件不存在或格式不支持；未导入。",
    "ERR_MEETING_INVALID_MEETING_ID": "指定的会议 ID 格式不合法或已被占用；未导入。",
    "ERR_MEETING_NON_LOOPBACK_LLM": "语音会议摘要只允许本机回环（loopback）模型，防止会议内容外发；已拒绝。",
    "ERR_MEETING_ID_REQUIRED": "缺少会议 ID（meeting_id）；请指定 mtg-… 或在多步计划中承接前一步。",
    "ERR_MEETING_NOT_FOUND": "未在本地私有会议库找到该会议；未操作。",
    "ERR_MEETING_NOT_READY": "该会议尚未完成转写或转写失败；请先完成转写/重试。",
    "ERR_MEETING_REVIEW_SERVER_FAILED": "本地审核确认网页服务未能启动；未写入 AISI，请查看本地私有日志（已脱敏）。",
    "ERR_MEETING_UNSUPPORTED_ENTRY": "会议工作流入口未在注册包中支持；未执行。",
    "ERR_AISI_DB_NOT_FOUND": "指定的 AISI 数据库文件不存在；未启动审核页写入目标。",
    "ERR_PLAN_PREVIEW_UNAVAILABLE": "上游离线摘要当前无法预览（未转写完成或使用非确定性模型），已取消多步计划，绝不执行时再拿未确认文案顶替。",
    "ERR_PLAN_PREVIEW_DRIFT": "上游离线摘要实际产出与确认前预览哈希不一致（数据在确认后发生变化），已立即中止，未让下游使用未确认文案。",
    "ERR_PLAN_ID_INVALID": "多步计划 ID 格式不合法。",
    "ERR_PLAN_CANCELLED_BY_USER": "已按你的停机指令停止后续步骤（已完成步骤保留记录）。",
    "ERR_VOICE_SELF_DISCARD": "已按你的语音撤销（如“重来/算了”）丢弃这句草稿，未执行任何动作。",
}

_RISK_TEXT = {
    "R0": "无副作用，可直接执行。",
    "R1": "只读低风险，无需额外授权。",
    "R2": "会在本机执行计算并生成记录或产物（如回测记录、视频或配音文件）；确认后签发与本次方案精确绑定的短期授权。",
    "R3": "高风险操作（如对外发布），首版禁止自动执行，只能人工接管。",
    "R4": "安全限制或未授权数据，始终拒绝。",
}


def error_message(code: str | None) -> str:
    if not code:
        return "操作未完成；未执行任何未授权动作。"
    return ERROR_MESSAGES.get(code, f"操作未完成（{code}）；未执行任何未授权动作。")


def attach_message(result: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(result)
    status = out.get("status")
    code = out.get("code")
    if code and not out.get("message"):
        out["message"] = error_message(str(code))
    elif status == "timeout" and "message" not in out:
        out["message"] = ERROR_MESSAGES["timeout"]
    elif status == "no_match" and "message" not in out:
        out["message"] = ERROR_MESSAGES["no_match"]
    elif status == "ambiguous" and "message" not in out:
        out["message"] = ERROR_MESSAGES["ambiguous"]
    elif status == "manual_takeover" and "message" not in out:
        out["message"] = ERROR_MESSAGES["ERR_FORBIDDEN"]
    elif status == "forbidden" and "message" not in out:
        out["message"] = ERROR_MESSAGES["ERR_FORBIDDEN"]
    elif status == "cancelled" and "message" not in out:
        out["message"] = ERROR_MESSAGES["cancelled"]
    return out


def build_confirmation_card(proposal: Mapping[str, Any]) -> dict[str, Any]:
    workflow_id = str(proposal.get("workflow_id") or "")
    title = str(proposal.get("title") or "")
    risk_code = str(proposal.get("risk_code") or "")
    entry = str(proposal.get("entry") or "")
    grant_required = bool(proposal.get("grant_required"))
    parsed = proposal.get("parsed_params") or []
    warnings = proposal.get("param_warnings") or []
    if parsed:
        param_text = "；".join(
            f"{item.get('label') or item.get('field')}={item.get('display', item.get('value'))}"
            for item in parsed
        )
    else:
        action = proposal.get("proposed_action") or {}
        param_text = str(action.get("input") or {})
    action_line = f"{entry} · {param_text}"
    what_to_confirm = [
        f"工作流：{workflow_id} {title}",
        f"动作与参数：{action_line}",
        f"风险：{risk_code}（{_RISK_TEXT.get(risk_code, '按当前风险策略处理')}）",
    ]
    if grant_required:
        what_to_confirm.append(
            f"授权范围：仅本次 run_id 与 input_hash，有效期约 {int(float(proposal.get('expires_in_s') or 0))} 秒"
        )
    if warnings:
        what_to_confirm.append("参数提示：" + "；".join(str(w) for w in warnings))
    return {
        "title": f"{workflow_id} · {title} · {risk_code}",
        "action": action_line,
        "risk": f"{risk_code}：{_RISK_TEXT.get(risk_code, '按当前风险策略处理')}",
        "what_to_confirm": what_to_confirm,
        "question": f"确认执行 {workflow_id}（{title}）吗？",
        "reply_hint": "只有你明确回复确认后才签发本次短期授权并执行；回复其他内容不会执行。",
    }
