# PdaNet for Linux: how it works

This is the technical documentation: the design, the measurements behind it,
the protocol notes, the packaging and the tests. If you only want to install
and use the program, the [README](../README.md) is the short version; it
also exists [in Persian](../README.fa.md).

A Linux client for **PdaNet+**, the Android app that shares a phone's internet
connection with a computer. It is a from-scratch reimplementation of the
Windows PdaNet desktop program: the same job, the same wire protocol, but a
GTK4 / libadwaita interface instead of Win32.

When it is running, your traffic leaves through a **real network card**
(`pdtun0`) — the way a USB modem or a VPN adapter appears — not through a
proxy setting. Nothing else on the system has to be reconfigured.

![The main window, connected](window-connected.png)

---

## What it does

```
  application
      │  ordinary TCP
      ▼
  ┌──────────────┐
  │   pdtun0     │   a TUN card owned by NetworkManager
  └──────┬───────┘
         │  SOCKS5 on 127.0.0.1
         ▼
  ┌──────────────┐
  │ Socks5Server │   pdanet_linux/core/socks.py
  └──────┬───────┘
         │  the phone's own protocol, 32-byte frames
         ▼
  ┌──────────────┐
  │  PdanetLink  │   pdanet_linux/core/pdanet_link.py
  └──────┬───────┘
         │  adb forward tcp:<port> → localabstract:pdanet
         ▼
  ┌──────────────┐
  │  PdaNet+ app │   opens a real socket on the phone
  └──────┬───────┘
         ▼
      internet
```

The phone does the actual connecting. The desktop only multiplexes streams and
moves bytes; it never needs a TCP stack of its own.

### No administrator password

Creating a TUN device and steering routes into it normally needs
`CAP_NET_ADMIN`, and asking for it on every `ip` command means a password
prompt each time — with the auto-connect watcher, every few seconds.

Instead the card is created by **NetworkManager** as a connection owned by you
(`connection.permissions user:$USER`). polkit lets an active local session add,
activate, and delete its own connections, so this needs no authentication at
all. NetworkManager sets the MTU, the address, the routes, and the DNS; the
tunnel process then receives the interface descriptor as an inherited file
descriptor (`HEV_TUN_FD`), which is why it never has to configure the device
itself and never needs privilege.

The bundled `hev-socks5-tunnel` is built with this support. On a machine
without NetworkManager the program falls back to the old `pkexec`/`sudo` path
and says so.

Three properties of the connection are load-bearing, and each one was measured
rather than assumed:

* **`tun.owner` is set to your uid.** The kernel lets a process open an
  existing TUN device only if it holds `CAP_NET_ADMIN` *or* its effective uid
  matches the device's owner (`tun_permitted()` in `drivers/net/tun.c`).
  NetworkManager runs as root, so without this property the card would be
  created and then refused to the very process that has to read it.
* **`tun.multi-queue` is `no`.** The kernel steers packets across queues by
  flow hash, so an unread queue silently swallows whole connections while
  other flows keep working -- measured with eight flows: 2 to 6 of them
  vanished per run, against 8 of 8 with a single queue. Single-queue fails
  loudly with `EBUSY` instead, which is the failure mode worth having.
* **NetworkManager closes its own descriptor.** `nm_platform_link_tun_add()` is
  called with a NULL `out_fd` while the fd is owned by an `nm_auto_close`
  variable, and the device is created persistent, so by attach time nobody
  holds the queue. `tools/test_tun_persist.py` reproduces that sequence.

### Nothing breaks while connecting

The card is brought up **inert**: address only, no default route, no DNS. A
default route pointing at a TUN device that nothing is reading discards every
packet, so a failure at this stage cannot take the desktop offline.

Routing is applied only after the phone link, the relay, and the tunnel process
have all been confirmed alive, and it is applied with `nmcli device reapply`,
which updates the live device in place. Re-activating the connection instead
would recreate the device and orphan the descriptor the tunnel is reading from.
On disconnect the routes come down first, then the tunnel stops.

### Nothing breaks while connected, either

Once connected the program watches the link, every three seconds, and ends the
connection after three unhealthy passes in a row. What counts as "unhealthy"
matters more than it looks, because the program's own log showed what the
wrong answer costs: on one desktop it cut a working connection five times in a
session. The tunnel was running, the card was up, and in the 24 seconds before
each cut the tunnel opened 3 to 42 new connections through the phone.

The check used to be one probe: ask the phone to connect to `1.1.1.1:443`. A
carrier that filters or delays that one address makes the probe fail while
everything else works, and after three such passes the program cut a link that
was carrying traffic. So the probe is no longer the first word:

1. **The link's socket.** If it is gone, the phone is gone. Unhealthy at once.
2. **The phone's own traffic.** Every stream the phone opens, every byte it
   sends back and every stream it closes arrives as a frame. A frame in the
   last eight seconds is the phone answering, and that is that; no probe is
   sent.
3. **The probe**, only when the phone has been silent. It is a last resort
   for a link that is up and idle, where nothing else can tell.

A phone that is really pulled is still noticed at once: its socket closing is
what reports it, and that is step 1. `tools/test_health_evidence.py` rebuilds
both ways the probe can fail, with traffic flowing, and fails on the old code
with the three unhealthy passes the desktop saw.

### How the card wins the route

A default route loses to a VPN in two different ways, and both were measured in
a throwaway network namespace:

- **Policy routing.** WireGuard and WARP add

  ```
  218:	from all lookup main suppress_prefixlength 0
  219:	not from all fwmark 0xca6c lookup 51820
  ```

  The first rule suppresses routes of prefix length 0 — exactly the default
  route, and nothing else — so a `default dev pdtun0 metric 0` is skipped no
  matter what metric it carries. Measured: with those rules in place,
  `ip route get 1.1.1.1` returned the VPN's device, not the card.

- **`redirect-gateway def1`.** OpenVPN leaves the default route alone and adds
  `0.0.0.0/1` plus `128.0.0.0/1` at metric 0. That is more specific than a
  default, and a card installing the same two prefixes loses the tie on metric.
  Measured: with a def1 pair at metric 0 present, a card `/1` pair at metric 1
  did not win a single lookup. This is not hypothetical — it is the shape of
  the machine this was fixed on.

Both hazards have one answer: cover the space with routes *longer* than a `/1`.
The card installs four quarters of the IPv4 space:

```
0.0.0.0/2     dev pdtun0
64.0.0.0/2    dev pdtun0
128.0.0.0/2   dev pdtun0
192.0.0.0/2   dev pdtun0
```

None of them is a prefix-length-0 route, so the suppression rule leaves them
alone, and each is longer than any def1 half, so prefix length is compared
before metric and the card wins the tie. Measured in the same namespace: the
quarters at **metric 50** won `ip route get` for every probe destination with
the def1 pair at metric 0 present, and still won once WireGuard's two rules
were added. That metric is deliberately worse than both, which shows metric is
not what decided it.

A tunnel that installs `/2` routes of its own would still win on metric. That
is reported rather than answered by escalating to `/3` and `/4`: each step
narrower steals more specific destinations from the other tunnel, and every VPN
in common use stops at the def1 pair.

The metric is still negotiated, but only to avoid a collision with an existing
route of the same prefix: one below the best default route already installed,
never below 1.

Nothing in this program decides routing by parsing `ip route show default`,
because that table is not what the kernel consults. It asks the kernel what it
would really do:

```
ip -4 route get 1.1.1.1     # -> dev pdtun0  (the card is winning)
```

`route_conflict()` probes two destinations that way. If something still
escapes the card, the window names the device that is winning — *"the kernel
sends it to utun420"* — instead of showing a false **Connected**.

The check runs before the phone link is opened, again the instant the routes
are applied (so the very first "Connected" is already honest), and every few
seconds afterwards. It also catches the reverse failure: a card that
disappears underneath a still-healthy tunnel after a NetworkManager restart,
which would otherwise leave the window on **Connected** over a device that no
longer exists.

### What works, and why `ping` does not

Everything that speaks TCP works: browsers, mail, SSH, `curl`, `git`, package
managers, and every command-line tool that uses a normal socket. DNS works too,
because `mapdns` carries it over TCP.

ICMP does not work, and cannot. The phone's protocol opens one ordinary TCP
socket per connection — `CMD_OPEN` carries an address and a port, nothing
else — so there is no channel to send an echo request through. UDP is only
available in the app's raw-IP mode, which is a different protocol this client
deliberately never requests.

The practical consequence is that `ping` is not a test of this connection.
`ping 8.8.8.8` prints one line and then silence even when everything is
working, which is why "DNS resolves but ping fails" reads like "no internet"
and is not. Test with TCP instead:

```bash
pdanet-ping example.com          # ping's job, asked in TCP
pdanet-ping -c 5 1.1.1.1 80      # an explicit address and port
curl -sS -o /dev/null -w '%{http_code}\n' https://example.com
getent hosts example.com
```

`pdanet-ping` exists for one reason: "is the far end there, and how far away is
it" is a fair question, and it can be answered over TCP. It reports the
handshake time in `ping`'s shape, and — the important part — reports a refused
connection as a *reply*, because a refusal proves the host answered while a
timeout does not.

A name answered with an address in `198.18.0.0/16` is not a broken answer: that
is `mapdns` turning the name into a placeholder the card translates back into
the real destination, and a TCP connection to it works normally. A fake-IP
proxy (xray, sing-box, clash, mihomo) uses the same range, which is why the
address alone does not tell the two apart — `pdanet-diagnose` distinguishes
them by asking whether the card is actually the route.

`pdanet-diagnose` is the tool for exactly this question. It only reads and
connects outwards — no device, no route, no setting — and says which layer is
really at fault.

### Where the card appears

The card is a normal NetworkManager device, so it shows in `nmcli`, in the
applet, and in `ip addr`. GNOME Settings → **Network** lists only wired,
wireless, mobile broadband, and Bluetooth devices; it filters out TUN devices
by design (`gnome-control-center` ignores `NM_DEVICE_TYPE_TUN`), so `pdtun0`
will not appear in that panel even though the connection is fully managed by
NetworkManager.

### Activation rules

The tunnel starts **only** when the phone is genuinely sharing its connection:

* **USB tethering** is switched on in Android *and* the USB cable is plugged in
  (checked by reading the phone's USB configuration and the `rndis0` state), or
* the computer has **joined the PdaNet+ hotspot**.

A phone that is merely charging, or connected with only file transfer enabled,
is refused with an explanation instead of a broken tunnel. An optional watcher
connects automatically when either condition appears and stays disconnected
after you press Disconnect, until the trigger changes.

---

## Requirements

| | |
|---|---|
| OS | Linux with TUN support (`/dev/net/tun`); the packaged build is `amd64` |
| Ubuntu | 22.04 or later; other distributions with the libraries below |
| Desktop | GTK 4.6 or newer and libadwaita 1.1 or newer |
| Python | 3.10 or newer, with PyGObject |
| Network | NetworkManager (`nmcli`) — standard on most desktops |
| Phone | PdaNet+ installed, USB debugging enabled |
| Root | **not needed** |

One package serves every Ubuntu release from 22.04 up. Its dependencies are
named with no floor beyond what 22.04 has, so on each release `apt` installs
that release's own libraries — GTK 4.6.9 on 22.04, 4.14.5 on 24.04, 4.22.4 on
26.04 — and the program uses whichever it finds. The few widgets that 22.04
does not have yet are picked at run time; see
[Ubuntu 22.04 and the widgets it lacks](#ubuntu-2204-and-the-widgets-it-lacks).

The phone must run the **companion PdaNet+ app for Android**, which is
distributed from [pdanet.co](https://pdanet.co/) and is a separate product:
none of it is included in this package. This repository is the desktop half
only — it is the part that speaks the phone's protocol and raises the network
card.

On Debian/Ubuntu:

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 adb network-manager
```

`hev-socks5-tunnel` is bundled in `data/bin/`, so nothing has to be built. It
is an x86-64 binary and needs glibc 2.34, which every Ubuntu release from 22.04
has; that is what makes the package `amd64`. On other architectures, build
`hev` from source with the one change described under
[The bundled tunnel binary](#the-bundled-tunnel-binary) and point the program
at it.

---

## Install

Two ways in: a Debian package for the whole system, or a user-only copy under
`~/.local` that needs no root at all.

### Debian package (`.deb`)

```bash
python3 tools/make_deb.py
sudo apt install ./dist/pdanet-linux_1.0.8_amd64.deb
```

`apt` resolves and installs the dependencies (`python3-gi`,
`gir1.2-gtk-4.0`, `gir1.2-adw-1`, `gir1.2-ayatanaappindicator3-0.1` for the
tray icon, and `libc6` for the bundled tunnel binary); `adb` and NetworkManager
are recommended. The tray bridge is a dependency on purpose: as a
recommendation, `apt autoremove` removed it together with the other
recommendations after every uninstall, and the next install then had no tray
icon, so closing the window ended the program instead of hiding it. The
package puts the program in
`/usr/lib/pdanet-linux`, `pdanet` on `PATH`, the icon into
`/usr/share/icons/hicolor` at every standard size, and a manual page into
`/usr/share/man/man1`.

Install it through `apt`, as above. `dpkg -i` alone fetches no dependency,
and since the tray bridge became one it refuses to configure the package
until that bridge is present:

```bash
sudo dpkg -i dist/pdanet-linux_1.0.8_amd64.deb   # leaves it unconfigured
sudo apt install -f                               # fetches what is missing
```

To remove it:

```bash
sudo apt remove pdanet-linux
```

The build script needs nothing beyond `dpkg-deb` and Python 3, and it checks
its own output: the control fields, the expected paths, the file modes, that
the extracted program answers `--version`, and that the bundled tunnel binary
and icons resolve inside the package. It refuses to build when the version in
`packaging/changelog` disagrees with `pdanet_linux/__init__.py`.

Two details of the package are deliberate. It is `amd64` because the bundled
`hev-socks5-tunnel` is an x86-64 ELF and needs glibc 2.34. And the program
lives in `/usr/lib/pdanet-linux` rather than in Python's site-packages: it is
an application, not an importable library, and its data files are found by
walking up from the package directory — a layout a site-packages install would
break.

### User-only install (no root)

```bash
./install.sh
```

This copies the program to `~/.local/share/pdanet-linux` and creates
`~/.local/bin/pdanet` and `~/.local/bin/pdanet-diagnose`, with a desktop entry
and the full icon set. No root is required.

Then:

1. Plug the phone in and accept the USB debugging prompt.
2. Open **PdaNet+** on the phone and turn on **USB Tethering** (or join its
   hotspot over WiFi).
3. Start **PdaNet** from your application menu and press **Connect**.

No password is asked at any point.

To remove it:

```bash
./uninstall.sh
```

### Ubuntu 22.04 and the widgets it lacks

Ubuntu 22.04 ships GTK 4.6 and libadwaita 1.1; 24.04 and 26.04 ship newer
ones. The program used four things that the older pair does not have, and the
first of them stopped its window from being built at all on 22.04 — measured
by booting the program in a box that held nothing but the 22.04 libraries:

| Not on 22.04 | Used for | There instead |
|---|---|---|
| `Adw.ToolbarView` | header above the content | a vertical `Gtk.Box` |
| `Adw.MessageDialog` | the error dialog | `Gtk.MessageDialog` |
| `Gtk.UriLauncher` | opening a link | `Gio.AppInfo.launch_default_for_uri` |
| `Adw.HeaderBar.set_show_title` | a header with no title | `set_title_widget(None)` |

Each has a small function in `pdanet_linux/ui/compat.py`, and the choice is
made once, when that module is loaded. Where the newer widget exists the
function returns it, so 24.04 and 26.04 build exactly what they always did.
Nothing else the program calls is missing on 22.04; every other call was made
on a real object in those libraries before the module was written — which is
also how not to test this: `hasattr` on a method answers wrongly in PyGObject
(it said `Gtk.Label.set_wrap` did not exist), so a method is only known to be
there when it has been called.

Two of the fallbacks hide a difference that a plain swap would have missed:

* GTK's message dialog does **not** hide itself when a response is chosen; the
  libadwaita one does. Measured on 22.04: after `response(-5)` GTK's dialog
  was still visible. The button closes the dialog itself.
* `Gtk.show_uri` is deliberately not used. Measured on 24.04 with a window
  that was not yet on screen, it crashed the process with a segmentation
  fault inside GTK, and Ubuntu put up its own crash dialog.

The dependencies are named with no floor beyond what 22.04 has (`gir1.2-gtk-4.0
(>= 4.6)`, `gir1.2-adw-1 (>= 1.1)`, `libc6 (>= 2.34)`), so one package serves
every release. That was asked of `apt` itself on each release's package lists:
it installs the same package on 22.04, 24.04 and 26.04 and picks that
release's own GTK 4.6.9, 4.14.5 and 4.22.4. The program was then booted in a
box holding only one release's libraries, for each of the three.

### The bundled tunnel binary

`hev-socks5-tunnel` in `data/bin/` is not a plain build of upstream. Upstream's
library half already takes a tunnel descriptor from its caller, but its
`main()` never passed one, so the executable always opened `/dev/net/tun`
itself and configured the device — which needs privilege. PdaNet has
NetworkManager create the card and hands the descriptor down in `HEV_TUN_FD`,
so the no-password path rests on `main()` reading that variable. That is the
one change: `tools/hev-tun-fd-from-env.patch`, on the upstream `2.20.0` tag.

The source tree the 1.0.7 binary was made from was lost, and the binary could
not be rebuilt from it. So the binary is now built by
`tools/build_tunnel.sh`, from the tag plus that patch and nothing else:

```bash
tools/build_tunnel.sh jammy
```

It takes the tag from upstream with its four pinned submodules, applies the
patch, and builds inside a sealed box with **one release's own toolchain** —
by default Ubuntu 22.04's, laid out from the archive into a work folder, with
no root. The toolchain is the part that decides where the binary runs: built
with GCC 15 on a newer system the same source asks for glibc 2.38, which 22.04
does not have; built with 22.04's own GCC 11.4 it asks for glibc 2.34 at most,
which every release from 22.04 up has. Every tool of the release is started
through the release's own program loader inside the box, because a tool of one
release running on the loader and libc of another segfaults. Two builds of the
same tag were byte-identical.

18.04 and 20.04 are out: GTK 4 does not exist in their archives at all, so
there is nothing the package could depend on there.

---

## Usage

The window shows the state of the link and the network card it created:

| Field | Meaning |
|---|---|
| **Status** | `Disconnected`, `Checking`, `Connecting`, `Connected`, … |
| **Network card** | the interface and address, e.g. `pdtun0  192.0.2.1` |
| **Phone** | the device model reported by adb |
| **Link** | which phone port answered (`socket`, `usb`, or `wifi`) |
| **Traffic** | bytes and connection count since connecting |

Closing the window hides it to the tray when a tray host is present, and the
tunnel keeps running. Right-click the tray icon and choose **Open PdaNet** to
bring the window back, or **Exit** to stop the program. On a desktop with no
tray the close button ends the program instead, so it can never be left
running with no window and no icon.

**Exit** is also the last item of the window's own menu (☰), and `Ctrl+Q`
does the same. All three end the program, which closes the tunnel and takes
the card's routes away.

If the tray goes away while the window is hidden, the window comes back by
itself: with neither a window nor an icon there would be no way back in.

The window's menu has one other item, **About PdaNet for Linux**. It shows
the version and where to find the author — Telegram, YouTube, GitHub, and the
website — and nothing else; it has no Details or Credits page, because it is
a window of the program's own rather than the ready-made About window, which
always carries eight pages.

### How the tray icon is shown

The icon is made with AyatanaAppIndicator3, the one tray library that GNOME's
tray host lists. That library is bound to GTK3 and the program is GTK4, and
the two cannot be loaded into one process, so the icon lives in a helper
process (`tray_helper.py`) that the program starts. The two talk over the
session bus: the program tells the helper the link state, and the helper tells
the program whether an icon is on a tray. The close button hides the window
only on that report.

This matters because the library 1.0.4 used, AyatanaAppIndicatorGlib, never
got an icon onto the tray at all: it reported itself connected and the tray
host never heard of it, so closing the window ended the program.

The icon itself is the program's own: a phone with the signal leaving it,
drawn by `tools/make_tray_icon.py`. It is a *symbolic* icon, so it follows the
theme: light on a dark panel, dark on a light one. It is installed into
`scalable/status` of the hicolor theme as one SVG, with a PNG at each common
size rendered from the same drawing, and the tray is handed its **name**
(`pdanet-tray-symbolic`). Every part of that was measured on a GNOME desktop:

* handed a *path* to a file, which is what 1.0.5 did, the tray host found
  nothing and drew the system's generic globe;
* an icon theme of our own does not work either. The session's theme inherits
  from hicolor, and a folder handed to the tray as a theme path is not
  searched unless it is all a loader has. The same file placed in hicolor was
  found through the session's theme at every size;
* named without the `-symbolic` suffix, which is what 1.0.6 and 1.0.7 did, the
  icon was found and listed but drawn in the one colour baked into its file.
  Read from the tray host's own source (`appIndicator.js` in the
  `ubuntu-appindicators` extension): it asks the theme for a symbolic lookup
  only under a name ending in `-symbolic`, and only such an icon takes its
  colour from the panel. A near-black PNG on a dark bar was invisible.

### One tunnel, and none left behind

The program never keeps a second tunnel, and never leaves one running. Three
measures see to that, each covering what the others cannot:

1. **The tunnel dies with the program.** It is started through
   `core/tunnel_launch.py`, which asks the kernel to signal it when the
   process that started it exits. That ends it even under a `kill -9`, a
   crash, or the session ending. It does nothing on the `pkexec`/`sudo` path,
   where the tunnel runs as another user.

   On Linux that "parent" is the **thread** that created the process, not the
   process as a whole. The connection is made on a worker thread that ends as
   soon as it is done, so a tunnel created on that thread died the moment the
   connection was made -- which is what 1.0.6 did: connected, then cut three
   seconds later when the monitor found the tunnel gone, every time. So
   `_TunnelProcess.start()` creates the tunnel on a thread of its own that
   then waits on the tunnel for as long as it lives.
2. **At every start, leftovers are closed.** In the background, the program
   looks for a tunnel an earlier run left behind and closes it. This covers
   tunnels left by a version before this change, and the `pkexec`/`sudo` path.
3. **No second tunnel is started.** Before a tunnel is started, any of the
   program's tunnels still running is closed first.

A tunnel counts as left behind only when its parent is gone. One whose parent
is alive is in use, whichever process does the looking — the finder checks
that first, and names it as a second lock.

Why this matters: a leftover tunnel keeps a handle on the network card and,
once the relay it served has gone, spends a whole CPU core on its dead
connections. It carries no traffic, so nothing was lost — it was only in the
way, and hot. `tools/test_tunnel_lifetime.py` holds all of that to its
word, and must be run in a namespace (`unshare -Urn`): it kills programs and
leaves tunnels on purpose.

### Command line

```bash
pdanet              # open the window
pdanet --version
pdanet --help

pdanet-diagnose     # say which layer is broken, changing nothing
pdanet-diagnose --json

pdanet-ping example.com          # reachability and latency, over TCP
pdanet-ping -c 5 --http example.com
```

Both are installed by the package under those names and by `install.sh` into
`~/.local/bin`.

---

## The icon

The application icon is drawn in SVG by `tools/make_icon.py`: a phone joined by
a cable to a globe — the shortest honest drawing of what the program does.
Re-render it at every size with:

```bash
python3 tools/make_icon.py
```

That writes `data/icons/app.svg`, `data/icons/app.png` (256×256, for the
window and tray), and the full hicolor hierarchy from 16px to 512px, which is
what the package and `install.sh` install.

There are two drawings, not one scaled down. From 48px up, the detailed
drawing is used, with the globe's meridians and the phone's speaker slit. Below
that, a simplified drawing keeps only what survives at 16 and 32 pixels: the
tile, a solid phone, a solid globe, and a thick cable. Scaling one drawing to
every size is how icons end up unrecognisable in the panel.

`tools/make_icon.py` rasterises through librsvg's `GdkPixbuf` helper rather
than its cairo API, because pycairo's `Context` foreign type is not registered
for GObject-Introspection on a stock Ubuntu install and rendering through it
raises `KeyError`. `GdkPixbuf` is already pulled in by GTK, so that path always
works.

---

## How the protocol was recovered

No source code ships with PdaNet. The wire format here is a transcription of
the Android app's own implementation, recovered by decompiling
`PdaNet.apk`. Two details are unusual enough to be worth stating:

* **The two directions use different layouts and different byte orders.**
  Requests are big-endian with the connection id at offset 4; events are
  little-endian with it at offset 8.
* **`CMD_OPEN`'s port is byte-swapped before sending**, because the phone
  swaps it again on receipt.

There is one more trap, found on real hardware: the phone's flow-control
acknowledgements (command 21) put a byte count in the frame's *length* slot
but send no payload. A decoder that trusts the length field consumes the next
header as payload and loses synchronisation. Only commands 22, 24, 25 and 31
carry payload bytes; `PAYLOAD_COMMANDS` in
[`pdanet_proto.py`](../pdanet_linux/core/pdanet_proto.py) encodes that rule.

The full derivation lives in the docstrings of
[`pdanet_proto.py`](../pdanet_linux/core/pdanet_proto.py) and
[`pdanet_link.py`](../pdanet_linux/core/pdanet_link.py).

---

## Project layout

```
pdanet_linux/
  app.py             application entry point
  core/
    adb.py           adb binary discovery, device list, port forwarding
    gate.py          decides whether the phone is really sharing
    pdanet_proto.py  the 32-byte frame codec
    pdanet_link.py   multiplexer: streams over one link
    socks.py         local SOCKS5 front end (and a client for probes)
    tunnel.py        adb forward + link + relay, as one unit
    nm.py            the NetworkManager connection behind the card
    tun.py           the card: NetworkManager + hev, no privilege needed
    manager.py       state machine tying it all together
  ui/
    window.py        the GTK4 window
    about.py         the About window, with the author's cards
    tray.py          the program's side of the tray: starts the helper
    tray_helper.py   the tray icon, in a process of its own (GTK3)
    tray_protocol.py what the two share; loads no toolkit
    tunnel_launch.py starts the tunnel so that it dies with the program
    orphans.py        finds and closes tunnels left by an earlier run
    style.css
tools/
  mock_phone.py      a fake phone, for testing without hardware
  make_icon.py       draws and renders the application icon
  make_link_icons.py draws the avatars beside the author's links
  make_tray_icon.py draws the tray icon into the hicolor layout
  make_deb.py        builds the installable .deb
  test_socks.py      codec and relay tests
  test_e2e.py        end-to-end against the mock phone
  test_manager.py    gate, manager, auto-connect
  test_nm.py         NetworkManager path, with a fake nmcli
  test_fallback_routes.py  the pkexec path's route commands, recorded
  test_resolve.py    resolving names through the phone, not a fake-IP proxy
  test_datapath.py   packets reach the mock phone through the card
  test_dns_datapath.py  mapdns + reverse lookup, end to end
  test_full_chain.py TUN path, needs unshare
  test_tun_fd_chain.py  the descriptor hand-off NetworkManager's path uses
  test_tun_attach.py who may open a TUN device, and when it is EBUSY
  test_tun_persist.py  the persistent-device sequence NetworkManager uses
  test_tun_owner.py  the ownership rule the rootless design rests on
  test_tun_multiqueue.py  what a second queue would allow (and cost)
  test_tun_queue_steal.py proves an unread queue swallows traffic
  test_route_quarters.py  the /2 quarters beat def1 and a VPN's policy rules
  test_health_evidence.py  the link is healthy while the phone is answering, probe or no probe
  test_fake_ip_reply.py  a fake-IP name is answered and counted, not crashed on
  test_tunnel_lifetime.py one tunnel, none left behind; needs unshare
  test_ui_signals.py checks every GTK handler accepts the widget
  test_author_links.py  the author's cards in the About window, and that pdanet.co stays out
  test_tray_exit.py the tray, the close button, Exit, the About window and the package
  tray_case.py       one live case of the tray test, started by test_tray_exit.py
  private-bus.conf   a session bus that can start no service, for the tray test
  diagnose.py        says which layer is broken, changing nothing
  tcping.py          TCP reachability and latency, ping's job over this link
  verify_real_phone.py  handshake, resolve, and fetch over a real handset
  render_window.py   renders the UI to PNG for review
  build_tunnel.sh    builds the bundled tunnel from the upstream tag, with one release's toolchain
  hev-tun-fd-from-env.patch  the one change that build carries over upstream
data/bin/            bundled hev-socks5-tunnel
packaging/           control file, changelog, maintainer scripts
dist/                the built .deb
```

---

## Testing

Almost all of the program can be exercised without a phone and without
touching the system's network configuration:

```bash
python3 tools/test_socks.py      # 29 checks
python3 tools/test_e2e.py        # 12 checks
python3 tools/test_manager.py    # 39 checks
python3 tools/test_nm.py         # 50 checks
python3 tools/test_resolve.py    # 19 checks
python3 tools/test_fallback_routes.py  # 11 checks
python3 tools/test_ui_signals.py # 13 checks
python3 tools/test_tray_exit.py  # 79 checks, plus 3 live cases; 85 with the built .deb
xvfb-run -a python3 tools/test_author_links.py  # 52 checks
```

Tests that need a TUN device run in a private network namespace, so they
create nothing on the host and cannot disturb its networking:

A fresh namespace starts with its **loopback down**, and most of these tests
talk to each other over `127.0.0.1`. Bring it up inside the namespace first,
or `test_resolve.py`, `test_manager.py`, `test_socks.py` and `test_tcping.py`
fail with "Network is unreachable" while nothing is wrong with the program:

```bash
unshare -Urn sh -c 'ip link set lo up && python3 -I tools/test_manager.py'
```

```bash
unshare -Urn python3 tools/test_full_chain.py     # needs no root
unshare -Urn python3 tools/test_datapath.py
unshare -Urn python3 tools/test_dns_datapath.py
unshare -Urn python3 tools/test_tun_fd_chain.py
unshare -Urn python3 tools/test_tun_attach.py
unshare -Urn python3 tools/test_tun_persist.py
unshare -Urn python3 tools/test_tun_owner.py
unshare -Urn python3 tools/test_tun_multiqueue.py
unshare -Urn python3 tools/test_tun_queue_steal.py
unshare -Urn python3 tools/test_route_quarters.py
unshare -Urn python3 tools/test_tunnel_lifetime.py   # 29 checks
```

`test_tunnel_lifetime.py` kills programs and leaves tunnels behind on purpose,
which is why it belongs here and must never run on the desktop itself: in a
namespace it can only ever see tunnels it made. Its five parts are the three
measures above, the rule that a live tunnel is never matched, and the one
that found the 1.0.6 bug: the tunnel is started through the program's own
class from a worker thread that lives for a second and then ends, as the real
connect worker does. That part fails on the 1.0.6 code and passes on 1.0.7.
A worker that ends *at once* does not trip it, because the parent-death
signal is not armed yet -- which is why the first version of that part passed
on the broken code, and why the worker's lifetime is what it is.

### The connection report

The program can write one line per decision on the connect path -- the card,
the tunnel's pid and state, each pass of the monitor, and the reason a
connection was ended -- to `~/.cache/pdanet-linux/connect.log`. It is **off**:
nothing is written and no file is created unless it is asked for:

```bash
PDANET_REPORT=1 pdanet
```

The file is replaced at the start of every run. It is how the 1.0.6 failure
was read: the tunnel was alive when routing was applied and dead at the
monitor's first pass, four times in a row, and nothing else recorded that.
The tray test fails if the program writes a report it was not asked for.

`test_tcping.py` needs a namespace too, but for the opposite reason: it
checks that an address nothing answers is reported as a loss, and on a
desktop where PdaNet is connected the phone answers every address. It also
listens on the loopback for three of its checks, and a fresh namespace starts
with the loopback down, so that is brought up first:

```bash
unshare -Urn sh -c 'ip link set lo up && python3 -I tools/test_tcping.py'   # 14 checks
```

Run on the desktop while connected, the last three checks fail for exactly
that reason; the tool is right and the desktop is not the place to test it.

`test_health_evidence.py` holds the health check to what the desktop's own
report showed. A stand-in phone opens every destination except the probe's
one address, which it either refuses outright or never answers, while real
requests keep flowing through the link. The health check must then say the
link is healthy, and must not send a probe at all, because the phone's own
frames are the evidence; after a quiet spell with the phone silent it must
send the probe and report what the probe found. On the old code it fails with
three unhealthy passes in a row — the three that cut a working connection
five times — and on the new one nothing is unhealthy. It needs a namespace,
with the loopback up:

```bash
unshare -Urn sh -c 'ip link set lo up && python3 -B tools/test_health_evidence.py refused'
unshare -Urn sh -c 'ip link set lo up && python3 -B tools/test_health_evidence.py silent'
```

`test_fake_ip_reply.py` holds what happens to a name the desktop resolves only
to a fake-IP placeholder. That is the case on a desktop that runs xray,
sing-box, clash or mihomo, and it was in the user's terminal three times a
minute: the error raised for such a name was not caught where the others of
its kind were, so it escaped the thread. The client got no reply and waited,
the failure was not counted, and Python printed the traceback. The test feeds
the relay exactly such a name and checks that a reply arrives, that it says
the host is unreachable (a "general failure" makes a browser retry at once),
that the failure is counted, and that nothing reaches the thread's error hook.
It fails on the old code in all four and passes on the new:

```bash
unshare -Urn python3 -B tools/test_fake_ip_reply.py
```

`test_route_quarters.py` is the one that guards the routing design itself. It
installs an OpenVPN-style `redirect-gateway def1` pair at metric 0 — the case
that defeated the earlier `/1` design, and the shape of the machine this was
fixed on — then adds WireGuard's two policy rules, and asserts the card's `/2`
quarters still win every lookup. It also asserts the two designs that lose: a
`/1` pair beside def1, and a plain default route into the card. That is the
measurement the program is built on, so it is a regression test rather than a
one-off probe.

`test_tun_fd_chain.py` is the one that mirrors the desktop exactly: it creates
the card the way NetworkManager does, attaches to it, and hands the descriptor
to `hev-socks5-tunnel` through `HEV_TUN_FD` with no privileges at all, then
fetches a page through the result. Without that, `hev` has only ever been
tested creating the device itself, which is the fallback path.

`test_tun_queue_steal.py` is a measurement, not a regression test: it builds a
card with an extra queue that is never read and reports, per flow, how many
packets reach the queue that is read. Because the kernel steers by flow hash,
a single socket lands entirely on one queue and the result flips between runs;
with eight flows the loss is visible and repeatable — 2 to 6 of 8 flows
disappear against 8 of 8 with one queue. That is why the connection asks for
`tun.multi-queue no`.

`test_ui_signals.py` parses the window's source and checks every handler wired
to a widget signal accepts the widget GTK appends. That mistake is invisible in
the window — the traceback goes to the terminal and the button simply does
nothing — and it had already happened once, for the connection-editor button.


`test_tray_exit.py` holds the tray and the About window to what was asked
for: the tray menu is exactly two items (open the program, exit), the
window's menu is About and Exit and no longer has Refresh devices, the close
button hides the window only on the helper's report that an icon is on a
tray, the author's four cards are in the About window and nowhere else, and
`gir1.2-ayatanaappindicator3-0.1` is a dependency of the package while the
library that never reached the tray is named nowhere in it. It also checks
the two things that broke the tray while it was being rebuilt: that the
program's GTK4 side never loads GTK3 or imports the helper, and that the
helper is started in a way that lets it find its own package. The checks on
the package are made against the built `.deb` too, so they fail until
`make_deb.py` has been run for the current version; that is intended.

Its live part starts the real application three times, each on its own
session bus built from `tools/private-bus.conf`, which knows no activatable
service: nothing on the desktop can be started by the test. The cases are a
desktop that has a tray, a desktop that has none, and Exit chosen from the
tray while the window is hidden. The helper takes a bus name derived from
the application id, which is why these cases must only ever run inside
`dbus-run-session`: on the real session that name belongs to the running
program. Without the tray bridge the live part is skipped and reported.

`test_author_links.py` holds the author's cards to what was asked for: the
four in order, each with its own avatar, each opening its own URL when
activated, in the About window and not on the main window. It also enforces
the split between the program and the release description — no file under
`pdanet_linux/` may name `pdanet.co`, while the AppStream metadata, the
package description, and the README must, because that is where the
companion app requirement belongs. The live half builds the real About
window and needs a display; run it under `xvfb-run`.

```bash
python3 tools/make_deb.py
unshare -Ur sh -c '
  ROOT=$(mktemp -d); trap "rm -rf $ROOT" EXIT
  mkdir -p $ROOT/var/lib/dpkg/info; cp /var/lib/dpkg/status $ROOT/var/lib/dpkg/status
  dpkg --root=$ROOT --force-not-root --force-script-chrootless --unpack dist/pdanet-linux_1.0.8_amd64.deb
  dpkg --root=$ROOT --force-not-root --force-script-chrootless --configure pdanet-linux
  $ROOT/usr/bin/pdanet --version
'
```

That installs the package into a scratch root inside a user namespace, runs
the installed program, and deletes the root — nothing on the host is touched,
which is why it needs no password either.

`diagnose.py` is for the user, not the developer: it is the answer to "the
browser works but the terminal has no internet". It performs only reads and
outbound connections — no device, no route, no setting — and reports which of
the several indistinguishable causes is real: the card missing, another route
winning, DNS returning a fake-IP placeholder, or TCP not leaving at all. It
also explains why `ping` never works, which is the single most common false
alarm.

```bash
python3 tools/diagnose.py          # plain language
python3 tools/diagnose.py --json   # for a bug report
```

Against a real handset, with nothing but one `adb forward`:

```bash
python3 tools/verify_real_phone.py [serial]
```

`test_nm.py` replaces `nmcli` with a fake and asserts the properties that
matter most: the connection is created with no default route and no DNS, and
routing is applied through `device reapply` rather than by re-activating.

`tools/mock_phone.py` implements the phone's side of the protocol, including
the command-21 acknowledgement that real hardware sends, so the codec is held
to the same standard as on a device.

`verify_real_phone.py` is the only test that touches the hardware, and it
touches it as little as possible: it adds one `adb forward`, performs the
handshake, resolves a name through the phone, fetches a page over the phone
link, and removes the forward on exit. It creates no TUN device and installs no
route, so it cannot disturb the machine's own networking.

---

## Limitations

* **IPv4 only.** The protocol's open command carries a four-byte address.
* **UDP is not tunnelled.** DNS is carried over the tunnel by mapping it onto
  SOCKS5 (`mapdns` in hev), matching what the Windows client does by default.
* **The phone's resolver is not used**, because it needs the app's raw-IP mode,
  which is a different protocol.
* **GNOME Settings → Network will not list the card.** That panel only shows
  wired, wireless, broadband, and Bluetooth devices; it filters TUN devices out
  by design. The connection is still fully managed by NetworkManager and is
  visible in `nmcli`, in the applet, and in `ip addr`.

---

## Licence and provenance

The program is MIT licensed; see [`LICENSE`](../LICENSE). The bundled
`hev-socks5-tunnel` is MIT licensed too (`Copyright (c) 2022 hev`).

This is an independent interoperability effort. It contains no code from
PdaNet; the protocol description is derived from observing and decompiling the
Android app, and the desktop implementation is original. PdaNet and PdaNet+
are the work of their authors.

Written by **tscsam**:

* [digitkey.online](https://digitkey.online)
* [t.me/tscsam](https://t.me/tscsam)
* [youtube.com/@tscsam](https://youtube.com/@tscsam)
