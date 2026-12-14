"""The check page for the hybrid search hook of collective.lancedb.

``@@hybrid-rerank-explain?SearchableText=...`` (``Manage portal``) runs the
site's search through collective.lancedb's explain, and shows for each result
its place in the answer, its place in the fused ranking and the breakdown of
its new score (``core.DETAIL_KEYS``).

The host's explain does not carry the hook's breakdown. The page makes one
session (the settings and today), pins it for the search so that the hook uses
it, and computes the breakdown again with the same ``hybrid_hook.compute`` from
the fused ranks and scores the explain gives and the brains' metadata.
Registered only when the host has the hook (``hybrid_hook.zcml``).
"""

from c2.search.reranker import core
from c2.search.reranker import hybrid_hook
from Products.Five.browser import BrowserView
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile
from types import SimpleNamespace

import logging


logger = logging.getLogger(__name__)

#: How many of the keyword matches after the fused ranking are shown.
REST_ROWS = 20


def _host_explain(site, query, rerank=True):
    from collective.lancedb.search.explain import explain_site_search

    return explain_site_search(site, query, rerank=rerank)


def _host_hybrid_query(context, query):
    from collective.lancedb.browser.search import hybrid_query

    return hybrid_query(context, query)


class HybridRerankExplainView(BrowserView):
    index = ViewPageTemplateFile("templates/hybrid_rerank_explain.pt")

    #: The host's explain and its marking of the hybrid ranking (replaced in
    #: tests without the host).
    explain_search = staticmethod(_host_explain)
    mark_hybrid = staticmethod(_host_hybrid_query)

    detail_keys = core.DETAIL_KEYS
    note = hybrid_hook.CHECK_PAGE_NOTE

    def __call__(self):
        self.search_text = (self.request.form.get("SearchableText") or "").strip()
        self.result = self.explanation(self.search_text) if self.search_text else None
        return self.index()

    def _session(self):
        """(session, reason): ``None`` when off; ``INVALID`` settings give no
        session and the reason."""
        try:
            settings = core.lance_settings()
        except core.InvalidSettings:
            return None, "InvalidSettings"
        if not settings.enabled:
            return None, None
        return core.Session(settings, core.utc_today()), None

    def _empty(self, explained=None, **values):
        """A result without rows."""
        result = {
            "mode": getattr(explained, "mode", None),
            "fallback_reason": getattr(explained, "fallback_reason", None),
            "refused_reason": getattr(explained, "refused_reason", None),
            "host_status": getattr(explained, "rerank", None),
            "status": None,
            "reason": None,
            "today": self.session.today.isoformat() if self.session else None,
            "matches": True,
            "rows": [],
            "omitted": 0,
            "error": None,
        }
        result.update(values)
        return result

    def search_query(self, text):
        """The catalog query of the site's search page for ``text``: Plone
        prepares it (the words munged, the types that are not searched left
        out, the default sort) and the host marks it for the hybrid ranking
        when that ranking applies (the site's setting, sorted by relevance).
        ``None`` when there is nothing to search for."""
        from Products.CMFPlone.browser.search import Search

        query = Search(self.context, self.request).filter_query({
            "SearchableText": text
        })
        if query is None:
            return None
        return self.mark_hybrid(self.context, query)

    def _explain(self, text, invalid):
        query = self.search_query(text)
        if query is None:
            return None
        if invalid:
            # The hook reads the settings itself and fails the same way.
            return self.explain_search(self.context, query)
        with hybrid_hook.pinned(self.session):
            return self.explain_search(self.context, query)

    def explanation(self, text):
        self.session, invalid = self._session()
        try:
            explained = self._explain(text, invalid)
        except core.RERAISE:
            raise
        except Exception as error:
            # The host could not explain this search (its index did not
            # answer, or its API changed). The type only: a message may carry
            # the words or paths.
            logger.info("search not explained (%s)", type(error).__name__)
            return self._empty(error=type(error).__name__)
        if explained is None:
            return self._empty(mode="none")
        if explained.mode != "hybrid":
            # A keyword answer has no fused ranking: nothing was reranked.
            return self._empty(explained)
        items = list(explained.items)
        fused = sorted(
            (item for item in items if item.part == "fused"),
            key=lambda item: item.fused_rank,
        )
        rest = [item for item in items if item.part != "fused"]
        kept_rest = {id(item) for item in rest[:REST_ROWS]}
        shown = [
            item for item in items if item.part == "fused" or id(item) in kept_rest
        ]
        brains = self._brains([item.uid for item in shown])
        candidates = [
            SimpleNamespace(
                uid=item.uid,
                brain=brains.get(item.uid),
                fused_rank=item.fused_rank,
                fused_score=item.fused_score,
            )
            for item in fused
        ]
        if invalid:
            outcome = hybrid_hook._kept(hybrid_hook.INVALID, tuple(candidates), invalid)
        else:
            outcome = hybrid_hook.compute(self.session, candidates)
        computed = {row.uid: row for row in outcome.rows}
        actual = tuple(item.uid for item in items if item.part == "fused")
        rows = []
        for item in shown:
            brain = brains.get(item.uid)
            row = computed.get(item.uid) if item.part == "fused" else None
            rows.append({
                "final_rank": item.final_rank,
                "uid": item.uid,
                "title": getattr(brain, "Title", "") or item.uid,
                "url": brain.getURL() if brain is not None else "",
                "part": item.part,
                "fused_rank": getattr(item, "fused_rank", None),
                "fused_score": getattr(item, "fused_score", None),
                "rank": row.rank if row is not None else None,
                "score": row.score if row is not None else None,
                "details": dict(row.details) if row is not None else {},
            })
        return self._empty(
            explained,
            status=outcome.status,
            reason=outcome.reason,
            matches=outcome.order == actual,
            rows=rows,
            omitted=len(rest) - len(rest[:REST_ROWS]),
        )

    def _brains(self, uids):
        if not uids:
            return {}
        found = self.context.portal_catalog.searchResults(UID=uids)
        return {brain.UID: brain for brain in found}

    def value(self, value):
        if value is None:
            return "-"
        if isinstance(value, float):
            return f"{value:.6g}"
        return str(value)
