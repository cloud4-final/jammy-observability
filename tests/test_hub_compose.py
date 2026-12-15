import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_PATH = REPO_ROOT / "hub" / "compose.yaml"
HUB_DIR = REPO_ROOT / "hub"

EXPECTED_SERVICES = {
    "victoriametrics",
    "vmagent",
    "vmalert",
    "alertmanager",
    "victorialogs",
    "tempo",
    "grafana",
    "blackbox",
    "node-exporter",
    "alloy",
}

EXPECTED_IMAGES = {
    "victoriametrics": "victoriametrics/victoria-metrics:v1.157.0",
    "vmagent": "victoriametrics/vmagent:v1.157.0",
    "vmalert": "victoriametrics/vmalert:v1.157.0",
    "alertmanager": "prom/alertmanager:v0.35.1",
    "blackbox": "prom/blackbox-exporter:v0.29.1",
    "node-exporter": "prom/node-exporter:v1.13.1",
    "victorialogs": "docker.io/victoriametrics/victoria-logs:v1.54.0",
    "tempo": "grafana/tempo:3.1.1",
    "grafana": "grafana/grafana:13.3.2",
}


def load_compose():
    assert COMPOSE_PATH.exists(), f"compose file not found at {COMPOSE_PATH}"
    with open(COMPOSE_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_required_services():
    compose = load_compose()
    services = compose.get("services", {})
    base_services = {name for name, svc in services.items() if "profiles" not in svc}
    assert base_services == EXPECTED_SERVICES


def test_images_pinned():
    compose = load_compose()
    services = compose.get("services", {})
    for name, expected_image in EXPECTED_IMAGES.items():
        assert name in services, f"Service {name} missing from compose"
        svc = services[name]
        image = svc.get("image", "")
        assert image == expected_image, (
            f"Service {name} image mismatch: {image} != {expected_image}"
        )
        assert not image.endswith(":latest"), f"Service {name} uses :latest"


def test_host_network_and_restart():
    compose = load_compose()
    services = compose.get("services", {})
    for name, svc in services.items():
        if name == "headlamp-plugins":
            continue
        assert svc.get("network_mode") == "host", (
            f"{name} does not use network_mode: host"
        )
        assert svc.get("restart") == "unless-stopped", (
            f"{name} does not use restart: unless-stopped"
        )


def test_stateful_volumes():
    compose = load_compose()
    services = compose.get("services", {})
    stateful = ["victoriametrics", "alertmanager", "victorialogs", "tempo", "grafana"]
    for name in stateful:
        svc = services.get(name, {})
        volumes = svc.get("volumes", [])
        matched = False
        prefix_pattern = re.compile(
            r"(\$\{OBS_ROOT[^}]*\}|/opt/jammy-obs)/data/" + name
        )
        for vol in volumes:
            # Handle split on destination, accounting for ${OBS_ROOT:-/opt/...} colons
            src = (
                vol.rsplit(":", 1)[0] if isinstance(vol, str) else vol.get("source", "")
            )
            if prefix_pattern.search(src):
                matched = True
                break
        assert matched, (
            f"Service {name} missing bind mount under ${{OBS_ROOT:-/opt/jammy-obs}}/data/{name}"
        )


def test_internal_ports_loopback():
    assert HUB_DIR.exists(), f"Hub directory not found at {HUB_DIR}"
    # prometheus/targets lists remote scrape targets (Tailscale IP:port), not hub listeners.
    files_to_check = [
        f
        for f in list(HUB_DIR.rglob("*.yaml")) + list(HUB_DIR.rglob("*.yml"))
        if "targets" not in f.parts
    ]
    assert len(files_to_check) > 0, "No yaml files found in hub dir"

    full_text = "\n".join(f.read_text(encoding="utf-8") for f in files_to_check)
    internal_ports = ["3200", "9115", "9100", "8429", "8880", "12346"]

    # 1. Check for host:port format in texts (e.g. 127.0.0.1:9115)
    # 2. Check for yaml blocks with listen_address and listen_port
    for port in internal_ports:
        # direct pattern "IP:PORT"
        colon_matches = re.findall(r"(?<![\w.])([0-9.]+):" + port + r"\b", full_text)
        # config pattern "address: IP ... port: PORT"
        addr_port_matches = re.findall(
            r"listen_address:\s*([0-9.]+)\s*\n\s*[a-z_]*listen_port:\s*" + port,
            full_text,
        )
        all_matches = colon_matches + addr_port_matches
        assert all_matches, f"Port {port} not found in configs"
        for ip in all_matches:
            assert ip == "127.0.0.1", (
                f"Internal port {port} bound to {ip} instead of 127.0.0.1"
            )

    full_text = "\n".join(f.read_text(encoding="utf-8") for f in files_to_check)
    assert "127.0.0.1:9428" in full_text
    assert "100.81.193.75:9428" in full_text  # jammy-obs Tailscale IP


def test_no_ip_literals():
    assert HUB_DIR.exists(), f"Hub directory not found at {HUB_DIR}"
    files_to_check = [
        f
        for f in HUB_DIR.rglob("*")
        if f.is_file()
        and not f.name.startswith(".")
        and f.suffix in {".yaml", ".yml", ".json", ".sh", ".md"}
    ]
    assert len(files_to_check) > 0, "No files found to inspect in hub dir"

    # Tailscale addresses (100.64.0.0/10) are the intended scrape targets; any other literal is not.
    ipv4_pattern = re.compile(
        r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b)(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b"
    )
    for f in files_to_check:
        text = f.read_text(encoding="utf-8")
        matches = ipv4_pattern.findall(text)
        assert not matches, f"File {f} contains forbidden IP literals: {matches}"


def test_no_plaintext_secrets():
    compose = load_compose()
    for name, svc in compose.get("services", {}).items():
        env = svc.get("environment", {})
        if isinstance(env, list):
            env_dict = {}
            for item in env:
                if "=" in item:
                    k, v = item.split("=", 1)
                    env_dict[k] = v
            env = env_dict

        for k, v in env.items():
            if "PASSWORD" in k.upper() or "WEBHOOK" in k.upper():
                assert (
                    k.endswith(("__FILE", "_FILE"))
                    or "/secrets/" in str(v)
                    or "/run/secrets/" in str(v)
                ), f"Plaintext secret in service {name} env {k}={v}"


def test_blackbox_has_net_raw():
    compose = load_compose()
    services = compose.get("services", {})
    assert "blackbox" in services, "blackbox service missing from compose"

    bbox = services["blackbox"]
    assert bbox.get("user") == "0:0", (
        f"blackbox user should be '0:0', got {bbox.get('user')}"
    )
    cap_add = bbox.get("cap_add", [])
    assert "NET_RAW" in cap_add, (
        f"blackbox missing NET_RAW capability in cap_add: {cap_add}"
    )

    base_services = {
        name: svc
        for name, svc in services.items()
        if "profiles" not in svc and name != "blackbox"
    }
    for name, svc in base_services.items():
        user = str(svc.get("user", ""))
        if user:
            assert "1000" in user, f"Service {name} expected user 1000, got: {user}"
        caps = svc.get("cap_add", [])
        assert "NET_RAW" not in caps, f"Service {name} should not have NET_RAW cap_add"


def test_live_stack_has_victoriametrics_alerting_services():
    compose = load_compose()
    services = compose.get("services", {})
    assert "prometheus" not in services
    assert services["vmagent"]["command"][0] == "-promscrape.config=/etc/vmagent/scrape.yml"
    assert "-rule=/etc/vmalert/alerts/*.yml" in services["vmalert"]["command"]
    assert "../alerts:/etc/vmalert/alerts:ro" in services["vmalert"]["volumes"]
