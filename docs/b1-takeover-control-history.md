# B 인수 제어 이력 관측

B 인수 중 발생하는 제어 이벤트는 `control-jammy-b/b1-history-takeover`에서 B1에 적재된다. Airflow의 `b1_takeover_control_history`는 매시 03분부터 4분 간격으로 실행한다. B1 데이터베이스 커밋 뒤 ACK한다.

| 경보 | 조건 | 확인할 위치 |
| --- | --- | --- |
| `AirflowTakeoverControlHistoryFailed` | 최근 5분에 대상 DAG 실패, 1분 지속 | B1 Airflow의 해당 DAG Run과 실패 Task 로그 |
| `JetStreamTakeoverControlHistoryWaiting` | 대기 또는 미ACK가 있고 ACK floor가 5분 이상 전진하지 않음 | js-b1의 대상 durable, Airflow 실행 시각과 DB 저장 |
| `AirflowDagRunFailed`, `JetStreamConsumerStalled` | 그 외 기존 DAG와 consumer의 기존 조건 | 기존 경보 확인 절차 |

## 배포 예시

1. 저장소의 `./verify.sh`로 규칙, 경보 테스트, 라우팅을 확인한다.
2. Grafana Explore에서 아래 PromQL을 실행해 B1의 대상 시계열이 수집되는지 확인한다. DAG 실패 카운터는 첫 실패 이후에 생길 수 있다.

   ```promql
   jetstream_consumer_num_pending{site="jammy-b",stream_name="control-jammy-b",consumer_name="b1-history-takeover"}
   ```

3. 팀 관측 배포 절차로 `alerts/airflow.yml`과 `alerts/jetstream.yml`을 함께 반영한다. Alertmanager의 기존 경보 채널 라우팅을 사용한다.
4. 규칙 목록과 대상 시계열을 확인한다. 미ACK는 지속 시간과 함께 보고, DB 결과를 확인한 뒤 적재 실패를 진단한다. 문제 발생 시 두 규칙 파일을 이전 커밋으로 함께 돌린다.
