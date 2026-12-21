# 운영자 장애 설명 수신기

관측 허브의 별도 프로세스로 `127.0.0.1:18087`에서 실행한다. `jammy-b/raw-b/processor` 경보의 증상을 조사하고 SQLite에 사건과 변경 이력을 남긴다. 처음 띄울 때는 기존 Alertmanager 경로와 Slack 발송 설정을 유지한다.

## 허브에 올리는 순서

1. 기존 관측 허브와 같은 UID·GID로 `${OBS_ROOT}/data/incident-receiver`와 `${OBS_ROOT}/data/incident-evidence`를 만든다. 첫 디렉터리는 사건 원장 전용이며 탐색 권한을 허브 담당자와 수신기 계정에 제한한다.
2. `hub`에서 `docker compose -p jammy-incident -f incident-receiver.compose.yaml up -d --build`로 수신기만 올린다.
3. 허브 안에서 `curl --fail http://127.0.0.1:18087/public/status`로 응답을 확인한다. 담당자가 인증된 SSH 포워딩으로 `/incidents/<사건 ID>` 화면에 들어간다. 인증 없는 공용 주소로는 내부 화면이나 `/alerts`를 공개하지 않는다.
4. 시험 채널 웹훅을 허브의 `${OBS_ROOT}/secrets/incident_trial_webhook`에 서비스 UID만 읽을 수 있게 배치한다. `docker compose -p jammy-incident -f incident-receiver.compose.yaml -f incident-receiver.trial.compose.yaml up -d`로 시험 발송을 켠다.
5. Alertmanager의 `route.routes`에서 Watchdog 바로 다음, 일반 area 규칙 앞에 아래 라우트를 추가한다. `continue: true`를 유지하고, `amtool check-config`와 `amtool config routes test`로 대상 경보가 시험 webhook과 기존 수신자에 모두 가고 기타 경보는 기존 수신자에만 가는 것을 확인한 뒤 다시 읽힌다.
6. 같은 알림을 두 번 보내 운영자 화면과 Slack의 사건 ID가 일치하고 두 번째 발송이 0건인지 확인한다. 같은 사건에서 검증된 추적이 처음 확보되면 새 설명 한 건이 나간다. 원인 판정에는 별도의 확인된 근거를 사용한다.

시험 라우트

```yaml
- matchers:
    - alertname = JetStreamConsumerStalled
    - site = jammy-b
    - stream_name = raw-b
    - consumer_name = processor
  receiver: jammy-incident-trial
  continue: true
  group_by: [alertname, site, stream_name, consumer_name]
```

시험 수신자

```yaml
- name: jammy-incident-trial
  webhook_configs:
    - url: http://127.0.0.1:18087/alerts
      send_resolved: false
```

종료 시 추가한 Alertmanager 경로를 먼저 걷고 `docker compose -p jammy-incident -f incident-receiver.compose.yaml down`을 실행한다. 호스트의 사건 DB는 기록 보존 절차에 따라 유지한다.

## Tempo 연결 기준

경보 시작 전후 5분의 같은 거점·서비스 로그 중 스트림과 소비자가 모두 일치한 행만 사용한다. 최대 세 Trace ID를 Tempo에서 조회해 해당 시간대에 정확한 ID의 span이 있는 경우에만 Grafana 링크를 표시한다. 로그만 있거나, 조회가 실패하거나, 범위 밖이면 연결된 추적은 미확인이다. 검증된 근거는 사건과 함께 보존한다. 공개 상태에 사건 ID, 추적 링크, 원본 로그는 포함하지 않는다.

- [Tempo Trace API](https://grafana.com/docs/tempo/latest/api_docs/#query)
- [Grafana Explore 링크](https://grafana.com/docs/grafana/latest/visualizations/explore/get-started-with-explore/#generate-explore-urls-from-external-tools)
