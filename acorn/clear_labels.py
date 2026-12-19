"""Optional display metadata for the CLI. Never use a label to select funds."""

import json
from urllib.parse import urlsplit

import httpx


def _keysets(mint):
    try:
        url = urlsplit(mint)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            return []
        with httpx.stream(
            "GET",
            mint.rstrip("/") + "/v1/keysets",
            timeout=3,
            follow_redirects=False,
            trust_env=False,
        ) as response:
            if response.status_code != 200:
                return []
            data = bytearray()
            for chunk in response.iter_bytes(8192):
                data.extend(chunk)
                if len(data) > 262144:
                    return []
        payload = json.loads(data)
        rows = payload.get("keysets") if isinstance(payload, dict) else None
        return rows if isinstance(rows, list) else []
    except (ValueError, RecursionError, httpx.HTTPError, httpx.InvalidURL):
        return []


def add_friendly_names(balances):
    cache = {}
    for balance in balances:
        mint = balance["mint"]
        if mint not in cache:
            cache[mint] = _keysets(mint)
        labels = set()
        for key in balance.get("keysets") or []:
            matches = [
                row
                for row in cache[mint]
                if isinstance(row, dict)
                and row.get("unit") == balance["unit"]
                and row.get("id") == key["keyset"]
            ]
            if len(matches) != 1:
                break
            for field in ("friendly_name", "friendly_alias", "friendly_unit_alias"):
                name = matches[0].get(field)
                if (
                    isinstance(name, str)
                    and name.isprintable()
                    and 0 < len(name.strip()) <= 120
                ):
                    labels.add(name.strip())
                    break
            else:
                break
        else:
            if len(labels) == 1:
                balance["friendly_name"] = labels.pop()
