# 장애 설명 평가

W3, B2, 근거 부족, A2 중단, processor 분산, archiver 미ACK, 저장 주기를 세 가지씩 검사한다. 답변은 관측 근거 ID를 인용하고 누락하거나 충돌한 근거가 있으면 보류한다. 후보 모델 호출과 운영 제어는 필요 없다.

후보에게 줄 입력은 다음 명령으로 확인한다.

```sh
python tests/incident_evaluation/score_outputs.py b2 --variant conflicting --print-input
pytest -q tests/incident_evaluation
```

## 공개 가중치 모델 비교

로컬 추론 서버의 OpenAI 호환 채팅 경로에 같은 21개 관측 입력을 전달한다. 모델은 미리 작성된 답변 중 하나를 고른다. 결과에는 근거가 충분한 6건의 정답과 보류해야 하는 15건의 정답을 구분할 수 있도록 입력 유형, 기대 코드, 선택 코드, 응답 시간이 남는다. 이 시험의 채점은 여러 주장과 근거 ID를 평가하는 기존 Bedrock 채점과 구분한다.

```sh
python tests/incident_evaluation/compare_local_models.py \
  --port 18141 --model qwen35-4b --output qwen35-4b-results.jsonl
```

평가 서버는 로컬 주소에만 바인딩한다. 본문은 정제된 시험 관측 자료를 사용한다. 모델 설정이나 추론 서버의 공개 주소를 포털에 등록하는 작업은 이 시험에 포함되지 않는다.

## Grafana MCP 경보 재생

공식 `mcp-grafana` v2.10.0 바이너리와 합성 HTTP 자료로 Site B 경보 수신, 로그 집계, 지표 대조, 근거 선택을 확인한다. 운영 Grafana나 Alertmanager 설정은 필요하지 않다. 임시 수신기와 자료 서버는 루프백에서만 실행된다.

```sh
python3 tests/incident_evaluation/replay_grafana_investigation.py \
  --mcp-grafana /absolute/path/to/mcp-grafana
```

기본 실행은 근거 선택기를 고정 응답으로 시험한다. 승인된 루프백 모델에서 합성 근거 선택을 확인하려면 `--model-port`와 `--model-name`을 함께 지정한다. 대기 지표가 맞을 때만 선택기를 호출한다. Grafana가 조회를 거부하거나 두 자료의 수치가 다르면 모델 호출은 0건이며, 모든 경우에서 경보 기록과 원인 판정 보류가 유지된다.
