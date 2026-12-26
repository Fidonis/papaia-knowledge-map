"""The candidate list: which tool servers a person may be offered for a
conversation, with the text a caller's model chooses by, and the exclusions."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
import yaml
from papaia_kit.catalog import ServicesReader

from auth.models import Caller
from candidates import MAX_QUESTIONS, TEXT_BUDGET, _Note, render_text
from config import Settings
from mapstore.loader import MapStore
from mcp_app.server import create_service
from routing.engine import RoutingEngine
from service import InputError, MapService, UnprocessableInput, Viewer
from telemetry import Telemetry
from tests.conftest import source_dict
from tests.fakes import AUDIENCE, ISSUER
from tests.test_catalog_inventory import Clock, mcp_entry, operation, write_catalog

WIKI_SERVER = mcp_entry("wiki", "mcp-wiki", [operation("search_pages"), operation("get_page")])
CRM_SERVER = mcp_entry(
    "crm",
    "mcp-crm",
    [
        operation("search_customers", data_class="confidential"),
        operation("get_offer", data_class="partner_contact"),
        operation("update_customer", effect="write", data_class="special"),
    ],
)
HR_SERVER = mcp_entry("hr", "mcp-hr", [operation("get_leave", data_class="employee")])
VAULT_SERVER = mcp_entry("vault", "mcp-vault", [operation("read_safe", data_class="special")])
NOTES_SERVER = mcp_entry("notes", "mcp-notes", [operation("read_note", data_class="personal")])
WRITE_ONLY_SERVER = mcp_entry(
    "outbox", "mcp-outbox", [operation("send_mail", effect="send", data_class="confidential")]
)

WIKI = source_dict(
    "wiki.main",
    system="Company wiki",
    coverage="Processes, policies and onboarding of the company.",
    topics=[{"id": "p", "label": "processes", "synonyms": ["procedure", "workflow"]}],
    not_covered=[
        {"what": "customer offers", "instead": "crm.main"},
        {"what": "leave balances", "instead": "hr.leave"},
        {"what": "contents of the safe", "instead": "vault.main"},
    ],
    example_queries=["how do I request travel?", "where is the onboarding checklist?"],
    access=[{"via": "mcp", "target": "wiki", "key_tools": ["search_pages", "get_page"]}],
)
CRM = source_dict(
    "crm.main",
    system="Customer management",
    coverage="Customers, contacts and offers.",
    topics=[{"id": "c", "label": "customers", "synonyms": ["client", "account"]}],
    not_covered=[{"what": "invoices", "instead": "wiki.main"}],
    example_queries=["which offers are open for Mueller?"],
    required_roles=["sales"],
    access=[{"via": "mcp", "target": "crm", "key_tools": ["search_customers", "get_offer"]}],
)
HR = source_dict(
    "hr.leave",
    system="Human resources",
    coverage="Leave requests and absences.",
    topics=[{"id": "l", "label": "leave", "synonyms": ["vacation", "absence"]}],
    example_queries=["how many vacation days are left?"],
    required_roles=["hr"],
    on_denied="acknowledge",
    access=[{"via": "mcp", "target": "hr", "key_tools": ["get_leave"]}],
)
VAULT = source_dict(
    "vault.main",
    system="Vault",
    coverage="Sealed material of the management.",
    example_queries=["what is in the safe?"],
    required_roles=["legal"],
    access=[{"via": "mcp", "target": "vault", "key_tools": ["read_safe"]}],
)
ALL_SOURCES = [WIKI, CRM, HR, VAULT]
ALL_SERVERS = [WIKI_SERVER, CRM_SERVER, HR_SERVER, VAULT_SERVER, NOTES_SERVER, WRITE_ONLY_SERVER]


def caller(*roles: str) -> Caller:
    return Caller(sub="u", roles=frozenset(roles))


def viewer(*roles: str) -> Viewer:
    return Viewer(roles=frozenset(roles))


def service_over(store: MapStore) -> MapService:
    return create_service(Settings(oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE), store)


@pytest.fixture
def world(make_map, tmp_path):
    path = tmp_path / "platform" / "services.json"
    path.parent.mkdir()
    write_catalog(path, *ALL_SERVERS)
    reader = ServicesReader(path, clock=Clock())
    plain = make_map(ALL_SOURCES)
    store = MapStore(plain.directory, catalog=reader, self_audience=AUDIENCE)
    return service_over(store), store


def _build(make_map, tmp_path, sources, servers):
    path = tmp_path / "platform" / "services.json"
    path.parent.mkdir(exist_ok=True)
    write_catalog(path, *servers)
    plain = make_map(sources)
    store = MapStore(
        plain.directory, catalog=ServicesReader(path, clock=Clock()), self_audience=AUDIENCE
    )
    return service_over(store), store


def ids(answer: dict) -> list[str]:
    return [c["server_id"] for c in answer["candidates"]]


def by_id(answer: dict) -> dict[str, dict]:
    return {c["server_id"]: c for c in answer["candidates"]}


# ------------------------------------------------------------ role trimming
def test_candidates_are_trimmed_to_the_roles(world):
    service, _ = world
    plain = service.candidates(viewer("staff"))
    assert ids(plain) == ["notes", "outbox", "wiki"]
    sales = service.candidates(viewer("staff", "sales"))
    assert ids(sales) == ["crm", "notes", "outbox", "wiki"]
    entry = by_id(sales)["crm"]
    assert entry["source_ids"] == ["crm.main"]
    assert entry["system"] == "crm EN"
    assert entry["key_tools"] == ["search_customers", "get_offer"]


def test_hidden_servers_appear_nowhere(world):
    service, _ = world
    answer = service.candidates(viewer("staff"), ["what is in the safe?"], "internal")
    wire = json.dumps(answer)
    for hidden in ("vault", "Vault", "crm", "Customer management", "mcp-"):
        assert hidden not in wire
    assert {e["server_id"] for e in answer["excluded"]} == {"hr"}


def test_the_not_covered_pointer_to_a_hidden_source_is_cut(world):
    service, _ = world
    text = by_id(service.candidates(viewer("staff")))["wiki"]["text"]
    assert "customer offers" in text  # the statement stays
    assert "crm" not in text.lower().replace("customer", "")  # the pointer does not
    assert "vault" not in text.lower()
    sales_text = by_id(service.candidates(viewer("staff", "sales")))["wiki"]["text"]
    assert "customer offers -> Customer management [server: crm]" in sales_text
    # Acknowledged: the person may know it exists, not that they may use it.
    assert "leave balances -> Human resources (needs another role)" in text


def test_text_is_trimmed_like_describe(world):
    service, _ = world
    admin_text = by_id(service.candidates(Viewer(roles=None)))["wiki"]["text"]
    staff = viewer("staff")
    described = service.describe(staff, "wiki.main")
    text = by_id(service.candidates(staff))["wiki"]["text"]
    for note in described["not_covered"]:
        assert note["what"] in text
    assert "vault" in admin_text.lower()
    assert "vault" not in text.lower()


def test_text_carries_coverage_topics_notes_and_examples_in_order(world):
    service, _ = world
    text = by_id(service.candidates(viewer("staff")))["wiki"]["text"]
    lines = text.split("\n")
    assert [line.split(":")[0] for line in lines] == [
        "Covers",
        "Topics",
        "Not covered",
        "Example questions",
    ]
    assert "processes (procedure, workflow)" in text
    assert "how do I request travel?" in text


# ------------------------------------------------------------- acknowledge
def test_acknowledged_entries_give_no_access(world):
    service, _ = world
    answer = service.candidates(viewer("staff"))
    assert answer["excluded"] == [{"server_id": "hr", "reason": "no_access"}]
    assert "hr" not in ids(answer)
    allowed = service.candidates(viewer("staff", "hr"))
    assert "hr" in ids(allowed) and allowed["excluded"] == []


# -------------------------------------------------------------- data class
def test_class_limits_apply_per_tool_and_exclude_a_server_only_when_no_tool_is_left(world):
    service, _ = world
    roles = viewer("staff", "sales", "hr")
    # crm tools: search_customers confidential, get_offer partner_contact,
    # update_customer (write) special; hr employee; wiki internal; notes
    # personal; outbox (send only) confidential.
    low = service.candidates(roles, None, "internal")
    assert {"crm", "hr", "wiki", "notes", "outbox"} <= set(ids(low))
    assert all(c["tools_withheld"] == 0 for c in low["candidates"])
    mid = service.candidates(roles, None, "employee")
    # By rank, not by name ("employee" sorts before "internal" alphabetically).
    assert {e["server_id"]: e["reason"] for e in mid["excluded"]} == {
        "wiki": "class_too_high",
        "notes": "class_too_high",
    }
    crm = by_id(mid)["crm"]
    assert [t["name"] for t in crm["tools"]] == ["search_customers", "update_customer"]
    assert crm["tools_withheld"] == 1
    assert crm["key_tools"] == ["search_customers"]  # get_offer is withheld
    assert crm["max_class"] == "confidential"  # the lowest limit that remains
    assert by_id(mid)["hr"]["max_class"] == "employee"  # equal is not above
    high = service.candidates(roles, None, "confidential")
    assert "hr" not in ids(high) and by_id(high)["outbox"]["max_class"] == "confidential"
    top = service.candidates(roles, None, "professional_secret")
    # Every operation counts: the send-only server is left out as well.
    assert top["candidates"] == []
    assert {e["server_id"] for e in top["excluded"]} == {"crm", "hr", "wiki", "notes", "outbox"}
    assert "abstention_code" not in top


def test_a_public_tool_does_not_appear_for_a_confidential_conversation(make_map, tmp_path):
    sources = [
        source_dict(
            "docs.main",
            access=[{"via": "mcp", "target": "docs", "key_tools": ["lookup", "read"]}],
        )
    ]
    server = mcp_entry(
        "docs",
        "mcp-docs",
        [
            operation("lookup", data_class="public"),
            operation("read", data_class="special"),
            operation("upload", effect="write", data_class="public"),
        ],
    )
    service, _ = _build(make_map, tmp_path, sources, [server])
    entry = by_id(service.candidates(viewer("x"), None, "confidential"))["docs"]
    assert entry["key_tools"] == ["read"]
    assert [t["name"] for t in entry["tools"]] == ["read"]
    assert entry["tools_withheld"] == 2
    assert entry["max_class"] == "special"
    assert entry["tools"][0] == {"name": "read", "effect": "read", "max_class": "special"}


def test_unknown_limits_are_kept_but_not_checked(make_map):
    # A map without catalog knows no operation limits at all.
    service = service_over(make_map([WIKI]))
    answer = service.candidates(viewer("staff"), None, "professional_secret")
    entry = by_id(answer)["wiki"]
    assert entry["class_checked"] is False
    assert "max_class" not in entry and entry["tools"] == []
    assert answer["class_checked"] is False and answer["excluded"] == []


def test_top_level_class_checked_needs_a_class_and_known_limits_everywhere(world):
    service, _ = world
    answer = service.candidates(viewer("staff"), None, "internal")
    assert answer["class_checked"] is True
    assert all(c["class_checked"] for c in answer["candidates"])
    assert service.candidates(viewer("staff"))["class_checked"] is False
    assert not any(c["class_checked"] for c in service.candidates(viewer("staff"))["candidates"])


def test_without_a_class_nothing_is_excluded_by_class(world):
    service, _ = world
    answer = service.candidates(viewer("staff", "sales", "hr"))
    assert answer["class_checked"] is False
    assert not [e for e in answer["excluded"] if e["reason"] == "class_too_high"]
    assert service.candidates(viewer("staff"), None, None)["class_checked"] is False


@pytest.mark.parametrize("bad", ["secret", "Public", " public", "", 3, ["public"]])
def test_an_unknown_class_label_is_unprocessable(world, bad):
    service, _ = world
    with pytest.raises(UnprocessableInput):
        service.candidates(viewer("staff"), None, bad)


def test_other_bad_input_is_an_input_error(world):
    service, _ = world
    for bad in ("one question", ["a", "b", "c", "d"], [1], [""], ["x" * 501]):
        with pytest.raises(InputError):
            service.candidates(viewer("staff"), bad)
    assert not issubclass(InputError, UnprocessableInput)


# -------------------------------------------------------------- unverified
def test_unverified_servers_are_marked(world):
    service, _ = world
    answer = service.candidates(viewer("staff"))
    notes = by_id(answer)["notes"]
    assert notes["unverified"] is True
    assert notes["source_ids"] == []
    assert notes["key_tools"] == ["read_note"]
    assert notes["max_class"] == "personal"
    assert notes["tools"] == [{"name": "read_note", "effect": "read", "max_class": "personal"}]
    assert "does not describe this server" in notes["text"]
    assert "unverified" not in by_id(answer)["wiki"]


# ------------------------------------------------------------------- order
def test_order_is_by_score_then_server_id(world):
    service, _ = world
    plain = service.candidates(viewer("staff", "sales"))
    assert ids(plain) == sorted(ids(plain))
    asked = service.candidates(viewer("staff", "sales"), ["which offers are open for Mueller?"])
    assert ids(asked)[0] == "crm"
    asked = service.candidates(viewer("staff", "sales"), ["how do I request travel?"])
    assert ids(asked)[0] == "wiki"
    # The questions order, they never filter.
    assert set(ids(asked)) == set(ids(plain))


def test_the_newest_question_counts_most(world):
    service, _ = world
    both = ["which offers are open for Mueller?", "how do I request travel?"]
    assert ids(service.candidates(viewer("staff", "sales"), both))[0] == "wiki"
    assert ids(service.candidates(viewer("staff", "sales"), both[::-1]))[0] == "crm"


def test_order_is_stable_under_shuffled_manifest_order(make_map, tmp_path):
    path = tmp_path / "platform" / "services.json"
    path.parent.mkdir()
    write_catalog(path, *ALL_SERVERS)
    plain = make_map(ALL_SOURCES)
    store = MapStore(
        plain.directory, catalog=ServicesReader(path, clock=Clock()), self_audience=AUDIENCE
    )
    service = service_over(store)
    roles = viewer("staff", "sales", "hr", "legal")
    # Nothing in the questions matches: every score ties, only the id decides.
    baseline = service.candidates(roles, ["zzzz qqqq"], "confidential")
    for seed in range(5):
        items = list(store.sources.items())
        random.Random(seed).shuffle(items)
        store._merged = dict(items)  # a different file order, same map
        assert service.candidates(roles, ["zzzz qqqq"], "confidential") == baseline


def test_no_embedding_call_is_made(make_map, tmp_path):
    calls: list[list[str]] = []

    class FakeEmbedder:
        async def embed(self, texts: list[str]) -> list[list[float]]:
            calls.append(texts)
            return [[1.0, 0.0] for _ in texts]

    store = make_map(ALL_SOURCES)
    engine = RoutingEngine(
        store, FakeEmbedder(), abstention_threshold=0.2, ambiguity_margin=0.05
    )
    settings = Settings(oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE)
    service = MapService(settings, store, engine, Telemetry(str(tmp_path / "t")))
    answer = service.candidates(viewer("staff", "sales"), ["which offers are open?"], "internal")
    assert answer["candidates"]
    assert calls == []


def test_telemetry_records_nothing(make_map, tmp_path):
    store = make_map(ALL_SOURCES)
    telemetry = Telemetry(str(tmp_path / "t"))
    engine = RoutingEngine(store, None, abstention_threshold=0.2, ambiguity_margin=0.05)
    service = MapService(
        Settings(oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE), store, engine, telemetry
    )
    service.candidates(viewer("staff"), ["a very private question about Mueller"])
    written = [f for f in (tmp_path / "t").rglob("*") if f.is_file()]
    assert not any("Mueller" in f.read_text() for f in written)


# ------------------------------------------------------------------ budget
def test_budget_keeps_the_negative_notes():
    covers = ["Long coverage. " * 80]
    topics = [f"topic {i} (" + ", ".join(f"synonym{i}{j}" for j in range(8)) + ")" for i in range(40)]
    notes = [
        _Note(f"not covered thing {i}", f" -> Other system [server: s{i}]", frozenset({f"s{i}"}))
        for i in range(6)
    ]
    examples = [f"example question number {i} about something" for i in range(40)]
    text = render_text(covers, topics, notes, examples)
    assert len(text) <= TEXT_BUDGET
    for note in notes:
        assert note.what + note.pointer in text
    # What pressure cuts is the examples and the synonyms, not the notes.
    assert "example question number 39" not in text
    assert text.index("Not covered") < text.index("Example questions")


def test_budget_holds_for_a_server_of_many_sources(make_map, tmp_path):
    many = [
        source_dict(
            f"docs.part{i}",
            system=f"Part {i}",
            coverage="Coverage text " * 40,
            topics=[{"id": f"t{i}", "label": f"label {i}", "synonyms": ["a", "b", "c"]}],
            not_covered=[{"what": f"thing {i} is elsewhere", "instead": None}],
            example_queries=[f"question {i} {j}?" for j in range(5)],
            access=[{"via": "mcp", "target": "docs", "key_tools": ["search"]}],
        )
        for i in range(12)
    ]
    service = service_over(make_map(many))
    entry = service.candidates(viewer("x"))["candidates"][0]
    assert len(entry["text"]) <= TEXT_BUDGET
    assert len(entry["source_ids"]) == 12
    assert "thing 11 is elsewhere" in entry["text"]


# ------------------------------------------------------------ abstention etc
def test_nothing_visible_abstains(make_map):
    service = service_over(make_map([CRM]))
    answer = service.candidates(viewer("staff"))
    assert answer["candidates"] == [] and answer["excluded"] == []
    assert answer["abstention_code"] == "no_visible_sources"
    assert "abstention_code" not in service.candidates(viewer("sales"))


def test_answer_carries_map_hash_and_as_of(world):
    service, _ = world
    first = service.candidates(viewer("staff"))
    assert first["as_of"].endswith("Z")
    assert first["map_hash"].startswith("sha256:")
    assert first["map_hash"] == service.candidates(viewer("staff"))["map_hash"]
    # What a person cannot see does not move their hash.
    assert first["map_hash"] != service.candidates(viewer("staff", "sales"))["map_hash"]
    assert "mode" not in first


def test_max_questions_matches_the_documented_limit():
    assert MAX_QUESTIONS == 3


# ----------------------------------------------------------- persona sweep
SCENARIO = Path(__file__).resolve().parents[2] / "eval" / "turn"


@pytest.mark.skipif(
    not (SCENARIO / "map" / "manifests").is_dir() or not (SCENARIO / "scenario.yaml").is_file(),
    reason="eval/turn scenario is absent",
)
def test_no_profile_is_offered_anything_outside_its_roles():
    scenario = yaml.safe_load((SCENARIO / "scenario.yaml").read_text(encoding="utf-8"))
    store = MapStore(SCENARIO / "map")
    service = service_over(store)
    sources = store.sources
    profiles = scenario["roles"]
    assert len(profiles) == 6
    for profile in profiles:
        roles = frozenset(profile["roles"])
        answer = service.candidates(Viewer(roles=roles), ["Wo finde ich die Reiserichtlinie?"])
        usable = {
            path.target
            for s in sources.values()
            if s.visible_to(roles)
            for path in s.visible_access(roles)
            if path.via in ("mcp", "rag") and path.target
        }
        assert answer["candidates"], profile["id"]
        for entry in answer["candidates"]:
            assert entry["server_id"] in usable, (profile["id"], entry["server_id"])
            for source_id in entry["source_ids"]:
                assert sources[source_id].visible_to(roles), (profile["id"], source_id)
        # Nothing of an entry that is hidden for this profile leaks into the wire text.
        wire = json.dumps(answer, ensure_ascii=False)
        for source in sources.values():
            if not source.visible_to(roles):
                assert source.id not in wire, (profile["id"], source.id)
                if source.on_denied != "acknowledge":
                    assert source.system not in wire, (profile["id"], source.system)
        for item in answer["excluded"]:
            assert item["reason"] == "no_access"


def test_a_person_who_sees_only_references_gets_the_abstention_code(make_map):
    reference = source_dict("files.archive", kind="reference", access=None, location="Shelf 4")
    service = service_over(make_map([reference]))
    answer = service.candidates(viewer("staff"))
    assert answer["candidates"] == [] and answer["excluded"] == []
    assert answer["abstention_code"] == "no_visible_sources"


def test_only_excluded_servers_is_not_an_abstention(world):
    service, _ = world
    answer = service.candidates(viewer("staff", "hr"), None, "professional_secret")
    assert answer["candidates"] == [] or answer["excluded"]
    only_hr = service.candidates(viewer("hr"), None, "professional_secret")
    assert only_hr["excluded"] and "abstention_code" not in only_hr


# ------------------------------------------------- hidden servers and paths
def test_a_server_reached_only_through_hidden_entries_does_not_appear(make_map, tmp_path):
    legal = source_dict(
        "legal.files",
        required_roles=["legal"],
        coverage="sealed legal files",
        access=[{"via": "mcp", "target": "z", "key_tools": ["rz"], "required_roles": ["staff"]}],
    )
    wiki = source_dict("wiki.main", access=[{"via": "mcp", "target": "wiki", "key_tools": ["s"]}])
    servers = [
        mcp_entry("z", "mcp-z", [operation("rz", data_class="special")]),
        mcp_entry("wiki", "mcp-w", [operation("s")]),
    ]
    service, _ = _build(make_map, tmp_path, [legal, wiki], servers)
    # The entry needs `legal`, the path needs `staff`: a path is visible when
    # the entry and the path are.
    for roles in (("staff",), ("legal",), ()):
        answer = service.candidates(viewer(*roles))
        assert ids(answer) == ["wiki"], roles
        assert "z" not in json.dumps(answer)
        assert service.describe(viewer(*roles), "mcp.z") == {
            "error": "unknown_source",
            "source_id": "mcp.z",
        }
    both = service.candidates(viewer("legal", "staff"))
    assert by_id(both)["z"]["source_ids"] == ["legal.files"]
    assert "unverified" not in by_id(both)["z"]
    assert service.describe(viewer("legal", "staff"), "mcp.z")["id"] == "mcp.z"


# ------------------------------------------------------------- no_access
def _acknowledged_by_describe(service: MapService, store: MapStore, who: Viewer) -> set[str]:
    stubs = set()
    for source_id in store.sources:
        answer = service.describe(who, source_id)
        if answer.get("access_denied") and source_id.startswith("mcp."):
            stubs.add(source_id.removeprefix("mcp."))
    return stubs


def test_no_access_is_exactly_what_describe_acknowledges(make_map, tmp_path):
    leave = source_dict(
        "hr.leave",
        required_roles=["hr"],
        on_denied="acknowledge",
        access=[
            {"via": "mcp", "target": "y", "key_tools": ["r"]},
            {"via": "mcp", "target": "y2", "key_tools": ["r2"], "required_roles": ["exec"]},
        ],
    )
    wiki = source_dict(
        "wiki.main",
        access=[{"via": "mcp", "target": "wiki", "key_tools": ["s"]}],
        not_covered=[{"what": "leave", "instead": "hr.leave"}],
    )
    servers = [
        mcp_entry("y", "mcp-y", [operation("r")]),
        mcp_entry("y2", "mcp-y2", [operation("r2")]),
        mcp_entry("wiki", "mcp-w", [operation("s")]),
    ]
    service, store = _build(make_map, tmp_path, [leave, wiki], servers)
    for roles in ((), ("hr",), ("exec",), ("hr", "exec")):
        who = viewer(*roles)
        answer = service.candidates(who)
        refused = {e["server_id"] for e in answer["excluded"] if e["reason"] == "no_access"}
        assert refused == _acknowledged_by_describe(service, store, who), roles
        assert refused.isdisjoint(ids(answer))
    # hr without exec sees y, is told y2 exists, and the path of y2 is not usable.
    hr = service.candidates(viewer("hr"))
    assert "y" in ids(hr) and [e["server_id"] for e in hr["excluded"]] == ["y2"]
    assert "y2" not in by_id(hr)["y"]["text"]


def test_without_a_catalog_no_server_id_is_named_for_an_acknowledged_entry(make_map):
    leave = source_dict(
        "hr.leave",
        required_roles=["hr"],
        on_denied="acknowledge",
        access=[{"via": "mcp", "target": "secret-server", "key_tools": ["r"]}],
    )
    wiki = source_dict("wiki.main", access=[{"via": "mcp", "target": "wiki", "key_tools": ["s"]}])
    service = service_over(make_map([leave, wiki]))
    who = viewer("staff")
    assert service.describe(who, "hr.leave")["access_denied"] is True  # only a stub
    answer = service.candidates(who)
    assert answer["excluded"] == []
    assert "secret-server" not in json.dumps(answer)


# ------------------------------------------------------------------- order
def _store_of(directory: Path, sources: list[dict]) -> MapStore:
    from tests.conftest import NOW

    (directory / "manifests").mkdir(parents=True)
    index = {"generated_at": NOW.isoformat(), "sources": []}
    for data in sources:
        (directory / "manifests" / f"{data['id']}.yaml").write_text(
            yaml.safe_dump(data), encoding="utf-8"
        )
        index["sources"].append({"id": data["id"], "system": data["system"]})
    (directory / "index.yaml").write_text(yaml.safe_dump(index), encoding="utf-8")
    return MapStore(directory)


def test_entries_the_person_cannot_see_do_not_change_the_order(tmp_path):
    def entry(name: str, coverage: str, label: str) -> dict:
        return source_dict(
            f"{name}.main",
            coverage=coverage,
            topics=[{"id": name, "label": label}],
            access=[{"via": "mcp", "target": name, "key_tools": []}],
        )

    visible = [
        entry("a", "invoices and payments", "invoice"),
        entry("b", "payments ledger reminders", "payment"),
        entry("c", "payment terms of suppliers", "terms"),
    ]
    hidden = [
        source_dict(
            f"h{i}.x",
            coverage="invoice invoice invoice",
            required_roles=["x"],
            topics=[{"id": f"h{i}", "label": "invoice"}],
            access=[{"via": "mcp", "target": f"h{i}", "key_tools": []}],
        )
        for i in range(8)
    ]
    question = ["open invoice payment"]
    plain = service_over(_store_of(tmp_path / "one", visible))
    padded = service_over(_store_of(tmp_path / "two", [*visible, *hidden]))
    assert ids(plain.candidates(viewer(), question)) == ids(padded.candidates(viewer(), question))
    assert plain.candidates(viewer(), question)["map_hash"] == (
        padded.candidates(viewer(), question)["map_hash"]
    )


# ------------------------------------------------------------- text notes
def _text_service(make_map, sources):
    return service_over(make_map(sources))


def test_a_note_that_points_back_to_the_same_server_is_dropped(make_map):
    main = source_dict(
        "wiki.main",
        not_covered=[{"what": "page history", "instead": "wiki.history"}],
        access=[{"via": "mcp", "target": "wiki", "key_tools": ["s"]}],
    )
    history = source_dict(
        "wiki.history", access=[{"via": "mcp", "target": "wiki", "key_tools": ["s"]}]
    )
    other = source_dict("crm.main", access=[{"via": "mcp", "target": "crm", "key_tools": []}])
    main["not_covered"].append({"what": "customer data", "instead": "crm.main"})
    answer = _text_service(make_map, [main, history, other]).candidates(viewer())
    text = by_id(answer)["wiki"]["text"]
    assert "page history" not in text
    assert "customer data -> Crm Main [server: crm]" in text


def test_long_notes_are_clipped_not_dropped_and_each_target_server_keeps_a_line(make_map):
    targets = [
        source_dict(f"t{i}.main", access=[{"via": "mcp", "target": f"t{i}", "key_tools": []}])
        for i in range(6)
    ]
    main = source_dict(
        "wiki.main",
        coverage="x " * 300,
        not_covered=[{"what": ("long statement " * 40) + str(i), "instead": f"t{i}.main"} for i in range(6)],
        topics=[{"id": "t", "label": "topic", "synonyms": ["s"] * 8}],
        example_queries=["an example"] * 3,
        access=[{"via": "mcp", "target": "wiki", "key_tools": []}],
    )
    text = by_id(_text_service(make_map, [main, *targets]).candidates(viewer()))["wiki"]["text"]
    assert len(text) <= TEXT_BUDGET
    for i in range(6):
        assert f"[server: t{i}]" in text
    assert "…" in text


def test_every_source_of_a_server_gets_a_share_of_the_coverage(make_map):
    many = [
        source_dict(
            f"docs.p{i:02d}",
            system=f"Part {i:02d}",
            coverage=f"coverage of part {i:02d} " * 30,
            access=[{"via": "mcp", "target": "docs", "key_tools": []}],
        )
        for i in range(10)
    ]
    text = by_id(_text_service(make_map, many).candidates(viewer()))["docs"]["text"]
    for i in range(10):
        assert f"Part {i:02d}:" in text



@pytest.mark.skipif(
    not (SCENARIO / "map" / "manifests").is_dir(), reason="eval/turn scenario is absent"
)
def test_every_target_server_of_a_visible_note_is_named_in_the_text():
    import re

    store = MapStore(SCENARIO / "map")
    service = service_over(store)
    sources = store.sources
    everyone = {r for s in sources.values() for r in s.required_roles}
    for roles in (frozenset(everyone), frozenset({"staff"}), frozenset({"staff", "hr"})):
        answer = service.candidates(Viewer(roles=roles))
        for entry in answer["candidates"]:
            named = set(re.findall(r"server: ([^\]]+)\]", entry["text"]))
            named = {name for group in named for name in group.split(", ")}
            for source_id in entry["source_ids"]:
                for note in sources[source_id].not_covered:
                    target = sources.get(note.instead or "")
                    if target is None or not target.visible_to(roles):
                        continue
                    for path in target.visible_access(roles):
                        if path.via in ("mcp", "rag") and path.target:
                            if path.target == entry["server_id"] and len(
                                {p.target for p in target.visible_access(roles)}
                            ) == 1:
                                continue  # points back to this server alone
                            assert path.target in named, (
                                sorted(roles), entry["server_id"], source_id, path.target
                            )


def test_the_denied_notice_lists_no_roles_when_entry_and_path_are_both_needed(make_map, tmp_path):
    leave = source_dict(
        "hr.leave",
        required_roles=["hr"],
        on_denied="acknowledge",
        access=[
            {"via": "mcp", "target": "y", "key_tools": ["r"]},
            {"via": "mcp", "target": "y2", "key_tools": ["r2"], "required_roles": ["exec"]},
        ],
    )
    servers = [mcp_entry("y", "mcp-y", [operation("r")]), mcp_entry("y2", "mcp-y2", [operation("r2")])]
    service, _ = _build(make_map, tmp_path, [leave], servers)
    single = service.describe(viewer(), "mcp.y")
    assert single["access_denied"] is True and single["required_roles"] == ["hr"]
    both = service.describe(viewer("hr"), "mcp.y2")
    assert both["access_denied"] is True and "required_roles" not in both


# ---------------------------------------------------------------- limits
def test_limits_says_where_the_class_limits_come_from(make_map, tmp_path, caplog):
    wiki = source_dict("wiki.main", access=[{"via": "mcp", "target": "wiki", "key_tools": ["s"]}])
    # No catalog configured.
    none = service_over(make_map([wiki]))
    assert none.candidates(viewer(), None, "internal")["limits"] == "none"

    # A valid catalog, and a configured catalog file that is absent (stand-alone).
    path = tmp_path / "platform" / "services.json"
    path.parent.mkdir()
    write_catalog(path, WIKI_SERVER)
    clock = Clock()
    reader = ServicesReader(path, clock=clock)
    plain = make_map([wiki])
    store = MapStore(plain.directory, catalog=reader, self_audience=AUDIENCE)
    service = service_over(store)
    assert service.candidates(viewer(), None, "internal")["limits"] == "catalog"
    absent = MapStore(
        plain.directory,
        catalog=ServicesReader(tmp_path / "platform" / "missing.json", clock=Clock()),
        self_audience=AUDIENCE,
    )
    assert service_over(absent).candidates(viewer())["limits"] == "none"

    # A catalog that breaks the schema at first read: configured, unusable.
    broken = tmp_path / "broken" / "services.json"
    broken.parent.mkdir()
    broken.write_text('{"format": "papaia.platform-services/1", "services": "x"}')
    invalid_store = MapStore(
        plain.directory, catalog=ServicesReader(broken, clock=Clock()), self_audience=AUDIENCE
    )
    with caplog.at_level("WARNING"):
        answer = service_over(invalid_store).candidates(viewer(), None, "internal")
    assert answer["limits"] == "invalid"
    assert answer["class_checked"] is False
    assert all(not c["class_checked"] for c in answer["candidates"])
    assert str(broken) not in json.dumps(answer)
    assert sum("not usable" in r.message for r in caplog.records) == 1


# ------------------------------------------- review: withheld tools everywhere
def test_withheld_tools_and_excluded_servers_surface_nowhere(make_map, tmp_path):
    described_lo = source_dict(
        "lo.main",
        system="Lookup shelf",
        coverage="Lookup of public things",
        example_queries=["find public thing"],
        access=[{"via": "mcp", "target": "shelf", "key_tools": ["read_pub"]}],
    )
    described_hi = source_dict(
        "hi.main",
        system="Safe shelf",
        coverage="Special things",
        access=[{"via": "mcp", "target": "shelf", "key_tools": ["read_special"]}],
    )
    wiki = source_dict(
        "wiki.main",
        not_covered=[{"what": "public things", "instead": "pub.main"}],
        access=[{"via": "mcp", "target": "wiki", "key_tools": ["s"]}],
    )
    pub = source_dict(
        "pub.main",
        system="Public board",
        access=[{"via": "mcp", "target": "board", "key_tools": ["b"]}],
    )
    servers = [
        mcp_entry(
            "shelf",
            "mcp-shelf",
            [operation("read_pub", data_class="public"), operation("read_special", data_class="special")],
        ),
        mcp_entry("board", "mcp-board", [operation("b", data_class="public")]),
        mcp_entry("wiki", "mcp-wiki", [operation("s", data_class="special")]),
        mcp_entry("loose", "mcp-loose", [operation("old_a", data_class="public"), operation("new_b", data_class="special")]),
    ]
    service, _ = _build(make_map, tmp_path, [described_lo, described_hi, wiki, pub], servers)
    answer = service.candidates(viewer(), None, "confidential")
    wire = json.dumps(answer)
    # A server no entry describes lists only the tools that remain.
    loose = by_id(answer)["loose"]
    assert "new_b" in loose["text"] and "old_a" not in loose["text"]
    # An entry whose only tools are withheld does not describe the server any more.
    shelf = by_id(answer)["shelf"]
    assert shelf["source_ids"] == ["hi.main"] and shelf["key_tools"] == ["read_special"]
    assert "Lookup shelf" not in shelf["text"] and "find public thing" not in wire
    assert "read_pub" not in wire
    # A server left out for the class is not named as a place to look instead.
    assert {"server_id": "board", "reason": "class_too_high"} in answer["excluded"]
    assert "[server: board]" not in wire and "Public board" not in wire
    assert "public things" in by_id(answer)["wiki"]["text"]  # the statement stays


# ------------------------------------------------------------ catalog state
def _stale_world(make_map, tmp_path):
    path = tmp_path / "platform" / "services.json"
    path.parent.mkdir()
    write_catalog(path, WIKI_SERVER)
    clock = Clock()
    plain = make_map(
        [source_dict("wiki.main", access=[{"via": "mcp", "target": "wiki", "key_tools": ["search_pages"]}])]
    )
    store = MapStore(
        plain.directory, catalog=ServicesReader(path, clock=clock), self_audience=AUDIENCE
    )
    return service_over(store), store, path, clock


def test_a_catalog_that_breaks_after_a_valid_read_is_reported_stale(make_map, tmp_path, caplog):
    service, _, path, clock = _stale_world(make_map, tmp_path)
    first = service.candidates(viewer(), None, "internal")
    assert first["limits"] == "catalog" and first["class_checked"] is True
    path.write_text("{not json")
    clock.now += 60
    with caplog.at_level("WARNING"):
        answer = service.candidates(viewer(), None, "internal")
        service.candidates(viewer(), None, "internal")
    assert answer["limits"] == "stale"
    assert ids(answer) == ["wiki"]  # the last valid catalog stays in use
    assert str(path) not in json.dumps(answer)
    assert sum("last valid catalog stays in use" in r.message for r in caplog.records) == 1
    path.unlink()
    clock.now += 60
    assert service.candidates(viewer())["limits"] == "stale"
    write_catalog(path, WIKI_SERVER, generated_at="2026-11-22T09:00:00Z")
    clock.now += 60
    assert service.candidates(viewer())["limits"] == "catalog"


def test_a_later_invalid_catalog_is_logged_after_the_file_was_absent(make_map, tmp_path, caplog):
    path = tmp_path / "platform" / "services.json"
    path.parent.mkdir()
    clock = Clock()
    plain = make_map([source_dict("wiki.main")])
    store = MapStore(
        plain.directory, catalog=ServicesReader(path, clock=clock), self_audience=AUDIENCE
    )
    service = service_over(store)
    with caplog.at_level("WARNING"):
        path.write_text("{broken")
        assert service.candidates(viewer())["limits"] == "invalid"
        path.unlink()
        clock.now += 60
        assert service.candidates(viewer())["limits"] == "none"
        path.write_text("{broken again")
        clock.now += 60
        assert service.candidates(viewer())["limits"] == "invalid"
    assert sum("not usable" in r.message for r in caplog.records) == 2


def test_limits_and_tools_come_from_one_snapshot(make_map, tmp_path):
    service, store, _, _ = _stale_world(make_map, tmp_path)
    real = store._catalog

    class Flaky:
        """The catalog is there for the first read and gone for every later one."""

        def __init__(self) -> None:
            self.calls = 0

        def get(self):
            self.calls += 1
            return real.get() if self.calls == 1 else None

        @property
        def status(self):
            return real.status

    store._catalog = Flaky()
    answer = service.candidates(viewer(), None, "internal")
    assert answer["candidates"][0]["tools"]  # the tools come from the catalog ...
    assert answer["limits"] == "catalog"  # ... and so does the state


def test_a_server_whose_descriptions_are_withheld_is_unverified_and_says_why(world):
    service, _ = world
    # The one entry describing crm names only tools below the class "special";
    # the write tool remains.
    crm = by_id(service.candidates(viewer("staff", "sales"), None, "special"))["crm"]
    assert crm["source_ids"] == [] and crm["unverified"] is True
    assert "does not describe" not in crm["text"]
    assert "withheld" in crm["text"] and "update_customer" in crm["text"]
    assert "Customers, contacts and offers." not in crm["text"]


def test_an_undescribed_server_without_lookup_tools_names_its_tools(world):
    service, _ = world
    outbox = by_id(service.candidates(viewer("staff")))["outbox"]
    assert outbox["unverified"] is True and outbox["key_tools"] == []
    assert "send_mail" in outbox["text"]


def test_a_server_declared_by_a_shared_id_is_offered(make_map, tmp_path):
    # No access path names the server: the entry declares it by its id alone.
    shelf = source_dict("shelf", system="Shelf", coverage="Archived binders.", access=[])
    board = source_dict(
        "board.main",
        not_covered=[{"what": "old binders", "instead": "shelf"}],
        access=[{"via": "mcp", "target": "board", "key_tools": ["b"]}],
    )
    servers = [
        mcp_entry("shelf", "mcp-shelf", [operation("read_shelf")]),
        mcp_entry("board", "mcp-board", [operation("b")]),
    ]
    service, _ = _build(make_map, tmp_path, [shelf, board], servers)
    answer = service.candidates(viewer())
    entry = by_id(answer)["shelf"]
    assert entry["source_ids"] == ["shelf"] and "unverified" not in entry
    assert "Archived binders." in entry["text"]
    assert "[server: shelf]" in by_id(answer)["board"]["text"]


def test_a_reference_of_the_same_id_does_not_put_a_server_on_offer(make_map, tmp_path):
    # A reference says that no tool reaches it: it never leads to an offer.
    shelf = source_dict("shelf", kind="reference", system="Paper shelf", access=[])
    servers = [mcp_entry("shelf", "mcp-shelf", [operation("read_shelf")])]
    service, _ = _build(make_map, tmp_path, [shelf], servers)
    answer = service.candidates(viewer())
    assert answer["candidates"] == [] and answer["abstention_code"] == "no_visible_sources"
