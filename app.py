"""Local-only review desk with an append-only decision log."""

import argparse
from contextlib import closing
import csv
from dataclasses import asdict
from datetime import datetime, timezone
from functools import partial
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from time import perf_counter
from urllib.parse import parse_qs, urlsplit

from dispatch import (
    BASELINE, MAX_HISTORY_DAYS, MAX_RADIUS, SITES, Policy, load_site, ranked, site_fingerprint,
)
from df94_workbench import DispatchError, DispatchTrial

HERE = Path(__file__).resolve().parent
MODES = ("assisted", "baseline")
ACTIONS = {"link", "separate", "escalate"}
EXPORT_FIELDS = (
    "record_id", "logged_at", "dataset", "snapshot_sha256", "mode", "cursor",
    "case_id", "case_arrival", "action", "candidate_id", "reason", "elapsed_ms",
    "shown_candidates", "policy",
)
APP_SQL = """
CREATE TABLE IF NOT EXISTS reviews (
    record_id INTEGER PRIMARY KEY,
    logged_at TEXT NOT NULL,
    dataset TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    mode TEXT NOT NULL,
    cursor INTEGER NOT NULL,
    case_id TEXT NOT NULL,
    case_arrival TEXT NOT NULL,
    action TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    elapsed_ms INTEGER NOT NULL,
    shown_candidates TEXT NOT NULL,
    policy TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS per_case
ON reviews (dataset, snapshot_sha256, mode, case_id, record_id DESC);
"""


class BadRequest(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise BadRequest(message)


def _safe_csv(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _profiles(profile_file):
    if not profile_file or not profile_file.is_file():
        return {}
    try:
        profiles = json.loads(profile_file.read_text(encoding="utf-8"))["datasets"]
        return profiles if isinstance(profiles, dict) else {}
    except (KeyError, OSError, TypeError, ValueError):
        return {}


def _matched_policy(contract, index):
    fallback = BASELINE, "Référence 100 m. Aucun profil valide ne correspond à cet export."
    if not isinstance(contract, dict) or contract.get("snapshot_sha256") != index.digest \
            or contract.get("site_sha256") != site_fingerprint(index.site):
        return fallback
    try:
        policy = Policy(**contract["chosen"])
        reason = contract["activation_reason"]
    except (KeyError, TypeError):
        return fallback
    fields = ((policy.radius, 0, MAX_RADIUS), (policy.limit, 1, 3),
              (policy.age_weight, -100, 100), (policy.lookback_days, 1, MAX_HISTORY_DAYS))
    flags = (policy.use_location, policy.only_location, policy.require_baseline_trigger)
    bonus_ok = policy.location_bonus is None or (
        type(policy.location_bonus) is int and 0 <= policy.location_bonus <= MAX_RADIUS
    )
    if not all(type(v) is int and lo <= v <= hi for v, lo, hi in fields) \
            or not all(type(flag) is bool for flag in flags) or not bonus_ok \
            or not isinstance(reason, str):
        return fallback
    return policy, reason


class Workbench:
    def __init__(self, data_dir, database, profile_file=None):
        self.database = Path(database)
        self.indexes = {}
        self.cases = {}
        self.cursors = {}
        self.profiles = {}
        profiles = _profiles(profile_file)
        for name in SITES:
            if not (data_dir / f"{name}.csv").is_file():
                continue
            index = load_site(data_dir, name)
            self.indexes[name] = index
            self.cases[name] = index.test_rows()
            self.cursors[name] = {q.id: i for i, q in enumerate(self.cases[name])}
            self.profiles[name] = _matched_policy(profiles.get(name), index)
        if not self.indexes:
            raise ValueError("Aucun CSV opérationnel dans le dossier de données")
        with closing(self.connect()) as db, db:
            db.executescript(APP_SQL)

    def connect(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def datasets(self):
        return [
            {"id": name, "label": index.site.label, "total": len(self.cases[name])}
            for name, index in self.indexes.items()
        ]

    def resolve(self, dataset, mode, cursor, case_id=None):
        require(isinstance(dataset, str) and dataset in self.indexes, "Jeu de données inconnu.")
        require(isinstance(mode, str) and mode in MODES, "Mode inconnu.")
        if case_id is not None:
            require(isinstance(case_id, str) and case_id in self.cursors[dataset],
                    "Signalement absent de cette file.")
            cursor = self.cursors[dataset][case_id]
        require(type(cursor) is int and 0 <= cursor < len(self.cases[dataset]),
                "Position hors de la file.")
        row = self.cases[dataset][cursor]
        index = self.indexes[dataset]
        policy = BASELINE if mode == "baseline" else self.profiles[dataset][0]
        picks = ranked(index.candidates(row, lookback_days=policy.lookback_days), policy)
        return index, row, picks, cursor, policy

    def _last_review(self, dataset, digest, mode, case_id):
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT record_id, logged_at, action, candidate_id, reason, elapsed_ms
                FROM reviews WHERE dataset=? AND snapshot_sha256=? AND mode=? AND case_id=?
                ORDER BY record_id DESC LIMIT 1""", (dataset, digest, mode, case_id)
            ).fetchone()
        return dict(row) if row else None

    def view(self, dataset, mode, cursor, case_id=None):
        started = perf_counter()
        index, row, picks, cursor, policy = self.resolve(dataset, mode, cursor, case_id)
        return {
            "dataset": dataset, "mode": mode, "cursor": cursor, "total": len(self.cases[dataset]),
            "case": row.public(), "candidates": [x.public() for x in picks],
            "review": self._last_review(dataset, index.digest, mode, row.id),
            "policy": asdict(policy),
            "activation_note": ("Comparateur : distance à 100 m, jusqu’à trois dossiers."
                                if mode == "baseline" else self.profiles[dataset][1]),
            "lookup_ms": round(1_000 * (perf_counter() - started), 2),
        }

    @staticmethod
    def _manual_candidate(index, row, ident):
        candidate = index.by_id.get(ident) if isinstance(ident, str) else None
        require(candidate is not None and candidate.category == row.category
                and candidate.timestamp < row.timestamp and not index.closed_at_arrival(candidate, row),
                "Le dossier doit être antérieur, de même catégorie et encore ouvert dans le rejeu.")
        return {**candidate.public(), "distance_m": None,
                "reasons": ["Recherche manuelle par identifiant"]}

    def candidate(self, dataset, mode, cursor, ident):
        index, row, _, _, _ = self.resolve(dataset, mode, cursor)
        return {"candidate": self._manual_candidate(index, row, ident)}

    def review(self, submission):
        require(isinstance(submission, dict), "Le corps de la demande doit être un objet.")
        dataset, mode, cursor = (submission.get(x) for x in ("dataset", "mode", "cursor"))
        index, row, picks, cursor, policy = self.resolve(dataset, mode, cursor)
        require(submission.get("case_id") == row.id, "La file a changé, rechargez le signalement.")
        action = submission.get("action")
        reason = submission.get("reason", "")
        candidate_id = submission.get("candidate_id") or ""
        manual = submission.get("manual_candidate", False)
        elapsed_ms = submission.get("elapsed_ms")
        require(isinstance(action, str) and action in ACTIONS, "Décision inconnue.")
        require(isinstance(reason, str) and len(reason) <= 500, "Motif limité à 500 caractères.")
        require(isinstance(candidate_id, str), "Candidat invalide.")
        require(type(manual) is bool and (not manual or action == "link"), "Source de décision invalide.")
        require(type(elapsed_ms) is int and 0 <= elapsed_ms <= 8 * 3600 * 1000, "Durée invalide.")
        manual_evidence = None
        if manual:
            require(bool(reason.strip()), "Motivez la correction manuelle.")
            manual_evidence = self._manual_candidate(index, row, candidate_id)
        elif action == "link":
            require(candidate_id in {x.report.id for x in picks}, "Sélectionnez un candidat affiché.")
        else:
            require(not candidate_id, "Le candidat ne s’applique qu’à une décision de lien.")
            require(bool(reason.strip()), "Renseignez le motif de la décision.")
        logged_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        policy_label = json.dumps(asdict(policy), separators=(",", ":"))
        evidence = [{**candidate.public(), "source": "proposed"} for candidate in picks]
        if manual_evidence is not None:
            evidence.append({**manual_evidence, "source": "manual_lookup"})
        values = (logged_at, dataset, index.digest, mode, cursor, row.id, row.when.isoformat(),
                  action, candidate_id, reason.strip(), elapsed_ms,
                  json.dumps([{"id": item["id"], "distance_m": item["distance_m"],
                               "reasons": item["reasons"], "source": item["source"]} for item in evidence],
                             ensure_ascii=False, separators=(",", ":")), policy_label)
        with closing(self.connect()) as db, db:
            record = db.execute(
                f"INSERT INTO reviews ({','.join(EXPORT_FIELDS[1:])}) "
                f"VALUES ({','.join('?' for _ in values)})", values
            )
            record_id = record.lastrowid
        return {
            "review": {"record_id": record_id, "logged_at": logged_at, "action": action,
                       "candidate_id": candidate_id, "reason": reason.strip(),
                       "elapsed_ms": elapsed_ms},
            "next_cursor": cursor + 1 if cursor + 1 < len(self.cases[dataset]) else None,
        }

    def export(self, dataset=None, mode=None):
        if dataset is not None:
            require(dataset in self.indexes, "Jeu de données inconnu.")
        if mode is not None:
            require(mode in MODES, "Mode inconnu.")
        clauses, params = [], []
        for field, value in (("dataset", dataset), ("mode", mode)):
            if value is not None:
                clauses.append(f"{field}=?")
                params.append(value)
        sql = f"SELECT {','.join(EXPORT_FIELDS)} FROM reviews"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with closing(self.connect()) as db:
            records = db.execute(sql + " ORDER BY record_id", params).fetchall()
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(EXPORT_FIELDS)
        for record in records:
            writer.writerow([_safe_csv(record[field]) for field in EXPORT_FIELDS])
        return output.getvalue().encode("utf-8-sig")


class LocalHandler(BaseHTTPRequestHandler):
    def send_data(self, payload, content_type, status=200, *, attachment=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "frame-ancestors 'none'; base-uri 'none'")
        if attachment:
            self.send_header("Content-Disposition", f'attachment; filename="{attachment}"')
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, data, status=200):
        self.send_data(json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", status)

    def local_request(self, *, write=False):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts.update(("127.0.0.1", "localhost"))
        incoming_hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if len(incoming_hosts) != 1 or incoming_hosts[0].lower() not in hosts:
            self.send_json({"error": "Use the loopback address shown by the launcher."}, 403)
            return False
        if write and origins and origins != [f"http://{incoming_hosts[0].lower()}"]:
            self.send_json({"error": "This write requires the same local origin."}, 403)
            return False
        return True


class Handler(LocalHandler):
    def __init__(self, *args, workbench, trial, **kwargs):
        self.workbench = workbench
        self.trial = trial
        super().__init__(*args, **kwargs)

    def do_GET(self):
        if not self.local_request():
            return
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        dataset = params.get("dataset", [None])[0]
        mode = params.get("mode", [None])[0]
        try:
            if url.path == "/":
                self.send_data((HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/df94":
                self.send_data((HERE / "static" / "df94.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path.startswith("/api/dispatch/"):
                self.dispatch_get(url.path, params)
            elif url.path == "/api/datasets":
                self.send_json({"datasets": self.workbench.datasets()})
            elif url.path == "/api/health":
                self.send_json({"status": "ok"})
            elif url.path in ("/api/case", "/api/candidate"):
                position = params.get("cursor", ["0"])[0]
                require(position.isascii() and position.isdecimal() and len(position) <= 9,
                        "Position invalide.")
                active_site = dataset or next(iter(self.workbench.indexes))
                active_mode = mode or "assisted"
                identifier = params.get("id", [None])[0]
                if url.path == "/api/candidate":
                    self.send_json(self.workbench.candidate(active_site, active_mode, int(position), identifier))
                else:
                    self.send_json(self.workbench.view(active_site, active_mode, int(position), identifier))
            elif url.path == "/api/export":
                self.send_data(self.workbench.export(dataset, mode), "text/csv; charset=utf-8",
                               attachment="decisions.csv")
            else:
                self.send_json({"error": "Adresse inconnue."}, 404)
        except (BadRequest, DispatchError) as error:
            self.send_json({"error": str(error)}, 400)

    def dispatch_get(self, path, params):
        track = params.get("track", [None])[0]
        if path == "/api/dispatch/cases":
            self.send_json(self.trial.list_cases(track or "scenario"))
        elif path == "/api/dispatch/case":
            self.send_json(self.trial.describe(track or "scenario", params.get("id", [None])[0]))
        elif path == "/api/dispatch/evidence":
            self.send_json(self.trial.metrics())
        elif path == "/api/dispatch/proposals":
            self.send_data(self.trial.freeze(track or "scenario"), "text/csv; charset=utf-8",
                           attachment="df94-frozen-proposals.csv")
        elif path == "/api/dispatch/export":
            self.send_data(self.trial.export(track), "text/csv; charset=utf-8",
                           attachment="df94-dispatch-decisions.csv")
        else:
            self.send_json({"error": "Unknown dispatch endpoint."}, 404)

    def do_POST(self):
        if not self.local_request(write=True):
            return
        if self.path not in ("/api/review", "/api/dispatch/review"):
            self.send_json({"error": "Adresse inconnue."}, 404)
            return
        try:
            content_type = self.headers.get_content_type()
            require(content_type == "application/json", "Format JSON requis.")
            length = int(self.headers.get("Content-Length", "0"))
            require(0 < length <= 8192, "Taille de demande invalide.")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            require(isinstance(data, dict), "Un objet JSON est requis.")
            review = self.trial.record if self.path == "/api/dispatch/review" else self.workbench.review
            self.send_json(review(data), 201)
        except (BadRequest, ValueError, UnicodeDecodeError) as error:
            self.send_json({"error": str(error)}, 400)


def server(data_dir, database, port=0, profile_file=None):
    workbench = Workbench(data_dir, database, profile_file or HERE / "profiles.json")
    trial = DispatchTrial(data_dir, database)
    return ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, workbench=workbench, trial=trial))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=HERE / "data")
    parser.add_argument("--database", type=Path, default=HERE / "reviews.sqlite")
    parser.add_argument("--profiles", type=Path, default=HERE / "profiles.json")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with server(args.data, args.database, args.port, args.profiles) as httpd:
        print(f"Poste de revue · http://127.0.0.1:{httpd.server_port}", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
