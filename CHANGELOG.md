<!--
SPDX-License-Identifier: GPL-3.0-or-later
SPDX-FileCopyrightText: 2026 Martin J. Gallagher
-->

# Changelog

All notable changes to this project are documented here. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
project uses [semantic versioning](https://semver.org/).

## [1.14.4] - 2026-12-23

Two runs can no longer share a UDP port unnoticed, a layered run's grids no
longer show loss that did not happen, and five things `mx` said or assumed
wrongly are corrected (shared_tools tickets MX-029, MX-030 and MX-031).

### Fixed

- **`loss_grid.csv` and `delivered_grid.csv` on a layered run** compare
  totals, as WORST FLOWS does. The replies and requests that land after a
  layer switch have a row of their own with nothing sent against them, and
  a mean over the rows counted that as loss: three full intervals and one
  such row, with every request answered, read as 25%. The grids of a run
  that is not layered are unchanged (MX-029).
- **A second run on a UDP port already in use is refused.** Every worker
  binds with `SO_REUSEPORT`, so a run in another directory bound the same
  port without a word, the kernel split the packets between the two, and
  both reported wrong figures. `mx start` now asks each host first, waits up
  to 3 seconds for a holder on its way out, and then refuses that host,
  naming the port and how to change it; its last report and log are kept.
  `mx reload` asks before it launches, and an agent started by hand refuses
  too. A port held by another program is refused as well: the agent used to
  start there without listening. The workers of one agent share the port
  as before (MX-030).
- **`mx export` stops when collecting fails**, as `mx summarize` does: it
  exports nothing and exits 1, where it exported whatever older report was
  in `reports/` and exited 0. `--no-collect` exports the files as they are
  (MX-031).
- **`mx start --no-deploy` stamps the matrix on the host**, which is the one
  its agent loads, not the local file. An edit that was never sent looked
  applied to the next `mx reload`, which left the agents on the old matrix
  (MX-031).
- **`mx clean --dry-run`** no longer ends with "nothing of mx remains on the
  fleet", nor `mx doctor --dry-run` with "fleet looks ready": each says that
  nothing was done (MX-031).
- **`mx --help` and `mx hints`** say to apply an edited matrix with
  `mx reload` on a running fleet and `mx start` on a stopped one. They said
  to re-run `mx start`, which a running host refuses (MX-031).
- **`mx_achieved` is described as what it is**, the rate sent against the
  target. The README called it the delivered rate; the number is unchanged
  (MX-031).

## [1.14.3] - 2026-12-17

`CLAUDE.md` no longer links the owner's private ticket board (shared_tools
ticket ST-049). Documentation only; `mx` is unchanged.

### Changed

- **The board's link is out of `CLAUDE.md`.** The board is private, and
  only public things are linked from this repository; the line that
  linked it now says so instead.

## [1.14.2] - 2026-12-16

Counts of one read in the singular, and no message says the host count
twice (shared_tools ticket MX-025, found while writing the mx book,
MX-009).

### Fixed

- **`mx gen --peers 1`** wrote "receives from exactly 1 others" into the
  matrix header and printed "1 peers per host"; layered matrices said "3
  layers of 1 peers" in `mx gen`, `mx check`, `mx start` and
  `mx summarize`.
- **A step on one host** said "on 1 hosts", and `FAILED on 1/1 hosts`.
- **`mx reload`** said "checking 16 host(s) on 16 hosts" and "restarting
  1 host(s) on 1 host": its steps are now "checking the agents" and
  "restarting the agents", and the count is said once.
- The host and flow counts in the headers of `mx check`, `mx start`,
  `mx summarize` and `mx doctor`, and the open-file limit's error, agree
  with their nouns too.

## [1.14.1] - 2026-12-16

No stray "No such file or directory" from `mx stop`, `mx status` and the
rest when an agent process exits as they look for it (shared_tools ticket
MX-024, found while writing the mx book, MX-009).

### Fixed

- **A process that exits during the scan leaves nothing on stderr.**
  Finding a directory's agents reads each process's working directory,
  then its command line. One that exited between the two has no command
  line left, and the shell reported the failed read itself, ahead of the
  `2>/dev/null` written after it, so a stray "cannot open .../cmdline: No
  such file" line could turn up in any command that looks for agents. The
  read is now silenced as a whole.

## [1.14.0] - 2026-12-16

The agent says what socket buffers the kernel granted it, and counts the
sends the kernel refused (shared_tools ticket MX-023, found while writing
the mx book, MX-009).

### Added

- **The socket buffers the kernel granted** open each agent's log: the
  agent asked for an 8 MiB receive buffer (or `--rcvbuf`, and `--sndbuf`
  if given) and never read back what it got. Linux caps the ask at
  `net.core.rmem_max`, often 208 KiB, without a word, and a burst bigger
  than the buffer is dropped before mx sees it. When the kernel grants
  less than was asked the line starts `WARNING:` and gives the `sysctl`
  that raises the cap.
- **Refused sends are counted.** A send the kernel refused (a full send
  buffer, no route) was dropped without a trace, so it showed only as a
  flow short of its target or as loss. Each worker now logs the first one
  with the kernel's reason, the report has a `send_errors` column on its
  `dir=host` rows (the last column, so older reports read the same), the
  agent's status line adds `send_errors=N` when there were any, and
  `mx summarize` adds a `SEND ERR` line and a hint naming the host with
  the most.

## [1.13.9] - 2026-12-16

`mx clean --help` says what clean does with a symlinked `--remote-dir`
(shared_tools ticket MX-022, found while writing the mx book, MX-009).

### Fixed

- **`mx clean --help` says a symlinked `--remote-dir` is refused**, as it
  is. The help said such a directory "is followed to delete mx's files,
  then kept with the directory it points to", which clean stopped doing in
  1.12.0: the directory guard every command runs first refuses a symlink,
  or anything that is not a directory, and `--allow-shared-remote-dir`
  does not change that. The comment above the clean script says the same.

## [1.13.8] - 2026-12-16

`--port` and `--streams` are checked where they are given, and a rate
below 1 pps prints as a rate (shared_tools ticket MX-021, found while
writing the mx book, MX-009).

### Fixed

- **A port outside 1 to 65535 is refused** by `mx gen --port`, in a host's
  own `name=addr:port`, and in a matrix's `port=` header, with a message
  saying so. Any integer was taken, 0 and 70000 included, and every agent
  failed later.
- **`mx start --streams 0` is refused**, before anything is copied, as the
  agent would refuse it. 0 is falsy, so it never reached the agents, and
  the run went ahead with one stream a pair. `mx doctor --streams 0` is
  refused the same way.
- **A rate below 1 pps prints as a rate**: `--pps 0.5`, a slow flow, was
  shown as `0 pps` everywhere, and so was a `--nic-mpps` cap below 1 pps
  in `mx check`. It now prints as `0.5 pps`.

## [1.13.7] - 2026-12-16

A bad `MX_JOBS` and a reader that goes away get mx's own handling, not a
Python traceback (shared_tools ticket MX-020, found while writing the mx
book, MX-009).

### Fixed

- **A bad `MX_JOBS` no longer breaks every command.** It was turned into a
  number while the parser was built, so `MX_JOBS=x` ended every command,
  `mx --help` included, in a traceback. The help now prints, and a command
  that runs stops with status 2 and "argument --jobs: wants a whole number
  of hosts at a time, from --jobs or the MX_JOBS variable (got 'x')".
- **`mx summarize | head -1` ends quietly.** A reader that closes the pipe
  early ended mx in `BrokenPipeError`. mx now stops at once, without a
  traceback, with status 141, as a tool killed by SIGPIPE does.

## [1.13.6] - 2026-12-16

`mx help` lists every environment variable mx reads, and `--top` and
`--top-hosts` give their defaults (shared_tools ticket MX-019, found while
writing the mx book, MX-009).

### Fixed

- **Every environment variable is in `mx help`.** It left out
  `MX_ALLOW_SHARED_REMOTE_DIR`, and `MX_SSH` and `MX_SCP`, whose flags are
  hidden; it now lists them, and `MX_TEST_DISK_DELAY`, the test suite's
  hook, marked as such. The CLI reference in the docs says the same, and a
  test checks the list against the variables the source reads.
- **`--top` and `--top-hosts` show their defaults** in `mx summarize
  --help`, `mx run --help` and `mx check --help`, as every other flag with
  one does.

## [1.13.5] - 2026-12-16

`mx check` counts hosts, not caps, and says what an unpaced matrix and
`--workers auto` really are (shared_tools ticket MX-018, found while
writing the mx book, MX-009).

### Fixed

- **A host over both caps is one host.** On four hosts over both
  `--nic-gbps` and `--nic-mpps`, `mx check` said "NOT admissible: 8
  host(s)"; it now says 4.
- **The workers note matches what the agents run.** It said `--workers
  auto` runs one per core; it now says one per core, up to 8, and no more
  than a host's flows + 1, as the agent chooses them.
- **An unpaced matrix gets one account.** For an all-`max` matrix the check
  said the caps "cannot be checked", tabulated every host at 0 pps, then
  said "admissible against the caps you gave" (or asked for caps). It now
  says there is no load to tabulate or check, and stops there. A matrix
  with some unpaced flows says the loads are the paced flows' alone, and is
  admissible "for the paced flows".
- **No double blank line** before the fleet total when caps are given and
  none is exceeded.

## [1.13.4] - 2026-12-16

`mx export --json` writes nothing but JSON, and `--raw` keeps the mean and
max RTT (shared_tools ticket MX-017, found while writing the mx book,
MX-009).

### Fixed

- **`mx export --json` is NDJSON on every line.** It wrote the
  tab-separated form's `#` header lines too, so a JSON reader failed on the
  first line. With `--json` the header now goes to stderr, and the output
  is one object per line and nothing else.
- **`mx export --raw` carries `mx_rtt_avg` and `mx_rtt_max`.** A host row
  has no mean or max RTT, so the raw export left both out, 19 overlays to
  the windowed export's 21. They are worked out from the host's flows and
  now written once per host, as the README says of every overlay derived
  from more than one row.

## [1.13.3] - 2026-12-16

The first line of `mx summarize`, and `mx export`'s header, say what span
of reports they cover (shared_tools ticket MX-016, found while writing the
mx book, MX-009).

### Fixed

- **The summary's first line gives the span it summarised.** It always
  said `last 60s`, the `--window`, even of reports holding 30 seconds, and
  `last 0s` of the whole history. It now says `last 60s` when the window
  cut the reports, `last 30s, all the reports hold` when they hold less,
  and `whole history, 30s` for `--window 0`. `mx export`'s header says the
  same, and a summary that finds no client rows with `--window 0` no
  longer says "in the last 0s".

## [1.13.2] - 2026-12-16

The hints at the foot of `mx summarize` name the host they are about, with
that host's own figures (shared_tools ticket MX-015, found while writing the
mx book, MX-009).

### Fixed

- **A host that loses far more than the rest is named.** One host losing
  11.8% of its round trips, beside hosts that lose only their flows to it,
  got no hint. A host losing at least 1%, and three times what the median
  host loses, now gets one: its loss, the median's, its CPU, and what its
  link carries each way.
- **A small loss everywhere is not "nothing looks wrong".** 0.91% of round
  trips lost, under the 1% each loss hint looked for on its own leg, got
  "nothing looks wrong". Above 0.5% it is now said, with where to look.
- **Lost requests are blamed on a receiver's CPU only when that receiver
  is hot.** The hint blamed "CPU" when any host was hot, even when the
  requests were lost on their way to an idle host. It now names the host
  most of them were going to, and says whether its own CPU is the cause.
- **The streams hint is given only where streams help**: where one stream
  a pair is what holds the host's workers down (exactly peers + 1 of
  them). It fired for every host, including one with `--streams 8`
  already, one held at eight workers by `--workers auto`'s cap (that host
  is now told to raise `--workers`), and one whose cores were all busy
  (now told that more workers or streams cannot help it).
- **The reply-path hint gives one host's figure**: the replies of the host
  that loses most of them, or of the busiest replier, rather than the
  fleet's total, which no link carries.

## [1.13.1] - 2026-12-16

`--dry-run` shows what `mx start`, `mx run` and `mx reload` would do, and
says that it did nothing (shared_tools ticket MX-014, found while writing
the mx book, MX-009).

### Fixed

- **`mx start --dry-run` prints the commands it would send**, host by
  host: the copy of the agent and matrix, the data-file step with `--disk`,
  and the launch. It used to print none of them and then report the fleet
  running; it now ends "dry run: ... nothing was copied or started".
- **`mx run --dry-run` does not wait out the run.** It slept for the whole
  `--for` or `--duration`, then tried to summarise reports a dry run never
  made, and exited 2. It now shows the start's commands, says how long the
  run would last, and exits 0.
- **`mx reload --dry-run` no longer reads as though it restarted the
  fleet.** Which hosts a reload restarts is in their stamps, and a dry run
  asks the hosts nothing, so it now says so, shows what a restart sends to
  each host, and ends "dry run: nothing was changed".

## [1.13.0] - 2026-12-16

`mx doctor` fails on the problems it finds, and checks what the run will
need (shared_tools ticket MX-013, found while writing the mx book,
MX-009); and a worker whose agent died before it had started stops
(MX-026).

### Added

- **`mx doctor --streams N` and `--disk-size SIZE`**: the values you will
  start with. Each `--streams` is a socket to every peer, so it raises the
  open-file limit a host needs (peers x streams + 64); `--disk-size` is the
  free space a `--disk` matrix needs in `--remote-dir`.

### Fixed

- **`mx doctor` exits 1 for a host it marks.** It printed `MISSING
  python`, `FDS-TOO-LOW` or `DISK-SPACE-LOW` for a host, then said "fleet
  looks ready" with status 0, so `mx doctor && mx start` started anyway.
  Now any marked host fails it, and its closing line says what each mark
  needs.
- **It checks for Python 3.6 or later**, which mx needs on every host, and
  marks an older one `PYTHON-TOO-OLD(need>=3.6)`; it used to print the
  version and pass it.
- **The disk check uses `--disk-size`**, where it always assumed 1 GB, and
  **the open-file check counts `--streams`**, which it ignored.
- **A worker whose agent died before it had started stops.** A worker
  stops when its agent goes, by watching for its parent to change; but it
  learnt who its parent was only once its setup was done. An agent killed
  before then (a busy host, a `kill` straight after `mx start`) had already
  left it to be adopted, so it took the adopter for its parent and sent
  until `--duration`, which `mx run` does not give. The agent now tells
  each worker its pid before it forks them.

## [1.12.4] - 2026-12-16

`mx summarize` totals only this matrix's reports, and summarises nothing
when collecting them fails (shared_tools ticket MX-012, found while
writing the mx book, MX-009).

### Fixed

- **Only the matrix's hosts' reports are read.** `mx summarize` and
  `mx export` read every `.csv` in the reports folder, so a report left
  there from a host no longer in the matrix, or from another matrix's run,
  was added into the totals, and TARGET could read above 100%. They now
  read `<host>.csv` for each host in the matrix, and name any other report
  on stderr ("left out 1 report(s) in reports/ for hosts not in the
  matrix: delta.csv"). `mx export --no-collect` with no matrix still reads
  every report, as it must.
- **A failed collect fails the summary.** `mx summarize` collected first
  but ignored whether that worked, so a host whose collect failed was
  summarised from whatever its file held before, and the summary exited 0.
  Now it summarises nothing and exits 1, saying so; `--no-collect`
  summarises the files as they are. `mx run`, which summarises at its end,
  exits 1 the same way.

## [1.12.3] - 2026-12-16

`mx reload` without `--bind` no longer stops a run that was started with
it (shared_tools ticket MX-011, found while writing the mx book, MX-009).

### Fixed

- **A reload that leaves out `--bind` keeps a run started with
  `--bind`.** Reload compared each host's stamp with the matrix of login
  addresses, found every host changed, and restarted every agent with the
  flags from its stamp, `--bind` among them, but with that matrix: each
  agent bound to its data address, found its peers told to reach it at its
  login address, and refused to start, so the whole run stopped. Now reload
  asks the hosts first, as before, and takes the `--bind` the agents were
  started with from their stamps ("--bind 'eth1', as the agents were
  started"), so the matrix is retargeted as it was deployed.
- **A reload whose `--bind` differs from the agents' is refused before
  anything is changed**, saying which `--bind` they were started with; so
  is a fleet whose agents were started with different ones. Reload asks
  the hosts before it retargets the matrix now, so its "checking" line
  comes before the "retargeted" one.

## [1.12.2] - 2026-12-16

A second `mx start` on a running fleet changes nothing there (shared_tools
ticket MX-010, found while writing the mx book, MX-009).

### Fixed

- **`mx start` on a fleet that is already running copies nothing over it.**
  It used to copy its agent and matrix to every host, and with `--disk`
  prepare their data files, and only then find the agents running and
  refuse: the running fleet's `mx.py`, `matrix.csv` and `disk.dat` were
  replaced with the second start's, so the files on the hosts no longer
  described the run. Now the copy is moved into place, and the data file
  prepared, only after the same check the launch makes, under the
  directory's lock: a host whose agent is running keeps its files, the
  staging copy is removed, and the host is refused as before ("already
  running -- mx stop first"). A host whose lock another start or reload
  holds at that moment is refused the same way, with that message, so two
  starts at once still leave one agent on every host. A host that is not
  running is copied to and started as it was. `mx reload`, which copies to the hosts it is about to
  restart, is unchanged.

## [1.12.1] - 2026-12-15

A contributor licence agreement (shared_tools ticket MX-008). Docs only;
nothing `mx` does changed.

### Added

- **`CLA.md`, the contributor licence agreement.** matrix-orchestrator is
  GPL-3.0-or-later and may also be offered under commercial licences, so
  every pull request now needs its author's agreement to it, which lets a
  contribution be offered both ways; contributors keep their copyright. It
  is shared_tools' `templates/CLA.md`, unchanged.
- **`CONTRIBUTING.md`**, which says how to agree and how a change is made
  here, and a pull request template that carries the line that agrees.
  README has a *Contributing* section, and the sdist ships `CLA.md` and
  `CONTRIBUTING.md` beside `LICENSE` and the README.

## [1.12.0] - 2026-11-16

The `--remote-dir` is checked on every host before mx writes to it, runs
from it, or deletes in it (shared_tools ticket MX-006, found by MX-004's
adversarial pass). The same checks iperf_orchestrator 2.7.0 makes
(IO-003).

### Changed

- **A `--remote-dir` that another user owns, or can write to, is
  refused.** The default `/var/tmp/mx` is a name any user on a host can
  create first, and nothing checked who owned it: MX-004 showed `mx
  start` exiting 0 and deploying into a `nobody:nogroup 0777` directory.
  Whoever owns or can write to it could swap `mx.py` between the copy and
  the start, and so run their code as the ssh user, or plant an
  `agent.pid`. Now `start` (its copy, its disk preparation and its
  launch, each checked again), `reload`, `stop`, `clean`, `status`,
  `doctor` and `run` first check, on each host, that the directory is a
  real directory (not a symlink, not a file), owned by the ssh user (`id
  -u`) and not writable by group or others. If it is not, that host fails
  with a `REFUSED:` line naming the directory, its owner, its mode and the
  ssh user's uid, and nothing is written, run, signalled or deleted there.
  **This refuses directories that worked before**: one another user owns,
  one made group- or world-writable by hand (`chmod go-w` it), and a
  symlinked `--remote-dir`, which `start` used to deploy through and
  `clean` (1.11.6) to clean through; give the real path instead.
  `clean` of a file or a dangling symlink at `--remote-dir` now fails
  (it left it alone and exited 0); it still leaves it alone.
- **A new `--remote-dir` is created private**, `mkdir -p -m 700`.
- **The agent and the matrix are copied into a private staging directory
  and renamed into place**, after whatever stood at their names is
  removed, so a symlink planted at `mx.py` is replaced, never written
  through. `clean` removes a staging directory a cut-short copy left.

### Added

- **`--allow-shared-remote-dir`** (or `MX_ALLOW_SHARED_REMOTE_DIR=1`) on
  every fleet command lets `--remote-dir` be group-writable, for a
  directory a group shares on purpose. It lifts that one check: the
  directory must still be the ssh user's, not a symlink, and not writable
  by others.
- Six tests in `tests/test_fleet.sh`, each failing on 1.11.7: a host
  directory another user owns, mode 0777 (chowned to `nobody` where the
  run can, as root or with password-less sudo; otherwise another uid
  stood in by an `id` shim), refused by start, stop, clean, status,
  reload, `start --no-deploy` and doctor with nothing touched; a group-
  or world-writable one; a new one made 0700 under umask 000; an `mx.py`
  swapped after the copy and before the launch, not run; the opt-out; and
  a staging directory cleaned up. The MX-005 symlink and not-a-directory
  tests now expect the refusal.

## [1.11.7] - 2026-11-13

The fleet-control defects MX-004's adversarial pass found and left for
their own change (MX-007). Nothing `mx` measures changed.

### Fixed

- **One agent per `--remote-dir`.** With `agent.pid` lost, `start` read
  the pid file alone, found nothing running, and launched a second agent
  beside the first. Both bind the port (SO_REUSEPORT), so each took a share
  of the traffic. `stop` then stopped only the one the new pid file named,
  and left the other and its workers running, while `status` said
  `NOT-RUNNING`. Now:
  - `start` also asks which agents run out of the directory (by working
    directory and command line, as `stop` already did with the pid file
    lost), and refuses with `already running, though agent.pid is lost`.
  - `start` and `reload` hold a lock on the directory (`flock`) from their
    check to their launch, so two at once cannot both find nothing running:
    the second is refused with `another mx start or reload is running in
    this directory`. A host without `flock` goes on without it.
  - `stop`, `clean` and `reload` stop every other agent running out of the
    directory after the one the pid file names.
  - `status` shows an agent whose pid file is lost as `RUNNING, but
    agent.pid is lost -- mx stop still stops it`, and `reload` counts it as
    running instead of starting a second one.

  None of the snippets holds an agent's command line as text any more
  (the launch passes the matrix's name through a variable), so the check
  cannot mistake the snippet running it, or one of its subshells, for an
  agent.
- **`mx run` stops what it started when `start` fails on another host.** It
  returned 1 and left the hosts that had started sending, with no
  `--duration` to end them. It now stops those hosts, and only those: a host
  that failed because an agent was already running there keeps that agent.
  `--keep` does not change this.
- **`mx status` exits 1 when a host cannot be reached.** It printed `FAILED
  on 1/2 hosts` and exited 0. With `--watch`, the last round counts.
- **A host name cannot contain `/`.** A name is the name of the host's log
  and report files, and `../../escaped` had `mx logs` write outside
  `--output`. `mx gen` and every command that reads the matrix refuse one.
- **A killed agent's workers stop on Python 3.14 too.** 3.14 made
  forkserver multiprocessing's default start method on Linux. A worker's
  parent was then the forkserver, which every one of its children keeps
  alive (each holds a copy of the pipe whose closing tells it to exit), so
  with the agent SIGKILLed the forkserver lived on, the workers' parent
  never changed, their `getppid()` check never fired, and they kept sending
  until `--duration`, or for good under `mx run`. The agent now forks its
  workers wherever the default would be a forkserver, as every Python
  before 3.14 did.
- **Nothing reaches ssh or scp as an option.** A server-list address, or
  `--user`, that starts with `-` was read by ssh as an option: with OpenSSH
  9.6, `-V` made `status` print ssh's version and call that host fine. ssh
  9.6 refuses the snippet as a host name before a `-oProxyCommand=` runs;
  older ssh was not tried. Such an address, host name or user is now refused
  before any host is touched, and every ssh and scp command ends its options
  with `--`. A `--remote-dir` that starts with `-` reached mkdir, cd and rm as
  an option, and is refused too (write `./-x`).

### Changed

- **The test harness.** Its watchdog's `sleep` outlived the watchdog and
  held each test file's output open, so `tests/run_tests.sh` waited the
  60 s limit after every file's last test. Its teardown sweep never matched
  an agent (they run with `--matrix matrix.csv`, not a path under the test's
  directory), so a crashed test's agents were left running. The sleep now
  goes with its watchdog, and teardown kills whatever still runs out of the
  test's directory, read from `/proc`.
- **CI runs the suite on Python 3.14 too.** Its first run is what found
  the forkserver defect above: the existing
  `test_reload_does_not_kill_a_reused_pid` kills the agents and found their
  workers still running.
- **README:** host-name rules, one agent per `--remote-dir`, what `run` does
  when start fails, `status`'s exit status, and that a `--remote-dir` with
  spaces or shell characters needs scp's SFTP mode (OpenSSH 9.0+): with
  `scp -O` a space fails the copy and `$(...)` runs on the host. That last
  one is documented, not changed.
- **Eleven new tests**, each failing on 1.11.6: nine in `tests/test_fleet.sh`
  (a second start with the pid file lost, status without it, stop with a
  stray agent, two starts at once, reload without the pid file, run after a
  partial start, status with a host unreachable, names, addresses and users
  ssh would read as options, and a killed agent's workers, which fails on
  Python 3.14 only) and two in `tests/test_harness.sh`.

## [1.11.6] - 2026-11-13

`mx clean` deletes what mx wrote, and nothing else (MX-005). Nothing `mx`
measures changed.

### Fixed

- **`mx clean` no longer deletes files mx did not write.** It ran `rm -rf`
  on the whole `--remote-dir`, so a directory that also held someone's
  data lost it, and clean still said "nothing of mx remains" (MX-004's
  suspect 1). It now deletes mx's own files by name: the agent (`mx.py`, or
  the name of the copy that deployed it), `matrix.csv`, `agent.log`,
  `report.csv`, `agent.pid`, `agent.stamp`, `disk.dat` and a half-written
  `disk.dat.<pid>.tmp`. Then it removes the directory with `rmdir`, which
  succeeds only once the directory is empty. A directory still holding
  anything else is kept, with everything in it, and clean fails with
  `LEFTOVER: kept DIR: it holds N thing(s) mx did not write: ...`. A
  directory rmdir cannot remove, such as a mount point, is kept too, and
  clean fails with rmdir's reason. It used to empty a mount point first.
- **A symlinked `--remote-dir` no longer loses what it points to.** With a
  trailing slash (`link/`), GNU `rm -rf` emptied the directory the link
  points to, files mx did not write included, and every later clean
  reported `LEFTOVER`. Without one, only the link went and mx's files
  stayed. Either way, clean now follows the link to delete mx's files, then
  keeps the link and its directory, since mx made neither, says so, and
  succeeds.
- **A `--remote-dir` that is not a directory is left alone.** `rm -rf`
  deleted a file, or a dangling symlink, that start could never have used.
- **An mx file clean cannot delete fails the clean.** A directory by one of
  mx's names, or a file the ssh user may not remove, is reported as
  `LEFTOVER: could not delete NAME in DIR`.

### Changed

- **The README ("Leaving no trace", `--disk`, the command table), `mx clean
  --help`, its prompt, and `--remote-dir`'s help** say what clean now
  deletes, and what it keeps.
- **Six new fleet tests** (`tests/test_fleet.sh`) replace MX-004's symlink
  test, whose expected behaviour this changes. Five fail on 1.11.5: foreign
  data in the directory, both symlink forms, a mount point (an `rmdir`
  stand-in that fails with EBUSY), a `--remote-dir` that is a file or a
  dangling link, and an mx name clean cannot delete. The sixth plants every
  file a run can leave and checks the directory goes, so a name missing
  from clean's list fails it.

## [1.11.5] - 2026-11-13

An adversarial pass over the commands that kill and delete on the fleet's
hosts (MX-004). Nothing `mx` measures changed.

### Fixed

- **A stale `agent.pid` no longer gets an unrelated process killed.** The
  file is kept across a reboot in the default `/var/tmp/mx`, and by then its
  number can belong to any process of the ssh user's (any process at all,
  for root). `kill -0` was the only test, so `stop`, `clean` and `reload`
  sent TERM, then KILL to it and its children, while `status` showed it as
  running, `doctor` said `agent_running=yes` and `start` refused with
  "already running". `reload` also left a host whose agent was dead
  "unchanged, left running". A pid is now believed only when it is a plain
  positive pid and, where there is a `/proc`, an mx agent running out of
  this `--remote-dir` (`_mx_is_ours`, used by every snippet that reads the
  file). A file holding `-1`, `0` or `-PGID` could have signalled every
  process the user can reach, or a whole process group; now it signals
  nothing.
- **A lost `agent.pid` finds the agent by its command line, not its file
  name.** An agent deployed from a copy of `mx` not named `mx.py` was
  invisible to the search, so `stop` and `clean` left it running and called
  that a success. A command that merely named it, such as `less mx.py
  agent.log` run from inside `--remote-dir`, was taken for an agent and
  stopped.
- **`mx run` fails when its closing `mx stop` does.** It exited 0 while a
  host it could not reach was still sending.
- **`mx clean` on a symlinked `--remote-dir` says what is left.** `rm -rf`
  removes the link, not what it points to, so every file mx wrote stayed
  there while clean reported "nothing of mx remains". What clean deletes is
  unchanged; it now fails with a `LEFTOVER` line naming the directory.
- **A `--remote-dir` no host can use is refused before any host is
  touched:** an empty one, `/`, and any starting with `~`. A quoted `~` is
  never expanded on the hosts, so `mkdir` made a directory named `~` in the
  login directory while scp wrote to the real `~/mx`. The message suggests
  the relative form, which ssh and scp both read from the login directory.

### Changed

- **The README, `mx clean --help` and `--remote-dir`'s help say what
  `clean` deletes:** the whole `--remote-dir`, with everything in it, not
  only mx's own files. The `--disk` section no longer says to "point
  `--remote-dir` at" a disk; it says to give mx a directory of its own on
  it, never the mount point.
- **Eight new fleet tests** (`tests/test_fleet.sh`), each shown failing on
  1.11.4 first and caught by a mutation of its fix. Where a regression
  could send a real signal, the test stands `kill` in with an echo.

## [1.11.4] - 2026-11-10

Every change moves the version; and a release can be traced to its commit.
Nothing about `mx` itself changed.

### Changed

- **Every pull request moves the version now, however small** (the
  owner's rule, shared_tools BN-002): code, tests, docs or CI, never only
  "release-worthy" changes. `tests/check_version.sh` checks that `mx.py`'s
  `VERSION` and `pyproject.toml` agree and that this file opens with that
  version, numbered and dated; CI's new **version** job also fails a pull
  request whose version is not greater than `main`'s, and a push to
  `main` whose version is not greater than what `main` had before it.
  `CLAUDE.md` and `PUBLISHING.md` say so, and the ticket snippet in
  `CLAUDE.md` is the current one.
- **A release can be traced to its commit** (MX-002, merged after 1.11.3
  without a number of its own). `publish.yml` refuses a Release whose tag
  is not `v` plus `mx.py`'s version, before building anything; CI's wheel
  job warns on every push to `main` when the version has no `v<version>`
  tag on origin; and `PUBLISHING.md` tags `main`'s merged commit, pushes
  that one tag, tags hand uploads too, and records what has been
  published so far.
- **CI's test job runs on `ubuntu-24.04`**: `ubuntu-latest` became 26.04
  in November 2026, where setup-python has no Python 3.9, so the 3.9 leg
  failed before a test ran.

## [1.11.3] - 2026-11-04

This run's agents only, everywhere -- the rest of what 1.11.2 started.

### Fixed

- **`mx clean` failed on one matrix while another ran on the same host.**
  It stopped its own agent and removed its directory, then checked for
  any `mx.py agent` on the box, found the other matrix's -- running, as
  it should be -- and reported `LEFTOVER: an agent is still running`,
  exit 1. It now checks only for an agent still running out of its own
  `--remote-dir`.
- **A lost pid file still killed every matrix on the host.** With
  `agent.pid` gone, `mx stop` and `mx clean` fell back to a
  `pkill -f 'mx.py agent'`: the 1.11.2 bug again, by another path. The
  agent is started with `cd` into `--remote-dir`, so its working
  directory says whose it is; the fallback now TERMs, waits on and, if it
  must, KILLs only the agents whose `/proc/PID/cwd` is this run's
  directory. It reads `/proc` itself, so it works on a host with no
  procps, where the old `pkill` fallback silently matched nothing. On a
  host with no `/proc` that cannot be told, and nothing is killed: `stop`
  and `clean` fail with `kill it by hand`, and `clean` leaves the
  directory in place.
- **`mx doctor` said `agent_running=yes` for another matrix's agent.** It
  now goes by this `--remote-dir`'s pid file, and with that lost by
  working directory; `agent_running=unknown(no-/proc)` on a host that
  cannot tell.

`tests/test_fleet.sh` runs two matrices on the same hosts for each:
`clean` of one, `stop` and `clean` with the pid file deleted, the same
with no `/proc`, and `doctor` with only the other matrix running. CI's
Python 3.6 job runs them in `python:3.6-slim`, which has no procps.

## [1.11.2] - 2026-10-29

Stop only this run's agents.

### Fixed

- **`mx stop` on one matrix killed another matrix's agents on the same
  host.** Two matrices can run on one host at once out of different
  `--remote-dir`s and ports -- two loads at the same time -- and the
  docstring said the pid file kept them apart. It sent the TERM by pid,
  but then waited on any `mx.py agent` on the box and, if one was still
  there after ten seconds, `pkill -KILL`ed every one of them: the other
  run's included, its agents dead mid-measurement. It now waits on its
  own agent's pid and, if that will not go, kills only it and the workers
  it forked (`pkill -KILL -P`). The match on the name is left for a lost
  pid file, as before. `stop`, `clean` and `run` all go through it.
  `tests/test_fleet.sh` runs two matrices on the same hosts, stops one,
  and checks the other's agents are still running.

## [1.11.1] - 2026-10-27

Measure a run only while every agent was running.

### Fixed

- **Replies lost on the way back, on cables nowhere near full.** `mx
  start` and `mx stop` reach the hosts over ssh a batch at a time, so the
  agents start and stop seconds apart. A request to a peer not yet up,
  or already gone, counted as sent by its sender but never as arrived --
  the peer wrote no row -- and with no reply either, the gap read as
  return loss: two intervals in seven, 28.6%, on a test minute that lost
  nothing. `mx summarize` and `mx export` now measure from the moment the
  last agent of the fleet's start was up to the moment the first agent
  of its stop went down, read off the reports, and `--window` counts back
  from there. Both say what they left out. A host that starts or stops 15 s
  (three report intervals, if longer) or more apart from the rest -- one
  that came late, or died mid-run -- is not part of the fleet's start or
  stop, and the loss to it stays in.

## [1.11.0] - 2026-10-02

Let a worker keep more than one disk I/O in flight.

### Added

- **`mx start --disk-depth N`: each worker keeps N disk I/Os in flight,**
  for a host queue depth of `--workers x N`. Until now each worker did its
  `--disk` I/O inline, between packets, one at a time, so on a
  high-latency disk -- a cloud volume, an HDD, network storage -- the only
  way to more I/O was more workers, and workers are capped by the number
  of flows. Simulated at 2 ms per I/O, one worker moves 400 reads a second
  at depth 1 and 3,173 at depth 8.

  Each worker gets N I/O threads, each with its own file handle and
  buffers; disk calls release the GIL, so their waits overlap on the
  device. Only the disk work leaves the event loop: it still owns every
  socket and network counter, and does what each I/O was for when it
  completes -- sends the request whose payload is now read, answers the
  request now on disk -- so a round trip measures the same sequence as
  before. The queue is bounded at twice the depth; when it is full,
  requests wait in their socket buffers and paced flows fall behind
  target, so a disk that cannot keep up still reads as one.

  Depth 1 stays the default and is unchanged: on a fast local disk the
  hand-off to a thread costs about as much as the I/O, so one at a time
  between packets is the most efficient there.

- The report's host rows gain `disk_depth`, and `disk_busy_pct` becomes
  the busiest worker's share of its I/O capacity in use (time in disk
  calls over the interval times the depth) -- at depth 1, the same number
  as before. `mx summarize`'s advice on a disk-bound run names
  `--disk-depth` as the first lever, and `mx check` gives a host's queue
  depth as `--workers x --disk-depth`.

### Changed

- Direct reads use one `preadv` call instead of a seek and a read where
  Python has it (3.7+), and the I/O threads use the C `SimpleQueue` where
  it exists; both fall back cleanly on 3.6.

## [1.10.0] - 2026-10-02

Put a disk at each end of the round trip.

### Added

- **`mx gen --disk replies|requests|both`: real disk reads and writes inside
  the request/response test.** With `replies`, every request makes the host
  that receives it read the reply's payload from a file on its disk before
  answering, and the requester writes the reply it gets back to its own
  disk -- a storage read. `requests` is the write-shaped opposite: the
  requester reads each request's payload from disk and the responder writes
  it before it acknowledges. `both` does both. The setting is one more key
  on the matrix's `tx_size`/`rx_size` line (`disk=replies`), because it is
  the same kind of fact: what every request and reply *is*.

  The I/O is real and goes to the device. Each host's data file is real,
  incompressible data (never a sparse file, which reads back free), every
  4 KiB block different, written once and reused by later runs. Reads and
  writes land at random block-aligned offsets with `O_DIRECT`, so the page
  cache cannot absorb them; where a filesystem refuses `O_DIRECT` the agent
  falls back to buffered I/O that drops each block from the cache after
  use, and says so in its log -- as it does when the file is on `tmpfs`,
  which takes `O_DIRECT` on recent kernels and is still memory.

  The order is a storage server's: a request is on disk before it is
  acknowledged, and a reply is read before it is sent, so the RTT `mx`
  measures now includes the responder's disk time -- the round trip a
  storage client would see. The requester stamps a request after reading
  its payload and stores a reply after timing it, so its own disk work is
  never counted as the network's.

- **`mx start` prepares every host's data file before it starts any
  agent**, and waits for it, so no host is still writing a gigabyte while
  its peers are already sending to it. `--disk-size` (default `1G`) sets
  the file's size; it lives in `--remote-dir` with everything else, `mx
  stop` leaves it for the next run, and `mx clean` removes it. `mx reload`
  prepares the file on each host it restarts, so an edit that turns
  `--disk` on brings the fleet over cleanly.

- **The disks are reported beside the network.** The report's host rows
  carry read and write IOPS, MB/s, average and p99 latency, and the share
  of its time the busiest worker spent blocked on the disk
  (`disk_busy_pct`); the `mx status` line shows them live. `mx summarize`
  adds `DISK READ`, `DISK WRITE` and `DISK BUSY` lines and a per-host
  `disk` column, and its advice names the disk -- not the fabric -- when a
  run that is waiting on its disks falls short of target, loses packets or
  grows a long RTT tail. `mx check` and `mx gen` print the IOPS and MB/s
  each host's disk will be asked for; `mx export` adds `mx_disk_*` overlays
  for the floor plan; `mx doctor` reports the free space where the file
  will go.

### Changed

- **Licensing and attribution are now identical across every repository in
  the suite.** The notice said the same thing eleven slightly different ways —
  different badge text, different `--version` wording, five styles of file
  header, and in places a different holder or even a different licence. All of
  it is now one form:
  - **Holder:** `Martin J. Gallagher` everywhere (several places said
    "Martin Gallagher", dropping the middle initial).
  - **Licence:** `GPL-3.0-or-later` everywhere, with `LICENSE` and
    `LICENSES/GPL-3.0-or-later.txt` the same verbatim FSF text in every repo.
  - **File headers:** the two-line SPDX pair
    (`SPDX-License-Identifier` then `SPDX-FileCopyrightText`), replacing the
    `Copyright (C) …` variants and the long inline GPL notices.
  - **`--version`:** the same five-line GNU-style block under every tool's own
    name and version.
  - **README:** the same licence badge and the same `## License` section.
  - **REUSE:** a `REUSE.toml` of the same shape in every repo; `reuse lint`
    passes in all of them.

## [1.9.0] - 2026-09-11

Added a way to change the traffic without throwing the run away.

### Added

- **`mx reload`: push an edited matrix onto a running fleet and restart
  only the hosts it changed.** An agent reads its matrix once, at startup
  -- it resolves its peers and forks workers with their flows already
  sharded, and nothing re-reads the file -- so a hand edit used to mean
  `mx stop && mx start`, which throws away the run on every host,
  including the ones the edit never touched. Each agent now stamps what
  it loaded when it started, and `mx reload` compares the edit host by
  host: one host's row restarts that host, the `tx_size`/`rx_size`/`port`
  or rotation header restarts every host, and an unchanged matrix
  restarts nothing and says so.

  The fleet-wide cases are the wire format rather than caution: a request
  carries its sender's *index* into the matrix host list, and the
  responder decodes it against a table sized by that list, so changing the
  roster, an address or the packet shape invalidates every agent at once.

  Unchanged hosts are never touched -- not restarted, not re-copied, so
  what is on their disk stays what their agent holds in memory. A
  restarted host keeps its `report.csv` instead of having it wiped the way
  `mx start` wipes it, because a reload is one run continuing under an
  edited matrix; `mx summarize --window` scopes either side of it. And it
  comes back with the flags it was originally started with, read off its
  own stamp, so `reload` takes no `--interval`/`--workers`/`--streams` of
  its own -- changing those is still a stop and start.

  Removing a host from the matrix is the one edit it cannot finish: it
  restarts everyone who remains, but the retired host is no longer in the
  file, so stop it against the old matrix before cutting it out.

## [1.8.0] - 2026-09-03

Made `mx export --peers` draw its flows from the metric you already reach
for, the way an `iperf_orchestrator` export does.

### Changed

- **`mx export --peers` folds the per-flow rows into the headline overlays
  on a full mesh.** The `peer=` samples now ride `mx_pps`, `mx_loss` and
  `mx_rtt_p99` instead of separate `mx_peer_*` overlays, so the datacenter
  viewer's **draw measured flows** checkbox appears on the metric you were
  already looking at — the same place iperf's export puts it — rather than
  only on a parallel per-peer overlay a reader had to know to select.
  `mx_pps` now declares `agg=sum`, so folding does not change its host
  figure: the per-flow samples reduce back to the host total, and a
  collapsed rack reads as total throughput. `mx_rtt_p99` stays worst-peer
  (`max`) and `mx_loss` is the per-peer mean, which equals the weighted
  host ratio on the uniform mesh a `--peers` run builds.
- **A layered run (`--dwell`) is unchanged**: per-pair window-means do not
  sum to a rotating offered rate, so its host figures stay per-host and its
  flows keep their own `mx_peer_pps` / `mx_peer_loss` / `mx_peer_rtt_p99`
  overlays, each tagged with the `layer=` it was measured in.

## [1.7.0] - 2026-08-30

Brought `mx export` in line with `iperf_orchestrator`'s `export-overlay`,
which paints the same floor plan from the other kind of test. The two now
agree on how an overlay presents itself, and mx picks up the two readings
that tool had and this one did not.

### Added

- **`mx_rel_median`: every host against the fleet's own median rate**, on
  a diverging ramp pinned at 0-200%. 100% is "normal for this fabric", so
  nobody has to know what the hardware is capable of to see which rack is
  behind. It is the only relative reading an *unpaced* run has, since
  `--pps max` leaves no target for `mx_achieved` to measure against.
  Aggregates by median on purpose: every host in a mesh talks to the sick
  host, so `min` would redden the whole floor and hide it, while a host
  that is itself slow has all of its flows slow and its median drops.
  That is "I am slow" against "I have a slow peer".
- **`mx export --nic-gbps GBPS`** adds **`mx_line_util`** and pins the
  throughput overlays to an absolute scale. This is the reading a
  relative overlay cannot give: when the whole fleet runs at half its
  NICs' rate, every host sits at 100% of a median that is itself wrong,
  and only an absolute reference shows it.
- **`mx_state SILENT`** for a host that reported earlier in the run but
  nothing inside the window, told apart from `NO-DATA` for one that never
  reported at all. Going quiet mid-run and never starting are different
  failures and need different people.

### Changed

- **Every overlay now carries its display metadata**: `decimals=` so a
  value prints at its real precision, `min`/`max` pinned to 0-100 on the
  percentages that really are percentages (auto-fitting makes a 30% CPU
  peak look alarming for no reason but being the highest), and `agg=`
  presets that answer each overlay's own question when a rack or room is
  collapsed — `max` for the worst peer's latency and the busiest agent
  worker (one pegged worker is its rack's ceiling, and a mean buries it),
  `min` for coverage, peers, workers and intervals, `median` for the two
  overlays that diverge around 100%.
- **The header says what the numbers are of**: packet sizes, the layered
  rotation's shape, the wall-clock window the samples cover, and which
  hosts went quiet or never reported.
- **The summary explains every absent overlay.** Since an overlay appears
  only when its number was measured, the run now names the hosts that
  have no `rx` rows (so no `mx_served_pps` or `mx_egress_gbps`) and those
  with a peer that never reported (so no loss split) — a sparse overlay
  is this working, and it should not cost anyone an afternoon.

## [1.6.0] - 2026-08-30

### Fixed

- **`mx export` no longer invents a zero for a receive side nobody
  measured.** A host with no `dir=rx` row at all was exported as
  `mx_served_pps 0`, and its `mx_egress_gbps` silently counted only the
  request half of the wire. In a table that zero reads as context; as an
  overlay it is averaged into the rack and room above it and paints a
  node with a number no agent ever reported. Both now appear only when
  the receive side was measured — and `mx_request_gbps` carries the half
  that is always known from the host's own rows.

### Added

- **`mx_forward_loss` and `mx_return_loss`: which leg lost the packet.**
  Round-trip loss says a host is losing traffic; these say whether its
  requests never arrived (the fabric or the receiver dropping them) or
  arrived and the replies never came back — the difference between a
  sick sender and a sick receiver, and the question a floor plan exists
  to answer. Counted from the peers' own `rx` rows, and exported only
  when every peer of that host reported one: with a peer missing the
  total would be short, and the loss it implied would be invented.
- **`mx_coverage`** — on a layered run, the share of its peers a host
  has measured so far, counted over the whole report history rather than
  the window. A floor plan drawn before a full rotation has elapsed is
  showing a partial mesh; this is the overlay that says which hosts are
  still short.
- **`mx_rtt_avg`** (mean latency over a host's flows, the per-host form
  of what `mx summarize` prints fleet-wide) and **`mx_workers`** (the
  agent's worker count, which is what makes `mx_agent_cpu` readable: one
  worker pegged at 100% of a core means something different at 1 worker
  than at 8).

### Changed

- **`--raw` is now a superset of the default rather than a different
  set.** The overlays derived from more than one row — `served_pps`,
  `request_gbps`, `egress_gbps`, the loss split, `coverage`, `peers`,
  `workers` — have no per-interval meaning, so they are written once per
  host alongside the per-interval samples instead of being dropped.

## [1.5.0] - 2026-08-29

### Added

- **`mx export`: a run as an overlay for the datacenter layout viewer.**
  The reports become a results file the
  [layout viewer](https://github.com/MartinGallagher-code/datacenter_visualization)
  reads natively — one sample per line, `test target value [key=value
  ...]`, with the `!test` lines that give each overlay its units and
  palette direction — so a floor plan can be coloured by packets/sec,
  round-trip loss, RTT p99, egress on the wire or host CPU with no
  import step in between. `--json` writes the same samples as NDJSON,
  `--peers` adds a per-flow overlay (so `max` on `mx_peer_loss` is "the
  worst peer of this host"), `--raw` emits one sample per report
  interval instead of one per host, and `--names` / `--target-prefix`
  map mx host names onto whatever the layout calls those nodes.

  The numbers are the ones `mx summarize` prints, computed by the
  report's own rules: a blank cell is *not measured* and never zero, a
  layered run's rates come from the host rows because most pairs are
  idle for most of the window, per-flow loss is a ratio of totals so a
  layer switch's drain rows land with the layer they belong to, and
  latency is the worst peer's rather than a percentile of percentiles.
  Hosts in the matrix that reported nothing at all are exported too, as
  `mx_state NO-DATA` — the one thing a results file can show that a
  report cannot, because a host with no report has no row to carry it.

### Changed

- The per-host table in `mx summarize` and the export now share one
  aggregation, so the two can never drift. A host that only served
  traffic — one whose client side never started — now appears in that
  table instead of being left out of it.

## [1.4.2] - 2026-08-14

### Changed

- **`--workers` beyond the core count now warns at startup.** Each
  worker is a whole Python process and flows shard across however few
  there are, so the classic mistake — one worker per *flow* — buys
  scheduling thrash, memory pressure, dead workers with permanently
  unmeasured pairs, and chronic partial intervals, never packet rate.
  The run still starts (somebody may be measuring the thrash on
  purpose), but the log now says so up front instead of costing a
  debugging session.
- **The straggler grace scales with the worker count.** The parent
  waits 1 s + 10 ms per worker past each report tick before writing the
  interval as partial, so a deliberately large-but-sane worker count
  gets a proportionally wider net. The ceiling stays at half the
  report interval — beyond that a still-open flush would collide with
  the next round's reports and the newest-batch rule would silently
  drop data, which is worse than an honestly-partial row.

## [1.4.1] - 2026-08-14

### Changed

- `mx --version` now prints the full notice in the canonical GNU form:
  the version line first (scripts parse it), then
  `Copyright (C) 2026 Martin J. Gallagher`, the GPLv3+ license line,
  and the two free-software/no-warranty lines.

## [1.4.0] - 2026-08-14

### Added

- **`mx gen --equal-layers`: a rotation whose load never dips.** When K
  does not divide N−1, the plain rotation's last layer carries only the
  remainder, so per-host load drops for one dwell per cycle.
  `--equal-layers` pads that layer back up to K with shifts repeated
  from the front of the deal: every layer then carries exactly K flows
  per host — equally busy, all the time, whatever N and K are. The
  padded shifts come from other layers, so each layer is still exactly
  k-regular with no duplicate edges inside it; the trade is that the
  K−R repeated pairs per host are measured twice per cycle, so the
  coverage guarantee softens from "exactly once" to "at least once" —
  and `gen`, `check`, the agent log and the matrix header all say so.
  Off by default: without the flag, nothing changes and "exactly once"
  stands. The pad is one header key (`fill=1`), derived from the same
  seed like everything else, so it deploys as the same single file. A
  no-op (with a note) when K already divides N−1.

  Boundary accounting is layer-aware to make this correct: at the cycle
  wrap a padded pair exists in the draining layer and the incoming one
  at once, so flow counters and report rows are keyed by
  (peer, stream, layer) rather than peer alone — that interval writes
  two rows for the pair, the old layer's drain tail and the new layer's
  live rate, each under its own `layer`, instead of folding them into
  one corrupted row.

## [1.3.1] - 2026-08-14

### Fixed

- **Peer addresses are resolved once, in the agent's parent process,
  before any worker forks.** Workers used to call `getaddrinfo` per
  flow as they opened it; harmless at startup, but a layered agent
  rebuilds its flows at every switch, so a matrix that carries
  hostnames put the DNS resolver — with its own timeouts — inside the
  workers' report schedule. A worker blocked in a lookup misses its
  ticks, a host whose workers never all report in one interval never
  logs a stats line, and `mx status` (which tails the log) shows the
  startup banner forever while `report.csv` quietly keeps growing.
  Resolution now happens once per peer in the parent; workers only
  ever see IP literals, and layer switches touch no resolver at all.
  A name that fails to resolve is still reported per flow, once, with
  the real error, exactly as before.
- **Partial intervals say so in the log.** A report interval missing
  some workers writes its per-peer rows but skips the host totals —
  that part is unchanged — but it used to skip silently. It now logs
  `partial interval: N of M workers reported`, so a host in that state
  shows a live, truthful line in `mx status` instead of an agent that
  looks like it went quiet at startup.

## [1.3.0] - 2026-08-14

### Added

- **`mx gen --peers K --dwell T`: measure every ordered pair with only K
  flows per host.** The `--peers` shuffle already builds its k-regular
  graph as K shifted permutations of one relabeling; the complete digraph
  is exactly the union of all N−1 shifts. So the layered mode deals those
  N−1 shifts out K at a time: `⌈(N−1)/K⌉` edge-disjoint layers on the one
  shared shuffle, each held for `--dwell` seconds, and one full rotation
  measures every ordered pair **exactly once** — a schedule, not a
  probabilistic hope. The layer count is derived, never chosen, so the
  guarantee cannot be configured away. Per-pair pps stays constant across
  layers, which keeps per-host load flat — the rotation only changes *who*
  carries it. The grid in the file is layer 0 and the file stays a valid
  matrix; the other layers exist only as four header keys
  (`peers seed layers dwell`), because every agent derives the whole
  schedule itself from the seed and switches on its own wall clock —
  one file to deploy, no control channel to fail, and an old agent
  simply runs layer 0 forever.
- At every layer switch the finished layer's sockets stay open one more
  report interval, so replies still in flight are counted for their own
  layer instead of booked as loss — the tails land in `drain` rows whose
  send-side cells stay blank rather than zero, which is what keeps the
  averages honest. Peak fd cost is 2·K·streams, independent of the layer
  count, and the agent sizes its fd limit for exactly that.
- The report CSV gained a `layer` column (last, so existing column
  positions are unchanged), and `mx summarize` understands it: fleet and
  per-host rates become time averages over the window (summing each
  pair's active-only mean would count every layer as if it ran the whole
  time), per-pair delivery is the ratio of totals so the drain tails
  reconcile, and two new sections appear — **COVERAGE**, the cumulative
  count of ordered pairs measured across the whole report history with
  the still-unmeasured ones named, and a per-layer table for the window.
  `--grid` additionally writes `coverage_grid.csv`: the N×N of how many
  intervals each pair has been measured, empty cells meaning never yet.
- `mx start` refuses a dwell that is not a whole multiple of
  `--interval` (switches must land on report ticks, or every boundary
  row blurs) and prints the cycle time; `mx check` and `mx run` say what
  the rotation covers and how long full coverage takes.
- The per-host table in `mx summarize` gained the missing **egress**
  column: everything the host puts on the wire — its own requests plus
  the replies it owes its callers — in wire bits/sec.

### Notes

- The floor for `--dwell` is one report interval (switches land on
  ticks); 3× the interval is the sensible minimum so each layer gets a
  couple of clean interior intervals. With `--interval 1` a dwell of 3 s
  is sound: 1000 hosts at `--peers 8` is 125 layers, a full
  every-pair-once sweep every ~6¼ minutes, with only 8 sockets live per
  host at any moment.

## [1.2.0] - 2026-08-12

### Added

- **The agent raises its own fd limit.** Every flow is a socket, and the
  default soft limit of 1024 is exactly where a big mesh used to die on
  startup. Raising the soft limit up to the hard limit needs no
  privilege and ends with the process, so the agent now does it itself
  and says so. Only when the HARD limit is too low does it refuse to
  start -- up front, naming the limit, what the run needs, and the ways
  out (limits.conf / systemd LimitNOFILE, fewer --streams, `--peers K`,
  or more hosts). Nothing on the box is ever changed behind the
  operator's back.
- `mx doctor` accordingly now checks the hosts' HARD limit (`ulimit
  -Hn`), the only one that still needs an administrator.
- **Read the Docs integration.** `.readthedocs.yaml` plus a Sphinx/MyST
  setup under `docs/` that *includes* the repository's own README,
  CHANGELOG and PUBLISHING pages rather than duplicating them, and
  generates the CLI reference from the live argparse parsers at build
  time — the same anti-drift trick as `mx help`, so a flag cannot exist
  undocumented or linger documented after removal. CI builds the docs
  with warnings-as-errors on every push, so a docs break fails the PR
  instead of surfacing on RTD. Importing the repo on readthedocs.org is
  the only remaining step.
- **PyPI packaging.** The distribution name `matrix-orchestrator` was
  verified available; `pip install matrix-orchestrator` will put `mx`
  on PATH (the console script collides with nothing — the old eGenix
  `mx` distribution is a library with a different import package). The
  sdist ships the license texts, changelog, REUSE metadata and the full
  test suite so packagers can test exactly what they unpacked; a
  `publish.yml` workflow uploads via PyPI trusted publishing (OIDC, no
  stored token) on every GitHub Release, after building, `twine
  check`ing and smoke-testing the wheel it is about to upload. See
  PUBLISHING.md for the release ritual and one-time PyPI setup.

## [1.1.0] - 2026-08-11

### Added

- **`mx gen --peers K --seed N`**: sustained equal load without the full
  mesh. Each host sends to and receives from exactly K randomly-shuffled
  others — a k-regular digraph built from K shifted permutations, so the
  equal-load property is by construction, not statistical. Same per-host
  throughput and packet rate, held continuously by every host at once,
  with K sockets instead of N−1. The seed is printed and stored in the
  matrix header, so a shuffle replays exactly; a new seed re-rolls every
  path through the fabric.
- **`--streams N`** on `start`/`run`/`agent`: split each pair's rate
  across N sockets. Each socket is its own 4-tuple, which is what lets
  worker processes, NIC RSS queues and ECMP paths share a small mesh's
  load — the fix for one core pegged while the rest of the box idles.
  The offered rate is unchanged; reports still carry one row per peer.
- **`mx help`**: every switch of every command on one page, generated
  from the real parsers so it cannot drift. Bare flags gained help text.
- `mx doctor` checks `ulimit -n` on every host against the mesh size —
  a 1000-peer agent holds ~1000 sockets, exactly where the common 1024
  default dies on startup.

### Fixed

- **`--bind` on two-NIC fleets reported 100% loss.** Binding pinned the
  local sockets (including every listener) to the named NIC while
  requests still targeted the server-list addresses on the other NIC.
  `mx start --bind` now resolves the pattern on every host over ssh and
  deploys a matrix retargeted at those data-plane addresses, the same
  scheme `iperf-orchestrator` uses; it aborts up front, naming the
  hosts, if any lacks a matching interface. A hand-run agent whose bound
  address does not match the matrix refuses to start, with the
  explanation, instead of running a guaranteed-100%-loss test.
- Multi-worker agents no longer pickle the whole rates dict (~N² cells)
  into every worker, and a partial final interval no longer prints a
  summed status line that read as a host going quiet.

## [1.0.0] - 2026-08-11

First release. A matrix-only companion to `iperf_orchestrator`: it holds
a request/response traffic matrix across a fleet and reports packets per
second as the headline number.

### Added

- **`mx`**, a single standard-library Python file that is both the
  controller and the agent it deploys. Nothing to install on the servers.
- **Request/response traffic model.** Every request of `--tx-size` bytes
  is answered by the receiving host with a reply of `--rx-size` bytes.
  Packet rates match in both directions; bandwidth need not.
- **Six-command workflow** — `gen`, `start`, `status`, `summarize`,
  `stop`, `clean` — plus `run` (all of them in one shot), `check`,
  `hints`, `logs`, `collect` and `doctor`.
- **`mx gen`** builds the matrix from a server list, sized either by
  packet rate (`--pps`, or `--pps max` for unpaced) or by bandwidth
  budget (`--gbps`). The generated `matrix.csv` carries the packet sizes
  and port in its header, so no later command repeats them.
- **`mx summarize`** reports packets/sec first and Gbps alongside, in
  both payload and wire terms; splits loss into its forward and return
  legs using receiver-side counters; reports round-trip latency
  (avg/p50/p99/max) measured from an echoed timestamp, so no clock sync
  is needed; and ends with a **WHAT TO DO NEXT** section that reads the
  numbers and names the knob they point at.
- **`mx hints`** maps goals to commands, and sizes a run from a target
  rate or bandwidth (`--pps-per-host`, `--gbps-per-host`,
  `--pps-per-pair`) — including a warning when the ask exceeds what one
  agent can send.
- **`mx check`** tests a matrix against NIC bandwidth and packet-rate
  caps before anything is deployed, counting both the requests a host
  sends and the replies it owes.
- **`mx clean`** stops every agent, removes the working directory and
  verifies both. Nothing is ever installed, and no sysctl, qdisc or unit
  file is touched, so there is nothing else to undo.
- **`mx logs`** collects each agent's log; **`mx collect`** pulls the raw
  report CSVs without analysis.
- Per-pair grid CSVs (`--grid DIR`): achieved pps, delivered pps, loss
  and p99 latency, in the matrix's own N×N shape.
- **A multi-process agent.** Packet rate is CPU work, and one Python
  process is one GIL, so each host runs `--workers` worker *processes*
  (default `auto`: one per core, capped at 8). Each drives all its
  sockets from a single event loop; they split the send flows between
  them and share the listening port via `SO_REUSEPORT`. Measured on a
  4-core box, the same send loop runs at 300k pps in one thread, 199k
  across two and 57k across four — threads convoy on the GIL — against
  1.09M pps across four processes. On a five-host loopback matrix the
  change took achieved rate from 93% to 100% of target, loss from 32% to
  0.01%, and p50 latency from 393ms to 256us.
- Per-host CPU sampling: the whole box, the busiest single core, and the
  busiest agent worker's share of one core. The last one is what
  separates "the fabric is the limit" from "the agent is", and the
  summary says so in words when it happens.
- `--workers N` to scale the responder across cores, `--bind` to pin
  traffic to one NIC (`iperf_orchestrator` semantics), and `--dry-run`
  on every fleet command.
- A test suite that runs real agents over loopback and drives the whole
  fleet lifecycle through a fake `ssh`/`scp` sandbox.

### Notes

- Traffic is UDP only, deliberately: per-packet request/response sizing
  is not something TCP can honour on the wire. For TCP goodput, use
  [`iperf_orchestrator`](https://github.com/MartinGallagher-code/iperf_orchestrator).
- Python 3.6+ on the orchestrator and on every server; nothing else.

[1.2.0]: https://github.com/MartinGallagher-code/matrix_orchestrator/releases/tag/v1.2.0
[1.1.0]: https://github.com/MartinGallagher-code/matrix_orchestrator/releases/tag/v1.1.0
[1.0.0]: https://github.com/MartinGallagher-code/matrix_orchestrator/releases/tag/v1.0.0
