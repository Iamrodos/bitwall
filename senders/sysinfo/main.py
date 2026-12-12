#!/usr/bin/env python3
"""The machine it runs on, drawn on a wall.

    ~/bitwall-src/senders/sysinfo/main.py localhost:0
    ~/bitwall-src/senders/sysinfo/main.py --font 12 localhost:1
    ~/bitwall-src/senders/sysinfo/main.py --services nginx,postgresql pi.local
    ~/bitwall-src/senders/sysinfo/main.py --graphs cpu,load,mem,net localhost:0

Describes the machine it runs on, which may be the receiver's own or a
sender host drawing on a wall elsewhere: what the machine is and where it
is on the network, a line for each interface; what its bitwall receiver
is doing, where it runs one; the senders it runs, a line each, where it
runs any; the services it runs; and graphs of the last several minutes.
The services are those installed on the machine beyond its own system
that are running or have failed, or those `--services` names
(`services()`). The senders are those whose records a controller keeps
on this machine (CONTROL.md) and whose process is still the one it
started. The graphs are up to four of CPU, GPU, load, temperature,
memory, network and swap, in the order `--graphs` gives; by default CPU,
the GPU or else load, the temperature or else the network, and memory.
The GPU graph is the share of each second the GPU spent drawing, from
the v3d driver's gpu_stats (a Pi 4 or 5), with the frames it drew. The
network graph is every interface with hardware behind it, in and out.

Everything is read with the standard library alone, since a Pi has a
plain python3 and nothing else. On Linux that is /proc, /sys and the
wall's run directory. On a Mac it is the kernel's own counters through
ctypes -- each CPU's ticks from Mach's host_processor_info, memory from
host_statistics64 and sysctl, used as Activity Monitor counts it (app,
wired and compressed) -- with no temperature, which macOS gives only to
root, so the network is graphed in its place. The reading happens on its own thread, once a second, and never in
render(): render is called at the frame rate and only lays out the last
snapshot, so a slow read can never hold up a frame. Nothing is read while
the wall says nobody is watching, and the gap shows in the graphs as an
empty stretch rather than being closed up.

The layout is decided by the area the wall reports, every frame. A wide
wall has the machine and the receiver side by side over a two by two
block of graphs; a narrow one stacks them; a small one keeps one-line
sparklines and as many facts as fit. Graphs are solid octants where the
screen draws them, braille dots where it draws those, eighth blocks where
it draws neither, and ASCII as the last resort.
"""
import argparse
import collections
import ctypes
import ctypes.util
import glob
import json
import math
import os
import platform
import signal
import socket
import subprocess
import sys
import threading
import time

BITWALL = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, BITWALL)

import bitwall                                         # noqa: E402
from bitwall import letters                            # noqa: E402

FONT = 20
HISTORY = 900             # seconds of samples kept, fifteen minutes
WINDOW = 300              # seconds a graph aims to cover
STATIC_EVERY = 30         # host facts that rarely change
PROCS_EVERY = 5           # the painter and the walls
SERVICES_EVERY = 30       # the services, where there is no receiver to show
#: bitwall's receivers, by the name of their program or script.
RECEIVERS = ("bitwall-paint", "bitwall-eink", "bitwall-term", "bitwall-web",
             "bitwall-mac", "bitwall-shell")

# Colours, as truecolor; the wall reduces them if its screen needs it.
BG = "0b0f14"
PANEL = "121821"
FG = "d0d6de"
DIM = "6c7a89"
KEY = "8394a8"
HEAD_BG = "1d3b5c"
HEAD_FG = "ffffff"
#: The clock's unlit dots, a dot-matrix display's, a shade up from the bar.
CLOCK_DIM = "33608f"
ACCENT = "5fafd7"
GOOD = "5fd787"
WARN = "ffaf00"
BAD = "ff5f5f"
SERIES = {"cpu": "5fafff", "gpu": "d787ff", "load": "d787ff", "temp": "ff8f3f",
          "mem": "4fd7af", "net": "ffd75f", "swap": "af87d7"}
#: The GPU queues that draw: binning a frame's triangles, then rendering it.
GPU_QUEUES = ("bin", "render")

BRAILLE_L = (0, 0x40, 0x44, 0x46, 0x47)      # left column, filled bottom up
BRAILLE_R = (0, 0x80, 0xA0, 0xB0, 0xB8)      # right column, filled bottom up
EIGHTHS = " ▁▂▃▄▅▆▇█"

#: The 2x4 patterns other characters draw, which the octants skip. Bit
#: 2r+c is row r from the top, column c, as the characters' names count.
NOT_OCTANTS = {0: " ", 1: "\U0001CEA8", 2: "\U0001CEAB", 3: "\U0001FB82", 5: "▘",
               10: "▝", 15: "▀", 20: "\U0001FBE6", 40: "\U0001FBE7",
               63: "\U0001FB85", 64: "\U0001CEA3", 80: "▖", 85: "▌", 90: "▞",
               95: "▛", 128: "\U0001CEA0", 160: "▗", 165: "▚", 170: "▐", 175: "▜",
               192: "▂", 240: "▄", 245: "▙", 250: "▟", 252: "▆", 255: "█"}


def octant(bits):
    """The one character that draws a cell's 2x4 pattern `bits`."""
    if bits in NOT_OCTANTS:
        return NOT_OCTANTS[bits]
    return chr(0x1CD00 + bits - sum(1 for b in NOT_OCTANTS if b < bits))


#: A pair of columns filled from the bottom, left `a` and right `b` of
#: four, as solid octant cells: OCTANT_UP[a * 5 + b].
OCTANT_UP = [octant(sum(1 << (2 * (3 - r)) for r in range(a))
                    | sum(2 << (2 * (3 - r)) for r in range(b)))
             for a in range(5) for b in range(5)]
ASCII = " .:-=+*#%@"


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} sysinfo {msg}", flush=True)


def read(path, default=""):
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return default


# --------------------------------------------------------------- a Mac

DARWIN = sys.platform == "darwin"


def _fields(ctype, *names):
    return [(n, ctype) for n in names]


class VMStats(ctypes.Structure):
    """vm_statistics64, as host_statistics64(HOST_VM_INFO64) fills it."""
    _fields_ = (_fields(ctypes.c_uint32, "free", "active", "inactive", "wire")
                + _fields(ctypes.c_uint64, "zero_fill", "reactivations",
                          "pageins", "pageouts", "faults", "cow_faults",
                          "lookups", "hits", "purges")
                + _fields(ctypes.c_uint32, "purgeable", "speculative")
                + _fields(ctypes.c_uint64, "decompressions", "compressions",
                          "swapins", "swapouts")
                + _fields(ctypes.c_uint32, "compressor", "throttled",
                          "external", "internal")
                + _fields(ctypes.c_uint64, "uncompressed_in_compressor"))


class SwapUsage(ctypes.Structure):
    """xsw_usage, as sysctl vm.swapusage fills it."""
    _fields_ = (_fields(ctypes.c_uint64, "total", "avail", "used")
                + _fields(ctypes.c_uint32, "pagesize")
                + _fields(ctypes.c_bool, "encrypted"))


class Mac:
    """The kernel's counters on macOS, through ctypes: what /proc says on
    Linux, in the same shapes, so the rest reads one or the other alike."""

    def __init__(self):
        c = self.c = ctypes
        self.lib = c.CDLL(ctypes.util.find_library("c"), use_errno=True)
        self.lib.mach_host_self.restype = c.c_uint32
        self.host = self.lib.mach_host_self()
        self.task = c.c_uint32.in_dll(self.lib, "mach_task_self_").value
        self.page = os.sysconf("SC_PAGE_SIZE")

    def sysctl(self, name, ctype):
        c = self.c
        out, size = ctype(), c.c_size_t(c.sizeof(ctype))
        if self.lib.sysctlbyname(name.encode(), c.byref(out), c.byref(size),
                                 None, 0) != 0:
            raise OSError(c.get_errno(), f"sysctl {name}")
        return out

    def sysctl_text(self, name):
        c = self.c
        size = c.c_size_t(0)
        self.lib.sysctlbyname(name.encode(), None, c.byref(size), None, 0)
        buf = c.create_string_buffer(size.value)
        if self.lib.sysctlbyname(name.encode(), buf, c.byref(size), None, 0):
            return ""
        return buf.value.decode("utf-8", "replace")

    def cpu_times(self):
        """{'cpu': (busy, total), 'cpu0': ...}: user, system and nice ticks
        as busy, those and idle as the total."""
        c = self.c
        count, info, n = c.c_uint32(), c.POINTER(c.c_int32)(), c.c_uint32()
        if self.lib.host_processor_info(self.host, 2, c.byref(count),
                                        c.byref(info), c.byref(n)) != 0:
            raise OSError("host_processor_info")
        try:
            out, all_busy, all_total = {}, 0, 0
            for i in range(count.value):
                user, system, idle, nice = (info[i * 4 + k] & 0xFFFFFFFF
                                            for k in range(4))
                busy = user + system + nice
                out[f"cpu{i}"] = (busy, busy + idle)
                all_busy, all_total = all_busy + busy, all_total + busy + idle
            return {"cpu": (all_busy, all_total), **out}
        finally:
            self.lib.vm_deallocate(self.task, c.cast(info, c.c_void_p),
                                   c.c_size_t(n.value * 4))

    def meminfo(self):
        """MemTotal, MemAvailable, SwapTotal and SwapFree in bytes, the
        used part as Activity Monitor has it: app, wired and compressed."""
        c = self.c
        vm = VMStats()
        n = c.c_uint32(c.sizeof(vm) // 4)
        if self.lib.host_statistics64(self.host, 4, c.byref(vm), c.byref(n)):
            raise OSError("host_statistics64")
        total = self.sysctl("hw.memsize", c.c_uint64).value
        used = (vm.internal - vm.purgeable + vm.wire + vm.compressor) * self.page
        swap = self.sysctl("vm.swapusage", SwapUsage)
        return {"MemTotal": total, "MemAvailable": max(0, total - used),
                "SwapTotal": swap.total, "SwapFree": swap.avail}

    def boot_time(self):
        return self.sysctl("kern.boottime", self.c.c_int64 * 2)[0]

    def model(self):
        return self.sysctl_text("hw.model")


MAC = Mac() if DARWIN else None


def loadavg():
    """The load averages over one, five and fifteen minutes, or None."""
    try:
        return list(os.getloadavg())
    except OSError:
        return None


def uptime():
    """Seconds since the machine started, or None."""
    if DARWIN:
        return time.time() - MAC.boot_time()
    up = read("/proc/uptime").split()
    return float(up[0]) if up else None


# ------------------------------------------------------------- reading

def fan():
    """The fan on the board's own header, as {rpm, power, level, levels},
    or None where there is none. The Pi 5's reports its speed from its
    tachometer, so a fan that is driven and not turning shows as one."""
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if read(d + "/name").strip() != "pwmfan":
            continue
        rpm, pwm = read(d + "/fan1_input").strip(), read(d + "/pwm1").strip()
        if not rpm.isdigit():
            return None
        out = {"rpm": int(rpm),
               "power": int(pwm) / 255 if pwm.isdigit() else None}
        for c in glob.glob("/sys/class/thermal/cooling_device*"):
            if read(c + "/type").strip() == "pwm-fan":
                cur, top = (read(c + f).strip()
                            for f in ("/cur_state", "/max_state"))
                if cur.isdigit() and top.isdigit():
                    out["level"], out["levels"] = int(cur), int(top)
        return out
    return None


def os_name():
    if DARWIN:
        return f"macOS {platform.mac_ver()[0]}"
    for line in read("/etc/os-release").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return sys.platform


#: The network interfaces containers and virtual machines are bridged
#: and linked through on their host, by how their names start: plumbing
#: on this machine, not a way to it.
VIRTUAL = ("docker", "br-", "veth", "virbr", "vmnet", "vmenet", "cni",
           "flannel", "lxc", "lxd", "vboxnet", "podman")


def plumbing(iface):
    """Whether an interface is loopback or a container's or a VM's link:
    VIRTUAL, or on a Mac a bridge numbered from 100, which macOS makes for
    Internet Sharing and its virtual machines' networks (its own bridge0
    is the Thunderbolt Bridge, a way to the machine)."""
    if iface.startswith(("lo",) + VIRTUAL):
        return True
    return DARWIN and iface.startswith("bridge") and \
        iface[6:].isdigit() and int(iface[6:]) >= 100


def default_source():
    """The address this machine's default route leaves from, or None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


def interface_addresses():
    """{interface: [address, ...]} for every address beyond the machine
    itself: no loopback, no link-local."""
    found = collections.defaultdict(list)
    try:
        if DARWIN:
            text = subprocess.run(["ifconfig"], capture_output=True,
                                  text=True, timeout=5).stdout
            iface = None
            for line in text.splitlines():
                if line and not line[0].isspace():
                    iface = line.split(":", 1)[0]
                    continue
                words = line.split()
                if iface and len(words) > 1 and words[0] in ("inet", "inet6"):
                    addr = words[1]
                    if "%" not in addr and not addr.startswith(
                            ("127.", "169.254.", "::1", "fe80")):
                        found[iface].append(addr)
        else:
            text = subprocess.run(["ip", "-o", "addr", "show", "scope", "global"],
                                  capture_output=True, text=True,
                                  timeout=5).stdout
            for line in text.splitlines():
                words = line.split()
                if len(words) > 3 and words[2] in ("inet", "inet6"):
                    addr = words[3].split("/")[0]
                    if not addr.startswith("169.254."):
                        found[words[1]].append(addr)
    except (OSError, subprocess.SubprocessError):
        pass
    return found


def addresses():
    """(interface, address), one for each interface: its IPv4 address,
    else its first IPv6 one. The interface the default route leaves by
    comes first; the links of containers and virtual machines on this
    host are left out."""
    out = []
    for iface, addrs in interface_addresses().items():
        if plumbing(iface):
            continue
        v4 = [a for a in addrs if ":" not in a]
        out.append((iface, (v4 or addrs)[0]))
    first = default_source()
    if not out:
        return [("", first)] if first else []
    return sorted(out, key=lambda a: (a[1] != first, ":" in a[1], a[0]))


class IfData(ctypes.Structure):
    """The start of a Mac's if_data, as getifaddrs gives it for a link:
    eight bytes of kind and sizes, then 32-bit counters."""
    _fields_ = ([("kinds", ctypes.c_uint8 * 8)]
                + _fields(ctypes.c_uint32, "mtu", "metric", "baudrate",
                          "ipackets", "ierrors", "opackets", "oerrors",
                          "collisions", "ibytes", "obytes"))


class IfAddrs(ctypes.Structure):
    pass


IfAddrs._fields_ = [("next", ctypes.POINTER(IfAddrs)),
                    ("name", ctypes.c_char_p), ("flags", ctypes.c_uint),
                    ("addr", ctypes.POINTER(ctypes.c_uint8 * 2)),
                    ("netmask", ctypes.c_void_p), ("dstaddr", ctypes.c_void_p),
                    ("data", ctypes.c_void_p)]


#: if_data's ifi_type for an Ethernet-like port, which on a Mac is every
#: port of its own: Ethernet, Wi-Fi and Thunderbolt.
IFT_ETHER = 6


def net_bytes():
    """{interface: (bytes in, bytes out)} since it came up, for each of the
    machine's own ports, so each byte is counted once: on Linux those a
    device stands behind (a real card, or a virtual machine's), on a Mac
    those Ethernet-like. Bridges, tunnels, loopback and containers' links
    carry what crosses a port as well, and are left out. A Mac's counters
    are 32 bits and wrap."""
    out = {}
    if DARWIN:
        lib = MAC.lib
        head = ctypes.POINTER(IfAddrs)()
        if lib.getifaddrs(ctypes.byref(head)) != 0:
            return out
        try:
            node = head
            while node:
                ifa = node.contents
                name = (ifa.name or b"").decode()
                # AF_LINK, 18: a link's own entry, which carries its counters.
                if ifa.addr and ifa.addr.contents[1] == 18 and ifa.data:
                    d = IfData.from_address(ifa.data)
                    if d.kinds[0] == IFT_ETHER and not plumbing(name):
                        out[name] = (d.ibytes, d.obytes)
                node = ifa.next
        finally:
            lib.freeifaddrs(head)
        return out
    for line in read("/proc/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        name, words = name.strip(), rest.split()
        if len(words) > 8 and not plumbing(name) and \
                os.path.exists(f"/sys/class/net/{name}/device"):
            out[name] = (int(words[0]), int(words[8]))
    return out


def net_rate(before, after, secs, wrap):
    """(bytes in, bytes out) a second between two `net_bytes`."""
    i = o = 0
    for name, (bi, bo) in after.items():
        if name in before:
            i += (bi - before[name][0]) % wrap
            o += (bo - before[name][1]) % wrap
    return i / secs, o / secs


#: The makers a monitor's EDID most often names, by its three-letter code.
MAKERS = {"ACR": "Acer", "AOC": "AOC", "APP": "Apple", "AUS": "Asus",
          "BNQ": "BenQ", "DEL": "Dell", "GSM": "LG", "HWP": "HP",
          "LEN": "Lenovo", "PHL": "Philips", "SAM": "Samsung",
          "SNY": "Sony", "VSC": "ViewSonic"}


def monitors():
    """Each connected monitor, as its EDID says: [(port, what)], the port
    as the kernel names its connector and what as maker, model, size
    across the diagonal, the mode it prefers and the year it was made."""
    out = []
    for c in sorted(glob.glob("/sys/class/drm/card*-*")):
        if read(c + "/status").strip() != "connected":
            continue
        try:
            with open(c + "/edid", "rb") as f:
                e = f.read()
        except OSError:
            continue
        if len(e) < 128:
            continue
        code = (e[8] << 8) | e[9]
        maker = "".join(chr(((code >> s) & 31) + 64) for s in (10, 5, 0))
        model = ""
        for i in range(54, 126, 18):
            d = e[i:i + 18]
            if d[0] == 0 and d[1] == 0 and d[3] == 0xFC:
                model = d[5:18].split(b"\n")[0].decode("ascii", "replace")
                model = model.strip()
        bits = [MAKERS.get(maker, maker), model]
        if e[21] and e[22]:
            bits.append(f'{(e[21] ** 2 + e[22] ** 2) ** 0.5 / 2.54:.0f}"')
        mode = read(c + "/modes").split("\n")[0].strip()
        if mode:
            bits.append(mode)
        if e[17]:
            bits.append(str(1990 + e[17]))
        port = os.path.basename(c).split("-", 1)[1].replace("-A-", "-")
        out.append((port, " ".join(b for b in bits if b)))
    return out


def gpu_stats_path():
    """The v3d driver's gpu_stats file, or None where there is none."""
    for pat in ("/sys/devices/platform/*.v3d/gpu_stats",
                "/sys/devices/platform/*/*.v3d/gpu_stats"):
        found = sorted(glob.glob(pat))
        if found:
            return found[0]
    return None


def gpu_times(path):
    """(timestamp ns, busy ns, render jobs) from gpu_stats, summed over the
    drawing queues, or None. Each line is: queue timestamp jobs runtime."""
    stamp, busy, jobs = None, 0, 0
    for line in read(path).splitlines():
        f = line.split()
        if len(f) != 4 or not f[1].isdigit():
            continue
        stamp = int(f[1])
        if f[0] in GPU_QUEUES:
            busy += int(f[3])
        if f[0] == "render":
            jobs = int(f[2])
    return (stamp, busy, jobs) if stamp is not None else None


GPU_STATS = gpu_stats_path()


def meminfo():
    if DARWIN:
        return MAC.meminfo()
    info = {}
    for line in read("/proc/meminfo").splitlines():
        name, _, rest = line.partition(":")
        words = rest.split()
        if words and words[0].isdigit():
            info[name] = int(words[0]) * 1024
    return info


def cpu_times():
    """{'cpu': (busy, total), 'cpu0': ...} from /proc/stat."""
    if DARWIN:
        return MAC.cpu_times()
    out = {}
    for line in read("/proc/stat").splitlines():
        if not line.startswith("cpu"):
            break
        words = line.split()
        nums = [int(n) for n in words[1:]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums[:8])
        out[words[0]] = (total - idle, total)
    return out


def boot_time():
    if DARWIN:
        return MAC.boot_time()
    for line in read("/proc/stat").splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    return None


def ps_seconds(text):
    """Seconds from ps's `[[dd-]hh:]mm:ss[.cc]`, or None."""
    days, _, rest = text.strip().rpartition("-")
    try:
        secs = 0.0
        for part in rest.split(":"):
            secs = secs * 60 + float(part)
        return secs + int(days or 0) * 86400
    except ValueError:
        return None


def ps_field(pid, field):
    try:
        return subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)],
                              capture_output=True, text=True,
                              timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def proc_ticks(pid):
    """utime + stime of a process, in clock ticks, or None."""
    if DARWIN:
        secs = ps_seconds(ps_field(pid, "time"))
        return None if secs is None else secs * os.sysconf("SC_CLK_TCK")
    text = read(f"/proc/{pid}/stat")
    if not text:
        return None
    fields = text.rsplit(")", 1)[-1].split()
    try:
        return int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return None


def proc_start(pid, btime):
    if DARWIN:
        secs = ps_seconds(ps_field(pid, "etime"))
        return None if secs is None else time.time() - secs
    text = read(f"/proc/{pid}/stat")
    if not text or btime is None:
        return None
    try:
        ticks = int(text.rsplit(")", 1)[-1].split()[19])
    except (IndexError, ValueError):
        return None
    return btime + ticks / os.sysconf("SC_CLK_TCK")


def processes():
    """(pid, argv) for every process we can read. A Mac's ps gives each
    command line as one string, so its words are split on spaces."""
    out = []
    if DARWIN:
        try:
            text = subprocess.run(["ps", "-axww", "-o", "pid=,args="],
                                  capture_output=True, text=True,
                                  timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return out
        for line in text.splitlines():
            pid, _, args = line.strip().partition(" ")
            if pid.isdigit() and args.strip():
                out.append((int(pid), args.split()))
        return out
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if raw:
            argv = raw.rstrip(b"\0").decode("utf-8", "replace").split("\0")
            out.append((int(pid), argv))
    return out


def flags(argv):
    """An argv's `--name value` pairs, in order, repeats kept."""
    out, i = [], 0
    while i < len(argv):
        word = argv[i]
        if word.startswith("--"):
            name, eq, value = word[2:].partition("=")
            if not eq and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                value, i = argv[i + 1], i + 1
            out.append((name, value))
        i += 1
    return out


def walls_in(run):
    """Walls under a run directory: {name: path}, each `bitwall/<name>`
    with a door."""
    out = {}
    top = os.path.join(run, "bitwall")
    try:
        names = sorted(os.listdir(top))
    except OSError:
        return out
    for name in names:
        path = os.path.join(top, name)
        if os.path.exists(os.path.join(path, "door.in")):
            out[name] = path
    return out


# ------------------------------------------------------------ services

#: Where a Mac keeps the launchd jobs installed beyond its own.
LAUNCHD = ("~/Library/LaunchAgents", "/Library/LaunchAgents",
           "/Library/LaunchDaemons")


def run_text(argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def services(names=None):
    """The services this machine runs, as [{name, state, since, pid, mem,
    code}], `state` running, stopped, failed or missing: those in `names`,
    whatever their state, else those installed by whoever runs the
    machine that are running or have failed -- on Linux the systemd
    services with unit files of their own in /etc/systemd/system, and any
    service that has failed; on a Mac the launchd jobs in LaunchAgents and
    LaunchDaemons that are not Apple's, many of which wait stopped until
    something asks for them."""
    found = mac_services(names) if DARWIN else systemd_services(names)
    if names is None:
        found = [v for v in found if v["state"] != "stopped"]
    rank = {"failed": 0, "missing": 1, "running": 2, "stopped": 3}
    return sorted(found, key=lambda v: (rank[v["state"]], v["name"]))


def systemd_services(names):
    if names is None:
        d = "/etc/systemd/system"
        try:
            names = [f for f in os.listdir(d) if f.endswith(".service")
                     and "@" not in f and not os.path.islink(os.path.join(d, f))]
        except OSError:
            names = []
        failed = run_text(["systemctl", "list-units", "--type=service",
                           "--state=failed", "--plain", "--no-legend"])
        names += [line.split()[0] for line in failed.splitlines() if line.split()]
    units = sorted({n if n.endswith(".service") else n + ".service"
                    for n in names})
    if not units:
        return []
    text = run_text(["systemctl", "show", "-p", "Id,LoadState,ActiveState,"
                     "MainPID,MemoryCurrent,ActiveEnterTimestampMonotonic,"
                     "ExecMainStatus", "--", *units])
    btime = boot_time()
    out = []
    for block in text.strip().split("\n\n"):
        f = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if not f.get("Id"):
            continue
        name = f["Id"].removesuffix(".service")
        active = f.get("ActiveState")
        state = ("missing" if f.get("LoadState") == "not-found" else
                 "running" if active in ("active", "reloading") else
                 "failed" if active == "failed" else "stopped")
        mono = int(f.get("ActiveEnterTimestampMonotonic") or 0)
        mem = f.get("MemoryCurrent", "")
        out.append({"name": name, "state": state,
                    "since": btime + mono / 1e6 if state == "running"
                    and mono and btime else None,
                    "pid": int(f.get("MainPID") or 0) or None,
                    "mem": int(mem) if mem.isdigit() and int(mem) < 1 << 60
                    else None,
                    "code": f.get("ExecMainStatus")})
    return out


def mac_services(names):
    if names is None:
        names = set()
        for d in LAUNCHD:
            try:
                files = os.listdir(os.path.expanduser(d))
            except OSError:
                continue
            names |= {f.removesuffix(".plist") for f in files
                      if f.endswith(".plist") and not f.startswith("com.apple.")}
    mine = {}
    for line in run_text(["launchctl", "list"]).splitlines()[1:]:
        pid, status, label = (line.split("\t") + ["", "", ""])[:3]
        mine[label] = (pid, status)
    def system(name):
        said = run_text(["launchctl", "print", f"system/{name}"])
        if not said:
            return None
        got = {}
        for line in said.splitlines():
            key, eq, value = line.strip().partition(" = ")
            if eq and key in ("pid", "last exit code"):
                got.setdefault(key, value)
        return got.get("pid", "-"), got.get("last exit code", "0")

    out = []
    for name in sorted(names):
        # A job may be loaded both as the user's agent and as a system
        # daemon: it runs if either copy does.
        found = [mine[name]] if name in mine else []
        if not any(p.strip().isdigit() for p, _ in found):
            found += [x for x in [system(name)] if x]
        if not found:
            out.append({"name": name, "state": "stopped", "since": None,
                        "pid": None, "mem": None, "code": None})
            continue
        pid, code = next((x for x in found if x[0].strip().isdigit()), found[0])
        pid = int(pid) if pid.strip().isdigit() else None
        code = code.strip()
        state = ("running" if pid else
                 "failed" if code not in ("0", "", "(never exited)") else
                 "stopped")
        out.append({"name": name, "state": state,
                    "since": proc_start(pid, None) if pid else None,
                    "pid": pid, "mem": None, "code": code})
    pids = [str(v["pid"]) for v in out if v["pid"]]
    if pids:
        rss = {}
        for line in run_text(["ps", "-o", "pid=,rss=", "-p",
                              ",".join(pids)]).splitlines():
            w = line.split()
            if len(w) == 2 and w[0].isdigit() and w[1].isdigit():
                rss[int(w[0])] = int(w[1]) * 1024
        for v in out:
            v["mem"] = rss.get(v["pid"])
    return out


# ------------------------------------------------------------- senders

#: Where a sender host keeps a record of each sender it started (CONTROL.md).
RUNNING = os.path.expanduser(os.environ.get("BITWALL_RUNNING")
                             or "~/.bitwall/running")


def senders():
    """The senders this machine runs, from their records: [(name, wall,
    place)], a record counted only while its process is the one it
    started, as the controller judges it (same pid, same start)."""
    recs = []
    try:
        names = sorted(os.listdir(RUNNING))
    except OSError:
        return []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(RUNNING, name)) as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("pid") and rec.get("wall"):
            recs.append(rec)
    if not recs:
        return []
    started = {}
    for line in run_text(["ps", "-o", "pid=,lstart=", "-p",
                          ",".join(str(r["pid"]) for r in recs)]).splitlines():
        pid, _, when = line.strip().partition(" ")
        if pid.isdigit():
            started[int(pid)] = when.strip()
    return [(r.get("sender", "?").rsplit("/", 1)[-1], r["wall"],
             r.get("place", "base"))
            for r in recs if started.get(r["pid"]) == r.get("pid_started")]


# ----------------------------------------------------------- gathering

class Gatherer:
    """Reads the machine once a second and publishes a snapshot.

    `snap` is replaced whole, never changed in place, so render reads it
    without a lock and always sees one consistent moment.
    """

    def __init__(self, wall, stop, names=None):
        self.w = wall
        self.stop = stop
        #: The services to show, or None for those the machine's own.
        self.names = names
        self.hist = {k: collections.deque(maxlen=HISTORY) for k in SERIES}
        self.end = -1              # index of the newest sample
        self.cores = []
        self.snap = {"hist": {k: [] for k in SERIES}, "end": -1,
                     "static": {}, "procs": {}, "services": [],
                     "senders": [], "wall": {},
                     "now": {}}
        self.errors = set()
        self.heard = {}
        self.heard_at = 0.0
        self.style = None
        self.last_painter = None
        self.last_watching = None
        self.ncpu = os.cpu_count() or 1
        self.btime = boot_time()
        self.tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

    def trouble(self, what, e):
        key = f"{what}: {type(e).__name__}: {e}"
        if key not in self.errors:
            self.errors.add(key)
            log(f"could not read {key}")

    def run(self):
        tick = 0
        prev_cpu = prev_paint = prev_self = prev_gpu = prev_net = None
        wrap = 1 << (32 if DARWIN else 64)
        paused_at = None
        static, procs, svcs, sends = {}, {}, [], []
        painter_pid = None
        while not self.stop.is_set():
            started = time.monotonic()
            watching = self.w.watching()
            if watching != self.last_watching:
                if watching == 0:
                    log("nobody watching; not reading")
                elif self.last_watching == 0:
                    log(f"watching {watching}; reading again")
                self.last_watching = watching
            if watching == 0:
                paused_at = paused_at or time.monotonic()
                self.stop.wait(1.0)
                continue
            if paused_at is not None:
                gap = int(time.monotonic() - paused_at)
                for d in self.hist.values():
                    d.extend([None] * min(gap, HISTORY))
                self.end += gap
                paused_at = None
                prev_cpu = prev_paint = prev_self = prev_gpu = prev_net = None

            if self.style is None:
                self.style = self.choose_style()
            if tick % STATIC_EVERY == 0:
                try:
                    static = self.read_static()
                except Exception as e:                 # noqa: BLE001
                    self.trouble("host facts", e)
            if tick % SERVICES_EVERY == 0:
                try:
                    svcs = services(self.names)
                except Exception as e:                 # noqa: BLE001
                    self.trouble("services", e)
            if tick % PROCS_EVERY == 0:
                try:
                    sends = senders()
                except Exception as e:                 # noqa: BLE001
                    self.trouble("senders", e)
                try:
                    procs = self.read_procs()
                    painter_pid = procs.get("painter", {}).get("pid")
                except Exception as e:                 # noqa: BLE001
                    self.trouble("processes", e)

            now = {}
            try:
                cpu = cpu_times()
                if prev_cpu:
                    per = []
                    for name, (busy, total) in cpu.items():
                        b0, t0 = prev_cpu.get(name, (busy, total))
                        pct = 100.0 * (busy - b0) / (total - t0) if total > t0 else 0.0
                        if name == "cpu":
                            now["cpu"] = pct
                        else:
                            per.append(pct)
                    now["cores"] = per
                prev_cpu = cpu
            except Exception as e:                     # noqa: BLE001
                self.trouble("/proc/stat", e)
            load = loadavg()
            if load:
                now["loadavg"] = load
                now["load"] = load[0]
            gpu = gpu_times(GPU_STATS) if GPU_STATS else None
            if gpu and prev_gpu and gpu[0] > prev_gpu[0]:
                dt = gpu[0] - prev_gpu[0]
                now["gpu"] = min(100.0, 100.0 * (gpu[1] - prev_gpu[1]) / dt)
                now["gpu_fps"] = (gpu[2] - prev_gpu[2]) * 1e9 / dt
            prev_gpu = gpu
            t = read("/sys/class/thermal/thermal_zone0/temp").strip()
            if t.lstrip("-").isdigit():
                now["temp"] = int(t) / 1000.0
            try:
                mem = meminfo()
            except Exception as e:                     # noqa: BLE001
                self.trouble("memory", e)
                mem = {}
            if mem.get("MemTotal"):
                avail = mem.get("MemAvailable", mem.get("MemFree", 0))
                now["mem"] = 100.0 * (mem["MemTotal"] - avail) / mem["MemTotal"]
                now["mem_used"] = mem["MemTotal"] - avail
                now["mem_total"] = mem["MemTotal"]
                now["swap_used"] = mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)
            if mem.get("SwapTotal"):
                now["swap"] = 100.0 * (1 - mem.get("SwapFree", 0) / mem["SwapTotal"])
            try:
                counts = (time.monotonic(), net_bytes())
                if prev_net and counts[0] > prev_net[0]:
                    now["net_in"], now["net_out"] = net_rate(
                        prev_net[1], counts[1], counts[0] - prev_net[0], wrap)
                    now["net"] = now["net_in"] + now["net_out"]
                prev_net = counts
            except Exception as e:                     # noqa: BLE001
                self.trouble("network", e)
            up = uptime()
            if up is not None:
                now["uptime"] = up
            f = fan()
            if f:
                now["fan"] = f
            t_now = time.monotonic()
            ticks = proc_ticks(painter_pid) if painter_pid else None
            if ticks is not None and prev_paint and prev_paint[2] == painter_pid:
                dt = t_now - prev_paint[0]
                if dt > 0:
                    now["painter_cpu"] = 100.0 * (ticks - prev_paint[1]) / self.tck / dt
            prev_paint = (t_now, ticks, painter_pid) if ticks is not None else None
            mine = os.times()
            mine = mine.user + mine.system
            if prev_self:
                now["self_cpu"] = 100.0 * (mine - prev_self[1]) / (t_now - prev_self[0])
            prev_self = (t_now, mine)

            self.end += 1
            for k, d in self.hist.items():
                d.append(now.get(k))
            try:
                wall = self.read_wall()
            except Exception as e:                     # noqa: BLE001
                self.trouble("the wall", e)
                wall = self.snap["wall"]
            self.snap = {"hist": {k: list(d) for k, d in self.hist.items()},
                         "end": self.end, "static": static, "procs": procs,
                         "services": svcs, "senders": sends,
                         "wall": wall, "now": now, "style": self.style,
                         "ncpu": self.ncpu}
            tick += 1
            self.stop.wait(max(0.05, 1.0 - (time.monotonic() - started)))

    def choose_style(self):
        """How graphs are drawn, from what the screen says it can draw."""
        if self.w.can(*OCTANT_UP):
            style = "octants"
        elif self.w.can("⠀⣿"):
            style = "braille"
        elif self.w.can(EIGHTHS[1:]):
            style = "blocks"
        else:
            style = "ascii"
        log(f"graphs in {style}")
        return style

    def read_static(self):
        u = os.uname()
        st = os.statvfs("/")
        return {"host": socket.gethostname().split(".")[0],
                "model": read("/proc/device-tree/model").rstrip("\0\n ")
                or (MAC.model() if DARWIN else "") or u.machine,
                "os": os_name(),
                "kernel": f"{u.release} {u.machine}",
                "ips": addresses(),
                "monitors": monitors(),
                "disk": (st.f_blocks * st.f_frsize,
                         (st.f_blocks - st.f_bavail) * st.f_frsize),
                "python": sys.version.split()[0]}

    def read_procs(self):
        """The painter, bitwall-screen, the walls and the sessions on them."""
        out = {}
        run = os.path.dirname(os.path.dirname(self.w.run))
        for pid, argv in processes():
            base = next((os.path.basename(a) for a in argv[:3]
                         if os.path.basename(a) in RECEIVERS), None)
            if base and "painter" not in out:
                out["painter"] = {"pid": pid, "name": base,
                                  "flags": flags(argv[1:]),
                                  "since": proc_start(pid, self.btime)}
            elif any(os.path.basename(a) == "bitwall-screen" for a in argv[:2]):
                i = next(i for i, a in enumerate(argv)
                         if os.path.basename(a) == "bitwall-screen")
                out["screen"] = {"pid": pid, "args": argv[i + 1:]}
        walls = []
        for name, path in walls_in(run).items():
            try:
                sessions = sorted(os.listdir(os.path.join(path, "s")))
            except OSError:
                sessions = []
            walls.append({"name": name, "path": path, "sessions": sessions,
                          "this": name == self.w.wall})
        out["walls"] = walls
        out["run"] = run
        painter = out.get("painter")
        key = painter and (painter["pid"], painter["name"])
        if key != self.last_painter:
            if painter:
                log(f"{painter['name']} pid {painter['pid']} "
                    + " ".join(f"--{k} {v}".strip() for k, v in painter["flags"]
                               if k != "font-file"))
            else:
                log("no painter running")
            self.last_painter = key
        return out

    def read_wall(self):
        """What the wall has said to this sender, and what we have sent."""
        for when, way, text in self.w.traffic(since=self.heard_at):
            self.heard_at = max(self.heard_at, when)
            if way == "in" and text:
                name = text.split()[0]
                if name not in ("meta", "ping", "input"):
                    self.heard[name] = text
        return {"heard": dict(self.heard),
                "caps": self.w.capabilities(),
                "watching": self.w.watching(),
                "screen": self.w.screen(),
                "talking": self.w.talking,
                "frames": self.w.frames_sent,
                "bytes": self.w.bytes_sent}


# ------------------------------------------------------------ drawing

def lerp(a, b, t):
    """A colour between two hex colours."""
    ca = [int(a[i:i + 2], 16) for i in (0, 2, 4)]
    cb = [int(b[i:i + 2], 16) for i in (0, 2, 4)]
    return "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ca, cb))


class Canvas:
    def __init__(self, cols, rows):
        self.cols, self.rows = cols, rows
        blank = bitwall.cell(" ", FG, BG)
        self.g = [[blank] * cols for _ in range(rows)]

    def put(self, x, y, text, fg=FG, bg=None, bold=False, width=None):
        """Text at x, y, clipped to the canvas and to `width`."""
        if not 0 <= y < self.rows:
            return x
        row = self.g[y]
        end = self.cols if width is None else min(self.cols, x + width)
        for ch in text:
            if x >= end:
                break
            if x >= 0:
                row[x] = bitwall.cell(ch, fg, row[x][2] if bg is None else bg,
                                      bold=bold)
            x += 1
        return x

    def fill(self, x, y, w, h, bg):
        blank = bitwall.cell(" ", FG, bg)
        for yy in range(max(0, y), min(self.rows, y + h)):
            row = self.g[yy]
            for xx in range(max(0, x), min(self.cols, x + w)):
                row[xx] = blank


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit in ("B", "KiB") else f"{n:.1f} {unit}"
        n /= 1024.0


def span(secs):
    secs = int(secs)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h{m:02d}m"
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s" if m < 10 else f"{m}m"
    return f"{s}s"


def level(value, warn, bad):
    if value is None:
        return DIM
    return BAD if value >= bad else WARN if value >= warn else GOOD


def buckets(hist, end, npts, k):
    """npts points, each the mean of k samples, aligned to the sample
    index so a bucket keeps its samples as time moves on."""
    first = end - len(hist) + 1
    last = end // k
    out = []
    for b in range(last - npts + 1, last + 1):
        lo, hi = max(b * k, first), min(b * k + k, end + 1)
        vals = [v for v in hist[lo - first:hi - first] if v is not None] \
            if hi > lo else ()
        out.append(sum(vals) / len(vals) if vals else None)
    return out


def scale(name, vals, ncpu):
    """The range a series is drawn against."""
    seen = [v for v in vals if v is not None]
    if name in ("cpu", "gpu", "mem", "swap"):
        return 0.0, 100.0
    if name == "net":
        return 0.0, max(1024.0, max(seen, default=0.0) * 1.15)
    if name == "load":
        return 0.0, max(float(ncpu), max(seen, default=0.0) * 1.15)
    lo = math.floor(min(seen, default=40.0)) - 3
    hi = math.ceil(max(seen, default=50.0)) + 3
    return lo, max(hi, lo + 12)


def chart(cv, x, y, w, h, vals, lo, hi, colour, style):
    """An area chart of vals, one per dot column, in a w x h box.

    Only the filled cells are visited, from the bottom up, and each is
    looked up from a table made once per row, so a quiet graph costs
    almost nothing and a full one little more.
    """
    if w <= 0 or h <= 0:
        return
    top = lerp(colour, "ffffff", 0.25)
    bottom = lerp(colour, BG, 0.45)
    rng = (hi - lo) or 1.0
    paired = style in ("braille", "octants")
    ramp = EIGHTHS if style == "blocks" else ASCII
    steps = 4 if paired else len(ramp) - 1
    per = 2 if paired else 1
    dots = steps * h
    levels = []
    for v in vals[:w * per]:
        if v is None:
            levels.append(0)
        else:
            n = round((v - lo) / rng * dots)
            levels.append(dots if n > dots else n if n > 0 else 1 if v > lo else 0)
    levels += [0] * (w * per - len(levels))
    # tables[r][i]: the cell for row r from the bottom, i its fill code.
    rows, tables = [], []
    for r in range(h):
        yy = y + h - 1 - r
        rows.append(cv.g[yy] if 0 <= yy < cv.rows else None)
        fg = lerp(bottom, top, r / (h - 1)) if h > 1 else colour
        if style == "octants":
            tables.append([bitwall.cell(ch, fg, PANEL) for ch in OCTANT_UP])
        elif paired:
            tables.append([bitwall.cell(chr(0x2800 + (BRAILLE_L[i // 5]
                                                      | BRAILLE_R[i % 5])),
                                        fg, PANEL) for i in range(25)])
        else:
            tables.append([bitwall.cell(ch, fg, PANEL) for ch in ramp])
    for cx in range(w):
        xx = x + cx
        if not 0 <= xx < cv.cols:
            continue
        if paired:
            a, b = levels[2 * cx], levels[2 * cx + 1]
            fa, ra = divmod(a, 4)
            fb, rb = divmod(b, 4)
            for r in range(((a if a > b else b) + 3) // 4):
                row = rows[r]
                if row is not None:
                    sa = 4 if r < fa else ra if r == fa else 0
                    sb = 4 if r < fb else rb if r == fb else 0
                    row[xx] = tables[r][sa * 5 + sb]
        else:
            a = levels[cx]
            full, rest = divmod(a, steps)
            for r in range((a + steps - 1) // steps):
                row = rows[r]
                if row is not None:
                    row[xx] = tables[r][steps if r < full else rest]


#: Every graph there is, by name, with its title.
GRAPHS = {"cpu": "CPU", "gpu": "GPU", "load": "load", "temp": "temp",
          "mem": "memory", "net": "network", "swap": "swap"}
TEMP = "/sys/class/thermal/thermal_zone0/temp"


def readable(name):
    """Whether this machine has what a graph draws."""
    if name == "gpu":
        return GPU_STATS is not None
    if name == "temp":
        return os.path.exists(TEMP)
    if name == "swap":
        try:
            return bool(meminfo().get("SwapTotal"))
        except Exception:                              # noqa: BLE001
            return False
    return name in GRAPHS


def choose_graphs(names=None):
    """[(name, title)], up to four: those in `names` that this machine can
    draw, in that order; else CPU, the GPU or else load, the temperature
    or else the network, and memory."""
    if names:
        chosen = [n for n in dict.fromkeys(names) if readable(n)][:4]
        if chosen:
            return [(n, GRAPHS[n]) for n in chosen]
    auto = ["cpu", "gpu" if readable("gpu") else "load",
            "temp" if readable("temp") else "net", "mem"]
    return [(n, GRAPHS[n]) for n in auto]


def graph_spots(x, y, w, h, n):
    """Where n graphs go in a box: two to a row, a row's last alone
    across it, the rows sharing the height."""
    rows = (n + 1) // 2
    out = []
    for r in range(rows):
        top = y + (h + 1) * r // rows
        tall = y + (h + 1) * (r + 1) // rows - top - 1
        here = min(2, n - 2 * r)
        if here == 1:
            out.append((x, top, w, tall))
        else:
            half = (w - 1) // 2
            out += [(x, top, half, tall), (x + half + 1, top, w - half - 1, tall)]
    return out


def reading(name, v, snap):
    """A series' current value as text, and its colour."""
    ncpu = snap.get("ncpu", 1)
    if v is None:
        return "--", DIM
    if name in ("cpu", "gpu"):
        return f"{v:.0f}%", level(v, 50, 85)
    if name == "load":
        return f"{v:.2f}", level(v / ncpu, 0.7, 1.0)
    if name == "temp":
        return f"{v:.1f}C", level(v, 65, 78)
    if name == "net":
        return f"{human(v)}/s", FG
    return f"{v:.0f}%", level(v, 75, 90)


def graph(cv, x, y, w, h, name, title, snap):
    """A titled chart: a title row, then h - 1 rows of chart."""
    style = snap.get("style") or "braille"
    per = 2 if style in ("braille", "octants") else 1
    npts = max(1, w * per)
    k = max(1, math.ceil(WINDOW / npts))
    hist = snap["hist"].get(name, [])
    vals = buckets(hist, snap["end"], npts, k)
    lo, hi = scale(name, vals, snap.get("ncpu", 1))
    colour = SERIES[name]
    now = hist[-1] if hist else None
    text, tone = reading(name, now, snap)
    fps = snap["now"].get("gpu_fps") if name == "gpu" else None
    if fps is not None:
        text += f" {fps:.0f}fps"
    if name == "net" and "net_in" in snap["now"]:
        text = (f"in {human(snap['now']['net_in'])}/s "
                f"out {human(snap['now']['net_out'])}/s")
    seen = [v for v in vals if v is not None]
    cv.fill(x, y, w, h, PANEL)
    at = cv.put(x + 1, y, title, colour, bold=True, width=w - 1)
    at = cv.put(at + 1, y, text, tone, bold=True, width=x + w - at - 1)
    if seen:
        peak, _ = reading(name, max(seen), snap)
        right = f"peak {peak}  {span(npts * k)}"
        if name in ("load", "temp"):
            right = f"{lo:g}-{hi:.0f}  " + right
        if name == "net":
            peak = f"{human(max(seen))}/s"
            right = f"peak {peak}  {span(npts * k)}"
        if at + 2 + len(right) < x + w:
            cv.put(x + w - len(right) - 1, y, right, DIM)
    chart(cv, x, y + 1, w, h - 1, vals, lo, hi, colour, style)


def sparkline(cv, x, y, w, name, title, snap):
    """One row: a label, the value, and a chart of what fits."""
    hist = snap["hist"].get(name, [])
    now = hist[-1] if hist else None
    text, tone = reading(name, now, snap)
    lab = 7 if w >= 24 else 5
    cv.put(x, y, title[:lab - 1], SERIES[name], bold=True)
    cv.put(x + lab, y, f"{text:>6}", tone, bold=True)
    cw = w - lab - 7
    if cw < 2:
        return
    style = snap.get("style") or "braille"
    style = "blocks" if style in ("braille", "octants") else style
    k = max(1, math.ceil(WINDOW / cw))
    vals = buckets(hist, snap["end"], cw, k)
    lo, hi = scale(name, vals, snap.get("ncpu", 1))
    cv.fill(x + lab + 7, y, cw, 1, PANEL)
    chart(cv, x + lab + 7, y, cw, 1, vals, lo, hi, SERIES[name], style)


def bar(frac, width, style, colour):
    """A horizontal bar for a fraction, as [(text, colour)]: the part
    filled solid in `colour`, the rest shaded dim, so the whole bar's
    length shows and the share is read against it."""
    if width <= 0:
        return []
    frac = max(0.0, min(1.0, frac))
    if style == "ascii":
        n = round(frac * width)
        return [("#" * n, colour), ("." * (width - n), DIM)]
    full = int(frac * width)
    rest = int((frac * width - full) * 8)
    part = "█" * full + (EIGHTHS[rest] if rest and full < width else "")
    return [(part, colour), ("░" * (width - len(part)), DIM)]


def put_value(cv, x, y, value, colour, width):
    """A line's value: text in `colour`, or [(text, colour)] in turn."""
    if isinstance(value, str):
        return cv.put(x, y, value, colour, width=width)
    end = x + width
    for text, tone in value:
        if x >= end:
            break
        x = cv.put(x, y, text, tone, width=end - x)
    return x


def machine_lines(snap):
    """(key, value, colour) facts about the machine."""
    st, now = snap["static"], snap["now"]
    style = snap.get("style") or "braille"
    out = []
    if not st and not now:
        return [("", "reading...", DIM)]
    out.append(("host", st.get("host", "?"), FG))
    out.append(("model", st.get("model", "?"), FG))
    out.append(("os", st.get("os", "?"), FG))
    out.append(("kernel", st.get("kernel", "?"), FG))
    for iface, addr in st.get("ips", []) or [("", "no address")]:
        out.append(("ip", f"{iface}  {addr}".strip(), FG))
    for port, what in st.get("monitors", []):
        out.append((port, what, FG))
    if "uptime" in now:
        out.append(("uptime", span(now["uptime"]), FG))
    cores = now.get("cores") or []
    ramp = EIGHTHS if style != "ascii" else ASCII
    spark = "".join(ramp[max(1, min(len(ramp) - 1,
                                    round(c / 100 * (len(ramp) - 1))))]
                    for c in cores)
    la = now.get("loadavg")
    out.append(("cpu", f"{snap.get('ncpu', '?')} cores {spark}"
                + (f"  load {la[0]:.2f} {la[1]:.2f} {la[2]:.2f}" if la else ""),
                FG))
    if now.get("mem_total"):
        out.append(("memory", f"{human(now['mem_used'])} of "
                    f"{human(now['mem_total'])} ({now['mem']:.0f}%)"
                    + (f", swap {human(now['swap_used'])}"
                       if now.get("swap_used") else ""),
                    level(now["mem"], 75, 90)))
    if st.get("disk"):
        total, used = st["disk"]
        pct = 100.0 * used / total if total else 0
        tone = level(pct, 80, 92)
        out.append(("disk /", [(f"{human(used)} of {human(total)} "
                                f"({pct:.0f}%) ", tone)]
                    + bar(pct / 100, 10, style, tone), tone))
    if "temp" in now:
        out.append(("temp", f"{now['temp']:.1f}C", level(now["temp"], 65, 78)))
    f = now.get("fan")
    if f:
        stage = (f"  level {f['level']}/{f['levels']}"
                 if "levels" in f else "")
        if f["power"] and not f["rpm"]:
            out.append(("fan", "stopped while driven" + stage, BAD))
        elif not f["rpm"]:
            out.append(("fan", "off" + stage, DIM))
        else:
            power = ("" if f["power"] is None
                     else f"  {f['power'] * 100:.0f}%")
            out.append(("fan", f"{f['rpm']} rpm{power}{stage}", FG))
    out.append(("python", st.get("python", "?"), DIM))
    return out


def receiver_here(snap):
    """Whether this machine runs a bitwall receiver, or keeps walls."""
    procs = snap["procs"]
    return bool(procs.get("painter") or procs.get("screen")
                or procs.get("walls"))


def receiver_lines(snap):
    """(key, value, colour) facts about the receiver on this machine."""
    procs = snap["procs"]
    out = []
    p = procs.get("painter")
    if p:
        since = p.get("since")
        when = ""
        if since:
            fmt = "%H:%M" if time.time() - since < 86400 else "%d %b %H:%M"
            when = (f", up {span(time.time() - since)} since "
                    f"{time.strftime(fmt, time.localtime(since))}")
        out.append(("receiver", f"{p['name']} pid {p['pid']}{when}", GOOD))
        simple = [f"{k} {v}".strip() for k, v in p["flags"]
                  if k not in ("presence", "run", "font-file")]
        out.append(("flags", ", ".join(simple) or "none", FG))
        fonts = [os.path.basename(v) for k, v in p["flags"] if k == "font-file"]
        if fonts:
            out.append(("font", fonts[0], DIM))
        pres = [v for k, v in p["flags"] if k == "presence"]
        out.append(("presence", " ".join(pres) or "none", FG if pres else DIM))
    scr = procs.get("screen")
    if scr:
        out.append(("screen", " ".join(scr["args"]) or "no arguments", FG))
    for wl in procs.get("walls", []):
        bits = ["this wall"] if wl["this"] else []
        bits.append("sessions " + " ".join(wl["sessions"]) if wl["sessions"]
                    else "no sessions")
        out.append((f"wall {wl['name']}", ", ".join(bits),
                    ACCENT if wl["this"] else FG))
    return out


def wall_lines(snap, target):
    """(key, value, colour) facts about the wall this draws on."""
    wall, now = snap["wall"], snap["now"]
    out = []
    heard = wall.get("heard", {})
    area = heard.get("area", "").split()
    if len(area) >= 2:
        out.append(("area", f"{area[1]} cells at font {area[2] if len(area) > 2 else '?'}"
                    f"  ({target})", FG))
    sc = wall.get("screen") or {}
    if sc:
        rate = f", {sc['rate']} Hz" if sc.get("rate") else ""
        out.append(("colour", f"{sc.get('colour', '?')}{rate}, "
                    f"{len(sc.get('glyphs', ()))} glyph ranges", FG))
    state = [heard.get(k) for k in ("display", "power")]
    w_n = wall.get("watching")
    state.append(f"watching {w_n}" if w_n is not None else None)
    state = [s for s in state if s]
    if state:
        out.append(("state", ", ".join(state), FG))
    caps = wall.get("caps") or {}
    out.append(("accepts", " ".join(sorted(caps)) or "no input", FG if caps else DIM))
    if "caps" in heard:
        out.append(("caps", heard["caps"].split(None, 1)[-1], DIM))
    if wall:
        out.append(("sent", f"{wall.get('frames', 0)} frames, "
                    f"{human(wall.get('bytes', 0))}"
                    + ("" if wall.get("talking") else ", wall not talking yet"),
                    DIM))
    cpu = []
    if "painter_cpu" in now:
        cpu.append(f"painter {now['painter_cpu']:.1f}%")
    if "self_cpu" in now:
        cpu.append(f"sysinfo {now['self_cpu']:.1f}%")
    if cpu:
        out.append(("cpu use", "  ".join(cpu), DIM))
    return out


def service_lines(snap):
    """(name, how it is, colour) for each service."""
    out = []
    now = time.time()
    for v in snap.get("services", []):
        if v["state"] == "running":
            bits = [f"up {span(now - v['since'])}" if v["since"] else "running"]
            if v["mem"]:
                bits.append(human(v["mem"]))
            out.append((v["name"], ", ".join(bits), GOOD))
        elif v["state"] == "failed":
            code = v.get("code")
            out.append((v["name"], "failed" + (f", exit {code}" if code
                                              and code != "0" else ""), BAD))
        elif v["state"] == "missing":
            out.append((v["name"], "not installed", WARN))
        else:
            out.append((v["name"], "stopped", DIM))
    return out or [("", "none", DIM)]


def local(target):
    """Whether a wall, host:wall, is on this machine."""
    host = target.rpartition(":")[0] or target
    me = socket.gethostname().split(".")[0].lower()
    return host.lower() in ("", "localhost", "127.0.0.1", "::1", me,
                            me + ".local")


def panels(snap, target):
    """The blocks beside the machine's: its receiver where it runs one,
    with the wall drawn on where that is the receiver's own; the senders
    it runs, a line each, where it runs any; then its services."""
    out = []
    if receiver_here(snap):
        lines = receiver_lines(snap)
        if local(target):
            lines += wall_lines(snap, target)
        out.append(("RECEIVER", lines))
    sends = snap.get("senders") or []
    if sends:
        out.append(("SENDERS", [(name, wall + ("" if place == "base"
                                               else f" {place}"), FG)
                                for name, wall, place in sends]))
    return out + [("SERVICES", service_lines(snap))]


def blocks(cv, x, y, w, h, parts, kw):
    """Titled blocks one under another, a row between, in `h` rows: a
    block's key column as wide as its longest key needs, up to `kw` or
    half the width, whichever is more. Returns the rows used."""
    used = 0
    for title, lines in parts:
        if used >= h - 1:
            break
        if used:
            used += 1
        width = max([kw] + [min(len(k), w // 2) for k, _, _ in lines])
        used += section(cv, x, y + used, w, h - used, title, lines, width)
    return used


def blocks_height(parts):
    return sum(1 + len(lines) for _, lines in parts) + len(parts) - 1


def section(cv, x, y, w, h, title, lines, kw):
    """A titled block of key/value lines. Returns the rows it used."""
    if h <= 0 or w <= 0:
        return 0
    at = cv.put(x, y, title, ACCENT, bold=True, width=w)
    cv.put(at + 1, y, "─" * max(0, x + w - at - 1), "243447")
    used = 1
    for key, value, colour in lines:
        if used >= h:
            break
        cv.put(x, y + used, key[:kw], KEY, width=kw)
        put_value(cv, x + kw + 1, y + used, value, colour, w - kw - 1)
        used += 1
    return used


class View:
    """The picture, laid out afresh for whatever area it is given."""

    def __init__(self, gatherer, target, dots=False, cuts=False, graphs=None):
        self.g = gatherer
        self.target = target
        #: [(name, title)], the graphs drawn, in order.
        self.graphs = graphs or choose_graphs()
        #: Whether the screen draws braille, and so the host's name can be
        #: set in letters twice the height of the text round it.
        self.dots = dots
        #: Whether it draws the diagonal halves, and so the header's band
        #: can have its corners cut.
        self.cuts = cuts

    def corners(self, cv, cols, tall):
        """The header band's four corners cut on the diagonal: each corner
        cell the half of the band that stays, over the page behind. A cell
        is twice as tall as wide, so the cut is a steep one."""
        if not self.cuts or cols < 4:
            return
        cut = [(0, 0, "◢"), (cols - 1, 0, "◣")]
        # A band one row deep has one cell at each end, which can lose
        # only one of its corners: the top ones, so it sits on the page.
        if tall > 1:
            cut += [(0, tall - 1, "◥"), (cols - 1, tall - 1, "◤")]
        for x, y, ch in cut:
            cv.g[y][x] = bitwall.cell(ch, HEAD_BG, BG)

    def header(self, cv, cols, rows, host, model, up, clock):
        """The machine's name, what it is, and the time, across the top.

        The name and the time in braille letters two rows high where the
        screen draws braille and the wall has the room, so they are the
        first things read -- the time's digits all one width, so it does not
        shift as it runs; otherwise one row of text. Returns the rows it
        took.
        """
        big = None
        if self.dots and rows >= 16:
            big = letters.size(host, letters.DOTS)
            tick = letters.size(clock, letters.DOTS, spacing="mono",
                                ghost=CLOCK_DIM)
            if big[0] + tick[0] + 6 > cols:
                big = None
        if big is None:
            cv.fill(0, 0, cols, 1, HEAD_BG)
            head = f" {host}"
            if cols >= 50:
                head += f"   {model}"
            if up is not None and cols >= 80:
                head += f"   up {span(up)}"
            cv.put(0, 0, head, HEAD_FG, bold=True, width=cols - len(clock) - 2)
            if cols > len(clock) + 4:
                cv.put(cols - len(clock) - 1, 0, clock, HEAD_FG)
            self.corners(cv, cols, 1)
            return 1
        wide, tall = big
        cv.fill(0, 0, cols, tall, HEAD_BG)
        letters.draw(cv.g, host, 1, 0, HEAD_FG, font=letters.DOTS)
        room = cols - wide - tick[0] - 6
        cv.put(wide + 3, 0, model, HEAD_FG, width=room)
        if up is not None:
            cv.put(wide + 3, 1, f"up {span(up)}", KEY, width=room)
        letters.draw(cv.g, clock, cols - tick[0] - 1, 0, HEAD_FG,
                     font=letters.DOTS, spacing="mono", ghost=CLOCK_DIM)
        self.corners(cv, cols, tall)
        return tall

    @staticmethod
    def layout_for(cols, rows):
        if cols >= 90 and rows >= 24:
            return "wide"
        if rows >= 16 and cols >= 24:
            return "stacked"
        return "small"

    def __call__(self, cols, rows):
        cv = Canvas(cols, rows)
        snap = self.g.snap
        st = snap["static"]
        # The header: the machine, and the time.
        clock = time.strftime("%H:%M:%S")
        up = snap["now"].get("uptime")
        host = st.get("host", "sysinfo")
        top = self.header(cv, cols, rows, host, st.get("model", ""), up, clock)
        if rows < top + 1:
            return cv.g

        mach = machine_lines(snap)
        side = panels(snap, self.target)
        layout = self.layout_for(cols, rows)
        body = rows - top
        if layout == "wide":
            half = (cols - 3) // 2
            kw = 9
            info_h = max(1 + len(mach), blocks_height(side))
            # Graphs want at least two rows of four each; the facts give
            # way to them when rows are short.
            info_h = min(info_h, body - 2 * 5 - 1)
            section(cv, 1, top, half, info_h, "MACHINE", mach, kw)
            blocks(cv, half + 2, top, cols - half - 3, info_h, side, kw)
            gy = top + info_h + 1
            spots = graph_spots(1, gy, cols - 2, rows - gy, len(self.graphs))
            for (name, title), (x, y, w, h) in zip(self.graphs, spots):
                graph(cv, x, y, w, h, name, title, snap)
            return cv.g

        kw = 8 if cols >= 40 else 6
        width = cols - 2
        if layout == "small":
            # Sparklines first, then what facts fit.
            y = top
            for name, title in self.graphs:
                if y >= rows:
                    return cv.g
                sparkline(cv, 0, y, cols, name, title, snap)
                y += 1
            firsts = [lines[0] for _, lines in side if lines]
            for key, value, colour in mach[:1] + firsts + mach[1:]:
                if y >= rows:
                    break
                cv.put(0, y, key[:kw], KEY, width=kw)
                put_value(cv, kw + 1, y, value, colour, cols - kw - 1)
                y += 1
            return cv.g

        # Stacked: full graphs if there is room for them beside every
        # fact, otherwise sparklines and the facts that fit.
        need = 2 + len(mach) + 1 + blocks_height(side)
        spare = body - need - 1
        n = len(self.graphs)
        if spare >= n * 4:
            gh = spare // n
            y = top
            for name, title in self.graphs:
                graph(cv, 1, y, width, gh, name, title, snap)
                y += gh
            y += 1
        else:
            y = top
            for name, title in self.graphs:
                sparkline(cv, 1, y, width, name, title, snap)
                y += 1
            y += 1
        # Where both will not fit, each has half of what is left.
        room = rows - y
        top = room
        if 1 + len(mach) + 1 + blocks_height(side) > room:
            top = max(room - 1 - blocks_height(side), (room + 1) // 2)
        y += section(cv, 1, y, width, top, "MACHINE", mach, kw)
        if rows - y - 1 >= 2:
            blocks(cv, 1, y + 1, width, rows - y - 1, side, kw)
        return cv.g


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--font", type=int, default=FONT,
                    help="receiver font size (default %(default)s)")
    ap.add_argument("--services", metavar="NAME,...",
                    help="the services to show: systemd units on Linux, "
                         "launchd labels on a Mac (default: those installed "
                         "on the machine beyond its own, and any that have "
                         "failed)")
    ap.add_argument("--graphs", metavar="NAME,...",
                    help="up to four graphs, in order, of " + ", ".join(GRAPHS)
                         + "; those the machine cannot read are left out "
                           "(default, or auto: cpu, gpu or else load, temp or "
                           "else net, mem)")
    ap.add_argument("target", nargs="?", default="localhost",
                    help="the wall to draw on, host:wall (default %(default)s)")
    args = ap.parse_args()

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    try:
        w = bitwall.attach(args.target, min_frame=1.0)
    except Exception as e:                             # noqa: BLE001
        log(f"could not attach to {args.target}: {e}")
        return 1
    names = ([n.strip() for n in args.services.split(",") if n.strip()]
             if args.services else None)
    gatherer = Gatherer(w, stop, names)
    dots = letters.usable(letters.DOTS, w)
    wanted = [g.strip() for g in (args.graphs or "").split(",")
              if g.strip() and g.strip() != "auto"]
    unknown = [g for g in wanted if g not in GRAPHS]
    if unknown:
        log(f"no graph called {', '.join(unknown)}; there are {', '.join(GRAPHS)}")
    graphs = choose_graphs(wanted)
    log("graphs " + ", ".join(n for n, _ in graphs))
    view = View(gatherer, args.target, dots, cuts=w.can("◢◣◤◥"), graphs=graphs)
    with w.transition():
        w.set_font_size(args.font)
        w.set_source(view)
    w.meta(name="sysinfo",
           description="This machine: host, receiver and walls, "
                       "with graphs of CPU, GPU, temperature and memory")
    cols, rows = w.area()
    log(f"attached to {args.target} ({w.run}), font {args.font}, "
        f"{cols}x{rows}, {View.layout_for(cols, rows)} layout, "
        f"name in {'braille letters' if dots else 'text'}")
    threading.Thread(target=gatherer.run, daemon=True).start()

    area = (cols, rows)
    while not stop.wait(1.0):
        now = w.area()
        if now != area:
            log(f"resized {area[0]}x{area[1]} -> {now[0]}x{now[1]}, "
                f"{View.layout_for(*now)} layout")
            area = now
    log("stopping")
    w.detach()
    log("detached")
    return 0


if __name__ == "__main__":
    sys.exit(main())
