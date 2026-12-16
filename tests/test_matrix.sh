#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Martin J. Gallagher

# Matrix generation, parsing, config-header round-tripping, and the
# admissibility check.

set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=test_helper.bash
source "$DIR/test_helper.bash"

test_gen_writes_grid_with_config_header() {
    write_servers 5300 alpha beta gamma > /dev/null
    run_mx gen --servers servers.txt --pps 5000 --tx-size 128 --rx-size 512
    assert_status 0 "$RUN_RC" "gen should succeed" || return 1
    assert_file_exists matrix.csv || return 1
    local m; m="$(cat matrix.csv)"
    assert_contains "$m" "tx_size=128 rx_size=512" "config header carries sizes" || return 1
    assert_contains "$m" "alpha=127.0.0.1:5300" "host tokens survive" || return 1
    assert_contains "$m" "alpha=127.0.0.1:5300,,5000,5000" "diagonal is empty" || return 1
    # The summary tells the operator what they just asked for.
    assert_contains "$RUN_OUT" "128 bytes out -> 512 bytes back" || return 1
    assert_contains "$RUN_OUT" "per pair" || return 1
}

test_gen_max_writes_unpaced_cells() {
    write_servers 5300 a b > /dev/null
    run_mx gen --servers servers.txt --pps max
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$(cat matrix.csv)" ",max" "unpaced cells say max" || return 1
    assert_contains "$RUN_OUT" "unpaced" || return 1
}

test_gen_gbps_sizes_the_rate() {
    write_servers 5300 a b c > /dev/null
    # 1 Gbps of 1400-byte requests per host, over 2 peers:
    #   1e9 / ((1400+66)*8) = 85266 pps per host = 42633 per pair.
    run_mx gen --servers servers.txt --gbps 1 --tx-size 1400
    assert_status 0 "$RUN_RC" || return 1
    local cell; cell=$(grep -v '^#' matrix.csv | sed -n '2p' | cut -d, -f3)
    assert_between 42000 43300 "$cell" "per-pair rate from --gbps" || return 1
}

test_gen_rejects_impossible_sizes() {
    write_servers 5300 a b > /dev/null
    run_mx gen --servers servers.txt --pps 100 --tx-size 8
    assert_status 2 "$RUN_RC" "a packet smaller than the header is refused" || return 1
    assert_contains "$RUN_OUT" "must be between" || return 1
    run_mx gen --servers servers.txt --pps 100 --rx-size 999999
    assert_status 2 "$RUN_RC" "a packet bigger than a datagram is refused" || return 1
    run_mx gen --servers servers.txt --pps 0
    assert_status 2 "$RUN_RC" "--pps 0 would mean no flows at all" || return 1
}

test_gen_needs_two_servers() {
    printf 'lonely\n' > servers.txt
    run_mx gen --servers servers.txt --pps 100
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "at least 2 servers" || return 1
}

test_gen_rejects_duplicate_servers() {
    printf 'a\nb\na\n' > servers.txt
    run_mx gen --servers servers.txt --pps 100
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "duplicate" || return 1
}

test_hand_edited_matrix_round_trips() {
    # A blanked cell removes that flow; the rest survive. This is the
    # documented way to shape a run, so it has to keep working.
    cat > matrix.csv <<'EOF'
# tx_size=64 rx_size=64 port=5300
src\dst,a,b,c
a,,100,200
b,,,300
c,400,,
EOF
    run_mx check
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "3 hosts, 4 flows" "blank cells drop flows" || return 1
}

test_check_flags_over_capacity() {
    write_servers 5300 a b c > /dev/null
    run_mx gen --servers servers.txt --pps 100000 --tx-size 1400
    run_mx check --nic-gbps 100
    assert_status 0 "$RUN_RC" "generous cap is admissible" || return 1
    assert_contains "$RUN_OUT" "admissible against the caps" || return 1
    run_mx check --nic-gbps 1
    assert_status 1 "$RUN_RC" "tight cap must fail" || return 1
    assert_contains "$RUN_OUT" "OVER CAPACITY" || return 1
    assert_contains "$RUN_OUT" "fix it" "a failure says what to do about it" || return 1
    run_mx check --nic-mpps 0.05
    assert_status 1 "$RUN_RC" "packet-rate cap is checked too" || return 1
    assert_contains "$RUN_OUT" "NIC packet rate" || return 1
}

test_check_counts_a_host_over_both_caps_once() {
    # MX-018: four hosts over both caps were "8 host(s)".
    write_servers 5300 a b c d > /dev/null
    run_mx gen --servers servers.txt --pps 100000 --tx-size 1400
    run_mx check --nic-gbps 1 --nic-mpps 0.05
    assert_status 1 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "NOT admissible: 4 host(s) over the caps you gave" || return 1
}

test_check_says_what_auto_workers_will_run() {
    # MX-018: the note said auto runs one worker per core, but it stops at
    # MAX_AUTO_WORKERS, and at a host's flows + 1.
    write_servers 5300 a b c > /dev/null
    run_mx gen --servers servers.txt --pps 1000
    run_mx check
    assert_status 0 "$RUN_RC" || return 1
    local note
    note=$(printf '%s\n' "$RUN_OUT" | sed -n '/note:/,$p' | tr -s ' \n' ' ')
    assert_contains "$note" "runs one per core, up to 8, and no more than a host's flows + 1" \
        || return 1
    assert_not_contains "$note" "200k x cores" || return 1
}

test_check_gives_an_unpaced_matrix_one_account() {
    # MX-018: an all-max matrix was "cannot be checked", then a table of
    # hosts at 0 pps, then "admissible against the caps you gave".
    write_servers 5300 a b c > /dev/null
    run_mx gen --servers servers.txt --pps max
    run_mx check --nic-gbps 10
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "every flow is unpaced ('max')" || return 1
    assert_not_contains "$RUN_OUT" "admissible" || return 1
    assert_not_contains "$RUN_OUT" " 0 pps" "no table of nothing" || return 1
    run_mx check
    assert_not_contains "$RUN_OUT" "no caps given" "nothing to give caps for" || return 1
}

test_check_prints_no_double_blank_lines() {
    # MX-018: with caps given and none exceeded, two blank lines.
    write_servers 5300 a b c > /dev/null
    run_mx gen --servers servers.txt --pps 1000
    local caps
    for caps in "" "--nic-gbps 100" "--nic-gbps 0.001"; do
        # shellcheck disable=SC2086
        run_mx check $caps
        printf '%s\n' "$RUN_OUT" | awk 'NR > 1 && $0 == "" && prev == "" {bad = 1}
                                        {prev = $0} END {exit bad}' || {
            echo "two blank lines in a row with caps '$caps'" >&2; return 1; }
    done
}

test_a_port_outside_1_to_65535_is_refused() {
    # MX-021: mx gen took --port 0 and 70000, and every agent failed later.
    write_servers 5300 a b > /dev/null
    local port
    for port in 0 70000; do
        run_mx gen --servers servers.txt --pps 100 --port "$port"
        assert_status 2 "$RUN_RC" "--port $port" || return 1
        assert_contains "$RUN_OUT" "wants a port from 1 to 65535 (got $port)" || return 1
    done
    run_mx gen --servers servers.txt --pps 100 --port 65535
    assert_status 0 "$RUN_RC" "the top of the range is a port" || return 1
    # A host's own :port, and a hand-edited header, the same.
    printf 'a=127.0.0.1:0\nb=127.0.0.2\n' > bad.txt
    run_mx gen --servers bad.txt --pps 100
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "want 1 to 65535" || return 1
    run_mx gen --servers servers.txt --pps 100
    sed 's/port=5300/port=99999/' matrix.csv > m.new && mv m.new matrix.csv
    run_mx check
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "bad port=99999 in the config header" || return 1
}

test_a_rate_below_one_pps_is_printed_as_one() {
    # MX-021: --pps 0.5 is a slow flow, and printed as "0 pps".
    write_servers 5300 a b > /dev/null
    run_mx gen --servers servers.txt --pps 0.5
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "per pair : 0.5 pps" || return 1
    assert_not_contains "$RUN_OUT" " 0 pps" || return 1
    run_mx check --nic-mpps 0.0000005
    assert_contains "$RUN_OUT" "> 0.5 pps NIC packet rate" "a cap below 1 pps too" || return 1
}

test_check_counts_both_directions() {
    # Every request out is a reply back, so a host's ingress load is not
    # just what the matrix column says.
    write_servers 5300 a b > /dev/null
    run_mx gen --servers servers.txt --pps 1000 --tx-size 100 --rx-size 100
    run_mx check
    assert_status 0 "$RUN_RC" || return 1
    # 1000 pps out + 1000 pps in = 2000 packets/s touching the NIC.
    assert_contains "$RUN_OUT" "2.0 kpps" || return 1
}

test_missing_matrix_says_how_to_make_one() {
    run_mx check
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "matrix not found" || return 1
    assert_contains "$RUN_OUT" "mx gen" "the error names the fix" || return 1
}

test_bad_cell_is_reported_with_its_location() {
    cat > matrix.csv <<'EOF'
src\dst,a,b
a,,banana
b,10,
EOF
    run_mx check
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "a -> b" "the error points at the cell" || return 1
}

test_peers_builds_an_exactly_k_regular_graph() {
    printf 'h%02d\n' $(seq 1 12) > servers.txt
    run_mx gen --servers servers.txt --peers 4 --pps 1000 --seed 11
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "12 hosts, 48 flows" "N x K flows" || return 1
    assert_contains "$RUN_OUT" "every host identical" || return 1
    # Every host: exactly 4 out, exactly 4 in, no self-loops. This is the
    # whole promise of --peers, so it is asserted, not assumed.
    python3 - <<'EOF'
import csv, sys
rows = [r for r in csv.reader(open("matrix.csv")) if r and not r[0].startswith("#")]
hosts = rows[0][1:]
in_deg = dict((h, 0) for h in hosts)
for r in rows[1:]:
    nz = [hosts[i] for i, c in enumerate(r[1:]) if c.strip()]
    assert len(nz) == 4, "%s has %d out-flows" % (r[0], len(nz))
    assert r[0] not in nz, "%s sends to itself" % r[0]
    for d in nz:
        in_deg[d] += 1
assert set(in_deg.values()) == {4}, "in-degrees: %r" % in_deg
EOF
    assert_status 0 $? "graph must be exactly 4-regular" || return 1
}

test_peers_seed_replays_and_is_recorded() {
    printf 'h%02d\n' $(seq 1 30) > servers.txt
    run_mx gen --servers servers.txt --peers 3 --pps 100 --seed 42 -o a.csv
    run_mx gen --servers servers.txt --peers 3 --pps 100 --seed 42 -o b.csv
    cmp -s a.csv b.csv || { echo "same seed differed" >&2; return 1; }
    run_mx gen --servers servers.txt --peers 3 --pps 100 --seed 43 -o c.csv
    cmp -s a.csv c.csv && { echo "different seed matched" >&2; return 1; }
    assert_contains "$(cat a.csv)" "peers=3 seed=42" "seed recorded in the header" || return 1
}

test_peers_splits_a_gbps_budget_over_k_not_n() {
    # --gbps is a per-host budget: with 3 peers instead of 9 each flow
    # must carry 3x the rate, keeping the host total constant.
    printf 'h%02d\n' $(seq 1 10) > servers.txt
    run_mx gen --servers servers.txt --gbps 1 --tx-size 1400 --peers 3 --seed 1
    assert_status 0 "$RUN_RC" || return 1
    local cell
    cell=$(grep -v '^#' matrix.csv | sed -n 2p | tr ',' '\n' | grep -v '^$' | sed -n 3p)
    assert_between 27000 30000 "$cell" "per-flow rate is budget/K" || return 1
}

test_peers_bounds_are_enforced() {
    printf 'a\nb\nc\n' > servers.txt
    run_mx gen --servers servers.txt --peers 0
    assert_status 2 "$RUN_RC" "--peers 0 refused" || return 1
    run_mx gen --servers servers.txt --peers 3
    assert_status 2 "$RUN_RC" "--peers >= N refused" || return 1
    assert_contains "$RUN_OUT" "between 1 and 2" || return 1
    run_mx gen --servers servers.txt --peers 2
    assert_status 0 "$RUN_RC" "--peers N-1 is just the full mesh" || return 1
}

test_dwell_layers_partition_every_ordered_pair() {
    # The hard guarantee of --dwell: the layers are edge-disjoint and
    # their union is the complete digraph -- every ordered pair exactly
    # once per rotation. Asserted on the generator itself, because a
    # collision or a gap here would silently break the whole feature.
    printf 'h%02d\n' $(seq 1 11) > servers.txt
    run_mx gen --servers servers.txt --peers 3 --pps 1000 --seed 5 --dwell 30
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "layers   : 4" "ceil(10/3) = 4 layers" || return 1
    assert_contains "$RUN_OUT" "remainder: 1 peer" "10 = 3+3+3+1" || return 1
    assert_contains "$(head -8 matrix.csv)" "layers=4 dwell=30" \
        "the schedule lives in the header" || return 1
    python3 - <<'EOF'
import sys, os
sys.path.insert(0, os.environ["REPO_ROOT"] + "/matrix_orchestrator")
import mx
n = 11
relabel, layers = mx.layer_partition(n, 3, 5)
assert [len(s) for s in layers] == [3, 3, 3, 1], layers
seen = set()
for shifts in layers:
    edges = mx.shift_edges(relabel, shifts)
    assert not (edges & seen), "layers share an edge"
    seen |= edges
assert seen == set((s, d) for s in range(n) for d in range(n) if s != d), \
    "union of the layers is not the complete digraph"
EOF
    assert_status 0 $? "layers must partition the N(N-1) ordered pairs" || return 1
}

test_dwell_flag_is_validated() {
    printf 'a\nb\nc\nd\n' > servers.txt
    run_mx gen --servers servers.txt --dwell 60
    assert_status 2 "$RUN_RC" "--dwell without --peers refused" || return 1
    assert_contains "$RUN_OUT" "--peers" || return 1
    run_mx gen --servers servers.txt --peers 3 --dwell 60
    assert_status 2 "$RUN_RC" "nothing to rotate when one layer covers all" || return 1
    assert_contains "$RUN_OUT" "nothing to rotate" || return 1
    run_mx gen --servers servers.txt --peers 1 --dwell 0.5
    assert_status 2 "$RUN_RC" "a dwell below the report interval floor refused" || return 1
}

test_edited_layers_header_is_refused() {
    # layers is derived from (hosts, peers), never free: an edited count
    # would break the every-pair-once guarantee, so loading refuses it.
    printf 'a\nb\nc\nd\n' > servers.txt
    run_mx gen --servers servers.txt --peers 1 --dwell 10 --seed 3
    assert_status 0 "$RUN_RC" || return 1
    sed -i 's/layers=3/layers=2/' matrix.csv
    run_mx check --matrix matrix.csv
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "partition into 3 layers" || return 1
}

test_start_refuses_a_dwell_off_the_report_tick() {
    # Switches must land on report ticks or every boundary row blurs;
    # this is caught before a single agent is deployed.
    printf 'a\nb\nc\nd\n' > servers.txt
    run_mx gen --servers servers.txt --peers 1 --dwell 7
    run_mx start --matrix matrix.csv --interval 5 --dry-run
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "whole multiple" || return 1
    assert_contains "$RUN_OUT" "Try --interval 7" "a working interval is suggested" || return 1
}

test_counts_of_one_read_in_the_singular() {
    # MX-025: --peers 1 wrote "exactly 1 others" into the matrix and
    # "1 peers per host" on the screen.
    printf 'a\nb\nc\n' > servers.txt
    run_mx gen --servers servers.txt --peers 1
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "k-regular shuffle, 1 peer per host" || return 1
    assert_contains "$(cat matrix.csv)" "receives from exactly 1 other" || return 1
    assert_not_contains "$(cat matrix.csv)" "1 others" || return 1
    printf 'a\nb\nc\nd\n' > servers.txt
    run_mx gen --servers servers.txt --peers 1 --dwell 10
    assert_status 0 "$RUN_RC" || return 1
    run_mx check --matrix matrix.csv
    assert_contains "$RUN_OUT" "layered: 3 layers of 1 peer," || return 1
    assert_not_contains "$RUN_OUT" "1 peers" || return 1
}

run_test test_gen_writes_grid_with_config_header
run_test test_gen_max_writes_unpaced_cells
run_test test_gen_gbps_sizes_the_rate
run_test test_gen_rejects_impossible_sizes
run_test test_gen_needs_two_servers
run_test test_gen_rejects_duplicate_servers
run_test test_hand_edited_matrix_round_trips
run_test test_check_flags_over_capacity
run_test test_check_counts_both_directions
run_test test_a_port_outside_1_to_65535_is_refused
run_test test_a_rate_below_one_pps_is_printed_as_one
run_test test_check_counts_a_host_over_both_caps_once
run_test test_check_says_what_auto_workers_will_run
run_test test_check_gives_an_unpaced_matrix_one_account
run_test test_check_prints_no_double_blank_lines
run_test test_missing_matrix_says_how_to_make_one
run_test test_bad_cell_is_reported_with_its_location
run_test test_peers_builds_an_exactly_k_regular_graph
run_test test_peers_seed_replays_and_is_recorded
run_test test_peers_splits_a_gbps_budget_over_k_not_n
run_test test_peers_bounds_are_enforced
test_equal_layers_pad_the_remainder_with_repeats() {
    # --equal-layers: every layer carries exactly K, the union is still
    # the complete digraph, and only the padded shifts repeat. 11 hosts
    # at K=3 is the awkward case: 10 shifts = 3+3+3+1.
    printf 'h%02d\n' $(seq 1 11) > servers.txt
    run_mx gen --servers servers.txt --peers 3 --pps 1000 --seed 5 \
        --dwell 30 --equal-layers
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "exactly 3 peers per host" || return 1
    assert_contains "$RUN_OUT" "at least once" \
        "the guarantee is stated honestly" || return 1
    assert_contains "$(head -8 matrix.csv)" "fill=1" \
        "the pad is part of the schedule header" || return 1
    python3 - <<'EOF'
import sys, os
sys.path.insert(0, os.environ["REPO_ROOT"] + "/matrix_orchestrator")
import mx
n = 11
relabel, layers = mx.layer_partition(n, 3, 5, fill=True)
assert [len(s) for s in layers] == [3, 3, 3, 3], layers
for s in layers:
    assert len(set(s)) == len(s), "a layer repeats a shift within itself"
flat = [s for layer in layers for s in layer]
assert set(flat) == set(range(1, n)), "padding lost a shift"
dupes = len(flat) - len(set(flat))
assert dupes == 2, "expected exactly the 2 pad shifts twice, got %d" % dupes
# The unpadded partition must be untouched by the flag's existence.
_r, plain = mx.layer_partition(n, 3, 5, fill=False)
assert [len(s) for s in plain] == [3, 3, 3, 1], plain
assert plain[:3] == layers[:3], "padding must only touch the last layer"
EOF
    assert_status 0 $? "padded layers stay k-regular and complete" || return 1
    # Divides-evenly case: nothing to pad, and gen says so.
    printf 'h%02d\n' $(seq 1 10) > servers.txt
    run_mx gen --servers servers.txt --peers 3 --pps 1000 --dwell 30 \
        --equal-layers
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "nothing to pad" || return 1
    # And the flag without a rotation is refused.
    run_mx gen --servers servers.txt --peers 3 --pps 1000 --equal-layers
    assert_status 2 "$RUN_RC" "--equal-layers needs --dwell" || return 1
}

run_test test_equal_layers_pad_the_remainder_with_repeats
run_test test_dwell_layers_partition_every_ordered_pair
run_test test_dwell_flag_is_validated
run_test test_edited_layers_header_is_refused
run_test test_start_refuses_a_dwell_off_the_report_tick
run_test test_counts_of_one_read_in_the_singular
report_tests
