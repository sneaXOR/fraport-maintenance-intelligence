"""Train an offline text baseline and calibrate the suggestion threshold per field."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from math import exp, log, sqrt
from pathlib import Path
import re
from time import perf_counter

from df94_intake import read_public
from df94_policy import normalized, proposed, review, unavailable

HERE = Path(__file__).resolve().parent
FIELDS = ("priority", "trade", "location")
MIN_CALIBRATION_CASES = 25
CALIBRATION_TARGET = 0.90
LOW_COUNT = {"priority": 8, "trade": 8, "location": 10}


def tokens(summary):
    words = tuple(dict.fromkeys(word for word in normalized(summary).split() if not word.isdecimal()))
    bigrams = tuple(f"{left} {right}" for left, right in zip(words, words[1:]))
    return words + bigrams


def prototype_text(summary):
    return re.sub(r"\b\d+\b", "", normalized(summary))


@dataclass(frozen=True, slots=True)
class Prediction:
    value: str
    score: float
    signals: tuple[str, ...]


class TextModel:
    def __init__(self, values):
        self.values = values
        self.labels = tuple(values["prior"])
        self.majority = values["majority"]
        self.threshold = values.get("threshold")

    @classmethod
    def fit(cls, rows, field):
        records = [(row.intake.summary, getattr(row, field)) for row in rows if getattr(row, field)]
        labels = Counter(label for _, label in records)
        eligible = {key for key, count in labels.items() if count >= LOW_COUNT[field]}
        weights = defaultdict(Counter)
        document_counts = Counter()
        for summary, label in records:
            if label not in eligible:
                continue
            for feature in tokens(summary):
                weights[feature][label] += 1
                document_counts[feature] += 1
        weights = {key: val for key, val in weights.items() if document_counts[key] >= 2}
        total_weights = Counter()
        for counts in weights.values():
            total_weights.update(counts)
        vocabulary_size = max(1, len(weights))
        total_docs = sum(labels[k] for k in eligible) or 1
        smoothing = .65
        return cls({
            "majority": labels.most_common(1)[0][0] if labels else None,
            "prior": {key: log(labels[key] / total_docs) for key in sorted(eligible)},
            "default": {key: -log(total_weights[key] + smoothing * vocabulary_size)
                        for key in sorted(eligible)},
            "terms": {key: {label: round(log((count + smoothing) / smoothing), 7)
                            for label, count in counts.items()}
                      for key, counts in weights.items()},
        })

    def predict(self, summary):
        if len(self.labels) < 2:
            return None
        terms = [(term, self.values["terms"][term]) for term in tokens(summary)
                 if term in self.values["terms"]]
        if not terms:
            return None
        prior, default = self.values["prior"], self.values["default"]
        scores = {label: prior[label] + len(terms) * default[label] for label in self.labels}
        for _, boosts in terms:
            for label, boost in boosts.items():
                scores[label] += boost
        first, runner = sorted(scores, key=lambda label: (-scores[label], label))[:2]
        gap = (scores[first] - scores[runner]) / sqrt(len(terms))
        # Monotonic ranking score, not a probability of being correct.
        support = sorted(((boosts.get(first, 0) - boosts.get(runner, 0), term) for term, boosts in terms),
                         key=lambda item: (-item[0], item[1]))
        signals = tuple(term for boost, term in support if boost > 0)[:3]
        return Prediction(first, round(1 - exp(-gap), 6), signals)

    def field(self, summary):
        prediction = self.predict(summary)
        if not prediction:
            return review("No stable text signal in the public training sample.")
        evidence = ", ".join(f'“{term}”' for term in prediction.signals)
        detail = f"Historical text signals: {evidence}." if evidence else "Historical text class ranking."
        if self.threshold is None or prediction.score < self.threshold:
            return review("Below the field's validation threshold. " + detail, prediction.value, prediction.score)
        return proposed(prediction.value, detail, prediction.score)


class PublicModels:
    def __init__(self, source=None, dataset=None):
        self.models = {}
        if source and dataset and source.is_file() and dataset.is_file():
            try:
                raw = json.loads(source.read_text(encoding="utf-8"))
                if raw["dataset_sha256"] == hashlib.sha256(dataset.read_bytes()).hexdigest():
                    self.models = {axis: TextModel(value) for axis, value in raw["models"].items() if axis in FIELDS}
            except (OSError, KeyError, TypeError, ValueError):
                self.models = {}

    def options(self):
        return {**{key: list(self.models[key].labels) if key in self.models else [] for key in FIELDS},
                "provider": []}

    def fields(self, case):
        output = {key: self.models[key].field(case.summary) if key in self.models
                  else review("No matching public evaluation profile for this file.") for key in FIELDS}
        if case.location_hint:
            output["location"] = proposed(case.location_hint, "Taken from the structured intake hint.")
        output["provider"] = unavailable("The public dataset has no contractor eligibility or contractual assignment.")
        return output


def supervised_pairs(model, rows, field):
    for row in rows:
        target = getattr(row, field)
        if target:
            yield row, target, model.predict(row.intake.summary)


def threshold_for(pairs):
    by_score = defaultdict(lambda: [0, 0])
    for _, label, forecast in pairs:
        if forecast is not None:
            group = by_score[forecast.score]
            group[0] += 1
            group[1] += forecast.value == label
    total = correct = 0
    selected = None
    for score in sorted(by_score, reverse=True):
        count, exact = by_score[score]
        total += count
        correct += exact
        if total >= MIN_CALIBRATION_CASES and correct / total >= CALIBRATION_TARGET:
            selected = score
    return selected


def text_history(rows, field):
    history = defaultdict(Counter)
    for row in rows:
        value = getattr(row, field)
        if value:
            history[prototype_text(row.intake.summary)][value] += 1
    return {text: counts.most_common(1)[0][0] for text, counts in history.items()}


def statistics(pairs, model, history):
    result = Counter()
    by_class = defaultdict(Counter)
    for row, label, forecast in pairs:
        result["labels"] += 1
        by_class[label]["labels"] += 1
        result["majority_correct"] += label == model.majority
        key = prototype_text(row.intake.summary)
        match = history.get(key)
        result["exact_text_lookup_correct_with_majority_fallback"] += label == (match or model.majority)
        novel = match is None
        result["unseen_exact_text"] += novel
        if forecast is None:
            continue
        result["argmax_available"] += 1
        result["argmax_correct"] += forecast.value == label
        if model.threshold is None or forecast.score < model.threshold:
            continue
        result["suggested"] += 1
        result["suggested_correct"] += forecast.value == label
        by_class[label]["suggested"] += 1
        by_class[label]["suggested_correct"] += forecast.value == label
        if label == "emergency" and forecast.value != label:
            result["emergency_rows_suggested_lower_priority"] += 1
        result["unseen_exact_text_suggested"] += novel
        result["unseen_exact_text_correct"] += novel and forecast.value == label
    keys = ("labels", "majority_correct", "exact_text_lookup_correct_with_majority_fallback",
            "argmax_available", "argmax_correct", "suggested", "suggested_correct", "unseen_exact_text",
            "unseen_exact_text_suggested", "unseen_exact_text_correct")
    output = {key: result[key] for key in keys}
    if "emergency" in by_class:
        output["emergency_rows_suggested_lower_priority"] = result["emergency_rows_suggested_lower_priority"]
        output["priority_by_native_class"] = {
            value: {key: counts[key] for key in ("labels", "suggested", "suggested_correct")}
            for value, counts in by_class.items()
        }
    return output


def build(dataset, model_out, metrics_out):
    clock = perf_counter()
    rows = read_public(dataset)
    if len(rows) < 150:
        raise ValueError("At least 150 records are needed for the chronological demo split.")
    dates = [row.intake.received_at.date() for row in rows]
    first_cut, second_cut = dates[int(.60 * len(rows))], dates[int(.80 * len(rows))]
    train = [row for row in rows if row.intake.received_at.date() < first_cut]
    calibration = [row for row in rows if first_cut <= row.intake.received_at.date() < second_cut]
    test = [row for row in rows if row.intake.received_at.date() >= second_cut]
    if not train or not calibration or not test:
        raise ValueError("The same day cannot straddle chronological splits.")
    digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
    payload = {"dataset_sha256": digest, "models": {}}
    metrics = {
        "dataset_sha256": digest, "rows": len(rows),
        "train": {"rows": len(train), "end_exclusive_utc_day": str(first_cut)},
        "calibration": {"rows": len(calibration), "start_utc_day": str(first_cut), "end_exclusive_utc_day": str(second_cut)},
        "test": {"rows": len(test), "start_utc_day": str(second_cut), "end_inclusive_utc_day": str(dates[-1])},
        "provider_labels": sum(bool(row.provider) for row in rows),
        "minimum_calibration_suggestions": MIN_CALIBRATION_CASES,
        "calibration_target_correctness": CALIBRATION_TARGET,
        "by_field": {},
    }
    for field in FIELDS:
        model = TextModel.fit(train, field)
        history = text_history(train, field)
        validation = list(supervised_pairs(model, calibration, field))
        model.threshold = threshold_for(validation)
        evaluated = supervised_pairs(model, test, field)
        metrics["by_field"][field] = {
            "trained_classes": len(model.labels), "threshold": model.threshold,
            "calibration": statistics(validation, model, history),
            "test": statistics(evaluated, model, history),
        }
        payload["models"][field] = {**model.values, "threshold": model.threshold}
    metrics["runtime_seconds"] = round(perf_counter() - clock, 3)
    model_out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    metrics_out.write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=HERE / "data" / "df94-public.csv")
    parser.add_argument("--model", type=Path, default=HERE / "data" / "df94-public-model.json")
    parser.add_argument("--metrics", type=Path, default=HERE / "df94-public-results.json")
    args = parser.parse_args()
    print(json.dumps(build(args.dataset, args.model, args.metrics), indent=2))


if __name__ == "__main__":
    main()
