"""Офлайн-сравнение сохранённых прогнозов на одной размеченной выборке."""
import argparse
import json
from collections import Counter
from pathlib import Path

from src.template_policy import MIN_CONFIDENCE, fallback_reason

FIXED = {"technical": "technical", "educational": "lecture", "management": "od", "status": "daily"}
SYSTEM = {"standard", "summary", "technical", "od", "daily", "retro", "lecture"}


def compare(dataset: dict, threshold: float) -> dict:
    cases = dataset["cases"]
    if not cases or len({c["id"] for c in cases}) != len(cases) or not 0 <= threshold <= 1:
        raise ValueError("Нужны уникальные примеры и порог от 0 до 1")
    report = dict(preset=dataset["preset"], threshold=threshold, count=len(cases))
    for index, method in enumerate(("legacy", "fixed", "llm")):
        errors: Counter[str] = Counter()
        lost = {}
        fallbacks = calls = 0
        for case in cases:
            candidates = SYSTEM.union(case.get("custom", []))
            if case["expected"] not in candidates or case["legacy"] not in candidates:
                raise ValueError(f"Недоступный шаблон в примере {case['id']}")
            key = case.get("recommended")
            valid = not fallback_reason(
                case.get("confidence"), available=isinstance(key, str) and key in candidates,
                is_technical=key == "technical", technical_subject=case.get("technical_subject"),
                technical_result=case.get("technical_result"),
                is_od=key == "od", od_confirmed=case.get("od_confirmed"),
                reason_valid=case.get("reason_valid", True) is True, threshold=threshold,
            )
            predictions = (case["legacy"], FIXED.get(case["meeting_type"], "standard"),
                           case["recommended"] if valid else "standard")
            chosen = predictions[index]
            if chosen != case["expected"]:
                errors[chosen] += 1
            if sections := case.get("lost_sections", {}).get(method):
                lost[case["id"]] = sections
            calls += case["calls"][index]
            fallbacks += int((method == "llm" and not valid) or
                             (method == "legacy" and case.get("legacy_fallback", False)))
        report[method] = dict(accuracy=1 - sum(errors.values()) / len(cases),
                              false_assignments=errors, false_od=errors["od"],
                              fallback_rate=fallbacks / len(cases), calls=calls, lost_sections=lost)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--threshold", type=float, default=MIN_CONFIDENCE)
    args = parser.parse_args()
    print(json.dumps(compare(json.loads(args.dataset.read_text(encoding="utf-8")), args.threshold),
                     indent=2, ensure_ascii=False, sort_keys=True))
