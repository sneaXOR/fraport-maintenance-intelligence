"""Explainable dispatch policy for the explicitly illustrative DF94 track."""

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import unicodedata
from timezones import ZoneInfo

from df94_intake import AXES, instant, normalize_export
from dispatch import DispatchIndex, Policy, SITES, Report, ranked

HERE = Path(__file__).resolve().parent
UNIQUE_ASSET = Policy(0, 2, use_location=True, only_location=True)


def normalized(text):
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(ch for ch in decomposed if not unicodedata.combining(ch))))


def matching(text, vocabularies):
    haystack = f" {normalized(text)} "
    return {key: next(term for term in terms if f" {normalized(term)} " in haystack)
            for key, terms in vocabularies.items()
            if any(f" {normalized(term)} " in haystack for term in terms)}


@dataclass(frozen=True, slots=True)
class Field:
    value: str | None
    state: str
    reason: str
    score: float | None = None


def proposed(value, reason, score=None):
    return Field(value, "proposed", reason, score)


def review(reason, value=None, score=None):
    return Field(value, "review", reason, score)


def unavailable(reason):
    return Field(None, "unavailable", reason)


class ScenarioPolicy:
    def __init__(self, source=HERE / "data" / "df94-scenarios.json"):
        self.raw = json.loads(source.read_text(encoding="utf-8"))
        self.name = self.raw["name"]
        self.timezone = ZoneInfo(self.raw["timezone"])
        self.records = {i.id: i for i in map(normalize_export, self.raw["cases"])}
        self.prior = {i.id: i for i in map(normalize_export, self.raw["prior"])}
        rows = [self._duplicate_report(normalize_export(row), row.get("closedAt"))
                for row in self.raw["prior"]]
        self.duplicate_index = DispatchIndex(
            sorted(rows, key=lambda item: (item.timestamp, item.id)), SITES["sandiego"],
        )

    def _priority(self, case):
        terms = {key: spec["terms"] for key, spec in self.raw["priorities"].items()}
        hits = matching(case.summary, terms)
        if "P1" in hits or case.urgency_hint == "P1":
            evidence = f'“{hits["P1"]}”' if "P1" in hits else "The structured urgency"
            return review(f"{evidence} matches the urgent trigger. Escalate to the dispatcher.", "P1")
        if case.urgency_hint:
            if case.urgency_hint not in self.raw["priorities"]:
                return review("The intake priority code is absent from the demo mapping.")
            if any(key != case.urgency_hint for key in hits):
                return review("The structured priority and the text disagree. Verify before assignment.")
            return proposed(case.urgency_hint, "Mapped priority from the structured export.")
        if not hits and case.planned_start and case.work_type == "PREVENTIVE":
            return proposed("P3", "Scheduled preventive task with a planned start and no urgency signal.")
        if len(hits) == 1:
            key, term = next(iter(hits.items()))
            return proposed(key, f'“{term}” matches {self.raw["priorities"][key]["label"]}.')
        if hits:
            return review("Several priority signals. The dispatcher selects the operational priority.")
        return review("The intake does not establish an urgency level.")

    def _trade(self, case):
        hits = matching(case.summary, self.raw["trades"])
        if len(hits) == 1:
            key, term = next(iter(hits.items()))
            return proposed(key, f'“{term}” matched the illustrative {key} vocabulary.')
        if hits:
            return review("The text matches more than one trade.")
        return review("No trade rule matched the intake text.")

    def _location(self, case):
        claims = {}
        if case.location_hint:
            if case.location_hint not in self.raw["locations"]:
                return review("The structured location does not exist in the demo directory.")
            claims["intake location"] = case.location_hint
        if case.asset:
            value = self.raw["assets"].get(case.asset)
            if value:
                claims["asset directory"] = value
        for location, term in matching(case.summary, self.raw["locations"]).items():
            claims[f'text “{term}”'] = location
        distinct = set(claims.values())
        if len(distinct) == 1:
            return proposed(next(iter(distinct)), "Location agrees with " + ", ".join(claims) + ".")
        if distinct:
            evidence = ", ".join(f"{source} = {value}" for source, value in claims.items())
            return review(f"Conflicting location evidence. {evidence}.")
        return review("No asset binding, directory alias or structured location was supplied.")

    def providers(self, case, trade, location):
        if case.site != self.raw["site"] or not trade or not location:
            return []
        if case.planned_start and case.planned_start < case.received_at:
            return []
        on = (case.planned_start or case.received_at).astimezone(self.timezone).date()
        return [entry["name"] for entry in self.raw["providers"]
                if entry["trade"] == trade and location in entry["locations"]
                and date.fromisoformat(entry["start"]) <= on < date.fromisoformat(entry["end"])]

    def option_routes(self, case):
        return [{"trade": trade, "location": location, "providers": providers}
                for trade in self.raw["trades"] for location in self.raw["locations"]
                if (providers := self.providers(case, trade, location))]

    def fields(self, case):
        priority, trade, location = self._priority(case), self._trade(case), self._location(case)
        if priority.value == "P1":
            provider = review("Urgent review holds provider assignment.")
        elif not trade.value or not location.value:
            provider = review("A validated trade and location are required before provider selection.")
        else:
            eligible = self.providers(case, trade.value, location.value)
            if len(eligible) == 1:
                boundary = "planned work date" if case.planned_start else "arrival date"
                provider = proposed(eligible[0], f"One active entry covers the trade and location on the {boundary}.")
            elif eligible:
                provider = review("Several active providers cover this job. Select one with a documented reason.")
            else:
                provider = review("No active provider covers this trade and location at arrival.")
        return dict(zip(AXES, (priority, trade, location, provider)))

    def options(self):
        return {"priority": list(self.raw["priorities"]), "trade": list(self.raw["trades"]),
                "location": list(self.raw["locations"]),
                "provider": [entry["name"] for entry in self.raw["providers"]]}

    def _duplicate_report(self, case, closure=None):
        key = f"{case.site}/{case.asset}" if case.asset else ""
        return Report(case.id, case.received_at, instant(closure) if closure else None, None,
                      case.source, self._trade(case).value or "unresolved", None, None, None, key, "")

    def duplicates(self, case):
        query = self._duplicate_report(case)
        if not query.location_key or query.category == "unresolved":
            return []
        candidates = ranked(self.duplicate_index.candidates(query), UNIQUE_ASSET)
        return [{"id": option.report.id, "summary": self.prior[option.report.id].summary,
                 "source": option.report.channel, "received_at": option.report.when.isoformat(),
                 "reason": "Earlier open case on the same asset and inferred trade. Compare both reports."}
                for option in candidates]
