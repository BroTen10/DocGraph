"""修正建议生成服务。

对每条"不通过"问题给出可操作的修正建议。优先 LLM 生成（以证据链为上下文，批次 10 Phase C），
失败/异常回退**领域中立模板**。

**Task E8.2 / ④（拆解书实现顺序 4）**：旧版兜底按 ``check_category`` 分四类、再按字段名
（``pay_total`` / ``customs_qty`` / ``agree_start`` …）分**十条**贸易专用子分支（实测：accuracy
6 条 + time_logic 4 条；任务书写"9 条"，口径更正见 E8.2/I3 报告）——那是红线 5
（为单个客户 / 单据类型 / 某条规则加人手写的专用分支）的直接违反。本版收敛为
**唯一一条中立模板**：兜底只说"核对并修正"这一通用动作，判据只由**运行时数据**
（文件类型 / 问题描述 / 证据链）承载；领域细节归 LLM 路径
（:func:`build_suggestion_llm`，提示词与证据都来自数据，见 ``suggestion.system``）。
"""

from __future__ import annotations

import json
import logging
import uuid

from ..llm_client import LLMError, get_llm_client
from .settings_service import get_prompt

logger = logging.getLogger(__name__)

#: 兜底建议的**唯一**模板（Task E8.2 / ④）：只描述通用动作，两个占位符都来自运行时数据。
#: 不按检查项 / 单据类型 / 字段名分派。
#: **口径如实说明**：它是**代码内默认值**（模块常量，**无租户覆盖通道**）；可覆盖的
#: **数据**是 LLM 路径的 ``suggestion.system`` 提示词（system_settings 按租户覆盖）。
#: 改这里 = 改**一处单一常量**（不新增分支），改提示词 = 改数据。
SUGGESTION_NEUTRAL_TEMPLATE = "请核查 {doc_type} 的以下问题并修正：{issue_desc}"

#: 数据缺位时的中立占位词（不预设行业与单据类型）。
SUGGESTION_NEUTRAL_DOC_TYPE = "该文件"
SUGGESTION_NEUTRAL_ISSUE = "请核对原始单据"


def build_suggestion_llm(
    check_category: str,
    doc_type: str,
    issue_desc: str,
    detail: dict,
    rule_text: str = "",
    db=None,
    tenant_id: uuid.UUID | None = None,
) -> str:
    """LLM 生成修正建议（以证据链为上下文）。调用失败/低质量时回退模板。"""
    try:
        llm = get_llm_client()
        system_prompt = get_prompt(db, tenant_id, "suggestion.system")
        evidence = json.dumps(detail or {}, ensure_ascii=False)[:1500]
        user_prompt = f"""规则：{rule_text or '-'}
检查项：{check_category or '-'}
涉及文件类型：{doc_type or '-'}
问题：{issue_desc or '-'}
证据：{evidence}

请输出 JSON：{{"suggestion": "..."}}"""
        resp = llm.chat_json(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=512,
            disable_thinking=True,
        )
        suggestion = str(resp.get("suggestion") or "").strip()
        if suggestion:
            return suggestion
    except (LLMError, ValueError, json.JSONDecodeError) as e:
        logger.warning("LLM 建议生成失败，回退模板: %s", e)
    except Exception as e:
        logger.warning("LLM 建议生成异常，回退模板: %s", e)
    return build_suggestion(check_category, doc_type, issue_desc, detail)


def build_suggestion(
    check_category: str,
    doc_type: str,
    issue_desc: str,
    detail: dict,
) -> str:
    """按**唯一**中立模板生成修正建议（Task E8.2 / ④：不再按检查项或字段名分派）。

    ``check_category`` 与 ``detail`` 保留在签名里是为了**向后兼容**调用方契约
    （:func:`build_suggestion_llm` 的唯一回退调用），但**两者都不参与输出**：
    它们曾经驱动 4 类 + 10 条贸易专用分支，这些分支已删除。领域细节由 LLM 路径
    按数据给出；兜底只给一句领域中立的"核对并修正"。
    """
    return SUGGESTION_NEUTRAL_TEMPLATE.format(
        doc_type=doc_type or SUGGESTION_NEUTRAL_DOC_TYPE,
        issue_desc=issue_desc or SUGGESTION_NEUTRAL_ISSUE,
    )
