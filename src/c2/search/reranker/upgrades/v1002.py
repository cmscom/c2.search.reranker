"""1001 -> 1002: the two settings for the hybrid search hook.

Adds the records ``lance_rerank_enabled`` and ``decay_floor`` with their
defaults. Registering the interface again keeps every value that is already
stored; importing the registry file would reset them.
"""

from c2.search.reranker import logger
from c2.search.reranker.interfaces import IRerankerSettings
from plone.registry.interfaces import IRegistry
from zope.component import getUtility


def add_hook_settings(context):
    registry = getUtility(IRegistry)
    registry.registerInterface(IRerankerSettings)
    logger.info("Added the settings for the hybrid search hook")
