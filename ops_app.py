"""Run the maintenance operations desk on this machine."""
import argparse
import csv
from functools import partial
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
from threading import Timer
from urllib.parse import parse_qs, urlsplit
import webbrowser

from app import LocalHandler, _safe_csv
from ops_engine import OpsEngine

HERE = Path(__file__).resolve().parent
STATIC = {
    "/": ("ops.html", "text/html; charset=utf-8"),
    "/ops": ("ops.html", "text/html; charset=utf-8"),
    "/ops.css": ("ops.css", "text/css; charset=utf-8"),
    "/ops.js": ("ops.js", "text/javascript; charset=utf-8"),
}
MAX_BODY = 1024 * 1024


def audit_csv(state):
    sink = io.StringIO(newline="")
    writer = csv.writer(sink)
    writer.writerow(("at", "action", "order_id", "reason", "provider", "candidate", "policy_version"))
    orders = {order["id"]: order for order in state["orders"]}
    for entry in reversed(state["audit"]):
        for order_id in entry.get("ids") or [entry.get("id", "")]:
            provider = entry.get("provider", "")
            if entry.get("action") == "dispatch":
                provider = (orders.get(order_id, {}).get("review") or {}).get("provider", provider)
            row = (entry.get("at", ""), entry.get("action", ""), order_id, entry.get("reason", ""),
                   provider, entry.get("candidate", ""), entry.get("policy_version", ""))
            writer.writerow([_safe_csv(value) for value in row])
    return sink.getvalue().encode("utf-8-sig")


class OpsHandler(LocalHandler):
    def __init__(self, *args, engine, **kwargs):
        self.engine = engine
        super().__init__(*args, **kwargs)

    def do_GET(self):
        if not self.local_request():
            return
        url = urlsplit(self.path)
        try:
            if url.path in STATIC:
                filename, media = STATIC[url.path]
                static = HERE / "static" / filename
                if static.is_file():
                    self.send_data(static.read_bytes(), media)
                else:
                    self.send_json({"error": "File not found."}, 404)
            elif url.path == "/api/ops/state":
                self.send_json(self.engine.state())
            elif url.path == "/api/ops/fixtures":
                kind = parse_qs(url.query).get("kind", [""])[0]
                if kind not in ("sap", "crm"):
                    raise ValueError("Choose a SAP or CRM sample.")
                self.send_data(self.engine.fixture(kind), "text/csv; charset=utf-8",
                               attachment=f"df94-synthetic-{kind}.csv")
            elif url.path == "/api/ops/export":
                self.send_data(audit_csv(self.engine.state()), "text/csv; charset=utf-8",
                               attachment="df94-decisions.csv")
            else:
                self.send_json({"error": "Not found."}, 404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)

    def do_POST(self):
        if not self.local_request(write=True):
            return
        try:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Send a JSON request.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("Request exceeds the 1 MB limit or has an empty body.")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("Send a JSON object.")
            route = self.path
            if route == "/api/ops/sample":
                result = self.engine.load_sample()
            elif route == "/api/ops/import":
                fields = [body.get(key) for key in ("kind", "name", "text")]
                if any(not isinstance(value, str) for value in fields):
                    raise ValueError("Choose a source format and a UTF-8 CSV file.")
                result = self.engine.import_csv(*fields)
            elif route in ("/api/ops/run", "/api/ops/action"):
                revision = body.get("revision")
                if type(revision) is not int:
                    raise ValueError("Refresh the desk before applying changes.")
                if route == "/api/ops/run":
                    result = self.engine.run(revision)
                else:
                    ids = body.get("ids")
                    fields = [body.get(key, "") for key in ("action", "reason", "provider", "candidate")]
                    if (not isinstance(ids, list) or not ids or len(ids) > 1000
                            or any(not isinstance(i, str) for i in ids)
                            or any(not isinstance(value, str) for value in fields)):
                        raise ValueError("Choose valid orders and an action.")
                    result = self.engine.act(fields[0], ids, revision, *fields[1:])
            else:
                self.send_json({"error": "Not found."}, 404)
                return
            self.send_json(result)
        except (ValueError, UnicodeError) as exc:
            self.send_json({"error": str(exc)}, 400)


def server(database, port=0):
    return ThreadingHTTPServer(("127.0.0.1", port), partial(OpsHandler, engine=OpsEngine(database)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8775)
    parser.add_argument("--database", type=Path, default=HERE / "operations.sqlite")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    with server(args.database, args.port) as httpd:
        url = f"http://127.0.0.1:{httpd.server_port}/ops"
        print(f"Maintenance Intelligence: {url}", flush=True)
        if not args.no_browser:
            timer = Timer(0.15, webbrowser.open_new_tab, [url])
            timer.daemon = True
            timer.start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
