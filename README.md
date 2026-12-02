# sonicPadRevival: a status panel for a home rack

I repurposed a discarded touchscreen device (a Creality Sonic Pad, originally a 3D-printer controller) as a dedicated status panel mounted on the rack that runs my home infrastructure: a virtualization server, a router with fiber and 4G failover, and the Home Assistant system that automates the house.

The goal is the one any operator display has: **see at a glance whether everything is normal, and get pointed to what is not.**

| Server page | Internet page |
|---|---|
| ![Server page](docs/img/page-1-server.png) | ![Internet page](docs/img/page-2-internet.png) |

<sub>Real panel output. On the internet page the addresses and provider details are masked, and the traffic and speedtest values are samples.</sub>

## The problem

The information already existed, spread across half a dozen web interfaces: the hypervisor, the router, the fiber modem, the 4G modem, Home Assistant. Checking the state of the house meant opening a laptop and clicking through all of them. Problems were usually noticed only once something had already stopped working.

## What I built

- **One fixed screen** that pulls data from every source through their APIs and shows it on two pages: *server* and *internet*.
- **Alarm by exception:** green means normal, amber means warning, red means fault. Extra information appears only when something leaves the normal state, for example a banner when the internet falls back to 4G.
- **Trends, not just numbers:** short history graphs for power, CPU and traffic, so a spike can be told apart from a sustained problem.
- **Availability per link:** uptime % of each internet connection, alongside latency, packet loss and signal quality.
- **Read-only, least-privilege access:** the panel only reads. It uses an auditor-role token and a dedicated API token, and nothing is exposed to the internet.
- **Built for a screen that stays on 24/7:** dims during the day, switches off at night, wakes on touch, and has protection against LCD burn-in.

## Problems solved along the way

The most useful part of the project was the troubleshooting that the panel made visible:

- **False "memory full" alarms on two virtual machines.**
  - One machine was missing a guest driver service, so the hypervisor could not see its real memory use.
  - The other was counting disk cache as used memory.
  - I traced both to the root cause and fixed them at the source, not just in the display.
- **A router that rebooted "at random".** I correlated the timestamps and found that the reboot always followed a speed test, which overloaded a shared power supply. A dedicated supply fixed it, and repeated tests every 30 minutes confirmed the fix.
- **Commissioning old hardware:**
  - put a clean, minimal Linux on a device meant for a different job;
  - cut boot time from about 70 s to 10 s;
  - made it discoverable on the network by name;
  - addressed everything by hostname, because the network has no fixed IP reservations yet.

## Technical summary

- **Device:** Allwinner ARM board (4 cores, 2 GB RAM, 1024×600 touchscreen) running Debian 12. It has no usable GPU driver, so the panel is a native Python/GTK app drawn by the CPU, with no browser. It uses about 5 % CPU.
- **Data sources:**
  - Proxmox VE REST API: servers, virtual machines, storage, backups;
  - Home Assistant REST API: power metering, router (OpenWrt), fiber and 4G modems, speed test.
- **Code:** [`rackpanel/`](rackpanel/) holds the panel, the systemd service, an install script, and tools to preview the panel on a PC with live data.

## How it was made

- **Operating system:** the Debian port for the Sonic Pad by [Jpe230](https://github.com/Jpe230/SonicPad-Debian), which I flashed following his guide.
- **AI assistance:** the rest was developed with AI assistance (Claude Code). I defined the goals and constraints, made the decisions, and did the testing and validation on the real hardware and services. The AI wrote most of the code.

*Not affiliated with Creality.*
