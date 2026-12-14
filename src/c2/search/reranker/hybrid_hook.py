"""The adapter for the post-ranking hook of collective.lancedb's hybrid search.

collective.lancedb looks up an ``IHybridReranker`` as a multi-adapter of the
site and the request, once per hybrid ranking, and calls
``rerank(query, candidates)`` with every hit of the fused ranking (up to 202),
in the fused order. The hook answers with uids in a new order; the host puts
the rest after them in the fused order, and keeps the fused order when the hook
raises (a ``ConflictError`` is raised on, to retry the request).

This module imports nothing from collective.lancedb: it reads the candidates by
their attribute names (``uid``, ``brain``, ``fused_rank``, ``fused_score``), so
its tests need no search host. The registration (``hybrid_hook.zcml``) is
loaded only when the host has the hook (``hybrid_hook_compat``).

How a ranking goes:

- The factory ``hybrid_reranker`` reads the settings once
  (``core.lance_settings``) and makes one ``core.Session`` for today (UTC).
  While ``lance_rerank_enabled`` is off it returns ``None``: the host then finds
  no hook and keeps its order. Settings that are not usable raise
  ``core.InvalidSettings``: the host logs the failure and keeps its order.
- ``compute`` turns each candidate into a ``core.Candidate`` (the fused score is
  the base score, the fused rank the base rank, the type and the modification
  date come from the brain's metadata) and scores them with the session.
- The hook answers with every uid in the new order. When the computation fails
  it raises ``RerankFailed``, so that the host keeps the fused order and counts
  the failure.

The check page (``@@hybrid-rerank-explain``) calls the same ``compute`` with the
same session (``pinned``), so the breakdown it shows is the one the hook used.
"""

from __future__ import annotations

from c2.search.reranker import core
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from typing import Any

import logging


logger = logging.getLogger(__name__)

#: The column of the core the hook reranks.
CHANNEL = "content"

#: The outcomes of ``compute`` (and of the check page).
APPLIED = "applied"
FAILED = "failed"
OFF = "off"
#: The settings are not usable (the check page only; the factory raises).
INVALID = "invalid"

#: Shown on the check page, above the table.
CHECK_PAGE_NOTE = (
    "The breakdown is computed again from the catalog metadata, the settings "
    "and the fused scores, with the same settings and the same day as the "
    "search. When the hook failed and the search kept the fused order, or the "
    "content changed in between, the order shown here can differ from the "
    "actual order. The search asks for SearchableText only, from the site "
    "root: the conditions the search page adds (types that are not searched, "
    "a folder) are not part of it, so the places can differ from the search "
    "page."
)


class RerankFailed(Exception):
    """The computation failed; the host keeps the fused order.

    ``reason`` is an error class name or a ``result_*`` code, never a value.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Row:
    """One candidate in the order of the outcome.

    ``rank`` and ``score`` are the new ones; on failure, or when off, ``rank``
    is the fused rank and ``score`` is ``None``.
    """

    uid: str
    fused_rank: int
    fused_score: Any
    rank: int
    score: float | None
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Outcome:
    status: str
    #: Every uid, in the order the host uses.
    order: tuple[str, ...]
    rows: tuple[Row, ...]
    reason: str | None = None


def _portal_type(brain: Any) -> str:
    value = getattr(brain, "portal_type", None)
    return str(value) if isinstance(value, str) else ""


def _modified(brain: Any):
    """The brain's modification date as a UTC day; ``None`` when not set or
    not readable (no decay then)."""
    try:
        return core.plone_date(getattr(brain, "modified", None))
    except core.RERAISE:
        raise
    except Exception as error:
        logger.debug("modification date not readable (%s)", type(error).__name__)
        return None


def core_candidate(candidate: Any) -> core.Candidate:
    """The core's candidate for one candidate of the hook."""
    brain = candidate.brain
    return core.Candidate(
        id=candidate.uid,
        parent_uid=candidate.uid,
        portal_type=_portal_type(brain),
        modified=_modified(brain),
        base_score=candidate.fused_score,
        base_rank=candidate.fused_rank,
        channel=CHANNEL,
    )


def _kept(status: str, given: tuple, reason: str | None = None) -> Outcome:
    """The fused order, as the host keeps it."""
    rows = tuple(
        Row(
            uid=c.uid,
            fused_rank=getattr(c, "fused_rank", None),
            fused_score=getattr(c, "fused_score", None),
            rank=getattr(c, "fused_rank", None),
            score=None,
        )
        for c in given
    )
    return Outcome(status, tuple(c.uid for c in given), rows, reason)


def compute(session: core.Session | None, candidates: Iterable[Any]) -> Outcome:
    """Rerank the hook's candidates with ``session``.

    ``None`` (the settings are off) keeps the fused order. Any ``Exception``
    gives ``FAILED`` with the fused order and the error's class name (or the
    ``result_*`` code); ``core.RERAISE`` (the database's conflict error) is
    raised.
    """
    given = tuple(candidates)
    if session is None or not session.settings.enabled:
        return _kept(OFF, given)
    try:
        mapped = [core_candidate(c) for c in given]
        results = session.rerank(mapped, channel=CHANNEL)
        core.check_result(mapped, results)
    except core.RERAISE:
        raise
    except core.ResultError as error:
        return _kept(FAILED, given, error.reason)
    except Exception as error:
        return _kept(FAILED, given, type(error).__name__)
    by_uid = {c.uid: c for c in given}
    rows = tuple(
        Row(
            uid=result.id,
            fused_rank=by_uid[result.id].fused_rank,
            fused_score=by_uid[result.id].fused_score,
            rank=rank,
            score=result.score,
            details=dict(result.details),
        )
        for rank, result in enumerate(core.ordered(results), start=1)
    )
    return Outcome(APPLIED, tuple(row.uid for row in rows), rows)


_UNSET = object()
#: A session the check page made for its search; see ``pinned``.
_pinned: ContextVar[Any] = ContextVar("c2_search_reranker_hybrid_hook", default=_UNSET)


@contextmanager
def pinned(session: core.Session | None) -> Iterator[None]:
    """Make the hook use ``session`` (``None``: off) within the block.

    The check page pins the session it computes the breakdown with, so that
    the search and the breakdown have the same settings and the same day.
    """
    token = _pinned.set(session)
    try:
        yield
    finally:
        _pinned.reset(token)


def current_session() -> core.Session | None:
    """The pinned session, or one for the settings and today; ``None`` when
    off. Raises ``core.InvalidSettings`` when the settings are not usable."""
    found = _pinned.get()
    if found is not _UNSET:
        return found
    settings = core.lance_settings()
    if not settings.enabled:
        return None
    return core.Session(settings, core.utc_today())


class HybridReranker:
    """The hook for one ranking."""

    def __init__(self, session: core.Session):
        self.session = session

    def rerank(self, query: Any, candidates: Iterable[Any]) -> tuple[str, ...]:
        outcome = compute(self.session, candidates)
        if outcome.status == FAILED:
            logger.warning("hybrid rerank failed (%s)", outcome.reason)
            raise RerankFailed(outcome.reason)
        return outcome.order


def hybrid_reranker(site: Any, request: Any) -> HybridReranker | None:
    """The factory registered for the host's hook. ``None`` when off."""
    session = current_session()
    if session is None or not session.settings.enabled:
        return None
    return HybridReranker(session)
