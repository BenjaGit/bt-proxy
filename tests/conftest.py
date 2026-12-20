"""Keep every test away from the host's real BlueZ and kernel links.

connect_device() starts the sweep for untracked links, which would otherwise
read (and after its grace period close) the links of whatever machine runs the
tests. test_untracked_links.py replaces these with its own fakes.
"""

import pytest

import bt_proxy.ble_manager as ble_manager


@pytest.fixture(autouse=True)
def no_host_links(monkeypatch):
    async def bluez_connected(self):
        return set()

    def kernel_links(self):
        return {}

    def hci_disconnect(self, handle):
        raise AssertionError("a test tried to send HCI Disconnect to the host")

    monkeypatch.setattr(ble_manager.BLEManager, "_bluez_connected", bluez_connected)
    monkeypatch.setattr(ble_manager.BLEManager, "_kernel_links", kernel_links)
    monkeypatch.setattr(ble_manager.BLEManager, "_hci_disconnect", hci_disconnect)
