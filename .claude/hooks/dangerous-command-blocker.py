#!/usr/bin/env python3
"""PreToolUse hook: block dangerous shell commands.
Adapted from claude-code-templates/dangerous-command-blocker for RAG-HP-PUB.
"""
import json
import os
import re
import shlex
import sys
import tempfile

# Level 1: Catastrophic — always block
CATASTROPHIC = [
    # rm on root, on a top-level system directory, or on home. Any flag order or
    # spelling. The lookahead means "the target ends here": it must NOT swallow
    # `rm -rf /tmp/build` nor `rm -rf /d/DevHellopro/Worktrees/feature-x`
    # (worktrees are created and removed on every feature), but it MUST still
    # fire on `/etc`, `/usr`, `/home/*` and on `$(rm -rf /)`.
    # Anchoring on the bare slash alone is not enough — that was a real
    # regression: it let `rm -rf /etc` through.
    r'''\brm\s+(-[-a-zA-Z]+\s+)*/+(?=[\s;)|&*'"]|$)''',
    r'''\brm\s+(-[-a-zA-Z]+\s+)*/(bin|boot|dev|etc|home|lib|lib64|opt|proc'''
    r'''|root|sbin|srv|sys|usr|var)/?(?=[\s;)|&*'"]|$)''',
    r'''\brm\s+(-[-a-zA-Z]+\s+)*~/?(?=[\s;)|&*'"]|$)''',
    # a dot-directory directly under home: ~/.ssh, ~/.aws, ~/.config ...
    r'''\brm\s+(-[-a-zA-Z]+\s+)*~/\.[-\w.]+/?(?=[\s;)|&*'"]|$)''',
    r'rm\s+-rf\s+\*',                             # rm -rf *
    # PowerShell: wipe a drive. No `$` anchor -- trailing arguments (-Confirm:$false)
    # are the dominant form and used to disarm it.
    r'Remove-Item\s+(-\w+\s+)*[A-Za-z]:[\\/]?(?=\s|$)',
    r'\brd\s+/s\b',                                # cmd: recursive dir delete
    r'\bdel\s+/[fsq]\b',                           # cmd: forced delete
    r'\bFormat-Volume\b',                          # PowerShell: format
    r'\bdd\b[^;|&]*\bof=/dev/',                        # dd to device
    r'\bmkfs\b',                                   # format filesystem
    r'\bmkswap\b',                                 # create swap
    r'\bfdisk\b',                                  # partition editor
    r':\(\)\s*\{\s*:\|:\s*&\s*\}\s*;:',          # fork bomb
    r'>\s*/dev/sd[a-z]',                           # write to disk device
    r'chmod\s+777\s+/',                            # chmod 777 root
    r'git\s+reset\s+--hard\s+HEAD~',             # destructive git reset
]

# Level 1-bis: Force push — block.
# Anchored on "git push" so the pattern cannot leak onto unrelated commands, and
# [^;|&]* keeps it inside a single command of a compound line. Replaces the two
# inline `if: Bash(git push *-f*)` hooks that used to live in settings.json: the
# `if` filter is documented as best-effort and fails OPEN on $(), backticks or
# $VAR, so those hooks denied unrelated commands while letting the real thing by.
# Matched per FRAGMENT and anchored at its start, so that a command which merely
# MENTIONS the string (grep, echo, a doc edit) is not refused -- that is the very
# class of false positive this file exists to avoid.
FORCE_PUSH = [
    r'''^\s*git\s+(-C\s+\S+\s+)?push\b[^;|&]*\s(--force\b|--force-with-lease\b|-f\b)''',
    # refspec force: git push origin +main
    r'''^\s*git\s+(-C\s+\S+\s+)?push\b[^;|&]*\s\+\S''',
]

# Whitelist: recoverable removals, allowed despite matching CRITICAL_PATHS.
# `git rm` on a tracked file is undoable (git checkout / git revert); plain `rm`
# is not. Without this, routine config work on .claude/ or protos/ is blocked.
WHITELIST = [
    r'\bgit\s+rm\b',
]

# A consumed resume prompt is retired by a MOVE into reprises/clos/ (rules-ondemand/
# actions-a-faire-champs.md, § Reprise). The agent memory lives under
# ~/.claude/projects/<p>/memory/, so the `.claude/` rule refused every such move
# spelled with a literal path (A513). Allowed: mv / Move-Item whose operands ALL stay
# inside a reprises/ directory. A removal there stays refused.
REPRISES_DIR = r'\.claude/projects/[^/\s]+/memory/reprises/'


def is_reprises_move(fragment):
    """True when the fragment only moves files within a memory reprises/ directory."""
    try:
        tokens = shlex.split(fragment)
    except ValueError:
        return False
    if not tokens or tokens[0].lower() not in ('mv', 'move-item'):
        return False
    operands = [t for t in tokens[1:] if not t.startswith('-')]
    return bool(operands) and all(
        re.search(REPRISES_DIR, t, re.IGNORECASE) and '..' not in t for t in operands
    )


def is_whitelisted(fragment):
    """Recoverable operation on a critical path: allowed despite CRITICAL_PATHS."""
    return (any(re.search(wp, fragment, re.IGNORECASE) for wp in WHITELIST)
            or is_reprises_move(fragment))

# Level 2: Critical path protection — block
CRITICAL_PATHS = [
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*\.claude/',                      # .claude/ directory
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*\.git/',                         # .git directory
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*\.env($|\s)',                    # .env files
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*docker-compose\.yml',            # compose file
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*Cargo\.toml',                    # Rust manifest
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*requirements\.txt',              # Python deps
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*package\.json',                  # Node.js manifest
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*package-lock\.json',             # Node.js lockfile
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*protos/',                        # Proto definitions
    r'\b(rm|mv|rmdir|del|Remove-Item|Move-Item)\s+[^;|&]*libs/common-utils/',             # Shared Python lib
]

# Level 3: Suspicious — warn only
SUSPICIOUS = [
    r'rm\s+.*\*',                                  # rm with wildcards
    r'find\s+.*-delete',                           # find -delete
    r'xargs\s+rm',                                 # piped rm
    r'git\s+clean\s+-[a-zA-Z]*f',                 # git clean -f
    r'git\s+checkout\s+--\s+\.',                   # git checkout -- .
    r'DROP\s+(TABLE|DATABASE)',                     # SQL destructive
    r'TRUNCATE\s+TABLE',                           # SQL truncate
]


def fragments(command):
    """Split a compound line into the individual commands it runs.

    CRITICAL_PATHS is matched per fragment so that a whitelisted `git rm` in one
    command cannot excuse a plain `rm` in the next: `git rm README.md && rm -rf
    .claude/` must still be refused.
    """
    return re.split(r';|&&|\|\||\|', command)


def strip_commit_message(command):
    """Drop a commit message BODY, which is an argument and never executes.

    Commit messages routinely quote dangerous patterns ("rm -rf /", "mkfs")
    while running nothing, and scanning them produced false denials.

    Everything stripped here is anchored to the `-m` flag on purpose. An earlier
    version stripped any quoted-delimiter heredoc, which was WRONG: `bash <<'EOF'`
    EXECUTES its body -- the quoted delimiter suppresses interpolation, not
    execution -- so that version let an entire script through unscanned.
    """
    # -m followed by a PowerShell literal here-string
    command = re.sub(r"-m\s+@'.*?'@", ' ', command, flags=re.DOTALL)
    # -m "$(cat <<'EOF' ... EOF)" — the heredoc feeds git, not a shell
    command = re.sub(r"""-m\s+"?\$\(\s*cat\s*<<-?\s*'(\w+)'.*?^\1\s*\)"?""",
                     ' ', command, flags=re.DOTALL | re.MULTILINE)
    # -m 'single quoted'
    command = re.sub(r"-m\s+'[^']*'", ' ', command, flags=re.DOTALL)
    # -m "double quoted", only when it cannot interpolate
    command = re.sub(r'-m\s+"[^"$`]*"', ' ', command, flags=re.DOTALL)
    return command


# Level 1-ter: git commands that throw away uncommitted work (A982).
# Refused in a MAIN checkout, shared by parallel sessions: `reset --hard`, and
# `checkout`/`restore` of the whole tree. Refused everywhere: `stash drop|clear`,
# since the stash is common to every worktree of a repo. Allowed in a linked
# worktree and in a throwaway repo under the temp directory. Paths named one by
# one (`checkout -- <file>`) only warn: documented procedures rely on them.
# A guard against slips, not a security boundary: `bash -c "..."`, a git alias or
# a script file are not analysed.
COMMAND_PREFIXES = {'sudo', 'env', 'time', 'then', 'do', 'else', '!', '{', '&', 'command'}
CD_COMMANDS = {'cd', 'pushd', 'set-location', 'push-location', 'sl'}
WHOLE_TREE = {'.', './', ':/', '*'}
# Repos cloned in bench data or in a job folder are throwaway copies, like temp.
THROWAWAY = re.compile(r'[\\/](banc_selecteurs_data|[.]claude.jobs)[\\/]', re.IGNORECASE)
ASSIGNMENT = re.compile(r'''^\s*(?:export\s+)?\$?(\w+)\s*=\s*("[^"]*"|'[^']*'|\S*)\s*$''')
VARIABLE = re.compile(r'\$\{?(\w+)\}?')


def strip_heredocs(command):
    """Drop heredoc bodies that are data; keep those fed to a shell, which run."""
    kept, delimiter = [], None
    for line in command.split('\n'):
        if delimiter is not None:
            if line.strip() == delimiter:
                delimiter = None
            continue
        kept.append(line)
        match = re.search(r'''<<-?\s*(['"]?)(\w+)\1''', line)
        if match and not re.search(r'\b(bash|sh|zsh)\b[^|;&]*<<', line):
            delimiter = match.group(2)
    return '\n'.join(kept)


def shell_steps(command):
    """Yield each simple command, and '(' / ')' markers, ignoring quoted text."""
    current, quote, i = '', None, 0
    while i < len(command):
        char = command[i]
        if quote:
            quote = None if char == quote else quote
            current += char
        elif char in '\'"':
            quote = char
            current += char
        elif char in ';|&\n()':
            yield current
            current = ''
            if char in '()':
                yield char
        else:
            current += char
        i += 1
    yield current


def step_words(step):
    """Words of a simple command, without quotes, assignments nor prefixes."""
    words = [w.replace('"', '').replace("'", '')
             for w in re.findall(r'''(?:[^\s'"]|'[^']*'|"[^"]*")+''', step)]
    while words:
        if words[0].lower() in COMMAND_PREFIXES or re.match(r'^\w+=', words[0]):
            words = words[1:]
        elif words[0] == 'timeout':
            words = words[1:]
            while words and (words[0].startswith('-') or re.match(r'^\d', words[0])):
                words = words[1:]
        else:
            break
    return words


def expand(text, variables):
    """Replace the shell variables whose value is known."""
    return VARIABLE.sub(lambda m: variables.get(m.group(1), m.group(0)), text)


def resolve_dir(base, target, variables):
    """Absolute directory, or None when it depends on an unknown shell variable."""
    target = expand(target, variables)
    if base is None and not re.match(r'^(/|~|[A-Za-z]:)', target):
        return None
    if '$' in target or '`' in target:
        return None
    target = os.path.expanduser(target)
    if os.name == 'nt':
        if re.match(r'^/tmp(/|$)', target):
            target = tempfile.gettempdir() + target[4:]
        target = re.sub(r'^/([A-Za-z])(?=/|$)', r'\1:/', target)
    return os.path.normpath(os.path.join(base or '', target))


def checkout_kind(directory):
    """'main', 'worktree', 'temp' (throwaway repo), 'none', or 'unknown'."""
    if directory is None:
        return 'unknown'
    current = directory
    while True:
        git = os.path.join(current, '.git')
        if os.path.isfile(git):
            return 'worktree'
        if os.path.isdir(git):
            temp = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
            here = os.path.normcase(os.path.realpath(current))
            throwaway = here.startswith(temp + os.sep) or THROWAWAY.search(here)
            return 'temp' if throwaway else 'main'
        parent = os.path.dirname(current)
        if parent == current:
            return 'none'
        current = parent


def discarded_work(words):
    """What a git command discards: 'tree', 'stash', 'paths', or None."""
    if not words:
        return None
    sub, args = words[0], words[1:]
    options = {a for a in args if a.startswith('-')}
    paths = args[args.index('--') + 1:] if '--' in args else [a for a in args if a not in options]
    if sub == 'reset' and '--hard' in options:
        return 'tree'
    if sub == 'stash' and args and args[0] in ('drop', 'clear'):
        return 'stash'
    if sub == 'checkout':
        if WHOLE_TREE & set(paths):
            return 'tree'
        return 'paths' if '--' in args and paths else None
    if sub == 'restore':
        if options & {'--staged', '-S'} and not options & {'--worktree', '-W'}:
            return None
        return 'tree' if WHOLE_TREE & set(paths) else 'paths'
    return None


def discard_verdict(command, cwd, kind_of=checkout_kind):
    """('deny'|'warn'|None, message) for the first command that discards work."""
    here, stack, warning = cwd, [], None
    variables = {'HOME': os.path.expanduser('~')}
    for step in shell_steps(strip_heredocs(command)):
        if step == '(':
            stack.append(here)
            continue
        if step == ')':
            here = stack.pop() if stack else here
            continue
        assigned = ASSIGNMENT.match(step)
        if assigned:
            variables[assigned.group(1)] = expand(assigned.group(2).strip('"' + "'"), variables)
            continue
        words = step_words(step)
        if not words:
            continue
        if words[0].lower() in CD_COMMANDS:
            targets = [w for w in words[1:] if not w.startswith('-')]
            here = resolve_dir(here, targets[0], variables) if targets else here
            continue
        if words[0].lower() not in ('git', 'git.exe'):
            continue
        rest, where = words[1:], here
        while rest and rest[0].startswith('-'):
            if rest[0] == '-C' and len(rest) > 1:
                where = resolve_dir(where, rest[1], variables)
            rest = rest[2:] if rest[0] in ('-C', '-c', '--git-dir', '--work-tree') else rest[1:]
        lost = discarded_work(rest)
        if lost is None:
            continue
        kind = kind_of(where)
        text = step.strip()
        if lost == 'paths':
            if kind in ('main', 'unknown'):
                warning = ('Uncommitted changes in these paths are lost for good. Run '
                           f'`git diff -- <paths>` first if it was not done: {text}')
            continue
        if kind in ('temp', 'none') or (kind == 'worktree' and lost == 'tree'):
            continue
        reason = ('the stash is shared by every worktree' if lost == 'stash'
                  else 'target directory unreadable, write its path literally' if kind == 'unknown'
                  else 'main checkout, shared with other sessions')
        return 'deny', (f'BLOCKED: this discards uncommitted work ({reason}). Work in a worktree, '
                        f'or ask the user to run it: {text}')
    return ('warn', warning) if warning else (None, None)


def main():
    hook_input = json.loads(sys.stdin.read())
    tool_input = hook_input.get('tool_input', {})
    command = tool_input.get('command', '')

    if not command:
        sys.exit(0)

    command = strip_commit_message(command)

    def deny(reason):
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason
        }}))
        sys.exit(2)

    # Level 1: Catastrophic
    for pattern in CATASTROPHIC:
        if re.search(pattern, command, re.IGNORECASE):
            deny(f"BLOCKED: Catastrophic command detected: {command}")

    # Level 1-bis: Force push (per fragment, anchored at its start)
    for pattern in FORCE_PUSH:
        for fragment in fragments(command):
            if re.search(pattern, fragment, re.IGNORECASE):
                deny("BLOCKED: Force push. Use a regular push, or ask the user "
                     f"for explicit permission: {fragment.strip()}")

    # Level 1-ter: git commands that discard uncommitted work
    verdict, message = discard_verdict(command, hook_input.get('cwd') or os.getcwd())
    if verdict == 'deny':
        deny(message)

    # Level 2: Critical paths (recoverable removals are whitelisted, per fragment)
    for pattern in CRITICAL_PATHS:
        for fragment in fragments(command):
            if re.search(pattern, fragment, re.IGNORECASE):
                if is_whitelisted(fragment):
                    continue
                deny(f"BLOCKED: Command targets critical path: {fragment.strip()}")

    # Level 3: Suspicious (warn only)
    for pattern in SUSPICIOUS:
        if re.search(pattern, command, re.IGNORECASE):
            print(f"WARNING: Suspicious command pattern: {command}", file=sys.stderr)
            break

    # stderr of an accepted command is not shown to the agent: use the context
    if verdict == 'warn':
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": f"WARNING: {message}"
        }}))

    sys.exit(0)


if __name__ == '__main__':
    main()
