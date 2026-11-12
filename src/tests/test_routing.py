"""Routing behaviour against the lexical fallback embedder.

The lexical scorer is deterministic, so these tests pin the *mechanics*
(negative knowledge, abstention, ambiguity, source of truth), not retrieval
quality — quality is what eval/ measures against a real embedder.
"""

from __future__ import annotations

import pytest

from routing.embedder import LexicalEmbedder
from routing.engine import RoutingEngine
from tests.conftest import source_dict

WIKI = source_dict(
    "wiki.main",
    system="Company Wiki",
    coverage="Process documentation, onboarding guides, error code knowledge",
    topics=[{"id": "org.processes", "label": "processes", "synonyms": ["workflow", "procedure"]}],
    example_queries=["how do I request vacation", "what is the escalation procedure"],
    not_covered=[{"what": "customer contacts and deals", "instead": "crm.main"}],
)
CRM = source_dict(
    "crm.main",
    system="CRM",
    coverage="Customer master data, contacts, service tickets, deals",
    topics=[{"id": "sales.customers", "label": "customers", "synonyms": ["accounts", "contacts"]}],
    example_queries=["who is the contact at company X", "open tickets for customer Y"],
)
ERP = source_dict(
    "erp.main",
    system="ERP",
    coverage="Products, prices, invoices, revenue reports",
    topics=[{"id": "finance.invoices", "label": "invoices"}],
    example_queries=["what does product Z cost", "unpaid invoices this month"],
)


def engine_for(store) -> RoutingEngine:
    return RoutingEngine(
        store,
        LexicalEmbedder(),
        abstention_threshold=0.2,
        ambiguity_margin=0.05,
    )


async def test_routes_to_the_matching_source(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = engine_for(store)
    result = await engine.rank(
        "escalation procedure for a service incident", list(store.sources.values()), k=3
    )
    assert not result.abstention
    assert result.ranked[0].source.id == "wiki.main"


async def test_abstains_on_unrelated_need(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = engine_for(store)
    result = await engine.rank("qqq zzz xxyzzy", list(store.sources.values()), k=3)
    assert result.abstention
    assert result.ranked == []
    assert "relevance floor" in (result.abstention_reason or "")


async def test_abstains_when_caller_sees_no_sources(make_map):
    store = make_map([WIKI])
    engine = engine_for(store)
    result = await engine.rank("anything", [], k=3)
    assert result.abstention
    assert "visible" in (result.abstention_reason or "")


async def test_not_covered_demotes_and_redirects(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = engine_for(store)
    # Phrased so the wiki scores lexically (documentation) although the
    # content class (customer contacts) is declared not covered there.
    result = await engine.rank(
        "customer contacts documentation", list(store.sources.values()), k=3
    )
    ranked_ids = [e.source.id for e in result.ranked]
    assert ranked_ids[0] == "crm.main"
    crm_entry = result.ranked[0]
    assert crm_entry.redirected_from == "wiki.main"
    assert any("redirects" in why for why in crm_entry.why)
    wiki_entry = next(e for e in result.ranked if e.source.id == "wiki.main")
    assert any("not covered" in why for why in wiki_entry.why)


async def test_ambiguity_is_reported_not_resolved(make_map):
    twin_a = source_dict("a.main", system="Archive A", coverage="contract documents archive")
    twin_b = source_dict("b.main", system="Archive B", coverage="contract documents archive")
    store = make_map([twin_a, twin_b])
    engine = engine_for(store)
    result = await engine.rank("contract documents", list(store.sources.values()), k=2)
    assert not result.abstention
    assert set(result.ambiguous) == {"a.main", "b.main"}


async def test_source_of_truth_wins_near_ties(make_map):
    contender = source_dict(
        "wiki.contracts",
        system="Wiki contract pages",
        coverage="contract documents overview",
        topics=[{"id": "legal.contracts", "label": "contracts"}],
    )
    owner = source_dict(
        "dms.contracts",
        system="DMS contract archive",
        coverage="contract documents overview",
        topics=[{"id": "legal.contracts", "label": "contracts"}],
        source_of_truth_for=["legal.contracts"],
    )
    store = make_map([contender, owner])
    engine = engine_for(store)
    result = await engine.rank("contract documents overview", list(store.sources.values()), k=2)
    assert result.ranked[0].source.id == "dms.contracts"
    assert any("source of truth" in why for why in result.ranked[0].why)


async def test_match_grades_cover_the_spectrum(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = engine_for(store)
    result = await engine.rank(
        "unpaid invoices and product prices", list(store.sources.values()), k=3
    )
    assert result.ranked[0].source.id == "erp.main"
    assert result.ranked[0].match in ("exact", "strong")
    assert all(e.match in ("exact", "strong", "partial", "fallback") for e in result.ranked)


async def test_k_truncates_the_result(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = engine_for(store)
    result = await engine.rank(
        "customer tickets and invoices and processes", list(store.sources.values()), k=1
    )
    assert len(result.ranked) == 1


@pytest.mark.parametrize("threshold", [0.0, 0.99])
async def test_abstention_threshold_is_configuration(make_map, threshold):
    store = make_map([WIKI])
    engine = RoutingEngine(
        store, LexicalEmbedder(), abstention_threshold=threshold, ambiguity_margin=0.05
    )
    result = await engine.rank("escalation procedure", list(store.sources.values()), k=1)
    assert result.abstention is (threshold == 0.99)


class _FailingEmbedder:
    """Simulates LiteLLM without the configured model: every call errors."""

    async def embed(self, texts):
        import httpx

        raise httpx.ConnectError("embedding endpoint unreachable")


async def test_falls_back_to_lexical_when_the_embedder_fails(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = RoutingEngine(
        store,
        _FailingEmbedder(),
        abstention_threshold=0.2,
        ambiguity_margin=0.05,
    )
    result = await engine.rank(
        "escalation procedure for a service incident", list(store.sources.values()), k=3
    )
    assert not result.abstention
    assert result.ranked[0].source.id == "wiki.main"


async def test_non_positive_k_still_returns_the_top_source(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = engine_for(store)
    for k in (0, -3):
        result = await engine.rank(
            "escalation procedure for a service incident",
            list(store.sources.values()),
            k=k,
        )
        assert not result.abstention
        assert [e.source.id for e in result.ranked] == ["wiki.main"]


class _ScriptedEmbedder:
    """Fixed vectors per marker token, for pinning score arithmetic."""

    VECTORS = {
        "alpha": [1.0, 0.0],
        "beta": [0.8, 0.6],
        "need": [1.0, 0.0],
    }

    async def embed(self, texts):
        out = []
        for text in texts:
            for marker, vector in self.VECTORS.items():
                if marker in text:
                    out.append(vector)
                    break
            else:
                out.append([0.0, 1.0])
        return out


async def test_source_of_truth_swap_does_not_cause_a_false_abstention(make_map):
    """Abstention and grades are judged on the score order: the owner of a
    contested topic may rank first on a near-tie, but a below-threshold owner
    must not turn an answerable need into an abstention."""
    shared = [{"id": "legal.contracts", "label": "contracts"}]
    a = source_dict("a.main", coverage="alpha", topics=shared)
    b = source_dict(
        "b.main",
        coverage="beta",
        topics=shared,
        source_of_truth_for=["legal.contracts"],
    )
    store = make_map([a, b])
    # Scores: a=1.0, b=0.8. Threshold sits between them; the margin makes the
    # pair a near-tie, so the swap puts owner b first.
    engine = RoutingEngine(
        store,
        _ScriptedEmbedder(),
        abstention_threshold=0.9,
        ambiguity_margin=0.5,
    )
    result = await engine.rank("need", list(store.sources.values()), k=2)
    assert not result.abstention
    assert result.ranked[0].source.id == "b.main"
    assert result.ranked[1].source.id == "a.main"
    # The owner inherits at least the grade of the entry it displaced: a top
    # result graded below its runner-up would steer a grade-preferring agent
    # straight back to the loser of the tiebreak.
    assert result.ranked[0].match == "exact"


async def test_instead_boost_does_not_defeat_abstention(make_map):
    """A redirect reorders qualified candidates; it must not lift a target
    that is itself below the relevance floor across it."""
    shared_vectors = dict(_ScriptedEmbedder.VECTORS)
    shared_vectors.update(
        {"lowone": [0.2, 1.0], "lowtwo": [0.15, 1.0], "lowneed": [1.0, 0.0]}
    )

    class _LowEmbedder(_ScriptedEmbedder):
        VECTORS = shared_vectors

    a = source_dict(
        "low.one",
        coverage="lowone",
        not_covered=[{"what": "customer invoices", "instead": "low.two"}],
    )
    b = source_dict("low.two", coverage="lowtwo")
    store = make_map([a, b])
    engine = RoutingEngine(
        store,
        _LowEmbedder(),
        abstention_threshold=0.25,
        ambiguity_margin=0.05,
    )
    result = await engine.rank(
        "lowneed customer invoices", list(store.sources.values()), k=2
    )
    # Without the floor guard the boost would lift low.two to 0.25 and route
    # confidently; the honest answer is an abstention.
    assert result.abstention


async def test_negative_scores_are_demoted_downwards(make_map):
    """Halving a negative cosine would RAISE the demoted source; declared
    non-coverage must never improve a rank."""
    shared_vectors = dict(_ScriptedEmbedder.VECTORS)
    shared_vectors.update(
        {"negone": [-0.1, 1.0], "negtwo": [-0.08, 1.0], "negneed": [1.0, 0.0]}
    )

    class _NegEmbedder(_ScriptedEmbedder):
        VECTORS = shared_vectors

    a = source_dict(
        "neg.one",
        coverage="negone",
        not_covered=[{"what": "customer invoices"}],
    )
    b = source_dict("neg.two", coverage="negtwo")
    store = make_map([a, b])
    engine = RoutingEngine(
        store,
        _NegEmbedder(),
        abstention_threshold=-1.0,
        ambiguity_margin=0.001,
    )
    result = await engine.rank(
        "negneed customer invoices", list(store.sources.values()), k=2
    )
    assert [e.source.id for e in result.ranked] == ["neg.two", "neg.one"]


async def test_degraded_fallback_uses_the_lexical_floor_and_flags_it(make_map):
    """A dense-calibrated abstention floor would abstain on nearly everything
    in the lexical score space — an embedding outage must not become
    fleet-wide confident 'not available' answers, and the caller must see
    that the ranking is degraded."""
    store = make_map([WIKI, CRM, ERP])
    engine = RoutingEngine(
        store,
        _FailingEmbedder(),
        abstention_threshold=0.9,  # calibrated for dense scores
        ambiguity_margin=0.05,
        lexical_abstention_threshold=0.2,
    )
    result = await engine.rank(
        "escalation procedure for a service incident", list(store.sources.values()), k=3
    )
    assert result.degraded
    assert not result.abstention
    assert result.ranked[0].source.id == "wiki.main"


async def test_counter_examples_demote_a_source(make_map):
    """Author-declared 'must NOT land here' queries carry the same negative
    signal as not_covered — they must not be a silent no-op."""
    lure = source_dict(
        "crm.lure",
        system="CRM",
        coverage="Customer master data, contacts, service tickets, deals",
        counter_examples=["escalation procedure for a service incident"],
    )
    rival = source_dict(
        "wiki.docs",
        system="Wiki",
        coverage="Escalation procedure handbook for service incidents",
    )
    store = make_map([lure, rival])
    engine = engine_for(store)
    result = await engine.rank(
        "escalation procedure for a service incident", list(store.sources.values()), k=2
    )
    assert not result.abstention
    assert result.ranked[0].source.id == "wiki.docs"
    demoted = next(e for e in result.ranked if e.source.id == "crm.lure")
    assert any("counter-example" in why for why in demoted.why)
