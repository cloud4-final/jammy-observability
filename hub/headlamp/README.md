# Headlamp

Headlamp에서 Site A와 Site B의 Kubernetes 리소스, Pod 로그, Flux 상태를 조회한다. Headlamp를 사용하는 팀원은 사이트별 `headlamp-viewer` ServiceAccount를 공유한다. 변경은 Git을 통해 적용한다.

## 사이트별 RBAC 적용 및 확인

`hub/`에서 실행한다. 각 변수에는 해당 사이트의 admin kubeconfig 경로를 지정한다.

```bash
for config in "$SITE_A_ADMIN_KUBECONFIG" "$SITE_B_ADMIN_KUBECONFIG"; do
  kubectl --kubeconfig "$config" apply -f headlamp/rbac.yaml
done
```

두 사이트에서 각각 확인한다.

```bash
viewer=system:serviceaccount:headlamp-access:headlamp-viewer
kubectl --kubeconfig "$config" auth can-i --as="$viewer" get secrets -A
kubectl --kubeconfig "$config" auth can-i --as="$viewer" get pods --subresource=log -n jammy
kubectl --kubeconfig "$config" auth can-i --as="$viewer" patch deployments -n jammy
kubectl --kubeconfig "$config" auth can-i --as="$viewer" get helmreleases.helm.toolkit.fluxcd.io -A
```

기대 결과는 순서대로 `no`, `yes`, `no`, `yes`다.

`headlamp-viewer`는 Flux `kustomizations`, `helmreleases`, `gitrepositories`, `helmrepositories`, `helmcharts`, `ocirepositories`, `buckets`에 `patch` 권한이 있어 Headlamp의 Sync, Suspend, Resume 버튼이 동작한다. `patch`는 field를 제한하지 않으므로 4466에 접속할 수 있는 사람은 Flux 객체의 `spec`도 바꿀 수 있다. 4466은 SSH 터널과 `tailscale serve`(`https://jammy-obs.tailefb4ab.ts.net:4466`)로 열리며 login이 없다.

Secret과 ConfigMap 읽기는 정책상 제한된다. ConfigMap 화면과 Kustomization Inventory의 ConfigMap 조회는 `403 Forbidden`을 반환한다. Headlamp의 built-in Helm 화면은 기본적으로 꺼져 있으며, 이 Compose 설정은 `-enable-helm=true`로 활성화한다. Helm release Secret을 조회할 수 없어 built-in Helm release 목록과 Flux HelmRelease의 Inventory 탭은 비어 보인다.

## Kubeconfig 생성

jammy-obs에서 각 사이트 control plane의 TCP 6443에 접근할 수 있도록 Tailscale subnet route와 ACL을 먼저 설정한다.

Site A는 control plane 3대를 `headlamp-apiproxy`(HAProxy)로 묶는다. HAProxy는 `127.0.0.1:16443`에서 받아 살아 있는 control plane으로 연결한다. jammy-obs에 `${OBS_ROOT:-/opt/jammy-obs}/secrets/headlamp/apiproxy.env`를 만들고 `SITE_A_CP_MAIN`, `SITE_A_CP_A1`, `SITE_A_CP_A2`에 각 control plane의 VM 주소를 적는다. 파일 모드는 `600`이다. Site A API URL은 `https://127.0.0.1:16443`이다. Site B는 control plane이 1대이므로 `https://<VM_ADDRESS>:6443`을 직접 쓴다. kubeconfig는 `tls-server-name: kubernetes`로 인증서를 검증한다. k3s 서버 인증서 SAN에 `kubernetes`가 있으므로 어느 control plane에 연결되어도 검증이 통과한다.

두 admin kubeconfig에 접근할 수 있는 관리 환경에서 API URL을 지정하고 실행한다. Secret controller가 token과 CA를 채운 뒤 생성할 수 있다.

```bash
output="${OBS_ROOT:-/opt/jammy-obs}/secrets/headlamp/kubeconfig"
install -d -m 700 "$(dirname "$output")"
./headlamp/make-kubeconfig.sh "$SITE_A_ADMIN_KUBECONFIG" "$SITE_A_API_URL" \
  "$SITE_B_ADMIN_KUBECONFIG" "$SITE_B_API_URL" "$output"
```

생성한 kubeconfig를 jammy-obs의 위 경로에 두고 파일 소유자를 `OBS_UID:OBS_GID`와 맞춘다. 파일 모드는 `600`으로 유지한다. 이 파일은 장기 ServiceAccount token을 포함하므로 Git과 rsync 대상인 `hub/` 밖에 보관한다. context는 vmagent와 alert의 `site` 값인 `jammy-a`, `jammy-b`를 사용한다.

## 시작과 접속

jammy-obs의 `hub/`에서 실행한다.

```bash
docker compose -f compose.yaml --profile headlamp up -d headlamp-apiproxy headlamp
```

로컬에서 SSH 터널을 연 뒤 브라우저에서 http://127.0.0.1:4466 을 연다.

```bash
ssh -L 4466:127.0.0.1:4466 yang@jammy-obs
```

## Flux plugin

`plugins/flux`는 `headlamp-plugin-flux` 0.8.0에 `flux-map.patch`를 적용해 build한 결과다. patch는 Map에서 HelmRelease를 모든 Deployment, StatefulSet, DaemonSet, CronJob에 연결하고, replicas가 0인 ReplicaSet을 Map에서 숨긴다. 숨김은 Headlamp의 `ReplicaSet.useList`를 Map 경로에서만 바꾸는 방식이므로 Headlamp version을 올릴 때 Map을 다시 확인한다.

patch를 바꾼 뒤에는 저장소 루트에서 다시 build하고 결과를 commit한다.

```bash
./hub/headlamp/build-flux-plugin.sh
```

## 업데이트

배포 전에 저장소 루트에서 `./hub/deploy.sh --check`로 함께 동기화될 변경을 확인한다. 일반 배포는 Headlamp profile을 활성화하지 않으므로, 동기화 후 jammy-obs의 `hub/`에서 `docker compose --profile headlamp up -d`를 수동으로 실행해 변경을 반영한다. plugin 파일만 바뀐 경우에는 `up -d --force-recreate headlamp`를 실행한다.

## 제거

jammy-obs의 `hub/`에서 컨테이너와 kubeconfig를 제거한다.

```bash
docker compose -f compose.yaml --profile headlamp stop headlamp headlamp-apiproxy
docker compose -f compose.yaml --profile headlamp rm -f headlamp headlamp-apiproxy
rm -f -- "${OBS_ROOT:-/opt/jammy-obs}/secrets/headlamp/kubeconfig" "${OBS_ROOT:-/opt/jammy-obs}/secrets/headlamp/apiproxy.env"
```

관리 환경에서 두 사이트의 RBAC 리소스를 제거한다.

```bash
for config in "$SITE_A_ADMIN_KUBECONFIG" "$SITE_B_ADMIN_KUBECONFIG"; do
  kubectl --kubeconfig "$config" delete -f headlamp/rbac.yaml
done
```
