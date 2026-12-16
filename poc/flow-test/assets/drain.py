#!/usr/bin/env python3
"""Drain one store's segments to target stores via Master admin HTTP API.

Usage (run inside the mooncake-client pod):
  python3 drain.py <source_pod_ip> [target_pod_ip ...]
"""
import json
import sys
import time
import urllib.request
import urllib.parse

BASE = "http://s-mooncake-service-mooncake-master:9003"


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=15) as r:
        return json.load(r)


def post_json(path, obj):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(obj).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def all_segments():
    return get("/get_segments_detail")["segments"]


def seg_status(name):
    q = "/api/v1/segments/status?" + urllib.parse.urlencode({"segment": name})
    return get(q)


def main():
    src_ip = sys.argv[1]
    target_ips = sys.argv[2:]
    segs = all_segments()
    src = [s["segment_name"] for s in segs if s["segment_name"].startswith(src_ip + ":")]
    targets = [
        s["segment_name"]
        for s in segs
        if any(s["segment_name"].startswith(t + ":") for t in target_ips)
    ]
    if not src:
        print("ERROR: no segment found for", src_ip)
        sys.exit(2)
    if not targets:
        print("ERROR: no target segments for", target_ips)
        sys.exit(2)
    print("source segments:", src)
    print("target segments:", targets)

    print("== status before ==")
    for n in src:
        print(seg_status(n))

    print("== create drain job ==")
    resp = post_json(
        "/api/v1/drain_jobs",
        {"segments": src, "target_segments": targets, "max_concurrency": 4},
    )
    print(json.dumps(resp))
    job_id = resp["job_id"]

    final = None
    for i in range(200):
        time.sleep(3)
        q = "/api/v1/drain_jobs/query?" + urllib.parse.urlencode({"job_id": job_id})
        st = get(q)
        status = st.get("status_name") or st.get("status") or st.get("state")
        print(f"[poll {i}] {json.dumps(st)}")
        if status == "SUCCEEDED":
            final = st
            break
        if status in ("FAILED", "CANCELED"):
            sys.exit(1)
    if final is None:
        print("ERROR: drain job did not finish in time")
        sys.exit(1)

    print("== status after ==")
    for n in src:
        print(seg_status(n))

    print("== final segments ==")
    for s in all_segments():
        print(
            s["segment_name"],
            "status=" + str(s["status"]),
            "used=" + str(s["allocator_used_bytes"]),
            "capacity=" + str(s["allocator_capacity_bytes"]),
        )


if __name__ == "__main__":
    main()
