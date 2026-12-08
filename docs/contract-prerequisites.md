# Task 15 monitoring contract prerequisites

These rules are a proposed offline patch, not safe to deploy until the data contract is present.

- Add stable `site` labels (`jammy-a`, `jammy-b`) to every relevant vmagent target and every emitted metric; existing live cluster series were observed without `site`, so without target relabeling all site-scoped comparisons silently stop matching.
- Preserve `nats_server` on health, pending, storage and capacity metrics; expected identities here are A={js-main,js-a1,js-a2}, B={js-b1}. The host identity is user-provided; whether the exporter publishes `nats_server=js-b1` is still unverified by a live metric scrape.
- Preserve `node` on `kube_node_role`, Ready conditions and pod metrics; expected control-plane identities are A={cp-main,cp-a1,cp-a2}, B={cp-b2}.
- Add `site` and `target` to `up`; expected scrape target identities are per-site kube-state-metrics and postgres exporter. The current deployment has one central collector and one DB exporter, so B target labels require a B collector/exporter and target relabeling.
- Preserve `site` on PostgreSQL exporter metrics. Verify exporter multi-target design / `application_name` identities before treating replicas as site-owned; current exporter points only to db-main. `MultiplePrimaries` is made per-site to prevent healthy primaries at different sites aggregating together.
- B is not currently collected in production. These fixtures verify the intended contract only; they do not assert live B coverage.
- The generic `PodCrashLoopBackOff` metric requires kube-state-metrics `kube_pod_container_status_waiting_reason` (present in standard ksm but availability must be confirmed in the deployed version). `NodeNotReady` depends on the Ready condition being explicitly `0`, while `ControlPlaneNodeDown` additionally catches absent CP metrics through expected inventory.
- Grouping includes `site`; JetStream quorum inhibition and pipeline suppression require the same `site` label, so neither can silence the other site's alerts.
