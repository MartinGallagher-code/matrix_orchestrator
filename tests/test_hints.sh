#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Martin J. Gallagher

# The hints at the foot of `mx summarize` (MX-015), from hand-made reports
# with the shapes of the book's runs: one host on a bad link beside clean
# ones, a little loss everywhere, a host whose CPU is hot for its own
# reasons, and workers held down by something other than their flows.

set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=test_helper.bash
source "$DIR/test_helper.bash"

# fleet_reports SPEC -- a full mesh's reports in rep/, and its matrix.
#
# SPEC is a Python dict literal: hosts (a count), pps (a pair's rate), tx
# and rx (sizes), all_fwd and all_back (% of every request and reply lost),
# fwd_to, fwd_from and back_from (host -> % of the requests to it, the
# requests from it and the replies from it lost), cpu (host -> [box %,
# busiest core %, busiest worker %]) and workers (host -> count; else 8).
# Hosts are h1 to hN.
fleet_reports() {
    local p; p=$(pick_port)
    python3 - "$1" "$p" <<'EOF'
import ast, os, sys
spec = ast.literal_eval(sys.argv[1])
n, pps = spec.get("hosts", 6), float(spec.get("pps", 1000))
tx, rx = spec.get("tx", 64), spec.get("rx", 64)
hosts = ["h%d" % i for i in range(1, n + 1)]
with open("servers.txt", "w") as f:
    for i, h in enumerate(hosts):
        f.write("%s=127.0.0.1:%d\n" % (h, int(sys.argv[2]) + i))
def kept(table, host, all_key):
    return (1 - spec.get(all_key, 0.0) / 100.0) \
        * (1 - spec.get(table, {}).get(host, 0.0) / 100.0)
head = ("ts,host,dir,peer,size,rep_size,target_pps,pps,mbps,rep_pps,rep_mbps,"
        "loss_pct,rtt_avg_us,rtt_p50_us,rtt_p99_us,rtt_max_us,cpu_pct,"
        "cpu_max_pct,agent_cpu_pct,workers,layer")
mbps = lambda r, size: r * size * 8 / 1e6
os.makedirs("rep", exist_ok=True)
rows = dict((h, [head]) for h in hosts)
for ts in (1000, 1002, 1004):
    sent_by = dict((h, [0.0, 0.0]) for h in hosts)
    for s in hosts:
        for d in hosts:
            if s == d:
                continue
            arrived = pps * kept("fwd_to", d, "all_fwd") \
                * (1 - spec.get("fwd_from", {}).get(s, 0.0) / 100.0)
            home = arrived * kept("back_from", d, "all_back")
            sent_by[s][0] += pps
            sent_by[s][1] += home
            rows[s].append("%d,%s,tx,%s,%d,%d,%.1f,%.1f,%.3f,%.1f,%.3f,%.3f,"
                           "100,90,400,900,,,,,"
                           % (ts, s, d, tx, rx, pps, pps, mbps(pps, tx), home,
                              mbps(home, rx), 100 - 100 * home / pps))
            rows[d].append("%d,%s,rx,%s,%d,%d,,%.1f,%.3f,%.1f,%.3f,,,,,,,,,,"
                           % (ts, d, s, tx, rx, arrived, mbps(arrived, tx),
                              arrived, mbps(arrived, rx)))
    for h in hosts:
        box, core, agent = spec.get("cpu", {}).get(h, [10.0, 30.0, 30.0])
        sent, home = sent_by[h]
        rows[h].append("%d,%s,host,*,%d,%d,%.1f,%.1f,%.3f,%.1f,%.3f,%.3f,,90,"
                       "400,,%.1f,%.1f,%.1f,%d,"
                       % (ts, h, tx, rx, sent, sent, mbps(sent, tx), home,
                          mbps(home, rx), 100 - 100 * home / sent, box, core,
                          agent, spec.get("workers", {}).get(h, 8)))
for h in hosts:
    with open("rep/%s.csv" % h, "w") as f:
        f.write("\n".join(rows[h]) + "\n")
EOF
    run_mx gen --servers servers.txt --pps 1000
}

# The hints, one per line, each unwrapped from the summary's 78 columns.
hints() {
    run_mx summarize --no-collect --reports rep --window 0
    HINTS=$(printf '%s\n' "$RUN_OUT" | sed -n '/WHAT TO DO NEXT/,$p' \
        | sed '1d; s/^ *//' | awk '/^\* /{if (h != "") print h; h = $0; next}
                                   {h = h " " $0} END {if (h != "") print h}')
    export HINTS
}

test_a_host_losing_far_more_than_the_rest_is_named() {
    # The book's kv11: one host losing 11.8% of its round trips beside
    # fifteen that lose only their flows to it, and no hint named it.
    fleet_reports "{'hosts': 6, 'fwd_to': {'h6': 6.0}, 'fwd_from': {'h6': 11.8}}" \
        || return 1
    hints
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$HINTS" "h6 loses 11.80% of its round trips, where the median host loses 1.20%" \
        || return 1
    assert_contains "$HINTS" "Its CPU is not the cause" || return 1
    assert_not_contains "$HINTS" "h1 loses" "only the host that stands out" || return 1
}

test_a_small_loss_everywhere_is_not_nothing_wrong() {
    # The book's sick pair of paths: 0.91% of round trips lost, spread over
    # the fleet, each leg under the 1% the loss hints looked for.
    fleet_reports "{'hosts': 6, 'all_fwd': 0.5, 'all_back': 0.41}" || return 1
    hints
    assert_status 0 "$RUN_RC" || return 1
    assert_not_contains "$HINTS" "nothing looks wrong" || return 1
    assert_contains "$HINTS" "0.91% of round trips fail (0.50% forward, 0.41% on the way back)" \
        || return 1
    assert_not_contains "$HINTS" "of its round trips" "no host stands out" || return 1
    # A clean run still gets the hint it always got.
    fleet_reports "{'hosts': 6}" || return 1
    hints
    assert_contains "$HINTS" "everything is landing at the target rate" || return 1
}

test_the_streams_hint_is_only_given_where_streams_help() {
    # Five peers, one stream a pair: at most six workers. Six is the flows
    # holding the workers down -- the case the hint was written for.
    fleet_reports "{'hosts': 6, 'workers': {'h1': 6}, 'cpu': {'h1': [30.0, 95.0, 90.0]}}" \
        || return 1
    hints
    assert_contains "$HINTS" "Add \`mx start --streams 8\`" "flows hold the workers" || return 1
    # Fewer is --workers or auto's cap (the book's kv02, 8 workers for 14
    # peers): more streams give it no more workers.
    fleet_reports "{'hosts': 6, 'workers': {'h1': 4}, 'cpu': {'h1': [30.0, 95.0, 90.0]}}" \
        || return 1
    hints
    assert_not_contains "$HINTS" "--streams 8" "workers below the flows" || return 1
    assert_contains "$HINTS" "h1 runs 4 worker(s), and has cores to spare" || return 1
    # More than six means --streams is in use already.
    fleet_reports "{'hosts': 6, 'workers': {'h1': 8}, 'cpu': {'h1': [30.0, 95.0, 90.0]}}" \
        || return 1
    hints
    assert_not_contains "$HINTS" "--streams 8" "streams already given" || return 1
    # A box with no cores to spare: neither streams nor workers help.
    fleet_reports "{'hosts': 6, 'workers': {'h1': 6}, 'cpu': {'h1': [90.0, 100.0, 90.0]}}" \
        || return 1
    hints
    assert_not_contains "$HINTS" "--streams 8" "a CPU-bound host" || return 1
    assert_not_contains "$HINTS" "raise \`mx start --workers" "a CPU-bound host" || return 1
    assert_contains "$HINTS" "h1's CPU is spent as a whole (busiest core 100%, box 90%)" \
        || return 1
}

test_the_cpu_hint_names_the_host_losing_the_requests() {
    # The book's kv06 and kv14: the requests are lost on their way to h6,
    # whose CPU is idle, while h5 is hot for its own reasons. The hint
    # blamed "CPU" because some host was hot.
    fleet_reports "{'hosts': 6, 'fwd_to': {'h6': 17.8}, 'cpu': {'h5': [85.0, 92.0, 64.0]}}" \
        || return 1
    hints
    assert_status 0 "$RUN_RC" || return 1
    assert_not_contains "$HINTS" "pegged" "h5's CPU is not why h6 loses" || return 1
    assert_contains "$HINTS" "most of them on their way to h6 (17.8% of what is sent to it), and its CPU is not the cause" \
        || return 1
    # When it is the host losing them that is hot, its CPU is named.
    fleet_reports "{'hosts': 6, 'fwd_to': {'h6': 17.8}, 'cpu': {'h6': [40.0, 100.0, 64.0]}}" \
        || return 1
    hints
    assert_contains "$HINTS" "on their way to h6 (17.8% of what is sent to it), whose CPU is pegged (busiest core 100%, box 40%)" \
        || return 1
}

test_the_reply_hint_gives_the_reply_paths_figure() {
    # The book's big replies: the hint quoted the fleet's 182.54 Gbps of
    # replies, which no link carries, rather than one host's.
    fleet_reports "{'hosts': 6, 'tx': 128, 'rx': 8192, 'pps': 12000, 'back_from': {'h6': 17.8}}" \
        || return 1
    hints
    assert_status 0 "$RUN_RC" || return 1
    local fleet
    fleet=$(printf '%s\n' "$RUN_OUT" | awk '/^  REPLIES/ {print $4, $5}')
    [ -n "$fleet" ] || { echo "no REPLIES line" >&2; return 1; }
    assert_not_contains "$HINTS" "$fleet" "not the fleet's total" || return 1
    assert_contains "$HINTS" "most of it in h6's replies (17.8% of them lost). With rx_size=8192 it sends 3.96 Gbps of replies" \
        || return 1
}

run_test test_a_host_losing_far_more_than_the_rest_is_named
run_test test_a_small_loss_everywhere_is_not_nothing_wrong
run_test test_the_streams_hint_is_only_given_where_streams_help
run_test test_the_cpu_hint_names_the_host_losing_the_requests
run_test test_the_reply_hint_gives_the_reply_paths_figure
report_tests
