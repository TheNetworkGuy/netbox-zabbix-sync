"""Core component of the sync process"""

import ssl
from collections.abc import Mapping
from logging import DEBUG, Logger
from os import environ
from pprint import pformat
from typing import Any

from pynetbox.core.query import RequestError as NetBoxRequestError
from requests.exceptions import ConnectionError as RequestsConnectionError
from zabbix_utils import APIRequestError, ProcessingError

from netbox_zabbix_sync.modules.api_clients import (
    ObjectCachingSession,
    RetryingNetBoxAPI,
    RetryingZabbixAPI,
)
from netbox_zabbix_sync.modules.device import PhysicalDevice
from netbox_zabbix_sync.modules.exceptions import JinjaRenderError, SyncError
from netbox_zabbix_sync.modules.extensions.base_extension import (
    BaseExtension,
    ExtensionConfig,
    Hooks,
    SyncEndPayload,
    run_hook,
)
from netbox_zabbix_sync.modules.host import Host
from netbox_zabbix_sync.modules.host_creates import HostCreateQueue
from netbox_zabbix_sync.modules.host_updates import HostUpdateQueue
from netbox_zabbix_sync.modules.journal import JournalQueue
from netbox_zabbix_sync.modules.logging import get_logger
from netbox_zabbix_sync.modules.settings import DEFAULT_CONFIG
from netbox_zabbix_sync.modules.tools import (
    PROXY_GROUPS_MINIMUM_VERSION,
    convert_recordset,
    extend_ips,
    fetch_ips,
    jinjafy_config_context,
    proxy_prepper,
    verify_hg_format,
)
from netbox_zabbix_sync.modules.virtual_machine import VirtualMachine
from netbox_zabbix_sync.modules.zabbix_hosts import ZabbixHostLookup


class Sync:
    """
    Class that hosts the main sync process.
    This class is used to connect to NetBox and Zabbix and run the sync process.
    """

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        logger: Logger | None = None,
    ):
        """
        Docstring for __init__

        :param self: Description
        :param config: Description
        :param logger: Optional logger to use instead of the NetBox-Zabbix-sync logger
        """
        self.logger: Logger = logger if logger else get_logger()
        self.netbox = None
        self.zabbix = None
        self.nb_version = None

        default_config = DEFAULT_CONFIG.copy()

        combined_config = {
            **default_config,
            **(config if config else {}),
        }

        self.config: dict[str, Any] = combined_config

        self.host_creates = HostCreateQueue(
            self.zabbix,
            self.logger,
            batch_size=self.config["zabbix_create_batch_size"],
            netbox_batch_size=self.config["netbox_batch_size"],
        )
        self.host_updates = HostUpdateQueue(
            self.zabbix,
            self.logger,
            batch_size=self.config["zabbix_update_batch_size"],
        )
        self.zabbix_hosts = ZabbixHostLookup(
            self.zabbix,
            self.logger,
            inventory_fields=self._inventory_fields(),
            batch_size=self.config["zabbix_fetch_batch_size"],
        )
        self.journals = None
        self._extensions: dict[str, BaseExtension] = {}

    def register_extensions(self, extensions: Mapping[str, ExtensionConfig]):
        """
        Register extensions, replacing any registered before.

        :param extensions: Extensions by the key of their settings in the
            "extensions" config, which is the module they were loaded from
            (see load_extensions). Each extension gets the settings under its key.
        """
        settings = self.config.get("extensions") or {}
        self._extensions = {}
        for key, extension_config in extensions.items():
            if not extension_config.enabled:
                continue
            self._extensions[key] = extension_config.extension(
                self,  # ty: ignore[invalid-argument-type]
                settings.get(key) or {},
            )

        if self._extensions:
            self.logger.info(
                "Registered extensions: %s",
                [ext.__class__.__name__ for ext in self._extensions.values()],
            )

    @property
    def extensions(self) -> list[BaseExtension]:
        return list(self._extensions.values())

    def _combine_filters(self, config_filter, method_filter):
        """
        Combine filters from config and method parameters.
        Method parameters will overwrite config filters if there are overlaps.
        """
        # Check if method filter is provided,
        # if not return config filter directly
        combined_filter = config_filter.copy()
        if method_filter:
            combined_filter.update(method_filter)
        return combined_filter

    def _validate_netbox_token(self, token: str, nb_version: str) -> bool:
        """Validate the format of the NetBox token based on the NetBox version.
        :param token: The NetBox token to validate.
        :param nb_version: The version of NetBox being used.
        :return: True if the token format is valid for the given NetBox version, False otherwise.
        """
        support_token_url = (
            "https://netboxlabs.com/docs/netbox/integrations/rest-api/#v1-and-v2-tokens"  # noqa: S105
        )
        token_prefix = "nbt_"  # noqa: S105
        nb_v2_support_version = "4.5"
        v2_token = bool(token.startswith(token_prefix) and "." in token)
        v2_error_token = bool(token.startswith(token_prefix) and "." not in token)
        # Check if the token is passed without a proper key.token format
        if v2_error_token:
            self.logger.error(
                "It looks like an invalid v2 token was passed. For more info, see %s",
                support_token_url,
            )
            return False
        # Warning message for Netbox token v1 with Netbox v4.5 and higher
        if not v2_token and nb_version >= nb_v2_support_version:
            self.logger.warning(
                "Using Netbox v1 token format. "
                "Consider updating to a v2 token. For more info, see %s",
                support_token_url,
            )
        elif v2_token and nb_version < nb_v2_support_version:
            self.logger.error(
                "Using Netbox v2 token format with Netbox version lower than 4.5. "
                "Revert to v1 token or upgrade Netbox to 4.5 or higher. For more info, see %s",
                support_token_url,
            )
            return False
        elif v2_token and nb_version >= nb_v2_support_version:
            self.logger.debug("Using NetBox v2 token format.")
        else:
            self.logger.debug("Using NetBox v1 token format.")
        return True

    def connect(
        self,
        nb_host,
        nb_token,
        zbx_host,
        zbx_user=None,
        zbx_pass=None,
        zbx_token=None,
        skip_version_check=False,
    ):
        """
        Connect to NetBox and Zabbix APIs using provided credentials and settings.

        :param nb_host: NetBox host URL
        :param nb_token: NetBox API token
        :param zbx_host: Zabbix host URL
        :param zbx_user: Zabbix username
        :param zbx_pass: Zabbix password
        :param zbx_token: Zabbix API token
        :param skip_version_check: Whether to skip version checking
        """
        # Initialize Netbox API connection
        # With threading, pynetbox fetches the pages of a paginated list in parallel.
        netbox = RetryingNetBoxAPI(
            nb_host,
            token=nb_token,
            threading=bool(self.config["netbox_threading"]),
        )
        try:
            # Get NetBox version
            nb_version = netbox.version
            # Test API access by attempting to access a basic endpoint
            # This will catch authorization errors early
            netbox.dcim.devices.count()
            self.logger.debug("NetBox version is %s.", nb_version)
            self.netbox = netbox
            self.nb_version = str(nb_version)

            self.journals = JournalQueue(
                self.netbox.extras.journal_entries,
                self.logger,
                batch_size=self.config["netbox_batch_size"],
            )

        except RequestsConnectionError as e:
            self.logger.error(
                "Unable to connect to NetBox with URL %s. Please check the URL and status of NetBox. %s",
                nb_host,
                e,
            )
            return False
        except NetBoxRequestError as nb_error:
            e = f"NetBox returned the following error: {nb_error}."
            self.logger.error(e)
            return False
        # Check Netbox API token format based on NetBox version
        if not self._validate_netbox_token(nb_token, self.nb_version):
            return False
        # Set Zabbix API
        if (zbx_pass or zbx_user) and zbx_token:
            e = (
                "Both ZABBIX_PASS, ZABBIX_USER and ZABBIX_TOKEN environment variables are set. "
                "Please choose between token or password based authentication."
            )
            self.logger.error(e)
            return False
        try:
            ssl_ctx = ssl.create_default_context()

            # If a custom CA bundle is set for pynetbox (requests), also use it for the Zabbix API
            if environ.get("REQUESTS_CA_BUNDLE", None):
                ssl_ctx.load_verify_locations(environ["REQUESTS_CA_BUNDLE"])
            if not zbx_token:
                self.logger.debug("Using user/password authentication for Zabbix API.")
                self.zabbix = RetryingZabbixAPI(
                    zbx_host,
                    user=zbx_user,
                    password=zbx_pass,
                    ssl_context=ssl_ctx,
                    skip_version_check=skip_version_check,
                )
            else:
                self.logger.debug("Using token authentication for Zabbix API.")
                self.zabbix = RetryingZabbixAPI(
                    zbx_host,
                    token=zbx_token,
                    ssl_context=ssl_ctx,
                    skip_version_check=skip_version_check,
                )
            self.zabbix.check_auth()
            self.logger.debug("Zabbix version is %s.", self.zabbix.version)
        except (APIRequestError, ProcessingError) as zbx_error:
            e = f"Zabbix returned the following error: {zbx_error}."
            self.logger.error(e)
            return False
        return True

    def logout(self):
        """
        Logout from Zabbix API
        """
        if self.zabbix:
            self.zabbix.logout()
            self.logger.debug("Logged out from Zabbix API.")
            return True
        return False

    def _object_cache(self, enabled: bool) -> None:
        """Turn the NetBox object cache on (emptied) or off for a sync run."""
        session = getattr(self.netbox, "http_session", None)
        if not isinstance(session, ObjectCachingSession):
            return
        if enabled:
            session.enable_cache()
        else:
            session.disable_cache()

    def _inventory_fields(self) -> set[str]:
        """The Zabbix inventory fields the consistency checks compare."""
        if not self.config["inventory_sync"]:
            return set()
        fields = set()
        if self.config["sync_devices"]:
            fields.update(self.config["device_inventory_map"].values())
        if self.config["sync_vms"]:
            fields.update(self.config["vm_inventory_map"].values())
        return fields

    def _linked_hostids(self, nb_objects) -> list:
        """
        Zabbix host IDs of the NetBox objects that get a consistency check.

        Objects in a removal state are left out: their host is deleted rather
        than checked. A secondary cluster member is still listed, which costs a
        host in the batch fetch at most.
        """
        cf = self.config["device_cf"]
        return [
            nb.custom_fields.get(cf)
            for nb in nb_objects
            if nb.custom_fields.get(cf)
            and nb.status.label not in self.config["zabbix_device_removal"]
        ]

    def _render_config_context(self, host, nb_obj):
        """
        Render config context with Jinja2 if enabled.
        Returns False if rendering failed and the host should be skipped.
        """
        # Test that we have config context rendering enabled and that they `zabbix` key is in the config context
        # Return True if rendering is disabled or the `zabbix` key is not present, as we don't need to render in those cases
        if (
            not self.config["render_config_context"]
            or "zabbix" not in nb_obj.config_context
        ):
            return True

        self.logger.debug(
            "Host %s: *EXPERIMENTAL* Rendering config context with Jinja2.",
            host.name,
        )

        try:
            rendered_context = jinjafy_config_context(nb_obj)
        except JinjaRenderError as e:
            self.logger.exception(
                "Host %s: Skipping due to error while rendering config context: %s",
                host.name,
                e,
            )
            self.logger.debug(
                "Host %s: Source Config Context:\n%s",
                host.name,
                pformat(nb_obj.config_context),
            )
            return False

        if isinstance(rendered_context, dict):
            host.config_context["zabbix"] = rendered_context
        else:
            self.logger.error(
                "Host %s: Skipping due to unknown issue while rendering config context.",
                host.name,
            )
            return False

        return True

    def _is_cluster_secondary(self, device: PhysicalDevice) -> bool:
        """
        A secondary member's Zabbix ID can still point to the cluster host
        (e.g. after a failover), so it must never trigger a removal.
        """
        return bool(
            self.config["clustering"]
            and device.is_cluster()
            and device.get_cluster_master() != device.id
        )

    def _remove_host(self, host: Host) -> bool:
        """
        Delete the host from Zabbix if its status is in zabbix_device_removal.
        Runs before the IP/template/hostgroup checks, which removal doesn't need.
        Returns True if the host was in a removal state.
        """
        if host.status not in self.config["zabbix_device_removal"]:
            return False
        if isinstance(host, PhysicalDevice) and self._is_cluster_secondary(host):
            return False
        if host.zabbix_id:
            host.cleanup()
            self.logger.info("Host %s: cleanup complete", host.name)
        else:
            self.logger.info(
                "Host %s: Skipping since this host is not in the active state.",
                host.name,
            )
        return True

    def _sync_host(
        self,
        host: Host,
        zabbix_groups: list[dict],
        zabbix_templates: list[dict],
        zabbix_proxy_list: list[dict],
    ):
        """
        Handle the shared sync steps for any Host (device or VM):
        inventory, usermacros, tags, disabled state, hostgroup creation,
        and Zabbix create or consistency check.
        """
        host.set_inventory(host.nb)
        host.set_usermacros()
        host.set_tags()

        if host.status in self.config["zabbix_device_disable"]:
            host.zabbix_state = 1

        if self.config["create_hostgroups"]:
            for group in host.create_zbx_hostgroup(zabbix_groups):
                zabbix_groups.append(group)

        if host.zabbix_id:
            host.zabbix_obj = self.zabbix_hosts.get(host.zabbix_id)
            try:
                host.consistency_check(
                    zabbix_groups,
                    zabbix_templates,
                    zabbix_proxy_list,
                    self.config["full_proxy_sync"],
                    self.config["create_hostgroups"],
                )
            finally:
                # Changes found before a check failed part-way are still sent,
                # as they were when every change was pushed to Zabbix at once.
                self.host_updates.add(host)
            return
        create_data = host.prepare_create(
            zabbix_groups,
            zabbix_templates,
            zabbix_proxy_list,
            name_exists=self.host_creates.name_exists,
        )
        if create_data is not None:
            self.host_creates.add(host, create_data)

    def start(self, device_filter=None, vm_filter=None):
        """
        Run the NetBox to Zabbix sync process.
        """
        if not self.netbox or not self.zabbix:
            self.logger.error(
                "Not able to start sync: No connection to NetBox or Zabbix API."
            )
            return False

        if not self.nb_version:
            self.logger.error("NetBox version is not set. Cannot proceed with sync.")
            return False

        # Related NetBox objects are fetched once per run instead of per host.
        self._object_cache(enabled=True)
        # New hosts are created in batches.
        self.host_creates = HostCreateQueue(
            self.zabbix,
            self.logger,
            batch_size=self.config["zabbix_create_batch_size"],
            netbox_batch_size=self.config["netbox_batch_size"],
        )
        # Host updates found by the consistency checks are sent in batches.
        self.host_updates = HostUpdateQueue(
            self.zabbix,
            self.logger,
            batch_size=self.config["zabbix_update_batch_size"],
        )

        device_cfs = []
        vm_cfs = []
        # Create API call to get all custom fields which are on the device objects
        if self.config["sync_devices"]:
            device_cfs = list(
                self.netbox.extras.custom_fields.filter(
                    type=["text", "object", "select"], object_type="dcim.device"
                )
            )
            # Check if the provided Hostgroup layout is valid
            verify_hg_format(
                self.config["hostgroup_format"],
                device_cfs=device_cfs,
                hg_type="dev",
                logger=self.logger,
            )
        if self.config["sync_vms"]:
            vm_cfs = list(
                self.netbox.extras.custom_fields.filter(
                    type=["text", "object", "select"],
                    object_type="virtualization.virtualmachine",
                )
            )
            verify_hg_format(
                self.config["vm_hostgroup_format"],
                vm_cfs=vm_cfs,
                hg_type="vm",
                logger=self.logger,
            )
        # Set API parameter mapping based on API version
        proxy_name = (
            "host" if self.zabbix.version < PROXY_GROUPS_MINIMUM_VERSION else "name"
        )
        # Get all Zabbix and NetBox data
        netbox_devices = []
        netbox_vms = []
        if self.config["sync_devices"]:
            dev_filter_combined = self._combine_filters(
                self.config["nb_device_filter"], device_filter
            )
            netbox_devices = list(
                self.netbox.dcim.devices.filter(**dev_filter_combined)
            )
        if self.config["sync_vms"]:
            vm_filter_combined = self._combine_filters(
                self.config["nb_vm_filter"], vm_filter
            )
            netbox_vms = list(
                self.netbox.virtualization.virtual_machines.filter(**vm_filter_combined)
            )
        netbox_site_groups = convert_recordset(self.netbox.dcim.site_groups.all())
        netbox_regions = convert_recordset(self.netbox.dcim.regions.all())
        netbox_roles = convert_recordset(self.netbox.dcim.device_roles.all())
        # Journal entries are collected and created in bulk.
        self.journals = JournalQueue(
            self.netbox.extras.journal_entries,
            self.logger,
            batch_size=self.config["netbox_batch_size"],
        )
        netbox_journals = self.journals
        # With extended_ips, fetch every host's IPs in bulk rather than one by one.
        ip_lookup = {}
        if self.config["extended_ips"]:
            ip_lookup = fetch_ips(self.netbox, [*netbox_devices, *netbox_vms])
        zabbix_groups = self.zabbix.hostgroup.get(  # type: ignore
            output=["groupid", "name"]
        )
        zabbix_templates = self.zabbix.template.get(  # type: ignore
            output=["templateid", "name"]
        )
        zabbix_proxies = self.zabbix.proxy.get(  # type: ignore
            output=["proxyid", proxy_name]
        )

        # Set empty list for proxy processing Zabbix <= 6
        zabbix_proxygroups = []
        if self.zabbix.version >= PROXY_GROUPS_MINIMUM_VERSION:
            zabbix_proxygroups = self.zabbix.proxygroup.get(  # type: ignore
                output=["proxy_groupid", "name"]
            )

        # Sanitize proxy data
        if proxy_name == "host":
            for proxy in zabbix_proxies:
                proxy["name"] = proxy.pop("host")

        # Prepare list of all proxy and proxy_groups
        zabbix_proxy_list = proxy_prepper(zabbix_proxies, zabbix_proxygroups)

        # The linked Zabbix hosts are fetched in batches, in the order below.
        self.zabbix_hosts = ZabbixHostLookup(
            self.zabbix,
            self.logger,
            inventory_fields=self._inventory_fields(),
            batch_size=self.config["zabbix_fetch_batch_size"],
        )
        self.zabbix_hosts.plan(
            [*self._linked_hostids(netbox_vms), *self._linked_hostids(netbox_devices)]
        )

        run_hook(
            Hooks.SYNC_START,
            {
                "zabbix_groups": zabbix_groups,
                "zabbix_templates": zabbix_templates,
                "zabbix_proxies": zabbix_proxies,
                "zabbix_proxygroups": zabbix_proxygroups,
            },
            self.extensions,
        )

        for nb_vm in netbox_vms:
            try:
                vm = VirtualMachine(
                    nb_vm,
                    self.zabbix,
                    netbox_journals,
                    self.nb_version,
                    self.config["create_journal"],
                    self.logger,
                    config=self.config,
                )
                self.logger.debug("Host %s: Started operations on VM.", vm.name)
                if self._remove_host(vm):
                    continue
                if nb_vm.site:
                    nb_vm.site.full_details()
                if self.config["extended_ips"]:
                    self.logger.debug("Host %s: Extending IP information.", vm.name)
                    extend_ips(nb_vm, ip_lookup)
                if not self._render_config_context(vm, nb_vm):
                    continue
                vm.set_ips()
                vm.set_vm_template()
                vm.set_hostgroup(
                    self.config["vm_hostgroup_format"],
                    netbox_site_groups,
                    netbox_regions,
                    netbox_roles,
                )
                # Formatting the record is costly, so only do it when it is logged.
                if self.logger.isEnabledFor(DEBUG):
                    self.logger.debug(
                        "Host %s: NetBox data:\n%s", vm.name, pformat(dict(nb_vm))
                    )
                if not vm.zbx_template_names:
                    continue
                if not vm.hostgroups:
                    self.logger.warning(
                        "Host %s: has no valid hostgroups, Skipping this host...",
                        vm.name,
                    )
                    continue
                self._sync_host(vm, zabbix_groups, zabbix_templates, zabbix_proxy_list)
            except SyncError:
                pass

        for nb_device in netbox_devices:
            try:
                device = PhysicalDevice(
                    nb_device,
                    self.zabbix,
                    netbox_journals,
                    self.nb_version,
                    self.config["create_journal"],
                    self.logger,
                    config=self.config,
                )
                self.logger.debug("Host %s: Started operations on device.", device.name)
                if self._remove_host(device):
                    continue
                if nb_device.site:
                    nb_device.site.full_details()
                if (
                    self.config["extended_virtual_chassis"]
                    and nb_device.virtual_chassis
                ):
                    self.logger.debug(
                        "Host %s: Extending virtual chassis information.", device.name
                    )
                    nb_device.virtual_chassis.full_details()
                    if "members" in dict(nb_device.virtual_chassis):
                        for member in nb_device.virtual_chassis.members:
                            member.full_details()
                if self.config["extended_ips"]:
                    self.logger.debug("Host %s: Extending IP information.", device.name)
                    extend_ips(nb_device, ip_lookup)
                if not self._render_config_context(device, nb_device):
                    continue
                device.set_ips()
                device.set_template(
                    self.config["templates_config_context"],
                    self.config["templates_config_context_overrule"],
                )
                device.set_hostgroup(
                    self.config["hostgroup_format"],
                    netbox_site_groups,
                    netbox_regions,
                    netbox_roles,
                )
                device.set_ipmi()
                # Formatting the record is costly, so only do it when it is logged.
                if self.logger.isEnabledFor(DEBUG):
                    self.logger.debug(
                        "Host %s: NetBox data:\n%s",
                        device.name,
                        pformat(dict(nb_device)),
                    )
                if not device.zbx_template_names:
                    continue
                if not device.hostgroups:
                    self.logger.warning(
                        "Host %s: has no valid hostgroups, Skipping this host...",
                        device.name,
                    )
                    continue
                if device.is_cluster() and self.config["clustering"]:
                    if device.promote_primary_device():
                        self.logger.info(
                            "Host %s: is part of cluster and primary.", device.name
                        )
                        if not device.zabbix_id:
                            device.adopt_cluster_host(
                                self.netbox.dcim.devices.filter(
                                    virtual_chassis_id=nb_device.virtual_chassis.id
                                )
                            )
                    else:
                        self.logger.info(
                            "Host %s: Is part of cluster but not primary. Skipping this host...",
                            device.name,
                        )
                        continue
                self._sync_host(
                    device, zabbix_groups, zabbix_templates, zabbix_proxy_list
                )
            except SyncError:
                pass
        # Send what is still waiting for a full batch. Journals go last, as
        # the host creates and updates add entries of their own.
        self.host_creates.flush()
        self.host_updates.flush()
        self.journals.flush()
        self._object_cache(enabled=False)

        run_hook(
            Hooks.SYNC_END,
            SyncEndPayload(
                zabbix_groups=zabbix_groups,
                zabbix_templates=zabbix_templates,
                zabbix_proxies=zabbix_proxy_list,
            ),
            self.extensions,
        )

        return True
