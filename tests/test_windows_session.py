import unittest
from unittest.mock import Mock, patch

from windows_session import WindowsSession


class WindowsSessionTests(unittest.TestCase):
    def setUp(self):
        self.quit = Mock()
        self.session = WindowsSession(lambda: True, lambda: False, self.quit)

    @patch("windows_session.tailscale")
    def test_only_disconnects_connection_started_here(self, cli):
        cli.return_value = "Running"
        self.session.opened()
        self.session.disconnect()
        cli.assert_called_once_with("status", "--json")
        cli.reset_mock()
        cli.return_value = "Stopped"
        self.session.connect()
        self.session.disconnect()
        self.assertEqual([c.args for c in cli.call_args_list], [
            ("status", "--json"), ("up", "--timeout=15s"), ("down",)])

    @patch("windows_session.threading.Timer")
    @patch("windows_session.tailscale", return_value="Running")
    def test_multiple_tabs_refresh_and_busy_job(self, cli, timer):
        self.session.opened()
        self.session.opened()
        self.session.closed()
        timer.assert_not_called()
        self.session.closed()
        timer.return_value.start.assert_called_once()
        self.session.opened()
        self.session.close_if_idle()
        self.quit.assert_not_called()
        self.session.closed()
        self.session.busy = lambda: True
        self.session.close_if_idle()
        self.quit.assert_not_called()
        self.session.busy = lambda: False
        self.session.close_if_idle()
        self.quit.assert_called_once()

    @patch("windows_session.tailscale")
    def test_disabled_mode_leaves_network_and_app_running(self, cli):
        self.session.enabled = lambda: False
        self.session.opened()
        self.session.closed()
        self.session.close_if_idle()
        cli.assert_not_called()
        self.quit.assert_not_called()
