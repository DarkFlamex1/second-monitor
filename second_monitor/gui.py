"""The tray icon and the settings window.

It only ever talks to the daemon, so nothing here can slow the picture down.
"""
import os
import re
import shutil
import subprocess
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import cli, daemon, doctor, settings, thunderbolt  # noqa: E402
from .tray import Tray, entry  # noqa: E402
from .util import Problem, run  # noqa: E402

ID = "io.github.darkflamex1.SecondMonitor"
TITLE = "Second Monitor"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICONS = os.path.join(ROOT, "icons")  # only in a source folder

VIAS = [("thunderbolt", "Thunderbolt cable"), ("hotspot", "Wi-Fi hotspot"),
        ("lan", "Local network"), ("local", "This computer (SSH tunnel)")]
PICTURES = [("exact", "Exact"), ("balanced", "Balanced"), ("fast", "Fast"),
            ("fastest", "Fastest"), ("video", "Video (NVIDIA)")]
LEVELS = [(1, "Light"), (3, "Medium"), (6, "Strong"), (9, "Maximum")]
RATES = [(n, f"{n} fps") for n in (10, 15, 30, 60)]
SCALES = [(n, f"{n * 100:g}%") for n in (1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)]
SIZES = [("match", "Match the window"), ("75%", "75% of the window"),
         ("50%", "50% of the window")] + [
    (s, s.replace("x", " × ")) for s in (
        "3840x2160", "2560x1600", "2560x1440", "1920x1200", "1920x1080")]
SIDES = [("auto", "Automatic"), ("left", "Left"), ("right", "Right"),
         ("up", "Above"), ("down", "Below")]


def headline(s):
    if s["state"] in ("starting", "stopping"):
        return s["state"].capitalize() + "…"
    if s["state"] == "off":
        return s.get("problem") or "Off"  # a mistake in the settings file
    if s.get("problem"):
        return s["problem"]
    if s.get("screen"):
        return "Connected, {width} × {height}".format(**s["screen"])
    return "Ready, open the page on the other computer"


def autostart_file():
    base = os.environ.get("XDG_CONFIG_HOME") or \
        os.path.expanduser("~/.config")
    return os.path.join(base, "autostart", "second-monitor.desktop")


def set_autostart(on):
    path = autostart_file()
    if not on:
        if os.path.exists(path):
            os.unlink(path)
        return
    command = os.path.join(ROOT, "second-monitor")
    if shutil.which("second-monitor") and \
            os.path.realpath(shutil.which("second-monitor")) == command:
        command = "second-monitor"
    quoted = '"' + re.sub(r'(["`$\\])', r"\\\1", command).replace(
        "%", "%%") + '"'
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f"[Desktop Entry]\nType=Application\nName={TITLE}\n"
                f"Exec={quoted} tray\nIcon=second-monitor\n")


def addresses():
    """This computer's own IPv4 addresses, with their interface."""
    _, out = run("ip", "-br", "-4", "addr")
    return [(m[2], f"{m[2]}  ({m[1]})") for m in
            re.finditer(r"^(\S+)\s+\S+\s+([\d.]+)/", out, re.M)
            if m[1] != "lo"]


def qr_picture(text):
    try:
        png = subprocess.run(
            ["qrencode", "-t", "PNG", "-s", "8", "-m", "2", "-o", "-"],
            input=text.encode(), capture_output=True, check=True).stdout
        return Gdk.Texture.new_from_bytes(GLib.Bytes.new(png))
    except (OSError, subprocess.CalledProcessError, GLib.Error):
        return None


class App(Adw.Application):
    def __init__(self, window_first):
        super().__init__(application_id=ID)
        self.window_first = window_first
        self.window = self.tray = None
        self.busy = 0          # requests under way
        self.kick = threading.Event()
        self.status = daemon.offline()

    def do_startup(self):
        Adw.Application.do_startup(self)
        self.hold()  # stay when the window closes
        if os.path.isdir(ICONS):
            Gtk.IconTheme.get_for_display(
                Gdk.Display.get_default()).add_search_path(ICONS)
        self.tray = Tray(TITLE, ICONS if os.path.isdir(ICONS) else "",
                         self.open_window)
        self.refresh()
        threading.Thread(target=self.poll, daemon=True).start()

    def do_activate(self):
        if self.window_first:
            self.open_window()
        self.window_first = True  # later ones come from the command line

    def open_window(self):
        if not self.window:
            self.window = Window(self)
            self.window.connect("close-request", self.closed)
            self.window.refresh(self.status)
        self.window.present()

    def closed(self, _):
        self.window = None
        if not self.tray.shown:  # there would be no way back in
            self.release()

    # ---- the daemon, always from other threads
    def poll(self):
        while True:
            try:
                status = daemon.ask({"do": "status"}, 5)
            except (OSError, Problem):  # not running
                status = daemon.offline()
            GLib.idle_add(self.take, status)
            self.kick.wait(1.5)
            self.kick.clear()

    def take(self, status):
        old, self.status = self.status, status
        if status != old:
            self.tell(old, status)
            self.refresh()

    def work(self, job, done=None, quiet=False):
        """Run job() in a thread, then done(result), or show its Problem.

        A quiet one only looks something up, so nothing waits for it.
        """
        def thread():
            result = error = None
            try:
                result = job()
            except Problem as e:
                error = str(e)
            except Exception as e:
                error = f"Something went wrong: {e!r}"
            GLib.idle_add(finish, result, error)

        def finish(result, error):
            self.busy -= not quiet
            if error:
                self.complain(error)
            elif done:
                done(result)
            self.refresh()  # puts switches back that were refused
            self.kick.set()

        self.busy += not quiet
        self.refresh()
        threading.Thread(target=thread, daemon=True).start()

    def ask(self, what, **changes):
        self.work(lambda: cli.ask({"do": what, "changes": changes}),
                  self.take)

    def set(self, name, value):
        if self.status["settings"][name] != value:
            self.ask("set", **{name: value})

    def leave(self):
        def stop():
            try:
                daemon.ask({"do": "quit"})
            except ConnectionError:
                pass
        self.work(stop, lambda _: self.quit())

    # ---- telling the user
    def refresh(self):
        s = self.status
        on = s["state"] in ("on", "stopping")
        now = s["settings"]
        free = not self.busy
        self.tray.update(
            "second-monitor-on" if on else "second-monitor-off", headline(s), [
                entry(headline(s), enabled=False),
                entry(),
                entry("Second monitor", lambda: self.ask(
                    "off" if self.status["state"] == "on" else "on"),
                    "checkmark", on, free),
                entry("Connection", enabled=free, sub=[
                    entry(text, lambda v=via: self.set("via", v), "radio",
                          now["via"] == via) for via, text in VIAS]),
                entry("Performance mode", lambda: self.set(
                    "performance", not self.status["settings"]["performance"]),
                    "checkmark", now["performance"], free),
                entry(),
                entry("Copy address", lambda: self.copy(self.status["url"]),
                      enabled="url" in s),
                entry("Show address and code", self.show_address,
                      enabled="url" in s),
                entry("Settings…", self.open_window),
                entry(),
                entry("Quit", self.leave)])
        if self.window:
            self.window.refresh(s)

    def show_address(self):
        self.open_window()
        self.window.stack.set_visible_child_name("connect")

    def copy(self, text):
        if shutil.which("wl-copy"):  # works without a window of ours
            subprocess.run(["wl-copy", "--", text])
        else:
            Gdk.Display.get_default().get_clipboard().set(text)
        if self.window:
            self.window.toasts.add_toast(Adw.Toast(title="Copied"))

    def tell(self, old, new):
        if not new["settings"]["notifications"]:
            return
        if new.get("problem") and new["problem"] != old.get("problem"):
            self.notify("Problem", new["problem"])
        elif new["state"] == old["state"] == "on":
            if bool(new["screen"]) != bool(old["screen"]):
                self.notify("Connected" if new["screen"] else "Disconnected",
                            headline(new))

    def complain(self, error):
        if self.window:
            self.window.complain(error)
        else:
            self.notify("Problem", error)

    def notify(self, title, text):
        self.tray.bus.call(
            "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications", "Notify",
            GLib.Variant("(susssasa{sv}i)", (
                TITLE, 0, "second-monitor", title, GLib.markup_escape_text(
                    text), [], {}, -1)),
            None, Gio.DBusCallFlags.NONE, 5000, None, None)


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=TITLE, default_width=620,
                         default_height=720, width_request=340,
                         height_request=300)
        self.app = app
        self.set_icon_name("second-monitor")
        self.loading = False   # while refresh() moves the switches itself
        self.fill = []         # functions that show a status in a row
        self.live = []         # the same, but also during a request
        self.filled = False
        self.codes = {}        # what each code picture shows now
        self.stack = Adw.ViewStack()
        for name, title, icon, build in (
                ("connect", "Connect", "video-display-symbolic",
                 self.connect_page),
                ("picture", "Picture", "applications-graphics-symbolic",
                 self.picture_page),
                ("network", "Network", "network-wired-symbolic",
                 self.network_page),
                ("system", "System", "emblem-system-symbolic",
                 self.system_page)):
            page = Adw.PreferencesPage()
            build(page)
            self.stack.add_titled_with_icon(page, name, title, icon)

        switcher = Adw.ViewSwitcher(stack=self.stack,
                                    policy=Adw.ViewSwitcherPolicy.WIDE)
        header = Adw.HeaderBar(title_widget=switcher)
        bottom = Adw.ViewSwitcherBar(stack=self.stack)
        self.banner = Adw.Banner(button_label="Dismiss")
        self.banner.connect("button-clicked",
                            lambda b: b.set_revealed(False))
        self.toasts = Adw.ToastOverlay(child=self.stack)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        view.add_top_bar(self.banner)
        view.add_bottom_bar(bottom)
        self.set_content(view)
        narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 560sp"))
        narrow.add_setter(bottom, "reveal", True)
        narrow.add_setter(header, "title-widget", Adw.WindowTitle(
            title=TITLE))
        self.add_breakpoint(narrow)

    def refresh(self, s):
        for show in self.live:
            show(s)
        # While a request is under way the switches show what was asked for.
        # Moving one back from inside its own signal would count as a click.
        if self.app.busy and self.filled:
            return
        self.filled = self.loading = True
        try:
            for show in self.fill:
                show(s)
        finally:
            self.loading = False

    def complain(self, error):
        self.banner.set_title(GLib.markup_escape_text(
            error[:1].upper() + re.sub(
                r"(?<=[a-z])_(?=[a-z])", " ", error[1:])))
        self.banner.set_revealed(True)

    # ---- rows
    def group(self, page, title="", text=""):
        g = Adw.PreferencesGroup(title=title, description=text)
        page.add(g)
        return g

    def switch(self, group, title, text, get, put):
        row = Adw.SwitchRow(title=title, subtitle=text)
        group.add(row)
        row.connect("notify::active", lambda r, _:
                    self.loading or put(r.get_active()))
        self.fill.append(lambda s: row.set_active(get(s)))
        return row

    def choice(self, group, title, text, options, get, put):
        """A list of (value, name). A value that is not in it is added."""
        row = Adw.ComboRow(title=title, subtitle=text)
        values = []

        def show(s):
            now = get(s)
            want = list(options() if callable(options) else options)
            if now not in [v for v, _ in want]:
                want.append((now, str(now)))
            if want != values:
                values[:] = want
                row.set_model(Gtk.StringList.new([n for _, n in want]))
            row.set_selected([v for v, _ in want].index(now))

        def chosen(r, _):
            i = r.get_selected()
            if not self.loading and i < len(values):
                put(values[i][0])
        row.connect("notify::selected", chosen)
        group.add(row)
        self.fill.append(show)
        return row

    def setting(self, group, name, title, options=None, text=""):
        def get(s):
            return s["settings"][name]

        def put(value):
            self.app.set(name, value)
        if options is None:
            return self.switch(group, title, text, get, put)
        return self.choice(group, title, text, options, get, put)

    def text_setting(self, group, name, title, secret=False):
        row = (Adw.PasswordEntryRow if secret else Adw.EntryRow)(
            title=title, show_apply_button=True)
        shown = [None]

        def show(s):
            now = str(s["settings"][name])
            if now != shown[0]:  # do not disturb typing
                shown[0] = now
                row.set_text(now)

        def apply(_):
            try:
                value = settings.check(name, row.get_text())
            except Problem as e:
                return self.complain(str(e))
            self.banner.set_revealed(False)
            self.app.set(name, value)
        row.connect("apply", apply)
        group.add(row)
        self.fill.append(show)
        return row

    def button(self, text, action, style="flat"):
        b = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
        b.add_css_class(style)
        b.connect("clicked", lambda _: action())
        return b

    # ---- pages
    def connect_page(self, page):
        g = self.group(page)
        power = self.switch(
            g, "Second monitor", "", lambda s: s["state"] in (
                "on", "starting"),
            lambda on: self.app.ask("on" if on else "off"))
        via = self.setting(g, "via", "Connection", VIAS)

        def show(s):
            power.set_subtitle(GLib.markup_escape_text(headline(s)))
            power.set_sensitive(not self.app.busy)
            via.set_sensitive(not self.app.busy)
        self.live.append(show)

        g = self.group(page, "On the other computer")
        self.fill.append(lambda s: g.set_visible("url" in s))
        self.value(g, "Wi-Fi network", lambda s: (s["wifi"] or {}).get("name"))
        self.value(g, "Wi-Fi password",
                   lambda s: (s["wifi"] or {}).get("password"))
        self.value(g, "Address to open", lambda s: s["url"])
        self.value(g, "Certificate SHA-256", lambda s: s["fingerprint"])

        codes = Gtk.Box(spacing=24, halign=Gtk.Align.CENTER, margin_top=24,
                        homogeneous=True)
        codes.append(self.code("Join the Wi-Fi", lambda s: s["wifi"] and
                               "WIFI:T:WPA;S:{name};P:{password};;".format(
                                   **s["wifi"])))
        codes.append(self.code("Open the page", lambda s: s["url"] if s[
            "settings"]["via"] != "local" else None))
        if shutil.which("qrencode"):
            g.add(codes)

    def value(self, group, title, get):
        """Something to read or copy. Hidden when there is none."""
        row = Adw.ActionRow(title=title, subtitle_selectable=True)
        row.add_css_class("property")
        now = [""]
        copy = Gtk.Button(icon_name="edit-copy-symbolic",
                          valign=Gtk.Align.CENTER, tooltip_text="Copy")
        copy.add_css_class("flat")
        copy.connect("clicked", lambda _: self.app.copy(now[0]))
        row.add_suffix(copy)
        group.add(row)

        def show(s):
            now[0] = get(s) if "url" in s else None
            row.set_visible(bool(now[0]))
            row.set_subtitle(GLib.markup_escape_text(now[0] or ""))
        self.fill.append(show)

    def code(self, title, get):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        picture = Gtk.Picture(width_request=180, height_request=180,
                              can_shrink=True,
                              alternative_text=f"QR code: {title}")
        box.append(picture)
        box.append(Gtk.Label(label=title, css_classes=["dim-label"]))

        def show(s):
            text = get(s) if "url" in s else None
            box.set_visible(bool(text))
            if text and self.codes.get(title) != text:
                self.codes[title] = text
                picture.set_paintable(qr_picture(text))
        self.fill.append(show)
        return box

    def picture_page(self, page):
        g = self.group(page, "Picture",
                       "Changes apply at once, also in the open page.")
        self.setting(g, "picture", "Mode", PICTURES,
                     "Exact is sharpest. Fastest is smoothest on slow Wi-Fi. "
                     "Video has the least delay, with an NVIDIA card")
        self.setting(g, "level", "Compression", LEVELS,
                     "Light suits a cable, Strong suits Wi-Fi")
        self.setting(g, "fps", "Frame rate limit", RATES)
        g = self.group(page, "Screen")
        self.setting(g, "resolution", "Resolution", SIZES)
        self.setting(g, "scale", "Desktop scale", SCALES)
        side = self.setting(g, "position", "Position", SIDES,
                            "Where it sits beside your other screens")
        side.set_visible(bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")))

    def network_page(self, page):
        g = self.group(page, "Web page",
                       "Changing these restarts the connection.")
        self.text_setting(g, "port", "Port")
        self.setting(g, "https", "Encrypt with HTTPS",
                     text="The browser warns once about the certificate")
        self.setting(g, "address", "Local network address", lambda: [
            ("", "Automatic"), *addresses()])
        g = self.group(page, "Wi-Fi hotspot", "The other computer reaches "
                       "only the page through it, not the internet.")
        self.text_setting(g, "hotspot_name", "Name")
        self.text_setting(g, "hotspot_password",
                          "Password, empty for a generated one", True)
        self.setting(g, "awake", "Keep Wi-Fi awake",
                     text="Less delay, uses a little more power")
        g = self.group(page, "Thunderbolt")
        row = Adw.ActionRow(title="Cable connection")
        buttons = [
            self.button("Set up", lambda: self.cable(thunderbolt.setup)),
            self.button("Remove", self.remove_cable)]
        for b in buttons:
            row.add_suffix(b)
        g.add(row)
        self.cable_row = row
        self.live.append(lambda _: [b.set_sensitive(not self.app.busy)
                                    for b in buttons])
        self.show_cable()

    def show_cable(self, *_):
        def show(found):
            self.cable_row.set_subtitle(GLib.markup_escape_text(found[1]))
        self.app.work(doctor.cable, show, quiet=True)

    def cable(self, action):
        port = self.app.status["settings"]["port"]
        self.app.work(lambda: action(port), self.show_cable)

    def remove_cable(self):
        ask = Adw.AlertDialog(
            heading="Remove the Thunderbolt setup?",
            body="This deletes the network connection and its firewall "
                 "rules. You can set it up again.")
        ask.add_response("no", "Cancel")
        ask.add_response("yes", "Remove")
        ask.set_response_appearance("yes",
                                    Adw.ResponseAppearance.DESTRUCTIVE)
        ask.connect("response", lambda _, answer: answer == "yes" and
                    self.cable(thunderbolt.remove))
        ask.present(self)

    def system_page(self, page):
        g = self.group(page)
        self.setting(g, "input", "Keyboard and pointer from the page",
                     text="Whoever opens the page can control this computer. "
                          "On the local network this needs HTTPS")
        self.setting(g, "performance", "Performance mode", text="Keeps the "
                     "CPU at full speed while on, and an NVIDIA card while "
                     "there is video. Uses more power")
        self.setting(g, "notifications", "Notifications",
                     text="When the other computer connects or leaves")

        def autostart(on):
            try:
                set_autostart(on)
            except OSError as e:
                self.complain(str(e))
        self.switch(g, "Start at login", "Shows the tray icon. The monitor "
                    "stays off until you turn it on",
                    lambda _: os.path.exists(autostart_file()), autostart)

        g = self.group(page, "Performance test", "Opens terminals on the "
                       "second screen for 45 seconds. Keep the page visible.")
        test = Adw.ActionRow(title="Measure the delay")
        start = self.button("Start", lambda: self.app.work(
            lambda: daemon.ask({"do": "perf"})), "suggested-action")
        test.add_suffix(start)
        g.add(test)
        text = Gtk.Label(selectable=True, xalign=0, margin_top=12,
                         css_classes=["monospace", "caption"])
        g.add(Gtk.ScrolledWindow(child=text, propagate_natural_height=True,
                                 vscrollbar_policy=Gtk.PolicyType.NEVER))

        def show(s):
            perf = s.get("perf") or {}
            start.set_sensitive(bool(s.get("screen")) and
                                not perf.get("running"))
            test.set_subtitle(
                f"Testing: {perf['step']}" if perf.get("running") else
                perf.get("error") or ("" if s.get("screen") else
                                      "Open the page first"))
            text.set_text(perf.get("text", ""))
            text.set_visible(bool(perf.get("text")))
        self.fill.append(show)

        g = self.group(page, "This computer")
        rows = {}
        for name, _ in doctor.CHECKS:
            row = Adw.ActionRow(title=name, subtitle="Checking…",
                                subtitle_selectable=True)
            icon = Gtk.Image()
            row.add_prefix(icon)
            g.add(row)
            rows[name] = row, icon

        def checked(found):
            for name, works, why in found:
                row, icon = rows[name]
                row.set_subtitle(GLib.markup_escape_text(why))
                icon.set_from_icon_name("object-select-symbolic" if works
                                        else "dialog-warning-symbolic")
                icon.set_css_classes(["success" if works else "warning"])
        again = Gtk.Button(icon_name="view-refresh-symbolic",
                           tooltip_text="Check again")
        again.add_css_class("flat")

        def check(*_):
            self.app.work(doctor.check, checked, quiet=True)
        again.connect("clicked", check)
        g.set_header_suffix(again)
        check()


def main(window_first):
    app = App(window_first)
    app.register()
    if app.get_is_remote() and not window_first:
        print("The tray icon is already running", flush=True)
        os._exit(0)  # running it any further would open the window
    app.run([])  # this only opens the window of one that already runs
