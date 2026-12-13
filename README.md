# Jammy Observability Stack
<!-- required check verification -->

3거점 하이브리드 모빌리티 데이터 플랫폼을 위한 중앙 집중식 관측성(Metrics, Logs, Traces, Alerts) 스택입니다.

---

## 1. 저장소 구성

- `hub/`: 중앙 관측 허브 (`jammy-obs` 호스트 배포 스택: vmagent, VictoriaMetrics, vmalert, Alertmanager, VictoriaLogs, Tempo, Grafana, Alloy, Blackbox Exporter, Node Exporter)
- `alerts/`: vmalert 경보 및 레코딩 규칙 정의 (`*.yml`, 단위 테스트는 `tests/rules.test.yml`)
- `tests/`: 관측 스택 설정, Docker Compose 명세, 배포 스크립트 검증 자동화 테스트 (`pytest`)

---

## 2. 메트릭 레이블 규약 (Label Governance)

카디널리티 폭증 방지 및 다차원 필터링을 위한 공통 레이블 규약입니다.

| Label 키 | 허용 값 예시 | 설명 |
|---|---|---|
| `site` | `jammy-a`, `jammy-b`, `jammy-c`, `jammy-obs` | 호스트 및 거점 식별자 |
| `layer` | `host`, `vm`, `k8s-node`, `pod`, `app` | 인프라 및 애플리케이션 계층 구분 |
| `vantage` | `jammy-obs`, `jammy-a`, `jammy-b`, `jammy-c` (또는 빈 문자열 `""`) | 외부 프로브 관측 시점 (vantage=""는 로컬/거점 수집 메트릭) |
| `target_site` | `jammy-a`, `jammy-b`, `jammy-c` | 블랙박스 프로브 대상 거점 식별자 |

> **⚠️ 카디널리티 주의 규칙**:
> `event_id`, `vehicle_id`, `trace_id` 등 고유 식별자는 메트릭 레이블에 절대 포함하지 않습니다. (고유 식별자는 VictoriaLogs 구조화 로그 및 Tempo 분산 추적으로만 추적)

> **이름에 남은 `prometheus`**: Prometheus와 Loki는 은퇴했습니다. 다만 Grafana 데이터소스 `Prometheus`(uid `prometheus`, URL `http://localhost:8428` = VictoriaMetrics)는 대시보드 패널이 uid로 참조하므로 이름을 유지합니다. `hub/prometheus/targets/`도 vmagent가 file_sd로 읽는 live 경로라 유지합니다. 둘 다 바꾸면 대시보드 참조와 compose 마운트가 함께 바뀝니다.

> **수집 대상 주소**: `hub/prometheus/targets/*.yml`과 VictoriaLogs 수신 주소는 Tailscale IP를 사용합니다. live와 같은 `instance` 라벨을 유지하기 위한 의도된 설정입니다.

---

## 3. 빠른 시작 (Quick Start)

### 3.1 중앙 허브 배포
SSH 접속 기본 사용자는 `yang`이며, 환경변수 `SSH_USER` 또는 `--ssh-user <user>` 옵션으로 변경할 수 있습니다.

```bash
# live와의 차이 확인 (읽기 전용, 차이가 없으면 출력에 파일 줄이 없습니다)
./hub/deploy.sh --check

# 중앙 허브 배포
./hub/deploy.sh
```

### 3.2 Smoke 검증
```bash
# 서비스 헬스, vmagent target 상태, 대시보드 검증(check_dashboards.sh)을 차례로 실행
ssh yang@jammy-obs bash /opt/jammy-obs/stack/hub/smoke.sh
```

### 3.3 Grafana 대시보드 Live 검증
배포된 Grafana 대시보드 13종(5개 폴더)의 템플릿 변수 기본값(`current.value`), 변수 쿼리 실행 결과 및 모든 패널의 MetricsQL(VictoriaMetrics)·LogsQL(VictoriaLogs) 수신 상태를 일괄 검증합니다:
```bash
ssh yang@jammy-obs bash /opt/jammy-obs/stack/hub/check_dashboards.sh
```

### 3.4 Grafana 대시보드 터널링
Tailnet 보안 정책(스택 포트 직접 노출 차단)에 따라 SSH 로컬 포트 포워딩으로 접근합니다:
```bash
ssh -L 3000:127.0.0.1:3000 yang@jammy-obs
```
터널 수립 후 웹 브라우저에서 `http://localhost:3000`에 접속합니다.
(초기 관리자 계정: `admin`, 암호: `jammy-obs` 호스트의 `/opt/jammy-obs/secrets/grafana_admin_password`)

---

## 4. 관련 저장소 (Related Repositories)

- 모빌리티 이벤트 수집 백엔드: [cloud4-final/jammy-application](https://github.com/cloud4-final/jammy-application)
- 상위 모노레포: [cloud4-final/jammy-5th](https://github.com/cloud4-final/jammy-5th)
