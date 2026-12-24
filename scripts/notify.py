"""Tiny alert sink for media_health.py.

ALERT_WEBHOOK_URL (the environment first, then the settings file) is a JSON webhook that accepts
{"text": "..."} (Slack, Discord, Mattermost, etc.). With no URL it prints the alert to stdout.
"""
from __future__ import annotations

import json
import os
import urllib.request

import settings


def send(text: str) -> None:
    url = os.environ.get("ALERT_WEBHOOK_URL") or settings.get("ALERT_WEBHOOK_URL")
    if not url:
        print(text, flush=True)
        return
    body = json.dumps({"text": text}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()
