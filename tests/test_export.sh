#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Martin J. Gallagher

# `mx export`: reports -> overlay samples for the datacenter layout viewer.
#
# Most of these run against a hand-written report so the arithmetic can be
# asserted exactly; the last one exports a real run end to end.

set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=test_helper.bash
source "$DIR/test_helper.bash"

REPORT_HEAD="ts,host,dir,peer,size,rep_size,target_pps,pps,mbps,rep_pps,rep_mbps,loss_pct,rtt_avg_us,rtt_p50_us,rtt_p99_us,rtt_max_us,cpu_pct,cpu_max_pct,agent_cpu_pct,workers,layer"

# Two hosts, two intervals each, 5% of the replies missing. The second
# interval's cpu_pct is blank on purpose: "not measured" must not be
# averaged in as zero, in the export as in everything else.
write_reports() {
    mkdir -p rep
    {
        echo "$REPORT_HEAD"
        echo "1000,alpha,tx,beta,64,64,2000.0,2000.0,1.040,1900.0,0.988,5.000,100,90,400,900,,,,,"
        echo "1000,alpha,rx,beta,64,64,,1000.0,0.520,1000.0,0.520,,,,,,,,,,"
        echo "1000,alpha,host,*,64,64,2000.0,2000.0,1.040,1900.0,0.988,5.000,,90,400,,10.0,20.0,30.0,1,"
        echo "1002,alpha,tx,beta,64,64,2000.0,2000.0,1.040,1900.0,0.988,5.000,100,90,400,900,,,,,"
        echo "1002,alpha,rx,beta,64,64,,1000.0,0.520,1000.0,0.520,,,,,,,,,,"
        echo "1002,alpha,host,*,64,64,2000.0,2000.0,1.040,1900.0,0.988,5.000,,90,400,,,20.0,30.0,1,"
    } > rep/alpha.csv
    {
        echo "$REPORT_HEAD"
        echo "1000,beta,tx,alpha,64,64,1000.0,1000.0,0.520,1000.0,0.520,0.000,50,40,80,120,,,,,"
        echo "1000,beta,rx,alpha,64,64,,1950.0,1.014,1950.0,1.014,,,,,,,,,,"
        echo "1000,beta,host,*,64,64,1000.0,1000.0,0.520,1000.0,0.520,0.000,,40,80,,5.0,9.0,12.0,1,"
        echo "1002,beta,tx,alpha,64,64,1000.0,1000.0,0.520,1000.0,0.520,0.000,50,40,80,120,,,,,"
        echo "1002,beta,rx,alpha,64,64,,1950.0,1.014,1950.0,1.014,,,,,,,,,,"
        echo "1002,beta,host,*,64,64,1000.0,1000.0,0.520,1000.0,0.520,0.000,,40,80,,5.0,9.0,12.0,1,"
    } > rep/beta.csv
}

# A clean minute between two hosts, as `mx start` and `mx stop` deliver it:
# beta comes up one interval after alpha and goes down one interval before.
# alpha's requests in those two intervals go to nobody -- no reply, and no
# row of beta's to count them arriving.
write_skewed_reports() {
    mkdir -p rep
    local t
    {
        echo "$REPORT_HEAD"
        for t in 1000 1005 1010 1015 1020 1025 1030; do
            local back=2000.0
            if [ "$t" = 1000 ] || [ "$t" = 1030 ]; then back=0.0; fi
            echo "$t,alpha,tx,beta,64,64,2000.0,2000.0,1.040,$back,1.040,,100,90,400,900,,,,,"
            echo "$t,alpha,rx,beta,64,64,,2000.0,1.040,2000.0,1.040,,,,,,,,,,"
            echo "$t,alpha,host,*,64,64,2000.0,2000.0,1.040,$back,1.040,,,90,400,,10.0,20.0,30.0,1,"
        done
    } > rep/alpha.csv
    {
        echo "$REPORT_HEAD"
        for t in 1005 1010 1015 1020 1025; do
            echo "$t,beta,tx,alpha,64,64,2000.0,2000.0,1.040,2000.0,1.040,,100,90,400,900,,,,,"
            echo "$t,beta,rx,alpha,64,64,,2000.0,1.040,2000.0,1.040,,,,,,,,,,"
            echo "$t,beta,host,*,64,64,2000.0,2000.0,1.040,2000.0,1.040,,,90,400,,10.0,20.0,30.0,1,"
        done
    } > rep/beta.csv
}

# A host that reports its own send side and nothing else: no peer of its
# ever wrote an rx row naming it, so its receive side was never measured.
write_lonely_report() {
    mkdir -p rep
    {
        echo "$REPORT_HEAD"
        echo "1000,delta,tx,alpha,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,100,90,400,900,,,,,"
        echo "1000,delta,host,*,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,,90,400,,10.0,20.0,30.0,1,"
    } > rep/delta.csv
}

# A matrix the reports belong to, so export can say which hosts are silent.
write_matrix() {
    local p; p=$(pick_port)
    write_servers "$p" "$@" > /dev/null
    run_mx gen --servers servers.txt --pps 2000
}

# sample TEXT TEST TARGET -- the value of one sample, or "" if absent.
sample() {
    printf '%s\n' "$1" | awk -F'\t' -v t="$2" -v g="$3" '$1==t && $2==g {print $3; exit}'
}

test_export_declares_and_files_every_host_overlay() {
    write_reports
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # The !test lines are what make an overlay readable the moment it loads.
    assert_contains "$RUN_OUT" "!test	mx_pps	unit=pps higher=good" || return 1
    assert_contains "$RUN_OUT" "!test	mx_loss	unit=% higher=bad" || return 1
    local t
    for t in mx_pps mx_rep_pps mx_served_pps mx_request_gbps mx_egress_gbps \
             mx_loss mx_forward_loss mx_return_loss mx_achieved mx_rtt_avg \
             mx_rtt_p50 mx_rtt_p99 mx_cpu mx_agent_cpu mx_peers mx_workers \
             mx_intervals mx_state; do
        assert_contains "$RUN_OUT" "$t	alpha	" "$t sampled for alpha" || return 1
    done
}

test_export_computes_what_summarize_prints() {
    write_reports
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    assert_eq "2000" "$(sample "$RUN_OUT" mx_pps alpha)" "requests sent" || return 1
    assert_eq "1900" "$(sample "$RUN_OUT" mx_rep_pps alpha)" "replies back" || return 1
    # What beta's own rows say arrived at alpha -- the receiver-side truth.
    assert_eq "1000" "$(sample "$RUN_OUT" mx_served_pps alpha)" "requests served" || return 1
    assert_eq "5" "$(sample "$RUN_OUT" mx_loss alpha)" "5% of replies missing" || return 1
    assert_eq "100" "$(sample "$RUN_OUT" mx_achieved alpha)" "target achieved" || return 1
    assert_eq "400" "$(sample "$RUN_OUT" mx_rtt_p99 alpha)" "worst peer p99" || return 1
    assert_eq "2" "$(sample "$RUN_OUT" mx_intervals alpha)" "two intervals" || return 1
    assert_eq "REPORTING" "$(sample "$RUN_OUT" mx_state alpha)" || return 1
}

test_export_does_not_average_a_blank_cell_as_zero() {
    write_reports
    run_mx export --no-collect --reports rep --window 0
    # alpha reported cpu once (10%) and left the second interval blank.
    # Counting the blank would make it 5.
    assert_eq "10" "$(sample "$RUN_OUT" mx_cpu alpha)" "blank is not measured" || return 1
}

test_export_names_the_hosts_that_said_nothing() {
    write_matrix alpha beta gamma
    write_reports
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    assert_eq "NO-DATA" "$(sample "$RUN_OUT" mx_state gamma)" "gamma never reported" || return 1
    assert_contains "$RUN_OUT" "mx_state	alpha	REPORTING" || return 1
}

test_export_folds_flows_into_the_headline_overlays() {
    write_reports
    run_mx export --no-collect --reports rep --window 0 --peers
    assert_status 0 "$RUN_RC" || return 1
    # On a full mesh the per-pair rows fold into the headline overlays, so the
    # flow (peer=) rides mx_pps/mx_loss/mx_rtt_p99 -- the metric you reach for,
    # the way an iperf export does -- and the viewer shows its "draw measured
    # flows" checkbox there.
    assert_contains "$RUN_OUT" "mx_pps	alpha	2000	peer=beta" || return 1
    assert_contains "$RUN_OUT" "mx_loss	alpha	5	peer=beta" || return 1
    assert_contains "$RUN_OUT" "mx_rtt_p99	alpha	400	peer=beta" || return 1
    # mx_pps sums its per-pair samples back to the host total, so a collapsed
    # rack reads as total throughput rather than a mean of flows.
    assert_contains "$RUN_OUT" "agg=sum" "mx_pps declares agg=sum" || return 1
    # Folding replaces the dedicated per-peer overlays; they are not emitted.
    assert_not_contains "$RUN_OUT" "mx_peer_pps" || return 1
}

test_export_keeps_per_peer_overlays_for_a_layered_run() {
    write_matrix alpha beta gamma
    run_mx gen --servers servers.txt --pps 2000 --peers 1 --dwell 6
    assert_status 0 "$RUN_RC" || return 1
    mkdir -p rep
    {
        echo "$REPORT_HEAD"
        echo "1000,alpha,tx,beta,64,64,2000.0,2000.0,1.040,1900.0,0.988,5.000,100,90,400,900,,,,,0"
        echo "1000,alpha,host,*,64,64,2000.0,2000.0,1.040,1900.0,0.988,5.000,,90,400,,10.0,20.0,30.0,1,0"
    } > rep/alpha.csv
    run_mx export --no-collect --reports rep --window 0 --peers
    assert_status 0 "$RUN_RC" || return 1
    # A layered run cannot fold: per-pair window-means do not sum to the
    # offered rate, so the host figures stay per-host and the flow keeps its
    # own mx_peer_* overlay, tagged with the layer it was measured in.
    assert_contains "$RUN_OUT" "mx_peer_pps	alpha	2000	peer=beta	layer=0" || return 1
    assert_not_contains "$(sample "$RUN_OUT" mx_pps alpha)" "peer=" || return 1
}

test_export_raw_gives_one_sample_per_interval() {
    write_reports
    run_mx export --no-collect --reports rep --window 0 --raw --no-meta
    assert_status 0 "$RUN_RC" || return 1
    local n; n=$(printf '%s\n' "$RUN_OUT" | grep -c '^mx_pps	alpha	')
    assert_eq "2" "$n" "one mx_pps sample per interval" || return 1
    assert_contains "$RUN_OUT" "ts=1002" "each sample says when it was taken" || return 1
}

test_export_window_keeps_only_recent_intervals() {
    write_reports
    run_mx export --no-collect --reports rep --window 1 --raw --no-meta
    assert_status 0 "$RUN_RC" || return 1
    local n; n=$(printf '%s\n' "$RUN_OUT" | grep -c '^mx_pps	alpha	')
    assert_eq "1" "$n" "only the last interval is inside a 1s window" || return 1
}

test_export_maps_host_names_onto_the_layout() {
    write_reports
    printf 'alpha wr01r01u07\n# beta keeps its name\n' > names.txt
    run_mx export --no-collect --reports rep --window 0 \
        --names names.txt --target-prefix DH1/A/ --run nightly-7
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "mx_pps	DH1/A/wr01r01u07	2000	run=nightly-7" || return 1
    assert_contains "$RUN_OUT" "mx_pps	DH1/A/beta	" "unmapped hosts keep their name" || return 1
}

test_export_splits_loss_into_the_leg_that_lost_it() {
    write_reports
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # alpha sent 2000; beta counted 1950 arriving; 1900 replies came back.
    # 2.5% never arrived, another 2.5% arrived but never made it back --
    # which is the difference between a sick sender and a sick receiver.
    assert_eq "5" "$(sample "$RUN_OUT" mx_loss alpha)" "round trip" || return 1
    assert_eq "2.5" "$(sample "$RUN_OUT" mx_forward_loss alpha)" "outbound leg" || return 1
    assert_eq "2.5" "$(sample "$RUN_OUT" mx_return_loss alpha)" "return leg" || return 1
}

test_export_measures_only_while_every_agent_ran() {
    write_skewed_reports
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # Counted over the whole minute, alpha's first and last intervals --
    # beta not yet up, then already gone -- read as 2 in 7 replies lost on
    # the way back, on a mesh that lost nothing.
    assert_eq "0" "$(sample "$RUN_OUT" mx_loss alpha)" "no loss while both ran" || return 1
    assert_eq "0" "$(sample "$RUN_OUT" mx_return_loss alpha)" "none on the way back" || return 1
    assert_eq "5" "$(sample "$RUN_OUT" mx_intervals alpha)" "the five intervals beta was up for" || return 1
    assert_contains "$RUN_OUT" "measured while every agent was running: the 5s the agents took to start and the 5s they took to stop left out" \
        "and the header says what was left out" || return 1
}

test_export_keeps_the_loss_of_a_host_that_died_early() {
    write_skewed_reports
    # beta's last row 30s before alpha's: not the fleet stopping, a host
    # going down mid-run. Its peers' loss after it is real, and stays.
    sed -i '/^10[23][05],beta,/d' rep/beta.csv
    {
        local t
        for t in 1035 1040 1045 1050; do
            echo "$t,alpha,tx,beta,64,64,2000.0,2000.0,1.040,0.0,1.040,,100,90,400,900,,,,,"
            echo "$t,alpha,host,*,64,64,2000.0,2000.0,1.040,0.0,1.040,,,90,400,,10.0,20.0,30.0,1,"
        done
    } >> rep/alpha.csv
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    local loss; loss=$(sample "$RUN_OUT" mx_loss alpha)
    # Four of its eight intervals were to nobody.
    assert_eq "50" "$loss" "alpha's loss to a dead beta stays in" || return 1
}

test_export_invents_no_zero_for_a_receive_side_nobody_measured() {
    write_reports
    write_lonely_report
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # No peer of delta's ever wrote an rx row naming it, so "nothing served"
    # is not a measurement of zero -- and a zero here would be averaged into
    # every rack and room it sits in.
    assert_eq "" "$(sample "$RUN_OUT" mx_served_pps delta)" "served is not zero" || return 1
    assert_eq "" "$(sample "$RUN_OUT" mx_forward_loss delta)" "nor is forward loss" || return 1
    # Egress needs the reply half; the request half is known on its own and
    # is exported either way.
    assert_eq "" "$(sample "$RUN_OUT" mx_egress_gbps delta)" "egress needs both halves" || return 1
    assert_contains "$RUN_OUT" "mx_request_gbps	delta	" "requests are known alone" || return 1
    # alpha's receive side *was* measured, so it keeps both.
    assert_contains "$RUN_OUT" "mx_served_pps	alpha	" || return 1
    assert_contains "$RUN_OUT" "mx_egress_gbps	alpha	" || return 1
}

test_export_reports_a_rotation_that_has_not_come_round_yet() {
    write_matrix alpha beta gamma
    run_mx gen --servers servers.txt --pps 2000 --peers 1 --dwell 6
    assert_status 0 "$RUN_RC" || return 1
    mkdir -p rep
    {
        echo "$REPORT_HEAD"
        echo "1000,alpha,tx,beta,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,100,90,400,900,,,,,0"
        echo "1000,alpha,host,*,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,,90,400,,10.0,20.0,30.0,1,0"
    } > rep/alpha.csv
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # One of the two peers alpha owes has had its turn: a floor plan drawn
    # now is showing half a mesh, and says so.
    assert_eq "50" "$(sample "$RUN_OUT" mx_coverage alpha)" "half the rotation" || return 1
}

test_export_raw_still_carries_the_derived_overlays() {
    write_reports
    run_mx export --no-collect --reports rep --window 0 --raw --no-meta
    assert_status 0 "$RUN_RC" || return 1
    # --raw is a superset: the per-interval columns many times over, and the
    # overlays with no per-interval meaning exactly once.
    local n; n=$(printf '%s\n' "$RUN_OUT" | grep -c '^mx_pps	alpha	')
    assert_eq "2" "$n" "per-interval samples" || return 1
    n=$(printf '%s\n' "$RUN_OUT" | grep -c '^mx_served_pps	alpha	')
    assert_eq "1" "$n" "derived overlays once per host" || return 1
    assert_contains "$RUN_OUT" "mx_forward_loss	alpha	" || return 1
    assert_contains "$RUN_OUT" "mx_request_gbps	alpha	" || return 1
}

test_export_scales_every_host_against_the_fleet_median() {
    write_reports
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # alpha sends 2000 and beta 1000, so the median of the two is 1500:
    # alpha reads 133% of the fleet, beta 67%. No one has to know what this
    # hardware is capable of to see which is which.
    assert_eq "133.3" "$(sample "$RUN_OUT" mx_rel_median alpha)" || return 1
    assert_eq "66.67" "$(sample "$RUN_OUT" mx_rel_median beta)" || return 1
    assert_contains "$RUN_OUT" "!test	mx_rel_median	unit=% higher=good palette=rdbu min=0 max=200 agg=median" \
        "diverging around 100%, and a rack answers with its median" || return 1
}

test_export_needs_a_fleet_before_it_reports_a_fleet_median() {
    mkdir -p rep
    {
        echo "$REPORT_HEAD"
        echo "1000,alpha,tx,beta,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,100,90,400,900,,,,,"
        echo "1000,alpha,host,*,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,,90,400,,10.0,20.0,30.0,1,"
    } > rep/alpha.csv
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # One host is not a fleet, and a median of one would paint it a
    # confident 100% of itself.
    assert_eq "" "$(sample "$RUN_OUT" mx_rel_median alpha)" "no median of one" || return 1
}

test_export_measures_against_the_nic_when_told_its_rate() {
    write_reports
    run_mx export --no-collect --reports rep --window 0 --nic-gbps 25
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "mx_line_util	alpha	" "utilisation is exported" || return 1
    # And the throughput overlays stop auto-fitting to whatever the run
    # produced: a fleet uniformly at half its NICs' rate has to look it.
    assert_contains "$RUN_OUT" "!test	mx_egress_gbps	unit=Gb/s higher=good decimals=2 short=EGR label=\"Egress on the wire\" min=0 max=25" \
        "the scale is pinned absolutely" || return 1
    run_mx export --no-collect --reports rep --window 0
    assert_eq "" "$(sample "$RUN_OUT" mx_line_util alpha)" "and only with a rate" || return 1
}

test_export_tells_going_quiet_apart_from_never_starting() {
    # delta is in the matrix: a report from a host that is not is left out
    # (MX-012), and this is about one that is.
    write_matrix alpha beta gamma delta
    write_reports
    # delta reported, but everything it wrote is older than the window.
    {
        echo "$REPORT_HEAD"
        echo "10,delta,tx,alpha,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,100,90,400,900,,,,,"
        echo "10,delta,host,*,64,64,2000.0,2000.0,1.040,2000.0,1.040,0.000,,90,400,,10.0,20.0,30.0,1,"
    } > rep/delta.csv
    run_mx export --no-collect --reports rep --window 60
    assert_status 0 "$RUN_RC" || return 1
    # Two different failures, and they need two different people: delta went
    # quiet while the run was going, gamma never started at all.
    assert_eq "SILENT" "$(sample "$RUN_OUT" mx_state delta)" "went quiet" || return 1
    assert_eq "NO-DATA" "$(sample "$RUN_OUT" mx_state gamma)" "never started" || return 1
    assert_eq "REPORTING" "$(sample "$RUN_OUT" mx_state alpha)" || return 1
}

test_export_says_why_an_overlay_is_missing() {
    write_reports
    write_lonely_report
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    # A sparse overlay is the export working, so the summary says which
    # hosts lost one and why rather than leaving it to be hunted.
    assert_contains "$RUN_OUT" "no rx rows" "the omission is explained" || return 1
    assert_contains "$RUN_OUT" "delta" "and named" || return 1
    assert_contains "$RUN_OUT" "loss split is" "as is the loss split" || return 1
}

test_export_header_says_what_the_numbers_are_of() {
    write_reports
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "# run shape: 64 bytes out -> 64 bytes back" || return 1
    assert_contains "$RUN_OUT" "# window covers " "and when they were taken" || return 1
}

test_export_refuses_a_field_that_would_break_the_line() {
    write_reports
    run_mx export --no-collect --reports rep --window 0 --target-prefix "hall 1/"
    assert_status 2 "$RUN_RC" "a results file is whitespace separated" || return 1
    assert_contains "$RUN_OUT" "whitespace" || return 1
    # Same for the run label, which is written onto every sample line.
    run_mx export --no-collect --reports rep --window 0 --run "last night"
    assert_status 2 "$RUN_RC" "a run label cannot hold a space" || return 1
}

test_export_json_is_one_object_per_line() {
    write_reports
    run_mx export --no-collect --reports rep --window 0 --json -o out.ndjson
    assert_status 0 "$RUN_RC" || return 1
    assert_file_exists out.ndjson || return 1
    # Every line parses on its own, which is what makes `cat a b > c` a
    # valid results file where a JSON array would not be.
    python3 - out.ndjson <<'EOF' || return 1
import json, sys
tests = 0
for line in open(sys.argv[1]):
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    entry = json.loads(line)
    if "!test" in entry:
        assert entry.get("label"), entry
        continue
    assert entry["test"].startswith("mx_"), entry
    assert entry["target"], entry
    tests += 1
assert tests > 10, tests
EOF
    # A label with a space in it survives the JSON form intact.
    assert_contains "$(cat out.ndjson)" '"label": "Requests sent"' || return 1
}

test_export_json_is_json_on_every_line() {
    # MX-017: --json wrote the tab-separated form's "#" header lines too, so
    # a JSON reader failed on the first line of the file.
    write_reports
    run_mx export --no-collect --reports rep --window 0 --json -o out.ndjson
    assert_status 0 "$RUN_RC" || return 1
    python3 - out.ndjson <<'EOF' || return 1
import json, sys
for n, line in enumerate(open(sys.argv[1]), 1):
    json.loads(line)
assert n > 10, n
EOF
    # What the header said is still said, on stderr.
    assert_contains "$RUN_OUT" "# run shape: 64 bytes out -> 64 bytes back" || return 1
}

test_export_raw_carries_the_mean_and_max_rtt() {
    # MX-017: --raw left out mx_rtt_avg and mx_rtt_max, which a host row
    # does not carry, where the windowed export has them.
    write_reports
    run_mx export --no-collect --reports rep --window 0 --raw --no-meta
    assert_status 0 "$RUN_RC" || return 1
    local t n
    for t in mx_rtt_avg mx_rtt_max; do
        n=$(printf '%s\n' "$RUN_OUT" | grep -c "^$t	alpha	")
        assert_eq "1" "$n" "$t once per host" || return 1
    done
    assert_eq "100" "$(sample "$RUN_OUT" mx_rtt_avg alpha)" || return 1
    assert_eq "900" "$(sample "$RUN_OUT" mx_rtt_max alpha)" || return 1
    # Every overlay of the windowed export is in the raw one.
    run_mx export --no-collect --reports rep --window 0 --no-meta
    local windowed raw
    windowed=$(printf '%s\n' "$RUN_OUT" | grep '^mx_' | cut -f1 | sort -u)
    run_mx export --no-collect --reports rep --window 0 --raw --no-meta
    raw=$(printf '%s\n' "$RUN_OUT" | grep '^mx_' | cut -f1 | sort -u)
    assert_eq "" "$(comm -23 <(echo "$windowed") <(echo "$raw"))" \
        "no overlay is missing from --raw" || return 1
}

test_export_appends_a_run_to_an_existing_results_file() {
    write_reports
    run_mx export --no-collect --reports rep --window 0 -o results.tsv --run one
    assert_status 0 "$RUN_RC" || return 1
    run_mx export --no-collect --reports rep --window 0 -o results.tsv --run two --append
    assert_status 0 "$RUN_RC" || return 1
    local body; body=$(cat results.tsv)
    assert_contains "$body" "run=one" "the first run is still there" || return 1
    assert_contains "$body" "run=two" "the second run was appended" || return 1
    # Without --append the file is replaced, not grown.
    run_mx export --no-collect --reports rep --window 0 -o results.tsv --run three
    assert_not_contains "$(cat results.tsv)" "run=one" || return 1
}

test_export_says_where_to_look_when_there_is_nothing() {
    run_mx export --no-collect --reports nowhere
    assert_status 2 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "no reports" || return 1
    assert_contains "$RUN_OUT" "mx status" "and what to do about it" || return 1
}

test_export_of_a_real_run() {
    local p; p=$(pick_port)
    write_servers "$p" alpha beta > /dev/null
    run_mx gen --servers servers.txt --pps 2000
    mkdir -p rep
    local h pids=()
    for h in alpha beta; do
        python3 "$MX" agent --matrix matrix.csv --host "$h" --report "rep/$h.csv" \
            --interval 2 --duration 6 --workers 1 > "rep/$h.log" 2>&1 &
        pids+=($!)
    done
    wait "${pids[@]}"
    run_mx export --no-collect --reports rep --window 30 --peers
    assert_status 0 "$RUN_RC" || return 1
    local pps; pps=$(sample "$RUN_OUT" mx_pps alpha)
    assert_between 1400 2600 "$pps" "exported pps matches the run" || return 1
    local loss; loss=$(sample "$RUN_OUT" mx_loss alpha)
    assert_between 0 5 "$loss" "loopback should not lose much" || return 1
    assert_contains "$RUN_OUT" "mx_state	beta	REPORTING" || return 1
}

test_summarize_leaves_out_a_report_for_a_host_not_in_the_matrix() {
    # MX-012: every .csv in the folder was added into the totals, whatever
    # host or run it came from.
    write_matrix alpha beta || return 1
    write_reports
    run_mx summarize --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    local before; before=$(printf '%s\n' "$RUN_OUT" | grep -E '^  (REQUESTS|DELIVERED|TARGET)')
    write_lonely_report
    run_mx summarize --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "left out 1 report(s) in rep/ for hosts not in the matrix: delta.csv" \
        "the stray report is named" || return 1
    assert_eq "$before" "$(printf '%s\n' "$RUN_OUT" | grep -E '^  (REQUESTS|DELIVERED|TARGET)')" \
        "the totals are the matrix's hosts' alone" || return 1
}

test_the_summary_header_gives_the_span_it_summarised() {
    # MX-016: the header said "last 60s", the --window, of reports holding
    # 4s, and "last 0s" of the whole history.
    write_matrix alpha beta || return 1
    write_reports
    run_mx summarize --no-collect --reports rep
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "mx summarize -- last 4s, all the reports hold, 2 hosts" \
        || return 1
    run_mx summarize --no-collect --reports rep --window 0
    assert_contains "$RUN_OUT" "mx summarize -- whole history, 4s, 2 hosts" || return 1
    run_mx summarize --no-collect --reports rep --window 2
    assert_contains "$RUN_OUT" "mx summarize -- last 2s, 2 hosts" "a window that cut" || return 1
    run_mx export --no-collect --reports rep
    assert_contains "$RUN_OUT" "export -- 2 host(s), last 4s, all the reports hold," \
        "export's header the same" || return 1
}

test_export_with_a_matrix_leaves_out_a_host_not_in_it() {
    write_matrix alpha beta || return 1
    write_reports
    write_lonely_report
    run_mx export --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" || return 1
    assert_contains "$RUN_OUT" "for hosts not in the matrix: delta.csv" || return 1
    assert_not_contains "$RUN_OUT" "mx_request_gbps	delta	" "delta is not exported" || return 1
    assert_contains "$RUN_OUT" "mx_request_gbps	alpha	" || return 1
}

test_summarize_stops_when_collecting_fails() {
    # The hosts have no report to give, so collect fails; the old files in
    # rep/ are not summarised as though they were this run's.
    install_fake_ssh
    write_matrix alpha beta || return 1
    write_reports
    cp rep/alpha.csv "$TEST_TMPDIR/alpha.before"
    run_mx summarize --reports rep --window 0
    assert_status 1 "$RUN_RC" "a failed collect fails the summary" || return 1
    assert_contains "$RUN_OUT" "collecting failed" || return 1
    assert_contains "$RUN_OUT" "--no-collect" "it says how to summarise anyway" || return 1
    assert_not_contains "$RUN_OUT" "REQUESTS" "nothing is summarised" || return 1
    run_mx summarize --no-collect --reports rep --window 0
    assert_status 0 "$RUN_RC" "--no-collect summarises the files as they are" || return 1
    assert_contains "$RUN_OUT" "REQUESTS" || return 1
}

test_export_stops_when_collecting_fails() {
    # As summarize: no host has a report to give, so the old files in rep/
    # are not exported as though they were this run's (MX-031).
    install_fake_ssh
    write_matrix alpha beta || return 1
    write_reports
    echo "before" > results.tsv
    run_mx export --reports rep --window 0 -o results.tsv
    assert_status 1 "$RUN_RC" "a failed collect fails the export" || return 1
    assert_contains "$RUN_OUT" "collecting failed" || return 1
    assert_contains "$RUN_OUT" "--no-collect" "it says how to export anyway" || return 1
    assert_eq "before" "$(cat results.tsv)" "the results file is not touched" || return 1
    run_mx export --no-collect --reports rep --window 0 -o results.tsv
    assert_status 0 "$RUN_RC" "--no-collect exports the files as they are" || return 1
    assert_contains "$(cat results.tsv)" "mx_pps" || return 1
}

# cell GRID SRC DST -- one cell of a grid CSV.
cell() {
    python3 - "$1" "$2" "$3" <<'EOF'
import csv, sys
rows = list(csv.reader(open(sys.argv[1], newline="")))
col = rows[0].index(sys.argv[3])
print([r for r in rows if r[0] == sys.argv[2]][0][col])
EOF
}

# A layered pair: three intervals sent at 1000 pps, then one that holds only
# what was in flight at the layer switch. Nothing alpha asks beta is lost;
# beta -> alpha loses one request in ten on the way out.
write_layered_reports() {
    mkdir -p rep
    local h peer in1 in4 out1 out4 t
    for h in alpha beta; do
        # in*: requests arriving here; out*: replies to its own.
        if [ "$h" = alpha ]; then
            peer=beta; in1=880.0 in4=60.0 out1=980.0 out4=60.0
        else
            peer=alpha; in1=980.0 in4=60.0 out1=880.0 out4=60.0
        fi
        {
            echo "$REPORT_HEAD"
            for t in 1000 1002 1004; do
                echo "$t,$h,tx,$peer,64,64,1000.0,1000.0,0.5,$out1,0.5,,100,90,400,900,,,,,0"
                echo "$t,$h,rx,$peer,64,64,,$in1,0.5,$in1,0.5,,,,,,,,,,"
                echo "$t,$h,host,*,64,64,1000.0,1000.0,0.5,$out1,0.5,,,90,400,,10.0,20.0,30.0,1,0"
            done
            echo "1006,$h,tx,$peer,64,64,,,,$out4,0.0,,100,90,400,900,,,,,0"
            echo "1006,$h,rx,$peer,64,64,,$in4,0.0,$in4,0.0,,,,,,,,,,"
            echo "1006,$h,host,*,64,64,0.0,0.0,0.0,$out4,0.0,,,90,400,,10.0,20.0,30.0,1,1"
        } > "rep/$h.csv"
    done
}

test_layered_grids_agree_with_worst_flows() {
    # MX-029: the replies after a switch come in a row with nothing sent,
    # so a mean over the rows invented loss, and halved what was delivered.
    write_matrix alpha beta gamma
    run_mx gen --servers servers.txt --pps 1000 --peers 1 --dwell 6
    write_layered_reports
    run_mx summarize --no-collect --reports rep --window 0 --grid g
    assert_status 0 "$RUN_RC" || return 1
    assert_eq "0.0" "$(cell g/loss_grid.csv alpha beta)" \
        "a flow with drain rows and no loss" || return 1
    assert_eq "1000.0" "$(cell g/delivered_grid.csv alpha beta)" \
        "every request sent was delivered" || return 1
    assert_eq "10.0" "$(cell g/loss_grid.csv beta alpha)" "real loss stays" || return 1
    assert_eq "900.0" "$(cell g/delivered_grid.csv beta alpha)" || return 1
    assert_contains "$RUN_OUT" "beta -> alpha: 1.0 kpps sent, 900 pps back (90.0%)  forward 90.0%" \
        "and WORST FLOWS says the same" || return 1
    assert_not_contains "$RUN_OUT" "alpha -> beta:" || return 1
}

test_full_mesh_grids_are_means_as_before() {
    write_matrix alpha beta
    write_reports
    run_mx summarize --no-collect --reports rep --window 0 --grid g
    assert_status 0 "$RUN_RC" || return 1
    assert_eq "5.0" "$(cell g/loss_grid.csv alpha beta)" || return 1
    assert_eq "1950.0" "$(cell g/delivered_grid.csv alpha beta)" || return 1
    assert_eq "0.0" "$(cell g/loss_grid.csv beta alpha)" || return 1
    assert_eq "1000.0" "$(cell g/delivered_grid.csv beta alpha)" || return 1
}

run_test test_export_declares_and_files_every_host_overlay
run_test test_export_computes_what_summarize_prints
run_test test_export_does_not_average_a_blank_cell_as_zero
run_test test_export_names_the_hosts_that_said_nothing
run_test test_export_folds_flows_into_the_headline_overlays
run_test test_export_keeps_per_peer_overlays_for_a_layered_run
run_test test_export_raw_gives_one_sample_per_interval
run_test test_export_window_keeps_only_recent_intervals
run_test test_export_maps_host_names_onto_the_layout
run_test test_export_splits_loss_into_the_leg_that_lost_it
run_test test_export_measures_only_while_every_agent_ran
run_test test_export_keeps_the_loss_of_a_host_that_died_early
run_test test_export_invents_no_zero_for_a_receive_side_nobody_measured
run_test test_export_reports_a_rotation_that_has_not_come_round_yet
run_test test_export_raw_still_carries_the_derived_overlays
run_test test_export_scales_every_host_against_the_fleet_median
run_test test_export_needs_a_fleet_before_it_reports_a_fleet_median
run_test test_export_measures_against_the_nic_when_told_its_rate
run_test test_export_tells_going_quiet_apart_from_never_starting
run_test test_export_says_why_an_overlay_is_missing
run_test test_export_header_says_what_the_numbers_are_of
run_test test_export_refuses_a_field_that_would_break_the_line
run_test test_export_json_is_one_object_per_line
run_test test_export_json_is_json_on_every_line
run_test test_export_raw_carries_the_mean_and_max_rtt
run_test test_export_appends_a_run_to_an_existing_results_file
run_test test_export_says_where_to_look_when_there_is_nothing
run_test test_export_of_a_real_run
run_test test_summarize_leaves_out_a_report_for_a_host_not_in_the_matrix
run_test test_export_with_a_matrix_leaves_out_a_host_not_in_it
run_test test_summarize_stops_when_collecting_fails
run_test test_the_summary_header_gives_the_span_it_summarised
run_test test_export_stops_when_collecting_fails
run_test test_layered_grids_agree_with_worst_flows
run_test test_full_mesh_grids_are_means_as_before
report_tests
