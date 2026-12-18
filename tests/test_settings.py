"""The two settings for the host hook: registry records, reading them, the
catalog path with a decay floor, the screens, the upgrade step and the profile
without the browser layer."""

from c2.search.reranker.interfaces import IRerankerSettings
from datetime import date
from DateTime import DateTime
from plone.registry.interfaces import IRegistry
from unittest.mock import MagicMock
from zope.component import getUtility

import math
import pathlib
import pytest


PREFIX = "c2.search.reranker.interfaces.IRerankerSettings."
NEW = ("lance_rerank_enabled", "decay_floor")


def records():
    return getUtility(IRegistry).records


def proxy():
    return getUtility(IRegistry).forInterface(IRerankerSettings)


def store(name, value):
    """Write a value past the field's own check (scripts, imports)."""
    records()._values[PREFIX + name] = value


def brain(portal_type, modified, score=1.0):
    b = MagicMock()
    b.portal_type = portal_type
    b.modified = modified
    b.data_record_normalized_score_ = score
    b.getPath.return_value = f"/plone/{portal_type.lower()}"
    return b


class TestRecords:
    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]

    def test_new_records_and_defaults(self):
        assert records()[PREFIX + "lance_rerank_enabled"].value is False
        assert records()[PREFIX + "decay_floor"].value == 0.0

    def test_only_two_records_are_new(self):
        names = {
            n[len(PREFIX) :] for n in list(records().keys()) if n.startswith(PREFIX)
        }
        groups = ("general", "announcements", "knowledge", "other")
        old = {"reranker_enabled", "vector_search_enabled"}
        old |= {"keyword_search_ratio", "scoring_mode"}
        for g in groups:
            old |= {f"group_{g}_{k}" for k in ("content_types", "boost", "halflife")}
        assert names == old | set(NEW)

    @pytest.mark.parametrize("value", [-0.1, 1.5, math.nan, math.inf])
    def test_the_floor_field_refuses_bad_values(self, value):
        from zope.schema.interfaces import ValidationError

        with pytest.raises(ValidationError):
            IRerankerSettings["decay_floor"].validate(value)

    def test_the_floor_field_takes_0_to_1(self):
        for value in (0.0, 0.5, 1.0):
            IRerankerSettings["decay_floor"].validate(value)


class TestLanceSettings:
    """Reading the registry into the core's Settings."""

    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]

    def read(self):
        from c2.search.reranker.settings import lance_settings

        return lance_settings()

    def test_defaults(self):
        from c2.search.reranker import core

        assert self.read() == core.Settings()

    def test_groups_become_type_rules(self):
        from c2.search.reranker import core

        p = proxy()
        p.lance_rerank_enabled = True
        p.decay_floor = 0.6
        p.group_general_content_types = ("Document",)
        p.group_general_boost = 1.05
        p.group_announcements_content_types = ("News Item", "Event")
        p.group_announcements_halflife = 365
        s = self.read()
        assert (s.enabled, s.floor) == (True, 0.6)
        assert s.types == {
            "Document": core.TypeRule(1.05, 60),
            "News Item": core.TypeRule(1.0, 365),
            "Event": core.TypeRule(1.0, 365),
        }

    def test_groups_are_read_as_in_the_catalog_path(self):
        """A later group wins, and a boost or half-life of 0 means the default."""
        from c2.search.reranker import core

        p = proxy()
        p.lance_rerank_enabled = True
        p.group_general_content_types = ("File",)
        p.group_general_boost = 2.0
        p.group_other_content_types = ("File", "Image")
        p.group_other_halflife = 9
        store("group_other_boost", 0.0)  # an older release allowed it
        assert self.read().types == {
            "File": core.TypeRule(1.0, 9),
            "Image": core.TypeRule(1.0, 9),
        }

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("decay_floor", math.nan),
            ("decay_floor", 2.0),
            ("decay_floor", -0.5),
            pytest.param("decay_floor", 10**400, id="huge-floor"),
            ("group_general_boost", -1.0),
            ("group_general_boost", math.inf),
            pytest.param("group_general_halflife", 10**400, id="huge-halflife"),
        ],
    )
    def test_bad_stored_values_are_refused_when_on(self, name, value):
        from c2.search.reranker import core

        proxy().lance_rerank_enabled = True
        proxy().group_general_content_types = ("Document",)
        store(name, value)
        with pytest.raises(core.InvalidSettings):
            self.read()

    @pytest.mark.parametrize(
        ("name", "value"),
        [("decay_floor", math.nan), ("group_general_boost", -1.0)],
    )
    def test_when_off_other_values_are_not_read(self, name, value):
        from c2.search.reranker import core

        proxy().group_general_content_types = ("Document",)
        store(name, value)
        assert self.read() == core.Settings()
        del records()[PREFIX + "decay_floor"]
        assert self.read() == core.Settings()

    def test_a_site_without_the_new_records_reads_as_off(self):
        from c2.search.reranker import core

        for name in NEW:
            del records()[PREFIX + name]
        assert self.read() == core.Settings()

    def test_conflict_errors_are_listed_for_rerank_unit(self):
        from c2.search.reranker import core
        from c2.search.reranker.settings import RERAISE
        from ZODB.POSException import ConflictError

        assert ConflictError in RERAISE

        def impl(candidates, **kw):
            raise ConflictError()

        with pytest.raises(ConflictError):
            core.rerank_unit(
                [core.Candidate("a", "a", "Document", None, 0.1, 1)],
                settings=core.Settings(enabled=True),
                today=date(2026, 1, 1),
                rerank=impl,
                reraise=RERAISE,
            )


class TestPloneDate:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (DateTime("2026/12/06 23:30:00 GMT+9"), date(2026, 12, 6)),
            (DateTime("2026/12/07 08:00:00 GMT+9"), date(2026, 12, 6)),
            (DateTime("1000/01/01"), None),
            (DateTime("1970/01/01 00:00:00 UTC"), None),
            (DateTime("2499/12/31"), None),
            (None, None),
        ],
    )
    def test_plone_date(self, value, expected):
        from c2.search.reranker.settings import plone_date

        assert plone_date(value) == expected

    def test_odd_values_are_none(self):
        from c2.search.reranker.settings import plone_date

        assert plone_date("2026-12-07") is None
        assert plone_date(object()) is None


class TestOneFormula:
    """The catalog path and the hook use the same formula."""

    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]

    NOW = DateTime("2026/12/07 00:00:00 UTC")

    def _brains(self):
        return [
            brain("Document", DateTime("2026/11/07 00:00:00 UTC"), 0.9),
            brain("News Item", DateTime("2026/06/10 00:00:00 UTC"), 1.0),
            brain("Unknown", DateTime("2025/12/07 00:00:00 UTC"), 0.7),
            brain("Page", DateTime("2026/12/07 00:00:00 UTC"), 0.4),
        ]

    def _configure(self, floor=None):
        p = proxy()
        p.group_general_content_types = ("Document",)
        p.group_general_boost = 1.3
        p.group_general_halflife = 30
        p.group_announcements_content_types = ("News Item",)
        p.group_announcements_boost = 0.8
        p.group_announcements_halflife = 180
        if floor is not None:
            p.decay_floor = floor

    def test_a_floor_of_zero_keeps_the_catalog_path_as_before(self):
        """The default floor gives exactly the scores of the plain half-life."""
        from c2.search.reranker.reranker import calculate_time_decay
        from c2.search.reranker.reranker import rerank_brains
        from c2.search.reranker.reranker import RerankerSettings

        self._configure()
        rs = RerankerSettings()
        for b, details in rerank_brains(self._brains(), now=self.NOW):
            age = float(self.NOW - b.modified)
            decay = math.pow(0.5, age / rs.get_halflife(b.portal_type))
            assert details["decay"] == decay
            assert details["decay"] == calculate_time_decay(
                age, rs.get_halflife(b.portal_type)
            )
            assert details["final_score"] == (
                b.data_record_normalized_score_ * rs.get_boost(b.portal_type) * decay
            )

    def test_the_floor_applies_to_the_catalog_path(self):
        from c2.search.reranker.reranker import rerank_brains

        self._configure(floor=0.6)
        ranked = rerank_brains(self._brains(), now=self.NOW)
        by_type = {b.portal_type: d for b, d in ranked}
        # Unknown: no group, half-life 60, 365 days old
        assert by_type["Unknown"]["decay"] == pytest.approx(
            0.6 + 0.4 * 0.5 ** (365 / 60)
        )

    def test_a_bad_stored_floor_reads_as_zero_in_the_catalog_path(self):
        from c2.search.reranker.reranker import rerank_brains

        self._configure()
        before = [
            (b.portal_type, d) for b, d in rerank_brains(self._brains(), now=self.NOW)
        ]
        store("decay_floor", math.nan)
        after = [
            (b.portal_type, d) for b, d in rerank_brains(self._brains(), now=self.NOW)
        ]
        assert after == before

    @pytest.mark.parametrize("floor", [0.0, 0.6])
    def test_the_hook_gives_the_catalog_path_scores(self, floor):
        """With now and the dates at 00:00 UTC, both paths give the same score."""
        from c2.search.reranker import core
        from c2.search.reranker.reranker import rerank_brains
        from c2.search.reranker.settings import lance_settings
        from c2.search.reranker.settings import plone_date

        self._configure(floor=floor)
        proxy().lance_rerank_enabled = True
        brains = self._brains()
        catalog = {
            b.portal_type: d["final_score"] for b, d in rerank_brains(brains, self.NOW)
        }
        cands = [
            core.Candidate(
                id=b.portal_type,
                parent_uid=b.portal_type,
                portal_type=b.portal_type,
                modified=plone_date(b.modified),
                base_score=b.data_record_normalized_score_,
                base_rank=i,
            )
            for i, b in enumerate(brains, 1)
        ]
        session = core.Session(lance_settings(), date(2026, 12, 7))
        hook = {r.id: r.score for r in session.rerank(cands, channel="content")}
        assert hook == pytest.approx(catalog, rel=1e-12)


class TestScreens:
    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]
        self.request = integration["request"]

    def test_the_descriptions_say_to_set_values_first(self):
        from zope.i18n import translate

        text = translate(IRerankerSettings["lance_rerank_enabled"].description)
        assert "decay floor" in text and "half-life" in text
        assert "60 days" in text

    def test_classic_form_shows_the_new_fields(self):
        from c2.search.reranker.controlpanels import RerankerSettingsEditForm
        from plone.app.testing import setRoles
        from plone.app.testing import TEST_USER_ID

        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        form = RerankerSettingsEditForm(self.portal, self.request)
        form.update()
        for name in NEW:
            assert name in form.fields
        assert "form.widgets.lance_rerank_enabled" in form.render()

    def test_rest_controlpanel_lists_the_new_fields(self):
        from c2.search.reranker.controlpanels.restapi import RerankerControlPanel
        from plone.restapi.interfaces import ISerializeToJson
        from zope.component import getMultiAdapter

        panel = RerankerControlPanel(self.portal, self.request)
        panel.__name__ = "reranker"  # set by the @controlpanels service
        data = getMultiAdapter((panel,), ISerializeToJson)()
        for name in NEW:
            assert name in data["schema"]["properties"]
        assert data["data"]["lance_rerank_enabled"] is False
        assert data["data"]["decay_floor"] == 0.0


class TestUpgrade:
    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]

    def test_upgrade_adds_records_and_keeps_values(self):
        from c2.search.reranker.upgrades import v1002

        reg = getUtility(IRegistry)
        p = proxy()
        p.reranker_enabled = True
        p.group_general_content_types = ("Document",)
        p.group_general_boost = 1.7
        store("group_other_boost", 0.0)  # an older release allowed it
        for name in NEW:
            del reg.records[PREFIX + name]

        v1002.add_hook_settings(self.portal.portal_setup)

        assert reg[PREFIX + "reranker_enabled"] is True
        assert reg[PREFIX + "group_general_content_types"] == ("Document",)
        assert reg[PREFIX + "group_general_boost"] == 1.7
        assert reg[PREFIX + "group_other_boost"] == 0.0
        assert reg[PREFIX + "lance_rerank_enabled"] is False
        assert reg[PREFIX + "decay_floor"] == 0.0

    def test_upgrade_step_is_registered(self):
        from Products.GenericSetup.upgrade import listUpgradeSteps

        steps = listUpgradeSteps(
            self.portal.portal_setup, "c2.search.reranker:default", "1001"
        )
        flat = [s for s in steps for s in (s if isinstance(s, list) else [s])]
        assert any(s["source"] == ("1001",) and s["dest"] == ("1002",) for s in flat)

    def test_no_warning_for_the_missing_floor_before_the_upgrade(self, caplog):
        import logging

        from c2.search.reranker.reranker import rerank_brains
        from c2.search.reranker.reranker import RerankerSettings

        del records()[PREFIX + "decay_floor"]
        assert RerankerSettings().get_floor() == 0.0
        now = DateTime("2026/12/07 00:00:00 UTC")
        with caplog.at_level(logging.WARNING):
            rerank_brains([brain("Document", now)], now=now)
        assert "decay_floor" not in caplog.text

    def test_a_warning_for_an_unusable_stored_floor(self, caplog):
        import logging

        from c2.search.reranker.reranker import RerankerSettings

        store("decay_floor", math.nan)
        with caplog.at_level(logging.WARNING):
            assert RerankerSettings().get_floor() == 0.0
        assert "decay_floor" in caplog.text

    def test_the_catalog_path_works_before_the_upgrade(self):
        from c2.search.reranker.reranker import rerank_brains
        from c2.search.reranker.reranker import RerankerSettings
        from c2.search.reranker.search import is_reranker_enabled

        p = proxy()
        p.reranker_enabled = True
        p.group_general_content_types = ("Document",)
        p.group_general_boost = 2.0
        for name in NEW:
            del records()[PREFIX + name]
        assert is_reranker_enabled() is True
        assert RerankerSettings().get_boost("Document") == 2.0
        now = DateTime("2026/12/07 00:00:00 UTC")
        ((_, details),) = rerank_brains([brain("Document", now)], now=now)
        assert details["final_score"] == 2.0


class TestSearchWhenOff:
    """With reranker_enabled off, the overridden views give Plone's results."""

    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        from plone.app.testing import setRoles
        from plone.app.testing import TEST_USER_ID

        self.portal = integration["portal"]
        self.request = integration["request"]
        setRoles(self.portal, TEST_USER_ID, ["Manager"])
        for i, t in enumerate(["Document", "News Item", "Document"]):
            self.portal.invokeFactory(t, f"item-{i}", title=f"Searchable item {i}")
        proxy().reranker_enabled = False

    def test_classic_search_gives_plone_results(self):
        from c2.search.reranker.browser.search_override import RerankedSearch
        from Products.CMFPlone.browser.search import Search

        self.request.form["SearchableText"] = "Searchable"
        ours = RerankedSearch(self.portal, self.request).results(batch=False)
        plone = Search(self.portal, self.request).results(batch=False)
        assert [b.getPath() for b in ours] == [b.getPath() for b in plone]
        assert len(ours) == 3

    def test_rest_search_gives_plone_results(self):
        from c2.search.reranker.services.search import RerankerSearchGet
        from plone.restapi.search.handler import SearchHandler

        self.request.form["SearchableText"] = "Searchable"
        service = RerankerSearchGet()
        service.context = self.portal
        service.request = self.request
        ours = service.reply()
        plone = SearchHandler(self.portal, self.request).search({
            "SearchableText": "Searchable"
        })
        assert [i["@id"] for i in ours["items"]] == [i["@id"] for i in plone["items"]]


PROFILES = pathlib.Path(__file__).parent.parent / "src/c2/search/reranker/profiles"


@pytest.mark.parametrize(
    "name", ["registry/main.xml", "controlpanel.xml", "metadata.xml"]
)
def test_both_profiles_install_the_same_settings(name):
    """The profile without the layer holds copies: keep them the same."""
    default = (PROFILES / "default" / name).read_text()
    assert (PROFILES / "without-layer" / name).read_text() == default


class TestProfileWithoutLayer:
    """A separate site with only the profile without the browser layer.

    It is built inside the test (and rolled back with it), not as a second
    test layer: two Plone sandbox layers on the same base share their database
    stack, so a site of the second would sit on top of the first.
    """

    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        from plone.app.testing import SITE_OWNER_NAME
        from Products.CMFPlone.factory import addPloneSite
        from zope.component.hooks import getSite
        from zope.component.hooks import setSite

        app = self.app = integration["app"]
        old = getSite()
        acl = app.acl_users
        owner = acl.getUserById(SITE_OWNER_NAME)
        from AccessControl.SecurityManagement import getSecurityManager
        from AccessControl.SecurityManagement import newSecurityManager
        from AccessControl.SecurityManagement import setSecurityManager

        sm = getSecurityManager()
        newSecurityManager(None, owner.__of__(acl))
        try:
            self.site = addPloneSite(
                app,
                "nolayer",
                extension_ids=(
                    "plone.app.contenttypes:default",
                    "c2.search.reranker:without-layer",
                ),
                setup_content=False,
            )
        finally:
            setSecurityManager(sm)
        setSite(self.site)
        yield
        setSite(old)

    def test_no_browser_layer(self):
        from c2.search.reranker.interfaces import IBrowserLayer
        from plone.browserlayer.utils import registered_layers

        assert IBrowserLayer not in registered_layers()

    def test_the_hook_layer_is_installed(self):
        """The layer of the search host's hook adds no view: the profile
        without the search override has it too."""
        from c2.search.reranker.interfaces import IHybridHookLayer
        from plone.browserlayer.utils import registered_layers

        assert IHybridHookLayer in registered_layers()

    def test_the_hook_layer_does_not_replace_the_search_views(self):
        from c2.search.reranker.interfaces import IHybridHookLayer
        from zope.component import getMultiAdapter
        from zope.interface import alsoProvides
        from zope.publisher.browser import TestRequest

        plain = TestRequest()
        hooked = TestRequest()
        alsoProvides(hooked, IHybridHookLayer)
        for name in ("search", "ajax-search"):
            assert type(getMultiAdapter((self.site, hooked), name=name)) is type(
                getMultiAdapter((self.site, plain), name=name)
            )

    def test_settings_and_controlpanel_are_installed(self):
        reg = self.site.portal_registry
        assert reg[PREFIX + "lance_rerank_enabled"] is False
        assert reg[PREFIX + "decay_floor"] == 0.0
        ids = [a.id for a in self.site.portal_controlpanel.listActions()]
        assert "reranker" in ids

    def test_profile_version(self):
        setup = self.site.portal_setup
        assert setup.getLastVersionForProfile("c2.search.reranker:without-layer") == (
            "1003",
        )
        assert setup.getLastVersionForProfile("c2.search.reranker:default") == "unknown"

    def test_plone_search_view_is_not_replaced(self):
        from c2.search.reranker.browser.search_override import RerankedSearch
        from plone.browserlayer.utils import registered_layers
        from zope.component import getMultiAdapter
        from zope.interface import alsoProvides
        from zope.publisher.browser import TestRequest

        # a new request: the test request already has the main site's layers
        request = TestRequest()
        for layer in registered_layers():
            alsoProvides(request, layer)
        view = getMultiAdapter((self.site, request), name="search")
        assert not isinstance(view, RerankedSearch)
        # the same lookup with the layer gives the override
        from c2.search.reranker.interfaces import IBrowserLayer

        layered = TestRequest()
        alsoProvides(layered, IBrowserLayer)
        view = getMultiAdapter((self.site, layered), name="search")
        assert isinstance(view, RerankedSearch)

    def test_installing_the_default_profile_afterwards(self):
        """What the docs warn about: the Add-ons screen offers to install the
        default profile, which adds the layer and resets the settings."""
        from c2.search.reranker.interfaces import IBrowserLayer
        from plone.browserlayer.utils import registered_layers

        reg = self.site.portal_registry
        reg[PREFIX + "group_general_content_types"] = ("Document",)
        reg[PREFIX + "group_general_boost"] = 1.5
        self.site.portal_setup.runAllImportStepsFromProfile(
            "profile-c2.search.reranker:default"
        )
        assert IBrowserLayer in registered_layers()
        assert reg[PREFIX + "group_general_content_types"] == ()
        assert reg[PREFIX + "group_general_boost"] == 1.0


def test_the_core_and_the_catalog_path_share_the_defaults():
    from c2.search.reranker import core
    from c2.search.reranker import reranker

    assert core.DEFAULT_RULE.boost == reranker.DEFAULT_BOOST
    assert core.DEFAULT_RULE.halflife == reranker.DEFAULT_HALFLIFE
