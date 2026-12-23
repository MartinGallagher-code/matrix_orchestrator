<!--
SPDX-License-Identifier: GPL-3.0-or-later
SPDX-FileCopyrightText: 2026 Martin J. Gallagher
-->

# matrix_orchestrator (`mx`)

[![PyPI version](https://img.shields.io/pypi/v/matrix-orchestrator.svg)](https://pypi.org/project/matrix-orchestrator/)
[![Python versions](https://img.shields.io/pypi/pyversions/matrix-orchestrator.svg)](https://pypi.org/project/matrix-orchestrator/)
[![CI](https://github.com/MartinGallagher-code/matrix_orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/MartinGallagher-code/matrix_orchestrator/actions/workflows/ci.yml)
[![License: GPL-3.0-or-later](https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg)](https://www.gnu.org/licenses/gpl-3.0.html)
[![REUSE status](https://api.reuse.software/badge/github.com/MartinGallagher-code/matrix_orchestrator)](https://api.reuse.software/info/github.com/MartinGallagher-code/matrix_orchestrator)

Run a **request/response traffic matrix** across a fleet of servers, and
get **packets per second** back as the headline number.

Every host talks to every other host: it sends a request of *x* bytes,
and the host that receives it answers with a reply of *y* bytes. That is
the whole model. Six commands drive it, one file configures it, and
`mx clean` removes every trace when you are done.

```bash
printf '%s\n' 10.0.0.10 10.0.0.11 10.0.0.12 > servers.txt

mx gen --servers servers.txt --pps 20000   # 1. build matrix.csv
mx start                                   # 2. deploy + run everywhere
mx status                                  # 3. is it running, and how fast?
mx summarize                               # 4. pps / Gbps / loss / latency
mx stop                                    # 5. stop the agents
mx clean                                   # 6. leave no trace
```

Or all of it in one command:

```bash
mx run --for 60
```

If `start` fails on any host, `run` stops the hosts it did start and exits
1, so half a fleet is not left sending. A host that failed because an agent
was already running there keeps that agent, and the files it runs from:
`start` copies nothing to such a host, and prepares no data file there.

Not sure what to ask for? `mx hints` turns a goal into the command that
gets you there.

---

## Why this exists

[`iperf_orchestrator`](https://github.com/MartinGallagher-code/iperf_orchestrator)
sweeps a mesh pair by pair and tells you each pair's maximum bandwidth.
Its `matrix_agent` sustains a one-way traffic matrix and tells you
whether the fabric delivers it.

This tool answers a third question: **how many packets per second can the
whole fleet exchange, when every packet has to be answered?** That is the
shape of real request/response traffic (RPC, storage reads, control
planes), it is where fabrics and NICs actually fall over, and it makes
the round-trip time fall out for free.

---

## Install

```bash
pip install matrix-orchestrator
```

That puts `mx` on your `PATH` (and `matrix-orchestrator` as an alias).
No dependencies — the package is standard-library only.

Or skip installing entirely: `mx` is one self-contained file.

```bash
git clone https://github.com/MartinGallagher-code/matrix_orchestrator
cd matrix_orchestrator
./mx hints
```

**Requirements.** Python 3.6+ and `ssh`/`scp` on the machine you drive
from; Python 3.6+ on every server. Nothing else — no agents to install,
no packages, no root. Key-based SSH must already work
(`ssh-copy-id host`). Check the whole fleet at once with `mx doctor`: it
exits 1, and names the fix, when any host cannot be reached, has no
Python 3.6 or later, has too low a hard open-file limit for the run, or
(with a `--disk` matrix) too little free space for the data file. Give it
the `--streams` and `--disk-size` you will start with, since both raise
what a host needs.

---

## The six commands

| Command | What it does |
|---|---|
| `mx gen` | Build `matrix.csv` from your server list. |
| `mx start` | Copy the agent + matrix to every host and start them. |
| `mx status` | One line per host: the live ticker, or `NOT-RUNNING`. Exits 1 if a host cannot be reached. |
| `mx summarize` | Collect the reports and print pps, Gbps, loss, latency — and what to do next. |
| `mx stop` | Stop the agents. Reports and logs stay on the hosts. |
| `mx clean` | Stop, then delete everything mx put on the hosts. No trace left. |

And seven more when you want them: `mx run` (all of the above in one
shot), `mx reload` (an edited matrix onto a *running* fleet — see
[Editing the matrix mid-run](#editing-the-matrix-mid-run-mx-reload)),
`mx check` (will the NICs carry this?), `mx hints` (goal →
command), `mx logs` (collect agent logs), `mx doctor` (is the fleet
ready?), and `mx export` (the run as a floor-plan overlay — see
[Draw it on the floor plan](#draw-it-on-the-floor-plan-mx-export)).

---

## Request size in, reply size out

The point of the tool. `--tx-size` is what every request carries;
`--rx-size` is what the receiving host sends back for each one:

```bash
mx gen --servers servers.txt --pps 5000 --tx-size 128 --rx-size 8192
```

Every host now sends 5,000 128-byte requests per second to every peer,
and answers every request it receives with an 8 KB reply. The packet
rates in both directions are identical — one reply per request — while
the *bandwidth* is 64× heavier on the reply path. That asymmetry is
usually what breaks first, and `mx summarize` reports the two directions
separately so you can see it.

Sizes are the packet payload, 32–65507 bytes. `mx` also reports the
**wire** rate (payload + 66 bytes of Ethernet/IP/UDP framing per packet),
because that is the number a NIC actually has to carry.

---

## Disks in the loop (`--disk`)

A storage server is not a NIC that answers: every request costs it a disk
I/O before the reply can go. `--disk` puts that I/O into the test, at
both ends of the round trip:

```bash
mx gen --servers servers.txt --pps 2000 --tx-size 128 --rx-size 8192 \
    --disk replies
mx run --for 60
```

| `--disk` | The requester | The responder | Shaped like |
|---|---|---|---|
| `replies` | writes every reply it gets back to its disk | reads every reply's payload from its disk, then sends it | a storage **read** |
| `requests` | reads every request's payload from its disk, then sends it | writes every request to its disk, then answers | a storage **write** |
| `both` | both of the above | both of the above | a mixed workload |

The sizes decide how much each I/O moves: `--tx-size 128 --rx-size 8192
--disk replies` is a small ask that makes the target read 8 KB, and
`--tx-size 8192 --rx-size 64 --disk requests` is an 8 KB write
acknowledged with 64 bytes. The 32-byte header is never on disk, so a
header-only packet costs no I/O at all.

**The I/O is real, and it reaches the device.** Each host gets one data
file, `disk.dat` in `--remote-dir`, of real bytes: never a sparse file,
since a hole reads back without touching the disk. The bytes are
incompressible and every 4 KiB block is different, so a compressing or
deduplicating filesystem can't shrink the work either. Reads and writes
land at random 4 KiB-aligned offsets with `O_DIRECT`, so the page cache
cannot absorb them. A payload under 4 KiB still costs a whole block,
because `O_DIRECT` cannot move less. If a filesystem refuses `O_DIRECT`,
the agent falls back to buffered I/O and drops each block from the page
cache after use, and says so in its log. It also warns when the file is on
`tmpfs`, which accepts `O_DIRECT` on recent kernels and is still memory.
None of the data is checked; the point is that the disk did the work.

**The order is a storage server's.** A request is on disk before it is
acknowledged, and a reply is read before it is sent. So with `--disk`,
**RTT includes the responder's disk time**, which is the round trip a
storage client would see. The requester's own I/O stays out of it: a
request is timestamped after its payload is read, and a reply is written
to disk after its arrival is timed.

**The file is prepared before the run, once.** `mx start` writes every
host's file and waits for all of them before it starts any agent, so no
host is still writing a gigabyte while its peers are already sending to it.
Later runs find the file in place and reuse it. `--disk-size` sets the size
(default `1G`; bigger spreads the random I/O over more of the disk). To test
a particular disk, point `--remote-dir` at a directory of mx's own on it,
since the file lives there: `--remote-dir /mnt/nvme0/mx`. Not the mount
point `/mnt/nvme0` itself: `mx clean` deletes only mx's own files, so nothing
else on the disk is lost, but it cannot remove a mount point (or the
`lost+found` in it), and it would fail with a `LEFTOVER` line on every
clean. `mx stop` leaves the file for the next run, and `mx clean` removes it
with mx's other files.

**What gets reported.** The `mx status` line shows each host's disk read
and write rate, IOPS, and `busy`: the share of its time the busiest worker
spent blocked on the disk. `mx summarize` adds the fleet's figures and a
per-host `disk` column:

```
  DISK READ       31.0 MB/s       3.8k IOPS   avg 174us, worst host p99 1.2ms
  DISK WRITE      30.9 MB/s       3.8k IOPS   avg 178us, worst host p99 1.2ms
  DISK BUSY           63%   of the busiest worker's time, on beta
            RTT includes the responder's disk read: the round trip a storage client would see
```

`mx check` and `mx gen` print the IOPS and MB/s each host's disk will be
asked for. `mx export` adds `mx_disk_*` overlays, so a slow rack of disks
shows on the floor plan.

**Queue depth: `--disk-depth`.** By default each worker does its disk
I/O inline, between packets, one at a time, so a host's queue depth is
its `--workers`. A worker waiting on its disk is not reading its sockets,
so a slow disk slows the whole host down, the way it would slow a real
storage server.

`mx start --disk-depth N` lets each worker keep N I/Os in flight instead,
for a host queue depth of `--workers × N`:

```bash
mx start --disk-depth 8          # 8 I/Os in flight per worker
```

Each worker gets N I/O threads, each with its own file handle. Disk calls
release Python's GIL, so the threads' waits overlap on the device. The
worker's event loop still owns every socket and does what each I/O was
for, in the same order a round trip measures. The queue is bounded:
when it is full, requests wait in their socket buffers and paced flows
fall behind target, so a disk that cannot keep up still shows as one.

Depth is the lever for a disk whose *latency*, not the worker's CPU, is the
limit:

| Each I/O takes 2 ms more (simulated) | Depth 1 | Depth 4 | Depth 8 | Depth 32 |
|---|---|---|---|---|
| Reads per second, one worker | 400 | 1,643 | 3,173 | 8,882 |

On a fast local disk, where an I/O takes tens of microseconds, the
hand-off to a thread costs about as much as the I/O itself. There one
I/O at a time between packets is the most efficient, and if the worker's
CPU is the ceiling, more `--workers` is the lever, not more depth.

**What the advice says.** On a run held up by its disks, loss and RTT
include disk time. `mx summarize` watches for this, and when workers keep
most of their I/O capacity busy, its advice names the disk rather than
the fabric. It also names the lever to pull: a deeper `--disk-depth`, more
`--workers`, a faster disk, or a lower `--pps`. Running the same matrix
without `--disk` separates the two.

---

## The matrix file

`mx gen` writes a plain grid CSV, and everything about the traffic lives
in it — the hosts, the per-pair rates, the packet sizes, the port. No
other command needs those flags again:

```text
# mx matrix v1 -- rows send, columns receive, cells are packets/sec
# tx_size=64 rx_size=512 port=5300
src\dst,10.0.0.10,10.0.0.11,10.0.0.12
10.0.0.10,,20000,20000
10.0.0.11,20000,,20000
10.0.0.12,20000,20000,
```

Edit it by hand for anything non-uniform:

- **blank a cell** to remove that flow,
- **change a cell** to give one pair its own rate,
- write **`max`** in a cell to let that pair run unpaced,
- change the `tx_size`/`rx_size`/`port` line to reshape the packets,
- add or change **`disk=replies`** (or `requests`, `both`) on that same
  line to put the disks in the loop — see [Disks in the loop](#disks-in-the-loop---disk).

Then `mx start` — or `mx reload` if the fleet is already running, since
`start` refuses a running host (`mx stop` first also works). Host tokens are `name[=addr[:port]]`,
so a bare list of IPs works, and `hostA=10.0.0.10:5399` works when the
name, the address and the port all differ. A name is also the name of the
host's files (`logs/<name>.log`, `reports/<name>.csv`), so it cannot
contain `/`; and neither a name nor an address can start with `-`, which
ssh would read as an option. `mx gen`, and every command that reads the
matrix, refuses one.

---

## Editing the matrix mid-run (`mx reload`)

An agent reads its matrix **once**, at startup: it resolves its peers and
forks workers with their flows already sharded, and nothing re-reads the
file. So editing `matrix.csv` under a running fleet changes nothing by
itself — the edit has to be pushed, and the agents it affects restarted.

`mx reload` does exactly that, and only that:

```bash
vi matrix.csv     # change a cell, blank a flow, retune the header
mx reload         # push it, restart the hosts it changed, leave the rest
```

**It restarts as little as it can.** Each agent stamps what it loaded when
it started, so reload compares the edit host by host:

| What you edited | What restarts |
|---|---|
| one host's row — its rates, or a blanked flow | **that host only** |
| the `tx_size`/`rx_size`/`port`/`disk` header, or the rotation header | **every host** |
| a host's address or port, or adding/removing/reordering hosts | **every host** |
| nothing | **nothing** — reload says so and exits 0 |

The fleet-wide cases are not caution, they are the wire format: a request
carries its sender's *index* into the matrix host list, and the responder
decodes it against a table sized by that list. Change the roster or the
packet shape and every agent's view of it has to change together.

**What it preserves.** Unchanged hosts are never touched — not restarted,
not even re-copied, so what is on their disk stays what their agent holds
in memory. Restarted hosts keep their `report.csv` rather than having it
wiped the way `mx start` wipes it: a reload is one run continuing under an
edited matrix, so `mx summarize --window` can scope either side of the
edit. Each host comes back with the **flags it was originally started
with** — read off its own stamp — so `mx reload` takes no `--interval`,
`--workers` or `--streams` of its own. Changing those is a different kind
of change, and still a `mx stop && mx start`.

The `--bind` a run was started with is read off the stamps too: reload
retargets the matrix the same way without being told, and refuses, changing
nothing, a `--bind` (or `IPERF_BIND`) other than the one the agents were
started with, since an agent restarted with its own `--bind` and a matrix
retargeted another way cannot start. Pass `--dry-run` to see the ssh and
scp it would send a host it restarts; which hosts those are it learns only
by asking them, so a dry run says so and changes nothing. A host that is in the matrix but not running is started; one running
without a stamp (started by an older `mx`, or by hand) is reported and
left alone, since its flags cannot be known. **Removing** a host from the
matrix is the one edit reload cannot finish for you: it restarts everyone
who remains, but the retired host is no longer in the file, so stop it
with the old matrix (or `mx clean`) before you cut it out.

---

## Reading the summary

`mx summarize` first collects every host's report into `reports/`
(`--no-collect` skips that), then reads `reports/<host>.csv` for each host
in the matrix: any other report there, from a host no longer in the matrix
or another matrix's run, is named and left out of the totals. If collecting
fails on any host it summarises nothing and exits 1, since the files there
may be an earlier run's; `--no-collect` summarises them as they are.
`mx export` reads the same files. The first line says what the figures
cover: the last `--window` seconds (60 unless you say otherwise), all the
reports hold if that is less, or the whole history with `--window 0`.

```
mx summarize -- last 60s, 12 hosts, 132 flows, 64 bytes out -> 64 bytes back

  REQUESTS       2.640 Mpps       2.75 Gbps wire       1.35 Gbps payload
  DELIVERED      2.601 Mpps    98.52% of what was sent
  REPLIES        2.598 Mpps       2.71 Gbps wire       1.33 Gbps payload
  TARGET         2.640 Mpps   100.0% achieved
  TOTAL          5.238 Mpps       5.46 Gbps wire, both directions
  LOSS               1.59%   round trip (1.48% forward, 0.11% on the way back)
  RTT       avg 240us over all flows; worst flow p50 190us  p99 4.1ms  max 31ms
```

- **REQUESTS** is what the senders put on the wire; **DELIVERED** is what
  the receiving hosts actually counted. Senders cannot see their own
  drops, so DELIVERED is the honest number.
- **LOSS** is split into the forward leg and the return leg, because a
  fabric that drops your 64-byte requests and one that drops your 8 KB
  replies need different fixes.
- **RTT** comes free with request/response: the sender stamps each
  request and the reply carries the stamp back, so no clock sync is
  involved and the number is a true round trip.
- **SEND ERR**, shown only when there were any, counts the sends the
  kernel refused before they reached the wire: a full socket send buffer,
  or no route to the peer. A refused request leaves its flow short of
  TARGET; a refused reply counts in LOSS, though the fabric never saw it.
  A hint names the host with the most.

Each agent's log (`mx logs`) opens with the socket buffers the kernel
granted it, which can be less than was asked: Linux caps the receive buffer
at `net.core.rmem_max` (often 208 KiB) without saying so, and the agent
asks for 8 MiB (`mx start --rcvbuf`). When it gets less, the line starts
`WARNING:` and gives the `sysctl` that raises the cap, since a burst
bigger than the buffer is dropped before mx can count it. The first send
each worker has refused is logged too, with the kernel's reason.

Then a per-host table (worst delivery first), the worst flows, and a
**WHAT TO DO NEXT** section that reads the numbers and tells you which
knob they point at.

The per-host table carries three CPU numbers, and the third is the one
that matters most:

| Column | Meaning |
|---|---|
| `cpu` | the whole box, averaged over its cores |
| `1 core` | the busiest single core |
| `agent` | the **busiest agent worker**, as a share of *one* core |

Each worker is one Python process, so the GIL holds it near 100% of one
core. When `agent` approaches 100%, that worker is the ceiling and you
are measuring the tool rather than the network — add workers if the host
has spare cores, or add hosts. `mx summarize` says so in as many words.

The hints name the host they are about, with its own figures. A host that
loses at least 1% of its round trips, and three times what the median host
loses, is named, with its CPU and what its link carries. A round-trip loss
over 0.5% is never "nothing looks wrong". Lost requests are put down to a
receiver's CPU only when the receivers losing them are the hot ones, and
`--streams` is suggested only where one stream a pair is what holds a
host's workers down (exactly peers + 1 of them) and its box has cores to
spare.

`mx summarize --grid g` also writes `pps_grid.csv`, `delivered_grid.csv`,
`loss_grid.csv` and `rtt_p99_grid.csv` — N×N grids in the matrix's own
shape. A dark row is a sick sender, a dark column a sick receiver, a dark
block a congested pair of leaves. On a layered run the delivered and loss
grids compare totals, as WORST FLOWS does: replies that land after a layer
switch count for the pair that asked for them.

---

## Equal load without the full mesh (`--peers`)

"All-to-all" usually means two separable things: every host carries the
same sustained load, and every layer of the fabric is exercised. Neither
requires every host to talk to every other host.

`mx gen --peers K` builds a **k-regular shuffle**: each host sends to
and receives from exactly K randomly-chosen others. The balance is by
construction, not statistical — the graph is K superimposed
permutations, so every host has exactly K flows out and K in at the same
rate, all held continuously and simultaneously, just like the full mesh.
With equal-size racks a random shuffle sends the vast majority of flows
across spine and superspine, so the fabric aggregate is the same too.

What changes is the machinery: K sockets per host instead of N−1, per
flow rates fat enough to pace cleanly, reports K rows per interval
instead of a thousand. At high per-host packet rates on a big fleet,
sparse is not a compromise — it is the only shape that sustains cleanly.

The shuffle is seeded and replayable (`--seed`, also stored in the
matrix header). Path coverage through ECMP is the one statistical part:
raise `--streams` to multiply the 4-tuples per flow, and run successive
soaks with different seeds to re-roll every path.

```bash
mx gen --servers servers.txt --peers 8 --pps 250000 --seed 42
mx start --streams 4 --workers auto
```

### How `--peers` and `--streams` compose

The two flags answer different questions and multiply cleanly:

- **`--peers K`** picks *who* each host talks to — K peers instead of
  N−1. It shapes the graph and the per-flow rate (each pair's cell gets
  the whole per-pair rate).
- **`--streams S`** picks *how many sockets carry each pair* — the
  pair's rate is split across S sockets, not multiplied. More 4-tuples
  is what gives worker processes, NIC RSS queues and ECMP paths
  something to spread.

A host therefore holds **K × S client sockets**, and that product is
what everything scales by: the fd budget (the agent raises its own soft
limit to cover it), the worker ceiling (workers are capped at flows+1,
so on a sparse mesh `--streams` is the lever that lets more cores help),
and the number of distinct paths the fabric sees. `--peers` without
`--streams` concentrates each pair onto one path; `--peers 8
--streams 4` keeps 8 fat flows but hashes each across 4 paths — usually
the shape you want on an ECMP fabric.

## Every pair, K sockets: the layered rotation (`--peers K --dwell T`)

`--peers K` holds equal load with K flows per host, but it measures only
those K·N of the N·(N−1) ordered pairs. When the question is "show me
the sick *pair*", coverage has to be complete. The full mesh gets you
that at N−1 sockets per host; the layered rotation gets you the same
guarantee at K:

```bash
mx gen --servers servers.txt --peers 8 --pps 20000 --dwell 60
mx run --for 7500        # >= one full cycle
mx summarize --grid g    # COVERAGE section + g/coverage_grid.csv
```

The construction is why this is a guarantee and not a hope. The
`--peers` graph is K shifted permutations of one shuffle, and the
complete digraph is exactly the union of all N−1 possible shifts — so
`--dwell` deals those N−1 shifts out K at a time into **⌈(N−1)/K⌉
edge-disjoint layers**. Every agent holds one layer's flows for T
seconds, then switches; after one full cycle every ordered pair has been
measured **exactly once** — no pair repeated, none missed, and the layer
count is derived rather than chosen so the guarantee cannot be
configured away. (Independent random matrices per layer would instead
collide by birthday and leave a tail of pairs never measured.) If K does
not divide N−1 the last layer carries the remainder and is simply a
little lighter.

Per-pair pps is held constant across layers, so **per-host load never
changes** — the rotation only changes who carries it. `mx check` on a
layered matrix is therefore checking every layer at once.

One exception: when K does not divide N−1, the last layer carries only
the remainder, so per-host load dips to R·rate for one dwell per cycle.
If the point of your run is a soak whose offered load never dips, add
**`--equal-layers`**: the short layer is padded back up to K with pairs
repeated from the other layers, so every layer carries exactly K flows
per host and every host is equally busy all the time. The repeated
pairs are measured twice per cycle, so the guarantee softens from
"exactly once" to "at least once" — stated in the matrix header, the
gen output and the agent log. It is a no-op when K divides N−1 (pick
such a K and you need neither the flag nor the trade).

The file stays one ordinary matrix: the grid in it is layer 0, and the
other layers exist only as four header keys (`peers seed layers dwell`).
Each agent derives the whole schedule from the seed — every host already
has the identical host list — and switches on its own wall clock
(`layer = walltime // dwell mod layers`). No control channel, no
coordinated cutover: the responder answers whatever arrives, so a host
that switches a second late just reads as a mixed boundary interval.
At each switch the old layer's sockets stay open one report interval to
catch replies still in flight (peak fd cost 2·K·S, independent of layer
count), and those tails land in rows whose send-side cells are blank, so
no average downstream is poisoned by them.

**How short can the dwell be?** The mechanical floor is one report
interval — switches land on report ticks, and `mx start` refuses a dwell
that is not a whole multiple of `--interval`. The *useful* floor is
about **3× the interval**, so each layer gets a couple of clean interior
intervals; packet counts stop mattering long before that (at 10k pps
even a 1 s visit is 10 000 samples). At the default 5 s interval start
at `--dwell 15`; for the fastest full sweeps drop the interval too:

```bash
mx gen --servers servers.txt --peers 8 --pps 20000 --dwell 3
mx start --interval 1      # 1000 hosts: 125 layers x 3s = full
                           # every-pair-once coverage every ~6 min,
                           # 8 sockets per host at any moment
```

Below that, the boundary blur (one drain interval per switch, plus NTP
skew) starts to be a visible fraction of every layer, and you are
measuring the switching, not the fabric.

`mx summarize` on a layered run reports time-averaged rates, a
**COVERAGE** line (cumulative pairs measured across the whole run, with
the still-unmeasured ones named), a per-layer table for the window, and
with `--grid` a `coverage_grid.csv` — the N×N of how many intervals each
pair has been measured, where an empty cell means "never yet".

## Finding the limit

Raise the rate until delivery stops keeping up:

```bash
mx gen --servers servers.txt --pps 50000 && mx run --for 120
mx gen --servers servers.txt --pps 100000 && mx run --for 120
```

The last rate that delivers cleanly is the fleet's sustainable
all-to-all packet rate. Two things to watch, in this order:

1. **The p99 latency lifting off the p50** — queues are filling. This
   usually happens before loss does.
2. **DELIVERED falling behind REQUESTS** — something is dropping.

`mx gen --pps max` skips the ramp and sends unpaced, which finds the
ceiling fastest but tells you less about where it is.

Before you blame the network, check what you asked for was possible:

```bash
mx check --nic-gbps 25 --nic-mpps 15
```

It names each host over a cap and counts it once, however many caps it is
over. An all-`max` matrix has no load to check, and `mx check` says so;
one with some `max` cells checks the paced flows alone.

## How fast can it go

Packet rate is CPU work, and in Python one process is one GIL. So the
agent runs **P worker processes** per host — `--workers auto` (the
default) starts one per core, capped at 8. Each worker drives all of its
sockets from a single event loop, and workers share the listening port
through `SO_REUSEPORT`, so the kernel spreads inbound requests across
them too.

Measured on one ordinary core:

| | Rate |
|---|---|
| One worker, request + reply | **~200k pps** |
| Per host | ~200k × workers |
| Fleet | ~200k × workers × hosts |

So 9 Mpps across the fleet is 45 hosts at one worker each, or 12 hosts
with 4 workers apiece — `mx hints --pps-per-host N` does that arithmetic
and tells you how many workers to ask for.

Per *host*, expect 1–4 Mpps on a typical server. Beyond a few Mpps on a
single box the kernel's own UDP socket path becomes the limit as much as
Python does, and the answer is a wider fleet — or a different kind of
tool entirely (AF_XDP, DPDK).

Why processes and not threads: on a 4-core box, the same send loop runs
at 300k pps in one thread, 199k across two, and 57k across four — threads
convoy on the GIL and make it *worse*. The same work in four processes
runs at 1.09M pps. Watch the `agent` column in `mx summarize`; as it
approaches 100% that worker is saturated.

### One core pegged while the rest of the box idles

Workers can never outnumber flows, and by default a pair is **one socket,
one 4-tuple**. Everything that spreads load downstream — our workers, the
NIC's receive queues, the fabric's ECMP hash — does it by hashing that
tuple. So a mesh with 3 peers puts 3 cores to work no matter how many the
box has, and those cores sit at 100% while the rest idle.

`--streams N` gives each pair N sockets instead of one. The pair's packet
rate is **split** across them, so the offered load is identical; what
changes is that there are now N times as many tuples to spread. Measured
on 4 workers with one peer, unpaced:

| `--streams` | workers used | achieved | busiest worker |
|---|---|---|---|
| 1 | 2 | 203.8 kpps | **100% of a core** |
| 4 | 4 | 323.2 kpps | 51% |
| 8 | 4 | 359.5 kpps | 56% |

So the recipe for a big box against a small mesh is to raise both:

```bash
mx start --streams 8 --workers 32
```

`mx summarize` detects this case by itself — when a worker is pegged and
the worker count is already at the flow-count cap, it says so and names
the flag.

### File descriptors take care of themselves

Every flow is a socket, and the common soft `ulimit -n` default of 1024
is exactly where a big mesh or a high `--streams` count used to die on
startup. The agent now raises its own *soft* limit to what the run needs
— that requires no privilege, and the raise lives and dies with the
process, so nothing on the box changes. Only a too-low *hard* limit
still needs an administrator: the agent refuses to start with the fix
named (`limits.conf` / systemd `LimitNOFILE`), and `mx doctor` flags
such hosts (`FDS-TOO-LOW`, from `ulimit -Hn`, counting `--streams`) before
you deploy.

---

## Leaving no trace

Everything the tool touches on a server lives in one directory
(`/var/tmp/mx` by default, `--remote-dir` to change it): the agent file,
the matrix, the log, the report, and with `--disk` the data file. Nothing
is installed, no package is added, no sysctl or qdisc is changed, no unit
file is written.

```bash
mx logs         # take the logs first if you want them
mx summarize    # and the reports
mx clean        # stop everything, delete mx's files and the directory, verify
```

**What `mx clean` deletes: the files mx wrote, and nothing else.** Those
are the agent (`mx.py`), `matrix.csv`, `agent.log`, `report.csv`,
`agent.pid`, `agent.stamp`, `disk.dat`, and a half-written
`disk.dat.<pid>.tmp` if preparing the data file was cut short. Then the
directory goes too, with `rmdir`, which removes it only once it is empty.
Anything else in `--remote-dir` stays where it is.

- **The directory holds something else** (your files, a core dump, a disk's
  `lost+found`): clean keeps it, with everything mx did not write, and fails
  with a line that names what is there, such as `LEFTOVER: kept /var/tmp/mx:
  it holds 2 thing(s) mx did not write: notes.txt projects`. Move them, and
  the next `mx clean` removes the directory.
- **The directory cannot be removed** for another reason, such as being a
  mount point: clean keeps it and fails with `rmdir`'s reason.
- **`--remote-dir` is a symlink** (with or without a trailing slash), **or
  not a directory** (a file, a symlink to nothing): clean refuses it, as
  every other command does since 1.12.0 (next section), and leaves it and
  whatever it points to alone.

Give mx a directory of its own all the same: one it made is one clean can
remove. Clean also refuses to report success, and says what is left, when:

- one of mx's own files could not be deleted (a directory by that name, or
  one the ssh user has no right to remove), or an agent running out of the
  directory survives;
- a host has no `/proc` and the agent's `agent.pid` is lost while an mx
  agent is running there. It cannot tell whose agent that is, so it deletes
  nothing.

A `--remote-dir` that is empty, starts with `~` (it is never expanded on
the hosts; a relative path already means the login directory), starts with
`-` (write `./-x`), or is `/` is refused before any host is touched, and so
is a `--user` that starts with `-`.

**A `--remote-dir` that another user owns, or can write to, is refused.**
The default `/var/tmp/mx` sits in a world-writable directory, so any user
on a host can create it first. Whoever owns it, or can write to it, could
swap `mx.py` between the copy and the start (they are separate ssh round
trips), and so run their code as the ssh user, or plant an `agent.pid`.
Since 1.12.0, every host checks the directory before mx writes to it, runs
from it, signals what its pid file names, or deletes anything in it:
`start` (deploy, disk preparation and launch, each checked again),
`reload`, `stop`, `clean`, `status`, `doctor`, and `run`, which is `start`
and `stop`. It must be:

- a real directory: not a symlink (a trailing slash is dropped first, so
  `link/` is the link), not a file;
- owned by the ssh user (`id -u` on the host);
- not writable by its group or by others.

If it is not, that host fails with a line naming the directory, its
owner, its mode and the ssh user's uid, such as `REFUSED: --remote-dir
/var/tmp/mx is owned by nobody (uid 65534), mode drwxrwxrwx; the ssh user
is uid 1000: it is not owned by the ssh user; others can write to it; its
group can write to it`, and nothing is written there, run from there,
signalled or deleted. A missing directory is not refused: `start` makes
it with `mkdir -m 700`, so only the ssh user can use it (missing parents
get the login shell's umask, as before), and `stop`, `clean` and `status`
call it not deployed, as before.

mx copies the agent and the matrix into a private staging directory in
`--remote-dir` (`.mx-stage.<pid>.<random>`) and then renames them over
their real names, after removing whatever stood there, so a symlink at
`mx.py` is replaced, never written through. `clean` removes a staging
directory a cut-short copy left.

**This refuses directories that worked before.** If another user already
holds `/var/tmp/mx` on a host, pick a `--remote-dir` of your own (one in
the ssh user's home is safest) or have it removed. A directory made group-
or world-writable by hand needs `chmod go-w`. A symlinked `--remote-dir`
needs the real path it points to. **On a directory a group shares on
purpose** (an NFS directory a team uses), pass `--allow-shared-remote-dir`
(or set `MX_ALLOW_SHARED_REMOTE_DIR=1`): it lifts the group-write check
only. The directory must still be the ssh user's, not a symlink, and not
writable by others, and anyone in the group can still swap `mx.py`, so use
it only with a group you trust. iperf_orchestrator makes the same checks
on its `REMOTE_DIR` (2.7.0), with the same opt-out.

**A `--remote-dir` with spaces or shell characters** (`$`, quotes, `;`)
needs scp's SFTP mode, the default since OpenSSH 9.0. Older OpenSSH, and
`scp -O`, pass the remote path through the host's shell unquoted: a space
fails the copy with `ambiguous target`, and `$(...)` runs there. On such a
controller, keep `--remote-dir` to plain characters.

Two matrices can run on the same hosts at once from different
`--remote-dir`s, each on a port of its own (`mx gen --port`). `stop`, `clean` and `doctor` touch only the
agent of their own `--remote-dir`: by its `agent.pid`, or with that lost,
by the agent's working directory in `/proc`. On a host with no `/proc` a
lost pid file cannot be told apart from the other matrix's agent, so
`stop` and `clean` kill nothing and say to kill it by hand.

**One run per port.** An agent's workers share its UDP port, and the kernel
would share it as readily with a second run's, splitting the packets
between the two so that both report wrong figures. So `start` asks each
host whether the port is free, waits up to 3 seconds for a holder that is
on its way out, and otherwise refuses that host, leaving its last report
and log alone: `UDP port 5300 is already in use on this host`. It does not
matter whose the port is, another run's or another program's. Stop the
other one, or change the port: `mx gen --port N`, or `port=` in the
matrix's header. `reload` asks the same before it launches, and an agent
started by hand refuses too. Runs pinned with `--bind` to different
addresses of one host can use the same port.

**One agent per `--remote-dir`.** With its `agent.pid` lost, an agent still
running there is still seen: `start` refuses (`already running, though
agent.pid is lost`), `status` shows `RUNNING, but agent.pid is lost`,
`reload` counts it as running, and `stop` and `clean` stop it. `stop`,
`clean` and `reload` also stop any *other* agent running out of the
directory, one the pid file does not name. Two `start`s (or a `start` and
a `reload`) at once take turns: where the host has `flock` (util-linux,
busybox), the second is refused with `another mx start or reload is
running in this directory`. On a host with no `/proc`, the pid file is all
there is.

An `agent.pid` is believed only when its number is a plain pid and, where
there is a `/proc`, that process is an mx agent running out of this
`--remote-dir`. The file outlives a reboot (`/var/tmp` is kept across one),
and by then its number can belong to any process of the ssh user's. No
command signals that process, and `status`, `start`, `reload` and `doctor`
do not take it for the agent. On a host with no `/proc` a live pid in the
file is all there is to go on, and it is believed.

---

## Common runs

```bash
# Small-packet torture test, unpaced, one worker process per core
mx gen --servers servers.txt --pps max --tx-size 64 --rx-size 64
mx start --workers auto

# RPC-shaped: small ask, large answer
mx gen --servers servers.txt --pps 5000 --tx-size 128 --rx-size 8192

# Sustained equal load on every host without the full mesh: each host
# talks to exactly 8 shuffled peers -- identical per-host load, held
# continuously, with 8 sockets instead of N-1 (seed printed, replayable)
mx gen --servers servers.txt --peers 8 --pps 100000

# ...and rotated through disjoint layers so every ordered pair is
# measured exactly once per cycle, still with only 8 sockets per host
mx gen --servers servers.txt --peers 8 --pps 100000 --dwell 15
mx run --for 2000 && mx summarize --grid g   # coverage grid included

# Size the rate from a bandwidth budget instead of a packet rate
mx gen --servers servers.txt --gbps 10 --tx-size 1400

# Storage-shaped: every request makes its target read 8 KB off disk, and
# the requester writes what comes back to its own -- on a 4 GB file each
mx gen --servers servers.txt --pps 2000 --tx-size 128 --rx-size 8192 --disk replies
mx run --for 120 --disk-size 4G

# Pin everything to one NIC (interface name or address, both work)
mx start --bind eth1

# The complete flag reference, generated from the real parsers
mx help

# Watch it live
mx status --watch 5

# Work out the settings before committing to them
mx hints --servers servers.txt --pps-per-host 2000000 --tx-size 64
```

Every fleet command takes `--user`, `--jobs`, `--remote-dir`, `--python`
and `--dry-run`; each has an `MX_*` environment variable
(`MX_USER`, `MX_JOBS`, `MX_REMOTE_DIR`, `MX_PYTHON`, `MX_MATRIX`,
`MX_SERVERS`, `MX_REPORTS`). `--allow-shared-remote-dir`
(`MX_ALLOW_SHARED_REMOTE_DIR=1`) lets `--remote-dir` be group-writable;
see *Leaving no trace*. `MX_SSH` and `MX_SCP` name the ssh and scp
commands mx runs, for a wrapper around them; `mx help` lists every
variable. `--dry-run` prints the ssh and scp commands
instead of running them, host by host, and changes nothing: `mx start`,
`mx run`, `mx reload` and `mx clean` end by saying so, and `mx run` does not wait out
the run. `mx help` prints every switch of every command
on one page.

### How `--bind` really works (the two-NIC case)

Fleets usually have a management NIC (the addresses in `servers.txt`,
where ssh goes) and a data NIC (the one you want to load). Binding the
local sockets to the data NIC is only half the job: the *destinations*
have to be the peers' data-NIC addresses too, or every request goes to
an address nobody is listening on and the run reports 100% loss that has
nothing to do with the network.

So `mx start --bind eth1` does both halves, the same way
`iperf-orchestrator` does: it resolves the pattern **on every host over
ssh** (substring match against that host's `ip -o -4 addr show`), then
deploys a matrix retargeted at those data-plane addresses — ssh keeps
using the login addresses, the traffic rides the bound NIC end to end.
If any host has no matching interface, `start` aborts up front and names
the hosts, before launching a mesh that cannot work.

A hand-run `mx agent --bind ...` whose bound address does not match what
the matrix tells peers refuses to start, with the explanation, instead
of running a guaranteed-100%-loss test.

---

## Why UDP only

"Every request of *x* bytes is answered with a reply of *y* bytes" is a
statement about packets, and only a datagram protocol keeps that promise
on the wire. Over TCP the kernel would coalesce and re-segment your
requests, and the packets-per-second number — the whole point here —
would be fiction.

If you want TCP goodput, sweep it with
[`iperf_orchestrator`](https://github.com/MartinGallagher-code/iperf_orchestrator);
if you want a sustained one-way TCP matrix, use its `matrix_agent`. This
tool is the packet-rate and round-trip half of that family.

---

## The report CSV

Each agent appends one row per flow per interval to `report.csv`, which
`mx summarize` collects into `reports/<host>.csv`:

```
ts,host,dir,peer,size,rep_size,target_pps,pps,mbps,rep_pps,rep_mbps,
loss_pct,rtt_avg_us,rtt_p50_us,rtt_p99_us,rtt_max_us,cpu_pct,cpu_max_pct,
agent_cpu_pct,workers,layer,disk_rd_iops,disk_rd_mb_s,disk_rd_avg_us,
disk_rd_p99_us,disk_wr_iops,disk_wr_mb_s,disk_wr_avg_us,disk_wr_p99_us,
disk_busy_pct,disk_depth,send_errors
```

`dir=tx` rows are this host as a client (requests it sent, replies it got
back, and the latency between them). `dir=rx` rows are this host as a
server (requests that *arrived* from that peer, replies it sent). One
`dir=host` row per interval carries the CPU samples and the worker count.

One row per peer per interval, whatever the worker count — the parent
merges its workers' numbers before writing, so nothing downstream has to
know how the host was sharded. It is a plain CSV; take it to whatever you
normally plot with.

The `disk_*` columns are filled on `dir=host` rows of a `--disk` run and
blank everywhere else. Unlike the network columns' `mbps` (megabits),
`disk_*_mb_s` is megabytes per second — the unit disks are quoted in — and
counts what the device moved, in whole 4 KiB blocks under `O_DIRECT`.
`disk_busy_pct` is the busiest worker's share of its I/O capacity in use:
time spent in disk calls over the interval times its `disk_depth`. At depth
1 that is simply the share of the interval it spent blocked on the disk.

`send_errors`, on `dir=host` rows, is the number of sends the kernel
refused in the interval, requests and replies together. It is the last
column, so a report written before it was added reads the same.

On a layered run (`--dwell`) each `tx` row also carries its `layer`, and
a switch leaves one *drain* row per finished flow: the replies that were
still in flight when the layer ended, with the send-side cells left
blank. Blank, not zero — a zero rate there is an artifact of the switch,
and any tool averaging the column would be poisoned by it. Treat
`pps == ""` as "not sending this interval", not as zero.

With `--equal-layers` a boundary interval at the cycle wrap can hold
*two* rows for the same peer — the old layer's drain tail and the new
layer's live flow — told apart by the `layer` column. Group by
`(peer, layer)` rather than peer alone if you post-process layered
reports yourself.

---

## Draw it on the floor plan (`mx export`)

A packet rate is a number; *which rack* it fell over in is the question.
`mx export` turns a run into an overlay for the
[datacenter layout viewer](https://github.com/MartinGallagher-code/datacenter_visualization),
which draws your floor from a `.dc` file and colours every node by a
measured value:

```bash
mx run --for 120                       # measure
mx export --window 120 >> results.tsv  # colour the floor plan with it
```

That is the whole integration. The viewer's results format is one sample
per line — `test  target  value  [key=value ...]` — so the file is
append-only: export after every run and the viewer aggregates the history
however you ask it to (mean, p95, max, last).

```text
!test	mx_pps	unit=pps higher=good short=PPS label="Requests sent"
!test	mx_loss	unit=% higher=bad short=LOSS label="Round-trip loss"
mx_pps	wr12r06u15	1998400	run=nightly-7
mx_loss	wr12r06u15	0.36	run=nightly-7
```

One sample per host per overlay, reduced over `--window` seconds:

| Overlay | What it is |
|---|---|
| `mx_pps` `mx_rep_pps` | requests this host sent; replies it got back |
| `mx_served_pps` | requests that *arrived* here from its peers |
| `mx_request_gbps` | this host's own requests on the wire, framing included |
| `mx_egress_gbps` | everything it puts on the wire — those requests plus the replies it owes |
| `mx_rel_median` | its packet rate against the fleet's own median, % |
| `mx_line_util` | egress against the NIC's line rate, % (with `--nic-gbps`) |
| `mx_loss` | round-trip loss, % |
| `mx_forward_loss` `mx_return_loss` | the same loss split by leg: what never arrived, and what arrived but never came back |
| `mx_achieved` | the rate this host sent against the matrix's target, %: requests sent, not delivered |
| `mx_coverage` | layered runs: the share of its peers this host has measured so far |
| `mx_rtt_avg` | mean latency over this host's flows, µs |
| `mx_rtt_p50` `mx_rtt_p99` `mx_rtt_max` | latency, worst peer, µs |
| `mx_cpu` `mx_cpu_core` `mx_agent_cpu` | the box, its busiest core, and the busiest agent worker as a share of one core |
| `mx_disk_read_mbs` `mx_disk_write_mbs` `mx_disk_read_iops` `mx_disk_write_iops` | `--disk` runs: what this host's disk read and wrote |
| `mx_disk_read_p99` `mx_disk_write_p99` `mx_disk_busy` | `--disk` runs: its disk latency, µs, and the busiest worker's share of its disk I/O capacity in use |
| `mx_peers` `mx_workers` `mx_intervals` | flows this host sends; agent workers; intervals it reported in the window |
| `mx_state` | `REPORTING`; `SILENT` for a host that reported earlier but not inside the window; `NO-DATA` for one in the matrix that never reported at all |

**Reading a rate without knowing the hardware.** `mx_rel_median` puts every
host against the fleet's own median, on a diverging ramp where 100% is
"normal for this fabric" — so a slow rack stands out whatever the absolute
numbers are, and an *unpaced* run (`--pps max`, no target, so no
`mx_achieved`) still has a relative reading. It aggregates by **median**,
and the choice carries the meaning: every host in a mesh talks to the sick
host, so `min` would redden the whole floor and hide it, while a host that
is itself slow has all of its flows slow. That is "I am slow" against "I
have a slow peer".

What it cannot see is a fleet that is *uniformly* slow — every host then
reads 100% of a median that is itself wrong. `mx export --nic-gbps 25`
fixes the scale to the hardware instead: it adds `mx_line_util` and pins
the throughput overlays absolutely, so half speed looks like half speed.

**Which leg lost it.** `mx_loss` says a host is losing traffic;
`mx_forward_loss` and `mx_return_loss` say where. The forward number is
counted by the hosts that *received* the requests — the truth a sender
cannot see — so it appears only when every peer of that host reported an
`rx` row for it. A rack that is red on `mx_forward_loss` and clean on
`mx_return_loss` is a rack whose requests are being dropped on the way in;
the reverse is a rack whose replies cannot get out.

**Only while every agent was running.** `mx start` and `mx stop` reach the
hosts over ssh a batch at a time, so the first and last seconds of a run
are not a mesh: a peer not yet up, or already gone, answers nothing, and
writes no row to say the requests never arrived. Counted, those seconds
read as replies lost on the way back -- two intervals in seven, on a
minute that lost nothing. `mx summarize` and `mx export` measure from the
moment the last agent of the fleet's start was up to the moment the first
agent of its stop went down, `--window` back from there, and say what they
left out (`# measured while every agent was running: the 5s the agents
took to start and the 5s they took to stop left out`). A host that starts
or stops 15 s or more (three report intervals, if longer) apart from the
rest is not the fleet starting or stopping -- it came late, or died -- and
the loss to it stays in.

The numbers are the ones `mx summarize` prints, computed here by the
report's own rules: a blank cell is *not measured* and never zero, a
layered run's rates come from the host rows because most pairs are idle
for most of the window, and latency is the worst peer's rather than a
percentile of percentiles. That is why `mx` exports rather than the
viewer importing — none of those rules are visible from outside a
`reports/` directory, and every one of them is the difference between a
number and a flattering number.

**Making the names line up.** The target is the mx host name, and the
viewer resolves a bare name, a full path, or any unique tail of one — so
hosts named `wr12r06u15` in `servers.txt` already land on the right node.
When they are not, map them:

```bash
mx export --names hosts.map --target-prefix DH1/A/ -o results.tsv
```

`hosts.map` is one `mxname target` per line, and only has to carry the
exceptions.

**What is not exported, and why.** An overlay appears only when the number
behind it was measured. `mx_served_pps` and `mx_egress_gbps` need at least
one `rx` row, so a host whose receive side nobody reported gets neither —
rather than a zero that would be averaged into the rack above it — while
`mx_request_gbps` is known from the host's own rows and is always there.
The loss split needs every peer's `rx` row, `mx_achieved` needs a paced
matrix (an unpaced run has no target to achieve), and `mx_coverage` only
means anything on a layered one. Payload Mb/s has no overlay of its own:
`mx_request_gbps` and `mx_egress_gbps` carry the same shape as **wire**
rate, which is what a NIC and a floor plan actually care about.

**Every overlay arrives ready to read.** Each carries its units, palette
direction, decimal places, and — where the value really is a percentage of
something — a pinned 0-100 scale, because auto-fitting makes a 30% CPU peak
look alarming for no reason but being the highest. Each also presets the
aggregation that answers its own question when a rack or room is collapsed:
`max` for the worst peer's latency and the busiest agent worker (one pegged
worker is its rack's ceiling, and a mean buries it), `min` for coverage,
peers and intervals, `median` for the two overlays that diverge around
100%. All of it is overridable in the viewer.

**Two things to know about the numbers.** `mx`'s latency histogram holds
four buckets per octave and a percentile reports its bucket's upper edge,
so `mx_rtt_p99` rounds *up* — by up to ~25%, and it can read slightly
higher than `mx_rtt_max`, which is an exact figure. (`mx summarize` prints
the same pair; it is a property of the report, not of the export.) And the
forward/return split compares two different hosts' counters over the same
window, so at very small loss levels the two can disagree by a hundredth
of a percent in either direction.

**The other switches.**

| Switch | What it changes |
|---|---|
| `--peers` | exports one sample per flow, tagged `peer=`, so the viewer draws the measured host-to-host pairs and offers its **draw measured flows** checkbox. On a full mesh the flows **fold into the headline overlays** — `mx_pps` (now `agg=sum`, so it still reduces to the host total), `mx_loss`, `mx_rtt_p99` — so the flow rides the metric you already picked, the way an iperf export does. A **layered** run can't fold (per-pair window-means don't sum to a rotating offered rate), so there the flows keep their own `mx_peer_pps` / `mx_peer_loss` / `mx_peer_rtt_p99` overlays, each tagged with its `layer=` |
| `--raw` | adds one sample per host per report **interval** for the columns a host row carries, so the viewer can show min/max/p95 over the run; the overlays derived from more than one row (`mx_rtt_avg` and `mx_rtt_max` among them) are still written once per host |
| `--json` | the same samples as NDJSON, one object per line and nothing else, for a pipeline rather than a person; the `#` header lines go to stderr |
| `--window 0` | reduce the whole report history, not the last 60 s |
| `--run LABEL` | tag every sample `run=LABEL` |
| `--nic-gbps GBPS` | add `mx_line_util` and pin the throughput overlays to the NIC's rate rather than to whatever this run produced |
| `--test-prefix` | rename the overlays (default `mx_`), so mx's numbers cannot collide with another tool's in the same file |
| `--no-collect` | export what is already in `reports/`, without ssh'ing to the fleet |

`mx export` collects the reports first. As with `mx summarize`, if that
fails on any host it exports nothing and exits 1, since the files in
`reports/` may be an earlier run's; the results file is not touched. To
export without a host that is down, or to mark it `NO-DATA`, remove its old
`reports/<name>.csv`, `mx collect`, then `mx export --no-collect`.

---

## Testing

```bash
tests/run_tests.sh          # everything
tests/run_tests.sh -v       # with full output
```

The suite runs real agents exchanging real packets over loopback, and
drives the entire fleet lifecycle — deploy, start, status, summarize,
logs, stop, clean — through a fake `ssh`/`scp` that executes the remote
commands in a local sandbox. No second machine required.

Each test has a **60-second wall-clock limit** so a hung agent fails that
one test loudly instead of wedging the run. Override it with
`MX_TEST_TIMEOUT` (seconds); `MX_TEST_TIMEOUT=0` turns it off. After each
test, anything still running out of its temporary directory, such as the
agents of a test that crashed, is killed.

---

## Contributing

Contributions are welcome. So that they can be offered under both the
project's licence and commercial licences, each pull request needs its
author's agreement to the
[contributor licence agreement](https://github.com/MartinGallagher-code/matrix_orchestrator/blob/main/CLA.md);
you keep the copyright in your work.
[CONTRIBUTING.md](https://github.com/MartinGallagher-code/matrix_orchestrator/blob/main/CONTRIBUTING.md)
says how.

---

## License

Copyright (C) 2026 Martin J. Gallagher

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with
this program. If not, see <https://www.gnu.org/licenses/>.

Full text: the `LICENSE` file at the repository root, or
<https://www.gnu.org/licenses/gpl-3.0.html> — SPDX identifier
`GPL-3.0-or-later`. This repository follows the
[REUSE Specification](https://reuse.software/): source files carry SPDX
copyright and licence headers, and the licence text lives in `LICENSES/`.
