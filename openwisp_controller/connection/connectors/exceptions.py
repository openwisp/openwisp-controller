class CommandFailedException(Exception):
    """
    raised when a command returns an unexpected result
    """

    pass


class CommandTimeoutException(Exception):
    """
    raised when a command times out
    """

    pass


class WifiScanError(Exception):
    """
    raised when a WiFi scan cannot be performed or parsed
    """

    pass
