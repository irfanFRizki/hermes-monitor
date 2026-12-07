#!/usr/bin/env python3
"""Statistik Raspberry Pi (read-only) untuk Hermes Monitor. Hanya pustaka standar."""
import argparse
import hmac
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def read(path):
    with open(path) as f:
        return f.read()


def cpu_times():
    v = [int(x) for x in read("/proc/stat").split("\n", 1)[0].split()[1:9]]
    return sum(v), v[3] + v[4]  # total, idle + iowait


def cpu_pct():
    t1, i1 = cpu_times()
    time.sleep(0.25)
    t2, i2 = cpu_times()
    return round(100 * (1 - (i2 - i1) / (t2 - t1)), 1) if t2 > t1 else 0.0


def stats(disk):
    mem = {}
    for line in read("/proc/meminfo").splitlines():
        key, val = line.split(":", 1)
        mem[key] = int(val.split()[0]) * 1024
    try:
        temp = int(read("/sys/class/thermal/thermal_zone0/temp")) / 1000
    except (OSError, ValueError):
        temp = None
    fs = os.statvfs(disk)
    return {
        "temp_c": temp,
        "cpu_pct": cpu_pct(),
        "mem_total": mem["MemTotal"],
        "mem_used": mem["MemTotal"] - mem.get("MemAvailable", mem["MemFree"]),
        "disk_total": fs.f_blocks * fs.f_frsize,
        "disk_used": (fs.f_blocks - fs.f_bfree) * fs.f_frsize,
        "uptime_s": int(float(read("/proc/uptime").split()[0])),
        "load1": float(read("/proc/loadavg").split()[0]),
    }


def make_handler(key, disk):
    expected = ("Bearer " + key).encode()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def reply(self, code, body=None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, CF-Access-Client-Id, CF-Access-Client-Secret")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):
            self.reply(204)

        def do_GET(self):
            auth = self.headers.get("Authorization", "").encode("latin-1", "replace")
            if not hmac.compare_digest(auth, expected):
                return self.reply(401, {"error": "unauthorized"})
            if self.path != "/stats":
                return self.reply(404, {"error": "not found"})
            self.reply(200, stats(disk))

        def log_message(self, *args):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8800)
    ap.add_argument("--key-file", default="/etc/hm-stats.key")
    ap.add_argument("--disk", default="/")
    args = ap.parse_args()
    key = read(args.key_file).strip()
    if len(key) < 16:
        raise SystemExit("Key minimal 16 karakter: " + args.key_file)
    ThreadingHTTPServer((args.host, args.port), make_handler(key, args.disk)).serve_forever()


if __name__ == "__main__":
    main()
