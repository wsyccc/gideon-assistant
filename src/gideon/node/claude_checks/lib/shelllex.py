"""shelllex — shared shell lexing: segments / quotes / heredocs / wrappers / write targets.
Taken over from dev-harness, rules unchanged; see docs/design/claude-checks.md.
"""
from __future__ import annotations

import os
import re
import shlex

# Shell operators (for segmenting); same as the old _OPS of require-dev-review.
OPS = {";", "|", "||", "&", "&&", "(", ")", "|&", ";;", ";&", "\n"}
# Wrapper words before a command: strip to expose the real command position (env/command/sudo/nohup/timeout…).
WRAPPERS = {"env", "command", "exec", "nohup", "builtin", "setsid", "time", "nice", "sudo", "timeout",
            "gtimeout", "stdbuf", "ionice"}
# Wrapper short/long options that **take a value** (the value is the next token, not a command position). See strip_prefix ★.
# ★ One wrong cell = silent fail-open (util-linux `ionice -t` **takes no value**;
#   listed by mistake, the `git` of `ionice -t git commit` is eaten as its value → command position `commit` → three gates blind).
#   Guard = **check each against man** + `tests/test_shelllex.py::test_wrapper_value_opts_table_is_pinned`
#   pins the table **verbatim** (any change is red until re-checked against man).
# ⛔ There is **no longer** a runtime guard "do not eat a value whose basename looks like a command" (old `_NEVER_EAT`,
#   removed): it fired only when the table entry **was right** and the value happened to be git/bash/… — it **only misfired**.
#   `ionice -t git commit` is judged right because `-t` is not in the table, nothing to do with that guard.
#   The cost was real bypasses (both really committed while `scan_command(...)["commit"] is False`):
#       env  -u git git commit -m x   → command position ['git','git','commit'] → subcommand = `git` ≠ commit
#       sudo -u git git commit -m x   → same (`git` is a **real** user name on gitolite/gitea hosts)
#       env  -u bash git commit -m x  → command position stops on `bash`
#   Both hard commit gates (require-dev-review / require-docs-sync) passed silently.
WRAPPER_VALUE_OPTS = {
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid", "--uid"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-p", "--prompt", "-C", "--close-from",
                       "-r", "--role", "-t", "--type", "-U", "--other-user", "-T", "--command-timeout",
                       "-D", "--chdir", "-R", "--chroot", "-a", "--auth-type"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "gtimeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "env": frozenset({"-u", "--unset", "-S", "--split-string", "-C", "--chdir"}),
}
# ★ Wrapper options whose **value is not a value but a whole command line**.
#   `env -S 'git commit -m x'` splits the string into argv — **the command position is inside it**.
#   Eaten as a plain value by `WRAPPER_VALUE_OPTS` ⇒ empty command position ⇒ both commit gates **blind**
#   (`strip_prefix(tokenize("env -S 'git commit -m x'"))` → `[]`, `scan_command(...)["commit"] is False`).
#   The same "command position occupied" family, so the rule is **generic**: values of options in this table are
#   **split back into tokens in command position** (not dropped). ⛔ No special patches in consumers.
#   ⚠ Check the man page for every new cell: "is this value really argv to execute" — one wrong cell = a value lifted to command.
#   Only GNU coreutils `env` has such an option (`-S, --split-string=S`, env(1); shebang `#!/usr/bin/env -S …`).
WRAPPER_CMDLINE_OPTS = {
    "env": frozenset({"-S", "--split-string"}),
}
# Number of **positional arguments** of a wrapper (`timeout <duration> <cmd>`); eat only duration-like tokens, never a command name.
WRAPPER_POSITIONAL = {"timeout": 1, "gtimeout": 1}
_DURATION = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Interactive shells (recurse into -c subcommands; the redirect of bash -c 'cat > lib/x.py' hides in a quoted token).
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "ash"}
_SHELLS = SHELLS          # old internal name (keep: old code here and outside may use it); public name = SHELLS (gitcommitscan recurses -c)
# **Grouping / negation** tokens at the head: brace group `{ cmd; }`, negation `! cmd`. Strip to expose the command
# (`{ git add -A && git commit -m x; }` once hid git from both commit gates → empty file set → silent pass).
GROUP_TOKENS = {"{", "}", "!"}
# Shell **reserved words**: they occupy the head but **are not command positions** — the real command is pushed back
# (fixed in the **shared lexer**, so every consumer benefits).
# Problem: split at `;`, the second segment of `if true; then git push origin main; fi` is `['then','git','push',…]`,
# command position `then` ⇒ every command-position consumer (read gates, private-tool leaks, ssh commit …)
# **misses it**. No bypass intent needed — `if`/`while` is everyone's default way of scripting.
# ⛔ **Only words directly followed by a command**: after `for` / `in` / `case` / `select` / `esac` / `done` / `fi` come
#    **variable names / match values / nothing**; stripping them lifts non-commands into command position (inventing commands).
# ⛔ **Do not "keep stripping until the target command appears"**: `do echo git push` would count as a real push
#    (locked by tests/test_shelllex.py::test_shell_keywords_do_not_invent_a_command_position).
# `coproc <command>`: a bash reserved word **directly followed by a simple command** (`coproc python3 -m larkx dm`
# was wholly invisible to the hook). ⚠ In `coproc <name> <compound>` (a name is allowed only there)
# the command position stops at the name — a miss just as before, not a new hole.
SHELL_KEYWORDS = frozenset({"if", "then", "elif", "else", "while", "until", "do", "coproc"})
# `function f { … }`: the reserved word is followed by the **function name**; skip the name too to expose `{`
# (`f() { … }` splits naturally at `(` `)` — both forms must be judged alike or switching form bypasses).
KW_WITH_NAME = frozenset({"function"})
# Output redirect operator tokens: >, >>, 1>, 2>, &>, &>>, >| (not >& — fd dup, its target is an fd, not a file).
_REDIR_OUT = re.compile(r"^\d*(?:>>?|&>>?|>\|)$")
# Redirect tokens (those **needing an operand**: `>` `>>` `2>` `<` `<>` `>|` `&>`); fd dup (`2>&1`) takes none.
_REDIR_NEEDS_OPERAND = re.compile(r"^\d*(?:>>?|>\||&>>?|<<?|<>)$")
_REDIR_FD_DUP = re.compile(r"^\d*[<>]&\d*-?$")


class ArgDigits(str):
    """A **pure-digit token from `tokenize` that bash reads as an argument, not an fd number**.

    bash reads a number as an fd only when it is **unquoted** and **glued** to `<` / `>`: the `2` of `2>log` is an fd,
    that of `--retry 2 > log` is the value of `--retry` (spaced), and `"2">log` is an argument too.
    (Exception: `2&>f` glued to `&>` is an argument in bash but an fd in zsh — strict: fd, **not** marked, see `_fd_glued`.)
    `shlex(punctuation_chars=True)` splits all three into `'2' '>' 'log'` — adjacency is lost at lexing, so
    `redir_span` could only eat it as an fd ⇒ `vitest run --maxWorkers 2 > log a b c d` counted one selector short
    (the value of `--maxWorkers` was eaten, so it took `a`), and so did `vitest run a b c 2 > log`.
    ⇒ `tokenize`, **while the source is visible**, wraps such digits in this class and `redir_span` leaves them.

    ★ A `str` subclass: `==` / `in` / slicing / `json` are **transparent** to old consumers; only `redir_span` notices it.
    ⚠ **`str(t)` erases the mark** (CPython returns an exact `str`) ⇒ old behaviour
      (digits eaten as fd), never worse; consumers needing an exact count (selector counting in `lib/heavylock`)
      ⛔ must not `str(t)` on the way, use `t if isinstance(t, str) else str(t)`.
    ⚠ Token lists not from `tokenize` (built from argv, hand-written in tests) carry no mark = eaten as fd, unchanged.
    ⚠ **Test the mark with `is_arg_digits`, ⛔ not `isinstance(t, ArgDigits)`**: this module is often loaded **twice**
      in one process (`lib/poddeps.py` tries `from lib import shelllex` first, others `import shelllex`) — each copy has its own
      `ArgDigits` class, so `isinstance` is always False across copies (tokens from `poddeps.walk` looked unmarked to
      `shelllex.redir_span` and `2` was still eaten). The class attribute is matched by name, so both work.
    """
    __slots__ = ()
    _shelllex_arg_digits = True


def is_arg_digits(tok) -> bool:
    """Did `tokenize` judge `tok` "pure digits but not an fd number" (copies from other module instances count too, see `ArgDigits`)."""
    return getattr(tok, "_shelllex_arg_digits", False) is True


def _fd_glued(src: str, pos: int, tok: str) -> bool:
    """Is the pure-digit token `tok` an **fd number** to bash: **as written** (unquoted) in the source and **glued** to a `<` / `>`.

    `pos` = input position after shlex emitted `tok`. In a word, shlex **reads an operator character then pushes it back**
    but consumes whitespace ⇒ glued: `src[pos-1]` is the `<` / `>`; spaced: whitespace; at the end: the digit itself.
    "As written" = the characters right before the operator are these digits and the one before is no quote / backslash
    (`"2">x`, `""2>x`, `\\2>x` are all arguments in bash, yet `'2'` once shlex strips quotes).
    ★ Glued to `&>` / `&>>` (`2&>/dev/null`) **also counts as fd**:
      bash reads argument `2` + `&>`, but **Claude Code's Bash tool runs on zsh**, which reads an fd redirect
      (`echo hi 2&>f`: under zsh the file has `hi`, bash / sh give `hi 2`). Judged as bash, the command position of `2&>/dev/null git commit`
      becomes `2` and every command-position gate is blind (git really runs under zsh); as an fd = the bash command would
      not start anyway (`2: command not found`), an extra judgement is harmless. ⇒ Where shells differ be **strict**: eat.
    """
    end = pos - 1
    start = end - len(tok)
    if not (0 <= start and end < len(src) and src[start:end] == tok
            and (start == 0 or src[start - 1] not in "\\\"'")):
        return False
    return src[end] in "<>" or (src[end] == "&" and src[end + 1:end + 2] == ">")


def redir_span(toks, i: int) -> int:
    """Is `toks[i]` the start of **a redirect**? Return how many tokens it takes, else 0 (pure).

    ★ Why: POSIX allows redirects **before the command** — `>/dev/null git commit -m x`,
      `2>&1 python3 -m larkx dm` are ordinary. **Every** command-position consumer used to miss them
      (both commit gates: `scan_command('>/dev/null git commit -m x')['commit'] is False`;
      `require-expert-cmd` passed `>/dev/null python3 -m larkx dm` while blocking the bare form).
      The sixth of the "command position occupied by something else" family — the rule lives **once**, here.
    ★ An fd number is a **separate token**: `shlex(punctuation_chars=True)` splits `2>` into `'2'`+`'>'`
      and `2>&1` into `'2'`+`'>&'`+`'1'`. So leading digits are eaten **only when a redirect operator follows**.
    ★ But `--retry 2 > log` **also** splits into `'2'`+`'>'`: in bash a spaced `2` is an argument.
      `tokenize` wraps such tokens in `ArgDigits` (decided while the source is at hand, see that class); the **mark is honoured here**;
      unmarked ones (not from `tokenize` / erased by `str()`) are eaten as before.
      ⚠ The **other half** of this condition has no effect (mutation-tested): a digit not followed by a redirect operator
      falls to the two regexes below and also gets `return 0`. So it is written as **one conditional consume**,
      ⛔ not as "return 0 if not" which **looks like a rule but only guards bounds**
      (knowledge card `no-teeth-means-delete-the-branch-not-add-a-test`). The "eat" half does matter:
      drop the whole `isdigit()` block → the command position of `2>/dev/null git commit` becomes `2`.
    ★ Operands: `>`/`<`/`&>`/`>|` eat one; the target of `>&`/`2>&` (**ending in `&`**) is in the next
      token = also one; `2>&1`/`>&-` carrying their target eat none.
    ⚠ Truncated forms (nothing after `… >`) are **clamped to the end** (`min(…, n)`):
      this used to be "return 0 if out of range", which looked like a rule but had no effect (all consumers do `i += span`
      then `while i < n`); clamping makes the return value at least **truthful**
      (knowledge card `no-teeth-means-delete-the-branch-not-add-a-test`).
    """
    n = len(toks or [])
    if i >= n:
        return 0
    j = i
    if (toks[j].isdigit() and not is_arg_digits(toks[j])         # leading fd number (`2` + `>` …; spaced = argument)
            and j + 1 < n
            and (_REDIR_NEEDS_OPERAND.match(toks[j + 1]) or _REDIR_FD_DUP.match(toks[j + 1]))):
        j += 1
    t = toks[j]
    if _REDIR_FD_DUP.match(t):
        j += 1
        if t.endswith("&"):                    # `>&` / `2>&`: the target (fd or file) is the next token
            j += 1
        return min(j, n) - i
    if _REDIR_NEEDS_OPERAND.match(t):
        return min(j + 2, n) - i
    return 0

# ============ Boundary of write_targets (★ answer this before adding a new form) ============
# Extracted: only writes where **the target path appears literally in this command's argv**, in four kinds by how it is named:
#   ① redirects      — `> f` / `>> f` / `2> f`: target = the word after the operator.
#   ② positional     — target by **fixed position**: tee/sed -i/touch/truncate/perl -pi (all non-options),
#                      cp,mv,install,ln,rsync (**last** non-option = dest).
#   ③ option-named   — target = an option value: `dd of=`, `cp -t DIR`, `curl -o`, `wget -O`, `patch -o`,
#                      `tar -cf`/`tar -x -C`, `unzip -d`. **Listed per command, deliberately no generic `-o`**
#                      (`mount -o rw` / `ssh -o K=V` / `find -o` / `ps -o fmt` are not output files).
#   ④ git worktree writes — **pathspecs** of `git checkout|restore|switch` (see _git_worktree_targets).
# ⛔ **Writes whose target path is not in argv are never extracted** — not fixable by "one more verb":
#    the target hides in patch text / archive contents / program source / scripts. Full miss list: header note ★known limit ③.

# ② dest = last non-option (sources first, target last).
_DEST_LAST_CMDS = {"cp", "mv", "install", "ln", "rsync"}
# `-t/--target-directory DIR` of these commands: the target is DIR, other non-options are all sources.
# ⛔ **Not rsync** — its `-t` means "keep mtime" and takes no value (listing it would eat a source as the value of -t,
#    leaving only dest → `len>=2` fails → nothing extracted, like one wrong cell in WRAPPER_VALUE_OPTS).
_TARGET_DIR_CMDS = {"cp", "mv", "install", "ln"}
# **Old members** of this leg: "dest = last non-option" returned as is, unchanged (see _dest_targets ★).
_DEST_LEGACY_CMDS = {"cp", "mv", "install"}
_TARGET_DIR_OPTS = ("-t", "--target-directory")
# ③ Option-named output files: {command: output options taking a value}. Per command, do not extrapolate.
_OUTPUT_OPT_CMDS = {
    "curl": ("-o", "--output"),
    "wget": ("-O", "--output-document"),
    "patch": ("-o", "--output"),
}
# Other **value-taking** options of `patch` (to find "the file patched" = first non-option).
# Checked against GNU patch(1): -p/-i/-d/-D/-B/-Y/-z/-V/-F/-g/-r + long names.
_PATCH_VALUE_OPTS = frozenset({
    "-p", "--strip", "-i", "--input", "-o", "--output", "-d", "--directory",
    "-D", "--ifdef", "-B", "--prefix", "-Y", "--basename-prefix", "-z", "--suffix",
    "-V", "--version-control", "-F", "--fuzz", "-g", "--get", "-r", "--reject-file",
})
# ④ git subcommands that overwrite **worktree files** (pathspec = write target).
_GIT_WORKTREE_WRITE_SUBS = {"checkout", "restore", "switch"}
# **Top-level** value options of `git` (before the subcommand); `-C <dir>` also changes the pathspec base.
_GIT_TOP_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                 "--exec-path", "--super-prefix"})
# Options of subcommands that take a value (the value is not a pathspec).
# ★ For **branch create/switch (-b/-B/-c/-C/--orphan/-t/--track) being in this table is enough** — each eats its branch
#   name ⇒ `git checkout -b bug/123` has 0 positionals ⇒ "≥2 means tree-ish + paths"
#   never applies ⇒ no target. There was **another** `if seen & _GIT_BRANCH_OPTS: return []`;
#   mutation testing found it `no-teeth` (removing it stayed green) = it only pretended to be a rule; removed. The table does the work:
#   remove `-b` from it → `git checkout -b bug/123` yields the false target `bug/123` (regression locked in
#   tests/test_shelllex.py::test_write_targets_git_branch_ops_are_not_writes).
_GIT_SUB_VALUE_OPTS = frozenset({"-b", "-B", "--orphan", "-t", "--track", "--conflict",
                                 "-s", "--source", "--pathspec-from-file", "-c", "-C",
                                 "--create", "--force-create",
                                 "--recurse-submodules"})
# Conflict state: with these options there is **no tree-ish slot**, all positionals are pathspecs.
_GIT_PATHSPEC_ONLY_OPTS = frozenset({"--ours", "--theirs", "--merge", "-m"})
# Dedicated signal for analysis not finishing within its budget; consumers must fail closed explicitly, not filter it as a path.
SHELLLEX_ANALYSIS_OVERFLOW = "__SHELLLEX_ANALYSIS_OVERFLOW__"


# Command positions that **execute** a heredoc body (never stripped, keeping detection; header note ★heredoc).
# ★ Compare only the **command position** (first token after strip_prefix), not "any word of the line" (else
#   `cat > x.md <<'EOF' … EOF && git add .` would not be stripped because of the `.` → the false block returns).
_HEREDOC_EXEC_CMDS = set(SHELLS) | {"ssh", "eval", "source", "."}
#: Rule "what precedes `$(` is just an assignment prefix" (see `heredoc_regions._exec_check_from`).
#: Only **leading** assignments: `NAME="` / `export NAME="` / `local NAME=`; ⛔ do not widen to "any prefix".
_SUBST_ASSIGN_PREFIX = re.compile(
    r'^[ \t]*(?:(?:local|export|declare|typeset|readonly)[ \t]+)?[A-Za-z_][A-Za-z0-9_]*=["]?$')
# `<<[-] [']DELIM[']` (excluding the `<<<` herestring and `<<` followed by `<`); DELIM may be quoted/backslashed.
# The DELIM set allows `<<2EOF` / `<<MY-EOF` / `<<E.O.F` (narrower would miss = false blocks).
_HEREDOC_START = re.compile(r"<<(-?)\s*(?![<])(\\?)(['\"]?)([A-Za-z0-9_][A-Za-z0-9_.\-]*)\3")


# ── Quote state machine (the only one here; ⛔ consumers must not write outside/single/double again) ──
# There used to be **three** copies: `_unquoted_spans` here, the reuse by `lib/shellprose.py`,
# and one inside `lib/cclaunch/build.py::history_expansion_risks`.
# The third could not simply use `_unquoted_spans` because **it needs the quote kind** (single quotes protect `!`, double do not)
# and the boolean version merges both into True → the same fail-open. Solution = expose the three states
# and derive the boolean version from them (not a parallel copy).
QUOTE_OUTSIDE = ""
QUOTE_SINGLE = "'"
QUOTE_DOUBLE = '"'


def quote_step(state: str, cmd: str, i: int):
    """**One step** of quote state (pure): → `(state of the consumed characters, new state, how many)`.

    Same rules as `norm_newlines`/`tokenize`:
      · inside single quotes backslash **does not escape**, only `'` closes;
      · outside / inside double quotes `\\X` is an escape pair (both count in the **current** state, X loses syntax);
      · quote characters count **in** the state they belong to (opening and closing), as the old boolean version did.
    To **skip a whole part** (e.g. a backtick region), advance the index yourself and keep `state`.
    """
    c = cmd[i]
    if state == QUOTE_SINGLE:
        return QUOTE_SINGLE, (QUOTE_OUTSIDE if c == "'" else QUOTE_SINGLE), 1
    if c == "\\" and i + 1 < len(cmd):
        return state, state, 2
    if state == QUOTE_DOUBLE:
        return QUOTE_DOUBLE, (QUOTE_OUTSIDE if c == '"' else QUOTE_DOUBLE), 1
    if c == "'":
        return QUOTE_SINGLE, QUOTE_SINGLE, 1
    if c == '"':
        return QUOTE_DOUBLE, QUOTE_DOUBLE, 1
    return QUOTE_OUTSIDE, QUOTE_OUTSIDE, 1


def quote_spans(cmd: str):
    """→ list of the **quote kind** of each character (`QUOTE_OUTSIDE/SINGLE/DOUBLE`, pure)."""
    out, state, i, n = [], QUOTE_OUTSIDE, 0, len(cmd)
    while i < n:
        kind, state, step = quote_step(state, cmd, i)
        out.extend([kind] * min(step, n - i))
        i += step
    return out


def _unquoted_spans(cmd: str):
    """→ booleans "is this character quoted" (**derived from** `quote_spans`, not a second state machine)."""
    return [k != QUOTE_OUTSIDE for k in quote_spans(cmd)]


# ── History expansion safety for interactive zsh (**any string generated for an interactive shell** should pass it) ──
# Moved here from `lib/cclaunch/build.py`: it is not private to cc-launch — every generated string **pasted into /
# run by an interactive shell** hits the same mine, so one rule, next to the shared lexer.
# A generated string pasted into the user's interactive zsh (a terminal tab) expands an unprotected `!` (BANG_HIST is on by default).
# Below is the whitelist of **safe successors** of `!` (anything else is dangerous = fail closed: a missing entry only adds a report
# for a human, while a missed case breaks the whole `cc:<machine>:<tag>` launch). Each was measured (zsh 5.9, `zsh -f -i -n` on stdin):
#   · safe: end of string / space / TAB / newline / `=` / `(` / `;` — the first four are listed by the zsh manual as no history reference,
#     `;` added by measurement (`_cc_hb_sleep_pid=$!;` relies on it; **the rule must pass it, not ban `!` outright**).
#   · dangerous (all measured: event not found / no such event, or **silent expansion**): letters digits `_` `!` `?` `^` `#` `$`
#     `*` `%` `:` `-` `/` `.` `,` `[` `]` `~` `@` `+` `\` `|` `&` `<` `>` **`)`** …
#     ★ `)` is dangerous too → `p=$(sleep 1 & echo $!)` blows up; do not assume `$!` is always safe.
BANG_SAFE_NEXT = frozenset(("", " ", "\t", "\n", "=", "(", ";"))
_BANG_SAFE_NEXT = BANG_SAFE_NEXT          # old internal name (cclaunch used it); public name = BANG_SAFE_NEXT


def _untrusted_quote_regions(cmd: str):
    """Backtick / `$'…'` regions — the quote and escape model **does not hold** inside, be strict.

    → `(bad, masked)`: `bad[i]` = the character is in the **body** of a region; `masked` = same length as `cmd` with regions
      (delimiters included) blanked — running `quote_spans` on it equals "skip the region, quote state unchanged".
    ★ Recognising the regions needs quote state (a backtick inside single quotes is ordinary; `$'` starts only outside quotes), so
      it steps with the shared `quote_step`, not another state machine.
    """
    n = len(cmd)
    bad = [False] * n
    masked = list(cmd)
    state = QUOTE_OUTSIDE
    i = 0
    while i < n:
        ch = cmd[i]
        if state != QUOTE_SINGLE and ch == "`":
            j = cmd.find("`", i + 1)
            end = n if j < 0 else j          # unpaired → untrusted to the end (fail-closed)
            for p in range(i + 1, end):
                bad[p] = True
            for p in range(i, min(end + 1, n)):
                masked[p] = " "
            i = end + 1
            continue
        if state == QUOTE_OUTSIDE and ch == "$" and i + 1 < n and cmd[i + 1] == "'":
            j = i + 2
            while j < n:                     # `\'` inside `$'…'` **does not end the string**
                if cmd[j] == "\\":
                    j += 2
                    continue
                if cmd[j] == "'":
                    break
                j += 1
            for p in range(i + 2, min(j, n)):
                bad[p] = True
            for p in range(i, min(j + 1, n)):
                masked[p] = " "
            i = j + 1 if j < n else n
            continue
        _, state, step = quote_step(state, cmd, i)
        i += step
    return bad, "".join(masked)


def history_expansion_risks(cmd: str) -> list:
    """Find every `!` in `cmd` that **interactive zsh** would treat as history expansion → `[(index, context), …]` (empty = safe).

    **Every generated string given to an interactive shell** (a whole tab command or any fragment) should pass it;
    production self-check in `cclaunch.build.build_tabcmd`, repo-wide assertion in `tests/test_generated_shell_strings.py`.

    Protection rules (all measured in real zsh, do not change by intuition):
      · **`!` inside single quotes is safe** (no history expansion there) — `'…'` is the usual protection;
      · **`!` inside double quotes still expands, unsafe** (contrary to intuition: `echo "a!0b"` reports event not found);
      · **a backslash never protects**: `\\!` is dangerous in any quote state. zsh history expansion is a separate lexical pass **before**
        quote/escape handling, and `\\!` often "does not expand but eats the backslash" → the string changes with no error or echo
        (`"a\\!0b"`→`a!0b`; `a\\\\!`→`a!`; `$\\!0` gives `00` interactively, `$!0` otherwise), invisible to both the rule and e2e tests.
        **To protect `!`, use single quotes only.**
      · backslash does not escape inside single quotes, so none is honoured there.

    ★ **Three states (outside / single / double) are required; two states cause both fail-open and false alarms**:
      · `echo "don't"; p=$!0` — the `'` inside double quotes opens **nothing**; a two-state machine treats it as opening → the dangerous
        `!0` reads as single-quoted → **fail-open**. Likewise `A="x'y"; echo !0z`.
      · `echo "a'b" 'c!0d'` — the same `'` shifts the parity → a truly protected `!0` is **falsely reported**.
      The states are **not hand-written here**: `quote_spans`/`quote_step` are the single truth.

    ★ **Quote tracking is untrustworthy inside backtick / `$'…'` regions → the whole region is strict** (second fail-open of the same kind):
      in zsh, inside `` `…` `` double quotes do not suppress single-quote tracking, so `` echo `"x'y"'b!0'` `` really reports event not found,
      while an "honest" tracker would think `!0` is single-quoted = pass. So every `!` in a region is dangerous;
      after the region **closes** tracking resumes — `x=`date`; echo 'safe!0'` is not expanded and must not be reported.

    ★ Known limits (**all intentional, do not "fix" them into fail-open**):
      · only `!` history expansion. zsh also has `^old^new`, which needs `^`
        **at line start**; generated strings start with `export …` on one line → no rule added.
      · **deliberately strict ①**: `"$(… '!0' …)"` — zsh does not expand it (single quotes work inside substitution) but `$(` is
        treated as ordinary here, so the outer double-quote state applies (better one extra report for a human).
      · **deliberately strict ②**: `}` (zsh does not expand `!}`, still reported).
      · **deliberately strict ③**: any `\\!` (even a lone backslash outside quotes, which zsh really treats safely) is dangerous — see
        "backslash is never protection" above; generated strings contain no `\\!`, so over-reporting hurts nothing.
      · **deliberately strict ④**: **every** `!` in an untrusted region is recorded (no safe-next list).
      · **known miss (accepted)**: a **backslash-escaped backtick** inside a backtick region looks like an early close → may miss;
        but such a string reports an unmatched backtick **even non-interactively** = a syntax error in any mode, caught by the real zsh e2e.
    """
    if not isinstance(cmd, str):    # fail closed: bad input must never return "safe" (bytes iterate as int, never equal to "!")
        raise TypeError(f"history_expansion_risks accepts str only, got {type(cmd).__name__}")
    bad, masked = _untrusted_quote_regions(cmd)
    kinds = quote_spans(masked)
    risks = []
    n = len(cmd)
    for pos in range(n):
        if cmd[pos] != "!":
            continue
        if bad[pos]:                                    # untrusted region: record always (strictness ④)
            risks.append((pos, cmd[max(0, pos - 24):pos + 24]))
            continue
        if kinds[pos] == QUOTE_SINGLE:                  # single quotes are the **only** reliable protection
            continue
        # An adjacent backslash **is no protection and is always reported** (strictness ③): zsh silently eats it and rewrites the
        # string, regardless of what follows `!` → this branch skips the safe-next list.
        escaped = pos > 0 and cmd[pos - 1] == "\\" and not bad[pos - 1] and kinds[pos - 1] != QUOTE_SINGLE
        if escaped or (cmd[pos + 1] if pos + 1 < n else "") not in BANG_SAFE_NEXT:
            risks.append((pos, cmd[max(0, pos - 24):pos + 24]))
    return risks


def strip_comments(cmd: str) -> str:
    """Erase **unquoted `#` comments** from shell source (newlines kept, line numbers hold) → code only.

    ★ For **regression locks**: sources hold both code and comments, and comments often
      **quote the very thing being asserted** → assertions hit comments:
        · false green — a mutation deletes the code, the same words remain in a comment, the test still passes (no teeth);
        · false red — a comment says "we **deliberately do not use** X" while the assertion is `"X" not in src`.
      Assert on **code**, not text. This reuses the module's quote-aware lexer (do not write another).
    ★ Quote state and comment state must advance **in one pass**: computing quote state with `_unquoted_spans` first and then looking
      for `#` "outside quotes" fails — `_unquoted_spans` knows no comments, so an apostrophe (`# can't …`) or double quote in a comment
      flips the state and later lines count as quoted until the next such quote, leaving comments in (many shell sources
      were affected and tests went falsely red). So it uses `heredoc_spans` (`hd_step`: quotes / parentheses in comment text are
      literal to end of line) — comment start (word-initial `#`) as before. ⛔ Do not add comment awareness to
      `quote_step` / `quote_spans`: `history_expansion_risks` judges **interactive** zsh, where `#`
      is not a comment by default (INTERACTIVE_COMMENTS off) and quote state must flip as before.
    """
    _inq, com, _subs = heredoc_spans(cmd)
    return "".join(("\n" if ch == "\n" else " ") if com[i] else ch
                   for i, ch in enumerate(cmd))


def _line_bounds(cmd: str, pos: int, inq):
    """[start, newline index) of the **physical line** containing pos (no newline → len(cmd)); newlines in quotes do not end it."""
    s = 0
    for j in range(pos - 1, -1, -1):
        if not inq[j] and cmd[j] == "\n":
            s = j + 1; break
    e = len(cmd)
    for j in range(pos, len(cmd)):
        if not inq[j] and cmd[j] == "\n":
            e = j; break
    return s, e


def _line_executes_body(line: str) -> bool:
    """Will this line **execute the heredoc body as commands**? (only the **command position** of each segment counts, see _HEREDOC_EXEC_CMDS)

    ★ **Every segment** of the line matters: in `cat <<EOF | bash` the executor is **right of** `<<`;
      looking only left would strip real commands in the body = bypass.
    ★ Command position is a variable (`$SHELL <<EOF`) or unlexable → **assume it runs** (no stripping, old behaviour)."""
    return _segs_execute(_line_command_positions(line))


def _segs_execute(segs) -> bool:
    """Does **any segment** in the result of `_line_command_positions` run the heredoc body as commands (single truth).

    `None` (unlexable) / command position is a variable or backtick / command position ∈ `_HEREDOC_EXEC_CMDS` → True (conservative)."""
    return segs is None or any(
        ("$" in name or "`" in name or os.path.basename(name) in _HEREDOC_EXEC_CMDS)
        for _toks, name in segs)


def _line_command_positions(line: str):
    """A line → `[(segment tokens, its command position), …]`; unlexable → `None`.

    ★ Single truth: `_line_executes_body` (will the body run as commands) and the `owner` that `heredoc_regions`
      puts on a region (**whose** body) are two readings of one segmentation — one `tokenize`,
      ⛔ do not split again for the second question (this is on the PreToolUse path of every Bash command).
    Segments with no command position (pure assignment / redirect) appear as `""`; callers decide whether to skip.
    """
    toks = tokenize(line)
    if toks is None:
        return None
    segs, cur = [], []
    for t in toks:
        if t in OPS:
            if cur:
                segs.append(cur); cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    out = []
    for seg in segs:
        s = strip_prefix(seg)
        out.append((seg, s[0] if s else ""))
    return out


def _line_heredoc_owners(segs):
    """Result of `_line_command_positions` → `(terminator, command position)` of each `<<` on the line, **in order**.

    The command position of `cat > f <<'EOF'` is `cat`, not `f`: redirect operands do not occupy it, rule in `strip_prefix`
    / `redir_span` (⛔ consumers do not count tokens). Several `<<` in a segment map to their bodies in bash order.
    """
    out = []
    for seg, name in segs:
        for i, t in enumerate(seg):
            if t.startswith("<<") and not t.startswith("<<<") and i + 1 < len(seg):
                out.append((seg[i + 1], os.path.basename(name) if name else ""))
    return out


# ── Spectrum dedicated to **finding heredoc starts** (quotes + comments + command substitution, one pass) ──
#: Initial state of `hd_step`: `(quote state, in comment text, substitution stack)`.
#: Stack element = **start index of the body** of that `$(` / `(` (just after the parenthesis); the outer quote state is in the same tuple.
HD_START_STATE = (QUOTE_OUTSIDE, False, ())


def hd_step(st, cmd: str, i: int):
    """One step (pure) of "what lexical context is `cmd[i]` in, **for finding heredoc starts**".

    → `(in quotes, in comment, new st, characters consumed)`; `st` see `HD_START_STATE`.

    ★ It differs from the generic `quote_step` in three ways, **each real bash semantics with an incident behind it**;
      ⛔ all three serve only this question ("is this `<<` really a heredoc marker"); do not put them into
      `quote_spans` — `history_expansion_risks` judges **interactive zsh**, where `#` is not a comment by default
      (INTERACTIVE_COMMENTS off) and carrying comment awareness there would create a fail-open.

    ① **Quotes in comment text do not flip state**. Real commands
       containing `<<` looked like this:
           # Faithful original-bug repro: append prompt to argv, don't pass via stdin
           python3 - <<'PY'
           …
           PY
       In a quotes-only spectrum the apostrophe of `don't` "opens a single quote" ⇒ the next `<<` is "inside quotes"
       ⇒ `_starts` filters it ⇒ `heredoc_regions` returns `[]` ⇒ **the whole body is handed downstream as command text**
       (commit gate segmenting / mirror write targets / backtick gate). That is **false blocks and misjudgement**.
       ⚠ Recognising comments needs quote state (`echo "# not a comment"`), so both must advance in **one pass**
       — ⛔ not "quote spectrum first, then a second pass for comments": the state flipped by an apostrophe cannot be recovered.
    ② **`$( … )` is command substitution and reopens a lexical layer**.
       `_plan="$(… python3 - … <<'PYEOF' || echo x` (common in restart scripts and gateway tools):
       with a quotes-only spectrum the first `"`
       turns the whole part "quoted" ⇒ no `<<` inside is collected — only a small fraction of heredoc markers in shell
       sources were seen. With stack tracking the `<<` in `"$( … )"` counts.
       ⛔ Backticks `` `…` `` are **deliberately excluded**: their escape model differs (see `_untrusted_quote_regions`);
       relaxing here would add another permissive class, and no real heredoc inside backticks has been seen.
    ③ **`skips` (accepted bodies) are jumped over** — they are data, see `heredoc_spans`.

    Nesting details (all run): `$((1+2))` = one `$(` + one `(`, `))` pops each once;
    quotes **inside** a substitution open and close independently (the `)` of `"$( echo "x" )"` is OUTSIDE, popping back to the outer quotes);
    `(` / `)` with an empty stack are never pushed (`case` patterns `x)` do not pop).
    """
    state, incom, stack = st
    c = cmd[i]
    if incom:                                      # comment text: quotes/parentheses are literal to end of line
        if c == "\n":
            return False, True, (state, False, stack), 1
        return False, True, st, 1
    if state == QUOTE_OUTSIDE:
        if c == "#" and (i == 0 or cmd[i - 1].isspace() or cmd[i - 1] in ";&|()<>"):
            return False, True, (state, True, stack), 1
        if c == "$" and cmd[i + 1:i + 2] == "(":
            return False, False, (QUOTE_OUTSIDE, False, stack + ((state, i + 2),)), 2
        if stack and c == "(":                     # ⛔ not pushed when the stack is empty: the `x)` of `case` must not pop
            return False, False, (QUOTE_OUTSIDE, False, stack + ((state, i + 1),)), 1
        if stack and c == ")":
            return False, False, (stack[-1][0], False, stack[:-1]), 1
    elif state == QUOTE_DOUBLE and c == "$" and cmd[i + 1:i + 2] == "(":
        return True, False, (QUOTE_OUTSIDE, False, stack + ((state, i + 2),)), 2
    kind, state2, step = quote_step(state, cmd, i)
    return kind != QUOTE_OUTSIDE, False, (state2, False, stack), step


def heredoc_spans(cmd: str, skips=()):
    """→ `(inq, com, subs)`: the **non-incremental** result of running `hd_step` over the string (the equivalence reference for `heredoc_regions`).

    `subs[i]` = body starts of the command substitutions **still open** at `cmd[i]` (outer to inner); empty tuple = in
    no `$( … )`. `heredoc_regions` uses it to answer "which lexical layer is this `<<` in".

    `skips` = accepted heredoc body regions, **skipped whole and counted nowhere**.

    ★ Why skip: after `<<'EOF'` bash reads the following
      body as **raw data**; its `'` / `"` have **no effect** on the outer lexing. Computing quote state of the whole
      string at once (`_unquoted_spans(cmd)`) let an **odd number** of apostrophes in a body (one in prose is enough)
      flip the machine ⇒ a later `<<EOF2` read as "quoted" ⇒ `_starts` filtered
      it ⇒ **the whole second body leaked into the "command"**. A real command with 5 quoted
      heredocs was false-blocked (exit 2) by the backtick leg of `require-safe-prose-quoting` that way (apostrophes per body
      2/4/0/1/0: part 4 odd → part 5 missed).
      ⛔ The guess "only the first heredoc is stripped" was disproved: 2/3/5 heredocs with paired quotes
      strip cleanly.
    Regions themselves are recorded `False` (not quoted, not comment): `strip_heredocs` removes them anyway,
    so it does not affect verdicts, while recording True would drift filtering for "heredoc start inside a body".
    """
    n = len(cmd)
    inq = [False] * n
    com = [False] * n
    subs: list = [()] * n
    jump = {int(s): int(e) for s, e in skips}
    st, i = HD_START_STATE, 0
    while i < n:
        nxt = jump.get(i)
        if nxt is not None and nxt > i:                # heredoc body = data, lexical state passes through
            i = nxt
            st = (st[0], False, st[2])                 # a body starts after a newline ⇒ surely not in a comment
            continue
        opens = tuple(o for _s, o in st[2])
        q, c, st, step = hd_step(st, cmd, i)
        for j in range(i, min(i + step, n)):
            inq[j] = q
            com[j] = c
            subs[j] = opens
        i += step
    return inq, com, subs


def heredoc_regions(cmd: str, *, current_shell: bool = False) -> list:
    """→ heredoc body regions of the command **treated as data**. Pure; the only evidence source of `strip_heredocs`.

    ★ `current_shell=True` (only for `lib/shellprose`; default False = behaviour below unchanged,
      commit gates / write targets / mirror gate as before): the question becomes "will the **current shell** substitute
      inside this body", so two more forms that bash / zsh read as heredoc text are accepted:
        ① unterminated (`EOF ` with trailing space / indented `  EOF`) → body runs to the end;
        ② `<<` in a **single `$( … )` opened on this line** with a non-assignment prefix (`git commit -m "$(cat <<'EOF'` /
           `gh pr create --body "$(cat <<'EOF'` — Claude Code's own commit / PR style, also the way the backtick gate's
           deny text recommends) → counted only after the body is consumed and the outer line shows the value
           is not given to an executor (rule `_outer_is_data`).
      ⛔ Do not make this view the default: those gates read things from heredocs (e.g. commit message trailers), stripping one
      more means seeing one less; they ask "is the body data", not "does the current shell substitute".

    Each item `{"start", "end", "expands", "delim", "owner"}`:
      · `[start, end)` = character range of the body **including the terminator line** (exactly what `strip_heredocs` removes);
      · `expands` = **does the shell still substitute inside this body**. Terminator unquoted (`<<EOF`) → True;
        `<<'EOF'` / `<<"EOF"` / `<<\\EOF` → False (bash: quoted delimiter ⇒ no parameter,
        command or arithmetic expansion in the body).
    Only regions `strip_heredocs` accepts (not run as commands / terminator paired / not in quotes or comments).

    ★ Why `expands` is reported separately: `lib/shellprose` blocks "backticks in prose swallowed
      by the shell", and ignoring **all heredocs** was fail-open for `cat > f <<EOF`:
      the `` `echo SUBSTITUTED` `` in the body really runs and the file says `see SUBSTITUTED here`. Only this bit
      tells the two heredoc kinds apart; ⛔ consumers must not write their own heredoc lexer (it would drift).

    ★ **The spectrum rules live in `hd_step`** (quotes + comments + `$( … )` in one pass; incidents and reach
      are documented there). `_ensure` here is its **incremental** walk, `heredoc_spans` the
      **non-incremental** one — only the walking differs, the rules must never be written twice
      (equivalence pinned by `tests/test_shelllex.py::test_heredoc_regions_match_the_non_incremental_spectrum`
      on real and pathological synthetic input).

    ★ **The spectrum is computed incrementally**, not from scratch per accepted body: the old version ran
      `heredoc_spans(cmd, all counted regions)` for every accepted heredoc line, turning O(n) into
      **O(k·n)** — seconds on big commands with many heredocs, and this function is on the PreToolUse path of **every Bash
      command**; a hook killed at its registered timeout = rc≠2 = **silent fail-open**
      (the guard of 64 bounds k, not n).
      **Equivalence (why incremental is valid, not merely an "optimisation"):**
        ① the quote/comment machine is **causal** — the state at `i` depends only on `cmd[0:i]` and skipped regions before `i`;
        ② counted regions are appended **strictly increasing, non-overlapping** (`pos` is monotone, a new one starts at `nl+1 ≥ previous end`);
        ③ ⇒ a new skip **can only affect `[start, …)`**; the prefix is unchanged.
      So advancing the walker **only forward** and jumping counted regions gives **byte-identical** output;
      the evidence is measured, not argued: `tests/test_shelllex.py::test_heredoc_regions_match_the_non_incremental_spectrum`
      compares both implementations on real and pathological synthetic input.
      ⚠ There is **deliberately no** fallback "recompute everything if the walker passed a new region start" (one was written
      and removed): ① it is **unreachable** — a new region starts at `nl+1`, and `_ensure(nl+1)` steps exactly onto it
      (`step=1` at an unquoted newline), so `walk["i"] > start` cannot hold (no hit on real or adversarial corpora);
      ② **were it reachable it would be wrong** — it pinned `walk["i"]` to `n`, `_ensure` became a no-op while `jump` kept growing
      in later rounds ⇒ quotes of new bodies were never skipped and the spectrum froze at the recompute snapshot.
      Observed: firing once at the first accept **revived** the fail-open (odd quotes in a body push a later `<<`
      "into quotes" → the whole body leaks to the downstream backtick gate).
      ⛔ Do not add it back: `no-teeth-means-delete-the-branch-not-add-a-test` — a branch both unreachable and wrong
      must simply be deleted; guarding against "walker overshoot" could only mean **recomputing every round**, giving up this change.
    """
    if not isinstance(cmd, str) or "<<" not in cmd:
        return []
    n = len(cmd)
    inq = [False] * n
    com = [False] * n
    subs: list = [()] * n
    jump: dict = {}                                    # counted bodies: start → end (same meaning as in `heredoc_spans`)
    walk = {"i": 0, "st": HD_START_STATE}              # spectrum computed for [0, i); st see `hd_step`

    def _ensure(upto):
        """Compute the spectrum up to `upto` (exclusive). **Forward only**, no character recomputed.

        ⛔ **Not one rule may be rewritten here**: all live in `hd_step` (quotes / comments / `$( … )`),
          this only decides "how far". `heredoc_spans` is the non-incremental walk of the same rules = the equivalence reference;
          if either copies the rules, that equivalence test degrades into "comparing with itself".
        """
        i, st = walk["i"], walk["st"]
        upto = min(int(upto), n)
        while i < upto:
            nxt = jump.get(i)
            if nxt is not None and nxt > i:            # heredoc body = data, lexical state passes through
                i = nxt
                st = (st[0], False, st[2])             # a body starts after a newline ⇒ surely not in a comment
                continue
            opens = tuple(o for _s, o in st[2])
            q, c, st, step = hd_step(st, cmd, i)
            for j in range(i, min(i + step, n)):
                inq[j] = q
                com[j] = c
                subs[j] = opens
            i += step
        walk["i"], walk["st"] = i, st

    def _first_start(frm):
        """First **real** heredoc start after `frm` (not in quotes / comments); None if none.

        ⛔ Do not go back to "find all starts at once": that needs the spectrum up to the end and wastes the increment
        (the outer loop only uses `cands[0]` anyway)."""
        for c in _HEREDOC_START.finditer(cmd, frm):
            _ensure(c.start() + 1)
            if not inq[c.start()] and not com[c.start()]:
                return c
        return None

    def _starts_in_line(frm, to):
        out = []
        for c in _HEREDOC_START.finditer(cmd, frm):
            if c.start() >= to:
                break
            _ensure(c.start() + 1)
            if not inq[c.start()] and not com[c.start()]:
                out.append(c)
        return out

    def _line_start(pos):
        for j in range(pos - 1, -1, -1):               # spectrum already computed on [0, pos)
            if not inq[j] and cmd[j] == "\n":
                return j + 1
        return 0

    def _line_end(pos):
        j = pos
        while j < n:
            _ensure(j + 1)
            if not inq[j] and cmd[j] == "\n":
                return j
            j += 1
        return n

    def _exec_check_from(start, ls):
        """Where should `_line_executes_body` start? `None` = **unclear, assume execution**.

        `<<` in no `$( … )` (most cases) → the line start `ls`, as before.

        Inside a command substitution (the `VAR="$(… python3 - … <<'PY'` family)
        the whole line is **syntactically incomplete**
        — `"` and `$(` still open ⇒ `tokenize` returns None ⇒ conservatively "executes" ⇒ such bodies were
        never counted. Seeing the command position requires looking at **that inner layer**,
        which loses the outer context — so the outer must be limited to places where the value is surely not run:

          · **the outermost `$(` must open on this line** (else the outer shape is invisible here);
          · **only an assignment prefix may precede it** (`NAME="` / `export NAME=` …) — an assigned value is not a command.

        ⛔ Do not relax this to "look inside whenever in `$( … )`": in `echo "$(cat <<EOF` the outer
           `| bash` is written on a line **after** the heredoc; inside it is never seen = the commit gate gains a
           "hide a command in the body" hole. Relaxing = fail-open, and every consumer of this module is a gate.
        (Single-line closed forms — `echo "$(cat <<EOF)" | bash` — do not come here: `tokenize`
         handles them and the old rule already sees `| bash`.)
        """
        opens = subs[start]
        if not opens:
            return ls
        if opens[0] - 2 < ls or not _SUBST_ASSIGN_PREFIX.match(cmd[ls:opens[0] - 2]):
            return None
        return opens[-1]

    def _outer_subst_on_line(start, ls):
        """Only for `current_shell`: body start of the **outermost** `$(` opened on this line containing `<<`; else None.

        The inner check looks from the **outermost** body (not the innermost like `_exec_check_from`): in nesting, the middle layers
        (the `bash -c` of `git commit -m "$(bash -c "$(cat <<'EOF'`) fall into this part, so either lexing sees them or
        unclosed quotes / `$(` make it fail — both judged as executed. ⚠ So nesting is **effectively always conservative**
        (starting from the innermost would also stay conservative, since `_outer_is_data` looks for `subs[j] == (at,)`
        and takes the "unclosed" path). To allow nesting, change both together."""
        opens = subs[start]
        if not opens or opens[0] - 2 < ls:
            return None
        return opens[0]

    def _outer_is_data(at, ls, body_end):
        """For the substitution whose `$(` body starts at `at`: is its **value** given to an executor? → True = used as data only.

        Fold the whole substitution into `$_` and ask `_segs_execute` about the outer line (prefix before it + the rest
        after the closing `)`): `git commit -m "$_"` / `gh pr create --body "$_"` → data;
        `eval "$_"` / `bash -c "$_"` / `echo "$_" | bash` / `"$_"` (value in command position) → executed.
        Whenever not everything is visible, assume execution (return False):
          · another heredoc starts before the closing `)` — its body is not registered for skipping; ⛔ advancing past it reads
            data as commands (the incremental invariant, see `_ensure` above);
          · no closing up to the end.
        A closing line ending in a continuation `\\` (executor possibly on the next line) needs no special case: a lone trailing `\\`
        makes `tokenize` return None and `_segs_execute` assumes execution (test `tests/test_shelllex.py::
        test_current_shell_view_still_refuses_when_the_value_is_executed`, continuation case).
        """
        j = body_end
        while True:
            if j >= n:
                return False
            _ensure(j + 1)
            if not inq[j] and not com[j]:
                if cmd[j] == ")" and subs[j] == (at,):
                    break
                if cmd[j] == "<" and _HEREDOC_START.match(cmd, j):
                    return False
            j += 1
        le = _line_end(j + 1)
        return not _segs_execute(_line_command_positions(cmd[ls:at - 2] + "$_" + cmd[j + 1:le]))

    regions, pos, guard = [], 0, 0
    while guard < 64:                                  # guard against pathological loops (64 heredocs are enough)
        guard += 1
        m = _first_start(pos)
        if m is None:
            break
        ls, nl = _line_start(m.start()), _line_end(m.start())
        if nl >= n:
            break                                      # no newline = no body (unpaired) → strip nothing
        exec_from = _exec_check_from(m.start(), ls)
        outer_at = None                                # current_shell: the outer command is complete only after the body
        if exec_from is None and current_shell:
            outer_at = exec_from = _outer_subst_on_line(m.start(), ls)
        segs = None if exec_from is None else _line_command_positions(cmd[exec_from:nl])
        if _segs_execute(segs):
            pos = nl + 1; continue
        owners = _line_heredoc_owners(segs)            # in order of appearance, aligned with `_starts_in_line` below
        end, ok, line_regions, tail = nl + 1, True, [], False
        for k, c in enumerate(_starts_in_line(max(ls, pos), nl)):   # all heredocs on the line, consuming bodies in order
            end2 = _find_delim(cmd, end, c.group(4), c.group(1) == "-")
            if end2 is None and current_shell:
                # bash / zsh: an unterminated heredoc reads to the end of input (with a quoted delimiter the body is written
                # as is; if that makes the syntax incomplete the whole command is a parse error and nothing runs).
                # Either way the current shell **substitutes nothing** ⇒ count to the end.
                end2, tail = n, True
            if end2 is None:
                ok = False; break                      # terminator missing → strip nothing on this line (conservative)
            # `owner` is given only when **the numbers match** (same terminator); else regex and lexer saw different
            # markers ⇒ empty string so consumers take "cannot tell"; ⛔ never guess a name.
            owner = owners[k][1] if k < len(owners) and owners[k][0] == c.group(4) else ""
            line_regions.append({"start": end, "end": end2, "delim": c.group(4),
                                 # `\EOF` equals `'EOF'`/`"EOF"`: both disable substitution in the body
                                 "expands": not (c.group(2) or c.group(3)),
                                 # **whose** heredoc this body is (command basename; unknown → "").
                                 # For consumers deciding whether to read the body as source in another language
                                 # (the embedded-python leg for `.sh` in `procdecodelint`).
                                 "owner": owner})
            end = end2
            if tail:
                break                                  # everything after is this body; no next part on this line
        if ok:                                         # count only if the whole line pairs up (as strip does)
            for r in line_regions:                     # body counted ⇒ its quotes no longer affect the outer state
                jump[r["start"]] = r["end"]
            # ⚠ register the skip first, then look for the outer `)`: the search passes the body, which must not enter the spectrum.
            if outer_at is not None and not tail and not _outer_is_data(outer_at, ls, end):
                pos = end; continue                    # the outer command executes the value → not counted (body still skipped)
            regions.extend(line_regions)
            pos = end
            if tail:
                break
        else:
            pos = nl + 1
    return regions


def strip_heredocs(cmd: str, keep_lines: bool = False) -> str:
    """Remove heredoc bodies (body + terminator line of `<<EOF … EOF`), keeping the `<<EOF` marker. Pure.

    Why (header note ★heredoc): a body is **data, not commands**, but shlex knows no heredocs → literal
    `git commit` / `larkx …` in a body counted as real → commit/expert gates blocked falsely.
    **Not stripped** (conservative — stripping wrongly hides a real command = bypass, so always strict):
      ① the body would run as commands (`bash <<EOF` / `cat <<EOF | bash` / `$SHELL <<EOF`, rule `_line_executes_body`);
      ② some heredoc on the line has no matching terminator (never swallow the rest of the command);
      ③ `<<` inside quotes or **in a `#` comment** (not a heredoc).
    ★ Several heredocs on one line (`cmd <<A <<B`) consume bodies **in order** as bash does:
      handling only the first leaves literal commands in the second body misjudged (false blocks).
    ★ `keep_lines=True`: stripped bodies become **as many blank lines**, so the line count holds — for consumers reporting
      positions by line (a lint reading stripped text would point at the wrong line, under a
      full pre-push gate with `--no-verify` globally banned). **Default False = unchanged** (commit gates unaffected).
    ★ Regions come from `heredoc_regions` (**do not recompute**): "which parts are stripped" here and "which parts the
      shell still substitutes" in `shellprose` must be the same evidence or they drift unnoticed.
    """
    return strip_regions(cmd, heredoc_regions(cmd), keep_lines=keep_lines)


def strip_regions(cmd: str, regs: list, keep_lines: bool = False) -> str:
    """Remove the regions given by `heredoc_regions` from `cmd` (second half of `strip_heredocs`, pure).

    Separate for consumers that need "regions from another viewpoint" (`shellprose` with `current_shell=True`) —
    it strips and scans itself; ⛔ do not write another stripper or recompute regions (PreToolUse hot path)."""
    if not regs:
        return cmd
    out, pos = [], 0
    for r in regs:
        out.append(cmd[pos:r["start"]])                # keep `<<EOF` and its newline (commands are separated by it)
        if keep_lines:                                 # replace the body with as many blank lines → line numbers hold (docstring)
            out.append("\n" * cmd.count("\n", r["start"], r["end"]))
        pos = r["end"]
    out.append(cmd[pos:])
    return "".join(out)


def _find_delim(cmd: str, start: int, delim: str, strip_tabs: bool):
    """Find the terminator line from start (`<<-` allows leading tabs); return the index **after** it, None if not found."""
    i = start
    n = len(cmd)
    while i <= n:
        nl = cmd.find("\n", i)
        line = cmd[i:(nl if nl >= 0 else n)]
        if (line.lstrip("\t") if strip_tabs else line).rstrip("\r") == delim:
            return (nl + 1) if nl >= 0 else n
        if nl < 0:
            return None
        i = nl + 1
    return None


def strip_line_comments(cmd: str) -> str:
    """Blank **whole-line comments** (newlines kept): an unquoted `#` with only blanks before it on its line, to end of line.

    ★ Why: gates judging intent by tokens lexed comments as code —
      a script line `# ② the bare repo fetches from it, no push` added a `push` to `require-expert-cmd`'s token set,
      unexplainable (in no git segment) ⇒ fallback to the old rule which, with `git --git-dir=<bare> fetch … main:main`,
      read `main` and blocked the whole thing as "push to trunk". Comments do not run and should add no token.
    ★ **Only whole-line comments**, not trailing `cmd # …`: whether a trailing `#` is a comment depends on how the previous word
      ends (`x#y` is not, `$#`, `${#v}` are not …), and erasing real code = the permissive direction; a whole-line comment has
      one rule, "leading blanks + `#`", as in non-interactive bash / zsh (the Bash tool is `zsh -c`).
      A `;` inside it is comment too (`# c ; echo HIDDEN` runs nothing), so erase to **end of line**.
    ★ Three preconditions (⛔ keep):
      ① **backtick present → return unchanged**: a `#` comment inside backticks ends at the closing backtick (``x=`echo #`; echo after``
         still prints after); judging line by line would erase real commands = bypass. When unsure change nothing.
      ② an unquoted backslash is skipped with the next character — a continuation (`echo a\\<newline>#x` is `a#x`, no comment)
         therefore does **not** count as a newline or reset "line start", independent of call order (`norm_newlines` removing
         continuations first is only a second safeguard). Cost: a whole-line comment right after a continuation stays.
      ③ quote and comment state advance in **one pass**: an apostrophe in comment text (`# it's …`) does not flip quoting
         (as `hd_step` ①); a `#` line inside a multi-line quote is no comment; `\\'` does not close `$'…'`.
    """
    if not cmd or "`" in cmd:
        return cmd
    out = list(cmd)
    i, n = 0, len(cmd)
    quote = ""                       # "" / "'" / '"' / "$'"
    line_start = True                # only blanks on this physical line so far
    while i < n:
        c = cmd[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
            continue
        if quote in ('"', "$'"):
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == quote[-1]:
                quote = ""
            i += 1
            continue
        if c == "\n":
            line_start = True
            i += 1
            continue
        if c in " \t\r":
            i += 1
            continue
        if c == "#" and line_start:
            while i < n and cmd[i] != "\n":
                out[i] = " "
                i += 1
            continue
        line_start = False
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "$" and i + 1 < n and cmd[i + 1] == "'":
            quote = "$'"
            i += 2
            continue
        if c in ("'", '"'):
            quote = c
        i += 1
    return "".join(out)


def strip_comments_for_lex(cmd: str) -> str:
    """Comment removal **for tokenizing**: blank unquoted word-initial `#` to end of line (newlines kept).

    ★ Why: `tokenize` sets shlex `commenters=""` (not every `#` is a comment: `x#y` / `$#` / `${#v}` are code),
      so comment text was lexed as code — a comment with an **odd** number of apostrophes or quotes (`# don't …`)
      ⇒ shlex `ValueError(No closing quotation)` ⇒ `tokenize` / `segments` / `segment_stream` return None ⇒ everything
      fails open by convention (`write_targets("# don't\\necho x > /tmp/zz/f\\n") == []`, without the comment
      `== ["/tmp/zz/f"]`). Paired quotes are worse: a comment quote pairs with a code quote and the lexer
      "succeeds" with wrong segments. Comments do not run and should contribute no token.
    ★ Reuses the comment spectrum of `heredoc_spans` (`hd_step`: quote and comment state advance in one pass, quotes in comments
      do not flip state; a comment starts at a word-initial `#`, i.e. preceded by blank / `;&|()<>` / start — as in non-interactive bash and zsh).
    ★ Two forms are left **completely untouched** (old behaviour; when unsure, do not strip):
      ① backticks in code (not in comments): a `#` comment inside backticks ends at the **closing backtick** (``x=`echo #`; echo after``
         still prints after), `hd_step` does not know this and stripping would erase real commands = bypass (observed:
         `strip_comments` erased `echo after > /tmp/a` that way). Backticks inside comment text do not count (common markdown).
      ② code containing `$'…'`: `quote_step` does not know the `\\'` inside, so `$'a\\'b # x' > f` reads as "`#` outside quotes"
         ⇒ `> f` erased = write target gone.
    """
    if not cmd or "#" not in cmd:
        return cmd
    in_comment = heredoc_spans(cmd)[1]
    n = len(cmd)
    for i, ch in enumerate(cmd):
        if in_comment[i]:
            continue
        if ch == "`" or (ch == "$" and i + 1 < n and cmd[i + 1] == "'"):
            return cmd
    if not any(in_comment):
        return cmd
    return "".join(("\n" if ch == "\n" else " ") if in_comment[i] else ch
                   for i, ch in enumerate(cmd))


def norm_newlines(cmd: str, drop_line_comments: bool = False) -> str:
    """Strip heredoc bodies first (strip_heredocs, header note ★heredoc — every consumer's entry, so one place),
    then **remove backslash continuations** and **strip comments** (`strip_comments_for_lex`),
    finally turn unquoted newlines → ';' (command separator); quoted newlines stay (multi-line messages).

    ★ Comments must be stripped **here**, before newlines become `;`: a caller that normalises first
      (`segments(strip_heredocs(norm_newlines(x)))`, used in the repo) arrives again with no newlines; stripping then would
      erase to the **end of the string**, swallowing real commands. Idempotent: the second pass has nothing left.

    `drop_line_comments=True`: after continuations, also erase **whole-line comments** (`strip_line_comments`) —
    for gates judging intent by token sets / command positions (`require-expert-cmd`). Default False: others unchanged.

    ★ Continuations must also be removed here, not only in `tokenize`: with CRLF,
      `\\`+`\\r\\n` gets split by the loop below into an "escaped `\\r`" + a "standalone `\\n`→`;`" — by the time tokenize sees it
      the continuation has been **rewritten into a separator** and cannot be recovered (with CRLF
      `git add a.py \\<CRLF> b.py` showed only `a.py`). Both layers remove it; idempotent.
    """
    cmd = strip_comments_for_lex(strip_line_continuations(strip_heredocs(cmd)))
    if drop_line_comments:
        cmd = strip_line_comments(cmd)
    out, sq, dq, i, n = [], False, False, 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\\" and not sq and i + 1 < n:
            out.append(c); out.append(cmd[i + 1]); i += 2; continue
        if sq:
            out.append(c)
            if c == "'":
                sq = False
            i += 1; continue
        if dq:
            if c == '"':
                dq = False
            out.append(c); i += 1; continue
        if c == "'":
            sq = True; out.append(c); i += 1; continue
        if c == '"':
            dq = True; out.append(c); i += 1; continue
        out.append(";" if c in "\n\r" else c); i += 1
    return "".join(out)


def strip_line_continuations(cmd: str) -> str:
    """Delete **backslash continuations** (`\\` directly before newline) — the shell drops them; they are not separators.

    ★ Root cause (same family as `_split_merged_ops`):
      `shlex(posix=True)` turns `\\`+newline into a **literal newline token**, and `"\\n"` is **in `OPS`**
      → `segment_stream` splits on it → the `git add` segment is **cut** at the continuation. Observed:

          scan_command("git add a.py b.py \\\\\\n    c.py d.py && git commit -m x")
          # add_groups -> [['a.py','b.py']]        ← c.py d.py lost

      Consequences (three gates, **all silent**):
        · `require-dev-review`: if a code file is dropped → `missing` empty → **pass with no review debt recorded**.
          It records-and-passes, so a miss = **an incomplete ledger**, the only basis for dispatching as-review later
          → the owner believes all is listed while the dropped files are **never reviewed**.
        · `require-docs-sync`: a new code file on a continued line → no behaviour-surface signal → docs requirement bypassed.
        · `require-expert-cmd`: command positions after the continuation invisible.
      Real case: `git add` listed 15 paths over 3 continued lines; the gate received only the 3 on line 1 (all `.md`/`.env`),
      losing the debt of 11 code files.

    ★ Why here (inside `tokenize`) and not in each gate: all four consumers
      (`segment_stream`→`segments`/`gitcommitscan`/`write_targets`, and `require-expert-cmd` directly)
      go through `tokenize`, so one fix serves all; in `segment_stream` it would help only segment-based ones
      and `require-expert-cmd` would still be bypassed.

    Rules (each has a regression test):
      · **not removed inside single quotes**: there backslash and newline are literal data;
      · **removed inside double quotes**: in POSIX shell `\\`+newline there is still a continuation (as bash);
      · **`\\\\`+newline is no continuation**: the first backslash is escaped → literal backslash + real newline, keep the separator;
      · **`\\ `+newline is no continuation**: the backslash escapes the **space** (a trailing space breaks the continuation);
      · **CRLF (`\\`+`\\r\\n`) is treated as continuation**: strict direction — joining the lines = the gate sees **more**
        files; otherwise `\\r` splits the segment = sees less = another silent miss. A gate lexer should over-see.
    """
    out, sq, dq, i, n = [], False, False, 0, len(cmd or "")
    while i < n:
        c = cmd[i]
        if sq:                                   # inside single quotes: all literal, only the closing quote counts
            out.append(c)
            if c == "'":
                sq = False
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            nxt = cmd[i + 1]
            if nxt == "\n":                      # \<LF>  → removed entirely
                i += 2
                continue
            if nxt == "\r":                      # \<CR> / \<CRLF> → same (strictness reason in the docstring)
                i += 3 if (i + 2 < n and cmd[i + 2] == "\n") else 2
                continue
            out.append(c)                        # other escapes: both characters carried as is (`\\` `\ ` land here)
            out.append(nxt)
            i += 2
            continue
        if c == "'" and not dq:
            sq = True
        elif c == '"':
            dq = not dq
        out.append(c)
        i += 1
    return "".join(out)


def tokenize(cmd: str):
    """Flat shlex lexing (posix: strips quotes/escapes, joins p""ython→python; punctuation_chars: operators are own tokens).
    Returns a **flat token list (operators included)**; parse failure (unbalanced quotes…) → None (caller fails open).
    ★ No newline normalisation — callers needing it run norm_newlines(cmd) first (segments does).
    (require-expert-cmd judges basenames at command positions and needs operator tokens, hence this, not segments.)"""
    try:
        # ★ Backslash continuations must be removed **first**: shlex turns them into literal newline tokens, and `"\n"` is in OPS
        #   → split downstream → paths/commands after the continuation vanish. Like `_split_merged_ops` below,
        #   this belongs in tokenize (every consumer passes it), not patched per gate. Rule in the helper's docstring.
        cmd = strip_line_continuations(cmd)
        lx = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        lx.commenters = ""      # do not truncate at a # in the command
        # ★ Take tokens one by one (not `list(lx)`) to decide, **while the source is at hand**, whether a pure-digit token is an fd:
        #   past this layer `2>log` and `2 > log` are the same tokens. Rule `_fd_glued`, mark `ArgDigits`.
        toks = []
        while True:
            t = lx.get_token()
            if t == lx.eof:
                break
            if t.isdigit() and not _fd_glued(cmd, lx.instream.tell(), t):
                t = ArgDigits(t)
            toks.append(t)
        # ★ Splitting "merged adjacent operators" must happen **here**: in segment_stream it only helped
        #   segment-based consumers; `require-expert-cmd` uses tokenize()+OPS to find command positions → it still took `&&;` as a word
        #   → `larkx … &&`+newline slipped past its deny-list. In tokenize **all** consumers benefit,
        #   and input without merged operators is unchanged.
        return _split_merged_ops(toks)
    except ValueError:
        return None             # unbalanced quotes etc. → caller fails open


# Only tokens made of these may be split (**anything with `<`/`>` is left alone** — redirects; write_targets relies on `&>`/`>>`/`2>`).
_OP_CHARS = set(";&|()")
# Longest match first (`;;`/`;&`/`&&`/`||`/`|&` before single characters).
_OP_ALTS = sorted((o for o in OPS if o.strip() and set(o) <= _OP_CHARS), key=len, reverse=True)


def _split_merged_ops(toks):
    """Split **adjacent operators merged by shlex into one token** back into several operator tokens (pure).

    ★ Root cause (both commit gates were silently bypassed): `shlex(punctuation_chars=True)` merges consecutive
      punctuation and `norm_newlines` turns bare newlines into `;` — so the most natural multi-line form
      `git add -A &&\n  git commit -m x` lexes to `'&&;'`, which is **not in OPS** → no split →
      `git commit` not found → empty file set → **pass** (same for `f() { … ; }; f` and `cd lib &&\n git add …`;
      require-expert-cmd also missed the command after `&&`+newline). A backslash continuation worked, so it was hard to notice.

    Only tokens made **entirely of `;&|()`** and not in OPS are split; tokens with `<`/`>` are returned unchanged.
    If a fragment cannot be longest-matched → return the token as is (conservative, never invent operators).
    """
    out = []
    for t in toks:
        if t in OPS or not t or not set(t) <= _OP_CHARS:
            out.append(t); continue
        parts, i, ok = [], 0, True
        while i < len(t):
            for alt in _OP_ALTS:
                if t.startswith(alt, i):
                    parts.append(alt); i += len(alt); break
            else:
                ok = False; break
        out.extend(parts if ok and parts else [t])
    return out


def segment_stream(cmd: str):
    """Return `[("seg", tokens) | ("op", op_token), …]` **in order**; parse failure → None (caller fails open).

    Same lexing as `segments()` but **keeps operators** — callers need them for "scope / conditional execution":
      · a `cd` inside `( … )` ends at the parenthesis (subshell);
      · a segment after `&&` / `||` runs **conditionally** (maybe not at all, e.g. `false && cd /x`).
    (gitcommitscan uses this to model `cd` as scoped and conditional; segments() drops operators and cannot.)
    """
    toks = tokenize(norm_newlines(cmd))
    if toks is None:
        return None
    out, cur = [], []
    for t in toks:              # tokenize() already split merged operators (see its comment); split on OPS directly
        if t in OPS:
            if cur:
                out.append(("seg", cur)); cur = []
            out.append(("op", t))
        else:
            cur.append(t)
    if cur:
        out.append(("seg", cur))
    return out


def segments(cmd: str):
    """Split a command into segments at shell operators (segment = token list). Parse failure → None (caller fails open)."""
    stream = segment_stream(cmd)
    if stream is None:
        return None
    return [toks for kind, toks in stream if kind == "seg"]


def shape_signature(cmd: str):
    """**Syntactic shape fingerprint** of a command: `(("op", operator) | ("seg", token count), …)`; unparsable → `None`.

    ★ Purpose: decide whether a **hostile value** inserted into a generated string gained syntactic power.
      Render the same generator twice (benign vs hostile value); the fingerprints must be **identical**:
        · properly quoted value ⇒ however many `;` `&&` `$(` backticks or spaces, it is **one token** ⇒ unchanged;
        · raw splice ⇒ extra operators/tokens at once (or unparsable → None) ⇒ changed ⇒ fail.
      ⛔ Do not replace it with a literal "is there a `;` in the result" test: generated strings are full of `;` `&&`.
    ★ Complements `history_expansion_risks`; both are needed: that one covers only the `!` of interactive zsh,
      this one only whether a value escaped its quotes; a value can pass one and fail the other.
    Looks at shape only, **not content** — benign and hostile values differ by design.
    """
    stream = segment_stream(cmd)
    if stream is None:
        return None
    return tuple((kind, payload) if kind == "op" else (kind, len(payload))
                 for kind, payload in stream)


def strip_keywords(seg):
    """Strip **only** the leading shell reserved words (`SHELL_KEYWORDS` / `function <name>`); assignments/wrappers stay.

    For consumers whose exemption is pinned to the **original tokens before stripping** (the `command -v larkx` exemption
    of `larkxgate`: it must decide "is this segment `command -v <name>`",
    so it cannot use `strip_prefix`, which strips `command -v` too; yet it **must** skip
    `then`/`do` first, or the exemption of `if command -v larkx; then …; fi` fails → a new false block).
    """
    i, n = 0, len(seg or [])
    while i < n:
        t = seg[i]
        if t in SHELL_KEYWORDS:
            i += 1; continue
        if t in KW_WITH_NAME:
            i += 2; continue                 # `function <name>` — the name is not a command position
        break
    return seg if i == 0 else seg[i:]


def kw_led(seg) -> bool:
    """Is this segment led by a shell reserved word (= written on the **same line** as a control structure)?

    ★ Consumers must be **strict** on it: a `cd`/`popd` inside a control structure **may never run**
      (`if false; then cd /x; fi`); trusting it resolves later relative paths against the wrong directory.
      "When the recognised surface grows, judge the direction of everything newly seen" —
      knowledge card `autodev/command-position-occupied-by-shell-keywords`.
    """
    return bool(seg) and (seg[0] in SHELL_KEYWORDS or seg[0] in KW_WITH_NAME)


#: Recursion cap for self-nesting like `env -S 'env -S "…"'` (each level eats a token and converges anyway; just a safety net).
_MAX_CMDLINE_DEPTH = 4


def _cmdline_opt_value(tok, cmd_opts, seg, i):
    """Is `seg[i]` (= `tok`, starting with `-`) a "value is a command line" option from `WRAPPER_CMDLINE_OPTS`?

    → `(value string, index after the value)`; not such an option → `(None, None)` (caller takes the normal path).
    Accepts `-S <value>` / `-S<value>` / `--split-string=<value>` (also `--split-string <value>`).
    ⛔ **Only the first letter of a short cluster** (`-S…`), not positions such as `-vS…` — in `env -uSHELL git commit`
       the value `SHELL` of `-u` contains an `S`, and cluster scanning would take `HELL` as a command line = breaking a
       correct case (the command position must be `git`). In-cluster forms stay **missed**; a miss is not a false block.
    """
    if not cmd_opts:
        return None, None
    if tok.startswith("--"):
        name, sep, val = tok.partition("=")
        if name not in cmd_opts:
            return None, None
        if sep:
            return val, i + 1
        return (seg[i + 1], i + 2) if i + 1 < len(seg) else (None, i + 1)
    head = tok[:2]
    if head not in cmd_opts:
        return None, None
    if len(tok) > 2:
        return tok[2:], i + 1
    return (seg[i + 1], i + 2) if i + 1 < len(seg) else (None, i + 1)


def strip_prefix(seg, *, _depth: int = 0):
    """Strip leading `VAR=val` assignments + wrappers (env/command/sudo/nohup…) with their adjacent - options / =assignments
    + **brace group / negation tokens** (`{`, `}`, `!`), exposing the real command position:
    `GIT_AUTHOR_NAME=z git commit` / `env git add` / `command git commit` / `{ git add -A && git commit; }`。

    ★ **Values of value-taking wrapper options must be eaten too** (skipping only "-" tokens left
      `nice -n 5 git commit` on the value `5` → command position `5`
      → `git commit` **invisible** to both commit gates and require-expert-cmd; same for `sudo -u k git commit`,
      `timeout 5 git commit`). Rule = `WRAPPER_VALUE_OPTS` (value options) + `WRAPPER_POSITIONAL`
      (**positionals** such as timeout's duration; eaten only if it looks like one, never the command name).

    ★ **Eat the value whatever it looks like**: an old `_NEVER_EAT` guard ("do not eat a value whose basename is in
      {git,larkx,doctor} ∪ SHELLS ∪ WRAPPERS") stopped no real problem, yet left `env -u git git commit` /
      `sudo -u git git commit` (`git` is a real user/variable name) with the command position on the **value** →
      subcommand `git` → both commit gates missed the commit. Removed, see the note above `WRAPPER_VALUE_OPTS`.

    ★ **Shell reserved words are stripped too**: split at `;`, the second segment of `if true; then <cmd>; fi` has
      **`then`** in command position, `while/until … do <cmd>; done` has **`do`** — an ordinary command inside a control
      structure was **invisible** to every command-position consumer. Rule = `SHELL_KEYWORDS`
      (only those directly followed by a command) + `KW_WITH_NAME` (`function <name>` skips the name too).

    ★ **Leading redirects are skipped**: in `>/dev/null git commit -m x`, `>` and `/dev/null` occupy the head and push the
      command to the third token — rule = `redir_span` (shared with `_cmd_heads` of require-expert-cmd).

    ★ **The value of `env -S '<whole command>'` is split back into command position**: it is argv itself, not a "value"
      (`WRAPPER_CMDLINE_OPTS`); if it cannot be tokenized (unbalanced quotes) → eaten as an ordinary value as before."""
    return _strip_prefix_ex(seg, _depth=_depth)[0]


def _strip_prefix_ex(seg, *, _depth: int = 0):
    """Implementation of `strip_prefix` → `(stripped tokens, values of "value is a command line" options met on the way)`.

    ⛔ **Only one stripper**: `strip_prefix` takes the first item, `cmdline_opt_bodies` the second — no second walk.
    """
    bodies: list = []
    i, n = 0, len(seg)
    while i < n:
        t = seg[i]
        if t in SHELL_KEYWORDS:          # `then git push` / `do larkx get`
            i += 1; continue
        if t in KW_WITH_NAME:            # `function f { … }`: the name is not a command position
            i += 2; continue
        if t in GROUP_TOKENS:            # `{ git … ; }` / `! git …`(dev-review R2 M2)
            i += 1; continue
        if ASSIGN.match(t):
            i += 1; continue
        span = redir_span(seg, i)        # `>/dev/null git commit`
        if span:
            i += span; continue
        w = os.path.basename(t)
        if w in WRAPPERS:
            i += 1
            val_opts, want_pos = WRAPPER_VALUE_OPTS.get(w, frozenset()), WRAPPER_POSITIONAL.get(w, 0)
            cmd_opts = WRAPPER_CMDLINE_OPTS.get(w, frozenset())
            while i < n:
                t2 = seg[i]
                if ASSIGN.match(t2):
                    i += 1; continue
                if t2.startswith("-"):
                    inner, after = _cmdline_opt_value(t2, cmd_opts, seg, i)
                    if after is not None:            # `env -S '<whole command>'`: tokenize the value back into command position
                        if inner:
                            bodies.append(inner)
                        toks = tokenize(inner) if inner else None
                        if toks:
                            spliced = list(toks) + list(seg[after:])
                            if _depth >= _MAX_CMDLINE_DEPTH:
                                return spliced, bodies
                            rest, more = _strip_prefix_ex(spliced, _depth=_depth + 1)
                            return rest, bodies + more
                        i = after; continue          # cannot be split → previous behaviour (value eaten)
                    i += 1
                    if "=" not in t2 and t2 in val_opts and i < n:
                        i += 1                       # eat the option's **value** (`-n 5` / `-u alex` / `-u git`)
                    continue
                if want_pos > 0 and _DURATION.match(t2):
                    want_pos -= 1; i += 1; continue  # duration of `timeout 5 git …` (if it does not look like one it is the command name)
                span = redir_span(seg, i)            # `env >/dev/null git commit`
                if span:
                    i += span; continue
                break
            continue
        break
    return seg[i:], bodies


def cmdline_opt_bodies(cmd: str) -> list:
    """The **values** of all "value is a command line" options (`WRAPPER_CMDLINE_OPTS`) in the command, in order, as is.

    ★ For consumers that judge by **token sets and do not use `strip_prefix`** (`_analyze` in `require-expert-cmd`
      treats it like a `$(…)` body: "another command line that will run" goes through the policy too).
      Without it `env -S 'gh pr merge 123'` / `env -S 'git push origin main'` are wholly invisible.
    ★ Recognised only in **a wrapper's own option position** (same walk as `strip_prefix`, see `_strip_prefix_ex`) —
      do not treat any `-S` as a command line (the `foo` of `grep -S foo` is not a command).
    Parse failure → `[]` (callers fail open, as for the rest of this module).
    """
    out: list = []
    for seg in (segments(cmd) or []):
        out.extend(_strip_prefix_ex(list(seg))[1])
    return out


def strip_redirs(args):
    """Remove redirect operators **and their operands** from an argument list (public: **any consumer judging by arguments** should use it first).

    Without this, the `<` of `patch -p1 < p.patch` is the "first positional" and the `log` of `cp a b > log`
    becomes dest — false targets both ways. Redirects themselves are handled by leg ① of _seg_targets.

    ★ Public because the same defect sat in the **git argument view** of `gitcommitscan.scan_stream` —
      it hands `list(alias_extra) + list(s[j:])` to all its consumers, for example:
        · `git commit -m x > $SP/c.log 2>&1` → `bare_args=['>', '$SP/c.log', '2', '>&', '1']`
          → if that log file **exists** it is taken as a bare pathspec ⇒ the commit scope collapses to "only this log" ⇒
          `require-dev-review` says "no code files" and passes **without recording any debt**;
        · `git checkout main 2>&1` → `worktree_switch_is_whole_tree` said no ⇒ a whole-tree switch was
          **invisible** to `block-mirror-harness-write` (recorded without `2>&1`, not with it);
        · `git add a.py > log` → `>` / `log` mixed into `add_groups.paths` ⇒ the claim ledger records nonexistent paths.
      ⇒ The rule belongs in one place, the shared lexer (`shared-lexer-fix-must-land-in-the-shared-file`).
    ⚠ Known limit (**identical** to the long-standing behaviour of `_seg_targets`): once shlex strips quotes,
      the value of `-m ">"` **looks exactly like** a real redirect operator and cannot be told apart — it is removed.
      For `git commit -m ">" -- lib/x.py`, `>` is taken as a redirect and eats the following `--` too ⇒
      `pathspec == []` **and** `bare_args == []` — `lib/x.py` does **not** end up in `bare_args`;
      the whole pathspec set **collapses to empty**.
      The failure direction is still acceptable for another reason: to consumers an empty spec set means "**no narrowing**" =
      judge the whole index = a **superset** = strict (see "variables in bare pathspecs" in
      `docs/design/dev-review-receipt-gate.md`, and how `pathspec_covered` treats the empty set).

    ★ **Ask `redir_span` for the span, do not rewrite it here**: a hand-written `skip` loop was a **second implementation of
      the same judgement** and had already diverged: `redir_span` eats a **leading fd number** (tokens `2` + `>`), the
      copy did so only for `>&`/`<&` and for `2` `>` `/dev/null` (shlex splits `2>/dev/null` in three) **kept the `2`**:
        · `cp a.py lib/b.py 2>/dev/null` → `write_targets` returned `['/dev/null', '<repo>/2']`,
          **the real dest `lib/b.py` vanished** ⇒ the write gate was blind to this cp;
        · `git add a.py 2>/dev/null` → the claim ledger recorded a path called `2`;
        · `git checkout main 2>/dev/null` → the whole-tree switch leg was blind again.
    ⚠ Before `ArgDigits`, `2 > x` and `2>x` looked **identical** after shlex and eating the digit also ate the `-n` value of
      `git log -n 2 > out`. Now `tokenize`, while it still sees the source, marks spaced / quoted pure digits as `ArgDigits`
      and `redir_span` leaves them ⇒ in tokenized `git log -n 2 > out` the `2` stays an argument; hand-built token lists
      have no mark and are eaten as fd numbers as before. A digit glued to `&>` (`2&>f`) is an fd as in zsh
      (see `_fd_glued`). ⚠ For write-target / pathspec consumers: digits that are kept do reach their results —
      the rule still lives only in `redir_span`.
    """
    out, i, n = [], 0, len(args or [])
    while i < n:
        span = redir_span(args, i)                      # ← one rule only, see ★ below
        if span:
            i += span
            continue
        out.append(args[i])
        i += 1
    return out


def _literal_targets(paths):
    """**Shared strictness** of the newer legs: expand `~`; drop any path containing `$`/backtick/glob.

    Why drop: `ln -sf "$PWD/claude/hooks/x.sh" "$HOME/.local/bin/y"` and `ln -sfn $N/node ~/.local/bin/node` are
    **standard deploy symlinks**. Without expanding `~` / dropping `$VAR` their targets look like **repo-relative**
    `~/.local/bin/node` / `$HOME/.local/bin/y` — both contain `/bin/` ⇒ the mirror-host write gate blocks a legitimate
    command. Expanded they are absolute (under HOME); with `$` they **cannot be computed**; neither deserves a verdict.
    ⚠ Applies to the **newer legs only**; redirect / `cp,mv,install` / `tee` / `sed -i` / `dd` are unchanged
    (pinned by their tests and out of scope).
    """
    out = []
    for p in paths:
        if not p:
            continue
        p = os.path.expanduser(p)
        if _WRITE_DYNAMIC_PATH.search(p):
            continue
        out.append(p)
    return out


def _split_args(args, value_opts):
    """(positionals, {option: value}, options seen) —— options in value_opts eat the next token.

    Accepts `--opt=value` and `-oVALUE` (attached short value). Everything after `--` is positional.
    """
    pos, vals, seen, skip, endopt = [], {}, set(), None, False
    for a in args:
        if skip is not None:
            vals.setdefault(skip, a); skip = None; continue
        if endopt or not a.startswith("-") or a == "-":
            pos.append(a); continue
        if a == "--":
            endopt = True; continue
        if "=" in a and a.startswith("--"):
            k, v = a.split("=", 1)
            seen.add(k)
            if k in value_opts:
                vals.setdefault(k, v)
            continue
        seen.add(a)
        if a in value_opts:
            skip = a; continue
        if len(a) > 2 and not a.startswith("--") and a[:2] in value_opts:
            seen.add(a[:2]); vals.setdefault(a[:2], a[2:])
    return pos, vals, seen


def _dest_targets(name, args):
    """② dest of cp,mv,install,ln,rsync (last non-option); a directory dest expands to `dest/<source basename>`.

    Why expand: `cp a.py lib/` really writes `lib/a.py`; reporting just `lib` makes per-**file** rules downstream
    (such as `(^|/)lib/` in harnesspaths) match nothing = as good as not reporting.
    Only cp/mv/install/ln expand; **rsync does not** (`rsync -a src/ dst/` copies the **contents** of src,
    so the file names depend on what is in src — not in argv, only the directory is reported).

    ★ The **reach** of the strictness is deliberate: the old `cp/mv/install` leg "dest = last non-option, returned as is"
    is **untouched** (tests pin it and consumers rely on its `$VAR` behaviour); what is new —
    `ln`/`rsync` and the paths from **directory expansion** — goes through `_literal_targets` (expand `~`, drop `$VAR`).
    Reason in `_literal_targets`: otherwise `ln -sfn $N/node ~/.local/bin/node`, a standard deploy command,
    would be blocked on a mirror host.
    """
    value_opts = _TARGET_DIR_OPTS if name in _TARGET_DIR_CMDS else ()
    pos, vals, _ = _split_args(args, frozenset(value_opts))
    tdir = vals.get("-t") or vals.get("--target-directory")
    if tdir:
        srcs, dest, dest_is_dir = pos, tdir, True
    else:
        if len(pos) < 2:
            return []
        srcs, dest = pos[:-1], pos[-1]
        dest_is_dir = dest.endswith("/") or os.path.basename(dest) in ("", ".", "..")
    if name == "rsync":
        # A remote destination (`host:/path` / `rsync://…`) is not a local path — do not treat it as a repo target.
        if re.match(r"^[^/]*:", dest):
            return []
        return _literal_targets([dest])
    if not dest_is_dir:
        return [dest] if name in _DEST_LEGACY_CMDS else _literal_targets([dest])
    out = []
    for src in srcs:
        b = os.path.basename(src.rstrip("/"))
        if b and b not in (".", ".."):
            out.append(os.path.join(dest, b))
    return _literal_targets(out or [dest])


def _expand_git_short_clusters(rest: list) -> list:
    """Split **short-option clusters**: `-qb` of `git checkout -qb feat` → `-q -b` (so `-b` can eat `feat`).

    ★ Why: without splitting, `-qb feature/1234567` is just an unknown flag and the branch name falls into the positionals ⇒
      "pure branch creation" is not recognised ⇒ the whole-tree rule blocks a command that changes **no byte of the worktree**.
      On the write-target side the same hole **creates false targets** (`git checkout -qb feat other` would yield `other`).
    ⛔ **Split only real clusters, not attached values** (`-bfeat` = `-b feat`, `_split_args` knows it via `a[:2]`):
      every earlier letter takes **no value** and the **last one does**. `-bfeat` starts with value-taking `b` ⇒ not split.
      Otherwise return as is — this layer only lets the value option reach its value.
    """
    out = []
    for a in rest:
        if (len(a) > 2 and a.startswith("-") and not a.startswith("--")
                and a[1:].isalpha()
                and ("-" + a[-1]) in _GIT_SUB_VALUE_OPTS
                and not any(("-" + c) in _GIT_SUB_VALUE_OPTS for c in a[1:-1])):
            out.extend("-" + c for c in a[1:])
        else:
            out.append(a)
    return out


def git_worktree_pathspecs(sub, rest) -> dict:
    """The words of `git checkout|restore|switch <rest>` that are **certainly pathspecs** (pure).

    → `{"specs": [...], "pos": [...], "seen": {options…}, "index_only": bool}`
      · `specs` = words that are certainly pathspecs (boundary: note ①②③ of `_git_worktree_targets`);
      · `pos`   = all positionals (also those after `--`, see `_split_args`) — tells whether there is a start-point;
      · `seen`  = options present — tells whether a branch is being created;
      · `index_only` = `git restore --staged` (without `--worktree`) = **index only, worktree untouched**.
    ★ Public because two consumers ask the same question of the same argv — `_git_worktree_targets` asks "which write
      targets can be extracted", `gitcommitscan.worktree_switch_is_whole_tree` asks "is none extractable (= whole-tree
      form)". ⛔ Two copies of the splitting would fork the rule (a new value option in `_GIT_SUB_VALUE_OPTS` honoured by one
      only), giving one false block and one silent pass. So there is exactly one.
    """
    rest = _expand_git_short_clusters([str(x) for x in (rest or [])])
    pos, _, seen = _split_args(rest, _GIT_SUB_VALUE_OPTS)
    index_only = bool(sub == "restore" and (seen & {"--staged", "-S"})
                      and not (seen & {"--worktree", "-W"}))
    if "--" in rest:
        specs = rest[rest.index("--") + 1:]
    elif sub == "restore" or (seen & _GIT_PATHSPEC_ONLY_OPTS):
        # `--ours`/`--theirs`/`--merge`/`-m`: in conflict state there are **only pathspecs, no tree-ish slot**
        #   → the first positional is a path too (otherwise `git checkout --theirs a.tsx b.test.tsx`
        #   drops `a.tsx` as a tree-ish and reports only `b.test.tsx`).
        specs = pos
    else:
        specs = pos[1:] if len(pos) >= 2 else []
    return {"specs": specs, "pos": pos, "seen": seen, "index_only": index_only}


def _git_worktree_targets(s):
    """④ Pathspecs of `git … checkout|restore|switch` that **overwrite the worktree** → targets (normalised by top-level `-C`).

    Boundary (add only what can be explained): only these are **certainly** paths —
      ① everything after `--`;
      ② all non-options of `restore` (that subcommand takes no branch positional);
      ③ `checkout`/`switch` with **no `--`** and ≥2 non-options: the first is a tree-ish, the rest are paths.
    ⛔ `git checkout <one word>` (e.g. `git checkout lib/x.py`) yields **nothing** — branch or path cannot be told apart lexically
       (that needs `git rev-parse --verify`), and guessing wrong either way creates false targets / false blocks.
       This is a **known miss**, see header note ★known limit ③.
    ⛔ `git restore` with `--staged`/`-S` and no `--worktree`/`-W` changes only the index, **not the worktree** → nothing.
    """
    if not s or os.path.basename(s[0]) != "git":
        return []
    i, cdir = 1, None
    while i < len(s):
        t = s[i]
        if not t.startswith("-"):
            break
        if t in _GIT_TOP_VALUE_OPTS:
            if t == "-C" and i + 1 < len(s):
                cdir = s[i + 1]
            i += 2; continue
        i += 1
    if i >= len(s) or s[i] not in _GIT_WORKTREE_WRITE_SUBS:
        return []
    sub, rest = s[i], list(s[i + 1:])
    if cdir is not None and (not cdir or _WRITE_DYNAMIC_PATH.search(cdir)):
        return []                       # -C value cannot be computed → pathspec cannot be located, rather miss
    parsed = git_worktree_pathspecs(sub, rest)
    if parsed["index_only"]:
        return []
    specs = parsed["specs"]
    out = []
    for p in specs:
        if not p or p.startswith("-") or _WRITE_DYNAMIC_PATH.search(p):
            continue
        out.append(os.path.join(cdir, p) if cdir else p)
    return _literal_targets(out)


def _archive_targets(name, args):
    """③ Archives: `tar -cf OUT` (writes OUT) / `tar -x … -C DIR`, `unzip -d DIR` (writes into DIR).

    ⚠ **File names after unpacking come from the archive**, not argv → report only the **directory** (`DIR`,
    never `DIR/<files inside>`). A deliberate lower bound, not an omission — see header note ★known limit ③.
    """
    if name == "unzip":
        _, vals, _ = _split_args(args, frozenset({"-d", "-x", "-O", "-P"}))
        d = vals.get("-d")
        return _literal_targets([d] if d else [])
    if name != "tar":
        return []
    # tar cannot use _split_args: it usually **bundles short options** (`-xzf a.tgz`) with value letters at the end,
    # and also has the dashless form (`tar xzf a.tgz`). All must be recognised or the commonest one is missed.
    letters, fval, cval, i = "", None, None, 0
    while i < len(args):
        a = args[i]; i += 1
        if a.startswith("--"):
            k, eq, v = a.partition("=")
            if k in ("--file", "--directory"):
                val = v if eq else (args[i] if i < len(args) else None)
                if not eq:
                    i += 1
                if k == "--file":
                    fval = fval or val
                else:
                    cval = cval or val
            elif k == "--create":
                letters += "c"
            elif k in ("--extract", "--get"):
                letters += "x"
            elif k == "--append":
                letters += "r"
            elif k == "--update":
                letters += "u"
            continue
        if a.startswith("-"):
            bundle = a[1:]
        elif not letters and i == 1:
            bundle = a                       # old style `tar xzf …`
        else:
            continue                         # positional (archive member) = read source, not a write target
        letters += bundle
        for ch in bundle:                    # each value-taking letter in the bundle eats one following token, in order
            if ch in ("f", "C", "b", "H"):
                val = args[i] if i < len(args) else None
                i += 1
                if ch == "f" and fval is None:
                    fval = val
                elif ch == "C" and cval is None:
                    cval = val
    if any(c in letters for c in ("c", "r", "u")):
        return _literal_targets([fval] if fval and fval != "-" else [])
    if "x" in letters:
        return _literal_targets([cval] if cval else [])
    return []


def _seg_targets(toks):
    """One segment's tokens → write target paths **not yet resolved against cwd**."""
    out = []
    # 1) Redirects: the token after a redir-out operator is the target file (cat > f / echo x >>f / 2> f).
    for i, t in enumerate(toks):
        if _REDIR_OUT.match(t) and i + 1 < len(toks):
            nxt = toks[i + 1]
            if nxt and not nxt.startswith("-"):
                out.append(nxt)
    # 2) Command-level write verbs: strip prefixes to get the name, then extract targets per verb.
    s = strip_prefix(toks)
    if not s:
        return out
    name = os.path.basename(s[0])
    args = strip_redirs(s[1:])
    non_opt = [a for a in args if not a.startswith("-")]
    if name == "tee":
        out.extend(non_opt)                              # tee [-a] FILE...: every non-option is a target
    elif name == "sed" and any(a == "-i" or a.startswith("-i") or
                               (a.startswith("-") and not a.startswith("--") and "i" in a[1:])
                               for a in args):
        out.extend(non_opt)                              # sed -i … FILE… (s/a/b/ never matches harness → classification drops it)
    elif name in _DEST_LAST_CMDS:
        out.extend(_dest_targets(name, args))            # dest = last non-option / -t DIR (directory expanded to files)
    elif name == "git":
        out.extend(_git_worktree_targets([s[0], *args]))  # pathspecs of git checkout/restore/switch
    elif name in ("tar", "unzip"):
        out.extend(_archive_targets(name, args))
    elif name in _OUTPUT_OPT_CMDS:
        _, vals, _ = _split_args(args, frozenset(_OUTPUT_OPT_CMDS[name]))
        for k in _OUTPUT_OPT_CMDS[name]:
            v = vals.get(k)
            if v and v != "-":
                out.extend(_literal_targets([v]))
        if name == "patch" and not any(vals.get(k) for k in _OUTPUT_OPT_CMDS[name]):
            # `patch [options] [file to patch [patch file]]`: the first positional is the file rewritten.
            # ⚠ `patch -p1 < x.patch` (**no positionals**) yields nothing — the target is inside the patch, not in argv.
            pos, pvals, _u = _split_args(args, _PATCH_VALUE_OPTS)
            if pos:
                d = pvals.get("-d") or pvals.get("--directory")
                out.extend(_literal_targets(
                    [os.path.join(d, pos[0]) if d and not _WRITE_DYNAMIC_PATH.search(d) else pos[0]]))
    elif name == "touch":
        skip_next = False
        for a in args:
            if skip_next:
                skip_next = False; continue
            if a in ("-d", "--date", "-r", "--reference", "-t", "--time"):
                skip_next = True; continue
            if a.startswith(("--date=", "--reference=", "--time=")) or a.startswith("-"):
                continue
            out.append(a)
    elif name == "truncate":
        skip_next = False
        for a in args:
            if skip_next:
                skip_next = False; continue
            if a in ("-s", "--size", "-r", "--reference"):
                skip_next = True; continue
            if a.startswith(("--size=", "--reference=")) or a.startswith("-"):
                continue
            out.append(a)
    elif name in ("perl", "ruby") and any(
            a == "-i" or a.startswith("-i") or
            (a.startswith("-") and not a.startswith("--") and "i" in a[1:])
            for a in args):
        positional, has_expr, skip_next = [], False, False
        for a in args:
            if skip_next:
                skip_next = False; continue
            if a in ("-e", "-E"):
                has_expr = True; skip_next = True; continue
            if a.startswith(("-e", "-E")) and len(a) > 2:
                has_expr = True; continue
            if a.startswith("-"):
                continue
            positional.append(a)
        out.extend(positional if has_expr else positional[1:])
    elif name == "dd":
        for a in args:
            if a.startswith("of="):
                out.append(a[3:])
    return out


_WRITE_CD_CMDS = {"cd", "pushd"}
_WRITE_DYNAMIC_PATH = re.compile(r"[$`*?]")


def _write_cd_target(s):
    """Literal cd/pushd target; dynamic / no argument / `cd -` → None (later relative targets cannot be located).

    ★ The argument list **must go through `strip_redirs` first**: otherwise redirect operands leak into the argument view
      (the same family as in `_seg_targets`):
        · `cd >/dev/null && cat > lib/x.py` → the base became `<repo>/>` and `write_targets` returned
          `['<repo>/>/lib/x.py']` — **the real target `<repo>/lib/x.py` vanished**
          ⇒ the write gate was blind to the command;
        · `cd 2>/dev/null; cat > lib/x.py` → an extra phantom target `<repo>/2/lib/x.py`.
      With them removed both fall back to "cd has no usable operand → target unknown → None", same as bare `cd &&`.
    """
    args = [a for a in strip_redirs(s[1:]) if not a.startswith("-")]
    if not args or args[0] == "-" or _WRITE_DYNAMIC_PATH.search(args[0]):
        return None
    return os.path.expanduser(args[0])


def _resolve_write_target(base, target):
    if os.path.isabs(target):
        return os.path.normpath(target)
    if base is None:
        return None
    return os.path.normpath(os.path.join(base, target))


def _prefix_negated(toks):
    """Parity of `!` before the command position; only real prefixes, not a literal `!` in arguments."""
    neg = False
    for tok in toks:
        if ASSIGN.match(tok) or tok in ("{", "}"):
            continue
        if tok == "!":
            neg = not neg
            continue
        break
    return neg


def _merge_conditional_status(op, prior, executed):
    """Merge the list status when a conditional command may be skipped. None = both {success,failure} possible."""
    if prior is not None or op not in ("&&", "||"):
        return executed
    if op == "&&":
        return False if executed is False else None   # the skipped branch is failure
    return True if executed is True else None         # the skipped branch is success


def _extract_function_defs(items):
    """Replace shell function definitions with ordered `func` events; a definition does not run, it is analysed recursively when called.

    Covers `f(){ ...; }`, `function f { ...; }`, `function f() { ...; }`. The event stays in place so the walker updates the
    function table by AND/OR execution state; collecting globally upfront would leak redefinitions back into earlier calls.
    """
    out, i = [], 0

    def collect(start, first):
        body, j, pending, brace_depth = [], start, list(first), 1
        while j < len(items):
            kind, val = items[j]
            toks = pending if pending is not None else (list(val) if kind == "seg" else None)
            pending = None
            if toks is not None:
                kept = []
                for tok in toks:
                    if tok == "{":
                        brace_depth += 1; kept.append(tok)
                    elif tok == "}":
                        brace_depth -= 1
                        if brace_depth == 0:
                            if kept:
                                body.append(("seg", kept))
                            return body, j
                        kept.append(tok)
                    else:
                        kept.append(tok)
                if kept:
                    body.append(("seg", kept))
            else:
                body.append((kind, val))
            j += 1
        return None, start

    while i < len(items):
        kind, val = items[i]
        # f ( ) { body ; } / function f ( ) { body ; }
        if (kind == "seg" and len(val) in (1, 2) and i + 3 < len(items)
                and (len(val) == 1 or val[0] == "function")
                and items[i + 1] == ("op", "(") and items[i + 2] == ("op", ")")
                and items[i + 3][0] == "seg" and items[i + 3][1]
                and items[i + 3][1][0] == "{"):
            body, end = collect(i + 3, items[i + 3][1][1:])
            if body is not None:
                out.append(("func", ((val[1] if len(val) == 2 else val[0]), body)))
                i = end + 1; continue
        # function f { body ; }
        if kind == "seg" and len(val) >= 3 and val[0] == "function" and "{" in val[2:]:
            brace = val.index("{")
            body, end = collect(i, val[brace + 1:])
            if body is not None:
                out.append(("func", (val[1], body))); i = end + 1; continue
        out.append(items[i]); i += 1
    return out


def _compound_followed_by_pipeline(items, start, opener):
    """Is the closing `(`/`{` of the compound starting at start followed directly by a pipeline operator?"""
    depth = 0
    for idx in range(start, len(items)):
        kind, value = items[idx]
        if opener == "(":
            if kind != "op":
                continue
            if value == "(": depth += 1
            elif value == ")": depth -= 1
        else:
            if kind != "seg":
                continue
            depth += value.count("{") - value.count("}")
        if depth == 0:
            return (idx + 1 < len(items) and items[idx + 1][0] == "op"
                    and items[idx + 1][1] in ("|", "|&"))
    return False


def _cd_cannot_fail(prev_op, target, success, dir_exists) -> bool:
    """Can this `cd` be **proven** not to fail (⇒ the old cwd is never needed again)? Pure; IO is injected via `dir_exists`.

    All four must hold, and any doubt returns False (= keep the old base):
      ① the caller supplied a probe (none = old behaviour wanted);
      ② the `cd` itself runs **unconditionally** (`prev_op` is not `&&`/`||`). ⚠ This **must test `prev_op`,
         not `next_op`**: in `somecmd && cd <dir>; cat > lib/x.py`, a failing `somecmd` means cd never runs and
         the write lands in the **old cwd** — looking only at `next_op` would drop that candidate = a new fail-open;
      ③ the `cd` target is a literal (`cd "$D"` / `cd -` / bare `cd` never qualify);
      ④ every candidate new cwd **really exists** now (a None base = unknown upstream cwd ⇒ no).
    """
    if dir_exists is None or prev_op in ("&&", "||") or target is None or not success:
        return False
    if any(base is None for base in success):
        return False
    try:
        return all(bool(dir_exists(base)) for base in success)
    except Exception:                                  # probe failed = cannot tell = keep the old base
        return False


def _walk_write_targets(stream, bases, function_defs=None, call_stack=(), budget=None,
                        dir_exists=None):
    """Track shell scopes to extract targets. bases = **all possible cwds**; None means a dynamic, unknown cwd.

    A cd in a condition chain cannot collapse to one unknown: `true && cd hermes; write` and `false && cd hermes; write`
    differ in cwd after the semicolon. So "old cwd ∪ new cwd after a successful cd" is kept and every candidate is output; callers
    block only those that land in a harness partition. A cd in a pipeline or background job does not leak to the parent shell.
   
    `dir_exists` (optional, `callable(path) -> bool`) — see "When the old base may be dropped" in `write_targets`.
    Without it behaviour is **exactly** as before.
    """
    out, saved = [], []
    function_defs = {} if function_defs is None else function_defs
    andlist_defs = dict(function_defs)
    budget = [4096] if budget is None else budget
    prev_op, pending_failure, last_status = None, [], None
    group_depth, subshell_depth, skip_subshell_depth, skip_brace_depth = 0, 0, 0, 0
    pending_compound_negated, pipeline_negated = False, False
    subshell_negations, brace_negations = [], []
    subshell_conditions, brace_conditions = [], []
    pipeline_condition, skip_pipeline = None, False
    items = _extract_function_defs(list(stream or []))
    for idx, (kind, item) in enumerate(items):
        budget[0] -= 1
        if budget[0] < 0:
            out.append(SHELLLEX_ANALYSIS_OVERFLOW)
            return out, bases, None
        if kind == "op":
            if skip_subshell_depth:
                if item == "(":
                    skip_subshell_depth += 1
                elif item == ")":
                    skip_subshell_depth -= 1
                continue
            if (item == "(" and ((prev_op == "&&" and last_status is False)
                                  or (prev_op == "||" and last_status is True))):
                skip_subshell_depth = 1
                if _compound_followed_by_pipeline(items, idx, "("):
                    skip_pipeline = True
                prev_op = None
                continue
            if item == "(":
                saved.append((list(bases), list(pending_failure), dict(function_defs)))
                subshell_depth += 1
                subshell_negations.append(pending_compound_negated)
                subshell_conditions.append((prev_op, last_status))
                pending_compound_negated = False
                prev_op = None
            elif item == ")":
                if saved:
                    bases, pending_failure, old_defs = saved.pop()
                    function_defs.clear(); function_defs.update(old_defs)
                subshell_depth = max(0, subshell_depth - 1)
                if subshell_negations and subshell_negations.pop() and last_status is not None:
                    last_status = not last_status
                if subshell_conditions:
                    cond_op, cond_status = subshell_conditions.pop()
                    last_status = _merge_conditional_status(cond_op, cond_status, last_status)
            elif item == "&" and pending_failure:
                # The whole preceding AND list runs in a background subshell; the parent keeps the cwd from before the list.
                bases, pending_failure = list(pending_failure), []
            elif item in (";", "||") and pending_failure:
                bases = list(dict.fromkeys([*bases, *pending_failure]))
                pending_failure = []
            if item in ("|", "|&", "&"):
                # pipeline / a whole background AND list run in a subshell; function definitions there must not leak to the parent.
                function_defs.clear(); function_defs.update(andlist_defs)
            if item in (";", "&") and group_depth == 0 and subshell_depth == 0:
                andlist_defs = dict(function_defs)
            if item in ("&",):
                last_status = None
            if item in (";", "&"):
                pipeline_negated = False
            prev_op = item
            continue

        if skip_subshell_depth:
            continue

        next_op = items[idx + 1][1] if idx + 1 < len(items) and items[idx + 1][0] == "op" else None
        if kind == "seg" and skip_brace_depth:
            skip_brace_depth += item.count("{") - item.count("}")
            continue
        if skip_pipeline:
            if next_op not in ("|", "|&"):
                skip_pipeline = False
            prev_op = None
            continue

        if kind == "func":
            name, body = item
            incoming_op, incoming_status = prev_op, last_status
            if ((prev_op == "&&" and last_status is False)
                    or (prev_op == "||" and last_status is True)):
                if next_op in ("|", "|&"):
                    skip_pipeline = True
                prev_op = None
                continue
            if prev_op in ("&&", "||") and last_status is None and next_op in ("|", "|&"):
                pipeline_condition = (prev_op, last_status)
            if not ((prev_op == "&&" and last_status is False)
                    or (prev_op == "||" and last_status is True)
                    or prev_op in ("|", "|&") or next_op in ("|", "|&", "&")):
                function_defs[name] = body
                last_status = _merge_conditional_status(incoming_op, incoming_status, True)
            prev_op = None
            continue

        # A brace group (`{ ...; }`) runs in the outer shell, but its `;` must not end the snapshot boundary of the outer async AND list.
        command_negated = _prefix_negated(item)
        opens, closes = item.count("{"), item.count("}")
        if opens and ((prev_op == "&&" and last_status is False)
                      or (prev_op == "||" and last_status is True)):
            skip_brace_depth = opens - closes
            if _compound_followed_by_pipeline(items, idx, "{"):
                skip_pipeline = True
            prev_op = None
            continue
        for pos in range(opens):
            brace_negations.append(command_negated if pos == 0 else False)
            brace_conditions.append((prev_op, last_status) if pos == 0 else (None, None))
        if opens and command_negated:
            command_negated = False  # `! {` negates the whole group; settled at the closing `}`.
        if opens:
            prev_op = None
        group_depth += opens - closes
        group_depth = max(0, group_depth)
        s = strip_prefix(item)
        if not s:
            if command_negated:
                pending_compound_negated = not pending_compound_negated
            for _ in range(closes):
                if brace_negations and brace_negations.pop() and last_status is not None:
                    last_status = not last_status
                if brace_conditions:
                    cond_op, cond_status = brace_conditions.pop()
                    last_status = _merge_conditional_status(cond_op, cond_status, last_status)
            continue
        name = os.path.basename(s[0])
        if (prev_op == "&&" and last_status is False) or (prev_op == "||" and last_status is True):
            # A provably dead branch; keep the AND/OR list's state for the following `||`/`&&`.
            if next_op in ("|", "|&"):
                skip_pipeline = True
            prev_op = None
            continue
        incoming_op, incoming_status = prev_op, last_status
        if prev_op in ("&&", "||") and last_status is None and next_op in ("|", "|&"):
            pipeline_condition = (prev_op, last_status)
        if name in _WRITE_CD_CMDS:
            # cd in a pipeline/background runs in a child and cannot change the following shell cwd.
            if prev_op in ("|", "|&") or next_op in ("|", "|&", "&"):
                prev_op = None
                continue
            target = _write_cd_target(s)
            old = list(bases)
            success = ([_resolve_write_target(base, target) for base in old]
                       if target is not None else [None])
            if kw_led(item):
                # ★ A cd inside a control structure **may never run** (`if false; then cd /x && write; fi`), and it became
                #   visible only once keywords are stripped — trusting it is subtractive: in `then cd "$D" && cat > lib/x.py`
                #   an unknown `$D` ⇒ success=[None] ⇒ the old base moves to pending_failure, but the target is **settled in this
                #   very segment**, too early for the merge after `fi` ⇒ empty target set ⇒ **the write gate's deny turns into
                #   allow**. So always strict here = keep old and new base (**only add, never remove**).
                bases = list(dict.fromkeys([*success, *old]))
                prev_op = None
                last_status = None
                continue
            if next_op == "&&":
                # A write right after && runs only if cd succeeded; the failure cwd is reactivated at the unconditional branch after ||/;.
                bases = success + (old if prev_op == "||" else [])
                pending_failure = list(dict.fromkeys([*pending_failure, *old]))
            elif _cd_cannot_fail(prev_op, target, success, dir_exists):
                # ★ An **unconditional cd into a directory that exists right now** cannot fail ⇒ no later command uses
                #   the old cwd, and keeping it only adds a phantom candidate (it caused false blocks on the mirror-host
                #   write gate, and dropping it added no new blocks). ⛔ Drop only when `cd` **provably cannot fail** —
                #   if it fails, the later write really lands in the old cwd, and that path is not relaxed at all.
                bases = list(success)
                pending_failure = []
            else:
                # `cd x || write` / `cd x; write`: the write may be in the old cwd (failure) or the new one (success).
                bases = [*success, *old]
                pending_failure = []
            bases = list(dict.fromkeys(bases))
            prev_op = None
            last_status = None
            continue
        if name == "popd":
            # Same strictness: a popd inside a control structure may not run; wiping cwd to unknown is **subtractive**
            #   (`if [ -n "$X" ]; then popd; fi; cat > lib/x.py` would lose every relative target → write gate fails open).
            bases = list(dict.fromkeys([*bases, None])) if kw_led(item) else [None]
            prev_op = None
            last_status = None
            continue

        if name in function_defs and name not in call_stack:
            if len(call_stack) >= 128:  # far below Python's recursion limit; both hooks fail closed on the dedicated flag.
                out.append(SHELLLEX_ANALYSIS_OVERFLOW)
                return out, bases, None
            old = list(bases)
            isolated = prev_op in ("|", "|&") or next_op in ("|", "|&", "&")
            child_defs = dict(function_defs) if isolated else function_defs
            sub_out, sub_bases, sub_status = _walk_write_targets(
                function_defs[name], list(bases), child_defs, (*call_stack, name), budget,
                dir_exists=dir_exists)
            out.extend(sub_out)
            if not isolated:
                bases = sub_bases
                if next_op == "&&":
                    pending_failure = list(dict.fromkeys([*pending_failure, *old]))
            last_status = (not sub_status) if command_negated and sub_status is not None else sub_status
            if pipeline_negated and next_op not in ("|", "|&"):
                if last_status is not None:
                    last_status = not last_status
                pipeline_negated = False
            merge_op, merge_status = pipeline_condition or (incoming_op, incoming_status)
            if next_op not in ("|", "|&"):
                pipeline_condition = None
            last_status = _merge_conditional_status(merge_op, merge_status, last_status)
            prev_op = None
            continue

        for target in _seg_targets(item):
            for base in bases:
                resolved = _resolve_write_target(base, target)
                if resolved is not None:
                    out.append(resolved)

        if name in _SHELLS:
            args = s[1:]
            for pos, arg in enumerate(args):
                if (arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]
                        and pos + 1 < len(args)):
                    sub_out, _, _ = _walk_write_targets(
                        segment_stream(args[pos + 1]), list(bases), dict(function_defs), call_stack, budget,
                        dir_exists=dir_exists)
                    out.extend(sub_out)
                    break  # shell -c is a subshell; its cwd does not leak
        last_status = True if name == "true" else False if name == "false" else None
        if command_negated and next_op in ("|", "|&"):
            pipeline_negated = not pipeline_negated
        elif command_negated and last_status is not None:
            last_status = not last_status
        if pipeline_negated and next_op not in ("|", "|&"):
            if last_status is not None:
                last_status = not last_status
            pipeline_negated = False
        merge_op, merge_status = pipeline_condition or (incoming_op, incoming_status)
        if next_op not in ("|", "|&"):
            pipeline_condition = None
        last_status = _merge_conditional_status(merge_op, merge_status, last_status)
        prev_op = None
    return out, bases, last_status


def write_targets(cmd: str, cwd: str = ".", *, dir_exists=None):
    """Target paths **written** by the command string (redirect / sed -i / tee / cp,mv,install dest / dd of= / bash -c recursion).

    Conservative static extraction: forms it cannot resolve (variables, process substitution, eval strings…) are **missed** — a miss is
    not a false block; callers block only targets in the harness class (a non-path token such as a sed expression is harmless, it never classifies).
    Parse failure / empty → [].

    ## When the old base may be dropped (`dir_exists`)

    Default (`dir_exists=None`) **behaves exactly as before**: for `cd x; write` both the candidate under the old cwd
    and the one under the new cwd are reported — `cd` may fail, and then the write really lands in the old cwd.

    Cost: `cd <another repo>; git checkout -- tests/x.py` also yields `<harness repo>/tests/x.py`,
    and names like `tests/` `lib/` `bin/` exist in **other repos too** ⇒ the mirror-host write gate blocks legitimate work there.
    A replay of real Bash commands showed such false blocks, and dropping the base added no new blocks.

    With `dir_exists(path) -> bool` (`os.path.isdir` will do): after an **unconditional `cd` into a directory that exists right now**
    the old base is dropped — that `cd` cannot fail, so no later command uses the old cwd.
    ⛔ Drop only when it is **provably** unable to fail: `cd "$D"` (unknown), `cd /typo` (missing), `cd x || write`
    (conditional) all keep both candidates. ⚠ The probe reflects **call time**; a directory created in the same command
    (`mkdir X; cd X`) is not seen → old base kept (the strict direction).
    """
    stream = segment_stream(cmd or "")
    if not stream:
        return []
    base = os.path.normpath(cwd or ".")
    out, _, _ = _walk_write_targets(stream, [base], dir_exists=dir_exists)
    # Complex Bash control flow is not interpreted in full here. When a condition chain + pipeline also nests compound/function/negation,
    # the syntax-level write targets are added as a fail-closed fallback: it may block a dead branch, but never misreads a real harness write
    # as "no target". Simple commands still use the precise state/cwd model above.
    has_pipeline = any(
        kind == "op" and item in ("|", "|&")
        for kind, item in (stream or [])
    )
    has_conditional = any(
        kind == "op" and item in ("&&", "||")
        for kind, item in (stream or [])
    )
    quoted = _unquoted_spans(cmd or "")
    has_compound = any(
        char in "(){}" and not quoted[pos]
        for pos, char in enumerate(cmd or "")
    )
    has_function = any(kind == "func" for kind, _ in _extract_function_defs(list(stream)))
    has_negation = any(
        kind == "seg" and _prefix_negated(item)
        for kind, item in stream
    )
    if (has_conditional and has_pipeline
            and (has_compound or has_function or has_negation)):
        for toks in segments(cmd) or []:
            for target in _seg_targets(toks):
                resolved = _resolve_write_target(base, target)
                if resolved is not None:
                    out.append(resolved)
    # dedupe keeping order, drop empties
    seen, res = set(), []
    for t in out:
        if t and t not in seen:
            seen.add(t); res.append(t)
    return res
