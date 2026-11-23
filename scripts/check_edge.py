"""Exercise the shipped Nginx rules against the production SPA. Requires nginx on PATH."""
import gzip
import json
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

root = Path(__file__).resolve().parents[1]
build = root / "apps/web/build"
expected = json.loads((build / "security-headers.json").read_text())
class ReadinessUpstream(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/ready/":
            self.send_error(404)
            return
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b'{"status":"unavailable"}')

    def log_message(self, *args):
        pass


with (
    tempfile.TemporaryDirectory(prefix="tessuvra-edge-") as directory,
    ThreadingHTTPServer(("127.0.0.1", 0), ReadinessUpstream) as upstream,
):
    upstream_thread = Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()
    temporary = Path(directory)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    rules = (root / "infra/nginx.conf").read_text()
    rules = rules.replace("include /etc/nginx/erp-listener.conf;", f"listen 127.0.0.1:{port};")
    rules = rules.replace("/usr/share/nginx/html", str(build / "client"))
    rules = rules.replace("/etc/nginx/erp-security-headers.conf", str(root / "infra/security-headers.conf"))
    rules = rules.replace("/etc/nginx/erp-csp.conf", str(build / "csp.conf"))
    rules = rules.replace("http://api:8000", f"http://127.0.0.1:{upstream.server_port}")
    config = temporary / "nginx.conf"
    config.write_text(f"pid {temporary}/nginx.pid;\nerror_log stderr;\nevents {{}}\nhttp {{\ninclude /etc/nginx/mime.types;\naccess_log off;\n{rules}\n}}\n")
    subprocess.run(["nginx", "-t", "-c", str(config), "-p", directory], check=True)
    process = subprocess.Popen(["nginx", "-c", str(config), "-p", directory, "-g", "daemon off;"])
    try:
        url = f"http://127.0.0.1:{port}"
        for attempt in range(50):
            try:
                response = urllib.request.urlopen(url + "/login", timeout=2)
                break
            except urllib.error.URLError:
                time.sleep(.1)
        else:
            raise RuntimeError("Nginx did not become ready")
        assert response.status == 200
        assert response.headers["Content-Security-Policy"] == expected["Content-Security-Policy"]
        assert response.headers["Cache-Control"] == "no-store"
        for key in ["X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy", "Permissions-Policy"]:
            assert response.headers[key] == expected[key], (key, response.headers[key])
        assert "nginx/" not in response.headers["Server"]
        asset = max((build / "client/assets").glob("*.js"), key=lambda file: file.stat().st_size)
        request = urllib.request.Request(url + "/assets/" + asset.name, headers={"Accept-Encoding": "gzip"})
        asset_response = urllib.request.urlopen(request)
        assert "immutable" in asset_response.headers["Cache-Control"]
        assert asset_response.headers["Content-Encoding"] == "gzip"
        assert gzip.decompress(asset_response.read()) == asset.read_bytes()
        try:
            urllib.request.urlopen(url + "/assets/missing.js")
            raise AssertionError("Missing assets must return 404")
        except urllib.error.HTTPError as error:
            assert error.code == 404
            assert "immutable" not in error.headers.get("Cache-Control", "")
        try:
            urllib.request.urlopen(url + "/ready/", timeout=2)
            raise AssertionError("The upstream readiness failure must be forwarded")
        except urllib.error.HTTPError as error:
            assert error.code == 503
            assert error.headers["Cache-Control"] == "no-store"
            assert json.load(error) == {"status": "unavailable"}
        print("Nginx shell security headers, assets and readiness proxy checks passed.")
    finally:
        process.terminate()
        process.wait(timeout=10)
        upstream.shutdown()
        upstream_thread.join(timeout=2)
