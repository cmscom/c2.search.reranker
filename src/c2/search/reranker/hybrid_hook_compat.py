"""Imported by a ZCML condition only: it fails with ``ImportError`` unless
collective.lancedb has the post-ranking hook this package's adapter is for
(``IHybridReranker``, with candidates that carry ``fused_score``).

``zcml:condition="installed ..."`` treats only ``ImportError`` as false, so a
host without the hook, or with an older shape of it, loads no registration and
the site still starts.
"""

from c2.search.reranker import hybrid_hook  # noqa: F401
from collective.lancedb.interfaces import IHybridReranker  # noqa: F401
from collective.lancedb.interfaces import RerankCandidate

import dataclasses


try:
    _fields = {f.name for f in dataclasses.fields(RerankCandidate)}
except TypeError as error:
    raise ImportError("the hook's candidate is not a dataclass") from error

if not {"uid", "brain", "fused_rank", "fused_score"} <= _fields:
    raise ImportError("the hook's candidate has no fused_score")
