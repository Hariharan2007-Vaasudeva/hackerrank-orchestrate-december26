import hashlib
import json
import subprocess
from pathlib import Path
from typing import Dict, Optional

from loaders import DATASET_ROOT, build_evidence_pack
from llm import MODEL_NAME, generate_json


_CREATIVE_CACHE = DATASET_ROOT / "_creative_cache"


def get_brief(case_id: str) -> dict:
    if str(case_id).startswith("campaign_"):
        campaign_id = str(case_id)
        brief = None
        for brief_path in (DATASET_ROOT / "campaign_briefs").glob("*.md"):
            text = brief_path.read_text(encoding="utf-8")
            if "`{}`".format(campaign_id) in text:
                brief = text
                break
        return {
            "campaign_id": campaign_id,
            "brief": brief,
            "source_ids": [campaign_id],
        }

    pack = build_evidence_pack(case_id)
    request = pack["request"]
    campaign_id = request["campaign_id"]
    brief = None
    for brief_path in (DATASET_ROOT / "campaign_briefs").glob("*.md"):
        text = brief_path.read_text(encoding="utf-8")
        if "`{}`".format(campaign_id) in text:
            brief = text
            break
    return {
        "case_id": case_id,
        "campaign_id": campaign_id,
        "brief": brief,
        "request": request,
        "as_of": pack["as_of"],
        "source_ids": [case_id],
    }


def get_scope_options(case_id: str) -> dict:
    pack = build_evidence_pack(case_id)
    return {
        "scopes": pack["scopes"],
        "ad_limits": pack["ad_limits"],
        "source_ids": [
            source_id
            for source_id in pack["source_ids"]
            if source_id.startswith("scope_") or source_id.startswith("ad-limit_")
        ],
    }


def get_metrics(
    ad_id: Optional[str] = None,
    scope_id: Optional[str] = None,
    as_of: Optional[str] = None,
    case_id: Optional[str] = None,
    ad_variant_id: Optional[str] = None,
) -> dict:
    if case_id is None and str(ad_id).startswith("case_"):
        case_id = ad_id
        ad_id = ad_variant_id
    if ad_id is None:
        ad_id = ad_variant_id
    if case_id is None:
        import sqlite3
        from loaders import load_requests, load_sample_requests
        if scope_id is not None:
            scope_ids = [scope_id]
        else:
            delivery_db = sqlite3.connect(DATASET_ROOT / "delivery_report.sqlite")
            scope_ids = [
                row[0] for row in delivery_db.execute(
                    "SELECT DISTINCT scope_id FROM delivery_report WHERE ad_id = ? "
                    "AND (? IS NULL OR delivery_date <= ?)",
                    (ad_id, as_of, as_of),
                )
            ]
            delivery_db.close()
        if scope_ids:
            placeholders = ",".join("?" for _ in scope_ids)
            scope_db = sqlite3.connect(DATASET_ROOT / "case_scopes.sqlite")
            case_ids = {
                row[0] for row in scope_db.execute(
                    "SELECT DISTINCT case_id FROM case_scopes WHERE scope_id IN ({}) "
                    "AND case_id IS NOT NULL".format(placeholders),
                    scope_ids,
                )
            }
            scope_db.close()
            request_map = {
                row["case_id"]: row
                for row in load_requests() + load_sample_requests()
            }
            for candidate_id in case_ids:
                request = request_map.get(candidate_id)
                if request is None:
                    continue
                pack = build_evidence_pack(candidate_id, as_of or request["as_of"])
                if any(
                    delivery["ad_id"] == ad_id
                    and (scope_id is None or delivery["scope_id"] == scope_id)
                    for delivery in pack["deliveries"]
                ):
                    case_id = candidate_id
                    break
        if case_id is None:
            return {"ad_id": ad_id, "scope_id": scope_id, "as_of": as_of, "deliveries": [], "source_ids": []}
    pack = build_evidence_pack(case_id, as_of)
    deliveries = [
        delivery
        for delivery in pack["deliveries"]
        if (scope_id is None or delivery["scope_id"] == scope_id)
        and (ad_id is None or delivery["ad_id"] == ad_id)
    ]
    return {
        "case_id": case_id,
        "as_of": pack["as_of"],
        "deliveries": deliveries,
        "source_ids": pack["source_ids"],
    }


def get_ab_test(
    case_id: Optional[str] = None,
    comparison_id: Optional[str] = None,
    as_of: Optional[str] = None,
) -> dict:
    if case_id and str(case_id).startswith("ab-test_") and comparison_id is None:
        comparison_id = case_id
        case_id = None
    if case_id is None and comparison_id:
        import sqlite3
        comparison_db = sqlite3.connect(DATASET_ROOT / "ab_tests.sqlite")
        delivery_ids = [
            row[0] for row in comparison_db.execute(
                "SELECT DISTINCT delivery_id FROM ab_tests WHERE comparison_id = ? "
                "AND (? IS NULL OR reported_on <= ?)",
                (comparison_id, as_of, as_of),
            )
        ]
        comparison_db.close()
        if delivery_ids:
            placeholders = ",".join("?" for _ in delivery_ids)
            delivery_db = sqlite3.connect(DATASET_ROOT / "delivery_report.sqlite")
            scope_ids = [
                row[0] for row in delivery_db.execute(
                    "SELECT DISTINCT scope_id FROM delivery_report WHERE delivery_id IN ({})".format(placeholders),
                    delivery_ids,
                )
            ]
            delivery_db.close()
            if scope_ids:
                scope_placeholders = ",".join("?" for _ in scope_ids)
                scopes_db = sqlite3.connect(DATASET_ROOT / "case_scopes.sqlite")
                case_ids = {
                    row[0] for row in scopes_db.execute(
                        "SELECT DISTINCT case_id FROM case_scopes WHERE scope_id IN ({}) "
                        "AND case_id IS NOT NULL".format(scope_placeholders),
                        scope_ids,
                    )
                }
                scopes_db.close()
                from loaders import load_requests, load_sample_requests
                known_requests = {
                    row["case_id"]: row
                    for row in load_requests() + load_sample_requests()
                }
                for candidate_id in case_ids:
                    if candidate_id in known_requests:
                        candidate_as_of = as_of or known_requests[candidate_id]["as_of"]
                        pack = build_evidence_pack(candidate_id, candidate_as_of)
                        if any(
                            row["comparison_id"] == comparison_id
                            for row in pack["ab_tests"]
                        ):
                            case_id = candidate_id
                            break
    if case_id is None:
        return {
            "case_id": None,
            "comparison_id": comparison_id,
            "as_of": as_of,
            "comparisons": [],
            "source_ids": [],
        }
    pack = build_evidence_pack(case_id, as_of)
    comparisons = [
        test
        for test in pack["ab_tests"]
        if comparison_id is None or test["comparison_id"] == comparison_id
    ]
    return {
        "case_id": case_id,
        "as_of": pack["as_of"],
        "comparisons": comparisons,
        "source_ids": [
            test["comparison_id"] for test in comparisons
        ],
    }


def get_video_segments(
    delivery_id: str,
    ad_variant_id: Optional[str] = None,
    scope_id: Optional[str] = None,
    case_id: Optional[str] = None,
) -> dict:
    if case_id is None and str(delivery_id).startswith("case_"):
        case_id = delivery_id
        delivery_id = ad_variant_id
    if case_id is None:
        from loaders import load_requests, load_sample_requests
        segments = []
        cutoff = None
        for request in load_requests() + load_sample_requests():
            pack = build_evidence_pack(request["case_id"])
            found = [
                segment for segment in pack["video_segments"]
                if segment["delivery_id"] == delivery_id
            ]
            if found:
                segments = found
                cutoff = pack["as_of"]
                case_id = request["case_id"]
                break
        return {"delivery_id": delivery_id, "as_of": cutoff, "segments": segments}

    pack = build_evidence_pack(case_id)
    segments = [
        segment
        for segment in pack["video_segments"]
        if any(
            delivery["delivery_id"] == segment["delivery_id"]
            and delivery["ad_id"] == ad_variant_id
            and (scope_id is None or delivery["scope_id"] == scope_id)
            for delivery in pack["deliveries"]
        )
    ]
    return {"case_id": case_id, "as_of": pack["as_of"], "segments": segments}


def inspect_creative(
    case_id: Optional[str] = None,
    ad_variant_id: Optional[str] = None,
    media_path: Optional[str] = None,
) -> dict:
    if ad_variant_id is None:
        media_path = media_path or case_id
        case_id = ""
        pack = {"deliveries": [], "video_segments": []}
        ad = None
    else:
        pack = build_evidence_pack(case_id)
        ad = next(
            (
                delivery["ad"]
                for delivery in pack["deliveries"]
                if delivery["ad_id"] == ad_variant_id and delivery["ad"]
            ),
            None,
        )
    if ad is None:
        if media_path is None:
            return {
                "ad_variant_id": ad_variant_id,
                "observation": None,
                "reference": None,
                "source_id": None,
                "cache_key": None,
            }
        ad = {"ad_copy": None, "cta": None}

    media_path = media_path or ad["media_path"]
    relative = (DATASET_ROOT / "media" / media_path).resolve()
    if not relative.is_file():
        relative = (DATASET_ROOT / media_path).resolve()
    if not relative.is_file():
        return {
            "ad_variant_id": ad_variant_id,
            "observation": None,
            "reference": None,
            "source_id": None,
            "cache_key": None,
            "error": "Creative media path is missing or does not resolve to a file.",
        }

    digest = hashlib.sha256(relative.read_bytes()).hexdigest()
    _CREATIVE_CACHE.mkdir(parents=True, exist_ok=True)
    cache_path = _CREATIVE_CACHE / "{}-{}.json".format(MODEL_NAME, digest)
    if cache_path.exists():
        return json.loads(cache_path.read_text(encoding="utf-8"))

    image_parts = []
    frame_times = []
    if relative.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        mime_type = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
        }[relative.suffix.lower()]
        image_parts.append({
            "data": relative.read_bytes(),
            "mime_type": mime_type,
        })
    elif relative.suffix.lower() == ".mp4":
        segment_rows = [
            segment for segment in pack["video_segments"]
            if any(
                delivery["delivery_id"] == segment["delivery_id"]
                and delivery["ad_id"] == ad_variant_id
                for delivery in pack["deliveries"]
            )
        ]
        times = sorted({
            max(0.0, (int(segment["segment_start_ms"]) + int(segment["segment_end_ms"])) / 2000.0)
            for segment in segment_rows
        })
        if not times:
            times = [0.0, 1.0, 2.0]
        ffmpeg = __import__("imageio_ffmpeg").get_ffmpeg_exe()
        for timestamp in times[:3]:
            result = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error",
                    "-ss", str(timestamp), "-i", str(relative),
                    "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if result.returncode == 0 and result.stdout:
                image_parts.append({"data": result.stdout, "mime_type": "image/jpeg"})
                frame_times.append(timestamp)

    if not image_parts:
        return {
            "ad_variant_id": ad_variant_id,
            "observation": None,
            "reference": media_path,
            "source_id": ad_variant_id,
            "cache_key": digest,
            "error": "No image data could be read from this creative asset.",
        }

    prompt = (
        "Inspect the supplied ad image or video frames. Return JSON with keys "
        "observation, visible_text, opening_scene, product_or_offer, potential_issue. "
        "Describe only visible details and explicitly state uncertainty. Do not infer "
        "performance; the accompanying metadata identifies the creative asset. "
        "Metadata: " + json.dumps({
            "ad_variant_id": ad_variant_id,
            "media_path": media_path,
            "copy": ad.get("ad_copy"),
            "cta": ad.get("cta"),
            "frame_count": len(image_parts),
            "frame_timestamps_seconds": frame_times,
        }, ensure_ascii=False, separators=(",", ":"))
    )
    result = generate_json(prompt, "creative_vision", case_id, image_parts)
    if result.get("_error"):
        return {
            "ad_variant_id": ad_variant_id,
            "observation": None,
            "reference": media_path,
            "source_id": None if ad_variant_id is None else (
                ad_variant_id if str(ad_variant_id).startswith("ad_")
                else "ad_{}".format(ad_variant_id)
            ),
            "cache_key": digest,
            "error": result["_error"],
        }
    observation = {
        "ad_variant_id": ad_variant_id,
        "observation": result.get("observation"),
        "visible_text": result.get("visible_text"),
        "opening_scene": result.get("opening_scene"),
        "product_or_offer": result.get("product_or_offer"),
        "potential_issue": result.get("potential_issue"),
        "reference": media_path,
        "source_id": None if ad_variant_id is None else (
            ad_variant_id if str(ad_variant_id).startswith("ad_")
            else "ad_{}".format(ad_variant_id)
        ),
        "cache_key": digest,
    }
    cache_path.write_text(json.dumps(observation, separators=(",", ":")), encoding="utf-8")
    return observation


def submit_plan(plan: dict) -> dict:
    from validator import validate_plan

    case_id = plan["case_id"]
    return validate_plan(case_id, plan)
