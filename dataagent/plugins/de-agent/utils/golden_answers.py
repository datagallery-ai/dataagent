# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Golden SQL answer rules migrated from main_legacy@7b2abeff.

Only model access, session paths and answer return plumbing are adapted.
Task lookup uses the legacy JSON index; no directory-scanning mode is implemented.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from utils.golden_assets import (
    _ACTION_PROMPTS,
    _CALIBER_DECISION_RE,
    _CALIBER_GAP_ASK_MARKERS,
    _CALIBER_GAP_FOLLOWUP_MARKERS,
    _CLAUSE_DELIM_CHARS,
    _CLAUSE_DELIM_RE,
    _CLAUSE_QUESTION_RE,
    _COLUMN_ENUMERATION_ASK_PATTERN,
    _CONFIRM_DIRECTIVE_RE,
    _CONFIRMED_REFERENCE_MARKERS,
    _DEDUP_ASK_RE,
    _FIELD_CONCEPT_MAP,
    _GAP_TOPUP_PROMPT,
    _HITL_ACTION_CLASSIFICATION_PROMPT,
    _HITL_AUTO_RESOLVER_PROMPT,
    _IDENTIFIER_FIELD_CANDIDATES,
    _IR_CALIBER_REVIEW_MARKERS,
    _IR_HITL_AMBIGUITY_TITLES,
    _IR_HITL_MARKERS,
    _IR_HITL_SOURCE_TITLES,
    _MULTIPART_HEADER_RE,
    _NEGATED_CONFIRM_RE,
    _PART_ASK_FORM_RE,
    _QUALIFIED_TABLE_NAME_RE,
    _REQUEST_CONFIRM_FORM_RE,
    _SCHEMA_DERIVATION_MARKERS,
    _SEMANTIC_ASK_MARKERS,
    _TABLE_CONVERGENCE_MARKERS,
    _TABLE_LAYER_PREFIXES,
    _TABLE_PRONOUN_RE,
    _TABLE_PROPOSAL_RE,
    _TABLE_SCOPE_CONTEXT_RE,
    _TABLE_SELECTION_ASK_RE,
    _TABLE_SUFFIX_GRAINS,
    _TIME_RHS_TOKEN,
    _TIME_VAR_SEMANTICS,
    _VARIANT_TOKEN_CONCEPTS,
    _VET_IDENTIFIER_FIELD_CONCEPT,
    _VET_ZH_CONCEPT_KEYWORDS,
    HITL_ACTION_KEYWORDS,
    HITL_ACTION_SPECS,
    HITL_DEFAULT_ACTION,
)
from utils.golden_classifier import HitlQuestionClassifier

logger = logging.getLogger(__name__)
HUMAN_FEEDBACK_TOOL_NAME = "request_human_feedback"


def _tables_are_confirmed_references(hil_question: str) -> bool:
    """问题中的表名是否为对已确认源表的引用（而非新候选提案）。

    极性修正：先剥离确认请求形（"请您确认/需要您确认/请问您确认使用"）再查
    引用标记——请求形中的"您确认/确认使用"是待确认提案的礼貌措辞而非已确认引用
    （铁证：近变体表提案问被误判已确认引用改判 AMBIGUITY，表提案
    无人应答，错误兄弟表锁定）。剥离后"按您确认的源表""已确认使用 X"等真引用
    形不受影响。
    表域限定（双信号）：标记仅当 ①其 ±10 字符窗内含表语境词（表/数据源/
    方案/候选 或 db.table 限定名），或 ②其所在分隔子句内含完整 db.table 限定名
    （括注形"…ads_x_stat_dm**（您已确认符合需求）"：表名与标记同句但 40+ 字符
    距离在 ±10 窗外）才计——"用户已确认 user_id 标识"的"已确认"落在标识口径
    上（窗内无表词、子句内无限定名），全局匹配会把同问中的新表提案误判已确认
    引用（三候选表提案被改判 AMBIGUITY 无人应答，agent
    沿用已被拒的表直至交付）。真引用形标记天然邻接表词/含限定名，不受影响。
    """
    cleaned = _REQUEST_CONFIRM_FORM_RE.sub("", hil_question or "")
    for marker in _CONFIRMED_REFERENCE_MARKERS:
        start = 0
        while True:
            idx = cleaned.find(marker, start)
            if idx < 0:
                break
            window = cleaned[max(0, idx - 10) : idx + len(marker) + 10]
            if _TABLE_SCOPE_CONTEXT_RE.search(window) or _QUALIFIED_TABLE_NAME_RE.search(window):
                return True
            clause_start = max(cleaned.rfind(d, 0, idx) for d in _CLAUSE_DELIM_CHARS) + 1
            ends = (cleaned.find(d, idx + len(marker)) for d in _CLAUSE_DELIM_CHARS)
            clause_end = min((e for e in ends if e >= 0), default=len(cleaned))
            if _QUALIFIED_TABLE_NAME_RE.search(cleaned[clause_start:clause_end]):
                return True
            start = idx + 1
    return False


def _asks_caliber_decision(hil_question: str) -> bool:
    """提问的决策对象是否为口径/取数方式/标识选择。"""
    return bool(_CALIBER_DECISION_RE.search(hil_question or ""))


def _proposes_table_candidates(hil_question: str) -> bool:
    """提问是否在提出新的表候选（表名是待选对象而非上下文引用）。

    收窄（_TABLE_PROPOSAL_RE）：裸"候选"只认后接表字/db.table 名的结构形，
    标识字段候选枚举（"三个候选：device_id"）与否定形（"没有其他候选"）不算
    表提案——否则口径决策问被拦住改判失败，TABLE_CONFIRM 模板答非所问。
    """
    return bool(_TABLE_PROPOSAL_RE.search(hil_question or ""))


def _mixed_question_override(hil_question: str, base_action: str) -> str | None:
    """混合提问修正：命中 TABLE_CONFIRM 且含标识/时间口径关键词时的改判。

    - 全文提取不到候选表名 → 口径歧义问题；
    - 表名均为已确认引用 → 实际阻塞点在口径；
    - 口径决策提问且无新表候选提案表述（表名仅作上下文）→ 阻塞点在口径，
    均转 AMBIGUITY_CLARIFY。
    口径信号：除 AMBIGUITY 关键词外，追问式提问（引用已确认结论标记）
    含口径缺口信号同样视为口径信号——"源表已定，……是否需要去重"式追问中
    裸"去重"不是 AMBIGUITY 关键词（"去重口径"才是），无此扩展会被
    TABLE_CONFIRM 模板答非所问。仅在引用已确认结论时生效，不碰无引用标记
    的新表候选提案问型；"去重"只认疑问形（_DEDUP_ASK_RE）——陈述形
    （"维度去重两个口径问题"类）在历史语料属 TABLE_CONFIRM，改判会破坏回放基线。
    """
    if base_action != "TABLE_CONFIRM":
        return None
    has_caliber_signal = any(
        kw.lower() in hil_question.lower() for kw in HITL_ACTION_KEYWORDS["AMBIGUITY_CLARIFY"]
    ) or (
        _tables_are_confirmed_references(hil_question)
        and (
            _DEDUP_ASK_RE.search(hil_question or "")
            or any(marker in (hil_question or "") for marker in _CALIBER_GAP_FOLLOWUP_MARKERS)
        )
    )
    if not has_caliber_signal:
        return None
    tables_mentioned = _extract_agent_tables(hil_question)
    if not tables_mentioned or _tables_are_confirmed_references(hil_question):
        return "AMBIGUITY_CLARIFY"
    if _asks_caliber_decision(hil_question) and not _proposes_table_candidates(hil_question):
        return "AMBIGUITY_CLARIFY"
    return None


def _caliber_gap_override(hil_question: str, base_action: str) -> str | None:
    """口径缺口问型改判：UNA → AMBIGUITY_CLARIFY。

    序列去重 / 指标产生机制 / 名称映射字典 / 业务词取值 / 明细-聚合取用层级
    这类业务口径问题不含任何 action 关键词，base 分类落 default UNA 会被拒答——
    agent 按纪律提问却拿不到答复，白耗交互预算。仅对 base=UNA 改判（已分类为
    TABLE_CONFIRM / OUTPUT / AMBIGUITY 的问题不受影响，回放门零回归前提）。
    标记见 hitl_resolver_assets._CALIBER_GAP_ASK_MARKERS，与 planner 纪律 13
    的提问措辞模板对齐。
    """
    if base_action != "UNA":
        return None
    if any(marker in (hil_question or "") for marker in _CALIBER_GAP_ASK_MARKERS):
        return "AMBIGUITY_CLARIFY"
    return None


def _ir_hitl_override(hil_question: str, base_action: str) -> str | None:
    """DataTaskIR 队列提问改判：避免 IR pending 落 UNA 拒答或答非所问。

    format_ir_hitl_pending_action 固定带 DataTaskIR/未确认口径 与字段标题。
    - 口径最终检视 → AMBIGUITY_CLARIFY（对照 golden 确认或补充，见 IR_CALIBER_REVIEW prompt）
    - 特征主键 / 时间 / 输出特征 → AMBIGUITY_CLARIFY（口径选择）
    - 数据源标题且 base=UNA → TABLE_CONFIRM
    - 其它 IR 标记且 base 为 UNA / OUTPUT_SCHEMA_PREVIEW → AMBIGUITY_CLARIFY
      （OUTPUT_SCHEMA 程序化模板常回「N 列 + 先去重」，与 IR 口径问冲突）
    已正确分类的 TABLE_CONFIRM/AMBIGUITY 不改，避免回放回归。
    """
    q = hil_question or ""
    if any(marker in q for marker in _IR_CALIBER_REVIEW_MARKERS):
        return "AMBIGUITY_CLARIFY"
    if not any(marker in q for marker in _IR_HITL_MARKERS):
        return None
    if any(title in q for title in _IR_HITL_AMBIGUITY_TITLES):
        return "AMBIGUITY_CLARIFY"
    if any(title in q for title in _IR_HITL_SOURCE_TITLES):
        if base_action == "UNA":
            return "TABLE_CONFIRM"
        return None
    if base_action in {"UNA", "OUTPUT_SCHEMA_PREVIEW"}:
        return "AMBIGUITY_CLARIFY"
    return None


def _table_proposal_una_override(hil_question: str, base_action: str) -> str | None:
    """收敛确认误路由修正：UNA → TABLE_CONFIRM。

    实证：检索上限后的收敛确认问（"候选池中最接近的表 X
    ...请您确认是否接受"）不含"源表/数据源/候选表"关键词——"候选池"与关键词
    "候选表"子串差一字不匹配——base 落 UNA 拿通用拒答白耗一轮；同型 Q4 带
    "数据源表选择"字样即正确路由。对 base=UNA 且含收敛确认标记（
    hitl_resolver_assets._TABLE_CONVERGENCE_MARKERS：表为确认对象的签名）
    且带确认/选择/接受动词的问题改判 TABLE_CONFIRM——程序化 TABLE_CONFIRM
    按 golden 给确认锁或拒源重检索，均可执行。仅动 UNA 侧（历史回放 3 UNA
    历史收敛问均不含收敛确认标记，已验证；不直接复用 _TABLE_PROPOSAL_RE
    ——其"计划使用"等表提案信号对"计划使用 X，请确认这个理解是否正确"型口径问
    过宽，"我倾向于理解为"实证口径歧义问混入风险；收敛确认的签名=表为确认
    对象。已从 _TABLE_PROPOSAL_RE 移除"我倾向"等裸歧义信号，本 override 的
    收敛标记+确认动词双条件维持不变）。
    """
    if base_action != "UNA":
        return None
    q = hil_question or ""
    if not any(marker in q for marker in _TABLE_CONVERGENCE_MARKERS):
        return None
    if not any(verb in q for verb in ("确认", "选择", "接受")):
        return None
    return "TABLE_CONFIRM"


def _table_selection_output_override(hil_question: str, base_action: str) -> str | None:
    """表选择问型升判修正：OUTPUT_SCHEMA_PREVIEW → TABLE_CONFIRM。

    实证：三连问（源表选择 v2_dm 还是 v1_dm / 输出目标表是否为 X /
    序列格式）被 pending_action 里"目标表名为"关键词整问抢进 OUTPUT——关键词
    序 OUTPUT 在前，"源表选用/方案A"等 TABLE_CONFIRM 关键词被压住；OUTPUT
    程序化只做列数对比（且"v1版15字段"被列数兜底正则误读），源表子问零应答，
    agent 沿错误源表交付 FAIL。同型问 r2 无"目标表名"字样即正确落
    TABLE_CONFIRM，程序化 diff 拒错表后 agent 换 golden 源表交付——双证。

    签名 = 选用动词（hitl_resolver_assets._TABLE_SELECTION_ASK_RE）+ ≥2 个
    不同表候选（表提案对比的最小规模；单表+选用动词不升判）。满足时源表判定
    是唯一能推进的答复。仅动 OUTPUT 侧（劫持方向）；IR 标记问由
    _ir_hitl_override 在链上先行接管。回放语料 82 个 OUTPUT 问零命中本签名
    （含 ≥2 表的 14 个 OUTPUT 问均无选用动词，含"方案A…还是/源表…还是"的
    更宽变体也零命中，已仿真验证）。
    """
    if base_action != "OUTPUT_SCHEMA_PREVIEW":
        return None
    q = hil_question or ""
    if not _TABLE_SELECTION_ASK_RE.search(q):
        return None
    if len(_extract_agent_tables(q)) < 2:
        return None
    return "TABLE_CONFIRM"


def _schema_derivation_una_override(hil_question: str, base_action: str) -> str | None:
    """列构成确认误路由修正：UNA → OUTPUT_SCHEMA_PREVIEW。

    标记见 hitl_resolver_assets._SCHEMA_DERIVATION_MARKERS；改判后按 golden
    程序化给"期望输出 N 列"/粒度答复。仅动 UNA 侧，已验证。
    """
    if base_action != "UNA":
        return None
    ql = (hil_question or "").lower()
    if any(marker in ql for marker in _SCHEMA_DERIVATION_MARKERS):
        return "OUTPUT_SCHEMA_PREVIEW"
    return None


_HITL_CLASSIFIER = HitlQuestionClassifier(
    HITL_ACTION_SPECS,
    default_action=HITL_DEFAULT_ACTION,
    overrides=(
        _ir_hitl_override,  # IR queue markers first — never UNA-reject DataTaskIR asks
        _table_selection_output_override,  # 表选择问型升判（IR 之后：IR 标记问优先）
        _mixed_question_override,
        _caliber_gap_override,
        _table_proposal_una_override,
        _schema_derivation_una_override,
    ),
)


def classify_hitl_action(hil_question: str) -> str:
    """把 agent 提问映射到预定义 action，未命中则返回 UNA。

    优先级：OUTPUT_SCHEMA_PREVIEW > TABLE_CONFIRM > AMBIGUITY_CLARIFY > UNA
    输出结构问题优先匹配，因为输出相关问题常含"表名"指目标表，不能被 TABLE_CONFIRM 抢走。
    混合提问修正见 _mixed_question_override。
    """
    return _HITL_CLASSIFIER.classify(hil_question)


_CLASSIFICATION_ACTIONS: tuple[str, ...] = (
    "TABLE_CONFIRM",
    "AMBIGUITY_CLARIFY",
    "OUTPUT_SCHEMA_PREVIEW",
    "UNA",
)


def _parse_classified_action(reply: str | None) -> str | None:
    """解析分类回复：恰好包含一个类别名（英文标识符边界匹配）时返回它。

    零个或多个（含糊/拒绝）返回 None。边界匹配防"UNABLE_TO_CLASSIFY"
    命中 UNA 缩写——拒绝语被当有效分类会偏离"分类失败回落关键词链"
    的约定；"应该是 TABLE_CONFIRM。"这类带标点的合法输出仍命中。
    """
    text = reply or ""
    found = [
        action
        for action in _CLASSIFICATION_ACTIONS
        if re.search(rf"(?<![A-Z0-9_]){action}(?![A-Z0-9_])", text)
    ]
    return found[0] if len(found) == 1 else None


def _classify_action_with_llm(hil_question: str, runtime: Any) -> str | None:
    """兜底层：关键词链 UNA/误路由疑似时，用 LLM 对问题文本做结构化分类。

    输入只有问题文本本身（零 golden 泄漏：不带 golden SQL / 任务 query /
    消息历史，见 _HITL_ACTION_CLASSIFICATION_PROMPT），分类只决定 action
    路由，回复仍由程序化模板或常规 action prompt 生成。LLM 不可用或输出
    不含唯一类别名时返回 None，调用方回落关键词链结果（优雅降级）。
    """
    if not hil_question or not hil_question.strip():
        return None
    llm_getter = getattr(runtime, "get_model", None)
    if not callable(llm_getter):
        return None
    try:
        llm = llm_getter("primary")
    except Exception as e:  # noqa: BLE001 - 分类是可选兜底，任何失败都降级
        logger.warning(f"[hitl_auto_resolver] LLM 分类获取模型失败，回落关键词链: {e}")
        return None
    if llm is None:
        return None
    prompt = _HITL_ACTION_CLASSIFICATION_PROMPT.format(agent_hil_question=hil_question[:2000])
    try:
        response = llm.invoke([SystemMessage(content=prompt), HumanMessage(content="请分类。")])
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[hitl_auto_resolver] LLM 分类调用失败，回落关键词链: {e}")
        return None
    action = _parse_classified_action(getattr(response, "content", None))
    if action:
        logger.info(f"[hitl_auto_resolver] LLM 分类改判 action={action}: {hil_question[:80]!r}")
    else:
        logger.info(
            f"[hitl_auto_resolver] LLM 分类输出不可解析，回落关键词链: "
            f"{str(getattr(response, 'content', None))[:80]!r}"
        )
    return action


def _extract_golden_tables_from_sql(golden_sql: str) -> str:
    """从 golden SQL 中提取源表名（简单的 db.table 模式匹配）。"""
    if not golden_sql:
        return ""
    # 匹配 from/join 后面的 db.table 模式
    pattern = r"(?:from|join)\s+([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)"
    matches = re.findall(pattern, golden_sql, re.IGNORECASE)
    # 去重保序
    seen = set()
    tables = []
    for m in matches:
        if m not in seen:
            seen.add(m)
            tables.append(m)
    return ", ".join(tables) if tables else ""


# ── 程序化解析函数（程序化优先、LLM 兜底的基础）────────────────────────────


def _grain_concept_phrase(keys: list[str], hil_question: str) -> str:
    """聚合粒度键 → 客户口吻粒度短语（零泄漏边界内概念化）。

    - 键名（去表前缀）agent 在提问中自己提到 → 保留原名（复述 agent 的词允许）；
    - 未提到但可概念化（映射命中）→ 业务概念名；
    - 有任一键无法概念化 → 整组退化为通用短语，避免报出 agent 未知的字段名。
    """
    if not keys:
        return "任务原文要求的聚合主体"
    phrases: list[str] = []
    for key in keys:
        name = re.sub(
            r"^[a-z_][a-z0-9_]*\.", "", str(key).strip().strip("`\"' "), flags=re.IGNORECASE
        )
        name = name.strip("`\"' ").lower()
        if not name:
            return "任务原文要求的聚合主体"
        if re.search(rf"\b{re.escape(name)}\b", hil_question or "", re.IGNORECASE):
            phrases.append(name)
            continue
        concept = _FIELD_CONCEPT_MAP.get(name, "")
        if not concept:
            return "任务原文要求的聚合主体"
        phrases.append(concept)
    return "、".join(phrases)


def _asks_identifier_choice(hil_question: str) -> bool:
    """提问是否在选择/确认统计标识（而非顺带提及标识字段）。"""
    return bool(re.search(r"标识|维度|统计主体|用哪个|哪个字段|粒度", hil_question or ""))


def _extract_golden_tables_set(golden_sql: str) -> list[str]:
    """从 golden SQL 提取源表列表（去重保序，TABLE_CONFIRM 严格 diff 用）。

    识别 db.table 全名与裸数仓表名（dwd_/dim_/dws_/ods_/ads_ 前缀）——golden SQL
    不带 db 前缀时仍能得到非空集合，避免程序化判定/防泄漏/假确认审查三道防线
    静默失效。裸名限定数仓层前缀，防止把 CTE 名（with x as ...）误入 golden 集。
    """
    if not golden_sql:
        return []
    seen: set[str] = set()
    tables: list[str] = []
    for m in re.findall(
        r"(?:from|join)\s+([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)", golden_sql, re.IGNORECASE
    ):
        key = m.lower()
        if key not in seen:
            seen.add(key)
            tables.append(m)
    # 裸数仓表名，跳过已是某个 db.table 全名后缀的重复项
    for m in re.findall(
        r"(?:from|join)\s+((?:dwd|dim|dws|ods|ads)_[a-z0-9_]+)", golden_sql, re.IGNORECASE
    ):
        key = m.lower()
        if key in seen:
            continue
        if any(full.endswith("." + key) for full in seen):
            continue
        seen.add(key)
        tables.append(m)
    return tables


def _extract_agent_tables(text: str) -> list[str]:
    """从 agent 提问文本（reason+pending_action）提取提到的表名。

    识别 db.table 全名与提问中显式出现的裸表名（dwd_/dim_/dws_/ods_/ads_ 前缀的数仓表）。
    中文与表名之间常无空格（"候选表biads.ads_x…dm已按"），Python 的 \\b 把中文算
    \\w，两端边界都会失配——用 ASCII 字符边界（(?<![a-z0-9_]) 等）替代 \\b。
    """
    if not text:
        return []
    tables: list[str] = []
    seen: set[str] = set()
    # db.table 全名
    for m in re.findall(
        r"(?<![a-z0-9_.])([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)(?![a-z0-9_])", text, re.IGNORECASE
    ):
        key = m.lower()
        if key not in seen:
            seen.add(key)
            tables.append(m)
    # 裸数仓表名（dwd_/dim_/dws_/ods_/ads_ 前缀），跳过已是某个 db.table 全名后缀的重复项
    for m in re.findall(
        r"(?<![a-z0-9_.])((?:dwd|dim|dws|ods|ads)_[a-z0-9_]+)(?![a-z0-9_])", text, re.IGNORECASE
    ):
        key = m.lower()
        if key in seen:
            continue
        if any(full.lower().endswith("." + key) for full in seen):
            continue
        seen.add(key)
        tables.append(m)
    return tables


def _tables_match(a: str, g: str) -> bool:
    """表名等价：精确相等或裸名后缀匹配（agent 口语常省 db 前缀）。

    已知边界：同裸名跨库（dwd.t1 / dim.t1）在此匹配下互相等价——泄漏方向
    安全（进泄漏判定的表均在 golden 集内），判定方向影响极小。
    """
    al, gl = a.lower(), g.lower()
    return al == gl or gl.endswith("." + al) or al.endswith("." + gl)


def _table_mentioned_in(table: str, text_low: str) -> bool:
    """text（已小写）中是否出现该表名：全名子串，或裸名（去 db 前缀）ASCII 边界出现。

    裸名用 ASCII 字符边界匹配（中文紧贴表名时 \\b 失效），避免 dwd_user_event
    误命中 dwd_user_event_v2 等更长表名。
    """
    tl = table.lower()
    if tl in text_low:
        return True
    bare = tl.rsplit(".", 1)[-1]
    if bare != tl:
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(bare)}(?![a-z0-9_])", text_low))
    return False


# 保底指令与"答复已含自行决定指令"的判定标记（避免重复追加）
_TABLE_DECISION_SIGNAL_DIRECTIVE = (
    "另外，你这个问题是在请我从候选源表里做选择，但我上面的答复没有给出源表判定。"
    "请基于已检索到的元数据自行比对候选表（字段覆盖、粒度、数据规模），"
    "选定最合适的继续推进，不要再就这个选择重复询问。"
)
_TABLE_DECISION_DECLINE_MARKERS: tuple[str, ...] = (
    "自主判断",
    "自行判断",
    "自行决定",
    "自行选定",
    "自行选择",
    "自行比对",
    "自行推进",
    "自己判断",
    "自己决定",
)


def _is_table_choice_ask(hil_question: str) -> bool:
    """表选择问签名：问句含 ≥2 个候选表 + 表选择问信号（选用动词 /
    收敛标记 / TABLE_CONFIRM 关键词）。

    触发签名与 _table_selection_output_override 一致（≥2 候选表已在该
    override 的 182 回放语料上验证零误命中），另加表选择问信号防"顺带
    提到两张表的列数/结构问"误判。供保底层出口检查与兜底层误路由疑似
    （hitl/golden_answer.py LLM 改判触发）共用。

    已确认引用排除（P2c）：仅引用先前已确认数据源的追问（"数据源已确
    认为 X 和 Y，统计主键用 user_id 还是 device_id？"）不是选表问——
    复用 _tables_are_confirmed_references 识别引用形，只有出现新的候
    选提案（_proposes_table_candidates）或明确选表请求才触发改判及兜
    底指令，避免引导 Agent 推翻已确认的关联关系。
    """
    q = hil_question or ""
    if len(_extract_agent_tables(q)) < 2:
        return False
    if _tables_are_confirmed_references(q) and not _proposes_table_candidates(q):
        return False
    ql = q.lower()
    return (
        _TABLE_SELECTION_ASK_RE.search(q) is not None
        or any(kw.lower() in ql for kw in HITL_ACTION_KEYWORDS["TABLE_CONFIRM"])
        or any(marker in q for marker in _TABLE_CONVERGENCE_MARKERS)
    )


def _table_choice_ask_needs_decision_signal(hil_question: str, answer: str) -> bool:
    """表选择问保底判定：问句带表选择信号且含 ≥2 个候选表，而答复既没点名
    任何一个候选表、也没有明确的"请自行决定"指令时，判定缺少决策信号。

    2026-12-18 table8000 38 题轮实录：源表选择问被关键词链误路由（列数/口径词
    抢占或混合问降级）后，程序化答复看起来 substantive（列数/口径内容），但
    源表子问零应答——agent 拿不到判定信号，反复追问或沿错误源表交付。此判定
    供 generate_answer 出口统一兜底：命中即追加明确的自行选定指令，保证表选择
    问必有决策信号（点名候选 = 确认/拒绝；或明确指令 = 请自行选定继续）。
    """
    if not answer:
        return False
    if not _is_table_choice_ask(hil_question):
        return False
    tables = _extract_agent_tables(hil_question or "")
    answer_low = answer.lower()
    if any(_table_mentioned_in(t, answer_low) for t in tables):
        return False
    return not any(marker in answer for marker in _TABLE_DECISION_DECLINE_MARKERS)


def _extract_golden_identifier_field(golden_sql: str) -> str:
    """检测 golden SQL 使用的用户标识字段（按在 SQL 中的词边界出现频次取最高）。"""
    if not golden_sql:
        return ""
    counts: dict[str, int] = {}
    for field in _IDENTIFIER_FIELD_CANDIDATES:
        # 词边界匹配，避免 device_id 误命中 device_id2
        n = len(re.findall(rf"\b{re.escape(field)}\b", golden_sql, re.IGNORECASE))
        if n:
            counts[field] = n
    if not counts:
        return ""
    return max(counts, key=counts.get)


def _infer_golden_calliber_traits(golden_sql: str) -> dict:
    """推断 golden 的口径特征：聚合粒度（GROUP BY 键）、时间口径、去重标志。

    供 AMBIGUITY_CLARIFY / OUTPUT_SCHEMA_PREVIEW 程序化转向使用；
    所有特征容错提取（无则空），不依赖完整 SQL 解析。
    """
    traits: dict[str, Any] = {}
    if not golden_sql:
        return traits
    # GROUP BY 键（第一个 group by 后到语句边界）
    gb = re.search(r"group\s+by\s+([^);]+)", golden_sql, re.IGNORECASE)
    if gb:
        keys = [k.strip() for k in gb.group(1).split(",") if k.strip()]
        traits["group_by_keys"] = keys
        # 聚合粒度里的标识字段（若有）
        for key in keys:
            for field in _IDENTIFIER_FIELD_CANDIDATES:
                if re.search(rf"\b{re.escape(field)}\b", key, re.IGNORECASE):
                    traits["grain_identifier"] = traits.get("grain_identifier") or field
    # 时间口径：分区字段与比较符
    time_field = ""
    for cand in ("pt_d", "dt", "day", "part_dt", "stat_date", "date"):
        if re.search(rf"\b{re.escape(cand)}\b\s*[=<>]", golden_sql, re.IGNORECASE):
            time_field = cand
            break
    if time_field:
        traits["time_field"] = time_field
    # 去重/序列拼接标志
    if re.search(r"\bdistinct\b", golden_sql, re.IGNORECASE):
        traits["has_distinct"] = True
    if re.search(r"row_number\s*\(\s*\)\s*over|concat\w*\s*\(", golden_sql, re.IGNORECASE):
        traits["has_row_number_or_concat"] = True
    return traits


# ── 时间窗口口径推断（golden 模板变量 → 客户口吻窗口描述）────────────────────
# golden SQL 的日期过滤用模板变量：'$date'=任务基准日（当天）、'${start_time}'=任务
# 指定起始日、'${start_time,-30,yyyyMMdd}'=基准日往前30天、'$last_seven_day'=7天前、
# DATE_SUB('$date_ep',N)=基准日往前N天。边界含/不含由操作符决定（>=/> 与 <=/<），
# 这正是 agent 高频出错点（含不含当天/起始日），故推断成具体窗口语义作答。


def _parse_time_var_token(token: str) -> tuple[str, int | None]:
    """解析时间模板变量 token，返回 (变量名, 天偏移或 None)。

    形如 '$date' / '${date}' / '${start_time,-30,yyyyMMdd}' / '$last_seven_day'。
    """
    t = token.strip("'\"")
    name_m = re.match(r"\$\{?([A-Za-z_]\w*)", t)
    if not name_m:
        return "", None
    off_m = re.search(r",\s*(-?\d+)\s*(?:,|})", t)
    offset = int(off_m.group(1)) if off_m else None
    return name_m.group(1), offset


def _time_boundary_phrase(op: str, name: str, offset: int | None) -> str:
    """单边界的客户口吻描述（含操作符的含/不含语义）。"""
    incl = "含" if op in (">=", "<=") else "不含"
    # 显式负偏移优先（DATE_SUB / ${start_time,-N} 归一后 name 是 date/start_time，
    # 但语义是"基准日往前 N 天"，不能按变量名直译成"当天/起始日"）
    if offset is not None and offset < 0:
        return f"基准日往前{-offset}天那天（{incl}）"
    if name in _TIME_VAR_SEMANTICS:
        label, _ = _TIME_VAR_SEMANTICS[name]
        return f"{label}（{incl}）"
    if offset == 0:
        return f"任务基准日（当天）（{incl}）"
    return f"该变量日期（{incl}）"


def _describe_golden_time_window(golden_sql: str, time_field: str) -> str:
    """推断 golden 时间过滤的窗口语义，返回客户口吻具体描述；解析不出返回 ""。

    支持单日快照、变量上下界区间、DATE_SUB 滚动窗口；一条 SQL 多处不同时间
    口径（明细表滚动+维表当天）时逐条列出。只描述业务口径，不报字段名。
    """
    if not golden_sql or not time_field:
        return ""
    # INSERT/DROP PARTITION 子句里的日期是写入目标分区，不是过滤条件，先剥除
    sql = re.sub(
        r"insert\s+overwrite\s+table\s+\S+\s+partition\s*\([^)]*\)",
        " ",
        golden_sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(r"drop\s+(?:if\s+exists\s+)?partition\s*\([^)]*\)", " ", sql, flags=re.IGNORECASE)
    field = re.escape(time_field)

    conds: list[dict[str, Any]] = []
    # DATE_SUB 形式：field(>=|>) <fn...>(DATE_SUB(<base>, N))
    for m in re.finditer(
        rf"\b{field}\s*(>=|>|<=|<)\s*.{{0,80}}?date_?sub\s*\(\s*[^,()]+(?:\([^()]*\))?\s*,\s*(\d+)\s*\)",
        sql,
        re.IGNORECASE,
    ):
        conds.append(
            {
                "side": "lo" if m.group(1) in (">=", ">") else "up",
                "op": m.group(1),
                "name": "date",
                "offset": -int(m.group(2)),
            }
        )
    # 变量形式：field(=|>=|<=|>|<) '$var' / '${var[,offset,fmt]}'
    for m in re.finditer(rf"\b{field}\s*(=|>=|<=|>|<)\s*({_TIME_RHS_TOKEN})", sql, re.IGNORECASE):
        name, offset = _parse_time_var_token(m.group(2))
        if not name:
            continue
        conds.append(
            {
                "side": "eq"
                if m.group(1) == "="
                else ("lo" if m.group(1) in (">=", ">") else "up"),
                "op": m.group(1),
                "name": name,
                "offset": offset,
            }
        )
    if not conds:
        return ""

    # 去重（同口径多处出现只算一次，如三张维表都取当天）
    deduped: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for c in conds:
        key = (c["side"], c["op"], c["name"], c["offset"])
        if key not in seen:
            seen.add(key)
            deduped.append(c)

    phrases: list[str] = []
    # 上下界配对成区间（golden 里 lo/up 总是成对出现于同一 WHERE）
    los = [c for c in deduped if c["side"] == "lo"]
    ups = [c for c in deduped if c["side"] == "up"]
    for lo, up in zip(los, ups, strict=False):
        range_desc = (
            f"从{_time_boundary_phrase(lo['op'], lo['name'], lo['offset'])}"
            f"到{_time_boundary_phrase(up['op'], up['name'], up['offset'])}的全部日期分区"
        )
        # 两端均为天级偏移时给出总天数（"过去31天（含当天）"式口径）
        lo_off, up_off = lo["offset"], up["offset"]
        if up["name"] in _TIME_VAR_SEMANTICS:
            up_off = _TIME_VAR_SEMANTICS[up["name"]][1]
        if lo_off is not None and up_off == 0:
            lo_incl = lo["op"] == ">="
            up_incl = up["op"] == "<="
            span = -lo_off - 1 + (1 if lo_incl else 0) + (1 if up_incl else 0)
            if span > 0:
                range_desc += (
                    f"，即过去{span}天（含当天）" if up_incl else f"，共{span}天（不含当天）"
                )
        phrases.append(range_desc)
    # 落单的下界：开放区间（从该日起到最新分区）
    for lo in los[len(ups) :]:
        phrases.append(
            f"从{_time_boundary_phrase(lo['op'], lo['name'], lo['offset'])}起的所有日期分区（取到最新一天为止）"
        )
    # 等值条件：单日快照
    for c in deduped:
        if c["side"] != "eq":
            continue
        if c["name"] in ("date", "date_ep", "date_1", "date_2", "last_date"):
            phrases.append("仅取任务基准日（当天）这一个分区的单日快照，不做跨天滚动")
        elif c["name"] == "start_time":
            phrases.append("仅取任务指定的起始日那一个分区（单日快照）")
        else:
            phrases.append("仅取任务指定日期的单日快照，不做跨天滚动")
    if not phrases:
        return ""
    # 小时级分区补充（读写都要带小时；禁止理解成「当天全部小时」）
    if re.search(r"\bpt_h\s*=\s*['\"]?\$hour", sql, re.IGNORECASE):
        phrases.append(
            "同一天内只取任务指定的那一个小时（读和写都要落到该小时；不是把当天全部小时合在一起）"
        )
    if len(phrases) == 1:
        return phrases[0] + "。"
    listed = "；".join(
        f"{ordinal}，{p}"
        for ordinal, p in zip(("其一", "其二", "其三", "其四"), phrases, strict=False)
    )
    return f"任务里存在多处不同的时间口径，请按各自数据源的用途对应：{listed}。"


def _extract_agent_column_count(text: str) -> int | None:
    """从 agent 提问文本提取其计划的输出列数（如"输出 8 列"/"8个字段"）。

    兜底正则前置词守卫：裸"N列/N字段"常是表字段数描述而非计划输出列数
    （近变体对比"v1版15字段 vs v2版9字段"、表属性括注"行为明细表（54字段，
    留存100天）"曾被误读成"计划输出 15/54 列"，OUTPUT 列数对比答复带偏
    agent）。数字前 8 字符窗内含表属性语（版/该表/张表/表字段/字段数/表（）
    时不算计划列数；"字段定义（8列""确认的11列方案"等 agent 自己的输出
    结构描述不受影响。
    """
    if not text:
        return None
    m = re.search(
        r"(?:输出|共|包含|计划|设计)[^0-9]{0,6}(\d{1,3})\s*(?:个?\s*(?:列|字段|column))", text
    )
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{1,3})\s*(?:个?\s*(?:列|字段|column))", text)
    if m:
        lead = text[max(0, m.start() - 8) : m.start()]
        if not re.search(r"版|该表|张表|表字段|字段数|表（", lead):
            return int(m.group(1))
    return None


def _extract_output_select_block(golden_sql: str) -> str:
    """提取 golden 最终输出 SELECT 的列清单文本（SELECT 与其后第一个顶层 FROM 之间）。

    修正：原实现取第一个 select...from 块——WITH-CTE 开头的 golden 取到的
    是首个 CTE 的列而非输出列。现取最后一个括号深度 0 的
    SELECT：INSERT...SELECT 的输出 SELECT 是全文最后一个顶层 SELECT，CTE 体与
    子查询的 SELECT 均在括号内（深度>0）不入选；纯 SELECT golden（无 INSERT）
    唯一的顶层 SELECT 同样命中。字符串字面量与 -- 注释先剥离，防字面量内
    逗号/关键字误计。无顶层 SELECT 或其后无顶层 FROM 时返回空串。
    """
    if not golden_sql:
        return ""
    s = re.sub(r"--[^\n]*", " ", golden_sql)
    s = re.sub(r"'(?:[^'\\]|\\.)*'", "''", s)
    s = re.sub(r'"(?:[^"\\]|\\.)*"', '""', s)
    tokens: list[tuple[str, int, int]] = []
    depth = 0
    for m in re.finditer(r"[()]|\b(?:SELECT|FROM)\b", s, re.IGNORECASE):
        word = m.group(0)
        if word == "(":
            depth += 1
        elif word == ")":
            depth -= 1
        else:
            tokens.append((word.upper(), depth, m.start()))
    last_sel = None
    for tok in tokens:
        if tok[0] == "SELECT" and tok[1] == 0:
            last_sel = tok
    if last_sel is None:
        return ""
    for word, d, pos in tokens:
        if word == "FROM" and d == 0 and pos > last_sel[2]:
            return s[last_sel[2] + 6 : pos]
    return ""


def _count_golden_output_columns(golden_sql: str) -> int | None:
    """统计 golden 最终输出 SELECT 的顶层列数（顶层逗号 + 1）。

    经 _extract_output_select_block 定位输出 SELECT（原"第一个
    select...from"在 WITH-CTE golden 上取到 CTE 列数，实测把
    agent 正确的 17 列提案"纠正"成 4 列——首 CTE 恰 4 列，agent 被带偏到
    4 列 KV 结构交付，FAIL）。解析不出返回 None（调用方退其他分支/LLM）。
    """
    select_block = _extract_output_select_block(golden_sql)
    if not select_block.strip():
        return None
    depth = 0
    commas = 0
    for ch in select_block:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            commas += 1
    return commas + 1


def _extract_golden_schema_summary(golden_sql: str) -> str:
    """输出形态的业务概要（供 LLM 内部判断；不含原始 SELECT / 目标表名）。

    列数与粒度用自然语言描述，避免把英文列名清单塞进 prompt 诱发照搬。
    """
    if not golden_sql:
        return ""
    parts: list[str] = []
    golden_cols = _count_golden_output_columns(golden_sql)
    if golden_cols is not None:
        parts.append(f"期望业务列数（含主键、不含分区估计）≈ {golden_cols}")
    traits = _infer_golden_calliber_traits(golden_sql)
    gb_keys = traits.get("group_by_keys") or []
    if len(gb_keys) >= 2:
        parts.append("粒度：多维组合一行（例如主体×分桶），不是单一主体一行再摊成宽表")
    elif len(gb_keys) == 1:
        key = str(gb_keys[0]).strip().strip("`\"' ").lower()
        key = re.sub(r"^[a-z_][a-z0-9_]*\.", "", key)
        concept = _FIELD_CONCEPT_MAP.get(key, "")
        parts.append(f"粒度：按{concept}一行" if concept else "粒度：单一主体一行")
    if traits.get("has_row_number_or_concat"):
        parts.append("含序列类输出：通常需同对象去重并由近到远排序后再拼接")
    return "\n".join(parts)


def _extract_relevant_sql_snippet(golden_sql: str, hil_question: str) -> str:
    """兼容旧调用：改为返回概念化口径参考，不再回传 golden SQL 原文行。"""
    return _build_caliber_review_reference(golden_sql)


def _build_caliber_review_reference(golden_sql: str) -> str:
    """口径/最终检视参考块：结构/粒度/时间的业务描述，不含 SQL 原文与英文字段。"""
    if not golden_sql:
        return ""
    parts: list[str] = []
    schema = _extract_golden_schema_summary(golden_sql)
    if schema:
        parts.append(schema)
    traits = _infer_golden_calliber_traits(golden_sql)
    gb_keys = traits.get("group_by_keys") or []
    if len(gb_keys) >= 2:
        parts.append(
            f"聚合维数={len(gb_keys)}（一行对应多维组合，例如主体×分桶；不是单一主体一行）"
        )
    elif len(gb_keys) == 1:
        parts.append("聚合维数=1（一行对应一个主体）")
    time_field = traits.get("time_field") or ""
    if time_field:
        window = _describe_golden_time_window(golden_sql, time_field)
        if window:
            parts.append(f"时间口径：{window}")
        else:
            parts.append("时间口径：按任务约定的天分区读取，不做额外滚动窗口偏移")
    if traits.get("has_row_number_or_concat") and "序列类输出" not in schema:
        parts.append("含序列拼接/排序号信号：同对象去重与由近到远排序通常需要保留")
    if re.search(r"\bpt_h\s*=\s*['\"]?\$hour", golden_sql, re.IGNORECASE):
        parts.append(
            "小时口径：同一天内只取任务指定的那一个小时"
            "（读和写都要落到该小时；不是当天全部小时聚合）"
        )
    return "\n".join(parts)


def _extract_ir_review_column_count(hil_question: str) -> int | None:
    """从最终检视摘要提取 IR 宣称的业务列规模。"""
    text = hil_question or ""
    patterns = (
        r"不含分区时合计约\s*(\d{1,3})\s*列",
        r"合计约\s*(\d{1,3})\s*列",
        r"约\s*(\d{1,3})\s*个业务列",
        r"已展开\s*(\d{1,3})\s*个",
    )
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                continue
    return None


def _looks_like_bare_caliber_confirm(answer: str) -> bool:
    """是否为几乎无纠正信息的确认句（最终检视确认门槛用）。"""
    text = (answer or "").strip()
    if not text:
        return False
    if re.search(r"需改|应改|还要|补充|不对|不是|应是|请按|改成|遗漏", text):
        return False
    return bool(re.search(r"确认|按此生成|可以生成|按此推进|没问题|无遗漏", text))


def _vet_caliber_review_confirmation(
    answer: str,
    golden_sql: str,
    hil_question: str,
) -> str:
    """最终检视确认闸：列数/粒度与 golden 冲突时改写空确认为纠偏补充。"""
    if not answer or not golden_sql:
        return answer
    if not _looks_like_bare_caliber_confirm(answer):
        return answer

    conflicts: list[str] = []
    golden_cols = _count_golden_output_columns(golden_sql)
    ir_cols = _extract_ir_review_column_count(hil_question)
    # Prefer "合计约 N 列" (pk+biz) when both present; fall back to 已展开.
    if ir_cols is not None and golden_cols is not None and abs(ir_cols - golden_cols) >= 2:
        conflicts.append(
            f"输出列数需对齐任务要求（约 {golden_cols} 列），当前摘要约 {ir_cols} 列，"
            "请先改输出形态再生成"
        )

    traits = _infer_golden_calliber_traits(golden_sql)
    gb_keys = traits.get("group_by_keys") or []
    q = hil_question or ""
    if len(gb_keys) >= 2:
        # IR/摘要宣称单维或「单 key」，与多维 golden 冲突
        single_key_claim = bool(
            re.search(r"共\s*1\s*维|单\s*key|单key|单一主体|一行对应一个账号(?!.*时段)", q)
        )
        wide_period_claim = bool(re.search(r"period\s*\d|时间段\d|宽表|交叉展开", q, re.IGNORECASE))
        if single_key_claim or (wide_period_claim and "分桶" not in answer):
            conflicts.append(
                "粒度应是主体与分桶维的组合（一行一个组合），"
                "不要做成单一主体一行再把时段摊成多列宽表"
            )

    if re.search(r"\bpt_h\s*=\s*['\"]?\$hour", golden_sql, re.IGNORECASE):
        hour_ok = bool(re.search(r"指定小时|单小时|pt_h|那个小时|任务指定的那一个小时", q + answer))
        all_hours_claim = bool(re.search(r"全部小时|所有小时|当天小时", q + answer))
        if all_hours_claim or not hour_ok:
            conflicts.append(
                "时间需为指定小时切片：同一天内只取任务指定的那一个小时，"
                "读和写都要落到该小时，不要聚合成当天全部小时"
            )

    if not conflicts:
        return answer

    rewritten = "；".join(conflicts) + "。请按上述业务口径调整后再生成，不要按当前摘要直接确认。"
    logger.info(f"[hitl_auto_resolver] IR_CALIBER_REVIEW 确认闸改写空确认: {rewritten[:120]!r}")
    return rewritten


def _customer_restate_query(original_query: str, limit: int = 300) -> str:
    """客户口吻的需求复述素材：截断原始 query，只作复述用。

    实证 80 字会把需求尾部的筛选条件/窗口要求截丢（共因），放宽到
    300 字以覆盖完整需求。
    评测 harness 会在任务文本后追加"资源目录：…评测产物…"协议段
    （agent_adapter_base._query_text），复述素材截到该标记为止——协议
    boilerplate 不进客户口吻答复（语料 145 题零"资源目录"字样，标记安全）。
    """
    text = re.sub(r"\s+", " ", (original_query or "")).strip()
    cut = text.find("资源目录：")
    if cut >= 0:
        text = text[:cut].strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _table_rejection_reply(
    correct: list[str], wrong: list[str], query_head: str, variant_hint: str = ""
) -> str:
    """源表判错的客户口吻拒绝模板（程序化分支与 LLM 兜底防线共用）。

    correct 非空（本轮已有表被确认正确）时不再要求换词重检索——曾出现
    死循环：agent 手握已确认表仍被"换业务词重新检索"指令推回检索，4 轮
    拒绝-重检索后迭代耗尽零交付。改为推进优先：基于已确认表直接推进，替代
    候选只从 agent 已检索到的池里整理。correct 为空（全错、无任何确认）保留
    换词重检索——那是找到对表的唯一路径，升级指引/自主决策出口另有机型兜底。
    """
    parts = []
    if correct:
        parts.append(
            f"{'、'.join(correct)} 这几张表符合我的需求，就此定下来，不用再就这几张表来问我。"
        )
    restate = f"我的需求是：{query_head}。" if query_head else ""
    wrong_lead = "但 " if correct else ""
    if correct:
        parts.append(
            f"{wrong_lead}{'、'.join(wrong)} 从我任务的需求看不是我想要的数据来源。{restate}"
            "这几张错的就放弃，也不必再另找数据源——请直接基于已确认的表推进下一步"
            "（核对字段口径或写 SQL）。若你手头已检索到的候选里有合适的替代表，"
            "整理成 2-3 个选项（说明各自记录的数据和适用场景）来找我确认；"
            "推进中发现已确认的表数据不够用时，再来找我补充数据源。"
        )
    else:
        parts.append(
            f"{'、'.join(wrong)} 从我任务的需求看不是我想要的数据来源。{restate}"
            "请你基于元数据再检索一下（换用需求里的业务词重新检索，不要原样重复刚才的候选），"
            "给我 2-3 个候选数据源选项（说明各自记录的数据和适用场景），我来选。"
        )
    if variant_hint:
        parts.append(variant_hint)
    return "".join(parts)


def _prior_rejection_rounds(messages: list | None) -> int:
    """同题内已被客户拒绝的源表确认轮数（按拒绝模板标记语统计）。"""
    if not messages:
        return 0
    return sum(
        1
        for msg in messages
        if isinstance(msg, ToolMessage)
        and getattr(msg, "name", "") == HUMAN_FEEDBACK_TOOL_NAME
        and "不是我想要的数据来源" in str(msg.content)
    )


def _escalated_table_rejection_reply(
    golden_sql: str,
    hil_question: str,
    wrong: list[str],
    prior_rejects: int,
) -> str | None:
    """检索-拒绝死局的升级答复：给出需求侧数据特征（层级/粒度/窗口）引导换轴检索。

    触发条件（连续选错源表）：前一轮已被拒绝且本轮候选仍全错。重复同一句
    "不是我要的数据来源"只会让 agent 在同一个候选池里打转（golden 表可能
    根本不在其检索候选池）；升级为特征级指引给 agent 新的检索轴。
    零泄漏边界：只描述业务特征，不报 db 名/表名/字段名。
    特征全部解析不出时返回 None，落回标准拒绝模板。
    """
    golden_tables = _extract_golden_tables_set(golden_sql)
    feats: list[str] = []
    layers: list[str] = []
    grains: list[str] = []
    for t in golden_tables:
        name = t.split(".")[-1].lower()
        for pref, label in _TABLE_LAYER_PREFIXES:
            if name.startswith(pref) and label not in layers:
                layers.append(label)
                break
        for suf, label in _TABLE_SUFFIX_GRAINS:
            if name.endswith(suf) and label not in grains:
                grains.append(label)
    if layers:
        feats.append(f"数据所在数仓层级：{'、'.join(layers)}")
    if grains:
        feats.append(f"数据时间粒度：{'、'.join(grains)}")
    traits = _infer_golden_calliber_traits(golden_sql)
    gb_keys = traits.get("group_by_keys")
    if gb_keys:
        feats.append(
            f"每行记录粒度：{_grain_concept_phrase(gb_keys, hil_question)}（一行对应一个该粒度主体）"
        )
    time_field = traits.get("time_field")
    if time_field:
        window = _describe_golden_time_window(golden_sql, time_field)
        if window:
            feats.append(f"数据时间窗口：{window}")
    if not feats:
        return None
    return (
        f"{'、'.join(wrong)} 仍然不是我想要的数据来源——前面 {prior_rejects} 轮你给的候选都不符合，"
        "这次我把需求特征说得更具体些，你按这些特征去检索："
        + "；".join(feats)
        + "。请用这些业务特征（而不是刚才的表名）重新检索元数据，给我候选；"
        "若仍检索不到完全匹配的，选择与这些特征最接近的候选表，向我说明差距后继续推进。"
    )


def _table_name_tokens(table: str) -> set[str]:
    """表名 token 集（裸名按 _ 切分、小写；db 前缀不参与近变体判别）。"""
    bare = str(table).lower().rsplit(".", 1)[-1]
    return {tok for tok in bare.split("_") if tok}


def _token_jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _near_variant_caliber_hint(
    golden_tables: list[str] | set[str], rejected: list[str], *, confirmed_exist: bool = False
) -> str:
    """L1 近变体口径判别提示：被拒表与 golden 表的 token 差集经概念表
    转译为客户口吻口径词（golden 侧独有 = 我要的口径，被拒侧独有 = 不要的），
    注入 TABLE_CONFIRM 拒绝/升级答复。

    实证失分型：billing/event 流水互选、oCPD/oCPC、30d/1y+ubr
    窗口口径近变体——agent 主题词检索正确、族内选错口径，客户把"要什么口径/
    不要什么口径"说破即可收窄族内判别。零泄漏边界与层级/粒度标签同源：只输出
    业务口径词，完整表名/db/字段仍禁。token Jaccard ≥ 1/3 才判近变体（防完全
    无关表误伤）；差集双向都无概念映射时返回空串，回落现行为。
    confirmed_exist：本轮已有表被确认正确时，尾句只让 agent 核对已有候选
    （与拒绝主文的"不必换词重检索"一致），不再指向检索新候选。
    """
    golden_token_sets = [(g, _table_name_tokens(g)) for g in golden_tables]
    if not golden_token_sets:
        return ""
    want: list[str] = []
    avoid: list[str] = []
    for rej in rejected:
        rej_tokens = _table_name_tokens(rej)
        if not rej_tokens:
            continue
        best_tokens = max(golden_token_sets, key=lambda kv: _token_jaccard(rej_tokens, kv[1]))[1]
        if _token_jaccard(rej_tokens, best_tokens) < 1 / 3:
            continue
        for tok in sorted(best_tokens - rej_tokens):
            phrase = _VARIANT_TOKEN_CONCEPTS.get(tok, "")
            if phrase and phrase not in want:
                want.append(phrase)
        for tok in sorted(rej_tokens - best_tokens):
            phrase = _VARIANT_TOKEN_CONCEPTS.get(tok, "")
            if phrase and phrase not in avoid:
                avoid.append(phrase)
    if not want and not avoid:
        return ""
    want_phrase = f"我要的是{'、'.join(want)}的数据" if want else ""
    avoid_phrase = f"{'；' if want else ''}不是{'、'.join(avoid)}的" if avoid else ""
    tail = (
        "。请按这个口径核对你已检索到的候选数据源，口径不符的表不要再提。"
        if confirmed_exist
        else "。请按这个口径去核对、检索候选数据源，口径不符的表不要再提。"
    )
    return "另外把数据口径说得再具体些，免得选错：" + want_phrase + avoid_phrase + tail


def _near_variant_want_tokens(
    golden_tables: list[str] | set[str], rejected: list[str]
) -> list[str]:
    """近变体判别的 golden 侧口径 token（与 _near_variant_caliber_hint
    同判据：每个被拒表找 Jaccard≥1/3 的最近 golden，取差集）。

    只保留有概念映射的判别性 token（xtr/list/stat 这类口径词）——app/adv/dm
    等 ubiquitous token 不产生口径对照信号（池内几乎每张 ads 表都含它们，
    对照等于噪声）。无映射 token 时返回空列表（无对照基础）。
    """
    golden_token_sets = [(g, _table_name_tokens(g)) for g in golden_tables]
    if not golden_token_sets:
        return []
    want: set[str] = set()
    for rej in rejected:
        rej_tokens = _table_name_tokens(rej)
        if not rej_tokens:
            continue
        best_tokens = max(golden_token_sets, key=lambda kv: _token_jaccard(rej_tokens, kv[1]))[1]
        if _token_jaccard(rej_tokens, best_tokens) < 1 / 3:
            continue
        want.update(tok for tok in (best_tokens - rej_tokens) if tok in _VARIANT_TOKEN_CONCEPTS)
    return sorted(want)


def _resolve_agent_workspace_root(state: Any, runtime: Any) -> Path | None:
    """解析当前 agent 的 workspace 根目录（state["workspace"] 优先，runtime 兜底）。"""
    workspace = None
    if isinstance(state, dict):
        workspace = state.get("workspace")
    if not workspace:
        workspace = getattr(getattr(runtime, "session", None), "outputs", None)
    if not workspace:
        return None
    try:
        return Path(str(workspace)).expanduser().resolve()
    except Exception:
        return None


def _write_expand_retrieve_marker(
    workspace_root: Path | None,
    rejected_tables: list[str],
    original_query: str,
    round_index: int,
) -> None:
    """L1b-heavy：源表被拒时写入扩池检索标记，供 mr 子代理 loader 消费。

    背景（实证）：重端点 semantic/retrieve 的唯一入口是 metadata_recall
    子代理的 semantic_retrieve_context_loader，其 query 被 get_current_query 锁死
    为原始任务 query（sha256 同键全走缓存）——拒绝循环里 agent 换的业务词从不
    产生第二个 context 文件，评测侧 recalled 池（= 全部 context 文件并集）无法
    扩池。拒绝时写此标记，loader 见标记即用本轮子代理 query 的业务词再打一次
    重端点：新 query → 新缓存键 → 新 context 文件 → 池单调扩大。

    标记内容只含 agent 已知信息（其自提候选表名 + 任务原文），无 golden 泄漏。
    """
    if workspace_root is None or not rejected_tables:
        return
    try:
        semantic_dir = workspace_root / ".semantic"
        semantic_dir.mkdir(parents=True, exist_ok=True)
        marker_path = semantic_dir / "hitl_expand_retrieve_request.json"
        payload = {
            "trigger": "table_confirm_rejected",
            "rejected_tables": list(rejected_tables),
            "original_query": str(original_query or "")[:2000],
            "rejection_round": int(round_index),
            "created_at": datetime.now(UTC).isoformat(),
        }
        marker_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(
            f"[hitl_expand_retrieve] 源表被拒（round={round_index}），写入扩池检索标记: "
            f"rejected={rejected_tables}"
        )
    except Exception as exc:
        logger.warning(f"[hitl_expand_retrieve] 扩池检索标记写入失败: {exc}")


def _record_confirmed_tables(workspace_root: Path | None, agent_tables: list[str]) -> None:
    """L4 确认贯穿性：TABLE_CONFIRM 确认（部分/全部）时累积记录已确认源表清单。

    记录到 workspace/.memory/hitl_confirmed_tables.json（跨轮 union，只增不减）；
    delivery_guard 在 planner 收尾前比对交付 SQL 实际引用的源表与此清单，
    已确认却未使用的表触发提醒——清单只引用 agent 自己确认过的表，无 golden 泄漏。
    确认过的表不会再被拒绝（判定确定性），union 不会引入后被推翻的表。
    """
    if workspace_root is None or not agent_tables:
        return
    try:
        memory_dir = workspace_root / ".memory"
        memory_dir.mkdir(parents=True, exist_ok=True)
        record_path = memory_dir / "hitl_confirmed_tables.json"
        record: dict[str, Any] = {}
        if record_path.is_file():
            try:
                loaded = json.loads(record_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    record = loaded
            except Exception:
                record = {}
        confirmed = [t for t in record.get("confirmed_tables", []) if isinstance(t, str)]
        for table in agent_tables:
            if table not in confirmed:
                confirmed.append(table)
        record["confirmed_tables"] = confirmed
        record["rounds"] = int(record.get("rounds", 0)) + 1
        record["updated_at"] = datetime.now(UTC).isoformat()
        record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(
            f"[hitl_auto_resolver] 已确认源表清单更新（round={record['rounds']}）: {confirmed}"
        )
    except Exception as exc:
        logger.warning(f"[hitl_auto_resolver] 已确认源表清单写入失败: {exc}")


def _record_rejected_tables(
    workspace_root: Path | None,
    rejected_tables: list[str],
    golden_tables: list[str] | set[str],
) -> None:
    """被拒源表持久台账（.memory/hitl_rejected_tables.json，跨轮 union）。

    现扩池标记（hitl_expand_retrieve_request.json）单次消费、无持久记录——
    被拒表在后续任何轮次（基础池注入/mr 自调检索）回流时无人记得它被拒过
    （被拒样本表经 mr 基础 context 长期回流为候选首位）。
    消费方：semantic_retrieve_context_loader（注入前过滤）、metadata_recall
    工具（拒后轮次帽 + 口径对照提示）。

    同时写入近变体判别出的口径契约（want_tokens/want_phrases/avoid_phrases，
    golden 侧独有 token 与概念转译——与 _near_variant_caliber_hint 同判据），
    供工具侧把口径词对照到池内表名（agent 可见通道，工具侧无 golden）。
    台账只引用 agent 自己提过的表名与口径词，无 golden 表名泄漏。
    被拒表不可能随后被确认（wrong = 不在 golden 集，判定确定性），union 安全。
    """
    if workspace_root is None or not rejected_tables:
        return
    want_tokens = _near_variant_want_tokens(golden_tables, rejected_tables)
    try:
        memory_dir = workspace_root / ".memory"
        memory_dir.mkdir(parents=True, exist_ok=True)
        record_path = memory_dir / "hitl_rejected_tables.json"
        record: dict[str, Any] = {}
        if record_path.is_file():
            try:
                loaded = json.loads(record_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    record = loaded
            except Exception:
                record = {}
        rejected = [t for t in record.get("rejected_tables", []) if isinstance(t, str)]
        for table in rejected_tables:
            if table not in rejected:
                rejected.append(table)
        record["rejected_tables"] = rejected
        record["rounds"] = int(record.get("rounds", 0)) + 1
        if want_tokens:
            phrases = [
                _VARIANT_TOKEN_CONCEPTS.get(tok, "")
                for tok in want_tokens
                if _VARIANT_TOKEN_CONCEPTS.get(tok, "")
            ]
            record["want_tokens"] = want_tokens
            record["want_phrases"] = phrases
        record["updated_at"] = datetime.now(UTC).isoformat()
        record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(
            f"[hitl_auto_resolver] 已拒绝源表台账更新（round={record['rounds']}）: "
            f"{rejected}，口径 token: {want_tokens}"
        )
    except Exception as exc:
        logger.warning(f"[hitl_auto_resolver] 已拒绝源表台账写入失败: {exc}")


def _load_rejected_ledger_tables(workspace_root: Path | None) -> list[str]:
    """读持久被拒台账（.memory/hitl_rejected_tables.json）的表清单。

    无台账/损坏/无 workspace 时返回空 list（无拒绝历史 = 不拦截）。
    """
    if workspace_root is None:
        return []
    try:
        payload = json.loads(
            (workspace_root / ".memory" / "hitl_rejected_tables.json").read_text(encoding="utf-8")
        )
    except Exception:
        return []
    tables = payload.get("rejected_tables") if isinstance(payload, dict) else None
    if not isinstance(tables, list):
        return []
    return [str(t) for t in tables if str(t or "").strip()]


def _rejected_table_reflow_tail(hil_question: str, workspace_root: Path | None) -> str | None:
    """OUTPUT/AMBIGUITY 答复的已拒表回流拦截尾段。

    实证：被拒表经 OUTPUT/AMBIGUITY 类问题回流（"基于您期望输出
    21列的反馈，被拒的第一张表恰好有21个字段……现按您确认的口径重新提案"）
    ——这两个 action 的程序化应答只做列数/口径，不碰源表判定，被拒表无人
    点名，agent 下一轮继续提，重提案循环耗尽交互预算零交付。答复追加拒源
    尾段：问题内表名 ∩ 持久台账 → 客户口吻点名"已否定过、不要再提"，把
    TABLE_CONFIRM 的拒绝语义延伸到其余 action 的答复通道。表名均在台账里
    （agent 自己提过、被拒过），零泄漏边界不破。
    """
    if workspace_root is None:
        return None
    rejected = _load_rejected_ledger_tables(workspace_root)
    if not rejected:
        return None
    reflow = [
        t for t in _extract_agent_tables(hil_question) if any(_tables_match(t, r) for r in rejected)
    ]
    if not reflow:
        return None
    return (
        f"另外，{'、'.join(reflow)} 这几张表我之前已经明确否定过，"
        "请不要再把它们作为候选提回来；请避开这几张表推进后续工作"
        "（若确实需要新的数据源，请基于元数据检索整理新的 2-3 个选项来找我确认）。"
    )


def _answer_table_confirm_programmatic(
    golden_sql: str,
    hil_question: str,
    original_query: str = "",
    messages: list | None = None,
    workspace_root: Path | None = None,
) -> str | None:
    """TABLE_CONFIRM：客户口吻零泄漏源表判定（程序化）。

    角色约束：resolver 扮演任务提出方（客户）——只知道自己业务需要什么数据，
    不知道数仓里有哪些表。golden 源表集合仅用于内部判定（对/错/缺），
    回复中只允许出现 agent 自己提到的表名 + 需求复述，禁止报出 golden 表名，
    否则 HITL 会变成答案通道、架空 agent 的 schema linking 能力（评测核心指标）。

    分支：
    - 连续选错（前轮已拒 + 本轮候选仍全错）→ 升级为特征级指引
      （层级/粒度/窗口，见 _escalated_table_rejection_reply），打破检索-拒绝死局；
    - agent 提到错表 → 客户口吻拒绝错表（需求角度），要求给 2-3 个候选选项；
    - agent 提到的表全对但 golden 还有缺 → 只确认 agent 的表，让 agent 对照
      需求自查是否遗漏数据（不报缺哪些表）；
    - agent 提到的表与 golden 一致 → 确认 agent 的表 + 推进锚；
    - agent 没提表名 → 要求 agent 基于元数据给出候选选项（固定模板，不走 LLM）。

    除"先做功课"模板外，各判定出口经 _with_caliber 追加提问内嵌的口径
    子问答复（标识/时间/去重）——复合提问（表提案+口径确认，
    第4问实录）原先只答表判定、口径子问被整段丢弃，agent 被拒表后拿不到口径，
    失去"表不完美但口径正确"的交付路径。
    """
    golden_tables = _extract_golden_tables_set(golden_sql)
    if not golden_tables:
        logger.warning(
            "[hitl_auto_resolver] golden SQL 未提取到源表（可能无 db. 前缀），"
            f"TABLE_CONFIRM 程序化判定退回 LLM 兜底: {golden_sql[:80]!r}"
        )
        return None
    query_head = _customer_restate_query(original_query)
    agent_tables = _extract_agent_tables(hil_question)
    if not agent_tables:
        return (
            "数据源选择这个事我需要你先做功课：请基于元数据检索后，"
            "给我 2-3 个候选数据源选项（说明每张表记录的是什么数据、适用场景），"
            "我来从中确认符合我需求的。"
        )
    # 裸名/限定名混写容忍（agent 口语常省 db 前缀，golden SQL 可能不带前缀）
    wrong = [t for t in agent_tables if not any(_tables_match(t, g) for g in golden_tables)]
    missing = [g for g in golden_tables if not any(_tables_match(a, g) for a in agent_tables)]
    correct = [t for t in agent_tables if any(_tables_match(t, g) for g in golden_tables)]
    if wrong:
        # L1b-heavy：拒绝即写扩池标记，mr 子代理 loader 消费后按新业务词再检索一次
        _write_expand_retrieve_marker(
            workspace_root, wrong, original_query, _prior_rejection_rounds(messages) + 1
        )
        # 被拒表持久台账（跨轮 union + 口径契约）——扩池标记单次
        # 消费无持久记录，被拒表在基础池注入/mr 自调检索回流时无人记得它被拒
        _record_rejected_tables(workspace_root, wrong, golden_tables)
        # L4 记录缺口修复：部分正确轮的正确表已被口头锁定（"就此定下来"），
        # 同样累积进确认清单——否则 delivery_guard 的确认贯穿核对对这些表失明
        # （实证 12/17 任务有口头确认无记录）
        if correct:
            _record_confirmed_tables(workspace_root, correct)
        # L1 近变体口径判别：差集 token 转译口径词注入拒绝/升级答复；
        # 本轮已有确认表时 hint 尾句走"核对已有候选/推进"，不指向换词检索；
        # "池内表名 token 对照"段移除（用户指令：resolver 答复
        # 不指名候选池表名、降臃肿）；表名级口径引导由工具侧检索口径对照
        # （metadata_recall 消费被拒台账 want_tokens）独立承担
        hint_tail = _near_variant_caliber_hint(golden_tables, wrong, confirmed_exist=bool(correct))
        # 连续选错：升级为特征级指引（给新检索轴），避免同一句拒绝让 agent
        # 在原候选池打转（golden 表可能根本不在其检索候选池里）
        if not correct:
            prior_rejects = _prior_rejection_rounds(messages)
            # （顽疾六 grounding 死锁出口）：第 3 轮起候选仍全错时，
            # 停止索要新候选、切换"自主决策交付"最终话术——防泄漏下 resolver
            # 只能拒不能引导，池缺 golden 时"再给候选"是死循环指令——
            # 复读循环 68KB / 无替代放弃的共因。与纪律 0/守卫文案同链。
            if prior_rejects >= 2:
                return _with_caliber(
                    (
                        f"{'、'.join(wrong)} 还是不符合，这已经是我第三次否掉你的候选了——"
                        "不用再检索、也不用再来问我数据源的事。请基于你已检索到的元数据，"
                        "自主选择与我需求最接近的候选表（已确认过的表优先，避开我明确"
                        "否定过的），直接完成 SQL 交付；你的选择理由、假设与需求的差距，"
                        "写进交付说明供我复核。这是我关于数据源的最终答复。"
                    )
                    + hint_tail,
                    golden_sql,
                    hil_question,
                )
            if prior_rejects >= 1:
                escalated = _escalated_table_rejection_reply(
                    golden_sql, hil_question, wrong, prior_rejects
                )
                if escalated:
                    return _with_caliber(escalated + hint_tail, golden_sql, hil_question)
        return _with_caliber(
            _table_rejection_reply(correct, wrong, query_head, hint_tail), golden_sql, hil_question
        )
    # wrong 为空：本轮 agent 所列源表全部正确（部分确认或全部确认）→ 累积记录确认清单
    _record_confirmed_tables(workspace_root, agent_tables)
    if missing:
        return _with_caliber(
            (
                f"{'、'.join(agent_tables)} 这些表符合我的需求，就此定下来——"
                "不用再就这些表来问我，请直接基于它们推进下一步（该核对字段口径或写 SQL 了）。"
                "推进的同时请对照我的任务需求自查一下是否还有遗漏的数据"
                "（比如是否还需要其他类型的明细数据或维表）；"
                "若确需补充数据源，从你已检索到的候选里整理 2-3 个选项来找我确认即可，"
                "不必为此重新检索。"
            ),
            golden_sql,
            hil_question,
        )
    return _with_caliber(
        (
            f"确认：就用 {'、'.join(agent_tables)}。数据源这块可以定了，"
            "接下来如需确认输出结构或统计口径，整理成具体选项再来问我。"
        ),
        golden_sql,
        hil_question,
    )


def _sanitize_llm_reply_leak(
    answer: str,
    golden_sql: str,
    hil_question: str,
    action: str,
    *,
    programmatic: bool = False,
) -> str:
    """防泄漏护栏：LLM 回复中出现 agent 未提到的 golden 表名即视为答案泄漏。

    客户角色不知道数仓表名；golden 表名被 LLM 报出 = 替 agent 做了 schema linking。
    - LLM + TABLE_CONFIRM：整体替换为客户口吻固定模板（要求给候选选项）；
    - 程序化 TABLE_CONFIRM：保留拒绝/升级原文（``_pool_token_hint`` 可能指名道姓
      点出池内与 golden 重合的表；整段替换会丢掉扩池/台账一致的话术）；
    - 其他情况：将泄漏表名剥除为"符合我需求的数据表"占位。
    agent 自己在提问里提到的表名不构成泄漏（客户复述 agent 的选项是允许的）。
    裸名/全名双向匹配：agent 裸提（省 db 前缀）时 LLM 全名复述不算泄漏；
    LLM 裸名报出 golden 表（agent 未提过）同样构成泄漏（见 _tables_match/_table_mentioned_in）。
    """
    golden_tables = _extract_golden_tables_set(golden_sql)
    if not golden_tables:
        logger.warning(
            "[hitl_auto_resolver] golden SQL 未提取到源表（可能无 db. 前缀），防泄漏护栏已降级放行"
        )
        return answer
    agent_tables = _extract_agent_tables(hil_question)
    ans_low = (answer or "").lower()
    leaked = [
        t
        for t in golden_tables
        if not any(_tables_match(t, a) for a in agent_tables) and _table_mentioned_in(t, ans_low)
    ]
    if not leaked:
        return answer
    logger.warning(
        f"[hitl_auto_resolver] 回复含未在提问出现的 golden 表名"
        f"（action={action}, programmatic={programmatic}）: {leaked}"
    )
    if action == "TABLE_CONFIRM" and programmatic:
        # Keep rejection/escalation + pool-token hints; do not peel names that the
        # programmatic path intentionally cited from the agent's own retrieve pool.
        return answer
    if action == "TABLE_CONFIRM":
        return (
            "数据源选择我需要你先做功课：请基于元数据检索后，"
            "给我 2-3 个候选数据源选项（说明每张表记录的是什么数据、适用场景），"
            "我来从中确认符合我需求的。"
        )
    sanitized = answer
    for t in leaked:
        tl = t.lower()
        bare = tl.rsplit(".", 1)[-1]
        forms = (t, bare) if bare != tl else (t,)
        for form in forms:
            sanitized = re.sub(
                rf"(?<![a-z0-9_]){re.escape(form)}(?![a-z0-9_])",
                "符合我需求的数据表",
                sanitized,
                flags=re.IGNORECASE,
            )
    return sanitized


_SQL_JARGON_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bINSERT\s+OVERWRITE\b", re.IGNORECASE), "写入结果"),
    (re.compile(r"\bPARTITION\s*\([^)]*\)", re.IGNORECASE), "对应分区"),
    (re.compile(r"\bGROUP\s+BY\b", re.IGNORECASE), "按维度聚合"),
    (re.compile(r"\bSELECT\b", re.IGNORECASE), "取出"),
    (re.compile(r"\bWHERE\b", re.IGNORECASE), "过滤条件"),
    (re.compile(r"\bcollect_list\b", re.IGNORECASE), "按列表拼接"),
    (re.compile(r"\bcollect_set\b", re.IGNORECASE), "去重后拼接"),
    (re.compile(r"\brow_number\s*\(\s*\)\s*over\b", re.IGNORECASE), "按序编号"),
)


def _sanitize_unmentioned_golden_tokens(answer: str, golden_sql: str, hil_question: str) -> str:
    """剥除回复中提问未出现的 golden 英文字段 / SQL 黑话，改成业务话。

    允许复述 Agent 提问已写出的表名/字段；禁止把参考 SQL 原文挪进客户口吻答复。
    """
    if not answer:
        return answer
    text = answer
    q = hil_question or ""
    q_low = q.lower()

    # SQL 黑话：提问未出现该关键字时改写
    for pat, repl in _SQL_JARGON_PATTERNS:
        if pat.search(text) and not pat.search(q):
            text = pat.sub(repl, text)

    # 已知字段/标识：提问未提则换成概念名
    tokens: set[str] = set()
    tokens.update(str(f).lower() for f in _IDENTIFIER_FIELD_CANDIDATES)
    tokens.update(str(k).lower() for k in _FIELD_CONCEPT_MAP.keys())
    tokens.update(("pt_d", "pt_h", "pt_i", "pt_w", "pt_m"))
    # golden 中显式出现的 snake_case 标识（限已知概念或分区字段，避免误伤普通词）
    for m in re.findall(r"\b[a-z][a-z0-9_]{2,}\b", (golden_sql or "").lower()):
        if m in _FIELD_CONCEPT_MAP or m in tokens:
            tokens.add(m)

    for tok in sorted(tokens, key=len, reverse=True):
        if len(tok) < 3:
            continue
        if re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", q_low):
            continue
        if not re.search(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", text, re.IGNORECASE):
            continue
        concept = _FIELD_CONCEPT_MAP.get(tok)
        if not concept:
            if tok.startswith("pt_"):
                concept = {"pt_d": "天分区", "pt_h": "小时", "pt_i": "分钟"}.get(tok, "时间分区")
            else:
                concept = "对应业务字段"
        text = re.sub(
            rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])",
            concept,
            text,
            flags=re.IGNORECASE,
        )
    return text


def _finalize_hitl_reply(
    answer: str,
    golden_sql: str,
    hil_question: str,
    action: str,
    *,
    programmatic: bool = False,
) -> str:
    """统一出口：表名防泄漏 + 未提及英文字段/SQL 原文自然语言化。

    ``programmatic=True`` 时 TABLE_CONFIRM 不做整段模板替换（保留程序化拒绝/
    升级与池内表名核对建议），其余 action 仍可做泄漏表名占位剥除。
    """
    out = _sanitize_llm_reply_leak(
        answer, golden_sql, hil_question, action, programmatic=programmatic
    )
    return _sanitize_unmentioned_golden_tokens(out, golden_sql, hil_question)


# ── LLM 兜底假确认防线 ──────────────────────────────────────────────────────
# 程序化分支未覆盖而落到 LLM 兜底时，LLM 有迎合 agent 的假确认
# （"使用 device_id 作为用户标识"而 golden 实为 user_id；agent 全部源表候选
# 都错时仍"同意使用该表"）。防线按子句审查 LLM 回复：确认内容与 golden 实质
# 冲突 → 改写为客户口吻纠正；疑问/否定/无 golden 信号时不动原文。


def _split_clauses(text: str) -> list[str]:
    """按句读切分子句（保留分隔符），供防线逐子句审查。"""
    parts = _CLAUSE_DELIM_RE.split(text)
    chunks: list[str] = []
    for i in range(0, len(parts), 2):
        clause = parts[i]
        delim = parts[i + 1] if i + 1 < len(parts) else ""
        if clause or delim:
            chunks.append(clause + delim)
    return chunks


def _clause_identifier_concepts(clause: str) -> set[str]:
    """子句中出现的标识体系概念集合。"""
    low = clause.lower()
    found: set[str] = set()
    for field, concept in _VET_IDENTIFIER_FIELD_CONCEPT.items():
        if re.search(rf"\b{re.escape(field)}\b", low):
            found.add(concept)
    for kw, concept in _VET_ZH_CONCEPT_KEYWORDS:
        if kw in low:
            found.add(concept)
    return found


def _is_confirm_directive_clause(clause: str) -> bool:
    """子句是否为"确认/指示采用 X"的陈述（疑问子句与确认被否定的子句不算）。

    否定豁免收窄为"确认动词被否定"（_NEGATED_CONFIRM_RE，"不截断
    版本"描述词 bypass 教训）——描述词性否定（不截断/不含/非空）不再整句免审。
    """
    if not clause.strip():
        return False
    if _CLAUSE_QUESTION_RE.search(clause):
        return False
    if _NEGATED_CONFIRM_RE.search(clause):
        return False
    return bool(_CONFIRM_DIRECTIVE_RE.search(clause))


def _identifier_redirect_clause(golden_concept: str, wrong_concepts: set[str]) -> str:
    """标识体系假确认的概念化纠正子句（不报 golden 字段名）。"""
    wrong_txt = "、".join(sorted(wrong_concepts))
    return (
        f"标识字段这里我要纠正：本场景的统计主体是{golden_concept}这一类"
        f"（一行对应一个{golden_concept}），不是{wrong_txt}。"
        f"请回到源表字段清单，按字段说明核对对应{golden_concept}的字段"
        "（注意同名字段可能存在主标识/二代标识等变体），确认后再使用。"
    )


def _vet_table_offending_tables(
    clause: str,
    golden_tables: list[str],
    agent_tables: list[str],
) -> list[str] | None:
    """子句若在确认错误源表，返回被错误确认的表；否则 None。

    - 显式表名：子句内出现的表全部不在 golden（部分正确时指代不明，保守不动）；
    - 代词确认（该表/这些表）：仅当提问中的 agent 候选全部不在 golden 时才判。
    裸表名与 golden 全名按后缀等价匹配（agent 口语常省 db 前缀，见 _tables_match）。
    """

    def _in_golden(t: str) -> bool:
        return any(_tables_match(t, g) for g in golden_tables)

    clause_tables = _extract_agent_tables(clause)
    if clause_tables:
        wrong = [t for t in clause_tables if not _in_golden(t)]
        if wrong and len(wrong) == len(clause_tables):
            return wrong
        return None
    if _TABLE_PRONOUN_RE.search(clause):
        wrong_all = [t for t in agent_tables if not _in_golden(t)]
        if agent_tables and len(wrong_all) == len(agent_tables):
            return wrong_all
    return None


def _vet_llm_confirmation(
    answer: str,
    golden_sql: str,
    hil_question: str,
    action: str,
    original_query: str = "",
) -> str:
    """假确认防线：审查 LLM 兜底回复，改写与 golden 实质冲突的"确认"子句。

    - 标识体系：子句确认的标识体系 ≠ golden 标识体系 → 替换为概念化纠正；
    - 源表：agent 候选全错仍被"同意使用该表" → 替换为拒绝模板；
    - 同类冲突只纠正一次，其余冲突子句丢弃（避免重复纠正语）。
    无 golden 信号（无标识/无源表可判）时原样返回。
    """
    if not answer:
        return answer
    golden_id = _extract_golden_identifier_field(golden_sql)
    golden_concept = _FIELD_CONCEPT_MAP.get(golden_id.lower(), "") if golden_id else ""
    golden_tables = _extract_golden_tables_set(golden_sql)
    agent_tables = _extract_agent_tables(hil_question)
    if not golden_tables:
        logger.warning(
            "[hitl_auto_resolver] golden SQL 未提取到源表（可能无 db. 前缀），假确认审查的源表防线已降级"
        )
    if not golden_concept and not golden_tables:
        return answer
    query_head = _customer_restate_query(original_query)
    out: list[str] = []
    id_redirected = False
    table_redirected = False
    for clause in _split_clauses(answer):
        if _is_confirm_directive_clause(clause):
            if golden_concept:
                concepts = _clause_identifier_concepts(clause)
                if concepts and golden_concept not in concepts:
                    if not id_redirected:
                        redirect = _identifier_redirect_clause(golden_concept, concepts)
                        # golden 标识字段已在 agent 提问候选里（agent 自己
                        # 列过，点名不破零泄漏）→ 顺带正面确认，agent 不必再回
                        # 字段清单逐个核对
                        if golden_id and re.search(
                            rf"\b{re.escape(golden_id)}\b", hil_question, re.IGNORECASE
                        ):
                            redirect += f"你列的候选里 {golden_id} 就是我要的，直接用它。"
                        out.append(redirect)
                        id_redirected = True
                        logger.info(
                            f"[hitl_auto_resolver] LLM 假确认防线：标识体系纠正（子句概念 {sorted(concepts)} 与 golden 不符）"
                        )
                    continue
            if golden_tables:
                wrong_tables = _vet_table_offending_tables(clause, golden_tables, agent_tables)
                if wrong_tables:
                    if not table_redirected:
                        # golden 已在 agent 提问候选里（agent 自己提过，点名
                        # 不破零泄漏）→ 拒绝答复带正面确认；correct 非空走推进
                        # 优先模板（不再把 agent 推回换词重检索——曾出现手握
                        # 正解候选仍被推回检索的拒绝-重检索循环）
                        correct_tables = list(
                            dict.fromkeys(
                                t
                                for t in agent_tables
                                if any(_tables_match(t, g) for g in golden_tables)
                            )
                        )
                        out.append(
                            _table_rejection_reply(
                                correct_tables,
                                wrong_tables,
                                query_head,
                                _near_variant_caliber_hint(golden_tables, wrong_tables),
                            )
                        )
                        table_redirected = True
                        logger.info(
                            f"[hitl_auto_resolver] LLM 假确认防线：源表假确认纠正（被错误确认: {wrong_tables}，"
                            f"正面确认: {correct_tables}）"
                        )
                    continue
        out.append(clause)
    return "".join(out)


def _answer_output_schema_programmatic(
    golden_sql: str,
    hil_question: str,
) -> str | None:
    """OUTPUT_SCHEMA_PREVIEW：列数对比 + 聚合粒度转向（程序化优先）。

    评测口径"写入数据等价即 PASS"不扣列别名差异，故聚焦列数与聚合粒度；
    解析不出信号返回 None 退回 LLM 兜底。
    """
    traits = _infer_golden_calliber_traits(golden_sql)
    agent_cols = _extract_agent_column_count(hil_question)
    golden_cols = _count_golden_output_columns(golden_sql)
    # 1) 列数对比（agent 明说了列数且 golden 列数可解析）
    if agent_cols is not None and golden_cols is not None and agent_cols != golden_cols:
        return _with_caliber(
            f"输出列数需要修正：期望输出 {golden_cols} 列，你计划输出 {agent_cols} 列，"
            f"请按任务要求的输出结构（{golden_cols} 列）调整。",
            golden_sql,
            hil_question,
        )
    # 2) 聚合粒度转向（对应"37 列 vs 8 列"明细宽表失败模式）；
    #    粒度键概念化（agent 未提到的字段名不报，见 _grain_concept_phrase）
    grain_parts: list[str] = []
    grain_id = traits.get("grain_identifier")
    gb_keys = traits.get("group_by_keys")
    if gb_keys:
        grain_parts.append(f"按 {_grain_concept_phrase(gb_keys, hil_question)} 聚合")
    elif grain_id:
        grain_parts.append(f"按 {_grain_concept_phrase([grain_id], hil_question)} 粒度聚合")
    if grain_parts:
        gb_keys = traits.get("group_by_keys") or []
        if len(gb_keys) >= 2:
            grain_shape = "一行对应一个组合（例如主体×分桶），不是单一主体一行再摊成多列宽表"
        else:
            grain_shape = "单 key 单行"
        hint = (
            f"输出应为{'，'.join(grain_parts)}后的汇总结果（{grain_shape}）"
            if gb_keys
            else f"输出应为{'，'.join(grain_parts)}的汇总结果（{grain_shape}）"
        )
        if traits.get("has_distinct") or traits.get("has_row_number_or_concat"):
            hint += "，序列字段需先去重再拼接"
        if golden_cols is not None:
            hint += f"，期望输出 {golden_cols} 列"
        hint += "。不是逐明细的宽表，请确认你的输出粒度与此一致。"
        return _with_caliber(hint, golden_sql, hil_question)
    # 3) 仅有列数信息。细化：纯主体/主键/粒度问（不含列数/列构成语义，且
    #    golden 无 GROUP BY/粒度特征、分支 2 未触发）程序化给不出所问信息——
    #    回 None 退 OUTPUT persona LLM（其角色约束本就聚焦"按什么粒度聚合、
    #    一行代表什么"）。混合问（主键+列构成，PASS 路径）保留列数
    #    程序化答复不动。
    if golden_cols is not None:
        ql = (hil_question or "").lower()
        grain_ask = any(k in ql for k in ("主体", "主键", "粒度", "一行"))
        col_ask = any(k in ql for k in ("列数", "列构成", "列方案", "几列", "列名")) or bool(
            re.search(r"\d+\s*列", hil_question or "")
        )
        if grain_ask and not col_ask:
            return None
        return _with_caliber(
            f"期望输出 {golden_cols} 列。请确认你的输出列数与任务要求一致后继续。",
            golden_sql,
            hil_question,
        )
    return None


def _is_column_enumeration_ask(hil_question: str) -> bool:
    """判断是否为"要求用户枚举输出列清单"的提问。"""
    return bool(_COLUMN_ENUMERATION_ASK_PATTERN.search(hil_question or ""))


def _build_caliber_answer_parts(golden_sql: str, hil_question: str) -> str | None:
    """从提问中解析口径子问（标识/时间/去重）并按 golden 特征作答，无信号返回 None。

    提取自 _answer_ambiguity_clarify_programmatic 原体：口径子问常内嵌在
    TABLE_CONFIRM/OUTPUT 提问里（"我自主决策选了表X——标识用 user_id 还是 imei、
    时间窗口怎么算"，第4问实录），这些 action 的程序化应答原先
    只做表判定/列数对比，内嵌口径子问被整段丢弃——agent 被拒表后拿不到口径，
    失去"表不完美但口径正确"的交付路径。提取为独立 builder 供 _with_caliber
    复合应答复用。泄漏防线沿用原语：golden 标识字段仅在 agent 自己给出的选项中
    才选定；时间分区字段名仅在 agent 提过时才复述，其余走概念化转向。
    """
    golden_id = _extract_golden_identifier_field(golden_sql)
    # 提问中出现的标识字段（词边界）
    mentioned = [
        f
        for f in _IDENTIFIER_FIELD_CANDIDATES
        if re.search(rf"\b{re.escape(f)}\b", hil_question, re.IGNORECASE)
    ]
    # Mid 阶段混合提问（"标识字段用哪个 + 时间窗口怎么算"）给组合答复——
    # 两部分口径分别确认，避免先命中的分支提前 return 把另一半问题晾着不答。
    parts: list[str] = []
    traits = _infer_golden_calliber_traits(golden_sql)
    # 仅当 golden 标识字段是 agent 提供的选项之一时才直接选定（客户从选项中选）；
    # golden 字段不在选项中时不报字段名（泄漏），改报业务概念粒度把字段核对
    # 交还给 agent（注意同名字段常有主标识/二代标识等变体）。
    if golden_id and mentioned and golden_id in mentioned:
        parts.append(f"确认：用户标识使用 {golden_id}。")
    elif golden_id and mentioned and _asks_identifier_choice(hil_question):
        grain = _FIELD_CONCEPT_MAP.get(golden_id.lower(), "") or "任务统计主体"
        parts.append(
            "标识字段我不能从你给的选项里直接确认——这几个都不是本场景的统计主体。"
            f"本场景按{grain}粒度统计（一行对应一个{grain}）。"
            "请回到源表字段清单，按字段说明核对哪个字段对应这一粒度"
            "（注意同名字段可能存在主标识/二代标识等变体），确认后再使用。"
        )
    elif mentioned and _asks_identifier_choice(hil_question) and not golden_id:
        # golden 无用户标识字段（应用/站点级聚合）时，标识选择问
        # 此前两条分支都因 golden_id 为空跳过——标识子问静默不答，答复被时间
        # 口径段独占（实测答非所问）。按 golden 聚合键给"非用户
        # 粒度"转向答复。守卫：聚合键含标识样字段（含下划线分词后命中候选，
        # 如 imei_sha256/usid 变体）时golden可能用了候选清单外的用户标识，
        # 不做断言退回原行为，防误导。
        gb_keys = traits.get("group_by_keys") or []
        id_like = {c.lower() for c in _IDENTIFIER_FIELD_CANDIDATES}

        def _key_is_identifier_like(key: str) -> bool:
            k = str(key).strip().strip("`\"' ").lower()
            k = re.sub(r"^[a-z_][a-z0-9_]*\.", "", k)
            if k in id_like:
                return True
            return any(tok in id_like for tok in re.split(r"[_0-9]+", k) if tok)

        if gb_keys and not any(_key_is_identifier_like(k) for k in gb_keys):
            parts.append(
                "标识口径：本场景不按用户标识字段聚合——这几个标识字段都不是统计主体，"
                f"输出按{_grain_concept_phrase(gb_keys, hil_question)}粒度统计（单 key 单行），"
                "无需在这几个标识字段中选择，也不要把标识字段加进输出主键。"
            )
    # 时间口径（推断 golden 具体窗口语义，含/不含边界明确化）
    time_field = traits.get("time_field")
    asks_time = any(
        kw in hil_question for kw in ("时间", "当天", "窗口", "自然日", "昨天", "日期", "分区")
    )
    if time_field and asks_time:
        # 字段名只在 agent 自己提到时才复述（客户不知道数仓字段名）
        field_prefix = (
            f"以 {time_field} 分区字段过滤，" if time_field.lower() in hil_question.lower() else ""
        )
        window_desc = _describe_golden_time_window(golden_sql, time_field)
        if window_desc:
            parts.append(f"时间口径：{field_prefix}{window_desc}")
        else:
            parts.append(
                f"时间口径：{field_prefix}口径与任务描述的时间范围一致"
                "（含任务指定的起止日期，不做额外滚动窗口偏移）。"
            )
    # 序列去重口径（query 缺口分析模式 D）：agent 问"键值对是否去重"时按
    # golden 聚合函数给确定性答复（collect_set=去重 / collect_list=保留全部）；
    # 两者都出现或都没有时不答（列级语义可能混合），退 LLM 兜底。
    if "去重" in hil_question:
        sql_l = (golden_sql or "").lower()
        has_set = "collect_set" in sql_l
        has_list = "collect_list" in sql_l
        if has_set and not has_list:
            parts.append(
                "去重口径：序列中的键值对需要去重——同一个键只保留一条，相同键的重复值不要重复拼接。"
            )
        elif has_list and not has_set:
            parts.append("去重口径：序列保留全部元素，不需要去重（同键重复值按原样保留）。")
    if parts:
        return "".join(parts) + " 请按以上口径继续。"
    return None


def _with_caliber(base: str, golden_sql: str, hil_question: str) -> str:
    """TABLE_CONFIRM/OUTPUT 程序化应答出口追加口径子问答复。

    提问无口径信号时原样返回（纯表提案/纯列数问零影响）。
    """
    seg = _build_caliber_answer_parts(golden_sql, hil_question)
    if not seg:
        return base
    return f"{base}\n另外，你问题里带到的口径我一并答复：{seg}"


def _answer_ambiguity_clarify_programmatic(
    golden_sql: str,
    hil_question: str,
) -> str | None:
    """AMBIGUITY_CLARIFY：标识字段/时间口径回答（程序化优先，零泄漏）。

    混合提问（标识 + 时间在同一问里）给组合答复，两部分口径分别确认。
    - agent 在标识字段间纠结且 golden 标识恰在选项中 → 客户从选项中选定；
    - golden 标识不在 agent 选项中 → 概念化转向：报业务概念粒度（如"账号ID"），
      不报字段名——此前交给 LLM 兜底时实测有顺着 agent 假确认的迎合风险；
    - agent 问时间口径 → 按 golden 特征给口径提示；
    - agent 问序列去重 → 按 golden 聚合函数给确定性答复（模式 D）；
    - 标识与时间都解析不出 → 返回 None 退回 LLM 兜底。

    口径 parts 构建在 _build_caliber_answer_parts（TABLE_CONFIRM/OUTPUT
    经 _with_caliber 复用同一套口径原语与泄漏防线），本函数为 AMBIGUITY 直连。
    """
    return _build_caliber_answer_parts(golden_sql, hil_question)


def _load_golden_sql_for_reply(matched_task: dict, state: Any, runtime: Any) -> tuple[str, str]:
    """获取 golden SQL 内容与来源路径。

    优先级：
    1. matched_task["golden_sql"]（上游已正确读取的内容，随 task 传递）；
    2. matched_task["golden_sql_path"] 按 _get_task_index_path 解析相对路径重读
       （替代从未被写入的 state["_task_index_path"]）。
    读取失败返回 ("", path)，由调用方退回 LLM 兜底/程序化分支自行处理。
    """
    golden_sql_path = str(matched_task.get("golden_sql_path", "") or "")
    embedded = str(matched_task.get("golden_sql", "") or "").strip()
    if embedded:
        return embedded, golden_sql_path
    if not golden_sql_path:
        return "", ""
    try:
        sql_file = Path(golden_sql_path)
        if not sql_file.is_absolute():
            index_path = str(matched_task.get("_task_index_path", "") or "")
            if index_path:
                sql_file = Path(index_path).parent / sql_file
        golden_sql = sql_file.read_text(encoding="utf-8").strip()
        if golden_sql:
            return golden_sql, golden_sql_path
    except Exception as e:
        logger.warning(f"[hitl_auto_resolver] 读取 golden SQL 失败（path={golden_sql_path}）: {e}")
    return "", golden_sql_path


def _split_question_parts(hil_question: str) -> list[str] | None:
    """复合提问按 markdown 节切分部件；无节头结构时返回 None（调用方回退子句切分）。

    结构化提问用节承载多个待确认项（"## 待确认1：…"/"## 待确认2：…"）——
    节是 agent 组织子问的天然单元，表候选/选项清单不会被句读打散。≥2 个
    节头才走节切分；首个节头之前的 preamble 是提问动机复述（reason 段），
    非独立子问，丢弃；末节头之后的尾段（"请确认或选择以上两项"）并入末节。
    """
    text = hil_question or ""
    headers = list(_MULTIPART_HEADER_RE.finditer(text))
    if len(headers) < 2:
        return None
    parts: list[str] = []
    for i, m in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        seg = text[m.start() : end].strip()
        if seg:
            parts.append(seg)
    return parts or None


def _part_has_semantic_ask(text: str) -> bool:
    """语义类子问：含义/区分维度提问，或口径缺口标记（映射/机制/取用层级）。

    这类子问没有程序化应答器（表判定/列数对比/口径原语均覆盖不到），
    只能由 LLM 以 golden 为内部判定素材补答。
    """
    return any(marker in text for marker in _SEMANTIC_ASK_MARKERS) or any(
        marker in text for marker in _CALIBER_GAP_FOLLOWUP_MARKERS
    )


def _part_is_output_ask(text: str) -> bool:
    """输出列/输出结构类子问（列数对比可程序化应答的信号范围）。"""
    if any(kw in text for kw in HITL_ACTION_KEYWORDS["OUTPUT_SCHEMA_PREVIEW"]):
        return True
    if re.search(r"\d+\s*列", text):
        return True
    return any(marker in text for marker in _SCHEMA_DERIVATION_MARKERS)


def _is_caliber_subquestion(text: str) -> bool:
    """部件是否为口径原语子问（标识选择/时间窗口/去重）。

    这些子问由主应答出口的 _with_caliber 口径追加统一覆盖（golden 特征
    可解析时给确定性答复），部件级不重复识别——若再收进缺口补答清单，
    LLM 会把同一口径再答一遍，主应答与补答段口径冲突时 agent 无所适从。
    触发词镜像 _build_caliber_answer_parts 的识别面（时间词族/去重/
    标识候选字段/_asks_identifier_choice）。
    """
    if re.search(r"时间|当天|窗口|自然日|昨天|日期|分区", text or ""):
        return True
    if "去重" in (text or ""):
        return True
    if any(
        re.search(rf"\b{re.escape(f)}\b", text, re.IGNORECASE) for f in _IDENTIFIER_FIELD_CANDIDATES
    ):
        return True
    return _asks_identifier_choice(text or "")


def _question_part_signature(part: str, primary_action: str) -> str | None:
    """部件级动作签名：semantic / table / output / covered / caliber / gap / None。

    判定序（防误触发的三层收敛）：
    1. 非问句形态（描述性段落/背景铺垫/已确认回述）→ None，不应答；
    2. 主 action 族部件 → covered：整问程序化应答（含 _with_caliber 口径
       追加）已覆盖该部件，跳过防重复应答与重复副作用（表判定副作用：
       拒绝台账/扩池标记只随主应答写一次）；
    3. 其余按 语义 > 表选择 > 输出列 > 口径原语 识别。语义优先：含义/
       维度类子问的选项里可能内嵌表名（"方案A：按标识拆分，来源 X 表"），
       按表部件程序化应答会答非所问。
    口径原语子问（标识/时间/去重）标为 caliber，部件级判定交给调用方：
    golden 特征可解析时由主应答出口的 _with_caliber / AMBIGUITY 口径追加
    覆盖（跳过防 LLM 把同一口径再答一遍）；golden 解析不出（如无时间
    字段）时主应答无此追加，部件收进缺口清单由 LLM 兜底。
    其余问句形态部件（签名正则全不命中）默认收进缺口清单（gap）：
    复合问的子问只答主问曾是高频逃逸形态（子问既不程序化应答、也不进
    LLM 补答），默认入缺口补答把该形态关掉；噪音代价是问句形态的回述
    段可能被补答一遍，由 _PART_ASK_FORM_RE 问句形态门控兜住。
    """
    text = part or ""
    if not text.strip() or not _PART_ASK_FORM_RE.search(text):
        return None
    table_sig = bool(_extract_agent_tables(text)) and bool(
        _TABLE_PROPOSAL_RE.search(text) or _TABLE_SELECTION_ASK_RE.search(text)
    )
    output_sig = _part_is_output_ask(text)
    if primary_action == "TABLE_CONFIRM" and table_sig:
        return "covered"
    if primary_action == "OUTPUT_SCHEMA_PREVIEW" and output_sig:
        return "covered"
    if _part_has_semantic_ask(text):
        return "semantic"
    if table_sig:
        return "table"
    if output_sig:
        return "output"
    if _is_caliber_subquestion(text):
        return "caliber"
    return "gap"


def _is_answered_table_selection(sec: str, primary_action: str) -> bool:
    """选表问是否已被主应答覆盖（防重答）。

    主 action 为表判定（TABLE_CONFIRM）时，程序化主应答对整问的全部
    候选表做过取舍；节内候选表之间的选表问（"使用 X 还是 Y"类措辞，
    未命中 table_sig 而落 gap 的家族）由此覆盖，无需再交补答模型——
    补答 LLM 与主应答各答一次会在两段答复间引入冲突结论。其余主
    action 下选表问未被主应答覆盖，保持 gap 补答。
    """
    if primary_action != "TABLE_CONFIRM":
        return False
    tables = _extract_agent_tables(sec)
    if len(tables) < 2:
        return False
    m = re.search(r"还是|或者", sec)
    if (
        m
        and any(t in sec[: m.start()] for t in tables)
        and any(t in sec[m.end() :] for t in tables)
    ):
        return True
    return bool(re.search(r"选哪|选一个|定一个|你定|挑一", sec))


def _compose_multipart_answer(
    primary_answer: str,
    primary_action: str,
    hil_question: str,
    golden_sql: str,
    original_query: str,
    messages: list | None,
    workspace_root: Path | None,
    runtime: Any,
) -> tuple[str, bool]:
    """多部件应答合成：主 action 程序化应答之外，识别并补答其余子问部件。

    背景：复合提问（一次同时问源表选择 + 字段后缀业务含义 + 输出列数）
    原先整问按主 action 单应答——程序化应答部分覆盖（非 None）即整问
    返回，LLM 兜底（仅在程序化 None 时触发）被阻断，其余子问永久无
    答复，agent 只能按自己的倾向猜。

    合成策略（能程序化的程序化，其余子问一次 LLM 补答）：
    - 节头结构（≥2 个 markdown 节）→ 节级部件：表选择/输出列部件先跑
      各自程序化应答器（表 diff / 列数对比），程序化 None 的部件连同
      语义部件收进缺口清单；
    - 无节头 → 子句兜底（保守：不做表部件应答——表选择 ask 常跨子句
      散布，子句级表检测会误判；含表子句跳过）；
    - 节路径未识别问句默认收缺口清单：问句形态但签名正则全不命中的
      子问不再静默跳过（"只答主问"残留形态），由缺口补答 LLM 兜住。
      子句路径不设此默认——裸决策/收敛类子句（"你定一个吧"）常是主问
      的接续而非独立子问，默认补答会重复应答；
    - 口径原语子问（标识/时间/去重）golden 可解析时由主应答出口的
      _with_caliber / AMBIGUITY 口径追加覆盖，部件级跳过防重复应答；
      golden 解析不出（如无时间字段）时同样收进缺口清单，不再静默无答复；
    - 口径子问按子项（子句级）判覆盖：整节判定会在 golden 只能答其中
      一项（有标识字段、无时间字段）时把其余口径漏答，只把未答的子项
      交给补答模型；
    - 主 action 为表判定时，节内候选表之间的选表问已由主应答覆盖，
      不再交补答模型；
    - 缺口清单一次 LLM 调用补答（golden 作内部判定素材；防泄漏双防线
      _sanitize_llm_reply_leak + _vet_llm_confirmation 照常在补答段运行）。

    返回 (合成答复, 是否发生 LLM 补答)；无其余部件时原样返回主应答。
    """
    sections = _split_question_parts(hil_question)
    append_segments: list[str] = []
    gap_sections: list[str] = []
    if sections is not None:
        for sec in sections:
            sig = _question_part_signature(sec, primary_action)
            if sig in (None, "covered"):
                continue
            if sig == "table":
                sub = _answer_table_confirm_programmatic(
                    golden_sql, sec, original_query, messages, workspace_root
                )
                if sub:
                    append_segments.append(sub)
                else:
                    gap_sections.append(sec)
            elif sig == "output":
                sub = _answer_output_schema_programmatic(golden_sql, sec)
                if sub:
                    append_segments.append(sub)
                else:
                    gap_sections.append(sec)
            elif sig == "caliber":
                # 按口径子项（子句级）判断覆盖：主应答出口的 _with_caliber
                # 口径追加按 golden 可解析性逐子项作答，解析不出的子项
                # （如 golden 无时间字段时的窗口问）单独收缺口清单补答，
                # 不再整节静默跳过。
                for clause in _split_clauses(sec):
                    clause = clause.strip()
                    if not clause or not _PART_ASK_FORM_RE.search(clause):
                        continue
                    if not _build_caliber_answer_parts(golden_sql, clause):
                        gap_sections.append(clause)
            else:  # semantic / gap
                if _is_answered_table_selection(sec, primary_action):
                    continue
                gap_sections.append(sec)
    else:
        for clause in _split_clauses(hil_question or ""):
            clause = clause.strip()
            if not clause or not _PART_ASK_FORM_RE.search(clause):
                continue
            if _extract_agent_tables(clause):
                continue
            if _part_has_semantic_ask(clause):
                gap_sections.append(clause)
            elif _part_is_output_ask(clause):
                # OUTPUT 主应答（整问列数对比）已覆盖输出子句，防重复应答；
                # 其余主 action 下程序化列数对比失败（如子句无数词）收缺口。
                if primary_action == "OUTPUT_SCHEMA_PREVIEW":
                    continue
                sub = _answer_output_schema_programmatic(golden_sql, clause)
                if sub:
                    append_segments.append(sub)
                else:
                    gap_sections.append(clause)
            elif _is_caliber_subquestion(clause) and not _build_caliber_answer_parts(
                golden_sql, clause
            ):
                gap_sections.append(clause)

    llm_used = False
    if gap_sections:
        prompt = _GAP_TOPUP_PROMPT.format(
            gap_questions="\n\n".join(gap_sections)[:2000],
            original_query=(original_query or "")[:500],
            golden_sql=(golden_sql or "")[:4000],
        )
        gap_answer = _generate_answer_from_prompt(prompt, runtime)
        if gap_answer:
            gap_answer = _sanitize_llm_reply_leak(
                gap_answer, golden_sql, hil_question, primary_action
            )
            gap_answer = _vet_llm_confirmation(
                gap_answer, golden_sql, hil_question, primary_action, original_query
            )
            append_segments.append(gap_answer)
            llm_used = True
        else:
            logger.warning("[hitl_auto_resolver] 缺口部件 LLM 补答失败，仅交付主应答与程序化部件")

    if not append_segments:
        return primary_answer, False
    composed = primary_answer
    for seg in append_segments:
        composed = f"{composed}\n另外，{seg}"
    return composed, llm_used


def generate_answer(
    messages: list,
    original_query: str,
    matched_task: dict,
    hil_question: str,
    action: str,
    state: Any,
    runtime: Any,
    question_type: str = "OTHER",
) -> tuple[str, dict] | None:
    """程序化优先、LLM 兜底，按 action 生成差异化回复，由统一 HITL 框架提交。

    question_type 为 agent 声明的问题类型（request_human_feedback 的
    metadata={"question_type": ...}，"OTHER"=未声明走关键词链）：FINAL_REVIEW 声明等同口径最终检视标记，
    绕开文本标记漏配（措辞不带"口径最终检视"的检视问也能进检视 prompt）。
    """
    golden_sql, golden_sql_path = _load_golden_sql_for_reply(matched_task, state, runtime)

    # 程序化优先（严格 diff / 精确口径），命中则不走 LLM
    programmatic_answer: str | None = None
    is_caliber_review = question_type == "FINAL_REVIEW" or any(
        marker in (hil_question or "") for marker in _IR_CALIBER_REVIEW_MARKERS
    )
    # 列枚举死局提问（"期望的 5 列具体包含哪些列"）优先转向——
    # 客户不替 agent 列清单，引导其回到任务原文推导，不再按 action 给答非所问的回复。
    # IR 最终检视不走固定「确认」：必须对照 golden（LLM / 口径程序化）决定确认或补充。
    if (not is_caliber_review) and _is_column_enumeration_ask(hil_question):
        programmatic_answer = (
            "列的具体构成我不能替你枚举——请以任务需求原文为准，逐列推导输出的列数、列名与含义"
            "（每列标注原文出处）。若对聚合粒度、键值对字段格式或排序口径有疑问，"
            "整理成具体选项再来确认。"
        )
    elif action == "TABLE_CONFIRM":
        programmatic_answer = _answer_table_confirm_programmatic(
            golden_sql,
            hil_question,
            original_query,
            messages,
            workspace_root=_resolve_agent_workspace_root(state, runtime),
        )
    elif action == "OUTPUT_SCHEMA_PREVIEW":
        programmatic_answer = _answer_output_schema_programmatic(golden_sql, hil_question)
    elif action == "AMBIGUITY_CLARIFY" and not is_caliber_review:
        programmatic_answer = _answer_ambiguity_clarify_programmatic(golden_sql, hil_question)

    if programmatic_answer:
        # 多部件应答合成：主 action 程序化应答部分覆盖时，复合提问的其余
        # 子问部件（表选择/输出列/语义解读）不再被阻断——能程序化的程序化，
        # 语义缺口一次 LLM 补答（见 _compose_multipart_answer）。
        answer, gap_llm_used = _compose_multipart_answer(
            programmatic_answer,
            action,
            hil_question,
            golden_sql,
            original_query,
            messages,
            _resolve_agent_workspace_root(state, runtime),
            runtime,
        )
        if action in {"OUTPUT_SCHEMA_PREVIEW", "AMBIGUITY_CLARIFY"}:
            # 已拒表回流拦截——这两个 action 的程序化应答不碰源表判定，
            # 被拒表经列数/口径问题回流时无人点名（重提案循环实录）
            reflow_tail = _rejected_table_reflow_tail(
                hil_question, _resolve_agent_workspace_root(state, runtime)
            )
            if reflow_tail:
                answer = f"{answer}\n{reflow_tail}"
        # 保底层：表选择问被误路由到这里时，答复常无任何候选表判定——
        # 追加明确的自行选定指令，保证决策信号（见 _TABLE_DECISION_SIGNAL_DIRECTIVE）
        if _table_choice_ask_needs_decision_signal(hil_question, answer):
            answer = f"{answer}\n{_TABLE_DECISION_SIGNAL_DIRECTIVE}"
        logger.info(
            f"[hitl_auto_resolver] action={action} 程序化回答命中"
            f"{'（含缺口部件 LLM 补答）' if gap_llm_used else '（不走 LLM）'}: {answer[:120]!r}"
        )
        resolved_info = {
            "question": hil_question,
            "answer": answer,
            "task_name": matched_task.get("name"),
            "task_id": matched_task.get("task_id"),
            "golden_sql_path": golden_sql_path,
            "action": action,
            "reply_mode": "programmatic+gap_llm" if gap_llm_used else "programmatic",
        }
        return answer, resolved_info

    # 按 action 选择 prompt 和提取内容（LLM 兜底）；最终检视用专用 prompt 对照 golden。
    # 参考材料一律用业务化口径摘要，避免把 golden SQL 原文塞进 prompt 诱发照搬。
    if is_caliber_review:
        sql_snippet = _build_caliber_review_reference(golden_sql)
        prompt = _ACTION_PROMPTS["IR_CALIBER_REVIEW"].format(
            original_query=original_query[:500],
            sql_snippet=(sql_snippet or "(无可用参考口径)")[:2000],
            agent_hil_question=hil_question[:2800],
        )
    elif action == "TABLE_CONFIRM":
        golden_tables = _extract_golden_tables_from_sql(golden_sql)
        prompt = _ACTION_PROMPTS["TABLE_CONFIRM"].format(
            original_query=original_query[:500],
            golden_tables=golden_tables or "(无法从参考材料提取源表)",
            agent_hil_question=hil_question[:500],
        )
    elif action == "OUTPUT_SCHEMA_PREVIEW":
        schema_summary = _extract_golden_schema_summary(golden_sql)
        prompt = _ACTION_PROMPTS["OUTPUT_SCHEMA_PREVIEW"].format(
            original_query=original_query[:500],
            golden_schema_summary=schema_summary or "(无法从参考材料提取输出结构)",
            agent_hil_question=hil_question[:500],
        )
    elif action == "AMBIGUITY_CLARIFY":
        sql_snippet = _build_caliber_review_reference(golden_sql)
        prompt = _ACTION_PROMPTS["AMBIGUITY_CLARIFY"].format(
            original_query=original_query[:500],
            sql_snippet=sql_snippet or "(无可用参考口径)",
            agent_hil_question=hil_question[:500],
        )
    else:
        # 兜底：仍可带参考 SQL，但 prompt 已要求禁止原文照搬；出口再做自然语言化。
        prompt = _HITL_AUTO_RESOLVER_PROMPT.format(
            original_query=original_query,
            golden_sql=_build_caliber_review_reference(golden_sql) or "(无可用参考口径)",
            agent_hil_question=hil_question,
        )

    # 调用 LLM 生成回复
    answer = _generate_answer_from_prompt(prompt, runtime)
    if not answer:
        logger.warning(f"[hitl_auto_resolver] LLM 生成回复失败（action={action}），转兜底回复")
        return None

    # 假确认防线：LLM 顺着 agent 确认了与 golden 实质冲突的选项时改写
    answer = _vet_llm_confirmation(answer, golden_sql, hil_question, action, original_query)
    if is_caliber_review:
        answer = _vet_caliber_review_confirmation(answer, golden_sql, hil_question)
    # 防泄漏 + 未提及英文字段/SQL 原文 → 自然语言化（放在 vet 之后，避免纠正句再泄漏）
    answer = _finalize_hitl_reply(answer, golden_sql, hil_question, action)
    # 保底层：LLM 兜底答复同样要过表选择决策信号检查（vet/自然语言化可能把
    # 表判定抹掉）；命中即追加自行选定指令
    if _table_choice_ask_needs_decision_signal(hil_question, answer):
        answer = f"{answer}\n{_TABLE_DECISION_SIGNAL_DIRECTIVE}"

    # 答复由统一 HITL 框架提交
    logger.info(f"[hitl_auto_resolver] action={action} 回复已注入: {answer[:100]!r}")

    # 业务执行由原有 handler 决定

    # 构建 resolved_info
    resolved_info = {
        "question": hil_question,
        "answer": answer,
        "task_name": matched_task.get("name"),
        "task_id": matched_task.get("task_id"),
        "golden_sql_path": golden_sql_path,
        "action": action,
        "reply_mode": "llm",
    }

    return answer, resolved_info


def _match_golden_sql_by_path(query: str, index_path: str) -> tuple[str | None, dict | None]:
    """通过 JSON 文件匹配 golden SQL（直接读取 golden_sql_path）。

    流程：
    1. 读取 JSON 索引文件（包含 query 和 golden_sql_path 字段）
    2. 根据 query 匹配获取对应的 task
    3. 直接读取 task.golden_sql_path 指定的文件

    匹配策略：综合考虑包含匹配和关键词匹配

    返回：(golden_sql, matched_task)
    """
    index_file = _resolve_index_file(index_path)
    if index_file is None:
        return None, None

    tasks = _load_tasks_from_index(index_file)
    if tasks is None:
        return None, None

    best_match, best_score = _find_best_task_match(query, tasks)
    if not best_match or best_score == 0:
        logger.warning(f"[hitl_auto_resolver] 未找到匹配的 task，query={query[:80]!r}")
        return None, None

    logger.debug(
        f"[hitl_auto_resolver] 匹配到 task: name={best_match.get('name')}, score={best_score}"
    )
    return _read_golden_sql(best_match, index_file)


def _resolve_index_file(index_path: str) -> Path | None:
    """解析并验证 JSON 索引文件路径。"""
    index_file = Path(index_path)
    logger.debug(
        f"[hitl_auto_resolver] 检查 JSON 文件: {index_file} (绝对路径: {index_file.resolve()})"
    )
    if index_file.is_file():
        return index_file

    logger.warning(
        f"[hitl_auto_resolver] JSON 文件不存在: {index_file}，尝试相对于 cwd: {Path.cwd()}"
    )
    alt_path = Path.cwd() / index_path
    if alt_path.is_file():
        logger.debug(f"[hitl_auto_resolver] 使用相对路径文件: {alt_path}")
        return alt_path

    logger.warning(f"[hitl_auto_resolver] 相对路径文件也不存在: {alt_path}")
    return None


def _load_tasks_from_index(index_file: Path) -> list[dict] | None:
    """从 JSON 索引文件加载 tasks。"""
    try:
        import json as _json

        with open(index_file, encoding="utf-8") as f:
            tasks = _json.load(f)
    except Exception as e:
        logger.warning(f"[hitl_auto_resolver] 读取 JSON 文件失败: {e}")
        return None

    if not isinstance(tasks, list):
        logger.warning(
            f"[hitl_auto_resolver] JSON 格式错误，期望 list，实际 {type(tasks).__name__}"
        )
        return None

    logger.debug(f"[hitl_auto_resolver] JSON 文件加载成功，共 {len(tasks)} 个 task")
    return tasks


def _calculate_match_score(query_lower: str, task_query: str) -> float:
    """计算 query 与 task_query 的匹配得分。"""
    if task_query == query_lower:
        return 100000  # 精确匹配

    if query_lower in task_query:
        # query 完全包含在 task_query 中
        score = 80 + len(query_lower) / len(task_query) * 10
        logger.debug(
            f"[hitl_auto_resolver] query-in-task 子串匹配, query_len={len(query_lower)}, task_len={len(task_query)}"
        )
        return score

    if task_query in query_lower:
        # task_query 完全包含在 query 中
        score = 70 + len(task_query) / len(query_lower) * 10
        logger.debug(
            f"[hitl_auto_resolver] task-in-query 子串匹配, query_len={len(query_lower)}, task_len={len(task_query)}"
        )
        return score

    # 关键词片段匹配
    query_segments = re.findall(r"[\u4e00-\u9fff]{4,}|[a-z0-9]{4,}", query_lower)
    score = 0
    for seg in query_segments:
        if seg in task_query:
            score += 10
        else:
            for j in range(len(seg) - 3):
                if seg[j : j + 4] in task_query:
                    score += 5  # 部分匹配给较低分数
                    break
    return score


def _find_best_task_match(query: str, tasks: list[dict]) -> tuple[dict | None, float]:
    """在 tasks 中查找与 query 最佳匹配的任务。返回 (best_match, best_score)。"""
    import time

    start_time = time.time()
    query_lower = query.lower()
    logger.debug(
        f"[hitl_auto_resolver] 原始 query (repr): {repr(query)}, (lower repr): {repr(query_lower)}"
    )

    best_match: dict | None = None
    best_score = 0

    for i, task in enumerate(tasks):
        if not isinstance(task, dict):
            continue

        task_query = str(task.get("query", "")).lower()
        task_name = task.get("name", "N/A")
        golden_sql_path = task.get("golden_sql_path")

        if i < 3:
            logger.debug(
                f"[hitl_auto_resolver] task[{i}] ({task_name}) query (lower repr): {repr(task_query[:80])}"
            )

        if not task_query or not golden_sql_path:
            continue

        score = _calculate_match_score(query_lower, task_query)

        if score > 0:
            logger.debug(f"[hitl_auto_resolver] task[{i}] ({task_name}) 得分: score={score}")

        if score > best_score:
            best_score = score
            best_match = task

        if score == 100000:  # 精确匹配：找到后直接结束
            logger.debug(
                f"[hitl_auto_resolver] task[{i}] 精确匹配: name={task.get('name')}, 立即结束匹配"
            )
            break

        if time.time() - start_time > 5:  # 超时保护
            logger.warning(f"[hitl_auto_resolver] 匹配超时，已处理 {i + 1}/{len(tasks)} 个 task")
            break

    logger.debug(
        f"[hitl_auto_resolver] 匹配完成，耗时: {time.time() - start_time:.2f}s，最佳分数: {best_score}"
    )
    return best_match, best_score


def _read_golden_sql(task: dict, index_file: Path) -> tuple[str, dict]:
    """读取 task 中 golden_sql_path 指定的 SQL 文件内容。"""
    golden_sql_path = task.get("golden_sql_path", "")
    logger.debug(f"[hitl_auto_resolver] 获取到 golden_sql_path: {golden_sql_path}")

    if not golden_sql_path:
        logger.warning("[hitl_auto_resolver] golden_sql_path 为空")
        return None, None  # type: ignore[return-value]

    sql_file = Path(golden_sql_path)
    logger.debug(
        f"[hitl_auto_resolver] 解析 golden_sql_path: {sql_file}, 是否绝对路径: {sql_file.is_absolute()}"
    )

    if not sql_file.is_absolute():
        sql_file = index_file.parent / sql_file  # 相对于 JSON 文件所在目录
        logger.debug(f"[hitl_auto_resolver] 转换为绝对路径: {sql_file}")

    if not sql_file.is_file():
        logger.warning(f"[hitl_auto_resolver] golden SQL 文件不存在: {sql_file}")
        return None, None  # type: ignore[return-value]

    try:
        golden_sql = sql_file.read_text(encoding="utf-8").strip()
        logger.debug(f"[hitl_auto_resolver] 成功读取 golden SQL，长度: {len(golden_sql)} 字符")
        return golden_sql, task
    except Exception as e:
        logger.warning(f"[hitl_auto_resolver] 读取 golden SQL 失败: {e}")
        return None, None  # type: ignore[return-value]


def _find_common_substrings(s1: str, s2: str, min_len: int = 4) -> list[str]:
    """找出两个字符串中共同的有意义子串（用于中文匹配）。"""
    common = []
    # 简单滑动窗口匹配
    for length in range(min_len, min(len(s1), len(s2)) + 1):
        for i in range(len(s1) - length + 1):
            substr = s1[i : i + length]
            if substr in s2 and substr not in common:
                common.append(substr)
    return common[:5]  # 最多返回5个


def _generate_answer_from_prompt(prompt: str, runtime: Any) -> str | None:
    """直接用预构建的 prompt 调用 LLM 生成回复。"""
    if runtime is None:
        logger.warning("[hitl_auto_resolver] runtime 为 None，无法生成回复")
        return None

    llm_getter = getattr(runtime, "get_model", None)
    if not callable(llm_getter):
        logger.warning("[hitl_auto_resolver] runtime.get_model 不可调用")
        return None

    try:
        llm = llm_getter("primary")
    except Exception as e:
        logger.warning(f"[hitl_auto_resolver] 获取 primary LLM 失败: {e}")
        return None

    try:
        response = llm.invoke([SystemMessage(content=prompt), HumanMessage(content="请回答。")])
        content = getattr(response, "content", None)
        if content:
            return str(content).strip()
        return None
    except Exception as e:
        logger.warning(f"[hitl_auto_resolver] LLM 调用失败: {e}")
        return None
