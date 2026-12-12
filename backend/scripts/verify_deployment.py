"""Validate the running container, filling only a missing managed fallback key."""
from __future__ import annotations

import json
import os
import sys
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

INTERNAL_URL = "http://api:8000"


def _request(path: str, body: dict | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    base = "http://127.0.0.1:8666/api/"
    client = build_opener(ProxyHandler({}), HTTPCookieProcessor())
    token = os.environ.get("VIDHARBOR_TOKEN", "").strip()
    if token and path != "health":
        # Session exchange also covers non-ASCII tokens that do not fit HTTP headers.
        login = Request(base + "auth/session", headers=headers, data=json.dumps({"token": token}).encode())
        with client.open(login, timeout=10) as response:
            if not json.load(response).get("authenticated"):
                raise RuntimeError("VidHarbor rejected the deployment session.")
    request = Request(
        base + path,
        headers=headers,
        data=json.dumps(body).encode() if body is not None else None,
        method="PUT" if body is not None else "GET",
    )
    with client.open(request, timeout=10) as response:
        return json.load(response)


def verify(version: str, mode: str, auto_key: str = "") -> None:
    health = _request("health")
    if health.get("ok") is not True or health.get("version") != version:
        raise RuntimeError(f"VidHarbor is unhealthy or does not match local version {version}.")
    if mode == "standalone":
        return
    fallback = _request("settings")["settings"]["evil0ctal"]
    if not fallback["enabled"]:
        return
    expected = os.environ["VIDHARBOR_EVIL0CTAL__BASE_URL"].rstrip("/")
    if fallback["base_url"].rstrip("/") != expected:
        # Old deployments may have stored the internal URL in the DB. Its origin
        # is unknowable, so do not silently replace it or forward a generated key.
        raise RuntimeError("Evil0ctal URL differs from Compose. Review the Web override in Settings.")
    if mode == "managed" and expected == INTERNAL_URL and not fallback["api_key_set"]:
        if not auto_key:
            raise RuntimeError("Managed Evil0ctal has no API key. Configure it in Settings and retry.")
        saved = _request("settings", {"evil0ctal": {"api_key": auto_key}})
        if not saved["settings"]["evil0ctal"]["api_key_set"]:
            raise RuntimeError("Managed Evil0ctal API key was not saved.")


if __name__ == "__main__":
    try:
        verify(sys.argv[1], sys.argv[2], sys.stdin.readline().strip())
    except RuntimeError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(f"VidHarbor deployment check failed ({type(exc).__name__}). Inspect container logs.")
