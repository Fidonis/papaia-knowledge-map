"""HTTP surfaces next to MCP.

/api/v1/*    REST for callers without MCP (bots, workflow engines). Same OIDC
             bearer as the MCP endpoint, same role trimming — it is the MCP
             tool set in another shape, nothing more.
/admin/api/* The management UI's back end. Guarded by a static admin token
             (KM_ADMIN_TOKEN), not by OIDC: the caller is the management
             service, which checks the administrator role and audits on its
             own side. Without a configured token the admin API does not
             exist (404); so does a token that is too short or looks like a
             placeholder. It exposes the unrestricted map, aggregates of the
             telemetry and never a raw need text below the aggregation floor
             or from fewer role profiles than a refinement suggestion needs.

Request bodies are capped at 16 KB; text arguments at the service's limits
(400 on violation, 413 on an oversized body, 422 for a value that
names something unknown, e.g. a data class outside the platform scale).
"""

from __future__ import annotations

import hmac
import json
import logging
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from config import admin_token_problem
from evaluation import GoldsetError, evaluate_split, load_goldset
from mapstore.loader import MapError
from masking import mask
from rbac import strip_governance
from refine import Refiner
from service import MAX_ID_LEN, InputError, MapService, UnprocessableInput, Viewer

from .middleware import STATE_CALLER

logger = logging.getLogger(__name__)

# Needs below this many occurrences never leave the server, even aggregated.
AGGREGATION_FLOOR = 3
EVAL_HISTORY_FILE = "eval-history.jsonl"
MAX_BODY_BYTES = 16 * 1024


class _BodyTooLarge(Exception):
    pass


async def _raw_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise _BodyTooLarge
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise _BodyTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


async def _json_body(request: Request) -> dict:
    raw = await _raw_body(request)
    try:
        body = json.loads(raw or b"null")
    except (ValueError, UnicodeDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


async def _optional_fields(request: Request, allowed: tuple[str, ...]) -> dict:
    """The body of an operation whose fields are all optional. There, reading a
    broken body or a misspelled field as empty would answer a narrower question
    with the widest one (no data class: nothing left out), so both are refused.
    No body at all stays allowed."""
    raw = await _raw_body(request)
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise InputError("request body must be a JSON object") from exc
    if not isinstance(body, dict):
        raise InputError("request body must be a JSON object")
    if set(body) - set(allowed):
        raise InputError(f"request body takes only the fields {', '.join(allowed)}")
    return body


def _bad(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _handled(handler):
    """Map input errors to 400 and oversized bodies to 413."""

    async def wrapper(request: Request) -> Response:
        try:
            return await handler(request)
        except _BodyTooLarge:
            return _bad(f"request body exceeds {MAX_BODY_BYTES} bytes", 413)
        except MapError as exc:
            # The detail names the map directory: it stays in the log.
            logger.warning("knowledge map unavailable: %s", exc)
            return _bad("the knowledge map is not available", 503)
        except UnprocessableInput as exc:
            return _bad(str(exc), 422)
        except InputError as exc:
            return _bad(str(exc))

    return wrapper


def telemetry_settings(service: MapService) -> dict:
    """What the telemetry keeps and when it may surface — shown next to every
    telemetry-derived view so administrators see the rules with the data."""
    settings = service.settings
    return {
        "enabled": service.telemetry.enabled,
        "learning_mode": settings.learning_mode,
        "retention_days": settings.telemetry_retention_days,
        "min_profiles": settings.refine_min_profiles,
        "min_occurrences": settings.refine_min_occurrences,
    }


# ------------------------------------------------------------------ REST v1
def rest_routes(service: MapService) -> list[Route]:
    def viewer(request: Request) -> Viewer:
        return Viewer.of(getattr(request.state, STATE_CALLER))

    async def route(request: Request) -> Response:
        body = await _json_body(request)
        return JSONResponse(
            await service.route(
                viewer(request),
                body.get("need"),
                body.get("domain"),
                body.get("k"),
                channel="rest",
            )
        )

    async def plan(request: Request) -> Response:
        body = await _json_body(request)
        return JSONResponse(await service.plan(viewer(request), body.get("needs"), channel="rest"))

    async def agents(request: Request) -> Response:
        body = await _json_body(request)
        return JSONResponse(await service.find_agent(viewer(request), body.get("task")))

    async def topics(request: Request) -> Response:
        return JSONResponse(service.topics(viewer(request)))

    async def candidates(request: Request) -> Response:
        body = await _optional_fields(request, ("questions", "data_class"))
        return JSONResponse(
            service.candidates(viewer(request), body.get("questions"), body.get("data_class"))
        )

    async def describe(request: Request) -> Response:
        return JSONResponse(service.describe(viewer(request), request.path_params["source_id"]))

    async def outcome(request: Request) -> Response:
        body = await _json_body(request)
        for key in ("need", "source_id", "outcome"):
            if not isinstance(body.get(key), str):
                return _bad(f"{key} is required")
        return JSONResponse(
            service.record_outcome(
                viewer(request),
                body["need"],
                body["source_id"],
                body["outcome"],
                body.get("better_source_id"),
            )
        )

    return [
        Route("/api/v1/route", _handled(route), methods=["POST"]),
        Route("/api/v1/plan", _handled(plan), methods=["POST"]),
        Route("/api/v1/agents", _handled(agents), methods=["POST"]),
        Route("/api/v1/topics", _handled(topics), methods=["GET"]),
        Route("/api/v1/candidates", _handled(candidates), methods=["POST"]),
        Route("/api/v1/sources/{source_id}", _handled(describe), methods=["GET"]),
        Route("/api/v1/outcome", _handled(outcome), methods=["POST"]),
    ]


# ---------------------------------------------------------------- admin API
def summarize(service: MapService, days: int) -> dict:
    """Telemetry aggregates for the management UI."""
    per_day: dict[str, dict] = defaultdict(
        lambda: {"requests": 0, "abstentions": 0, "degraded": 0, "outcomes": 0}
    )
    codes: Counter = Counter()
    top1: Counter = Counter()
    outcomes: Counter = Counter()
    channels: Counter = Counter()
    unmatched: dict[str, dict] = {}
    min_profiles = service.settings.refine_min_profiles
    for rec in service.telemetry.events(days=days):
        day = str(rec.get("ts", ""))[:10]
        if rec.get("event") == "outcome":
            per_day[day]["outcomes"] += 1
            outcomes[str(rec.get("outcome"))] += 1
            continue
        bucket = per_day[day]
        bucket["requests"] += 1
        channels[str(rec.get("channel") or "mcp")] += 1
        if rec.get("degraded"):
            bucket["degraded"] += 1
        if rec.get("abstention"):
            bucket["abstentions"] += 1
            code = rec.get("abstention_code") or "no_match"
            codes[code] += 1
            need = rec.get("need")
            if need:
                text = mask(str(need))
                key = text.lower()
                entry = unmatched.setdefault(
                    key, {"need": text, "count": 0, "profiles": set(), "code": code}
                )
                entry["count"] += 1
                entry["profiles"].add(rec.get("roles_hash"))
        elif rec.get("shortlist"):
            top1[rec["shortlist"][0]["id"]] += 1
    total = sum(d["requests"] for d in per_day.values())
    abst = sum(d["abstentions"] for d in per_day.values())
    deg = sum(d["degraded"] for d in per_day.values())
    return {
        "window_days": days,
        "telemetry_enabled": service.telemetry.enabled,
        "telemetry": telemetry_settings(service),
        "totals": {
            "requests": total,
            "abstention_rate": round(abst / total, 3) if total else None,
            "degraded_rate": round(deg / total, 3) if total else None,
            "outcomes": sum(outcomes.values()),
        },
        "days": [{"day": day, **vals} for day, vals in sorted(per_day.items())],
        "abstention_codes": dict(codes),
        "top_sources": dict(top1.most_common()),
        "outcomes": dict(outcomes),
        "channels": dict(channels),
        "unmatched": sorted(
            (
                {
                    "need": v["need"],
                    "count": v["count"],
                    "profiles": len(v["profiles"]),
                    "code": v["code"],
                }
                for v in unmatched.values()
                # One profile (one user, or one attacker) never surfaces a
                # need text, however often it repeats it.
                if v["count"] >= AGGREGATION_FLOOR and len(v["profiles"]) >= min_profiles
            ),
            key=lambda v: -v["count"],
        )[:20],
    }


def admin_routes(service: MapService) -> list[Route]:
    settings = service.settings
    state_dir = service.telemetry.directory
    refiner = Refiner(service, decisions_dir=state_dir)
    problem = admin_token_problem(settings.admin_token)
    token = None if problem else (settings.admin_token or "").strip()
    if problem and settings.admin_token is not None:
        logger.warning("admin API disabled: KM_ADMIN_TOKEN is %s", problem)

    def authorized(request: Request) -> bool:
        if not token:
            return False
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return False
        return hmac.compare_digest(header[7:].strip().encode(), token.encode())

    def guarded(handler):
        handler = _handled(handler)

        async def wrapper(request: Request) -> Response:
            if not token:
                return _bad("not_found", 404)
            if not authorized(request):
                return JSONResponse(
                    {"error": "invalid_admin_token"},
                    status_code=401,
                    headers={"www-authenticate": 'Bearer realm="knowledge-map-admin"'},
                )
            return await handler(request)

        return wrapper

    def goldset() -> list | None:
        if not settings.goldset_path or not Path(settings.goldset_path).is_file():
            return None
        return load_goldset(settings.goldset_path)

    async def map_view(_request: Request) -> Response:
        entries = []
        for source in sorted(service.store.sources.values(), key=lambda s: s.id):
            data = strip_governance(source)
            data["kind"] = source.kind
            data["stale"] = source.stale()
            entries.append(data)
        # Manifests come from YAML, which parses timestamps into datetimes.
        payload = json.loads(
            json.dumps(
                {
                    "entries": entries,
                    "catalog": service.store.catalog_status(),
                    "settings": _public_settings(settings),
                },
                default=str,
            )
        )
        return JSONResponse(payload)

    async def simulate(request: Request) -> Response:
        body = await _json_body(request)
        need = body.get("need")
        roles = body.get("roles")
        if roles is not None and (
            not isinstance(roles, list)
            or not all(isinstance(r, str) and 0 < len(r) <= MAX_ID_LEN for r in roles)
        ):
            return _bad("roles must be null or a list of role names")
        viewer = Viewer(roles=None if roles is None else frozenset(roles))
        routed = await service.route(viewer, need, body.get("domain"), body.get("k"), record=False)
        agents = await service.find_agent(viewer, need, k=2)
        return JSONResponse({**routed, "agents": agents["agents"]})

    async def probe(request: Request) -> Response:
        body = await _json_body(request)
        result = await service.probe(body.get("entry"), body.get("questions"), body.get("replaces"))
        return JSONResponse(result)

    async def stats(request: Request) -> Response:
        try:
            days = max(1, min(int(request.query_params.get("days", "14")), 365))
        except ValueError:
            return _bad("days must be a number")
        return JSONResponse(summarize(service, days))

    async def run_eval(_request: Request) -> Response:
        try:
            questions = goldset()
        except GoldsetError as exc:
            return _bad(str(exc), 422)
        if not questions:
            return _bad("no gold set configured (KM_GOLDSET_PATH)", 404)
        result = await evaluate_split(service, questions)
        result["at"] = datetime.now(UTC).isoformat()
        if state_dir is not None:
            try:
                state_dir.mkdir(parents=True, exist_ok=True)
                summary = {k: v for k, v in result["all"].items() if k != "rows"}
                with (state_dir / EVAL_HISTORY_FILE).open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"at": result["at"], **summary}) + "\n")
            except OSError as exc:
                logger.warning("could not store eval history: %s", exc)
        return JSONResponse(result)

    async def eval_history(_request: Request) -> Response:
        rows = []
        path = state_dir / EVAL_HISTORY_FILE if state_dir else None
        if path and path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines()[-50:]:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return JSONResponse({"runs": rows})

    async def gold(_request: Request) -> Response:
        try:
            questions = goldset() or []
        except GoldsetError as exc:
            return _bad(str(exc), 422)
        return JSONResponse(
            {
                "path": settings.goldset_path,
                "questions": [
                    {
                        "q": q.q,
                        "kind": q.kind,
                        "expect": list(q.expect),
                        "roles": sorted(q.roles) if q.roles is not None else None,
                        "holdout": q.holdout,
                    }
                    for q in questions
                ],
            }
        )

    async def suggestions(request: Request) -> Response:
        try:
            days = max(1, min(int(request.query_params.get("days", "28")), 365))
            questions = goldset()
        except (ValueError, GoldsetError) as exc:
            return _bad(str(exc), 422)
        items = await refiner.suggestions(days, questions)
        return JSONResponse(
            {
                "suggestions": items,
                "learning_mode": settings.learning_mode,
                "telemetry": telemetry_settings(service),
            }
        )

    async def decide(request: Request) -> Response:
        body = await _json_body(request)
        try:
            record = refiner.decide(request.path_params["sid"], str(body.get("decision")))
        except ValueError as exc:
            return _bad(str(exc))
        return JSONResponse({"id": request.path_params["sid"], **record})

    return [
        Route("/admin/api/map", guarded(map_view), methods=["GET"]),
        Route("/admin/api/simulate", guarded(simulate), methods=["POST"]),
        Route("/admin/api/probe", guarded(probe), methods=["POST"]),
        Route("/admin/api/stats", guarded(stats), methods=["GET"]),
        Route("/admin/api/goldset", guarded(gold), methods=["GET"]),
        Route("/admin/api/eval", guarded(run_eval), methods=["POST"]),
        Route("/admin/api/eval/history", guarded(eval_history), methods=["GET"]),
        Route("/admin/api/suggestions", guarded(suggestions), methods=["GET"]),
        Route("/admin/api/suggestions/{sid}/decision", guarded(decide), methods=["POST"]),
    ]


def _public_settings(settings) -> dict:
    return {
        "abstention_threshold": settings.abstention_threshold,
        "lexical_abstention_threshold": settings.lexical_abstention_threshold,
        "ambiguity_margin": settings.ambiguity_margin,
        "route_undeclared": settings.route_undeclared,
        "telemetry_retention_days": settings.telemetry_retention_days,
        "learning_mode": settings.learning_mode,
        "refine_min_profiles": settings.refine_min_profiles,
        "refine_min_occurrences": settings.refine_min_occurrences,
        "embedder": "api" if settings.effective_ranking == "embedding" else "lexical",
        "embedding_model": (
            settings.embedding_model if settings.effective_ranking == "embedding" else None
        ),
        "audiences": [settings.oidc_audience],
        "goldset_configured": bool(settings.goldset_path),
    }
