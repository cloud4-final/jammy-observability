import json
from pathlib import Path

import yaml

HUB_DIR = Path(__file__).resolve().parent.parent / "hub"


def test_headlamp_compose():
    compose = yaml.safe_load((HUB_DIR / "compose.yaml").read_text())
    headlamp = compose["services"]["headlamp"]
    apiproxy = compose["services"]["headlamp-apiproxy"]
    assert "headlamp-plugins" not in compose["services"]
    for service in (headlamp, apiproxy):
        _, separator, tag = service["image"].rpartition(":")
        assert separator and tag and tag != "latest" and "/" not in tag
        assert service["profiles"] == ["headlamp"]

    for service in (headlamp, apiproxy):
        assert service["logging"]["options"] == {"max-size": "10m", "max-file": "3"}

    assert headlamp["network_mode"] == "host"
    assert [arg for arg in headlamp["command"] if arg.startswith("-listen-addr")] == [
        "-listen-addr=127.0.0.1"
    ]
    assert "-port=4466" in headlamp["command"]
    assert "-watch-plugins-changes=false" in headlamp["command"]
    assert "./headlamp/plugins:/headlamp-plugins:ro" in headlamp["volumes"]
    plugin = HUB_DIR / "headlamp/plugins/flux"
    assert json.loads((plugin / "package.json").read_text())["version"] == "0.8.0"
    assert (plugin / "main.js").stat().st_size > 0
    assert (plugin / "LICENSE").is_file()
    assert headlamp["depends_on"]["headlamp-apiproxy"]["condition"] == "service_started"
    assert apiproxy["network_mode"] == "host"
    assert apiproxy["env_file"] == [
        "${OBS_ROOT:-/opt/jammy-obs}/secrets/headlamp/apiproxy.env"
    ]
    kubeconfig = next(
        volume for volume in headlamp["volumes"]
        if isinstance(volume, dict) and volume["target"] == "/headlamp/kubeconfig"
    )
    assert kubeconfig["type"] == "bind"
    assert kubeconfig["read_only"] is True
    assert kubeconfig["source"] == "${OBS_ROOT:-/opt/jammy-obs}/secrets/headlamp/kubeconfig"


def test_headlamp_rbac():
    manifests = list(yaml.safe_load_all((HUB_DIR / "headlamp/rbac.yaml").read_text()))
    objects = {obj["kind"]: obj for obj in manifests}
    assert len(manifests) == len(objects) == 5
    namespace = "headlamp-access"
    viewer = "headlamp-viewer"
    assert objects["Namespace"]["metadata"]["name"] == namespace
    assert objects["ServiceAccount"]["metadata"] == {"name": viewer, "namespace": namespace}
    assert objects["ClusterRole"]["metadata"]["name"] == viewer
    binding = objects["ClusterRoleBinding"]
    assert binding["metadata"]["name"] == viewer
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": viewer
    }
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": viewer, "namespace": namespace}
    ]
    secret = objects["Secret"]
    assert secret["metadata"] == {
        "name": "headlamp-viewer-token",
        "namespace": namespace,
        "annotations": {"kubernetes.io/service-account.name": viewer},
    }
    assert secret["type"] == "kubernetes.io/service-account-token"
    assert "data" not in secret and "stringData" not in secret

    forbidden = {"configmaps", "secrets", "pods/exec", "pods/attach", "pods/portforward", "nodes/proxy"}
    grants = set()
    patch_grants = set()
    for rule in objects["ClusterRole"]["rules"]:
        assert set(rule) == {"apiGroups", "resources", "verbs"}
        assert not forbidden.intersection(rule["resources"])
        assert all("*" not in field for values in rule.values() for field in values)
        if rule["verbs"] == ["patch"]:
            patch_grants.update(
                (group, resource) for group in rule["apiGroups"] for resource in rule["resources"]
            )
            continue
        for group in rule["apiGroups"]:
            expected = {"get", "list"} if group == "metrics.k8s.io" else {"get", "list", "watch"}
            assert set(rule["verbs"]) == expected
            grants.update((group, resource) for resource in rule["resources"])

    assert patch_grants == {
        ("kustomize.toolkit.fluxcd.io", "kustomizations"),
        ("helm.toolkit.fluxcd.io", "helmreleases"),
    } | {
        ("source.toolkit.fluxcd.io", resource)
        for resource in (
            "gitrepositories", "helmrepositories", "helmcharts", "ocirepositories", "buckets"
        )
    }
    assert ("autoscaling.k8s.io", "verticalpodautoscalers") in grants
    assert ("", "pods/log") in grants
    assert ("helm.toolkit.fluxcd.io", "helmreleases") in grants
    assert ("source.toolkit.fluxcd.io", "externalartifacts") in grants
    assert ("discovery.k8s.io", "endpointslices") in grants
    assert ("gateway.networking.k8s.io", "httproutes") in grants
    for resource in ("canaries", "metrictemplates"):
        assert ("flagger.app", resource) in grants
    assert ("flagger.app", "alertproviders") not in grants
    for resource in (
        "envoyproxies", "envoypatchpolicies", "envoyextensionpolicies", "clienttrafficpolicies",
        "backendtrafficpolicies", "securitypolicies", "backends", "httproutefilters",
    ):
        assert ("gateway.envoyproxy.io", resource) in grants
    for resource in ("tcproutes", "tlsroutes", "udproutes", "listenersets"):
        assert ("gateway.networking.k8s.io", resource) in grants


def test_headlamp_apiproxy_config():
    lines = [line.split() for line in (HUB_DIR / "headlamp/apiproxy.cfg").read_text().splitlines()]
    assert [line for line in lines if line[:1] == ["bind"]] == [["bind", "127.0.0.1:16443"]]
    servers = [line for line in lines if line[:1] == ["server"]]
    assert [server[1] for server in servers] == ["cp-main", "cp-a1", "cp-a2"]
    assert all(server[2].startswith('"${SITE_A_CP_') for server in servers)


def test_headlamp_kubeconfig_uses_shared_server_name():
    script = (HUB_DIR / "headlamp/make-kubeconfig.sh").read_text()
    assert script.count("tls-server-name: kubernetes") == 2
