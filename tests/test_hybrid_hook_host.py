"""The adapter with collective.lancedb installed: the registration, and the
host's own handling of the hook's answer.

Skipped unless collective.lancedb has the post-ranking hook with candidates
that carry ``fused_score``. The host's search is not run (it needs a LanceDB
table and an embedding model): its hook runner is given fused hits directly.
"""

from c2.search.reranker import core
from c2.search.reranker import hybrid_hook
from c2.search.reranker.interfaces import IRerankerSettings
from DateTime import DateTime
from plone.app.testing import logout
from plone.app.testing import setRoles
from plone.app.testing import TEST_USER_ID
from plone.registry.interfaces import IRegistry
from types import SimpleNamespace
from zope.component import getUtility
from zope.component import queryMultiAdapter
from zope.globalrequest import setRequest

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

    @pytest.mark.parametrize("enabled", [False, True])
    def test_a_hook_of_another_add_on_for_its_layer_wins(self, enabled):
        """Registered for any site and the default layer, this hook gives way
        to one that another add-on registers for its own browser layer."""
        from zope.component import getGlobalSiteManager
        from zope.interface import alsoProvides
        from zope.interface import Interface
        from zope.publisher.interfaces.browser import IDefaultBrowserLayer

        class IOtherLayer(IDefaultBrowserLayer):
            pass

        class Other:
            def __init__(self, site, request):
                pass

            def rerank(self, query, candidates):
                return ()

        self.proxy.lance_rerank_enabled = enabled
        registry = getGlobalSiteManager()
        registry.registerAdapter(Other, (Interface, IOtherLayer), IHybridReranker)
        try:
            alsoProvides(self.request, IOtherLayer)
            hook = queryMultiAdapter((self.portal, self.request), IHybridReranker)
            assert isinstance(hook, Other)
        finally:
            registry.unregisterAdapter(Other, (Interface, IOtherLayer), IHybridReranker)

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
