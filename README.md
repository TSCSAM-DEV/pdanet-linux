# PdaNet for Linux

**Share your Android phone's VPN connection with your Linux desktop, over the
USB cable.** Sharing plain internet is something phones already do on their
own; the point of this program is different. If a VPN is running on the phone,
that VPN connection is what reaches the computer — so the phone's VPN works on
the desktop too, with no VPN installed or configured on the computer.

PdaNet for Linux is a free, open-source desktop client for PdaNet+. The official
PdaNet has no Linux client at all; this program fills that gap. The connection
shows up as a real network card, so every program on the computer uses it with
no proxy setting and no configuration.

[فارسی](README.fa.md) · [How it works (technical)](docs/TECHNICAL.md)

![The main window, connected](docs/window-connected.png)

## What it does

- **A real network card.** The connection appears as `pdtun0`, like a USB
  modem. Browsers, terminals, package managers and VPN-unaware apps all go
  through it.
- **No root.** The card is created through NetworkManager as a connection
  owned by your user. There is no password prompt and nothing runs as root.
- **The whole desktop**, not one browser. The terminal has the internet too.
- **A tray icon.** Closing the window hides the program; the connection
  keeps running. Right-click the icon to open the window or exit.
- **Connects by itself** when the phone starts sharing, and shows clearly why
  it is not connected when it is not.
- **One window** with the state, the phone, the network card, and the traffic.

| The main window | The About window |
|---|---|
| ![Not connected](docs/window-idle.png) | ![About](docs/about.png) |

## Requirements

| | |
|---|---|
| Computer | Ubuntu 22.04 or later (64-bit). Other distributions with GTK 4.6+ work too. |
| Phone | Android with the **PdaNet+** app installed, USB debugging on |
| Cable | USB only. Wi-Fi hotspot is not supported. |

> **The phone app is separate.** PdaNet+ for Android is a separate product,
> made by its own authors and distributed from [pdanet.co](https://pdanet.co/).
> It is not part of this program, and this program cannot share a connection
> without it.

## Install

### Ubuntu and Debian, from the package

Download the `.deb` file from this repository's **Releases** page
(under **Code**, on the right), then:

```bash
sudo apt install ./pdanet-linux_1.0.8_amd64.deb
```

`apt` installs whatever this version of your system needs. The same package
works on Ubuntu 22.04, 24.04 and 26.04, and each one gets its own libraries.

Upgrading from an earlier version needs no removal: exit the running program
first (so the internet does not drop for a moment), then install over it.

To remove:

```bash
sudo apt remove pdanet-linux
```

### Without root

```bash
./install.sh
```

Everything lands under `~/.local`. Run `./uninstall.sh` to take it back off.

## Use it

1. On the phone, install PdaNet+ and turn on **USB debugging**.
2. Plug the phone in with USB.
3. In PdaNet+ on the phone, start **USB Tethering**.
4. Open **PdaNet** on the computer. It connects on its own.

To stop, press **Disconnect**, or **Exit** in the menu to close the program.

| The window says | It means |
|---|---|
| Ready | The phone is sharing and the program can connect |
| No tethering | The phone is plugged in but PdaNet+ is not sharing |
| Detected | A phone is plugged in but the program is not sure yet whether it is sharing |
| Connected | The internet is going through the phone |
| Connected, but not routing | The link is up but another route (for example a VPN) is winning; the window says which |

Two things are good to know:

- **The network card is not listed in GNOME Settings → Network.** That panel
  hides this kind of device by design. The card is real: it is in `ip addr`,
  in `nmcli`, and the gear button next to *Network card* opens the connection
  editor that lists it.
- **`ping` does not work over this connection.** The phone carries TCP only.
  A command called `pdanet-ping` is included that measures reachability the
  way this link works.

### Command line

```bash
pdanet                 # start the program
pdanet --version
pdanet-diagnose        # says which layer is not working; changes nothing
pdanet-ping example.com
```

## Questions

**Does it need USB debugging?**
Yes. That is how the computer talks to the phone app.

**Does it work over Wi-Fi?** No. USB cable only; the PdaNet+ Wi-Fi hotspot is
not supported.

**Is it safe to close the window?**
Yes. On a desktop with a tray, closing only hides it. Use **Exit** to stop.

**What if the internet stops?**
The program watches the link, reconnects by itself when the phone comes back,
and says what it found. `pdanet-diagnose` tells you which layer is failing.

**Is this the official PdaNet?**
No. It is an independent, open-source client written from scratch by studying
how the Android app talks to a computer. It contains no code from PdaNet.

## Author

Written by **tscsam**.

- [Website](https://digitkey.online)
- [Telegram](https://t.me/tscsam)
- [YouTube](https://youtube.com/@tscsam)
- [GitHub](https://github.com/TSCSAM-DEV)

## Licence

MIT. The bundled `hev-socks5-tunnel` is MIT as well.
PdaNet and PdaNet+ are the work of their own authors.
