"""Knowledge tools used by the ResearchAgent STORM pipeline."""

# pyright: reportMissingImports=false

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

try:
    from .lenses import LENS_LIBRARY, get_lens, get_lens
    from .memory import MemoryStore
    from .prompts import REFLECT_SYSTEM_PROMPT
except ImportError:  # Supports direct execution from the package directory.
    from lenses import LENS_LIBRARY, get_lens
    from memory import MemoryStore
    from prompts import REFLECT_SYSTEM_PROMPT


CHALLENGE_TIMEOUT_SECONDS = 45.0
SUB_RESEARCH_TIMEOUT_SECONDS = 60.0

LOGGER = logging.getLogger(__name__)

# ── Search backends ──
# DuckDuckGo needs no key and no quota, so it stays the default. A Tavily key
# in the environment switches the primary backend; DDG remains the fallback.
TAVILY_ENDPOINT = "https://api.tavily.com/search"
TAVILY_TIMEOUT_SECONDS = 20.0
DUCKDUCKGO_ENDPOINT = "https://html.duckduckgo.com/html/"
MAX_SEARCH_RESULTS = 10

# ── Finding schema (P5): every claim-carrying finding must be locatable ──
CONFIDENCE_KNOWN = "已知"
CONFIDENCE_INFERRED = "推断"
CONFIDENCE_GUESS = "猜测"
CONFIDENCE_LEVELS = (CONFIDENCE_KNOWN, CONFIDENCE_INFERRED, CONFIDENCE_GUESS)
MAX_SUB_RESULTS_PER_TASK = 10

# ── Claim-support audit (Top-1 follow-up): source-aware claim statuses ──
CLAIM_SUPPORT_SUPPORTED = "supported"
CLAIM_SUPPORT_WEAKLY_SUPPORTED = "weakly_supported"
CLAIM_SUPPORT_UNSUPPORTED = "unsupported"
CLAIM_SUPPORT_WRONG_SOURCE = "wrong_source"
CLAIM_SUPPORT_MISSING_SOURCE = "missing_source"
CLAIM_SUPPORT_STATUSES = (
    CLAIM_SUPPORT_SUPPORTED,
    CLAIM_SUPPORT_WEAKLY_SUPPORTED,
    CLAIM_SUPPORT_UNSUPPORTED,
    CLAIM_SUPPORT_WRONG_SOURCE,
    CLAIM_SUPPORT_MISSING_SOURCE,
)
BLOCKING_CLAIM_SUPPORT_STATUSES = {
    CLAIM_SUPPORT_UNSUPPORTED,
    CLAIM_SUPPORT_WRONG_SOURCE,
    CLAIM_SUPPORT_MISSING_SOURCE,
}
MAX_CLAIM_SUPPORT_SOURCE_CHECKS = 5
MAX_CLAIM_SUPPORT_SOURCE_CHARS = 1200


def validate_finding(finding: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Enforce the structured finding contract ``{claim, source_url, confidence, lens}``.

    Returns ``(normalized_finding, warnings)``. Missing ``source_url`` or an
    invalid ``confidence`` downgrades the finding to ``猜测`` (guess) with a
    warning — a claim without a locatable source must never present itself as
    verified. This makes grounding a ledger check, not a retrofit.
    """
    warnings: list[str] = []
    normalized = dict(finding)
    claim = str(finding.get("claim", "")).strip()
    source_url = str(finding.get("source_url", "")).strip()
    confidence = str(finding.get("confidence", "")).strip()
    lens = str(finding.get("lens", "")).strip()

    if not claim:
        warnings.append("finding is missing a claim")
    if not source_url:
        confidence = CONFIDENCE_GUESS
        warnings.append("finding is missing source_url — confidence downgraded to 猜测")
    if confidence not in CONFIDENCE_LEVELS:
        warnings.append(f"invalid confidence {confidence!r} — downgraded to 猜测")
        confidence = CONFIDENCE_GUESS

    normalized["claim"] = claim
    normalized["source_url"] = source_url
    normalized["confidence"] = confidence
    if lens:
        normalized["lens"] = lens
    return normalized, warnings


# ── P2: document-level audit rubric (5 items, externally checkable) ──
AUDIT_LLM_PROMPT = """你是文档级审计员。对以下研究产物执行两条 rubric 检查（每条给出 PASS 或 FAIL 与一句具体理由）。

## 矛盾地图
{contradiction_map}

## 综合合成
{synthesis}

检查1 (COUNTEREVIDENCE): 反例是否被考虑？综合里是否有具体的反证、反驳或替代解释，而不是只有单方面支持？

检查2 (BLIND_SPOTS): 盲点声明是否诚实？是否列出「搜过什么/没试什么」的具体缺口，而不是空话（如「需要更多研究」）？

输出格式（必须严格按行，不要输出其他内容）:
COUNTEREVIDENCE: PASS|FAIL|INCONCLUSIVE — 具体理由
BLIND_SPOTS: PASS|FAIL|INCONCLUSIVE — 具体理由"""


CLAIM_SUPPORT_AUDIT_PROMPT = """你是来源归因审计员。逐条判断声明是否被其指定来源支持。

状态定义（只能选择一个）:
- supported: 来源直接、具体地支持该声明。
- weakly_supported: 来源与声明相关且提供部分支持，但证据不完整、过于概括或需要推断。
- unsupported: 来源可访问且相关，但没有支持该声明或与其矛盾。
- wrong_source: 来源可访问，但与声明主题无关、明显挂错来源。

对每条声明只输出一行，不要输出其他内容:
CLAIM <id>: supported|weakly_supported|unsupported|wrong_source — 最多一句简短理由

## 待审计声明及来源摘录
{claims}"""


def _parse_audit_verdicts(text: str) -> dict[str, dict[str, Any]]:
    """Parse the audit LLM's structured verdict lines into rubric results."""
    verdicts: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        for key in ("COUNTEREVIDENCE", "BLIND_SPOTS"):
            stripped = line.strip()
            if not stripped.startswith(key + ":"):
                continue
            rest = stripped[len(key) + 1:].strip()
            head = rest.split("—")[0].split(" - ")[0].split(":")[0].strip().upper()
            passed = head == "PASS"
            verdicts[key.lower()] = {"passed": passed, "detail": rest}
    return verdicts


def _claim_support_entry(
    finding: dict[str, Any],
    index: int,
    status: str,
    detail: str,
) -> dict[str, str]:
    """Return one bounded, serializable claim-support record."""
    claim_id = str(finding.get("finding_id", "")).strip() or f"claim_{index + 1}"
    return {
        "claim_id": claim_id,
        "claim": str(finding.get("claim", "")).strip(),
        "source_url": str(finding.get("source_url", "")).strip(),
        "status": status,
        "detail": detail[:240],
    }


def _parse_claim_support_verdicts(text: str) -> dict[str, tuple[str, str]]:
    """Parse bounded source-support verdicts keyed by claim id."""
    verdicts: dict[str, tuple[str, str]] = {}
    pattern = re.compile(
        r"^CLAIM\s+([^:]+):\s*"
        r"(supported|weakly_supported|unsupported|wrong_source)"
        r"(?:\s*[—-]\s*(.*))?$",
        re.IGNORECASE,
    )
    for line in text.splitlines():
        match = pattern.match(line.strip())
        if match is None:
            continue
        claim_id = match.group(1).strip()
        status = match.group(2).lower()
        detail = (match.group(3) or "").strip()
        verdicts[claim_id] = (status, detail)
    return verdicts


async def _audit_claim_support(
    claim_findings: list[dict[str, Any]],
    llm_client: Any,
    source_fetcher: Any = None,
    on_status: Any = None,
) -> list[dict[str, str]]:
    """Classify claim-to-source support without retaining source prose.

    At most five source pages enter the content-review prompt. Claims beyond
    the bounded sample remain visibly ``weakly_supported`` rather than being
    silently treated as verified; source-less claims always fail immediately.
    A configured fetcher plus an unparsable/unavailable verifier fails closed.
    """
    records: list[dict[str, str] | None] = [None] * len(claim_findings)
    verifiable: list[tuple[int, dict[str, Any]]] = []

    for index, finding in enumerate(claim_findings):
        source_url = str(finding.get("source_url", "")).strip()
        if not source_url:
            records[index] = _claim_support_entry(
                finding,
                index,
                CLAIM_SUPPORT_MISSING_SOURCE,
                "No source_url was recorded for this claim.",
            )
        elif source_fetcher is None:
            records[index] = _claim_support_entry(
                finding,
                index,
                CLAIM_SUPPORT_WEAKLY_SUPPORTED,
                "Source URL is present but source content was not independently checked.",
            )
        elif len(verifiable) < MAX_CLAIM_SUPPORT_SOURCE_CHECKS:
            verifiable.append((index, finding))
        else:
            records[index] = _claim_support_entry(
                finding,
                index,
                CLAIM_SUPPORT_WEAKLY_SUPPORTED,
                "Source content was not independently checked because this audit is bounded to five claims.",
            )

    if not verifiable:
        return [record for record in records if record is not None]

    if on_status:
        on_status(f"Document audit: checking source support for {len(verifiable)} claim(s)…")

    fetched = await asyncio.gather(
        *(source_fetcher(str(finding.get("source_url", ""))) for _, finding in verifiable),
        return_exceptions=True,
    )
    prompt_entries: list[tuple[int, dict[str, Any], str]] = []
    for (index, finding), fetched_content in zip(verifiable, fetched):
        if isinstance(fetched_content, BaseException) or not str(fetched_content).strip():
            records[index] = _claim_support_entry(
                finding,
                index,
                CLAIM_SUPPORT_WRONG_SOURCE,
                "The declared source could not be retrieved as usable evidence.",
            )
            continue
        prompt_entries.append((index, finding, str(fetched_content)[:MAX_CLAIM_SUPPORT_SOURCE_CHARS]))

    if not prompt_entries:
        return [record for record in records if record is not None]

    prompt_claims = "\n\n".join(
        "\n".join((
            f"### CLAIM {str(finding.get('finding_id', '')).strip() or f'claim_{index + 1}'}",
            f"Claim: {str(finding.get('claim', '')).strip()}",
            f"Source URL: {str(finding.get('source_url', '')).strip()}",
            f"Source excerpt: {content}",
        ))
        for index, finding, content in prompt_entries
    )
    try:
        verdict_text = await _call_llm(
            llm_client,
            CLAIM_SUPPORT_AUDIT_PROMPT.format(claims=prompt_claims),
            0.1,
            role="content_review",
        )
        verdicts = _parse_claim_support_verdicts(verdict_text)
    except Exception:
        verdicts = {}

    for index, finding, _ in prompt_entries:
        claim_id = str(finding.get("finding_id", "")).strip() or f"claim_{index + 1}"
        verdict = verdicts.get(claim_id)
        if verdict is None:
            records[index] = _claim_support_entry(
                finding,
                index,
                CLAIM_SUPPORT_UNSUPPORTED,
                "The source-support verifier returned no valid verdict for this claim.",
            )
            continue
        status, detail = verdict
        records[index] = _claim_support_entry(finding, index, status, detail)

    return [record for record in records if record is not None]


async def audit_document(
    findings: list[dict[str, Any]],
    lenses_used: set[str],
    dynamic_lenses: list[dict[str, Any]],
    stage_artifacts: dict[str, str],
    llm_client: Any,
    on_status: Any = None,
    source_fetcher: Any = None,
) -> dict[str, Any]:
    """Run the six-item document audit (P2) over the research as a whole.

    Deterministic rubric items (source locatability, label correctness,
    coverage) are computed from the findings ledger — no model self-report.
    The two judgment items (counterevidence, honest blind spots) are checked
    against the synthesis/contradiction-map artifacts by the content-review
    role, never by the orchestrator that produced them. Claim-to-source support
    is checked independently when ``source_fetcher`` is configured.
    """
    claim_findings = [f for f in findings if isinstance(f, dict) and f.get("claim")]
    results: dict[str, dict[str, Any]] = {}

    # Rubric 1 — every key claim has a locatable source.
    missing_source = [f for f in claim_findings if not str(f.get("source_url", "")).strip()]
    results["source_locatable"] = {
        "passed": not missing_source,
        "detail": f"{len(claim_findings)} 条 claim findings，{len(missing_source)} 条缺 source_url",
    }

    # Rubric 4 — labels are correct: [已知] all have sources; sourceless are 猜测.
    known_without_source = [
        f for f in claim_findings
        if f.get("confidence") == CONFIDENCE_KNOWN and not str(f.get("source_url", "")).strip()
    ]
    sourceless_not_guess = [
        f for f in claim_findings
        if f.get("confidence") != CONFIDENCE_GUESS and not str(f.get("source_url", "")).strip()
    ]
    results["labels_correct"] = {
        "passed": not known_without_source and not sourceless_not_guess,
        "detail": (
            f"{len(known_without_source)} 条「已知」缺来源，"
            f"{len(sourceless_not_guess)} 条无来源未标猜测"
        ),
    }

    # Rubric 5 — coverage: every discovered lens produced output.
    lens_keys: set[str] = set()
    for lens in dynamic_lenses:
        key = str(lens.get("key") or lens.get("name") or "").strip()
        if key:
            lens_keys.add(key)
    lens_keys.update(str(x).strip() for x in lenses_used)
    lens_keys.discard("")
    covered = {str(f.get("lens", "")).strip() for f in claim_findings}
    uncovered = sorted(lens_keys - covered)
    results["coverage_complete"] = {
        "passed": not uncovered,
        "detail": f"{len(lens_keys)} 个 lens，{len(uncovered)} 个无产出: {', '.join(uncovered) or '无'}",
    }

    # Rubric 6 — source-aware claim support. The structured records are
    # returned separately so the gate, checkpoint, and final brief can expose
    # precise statuses without retaining retrieved source prose.
    claim_support = await _audit_claim_support(
        claim_findings,
        llm_client,
        source_fetcher=source_fetcher,
        on_status=on_status,
    )
    blocking_support = [
        record for record in claim_support
        if record["status"] in BLOCKING_CLAIM_SUPPORT_STATUSES
    ]
    results["claim_support"] = {
        "passed": not blocking_support,
        "detail": (
            f"{len(claim_support)} 条 claim 已分类，"
            f"{len(blocking_support)} 条来源支持失败"
        ),
    }

    # Rubrics 2 & 3 — LLM-judged against the synthesis artifact.
    synthesis = str(stage_artifacts.get("synthesis", ""))
    contradiction_map = str(stage_artifacts.get("contradiction_map", ""))
    prompt = AUDIT_LLM_PROMPT.format(
        contradiction_map=contradiction_map or "（无矛盾地图产物）",
        synthesis=synthesis or "（无合成产物）",
    )
    if on_status:
        on_status("Document audit: checking counterevidence & blind-spot honesty…")
    text = ""
    try:
        text = await _call_llm(llm_client, prompt, 0.2, role="content_review")
    except Exception as exc:  # audit must degrade to a failing item, never crash the gate
        results["counterevidence"] = {"passed": False, "detail": f"审计调用失败: {type(exc).__name__}"}
        results["honest_blind_spots"] = {"passed": False, "detail": f"审计调用失败: {type(exc).__name__}"}
    else:
        verdicts = _parse_audit_verdicts(text)
        results["counterevidence"] = verdicts.get(
            "counterevidence",
            {"passed": False, "detail": "审计输出无法解析"},
        )
        results["honest_blind_spots"] = verdicts.get(
            "blind_spots",
            {"passed": False, "detail": "审计输出无法解析"},
        )
        # Deterministic supplement: a synthesis without a Blind Spots section
        # can never be an honest blind-spot declaration, regardless of what
        # the LLM verdict says. Heading-aware: a prose mention of the words
        # does not count — the section itself must exist.
        has_blind_spots_heading = any(
            re.match(r"^\s*(#{1,6}|\*\*)\s*blind\s*spots", line, re.IGNORECASE)
            for line in str(synthesis).splitlines()
        )
        if not has_blind_spots_heading:
            results["honest_blind_spots"]["passed"] = False
            existing = results["honest_blind_spots"].get("detail", "")
            results["honest_blind_spots"]["detail"] = (existing + "；合成产物缺少 Blind Spots 节").strip("；")

    gaps = [f"{key}: {item.get('detail', '')}" for key, item in results.items() if not item.get("passed")][:5]
    return {
        "passed": not gaps,
        "gaps": gaps,
        "rubric": results,
        "claim_support": claim_support,
    }


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "explore",
            "description": "多层信息检索：搜索 web、查询记忆库、深度阅读指定 URL。用于收集研究问题所需的原始素材。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索查询词"},
                    "source": {
                        "type": "string",
                        "enum": ["web", "memory", "url"],
                        "description": "检索来源：web=搜索引擎, memory=本地记忆库, url=深度阅读指定网页",
                    },
                    "url": {"type": "string", "description": "当 source=url 时，指定要深度阅读的 URL"},
                    "max_results": {"type": "integer", "default": 5},
                },
                "required": ["query", "source"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reflect",
            "description": "切换思维透镜审视当前发现。应用指定透镜（怀疑论/历史类比/经济分析/第一性原理/反事实推理等）对已有发现进行深度分析。用于突破单一视角的局限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "lens": {
                        "type": "string",
                        "description": "思维透镜名称：skeptic, historian, economist, practitioner, academic, first_principles, counterfactual, systems_thinking, newcomer",
                    },
                    "focus": {"type": "string", "description": "应用透镜的具体焦点（哪条发现/哪个论点）"},
                    "findings_context": {"type": "string", "description": "当前已有的相关发现（摘要）"},
                },
                "required": ["lens", "focus"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "challenge",
            "description": "对抗性压力测试。对当前结论寻找逻辑漏洞、隐藏假设、缺失证据或替代解释。用于防止确认偏误和过早收敛。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "要挑战的具体结论或论点"},
                    "context": {"type": "string", "description": "得出该结论的背景和依据"},
                    "mode": {
                        "type": "string",
                        "enum": ["logic_flaw", "hidden_assumption", "missing_evidence", "alternative_explanation", "all"],
                        "description": "挑战模式",
                    },
                    "skeleton": {
                        "type": "boolean",
                        "description": "为 true 时，先把结论剥离为逻辑骨架（核心断言+前提+推理链），挑战者只看骨架不看原始措辞，切断措辞层锚定。隐含前提会显式标注为未验证。",
                    },
                    "grounding": {
                        "type": "boolean",
                        "description": "为 true 时，先对结论做一手来源检索接地，挑战者基于外部证据而非纯模型记忆判断；无法从来源验证的断言会被标注为模型判断。",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crystallize",
            "description": "将突破性洞察或有效研究路径固化为可复用思维模式，写入记忆库。只在发现值得长期保留的模式时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "insight": {"type": "string", "description": "要固化的洞察或思维模式"},
                    "category": {
                        "type": "string",
                        "enum": ["domain_knowledge", "thinking_pattern", "lens_combination", "pitfall"],
                        "description": "固化类型",
                    },
                    "trigger_condition": {"type": "string", "description": "什么情况下应该召回这个模式（用于 L1 索引）"},
                },
                "required": ["insight", "category"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sub_research",
            "description": "派发多个子代理并行研究不同视角。每个子代理独立搜索 web 并从一个透镜视角分析，所有结果并行执行后汇总返回。用于 Stage 1 多视角并行扫描——一次调用覆盖 2-3 个不同透镜，替代逐个串行 reflect。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "maxItems": 3,
                        "description": "要并行执行的子研究任务列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "lens": {"type": "string", "description": "应用的思维透镜名称（如 skeptic, economist, historian 等）"},
                                "question": {"type": "string", "description": "该子代理的研究子问题"},
                            },
                            "required": ["lens", "question"],
                        },
                    },
                },
                "required": ["tasks"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "document_audit",
            "description": "文档级审计：对研究整体执行六条 rubric（来源可定位/反例考虑/盲点诚实/标签正确/覆盖完整/claim-source 支持），并给每条 claim 返回 supported、weakly_supported、unsupported、wrong_source 或 missing_source。输出 pass/fail 与缺口清单（≤5 条）。在对抗闸门后、生成最终简报前调用；audit 未通过时传 downgrade_note 记录显式降级理由。",
            "parameters": {
                "type": "object",
                "properties": {
                    "downgrade_note": {
                        "type": "string",
                        "description": "audit 未通过时，显式降级记录：说明哪个 rubric 没过、影响哪条结论。传了即视为接受缺口出简报。",
                    },
                },
            },
        },
    },
]


async def do_explore(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    """Retrieve research material from the web, memory, or a specific URL."""
    query = str(args.get("query", "")).strip()
    source = args.get("source", "web")
    max_results = max(1, min(int(args.get("max_results", 5)), 10))

    if not query:
        return {"source": source, "query": query, "results": [], "error": "query is required"}

    try:
        if source == "web":
            return {"source": "web", "query": query, "results": await web_search(query, max_results)}

        if source == "memory":
            results = memory.search(query, layers=["L2_domain", "L3_thinking_sops", "L4_archive"])
            return {"source": "memory", "query": query, "results": results}

        if source == "url":
            url = str(args.get("url", "")).strip()
            if not url:
                return {"source": "url", "query": query, "error": "url is required when source is url"}
            content = await fetch_and_extract(url)
            return {"source": "url", "url": url, "content": content[:5000], "length": len(content)}
    except (httpx.HTTPError, ValueError, OSError, RuntimeError) as exc:
        return {"source": source, "query": query, "results": [], "error": str(exc)}

    return {"source": source, "query": query, "results": [], "error": f"unsupported source: {source}"}


async def do_reflect(args: dict[str, Any], llm_client: Any) -> dict[str, str]:
    """Apply a named STORM thinking lens to the supplied findings."""
    lens = str(args.get("lens", "")).strip()
    focus = str(args.get("focus", "")).strip()
    lens_config = get_lens(lens)
    if lens_config is None:
        return {"lens": lens, "lens_name": "", "analysis": f"Unknown lens: {lens}"}
    if not focus:
        return {"lens": lens, "lens_name": lens_config["name"], "analysis": "focus is required"}

    prompt = REFLECT_SYSTEM_PROMPT.format(
        lens_name=lens_config["name"],
        identity=lens_config["identity"],
        concerns=lens_config["concerns"],
        blind_spot=lens_config["blind_spot"],
        focus=focus,
        findings_context=args.get("findings_context", ""),
    )
    analysis = await _call_llm(llm_client, prompt, lens_config["temperature"], role="creative")
    return {"lens": lens, "lens_name": lens_config["name"], "analysis": analysis}


async def do_challenge(args: dict[str, Any], llm_client: Any, on_status: Any = None) -> dict[str, Any]:
    """Stress-test a conclusion for logical and evidentiary weaknesses.

    Two independent decorrelation mechanisms (see README Design Notes):

    - ``skeleton=True``: strip the claim to its logical skeleton (assertion +
      premises + inference chain) before challenging. The challenger never sees
      the original wording — cutting context-level anchoring. Implicit premises
      are surfaced and explicitly marked as unverified (they are exactly where
      shared blind spots hide, and must not be silently laundered).
    - ``grounding=True``: retrieve primary sources first and force the
      challenger to ground its verdict in them. Assertions not verifiable from
      sources are flagged as model judgment only — acknowledging the capability
      ceiling that no prompt-level restructuring can lift.
    """
    target = str(args.get("target", "")).strip()
    mode = args.get("mode", "all")
    context = str(args.get("context", ""))
    skeleton = bool(args.get("skeleton", False))
    grounding = bool(args.get("grounding", False))
    challenge_prompts = {
        "logic_flaw": "检查这个论点是否存在逻辑漏洞（循环论证、错误归因、非此即彼等）",
        "hidden_assumption": "找出这个论点依赖但未明说的隐藏假设",
        "missing_evidence": "指出需要但缺失的关键证据",
        "alternative_explanation": "提出能解释相同现象但结论不同的替代解释",
    }
    if not target:
        return {"target": target, "challenges": {}, "error": "target is required"}
    if mode not in (*challenge_prompts, "all"):
        return {"target": target, "challenges": {}, "error": f"unsupported mode: {mode}"}

    # ── Preparation phase (decorrelation, not verification) ──
    skeleton_text: str | None = None
    if skeleton:
        skeleton_text = await _extract_skeleton(target, context, llm_client, on_status)

    grounding_sources: str | None = None
    if grounding:
        grounding_sources = await _ground_via_search(target, llm_client, on_status)

    modes_to_run = challenge_prompts if mode == "all" else {mode: challenge_prompts[mode]}
    gathered = await asyncio.gather(*(
        _run_challenge_mode(
            current_mode,
            instruction,
            target,
            context,
            skeleton_text,
            grounding_sources,
            llm_client,
            on_status,
        )
        for current_mode, instruction in modes_to_run.items()
    ), return_exceptions=True)
    results: dict[str, dict[str, str]] = {}
    for item in gathered:
        if isinstance(item, BaseException):
            results["unknown"] = {"mode": "unknown", "verdict": "inconclusive", "detail": f"{type(item).__name__}: {item}"}
        else:
            mode_name, verdict = item
            results[mode_name] = verdict
    return {
        "target": target,
        "challenges": results,
        "skeletonized": skeleton,
        "grounded": grounding,
    }


SKELETON_EXTRACT_PROMPT = """你是一个论证结构分析器。将以下结论剥离为逻辑骨架，完全忽略措辞、修辞、语气、置信度信号和叙事框架。

## 原始结论
{target}

## 原始背景
{context}

只输出以下结构，不要评价对错，不要保留任何修辞性语言:

## 核心断言
（一句话，不含修辞）

## 明示前提
- 前提1
- 前提2

## 隐含前提
- 隐含前提1（⚠️ 未经验证）
- 隐含前提2（⚠️ 未经验证）
（必须把论证依赖但未明说的前提全部列出，哪怕看起来显然）

## 推理链
1. 步骤1
2. 步骤2（→ 结论）

## 证据支撑
- 断言 → 来源/证据（没有则写「无」）"""


async def _extract_skeleton(
    target: str,
    context: str,
    llm_client: Any,
    on_status: Any = None,
) -> str:
    """Strip a claim to its logical skeleton using a role separate from the challenger.

    The extraction is itself a model act, so it must (a) run in a different
    role than the challenger (procedural separation) and (b) explicitly surface
    implicit premises marked as unverified — never silently drop them.
    """
    if on_status:
        on_status("Challenge: extracting logical skeleton…")
    prompt = SKELETON_EXTRACT_PROMPT.format(target=target, context=context)
    try:
        return await asyncio.wait_for(
            _call_llm(llm_client, prompt, 0.2, role="creative"),
            timeout=CHALLENGE_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return f"（骨架提取超时，回退到原始文本）\n\nClaim: {target}\nContext: {context}"


async def _ground_via_search(
    target: str,
    llm_client: Any,
    on_status: Any = None,
) -> str:
    """Retrieve external sources for the claim, so the challenger grounds its
    verdict in them instead of shared model memory."""
    if on_status:
        on_status("Challenge: retrieving grounding sources…")
    try:
        result = await web_search(target[:120], max_results=5)
    except Exception as exc:
        return f"（检索失败: {exc}）"
    if not result:
        return "（未检索到相关来源）"
    return "\n".join(
        f"- [{r.get('title', '')}]({r.get('url', '')}): {r.get('snippet', '')[:200]}"
        for r in result
    )


async def _run_challenge_mode(
    current_mode: str,
    instruction: str,
    target: str,
    context: str,
    skeleton_text: str | None,
    grounding_sources: str | None,
    llm_client: Any,
    on_status: Any = None,
) -> tuple[str, dict[str, str]]:
    if on_status:
        label = {
            "logic_flaw": "Logic check",
            "hidden_assumption": "Hidden assumptions",
            "missing_evidence": "Missing evidence",
            "alternative_explanation": "Alternative explanations",
        }.get(current_mode, current_mode)
        on_status(f"Challenge: {label}…")

    if skeleton_text is not None:
        review_subject = f"""The claim below has been stripped to its logical skeleton. Original wording, rhetoric, tone, and confidence markers are removed — judge ONLY this structure.

## Skeleton
{skeleton_text}

Premises marked ⚠️ 未经验证 (unverified) must be treated as suspicious, not as given. In particular, list any implicit premise that is false, unfalsifiable, or unsupported — a valid chain built on an unverified premise still fails."""
    else:
        review_subject = f"""Claim: {target}
Context: {context}"""

    if grounding_sources is not None:
        grounding_directive = f"""Ground your judgment in the external sources below. For every assertion you evaluate, state which of the following applies: (a) supported by a retrieved source, (b) contradicted by one, or (c) not verifiable from them — assertions in case (c) are MODEL JUDGMENT ONLY and must be flagged as unconfirmed, never as verified.

## External sources (retrieved for grounding)
{grounding_sources}"""
    else:
        grounding_directive = ""

    prompt = f"""As a rigorous peer reviewer, {instruction}.

{review_subject}

{grounding_directive}

Be direct. If there are real issues, state them clearly. If the claim holds up, say so.

End your response with exactly one of these verdict lines:
VERDICT: ISSUES_FOUND
VERDICT: CLEAN"""
    try:
        result = await asyncio.wait_for(
            _call_llm(llm_client, prompt, 0.3, role="content_review"),
            timeout=CHALLENGE_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return current_mode, {
            "mode": current_mode,
            "verdict": "inconclusive",
            "detail": f"Challenge timed out after {CHALLENGE_TIMEOUT_SECONDS:g}s.",
        }

    text = str(result).strip()
    if "VERDICT: ISSUES_FOUND" in text:
        verdict = "issues_found"
    elif "VERDICT: CLEAN" in text:
        verdict = "clean"
    else:
        # Model didn't follow the verdict format — treat as inconclusive
        verdict = "inconclusive"

    return current_mode, {"mode": current_mode, "verdict": verdict, "detail": text}


async def do_crystallize(args: dict[str, Any], memory: MemoryStore) -> dict[str, str]:
    """Persist a reusable insight in the appropriate memory layer."""
    insight = str(args.get("insight", "")).strip()
    category = str(args.get("category", "")).strip()
    trigger = str(args.get("trigger_condition", ""))
    if not insight or category not in {"domain_knowledge", "thinking_pattern", "lens_combination", "pitfall"}:
        return {"crystallized": "", "stored_in": "", "trigger": trigger, "error": "valid insight and category are required"}

    if category in {"thinking_pattern", "lens_combination"}:
        memory.save_sop(insight, trigger)
        memory.update_index(category, insight, trigger)
    elif category == "domain_knowledge":
        memory.save_domain_knowledge(insight)
    else:
        memory.save_pitfall(insight)

    return {"crystallized": category, "stored_in": memory.get_path(category), "trigger": trigger}


SUB_RESEARCH_PROMPT = """你是一个独立的研究子代理，从「{lens_name}」的视角分析以下问题。

## 研究问题
{question}

## 视角身份
{identity}

## 关注点
{concerns}

## 视角盲点（容易忽略的）
{blind_spot}

## 预检索结果
{pre_fetched}

要求：基于以上预检索结果和你的视角身份，产出一条结构化 JSON（P1 压缩契约）:

```json
{{"results": [{{"claim": "一句话、可验证的判断", "source_url": "可定位的 URL", "confidence": "已知|推断|猜测", "lens": "{lens_name}"}}]}}
```

约束（强制）:
- 只回传上述 JSON 三元组列表；最多 {max_results} 条
- 原始搜索过程、失败查询、长篇引用一律不回传——主上下文只接收三元组
- claim 必须可独立验证；source_url 只填真实来源 URL，没有就留空字符串
- confidence: 多个独立来源确认=已知；有来源但未交叉验证=推断；无来源或纯推断=猜测
- 若无法从预检索结果形成任何有来源的判断，诚实回传空列表 []
- 不要输出 JSON 以外的任何解释文字

{output_directive}"""


def _output_directive(language: str | None) -> str:
    """Return the output-language instruction for sub-agents and final reports."""
    if language == "en":
        return "Respond in English. "
    return "使用中文。 "


def _extract_sub_results(raw: str, lens: str, lens_name: str) -> tuple[list[dict[str, Any]], str | None]:
    """Parse a sub-agent's JSON triple contract, returning (results, error).

    Accepts bare JSON or a fenced code block. Anything that is not the
    ``{"results": [...]}`` contract yields ``([], error)`` — the main context
    never receives raw sub-agent prose (P1 compression contract).
    """
    text = raw.strip()
    if text.startswith("```"):
        newline = text.find("\n")
        if newline != -1:
            text = text[newline:].strip()
        if text.endswith("```"):
            text = text[:-3].strip()

    payload: Any = None
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        # Fallback: extract inline JSON objects (e.g. model wrapped in prose).
        try:
            objects = []
            for match in re.findall(r"\{[^{}]*\}", text):
                try:
                    obj = json.loads(match)
                    if isinstance(obj, dict):
                        objects.append(obj)
                except json.JSONDecodeError:
                    continue
            if objects:
                payload = {"results": objects}
        except Exception:
            payload = None

    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        return [], "sub-agent 输出不是合法的 JSON 三元组契约"

    results: list[dict[str, Any]] = []
    raw_results = payload["results"]
    for item in raw_results[:MAX_SUB_RESULTS_PER_TASK]:
        if not isinstance(item, dict):
            continue
        triple = {
            "claim": str(item.get("claim", "")).strip(),
            "source_url": str(item.get("source_url", "")).strip(),
            "confidence": str(item.get("confidence", "")).strip(),
            "lens": str(item.get("lens", "")).strip() or lens,
        }
        if triple["claim"]:
            results.append(triple)
    if len(raw_results) > MAX_SUB_RESULTS_PER_TASK:
        results.append({
            "claim": f"（子代理回传 {len(raw_results)} 条，超过上限，截断保留前 {MAX_SUB_RESULTS_PER_TASK} 条）",
            "source_url": "",
            "confidence": CONFIDENCE_GUESS,
            "lens": lens,
        })
    return results[:MAX_SUB_RESULTS_PER_TASK], None


async def do_sub_research(
    tasks: list[dict[str, Any]],
    llm_client: Any,
    memory: MemoryStore,
    on_status: Any = None,
    report_language: str | None = None,
) -> dict[str, Any]:
    """Fan-out parallel sub-agents: pre-fetch web search per task, then concurrent LLM analysis.

    Each sub-agent gets:
    - Its own web search results (pre-fetched via the module-level ``do_explore``)
    - A narrow briefing with lens identity, concerns, and blind spot
    - A single-turn LLM call — no tool-calling loops (v1 simplicity)

    All sub-agents run concurrently via ``asyncio.gather`` inside a single
    tool invocation — matching the ``do_challenge`` fan-out pattern.

    P1 compression contract: the main context receives ONLY the distilled
    (claim, source_url, confidence) triples, never the sub-agents' raw output.
    """
    if not tasks:
        return {"task_results": [], "error": "tasks is required"}

    output_directive = _output_directive(report_language)

    # ── Phase 1: Pre-fetch web search for each task (fan-out) ──
    async def _pre_fetch(task: dict[str, Any]) -> dict[str, Any]:
        question = str(task.get("question", ""))
        lens = str(task.get("lens", ""))
        if on_status:
            on_status(f"[sub:{lens}] Searching web…")
        try:
            result = await do_explore({"query": question, "source": "web"}, memory)
        except Exception:
            result = {"results": []}
        return {"task": task, "search_result": result}

    pre_fetched = await asyncio.gather(
        *[_pre_fetch(t) for t in tasks],
        return_exceptions=True,
    )
    normalized_pre = [
        p if not isinstance(p, BaseException) else {"task": {}, "search_result": {"results": []}}
        for p in pre_fetched
    ]

    # ── Phase 2: Fan-out single-turn LLM analysis per lens ──
    async def _run_one(pf: dict[str, Any]) -> dict[str, Any]:
        task = pf["task"]
        lens = str(task.get("lens", ""))
        question = str(task.get("question", ""))
        search_result = pf["search_result"]

        results_list = search_result.get("results", [])
        if isinstance(results_list, list):
            snippets = "\n".join(
                f"- [{r.get('title', '')}]({r.get('url', '')}): {r.get('snippet', '')[:200]}"
                for r in results_list[:5]
            )
        else:
            snippets = str(results_list)[:2000]

        lens_config = get_lens(lens)
        if lens_config is None:
            return {"lens": lens, "error": f"Unknown lens: {lens}"}

        prompt = SUB_RESEARCH_PROMPT.format(
            lens_name=lens_config["name"],
            question=question,
            identity=lens_config["identity"],
            concerns=lens_config["concerns"],
            blind_spot=lens_config["blind_spot"],
            pre_fetched=snippets or "（无预检索结果）",
            max_results=MAX_SUB_RESULTS_PER_TASK,
            output_directive=output_directive,
        )

        if on_status:
            on_status(f"[sub:{lens}] Analyzing…")

        try:
            raw = await asyncio.wait_for(
                _call_llm(llm_client, prompt, lens_config["temperature"], role="creative"),
                timeout=SUB_RESEARCH_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            return {
                "lens": lens,
                "lens_name": lens_config["name"],
                "question": question,
                "results": [],
                "error": f"Sub-agent timed out after {SUB_RESEARCH_TIMEOUT_SECONDS:g}s",
            }
        except Exception as exc:
            return {
                "lens": lens,
                "lens_name": lens_config["name"],
                "question": question,
                "results": [],
                "error": f"{type(exc).__name__}: {exc}",
            }

        results, parse_error = _extract_sub_results(raw, lens, lens_config["name"])
        if parse_error is not None and "LLM error" not in raw:
            # Keep the raw prose out of the main context, but surface the
            # contract violation so the document audit can see it.
            return {
                "lens": lens,
                "lens_name": lens_config["name"],
                "question": question,
                "results": [],
                "error": parse_error,
            }
        if parse_error is not None:
            # LLM backend failure — nothing usable returned.
            return {
                "lens": lens,
                "lens_name": lens_config["name"],
                "question": question,
                "results": [],
                "error": raw,
            }
        return {
            "lens": lens,
            "lens_name": lens_config["name"],
            "question": question,
            "results": results,
        }

    task_results = await asyncio.gather(
        *[_run_one(pf) for pf in normalized_pre],
        return_exceptions=True,
    )

    # Normalize any exceptions that escaped the inner try/except
    normalized_results: list[dict[str, Any]] = []
    for i, r in enumerate(task_results):
        if isinstance(r, BaseException):
            lens = tasks[i].get("lens", "") if i < len(tasks) else ""
            normalized_results.append({"lens": lens, "error": f"{type(r).__name__}: {r}"})
        else:
            normalized_results.append(r)

    # Build aggregated text for the main LLM's context window: ONLY the
    # distilled (claim, source_url, confidence) triples — raw sub-agent
    # output, error details and search prose never enter the main context
    # (P1 compression contract).
    aggregated_parts: list[str] = []
    for r in normalized_results:
        lens = r.get("lens", "?")
        triples = r.get("results", [])
        if not triples:
            if "error" in r:
                aggregated_parts.append(f"### {lens}: （子代理未返回结构化结果）")
            continue
        lines = [
            f"- [{t.get('confidence', '猜测')}] {t.get('claim', '')} — {t.get('source_url', '')} (lens: {t.get('lens') or lens})"
            for t in triples
        ]
        aggregated_parts.append(f"### {r.get('lens_name') or lens}\n" + "\n".join(lines))

    return {
        "task_results": normalized_results,
        "aggregated": "\n\n".join(aggregated_parts),
    }


async def _validate_public_http_url(url: str) -> None:
    """Reject non-HTTP(S) and private-network fetch targets before a request."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("url must be an absolute HTTP(S) URL")
    hostname = parsed.hostname
    if hostname is None:
        raise ValueError("url must include a hostname")

    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise ValueError("url hostname could not be resolved") from exc

    for _, _, _, _, address in addresses:
        candidate = ipaddress.ip_address(address[0])
        if not candidate.is_global:
            raise ValueError("url must not resolve to a private or reserved address")


async def fetch_and_extract(url: str) -> str:
    """Fetch a public HTTP(S) page and return its readable text content."""

    headers = {"User-Agent": "ResearchAgent/1.0 (+https://example.invalid)"}
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=15.0, headers=headers) as client:
            current_url = url
            for redirect_count in range(6):
                await _validate_public_http_url(current_url)
                response = await client.get(current_url)
                if not response.is_redirect:
                    response.raise_for_status()
                    break
                location = response.headers.get("location")
                if not location:
                    raise RuntimeError("redirect response is missing a Location header")
                if redirect_count == 5:
                    raise RuntimeError("too many redirects")
                current_url = urljoin(current_url, location)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"could not fetch {url}: {exc}") from exc

    soup = BeautifulSoup(response.text, "html.parser")
    for element in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "aside"]):
        element.decompose()
    return " ".join(soup.stripped_strings)


def _search_limit(max_results: int) -> int:
    return max(1, min(max_results, MAX_SEARCH_RESULTS))


async def _tavily_search(
    query: str,
    limit: int,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, str]]:
    """Query Tavily and normalise its results to the shared search shape."""
    payload = {
        "query": query,
        "max_results": limit,
        "search_depth": "basic",
        "include_answer": False,
        "include_raw_content": False,
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(
        timeout=TAVILY_TIMEOUT_SECONDS, headers=headers, transport=transport
    ) as client:
        response = await client.post(TAVILY_ENDPOINT, json=payload)
        response.raise_for_status()
        data = response.json()

    raw_results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(raw_results, list):
        raise ValueError("Tavily response is missing a results list")

    results: list[dict[str, str]] = []
    for item in raw_results[:limit]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url", "")).strip()
        if not url:
            continue
        results.append(
            {
                "title": str(item.get("title", "")).strip(),
                "url": url,
                "snippet": str(item.get("content", "")).strip(),
            }
        )
    return results


async def _duckduckgo_search(
    query: str,
    limit: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, str]]:
    """Scrape DuckDuckGo's HTML endpoint, which needs no key or account."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ResearchAgent/1.0)"}
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=15.0, headers=headers, transport=transport
        ) as client:
            response = await client.get(DUCKDUCKGO_ENDPOINT, params={"q": query})
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise RuntimeError(f"DuckDuckGo search failed: {exc}") from exc

    soup = BeautifulSoup(response.text, "html.parser")
    results = []
    for item in soup.select(".result"):
        link = item.select_one("a.result__a")
        if link is None or not link.get("href"):
            continue
        snippet_node = item.select_one(".result__snippet")
        results.append(
            {
                "title": link.get_text(" ", strip=True),
                "url": urljoin("https://duckduckgo.com", link["href"]),
                "snippet": snippet_node.get_text(" ", strip=True) if snippet_node else "",
            }
        )
        if len(results) >= limit:
            break
    return results


async def web_search(
    query: str,
    max_results: int = 5,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, str]]:
    """Search the web, preferring Tavily when ``TAVILY_API_KEY`` is set.

    DuckDuckGo stays the default because it needs no key and no quota. Tavily
    is used only when a key is configured; if that request fails or comes back
    empty, the search falls back to DuckDuckGo instead of failing the pipeline.
    """
    if not query.strip():
        return []

    limit = _search_limit(max_results)
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if api_key:
        try:
            results = await _tavily_search(query, limit, api_key, transport=transport)
        except (httpx.HTTPError, ValueError) as exc:
            LOGGER.warning("Tavily search failed (%s); falling back to DuckDuckGo", exc)
        else:
            if results:
                return results
            LOGGER.warning(
                "Tavily returned no results for %r; falling back to DuckDuckGo", query[:80]
            )

    return await _duckduckgo_search(query, limit, transport=transport)


async def _call_llm(llm_client: Any, prompt: str, temperature: float, role: str = "creative") -> str:
    response = await llm_client.chat(
        messages=[{"role": "user", "content": prompt}],
        temperature=temperature,
        role=role,
    )
    if getattr(response, "error", None):
        return f"LLM error: {response.error}"
    return str(getattr(response, "content", response) if hasattr(response, "content") else response)
