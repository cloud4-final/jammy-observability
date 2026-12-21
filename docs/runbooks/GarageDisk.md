# GarageDisk

`GarageDiskLow`(여유 20% 미만, 5분), `GarageDiskCritical`(여유 10% 미만, 2분), `GarageDiskFillSoon`(최근 1시간 추세로 6시간 안에 가득 참, 10분)에 공통으로 쓴다. Garage는 복제 계수 1이라 data 볼륨이 가득 차면 S3 쓰기가 멈추고 archiver 업로드가 실패한다.

1. 경보의 `site`로 대상을 확인하고 아래 쿼리로 여유 공간과 증가 추세를 본다.

   ```promql
   garage_local_disk_avail{volume="data"} / garage_local_disk_total{volume="data"}
   deriv(garage_local_disk_avail{volume="data"}[1h])
   ```

2. archiver의 업로드량이 평소보다 늘었는지, 오래된 Parquet 정리나 보존 정책이 멈췄는지 확인한다. 같은 볼륨을 metadata도 쓰므로 `volume="metadata"` 시계열도 비교한다.
3. 6시간 안에 가득 찰 것으로 보이면 Garage 소유자에게 즉시 알린다. 볼륨 확장, 오래된 객체 삭제, AWS 사본 활성화는 소유자 승인 절차를 따른다.
4. 같은 시간 `JetStreamRawBacklogHigh`가 함께 발화하면 archiver가 쓰지 못해 raw 스트림이 쌓이는 중이다. `raw-a` 스트림은 DiscardOld라 가득 차면 오래된 데이터가 버려진다.
