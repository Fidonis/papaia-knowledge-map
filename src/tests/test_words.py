"""The word matcher: normalisation, stemming, compounds, rarity, field weights."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from mapstore.loader import parse_source
from routing.words import SourceTerms, WordMatcher, _Corpus, fold, has_close_match, quality, terms
from tests.conftest import source_dict


def _term(word: str):
    (term,) = terms(word)
    return term


def _make(word: str):
    """A term without the stop word filter."""
    from routing.words import _term as make

    bare = word.lower().translate(str.maketrans("äöü", "aou"))
    return make(fold(word), bare=fold(bare) if bare != word.lower() else "")


def _src(source_id: str, **fields):
    return parse_source(source_dict(source_id, **fields))


@pytest.mark.parametrize(
    ("a", "b", "at_least"),
    [
        ("Rechnungen", "Rechnung", 0.9),
        ("Gehälter", "Gehalt", 0.7),
        ("gebucht", "buchen", 1.0),
        ("Verträge", "Vertrag", 0.7),
        ("Häuser", "Haus", 0.7),
        ("invoices", "invoice", 1.0),
        ("vacations", "vacation", 0.9),
        ("Kunden", "Kunde", 1.0),
        ("Waren", "Ware", 1.0),
    ],
)
def test_inflected_forms_meet(a, b, at_least):
    assert quality(_term(a), _term(b)) >= at_least


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Rechnung", "Rechner"),
        ("Lager", "Lage"),
        ("Messe", "Messer"),
        ("Messe", "Messung"),
        ("Messer", "Messung"),
    ],
)
def test_different_words_do_not_match_at_all(a, b):
    ta, tb = _make(a), _make(b)
    assert ta.stem != tb.stem
    assert quality(ta, tb) == 0.0


def test_ware_and_waere_are_not_the_same_word():
    # The umlaut rule makes them a weak match at most, never a merge.
    assert _make("Ware").stem != _make("wäre").stem
    assert quality(_make("Ware"), _make("wäre")) < 0.9


def test_umlaut_collapsing_needs_a_real_umlaut():
    assert quality(_make("Poet"), _make("Pot")) == 0.0
    assert quality(_make("Koeln"), _make("Koln")) == 0.0
    (koeln,), (koln,) = terms("Köln"), terms("Koln")
    assert quality(koeln, koln) == 0.0


@pytest.mark.parametrize(
    ("a", "b"),
    [("Forderung", "Förderung"), ("Zahlung", "Zählung"), ("Bar", "Bär"), ("Baer", "Bar")],
)
def test_umlaut_pairs_of_different_words_do_not_match(a, b):
    assert quality(_term(a), _term(b)) == 0.0


def test_an_umlaut_matches_only_as_inflection_and_below_close_match():
    from routing.words import CLOSE_MATCH

    for plural, singular in (("Verträge", "Vertrag"), ("Häuser", "Haus"), ("Gehälter", "Gehalt")):
        value = quality(_term(plural), _term(singular))
        assert 0.0 < value < CLOSE_MATCH
        assert quality(_term(singular), _term(plural)) == value
    # A verb stem change is as far as the rule can see: still below close match.
    assert quality(_term("drücken"), _term("drucken")) < CLOSE_MATCH


@pytest.mark.parametrize(
    ("text", "part"),
    [
        ("Q4-Umsatz", "umsatz"),
        ("B2B-Kunden", "kund"),
        ("Office-365-Lizenzen", "lizenz"),
        ("A-2026-0412/Anlage", "anlag"),
    ],
)
def test_codes_keep_their_content_words(text, part):
    stems = [t.stem for t in terms(text)]
    assert text.lower() in stems
    assert part in stems


def test_a_shared_beginning_needs_an_ending_or_a_compound_part():
    assert quality(_term("Termin"), _term("Terminal")) == 0.0
    assert quality(_term("Bericht"), _term("Berichtigung")) == 0.0
    assert quality(_term("Arbeit"), _term("Arbeiter")) == pytest.approx(0.8)


def test_posten_and_post_share_a_stem_but_are_graded_below_one():
    assert quality(_make("Posten"), _make("Post")) < 1.0


def test_waren_is_a_term_and_waere_is_not():
    assert [t.stem for t in terms("Waren")] == ["war"]
    assert terms("wäre") == []


def test_two_letter_abbreviations_in_capitals_are_kept():
    assert [t.stem for t in terms("HR und IT sowie KI")] == ["hr", "it", "ki"]
    # The same letters in lower case are ordinary words.
    assert terms("es it im") == []


def test_more_fillers_are_stop_words():
    assert terms("sich ihre nochmal bisschen") == []


@pytest.mark.parametrize(
    ("a", "b"), [("Muell", "Müll"), ("Groesse", "Größe"), ("Strasse", "Straße")]
)
def test_umlaut_spellings_meet(a, b):
    assert quality(_term(a), _term(b)) == 1.0


def test_identifiers_are_one_term_and_do_not_match_their_parts():
    found = terms("Rechnung A-2026-0412 bitte")
    assert sorted(t.stem for t in found) == ["a-2026-0412", "rechnung"]
    for code in ("INV_2026_12", "2026/0412", "A-2026-0412"):
        assert code.lower() in [t.stem for t in terms(f"Beleg {code}.")]
        assert len([t for t in terms(code) if not t.fuzzy]) == 1
    # Without a digit a hyphen only joins ordinary words.
    assert len(terms("Self-Service")) == 2
    assert quality(_term("A-2026-0412"), _term("2026")) == 0.0
    assert quality(_term("A-2026-0412"), _term("a-2026-0412")) == 1.0
    sources = [
        _src("x.main", coverage="invoice 2026"),
        _src("y.main", coverage="invoice A-2026-0412"),
    ]
    scores = WordMatcher().scores("A-2026-0412", sources)
    assert scores["y.main"] > 0.0 == scores["x.main"]


@pytest.mark.parametrize(
    ("compound", "part"),
    [
        ("Urlaubstage", "Urlaub"),
        ("Urlaubsantrag", "Urlaub"),
        ("Kundendaten", "Kunde"),
        ("Reisekosten", "Reise"),
        ("Dienstreise", "Reise"),
    ],
)
def test_compounds_match_their_parts_at_a_lower_quality(compound, part):
    assert 0.0 < quality(_term(compound), _term(part)) < 1.0


def test_short_fragments_do_not_make_compounds():
    # "tag" inside "montag" must not count as a match.
    assert quality(_term("Montag"), _term("Tag")) == 0.0
    assert quality(_term("Rechnung"), _term("Kalender")) == 0.0


def test_numbers_and_codes_match_exactly_only():
    assert quality(_term("4711"), _term("4711")) == 1.0
    assert quality(_term("4711"), _term("4712")) == 0.0
    assert quality(_term("6205"), _term("62051")) == 0.0


def test_fold_lowers_case_and_folds_umlauts():
    assert fold("Übergabe Straße Café") == "uebergabe strasse cafe"
    assert quality(_term("ÜBERGABE"), _term("uebergabe")) == 1.0


def test_stop_words_are_dropped_in_both_languages():
    stems = [t.stem for t in terms("Wie kann ich the invoices bitte für die Kunden sehen")]
    assert stems == ["invoic", "kund", "seh"]


def test_terms_are_distinct():
    assert len(terms("Rechnung Rechnungen rechnung")) == 1


def test_a_rare_word_decides_and_a_ubiquitous_word_says_nothing():
    common = "shared"
    a = _src("a.main", system="Alpha", coverage=f"{common} liability clauses")
    b = _src("b.main", system="Beta", coverage=f"{common} holidays")
    c = _src("c.main", system="Gamma", coverage=f"{common} parking")
    scores = WordMatcher().scores("shared liability", [a, b, c])
    assert scores["a.main"] > scores["b.main"]
    assert scores["b.main"] == scores["c.main"]
    only_common = WordMatcher().scores("shared", [a, b, c])
    assert max(only_common.values()) < 0.15
    assert max(only_common.values()) < scores["a.main"] / 2


def test_field_weights_a_synonym_beats_a_word_in_the_coverage():
    by_synonym = _src(
        "syn.main",
        coverage="Records",
        topics=[{"id": "t", "label": "leave", "synonyms": ["vacation"]}],
    )
    by_prose = _src("prose.main", coverage="Records about vacation and similar things")
    by_example = _src("ex.main", coverage="Records", example_queries=["any vacation left"])
    s = WordMatcher().scores("vacation", [by_synonym, by_prose, by_example])
    assert s["syn.main"] > s["ex.main"] > s["prose.main"] > 0


def test_scores_stay_in_the_unit_interval():
    sources = [
        _src(
            "x.main", system="Invoices", coverage="invoices invoices", example_queries=["invoices"]
        ),
        _src("y.main", system="Other", coverage="nothing relevant"),
    ]
    for need in ("invoices", "invoices and invoices again", "", "zzz", "invoice invoices Invoice"):
        for value in WordMatcher().scores(need, sources).values():
            assert 0.0 <= value <= 1.0


def test_perfect_single_source_need_scores_one():
    only = _src("only.main", system="Wiki", topics=[{"id": "t", "label": "handbook"}])
    assert WordMatcher().scores("handbook", [only])["only.main"] == pytest.approx(1.0)


def test_unknown_vocabulary_scores_zero():
    sources = [_src("x.main", coverage="invoices"), _src("y.main", coverage="holidays")]
    assert set(WordMatcher().scores("qqq zzz xxyzzy", sources).values()) == {0.0}
    assert set(WordMatcher().scores("the and of", sources).values()) == {0.0}


def test_scores_are_deterministic_and_cache_independent():
    sources = [_src("x.main", coverage="invoices"), _src("y.main", coverage="holidays")]
    warm = WordMatcher()
    first = warm.scores("unpaid invoices", sources)
    assert warm.scores("unpaid invoices", sources) == first
    assert WordMatcher().scores("unpaid invoices", sources) == first


def test_ephemeral_sources_are_not_cached():
    matcher = WordMatcher()
    draft = _src("draft.main", coverage="invoices")
    matcher.scores("invoices", [draft], frozenset({"draft.main"}))
    assert not matcher._index


def test_source_words_and_frequencies_are_computed_once_per_map_revision(monkeypatch):
    import routing.words as words

    built = []
    original = words.SourceTerms.__init__

    def counting(self, source):
        built.append(source.id)
        original(self, source)

    monkeypatch.setattr(words.SourceTerms, "__init__", counting)
    sources = [
        _src(f"s{i}.main", coverage="Rechnungen, Verträge und Urlaubstage", system=f"System {i}")
        for i in range(30)
    ]
    matcher = WordMatcher()
    visible = sources[:5]
    first = matcher.scores("offene Rechnungen", visible, population=sources)
    for _ in range(10):
        assert matcher.scores("offene Rechnungen", visible, population=sources) == first
    assert sorted(built) == sorted(s.id for s in sources)  # each source once, not per call
    assert len(matcher._corpora["sources"][1]._df) >= 1


def test_a_draft_scores_like_the_saved_entry_it_replaces():
    saved = _src("wiki.main", coverage="Rechnungen und Mahnungen", system="Wiki")
    others = [_src(f"o{i}.main", coverage="Urlaub und Gehalt", system=f"O{i}") for i in range(3)]
    population = [saved, *others]
    matcher = WordMatcher()
    live = matcher.scores("offene Rechnungen", [saved, *others], population=population)
    # The draft has the same content under a new id and replaces the saved entry.
    draft = _src("wiki.draft", coverage="Rechnungen und Mahnungen", system="Wiki")
    preview = matcher.scores(
        "offene Rechnungen",
        [draft, *others],
        ephemeral=frozenset({"wiki.draft"}),
        population=population,
        exclude=frozenset({"wiki.main", "wiki.draft"}),
    )
    assert preview["wiki.draft"] == pytest.approx(live["wiki.main"])
    assert preview["o0.main"] == pytest.approx(live["o0.main"])


def test_rarity_is_counted_over_the_whole_map_not_the_visible_part():
    a = _src("a.main", system="Alpha", coverage="shared liability")
    b = _src("b.main", system="Beta", coverage="shared holidays")
    c = _src("c.main", system="Gamma", coverage="shared parking")
    matcher = WordMatcher()
    everything = matcher.scores("shared", [a, b, c])
    # A caller who sees only one source gets the same score for it, and a
    # common word does not look distinctive because only one source is left.
    alone = matcher.scores("shared", [a], population=[a, b, c])
    assert alone["a.main"] == pytest.approx(everything["a.main"])
    assert alone["a.main"] < 0.15
    assert matcher.scores("shared", [a])["a.main"] > 0.5  # without the map: one source


def test_unknown_words_do_not_drag_a_good_match_below_the_floor():
    invoices = _src(
        "erp.invoices",
        system="Rechnungswesen",
        coverage="Offene und bezahlte Rechnungen, Mahnungen, Zahlungen",
        topics=[{"id": "f", "label": "Rechnungen", "synonyms": ["offene Posten"]}],
    )
    others = [
        _src("hr.main", system="Personal", coverage="Urlaub und Gehalt"),
        _src("crm.main", system="CRM", coverage="Kunden und Angebote"),
        _src("proj.main", system="Projekte", coverage="Planung und Meilensteine"),
    ]
    need = "offene Rechnungen von Müller GmbH zum Projekt Kesselhaus Dezember"
    scores = WordMatcher().scores(need, [invoices, *others])
    assert max(scores, key=scores.get) == "erp.invoices"
    assert scores["erp.invoices"] >= 0.2


def test_unknown_words_alone_still_score_zero():
    sources = [_src("x.main", coverage="invoices"), _src("y.main", coverage="holidays")]
    assert set(WordMatcher().scores("Müller Kesselhaus Dezember", sources).values()) == {0.0}


@pytest.mark.parametrize(
    ("need", "phrase"),
    [("Terminal", "Termin"), ("Berichtigung", "Bericht"), ("Rechner", "Rechnung")],
)
def test_near_matches_do_not_count_as_the_same_word(need, phrase):
    assert not has_close_match(terms(need), terms(phrase)[0])


def test_the_same_word_in_another_form_counts_as_close():
    assert has_close_match(terms("Rechnungen"), terms("Rechnung")[0])


# Every pair of the review rounds, with the class the matcher must put it in.
_SAME = [
    ("invoices", "invoice"),
    ("Kunden", "Kunde"),
    ("gebucht", "buchen"),
    ("Waren", "Ware"),
    ("Muell", "Müll"),
    ("Groesse", "Größe"),
    ("Unternehmens", "Unternehmen"),
    ("Wissens", "Wissen"),
    ("Verfahrens", "Verfahren"),
]
_INFLECTION = [  # the same word in another form: below 1, above any compound
    ("Rechnungen", "Rechnung"),
    ("Preise", "Preis"),
    ("Kurse", "Kurs"),
    ("Nachweise", "Nachweis"),
    ("Hinweise", "Hinweis"),
    ("Systeme", "System"),
    ("Probleme", "Problem"),
    ("Zinsen", "Zins"),
    ("vacations", "vacation"),
    ("shipping", "ship"),
    ("shipped", "ship"),
    ("Verträge", "Vertrag"),
    ("Häuser", "Haus"),
    ("Gehälter", "Gehalt"),
    ("Mängel", "Mangel"),
    ("Arbeiter", "Arbeit"),
    ("Posten", "Post"),
    ("Kinder", "Kind"),
    ("Felder", "Feld"),
    ("Bilder", "Bild"),
    ("liefern", "geliefert"),
]
_COMPOUND = [
    ("Urlaubstage", "Urlaub"),
    ("Kundendaten", "Kunde"),
    ("Reisekosten", "Reise"),
    ("Dienstreise", "Reise"),
    ("Terminplanung", "Termin"),
    ("Kursliste", "Kurs"),
    ("Bericht", "Berichterstatter"),
]
_NONE = [
    ("Rechnung", "Rechner"),
    ("Lager", "Lage"),
    ("Messe", "Messer"),
    ("Messe", "Messung"),
    ("Messer", "Messung"),
    ("Messer", "Messe"),
    ("Mode", "Modem"),
    ("Forderung", "Förderung"),
    ("Zahlung", "Zählung"),
    ("Bar", "Bär"),
    ("Poet", "Pot"),
    ("Termin", "Terminal"),
    ("Bericht", "Berichtigung"),
    ("Termin", "Terminierung"),
    ("Fehler", "Fehlerhaftigkeit"),
    ("Termin", "Terminierer"),
    ("Montag", "Tag"),
]
# Different words that differ in a short ending: weak inflection at most, never
# the same word.
_NOT_THE_SAME = [
    ("Mark", "Marke"),
    ("Kur", "Kurs"),
    ("Ware", "wäre"),
    ("Post", "Posten"),
    ("Kind", "Kinder"),
    # Documented residual: the agent-noun rule (Arbeit / Arbeiter) also lets Rechner meet
    # rechnen at the weak inflection level. It stays below CLOSE_MATCH.
    ("Rechner", "rechnen"),
]


@pytest.mark.parametrize(("a", "b"), _SAME)
def test_pair_is_the_same_word(a, b):
    assert quality(_make(a), _make(b)) == 1.0


@pytest.mark.parametrize(("a", "b"), _INFLECTION)
def test_pair_is_an_inflection(a, b):
    value = quality(_make(a), _make(b))
    assert 0.7 <= value < 1.0, value
    assert quality(_make(b), _make(a)) == value


@pytest.mark.parametrize(("a", "b"), _COMPOUND)
def test_pair_is_a_compound(a, b):
    assert 0.5 <= quality(_make(a), _make(b)) < 0.7


@pytest.mark.parametrize(("a", "b"), _NONE)
def test_pair_does_not_match(a, b):
    assert quality(_make(a), _make(b)) == 0.0


@pytest.mark.parametrize(("a", "b"), _NOT_THE_SAME)
def test_pair_never_counts_as_the_same_word(a, b):
    from routing.words import CLOSE_MATCH

    assert quality(_make(a), _make(b)) < CLOSE_MATCH
    assert not has_close_match([_make(a)], _make(b))


_MAP_DIR = Path(__file__).resolve().parents[2] / "eval" / "turn" / "map"
_NEEDS = [
    "Wie viele Urlaubstage habe ich noch?",
    "offene Rechnungen von Müller GmbH zum Projekt Kesselhaus Dezember",
    "Reisekosten und Dienstreise abrechnen",
    "Passwort für das VPN auf dem neuen Laptop",
    "Wartung am Server, Ticket anlegen und Termin eintragen",
    "Was haben wir gebucht?",
]


@pytest.mark.skipif(not _MAP_DIR.is_dir(), reason="the turn-routing scenario is not present")
def test_a_draft_scores_exactly_like_the_saved_entry_on_a_real_map():
    from dataclasses import replace

    from mapstore.loader import MapStore
    from mapstore.models import KIND_REFERENCE, KIND_SOURCE

    sources = [
        s for s in MapStore(_MAP_DIR).sources.values() if s.kind in (KIND_SOURCE, KIND_REFERENCE)
    ]
    assert len(sources) > 10
    matcher = WordMatcher()
    for need in _NEEDS:
        live = matcher.scores(need, sources, population=sources)
        for saved in sources:
            draft = replace(saved, content_hash="draft:" + saved.id)
            others = [s for s in sources if s.id != saved.id]
            preview = matcher.scores(
                need,
                [draft, *others],
                ephemeral=frozenset({saved.id}),
                population=sources,
                exclude=frozenset({saved.id}),
            )
            assert preview[saved.id] == live[saved.id], (need, saved.id)
            assert preview == live, (need, saved.id)


def test_the_word_cache_follows_the_current_map_revision():
    matcher = WordMatcher()
    first = [_src(f"s{i}.main", coverage=f"Rechnungen {i}") for i in range(5)]
    matcher.scores("Rechnungen", first, population=first)
    assert len(matcher._index) == 5
    second = [_src(f"s{i}.main", coverage=f"Verträge {i}") for i in range(3)]
    matcher.scores("Verträge", second, population=second)
    # The sources of the earlier revision are gone from the cache.
    assert len(matcher._index) == 3


def test_decomposed_umlauts_read_like_composed_ones():
    composed = "Verträge und Gehälter"
    decomposed = unicodedata.normalize("NFD", composed)
    assert decomposed != composed
    assert terms(decomposed) == terms(composed)


@pytest.mark.parametrize(
    ("plural", "singular"),
    [
        ("Steuersätze", "Steuersatz"),
        ("Steuernachlässe", "Steuernachlass"),
        ("Bauernhöfe", "Bauernhof"),
        ("Feuerschläuche", "Feuerschlauch"),
    ],
)
def test_an_umlaut_plural_meets_its_singular_next_to_a_written_ue(plural, singular):
    # "eu" followed by a vowel-like spelling ("Steuer", "Bauern", "Feuer") is not an umlaut.
    assert quality(_term(plural), _term(singular)) >= 0.7
    assert quality(_term(singular), _term(plural)) >= 0.7


def test_a_word_counts_towards_the_rarity_exactly_where_it_matches():
    words_in_sources = [
        "Messe", "Messer", "Messung", "Mark", "Marke", "Post", "Posten", "Kind", "Kinder",
        "Vertrag", "Verträge", "Haus", "Häuser", "liefern", "geliefert", "Urlaubsantrag",
        "Urlaub", "Rechner", "Rechnung", "Kurs", "Kur",
    ]  # fmt: skip
    sources = [_src(f"s{i}.main", coverage=word) for i, word in enumerate(words_in_sources)]
    index = {id(s): SourceTerms(s) for s in sources}
    corpus = _Corpus(sources, index)
    for word in words_in_sources:
        term = _term(word)
        matching = sum(1 for s in sources if index[id(s)].match(term) > 0.0)
        assert corpus.df(term) == matching, word
