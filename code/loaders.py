import csv
import sqlite3
from pathlib import Path
from typing import Dict, Iterable, List, Optional


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATASET_ROOT = PROJECT_ROOT / "dataset"


def _normalize_source_id(value: str, prefix: str) -> str:
    text = str(value)
    prefix_with_separator = prefix + "_"
    if text.startswith(prefix_with_separator):
        return text
    return prefix_with_separator + text


def _connect(name: str) -> sqlite3.Connection:
    connection = sqlite3.connect(DATASET_ROOT / name)
    connection.row_factory = sqlite3.Row
    return connection


def load_requests(path: Optional[Path] = None) -> List[dict]:
    request_path = path or DATASET_ROOT / "marketing_requests.csv"
    with request_path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_request(case_id: str, path: Optional[Path] = None) -> dict:
    candidates = load_requests(path)
    if path is None:
        candidates += load_requests(DATASET_ROOT / "sample_marketing_requests.csv")
    for request in candidates:
        if request["case_id"] == case_id:
            return request
    raise KeyError("Unknown case_id: {}".format(case_id))


def load_sample_requests() -> List[dict]:
    return load_requests(DATASET_ROOT / "sample_marketing_requests.csv")


def _reported_at_or_before(row: sqlite3.Row, as_of: str, date_field: str = "reported_on") -> bool:
    value = row[date_field]
    return value is not None and value <= as_of


def _settled_by(row: sqlite3.Row, as_of: str) -> bool:
    count = row["count"]
    settles_on = row["settles_on"]
    return count is not None and (settles_on is None or settles_on <= as_of)


def _latest_rows(rows: Iterable[sqlite3.Row], date_field: str) -> sqlite3.Row:
    available = list(rows)
    if not available:
        return None
    return max(available, key=lambda row: row[date_field] or "")


def build_evidence_pack(case_id: str, as_of: Optional[str] = None) -> dict:
    request = load_request(case_id)
    cutoff = as_of or request["as_of"]

    with _connect("case_scopes.sqlite") as connection:
        scope_rows = connection.execute(
            "SELECT * FROM case_scopes WHERE case_id = ?", (case_id,)
        ).fetchall()

    scopes = [dict(row) for row in scope_rows]
    scope_ids = [scope["scope_id"] for scope in scopes]
    deliveries: List[dict] = []
    source_ids = {case_id}

    for scope in scopes:
        scope_id = scope["scope_id"]
        source_ids.add(scope_id if str(scope_id).startswith("scope_") else "scope_{}".format(scope_id))
        with _connect("delivery_report.sqlite") as connection:
            delivery_rows = connection.execute(
                "SELECT * FROM delivery_report WHERE scope_id = ? AND delivery_date <= ?",
                (scope["scope_id"], cutoff),
            ).fetchall()

        for delivery_row in delivery_rows:
            delivery = dict(delivery_row)
            delivery_id = delivery["delivery_id"]
            source_ids.add(delivery_id if str(delivery_id).startswith("delivery_") else "delivery_{}".format(delivery_id))

            with _connect("ads.sqlite") as connection:
                ad_row = connection.execute(
                    "SELECT * FROM ads WHERE ad_id = ?", (delivery["ad_id"],)
                ).fetchone()
            delivery["ad"] = dict(ad_row) if ad_row else None
            if ad_row:
                source_ids.add(_normalize_source_id(delivery["ad_id"], "ad"))

            with _connect("outcome_reports.sqlite") as connection:
                outcome_rows = connection.execute(
                    """
                    SELECT * FROM outcome_reports
                    WHERE delivery_id = ? AND reported_on <= ?
                    """,
                    (delivery_id, cutoff),
                ).fetchall()

            matching_outcomes = [
                row for row in outcome_rows if row["event"] == request["success_event"]
            ]
            latest_outcome = _latest_rows(matching_outcomes, "reported_on")
            if latest_outcome:
                outcome = dict(latest_outcome)
                count = outcome["count"]
                status = (
                    "confirmed"
                    if count is not None
                    and (outcome["settles_on"] is None or outcome["settles_on"] <= cutoff)
                    else "pending" if outcome["reported_on"] <= cutoff else "unavailable"
                )
                delivery["outcome"] = {
                    "report_id": outcome["report_id"],
                    "event": outcome["event"],
                    "count": count,
                    "reported_on": outcome["reported_on"],
                    "settles_on": outcome["settles_on"],
                    "measurement_definition": outcome["measurement_definition"],
                    "status": status,
                }
                source_ids.add(_normalize_source_id(outcome["report_id"], "outcome-report"))
            else:
                delivery["outcome"] = {
                    "report_id": None,
                    "event": request["success_event"],
                    "count": None,
                    "reported_on": None,
                    "settles_on": None,
                    "measurement_definition": None,
                    "status": "unavailable",
                }

            with _connect("secondary_reports.sqlite") as connection:
                secondary_rows = connection.execute(
                    """
                    SELECT * FROM secondary_reports
                    WHERE delivery_id = ? AND reported_on <= ?
                    """,
                    (delivery_id, cutoff),
                ).fetchall()

            matching_secondary = [
                row for row in secondary_rows if row["metric"] == request["secondary_metric"]
            ]
            latest_secondary = _latest_rows(matching_secondary, "reported_on")
            if latest_secondary:
                secondary = dict(latest_secondary)
                numerator = secondary["numerator"]
                denominator = secondary["denominator"]
                settles_on = secondary["settles_on"]
                if numerator is not None and denominator not in (None, 0) and (
                    settles_on is None or settles_on <= cutoff
                ):
                    status = "confirmed"
                elif secondary["reported_on"] <= cutoff and (
                    numerator is None or (settles_on is not None and settles_on > cutoff)
                ):
                    status = "pending"
                else:
                    status = "unavailable"
                delivery["secondary"] = {
                    "report_id": secondary["report_id"],
                    "metric": secondary["metric"],
                    "numerator": numerator,
                    "denominator": denominator,
                    "window_days": secondary["window_days"],
                    "reported_on": secondary["reported_on"],
                    "settles_on": settles_on,
                    "status": status,
                }
                source_ids.add(_normalize_source_id(secondary["report_id"], "secondary-report"))
            else:
                delivery["secondary"] = {
                    "report_id": None,
                    "metric": request["secondary_metric"],
                    "numerator": None,
                    "denominator": None,
                    "window_days": None,
                    "reported_on": None,
                    "settles_on": None,
                    "status": "unavailable",
                }

            spend = delivery["spend_usd"]
            count = delivery["outcome"]["count"]
            if spend is not None and count not in (None, 0):
                primary_value = spend / count
            elif count == 0:
                primary_value = None
            else:
                primary_value = None

            delivery["metrics"] = {
                "primary": {
                    "name": request["objective"],
                    "value": primary_value,
                    "numerator": count,
                    "denominator": spend,
                    "status": delivery["outcome"]["status"] if count is not None else "unavailable",
                },
                "secondary": {
                    "name": request["secondary_metric"],
                    "value": (
                        delivery["secondary"]["numerator"] * 100.0
                        / delivery["secondary"]["denominator"]
                        if delivery["secondary"]["numerator"] is not None
                        and delivery["secondary"]["denominator"] not in (None, 0)
                        else None
                    ),
                    "numerator": delivery["secondary"]["numerator"],
                    "denominator": delivery["secondary"]["denominator"],
                    "status": delivery["secondary"]["status"],
                },
            }

            deliveries.append(delivery)

    ab_tests: List[dict] = []
    if deliveries:
        delivery_ids = [delivery["delivery_id"] for delivery in deliveries]
        placeholders = ",".join("?" for _ in delivery_ids)
        with _connect("ab_tests.sqlite") as connection:
            ab_rows = connection.execute(
                """
                SELECT * FROM ab_tests
                WHERE delivery_id IN ({})
                  AND reported_on <= ?
                """.format(placeholders),
                delivery_ids + [cutoff],
            ).fetchall()
        for ab_row in ab_rows:
            ab_test = dict(ab_row)
            ab_tests.append(ab_test)
            comparison_id = ab_test["comparison_id"]
            source_ids.add(_normalize_source_id(comparison_id, "ab-test"))

    with _connect("ad_limits.sqlite") as connection:
        limit_placeholders = ",".join("?" for _ in scope_ids)
        if scope_ids:
            limit_rows = connection.execute(
                """
                SELECT * FROM ad_limits
                WHERE scope_id IN ({})
                  AND effective_on <= ?
                  AND reported_on <= ?
                ORDER BY effective_on DESC, reported_on DESC
                """.format(limit_placeholders),
                scope_ids + [cutoff, cutoff],
            ).fetchall()
        else:
            limit_rows = []

    ad_limits = []
    seen_limits = set()
    for row in limit_rows:
        key = (row["scope_id"], row["ad_id"])
        if key in seen_limits:
            continue
        seen_limits.add(key)
        limit = dict(row)
        ad_limits.append(limit)
        source_ids.add(_normalize_source_id(limit["limit_id"], "ad-limit"))

    for scope in scopes:
        scope_ad_limits = [
            limit for limit in ad_limits if limit["scope_id"] == scope["scope_id"]
        ]
        scope["ad_limits"] = scope_ad_limits

    video_segments = []
    if deliveries:
        delivery_ids = [delivery["delivery_id"] for delivery in deliveries]
        placeholders = ",".join("?" for _ in delivery_ids)
        with _connect("video_segment_metrics.sqlite") as connection:
            segment_rows = connection.execute(
                """
                SELECT * FROM video_segment_metrics
                WHERE delivery_id IN ({})
                  AND reported_on <= ?
                """.format(placeholders),
                delivery_ids + [cutoff],
            ).fetchall()
        for row in segment_rows:
            segment = dict(row)
            video_segments.append(segment)
            source_ids.add(_normalize_source_id(segment["segment_report_id"], "video-segment"))

    return {
        "case_id": case_id,
        "as_of": cutoff,
        "request": request,
        "scopes": scopes,
        "deliveries": deliveries,
        "ab_tests": ab_tests,
        "ad_limits": ad_limits,
        "video_segments": video_segments,
        "source_ids": sorted(source_ids),
    }
