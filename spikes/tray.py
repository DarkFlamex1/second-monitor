#!/usr/bin/python3
"""Phase 1 test: a tray icon and menu using only Gio, no GTK.

Prints every request from the tray host, so we can see what it supports.
"""
import os
import signal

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

ITEM_PATH, MENU_PATH = "/StatusNotifierItem", "/MenuBar"
WATCHER = "org.kde.StatusNotifierWatcher"
VIAS = {11: "Hotspot", 12: "Thunderbolt", 13: "Local network",
        14: "This computer only"}


def log(*args):
    print(*args, flush=True)


class Tray:
    def __init__(self, loop):
        self.loop = loop
        self.on = False
        self.via = 12
        self.revision = 1
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        self.export(ITEM_PATH, ITEM_XML, self.item_call, self.item_get)
        self.export(MENU_PATH, MENU_XML, self.menu_call, self.menu_get)
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        Gio.bus_own_name_on_connection(
            self.bus, self.name, Gio.BusNameOwnerFlags.NONE, None, None)
        # registers now, and again whenever the tray host restarts
        Gio.bus_watch_name_on_connection(
            self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE,
            self.register, lambda *_: log("tray host is gone"))

    def export(self, path, xml, call, get):
        self.bus.register_object(
            path, Gio.DBusNodeInfo.new_for_xml(xml).interfaces[0],
            call, get, None)

    def register(self, *_):
        def done(bus, result):
            try:
                bus.call_finish(result)
                log("registered with the tray host")
            except GLib.Error as e:
                log("register failed:", e.message)
        self.bus.call(WATCHER, "/StatusNotifierWatcher", WATCHER,
                      "RegisterStatusNotifierItem",
                      GLib.Variant("(s)", (self.name,)), None,
                      Gio.DBusCallFlags.NONE, 5000, None, done)

    # ---- icon
    def item_get(self, _bus, _sender, _path, _iface, name):
        state = "On" if self.on else "Off"
        return {
            "Category": GLib.Variant("s", "Hardware"),
            "Id": GLib.Variant("s", "second-monitor"),
            "Title": GLib.Variant("s", "Second Monitor"),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", "video-display" if self.on
                                     else "video-display-symbolic"),
            "IconThemePath": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)",
                                    ("", [], "Second Monitor", state)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }.get(name)

    def item_call(self, _bus, _sender, _path, _iface, method, args, reply):
        log("icon:", method, args.unpack())
        reply.return_value(None)

    # ---- menu
    def props(self, i):
        def item(label, **more):
            return {"label": GLib.Variant("s", label), **more}

        def mark(kind, on):
            return {"toggle-type": GLib.Variant("s", kind),
                    "toggle-state": GLib.Variant("i", int(on))}
        if i == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        if i == 1:
            return item("Second monitor", **mark("checkmark", self.on))
        if i == 2:
            return item("Connection",
                        **{"children-display": GLib.Variant("s", "submenu")})
        if i in VIAS:
            return item(VIAS[i], **mark("radio", i == self.via))
        if i == 3:
            return item("Copy address", enabled=GLib.Variant("b", self.on))
        if i == 4:
            return {"type": GLib.Variant("s", "separator")}
        return item("Quit")

    def node(self, i, depth=-1):
        kids = {0: [1, 2, 3, 4, 5], 2: list(VIAS)}.get(i, [])
        if depth == 0:
            kids = []
        return (i, self.props(i), [
            GLib.Variant("(ia{sv}av)", self.node(k, depth - 1)) for k in kids])

    def menu_get(self, _bus, _sender, _path, _iface, name):
        return {"Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant("as", [])}.get(name)

    def menu_call(self, _bus, _sender, _path, _iface, method, args, reply):
        a = args.unpack()
        log("menu:", method, a)
        out = None
        if method == "GetLayout":
            out = GLib.Variant("(u(ia{sv}av))",
                               (self.revision, self.node(a[0], a[1])))
        elif method == "GetGroupProperties":
            ids = a[0] or [0, 1, 2, 3, 4, 5, *VIAS]
            out = GLib.Variant("(a(ia{sv}))",
                               ([(i, self.props(i)) for i in ids],))
        elif method == "GetProperty":
            value = self.props(a[0]).get(a[1])
            if value is None:
                return reply.return_dbus_error(
                    "org.freedesktop.DBus.Error.InvalidArgs", "no such property")
            out = GLib.Variant("(v)", (value,))
        elif method == "AboutToShow":
            out = GLib.Variant("(b)", (False,))
        elif method == "AboutToShowGroup":
            out = GLib.Variant("(aiai)", ([], []))
        elif method == "EventGroup":
            out = GLib.Variant("(ai)", ([],))
        reply.return_value(out)
        for i, what in ([(a[0], a[1])] if method == "Event" else
                        [(e[0], e[1]) for e in a[0]]
                        if method == "EventGroup" else []):
            if what == "clicked":
                self.clicked(i)

    def clicked(self, i):
        log("CLICKED", i)
        if i == 1:
            self.on = not self.on
        elif i in VIAS:
            self.via = i
        elif i == 5:
            return self.loop.quit()
        self.revision += 1
        self.bus.emit_signal(None, MENU_PATH, "com.canonical.dbusmenu",
                             "LayoutUpdated",
                             GLib.Variant("(ui)", (self.revision, 0)))
        for name in ("NewIcon", "NewToolTip"):
            self.bus.emit_signal(None, ITEM_PATH, "org.kde.StatusNotifierItem",
                                 name, None)


if __name__ == "__main__":
    main = GLib.MainLoop()
    tray = Tray(main)
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, main.quit)
    main.run()
