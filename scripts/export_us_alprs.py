"""US ALPR Export Script (Overpass  JSON)

Manually runnable script that queries Overpass for OSM nodes tagged as ALPR
surveillance cameras, restricted to the United States, and writes a deterministic
JSON array to disk.

Usage:
  python scripts/export_us_alprs.py

Optional flags:
  --out data/us-alpr-nodes.json
  --endpoint https://overpass-api.de/api/interpreter
  --timeout 300
  --retries 5
  --sleep 5
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests


WHITELISTED_TAGS = {
    "operator",
    "manufacturer",
    "direction",
    "brand",
    "camera:direction",
    "surveillance:brand",
    "surveillance:operator",
    "surveillance:manufacturer",
}


DEFAULT_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.nchc.org.tw/api/interpreter",
]


USER_AGENT = "deflock-export/1.0 (contact: you@example.com)"


def build_query(us_only: bool = True, overpass_timeout_s: int = 180) -> str:
    # Build the query string using the exact structure from the spec.
    # The spec defaults to 180, but allows raising this when Overpass is under load.
    if overpass_timeout_s < 1:
        raise ValueError("overpass_timeout_s must be >= 1")

    if us_only:
        return (
            f"[out:json][timeout:{int(overpass_timeout_s)}];\n"
            'area["ISO3166-1"="US"]->.searchArea;\n'
            'node["man_made"="surveillance"]["surveillance:type"="ALPR"](area.searchArea);\n'
            "out body;\n"
        )

    return (
        f"[out:json][timeout:{int(overpass_timeout_s)}];\n"
        'node["man_made"="surveillance"]["surveillance:type"="ALPR"];\n'
        "out body;\n"
    )


def _sleep_backoff(base_sleep_s: float, attempt_index: int) -> None:
    # attempt_index: 1..N
    delay = base_sleep_s * (2 ** (attempt_index - 1))
    time.sleep(delay)


def fetch_overpass(
    query: str,
    endpoint: Optional[str],
    timeout_s: int,
    retries: int,
    sleep_s: float,
) -> Dict[str, Any]:
    """Fetch Overpass JSON with retries.

    If `endpoint` is None, cycles through DEFAULT_ENDPOINTS on each attempt.
    """

    if retries < 1:
        raise ValueError("retries must be >= 1")

    endpoints = [endpoint] if endpoint else list(DEFAULT_ENDPOINTS)
    if not endpoints:
        raise ValueError("No Overpass endpoints configured")

    last_err: Optional[BaseException] = None

    for attempt in range(1, retries + 1):
        # Rotate endpoints so successive attempts spread load.
        ep = endpoints[(attempt - 1) % len(endpoints)]
        try:
            res = requests.get(
                ep,
                params={"data": query},
                headers={
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                },
                timeout=timeout_s,
            )

            if res.status_code != 200:
                raise RuntimeError(f"Overpass HTTP {res.status_code}: {res.text[:400]}")

            data = res.json()
            if not isinstance(data, dict):
                raise RuntimeError("Overpass response was not a JSON object")
            if "elements" not in data:
                raise RuntimeError(
                    "Overpass JSON missing 'elements'. "
                    "Response keys: " + ", ".join(sorted(data.keys()))
                )
            return data

        except (requests.Timeout, requests.ConnectionError, ValueError, RuntimeError) as e:
            last_err = e
            if attempt >= retries:
                break
            _sleep_backoff(sleep_s, attempt)

    raise RuntimeError(f"Overpass fetch failed after {retries} attempts") from last_err


def normalize(elements: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    nodes: List[Dict[str, Any]] = []

    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("type") != "node":
            continue

        node_id = el.get("id")
        lat = el.get("lat")
        lon = el.get("lon")
        if node_id is None or lat is None or lon is None:
            continue

        try:
            node_id_i = int(node_id)
            lat_f = float(lat)
            lon_f = float(lon)
        except (TypeError, ValueError):
            continue

        tags_in = el.get("tags")
        if not isinstance(tags_in, dict):
            tags_in = {}
        tags_out = {k: tags_in[k] for k in tags_in.keys() if k in WHITELISTED_TAGS}

        nodes.append({"id": node_id_i, "lat": lat_f, "lon": lon_f, "tags": tags_out})

    nodes.sort(key=lambda n: n["id"])
    return nodes


def _bounds(nodes: List[Dict[str, Any]]) -> Optional[Tuple[float, float, float, float]]:
    if not nodes:
        return None

    min_lat = min(n["lat"] for n in nodes)
    max_lat = max(n["lat"] for n in nodes)
    min_lon = min(n["lon"] for n in nodes)
    max_lon = max(n["lon"] for n in nodes)
    return (min_lat, max_lat, min_lon, max_lon)


def _format_mb(bytes_count: int) -> str:
    return f"{bytes_count / (1024 * 1024):.2f} MB"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Export US ALPR nodes from Overpass to JSON")
    parser.add_argument("--out", default="data/us-alpr-nodes.json")
    parser.add_argument("--endpoint", default=None)
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Overpass QL [timeout:*] in seconds; also used as the HTTP timeout.",
    )
    parser.add_argument("--retries", type=int, default=5)
    parser.add_argument("--sleep", type=float, default=5.0)
    args = parser.parse_args(argv)

    query = build_query(us_only=True, overpass_timeout_s=args.timeout)
    data = fetch_overpass(
        query=query,
        endpoint=args.endpoint,
        timeout_s=args.timeout,
        retries=args.retries,
        sleep_s=args.sleep,
    )

    elements = data.get("elements")
    if not isinstance(elements, list):
        raise RuntimeError("Overpass JSON 'elements' was not a list")

    nodes = normalize(elements)

    out_path = args.out
    out_dir = os.path.dirname(out_path) or "."
    os.makedirs(out_dir, exist_ok=True)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(nodes, f, indent=2, sort_keys=True)
        f.write("\n")

    b = _bounds(nodes)
    size_bytes = os.path.getsize(out_path)

    print(f"Wrote: {out_path}")
    print(f"Total nodes: {len(nodes)}")
    if b:
        min_lat, max_lat, min_lon, max_lon = b
        print(f"Lat range: {min_lat:.6f} .. {max_lat:.6f}")
        print(f"Lon range: {min_lon:.6f} .. {max_lon:.6f}")
    print(f"File size: {_format_mb(size_bytes)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

