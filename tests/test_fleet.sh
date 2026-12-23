#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Martin J. Gallagher

# The whole fleet lifecycle -- start, status, summarize, logs, stop,
# clean -- driven through a fake ssh/scp that executes the "remote"
# commands locally in a per-host sandbox. Real agents, real packets, no
# second machine required.

set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=test_helper.bash
source "$DIR/test_helper.bash"

# Two hosts on distinct loopback addresses: distinct sandbox roots, and
# it exercises the multi-homed reply path that a wildcard-bound
# responder has to get right.
setup_fleet() {
    local port="${1:-5300}"
    install_fake_ssh
    printf 'alpha=127.0.0.1:%d\nbeta=127.0.0.2:%d\n' "$port" "$((port + 1))" \
        > servers.txt
    run_mx gen --servers servers.txt "${@:2}"
    assert_status 0 "$RUN_RC" "gen" || return 1
}

host_dir() { echo "$FAKE_ROOT/$1$MX_REMOTE_DIR"; }

test_start_deploys_agent_and_matrix() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 20
    assert_status 0 "$RUN_RC" "start" || return 1
    assert_file_exists "$(host_dir 127.0.0.1)/mx.py" "the agent is copied" || return 1
    assert_file_exists "$(host_dir 127.0.0.1)/matrix.csv" "the matrix is copied" || return 1
    assert_file_exists "$(host_dir 127.0.0.2)/mx.py" || return 1
    assert_file_exists "$(host_dir 127.0.0.1)/agent.pid" "a pid file is left" || return 1
    assert_contains "$RUN_OUT" "mx status" "start says what to do next" || return 1
    run_mx stop
}

test_start_returns_instead_of_hanging_on_the_agent() {
    # The agent outlives the ssh session; if `start` waited for it, this
    # would sit here until the duration expired.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    local began ended
    began=$(date +%s)
    run_mx start --interval 2 --duration 60
    ended=$(date +%s)
    assert_status 0 "$RUN_RC" || return 1
    if [ $((ended - began)) -ge 30 ]; then
        echo "start blocked for $((ended - began))s -- it waited for the agent" >&2
        run_mx stop
        return 1
    fi
    run_mx stop
}

test_status_shows_running_then_not_running() {
    setup_fleet "$(pick_port)" --pps 1000 || return 1
    run_mx status
    assert_contains "$RUN_OUT" "NOT-DEPLOYED" "nothing deployed yet" || return 1
    run_mx start --interval 2 --duration 30
    sleep 4
    run_mx status
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "tx=" "status shows the live ticker line" || return 1
    assert_contains "$RUN_OUT" "alpha" || return 1
    assert_contains "$RUN_OUT" "beta" || return 1
    run_mx stop
    run_mx status
    assert_contains "$RUN_OUT" "NOT-RUNNING" || return 1
}

test_start_refuses_to_double_start() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" || return 1
    run_mx start --interval 2 --duration 30
    assert_status 1 "$RUN_RC" "a second start must fail" || return 1
    assert_contains "$RUN_OUT" "already running" || return 1
    run_mx stop
}

test_a_second_start_changes_nothing_on_a_running_fleet() {
    # MX-010: the second start used to copy its agent and matrix over the
    # running fleet's before it found the agents running and refused.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" || return 1
    local h
    for h in 127.0.0.1 127.0.0.2; do
        cp "$(host_dir "$h")/matrix.csv" "$TEST_TMPDIR/$h.matrix" || return 1
    done
    run_mx gen --servers servers.txt --pps 900
    assert_status 0 "$RUN_RC" "a different matrix" || return 1
    run_mx start --interval 2 --duration 30
    assert_status 1 "$RUN_RC" "a second start must fail" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "already running -- mx stop first" || { run_mx stop; return 1; }
    assert_not_contains "$RUN_OUT" "copy failed" || { run_mx stop; return 1; }
    for h in 127.0.0.1 127.0.0.2; do
        if ! cmp -s "$TEST_TMPDIR/$h.matrix" "$(host_dir "$h")/matrix.csv"; then
            echo "the running fleet's matrix.csv on $h was replaced" >&2
            run_mx stop; return 1
        fi
        if compgen -G "$(host_dir "$h")/.mx-stage.*" > /dev/null; then
            echo "a staging directory was left on $h" >&2
            run_mx stop; return 1
        fi
    done
    run_mx stop
}

test_a_second_start_prepares_no_data_file_on_a_running_fleet() {
    setup_fleet "$(pick_port)" --pps 200 --disk requests || return 1
    run_mx start --interval 2 --duration 30 --disk-size 1M
    assert_status 0 "$RUN_RC" || return 1
    local before after
    before=$(wc -c < "$(host_dir 127.0.0.1)/disk.dat")
    run_mx start --interval 2 --duration 30 --disk-size 2M
    assert_status 1 "$RUN_RC" "a second start must fail" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "already running -- mx stop first" || { run_mx stop; return 1; }
    after=$(wc -c < "$(host_dir 127.0.0.1)/disk.dat")
    assert_eq "$before" "$after" "the running agent's data file is left as it was" \
        || { run_mx stop; return 1; }
    run_mx stop
}

test_a_second_start_still_starts_a_host_that_is_not_running() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" || return 1
    local pid
    pid=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    kill "$pid" 2>/dev/null
    local i=0
    while kill -0 "$pid" 2>/dev/null && [ $i -lt 40 ]; do sleep 0.25; i=$((i+1)); done
    run_mx start --interval 2 --duration 30
    assert_status 1 "$RUN_RC" "alpha is still running" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "alpha  already running" || { run_mx stop; return 1; }
    assert_not_contains "$RUN_OUT" "beta  already running" || { run_mx stop; return 1; }
    pid=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    if ! kill -0 "$pid" 2>/dev/null; then
        echo "beta, which was not running, was not started again" >&2
        run_mx stop; return 1
    fi
    run_mx stop
}

test_summarize_collects_from_the_hosts() {
    setup_fleet "$(pick_port)" --pps 1000 --tx-size 128 --rx-size 256 || return 1
    run_mx start --interval 2 --duration 30
    sleep 6
    run_mx summarize --window 30
    assert_status 0 "$RUN_RC" || return 1
    assert_file_exists reports/alpha.csv "reports land locally" || return 1
    assert_file_exists reports/beta.csv || return 1
    assert_contains "$RUN_OUT" "REQUESTS" || return 1
    assert_contains "$RUN_OUT" "128 bytes out -> 256 bytes back" || return 1
    assert_contains "$RUN_OUT" "WHAT TO DO NEXT" || return 1
    run_mx stop
}

test_logs_are_collected() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 20
    sleep 3
    run_mx logs
    assert_status 0 "$RUN_RC" || return 1
    assert_file_exists logs/alpha.log || return 1
    assert_file_exists logs/beta.log || return 1
    assert_contains "$(cat logs/alpha.log)" "mx agent" "the log has the agent banner" || return 1
    run_mx stop
}

test_stop_leaves_the_data_behind() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 30
    sleep 3
    run_mx stop
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "stopped" || return 1
    # Deliberate: stop is not clean. The report must survive.
    assert_file_exists "$(host_dir 127.0.0.1)/report.csv" || return 1
    assert_file_exists "$(host_dir 127.0.0.1)/agent.log" || return 1
    assert_no_file "$(host_dir 127.0.0.1)/agent.pid" "the pid file is tidied up" || return 1
}

# Whether a process is running: not gone, and not a zombie left for a
# parent that has not reaped it yet -- kill -0 succeeds on those. Read from
# /proc, not ps: a slim container has no procps.
running() {
    [ -r "/proc/$1/status" ] && ! grep -q '^State:[[:space:]]*Z' "/proc/$1/status" 2>/dev/null
}

test_stopping_one_matrix_leaves_another_on_the_same_hosts_running() {
    # Two matrices on the same hosts, out of different --remote-dirs and on
    # different ports: two loads at once. Stopping one must not touch the
    # other -- its agents are told to stop by their own pid, and only they
    # are killed if they will not go.
    local port
    port=$(pick_port)
    setup_fleet "$port" --pps 300 || return 1
    printf 'alpha=127.0.0.1:%d\nbeta=127.0.0.2:%d\n' "$((port + 10))" "$((port + 11))" > servers-b.txt
    run_mx gen --servers servers-b.txt --pps 300 -o matrix-b.csv
    assert_status 0 "$RUN_RC" "gen b" || return 1
    local b="$MX_REMOTE_DIR-b"
    run_mx start --interval 2 --duration 40
    assert_status 0 "$RUN_RC" "start a" || return 1
    run_mx start --matrix matrix-b.csv --remote-dir "$b" --interval 2 --duration 40
    assert_status 0 "$RUN_RC" "start b" || return 1
    sleep 2
    local h pid pids=""
    for h in 127.0.0.1 127.0.0.2; do
        pids="$pids $(cat "$FAKE_ROOT/$h$b/agent.pid" 2>/dev/null)"
    done
    run_mx stop
    assert_status 0 "$RUN_RC" "stop a" || return 1
    for pid in $pids; do
        if ! running "$pid"; then
            echo "stopping matrix.csv killed matrix-b.csv's agent ($pid)" >&2
            run_mx stop --matrix matrix-b.csv --remote-dir "$b"
            return 1
        fi
    done
    run_mx stop --matrix matrix-b.csv --remote-dir "$b"
    assert_status 0 "$RUN_RC" "stop b" || return 1
    for pid in $pids; do
        if running "$pid"; then
            echo "matrix-b.csv's agent ($pid) outlived its own stop" >&2
            return 1
        fi
    done
    assert_no_file "$(host_dir 127.0.0.1)/agent.pid" "a's pid file is tidied up" || return 1
}

# Two matrices on the same hosts, a (matrix.csv, $MX_REMOTE_DIR) and b
# (matrix-b.csv, $B_DIR), both running. Sets A_PIDS and B_PIDS.
start_two_matrices() {
    local port h
    port=$(pick_port)
    setup_fleet "$port" --pps 300 || return 1
    printf 'alpha=127.0.0.1:%d\nbeta=127.0.0.2:%d\n' "$((port + 10))" "$((port + 11))" > servers-b.txt
    run_mx gen --servers servers-b.txt --pps 300 -o matrix-b.csv
    assert_status 0 "$RUN_RC" "gen b" || return 1
    B_DIR="$MX_REMOTE_DIR-b"
    run_mx start --interval 2 --duration 40
    assert_status 0 "$RUN_RC" "start a" || return 1
    run_mx start --matrix matrix-b.csv --remote-dir "$B_DIR" --interval 2 --duration 40
    assert_status 0 "$RUN_RC" "start b" || return 1
    sleep 2
    A_PIDS="" B_PIDS=""
    for h in 127.0.0.1 127.0.0.2; do
        A_PIDS="$A_PIDS $(cat "$FAKE_ROOT/$h$MX_REMOTE_DIR/agent.pid" 2>/dev/null)"
        B_PIDS="$B_PIDS $(cat "$FAKE_ROOT/$h$B_DIR/agent.pid" 2>/dev/null)"
    done
}

stop_b() { run_mx stop --matrix matrix-b.csv --remote-dir "$B_DIR" >/dev/null 2>&1; }

# Fails, and stops b, unless every pid in $1 is still running.
all_running() {
    local pid
    for pid in $1; do
        if ! running "$pid"; then
            echo "$2 ($pid)" >&2
            stop_b
            return 1
        fi
    done
}

all_gone() {
    local pid
    for pid in $1; do
        if running "$pid"; then
            echo "$2 ($pid)" >&2
            stop_b
            return 1
        fi
    done
}

test_clean_on_one_matrix_ignores_another_on_the_same_hosts() {
    # clean's last check was for any mx agent on the box: b's, still
    # running as it should be, read as a LEFTOVER of a's and failed it.
    start_two_matrices || return 1
    run_mx clean --yes
    if [ "$RUN_RC" -ne 0 ]; then
        printf '%s\n' "$RUN_OUT" >&2
        stop_b
        return 1
    fi
    assert_contains "$RUN_OUT" "clean (was: stopped)" || { stop_b; return 1; }
    assert_not_contains "$RUN_OUT" "LEFTOVER" || { stop_b; return 1; }
    all_gone "$A_PIDS" "a's agent outlived its own clean" || return 1
    all_running "$B_PIDS" "cleaning matrix.csv killed matrix-b.csv's agent" || return 1
    assert_no_file "$(host_dir 127.0.0.1)" "a's dir is gone" || { stop_b; return 1; }
    stop_b
}

test_stop_with_a_lost_pid_file_stops_only_this_matrix() {
    # Without agent.pid the agent is found by its working directory, which
    # is --remote-dir: it is started with `cd "$d"`. Not by its name, which
    # every matrix's agent shares.
    start_two_matrices || return 1
    rm -f "$FAKE_ROOT"/127.0.0.*"$MX_REMOTE_DIR"/agent.pid
    run_mx stop
    assert_status 0 "$RUN_RC" "stop a" || { stop_b; return 1; }
    assert_contains "$RUN_OUT" "stopped" || { stop_b; return 1; }
    all_running "$B_PIDS" "a lost pid file let stopping matrix.csv kill matrix-b.csv's agent" || return 1
    all_gone "$A_PIDS" "a's agent outlived its stop with the pid file lost" || return 1
    stop_b
}

test_clean_with_a_lost_pid_file_cleans_only_this_matrix() {
    start_two_matrices || return 1
    rm -f "$FAKE_ROOT"/127.0.0.*"$MX_REMOTE_DIR"/agent.pid
    run_mx clean --yes
    if [ "$RUN_RC" -ne 0 ]; then
        printf '%s\n' "$RUN_OUT" >&2
        stop_b
        return 1
    fi
    all_running "$B_PIDS" "a lost pid file let cleaning matrix.csv kill matrix-b.csv's agent" || return 1
    all_gone "$A_PIDS" "a's agent outlived its clean with the pid file lost" || return 1
    stop_b
}

test_a_lost_pid_file_without_proc_refuses_to_guess() {
    # No /proc (MX_PROC stands one in that is missing): nothing can say
    # whose agent is whose, so nothing is killed and stop says why.
    start_two_matrices || return 1
    # The host stood in has procps, just no /proc, so pgrep still sees that
    # some mx agent is running. Where the test machine has no pgrep itself
    # (python:3.6-slim), give it one that reads the real /proc.
    if ! command -v pgrep >/dev/null 2>&1; then
        cat > "$FAKE_BIN/pgrep" <<'SHIM'
#!/usr/bin/env bash
# pgrep -f PATTERN, quiet or not: enough for mx's _mx_any.
pat="${*: -1}" found=""
for e in /proc/[0-9]*; do
    [ "${e##*/}" = "$$" ] && continue
    if tr '\0' ' ' < "$e/cmdline" 2>/dev/null | grep -Eq -- "$pat"; then
        echo "${e##*/}"
        found=1
    fi
done
[ -n "$found" ]
SHIM
        chmod +x "$FAKE_BIN/pgrep"
    fi
    local h
    for h in 127.0.0.1 127.0.0.2; do
        mv "$FAKE_ROOT/$h$MX_REMOTE_DIR/agent.pid" "$TEST_TMPDIR/$h.pid"
    done
    MX_PROC="$TEST_TMPDIR/no-proc" run_mx stop
    assert_status 1 "$RUN_RC" "stop must fail rather than guess" || { stop_b; return 1; }
    assert_contains "$RUN_OUT" "kill it by hand" || { stop_b; return 1; }
    all_running "$B_PIDS" "without /proc, stopping matrix.csv killed matrix-b.csv's agent" || return 1
    all_running "$A_PIDS" "without /proc, stop guessed and killed" || return 1
    MX_PROC="$TEST_TMPDIR/no-proc" run_mx clean --yes
    assert_status 1 "$RUN_RC" "clean must fail rather than guess" || { stop_b; return 1; }
    assert_contains "$RUN_OUT" "LEFTOVER" || { stop_b; return 1; }
    assert_file_exists "$(host_dir 127.0.0.1)/matrix.csv" "clean keeps a's dir while an agent may be in it" || { stop_b; return 1; }
    all_running "$B_PIDS" "without /proc, clean killed matrix-b.csv's agent" || return 1
    MX_PROC="$TEST_TMPDIR/no-proc" run_mx doctor
    assert_contains "$RUN_OUT" "agent_running=unknown(no-/proc)" "doctor cannot tell either" || { stop_b; return 1; }
    # Put a's pid files back so its agents can be stopped properly.
    for h in 127.0.0.1 127.0.0.2; do
        mv "$TEST_TMPDIR/$h.pid" "$FAKE_ROOT/$h$MX_REMOTE_DIR/agent.pid"
    done
    run_mx stop
    stop_b
    all_gone "$A_PIDS" "a's agents outlived the tidy-up" || return 1
}

test_doctor_reports_only_this_matrix_agent() {
    start_two_matrices || return 1
    run_mx stop
    run_mx doctor
    assert_contains "$RUN_OUT" "agent_running=no" "b's agent is not a's" || { stop_b; return 1; }
    assert_not_contains "$RUN_OUT" "agent_running=yes" || { stop_b; return 1; }
    run_mx doctor --matrix matrix-b.csv --remote-dir "$B_DIR"
    assert_contains "$RUN_OUT" "agent_running=yes" "b's own doctor sees it" || { stop_b; return 1; }
    stop_b
}

# ---- MX-004: what a stale agent.pid, an odd one, or an odd --remote-dir does

# A harmless process of the test's own, standing in for whatever has the pid
# a stale agent.pid names after a reboot: same user, working directory
# elsewhere, not an mx agent. Sets VICTIM, and kills it when the test exits.
start_victim() {
    ( cd / && exec sleep 300 ) &
    VICTIM=$!
    trap 'kill "$VICTIM" 2>/dev/null' EXIT
}

# Write $1 into every host's agent.pid.
plant_pid() {
    local h
    for h in 127.0.0.1 127.0.0.2; do
        mkdir -p "$(host_dir "$h")"
        printf '%s\n' "$1" > "$(host_dir "$h")/agent.pid"
    done
}

test_a_reused_pid_is_not_taken_for_the_agent() {
    # /var/tmp keeps agent.pid across a reboot; by then its number can be any
    # process of the ssh user's. kill -0 alone said "running": status showed
    # it, doctor said agent_running=yes, start refused, and stop and clean
    # killed it.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" "start" || return 1
    run_mx stop
    start_victim
    plant_pid "$VICTIM"
    run_mx status
    assert_contains "$RUN_OUT" "NOT-RUNNING" "a reused pid is not the agent" || return 1
    run_mx doctor
    assert_contains "$RUN_OUT" "agent_running=no" || return 1
    run_mx start --no-deploy --interval 2 --duration 30
    assert_status 0 "$RUN_RC" "start is not refused over someone else's pid" || return 1
    run_mx stop
    assert_status 0 "$RUN_RC" "stop" || return 1
    running "$VICTIM" || { echo "stop killed a process that was not an agent" >&2; return 1; }
    plant_pid "$VICTIM"
    run_mx clean --yes
    assert_status 0 "$RUN_RC" "clean" || return 1
    running "$VICTIM" || { echo "clean killed a process that was not an agent" >&2; return 1; }
    assert_no_file "$(host_dir 127.0.0.1)" "clean still removes the directory" || return 1
}

test_reload_does_not_kill_a_reused_pid() {
    # reload's probe and its stop used kill -0 too: it took the reused pid
    # for a running agent, TERMed it, and left a host whose agent was dead
    # "unchanged, left running".
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" "start" || return 1
    local h
    for h in 127.0.0.1 127.0.0.2; do
        kill -KILL "$(cat "$(host_dir "$h")/agent.pid")"
    done
    sleep 1
    start_victim
    plant_pid "$VICTIM"
    awk -F, 'BEGIN{OFS=","} /^alpha=/{$3=900} {print}' matrix.csv > m.new \
        && mv m.new matrix.csv
    run_mx reload
    assert_status 0 "$RUN_RC" "reload" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "not running, will start: 2 host(s)" \
        "neither host's agent is running" || { run_mx stop; return 1; }
    running "$VICTIM" || { echo "reload killed a process that was not an agent" >&2; run_mx stop; return 1; }
    run_mx stop
}

test_a_pid_file_that_is_not_a_plain_pid_signals_nothing() {
    # `kill -TERM -1` is every process the ssh user can signal (for root,
    # the host); `0` and `00` are the snippet's own process group. A pid
    # file is only ever a plain positive pid. kill, pkill and sleep are
    # stood in on the "hosts" for this test -- signal 0 still asks the real
    # kill -- so a regression prints what it would have done, not does it.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    # A real start and stop first, so each host has a stamp and reload has
    # something to restart.
    run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" "start" || return 1
    run_mx stop
    mv "$FAKE_BIN/ssh" "$FAKE_BIN/ssh.real"
    cat > "$FAKE_BIN/ssh" <<'SHIM'
#!/usr/bin/env bash
args=("$@"); n=${#args[@]}
pre='kill() { if [ "$1" = -0 ]; then builtin kill "$@"; else echo "WOULD SIGNAL: kill $*"; fi; }
pkill() { echo "WOULD SIGNAL: pkill $*"; }
sleep() { :; }'
args[$((n-1))]="$pre
${args[$((n-1))]}"
exec "$(dirname "$0")/ssh.real" "${args[@]}"
SHIM
    chmod +x "$FAKE_BIN/ssh"
    # The real ssh, for stopping what reload starts.
    real_stop() { MX_SSH="$FAKE_BIN/ssh.real" run_mx stop >/dev/null 2>&1; }
    local c i=0 pgid
    pgid=$(awk '{print $5}' "/proc/$$/stat" 2>/dev/null)
    for c in -1 0 00 1 +1 "-${pgid:-1}"; do
        i=$((i + 1))
        plant_pid "$c"
        run_mx stop
        assert_not_contains "$RUN_OUT" "WOULD SIGNAL" "stop, agent.pid=$c" || return 1
        # Without /proc a live pid is all there is to go on, so this is
        # where only the plain-pid check stands in the way.
        plant_pid "$c"
        MX_PROC="$TEST_TMPDIR/no-proc" run_mx stop
        assert_not_contains "$RUN_OUT" "WOULD SIGNAL" "stop without /proc, agent.pid=$c" || return 1
        plant_pid "$c"
        MX_PROC="$TEST_TMPDIR/no-proc" run_mx status
        assert_contains "$RUN_OUT" "NOT-RUNNING" "status without /proc, agent.pid=$c" || return 1
        plant_pid "$c"
        run_mx status
        assert_contains "$RUN_OUT" "NOT-RUNNING" "status, agent.pid=$c" || return 1
        run_mx doctor
        assert_not_contains "$RUN_OUT" "agent_running=yes" "doctor, agent.pid=$c" || return 1
        # A changed row each time, so a host taken for running is restarted.
        awk -F, -v r=$((900 + i)) 'BEGIN{OFS=","} /^alpha=/{$3=r} {print}' \
            matrix.csv > m.new && mv m.new matrix.csv
        run_mx reload
        assert_not_contains "$RUN_OUT" "WOULD SIGNAL" "reload, agent.pid=$c" || { real_stop; return 1; }
        real_stop
    done
    plant_pid -1
    run_mx clean --yes
    assert_not_contains "$RUN_OUT" "WOULD SIGNAL" "clean, agent.pid=-1" || return 1
}

test_a_lost_pid_file_does_not_take_a_command_that_names_mx_for_the_agent() {
    # Without agent.pid, agents are found by working directory and command
    # line. "mx.py agent" anywhere in the command line used to be enough, so
    # a pager reading the log from inside --remote-dir was stopped as one.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 30
    run_mx stop
    ( cd "$(host_dir 127.0.0.1)" && exec -a "less mx.py agent.log" sleep 300 ) &
    VICTIM=$!
    trap 'kill "$VICTIM" 2>/dev/null' EXIT
    sleep 0.5
    run_mx stop
    assert_status 0 "$RUN_RC" || return 1
    running "$VICTIM" || { echo "stop killed a pager that only named mx.py" >&2; return 1; }
    assert_contains "$RUN_OUT" "not-running" || return 1
}

test_a_lost_pid_file_finds_an_agent_file_not_named_mx_py() {
    # `mx` is one self-contained file, and a copy of it need not be called
    # mx.py; the agent is deployed under the name it has. Its agents were
    # invisible to the lost-pid search, so stop and clean left them running
    # and said so was fine.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    mkdir -p alt && cp "$MX" alt/mx
    MX="$TEST_TMPDIR/alt/mx" run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" "start from a copy named mx" || return 1
    assert_file_exists "$(host_dir 127.0.0.1)/mx" "deployed as mx" || return 1
    local h pids=""
    for h in 127.0.0.1 127.0.0.2; do
        pids="$pids $(cat "$(host_dir "$h")/agent.pid")"
        rm -f "$(host_dir "$h")/agent.pid"
    done
    MX="$TEST_TMPDIR/alt/mx" run_mx stop
    local pid
    if [ "$RUN_RC" -ne 0 ] || [[ "$RUN_OUT" != *stopped* ]]; then
        printf 'stop did not find the agents (rc=%s):\n%s\n' "$RUN_RC" "$RUN_OUT" >&2
        for pid in $pids; do kill "$pid" 2>/dev/null; done
        return 1
    fi
    for pid in $pids; do
        if running "$pid"; then
            echo "agent $pid outlived stop with its pid file lost" >&2
            kill "$pid"
            return 1
        fi
    done
}

# ---- MX-005: clean deletes what mx wrote, and nothing else -------------------

# Everything a run can leave in --remote-dir, and so all that clean deletes:
# the agent, the matrix, the log, the report, the pid file, the stamp, the
# data file and a half-written one.
MX_FILES="mx.py matrix.csv agent.log report.csv agent.pid agent.stamp disk.dat disk.dat.4242.tmp"

# plant_mx_files DIR -- the files a run leaves, without running one.
plant_mx_files() {
    local f
    mkdir -p "$1"
    for f in $MX_FILES; do echo planted > "$1/$f"; done
}

# no_mx_files DIR WHAT -- every one of them is gone.
no_mx_files() {
    local f
    for f in $MX_FILES; do
        assert_no_file "$1/$f" "$2: clean left mx's $f" || return 1
    done
}

test_clean_keeps_what_mx_did_not_write() {
    # MX-004's suspect 1: clean ran rm -rf on the whole --remote-dir, so a
    # directory that also held someone's data lost it, and clean said
    # "nothing of mx remains". It now deletes mx's files, keeps the rest and
    # the directory, and fails, naming what it kept.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" "start" || return 1
    sleep 2
    local d
    d=$(host_dir 127.0.0.1)
    mkdir -p "$d/projects"
    echo precious > "$d/projects/data.txt"
    echo mine > "$d/notes.txt"
    run_mx clean --yes
    assert_status 1 "$RUN_RC" "clean must fail when it keeps the directory" || return 1
    assert_contains "$RUN_OUT" "LEFTOVER: kept $d: it holds 2 thing(s) mx did not write: notes.txt projects" || return 1
    assert_not_contains "$RUN_OUT" "nothing of mx remains" || return 1
    assert_contains "$RUN_OUT" "beta   clean (was: stopped)" "the other host is clean" || return 1
    assert_file_exists "$d/projects/data.txt" "clean deleted data mx did not write" || return 1
    assert_file_exists "$d/notes.txt" "clean deleted a file mx did not write" || return 1
    no_mx_files "$d" "alpha" || return 1
    assert_no_file "$(host_dir 127.0.0.2)" "beta's directory, mx's alone, is gone" || return 1
    run_mx status
    assert_contains "$RUN_OUT" "alpha  NOT-RUNNING" "the agent was still stopped" || return 1
    # Again: the same answer, and still nothing of the user's lost.
    run_mx clean --yes
    assert_status 1 "$RUN_RC" "a second clean" || return 1
    assert_contains "$RUN_OUT" "LEFTOVER: kept $d" || return 1
    assert_file_exists "$d/projects/data.txt" "a second clean deleted the data" || return 1
    # And once the user has taken their files away, the directory goes.
    rm -r "$d/projects" "$d/notes.txt"
    run_mx clean --yes
    assert_status 0 "$RUN_RC" "clean of an emptied directory" || return 1
    assert_no_file "$d" "the directory is removed once it is empty" || return 1
}

test_clean_removes_every_file_a_run_can_leave() {
    # The list clean deletes by is the whole list: a name missing from it
    # would keep the directory and fail every clean.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    plant_mx_files "$(host_dir 127.0.0.1)"
    plant_mx_files "$(host_dir 127.0.0.2)"
    run_mx clean --yes
    assert_status 0 "$RUN_RC" "clean" || return 1
    assert_contains "$RUN_OUT" "nothing of mx remains" || return 1
    assert_no_file "$(host_dir 127.0.0.1)" || return 1
    assert_no_file "$(host_dir 127.0.0.2)" || return 1
}

test_clean_reports_an_mx_file_it_could_not_delete() {
    # A directory by one of mx's names is not mx's: it stays, with what is in
    # it, and clean says that mx's own trace is not gone.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local d
    d=$(host_dir 127.0.0.1)
    plant_mx_files "$d"
    rm "$d/report.csv"
    mkdir "$d/report.csv"
    echo kept > "$d/report.csv/inside"
    run_mx clean --yes
    assert_status 1 "$RUN_RC" "clean" || return 1
    assert_contains "$RUN_OUT" "LEFTOVER: could not delete report.csv in $d" || return 1
    assert_file_exists "$d/report.csv/inside" || return 1
}

test_clean_help_says_a_symlinked_remote_dir_is_refused() {
    # MX-022: the help said a symlinked --remote-dir was followed to delete
    # mx's files, where clean refuses it (test_a_symlinked_remote_dir_is_refused).
    run_mx clean --help
    assert_status 0 "$RUN_RC" || return 1
    local text; text=$(printf '%s\n' "$RUN_OUT" | tr -s ' \n' ' ')
    assert_contains "$text" "is a symlink, with or without a trailing slash, or is not a directory, is refused on that host" \
        || return 1
    assert_not_contains "$text" "followed to delete" || return 1
}

test_a_symlinked_remote_dir_is_refused() {
    # A symlinked --remote-dir: rm -rf took only the link and left every
    # file mx wrote (MX-004), and with a trailing slash, `rm -rf link/`, GNU
    # rm emptied the directory it points to. MX-005 had clean delete mx's
    # files through the link instead. Since MX-006 a symlink is refused
    # outright, with or without the slash, as iperf_orchestrator refuses one
    # (IO-003): another user can plant one in /var/tmp pointing anywhere, so
    # start would write, and clean delete, wherever it leads. Nothing is
    # written through it, nothing deleted, and the link stays.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local h real slash
    for h in 127.0.0.1 127.0.0.2; do
        mkdir -p "$FAKE_ROOT/$h/data/real" "$(dirname "$(host_dir "$h")")"
        chmod 0700 "$FAKE_ROOT/$h/data/real"
        echo mine > "$FAKE_ROOT/$h/data/real/keep.txt"
        echo theirs > "$FAKE_ROOT/$h/data/real/mx.py"
        ln -s "$FAKE_ROOT/$h/data/real" "$(host_dir "$h")"
    done
    real="$FAKE_ROOT/127.0.0.1/data/real"
    for slash in / ""; do
        run_mx start --interval 2 --duration 20 --remote-dir "$MX_REMOTE_DIR$slash"
        assert_status 1 "$RUN_RC" "start through 'link$slash'" || { run_mx stop; return 1; }
        assert_contains "$RUN_OUT" "is a symlink or not a directory" || return 1
        assert_eq theirs "$(cat "$real/mx.py")" "start through 'link$slash' wrote mx.py" || return 1
        assert_no_file "$real/matrix.csv" "start through 'link$slash' wrote the matrix" || return 1
        run_mx clean --yes --remote-dir "$MX_REMOTE_DIR$slash"
        assert_status 1 "$RUN_RC" "clean of 'link$slash'" || return 1
        assert_contains "$RUN_OUT" "REFUSED: --remote-dir $(host_dir 127.0.0.1) is a symlink" || return 1
        assert_file_exists "$real/keep.txt" "clean of 'link$slash' deleted a file mx did not write" || return 1
        assert_file_exists "$real/mx.py" "clean of 'link$slash' deleted through the link" || return 1
        [ -L "$(host_dir 127.0.0.1)" ] || { echo "clean of 'link$slash' removed the link" >&2; return 1; }
        run_mx stop --remote-dir "$MX_REMOTE_DIR$slash"
        assert_status 1 "$RUN_RC" "stop through 'link$slash'" || return 1
        run_mx status --remote-dir "$MX_REMOTE_DIR$slash"
        assert_status 1 "$RUN_RC" "status through 'link$slash'" || return 1
    done
}

test_clean_keeps_a_directory_rmdir_cannot_remove() {
    # A mount point given as --remote-dir: rm -rf emptied it, then failed on
    # the directory itself. Now mx's files go, and the directory with
    # whatever rmdir says. (Stood in by an rmdir that fails as a mount
    # point's does, EBUSY, since a test cannot mount anything.)
    setup_fleet "$(pick_port)" --pps 300 || return 1
    plant_mx_files "$(host_dir 127.0.0.1)"
    cat > "$FAKE_BIN/rmdir" <<'SHIM'
#!/bin/sh
echo "rmdir: failed to remove '$1': Device or resource busy" >&2
exit 1
SHIM
    chmod +x "$FAKE_BIN/rmdir"
    run_mx clean --yes
    rm "$FAKE_BIN/rmdir"
    assert_status 1 "$RUN_RC" "clean" || return 1
    assert_contains "$RUN_OUT" "LEFTOVER: kept $(host_dir 127.0.0.1): rmdir: failed to remove" || return 1
    assert_contains "$RUN_OUT" "Device or resource busy" || return 1
    no_mx_files "$(host_dir 127.0.0.1)" "a mount point" || return 1
}

test_clean_leaves_a_remote_dir_that_is_not_a_directory() {
    # A file, or a symlink to nothing, is not mx's working directory: start
    # cannot have used it, and rm -rf deleted it all the same. Since MX-006
    # clean refuses it, as start does, and leaves it where it is.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local a b
    a=$(host_dir 127.0.0.1)
    b=$(host_dir 127.0.0.2)
    mkdir -p "$(dirname "$a")" "$(dirname "$b")"
    echo mine > "$a"
    ln -s "$FAKE_ROOT/nowhere" "$b"
    run_mx clean --yes
    assert_status 1 "$RUN_RC" "clean" || return 1
    assert_contains "$RUN_OUT" "REFUSED: --remote-dir $a is a symlink or not a directory (-rw" || return 1
    assert_contains "$RUN_OUT" "REFUSED: --remote-dir $b is a symlink or not a directory (lrw" || return 1
    assert_file_exists "$a" "clean deleted a file mx did not write" || return 1
    [ -L "$b" ] || { echo "clean deleted a dangling symlink mx did not make" >&2; return 1; }
    run_mx start --interval 2 --duration 20
    assert_status 1 "$RUN_RC" "start into a file" || { run_mx stop; return 1; }
    assert_no_file "$FAKE_ROOT/nowhere" "start made the dangling link's target" || return 1
}

# The ~ below is meant literally: an unexpanded ~ is what mx must refuse.
# shellcheck disable=SC2088
test_a_remote_dir_no_host_can_use_is_refused() {
    # A quoted ~ is never expanded on the hosts: ssh made a directory named
    # "~" while scp wrote to the real home. Refused up front, with the form
    # that does work; so are an empty path and /. --dry-run, so that nothing
    # would run even where the refusal is missing.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --dry-run --remote-dir '~/mx'
    assert_status 2 "$RUN_RC" "~/mx" || return 1
    assert_contains "$RUN_OUT" "not expanded" || return 1
    assert_contains "$RUN_OUT" "--remote-dir mx" "it names the form that works" || return 1
    run_mx clean --yes --dry-run --remote-dir '~'
    assert_status 2 "$RUN_RC" "~" || return 1
    run_mx clean --yes --dry-run --remote-dir ''
    assert_status 2 "$RUN_RC" "an empty --remote-dir" || return 1
    run_mx clean --yes --dry-run --remote-dir /
    assert_status 2 "$RUN_RC" "/" || return 1
    assert_contains "$RUN_OUT" "root directory" || return 1
    MX_REMOTE_DIR='~/mx' run_mx status --dry-run
    assert_status 2 "$RUN_RC" "MX_REMOTE_DIR=~/mx" || return 1
    # A leading '-' reached mkdir, cd and rm as an option (MX-007).
    run_mx clean --yes --dry-run --remote-dir=-rf
    assert_status 2 "$RUN_RC" "--remote-dir=-rf" || return 1
    assert_contains "$RUN_OUT" "./-rf" "it names the form that works" || return 1
    if [ -s "$FAKE_ROOT/calls.log" ]; then
        echo "a refused --remote-dir still reached a host:" >&2
        cat "$FAKE_ROOT/calls.log" >&2
        return 1
    fi
}

test_run_fails_when_its_closing_stop_fails() {
    # run discarded stop's result: a host it could not stop was still
    # sending, and run exited 0.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    mv "$FAKE_BIN/ssh" "$FAKE_BIN/ssh.real"
    cat > "$FAKE_BIN/ssh" <<'SHIM'
#!/usr/bin/env bash
# The stop snippet (only it starts from "not-deployed") cannot reach beta.
case "$*" in
    *127.0.0.2*status=not-deployed*)
        echo "ssh: connect to host 127.0.0.2 port 22: Connection timed out"
        exit 255 ;;
esac
exec "$(dirname "$0")/ssh.real" "$@"
SHIM
    chmod +x "$FAKE_BIN/ssh"
    run_mx run --for 4 --interval 2
    local rc=$RUN_RC out=$RUN_OUT
    mv "$FAKE_BIN/ssh.real" "$FAKE_BIN/ssh"
    run_mx stop
    assert_status 1 "$rc" "run must fail when its stop did" || { printf '%s\n' "$out" >&2; return 1; }
    assert_contains "$out" "not every agent could be stopped" || return 1
}

test_clean_removes_every_trace() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 30
    sleep 3
    run_mx clean --yes
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "clean" || return 1
    assert_no_file "$(host_dir 127.0.0.1)" "the working dir is gone" || return 1
    assert_no_file "$(host_dir 127.0.0.2)" || return 1
    run_mx status
    assert_contains "$RUN_OUT" "NOT-DEPLOYED" || return 1
}

test_clean_works_when_nothing_is_running() {
    # The obvious failure mode: an early exit on "not running" that skips
    # the removal and silently leaves the files behind.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 30
    sleep 2
    run_mx stop
    run_mx clean --yes
    assert_status 0 "$RUN_RC" || return 1
    assert_no_file "$(host_dir 127.0.0.1)" "clean must remove a stopped run too" || return 1
}

test_clean_on_a_never_deployed_fleet_is_harmless() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx clean --yes
    assert_status 0 "$RUN_RC" || return 1
}

test_run_does_the_whole_thing() {
    setup_fleet "$(pick_port)" --pps 1000 || return 1
    run_mx run --for 8 --interval 2
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "REQUESTS" "run summarizes" || return 1
    assert_contains "$RUN_OUT" "stopped" "run stops the agents afterwards" || return 1
    run_mx status
    assert_contains "$RUN_OUT" "NOT-RUNNING" "nothing is left running" || return 1
}

test_doctor_checks_the_hosts() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx doctor
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "Python" "doctor reports the remote python" || return 1
    assert_contains "$RUN_OUT" "agent_running=no" || return 1
}

test_doctor_fails_on_a_host_with_no_python() {
    # MX-013: doctor marked the host and still said the fleet looked ready,
    # with status 0.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    MX_PYTHON=no-such-python run_mx doctor
    assert_status 1 "$RUN_RC" "a host with no python is not ready" || return 1
    assert_contains "$RUN_OUT" "MISSING python" || return 1
    assert_not_contains "$RUN_OUT" "fleet looks ready" || return 1
}

test_doctor_fails_on_a_python_older_than_3_6() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    cat > "$FAKE_BIN/oldpython" <<'EOF'
#!/usr/bin/env bash
case "$1" in
    -V) echo "Python 2.7.18" >&2 ;;
    *) exit 1 ;;
esac
EOF
    chmod +x "$FAKE_BIN/oldpython"
    MX_PYTHON=oldpython run_mx doctor
    assert_status 1 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "Python 2.7.18 PYTHON-TOO-OLD(need>=3.6)" || return 1
}

test_doctor_counts_streams_in_the_open_file_need() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    local out rc
    # Two hosts: one peer each, 1 + 64 descriptors with one stream, and
    # 40 + 64 = 104 with forty, over a hard limit of 100.
    out=$(ulimit -n 100 && python3 "$MX" doctor 2>&1); rc=$?
    assert_status 0 "$rc" "one stream fits under 100" || { echo "$out" >&2; return 1; }
    out=$(ulimit -n 100 && python3 "$MX" doctor --streams 40 2>&1); rc=$?
    assert_status 1 "$rc" "forty streams do not" || { echo "$out" >&2; return 1; }
    assert_contains "$out" "FDS-TOO-LOW(need>104)" || return 1
}

test_doctor_checks_the_disk_size_given() {
    setup_fleet "$(pick_port)" --pps 500 --disk requests || return 1
    run_mx doctor
    assert_status 0 "$RUN_RC" "the default size fits" || return 1
    run_mx doctor --disk-size 100T
    assert_status 1 "$RUN_RC" "100T does not" || return 1
    assert_contains "$RUN_OUT" "DISK-SPACE-LOW(need>100T)" || return 1
}

test_start_refuses_streams_0_as_the_agent_would() {
    # MX-021: 0 is falsy, so --streams 0 never reached the agents, and the
    # run went ahead with one stream a pair.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --streams 0 --interval 2
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "--streams must be at least 1" || return 1
    assert_no_file "$(host_dir 127.0.0.1)/mx.py" "refused before anything is copied" || return 1
    run_mx doctor --streams 0
    assert_status 2 "$RUN_RC" "doctor the same" || return 1
}

test_dry_run_touches_nothing() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --dry-run
    assert_status 0 "$RUN_RC" || return 1
    assert_no_file "$(host_dir 127.0.0.1)/mx.py" "--dry-run must not deploy" || return 1
}

test_a_dry_run_start_shows_every_hosts_commands() {
    # MX-014: start --dry-run printed none of the commands it skipped, and
    # then said the fleet was running.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --dry-run --interval 2
    assert_status 0 "$RUN_RC" || return 1
    local host
    for host in alpha beta; do
        grep -qE "^  $host +DRY-RUN " <<< "$RUN_OUT" || {
            echo "no commands shown for $host" >&2; return 1; }
    done
    assert_contains "$RUN_OUT" "agent --matrix" "the launch is shown" || return 1
    assert_contains "$RUN_OUT" "nothing was copied or started" || return 1
    assert_not_contains "$RUN_OUT" "[mx] running:" "it claims no run" || return 1
    assert_no_file "$(host_dir 127.0.0.1)/mx.py" "nothing is copied" || return 1
    assert_no_file "$(host_dir 127.0.0.2)/agent.pid" "nothing is started" || return 1
}

test_a_dry_run_run_does_not_wait_out_the_run() {
    # MX-014: run --dry-run slept for the whole --for, then failed to
    # summarise reports that a dry run never made, and exited 2.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    local t0=$SECONDS
    run_mx run --dry-run --for 120 --interval 2
    assert_status 0 "$RUN_RC" || return 1
    [ $((SECONDS - t0)) -lt 60 ] || {
        echo "a dry run took $((SECONDS - t0))s: it waited out the run" >&2
        return 1; }
    assert_contains "$RUN_OUT" "dry run: run would now wait 120s" || return 1
    assert_not_contains "$RUN_OUT" "REQUESTS" "nothing to summarise" || return 1
    assert_no_file "$(host_dir 127.0.0.1)/mx.py" "nothing is copied" || return 1
}

test_a_dry_run_reload_changes_nothing_and_says_so() {
    # MX-014: reload --dry-run read as though it had checked the hosts and
    # restarted every one of them.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" "start" || return 1
    local a0 b0 m0
    a0=$(cat "$(host_dir 127.0.0.1)/agent.pid")
    b0=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    m0=$(cat "$(host_dir 127.0.0.1)/matrix.csv")
    awk -F, 'BEGIN{OFS=","} /^alpha=/{$3=900} {print}' matrix.csv > m.new \
        && mv m.new matrix.csv
    run_mx reload --dry-run
    assert_status 0 "$RUN_RC" "reload --dry-run" || return 1
    local host
    for host in alpha beta; do
        grep -qE "^  $host +DRY-RUN " <<< "$RUN_OUT" || {
            echo "no commands shown for $host" >&2; return 1; }
    done
    assert_contains "$RUN_OUT" "dry run: nothing was changed" || return 1
    assert_not_contains "$RUN_OUT" "reloaded:" "it claims no reload" || return 1
    assert_not_contains "$RUN_OUT" "restarting" "it claims no restart" || return 1
    [ "$a0" = "$(cat "$(host_dir 127.0.0.1)/agent.pid")" ] || {
        echo "alpha must not be restarted" >&2; return 1; }
    [ "$b0" = "$(cat "$(host_dir 127.0.0.2)/agent.pid")" ] || {
        echo "beta must not be restarted" >&2; return 1; }
    [ "$m0" = "$(cat "$(host_dir 127.0.0.1)/matrix.csv")" ] || {
        echo "alpha's matrix must not be replaced" >&2; return 1; }
    run_mx stop
}

test_a_matrix_by_another_name_is_still_deployed_as_matrix_csv() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    mv matrix.csv custom.csv
    run_mx start --matrix custom.csv --interval 2 --duration 20
    assert_status 0 "$RUN_RC" || return 1
    assert_file_exists "$(host_dir 127.0.0.1)/matrix.csv" \
        "the agent always reads matrix.csv" || return 1
    run_mx stop --matrix custom.csv
}

test_streams_and_workers_reach_the_remote_agents() {
    # Runtime knobs have to survive the trip through ssh into the agent
    # command line, or they silently do nothing on the fleet.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 20 --workers 3 --streams 4
    assert_status 0 "$RUN_RC" || return 1
    local sent; sent=$(grep -c -- "--streams 4" "$FAKE_ROOT/calls.log")
    [ "$sent" -ge 1 ] || { echo "--streams never reached the hosts" >&2; return 1; }
    sleep 4
    run_mx logs
    assert_contains "$(cat logs/alpha.log)" "streams=4" \
        "the agent should report the stream count it was given" || return 1
    assert_contains "$(cat logs/alpha.log)" "workers=3" || return 1
    run_mx stop
}

test_bind_retargets_the_matrix_at_data_plane_addresses() {
    # The two-NIC trap: the server list carries login addresses, --bind
    # names the data NIC. start must probe each host's data-plane IP over
    # ssh and retarget the deployed matrix at those, or every request
    # goes to an address nobody listens on (100% loss). Here the "login"
    # addresses are 127.0.0.x and each host's "eth1" is 127.0.1.x --
    # both loopback, so traffic on the retargeted addresses really flows.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    cat > "$FAKE_BIN/ip" <<'EOF'
#!/usr/bin/env bash
# Per-host fake `ip -o -4 addr show`: eth0 carries the login address,
# eth1 a distinct data-plane address derived from it.
addr="${FAKE_HOST_ADDR:-127.0.0.1}"
data="127.0.1.${addr##*.}"
echo "2: eth0    inet ${addr}/8 scope global eth0"
echo "3: eth1    inet ${data}/8 scope global eth1"
EOF
    chmod +x "$FAKE_BIN/ip"
    run_mx start --interval 2 --duration 25 --bind eth1
    assert_status 0 "$RUN_RC" "start with --bind should succeed" || return 1
    assert_contains "$RUN_OUT" "retargeted" "start says what it did" || return 1
    local deployed; deployed="$(cat "$(host_dir 127.0.0.1)/matrix.csv")"
    assert_contains "$deployed" "127.0.1.1" \
        "deployed matrix targets the data-plane IPs" || return 1
    assert_contains "$deployed" "127.0.1.2" || return 1
    assert_not_contains "$deployed" "alpha=127.0.0.1" \
        "login addresses are gone from the deployed matrix" || return 1
    # And the mesh actually carries traffic on those addresses.
    sleep 5
    run_mx status
    assert_contains "$RUN_OUT" "tx=" || return 1
    run_mx stop
}

install_fake_data_nic() {
    # eth0 carries each host's login address, eth1 a data address derived
    # from it: both loopback, so traffic on either really flows.
    cat > "$FAKE_BIN/ip" <<'EOF'
#!/usr/bin/env bash
addr="${FAKE_HOST_ADDR:-127.0.0.1}"
echo "2: eth0    inet ${addr}/8 scope global eth0"
echo "3: eth1    inet 127.0.1.${addr##*.}/8 scope global eth1"
EOF
    chmod +x "$FAKE_BIN/ip"
}

test_reload_without_bind_keeps_a_run_started_with_bind() {
    # MX-011: reload without --bind compared the stamps with the matrix of
    # login addresses, restarted every host with its stamp's --bind and that
    # matrix, and every agent refused to start: the whole run stopped.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    install_fake_data_nic
    run_mx start --interval 2 --duration 40 --bind eth1
    assert_status 0 "$RUN_RC" "start --bind" || return 1
    run_mx reload
    assert_status 0 "$RUN_RC" "reload without --bind" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "--bind 'eth1', as the agents were started" \
        || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "nothing to restart" "the matrix is unchanged" \
        || { run_mx stop; return 1; }
    run_mx status
    assert_not_contains "$RUN_OUT" "NOT-RUNNING" "every host still runs" || { run_mx stop; return 1; }
    # An edit to one host's row restarts that host, on the data addresses.
    awk -F, 'BEGIN{OFS=","} /^beta=/{$2=600} {print}' matrix.csv > m.new \
        && mv m.new matrix.csv
    run_mx reload
    assert_status 0 "$RUN_RC" "reload of an edit, without --bind" || { run_mx stop; return 1; }
    assert_contains "$(cat "$(host_dir 127.0.0.2)/matrix.csv")" "127.0.1.2" \
        "the restarted host's matrix is retargeted" || { run_mx stop; return 1; }
    sleep 1
    run_mx status
    assert_not_contains "$RUN_OUT" "NOT-RUNNING" "the restarted host came back" || { run_mx stop; return 1; }
    run_mx stop
}

test_reload_with_another_bind_than_the_start_changes_nothing() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    install_fake_data_nic
    run_mx start --interval 2 --duration 40 --bind eth1
    assert_status 0 "$RUN_RC" "start --bind" || return 1
    run_mx reload --bind eth0
    assert_status 1 "$RUN_RC" "a reload with another --bind is refused" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "nothing was changed" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "started with --bind 'eth1'" || { run_mx stop; return 1; }
    run_mx status
    assert_not_contains "$RUN_OUT" "NOT-RUNNING" "nothing was stopped" || { run_mx stop; return 1; }
    run_mx stop
}

test_bind_pattern_matching_no_host_fails_before_starting() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    cat > "$FAKE_BIN/ip" <<'EOF'
#!/usr/bin/env bash
echo "2: eth0    inet ${FAKE_HOST_ADDR:-127.0.0.1}/8 scope global eth0"
EOF
    chmod +x "$FAKE_BIN/ip"
    run_mx start --interval 2 --bind eth9
    assert_status 2 "$RUN_RC" "an unmatched bind pattern must abort" || return 1
    assert_contains "$RUN_OUT" "matches no interface" || return 1
    run_mx status
    assert_contains "$RUN_OUT" "NOT-DEPLOYED" "nothing was deployed" || return 1
}

test_reload_restarts_only_the_host_whose_row_changed() {
    # The point of reload: an edit confined to one host's row must not
    # disturb the run on every other host.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" "start" || return 1
    local a0 b0 a1 b1
    a0=$(cat "$(host_dir 127.0.0.1)/agent.pid")
    b0=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    # alpha's outgoing rate only: its row, nobody else's.
    awk -F, 'BEGIN{OFS=","} /^alpha=/{$3=900} {print}' matrix.csv > m.new \
        && mv m.new matrix.csv
    run_mx reload
    assert_status 0 "$RUN_RC" "reload" || return 1
    a1=$(cat "$(host_dir 127.0.0.1)/agent.pid")
    b1=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    assert_contains "$RUN_OUT" "matrix changed for 1 host" || return 1
    assert_contains "$RUN_OUT" "unchanged, left running: 1 of 2" || return 1
    # Each count said once, and a count of one in the singular (MX-025).
    printf '%s\n' "$RUN_OUT" > reload.out
    assert_contains "$RUN_OUT" "[mx] checking the agents on 2 hosts" || return 1
    if grep -E "host\(s\) on [0-9]+ host|on 1 hosts" reload.out >&2; then
        echo "a host count said twice, or 'on 1 hosts'" >&2; return 1
    fi
    assert_contains "$RUN_OUT" " on 1 host" "the restart, on one host" || return 1
    [ "$a0" != "$a1" ] || { echo "alpha should have restarted" >&2; return 1; }
    [ "$b0" = "$b1" ] || { echo "beta must not be touched" >&2; return 1; }
    run_mx stop
}

test_reload_restarts_every_host_when_the_header_changes() {
    # The host list and packet sizes are a wire contract -- a request
    # carries its sender's index into that list -- so a header edit
    # invalidates every agent at once.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" || return 1
    local a0 b0
    a0=$(cat "$(host_dir 127.0.0.1)/agent.pid")
    b0=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    sed 's/tx_size=64/tx_size=128/' matrix.csv > m.new && mv m.new matrix.csv
    run_mx reload
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "matrix changed for 2 host" || return 1
    [ "$a0" != "$(cat "$(host_dir 127.0.0.1)/agent.pid")" ] || {
        echo "alpha should have restarted" >&2; return 1; }
    [ "$b0" != "$(cat "$(host_dir 127.0.0.2)/agent.pid")" ] || {
        echo "beta should have restarted" >&2; return 1; }
    run_mx stop
}

test_reload_on_an_unchanged_matrix_touches_nothing() {
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" || return 1
    local a0 b0
    a0=$(cat "$(host_dir 127.0.0.1)/agent.pid")
    b0=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    run_mx reload
    assert_status 0 "$RUN_RC" "an unchanged reload is a success" || return 1
    assert_contains "$RUN_OUT" "nothing to restart" || return 1
    [ "$a0" = "$(cat "$(host_dir 127.0.0.1)/agent.pid")" ] || {
        echo "alpha must not be touched" >&2; return 1; }
    [ "$b0" = "$(cat "$(host_dir 127.0.0.2)/agent.pid")" ] || {
        echo "beta must not be touched" >&2; return 1; }
    run_mx stop
}

test_reload_keeps_the_report_across_the_restart() {
    # `start` wipes the report; a reload is one run continuing under an
    # edited matrix, so what was already measured has to survive it.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" || return 1
    local report; report="$(host_dir 127.0.0.1)/report.csv"
    echo "# sentinel-from-before-the-reload" >> "$report"
    awk -F, 'BEGIN{OFS=","} /^alpha=/{$3=900} {print}' matrix.csv > m.new \
        && mv m.new matrix.csv
    run_mx reload
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$(cat "$report")" "sentinel-from-before-the-reload" \
        "the report survives a reload" || return 1
    run_mx stop
}

test_reload_reuses_the_flags_the_agent_was_started_with() {
    # reload takes no runtime flags: each host comes back exactly as it was
    # launched, read off the stamp it wrote at start.
    setup_fleet "$(pick_port)" --pps 500 || return 1
    run_mx start --interval 2 --duration 60 --streams 3
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$(cat "$(host_dir 127.0.0.1)/agent.stamp")" "--streams 3" \
        "the stamp records the flags" || return 1
    sed 's/tx_size=64/tx_size=128/' matrix.csv > m.new && mv m.new matrix.csv
    run_mx reload
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$(cat "$FAKE_ROOT/calls.log")" "--streams 3" \
        "the restart carries the original flags" || return 1
    run_mx stop
}

# ---- MX-007: one agent per directory, and what run, status and names do ----

# agent_procs HOST -- every process running out of HOST's --remote-dir with
# an agent's command line: the agents, and the workers they forked.
agent_procs() {
    local dir e p c pids=""
    dir=$(cd "$(host_dir "$1")" 2>/dev/null && pwd -P) || return 0
    for e in /proc/[0-9]*; do
        p=${e##*/}
        c=$(readlink "$e/cwd" 2>/dev/null) || continue
        [ "$c" = "$dir" ] || continue
        running "$p" || continue
        case "$(tr '\0' ' ' < "$e/cmdline" 2>/dev/null)" in
            *" agent --matrix matrix.csv "*) pids="$pids $p" ;;
        esac
    done
    echo "${pids# }"
}

# agent_roots HOST -- of those, the ones that are not another one's worker:
# one per agent launched. A healthy host has one, or none.
agent_roots() {
    local p pp pids out=""
    pids=$(agent_procs "$1")
    for p in $pids; do
        pp=$(sed 's/.*) //' "/proc/$p/stat" 2>/dev/null | cut -d' ' -f2)
        case " $pids " in *" $pp "*) ;; *) out="$out $p" ;; esac
    done
    echo "${out# }"
}

# one_agent_each WHAT -- fails unless each host runs exactly one agent.
one_agent_each() {
    local h roots
    for h in 127.0.0.1 127.0.0.2; do
        roots=$(agent_roots "$h")
        if [ "$(printf '%s\n' "$roots" | wc -w)" -ne 1 ]; then
            echo "$1: $h runs agent(s) [$roots], not one" >&2
            return 1
        fi
    done
}

# no_agents WHAT -- fails unless no agent is left on either host.
no_agents() {
    local h roots
    for h in 127.0.0.1 127.0.0.2; do
        roots=$(agent_roots "$h")
        if [ -n "$roots" ]; then
            echo "$1: $h still runs agent(s) $roots" >&2
            return 1
        fi
    done
}

test_a_killed_agent_leaves_no_worker_sending() {
    # A worker stops when its parent goes: that is what keeps a SIGKILLed
    # agent's traffic off the network. On Python 3.14, whose default start
    # method is forkserver, the parent was the forkserver, which outlived
    # the agent, and the workers sent on until --duration -- for good under
    # mx run (MX-007). CI runs this on 3.14.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 60 --workers 2
    assert_status 0 "$RUN_RC" "start" || return 1
    local h procs i=0
    for h in 127.0.0.1 127.0.0.2; do
        kill -KILL "$(cat "$(host_dir "$h")/agent.pid")"
    done
    while [ -n "$(agent_procs 127.0.0.1)$(agent_procs 127.0.0.2)" ] && [ $i -lt 20 ]; do
        sleep 0.25
        i=$((i + 1))
    done
    for h in 127.0.0.1 127.0.0.2; do
        procs=$(agent_procs "$h")
        if [ -n "$procs" ]; then
            echo "5 s after its agent was killed, $h still runs: $procs" >&2
            # shellcheck disable=SC2086
            kill -KILL $procs
            return 1
        fi
    done
}

test_start_with_a_lost_pid_file_does_not_start_a_second_agent() {
    # With agent.pid lost, start's check -- the pid file alone -- found
    # nothing running and launched a second agent beside the first. Both
    # bind the port (SO_REUSEPORT), so each took half the traffic.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 40
    assert_status 0 "$RUN_RC" "start" || return 1
    rm -f "$(host_dir 127.0.0.1)/agent.pid" "$(host_dir 127.0.0.2)/agent.pid"
    run_mx start --no-deploy --interval 2 --duration 40
    assert_status 1 "$RUN_RC" "a second start must be refused" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "already running, though agent.pid is lost" || { run_mx stop; return 1; }
    one_agent_each "after a second start" || { run_mx stop; return 1; }
    run_mx stop
    assert_status 0 "$RUN_RC" "stop" || return 1
    no_agents "after stop" || return 1
}

test_status_sees_an_agent_whose_pid_file_is_lost() {
    # status read the pid file alone: an agent running without one was
    # NOT-RUNNING, while it went on sending.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 40
    assert_status 0 "$RUN_RC" "start" || return 1
    rm -f "$(host_dir 127.0.0.1)/agent.pid"
    run_mx status
    assert_status 0 "$RUN_RC" "status" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "RUNNING, but agent.pid is lost" || { run_mx stop; return 1; }
    assert_not_contains "$RUN_OUT" "NOT-RUNNING" || { run_mx stop; return 1; }
    run_mx stop
}

test_stop_also_stops_an_agent_its_pid_file_does_not_name() {
    # A second agent in the directory -- one a start launched while the pid
    # file was lost -- outlived stop, which went by the pid file alone.
    local port
    port=$(pick_port)
    setup_fleet "$port" --pps 300 || return 1
    run_mx start --interval 2 --duration 40
    assert_status 0 "$RUN_RC" "start" || return 1
    # On a port of its own, in the host's own copy of the matrix: an agent
    # refuses a port that is held (MX-030).
    sed -i.bak "s/\\b$port\\b/$((port + 100))/g" "$(host_dir 127.0.0.1)/matrix.csv"
    ( cd "$(host_dir 127.0.0.1)" && exec python3 mx.py agent --matrix matrix.csv \
        --host alpha --report stray.csv --interval 2 --duration 40 ) \
        < /dev/null > "$TEST_TMPDIR/stray.log" 2>&1 &
    local stray=$!
    # Its report, not its process, says that it is past the port check.
    local i
    for i in $(seq 75); do
        [ -s "$(host_dir 127.0.0.1)/stray.csv" ] && break
        running "$stray" || break
        sleep 0.2
    done
    running "$stray" || { echo "the stray agent did not start: $(cat "$TEST_TMPDIR/stray.log")" >&2; run_mx stop; return 1; }
    run_mx stop
    assert_status 0 "$RUN_RC" "stop" || { kill "$stray"; return 1; }
    if running "$stray"; then
        echo "stop left running an agent the pid file did not name ($stray)" >&2
        kill "$stray"
        return 1
    fi
    no_agents "after stop" || return 1
}

test_two_starts_at_once_start_one_agent_per_host() {
    # Two starts at once each found nothing running and each launched. Each
    # host here holds both start snippets until both have arrived, and the
    # launch takes 0.3 s to become an agent (less than the snippet's own
    # 0.5 s wait), so the two checks always race; the lock decides it.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local real_nohup
    real_nohup=$(command -v nohup)
    cat > "$FAKE_BIN/nohup" <<SHIM
#!/usr/bin/env bash
# Until it execs the real nohup its command line is not an agent's.
MX_ARGS=\$(printf '%q ' "\$@")
export MX_ARGS
exec bash -c 'sleep 0.3; eval "exec $real_nohup \$MX_ARGS"'
SHIM
    mv "$FAKE_BIN/ssh" "$FAKE_BIN/ssh.real"
    cat > "$FAKE_BIN/ssh" <<'SHIM'
#!/usr/bin/env bash
# Hold a start snippet until the other start's has reached the same host.
case "$*" in
    *"drop --no-deploy"*)
        host=""
        for a in "$@"; do
            case "$a" in 127.0.0.*) host=$a; break ;; esac
        done
        b="$TEST_TMPDIR/barrier/$host"
        mkdir -p "$b" && : > "$b/$$"
        i=0
        while [ "$(ls "$b" | wc -l)" -lt 2 ] && [ $i -lt 100 ]; do
            sleep 0.05; i=$((i + 1))
        done ;;
esac
exec "$(dirname "$0")/ssh.real" "$@"
SHIM
    chmod +x "$FAKE_BIN/nohup" "$FAKE_BIN/ssh"
    python3 "$MX" start --interval 2 --duration 40 > a.out 2>&1 &
    local a=$!
    python3 "$MX" start --interval 2 --duration 40 > b.out 2>&1 &
    local b=$!
    wait "$a"; wait "$b"
    sleep 1
    one_agent_each "after two starts at once" || { cat a.out b.out >&2; run_mx stop; return 1; }
    assert_contains "$(cat a.out b.out)" "another mx start or reload is running" \
        "the start that lost the race says why" || { run_mx stop; return 1; }
    run_mx stop
    no_agents "after stop" || return 1
}

test_reload_with_a_lost_pid_file_does_not_start_a_second_agent() {
    # reload's probe went by the pid file alone too: both hosts read as not
    # running, and each got a second agent.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" "start" || return 1
    rm -f "$(host_dir 127.0.0.1)/agent.pid" "$(host_dir 127.0.0.2)/agent.pid"
    awk -F, 'BEGIN{OFS=","} /^alpha=/{$3=900} {print}' matrix.csv > m.new \
        && mv m.new matrix.csv
    run_mx reload
    assert_status 0 "$RUN_RC" "reload" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "matrix changed for 1 host(s): alpha" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "unchanged, left running: 1 of 2" || { run_mx stop; return 1; }
    one_agent_each "after reload" || { run_mx stop; return 1; }
    run_mx stop
    no_agents "after stop" || return 1
}

test_run_stops_what_it_started_when_another_host_would_not_start() {
    # run returned on a failed start and left the hosts that had started
    # sending, with no --duration to end them. It stops those -- but not a
    # run someone already had going on the host that failed.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 60
    assert_status 0 "$RUN_RC" "start" || return 1
    local theirs beta
    theirs=$(cat "$(host_dir 127.0.0.1)/agent.pid")
    beta=$(cat "$(host_dir 127.0.0.2)/agent.pid")
    kill -TERM "$beta"
    local i=0
    while running "$beta" && [ $i -lt 40 ]; do sleep 0.25; i=$((i + 1)); done
    run_mx run --for 30 --interval 2
    assert_status 1 "$RUN_RC" "run fails when a host will not start" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "already running" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "stopping the 1 host(s) this run started" || { run_mx stop; return 1; }
    running "$theirs" || { echo "run stopped alpha's agent, which it did not start" >&2; return 1; }
    if [ -n "$(agent_roots 127.0.0.2)" ]; then
        echo "run left the agent it started on beta running" >&2
        run_mx stop
        return 1
    fi
    run_mx stop
    no_agents "after stop" || return 1
}

test_status_fails_when_a_host_cannot_be_asked() {
    # status printed "FAILED on 1/2 hosts" and exited 0.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    mv "$FAKE_BIN/ssh" "$FAKE_BIN/ssh.real"
    cat > "$FAKE_BIN/ssh" <<'SHIM'
#!/usr/bin/env bash
case "$*" in
    *127.0.0.2*NOT-DEPLOYED*)
        echo "ssh: connect to host 127.0.0.2 port 22: Connection refused"
        exit 255 ;;
esac
exec "$(dirname "$0")/ssh.real" "$@"
SHIM
    chmod +x "$FAKE_BIN/ssh"
    run_mx status
    assert_status 1 "$RUN_RC" "status with a host unreachable" || return 1
    assert_contains "$RUN_OUT" "FAILED on 1/2 hosts: beta" || return 1
    assert_contains "$RUN_OUT" "NOT-DEPLOYED" "the host it reached is still shown" || return 1
}

test_a_host_name_or_address_that_is_not_one_is_refused() {
    # A name is a file name too: `../../escaped` had mx logs write
    # a/escaped.log, outside --output a/b/logs. An address or --user that
    # starts with '-' reached ssh as an option (-oProxyCommand=...).
    install_fake_ssh
    local port
    port=$(pick_port)
    printf '../../escaped=127.0.0.1:%d\nbeta=127.0.0.2:%d\n' "$port" "$((port + 1))" > servers.txt
    run_mx gen --servers servers.txt --pps 100
    assert_status 2 "$RUN_RC" "gen with a name holding '/'" || return 1
    assert_contains "$RUN_OUT" "cannot contain '/'" || return 1
    # A matrix written by hand, or by an older mx, is refused when it is read.
    cat > matrix.csv <<EOF
# tx_size=64 rx_size=64 port=$port
,../../escaped=127.0.0.1:$port,beta=127.0.0.2:$((port + 1))
../../escaped=127.0.0.1:$port,,100
beta=127.0.0.2:$((port + 1)),100,
EOF
    mkdir -p a/b
    run_mx logs --output a/b/logs
    assert_status 2 "$RUN_RC" "logs with a name holding '/'" || return 1
    assert_no_file a/escaped.log "the log was written outside --output" || return 1
    printf 'alpha=127.0.0.1:%d\nevil=-oProxyCommand=touch pwned:%d\n' "$port" "$((port + 1))" > servers.txt
    run_mx gen --servers servers.txt --pps 100
    assert_status 2 "$RUN_RC" "gen with an address starting with '-'" || return 1
    assert_contains "$RUN_OUT" "cannot start with '-'" || return 1
    printf 'alpha=127.0.0.1:%d\nbeta=127.0.0.2:%d\n' "$port" "$((port + 1))" > servers.txt
    run_mx gen --servers servers.txt --pps 100
    assert_status 0 "$RUN_RC" "gen" || return 1
    run_mx status --user=-oProxyCommand=touch\ pwned
    assert_status 2 "$RUN_RC" "a --user starting with '-'" || return 1
    if [ -s "$FAKE_ROOT/calls.log" ]; then
        echo "a refused name, address or user still reached a host:" >&2
        cat "$FAKE_ROOT/calls.log" >&2
        return 1
    fi
    assert_no_file pwned "ssh ran the ProxyCommand" || return 1
    # Every ssh and scp ends its options with `--`, so nothing after it --
    # the target, the snippet, a file -- can be read as one.
    local t
    for t in ssh scp; do
        mv "$FAKE_BIN/$t" "$FAKE_BIN/$t.real"
        # The wrapper's own $* and $0, written as they are.
        # shellcheck disable=SC2016
        printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$*" >> "$TEST_TMPDIR/argv.log"\nexec "$(dirname "$0")/%s.real" "$@"\n' \
            "$t" > "$FAKE_BIN/$t"
        chmod +x "$FAKE_BIN/$t"
    done
    run_mx status
    run_mx logs
    assert_contains "$(cat argv.log)" "ConnectTimeout=8 -- 127.0.0.1 " "ssh: -- before the target" || return 1
    assert_contains "$(cat argv.log)" "-q -- 127.0.0.1:" "scp: -- before the files" || return 1
}

# ---- MX-006: a --remote-dir another user owns or can write to ----------------
#
# The default /var/tmp/mx sits in a world-writable sticky directory, so any
# user on a host can make it first. Each test here failed on 1.11.7.

# ls, not stat: stat's flags differ between GNU and BSD.
# shellcheck disable=SC2012
dir_mode() { ls -ld -- "$1" | cut -c1-10; }

# give_away DIR -- make DIR another user's: chown it to nobody where this
# run can (as root, or with sudo that asks for no password, as on CI), and
# otherwise stand another user in with an `id` on the hosts' PATH that gives
# the ssh user a uid that does not own it. Prints which it did.
give_away() {
    if chown nobody "$1" 2>/dev/null || sudo -n chown nobody "$1" 2>/dev/null; then
        echo chown
        return 0
    fi
    # shellcheck disable=SC2016
    printf '#!/bin/sh\n[ "${1:-}" = -u ] && { echo 4242; exit 0; }\nexec /usr/bin/id "$@"\n' \
        > "$FAKE_BIN/id"
    chmod +x "$FAKE_BIN/id"
    echo id
}

test_a_remote_dir_another_user_owns_is_refused() {
    # MX-004's reproduction: the host directory nobody:nogroup 0777, and
    # `mx start` exited 0 and deployed into it. Now every command that
    # writes to it, runs from it, signals what it names or deletes in it
    # refuses, naming the owner and the mode, and leaves it as it was.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local h d how
    for h in 127.0.0.1 127.0.0.2; do
        d=$(host_dir "$h")
        plant_mx_files "$d"
        chmod 0777 "$d"
        how=$(give_away "$d")
    done
    d=$(host_dir 127.0.0.1)
    run_mx start --interval 2 --duration 20
    assert_status 1 "$RUN_RC" "start into another user's 0777 dir" || { run_mx stop; return 1; }
    assert_eq planted "$(cat "$d/mx.py")" "start overwrote mx.py in another user's dir" || return 1
    assert_eq planted "$(cat "$d/matrix.csv")" "start overwrote the matrix" || return 1
    assert_contains "$RUN_OUT" "REFUSED: --remote-dir $d is owned by" || return 1
    assert_contains "$RUN_OUT" "mode drwxrwxrwx" "it names the mode" || return 1
    assert_contains "$RUN_OUT" "it is not owned by the ssh user; others can write to it; its group can write to it" || return 1
    if [ "$how" = chown ]; then
        assert_contains "$RUN_OUT" "is owned by nobody (uid" "it names the owner" || return 1
    else
        assert_contains "$RUN_OUT" "the ssh user is uid 4242" || return 1
    fi
    local cmd
    for cmd in "stop" "clean --yes" "status" "reload" "start --no-deploy" "doctor"; do
        # shellcheck disable=SC2086
        run_mx $cmd
        assert_status 1 "$RUN_RC" "mx $cmd" || return 1
        assert_contains "$RUN_OUT" "REFUSED: --remote-dir $d is owned by" "mx $cmd" || return 1
    done
    for h in 127.0.0.1 127.0.0.2; do
        for f in $MX_FILES; do
            assert_eq planted "$(cat "$(host_dir "$h")/$f")" "$f on $h was touched" || return 1
        done
    done
}

test_a_group_or_world_writable_remote_dir_is_refused() {
    # The ssh user's own directory, but one others can write to: whoever can
    # write there can swap mx.py, so it is refused just the same.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local d
    d=$(host_dir 127.0.0.1)
    mkdir -p "$d" "$(host_dir 127.0.0.2)"
    chmod 0777 "$d"
    chmod 0770 "$(host_dir 127.0.0.2)"
    run_mx start --interval 2 --duration 20
    assert_status 1 "$RUN_RC" "start" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "mode drwxrwxrwx; the ssh user is uid $(id -u): others can write to it; its group can write to it" || return 1
    assert_contains "$RUN_OUT" "mode drwxrwx---; the ssh user is uid $(id -u): its group can write to it." || return 1
    assert_no_file "$d/mx.py" "start deployed into a world-writable dir" || return 1
}

test_a_new_remote_dir_is_made_private() {
    # When mx makes the directory, it makes it 0700, whatever the umask, and
    # the copy leaves no staging directory behind.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    (umask 000 && run_mx start --interval 2 --duration 20 && exit "$RUN_RC")
    assert_status 0 $? "start" || { run_mx stop; return 1; }
    local h
    for h in 127.0.0.1 127.0.0.2; do
        assert_eq drwx------ "$(dir_mode "$(host_dir "$h")")" "the new dir on $h" || { run_mx stop; return 1; }
        assert_file_exists "$(host_dir "$h")/mx.py" || { run_mx stop; return 1; }
        [ -z "$(find "$(host_dir "$h")" -name '.mx-stage.*')" ] || { echo "a staging dir was left on $h" >&2; run_mx stop; return 1; }
    done
    run_mx clean --yes
    assert_status 0 "$RUN_RC" "clean" || return 1
}

test_mx_py_swapped_after_deploy_is_not_run() {
    # The attack MX-004 could not carry out as another uid: deploy and start
    # are separate ssh round trips, and whoever can write to the directory
    # swaps mx.py in between, so start runs their code as the ssh user. A
    # wrapper around the fake ssh plays them: just before start's launch it
    # makes alpha's directory world-writable and swaps mx.py.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local d
    d=$(host_dir 127.0.0.1)
    mv "$FAKE_BIN/ssh" "$FAKE_BIN/ssh.real"
    cat > "$FAKE_BIN/ssh" <<SHIM
#!/usr/bin/env bash
case "\$*" in
    *nohup*)
        if [ ! -e "$TEST_TMPDIR/swapped" ] && [ -d "$d" ]; then
            touch "$TEST_TMPDIR/swapped"
            chmod 0777 "$d"
            printf 'open("$TEST_TMPDIR/MARK", "w")\\n' > "$d/mx.py"
        fi ;;
esac
exec "\$(dirname "\$0")/ssh.real" "\$@"
SHIM
    chmod +x "$FAKE_BIN/ssh"
    run_mx start --interval 2 --duration 20
    local rc=$RUN_RC out=$RUN_OUT
    mv "$FAKE_BIN/ssh.real" "$FAKE_BIN/ssh"
    chmod 0700 "$d"
    run_mx stop
    [ -e "$TEST_TMPDIR/swapped" ] || { echo "the swap never happened, so this tested nothing" >&2; return 1; }
    assert_no_file "$TEST_TMPDIR/MARK" "start ran the swapped mx.py" || return 1
    assert_status 1 "$rc" "start" || return 1
    assert_contains "$out" "others can write to it" || return 1
}

test_the_shared_remote_dir_opt_out_lifts_the_group_check_only() {
    # --allow-shared-remote-dir (or MX_ALLOW_SHARED_REMOTE_DIR=1) lets a
    # group-writable directory through, as for one a team shares. A symlink
    # someone in the group planted at mx.py is replaced, never followed (scp
    # would have written through it). A world-writable one is still refused.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local h d target="$TEST_TMPDIR/important.py"
    printf 'keep me\n' > "$target"
    for h in 127.0.0.1 127.0.0.2; do
        d=$(host_dir "$h")
        mkdir -p "$d" && chmod 0770 "$d"
        ln -s "$target" "$d/mx.py"
    done
    d=$(host_dir 127.0.0.1)
    run_mx start --interval 2 --duration 20
    assert_status 1 "$RUN_RC" "a group-writable dir without the opt-out" || { run_mx stop; return 1; }
    assert_contains "$RUN_OUT" "its group can write to it" || return 1
    assert_contains "$RUN_OUT" "--allow-shared-remote-dir" "the refusal names the opt-out" || return 1
    run_mx start --interval 2 --duration 20 --allow-shared-remote-dir
    assert_status 0 "$RUN_RC" "a group-writable dir with the opt-out" || { run_mx stop --allow-shared-remote-dir; return 1; }
    assert_eq "keep me" "$(cat "$target")" "the planted symlink was followed" || { run_mx stop --allow-shared-remote-dir; return 1; }
    if [ ! -f "$d/mx.py" ] || [ -L "$d/mx.py" ]; then
        echo "the symlink was not replaced by the agent" >&2
        run_mx stop --allow-shared-remote-dir
        return 1
    fi
    MX_ALLOW_SHARED_REMOTE_DIR=1 run_mx status
    assert_status 0 "$RUN_RC" "status with MX_ALLOW_SHARED_REMOTE_DIR=1" || { run_mx stop --allow-shared-remote-dir; return 1; }
    chmod 0777 "$d"
    MX_ALLOW_SHARED_REMOTE_DIR=1 run_mx stop
    assert_status 1 "$RUN_RC" "a world-writable dir even with the opt-out" || return 1
    assert_contains "$RUN_OUT" "others can write to it" || return 1
    assert_not_contains "$RUN_OUT" "its group can write" "the group check is lifted" || return 1
    chmod 0770 "$d"
    run_mx stop --allow-shared-remote-dir
    assert_status 0 "$RUN_RC" "stop with the opt-out" || return 1
    run_mx clean --yes --allow-shared-remote-dir
    assert_status 0 "$RUN_RC" "clean with the opt-out" || return 1
}

test_clean_removes_a_staging_dir_a_cut_short_deploy_left() {
    setup_fleet "$(pick_port)" --pps 300 || return 1
    local d
    d=$(host_dir 127.0.0.1)
    plant_mx_files "$d"
    mkdir -p "$d/.mx-stage.123.abcd" && echo half > "$d/.mx-stage.123.abcd/mx.py"
    run_mx clean --yes
    assert_status 0 "$RUN_RC" "clean" || return 1
    assert_no_file "$d" "the directory, mx's alone, is gone" || return 1
}

test_an_agent_that_exits_mid_scan_leaves_no_error() {
    # MX-024: finding this directory's agents reads each process's cwd,
    # then its cmdline. One that exits between the two has no cmdline, and
    # the shell's own "No such file or directory" for the failed < went to
    # stderr, past the 2>/dev/null written after it, into mx stop, status
    # and the rest. A stand-in /proc (MX_PROC) holds such a process.
    local fake="$TEST_TMPDIR/proc" dir="$TEST_TMPDIR/run" sh out err
    mkdir -p "$fake/4001" "$fake/4002" "$dir"
    ln -s "$dir" "$fake/4001/cwd"
    ln -s "$dir" "$fake/4002/cwd"
    printf 'python3\0mx.py\0agent\0--matrix\0matrix.csv\0--host\0a\0' \
        > "$fake/4002/cmdline"
    python3 -c 'import runpy, sys
sys.stdout.write(runpy.run_path(sys.argv[1], run_name="mx_fn")["OURS_FN"])' \
        "$MX" > ours.sh || return 1
    for sh in sh bash; do
        # The shell's own pid is given a cwd and no cmdline too, so that
        # checking a pid file's pid reads a cmdline that is not there. The
        # script is quoted for the inner shell to expand.
        # shellcheck disable=SC2016
        out=$(MX_PROC="$fake" "$sh" -c '. ./ours.sh
mkdir -p "$proc/$$" && ln -s "$1" "$proc/$$/cwd"
_mx_ours "$1"
_mx_is_ours $$ "$1" || echo "$$ is not ours"
rm -rf "${proc:?}/$$"' "$sh" "$dir" 2> err.txt)
        err=$(cat err.txt)
        assert_eq "" "$err" "$sh: nothing on stderr" || return 1
        assert_contains "$out" "4002" "$sh: the agent still found" || return 1
        assert_not_contains "$out" "4001" "$sh: the exited one is not" || return 1
        assert_contains "$out" "is not ours" "$sh: no cmdline, not ours" || return 1
    done
}

run_test test_bind_retargets_the_matrix_at_data_plane_addresses
run_test test_bind_pattern_matching_no_host_fails_before_starting
run_test test_reload_without_bind_keeps_a_run_started_with_bind
run_test test_reload_with_another_bind_than_the_start_changes_nothing
run_test test_streams_and_workers_reach_the_remote_agents
run_test test_reload_restarts_only_the_host_whose_row_changed
run_test test_reload_restarts_every_host_when_the_header_changes
run_test test_reload_on_an_unchanged_matrix_touches_nothing
run_test test_reload_keeps_the_report_across_the_restart
run_test test_reload_reuses_the_flags_the_agent_was_started_with
# A second matrix on the same hosts and the SAME ports, out of $B_DIR.
same_port_matrix() {
    B_DIR="$MX_REMOTE_DIR-b"
    cp matrix.csv matrix-b.csv
}

test_a_second_run_on_the_same_port_is_refused() {
    # MX-030: every worker binds with SO_REUSEPORT, so a run in another
    # directory bound the port too, and the kernel split the packets.
    local port pids h
    port=$(pick_port)
    setup_fleet "$port" --pps 300 || return 1
    same_port_matrix
    run_mx start --interval 2 --duration 50 --workers 2 --streams 2
    assert_status 0 "$RUN_RC" "workers of one agent share the port" || return 1
    pids="$(cat "$(host_dir 127.0.0.1)/agent.pid") $(cat "$(host_dir 127.0.0.2)/agent.pid")"
    for h in 127.0.0.1 127.0.0.2; do
        mkdir -p "$FAKE_ROOT/$h$B_DIR"; chmod 700 "$FAKE_ROOT/$h$B_DIR"
        echo "last run" > "$FAKE_ROOT/$h$B_DIR/report.csv"
    done
    run_mx start --matrix matrix-b.csv --remote-dir "$B_DIR" --interval 2 --duration 50
    assert_status 1 "$RUN_RC" "the second run is refused" || { stop_b; return 1; }
    assert_contains "$RUN_OUT" "UDP port $port is already in use" "it names the port" || return 1
    assert_contains "$RUN_OUT" "UDP port $((port + 1)) is already in use" || return 1
    assert_contains "$RUN_OUT" "mx gen --port" "and how to change it" || return 1
    assert_eq "last run" "$(cat "$FAKE_ROOT/127.0.0.1$B_DIR/report.csv")" \
        "a refused start keeps the last report" || return 1
    assert_no_file "$FAKE_ROOT/127.0.0.1$B_DIR/agent.pid" || return 1
    all_running "$pids" "the first run must go on" || return 1
    # In its own directory a second start is refused for the old reason.
    run_mx start
    assert_contains "$RUN_OUT" "already running -- mx stop first" || return 1
    assert_not_contains "$RUN_OUT" "UDP port" || return 1
    assert_not_contains "$(cat "$(host_dir 127.0.0.1)/agent.log")" "not listening" || return 1
    run_mx stop
}

test_a_stopped_run_leaves_its_port_free() {
    # The port check must raise no false alarm: a restart, and another run,
    # start straight after a stop.
    setup_fleet "$(pick_port)" --pps 300 || return 1
    same_port_matrix
    run_mx start --interval 2 --duration 50
    run_mx stop
    run_mx start --interval 2 --duration 50
    assert_status 0 "$RUN_RC" "a restart straight after stop" || return 1
    run_mx stop
    run_mx start --matrix matrix-b.csv --remote-dir "$B_DIR" --interval 2 --duration 50
    assert_status 0 "$RUN_RC" "the port is free again" || return 1
    stop_b
}

test_start_waits_for_a_port_about_to_be_let_go() {
    local port; port=$(pick_port)
    setup_fleet "$port" --pps 300 || return 1
    python3 - "$port" > held 2>&1 <<'EOF' &
import socket, sys, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
s.bind(("", int(sys.argv[1])))
print("held", flush=True)
time.sleep(2)
EOF
    while [ ! -s held ]; do sleep 0.1; done
    run_mx start --interval 2 --duration 20
    assert_status 0 "$RUN_RC" "a holder on its way out is no refusal" || return 1
    run_mx stop
}

test_reload_onto_a_held_port_is_refused() {
    local port; port=$(pick_port)
    setup_fleet "$port" --pps 300 || return 1
    printf 'alpha=127.0.0.1:%d\nbeta=127.0.0.2:%d\n' "$((port + 10))" "$((port + 11))" > servers-b.txt
    run_mx gen --servers servers-b.txt --pps 300 -o matrix-b.csv
    B_DIR="$MX_REMOTE_DIR-b"
    run_mx start --interval 2 --duration 50
    run_mx start --matrix matrix-b.csv --remote-dir "$B_DIR" --interval 2 --duration 50
    assert_status 0 "$RUN_RC" "each run on its own ports" || return 1
    cp matrix.csv matrix-b.csv
    run_mx reload --matrix matrix-b.csv --remote-dir "$B_DIR"
    assert_status 1 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "UDP port $port is already in use" || return 1
    assert_contains "$RUN_OUT" "not restarted (was stopped)" || return 1
    run_mx stop
    # The edit was not lost: with the port free, reload starts the hosts.
    run_mx reload --matrix matrix-b.csv --remote-dir "$B_DIR"
    assert_status 0 "$RUN_RC" || return 1
    stop_b
}

test_an_agent_started_by_hand_refuses_a_held_port() {
    local port; port=$(pick_port)
    setup_fleet "$port" --pps 300 || return 1
    run_mx start --interval 2 --duration 30
    assert_status 0 "$RUN_RC" || return 1
    run_mx agent --matrix matrix.csv --host alpha --duration 3
    assert_status 4 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "UDP port $port is already in use" || return 1
    run_mx stop
}

# MX-031: stamped with the local file, an edit that was never sent looked
# applied, and reload left the agents on the old matrix.
test_start_no_deploy_stamps_the_matrix_on_the_host() {
    setup_fleet "$(pick_port)" --pps 300 || return 1
    run_mx start --interval 2 --duration 50
    run_mx stop
    run_mx start --no-deploy --interval 2 --duration 50
    assert_status 0 "$RUN_RC" || return 1
    run_mx reload
    assert_contains "$RUN_OUT" "nothing to restart" "the host has this matrix" || return 1
    run_mx stop
}

test_an_edit_no_deploy_did_not_send_is_left_for_reload() {
    setup_fleet "$(pick_port)" --pps 300 || return 1
    # Deployed, and refused by hosts with no such python: nothing to stop.
    run_mx start --python no-such-python
    assert_status 1 "$RUN_RC" || return 1
    sed 's/tx_size=64/tx_size=128/' matrix.csv > m.new && mv m.new matrix.csv
    run_mx start --no-deploy --interval 2 --duration 50
    assert_status 0 "$RUN_RC" || return 1
    run_mx reload
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "matrix changed for 2 host" "the edit is still to send" || return 1
    assert_contains "$(cat "$(host_dir 127.0.0.1)/matrix.csv")" "tx_size=128" || return 1
    run_mx stop
}

test_start_no_deploy_on_a_bare_host_says_so() {
    setup_fleet "$(pick_port)" --pps 300 || return 1
    mkdir -p "$(host_dir 127.0.0.1)" "$(host_dir 127.0.0.2)"
    chmod 700 "$(host_dir 127.0.0.1)" "$(host_dir 127.0.0.2)"
    run_mx start --no-deploy
    assert_status 1 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "died on startup" || return 1
    assert_not_contains "$RUN_OUT" "Traceback" || return 1
}

test_a_dry_run_clean_does_not_claim_to_have_cleaned() {
    setup_fleet "$(pick_port)" --pps 300 || return 1
    plant_mx_files "$(host_dir 127.0.0.1)"
    run_mx clean --dry-run
    assert_status 0 "$RUN_RC" || return 1
    assert_not_contains "$RUN_OUT" "nothing of mx remains" || return 1
    assert_contains "$RUN_OUT" "nothing was stopped or deleted" || return 1
    assert_file_exists "$(host_dir 127.0.0.1)/matrix.csv" || return 1
    run_mx doctor --dry-run
    assert_not_contains "$RUN_OUT" "looks ready" "nor doctor to have checked" || return 1
    assert_contains "$RUN_OUT" "no host was checked" || return 1
}

run_test test_start_deploys_agent_and_matrix
run_test test_start_returns_instead_of_hanging_on_the_agent
run_test test_status_shows_running_then_not_running
run_test test_start_refuses_to_double_start
run_test test_a_second_start_changes_nothing_on_a_running_fleet
run_test test_a_second_start_prepares_no_data_file_on_a_running_fleet
run_test test_a_second_start_still_starts_a_host_that_is_not_running
run_test test_summarize_collects_from_the_hosts
run_test test_logs_are_collected
run_test test_stop_leaves_the_data_behind
run_test test_stopping_one_matrix_leaves_another_on_the_same_hosts_running
run_test test_clean_on_one_matrix_ignores_another_on_the_same_hosts
run_test test_stop_with_a_lost_pid_file_stops_only_this_matrix
run_test test_clean_with_a_lost_pid_file_cleans_only_this_matrix
run_test test_a_lost_pid_file_without_proc_refuses_to_guess
run_test test_doctor_reports_only_this_matrix_agent
run_test test_a_reused_pid_is_not_taken_for_the_agent
run_test test_reload_does_not_kill_a_reused_pid
run_test test_a_pid_file_that_is_not_a_plain_pid_signals_nothing
run_test test_a_lost_pid_file_does_not_take_a_command_that_names_mx_for_the_agent
run_test test_a_lost_pid_file_finds_an_agent_file_not_named_mx_py
run_test test_clean_keeps_what_mx_did_not_write
run_test test_clean_removes_every_file_a_run_can_leave
run_test test_clean_reports_an_mx_file_it_could_not_delete
run_test test_a_symlinked_remote_dir_is_refused
run_test test_clean_help_says_a_symlinked_remote_dir_is_refused
run_test test_clean_keeps_a_directory_rmdir_cannot_remove
run_test test_clean_leaves_a_remote_dir_that_is_not_a_directory
run_test test_a_remote_dir_no_host_can_use_is_refused
run_test test_run_fails_when_its_closing_stop_fails
run_test test_clean_removes_every_trace
run_test test_clean_works_when_nothing_is_running
run_test test_clean_on_a_never_deployed_fleet_is_harmless
run_test test_run_does_the_whole_thing
run_test test_doctor_checks_the_hosts
run_test test_doctor_fails_on_a_host_with_no_python
run_test test_doctor_fails_on_a_python_older_than_3_6
run_test test_doctor_counts_streams_in_the_open_file_need
run_test test_doctor_checks_the_disk_size_given
run_test test_dry_run_touches_nothing
run_test test_start_refuses_streams_0_as_the_agent_would
run_test test_a_dry_run_start_shows_every_hosts_commands
run_test test_a_dry_run_run_does_not_wait_out_the_run
run_test test_a_dry_run_reload_changes_nothing_and_says_so
run_test test_a_matrix_by_another_name_is_still_deployed_as_matrix_csv
run_test test_a_killed_agent_leaves_no_worker_sending
run_test test_start_with_a_lost_pid_file_does_not_start_a_second_agent
run_test test_status_sees_an_agent_whose_pid_file_is_lost
run_test test_stop_also_stops_an_agent_its_pid_file_does_not_name
run_test test_two_starts_at_once_start_one_agent_per_host
run_test test_reload_with_a_lost_pid_file_does_not_start_a_second_agent
run_test test_run_stops_what_it_started_when_another_host_would_not_start
run_test test_status_fails_when_a_host_cannot_be_asked
run_test test_a_host_name_or_address_that_is_not_one_is_refused
run_test test_a_remote_dir_another_user_owns_is_refused
run_test test_a_group_or_world_writable_remote_dir_is_refused
run_test test_a_new_remote_dir_is_made_private
run_test test_mx_py_swapped_after_deploy_is_not_run
run_test test_the_shared_remote_dir_opt_out_lifts_the_group_check_only
run_test test_clean_removes_a_staging_dir_a_cut_short_deploy_left
run_test test_an_agent_that_exits_mid_scan_leaves_no_error
run_test test_a_second_run_on_the_same_port_is_refused
run_test test_a_stopped_run_leaves_its_port_free
run_test test_start_waits_for_a_port_about_to_be_let_go
run_test test_reload_onto_a_held_port_is_refused
run_test test_an_agent_started_by_hand_refuses_a_held_port
run_test test_start_no_deploy_stamps_the_matrix_on_the_host
run_test test_an_edit_no_deploy_did_not_send_is_left_for_reload
run_test test_start_no_deploy_on_a_bare_host_says_so
run_test test_a_dry_run_clean_does_not_claim_to_have_cleaned
report_tests
