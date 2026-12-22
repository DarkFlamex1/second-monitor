"""Checks the parts of the tray and window that need no screen."""
import os
import tempfile
import unittest
from unittest import mock

try:
    from second_monitor import gui, tray
    from second_monitor.tray import entry
except (ImportError, ValueError):
    gui = None


@unittest.skipUnless(gui, "needs GTK 4 and libadwaita")
class Menu(unittest.TestCase):
    def setUp(self):
        self.t = t = tray.Tray.__new__(tray.Tray)
        t.icon = t.tip = ""
        t.menu, t.kids, t.shape, t.revision = {}, {}, None, 1
        t.emit = mock.Mock()
        self.did = []

    def show(self, on):
        self.t.update("icon", "tip", [
            entry("Power", lambda: self.did.append(on), "checkmark", on),
            entry(), entry("Way", sub=[entry("a_b", enabled=False,
                                             action=self.did.clear)])])

    def call(self, method, kind, *args):
        reply = mock.Mock()
        self.t.menu_call(None, None, None, None, method,
                         gui.GLib.Variant(kind, args), reply)
        value = reply.return_value.call_args[0][0]
        return value and value.unpack()

    def click(self, i):
        self.call("Event", "(isvu)", i, "clicked", gui.GLib.Variant("i", 0), 0)

    def test_layout_and_clicks(self):
        self.show(True)
        _, (_, _, kids) = self.call("GetLayout", "(iias)", 0, -1, [])
        self.assertEqual(kids[0][1]["toggle-state"], 1)
        self.assertEqual(kids[1][1], {"type": "separator"})
        self.assertEqual(kids[2][2][0][1]["label"], "a__b")
        self.click(1)
        self.click(4)   # greyed out
        self.click(99)  # from an older menu
        self.assertEqual(self.did, [True])

    def test_only_changes_are_announced(self):
        self.show(True)
        self.t.emit.reset_mock()
        self.show(True)
        self.t.emit.assert_not_called()
        self.show(False)
        self.t.emit.assert_called_once()


@unittest.skipUnless(gui, "needs GTK 4 and libadwaita")
class Window(unittest.TestCase):
    def test_headline(self):
        self.assertEqual(gui.headline({"state": "off"}), "Off")
        on = {"state": "on", "problem": None, "screen": None}
        self.assertIn("open the page", gui.headline(on))
        on["screen"] = {"width": 1920, "height": 1200, "scale": 2}
        self.assertIn("1920", gui.headline(on))
        self.assertEqual(gui.headline({**on, "problem": "gone"}), "gone")

    def test_autostart(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, XDG_CONFIG_HOME=d), \
                mock.patch.object(gui, "ROOT", '/a b/$c%"'):
            gui.set_autostart(True)
            with open(gui.autostart_file()) as f:
                self.assertIn('Exec="/a b/\\$c%%\\"/second-monitor" tray',
                              f.read())
            gui.set_autostart(False)
            gui.set_autostart(False)
            self.assertFalse(os.path.exists(gui.autostart_file()))


if __name__ == "__main__":
    unittest.main()
