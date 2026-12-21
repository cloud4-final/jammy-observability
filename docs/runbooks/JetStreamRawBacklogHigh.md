# JetStreamRawBacklogHigh

`jammy-a`의 `raw-a1` 또는 `raw-a2`에 보관된 데이터가 3 GiB 이상으로 30초 지속됐다는 뜻이다. `js-main`, `js-a1`, `js-a2`에서 보고한 크기 중 스트림별 최대값으로 판단한다. 적용 예정 설정인 `Interest`, `MaxBytes=6 GiB`, `DiscardOld`, `MaxAge=6h`에서는 용량에 닿거나 보존 시간이 지나면 미처리 메시지도 제거될 수 있다.

1. 경보의 `site`, `stream_name`으로 대상을 확인한다. 아래 쿼리에서 두 스트림의 크기 변화와 예상 복제본별 최근 샘플을 확인한다. 시계열이 비면 크기는 미확인 상태다. exporter의 스트림 지표 노출, site 라벨, scrape 및 relay를 확인한다. 대상 scrape가 살아 있어도 스트림 지표 결측은 기존 수집 경보에 잡히지 않을 수 있다.

   ```promql
   jetstream_stream_total_bytes{site="jammy-a",stream_name=~"raw-a1|raw-a2",nats_server=~"js-main|js-a1|js-a2"}
   ```

2. 스트림 리더에서 현재 bytes, 설정과 오래된 메시지의 나이를 확인한다. `processor`, `archiver` 등 해당 스트림의 durable consumer별 pending, ACK pending, ACK floor의 진행 여부를 비교하고, 지연 중인 consumer와 의존 서비스 오류를 확인한다.
3. 크기가 늘면 `(6 GiB - 현재 bytes) / 순증가 bytes/s`로 남은 시간을 추정해 스트림 소유자에게 즉시 알린다. 소유자는 소비자 복구와 필요 시 발행량 완화를 조율한다. 보존 설정 변경, purge, consumer 삭제는 소유자 승인 절차를 따른다.
4. 복구 후 최근 샘플이 계속 들어오고 크기가 3 GiB 미만으로 감소했는지, durable ACK floor가 다시 전진하는지 확인한다. 경보가 해제됐어도 지표 결측이나 보존 한도에 의한 삭제 가능성을 확인하고, 예상치 못한 시퀀스 공백은 소유자에게 전달한다.

`JetStreamRawMetricsMissing`은 예상한 세 복제본 모두에서 해당 스트림의 최근 bytes 지표가 사라졌다는 뜻이다. 스트림 리더에서 존재를 확인하고, exporter/relay의 site·stream 라벨과 각각의 수집 시간을 확인한다. 값이 0인 정상 샘플은 결측으로 처리하지 않는다.

`JetStreamRawFillSoon`은 `raw-a*` 스트림이 최근 10분 증가 속도로 30분 안에 `MaxBytes`에 닿는다는 뜻이다. 가득 차면 `DiscardOld`로 아직 처리하지 않은 오래된 메시지가 버려진다. 위 2~3단계로 consumer ACK floor 진행을 즉시 확인하고, 소비자 복구가 30분 안에 어려우면 스트림 소유자에게 발행량 완화를 요청한다.

`JetStreamRawLeaderSkew`는 `raw-a1`, `raw-a2` 등 둘 이상의 스트림 리더가 한 `nats_server`에 15분 이상 몰려 있다는 뜻이다. 그 노드가 죽으면 raw 스트림이 동시에 리더 선거를 하고, 쓰기·소비 부하도 한 노드에 집중된다. 스트림 리더에서 `nats stream info`로 리더를 확인한다. `nats stream cluster step-down`은 리더를 옮기는 운영 변경이므로 스트림 소유자 승인과 무부하 시간에 수행한다.
