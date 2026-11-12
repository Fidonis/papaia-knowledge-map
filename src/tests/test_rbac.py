"""Deterministic trimming: what each caller may know, and nothing beyond."""

from __future__ import annotations

from auth.models import Caller
from rbac import denied_stub, mentions, split_by_visibility
from tests.conftest import source_dict

OPEN = source_dict("wiki.main", system="Company Wiki")
FINANCE = source_dict(
    "erp.finance",
    system="ERP Finance",
    required_roles=["finance"],
    topics=[{"id": "finance.invoices", "label": "invoices"}],
)
HR_HIDDEN = source_dict(
    "hr.payroll",
    system="Payroll System",
    required_roles=["hr"],
    on_denied="hidden",
)
HR_ACK = source_dict(
    "hr.vacation",
    system="Vacation Planner",
    required_roles=["hr"],
    on_denied="acknowledge",
    topics=[{"id": "hr.vacation", "label": "vacation"}],
)


def caller(*roles: str) -> Caller:
    return Caller(sub="user-1", roles=frozenset(roles))


def test_unrestricted_entries_are_visible_to_everyone(make_map):
    store = make_map([OPEN, FINANCE])
    visible, acknowledged = split_by_visibility(store, caller("user"))
    assert [s.id for s in visible] == ["wiki.main"]
    assert acknowledged == []


def test_matching_role_grants_visibility(make_map):
    store = make_map([OPEN, FINANCE])
    visible, _ = split_by_visibility(store, caller("user", "finance"))
    assert {s.id for s in visible} == {"wiki.main", "erp.finance"}


def test_hidden_denial_leaves_no_trace(make_map):
    store = make_map([OPEN, HR_HIDDEN])
    visible, acknowledged = split_by_visibility(store, caller("user"))
    assert {s.id for s in visible} == {"wiki.main"}
    assert acknowledged == [], "hidden entries must not appear anywhere"


def test_acknowledge_denial_yields_a_stub_without_content(make_map):
    store = make_map([OPEN, HR_ACK])
    _, acknowledged = split_by_visibility(store, caller("user"))
    assert [s.id for s in acknowledged] == ["hr.vacation"]
    stub = denied_stub(acknowledged[0])
    assert stub["access_denied"] is True
    assert stub["required_roles"] == ["hr"]
    # The stub names the system but must not leak coverage or topics.
    assert "coverage" not in stub
    assert "topics" not in stub


def test_mentions_gates_the_acknowledge_stub(make_map):
    store = make_map([HR_ACK])
    _, acknowledged = split_by_visibility(store, caller("user"))
    source = acknowledged[0]
    assert mentions("how do I plan my vacation days", source)
    assert not mentions("unpaid invoices from march", source)


def test_hidden_sources_leave_no_trace_in_cross_references(make_map):
    """An `instead` pointer or dependency naming a hidden source would leak
    its existence and content class through a visible entry."""
    from mapstore.loader import parse_source
    from rbac import (
        disclosable_ids,
        sanitize_manifest,
        visible_depends_on,
        visible_not_covered,
    )

    pointing = source_dict(
        "wiki.main",
        system="Company Wiki",
        not_covered=[{"what": "salary and payroll data", "instead": "hr.payroll"}],
        depends_on=["hr.payroll", "erp.finance"],
    )
    store = make_map([pointing, FINANCE, HR_HIDDEN])
    visible, acknowledged = split_by_visibility(store, caller("finance"))
    disclosable = disclosable_ids(visible, acknowledged)
    assert "hr.payroll" not in disclosable

    wiki = store.get("wiki.main")
    trimmed = visible_not_covered(wiki, disclosable)
    assert trimmed == [{"what": "salary and payroll data", "instead": None}]
    assert visible_depends_on(wiki, disclosable) == ["erp.finance"]

    manifest = sanitize_manifest(wiki, disclosable)
    assert "hr.payroll" not in str(manifest)
    assert manifest["depends_on"] == ["erp.finance"]
    # The underlying parsed source is untouched — trimming is per caller.
    assert parse_source(pointing).not_covered[0].instead == "hr.payroll"


def test_disclosable_cross_references_stay(make_map):
    from rbac import disclosable_ids, visible_not_covered

    pointing = source_dict(
        "wiki.main",
        not_covered=[{"what": "vacation requests", "instead": "hr.vacation"}],
    )
    store = make_map([pointing, HR_ACK])
    visible, acknowledged = split_by_visibility(store, caller("user"))
    disclosable = disclosable_ids(visible, acknowledged)
    # Acknowledge-mode sources are disclosable: their existence is not secret.
    trimmed = visible_not_covered(store.get("wiki.main"), disclosable)
    assert trimmed[0]["instead"] == "hr.vacation"


def test_mentions_matches_topic_synonyms(make_map):
    """An acknowledge stub must fire on synonym wordings too — 'Urlaub' asks
    for the vacation planner just as much as 'vacation' does."""
    ack = source_dict(
        "hr.vacation",
        system="Vacation Planner",
        required_roles=["hr"],
        on_denied="acknowledge",
        topics=[{"id": "hr.vacation", "label": "vacation", "synonyms": ["Urlaub"]}],
    )
    store = make_map([ack])
    source = store.get("hr.vacation")
    assert mentions("wie beantrage ich meinen Urlaub", source)
    assert not mentions("unrelated question about invoices", source)
