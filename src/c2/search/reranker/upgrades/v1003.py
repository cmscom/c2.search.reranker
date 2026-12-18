"""1002 -> 1003: the browser layer of the search host's hook.

Registers ``IHybridHookLayer`` only, so that a site that installed either
profile keeps the hook of collective.lancedb's hybrid search. The layer of the
search override (``IBrowserLayer``) is not touched: a site with the profile
without the search override does not get it.
"""

from c2.search.reranker import logger
from c2.search.reranker.interfaces import IHybridHookLayer
from plone.browserlayer.utils import register_layer
from plone.browserlayer.utils import registered_layers


LAYER_NAME = "c2.search.reranker.hybrid-hook"


def add_hook_layer(context):
    if IHybridHookLayer not in registered_layers():
        register_layer(IHybridHookLayer, LAYER_NAME)
    logger.info("Added the browser layer of the hybrid search hook")
