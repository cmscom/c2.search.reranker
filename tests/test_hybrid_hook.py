"""The adapter for the post-ranking hook of collective.lancedb's hybrid search.

These tests need no search host: the hook's candidates are plain objects of
the same shape (``uid``, ``brain``, ``fused_rank``, ``fused_score``), and the
host's handling of an answer is copied in ``host_order`` from its documented
contract (the uids answered first, the rest in the fused order; the fused
order when the hook raises).
"""

from c2.search.reranker import core
from c2.search.reranker import hybrid_hook
from dataclasses import dataclass
from DateTime import DateTime
from datetime import date
from types import SimpleNamespace
from typing import Any
from ZODB.POSException import ConflictError

import pytest


TODAY = date(2026, 12, 14)
SETTINGS = core.Settings(
    enabled=True,
    floor=0.0,
    types={
        "Document": core.TypeRule(boost=1.0, halflife=60),
        "News Item": core.TypeRule(boost=1.5, halflife=30),
    },
)


@dataclass(frozen=True)
class Candidate:
    """The shape of the host's candidate."""

    uid: str
    brain: Any
    fused_rank: int
    fused_score: float
    keyword_rank: int | None = None
    vector_rank: int | None = None


def brain(portal_type, modified):
    return SimpleNamespace(portal_type=portal_type, modified=modified)


def candidates():
    """Four hits in the fused order; the news item and the fresh page rise."""
    rows = [
        ("old-page", "Document", DateTime("2025/06/01 00:00 UTC"), 0.0330),
        ("old-news", "News Item", DateTime("2024/01/01 00:00 UTC"), 0.0325),
        ("fresh-news", "News Item", DateTime("2026/12/10 00:00 UTC"), 0.0320),
        ("no-date", "Image", None, 0.0310),
    ]
    return tuple(
        Candidate(uid, brain(portal_type, modified), rank, score)
        for rank, (uid, portal_type, modified, score) in enumerate(rows, start=1)
    )


def session(settings=SETTINGS, today=TODAY):
    return core.Session(settings, today)


def host_order(hook, given):
    """What the host makes of the hook's answer (its documented contract)."""
    fused = [c.uid for c in given]
    try:
        answer = tuple(hook.rerank(SimpleNamespace(text="q"), given))
    except ConflictError:
        raise
    except Exception:
        return tuple(fused)
    assert all(isinstance(uid, str) for uid in answer)
    assert len(set(answer)) == len(answer) and set(answer) <= set(fused)
    return answer + tuple(uid for uid in fused if uid not in answer)


class TestCompute:
    """The one computation the adapter and the check page both use."""

    def test_applied_scores_every_candidate_from_its_fused_score(self):
        given = candidates()
        outcome = hybrid_hook.compute(session(), given)
        assert outcome.status == hybrid_hook.APPLIED
        assert outcome.reason is None
        expected = core.ordered(
            session().rerank(
                [hybrid_hook.core_candidate(c) for c in given], channel="content"
            )
        )
        assert outcome.order == tuple(r.id for r in expected)
        assert [row.uid for row in outcome.rows] == list(outcome.order)
        assert [row.rank for row in outcome.rows] == [1, 2, 3, 4]
        assert [row.score for row in outcome.rows] == [r.score for r in expected]
        by_uid = {c.uid: c for c in given}
        for row in outcome.rows:
            assert row.fused_rank == by_uid[row.uid].fused_rank
            assert row.fused_score == by_uid[row.uid].fused_score

    def test_the_order_changes_and_keeps_the_candidates(self):
        outcome = hybrid_hook.compute(session(), candidates())
        assert outcome.order[0] == "fresh-news"
        assert outcome.order != tuple(c.uid for c in candidates())
        assert sorted(outcome.order) == sorted(c.uid for c in candidates())

    def test_details_have_the_keys_of_the_core(self):
        """The keys of a breakdown are the core's DETAIL_KEYS, in order."""
        for row in hybrid_hook.compute(session(), candidates()).rows:
            assert tuple(row.details) == core.DETAIL_KEYS
        assert core.DETAIL_KEYS == (
            "portal_type",
            "boost",
            "date",
            "age_days",
            "halflife",
            "floor",
            "recency",
        )

    def test_the_core_candidate_takes_the_hook_values(self):
        c = candidates()[1]
        mapped = hybrid_hook.core_candidate(c)
        assert mapped == core.Candidate(
            id="old-news",
            parent_uid="old-news",
            portal_type="News Item",
            modified=date(2024, 1, 1),
            base_score=0.0325,
            base_rank=2,
            channel="content",
        )

    def test_an_unset_or_unreadable_date_is_no_decay(self):
        class Broken:
            portal_type = "Document"

            @property
            def modified(self):
                raise ValueError("unreadable")

        given = (
            Candidate("a", brain("Document", None), 1, 0.03),
            Candidate("b", Broken(), 2, 0.02),
        )
        rows = {row.uid: row for row in hybrid_hook.compute(session(), given).rows}
        assert rows["a"].details["recency"] == 1.0
        assert rows["b"].details["date"] is None

    def test_a_type_that_is_not_a_string_is_no_type(self):
        given = (Candidate("a", brain(None, None), 1, 0.03),)
        (row,) = hybrid_hook.compute(session(), given).rows
        assert row.details["portal_type"] == ""

    def test_off_keeps_the_fused_order(self):
        outcome = hybrid_hook.compute(None, candidates())
        assert outcome.status == hybrid_hook.OFF
        assert outcome.order == tuple(c.uid for c in candidates())
        assert [row.score for row in outcome.rows] == [None] * 4
        assert all(row.details == {} for row in outcome.rows)

    def test_a_non_finite_score_fails_to_the_fused_order(self):
        huge = core.Settings(
            enabled=True, types={"News Item": core.TypeRule(boost=1e308)}
        )
        given = tuple(
            Candidate(c.uid, c.brain, c.fused_rank, 1e10) for c in candidates()
        )
        outcome = hybrid_hook.compute(session(huge), given)
        assert outcome.status == hybrid_hook.FAILED
        assert outcome.reason == "NonFiniteScore"
        assert outcome.order == tuple(c.uid for c in given)
        assert all(row.details == {} and row.score is None for row in outcome.rows)

    @pytest.mark.parametrize(
        ("score", "reason"),
        [(float("nan"), "InvalidCandidates"), ("0.1", "InvalidCandidates")],
    )
    def test_a_bad_fused_score_fails(self, score, reason):
        given = (Candidate("a", brain("Document", None), 1, score),)
        outcome = hybrid_hook.compute(session(), given)
        assert (outcome.status, outcome.reason) == (hybrid_hook.FAILED, reason)

    def test_a_host_without_fused_score_fails(self):
        """The hook's candidates carry the fused score; without it nothing is
        guessed from the rank."""
        old = (SimpleNamespace(uid="a", brain=brain("Document", None), fused_rank=1),)
        outcome = hybrid_hook.compute(session(), old)
        assert (outcome.status, outcome.reason) == (
            hybrid_hook.FAILED,
            "AttributeError",
        )
        assert outcome.order == ("a",)

    def test_a_conflict_is_raised(self):
        class Conflicting:
            portal_type = "Document"

            @property
            def modified(self):
                raise ConflictError()

        with pytest.raises(ConflictError):
            hybrid_hook.compute(session(), (Candidate("a", Conflicting(), 1, 0.03),))

    def test_the_candidates_are_read_once(self):
        """A generator is taken as given; the outcome holds every one of it."""
        outcome = hybrid_hook.compute(session(), iter(candidates()))
        assert len(outcome.order) == 4


class TestAdapter:
    def test_it_answers_with_the_computed_order(self):
        hook = hybrid_hook.HybridReranker(session())
        answer = hook.rerank(SimpleNamespace(text="q"), candidates())
        assert isinstance(answer, tuple)
        assert answer == hybrid_hook.compute(session(), candidates()).order

    def test_it_reads_only_what_it_is_given(self):
        """The hook takes the brains it was given, and needs no site,
        no request and no catalog."""
        with hybrid_hook.pinned(session()):
            hook = hybrid_hook.hybrid_reranker(None, None)
        given = candidates()[:2]
        assert set(hook.rerank(SimpleNamespace(text="q"), given)) == {
            "old-page",
            "old-news",
        }

    def test_a_failure_raises_so_that_the_host_keeps_and_reports_the_fused_order(
        self,
    ):
        huge = core.Settings(enabled=True, types={"Document": core.TypeRule(1e308)})
        given = tuple(
            Candidate(c.uid, c.brain, c.fused_rank, 1e10) for c in candidates()
        )
        hook = hybrid_hook.HybridReranker(session(huge))
        with pytest.raises(hybrid_hook.RerankFailed) as raised:
            hook.rerank(SimpleNamespace(text="q"), given)
        assert raised.value.reason == "NonFiniteScore"

    def test_a_conflict_passes_through(self):
        class Conflicting:
            @property
            def portal_type(self):
                raise ConflictError()

        hook = hybrid_hook.HybridReranker(session())
        with pytest.raises(ConflictError):
            hook.rerank(
                SimpleNamespace(text="q"), (Candidate("a", Conflicting(), 1, 0.1),)
            )

    def test_a_pinned_session_is_used_for_its_day(self):
        later = date(2027, 6, 1)
        with hybrid_hook.pinned(session(today=later)):
            hook = hybrid_hook.hybrid_reranker(object(), object())
        assert hook.session.today == later

    def test_pinned_off_gives_no_hook(self):
        with hybrid_hook.pinned(None):
            assert hybrid_hook.hybrid_reranker(object(), object()) is None
        off = core.Session(core.Settings(), TODAY)
        with hybrid_hook.pinned(off):
            assert hybrid_hook.hybrid_reranker(object(), object()) is None

    def test_pinning_ends_with_the_block(self):
        with hybrid_hook.pinned(None):
            pass
        assert hybrid_hook._pinned.get() is hybrid_hook._UNSET


class TestTheCheckPageMatchesTheHook:
    """What the check page computes again is the order the host used,
    for the same candidates, settings and day; on failure too."""

    @pytest.mark.parametrize(
        "settings",
        [
            SETTINGS,
            core.Settings(enabled=True, floor=0.5),
            core.Settings(enabled=True, types={"News Item": core.TypeRule(1e308)}),
        ],
        ids=["applied", "floor", "failed"],
    )
    def test_same_order(self, settings):
        given = candidates()
        if settings.types.get("News Item", core.DEFAULT_RULE).boost > 1e300:
            given = tuple(Candidate(c.uid, c.brain, c.fused_rank, 1e10) for c in given)
        s = session(settings)
        with hybrid_hook.pinned(s):
            hook = hybrid_hook.hybrid_reranker(object(), object())
        actual = host_order(hook, given)
        recomputed = hybrid_hook.compute(s, given)
        assert recomputed.order == actual
        if recomputed.status == hybrid_hook.APPLIED:
            assert [row.score for row in recomputed.rows] == [
                r.score
                for r in core.ordered(
                    s.rerank(
                        [hybrid_hook.core_candidate(c) for c in given],
                        channel="content",
                    )
                )
            ]

    def test_same_order_when_off(self):
        given = candidates()
        with hybrid_hook.pinned(None):
            hook = hybrid_hook.hybrid_reranker(object(), object())
        assert hook is None  # the host then keeps the fused order
        assert hybrid_hook.compute(None, given).order == tuple(c.uid for c in given)


class TestRegistry:
    """Without a pinned session the factory reads the settings once per call."""

    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        from c2.search.reranker.interfaces import IRerankerSettings
        from plone.registry.interfaces import IRegistry
        from zope.component import getUtility

        self.registry = getUtility(IRegistry)
        self.proxy = self.registry.forInterface(IRerankerSettings)

    def test_off_by_default(self):
        assert hybrid_hook.hybrid_reranker(object(), object()) is None

    def test_on_gives_a_hook_for_today(self):
        self.proxy.lance_rerank_enabled = True
        hook = hybrid_hook.hybrid_reranker(object(), object())
        assert isinstance(hook, hybrid_hook.HybridReranker)
        assert hook.session.today == core.utc_today()
        assert hook.session.settings.enabled is True

    def test_settings_that_are_not_usable_raise(self):
        """The host then logs the failure and keeps the fused order."""
        self.proxy.lance_rerank_enabled = True
        prefix = "c2.search.reranker.interfaces.IRerankerSettings."
        self.registry.records._values[prefix + "decay_floor"] = 2.0
        with pytest.raises(core.InvalidSettings):
            hybrid_hook.hybrid_reranker(object(), object())


class TestPinning:
    """The pinned session stays in its context: it is reset on errors, and
    another thread (another request) never sees it."""

    def test_reset_after_a_conflict_in_a_nested_pin(self, monkeypatch):
        from concurrent.futures import ThreadPoolExecutor

        monkeypatch.setattr(core, "lance_settings", lambda: core.Settings())
        outer = session()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with hybrid_hook.pinned(outer):
                assert hybrid_hook.current_session() is outer
                assert pool.submit(hybrid_hook.current_session).result() is None
                with pytest.raises(ConflictError), hybrid_hook.pinned(None):
                    assert hybrid_hook.current_session() is None
                    raise ConflictError()
                assert hybrid_hook.current_session() is outer
            assert hybrid_hook.current_session() is None
            assert pool.submit(hybrid_hook.current_session).result() is None
