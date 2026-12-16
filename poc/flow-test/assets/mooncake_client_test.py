#!/usr/bin/env python3
"""Mooncake service-mode client for PoC data verification.

Usage inside a pod (sglang image):
  python3 mooncake_client_test.py put   [count] [size_kb]
  python3 mooncake_client_test.py verify [count] [size_kb]
"""
import os
import sys
import json
import hashlib
import random

MASTER_ADDR = os.environ.get("MASTER_ADDR", "s-mooncake-service-mooncake-master:50051")
METADATA_SERVER = os.environ.get("METADATA_SERVER", "http://s-mooncake-service-mooncake-master:8080/metadata")
PROTO = os.environ.get("PROTO", "tcp")
MANIFEST = "/tmp/mooncake-poc-manifest.json"


def new_store():
    from mooncake.store import MooncakeDistributedStore
    store = MooncakeDistributedStore()
    # client-only: no local segment (0, 0)
    import socket
    ip = socket.gethostbyname(socket.gethostname())
    store.setup(ip, METADATA_SERVER, 0, 64 * 1024 * 1024, PROTO, "", MASTER_ADDR)
    return store


def payload(i, size_kb):
    rng = random.Random(100000 + i)
    return bytes(rng.getrandbits(8) for _ in range(size_kb * 1024))


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "verify"
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 24
    size_kb = int(sys.argv[3]) if len(sys.argv) > 3 else 256
    keys = [f"poc/key-{i:04d}" for i in range(count)]
    store = new_store()

    if action == "put":
        manifest = {}
        for i, k in enumerate(keys):
            data = payload(i, size_kb)
            rc = store.put(k, data)
            if rc != 0:
                print(f"PUT_FAILED key={k} rc={rc}", flush=True)
                sys.exit(1)
            manifest[k] = {"index": i, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            print(f"PUT_OK key={k} size={len(data)}", flush=True)
        with open(MANIFEST, "w") as f:
            json.dump(manifest, f)
        print(f"PUT_DONE count={count} size_kb={size_kb}", flush=True)
    elif action == "verify":
        with open(MANIFEST) as f:
            manifest = json.load(f)
        ok = 0
        for k, meta in manifest.items():
            try:
                data = store.get(k)
            except Exception as e:
                print(f"GET_ERROR key={k} err={e}", flush=True)
                continue
            if data is None:
                print(f"GET_MISS key={k}", flush=True)
                continue
            digest = hashlib.sha256(bytes(data)).hexdigest()
            if digest == meta["sha256"] and len(data) == meta["size"]:
                ok += 1
                print(f"GET_OK key={k} size={len(data)}", flush=True)
            else:
                print(f"GET_MISMATCH key={k} size={len(data)} expected={meta['size']}", flush=True)
        print(f"VERIFY_DONE total={len(manifest)} ok={ok}", flush=True)
        sys.exit(0 if ok == len(manifest) else 1)
    else:
        print(f"unknown action: {action}")
        sys.exit(2)


if __name__ == "__main__":
    main()
