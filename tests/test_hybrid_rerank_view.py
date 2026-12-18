"""The check page for collective.lancedb's hybrid search (``@@hybrid-rerank-explain``).

The search host is not installed here: the page's call to the host's explain is
replaced by ``FakeHost``, which looks up the hook the way the host does (the
adapter's factory, inside the page's pinned session), and answers in the shape
of the host's explanation.
"""

from c2.search.reranker import core
from c2.search.reranker import hybrid_hook
from c2.search.reranker.interfaces import IRerankerSettings
from dataclasses import dataclass
from DateTime import DateTime
from plone.app.testing import setRoles
from plone.app.testing import TEST_USER_ID
from plone.registry.interfaces import IRegistry
from types import SimpleNamespace
from typing import Any
from zope.component import getUtility

import importlib
import importlib.util
import pytest


@dataclass(frozen=True)
class Candidate:
    uid: str
    brain: Any
    fused_rank: int
    fused_score: float
    keyword_rank: int | None = None
    vector_rank: int | None = None


DOCS = (
    # id, type, modified, fused score
    ("old-page", "Document", "2025/06/01 00:00 UTC", 0.0330),
    ("old-news", "News Item", "2024/01/01 00:00 UTC", 0.0325),
    ("fresh-news", "News Item", "2026/12/10 00:00 UTC", 0.0320),
)


def mark_hybrid(context, query):
    """The host's ``hybrid_query`` for a site set to hybrid: a text to search
    for, sorted by relevance."""
    text = query.get("SearchableText")
    if not isinstance(text, str) or not text.strip() or query.get("sort_on"):
        return query
    return {**query, "SearchableText": {"query": text, "lancedb_mode": "hybrid"}}


class FakeHost:
    """The host's explain: runs the hook as the host does, keeps the order."""

    def __init__(self, portal, request, scores=None, rest=("rest-page",)):
        self.portal = portal
        self.request = request
        self.scores = scores or {doc_id: score for doc_id, _, _, score in DOCS}
        self.rest = rest
        self.status = None
        self.order = None
        self.queries = []

    def __call__(self, site, query, rerank=True):
        self.queries.append(dict(query))
        catalog = site.portal_catalog
        text = query.get("SearchableText")
        if not (isinstance(text, dict) and text.get("lancedb_mode") == "hybrid"):
            # As the host: without the marker the index answers by keywords.
            self.status = None
            return SimpleNamespace(
                mode="keyword",
                fallback_reason=None,
                refused_reason=None,
                items=tuple(
                    SimpleNamespace(
                        uid=catalog(id=doc_id)[0].UID,
                        final_rank=rank,
                        part="keyword",
                        fused_rank=None,
                        fused_score=None,
                    )
                    for rank, doc_id in enumerate(self.scores, start=1)
                ),
                rerank=None,
            )
        given = tuple(
            Candidate(
                uid=catalog(id=doc_id)[0].UID,
                brain=catalog(id=doc_id)[0],
                fused_rank=rank,
                fused_score=self.scores[doc_id],
            )
            for rank, doc_id in enumerate(self.scores, start=1)
        )
        fused = tuple(c.uid for c in given)
        try:
            hook = hybrid_hook.hybrid_reranker(site, self.request)
        except Exception:
            hook, self.status, order = None, "error", fused
        else:
            if hook is None:
                self.status, order = "not_registered", fused
            else:
                try:
                    answer = tuple(hook.rerank(SimpleNamespace(text="q"), given))
                except Exception:
                    self.status, order = "error", fused
                else:
                    self.status = "applied"
                    order = answer + tuple(u for u in fused if u not in answer)
        self.order = order
        by_uid = {c.uid: c for c in given}
        items = [
            SimpleNamespace(
                uid=uid,
                final_rank=position,
                part="fused",
                fused_rank=by_uid[uid].fused_rank,
                fused_score=by_uid[uid].fused_score,
            )
            for position, uid in enumerate(order, start=1)
        ]
        for doc_id in self.rest:
            items.append(
                SimpleNamespace(
                    uid=catalog(id=doc_id)[0].UID,
                    final_rank=len(items) + 1,
                    part="keyword_rest",
                    fused_rank=None,
                    fused_score=None,
                )
            )
        return SimpleNamespace(
            mode="hybrid",
            fallback_reason=None,
            refused_reason=None,
            items=tuple(items),
            rerank=self.status,
        )


class TestCheckPage:
    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]
        self.request = integration["request"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        for doc_id, portal_type, modified, _ in DOCS:
            self.portal.invokeFactory(portal_type, doc_id, title=f"Title {doc_id}")
            obj = self.portal[doc_id]
            obj.setModificationDate(DateTime(modified))
            obj.reindexObject(idxs=["modified"])
        self.portal.invokeFactory("Document", "rest-page", title="Title rest-page")
        self.registry = getUtility(IRegistry)
        self.proxy = self.registry.forInterface(IRerankerSettings)
        self.proxy.group_announcements_content_types = ("News Item",)
        self.proxy.group_announcements_boost = 1.5
        self.proxy.group_announcements_halflife = 30

    def view(self, host):
        from c2.search.reranker.browser.hybrid_rerank_explain import (
            HybridRerankExplainView,
        )

        view = HybridRerankExplainView(self.portal, self.request)
        view.explain_search = host
        view.mark_hybrid = mark_hybrid
        return view

    def uid(self, doc_id):
        return self.portal.portal_catalog(id=doc_id)[0].UID

    def test_the_breakdown_is_the_order_the_hook_gave(self):
        self.proxy.lance_rerank_enabled = True
        host = FakeHost(self.portal, self.request)
        result = self.view(host).explanation("words")
        (query,) = host.queries
        # The search page's query: Plone's munged words, marked for hybrid
        assert query["SearchableText"] == {"query": "words*", "lancedb_mode": "hybrid"}
        assert "Document" in query["portal_type"]
        assert query["show_inactive"] is False
        assert host.status == "applied"
        assert result["status"] == hybrid_hook.APPLIED
        assert result["host_status"] == "applied"
        assert result["matches"] is True
        fused = [row for row in result["rows"] if row["part"] == "fused"]
        assert [row["uid"] for row in fused] == list(host.order)
        assert [row["rank"] for row in fused] == [1, 2, 3]
        assert [row["final_rank"] for row in fused] == [1, 2, 3]
        assert fused[0]["uid"] == self.uid("fresh-news")
        for row in fused:
            assert tuple(row["details"]) == core.DETAIL_KEYS
            assert row["title"].startswith("Title ")
        rest = result["rows"][-1]
        assert (rest["part"], rest["rank"], rest["details"]) == (
            "keyword_rest",
            None,
            {},
        )

    def test_the_search_and_the_breakdown_use_the_same_day(self):
        """The page makes one session and pins it for the host's search."""
        self.proxy.lance_rerank_enabled = True
        seen = []

        class Spy(FakeHost):
            def __call__(self, site, query, rerank=True):
                seen.append(hybrid_hook.hybrid_reranker(site, None).session)
                return super().__call__(site, query, rerank)

        view = self.view(Spy(self.portal, self.request))
        result = view.explanation("words")
        assert seen[0] is view.session
        assert result["today"] == view.session.today.isoformat()

    def test_off(self):
        host = FakeHost(self.portal, self.request)
        result = self.view(host).explanation("words")
        assert host.status == "not_registered"
        assert result["status"] == hybrid_hook.OFF
        assert result["matches"] is True
        assert all(
            row["rank"] is None or row["part"] == "fused" for row in result["rows"]
        )

    def test_a_failure_keeps_the_fused_order_on_both_sides(self):
        self.proxy.lance_rerank_enabled = True
        self.proxy.group_announcements_boost = 1e308
        scores = {doc_id: 1e10 for doc_id, _, _, _ in DOCS}
        host = FakeHost(self.portal, self.request, scores=scores)
        result = self.view(host).explanation("words")
        assert host.status == "error"
        assert result["status"] == hybrid_hook.FAILED
        assert result["reason"] == "NonFiniteScore"
        assert result["matches"] is True
        fused = [row["uid"] for row in result["rows"] if row["part"] == "fused"]
        assert fused == [self.uid(doc_id) for doc_id, _, _, _ in DOCS]

    def test_settings_that_are_not_usable(self):
        self.proxy.lance_rerank_enabled = True
        prefix = "c2.search.reranker.interfaces.IRerankerSettings."
        self.registry.records._values[prefix + "decay_floor"] = 2.0
        host = FakeHost(self.portal, self.request)
        result = self.view(host).explanation("words")
        assert host.status == "error"
        assert result["status"] == hybrid_hook.INVALID
        assert result["reason"] == "InvalidSettings"
        assert result["matches"] is True

    def test_a_different_order_is_shown(self):
        """When the host's order is not the recomputed one, the page says so."""
        self.proxy.lance_rerank_enabled = True

        class Reversed(FakeHost):
            def __call__(self, site, query, rerank=True):
                result = super().__call__(site, query, rerank)
                fused = [i for i in result.items if i.part == "fused"][::-1]
                for position, item in enumerate(fused, start=1):
                    item.final_rank = position
                result.items = tuple(fused)
                return result

        result = self.view(Reversed(self.portal, self.request, rest=())).explanation(
            "words"
        )
        assert result["matches"] is False

    def test_the_page_tells_how_the_values_are_made(self):
        self.proxy.lance_rerank_enabled = True
        self.request.form["SearchableText"] = "words"
        html = self.view(FakeHost(self.portal, self.request))()
        assert hybrid_hook.CHECK_PAGE_NOTE in html
        assert "computed again" in hybrid_hook.CHECK_PAGE_NOTE
        assert "differ from the actual order" in hybrid_hook.CHECK_PAGE_NOTE
        for key in core.DETAIL_KEYS:
            assert key in html
        assert "Title fresh-news" in html

    def test_no_words_no_search(self):
        host = FakeHost(self.portal, self.request)
        html = self.view(host)()
        assert host.queries == []
        assert 'name="SearchableText"' in html

    @pytest.mark.parametrize(
        "error", [ValueError("not explained"), TypeError("changed signature")]
    )
    def test_a_search_the_host_cannot_explain(self, error):
        def host(site, query, rerank=True):
            raise error

        self.request.form["SearchableText"] = "words"
        view = self.view(host)
        html = view()
        assert view.result["error"] == type(error).__name__
        assert view.result["rows"] == []
        assert f"This search cannot be explained ({type(error).__name__})" in html
        assert str(error) not in html

    def test_a_conflict_in_the_host_is_raised(self):
        from ZODB.POSException import ConflictError

        def host(site, query, rerank=True):
            raise ConflictError()

        with pytest.raises(ConflictError):
            self.view(host).explanation("words")

    def test_a_keyword_answer_has_no_breakdown(self):
        self.proxy.lance_rerank_enabled = True

        def host(site, query, rerank=True):
            return SimpleNamespace(
                mode="keyword",
                fallback_reason="vector_unavailable",
                refused_reason=None,
                items=(
                    SimpleNamespace(
                        uid=self.uid("old-page"),
                        final_rank=1,
                        part="keyword",
                        fused_rank=None,
                        fused_score=None,
                    ),
                ),
                rerank=None,
            )

        self.request.form["SearchableText"] = "words"
        view = self.view(host)
        html = view()
        assert view.result["rows"] == []
        assert view.result["status"] is None
        assert "answered by keywords" in html
        assert "vector_unavailable" in html
        assert "<table" not in html

    def test_only_the_head_of_the_keyword_matches_after_the_fused_ranking(self):
        self.proxy.lance_rerank_enabled = True
        rest = tuple(f"rest-{n}" for n in range(25))
        for doc_id in rest:
            self.portal.invokeFactory("Document", doc_id, title=doc_id)
        host = FakeHost(self.portal, self.request, rest=rest)
        result = self.view(host).explanation("words")
        parts = [row["part"] for row in result["rows"]]
        assert parts.count("fused") == 3
        assert parts.count("keyword_rest") == 20
        assert result["omitted"] == 5
        self.request.form["SearchableText"] = "words"
        assert "5 more keyword matches" in self.view(host)()

    def test_a_query_the_host_does_not_mark_is_answered_by_keywords(self):
        """A site whose search is not hybrid (or sorted by date): the page
        asks as the search page does and shows no breakdown."""
        self.proxy.lance_rerank_enabled = True
        host = FakeHost(self.portal, self.request)
        view = self.view(host)
        view.mark_hybrid = lambda context, query: query
        result = view.explanation("words")
        assert host.queries[0]["SearchableText"] == "words*"
        assert result["mode"] == "keyword"
        assert result["rows"] == []

    def test_the_note_tells_which_search_is_explained(self):
        assert "the site's search page makes" in hybrid_hook.CHECK_PAGE_NOTE
        assert "without the filters a visitor" in hybrid_hook.CHECK_PAGE_NOTE


@pytest.mark.skipif(
    importlib.util.find_spec("collective.lancedb") is not None,
    reason="the search host is installed",
)
def test_the_glue_loads_only_with_the_hook_interface():
    with pytest.raises(ImportError):
        importlib.import_module("c2.search.reranker.hybrid_hook_compat")
