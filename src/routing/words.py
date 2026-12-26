"""A word matcher for installations without an embedding model.

It scores a need against each source on the structured fields of the map
(system name, topic labels and synonyms, example queries, coverage), not on one
concatenated text: a hit on a synonym an author wrote on purpose says more than
a word somewhere in a long coverage paragraph, and a concatenation cannot
express that.

The score of a source is the share of the need's informational weight that the
source accounts for:

    score = sum(rarity(w) * best_match(w, source) for w in need) / ceiling

`rarity` is ln((sources + 1) / sources containing the word). The sources are
all sources of the map, not the ones the caller may see: a score must not
change with the caller's roles, and a single visible source must not look
distinctive for a word that is common in the map. A word only one source
contains is worth `top`; a word every source has is worth next to nothing. The
ceiling is `top` per word of the need, so a need of words that single out the
source scores 1 and a need of words that every source has scores near 0.

A word that no source contains (a name, a number, a month) is worth nothing to
any source, but it only costs a small share of `top` in the ceiling, so that
"open invoices from Mueller GmbH for project Kesselhaus" still reaches the
invoices source. The result is always in 0..1.

Deterministic, dependency-free and cheap: no language model, no stemmer
package. Stemming is a short suffix list for German and English plus rules for
compounds; it is deliberately coarse, because both sides of a comparison pass
through the same normalisation, so only consistency matters, not linguistics.
Where the coarse rules would merge different words (Rechnung and Rechner,
Messe and Messung), derivational endings are kept, and where a merge is likely
but not certain (Posten and Post) the match is graded below 1.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from mapstore.models import KIND_AGENT, Source

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
# Codes that join letters or digits with - _ / or . and contain a digit
# ("A-2026-0412", "INV_2026_12", "2026/0412") are one term: split into parts,
# their numbers would match every other 2026 in the map.
_ID_RE = re.compile(r"(?<![\w/.-])(?=[\w/.-]*\d)[^\W_]+(?:[-_/.][^\W_]+)+(?!\w)", re.UNICODE)
# Umlauts fold to their two-letter spelling, so that "Muell" meets "Müll" and
# "Groesse" meets "Größe", and "wäre" stays apart from "Ware".
_FOLD = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
# The same word without its umlaut dots, to find the singular of an umlaut plural.
_BARE = str.maketrans({"ä": "a", "ö": "o", "ü": "u"})

# Weight of the field a word was found in. A synonym or label is vocabulary the
# author chose for matching; example queries are phrased like needs; coverage
# and descriptions are prose in which words occur incidentally.
FIELD_WEIGHTS = {
    "system": 1.0,
    "topic": 1.0,
    "example": 0.85,
    "tools": 0.6,
    "coverage": 0.6,
    "description": 0.45,
}

# Quality of a match, multiplied with the field weight.
# Same stem, one side carries an inflection the other lacks (Rechnung, Rechnungen).
_STEM_MIXED = 0.9
# The same for the short endings -e/-es/-s/-en on a stem of fewer than five letters: they
# turn Mark into Marke, Kur into Kurs and Post into Posten, different words, so they stay
# below CLOSE_MATCH.
_STEM_MIXED_SHORT = 0.8
_UMLAUT = 0.7  # plural with an umlaut against its singular (Verträge, Vertrag; Häuser, Haus)
_PREFIX_CLOSE = 0.8  # same word with an ending the stemmer does not cut (Arbeit, Arbeiter)
_COMPOUND = 0.6  # the stem opens a compound ("urlaub" in "urlaubsantrag")
_INFIX = 0.5  # the stem closes or sits inside a compound ("reis" in "dienstreis")
# Endings after a shared stem that make the same word (Arbeit / Arbeiter); any other
# short rest makes a different word (Termin / Terminal, Messe / Messer).
_ENDINGS = frozenset({"er", "ern", "ers", "n", "t", "te", "ten", "et", "st"})
# Negative knowledge only fires on words that are the same word, never on a
# shared beginning (Termin / Terminal, Bericht / Berichtigung).
CLOSE_MATCH = 0.85

# What a need word that no source contains costs, as a share of `top`.
_UNSEEN_WEIGHT = 0.25

# Two-letter words in capitals are abbreviations (HR, IT, KI) and kept, except
# the ones that are ordinary words in all-capital text. Written in lower case
# they are dropped: "it", "ab", "an", "da" are ordinary words, and one rule on
# capitals is safer than a list of abbreviations.
_AMBIGUOUS_CAPS = frozenset(
    "es er im in am an zu um ob so da du ja wo ab of to at by is be we he me my no up do".split()
)

# Longest first, so that "innen" wins over "en". A suffix is only removed when
# at least three letters remain. Inflection only: derivational endings (-ung,
# -heit, -keit, -er) stay, because stripping them merges different words
# (Rechnung / Rechner, Messe / Messung, Lager / Lage).
_SUFFIXES = tuple(
    sorted(("innen", "ings", "ing", "en", "es", "e", "s", "ed"), key=len, reverse=True)
)
# What follows a shared stem when the longer word is a derivation of it, not a
# compound: Bericht + igung, Termin + ierer, Rechn + ung.
_DERIVED_TAIL = re.compile(r"(?:ig|ier|er|lich|isch|ung|heit|keit|schaft|haft|bar|los|e|en|n|s)+")


def fold(text: str) -> str:
    """Lower-case, spell umlauts and ß as ae/oe/ue/ss, drop other accents."""
    folded = unicodedata.normalize("NFKD", text.lower().translate(_FOLD))
    return "".join(ch for ch in folded if not unicodedata.combining(ch))


_STOP_WORDS = frozenset(
    fold(w)
    for w in """
    der die das den dem des ein eine einen einem einer eines und oder aber wenn dass ob als
    wie was wer wo wann wem wen wessen warum wieso weshalb welche welcher welches welchen
    welchem wofür womit wozu woher wohin ich du er sie es wir ihr mich mir dich dir ihn ihm
    uns euch ihnen ihrem ihren ihrer ihres ihre mein meine meinen meinem meiner meines dein
    deine deinen unser unsere unseren unserem unserer sein seine seinen seinem seiner sich
    ist sind war bin bist seid sei wird werden wurde wurden worden hat haben hatte hatten
    habe hast kann kannst können konnte muss müssen musste soll sollen sollte will wollen
    wollte darf dürfen mag möchte möchten bitte mal noch schon auch nur nicht kein keine
    keinen keinem keiner von vom zu zum zur bei beim mit nach aus auf an am im in ins für
    über unter vor hinter zwischen durch gegen ohne um bis seit dort hier da dann denn doch
    ja nein so sehr mehr viel viele alle alles allen aller etwas nichts man gibt geben gebe
    gib zeig zeige zeigen sag sage sagen nenne finde finden suche suchen brauche brauchen
    wissen weiß wusste habt hilf helfen gerade eigentlich eben bereits jetzt heute morgen
    gestern diese dieser dieses diesen diesem jede jeder jedes jeden jedem dabei damit dazu
    darüber darauf daran davon dafür dagegen also sondern weil falls solche solchen nochmal
    echt irgendwo irgendwie irgendwas irgendein irgendeine irgendeinen irgendwann vielleicht
    ungefähr ganz einfach genau sinngemäß hab habs gleich kurz grad halt wieviel wieviele
    moment schnell bisschen paar wohl ziemlich immer nie nun jemand jemanden niemand selbst
    sowie bzw usw evtl ggf naja wäre wären hätte hätten
    the a an and or but if that this these those is are was were be been being am do does did
    done have has had having can could will would shall should may might must i you he she it
    we they me my your his her its our their what which who whom whose where when why how not
    no nor of to in on at by for with from about into over under after before between through
    as than then so just please also any some all each more most other such only own same too
    very there here up down out off again further once show give tell find get want need like
    us them mine yours
    """.split()
)


def stem(word: str) -> tuple[str, str]:
    """Cut one inflection suffix off an already folded word: (stem, suffix), the
    suffix empty when none was cut."""
    if not word.isalpha():
        return word, ""
    for suffix in _SUFFIXES:
        if len(word) - len(suffix) < 3 or not word.endswith(suffix):
            continue
        if suffix == "s" and word.endswith("ss"):
            continue
        base = word[: -len(suffix)]
        if suffix in ("ing", "ings", "ed") and len(base) > 3 and base[-1] == base[-2]:
            if base[-1] in "bdgmnprt":  # shipping -> ship, but passing -> pass
                base = base[:-1]
        return base, suffix
    return word, ""


@dataclass(frozen=True)
class Term:
    """One content word of a text.

    `forms` are the (stem, suffix) pairs the word can be equal under. A word
    ending in -s also keeps itself unstripped (Kurs: kur+s and kurs), because
    -s is as often part of the word as an ending, and a genitive -s on a word
    in -en is cut as well (Unternehmens: unternehm+en). A word in -er also reads
    as base plus plural -er (Kinder: kind+er), a verb in -ern/-eln as an
    infinitive (liefern: liefer), and a German participle ("gebucht") carries
    the verb it comes from ("buch"). `plain` holds the
    spellings a word written with a real umlaut has without it, when that is an
    inflection (Verträge: vertrag; Mängel: mangel; Häuser: haus). It is the only
    way an umlaut and a plain vowel meet; Förderung and Forderung, Zahlung and
    Zählung stay different words. `fuzzy` is False for numbers and codes, which
    match exactly only."""

    stem: str
    forms: frozenset[tuple[str, str]]
    plain: frozenset[str]
    fuzzy: bool
    word: str = ""
    stems: frozenset[str] = frozenset()


# A noun that makes its plural with an umlaut and no ending: Mangel / Mängel.
_UMLAUT_PLURAL_END = ("el", "er")
_NOT_PLURAL_END = re.compile(r".*(?:ung|heit|keit|lich|isch|schaft)$")


def _term(word: str, bare: str = "") -> Term:
    """`bare` is the folded spelling of a word written with real umlauts, without
    their dots; empty for every other word. It cannot be read off `word`, where
    an umlaut and a written "ue" ("Steuer") look the same."""
    root, suffix = stem(word)
    forms = {(root, suffix)}
    if suffix == "s":
        forms.add((word, ""))
        genitive, genitive_suffix = stem(word[:-1])
        if genitive_suffix:
            forms.add((genitive, genitive_suffix))
    if word.isalpha() and word.endswith("er") and len(word) - 2 >= 4:
        forms.add((word[:-2], "er"))
    if word.isalpha() and word.endswith(("ern", "eln")) and len(word) >= 6:
        forms.add((word[:-1], "inf"))
    if len(word) >= 7 and word.startswith("ge") and word.endswith("t") and word.isalpha():
        forms.add((stem(word[2:-1])[0], "en"))
    plain: set[str] = set()
    if bare and word.isalpha():
        base, cut = stem(bare)
        if cut:
            plain.add(base)
        if bare.endswith("er") and len(bare) - 2 >= 3:
            plain.add(bare[:-2])
        if len(bare) >= 5 and bare.endswith(_UMLAUT_PLURAL_END) and not _NOT_PLURAL_END.match(bare):
            plain.add(bare)
        plain.discard(root)
        plain.discard(word)
    return Term(
        root,
        frozenset(forms),
        frozenset(plain),
        word.isalpha(),
        word,
        frozenset(f[0] for f in forms),
    )


def _bare(token: str) -> str:
    """The folded spelling of `token` without umlaut dots, "" when it has none."""
    lower = token.lower()
    bare = lower.translate(_BARE)
    return fold(bare) if bare != lower else ""


def _words(text: str) -> list[tuple[str, str, str]]:
    """The folded words of `text` as (word, kind, bare spelling). A code with a digit
    ("A-2026-0412") is one word of kind "code", followed by its letter-only
    parts of three or more letters as ordinary words ("Q4-Umsatz" also yields
    "umsatz"). A two-letter abbreviation in capitals is of kind "abbr"."""
    out: list[tuple[str, str, str]] = []
    # A decomposed umlaut (a plain vowel and a combining mark) would split its word.
    text = unicodedata.normalize("NFC", text)
    for m in _ID_RE.finditer(text):
        out.append((fold(m.group()), "code", ""))
        for part in re.split(r"[-_/.]", m.group()):
            if len(part) >= 3 and part.isalpha():
                out.append((fold(part), "word", _bare(part)))
    for match in _TOKEN_RE.finditer(_ID_RE.sub(" ", text)):
        token = match.group()
        word = fold(token)
        if len(token) == 2 and token.isalpha() and token.isupper():
            if word not in _AMBIGUOUS_CAPS:
                out.append((word, "abbr", ""))
            continue
        out.append((word, "word", _bare(token)))
    return out


def terms(text: str) -> list[Term]:
    """The distinct content words of `text`."""
    seen: set[str] = set()
    out: list[Term] = []
    for word, kind, bare in _words(text):
        if kind == "code":
            term = Term(word, frozenset({(word, "")}), frozenset(), False, word, frozenset({word}))
        elif kind == "abbr":
            term = _term(word)
        else:
            if word in _STOP_WORDS:
                continue
            if len(word) < 3 and not (len(word) == 2 and any(c.isdigit() for c in word)):
                continue
            term = _term(word, bare)
        if term.stem in seen:
            continue
        seen.add(term.stem)
        out.append(term)
    return out


def _same_stem(stem_: str, a: str, b: str) -> float:
    """Quality of two readings of one stem that differ in their suffix."""
    if a == b:
        return 1.0
    if "er" in (a, b):
        # A plural -er (Kind / Kinder) belongs to the bare noun only; against
        # any other ending it is a different word (Messe / Messer, Rechnen / Rechner).
        return _STEM_MIXED_SHORT if "" in (a, b) else 0.0
    if "inf" in (a, b) and "" not in (a, b):
        return _STEM_MIXED  # infinitive against participle (liefern, geliefert)
    if a and b:
        return 1.0
    other = a or b
    if other in ("e", "es", "s", "en") and len(stem_) < 5:
        return _STEM_MIXED_SHORT
    return _STEM_MIXED


def _plain_of(plural: Term, singular: Term) -> bool:
    """Is `plural` an umlaut plural whose singular is `singular`?"""
    return any(p == singular.word or any(p == s for s, _ in singular.forms) for p in plural.plain)


def quality(a: Term, b: Term) -> float:
    """How well two words match, 0..1: 1 for the same word, less for a stem that
    is the same only when one side is inflected, for an umlaut plural against
    its singular, for a stem that continues with an inflection ending the
    stemmer does not cut, and for a compound that contains the other word."""
    best = 0.0
    for stem_a, sfx_a in a.forms:
        for stem_b, sfx_b in b.forms:
            if stem_a == stem_b:
                best = max(best, _same_stem(stem_a, sfx_a, sfx_b))
    if best:
        return best
    if not (a.fuzzy and b.fuzzy):
        return 0.0
    if _plain_of(a, b) or _plain_of(b, a):
        return _UMLAUT
    return max(
        (
            _stem_relation(x, y)
            for x in (a.stems or {a.stem})
            for y in (b.stems or {b.stem})
            if x != y
        ),
        default=0.0,
    )


def _stem_relation(x: str, y: str) -> float:
    """Prefix, compound and infix relations between two different stems."""
    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
    if len(short) < 4:
        return 0.0
    tail = long_[len(short) :]
    if long_.startswith(short):
        if tail in _ENDINGS and len(short) >= 5:
            return _PREFIX_CLOSE
        # A compound has a real word after the stem. A short rest that is no
        # ending is a different word (Messe / Messer, Termin / Terminal), and a
        # rest made of derivation endings is a derivation (Bericht / Berichtigung).
        if _DERIVED_TAIL.fullmatch(tail):
            return 0.0
        return _COMPOUND if len(tail) >= 4 else 0.0
    if len(tail) >= 4 and (long_.endswith(short) or (len(short) >= 5 and short in long_)):
        return _INFIX
    return 0.0


def _field_texts(source: Source) -> Iterable[tuple[str, Iterable[str]]]:
    yield "system", (source.system,)
    topic_words: list[str] = []
    for topic in source.topics:
        topic_words.append(topic.label)
        topic_words.extend(topic.synonyms)
    yield "topic", topic_words
    yield "example", source.example_queries
    yield "coverage", (source.coverage,)
    descriptions = [source.description_human]
    if source.kind == KIND_AGENT:
        descriptions.append(source.delegate_when)
    yield "description", descriptions
    if source.undeclared:
        # An undeclared server has nothing but its tool names to go on.
        yield "tools", (name.replace("_", " ") for name in source.key_tools)


def _related(t: str, v: str) -> bool:
    """Cheap pre-check: can `quality` find a fuzzy match between two stems?"""
    return len(t) >= 4 and len(v) >= 4 and (v.startswith(t) or t.startswith(v) or t in v or v in t)


def _related_terms(a: Term, b: Term) -> bool:
    return any(_related(x, y) for x in (a.stems or {a.stem}) for y in (b.stems or {b.stem}))


def _identity(source: Source) -> str:
    return source.content_hash or source.routing_text()


class SourceTerms:
    """The words of one source, by field, ready for matching.

    `match` and the corpus' document frequency (`_Corpus.df`) are built from
    the same four lookups (stem, umlaut plural, spelling, fuzzy relation), so a
    source counts towards a word's frequency exactly when it matches the word."""

    def __init__(self, source: Source) -> None:
        by_stem: dict[str, dict[str, float]] = {}
        plain: dict[str, float] = {}
        surface: dict[str, float] = {}
        distinct: dict[Term, float] = {}
        for name, texts in _field_texts(source):
            weight = FIELD_WEIGHTS[name]
            for text in texts:
                for term in terms(text):
                    for stem_, suffix in term.forms:
                        sfx = by_stem.setdefault(stem_, {})
                        if weight > sfx.get(suffix, 0.0):
                            sfx[suffix] = weight
                    for p in term.plain:
                        if weight > plain.get(p, 0.0):
                            plain[p] = weight
                    if weight > surface.get(term.word, 0.0):
                        surface[term.word] = weight
                    if weight > distinct.get(term, 0.0):
                        distinct[term] = weight
        self._by_stem = by_stem
        self._plain = plain
        self._surface = surface
        self.terms = distinct
        self.stems = frozenset(by_stem)
        self.plains = frozenset(plain)
        self.surfaces = frozenset(surface)

    def suffixes(self) -> Iterable[tuple[str, Iterable[str]]]:
        """Every stem of this source with the suffixes it was found with."""
        return self._by_stem.items()

    def match(self, term: Term) -> float:
        """Best weighted match of `term` among the words of this source."""
        top = 0.0
        for stem_, suffix in term.forms:
            for other, weight in self._by_stem.get(stem_, {}).items():
                top = max(top, weight * _same_stem(stem_, suffix, other))
        if top >= _STEM_MIXED or not term.fuzzy:
            return top
        # An umlaut plural in this source against the singular in the need, and
        # the other way round.
        top = max(top, self._plain.get(term.word, 0.0) * _UMLAUT)
        for stem_, _suffix in term.forms:
            top = max(top, self._plain.get(stem_, 0.0) * _UMLAUT)
        for p in term.plain:
            top = max(top, self._surface.get(p, 0.0) * _UMLAUT)
            if p in self._by_stem:
                top = max(top, max(self._by_stem[p].values()) * _UMLAUT)
        if top >= _PREFIX_CLOSE:
            return top
        for other, weight in self.terms.items():
            if weight <= top or not other.fuzzy or not _related_terms(term, other):
                continue
            value = weight * quality(term, other)
            if value > top:
                top = value
        return top


def has_close_match(need: list[Term], phrase_term: Term) -> bool:
    return any(quality(n, phrase_term) >= CLOSE_MATCH for n in need)


class _Corpus:
    """Per-source word data and document frequencies of one revision of a set
    of sources. Built once; a need then costs work in proportion to the
    vocabulary, not to the number of sources."""

    def __init__(self, sources: list[Source], index: dict[int, SourceTerms]) -> None:
        self.sources = sources  # kept alive: the cache key is made of their ids
        self.size = len(sources)
        self._stem_ids: dict[str, dict[str, set[int]]] = {}  # stem -> suffix -> sources
        self._plain_ids: dict[str, set[int]] = {}
        self._surface_ids: dict[str, set[int]] = {}
        self._term_ids: dict[Term, set[int]] = {}
        for number, source in enumerate(sources):
            terms_of = index[id(source)]
            for stem_, suffixes in terms_of.suffixes():
                by_suffix = self._stem_ids.setdefault(stem_, {})
                for suffix in suffixes:
                    by_suffix.setdefault(suffix, set()).add(number)
            for surface_ in terms_of.surfaces:
                self._surface_ids.setdefault(surface_, set()).add(number)
            for plain_ in terms_of.plains:
                self._plain_ids.setdefault(plain_, set()).add(number)
            for term in terms_of.terms:
                if term.fuzzy:
                    self._term_ids.setdefault(term, set()).add(number)
        self._df: dict[Term, int] = {}

    def df(self, term: Term) -> int:
        """Number of sources for which `SourceTerms.match(term)` is above 0."""
        cached = self._df.get(term)
        if cached is not None:
            return cached
        ids: set[int] = set()
        for stem_, suffix in term.forms:
            for other, owners in self._stem_ids.get(stem_, {}).items():
                if _same_stem(stem_, suffix, other):
                    ids |= owners
        if term.fuzzy:
            ids |= self._plain_ids.get(term.word, set())
            for stem_, _suffix in term.forms:
                ids |= self._plain_ids.get(stem_, set())
            for p in term.plain:
                ids |= self._surface_ids.get(p, set())
                ids = ids.union(*self._stem_ids.get(p, {}).values())
            for other, owners in self._term_ids.items():
                if _related_terms(term, other) and quality(term, other):
                    ids |= owners
        self._df[term] = len(ids)
        return len(ids)


class WordMatcher:
    """Scores needs against sources; remembers the words of each source and,
    per revision of the map, the document frequencies."""

    def __init__(self) -> None:
        self._index: dict[tuple[str, str], SourceTerms] = {}
        self._corpora: dict[str, tuple[tuple[int, ...], _Corpus]] = {}

    def _terms_of(self, source: Source, *, cache: bool) -> SourceTerms:
        key = (source.id, _identity(source))
        cached = self._index.get(key)
        if cached is not None:
            return cached
        built = SourceTerms(source)
        if cache:
            self._index[key] = built
        return built

    def _corpus_of(self, name: str, population: list[Source]) -> _Corpus:
        key = tuple(id(s) for s in population)
        held = self._corpora.get(name)
        if held is not None and held[0] == key:
            return held[1]
        index = {id(s): self._terms_of(s, cache=True) for s in population}
        corpus = _Corpus(population, index)
        self._corpora[name] = (key, corpus)
        # Drop the words of sources of earlier map revisions.
        live = {(s.id, _identity(s)) for _, c in self._corpora.values() for s in c.sources}
        for stale in [k for k in self._index if k not in live]:
            del self._index[stale]
        return corpus

    def scores(
        self,
        need: str,
        sources: list[Source],
        ephemeral: frozenset[str] = frozenset(),
        population: Iterable[Source] = (),
        exclude: frozenset[str] = frozenset(),
        corpus: str = "sources",
    ) -> dict[str, float]:
        """Score of every source in `sources` for `need`, each in 0..1.

        Rarity is counted over `population` (all sources of the map of the same
        kind) together with `sources`, so it does not depend on which sources
        the caller may see. Ids in `exclude` (entries a draft replaces) are left
        out of the population. Sources in `ephemeral` (unsaved drafts) are
        indexed for this call only and replace the saved source of the same id.
        `corpus` names the population for the cache."""
        need_terms = terms(need)
        if not need_terms:
            return {s.id: 0.0 for s in sources}
        pool_list = [s for s in population if s.id not in exclude and s.id not in ephemeral]
        known = {s.id for s in pool_list}
        if ephemeral or any(s.id not in known for s in sources):
            # A draft or a source outside the population: count over a pool made
            # for this call (admin previews, tests).
            pool = {s.id: s for s in pool_list}
            pool.update({s.id: s for s in sources})
            indexes = {
                sid: self._terms_of(src, cache=sid not in ephemeral) for sid, src in pool.items()
            }
            total = len(pool)
            dfs = [sum(1 for idx in indexes.values() if idx.match(t) > 0.0) for t in need_terms]
            matches = {s.id: [indexes[s.id].match(t) for t in need_terms] for s in sources}
        else:
            counted = self._corpus_of(corpus, pool_list)
            total = counted.size
            dfs = [counted.df(t) for t in need_terms]
            matches = {
                s.id: [self._terms_of(s, cache=True).match(t) for t in need_terms] for s in sources
            }
        top = math.log(total + 1)
        weights: list[float] = []
        ceiling = 0.0
        for df in dfs:
            if df == 0:
                weights.append(0.0)
                ceiling += _UNSEEN_WEIGHT * top
            else:
                weights.append(math.log((total + 1) / df))
                ceiling += top
        return {
            s.id: min(
                1.0,
                sum(w * m for w, m in zip(weights, matches[s.id], strict=True)) / ceiling,
            )
            for s in sources
        }
