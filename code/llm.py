import json
import os
from pathlib import Path
import threading
import time
from typing import Dict

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODEL_NAME = "gemini-3.5-flash-lite"
USAGE_PATH = Path(__file__).resolve().parent / "model_usage.jsonl"
_REQUEST_LOCK = threading.Lock()
_LAST_REQUEST_AT = 0.0
MIN_REQUEST_INTERVAL_SECONDS = 4.1


def _client():
    load_dotenv(PROJECT_ROOT / ".env")
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None
    from google import genai
    return genai.Client(api_key=api_key)


def generate_json(prompt: str, purpose: str, case_id: str, image_parts=None) -> Dict:
    global _LAST_REQUEST_AT
    if os.getenv("ORCHESTRATE_LLM_OFFLINE", "").lower() in ("1", "true", "yes"):
        record = {
            "case_id": case_id,
            "purpose": purpose,
            "provider": "Google",
            "model": MODEL_NAME,
            "input_tokens": 0,
            "output_tokens": 0,
            "error": "OfflineMode",
            "message": "Model call skipped because ORCHESTRATE_LLM_OFFLINE is enabled.",
        }
        USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        return {"_error": record["message"]}
    client = _client()
    if client is None:
        return {
            "_error": "Gemini client unavailable; verify GEMINI_API_KEY and google-genai installation."
        }
    try:
        from google.genai import types
        with _REQUEST_LOCK:
            now = time.monotonic()
            wait = MIN_REQUEST_INTERVAL_SECONDS - (now - _LAST_REQUEST_AT)
            if wait > 0:
                time.sleep(wait)
            _LAST_REQUEST_AT = time.monotonic()
        contents = [prompt]
        for image_part in image_parts or []:
            contents.append(
                types.Part.from_bytes(
                    data=image_part["data"],
                    mime_type=image_part["mime_type"],
                )
            )
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
            ),
        )
        usage = getattr(response, "usage_metadata", None)
        input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        record = {
            "case_id": case_id,
            "purpose": purpose,
            "provider": "Google",
            "model": MODEL_NAME,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        text = response.text.strip()
        parsed = json.loads(text)
        if isinstance(parsed, list):
            parsed = {"_list": parsed}
        if not isinstance(parsed, dict):
            return {"_error": "Model response was not a JSON object or array."}
        parsed["_usage"] = {
            "provider": "Google",
            "model": MODEL_NAME,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        return parsed
    except Exception as exc:
        message = str(exc)
        api_key = os.getenv("GEMINI_API_KEY")
        if api_key:
            message = message.replace(api_key, "[REDACTED]")
        record = {
            "case_id": case_id,
            "purpose": purpose,
            "provider": "Google",
            "model": MODEL_NAME,
            "input_tokens": 0,
            "output_tokens": 0,
            "error": type(exc).__name__,
            "message": message[:500],
        }
        USAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        return {"_error": "{}: {}".format(type(exc).__name__, message[:300])}
