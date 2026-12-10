from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from importlib import import_module
from logging import Logger
from types import NoneType
from typing import Any, Final, cast

from pynetbox import api as NetBoxAPI  # noqa: N812
from zabbix_utils import ZabbixAPI


class Sync:
    """Placeholder for the Sync class used in BaseExtension.__init__."""

    zabbix: "ZabbixAPI"
    netbox: "NetBoxAPI"
    config: dict[str, Any]
    logger: "Logger"


@dataclass(frozen=True, slots=True, eq=False)
class HookSpec[In, Out]:
    """
    Typed identifier for a hook point.
    """

    name: str
    input_type: type[In]
    output_type: type[Out]

    def bind(self, callback: Callable[[In], Out]) -> "ExtensionHook[In, Out]":
        """Attach a callback to this hook. The callback is checked against In -> Out."""
        return ExtensionHook(self, callback)


@dataclass(frozen=True, slots=True)
class ExtensionHook[In, Out]:
    """A callback bound to a hook point. Create through ``HookSpec.bind``."""

    hook: HookSpec[In, Out]
    callback: Callable[[In], Out]


# --- Hook payloads -----------------------------------------------------------
# One payload object per hook instead of positional (dict, str, int): fields are
# named, and adding a field later does not break existing extensions.


@dataclass(slots=True)
class DeviceSyncPayload:
    # Placeholder field names: rename to what these values actually are.
    device: dict[str, Any]
    name: str
    id: int


@dataclass(slots=True)
class SyncEndPayload:
    zabbix_templates: list[dict]
    zabbix_groups: list[dict]
    zabbix_proxies: list[dict]


# --- Hook registry -----------------------------------------------------------


class Hooks:
    """All available hook points. Used like an Enum: ``Hooks.DEVICE_PRE_SYNC``."""

    SYNC_START: Final = HookSpec("sync_start", dict, NoneType)
    SYNC_END: Final = HookSpec("sync_end", SyncEndPayload, NoneType)

    # These currently serve as examples to illustrate how to define hook points and designing extensions.

    # Pre device synchronization, returned dict is merged into the device context.
    DEVICE_PRE_SYNC: Final = HookSpec("device_pre_sync", DeviceSyncPayload, dict)

    # Post device synchronization, param dict is the synchronized device.
    DEVICE_POST_SYNC: Final = HookSpec("device_post_sync", dict, dict)
    DEVICE_MAP: Final = HookSpec("device_map", list[str], list[str])


class BaseExtension(ABC):
    """
    Extension base class for all extensions.

    Extensions allow for additional sync operations within the NetBox-Zabbix Sync
    operation. It gives you access to the internal mechanisms and data structures
    used during the sync process.
    """

    __zabbix: "ZabbixAPI"
    __netbox: "NetBoxAPI"
    __config: dict[str, Any]
    __logger: "Logger"

    def __init__(self, sync: "Sync", settings: dict[str, Any] | None = None):
        """
        :param sync: The sync this extension is part of.
        :param settings: This extension's settings from the "extensions" config.
        """
        self.__zabbix = sync.zabbix
        self.__netbox = sync.netbox
        self.__config = settings if settings is not None else {}
        self.__logger = sync.logger

    @property
    @abstractmethod
    def hooks(self) -> Sequence[ExtensionHook[Any, Any]]:
        """Return the hooks provided by this extension, created with ``HookSpec.bind``."""
        return []

    @property
    def _zabbix(self) -> "ZabbixAPI":
        return self.__zabbix

    @property
    def _netbox(self) -> "NetBoxAPI":
        return self.__netbox

    @property
    def _config(self) -> dict[str, Any]:
        return self.__config

    @property
    def _logger(self) -> "Logger":
        return self.__logger


def run_hook[In, Out](
    hook: HookSpec[In, Out], payload: In, extensions: Iterable[BaseExtension]
) -> list[Out]:
    """Run every callback registered for ``hook`` and collect the results."""
    results: list[Out] = []
    for extension in extensions:
        for registered in extension.hooks:
            if registered.hook is hook:
                # Safe: bind() guarantees a callback matches its own hook's types.
                callback = cast(Callable[[In], Out], registered.callback)
                results.append(callback(payload))
    return results


class ExtensionConfig:
    def __init__(self, name: str, extension: type[BaseExtension], enabled: bool = True):
        self.name = name
        self.extension = extension
        self.enabled = enabled

    # Placeholder for extension configuration fields
    name: str
    enabled: bool = True
    extension: type[BaseExtension]


def load_extensions(
    modules: Iterable[str], logger: "Logger"
) -> dict[str, ExtensionConfig]:
    """
    Import extensions by module name, as listed in the "extensions" config.

    Each module provides its ExtensionConfig as ``extension_config``. The
    result is keyed by module name, which is also the key of the extension's
    settings, so it can be passed to ``Sync.register_extensions`` as it is.
    Modules that fail to import or provide no ``extension_config`` are logged
    and skipped.
    """
    loaded: dict[str, ExtensionConfig] = {}
    for module_name in modules:
        try:
            module = import_module(module_name)
        except Exception:
            logger.exception("Failed to load extension %s", module_name)
            continue
        extension_config = getattr(module, "extension_config", None)
        if not isinstance(extension_config, ExtensionConfig):
            logger.error(
                "Extension %s has no 'extension_config' to load it with.", module_name
            )
            continue
        loaded[module_name] = extension_config
    return loaded
