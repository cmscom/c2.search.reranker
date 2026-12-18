"""The browser layer of the search host's hook: a site opts in to the hook by
installing either profile of this package (or by its upgrade step 1003)."""

from c2.search.reranker.interfaces import IBrowserLayer
from c2.search.reranker.interfaces import IHybridHookLayer
from plone.browserlayer.utils import register_layer
from plone.browserlayer.utils import registered_layers
from plone.browserlayer.utils import unregister_layer

import pytest


LAYER_NAME = "c2.search.reranker.hybrid-hook"
PROFILES = ("c2.search.reranker:default", "c2.search.reranker:without-layer")


class TestHookLayer:
    @pytest.fixture(autouse=True)
    def _setup(self, integration):
        self.portal = integration["portal"]
        self.setup = self.portal.portal_setup

    def test_the_default_profile_installs_both_layers(self):
        layers = registered_layers()
        assert IHybridHookLayer in layers
        assert IBrowserLayer in layers

    def test_the_hook_layer_is_a_browser_layer_of_its_own(self):
        assert not IHybridHookLayer.isOrExtends(IBrowserLayer)
        assert not IBrowserLayer.isOrExtends(IHybridHookLayer)

    def test_profile_version(self):
        assert self.setup.getLastVersionForProfile(PROFILES[0]) == ("1003",)

    @pytest.mark.parametrize("profile", PROFILES)
    def test_the_upgrade_step_is_registered_for_both_profiles(self, profile):
        steps = self.setup.listUpgrades(profile, show_old=True)
        flat = [
            s for step in steps for s in (step if isinstance(step, list) else [step])
        ]
        assert any(s["source"] == ("1002",) and s["dest"] == ("1003",) for s in flat)

    def test_the_upgrade_step_adds_only_the_hook_layer(self):
        from c2.search.reranker.upgrades import v1003

        unregister_layer(LAYER_NAME)
        unregister_layer("c2.search.reranker")
        assert IHybridHookLayer not in registered_layers()
        v1003.add_hook_layer(self.setup)
        assert IHybridHookLayer in registered_layers()
        # it does not add the search override of the default profile
        assert IBrowserLayer not in registered_layers()
        # and runs again without harm
        v1003.add_hook_layer(self.setup)
        assert registered_layers().count(IHybridHookLayer) == 1
        register_layer(IBrowserLayer, "c2.search.reranker")

    def test_uninstall_removes_both_layers(self):
        self.setup.runAllImportStepsFromProfile("profile-c2.search.reranker:uninstall")
        layers = registered_layers()
        assert IHybridHookLayer not in layers
        assert IBrowserLayer not in layers
