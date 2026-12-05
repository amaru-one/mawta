"""The request id and the one completion event per request."""

import io
import json
import logging
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

import applog
from web import HEALTHZ_ROUTE, RequestLogMiddleware, handle


def build(capture: bool = False, level: int = logging.INFO):
    stream = io.StringIO()
    logger = applog.new_json_logger(level, stream)

    async def ok(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    async def healthz(request: Request) -> Response:
        # The test picks the status: ?status=503 plays a failing database ping.
        return Response(status_code=int(request.query_params.get("status", "200")))

    pattern = "/api/v1/classes/{classID}/students"
    app = Starlette(
        routes=[
            Route(pattern, handle(pattern, ok)),
            Route(HEALTHZ_ROUTE, handle(HEALTHZ_ROUTE, healthz)),
        ],
        middleware=[Middleware(RequestLogMiddleware, logger=logger, capture=capture)],
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return client, stream


def last_entry(stream: io.StringIO) -> dict[str, Any]:
    return json.loads(stream.getvalue().strip().splitlines()[-1])


async def test_completion_event_has_structured_fields():
    client, stream = build()
    resp = await client.get("/api/v1/classes/abc/students")
    assert resp.status_code == 200
    entry = last_entry(stream)
    assert entry["service"] == "mawta-server"
    assert entry["event"] == "http.request"
    assert entry["method"] == "GET"
    assert entry["status"] == 200
    assert "duration_ms" in entry and entry["request_id"]
    # The pattern, not the path with parameter values in it.
    assert entry["route"] == "/api/v1/classes/{classID}/students"
    assert entry["request_capture"] == entry["response_capture"] == "disabled"


async def test_x_request_id_is_propagated():
    client, stream = build()
    resp = await client.get("/api/v1/classes/abc/students", headers={"X-Request-ID": "custom"})
    assert resp.headers["x-request-id"] == "custom"
    assert last_entry(stream)["request_id"] == "custom"


async def test_unmatched_route_falls_back_to_the_path():
    client, stream = build()
    resp = await client.get("/api/v1/unknown/path")
    assert resp.status_code == 404
    assert last_entry(stream)["route"] == "/api/v1/unknown/path"


async def test_passing_healthcheck_is_logged_at_debug_only():
    client, stream = build()
    assert (await client.get(HEALTHZ_ROUTE)).status_code == 200
    assert stream.getvalue() == ""

    client, stream = build(level=logging.DEBUG)
    assert (await client.get(HEALTHZ_ROUTE)).status_code == 200
    entry = last_entry(stream)
    assert entry["level"] == "DEBUG"
    assert entry["event"] == "http.request"
    assert entry["route"] == HEALTHZ_ROUTE
    assert entry["status"] == 200


async def test_failing_healthcheck_stays_at_info():
    client, stream = build()
    assert (await client.get(HEALTHZ_ROUTE, params={"status": "503"})).status_code == 503
    entry = last_entry(stream)
    assert entry["level"] == "INFO"
    assert entry["route"] == HEALTHZ_ROUTE
    assert entry["status"] == 503


async def test_other_routes_stay_at_info():
    client, stream = build()
    assert (await client.get("/api/v1/classes/abc/students")).status_code == 200
    assert last_entry(stream)["level"] == "INFO"


def test_capture_policy():
    policy = applog.CapturePolicy(enabled=True)
    route = "/api/v1/classes/{classID}/assessments"
    body = json.dumps(
        {"kind": "produccion", "title": "secret words", "value_scale": "numeric"}
    ).encode()
    captured = policy.capture_request_body(route, "application/json", body)
    assert captured.status == applog.CAPTURE_CAPTURED
    assert captured.value == {"kind": "produccion", "value_scale": "numeric"}

    omitted = policy.capture_request_body("/api/v1/auth/login", "application/json", body)
    assert omitted.status == applog.CAPTURE_OMITTED
    assert policy.capture_request_body(route, "multipart/form-data", body).status == "omitted"
    assert policy.capture_request_body(route, "application/json", b"").status == "empty"
    assert policy.capture_request_body(route, "application/json", b"{bad").status == "invalid_json"
    big = b"x" * (applog.MAX_BODY_BYTES + 1)
    assert policy.capture_request_body(route, "application/json", big).status == "too_large"
    assert (
        applog.CapturePolicy(enabled=False)
        .capture_request_body(route, "application/json", body)
        .status
        == "disabled"
    )
