"""
Module for parsing configuration from the top level config.py file
"""

from importlib import util
from logging import getLogger
from os import environ, path
from pathlib import Path

logger = getLogger(__name__)

# PLEASE NOTE: This is a defaults config file. Please do NOT make any edits in this file!
# You should create your own config.py and it will overwrite the default config.

DEFAULT_CONFIG = {
    "templates_config_context": False,
    "templates_config_context_overrule": False,
    "template_cf": "zabbix_template",
    "device_cf": "zabbix_hostid",
    "proxy_cf": False,
    "proxy_group_cf": False,
    "clustering": False,
    "oob_sync": False,
    "create_hostgroups": True,
    "create_journal": False,
    "sync_vms": False,
    "sync_devices": True,
    "vm_hostgroup_format": "cluster_type/cluster/role",
    "full_proxy_sync": False,
    "zabbix_device_removal": ["Decommissioning", "Inventory"],
    "zabbix_device_disable": ["Offline", "Planned", "Staged", "Failed"],
    "hostgroup_format": "site/manufacturer/role",
    "traverse_regions": False,
    "traverse_site_groups": False,
    "traverse_roles": False,
    "nb_device_filter": {"name__n": "null"},
    "nb_vm_filter": {"name__n": "null"},
    "inventory_mode": "disabled",
    "inventory_sync": False,
    "extended_virtual_chassis": False,
    "extended_ips": False,
    "prefer_dns": False,
    "preferred_ip": "auto",
    "device_inventory_map": {
        "asset_tag": "asset_tag",
        "virtual_chassis/name": "chassis",
        "status/label": "deployment_status",
        "location/name": "location",
        "latitude": "location_lat",
        "longitude": "location_lon",
        "comments": "notes",
        "name": "name",
        "rack/name": "site_rack",
        "serial": "serialno_a",
        "device_type/model": "type",
        "device_type/manufacturer/name": "vendor",
        "oob_ip/address": "oob_ip",
    },
    "vm_inventory_map": {
        "status/label": "deployment_status",
        "comments": "notes",
        "name": "name",
    },
    "usermacro_sync": False,
    "device_usermacro_map": {
        "serial": "{$HW_SERIAL}",
        "role/name": "{$DEV_ROLE}",
        "display_url": "{$NB_URL}",
        "id": "{$NB_ID}",
    },
    "vm_usermacro_map": {
        "memory": "{$TOTAL_MEMORY}",
        "role/name": "{$DEV_ROLE}",
        "display_url": "{$NB_URL}",
        "id": "{$NB_ID}",
    },
    "tag_sync": False,
    "tag_lower": True,
    "tag_name": "NetBox",
    "tag_value": "name",
    "device_tag_map": {
        "site/name": "site",
        "rack/name": "rack",
        "platform/name": "target",
    },
    "vm_tag_map": {
        "site/name": "site",
        "cluster/name": "cluster",
        "platform/name": "target",
    },
    "description_dt_format": "%Y-%m-%d %H:%M:%S",
    "description": "static",
    "render_config_context": False,
    "skip_version_check": False,
    "zabbix_fetch_batch_size": 100,
    "zabbix_create_batch_size": 50,
    "zabbix_update_batch_size": 100,
    "netbox_batch_size": 100,
    "netbox_threading": True,
    "log_file": None,
    "log_rotation": True,
    "log_console": True,
    "log_handlers": None,
    "extensions": {},
}


def load_config(config_file=None):
    """Returns combined config from all sources"""
    # Overwrite default config with config file.
    # Default config file is config.py but can be overridden by providing a different file path.
    conf = load_config_file(
        config_default=DEFAULT_CONFIG,
        config_file=config_file if config_file else "config.py",
    )
    # Overwrite default config and config.py with environment variables
    for key in conf:
        value_setting = load_env_variable(key)
        if value_setting is not None:
            conf[key] = parse_env_value(key, value_setting)
    return conf


def parse_env_value(key, value):
    """
    Converts the text of an environment variable for boolean and integer settings.
    Other values, such as "full" for usermacro_sync or a custom field
    name for proxy_cf, are returned unchanged.
    """
    if not isinstance(value, str):
        return value
    default = DEFAULT_CONFIG.get(key)
    text = value.strip()
    if isinstance(default, bool):
        booleans = {"true": True, "1": True, "yes": True, "on": True}
        booleans |= {"false": False, "0": False, "no": False, "off": False}
        return booleans.get(text.lower(), value)
    # bool is a subclass of int, so booleans are handled above.
    if isinstance(default, int) and text.lstrip("-").isdigit():
        return int(text)
    return value


def load_env_variable(config_environvar):
    """Returns config from environment variable"""
    prefix = "NBZX_"
    config_environvar = prefix + config_environvar.upper()
    if config_environvar in environ:
        return environ[config_environvar]
    return None


def load_config_file(config_default, config_file="config.py"):
    """Returns config from config.py file"""

    # Find the script path and config file next to it.
    script_dir = path.dirname(path.dirname(path.dirname(path.abspath(__file__))))
    config_path = Path(path.join(script_dir, config_file))

    # If the script directory is not found, try the current working directory
    if not config_path.exists():
        config_path = Path(config_file)

    # If both checks fail then fallback to the default config
    if not config_path.exists():
        return config_default

    dconf = config_default.copy()
    # Dynamically import the config module
    spec = util.spec_from_file_location("config", config_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load config from {config_path}")
    config_module = util.module_from_spec(spec)
    spec.loader.exec_module(config_module)
    # Update DEFAULT_CONFIG with variables from the config module
    for key in dconf:
        if hasattr(config_module, key):
            dconf[key] = getattr(config_module, key)
    return dconf
