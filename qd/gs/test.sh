#!/usr/bin/env bash
# every H5 test at once, each with a server of its own.   ./test.sh [python]
cd "$(dirname "$0")"; P="${1:-python3}"; T=$(mktemp -d); bad=0; pids=()
export HW_SHELF="$T/apps"; mkdir -p "$T/apps"
for t in a_walk b_songs c_midi d_rough e_web f_old_program g_fields h_game i_controller j_station k_lens l_tools m_maker n_not_set_up; do "$P" -W ignore test_h5.py H5.test_$t >"$T/$t" 2>&1 & pids+=($!:$t); done
"$P" try_.py "$T/v" >"$T/screens" 2>&1 & pids+=($!:screens)
for x in "${pids[@]}"; do if wait "${x%%:*}"; then echo "ok   ${x##*:}"; else echo "FAIL ${x##*:}"; grep -v "tap \|click \|connected\|gone (" "$T/${x##*:}" | tail -${LINES_SHOWN:-18}; bad=1; fi; done
rm -rf "$T"; exit $bad
