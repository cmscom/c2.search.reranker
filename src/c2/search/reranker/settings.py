"""Build the core's ``Settings`` from the registry, and read Plone dates.

This is the Plone side of the core (``c2.search.reranker.core``): a host
adapter reads the settings and ``today`` once per response, turns catalog
metadata into ``Candidate`` values with ``plone_date``, and calls the core.
"""

from c2.search.reranker import core
from datetime import date
from datetime import datetime
from datetime import timezone
from plone.registry.interfaces import IRegistry
from ZODB.POSException import ConflictError
from zope.component import getUtility


PREFIX = "c2.search.reranker.interfaces.IRerankerSettings."

#: Errors that ``core.rerank_unit`` must raise instead of falling back.
RERAISE = (ConflictError,)

# Plone stores "not set" publication dates as a floor (1970 or earlier) and
# "never expires" as a ceiling (year 2499 and later); neither is a real date.
_FLOOR = date(1970, 1, 1)
_CEILING_YEAR = 2499

_MISSING = object()


def lance_settings(registry=None):
    """The settings for the hybrid search hook, checked again on reading.

    While ``lance_rerank_enabled`` is not true, no other record is read and the
    defaults (``core.Settings()``, disabled) are returned: values left in the
    registry do not matter while the hook is off. A site whose registry has no
    ``lance_rerank_enabled`` record yet (the upgrade step has not run) reads as
    disabled too.

    When the hook is on, the type groups are read exactly as the catalog path
    reads them (``reranker.RerankerSettings``) and ``decay_floor`` is the floor.
    Values that are not usable raise ``core.InvalidSettings``: the host then
    turns the hook off for that response.
    """
    from c2.search.reranker.reranker import RerankerSettings

    if registry is None:
        registry = getUtility(IRegistry)
    records = registry.records
    enabled = records.get(PREFIX + "lance_rerank_enabled", _MISSING)
    if enabled is _MISSING or enabled.value is not True:
        return core.Settings()
    floor = records.get(PREFIX + "decay_floor", _MISSING)
    types = {
        portal_type: core.TypeRule(boost=boost, halflife=halflife)
        for portal_type, (boost, halflife) in RerankerSettings(registry)
        .type_map()
        .items()
    }
    return core.Settings(
        enabled=True,
        floor=0.0 if floor is _MISSING else floor.value,
        types=types,
    )


def plone_date(value):
    """A catalog date as a UTC calendar day, or ``None`` when it is not set.

    Takes a Zope ``DateTime``, a ``datetime`` or a ``date``. Plone's floor and
    ceiling dates (used for "not set") and anything else give ``None``.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        day = value.date()
    elif isinstance(value, date):
        day = value
    else:
        try:
            day = value.toZone("UTC").asdatetime().date()
        except (AttributeError, TypeError, ValueError):
            return None
    if day <= _FLOOR or day.year >= _CEILING_YEAR:
        return None
    return day
