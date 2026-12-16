"""Zabbix API stand-ins.

zabbix_utils builds its API methods dynamically (`zabbix.host.get` is resolved
at call time), so there is no class to spec a mock against. What matters is
that the return values have the shape Zabbix sends, which is plain JSON, so
the defaults below are dicts and lists as the API returns them.
"""

from copy import deepcopy
from unittest.mock import MagicMock

from zabbix_utils import APIRequestError, APIVersion

# Zabbix 8.0 removed these; interfaces are changed through host.update instead.
HOSTINTERFACE_WRITES_REMOVED_IN = 8.0
REMOVED_IN_8 = ("create", "update", "delete", "massadd", "massremove")


def zabbix_api(version="7.0.0", hostgroup="TestGroup") -> MagicMock:
    """A Zabbix API with one hostgroup and one template, and no hosts yet.

    `version` is wrapped in an `APIVersion`, as zabbix_utils reports it, so the
    sync's version comparisons behave as they do against a real Zabbix. A test
    that needs an existing host sets `host.get` itself, see `zabbix_host`.
    """
    zabbix = MagicMock(name="ZabbixAPI()")
    zabbix.version = APIVersion(version)
    zabbix.hostgroup.get.return_value = [{"groupid": "1", "name": hostgroup}]
    zabbix.hostgroup.create.return_value = {"groupids": ["2"]}
    zabbix.template.get.return_value = [{"templateid": "1", "name": "TestTemplate"}]
    zabbix.proxy.get.return_value = []
    zabbix.proxygroup.get.return_value = []
    zabbix.host.get.return_value = []
    zabbix.host.create.return_value = {"hostids": ["1"]}
    zabbix.host.update.return_value = {"hostids": ["42"]}
    zabbix.host.delete.return_value = [42]
    if zabbix.version >= HOSTINTERFACE_WRITES_REMOVED_IN:
        for name in REMOVED_IN_8:
            getattr(zabbix.hostinterface, name).side_effect = APIRequestError(
                f'Method not found. Incorrect method "hostinterface.{name}".'
            )
    return zabbix


def zabbix_mock(mock_zabbix_api, version="7.0.0", hostgroup="TestGroup") -> MagicMock:
    """Point the patched `RetryingZabbixAPI` class at a `zabbix_api()`."""
    zabbix = zabbix_api(version=version, hostgroup=hostgroup)
    mock_zabbix_api.return_value = zabbix
    return zabbix


# The interfaces the sync builds from FakeNetBox defaults (primary IP
# 192.168.1.1/24): SNMP for a device, agent for a VM.
SNMP_INTERFACE = {
    "interfaceid": "69",
    "type": "2",
    "main": "1",
    "useip": "1",
    "ip": "192.168.1.1",
    "dns": "",
    "port": "161",
    "details": {"version": "2", "community": "{$SNMP_COMMUNITY}", "bulk": "1"},
}
AGENT_INTERFACE = {
    "interfaceid": "69",
    "type": "1",
    "main": "1",
    "useip": "1",
    "ip": "192.168.1.1",
    "dns": "",
    "port": "10050",
}


def zabbix_host(
    hostname="test-device", status="0", hostid="42", interfaces=None
) -> list[dict]:
    """A `host.get` response for an existing host, as consistency_check reads it.

    Linked to the template and group `zabbix_api()` serves. `interfaces`
    defaults to the SNMP interface a default FakeNetBox device gets; pass
    `[AGENT_INTERFACE]` for a VM. Either way a host matching the NetBox
    defaults needs no update.
    """
    if interfaces is None:
        interfaces = [SNMP_INTERFACE]
    return [
        {
            "hostid": hostid,
            "host": hostname,
            "name": hostname,
            "parentTemplates": [{"templateid": "1"}],
            "hostgroups": [{"groupid": "1"}],
            "groups": [{"groupid": "1"}],
            "status": status,
            "interfaces": deepcopy(interfaces),
            "inventory_mode": "-1",
            "inventory": {},
            "macros": [],
            "tags": [],
            "proxy_hostid": "0",
            "proxyid": "0",
            "proxy_groupid": "0",
        }
    ]
