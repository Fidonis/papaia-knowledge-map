"""Inventory of connected servers from the platform catalog (`services.json`).

The map inventories every `mcp` entry of the catalog, read with the kit's
reader, instead of the `kind: mcp` manifests the renderer derived from the
chat client's configuration. A new catalog entry appears in the map without
any change to the map or its configuration.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from papaia_kit.catalog import ServicesReader, content_hash, parse_services
from starlette.testclient import TestClient

from config import ConfigError, Settings, get_settings
from mapstore.catalog import inventory_id
from mapstore.loader import MapStore
from mcp_app.server import build_authz, create_app, create_service
from service import MapService, Viewer
from tests.conftest import source_dict
from tests.fakes import AUDIENCE, ISSUER, FakeIssuer

ADMIN = "Zr4Lk8Qw2Np6Tx9Vb3Hm7Jc5"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def operation(name: str, effect: str = "read", data_class: str = "internal") -> dict:
    op = {
        "name": name,
        "version": 1,
        "title": {"de": name, "en": name},
        "via": "tools",
        "effect": effect,
        "retry": "safe" if effect == "read" else "at_most_once",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "data_class_max": data_class,
        "rights_check": "server",
    }
    if effect in ("write", "delete", "check"):
        op["input_schema"] = {"type": "object", "properties": {"document_id": {"type": "integer"}}}
        op["resource"] = {"type": "document", "id_field": "document_id"}
    return op


def mcp_entry(entry_id: str, audience: str, operations: list[dict], **extra) -> dict:
    entry = {
        "id": entry_id,
        "provider": entry_id.split(".")[0],
        "version": "1.0.0",
        "kind": "mcp",
        "trust": "addon",
        "title": {"de": f"{entry_id} DE", "en": f"{entry_id} EN"},
        "description": {"de": "Beschreibung", "en": f"Description of {entry_id}"},
        "address": f"http://{entry_id.split('.')[0]}:8000/mcp",
        "audience": audience,
        "identity": ["person"],
        "operations": operations,
        **extra,
    }
    entry["content_hash"] = content_hash(entry)
    return entry


PAPERLESS = mcp_entry(
    "paperless.documents",
    "mcp-paperless",
    [
        operation("search_documents", data_class="confidential"),
        operation("get_document", data_class="confidential"),
        operation("add_note", effect="write", data_class="confidential"),
        operation("delete_document", effect="delete", data_class="confidential"),
    ],
    standard_operations=["describe_access", "check_access"],
)
QDRANT = mcp_entry(
    "qdrant",
    "mcp-qdrant",
    [operation("search_collection_by_text"), operation("upsert_points", effect="write")],
)
PROBE = mcp_entry("probe.notes", "mcp-probe-notes", [operation("read_note")])
SELF = mcp_entry("knowledge-map", AUDIENCE, [operation("find_knowledge_source")])
REST = {
    "id": "flow.runs",
    "provider": "papaia-flow",
    "version": "1.0.0",
    "kind": "rest",
    "trust": "platform",
    "title": {"de": "Abläufe", "en": "Runs"},
    "address": "http://flow:8080",
    "audience": "flow",
    "identity": ["person"],
}
REST["content_hash"] = content_hash(REST)


def write_catalog(path: Path, *entries: dict, generated_at: str = "2026-11-21T09:00:00Z") -> None:
    document = {
        "format": "papaia.platform-services/1",
        "generated_at": generated_at,
        "addon_api": 7,
        "identity": {
            "issuer": "https://auth.example.org/realms/papaia",
            "token_endpoint_internal": "http://keycloak:8080/realms/papaia/token",
            "jwks_uri_internal": "http://keycloak:8080/realms/papaia/certs",
        },
        "services": list(entries),
        "models": [],
    }
    data = json.dumps(document).encode()
    parse_services(data)  # the fixture itself must be a valid catalog
    # Written the way the core writes it: temporary file, then rename.
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


@pytest.fixture
def catalog(tmp_path):
    """A catalog file, a reader with a test clock, and a map over both."""
    path = tmp_path / "platform" / "services.json"
    path.parent.mkdir()
    clock = Clock()
    reader = ServicesReader(path, clock=clock)
    return path, clock, reader


def store_with(make_map, reader, sources: list[dict]) -> MapStore:
    """The rendered map of `make_map` (written to the test's tmp_path), read
    together with the catalog."""
    plain = make_map(sources)
    return MapStore(plain.directory, catalog=reader, self_audience=AUDIENCE)


def service_over(store: MapStore) -> MapService:
    return create_service(Settings(oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE), store)


# ------------------------------------------------------------------ tests


def test_new_catalog_entry_appears_in_the_map_without_config_change(make_map, catalog, tmp_path):
    path, clock, reader = catalog
    write_catalog(path, PAPERLESS)
    store = store_with(make_map, reader, [source_dict("wiki.main")])
    service = service_over(store)
    admin = Viewer(roles=None)
    assert service.topics(admin)["unmapped_servers"] == ["paperless.documents EN"]

    # The core renders a new catalog (an add-on was installed); the map and
    # its settings stay untouched.
    write_catalog(path, PAPERLESS, PROBE, generated_at="2026-11-21T09:05:00Z")
    clock.now += 30  # the kit reader re-checks the file at most every 30 s
    topics = service.topics(admin)
    assert topics["unmapped_servers"] == ["paperless.documents EN", "probe.notes EN"]
    probe = service.describe(admin, inventory_id("probe.notes"))
    assert probe["kind"] == "mcp"
    assert probe["catalog"]["id"] == "probe.notes"
    assert probe["access"] == [
        {"via": "mcp", "target": "probe.notes", "key_tools": ["read_note"]}
    ]


def test_inventory_entry_mirrors_the_catalog_entry(make_map, catalog):
    path, _clock, reader = catalog
    write_catalog(path, PAPERLESS)
    store = store_with(make_map, reader, [])
    server = store.get(inventory_id("paperless.documents"))
    assert server is not None
    assert server.kind == "mcp"
    assert server.undeclared is True
    assert server.system == "paperless.documents EN"
    assert server.coverage == "Description of paperless.documents"
    assert server.content_hash == PAPERLESS["content_hash"]
    # Only reading operations are tools to look something up with; standard
    # operations are no knowledge tools.
    assert server.key_tools == ("search_documents", "get_document")
    # Effect and data class are the catalog's own values (PLT-03-A3).
    assert server.raw["operations"] == [
        {"name": "search_documents", "effect": "read", "data_class_max": "confidential"},
        {"name": "get_document", "effect": "read", "data_class_max": "confidential"},
        {"name": "add_note", "effect": "write", "data_class_max": "confidential"},
        {"name": "delete_document", "effect": "delete", "data_class_max": "confidential"},
    ]
    assert server.raw["catalog"] == {
        "id": "paperless.documents",
        "provider": "paperless",
        "version": "1.0.0",
        "content_hash": PAPERLESS["content_hash"],
    }
    # Internal address and audience never reach a caller.
    assert "address" not in json.dumps(server.raw)
    assert "mcp-paperless" not in json.dumps(server.raw)


def test_a_source_with_the_catalog_id_declares_the_server(make_map, catalog, tmp_path):
    path, _clock, reader = catalog
    write_catalog(path, PAPERLESS)
    documents = source_dict(
        "paperless.documents",
        required_roles=["finance"],
        access=[
            {
                "via": "mcp",
                "target": "paperless.documents",
                "key_tools": ["search_documents", "get_document"],
            }
        ],
    )
    store = store_with(make_map, reader, [documents])
    server = store.get(inventory_id("paperless.documents"))
    assert server.undeclared is False
    # The server is the access path of a hidden source: it inherits its roles,
    # so the inventory does not reveal the source to everyone else.
    assert server.required_roles == ("finance",)
    service = service_over(store)
    assert service.topics(Viewer(roles=frozenset({"staff"})))["unmapped_servers"] == []
    staff = service.describe(Viewer(roles=frozenset({"staff"})), server.id)
    assert staff == {"error": "unknown_source", "source_id": server.id}


def test_a_path_naming_the_catalog_id_declares_the_server(make_map, catalog):
    path, _clock, reader = catalog
    write_catalog(path, PAPERLESS, QDRANT)
    wiki = source_dict(
        "wiki.main",
        access=[
            {"via": "rag", "target": "qdrant", "key_tools": ["search_collection_by_text"]},
        ],
    )
    store = store_with(make_map, reader, [wiki])
    assert store.get(inventory_id("qdrant")).undeclared is False
    assert store.get(inventory_id("paperless.documents")).undeclared is True


def test_key_tools_are_operation_names_of_the_catalog_entry(make_map, catalog, caplog):
    path, _clock, reader = catalog
    write_catalog(path, PAPERLESS)
    documents = source_dict(
        "paperless.documents",
        access=[
            {
                "via": "mcp",
                "target": "paperless.documents",
                "key_tools": ["search_documents", "export_everything", "describe_access"],
            }
        ],
    )
    store = store_with(make_map, reader, [documents])
    # A tool the entry does not declare is not recommended (PLT-03-A2): the
    # caller would reach a tool of unknown effect and the highest data class.
    assert store.get("paperless.documents").key_tools == ("search_documents",)
    assert "export_everything" in caplog.text
    assert "paperless.documents" in caplog.text


def test_rendered_inventory_manifests_are_not_a_second_source(make_map, catalog):
    path, _clock, reader = catalog
    write_catalog(path, PAPERLESS)
    legacy = source_dict(
        "mcp.mediawiki",
        kind="mcp",
        undeclared=True,
        access=[{"via": "mcp", "target": "MediaWiki"}],
    )
    store = store_with(make_map, reader, [source_dict("wiki.main"), legacy])
    assert "mcp.mediawiki" not in store.sources
    assert set(store.sources) == {"wiki.main", inventory_id("paperless.documents")}


def test_without_a_catalog_the_rendered_map_is_served_unchanged(make_map, catalog):
    _path, _clock, reader = catalog  # the file does not exist: stand-alone
    legacy = source_dict(
        "mcp.mediawiki", kind="mcp", undeclared=True, access=[{"via": "mcp", "target": "MediaWiki"}]
    )
    store = store_with(make_map, reader, [source_dict("wiki.main"), legacy])
    assert set(store.sources) == {"wiki.main", "mcp.mediawiki"}
    assert store.catalog_status()["absent"] is True


def test_an_invalid_catalog_keeps_the_last_valid_inventory(make_map, catalog):
    path, clock, reader = catalog
    write_catalog(path, PAPERLESS)
    store = store_with(make_map, reader, [source_dict("wiki.main")])
    assert inventory_id("paperless.documents") in store.sources

    path.write_text('{"format": "papaia.platform-services/1", "unknown": 1}', encoding="utf-8")
    clock.now += 30
    assert inventory_id("paperless.documents") in store.sources
    status = store.catalog_status()
    assert status["ok"] is False
    assert status["error"]


def test_an_invalid_first_catalog_yields_no_inventory(make_map, catalog):
    path, _clock, reader = catalog
    path.write_text("not json", encoding="utf-8")
    legacy = source_dict("mcp.mediawiki", kind="mcp", undeclared=True)
    store = store_with(make_map, reader, [source_dict("wiki.main"), legacy])
    # The catalog exists but is broken: the old inventory does not come back
    # as a fallback, the map serves its declared entries only.
    assert set(store.sources) == {"wiki.main"}
    assert store.catalog_status()["ok"] is False


def test_a_vanished_entry_leaves_the_map(make_map, catalog):
    path, clock, reader = catalog
    write_catalog(path, PAPERLESS, PROBE)
    store = store_with(make_map, reader, [])
    assert inventory_id("probe.notes") in store.sources
    write_catalog(path, PAPERLESS, generated_at="2026-11-21T09:10:00Z")
    clock.now += 30
    assert inventory_id("probe.notes") not in store.sources


def test_a_changed_entry_changes_the_inventory(make_map, catalog):
    path, clock, reader = catalog
    write_catalog(path, PROBE)
    store = store_with(make_map, reader, [])
    before = store.get(inventory_id("probe.notes"))
    changed = mcp_entry(
        "probe.notes", "mcp-probe-notes", [operation("read_note"), operation("list_notes")]
    )
    write_catalog(path, changed, generated_at="2026-11-21T09:15:00Z")
    clock.now += 30
    after = store.get(inventory_id("probe.notes"))
    assert after.content_hash != before.content_hash
    assert after.key_tools == ("read_note", "list_notes")


def test_own_entry_and_other_kinds_are_not_inventoried(make_map, catalog):
    path, _clock, reader = catalog
    write_catalog(path, SELF, REST, PROBE)
    store = store_with(make_map, reader, [])
    assert set(store.sources) == {inventory_id("probe.notes")}


def test_a_declared_entry_wins_over_an_inventory_id(make_map, catalog):
    path, _clock, reader = catalog
    write_catalog(path, PROBE)
    clash = source_dict(inventory_id("probe.notes"), system="Hand-written")
    store = store_with(make_map, reader, [clash])
    assert store.get(inventory_id("probe.notes")).system == "Hand-written"


def widget(widget_id: str, operation_name: str, **extra) -> dict:
    """A widget as the core renders it into the catalog: `input` and
    `refresh` filled with their defaults."""
    return {
        "id": widget_id,
        "title": {"de": f"{widget_id} DE", "en": f"{widget_id} EN"},
        "operation": operation_name,
        "input": {},
        "content_type": "list",
        "refresh": 300,
        "visible_for_roles": ["paperless-user"],
        **extra,
    }


PAPERLESS_WITH_WIDGETS = mcp_entry(
    "paperless.documents",
    "mcp-paperless",
    PAPERLESS["operations"],
    standard_operations=["describe_access", "check_access"],
    widgets=[
        widget(
            "recent",
            "search_documents",
            input={"query": "inbox"},
            link_target={"module": "paperless", "target": "documents", "item_target": "document"},
        ),
        widget("inbox-count", "search_documents", content_type="count", refresh=900),
    ],
)


def _without_hash(raw: dict) -> dict:
    """An inventory entry without the fields that carry the entry's hash."""
    rest = {key: value for key, value in raw.items() if key != "content_hash"}
    rest["catalog"] = {k: v for k, v in raw["catalog"].items() if k != "content_hash"}
    return rest


def test_a_catalog_with_widgets_is_read_and_the_widgets_are_ignored(make_map, catalog, tmp_path):
    """Since kit 0.4.0 a catalog entry may carry `widgets` (start-page views of
    its reading operations). The map reads such a catalog and builds the same
    inventory as without them; widgets are not part of the map."""
    path, _clock, reader = catalog
    write_catalog(path, PAPERLESS_WITH_WIDGETS, PROBE)
    store = store_with(make_map, reader, [source_dict("wiki.main")])
    assert store.catalog_status()["ok"] is True
    assert set(store.sources) == {
        "wiki.main",
        inventory_id("paperless.documents"),
        inventory_id("probe.notes"),
    }
    with_widgets = store.get(inventory_id("paperless.documents"))
    assert with_widgets.content_hash == PAPERLESS_WITH_WIDGETS["content_hash"]
    assert "widget" not in json.dumps(with_widgets.raw)

    plain_path = tmp_path / "plain" / "services.json"
    plain_path.parent.mkdir()
    write_catalog(plain_path, PAPERLESS, PROBE)
    plain_store = store_with(make_map, ServicesReader(plain_path, clock=Clock()), [])
    plain = plain_store.get(inventory_id("paperless.documents"))
    assert _without_hash(with_widgets.raw) == _without_hash(plain.raw)
    assert with_widgets.key_tools == plain.key_tools
    assert with_widgets.required_roles == plain.required_roles


def test_settings_name_the_mounted_catalog(monkeypatch):
    monkeypatch.setenv("OIDC_ISSUER_URL", ISSUER)
    monkeypatch.setenv("OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("KM_CATALOG_FILE", raising=False)
    assert settings_now().catalog_file == "/run/papaia/platform/services.json"
    monkeypatch.setenv("KM_CATALOG_FILE", "/srv/platform/services.json")
    assert settings_now().catalog_file == "/srv/platform/services.json"
    for bad in ("relative/services.json", "/srv/" + "x" * 5000, "/srv/a\nb"):
        monkeypatch.setenv("KM_CATALOG_FILE", bad)
        with pytest.raises(ConfigError):
            settings_now()


def settings_now() -> Settings:
    get_settings.cache_clear()
    try:
        return get_settings()
    finally:
        get_settings.cache_clear()


def test_app_inventories_the_configured_catalog(tmp_path):
    """Through the real app: the admin map lists a catalog entry and reports
    the reader's state."""
    map_dir = tmp_path / "map"
    (map_dir / "manifests").mkdir(parents=True)
    catalog_file = tmp_path / "services.json"
    write_catalog(catalog_file, PAPERLESS)
    allowlist = tmp_path / "azp-allowlist.json"
    allowlist.write_text(json.dumps({"version": 1, "audiences": {}}), encoding="utf-8")
    issuer = FakeIssuer()
    settings = replace(
        Settings(oidc_issuer_url=ISSUER, oidc_audience=AUDIENCE, authz_allowlist_file=str(allowlist)),
        map_dir=str(map_dir),
        catalog_file=str(catalog_file),
        admin_token=ADMIN,
    )
    from auth.authz import JwksFetcher

    authz = build_authz(settings, jwks=JwksFetcher(ISSUER, transport=issuer.transport()))
    with TestClient(create_app(settings, authz=authz)) as client:
        body = client.get("/admin/api/map", headers={"Authorization": f"Bearer {ADMIN}"}).json()
    assert [e["id"] for e in body["entries"]] == [inventory_id("paperless.documents")]
    assert body["catalog"]["ok"] is True
    assert body["catalog"]["absent"] is False
    assert body["catalog"]["digest"].startswith("sha256:")


def test_a_path_is_visible_when_the_entry_and_the_path_are(make_map, catalog):
    path, _clock, reader = catalog
    write_catalog(path, PAPERLESS)
    legal = source_dict(
        "legal.files",
        required_roles=["legal"],
        access=[
            {
                "via": "mcp",
                "target": "paperless.documents",
                "key_tools": ["search_documents"],
                "required_roles": ["staff"],
            }
        ],
    )
    service = service_over(store_with(make_map, reader, [legal]))
    server = inventory_id("paperless.documents")
    # The entry needs `legal`, the path `staff`: both are needed.
    for roles in (("staff",), ("legal",), ()):
        assert service.describe(Viewer(roles=frozenset(roles)), server) == {
            "error": "unknown_source",
            "source_id": server,
        }
    seen = service.describe(Viewer(roles=frozenset({"legal", "staff"})), server)
    assert seen["id"] == server
