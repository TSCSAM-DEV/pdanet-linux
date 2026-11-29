"""PdaNet for Linux - a Linux client for the PdaNet+ Android app.

This package provides a native GTK4/libadwaita desktop client that connects a
Linux machine to an Android phone running the PdaNet+ app, over USB via adb
port forwarding to the phone's local abstract socket, or over the phone's
WiFi hotspot.

Layout:
    pdanet_linux.core.adb         - adb binary management and device discovery
    pdanet_linux.core.pdanet_proto - the phone's binary wire format
    pdanet_linux.core.pdanet_link  - multiplexed connection to the phone
    pdanet_linux.core.socks        - the local SOCKS5 front end for the TUN
    pdanet_linux.core.tunnel       - adb forward + link + relay
    pdanet_linux.core.tun          - the virtual network card (TUN + hev)
    pdanet_linux.core.gate         - the activation gate
    pdanet_linux.core.manager      - connection state machine
    pdanet_linux.ui.window         - the main window
    pdanet_linux.ui.tray           - status icon
"""

__version__ = "1.0.10"
__app_id__ = "io.github.pdanet_linux"
__app_name__ = "PdaNet"
