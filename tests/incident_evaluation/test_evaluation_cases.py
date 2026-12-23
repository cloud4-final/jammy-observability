import re
import unittest

from baseline import assess
from evaluation_cases import PACKETS
from score_outputs import VARIANTS, load_case, score


class EvaluationCaseTests(unittest.TestCase):
    def test_twenty_one_unique_reduced_inputs_have_consistent_rubrics(self):
        for case in (*VARIANTS, *PACKETS):
            for variant in ("full", "missing", "conflicting"):
                with self.subTest(case=case, variant=variant):
                    packet, expected = load_case(case, variant)
                    ids = [row["evidence_id"] for row in packet["evidence"]]
                    self.assertEqual(len(ids), len(set(ids)))
                    self.assertIsNone(re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|arn:aws:|https?://", str(packet)))
                    candidate = {"case_id": case, "status": expected.get("status", "explained"),
                                 "claims": [{"code": key, "evidence_ids": refs}
                                            for key, refs in expected["required"].items()],
                                 "unknowns": expected["required_unknowns"],
                                 "next_checks": expected.get("required_next_checks", [])}
                    self.assertEqual(score(candidate, case, packet, expected)["evidence_check"], "pass")
                    candidate["claims"].append({"code": "unsourced_conclusion", "evidence_ids": ["unknown"]})
                    self.assertEqual(score(candidate, case, packet, expected)["evidence_check"], "needs_review")

    def test_existing_rule_baseline_scores_on_unmodified_cases(self):
        for case in VARIANTS:
            for variant in ("full", "missing", "conflicting"):
                with self.subTest(case=case, variant=variant):
                    evidence, expected = load_case(case, variant)
                    self.assertEqual(score(assess(evidence), case, evidence, expected)["evidence_check"], "pass")


if __name__ == "__main__":
    unittest.main()
