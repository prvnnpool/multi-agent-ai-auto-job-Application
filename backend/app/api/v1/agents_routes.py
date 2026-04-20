"""
Agent control routes — /api/v1/agents/

Endpoints:
  POST /scout/start    — Kick off the ScoutAgent as a Celery task
  GET  /scout/status   — Poll the status of a running scout task
  POST /scout/cancel   — Request cancellation of the scout task
  GET  /scout/jobs     — Return PENDING applications found by scout
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from flask import Blueprint, Response, current_app, g, jsonify, request, stream_with_context
from flask_jwt_extended import decode_token, get_jwt_identity, jwt_required

from app.repositories.application_repository import ApplicationRepository
from app.schemas.agent_schema import ScoutStartSchema, ScoutStatusSchema
from app.schemas.application_schema import ApplicationSchema

agents_bp = Blueprint("agents", __name__)

_start_schema = ScoutStartSchema()
_status_schema = ScoutStatusSchema()
_app_schema = ApplicationSchema()

_SCOUT_TASK_KEY = "scout_task_id:{user_id}"


def _ok(data=None, message="OK", status_code: int = 200) -> tuple:
    request_id = getattr(g, "request_id", "unknown")
    body = {
        "status": "success",
        "code": "OK",
        "message": message,
        "data": data,
        "meta": {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "request_id": request_id,
        },
        "errors": [],
    }
    return jsonify(body), status_code


def _get_redis():
    return current_app.extensions.get("redis_client")


# ---------------------------------------------------------------------------
# Scout endpoints
# ---------------------------------------------------------------------------


@agents_bp.post("/scout/start")
@jwt_required()
def scout_start():
    """
    Start the ScoutAgent for the authenticated user.

    If a scout task is already running, returns 409 Conflict.
    """
    user_id = str(get_jwt_identity())
    redis = _get_redis()

    # Check for existing running task
    task_key = _SCOUT_TASK_KEY.format(user_id=user_id)
    if redis:
        existing_task_id = redis.get(task_key)
        if existing_task_id:
            existing_task_id = existing_task_id.decode() if isinstance(existing_task_id, bytes) else existing_task_id
            from celery.result import AsyncResult
            result = AsyncResult(existing_task_id)
            # PENDING with no result backend entry means the task is stale/expired — clear it
            if result.state == "PENDING" and result.result is None:
                redis.delete(task_key)
            elif result.state in ("STARTED", "RECEIVED"):
                return jsonify({
                    "status": "error",
                    "code": "SCOUT_ALREADY_RUNNING",
                    "message": "A scout task is already running. Cancel it first or wait for it to complete.",
                    "data": {"task_id": existing_task_id},
                    "meta": {"timestamp": datetime.now(timezone.utc).isoformat(), "request_id": getattr(g, "request_id", "unknown")},
                    "errors": [],
                }), 409

    data = _start_schema.load(request.get_json(force=True, silent=True) or {})

    from app.agents.tasks import scout_task
    task = scout_task.delay(
        user_id,
        sources=data.get("sources"),
        max_jobs=data.get("max_jobs", 50),
    )

    # Store task ID in Redis with 4-hour TTL
    if redis:
        redis.setex(task_key, 4 * 3600, task.id)

    return _ok(
        data={"task_id": task.id, "status": "RUNNING"},
        message="Scout agent started.",
        status_code=202,
    )


@agents_bp.get("/scout/status")
@jwt_required()
def scout_status():
    """Return the current status of the user's scout task."""
    user_id = str(get_jwt_identity())
    redis = _get_redis()

    task_key = _SCOUT_TASK_KEY.format(user_id=user_id)
    task_id = None
    if redis:
        raw = redis.get(task_key)
        if raw:
            task_id = raw.decode() if isinstance(raw, bytes) else raw

    if not task_id:
        return _ok(
            data=_status_schema.dump({"status": "idle", "task_id": None, "jobs_found": 0}),
            message="No active scout task.",
        )

    from celery.result import AsyncResult
    result = AsyncResult(task_id)

    # Map Celery states to our status vocabulary (lowercase for frontend)
    state_map = {
        "PENDING": "running",
        "RECEIVED": "running",
        "STARTED": "running",
        "SUCCESS": "completed",
        "FAILURE": "failed",
        "REVOKED": "idle",
        "RETRY": "running",
    }
    status = state_map.get(result.state, "idle")
    jobs_found = 0
    error = None

    if result.state == "SUCCESS" and isinstance(result.result, dict):
        jobs_found = result.result.get("jobs_found", 0)
    elif result.state == "FAILURE":
        error = str(result.result)

    payload = {
        "task_id": task_id,
        "status": status,
        "jobs_found": jobs_found,
        "error": error,
    }
    return _ok(data=_status_schema.dump(payload), message="Scout status retrieved.")


@agents_bp.post("/scout/cancel")
@jwt_required()
def scout_cancel():
    """Request cancellation of the running scout task."""
    user_id = str(get_jwt_identity())
    redis = _get_redis()

    task_key = _SCOUT_TASK_KEY.format(user_id=user_id)
    task_id = None
    if redis:
        raw = redis.get(task_key)
        if raw:
            task_id = raw.decode() if isinstance(raw, bytes) else raw
            redis.delete(task_key)

    if not task_id:
        return _ok(message="No active scout task to cancel.")

    from celery.result import AsyncResult
    AsyncResult(task_id).revoke(terminate=True)

    return _ok(data={"task_id": task_id}, message="Scout task cancellation requested.")


@agents_bp.get("/scout/stream")
def scout_stream():
    """
    SSE endpoint — streams newly discovered jobs in real-time.

    Auth: JWT passed as ?token= query param (EventSource doesn't support headers).
    Sends:
      data: <job JSON>        — new job found
      event: heartbeat        — keep-alive every 5 s
      event: done             — scout finished or failed
    """
    token = request.args.get("token", "")
    # Timestamp to only stream jobs created after stream opened
    since_str = request.args.get("since", "")

    try:
        decoded = decode_token(token)
        user_id = str(decoded["sub"])
    except Exception:
        def _unauth():
            yield "event: error\ndata: {\"message\": \"Unauthorized\"}\n\n"
        return Response(stream_with_context(_unauth()), mimetype="text/event-stream"), 401

    try:
        since_dt = datetime.fromisoformat(since_str) if since_str else datetime.now(timezone.utc)
    except ValueError:
        since_dt = datetime.now(timezone.utc)

    app_ctx = current_app._get_current_object()  # type: ignore[attr-defined]

    @stream_with_context
    def generate():
        seen_ids: set[str] = set()
        heartbeat_counter = 0

        with app_ctx.app_context():
            repo = ApplicationRepository()
            redis = app_ctx.extensions.get("redis_client")
            task_key = _SCOUT_TASK_KEY.format(user_id=user_id)

            while True:
                # Fetch recent apps for this user
                apps, _ = repo.list_for_user(
                    user_id=user_id,
                    page=1,
                    limit=100,
                    sort_by="recent",
                )

                for app_obj in apps:
                    app_id = str(app_obj.id)
                    if app_id in seen_ids:
                        continue
                    # Only stream apps created after stream opened
                    created = app_obj.created_at
                    if created and created.replace(tzinfo=timezone.utc) >= since_dt.replace(tzinfo=timezone.utc):
                        seen_ids.add(app_id)
                        yield f"data: {json.dumps(app_obj.to_dict())}\n\n"

                # Heartbeat every 5 cycles (10 s)
                heartbeat_counter += 1
                if heartbeat_counter % 5 == 0:
                    yield "event: heartbeat\ndata: {}\n\n"

                # Check if task is done
                done = False
                if redis:
                    raw = redis.get(task_key)
                    if raw:
                        task_id = raw.decode() if isinstance(raw, bytes) else raw
                        from celery.result import AsyncResult
                        result = AsyncResult(task_id)
                        if result.state in ("SUCCESS", "FAILURE", "REVOKED"):
                            done = True
                    else:
                        # Key gone — task completed and key expired
                        done = True

                if done:
                    yield f"event: done\ndata: {{\"jobs_found\": {len(seen_ids)}}}\n\n"
                    break

                time.sleep(2)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@agents_bp.get("/scout/jobs")
@jwt_required()
def scout_jobs():
    """Return the PENDING applications discovered by the scout."""
    user_id = str(get_jwt_identity())

    try:
        page = max(1, int(request.args.get("page", 1)))
        limit = min(100, max(1, int(request.args.get("limit", 20))))
    except (TypeError, ValueError):
        page, limit = 1, 20

    repo = ApplicationRepository()
    apps, total = repo.list_for_user(
        user_id=user_id,
        status="PENDING",
        page=page,
        limit=limit,
    )

    has_next = (page * limit) < total
    return jsonify({
        "status": "success",
        "code": "OK",
        "message": "Scout jobs retrieved.",
        "data": {
            "items": [_app_schema.dump(a) for a in apps],
            "total": total,
        },
        "meta": {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "request_id": getattr(g, "request_id", "unknown"),
            "pagination": {"page": page, "limit": limit, "total": total, "has_next": has_next},
        },
        "errors": [],
    }), 200
