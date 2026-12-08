#!/bin/sh
set -eu
PROMTOOL=${PROMTOOL:-promtool}
AMTOOL=${AMTOOL:-amtool}
VMALERT=${VMALERT:-vmalert}
cd "$(dirname "$0")"
"$PROMTOOL" check rules alerts/*.yml
"$PROMTOOL" test rules tests/rules.test.yml
"$VMALERT" -dryRun "-rule=alerts/*.yml" -datasource.url=http://127.0.0.1:1
"$AMTOOL" check-config hub/alertmanager/alertmanager.yml
"$AMTOOL" config routes test --config.file=hub/alertmanager/alertmanager.yml --verify.receivers=slack-jammy-alerts alertname=JetStreamNodesDegraded severity=warning area=jetstream site=jammy-a
"$AMTOOL" config routes test --config.file=hub/alertmanager/alertmanager.yml --verify.receivers=slack-jammy-alerts alertname=JetStreamNodesDegraded severity=warning area=jetstream site=jammy-b
"$AMTOOL" config routes test --config.file=hub/alertmanager/alertmanager.yml --verify.receivers=deadmans-switch alertname=Watchdog severity=critical area=db
"$AMTOOL" config routes test --config.file=hub/alertmanager/alertmanager.yml --verify.receivers=slack-jammy-alerts alertname=JetStreamRawBacklogHigh severity=warning area=jetstream site=jammy-a stream_name=raw-a1
python3 -m pytest -q tests/test_site_contract.py
