"""Check the real import, dispatch and review HTTP path."""
from contextlib import contextmanager
import csv
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ops_app import server


@contextmanager
def running(database):
    with server(database) as app:
        thread = Thread(target=app.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{app.server_port}"
        finally:
            app.shutdown()
            thread.join(5)


def request(base, route, body=None):
    url = base + "/api/ops/" + route
    if body is not None:
        url = Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", "Origin": base})
    with urlopen(url, timeout=10) as result:
        return result.read()


def mutation(base, route, body=None):
    return json.loads(request(base, route, body))


class OperationsHTTP(unittest.TestCase):
    def test_two_files_feed_live_planning_and_a_persistent_dispatch_log(self):
        with TemporaryDirectory() as temp:
            database = Path(temp) / "operations.sqlite"
            with running(database) as base:
                self.assertEqual([], mutation(base, "state")["orders"])
                for kind in ("sap", "crm"):
                    file = request(base, f"fixtures?kind={kind}").decode("utf-8-sig")
                    imported = mutation(base, "import", {"kind": kind, "name": kind + ".csv", "text": file})
                self.assertEqual({"sap", "crm"}, {item["kind"] for item in imported["sources"]})
                self.assertTrue(all(order["status"] == "new" for order in imported["orders"]))
                planned = mutation(base, "run", {"revision": imported["revision"]})
                self.assertTrue(any(item["entities"] for item in planned["orders"]))
                eligible = [item["id"] for item in planned["orders"] if item["status"] == "ready"]
                self.assertGreaterEqual(len(eligible), 2)
                urgent = next(item for item in planned["orders"] if item["priority"] == "P1")
                self.assertIsNone(urgent["provider"] or None)
                with self.assertRaises(HTTPError) as refused:
                    mutation(base, "action", {"action": "dispatch", "ids": [eligible[0], urgent["id"]],
                                              "revision": planned["revision"]})
                self.assertEqual(400, refused.exception.code)
                refused.exception.close()
                self.assertEqual(planned["revision"], mutation(base, "state")["revision"])
                saved = mutation(base, "action", {"action": "dispatch", "ids": eligible[:2],
                                                  "revision": planned["revision"]})
                for order in saved["orders"]:
                    if order["id"] in eligible[:2]:
                        self.assertEqual("dispatched", order["status"])
                exported = csv.DictReader(io.StringIO(request(base, "export").decode("utf-8-sig")))
                self.assertTrue(set(eligible[:2]) <= {row["order_id"] for row in exported})
            with running(database) as base:
                recovered = mutation(base, "state")
                self.assertEqual(saved["revision"], recovered["revision"])
                self.assertEqual(saved["orders"], recovered["orders"])


if __name__ == "__main__":
    unittest.main()
