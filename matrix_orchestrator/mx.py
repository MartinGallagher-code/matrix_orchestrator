#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Martin J. Gallagher
"""mx -- run a request/response traffic matrix across a fleet of servers.

One file. One command per thing you want to do. Every host talks to every
other host in a request/response pattern: send a request of TX bytes, the
peer answers with a reply of RX bytes. Packets per second is the headline
number; Gbps comes along with it.

    mx gen --servers servers.txt --pps 20000   # 1. build matrix.csv
    mx start                                   # 2. deploy + run everywhere
    mx status                                  # 3. is it running?
    mx summarize                               # 4. pps / Gbps / loss / rtt
    mx stop                                    # 5. stop the agents
    mx clean                                   # 6. remove every trace

`mx run --for 60` does steps 2-5 in one shot. `mx hints` turns "I want
X" into the command that gets you X.

Everything the traffic needs lives in matrix.csv -- the host list, the
per-pair packet rates, the packet sizes and the port -- so no other
command needs those flags again. To change the shape of a run, edit the
file, then `mx reload` if the fleet is running, `mx start` if it is stopped.

The matrix is a grid CSV. Header row and first column carry host tokens
of the form  name[=addr[:port]]  (a bare IP works too). Cells are target
packets/sec from the row host to the column host; empty or 0 means no
flow, `max` means send unpaced. Lines beginning with '#' are the run
config and comments.

Traffic is UDP, deliberately: "a request of X bytes gets a reply of Y
bytes" is a statement about packets, and only a datagram protocol keeps
that promise on the wire. For TCP throughput sweeps use iperf_orchestrator.

`mx gen --disk replies` puts a disk at each end of the round trip: the
responder reads every reply's payload from a real file on its disk, and
the requester writes what comes back to its own. `--disk requests` turns
it around and `--disk both` does both, so the run measures the network
and the disks it feeds in the same packets.

Python 3.6+, standard library only, on the orchestrator and on every host.
"""

import argparse
import collections
import csv
import errno
import hashlib
import json
import mmap
import multiprocessing
import os
import queue as _queue_module
import random
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue

VERSION = "1.14.4"

# ---------------------------------------------------------------------------
# Wire format
# ---------------------------------------------------------------------------
#
# Fixed 32-byte header, then zero padding out to the requested size.
#   magic | kind | flags | src index | packet len | reply len | seq | t_send
# `src index` is the sender's row number in the matrix, so accounting
# never depends on names or on reverse DNS. `t_send` is the client's own
# monotonic clock in microseconds and is echoed back untouched, which is
# what makes the round-trip time exact without any clock sync.
MAGIC = b"MXO1"
HDR = struct.Struct("!4sBBHIIQQ")
HDR_SIZE = HDR.size                 # 32
MAX_SIZE = 65507                    # largest UDP payload over IPv4
KIND_REQ, KIND_REP = 0, 1

# Per-packet overhead on the wire for UDP over Ethernet: preamble+SFD 8,
# MAC header 14, FCS 4, inter-frame gap 12, IPv4 20, UDP 8.
WIRE_OVERHEAD = 66

DEFAULT_PORT = 5300
DEFAULT_MATRIX = "matrix.csv"
DEFAULT_SERVERS = "servers.txt"
DEFAULT_REMOTE_DIR = "/var/tmp/mx"
DEFAULT_INTERVAL = 5.0

# `--workers auto` fans out one process per core, but stops here:
# a 64-core box forking 64 agents for a trickle of traffic helps
# nobody, and `--workers N` is there when it does.
MAX_AUTO_WORKERS = 8

# What one worker process sustains, in packets/sec of request+reply,
# measured on an ordinary x86 core. Used only to size advice, never to
# limit anything -- the real number is in every summary's `agent` column.
WORKER_PPS = 200000

# Sockets per peer. The ceiling is a sanity check, not a tuned limit:
# every stream is a socket on both ends, so N hosts x N peers x streams
# is what the kernel has to hold.
MAX_STREAMS = 256

REPORT_NAME = "report.csv"
LOG_NAME = "agent.log"
PID_NAME = "agent.pid"
STAMP_NAME = "agent.stamp"   # what the running agent was started with
MATRIX_NAME = "matrix.csv"          # name the matrix always takes on a host

ZEROS = b"\0" * MAX_SIZE

CONFIG_KEYS = ("tx_size", "rx_size", "port", "peers", "seed", "layers",
               "dwell", "fill", "disk")

# ---------------------------------------------------------------------------
# Disk in the loop (`mx gen --disk MODE`)
# ---------------------------------------------------------------------------
#
# Which payloads travel disk to disk. "replies" is a storage read: the
# responder reads the reply's payload from its disk and the requester writes
# what arrives to its own. "requests" is a storage write: the requester reads
# the request's payload from its disk and the responder writes it before it
# answers. "both" does both. The 32-byte header is never on disk -- it is
# made fresh per packet -- so a 32-byte packet carries no disk work at all.
DISK_MODES = ("off", "requests", "replies", "both")
DISK_SENTENCE = {
    "requests": "every request's payload is read from the requester's disk "
                "and written to the responder's",
    "replies": "every reply's payload is read from the responder's disk "
               "and written to the requester's",
    "both": "every payload is read from its sender's disk and written to "
            "its receiver's",
}
DISK_NAME = "disk.dat"              # the data file, in the agent's directory
DEFAULT_DISK_SIZE = "1G"
MIN_DISK_SIZE = 1 << 20
# O_DIRECT moves whole, aligned blocks: 4 KiB satisfies every logical block
# size in use (512e and 4Kn alike), so offsets, lengths and the memory they
# land in are all multiples of it.
DISK_BLOCK = 4096
# How long one pass of a worker's event loop may spend blocked on the disk
# before it goes back to its sockets and its report schedule. Without it, one
# poll's batch of 512 reads on a slow disk is seconds the worker cannot see
# its sockets or its report tick.
DISK_SLICE = 0.05
# A big file on a slow disk takes a while to write once; scale the ssh
# timeout to that rather than to a shell one-liner.
DISK_PREP_TIMEOUT = 3600
# --disk-depth: I/Os each worker keeps in flight. Each is a thread with its
# own file handle and buffers, so the ceiling is a sanity check on threads
# and descriptors per worker, not a tuned limit.
MAX_DISK_DEPTH = 256

_PADS = {}


def pad_for(size):
    """Zero padding that turns a header into a `size`-byte packet. Cached,
    because slicing a 64 KB buffer per packet would dominate the send loop."""
    pad = _PADS.get(size)
    if pad is None:
        pad = _PADS[size] = ZEROS[:size - HDR_SIZE]
    return pad


def _env(name, default):
    v = os.environ.get(name)
    return v if v else default


def _port_ok(port):
    """A UDP port an agent can listen on: 1 to 65535 (MX-021)."""
    return 1 <= port <= 65535


def _port_arg(text):
    """--port: checked where it is given, not when every agent fails."""
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("wants a port number (got %r)" % text)
    if not _port_ok(port):
        raise argparse.ArgumentTypeError(
            "wants a port from 1 to 65535 (got %d)" % port)
    return port


def _jobs_arg(text):
    """--jobs, or MX_JOBS as its default: a whole number."""
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "wants a whole number of hosts at a time, from --jobs or the "
            "MX_JOBS variable (got %r)" % text)


# ---------------------------------------------------------------------------
# Matrix
# ---------------------------------------------------------------------------

class Layering(object):
    """The rotation schedule of a layered matrix (`mx gen --peers K --dwell T`).

    The grid in the file is layer 0; the other layers exist only as this
    header, because every agent derives them from (hosts, peers, seed) --
    which is why a layered matrix deploys as one file however many layers
    it rotates through.
    """

    def __init__(self, peers, layers, dwell, seed, fill=False):
        self.peers = peers      # flows per host per layer (K)
        self.layers = layers    # ceil((N-1)/K), never chosen by hand
        self.dwell = dwell      # seconds each layer is held
        self.seed = seed
        # --equal-layers: the remainder layer is padded with repeats so
        # every layer carries exactly K -- "exactly once" per cycle
        # softens to "at least once" for the padded shifts.
        self.fill = fill

    def cycle(self):
        """Seconds for one full rotation -- every ordered pair once."""
        return self.layers * self.dwell


class Matrix(object):
    """Host list, endpoints, per-pair target rates and the run config."""

    def __init__(self, path, hosts, addrs, ports, rates, tx_size, rx_size, port,
                 layering=None, disk="off"):
        self.path = path
        self.hosts = hosts                  # ordered names; index == matrix row
        self.addrs = addrs                  # name -> address
        self.ports = ports                  # name -> port
        self.rates = rates                  # (src, dst) -> pps (inf == unpaced)
        self.tx_size = tx_size
        self.rx_size = rx_size
        self.port = port
        self.layering = layering            # None, or the rotation schedule
        self.disk = disk                    # one of DISK_MODES
        self.index = {h: i for i, h in enumerate(hosts)}

    @property
    def disk_requests(self):
        """Request payloads go disk to disk: read by the requester, written
        by the responder before it answers."""
        return self.disk in ("requests", "both")

    @property
    def disk_replies(self):
        """Reply payloads go disk to disk: read by the responder, written by
        the requester when they arrive."""
        return self.disk in ("replies", "both")

    def peers_of(self, host):
        """[(peer, pps)] for every flow this host sends, in matrix order."""
        return [(d, self.rates[(host, d)]) for d in self.hosts
                if (host, d) in self.rates]

    def endpoint(self, host):
        return self.addrs[host], self.ports[host]


def parse_token(tok):
    """'name[=addr[:port]]' -> (name, addr, port_or_None).

    A bare address is its own name, so a plain list of IPs just works.
    """
    tok = tok.strip()
    bare = "=" not in tok
    if bare:
        name = addr = tok
    else:
        name, addr = tok.split("=", 1)
        name, addr = name.strip(), addr.strip()
    port = None
    if ":" in addr:
        addr, p = addr.rsplit(":", 1)
        try:
            port = int(p)
        except ValueError:
            die("bad port in host token %r" % tok)
        if not _port_ok(port):
            die("bad port in host token %r: want 1 to 65535" % tok)
        if bare:
            name = addr
    if not name or not addr:
        die("bad host token %r (want name[=addr[:port]])" % tok)
    # A name is also a file name -- `<output>/<name>.log`, `<reports>/
    # <name>.csv` -- so a `/` in it put those files somewhere else
    # (`../../x` wrote outside --output). A leading `-` made the agent's
    # `--host NAME` an option, and an address that starts with one reached
    # ssh and scp as an option of theirs, `-oProxyCommand=...` included
    # (MX-007).
    if "/" in name:
        die("bad host name %r in %r: a name cannot contain '/' -- it names "
            "the host's log and report files" % (name, tok))
    if name.startswith("-") or addr.startswith("-"):
        die("bad host token %r: a name or address cannot start with '-' -- "
            "ssh would read it as an option" % tok)
    return name, addr, port


def parse_pps(cell, where):
    """A matrix cell: '' / '0' -> no flow, 'max' -> unpaced, else pps."""
    cell = cell.strip().lower()
    if not cell:
        return 0.0
    if cell in ("max", "inf", "unpaced"):
        return float("inf")
    try:
        v = float(cell)
    except ValueError:
        die("%s: %r is not a packet rate (a number, empty, or 'max')" % (where, cell))
    if v < 0:
        die("%s: negative packet rate %r" % (where, cell))
    return v


def check_size(name, value):
    if value < HDR_SIZE or value > MAX_SIZE:
        die("%s must be between %d and %d bytes (got %d)"
            % (name, HDR_SIZE, MAX_SIZE, value))
    return value


def load_matrix(path):
    """Read a matrix CSV plus the '# key=value' run config above it."""
    if not os.path.isfile(path):
        die("matrix not found: %s  (make one with: mx gen --servers %s --pps 10000)"
            % (path, DEFAULT_SERVERS))
    cfg = {}
    data_lines = []
    with open(path) as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                for tok in stripped.lstrip("#").split():
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        if k in CONFIG_KEYS:
                            cfg[k] = v
                continue
            data_lines.append(line)

    rows = [r for r in csv.reader(data_lines) if r and any(c.strip() for c in r)]
    if len(rows) < 2:
        die("%s: need a header row and at least one host row" % path)

    def _int(key, default):
        try:
            return int(cfg.get(key, default))
        except ValueError:
            die("%s: bad %s=%r in the config header" % (path, key, cfg[key]))

    port = _int("port", DEFAULT_PORT)
    if not _port_ok(port):
        die("%s: bad port=%d in the config header (want 1 to 65535)"
            % (path, port))
    tx_size = check_size("tx_size", _int("tx_size", 64))
    rx_size = check_size("rx_size", _int("rx_size", 64))
    disk = cfg.get("disk", "off").strip().lower()
    if disk not in DISK_MODES:
        die("%s: bad disk=%r in the config header (want one of: %s)"
            % (path, cfg["disk"], ", ".join(DISK_MODES)))

    hosts, addrs, ports = [], {}, {}
    for tok in rows[0][1:]:
        if not tok.strip():
            continue
        name, addr, p = parse_token(tok)
        if name in addrs:
            die("%s: duplicate host %r in the header" % (path, name))
        hosts.append(name)
        addrs[name] = addr
        ports[name] = p if p is not None else port
    if len(hosts) < 2:
        die("%s: need at least 2 hosts" % path)

    rates = {}
    for row in rows[1:]:
        src, _addr, _p = parse_token(row[0])
        if src not in addrs:
            die("%s: row host %r is not in the header row" % (path, src))
        for i, cell in enumerate(row[1:len(hosts) + 1]):
            dst = hosts[i]
            pps = parse_pps(cell, "%s: cell %s -> %s" % (path, src, dst))
            if pps > 0 and src != dst:
                rates[(src, dst)] = pps
    if not rates:
        die("%s: every cell is empty -- no flows to run" % path)

    layering = None
    if _int("layers", 1) > 1:
        n = len(hosts)
        layers = _int("layers", 1)
        peers = _int("peers", 0)
        seed = _int("seed", -1)
        try:
            dwell = float(cfg.get("dwell", 0))
        except ValueError:
            die("%s: bad dwell=%r in the config header" % (path, cfg["dwell"]))
        if not 1 <= peers <= n - 1 or seed < 0 or dwell <= 0:
            die("%s: layers=%d needs peers, seed and dwell in the header -- "
                "regenerate with `mx gen --peers K --dwell T`" % (path, layers))
        # The hard guarantee lives here: the layer count is a function of
        # (hosts, peers), never a choice, so a cycle always covers every
        # ordered pair exactly once. A header that disagrees was edited.
        want = -(-(n - 1) // peers)
        if layers != want:
            die("%s: layers=%d but %d hosts at %d peers per layer partition "
                "into %d layers -- the header was edited; regenerate with "
                "`mx gen`" % (path, layers, n, peers, want))
        layering = Layering(peers, layers, dwell, seed,
                            fill=bool(_int("fill", 0)))
    return Matrix(path, hosts, addrs, ports, rates, tx_size, rx_size, port,
                  layering, disk)


def write_matrix(path, tokens, cell_for, tx_size, rx_size, port,
                 extra_comment="", disk="off"):
    """Write a matrix CSV with the run config in its header comment."""
    names = [parse_token(t)[0] for t in tokens]
    out = sys.stdout if path == "-" else open(path, "w", newline="")
    try:
        out.write("# mx matrix v%s -- rows send, columns receive, cells are packets/sec\n"
                  % VERSION.split(".")[0])
        # disk= rides the same line as the sizes: it is the same kind of
        # fact, about what every request and reply is, and editing it by
        # hand is how a run is switched between the network alone and the
        # network with a disk at each end.
        out.write("# tx_size=%d rx_size=%d port=%d%s\n"
                  % (tx_size, rx_size, port,
                     "" if disk == "off" else " disk=%s" % disk))
        out.write("# every request of %d bytes is answered with a reply of %d bytes\n"
                  % (tx_size, rx_size))
        if disk != "off":
            out.write("# %s\n" % DISK_SENTENCE[disk])
        if extra_comment:
            out.write(extra_comment)
        w = csv.writer(out)
        w.writerow(["src\\dst"] + tokens)
        for si, stok in enumerate(tokens):
            w.writerow([stok] + [cell_for(si, di) for di in range(len(names))])
    finally:
        if out is not sys.stdout:
            out.close()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def die(msg, code=2):
    """Exit with a usage-style status (2), as argparse does -- so a bad
    matrix is never mistaken for a run that merely found problems (1)."""
    sys.stderr.write("mx: %s\n" % msg)
    sys.stderr.flush()
    raise SystemExit(code)


def log(msg):
    sys.stdout.write("%s\n" % msg)
    sys.stdout.flush()


def fmt_pps(pps):
    if pps == float("inf"):
        return "max"
    if pps >= 1e6:
        return "%.3f Mpps" % (pps / 1e6)
    if pps >= 1e3:
        return "%.1f kpps" % (pps / 1e3)
    if 0 < pps < 1:
        # A slow flow is a rate, not "0 pps" (MX-021).
        return "%.3g pps" % pps
    return "%.0f pps" % pps


def fmt_gbps(bps):
    if bps >= 1e9:
        return "%.2f Gbps" % (bps / 1e9)
    if bps >= 1e6:
        return "%.1f Mbps" % (bps / 1e6)
    return "%.0f kbps" % (bps / 1e3)


def fmt_secs(s):
    """'90' -> '1m30s', '7500' -> '2h05m': durations for humans."""
    s = int(round(s))
    if s < 60:
        return "%ds" % s
    if s < 3600:
        return "%dm%02ds" % (s // 60, s % 60)
    return "%dh%02dm" % (s // 3600, s % 3600 // 60)


def fmt_us(us):
    if us is None:
        return "-"
    if us >= 1e6:
        return "%.2fs" % (us / 1e6)
    if us >= 1000:
        return "%.1fms" % (us / 1000.0)
    return "%.0fus" % us


def pct(part, whole):
    return (part / whole * 100.0) if whole else 0.0


def fmt_bytes_rate(bps):
    """Bytes/sec for humans, in the decimal units disks are quoted in."""
    if bps >= 1e9:
        return "%.2f GB/s" % (bps / 1e9)
    if bps >= 1e6:
        return "%.1f MB/s" % (bps / 1e6)
    return "%.0f kB/s" % (bps / 1e3)


def plural(n, word, many=None):
    """'1 host', '2 hosts': a count and its noun, which agree (MX-025)."""
    return "%d %s" % (n, word if n == 1 else (many or word + "s"))


def fmt_count(n):
    """An operation rate: '850', '12.3k', '1.20M'."""
    if n >= 1e6:
        return "%.2fM" % (n / 1e6)
    if n >= 1e3:
        return "%.1fk" % (n / 1e3)
    return "%.0f" % n


def fmt_size(nbytes):
    """A file size, in the binary units `--disk-size` takes."""
    for unit, shift in (("TiB", 40), ("GiB", 30), ("MiB", 20), ("KiB", 10)):
        if nbytes >= 1 << shift:
            return "%.1f %s" % (nbytes / float(1 << shift), unit)
    return "%d bytes" % nbytes


def resolve_disk_size(spec):
    """--disk-size: '1G', '512M', '4096K' or plain bytes, binary units.
    Rounded down to whole blocks, because O_DIRECT reads whole blocks."""
    text = str(spec).strip().upper()
    for suffix in ("IB", "B"):
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[:-len(suffix)]
            break
    shift = {"K": 10, "M": 20, "G": 30, "T": 40}.get(text[-1:], 0)
    if shift:
        text = text[:-1]
    try:
        size = int(float(text) * (1 << shift))
    except ValueError:
        die("--disk-size wants a size like 1G, 512M or 4096K (got %r)" % spec)
    size -= size % DISK_BLOCK
    if size < MIN_DISK_SIZE:
        die("--disk-size must be at least %s (got %r): reads and writes land "
            "at random offsets, and a file that small is one the disk's own "
            "cache holds whole" % (fmt_size(MIN_DISK_SIZE), spec))
    return size


def disk_span(size):
    """Bytes the disk moves for a packet of `size`: the payload after the
    header, rounded up to whole blocks -- O_DIRECT cannot move less. A
    header-only packet carries nothing, so it costs no I/O at all."""
    payload = size - HDR_SIZE
    if payload <= 0:
        return 0
    return -(-payload // DISK_BLOCK) * DISK_BLOCK


def disk_load(m, out_pps, in_pps):
    """What one host's disk is asked for, from its request rates in each
    direction: (read ops/s, read bytes/s, write ops/s, write bytes/s).

    `out_pps` is requests this host sends (and replies it gets back);
    `in_pps` is requests it receives (and replies it owes).
    """
    rd_ops = rd_b = wr_ops = wr_b = 0.0
    req, rep = disk_span(m.tx_size), disk_span(m.rx_size)
    if m.disk_requests and req:
        rd_ops += out_pps               # requester reads what it sends
        rd_b += out_pps * req
        wr_ops += in_pps                # responder writes what arrives
        wr_b += in_pps * req
    if m.disk_replies and rep:
        rd_ops += in_pps                # responder reads what it answers
        rd_b += in_pps * rep
        wr_ops += out_pps               # requester writes what comes back
        wr_b += out_pps * rep
    return rd_ops, rd_b, wr_ops, wr_b


def wire_bps(pps, size):
    """Bits/sec on the wire, framing included -- what a NIC actually sees."""
    return pps * (size + WIRE_OVERHEAD) * 8.0


def payload_bps(pps, size):
    return pps * size * 8.0


def check_bind_matches_matrix(matrix, me, bind_ip, iface):
    """--bind pins this agent's listeners to one address; the matrix says
    where the peers will send. If those disagree, every request arrives
    at an address nobody is listening on, and the run reports 100% loss
    that has nothing to do with the network -- so refuse to start.

    `mx start --bind` avoids this by resolving the bind pattern on every
    host and retargeting the deployed matrix at those addresses (the same
    scheme iperf-orchestrator uses for its conn_ip); this check is the
    safety net for hand-run agents.
    """
    addr = matrix.addrs[me]
    try:
        resolved = socket.getaddrinfo(addr, None, socket.AF_INET,
                                      socket.SOCK_DGRAM)[0][4][0]
    except OSError:
        return       # can't resolve here; let the run speak for itself
    if resolved != bind_ip:
        die("--bind resolves to %s (%s), but the matrix tells peers to "
            "reach %r at %s. Requests would arrive at an address this "
            "agent is not listening on: 100%% loss, guaranteed, before "
            "the network is even involved. Either start via `mx start "
            "--bind ...` (which rewrites the deployed matrix to each "
            "host's %s address), rebuild servers.txt from the %s-side "
            "addresses, or drop --bind." % (bind_ip, iface, me, resolved,
                                            iface, iface))


PORT_HELD = 4          # what `agent --check-port` exits with: port taken
PORT_WAIT = 3.0        # seconds it gives a holder on its way out to let go


def _port_held(bind_ip, port, wait=0.0):
    """Is this UDP port in use here, still, after `wait` seconds?

    Asked of the kernel, by binding the address the workers will bind but
    without SO_REUSEPORT: that fails while any socket holds the port, a
    shared one included, whoever owns it. The workers' own bind cannot
    tell: with SO_REUSEPORT it succeeds beside another run's (MX-030). The
    wait is for a holder that is on its way out. Any other error is not
    this question's, and is left for the workers to report."""
    deadline = time.monotonic() + wait
    while True:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind((bind_ip, port))
            return False
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                return False
        finally:
            s.close()
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.2)


def _refuse_held_port(bind_ip, port, wait=0.0):
    if _port_held(bind_ip, port, wait):
        die("UDP port %d is already in use on this host, by another mx run "
            "or another program. Two runs on one port split each other's "
            "packets, and both report wrong figures. Stop the other one, or "
            "give this run its own port: `mx gen --port N`, or in the "
            "matrix, port= in the header (or :port after this host's "
            "address)" % port, code=PORT_HELD)


def resolve_bind(spec):
    """--bind SPEC, iperf-orchestrator semantics: substring-match the spec
    against `ip -o -4 addr show`, so an interface name or an address both
    work. Returns (iface, ip)."""
    try:
        out = subprocess.check_output(["ip", "-o", "-4", "addr", "show"],
                                      stderr=subprocess.DEVNULL).decode()
    except (OSError, subprocess.CalledProcessError):
        die("--bind %r: `ip -o -4 addr show` failed; is iproute2 installed?" % spec)
    for line in out.splitlines():
        if spec in line:
            parts = line.split()
            if len(parts) >= 4:
                return parts[1], parts[3].split("/")[0]
    die("--bind %r: no interface matched" % spec)


# ---------------------------------------------------------------------------
# Round-trip time histogram
#
# Quarter-octave buckets from 1us: constant memory, no sorting, and
# percentiles land within ~20% of the true value -- plenty to tell 200us
# from 8ms, which is the question latency is being asked here.
# ---------------------------------------------------------------------------

RTT_OCTAVES = 32
RTT_NBUCKETS = RTT_OCTAVES * 4


def rtt_bucket(us):
    if us < 4:
        return max(0, int(us))
    octave = us.bit_length() - 1
    frac = (us >> (octave - 2)) & 3
    return min(RTT_NBUCKETS - 1, octave * 4 + frac)


def rtt_bucket_us(i):
    """Upper edge of bucket i, in microseconds."""
    octave, frac = divmod(i, 4)
    return (1 << octave) * (1.0 + (frac + 1) / 4.0)


def rtt_percentile(hist, q):
    total = sum(hist)
    if not total:
        return None
    want = total * q
    seen = 0
    for i, n in enumerate(hist):
        seen += n
        if seen >= want:
            return rtt_bucket_us(i)
    return rtt_bucket_us(len(hist) - 1)


# ---------------------------------------------------------------------------
# CPU sampling (Linux; silently unavailable elsewhere)
# ---------------------------------------------------------------------------

def read_cpu():
    """[(total, busy)] jiffies: index 0 is the whole box, then per core."""
    try:
        with open("/proc/stat") as f:
            lines = f.readlines()
    except OSError:
        return None
    out = []
    for line in lines:
        if not line.startswith("cpu"):
            break
        parts = line.split()
        vals = [int(v) for v in parts[1:11]]
        total = sum(vals)
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        out.append((total, total - idle))
    return out or None


def cpu_delta(prev, cur):
    """(overall busy %, busiest single core %) between two read_cpu()s."""
    if not prev or not cur:
        return None, None
    def _pct(a, b):
        dt = b[0] - a[0]
        return (b[1] - a[1]) * 100.0 / dt if dt > 0 else 0.0
    overall = _pct(prev[0], cur[0])
    cores = [_pct(a, b) for a, b in zip(prev[1:], cur[1:])]
    return overall, (max(cores) if cores else overall)


try:
    _CLK_TCK = os.sysconf("SC_CLK_TCK") or 100
except (ValueError, OSError, AttributeError):
    _CLK_TCK = 100


def read_self_cpu():
    """This agent's own CPU time in seconds (user + system).

    The box-wide number does not answer the question that matters here:
    one agent is one Python process, so the GIL caps it near 100% of a
    single core no matter how many cores the box has. When this reads
    ~100% the agent is the bottleneck, not the fabric.
    """
    try:
        with open("/proc/self/stat") as f:
            fields = f.read().rsplit(") ", 1)[-1].split()
        # After the comm field: state is [0], so utime/stime are [11]/[12].
        return (int(fields[11]) + int(fields[12])) / float(_CLK_TCK)
    except (OSError, IndexError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Disk: the file a --disk run reads its payloads from and writes them to
#
# One file per host, prepared once and reused by later runs: real bytes,
# never a sparse file (a hole reads back as zeros without touching the
# disk), and incompressible, so a compressing filesystem cannot shrink the
# reads to nothing. Every 4 KiB block also carries its own index, so a
# deduplicating one finds no two blocks alike.
#
# Reads and writes land at random block-aligned offsets with O_DIRECT, so
# the page cache cannot absorb them: every one is a real request to the
# device. Where a filesystem refuses O_DIRECT (older tmpfs, some FUSE and
# network filesystems) the agent falls back to buffered I/O and drops each
# block from the page cache once it is done with it -- and says so in its
# log, as it does when the file is on a filesystem that is really memory.
#
# The data is not checked and not meant to be: what lands on disk is
# whatever the packet carried. The point is that the disk did the work.
# ---------------------------------------------------------------------------

def _disk_cache_drop(fd, offset=0, length=0):
    """Ask the kernel to forget these pages (and start writing back any that
    are dirty). Silently a no-op where posix_fadvise does not exist."""
    advise = getattr(os, "posix_fadvise", None)
    if advise is None:
        return False
    try:
        advise(fd, offset, length, os.POSIX_FADV_DONTNEED)
        return True
    except OSError:
        return False


def disk_prepare(path, size):
    """Make `path` a `size`-byte file of real, incompressible data, unless it
    already is one. Returns True if it wrote the file, False if it reused it.

    Written under a temporary name and renamed into place, so a run that is
    interrupted never leaves behind a short file that a later one trusts.
    """
    try:
        st = os.stat(path)
        # Allocated, not merely sized: a truncated (sparse) file of the
        # right length would read back holes, which cost the disk nothing.
        blocks = getattr(st, "st_blocks", None)
        if st.st_size == size and (blocks is None or blocks * 512 >= size // 2):
            log("disk: reusing %s (%s, already prepared)" % (path, fmt_size(size)))
            return False
    except OSError:
        st = None
    where = os.path.dirname(os.path.abspath(path))
    os.makedirs(where, exist_ok=True)
    try:
        vfs = os.statvfs(where)
        free = vfs.f_bavail * vfs.f_frsize + (st.st_size if st else 0)
        # Leave a twentieth of what was free, so a file that fits never
        # fills the filesystem it lands on. In proportion, not a flat
        # amount: a container's 64 MiB /dev/shm must still take a 1 MiB file.
        if size > free * 0.95:
            die("disk: %s needs %s, and leaving 5%% spare that is more than "
                "the %s free on %s -- lower --disk-size, or point "
                "--remote-dir at a bigger disk"
                % (path, fmt_size(size), fmt_size(max(0, free)), where))
    except (OSError, AttributeError):
        pass

    tmp = "%s.%d.tmp" % (path, os.getpid())
    began = time.monotonic()
    chunk = bytearray(os.urandom(1 << 20))
    per_chunk = len(chunk) // DISK_BLOCK
    view = memoryview(chunk)
    try:
        with open(tmp, "wb") as f:
            written = block = 0
            while written < size:
                for i in range(per_chunk):
                    struct.pack_into("!Q", chunk, i * DISK_BLOCK, block + i)
                block += per_chunk
                n = min(len(chunk), size - written)
                f.write(view[:n])
                written += n
            f.flush()
            os.fsync(f.fileno())
            # Written through the page cache, so evict it: the run's first
            # reads should find the disk, not the memory the prep left warm.
            _disk_cache_drop(f.fileno())
        os.rename(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    took = max(time.monotonic() - began, 1e-3)
    log("disk: wrote %s to %s in %.1fs (%s sequential); later runs reuse it"
        % (fmt_size(size), path, took, fmt_bytes_rate(size / took)))
    return True


# Filesystems that keep their files in memory: O_DIRECT may well work on
# them (tmpfs takes it on recent kernels), and there is still no disk.
MEMORY_FILESYSTEMS = ("tmpfs", "ramfs", "devtmpfs", "hugetlbfs")


def disk_fs_type(path):
    """The type of the filesystem holding `path` ('ext4', 'tmpfs', ...),
    from the longest matching mount point, or None where /proc is absent."""
    try:
        with open("/proc/self/mounts") as f:
            mounts = [line.split() for line in f]
    except OSError:
        return None
    real = os.path.realpath(path)
    best, kind = "", None
    for fields in mounts:
        if len(fields) < 3:
            continue
        point = fields[1].replace("\\040", " ")
        inside = real == point or real.startswith(point.rstrip("/") + "/")
        if inside and len(point) >= len(best):
            best, kind = point, fields[2]
    return kind


def disk_probe(path):
    """Can this file be read and written with O_DIRECT? Returns
    (True, "") or (False, the reason in words).

    Opening is not enough to know: some filesystems accept the flag and
    refuse the first I/O, so one block is read and written back."""
    flag = getattr(os, "O_DIRECT", 0)
    if not flag:
        return False, "O_DIRECT does not exist on this platform"
    buf = mmap.mmap(-1, DISK_BLOCK)
    try:
        try:
            fd = os.open(path, os.O_RDWR | flag)
        except OSError as exc:
            return False, "this filesystem refuses O_DIRECT (%s)" % exc.strerror
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.readv(fd, [buf])
            os.pwrite(fd, buf, 0)
        except OSError as exc:
            return False, "O_DIRECT I/O failed here (%s)" % exc.strerror
        finally:
            os.close(fd)
    finally:
        buf.close()
    return True, ""


class DiskIO(object):
    """One worker's handle on the disk file: payload-sized reads and writes
    at random block-aligned offsets, every one of them timed.

    Opened in the worker, after the fork, so no two workers share a file
    offset (reads seek then read) or a buffer. Counters are plain integers
    for the same reason the flows' are: one process owns them.
    """

    def __init__(self, path, size, direct):
        self.path = path
        self.size = size
        self.blocks = size // DISK_BLOCK
        self.direct = False
        self.evict = False
        self.fd = None
        self.rd_ops = self.rd_bytes = 0
        self.wr_ops = self.wr_bytes = 0
        self.rd_time = self.wr_time = 0.0
        self.rd_hist = [0] * RTT_NBUCKETS
        self.wr_hist = [0] * RTT_NBUCKETS
        self.errors = 0
        self.first_error = None
        self._rng = random.Random()
        # Test hook, like MX_SSH: a fixed latency added to every operation,
        # so the suite can stand in for a slow disk on any runner. Slept,
        # which releases the GIL exactly as a blocking disk call does.
        self._delay = float(os.environ.get("MX_TEST_DISK_DELAY") or 0)
        # Anonymous mappings are page-aligned, which is what O_DIRECT wants
        # of the memory as well as of the offsets and lengths.
        span = disk_span(MAX_SIZE)
        self._rbuf = mmap.mmap(-1, span)
        self._wbuf = mmap.mmap(-1, span)
        self._rview = memoryview(self._rbuf)
        self._wview = memoryview(self._wbuf)
        self._open(direct)

    def _open(self, direct):
        if direct:
            try:
                self.fd = os.open(self.path, os.O_RDWR | os.O_DIRECT)
                self.direct = True
                return
            except (OSError, AttributeError):
                pass
        self.fd = os.open(self.path, os.O_RDWR)
        advise = getattr(os, "posix_fadvise", None)
        if advise is not None:
            try:
                # No readahead: a random read should fetch its own block,
                # not warm the cache for blocks nobody asked for.
                advise(self.fd, 0, 0, os.POSIX_FADV_RANDOM)
                self.evict = True
            except OSError:
                pass

    def mode(self):
        if self.direct:
            return "O_DIRECT"
        if self.evict:
            return "buffered, each block dropped from the page cache after use"
        return "buffered (the page cache may absorb some of it)"

    def _offset(self, span):
        return int(self._rng.random() * (self.blocks - span // DISK_BLOCK + 1)) \
            * DISK_BLOCK

    def _failed(self, exc):
        self.errors += 1
        if self.first_error is None:
            self.first_error = str(exc)

    def read(self, n):
        """`n` bytes of payload from a random block, or None if the read
        failed (the packet then goes out with zeros, and the error is
        counted rather than stopping the network test)."""
        span = -(-n // DISK_BLOCK) * DISK_BLOCK if self.direct else n
        off = self._offset(-(-n // DISK_BLOCK) * DISK_BLOCK)
        began = time.monotonic()
        try:
            if self.direct:
                if _preadv is not None:
                    _preadv(self.fd, [self._rview[:span]], off)
                else:
                    os.lseek(self.fd, off, os.SEEK_SET)
                    os.readv(self.fd, [self._rview[:span]])
                data = self._rview[:n]
            else:
                data = os.pread(self.fd, n, off)
                if self.evict:
                    _disk_cache_drop(self.fd, off, n)
        except OSError as exc:
            self._failed(exc)
            return None
        if self._delay:
            time.sleep(self._delay)
        took = time.monotonic() - began
        self.rd_ops += 1
        self.rd_bytes += span
        self.rd_time += took
        self.rd_hist[rtt_bucket(int(took * 1e6))] += 1
        return data

    def write(self, packet):
        """Write a packet's payload (everything after the header) to a
        random block. Returns False if the write failed."""
        n = len(packet) - HDR_SIZE
        if n <= 0:
            return True
        span = -(-n // DISK_BLOCK) * DISK_BLOCK
        off = self._offset(span)
        began = time.monotonic()
        try:
            if self.direct:
                # Through the aligned buffer: a received packet's own memory
                # is wherever the allocator put it. The block's tail past
                # the payload is whatever the last write left there.
                self._wview[:n] = memoryview(packet)[HDR_SIZE:]
                os.pwrite(self.fd, self._wview[:span], off)
            else:
                span = n
                os.pwrite(self.fd, memoryview(packet)[HDR_SIZE:], off)
                if self.evict:
                    # Dirty pages are not dropped, but this starts their
                    # writeback now rather than whenever the kernel gets to it.
                    _disk_cache_drop(self.fd, off, n)
        except OSError as exc:
            self._failed(exc)
            return False
        if self._delay:
            time.sleep(self._delay)
        took = time.monotonic() - began
        self.wr_ops += 1
        self.wr_bytes += span
        self.wr_time += took
        self.wr_hist[rtt_bucket(int(took * 1e6))] += 1
        return True

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        try:
            for v in (self._rview, self._wview):
                v.release()
            for b in (self._rbuf, self._wbuf):
                b.close()
        except (BufferError, ValueError):
            pass            # a view still alive; the process is ending anyway


_JobQueue = getattr(_queue_module, "SimpleQueue", Queue)
# One syscall where there are two otherwise (3.7+): a direct read is a seek
# then a read, and each syscall is a GIL round trip for an I/O thread.
_preadv = getattr(os, "preadv", None)


def _owned(data):
    """A payload the I/O thread can let go of: a direct read returns a view
    of the thread's own buffer, which its next read overwrites."""
    return bytes(data) if isinstance(data, memoryview) else data


class DiskPool(object):
    """--disk-depth N: N I/O threads per worker, so one worker keeps N disk
    operations in flight instead of one.

    Only the disk work leaves the event loop. A thread takes a job, does its
    I/O with its own DiskIO -- its own file handle, buffers and counters, so
    nothing is shared between threads but the two queues -- and hands the
    result back. The loop then does whatever the job was for, exactly as it
    would have inline: sends a request whose payload is now read, answers a
    request that is now on disk. So every socket and every network counter
    stays the loop's alone, and the order of events a round trip measures
    is unchanged.

    A byte down a pipe the loop's selector watches wakes it the moment a job
    completes, so a reply is never held back by an idle wait. Disk syscalls
    release the GIL, which is what lets the threads' waits overlap; the
    Python around each one is a few microseconds.

    The queue is bounded: past `limit` jobs outstanding the loop stops
    taking on disk work, so requests wait in their socket buffers and paced
    flows fall behind -- the same honest backpressure as the inline path,
    never an unbounded backlog in memory.
    """

    def __init__(self, path, size, direct, depth):
        self.depth = depth
        self.ios = [DiskIO(path, size, direct) for _ in range(depth)]
        # Every thread busy and one more round waiting: enough that a
        # thread never idles between jobs, short enough that what waits is
        # in the kernel's socket buffers, where it is visible as loss.
        self.limit = 2 * depth
        self.pending = 0            # submitted, not yet collected (loop only)
        # The C queue where there is one (3.7+): the pure-Python Queue's
        # locking is a measurable share of what each hand-off costs.
        self._jobs = _JobQueue()
        self._done = collections.deque()
        self.wake_fd, self._wake_w = os.pipe()
        os.set_blocking(self.wake_fd, False)
        os.set_blocking(self._wake_w, False)
        self._threads = [threading.Thread(target=self._run, args=(io,),
                                          name="mx-disk-%d" % i, daemon=True)
                         for i, io in enumerate(self.ios)]
        for t in self._threads:
            t.start()

    def room(self):
        return self.pending < self.limit

    def submit(self, job):
        """Queue one job. Jobs are tuples:
        ("req", flow, n)              read a request's n-byte payload
        ("srv", data, n, ctx)         write `data` if given, then read n bytes
                                      if n, for the reply described by ctx
        ("wr", data)                  write a packet's payload
        """
        self.pending += 1
        self._jobs.put(job)

    def _run(self, io):
        while True:
            job = self._jobs.get()
            if job is None:
                return
            kind = job[0]
            if kind == "req":
                done = (kind, job[1], _owned(io.read(job[2])))
            elif kind == "srv":
                if job[1] is not None:
                    io.write(job[1])
                done = (kind, _owned(io.read(job[2])) if job[2] else None,
                        job[3])
            else:
                io.write(job[1])
                done = (kind,)
            self._done.append(done)
            try:
                os.write(self._wake_w, b"\0")
            except OSError:
                pass            # pipe full: the loop has wake-ups waiting

    def completions(self):
        """Every job finished since the last call. The pipe is drained
        before the deque, so a job finished after this returns has written
        its own wake-up byte."""
        try:
            while os.read(self.wake_fd, 4096):
                pass
        except OSError:
            pass
        out = []
        pop = self._done.popleft
        while True:
            try:
                out.append(pop())
            except IndexError:
                break
        self.pending -= len(out)
        return out

    def close(self):
        for _ in self._threads:
            self._jobs.put(None)
        for t in self._threads:
            t.join(timeout=2)
        for fd in (self.wake_fd, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        for io in self.ios:
            io.close()


# ---------------------------------------------------------------------------
# Agent: worker processes
#
# Packet rate here is CPU work, and CPU work in Python means one process
# is one GIL. Threads do not merely fail to help -- measured on a 4-core
# box, the same send loop runs at 300k pps in one thread, 199k across two
# threads, and 57k across four, because the threads convoy on the GIL.
# The same work in separate processes scales nearly linearly: 1.09M pps
# across four.
#
# So the agent is P worker *processes*, and each worker is a single
# thread driving one event loop over all of its sockets. No locks, no
# thread hand-offs, nothing shared in the packet path. Workers split the
# send flows between them and each opens its own SO_REUSEPORT responder
# socket, so the kernel spreads inbound requests across them too; a peer's
# packets always hash to one worker, which keeps the per-peer counters
# consistent. Every interval each worker ships its finished numbers to
# the parent, which is the only process that writes the report.
# ---------------------------------------------------------------------------

MAX_DRAIN = 1024        # packets read from one socket per poll
MAX_SEND_BATCH = 512    # packets sent for one flow per poll


class Flow(object):
    """One client flow: this host -> one peer, request out, reply back.

    Owned start to finish by a single worker process, so the counters are
    plain integers with no synchronization anywhere.
    """

    def __init__(self, peer, addr, port, target_pps, stream=0, layer=None):
        self.peer = peer
        self.stream = stream
        self.layer = layer      # which layer this flow belongs to, if any
        # A drained flow stops sending but stays open one more interval so
        # replies still in flight are counted, not booked as loss against
        # the layer that just ended.
        self.draining = False
        # Counters are kept per stream but reported per peer, so the key
        # has to carry the stream and the label must not. It carries the
        # layer too: --equal-layers lets the padded layer share a pair
        # with layer 0, so at the cycle wrap a draining flow and a new
        # active flow to the SAME peer overlap for one interval -- with
        # one key they would read each other's delta baselines.
        self.key = "%s#%d@%s" % (peer, stream,
                                 "-" if layer is None else layer)
        self.addr = addr
        self.port = port
        self.target_pps = target_pps
        self.paced = target_pps != float("inf")
        # The bucket holds 5ms of traffic: enough to amortize the poll
        # cadence, too little for a stall to earn a catch-up burst.
        self.burst_cap = max(2.0, target_pps * 0.005) if self.paced else 0.0
        self.tokens = 0.0
        self.last = 0.0
        self.seq = 0
        self.sock = None
        self.dest = None
        self.tx_pkts = 0
        self.tx_bytes = 0
        self.rx_pkts = 0
        self.rx_bytes = 0
        self.errors = 0
        self.rtt_sum = 0
        self.rtt_n = 0
        self.rtt_max = 0
        self.rtt_hist = [0] * RTT_NBUCKETS

    def open(self, sndbuf, bind_ip):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if sndbuf:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, sndbuf)
            except OSError:
                pass
        if bind_ip:
            sock.bind((bind_ip, 0))
        # Resolve once: a hostname in sendto() would mean a resolver call
        # per packet. Deliberately not connected -- a multi-homed peer
        # answers from whichever local address its route picks, and a
        # connected socket would discard those replies as coming from the
        # wrong peer. This socket carries one flow, so accepting whatever
        # arrives on it is right.
        self.dest = socket.getaddrinfo(self.addr, self.port, socket.AF_INET,
                                       socket.SOCK_DGRAM)[0][4]
        sock.setblocking(False)
        self.sock = sock
        return sock


DEFAULT_RCVBUF = 8 * 1024 * 1024


def socket_buffers(rcvbuf, sndbuf):
    """What the kernel grants a socket asked for `rcvbuf` (0: the agent's
    8 MiB) and `sndbuf` (0: nothing asked), read back from a socket set up
    as the agent's are: [(name, asked or None, granted, sysctl)] (MX-023).

    Linux reports twice what it grants -- the other half is its own
    bookkeeping -- so the figure is halved there to compare with the ask.
    A host whose net.core.rmem_max is below the ask silently gets less, and
    a burst bigger than what it got is dropped with nothing else saying so.
    """
    out = []
    linux = sys.platform.startswith("linux")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for name, opt, asked, sysctl in (
                ("receive", socket.SO_RCVBUF, rcvbuf or DEFAULT_RCVBUF,
                 "net.core.rmem_max"),
                ("send", socket.SO_SNDBUF, sndbuf or None,
                 "net.core.wmem_max")):
            if asked:
                try:
                    sock.setsockopt(socket.SOL_SOCKET, opt, asked)
                except OSError:
                    pass
            got = sock.getsockopt(socket.SOL_SOCKET, opt)
            out.append((name, asked, got // 2 if linux else got, sysctl))
    finally:
        sock.close()
    return out


def socket_buffer_note(buffers):
    """The agent's log line for `socket_buffers`, and whether any buffer is
    short of what was asked: (line, short)."""
    parts, short = [], []
    for name, asked, got, sysctl in buffers:
        if asked and got < asked:
            parts.append("%s %s of the %s asked" % (name, fmt_size(got),
                                                    fmt_size(asked)))
            short.append((sysctl, asked))
        else:
            parts.append("%s %s%s" % (name, fmt_size(got),
                                      "" if asked else " (the kernel's default)"))
    line = "socket buffers: " + ", ".join(parts)
    if short:
        line = ("WARNING: " + line + " -- capped by %s, so a burst bigger "
                "than the buffer is dropped before mx sees it. Raise the cap: "
                "sysctl -w %s"
                % (" and ".join(s for s, _a in short),
                   " ".join("%s=%d" % (s, a) for s, a in short)))
    return line, bool(short)


class WorkerStats(object):
    """What one worker hands the parent at the end of an interval."""

    def __init__(self, wid, ts, flows, srv, cpu_pct, disk=None):
        self.wid = wid
        self.ts = ts
        self.flows = flows      # list of per-flow dicts
        self.srv = srv          # list of per-peer server dicts
        self.cpu_pct = cpu_pct  # this worker's CPU, as a share of one core
        self.disk = disk        # this worker's disk work, or None (no --disk)


class WorkerView(object):
    """The slice of the matrix a worker needs. The full Matrix carries the
    whole rates dict -- ~N^2 cells, tens of MB at 1000 hosts -- and every
    worker would inherit a pickled copy of it. This is the part they read.
    """

    def __init__(self, matrix, me):
        self.hosts = matrix.hosts
        self.my_index = matrix.index[me]
        self.my_port = matrix.ports[me]
        self.tx_size = matrix.tx_size
        self.rx_size = matrix.rx_size


def _worker(wid, view, me, cfg, flow_specs, stop, queue):
    """One worker process: send its share of the flows, answer requests
    on its own listening socket, and report every interval."""
    try:
        _worker_loop(wid, view, me, cfg, flow_specs, stop, queue)
    except KeyboardInterrupt:
        pass
    except Exception as exc:                      # noqa: BLE001
        sys.stderr.write("mx agent: worker %d died: %s\n" % (wid, exc))
        sys.stderr.flush()


def _worker_loop(wid, view, me, cfg, flow_specs, stop, queue):
    import selectors

    my_index = view.my_index
    tx_size, rx_size = view.tx_size, view.rx_size
    pad = pad_for(tx_size)
    pack, unpack = HDR.pack, HDR.unpack_from
    monotonic = time.monotonic

    # Disk in the loop. Four independent jobs, by which end of which payload
    # this worker is on; a header-only packet has no payload and costs none.
    # At --disk-depth 1 the I/O is done inline, between packets; deeper, a
    # pool of I/O threads keeps that many in flight and the loop picks up
    # the results as they finish.
    disk = pool = None
    disk_ios, depth = [], 1
    req_read = req_write = rep_read = rep_write = False
    dcfg = cfg.get("disk")
    if dcfg:
        depth = dcfg.get("depth", 1)
        if depth > 1:
            pool = DiskPool(dcfg["path"], dcfg["size"], dcfg["direct"], depth)
            disk_ios = pool.ios
        else:
            disk = DiskIO(dcfg["path"], dcfg["size"], dcfg["direct"])
            disk_ios = [disk]
        if dcfg["direct"] and not disk_ios[0].direct:
            sys.stderr.write("mx agent: worker %d could not open %s with "
                             "O_DIRECT; it is using %s\n"
                             % (wid, dcfg["path"], disk_ios[0].mode()))
            sys.stderr.flush()
        req_read = req_write = dcfg["requests"] and tx_size > HDR_SIZE
        rep_read = rep_write = dcfg["replies"]
    req_payload = tx_size - HDR_SIZE
    disk_read = disk.read if disk else None
    disk_write = disk.write if disk else None
    slice_end = 0.0

    sel = selectors.DefaultSelector()
    if pool is not None:
        sel.register(pool.wake_fd, selectors.EVENT_READ, pool)

    def build_flows(specs, layer):
        built = []
        for peer, addr, port, pps, stream in specs:
            fl = Flow(peer, addr, port, pps, stream, layer)
            try:
                sel.register(fl.open(cfg["sndbuf"], cfg["bind_ip"]),
                             selectors.EVENT_READ, fl)
            except OSError as exc:
                sys.stderr.write("mx agent: worker %d cannot reach %s (%s:%d): %s\n"
                                 % (wid, peer, addr, port, exc))
                sys.stderr.flush()
                continue
            fl.last = monotonic()
            built.append(fl)
        return built

    # Layered runs switch on the wall clock, each host on its own: the
    # responder answers whatever arrives whoever sends it, so no host
    # needs to agree with any other about when to switch -- skew only
    # costs a blurred boundary interval. The small bias absorbs a tick
    # that fires a few ms before the boundary it was aligned to.
    nlayers = cfg.get("nlayers", 1)
    dwell = cfg.get("dwell", 0.0)
    layered = nlayers > 1

    def wall_layer():
        return int((time.time() + 0.01) // dwell) % nlayers

    if layered:
        layer = wall_layer()
        flows = build_flows(flow_specs[layer], layer)
    else:
        layer = None
        flows = build_flows(flow_specs, None)
    draining = []      # (close_after, [flows]) -- oldest first

    # Responder. Every worker binds the same port with SO_REUSEPORT so the
    # kernel fans inbound requests across them.
    # [requests in, their bytes, replies out, their bytes, failed replies]
    srv_counts = [[0, 0, 0, 0, 0] for _ in range(len(view.hosts) + 1)]
    first_send_error = []

    def send_failed(exc):
        # The kernel refused a send: counted in the report's send_errors;
        # the first one's reason is logged, where `mx logs` shows it.
        if not first_send_error:
            first_send_error.append(str(exc))
            sys.stderr.write("mx agent: worker %d: a send failed (%s); each "
                             "one is counted in the report's send_errors\n"
                             % (wid, exc))
            sys.stderr.flush()
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    reuseport = getattr(socket, "SO_REUSEPORT", None)
    if reuseport is not None:
        try:
            srv.setsockopt(socket.SOL_SOCKET, reuseport, 1)
        except OSError:
            pass
    try:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF,
                       cfg["rcvbuf"] or DEFAULT_RCVBUF)
    except OSError:
        pass
    try:
        srv.bind((cfg["bind_ip"], view.my_port))
        srv.setblocking(False)
        sel.register(srv, selectors.EVENT_READ, None)
    except OSError as exc:
        # Without SO_REUSEPORT only the first worker gets the port; the
        # rest stay senders, which still works, just with one responder.
        sys.stderr.write("mx agent: worker %d not listening on %s:%d (%s)\n"
                         % (wid, cfg["bind_ip"] or "0.0.0.0", view.my_port, exc))
        sys.stderr.flush()
        srv.close()
        srv = None

    pads = {}
    prev = {}
    prev_cpu = read_self_cpu()
    interval = cfg["interval"]

    def finish_disk_jobs():
        """--disk-depth > 1: do what each finished disk job was for, as the
        inline path would have done it the moment its I/O returned."""
        for done in pool.completions():
            kind = done[0]
            if kind == "req":
                fl, body = done[1], done[2]
                # A flow whose layer ended while its payload was being read
                # sends nothing more; the read still counts as disk work.
                if fl.draining or fl.sock.fileno() < 0:
                    continue
                fl.seq += 1
                # Stamped as it leaves, after its payload was read.
                try:
                    fl.sock.sendto(pack(MAGIC, KIND_REQ, 0, my_index, tx_size,
                                        rx_size, fl.seq,
                                        int(monotonic() * 1e6))
                                   + (pad if body is None else body), fl.dest)
                except OSError as exc:
                    fl.errors += 1
                    send_failed(exc)
                    continue
                fl.tx_pkts += 1
                fl.tx_bytes += tx_size
            elif kind == "srv":
                body, (sock, peer, row, rsize, sq, ts) = done[1], done[2]
                if body is None:
                    body = pads.get(rsize)
                    if body is None:
                        body = pads[rsize] = pad_for(rsize)
                try:
                    sock.sendto(pack(MAGIC, KIND_REP, 0, my_index, rsize, 0,
                                     sq, ts) + body, peer)
                except OSError as exc:
                    row[4] += 1
                    send_failed(exc)
                    continue
                row[2] += 1
                row[3] += rsize

    def next_tick(now):
        """When to report next. Layered runs align ticks to wall-clock
        multiples of the interval: the dwell is a multiple of the interval,
        so every layer switch lands exactly on a tick and no report row
        ever straddles two layers. Ticks under half an interval away are
        skipped, so a report never covers a sliver."""
        if not layered:
            return now + interval
        wait = interval - (time.time() % interval)
        if wait < interval * 0.5:
            wait += interval
        return now + wait

    last_report = monotonic()
    next_report = next_tick(last_report)
    deadline = last_report + cfg["duration"] if cfg["duration"] > 0 else None
    parent = cfg.get("parent") or os.getppid()

    while not stop.is_set():
        now = monotonic()

        # ---- send whatever the token buckets allow ----
        next_due = now + 0.05
        if req_read:
            slice_end = now + DISK_SLICE
        for fl in flows:
            if fl.paced:
                fl.tokens = min(fl.tokens + (now - fl.last) * fl.target_pps,
                                fl.burst_cap)
                fl.last = now
                if fl.tokens < 1.0:
                    due = now + (1.0 - fl.tokens) / fl.target_pps
                    if due < next_due:
                        next_due = due
                    continue
                batch = int(fl.tokens)
                if batch > MAX_SEND_BATCH:
                    batch = MAX_SEND_BATCH
                fl.tokens -= batch
                next_due = now
            else:
                batch = MAX_SEND_BATCH
                next_due = now
            sendto, dest = fl.sock.sendto, fl.dest
            seq, sent, sent_b = fl.seq, 0, 0
            starved = False
            queued = 0
            for _ in range(batch):
                body = pad
                if req_read:
                    # Out of disk for this pass -- out of time inline, out
                    # of queue room with a pool: the rest of the batch waits
                    # for the next one, and its tokens go back in the bucket
                    # below. A flow the disk cannot feed falls behind its
                    # target, which is the honest reading.
                    if pool is not None:
                        if not pool.room():
                            starved = True
                            break
                        # Sent when its payload has been read.
                        pool.submit(("req", fl, req_payload))
                        queued += 1
                        continue
                    if monotonic() > slice_end:
                        starved = True
                        break
                    got = disk_read(req_payload)
                    if got is not None:
                        body = got
                seq += 1
                # Stamped after the payload is read: the round trip starts
                # when the request leaves, not while this host reads it.
                try:
                    sendto(pack(MAGIC, KIND_REQ, 0, my_index, tx_size, rx_size,
                                seq, int(monotonic() * 1e6)) + body, dest)
                except OSError as exc:
                    fl.errors += 1
                    send_failed(exc)
                    break
                sent += 1
                sent_b += tx_size
            if starved and fl.paced:
                fl.tokens += batch - sent - queued
            fl.seq = seq
            fl.tx_pkts += sent
            fl.tx_bytes += sent_b

        # ---- wait for replies and requests ----
        # select returns the moment anything is readable, so a reply is
        # timed the instant it lands; the timeout only bounds an idle wait.
        timeout = next_due - monotonic()
        if timeout < 0:
            timeout = 0
        elif timeout > 0.05:
            timeout = 0.05
        try:
            events = sel.select(timeout)
        except OSError:
            events = []

        if disk is not None:
            slice_end = monotonic() + DISK_SLICE
        for key, _mask in events:
            fl = key.data
            if fl is not None and fl is pool:
                finish_disk_jobs()
            elif fl is None:
                # Responder socket: answer every request with a reply of
                # the size the request asked for.
                recvfrom, sendto = key.fileobj.recvfrom, key.fileobj.sendto
                srv_disk = req_write or rep_read
                for _ in range(MAX_DRAIN):
                    # Whatever is left waits in the socket buffer for the
                    # next pass rather than holding up everything else.
                    if srv_disk:
                        if pool is not None:
                            if not pool.room():
                                break
                        elif monotonic() > slice_end:
                            break
                    try:
                        data, peer = recvfrom(MAX_SIZE)
                    except OSError:
                        break
                    if len(data) < HDR_SIZE:
                        continue
                    magic, kind, _f, src, _pl, rsize, sq, ts = unpack(data)
                    if magic != MAGIC or kind != KIND_REQ:
                        continue
                    row = srv_counts[src] if src < len(srv_counts) - 1 \
                        else srv_counts[-1]
                    row[0] += 1
                    row[1] += len(data)
                    if rsize < HDR_SIZE:
                        rsize = HDR_SIZE
                    elif rsize > MAX_SIZE:
                        rsize = MAX_SIZE
                    rpad = pads.get(rsize)
                    if rpad is None:
                        rpad = pads[rsize] = pad_for(rsize)
                    # A storage server's order: what was sent is on disk
                    # before it is acknowledged, and what was asked for is
                    # read before it is answered -- so the client's round
                    # trip includes this host's disk time, as a real one
                    # would.
                    if pool is not None and (req_write or (rep_read and
                                                           rsize > HDR_SIZE)):
                        # Answered when its I/O is done.
                        pool.submit(("srv", data if req_write else None,
                                     rsize - HDR_SIZE if rep_read else 0,
                                     (key.fileobj, peer, row, rsize, sq, ts)))
                        continue
                    if req_write:
                        disk_write(data)
                    if rep_read and rsize > HDR_SIZE:
                        got = disk_read(rsize - HDR_SIZE)
                        if got is not None:
                            rpad = got
                    # t_send is echoed untouched, so the client measures
                    # its own round trip with no clock sync between us.
                    try:
                        sendto(pack(MAGIC, KIND_REP, 0, my_index, rsize, 0,
                                    sq, ts) + rpad, peer)
                    except OSError as exc:
                        # The kernel refused it: a full send buffer, no
                        # route. Counted, where it used to vanish (MX-023).
                        row[4] += 1
                        send_failed(exc)
                        continue
                    row[2] += 1
                    row[3] += rsize
            else:
                recv = fl.sock.recv
                hist = fl.rtt_hist
                for _ in range(MAX_DRAIN):
                    if rep_write:
                        if pool is not None:
                            if not pool.room():
                                break
                        elif monotonic() > slice_end:
                            break
                    try:
                        data = recv(MAX_SIZE)
                    except OSError:
                        break
                    if len(data) < HDR_SIZE:
                        continue
                    magic, kind, _f, _i, _pl, _rs, _sq, ts = unpack(data)
                    if magic != MAGIC or kind != KIND_REP:
                        continue
                    fl.rx_pkts += 1
                    fl.rx_bytes += len(data)
                    rtt = int(monotonic() * 1e6) - ts
                    if rtt >= 0:
                        fl.rtt_sum += rtt
                        fl.rtt_n += 1
                        if rtt > fl.rtt_max:
                            fl.rtt_max = rtt
                        hist[rtt_bucket(rtt)] += 1
                    # After the clock is read: the round trip ends when the
                    # reply lands, and storing it is this host's own work.
                    if rep_write:
                        if pool is not None:
                            pool.submit(("wr", data))
                        else:
                            disk_write(data)

        # ---- report ----
        now = monotonic()
        if now >= next_report:
            cur_cpu = read_self_cpu()
            elapsed = max(now - last_report, 1e-3)
            cpu_pct = None
            if cur_cpu is not None and prev_cpu is not None:
                cpu_pct = (cur_cpu - prev_cpu) / elapsed * 100.0
            prev_cpu = cur_cpu
            # Draining flows are collected too: their late replies belong
            # to the layer that just ended, and this is where they land.
            drains = [fl for _dl, fls in draining for fl in fls]
            stats = _collect(wid, flows + drains, srv_counts, view, me, prev,
                             elapsed, cpu_pct, disk_ios, depth)
            try:
                queue.put(stats, block=False)
            except Exception:                     # noqa: BLE001 - full queue
                pass
            last_report = now
            next_report = next_tick(now)

            # Only after their tail was collected may drained flows close;
            # forgetting their deltas is what lets the same pair start
            # from zero when its layer comes around next cycle.
            while draining and draining[0][0] <= now:
                for fl in draining.pop(0)[1]:
                    try:
                        sel.unregister(fl.sock)
                    except (KeyError, ValueError):
                        pass
                    try:
                        fl.sock.close()
                    except OSError:
                        pass
                    _forget_flow(prev, fl.key)

            if layered:
                lj = wall_layer()
                if lj != layer:
                    for fl in flows:
                        fl.draining = True
                    if flows:
                        draining.append((now + interval * 0.5, flows))
                    flows = build_flows(flow_specs[lj], lj)
                    layer = lj

        if deadline is not None and now >= deadline:
            break
        # If the parent is gone, so is the reason to keep sending. This is
        # what keeps a SIGKILLed run from leaving traffic on the network.
        if os.getppid() != parent:
            break

    for fl in flows + [fl for _dl, fls in draining for fl in fls]:
        try:
            fl.sock.close()
        except OSError:
            pass
    if srv is not None:
        try:
            srv.close()
        except OSError:
            pass
    sel.close()
    errors = sum(io.errors for io in disk_ios)
    if errors:
        first = next(io.first_error for io in disk_ios if io.first_error)
        sys.stderr.write("mx agent: worker %d: %d disk operation(s) failed "
                         "on %s, the first with: %s\n"
                         % (wid, errors, disk_ios[0].path, first))
        sys.stderr.flush()
    if pool is not None:
        pool.close()
    elif disk is not None:
        disk.close()


def _forget_flow(prev, key):
    """Drop a closed flow's delta baselines. When its pair comes around
    again next cycle the new flow's counters start at zero, and a stale
    baseline would turn that into a huge negative delta."""
    for k in ("tx", "txb", "rx", "rxb", "rs", "rn"):
        prev.pop((k, key), None)
    for i in range(RTT_NBUCKETS):
        prev.pop(("h", key, i), None)


def _collect_disk(ios, depth, prev, elapsed):
    """This worker's disk work over the interval, as raw deltas summed over
    its I/O slots (one inline, or one per --disk-depth thread): the parent
    sums the counts across workers, and needs each worker's own elapsed time
    and depth to say how much of its I/O capacity that worker kept busy."""
    if not ios:
        return None
    out = {"elapsed": elapsed, "depth": depth}
    for side in ("rd", "wr"):
        now = {"ops": sum(getattr(io, side + "_ops") for io in ios),
               "bytes": sum(getattr(io, side + "_bytes") for io in ios),
               "time": sum(getattr(io, side + "_time") for io in ios)}
        d = {}
        for k, v in now.items():
            d[k] = v - prev.get(("disk", side, k), 0)
            prev[("disk", side, k)] = v
        hist = [sum(col) for col in zip(*(getattr(io, side + "_hist")
                                          for io in ios))]
        d["hist"] = [n - prev.get(("disk", side, i), 0)
                     for i, n in enumerate(hist)]
        for i, n in enumerate(hist):
            prev[("disk", side, i)] = n
        out[side] = d
    errors = sum(io.errors for io in ios)
    out["errors"] = errors - prev.get(("disk", "errors"), 0)
    prev[("disk", "errors")] = errors
    return out


def _collect(wid, flows, srv_counts, view, me, prev, elapsed, cpu_pct,
             disk_ios=None, depth=1):
    """Turn this worker's raw counters into one interval's finished rates."""
    def delta(key, value):
        was = prev.get(key, 0)
        prev[key] = value
        return value - was

    frows = []
    for fl in flows:
        # Keyed per stream: two streams to the same peer are two sets of
        # counters, and sharing a key would make each delta the difference
        # between the other's total.
        d_tx = delta(("tx", fl.key), fl.tx_pkts)
        d_txb = delta(("txb", fl.key), fl.tx_bytes)
        d_rx = delta(("rx", fl.key), fl.rx_pkts)
        d_rxb = delta(("rxb", fl.key), fl.rx_bytes)
        d_sum = delta(("rs", fl.key), fl.rtt_sum)
        d_n = delta(("rn", fl.key), fl.rtt_n)
        d_err = delta(("err", fl.key), fl.errors)
        hist = []
        for i, n in enumerate(fl.rtt_hist):
            hist.append(n - prev.get(("h", fl.key, i), 0))
            prev[("h", fl.key, i)] = n
        # A drained flow that caught no more replies has nothing left to
        # say; a row of zeroes would read as a flow that stalled.
        if fl.draining and not (d_tx or d_rx or d_n or d_err):
            continue
        frows.append({
            "peer": fl.peer,
            "layer": fl.layer,
            "drain": fl.draining,
            # A draining flow offers nothing, so it carries no target --
            # otherwise every switch interval would inflate the host's
            # target by a whole layer's worth.
            "target": None if not fl.paced or fl.draining else fl.target_pps,
            "pps": d_tx / elapsed,
            "mbps": d_txb * 8.0 / elapsed / 1e6,
            "rep_pps": d_rx / elapsed,
            "rep_mbps": d_rxb * 8.0 / elapsed / 1e6,
            "loss": (100.0 - pct(d_rx, d_tx)) if d_tx else None,
            "rtt_avg": (d_sum / d_n) if d_n else None,
            "rtt_p50": rtt_percentile(hist, 0.50) if d_n else None,
            "rtt_p99": rtt_percentile(hist, 0.99) if d_n else None,
            "rtt_max": fl.rtt_max,
            "hist": hist,
            "send_errors": d_err,
        })

    srows = []
    for i, peer in enumerate(view.hosts):
        if peer == me:
            continue
        row = srv_counts[i]
        d_req = delta(("sq", peer), row[0])
        d_reqb = delta(("sqb", peer), row[1])
        d_rep = delta(("sp", peer), row[2])
        d_repb = delta(("spb", peer), row[3])
        d_err = delta(("se", peer), row[4])
        if not (d_req or d_rep or d_err):
            continue
        srows.append({
            "peer": peer,
            "pps": d_req / elapsed,
            "mbps": d_reqb * 8.0 / elapsed / 1e6,
            "rep_pps": d_rep / elapsed,
            "rep_mbps": d_repb * 8.0 / elapsed / 1e6,
            "send_errors": d_err,
        })
    return WorkerStats(wid, int(time.time()), frows, srows, cpu_pct,
                       _collect_disk(disk_ios, depth, prev, elapsed))


# ---------------------------------------------------------------------------
# Agent: reporting (the parent process)
# ---------------------------------------------------------------------------

# The disk columns ride the host row only, and stay blank without --disk:
# what a host's disk did is a property of the host, not of any one flow.
# MB/s here is megaBYTES -- the unit disks are quoted in -- where the
# network columns' mbps are megabits, the unit links are.
DISK_FIELDS = ["disk_rd_iops", "disk_rd_mb_s", "disk_rd_avg_us",
               "disk_rd_p99_us", "disk_wr_iops", "disk_wr_mb_s",
               "disk_wr_avg_us", "disk_wr_p99_us", "disk_busy_pct",
               "disk_depth"]

# send_errors (MX-023), on the host row: the sends the kernel refused in the
# interval, requests and replies together -- a full send buffer, no route.
# Last, so a report written before it reads the same.
REPORT_FIELDS = ["ts", "host", "dir", "peer", "size", "rep_size", "target_pps",
                 "pps", "mbps", "rep_pps", "rep_mbps", "loss_pct",
                 "rtt_avg_us", "rtt_p50_us", "rtt_p99_us", "rtt_max_us",
                 "cpu_pct", "cpu_max_pct", "agent_cpu_pct", "workers",
                 "layer"] + DISK_FIELDS + ["send_errors"]
NO_DISK = [""] * len(DISK_FIELDS)
# A flow or peer row's cells after "layer": no disk, no send_errors.
FLOW_TAIL = NO_DISK + [""]


def _num(v, fmt="%.1f"):
    return "" if v is None else fmt % v


def _merge_flow(a, b):
    """Two workers' halves of one flow's interval. Rates add; the latency
    percentiles are recomputed from the combined histogram rather than
    averaged, which would be a percentile of percentiles."""
    hist = [x + y for x, y in zip(a["hist"], b["hist"])]
    n = sum(hist)
    pps = a["pps"] + b["pps"]
    rep_pps = a["rep_pps"] + b["rep_pps"]
    avgs = [(x["rtt_avg"], sum(x["hist"])) for x in (a, b)
            if x["rtt_avg"] is not None]
    weight = sum(w for _v, w in avgs)
    return {
        "peer": a["peer"],
        "layer": a.get("layer"),
        "drain": a.get("drain") or b.get("drain"),
        "target": None if a["target"] is None or b["target"] is None
                  else a["target"] + b["target"],
        "pps": pps,
        "mbps": a["mbps"] + b["mbps"],
        "rep_pps": rep_pps,
        "rep_mbps": a["rep_mbps"] + b["rep_mbps"],
        "loss": (100.0 - pct(rep_pps, pps)) if pps else None,
        "rtt_avg": (sum(v * w for v, w in avgs) / weight) if weight else None,
        "rtt_p50": rtt_percentile(hist, 0.50) if n else None,
        "rtt_p99": rtt_percentile(hist, 0.99) if n else None,
        "rtt_max": max(a["rtt_max"], b["rtt_max"]),
        "hist": hist,
        "send_errors": a.get("send_errors", 0) + b.get("send_errors", 0),
    }


def _merge_srv(a, b):
    return {"peer": a["peer"],
            "pps": a["pps"] + b["pps"],
            "mbps": a["mbps"] + b["mbps"],
            "rep_pps": a["rep_pps"] + b["rep_pps"],
            "rep_mbps": a["rep_mbps"] + b["rep_mbps"],
            "send_errors": a.get("send_errors", 0) + b.get("send_errors", 0)}


def _merge_disk(parts):
    """Every worker's disk deltas for one interval -> the host's figures.

    Rates add across workers; the averages are weighted by operations and
    the p99 comes from the combined histogram, never a mean of the workers'.
    Busy is the busiest worker's share of its I/O capacity in use -- time
    spent in disk calls over elapsed time times --disk-depth, which at depth
    1 is simply the share of its time it spent blocked on the disk. The
    busiest, not the average, for the same reason the agent CPU is: one
    worker whose every I/O slot is full is a ceiling even while its
    siblings are not.
    """
    if not parts:
        return None
    out = {"busy": 0.0, "errors": 0,
           "depth": max(p.get("depth", 1) for p in parts)}
    for side in ("rd", "wr"):
        ops = rate = byte_rate = took = 0.0
        hist = [0] * RTT_NBUCKETS
        for p in parts:
            d, el = p[side], max(p["elapsed"], 1e-3)
            ops += d["ops"]
            rate += d["ops"] / el
            byte_rate += d["bytes"] / el
            took += d["time"]
            for i, n in enumerate(d["hist"]):
                hist[i] += n
        out[side] = {"iops": rate, "bytes_s": byte_rate,
                     "avg_us": (took / ops * 1e6) if ops else None,
                     "p99_us": rtt_percentile(hist, 0.99) if ops else None}
    for p in parts:
        el = max(p["elapsed"], 1e-3) * p.get("depth", 1)
        out["busy"] = max(out["busy"],
                          (p["rd"]["time"] + p["wr"]["time"]) / el * 100.0)
        out["errors"] += p.get("errors", 0)
    return out


def _disk_cells(d):
    """A host row's disk columns, in DISK_FIELDS order."""
    if d is None:
        return NO_DISK
    cells = []
    for side in ("rd", "wr"):
        x = d[side]
        cells += [_num(x["iops"]), _num(x["bytes_s"] / 1e6, "%.3f"),
                  _num(x["avg_us"], "%.0f"), _num(x["p99_us"], "%.0f")]
    return cells + [_num(d["busy"]), d["depth"]]


class Reporter(object):
    """The parent's side: drain what the workers report, write the CSV,
    and print the one line `mx status` shows."""

    def __init__(self, host, path, tx_size, rx_size, nworkers):
        self.host = host
        self.tx_size = tx_size
        self.rx_size = rx_size
        self.nworkers = nworkers
        fresh = not os.path.exists(path)
        self.fh = open(path, "a", newline="")
        self.csv = csv.writer(self.fh)
        if fresh:
            self.csv.writerow(REPORT_FIELDS)
            self.fh.flush()
        self.prev_cpu = read_cpu()
        self.last = time.monotonic()

    def tick(self, batches, complete=True):
        """Write one interval. `batches` is every WorkerStats collected
        since the last tick; `complete` says whether every live worker is
        represented.

        Rows are merged across workers before they are written, so the
        report keeps one row per peer per interval however many workers
        produced it. That merge is not cosmetic: SO_REUSEPORT rehashes
        when a worker's socket closes, so one peer's traffic can briefly
        land on two workers, and those two rows are two halves of one
        rate -- summed they are right, listed separately they read as a
        host that halved its throughput.
        """
        now = int(time.time())
        self.last = time.monotonic()
        cur_cpu = read_cpu()
        cpu, cpu_max = cpu_delta(self.prev_cpu, cur_cpu)
        self.prev_cpu = cur_cpu

        # Two batches from one worker are two overlapping measurements of
        # the same counters; only the newest can be counted.
        latest = {}
        for b in batches:
            if b.wid not in latest or b.ts >= latest[b.wid].ts:
                latest[b.wid] = b
        if not latest:
            return

        flows, srv, cpus = {}, {}, []
        disk = _merge_disk([b.disk for b in latest.values()
                            if getattr(b, "disk", None) is not None])
        for b in latest.values():
            if b.cpu_pct is not None:
                cpus.append(b.cpu_pct)
            for f in b.flows:
                # Keyed by (peer, layer, drain), not peer alone: at an
                # --equal-layers cycle wrap the old layer's drain and the
                # new layer's active flow are the SAME peer in the same
                # interval, and folding them into one row would blank the
                # active flow's traffic under the drain's flag. Two rows,
                # each under its own layer, is the correct accounting.
                fkey = (f["peer"], f.get("layer"), bool(f.get("drain")))
                cur = flows.get(fkey)
                flows[fkey] = f if cur is None else _merge_flow(cur, f)
            for s in b.srv:
                cur = srv.get(s["peer"])
                srv[s["peer"]] = s if cur is None else _merge_srv(cur, s)

        tx_pps = rx_pps = tx_bps = rx_bps = target = 0.0
        unpaced = 0
        cur_layer = None
        hist = [0] * RTT_NBUCKETS
        for fkey in sorted(flows, key=lambda t: (t[0], str(t[1]), t[2])):
            f = flows[fkey]
            peer = f["peer"]
            drain = f.get("drain")
            layer = f.get("layer")
            tx_pps += f["pps"]
            rx_pps += f["rep_pps"]
            tx_bps += f["mbps"] * 1e6
            rx_bps += f["rep_mbps"] * 1e6
            if not drain:
                if layer is not None:
                    cur_layer = layer
                if f["target"] is None:
                    unpaced += 1
                else:
                    target += f["target"]
            for i, n in enumerate(f["hist"]):
                hist[i] += n
            if drain:
                # The tail of a finished layer: replies (and their RTTs)
                # that landed after the switch. The send-side cells stay
                # blank -- a zero rate here is an artifact of the switch,
                # and averaged in it would halve every mean downstream.
                self.csv.writerow([
                    now, self.host, "tx", peer, self.tx_size, self.rx_size,
                    "", "", "", _num(f["rep_pps"]), _num(f["rep_mbps"], "%.3f"),
                    "", _num(f["rtt_avg"], "%.0f"), _num(f["rtt_p50"], "%.0f"),
                    _num(f["rtt_p99"], "%.0f"), _num(f["rtt_max"], "%.0f"),
                    "", "", "", "", _num(layer, "%d")] + FLOW_TAIL)
                continue
            self.csv.writerow([
                now, self.host, "tx", peer, self.tx_size, self.rx_size,
                _num(f["target"]), _num(f["pps"]), _num(f["mbps"], "%.3f"),
                _num(f["rep_pps"]), _num(f["rep_mbps"], "%.3f"),
                _num(f["loss"], "%.3f"), _num(f["rtt_avg"], "%.0f"),
                _num(f["rtt_p50"], "%.0f"), _num(f["rtt_p99"], "%.0f"),
                _num(f["rtt_max"], "%.0f"), "", "", "", "",
                _num(layer, "%d")] + FLOW_TAIL)

        srv_pps = 0.0
        send_errors = sum(f.get("send_errors", 0) for f in flows.values())
        for peer in sorted(srv):
            s = srv[peer]
            srv_pps += s["pps"]
            send_errors += s.get("send_errors", 0)
            self.csv.writerow([
                now, self.host, "rx", peer, self.tx_size, self.rx_size,
                "", _num(s["pps"]), _num(s["mbps"], "%.3f"),
                _num(s["rep_pps"]), _num(s["rep_mbps"], "%.3f"),
                "", "", "", "", "", "", "", "", "", ""] + FLOW_TAIL)

        # The busiest worker, not the average: one pegged worker is the
        # ceiling even when its siblings are idle, and averaging hides it.
        agent_cpu = max(cpus) if cpus else None

        # The host row and the status line both sum across workers, so
        # they only mean anything when every worker is in. A partial one
        # reads as a host that went quiet -- the per-peer rows above are
        # self-contained and stay either way. Say so in the log rather
        # than skipping silently: a host whose intervals are chronically
        # partial would otherwise never log at all, and `mx status`
        # (which tails this log) would show its startup banner forever.
        if not complete:
            self.fh.flush()
            log("ts=%d partial interval: %d of %d workers reported -- "
                "per-peer rows written, host totals skipped"
                % (now, len(latest), self.nworkers))
            return

        self.csv.writerow([
            now, self.host, "host", "*", self.tx_size, self.rx_size,
            "" if unpaced and not target else _num(target),
            _num(tx_pps), _num(tx_bps / 1e6, "%.3f"),
            _num(rx_pps), _num(rx_bps / 1e6, "%.3f"),
            _num(100.0 - pct(rx_pps, tx_pps), "%.3f") if tx_pps else "",
            "", _num(rtt_percentile(hist, 0.50), "%.0f"),
            _num(rtt_percentile(hist, 0.99), "%.0f"), "",
            _num(cpu), _num(cpu_max), _num(agent_cpu), self.nworkers,
            _num(cur_layer, "%d")] + _disk_cells(disk) + [send_errors])
        self.fh.flush()
        npeers = len(set(p for p, _l, drain in flows if not drain))

        log("ts=%d tx=%s/%s rx=%s serving=%s loss=%.2f%% rtt_p50=%s rtt_p99=%s "
            "cpu=%s workers=%d peers=%d%s"
            % (now, fmt_pps(tx_pps),
               "max" if unpaced and not target else fmt_pps(target),
               fmt_pps(rx_pps), fmt_pps(srv_pps),
               max(0.0, 100.0 - pct(rx_pps, tx_pps)) if tx_pps else 0.0,
               fmt_us(rtt_percentile(hist, 0.50)),
               fmt_us(rtt_percentile(hist, 0.99)),
               "%.0f%%(max %.0f%%)" % (cpu, cpu_max) if cpu is not None else "n/a",
               self.nworkers, npeers,
               " send_errors=%d" % send_errors if send_errors else "")
            + (" layer=%d" % cur_layer if cur_layer is not None else "")
            + (" busiest_worker=%.0f%% of a core" % agent_cpu
               if agent_cpu is not None else "")
            + (" disk=rd %s (%s iops) wr %s (%s iops) busy=%.0f%%%s%s"
               % (fmt_bytes_rate(disk["rd"]["bytes_s"]),
                  fmt_count(disk["rd"]["iops"]),
                  fmt_bytes_rate(disk["wr"]["bytes_s"]),
                  fmt_count(disk["wr"]["iops"]), disk["busy"],
                  " depth=%d" % disk["depth"] if disk["depth"] > 1 else "",
                  " errors=%d" % disk["errors"] if disk["errors"] else "")
               if disk else ""))


# ---------------------------------------------------------------------------
# Agent: the process that runs on every host
# ---------------------------------------------------------------------------

def resolve_self(matrix, override):
    """Which row of the matrix is this host? `mx start` always passes
    --host, so this only has to work for hand-run agents."""
    if override:
        if override not in matrix.index:
            die("--host %r is not in the matrix (hosts: %s)"
                % (override, ", ".join(matrix.hosts)))
        return override
    full = socket.gethostname()
    for cand in (full, full.split(".")[0]):
        if cand in matrix.index:
            return cand
    local = [h for h in matrix.hosts if _is_local_ipv4(matrix.addrs[h])]
    if len(local) == 1:
        return local[0]
    if len(local) > 1:
        die("several matrix hosts are local addresses (%s); pass --host"
            % ", ".join(local))
    die("this host (%s) is not in the matrix and none of its addresses are "
        "local; pass --host. Matrix hosts: %s" % (full, ", ".join(matrix.hosts)))


def _is_local_ipv4(addr):
    try:
        socket.inet_aton(addr)
    except OSError:
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((addr, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


def resolve_workers(spec, nflows):
    """--workers N | auto. 'auto' is one per core, capped at MAX_AUTO_WORKERS
    so a big box does not fork 64 processes for a trickle of traffic."""
    cores = 1
    try:
        cores = multiprocessing.cpu_count()
    except NotImplementedError:
        pass
    if spec in (None, "", "auto"):
        n = min(max(1, cores), MAX_AUTO_WORKERS)
    else:
        try:
            n = int(spec)
        except ValueError:
            die("--workers wants a number or 'auto' (got %r)" % spec)
        if n < 1:
            die("--workers must be at least 1")
    # More workers than flows only adds responders, and even those cannot
    # help: inbound requests are spread by hashing the 4-tuple, so with F
    # flows arriving there are only F tuples to spread. Raise --streams to
    # raise this ceiling.
    n = max(1, min(n, max(1, nflows) + 1)) if nflows else n
    # Started, not refused -- somebody may be measuring the thrash on
    # purpose -- but said out loud: the classic mistake is one worker per
    # FLOW, and it costs a debugging session every time.
    if n > cores:
        log("workers: %d on a %d-core box. Each worker is a whole python "
            "process, and flows shard across however few there are, so "
            "workers beyond the cores add scheduling thrash, memory and "
            "partial intervals -- never packet rate. `--workers auto` "
            "sizes this sanely." % (n, cores))
    return n


def resolve_grace(interval, nworkers):
    """How long past a report tick the parent waits for straggling
    workers before writing the interval as partial.

    One second absorbs scheduler jitter, plus 10 ms per worker so a
    deliberately large-but-sane worker count gets a wider net. The hard
    ceiling is half the interval: a flush still open when the next
    round's reports arrive would trip the newest-batch-only rule and
    silently drop the older round's deltas -- a stale row is honest,
    lost data is not. Past this window a straggler is not jitter, it is
    a starved or dead worker, and `partial interval` in the log is the
    truthful report of that.
    """
    return min(interval * 0.5, 1.0 + 0.01 * nworkers)


def raise_fd_limit(nflows, extra=0):
    """Every flow is a socket, so make sure this process may open enough.

    Raising the SOFT limit up to the hard limit needs no privilege and
    leaves no trace -- it lives and dies with this process, and workers
    inherit it across fork. The default soft limit of 1024 is exactly
    where a big mesh dies, so this removes the most common startup
    failure without touching the box.

    Only the HARD limit needs an administrator, and that case is a
    refusal with the fix spelled out, never something changed behind the
    operator's back.
    """
    # Flows + per-worker listener/report/queue plumbing + interpreter
    # headroom. Workers inherit the parent's limit, and no worker holds
    # more than the whole agent would. `extra` is anything else a worker
    # holds open: one disk file handle per --disk-depth thread, and a pipe.
    need = nflows + extra + 64
    try:
        import resource
    except ImportError:
        return                      # non-POSIX; let the run speak for itself
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return
    if soft >= need:
        return
    if hard != resource.RLIM_INFINITY and hard < need:
        die("this run needs ~%d file descriptors (%s, each a socket%s) "
            "but the hard limit is %d, which only an administrator "
            "can raise. Either raise it (limits.conf / systemd "
            "LimitNOFILE), lower --streams, use fewer peers (`mx gen "
            "--peers K`), or split the load across more hosts."
            % (need, plural(nflows, "flow"),
               ", plus %d disk handles" % extra if extra else "", hard))
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (need, hard))
        log("fd limit: soft %d -> %d (hard %s; raising the soft limit "
            "needs no privilege and ends with this process)"
            % (soft, need,
               "unlimited" if hard == resource.RLIM_INFINITY else hard))
    except (OSError, ValueError) as exc:
        # Refused despite the headroom (containers can do this): better
        # to start and let flow-open errors name the culprit than to
        # guess wrongly here.
        log("fd limit: could not raise soft limit %d -> %d (%s); "
            "continuing, but flows may fail to open" % (soft, need, exc))


def resolve_disk_depth(spec):
    """--disk-depth N: disk I/Os each worker keeps in flight."""
    try:
        n = int(spec)
    except (TypeError, ValueError):
        die("--disk-depth wants a number (got %r)" % spec)
    if n < 1:
        die("--disk-depth must be at least 1")
    if n > MAX_DISK_DEPTH:
        die("--disk-depth above %d is almost certainly a mistake (got %d): "
            "each one is a thread and a file handle in every worker; for "
            "more I/O in flight, raise --workers as well"
            % (MAX_DISK_DEPTH, n))
    return n


def resolve_streams(spec):
    """--streams N: sockets per peer. More sockets means more 4-tuples,
    which is what lets workers, RSS queues and ECMP paths share the load
    for a mesh with few peers."""
    try:
        n = int(spec)
    except (TypeError, ValueError):
        die("--streams wants a number (got %r)" % spec)
    if n < 1:
        die("--streams must be at least 1")
    if n > MAX_STREAMS:
        die("--streams above %d is almost certainly a mistake (got %d)"
            % (MAX_STREAMS, n))
    return n


def _worker_context():
    """How the agent starts its workers: forked, where the default would be
    a forkserver.

    Python 3.14 made forkserver the default on Linux. A worker's parent is
    then the forkserver, not the agent, and every forkserver child holds a
    copy of the pipe whose closing tells the forkserver to exit -- so with
    the agent SIGKILLed the forkserver lived on, the workers' parent never
    changed, their `getppid()` check never fired, and they kept sending, for
    good under `mx run`, which gives them no --duration (MX-007). Forked,
    they are the agent's own children again, as on every Python before it.
    The agent is a single thread when it forks (a DiskPool's threads start
    in the workers), which is what fork needs. Elsewhere -- spawn, the macOS
    default -- the workers are the agent's children already.
    """
    ctx = multiprocessing.get_context()
    if (ctx.get_start_method() == "forkserver"
            and "fork" in multiprocessing.get_all_start_methods()):
        return multiprocessing.get_context("fork")
    return ctx


def cmd_agent(args):
    if args.prepare_disk:
        # `mx start` runs this on every host before it starts any agent, so
        # no host is still writing its file while its peers are already
        # sending to it. It needs nothing from the matrix.
        disk_prepare(args.disk_file, resolve_disk_size(args.disk_size))
        return 0

    matrix = load_matrix(args.matrix)
    me = resolve_self(matrix, args.host)

    if args.check_port:
        # `mx start` and `mx reload` ask this just before they launch.
        _refuse_held_port(resolve_bind(args.bind)[1] if args.bind else "",
                          matrix.ports[me], PORT_WAIT)
        return 0

    bind_ip = ""
    if args.bind:
        iface, bind_ip = resolve_bind(args.bind)
        log("bind: %r -> %s (%s)" % (args.bind, bind_ip, iface))
        check_bind_matches_matrix(matrix, me, bind_ip, iface)
    # Before any worker binds it: from then on the port is this agent's.
    _refuse_held_port(bind_ip, matrix.ports[me])

    peers = matrix.peers_of(me)
    streams = resolve_streams(args.streams)
    depth = resolve_disk_depth(args.disk_depth)
    # A disk handle per I/O slot, and the pool's wake-up pipe.
    disk_fds = depth + 2 if matrix.disk != "off" else 0
    lay = matrix.layering

    # Resolve every peer address ONCE, here in the parent, before any
    # worker forks. A layered agent rebuilds its flows at every switch,
    # and resolving per flow there would put the DNS resolver -- with
    # its own timeouts -- inside the workers' report schedule: a worker
    # blocked in a lookup misses its ticks, and a host whose workers
    # never all report in one interval never logs a stats line at all,
    # which reads in `mx status` as an agent that went quiet.
    addr_cache = {}

    def resolved(addr):
        ip = addr_cache.get(addr)
        if ip is None:
            try:
                ip = socket.getaddrinfo(addr, None, socket.AF_INET,
                                        socket.SOCK_DGRAM)[0][4][0]
            except OSError:
                # Keep the name: the flow's open() will fail with the
                # real resolver error, once, where it can be seen.
                ip = addr
            addr_cache[addr] = ip
        return ip

    # Each stream is its own socket, so it is its own 4-tuple: that is what
    # gives the kernel, the fabric's ECMP hash and our own workers more
    # than one thing to spread. The pair's rate is split across them, so
    # the offered load is identical however many streams carry it.
    if lay:
        # A layer switch is purely local -- the responder answers whatever
        # arrives -- but the accounting is only clean when switches land
        # on report ticks, which needs the dwell to be a whole number of
        # intervals. Warn rather than refuse: `mx start` refuses up
        # front, and a hand-run agent is better blurry than dead.
        ratio = lay.dwell / args.interval
        if lay.dwell < args.interval or abs(ratio - round(ratio)) > 0.01:
            log("mx agent: dwell %gs is not a whole multiple of the %gs "
                "interval -- layer switches will land mid-interval and "
                "blur the boundary rows" % (lay.dwell, args.interval))
        layer_specs = [[(p, resolved(a), pt, r, s) for p, a, pt, r, s in ls]
                       for ls in layered_flow_specs(matrix, me, streams)]
        maxflows = max(len(s) for s in layer_specs)
        nworkers = resolve_workers(args.workers, maxflows)
        # x2: at every switch the old layer's sockets stay open one
        # interval to catch in-flight replies while the new layer sends.
        raise_fd_limit(2 * maxflows, disk_fds)
    else:
        specs = []
        for peer, pps in peers:
            addr, port = matrix.endpoint(peer)
            per_stream = pps if pps == float("inf") else pps / streams
            for s in range(streams):
                specs.append((peer, resolved(addr), port, per_stream, s))
        nworkers = resolve_workers(args.workers, len(specs))
        # Before any worker forks, so they all inherit the raised limit.
        raise_fd_limit(len(specs), disk_fds)

    # "parent": the agent's pid, taken here, before any worker forks. A
    # worker that asked getppid() for it once its setup was done got init's,
    # or a subreaper's, when the agent had died meanwhile -- and then never
    # saw its parent change, and sent until --duration (MX-026).
    cfg = {"sndbuf": args.sndbuf, "rcvbuf": args.rcvbuf, "bind_ip": bind_ip,
           "interval": args.interval, "duration": args.duration,
           "nlayers": lay.layers if lay else 1,
           "dwell": lay.dwell if lay else 0.0,
           "parent": os.getpid()}

    # The disk file is made ready here, in the parent, before any worker
    # forks: every worker then opens its own handle on a file that is
    # already whole. Whether O_DIRECT works is decided once, here, so the
    # log says it once rather than once per worker.
    disk_note = None
    if matrix.disk != "off":
        size = resolve_disk_size(args.disk_size)
        path = os.path.abspath(args.disk_file)
        disk_prepare(args.disk_file, size)
        direct, why = disk_probe(path)
        cfg["disk"] = {"path": path, "size": size, "direct": direct,
                       "requests": matrix.disk_requests,
                       "replies": matrix.disk_replies, "depth": depth}
        fstype = disk_fs_type(path)
        if fstype in MEMORY_FILESYSTEMS:
            how = ("but %s is on %s, which is memory, not a disk: these "
                   "\"disk\" numbers are RAM's. Point --remote-dir at a "
                   "real disk" % (args.disk_file, fstype))
        elif direct:
            how = "O_DIRECT, so every read and write reaches the device"
        elif hasattr(os, "posix_fadvise"):
            how = ("buffered: %s, so each block is dropped from the page "
                   "cache after use" % why)
        else:
            how = ("buffered: %s, and the page cache may absorb some of "
                   "it" % why)
        disk_note = ("disk: %s -- %s at random %d-byte-aligned offsets in "
                     "%s (%s); %s; %s"
                     % (matrix.disk, DISK_SENTENCE[matrix.disk],
                        DISK_BLOCK, args.disk_file, fmt_size(size), how,
                        "one I/O in flight per worker, done between packets"
                        if depth == 1 else
                        "%d I/Os in flight per worker (--disk-depth), %d "
                        "across the host" % (depth, depth * nworkers)))

    # Round-robin so that when the flow count does not divide evenly the
    # remainder is spread, not piled on worker 0. Striding by stream means
    # one peer's streams land on different workers, which is the point.
    # Layered shards are sharded layer by layer, so every layer spreads
    # across the workers the same way.
    if lay:
        shards = [[[] for _ in layer_specs] for _ in range(nworkers)]
        for j, lspecs in enumerate(layer_specs):
            for i, spec in enumerate(lspecs):
                shards[i % nworkers][j].append(spec)
    else:
        shards = [[] for _ in range(nworkers)]
        for i, spec in enumerate(specs):
            shards[i % nworkers].append(spec)

    view = WorkerView(matrix, me)
    mp = _worker_context()
    stop = mp.Event()
    queue = mp.Queue()
    procs = []
    for wid in range(nworkers):
        p = mp.Process(target=_worker, name="mx-worker-%d" % wid,
                       args=(wid, view, me, cfg, shards[wid], stop, queue))
        p.daemon = True
        p.start()
        procs.append(p)

    def on_stop(_sig, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)

    os.makedirs(os.path.dirname(os.path.abspath(args.report)) or ".",
                exist_ok=True)
    reporter = Reporter(me, args.report, matrix.tx_size, matrix.rx_size,
                        nworkers)

    log("mx agent %s: host=%s port=%d peers=%d streams=%d flows=%d "
        "tx_size=%d rx_size=%d workers=%d report=%s%s"
        % (VERSION, me, matrix.ports[me], len(peers), streams,
           maxflows if lay else len(specs),
           matrix.tx_size, matrix.rx_size, nworkers, args.report,
           "" if matrix.disk == "off" else " disk=%s" % matrix.disk))
    if disk_note:
        log(disk_note)
    # What the kernel granted, not what was asked: said once, at the start,
    # where `mx logs` shows it (MX-023).
    log(socket_buffer_note(socket_buffers(args.rcvbuf, args.sndbuf))[0])
    if lay:
        log("mx agent: layered -- %d layers of %d peers%s, dwell %gs, cycle "
            "%s; starting in layer %d"
            % (lay.layers, lay.peers, ", equal layers" if lay.fill else "",
               lay.dwell, fmt_secs(lay.cycle()),
               int((time.time() + 0.01) // lay.dwell) % lay.layers))

    deadline = time.monotonic() + args.duration if args.duration > 0 else None
    interval = args.interval
    next_tick = time.monotonic() + interval
    # Wait a little past the tick for stragglers, rather than reporting a
    # window with one worker's numbers missing -- which would read as a
    # host that stopped serving.
    grace = resolve_grace(interval, nworkers)
    pending, seen = [], set()

    while not stop.is_set():
        try:
            pending.append(queue.get(timeout=0.2))
            seen.add(pending[-1].wid)
        except Empty:
            pass
        now = time.monotonic()
        live = sum(1 for p in procs if p.is_alive()) or len(procs)
        if now >= next_tick and (len(seen) >= live or now >= next_tick + grace):
            if pending:
                reporter.tick(pending, complete=len(seen) >= live)
                pending, seen = [], set()
            next_tick = now + interval if now > next_tick + interval \
                else next_tick + interval
        if deadline is not None and now >= deadline:
            break
        if not any(p.is_alive() for p in procs):
            break

    stop.set()
    for p in procs:
        p.join(timeout=5)
    for p in procs:
        if p.is_alive():
            p.terminate()
    # Whatever the workers managed to report on their way out. This one is
    # never treated as complete: the run is ending, workers stop at
    # slightly different moments, and a partial sum here would look like a
    # cliff in the last interval of every run.
    pending.extend(_drain(queue))
    if pending:
        reporter.tick(pending, complete=False)
    queue.close()
    log("mx agent: stopped")
    return 0


def _drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except Empty:
            break
        except (OSError, ValueError):             # queue closed under us
            break
    return out


# ---------------------------------------------------------------------------
# Fleet: ssh fan-out
# ---------------------------------------------------------------------------

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


def check_remote_dir(path):
    """Refuse a --remote-dir no host could use, before anything runs.

    A leading `~` is never expanded: the snippets quote the path, so `mkdir
    -p '~/mx'` makes a directory named `~` in the login directory while scp
    puts the files in the real ~/mx, and nothing lines up (MX-004). A
    relative path already means the same thing to ssh and scp -- the login
    directory -- so that is the form to suggest. An empty path, or `/`,
    cannot be a working directory that `mx clean` then removes. A leading
    `-` reached mkdir, cd and rm as an option (MX-007): `./-x` says the same
    thing and is not one.
    """
    if not path:
        die("--remote-dir is empty")
    if path.startswith("-"):
        die("--remote-dir %s: a path that starts with '-' is read as an "
            "option on the hosts -- give it as ./%s" % (path, path))
    if path.startswith("~"):
        rest = path[2:] if path.startswith("~/") else ""
        die("--remote-dir %s: a '~' is not expanded on the hosts. Give an "
            "absolute path, or one relative to the login directory%s"
            % (path, " (--remote-dir %s)" % rest if rest.strip("/") else ""))
    if os.path.normpath(path) in ("/", "//"):
        die("--remote-dir %s: that is the root directory -- mx needs a "
            "directory of its own" % path)
    return path


def check_user(user):
    """Refuse an ssh user that ssh would take for an option (MX-007): the
    target is `user@addr`, so `--user=-oProxyCommand=...` was one."""
    if user and user.startswith("-"):
        die("--user %s: a user name cannot start with '-' -- ssh would read "
            "it as an option" % user)
    return user


class Fleet(object):
    def __init__(self, matrix, args):
        self.matrix = matrix
        self.user = check_user(args.user)
        self.jobs = max(1, args.jobs)
        self.dir = check_remote_dir(args.remote_dir)
        self.python = args.python
        self.ssh = (args.ssh or "ssh").split()
        self.scp = (args.scp or "scp").split()
        self.dry_run = getattr(args, "dry_run", False)
        # --allow-shared-remote-dir: a group-writable --remote-dir is let
        # through (MX-006); every other check of `_dir_guard` still holds.
        self.shared = bool(getattr(args, "allow_shared_remote_dir", False))

    def target(self, host):
        addr = self.matrix.addrs[host]
        return "%s@%s" % (self.user, addr) if self.user else addr

    def rpath(self, name):
        return "%s/%s" % (self.dir, name)

    # Every ssh and scp command ends its options with `--`, so nothing after
    # it -- the target, the snippet, a local path -- can be read as one. ssh
    # goes back to reading options after the host unless it has seen `--`.
    def sh(self, host, script, timeout=120):
        """Run a shell snippet on one host. Returns (rc, output)."""
        cmd = self.ssh + SSH_OPTS + ["--", self.target(host), script]
        return self._run(cmd, timeout)

    def push(self, host, local_paths, remote_name=None, timeout=300):
        dest = "%s:%s" % (self.target(host), self.rpath(remote_name or ""))
        cmd = self.scp + SSH_OPTS + ["-q", "--"] + list(local_paths) + [dest]
        return self._run(cmd, timeout)

    def pull(self, host, remote_name, local_path, timeout=300):
        src = "%s:%s" % (self.target(host), self.rpath(remote_name))
        cmd = self.scp + SSH_OPTS + ["-q", "--", src, local_path]
        return self._run(cmd, timeout)

    def _run(self, cmd, timeout):
        if self.dry_run:
            return 0, "DRY-RUN %s" % " ".join(shlex.quote(c) for c in cmd)
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL,
                                 universal_newlines=True)
            out, _ = p.communicate(timeout=timeout)
            return p.returncode, (out or "").strip()
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            return 124, "timed out after %ss" % timeout
        except OSError as exc:
            return 127, str(exc)

    def each(self, fn, label=None, quiet=False, hosts=None):
        """Run fn(host) on every host, at most --jobs at a time.

        fn returns (rc, text). Output is printed host-prefixed in matrix
        order (not completion order, so runs are diffable), and the
        number of failures is returned. `hosts` narrows the run to a
        subset -- what `mx reload` acts on when only some hosts changed.
        """
        hosts = list(hosts) if hosts is not None else self.matrix.hosts
        if label:
            log("[mx] %s on %s" % (label, plural(len(hosts), "host")))
        with ThreadPoolExecutor(max_workers=self.jobs) as pool:
            results = list(pool.map(fn, hosts))
        width = max(len(h) for h in hosts)
        failed = []
        for host, (rc, text) in zip(hosts, results):
            if rc != 0:
                failed.append(host)
            if quiet and rc == 0:
                continue
            for line in (text or "").splitlines() or [""]:
                log("  %-*s  %s" % (width, host, line))
        if failed:
            log("[mx] FAILED on %d/%s: %s"
                % (len(failed), plural(len(hosts), "host"), " ".join(failed)))
        return len(failed)


def _agent_source():
    """This file, resolved through any symlink -- it is what gets copied
    to the hosts, so the fleet always runs exactly this version."""
    return os.path.realpath(os.path.abspath(__file__))


def _agent_flags(args):
    flags = ["--interval", "%g" % args.interval]
    if args.duration:
        flags += ["--duration", "%g" % args.duration]
    if args.workers and args.workers != "auto":
        flags += ["--workers", str(args.workers)]
    if getattr(args, "streams", 1) and args.streams != 1:
        flags += ["--streams", str(args.streams)]
    if args.bind:
        flags += ["--bind", args.bind]
    if args.sndbuf:
        flags += ["--sndbuf", str(args.sndbuf)]
    if args.rcvbuf:
        flags += ["--rcvbuf", str(args.rcvbuf)]
    if args.disk_size and args.disk_size != DEFAULT_DISK_SIZE:
        flags += ["--disk-size", str(args.disk_size)]
    if getattr(args, "disk_depth", 1) != 1:
        flags += ["--disk-depth", str(args.disk_depth)]
    return flags


# What an mx agent's command line always carries, whatever the agent file is
# called -- `mx.py` from a checkout or a wheel, or `mx` copied out on its own
# -- because `start` launches every one as `<python> <file> agent --matrix
# matrix.csv --host ...`. Matching on the file name instead missed a renamed
# agent altogether, and matched any command that merely mentioned
# "mx.py agent" (`less mx.py agent.log`). Both patterns are written so the
# snippet holding them is not itself a match: the bracketed space and dot,
# and the escaped spaces, are not what they match.
AGENT_RE = "[ ]agent --matrix matrix[.]csv "
AGENT_GLOB = "*\\ agent\\ --matrix\\ matrix[.]csv\\ *"
PGREP = "pgrep -f '%s'" % AGENT_RE

# Which mx agents are this run's. The name is no help -- every matrix's agent
# is `mx.py agent`, and two matrices can run on one host out of different
# --remote-dirs -- but the agent is started with `cd "$d"` and relative
# paths, so its working directory is the remote dir, and its forked workers
# inherit it. `_mx_ours DIR` prints the pid of every mx agent whose
# /proc/PID/cwd is DIR, which must already be resolved (`pwd -P`). A
# directory removed under a live agent reads back as "DIR (deleted)", which
# is how `clean` still sees one after its `rm -rf`. Reading another
# process's cwd needs the same user or root; the agents run as the ssh user,
# so they are readable to the snippets that started them.
#
# It walks /proc itself rather than asking pgrep: a slim host or container
# has no procps, and there `$(pgrep ...)` is quietly empty -- every lost pid
# file would read as "not running" and nothing would be stopped. The command
# line is matched with AGENT_GLOB, which the shell running this (it has the
# pattern in its own argv) does not match; it skips $$ as well.
#
# `_mx_is_ours PID DIR` is the same test for the one pid agent.pid names,
# and every snippet asks it before trusting that file. A pid file outlives a
# reboot -- /var/tmp is kept across one -- and the number in it can by then
# belong to anything of the ssh user's (anything at all, for root): `kill -0`
# alone took a reused pid for a running agent, so `status` showed it, `start`
# refused, and `stop`, `clean` and `reload` killed it (MX-004). The number is
# also taken only as a plain positive pid: `-1`, `0` or `-PGID` would have
# signalled every process the user can reach, or a whole process group.
# Without /proc the pid file is all there is, and a live pid is trusted.
#
# $proc is /proc unless MX_PROC says otherwise, which the tests use to stand
# in a host with no /proc. `_mx_scoped` says whether this host can tell
# whose agent is whose at all: without /proc it cannot, and the callers
# then refuse rather than guess if `_mx_any` -- pgrep, the only thing left --
# sees an mx agent at all.
#
# `_mx_sweep DIR` stops every agent `_mx_ours` finds: TERM, up to 10 s for
# them to go, then KILL. It leaves $_swept empty, `stopped` or `killed`.
# stop, clean and reload run it after the pid file's agent is dealt with, so
# an agent the pid file does not name -- started while the file was lost,
# or by two starts at once -- is not left running (MX-007).
#
# `_mx_lock` lets one start or reload at a time into this directory: it is
# what keeps two at once from both finding nothing running and both
# launching. It is flock(1) on the directory itself, so there is no lock
# file to leave behind, and it is let go when the snippet's shell exits,
# however it exits. The agent is launched with `9<&-` so it does not hold
# the lock for its whole run. A host without flock, or a directory that
# cannot be locked, goes on without it. start and reload call it after `cd`.
#
# `_mx_running DIR` says whether this directory's agent is running, by its
# pid file or, with that lost, by the search, and prints the refusal start
# gives. start asks it under the lock at three points: before it moves a
# copy into place, before it prepares a data file, and before it launches,
# so a second start on a running fleet changes nothing there (MX-010). It
# runs in the directory, so the pid file is found by its own name. The first
# two take the lock with `_mx_trylock`, which returns where `_mx_lock`
# exits, so a host whose lock another start holds is refused there like a
# running one, and the start goes on with the others.
#
# None of this can see the snippet that runs it, because no snippet holds
# an agent's command line as text: `_launch_cmd` gives the matrix's name
# through a variable. Were it there, every subshell `$(...)` forks -- same
# command line, same working directory, a pid that is not $$ -- would be
# taken for an agent of this directory.
UNSCOPED = ("an mx agent is running but agent.pid is gone and there is no "
            "/proc to tell whether it is this run's -- kill it by hand")
OURS_FN = """
proc=${MX_PROC:-/proc}
_mx_scoped() { readlink "$proc/$$/cwd" >/dev/null 2>&1; }
_mx_any() { """ + PGREP + """ >/dev/null 2>&1; }
_mx_ours() {
    [ -n "$1" ] || return 0
    for _e in "$proc"/[0-9]*; do
        _p=${_e##*/}
        [ "$_p" = "$$" ] && continue
        _c=$(readlink "$_e/cwd" 2>/dev/null) || continue
        [ "$_c" = "$1" ] || [ "$_c" = "$1 (deleted)" ] || continue
        # Braced: a process gone since its cwd was read has no cmdline, and
        # the shell reports a failed < itself, before a 2>/dev/null after
        # it would take effect (MX-024).
        _a=$({ tr '\\0' ' ' < "$_e/cmdline"; } 2>/dev/null)
        case "$_a" in
            """ + AGENT_GLOB + """) echo "$_p" ;;
        esac
    done
}
_mx_is_ours() {
    case "$1" in ''|*[!0-9]*|0*|1) return 1 ;; esac
    kill -0 "$1" 2>/dev/null || return 1
    _mx_scoped || return 0
    _c=$(readlink "$proc/$1/cwd" 2>/dev/null) || return 1
    [ -n "$2" ] || return 1
    [ "$_c" = "$2" ] || [ "$_c" = "$2 (deleted)" ] || return 1
    _a=$({ tr '\\0' ' ' < "$proc/$1/cmdline"; } 2>/dev/null)
    case "$_a" in
        """ + AGENT_GLOB + """) return 0 ;;
    esac
    return 1
}
_mx_sweep() {
    _swept=""
    _o=$(_mx_ours "$1")
    [ -n "$_o" ] || return 0
    # $_o unquoted on purpose: a list of pids, one a word.
    kill -TERM $_o 2>/dev/null
    _swept=stopped
    _i=0
    while [ $_i -lt 20 ]; do
        [ -n "$(_mx_ours "$1")" ] || return 0
        sleep 0.5
        _i=$((_i+1))
    done
    _o=$(_mx_ours "$1")
    if [ -n "$_o" ]; then
        kill -KILL $_o 2>/dev/null
        _swept=killed
    fi
}
_mx_trylock() {
    command -v flock >/dev/null 2>&1 || return 0
    [ -r . ] || return 0
    exec 9<.
    flock -n -E 75 9 2>/dev/null
    [ $? -eq 75 ] || return 0
    echo 'another mx start or reload is running in this directory -- let it finish, then mx status'
    return 1
}
_mx_lock() { _mx_trylock || exit 1; }
_mx_running() {
    if [ -f """ + PID_NAME + """ ] && _mx_is_ours "$(cat """ + PID_NAME + """ 2>/dev/null)" "$1"; then
        echo 'already running -- mx stop first'
        return 0
    fi
    _mx_scoped || return 1
    _o=$(_mx_ours "$1")
    [ -n "$_o" ] || return 1
    # One line: the list unquoted on purpose, one pid a word.
    echo "already running, though """ + PID_NAME + """ is lost (pid $(echo $_o)) -- mx stop first"
    return 0
}
"""


# The guard on --remote-dir (MX-006). The default /var/tmp/mx sits in a
# world-writable sticky directory, so any user on a host can make it first.
# Whoever owns it, or can write to it, can swap mx.py between deploy and
# start (separate ssh round trips) and so run their code as the ssh user,
# plant an agent.pid, or leave a symlink where scp writes. So before mx
# writes to it, runs from it, signals what its pid file names, or deletes
# in it, each host checks that it is:
#   * a real directory -- not a symlink (a trailing slash is dropped first,
#     so `link/` is the link), not a file;
#   * owned by the ssh user (`id -u` there);
#   * writable by nobody else: no group-write, no other-write bit.
#     --allow-shared-remote-dir (MX_ALLOW_SHARED_REMOTE_DIR=1) lifts the
#     group-write rule only, for a directory a group shares on purpose; the
#     symlink, owner and other-write rules always hold.
# `ls -ldn` rather than stat, whose flags differ between GNU and BSD.
# Missing is not refused here: start makes it (mkdir -m 700), and stop,
# clean and status report it as never deployed, as they always did. The
# same check as iperf_orchestrator's `_remote_dir_guard` (IO-003).
DIR_CHECK_FN = """
_mx_dir_check() {
    _mx_bad=""
    if [ -L "$1" ] || { [ -e "$1" ] && [ ! -d "$1" ]; }; then
        _mx_bad="$1 is a symlink or not a directory ($(ls -ld -- "$1" 2>/dev/null | cut -c1-10))"
        return 1
    fi
    [ -d "$1" ] || return 0
    _mx_dm=$(ls -ldn -- "$1" | awk 'NR==1 {print $1}')
    _mx_du=$(ls -ldn -- "$1" | awk 'NR==1 {print $3}')
    _mx_dn=$(ls -ld -- "$1" | awk 'NR==1 {print $3}')
    _mx_id=$(id -u)
    _mx_why=""
    [ "$_mx_du" = "$_mx_id" ] || _mx_why="it is not owned by the ssh user"
    case "$_mx_dm" in
        ????????w*) _mx_why="${_mx_why:+$_mx_why; }others can write to it" ;;
    esac
    if [ "$_mx_shared" != 1 ]; then
        case "$_mx_dm" in
            ?????w*) _mx_why="${_mx_why:+$_mx_why; }its group can write to it" ;;
        esac
    fi
    [ -n "$_mx_why" ] || return 0
    _mx_bad="$1 is owned by $_mx_dn (uid $_mx_du), mode $_mx_dm; the ssh user is uid $_mx_id: $_mx_why"
    return 1
}
"""

REFUSED_HOW = ("mx will not deploy to it, run from it, stop what it names "
               "or clean it: remove it, chmod go-w it, or pick another "
               "--remote-dir (a group-shared one needs "
               "--allow-shared-remote-dir)")


def _dir_path(rdir):
    """--remote-dir with any trailing slash dropped: `link/` names the
    directory a symlink points to, and it is the link that is checked."""
    return rdir.rstrip("/") or rdir


def _dir_guard(fleet, create=False):
    """Shell that refuses this host's --remote-dir unless it is safe to use
    (`DIR_CHECK_FN`), printing one REFUSED line naming the directory, its
    owner and its mode, and exiting 1 so nothing after it runs. With
    `create`, a directory that does not exist yet is made first, mode 700
    (its missing parents get the login shell's umask)."""
    d = shlex.quote(_dir_path(fleet.dir))
    s = DIR_CHECK_FN + "_mx_shared=%s\n" % ("1" if fleet.shared else "0")
    if create:
        s += ("if [ ! -e %s ] && [ ! -L %s ]; then\n"
              "    mkdir -p -m 700 -- %s || { echo 'could not create "
              "--remote-dir'; exit 1; }\n"
              "fi\n" % (d, d, d))
    s += ("_mx_dir_check %s || { echo \"REFUSED: --remote-dir $_mx_bad. "
          "%s\"; exit 1; }\n" % (d, REFUSED_HOW))
    return s


# What deploy copies into: a directory of mx's own inside --remote-dir,
# made private, whose contents are then renamed over the real names. scp
# follows a symlink at the name it writes to, so a symlink planted at
# mx.py (possible in a group-shared directory) would have it overwrite the
# file the link points to; rm -f then mv replaces the link instead. A
# glob, so it goes in unquoted; `clean` removes any a cut-short deploy left.
STAGE_PREFIX = ".mx-stage."
STAGE_GLOB = ".mx-stage.*"   # a leading dot only an explicit "." matches


DEPLOY_RUNNING = 3     # what _deploy and start's disk step return for a host
                       # whose agent is running, when asked to refuse one


def _deploy(fleet, host, local_paths, refuse_running=False):
    """Copy `local_paths` into --remote-dir on `host`, making the directory
    if need be, each under its own basename. Returns (rc, error text).

    The files are copied into a staging directory first and moved into
    place in one step. With `refuse_running` -- what start asks -- that step
    takes the directory's lock and moves nothing while its agent runs, or
    while another start or reload holds the lock: the staging directory is
    removed and (DEPLOY_RUNNING, the refusal) returned, so a second start
    leaves a running fleet's files as they were (MX-010). The host is then
    refused where the agents start, and the others go on: two starts at once
    still leave one agent on every host, whichever start launched it.
    reload does not ask: it copies to the hosts it is about to restart."""
    stage = STAGE_PREFIX + "%d.%s" % (os.getpid(), os.urandom(4).hex())
    names = [os.path.basename(p) for p in local_paths]
    d = shlex.quote(_dir_path(fleet.dir))
    rc, out = fleet.sh(host, _dir_guard(fleet, create=True)
                       + "cd %s && mkdir -m 700 -- %s\n" % (d, stage))
    if rc != 0:
        return rc, out if out.startswith("REFUSED") else "mkdir failed: %s" % out
    shown = [out]                 # what a --dry-run would have sent (MX-014)
    rc, out = fleet.push(host, local_paths, stage + "/")
    shown.append(out)
    if rc != 0:
        fleet.sh(host, _dir_guard(fleet) + "cd %s && rm -rf -- %s\n"
                 % (d, stage))
        return rc, "copy failed: %s" % out
    moves = " && ".join("rm -f -- %s && mv -f -- %s/%s %s"
                        % (shlex.quote(n), stage, shlex.quote(n),
                           shlex.quote(n)) for n in names)
    check = ""
    if refuse_running:
        check = ("if ! _mx_trylock || _mx_running \"$(pwd -P)\"; then "
                 "rm -rf -- %s; exit %d; fi\n" % (stage, DEPLOY_RUNNING))
    rc, out = fleet.sh(host, _dir_guard(fleet)
                       + (OURS_FN if refuse_running else "")
                       + "cd %s || exit 1\n%s%s && rmdir -- %s\n"
                       % (d, check, moves, stage))
    if refuse_running and rc == DEPLOY_RUNNING:
        return rc, out
    if rc != 0:
        fleet.sh(host, _dir_guard(fleet) + "cd %s && rm -rf -- %s\n"
                 % (d, stage))
        return rc, (out if out.startswith(("REFUSED", "another mx start"))
                    else "copy failed: %s" % out)
    return 0, "\n".join(shown + [out]) if fleet.dry_run else ""


def _kill_block(rdir):
    """Shell that stops the agent and leaves $status set, and $r set to the
    resolved remote dir. Falls through in every case -- `clean` appends the
    removal to it, so it must never exit early.

    The pid file is the handle: this run's agent is told to stop, waited
    for, and only it -- and the workers it forked -- killed if it will not
    go. It is trusted only once `_mx_is_ours` says the pid is an mx agent
    running out of this directory: a stale file naming a reused pid falls
    through to the search below, and kills nothing that is not an agent. A
    host running two matrices out of different --remote-dirs at once
    keeps the other one running.

    Then every other agent running out of this directory is stopped too
    (`_mx_sweep`, by working directory, never by name): with the pid file
    lost that is the agent itself, and with it present it is an agent the
    file does not name -- one a start launched while the file was lost, which
    stop used to leave running while status said NOT-RUNNING (MX-007). On a
    host with no /proc that cannot be told, so only the pid file's agent is
    stopped, and with that lost nothing is, and $status is `unscoped`.
    """
    return OURS_FN + """
d={d}
status=not-deployed
r=""
if [ -d "$d" ]; then
    r=$(cd "$d" 2>/dev/null && pwd -P)
    status=not-running
    pid=""
    [ -f "$d/{pid}" ] && pid=$(cat "$d/{pid}" 2>/dev/null)
    if _mx_is_ours "$pid" "$r"; then
        kill -TERM "$pid" 2>/dev/null
        status=stopped
        i=0
        while [ $i -lt 20 ]; do
            _mx_is_ours "$pid" "$r" || break
            sleep 0.5
            i=$((i+1))
        done
        if _mx_is_ours "$pid" "$r"; then
            pkill -KILL -P "$pid" 2>/dev/null
            kill -KILL "$pid" 2>/dev/null
            status=killed
        fi
    fi
    if _mx_scoped; then
        _mx_sweep "$r"
        case "$_swept" in
            killed) status=killed ;;
            stopped) [ "$status" = not-running ] && status=stopped ;;
        esac
    elif [ "$status" = not-running ]; then
        _mx_any && status=unscoped
    fi
    rm -f "$d/{pid}"
fi
""".format(d=shlex.quote(rdir), pid=PID_NAME)


def _launch_cmd(fleet, host, flags):
    """Shell that backgrounds one agent, as start and reload launch it.

    It is a *simple* command with all three descriptors redirected: $! is
    then the agent's own pid, and nothing is left holding ssh's channel
    open -- background an `A && B` list instead and ssh hangs until the
    agent exits. `9<&-` keeps it from holding `_mx_lock` for its whole run.
    The matrix's name goes in through $mx_m, not as text, so the snippet
    that holds this is never taken for an agent (see `_mx_sweep`).
    """
    return ("mx_m=%s\n"
            "nohup %s %s agent --matrix \"$mx_m\" --host %s --report %s %s "
            "< /dev/null >> %s 2>&1 9<&- &"
            % (MATRIX_NAME, shlex.quote(fleet.python),
               shlex.quote(os.path.basename(_agent_source())),
               shlex.quote(host), REPORT_NAME,
               " ".join(shlex.quote(f) for f in flags), LOG_NAME))


def _port_check(fleet, host, flags, refused):
    """Shell that refuses to launch while the agent's port is held here, by
    another run's agent or anything else (MX-030). `refused` is the shell to
    run then, after the reason is printed.

    Its own step, before the launch: an agent that found it only for itself
    would, with a big matrix to load, still look started. Only PORT_HELD
    refuses. Anything else -- an older mx.py under --no-deploy, which has no
    --check-port, or a matrix it cannot read -- is the launch's to report."""
    bind = _flag_value(flags, "--bind", "")
    return ("mx_out=$(%s %s agent --check-port --matrix %s --host %s%s 2>&1)\n"
            "if [ $? -eq %d ]; then echo \"$mx_out\"; %s; fi\n"
            % (shlex.quote(fleet.python),
               shlex.quote(os.path.basename(_agent_source())), MATRIX_NAME,
               shlex.quote(host),
               " --bind %s" % shlex.quote(bind) if bind else "",
               PORT_HELD, refused))


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def read_server_list(path):
    if not os.path.isfile(path):
        die("server list not found: %s  (one host per line)" % path)
    hosts = []
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                hosts.append(line)
    if len(hosts) < 2:
        die("%s: need at least 2 servers" % path)
    names = [parse_token(h)[0] for h in hosts]
    dupes = set(n for n in names if names.count(n) > 1)
    if dupes:
        die("%s: duplicate hosts: %s" % (path, ", ".join(sorted(dupes))))
    return hosts


def sparse_edges(n, k, seed):
    """The flow set for --peers: a k-regular random digraph as k rounds of
    a shifted permutation.

    Relabel the hosts by one random permutation p, then round r sends
    p[i] -> p[(i + shift_r) % n] with k distinct nonzero shifts. Every
    round is a permutation, so after k rounds every host has EXACTLY k
    flows out and k in -- the equal-load property is by construction, not
    statistical. Distinct shifts on one relabeling can never produce a
    duplicate edge or a self-loop, and the whole thing replays from the
    seed.

    Returns a set of (src_index, dst_index).
    """
    rng = random.Random(seed)
    relabel = list(range(n))
    rng.shuffle(relabel)
    return shift_edges(relabel, rng.sample(range(1, n), k))


def shift_edges(relabel, shifts):
    """The edges of the given shifts on one relabeling: position i sends
    to position (i + shift) % n, translated back to host indices."""
    n = len(relabel)
    edges = set()
    for shift in shifts:
        for i in range(n):
            edges.add((relabel[i], relabel[(i + shift) % n]))
    return edges


def layer_partition(n, k, seed, fill=False):
    """The layers of `--peers K --dwell T`: ONE permutation shared by every
    layer, and the n-1 nonzero shifts dealt out k at a time.

    The union of all n-1 shifts on one relabeling is the complete digraph,
    every ordered pair exactly once -- so disjoint shift sets make the
    layers edge-disjoint by construction, and a full rotation measures
    every pair exactly once. Independent random matrices per layer would
    instead collide by birthday and leave a tail of pairs never measured.

    The last layer keeps the remainder when k does not divide n-1: fewer
    peers for one dwell, never a pair measured twice or missed. With
    `fill` (--equal-layers) that layer is instead padded back up to k
    with shifts repeated from the front of the deal, so every layer
    carries exactly k and per-host load never dips -- at the price of
    the padded shifts being measured twice per cycle. The pad shifts
    come from other layers, so within any one layer the shifts are still
    distinct: every layer is exactly k-regular either way.

    Returns (relabel, [shift list per layer]).
    """
    rng = random.Random(seed)
    relabel = list(range(n))
    rng.shuffle(relabel)
    shifts = list(range(1, n))
    rng.shuffle(shifts)
    layers = [shifts[i:i + k] for i in range(0, n - 1, k)]
    if fill and len(layers) > 1 and len(layers[-1]) < k:
        layers[-1] = layers[-1] + shifts[:k - len(layers[-1])]
    return relabel, layers


def layered_flow_specs(matrix, me, streams):
    """Every layer's flow specs for this host, derived locally.

    sparse layers are a pure function of (hosts, peers, seed) and every
    host holds the identical host list, so each agent derives the whole
    schedule itself -- one matrix file deploys however many layers it
    rotates through, and there is no control channel to fail.
    """
    lay = matrix.layering
    n = len(matrix.hosts)
    relabel, shift_layers = layer_partition(n, lay.peers, lay.seed, lay.fill)
    pos = [0] * n
    for i, h in enumerate(relabel):
        pos[h] = i
    my_pos = pos[matrix.index[me]]
    # Per-pair pps is held constant across layers (so per-host load is
    # flat), and every populated cell of a layered matrix carries that
    # same one value -- any of this host's layer-0 cells is the rate.
    rate = matrix.peers_of(me)[0][1]
    specs = []
    for shifts in shift_layers:
        one = []
        for shift in shifts:
            peer = matrix.hosts[relabel[(my_pos + shift) % n]]
            addr, port = matrix.endpoint(peer)
            per_stream = rate if rate == float("inf") else rate / streams
            for s in range(streams):
                one.append((peer, addr, port, per_stream, s))
        specs.append(one)
    # Layer 0 must be exactly what the grid in the file says, or the
    # header and the body have drifted apart (a hand edit): refuse rather
    # than run a schedule half the fleet would disagree with.
    body = set(p for p, _r in matrix.peers_of(me))
    derived = set(s[0] for s in specs[0])
    if body != derived:
        die("%s: the grid does not match its layers header (edited by "
            "hand?) -- regenerate with `mx gen --peers %d --dwell %g "
            "--seed %d`" % (matrix.path, lay.peers, lay.dwell, lay.seed))
    return specs


def cmd_gen(args):
    tokens = read_server_list(args.servers)
    n = len(tokens)
    tx_size = check_size("--tx-size", args.tx_size)
    rx_size = check_size("--rx-size", args.rx_size)

    peers = n - 1
    edges = None
    seed = None
    nlayers = 1
    if args.dwell is not None and args.peers is None:
        die("--dwell rotates a --peers matrix through its layers; it needs "
            "--peers K to say how many flows each layer carries")
    if args.equal_layers and args.dwell is None:
        die("--equal-layers pads the rotation's remainder layer; it only "
            "means something with --peers K --dwell T")
    if args.peers is not None:
        if not 1 <= args.peers <= n - 1:
            die("--peers must be between 1 and %d for %d hosts (got %d)"
                % (n - 1, n, args.peers))
        peers = args.peers
        seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2 ** 32)
        if args.dwell is not None:
            if seed < 0:
                die("--seed must be non-negative for a layered matrix")
            if args.dwell < 1.0:
                die("--dwell below 1 second cannot be measured: the report "
                    "interval is the floor, and a layer needs a few clean "
                    "intervals to mean anything (3x the interval is a good "
                    "dwell; the default interval is %gs)" % DEFAULT_INTERVAL)
            # The layer count is derived, never chosen: that is the hard
            # guarantee that a full cycle covers every ordered pair
            # exactly once, with no pair repeated and none missed.
            nlayers = -(-(n - 1) // peers)
            if nlayers < 2:
                die("--peers %d already reaches all %d peers in one layer; "
                    "--dwell has nothing to rotate. Lower --peers, or drop "
                    "--dwell for a fixed sparse matrix." % (peers, n - 1))
            relabel, shift_layers = layer_partition(n, peers, seed,
                                                    args.equal_layers)
            edges = shift_edges(relabel, shift_layers[0])
        elif peers < n - 1:
            edges = sparse_edges(n, peers, seed)

    if args.pps is not None:
        cell = args.pps
        if cell <= 0:
            die("--pps must be greater than 0 (or 'max' for unpaced)")
    elif args.gbps is not None:
        if args.gbps <= 0:
            die("--gbps must be greater than 0")
        # Per-host egress budget in wire bits, split across its peers --
        # fewer peers means fatter flows, same per-host total.
        per_host_pps = args.gbps * 1e9 / ((tx_size + WIRE_OVERHEAD) * 8.0)
        cell = per_host_pps / peers
    else:
        cell = 10000.0

    if cell == float("inf"):
        text = "max"
    elif cell >= 100:
        text = "%.0f" % cell
    else:
        # Keep the precision that matters at low rates: rounding 0.4 pps
        # to "0" would silently delete the flow.
        text = "%.3f" % cell

    def cell_for(si, di):
        if si == di:
            return ""
        if edges is not None and (si, di) not in edges:
            return ""
        return text

    extra = ""
    if args.peers is not None:
        extra = ("# peers=%d seed=%d -- k-regular shuffle: every host sends to "
                 "and receives from exactly %s\n"
                 % (peers, seed, plural(peers, "other")))
    if nlayers > 1:
        extra += ("# layers=%d dwell=%g%s -- disjoint-shift layers on that "
                  "one shuffle: the grid below\n"
                  "#   is layer 0; every agent derives layer "
                  "(walltime // dwell) %% layers itself,\n"
                  "#   and one full cycle measures every ordered pair %s\n"
                  % (nlayers, args.dwell,
                     " fill=1" if args.equal_layers else "",
                     "at least once (the remainder\n#   layer is padded "
                     "with repeats, so every layer carries exactly the "
                     "same load)" if args.equal_layers else "exactly once"))
    write_matrix(args.output, tokens, cell_for, tx_size, rx_size, args.port,
                 extra_comment=extra, disk=args.disk)
    if args.output == "-":
        return 0

    nflows = n * peers
    log("wrote %s" % args.output)
    log("  %d hosts, %d flows, %d bytes out -> %d bytes back"
        % (n, nflows, tx_size, rx_size))
    if edges is not None:
        log("  shape    : k-regular shuffle, %s per host (seed %d -- "
            "reuse --seed %d to replay)" % (plural(peers, "peer"), seed, seed))
    if nlayers > 1:
        last = (n - 1) - peers * (nlayers - 1)
        cycle = nlayers * args.dwell
        log("  layers   : %d, held %gs each -- every ordered pair measured "
            "%s per %s cycle"
            % (nlayers, args.dwell,
               "at least once" if args.equal_layers and last != peers
               else "exactly once", fmt_secs(cycle)))
        if last != peers and args.equal_layers:
            pad = peers - last
            log("             every layer carries exactly %s per host "
                "(--equal-layers): the last\n"
                "             layer's %s padded with %s, so %s\n"
                "             per host measured twice per cycle and the "
                "load never dips"
                % (plural(peers, "peer"),
                   plural(last, "leftover shift")
                   + (" is" if last == 1 else " are"),
                   plural(pad, "repeat"),
                   "that pair is" if pad == 1 else "those %d pairs are" % pad))
        elif last != peers:
            log("             the last layer carries the remainder: %d "
                "peer%s per host instead of %d (use\n"
                "             --equal-layers to pad it with repeats and "
                "hold the load flat)"
                % (last, "" if last == 1 else "s", peers))
        elif args.equal_layers:
            log("             --equal-layers: %d divides %d evenly, so "
                "there is nothing to pad" % (peers, n - 1))
        log("             dwell must be a whole multiple of the agents' "
            "--interval (default %gs); `mx start` checks" % DEFAULT_INTERVAL)
    if cell == float("inf"):
        log("  rate: unpaced (send as fast as each host can)")
    else:
        eg = cell * peers
        log("  per pair : %s" % fmt_pps(cell))
        log("  per host : %s out, %s back in -- every host identical"
            % (fmt_pps(eg), fmt_pps(eg)))
        log("             %s out on the wire (%s payload)"
            % (fmt_gbps(wire_bps(eg, tx_size)), fmt_gbps(payload_bps(eg, tx_size))))
        log("             %s back on the wire (%s payload)"
            % (fmt_gbps(wire_bps(eg, rx_size)), fmt_gbps(payload_bps(eg, rx_size))))
        log("  fleet    : %s offered" % fmt_pps(cell * nflows))
    if args.disk != "off":
        log("  disk     : %s" % DISK_SENTENCE[args.disk])
        probe = Matrix(None, [], {}, {}, {}, tx_size, rx_size, args.port,
                       disk=args.disk)
        if not any(disk_load(probe, 1.0, 1.0)):
            log("             ...but those payloads are header-only (%d "
                "bytes), so there is nothing to put on disk: raise %s"
                % (HDR_SIZE, {"requests": "--tx-size", "replies": "--rx-size"}
                   .get(args.disk, "--tx-size or --rx-size")))
        elif cell != float("inf"):
            rd_ops, rd_b, wr_ops, wr_b = disk_load(probe, cell * peers,
                                                   cell * peers)
            log("             per host %s IOPS / %s read, %s IOPS / %s "
                "written" % (fmt_count(rd_ops), fmt_bytes_rate(rd_b),
                             fmt_count(wr_ops), fmt_bytes_rate(wr_b)))
            log("             (whole %d-byte blocks, random offsets; "
                "`mx check` has it per host)" % DISK_BLOCK)
    log("")
    log("next: mx check --nic-gbps 25     # will the NICs take it?")
    log("      mx start                   # deploy and run it")
    return 0


def cmd_check(args):
    m = load_matrix(args.matrix)
    egress_pps = dict((h, 0.0) for h in m.hosts)
    ingress_pps = dict((h, 0.0) for h in m.hosts)
    unpaced = 0
    for (s, d), pps in m.rates.items():
        if pps == float("inf"):
            unpaced += 1
            continue
        # A request out is a reply back, and vice versa: both directions
        # carry the same packet rate, only the sizes differ.
        egress_pps[s] += pps
        ingress_pps[d] += pps

    log("matrix %s: %s, %s, %d bytes out -> %d bytes back, port %d"
        % (m.path, plural(len(m.hosts), "host"), plural(len(m.rates), "flow"),
           m.tx_size, m.rx_size, m.port))
    if m.layering:
        lay = m.layering
        # The grid is layer 0, so every per-host figure below is one
        # layer's load -- which is the whole point: it never gets bigger,
        # the rotation only changes WHO carries it.
        log("  layered: %d layers of %s, dwell %gs -- the loads below "
            "are one layer's, held constant while the pairs rotate; every "
            "ordered pair is measured %s per %s cycle"
            % (lay.layers, plural(lay.peers, "peer"), lay.dwell,
               "at least once (equal layers)" if lay.fill else "once",
               fmt_secs(lay.cycle())))
    capped = bool(args.nic_gbps or args.nic_mpps)
    if unpaced and unpaced == len(m.rates):
        # Every flow unpaced: there is no load to tabulate or to hold
        # against a cap, and a table of 0 pps followed by "admissible"
        # said the opposite (MX-018).
        log("  every flow is unpaced ('max'): the offered load is whatever "
            "the senders manage, so there is no load here to tabulate%s"
            % (", or to check against the caps you gave" if capped else ""))
        log("  run it and read `mx summarize` for what the hosts carried")
        return 0
    if unpaced:
        log("  %d of %d flows are unpaced ('max'): the loads below leave them "
            "out, so they are the paced flows' alone" % (unpaced, len(m.rates)))

    rows = []
    for h in m.hosts:
        out_pps, in_pps = egress_pps[h], ingress_pps[h]
        # Out: requests this host sends + replies it owes its callers.
        out_bps = wire_bps(out_pps, m.tx_size) + wire_bps(in_pps, m.rx_size)
        in_bps = wire_bps(in_pps, m.tx_size) + wire_bps(out_pps, m.rx_size)
        rows.append((h, out_pps + in_pps, out_bps, in_bps))
    rows.sort(key=lambda r: -max(r[2], r[3]))

    log("")
    log("  %-24s %12s %14s %14s" % ("host", "packets/s", "out (wire)", "in (wire)"))
    for h, pps, out_bps, in_bps in rows[:args.top]:
        log("  %-24s %12s %14s %14s"
            % (h, fmt_pps(pps), fmt_gbps(out_bps), fmt_gbps(in_bps)))
    if len(rows) > args.top:
        log("  ... %d more (raise --top)" % (len(rows) - args.top))

    if m.disk != "off":
        # The disk's share of the same arithmetic: every payload that goes
        # disk to disk is one read where it leaves and one write where it
        # lands, in whole blocks.
        log("")
        log("  disk=%s: %s, in whole %d-byte blocks at random offsets"
            % (m.disk, DISK_SENTENCE[m.disk], DISK_BLOCK))
        drows = []
        for h in m.hosts:
            rd_ops, rd_b, wr_ops, wr_b = disk_load(m, egress_pps[h],
                                                   ingress_pps[h])
            drows.append((h, rd_ops, rd_b, wr_ops, wr_b))
        drows.sort(key=lambda r: -(r[1] + r[3]))
        if not any(disk_load(m, 1.0, 1.0)):
            log("  ...but those payloads are header-only (%d bytes): no "
                "disk work at all" % HDR_SIZE)
        else:
            log("  %-24s %12s %12s %12s %12s"
                % ("host", "read IOPS", "read", "write IOPS", "write"))
            for h, rd_ops, rd_b, wr_ops, wr_b in drows[:args.top]:
                log("  %-24s %12s %12s %12s %12s"
                    % (h, fmt_count(rd_ops), fmt_bytes_rate(rd_b),
                       fmt_count(wr_ops), fmt_bytes_rate(wr_b)))
            if len(drows) > args.top:
                log("  ... %d more (raise --top)" % (len(drows) - args.top))
            log("  each agent worker keeps --disk-depth I/Os in flight (1 "
                "unless raised), so a host's queue depth is --workers x "
                "--disk-depth; a high-latency disk needs it deep")

    # A host over both caps is one host over the caps, not two (MX-018).
    over = []
    lines = []
    if capped:
        cap_bps = (args.nic_gbps or 0) * 1e9
        cap_pps = (args.nic_mpps or 0) * 1e6
        for h, pps, out_bps, in_bps in rows:
            if cap_bps and max(out_bps, in_bps) > cap_bps:
                lines.append("  OVER CAPACITY %s: %s out / %s in > %s NIC"
                             % (h, fmt_gbps(out_bps), fmt_gbps(in_bps),
                                fmt_gbps(cap_bps)))
                over.append(h)
            if cap_pps and pps > cap_pps:
                lines.append("  OVER CAPACITY %s: %s > %s NIC packet rate"
                             % (h, fmt_pps(pps), fmt_pps(cap_pps)))
                over.append(h)
    if lines:
        log("")
        for line in lines:
            log(line)

    total_pps = sum(v for v in egress_pps.values())
    log("")
    log("  fleet offered: %s requests + the same rate in replies%s"
        % (fmt_pps(total_pps), ", and the unpaced flows" if unpaced else ""))
    if over:
        log("  NOT admissible: %d host(s) over the caps you gave"
            % len(set(over)))
        log("  fix it: lower --pps in `mx gen`, or shrink --tx-size/--rx-size")
        return 1
    if capped:
        log("  admissible against the caps you gave%s"
            % (", for the paced flows" if unpaced else ""))
    else:
        log("  no caps given -- pass --nic-gbps and/or --nic-mpps to check them")
    log("")
    # As resolve_workers chooses them: one per core up to MAX_AUTO_WORKERS,
    # and never more than the host's flows + 1 (MX-018).
    _wrap("  note: ", "one agent worker process sustains roughly %s of "
          "request+reply. `--workers auto` (the default) runs one per core, "
          "up to %d, and no more than a host's flows + 1 (`--streams` adds "
          "flows), so a host's own ceiling is about %s x the smallest of "
          "those." % (fmt_pps(WORKER_PPS), MAX_AUTO_WORKERS,
                      fmt_pps(WORKER_PPS)))
    return 0


def _probe_bind_ips(fleet, spec):
    """Resolve the --bind pattern ON EVERY HOST: same substring match
    against that host's own `ip -o -4 addr show`. Returns name -> IPv4.

    This is the load-bearing half of --bind, and the same scheme
    iperf-orchestrator uses (its PEER_BIND_IPS / conn_ip): the server
    list carries the login addresses, but pinning traffic to a NIC means
    *targeting* each peer's address on that NIC, not just binding the
    local sockets. Dies listing every host with no match, before a full
    mesh of doomed agents is launched.
    """
    script = ("ip -o -4 addr show 2>/dev/null | grep -F -m1 -- %s | "
              "awk '{print $4}' | cut -d/ -f1" % shlex.quote(spec))
    hosts = fleet.matrix.hosts
    with ThreadPoolExecutor(max_workers=fleet.jobs) as pool:
        results = list(pool.map(lambda h: fleet.sh(h, script, timeout=30),
                                hosts))
    ips, missing = {}, []
    for host, (rc, out) in zip(hosts, results):
        ip = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if rc != 0 or not ip:
            missing.append(host)
        else:
            ips[host] = ip
    if missing:
        die("--bind %r matches no interface on %d host(s): %s -- fix the "
            "pattern (it is substring-matched against `ip -o -4 addr show` "
            "on each host) before starting a mesh that cannot work."
            % (spec, len(missing), " ".join(missing[:10])))
    return ips


def _write_retargeted_matrix(m, addr_of, path):
    """The deployed matrix, with every address replaced by that host's
    data-plane IP. Names, ports, rates and sizes are untouched, so the
    local matrix keeps the login addresses ssh needs."""
    tokens = ["%s=%s:%d" % (h, addr_of[h], m.ports[h]) for h in m.hosts]

    def cell(si, di):
        pps = m.rates.get((m.hosts[si], m.hosts[di]), 0)
        if not pps:
            return ""
        return "max" if pps == float("inf") else "%.3f" % pps

    # The layering header is load-bearing: it is the only place the other
    # layers exist, so dropping it here would silently freeze the fleet
    # in layer 0.
    extra = ""
    if m.layering:
        lay = m.layering
        extra = ("# peers=%d seed=%d layers=%d dwell=%g%s -- layered; the "
                 "grid is layer 0\n"
                 % (lay.peers, lay.seed, lay.layers, lay.dwell,
                    " fill=1" if lay.fill else ""))
    write_matrix(path, tokens, cell, m.tx_size, m.rx_size, m.port,
                 extra_comment=extra, disk=m.disk)


# ---- Is this host still running the matrix on disk? --------------------------
#
# An agent loads its matrix once, at startup: it resolves its peers and forks
# workers with their flows already sharded, and nothing ever re-reads the file.
# So `mx reload` has to answer "did this host's configuration change?" from the
# outside, and the answer has two halves.
#
# The fleet half is a wire contract. A request carries its sender's *index*
# into the matrix host list, and the responder decodes it against a table sized
# by that list -- so adding, removing or reordering a host, or changing any
# address, port or packet size, invalidates every agent at once.
#
# The host half is just that host's own row: who it sends to, and how fast.
# Edit one cell and only that sender has to come back.
#
# Folding the fleet half into every host's digest makes one comparison answer
# both: a header edit flips every host, a single cell flips exactly one.

def _fleet_terms(m):
    terms = ["mx-stamp-v1", "tx=%d" % m.tx_size, "rx=%d" % m.rx_size,
             "port=%d" % m.port]
    # Only when set, so a matrix without --disk fingerprints exactly as it
    # did before the option existed and a fleet's stamps stay valid.
    if m.disk != "off":
        terms.append("disk=%s" % m.disk)
    if m.layering:
        lay = m.layering
        terms.append("rotation=%d,%d,%g,%d,%d"
                     % (lay.peers, lay.layers, lay.dwell, lay.seed,
                        1 if lay.fill else 0))
    for h in m.hosts:
        addr, port = m.endpoint(h)
        terms.append("host=%s,%s,%d" % (h, addr, port))
    return terms


def host_fingerprint(m, host):
    """A short digest of everything the agent on `host` loads from the
    matrix. Equal digests mean restarting it would change nothing."""
    terms = _fleet_terms(m)
    terms.append("me=%s" % host)
    for peer, pps in m.peers_of(host):
        terms.append("flow=%s,%s"
                     % (peer, "max" if pps == float("inf") else "%g" % pps))
    return hashlib.sha256("\n".join(terms).encode("utf-8")).hexdigest()[:16]


class _HostMatrices(object):
    """Fingerprints of the matrices the hosts hold, for a start that sends
    none. Each host's copy is fetched; equal copies are read only once."""

    def __init__(self, fleet):
        self.fleet = fleet
        self.dir = tempfile.mkdtemp(prefix="mx-")
        self.lock = threading.Lock()
        self.loaded = {}                # digest of the file -> Matrix or None

    def fingerprint(self, host):
        """(fingerprint, what a --dry-run shows). The fingerprint is None
        when the host's matrix cannot be had or read: the agent then starts
        with no stamp, which reload reports, rather than with a wrong one."""
        path = os.path.join(self.dir, "%s.csv" % host)
        rc, out = self.fleet.pull(host, MATRIX_NAME, path)
        if self.fleet.dry_run:
            return host_fingerprint(self.fleet.matrix, host), out
        if rc != 0 or not os.path.isfile(path):
            return None, ""
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        with self.lock:
            if digest not in self.loaded:
                try:
                    self.loaded[digest] = load_matrix(path)
                except (SystemExit, ValueError):    # unreadable: it said why
                    self.loaded[digest] = None
            m = self.loaded[digest]
        if m is None or host not in m.index:
            return None, ""
        return host_fingerprint(m, host), ""

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def _stamp_write(fp, flags):
    """Shell that records what this agent was started with. `mx reload` reads
    it back to tell a changed host from an untouched one -- and to restart the
    changed one exactly as it was running."""
    joined = " ".join(shlex.quote(f) for f in flags)
    return ("printf 'fp=%%s\\nflags=%%s\\n' %s %s > %s\n"
            % (shlex.quote(fp), shlex.quote(joined), STAMP_NAME))


def _probe_block(rdir):
    """Shell that reports whether an agent is up here and what it was started
    with -- one round trip per host. With the pid file lost, an agent running
    out of this directory still counts: taken for stopped, it had a second
    agent started beside it (MX-007)."""
    return OURS_FN + """
d={d}
cd "$d" 2>/dev/null || {{ echo 'state=absent'; exit 0; }}
r=$(pwd -P)
if [ -f {pid} ] && _mx_is_ours "$(cat {pid} 2>/dev/null)" "$r"; then
    echo 'state=running'
elif _mx_scoped && [ -n "$(_mx_ours "$r")" ]; then
    echo 'state=running'
else
    echo 'state=stopped'
fi
cat {stamp} 2>/dev/null || true
""".format(d=shlex.quote(rdir), pid=PID_NAME, stamp=STAMP_NAME)


def _parse_stamp(text):
    info = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if "=" in line:
            key, value = line.split("=", 1)
            info[key.strip()] = value.strip()
    return info


def _check_dwell_interval(m, interval):
    """A tick-aligned dwell is what keeps every report row inside a single
    layer. Refuse once, here, rather than deploy a fleet of agents that would
    each warn about blurred boundaries."""
    if not m.layering:
        return
    lay = m.layering
    ratio = lay.dwell / interval
    if lay.dwell < interval or abs(ratio - round(ratio)) > 0.01:
        die("layered matrix: dwell %gs must be a whole multiple of "
            "--interval (%gs) so layer switches land on report ticks. "
            "Try --interval %g."
            % (lay.dwell, interval, lay.dwell / max(1, round(ratio))))


def _stage_matrix(fleet, args, m):
    """The matrix as it will land on the hosts, which is not always the one on
    disk: scp lands a file under its own basename and the agent always looks
    for matrix.csv, and with --bind the copy is retargeted at each host's
    data-plane address. Returns (path, matrix, tmpdir); the matrix returned is
    what the agents actually load, so it is what fingerprints are taken over.
    """
    tmpdir = None
    path = args.matrix
    staged = m
    if getattr(args, "bind", "") and not fleet.dry_run:
        bind_ips = _probe_bind_ips(fleet, args.bind)
        tmpdir = tempfile.mkdtemp(prefix="mx-")
        path = os.path.join(tmpdir, MATRIX_NAME)
        _write_retargeted_matrix(m, bind_ips, path)
        staged = load_matrix(path)
        changed = sum(1 for h in m.hosts if m.addrs[h] != bind_ips[h])
        log("[mx] --bind %r: matrix retargeted at each host's matching "
            "address (%d of %d changed)" % (args.bind, changed, len(m.hosts)))
    elif os.path.basename(path) != MATRIX_NAME:
        tmpdir = tempfile.mkdtemp(prefix="mx-")
        path = os.path.join(tmpdir, MATRIX_NAME)
        shutil.copyfile(args.matrix, path)
    return path, staged, tmpdir


def _flag_value(flags, name, default=None):
    """The value given to `name` in an agent flag list, or `default`."""
    for i, flag in enumerate(flags):
        if flag == name and i + 1 < len(flags):
            return flags[i + 1]
    return default


def _disk_prep_script(fleet, flags, refuse_running=False):
    """Shell that has the agent write its data file, or find it written,
    with the --disk-size the agent itself will be started with. With
    `refuse_running` it writes nothing while this directory's agent runs,
    and exits DEPLOY_RUNNING with the refusal (MX-010)."""
    size = _flag_value(flags, "--disk-size")
    check = ""
    if refuse_running:
        check = OURS_FN + ("cd %s || exit 1\n"
                           "if ! _mx_trylock || _mx_running \"$(pwd -P)\"; "
                           "then exit %d; fi\n"
                           % (shlex.quote(fleet.dir), DEPLOY_RUNNING))
    return _dir_guard(fleet) + check + ("%s%s %s agent --prepare-disk%s"
            % ("" if refuse_running else "cd %s && " % shlex.quote(fleet.dir),
               shlex.quote(fleet.python),
               os.path.basename(_agent_source()),
               " --disk-size %s" % shlex.quote(size) if size else ""))


def _prepare_disks(fleet, flags, refused):
    """Write every host's data file before any agent starts. Done as its own
    step, and waited for, because a host still writing a gigabyte while its
    peers are already sending to it would open the run with loss that is
    nothing to do with the network. Returns the number of failures.

    `refused` maps a host whose agent is running to start's refusal: those
    hosts are left alone, and one found running here is added to it."""
    size = resolve_disk_size(_flag_value(flags, "--disk-size",
                                         DEFAULT_DISK_SIZE))
    script = _disk_prep_script(fleet, flags, refuse_running=True)
    hosts = [h for h in fleet.matrix.hosts if h not in refused]
    if not hosts:
        return 0

    def prep(host):
        rc, out = fleet.sh(host, script, timeout=DISK_PREP_TIMEOUT)
        if rc == DEPLOY_RUNNING:
            refused[host] = out
            return 0, ""
        return rc, out

    return fleet.each(prep, "disk: preparing a %s data file (written once, "
                      "reused by later runs)" % fmt_size(size), hosts=hosts)


def cmd_start(args, started=None):
    """Deploy and start every host's agent. `started`, if given, collects
    the hosts this call started, which `run` stops again if another host
    would not start."""
    m = load_matrix(args.matrix)
    _check_dwell_interval(m, args.interval)
    # Refused here, before anything is copied, rather than by every agent.
    # --streams 0 was never refused at all: it is falsy, so it never reached
    # the agents, and they ran one stream a pair (MX-021).
    resolve_streams(args.streams)
    resolve_disk_size(args.disk_size)
    resolve_disk_depth(args.disk_depth)
    fleet = Fleet(m, args)
    agent_src = _agent_source()
    flags = _agent_flags(args)

    # What the agents will actually load -- retargeted by --bind, if given --
    # and so what their stamps are fingerprints of.
    staged = m
    # A host whose agent is already running, and the refusal it gave: it
    # gets no copy and no data file, and is reported once, where the agents
    # start, as it always was (MX-010).
    refused = {}
    if not args.no_deploy:
        matrix_src, staged, tmpdir = _stage_matrix(fleet, args, m)

        def deploy(host):
            rc, out = _deploy(fleet, host, [agent_src, matrix_src],
                              refuse_running=True)
            if rc == DEPLOY_RUNNING:
                refused[host] = out
                return 0, ""
            if rc == 0 and not fleet.dry_run:
                out = "deployed"
            return rc, out

        # A dry run shows every host's commands, which is all it is for.
        try:
            if fleet.each(deploy, "deploying agent + matrix",
                          quiet=not fleet.dry_run):
                return 1
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    if staged.disk != "off" and _prepare_disks(fleet, flags, refused):
        log("[mx] no agent was started: every host needs its data file first")
        return 1

    # With --no-deploy the agents load the matrix each host already has, so
    # that is the one stamped: stamped with the local file, an edit never
    # sent looked applied to the next reload (MX-031).
    theirs = _HostMatrices(fleet) if args.no_deploy else None

    def start(host):
        if host in refused:
            return 1, refused[host]
        fp, shown = (theirs.fingerprint(host) if theirs
                     else (host_fingerprint(staged, host), ""))
        # Running already is told by the pid file and, with that lost, by
        # the agents running out of this directory: the pid file alone let
        # a second start launch a second agent beside the first (MX-007).
        # The lock makes the check and the launch one step, so two starts
        # at once cannot both find nothing running. The directory is checked
        # again first: what runs is what is in it now (MX-006).
        script = _dir_guard(fleet) + OURS_FN + """
d={d}
cd "$d" 2>/dev/null || {{ echo 'not deployed (drop --no-deploy)'; exit 1; }}
r=$(pwd -P)
_mx_lock
_mx_running "$r" && exit 1
{portcheck}rm -f {log} {report} {pid} {stampfile}
{cmd}
agent_pid=$!
echo "$agent_pid" > {pid}
sleep 0.5
if kill -0 "$agent_pid" 2>/dev/null; then
    {stamp}
    echo started
else
    echo 'died on startup:'
    tail -n 5 {log} 2>/dev/null
    rm -f {pid}
    exit 1
fi
""".format(d=shlex.quote(fleet.dir), pid=PID_NAME, log=LOG_NAME,
           report=REPORT_NAME, cmd=_launch_cmd(fleet, host, flags),
           portcheck=_port_check(fleet, host, flags, "exit 1"),
           stampfile=STAMP_NAME,
           stamp=_stamp_write(fp, flags) if fp else ":")
        rc, out = fleet.sh(host, script)
        if fleet.dry_run and shown:
            out = "%s\n%s" % (shown, out)
        if rc == 0 and started is not None:
            started.append(host)
        return rc, out

    try:
        failed = fleet.each(start, "starting agents",
                            quiet=not fleet.dry_run)
    finally:
        if theirs:
            theirs.close()
    if failed:
        log("[mx] some hosts did not start; `mx logs` will tell you why")
        return 1
    if fleet.dry_run:
        log("[mx] dry run: the commands above are what start would send; "
            "nothing was copied or started")
        return 0
    log("[mx] running: %s, %s, %d -> %d bytes, %s%s"
        % (plural(len(m.hosts), "host"), plural(len(m.rates), "flow"),
           m.tx_size, m.rx_size,
           "unpaced" if any(v == float("inf") for v in m.rates.values())
           else fmt_pps(sum(m.rates.values())),
           "" if m.disk == "off" else ", disk=%s" % m.disk))
    if m.layering:
        lay = m.layering
        log("[mx] layered: %d layers of %s, dwell %gs -- every "
            "ordered pair measured once per %s cycle; keep it running at "
            "least that long for full coverage"
            % (lay.layers, plural(lay.peers, "peer"), lay.dwell,
               fmt_secs(lay.cycle())))
    log("[mx] next: mx status      # one line per host")
    log("[mx]       mx summarize   # pps / Gbps / loss / rtt")
    log("[mx]       mx stop        # when you are done")
    return 0


def _stop_pid_block(rdir):
    """Stop *this* agent, by its own pid, and wait for it to actually go;
    then any other agent running out of this directory, as stop does.

    Not `_kill_block`, which never exits early and leaves no lock: a reload
    relaunches in the same script, under `_mx_lock`. Before 1.11.3 a lost
    pid file fell back to a pkill over every mx agent by name, which matched
    this shell's own argv (it held the literal "mx.py agent") and killed the
    reload mid-flight, so this stopped by pid alone -- and a lost pid file
    then left the old agent running beside the new one (MX-007). The sweep
    (`_mx_sweep`) goes by working directory, and this script no longer
    holds an agent's command line, so it cannot hit itself.
    """
    return OURS_FN + """
d={d}
cd "$d" 2>/dev/null || {{ echo 'not deployed'; exit 1; }}
r=$(pwd -P)
_mx_lock
status=not-running
if [ -f {pid} ]; then
    agent=$(cat {pid} 2>/dev/null)
    if _mx_is_ours "$agent" "$r"; then
        kill -TERM "$agent" 2>/dev/null
        status=stopped
        i=0
        while [ $i -lt 60 ]; do
            _mx_is_ours "$agent" "$r" || break
            sleep 0.25
            i=$((i+1))
        done
        if _mx_is_ours "$agent" "$r"; then
            kill -KILL "$agent" 2>/dev/null
            status=killed
        fi
    fi
fi
if _mx_scoped; then
    _mx_sweep "$r"
    case "$_swept" in
        killed) status=killed ;;
        stopped) [ "$status" = not-running ] && status=stopped ;;
    esac
fi
rm -f {pid}
""".format(d=shlex.quote(rdir), pid=PID_NAME)


def _interval_of(flags, default=DEFAULT_INTERVAL):
    """The --interval an agent was started with, read back off its stamp."""
    for i, flag in enumerate(flags):
        if flag == "--interval" and i + 1 < len(flags):
            try:
                return float(flags[i + 1])
            except ValueError:
                break
    return default


def _reload_bind(args, seen):
    """Settle reload's --bind against the one the agents were started with,
    before anything is changed. A restarted agent is launched with the flags
    in its stamp, --bind among them, so the matrix it is given must be
    retargeted the same way: one retargeted for another --bind, or not at
    all, is a matrix that tells its peers to reach it where it does not
    listen, and every agent refused to start (MX-011). So --bind left out
    is taken from the stamps, and one that differs from theirs is refused.
    Returns False, having said why, when reload must change nothing."""
    started = {}
    for host, info in seen.items():
        if info.get("fp"):
            bind = _flag_value(shlex.split(info.get("flags", "")), "--bind", "")
            started.setdefault(bind, []).append(host)
    if not started:
        return True
    if len(started) > 1:
        log("[mx] the agents were started with different --bind values (%s) "
            "-- nothing was changed; `mx stop`, then `mx start` with one"
            % "; ".join("%s: %s" % (repr(b) if b else "none", ", ".join(h))
                        for b, h in sorted(started.items())))
        return False
    (bind,) = started
    given = getattr(args, "bind", "") or ""
    if not given and bind:
        args.bind = bind
        log("[mx] --bind %r, as the agents were started" % bind)
    elif given != bind:
        log("[mx] the agents were started %s, and this reload asks for "
            "--bind %r -- nothing was changed. Reload %s, or `mx stop`, then "
            "`mx start --bind %s`"
            % ("with --bind %r" % bind if bind else "without --bind", given,
               "with --bind %r" % bind if bind else "without --bind",
               shlex.quote(given)))
        return False
    return True


def cmd_reload(args):
    """Make a running fleet match an edited matrix: push it where it will be
    picked up, and restart only the hosts whose own configuration changed.

    An agent never re-reads its matrix, so a hand edit means a restart -- but
    restarting the whole fleet throws away the run on hosts nothing changed
    for. Each agent stamps what it loaded when it started, so the edit can be
    compared host by host and the untouched ones left alone.
    """
    m = load_matrix(args.matrix)
    fleet = Fleet(m, args)
    agent_src = _agent_source()
    # Ask every host what it is running *before* changing anything: the
    # stamps are the only record of it, and a restart overwrites the one
    # it belongs to.
    seen = {}

    def probe(host):
        rc, out = fleet.sh(host, _dir_guard(fleet)
                           + _probe_block(fleet.dir))
        seen[host] = _parse_stamp(out)
        return (rc, "" if rc == 0 else out)

    if fleet.each(probe, "checking the agents",
                  quiet=not fleet.dry_run):
        log("[mx] could not reach every host -- nothing was changed")
        return 1
    if not _reload_bind(args, seen):
        return 1
    matrix_src, staged, tmpdir = _stage_matrix(fleet, args, m)
    try:
        if fleet.dry_run:
            # Which hosts it restarts is in their stamps, and a dry run
            # asks nothing: show what a restart sends instead (MX-014).
            todo, keep = list(m.hosts), []
            log("[mx] dry run: reload restarts only the hosts whose stamp "
                "differs from %s, which it learns by asking (above); here is "
                "what it sends to a host it restarts, which comes back with "
                "the flags on its stamp" % args.matrix)
        else:
            restart, relaunch, keep, unstamped = [], [], [], []
            for host in m.hosts:
                info = seen.get(host, {})
                running = info.get("state") == "running"
                fp = info.get("fp")
                if not fp:
                    # Started by an older mx, or by hand: we do not know what it
                    # loaded or how it was launched, so we will not guess.
                    unstamped.append((host, running))
                elif not running:
                    relaunch.append(host)
                elif fp != host_fingerprint(staged, host):
                    restart.append(host)
                else:
                    keep.append(host)

            for host, running in unstamped:
                log("[mx] %s: %s, and carries no stamp -- `mx stop && mx start` "
                    "brings it under reload" % (host, "running" if running
                                                else "not running"))
            if keep:
                log("[mx] unchanged, left running: %d of %d host(s)"
                    % (len(keep), len(m.hosts)))
            todo = restart + relaunch
            if not todo:
                log("[mx] every host already matches %s -- nothing to restart"
                    % args.matrix)
                return 0
            if restart:
                log("[mx] matrix changed for %d host(s): %s"
                    % (len(restart), ", ".join(restart)))
            if relaunch:
                log("[mx] not running, will start: %d host(s): %s"
                    % (len(relaunch), ", ".join(relaunch)))

        # The dwell guard start applies, against the interval each agent was
        # actually started with rather than one this command never took. A
        # dry run has no stamps to read that interval from.
        for host in todo if not fleet.dry_run else []:
            _check_dwell_interval(
                staged, _interval_of(shlex.split(seen[host].get("flags", ""))))

        def apply(host):
            flags = shlex.split(seen[host].get("flags", ""))
            # Only hosts that are about to restart get the new file: leaving
            # an untouched host's copy alone keeps what is on its disk and
            # what its agent holds in memory the same thing.
            rc, out = _deploy(fleet, host, [agent_src, matrix_src])
            if rc != 0:
                return rc, out
            shown = out
            if staged.disk != "off":
                # While the old agent still runs: an edit that turns --disk
                # on should not leave this host writing its file after the
                # restart, with its peers already sending to it.
                rc, out = fleet.sh(host, _disk_prep_script(fleet, flags),
                                   timeout=DISK_PREP_TIMEOUT)
                if rc != 0:
                    return rc, "disk preparation failed: %s" % out
                shown = "%s\n%s" % (shown, out)
            cmd = _launch_cmd(fleet, host, flags)
            # The report is deliberately *not* wiped the way `start` wipes it:
            # a reload is one run continuing under an edited matrix, and the
            # reporter appends, so the history either side of the edit stays
            # in one file for `summarize --window` to scope.
            script = _dir_guard(fleet) + _stop_pid_block(fleet.dir) + """
{portcheck}{cmd}
agent_pid=$!
echo "$agent_pid" > {pid}
sleep 0.5
if kill -0 "$agent_pid" 2>/dev/null; then
    {stamp}
    echo "restarted (was $status)"
else
    echo 'died on startup:'
    tail -n 5 {log} 2>/dev/null
    rm -f {pid}
    exit 1
fi
""".format(pid=PID_NAME, log=LOG_NAME, cmd=cmd,
           portcheck=_port_check(fleet, host, flags,
                                 "echo \"not restarted (was $status)\"; "
                                 "exit 1"),
           stamp=_stamp_write(host_fingerprint(staged, host), flags))
            rc, out = fleet.sh(host, script)
            return rc, ("%s\n%s" % (shown, out) if fleet.dry_run else out)

        failed = fleet.each(apply, "what a restart sends" if fleet.dry_run
                            else "restarting the agents",
                            hosts=todo)
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if failed:
        log("[mx] some hosts did not come back; `mx logs` will tell you why")
        return 1
    if fleet.dry_run:
        log("[mx] dry run: nothing was changed")
        return 0
    log("[mx] reloaded: %d restarted, %d left running"
        % (len(todo), len(keep)))
    log("[mx] next: mx status      # one line per host")
    return 0


def cmd_status(args):
    m = load_matrix(args.matrix)
    fleet = Fleet(m, args)
    script = _dir_guard(fleet) + OURS_FN + """
d={d}
[ -d "$d" ] || {{ echo NOT-DEPLOYED; exit 0; }}
cd "$d"
r=$(pwd -P)
if [ -f {pid} ] && _mx_is_ours "$(cat {pid} 2>/dev/null)" "$r"; then
    tail -n 1 {log} 2>/dev/null || echo 'running (no report yet)'
elif _mx_scoped && [ -n "$(_mx_ours "$r")" ]; then
    echo 'RUNNING, but {pid} is lost -- mx stop still stops it'
else
    echo NOT-RUNNING
fi
""".format(d=shlex.quote(fleet.dir), pid=PID_NAME, log=LOG_NAME)

    def one(host):
        return fleet.sh(host, script, timeout=30)

    # A host that could not be asked fails the command: printing "FAILED on
    # 1/2 hosts" and exiting 0 told a script the fleet was fine (MX-007).
    # With --watch, the last round before ctrl-c is the one that counts.
    failed = 0
    while True:
        if args.watch:
            sys.stdout.write("\033[2J\033[H")
            log("mx status -- %s (every %gs, ctrl-c to stop)"
                % (time.strftime("%H:%M:%S"), args.watch))
        failed = fleet.each(one)
        if not args.watch:
            break
        try:
            time.sleep(args.watch)
        except KeyboardInterrupt:
            break
    return 1 if failed else 0


def _stop_hosts(fleet, hosts=None, label="stopping agents"):
    """Stop the agents on `hosts` (every host, by default); returns the
    number of hosts that failed."""
    script = _dir_guard(fleet) + _kill_block(fleet.dir) + """
if [ "$status" = unscoped ]; then echo {msg}; exit 1; fi
echo "$status"
""".format(msg=shlex.quote("pid file lost: " + UNSCOPED))
    return fleet.each(lambda h: fleet.sh(h, script), label, hosts=hosts)


def cmd_stop(args):
    m = load_matrix(args.matrix)
    fleet = Fleet(m, args)
    failed = _stop_hosts(fleet)
    log("[mx] reports and logs are still on the hosts:")
    log("[mx]   mx summarize   # collect + analyze")
    log("[mx]   mx logs        # collect agent logs")
    log("[mx]   mx clean       # delete every trace")
    if m.disk != "off":
        log("[mx] so is each host's %s data file, which the next start "
            "reuses; mx clean removes it too" % DISK_NAME)
    return 1 if failed else 0


def cmd_logs(args):
    m = load_matrix(args.matrix)
    fleet = Fleet(m, args)
    os.makedirs(args.output, exist_ok=True)

    def one(host):
        dest = os.path.join(args.output, "%s.log" % host)
        rc, out = fleet.pull(host, LOG_NAME, dest)
        if rc != 0:
            return rc, "no log: %s" % out
        return 0, "-> %s" % dest

    failed = fleet.each(one, "collecting logs into %s/" % args.output)
    return 1 if failed else 0


def _own_files():
    """Every name mx writes into --remote-dir, and so all that `clean`
    deletes there: the agent file (under this copy's own name, which is what
    start pushed, and as mx.py, the name every checkout and wheel has), the
    matrix, the log, the report, the pid file, the stamp and the data file.
    A data file whose writing was cut short leaves `disk.dat.<pid>.tmp`, so
    that pattern is mx's too (DISK_TMP)."""
    names = []
    for name in (os.path.basename(_agent_source()), "mx.py", MATRIX_NAME,
                 LOG_NAME, REPORT_NAME, PID_NAME, STAMP_NAME, DISK_NAME):
        if name not in names:
            names.append(name)
    return names


# The half-written data file `disk_prepare` leaves if it is killed before
# its rename: "<DISK_NAME>.<pid>.tmp". A shell glob, so it goes in unquoted.
DISK_TMP = DISK_NAME.replace(".", "[.]") + "[.][0-9]*[.]tmp"


def _clean_block(rdir):
    """Shell that stops the agent, then deletes what mx wrote in --remote-dir
    and nothing else (MX-005). It used to `rm -rf` the whole directory,
    whatever was in it: a --remote-dir that also held someone's data lost it,
    and `link/`, a symlink with a trailing slash, had GNU rm empty the
    directory it points to.

    - mx's own files go (`_own_files`), then the directory with `rmdir`, which
      removes it only if nothing else is left. If anything is, the directory
      and everything else in it are kept, and clean fails with a LEFTOVER line
      naming them. So does a directory rmdir cannot remove for another reason,
      such as a mount point (EBUSY).
    - A staging directory a cut-short deploy left (`STAGE_GLOB`) goes too.
    - `cmd_clean` puts `_dir_guard` in front of this, so a symlink, or
      something that is not a directory, is refused before anything here
      runs (MX-006), and that is what clean does with one: its help says so
      (MX-022). The branches below for them are a second line only, never
      reached through `cmd_clean`: were they, a symlink would be followed to
      delete mx's files, and then kept, with the directory it points to;
      something that is not a directory would be left alone. Trailing
      slashes are dropped first, so `link/` is the link.
    - An mx file clean could not delete (a directory by that name, say) fails
      with a LEFTOVER line too: mx's own trace is not gone.

    The directory is kept while an agent that may be this run's is still in
    it (`unscoped`): it is the only trace left of whose agent that is.
    """
    own = " ".join(shlex.quote(n) for n in _own_files())
    return _kill_block(_dir_path(rdir)) + """
if [ "$status" = unscoped ]; then echo {msg}; exit 1; fi
if [ ! -d "$d" ]; then
    if [ -e "$d" ] || [ -L "$d" ]; then
        echo "clean (was: $status); $d is not a directory, so not mx's: left alone"
    else
        echo "clean (was: $status)"
    fi
    exit 0
fi
(
    cd "$d" || exit 1
    rm -f -- {own} {tmp} 2>/dev/null
    rm -rf -- {stage} 2>/dev/null
    left=""
    for f in {own} {tmp} {stage}; do
        if [ -e "$f" ] || [ -L "$f" ]; then left="$left $f"; fi
    done
    [ -z "$left" ] || {{ echo "LEFTOVER: could not delete$left in $d"; exit 1; }}
) || exit 1
if [ -n "$(_mx_ours "$r")" ]; then echo 'LEFTOVER: an agent is still running'; exit 1; fi
_mx_others() {{
    n=$(ls -A "$1" 2>/dev/null | wc -l)
    n=$((n))
    [ "$n" -gt 0 ] || return 1
    some=$(ls -A "$1" 2>/dev/null | head -n 5 | tr '\\n' ' ')
    more=""
    [ "$n" -le 5 ] || more=" and $((n - 5)) more"
    echo "$n thing(s) mx did not write: ${{some% }}$more"
}}
if [ -L "$d" ]; then
    what=$(_mx_others "$r") && what="; $r still holds $what"
    echo "clean (was: $status); kept $d, a symlink, and $r, where it points: mx made neither$what"
    exit 0
fi
if ! err=$(rmdir "$d" 2>&1); then
    if what=$(_mx_others "$d"); then
        echo "LEFTOVER: kept $d: it holds $what"
    else
        echo "LEFTOVER: kept $d: $err"
    fi
    exit 1
fi
if [ -e "$d" ]; then echo "LEFTOVER: $d still exists"; exit 1; fi
echo "clean (was: $status)"
""".format(msg=shlex.quote("LEFTOVER: " + UNSCOPED), own=own, tmp=DISK_TMP,
           stage=STAGE_GLOB)


def cmd_clean(args):
    m = load_matrix(args.matrix)
    fleet = Fleet(m, args)
    if not args.yes and not args.dry_run:
        log("[mx] this stops every agent and deletes mx's files in %s on %d "
            "hosts, then the directory if nothing else is in it."
            % (fleet.dir, len(m.hosts)))
        log("[mx] collect anything you want first (mx summarize, mx logs).")
        try:
            reply = input("[mx] type 'yes' to continue: ")
        except EOFError:
            reply = ""
        if reply.strip().lower() != "yes":
            log("[mx] nothing done")
            return 1
    script = _dir_guard(fleet) + _clean_block(fleet.dir)
    failed = fleet.each(lambda h: fleet.sh(h, script), "removing mx's files")
    if failed:
        return 1
    if fleet.dry_run:
        log("[mx] dry run: the commands above are what clean would send; "
            "nothing was stopped or deleted")
        return 0
    log("[mx] nothing of mx remains on the fleet "
        "(no packages, no sysctls, no unit files -- there never were any)")
    return 0


def cmd_collect(args):
    m = load_matrix(args.matrix)
    fleet = Fleet(m, args)
    os.makedirs(args.reports, exist_ok=True)

    def one(host):
        dest = os.path.join(args.reports, "%s.csv" % host)
        rc, out = fleet.pull(host, REPORT_NAME, dest)
        if rc != 0:
            return rc, "no report yet: %s" % out
        return 0, "-> %s" % dest

    failed = fleet.each(one, "collecting reports into %s/" % args.reports,
                        quiet=True)
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------

class Agg(object):
    """Mean and max of report columns over a window of samples.

    Counts are per column, not per row: a flow whose replies dried up for
    an interval writes no rtt at all, and averaging those blanks in as
    zeroes would flatter the latency.
    """

    def __init__(self):
        self.sums = {}
        self.counts = {}
        self.maxes = {}

    def add(self, row, keys):
        for k in keys:
            v = row.get(k, "")
            if v in ("", None):
                continue
            try:
                fv = float(v)
            except ValueError:
                continue
            self.sums[k] = self.sums.get(k, 0.0) + fv
            self.counts[k] = self.counts.get(k, 0) + 1
            if fv > self.maxes.get(k, float("-inf")):
                self.maxes[k] = fv

    def mean(self, key):
        n = self.counts.get(key, 0)
        return self.sums[key] / n if n else 0.0

    def peak(self, key):
        v = self.maxes.get(key)
        return v if v is not None else 0.0


# The report columns each aggregate needs. Named once, because
# `summarize` and `export` have to read the same run the same way.
TX_KEYS = ["target_pps", "pps", "mbps", "rep_pps", "rep_mbps",
           "rtt_avg_us", "rtt_p50_us", "rtt_p99_us", "rtt_max_us"]
HOST_KEYS = ["target_pps", "pps", "mbps", "rep_pps", "rep_mbps",
             "cpu_pct", "cpu_max_pct", "agent_cpu_pct", "workers"] \
    + DISK_FIELDS + ["send_errors"]

# The share of its time the busiest worker spends blocked on the disk, past
# which the disk -- not the fabric, not the CPU -- is setting the pace; and
# the share past which it is at least the likeliest reason a run fell short.
DISK_BUSY_HOT = 75.0
DISK_BUSY_NOTICED = 20.0
# The hints' thresholds for loss (MX-015). A round trip in 200 lost is more
# than a clean fabric loses, and the same line as "every flow is delivering
# >= 99.5%": below it the hints may say nothing looks wrong, above it not.
LOSS_NOTICED_PCT = 0.5
# One host stands out when it loses at least this much, and this many times
# what the median host loses: a host on a bad link, beside fifteen that only
# lose their flows to it, is many times the median; a fabric losing a little
# everywhere has no such host.
OUTLIER_LOSS_PCT = 1.0
OUTLIER_FACTOR = 3.0
# A host's CPU is spent as a whole, not one core of it, at this share of the
# box: more workers or streams then only share out the same cores.
CPU_BOUND_PCT = 85.0


def _disk_summary(hostagg):
    """The fleet's disk figures over the window, from the host rows, or None
    when no host reported any (a run without --disk, or reports written
    before it existed)."""
    hosts = [(h, a) for h, a in hostagg.items()
             if a.counts.get("disk_busy_pct")]
    if not hosts:
        return None
    out = {"hosts": len(hosts)}
    for side in ("rd", "wr"):
        iops = sum(a.mean("disk_%s_iops" % side) for _h, a in hosts)
        # Latency: the operation-weighted mean across hosts, and the worst
        # host's p99 -- never a percentile of percentiles.
        lat = [(a.mean("disk_%s_avg_us" % side), a.mean("disk_%s_iops" % side))
               for _h, a in hosts if a.counts.get("disk_%s_avg_us" % side)]
        weight = sum(w for _v, w in lat)
        out[side] = {
            "iops": iops,
            "bytes_s": sum(a.mean("disk_%s_mb_s" % side) for _h, a in hosts) * 1e6,
            "avg_us": sum(v * w for v, w in lat) / weight if weight else None,
            "p99_us": max([a.mean("disk_%s_p99_us" % side) for _h, a in hosts
                           if a.counts.get("disk_%s_p99_us" % side)] or [0])
                      or None,
        }
    out["busy"] = dict((h, a.mean("disk_busy_pct")) for h, a in hosts)
    # Reports from before --disk-depth existed carry no depth: they ran one.
    out["depth"] = dict((h, int(a.mean("disk_depth")) if a.counts.get(
        "disk_depth") else 1) for h, a in hosts)
    return out


def _aggregate(recent):
    """Sort a window of report rows into the three aggregates every
    analysis needs: the client side per pair, the server side per pair,
    and the host totals. Blank cells are skipped by `Agg`, never counted
    as zero."""
    tx = {}       # (host, peer) -> Agg   (client side: what we sent/got back)
    srv = {}      # (host, peer) -> Agg   (server side: what actually arrived)
    hostagg = {}  # host -> Agg
    for r in recent:
        d = r.get("dir")
        if d == "tx":
            tx.setdefault((r["host"], r["peer"]), Agg()).add(r, TX_KEYS)
        elif d == "rx":
            srv.setdefault((r["host"], r["peer"]), Agg()).add(r, ["pps", "rep_pps"])
        elif d == "host":
            hostagg.setdefault(r["host"], Agg()).add(r, HOST_KEYS)
    return tx, srv, hostagg


def _per_host(tx, srv, hostagg, nticks, layered):
    """Per-host rates over the window, aggregated the way the fleet totals
    are: from the per-pair rows in a full mesh, and from the host rows in a
    layered run, where most pairs are idle most of the time and summing
    per-pair means would count every layer as if it had run the whole
    window.

    Latency is always the worst peer's, never a mean of percentiles.
    """
    stats = {}

    def entry(host):
        h = stats.get(host)
        if h is None:
            h = stats[host] = {"sent": 0.0, "back": 0.0, "target": 0.0,
                               "served": 0.0, "served_rep": 0.0,
                               "rtt_avg": 0.0, "rtt_p50": 0.0, "rtt_p99": 0.0,
                               "rtt_max": 0.0, "peers": 0, "peer_set": set(),
                               # Did anything report on this host's receive
                               # side? Without a single rx row, "0 served" is
                               # not a measurement of nothing -- it is nothing
                               # measured, and must not be exported as a zero.
                               "served_seen": False, "rtt_avg_n": 0}
        return h

    for (host, peer), a in tx.items():
        h = entry(host)
        h["peers"] += 1
        h["peer_set"].add(peer)
        avg = a.mean("rtt_avg_us")
        if avg > 0:
            h["rtt_avg"] += avg
            h["rtt_avg_n"] += 1
        if not layered:
            h["sent"] += a.mean("pps")
            h["back"] += a.mean("rep_pps")
            h["target"] += a.mean("target_pps")
        h["rtt_p50"] = max(h["rtt_p50"], a.mean("rtt_p50_us"))
        h["rtt_p99"] = max(h["rtt_p99"], a.mean("rtt_p99_us"))
        h["rtt_max"] = max(h["rtt_max"], a.peak("rtt_max_us"))
    if layered:
        for host, a in hostagg.items():
            h = entry(host)
            h["sent"] = a.mean("pps")
            h["back"] = a.mean("rep_pps")
            h["target"] = a.mean("target_pps")
    for (host, _peer), a in srv.items():
        h = entry(host)
        h["served_seen"] = True
        if layered:
            # The server rows are per-interval counts of what arrived; in a
            # layered run only the intervals the host itself reported can
            # turn them back into a rate.
            if not nticks.get(host):
                continue
            h["served"] += a.sums.get("pps", 0.0) / nticks[host]
            h["served_rep"] += a.sums.get("rep_pps", 0.0) / nticks[host]
        else:
            h["served"] += a.mean("pps")
            h["served_rep"] += a.mean("rep_pps")
    for h in stats.values():
        if h["rtt_avg_n"]:
            h["rtt_avg"] /= h["rtt_avg_n"]
    return stats


def _host_paths(tx, srv, layered):
    """host -> what its peers sent it ("to"), what of that arrived
    ("arrived"), the replies it sent back ("replied") and what of those came
    home ("home"): where in the fleet the loss is, by the host on the far
    end of each request (MX-015). Only pairs both ends reported count, so a
    missing row invents no loss. These are for ratios: in a layered run they
    are totals over the window, as the WORST FLOWS ratios are, not rates.
    """
    paths = {}
    for (host, peer), a in tx.items():
        b = srv.get((peer, host))
        if b is None:
            continue
        p = paths.setdefault(peer, {"to": 0.0, "arrived": 0.0,
                                    "replied": 0.0, "home": 0.0})
        if layered:
            p["to"] += a.sums.get("pps", 0.0)
            p["home"] += a.sums.get("rep_pps", 0.0)
            p["arrived"] += b.sums.get("pps", 0.0)
            p["replied"] += b.sums.get("rep_pps", 0.0)
        else:
            p["to"] += a.mean("pps")
            p["home"] += a.mean("rep_pps")
            p["arrived"] += b.mean("pps")
            p["replied"] += b.mean("rep_pps")
    return paths


def _forward_delivery(stats, srv, nticks, layered):
    """host -> the packet rate of its requests that its peers actually
    counted arriving, or None when that cannot be known.

    This is the receiver-side truth a sender cannot see, and it is what
    separates a host whose requests are being dropped on the way out from
    one whose replies are lost coming back. It needs every peer's rx row
    for this host: with even one missing, the total would be short and the
    forward loss it implies would be invented rather than measured.
    """
    forward = {}
    for host, h in stats.items():
        arrived = 0.0
        for peer in h["peer_set"]:
            agg = srv.get((peer, host))
            if agg is None:
                arrived = None
                break
            if layered:
                # Normalised by the *receiving* host's interval count, the
                # same way the fleet total is.
                if not nticks.get(peer):
                    arrived = None
                    break
                arrived += agg.sums.get("pps", 0.0) / nticks[peer]
            else:
                arrived += agg.mean("pps")
        forward[host] = arrived if h["peer_set"] else None
    return forward


def _report_sizes(rows, tx_size, rx_size):
    """The packet sizes the run actually used.

    They come from the reports, not from the matrix: the matrix may have
    been re-generated since the run, and the bytes that were on the wire
    are the ones worth converting to Gbps.
    """
    for r in rows:
        if r.get("size") and r.get("rep_size"):
            try:
                return int(r["size"]), int(r["rep_size"])
            except ValueError:
                pass
            break
    return tx_size, rx_size


# The agents start and stop host by host -- `mx start` and `mx stop` reach
# them over ssh, a --jobs batch at a time -- so the first and last seconds of
# a run are not a mesh: a peer not yet up, or already gone, answers nothing.
# Its requests then count as sent by their sender and never as arrived by a
# receiver that wrote no row, and the gap reads as replies lost on the way
# back on cables nowhere near full. A run is measured over the span every
# agent was running. Hosts start (and stop) within seconds of each other; one
# further apart than this from the rest is not part of the fleet's start or
# stop -- a host that died, or came late -- and its loss stays in.
EDGE_GAP_MIN = 15


def _report_interval(rows):
    """The agents' report interval, read off the reports: the typical step
    between one host's consecutive host rows."""
    seen = {}
    for r in rows:
        if r.get("dir") == "host":
            seen.setdefault(r["host"], set()).add(int(float(r["ts"])))
    steps = []
    for times in seen.values():
        ts = sorted(times)
        steps.extend(b - a for a, b in zip(ts, ts[1:]) if b > a)
    return _median(steps) or DEFAULT_INTERVAL


def _steady_span(rows):
    """(start, end): the span of report timestamps over which every agent was
    running, or None when there is no fleet to wait for.

    A row stamped t covers the interval before t. The last host of the
    fleet's start wrote its first row at `start`, having been up for the
    interval before it, so every row stamped `start` or later was measured
    against it; likewise every row stamped `end` or earlier, `end` being the
    last row of the first host of the fleet's stop.
    """
    first, last = {}, {}
    for r in rows:
        host = r.get("host")
        if not host:
            continue
        t = int(float(r["ts"]))
        if host not in first or t < first[host]:
            first[host] = t
        if host not in last or t > last[host]:
            last[host] = t
    if len(first) < 2:
        return None
    gap = max(EDGE_GAP_MIN, 3 * _report_interval(rows))

    def edge(times):
        # Along the times from the fleet's end of the run inwards, as far
        # as they come close together: a host further off is not the fleet.
        at = times[0]
        for t in times[1:]:
            if abs(t - at) > gap:
                break
            at = t
        return at
    start = edge(sorted(first.values()))
    end = edge(sorted(last.values(), reverse=True))
    return (start, end) if start <= end else None


def _window_rows(rows, window):
    """The rows a summary is made of: the last `window` seconds (all of them
    at 0) of the span every agent was running, and what was left out.

    Returns (recent, span) -- span is None when nothing needed trimming or
    trimming would have left nothing, in which case `recent` is the plain
    window back from the newest row, as before.
    """
    stamp = lambda r: int(float(r["ts"]))
    latest = max(stamp(r) for r in rows)
    earliest = min(stamp(r) for r in rows)
    span = _steady_span(rows)
    if span and (span[0] > earliest or span[1] < latest):
        lo, hi = span
        cutoff = hi - window if window > 0 else lo
        recent = [r for r in rows if max(lo, cutoff) <= stamp(r) <= hi]
        if recent:
            return recent, {"start": lo, "end": hi, "earliest": earliest,
                            "latest": latest}
    if window > 0:
        return [r for r in rows if stamp(r) >= latest - window], None
    return list(rows), None


def _window_words(recent, window):
    """What the rows of a summary or an export cover, in words (MX-016):
    "last 60s" when --window cut them, "last 30s, all the reports hold" when
    the reports hold less than the window, "whole history, 30s" for
    --window 0. A row stands for the interval up to its timestamp, so the
    span is first to last plus one interval: a host's gap between its rows.
    """
    by_host = {}
    for r in recent:
        by_host.setdefault(r.get("host"), set()).add(int(float(r["ts"])))
    gaps = []
    for stamps in by_host.values():
        stamps = sorted(stamps)
        if len(stamps) > 1:
            gaps.append(min(b - a for a, b in zip(stamps, stamps[1:])))
    every = [t for stamps in by_host.values() for t in stamps]
    span = (max(every) - min(every) + (min(gaps) if gaps else 0)) \
        if every else 0
    if window <= 0:
        return "whole history, %ds" % span
    if span < window:
        return "last %ds, all the reports hold" % span
    return "last %ds" % window


def _trim_note(trim):
    """What a trimmed window left out, in words, or ''."""
    if not trim:
        return ""
    parts = []
    if trim["start"] > trim["earliest"]:
        parts.append("the %ds the agents took to start" % (trim["start"] - trim["earliest"]))
    if trim["end"] < trim["latest"]:
        parts.append("the %ds they took to stop" % (trim["latest"] - trim["end"]))
    return ("measured while every agent was running: %s left out"
            % " and ".join(parts)) if parts else ""


def _report_paths(reports, m):
    """The reports to read from the folder `reports`: `<host>.csv` for each
    host of the matrix `m` that has one. Any other .csv there -- a host no
    longer in the matrix, another matrix's run -- is named on stderr and
    left out, where it used to be added into the totals (MX-012). With no
    matrix (`mx export --no-collect` without one), every .csv is read."""
    if not os.path.isdir(reports):
        return []
    names = sorted(f for f in os.listdir(reports) if f.endswith(".csv"))
    if m is None:
        return [os.path.join(reports, f) for f in names]
    ours = ["%s.csv" % h for h in m.hosts]
    strays = [f for f in names if f not in ours]
    if strays:
        sys.stderr.write("[mx] left out %d report(s) in %s/ for hosts not in "
                         "the matrix: %s\n" % (len(strays), reports,
                                               ", ".join(strays)))
    return [os.path.join(reports, f) for f in ours if f in names]


def _read_reports(paths):
    rows = []
    for p in paths:
        try:
            with open(p, newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("ts"):
                        rows.append(r)
        except OSError as exc:
            log("[mx] cannot read %s: %s" % (p, exc))
    return rows


def cmd_summarize(args):
    m = load_matrix(args.matrix)
    # A host whose collect failed would be summarised from whatever its file
    # here held before, an earlier run's for all anyone knows, and the totals
    # passed off as this run's with status 0 (MX-012).
    if not args.no_collect and cmd_collect(args):
        die("collecting failed, so the reports in %s/ may not be this run's "
            "-- nothing summarised. Fix the hosts above, or `mx summarize "
            "--no-collect` to summarise the files as they are" % args.reports,
            code=1)
    paths = _report_paths(args.reports, m)
    if not paths:
        die("no reports in %s/ -- is the run started? (mx status)" % args.reports)

    rows = _read_reports(paths)
    if not rows:
        die("reports are empty -- give the agents an interval or two, then retry")
    recent, trim = _window_rows(rows, args.window)

    tx_size, rx_size = _report_sizes(recent, m.tx_size, m.rx_size)

    tx, srv, hostagg = _aggregate(recent)
    if not tx:
        die("no client rows in %s -- are the agents still running?"
            % ("the reports" if args.window <= 0
               else "the last %ds" % args.window))

    layered = m.layering is not None
    # How many complete intervals each host reported in the window: the
    # divisor that turns a sparse pile of per-pair rows back into a
    # time-averaged rate.
    nticks = {h: a.counts.get("pps", 0) for h, a in hostagg.items()}

    if layered and hostagg:
        # In a layered run most pairs are idle for most of the window, and
        # a pair's Agg only averages its ACTIVE intervals -- summing pair
        # means would count every layer as if it ran the whole time. The
        # host rows are instantaneous sums over whatever was active, so
        # their time-average is the truth.
        tx_pps = sum(a.mean("pps") for a in hostagg.values())
        rep_pps = sum(a.mean("rep_pps") for a in hostagg.values())
        target = sum(a.mean("target_pps") for a in hostagg.values())
        tx_bps = sum(a.mean("mbps") for a in hostagg.values()) * 1e6
        rep_bps = sum(a.mean("rep_mbps") for a in hostagg.values()) * 1e6
        fwd_pps = sum(a.sums.get("pps", 0.0) / nticks[h]
                      for (h, _p), a in srv.items() if nticks.get(h))
    else:
        tx_pps = sum(a.mean("pps") for a in tx.values())
        rep_pps = sum(a.mean("rep_pps") for a in tx.values())
        target = sum(a.mean("target_pps") for a in tx.values())
        tx_bps = sum(a.mean("mbps") for a in tx.values()) * 1e6
        rep_bps = sum(a.mean("rep_mbps") for a in tx.values()) * 1e6
        # Requests that actually landed, counted by the hosts that received
        # them: the ground truth the senders cannot see.
        fwd_pps = sum(a.mean("pps") for a in srv.values())

    # avg is the mean across flows; p50/p99 are the worst flow's, because
    # a fleet-wide percentile of percentiles would hide the sick pair.
    rtt_n = [a for a in tx.values() if a.mean("rtt_avg_us") > 0]
    rtt_avg = sum(a.mean("rtt_avg_us") for a in rtt_n) / len(rtt_n) if rtt_n else 0
    rtt_p50 = max([a.mean("rtt_p50_us") for a in tx.values()] or [0])
    rtt_p99 = max([a.mean("rtt_p99_us") for a in tx.values()] or [0])
    rtt_max = max([a.peak("rtt_max_us") for a in tx.values()] or [0])

    log("")
    log("mx summarize -- %s, %s, %s, %d bytes out -> %d bytes back"
        % (_window_words(recent, args.window), plural(len(m.hosts), "host"),
           plural(len(tx), "flow"), tx_size, rx_size))
    if _trim_note(trim):
        log("(%s)" % _trim_note(trim))
    if layered:
        log("layered -- %d layers of %s rotating every %gs; rates are "
            "time averages over the window"
            % (m.layering.layers, plural(m.layering.peers, "peer"),
               m.layering.dwell))
    log("")
    log("  REQUESTS  %14s   %12s wire   %12s payload"
        % (fmt_pps(tx_pps), fmt_gbps(wire_bps(tx_pps, tx_size)), fmt_gbps(tx_bps)))
    log("  DELIVERED %14s   %s of what was sent"
        % (fmt_pps(fwd_pps), "%.2f%%" % pct(fwd_pps, tx_pps) if tx_pps else "-"))
    log("  REPLIES   %14s   %12s wire   %12s payload"
        % (fmt_pps(rep_pps), fmt_gbps(wire_bps(rep_pps, rx_size)), fmt_gbps(rep_bps)))
    if target:
        log("  TARGET    %14s   %.1f%% achieved" % (fmt_pps(target), pct(tx_pps, target)))
    total_wire = wire_bps(tx_pps, tx_size) + wire_bps(rep_pps, rx_size)
    log("  TOTAL     %14s   %12s wire, both directions"
        % (fmt_pps(tx_pps + rep_pps), fmt_gbps(total_wire)))
    loss = max(0.0, 100.0 - pct(rep_pps, tx_pps)) if tx_pps else 0.0
    fwd_loss = max(0.0, 100.0 - pct(fwd_pps, tx_pps)) if tx_pps else 0.0
    log("  LOSS      %13.2f%%   round trip (%.2f%% forward, %.2f%% on the way back)"
        % (loss, fwd_loss, max(0.0, loss - fwd_loss)))
    log("  RTT       avg %s over all flows; worst flow p50 %s  p99 %s  max %s"
        % (fmt_us(rtt_avg), fmt_us(rtt_p50), fmt_us(rtt_p99), fmt_us(rtt_max)))
    # Sends the kernel refused, before the wire (MX-023): a refused request
    # leaves its flow short of target, a refused reply reads as LOSS above.
    send_errors = dict((h, int(a.sums.get("send_errors", 0)))
                       for h, a in hostagg.items()
                       if a.sums.get("send_errors"))
    if send_errors:
        worst = sorted(send_errors.items(), key=lambda kv: (-kv[1], kv[0]))
        log("  SEND ERR  %10s       sends the kernel refused, most on %s (%s)"
            % (fmt_count(sum(send_errors.values())), worst[0][0],
               fmt_count(worst[0][1])))

    disk = _disk_summary(hostagg)
    if disk:
        for side, label in (("rd", "DISK READ "), ("wr", "DISK WRITE")):
            d = disk[side]
            log("  %s %13s   %8s IOPS   avg %s, worst host p99 %s"
                % (label, fmt_bytes_rate(d["bytes_s"]), fmt_count(d["iops"]),
                   fmt_us(d["avg_us"]), fmt_us(d["p99_us"])))
        worst = max(disk["busy"].items(), key=lambda kv: kv[1])
        depth = disk["depth"].get(worst[0], 1)
        log("  DISK BUSY %13s   of the busiest worker's I/O capacity, on %s%s"
            % ("%.0f%%" % worst[1], worst[0],
               " (%d I/Os in flight per worker)" % depth if depth > 1 else ""))
        if m.disk_requests or m.disk_replies:
            # Said once, because it changes what the RTT line means.
            log("            RTT includes the responder's disk %s: the "
                "round trip a storage client would see"
                % {"requests": "write", "replies": "read"}.get(m.disk,
                                                               "write and read"))

    # Per host, worst delivery first.
    stats = _per_host(tx, srv, hostagg, nticks, layered)

    log("")
    # "agent" is the agent process's own CPU as a share of ONE core --
    # near 100% means the agent is the ceiling, whatever the box shows.
    # "egress" is everything the host puts on the wire: its own requests
    # plus the replies it owes the hosts that call it. "disk" (with --disk)
    # is the busiest worker's share of its time blocked on the disk.
    log("  %-20s %11s %11s %11s %10s %8s %9s %6s %7s %6s%s"
        % ("host", "sent", "back", "serving", "egress", "loss", "rtt p99",
           "cpu", "1 core", "agent", " %5s" % "disk" if disk else ""))
    ranked = sorted(stats.items(),
                    key=lambda kv: (pct(kv[1]["back"], kv[1]["sent"])
                                    if kv[1]["sent"] else 100.0))
    for host, h in ranked[:args.top_hosts]:
        ha = hostagg.get(host)
        egress = wire_bps(h["sent"], tx_size) + wire_bps(h["served_rep"],
                                                         rx_size)
        busy = ""
        if disk:
            busy = " %5s" % ("%.0f%%" % disk["busy"][host]
                             if host in disk["busy"] else "-")
        log("  %-20s %11s %11s %11s %10s %7.2f%% %9s %5s %6s %5s%s"
            % (host, fmt_pps(h["sent"]), fmt_pps(h["back"]),
               fmt_pps(h["served"]), fmt_gbps(egress),
               max(0.0, 100.0 - pct(h["back"], h["sent"])) if h["sent"] else 0.0,
               fmt_us(h["rtt_p99"]),
               "%.0f%%" % ha.mean("cpu_pct") if ha else "-",
               "%.0f%%" % ha.mean("cpu_max_pct") if ha else "-",
               "%.0f%%" % ha.mean("agent_cpu_pct") if ha else "-", busy))
    if len(ranked) > args.top_hosts:
        log("  ... %d more hosts (raise --top-hosts)" % (len(ranked) - args.top_hosts))

    # Worst flows: split loss into the outbound and return legs, which is
    # what tells a sick receiver apart from a sick sender.
    flows = []
    for (host, peer), a in tx.items():
        sent = a.mean("pps")
        if sent <= 0:
            continue
        if layered:
            # Ratio of totals, not of per-row means: the replies still in
            # flight at a layer switch land in a drain row with nothing
            # sent against them, and only the totals put the two halves
            # of that boundary back together.
            tot_tx = a.sums.get("pps", 0.0)
            frac = pct(a.sums.get("rep_pps", 0.0), tot_tx) if tot_tx else 0.0
            back = sent * frac / 100.0
            arrived = None
            if (peer, host) in srv and tot_tx:
                arrived = sent * (srv[(peer, host)].sums.get("pps", 0.0)
                                  / tot_tx)
        else:
            back = a.mean("rep_pps")
            frac = pct(back, sent)
            arrived = srv[(peer, host)].mean("pps") if (peer, host) in srv \
                else None
        flows.append((frac, host, peer, sent, back, arrived,
                      a.mean("target_pps"), a.mean("rtt_p99_us")))
    flows.sort()
    bad = [f for f in flows if f[0] < 99.5]
    if bad:
        log("")
        log("  WORST FLOWS (of %d; delivery = replies back / requests sent)" % len(flows))
        for frac, host, peer, sent, back, arrived, tgt, p99 in bad[:args.top]:
            extra = ""
            if arrived is not None and sent > 0:
                extra = "  forward %.1f%%" % pct(arrived, sent)
            log("    %s -> %s: %s sent, %s back (%.1f%%)%s  p99 %s"
                % (host, peer, fmt_pps(sent), fmt_pps(back), frac, extra, fmt_us(p99)))
        if len(bad) > args.top:
            log("    ... %d more lossy flows (raise --top)" % (len(bad) - args.top))
    else:
        log("")
        log("  every flow is delivering >= 99.5% of its replies")

    coverage = None
    if layered:
        lay = m.layering
        # Coverage is cumulative over the WHOLE report history, not the
        # --window: the window says how the run is going, coverage says
        # how far around the rotation it has come.
        counts = {}
        for r in rows:
            if r.get("dir") != "tx" or not r.get("pps"):
                continue
            try:
                if float(r["pps"]) <= 0:
                    continue
            except ValueError:
                continue
            k = (r["host"], r["peer"])
            counts[k] = counts.get(k, 0) + 1
        total = len(m.hosts) * (len(m.hosts) - 1)
        measured = len(counts)
        coverage = (measured, total, lay.cycle())
        log("")
        log("  COVERAGE  %d of %d ordered pairs measured so far (%.1f%%)"
            % (measured, total, pct(measured, total)))
        log("            %d layers x %gs dwell = one full cycle every %s"
            % (lay.layers, lay.dwell, fmt_secs(lay.cycle())))
        if measured < total:
            missing = []
            for s in m.hosts:
                for d in m.hosts:
                    if s != d and (s, d) not in counts:
                        missing.append("%s->%s" % (s, d))
                    if len(missing) >= 4:
                        break
                if len(missing) >= 4:
                    break
            rest = total - measured - len(missing)
            log("            still unmeasured: %s%s"
                % (", ".join(missing),
                   " (+%d more)" % rest if rest > 0 else ""))
        if args.grid:
            os.makedirs(args.grid, exist_ok=True)
            path = os.path.join(args.grid, "coverage_grid.csv")
            with open(path, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["src\\dst"] + m.hosts)
                for s in m.hosts:
                    w.writerow([s] + ["" if s == d else
                                      (counts.get((s, d), "") or "")
                                      for d in m.hosts])
            log("")
            log("  wrote %s (cells: intervals measured; empty = never yet)"
                % path)

        # What the window saw, layer by layer. `sent` averages over the
        # intervals the layer was actually active; delivery is the ratio
        # of totals, so drain-row tails count for their own layer.
        per_layer = {}
        for r in recent:
            if r.get("dir") != "tx" or r.get("layer") in (None, ""):
                continue
            try:
                lj = int(float(r["layer"]))
            except ValueError:
                continue
            tss, pairs, agg = per_layer.setdefault(lj, (set(), set(), Agg()))
            if r.get("pps"):
                tss.add(r["ts"])
                pairs.add((r["host"], r["peer"]))
            agg.add(r, ["pps", "rep_pps", "rtt_p99_us"])
        if per_layer:
            log("")
            log("  LAYERS in the window: %d of %d" % (len(per_layer), lay.layers))
            log("  %7s %8s %12s %10s %10s"
                % ("layer", "pairs", "sent", "delivery", "worst p99"))
            for shown, lj in enumerate(sorted(per_layer)):
                if shown >= 10 and len(per_layer) > 11:
                    log("  ... %d more layers" % (len(per_layer) - shown))
                    break
                tss, pairs, agg = per_layer[lj]
                tot = agg.sums.get("pps", 0.0)
                sent = tot / max(1, len(tss))
                dlv = pct(agg.sums.get("rep_pps", 0.0), tot) if tot else 0.0
                log("  %7d %8d %12s %9.2f%% %10s"
                    % (lj, len(pairs), fmt_pps(sent), dlv,
                       fmt_us(agg.peak("rtt_p99_us"))))

    if args.grid:
        _write_grids(args.grid, m, tx, srv)

    # How many peers each host is a client for at once -- with one stream a
    # pair, the cap on how many workers it can ever put to work. In a
    # layered run that is a layer's peers, not every peer the window saw.
    flowcount = dict((host, m.layering.peers if layered else h["peers"])
                     for host, h in stats.items())
    _summary_hints(rx_size, hostagg, flowcount, target, tx_pps, rep_pps,
                   fwd_pps, rtt_p50, rtt_p99, coverage, disk,
                   tx_size=tx_size, stats=stats,
                   paths=_host_paths(tx, srv, layered),
                   send_errors=send_errors)
    return 0


def _write_grids(gdir, m, tx, srv):
    os.makedirs(gdir, exist_ok=True)
    hosts = m.hosts
    layered = m.layering is not None

    # In a layered run a pair's replies and arrivals run on into the
    # interval after its last send, in rows with nothing sent against them.
    # So the two sides are compared by their totals, as WORST FLOWS does:
    # their per-row means are over different numbers of rows, which read as
    # loss that never happened (MX-029).
    def delivered(s, d):
        a, b = tx.get((s, d)), srv.get((d, s))
        if b is None:
            return None
        total = a.sums.get("pps", 0.0) if a else 0.0
        if layered and total:
            return a.mean("pps") * b.sums.get("pps", 0.0) / total
        return b.mean("pps")

    def loss(s, d):
        a = tx.get((s, d))
        if a is None or not a.mean("pps"):
            return None
        if layered:
            return _loss_of(a.sums.get("rep_pps", 0.0), a.sums["pps"])
        return _loss_of(a.mean("rep_pps"), a.mean("pps"))

    grids = {
        "pps_grid.csv": lambda s, d: tx[(s, d)].mean("pps") if (s, d) in tx else None,
        "delivered_grid.csv": delivered,
        "loss_grid.csv": loss,
        "rtt_p99_grid.csv": lambda s, d: (tx[(s, d)].mean("rtt_p99_us")
                                          if (s, d) in tx else None),
    }
    for name, cell in grids.items():
        with open(os.path.join(gdir, name), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["src\\dst"] + hosts)
            for s in hosts:
                row = [s]
                for d in hosts:
                    v = None if s == d else cell(s, d)
                    row.append("" if v is None else "%.1f" % v)
                w.writerow(row)
    log("")
    log("  wrote %s/{%s}" % (gdir, ",".join(sorted(grids))))


def _loss_of(part, whole):
    return max(0.0, 100.0 - pct(part, whole)) if whole else 0.0


def _standouts(losses, floor, scale):
    """(hosts, median): the hosts in `losses` (host -> %) at `floor` or
    more and at least `scale` times the median host's loss, worst first, at
    most three. A fleet of fewer than three has no median to stand out of."""
    if len(losses) < 3:
        return [], 0.0
    ranked = sorted(losses.values())
    median = ranked[len(ranked) // 2] if len(ranked) % 2 else \
        (ranked[len(ranked) // 2 - 1] + ranked[len(ranked) // 2]) / 2.0
    out = [(h, l) for h, l in losses.items()
           if l >= floor and l >= median * scale]
    return sorted(out, key=lambda kv: (-kv[1], kv[0]))[:3], median


def _cpu_words(agg):
    """How busy a host's CPU is, in words a hint can quote."""
    return ("busiest core %.0f%%, box %.0f%%"
            % (agg.mean("cpu_max_pct"), agg.mean("cpu_pct")))


def _summary_hints(rx_size, hostagg, flowcount, target, tx_pps, rep_pps,
                   fwd_pps, rtt_p50, rtt_p99, coverage=None, disk=None,
                   tx_size=None, stats=None, paths=None, send_errors=None):
    """Turn what the numbers say into what to do next.

    `stats` (from `_per_host`) and `paths` (from `_host_paths`) let a hint
    name the host it is about, with that host's own figures, rather than
    reason from the fleet's totals (MX-015)."""
    hints = []
    stats = stats or {}
    paths = paths or {}
    tx_size = tx_size or 0
    if send_errors:
        # First: they are loss no other rule can place, since the packets
        # never left the host (MX-023).
        worst = sorted(send_errors.items(), key=lambda kv: (-kv[1], kv[0]))
        hints.append("%s send(s) failed on %d host(s), most on %s (%s): the "
                     "kernel refused them before they reached the wire -- a "
                     "full socket send buffer, or no route to the peer. A "
                     "refused request leaves its flow short of its target; a "
                     "refused reply counts as a lost round trip the fabric "
                     "never saw. `mx logs` says why the first send failed, "
                     "and what socket buffers each agent was granted; for a "
                     "full buffer, raise `mx start --sndbuf` or lower --pps."
                     % (fmt_count(sum(send_errors.values())), len(send_errors),
                        worst[0][0], fmt_count(worst[0][1])))
    # A worker blocked on its disk is not reading its sockets: requests
    # queue in the receive buffer and overflow it, replies wait to be
    # drained, and the flows it feeds fall behind their target. Every one of
    # those reads like the network unless the disk is named first.
    disk_busy = sorted((disk or {}).get("busy", {}).items(),
                       key=lambda kv: -kv[1])
    disk_bound = [(h, b) for h, b in disk_busy if b >= DISK_BUSY_HOT]
    if disk_bound:
        worst = disk_bound[0]
        workers = int(hostagg[worst[0]].mean("workers") or 1) \
            if worst[0] in hostagg else 1
        depth = disk["depth"].get(worst[0], 1)
        if depth == 1:
            lever = ("Each worker does one I/O at a time (%s has %d): `mx "
                     "start --disk-depth 8` keeps 8 in flight per worker, "
                     "which is what a high-latency disk needs" % (worst[0],
                                                                 workers))
        else:
            lever = ("%s's %d worker(s) each keep %d I/Os in flight and "
                     "fill them: raise --disk-depth further" % (worst[0],
                                                               workers, depth))
        hints.append("%d host(s) are held up by the disk -- the busiest worker "
                     "on %s keeps %.0f%% of its I/O capacity busy. The disk, "
                     "not the fabric, is setting the pace of this run, and a "
                     "worker whose disk cannot keep up leaves packets waiting "
                     "in its socket buffers, so the loss and RTT here include "
                     "disk time. %s, or raise --workers, point --remote-dir at "
                     "a faster disk, or lower --pps to the rate the disks "
                     "sustain."
                     % (len(disk_bound), worst[0], worst[1], lever))
    if coverage:
        measured, total, cycle = coverage
        if measured < total:
            hints.append("the rotation has measured %d of %d ordered pairs "
                         "(%.1f%%). A full cycle takes %s -- keep the run "
                         "alive at least that long (mx run --for %d) and "
                         "every pair gets its turn."
                         % (measured, total, pct(measured, total),
                            fmt_secs(cycle), int(cycle + cycle // 10)))
    hot = [(h, a.mean("cpu_max_pct")) for h, a in hostagg.items()
           if a.mean("cpu_max_pct") >= 85.0]
    # Each worker is one Python process, so the GIL caps it near 100% of a
    # single core. The busiest worker, not the box-wide figure, is what
    # says "you are measuring the tool, not the network".
    busy_agents = [(h, a.mean("agent_cpu_pct")) for h, a in hostagg.items()
                   if a.mean("agent_cpu_pct") >= 75.0]
    short = target and tx_pps < target * 0.95
    # A hot host explains a shortfall only if it is short itself: with its
    # own figures to hand, a hint names those, not every hot box (MX-015).
    hot_short = [h for h, _ in sorted(hot) if h not in stats
                 or stats[h]["sent"] < stats[h]["target"] * 0.95]
    hot_names = set(h for h, _ in hot) | set(h for h, _ in busy_agents)
    fwd_loss = max(0.0, 100.0 - pct(fwd_pps, tx_pps)) if tx_pps else 0.0
    ret_loss = max(0.0, pct(fwd_pps, tx_pps) - pct(rep_pps, tx_pps)) if tx_pps else 0.0

    if busy_agents:
        worst = max(busy_agents, key=lambda kv: kv[1])
        agg = hostagg[worst[0]]
        workers = int(agg.mean("workers") or 1)
        peers = flowcount.get(worst[0], 0)
        lead = ("sending %.0f%% of target, and " % pct(tx_pps, target)
                if short else "")
        hints.append("%sthe busiest agent worker on %s is at %.0f%% of a core: "
                     "that worker, not the fabric, is the ceiling. One worker "
                     "is one python process and one GIL, so it stops near 100%% "
                     "of a single core (~%s of request+reply)."
                     % (lead, worst[0], worst[1], fmt_pps(WORKER_PPS)))
        box = agg.mean("cpu_pct")
        # Workers cannot outnumber flows: inbound requests are spread by
        # hashing the 4-tuple, so a mesh with few peers has few tuples to
        # spread however many cores the box has. --streams is the lever --
        # but only where the flows are what holds the workers down, which
        # with one stream a pair is exactly peers + 1 of them: fewer is
        # --workers or auto's cap, more means --streams is in use already.
        # And on a box whose cores are all busy, neither helps (MX-015).
        if box >= CPU_BOUND_PCT:
            hints.append("%s's CPU is spent as a whole (%s): more workers "
                         "or streams would only share out the same cores. "
                         "Lower --pps, or move some of its load onto other "
                         "hosts." % (worst[0], _cpu_words(agg)))
        elif workers == peers + 1:
            hints.append("%s is running %d worker(s) for %d peer(s), which is "
                         "the most it can use: workers are capped by the number "
                         "of flows, because each pair is one socket and one "
                         "4-tuple. Add `mx start --streams 8` -- it splits each "
                         "pair's rate across 8 sockets, so the load spreads over "
                         "8x the workers, NIC receive queues and ECMP paths. The "
                         "offered rate does not change."
                         % (worst[0], workers, peers))
        else:
            hints.append("%s runs %d worker(s), and has cores to spare (%s): "
                         "raise `mx start --workers N`; past that, add hosts "
                         "or lower --pps." % (worst[0], workers, _cpu_words(agg)))
    elif short and hot_short:
        hints.append("sending %.0f%% of target and %d host(s) short of their "
                     "own have a core at >=85%% (%s): something on those boxes "
                     "is CPU bound, and it is not the network. Lower --pps or "
                     "spread the load over more hosts."
                     % (pct(tx_pps, target), len(hot_short),
                        ", ".join(hot_short[:3])))
    elif short and not disk_bound and disk_busy \
            and disk_busy[0][1] >= DISK_BUSY_NOTICED:
        # Below the disk-bound line, but enough to explain a shortfall: a
        # pacer that stalls on a disk write loses the tokens that overflow
        # its small bucket meanwhile, rather than bursting to catch up.
        hints.append("sending %.0f%% of the target rate, with CPU to spare "
                     "but the busiest worker (on %s) keeping %.0f%% of its "
                     "disk I/O capacity busy: a worker waiting on its disk is "
                     "not sending, so the shortfall is the disk's. Raise `mx "
                     "start --disk-depth` (more I/O in flight per worker) or "
                     "--workers, or lower --pps."
                     % (pct(tx_pps, target), disk_busy[0][0], disk_busy[0][1]))
    elif short and not disk_bound:
        hints.append("sending only %.0f%% of the target rate with CPU to "
                     "spare: a flow may have failed to open (check `mx logs`), "
                     "or the run was too short for the first interval's "
                     "startup cost to average out -- try a longer `--for`."
                     % pct(tx_pps, target))
    # Where the loss is, host by host (MX-015). A host losing many times
    # what the median host does is named first: the fleet's totals average
    # one bad link into a small number that no other rule looks at.
    loss = _loss_of(rep_pps, tx_pps)
    own = dict((h, _loss_of(st["back"], st["sent"]))
               for h, st in stats.items() if st["sent"] > 0)
    outliers, median = _standouts(own, OUTLIER_LOSS_PCT, OUTLIER_FACTOR)
    for host, lost in outliers:
        st = stats[host]
        agg = hostagg.get(host)
        if agg and (host in hot_names):
            why = ("Its CPU is busy (%s): look there first, and compare its "
                   "interrupts and receive queues with a clean host's -- one "
                   "core taking every interrupt drops packets with the box "
                   "half idle." % _cpu_words(agg))
        else:
            why = ("Its CPU is not the cause (%s): look at its link -- card, "
                   "optic, cable, switch port -- which carries %s out and %s "
                   "in."
                   % (_cpu_words(agg) if agg else "no host row",
                      fmt_gbps(wire_bps(st["sent"], tx_size)
                               + wire_bps(st["served_rep"], rx_size)),
                      fmt_gbps(wire_bps(st["served"], tx_size)
                               + wire_bps(st["back"], rx_size))))
        hints.append("%s loses %.2f%% of its round trips, where the median "
                     "host loses %.2f%%: the trouble is at %s, or on its "
                     "paths. %s `mx summarize --grid g` shows which: in "
                     "loss_grid.csv a dark row is its own requests failing, "
                     "a dark column its peers' requests to it."
                     % (host, lost, median, host, why))
    to_lossy = sorted(((h, _loss_of(p["arrived"], p["to"]))
                       for h, p in paths.items() if p["to"] > 0),
                      key=lambda kv: (-kv[1], kv[0]))
    to_lossy = [(h, l) for h, l in to_lossy
                if l >= max(1.0, 2 * fwd_loss)][:3]
    replies_lossy = sorted(((h, _loss_of(p["home"], p["replied"]))
                            for h, p in paths.items() if p["replied"] > 0),
                           key=lambda kv: (-kv[1], kv[0]))
    replies_lossy = [(h, l) for h, l in replies_lossy
                     if l >= max(1.0, 2 * ret_loss)][:3]
    # The disk is a suspect for loss well before it is the bottleneck: one
    # slow I/O stalls the worker for its whole duration, and the socket
    # buffers behind it only hold so many packets.
    disk_suspect = disk_busy[0] if disk_busy and \
        disk_busy[0][1] >= DISK_BUSY_NOTICED else None
    if fwd_loss > 1.0 and disk_suspect:
        hints.append("%.1f%% of requests never arrive, and the receivers are "
                     "busy on their disks (up to %.0f%% of a worker's time, on "
                     "%s): a request that lands while a worker is mid-I/O "
                     "waits in the socket buffer, and is dropped when that "
                     "fills. Rule the disk out before the fabric -- the same "
                     "matrix without --disk tells you which."
                     % (fwd_loss, disk_suspect[1], disk_suspect[0]))
    elif fwd_loss > 1.0 and to_lossy:
        # Most of the loss is on its way to a few hosts: their own CPU says
        # whether it is their software or their path, not the hottest box
        # in the fleet, which may be busy for its own reasons (MX-015).
        host, lost = to_lossy[0]
        others = "" if len(to_lossy) == 1 else " (and %s)" % ", ".join(
            "%s, %.1f%%" % kv for kv in to_lossy[1:])
        if host in hot_names:
            hints.append("%.1f%% of requests never arrive, most of them on "
                         "their way to %s (%.1f%% of what is sent to it)%s, "
                         "whose CPU is pegged (%s): it is dropping them in "
                         "software before the fabric gets the blame. Try `mx "
                         "start --workers 4` (or more) and `--rcvbuf "
                         "16777216`." % (fwd_loss, host, lost, others,
                                         _cpu_words(hostagg[host])))
        else:
            hints.append("%.1f%% of requests never arrive, most of them on "
                         "their way to %s (%.1f%% of what is sent to it)%s, "
                         "and its CPU is not the cause (%s): they are lost on "
                         "the path into it -- its card, optic, cable or switch "
                         "port, or a card already full."
                         % (fwd_loss, host, lost, others,
                            _cpu_words(hostagg[host]) if host in hostagg
                            else "no host row"))
    elif fwd_loss > 1.0 and not (hot or busy_agents):
        hints.append("%.1f%% of requests never arrive and nothing is CPU bound: "
                     "that is the fabric dropping. Re-run with a lower --pps to "
                     "find the knee, or `mx summarize --grid g` and look for a "
                     "dark row (sick sender) or column (sick receiver)." % fwd_loss)
    elif fwd_loss > 1.0:
        hints.append("%.1f%% of requests never arrive, spread over the "
                     "receivers, while CPU is pegged on %s: the receivers are "
                     "dropping them in software before the fabric gets the "
                     "blame. Try `mx start --workers 4` (or more) and "
                     "`--rcvbuf 16777216`."
                     % (fwd_loss, ", ".join(sorted(hot_names)[:3])))
    if ret_loss > 1.0 and disk_suspect:
        hints.append("%.1f%% of the loss is on the reply path only, while "
                     "workers spend up to %.0f%% of their time on disk I/O "
                     "(%s). A requester that is mid-write when its replies "
                     "land leaves them in its flow socket's buffer -- the "
                     "kernel default, a few dozen large replies -- and drops "
                     "the rest. Compare a run without --disk before blaming "
                     "the return path; a deeper --disk-depth, or more "
                     "--workers, spreads the stalls."
                     % (ret_loss, disk_suspect[1], disk_suspect[0]))
    elif ret_loss > 1.0 and not disk_bound and stats:
        # The figure that means something is one host's: the fleet's total
        # reply rate is no link's (MX-015). The host whose replies are lost
        # most, if one stands out; otherwise the one sending the most.
        if replies_lossy:
            host, lost = replies_lossy[0]
            lead = ("most of it in %s's replies (%.1f%% of them lost)"
                    % (host, lost))
        else:
            host = max(sorted(stats), key=lambda h: stats[h]["served_rep"])
            lead = "spread over the hosts; the busiest replier is %s" % host
        h = stats[host]
        hints.append("%.1f%% of the loss is on the reply path only, %s. With "
                     "rx_size=%d it sends %s of replies on the wire against "
                     "%s of its own requests: if that is near its card's "
                     "speed, the reply leg is the limit (`mx check "
                     "--nic-gbps` says what the plan needs of each card)."
                     % (ret_loss, lead, rx_size,
                        fmt_gbps(wire_bps(h["served_rep"], rx_size)),
                        fmt_gbps(wire_bps(h["sent"], tx_size))))
    elif ret_loss > 1.0 and not disk_bound:
        hints.append("%.1f%% of the loss is on the reply path only. With "
                     "rx_size=%d that direction carries %s across the fleet "
                     "-- if that is more than the forward direction, the "
                     "return leg is the bottleneck."
                     % (ret_loss, rx_size,
                        fmt_gbps(wire_bps(rep_pps, rx_size))))
    if loss > LOSS_NOTICED_PCT and fwd_loss <= 1.0 and ret_loss <= 1.0 \
            and not outliers:
        # Under every other loss rule's 1%, and still more than a clean
        # fabric loses: said, not passed over as nothing wrong (MX-015).
        hints.append("%.2f%% of round trips fail (%.2f%% forward, %.2f%% on "
                     "the way back): under the 1%% the other hints look for, "
                     "but more than the %.1f%% a clean fabric stays under. "
                     "`mx summarize --grid g`, then loss_grid.csv: hot cells "
                     "scattered over the grid point at paths between "
                     "switches; a dark row or column, at one host."
                     % (loss, fwd_loss, max(0.0, loss - fwd_loss),
                        LOSS_NOTICED_PCT))
    disk_p99 = max([(disk or {}).get(side, {}).get("p99_us") or 0
                    for side in ("rd", "wr")] or [0])
    if rtt_p50 and rtt_p99 > rtt_p50 * 5 and rtt_p99 > 1000 and disk_p99:
        # With a disk in the loop the round trip carries the disk's own
        # tail, which is long by nature: say so before the fabric is blamed.
        hints.append("p99 (%s) is far above p50 (%s), and the round trip "
                     "includes the disks, whose own worst-host p99 is %s -- "
                     "and a worker stuck on a slow I/O delays every packet "
                     "queued behind it. Run the same matrix without --disk: "
                     "if the tail collapses, it was the disks; if it stays, "
                     "lower the rate until it does."
                     % (fmt_us(rtt_p99), fmt_us(rtt_p50), fmt_us(disk_p99)))
    elif rtt_p50 and rtt_p99 > rtt_p50 * 5 and rtt_p99 > 1000:
        hints.append("p99 (%s) is far above p50 (%s): queues are building "
                     "somewhere. Lower the rate until the tail collapses -- that "
                     "point is the fabric's usable packet rate."
                     % (fmt_us(rtt_p99), fmt_us(rtt_p50)))
    if not hints:
        if target and tx_pps >= target * 0.98 and pct(rep_pps, tx_pps) >= 99.5:
            hints.append("everything is landing at the target rate. Raise --pps "
                         "(or use `mx gen --pps max`) and re-run until loss or "
                         "the p99 tail appears -- that is the fabric's limit.")
        else:
            hints.append("nothing looks wrong. `mx hints` lists the usual goals "
                         "and the command for each.")
    log("")
    log("  WHAT TO DO NEXT")
    for h in hints:
        _wrap("    * ", h)


def _wrap(prefix, text, width=78):
    for line in textwrap.wrap(text, width=width, initial_indent=prefix,
                              subsequent_indent=" " * len(prefix)):
        log(line)


# ---------------------------------------------------------------------------
# export: a run as an overlay for the datacenter layout viewer
# ---------------------------------------------------------------------------
#
# The viewer (github.com/MartinGallagher-code/datacenter_visualization) draws
# a floor from a `.dc` layout and colours it from a results file: one sample
# per line,
#
#     <test>  <target>  <value>  [key=value ...]
#
# tab separated, append-only, with `!test` lines carrying each overlay's
# units and palette direction. `mx export >> results.tsv` after every run is
# the whole integration; `--json` writes the same samples as NDJSON for a
# pipeline rather than a person.
#
# The numbers are the ones `mx summarize` prints, computed here, by the
# report's own rules: a blank cell is "not measured" and never zero, a
# layered run's rates come from the host rows because most pairs are idle
# most of the window, loss is a ratio of totals rather than a mean of
# ratios, and latency is the worst peer's rather than a percentile of
# percentiles. That is why this is an export and not somebody else's
# importer -- a tool reading reports/*.csv from outside cannot know any of
# it, and every one of those rules is the difference between a number and a
# flattering number.

# (test, `!test` metadata). One sample per host per window, from the
# aggregates `mx summarize` prints.
EXPORT_HOST_TESTS = [
    ("pps", 'unit=pps higher=good decimals=0 short=PPS label="Requests sent"'),
    ("rep_pps", 'unit=pps higher=good decimals=0 short=REP label="Replies received"'),
    ("served_pps", 'unit=pps higher=good decimals=0 short=SRV label="Requests arriving here"'),
    ("request_gbps", 'unit=Gb/s higher=good decimals=2 short=REQ label="Requests on the wire"'),
    ("egress_gbps", 'unit=Gb/s higher=good decimals=2 short=EGR label="Egress on the wire"'),
    # Only with --nic-gbps. The reading a relative overlay cannot give: when
    # the whole fleet is at half its NICs' rate, every host sits at 100% of a
    # median that is itself wrong, and only an absolute scale shows it.
    ("line_util", 'unit=% higher=good min=0 max=100 agg=median decimals=0 short=UTIL label="Egress vs NIC line rate"'),
    # Each host against the fleet's own median, on a diverging ramp pinned at
    # 0-200%: 100% is "normal for this fabric", and no one has to know what
    # good looks like on this hardware. It is the only relative reading an
    # unpaced run has, since `max` leaves nothing to be achieved against.
    #
    # agg=median, and the choice carries the meaning. Every host in a mesh
    # talks to the sick host, so `min` reddens the whole floor and hides it;
    # a host that is itself slow has all of its flows slow, so its median
    # drops while a healthy host with one bad peer stays near 100%. That is
    # "I am slow" against "I have a slow peer".
    ("rel_median", 'unit=% higher=good palette=rdbu min=0 max=200 agg=median decimals=0 short=REL label="Packet rate vs fleet median"'),
    ("loss", 'unit=% higher=bad decimals=2 short=LOSS label="Round-trip loss"'),
    ("forward_loss", 'unit=% higher=bad decimals=2 short=FWD label="Requests lost on the way out"'),
    ("return_loss", 'unit=% higher=bad decimals=2 short=RET label="Replies lost on the way back"'),
    # Diverging around 100% for the same reason as rel_median: on target is
    # the midpoint, not the top of a ramp.
    ("achieved", 'unit=% higher=good palette=rdbu min=0 max=200 agg=median decimals=0 short=ACHV label="Rate sent vs target"'),
    # agg=min: a rack has come round only when its slowest host has.
    ("coverage", 'unit=% higher=good min=0 max=100 agg=min decimals=0 short=COV label="Peers measured so far"'),
    ("rtt_avg", 'unit=us higher=bad decimals=0 short=AVG label="RTT mean over this host\'s flows"'),
    ("rtt_p50", 'unit=us higher=bad decimals=0 short=P50 label="RTT p50, worst peer"'),
    # Already the worst peer's; agg=max keeps it the worst peer's when a rack
    # is collapsed, rather than averaging the sick pair away.
    ("rtt_p99", 'unit=us higher=bad agg=max decimals=0 short=P99 label="RTT p99, worst peer"'),
    ("rtt_max", 'unit=us higher=bad agg=max decimals=0 short=MAX label="RTT max, worst peer"'),
    # Percentages pinned to the scale they are really on: auto-fitting makes
    # a 30% peak look alarming for no reason but being the highest.
    ("cpu", 'unit=% higher=bad min=0 max=100 decimals=0 short=CPU label="Host CPU"'),
    ("cpu_core", 'unit=% higher=bad min=0 max=100 agg=max decimals=0 short=CORE label="Busiest core"'),
    # Not pinned: this one is a share of ONE core and a multi-core box can
    # report above 100%. agg=max -- one pegged worker is the ceiling for its
    # whole rack, and a mean would bury it.
    ("agent_cpu", 'unit=% higher=bad agg=max decimals=0 short=ACPU label="Busiest mx worker, share of a core"'),
    # --disk runs only, from the host rows; a run without a disk has none of
    # these rather than a floor of zeros. Throughput sums when a rack is
    # collapsed -- a rack's disks do add up -- while latency and busy keep
    # the worst host, for the same reason rtt_p99 and agent_cpu do.
    ("disk_read_mbs", 'unit=MB/s higher=good agg=sum decimals=1 short=DRD label="Disk read"'),
    ("disk_write_mbs", 'unit=MB/s higher=good agg=sum decimals=1 short=DWR label="Disk write"'),
    ("disk_read_iops", 'unit=IOPS higher=good agg=sum decimals=0 short=RIOP label="Disk read operations"'),
    ("disk_write_iops", 'unit=IOPS higher=good agg=sum decimals=0 short=WIOP label="Disk write operations"'),
    ("disk_read_p99", 'unit=us higher=bad agg=max decimals=0 short=DRP99 label="Disk read p99"'),
    ("disk_write_p99", 'unit=us higher=bad agg=max decimals=0 short=DWP99 label="Disk write p99"'),
    ("disk_busy", 'unit=% higher=bad min=0 max=100 agg=max decimals=0 short=DISK label="Busiest mx worker, disk I/O capacity in use"'),
    ("peers", 'higher=good agg=min decimals=0 short=PEER label="Flows this host sends"'),
    ("workers", 'higher=good agg=min decimals=0 short=WRK label="Agent worker processes"'),
    ("intervals", 'higher=good agg=min decimals=0 short=IVL label="Report intervals in the window"'),
    ("state", 'agg=last short=STATE label="Did this host report?"'),
]

# One sample per flow, under their own names so that `max` on a peer
# overlay reads as "the worst peer of this host" -- and so that per-peer
# samples can never be averaged in with the per-host ones.
EXPORT_PEER_TESTS = [
    ("peer_pps", 'unit=pps higher=good agg=mean decimals=0 short=PPS label="Requests sent to one peer"'),
    ("peer_loss", 'unit=% higher=bad agg=max decimals=2 short=LOSS label="Round-trip loss, worst peer"'),
    ("peer_rtt_p99", 'unit=us higher=bad agg=max decimals=0 short=P99 label="RTT p99, worst peer"'),
]

# --raw: the columns a `dir=host` row carries as they stand, one sample per
# reporting interval. The overlays that have no per-interval meaning are
# still written once per host alongside them, so --raw is a superset of the
# default rather than a different set.
EXPORT_RAW_COLUMNS = [
    ("pps", "pps"),
    ("rep_pps", "rep_pps"),
    ("loss", "loss_pct"),
    ("rtt_p50", "rtt_p50_us"),
    ("rtt_p99", "rtt_p99_us"),
    ("cpu", "cpu_pct"),
    ("cpu_core", "cpu_max_pct"),
    ("agent_cpu", "agent_cpu_pct"),
]

# The overlays a host row's disk columns become, each already in its
# overlay's unit. Shared by the windowed export and --raw.
EXPORT_DISK_COLUMNS = [
    ("disk_read_mbs", "disk_rd_mb_s"),
    ("disk_write_mbs", "disk_wr_mb_s"),
    ("disk_read_iops", "disk_rd_iops"),
    ("disk_write_iops", "disk_wr_iops"),
    ("disk_read_p99", "disk_rd_p99_us"),
    ("disk_write_p99", "disk_wr_p99_us"),
    ("disk_busy", "disk_busy_pct"),
]
EXPORT_RAW_COLUMNS += EXPORT_DISK_COLUMNS

EXPORT_META = dict(EXPORT_HOST_TESTS + EXPORT_PEER_TESTS)


# A results line is whitespace separated, and a double quote is how a value
# with a space in it is written -- so neither can appear inside a field.
BAD_IN_FIELD = ' \t\n\r"'


def _fmt_num(value):
    """A number for a results file: four significant digits, fixed
    notation. `%g` would write a megapacket rate as 1.235e+06, which is
    correct and unreadable in a file people grep."""
    text = "%.4g" % value
    if "e" in text or "E" in text:
        text = "%.0f" % value
    return text


def _report_number(cell):
    """A report cell as a float, or None when it is blank or unparseable.

    Blank means "not measured" everywhere in a report, and importing it as
    zero is the one mistake that quietly flatters every number downstream.
    """
    if cell is None:
        return None
    text = str(cell).strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _load_names(path):
    """`--names`: mx host name -> the name the layout knows it by.

    One mapping per line, `mxname target`, separated by whitespace or '='.
    Blank lines and '#' comments are ignored, and a host the file does not
    mention keeps its matrix name -- so the file only has to carry the
    exceptions.
    """
    names = {}
    try:
        with open(path) as f:
            for lineno, raw in enumerate(f, 1):
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.replace("=", " ").split()
                if len(parts) != 2:
                    die("%s line %d: want `mxname target`, got %r"
                        % (path, lineno, line))
                names[parts[0]] = parts[1]
    except OSError as exc:
        die("cannot read %s: %s" % (path, exc))
    return names


class Overlay(object):
    """The results file being built: `!test` declarations, then samples.

    A test is declared the first time something is filed under it, so an
    overlay never appears in the file with no data behind it.
    """

    def __init__(self, test_prefix="mx_", target_prefix="", names=None,
                 run=None, meta_table=None):
        self.meta_table = EXPORT_META if meta_table is None else meta_table
        self.test_prefix = test_prefix
        self.target_prefix = target_prefix
        self.names = names or {}
        self.run = run
        self.meta = []          # [(test, "key=value ...")]
        self.samples = []       # [(test, target, value, [key=value ...])]
        self._declared = set()

    def target(self, host):
        """The layout's name for an mx host: mapped by --names, then
        prefixed by --target-prefix. The viewer resolves a bare name, a
        path, or any unique tail of a path, so `wr01r01u07`, `R01/u07` and
        `DH1/A/R01/u07` all land on the same node."""
        name = self.target_prefix + self.names.get(host, host)
        if not name or any(c in name for c in BAD_IN_FIELD):
            die("target %r: a results file is whitespace separated and quote "
                "aware, so a target can hold neither (host %r)" % (name, host))
        return name

    def add(self, test, host, value, extras=()):
        """File one sample. `None` is dropped: not measured is not zero."""
        if value is None:
            return
        if not isinstance(value, str):
            if value != value or value in (float("inf"), float("-inf")):
                return
            value = _fmt_num(value)
        name = self.test_prefix + test
        if test not in self._declared:
            self._declared.add(test)
            meta = self.meta_table.get(test)
            if meta:
                self.meta.append((name, meta))
        extras = list(extras)
        if self.run:
            extras.append("run=%s" % self.run)
        self.samples.append((name, self.target(host), value, extras))

    def tsv_lines(self, with_meta=True):
        out = []
        if with_meta:
            for test, meta in self.meta:
                out.append("!test\t%s\t%s" % (test, meta))
        for test, target, value, extras in self.samples:
            out.append("\t".join([test, target, value] + extras))
        return out

    def json_lines(self, with_meta=True):
        """NDJSON: one object per line, so concatenating two runs is still a
        valid file -- which a top-level `[ ... ]` array would not be."""
        out = []
        if with_meta:
            for test, meta in self.meta:
                entry = {"!test": test}
                entry.update(_meta_pairs(meta))
                out.append(json.dumps(entry, sort_keys=True))
        for test, target, value, extras in self.samples:
            number = _report_number(value)
            entry = {"test": test, "target": target,
                     "value": value if number is None else number}
            if extras:
                entry["meta"] = _meta_pairs(" ".join(extras))
            out.append(json.dumps(entry, sort_keys=True))
        return out


def _meta_pairs(text):
    """`unit=us higher=bad label="RTT p50"` -> a dict, quotes removed."""
    pairs = {}
    for token in shlex.split(text):
        if "=" in token:
            key, value = token.split("=", 1)
            pairs[key] = value
    return pairs


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return None
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def _peer_coverage(rows, m):
    """host -> % of the peers it should measure that it has measured yet.

    Only a layered run needs this: its rotation reaches each peer once per
    cycle, so a floor plan drawn before a full cycle has elapsed is showing
    a partial mesh, and this is the overlay that says which hosts are still
    short. Counted over the whole report history rather than the window --
    coverage is cumulative, unlike every rate here.
    """
    seen = {}
    for r in rows:
        if r.get("dir") != "tx" or not r.get("pps"):
            continue
        try:
            if float(r["pps"]) <= 0:
                continue
        except ValueError:
            continue
        seen.setdefault(r["host"], set()).add(r["peer"])
    total = len(m.hosts) - 1
    if total < 1:
        return {}
    return dict((host, pct(len(peers), total)) for host, peers in seen.items())


def cmd_export(args):
    m = load_matrix(args.matrix) if os.path.isfile(args.matrix) else None
    if m is None:
        if not args.no_collect:
            die("matrix not found: %s -- `mx export --no-collect` exports the "
                "reports already in %s/ without it" % (args.matrix, args.reports))
        # Everything but the roll call survives without it: a host that never
        # reported is only knowable from the list of hosts there should be.
        sys.stderr.write("[mx] export: no %s, so hosts that never reported "
                         "cannot be listed\n" % args.matrix)

    stdout = args.output in ("-", "")
    if not args.no_collect:
        # `mx collect` narrates to stdout, which is where the results file
        # itself goes when there is no -o. Nothing but samples may land there.
        saved = sys.stdout
        if stdout:
            sys.stdout = sys.stderr
        try:
            uncollected = cmd_collect(args)
        finally:
            sys.stdout = saved
        # As summarize: a host that gave no report would be exported from
        # whatever its file here held before (MX-012, MX-031).
        if uncollected:
            die("collecting failed, so the reports in %s/ may not be this "
                "run's -- nothing exported. Fix the hosts above, or `mx "
                "export --no-collect` to export the files as they are"
                % args.reports, code=1)

    paths = _report_paths(args.reports, m)
    if not paths:
        die("no reports in %s/ -- is the run started? (mx status)" % args.reports)
    rows = _read_reports(paths)
    if not rows:
        die("reports are empty -- give the agents an interval or two, then retry")

    # --window 0: the whole history -- of the span every agent was running.
    recent, trim = _window_rows(rows, args.window)
    if not recent:
        die("no rows in the last %ds -- widen --window, or --window 0 for "
            "everything the reports hold" % args.window)

    # The matrix is the authority on whether a run is layered; without one,
    # the layer column says so just as well.
    layered = (m.layering is not None) if m else any(r.get("layer") for r in recent)
    tx, srv, hostagg = _aggregate(recent)
    if not tx and not hostagg:
        die("nothing measured in the window -- are the agents still running? "
            "(mx status)")
    nticks = {h: a.counts.get("pps", 0) for h, a in hostagg.items()}
    tx_size, rx_size = _report_sizes(
        recent, m.tx_size if m else 64, m.rx_size if m else 64)
    stats = _per_host(tx, srv, hostagg, nticks, layered)

    if args.run and any(c in args.run for c in BAD_IN_FIELD):
        die("--run %r: the label is written onto every sample line, so it "
            "can hold no whitespace or quotes" % args.run)

    meta_table = dict(EXPORT_META)
    # With --peers on a full mesh, the per-pair rows fold straight into the
    # headline overlays: pps/loss/rtt_p99 become one sample per flow (tagged
    # peer=), so the viewer draws the measured flows from the metric you
    # already reach for -- the way iperf's export does -- and reduces them
    # back to the host figure with the overlay's own aggregation. It
    # reconstructs the host value exactly: pps sums to the host total,
    # rtt_p99 is the worst peer (max), and loss is the per-peer mean, which
    # equals the weighted host ratio when the mesh is uniform -- and a
    # --peers mesh is. A layered run cannot fold: most pairs are idle most
    # of the window, so per-pair window-means do not sum to the offered rate.
    # There the host figures stay per-host and the flows keep their own
    # mx_peer_* overlays.
    fold_flows = args.peers and not layered
    if fold_flows:
        meta_table["pps"] = meta_table["pps"] + " agg=sum"
    if args.nic_gbps:
        # A known line rate turns the throughput overlays from relative
        # shading into absolute readings: without it the viewer fits the ramp
        # to whatever the run produced, so a floor uniformly at half speed
        # still paints comfortably green.
        for test, top in (("request_gbps", args.nic_gbps),
                          ("egress_gbps", args.nic_gbps)):
            meta_table[test] = "%s min=0 max=%g" % (meta_table[test], top)

    out = Overlay(meta_table=meta_table,
                  test_prefix=args.test_prefix,
                  target_prefix=args.target_prefix,
                  names=_load_names(args.names) if args.names else None,
                  run=args.run)

    forward = _forward_delivery(stats, srv, nticks, layered)
    coverage = _peer_coverage(rows, m) if (layered and m) else {}
    # The fleet's own median rate, which is what makes a host's number
    # readable without knowing the hardware. One host is not a fleet, and a
    # median of one would paint it a confident 100%.
    rates = [h["sent"] for h in stats.values() if h["sent"] > 0]
    fleet_median = _median(rates) if len(rates) > 1 else None

    if args.raw:
        for r in recent:
            if r.get("dir") != "host":
                continue
            extras = ["ts=%s" % r["ts"]]
            for test, column in EXPORT_RAW_COLUMNS:
                out.add(test, r["host"], _report_number(r.get(column)), extras)
            target_pps = _report_number(r.get("target_pps"))
            sent = _report_number(r.get("pps"))
            if target_pps and sent is not None:
                out.add("achieved", r["host"], pct(sent, target_pps), extras)

    for host in sorted(stats):
        h = stats[host]
        agg = hostagg.get(host)
        if not args.raw:
            # When folding, pps/loss/rtt_p99 are emitted per pair below so the
            # flow rides the headline overlay; everything else stays per-host.
            if not fold_flows:
                out.add("pps", host, h["sent"])
            out.add("rep_pps", host, h["back"])
            if not fold_flows and h["sent"] > 0:
                out.add("loss", host, max(0.0, 100.0 - pct(h["back"], h["sent"])))
            if h["target"] > 0:
                out.add("achieved", host, pct(h["sent"], h["target"]))
            for test in ("rtt_avg", "rtt_p50", "rtt_p99", "rtt_max"):
                if test == "rtt_p99" and fold_flows:
                    continue
                if h[test] > 0:
                    out.add(test, host, h[test])
            if agg:
                for test, column in [("cpu", "cpu_pct"),
                                     ("cpu_core", "cpu_max_pct"),
                                     ("agent_cpu", "agent_cpu_pct")] \
                        + EXPORT_DISK_COLUMNS:
                    if agg.counts.get(column):
                        out.add(test, host, agg.mean(column))

        # Derived from more than one row, so they have no per-interval
        # meaning and are written once per host in either mode.
        if args.raw:
            # A host row carries no mean or max RTT: those come from its
            # flows' rows, so --raw writes them once per host, as the
            # windowed export does, rather than not at all (MX-017).
            for test in ("rtt_avg", "rtt_max"):
                if h[test] > 0:
                    out.add(test, host, h[test])
        if h["sent"] > 0:
            # What this host's own requests put on the wire, framing
            # included: known from its own rows alone.
            out.add("request_gbps", host, wire_bps(h["sent"], tx_size) / 1e9)
        if fleet_median:
            out.add("rel_median", host, pct(h["sent"], fleet_median))
        if h["served_seen"]:
            out.add("served_pps", host, h["served"])
            # Everything the host puts on the wire: its requests plus the
            # replies it owes the hosts that call it. The number a NIC has
            # to carry -- and only a number at all once the reply half has
            # been measured, which is what served_seen says.
            egress = (wire_bps(h["sent"], tx_size)
                      + wire_bps(h["served_rep"], rx_size)) / 1e9
            out.add("egress_gbps", host, egress)
            if args.nic_gbps:
                # Utilisation is of everything the NIC carries, so it waits
                # on the reply half like egress does rather than reporting a
                # comfortable half-truth from the request side alone.
                out.add("line_util", host, pct(egress, args.nic_gbps))
        arrived = forward.get(host)
        if arrived is not None and h["sent"] > 0:
            # The split that tells a sick sender from a sick receiver:
            # what never arrived, and what arrived but never came back.
            fwd = max(0.0, 100.0 - pct(arrived, h["sent"]))
            out.add("forward_loss", host, fwd)
            out.add("return_loss", host,
                    max(0.0, pct(arrived, h["sent"]) - pct(h["back"], h["sent"])))
        if host in coverage:
            out.add("coverage", host, coverage[host])
        out.add("peers", host, float(h["peers"]))
        out.add("intervals", host, float(nticks.get(host, 0)))
        if agg and agg.counts.get("workers"):
            out.add("workers", host, agg.mean("workers"))

    # Which hosts were heard from, in either mode -- and how a host failed
    # to be, which is not one thing. A host that reported earlier in the run
    # and nothing inside the window went quiet while the run was going; a
    # host with no row anywhere never started. Those need different people.
    for host in sorted(stats):
        out.add("state", host, "REPORTING")
    ever = set(r["host"] for r in rows if r.get("host"))
    silent = sorted(h for h in ever if h not in stats)
    for host in silent:
        out.add("state", host, "SILENT")

    if args.peers:
        # Folded, the flow rides the headline overlay (mx_pps/mx_loss/
        # mx_rtt_p99); layered, it keeps its own mx_peer_* overlay so the
        # host figures above stay the correct per-host aggregate.
        pps_test = "pps" if fold_flows else "peer_pps"
        loss_test = "loss" if fold_flows else "peer_loss"
        rtt_test = "rtt_p99" if fold_flows else "peer_rtt_p99"
        pair_layer = {}
        for r in recent:
            if r.get("dir") == "tx" and r.get("layer"):
                pair_layer.setdefault((r["host"], r["peer"]), r["layer"])
        for (host, peer) in sorted(tx):
            a = tx[(host, peer)]
            extras = ["peer=%s" % out.target(peer)]
            layer = pair_layer.get((host, peer))
            if layer:
                extras.append("layer=%s" % layer)
            sent = a.mean("pps")
            out.add(pps_test, host, sent if sent > 0 else None, extras)
            if layered:
                # A ratio of totals, not of per-row means: the replies still
                # in flight at a layer switch land in a drain row with
                # nothing sent against them, and only the totals put the two
                # halves of that boundary back together.
                total = a.sums.get("pps", 0.0)
                delivered = pct(a.sums.get("rep_pps", 0.0), total) if total else None
            else:
                delivered = pct(a.mean("rep_pps"), sent) if sent > 0 else None
            if delivered is not None:
                out.add(loss_test, host, max(0.0, 100.0 - delivered), extras)
            p99 = a.mean("rtt_p99_us")
            out.add(rtt_test, host, p99 if p99 > 0 else None, extras)

    # Hosts the matrix knows about that said nothing in the window: the one
    # thing a results file can show that a report cannot, because a host
    # with no report has no row to carry it.
    missing = []
    if m:
        for host in m.hosts:
            if host not in stats and host not in ever:
                out.add("state", host, "NO-DATA")
                missing.append(host)

    if not out.samples:
        die("nothing to export from %s/ -- no measured rows in the window"
            % args.reports, code=1)

    # What a reader needs to know a month later, when this file holds
    # thirty runs: what the numbers are of, and what was missing from them.
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    earliest = min(int(float(r["ts"])) for r in recent)
    latest = max(int(float(r["ts"])) for r in recent)
    header = [
        "# mx %s export -- %d host(s), %s, %d sample(s)"
        % (VERSION, len(stats),
           _window_words(recent, args.window), len(out.samples)),
        "# run shape: %d bytes out -> %d bytes back%s%s"
        % (tx_size, rx_size,
           ", %d layers x %gs dwell" % (m.layering.layers, m.layering.dwell)
           if (m and m.layering) else "",
           ", disk=%s" % m.disk if (m and m.disk != "off") else ""),
        "# window covers %s .. %s" % (stamp(earliest), stamp(latest)),
    ]
    if _trim_note(trim):
        header.append("# %s" % _trim_note(trim))
    if args.nic_gbps:
        header.append("# NIC line rate %g Gb/s: mx_line_util included"
                      % args.nic_gbps)
    if silent:
        header.append("# %d host(s) went quiet before the window: %s"
                      % (len(silent), " ".join(silent[:8])))
    if missing:
        header.append("# %d host(s) in the matrix never reported at all: %s"
                      % (len(missing), " ".join(missing[:8])))
    # NDJSON is objects and nothing else: the header goes to stderr, so a
    # JSON reader can take every line of the file (MX-017).
    if args.json:
        for line in header:
            sys.stderr.write(line + "\n")
        lines = out.json_lines(not args.no_meta)
    else:
        lines = header + out.tsv_lines(not args.no_meta)

    if stdout:
        for line in lines:
            sys.stdout.write(line + "\n")
        sys.stdout.flush()
    else:
        with open(args.output, "a" if args.append else "w") as f:
            for line in lines:
                f.write(line + "\n")

    tests = sorted(set(t for t, _target, _v, _e in out.samples))
    sys.stderr.write("[mx] export: %d sample(s) over %d overlay(s) on %d "
                     "host(s) -> %s\n"
                     % (len(out.samples), len(tests), len(stats),
                        "stdout" if stdout else args.output))
    # An overlay is left out when its number was not measured, so say which
    # and why: a sparse overlay is this working, not a bug to hunt.
    no_rx = [h for h in sorted(stats) if not stats[h]["served_seen"]]
    if no_rx:
        sys.stderr.write("[mx] export: %d host(s) have no rx rows, so "
                         "mx_served_pps and mx_egress_gbps are omitted for "
                         "them rather than exported as zero: %s\n"
                         % (len(no_rx), " ".join(no_rx[:8])))
    no_split = [h for h in sorted(stats)
                if forward.get(h) is None and stats[h]["sent"] > 0]
    if no_split:
        sys.stderr.write("[mx] export: %d host(s) have a peer that reported "
                         "nothing, so the forward/return loss split is "
                         "omitted rather than counted short: %s\n"
                         % (len(no_split), " ".join(no_split[:8])))
    if silent:
        sys.stderr.write("[mx] export: %d host(s) reported earlier but not in "
                         "the window (mx_state SILENT): %s\n"
                         % (len(silent), " ".join(silent[:8])))
    if missing:
        sys.stderr.write("[mx] export: %d host(s) in the matrix never reported "
                         "(mx_state NO-DATA): %s\n"
                         % (len(missing), " ".join(missing[:8])))
    return 0


# ---------------------------------------------------------------------------
# run: the whole thing, one command
# ---------------------------------------------------------------------------

def cmd_run(args):
    # A start that fails on some hosts has started the rest, and run gives
    # them no --duration: they sent until someone ran mx stop (MX-007). So
    # run stops what it started itself -- and only that. A host that failed
    # because an agent was already running there keeps it: that is a run
    # someone else had going, not this one's to stop. --keep is about a run
    # that happened; it does not keep half a fleet that never got going.
    started = []
    rc = cmd_start(args, started)
    if rc != 0:
        if started:
            m = load_matrix(args.matrix)
            hosts = [h for h in m.hosts if h in started]
            log("")
            if _stop_hosts(Fleet(m, args), hosts,
                           "stopping the %d host(s) this run started"
                           % len(hosts)):
                log("[mx] not every agent this run started could be "
                    "stopped -- they may still be sending: mx status, "
                    "then mx stop")
        return rc
    wait = args.duration if args.duration > 0 else args.for_seconds
    if getattr(args, "dry_run", False):
        log("[mx] dry run: run would now wait %gs, then summarize%s"
            % (wait, "" if args.keep else " and stop the agents"))
        return 0
    log("")
    log("[mx] running for %gs -- ctrl-c stops the agents and summarizes early"
        % wait)
    m = load_matrix(args.matrix)
    if m.layering and wait < m.layering.cycle():
        log("[mx] note: %gs is less than one full rotation (%s) -- some "
            "ordered pairs will not be measured this run; the summary's "
            "COVERAGE section says which"
            % (wait, fmt_secs(m.layering.cycle())))
    end = time.monotonic() + wait
    try:
        while time.monotonic() < end:
            time.sleep(min(5.0, max(0.0, end - time.monotonic())))
    except KeyboardInterrupt:
        log("")
        log("[mx] interrupted -- summarizing what ran so far")
    args.window = max(args.window, int(min(wait, 300)))
    # The closing stop's result is the run's: a host that could not be
    # stopped is still sending, and exiting 0 over that (as before 1.11.5)
    # told a script the fleet was quiet when it was not (MX-004).
    rc = stopped = 0
    try:
        rc = cmd_summarize(args)
    finally:
        if not args.keep:
            log("")
            stopped = cmd_stop(args)
    if stopped:
        log("[mx] not every agent could be stopped -- they may still be "
            "sending: mx status, then mx stop")
    return rc or stopped


def cmd_doctor(args):
    m = load_matrix(args.matrix)
    fleet = Fleet(m, args)
    log("[mx] local checks")
    log("  python      %d.%d.%d" % sys.version_info[:3])
    for tool in ("ssh", "scp"):
        found = any(os.access(os.path.join(p, tool), os.X_OK)
                    for p in os.environ.get("PATH", "").split(os.pathsep) if p)
        log("  %-11s %s" % (tool, "found" if found else "MISSING"))
    log("  matrix      %s: %s, %s, %d -> %d bytes, port %d"
        % (m.path, plural(len(m.hosts), "host"), plural(len(m.rates), "flow"),
           m.tx_size, m.rx_size, m.port))

    # Every flow is a socket. The agent raises its own SOFT fd limit at
    # startup (no privilege needed), so the only real constraint is the
    # HARD limit -- checked on the hosts, where the sockets open.
    # --streams opens that many sockets to each peer (MX-013).
    need_fds = (len(m.hosts) - 1) * resolve_streams(args.streams) + 64
    #           flows x streams, + listeners/report/headroom
    # With --disk, the data file lives in --remote-dir: report the space on
    # the filesystem that will hold it (the directory itself, or the
    # nearest parent that exists yet).
    disk_check = ""
    if m.disk != "off":
        disk_check = """
dd={d}
while [ ! -d "$dd" ] && [ "$dd" != / ]; do dd=$(dirname "$dd"); done
kb=$(df -Pk "$dd" 2>/dev/null | awk 'NR==2 {{print $4}}')
low=""
[ -n "$kb" ] && [ "$kb" -lt {need_kb} ] 2>/dev/null \
    && low=" DISK-SPACE-LOW(need>{size})"
extra="; disk_free=$((${{kb:-0}} / 1048576))G$low"
""".format(d=shlex.quote(fleet.dir), size=args.disk_size,
           need_kb=resolve_disk_size(args.disk_size) // 1024)
    # agent_running is about this --remote-dir's agent: by its pid file, as
    # `status` does, or with that lost by its working directory. Another
    # matrix's agent on the same host does not make this one busy.
    # The --remote-dir is checked as start will check it (MX-006), so a host
    # whose directory start would refuse is not called ready.
    script = OURS_FN + DIR_CHECK_FN + """
extra=""{disk}
old=""
if command -v {py} >/dev/null 2>&1; then
    py=$({py} -V 2>&1)
    {py} -c 'import sys; sys.exit(sys.version_info < (3, 6))' 2>/dev/null \
        || old=" PYTHON-TOO-OLD(need>=3.6)"
else
    py='MISSING python'
fi
d={d}
running=no
r=$(cd "$d" 2>/dev/null && pwd -P)
if [ -n "$r" ]; then
    pid=$(cat "$d/{pid}" 2>/dev/null)
    if _mx_is_ours "$pid" "$r"; then
        running=yes
    elif ! _mx_scoped; then
        _mx_any && running="unknown(no-/proc)"
    elif [ -n "$(_mx_ours "$r")" ]; then
        running=yes
    fi
fi
fds=$(ulimit -Hn 2>/dev/null || echo ?)
low=""
[ "$fds" != unlimited ] && [ "$fds" -lt {need} ] 2>/dev/null \
    && low=" FDS-TOO-LOW(need>{need})"
echo "$py$old; cores=$(nproc 2>/dev/null || echo ?); nofile_hard=$fds$low; agent_running=$running$extra"
_mx_shared={shared}
_mx_dir_check {dp} || {{ echo "REFUSED: --remote-dir $_mx_bad. {how}"; exit 1; }}
# A marked host is not ready: say so in the exit status too (MX-013).
case "$py$old$low$extra" in
    *MISSING*|*TOO-OLD*|*TOO-LOW*|*SPACE-LOW*) exit 1 ;;
esac
""".format(py=shlex.quote(fleet.python), need=need_fds,
           disk=disk_check, d=shlex.quote(fleet.dir), pid=PID_NAME,
           shared="1" if fleet.shared else "0",
           dp=shlex.quote(_dir_path(fleet.dir)), how=REFUSED_HOW)
    log("")
    failed = fleet.each(lambda h: fleet.sh(h, script, timeout=30),
                        "checking hosts (ssh + python + fd limit)")
    if failed:
        log("[mx] fix those hosts first: key-based ssh must work "
            "non-interactively (ssh-copy-id); `%s` must be Python 3.6 or "
            "later (MISSING, PYTHON-TOO-OLD); a host marked FDS-TOO-LOW needs "
            "its HARD open-file limit above %d (limits.conf / systemd "
            "LimitNOFILE); one marked DISK-SPACE-LOW needs more free space "
            "where --remote-dir is; and a --remote-dir marked REFUSED must "
            "be the ssh user's own." % (fleet.python, need_fds))
        return 1
    if fleet.dry_run:
        log("[mx] dry run: no host was checked")
        return 0
    if need_fds > 512:
        log("[mx] every peer is one socket (~%d per agent here, more with "
            "--streams). The agent raises its own soft fd limit, so only a "
            "host marked FDS-TOO-LOW needs an admin: raise the HARD limit "
            "above %d (limits.conf / systemd LimitNOFILE) before start."
            % (len(m.hosts) - 1, need_fds))
    log("[mx] fleet looks ready: mx start")
    return 0


# ---------------------------------------------------------------------------
# hints
# ---------------------------------------------------------------------------

CHEATSHEET = """\
mx hints -- what you want, and the command that gets it

  RUN SOMETHING RIGHT NOW
    printf '%s\\n' host1 host2 host3 > servers.txt
    mx gen --servers servers.txt --pps 20000
    mx run --for 60
      start everywhere, hold 20k requests/sec per pair for a minute,
      summarize, stop. Nothing is left running.

  SMALL PACKETS, HIGH PACKET RATE (the usual fabric torture test)
    mx gen --servers servers.txt --pps max --tx-size 64 --rx-size 64
    mx start --workers auto
      64-byte requests answered by 64-byte replies, unpaced. Packet rate
      is the metric; bandwidth will be tiny and that is the point.
      `--workers auto` is the default and runs one process per core.

  ASYMMETRIC REQUEST/RESPONSE (small ask, big answer)
    mx gen --servers servers.txt --pps 5000 --tx-size 128 --rx-size 8192
      Emulates an RPC/read workload: every 128-byte request comes back as
      8 KB. Watch the reply direction saturate first.

  PUT THE DISKS IN THE LOOP (storage-shaped request/response)
    mx gen --servers servers.txt --pps 2000 --tx-size 128 --rx-size 8192 \\
        --disk replies
    mx run --for 60
      Every 128-byte request makes its target read 8 KB from a real file
      on its disk and send that back, and the requester writes what
      arrives to its own disk. `--disk requests` is the write-shaped
      opposite (the requester reads, the target writes before it
      answers), `--disk both` does both. Reads and writes are O_DIRECT at
      random offsets, so the page cache cannot absorb them; `mx summarize`
      reports the disks beside the network and says which one is the
      ceiling. The data file lives in --remote-dir (--disk-size, default
      1G), is written once and reused, and `mx clean` removes it. On a
      high-latency disk add `mx start --disk-depth 8`: each worker then
      keeps 8 I/Os in flight instead of one.

  A FIXED BANDWIDTH INSTEAD OF A FIXED PACKET RATE
    mx gen --servers servers.txt --gbps 10 --tx-size 1400
      Sizes the per-pair rate so each host offers 10 Gbps of requests on
      the wire, framing included.

  FIND THE FABRIC'S LIMIT
    mx gen --servers servers.txt --pps 50000 && mx run --for 120
    mx gen --servers servers.txt --pps 100000 && mx run --for 120
      Double until loss appears or the p99 tail lifts off p50. The last
      clean rate is the sustainable all-to-all packet rate. `mx summarize
      --grid g` writes the per-pair grids so you can see which pairs gave
      out first.

  SUSTAINED EQUAL LOAD ON EVERY SERVER, WITHOUT THE FULL MESH
    mx gen --servers servers.txt --peers 8 --pps 100000
      Every host sends to and receives from exactly 8 randomly-shuffled
      others -- all hosts loaded identically and simultaneously, held
      until you stop it, exactly like the full mesh, but with 8 sockets
      per host instead of N-1. At random nearly all flows cross the
      spine, so the fabric still carries the same aggregate. The seed is
      printed and stored in matrix.csv; re-run with --seed to replay the
      same shuffle, or without it to re-roll every path. Combine with
      --streams to multiply the ECMP tuples per flow.

  ONLY SOME PAIRS, OR DIFFERENT RATES PER PAIR
    mx gen ... then edit matrix.csv by hand.
      It is a plain grid: rows send, columns receive, cells are
      packets/sec. Blank a cell to remove that flow, write `max` to let
      that one pair run unpaced. Then `mx start`, or `mx reload` if the
      fleet is already running: start refuses a running host.

  PIN THE TRAFFIC TO ONE NIC
    mx start --bind eth1          (or --bind 192.168.50.)

  WATCH IT LIVE
    mx status --watch 5

  SEE WHERE IT HURTS
    mx summarize --grid grids
      pps_grid.csv, delivered_grid.csv, loss_grid.csv, rtt_p99_grid.csv.
      A dark row is a sick sender, a dark column a sick receiver, a dark
      block a congested pair of leaves.

  GET THE LOGS / STOP / LEAVE NO TRACE
    mx logs            # every agent's stdout into logs/
    mx stop            # agents down, files still there
    mx clean --yes     # agents down, /var/tmp/mx gone, nothing left

  ONE CORE PEGGED WHILE THE REST OF THE BOX IDLES
    mx start --streams 8
      The classic small-mesh problem. Each pair is one socket and one
      4-tuple, and everything downstream -- our worker processes, the
      NIC's receive queues, the fabric's ECMP hash -- spreads load by
      hashing that tuple. With 3 peers there are 3 tuples, so 3 cores do
      the work however many the box has. `--streams N` gives each pair N
      sockets instead of one, splitting its rate across them (the offered
      load is unchanged) and so spreading it over N times as many
      workers, queues and paths. Raise --workers to match.

  WHEN THE NUMBERS DISAPPOINT
    Packet rate is CPU work, and one python process is one GIL: a worker
    sustains ~200k packets/sec of request+reply and stops at 100% of one
    core. `--workers auto` runs one per core, capped at 8 -- on a big box
    say `--workers 32` explicitly. Workers can never outnumber flows, so
    on a small mesh raise --streams first. Watch the `agent` column in
    `mx summarize`: near 100% means that worker is the limit, not the
    network. Meanwhile `mx check --nic-gbps 25 --nic-mpps 15` tells you
    whether you asked for something the NICs could never have done.

  SIZE A RUN BEFORE RUNNING IT
    mx hints --servers servers.txt --pps-per-host 2000000 --tx-size 64
"""


def cmd_hints(args):
    if not (args.pps_per_host or args.gbps_per_host or args.pps_per_pair):
        sys.stdout.write(CHEATSHEET)
        return 0
    if not os.path.isfile(args.servers):
        die("sizing a run needs the server list: --servers %s not found" % args.servers)
    tokens = read_server_list(args.servers)
    n = len(tokens)
    tx_size = check_size("--tx-size", args.tx_size)
    rx_size = check_size("--rx-size", args.rx_size)

    if args.pps_per_pair:
        per_pair = args.pps_per_pair
    elif args.pps_per_host:
        per_pair = args.pps_per_host / (n - 1)
    else:
        per_pair = (args.gbps_per_host * 1e9 / ((tx_size + WIRE_OVERHEAD) * 8.0)
                    / (n - 1))
    per_host = per_pair * (n - 1)
    out_bps = wire_bps(per_host, tx_size) + wire_bps(per_host, rx_size)

    log("to get that across %d hosts (%d flows):" % (n, n * (n - 1)))
    log("")
    log("  per pair        %s" % fmt_pps(per_pair))
    log("  per host        %s of requests out, %s of replies back"
        % (fmt_pps(per_host), fmt_pps(per_host)))
    log("                  %s per NIC direction (requests one way, replies "
        "the other, framing included)" % fmt_gbps(out_bps))
    log("  fleet total     %s requests + %s replies"
        % (fmt_pps(per_host * n), fmt_pps(per_host * n)))
    log("")
    log("  mx gen --servers %s --pps %.0f --tx-size %d --rx-size %d"
        % (args.servers, per_pair, tx_size, rx_size))
    log("  mx check --nic-gbps 25 --nic-mpps 15    # your NIC's real numbers")
    log("  mx run --for 60")
    log("")
    # One worker process sustains ~200k packets/sec of request+reply, and
    # a host does both, so size the workers off the combined rate.
    need = int((per_host * 2) / WORKER_PPS) + 1
    if need > 1:
        log("  that needs about %d worker processes per host (one worker "
            "sustains" % need)
        log("  ~%s of request+reply, and each host does both directions):"
            % fmt_pps(WORKER_PPS))
        log("      mx start --workers %d        # needs >= %d cores per host"
            % (need, need))
        if need > MAX_AUTO_WORKERS:
            log("  `--workers auto` would only use %d, so set it explicitly."
                % MAX_AUTO_WORKERS)
    if need > 32:
        log("  heads up: %s per host is a lot to ask of a socket-based agent."
            % fmt_pps(per_host))
        log("  Past a few Mpps per host the kernel's own UDP path is the limit")
        log("  too -- widen the fleet instead, or reach for AF_XDP/DPDK.")
    if out_bps > 25e9:
        log("  heads up: %s per host needs a 40/100G NIC." % fmt_gbps(out_bps))
    log("  a smaller --tx-size raises packets/sec for the same bandwidth;")
    log("  a bigger --rx-size makes the reply direction the heavy one.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _add_fleet_flags(p):
    p.add_argument("--matrix", default=_env("MX_MATRIX", DEFAULT_MATRIX),
                   help="matrix CSV (default: %(default)s)")
    p.add_argument("--user", default=_env("MX_USER", _env("SSH_USER", "")),
                   help="ssh user (default: your ssh config)")
    # A string default: argparse puts it through _jobs_arg only when the
    # command runs, so a bad MX_JOBS is an error naming it there, and never
    # a traceback while the parser is built, --help included (MX-020).
    p.add_argument("--jobs", type=_jobs_arg, default=_env("MX_JOBS", "64"),
                   help="ssh fan-out concurrency (default: %(default)s)")
    p.add_argument("--remote-dir", default=_env("MX_REMOTE_DIR", DEFAULT_REMOTE_DIR),
                   help="working directory on each host: `mx clean` deletes "
                        "mx's files in it, then the directory if nothing else "
                        "is left (default: %(default)s)")
    p.add_argument("--allow-shared-remote-dir", action="store_true",
                   default=_env("MX_ALLOW_SHARED_REMOTE_DIR", "") == "1",
                   help="let --remote-dir be group-writable, for a directory "
                        "a group shares on purpose. Without it a --remote-dir "
                        "that is a symlink, is not the ssh user's, or that "
                        "group or others can write to is refused on that "
                        "host; this lifts the group-write check only")
    p.add_argument("--python", default=_env("MX_PYTHON", "python3"),
                   help="python on the hosts (default: %(default)s)")
    p.add_argument("--ssh", default=_env("MX_SSH", "ssh"), help=argparse.SUPPRESS)
    p.add_argument("--scp", default=_env("MX_SCP", "scp"), help=argparse.SUPPRESS)
    p.add_argument("--dry-run", action="store_true",
                   help="print the ssh/scp commands instead of running them")


def _add_run_flags(p):
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                   help="agent report interval, seconds (default: %(default)s)")
    p.add_argument("--duration", type=float, default=0.0,
                   help="agents exit after N seconds (default: run until stopped)")
    p.add_argument("--workers", default="auto", metavar="N",
                   help="worker processes per host, or 'auto' for one per "
                        "core capped at %d. Packet rate scales with these, "
                        "because one python process is one GIL "
                        "(default: %%(default)s)" % MAX_AUTO_WORKERS)
    p.add_argument("--streams", type=int, default=1, metavar="N",
                   help="sockets per peer (default: 1). Each is its own "
                        "4-tuple, so raising this is what lets workers, NIC "
                        "RSS queues and ECMP paths share a small mesh's "
                        "load; the pair's packet rate is split across them, "
                        "not multiplied")
    p.add_argument("--bind", default=_env("IPERF_BIND", ""), metavar="SPEC",
                   help="pin traffic to a NIC: substring matched against "
                        "`ip -o -4 addr show`, so 'eth1' or '10.0.' both work")
    p.add_argument("--sndbuf", type=int, default=0, metavar="BYTES",
                   help="SO_SNDBUF per flow (default: kernel default)")
    p.add_argument("--rcvbuf", type=int, default=0, metavar="BYTES",
                   help="SO_RCVBUF on the responder (default: 8 MB)")
    p.add_argument("--disk-size", default=DEFAULT_DISK_SIZE, metavar="SIZE",
                   help="with a --disk matrix: the data file each host "
                        "reads and writes, in --remote-dir. Written once and "
                        "reused by later runs; bigger spreads the random "
                        "I/O over more of the disk (default: %(default)s)")
    p.add_argument("--disk-depth", type=int, default=1, metavar="N",
                   help="with a --disk matrix: disk I/Os each worker keeps in "
                        "flight, so a host's queue depth is --workers x N. "
                        "1 does each I/O between packets; more runs N I/O "
                        "threads per worker, which is what a high-latency "
                        "disk (cloud volume, HDD, network storage) needs. On "
                        "a fast local disk 1 is the most efficient "
                        "(default: %(default)s)")
    p.add_argument("--no-deploy", action="store_true",
                   help="do not copy the agent/matrix, just start what is "
                        "there: an edit to the local matrix is not applied")


def _add_report_flags(p):
    p.add_argument("--reports", default=_env("MX_REPORTS", "reports"),
                   help="local directory for collected reports (default: %(default)s)")
    p.add_argument("--window", type=int, default=60,
                   help="seconds of history to average (default: %(default)s)")
    p.add_argument("--top", type=int, default=10,
                   help="worst flows to list (default: %(default)s)")
    p.add_argument("--top-hosts", type=int, default=15,
                   help="hosts to list (default: %(default)s)")
    p.add_argument("--grid", metavar="DIR",
                   help="also write per-pair pps/loss/rtt grid CSVs into DIR")
    p.add_argument("--no-collect", action="store_true",
                   help="summarize the reports already collected, no ssh")


def build_parser():
    ap = argparse.ArgumentParser(
        prog="mx", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    # Version line first (scripts parse it), then holder, license and the
    # two GPL notice lines — the same layout every provost-suite tool uses.
    ap.add_argument("--version", action="version",
                    version="mx %s\n"
                            "Copyright (C) 2026 Martin J. Gallagher\n"
                            "License: GPL-3.0-or-later "
                            "<https://www.gnu.org/licenses/gpl-3.0.html>\n"
                            "This is free software: you are free to change "
                            "and redistribute it.\n"
                            "There is no warranty, to the extent permitted "
                            "by law." % VERSION)
    sub = ap.add_subparsers(dest="cmd")

    g = sub.add_parser("gen", help="build matrix.csv from a server list")
    g.add_argument("--servers", default=_env("MX_SERVERS", DEFAULT_SERVERS),
                   help="one host per line: name[=addr[:port]] (default: %(default)s)")
    rate = g.add_mutually_exclusive_group()
    rate.add_argument("--pps", type=lambda v: parse_pps(v, "--pps"),
                      help="packets/sec per pair, or 'max' for unpaced "
                           "(default: 10000)")
    rate.add_argument("--gbps", type=float,
                      help="per-host request bandwidth on the wire, split "
                           "evenly across peers")
    g.add_argument("--peers", type=int, metavar="K",
                   help="flows per host: each host sends to and receives from "
                        "exactly K randomly-shuffled others instead of all "
                        "N-1. Same per-host load, exactly, with K sockets "
                        "instead of N-1 (default: full mesh)")
    g.add_argument("--seed", type=int, metavar="N",
                   help="replay a --peers shuffle (default: random, printed "
                        "and stored in the matrix header)")
    g.add_argument("--dwell", type=float, metavar="SECONDS",
                   help="rotate the --peers K matrix through "
                        "ceil((N-1)/K) disjoint layers, holding each for "
                        "SECONDS, so a full cycle measures every ordered "
                        "pair exactly once while only K flows per host are "
                        "ever live. Each agent switches on its own wall "
                        "clock; dwell must be a whole multiple of the "
                        "run's --interval, and 3x the interval is the "
                        "sensible floor")
    g.add_argument("--equal-layers", action="store_true",
                   help="pad the rotation's remainder layer with repeated "
                        "pairs so every layer carries exactly K flows per "
                        "host and the load never dips. The repeated pairs "
                        "are measured twice per cycle, so 'exactly once' "
                        "softens to 'at least once'; a no-op when K "
                        "divides N-1")
    g.add_argument("--tx-size", type=int, default=64, metavar="BYTES",
                   help="request size, %d-%d (default: %%(default)s)" % (HDR_SIZE, MAX_SIZE))
    g.add_argument("--rx-size", type=int, default=64, metavar="BYTES",
                   help="reply size sent back for each request (default: %(default)s)")
    g.add_argument("--port", type=_port_arg, default=DEFAULT_PORT,
                   help="UDP port the agents listen on (default: %(default)s)")
    g.add_argument("--disk", choices=DISK_MODES, default="off",
                   help="put a disk at each end of the round trip: "
                        "'replies' has the responder read every reply's "
                        "payload from disk and the requester write it to "
                        "its own (a storage read); 'requests' has the "
                        "requester read and the responder write before it "
                        "answers (a storage write); 'both' does both. Real "
                        "I/O at random offsets, O_DIRECT where the "
                        "filesystem allows (default: %(default)s)")
    g.add_argument("--output", "-o", default=DEFAULT_MATRIX,
                   help="output file, '-' for stdout (default: %(default)s)")

    c = sub.add_parser("check", help="will the fleet carry this matrix?")
    c.add_argument("--matrix", default=_env("MX_MATRIX", DEFAULT_MATRIX),
                   help="matrix CSV to check (default: %(default)s)")
    c.add_argument("--nic-gbps", type=float, help="per-host NIC bandwidth cap")
    c.add_argument("--nic-mpps", type=float, help="per-host NIC packet-rate cap, Mpps")
    c.add_argument("--top", type=int, default=15,
                   help="hosts to list (default: %(default)s)")

    h = sub.add_parser("hints", help="what you want -> the command for it")
    h.add_argument("--servers", default=_env("MX_SERVERS", DEFAULT_SERVERS),
                   help="server list the sizing math is for (default: %(default)s)")
    h.add_argument("--pps-per-host", type=float, help="size a run for this per-host rate")
    h.add_argument("--pps-per-pair", type=float, help="size a run for this per-pair rate")
    h.add_argument("--gbps-per-host", type=float, help="size a run for this per-host Gbps")
    h.add_argument("--tx-size", type=int, default=64,
                   help="request size the sizing assumes (default: %(default)s)")
    h.add_argument("--rx-size", type=int, default=64,
                   help="reply size the sizing assumes (default: %(default)s)")

    s = sub.add_parser("start", help="deploy the agent and start it everywhere",
                       description="Deploy the agent and the matrix, and "
                       "start an agent on every host. A host whose agent is "
                       "already running is refused and left as it is: to "
                       "apply an edited matrix there, `mx reload`, or `mx "
                       "stop` and then start. A host where another run or "
                       "program already uses the matrix's UDP port is "
                       "refused too.")
    _add_fleet_flags(s)
    _add_run_flags(s)

    rl = sub.add_parser("reload",
                        help="push an edited matrix, restart only the hosts "
                             "whose own configuration changed",
                        description="Apply an edited matrix to a running "
                        "fleet: push it to the hosts whose own configuration "
                        "changed and restart those, with the flags they were "
                        "started with. The other hosts are left running, and "
                        "a host whose agent has stopped is started again.")
    _add_fleet_flags(rl)
    rl.add_argument("--bind", default=_env("IPERF_BIND", ""), metavar="SPEC",
                    help="the --bind the run was started with (default: read "
                         "off the agents); any other is refused")

    st = sub.add_parser("status", help="one line per host: running? how fast?",
                        description="One line per host: the agent's last "
                        "ticker line, NOT-RUNNING, or NOT-DEPLOYED. Exits 1 "
                        "if any host could not be asked.")
    _add_fleet_flags(st)
    st.add_argument("--watch", type=float, default=0, metavar="SECONDS",
                    help="refresh every N seconds")

    sm = sub.add_parser("summarize", help="collect reports, print pps/Gbps/loss/rtt")
    _add_fleet_flags(sm)
    _add_report_flags(sm)

    ex = sub.add_parser("export",
                        help="the run as overlay samples for the datacenter "
                             "layout viewer")
    _add_fleet_flags(ex)
    ex.add_argument("--reports", default=_env("MX_REPORTS", "reports"),
                    help="local directory of collected reports "
                         "(default: %(default)s)")
    ex.add_argument("--window", type=int, default=60,
                    help="seconds of history to reduce, 0 for everything the "
                         "reports hold (default: %(default)s)")
    ex.add_argument("--no-collect", action="store_true",
                    help="export the reports already collected, no ssh. "
                         "Without it, nothing is exported, and the exit "
                         "status is 1, if any host's report cannot be "
                         "collected")
    ex.add_argument("--output", "-o", default="-",
                    help="results file to write ('-' for stdout, the default)")
    ex.add_argument("--append", action="store_true",
                    help="append to --output instead of replacing it: results "
                         "files are append-only, so a run per append is a "
                         "history the viewer can aggregate over")
    ex.add_argument("--json", action="store_true",
                    help="write NDJSON (one sample object per line) instead "
                         "of the tab-separated form")
    ex.add_argument("--raw", action="store_true",
                    help="one sample per host per report interval instead of "
                         "one per host: the viewer can then show min/max/p95 "
                         "over the run, not just the window's mean")
    ex.add_argument("--peers", action="store_true",
                    help="export one sample per flow, tagged peer=, so the "
                         "viewer draws the measured host-to-host pairs. On a "
                         "full mesh these fold into the headline overlays "
                         "(mx_pps sums to the host total, mx_loss, mx_rtt_p99) "
                         "so the flow rides the metric you already picked, "
                         "iperf-style; a layered run keeps them on their own "
                         "mx_peer_* overlays. Reduced over the window even "
                         "with --raw, which a full mesh's row count is the "
                         "reason for")
    ex.add_argument("--nic-gbps", type=float, metavar="GBPS",
                    help="per-host NIC line rate. Adds mx_line_util and pins "
                         "the throughput overlays to an absolute scale, which "
                         "is what catches a whole fabric running at half "
                         "speed -- every host reads a comfortable 100%% of a "
                         "median that is itself wrong")
    ex.add_argument("--names", metavar="FILE",
                    help="map mx host names to the names the layout uses: "
                         "one `mxname target` per line")
    ex.add_argument("--target-prefix", default="", metavar="STR",
                    help="string prepended to every target, e.g. 'DH1/A/' "
                         "when the layout addresses nodes by path")
    ex.add_argument("--test-prefix", default="mx_", metavar="STR",
                    help="string prepended to every test name, so mx overlays "
                         "cannot collide with another tool's in the same "
                         "results file (default: %(default)s)")
    ex.add_argument("--run", metavar="LABEL",
                    help="tag every sample with run=LABEL")
    ex.add_argument("--no-meta", action="store_true",
                    help="do not write the !test metadata lines")

    co = sub.add_parser("collect", help="pull report CSVs, no analysis")
    _add_fleet_flags(co)
    co.add_argument("--reports", default=_env("MX_REPORTS", "reports"),
                    help="local directory to pull into (default: %(default)s)")

    sp = sub.add_parser("stop", help="stop the agents (files stay)")
    _add_fleet_flags(sp)

    lg = sub.add_parser("logs", help="collect each agent's log")
    _add_fleet_flags(lg)
    lg.add_argument("--output", "-o", default="logs",
                    help="local directory (default: %(default)s)")

    cl = sub.add_parser(
        "clean", help="stop, then delete every trace from the hosts",
        description="Stop this --remote-dir's agent, then delete the files "
                    "mx wrote in --remote-dir on every host, and nothing "
                    "else: the agent (mx.py), matrix.csv, agent.log, "
                    "report.csv, agent.pid, agent.stamp, disk.dat and a "
                    "half-written disk.dat.<pid>.tmp. The directory goes too "
                    "(rmdir) once that leaves it empty. If it holds anything "
                    "else, or cannot be removed (a mount point), it is kept "
                    "with everything else in it, and clean fails with a "
                    "LEFTOVER line naming what is there. A --remote-dir that "
                    "is a symlink, with or without a trailing slash, or is "
                    "not a directory, is refused on that host, as every "
                    "command refuses it: nothing is stopped or deleted, and "
                    "the link and what it points to are left alone "
                    "(--allow-shared-remote-dir does not change that). clean "
                    "also fails, and says "
                    "what is left, when an mx file or an agent survives, and "
                    "on a host with no /proc whose agent.pid is lost while an "
                    "mx agent runs, where it deletes nothing because it "
                    "cannot tell whose agent that is. A --remote-dir that is "
                    "empty, starts with ~, or is / is refused before any host "
                    "is touched.")
    _add_fleet_flags(cl)
    cl.add_argument("--yes", "-y", action="store_true", help="do not ask")

    r = sub.add_parser("run", help="start, hold for --for seconds, summarize, stop")
    _add_fleet_flags(r)
    _add_run_flags(r)
    _add_report_flags(r)
    r.add_argument("--for", dest="for_seconds", type=float, default=60.0,
                   metavar="SECONDS", help="how long to hold the load (default: 60)")
    r.add_argument("--keep", action="store_true",
                   help="leave the agents running afterwards. If start "
                        "fails on any host, run stops the hosts it started "
                        "either way, and leaves an agent that was already "
                        "running alone")

    d = sub.add_parser("doctor", help="check ssh and python on every host")
    _add_fleet_flags(d)
    d.add_argument("--streams", type=int, default=1, metavar="N",
                   help="the --streams you will start with: each is a socket "
                        "to every peer, so it raises the open-file limit a "
                        "host needs (default: %(default)s)")
    d.add_argument("--disk-size", default=DEFAULT_DISK_SIZE, metavar="SIZE",
                   help="with a --disk matrix: the --disk-size you will start "
                        "with, the free space each host needs in --remote-dir "
                        "(default: %(default)s)")

    a = sub.add_parser("agent", help="the per-host worker (started by `mx start`)")
    a.add_argument("--matrix", default=DEFAULT_MATRIX,
                   help="matrix CSV (default: %(default)s)")
    a.add_argument("--host", help="this host's name in the matrix "
                                  "(default: gethostname, then address match)")
    a.add_argument("--report", default=REPORT_NAME,
                   help="report CSV path (default: %(default)s)")
    a.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                   help="report interval, seconds (default: %(default)s)")
    a.add_argument("--duration", type=float, default=0.0,
                   help="exit after N seconds (default: run until signalled)")
    a.add_argument("--workers", default="auto",
                   help="worker processes, or 'auto' (default: %(default)s)")
    a.add_argument("--streams", type=int, default=1,
                   help="sockets per peer (default: %(default)s)")
    a.add_argument("--bind", default="",
                   help="pin to a NIC; must match the matrix addresses")
    a.add_argument("--sndbuf", type=int, default=0,
                   help="SO_SNDBUF per flow (default: kernel default)")
    a.add_argument("--rcvbuf", type=int, default=0,
                   help="SO_RCVBUF per responder (default: 8 MB)")
    a.add_argument("--disk-file", default=DISK_NAME, metavar="PATH",
                   help="with a --disk matrix: the data file to read and "
                        "write (default: %(default)s)")
    a.add_argument("--disk-size", default=DEFAULT_DISK_SIZE, metavar="SIZE",
                   help="its size; an existing file of this size is reused "
                        "(default: %(default)s)")
    a.add_argument("--disk-depth", type=int, default=1, metavar="N",
                   help="disk I/Os each worker keeps in flight "
                        "(default: %(default)s)")
    a.add_argument("--prepare-disk", action="store_true",
                   help="write the data file (or find it already written) "
                        "and exit. `mx start` does this on every host before "
                        "any agent starts")
    a.add_argument("--check-port", action="store_true",
                   help="exit %d if this host's UDP port is already in use, "
                        "0 if it is free. `mx start` and `mx reload` ask "
                        "before they launch an agent" % PORT_HELD)

    sub.add_parser("help", help="every switch of every command, one page")
    return ap


def cmd_full_help(ap):
    """`mx help`: the complete flag reference, generated from the real
    parsers so it cannot drift from what the code accepts."""
    sub_action = next(a for a in ap._actions
                      if isinstance(a, argparse._SubParsersAction))
    log("mx %s -- every command, every switch. `mx CMD --help` shows one" % VERSION)
    log("command with its defaults; `mx hints` maps goals to commands.")
    for name, parser in sub_action.choices.items():
        if name == "help":
            continue
        log("")
        log("=" * 74)
        text = parser.format_help().rstrip()
        # The per-command usage line already says everything the header
        # would; strip the "options:" boilerplate line for density.
        for line in text.splitlines():
            if line.strip() == "options:":
                continue
            log(line)
    log("")
    log("=" * 74)
    # Every variable mx reads, the ones without a flag in this help too
    # (MX-019); tests/test_cli.sh checks this list against the source.
    log("environment variables (each is the default for the matching flag):")
    log("  MX_MATRIX MX_SERVERS MX_REPORTS MX_REMOTE_DIR MX_USER (or SSH_USER)")
    log("  MX_JOBS MX_PYTHON IPERF_BIND (same variable iperf-orchestrator uses)")
    log("  MX_ALLOW_SHARED_REMOTE_DIR=1 (--allow-shared-remote-dir)")
    log("and three with no flag in this help:")
    log("  MX_SSH, MX_SCP      the ssh and scp commands mx runs (default:")
    log("                      ssh, scp), for a wrapper around them")
    log("  MX_TEST_DISK_DELAY  seconds added to every disk I/O, for mx's own")
    log("                      test suite; leave it unset")
    return 0


COMMANDS = {
    "gen": cmd_gen, "check": cmd_check, "hints": cmd_hints, "start": cmd_start,
    "reload": cmd_reload,
    "status": cmd_status, "summarize": cmd_summarize, "collect": cmd_collect,
    "export": cmd_export, "stop": cmd_stop, "logs": cmd_logs,
    "clean": cmd_clean, "run": cmd_run, "doctor": cmd_doctor,
    "agent": cmd_agent,
}


def main(argv=None):
    try:
        return _main(argv)
    except BrokenPipeError:
        # Whatever reads mx's output went away (`mx summarize | head -1`):
        # nothing more can reach it, so stop as a tool killed by SIGPIPE
        # would, without a traceback. stdout goes to /dev/null first, or the
        # interpreter's own flush at exit raises the same error (MX-020).
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        return 128 + 13


def _main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        log("")
        log("start here:  mx gen --servers servers.txt --pps 20000 && mx run --for 60")
        log("stuck?       mx hints        every switch:  mx help")
        return 2
    if args.cmd == "help":
        return cmd_full_help(ap)
    try:
        return COMMANDS[args.cmd](args) or 0
    except KeyboardInterrupt:
        log("")
        log("[mx] interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
