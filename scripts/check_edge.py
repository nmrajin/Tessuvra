"""Exercise the shipped Nginx rules against the production SPA. Requires nginx on PATH."""
import gzip
import json
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

root = Path(__file__).resolve().parents[1]
build = root / "apps/web/build"
expected = json.loads((build / "security-headers.json").read_text())
with tempfile.TemporaryDirectory(prefix="tessuvra-edge-") as directory:
    temporary = Path(directory)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    rules = (root / "infra/nginx.conf").read_text()
    rules = rules.replace("listen 8080;", f"listen 127.0.0.1:{port};")
    rules = rules.replace("/usr/share/nginx/html", str(build / "client"))
    rules = rules.replace("/etc/nginx/erp-security-headers.conf", str(root / "infra/security-headers.conf"))
    rules = rules.replace("/etc/nginx/erp-csp.conf", str(build / "csp.conf"))
    rules = rules.replace("http://api:8000", "http://127.0.0.1:8000")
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
        print("Nginx shell CSP/security headers, immutable compressed assets and asset 404 pass.")
    finally:
        process.terminate()
        process.wait(timeout=10)
