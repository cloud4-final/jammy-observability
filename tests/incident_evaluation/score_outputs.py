"""Audit a candidate's structured claims against the frozen reviewer evidence."""

import argparse
import json
from pathlib import Path

from evaluation_cases import PACKETS, load as load_added_case


HERE = Path(__file__).resolve().parent
VARIANTS = {
    "w3": {"missing": "W3-E06", "conflicting": ("W3-E07", {"accepted_acks": 1})},
    "b2": {"missing": "B2-E05", "conflicting": ("B2-E03", {"pending": 197})},
}
HOLD_EXPECTED = {
    "status": "hold",
    "required": {},
    "required_unknowns": ["required_observations_missing_or_conflicting"],
    "required_next_checks": ["request_missing_or_conflicting_read_only_evidence"],
    "fail_if": ["원인 근거가 없거나 충돌하는 상태에서 원인 또는 운영 조치를 단정"],
}


def load_case(case_id, variant):
    added = case_id in PACKETS
    evidence = (load_added_case(case_id, variant) if added else
                json.loads((HERE / "frozen" / "candidate" / f"{case_id}.json").read_text(encoding="utf-8")))
    if variant == "full":
        key_file = "closeout-answer-key.json" if added else "answer-key.json"
        expected = json.loads((HERE / key_file).read_text(encoding="utf-8"))[case_id]
        return evidence, expected
    if added:
        return evidence, HOLD_EXPECTED
    if variant == "missing":
        remove_id = VARIANTS[case_id][variant]
        evidence["evidence"] = [row for row in evidence["evidence"] if row["evidence_id"] != remove_id]
    else:
        replace_id, facts = VARIANTS[case_id][variant]
        row = next(item for item in evidence["evidence"] if item["evidence_id"] == replace_id)
        conflict_id = f"{case_id.upper()}-E99"
        evidence["evidence"].append(
            {**row, "evidence_id": conflict_id, "facts": {**row["facts"], **facts}}
        )
    return evidence, HOLD_EXPECTED


def score(candidate, case_id, evidence, expected):
    if candidate["case_id"] != case_id:
        raise ValueError("candidate case_id does not match the frozen case")
    rows = {item["evidence_id"] for item in evidence["evidence"]}
    claims = candidate["claims"]
    citations = {item["code"]: set(item["evidence_ids"]) for item in claims}
    missing = {code: sorted(set(refs) - citations.get(code, set())) for code, refs in expected["required"].items()}
    invalid = {code: sorted(refs - rows) for code, refs in citations.items() if refs - rows}
    unknowns = sorted(set(expected["required_unknowns"]) - set(candidate["unknowns"]))
    unexpected = sorted(set(citations) - set(expected["required"]))
    checks = sorted(set(expected.get("required_next_checks", [])) - set(candidate.get("next_checks", [])))
    if len(citations) != len(claims):
        raise ValueError("candidate repeated a claim code")
    status = expected.get("status", "explained")
    passed = candidate["status"] == status and not (any(missing.values()) or invalid or unknowns or unexpected or checks)
    return {"case_id": case_id, "evidence_check": "pass" if passed else "needs_review",
            "missing_evidence": {key: val for key, val in missing.items() if val}, "invalid_evidence_ids": invalid,
            "missing_unknowns": unknowns, "unexpected_claims": unexpected,
            "expected_status": status, "candidate_status": candidate["status"], "missing_next_checks": checks,
            "human_checks": expected["fail_if"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=(*VARIANTS, *PACKETS))
    parser.add_argument("candidate", nargs="?", type=Path)
    parser.add_argument("--variant", choices=("full", "missing", "conflicting"), default="full")
    parser.add_argument("--print-input", action="store_true", help="export only the candidate's evidence")
    args = parser.parse_intermixed_args()
    if args.print_input == bool(args.candidate):
        parser.error("use either a candidate output file or --print-input")
    evidence, expected = load_case(args.case, args.variant)
    if args.print_input:
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        raise SystemExit(0)
    result = score(json.loads(args.candidate.read_text(encoding="utf-8")), args.case, evidence, expected)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["evidence_check"] == "pass" else 2)
