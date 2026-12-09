#!/usr/bin/env python3
"""Minimal collection server: stores every report POSTed by hwdiag into ./reports/ and lists them on GET.
Usage: python3 server.py [port]   (then set SERVER_URL=http://<this-host>:<port>/ in hwdiag.conf)"""
import json, os, sys, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")
os.makedirs(D, exist_ok=True)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        r = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        p = os.path.join(D, f"{r.get('device_id', 'unknown')}_{datetime.datetime.now():%Y%m%d-%H%M%S}.json")
        with open(p, "w") as f:
            json.dump(r, f, indent=2)
        print(f"{r.get('device_id')}  {r['system'].get('product')}  ->  {r.get('overall')}")
        self.send_response(201)
        self.end_headers()

    def do_GET(self):
        rows = [json.load(open(os.path.join(D, f))) for f in sorted(os.listdir(D)) if f.endswith(".json")]
        body = "\n".join(f"{x['timestamp']}  {x['device_id']:<20} {str(x['system']['product']):<40} {x['overall']}" for x in rows)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write((body or "no reports yet").encode())


HTTPServer(("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), Handler).serve_forever()
