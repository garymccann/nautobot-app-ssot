"""Unit tests for the framework's per object type sync controls."""

from unittest import mock

from nautobot.apps.testing import TestCase

from nautobot_ssot.utils.sync_scope import (
    SyncableObject,
    SyncScope,
    SyncScopeJobMixin,
    SyncScopeRegistry,
    apply_sync_scope,
    validate_registry,
)

SITES = SyncableObject(key="sites", label="Sync Sites", description="Sites.", default=True)
RACKS = SyncableObject(key="racks", label="Sync Racks", description="Racks.", default=True, requires=("sites",))
DEVICES = SyncableObject(
    key="devices", label="Sync Devices", description="Devices.", default=False, requires=("sites", "racks")
)
CABLES = SyncableObject(key="cables", label="Sync Cables", description="Cables.", default=False, requires=("devices",))
TOY_OBJECTS = (SITES, RACKS, DEVICES, CABLES)


class ToyRegistryMixin:
    """Build a registry over `TOY_OBJECTS` whose settings each test controls."""

    def setUp(self):  # pylint: disable=invalid-name
        """Give each test its own settings, read by the registry when it needs them."""
        super().setUp()
        self.app_settings = {}
        self.registry = SyncScopeRegistry(
            TOY_OBJECTS,
            settings=lambda: self.app_settings,
            setting_prefix="toy_sync_",
            disabled_setting="toy_disabled_sync_objects",
        )


class ValidateRegistryTestCase(TestCase):
    """Test the checks a registration must pass."""

    def test_a_valid_registry_is_indexed_by_key(self):
        self.assertEqual(list(validate_registry(TOY_OBJECTS)), ["sites", "racks", "devices", "cables"])

    def test_an_unknown_requirement_is_rejected(self):
        """A requirement naming an unregistered object type would never be satisfied."""
        with self.assertRaises(ValueError) as caught:
            validate_registry([RACKS])
        self.assertIn("'racks' requires unknown object type 'sites'", str(caught.exception))

    def test_a_duplicate_key_is_rejected(self):
        """Two registrations sharing a key would collapse into one form field."""
        with self.assertRaises(ValueError) as caught:
            validate_registry([SITES, SITES])
        self.assertIn("Duplicate object type 'sites'", str(caught.exception))

    def test_a_key_that_cannot_name_a_form_field_is_rejected(self):
        """The key becomes the `sync_<key>` form field and job keyword argument."""
        for key in ("ip-addresses", "class", ""):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as caught:
                    validate_registry([SyncableObject(key=key, label="K", description="K.", default=True)])
                self.assertIn("must be a Python identifier that is not a keyword", str(caught.exception))

    def test_a_key_that_names_a_scope_method_is_accepted(self):
        """The framework scope has no attribute access, so its method names are free to use as keys."""
        registry = SyncScopeRegistry(
            [SyncableObject(key="describe", label="D", description="D.", default=True)],
            settings=dict,
            setting_prefix="toy_sync_",
            disabled_setting="toy_disabled",
        )
        self.assertTrue(registry.scope(("describe",)).is_enabled("describe"))

    def test_the_registry_validates_on_construction(self):
        with self.assertRaises(ValueError):
            SyncScopeRegistry([RACKS], settings=dict, setting_prefix="toy_sync_", disabled_setting="toy_disabled")


class SyncScopeRegistryTestCase(ToyRegistryMixin, TestCase):
    """Test the form fields and settings a registry derives from its registrations."""

    def test_names_are_derived_from_the_key(self):
        """The form field and the settings key both follow from the key, so they cannot drift apart."""
        self.assertEqual(SITES.field_name, "sync_sites")
        self.assertEqual(self.registry.setting_name(SITES), "toy_sync_sites")

    def test_default_selection_falls_back_to_the_registration(self):
        self.assertTrue(self.registry.default_selection(SITES))
        self.assertFalse(self.registry.default_selection(DEVICES))

    def test_default_selection_is_overridable_by_settings(self):
        """An installation can pre-select an object type the job ships as off."""
        self.app_settings["toy_sync_devices"] = True
        self.assertTrue(self.registry.default_selection(DEVICES))

    def test_settings_are_read_when_used(self):
        """A settings change after the registry is built must still take effect."""
        self.assertFalse(self.registry.default_selection(DEVICES))
        self.app_settings = {"toy_sync_devices": True}
        self.assertTrue(self.registry.default_selection(DEVICES))

    def test_form_field_carries_the_registration(self):
        field_attrs = self.registry.form_field(SITES).field_attrs
        self.assertEqual(field_attrs["label"], "Sync Sites")
        self.assertTrue(field_attrs["initial"])
        self.assertEqual(field_attrs["help_text"], "Sites.")

    def test_form_field_names_the_requirements(self):
        """An operator should be able to see from the form why a selection may not take effect."""
        self.assertIn(
            "Skipped unless 'sites' is also selected", self.registry.form_field(RACKS).field_attrs["help_text"]
        )
        self.assertIn(
            "Skipped unless 'sites' and 'racks' are also selected",
            self.registry.form_field(DEVICES).field_attrs["help_text"],
        )

    def test_form_fields_cover_every_object_type(self):
        self.assertEqual(list(self.registry.form_fields()), ["sync_sites", "sync_racks", "sync_devices", "sync_cables"])

    def test_disabled_object_types_are_absent_from_the_form(self):
        """A denied object type must not be selectable, rather than merely defaulted off."""
        self.app_settings["toy_disabled_sync_objects"] = ["racks"]
        self.assertNotIn("sync_racks", self.registry.form_fields())
        self.assertNotIn(RACKS, self.registry.selectable_objects())

    def test_unknown_disabled_object_types_are_ignored(self):
        """A typo in the deny list must not deny anything."""
        self.app_settings["toy_disabled_sync_objects"] = ["widgets"]
        self.assertEqual(self.registry.disabled_keys(), ())
        self.assertEqual(self.registry.selectable_objects(), TOY_OBJECTS)

    def test_field_order_names_every_object_type(self):
        """Ordering must not shift with settings, so it names denied object types as well."""
        self.app_settings["toy_disabled_sync_objects"] = ["racks"]
        self.assertEqual(self.registry.field_order(), ("sync_sites", "sync_racks", "sync_devices", "sync_cables"))

    def test_is_registered(self):
        self.assertTrue(self.registry.is_registered("racks"))
        self.assertFalse(self.registry.is_registered("widgets"))


class SyncScopeTestCase(ToyRegistryMixin, TestCase):
    """Test resolving a selection into the scope a run works from."""

    def test_selected_object_types_are_in_scope(self):
        scope = self.registry.scope(("sites", "racks"))
        self.assertTrue(scope.is_enabled("sites"))
        self.assertTrue(scope.is_enabled("racks"))
        self.assertFalse(scope.is_enabled("devices"))

    def test_unknown_object_types_are_ignored(self):
        """A stale keyword argument naming a removed object type must not appear in scope."""
        self.assertEqual(list(self.registry.scope(("sites", "widgets"))), ["sites"])

    def test_the_framework_scope_has_no_attribute_access(self):
        """Toggles are read with `is_enabled`, so a later scope method can never shadow a key."""
        self.assertFalse(hasattr(self.registry.scope(("sites",)), "sites"))

    def test_a_scope_factory_builds_the_scope(self):
        """A job can have the registry build its own scope class."""

        class CustomScope(SyncScope):
            """A scope class a job supplies."""

        registry = SyncScopeRegistry(
            TOY_OBJECTS,
            settings=dict,
            setting_prefix="toy_sync_",
            disabled_setting="toy_disabled",
            scope_factory=CustomScope,
        )
        self.assertIsInstance(registry.scope(("sites",)), CustomScope)
        self.assertIsInstance(registry.scope_from_job_kwargs({}), CustomScope)

    def test_requirement_not_met_drops_the_selection(self):
        scope = self.registry.scope(("racks",))
        self.assertFalse(scope.is_enabled("racks"))
        self.assertEqual(scope.explanations(), ["Not syncing 'racks' as it requires 'sites', which is not in scope."])

    def test_requirement_chains_collapse_in_full(self):
        """Dropping Sites has to take Racks with it, Devices with those, and Cables with Devices."""
        scope = self.registry.scope(("racks", "devices", "cables"))
        self.assertEqual(list(scope), [])
        self.assertEqual(len(scope.explanations()), 3)

    def test_disabled_object_types_are_dropped_from_a_submitted_scope(self):
        """A selection made through the API cannot get around the deny list."""
        self.app_settings["toy_disabled_sync_objects"] = ["racks"]
        scope = self.registry.scope(("sites", "racks", "devices"))
        self.assertEqual(list(scope), ["sites"])
        self.assertEqual(
            scope.explanations(),
            [
                "Not syncing 'racks' as it is disabled for this Nautobot instance by the "
                "'toy_disabled_sync_objects' setting.",
                "Not syncing 'devices' as it requires 'racks', which is not in scope.",
            ],
        )

    def test_covers_answers_for_unregistered_types(self):
        """A type with no toggle is always synced; a registered one only when in scope."""
        scope = self.registry.scope(("sites",))
        self.assertTrue(scope.covers("statuses"))
        self.assertTrue(scope.covers("sites"))
        self.assertFalse(scope.covers("racks"))

    def test_iteration_follows_registration_order(self):
        self.assertEqual(list(self.registry.scope(("racks", "sites"))), ["sites", "racks"])

    def test_describe_reports_every_object_type(self):
        """The job log needs the types that are off as much as the ones that are on."""
        self.assertEqual(
            self.registry.scope(("sites",)).describe(), "sites: True, racks: False, devices: False, cables: False"
        )

    def test_repr_names_the_object_types_in_scope(self):
        self.assertEqual(repr(self.registry.scope(("sites",))), "SyncScope(sites)")
        self.assertEqual(repr(self.registry.scope(())), "SyncScope(nothing)")

    def test_from_job_kwargs_reads_the_submitted_form(self):
        scope = self.registry.scope_from_job_kwargs({"sync_sites": True, "sync_racks": False})
        self.assertTrue(scope.is_enabled("sites"))
        self.assertFalse(scope.is_enabled("racks"))

    def test_from_job_kwargs_falls_back_to_defaults(self):
        """A run created before an object type existed must behave as the form would now."""
        self.assertEqual(list(self.registry.scope_from_job_kwargs({})), ["sites", "racks"])

    def test_a_type_requiring_a_denied_type_is_left_off_the_form(self):
        """It could never be in scope, so offering it would only produce a warning on every run."""
        self.app_settings["toy_disabled_sync_objects"] = ["sites"]
        self.assertEqual(self.registry.unavailable_keys(), ("sites", "racks", "devices", "cables"))
        self.assertEqual(self.registry.form_fields(), {})
        scope = self.registry.scope_from_job_kwargs({})
        self.assertEqual(list(scope), [])
        self.assertEqual(scope.explanations(), [])

    def test_a_denied_type_left_off_the_form_is_not_explained_on_every_run(self):
        """Nobody could select a denied type from the form, so its absence needs no warning."""
        self.app_settings["toy_disabled_sync_objects"] = ["racks"]
        scope = self.registry.scope_from_job_kwargs({})
        self.assertEqual(list(scope), ["sites"])
        self.assertEqual(scope.explanations(), [])

    def test_a_denied_type_named_in_kwargs_is_still_refused(self):
        """Nautobot drops such a keyword argument, but the scope does not rely on that."""
        self.app_settings["toy_disabled_sync_objects"] = ["racks"]
        scope = self.registry.scope_from_job_kwargs({"sync_racks": True})
        self.assertFalse(scope.is_enabled("racks"))
        self.assertIn("'toy_disabled_sync_objects' setting", scope.explanations()[0])

    def test_from_job_kwargs_respects_configured_defaults(self):
        self.app_settings["toy_sync_devices"] = True
        self.assertTrue(self.registry.scope_from_job_kwargs({}).is_enabled("devices"))


MODEL_OBJECTS = (
    SyncableObject(key="sites", label="Sync Sites", description="Sites.", default=True, models=("site",)),
    SyncableObject(
        key="devices",
        label="Sync Devices",
        description="Devices.",
        default=True,
        requires=("sites",),
        models=("device", "platform"),
    ),
    SyncableObject(
        key="interfaces",
        label="Sync Interfaces",
        description="Interfaces.",
        default=False,
        requires=("devices",),
        models=("interface",),
    ),
)
MODEL_SETTINGS = {}
MODEL_REGISTRY = SyncScopeRegistry(
    MODEL_OBJECTS, settings=lambda: MODEL_SETTINGS, setting_prefix="model_sync_", disabled_setting="model_disabled"
)


class ScopeModelsTestCase(TestCase):
    """Test turning a scope into the DiffSync models an adapter loads."""

    def test_excluded_models_names_the_models_of_every_type_out_of_scope(self):
        scope = MODEL_REGISTRY.scope(("sites",))
        self.assertEqual(scope.excluded_models(), frozenset({"device", "platform", "interface"}))

    def test_a_type_dropped_for_its_requirements_excludes_its_models(self):
        scope = MODEL_REGISTRY.scope(("devices", "interfaces"))
        self.assertEqual(scope.excluded_models(), frozenset({"site", "device", "platform", "interface"}))

    def test_filter_top_level_keeps_order_and_unregistered_models(self):
        scope = MODEL_REGISTRY.scope(("sites",))
        self.assertEqual(scope.filter_top_level(("status", "device", "site", "platform")), ["status", "site"])

    def test_apply_sync_scope_without_a_scope_says_how_to_fix_it(self):
        """A job that forgot the mixin, or put it after `DataSource`, has no scope to apply."""

        class Adapter:  # pylint: disable=too-few-public-methods
            """An adapter class with the attributes the function narrows."""

            top_level = ["site"]

        with self.assertRaises(ValueError) as caught:
            apply_sync_scope(Adapter(), None)
        self.assertIn("SyncScopeJobMixin before DataSource", str(caught.exception))

    def test_apply_sync_scope_narrows_the_instance_only(self):
        class Adapter:  # pylint: disable=too-few-public-methods
            """An adapter class with the two attributes the function narrows."""

            top_level = ["status", "site", "device"]
            excluded_models = frozenset()

        adapter = Adapter()
        apply_sync_scope(adapter, MODEL_REGISTRY.scope(("sites",)))
        self.assertEqual(adapter.top_level, ["status", "site"])
        self.assertEqual(adapter.excluded_models, frozenset({"device", "platform", "interface"}))
        self.assertEqual(Adapter.top_level, ["status", "site", "device"])
        self.assertEqual(Adapter.excluded_models, frozenset())


class _StubJob:
    """Stand in for the parts of `DataSyncBaseJob` the mixin builds on."""

    def __init__(self):
        self.logger = mock.Mock()
        self.ran_with = None

    @classmethod
    def _get_vars(cls):
        """Return the variables a base job would."""
        return {"dryrun": "dryrun field"}

    def run(self, *args, **kwargs):  # pylint: disable=unused-argument
        """Record the arguments the run was given."""
        self.ran_with = kwargs
        return "ran"


class _ScopedJob(SyncScopeJobMixin, _StubJob):
    sync_scope_registry = MODEL_REGISTRY


class _UnscopedJob(SyncScopeJobMixin, _StubJob):
    pass


class SyncScopeJobMixinTestCase(TestCase):
    """Test adding the toggles to a job and resolving the scope of its run."""

    def test_form_fields_are_added_to_the_job_variables(self):
        self.assertEqual(list(_ScopedJob._get_vars()), ["dryrun", "sync_sites", "sync_devices", "sync_interfaces"])  # pylint: disable=protected-access

    def test_a_job_without_a_registry_gets_no_fields(self):
        self.assertEqual(list(_UnscopedJob._get_vars()), ["dryrun"])  # pylint: disable=protected-access

    def test_the_scope_is_resolved_before_the_sync_runs(self):
        job = _ScopedJob()
        self.assertIsNone(job.sync_scope)
        job.run(sync_sites=True, sync_devices=False)
        self.assertEqual(list(job.sync_scope), ["sites"])
        self.assertEqual(job.ran_with, {"sync_sites": True, "sync_devices": False})

    def test_denied_types_are_logged_once_per_run(self):
        """A denied type is not on the form, so the log is where an operator learns of it."""
        job = _ScopedJob()
        with mock.patch.dict(MODEL_SETTINGS, {"model_disabled": ["interfaces"]}):
            job.run()
        job.logger.info.assert_any_call(
            "Object types unavailable on this Nautobot instance, disabled by the '%s' setting or requiring one "
            "that is: %s",
            "model_disabled",
            "interfaces",
        )
        job.logger.warning.assert_not_called()

    def test_the_run_result_is_returned(self):
        self.assertEqual(_ScopedJob().run(), "ran")

    def test_the_scope_is_logged_with_its_explanations(self):
        job = _ScopedJob()
        job.run(sync_sites=False, sync_devices=True)
        job.logger.info.assert_called_once_with(
            "Object types in scope: %s", "sites: False, devices: False, interfaces: False"
        )
        job.logger.warning.assert_called_once_with(
            "Not syncing 'devices' as it requires 'sites', which is not in scope."
        )

    def test_a_job_without_a_registry_runs_with_no_scope(self):
        job = _UnscopedJob()
        job.run(dryrun=True)
        self.assertIsNone(job.sync_scope)
        self.assertEqual(job.ran_with, {"dryrun": True})
