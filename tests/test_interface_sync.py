"""How interface changes on an existing host reach Zabbix.

Zabbix 8.0 removed hostinterface.create/update/delete. Interfaces are changed
through host.update instead, which works the same on every supported release
(6.0 and later), so every test runs against 6.0, 7.0 and 8.0. The fake Zabbix
rejects the removed methods when it reports 8.0, just as the real API does.
"""

import unittest
from unittest.mock import patch

from zabbix_utils import APIRequestError

from netbox_zabbix_sync.modules.core import Sync
from tests.fakes import (
    SNMP_INTERFACE,
    FakeNetBox,
    connect,
    netbox_mock,
    zabbix_host,
    zabbix_mock,
)

VERSIONS = ("6.0.0", "7.0.0", "8.0.0")
HOSTGROUP = "TestSite/TestManufacturer/Switch"

SNMP = SNMP_INTERFACE
JMX = {
    "interfaceid": "70",
    "type": "4",
    "main": "1",
    "useip": "1",
    "ip": "10.0.0.9",
    "dns": "",
    "port": "12345",
}
# An OOB interface needs a type that differs from the main (SNMP) interface.
OOB_JMX_CONTEXT = {"zabbix": {"oob_interface_type": 4}}


class TestInterfaceSync(unittest.TestCase):
    def sync(self, version, zabbix_interfaces, config=None, **device_fields):
        """Sync one device whose Zabbix host has `zabbix_interfaces`."""
        netbox = FakeNetBox()
        device = netbox.device(custom_fields={"zabbix_hostid": 42}, **device_fields)
        host = zabbix_host(interfaces=zabbix_interfaces)
        with (
            patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI") as nb_api,
            patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI") as zbx_api,
        ):
            netbox_mock(nb_api, netbox, devices=[device])
            zabbix = zabbix_mock(zbx_api, version=version, hostgroup=HOSTGROUP)
            zabbix.host.get.return_value = host
            self.configure(zabbix)
            syncer = Sync(config)
            connect(syncer)
            syncer.start()
        return zabbix

    def configure(self, zabbix):
        """Hook for a test to adjust the fake Zabbix before the sync runs."""

    def interface_calls(self, zabbix):
        return [
            c.kwargs["interfaces"]
            for c in zabbix.host.update.call_args_list
            if "interfaces" in c.kwargs
        ]

    def assert_no_hostinterface_writes(self, zabbix):
        for name in ("create", "update", "delete", "massadd", "massremove"):
            getattr(zabbix.hostinterface, name).assert_not_called()

    def test_in_sync_interface_is_left_alone(self):
        for version in VERSIONS:
            with self.subTest(version=version):
                zabbix = self.sync(version, [SNMP])
                self.assertEqual(self.interface_calls(zabbix), [])
                self.assert_no_hostinterface_writes(zabbix)

    def test_changed_address_is_updated_in_place(self):
        """Only the changed field is sent, keyed by interfaceid, so the
        interface (and every item bound to it) is kept rather than replaced."""
        for version in VERSIONS:
            with self.subTest(version=version):
                zabbix = self.sync(version, [{**SNMP, "ip": "10.9.9.9"}])
                self.assertEqual(
                    self.interface_calls(zabbix),
                    [[{"interfaceid": "69", "ip": "192.168.1.1"}]],
                )
                zabbix.host.update.assert_any_call(
                    hostid="42", interfaces=[{"interfaceid": "69", "ip": "192.168.1.1"}]
                )
                self.assert_no_hostinterface_writes(zabbix)

    def test_missing_interface_is_added(self):
        """The new interface goes in without an id; the existing one is kept."""
        for version in VERSIONS:
            with self.subTest(version=version):
                zabbix = self.sync(
                    version,
                    [SNMP],
                    config={"oob_sync": True},
                    oob_ip="10.0.0.9/24",
                    config_context=OOB_JMX_CONTEXT,
                )
                (payload,) = self.interface_calls(zabbix)
                self.assertEqual(payload[0], {"interfaceid": "69"})
                self.assertEqual(len(payload), 2)
                added = payload[1]
                self.assertNotIn("interfaceid", added)
                self.assertEqual(str(added["type"]), "4")
                self.assertEqual(added["ip"], "10.0.0.9")
                self.assert_no_hostinterface_writes(zabbix)

    def test_extra_interface_is_removed(self):
        """Leaving an interface out of host.update is what deletes it."""
        for version in VERSIONS:
            with self.subTest(version=version):
                zabbix = self.sync(version, [SNMP, JMX])
                self.assertEqual(
                    self.interface_calls(zabbix), [[{"interfaceid": "69"}]]
                )
                self.assert_no_hostinterface_writes(zabbix)

    def test_update_does_not_drop_an_interface_awaiting_removal(self):
        """An update lists every existing interface: omitting the one about to
        be removed would delete it in the same call, and if Zabbix refuses that
        deletion the update would be refused with it."""
        for version in VERSIONS:
            with self.subTest(version=version):
                zabbix = self.sync(version, [{**SNMP, "port": "1161"}, JMX])
                self.assertEqual(
                    self.interface_calls(zabbix),
                    [
                        [{"interfaceid": "69", "port": "161"}, {"interfaceid": "70"}],
                        [{"interfaceid": "69"}],
                    ],
                )

    def test_added_interface_survives_a_later_removal(self):
        """host.update does not return new interface ids, so they are read back
        before a removal call, which must list them or it would delete them."""
        self.configure = lambda zabbix: setattr(
            zabbix.hostinterface.get,
            "return_value",
            [{"interfaceid": "69"}, {"interfaceid": "71"}, {"interfaceid": "99"}],
        )
        stale = {**JMX, "interfaceid": "71", "type": "3", "port": "623"}
        for version in VERSIONS:
            with self.subTest(version=version):
                zabbix = self.sync(
                    version,
                    [SNMP, stale],
                    config={"oob_sync": True},
                    oob_ip="10.0.0.9/24",
                    config_context=OOB_JMX_CONTEXT,
                )
                add, remove = self.interface_calls(zabbix)
                self.assertEqual(
                    add[:2], [{"interfaceid": "69"}, {"interfaceid": "71"}]
                )
                self.assertNotIn("interfaceid", add[2])
                self.assertEqual(remove, [{"interfaceid": "69"}, {"interfaceid": "99"}])

    def test_refused_removal_is_logged_and_survived(self):
        """Zabbix refuses to delete an interface an item is bound to. That
        costs the removal only: the sync logs it and carries on."""

        def refuse_interface_removal(zabbix):
            def update(**kwargs):
                if "interfaces" in kwargs:
                    raise APIRequestError(
                        'Invalid params. Interface is linked to item "ICMP ping".'
                    )
                return {"hostids": ["42"]}

            zabbix.host.update.side_effect = update

        self.configure = refuse_interface_removal
        for version in VERSIONS:
            with self.subTest(version=version):
                with self.assertLogs("NetBox-Zabbix-sync", level="ERROR") as logs:
                    zabbix = self.sync(version, [SNMP, JMX])
                self.assertEqual(
                    self.interface_calls(zabbix), [[{"interfaceid": "69"}]]
                )
                self.assertIn("while removing an interface", "\n".join(logs.output))
                self.assert_no_hostinterface_writes(zabbix)


if __name__ == "__main__":
    unittest.main()
