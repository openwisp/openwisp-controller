import json
import logging
from shlex import quote

from packaging import version

from ..exceptions import CommandFailedException, CommandTimeoutException, WifiScanError
from ..ssh import Ssh

logger = logging.getLogger(__name__)


class OpenWrt(Ssh):
    supports_bssid_scan = True

    @staticmethod
    def _normalize_bssid(value):
        if not isinstance(value, str):
            return None
        bssid = value.strip().upper()
        parts = bssid.split(":")
        if len(parts) != 6 or any(
            len(part) != 2 or any(char not in "0123456789ABCDEF" for char in part)
            for part in parts
        ):
            return None
        # Broadcast and IANA-reserved addresses cannot be geolocated.
        if bssid == "FF:FF:FF:FF:FF:FF" or bssid.startswith("00:00:5E"):
            return None
        # Locally administered addresses are silently dropped by the Google
        # Geolocation API, so reject them before ranking the strongest BSSIDs.
        if int(parts[0], 16) & 0x02:
            return None
        return bssid

    @staticmethod
    def _parse_scan_results(results):
        if isinstance(results, dict):
            results = results.get("results", [])
        if not isinstance(results, list):
            return []
        access_points = []
        for result in results:
            if not isinstance(result, dict):
                continue
            bssid = OpenWrt._normalize_bssid(result.get("bssid"))
            if not bssid:
                continue
            access_point = {"bssid": bssid}
            try:
                access_point["signal"] = int(result["signal"])
            except (KeyError, TypeError, ValueError):
                pass
            try:
                channel = int(result["channel"])
            except (KeyError, TypeError, ValueError):
                pass
            else:
                if channel > 0:
                    access_point["channel"] = channel
            access_points.append(access_point)
        return access_points

    @staticmethod
    def _strongest_bssids(access_points, max_results):
        strongest = {}
        for access_point in access_points:
            bssid = access_point["bssid"]
            current = strongest.get(bssid)
            if current is None or access_point.get("signal", -999) > current.get(
                "signal", -999
            ):
                strongest[bssid] = access_point
        return sorted(
            strongest.values(),
            key=lambda access_point: access_point.get("signal", -999),
            reverse=True,
        )[:max_results]

    def _run_json_command(self, command):
        output, _ = self.exec_command(command)
        try:
            return json.loads(output)
        except (TypeError, ValueError) as error:
            raise WifiScanError("Failed to parse WiFi scan output.") from error

    def get_enabled_radios(self):
        status = self._run_json_command("ubus call network.wireless status")
        if not isinstance(status, dict):
            raise WifiScanError("Unexpected wireless status output.")
        radios = []
        for radio, details in status.items():
            if not isinstance(details, dict):
                continue
            config = details.get("config") or {}
            if (
                details.get("disabled")
                or config.get("disabled")
                or not details.get("up")
            ):
                continue
            radios.append(radio)
        return radios

    def scan_bssids(self, max_results=10):
        access_points = []
        scan_errors = []
        for radio in self.get_enabled_radios():
            payload = json.dumps({"device": radio}, separators=(",", ":"))
            try:
                results = self._run_json_command(
                    f"ubus call iwinfo scan {quote(payload)}"
                )
            except (
                WifiScanError,
                CommandFailedException,
                CommandTimeoutException,
            ) as error:
                scan_errors.append(error)
                continue
            access_points.extend(self._parse_scan_results(results))
        if scan_errors and not access_points:
            raise scan_errors[0]
        return self._strongest_bssids(access_points, max_results)

    def update_config(self):
        try:
            output, exit_code = self.exec_command(
                # "openwisp_config" for backward compatibility
                "(openwisp-config --version || openwisp_config --version) 2>/dev/null"
            )
        except Exception as error:
            logger.error("Unable to get version of openwisp-config")
            raise error
        else:
            ow_config_version = output.split(" ")[-1]
            if version.parse(ow_config_version) >= version.parse("0.6.0a"):
                self.exec_signal_reload()
            else:
                self.exec_legacy_restart()

    def exec_signal_reload(self):
        self.exec_command(
            (
                "OW_CONFIG_PID=$(ps | grep openwisp | grep config | "
                "grep -v \"grep\" | awk '{print $1}'); "
                "kill -SIGUSR1 $OW_CONFIG_PID"
            )
        )

    def exec_legacy_restart(self):
        _, exit_code = self.exec_command(
            "test -f /tmp/openwisp/applying_conf", exit_codes=[0, 1]
        )
        if exit_code == 1:
            self.exec_command("/etc/init.d/openwisp_config restart")
        else:
            logger.info("Configuration already being applied")

    def reboot(self):
        return self.exec_command("reboot")

    def change_password(self, password, confirm_password, user="root"):
        return self.exec_command(
            f"printf '%s\\n%s\\n' {quote(password)} {quote(confirm_password)} "
            f"| passwd {quote(user)}"
        )


class OpenWisp1(Ssh):
    """
    Dummy legacy backend.
    Used for migrating OpenWISP 1 systems to OpenWISP 2.
    """

    def update_config(self):  # pragma: no cover
        pass
