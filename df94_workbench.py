"""Standalone pre-sales workbench using the same local audit database as duplicate review."""

from contextlib import closing
import csv
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sqlite3

from df94_intake import AXES, read_public
from df94_model import PublicModels
from df94_policy import ScenarioPolicy

HERE = Path(__file__).resolve().parent
TRACKS = ("public", "scenario")
ACTIONS = ("confirm", "correct", "link_duplicate", "escalate")
EXPORT_FIELDS = ("record_id", "logged_at", "track", "run_sha256", "case_id", "arrived_at",
                 "action", "values_json", "reason", "parent_id", "elapsed_ms", "evidence_json")


class DispatchError(ValueError):
    pass


def ensure(ok, message):
    if not ok:
        raise DispatchError(message)


def fingerprint(*paths):
    result = hashlib.sha256()
    for path in paths:
        result.update(path.name.encode())
        result.update(path.read_bytes() if path.is_file() else b"[absent]")
    return result.hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _safe_csv(value):
    return "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value


class DispatchTrial:
    def __init__(self, data_dir, database):
        self.database = Path(database)
        scenarios = HERE / "data" / "df94-scenarios.json"
        self.scenario = ScenarioPolicy(scenarios)
        self.public_file = data_dir / "df94-public.csv"
        self.model_file = data_dir / "df94-public-model.json"
        self.metrics_file = HERE / "df94-public-results.json"
        self.models = PublicModels(self.model_file, self.public_file)
        labelled = read_public(self.public_file) if self.public_file.is_file() else []
        split = len(labelled) * 4 // 5
        start = labelled[split].intake.received_at.date() if labelled else None
        self.public_rows = {row.intake.id: row for row in labelled
                            if row.intake.received_at.date() >= start}
        contract = tuple(HERE / name for name in ("df94_intake.py", "df94_policy.py", "df94_workbench.py"))
        self.runs = {
            "scenario": fingerprint(scenarios, HERE / "dispatch.py", *contract),
            "public": fingerprint(self.public_file, self.model_file, HERE / "df94_model.py", *contract),
        }
        self.public_cases = self._public_examples()
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dispatch_reviews (
                    record_id INTEGER PRIMARY KEY,
                    logged_at TEXT NOT NULL,
                    track TEXT NOT NULL,
                    run_sha256 TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    arrived_at TEXT NOT NULL,
                    action TEXT NOT NULL,
                    values_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    parent_id TEXT NOT NULL,
                    elapsed_ms INTEGER NOT NULL,
                    evidence_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS dispatch_case
                ON dispatch_reviews (track, run_sha256, case_id, record_id DESC);
            """)

    def _public_examples(self):
        examples, counts = [], {}
        for row in self.public_rows.values():
            priority = row.priority
            if not priority or counts.get(priority, 0) >= 3:
                continue
            counts[priority] = counts.get(priority, 0) + 1
            examples.append(row.intake)
            if len(examples) >= 18:
                break
        return examples or [row.intake for row in list(self.public_rows.values())[:9]]

    def connect(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _validate_track(track):
        ensure(isinstance(track, str) and track in TRACKS, "Unknown evidence track.")

    def list_cases(self, track):
        self._validate_track(track)
        records = self.scenario.records.values() if track == "scenario" else self.public_cases
        return {"track": track, "cases": [record.public() for record in records]}

    def _resolve(self, track, ident):
        self._validate_track(track)
        if not ident:
            examples = self.list_cases(track)["cases"]
            ensure(bool(examples), "No public intake file has been configured.")
            ident = examples[0]["id"]
        ensure(isinstance(ident, str), "Invalid case identifier.")
        if track == "scenario":
            case = self.scenario.records.get(ident)
            ensure(case is not None, "Unknown scenario case.")
            return case, self.scenario.fields(case), self.scenario.options(), self.scenario.duplicates(case)
        row = self.public_rows.get(ident)
        ensure(row is not None, "Unknown public case in the chronological test period.")
        fields = self.models.fields(row.intake)
        options = self.models.options()
        if row.intake.location_hint and row.intake.location_hint not in options["location"]:
            options["location"].append(row.intake.location_hint)
        return row.intake, fields, options, []

    @staticmethod
    def _review_record(record):
        if not record:
            return None
        return {"record_id": record["record_id"], "action": record["action"],
                "values": json.loads(record["values_json"]), "reason": record["reason"],
                "parent_id": record["parent_id"], "elapsed_ms": record["elapsed_ms"]}

    def describe(self, track, ident=None):
        case, fields, options, duplicates = self._resolve(track, ident)
        with closing(self.connect()) as db:
            result = db.execute(
                """SELECT record_id, action, values_json, reason, parent_id, elapsed_ms
                   FROM dispatch_reviews WHERE track=? AND run_sha256=? AND case_id=?
                   ORDER BY record_id DESC LIMIT 1""", (track, self.runs[track], case.id)
            ).fetchone()
        return {
            "track": track, "case": case.public(), "fields": {axis: asdict(field) for axis, field in fields.items()},
            "options": options, "duplicate": duplicates, "review": self._review_record(result),
            "provider_routes": self.scenario.option_routes(case)
                if track == "scenario" and fields["priority"].value != "P1" else [],
            "references_available": [] if track == "scenario" else [
                key for key in AXES if getattr(self.public_rows[case.id], key)
            ],
            "configuration_label": self.scenario.name if track == "scenario" else
                "Public maintenance history · historical labels and assigned-trade proxy",
        }

    def _validate_values(self, raw, options):
        ensure(isinstance(raw, dict) and set(raw) <= set(AXES), "Unknown dispatch field.")
        values = {}
        for axis in AXES:
            value = raw.get(axis)
            if value not in (None, ""):
                ensure(isinstance(value, str) and value in options[axis], f"Unrecognized {axis}.")
            values[axis] = value or None
        return values

    def record(self, submission):
        ensure(isinstance(submission, dict), "A decision object is required.")
        track, ident = submission.get("track"), submission.get("case_id")
        ensure(isinstance(ident, str) and ident, "A case identifier is required.")
        case, fields, options, duplicates = self._resolve(track, ident)
        action = submission.get("action")
        reason = submission.get("reason", "")
        duration = submission.get("elapsed_ms")
        parent = submission.get("parent_id") or ""
        ensure(isinstance(action, str) and action in ACTIONS, "Unknown action.")
        ensure(isinstance(reason, str) and len(reason) <= 500, "Reason is limited to 500 characters.")
        ensure(type(duration) is int and 0 <= duration <= 8 * 3600 * 1000, "Invalid interval.")
        ensure(isinstance(parent, str), "Invalid prior case identifier.")
        values = self._validate_values(submission.get("values", {}), options)
        original = {axis: value.value for axis, value in fields.items()}
        if track == "scenario" and (original["priority"] == "P1" or values["priority"] == "P1"):
            ensure(action == "escalate" and values["priority"] == "P1" and not values["provider"],
                   "Keep urgent priority P1, leave the provider empty and escalate.")
        if action == "link_duplicate":
            ensure(parent in {candidate["id"] for candidate in duplicates},
                   "Select an earlier open case shown in the duplicate list.")
            values = dict.fromkeys(AXES)
        else:
            ensure(not parent, "A prior case can only be selected in the duplicate action.")
        if action == "confirm":
            ensure(values == original and all(item.state == "proposed" for item in fields.values()),
                   "The four unchanged fields must be evidence-backed. Correct the fields or escalate.")
        if action != "confirm" or duplicates:
            ensure(bool(reason.strip()), "Record the reason so the next dispatcher can understand the decision.")
        if action == "correct":
            ensure(any(values.values()), "Set at least one dispatch field or escalate.")
        if track == "scenario" and values["provider"]:
            ensure(fields["priority"].value != "P1" and values["priority"] not in (None, "P1"),
                   "Urgent or unresolved priority requires an escalation before assignment.")
            eligible = self.scenario.providers(case, values["trade"], values["location"])
            ensure(values["provider"] in eligible,
                   "The provider must be active for the chosen trade and location on the work date.")
        evidence = {"intake": case.public(), "suggestions": {axis: asdict(field) for axis, field in fields.items()},
                    "duplicate_candidates": duplicates}
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        result = (now, track, self.runs[track], case.id, case.received_at.isoformat(), action, _json(values),
                  reason.strip(), parent, duration, _json(evidence))
        with closing(self.connect()) as db, db:
            inserted = db.execute(
                f"INSERT INTO dispatch_reviews ({','.join(EXPORT_FIELDS[1:])}) "
                f"VALUES ({','.join('?' for _ in result)})", result,
            )
            return {"review": {"record_id": inserted.lastrowid, "action": action, "values": values,
                               "reason": reason.strip(), "parent_id": parent, "elapsed_ms": duration}}

    def export(self, track=None):
        if track is not None:
            self._validate_track(track)
        with closing(self.connect()) as db:
            query = f"SELECT {','.join(EXPORT_FIELDS)} FROM dispatch_reviews"
            records = db.execute(query + " ORDER BY record_id" if track is None else
                                 query + " WHERE track = ? ORDER BY record_id",
                                 () if track is None else (track,)).fetchall()
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(EXPORT_FIELDS)
        for record in records:
            writer.writerow([_safe_csv(record[column]) for column in EXPORT_FIELDS])
        return stream.getvalue().encode("utf-8-sig")

    def freeze(self, track):
        """Export proposed decisions independently of human review and labels."""
        self._validate_track(track)
        records = self.scenario.records if track == "scenario" else self.public_rows
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(("case_id", "track", "run_sha256", "decision", *AXES))
        for ident in records:
            _, fields, _, duplicates = self._resolve(track, ident)
            complete = all(field.state == "proposed" and field.value for field in fields.values())
            complete = complete and not duplicates
            values = [fields[axis].value for axis in AXES] if complete else [""] * len(AXES)
            writer.writerow([_safe_csv(value) for value in (
                ident, track, self.runs[track], "proposer" if complete else "revoir", *values,
            )])
        return stream.getvalue().encode("utf-8-sig")

    def metrics(self):
        if not (self.metrics_file.is_file() and self.public_file.is_file()):
            return {}
        evidence = json.loads(self.metrics_file.read_text(encoding="utf-8"))
        digest = hashlib.sha256(self.public_file.read_bytes()).hexdigest()
        return evidence if evidence.get("dataset_sha256") == digest else {}
