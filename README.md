# SecondMonitor

Turn a Mac, or anything with a modern browser, into an extra monitor for your Linux desktop. There's nothing to install on the other computer.

It adds a virtual screen to Hyprland or Sway and streams it to a web page. The screen resizes to fit the browser window, and only the parts that change are sent. If you allow it, the page can also [control Linux](#keyboard-and-pointer) with the other computer's keyboard and pointer. Close the page and the extra screen goes away.

There are two ways to run it:

- **The app**: a tray icon, a settings window and the `second-monitor` command.
- **The plain script**: `monitor_latest.py`, which runs in a terminal and needs nothing but Python 3.9.

## Requirements

| For | Needs |
|---|---|
| The app | Linux, Hyprland or Sway, systemd, Python 3.11+, GTK 4, libadwaita, `python-gobject`, polkit. `qrencode` for QR codes |
| The plain script | Linux, Hyprland or Sway, `uv` or Python 3.9+, and the `second_monitor` folder beside it |
| `--https` | `openssl` |
| `--hotspot` | `sudo`, `bash`, `iw`, `wpa_supplicant`, `dnsmasq`, `iptables`, and a Wi-Fi card that can be client and access point at once |
| Thunderbolt | Thunderbolt or USB4 on both computers and the cable, NetworkManager, `dnsmasq` |
| `--performance` | `sudo`, `bash`, and a CPU with an energy preference setting |
| Picture modes other than Exact | `libjpeg-turbo` |
| Picture mode Video | An NVIDIA card that runs the desktop, `ffmpeg`, and to build it a C compiler. See [Video](#video) |
| Performance test | Hyprland, and `kitty`, `alacritty` or `foot` |

The other computer only needs an up-to-date browser with WebGL 2.

## The app

### Install

On Arch and its relatives:

```bash
cd packaging && makepkg -si
```

Or run `./second-monitor` from this folder without installing. Then password prompts show a file path instead of a proper text, and the examples below need `./` in front.

### Tray and window

Open **Second Monitor** from your launcher, or run:

```bash
second-monitor tray
```

Click the icon for the settings window, or right-click it for the menu. To always have it, turn on **System > Start at login**.

The tray needs a bar that shows tray icons, such as Noctalia or Waybar.

To toggle the screen with a key in Hyprland, add one of these to your config:

```lua
hl.bind("SUPER + F9", hl.dsp.exec_cmd("second-monitor toggle"))
```

```ini
bind = SUPER, F9, exec, second-monitor toggle
```

If your Hyprland config reacts to new monitors, for example to dock, have it ignore the one called `mac`.

### Commands

```bash
second-monitor on --via thunderbolt
```

| Command | Action |
|---|---|
| `on [--via local\|lan\|hotspot\|thunderbolt]` | Make the screen available. The connection is remembered |
| `off`, `toggle` | Remove the screen and stop listening, or switch |
| `status` | Show the address, Wi-Fi password and screen size |
| `set [NAME] [VALUE]` | List or change settings |
| `thunderbolt setup\|remove` | [Set up the cable](#thunderbolt), or undo that |
| `tray`, `settings` | Show the tray icon, or open the window |
| `performance on\|off` | [Performance mode](#performance-mode), also while the screen is on |
| `perf` | Run the [performance test](#performance-test) in the open page |
| `doctor` | Check what this computer is ready for |
| `quit` | Turn off and stop the background program |

- Add `--json` to `on`, `off`, `toggle`, `status`, `set` and `performance` for use in scripts.
- The hotspot and performance mode ask for your password in a window.
- `via`, `address`, `port` and `https` restart the connection, and an open page reconnects. If the new settings don't work, the old ones come back.
- `resolution`, `scale`, `fps`, `picture`, `level`, `awake`, `position` and `input` apply at once. All but `position` and `input` can also be changed in the page.
- Everything is undone if the background program crashes. Its log is in `journalctl --user -u second-monitor`.
- The only part that runs as root is [`helper`](helper). It does three fixed things: CPU speed, the hotspot, and the firewall rules for the cable.

## The plain script

Run the script from a terminal in your desktop session, then open the address it prints on the other computer. Press Ctrl+C to stop.

To connect over a Wi-Fi hotspot made by the script (the other computer won't have internet through it):

```bash
uv run monitor_latest.py --hotspot
```

To use the network you're already on, with encryption:

```bash
uv run monitor_latest.py --lan --https
```

To use an SSH tunnel, start the script without options. Then run this on the other computer and open the printed address there:

```bash
ssh -L 8000:localhost:8000 user@linux-ip
```

For the fastest connection, use a [Thunderbolt cable](#thunderbolt).

### Options

| Option | Default | Description |
|---|---|---|
| `--hotspot` | off | Create the Wi-Fi network `linux-screen` and listen only on `10.77.0.1` |
| `--lan [IP]` | off | Listen on the local network. Give an IP to choose the interface |
| `--input` | off | Let the page [use the keyboard and pointer](#keyboard-and-pointer). With `--lan` this needs `--https` |
| `--https` | off | Encrypt with a self-signed certificate. The browser warns once |
| `--performance` | off | Keep the CPU at full speed while running, for less delay. See [Performance mode](#performance-mode) |
| `--port PORT` | `8000` | Port |
| `--fps FPS` | `60` | Starting frame rate limit, 1 to 60 |
| `--scale SCALE` | `2` | Starting desktop scale, 0.5 to 4 |
| `--picture MODE` | `balanced` | Starting picture mode: `exact`, `balanced`, `fast`, `fastest`, [`video`](#video) |
| `--level LEVEL` | `6` | Starting compression level, 1 to 9. Higher sends less data and uses more CPU |
| `-h`, `--help` | | Show help |

`--hotspot` and `--lan` cannot be combined. Without either, the page is available on `localhost` only.

## Video

The `video` picture mode has the least delay while things move. The NVIDIA card turns the screen into HEVC video by itself, so the picture never passes through normal memory. When nothing has moved for a moment, exact pixels replace the video. Something that never stops moving, such as a spinner, keeps the whole screen on video, which looks almost the same.

It needs:

- the desktop itself to run on an NVIDIA card, not only to have one
- `ffmpeg`, and the video part built once: `./build-video` (the package does this for you). Build it again if it stops loading after a big ffmpeg update
- a browser that can decode HEVC 4:4:4, such as Chrome on a recent Mac, and an `https` or `localhost` address

If any of these is missing, it uses `balanced` instead, and the page's settings say why.

## Keyboard and pointer

The other computer's keyboard, mouse and touchpad can control Linux. This is off until you turn it on, here on the Linux computer:

```bash
second-monitor set input on
```

Or use **System > Keyboard and pointer from the page** in the settings window, or `--input` with the plain script. Then click the page. It goes full screen, and everything you type goes to Linux.

- Ctrl+Option+M (Ctrl+Alt+M on a PC) stops and opens the page's settings. Click to continue.
- In Chrome, hold Esc to leave full screen. A short press goes to Linux.
- Whoever has the page's address can control your computer, so only turn it on where you trust that. On the local network it needs HTTPS.
- In browsers that can lock the pointer, such as Chrome, it can move past the edge onto your other monitors. If you lose it there, press Ctrl+Option+M and click the page: it comes back to where you clicked.
- Several pages can control Linux at once. They share one pointer and one focused window. Keep them the same size, as they also share the one extra screen.
- Two-finger scrolling and pinch to zoom work. Browsers don't tell pages about swipes with three or four fingers.

### Getting every shortcut from a Mac

Use Chrome, and an `https` or `localhost` address. Only then can the page take shortcuts such as Cmd+W, Cmd+Q and a short Esc. Chrome asks for permission the first time.

macOS handles its own shortcuts before Chrome sees them, so the keys are arranged to avoid them:

| Mac key | On Linux | With **Option and Cmd** set to *Alt and Super* |
|---|---|---|
| Left Option | Super | Alt |
| Right Option | Alt | Alt |
| Cmd | Alt | Super |

This is also where a PC keyboard has them. macOS uses almost no Option shortcuts, so Super+Tab, Super+Space and Super+Shift+3 arrive. Use the right Option key for Alt+Tab.

| Taken by macOS | What to do |
|---|---|
| Ctrl+arrows, Ctrl+Space, Cmd+Space, Cmd+`` ` ``, Cmd+Shift+3 to 5 | Turn them off in System Settings > Keyboard > Keyboard Shortcuts, then **quit and reopen Chrome**, which only reads them at the start |
| F1 to F12 | Hold Fn, or turn on "Use F1, F2, etc. keys as standard function keys" there |
| Cmd+Tab, Cmd+Option+Esc, Ctrl+Cmd+Q, the power button | Cannot be passed on |
| Swipes with three or four fingers | Turn them off in System Settings > Trackpad > More Gestures if they get in the way |

## Page controls

Click for full screen, or to control Linux if that is on. These keys work while you are not controlling it:

| Key | Action |
|---|---|
| `M` | Settings |
| `S` | Statistics |
| `W` | Keep Wi-Fi awake on or off |
| `1` `2` `3` `4` `5` | Picture mode: Exact, Balanced, Fast, Fastest, Video |
| `Esc` | Close settings |

With the app, settings are kept on the Linux computer, and changes on either side show up on the other at once. With the plain script, each browser keeps its own.

| Setting | Description |
|---|---|
| Resolution | Match the window, a percentage of it, a preset or a custom size. Smaller is faster |
| Desktop scale | Size of text and windows |
| Option and Cmd | Which Mac keys are Super and Alt. See [Keyboard and pointer](#keyboard-and-pointer) |
| Picture | See below |
| Compression | Light (1), Medium (3), Strong (6), Maximum (9) |
| Keep Wi-Fi awake | Pings constantly so the Wi-Fi radio doesn't doze off and add lag |
| Frame rate limit | 10, 15, 30 or 60 fps |
| Show statistics | Delay per stage, round trip, bandwidth and frame size |

| Picture mode | Behavior |
|---|---|
| Exact | Shows every pixel exactly |
| Balanced | Keeps text exact and sends pictures as JPEG (quality 85) |
| Fast | Uses JPEG (quality 60) wherever it's smaller |
| Fastest | Uses JPEG (quality 35) wherever it's smaller |
| Video | Sends [video](#video) while things move, with an NVIDIA card |

JPEG parts are replaced with exact pixels once they stop changing.

## Hotspot

- Your Linux computer stays on its normal Wi-Fi. The other computer can open the page but can't get online through the hotspot.
- The firewall blocks everything from the hotspot except the page and DHCP.
- Stopping the script removes the hotspot and its firewall rules.
- The hotspot uses the channel of the current Wi-Fi connection. Radar channels (52 to 144) are refused.

To keep the Linux computer on 2.4 GHz:

```bash
nmcli connection modify WIFI_NAME 802-11-wireless.band bg
nmcli connection up WIFI_NAME
```

To undo it, set the band to `""` and connect again.

For more speed, set the router to channel 36 to 48 or 149 to 161.

## Local network

Allow the port if `ufw` is active. Adjust the subnet:

```bash
sudo ufw allow from 192.168.1.0/24 to any port 8000 proto tcp
```

## Thunderbolt

You can also connect the two computers directly with a Thunderbolt cable. Both need Thunderbolt or USB4, as plain USB-C usually won't work.

The Linux computer is always `10.78.0.1` and gives the other computer an address by DHCP.

### Setup

You only need to do this once, on the Linux computer:

```bash
second-monitor thunderbolt setup
```

This adds a NetworkManager connection called `tb-screen`. If `ufw` is on, it also asks for your password to allow DHCP and the page on the cable. Run it again if you change the port. Then plug in the cable.

On a Mac, leave System Settings > Network > Thunderbolt Bridge > Details > TCP/IP on **Using DHCP**, the default.

### Use

Plug in the cable, then run:

```bash
second-monitor on --via thunderbolt
```

Or with the plain script:

```bash
uv run monitor_latest.py --lan 10.78.0.1 --level 1 --picture exact
```

- With the plain script, give the IP. Plain `--lan` picks the main network, usually Wi-Fi.
- The cable is fast enough that heavy compression only wastes CPU time, so use level 1: `second-monitor set level 1`.
- Add `--performance` for less delay.
- Without `--https` the page is not encrypted, but it is only served on the cable's address.

### Troubleshooting

Check the Linux computer's address on the cable:

```bash
ip -br addr show thunderbolt0
```

| Symptom | Fix |
|---|---|
| `thunderbolt0` does not exist | Check the cable and that both ports are Thunderbolt or USB4 |
| `Cannot assign requested address`, or the address starts with `169.254` | `sudo nmcli connection up tb-screen` |
| The other computer gets no `10.78.0.x` address | Run the setup again, then replug the cable |
| The other computer has an address but the page does not load | Run the setup again, and check the code at the end of the address |
| The Mac loses internet while connected | Move Wi-Fi above Thunderbolt Bridge in the Mac's network service order. The Linux computer also offers itself as a router |

### Removing it

```bash
second-monitor thunderbolt remove
```

## Performance mode

The CPU slows down between frames to save power, which adds delay. `--performance` stops that while the script runs and restores your setting when it ends.

With the [video](#video) picture mode, an NVIDIA card also slows down after a few seconds, as this is light work for it. Performance mode keeps it fast while things move, and lets go after 30 seconds without movement. On an RTX 3070 laptop this takes about 7 W, and typing needs 11 instead of 25 ms to encode.

- It asks for your `sudo` password and uses more power.
- It resets the NVIDIA card's clock limits at the end, also if you had set your own with `nvidia-smi`.
- Plugging in or unplugging the charger may reset it. Restart the script to set it again.
- Keep the laptop plugged in. On battery the graphics chip also runs slower.

## Performance test

Press `M`, then **Perf test**. It takes about 45 seconds. Leave the page visible.

Terminals open on the extra screen and run these steps:

| Step | Activity |
|---|---|
| `idle` | Nothing |
| `open` | Open four terminals |
| `close` | Close them |
| `typing` | One character every 80 ms |
| `ls` | Run `ls -la /usr/bin` on repeat |
| `scroll` | One new line every 30 ms |
| `pages` | Scroll a full page down and up |
| `colors` | Change every cell |

The result appears on the page and in the terminal. Two files are saved in `perf-logs/`:

- `DATE-TIME.txt`: the summary
- `DATE-TIME.json`: settings, Wi-Fi link, pings, spikes and every frame

If the page doesn't answer within 10 seconds, the script saves its own half with `-server-only` in the name.

| Column | Meaning |
|---|---|
| `fps` | Frames shown per second |
| `delay` | Average time from drawn on Linux to drawn in the browser |
| `p95`, `max` | 95th percentile and highest delay |
| `capt` | Reading the screen |
| `wait` | Waiting for the previous frame to finish |
| `find` | Finding changed areas |
| `pack` | Compressing |
| `net` | Network |
| `draw` | Unpacking and drawing in the browser |
| `KB` | Average frame size |
| `ping` | Median round trip |
| `spikes` | Frames with 100 ms delay or more |

Times are in milliseconds. Each spike lists the stage furthest above its median.

## Files

| Path | Content |
|---|---|
| `~/.local/share/mon/link-code` | Code at the end of the `--lan` and `localhost` address |
| `~/.local/share/mon/hotspot-password` | Hotspot password |
| `~/.local/share/mon/*.crt`, `*.key` | Certificates for `--https` |
| `~/.config/second-monitor/config.toml` | Settings of the app |
| `~/.local/share/second-monitor/perf-logs/` | Performance test results of the app |
| `perf-logs/` | Performance test results of the plain script |

Delete the code or password file to get a new one at the next start.

## Tests

These need no packages, desktop or root:

```bash
python3 -m unittest
```

## License

[MIT](LICENSE)
