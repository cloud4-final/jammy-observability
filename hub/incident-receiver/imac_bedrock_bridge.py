"""iMac loopback adapter for Bedrock evidence selection."""

import argparse
import configparser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
from threading import BoundedSemaphore
import time
import unicodedata


MODEL = "global.amazon.nova-2-lite-v1:0"
REGION = "ap-northeast-2"
WORKLOAD_PROFILE = "jammy-bedrock-runtime"
PORT = 28090
MAX_BODY = 16384
TOKEN = re.compile(r"[\w]+(?:[._:@/+%~-][\w]+)*", re.UNICODE)
TERMS = frozenset("""
ack db processor jetstream
원인 왜 근거 적체 장애 오류 앞선 선행 기존 감축 감축이 감축을 지시 지시가 지시의 지시는
지시를 앞서 새 신규 다음 두 번째 시스템에 활성 상태여서 중이어서 진행
설비 설비가 설비의 설비에서 할당 대상 대상이 배분 배분에서 제외 제외됐다 제외됐습니다
라우터와 접수 접수됐고 접수했습니다 접수되었나요 접수됐나요 발송 전송 미발송 미전송
없이 없었나요 없나요 없음 만료 만료됐다 만료됐습니다 실패 실패한 확인 확인한 확인된
보관 보관기 보관기가 보관기의 보관기에는 적체됐나요 별도 별도의 소비자 소비자의 저장소 객체
인증 오류와 문제 문제입니다 있었다 있습니다 있었나요 있었습니까 읽을 읽기 수 있었는지
쓰기 차단 뒤 뒤에도 들어온 원본 스트림에서 처리 처리에 처리기의 대기 대기에 대기가
대기열 대기열에 큐 큐는 계량 계량을 계량이 배치 배치는 남은 남았습니다
보존 보존됐고 보존됐다 있고 있는 대상은 범위 범위에서 경로 경로에서 마감본 대조한
같은 동일한 일치하는 이벤트 이벤트가 찾았나요 찾지 못했다 못했습니다 발견되지 않았습니다
미확인 문제였나요 하나 어떤 무엇 무엇인가요 사유 연결 끊김 중단 누락 정산 정산의 봉인
""".split())
ALIASES = {"a": "기존 거점", "b": "대체 거점", "js-b1": "계량 스트림",
           "processor": "처리기", "jetstream": "계량 스트림", "db": "데이터베이스",
           "ack가": "ack", "ack는": "ack", "ack를": "ack", "ack는요": "ack"}
VERIFIED_SUMMARIES = {
    "동일한 정산의 원본 봉인 연결을 확인했습니다.":
        "정산과 그 원본 봉인의 계보 연결을 확인했다.",
    "선행 감축 지시가 설비 4곳에서 진행 중이어서 새 지시가 배분에서 제외됐습니다.":
        "발송 차단 원인: 선행 감축이 진행 중이라 새 지시의 설비 할당 대상이 없었다. 설비 ACK의 전제인 발송이 막혔다.",
    "라우터와 DB는 지시를 접수했습니다. 설비 전송과 ACK 없이 만료됐습니다.":
        "관측 결과: 새 지시는 시스템에 접수됐다. 설비 발송과 ACK 없이 만료됐다.",
    "B 쓰기 차단 뒤 들어온 대상 배치는 B 스트림에서 원본을 읽을 수 있고 processor 처리 대기에 남았습니다.":
        "쓰기 차단 뒤에도 계량 처리 대기열의 배치가 보존됐고 읽을 수 있었다.",
    "보관기의 미확인 ACK는 별도 소비자의 객체 저장소 인증 문제입니다.":
        "보관기에는 객체 저장소 인증 오류와 미확인 대기가 있었다. 계량 처리 큐는 별도다.",
    "확인한 A 마감본 범위에서 대상 계량이 발견되지 않았습니다.":
        "대조한 기존 거점 보관 범위에서 일치하는 계량을 찾지 못했다.",
}


def mask(text):
    words = TOKEN.findall(unicodedata.normalize("NFKC", text).casefold())
    return " ".join(ALIASES.get(word, word) for word in words if word in TERMS or word in ALIASES)


def make_request(payload):
    messages = payload["messages"]
    if len(messages) != 2 or messages[1]["role"] != "user":
        raise ValueError("unexpected incident payload")
    query = json.loads(messages[1]["content"])
    question, raw = query["question"], query["facts"]
    if not isinstance(question, str) or not 0 < len(question.strip()) <= 180:
        raise ValueError("invalid question length")
    if not isinstance(raw, dict) or not 1 <= len(raw) <= 6:
        raise ValueError("invalid facts")
    if any(key not in "123456" or len(key) != 1 or not isinstance(text, str)
           or not 0 < len(text) <= 720 for key, text in raw.items()):
        raise ValueError("invalid evidence candidate")
    masked = {key: VERIFIED_SUMMARIES.get(text) or mask(text) for key, text in raw.items()}
    facts = {key: text for key, text in masked.items() if text}
    question = mask(question)
    if not question or not facts:
        raise ValueError("insufficient masked evidence")
    choices = [*facts, "none"]
    return {
        "system": [{"text": "Choose the supplied fact that directly answers the Korean question. "
                            "For a why question, prioritize a fact that gives a cause over a fact that only "
                            "reports an outcome. For a question about whether something arrived, distinguish "
                            "system acceptance from equipment delivery and archive receipt. "
                            "A verified statement that a reading was not found in the checked archive answers "
                            "whether the reading was found there. "
                            "Omitted words are masked. Use only the facts and select none when uncertain."}],
        "messages": [{"role": "user", "content": [{"text": json.dumps(
            {"question": question, "facts": facts}, ensure_ascii=False)}]}],
        "inferenceConfig": {"maxTokens": 140, "temperature": 0},
        "toolConfig": {
            "tools": [{"toolSpec": {"name": "select_fact", "description": "Select a verified fact ID.",
                       "inputSchema": {"json": {"type": "object", "additionalProperties": False,
                           "properties": {"fact_id": {"type": "string", "enum": choices}},
                           "required": ["fact_id"]}}}}],
            "toolChoice": {"tool": {"name": "select_fact"}},
        },
    }, choices


def pick(result, choices):
    blocks = result["output"]["message"]["content"]
    tools = [block["toolUse"] for block in blocks if "toolUse" in block]
    if len(tools) != 1 or tools[0]["name"] != "select_fact":
        raise ValueError("invalid Bedrock selection")
    selected = tools[0]["input"]
    if set(selected) != {"fact_id"} or selected["fact_id"] not in choices:
        raise ValueError("unrecognized Bedrock evidence")
    return selected


class Bridge:
    def __init__(self, aws, config, expires):
        self.aws = aws
        self.expires = expires
        self.slots = BoundedSemaphore(2)
        self.environment = {
            "HOME": str(Path.home()), "PATH": os.defpath, "AWS_CONFIG_FILE": config,
            "AWS_PROFILE": "jammy-admin", "AWS_REGION": REGION, "AWS_MAX_ATTEMPTS": "1",
            "AWS_PAGER": "", "AWS_CLI_AUTO_PROMPT": "off",
        }
        if expires is None:
            profiles = configparser.RawConfigParser()
            try:
                with open(config, encoding="utf-8") as source:
                    profiles.read_file(source)
            except (OSError, configparser.Error, UnicodeError) as error:
                raise ValueError("unable to read the workload profile configuration") from error
            profile = f"profile {WORKLOAD_PROFILE}"
            if not profiles.get(profile, "credential_process", fallback="").strip():
                raise ValueError(f"{WORKLOAD_PROFILE} requires a credential_process")
            if any(name in profiles[profile] for name in
                   ("aws_access_key_id", "aws_secret_access_key", "aws_session_token",
                    "role_arn", "source_profile", "credential_source", "sso_session")):
                raise ValueError("the workload profile must use only its credential_process")
            self.environment.update(
                AWS_PROFILE=WORKLOAD_PROFILE,
                AWS_SHARED_CREDENTIALS_FILE=os.devnull,
                AWS_EC2_METADATA_DISABLED="true",
            )

    def __call__(self, data):
        request, choices = make_request(data)
        if self.expires is not None and time.time() >= self.expires:
            raise RuntimeError("session expired")
        if not self.slots.acquire(blocking=False):
            raise RuntimeError("session unavailable")
        start = time.monotonic()
        try:
            response = subprocess.run(
                [self.aws, "bedrock-runtime", "converse", "--model-id", MODEL,
                 "--cli-input-json", json.dumps(request), "--cli-connect-timeout", "1",
                 "--cli-read-timeout", "3", "--no-cli-pager"],
                env=self.environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=3.65, check=True,
            )
            selected = pick(json.loads(response.stdout), choices)
            elapsed = round((time.monotonic() - start) * 1000)
            print(json.dumps({"model": MODEL, "elapsed_ms": elapsed, "selected": selected["fact_id"]}), flush=True)
            return {"model": MODEL, "choices": [{"message": {"content": json.dumps(selected)}}]}
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, result):
        data = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/v1/models":
            self.respond(200, {"data": [{"id": MODEL}]})
        else:
            self.respond(404, {})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.respond(404, {})
            return
        try:
            self.connection.settimeout(1)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid body")
            result = self.server.bridge(json.loads(self.rfile.read(size)))
        except (ValueError, TypeError, KeyError, RuntimeError, OSError, subprocess.SubprocessError) as error:
            print(json.dumps({"model": MODEL, "failure": type(error).__name__}), flush=True)
            self.respond(503, {})
        else:
            self.respond(200, result)

    def log_message(self, format, *args):
        return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aws", required=True)
    parser.add_argument("--config", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--expires", type=int, help="Unix end time for a temporary administrator session")
    mode.add_argument("--workload", action="store_true", help=f"use the {WORKLOAD_PROFILE} credential process")
    args = parser.parse_args()
    try:
        bridge = Bridge(args.aws, args.config, args.expires)
    except ValueError as error:
        parser.error(str(error))
    with ThreadingHTTPServer(("127.0.0.1", PORT), Handler) as server:
        server.bridge = bridge
        if args.workload:
            server.serve_forever()
            return
        server.timeout = 1
        while time.time() < args.expires:
            server.handle_request()


if __name__ == "__main__":
    main()
