"""Shell completion templates and their command handlers."""

from core.cli_context import cli as _cli
from core.commands.parser import _ALL_OPTIONS, _COMMAND_SUMMARY, _zsh_option_lines

_POWERSHELL_COMPLETION = """# flint PowerShell completion
# Save to $PROFILE:  flint completions | Out-File -Append $PROFILE
Register-ArgumentCompleter -CommandName flint -Native -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)
    $commands = @('list','flash','bypass-tpm','verify','wipe','backup','clone','queue','flash-all','deploy','doctor','report','completions','scan','launch','help','--version')
    $options  = @(__PS_OPTIONS__)
    try {
        $raw = & flint list --json 2>$null
        $drives = @()
        foreach ($line in $raw) {
            $obj = $line | ConvertFrom-Json
            if ($obj.type -eq 'drives') { $drives = $obj.drives }
        }
    } catch { $drives = @() }
    $serialCandidates = @()
    $modelCandidates  = @()
    foreach ($d in $drives) {
        $serialCandidates += $d.serial
        foreach ($l in $d.letters) { $serialCandidates += $l }
    }
    $tokens = $commandAst.CommandElements | ForEach-Object { $_.ToString() } | Select-Object -Skip 1
    if ($tokens.Count -lt 2) {
        ($commands + $options) |
            Where-Object { $_ -like "$wordToComplete*" } |
            ForEach-Object {
                [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterName', $_)
            }
    } elseif ($tokens[-1] -match '^--') {
        $options |
            Where-Object { $_ -like "$wordToComplete*" } |
            ForEach-Object {
                [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterName', $_)
            }
    } else {
        ($serialCandidates + $modelCandidates) |
            Where-Object { $_ -like "$wordToComplete*" } |
            Sort-Object -Unique |
            ForEach-Object {
                [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_)
            }
    }
}
"""

_POWERSHELL_COMPLETION = _POWERSHELL_COMPLETION.replace(
    "__PS_OPTIONS__", ",".join(f"'{opt}'" for opt in _ALL_OPTIONS)
)

_BASH_COMPLETION = """# flint bash completion
# Save to /etc/bash_completion.d/flint or source from ~/.bashrc
_flint_completions() {
    local cur prev commands options
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    commands='list flash bypass-tpm verify wipe backup clone queue flash-all deploy doctor report completions scan launch help'
    options='__BASH_OPTIONS__'

    if [[ ${cur} == -* ]]; then
        COMPREPLY=( $(compgen -W "${options}" -- ${cur}) )
    elif [[ ${COMP_CWORD} -eq 1 ]]; then
        COMPREPLY=( $(compgen -W "${commands}" -- ${cur}) )
    elif [[ ${prev} == --image || ${prev} == --out || ${prev} == --file ]]; then
        COMPREPLY=( $(compgen -f -- ${cur}) )
    elif [[ ${prev} == --drive || ${prev} == --from || ${prev} == --to ]]; then
        local drives
        drives=$(flint list --json 2>/dev/null | grep -o '"serial":"[^"]*"' | cut -d'"' -f4)
        COMPREPLY=( $(compgen -W "${drives}" -- ${cur}) )
    fi
    return 0
}
complete -F _flint_completions flint
"""

_BASH_COMPLETION = _BASH_COMPLETION.replace(
    "__BASH_OPTIONS__", " ".join(_ALL_OPTIONS)
)

_ZSH_COMPLETION = """# flint zsh completion
# Save to a directory in $fpath (e.g. /usr/local/share/zsh/site-functions/_flint)
#compdef flint

_flint() {
    local -a commands options
    commands=(
__ZSH_COMMANDS__
    )
    options=(
__ZSH_OPTIONS__
    )

    _arguments -C \
        '1:command:->command' \
        '*::arg:->args'

    case $state in
        command)
            _describe 'command' commands
            ;;
        args)
            _describe 'option' options
            ;;
    esac
}

_flint "$@"
"""

_ZSH_COMPLETION = _ZSH_COMPLETION.replace(
    "__ZSH_COMMANDS__",
    "\n".join(
        f"        '{name}:{_COMMAND_SUMMARY[name]}'"
        for name in _COMMAND_SUMMARY
    ),
)

_ZSH_COMPLETION = _ZSH_COMPLETION.replace(
    "__ZSH_OPTIONS__", _zsh_option_lines()
)

def _cmd_completions(opts: dict[str, object]) -> int:
    shell = str(opts.get("shell", "powershell")).lower()
    if shell not in ("powershell", "bash", "zsh"):
        return _cli._result(
            "fail",
            "--shell must be one of powershell, bash, zsh",
            _cli.EXIT_USAGE,
        )
    if shell == "bash":
        script = _cli._BASH_COMPLETION
    elif shell == "zsh":
        script = _cli._ZSH_COMPLETION
    else:
        script = _cli._POWERSHELL_COMPLETION
    if _cli._JSON:
        return _cli._result("ok", script, _cli.EXIT_OK)
    _cli._print(script)
    # L19: every command ends with a RESULT line, text mode included —
    # here it goes to stderr, because stdout is a shell script meant to be
    # redirected verbatim (flint completions bash > flint.sh).
    return _cli._result(
        "ok", f"{shell} completion script", _cli.EXIT_OK, to_stderr=True
    )


def _cmd_launch(opts: dict[str, object]) -> int:
    """Reject an embedded ``launch`` — the real one never reaches the CLI.

    ``flint launch`` is intercepted by the process entry point
    (``main.main``) before the CLI parser runs, because opening the GUI
    must never import ``ui/*`` from ``core/*``. This handler exists only
    so ``launch`` is a known command for help, completions and option
    validation; reaching it means the caller bypassed the launcher
    (an embedder or a test calling ``cli.main(["launch"])`` directly).
    """
    return _cli._result(
        "fail",
        "'flint launch' opens the desktop app; run it from a terminal, not embedded",
        _cli.EXIT_USAGE,
    )

__all__ = ['_BASH_COMPLETION', '_POWERSHELL_COMPLETION', '_ZSH_COMPLETION', '_cmd_completions', '_cmd_launch']
