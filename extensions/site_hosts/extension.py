"""
Creates and updates a Zabbix host for every NetBox site.

A deliberately small counterpart of the device sync. A site host is defined
entirely by SITE_MAPPING, rendered with Jinja2 for each site, and has no
interfaces. A site is linked to its Zabbix host by the technical host name.
"""

from dataclasses import dataclass, field, fields
from functools import cached_property
from logging import Logger
from typing import Any

from jinja2 import Environment, TemplateError
from pynetbox.core.response import Record
from zabbix_utils import APIRequestError

from netbox_zabbix_sync.modules.extensions.base_extension import (
    BaseExtension,
    Hooks,
    SyncEndPayload,
)

# SITE_MAPPING is applied on top of this, key by key.
DEFAULT_SITE_MAPPING: dict[str, Any] = {
    "host": "{{ site.slug }}",
    "name": "{{ site.name }}",
    "groups": ["Sites"],
}

MACRO_TYPES = {"text": "0", "secret": "1", "vault": "2"}
INVENTORY_MODES = {"disabled": -1, "manual": 0, "automatic": 1}
INVENTORY_DISABLED = INVENTORY_MODES["disabled"]


@dataclass(frozen=True)
class SiteHostSettings:
    SYNC_SITES: bool = True
    SITE_FILTER: dict[str, Any] = field(default_factory=dict)
    SITE_MAPPING: dict[str, Any] = field(default_factory=dict)
    CREATE_HOSTGROUPS: bool = True
    INVENTORY_MODE: str = "automatic"

    @classmethod
    def from_dict(cls, settings: dict[str, Any], logger: Logger) -> "SiteHostSettings":
        names = {f.name for f in fields(cls)}
        if unknown := sorted(set(settings) - names):
            logger.warning("Site hosts: ignoring unknown setting(s) %s.", unknown)
        values = {k: v for k, v in settings.items() if k in names and v is not None}
        if "INVENTORY_MODE" in values:
            mode = str(values["INVENTORY_MODE"]).strip().lower()
            if mode not in INVENTORY_MODES:
                logger.warning(
                    "Site hosts: unknown INVENTORY_MODE '%s', expected one of %s. "
                    "Using '%s'.",
                    values["INVENTORY_MODE"],
                    list(INVENTORY_MODES),
                    cls.INVENTORY_MODE,
                )
                mode = cls.INVENTORY_MODE
            values["INVENTORY_MODE"] = mode
        result = cls(**values)
        if result.inventory_mode == INVENTORY_DISABLED and result.mapping.get(
            "inventory"
        ):
            logger.warning(
                "Site hosts: INVENTORY_MODE is 'disabled', ignoring the inventory "
                "in SITE_MAPPING."
            )
        return result

    @property
    def inventory_mode(self) -> int:
        """The Zabbix inventory_mode value of INVENTORY_MODE."""
        return INVENTORY_MODES[self.INVENTORY_MODE]

    @property
    def mapping(self) -> dict[str, Any]:
        return {**DEFAULT_SITE_MAPPING, **self.SITE_MAPPING}


def jinja_environment() -> Environment:
    """A Jinja2 environment with the filters config context rendering has."""
    environment = Environment(autoescape=False)  # noqa: S701 - renders Zabbix values, not HTML
    return environment


def render(value: Any, environment: Environment, context: dict[str, Any]) -> Any:
    """Render every string in the mapping, dictionary keys included."""
    if isinstance(value, str):
        return environment.from_string(value).render(context)
    if isinstance(value, dict):
        return {
            render(k, environment, context): render(v, environment, context)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [render(v, environment, context) for v in value]
    return value


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _names(value: Any, nested: bool = False) -> list[str]:
    """Unique, non-empty names. Nested names lose the empty parts that fields
    without a value leave behind, so "Sites//AMS" becomes "Sites/AMS"."""
    names = (str(name).strip() for name in _as_list(value))
    if nested:
        names = ("/".join(p.strip() for p in n.split("/") if p.strip()) for n in names)
    return list(dict.fromkeys(name for name in names if name))


def _tags(value: Any) -> list[dict[str, str]]:
    """Tags from {tag: value}, where a list of values gives a tag per value."""
    if not isinstance(value, dict):
        raise ValueError("'tags' must be a dictionary of tag names and values")
    tags = {
        (str(tag).strip(), str(tag_value))
        for tag, tag_values in value.items()
        for tag_value in _as_list(tag_values)
        if str(tag).strip()
    }
    return [{"tag": tag, "value": tag_value} for tag, tag_value in sorted(tags)]


def _macros(value: Any) -> list[dict[str, str]]:
    """Usermacros from {macro: value} or {macro: {value, type, description}}."""
    if not isinstance(value, dict):
        raise ValueError("'macros' must be a dictionary of macro names and values")
    macros = []
    for macro, macro_value in value.items():
        properties = (
            macro_value if isinstance(macro_value, dict) else {"value": macro_value}
        )
        macro_type = str(properties.get("type", "text")).lower()
        if macro_type not in MACRO_TYPES:
            raise ValueError(f"macro {macro} has unknown type '{macro_type}'")
        macros.append(
            {
                "macro": str(macro),
                "value": str(properties.get("value") or ""),
                "type": MACRO_TYPES[macro_type],
                "description": str(properties.get("description") or ""),
            }
        )
    return macros


def _comparable_macros(macros: list[dict]) -> dict[str, tuple]:
    """Macros as Zabbix returns them, which is without the value of secrets."""
    return {
        m["macro"]: (
            str(m.get("type", "0")),
            m.get("description", ""),
            None if str(m.get("type")) == MACRO_TYPES["secret"] else m.get("value"),
        )
        for m in macros
    }


@dataclass
class SiteHost:
    """The Zabbix host a site should have, rendered from the mapping."""

    site: Record
    host: str
    name: str
    groups: list[str]
    templates: list[str]
    tags: list[dict[str, str]]
    macros: list[dict[str, str]]
    inventory_mode: int
    inventory: dict[str, str]

    @classmethod
    def from_mapping(
        cls,
        site: Record,
        mapping: dict[str, Any],
        inventory_mode: int = INVENTORY_MODES["automatic"],
    ) -> "SiteHost":
        host = str(mapping.get("host") or "").strip()
        inventory = mapping.get("inventory") or {}
        if not isinstance(inventory, dict):
            raise ValueError("'inventory' must be a dictionary of inventory fields")
        if inventory_mode == INVENTORY_DISABLED:
            # A host without inventory cannot have inventory fields.
            inventory = {}
        return cls(
            site=site,
            host=host,
            name=str(mapping.get("name") or "").strip() or host,
            groups=_names(mapping.get("groups"), nested=True),
            templates=_names(mapping.get("templates")),
            tags=_tags(mapping.get("tags") or {}),
            macros=_macros(mapping.get("macros") or {}),
            inventory_mode=inventory_mode,
            inventory={
                str(k): "" if v is None else str(v) for k, v in inventory.items()
            },
        )

    def create_params(self, groupids: list[str], templateids: list[str]) -> dict:
        params: dict[str, Any] = {
            "host": self.host,
            "name": self.name,
            "groups": [{"groupid": groupid} for groupid in groupids],
            "templates": [{"templateid": templateid} for templateid in templateids],
            "tags": self.tags,
            "macros": self.macros,
            "inventory_mode": self.inventory_mode,
        }
        if self.inventory:
            params["inventory"] = self.inventory
        return params

    def update_params(
        self, current: dict, groupids: list[str], templateids: list[str]
    ) -> dict:
        """The host.update parameters for what differs from the Zabbix host."""
        changes: dict[str, Any] = {}
        if current["name"] != self.name:
            changes["name"] = self.name

        current_groups = current.get("hostgroups") or current.get("groups") or []
        if {g["groupid"] for g in current_groups} != set(groupids):
            changes["groups"] = [{"groupid": groupid} for groupid in groupids]

        current_templates = {t["templateid"] for t in current["parentTemplates"]}
        if current_templates != set(templateids):
            changes["templates"] = [{"templateid": t} for t in templateids]
            if stale := current_templates - set(templateids):
                changes["templates_clear"] = [{"templateid": t} for t in sorted(stale)]

        current_tags = {(t["tag"], t["value"]) for t in current["tags"]}
        if current_tags != {(t["tag"], t["value"]) for t in self.tags}:
            changes["tags"] = self.tags

        if _comparable_macros(current["macros"]) != _comparable_macros(self.macros):
            changes["macros"] = self.macros

        if str(current["inventory_mode"]) != str(self.inventory_mode):
            changes["inventory_mode"] = self.inventory_mode

        if self.inventory:
            # Zabbix sends a list when inventory is disabled.
            current_inventory = current.get("inventory") or {}
            if not isinstance(current_inventory, dict) or any(
                current_inventory.get(k) != v for k, v in self.inventory.items()
            ):
                changes["inventory"] = self.inventory
        return changes

class SiteHostExtension(BaseExtension):
    """Creates and updates a Zabbix host for every NetBox site."""

    @property
    def hooks(self):
        return [Hooks.SYNC_END.bind(self.sync_site_hosts)]

    @cached_property
    def settings(self) -> SiteHostSettings:
        return SiteHostSettings.from_dict(self._config, self._logger)

    def sync_site_hosts(self, payload: SyncEndPayload) -> None:
        if not self.settings.SYNC_SITES:
            self._logger.info("SYNC_SITES is not enabled, skipping site hosts.")
            return
        hosts = self._site_hosts()
        if not hosts:
            self._logger.info("No sites to create Zabbix hosts for.")
            return
        existing = self._zabbix_hosts(hosts)
        groupids = self._hostgroup_ids(hosts, payload.zabbix_groups)
        templateids = {t["name"]: t["templateid"] for t in payload.zabbix_templates}
        for host in hosts:
            self._sync_host(host, existing.get(host.host), groupids, templateids)
        self._logger.info("Finished processing %d site host(s).", len(hosts))

    def _site_group_traversed(self, group_obj: Record) -> str:
        path = []
        while group_obj:
            path.insert(0, group_obj.name)
            group_obj = group_obj.parent
        return "/".join(path)


    def _site_hosts(self) -> list[SiteHost]:
        """Render the mapping for every site, skipping sites that fail."""
        environment = jinja_environment()
        hosts: dict[str, SiteHost] = {}
        for site in self._netbox.dcim.sites.filter(**self.settings.SITE_FILTER):
            try:
                mapping = render(
                    self.settings.mapping,
                    environment,
                    {"site": site, "site_group_traversed": self._site_group_traversed(site.group), "nb": self._netbox},
                )
                host = SiteHost.from_mapping(
                    site, mapping, self.settings.inventory_mode
                )
            except (TemplateError, ValueError) as e:
                self._logger.error("Site %s: invalid SITE_MAPPING: %s", site.name, e)
                continue
            if not host.host:
                self._logger.warning("Site %s: rendered an empty host name.", site.name)
                continue
            if host.host in hosts:
                self._logger.warning(
                    "Site %s: host name %s is already used by site %s, skipping.",
                    site.name,
                    host.host,
                    hosts[host.host].site.name,
                )
                continue
            hosts[host.host] = host
        return list(hosts.values())

    def _zabbix_hosts(self, hosts: list[SiteHost]) -> dict[str, dict]:
        """The existing Zabbix hosts of these site hosts, by host name."""
        query: dict[str, Any] = {
            "filter": {"host": [host.host for host in hosts]},
            "output": ["hostid", "host", "name", "inventory_mode"],
            # selectGroups for Zabbix < 6.2, selectHostGroups for newer versions.
            "selectGroups": ["groupid"],
            "selectHostGroups": ["groupid"],
            "selectParentTemplates": ["templateid"],
            "selectTags": ["tag", "value"],
            "selectMacros": ["macro", "value", "type", "description"],
        }
        if inventory_fields := sorted({f for host in hosts for f in host.inventory}):
            query["selectInventory"] = inventory_fields
        return {h["host"]: h for h in self._zabbix.host.get(**query)}  # type: ignore

    def _hostgroup_ids(
        self, hosts: list[SiteHost], zabbix_groups: list[dict]
    ) -> dict[str, str]:
        """Host group IDs by name, creating the missing groups when allowed."""
        groupids = {group["name"]: group["groupid"] for group in zabbix_groups}
        if not self.settings.CREATE_HOSTGROUPS:
            return groupids
        wanted = dict.fromkeys(group for host in hosts for group in host.groups)
        for name in (group for group in wanted if group not in groupids):
            try:
                result = self._zabbix.hostgroup.create(name=name)  # type: ignore
            except APIRequestError as e:
                self._logger.error("Hostgroup '%s': unable to create: %s", name, e)
                continue
            groupids[name] = result["groupids"][0]
            # Shared with the rest of the sync, so later hooks see the group too.
            zabbix_groups.append({"groupid": groupids[name], "name": name})
            self._logger.info("Hostgroup '%s': created in Zabbix.", name)
        return groupids

    def _ids(
        self, host: SiteHost, kind: str, names: list[str], ids: dict[str, str]
    ) -> list[str] | None:
        """The IDs for these names, or None (logged) when one is not in Zabbix."""
        if missing := [name for name in names if name not in ids]:
            self._logger.warning(
                "Host %s: %s(s) %s not found in Zabbix, skipping.",
                host.host,
                kind,
                missing,
            )
            return None
        return [ids[name] for name in names]

    def _sync_host(
        self,
        host: SiteHost,
        current: dict | None,
        groupids: dict[str, str],
        templateids: dict[str, str],
    ) -> None:
        if not host.groups:
            self._logger.warning("Host %s: has no hostgroups, skipping.", host.host)
            return
        host_groupids = self._ids(host, "hostgroup", host.groups, groupids)
        host_templateids = self._ids(host, "template", host.templates, templateids)
        if host_groupids is None or host_templateids is None:
            return
        try:
            if current is None:
                result = self._zabbix.host.create(  # type: ignore
                    **host.create_params(host_groupids, host_templateids)
                )
                self._logger.info(
                    "Host %s: created in Zabbix for site %s (ID:%s).",
                    host.host,
                    host.site.name,
                    result["hostids"][0],
                )
                return
            changes = host.update_params(current, host_groupids, host_templateids)
            if not changes:
                self._logger.debug("Host %s: in-sync.", host.host)
                return
            self._zabbix.host.update(hostid=current["hostid"], **changes)  # type: ignore
            # Only the changed fields are logged: macro values may be secret.
            self._logger.info("Host %s: updated %s.", host.host, sorted(changes))
        except APIRequestError as e:
            self._logger.error("Host %s: Zabbix returned an error: %s", host.host, e)
