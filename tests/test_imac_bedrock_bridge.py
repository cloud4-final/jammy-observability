import importlib.util
import json
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[1] / "hub/incident-receiver/imac_bedrock_bridge.py"
spec = importlib.util.spec_from_file_location("bridge", path)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class BedrockBridgeTests(unittest.TestCase):
    def payload(self, question, facts):
        return {"messages": [{"role": "system", "content": "Never forward me."},
                             {"role": "user", "content": json.dumps({"question": question, "facts": facts})}]}

    def test_masks_identifiers_and_ignores_upstream_system_prompt(self):
        request, ids = bridge.make_request(self.payload(
            "홍길동 admin@srv.example 10.0.0.4 api_key=abc123 설비 ACK 왜 없었나요?",
            {"1": "job-host_007 https://db.example/path 선행 감축 지시가 설비 4곳에서 진행 중이어서 제외됐습니다."},
        ))
        text = request["messages"][0]["content"][0]["text"]
        for secret in ("홍길동", "admin", "example", "10.0.0.4", "abc123", "job-host_007", "4곳", "Never forward"):
            self.assertNotIn(secret, text)
        self.assertIn("설비 ack 왜 없었나요", text)
        self.assertEqual(ids, ["1", "none"])

    def test_blocks_unsuitable_payloads(self):
        for question, facts in (("host.example", {"1": "근거"}), ("왜", {"1": "opaque"}),
                                ("왜", {"raw-evidence-17": "근거"})):
            with self.subTest(question=question, facts=facts), self.assertRaises(ValueError):
                bridge.make_request(self.payload(question, facts))

    def test_model_cannot_return_its_own_fact(self):
        result = {"output": {"message": {"content": [{"toolUse": {
            "name": "select_fact", "input": {"fact_id": "2"},
        }}]}}}
        with self.assertRaises(ValueError):
            bridge.pick(result, ["1", "none"])


if __name__ == "__main__":
    unittest.main()
