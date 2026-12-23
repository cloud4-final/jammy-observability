# 장애 설명 평가

W3, B2, 근거 부족, A2 중단, processor 분산, archiver 미ACK, 저장 주기를 세 가지씩 검사한다. 답변은 관측 근거 ID를 인용하고 누락하거나 충돌한 근거가 있으면 보류한다. 후보 모델 호출과 운영 제어는 필요 없다.

후보에게 줄 입력은 다음 명령으로 확인한다.

```sh
python tests/incident_evaluation/score_outputs.py b2 --variant conflicting --print-input
pytest -q tests/incident_evaluation
```
