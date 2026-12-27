# 운영자 장애 설명 수신기

관측 허브의 별도 프로세스로 `127.0.0.1:18087`에서 실행한다. `jammy-b/raw-b/processor` 경보의 증상을 조사하고 SQLite에 사건과 변경 이력을 남긴다. 처음 띄울 때는 기존 Alertmanager 경로와 Slack 발송 설정을 유지한다.

## 허브에 올리는 순서

1. 기존 관측 허브와 같은 UID·GID로 `${OBS_ROOT}/data/incident-receiver`와 `${OBS_ROOT}/data/incident-evidence`를 만든다. 첫 디렉터리는 사건 원장 전용이며 탐색 권한을 허브 담당자와 수신기 계정에 제한한다.
2. `hub`에서 `docker compose -p jammy-incident -f incident-receiver.compose.yaml up -d --build`로 수신기만 올린다.
3. 허브 안에서 `curl --fail http://127.0.0.1:18087/public/status`로 응답을 확인한다. 담당자가 인증된 SSH 포워딩으로 `/incidents/<사건 ID>` 화면에 들어간다. 인증 없는 공용 주소로는 내부 화면이나 `/alerts`를 공개하지 않는다.

복구 진행 화면은 같은 터널의 `/ops/recovery`에서 확인한다. 관찰기의 출력은 `data/incident-evidence/dr-progress.json`에 임시 파일을 완성한 뒤 같은 디렉터리에서 이름을 바꿔 게시한다. 처음에는 기록 대기, 보존 회차는 기록 시각, 실시간 사본이 120초 넘게 갱신되지 않으면 현재 상태 미확인으로 표시한다. 실행은 승인된 복구 런북에서 한다.
4. 시험 채널 웹훅을 허브의 `${OBS_ROOT}/secrets/incident_trial_webhook`에 서비스 UID만 읽을 수 있게 배치한다. `docker compose -p jammy-incident -f incident-receiver.compose.yaml -f incident-receiver.trial.compose.yaml up -d`로 시험 발송을 켠다.
5. 보존한 대상 경보 한 건을 수신기의 `/alerts`에 재생한다. 전용 Alertmanager로 HTTP 전송까지 확인하려면 아래 시험 구성을 별도 포트·데이터 경로에서 실행한다. [C-OBS-004](https://github.com/cloud4-final/jammy-docs/blob/main/contracts.md#c-obs-004--경보-전달)에 따라 기존 운영 Alertmanager의 Slack 경로는 유지한다. 실시간 복사 적용은 팀 기준에 따른 운용 결정을 받은 뒤 별도로 한다.
6. 같은 알림을 두 번 보내 운영자 화면과 시험 Slack의 사건 ID가 일치하고 두 번째 발송이 0건인지 확인한다. 같은 사건에서 검증된 추적이 처음 확보되면 새 설명 한 건이 나간다. 원인 판정에는 별도의 확인된 근거를 사용한다.

격리 Alertmanager로 재생할 때 쓰는 시험 설정

```yaml
route:
  receiver: ignore
  routes:
    - matchers:
        - alertname = JetStreamRawBStalled
        - site = jammy-b
        - stream_name = raw-b
        - consumer_name = processor
      receiver: jammy-incident-trial
      group_by: [alertname, site, stream_name, consumer_name]
receivers:
  - name: ignore
  - name: jammy-incident-trial
    webhook_configs:
      - url: http://127.0.0.1:18087/alerts
        send_resolved: false
```

팀에서 운영 복사 경로를 승인하면 `JetStreamRawBStalled`의 `jammy-b/raw-b/processor` 경보만 수신기로 복사한다. 기존 중요 Slack 경보는 동시에 그대로 전달된다. `incident-receiver.alerts.compose.yaml`은 허브의 기존 Slack 웹훅 파일을 읽기 전용으로 연결해 설명을 같은 채널에 보낸다. 수신기 계정이 해당 파일을 읽는지와 `/public/status` 응답을 확인한 뒤, `raw-b-incident-routing.patch`로 만든 Alertmanager 후보 설정을 `amtool check-config`와 수신 경로 시험으로 검증한다. 기본 Alertmanager 파일은 설명을 활성화하지 않는다.

설명을 멈추려면 기존 Alertmanager 설정을 복원하고 수신기를 기본 Compose 설정으로 되돌린다. SQLite 설명 발송 이력은 유지한다. 이미 처리한 판정이 같은 사건에 다시 등장해도 발송 기록을 재사용한다.

종료 시 격리 Alertmanager를 사용했다면 먼저 중지하고 `docker compose -p jammy-incident -f incident-receiver.compose.yaml down`을 실행한다. 호스트의 사건 DB는 기록 보존 절차에 따라 유지한다.

## Tempo 연결 기준

### 장애 근거 검색과 모델 응답

#### Site B 경보 자동 조사

기존 `JetStreamRawBStalled`의 `jammy-b/raw-b/processor` 경보에서 대기 건수와 ACK 진행 정체가 확인되면 사건을 저장하면서 조사 작업을 한 건 등록한다. 백그라운드 작업자는 같은 시각의 같은 지표를 Grafana MCP로 조회한다. 결과가 일치하면 검증한 증상 문장만 모델에 전달해 근거를 선택한다. 값이 다르거나 읽기 실패면 모델을 부르지 않는다. 증상 설명은 운영자 사건 화면에 표시되며 원인과 복구 판정에는 기존 기준을 적용한다.

승인된 고정 버전 `mcp-grafana`를 `/opt/jammy-obs/bin`에 설치하고, `jammy-metrics`만 읽는 서비스 계정 토큰을 `/opt/jammy-obs/secrets/grafana_incident_mcp_token`에 둔다. `incident-receiver.investigation.compose.yaml`을 기존 운영 Compose 뒤에 추가하고 `INCIDENT_GRAFANA_DATASOURCE=jammy-metrics`, `INCIDENT_INVESTIGATION_MODEL_PORT`, `INCIDENT_INVESTIGATION_MODEL_NAME`을 지정한다. 복귀 모델의 별도 승인 루프백이 있으면 `INCIDENT_STANDBY_PORT`, `INCIDENT_STANDBY_NAME`을 함께 지정한다. 연결·응답 오류에서만 복귀 모델을 호출하며, 기본 모델의 판단 보류는 유지한다. 기존 경보 복사와 Slack 설정은 기존 Compose 파일이 관리한다. 조사 작업을 끄려면 이 추가 Compose 파일을 빼고 수신기를 다시 기동한다.

운영자 사건 화면에서 자동 조사와 모델 연결을 확인하고 같은 경보를 반복 재생해 사건당 조사 하나, 인증 오류·지표 불일치에서는 호출 0회를 확인한다. 운영 인증이 준비되기 전에는 [격리 재생 시험](../../tests/incident_evaluation/README.md#grafana-mcp-경보-재생)을 사용한다.

승인된 읽기 전용 HolmesGPT 서비스가 루프백에서 실행 중이면 `INCIDENT_HOLMES_PORT`와 `INCIDENT_HOLMES_MODEL`을 함께 설정할 수 있다. 지표 대조를 통과한 사건에서만 HolmesGPT에 현재 관측값과 근거 ID를 보낸다. 이 호출에 원본 로그, 서비스 계정 토큰, 운영자 메시지를 사용하지 않는다. 사건 화면에는 응답에서 검증한 근거 ID의 상태만 표시한다. HolmesGPT가 오류를 내거나 판단을 보류해도 기존 증상 설명과 원인 보류 흐름은 유지된다.

Grafana 토큰을 배포 계정의 보호된 경로에 보관하는 구성은 `INCIDENT_GRAFANA_TOKEN_PATH`로 읽기 전용 마운트 경로를 지정한다. 수신기 UID가 읽을 수 있는지와 승인된 데이터소스 조회를 배포 전에 확인한다. HolmesGPT 서비스 자체에는 조회 도구만 설치한다.

현행 HolmesGPT 런타임의 복구 설정은 [`incident-holmes.compose.yaml`](../incident-holmes.compose.yaml)에 둔다. 이 서비스는 127.0.0.1:18090에서 검증된 근거 ID를 확인하고, 127.0.0.1:18089의 D1 모델을 사용한다. 별도 조회 도구는 활성화하지 않는다. 기존 컨테이너가 없는 상태에서 이 Compose로 복구하고, `/healthz`, `/api/info?detail=full`의 도구 비활성 상태, 합성 근거 요청 한 건을 확인한다. Grafana 토큰은 수신기에만 마운트한다.

#### 정산 원본 자동 조사

`incident-receiver.lineage.compose.yaml`을 자동 조사 Compose 뒤에 추가한다. 기존 카탈로그 브리지의 관측 허브 루프백 포트를 `INCIDENT_CATALOG_PORT`에, 승인된 정산 읽기 계정과 보호된 암호 파일을 `INCIDENT_CATALOG_EMAIL`, `INCIDENT_CATALOG_PASSWORD_PATH`에 지정한다. 수신기만 이 파일을 읽는다.

정산·봉인 영향이 확인되면 내부 근거 게시자가 `/evidence/settlement-links/<incident-id>.json`에 2 KiB 이하의 JSON 파일을 원자적으로 게시한다. `incident`에는 기존 근거 번들의 `id`, `alertname`, `site`, `starts_at`, `fingerprint`를 모두 사용한다. 나머지 필드는 `source`에 `b1-settlement`, `reason`에 `settlement` 또는 `seal`, `settlement_id`에 B1의 `sha256:<64자리 소문자 16진수>` ID를 넣는다. 근거 게시 후 해당 경보 수신 또는 재수신 때 조사 작업이 한 번 등록된다. 현재 B1 오류 알림은 이 연결 파일을 자동 게시하지 않는다.

수신기는 OpenMetadata MCP의 `get_entity_lineage`로 정산 컨테이너의 바로 위 봉인을 읽는다. 대상 정산, OpenLineage 연결과 봉인 ID를 대조한 뒤 근거 ID와 봉인 수만 HolmesGPT에 보낸다. 조회 실패와 판단 보류는 운영 사건 화면에 표시한다. 연결 파일이 없이 들어온 경보나 경보 레이블의 정산 ID로는 조회를 실행하지 않는다. 기능을 끄려면 추가 Compose를 빼고 수신기를 다시 기동한다.

#### B1 최종 실패 접수

`incident-receiver.b1-publisher.compose.yaml`을 계보 Compose 뒤에 추가하고 `INCIDENT_B1_PUBLISHER_TOKEN_PATH`를 지정한다. 기존 SSH 관리 경로를 통해 iMac의 읽기 전용 B1 계보 릴레이가 수신기의 127.0.0.1:18087 `POST /alerts`로 보낸다. 별도 인바운드 포트 없이 전용 미디어 타입과 인증 파일을 쓰며, B1 사건은 운영자 화면에서 확인한다. `reconcile_window` 오류 및 정산 참조가 없는 쓰기 오류는 조회를 보류한다. 유효한 입력 ID와 원본 봉인을 확인하면 HolmesGPT가 근거를 검토하고 설명 모델에 고정 확인 문장만 보낸다. 일반 Alertmanager 경보와 Slack 전달은 기존 처리 경로를 사용한다.

Nova를 기본으로 쓰는 배포는 `JAMMY_INCIDENT_INVESTIGATION_MODEL_*` 및 `JAMMY_INCIDENT_MODEL_*`를 승인된 Nova 루프백에, `JAMMY_INCIDENT_STANDBY_*` 및 `JAMMY_INCIDENT_QUESTION_STANDBY_*`를 Gemma 루프백에 지정한다. 거부·시간 초과·잘못된 근거 ID에서만 Gemma를 호출하며, 정상적으로 `none`을 선택하면 판단 보류를 그대로 표시한다. HolmesGPT의 조사 모델은 별도 로컬 서비스다. Bedrock의 상시 호출 연결은 전용 인증서와 자동 갱신 역할로 실제 호출을 확인한 뒤 전환한다.

승인한 모델 워커를 같은 호스트 네트워크의 루프백에 띄운 경우 `--question-model-port`와 `--question-model-name`을 함께 설정합니다. 사건 ID에서 확정된 근거를 조회하고 질문과 관련된 주장 최대 여섯 개를 모델에 전달합니다. 모델은 관련 근거 한 개나 해당 없음으로 답합니다. 화면은 선택된 기존 문장과 출처만 표시합니다.

규칙이 보류한 사건, 복구 승인 요청, 근거가 없는 질문은 모델 호출 없이 기존 처리 경로를 사용합니다. 모델이 다른 ID를 내거나, 응답을 못 하거나, 동시에 두 건을 처리 중이면 기존 규칙형 응답을 사용합니다. 경보 처리는 모델 요청과 독립된 요청 스레드에서 처리합니다. 일반적인 배포에는 모델 옵션을 추가하지 않고, 워커 연결·응답 시간·경보 지연을 현 환경에서 확인한 뒤 활성화합니다.

모델 워커는 `hub/incident-model.compose.yaml`로 별도 기동할 수 있습니다. 승인된 이미지 digest와 바이너리·가중치 구성의 읽기 전용 경로를 지정합니다. 수신기에는 워커의 루프백 포트와 모델 이름을 `JAMMY_INCIDENT_MODEL_PORT`, `JAMMY_INCIDENT_MODEL_NAME`으로 전달할 수 있습니다. 수신기에서 두 설정을 제거하면 기존 규칙형 응답을 사용합니다.

#### D1 운영 워커

- D1의 [사용자 서비스](jammy-incident-model.service)는 `%h/jammy/incident-model/d1-stage`의 검증된 런타임과 Gemma 가중치를 127.0.0.1:18088에서 실행합니다. 모델과 실행 파일은 기존 배포의 SHA-256과 대조한 뒤 설치합니다. 부팅 때 사용자 서비스가 시작되도록 사용자 linger를 사용하며 CPU 4개와 메모리 5GiB를 상한으로 둡니다.
- 기존 iMac의 `local.jammy.model-and-catalog-bridge`가 D1의 루프백과 관측 서버의 127.0.0.1:18089를 SSH로 연결합니다. 관측 서버 수신기에는 `JAMMY_INCIDENT_MODEL_PORT=18089`를 설정합니다. iMac이 오프라인이면 수신기는 규칙과 인용 근거에 기반한 답변을 반환합니다.
- 워커 변경 뒤 D1과 관측 서버 루프백에서 `/health`, 운영 수신기에서 기준 사건의 근거 ID, 포털의 `/ops/recovery`를 확인합니다. 이후 이전 모델 워커를 중지합니다. 이전 워커를 재사용할 때에는 관측 서버 `~/jammy-incident-gemma/d1-transport/rollback.json`에 보관한 이전 모델 기동과 수신기 Compose 명령을 검토해 순서대로 실행합니다.

#### Bedrock 운영 인증

기존 단기 점검은 `imac_bedrock_bridge.py --aws <AWS CLI> --config <AWS 설정> --expires <만료 Unix 초>`로 실행합니다. 상시 모드는 승인된 서비스 역할을 공급하는 **별도 AWS 설정**에 `[profile jammy-bedrock-runtime]`과 `credential_process`를 두고 `--expires` 대신 `--workload`를 지정합니다. 인증 도우미는 [IAM Roles Anywhere](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_common-scenarios_non-aws.html)처럼 자동 갱신되는 임시 자격을 반환해야 합니다. 중계기는 Nova 2 Lite Global에 전송할 가린 질문과 근거만 만들고 기존 루프백 요청·응답 계약을 사용합니다.

운영 연결 전 해당 프로필의 호출 역할과 허용 추론 프로필을 확인합니다. 같은 프로필로 합성 질의와 자격 갱신 뒤 재호출을 검증한 뒤 기존 모델 연결을 전환합니다. 중계 실패 때 콘솔의 규칙 답변을 확인하고, 원복 시 기존 D1 모델 연결을 복구합니다.

경보 시작 전후 5분의 같은 거점·서비스 로그 중 스트림과 소비자가 모두 일치한 행만 사용한다. 최대 세 Trace ID를 Tempo에서 조회해 해당 시간대에 정확한 ID의 span이 있는 경우에만 Grafana 링크를 표시한다. 로그만 있거나, 조회가 실패하거나, 범위 밖이면 연결된 추적은 미확인이다. 검증된 근거는 사건과 함께 보존한다. 공개 상태에 사건 ID, 추적 링크, 원본 로그는 포함하지 않는다.

- [Tempo Trace API](https://grafana.com/docs/tempo/latest/api_docs/#query)
- [Grafana Explore 링크](https://grafana.com/docs/grafana/latest/visualizations/explore/get-started-with-explore/#generate-explore-urls-from-external-tools)


### 승인된 회차의 진행 기록 보내기

iMac에서 기존 DR 회차의 승인된 audit JSON과 같은 회차의 `watch-dr-metrics.py` JSONL을 준비합니다. 운영 관제 화면은 인수와 복귀의 단계, 마지막 근거 시각, 확인 수를 표시합니다. 거점 전환과 승격은 기존 승인 절차에서 수행합니다.

```sh
python3 tools/dr_observer.py "$DR_AUDIT" "$DR_METRICS" \
  --publish-ssh "$DR_OBS_SSH" --known-hosts "$DR_OBS_KNOWN_HOSTS" --watch
```

`DR_OBS_SSH`는 인계받은 `사용자@jammy-obs`, `DR_OBS_KNOWN_HOSTS`는 기존에 검증한 호스트 키 파일입니다. 출력 사본은 허브의 기존 수신기가 읽는 파일을 원자적으로 교체합니다. 같은 회차에서는 게시기를 한 번만 실행합니다. 지표가 120초 넘게 끊기면 화면은 마지막 기록과 현재 미확인을 표시합니다. 회차가 끝나면 Ctrl+C로 감시를 멈추고 같은 명령에서 `--watch`를 빼고 `--as-of`에 최종 증거 시각을 주어 보존합니다. 재현만 할 때는 `--publish-ssh` 없이 실행합니다.


### 복구 기록과 당번 알림

복구 진행 파일을 발행하는 `tools/dr_observer.py`는 확인된 단계가 있는 회차를 `incident-evidence/dr-history/`에도 보존합니다. 센터의 **복구 기록**에서 운영 회차와 리허설을 구분해 열 수 있습니다. 목록은 최근 25개를 표시합니다. 운영 승인자의 이름과 승인 시각은 실행기가 증거로 기록한 값으로 확인합니다. 현재의 관측 파일에 없는 승인·실행 기록은 센터에서 집계하지 않습니다.

`hub/alertmanager/dr-oncall-routing.patch`는 선택 적용입니다. `SiteNetworkPartition`과 `MultiplePrimaries`의 critical 경보를 PagerDuty에 복사하고 기존 Slack 경로를 이어서 평가합니다. PagerDuty에서 1차 당번과 2차 당번을 설정하고, 각 당번에게 푸시와 전화 알림을 설정합니다. 팀이 5분을 선택하면 5분 동안 사건을 확인하지 않은 경우 다음 당번으로 넘어갑니다. 전화 수신 자체와 사건 확인은 별개입니다. 반복 경보와 해제는 같은 Alertmanager 그룹으로 전달합니다.

1. 테스트용 PagerDuty 서비스에서 팀 당번과 연락 규칙을 설정하고, 운영 그룹과 분리된 통합 키를 준비합니다. 키는 호스트 비밀 경로 `secrets/dr_pagerduty_routing_key`에 둡니다.
2. 현재 적용 중인 Alertmanager 설정을 별도 작업 경로로 복사하고, 패치를 후보 설정에 적용한 뒤 운영과 같은 버전의 `amtool check-config`를 실행합니다. 기존 Slack과 Watchdog 경로가 후보에 있는지 대조합니다.
3. 시험 Alertmanager와 시험 당번에서 경보 시작·해제, 1차 확인으로 이관이 멈추는 경우와 미확인으로 2차에 이관되는 경우를 각각 점검합니다. 발송과 확인 이력은 PagerDuty 사건 타임라인에서 확인합니다.
4. 운영 당번과 키가 지정된 뒤에만 후보를 적용합니다. 원복은 기존 Alertmanager 설정으로 되돌리고 재로딩합니다. 센터의 거점 전환은 기존 실행기의 사전 점검과 운영자 승인으로 진행합니다.
