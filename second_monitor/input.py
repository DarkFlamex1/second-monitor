"""Keyboard and pointer input from the pages, through Wayland.

Each page that takes control has its own connection to the compositor, with a
virtual keyboard and pointer on it. So several can be used at once, and when
one goes away, the compositor drops whatever it still held down.
"""
import base64
import hashlib
import json
import math
import mmap
import os
import re
import socket
import ssl
import struct
import tempfile
import threading
import time

from .wayland import Connection, WaylandError

SILENT = 3       # seconds without a word before a page counts as gone
LONGEST = 4096   # bytes in a message from the page
STEPS = 1 << 16  # how finely positions on the screen are given
FINGER = 1       # wl_pointer's number for scrolling with a touchpad

# The browser's names for the keys, by Linux key number
KEYS = {name: code for first, names in (
    (1, "Escape Digit1 Digit2 Digit3 Digit4 Digit5 Digit6 Digit7 Digit8 "
        "Digit9 Digit0 Minus Equal Backspace Tab KeyQ KeyW KeyE KeyR KeyT "
        "KeyY KeyU KeyI KeyO KeyP BracketLeft BracketRight Enter ControlLeft "
        "KeyA KeyS KeyD KeyF KeyG KeyH KeyJ KeyK KeyL Semicolon Quote "
        "Backquote ShiftLeft Backslash KeyZ KeyX KeyC KeyV KeyB KeyN KeyM "
        "Comma Period Slash ShiftRight NumpadMultiply AltLeft Space CapsLock "
        "F1 F2 F3 F4 F5 F6 F7 F8 F9 F10 NumLock ScrollLock Numpad7 Numpad8 "
        "Numpad9 NumpadSubtract Numpad4 Numpad5 Numpad6 NumpadAdd Numpad1 "
        "Numpad2 Numpad3 Numpad0 NumpadDecimal"),
    (86, "IntlBackslash F11 F12 IntlRo"),
    (92, "Convert KanaMode NonConvert"),
    (96, "NumpadEnter ControlRight NumpadDivide PrintScreen AltRight"),
    (102, "Home ArrowUp PageUp ArrowLeft ArrowRight End ArrowDown PageDown "
          "Insert Delete"),
    (113, "AudioVolumeMute AudioVolumeDown AudioVolumeUp"),
    (117, "NumpadEqual"), (119, "Pause"), (121, "NumpadComma"),
    (122, "Lang1 Lang2 IntlYen MetaLeft MetaRight ContextMenu"),
    (163, "MediaTrackNext MediaPlayPause MediaTrackPrevious MediaStop"),
    (183, "F13 F14 F15 F16 F17 F18 F19 F20 F21 F22 F23 F24"),
) for code, name in enumerate(names.split(), first)}
BUTTONS = {0: 0x110, 1: 0x112, 2: 0x111, 3: 0x113, 4: 0x114}

SHIFT, LOCK, CONTROL, ALT, NUM, SUPER, LEVEL3 = (1 << i for i in
                                                 (0, 1, 2, 3, 4, 6, 7))
MODIFIERS = {KEYS[name]: bit for name, bit in (
    ("ShiftLeft", SHIFT), ("ShiftRight", SHIFT), ("ControlLeft", CONTROL),
    ("ControlRight", CONTROL), ("AltLeft", ALT), ("AltRight", ALT),
    ("MetaLeft", SUPER), ("MetaRight", SUPER))}

# used if the compositor has no keyboard whose layout we could take over
PLAIN_KEYMAP = b"""xkb_keymap {
xkb_keycodes { include "evdev+aliases(qwerty)" };
xkb_types { include "complete" };
xkb_compat { include "complete" };
xkb_symbols { include "pc+us+inet(evdev)" };
};
\0"""


class Input(Connection):
    """A virtual keyboard and pointer.

    Positions are on the given screen, but movement can leave it.
    """
    speed = 1.0            # of scrolling

    def setup(self):
        keyboards = self.get("zwp_virtual_keyboard_manager_v1", 1)
        pointers = self.get("zwlr_virtual_pointer_manager_v1", 2)
        if not keyboards or not pointers or pointers[1] < 2:
            raise WaylandError("the compositor does not support virtual "
                               "keyboards and pointers")
        self.down = set()      # Linux numbers of held keys
        self.held = set()      # and buttons
        self.locked = NUM      # Mac number pads always type numbers
        self.keymap = None
        can = []
        seat, _ = self.get("wl_seat", 1, lambda op, d: can.append(
            struct.unpack("=I", d)[0]) if op == 0 else None)
        self.roundtrip()
        if can and can[-1] & 2:  # there is a keyboard
            self.send(seat, 1, struct.pack("=I", self.new(self.on_keyboard)))
            self.roundtrip()
        keymap = self.keymap or PLAIN_KEYMAP
        # on many layouts the right Alt key types a third set of characters
        self.modifiers = dict(MODIFIERS)
        if re.search(rb"key\s+<RALT>\s*\{[^}]*(ISO_Level3_Shift|0xfe03)",
                     keymap):
            self.modifiers[KEYS["AltRight"]] = LEVEL3

        self.keyboard = self.new()
        self.send(keyboards[0], 0, struct.pack("=II", seat, self.keyboard))
        with tempfile.TemporaryFile(dir=os.environ["XDG_RUNTIME_DIR"]) as f:
            f.write(keymap)
            f.flush()
            self.send(self.keyboard, 0, struct.pack("=II", 1, len(keymap)),
                      f.fileno())
        self.pointer = self.new()
        self.send(pointers[0], 2,
                  struct.pack("=III", seat, self.output, self.pointer))
        self.send_modifiers()
        self.roundtrip()

    def on_keyboard(self, op, d):
        if op != 0:
            return
        kind, size = struct.unpack("=II", d)
        fd = self.fds.pop(0)
        try:
            if kind == 1 and size:
                with mmap.mmap(fd, size, mmap.MAP_PRIVATE,
                               mmap.PROT_READ) as m:
                    text = m[:]
                # tools that type for you leave odd little keymaps behind
                if b"key <LWIN>" in text and b"key <AD12>" in text:
                    self.keymap = text
        finally:
            os.close(fd)

    def now(self):
        return int(time.monotonic() * 1000) & 0xFFFFFFFF

    def send_modifiers(self):
        depressed = 0
        for code in self.down:
            depressed |= self.modifiers.get(code, 0)
        self.send(self.keyboard, 2,
                  struct.pack("=IIII", depressed, 0, self.locked, 0))

    def key(self, name, down):
        code = KEYS.get(name)
        if code is None or down == (code in self.down):
            return
        (self.down.add if down else self.down.remove)(code)
        self.send(self.keyboard, 1, struct.pack("=III", self.now(), code, down))
        if name == "CapsLock" and down:
            self.locked ^= LOCK
        if code in self.modifiers or name == "CapsLock":
            self.send_modifiers()

    def move(self, x, y):
        """To a place on the screen, both from 0 to 1."""
        x, y = (round(min(max(v, 0), 1) * (STEPS - 1)) for v in (x, y))
        self.send(self.pointer, 1, struct.pack("=IIIII", self.now(), x, y,
                                               STEPS, STEPS))
        self.send(self.pointer, 4)

    def push(self, dx, dy):
        """By a distance, also onto the other screens."""
        dx, dy = (round(min(max(v, -5000), 5000) * 256) for v in (dx, dy))
        self.send(self.pointer, 0, struct.pack("=Iii", self.now(), dx, dy))
        self.send(self.pointer, 4)

    def button(self, number, down):
        code = BUTTONS.get(number)
        if code is None or down == (code in self.held):
            return
        (self.held.add if down else self.held.remove)(code)
        self.send(self.pointer, 2, struct.pack("=III", self.now(), code, down))
        self.send(self.pointer, 4)

    def scroll(self, dx, dy, exact=0):
        """By an amount that follows the desktop's speed, unless exact."""
        if not exact:
            dx, dy = dx * self.speed, dy * self.speed
        # Never tell that the fingers are gone: some programs then add
        # momentum, which the other computer has already done.
        self.send(self.pointer, 5, struct.pack("=I", FINGER))
        for axis, by in ((1, dx), (0, dy)):
            if by:
                by = round(min(max(by, -5000), 5000) * 256)
                self.send(self.pointer, 3,
                          struct.pack("=IIi", self.now(), axis, by))
        self.send(self.pointer, 4)

    def do(self, message):
        """One action of a page: a list with a letter first."""
        kind, *rest = message
        if not all(isinstance(v, (int, float)) and math.isfinite(v)
                   for v in rest[kind == "k":]):
            raise ValueError("not a number")
        if kind == "k":
            name, down = rest
            self.key(str(name), bool(down))
        elif kind == "m":
            self.move(*rest)
        elif kind == "r":
            self.push(*rest)
        elif kind == "b":
            number, down = rest
            self.button(number, bool(down))
        elif kind == "s":
            self.scroll(*rest)
        else:
            raise ValueError("unknown action")

    def release(self):
        for code in list(self.held):
            self.send(self.pointer, 2, struct.pack("=III", self.now(), code, 0))
        self.send(self.pointer, 4)
        for code in list(self.down):
            self.send(self.keyboard, 1,
                      struct.pack("=III", self.now(), code, 0))
        self.down, self.held = set(), set()
        self.locked = NUM
        self.send_modifiers()
        self.roundtrip()  # or closing right away might lose them


# ------------------------------------------------------------ the page's side

def accept_key(key):
    """What a WebSocket server answers to prove that it is one."""
    return base64.b64encode(hashlib.sha1(
        key.encode() + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    ).digest()).decode()


def message(read):
    """The next message from a browser, or None at the end."""
    while True:
        head = read(2)
        if len(head) < 2:
            return None
        kind, size = head[0] & 15, head[1] & 127
        if size == 126:
            size, = struct.unpack(">H", read(2))
        # Ours are short, so browsers never split them. They always mask them.
        if not head[0] & 128 or not head[1] & 128 or size == 127 or \
                size > LONGEST:
            raise ValueError("not a message of ours")
        mask, body = read(4), read(size)
        if len(mask) < 4 or len(body) < size:
            return None
        if kind == 8:
            return None
        if kind == 1:
            return bytes(b ^ mask[i & 3] for i, b in enumerate(body))


class Inputs:
    """The pages that control this computer at the moment."""

    def __init__(self, screen, make=Input):
        self.screen = screen
        self.make = make
        self.allowed = False
        self.open = set()
        self.lock = threading.Lock()

    def allow(self, on):
        """Whether pages may take control. Turning it off ends it at once."""
        with self.lock:
            self.allowed = on
            for sock in () if on else self.open:
                try:  # not SSLSocket's own version: another thread uses it
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                except OSError:
                    pass

    def serve(self, sock, read, start):
        """Do what a page says until it leaves.

        read(n) returns bytes from it, start() accepts its request. Returns
        whether it got that far.
        """
        with self.lock:
            if not self.allowed:
                return False
            self.open.add(sock)
        device = None
        started = False
        try:
            device = self.make(self.screen.comp.name)
            device.speed = self.screen.comp.scroll_speed()
            started = True
            start()
            sock.settimeout(SILENT)
            while True:
                text = message(read)
                if text is None:
                    break
                for action in json.loads(text):
                    device.do(action)
                # hear about errors, and about our screen going away
                device.poll()
        except (WaylandError, OSError) as e:
            if not isinstance(e, (socket.timeout, ConnectionError,
                                  ssl.SSLError)):
                print(f"Input: {e}", flush=True)
        except (ValueError, TypeError, RecursionError):
            print("Input: a page sent something odd", flush=True)
        finally:
            with self.lock:
                self.open.discard(sock)
            if device:
                try:
                    device.release()
                except (WaylandError, OSError):
                    pass
                device.close()
        return started
