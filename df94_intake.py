"""Normalize public maintenance records and two illustrative export formats."""

from dataclasses import dataclass
from datetime import datetime, timezone
import csv
from pathlib import Path

AXES = ("priority", "trade", "location", "provider")
PUBLIC_COLUMNS = (
    "id", "received_at", "site", "source", "summary", "location_hint",
    *(f"reference_{axis}" for axis in AXES),
)


def instant(value):
    parsed = datetime.fromisoformat(value)
    # Public adapters document what local timestamps mean. Timestamp-less legacy
    # data should be normalized upstream before being used to evaluate routing.
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True, slots=True)
class Intake:
    id: str
    received_at: datetime
    site: str
    source: str
    summary: str
    location_hint: str = ""
    asset: str = ""
    urgency_hint: str = ""
    work_type: str = ""
    planned_start: datetime | None = None

    def public(self):
        return {"id": self.id, "received_at": self.received_at.isoformat(), "site": self.site,
                "source": self.source, "summary": self.summary, "location_hint": self.location_hint,
                "asset": self.asset, "urgency_hint": self.urgency_hint, "work_type": self.work_type,
                "planned_start": self.planned_start.isoformat() if self.planned_start else ""}


@dataclass(frozen=True, slots=True)
class LabeledIntake:
    intake: Intake
    priority: str
    trade: str
    location: str
    provider: str


def read_public(source: Path):
    results = []
    seen = set()
    with source.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not set(PUBLIC_COLUMNS) <= set(reader.fieldnames or ()):
            raise ValueError("Public CSV must include the complete DF94 column contract.")
        for raw in reader:
            try:
                row = {key: raw[key].strip() for key in PUBLIC_COLUMNS}
                record = Intake(row["id"], instant(row["received_at"]), row["site"], row["source"],
                                row["summary"], row["location_hint"])
                if not record.id or record.id in seen or not record.summary:
                    raise ValueError("Each row needs a unique id and an intake summary.")
                seen.add(record.id)
                results.append(LabeledIntake(record, *(row[f"reference_{axis}"] for axis in AXES)))
            except (AttributeError, ValueError) as error:
                raise ValueError(f"Invalid row {reader.line_num}: {error}") from error
    return sorted(results, key=lambda r: (r.intake.received_at, r.intake.id))


def normalize_export(row):
    """Use documented demo aliases; map a buyer's actual export before piloting."""
    if "QMNUM" in row:
        data = ("SAP-PM sample", "SAP-" + row["QMNUM"], row["RECEIVED_AT"], row["WERK"],
                row["QMTXT"], row.get("TPLNR", ""), row.get("EQUNR", ""))
        priority = row.get("PRIOK", "")
        urgency = f"P{priority}" if priority in ("1", "2", "3") else priority
        work_type, planned = row.get("AUART", ""), row.get("PLANNED_START")
    else:
        data = ("CRM sample", "CRM-" + row["caseNumber"], row["createdAt"], row["site"],
                row["description"], row.get("functionalLocation", ""), row.get("assetId", ""))
        urgency, work_type, planned = row.get("severity", ""), row.get("workOrderType", ""), row.get("plannedStart")
    source, identifier, date, site, summary, location, asset = data
    return Intake(identifier, instant(date), site, source, summary, location, asset,
                  urgency, work_type, instant(planned) if planned else None)
