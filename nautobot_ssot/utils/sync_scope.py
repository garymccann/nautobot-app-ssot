"""Per object type controls over what a sync covers.

A job registers each object type it can synchronize once, as a `SyncableObject`, and builds a
`SyncScopeRegistry` from them. The job form, the scope a run works from, and the administrative deny
list are all derived from that single registration.

Two rules make the toggles safe to act on:

* A toggle must gate **both** adapters. Loading an object type from Nautobot but not from the other
  system makes every existing record look absent from the source, which a sync would then delete.
* A type whose parent is disabled is disabled with it, because it has nothing to attach to. The
  `requires` field records those edges and `SyncScope` closes over them.
"""

import keyword
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

from nautobot.apps.jobs import BooleanVar


@dataclass(frozen=True)
class SyncableObject:
    """An object type whose synchronization can be turned on and off independently."""

    key: str
    label: str
    description: str
    default: bool
    requires: Tuple[str, ...] = field(default=())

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

    def selectable_objects(self) -> Tuple[SyncableObject, ...]:
        """Return the object types that may appear on the job form."""
        denied = self.disabled_keys()
        return tuple(syncable for syncable in self.syncables if syncable.key not in denied)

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
        """
        return (
            syncable.key
            for syncable in self.syncables
            if kwargs.get(syncable.field_name, self.default_selection(syncable))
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
