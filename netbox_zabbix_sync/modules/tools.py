"""A collection of tools used by several classes"""

from collections.abc import Callable
from copy import copy, deepcopy
from inspect import getmembers, isfunction
from json import JSONDecodeError, dumps, loads
from typing import Any, cast, overload

from j2ipaddr import filters as j2ipfilters  # adds IP filtering to jinja2
from jinja2 import Environment, TemplateError

from netbox_zabbix_sync.modules import jinja_filters
from netbox_zabbix_sync.modules.exceptions import HostgroupError, JinjaRenderError

PROXY_GROUPS_MINIMUM_VERSION = 7.0
HOST_GROUPS_NAMING_THRESHOLD = 6.0


def get_config_context_key(config_context: dict, path: str, default: Any = None) -> Any:
    """
    Retrieve a value from the Zabbix section of a config context using a dot-separated path.

    Args:
        config_context (dict): The full NetBox config context of an object.
        path (str): Dot-separated path to the desired key within the Zabbix section. Example: "clustering.enabled".
        default (Any, optional): Value to return if the key is not found or is None. Defaults to None.

    Returns:
        Any: The value found at the specified path, or the default if not found.
    """
    context = config_context.get("zabbix") if isinstance(config_context, dict) else None
    for key in path.split("."):
        if isinstance(context, dict) and key in context:
            context = context[key]
        else:
            return default

    if context is None:
        return default

    return context


def convert_recordset(recordset):
    """Converts netbox RecordSet to list of dicts."""
    recordlist = []
    for record in recordset:
        recordlist.append(record.__dict__)
    return recordlist


def build_path(endpoint, list_of_dicts):
    """
    Builds a path list of related parent/child items.
    This can be used to generate a joinable list to
    be used in hostgroups.
    """
    item_path = []
    itemlist = [i for i in list_of_dicts if i["name"] == endpoint]
    item = itemlist[0] if len(itemlist) == 1 else None
    if item is None:
        return []
    item_path.append(item["name"])
    while item.get("_depth", 0) > 0:
        itemlist = [i for i in list_of_dicts if i["name"] == str(item["parent"])]
        item = itemlist[0] if len(itemlist) == 1 else None
        if item is None:
            break
        item_path.append(item["name"])
    item_path.reverse()
    return item_path


def proxy_prepper(proxy_list, proxy_group_list):
    """
    Function that takes 2 lists and converts them using a
    standardized format for further processing.
    """
    output = []
    for proxy in proxy_list:
        proxy["type"] = "proxy"
        proxy["id"] = proxy["proxyid"]
        proxy["idtype"] = "proxyid"
        proxy["monitored_by"] = 1
        output.append(proxy)
    for group in proxy_group_list:
        group["type"] = "proxy_group"
        group["id"] = group["proxy_groupid"]
        group["idtype"] = "proxy_groupid"
        group["monitored_by"] = 2
        output.append(group)
    return output


def jinjafy_config_context(nb, context: dict | None = None) -> dict:
    """
    Renders Config Context through the Jinja2 templating engine

    @param nb: NetBox object to use for rendering
    @param context: Optional; Config Context to use for rendering. If not provided, will use the Zabbix key from the NetBox object's config context.
    @return: Rendered Config Context as a dictionary
    """
    # Set our context to the Zabbix key within the config context
    if not context and hasattr(nb, "config_context") and "zabbix" in nb.config_context:
        context = nb.config_context["zabbix"]
    elif not context:
        context = {}
    # Copy nb and delete the config context to prevent issues
    data = dict(copy(nb))
    if "config_context" in data:
        data.pop("config_context")

    if context and isinstance(context, dict):
        # create Jinja2 environment
        j2env = Environment(autoescape=False)  # noqa: S701
        # Load additional Jinja2 filters
        j2env.filters.update(j2ipfilters.load_all())  # j2ipaddr filters
        j2env.filters.update(getmembers(jinja_filters, isfunction))  # custom filters

        additional_context = {"nb": nb.api}

        try:
            json_string = str(dumps(context))
            # Use our Zabbix config context as the Jinja2 template
            # and render it using the objects data dictionary
            template = j2env.from_string(json_string)
            rendered_context = loads(template.render(data=data, **additional_context))

            return rendered_context
        except (JSONDecodeError, TemplateError, TypeError) as e:
            raise JinjaRenderError(e) from e

    return context


def choice_value(value):
    """
    Returns the value of a NetBox choice custom field.
    NetBox 4.7+ returns select values as {"value": ..., "label": ...}
    (and multiselect values as a list of those), where older versions
    return the bare value.
    """
    if isinstance(value, dict) and value.keys() == {"value", "label"}:
        return value["value"]
    if isinstance(value, list):
        return [choice_value(item) for item in value]
    return value


def cf_to_string(cf, key="name", logger=None):
    """
    Converts a dict custom fields to string
    """
    cf = choice_value(cf)
    if isinstance(cf, dict):
        if key in cf:
            return cf[key]
        if logger:
            logger.error(
                "Conversion of custom field failed, '%s' not found in cf dict.", key
            )
        return None
    return cf


def field_mapper(host, mapper, nbdevice, logger):
    """
    Maps NetBox field data to Zabbix properties.
    Used for Inventory, Usermacros and Tag mappings.
    """
    data = {}
    # Let's build an dict for each property in the map
    for nb_field, zbx_field in mapper.items():
        field_list = nb_field.split("/")  # convert str to list based on delimiter
        # start at the base of the dict...
        value: Any = nbdevice
        # ... and step through the dict till we find the needed value
        # Records have no .get(); indexing works on both Records and dicts.
        for item in field_list:
            try:
                value = value[item] if value else None
            except KeyError:
                value = None
        # Choice custom fields changed shape in NetBox 4.7, keep the value
        if field_list[0] == "custom_fields":
            value = choice_value(value)
        # Check if the result is usable and expected
        # We want to apply any int or float 0 values,
        # even if python thinks those are empty.
        if (value and isinstance(value, int | float | str | list | dict)) or (
            isinstance(value, int | float) and int(value) == 0
        ):
            data[zbx_field] = str(value)
        elif not value:
            # empty value should just be an empty string for API compatibility
            logger.info(
                "Host %s: NetBox lookup for '%s' returned an empty value.",
                host,
                nb_field,
            )
            data[zbx_field] = ""
        else:
            # Value is not of known type, probably not what the user expected.
            logger.info(
                "Host %s: Lookup for '%s' returned an unexpected type: it will be skipped.",
                host,
                nb_field,
            )
    logger.debug(
        "Host %s: Field mapping complete. Mapped %s field(s).",
        host,
        len(list(filter(None, data.values()))),
    )
    return data


@overload
def remove_duplicates(
    input_list: list[dict[Any, Any]],
    sortkey: str | Callable[[dict[str, Any]], str] | None = None,
): ...


@overload
def remove_duplicates(
    input_list: dict[Any, Any],
    sortkey: str | Callable[[dict[str, Any]], str] | None = None,
):
    """
    deprecated: input_list as dict is deprecated, use list of dicts instead
    """


def remove_duplicates(
    input_list: list[dict[Any, Any]] | dict[Any, Any],
    sortkey: str | Callable[[dict[str, Any]], str] | None = None,
):
    """
    Removes duplicate entries from a list and sorts the list

    sortkey: Optional; key to sort the list on. Can be a string or a callable function.
    """
    output_list = []
    if isinstance(input_list, list):
        output_list = [dict(t) for t in {tuple(d.items()) for d in input_list}]

    if sortkey and isinstance(sortkey, str):
        output_list.sort(key=lambda x: x[sortkey])

    elif sortkey and callable(sortkey):
        output_list.sort(key=cast(Any, sortkey))

    return output_list


def verify_hg_format(
    hg_format, device_cfs=None, vm_cfs=None, hg_type="dev", logger=None
):
    """
    Verifies hostgroup field format
    """
    if not device_cfs:
        device_cfs = []
    if not vm_cfs:
        vm_cfs = []
    allowed_objects = {
        "dev": [
            "location",
            "rack",
            "role",
            "manufacturer",
            "region",
            "site",
            "site_group",
            "tenant",
            "tenant_group",
            "platform",
            "cluster",
        ],
        "vm": [
            "cluster_type",
            "role",
            "manufacturer",
            "region",
            "site",
            "site_group",
            "tenant",
            "tenant_group",
            "cluster",
            "device",
            "platform",
        ],
        "cfs": {"dev": [], "vm": []},
    }
    for cf in device_cfs:
        allowed_objects["cfs"]["dev"].append(cf.name)  # type: ignore[index]
    for cf in vm_cfs:
        allowed_objects["cfs"]["vm"].append(cf.name)  # type: ignore[index]
    hg_objects = []
    if isinstance(hg_format, list):
        for f in hg_format:
            hg_objects = hg_objects + f.split("/")
    else:
        hg_objects = hg_format.split("/")
    hg_objects = sorted(set(hg_objects))
    for hg_object in hg_objects:
        if (
            hg_object not in allowed_objects[hg_type]
            and hg_object not in allowed_objects["cfs"][hg_type]  # type: ignore[index]
            and not hg_object.startswith(('"', "'"))
        ):
            e = (
                f"Hostgroup item {hg_object} is not valid. Make sure you"
                " use valid items and separate them with '/'."
            )
            if logger:
                logger.warning(e)
            raise HostgroupError(e)


def sanatize_log_output(data):
    """
    Used for the update function to Zabbix which
    shows the data that its using to update the host.
    Removes any sensitive data from the input.
    """
    if not isinstance(data, dict):
        return data
    # A deep copy: the macros and interface details are masked in place, and
    # they are the same objects that are (or will be) sent to Zabbix.
    sanitized_data = deepcopy(data)
    # Check if there are any sensitive macros defined in the data
    if "macros" in data:
        for macro in sanitized_data["macros"]:
            # Check if macro is secret type
            if not (macro["type"] == str(1) or macro["type"] == 1):
                continue
            macro["value"] = "********"
    if "ipmi_password" in sanitized_data:
        ipmi_password = sanitized_data["ipmi_password"]
        if not (ipmi_password.startswith("{$") and ipmi_password.endswith("}")):
            sanitized_data["ipmi_password"] = "********"  # noqa: S105
    # Check for interface data
    if "interfaceid" in data:
        # InterfaceID hints that this is a interface update.
        # A check is required if there are no macro's used for SNMP security parameters.
        if data.get("details"):
            for key, detail in sanitized_data["details"].items():
                # If the detail is a secret, we don't want to log it.
                if key in (
                    "authpassphrase",
                    "privpassphrase",
                    "securityname",
                    "community",
                ):
                    # Check if a macro is used.
                    # If so then logging the output is not a security issue.
                    if detail.startswith("{$") and detail.endswith("}"):
                        continue
                    # A macro is not used, so we sanitize the value.
                    sanitized_data["details"][key] = "********"
        else:
            return sanitized_data
    return sanitized_data


IP_FIELDS = ("primary_ip", "primary_ip4", "primary_ip6", "oob_ip")


def _ip_fields(nb):
    """The IP records an object has set, by field name.

    Read from the record's own attributes rather than with getattr: a field the
    object type does not have (a VM has no oob_ip) would otherwise make pynetbox
    fetch the whole object from NetBox to look for it.
    """
    present = vars(nb)
    return {field: present[field] for field in IP_FIELDS if present.get(field)}


def fetch_ips(netbox, objects, chunk_size: int = 100) -> dict:
    """
    Fetches the full IP records that the IP fields of many objects point to.

    One list call per chunk replaces a detail call per IP.
    @return: IP records by ID, to pass to extend_ips
    """
    ids = sorted({ip.id for nb in objects for ip in _ip_fields(nb).values()})
    lookup = {}
    for start in range(0, len(ids), chunk_size):
        for ip in netbox.ipam.ip_addresses.filter(id=ids[start : start + chunk_size]):
            lookup[ip.id] = ip
    return lookup


def extend_ips(nb, ip_lookup: dict | None = None):
    """
    Extends IP fields for NetBox objects.

    IPs found in ip_lookup (full IP records by ID, see fetch_ips) are used as
    they are; any other IP is fetched from NetBox.
    """
    for field, ip in _ip_fields(nb).items():
        if ip_lookup and ip.id in ip_lookup:
            setattr(nb, field, ip_lookup[ip.id])
        else:
            ip.full_details()
