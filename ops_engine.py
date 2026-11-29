"""Import and operate on a small, auditable maintenance twin using local data."""

from contextlib import closing, contextmanager
import csv
from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import sqlite3

from df94_intake import AXES, instant, normalize_export
from df94_policy import ScenarioPolicy, matching, normalized, review


HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
SCHEMA = {
    "sap": ("QMNUM", "RECEIVED_AT", "WERK", "QMTXT"),
    "crm": ("caseNumber", "createdAt", "site", "description"),
}
TERMINAL = {"dispatched", "escalated", "linked", "closed"}
STATUS = ("new", "ready", "exception", "dispatched", "escalated", "linked", "closed")
URGENT_CODES = {
    "1", "01", "p1", "prio 1", "priority 1", "prioritat 1", "critical",
    "emergency", "urgent", "immediate", "notfall", "sofort", "kritisch",
}
URGENT_TERMS = (
    "smoke", "rauch", "feuer", "visible flames", "fire alarm", "brand im", "brand am",
    "brandmeldung", "brandmeldeanlage alarm", "funkenflug", "sparks",
    "electrical arcing", "lichtbogen", "live wire exposed", "exposed live wire", "funken am schaltschrank",
    "freiliegende leitung unter spannung",
    "water near live equipment", "wasser am schaltschrank", "burning smell",
    "schmorgeruch", "verbrannter geruch", "gas smell", "gasgeruch",
)
PROVIDER_GUARD = "Urgent review holds provider assignment."
MAX_ROWS = 600
MAX_TEXT = 500_000


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def demand(condition, message):
    if not condition:
        raise ValueError(message)


class OpsEngine:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.policy = ScenarioPolicy()
        self.directory = json.loads((DATA / "ops-directory.json").read_text(encoding="utf-8"))
        self.policy.raw["assets"].update(self.directory["additional_assets"])
        files = [Path(__file__), HERE / "df94_policy.py", HERE / "df94_intake.py",
                 DATA / "df94-scenarios.json", DATA / "ops-directory.json"]
        self.policy_version = sha256(b"".join(path.read_bytes() for path in files)).hexdigest()[:12]
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS operations (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO operations VALUES (1, ?)",
                       (json.dumps({"sources": [], "records": {}, "audit": [], "revision": 0}),))

    def connect(self):
        return sqlite3.connect(self.db_path, timeout=10)

    @contextmanager
    def edit(self, revision=None):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            state = self.read(db)
            demand(revision is None or type(revision) is int and revision == state["revision"],
                   "The workspace changed. Refresh the queue before retrying.")
            before = json.dumps(state, ensure_ascii=False)
            yield state
            if json.dumps(state, ensure_ascii=False) != before:
                state["revision"] += 1
                db.execute("UPDATE operations SET state=? WHERE id=1", (json.dumps(state, ensure_ascii=False),))

    @staticmethod
    def read(db):
        return json.loads(db.execute("SELECT state FROM operations WHERE id=1").fetchone()[0])

    @staticmethod
    def fixture(kind):
        demand(isinstance(kind, str) and kind in SCHEMA, "Choose SAP or CRM.")
        return (DATA / f"ops-{kind}.csv").read_bytes()

    @staticmethod
    def add_audit(state, action, ids, reason, **details):
        state["audit"].insert(0, {
            "action": action, "id": ", ".join(ids) if ids else "Workspace",
            "reason": reason, "at": now(), "ids": ids, **details,
        })

    def parse_csv(self, kind, name, text):
        demand(isinstance(kind, str) and kind in SCHEMA, "Choose SAP or CRM.")
        demand(isinstance(name, str) and isinstance(text, str) and 0 < len(text) <= MAX_TEXT,
               "Choose a UTF-8 CSV under 500 KB.")
        name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()[:120] or f"{kind}.csv"
        reader = csv.DictReader(StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
        try:
            required = SCHEMA[kind]
            headers = reader.fieldnames or []
            demand(set(required) <= set(headers) and len(headers) == len(set(headers)),
                   f"{kind.upper()} needs these unique headers: {', '.join(required)}.")
            entries = []
            seen = set()
            for row in reader:
                demand(len(entries) < MAX_ROWS, f"Import up to {MAX_ROWS} rows at a time.")
                demand(None not in row and all(value is not None for value in row.values()),
                       f"CSV line {reader.line_num} does not match the header.")
                row = {key: value.strip() for key, value in row.items()}
                demand(all(row[key] for key in required), f"CSV line {reader.line_num} has a missing required value.")
                demand(max(map(len, row.values())) <= 2000, f"CSV line {reader.line_num} contains an overlong value.")
                raw_id = row[required[0]]
                demand(bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", raw_id)),
                       f"CSV line {reader.line_num} has an invalid order identifier.")
                lock = {"id", "source", "received_at", "status"}
                demand(not lock.intersection(row), "Use the source schema rather than workspace display headers.")
                if kind == "crm":
                    demand("QMNUM" not in row, "A CRM file cannot contain SAP's QMNUM header.")
                try:
                    closure = row.get("CLOSED_AT" if kind == "sap" else "closedAt", "")
                    planned = row.get("PLANNED_START" if kind == "sap" else "plannedStart", "")
                    for timestamp in (row[required[1]], planned, closure):
                        if timestamp:
                            demand(datetime.fromisoformat(timestamp).utcoffset() is not None,
                                   "Use ISO timestamps with an explicit UTC offset.")
                    case = normalize_export(row)
                    if closure:
                        demand(instant(closure) >= case.received_at, "Closure predates receipt.")
                except (KeyError, TypeError, ValueError) as error:
                    raise ValueError(f"CSV line {reader.line_num}: {error}") from error
                demand(case.id not in seen, f"CSV line {reader.line_num} repeats {case.id}.")
                seen.add(case.id)
                entries.append((case.id, {"kind": kind, "name": name, "raw": row,
                                           "closed_at": closure, "status": "new", "result": {}, "review": None}))
        except csv.Error as error:
            raise ValueError(f"Invalid CSV: {error}") from error
        demand(bool(entries), "The file has no orders.")
        return {"kind": kind, "name": name, "count": len(entries),
                "sha256": sha256(text.encode("utf-8")).hexdigest(), "imported_at": now()}, entries

    def append(self, state, source, entries):
        new = []
        for ident, row in entries:
            existing = state["records"].get(ident)
            demand(not existing or existing["raw"] == row["raw"],
                   f"{ident} already exists with different source values. Import a corrected extract into a fresh workspace.")
            if existing is None:
                new.append(ident)
                state["records"][ident] = {**row, "source_sha256": source["sha256"]}
        if new:
            demand(len(state["records"]) <= MAX_ROWS, f"This workspace supports up to {MAX_ROWS} orders.")
            source["added"] = len(new)
            state["sources"].append(source)
            self.add_audit(state, "import", new, f"{source['kind'].upper()} · {source['name']} · {len(new)} imported",
                           source=source["sha256"])
            for row in state["records"].values():
                if row["status"] not in TERMINAL:
                    row.update(status="new", result={})

    def import_csv(self, kind, name, text):
        source, entries = self.parse_csv(kind, name, text)
        with self.edit() as state:
            self.append(state, source, entries)
        return self.state()

    def load_sample(self):
        imports = [self.parse_csv(kind, f"ops-{kind}.csv", self.fixture(kind).decode("utf-8")) for kind in SCHEMA]
        with self.edit() as state:
            for source, entries in imports:
                self.append(state, source, entries)
        return self.state()

    def case(self, row):
        case = normalize_export(row["raw"])
        mapped = self.directory["asset_aliases"].get(row["kind"], {}).get(case.asset, case.asset)
        key = normalized(case.urgency_hint)
        priority = {"2": "P2", "02": "P2", "p2": "P2",
                    "3": "P3", "03": "P3", "p3": "P3"}.get(key, case.urgency_hint)
        return replace(case, asset=mapped, urgency_hint=priority)

    def fields(self, case, row):
        raw = row["raw"].get("PRIOK" if row["kind"] == "sap" else "severity", "")
        signal = matching(case.summary, {"P1": URGENT_TERMS}).get("P1")
        fields = self.policy.fields(case)
        if signal or normalized(raw) in URGENT_CODES:
            evidence = f'Text “{signal}”' if signal else f'Source priority “{raw}”'
            fields["priority"] = review(f"{evidence} triggers P1 escalation. Dispatcher review required.", "P1")
            fields["provider"] = review(PROVIDER_GUARD)
        elif fields["priority"].state != "proposed":
            fields["provider"] = review("Resolve the priority before selecting a provider.")
        elif case.asset and case.asset not in self.policy.raw["assets"]:
            fields["provider"] = review("The supplied equipment identifier is absent from the equipment directory.")
        elif (case.planned_start and fields["trade"].value and fields["location"].value
              and not self.policy.providers(case, fields["trade"].value, fields["location"].value)):
            day = case.planned_start.astimezone(self.policy.timezone).date()
            fields["provider"] = review(f"No eligible supplier contract for the planned work date {day}.")
        return {axis: asdict(value) for axis, value in fields.items()}

    def cross_source_candidates(self, ident, case, trade, prepared):
        if not case.asset or not trade or case.asset not in self.policy.raw["assets"]:
            return []
        candidates = []
        for other_id, (entry, other, fields) in prepared.items():
            if (other_id == ident or other.source == case.source or other.site != case.site
                    or other.asset != case.asset or other.received_at >= case.received_at
                    or case.work_type == "PREVENTIVE" or other.work_type == "PREVENTIVE"
                    or (case.received_at - other.received_at).days >= 14
                    or (entry["closed_at"] and instant(entry["closed_at"]) <= case.received_at)
                    or fields["trade"]["value"] != trade
                    or entry["status"] == "linked"):
                continue
            candidates.append({"id": other_id, "summary": other.summary, "received_at": other.received_at.isoformat(),
                               "source": other.source, "reason": "Earlier open case on the same reconciled asset and trade."})
        return sorted(candidates, key=lambda item: (item["received_at"], item["id"]), reverse=True)[:3]

    def run(self, revision):
        demand(type(revision) is int, "A current workspace revision is required.")
        with self.edit(revision) as state:
            prepared = {}
            for ident, row in state["records"].items():
                case = self.case(row)
                prepared[ident] = (row, case, self.fields(case, row))
            ids = []
            for ident, (row, case, fields) in prepared.items():
                if row["status"] in TERMINAL:
                    continue
                trade, location = (fields[key]["value"] for key in ("trade", "location"))
                candidates = self.cross_source_candidates(ident, case, trade, prepared)
                routing_allowed = (fields["priority"]["state"] == "proposed"
                                   and (not case.asset or case.asset in self.policy.raw["assets"]))
                eligible = self.policy.providers(case, trade, location) if routing_allowed else []
                complete = all(fields[axis]["state"] == "proposed" for axis in AXES)
                if row["closed_at"]:
                    status, reason = "closed", "Historical case already closed. Keep it as source evidence."
                elif fields["priority"]["value"] == "P1":
                    status, reason = "exception", fields["priority"]["reason"]
                elif candidates:
                    status, reason = "exception", "Possible cross-source duplicate. Review before dispatch."
                elif complete:
                    status, reason = "ready", "Four fields proposed. Eligible for a dispatcher-confirmed batch."
                else:
                    status = "exception"
                    field = next(axis for axis in AXES if fields[axis]["state"] != "proposed")
                    reason = fields[field]["reason"]
                row.update(status=status, result={"fields": fields, "provider_options": eligible,
                                                 "candidates": candidates, "reason": reason,
                                                 "policy_version": self.policy_version})
                ids.append(ident)
            demand(bool(ids), "Import open orders before running dispatch.")
            counts = {key: sum(row["status"] == key for row in state["records"].values())
                      for key in ("ready", "exception", "closed")}
            self.add_audit(state, "run", ids, f"{len(ids)} evaluated · {counts['ready']} ready · {counts['exception']} exceptions · {counts['closed']} closed in source",
                           policy_version=self.policy_version)
        return self.state()

    def act(self, action, ids, revision, reason="", provider="", candidate=""):
        demand(isinstance(action, str) and action in {"dispatch", "escalate", "assign", "link"}, "Choose an available action.")
        demand(type(revision) is int, "A current workspace revision is required.")
        demand(isinstance(ids, list) and 0 < len(ids) <= MAX_ROWS and all(isinstance(id, str) for id in ids)
               and len(set(ids)) == len(ids), "Select one or more distinct orders.")
        demand(all(isinstance(value, str) for value in (reason, provider, candidate)) and len(reason) <= 600,
               "Provide a short text reason.")
        demand(action == "dispatch" or bool(reason.strip()), "A reason is required for this action.")
        demand(action not in {"assign", "link"} or len(ids) == 1, "Handle this exception one order at a time.")
        with self.edit(revision) as state:
            for ident in ids:
                row = state["records"].get(ident)
                demand(row is not None and row["status"] in {"ready", "exception"} and not row["closed_at"],
                       f"{ident} is unavailable for an action.")
                result = row["result"]
                demand(result["policy_version"] == self.policy_version, "Run dispatch again on the current policy before applying actions.")
                fields = result["fields"]
                values = {key: data["value"] for key, data in fields.items()}
                if action == "dispatch":
                    demand(row["status"] == "ready", f"{ident} is held for dispatch review.")
                    status = "dispatched"
                elif action == "assign":
                    demand(not result["candidates"] and all(fields[key]["state"] == "proposed"
                                                           for key in ("priority", "trade", "location")),
                           f"{ident} still has an unresolved priority, classification or duplicate.")
                    demand(provider in result["provider_options"], "Select an eligible provider.")
                    values["provider"] = provider
                    status = "dispatched"
                elif action == "link":
                    demand(values["priority"] != "P1", "Escalate urgent requests separately.")
                    demand(candidate in {item["id"] for item in result["candidates"]}, "Select a candidate shown by the engine.")
                    target = state["records"][candidate]
                    demand(target["status"] != "linked", "The candidate was linked elsewhere. Run dispatch again.")
                    status = "linked"
                else:
                    status = "escalated"
                if status != "dispatched":
                    values["provider"] = None
                at = now()
                row["review"] = {"action": action, "reason": reason.strip(), "at": at,
                                 "provider": values["provider"], "values": values, "candidate": candidate if action == "link" else "",
                                 "policy_version": result["policy_version"]}
                row["status"] = status
            self.add_audit(state, action, ids, reason.strip() or "Local dispatch recorded for complete routing proposals.",
                           policy_version=self.policy_version, provider=provider, candidate=candidate)
        return self.state()

    def entities(self, ident, row, intake, fields, provider, candidates):
        raw_case = normalize_export(row["raw"])
        links = []

        def entity(type, id, label, detail, source):
            links.append({"type": type, "id": id, "label": label, "detail": detail, "source": source})

        entity("source", row.get("source_sha256", row["kind"] + "/" + row["name"]),
               row["name"], f"{ident} · original row", intake.source)
        if intake.asset:
            label = self.directory["equipment"].get(intake.asset, intake.asset)
            detail = f"{raw_case.asset} → {intake.asset}" if raw_case.asset != intake.asset else intake.asset
            source = "Equipment directory" if intake.asset in self.policy.raw["assets"] else "Source identifier · unresolved"
            entity("equipment", intake.asset, label, detail, source)
        location = fields.get("location", {}).get("value")
        if location:
            label = self.directory["locations"].get(location, location)
            entity("location", location, label, fields["location"]["reason"], "Site directory")
        trade = fields.get("trade", {}).get("value")
        if trade:
            team = self.directory["teams"].get(trade)
            if team:
                entity("team", team["id"], team["label"], f"{trade} operating scope", "Team directory")
        providers = [provider] if provider else row["result"].get("provider_options", [])
        for name in providers:
            matching = [entry for entry in self.policy.raw["providers"] if entry["name"] == name
                        and entry["trade"] == trade and location in entry["locations"]]
            relation = "Assigned" if row["status"] == "dispatched" else "Eligible"
            detail = f"{relation} for the selected trade and location."
            if matching:
                item = matching[-1]
                detail = f"{relation} · {item['trade']} · {item['start']} to {item['end']} (end exclusive)"
            entity("provider", name, name, detail, "Supplier contract register")
        for candidate in candidates:
            confirmed = row["review"] and row["review"].get("candidate") == candidate["id"]
            detail = "Linked by the dispatcher." if confirmed else candidate["reason"]
            entity("work_order", candidate["id"], candidate["id"], detail, candidate["source"])
        return links

    def state(self):
        with closing(self.connect()) as db:
            state = self.read(db)
        orders = []
        for ident, row in state["records"].items():
            intake = self.case(row)
            result = row["result"]
            fields, candidates = result.get("fields", {}), result.get("candidates", [])
            review_item = row["review"]
            values = (review_item["values"] if review_item and row["status"] in TERMINAL
                      else {axis: fields.get(axis, {}).get("value") for axis in AXES})
            orders.append({
                **intake.public(), **values, "source_kind": row["kind"], "source_name": row["name"],
                "status": row["status"], "closed_at": row["closed_at"], "fields": fields,
                "source_sha256": row.get("source_sha256", ""),
                "reason": result.get("reason", "Run dispatch to evaluate this order."),
                "entities": self.entities(ident, row, intake, fields, values["provider"], candidates),
                "candidates": candidates, "provider_options": result.get("provider_options", []),
                "review": review_item, "raw": row["raw"], "policy_version": result.get("policy_version", ""),
            })
        orders.sort(key=lambda order: (order["received_at"], order["id"]))
        totals = {status: sum(order["status"] == status for order in orders) for status in STATUS}
        totals.update(orders=len(orders), sources=len(state["sources"]),
                      reconciled=sum(order["asset"] in self.policy.raw["assets"] for order in orders),
                      aliases=sum(order["asset"] != order["raw"].get("EQUNR", order["raw"].get("assetId", ""))
                                  for order in orders),
                      urgent=sum(order["priority"] == "P1" for order in orders),
                      historical=sum(bool(order["closed_at"]) for order in orders))
        return {"sources": state["sources"], "orders": orders, "totals": totals, "audit": state["audit"],
                "revision": state["revision"], "policy_version": self.policy_version}
