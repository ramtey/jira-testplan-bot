# shellcheck shell=bash
# Sourced by the qa-runner scripts: loads team-specific values from a local,
# untracked file so the scripts themselves carry none.
#
#   QA_RUNNER_ENV_FILE   default ~/.config/jira-testplan-bot/qa-runner.env
#
# The file holds KEY=VALUE lines (see agents/qa-runner/qa-runner.env.example).
# It is parsed, never executed, and only QA_RUNNER_* / UAT_* keys are read. A
# variable already set in the environment wins over the file, so a caller can
# still override any one value for a single run.

qa_runner_load_env() {
  local file="${QA_RUNNER_ENV_FILE:-$HOME/.config/jira-testplan-bot/qa-runner.env}"
  [[ -f "$file" ]] || return 0
  local line key val
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    line="${line#export }"
    [[ "$line" =~ ^((QA_RUNNER|UAT)_[A-Z0-9_]+)=(.*)$ ]] || continue
    key="${BASH_REMATCH[1]}"; val="${BASH_REMATCH[3]}"
    # One layer of matching quotes, as a shell would strip them.
    if [[ "$val" =~ ^\"(.*)\"$ || "$val" =~ ^\'(.*)\'$ ]]; then val="${BASH_REMATCH[1]}"; fi
    [[ -n "${!key+x}" ]] && continue
    # A leading ~/ means $HOME, as it would in a shell.
    [[ "$val" == \~/* ]] && val="$HOME/${val#\~/}"
    export "$key=$val"
  done < "$file"
}

qa_runner_load_env
