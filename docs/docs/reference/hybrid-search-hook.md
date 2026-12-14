---
myst:
  html_meta:
    "description": "The reranking core for hybrid search hosts: formula, settings and contract"
    "property=og:description": "The reranking core for hybrid search hosts"
    "property=og:title": "Reranking core for hybrid search hosts"
    "keywords": "Plone, c2.search.reranker, hybrid search, RRF, rerank"
---

# Reranking core for hybrid search hosts

A *search host* is a package that runs a hybrid search (keyword and vector) and
fuses the two ranked lists with Reciprocal Rank Fusion (RRF). A host can call
this package's *core* after the fusion: it gives each hit a new score from its
content type and its modification date, with the type groups this package
already uses for Plone's default search, and returns the parts of that score for
explain output.

## Formula

Two paths compute the same formula with `core.recency`: Plone's default search
with keyword search only (`reranker_enabled`, `rerank_brains`) and the host hook
(`lance_rerank_enabled`). The default search with vector search enabled
(`vector_search_enabled`) keeps its own decay without a floor.

```
score   = base_score × boost(type) × recency
recency = floor + (1 − floor) × 0.5 ^ (age_days / halflife(type))
```

- `boost` and `halflife` come from the four type groups. A type in no group gets
  boost 1.0 and a half-life of 60 days (`DEFAULT_RULE`), as in the default
  search. A boost or half-life of 0 stored by an older release reads as those
  defaults too.
- `floor` is `decay_floor`. At 0 (the default) `recency` is the plain half-life
  decay, so the default search gives exactly the results it gave before; 1 turns
  the date off. It does not apply to the default search with vector search
  enabled.
- The date is the modification date. Without one, `recency` is 1.
- The default search counts the age in fractional days from now. The hook counts
  whole UTC days to `today` (a future date counts as 0), so the order of one
  response does not change with the time of day (rule 7). The two give the same
  score when both the modification date and the time of the search (`now`) are
  at 00:00 UTC; otherwise the default search counts the fraction of a day too
  (for example 1.5 days where the hook counts 1).

## Settings

| Record | Type, default | Meaning |
|---|---|---|
| `lance_rerank_enabled` | Bool, `False` | Turns the host hook on. Separate from `reranker_enabled`. |
| `decay_floor` | Float 0–1, `0.0` | `floor` above, for the default search with keyword search only and for the hook |

Turning the hook on changes the host's order at once: every result decays by
its age, including types in no group (half-life 60 days). Set `decay_floor` and
the half-lives of the groups before turning it on.

While `lance_rerank_enabled` is off, `lance_settings` reads no other record and
returns the defaults (disabled). A site whose registry does not have the record
yet (the upgrade step has not run) reads as disabled too. With the hook on,
`lance_settings` raises `InvalidSettings` for a value that is not usable: a
floor outside 0–1, or a boost or half-life that is not a finite number above 0
(integers too large for a float count as not finite). The default search ignores
an unusable stored floor and uses 0.

## Public API

Import everything from one module, `c2.search.reranker.core` (see its
`__all__`).

| Name | What it is |
|---|---|
| `CORE_API_VERSION` | An integer, now `1`. Raised when a public name or signature changes incompatibly. A caller that does not know the version should not rerank. |
| `Candidate` | One hit: `id`, `parent_uid`, `portal_type`, `modified`, `base_score`, `base_rank`, `channel` |
| `Reranked` | One result: `id`, `score`, `details` |
| `Settings`, `TypeRule`, `DEFAULT_RULE` | The values the core uses |
| `Session(settings, today)` | One response's settings and day. Checks the settings once, when it is made. `session.rerank(candidates, *, channel)` scores one unit; results come back in input order. |
| `rerank(candidates, *, settings, today)` | The same for a single unit, with the channel read from the candidates |
| `rerank_unit(candidates, *, settings, today, rerank=None, reraise=())` | `rerank` plus the result check and the fallback to the base order (rule 5). Returns a `Unit` (`status` `applied`, `failed` or `skipped`, `results` in host order, `reason`). The candidates are copied once to a tuple; the callback gets that tuple, and the check and the fallback use the same copy. |
| `check_result(candidates, results)` | The result check (same ids, once each, finite scores, details as a mapping) |
| `ordered(results)` | The host's order: `(-score, id)` |
| `recency(age_days, halflife, floor)` | The date multiplier, shared with the default search |
| `explain_item(candidate, result, *, rank)` | One explain item |
| `utc_today()` | Today as a UTC calendar day |
| `DETAIL_KEYS`, `CHANNELS` | Names and values of the contract |
| `InvalidSettings`, `InvalidCandidates`, `NonFiniteScore`, `ResultError` | Errors |
| `lance_settings(registry=None)` | Builds `Settings` from the registry (Plone side) |
| `plone_date(value)` | A catalog date as a UTC day; `None` for Plone's "not set" dates (Plone side) |
| `RERAISE` | The errors that must be raised, not swallowed: the database conflict error (Plone side) |

The file `core.py` imports only the standard library. Importing it as
`c2.search.reranker.core` also runs the package's `__init__`, which imports
`zope.i18nmessageid`; neither needs Plone or a search host. The three Plone-side
names are loaded when first used. A host loads its glue only when the core
exists, with a ZCML condition on the module:

```xml
<include
    package=".reranker_glue"
    zcml:condition="installed c2.search.reranker.core"
    />
```

`Candidate.modified` is a `date`; a `datetime` is rounded to its UTC day, and
one without a time zone counts as UTC. `channel` is `"content"`, `"image"` or
`None` (the channel of the call); it names the unit and does not change the
score. `Reranked.details` has the keys in `DETAIL_KEYS` (`portal_type`, `boost`,
`date`, `age_days`, `halflife`, `floor`, `recency`). The values are strings,
numbers or `None`, so `json.dumps` takes them as they are; they are read-only.

## One session per response

```python
from c2.search.reranker import core

try:
    settings = core.lance_settings()
    session = core.Session(settings, core.utc_today()) if settings.enabled else None
except core.RERAISE:
    raise  # the database conflict error: let the request be retried
except Exception:
    session = None  # no reranking in this response; report it (rule 5)

if session is not None:
    for block in blocks:
        try:
            results = session.rerank(block.candidates, channel="content")
        except core.RERAISE:
            raise
        except Exception:
            ...  # only this unit goes back to its base order; report it (rule 5)
```

- Making the session checks the settings once; invalid settings raise
  `InvalidSettings` there, and a `today` that is not a date raises `TypeError`.
  Errors in `RERAISE` are raised again. Treat every other `Exception` from
  reading the settings or making the session the same way: do not rerank
  anything in that response.
- `session.rerank` takes any iterable of candidates and raises
  `InvalidCandidates` or `NonFiniteScore` for that unit alone.
  `rerank_unit(..., reraise=core.RERAISE)` handles one unit this way.
- The session holds no other state: units do not affect each other.
- With settings that are off (`enabled` false, as `lance_settings` returns them
  while the hook is off), `session.rerank` still checks the candidates but keeps
  every `base_score` (empty details), and `rerank_unit` returns the unit as
  `"skipped"` in its base order. A host that does not look at `enabled` still
  keeps its order.

## Contract for hosts

| # | Rule |
|---|---|
| 1 | The host passes only hits that passed authorization. The input ids do not repeat, and the result has the same ids, once each (`check_result`). |
| 2 | The host sorts by `(-score, id)` (`ordered`). |
| 3 | The host sorts by the core's `score` within a unit. The score it shows to users keeps the host's own meaning; explain shows the core's score. |
| 4 | With no hook, or with the hook off, results are exactly as before. |
| 5 | Failures are per unit (one call). On an exception or a failed check, only that unit goes back to the base order and the host reports it its usual way. Errors in `RERAISE` are raised. Invalid settings turn the hook off for the whole response. |
| 6 | Explain gets one entry per unit with `explain_item` values; the host's existing explain values keep their names and meanings. |
| 7 | What one unit reorders does not depend on the page asked for, and `today` is a UTC day, so paging is consistent while data, settings and the day stay the same. |
| 8 | The core imports no host. A host's glue is loaded only when the core is installed. |

## Adapter for collective.lancedb

This package registers the core as the post-ranking hook of
[collective.lancedb](https://github.com/collective/collective.lancedb)'s hybrid
search (`collective.lancedb.interfaces.IHybridReranker`). The registration
(`hybrid_hook.zcml`) is loaded only when collective.lancedb has the hook and its
candidates carry `fused_score`; with an older collective.lancedb, or without it,
nothing is registered and the site starts as before.

- **Where it applies.** The hook is a multi-adapter of the site and the request,
  registered for any site and the browser layer of the hook,
  `c2.search.reranker.interfaces.IHybridHookLayer`. Both profiles install that
  layer; it adds no other view, so the `without-layer` profile keeps Plone's
  search views. A site that installed neither profile does not have the layer:
  this hook is not found there, and any other hook the site has (registered
  for its own layer or for any request) is used as before.
- **Choosing it.** On a site with this package, this hook is more specific than
  a hook registered for any request, and is the one found. It reranks only
  while `lance_rerank_enabled` is on. While it is off, its factory returns
  `None`: collective.lancedb finds no hook and keeps the fused order (no less
  specific hook is looked up). Two add-ons whose hooks are meant for the same
  site cannot both apply: install one of them.
- **What it reranks.** collective.lancedb calls the hook once per hybrid
  ranking, with every hit of the fused ranking (up to 202), before the ranking
  is cut to a page. One unit, channel `content`. Matches that collective.lancedb
  adds after the fused ranking are not reranked.
- **Values.** Each candidate becomes a core `Candidate`: `id` and `parent_uid`
  are the uid, `base_score` is the candidate's `fused_score`, `base_rank` its
  `fused_rank`, `portal_type` and `modified` come from the brain's metadata (an
  unset or unreadable date means no decay). The adapter reads nothing but the
  candidates it is given.
- **Off.** While the setting is off, the adapter's factory returns `None`:
  collective.lancedb finds no hook and keeps its order (rule 4).
- **Upgrade.** A site that installed a profile before version 1003 gets the
  layer from upgrade step 1003, registered for both profiles. Until it is run,
  the hook and the check page are not found on that site.
- **Failures.** One `Session` is made per ranking. Settings that are not usable
  raise `InvalidSettings` from the factory; a failed computation (rule 5) makes
  the hook raise. collective.lancedb then keeps the fused order, logs the error
  type and counts it. `ConflictError` is raised on.
- **Explain.** collective.lancedb's explain (`explain_site_search`, its public
  Python API, beta) shows the place of each result in the fused ranking and
  whether the hook was applied; it does not carry the core's score or details
  (rules 3 and 6 are met by the check page below).

### Check page

`@@hybrid-rerank-explain` on the site root (**Manage portal**, on sites with
the browser layer of the hook) runs a search through collective.lancedb's
`explain_site_search` and shows, for each result,
its place in the answer, its fused rank and score, its new rank and score, and
the details (`DETAIL_KEYS`). The keyword matches after the fused ranking are
not reranked; the first 20 of them are shown. The call explains the whole
answer and is heavy, so the page is for managers, and it searches only when
words are given.

- The search is the one the site's search page makes for the words: Plone's
  search view prepares the query (the words are prepared as for the search
  page, the types that are not searched are left out, inactive content is not
  shown), and collective.lancedb's `hybrid_query` marks it for the hybrid
  ranking when the site's search mode is hybrid. It asks from the site root and
  without the filters a visitor may choose (types, dates, a folder, a sort).
  When the site's search is not hybrid, the search is answered by keywords and
  the page shows no breakdown.
- A search answered by keywords (a fallback) has no fused ranking: the page
  says so and shows no breakdown. A search collective.lancedb cannot explain
  (`NotExplained`, or any other error but a conflict) is shown as such, with
  the error type only.
- The values are for comparing: they change with the embedding model, the
  tokenizer and the LanceDB version.
- Called from a script, without a request, `explain_site_search` does not look
  up the hook: the order is then the fused order, not the one users see.

The page computes the breakdown again: it makes one session, uses it for the
search (the hook takes the pinned session) and for the breakdown, with the same
function the hook uses. The breakdown therefore has the settings and the day of
the search. The page says so, and says when its order is not the order of the
search: when the hook failed and the search kept the fused order, or when the
content changed between the search and the breakdown.

## Profile without the search override

The `default` profile installs a browser layer that replaces Plone's `@@search`,
`@@ajax-search` and `@search` (they rerank only when `reranker_enabled` is on).
A site whose search host registers those names itself installs
**c2.search.reranker: Install without the search override**
(`c2.search.reranker:without-layer`) instead: the settings and the control
panel, and the browser layer of the hook only (it replaces no view).

Install one of the two profiles, not both. The `without-layer` profile starts at
version 1002; the upgrade steps up to 1002 are registered for the `default`
profile only. Every later upgrade step is registered for both profiles.

```{warning}
On a site with the `without-layer` profile, the **Add-ons** screen of Site
Setup shows this add-on as not installed, with an **Install** button, because
it looks at the `default` profile. Do not press it. It applies the `default`
profile: the browser layer of the search override is installed, so `@@search`
and `@search` are replaced, and the registry settings of this add-on are set
back to their defaults (the type groups and values entered on the settings screen are lost).
To upgrade such a site, run the upgrade steps of the `without-layer` profile
(for example on the **Upgrades** tab of `portal_setup` in the ZMI).
```
