"""Ranking a job order's candidate pool — locally, instantly, and explainably.

No model and no network call. Every candidate not yet submitted is scored
against the order on seven components, and every number traces back to a line
of the record:

    role            the order's trade, weighed by where the record says it:
                    their current job (1.0), a qualification (0.85), skills or
                    duties (0.75), an earlier job (0.7), the job they asked for
                    (0.5); a related trade for less; or — for a role the trade
                    table does not know — the role's words, weighted by how
                    rare they are in the pool. A current job in a different
                    trade caps the rest, and a record that shows no sign of the
                    order's trade is `not_a_fit` (see `_role`)
    skills          each of the order's skills: all its words on record (1.0,
                    synonyms and typos included), half of them or its trade
                    (0.5), nothing (0)
    experience      years against the minimum; a band is a range, a blank is
                    unknown, and years in an unrelated trade do not count
    relevance       BM25 — the search-engine ranking function — of the order's
                    words over the whole record, as a 0-1 coverage
    qualifications  degrees the order names in its remarks or skills (any one
                    of them), and the licences and certifications it requires
    destination     the job's country among the candidate's preferences; a
                    preference for a group ("Europe", "GCC countries", "Gulf")
                    covers every country in it (`app.destination_groups`)
    documents       passport on file, valid, nothing outstanding

then `scoring.combine` applies the mandatory gate and the category rules. The
mandatory checks include the order's age band and a gender its title states,
answered from the passport and Aadhaar VeriIS read (`pool.attach_identity_facts`).

Why this rather than a language model: it is free, it ranks thousands of
candidates in well under a second, and it can be wrong only in ways a
recruiter can see — a missing synonym is visible as "skill not found", and is
fixed by adding the word to `vocabulary`. Typos are absorbed by matching the
order's words against the words that actually occur in the pool.

**Speed.** The pool is read and indexed once (`pool_index`), kept for
`INDEX_TTL_SECONDS`, and shared by every order; a ranking is kept until the
index or the order changes. Opening an order is one in-memory pass.
"""
from __future__ import annotations

import difflib
import math
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from app import destination_groups
from app.matching import evidence, scoring, vocabulary
from app.matching.scoring import NOT_SATISFIED, SATISFIED, UNKNOWN, Component, Outcome, Verdict
from app.matching.spec import MatchSpec, normalize_job_order, spec_fingerprint

#: How long a read of the pool is reused. New and edited candidates show up
#: within this; "Refresh" on the screen skips the wait.
INDEX_TTL_SECONDS = 60

#: BM25 term saturation and length normalisation. Lower than the textbook
#: 1.2 / 0.75: a CV that names a skill once has evidenced it, and a long CV
#: should not be penalised much for having more to say.
BM25_K1 = 0.6
BM25_B = 0.5

#: How close a word must be to count as a misspelling of another (difflib
#: ratio), and how long it must be before that is attempted at all — below
#: five letters every word is "close" to several others.
TYPO_CUTOFF = 0.85
TYPO_MIN_LENGTH = 5

#: Gulf preferences, and the spellings of the countries recruiters place in.
_GULF = frozenset({"uae", "saudi", "qatar", "kuwait", "oman", "bahrain"})
_COUNTRY = {
    "united arab emirates": "uae", "u a e": "uae", "dubai": "uae", "abu dhabi": "uae", "sharjah": "uae",
    "ksa": "saudi", "saudi arabia": "saudi", "kingdom of saudi arabia": "saudi",
    "uk": "uk", "united kingdom": "uk", "england": "uk", "great britain": "uk",
    "usa": "usa", "us": "usa", "united states": "usa", "united states of america": "usa", "america": "usa",
}
_OPEN_PREFERENCE = frozenset({"any", "anywhere", "any country", "open", "abroad", "overseas", "all"})


def _country(value: Any) -> str:
    text = " ".join(str(value or "").lower().replace(".", " ").split())
    return _COUNTRY.get(text, text)


def _covered(values: List[str]) -> FrozenSet[str]:
    """Every country the candidate's preferences take in, as `_country` keys.

    A group ("Europe", "GCC countries", "Gulf") takes in each of its member
    countries under every spelling, the same lists the Sourcing Hub's agent
    groups use; a plain country takes in itself and its aliases.
    """
    keys: Set[str] = set()
    for value in values:
        keys.add(_country(value))
        keys.update(_country(key) for key in destination_groups.expand(value))
    return frozenset(keys)


# --------------------------------------------------------------------------- #
#  The pool, indexed
# --------------------------------------------------------------------------- #
#: The kinds of evidence a record holds about someone's trade, strongest first.
#: They are read apart because they say different things: a tailor whose
#: course was "Diploma in nursing, tailoring and embroidery" works as a tailor;
#: a chef who typed "Bsc nursing" as the job he wants does not become a nurse;
#: a driver who spent a year as a welder's apprentice a decade ago is a driver.
WORK, PAST_WORK, QUALIFICATION, OTHER, PREFERENCE = "work", "past_work", "qualification", "other", "preference"
KINDS = (WORK, PAST_WORK, QUALIFICATION, OTHER, PREFERENCE)


@dataclass
class Source:
    """One kind of evidence, tokenised: its words and the trades it names."""

    terms: Set[str]
    trades: FrozenSet[str]

    @classmethod
    def of(cls, parts: List[str]) -> "Source":
        normalised = vocabulary.normalise(" . ".join(part for part in parts if part))
        return cls(set(vocabulary.terms_of_normalised(normalised)), vocabulary.trades_in_normalised(normalised))


@dataclass
class CandidateDoc:
    """One candidate, read once per index build."""

    id: str
    row: Dict[str, Any]
    #: Each of `KINDS`, as its own `Source`.
    sources: Dict[str, Source]
    body_counts: Counter
    body_len: int
    qual_terms: Set[str]
    body_trades: FrozenSet[str]
    #: Qualifications named anywhere on the record (`vocabulary.QUALIFICATIONS`).
    qualifications: FrozenSet[str]
    has_education: bool
    sparse: bool
    experience: Optional[Tuple[float, float, str]]
    destinations: List[str]
    #: The preferences as written, for labels.
    destination_names: List[str] = field(default_factory=list)
    #: Every country the preferences take in, groups opened up (`_covered`).
    destination_cover: FrozenSet[str] = frozenset()
    #: How old the passport and Aadhaar say they are (`evidence.age_reading`).
    age: Optional[evidence.AgeReading] = None
    #: The sex they state, and which documents say so (`evidence.gender_reading`).
    gender: Optional[str] = None
    gender_source: str = ""

    @property
    def body_terms(self) -> Set[str]:
        return set(self.body_counts)

    @property
    def has_role_text(self) -> bool:
        return any(source.terms for source in self.sources.values())


def _recency(position: int, role: Dict[str, str]) -> Tuple[int, int]:
    """Sort key for "most recent": ongoing first, then the latest year named, then CV order."""
    end = " ".join(role.get(key, "") for key in ("end", "duration"))
    if evidence._ONGOING.search(end):
        return 9999, -position
    years = evidence._YEAR.findall(role.get("end", "")) or evidence._YEAR.findall(role.get("start", ""))
    return (max(int(year) for year in years) if years else -1), -position


def _current_and_past(profile: Dict[str, Any], roles: List[Dict[str, str]]) -> Tuple[List[str], List[str]]:
    """(the job they hold now, the jobs they held before), as designations.

    Now is the designation the CV reader found, plus the most recent role when
    the history says which that is (by "Present" or by its dates), or the
    first one listed when there is no designation to go on.
    """
    current = str(profile.get("current_designation") or "")
    dated = any(_recency(i, role)[0] >= 0 for i, role in enumerate(roles))
    latest = None
    if roles and (dated or not current.strip()):
        latest = max(enumerate(roles), key=lambda item: _recency(*item))[0]
    now = [current] + ([roles[latest].get("designation", "")] if latest is not None else [])
    before = [role.get("designation", "") for i, role in enumerate(roles) if i != latest]
    return now, before


def _candidate_text(row: Dict[str, Any]) -> Tuple[Dict[str, List[str]], bool]:
    """The record's text by kind of evidence, and whether it has any skills, history or summary."""
    profile = evidence.profile_of(row)
    roles = evidence.roles(profile)
    skills = (evidence.strings(profile.get("skills")) + evidence.strings(profile.get("technical_skills"))
              + evidence.strings(profile.get("trade_skills")))
    summary = str(profile.get("resume_summary") or "")
    now, before = _current_and_past(profile, roles)
    parts = {
        # What they do: the designation the CV reader found, and the latest job.
        WORK: now,
        # What they did before.
        PAST_WORK: before,
        # What they studied and hold.
        QUALIFICATION: ([str(profile.get("course_or_trade") or "")]
                        + evidence.strings(profile.get("certifications"))
                        + [" ".join(licence.get(key, "") for key in ("name", "issuer"))
                           for licence in evidence.licences(profile)]
                        + evidence.education(profile)),
        # What the CV says around those: skills, languages, duties, summary.
        OTHER: skills + evidence.strings(profile.get("languages")) + [summary]
               + [role.get("description", "") for role in roles],
        # What they asked for: the job they picked or typed into the bot.
        PREFERENCE: [str(profile.get(key) or "") for key in ("job_title", "job_preference", "job_category")],
    }
    return parts, bool(skills or roles or summary.strip())


def _doc(row: Dict[str, Any]) -> CandidateDoc:
    parts, has_content = _candidate_text(row)
    # The evidence: everything but the job they asked for. A wish is read by the
    # role (and counted as a wish); it never evidences a skill, a qualification
    # or a licence — "Bsc nursing" typed as the job wanted is not a degree.
    body_norm = vocabulary.normalise(" . ".join(part for kind in KINDS if kind != PREFERENCE
                                                 for part in parts[kind] if part))
    body_terms = vocabulary.terms_of_normalised(body_norm)
    profile = evidence.profile_of(row)
    destination_names: List[str] = []
    for value in [profile.get("destination_country"), *evidence.strings(profile.get("destination_countries"))]:
        name = " ".join(str(value or "").split())
        if name and _country(name) not in {_country(seen) for seen in destination_names}:
            destination_names.append(name)
    destinations = [_country(name) for name in destination_names]
    sources = {kind: Source.of(text) for kind, text in parts.items()}
    gender, gender_source = evidence.gender_reading(row)
    return CandidateDoc(
        id=str(row.get("id")),
        row=row,
        sources=sources,
        body_counts=Counter(body_terms),
        body_len=len(body_terms),
        qual_terms=sources[QUALIFICATION].terms,
        body_trades=vocabulary.trades_in_normalised(body_norm),
        qualifications=vocabulary.qualifications_in_normalised(body_norm),
        has_education=bool(sources[QUALIFICATION].terms),
        sparse=not has_content,
        experience=evidence.experience_range(row),
        destinations=destinations,
        destination_names=destination_names,
        destination_cover=_covered(destination_names),
        age=evidence.age_reading(row),
        gender=gender,
        gender_source=gender_source,
    )


class PoolIndex:
    """Every candidate in the pool, tokenised once, with document frequencies."""

    def __init__(self, rows: List[Dict[str, Any]]):
        self.built_at = time.monotonic()
        self.docs = [_doc(row) for row in rows if row.get("id")]
        self.by_id = {doc.id: doc for doc in self.docs}
        self.df: Counter = Counter()
        for doc in self.docs:
            self.df.update(doc.body_counts.keys())
        self.n = len(self.docs)
        self.avg_len = (sum(doc.body_len for doc in self.docs) / self.n) if self.n else 1.0
        self._vocab = sorted(self.df)
        self._variants: Dict[str, FrozenSet[str]] = {}
        self._lock = threading.Lock()

    def idf(self, term: str) -> float:
        df = self.df.get(term, 0)
        return math.log(1.0 + (self.n - df + 0.5) / (df + 0.5))

    def variants(self, term: str) -> FrozenSet[str]:
        """The term, and the words in the pool close enough to be a misspelling of it."""
        found = self._variants.get(term)
        if found is not None:
            return found
        out = {term}
        if len(term) >= TYPO_MIN_LENGTH and term.isalpha():
            out.update(difflib.get_close_matches(term, self._vocab, n=4, cutoff=TYPO_CUTOFF))
        found = frozenset(out)
        with self._lock:
            self._variants[term] = found
        return found

    def known(self, term: str) -> bool:
        return any(self.df.get(variant) for variant in self.variants(term))


_index: Optional[PoolIndex] = None
_index_lock = threading.Lock()


def pool_index(*, fresh: bool = False) -> PoolIndex:
    """The current pool index, rebuilt when it is older than `INDEX_TTL_SECONDS`."""
    global _index
    from app.api import routes  # late: routes includes this package's router
    from app.matching import pool

    with _index_lock:
        if fresh or _index is None or time.monotonic() - _index.built_at > INDEX_TTL_SECONDS:
            _index = PoolIndex(pool.retrieve(routes.repo()))
            _rankings.clear()
        return _index


def reset() -> None:
    """Forget the cached pool and rankings (tests, and "Refresh")."""
    global _index
    with _index_lock:
        _index = None
        _rankings.clear()


# --------------------------------------------------------------------------- #
#  The order, as a query
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Skill:
    label: str
    terms: Tuple[str, ...]
    trades: FrozenSet[str]


@dataclass(frozen=True)
class Query:
    spec: MatchSpec
    role_terms: Tuple[str, ...]
    #: The trade the order is for. A specific one when the order names one
    #: ("Kitchen - Helper" is a kitchen job), else the generic one it names.
    role_trades: FrozenSet[str]
    related_trades: FrozenSet[str]
    skills: Tuple[Skill, ...]
    weighted_terms: Dict[str, float]
    #: Generic trades the order names beside a specific one ("helper" in
    #: "Kitchen - Helper"): somebody who has done that is worth something.
    generic_trades: FrozenSet[str] = frozenset()

    @property
    def is_trade_order(self) -> bool:
        """Whether the order names a specific trade, so a different one rules a candidate out."""
        return bool(self.role_trades - vocabulary.GENERIC)


def _unique(items: List[str]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def build_query(spec: MatchSpec) -> Query:
    role_text = " ".join(term for term in (spec.designation, spec.title) if term)
    named = vocabulary.trades_in(role_text)
    specific = named - vocabulary.GENERIC
    role_trades = specific or named
    skills = tuple(
        Skill(label=skill, terms=_unique(vocabulary.terms(skill)), trades=vocabulary.trades_in(skill))
        for skill in spec.required_skills if vocabulary.terms(skill)
    )
    weighted: Dict[str, float] = {}
    for term in vocabulary.terms(role_text):
        weighted[term] = 1.0
    for skill in skills:
        for term in skill.terms:
            weighted[term] = 1.0
    for text, weight in ((spec.industry, 0.5), (spec.description, 0.5)):
        for term in _unique(vocabulary.terms(text))[:30]:
            weighted.setdefault(term, weight)
    return Query(
        spec=spec,
        role_terms=_unique(vocabulary.terms(role_text)),
        role_trades=role_trades,
        related_trades=vocabulary.related_to(role_trades),
        skills=skills,
        weighted_terms=weighted,
        generic_trades=(named & vocabulary.GENERIC) if specific else frozenset(),
    )


# --------------------------------------------------------------------------- #
#  Components
# --------------------------------------------------------------------------- #
def _has(index: PoolIndex, terms: Set[str], term: str) -> bool:
    return bool(index.variants(term) & terms)


def _idf_share(index: PoolIndex, wanted: Tuple[str, ...], present: Set[str]) -> Tuple[float, List[str]]:
    """How much of `wanted` is in `present`, weighted by rarity. Words nobody has are left out."""
    total = matched = 0.0
    hits: List[str] = []
    for term in wanted:
        if not index.known(term):
            continue
        weight = index.idf(term)
        total += weight
        if _has(index, present, term):
            matched += weight
            hits.append(term)
    return (matched / total if total else 0.0), hits


#: What each kind of evidence is worth when it names the order's trade — doing
#: the job, then being trained for it, then mentioning it, then wanting it —
#: and when it names a related trade.
_TRADE_CREDIT = {WORK: 1.0, PAST_WORK: 0.7, QUALIFICATION: 0.85, OTHER: 0.75, PREFERENCE: 0.5}
_RELATED_CREDIT = {WORK: 0.6, PAST_WORK: 0.5, QUALIFICATION: 0.45, OTHER: 0.35, PREFERENCE: 0.35}
#: For a role the trade table does not know: the same ladder, applied to the
#: share of the role's words (weighted by rarity) each kind of evidence holds.
_WORD_CREDIT = {WORK: 0.9, PAST_WORK: 0.65, QUALIFICATION: 0.7, OTHER: 0.5, PREFERENCE: 0.45}
#: General help ("helper") for an order that is help in a named trade.
_GENERIC_CREDIT = 0.5
#: The most a mention outside the work history is worth when the work history
#: shows a different, unrelated trade.
_CONTRADICTED_CAP = 0.3
#: The most a qualification is worth then, when the job they asked for agrees
#: with it: trained for this trade, working in another, wanting to come back.
_RETURNING_CAP = 0.7
#: Below this a candidate for an order in a named trade is in a different one.
FIT_FLOOR = 0.4

_WHERE = {WORK: "their current job", PAST_WORK: "earlier jobs", QUALIFICATION: "education",
          OTHER: "skills or duties", PREFERENCE: "the job they asked for"}


@dataclass(frozen=True)
class RoleReading:
    value: float
    unknown: bool
    detail: str
    #: Why the candidate is in a different trade from the order's; empty when
    #: they are not, or when the order names no specific trade.
    not_a_fit: str = ""


def _trade_detail(kind: str, hit: FrozenSet[str], doc: CandidateDoc) -> str:
    label = vocabulary.labels(hit)
    if kind == WORK:
        return f"Works as {label}"
    if kind == PAST_WORK:
        return f"Worked as {label} in an earlier job"
    if kind == QUALIFICATION:
        held = [key for key in doc.qualifications if vocabulary.QUALIFICATIONS[key].trade in hit]
        return f"Qualified: {vocabulary.qualification_labels(held)}" if held else f"{label} in education"
    if kind == OTHER:
        return f"{label} in skills or duties"
    return f"Asked for {label} work"


def _role(query: Query, doc: CandidateDoc, index: PoolIndex) -> RoleReading:
    """How far the record shows the candidate is in the order's trade.

    Evidence is weighed by what it is: doing the job (`WORK`) outranks being
    trained for it, which outranks mentioning it, which outranks asking for it.
    And when the work history shows a different trade, a mention anywhere else
    is capped — the tailor whose diploma also covered nursing, and the chef who
    asked for "Bsc nursing", are not nurses.
    """
    if not doc.has_role_text:
        detail = "No job title, work history or education on record"
        return RoleReading(0.0, True, detail,
                           not_a_fit=f"Not a match: {detail.lower()}" if query.is_trade_order else "")
    wanted, related = query.role_trades, query.related_trades
    options: List[Tuple[float, str, str]] = [(0.0, "Nothing on record matches the role", "")]
    for kind in KINDS:
        source = doc.sources[kind]
        hit = wanted & source.trades
        if hit:
            options.append((_TRADE_CREDIT[kind], _trade_detail(kind, hit, doc), kind))
        near = related & source.trades
        if near:
            options.append((_RELATED_CREDIT[kind], f"Related trade in {_WHERE[kind]}: {vocabulary.labels(near)}", kind))
        generic = query.generic_trades & source.trades
        if generic and kind in (WORK, OTHER):
            options.append((_GENERIC_CREDIT, f"{vocabulary.labels(generic)} experience", kind))
        share, hits = _idf_share(index, query.role_terms, source.terms)
        if share:
            value = _WORD_CREDIT[kind] * share
            if query.is_trade_order:
                # The trade table has already read these words; sharing one
                # ("nursing" in "nursing care worker") is not being in the trade.
                value = min(value, _RELATED_CREDIT[kind])
            options.append((value, f"Role words in {_WHERE[kind]}: {', '.join(hits)}", kind))

    work = (doc.sources[WORK].trades | doc.sources[PAST_WORK].trades) - vocabulary.GENERIC
    elsewhere = query.is_trade_order and bool(work) and not (work & (wanted | related))
    current = doc.sources[WORK].trades - vocabulary.GENERIC
    moved_on = query.is_trade_order and bool(current) and not (current & (wanted | related))
    if moved_on and not elsewhere:
        # In the trade once — an earlier job, a course, the skills — and in a
        # different one now: worth a call, never a strong match on paper.
        options = [(value, detail, kind) if kind in ("", WORK) or value <= _RETURNING_CAP
                   else (_RETURNING_CAP, f"{detail}; now works as {vocabulary.labels(current)}", kind)
                   for value, detail, kind in options]
    if elsewhere:
        works_as = vocabulary.labels(work)
        asked_for = bool(wanted & doc.sources[PREFERENCE].trades)
        capped: List[Tuple[float, str, str]] = []
        for value, detail, kind in options:
            if kind in ("", WORK, PAST_WORK) or value <= _CONTRADICTED_CAP:
                capped.append((value, detail, kind))
            elif kind == QUALIFICATION and asked_for:
                capped.append((min(value, _RETURNING_CAP),
                               f"{detail}; works as {works_as}, asked for {vocabulary.labels(wanted)} work", kind))
            else:
                capped.append((_CONTRADICTED_CAP, f"Works as {works_as}; "
                               f"{vocabulary.labels(wanted)} only in {_WHERE[kind]}", kind))
        options = capped

    value, detail, kind = max(options, key=lambda option: option[0])
    not_a_fit = ""
    if query.is_trade_order and value < FIT_FLOOR:
        if elsewhere and kind in ("", WORK, PAST_WORK):
            not_a_fit = f"Different trade: works as {vocabulary.labels(work)}"
        elif value > 0:
            not_a_fit = f"Different trade: {detail}"
        else:
            not_a_fit = (f"Different trade: nothing on record shows {vocabulary.labels(wanted)} work, "
                         f"training or a related trade")
    return RoleReading(value, False, detail, not_a_fit)


def _skills(query: Query, doc: CandidateDoc, index: PoolIndex
            ) -> Tuple[Optional[float], bool, str, List[str], List[str], List[str]]:
    if not query.skills:
        return None, False, "The order lists no skills", [], [], []
    full: List[str] = []
    partial: List[str] = []
    missing: List[str] = []
    body = doc.body_terms
    for skill in query.skills:
        hits = [term for term in skill.terms if _has(index, body, term)]
        if len(hits) == len(skill.terms):
            full.append(skill.label)
        elif (skill.trades & doc.body_trades) or len(hits) * 2 >= len(skill.terms) > 1:
            partial.append(skill.label)
        else:
            missing.append(skill.label)
    value = (len(full) + 0.5 * len(partial)) / len(query.skills)
    if doc.sparse:
        return value, True, "No skills or work history on record", full, partial, missing
    detail = f"{len(full)} of {len(query.skills)} skills on record"
    if partial:
        detail += f"; related: {', '.join(partial)}"
    return value, False, detail, full, partial, missing


def _experience(spec: MatchSpec, doc: CandidateDoc, relevant: bool
                ) -> Tuple[Optional[float], bool, str, Optional[Verdict]]:
    floor = spec.min_experience_years
    if floor is None:
        return None, False, "The order sets no minimum", None
    requirement = next(item for item in spec.mandatory_requirements if item.key == "min-experience")

    def verdict(status: str, detail: str) -> Verdict:
        return Verdict(requirement.key, requirement.label, status, requirement.source, detail)

    if doc.experience is None:
        return 0.0, True, "No experience figure on record", verdict(UNKNOWN, "Not on record")
    low, high, stated = doc.experience
    if low >= floor:
        value, status, detail = 1.0, SATISFIED, f"{stated} — meets {floor:g}"
    elif high < floor:
        value, status, detail = 0.7 * high / floor, NOT_SATISFIED, f"{stated} — below {floor:g}"
    else:
        value, status, detail = 0.5, UNKNOWN, f"{stated} — may or may not reach {floor:g}"
    if not relevant:
        value, detail = 0.0, f"{detail}; not counted: the role does not match"
    return value, False, detail, verdict(status, detail)


def _relevance(query: Query, doc: CandidateDoc, index: PoolIndex) -> Tuple[float, str]:
    """BM25 over the whole record, as the share of the order's (weighted) words it covers."""
    total = covered = 0.0
    norm = 1.0 - BM25_B + BM25_B * (doc.body_len / index.avg_len if index.avg_len else 1.0)
    for term, weight in query.weighted_terms.items():
        if not index.known(term):
            continue
        idf = index.idf(term) * weight
        total += idf
        tf = sum(doc.body_counts.get(variant, 0) for variant in index.variants(term))
        if tf:
            covered += idf * (tf * (BM25_K1 + 1) / (tf + BM25_K1 * norm)) / (BM25_K1 + 1)
    value = covered / total if total else 0.0
    return value, f"The record covers {round(value * 100)}% of the order's vocabulary"


def _found(index: PoolIndex, terms: Set[str], text: str) -> bool:
    wanted = vocabulary.terms(text)
    return bool(wanted) and all(_has(index, terms, term) for term in wanted)


def _accepted_qualifications(spec: MatchSpec, doc: CandidateDoc) -> Tuple[Optional[float], bool, str]:
    """The degrees and diplomas the order names, any one of which is enough."""
    accepted = set(spec.accepted_qualifications)
    if not accepted:
        return None, False, ""
    asked = vocabulary.qualification_labels(accepted)
    held = doc.qualifications & accepted
    if held:
        return 1.0, False, f"Holds {vocabulary.qualification_labels(held)}"
    # A qualification in the same trade the order did not list: ANM against an
    # order for B.Sc Nursing or GNM. Trained, not to the level asked for.
    trades = {vocabulary.QUALIFICATIONS[key].trade for key in accepted} - {""}
    near = {key for key in doc.qualifications if vocabulary.QUALIFICATIONS[key].trade in trades}
    if near:
        return 0.4, False, f"Holds {vocabulary.qualification_labels(near)}; the order asks for {asked}"
    if not doc.has_education:
        return 0.0, True, f"No education on record; the order asks for {asked}"
    return 0.0, False, f"None of {asked} on record"


def _qualifications(spec: MatchSpec, doc: CandidateDoc, index: PoolIndex
                    ) -> Tuple[Optional[float], bool, str, List[Verdict]]:
    """Qualifications the order names, and its mandatory licences and certifications.

    The two are averaged when an order has both. Only the licences and
    certifications are mandatory; the qualifications come from free text and
    are scored.
    """
    degree, degree_unknown, degree_detail = _accepted_qualifications(spec, doc)
    licences, licence_detail, verdicts = _licences(spec, doc, index)
    parts = [value for value in (degree, licences) if value is not None]
    if not parts:
        return None, False, "The order names no qualification, licence or certification", []
    detail = "; ".join(text for text in (degree_detail, licence_detail) if text)
    return sum(parts) / len(parts), degree_unknown and licences is None, detail, verdicts


def _licences(spec: MatchSpec, doc: CandidateDoc, index: PoolIndex
              ) -> Tuple[Optional[float], str, List[Verdict]]:
    wanted = [(item, item.value) for item in spec.mandatory_requirements
              if item.key.startswith(("licence:", "certification:"))]
    if not wanted:
        return None, "", []
    verdicts: List[Verdict] = []
    today = date.today()
    profile = evidence.profile_of(doc.row)
    for requirement, name in wanted:
        if _found(index, doc.qual_terms | doc.body_terms, name):
            expired = None
            for licence in evidence.licences(profile):
                expiry = evidence._parse_date(licence.get("expiry_date"))
                if expiry and expiry < today and _found(index, set(vocabulary.terms(licence.get("name", ""))), name):
                    expired = expiry
            if expired:
                verdicts.append(Verdict(requirement.key, requirement.label, NOT_SATISFIED, requirement.source,
                                        f"On record but expired {expired.isoformat()}"))
            else:
                verdicts.append(Verdict(requirement.key, requirement.label, SATISFIED, requirement.source,
                                        "On record"))
        else:
            verdicts.append(Verdict(requirement.key, requirement.label, UNKNOWN, requirement.source,
                                    "Not on record"))
    held = sum(1 for verdict in verdicts if verdict.status == SATISFIED)
    return held / len(verdicts), f"{held} of {len(verdicts)} licences/certifications on record", verdicts


def _age(spec: MatchSpec, doc: CandidateDoc, requirement) -> Verdict:
    """The order's age band against the age the passport or Aadhaar gives.

    Only a checked read decides. A passport read off its printed page — which
    VeriIS does when the machine-readable zone is unusable, and which has no
    check digits — and two documents that disagree both go to a person.
    """
    def verdict(status: str, detail: str) -> Verdict:
        return Verdict(requirement.key, requirement.label, status, requirement.source, detail)

    reading = doc.age
    if reading is None:
        return verdict(UNKNOWN, "No date of birth on record")
    if reading.conflict:
        return verdict(UNKNOWN, f"Documents disagree on the date of birth ({reading.source}) — verify")
    low_ok = spec.min_age is None or reading.low >= spec.min_age
    high_ok = spec.max_age is None or reading.high <= spec.max_age
    outside = ((spec.min_age is not None and reading.high < spec.min_age)
               or (spec.max_age is not None and reading.low > spec.max_age))
    stated = f"Age {reading.label} ({reading.source})"
    if not reading.trusted:
        return verdict(UNKNOWN, f"{stated} — an unchecked read, verify")
    if low_ok and high_ok:
        return verdict(SATISFIED, stated)
    if outside:
        return verdict(NOT_SATISFIED, f"{stated} — outside {requirement.value}")
    return verdict(UNKNOWN, f"{stated} — on the edge of {requirement.value}, verify")


def _gender(doc: CandidateDoc, requirement) -> Verdict:
    """The order's stated gender against the sex on the passport or Aadhaar."""
    if doc.gender is None:
        detail = ("Passport and Aadhaar disagree, verify" if doc.gender_source
                  else "No passport or Aadhaar gender on record")
        return Verdict(requirement.key, requirement.label, UNKNOWN, requirement.source, detail)
    stated = f"{doc.gender.capitalize()} ({doc.gender_source})"
    status = SATISFIED if doc.gender == requirement.value else NOT_SATISFIED
    return Verdict(requirement.key, requirement.label, status, requirement.source, stated)


def _other_mandatory(spec: MatchSpec, doc: CandidateDoc, index: PoolIndex) -> List[Verdict]:
    verdicts: List[Verdict] = []
    for item in spec.mandatory_requirements:
        if item.key.startswith("mandatory-skill:"):
            ok = _found(index, doc.body_terms, item.value)
            verdicts.append(Verdict(item.key, item.label, SATISFIED if ok else UNKNOWN, item.source,
                                    "On record" if ok else "Not on record"))
        elif item.key == "work-eligibility":
            ok = _found(index, doc.body_terms, item.value)
            verdicts.append(Verdict(item.key, item.label, SATISFIED if ok else UNKNOWN, item.source,
                                    "On record" if ok else "Not on record"))
        elif item.key == "age-band":
            verdicts.append(_age(spec, doc, item))
        elif item.key == "gender":
            verdicts.append(_gender(doc, item))
    return verdicts


def _destination(spec: MatchSpec, doc: CandidateDoc) -> Tuple[Optional[float], bool, str]:
    if not spec.destination_country:
        return None, False, "The order states no destination"
    target = _country(spec.destination_country)
    if not doc.destinations:
        return 0.0, True, "No preferred destination on record"
    # The order's own name under each spelling, never a group's members: an
    # order for Germany is inside a "Europe" preference, but an order for
    # "Europe" is not inside a "Germany" one.
    order_keys = {target, *(_country(key) for key in destination_groups.names_of(spec.destination_country))}
    if (target in doc.destinations or (target in _GULF and "gulf" in doc.destinations)
            or order_keys & doc.destination_cover):
        return 1.0, False, f"Wants to work in {spec.destination_country}"
    # An order for a whole group ("Europe") and a candidate who wants one
    # country in it: likely, but the order has not said which country.
    if destination_groups.is_group(spec.destination_country):
        inside = {_country(key) for key in destination_groups.expand(spec.destination_country)}
        within = [name for name in doc.destination_names if _country(name) in inside]
        if within:
            return 0.8, False, f"Prefers {', '.join(within)}, in {spec.destination_country}"
    if any(place in _OPEN_PREFERENCE for place in doc.destinations):
        return 0.8, False, "Open to any destination"
    return 0.2, False, f"Prefers {', '.join(doc.destination_names)}"


def _documents(doc: CandidateDoc) -> Tuple[float, str, str]:
    """(value, band, label)."""
    info = evidence.documents(doc.row)
    today = date.today()
    if not info["passport_on_file"]:
        value, label = 0.0, "No passport on file"
    elif info["passport_expiry"] is None:
        value, label = 0.6, "Passport on file, expiry not recorded"
    elif info["passport_expiry"] < today:
        value, label = 0.0, f"Passport expired {info['passport_expiry'].isoformat()}"
    elif info["passport_expiry"] < today + timedelta(days=180):
        value, label = 0.3, f"Passport expires {info['passport_expiry'].isoformat()}"
    else:
        value, label = 0.7, f"Passport valid to {info['passport_expiry'].isoformat()}"
    if info["outstanding_documents"]:
        label += f"; outstanding: {', '.join(info['outstanding_documents'])}"
    elif info["registration_tracked"] and value > 0:
        value += 0.3
        label += "; nothing outstanding"
    band = "ready" if value >= 0.75 else "partial" if value >= 0.4 else "not_ready"
    return min(1.0, value), band, label


# --------------------------------------------------------------------------- #
#  One candidate, one order
# --------------------------------------------------------------------------- #
@dataclass
class Match:
    candidate_id: str
    outcome: Outcome
    matched_skills: List[str]
    related_skills: List[str]
    missing_skills: List[str]
    documents: Dict[str, Any]
    row: Dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def score(self) -> float:
        return self.outcome.score

    @property
    def category(self) -> str:
        return self.outcome.category


def match_one(query: Query, doc: CandidateDoc, index: PoolIndex, config: scoring.ScoringConfig) -> Match:
    spec = query.spec
    weights = config.weights
    role_reading = _role(query, doc, index)
    role, role_detail = role_reading.value, role_reading.detail
    skills, skills_unknown, skills_detail, full, partial, missing = _skills(query, doc, index)
    relevant = role >= FIT_FLOOR or (skills is not None and skills >= 0.5)
    experience, exp_unknown, exp_detail, exp_verdict = _experience(spec, doc, relevant)
    relevance, relevance_detail = _relevance(query, doc, index)
    quals, quals_unknown, quals_detail, qual_verdicts = _qualifications(spec, doc, index)
    destination, dest_unknown, dest_detail = _destination(spec, doc)
    documents, band, documents_label = _documents(doc)

    components = [
        Component("role", weights["role"], role, role_reading.unknown, role_detail),
        Component("skills", weights["skills"], skills, skills_unknown, skills_detail),
        Component("experience", weights["experience"], experience, exp_unknown, exp_detail),
        Component("relevance", weights["relevance"], relevance, False, relevance_detail),
        Component("qualifications", weights["qualifications"], quals, quals_unknown, quals_detail),
        Component("destination", weights["destination"], destination, dest_unknown, dest_detail),
        Component("documents", weights["documents"], documents, False, documents_label),
    ]
    verdicts = ([exp_verdict] if exp_verdict else []) + qual_verdicts + _other_mandatory(spec, doc, index)
    reasons = [role_detail]
    if quals is not None and quals_detail:
        reasons.append(quals_detail)
    if skills is not None:
        reasons.append(skills_detail)
    if experience is not None:
        reasons.append(f"Experience: {exp_detail}")
    outcome = scoring.combine(components, verdicts, role=role, sparse=doc.sparse, config=config, reasons=reasons,
                              not_a_fit=role_reading.not_a_fit)
    return Match(
        candidate_id=doc.id, outcome=outcome, matched_skills=full, related_skills=partial,
        missing_skills=missing, documents={"band": band, "value": round(documents, 4), "label": documents_label},
        row=doc.row,
    )


def supporting_evidence(query: Query, match: Match) -> List[Dict[str, str]]:
    """Lines of the record behind the role, each skill found, and each qualification held.

    Computed for one candidate at a time — the explanation — not for the list.
    """
    out: List[Dict[str, str]] = []
    spec = query.spec
    role = spec.designation or spec.title
    if role:
        terms = vocabulary.raw_phrases_for(role) + [name for key in query.role_trades | query.related_trades
                                                    for name in vocabulary.TRADES[key].names]
        found = evidence.excerpt_for(match.row, terms)
        if found:
            out.append({"requirement": role, **found})
    for skill in match.matched_skills + match.related_skills:
        found = evidence.excerpt_for(match.row, vocabulary.raw_phrases_for(skill))
        if found:
            out.append({"requirement": skill, **found})
    doc_qualifications = vocabulary.qualifications_in(" . ".join(
        evidence.education(evidence.profile_of(match.row))
        + [str(evidence.profile_of(match.row).get("course_or_trade") or "")]))
    for key in sorted(doc_qualifications & set(spec.accepted_qualifications)):
        qualification = vocabulary.QUALIFICATIONS[key]
        found = evidence.excerpt_for(match.row, [qualification.label, *qualification.names])
        if found:
            out.append({"requirement": qualification.label, **found})
    for verdict in match.outcome.verdicts:
        if verdict.status == SATISFIED and verdict.key.startswith(("licence:", "certification:")):
            value = verdict.label.split(":", 1)[-1].strip()
            found = evidence.excerpt_for(match.row, vocabulary.raw_phrases_for(value))
            if found:
                out.append({"requirement": verdict.label, **found})
    return out[:12]


# --------------------------------------------------------------------------- #
#  The order's whole pool
# --------------------------------------------------------------------------- #
@dataclass
class Ranking:
    spec: MatchSpec
    config: scoring.ScoringConfig
    query: Query
    matches: List[Match]
    by_id: Dict[str, Match]
    pool: int


_rankings: Dict[Tuple[str, str, str, float], Ranking] = {}
_MAX_RANKINGS = 64


def rank(order: Dict[str, Any], *, fresh: bool = False) -> Ranking:
    """Every candidate in the pool, scored against `order`, best first."""
    index = pool_index(fresh=fresh)
    spec = normalize_job_order(order)
    config = scoring.config_for(order)
    key = (spec.order_id, spec_fingerprint(spec), config.version, index.built_at)
    cached = _rankings.get(key)
    if cached is not None:
        return cached
    query = build_query(spec)
    matches = [match_one(query, doc, index, config) for doc in index.docs]
    matches.sort(key=lambda m: (scoring.rank_key(m.category, m.score), m.candidate_id))
    ranking = Ranking(spec=spec, config=config, query=query, matches=matches,
                      by_id={m.candidate_id: m for m in matches}, pool=index.n)
    with _index_lock:
        if len(_rankings) >= _MAX_RANKINGS:
            _rankings.clear()
        _rankings[key] = ranking
    return ranking
