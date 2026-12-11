"""Per object type controls over what a sync covers.

A job registers each object type it can synchronize once, as a `SyncableObject`, and builds a
`SyncScopeRegistry` from them. The job form, the scope a run works from, and the administrative deny
list are all derived from that single registration.

Two rules make the toggles safe to act on:

* A toggle must gate **both** adapters. Loading an object type from Nautobot but not from the other
  system makes every existing record look absent from the source, which a sync would then delete.
* A type whose parent is disabled is disabled with it, because it has nothing to attach to. The
  `requires` field records those edges and `SyncScope` closes over them.

A job can either check the scope itself in each adapter, or name the DiffSync models each object type
covers in `models` and call `apply_sync_scope()` on both adapters. That narrows each adapter's
`top_level` and sets its `excluded_models`, which `nautobot_ssot.contrib.NautobotAdapter` honours for
child models too. `SyncScopeJobMixin` adds the form fields to a job and resolves the scope of a run.
"""

import keyword
from dataclasses import dataclass, field
from typing import Callable, ClassVar, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Tuple

from nautobot.apps.jobs import BooleanVar


@dataclass(frozen=True)
class SyncableObject:
    """An object type whose synchronization can be turned on and off independently."""

    key: str
    label: str
    description: str
    default: bool
    requires: Tuple[str, ...] = field(default=())
    # DiffSync model names (`_modelname`) this object type covers, for `apply_sync_scope()`.
    models: Tuple[str, ...] = field(default=())

    @property
    def field_name(self) -> str:
        """Name of the job form field and of the job keyword argument."""
        return f"sync_{self.key}"


def validate_registry(syncables: Iterable[SyncableObject]) -> Dict[str, SyncableObject]:
    """Index the registry by key, rejecting a registration that could never work.

    A duplicate key would collapse two object types into one form field, and a `requires` entry
    naming an unregistered type would never be satisfied, silently disabling whatever declared it. A
    key that is not a Python identifier, or is a keyword, would make an unusable form field and job
    keyword argument. All of these are mistakes worth failing at import rather than at sync time.
    """
    by_key: Dict[str, SyncableObject] = {}
    for syncable in syncables:
        if not syncable.key.isidentifier() or keyword.iskeyword(syncable.key):
            raise ValueError(f"Object type key {syncable.key!r} must be a Python identifier that is not a keyword")
        if syncable.key in by_key:
            raise ValueError(f"Duplicate object type {syncable.key!r}")
        by_key[syncable.key] = syncable
    for syncable in by_key.values():
        for required in syncable.requires:
            if required not in by_key:
                raise ValueError(f"{syncable.key!r} requires unknown object type {required!r}")
    return by_key


class SyncScopeRegistry:
    """The object types one job can turn on and off, and where their settings come from.

    `settings` is called each time a setting is read rather than read once, so that a change to the
    app's settings, or a test patching them, takes effect without rebuilding the registry.
    """

    def __init__(
        self,
        syncables: Iterable[SyncableObject],
        *,
        settings: Callable[[], Mapping],
        setting_prefix: str,
        disabled_setting: str,
        scope_factory: Optional[Callable[["SyncScopeRegistry", Iterable[str]], "SyncScope"]] = None,
    ):
        """Build a registry, validating the registrations.

        Args:
            syncables: The object types, in the order they appear on the job form.
            settings: Returns the app settings the defaults and the deny list are read from.
            setting_prefix: Prefix of the settings key that overrides an object type's default; the
                key is the prefix followed by the object type's key.
            disabled_setting: Settings key holding the object types that may not be selected at all.
            scope_factory: Builds a run's scope from this registry and the selected object types.
                Defaults to `SyncScope`; a job that wants its own scope class, for example one with
                attribute access to its toggles, passes one here.
        """
        self.syncables: Tuple[SyncableObject, ...] = tuple(syncables)
        self._by_key: Dict[str, SyncableObject] = validate_registry(self.syncables)
        self._settings = settings
        self.setting_prefix = setting_prefix
        self.disabled_setting = disabled_setting
        self._scope_factory = scope_factory or SyncScope

    def setting_name(self, syncable: SyncableObject) -> str:
        """Return the settings key that overrides this object type's default selection."""
        return f"{self.setting_prefix}{syncable.key}"

    def default_selection(self, syncable: SyncableObject) -> bool:
        """Return the default form selection, which the app settings may override."""
        return bool(self._settings().get(self.setting_name(syncable), syncable.default))

    def form_field(self, syncable: SyncableObject) -> BooleanVar:
        """Return the job form field for this object type."""
        description = syncable.description
        if syncable.requires:
            required = " and ".join(f"'{key}'" for key in syncable.requires)
            verb = "is" if len(syncable.requires) == 1 else "are"
            description = f"{description} Skipped unless {required} {verb} also selected."
        return BooleanVar(default=self.default_selection(syncable), label=syncable.label, description=description)

    def is_registered(self, key: str) -> bool:
        """Return whether the named object type has a scope toggle at all."""
        return key in self._by_key

    def disabled_keys(self) -> Tuple[str, ...]:
        """Return the object types an administrator has denied for this Nautobot instance."""
        configured = self._settings().get(self.disabled_setting) or ()
        return tuple(key for key in configured if key in self._by_key)

    def unavailable_keys(self) -> Tuple[str, ...]:
        """Return the denied object types, and every type that requires one of them, directly or in turn."""
        unavailable = set(self.disabled_keys())
        changed = True
        while changed:
            changed = False
            for syncable in self.syncables:
                if syncable.key not in unavailable and any(key in unavailable for key in syncable.requires):
                    unavailable.add(syncable.key)
                    changed = True
        return tuple(syncable.key for syncable in self.syncables if syncable.key in unavailable)

    def selectable_objects(self) -> Tuple[SyncableObject, ...]:
        """Return the object types that may appear on the job form.

        A type that requires a denied type is left off too, since it could never be in scope.
        """
        unavailable = self.unavailable_keys()
        return tuple(syncable for syncable in self.syncables if syncable.key not in unavailable)

    def form_fields(self) -> Dict[str, BooleanVar]:
        """Return the job form fields for every selectable object type."""
        return {syncable.field_name: self.form_field(syncable) for syncable in self.selectable_objects()}

    def field_order(self) -> Tuple[str, ...]:
        """Return the job form field names, for `Meta.field_order`.

        Names every registered object type rather than only the selectable ones, so that ordering does
        not depend on settings. Django's `order_fields` ignores names it does not find.
        """
        return tuple(syncable.field_name for syncable in self.syncables)

    def enabled_keys_from_job_kwargs(self, kwargs: Mapping) -> Iterator[str]:
        """Return the object types a job's keyword arguments select.

        An object type missing from `kwargs` falls back to its default. A scheduled run created before
        the object type existed misses it that way, and so does an API call that omits the toggle on
        Nautobot 3.3 and later, which fills in the declared default. Nautobot 3.1 and 3.2 pass `False`
        for a toggle an API call omits, so there it is unselected.

        An object type left off the form, because it is denied or requires a denied type, falls back to
        unselected: Nautobot refuses an API call that names it, and drops it from stored keyword
        arguments, such as an old schedule's.
        """
        unavailable = set(self.unavailable_keys())
        return (
            syncable.key
            for syncable in self.syncables
            if kwargs.get(
                syncable.field_name, False if syncable.key in unavailable else self.default_selection(syncable)
            )
        )

    def scope(self, enabled: Iterable[str]) -> "SyncScope":
        """Return the scope for the object types selected."""
        return self._scope_factory(self, enabled)

    def scope_from_job_kwargs(self, kwargs: Mapping) -> "SyncScope":
        """Return the scope a job's keyword arguments select."""
        return self.scope(self.enabled_keys_from_job_kwargs(kwargs))


class SyncScope:
    """The object types one run of the sync covers.

    Resolved once from the submitted job form, then read by both adapters so that they cannot
    disagree about what is in scope. Ask it with `scope.is_enabled("cables")`.
    """

    def __init__(self, registry: SyncScopeRegistry, enabled: Iterable[str]):
        """Build a scope from the object types selected, closing over `requires` and the deny list."""
        self._registry = registry
        self._enabled = {key for key in enabled if registry.is_registered(key)}
        self._denied_by_settings = set(registry.disabled_keys()) & self._enabled
        self._enabled -= self._denied_by_settings
        self._disabled_by_parent = self._close_over_requirements()

    def _close_over_requirements(self) -> Dict[str, Tuple[str, ...]]:
        """Drop every object type whose requirements are not met, repeating until nothing changes.

        Iterates rather than walking the graph once so that a chain collapses in full: turning a
        parent off has to take its children with it, and their children with those.
        """
        dropped: Dict[str, Tuple[str, ...]] = {}
        while True:
            newly_dropped = {
                syncable.key: unmet
                for syncable in self._registry.syncables
                if syncable.key in self._enabled
                and (unmet := tuple(key for key in syncable.requires if key not in self._enabled))
            }
            if not newly_dropped:
                return dropped
            self._enabled -= set(newly_dropped)
            dropped.update(newly_dropped)

    def is_enabled(self, key: str) -> bool:
        """Return whether the named object type is in scope."""
        return key in self._enabled

    def covers(self, key: str) -> bool:
        """Return whether this run syncs the named object type at all.

        A type with no toggle is always covered, which is what lets a caller ask one question of a key
        that may or may not be registered.
        """
        return not self._registry.is_registered(key) or key in self._enabled

    def __iter__(self) -> Iterator[str]:
        """Iterate the object types in scope, in registration order."""
        return (syncable.key for syncable in self._registry.syncables if syncable.key in self._enabled)

    def __repr__(self) -> str:
        """Return a representation naming the object types in scope."""
        return f"{type(self).__name__}({', '.join(self) or 'nothing'})"

    def describe(self) -> str:
        """Return a one line summary of what is in scope, for the job log."""
        return ", ".join(f"{syncable.key}: {self.is_enabled(syncable.key)}" for syncable in self._registry.syncables)

    def excluded_models(self) -> FrozenSet[str]:
        """Return the DiffSync model names of the object types out of scope."""
        return frozenset(
            model
            for syncable in self._registry.syncables
            if syncable.key not in self._enabled
            for model in syncable.models
        )

    def filter_top_level(self, top_level: Iterable[str]) -> List[str]:
        """Return `top_level` without the DiffSync models of the object types out of scope."""
        excluded = self.excluded_models()
        return [model for model in top_level if model not in excluded]

    def explanations(self) -> List[str]:
        """Return a message for each object type dropped for a reason the operator did not choose.

        A selection silently doing nothing is the failure worth reporting: an operator who ticked a
        type and got nothing should be told which other type decided that.
        """
        messages = []
        for key in sorted(self._denied_by_settings):
            messages.append(
                f"Not syncing '{key}' as it is disabled for this Nautobot instance by the "
                f"'{self._registry.disabled_setting}' setting."
            )
        for key, unmet in sorted(self._disabled_by_parent.items()):
            required = ", ".join(f"'{name}'" for name in unmet)
            messages.append(f"Not syncing '{key}' as it requires {required}, which is not in scope.")
        return messages


def apply_sync_scope(adapter, scope: SyncScope) -> None:
    """Narrow an adapter to the DiffSync models in scope, before it loads.

    Sets the adapter's `top_level` and `excluded_models` on the instance, leaving the class attributes,
    which every run in the worker shares, untouched. `nautobot_ssot.contrib.NautobotAdapter` honours
    both, including for child models. Any other adapter has to check them in its own `load()`.

    Apply the same scope to both adapters. A top-level model removed from only one adapter's `top_level`
    is skipped by the diff, but a child model one adapter loads and the other does not looks absent
    from one side, and the sync deletes it from the target, or tries to create it there again. So does
    any model that one adapter's `load()` skips while it is still in `top_level`.
    """
    if scope is None:
        raise ValueError(
            "apply_sync_scope() needs the run's scope. Put SyncScopeJobMixin before DataSource or DataTarget "
            "in the job's bases, set its sync_scope_registry, and call this from the job's run."
        )
    adapter.top_level = scope.filter_top_level(adapter.top_level)
    adapter.excluded_models = scope.excluded_models()


class SyncScopeJobMixin:
    """Add a registry's toggles to a sync job's form, and resolve the scope of each run.

    Put it before `DataSource` or `DataTarget` in the bases, and set `sync_scope_registry`. The scope of
    a run is resolved into `self.sync_scope`, and logged, when the mixin's `run()` is reached, before the
    base `run()` loads the adapters. A job that overrides `run()` therefore has it only after calling
    `super().run()`, while its `load_source_adapter()` and `load_target_adapter()` always have it.
    """

    sync_scope_registry: ClassVar[Optional[SyncScopeRegistry]] = None

    def __init__(self, *args, **kwargs):
        """Initialize the job with no scope, until a run resolves one."""
        super().__init__(*args, **kwargs)
        self.sync_scope: Optional[SyncScope] = None

    @classmethod
    def _get_vars(cls):
        """Add a form field for each object type the registry lets an operator select."""
        got_vars = super()._get_vars()
        if cls.sync_scope_registry is not None:
            got_vars.update(cls.sync_scope_registry.form_fields())
        return got_vars

    def run(self, *args, **kwargs):
        """Resolve and log the scope of this run, then run the sync."""
        if self.sync_scope_registry is not None:
            self.sync_scope = self.sync_scope_registry.scope_from_job_kwargs(kwargs)
            self.log_sync_scope(self.sync_scope)
        return super().run(*args, **kwargs)

    def log_sync_scope(self, scope: SyncScope) -> None:
        """Log what is in scope, what an administrator has made unavailable, and why any selected type is not."""
        self.logger.info("Object types in scope: %s", scope.describe())
        unavailable = self.sync_scope_registry.unavailable_keys() if self.sync_scope_registry is not None else ()
        if unavailable:
            self.logger.info(
                "Object types unavailable on this Nautobot instance, disabled by the '%s' setting or "
                "requiring one that is: %s",
                self.sync_scope_registry.disabled_setting,
                ", ".join(unavailable),
            )
        for explanation in scope.explanations():
            self.logger.warning(explanation)
