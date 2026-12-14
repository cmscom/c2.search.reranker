"""The adapter with collective.lancedb installed: the registration, and the
host's own handling of the hook's answer.

Skipped unless collective.lancedb has the post-ranking hook with candidates
that carry ``fused_score``. The host's search is not run (it needs a LanceDB
table and an embedding model): its hook runner is given fused hits directly.
"""

from c2.search.reranker import core
from c2.search.reranker import hybrid_hook
from c2.search.reranker.interfaces import IHybridHookLayer
from c2.search.reranker.interfaces import IRerankerSettings
from DateTime import DateTime
from plone.app.testing import logout
from plone.app.testing import setRoles
from plone.app.testing import TEST_USER_ID
from plone.registry.interfaces import IRegistry
from types import SimpleNamespace
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from zope.component import getGlobalSiteManager
from zope.component import getUtility
from zope.component import queryMultiAdapter
from zope.globalrequest import setRequest
from zope.interface import alsoProvides
from zope.interface import Interface
from zope.publisher.interfaces.browser import IDefaultBrowserLayer

import importlib
import os
import pytest


#: Set by the tox environment that installs the search host: there, these
#: tests must run, and a host whose hook this package does not load fails them.
REQUIRE_ENV = "REQUIRE_SEARCH_HOST"

try:
    importlib.import_module("c2.search.reranker.hybrid_hook_compat")
except ImportError as error:
    if os.environ.get(REQUIRE_ENV) == "1":
        raise RuntimeError(
            f"{REQUIRE_ENV}=1 but the adapter for the search host is not loaded"
        ) from error
    pytest.skip(
        "collective.lancedb with the hybrid post-ranking hook is not installed",
        allow_module_level=True,
    )

from collective.lancedb.interfaces import IHybridReranker  # noqa: E402
from collective.lancedb.search.rerank import reranker_for  # noqa: E402
from collective.lancedb.vector.hybrid import FusedHit  # noqa: E402
from collective.lancedb.vector.rerank import APPLIED  # noqa: E402
from collective.lancedb.vector.rerank import ERROR  # noqa: E402
from collective.lancedb.vector.rerank import NOT_REGISTERED  # noqa: E402
from zExceptions import Unauthorized  # noqa: E402


DOCS = (
    ("old-page", "Document", "2025/06/01 00:00 UTC", 0.0330),
    ("old-news", "News Item", "2024/01/01 00:00 UTC", 0.0325),
    ("fresh-news", "News Item", "2026/12/10 00:00 UTC", 0.0320),
)


class TestWithTheHost:
    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]
        self.request = integration["request"]
        # The layer the publisher gives a request of a site that installed a
        # profile of this package (a test request does not get it by itself).
        alsoProvides(self.request, IHybridHookLayer)
        setRequest(self.request)
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        for doc_id, portal_type, modified, _ in DOCS:
            self.portal.invokeFactory(portal_type, doc_id, title=doc_id)
            self.portal[doc_id].setModificationDate(DateTime(modified))
            self.portal[doc_id].reindexObject(idxs=["modified"])
        self.registry = getUtility(IRegistry)
        self.proxy = self.registry.forInterface(IRerankerSettings)
        self.proxy.group_announcements_content_types = ("News Item",)
        self.proxy.group_announcements_boost = 1.5
        self.proxy.group_announcements_halflife = 30
        yield
        setRequest(None)

    def fused(self, scores=None):
        catalog = self.portal.portal_catalog
        return [
            FusedHit(
                hit=SimpleNamespace(
                    uid=catalog(id=doc_id)[0].UID, brain=catalog(id=doc_id)[0]
                ),
                score=(scores or {}).get(doc_id, score),
                keyword_rank=rank,
                vector_rank=None,
            )
            for rank, (doc_id, _, _, score) in enumerate(DOCS, start=1)
        ]

    def test_the_hook_is_registered_and_off_by_default(self):
        assert queryMultiAdapter((self.portal, self.request), IHybridReranker) is None
        self.proxy.lance_rerank_enabled = True
        hook = queryMultiAdapter((self.portal, self.request), IHybridReranker)
        assert isinstance(hook, hybrid_hook.HybridReranker)

    def plain_request(self):
        """A request of a site that did not install this package."""
        from zope.publisher.browser import TestRequest

        return TestRequest()

    @contextmanager
    def other_hook(self, required):
        """A working hook of another add-on, registered for ``required``."""

        class Other:
            def __init__(self, site, request):
                pass

            def rerank(self, query, candidates):
                return ()

        registry = getGlobalSiteManager()
        registry.registerAdapter(Other, required, IHybridReranker)
        try:
            yield Other
        finally:
            registry.unregisterAdapter(Other, required, IHybridReranker)

    def lookup(self, request):
        return queryMultiAdapter((self.portal, request), IHybridReranker)

    @pytest.mark.parametrize("enabled", [False, True])
    def test_a_site_without_this_package_keeps_a_generic_hook(self, enabled):
        self.proxy.lance_rerank_enabled = enabled
        with self.other_hook((Interface, Interface)) as other:
            assert isinstance(self.lookup(self.plain_request()), other)

    @pytest.mark.parametrize("enabled", [False, True])
    def test_a_site_without_this_package_keeps_a_hook_for_its_layer(self, enabled):
        class IOtherLayer(IDefaultBrowserLayer):
            pass

        self.proxy.lance_rerank_enabled = enabled
        request = self.plain_request()
        alsoProvides(request, IOtherLayer)
        with self.other_hook((Interface, IOtherLayer)) as other:
            assert isinstance(self.lookup(request), other)

    def test_a_site_without_this_package_and_without_hooks_has_none(self):
        self.proxy.lance_rerank_enabled = True
        assert self.lookup(self.plain_request()) is None

    def test_a_site_with_this_package_uses_its_hook(self):
        """This package's layer is more specific than a generic hook."""
        self.proxy.lance_rerank_enabled = True
        with self.other_hook((Interface, Interface)):
            assert isinstance(self.lookup(self.request), hybrid_hook.HybridReranker)

    def test_a_site_with_this_package_turned_off_has_no_hook(self):
        """The site chose this package's hook; while it is off, the host keeps
        the fused order (a generic hook is not looked up)."""
        with self.other_hook((Interface, Interface)):
            assert self.lookup(self.request) is None

    def test_the_check_page_is_only_on_sites_with_this_package(self):
        from zope.component import queryMultiAdapter as query

        assert (
            query((self.portal, self.plain_request()), name="hybrid-rerank-explain")
            is None
        )
        assert (
            query((self.portal, self.request), name="hybrid-rerank-explain") is not None
        )

    def test_off_is_no_hook_for_the_host(self):
        answer = reranker_for(self.portal, "q")(self.fused())
        assert answer.status == NOT_REGISTERED

    def test_the_host_takes_the_answer(self):
        self.proxy.lance_rerank_enabled = True
        fused = self.fused()
        answer = reranker_for(self.portal, "q")(fused)
        assert answer.status == APPLIED
        session = core.Session(core.lance_settings(), core.utc_today())
        given = [
            SimpleNamespace(
                uid=item.hit.uid,
                brain=item.hit.brain,
                fused_rank=rank,
                fused_score=item.score,
            )
            for rank, item in enumerate(fused, start=1)
        ]
        assert answer.order == hybrid_hook.compute(session, given).order
        catalog = self.portal.portal_catalog
        assert answer.order[0] == catalog(id="fresh-news")[0].UID

    def test_a_failure_is_the_hosts_error(self):
        self.proxy.lance_rerank_enabled = True
        self.proxy.group_announcements_boost = 1e308
        scores = {doc_id: 1e10 for doc_id, _, _, _ in DOCS}
        assert reranker_for(self.portal, "q")(self.fused(scores)).status == ERROR

    def test_settings_that_are_not_usable_are_the_hosts_error(self):
        self.proxy.lance_rerank_enabled = True
        prefix = "c2.search.reranker.interfaces.IRerankerSettings."
        self.registry.records._values[prefix + "decay_floor"] = 2.0
        assert reranker_for(self.portal, "q")(self.fused()).status == ERROR

    def test_the_check_page_needs_manage_portal(self):
        view = self.portal.restrictedTraverse("@@hybrid-rerank-explain")
        assert view is not None
        logout()
        with pytest.raises(Unauthorized):
            self.portal.restrictedTraverse("@@hybrid-rerank-explain")


def test_the_host_runner_with_202_candidates(monkeypatch):
    """The most the host gives: one call, every uid kept; a conflict is raised
    and leaves the host's guard down."""
    from collective.lancedb.search import rerank as runner
    from datetime import date
    from ZODB.POSException import ConflictError

    adapter = hybrid_hook.HybridReranker(
        core.Session(core.Settings(enabled=True, floor=1), date(2026, 12, 14))
    )
    calls = []
    real = adapter.rerank

    def rerank(query, candidates):
        calls.append(len(candidates))
        return real(query, candidates)

    monkeypatch.setattr(adapter, "rerank", rerank)
    monkeypatch.setattr(runner, "getRequest", lambda: object())
    monkeypatch.setattr(runner, "queryMultiAdapter", lambda *args: adapter)
    fused = [
        FusedHit(
            hit=SimpleNamespace(
                uid=f"{i:03d}",
                brain=SimpleNamespace(portal_type="Document", modified=None),
            ),
            score=1 / (i + 1),
            keyword_rank=i + 1,
            vector_rank=None,
        )
        for i in range(202)
    ]
    answer = runner.reranker_for(object(), "words")(fused)
    assert answer.status == APPLIED
    assert answer.order == tuple(f"{i:03d}" for i in range(202))
    assert calls == [202]

    def conflict(*args):
        raise ConflictError()

    monkeypatch.setattr(adapter, "rerank", conflict)
    with pytest.raises(ConflictError):
        runner.reranker_for(object(), "words")(fused)
    assert not runner.running()


# The check page through the host's real search ----------------------------------
#
# The host's index, explain, hybrid ranking and hook runner are the real ones.
# Only its storage and its model are fakes (as the host's own tests do): the
# backend is collective.lancedb's FakeBackend behind its search entrance, and
# the documents are embedded with its FakeEmbeddingProvider. Nothing is fetched.

BODIES = {
    # name: (body, modified); the words "search" find all four by vector, and
    # the keyword side finds "kw" and "mid"
    "kw": ("apples", "2020/01/01 00:00 UTC"),
    "near": ("search search", "2019/01/01 00:00 UTC"),
    "mid": ("search results", "2026/12/10 00:00 UTC"),
    "far": ("search pears plums", "2026/12/12 00:00 UTC"),
}


@dataclass
class _Freshness:
    state: str = "fresh"


@dataclass
class _Handle:
    backend: Any
    table: Any
    site_id: str
    freshness: _Freshness = field(default_factory=_Freshness)


class HybridSite:
    """A site whose SearchableText is the host's index, set to hybrid search,
    with four documents written and embedded."""

    def __init__(self, portal, monkeypatch):
        from collective.lancedb.backend.fake import FakeBackend
        from collective.lancedb.catalog import build_store
        from collective.lancedb.catalog import gate
        from collective.lancedb.catalog.build_state import Marker
        from collective.lancedb.catalog.build_state import READY
        from collective.lancedb.catalog.index import LanceTextIndex
        from collective.lancedb.embedding.fake import FakeEmbeddingProvider
        from collective.lancedb.embedding.models import DEFAULT_MODEL
        from collective.lancedb.embedding.provider import THREADS_ENV
        from collective.lancedb.interfaces import ILanceDBSettings
        from collective.lancedb.site import active_table
        from collective.lancedb.site import site_id_of
        from collective.lancedb.vector import service
        from collective.lancedb.vector import vectorize
        from collective.lancedb.vector.state import ensure_record

        self.portal = portal
        self.catalog = portal.portal_catalog
        self.backend = FakeBackend()
        self.table = active_table(portal)
        self.site_id = site_id_of(portal)
        monkeypatch.setattr(
            gate,
            "_open_for_search",
            lambda site: _Handle(self.backend, active_table(site), site_id_of(site)),
        )
        registry = getUtility(IRegistry)
        registry.registerInterface(ILanceDBSettings, prefix="collective.lancedb")
        if self.catalog.Indexes["SearchableText"].meta_type != "LanceTextIndex":
            self.catalog.delIndex("SearchableText")
            self.catalog.addIndex("SearchableText", LanceTextIndex("SearchableText"))
        from collective.lancedb.indexing.outbox import ensure_outbox

        # What the host's install does: its outbox holds the body versions.
        ensure_outbox(portal)
        build_store.save(portal, Marker(READY, table_created=True))
        self.backend.ensure_table(self.table)
        ensure_record(portal)

        def model():
            return FakeEmbeddingProvider(
                model_id=DEFAULT_MODEL, dimension=384, max_tokens=512, prefix_tokens=5
            )

        writer, searcher = model(), model()
        monkeypatch.setattr(vectorize, "fastembed_available", lambda: True)
        monkeypatch.setattr(vectorize, "shared_provider", lambda *a, **kw: writer)
        monkeypatch.setattr(service, "shared_provider", lambda *a, **kw: searcher)
        monkeypatch.setenv(THREADS_ENV, "2")
        registry["collective.lancedb.vector_enabled"] = True
        registry["collective.lancedb.site_search_mode"] = "hybrid"
        self.now = 1000.0
        self.uids = {}

    def add(self, bodies):
        from collective.lancedb.backend.records import DocumentRecord
        from collective.lancedb.backend.records import FilterColumns
        from collective.lancedb.backend.records import WriteBatch
        from collective.lancedb.indexing.outbox import get_outbox
        from collective.lancedb.indexing.versions import BODY_CONTRACT
        from collective.lancedb.indexing.versions import new_body_version
        from collective.lancedb.vector import vectorize
        from datetime import datetime
        from datetime import UTC
        from Products.CMFCore.indexing import processQueue

        workflow = self.portal.portal_workflow
        workflow.setDefaultChain("simple_publication_workflow")
        for name, (_, modified) in bodies.items():
            self.portal.invokeFactory("Document", name, title=name)
            doc = self.portal[name]
            workflow.doActionFor(doc, "publish")
            doc.setModificationDate(DateTime(modified))
            doc.reindexObject(idxs=["modified"])
            self.uids[name] = doc.UID()
        processQueue()
        versions = get_outbox(self.portal).body_versions
        records = []
        for name, (body, _) in bodies.items():
            uid = self.uids[name]
            if versions.get(uid) is None:
                versions[uid] = new_body_version()
            records.append(
                DocumentRecord(
                    self.site_id,
                    uid,
                    f"{1:016x}",
                    "t",
                    None,
                    body,
                    FilterColumns(("Anonymous",), None, None),
                    body_version=int(versions[uid]),
                    body_contract=BODY_CONTRACT,
                )
            )
        batch = WriteBatch(upserts=tuple(records), indexed_at=datetime.now(UTC))
        result = self.backend.apply(self.table, batch)
        vectorize.after_apply(self.portal, self.backend, batch, result)

    def embed(self):
        from collective.lancedb.vector import vectorize
        from collective.lancedb.vector.state import state_of

        @contextmanager
        def keepalive():
            yield SimpleNamespace(may_continue=lambda: True)

        for _ in range(50):
            self.now += 1.0
            vectorize.tick(
                self.portal,
                self.backend,
                now=self.now,
                clock=lambda: 0.0,
                lease_ok=lambda: True,
                keepalive=keepalive,
            )
            state = state_of(self.portal)
            if state is not None and state.state == "ready":
                return
        raise AssertionError("the documents were not embedded")

    def match(self, *names):
        self.backend.script_matches(self.table, tuple(self.uids[n] for n in names))


class TestTheCheckPageWithTheHostsSearch:
    @pytest.fixture(autouse=True)
    def _setup(self, integration, monkeypatch):
        from collective.lancedb.config import Role
        from collective.lancedb.config import Settings
        from collective.lancedb.config import use_settings
        from collective.lancedb.declare import collected
        from pathlib import Path
        from tempfile import gettempdir

        self.portal = integration["portal"]
        self.request = integration["request"]
        alsoProvides(self.request, IHybridHookLayer)
        setRequest(self.request)
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        writer = Settings(role=Role.WRITER, uri=None, client_home=Path(gettempdir()))
        with use_settings(writer), collected():
            self.site = HybridSite(self.portal, monkeypatch)
            self.site.add(BODIES)
            self.site.embed()
            self.site.match("kw", "mid")
            self.proxy = getUtility(IRegistry).forInterface(IRerankerSettings)
            yield
        setRequest(None)

    def explanation(self, text="search"):
        from c2.search.reranker.browser.hybrid_rerank_explain import (
            HybridRerankExplainView,
        )

        view = HybridRerankExplainView(self.portal, self.request)
        return view, view.explanation(text)

    def search_order(self, view):
        """The order of the host's own explain, with the page's session."""
        from collective.lancedb.search.explain import explain_site_search

        with hybrid_hook.pinned(view.session):
            explained = explain_site_search(self.portal, view.search_query("search"))
        assert explained.mode == "hybrid"
        return explained

    def fused(self, result):
        return [row for row in result["rows"] if row["part"] == "fused"]

    def test_on(self):
        self.proxy.lance_rerank_enabled = True
        self.proxy.decay_floor = 0.5
        view, result = self.explanation()
        assert result["mode"] == "hybrid"
        assert result["host_status"] == APPLIED
        assert result["status"] == hybrid_hook.APPLIED
        assert result["matches"] is True
        fused = self.fused(result)
        assert len(fused) >= 2
        explained = self.search_order(view)
        assert [row["uid"] for row in fused] == [
            item.uid for item in explained.items if item.part == "fused"
        ]
        # The fused order changed: the new documents rose
        assert [row["rank"] for row in fused] == list(range(1, len(fused) + 1))
        assert [row["fused_rank"] for row in fused] != [row["rank"] for row in fused]
        for row in fused:
            assert tuple(row["details"]) == core.DETAIL_KEYS
            assert row["details"]["floor"] == 0.5
        given = [
            SimpleNamespace(
                uid=row["uid"],
                brain=self.portal.portal_catalog(UID=row["uid"])[0],
                fused_rank=row["fused_rank"],
                fused_score=row["fused_score"],
            )
            for row in sorted(fused, key=lambda row: row["fused_rank"])
        ]
        again = {r.uid: r.score for r in hybrid_hook.compute(view.session, given).rows}
        assert {row["uid"]: row["score"] for row in fused} == again
        assert all(
            row["details"] == {} and row["rank"] is None
            for row in result["rows"]
            if row["part"] != "fused"
        )

    def test_off(self):
        _, result = self.explanation()
        assert result["mode"] == "hybrid"
        assert result["host_status"] == NOT_REGISTERED
        assert result["status"] == hybrid_hook.OFF
        assert result["matches"] is True
        fused = self.fused(result)
        assert [row["fused_rank"] for row in fused] == list(range(1, len(fused) + 1))
        assert all(row["details"] == {} for row in fused)

    def test_a_failure_keeps_the_fused_order(self, monkeypatch):
        self.proxy.lance_rerank_enabled = True

        def broken(self, candidates, *, channel):
            raise ValueError("broken")

        monkeypatch.setattr(core.Session, "rerank", broken)
        _, result = self.explanation()
        assert result["host_status"] == ERROR
        assert result["status"] == hybrid_hook.FAILED
        assert result["reason"] == "ValueError"
        assert result["matches"] is True
        fused = self.fused(result)
        assert [row["final_rank"] for row in fused] == [
            row["fused_rank"] for row in fused
        ]

    def test_the_keyword_rest(self):
        """More keyword matches than the host fuses: the ones after are shown
        after the fused rows, without a new rank, and the page stops at its
        limit."""
        from c2.search.reranker.browser.hybrid_rerank_explain import REST_ROWS

        extra = {f"x{i:03d}": ("apples", "2018/01/01 00:00 UTC") for i in range(110)}
        self.site.add(extra)
        self.site.match("kw", "mid", *extra)
        self.proxy.lance_rerank_enabled = True
        view, result = self.explanation()
        assert result["mode"] == "hybrid"
        assert result["matches"] is True
        fused = self.fused(result)
        rest = [row for row in result["rows"] if row["part"] == "keyword_rest"]
        assert fused and rest
        assert result["rows"] == fused + rest
        assert len(rest) <= REST_ROWS
        assert result["omitted"] == len(self.search_order(view).items) - len(
            result["rows"]
        )
        assert all(row["rank"] is None and row["details"] == {} for row in rest)
        assert [row["final_rank"] for row in rest] == list(
            range(len(fused) + 1, len(fused) + len(rest) + 1)
        )
