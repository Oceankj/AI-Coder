"""Read-only projection of normalized gateway records for Canvas."""

from fastapi import APIRouter, Query, Request

from ai_coder.api.errors import ApiError
from ai_coder.storage.records import JsonlRecords

router = APIRouter(prefix="/api/llm")
EVENTS = {"started", "completed", "failed", "cancelled"}
VISIBLE_FIELDS = (
    "callId", "requestId", "caller", "role", "model", "resolvedModel", "status", "providerStatus",
    "providerErrorType", "durationMs", "providerMs", "inputTokens", "outputTokens", "totalTokens", "errorCode", "event",
)


@router.get("/records")
async def records(request: Request, limit: int = Query(default=100, ge=1, le=200)):
    try:
        rows = await JsonlRecords(request.app.state.generation.settings.llm_record_path).read_recent()
    except OSError:
        raise ApiError(503, "RECORDS_UNAVAILABLE", "Could not read AI call records.") from None
    calls = {}
    for row in reversed(rows):
        call_id, event = row.get("callId"), row.get("event")
        if not isinstance(call_id, str) or not call_id or not isinstance(event, str) or event not in EVENTS or not isinstance(row.get("timestamp"), str):
            continue
        call = calls.setdefault(call_id, {**dict.fromkeys(VISIBLE_FIELDS), "startedAt": None, "finishedAt": None})
        call.update({key: row[key] for key in VISIBLE_FIELDS if key in row})
        call["startedAt" if event == "started" else "finishedAt"] = row["timestamp"]
    return sorted(calls.values(), key=lambda row: row["startedAt"] or row["finishedAt"], reverse=True)[:limit]
