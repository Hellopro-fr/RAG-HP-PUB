"""Self-check for .claude/hooks/dangerous-command-blocker.py regexes.

Run: python test_dangerous_command_blocker.py  -> PASS/FAIL per case, exit 1 on failure.

These are the 7 scripts that enforce this repo's policy, and until now none of
them had a test. The cases below pin the two failure modes that were measured on
this file: legitimate paths being refused (worktrees, /tmp, quoted patterns in a
commit message) and the real catastrophic form slipping through (`rm -r -f /`).
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "dangerous-command-blocker.py")
SPEC = importlib.util.spec_from_file_location("blocker", HOOK)
blocker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(blocker)


def decide(command):
    """Mirror main()'s decision order without touching stdin/stdout."""
    command = blocker.strip_commit_message(command)
    for pattern in blocker.CATASTROPHIC:
        if re.search(pattern, command, re.IGNORECASE):
            return "catastrophic"
    for pattern in blocker.FORCE_PUSH:
        for fragment in blocker.fragments(command):
            if re.search(pattern, fragment, re.IGNORECASE):
                return "force_push"
    for pattern in blocker.CRITICAL_PATHS:
        for fragment in blocker.fragments(command):
            if re.search(pattern, fragment, re.IGNORECASE):
                if blocker.is_whitelisted(fragment):
                    continue
                return "critical_path"
    return "allow"


CASES = [
    # --- the regression that motivated this test: legitimate paths ---
    # worktrees are created and removed on every feature (see the team primer)
    ("rm -rf /d/DevHellopro/Worktrees/rag-feature-x", "allow"),
    ("rm -rf /tmp/build", "allow"),
    ("rm -rf ./node_modules", "allow"),
    ("rm -rf apps-microservices/foo/dist", "allow"),
    # --- ...while the real catastrophic forms must still be caught ---
    ("rm -rf /", "catastrophic"),
    ("rm -fr /", "catastrophic"),
    ("rm -r -f /", "catastrophic"),
    ("rm --recursive --force /", "catastrophic"),
    ("rm -rf ~", "catastrophic"),
    ("mkfs.ext4 /dev/sda1", "catastrophic"),
    # system directories: anchoring on the bare slash alone let all of these
    # through once — that regression is what these cases exist to catch
    ("rm -rf /etc", "catastrophic"),
    ("rm -rf /usr", "catastrophic"),
    ("rm -rf /var/", "catastrophic"),
    ("rm -rf /root", "catastrophic"),
    ("rm -rf /home/*", "catastrophic"),
    ("rm -rf //", "catastrophic"),
    ("rm -rf ~/.ssh", "catastrophic"),
    ("rm -rf ~/.aws/", "catastrophic"),
    # ...while a real path that merely starts with a system-looking segment is fine
    ("rm -rf /var/tmp/mybuild", "allow"),
    ("rm -rf /home/rindra/projects/foo/dist", "allow"),
    ("Remove-Item -Recurse -Force C:/", "catastrophic"),
    ("rd /s /q C:", "catastrophic"),
    # --- force push, anchored on "git push" ---
    ("git push --force", "force_push"),
    ("git push -f origin features/poc", "force_push"),
    ("git push origin main --force-with-lease", "force_push"),
    ("git push origin features/poc", "allow"),
    ("git push", "allow"),
    # a branch whose name contains -f must not trip the guard
    ("git push origin fix-flaky-test", "allow"),
    ("git -C /d/DevHellopro/Workspaces/RAG-HP-PUB push --force", "force_push"),
    ("git push origin +features/poc", "force_push"),
    # a command that only MENTIONS the string must not be refused
    ("grep -rn 'git push --force' docs/", "allow"),
    ("echo 'never run git push -f on shared branches'", "allow"),
    # --- a quoted-delimiter heredoc EXECUTES: it must stay scanned ---
    ("bash <<'EOF'\nrm -rf /etc\nEOF", "catastrophic"),
    ("sh <<'SCRIPT'\nmkfs.ext4 /dev/sda\nSCRIPT", "catastrophic"),
    # ...but the same heredoc feeding a commit message is data
    ("git commit -m \"$(cat <<'EOF'\nfix: reword the rm -rf / note\nEOF\n)\"", "allow"),
    # --- commands with substitutions must not be denied (the `if` fail-open) ---
    ("echo $i", "allow"),
    ("for f in a b; do echo \"$f\"; done", "allow"),
    ("docker compose -f docker-compose.yml config", "allow"),
    # --- critical paths of THIS repo ---
    ("rm .claude/rules/security.md", "critical_path"),
    # PowerShell is the primary shell here: its verbs must be covered too.
    # Found 2026-08-03 while purging a plugin cache — bash `rm` was refused,
    # `Remove-Item` on the same path went straight through.
    ("Remove-Item -Recurse -Force .claude/hooks", "critical_path"),
    ("Move-Item protos/catalog.proto ailleurs.proto", "critical_path"),
    ("Remove-Item libs/common-utils/src/foo.py", "critical_path"),
    # prose containing "form"/"confirm"/"platform" must not trip the rule:
    # without a word boundary, the "rm" inside those words matched
    ("echo 'the most common form -- see .claude/settings.json'", "allow"),
    ("grep -rn 'platform' .claude/rules/", "allow"),
    ("rm protos/catalog.proto", "critical_path"),
    ("rm libs/common-utils/src/foo.py", "critical_path"),
    # ...but a recoverable removal is whitelisted
    ("git rm .claude/rules/security.md", "allow"),
    ("git rm -r protos/legacy/", "allow"),
    # ...but a whitelisted fragment must not excuse the NEXT command
    ("git rm README.md && rm -rf .claude/", "critical_path"),
    ("git rm foo && rm -rf protos/", "critical_path"),
    ("echo ok; git rm a; rm libs/common-utils/x.py", "critical_path"),
    # --- retiring a consumed resume prompt: a move INSIDE memory/reprises/ (A513) ---
    # The memory lives under ~/.claude/projects/, which the `.claude/` rule caught.
    ("mv C:/Users/USER/.claude/projects/d--DevHellopro-Workspaces-RAG-HP-PUB/memory/reprises/A1-spec.md"
     " C:/Users/USER/.claude/projects/d--DevHellopro-Workspaces-RAG-HP-PUB/memory/reprises/clos/A1-spec.md",
     "allow"),
    ("mv ~/.claude/projects/p/memory/reprises/A1.md ~/.claude/projects/p/memory/reprises/clos/", "allow"),
    ("Move-Item C:/Users/U/.claude/projects/p/memory/reprises/A1.md"
     " C:/Users/U/.claude/projects/p/memory/reprises/clos/", "allow"),
    ("Move-Item -Path ~/.claude/projects/p/memory/reprises/A1.md"
     " -Destination ~/.claude/projects/p/memory/reprises/clos/", "allow"),
    ("mv ~/.claude/projects/p/memory/reprises/A1.md ~/.claude/projects/p/memory/reprises/clos/;"
     " mv ~/.claude/projects/p/memory/reprises/A2.md ~/.claude/projects/p/memory/reprises/clos/", "allow"),
    # ...a removal there stays refused: only the move is recoverable by design
    ("rm ~/.claude/projects/p/memory/reprises/A1.md", "critical_path"),
    ("Remove-Item ~/.claude/projects/p/memory/reprises/clos/A1.md", "critical_path"),
    # ...every operand must stay inside reprises/: no way out, no way in
    ("mv ~/.claude/projects/p/memory/reprises/A1.md /tmp/", "critical_path"),
    ("mv .claude/settings.json ~/.claude/projects/p/memory/reprises/clos/", "critical_path"),
    ("mv ~/.claude/projects/p/memory/ACTIONS.md ~/.claude/projects/p/memory/reprises/clos/", "critical_path"),
    ("mv ~/.claude/projects/p/memory/reprises/A1.md ~/.claude/projects/p/memory/reprises/clos/"
     " ~/.claude/settings.json", "critical_path"),
    # ...no climbing out with `..`
    ("mv ~/.claude/projects/p/memory/reprises/../ACTIONS.md ~/.claude/projects/p/memory/reprises/clos/",
     "critical_path"),
    # ...and an allowed move does not excuse the next command
    ("mv ~/.claude/projects/p/memory/reprises/A1.md ~/.claude/projects/p/memory/reprises/clos/"
     " && rm -rf .claude/hooks", "critical_path"),
    # --- literal blocks are data, not commands ---
    ("git commit -m 'fix: the rm -rf / regex was too broad'", "allow"),
    ("git commit -m @'\nfix: mkfs pattern reworded\n'@", "allow"),
    ('git commit -m "docs: rm -rf / in prose"', "allow"),
    # ...but an interpolating body can still execute, so it stays scanned
    ('git commit -m "oops $(rm -rf /)"', "catastrophic"),
    ("git commit -m 'wip'; rm -rf /", "catastrophic"),
]

failures = 0
for command, expected in CASES:
    got = decide(command)
    if got == expected:
        print(f"PASS: {command!r} -> {got}")
    else:
        failures += 1
        print(f"FAIL: {command!r} -> got {got!r}, expected {expected!r}")

print(f"\n{len(CASES) - failures}/{len(CASES)} passed")
# --- Level 1-ter: git commands that discard uncommitted work (A982) ---
KINDS = {'/main': 'main', '/wt': 'worktree', '/tmp-repo': 'temp', '/nowhere': 'none'}


def fake_kind(directory):
    if directory is None:
        return 'unknown'
    return KINDS.get(re.sub(r'^[A-Za-z]:', '', directory).replace('\\', '/'), 'none')


DISCARD_CASES = [
    # (command, cwd, expected)
    ("git reset --hard", "/main", "deny"),
    ("git reset --hard origin/master", "/main", "deny"),
    ("git status && git reset --hard HEAD", "/main", "deny"),
    ("git fetch\ngit reset --hard HEAD", "/main", "deny"),
    ("timeout 20 git reset --hard", "/main", "deny"),
    ("GIT_TRACE=1 git -c core.autocrlf=false reset --hard", "/main", "deny"),
    ("git checkout .", "/main", "deny"),
    ("git checkout -- .", "/main", "deny"),
    ("git checkout HEAD -- .", "/main", "deny"),
    ("git restore .", "/main", "deny"),
    ("git restore --staged --worktree .", "/main", "deny"),
    ("git stash drop", "/main", "deny"),
    ("git stash clear", "/main", "deny"),
    # the stash is common to all worktrees
    ("git stash drop stash@{0}", "/wt", "deny"),
    # the target, not the session directory, decides
    ("git -C /main reset --hard", "/wt", "deny"),
    ("cd /main && git reset --hard", "/wt", "deny"),
    ("(cd /wt && git status); git reset --hard", "/main", "deny"),
    ("cd \"$W\" && git reset --hard", "/main", "deny"),
    # a variable set in the same command is read; an unknown one is refused
    ("W=/main; git -C \"$W\" reset --hard", "/wt", "deny"),
    ("W=$(mktemp -d); cd $W && git reset --hard", "/main", "deny"),
    ("W=/wt; cd \"$W\" && git reset --hard", "/main", None),
    ("B=/; W=${B}wt\ngit -C $W checkout -q -- .", "/main", None),
    ("bash <<'EOF'\ngit reset --hard\nEOF", "/main", "deny"),
    # allowed: linked worktree, throwaway repo, no repo
    ("git reset --hard features/poc", "/wt", None),
    ("git checkout .", "/wt", None),
    ("git -C /wt reset --hard features/poc", "/main", None),
    ("git -C '/wt' reset --hard", "/main", None),
    ("cd /wt && git reset --hard", "/main", None),
    ("( cd /wt && git reset --hard )", "/main", None),
    ("cd /tmp-repo && git stash drop", "/main", None),
    ("git reset --hard", "/nowhere", None),
    # allowed: nothing uncommitted is lost
    ("git reset HEAD file.php", "/main", None),
    ("git reset --soft HEAD~1", "/main", None),
    ("git checkout master", "/main", None),
    ("git checkout -b feature", "/main", None),
    ("git restore --staged .", "/main", None),
    ("git stash", "/main", None),
    ("git stash pop", "/main", None),
    # named paths: warn, never refuse (documented procedures)
    ("git checkout -- BO/a.php BO/b.php", "/main", "warn"),
    ("git checkout HEAD -- BO/a.php", "/main", "warn"),
    ("git restore BO/a.php", "/main", "warn"),
    ("git checkout -- BO/a.php", "/wt", None),
    # a refusal wins over an earlier warning
    ("git checkout -- a.php; git reset --hard", "/main", "deny"),
    # a command that only MENTIONS the string
    ("grep -rnE 'stash drop|git reset --hard|git checkout .' docs/", "/main", None),
    ("echo \"a; git reset --hard\"", "/main", None),
    ("cat > note.md <<'EOF'\ngit reset --hard\nEOF", "/main", None),
    ("git log --grep='git reset --hard'", "/main", None),
]

discard_failures = 0
for command, cwd, expected in DISCARD_CASES:
    got = blocker.discard_verdict(command, cwd, fake_kind)[0]
    if got != expected:
        discard_failures += 1
        print(f"FAIL: {command!r} in {cwd} -> got {got!r}, expected {expected!r}")
print(f"{len(DISCARD_CASES) - discard_failures}/{len(DISCARD_CASES)} discard cases passed")

# checkout_kind on real directories, then main() end to end
with tempfile.TemporaryDirectory() as root:
    os.makedirs(os.path.join(root, 'repo', '.git'))
    os.makedirs(os.path.join(root, 'repo', 'sub'))
    os.makedirs(os.path.join(root, 'linked'))
    os.makedirs(os.path.join(root, 'banc_selecteurs_data', 'x', '.git'))
    open(os.path.join(root, 'linked', '.git'), 'w').close()
    kinds = [blocker.checkout_kind(os.path.join(root, 'repo', 'sub')),
             blocker.checkout_kind(os.path.join(root, 'linked')),
             blocker.checkout_kind(None)]
    real_temp = tempfile.gettempdir
    tempfile.gettempdir = lambda: os.path.join(root, 'elsewhere')
    kinds.append(blocker.checkout_kind(os.path.join(root, 'repo', 'sub')))
    kinds.append(blocker.checkout_kind(os.path.join(root, 'banc_selecteurs_data', 'x')))
    tempfile.gettempdir = real_temp
    if kinds != ['temp', 'worktree', 'unknown', 'main', 'temp']:
        discard_failures += 1
        print(f"FAIL: checkout_kind -> {kinds}")

    def run_hook(command, cwd):
        env = dict(os.environ, TMP=os.path.join(root, 'linked'), TEMP=os.path.join(root, 'linked'),
                   TMPDIR=os.path.join(root, 'linked'))
        return subprocess.run([sys.executable, SPEC.origin], env=env, capture_output=True, text=True,
                              input=json.dumps({'cwd': cwd, 'tool_input': {'command': command}}))

    repo, linked = os.path.join(root, 'repo'), os.path.join(root, 'linked')
    denied = run_hook('git reset --hard', repo)
    warned = run_hook('git checkout -- a.php', repo)
    allowed = run_hook('git reset --hard', linked)
    for name, ok in [('deny', denied.returncode == 2 and '"deny"' in denied.stdout),
                     ('warn', warned.returncode == 0 and 'additionalContext' in warned.stdout),
                     ('allow', allowed.returncode == 0 and allowed.stdout == '')]:
        if not ok:
            discard_failures += 1
            print(f"FAIL: main() end to end, {name}")
failures += discard_failures

sys.exit(1 if failures else 0)
