# JAMMY 중앙 모니터링 허브

`/opt/jammy-obs/stack/hub`에서 Docker Compose로 운영한다.

| 영역 | 구성 |
|---|---|
| 지표 | vmagent → VictoriaMetrics :8428 (90일 보관, 30초 dedup) |
| 경보 | vmalert → Alertmanager → Slack |
| 로그 | Alloy → VictoriaLogs :9428 (허브 컨테이너, 30일 보관). Loki 은퇴 완료 |
| 트레이스 | Tempo :3200, OTLP 수신 :4317/:4318 |
| 화면 | Grafana :3000, NOC·Services·Network·PostgreSQL·실험 replay |

거점 node exporter는 obs가 :9100에서 직접 수집한다. 실험 k3s 지표는 main/a1의 vmagent가 NodePort 30428에서 federation으로 읽어 허브 :8428로 전송한다. 운영 DB VM 지표와 거점·k3s OTLP는 현재 관측 범위에 포함되지 않는다.

Grafana는 `ssh -L 3000:127.0.0.1:3000 yang@jammy-obs`로 접속한다. 자격 증명 파일 위치는 `/opt/jammy-obs/secrets/grafana_admin_password`다.

- 구성 확인: `docker compose config --quiet`
- 서비스 상태: `docker compose ps`
- 수집·대시보드 점검: `./smoke.sh`
- 변경 전 백업과 데모 원본: `/opt/jammy-obs/backups/retired-demo-20261127`
