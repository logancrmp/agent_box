# agent_box shell integration.
#
# A function rather than `alias ab='. ab'`: both run in the current shell, so `cd`
# persists either way, but an alias to `source` breaks compdef — zsh would try to
# complete `source` instead of `ab`.
#
# No environment variables, no eval of generated code, no temp files. The binary is
# asked for a fact by command substitution and the shell does the `cd` itself.
#
# Every command here is prefixed with `builtin` or `command`. zsh expands aliases when
# a function is *parsed*, so a user alias like `cd='mycd'` would otherwise be baked
# into this body at definition time and silently swallow the path. The rc block also
# evals this with `no_aliases` set, which fixes it at the source; the prefixes are
# belt and braces for anyone who evals it by hand.

ab() {
  emulate -L zsh
  case "$1" in
    new)
      local name
      name="$(command agent_box new "${@:2}" --print-name)" || return $?
      [[ -n "$name" ]] || return 0            # cancelled, or --no-launch
      ab resume "$name"
      ;;
    resume)
      if [[ -z "$2" ]]; then
        command agent_box resume                # picker; it prints what to run next
        return $?
      fi
      local dir
      dir="$(command agent_box path "$2")" || return $?
      builtin cd -- "$dir" || return $?
      command agent_box resume "$2"
      ;;
    cd)
      # The picker (if any) draws on stderr, so it survives this substitution; only
      # the chosen path comes back on stdout.
      local dir
      dir="$(command agent_box cd "${@:2}")" || return $?
      [[ -n "$dir" ]] || return 0             # cancelled
      builtin cd -- "$dir"
      ;;
    *)
      command agent_box "$@"
      ;;
  esac
}
