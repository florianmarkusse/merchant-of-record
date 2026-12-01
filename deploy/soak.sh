#!/usr/bin/env bash
#
# The nightly soak (docs/plan-test-setup.md §5): the property tests and
# fuzzers on a large budget, against the last commit on `main`, in a
# worktree of its own with its own test cluster (tests/cluster.py) and its
# own .hypothesis/. A failure sends a Telegram message.
#
#   deploy/soak.sh               run it now (what the timer runs)
#   deploy/soak.sh install       install and start the systemd user timer
#   deploy/soak.sh test-alert    send one test message to the alerts chat
#   deploy/soak.sh what-failed <log>   what an alert says went wrong in a log
#   deploy/soak.sh first-difference <trace> <trace>   where two traces part
#
# Each target gets an example budget, so pytest ends by itself and reports
# with a clean exit code; it stops at its first failure (-x). The time
# limit is only a guard against a hang. (Ending targets by time lost a
# found failure once, and a Ctrl-C did not reliably stop the fuzzers,
# 17-Nov-2026.) Judged by its log: any FAILED line is a failure, else exit
# 0 is a pass, else the run broke (a hang guard hit included). Each failed
# or broken target alerts as soon as it ends, and a run that ends any
# other way (stopped, killed, the script itself failing) alerts on its way
# out: waiting for the end once lost every alert for five nights, when the
# unit's time limit cut each run short (21-Nov-2026 to 25-Nov-2026).
#
# Needs in the repo's .env: TELEGRAM_BOT_API_TOKEN, TELEGRAM_CHAT_ID_ALERTS.
#
# Each run draws one Hypothesis seed for all its targets. Every target log
# opens with it, the commit and the Python and PostgreSQL versions, and every
# alert names it. The same seed on the same commit and budget reruns it:
#   SOAK_SEED=<seed> SOAK_REF=<commit> deploy/soak.sh
# A failure's log and alert also hold its @reproduce_failure blob, which
# replays just that example (on the test function, or on a state machine's
# class). shipment-runs does not use Hypothesis: its log names the run's
# CONCURRENT_SEED, and the alert says there is no blob.
#
# Then the replay check (the conventions' fuzzing.md; tests/replay.py): each
# replay target runs its fuzzer twice on the seed, with a small budget, in two
# processes with different PYTHONHASHSEED, the second with PostgreSQL planning
# its queries without indexes and hashes. Each run writes a trace of its steps
# and of every table after each. Traces that differ fail the target, and are
# kept beside its log.
#
# For checking the soak itself: SOAK_QUICK=1 gives every target 50
# examples (a replay target 20 a run); SOAK_DRY_ALERT=1 prints the alert instead of sending it;
# SOAK_REF=<commit> tests that commit instead of `main`.
set -euo pipefail

# A user unit starts with a minimal PATH; uv lives in ~/.local/bin, and
# node and npm (for `npm ci` and the browser suite's tsc) come from nvm,
# whose script puts its default version on PATH. nvm.sh does not run
# under `set -u` or `set -e`, so both are off while it loads.
export PATH="${HOME}/.local/bin:${PATH}"
NVM_SCRIPT="${NVM_DIR:-$HOME/.nvm}/nvm.sh"
if [ -s "$NVM_SCRIPT" ]; then
  set +eu
  # shellcheck source=/dev/null
  source "$NVM_SCRIPT"
  set -eu
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The worktree the soak tests in, and its logs: outside the repo.
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/mor-soak"
CHECKOUT="${STATE}/checkout"
LOGS="${STATE}/logs"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

# Targets: a name, its example budget (per test), its hang guard, and the
# tests it runs. Plain data. Budgets measured on the laptop: echo, probe
# and properties about 30, 10 and 5 minutes (17-Nov-2026); the duty and
# shipping-price fuzzers about 0.11 s an example, so about 18 minutes each,
# and the quote properties about 1 ms an example, which brings properties
# to about 12 minutes (19-Nov-2026); the API properties about 1 ms an
# example too, about 3 minutes more (19-Nov-2026). The quote-flow fuzzer
# about 0.17 s an example, so about 17 minutes (19-Nov-2026). The payment
# fuzzer about 0.13 s an example, so about 13 minutes, and the payment
# properties about 0.4 ms an example, 2 minutes more (19-Nov-2026). After
# the reach work (docs/plan-architecture.md §10) the payment fuzzer is about
# 0.12 s an example and the order fuzzer about 0.19 s, so about 12 and 19
# minutes (20-Nov-2026). The settlement fuzzer about 0.28 s an example, so
# about 28 minutes; the settlement properties about 0.4 ms an example, about
# 4 minutes more for properties (20-Nov-2026). The bank properties about
# 0.23 ms an example, about 2 minutes more; with the bank the settlement
# fuzzer about 0.4 s an example, so about 40 minutes, its guard 60m
# (25-Nov-2026). The browser smoke suite (tests_browser, its own database
# and server on port 8742; no Hypothesis, so its budget is unused) about
# 15 s (25-Nov-2026). The shipment fuzzer about 0.3 s an example, so about
# 20 minutes (26-Nov-2026), still so with tracking (27-Nov-2026); the
# carrier properties about 0.2 ms an example, about 1 minute more
# (27-Nov-2026). The concurrent shipment runs (tests/concurrent/, no
# Hypothesis: the budget is its number of seeds) about 4.2 s a run, so
# about 21 minutes (27-Nov-2026). Properties took 29 minutes in the nightly
# run of 27-Nov-2026, before the carrier properties, beside other projects'
# soaks, so its guard is 45m; the id properties take about 1 minute more
# (01-Dec-2026). Every
# test file using Hypothesis must be in a target: tests/test_soak_targets.py
# fails otherwise.
TARGETS=(
  "echo-flow|6000|75m|tests/flow/test_echo_flow_fuzz.py"
  "probe-flow|8000|30m|tests/flow/test_probe_flow.py"
  "duty-flow|10000|45m|tests/flow/test_duty_lookup_fuzz.py"
  "shipping-price-flow|10000|45m|tests/flow/test_shipping_price_fuzz.py"
  "quote-flow|6000|45m|tests/flow/test_quote_flow_fuzz.py"
  "payment-flow|6000|45m|tests/flow/test_payment_flow_fuzz.py"
  "order-flow|6000|45m|tests/flow/test_order_flow_fuzz.py"
  "settlement-flow|6000|60m|tests/flow/test_settlement_flow_fuzz.py"
  "shipment-flow|4000|40m|tests/flow/test_shipment_flow_fuzz.py"
  "shipment-runs|300|40m|tests/concurrent/test_shipment_runs.py"
  "browser-smoke|1|10m|tests_browser"
  "properties|100000|45m|tests/money tests/echo/test_events.py tests/messaging/test_facts.py tests/markets/test_markets.py tests/tax/test_tax_paths.py tests/tax/test_duty_modes.py tests/quote/test_quote_properties.py tests/api/test_api_properties.py tests/checkout/test_addresses.py tests/payments/test_payment_properties.py tests/settlement/test_settlement_properties.py tests/bank/test_bank_properties.py tests/carriers/test_carrier_properties.py tests/test_ids.py tests/test_hypothesis_profiles.py"
)

# Replay targets, in the same shape: every state machine is in one but echo's
# (tests/test_soak_targets.py). The budget is per run: 50 examples took 26 to
# 54 s (01-Dec-2026), so 100 twice about 3 minutes a target and 22 in all.
REPLAY_TARGETS=(
  "probe-replay|100|20m|tests/flow/test_probe_flow.py"
  "duty-replay|100|20m|tests/flow/test_duty_lookup_fuzz.py"
  "shipping-price-replay|100|20m|tests/flow/test_shipping_price_fuzz.py"
  "quote-replay|100|20m|tests/flow/test_quote_flow_fuzz.py"
  "payment-replay|100|20m|tests/flow/test_payment_flow_fuzz.py"
  "order-replay|100|20m|tests/flow/test_order_flow_fuzz.py"
  "settlement-replay|100|20m|tests/flow/test_settlement_flow_fuzz.py"
  "shipment-replay|100|20m|tests/flow/test_shipment_flow_fuzz.py"
)

env_value() {
  # One value from the repo's .env, without sourcing the file.
  local key="$1"
  grep -E "^${key}=" "${REPO}/.env" 2>/dev/null | head -1 | cut -d= -f2- || true
}

send_alert() {
  local text="$1"
  local token chat
  if [ "${SOAK_DRY_ALERT:-}" = "1" ]; then
    echo "--- alert (not sent) ---"
    echo "$text"
    return 0
  fi
  token="$(env_value TELEGRAM_BOT_API_TOKEN)"
  chat="$(env_value TELEGRAM_CHAT_ID_ALERTS)"
  if [ -z "$token" ] || [ -z "$chat" ]; then
    echo "ALERT NOT SENT: TELEGRAM_BOT_API_TOKEN or TELEGRAM_CHAT_ID_ALERTS missing from .env" >&2
    echo "$text" >&2
    return 1
  fi
  # The token goes in the URL; curl's own messages never print it.
  if ! curl -sS --fail --max-time 20 -o /dev/null \
      "https://api.telegram.org/bot${token}/sendMessage" \
      --data-urlencode "chat_id=${chat}" \
      --data-urlencode "text=${text}"; then
    echo "ALERT NOT SENT: Telegram refused or did not answer" >&2
    echo "$text" >&2
    return 1
  fi
}

what_failed() {
  # Every error in a target's log and, under it, its @reproduce_failure line,
  # in the log's order. One failure prints its error as "E   Name: text";
  # several at once are a group, printed as "  | Name: text". A Telegram
  # message holds 4096 characters, so lines are cut, a blob is sent whole or
  # not at all (half a blob is none), and the rest is left to the log.
  # iconv drops a character that a cut split in two.
  awk '
    function add(line) {
      if (used + length(line) > 3000) { dropped = 1; return }
      used += length(line) + 1
      print line
    }
    match($0, /@reproduce_failure\(\047[^\047]*\047, b\047[^\047]*\047\)/) {
      blobs++
      add(substr($0, RSTART, RLENGTH))
      next
    }
    /^(E +| *\| )[A-Za-z_][A-Za-z0-9_.]*(: .|(Error|Exception)$)/ {
      sub(/^(E +| *\| )/, "")
      errors++
      add(substr($0, 1, 200))
      next
    }
    /^E +[^ ]/ && first == "" {
      first = $0
      sub(/^E +/, "", first)
    }
    END {
      if (!errors) print (first == "" ? "no error line in the log" : substr(first, 1, 200))
      if (!blobs) print "no @reproduce_failure line in the log"
      if (dropped) print "more than fits here: see the log"
    }' "$1" | iconv -c -f UTF-8 -t UTF-8
}

first_difference() {
  # Empty when the two traces match; else the first line that differs in each
  # (a missing trace counts as empty) and the steps before it. Hypothesis
  # prints a step's invariants after it, so the last few lines hold the step.
  local first="$1" second="$2"
  touch "$first" "$second"
  if cmp -s "$first" "$second"; then
    return 0
  fi
  local line
  line="$(awk -v first="$first" '
    FILENAME == first { lines[FNR] = $0; count = FNR; next }
    FNR > count || lines[FNR] != $0 { print FNR; found = 1; exit }
    { shared = FNR }
    END { if (!found) print shared + 1 }' "$first" "$second")"
  echo "line ${line}
first:  $(sed -n "${line}p" "$first" | cut -c1-300)
second: $(sed -n "${line}p" "$second" | cut -c1-300)
after:"
  head -n "$((line - 1))" "$first" | grep -E '^(state[ .]|Draw )' | tail -10 | cut -c1-200 || true
}

prepare_checkout() {
  mkdir -p "$STATE" "$LOGS"
  if [ ! -d "$CHECKOUT" ]; then
    git -C "$REPO" worktree add --detach "$CHECKOUT" "${SOAK_REF:-main}" >/dev/null
  fi
  git -C "$CHECKOUT" checkout --quiet --detach "${SOAK_REF:-main}"
  if ! command -v npm >/dev/null; then
    CURRENT="preparing the checkout: npm not on PATH (nvm missing?)"
    return 127
  fi
  (cd "$CHECKOUT" && uv sync --quiet && npm ci --silent)
}

# Set by run_soak, read by the exit trap: where an unfinished run stopped.
CURRENT="preparing the checkout"
DONE=()
FINISHED=0

alert_unfinished() {
  local code=$?
  if [ "$FINISHED" = 1 ]; then
    return
  fi
  send_alert "MoR soak stopped before the end (exit ${code}) while ${CURRENT}.
Finished: ${DONE[*]:-none}" || true
}

run_soak() {
  trap alert_unfinished EXIT
  # A signal ends the script through the exit trap; bash runs it once the
  # running target, which got the signal too, has ended.
  trap 'exit 143' TERM INT HUP
  prepare_checkout
  # The targets of the commit under test, not this copy's: the timer runs
  # the working tree's script, and a target it named for uncommitted test
  # files broke two targets against `main` (20-Nov-2026).
  # shellcheck source=/dev/null
  source <(sed -n '/^TARGETS=($/,/^)$/p' "${CHECKOUT}/deploy/soak.sh")
  # None in a commit from before the replay check.
  REPLAY_TARGETS=()
  # shellcheck source=/dev/null
  source <(sed -n '/^REPLAY_TARGETS=($/,/^)$/p' "${CHECKOUT}/deploy/soak.sh")
  local commit stamp seed versions failures=()
  commit="$(git -C "$CHECKOUT" rev-parse --short HEAD)"
  stamp="$(date -u +%Y-%m-%dT%H%M%SZ)"
  seed="${SOAK_SEED:-$(od -An -N4 -tu4 /dev/urandom | tr -d ' ')}"
  # A replay on other versions that takes other steps is rerun on these.
  CURRENT="reading the Python and PostgreSQL versions"
  versions="$(cd "$CHECKOUT" && uv run python -V)"
  # Started here, so the version is the running server's.
  versions="${versions}, PostgreSQL $(cd "$CHECKOUT" && uv run python -m tests.cluster)"
  echo "seed ${seed} on ${commit}, ${versions}"
  for target in "${TARGETS[@]}"; do
    IFS='|' read -r name examples guard paths <<<"$target"
    if [ "${SOAK_QUICK:-}" = "1" ]; then
      examples=50
    fi
    local log="${LOGS}/${stamp}-${name}.log"
    local code=0
    CURRENT="running ${name} (log ${log}, seed ${seed})"
    echo "soak ${name} on ${commit}, seed ${seed}, ${examples} examples, ${versions}" >"$log"
    # Each fuzzer writes how far its runs went (docs/plan-architecture.md §10);
    # the tables go at the end of the target's log.
    rm -rf "${CHECKOUT}/.hypothesis/reach"
    # The seed after pyproject's fixed one (addopts), so it wins.
    # shellcheck disable=SC2086  # paths is a list of words on purpose
    (cd "$CHECKOUT" && HYPOTHESIS_PROFILE=soak \
      SOAK_EXAMPLES="$examples" timeout "$guard" \
      uv run pytest -x -q -rf -p no:cacheprovider --hypothesis-seed="$seed" \
      $paths) >>"$log" 2>&1 || code=$?
    cat "${CHECKOUT}/.hypothesis/reach/"*.txt >>"$log" 2>/dev/null || true
    local outcome="broken"
    if grep -q '^FAILED ' "$log"; then
      outcome="failed"
    elif [ "$code" = 0 ]; then
      outcome="pass"
    fi
    local found=""
    case "$outcome" in
      pass) echo "${name}: pass (exit ${code}), log ${log}" ;;
      failed)
        echo "${name}: FAILED, log ${log}"
        found="${name} (seed ${seed}) found a failure in $(grep -m1 '^FAILED ' "$log" | cut -d' ' -f2 | cut -c1-200 || true)
$(what_failed "$log" || true)
log: ${log}"
        ;;
      *)
        echo "${name}: BROKEN (exit ${code}), log ${log}"
        found="${name} (seed ${seed}) did not run properly (exit ${code}): $(tail -1 "$log" | cut -c1-300 || true)
log: ${log}"
        ;;
    esac
    DONE+=("${name}")
    if [ -n "$found" ]; then
      failures+=("${name}")
      # Sent now, not at the end: the run may never get there.
      send_alert "MoR soak on ${commit}: ${found}" || true
    fi
  done
  for target in "${REPLAY_TARGETS[@]}"; do
    IFS='|' read -r name examples guard paths <<<"$target"
    if [ "${SOAK_QUICK:-}" = "1" ]; then
      examples=20
    fi
    local log="${LOGS}/${stamp}-${name}.log"
    local traces=("${LOGS}/${stamp}-${name}-1.trace" "${LOGS}/${stamp}-${name}-2.trace")
    local codes=(0 0)
    CURRENT="running ${name} (log ${log}, seed ${seed})"
    echo "replay ${name} on ${commit}, seed ${seed}, ${examples} examples, ${versions}" >"$log"
    for run in 0 1; do
      local differs=("PYTHONHASHSEED=$((run + 1))")
      if [ "$run" = 1 ]; then
        differs+=("REPLAY_OTHER_PLANS=1")
      fi
      echo "--- ${differs[*]}" >>"$log"
      # shellcheck disable=SC2086
      (cd "$CHECKOUT" && env "${differs[@]}" HYPOTHESIS_PROFILE=replay \
        SOAK_EXAMPLES="$examples" REPLAY_TRACE="${traces[$run]}" timeout "$guard" \
        uv run pytest -x -q -rf -p no:cacheprovider --hypothesis-seed="$seed" \
        $paths) >>"$log" 2>&1 || codes[run]=$?
    done
    local difference found=""
    difference="$(first_difference "${traces[@]}")"
    if [ -n "$difference" ]; then
      echo "--- the traces differ: ${difference}" >>"$log"
      echo "${name}: DID NOT REPLAY, log ${log}"
      found="${name} (seed ${seed}) did not replay: ${difference}
log: ${log}"
    elif grep -q '^FAILED ' "$log"; then
      # The same failure in both runs: the target's own soak finds it too.
      echo "${name}: FAILED, log ${log}"
      found="${name} (seed ${seed}) found a failure in $(grep -m1 '^FAILED ' "$log" | cut -d' ' -f2 | cut -c1-200 || true)
$(what_failed "$log" || true)
log: ${log}"
    elif [ "${codes[*]}" != "0 0" ] || ! grep -q '^table ' "${traces[0]}"; then
      # Two runs that wrote nothing compare equal.
      echo "${name}: BROKEN (exits ${codes[*]}), log ${log}"
      found="${name} (seed ${seed}) did not run properly (exits ${codes[*]}): $(tail -1 "$log" | cut -c1-300 || true)
log: ${log}"
    else
      echo "${name}: replays ($(wc -l <"${traces[0]}") lines match), log ${log}"
      rm -f "${traces[@]}"
    fi
    DONE+=("${name}")
    if [ -n "$found" ]; then
      failures+=("${name}")
      send_alert "MoR soak on ${commit}: ${found}" || true
    fi
  done
  FINISHED=1
  if [ "${#failures[@]}" -gt 0 ]; then
    echo "failed: ${failures[*]}"
    return 1
  fi
}

install_timer() {
  mkdir -p "$UNIT_DIR"
  sed "s|@REPO@|${REPO}|g" "${REPO}/deploy/mor-soak.service" >"${UNIT_DIR}/mor-soak.service"
  cp "${REPO}/deploy/mor-soak.timer" "${UNIT_DIR}/mor-soak.timer"
  systemctl --user daemon-reload
  systemctl --user enable --now mor-soak.timer
  systemctl --user list-timers mor-soak.timer --no-pager
}

case "${1:-run}" in
  run) run_soak ;;
  install) install_timer ;;
  what-failed) what_failed "${2:?usage: deploy/soak.sh what-failed <log>}" ;;
  first-difference)
    first_difference "${2:?usage: deploy/soak.sh first-difference <trace> <trace>}" \
      "${3:?usage: deploy/soak.sh first-difference <trace> <trace>}"
    ;;
  test-alert) send_alert "MoR soak: test message from $(hostname). Alerts reach this chat." && echo "sent" ;;
  *)
    echo "usage: deploy/soak.sh [run|install|test-alert|what-failed <log>|first-difference <trace> <trace>]" >&2
    exit 2
    ;;
esac
