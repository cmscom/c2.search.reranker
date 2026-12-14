"""Host-independent reranking core.

A search host (a package that runs a hybrid keyword + vector search and fuses
the two lists) hands this module plain values: one ``Candidate`` per hit, with
the hit's fused score and rank, its content type and its modification date. The
core returns a new score per candidate and the parts it was built from, for
explain output.

The formula is the one of this package's catalog search path
(``reranker.rerank_brains``), and both paths compute it with ``recency``::

    score   = base_score * boost(type) * recency
    recency = floor + (1 - floor) * 0.5 ** (age_days / halflife(type))

``boost`` and ``halflife`` come from the type groups of the settings; a type in
no group gets ``DEFAULT_RULE`` (boost 1.0, half-life 60 days). ``floor`` is the
``decay_floor`` setting; at 0 (the default) this is the plain half-life decay.
The core counts ``age_days`` in whole UTC days, never negative; ``recency`` is
1 when the date is not set.

The file imports only the standard library. (The package's ``__init__``
imports ``zope.i18nmessageid``, which needs no Plone and no search host; the
file also loads on its own.) It reads no registry and no catalog: the caller
builds ``Settings`` once per response (``lance_settings``) and makes one
``Session(settings, today)``, then calls ``session.rerank(candidates,
channel=...)`` once per unit.

The core keeps the set of candidates: it never drops or adds one. The host sorts
by ``(-score, id)`` (``ordered``) and decides what score it shows to users.

Public API
----------

This module is the one place other packages import from (``__all__``). Its
version is ``CORE_API_VERSION``: a caller that does not know the version should
leave its results as they are. A host can load its glue only when this module
exists, with the ZCML condition ``installed c2.search.reranker.core``.

``lance_settings``, ``plone_date`` and ``RERAISE`` live on the Plone side
(``c2.search.reranker.settings``) and are loaded on first use, so importing this
module needs no Plone.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from datetime import date
from datetime import datetime
from datetime import timezone
from types import MappingProxyType
from typing import Any
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping

import math


__all__ = [
    "CHANNELS",
    "CORE_API_VERSION",
    "DEFAULT_RULE",
    "DETAIL_KEYS",
    "RERAISE",  # noqa: F822 (loaded by __getattr__)
    "Candidate",
    "InvalidCandidates",
    "InvalidSettings",
    "NonFiniteScore",
    "Reranked",
    "ResultError",
    "Session",
    "Settings",
    "TypeRule",
    "Unit",
    "check_result",
    "explain_item",
    "lance_settings",  # noqa: F822 (loaded by __getattr__)
    "ordered",
    "plone_date",  # noqa: F822 (loaded by __getattr__)
    "recency",
    "rerank",
    "rerank_unit",
    "utc_today",
]

#: Raised when a name or a signature in ``__all__`` changes incompatibly.
CORE_API_VERSION = 1

#: The columns a host may rerank. The channel names the unit; the score is
#: computed the same way for each.
CHANNELS = ("content", "image")

#: Keys of ``Reranked.details``, in order.
DETAIL_KEYS = (
    "portal_type",
    "boost",
    "date",
    "age_days",
    "halflife",
    "floor",
    "recency",
)

_LAZY = ("lance_settings", "plone_date", "RERAISE")


class InvalidSettings(ValueError):
    """A setting is not a finite number in its range, or has the wrong type."""


class InvalidCandidates(ValueError):
    """The candidates break the input contract (types, duplicate ids, channels)."""


class NonFiniteScore(ArithmeticError):
    """A computed score is not finite (for example an overflowing boost)."""


class ResultError(ValueError):
    """A rerank result does not match its candidates (contract rule 1)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _is_real(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_finite(value: Any) -> bool:
    """A real number that a float can hold and that is not NaN or infinite.

    ``math.isfinite`` raises ``OverflowError`` for integers too large for a
    float; those count as not finite.
    """
    if not _is_real(value):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_positive(name: str, value: Any) -> None:
    if not _is_finite(value) or value <= 0:
        raise InvalidSettings(f"{name} must be a finite number above 0")


@dataclass(frozen=True)
class TypeRule:
    """The boost and half-life (days) of one content type."""

    boost: float = 1.0
    halflife: float = 60

    def __post_init__(self):
        _check_positive("boost", self.boost)
        _check_positive("halflife", self.halflife)


#: The rule of a type that is in no group (as in the catalog path).
DEFAULT_RULE = TypeRule()


@dataclass(frozen=True)
class Settings:
    """All values the core needs. Disabled by default."""

    enabled: bool = False
    floor: float = 0.0
    types: Mapping[str, TypeRule] = field(default_factory=dict)

    def __post_init__(self):
        if isinstance(self.types, Mapping):
            object.__setattr__(self, "types", MappingProxyType(dict(self.types)))
        validate(self)


def validate(settings: Settings) -> None:
    """Raise ``InvalidSettings`` unless every value is usable."""
    if not isinstance(settings, Settings):
        raise InvalidSettings("settings must be a Settings")
    if not isinstance(settings.enabled, bool):
        raise InvalidSettings("enabled must be a bool")
    floor = settings.floor
    if not _is_finite(floor) or not 0 <= floor <= 1:
        raise InvalidSettings("floor must be a finite number from 0 to 1")
    if not isinstance(settings.types, Mapping):
        raise InvalidSettings("types must be a mapping")
    for name, rule in settings.types.items():
        if not isinstance(name, str) or not isinstance(rule, TypeRule):
            raise InvalidSettings("types must map type names to TypeRule")
        TypeRule.__post_init__(rule)


@dataclass(frozen=True)
class Candidate:
    """One hit of one unit, after authorization.

    ``id`` is unique within one call (a document uid, or an image id when one
    parent can have several images). ``parent_uid`` is the document whose type
    and date were read; it is only reported, never used to match results.
    ``modified`` is a ``date``; a ``datetime`` is rounded to its UTC day (one
    without a time zone counts as UTC). The host passes ``None`` for an unset
    date. ``channel`` may be left as ``None``: the candidate then belongs to the
    channel of the call. When it is set, it must match.
    """

    id: str
    parent_uid: str
    portal_type: str
    modified: date | None
    base_score: float
    base_rank: int
    channel: str | None = None


class _Details(dict):
    """The parts of one score: a read-only ``dict`` that ``json.dumps`` takes."""

    __slots__ = ()

    def _read_only(self, *args, **kw):
        raise TypeError("details are read-only; copy them with dict()")

    __setitem__ = __delitem__ = __ior__ = _read_only
    clear = pop = popitem = setdefault = update = _read_only

    def __reduce__(self):
        return (_Details, (dict(self),))


@dataclass(frozen=True)
class Reranked:
    id: str
    score: float
    details: Mapping[str, Any]


@dataclass(frozen=True)
class Unit:
    """The outcome of one rerank unit (for example one column of one block)."""

    status: str  # "applied", "failed" or "skipped" (settings are off)
    results: list[Reranked]
    reason: str | None = None


def utc_today() -> date:
    """Today as a UTC calendar day. Read it once per response."""
    return datetime.now(timezone.utc).date()


def _utc_day(value: date) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.date()
    return value


def recency(age_days: float, halflife: float, floor: float) -> float:
    """The date multiplier: ``floor + (1 - floor) * 0.5 ** (age / halflife)``.

    With ``floor`` 0 this is exactly the plain half-life decay. The catalog
    path and the core both use this function; callers pass an age of 0 or more
    and a half-life above 0.
    """
    return floor + (1 - floor) * math.pow(0.5, age_days / halflife)


def _check_candidate(c: Candidate) -> None:
    if not isinstance(c, Candidate):
        raise InvalidCandidates("candidates must be Candidate instances")
    if not isinstance(c.id, str) or not c.id:
        raise InvalidCandidates("id must be a non-empty string")
    if not isinstance(c.parent_uid, str) or not isinstance(c.portal_type, str):
        raise InvalidCandidates("parent_uid and portal_type must be strings")
    if c.modified is not None and not isinstance(c.modified, date):
        raise InvalidCandidates("modified must be a date value or None")
    if not _is_finite(c.base_score):
        raise InvalidCandidates("base_score must be a finite number")
    if not _is_int(c.base_rank) or c.base_rank < 1:
        raise InvalidCandidates("base_rank must be an int from 1")
    if c.channel is not None and c.channel not in CHANNELS:
        raise InvalidCandidates(f"channel must be one of {', '.join(CHANNELS)}")


def _check_candidates(candidates: list[Candidate], channel: str) -> None:
    if channel not in CHANNELS:
        raise InvalidCandidates(f"channel must be one of {', '.join(CHANNELS)}")
    for c in candidates:
        _check_candidate(c)
        if c.channel is not None and c.channel != channel:
            raise InvalidCandidates("one call takes one channel")
    ids = [c.id for c in candidates]
    if len(set(ids)) != len(ids):
        raise InvalidCandidates("ids must not repeat within one call")


class Session:
    """One response's settings and day, for any number of units.

    Build one per response: the settings are checked once, here, and
    ``InvalidSettings`` is raised here when they are not usable. Then call
    ``rerank`` once per unit. Every unit of the response then sees the same
    settings and the same day.
    """

    __slots__ = ("_settings", "_today")

    def __init__(self, settings: Settings, today: date):
        if not isinstance(settings, Settings):
            raise InvalidSettings("settings must be a Settings")
        if not isinstance(today, date):
            raise TypeError("today must be a date")
        validate(settings)
        self._settings = settings
        self._today = _utc_day(today)

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def today(self) -> date:
        """The UTC calendar day every unit of this session uses."""
        return self._today

    def rerank(
        self, candidates: Iterable[Candidate], *, channel: str
    ) -> list[Reranked]:
        """Score every candidate of one unit. Results come back in input order.

        ``channel`` names the unit's column; a candidate whose ``channel`` is
        set to another one is refused. Raises ``InvalidCandidates`` or
        ``NonFiniteScore``.

        When ``settings.enabled`` is false, the candidates are still checked,
        but every result keeps its ``base_score`` and has empty details: a
        session with settings that are off changes no order.
        """
        candidates = list(candidates)
        _check_candidates(candidates, channel)
        if not self._settings.enabled:
            return [
                Reranked(id=c.id, score=c.base_score, details=_Details())
                for c in candidates
            ]
        return [self._score(c) for c in candidates]

    def _score(self, c: Candidate) -> Reranked:
        floor = self._settings.floor
        rule = self._settings.types.get(c.portal_type, DEFAULT_RULE)
        day = _utc_day(c.modified) if c.modified is not None else None
        age = None
        factor = 1.0
        if day is not None:
            age = max(0, (self._today - day).days)
            factor = recency(age, rule.halflife, floor)
        try:
            score = c.base_score * rule.boost * factor
        except OverflowError:  # integer inputs whose product does not fit a float
            raise NonFiniteScore(f"score for {c.id!r} is not finite") from None
        if not math.isfinite(score):
            raise NonFiniteScore(f"score for {c.id!r} is not finite")
        details = _Details(
            portal_type=c.portal_type,
            boost=rule.boost,
            date=day.isoformat() if day is not None else None,
            age_days=age,
            halflife=rule.halflife,
            floor=floor,
            recency=factor,
        )
        return Reranked(id=c.id, score=score, details=details)

    def __repr__(self) -> str:
        return f"Session(today={self._today.isoformat()})"


def _channel_of(candidates: list[Candidate]) -> str:
    try:
        channels = {c.channel for c in candidates} - {None}
    except AttributeError:
        return "content"  # the candidate check refuses these
    if len(channels) > 1:
        raise InvalidCandidates("one call takes one channel")
    return channels.pop() if channels else "content"


def rerank(
    candidates: Iterable[Candidate], *, settings: Settings, today: date
) -> list[Reranked]:
    """Score every candidate of one unit. Results come back in input order.

    The same as ``Session(settings, today).rerank(candidates, channel=...)``,
    with the channel read from the candidates (``"content"`` when none is set).
    Raises ``InvalidSettings``, ``InvalidCandidates`` or ``NonFiniteScore``;
    ``rerank_unit`` turns those into a fallback to the base order.
    """
    session = Session(settings, today)
    candidates = list(candidates)
    return session.rerank(candidates, channel=_channel_of(candidates))


def ordered(results: Iterable[Reranked]) -> list[Reranked]:
    """The host's order: highest score first, ties by id."""
    return sorted(results, key=lambda r: (-r.score, r.id))


def check_result(candidates: Iterable[Candidate], results: Any) -> None:
    """Contract rule 1: the result holds exactly the candidates' ids, once each.

    Each result must be a ``Reranked`` with a string id, a mapping of details
    and a finite score. Raises ``ResultError`` with one of the reasons
    ``result_type``, ``result_score``, ``result_duplicate``, ``result_count`` or
    ``result_keys``.
    """
    candidates = list(candidates)
    if not isinstance(results, (list, tuple)):
        raise ResultError("result_type")
    for r in results:
        if not isinstance(r, Reranked) or not isinstance(r.id, str):
            raise ResultError("result_type")
        if not isinstance(r.details, Mapping):
            raise ResultError("result_type")
        if not _is_finite(r.score):
            raise ResultError("result_score")
    ids = [r.id for r in results]
    if len(set(ids)) != len(ids):
        raise ResultError("result_duplicate")
    if len(ids) != len(candidates):
        raise ResultError("result_count")
    if set(ids) != {c.id for c in candidates}:
        raise ResultError("result_keys")


def _base_order(candidates: tuple[Candidate, ...]) -> list[Reranked]:
    try:
        items = sorted(candidates, key=lambda c: (c.base_rank, c.id))
    except (TypeError, AttributeError):
        items = list(candidates)
    return [
        Reranked(
            id=getattr(c, "id", None),
            score=getattr(c, "base_score", None),
            details=_Details(),
        )
        for c in items
    ]


def rerank_unit(
    candidates: Iterable[Candidate],
    *,
    settings: Settings,
    today: date,
    rerank: Callable[..., Any] | None = None,
    reraise: tuple[type, ...] = (),
) -> Unit:
    """Rerank one unit and fall back to the base order if anything goes wrong.

    ``rerank`` defaults to this module's ``rerank``. Any ``Exception`` (or a
    result that fails ``check_result``) gives ``status="failed"``, the base order
    (by ``base_rank``) with the base scores, and a reason (an error class name or
    a ``result_*`` code; never a value). Exceptions listed in ``reraise`` (a host
    passes ``RERAISE``, its database's conflict error) and non-``Exception``
    errors are raised.

    The candidates are copied once, to a tuple, before ``rerank`` is called. The
    callback gets that tuple, which it cannot change; the result check and the
    fallback use the same snapshot, so a callback cannot add, drop or replace a
    candidate of the unit.

    When ``settings.enabled`` is false, ``rerank`` is not called: the unit is
    ``"skipped"`` and keeps the base order with the base scores.
    """
    impl = rerank or globals()["rerank"]
    candidates = tuple(candidates)
    if isinstance(settings, Settings) and settings.enabled is False:
        return Unit("skipped", _base_order(candidates))
    try:
        results = impl(candidates, settings=settings, today=today)
        check_result(candidates, results)
    except reraise:
        raise
    except ResultError as e:
        return Unit("failed", _base_order(candidates), e.reason)
    except Exception as e:
        return Unit("failed", _base_order(candidates), type(e).__name__)
    return Unit("applied", ordered(results))


def explain_item(candidate: Candidate, result: Reranked, *, rank: int) -> dict:
    """One explain item: the candidate before, the result after.

    ``rank`` is the new rank in the whole column (from 1), which the host knows.
    """
    if candidate.id != result.id:
        raise ValueError("the result is not for this candidate")
    return {
        "id": candidate.id,
        "parent_uid": candidate.parent_uid,
        "base_rank": candidate.base_rank,
        "base_score": candidate.base_score,
        "rank": rank,
        "score": result.score,
        "details": dict(result.details),
    }


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        from c2.search.reranker import settings

        return getattr(settings, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
