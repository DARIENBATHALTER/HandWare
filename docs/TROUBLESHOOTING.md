# Troubleshooting

The logs are in `~/.handware/logs`. `qdserver.log` says what your Mac is doing, `gsserver.log` what your IIGS is doing, and `install.log` what the installer did.

## Getting a Mac online

**The DaynaPORT installer finds no adapter.** Is there a file named `NE4.hda` on the SD card? Power the BlueSCSI from a USB wall plug: the Mac's SCSI port alone is often not enough for Wi-Fi. Then read `log.txt` on the card, which says whether it joined your network.

**It won't join the Wi-Fi.** It only sees 2.4 GHz. Check the name and password in `bluescsi.ini`.

**The Mac doesn't answer.** MacTCP takes new settings only after a restart. Check that no other device has the same address.

**HandWare shows its splash screen and an X.** It can't find the server. Hold Option while opening HandWare and check the address. On the server, `./install --update` starts it again. If the macOS firewall is on, allow Python to accept connections.

**It worked yesterday.** The server's address probably changed. Give it a fixed one in your router (look for "DHCP reservation").

## Getting an IIGS online

**The card's menu doesn't appear.** In the Control Panel, under Slots, the card's slot must be set to Your Card, and Startup to that slot. Switch the IIGS off and on afterwards.

**The card doesn't find HandWare when it scans.** Is the server running? `./install --update` starts it again. Some routers keep Wi-Fi and wired devices apart, and then the scan sees nothing: press D and type `http://` and this computer's address, then `:6513`.

**It starts, then says "Looking for the server".** The address on the disk is an old one. Run `./install`, choose "Make a new disk", and start the IIGS from it again. If the macOS firewall is on, allow Python to accept connections.

**It starts into the Finder.** That is the plain System Disk. Choose HandWare IIGS in the card's list.

## Using it

**Asking for something fails.** Is there credit on your OpenRouter account? The key is in `~/.handware/config.env`. After changing it, run `./install --update`.

**A song says "locked".** It is copy-protected, and HandWare doesn't get around that.

**Films download first instead of starting at once.** That is how it works without the HandWare firmware. See [firmware](../firmware/README.md).

**"The browser could not start."** Run `./install` again and say yes to the web.

**PlayStation says macOS keeps it off the network.** System Settings, Privacy & Security, Local Network: turn on HandWare PlayStation.

**My keyboard has no Esc key.** The `~` key is Esc in the live screens.

**HandWare won't start any more on the Mac.** Open HW Updater on the HandWare disk. It fetches a fresh copy from the server.
