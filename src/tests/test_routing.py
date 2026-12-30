"""Routing behaviour without an embedding model (the word matcher alone).

The word matcher is deterministic, so these tests pin the *mechanics*
(negative knowledge, abstention, ambiguity, source of truth), not retrieval
quality — quality is what eval/ measures. The matcher itself is covered in
test_words.py.
"""

from __future__ import annotations

import pytest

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
        None,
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
        store, None, abstention_threshold=threshold, ambiguity_margin=0.05
    )
    result = await engine.rank("escalation procedure", list(store.sources.values()), k=1)
    assert result.abstention is (threshold == 0.99)


class _FailingEmbedder:
    """Simulates LiteLLM without the configured model: every call errors."""

    async def embed(self, texts):
        import httpx

        raise httpx.ConnectError("embedding endpoint unreachable")


async def test_falls_back_to_the_word_matcher_when_the_embedder_fails(make_map):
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


async def test_degraded_fallback_uses_the_word_floor_and_flags_it(make_map):
    """A dense-calibrated abstention floor would abstain on nearly everything
    in the word matcher's score space — an embedding outage must not become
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


async def test_negative_knowledge_fires_on_inflected_words(make_map):
    """A note declared in the singular must fire on a need in the plural."""
    keeper = source_dict(
        "docs.main",
        system="Docs",
        coverage="Handbook pages about invoice processing",
        not_covered=[{"what": "invoice", "instead": "erp.main"}],
    )
    store = make_map([keeper, ERP])
    engine = engine_for(store)
    result = await engine.rank("handbook invoices", list(store.sources.values()), k=2)
    docs = next(e for e in result.ranked if e.source.id == "docs.main")
    assert any("not covered" in why for why in docs.why)


async def test_word_matcher_alone_needs_no_embedder_and_is_not_degraded(make_map):
    store = make_map([WIKI, CRM, ERP])
    result = await engine_for(store).rank("unpaid invoices", list(store.sources.values()), k=3)
    assert result.ranked[0].source.id == "erp.main"
    assert not result.degraded


class _FixedEmbedder:
    """Every text gets the same direction: the embedding score is a constant,
    so only the word matcher can tell sources apart."""

    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


async def test_embedding_floor_applies_when_an_embedder_is_configured(make_map):
    store = make_map([WIKI])
    engine = RoutingEngine(
        store,
        _FixedEmbedder(),
        abstention_threshold=1.5,
        ambiguity_margin=0.05,
        lexical_abstention_threshold=0.0,
    )
    result = await engine.rank("escalation procedure", list(store.sources.values()), k=1)
    assert result.abstention


async def test_need_without_a_meaningful_word_in_common_is_below_the_floor(make_map):
    store = make_map([WIKI, CRM, ERP])
    engine = engine_for(store)
    result = await engine.rank(
        "what is the weather like in Lisbon tomorrow", list(store.sources.values()), k=3
    )
    assert result.abstention
    assert result.abstention_code == "no_match"


async def test_embedding_alone_ranks_by_default(make_map):
    """With an endpoint the word matcher does not touch the scores: they are
    the embedding scores, never above 1.0."""
    store = make_map([WIKI, CRM, ERP])
    engine = RoutingEngine(store, _FixedEmbedder(), abstention_threshold=0.5, ambiguity_margin=0.05)
    result = await engine.rank("unpaid invoices", list(store.sources.values()), k=3)
    assert result.mode == "embedding"
    assert [e.score for e in result.ranked] == [pytest.approx(1.0)] * 3


async def test_mode_tells_how_the_request_was_ranked(make_map):
    store = make_map([WIKI, CRM, ERP])
    sources = list(store.sources.values())
    assert (await engine_for(store).rank("unpaid invoices", sources, k=1)).mode == "lexical"
    failing = RoutingEngine(
        store, _FailingEmbedder(), abstention_threshold=0.2, ambiguity_margin=0.05
    )
    result = await failing.rank("unpaid invoices", sources, k=1)
    assert result.mode == "lexical" and result.degraded


async def test_rarity_does_not_depend_on_what_the_caller_may_see(make_map):
    shared = [source_dict(f"s{i}.main", coverage="shared records") for i in range(4)]
    store = make_map(shared)
    # A lone visible source must not turn a word every source has into a match.
    result = await engine_for(store).rank("shared", [store.sources["s0.main"]], k=1)
    assert result.abstention


async def test_near_miss_words_do_not_demote_in_word_mode(make_map):
    source = source_dict(
        "cal.main",
        system="Calendar",
        coverage="Terminal schedules",
        not_covered=[{"what": "Termin"}],
    )
    store = make_map([source, ERP])
    result = await engine_for(store).rank("Terminal schedules", list(store.sources.values()), k=2)
    entry = next(e for e in result.ranked if e.source.id == "cal.main")
    assert not any("not covered" in why for why in entry.why)


# --- parity with the 0.4.0 engine when an embedder ranks -------------------------------


class _HashEmbedder:
    """Deterministic stand-in embedder: bag of hashed words in 16 dimensions."""

    async def embed(self, texts):
        import hashlib
        import math

        out = []
        for text in texts:
            vector = [0.0] * 16
            for word in text.lower().split():
                digest = hashlib.sha256(word.encode()).digest()
                for i in range(16):
                    vector[i] += digest[i] / 255 - 0.5
            norm = math.sqrt(sum(v * v for v in vector)) or 1.0
            out.append([v / norm for v in vector])
        return out


def _reference_rank(sources, need, vectors, need_vector, *, floor, margin):
    """The ranking of the 0.4.0 engine, reproduced for sources without a
    source-of-truth declaration: plain-token overlap (words longer than two
    letters, exact), demotion, boost, counter-examples, grades, ambiguity."""
    import re

    def tokens(text):
        return {t for t in re.findall(r"[\wäöüß]+", text.lower(), re.I | re.U) if len(t) > 2}

    def overlap(need_tokens, phrase):
        tokens_ = tokens(phrase)
        return bool(tokens_) and len(need_tokens & tokens_) / len(tokens_) >= 0.5

    scores = {
        s.id: sum(x * y for x, y in zip(need_vector, vectors[s.id], strict=True)) for s in sources
    }
    raw = dict(scores)
    why = {s.id: [] for s in sources}
    need_tokens = tokens(need)
    by_id = {s.id: s for s in sources}
    for s in sources:
        for item in s.not_covered:
            if not overlap(need_tokens, item.what):
                continue
            scores[s.id] = scores[s.id] * 0.5 if scores[s.id] >= 0 else scores[s.id] / 0.5
            why[s.id].append(f"declares not covered: {item.what!r}")
            if item.instead and item.instead in by_id and raw[item.instead] >= floor:
                scores[item.instead] += 0.1
                why[item.instead].append(f"{s.id} redirects {item.what!r} here")
    for s in sources:
        for example in s.counter_examples:
            if overlap(need_tokens, example):
                scores[s.id] = scores[s.id] * 0.5 if scores[s.id] >= 0 else scores[s.id] / 0.5
                why[s.id].append(f"matches counter-example: {example!r}")
                break
    order = sorted(sources, key=lambda s: scores[s.id], reverse=True)
    top = scores[order[0].id]
    grades = {}
    for position, s in enumerate(order):
        relative = scores[s.id] / top if top > 0 else 0.0
        if position == 0:
            gap = top - (scores[order[1].id] if len(order) > 1 else 0.0)
            grades[s.id] = "exact" if gap >= 0.15 else "strong"
        elif relative >= 0.8:
            grades[s.id] = "strong"
        elif relative >= 0.6:
            grades[s.id] = "partial"
        else:
            grades[s.id] = "fallback"
    ambiguous = (
        [s.id for s in order[:2]] if len(order) > 1 and top - scores[order[1].id] < margin else []
    )
    return order, scores, grades, why, ambiguous


async def test_embedding_mode_matches_the_040_engine(make_map):
    """With an embedder the engine ranks, grades and demotes exactly as 0.4.0
    did, including a not_covered note that only an exact token overlap fires
    ("invoice" does not fire on "invoices")."""
    sources = [
        source_dict(
            "docs.main",
            system="Docs",
            coverage="Handbook pages, invoice processing rules",
            not_covered=[
                {"what": "invoice", "instead": "erp.main"},
                {"what": "customer contacts", "instead": "crm.main"},
            ],
            counter_examples=["escalation procedure for incidents"],
        ),
        source_dict("erp.main", system="ERP", coverage="Invoices, prices, revenue reports"),
        source_dict("crm.main", system="CRM", coverage="Customer contacts, tickets, deals"),
        source_dict(
            "wiki.main",
            system="Wiki",
            coverage="Processes and handbooks",
            not_covered=[{"what": "Rechnungen"}],
        ),
    ]
    store = make_map(sources)
    embedder = _HashEmbedder()
    loaded = list(store.sources.values())
    vectors = dict(
        zip(
            [s.id for s in loaded],
            await embedder.embed([s.routing_text() for s in loaded]),
            strict=True,
        )
    )
    needs = [
        "invoices for customer contacts",
        "invoice rules in the handbook",
        "escalation procedure for incidents",
        "customer contact lists",
        "Rechnung und Rechnungen im Handbuch",
        "processes",
        "the unpaid invoices of our customers",
    ]
    for margin in (0.05, 0.5):
        engine = RoutingEngine(store, embedder, abstention_threshold=-2.0, ambiguity_margin=margin)
        for need in needs:
            need_vector = (await embedder.embed([need]))[0]
            order, scores, grades, why, ambiguous = _reference_rank(
                loaded, need, vectors, need_vector, floor=-2.0, margin=margin
            )
            result = await engine.rank(need, loaded, k=len(loaded))
            assert [e.source.id for e in result.ranked] == [s.id for s in order], need
            for entry in result.ranked:
                sid = entry.source.id
                assert entry.score == pytest.approx(scores[sid]), (need, sid)
                assert entry.match == grades[sid], (need, sid)
                assert [w for w in entry.why if not w.startswith("relevance")] == why[sid]
            assert result.ambiguous == ambiguous, need
            assert result.mode == "embedding" and not result.degraded


async def test_mode_is_reported_without_visible_sources(make_map):
    store = make_map([WIKI])
    assert (await engine_for(store).rank("anything", [], k=1)).mode == "lexical"
    with_embedder = RoutingEngine(
        store, _FixedEmbedder(), abstention_threshold=0.2, ambiguity_margin=0.05
    )
    assert (await with_embedder.rank("anything", [], k=1)).mode == "embedding"


async def test_agents_are_counted_among_agents_and_use_the_word_cache(make_map):
    agent = source_dict(
        "agent.offers",
        kind="agent",
        system="Offer assistant",
        coverage="Prepares customer offers",
        delegate_when="the user wants an offer drafted",
        uses=["CRM"],
        access=[{"via": "a2a", "target": "https://agents.example.test/a.json"}],
    )
    other = source_dict(
        "agent.reports",
        kind="agent",
        system="Report assistant",
        coverage="Builds revenue reports",
        delegate_when="the user wants a report",
        uses=["ERP"],
        access=[{"via": "a2a", "target": "https://agents.example.test/b.json"}],
    )
    store = make_map([WIKI, agent, other])
    engine = engine_for(store)
    agents = [s for s in store.sources.values() if s.kind == "agent"]
    first = await engine.rank("draft an offer", agents, k=2)
    assert first.ranked[0].source.id == "agent.offers"
    matcher = engine._words._matcher
    assert "agents" in matcher._corpora
    built = matcher._corpora["agents"][1]
    await engine.rank("revenue report", agents, k=2)
    assert matcher._corpora["agents"][1] is built  # one corpus, reused



# ------------------------------------------------------------- KM_RANKING
def _ranking_service(make_map, **kw):
    from dataclasses import replace as _replace

    from config import Settings
    from mcp_app.server import create_service
    from tests.test_service import WIKI

    settings = _replace(
        Settings(oidc_issuer_url="https://kc.test/realms/test", oidc_audience="mcp-knowledge-map"),
        **kw,
    )
    return create_service(settings, make_map([WIKI]))


async def test_ranking_lexical_makes_no_embedding_call_even_with_an_endpoint(make_map, monkeypatch):
    import httpx

    from service import Viewer

    def refuse(*args, **kwargs):
        raise AssertionError("an embedding call was made")

    monkeypatch.setattr(httpx.AsyncClient, "post", refuse)
    service = _ranking_service(
        make_map, ranking="lexical", embedding_api_url="http://embed.test/v1"
    )
    assert service.engine.mode == "lexical"
    viewer = Viewer(roles=frozenset({"staff"}))
    routed = await service.route(viewer, "what is the escalation procedure")
    assert routed["mode"] == "lexical" and "degraded" not in routed
    agents = await service.find_agent(viewer, "escalate a ticket")
    assert agents["agents"] == []
    probed = await service.probe({"id": "x.y", "system": "X"}, ["escalation procedure"])
    assert probed["mode"] == "lexical"


def test_ranking_auto_follows_the_endpoint_and_embedding_requires_one(make_map):
    from config import ConfigError

    assert _ranking_service(make_map).engine.mode == "lexical"
    assert (
        _ranking_service(make_map, embedding_api_url="http://embed.test/v1").engine.mode
        == "embedding"
    )
    assert (
        _ranking_service(
            make_map, ranking="embedding", embedding_api_url="http://embed.test/v1"
        ).engine.mode
        == "embedding"
    )
    with pytest.raises(ConfigError):
        _ranking_service(make_map, ranking="embedding")
