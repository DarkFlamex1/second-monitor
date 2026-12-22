# SecondMonitor

Use a Mac, or any computer with a browser, as an extra screen for a Linux desktop.

- `monitor_latest.py` creates a virtual screen in Hyprland or Sway and serves it as a web page.
- The page sends its size, and the virtual screen matches it.
- Only changed parts of the screen are sent.
- View only. Keyboard and mouse stay on the Linux computer.
- The screen is removed when the page closes.

## Requirements

| For | Needs |
|---|---|
| Running | Linux, Hyprland or Sway, `uv` or Python 3.9+ |
| `--https` | `openssl` |
| `--hotspot` | `sudo`, `bash`, `iw`, `wpa_supplicant`, `dnsmasq`, `iptables`, and a Wi-Fi card that can be client and access point at once |
| Thunderbolt | Thunderbolt or USB4 on both computers and the cable, NetworkManager, `dnsmasq` |
| Picture modes other than Exact | `libjpeg-turbo` |
| Perf test | Hyprland, and `kitty`, `alacritty` or `foot` |

Viewer: a current browser with WebGL 2.

## Run

Start it from a terminal inside the desktop session. Open the printed address on the other computer. Ctrl+C stops it.

Own Wi-Fi, no internet for the viewer:

```bash
uv run monitor_latest.py --hotspot
```

Existing network, encrypted:

```bash
uv run monitor_latest.py --lan --https
```

Thunderbolt cable, after the [one-time setup](#thunderbolt):

```bash
uv run monitor_latest.py --lan 10.78.0.1 --level 1 --picture exact
```

SSH tunnel. Start the script without options, then run this on the viewer and open the printed address there:

```bash
ssh -L 8000:localhost:8000 user@linux-ip
```

## Options

| Option | Default | Description |
|---|---|---|
| `--hotspot` | off | Create the Wi-Fi network `linux-screen` and listen only on `10.77.0.1` |
| `--lan [IP]` | off | Listen on the local network. Give an IP to choose the interface |
| `--https` | off | Encrypt with a self-signed certificate. The browser warns once |
| `--port PORT` | `8000` | Port |
| `--fps FPS` | `60` | Starting frame rate limit, 1 to 60 |
| `--scale SCALE` | `2` | Starting desktop scale, 0.5 to 4 |
| `--picture MODE` | `balanced` | Starting picture mode: `exact`, `balanced`, `fast`, `fastest` |
| `--level LEVEL` | `6` | Starting compression level, 1 to 9. Higher sends less data and uses more CPU |
| `-h`, `--help` | | Show help |

`--hotspot` and `--lan` cannot be combined. Without either, the page is available on `localhost` only.

## Page controls

Click for full screen.

| Key | Action |
|---|---|
| `M` | Settings |
| `S` | Statistics |
| `W` | Keep Wi-Fi awake on or off |
| `1` `2` `3` `4` | Picture mode: Exact, Balanced, Fast, Fastest |
| `Esc` | Close settings |

Settings are stored in the browser.

| Setting | Description |
|---|---|
| Resolution | Match the window, a percentage of it, a preset or a custom size. Smaller is faster |
| Desktop scale | Size of text and windows |
| Picture | See below |
| Compression | Light (1), Medium (3), Strong (6), Maximum (9) |
| Keep Wi-Fi awake | Sends small requests all the time to avoid Wi-Fi sleep delays |
| Frame rate limit | 10, 15, 30 or 60 fps |
| Show statistics | Delay per stage, round trip, bandwidth and frame size |

| Picture mode | Behavior |
|---|---|
| Exact | Every pixel exact |
| Balanced | Text exact, pictures as JPEG quality 85 |
| Fast | JPEG quality 60 where it is smaller |
| Fastest | JPEG quality 35 where it is smaller |

JPEG parts are replaced with exact pixels once they stop changing.

## Hotspot

- The laptop stays on its own Wi-Fi. The viewer gets an address, no router and no DNS.
- The firewall allows the viewer to reach the page and DHCP. Everything else is blocked.
- Stopping the script removes the hotspot and its firewall rules.
- The hotspot uses the channel of the current Wi-Fi connection. Radar channels (52 to 144) are refused.

To hold the laptop on 2.4 GHz:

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

A Thunderbolt cable between the two computers works as a network link. A USB-C port without Thunderbolt or USB4 usually does not.

The laptop is always `10.78.0.1` and gives the viewer an address by DHCP.

### Setup

Once, on the laptop. Create the connection:

```bash
sudo nmcli connection add type ethernet ifname thunderbolt0 con-name tb-screen ipv4.method shared ipv4.addresses 10.78.0.1/24 ipv6.method disabled connection.autoconnect-priority 10
```

Allow DHCP and the page if `ufw` is active:

```bash
sudo ufw allow in on thunderbolt0 to any port 67 proto udp
sudo ufw allow in on thunderbolt0 to any port 8000 proto tcp
```

Plug in the cable and activate the connection:

```bash
sudo nmcli connection up tb-screen
```

On a Mac, leave System Settings > Network > Thunderbolt Bridge > Details > TCP/IP on **Using DHCP**, the default.

### Use

Plug in the cable before starting the script, then run:

```bash
uv run monitor_latest.py --lan 10.78.0.1 --level 1 --picture exact
```

- Give the IP. Plain `--lan` picks the main network, usually Wi-Fi.
- `--level 1` compresses less, which saves CPU time. The cable has bandwidth to spare.
- Without `--https` the page is not encrypted, but it is only served on the cable's address.

### Problems

Show the laptop's address on the cable:

```bash
ip -br addr show thunderbolt0
```

| Symptom | Fix |
|---|---|
| `thunderbolt0` does not exist | Check the cable and that both ports are Thunderbolt or USB4 |
| `Cannot assign requested address`, or the address starts with `169.254` | `sudo nmcli connection up tb-screen` |
| The viewer gets no `10.78.0.x` address | Check the port 67 rule, then replug the cable |
| The viewer has an address but the page does not load | Check the port 8000 rule and the code at the end of the address |
| The Mac loses internet while connected | Move Wi-Fi above Thunderbolt Bridge in the Mac's network service order. Shared mode also offers the laptop as a router |

### Undo

```bash
sudo nmcli connection delete tb-screen
sudo ufw delete allow in on thunderbolt0 to any port 67 proto udp
sudo ufw delete allow in on thunderbolt0 to any port 8000 proto tcp
```

## Perf test

Press `M`, then **Perf test**. It takes about 45 seconds. Leave the page visible.

Terminals open on the extra screen and run these steps:

| Step | Activity |
|---|---|
| `idle` | Nothing |
| `open` | Open four terminals |
| `close` | Close them |
| `typing` | One character every 80 ms |
| `ls` | `ls -la /usr/bin` again and again |
| `scroll` | One new line every 30 ms |
| `pages` | Scroll a full page down and up |
| `colors` | Change every cell |

The result appears on the page and in the terminal. Two files are saved in `perf-logs/`:

- `DATE-TIME.txt`: the summary
- `DATE-TIME.json`: settings, Wi-Fi link, pings, spikes and every frame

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
| `perf-logs/` | Perf test results |

Delete the code or password file to get a new one at the next start.

## License

[MIT](LICENSE)
