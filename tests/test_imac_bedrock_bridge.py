import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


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

    def test_workload_uses_its_credential_process_instead_of_the_administrator_profile(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            config.write_text("[profile jammy-bedrock-runtime]\ncredential_process = /approved/helper\n")
            service = bridge.Bridge("/aws", str(config), None)
            data = self.payload("설비 ACK 왜 없었나요?", {"1": "선행 감축"})
            completed = {"output": {"message": {"content": [{"toolUse": {
                "name": "select_fact", "input": {"fact_id": "1"},
            }}]}}}
            with patch.object(bridge.subprocess, "run") as run:
                run.return_value.stdout = json.dumps(completed)
                self.assertEqual(service(data)["model"], bridge.MODEL)
                env = run.call_args.kwargs["env"]
                self.assertEqual(env["AWS_PROFILE"], "jammy-bedrock-runtime")
                self.assertEqual(env["AWS_SHARED_CREDENTIALS_FILE"], os.devnull)
                self.assertEqual(env["AWS_EC2_METADATA_DISABLED"], "true")

    def test_workload_rejects_a_missing_process_or_a_second_credential_source(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            for text in ("[profile jammy-admin]\ncredential_process = /other/helper\n",
                         "[profile jammy-bedrock-runtime]\nregion = ap-northeast-2\n",
                         "[profile jammy-bedrock-runtime]\ncredential_process = /helper\n"
                         "source_profile = jammy-admin\n"):
                config.write_text(text)
                with self.assertRaises(ValueError):
                    bridge.Bridge("/aws", str(config), None)

    def test_temporary_mode_still_stops_at_its_deadline(self):
        service = bridge.Bridge("/aws", "/config", 1)
        with patch.object(bridge.subprocess, "run") as run, self.assertRaisesRegex(RuntimeError, "expired"):
            service(self.payload("설비 ACK 왜 없었나요?", {"1": "선행 감축"}))
        run.assert_not_called()
        self.assertEqual(service.environment["AWS_PROFILE"], "jammy-admin")


if __name__ == "__main__":
    unittest.main()
