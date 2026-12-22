"""A tray icon with a menu, over D-Bus alone, so it needs no toolkit.

It speaks the StatusNotifierItem and dbusmenu protocols, which Noctalia,
Waybar, KDE and others show.
"""
import os

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

ITEM_XML = """<node><interface name="org.kde.StatusNotifierItem">
<property name="Category" type="s" access="read"/>
<property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/>
<property name="IconThemePath" type="s" access="read"/>
<property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
<property name="ItemIsMenu" type="b" access="read"/>
<property name="Menu" type="o" access="read"/>
<method name="Activate"><arg type="i" direction="in"/>
<arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/>
<arg type="i" direction="in"/></method>
<method name="ContextMenu"><arg type="i" direction="in"/>
<arg type="i" direction="in"/></method>
<method name="Scroll"><arg type="i" direction="in"/>
<arg type="s" direction="in"/></method>
<signal name="NewIcon"/><signal name="NewToolTip"/>
<signal name="NewStatus"><arg type="s"/></signal>
</interface></node>"""

MENU_XML = """<node><interface name="com.canonical.dbusmenu">
<property name="Version" type="u" access="read"/>
<property name="TextDirection" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<property name="IconThemePath" type="as" access="read"/>
<method name="GetLayout"><arg type="i" direction="in"/>
<arg type="i" direction="in"/><arg type="as" direction="in"/>
<arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/></method>
<method name="GetGroupProperties"><arg type="ai" direction="in"/>
<arg type="as" direction="in"/><arg type="a(ia{sv})" direction="out"/></method>
<method name="GetProperty"><arg type="i" direction="in"/>
<arg type="s" direction="in"/><arg type="v" direction="out"/></method>
<method name="Event"><arg type="i" direction="in"/><arg type="s" direction="in"/>
<arg type="v" direction="in"/><arg type="u" direction="in"/></method>
<method name="EventGroup"><arg type="a(isvu)" direction="in"/>
<arg type="ai" direction="out"/></method>
<method name="AboutToShow"><arg type="i" direction="in"/>
<arg type="b" direction="out"/></method>
<method name="AboutToShowGroup"><arg type="ai" direction="in"/>
<arg type="ai" direction="out"/><arg type="ai" direction="out"/></method>
<signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
<signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/>
<arg type="a(ias)"/></signal>
</interface></node>"""

ITEM, MENU = "org.kde.StatusNotifierItem", "com.canonical.dbusmenu"
ITEM_PATH, MENU_PATH = "/StatusNotifierItem", "/MenuBar"
WATCHER = "org.kde.StatusNotifierWatcher"


def entry(label="", action=None, kind=None, on=False, enabled=True, sub=()):
    """One line of the menu. No label makes a separator. kind is None,
    "checkmark" or "radio"."""
    return {"label": label, "action": action, "kind": kind, "on": on,
            "enabled": enabled, "sub": list(sub)}


class Tray:
    def __init__(self, title, theme, activate):
        self.title, self.theme, self.activate = title, theme, activate
        self.icon, self.tip = "", ""
        self.menu, self.shape = {0: entry()}, None
        self.kids = {0: []}
        self.revision = 1
        self.shown = False     # whether a tray host has taken the icon
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        self.export(ITEM_PATH, ITEM_XML, self.item_call, self.item_get)
        self.export(MENU_PATH, MENU_XML, self.menu_call, self.menu_get)
        self.name = f"{ITEM}-{os.getpid()}-1"
        Gio.bus_own_name_on_connection(
            self.bus, self.name, Gio.BusNameOwnerFlags.NONE, None, None)
        # registers now, and again whenever the tray host restarts
        Gio.bus_watch_name_on_connection(
            self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE,
            self.register, self.gone)

    def export(self, path, xml, call, get):
        self.bus.register_object(
            path, Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0],
            call, get, None)

    def register(self, *_):
        def done(bus, result):
            try:
                bus.call_finish(result)
                self.shown = True
            except GLib.Error as e:
                print(f"Tray: {e.message}", flush=True)
        self.bus.call(WATCHER, "/StatusNotifierWatcher", WATCHER,
                      "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.name,)), None,
                      Gio.DBusCallFlags.NONE, 5000, None, done)

    def gone(self, *_):
        self.shown = False

    def emit(self, path, interface, name, value=None):
        self.bus.emit_signal(None, path, interface, name, value)

    def update(self, icon, tip, entries):
        """Show this icon, tooltip and menu, telling the host what is new."""
        if icon != self.icon:
            self.icon = icon
            self.emit(ITEM_PATH, ITEM, "NewIcon")
        if tip != self.tip:
            self.tip = tip
            self.emit(ITEM_PATH, ITEM, "NewToolTip")
        shape = repr([self.plain(e) for e in entries])
        if shape == self.shape:
            return
        self.shape = shape
        self.menu, self.kids = {0: entry()}, {}
        self.number(0, entries)
        self.revision += 1
        self.emit(MENU_PATH, MENU, "LayoutUpdated",
                  GLib.Variant("(ui)", (self.revision, 0)))

    def plain(self, e):
        return [e["label"], e["kind"], e["on"], e["enabled"],
                [self.plain(s) for s in e["sub"]]]

    def number(self, parent, entries):
        self.kids[parent] = []
        for e in entries:
            i = len(self.menu)
            self.menu[i] = e
            self.kids[parent].append(i)
            self.number(i, e["sub"])

    # ---- icon
    def item_get(self, _bus, _sender, _path, _iface, name):
        return {
            "Category": GLib.Variant("s", "Hardware"),
            "Id": GLib.Variant("s", "second-monitor"),
            "Title": GLib.Variant("s", self.title),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", self.icon),
            "IconThemePath": GLib.Variant("s", self.theme),
            "ToolTip": GLib.Variant("(sa(iiay)ss)",
                                    ("", [], self.title, self.tip)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }.get(name)

    def item_call(self, _bus, _sender, _path, _iface, method, _args, reply):
        reply.return_value(None)
        if method == "Activate":
            self.activate()

    # ---- menu
    def props(self, i):
        e = self.menu[i]
        if i and not e["label"]:
            return {"type": GLib.Variant("s", "separator")}
        out = {"label": GLib.Variant("s", e["label"].replace("_", "__")),
               "enabled": GLib.Variant("b", e["enabled"])}
        if e["kind"]:
            out["toggle-type"] = GLib.Variant("s", e["kind"])
            out["toggle-state"] = GLib.Variant("i", int(e["on"]))
        if self.kids.get(i):
            out["children-display"] = GLib.Variant("s", "submenu")
        return out

    def node(self, i, depth=-1):
        return (i, self.props(i), [
            GLib.Variant("(ia{sv}av)", self.node(k, depth - 1))
            for k in (self.kids.get(i, []) if depth else [])])

    def menu_get(self, _bus, _sender, _path, _iface, name):
        return {"Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant(
                    "as", [self.theme] if self.theme else [])}.get(name)

    def menu_call(self, _bus, _sender, _path, _iface, method, args, reply):
        a = args.unpack()
        out = None
        if method == "GetLayout":
            if a[0] not in self.menu:  # an entry of an older menu
                a = (0, *a[1:])
            out = GLib.Variant("(u(ia{sv}av))",
                               (self.revision, self.node(a[0], a[1])))
        elif method == "GetGroupProperties":
            out = GLib.Variant("(a(ia{sv}))", ([
                (i, self.props(i)) for i in a[0] or self.menu
                if i in self.menu],))
        elif method == "GetProperty":
            value = self.props(a[0]).get(a[1]) if a[0] in self.menu else None
            if value is None:
                return reply.return_dbus_error(
                    "org.freedesktop.DBus.Error.InvalidArgs",
                    "no such property")
            out = GLib.Variant("(v)", (value,))
        elif method == "AboutToShow":
            out = GLib.Variant("(b)", (False,))
        elif method == "AboutToShowGroup":
            out = GLib.Variant("(aiai)", ([], []))
        elif method == "EventGroup":
            out = GLib.Variant("(ai)", ([],))
        reply.return_value(out)
        events = [a] if method == "Event" else \
            a[0] if method == "EventGroup" else []
        for event in events:
            e = self.menu.get(event[0])
            if event[1] == "clicked" and e and e["enabled"] and e["action"]:
                e["action"]()
