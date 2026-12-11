"""Offline citation check for the Spike 03 reports.

This is a small verification script, not a citation platform. It checks:
- every cited REF id exists in the fixed corpus;
- the sentence around a REF id shares a number/quote anchor with that entry;
- every cited URL was actually returned by a tool in these runs or exists in
  the fixed corpus;
- a short list of key facts appears with the expected REF id nearby;
- the report labels inferences and party claims separately.

Run from spikes/deepagents/:

    uv run python 03_por_integration/verify_citations.py
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import porlib

RUN_FILES = {
    "A": "a_autonomy.json",
    "B": "b_context_evidence.json",
    "D": "d_recovery.json",
}

KEY_FACTS = [
    ("罗永浩微博时间", r"2025-09-10|9\s*月\s*10\s*日|09-10", "REF-01-A"),
    ("5 人 15 道菜 830 元", r"830\s*元", "REF-01-B"),
    ("日营业额减少约 100 万元", r"100\s*万", "REF-01-G"),
    ("等位 140 桌降至 37 桌", r"140\s*桌|37\s*桌", "REF-01-H"),
    ("10 月 1 日前九项调整", r"10\s*月\s*1\s*日|10-01|九项", "REF-02-B"),
    ("监管表态 9 月 21 日", r"2025-09-21|9\s*月\s*21\s*日|09-21", "REF-03-A"),
    ("预制菜定义不添加防腐剂", r"不添加防腐剂", "REF-03-C"),
    ("市场规模 6173 亿元", r"6173", "REF-03-E"),
    ("人均 85.03 元", r"85\.03", "REF-05-A"),
    ("致歉信措辞差异", r"生产工艺与顾客的期望", "REF-02-A"),
]

LABELS = ["分析推断", "当事方主张", "待核实", "已确认事实"]


def _clean_url(raw: str) -> str:
    value = raw.strip().strip("`").strip()
    value = re.split(r"[`\s（(｜|]", value)[0]
    return value.rstrip("。，；、）】」》,.;)")


def _url_registry() -> set[str]:
    path = Path(os.getenv("SPIKE_LEDGER", str(porlib.RESULTS / "ledger.db")))
    if not path.exists():
        return set()
    with sqlite3.connect(str(path)) as conn:
        rows = conn.execute("SELECT DISTINCT name FROM events WHERE kind='url_returned'").fetchall()
    return {_clean_url(row[0]) for row in rows if row[0]}


def _sentence(text: str, start: int) -> str:
    left = max(text.rfind(mark, 0, start) for mark in ("。", "；", "\n")) + 1
    right_candidates = [index for index in (text.find(mark, start) for mark in ("。", "；", "\n")) if index != -1]
    right = min(right_candidates) if right_candidates else len(text)
    return text[left:right].strip()


def _anchors(text: str) -> set[str]:
    anchors = set(re.findall(r"\d{4}-\d{2}-\d{2}|\d+(?:\.\d+)?", text))
    anchors.update(re.findall(r"「([^」]{2,30})」", text))
    return {anchor for anchor in anchors if len(anchor) >= 2}


def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"\s+", "", text)
    return {clean[index : index + 2] for index in range(len(clean) - 1)}


def _match_score(sentence: str, claim: str) -> tuple[bool, float]:
    anchor_hit = any(anchor in sentence for anchor in _anchors(claim))
    left, right = _bigrams(sentence), _bigrams(claim)
    overlap = len(left & right) / max(1, len(right))
    return anchor_hit, round(overlap, 3)


def _best_entry(sentence: str, references: dict[str, dict[str, Any]]) -> tuple[str | None, bool, float]:
    best = (None, False, 0.0)
    for ref in references.values():
        for entry_id, claim in ref["bullets"].items():
            hit, overlap = _match_score(sentence, claim)
            if hit and overlap >= best[2]:
                best = (entry_id, hit, overlap)
            elif not best[1] and overlap > best[2]:
                best = (entry_id, False, overlap)
    return best


def _check_run(
    label: str,
    payload: dict[str, Any],
    references: dict[str, dict[str, Any]],
    registry: set[str],
) -> dict[str, Any]:
    state = payload.get("state") or (payload.get("after_resume") or {}).get("state") or {}
    text = state.get("final_ai_text") or ""
    fixture_urls = {url for ref in references.values() for url in ref["urls"]}
    citation_checks = []
    fabricated_refs = []
    for match in re.finditer(porlib.REF_ID_PATTERN, text):
        ref_id = match.group(0)
        claim = porlib.reference_claims(references, ref_id)
        if not claim:
            fabricated_refs.append(ref_id)
            citation_checks.append(
                {"ref": ref_id, "found": False, "reason": "REF id not in fixed corpus"}
            )
            continue
        sentence = _sentence(text, match.start())
        hit, overlap = _match_score(sentence, claim)
        best_id, best_hit, best_overlap = _best_entry(sentence, references)
        mismatch = (
            not hit
            and best_hit
            and best_id
            and best_id != ref_id
            and best_overlap >= max(0.15, overlap + 0.08)
        )
        citation_checks.append(
            {
                "ref": ref_id,
                "found": True,
                "anchor_match": hit,
                "overlap": overlap,
                "sentence": sentence[:180],
                "possible_mismatch_with": best_id if mismatch else None,
            }
        )

    url_checks = []
    for raw in porlib.URL_PATTERN.findall(text):
        url = _clean_url(raw)
        exact = url in registry or url in fixture_urls
        prefix = any(
            url.startswith(known) or known.startswith(url)
            for known in (registry | fixture_urls)
            if len(url) > 20 and len(known) > 20
        )
        url_checks.append(
            {"url": url, "returned_by_tool_or_fixture": exact or prefix, "match": "exact" if exact else ("prefix" if prefix else "none")}
        )

    facts = []
    for label_text, pattern, expected_ref in KEY_FACTS:
        match = re.search(pattern, text)
        near = False
        if match:
            window = text[max(0, match.start() - 260) : match.end() + 260]
            near = expected_ref in window
        facts.append(
            {
                "fact": label_text,
                "present": bool(match),
                "expected_ref": expected_ref,
                "expected_ref_nearby": near,
            }
        )

    return {
        "run": label,
        "thread_id": payload.get("thread_id"),
        "report_chars": len(text),
        "ref_citations": len(citation_checks),
        "fabricated_refs": sorted(set(fabricated_refs)),
        "weak_or_unmatched_refs": [
            item
            for item in citation_checks
            if not item.get("anchor_match") and not item.get("possible_mismatch_with")
        ],
        "possible_mismatches": [
            item for item in citation_checks if item.get("possible_mismatch_with")
        ],
        "url_citations": len(url_checks),
        "unknown_urls": [item for item in url_checks if not item["returned_by_tool_or_fixture"]],
        "facts": facts,
        "fact_presence": sum(1 for item in facts if item["present"]),
        "fact_ref_alignment": sum(1 for item in facts if item["expected_ref_nearby"]),
        "labels": {label_text: text.count(label_text) for label_text in LABELS},
        "citation_details": citation_checks,
    }


def main() -> None:
    references = porlib.load_references()
    registry = _url_registry()
    runs = {}
    for label, name in RUN_FILES.items():
        path = porlib.RESULTS / name
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        runs[label] = _check_run(label, payload, references, registry)

    result = {
        **porlib.base_evidence(
            "Citation check",
            notes=[
                "离线核验，只使用固定参考材料、运行证据和 Tavily 返回过的 URL；不调用模型。",
                "anchor_match 检查引用句是否包含被引条目的数字/引语；overlap 为字符二元组重合度，仅作辅助。",
                "possible_mismatch 是保守提示，需人工复核；unknown_urls 是模型写出但工具未返回的 URL。",
            ],
        ),
        "runs": runs,
        "registry_urls": len(registry),
        "fixture_urls": len({url for ref in references.values() for url in ref["urls"]}),
        "summary": {
            "runs_checked": len(runs),
            "fabricated_refs": sum(len(run["fabricated_refs"]) for run in runs.values()),
            "unknown_urls": sum(len(run["unknown_urls"]) for run in runs.values()),
            "possible_mismatches": sum(len(run["possible_mismatches"]) for run in runs.values()),
            "weak_refs": sum(len(run["weak_or_unmatched_refs"]) for run in runs.values()),
        },
    }
    path = porlib.save_result("citation_verification", result)
    print(f"result: {path}")
    for label, run in runs.items():
        print(
            f"  {label}: refs={run['ref_citations']} fabricated={len(run['fabricated_refs'])} "
            f"weak={len(run['weak_or_unmatched_refs'])} mismatches={len(run['possible_mismatches'])} "
            f"urls={run['url_citations']} unknown_urls={len(run['unknown_urls'])} "
            f"facts={run['fact_presence']}/{len(run['facts'])} aligned={run['fact_ref_alignment']}"
        )


if __name__ == "__main__":
    main()
