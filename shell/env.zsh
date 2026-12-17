# multica-t3-bridge shell env hook (sourced via a single line in ~/.zshenv).
# Restores per-task MULTICA_* environment variables inside T3 Code runs without
# touching normal interactive shells or failing under `set -u` (nounset).

_multica_t3_load_env() {
  [[ -n "${_MULTICA_T3_ENV_LOADED:-}" ]] && return 0
  local env_dir="${MULTICA_T3_BRIDGE_STATE_DIR:-$HOME/.local/state/multica-t3-bridge}/env"
  [[ -d "$env_dir" ]] || return 0
  if [[ "${PWD:-}" == *"/multica_workspaces/"* || -n "${T3CODE_THREAD_ID:-}" ]]; then
    # Ensure ~/.local/bin (where the optional `multica` shim lives) precedes Homebrew
    # even in non-interactive `zsh -c` shells that skip ~/.zshrc.
    if [[ -d "$HOME/.local/bin" && ":${PATH:-}:" != ":$HOME/.local/bin:"* ]]; then
      export PATH="$HOME/.local/bin:${PATH:-}"
    fi
    () {
      (( $# > 0 )) || return 0
      local hook_bin="${MULTICA_T3_ENV_HOOK_BIN:-$HOME/.local/bin/multica-t3-env-hook}"
      [[ -x "$hook_bin" ]] || return 0
      local _out
      _out="$("$hook_bin" 2>/dev/null)"
      if [[ -n "$_out" ]]; then
        eval "$_out"
        _MULTICA_T3_ENV_LOADED=1
      fi
    } "$env_dir"/*.json(N)
  fi
}

_multica_t3_load_env
typeset -ga chpwd_functions
if (( ${chpwd_functions[(Ie)_multica_t3_load_env]} == 0 )); then
  chpwd_functions+=(_multica_t3_load_env)
fi
