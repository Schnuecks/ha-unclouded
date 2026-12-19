"""Work out which automations keep working without the internet.

Every automation is walked through its triggers, conditions and actions. Each entity,
device and action it uses is traced back to the config entries behind it, and the
reach of those entries (see classify.py) decides the verdict. Scripts called from an
action are followed into their own configuration.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from homeassistant.components.automation import DATA_COMPONENT as AUTOMATIONS
from homeassistant.components.notify.legacy import NOTIFY_SERVICES
from homeassistant.core import HomeAssistant, split_entity_id, valid_entity_id
from homeassistant.exceptions import TemplateError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.template import Template
from homeassistant.loader import async_get_integrations
from homeassistant.util import slugify

from .classify import (
    EntryReach,
    Reach,
    async_classify_entries,
    effective_iot_class,
    reach_from_iot_class,
)
from .settings import async_get_settings, domain_key


class Part(StrEnum):
    """Where in an automation a dependency is used."""

    TRIGGER = "trigger"
    CONDITION = "condition"
    ACTION = "action"


class Verdict(StrEnum):
    """What happens to an automation without the internet."""

    WORKS = "works"
    # Runs, but some of its actions do not get through.
    DEGRADED = "degraded"
    FAILS = "fails"
    # Nothing known to need the internet, but some parts could not be classified.
    UNKNOWN = "unknown"


# Higher is worse; used to combine several sources into one reach.
_SEVERITY = {
    Reach.LOCAL: 0,
    Reach.INTERNAL: 0,
    Reach.UNKNOWN: 1,
    Reach.PARTIAL: 2,
    Reach.CLOUD: 3,
}
_NEEDS_INTERNET = (Reach.CLOUD, Reach.PARTIAL)
# Actions that only tell someone something.
_NOTIFY_DOMAINS = ("notify", "tts")
# Where helpers set up in YAML keep their source entities.
_SOURCE_ATTRIBUTES = (
    "_entity_id",
    "_entity_ids",
    "_sensor_source_id",
    "_source_entity_id",
)
# Keys whose entries are entity IDs, e.g. in scene.apply and scene.create.
_ENTITY_COLLECTIONS = ("entities", "snapshot_entities")
# Script actions that start other scripts given as target.
_SCRIPT_STARTERS = ("script.turn_on", "script.toggle")
# Entity IDs read in a template, e.g. states('sensor.x') or states.sensor.x.
_TEMPLATE_REFS = re.compile(
    r"(?:states|state_attr|is_state|is_state_attr|has_value|state_translated)"
    r"\(\s*['\"]([a-z_]+\.[a-z0-9_]+)['\"]"
    r"|states\.([a-z_]+\.[a-z0-9_]+)"
)
# Value used in place of one that cannot be read: a pipe filter like | float(10),
# | int(0), | default(0), | d(0), or a two-argument call like float(states(...), 10).
_PIPE_FALLBACK = re.compile(r"\|\s*(?:(?:float|int)\(\s*[^)\s]|(?:default|d)\()")
_FUNC_WRAPPER = re.compile(r"\b(?:float|int)\(\s*$")
# The script component keeps its entities under its domain, without a typed key.
SCRIPTS = "script"
_TOP_LEVEL = {
    "trigger": Part.TRIGGER,
    "triggers": Part.TRIGGER,
    "condition": Part.CONDITION,
    "conditions": Part.CONDITION,
    "action": Part.ACTION,
    "actions": Part.ACTION,
}


# Reach, reason and config entry of whatever an automation uses.
type Source = tuple[Reach, str, str | None]


@dataclass(frozen=True, slots=True)
class Dependency:
    """One thing an automation relies on."""

    part: Part
    # "entity", "device" or "action".
    kind: str
    ref: str
    reach: Reach
    # Stable key of the reason; the panel turns it into text.
    reason: str
    entry_id: str | None = None
    notification: bool = False
    # Integration behind an entity without config entry, so the user can classify it.
    integration: str | None = None
    # Read in a template that puts a fixed value in its place when it cannot be read:
    # the automation runs on, but with that value instead of the real one.
    substitute: bool = False
    # One of several alternatives in an "or" condition whose other branches work
    # locally: it does not stop the automation by itself.
    alternative: bool = False


@dataclass(slots=True)
class AutomationReport:
    """Verdict for one automation."""

    entity_id: str
    name: str
    # ID in automations.yaml, used to open the editor; None for automations without.
    config_id: str | None
    verdict: Verdict
    # True when everything that needs the internet only sends notifications.
    only_notifications: bool
    dependencies: list[Dependency] = field(default_factory=list)
    # Marked by the user as one to be told about.
    important: bool = False


def worst(reaches: Iterable[Source]) -> Source:
    result: Source | None = None
    for item in reaches:
        if result is None or _SEVERITY[item[0]] > _SEVERITY[result[0]]:
            result = item
    return result or (Reach.LOCAL, "iot_class_local", None)


def _as_list(value: Any) -> list[str]:
    """Entity or device references as a list, without templates."""
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")]
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v and "{" not in v]


class Analyzer:
    """Trace automations back to config entries. Build one per analysis run."""

    def __init__(
        self,
        hass: HomeAssistant,
        entries: list[EntryReach],
        iot_classes: dict[str, str | None],
        helpers: set[str],
        overrides: Mapping[str, str] | None = None,
        local_push: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        self.hass = hass
        self.entries = {e.entry_id: e for e in entries}
        self.iot_classes = iot_classes
        # Integrations computing entities from others (template, derivative, …).
        self.helpers = helpers
        self.overrides = overrides or {}
        # Phones seen with a local push channel (see push.py).
        self.local_push = local_push
        self._platform_entities: dict[str, dict[str, Any]] = {}
        self.ent_reg = er.async_get(hass)
        self.dev_reg = dr.async_get(hass)
        self.area_reg = ar.async_get(hass)

    # --- entities and devices -------------------------------------------------

    def _entry(self, entry_id: str) -> Source:
        if (entry := self.entries.get(entry_id)) is None:
            return Reach.UNKNOWN, "entry_missing", entry_id
        return entry.reach, entry.reason, entry_id

    def entity_reach(
        self, entity_id: str, seen: frozenset[str] = frozenset()
    ) -> Source:
        """Reach of an entity, following groups, persons and zones to their sources."""
        if entity_id in seen:
            return Reach.LOCAL, "iot_class_local", None
        seen = seen | {entity_id}
        domain = split_entity_id(entity_id)[0]
        state = self.hass.states.get(entity_id)

        if domain == "zone":
            # A zone counts the persons in it.
            persons = self.hass.states.async_entity_ids("person")
            return worst(self.entity_reach(p, seen) for p in persons)
        if domain == "person":
            trackers = state.attributes.get("device_trackers", []) if state else []
            sources = [self._tracker_reach(t, seen) for t in trackers]
            # One tracker in the home network is enough to tell home from away.
            for source in sources:
                if source[0] is Reach.LOCAL:
                    return Reach.LOCAL, "person_local_tracker", source[2]
            return worst(sources)

        platform = domain
        if entry := self.ent_reg.async_get(entity_id):
            platform = entry.platform
            if entry.config_entry_id:
                result = self._entry(entry.config_entry_id)
            else:
                result = self.integration_reach(entry.platform)
        else:
            result = self.integration_reach(domain)

        # Helpers are as dependent as the entities they are computed from.
        if (result[0] is Reach.INTERNAL or platform in self.helpers) and (
            sources := self.sources(entity_id, entry)
        ):
            return worst(self.entity_reach(s, seen) for s in sorted(sources))
        return result

    def sources(self, entity_id: str, entry: er.RegistryEntry | None) -> set[str]:
        """Entities a helper is computed from, as far as they can be found out."""
        found: set[str] = set()
        # Groups list their members.
        if state := self.hass.states.get(entity_id):
            found.update(_as_list(state.attributes.get("entity_id")))
        # Helpers set up in the UI keep their sources and templates in the entry.
        config_entry = (
            self.hass.config_entries.async_get_entry(entry.config_entry_id)
            if entry and entry.config_entry_id
            else None
        )
        if config_entry:
            self._collect_refs(config_entry.data, found)
            self._collect_refs(config_entry.options, found)
        # Helpers from YAML only keep them on the entity object. These attributes are
        # internal to Home Assistant, so a missing one just means no sources.
        platform = entry.platform if entry else None
        if entity := self._entity_object(platform, entity_id):
            info = getattr(entity, "_template_result_info", None)
            if info is not None:
                found.update(info.listeners.get("entities", ()))
            for attr in _SOURCE_ATTRIBUTES:
                found.update(_as_list(getattr(entity, attr, None)))
        found.discard(entity_id)
        return {e for e in found if valid_entity_id(e)}

    def _collect_refs(self, value: Any, found: set[str]) -> None:
        # Config entries hand out read-only mappings, not dicts.
        if isinstance(value, Mapping):
            for item in value.values():
                self._collect_refs(item, found)
        elif isinstance(value, list):
            for item in value:
                self._collect_refs(item, found)
        elif isinstance(value, str):
            if "{" in value:
                # Rendering only reads states; it tells which entities a template uses.
                try:
                    info = Template(value, self.hass).async_render_to_info()
                except TemplateError:
                    return
                found.update(info.entities)
            elif valid_entity_id(value) and (
                value in self.ent_reg.entities or self.hass.states.get(value)
            ):
                found.add(value)

    def _entity_object(self, platform: str | None, entity_id: str) -> Any:
        # Entities without a unique ID are not registered; look in every helper.
        for name in [platform] if platform else sorted(self.helpers):
            if name not in self._platform_entities:
                self._platform_entities[name] = {
                    e.entity_id: e
                    for p in async_get_platforms(self.hass, name)
                    for e in p.entities.values()
                }
            if entity := self._platform_entities[name].get(entity_id):
                return entity
        return None

    def integration_reach(self, domain: str) -> Source:
        """Reach of an entity that belongs to no config entry."""
        reach, reason = reach_from_iot_class(self.iot_classes.get(domain))
        # The user only fills gaps: a choice counts while nothing else is known.
        if reach is Reach.UNKNOWN and (
            chosen := self.overrides.get(domain_key(domain))
        ):
            return Reach(chosen), "user_override", None
        return reach, reason, None

    def integration_of(self, entity_id: str) -> str:
        """Integration providing an entity."""
        if entry := self.ent_reg.async_get(entity_id):
            return entry.platform
        return split_entity_id(entity_id)[0]

    def _tracker_reach(self, entity_id: str, seen: frozenset[str]) -> Source:
        reach, reason, entry_id = self.entity_reach(entity_id, seen)
        if (
            entry_id
            and (entry := self.entries.get(entry_id)) is not None
            and entry.domain == "mobile_app"
        ):
            # The phone reports its position over the internet while away.
            return Reach.PARTIAL, "mobile_app_presence", entry_id
        return reach, reason, entry_id

    def device_reach(self, device_id: str) -> Source:
        """Reach of a device through the config entry it belongs to."""
        if (device := self.dev_reg.async_get(device_id)) is None:
            return Reach.UNKNOWN, "device_missing", None
        if device.config_entry_id is None:
            return Reach.UNKNOWN, "entry_missing", None
        return self._entry(device.config_entry_id)

    def area_entities(self, area_id: str) -> set[str]:
        """Entities in an area, directly or through their device."""
        result = {e.entity_id for e in er.async_entries_for_area(self.ent_reg, area_id)}
        for device in dr.async_entries_for_area(self.dev_reg, area_id):
            for entry in er.async_entries_for_device(self.ent_reg, device.id):
                if entry.area_id is None:
                    result.add(entry.entity_id)
        return result

    def floor_entities(self, floor_id: str) -> set[str]:
        """Entities on a floor, through the areas on that floor."""
        result: set[str] = set()
        for area in ar.async_entries_for_floor(self.area_reg, floor_id):
            result.update(self.area_entities(area.id))
        return result

    def label_entities(self, label_id: str) -> set[str]:
        """Entities carrying a label directly, via their device or via their area."""
        result = {
            e.entity_id for e in er.async_entries_for_label(self.ent_reg, label_id)
        }
        for device in dr.async_entries_for_label(self.dev_reg, label_id):
            for entry in er.async_entries_for_device(self.ent_reg, device.id):
                result.add(entry.entity_id)
        for area in ar.async_entries_for_label(self.area_reg, label_id):
            result.update(self.area_entities(area.id))
        return result

    # --- actions --------------------------------------------------------------

    def action_reach(self, action: str) -> tuple[Reach, str, str | None, bool] | None:
        """Reach of an action itself, apart from the entities it targets."""
        domain, _, name = action.partition(".")
        notification = domain in _NOTIFY_DOMAINS
        if domain == "notify":
            if name == "send_message":
                # Targets notify.* entities, which are checked individually.
                return None
            reach, reason, entry_id = self._notify_reach(name)
            return reach, reason, entry_id, True
        # Actions of integrations with config entries, e.g. pushover or a cloud AI.
        if entries := self.hass.config_entries.async_entries(domain):
            reach, reason, entry_id = worst(self._entry(e.entry_id) for e in entries)
            return reach, reason, entry_id, notification
        return None

    def _notify_reach(self, name: str) -> Source:
        for entry in self.hass.config_entries.async_entries("mobile_app"):
            if name == f"mobile_app_{slugify(entry.data.get('device_name', ''))}":
                app_data = entry.data.get("app_data", {})
                if (
                    app_data.get("push_websocket_channel")
                    or entry.entry_id in self.local_push
                ):
                    # Local push while the phone is in the home network.
                    return Reach.PARTIAL, "mobile_app_local_push", entry.entry_id
                if "push_url" in app_data:
                    return Reach.CLOUD, "mobile_app_push_relay", entry.entry_id
                return Reach.UNKNOWN, "mobile_app_no_push", entry.entry_id
        if name == "persistent_notification":
            return Reach.INTERNAL, "iot_class_calculated", None
        if domain := self._legacy_notify_owner(name):
            if entries := self.hass.config_entries.async_entries(domain):
                return worst(self._entry(e.entry_id) for e in entries)
            return self.integration_reach(domain)
        # Newer integrations offer notify entities.
        if entry := self.ent_reg.async_get(f"notify.{name}"):
            return self.entity_reach(entry.entity_id)
        # Legacy notify services are usually named after their integration.
        for entry in self.hass.config_entries.async_entries():
            if name == entry.domain or name.startswith(f"{entry.domain}_"):
                return self._entry(entry.entry_id)
        return Reach.UNKNOWN, "notify_unknown", None

    def _legacy_notify_owner(self, name: str) -> str | None:
        """The integration that registered a legacy notify service.

        Their names come from the device or the configuration (e.g. the name of a
        TV), so they are looked up where the notify component keeps them.
        """
        for domain, services in self.hass.data.get(NOTIFY_SERVICES, {}).items():
            for service in services:
                if name == getattr(service, "_service_name", None) or name in getattr(
                    service, "registered_targets", {}
                ):
                    return domain
        return None

    # --- walking the configuration --------------------------------------------

    def walk_config(self, config: dict[str, Any]) -> list[Dependency]:
        """Collect the dependencies of an automation configuration."""
        deps, _, _ = self.walk_config_details(config)
        return deps

    def walk_config_details(
        self, config: dict[str, Any]
    ) -> tuple[list[Dependency], bool, bool]:
        """Collect dependencies plus standalone local triggers and actions."""
        deps: list[Dependency] = []
        local_trigger = False
        local_action = False
        for key, part in _TOP_LEVEL.items():
            if key not in config:
                continue
            section = config[key]
            items = section if isinstance(section, list) else [section]
            for item in items:
                before = len(deps)
                self._walk(item, part, deps, set())
                if (
                    part is Part.TRIGGER
                    and isinstance(item, dict)
                    and len(deps) == before
                ):
                    local_trigger = True
                elif (
                    part is Part.ACTION
                    and isinstance(item, dict)
                    and len(deps) == before
                    and self._is_local_standalone_action(item)
                ):
                    local_action = True
        return deps, local_trigger, local_action

    def _is_local_standalone_action(self, node: dict[str, Any]) -> bool:
        """Whether an action without entity/entry deps still acts locally."""
        action = node.get("action", node.get("service"))
        if not isinstance(action, str) or "{" in action:
            return False
        domain = action.partition(".")[0]
        if domain in (*_NOTIFY_DOMAINS, "script"):
            return False
        return not any(
            k in node or (isinstance(node.get("target"), dict) and k in node["target"])
            for k in ("entity_id", "device_id", "area_id", "floor_id", "label_id")
        )

    def _walk(
        self,
        node: Any,
        part: Part,
        deps: list[Dependency],
        scripts: set[str],
        step_action: str | None = None,
    ) -> None:
        if isinstance(node, list):
            for item in node:
                self._walk(item, part, deps, scripts, step_action)
            return
        if not isinstance(node, dict):
            return

        # An inline condition inside an action sequence stops the run if it fails.
        if (
            part is Part.ACTION
            and "condition" in node
            and "action" not in node
            and "service" not in node
        ):
            part = Part.CONDITION

        if node.get("condition") == "or" and isinstance(node.get("conditions"), list):
            self._walk_or(node["conditions"], part, deps, scripts)
            return

        action = node.get("action", node.get("service"))
        current_action = action if isinstance(action, str) else step_action
        if isinstance(action, str) and "{" not in action:
            self._add_action(action, node, part, deps, scripts)

        for key, value in node.items():
            if key == "entity_id":
                for entity_id in _as_list(value):
                    self._add_entity(entity_id, part, deps, scripts, current_action)
            elif key == "device_id":
                for device_id in _as_list(value):
                    reach, reason, entry_id = self.device_reach(device_id)
                    deps.append(
                        Dependency(part, "device", device_id, reach, reason, entry_id)
                    )
            elif key in _ENTITY_COLLECTIONS:
                # scene.apply and scene.create name their entities as keys.
                refs = list(value) if isinstance(value, (dict, list)) else []
                for entity_id in refs:
                    if isinstance(entity_id, str) and valid_entity_id(entity_id):
                        self._add_entity(entity_id, part, deps, scripts, current_action)
            elif key == "area_id":
                for area_id in _as_list(value):
                    for entity_id in sorted(self.area_entities(area_id)):
                        self._add_entity(entity_id, part, deps, scripts, current_action)
            elif key == "floor_id":
                for floor_id in _as_list(value):
                    for entity_id in sorted(self.floor_entities(floor_id)):
                        self._add_entity(entity_id, part, deps, scripts, current_action)
            elif key == "label_id":
                for label_id in _as_list(value):
                    for entity_id in sorted(self.label_entities(label_id)):
                        self._add_entity(entity_id, part, deps, scripts, current_action)
            elif isinstance(value, (dict, list)):
                child_action = current_action if key in ("target", "data") else None
                self._walk(value, part, deps, scripts, child_action)
            elif isinstance(value, str) and ("{{" in value or "{%" in value):
                self._add_template(value, part, deps)

    def _walk_or(
        self,
        branches: list[Any],
        part: Part,
        deps: list[Dependency],
        scripts: set[str],
    ) -> None:
        """Branches of an "or" condition; one working branch is enough."""
        found = []
        for branch in branches:
            branch_deps: list[Dependency] = []
            self._walk(branch, part, branch_deps, scripts)
            found.append(branch_deps)
        flat = [d for b in found for d in b]
        if any(
            all(d.reach in (Reach.LOCAL, Reach.INTERNAL) for d in b) for b in found
        ):
            flat = [
                replace(d, alternative=True) if d.reach is Reach.CLOUD else d
                for d in flat
            ]
        deps.extend(flat)

    @staticmethod
    def _has_fallback(template: str, match: re.Match[str], next_start: int) -> bool:
        """Whether this specific entity read in a template has a fallback value."""
        after = template[match.end() : next_start]
        # Stop at the end of the current Jinja expression.
        expr_end = min(
            (i for token in ("}}", "%}", "\n") if (i := after.find(token)) != -1),
            default=len(after),
        )
        tail = after[:expr_end]
        if _PIPE_FALLBACK.search(tail):
            return True
        before = template[: match.start()]
        if _FUNC_WRAPPER.search(before):
            # Wrapped like float(states('sensor.x'), 0) vs float(states('sensor.x')).
            # Skip past the closing ')' of the inner helper call, if any.
            rest = tail
            if match.group(1) is not None and (close := rest.find(")")) != -1:
                rest = rest[close + 1 :]
            if (outer := rest.find(")")) != -1 and "," in rest[:outer]:
                return True
        return False

    def _add_template(self, template: str, part: Part, deps: list[Dependency]) -> None:
        """Entities a template reads; it cannot be rendered without its variables."""
        matches = list(_TEMPLATE_REFS.finditer(template))
        for idx, match in enumerate(matches):
            entity_id = match.group(1) or match.group(2)
            reach, reason, entry_id = self.entity_reach(entity_id)
            if reach not in (*_NEEDS_INTERNET, Reach.UNKNOWN):
                continue
            next_start = (
                matches[idx + 1].start() if idx + 1 < len(matches) else len(template)
            )
            substitute = reach in _NEEDS_INTERNET and self._has_fallback(
                template, match, next_start
            )
            if substitute:
                reason = "template_substitute"
            integration = None if entry_id else self.integration_of(entity_id)
            deps.append(
                Dependency(
                    part,
                    "template",
                    entity_id,
                    reach,
                    reason,
                    entry_id,
                    integration=integration,
                    substitute=substitute,
                )
            )

    def _add_entity(
        self,
        entity_id: str,
        part: Part,
        deps: list[Dependency],
        scripts: set[str],
        step_action: str | None = None,
    ) -> None:
        if "." not in entity_id:
            return
        if (
            part is Part.ACTION
            and entity_id.startswith("script.")
            and step_action != "script.turn_off"
        ):
            self._follow_script(entity_id, part, deps, scripts)
            return
        reach, reason, entry_id = self.entity_reach(entity_id)
        integration = None if entry_id else self.integration_of(entity_id)
        notification = (
            part is Part.ACTION and split_entity_id(entity_id)[0] in _NOTIFY_DOMAINS
        )
        deps.append(
            Dependency(
                part,
                "entity",
                entity_id,
                reach,
                reason,
                entry_id,
                notification,
                integration,
            )
        )

    def _add_action(
        self,
        action: str,
        node: dict[str, Any],
        part: Part,
        deps: list[Dependency],
        scripts: set[str],
    ) -> None:
        if action.startswith("script.") and action not in _SCRIPT_STARTERS:
            self._follow_script(action, part, deps, scripts)
            return
        if (result := self.action_reach(action)) is None:
            return
        reach, reason, entry_id, notification = result
        deps.append(
            Dependency(part, "action", action, reach, reason, entry_id, notification)
        )

    def _follow_script(
        self, entity_id: str, part: Part, deps: list[Dependency], scripts: set[str]
    ) -> None:
        if entity_id in scripts or SCRIPTS not in self.hass.data:
            return
        scripts.add(entity_id)
        script = self.hass.data[SCRIPTS].get_entity(entity_id)
        if script is not None and script.raw_config:
            self._walk(script.raw_config.get("sequence", []), part, deps, scripts)


def judge(
    deps: list[Dependency],
    *,
    local_trigger: bool = False,
    local_action: bool = False,
) -> tuple[Verdict, bool]:
    """Combine the dependencies of one automation into a verdict."""
    # A substitute keeps the automation running, just on a wrong value.
    hard = [d for d in deps if not d.substitute and not d.alternative]
    triggers = [d for d in hard if d.part is Part.TRIGGER]
    conditions = [d for d in hard if d.part is Part.CONDITION]
    actions = [d for d in hard if d.part is Part.ACTION]
    affected = [d for d in deps if d.reach in _NEEDS_INTERNET]
    only_notifications = bool(affected) and all(
        d.part is Part.ACTION and d.notification for d in affected
    )

    # Triggers are alternatives: the automation is only lost when every one of them is.
    if triggers and not local_trigger and all(d.reach is Reach.CLOUD for d in triggers):
        return Verdict.FAILS, False
    # An unavailable entity in a condition usually blocks the run.
    if any(d.reach is Reach.CLOUD for d in conditions):
        return Verdict.FAILS, False
    if actions and not local_action and all(d.reach is Reach.CLOUD for d in actions):
        return Verdict.FAILS, only_notifications
    if affected:
        return Verdict.DEGRADED, only_notifications
    if any(d.reach is Reach.UNKNOWN for d in deps):
        return Verdict.UNKNOWN, False
    return Verdict.WORKS, False


async def async_build_analyzer(hass: HomeAssistant) -> Analyzer:
    """Set up an analyzer with the current classification of this instance."""
    settings = async_get_settings(hass)
    entries = await async_classify_entries(hass, settings.overrides)
    domains = {e.platform for e in er.async_get(hass).entities.values()}
    domains |= {split_entity_id(s)[0] for s in hass.states.async_entity_ids()}
    # Loaded integrations cover entities that do not exist yet, e.g. from scene.create.
    domains |= {c.partition(".")[0] for c in hass.config.components}
    integrations = await async_get_integrations(hass, domains)
    iot_classes = {d: effective_iot_class(i) for d, i in integrations.items()}
    helpers = {
        d
        for d, i in integrations.items()
        if getattr(i, "integration_type", None) == "helper"
    }
    return Analyzer(
        hass, entries, iot_classes, helpers, settings.overrides, settings.local_push
    )


async def async_analyze_automations(
    hass: HomeAssistant, analyzer: Analyzer | None = None
) -> list[AutomationReport]:
    """Analyze every automation of this instance."""
    if AUTOMATIONS not in hass.data:
        return []
    settings = async_get_settings(hass)
    analyzer = analyzer or await async_build_analyzer(hass)

    reports = []
    for automation in hass.data[AUTOMATIONS].entities:
        deps, local_trigger, local_action = analyzer.walk_config_details(
            automation.raw_config or {}
        )
        verdict, only_notifications = judge(
            deps, local_trigger=local_trigger, local_action=local_action
        )
        state = hass.states.get(automation.entity_id)
        reports.append(
            AutomationReport(
                entity_id=automation.entity_id,
                name=state.name if state else automation.entity_id,
                config_id=(automation.raw_config or {}).get("id"),
                verdict=verdict,
                only_notifications=only_notifications,
                dependencies=deps,
                important=automation.entity_id in settings.important,
            )
        )
    return sorted(reports, key=lambda r: r.entity_id)
