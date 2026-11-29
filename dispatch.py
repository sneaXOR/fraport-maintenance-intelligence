"""As-of candidate retrieval for public maintenance intake replays."""

from bisect import bisect_left
from collections import defaultdict
import csv
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import hashlib
import io
import json
from math import cos, floor, hypot, isfinite, log1p, radians
from pathlib import Path
import re
from timezones import ZoneInfo

DAY_SECONDS = 86_400
M_PER_DEGREE = 111_195
MAX_RADIUS = 500
MAX_HISTORY_DAYS = 180
FIELDS = (
    "id", "created_at", "closed_at", "channel", "category",
    "latitude", "longitude", "location_key", "parent_id",
)


@dataclass(frozen=True, slots=True)
class Site:
    label: str
    tz: str
    calibration_start: date
    test_start: date
    test_end: date
    origin_latitude: float
    origin_longitude: float


def load_sites(source):
    sites = {}
    for identifier, values in json.loads(source.read_text(encoding="utf-8")).items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", identifier):
            raise ValueError(f"Identifiant de site invalide : {identifier}")
        values = dict(values)
        for field in ("calibration_start", "test_start", "test_end"):
            values[field] = date.fromisoformat(values[field])
        site = Site(**values)
        if not site.calibration_start < site.test_start < site.test_end:
            raise ValueError(f"Fenêtres de dates incohérentes : {identifier}")
        if not (-90 < site.origin_latitude < 90 and -180 <= site.origin_longitude <= 180):
            raise ValueError(f"Origine géographique invalide : {identifier}")
        ZoneInfo(site.tz)
        sites[identifier] = site
    return sites


SITES = load_sites(Path(__file__).with_name("sites.json"))


def site_fingerprint(site):
    payload = json.dumps(asdict(site), default=str, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Report:
    id: str
    when: datetime
    closed: datetime | None
    closed_day: date | None
    channel: str
    category: str
    latitude: float | None
    longitude: float | None
    point: tuple[float, float] | None
    location_key: str
    parent_id: str

    @property
    def timestamp(self):
        return self.when.timestamp()

    def public(self):
        return {
            "id": self.id, "created_at": self.when.isoformat(),
            "channel": self.channel, "category": self.category,
            "location_key": self.location_key, "latitude": self.latitude,
            "longitude": self.longitude,
        }


def _timestamp(value, local_zone):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        # Reject spring-forward gaps and preserve an explicit offset for fall-back folds.
        localized = result.replace(tzinfo=local_zone)
        roundtrip = localized.astimezone(timezone.utc).astimezone(local_zone)
        if roundtrip.replace(tzinfo=None) != result:
            raise ValueError(f"Heure locale inexistante : {value}")
        return localized
    return result.astimezone(local_zone)


def _coordinate(value, bound):
    if not value:
        return None
    number = float(value)
    if not isfinite(number) or abs(number) > bound:
        raise ValueError(f"Coordonnée hors limites : {value}")
    return number


def load_site(data_dir, name, *, source_filename=None):
    site = SITES[name]
    zone = ZoneInfo(site.tz)
    raw = (Path(data_dir) / (source_filename or f"{name}.csv")).read_bytes()
    source = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if set(source.fieldnames or ()) != set(FIELDS) or len(source.fieldnames or ()) != len(FIELDS):
        raise ValueError(f"Schéma inattendu pour {name}: {source.fieldnames}")
    reports = []
    seen = set()
    scale = M_PER_DEGREE * cos(radians(site.origin_latitude))
    for row in source:
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"{name} ligne {source.line_num}: nombre de champs invalide")
        row = {key: value.strip() for key, value in row.items()}
        identifier = row["id"]
        if not identifier or identifier in seen or not row["category"]:
            raise ValueError(f"{name} ligne {source.line_num}: identifiant ou catégorie invalide")
        seen.add(identifier)
        when = _timestamp(row["created_at"], zone)
        closure = row["closed_at"]
        closed = None
        closed_day = None
        if len(closure) == 10:
            closed_day = date.fromisoformat(closure)
            if closed_day < when.date():
                raise ValueError(f"{name}/{identifier}: clôture avant arrivée")
        elif closure:
            closed = _timestamp(closure, zone)
            if closed.timestamp() < when.timestamp():
                raise ValueError(f"{name}/{identifier}: clôture avant arrivée")
        lat, lon = _coordinate(row["latitude"], 90), _coordinate(row["longitude"], 180)
        point = None
        if lat is not None and lon is not None:
            point = ((lon - site.origin_longitude) * scale,
                     (lat - site.origin_latitude) * M_PER_DEGREE)
        reports.append(Report(identifier, when, closed, closed_day, row["channel"],
                              row["category"], lat, lon, point, row["location_key"],
                              row["parent_id"]))
    reports.sort(key=lambda report: (report.timestamp, report.id))
    return DispatchIndex(reports, site, hashlib.sha256(raw).hexdigest())


@dataclass(frozen=True, slots=True)
class Candidate:
    report: Report
    meters: float | None
    same_location: bool
    age_days: float

    def public(self):
        reasons = []
        if self.same_location:
            reasons.append("Même secteur d’intervention")
        if self.meters is not None:
            reasons.append(f"À {round(self.meters)} m")
        return {**self.report.public(), "reasons": reasons,
                "distance_m": round(self.meters, 1) if self.meters is not None else None}


@dataclass(frozen=True, slots=True)
class Policy:
    radius: int
    limit: int
    use_location: bool = False
    only_location: bool = False
    age_weight: int = 0
    lookback_days: int = 90
    location_bonus: int | None = None
    require_baseline_trigger: bool = False


# Fixed before this replay, from the prior San Diego case study.
BASELINE = Policy(100, 3)
ASSISTED = Policy(100, 2, use_location=True)
SAME_CAP = Policy(100, 2)
LOCATION_ONLY = Policy(0, 2, use_location=True, only_location=True)


class DispatchIndex:
    def __init__(self, reports, site, digest=""):
        self.reports = tuple(reports)
        self.site = site
        self.digest = digest
        self.by_id = {r.id: r for r in reports}
        self.times = tuple(r.timestamp for r in reports)
        self.cells = defaultdict(list)
        self.locations = defaultdict(list)
        for i, report in enumerate(reports):
            if report.point is not None:
                self.cells[(report.category, *self._cell(report.point))].append(i)
            if report.location_key:
                self.locations[(report.category, report.location_key)].append(i)

    @staticmethod
    def _cell(point):
        return tuple(floor(v / MAX_RADIUS) for v in point)

    def period(self, start, stop):
        return tuple(r for r in self.reports if start <= r.when.date() < stop)

    def test_rows(self):
        return self.period(self.site.test_start, self.site.test_end)

    def parent_status(self, query):
        if not query.parent_id:
            return "no_published_parent"
        parent = self.by_id.get(query.parent_id)
        if parent is None:
            return "parent_outside_extract"
        if parent.timestamp >= query.timestamp:
            return "parent_not_strictly_earlier"
        if parent.closed_day == query.when.date():
            return "same_day_closure_ambiguous"
        if self.closed_at_arrival(parent, query):
            return "parent_already_closed"
        return "eligible"

    @staticmethod
    def closed_at_arrival(candidate, query, exclude_same_day=False):
        if candidate.closed is not None:
            return candidate.closed.timestamp() <= query.timestamp
        if candidate.closed_day is None:
            return False
        if exclude_same_day:
            return candidate.closed_day <= query.when.date()
        # Date-only exports cannot establish the ordering within a day.
        return candidate.closed_day < query.when.date()

    def candidates(self, query, *, exclude_same_day=False, lookback_days=90):
        timestamp = query.timestamp
        lo = bisect_left(self.times, timestamp - lookback_days * DAY_SECONDS)
        hi = bisect_left(self.times, timestamp)
        indexes = set()

        def add(bucket):
            indexes.update(bucket[bisect_left(bucket, lo):bisect_left(bucket, hi)])

        if query.point is not None:
            x, y = self._cell(query.point)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    add(self.cells.get((query.category, x + dx, y + dy), ()))
        if query.location_key:
            add(self.locations.get((query.category, query.location_key), ()))
        for i in sorted(indexes):
            report = self.reports[i]
            if self.closed_at_arrival(report, query, exclude_same_day):
                continue
            meters = None
            if query.point is not None and report.point is not None:
                meters = hypot(query.point[0] - report.point[0], query.point[1] - report.point[1])
            same = bool(query.location_key and query.location_key == report.location_key)
            if same or (meters is not None and meters <= MAX_RADIUS):
                yield Candidate(report, meters, same, (timestamp - self.times[i]) / DAY_SECONDS)


def ranked(candidates, policy):
    if policy.require_baseline_trigger:
        candidates = tuple(candidates)
        if not any(candidate.meters is not None and candidate.meters <= BASELINE.radius
                   and candidate.age_days <= BASELINE.lookback_days
                   for candidate in candidates):
            return ()
    scores = []
    for candidate in candidates:
        if candidate.age_days > policy.lookback_days:
            continue
        same = policy.use_location and candidate.same_location
        nearby = candidate.meters is not None and candidate.meters <= policy.radius
        if not (same or (nearby and not policy.only_location)):
            continue
        distance = candidate.meters if candidate.meters is not None else MAX_RADIUS + 1
        score = distance + policy.age_weight * log1p(candidate.age_days)
        if same and policy.location_bonus is not None:
            score -= policy.location_bonus
        strict_priority = policy.location_bonus is None and same
        scores.append((not strict_priority, score, candidate.report.id, candidate))
    scores.sort(key=lambda record: record[:3])
    return tuple(record[3] for record in scores[:policy.limit])
