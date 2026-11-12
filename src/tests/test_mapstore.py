"""Map loading: identity, staleness, forward compatibility, failure modes."""

from __future__ import annotations

from datetime import timedelta

import pytest

from mapstore.loader import MapError, MapStore, parse_source
from tests.conftest import NOW, source_dict


def test_loads_sources_by_id(make_map):
    store = make_map([source_dict("wiki.main"), source_dict("crm.main")])
    assert set(store.sources) == {"wiki.main", "crm.main"}
    assert store.get("wiki.main").system == "Wiki Main"


def test_duplicate_id_is_an_error(tmp_path):
    manifest_dir = tmp_path / "manifests"
    manifest_dir.mkdir(parents=True)
    import yaml

    for name in ("a.yaml", "b.yaml"):
        (manifest_dir / name).write_text(
            yaml.safe_dump(source_dict("wiki.main")), encoding="utf-8"
        )
    with pytest.raises(MapError, match="duplicate source id"):
        _ = MapStore(tmp_path).sources


def test_missing_map_dir_is_a_clear_error(tmp_path):
    with pytest.raises(MapError, match="knowledge map not found"):
        _ = MapStore(tmp_path / "nope").sources


def test_unknown_keys_are_tolerated(make_map):
    store = make_map(
        [source_dict("wiki.main", some_future_field={"nested": True})]
    )
    assert store.get("wiki.main") is not None


def test_stale_entry_is_marked_not_hidden(make_map):
    expired = source_dict(
        "wiki.main", valid_until=(NOW - timedelta(days=1)).isoformat()
    )
    store = make_map([expired])
    source = store.get("wiki.main")
    assert source is not None, "expired entries must stay in the map"
    assert source.stale(now=NOW)


def test_entry_without_ttl_is_never_stale(make_map):
    data = source_dict("wiki.main")
    data.pop("valid_until")
    store = make_map([data])
    assert store.get("wiki.main").stale(now=NOW) is False


def test_unknown_on_denied_value_is_rejected():
    with pytest.raises(MapError, match="on_denied"):
        parse_source(source_dict("x.y", on_denied="maybe"))


def test_source_without_id_is_rejected():
    with pytest.raises(MapError, match="without an id"):
        parse_source({"system": "nameless"})


def test_reload_picks_up_changed_manifests(make_map, tmp_path):
    import os

    import yaml

    store = make_map([source_dict("wiki.main")])
    assert store.get("wiki.main").coverage == "Everything about wiki.main"
    changed = source_dict("wiki.main", coverage="now different")
    path = tmp_path / "manifests" / "wiki.main.yaml"
    path.write_text(yaml.safe_dump(changed), encoding="utf-8")
    future = path.stat().st_mtime + 10
    os.utime(path, (future, future))
    assert store.get("wiki.main").coverage == "now different"


def test_reload_detects_deleted_manifests(make_map, tmp_path):
    """A pruned manifest must leave the served map — a newest-mtime watermark
    alone would keep routing to uninstalled software forever."""
    store = make_map([source_dict("wiki.main"), source_dict("crm.main")])
    assert set(store.sources) == {"wiki.main", "crm.main"}
    (tmp_path / "manifests" / "crm.main.yaml").unlink()
    assert set(store.sources) == {"wiki.main"}
    (tmp_path / "manifests" / "wiki.main.yaml").unlink()
    assert store.sources == {}


def test_explicit_nulls_do_not_become_the_string_none():
    """content_hash: null as the string "None" would pin a stale routing
    centroid forever; system/coverage would render literal "None" to the
    model."""
    parsed = parse_source(
        {"id": "x.y", "system": None, "coverage": None, "content_hash": None}
    )
    assert parsed.content_hash == ""
    assert parsed.system == "x.y"
    assert parsed.coverage == ""


def test_failed_reload_keeps_the_previous_map(make_map, tmp_path, caplog):
    """A torn manifest mid-rewrite must not take the server dark while a good
    previous map is in memory; the next change is picked up again."""
    import yaml as _yaml

    store = make_map([source_dict("wiki.main")])
    assert set(store.sources) == {"wiki.main"}
    torn = tmp_path / "manifests" / "crm.main.yaml"
    torn.write_text("id: [unclosed", encoding="utf-8")
    assert set(store.sources) == {"wiki.main"}, "previous map must survive"
    torn.write_text(_yaml.safe_dump(source_dict("crm.main")), encoding="utf-8")
    assert set(store.sources) == {"wiki.main", "crm.main"}


def test_broken_first_load_is_still_an_error(tmp_path):
    manifest_dir = tmp_path / "manifests"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "a.yaml").write_text("id: [unclosed", encoding="utf-8")
    with pytest.raises(MapError, match="invalid YAML"):
        _ = MapStore(tmp_path).sources


def test_malformed_values_surface_as_map_errors(tmp_path):
    """Third-party map writers produce arbitrary YAML: a non-ISO timestamp
    must become a named MapError, not a raw ValueError that bypasses the
    keep-last-good guard."""
    import yaml as _yaml

    manifest_dir = tmp_path / "manifests"
    manifest_dir.mkdir(parents=True)
    bad = source_dict("wiki.main", generated_at="13.11.2026")
    (manifest_dir / "wiki.main.yaml").write_text(_yaml.safe_dump(bad), encoding="utf-8")
    with pytest.raises(MapError, match="malformed manifest"):
        _ = MapStore(tmp_path).sources


def test_malformed_reload_keeps_the_previous_map(make_map, tmp_path):
    import yaml as _yaml

    store = make_map([source_dict("wiki.main")])
    assert set(store.sources) == {"wiki.main"}
    bad = source_dict("crm.main", generated_at="13.11.2026")
    (tmp_path / "manifests" / "crm.main.yaml").write_text(
        _yaml.safe_dump(bad), encoding="utf-8"
    )
    assert set(store.sources) == {"wiki.main"}
