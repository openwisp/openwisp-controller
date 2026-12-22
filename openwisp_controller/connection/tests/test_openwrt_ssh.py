import json
from unittest import mock

from django.test import SimpleTestCase

from ..connectors.exceptions import CommandFailedException, WifiScanError
from ..connectors.openwrt.ssh import OpenWrt


class TestOpenWrtBssidScan(SimpleTestCase):
    def setUp(self):
        self.connector = OpenWrt(
            {"username": "root", "password": "password"}, ["127.0.0.1"]
        )

    def test_scans_all_enabled_radios_and_returns_strongest_bssids(self):
        status = {
            "radio0": {"up": True, "disabled": False, "config": {}},
            "radio1": {"up": False, "disabled": True, "config": {}},
            "radio2": {
                "up": True,
                "disabled": False,
                "config": {"disabled": False},
            },
            "radio3": {"up": False, "disabled": False, "config": {}},
        }
        radio0_scan = {
            "results": [
                {"bssid": "94:65:2d:aa:bb:01", "signal": -70, "channel": 1},
                {"bssid": "94:65:2D:AA:BB:01", "signal": -45, "channel": 6},
                {"bssid": "ff:ff:ff:ff:ff:ff", "signal": -20, "channel": 1},
                {"bssid": "00:00:5e:00:00:01", "signal": -20, "channel": 1},
                {"bssid": "invalid", "signal": -10, "channel": 1},
            ]
        }
        radio2_scan = {
            "results": [
                {"bssid": "94:65:2d:aa:bb:02", "signal": -50, "channel": 36},
                {"bssid": "94:65:2d:aa:bb:03", "signal": -60, "channel": 40},
                {"ssid": "should-not-be-used", "bssid": "94:65:2d:aa:bb:04"},
            ]
        }

        def exec_command(command, **kwargs):
            if command == "ubus call network.wireless status":
                return json.dumps(status), 0
            if command == 'ubus call iwinfo scan \'{"device":"radio0"}\'':
                return json.dumps(radio0_scan), 0
            if command == 'ubus call iwinfo scan \'{"device":"radio2"}\'':
                return json.dumps(radio2_scan), 0
            raise AssertionError(f"Unexpected command: {command}")

        with mock.patch.object(
            self.connector, "exec_command", side_effect=exec_command
        ) as mocked_exec:
            results = self.connector.scan_bssids()

        self.assertEqual(
            results,
            [
                {"bssid": "94:65:2D:AA:BB:01", "signal": -45, "channel": 6},
                {"bssid": "94:65:2D:AA:BB:02", "signal": -50, "channel": 36},
                {"bssid": "94:65:2D:AA:BB:03", "signal": -60, "channel": 40},
                {"bssid": "94:65:2D:AA:BB:04"},
            ],
        )
        commands = [call.args[0] for call in mocked_exec.call_args_list]
        self.assertEqual(commands.count("ubus call network.wireless status"), 1)
        self.assertIn('ubus call iwinfo scan \'{"device":"radio0"}\'', commands)
        self.assertIn('ubus call iwinfo scan \'{"device":"radio2"}\'', commands)
        self.assertNotIn('ubus call iwinfo scan \'{"device":"radio1"}\'', commands)
        for result in results:
            self.assertNotIn("ssid", result)

    def test_locally_administered_bssids_are_filtered(self):
        status = {"radio0": {"up": True, "disabled": False, "config": {}}}
        local_access_points = [
            {"bssid": f"02:00:00:00:00:{index:02X}", "signal": -20 - index}
            for index in range(12)
        ]
        usable_access_points = [
            {"bssid": "94:65:2d:aa:bb:01", "signal": -70, "channel": 6},
            {"bssid": "94:65:2d:aa:bb:02", "signal": -75, "channel": 36},
            {"bssid": "94:65:2d:aa:bb:03", "signal": -80, "channel": 40},
        ]
        scan = {"results": local_access_points + usable_access_points}

        def exec_command(command, **kwargs):
            if command == "ubus call network.wireless status":
                return json.dumps(status), 0
            if command == 'ubus call iwinfo scan \'{"device":"radio0"}\'':
                return json.dumps(scan), 0
            raise AssertionError(f"Unexpected command: {command}")

        with mock.patch.object(
            self.connector, "exec_command", side_effect=exec_command
        ):
            results = self.connector.scan_bssids()

        self.assertEqual(
            [access_point["bssid"] for access_point in results],
            [
                "94:65:2D:AA:BB:01",
                "94:65:2D:AA:BB:02",
                "94:65:2D:AA:BB:03",
            ],
        )

    def test_no_enabled_radios_returns_empty_without_scanning(self):
        status = {
            "radio0": {"up": False, "disabled": True, "config": {}},
            "radio1": {"up": False, "disabled": False, "config": {}},
        }
        with mock.patch.object(
            self.connector,
            "exec_command",
            return_value=(json.dumps(status), 0),
        ) as mocked_exec:
            results = self.connector.scan_bssids()
        self.assertEqual(results, [])
        mocked_exec.assert_called_once_with("ubus call network.wireless status")

    def test_failed_radio_does_not_abort_remaining_radios(self):
        status = {
            "radio0": {"up": True, "disabled": False, "config": {}},
            "radio1": {"up": True, "disabled": False, "config": {}},
        }
        radio1_scan = {
            "results": [
                {"bssid": "94:65:2d:aa:bb:05", "signal": -55, "channel": 6},
            ]
        }

        def exec_command(command, **kwargs):
            if command == "ubus call network.wireless status":
                return json.dumps(status), 0
            if command == 'ubus call iwinfo scan \'{"device":"radio0"}\'':
                raise CommandFailedException("radio0 scan failed")
            if command == 'ubus call iwinfo scan \'{"device":"radio1"}\'':
                return json.dumps(radio1_scan), 0
            raise AssertionError(f"Unexpected command: {command}")

        with mock.patch.object(
            self.connector, "exec_command", side_effect=exec_command
        ):
            results = self.connector.scan_bssids()
        self.assertEqual(
            results,
            [{"bssid": "94:65:2D:AA:BB:05", "signal": -55, "channel": 6}],
        )

    def test_invalid_wireless_status_raises_scan_error(self):
        with mock.patch.object(
            self.connector, "exec_command", return_value=("not-json", 0)
        ):
            with self.assertRaises(WifiScanError):
                self.connector.scan_bssids()
