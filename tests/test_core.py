"""Tests for the host-independent core (``c2.search.reranker.core``).

The core takes plain values only, so these tests need no Plone site and no
search host.
"""

from datetime import date
from datetime import datetime
from datetime import timedelta
from datetime import timezone

import ast
import copy
import json
import math
import pathlib
import pickle
import pytest
import subprocess
import sys


TODAY = date(2026, 12, 7)
HUGE = 10**400  # math.isfinite raises OverflowError for this


def core():
    from c2.search.reranker import core

    return core


def cand(id_, *, portal_type="Document", modified=None, score=0.03, rank=1, **kw):
    return core().Candidate(
        id=id_,
        parent_uid=kw.pop("parent_uid", id_),
        portal_type=portal_type,
        modified=modified,
        base_score=score,
        base_rank=rank,
        **kw,
    )


def settings(types=None, **kw):
    values = {"enabled": True, "floor": 0.0}
    values.update(kw)
    return core().Settings(types=types or {}, **values)


def rule(boost=1.0, halflife=60):
    return core().TypeRule(boost=boost, halflife=halflife)


def R(id_, score, details=None):
    return core().Reranked(
        id=id_, score=score, details={} if details is None else details
    )


# --- import without a host ------------------------------------------------------------

CORE_FILE = (
    pathlib.Path(__file__).parent.parent
    / "src"
    / "c2"
    / "search"
    / "reranker"
    / "core.py"
)


def test_core_imports_only_the_standard_library():
    tree = ast.parse(CORE_FILE.read_text())
    names = set()
    for node in tree.body:  # module level only; __getattr__ loads the Plone side
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module.split(".")[0])
    stdlib = {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "math",
        "types",
        "typing",
    }
    assert names <= stdlib, names - stdlib


def test_core_file_loads_on_its_own():
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('core', {str(CORE_FILE)!r})\n"
        "m = importlib.util.module_from_spec(spec); sys.modules['core'] = m\n"
        "spec.loader.exec_module(m)\n"
        "c = m.Candidate('a', 'a', 'Document', None, 0.1, 1)\n"
        "s = m.Session(m.Settings(enabled=True), m.utc_today())\n"
        "print(s.rerank([c], channel='content')[0].score)\n"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-S", "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert float(out.stdout) == pytest.approx(0.1)


def test_the_api_has_a_version():
    assert core().CORE_API_VERSION == 1


def test_the_public_names():
    c = core()
    for name in (
        "CORE_API_VERSION",
        "CHANNELS",
        "DETAIL_KEYS",
        "DEFAULT_RULE",
        "Candidate",
        "Reranked",
        "Settings",
        "TypeRule",
        "Session",
        "Unit",
        "rerank",
        "rerank_unit",
        "check_result",
        "ordered",
        "recency",
        "utc_today",
        "explain_item",
        "InvalidSettings",
        "InvalidCandidates",
        "NonFiniteScore",
        "ResultError",
        "lance_settings",
        "plone_date",
        "RERAISE",
    ):
        assert name in c.__all__, name
        assert getattr(c, name) is not None, name


def test_plone_side_names_are_loaded_lazily():
    from c2.search.reranker import settings as plone_side

    c = core()
    assert c.lance_settings is plone_side.lance_settings
    assert c.plone_date is plone_side.plone_date
    assert c.RERAISE is plone_side.RERAISE
    with pytest.raises(AttributeError):
        c.no_such_name  # noqa: B018


def test_a_host_can_check_for_the_core_in_zcml():
    from zope.configuration.config import ConfigurationContext
    from zope.configuration.xmlconfig import ConfigurationHandler

    handler = ConfigurationHandler(ConfigurationContext(), testing=True)
    assert handler.evaluateCondition("installed c2.search.reranker.core")


# --- the formula ----------------------------------------------------------------------


def test_recency():
    c = core()
    assert c.recency(0, 60, 0.0) == 1.0
    assert c.recency(60, 60, 0.0) == 0.5
    assert c.recency(120, 60, 0.0) == 0.25
    assert c.recency(60, 60, 0.8) == pytest.approx(0.9)
    assert c.recency(10**6, 60, 0.8) == pytest.approx(0.8)
    assert c.recency(60, 60, 1.0) == 1.0


def test_a_floor_of_zero_is_the_plain_half_life():
    """The default floor gives exactly the plain half-life decay."""
    for age in (0, 1, 7, 59.5, 365):
        for halflife in (1, 30, 60, 365):
            assert core().recency(age, halflife, 0.0) == math.pow(0.5, age / halflife)


def test_score_is_base_times_boost_times_recency():
    s = settings({"News Item": rule(1.2, 30)}, floor=0.5)
    c = cand("a", portal_type="News Item", modified=TODAY - timedelta(days=30))
    (r,) = core().rerank([c], settings=s, today=TODAY)
    assert r.details["recency"] == pytest.approx(0.5 + 0.5 * 0.5)
    assert r.score == pytest.approx(0.03 * 1.2 * 0.75)


def test_a_type_in_no_group_gets_the_default_rule():
    """Boost 1.0 and a half-life of 60 days, as in the catalog path."""
    c = core()
    assert (c.DEFAULT_RULE.boost, c.DEFAULT_RULE.halflife) == (1.0, 60)
    (r,) = c.rerank(
        [cand("a", portal_type="Unknown", modified=TODAY - timedelta(days=60))],
        settings=settings(),
        today=TODAY,
    )
    assert r.details["boost"] == 1.0
    assert r.details["halflife"] == 60
    assert r.details["recency"] == 0.5
    assert r.score == pytest.approx(0.015)


def test_turning_the_hook_on_changes_scores_by_the_default_decay():
    """With the defaults, an old item in no group still decays (half-life 60)."""
    new = cand("new", modified=TODAY, score=0.02, rank=2)
    old = cand("old", modified=TODAY - timedelta(days=120), score=0.03, rank=1)
    results = core().rerank([old, new], settings=settings(), today=TODAY)
    assert [r.id for r in core().ordered(results)] == ["new", "old"]


def test_no_date_means_no_decay():
    (r,) = core().rerank([cand("a")], settings=settings(), today=TODAY)
    assert r.details["recency"] == 1.0
    assert r.details["date"] is None
    assert r.details["age_days"] is None


def test_a_future_date_counts_as_today():
    (r,) = core().rerank(
        [cand("a", modified=TODAY + timedelta(days=3))],
        settings=settings(),
        today=TODAY,
    )
    assert r.details["age_days"] == 0
    assert r.details["recency"] == 1.0


def test_ages_are_whole_utc_days():
    tokyo = timezone(timedelta(hours=9))
    # 2026-12-07 08:00 in Tokyo is 2026-12-06 23:00 UTC
    modified = datetime(2026, 12, 7, 8, 0, tzinfo=tokyo)
    (r,) = core().rerank(
        [cand("a", modified=modified)], settings=settings(), today=TODAY
    )
    assert r.details["date"] == "2026-12-06"
    assert r.details["age_days"] == 1


def test_naive_datetimes_are_read_as_utc_days():
    late = datetime(2026, 12, 6, 23, 59)
    (r,) = core().rerank(
        [cand("a", modified=late)],
        settings=settings(),
        today=datetime(2026, 12, 7, 0, 1),
    )
    assert r.details["date"] == "2026-12-06"
    assert r.details["age_days"] == 1


def test_the_channel_does_not_change_the_score():
    s = settings({"Image": rule(0.5, 30)})
    c = {"portal_type": "Image", "modified": TODAY - timedelta(days=30)}
    session = core().Session(s, TODAY)
    (content,) = session.rerank([cand("a", **c)], channel="content")
    (image,) = session.rerank([cand("a", **c)], channel="image")
    assert content == image


def test_defaults_leave_scores_unchanged_when_nothing_decays():
    cands = [cand(str(i), score=1 / (60 + i), rank=i) for i in range(1, 6)]
    results = core().rerank(cands, settings=settings(), today=TODAY)
    assert [(r.id, r.score) for r in results] == [(c.id, c.base_score) for c in cands]


def test_results_come_back_in_input_order():
    cands = [cand("b", rank=2), cand("a", rank=1)]
    assert [r.id for r in core().rerank(cands, settings=settings(), today=TODAY)] == [
        "b",
        "a",
    ]


def test_ordered_sorts_by_score_then_id():
    results = [R("b", 0.1), R("a", 0.1), R("c", 0.2)]
    assert [r.id for r in core().ordered(results)] == ["c", "a", "b"]


def test_detail_keys_match_the_details():
    (r,) = core().rerank([cand("a")], settings=settings(), today=TODAY)
    assert tuple(r.details) == core().DETAIL_KEYS


# --- settings ---------------------------------------------------------------------------


def test_default_settings_are_disabled():
    s = core().Settings()
    assert (s.enabled, s.floor, dict(s.types)) == (False, 0.0, {})


@pytest.mark.parametrize(
    "kw",
    [
        {"floor": -0.1},
        {"floor": 1.01},
        {"floor": math.nan},
        {"floor": math.inf},
        {"floor": HUGE},
        {"floor": "0.8"},
        {"floor": None},
        {"floor": True},
        {"enabled": "yes"},
        {"enabled": None},
        {"enabled": 1},
    ],
)
def test_bad_settings_are_refused(kw):
    with pytest.raises(core().InvalidSettings):
        settings(**kw)


@pytest.mark.parametrize(
    "kw",
    [
        {"boost": 0.0},
        {"boost": -1.0},
        {"boost": math.nan},
        {"boost": math.inf},
        {"boost": HUGE},
        {"boost": "1.1"},
        {"boost": None},
        {"halflife": 0},
        {"halflife": -1},
        {"halflife": math.nan},
        {"halflife": math.inf},
        {"halflife": HUGE},
        {"halflife": True},
        {"halflife": "60"},
    ],
)
def test_bad_type_rules_are_refused(kw):
    with pytest.raises(core().InvalidSettings):
        rule(**kw)


def test_boost_has_no_upper_limit():
    assert rule(boost=1e6).boost == 1e6


def test_type_table_must_hold_rules():
    with pytest.raises(core().InvalidSettings):
        settings({"T": (1.0, 60)})


def test_settings_are_read_only():
    s = settings({"T": rule()})
    with pytest.raises(TypeError):
        s.types["U"] = rule()


# --- bad input ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {"score": math.nan},
        {"score": math.inf},
        {"score": -math.inf},
        {"score": HUGE},
        {"score": "0.1"},
        {"score": None},
        {"score": True},
        {"rank": 0},
        {"rank": -1},
        {"rank": 1.0},
        {"rank": True},
        {"modified": "2026-12-01"},
        {"channel": "video"},
        {"parent_uid": None},
        {"portal_type": None},
    ],
)
def test_bad_candidates_are_refused(kw):
    with pytest.raises(core().InvalidCandidates):
        core().rerank([cand("a", **kw)], settings=settings(), today=TODAY)


@pytest.mark.parametrize("id_", ["", 1, None])
def test_bad_ids_are_refused(id_):
    with pytest.raises(core().InvalidCandidates):
        core().rerank([cand(id_)], settings=settings(), today=TODAY)


def test_duplicate_ids_are_refused():
    with pytest.raises(core().InvalidCandidates):
        core().rerank([cand("a"), cand("a", rank=2)], settings=settings(), today=TODAY)


def test_mixed_channels_are_refused():
    with pytest.raises(core().InvalidCandidates):
        core().rerank(
            [cand("a", channel="content"), cand("b", rank=2, channel="image")],
            settings=settings(),
            today=TODAY,
        )


def test_non_candidates_are_refused():
    with pytest.raises(core().InvalidCandidates):
        core().rerank([{"id": "a"}], settings=settings(), today=TODAY)


def test_today_must_be_a_date():
    with pytest.raises(TypeError):
        core().rerank([cand("a")], settings=settings(), today="2026-12-07")


def test_an_overflowing_score_is_an_error():
    s = settings({"T": rule(1e308)})
    with pytest.raises(core().NonFiniteScore):
        core().rerank([cand("a", portal_type="T", score=1e10)], settings=s, today=TODAY)


def test_an_overflow_while_scoring_is_a_non_finite_score():
    """Each value passes its own check, but the product does not fit a float."""
    s = settings({"T": rule(10**308)})
    c = cand("a", portal_type="T", score=10**308, modified=TODAY)
    with pytest.raises(core().NonFiniteScore):
        core().rerank([c], settings=s, today=TODAY)


def test_a_generator_of_candidates_keeps_every_candidate():
    cands = [cand("a"), cand("b", rank=2)]
    session = core().Session(settings(), TODAY)
    assert [r.id for r in session.rerank(iter(cands), channel="content")] == ["a", "b"]
    results = core().rerank(iter(cands), settings=settings(), today=TODAY)
    assert [r.id for r in results] == ["a", "b"]


# --- Session ----------------------------------------------------------------------------


def test_one_session_reranks_several_units():
    s = settings({"T": rule(2.0)})
    session = core().Session(s, TODAY)
    first = session.rerank([cand("a", portal_type="T")], channel="content")
    second = session.rerank([cand("b"), cand("c", rank=2)], channel="content")
    images = session.rerank([cand("i")], channel="image")
    assert [r.score for r in first] == [pytest.approx(0.06)]
    assert [r.id for r in second] == ["b", "c"]
    assert [r.id for r in images] == ["i"]


def test_the_session_gives_the_same_results_as_the_function():
    s = settings({"T": rule(2.0, 30)}, floor=0.3)
    cands = [
        cand("a", portal_type="T", modified=TODAY - timedelta(days=40)),
        cand("b", modified=TODAY - timedelta(days=9), rank=2),
    ]
    assert core().Session(s, TODAY).rerank(cands, channel="content") == core().rerank(
        cands, settings=s, today=TODAY
    )


def test_the_settings_are_checked_once(monkeypatch):
    c = core()
    calls = []
    real = c.validate

    def spy(s):
        calls.append(s)
        real(s)

    s = settings()
    monkeypatch.setattr(c, "validate", spy)
    session = c.Session(s, TODAY)
    for _ in range(3):
        session.rerank([cand("a")], channel="content")
    assert len(calls) == 1


def test_invalid_settings_raise_when_the_session_is_made():
    bad = settings()
    object.__setattr__(bad, "floor", 2.0)  # stored past the checks
    with pytest.raises(core().InvalidSettings):
        core().Session(bad, TODAY)
    with pytest.raises(core().InvalidSettings):
        core().Session({"enabled": True}, TODAY)
    with pytest.raises(TypeError):
        core().Session(settings(), "2026-12-07")


def test_the_session_keeps_its_values():
    s = settings()
    session = core().Session(s, datetime(2026, 12, 7, 23, 30, tzinfo=timezone.utc))
    assert session.settings is s
    assert session.today == TODAY
    with pytest.raises(AttributeError):
        session.today = date(2027, 1, 1)


def test_channel_is_keyword_only_and_checked():
    c = core()
    session = c.Session(settings(), TODAY)
    with pytest.raises(TypeError):
        session.rerank([cand("a")], "content")
    with pytest.raises(c.InvalidCandidates):
        session.rerank([cand("a")], channel="video")
    with pytest.raises(c.InvalidCandidates):
        session.rerank([cand("a", channel="image")], channel="content")


def test_a_candidate_without_a_channel_takes_the_call_channel():
    session = core().Session(settings(), TODAY)
    assert cand("a").channel is None
    assert session.rerank([cand("a")], channel="image")[0].id == "a"


def test_an_empty_unit():
    assert core().Session(settings(), TODAY).rerank([], channel="content") == []


def test_details_can_be_dumped_as_json():
    s = settings({"T": rule(1.5, 30)}, floor=0.2)
    cands = [
        cand("a", portal_type="T", modified=TODAY - timedelta(days=5)),
        cand("b", rank=2),
    ]
    results = core().Session(s, TODAY).rerank(cands, channel="content")
    for r in results:
        text = json.dumps(r.details, allow_nan=False)
        assert json.loads(text) == dict(r.details)
    by_id = {c.id: c for c in cands}
    items = [
        core().explain_item(by_id[r.id], r, rank=i) for i, r in enumerate(results, 1)
    ]
    json.dumps(items, allow_nan=False)
    assert items[0]["parent_uid"] == "a"
    assert items[0]["base_rank"] == 1


def test_explain_item_needs_the_matching_candidate():
    (r,) = core().rerank([cand("a")], settings=settings(), today=TODAY)
    with pytest.raises(ValueError):
        core().explain_item(cand("b"), r, rank=1)


def test_details_stay_read_only_and_can_be_copied():
    (r,) = core().rerank([cand("a")], settings=settings(), today=TODAY)
    for change in (
        lambda d: d.__setitem__("boost", 9),
        lambda d: d.__delitem__("boost"),
        lambda d: d.update(boost=9),
        lambda d: d.setdefault("extra", 1),
        lambda d: d.pop("boost"),
        lambda d: d.popitem(),
        lambda d: d.clear(),
        lambda d: d.__ior__({"boost": 9}),
    ):
        with pytest.raises(TypeError):
            change(r.details)
    assert dict(copy.deepcopy(r.details)) == dict(r.details)
    copied = pickle.loads(pickle.dumps(r.details))  # noqa: S301 (own data)
    assert dict(copied) == dict(r.details)


# --- the result check and the unit fallback ---------------------------------------------


def make_unit(impl, cands=None, reraise=()):
    cands = cands or unit_cands()
    return core().rerank_unit(
        cands,
        settings=settings({"Up": rule(2.0)}),
        today=TODAY,
        rerank=impl,
        reraise=reraise,
    )


def unit_cands():
    return [
        cand("a", score=0.03, rank=1),
        cand("b", portal_type="Up", score=0.02, rank=2),
        cand("c", score=0.01, rank=3),
    ]


def scored(rows):
    return core().rerank(list(rows), settings=settings({"Up": rule(2.0)}), today=TODAY)


def assert_back_to_the_base_order(unit):
    assert unit.status == "failed"
    assert [(r.id, r.score) for r in unit.results] == [
        ("a", 0.03),
        ("b", 0.02),
        ("c", 0.01),
    ]


def test_rerank_unit_applies_and_orders():
    unit = make_unit(None)
    assert (unit.status, unit.reason) == ("applied", None)
    assert [r.id for r in unit.results] == ["b", "a", "c"]


def test_rerank_unit_with_no_candidates():
    unit = core().rerank_unit([], settings=settings(), today=TODAY)
    assert (unit.status, unit.results) == ("applied", [])


@pytest.mark.parametrize(
    ("impl", "reason"),
    [
        (lambda c, **kw: 1 / 0, "ZeroDivisionError"),
        (lambda c, **kw: [R("a", 1.0), R("b", 1.0)], "result_count"),
        (lambda c, **kw: [R("a", 1.0), R("b", 1.0), R("x", 1.0)], "result_keys"),
        (lambda c, **kw: [R("a", 1.0), R("a", 1.0), R("b", 1.0)], "result_duplicate"),
        (lambda c, **kw: [R("a", math.nan), R("b", 1.0), R("c", 1.0)], "result_score"),
        (lambda c, **kw: [R("a", HUGE), R("b", 1.0), R("c", 1.0)], "result_score"),
        (lambda c, **kw: [R("a", 1.0, "x"), R("b", 1.0), R("c", 1.0)], "result_type"),
        (lambda c, **kw: "not a list", "result_type"),
        (lambda c, **kw: [{"id": "a"}], "result_type"),
    ],
)
def test_rerank_unit_falls_back_to_the_base_order(impl, reason):
    unit = make_unit(impl)
    assert_back_to_the_base_order(unit)
    assert unit.reason == reason


def test_rerank_unit_reraises_what_it_is_told():
    class Conflict(Exception):
        pass

    def impl(c, **kw):
        raise Conflict()

    with pytest.raises(Conflict):
        make_unit(impl, reraise=(Conflict,))


def test_rerank_unit_does_not_swallow_base_exceptions():
    def impl(c, **kw):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        make_unit(impl)


def test_invalid_settings_fail_the_unit():
    bad = settings()
    object.__setattr__(bad, "floor", math.nan)
    unit = core().rerank_unit(unit_cands(), settings=bad, today=TODAY)
    assert (unit.status, unit.reason) == ("failed", "InvalidSettings")


def test_a_non_finite_score_fails_the_unit():
    s = settings({"T": rule(10**308)})
    c = cand("a", portal_type="T", score=10**308, modified=TODAY)
    unit = core().rerank_unit([c], settings=s, today=TODAY)
    assert (unit.status, unit.reason) == ("failed", "NonFiniteScore")


def test_rerank_unit_keeps_every_candidate_from_a_generator():
    cands = unit_cands()
    unit = core().rerank_unit(iter(cands), settings=settings(), today=TODAY)
    assert unit.status == "applied"
    assert sorted(r.id for r in unit.results) == ["a", "b", "c"]
    failed = make_unit(lambda c, **kw: 1 / 0, cands=(x for x in unit_cands()))
    assert_back_to_the_base_order(failed)


def clear_and_return(rows, **kw):
    rows.clear()
    return []


def clear_and_raise(rows, **kw):
    rows.clear()
    raise RuntimeError("broken")


def append_one(rows, **kw):
    rows.append(cand("x", score=0.5, rank=4))
    return scored(rows)


def replace_one(rows, **kw):
    rows[0] = cand("x", score=0.5, rank=1)
    return scored(rows)


def add_to_a_copy(rows, **kw):
    return scored([*rows, cand("x", score=0.5, rank=4)])


def drop_from_a_copy(rows, **kw):
    return scored(list(rows)[1:])


@pytest.mark.parametrize(
    "impl",
    [
        clear_and_return,
        clear_and_raise,
        append_one,
        replace_one,
        add_to_a_copy,
        drop_from_a_copy,
    ],
)
def test_a_callback_cannot_change_the_unit(impl):
    rows = unit_cands()
    assert_back_to_the_base_order(make_unit(impl, rows))
    assert [c.id for c in rows] == ["a", "b", "c"]


def test_the_fallback_keeps_the_original_candidates_in_base_rank_order():
    rows = [
        cand("c", score=0.01, rank=3),
        cand("a", score=0.03, rank=1),
        cand("b", score=0.02, rank=2),
    ]
    unit = make_unit(clear_and_raise, rows)
    assert [r.id for r in unit.results] == ["a", "b", "c"]
    by_id = {c.id: c for c in rows}
    assert all(r.score == by_id[r.id].base_score for r in unit.results)


def test_a_callback_that_only_reorders_is_applied():
    def reverse(rows, **kw):
        return list(reversed(scored(rows)))

    unit = make_unit(reverse)
    assert unit.status == "applied"
    assert [r.id for r in unit.results] == ["b", "a", "c"]


def test_check_result_accepts_a_good_result():
    core().check_result([cand("a"), cand("b", rank=2)], [R("b", 0.5), R("a", 0.1)])


# --- settings that are off -----------------------------------------------------------


def old_and_new():
    return [
        cand("old", modified=TODAY - timedelta(days=189), score=0.03, rank=1),
        cand("new", modified=TODAY, score=0.02, rank=2),
        cand("tie", score=0.02, rank=3),
    ]


def test_a_session_with_settings_that_are_off_changes_nothing():
    """A host that forgets to look at enabled still keeps its order."""
    session = core().Session(core().Settings(), TODAY)
    results = session.rerank(old_and_new(), channel="content")
    assert [(r.id, r.score) for r in results] == [
        ("old", 0.03),
        ("new", 0.02),
        ("tie", 0.02),
    ]
    assert all(dict(r.details) == {} for r in results)


def test_the_function_with_settings_that_are_off_changes_nothing():
    results = core().rerank(old_and_new(), settings=core().Settings(), today=TODAY)
    assert [(r.id, r.score) for r in results] == [
        ("old", 0.03),
        ("new", 0.02),
        ("tie", 0.02),
    ]


def test_settings_that_are_off_still_check_the_candidates():
    session = core().Session(core().Settings(), TODAY)
    with pytest.raises(core().InvalidCandidates):
        session.rerank([cand("a"), cand("a", rank=2)], channel="content")


def test_rerank_unit_with_settings_that_are_off_keeps_the_base_order():
    """Skipped, in base_rank order (not re-sorted by score, so ties keep it)."""
    rows = [
        cand("b", score=0.02, rank=2),
        cand("a", score=0.03, rank=1),
        cand("z", score=0.02, rank=3),
    ]
    rows[0], rows[2] = rows[2], rows[0]  # input order is not the base order
    unit = core().rerank_unit(rows, settings=core().Settings(), today=TODAY)
    assert (unit.status, unit.reason) == ("skipped", None)
    assert [(r.id, r.score) for r in unit.results] == [
        ("a", 0.03),
        ("b", 0.02),
        ("z", 0.02),
    ]
