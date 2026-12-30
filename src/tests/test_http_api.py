"""REST and admin surfaces, through the real app and its auth middleware."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
import yaml
from starlette.testclient import TestClient

from auth.authz import JwksFetcher
from config import Settings
from mcp_app.server import build_authz, create_app
from tests.fakes import AUDIENCE, CHAT, ISSUER, FakeIssuer
from tests.test_service import ARCHIVE, CALENDAR, ERP, OFFER_AGENT, WIKI

ADMIN = "k7Qp2vXw9rLs4TzN8mHc3bJd"


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    map_dir = tmp_path / "map"
    (map_dir / "manifests").mkdir(parents=True)
    for entry in (WIKI, ERP, ARCHIVE, CALENDAR, OFFER_AGENT):
        (map_dir / "manifests" / f"{entry['id']}.yaml").write_text(
            yaml.safe_dump(entry, allow_unicode=True), encoding="utf-8"
        )
    gold = tmp_path / "goldset.yaml"
    gold.write_text(
        yaml.safe_dump(
            {
                "questions": [
                    {"q": "escalation procedure", "kind": "single", "expect": ["wiki.main"]},
                    {"q": "weather in Lisbon tomorrow", "kind": "abstention"},
                ]
            }
        ),
        encoding="utf-8",
    )

    # Real check chain against a local issuer: person tokens of a released
    # client, signed with a key generated for this test.
    issuer = FakeIssuer()
    allowlist = tmp_path / "azp-allowlist.json"
    allowlist.write_text(
        json.dumps({"version": 1, "audiences": {AUDIENCE: {CHAT: ["read"]}}}), encoding="utf-8"
    )
    monkeypatch.setitem(_TOKENS, "user-token", issuer.token(sub="u1", roles=["staff"]))
    monkeypatch.setitem(_TOKENS, "finance-token", issuer.token(sub="u2", roles=["finance"]))

    def make(**overrides) -> TestClient:
        params = {
            "map_dir": str(map_dir),
            "telemetry_dir": str(tmp_path / "telemetry"),
            "goldset_path": str(gold),
            "abstention_threshold": 0.2,
            "lexical_abstention_threshold": 0.2,
            "refine_min_occurrences": 2,
            "refine_min_profiles": 1,
            **overrides,
        }
        settings = replace(
            Settings(
                oidc_issuer_url=ISSUER,
                oidc_audience=AUDIENCE,
                authz_allowlist_file=str(allowlist),
            ),
            **params,
        )
        authz = build_authz(settings, jwks=JwksFetcher(ISSUER, transport=issuer.transport()))
        return TestClient(create_app(settings, authz=authz))

    return make, tmp_path


# Token names used by the tests -> tokens minted by the fixture's issuer.
_TOKENS: dict[str, str] = {}


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {_TOKENS.get(token, token)}"}


def test_rest_requires_an_oidc_bearer(app_client):
    make, _ = app_client
    with make() as client:
        assert client.post("/api/v1/route", json={"need": "x"}).status_code == 401
        assert (
            client.post("/api/v1/route", json={"need": "x"}, headers=bearer("nope")).status_code
            == 401
        )


def test_rest_route_is_trimmed_and_recorded(app_client):
    make, tmp_path = app_client
    with make() as client:
        res = client.post(
            "/api/v1/route",
            json={"need": "unpaid invoices this month"},
            headers=bearer("user-token"),
        )
        assert res.status_code == 200
        assert "erp.main" not in res.text
        res = client.post(
            "/api/v1/route",
            json={"need": "unpaid invoices this month"},
            headers=bearer("finance-token"),
        )
        assert res.json()["results"][0]["source_id"] == "erp.main"
    lines = [
        json.loads(line)
        for f in (tmp_path / "telemetry").glob("routing-*.jsonl")
        for line in f.read_text().splitlines()
    ]
    assert {line["channel"] for line in lines} == {"rest"}


def test_rest_validates_input(app_client):
    make, _ = app_client
    with make() as client:
        assert (
            client.post("/api/v1/route", json={}, headers=bearer("user-token")).status_code == 400
        )
        assert (
            client.post(
                "/api/v1/plan", json={"needs": "x"}, headers=bearer("user-token")
            ).status_code
            == 400
        )


def test_rest_outcome_and_topics(app_client):
    make, _ = app_client
    with make() as client:
        ok = client.post(
            "/api/v1/outcome",
            headers=bearer("user-token"),
            json={"need": "escalation", "source_id": "wiki.main", "outcome": "answered"},
        )
        assert ok.json() == {"recorded": True}
        topics = client.get("/api/v1/topics", headers=bearer("user-token")).json()
        assert "erp.main" not in {s["source_id"] for s in topics["sources"]}
        assert topics["unmapped_servers"] == ["Team calendar"]


def test_admin_api_does_not_exist_without_a_token(app_client):
    make, _ = app_client
    with make() as client:
        assert client.get("/admin/api/map", headers=bearer(ADMIN)).status_code == 404


def test_admin_api_rejects_wrong_tokens_and_oidc_tokens(app_client):
    make, _ = app_client
    with make(admin_token=ADMIN) as client:
        assert client.get("/admin/api/map").status_code == 401
        assert client.get("/admin/api/map", headers=bearer("wrong")).status_code == 401
        # a valid USER token is not an admin token
        assert client.get("/admin/api/map", headers=bearer("user-token")).status_code == 401


def test_admin_map_shows_every_entry(app_client):
    make, _ = app_client
    with make(admin_token=ADMIN) as client:
        data = client.get("/admin/api/map", headers=bearer(ADMIN)).json()
    assert {e["id"] for e in data["entries"]} == {
        "wiki.main",
        "erp.main",
        "files.archive",
        "mcp.calendar",
        "agent.offers",
    }
    assert data["settings"]["embedder"] == "lexical"


def test_admin_simulate_as_role_does_not_record(app_client):
    make, tmp_path = app_client
    with make(admin_token=ADMIN) as client:
        as_staff = client.post(
            "/admin/api/simulate",
            headers=bearer(ADMIN),
            json={"need": "unpaid invoices this month", "roles": ["staff"]},
        )
        as_admin = client.post(
            "/admin/api/simulate",
            headers=bearer(ADMIN),
            json={"need": "unpaid invoices this month", "roles": None},
        )
    assert "erp.main" not in as_staff.text
    assert as_admin.json()["results"][0]["source_id"] == "erp.main"
    assert not list((tmp_path / "telemetry").glob("routing-*.jsonl"))


def test_admin_stats_hide_rare_needs(app_client):
    make, tmp_path = app_client
    tel = tmp_path / "telemetry"
    tel.mkdir()
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    rows = [
        {
            "event": "route",
            "ts": f"{day}T10:00:00+00:00",
            "need": "tax question",
            "abstention": True,
            "abstention_code": "no_match",
            "roles_hash": "a",
        }
    ] * 3
    rows += [
        {
            "event": "route",
            "ts": f"{day}T10:00:00+00:00",
            "need": "rare private question",
            "abstention": True,
            "abstention_code": "no_match",
            "roles_hash": "b",
        }
    ]
    rows += [
        {
            "event": "route",
            "ts": f"{day}T10:00:00+00:00",
            "need": "x",
            "abstention": False,
            "shortlist": [{"id": "wiki.main", "score": 0.5}],
            "roles_hash": "a",
        }
    ]
    (tel / f"routing-{day}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    with make(admin_token=ADMIN) as client:
        stats = client.get("/admin/api/stats?days=7", headers=bearer(ADMIN)).json()
    assert stats["totals"]["requests"] == 5
    assert stats["totals"]["abstention_rate"] == 0.8
    assert stats["top_sources"] == {"wiki.main": 1}
    assert [u["need"] for u in stats["unmatched"]] == ["tax question"]
    assert "rare private" not in json.dumps(stats)


def test_admin_eval_runs_and_keeps_history(app_client):
    make, _ = app_client
    with make(admin_token=ADMIN) as client:
        result = client.post("/admin/api/eval", headers=bearer(ADMIN)).json()
        history = client.get("/admin/api/eval/history", headers=bearer(ADMIN)).json()
        gold = client.get("/admin/api/goldset", headers=bearer(ADMIN)).json()
    assert result["all"]["hit_at_1"] == 1.0
    assert result["all"]["abstention_f1"] == 1.0
    assert len(history["runs"]) == 1 and "rows" not in history["runs"][0]
    assert len(gold["questions"]) == 2


def test_admin_suggestions_and_decision(app_client):
    make, _ = app_client
    with make(admin_token=ADMIN) as client:
        for _ in range(2):
            client.post(
                "/api/v1/outcome",
                headers=bearer("user-token"),
                json={
                    "need": "how to restart the server",
                    "source_id": "wiki.main",
                    "outcome": "answered",
                },
            )
        items = client.get("/admin/api/suggestions", headers=bearer(ADMIN)).json()["suggestions"]
        assert [i["kind"] for i in items] == ["example_query"]
        sid = items[0]["id"]
        bad = client.post(
            f"/admin/api/suggestions/{sid}/decision",
            headers=bearer(ADMIN),
            json={"decision": "maybe"},
        )
        assert bad.status_code == 400
        client.post(
            f"/admin/api/suggestions/{sid}/decision",
            headers=bearer(ADMIN),
            json={"decision": "accepted"},
        )
        assert (
            client.get("/admin/api/suggestions", headers=bearer(ADMIN)).json()["suggestions"] == []
        )


def test_health_stays_public(app_client):
    make, _ = app_client
    with make() as client:
        assert client.get("/health").json() == {"status": "ok"}


DRAFT = {
    "id": "calendar.team",
    "kind": "source",
    "system": "Team calendar",
    "coverage": "Appointments of all technicians: customer visits, maintenance dates, on-call duty",
    "topics": [{"id": "plan.appointments", "label": "appointments and scheduling"}],
    "example_queries": [
        "which appointments does Max have next week",
        "who is on call this weekend",
    ],
    "access": [{"via": "mcp", "target": "Calendar"}],
}


def test_admin_probe_ranks_questions_against_an_unsaved_draft(app_client):
    make, tmp_path = app_client
    with make(admin_token=ADMIN) as client:
        res = client.post(
            "/admin/api/probe",
            headers=bearer(ADMIN),
            json={
                "entry": DRAFT,
                "replaces": ["mcp.calendar"],
                "questions": ["which technician has on-call duty", "unpaid invoices this month"],
            },
        )
        # the draft is not part of the map afterwards
        after = client.get("/admin/api/map", headers=bearer(ADMIN)).json()
    assert res.status_code == 200
    on_call, invoices = res.json()["results"]
    assert on_call["draft_place"] == 0
    assert on_call["ranked"][0]["source_id"] == "calendar.team"
    assert all(r["source_id"] != "mcp.calendar" for r in on_call["ranked"])
    assert invoices["ranked"][0]["source_id"] == "erp.main"
    assert invoices["draft_place"] != 0
    assert "calendar.team" not in {e["id"] for e in after["entries"]}
    assert not list((tmp_path / "telemetry").glob("routing-*.jsonl"))


def test_admin_probe_leaves_the_question_out_of_the_draft(app_client):
    # A question that only finds the draft because it is one of its examples
    # does not count: the description has to carry it.
    make, _ = app_client
    draft = {**DRAFT, "coverage": "x", "topics": [], "example_queries": ["zebra quokka narwhal"]}
    with make(admin_token=ADMIN) as client:
        res = client.post(
            "/admin/api/probe",
            headers=bearer(ADMIN),
            json={"entry": draft, "questions": ["zebra quokka narwhal"]},
        ).json()
    assert res["results"][0]["draft_place"] is None


def test_admin_probe_validates_its_input(app_client):
    make, _ = app_client
    with make(admin_token=ADMIN) as client:
        post = lambda body: client.post("/admin/api/probe", headers=bearer(ADMIN), json=body)  # noqa: E731
        assert post({"entry": "x", "questions": ["a"]}).status_code == 400
        assert post({"entry": DRAFT, "questions": []}).status_code == 400
        assert post({"entry": DRAFT, "questions": ["q"] * 11}).status_code == 400
        assert post({"entry": DRAFT, "questions": ["x" * 501]}).status_code == 400
        assert post({"entry": {**DRAFT, "kind": "nonsense"}, "questions": ["a"]}).status_code == 400
        assert post({"entry": DRAFT, "questions": ["a"], "replaces": "mcp.x"}).status_code == 400
        agent = post({"entry": {**DRAFT, "kind": "agent"}, "questions": ["a"]}).json()
        assert agent == {"routable": False, "mode": "lexical", "results": []}
        assert (
            client.post("/admin/api/probe", json={"entry": DRAFT, "questions": ["a"]}).status_code
            == 401
        )


@pytest.mark.parametrize(
    "malformed",
    [
        {"access": [{"via": "mcp", "key_tools": 5}]},
        {"example_queries": 7},
        {"not_covered": 3},
        {"generated_at": "yesterday"},
    ],
)
def test_admin_probe_answers_a_malformed_draft_with_400(app_client, malformed):
    make, _ = app_client
    with make(admin_token=ADMIN) as client:
        res = client.post(
            "/admin/api/probe",
            headers=bearer(ADMIN),
            json={"entry": {**DRAFT, **malformed}, "questions": ["a"]},
        )
    assert res.status_code == 400
    assert res.json()["error"].startswith("entry is malformed")


def test_rest_candidates_are_trimmed_and_ordered(app_client):
    make, tmp_path = app_client
    with make() as client:
        assert client.post("/api/v1/candidates", json={}).status_code == 401
        res = client.post("/api/v1/candidates", json={}, headers=bearer("user-token"))
        assert res.status_code == 200
        body = res.json()
        servers = [c["server_id"] for c in body["candidates"]]
        assert servers == sorted(servers)
        assert "erp" not in servers and "erp.main" not in res.text
        assert body["class_checked"] is False
        assert {"map_hash", "as_of"} <= set(body)
        res = client.post(
            "/api/v1/candidates",
            json={"questions": ["unpaid invoices this month"]},
            headers=bearer("finance-token"),
        )
        assert res.json()["candidates"][0]["server_id"] == "erp"
    # Like describe, the call records nothing; the question text least of all.
    written = [f for f in (tmp_path / "telemetry").rglob("*") if f.is_file()]
    assert not any("unpaid invoices" in f.read_text() for f in written)


def test_rest_candidates_validate_input(app_client):
    make, _ = app_client
    with make() as client:
        for body in ({"questions": "x"}, {"questions": ["a", "b", "c", "d"]}, {"questions": [1]}):
            res = client.post("/api/v1/candidates", json=body, headers=bearer("user-token"))
            assert res.status_code == 400, body
        res = client.post(
            "/api/v1/candidates", json={"data_class": "secret"}, headers=bearer("user-token")
        )
        assert res.status_code == 422
        res = client.post(
            "/api/v1/candidates", json={"data_class": "internal"}, headers=bearer("user-token")
        )
        assert res.status_code == 200 and res.json()["class_checked"] is False  # no catalog


@pytest.mark.parametrize(
    "content",
    [
        b'{"data_class": "special"',
        b'["special"]',
        b'"special"',
        b"data_class=special",
        b'{"dataClass": "special"}',
        b'{"data_class": "special", "extra": 1}',
    ],
)
def test_rest_candidates_refuse_a_body_that_would_drop_the_class(app_client, content):
    # Both fields are optional, so an unreadable body must not count as an empty one.
    make, _ = app_client
    with make() as client:
        res = client.post("/api/v1/candidates", content=content, headers=bearer("user-token"))
        assert res.status_code == 400, content


@pytest.mark.parametrize("content", [b"", b"{}", b'{"data_class": null, "questions": null}'])
def test_rest_candidates_accept_a_body_without_values(app_client, content):
    make, _ = app_client
    with make() as client:
        res = client.post("/api/v1/candidates", content=content, headers=bearer("user-token"))
        assert res.status_code == 200, content
