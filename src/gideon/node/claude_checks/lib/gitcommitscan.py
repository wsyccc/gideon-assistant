"""gitcommitscan —— recognize git invocations in a command string (subcommand, arguments, env prefix, target repo).
bl-ca444dc9 took over maintenance from dev-harness (a836e90a), criteria unchanged; manual: docs/design/claude-checks.md.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

_LIB_DIR = os.path.dirname(os.path.realpath(__file__))
if _LIB_DIR not in sys.path:                       # allow `import gitcommitscan` (the hook side goes through lib.gitcommitscan)
    sys.path.insert(0, _LIB_DIR)

import shelllex as _SL

# `git <these options> <value>` —— the value must be skipped, not taken as the subcommand (note: `commit -C` differs, see header note).
GIT_VAL_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path"}

# File status priority: added / deleted (signal relevant) outranks plain modified; with several sources for one path take the higher.
_STATUS_RANK = {"A": 3, "D": 3, "M": 1, "T": 1, "U": 1, "B": 1, "X": 1}


# ─────────────────────────── pure functions ───────────────────────────

def has_commit_all(t: str) -> bool:
    """Is this commit -a/--all (including merged short options -am/-av)?"""
    if t == "--all":
        return True
    if t.startswith("--"):
        return False
    if t.startswith("-") and len(t) > 1:
        return "a" in t[1:]
    return False


def add_is_all(t: str) -> bool:
    """Is this an add-everything option (-A/--all/-u/--update/merged short options containing A|u, such as -Av)?"""
    if t in ("--all", "--update", "--no-ignore-removal", "--ignore-removal"):
        return True
    if t.startswith("--"):
        return False
    if t.startswith("-") and len(t) > 1:
        return "A" in t[1:] or "u" in t[1:]
    return False


#: The shell **reserved word** table / `function <name>` table / stripping / `kw_led` —— **all come from the shared lexer `lib/shelllex`**
#: (bk-xxxxxxxx). ⛔ **Do not define another copy in this module**: when bk-xxxxxxxx moved the tables down into shelllex, this module
#: was being changed by another agent and was left alone, so the repo held two copies of one table, kept from drifting only by a regression lock comparing them.
#: The bug itself (bk-xxxxxxxx), recorded as is: `if true; then git commit -m x; fi` splits into
#: `['then','git','commit','-m','x']` —— the command position is `then`, `git` is pushed to second ⇒ `git_sub()` says no
#: ⇒ **neither hard commit gate fires** (no debt is even recorded). Where the table stops (why `for`/`in`/`case` are not in it,
#: why "keep stripping until git appears" is not allowed) is written above `lib/shelllex.py::SHELL_KEYWORDS`, the single truth.
#: This module's guard remains: `test_control_structure_words_do_not_create_false_commits`
#: (`do echo git commit` must not be stripped into a real commit).
SHELL_KEYWORDS = _SL.SHELL_KEYWORDS               # —— alias for old references, **not** a second definition
_KW_WITH_NAME = _SL.KW_WITH_NAME                  # —— same
strip_shell_keywords = _SL.strip_keywords         #: = shelllex.strip_keywords (literally the same meaning, merged)
kw_led = _SL.kw_led                               #: = shelllex.kw_led (literally the same meaning, merged)


def _strip_prefix(seg):
    """This module's single "strip down to the command position" = **the shared lexer's** (assignments / wrapper words / brace groups / reserved words / leading redirections).
    ⛔ Do not write another stripping here. This used to be `_SL.strip_prefix(strip_shell_keywords(seg))` —— the extra
    `strip_shell_keywords` layer has been **redundant** since bk-xxxxxxxx (`_SL.strip_prefix` already strips reserved words),
    it only posed as a criterion and was removed (bk-xxxxxxxx)."""
    return _SL.strip_prefix(seg)


def git_sub(seg):
    """Is the command position after stripping the segment prefix git; if so return (subcmd, idx_after_subcmd, repo_hint, alias_extra_args, repo_opts),
    else (None, 0, None, [], {}). `alias_extra_args` = extra arguments carried by an alias (`alias.ci='commit -a'` → ["-a"]).
    `repo_opts` = {"git_dir": …, "work_tree": …} (the segment's own `--git-dir`/`--work-tree`, both spellings;
    see header note "target repo determination" —— these used to be skipped entirely, so a firmware repo commit fell back to this repo = false block, and the reverse pointing at this repo = miss).
    ★ The return value **only grows, order unchanged**: old callers slicing the first items (e.g. `git_sub(seg)[:3]` in lib/findings/hookutil) are unaffected.
    ★ Recognizes `git -c alias.<name>=<real subcommand>` (R3 S2): the command position of `git -c alias.ci=commit ci -m x` is `ci`,
      without expansion commit is not found (deliberate evasion, but the criterion is one line: map the alias back to the real subcommand)."""
    s = _strip_prefix(seg)
    if not s or os.path.basename(s[0]) != "git":
        return None, 0, None, [], {}
    i, repo_hint, alias, alias_extra, opts = 1, None, {}, {}, {}
    while i < len(s):
        t = s[i]
        if t == "-C" and i + 1 < len(s):
            repo_hint = s[i + 1]; i += 2; continue
        if t in ("--git-dir", "--work-tree") and i + 1 < len(s):
            opts["git_dir" if t == "--git-dir" else "work_tree"] = s[i + 1]; i += 2; continue
        if t.startswith("--git-dir="):
            opts["git_dir"] = t.split("=", 1)[1]; i += 1; continue
        if t.startswith("--work-tree="):
            opts["work_tree"] = t.split("=", 1)[1]; i += 1; continue
        if t in ("-c", "--config-env") and i + 1 < len(s):
            v = s[i + 1]
            if v.startswith("alias.") and "=" in v:
                k, real = v[len("alias."):].split("=", 1)
                parts = real.split()
                if k and parts:
                    alias[k] = parts[0]
                    if len(parts) > 1:
                        alias_extra.setdefault(k, []).extend(parts[1:])   # the -a of `alias.ci='commit -a'` must not be lost (R4 S3)
            i += 2; continue
        if t in GIT_VAL_OPTS and i + 1 < len(s):
            i += 2; continue
        if t.startswith(("--git-dir=", "--work-tree=", "-C")):
            i += 1; continue
        if t.startswith("-"):
            i += 1; continue
        # alias expansion (see header note): extra arguments of the alias (e.g. alias.ci='commit -a') are put back into this segment's args for the caller to scan.
        return alias.get(t, t), i + 1, repo_hint, alias_extra.get(t, []), opts
    return None, i, repo_hint, [], opts


def _scan_commit_args(args: list, r: dict) -> None:
    """Scan `git commit` arguments: -a/--all, --amend, message (all forms of -m/--message/-F/--file), -- pathspec."""
    want = None                        # "m" = next token is the message; "F" = next token is the message file
                                       # "P" = next token is the list file of --pathspec-from-file (a value, not a pathspec)
    after_dd = False
    for t in args:
        if after_dd:
            r["pathspec"].append(t); continue
        if want == "m":
            r["messages"].append(t); want = None; continue
        if want == "F":
            r["message_files"].append(t); want = None; continue
        if want == "P":
            # ★ This value must be **consumed** (bk-xxxxxxxx): it used to fall into bare_args → taken as a bare pathspec candidate,
            #   and if the list file happened to exist the commit got narrowed to "commit only this txt" = wrong both ways.
            r["pathspec_files"].append(t); want = None; continue
        if t == "--":
            after_dd = True; continue
        # ★ `--pathspec-from-file=<F>` / `--pathspec-file-nul` (bk-xxxxxxxx): the path list is in a **file**,
        #   invisible lexically ⇒ this commit's pathspec **cannot be computed**. **Strict**, same as the add leg:
        #   ① supply source computed over the whole repo (`commit_specs` returns `:/`); ② never used for --only narrowing (narrowing = dropping files = the permissive direction).
        #   The commit leg used to miss both options → with a clean index this command passed the gate with rc=0, while real git commits the
        #   **worktree content** of the listed paths (the add leg was made strict long ago under R3 S1; one leg strong, one weak).
        if t == "--pathspec-from-file":
            r["pathspec_unknown"] = True; want = "P"; continue
        if t.startswith("--pathspec-from-file="):
            r["pathspec_unknown"] = True
            r["pathspec_files"].append(t.split("=", 1)[1]); continue
        if t == "--pathspec-file-nul":
            r["pathspec_unknown"] = True; continue
        if t == "--all":
            r["all_flag"] = True; continue
        if t == "--amend":
            r["amend"] = True; continue
        if t in ("-i", "--include"):
            r["include"] = True; continue          # `-i`: whole index ∪ pathspec (default is --only, see commit_specs)
        if t in ("-o", "--only"):
            continue                               # explicit --only = default semantics, nothing extra to record
        if t in ("-m", "--message"):
            want = "m"; continue
        if t.startswith("--message="):
            r["messages"].append(t.split("=", 1)[1]); continue
        if t in ("-F", "--file"):
            want = "F"; continue
        if t.startswith("--file="):
            r["message_files"].append(t.split("=", 1)[1]); continue
        if t.startswith("--"):
            continue
        if not t.startswith("-"):
            # Bare token: may be a pathspec (`git commit -m x lib/foo.py`) or the value of `-C <ref>`.
            # A pure function does not guess —— collect into bare_args; the caller decides by "does this path really exist in the repo" whether it is a pathspec
            # (dev-review R2 M4: a pathspec narrows the "docs checked" scope; guessing wrong **blocks falsely**, so better not narrow).
            r["bare_args"].append(t)
            continue
        if t.startswith("-") and len(t) > 1:
            # Merged short options: -am "msg" / -m"msg" (after lexing = -mmsg) / -Fpath / -av.
            # ★ Characters after a value-taking short option (m/F) are the **value**, not flags —— so look for a only in the part **before** it
            #   (otherwise the a in `-mattached` is taken as `-a`, counting unrelated worktree changes into this commit → false block).
            cluster = t[1:]
            idxs = [cluster.index(k) for k in ("m", "F") if k in cluster]
            cut = min(idxs) if idxs else len(cluster)
            if has_commit_all("-" + cluster[:cut]):
                r["all_flag"] = True
            if "i" in cluster[:cut]:                   # the i of `-im msg` = --include (R7 S2: only a was checked before)
                r["include"] = True
            if idxs:
                key, rest = cluster[cut], cluster[cut + 1:]
                if rest:
                    (r["messages"] if key == "m" else r["message_files"]).append(rest)
                else:
                    want = key
            continue
    return None


_CD_CMDS = {"cd", "pushd"}
# Non-literal target (variable interpolation / command substitution / glob) → directory cannot be computed, record cwd as None (unknown).
# ★ `~` and `$HOME`/`${HOME}` **do not count** as uncomputable (dev-review R2 M5: this repo's own README teaches
#   `cd ~/dev_harness && git add -A && …`; treating it as unknown degrades to everything → other agents' WIP counted in → **normal commits falsely blocked**).
_NONLITERAL = ("$", "`", "*", "?")
_HOME_PREFIXES = ("$HOME", "${HOME}")


def _expand_home(tgt: str) -> str:
    """Replace a `~` / `$HOME` / `${HOME}` prefix with the real home (pure text, no shell). Other `$` forms untouched."""
    if tgt == "~" or tgt.startswith("~/"):
        return os.path.expanduser(tgt)
    for pre in _HOME_PREFIXES:
        if tgt == pre or tgt.startswith(pre + "/"):
            return os.path.expanduser("~") + tgt[len(pre):]
    return tgt


def _cd_raw_target(s):
    """**Raw text** of the target of a `cd`/`pushd` segment (first non-option argument; none → None). Unknown ones are numbered by it, see _unk_slot."""
    args = [t for t in s[1:] if not t.startswith("-")]
    return args[0] if args else None


def _cd_target(s, assigns_certain=None):
    """`cd`/`pushd` segment → new cwd (relative to the payload cwd, or absolute); None (unknown) if uncomputable.
    `cd` (no argument = home) / `cd -` (previous) / non-literal target → None. `~`/`$HOME` prefixes are expanded first (see _expand_home).

    ★ **`cd $D` is first expanded once using assignments in the same string** (bk-xxxxxxxx, measured and fixed): this repo's recommended practice is
      to assign a long path (scratchpad / isolated clone) to a variable and then `cd $D` —— this used to be judged "unknown",
      falling back to **the payload cwd's repo** ⇒ two consequences at once: ① a commit in a temp repo under `/tmp` (building fixtures, an isolated clone for mutation
      probes) was stopped with exit2 by `require-docs-sync`, and `--no-verify` is globally banned = **commit deadlock**;
      ② the deny text listed uncommitted files of co-resident agents **in this repo** as "behaviour-surface changes of this commit", very misleading.
      All four forms measured (`$D` / `"$D"` / `${D}` / `$D/subpath`) hit it; `cd <literal>` was judged right all along.
    ⛔ Takes **`assigns_certain`** only (not `assigns`): this is a **loosening** use ——
      in `if false; then D=/tmp/x; fi; cd $D && git commit` that assignment never ran; believing it = bypassing the gate.
    ⛔ If the candidate is **not unique, treat as uncomputable**: `D=/a; D=/b; cd $D` cannot be told statically, fall back strictly (same direction as
      `expand_word`'s "one uncomputable candidate → all uncomputable").
    ⛔ Still has non-literal characters after expansion (glob / leftover `$`) → None as before."""
    args = [t for t in s[1:] if not t.startswith("-")]
    if not args:
        return None                                    # `cd` without argument = $HOME, but unrelated to this repo → unknown
    tgt = _expand_home(args[0])
    if any(c in tgt for c in _NONLITERAL):
        cands = expand_word(tgt, assigns_certain or {})
        if not cands or len(cands) != 1:
            return None
        tgt = _expand_home(cands[0])
        if any(c in tgt for c in _NONLITERAL):
            return None
    return tgt


def _seg_addr(r: dict, cwd_rel, unk: tuple, hint=None, extra=None):
    """**Target address** of a segment (pure function, only reads / writes the unknown registry in r) —— used to judge "are the `git init` segment and the `git commit` segment at the same address".

    ★ Why a single boolean `init` is not enough (dev-review R1 M2, three forms measured bypassing the gate):
      `cd /tmp/fx && git init && cd $REPO && … && git commit` / `git commit … ; git init /tmp/fx`
      —— with init and commit at **different addresses** (or init even after the commit), a whole-string boolean also judges a commit to this repo as "freshly made repo" → allowed.
    ★ But a **non-literal path cannot be an exact address** (dev-review R2 must-fix#1, regression of the original bk-xxxxxxxx symptom):
      in `git init "$T" && cd "$T" && git commit`, init's target and cd's target **are the same place**,
      the old code recorded the former as `("p","$T")` and the latter as unknown → never equal → a batch of common fixture forms falsely blocked again.
      Now: non-literal text is normalized by `_unk_slot` to **the same unknown number** (same text = same address).
    Representation: `("p", normalized path)` = exact directory; `("u", unknown number, relative fragment)` = some uncomputable directory (same address only with the same number).
    """
    parts = [p for p in (hint, extra) if isinstance(p, str) and p]
    for i in range(len(parts) - 1, -1, -1):            # start from the last path that "can be located", append the rest as relative fragments
        p = _expand_home(parts[i])
        if not is_literal_path(p):                     # `$T` / `` `pwd` `` / glob → unknown (normalized by text; `$T/r` splits into `$T` + `r`)
            slot, sub = _unk_addr(r, p)
            rest = [x for x in [sub, *parts[i + 1:]] if x]
            return ("u", slot, os.path.normpath(os.path.join(*rest)) if rest else "")
        if os.path.isabs(p):
            return ("p", os.path.normpath(os.path.join(p, *parts[i + 1:])))
    if cwd_rel is None:
        uid, urel = unk
        rel = os.path.normpath(os.path.join(urel, *parts)) if parts else (urel or "")
        return ("u", uid, rel)
    base = cwd_rel or "."
    return ("p", os.path.normpath(os.path.join(base, *parts)) if parts else os.path.normpath(base))


_UNK_BRACE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _norm_unk_token(t: str) -> str:
    """**Light normalization** of an unknown key: expand `~`/`$HOME` (same as the cd leg, R3 should#2), `${T}`→`$T`, drop trailing `/`.
    ★ Only these three: same text ≠ truly same address (the variable may be reassigned); err **loose** here —— judging same address at most allows
      "git init in the same string + uncomputable target" once more, and that class is allowed by design anyway (see docs/design/…gate.md §6 known limits);
      judging different addresses instead would **block falsely** (firmware repo commit stopped), so rather loose than tight."""
    t = _UNK_BRACE.sub(r"$\1", _expand_home(t))
    return t.rstrip("/") or t


#: "One variable + the literal subpath after it" (`$T/r` / `${T}/a/b`; after `_norm_unk_token`).
_VAR_SUBPATH = re.compile(r"^(\$[A-Za-z_][A-Za-z0-9_]*)((?:/[^/$`*?]+)+)$")


def _unk_addr(r: dict, token) -> tuple:
    """Non-literal target → `(unknown number, relative fragment)`. ★ `$T/r` splits into **`$T`'s number + `r`** (bk-xxxxxxxx, hit for real):
    in `cd $T && git init -q r && … && git -C $T/r commit` the init segment records `($T's number, "r")`, while the old `-C $T/r` handling opened
    another number from the whole text ⇒ never the same address ⇒ the fixture repo's commit judged as this repo's ⇒ falsely blocked by the commit gate (require-placement even fell back to full reconciliation and named other people's files).
    Only this form, "one variable + literal subpath" (other non-literals are still registered by the whole text); errs **loose**, same reason as `_norm_unk_token`."""
    if isinstance(token, str) and token:
        m = _VAR_SUBPATH.match(_norm_unk_token(token))
        if m:
            return _unk_slot(r, m.group(1)), os.path.normpath(m.group(2).lstrip("/"))
    return _unk_slot(r, token), ""


def _unk_slot(r: dict, token) -> int:
    """Non-literal target (`$T` / `$(mktemp -d)` …) → **stable unknown number**: the same text always gets the same number
    (`cd "$T"` twice = the same place; `git init "$T"` and `cd "$T"` same address). No text (e.g. `popd`) → a new number each time."""
    if not isinstance(token, str) or not token:
        r["_unk"] += 1
        return r["_unk"]
    key = _norm_unk_token(token)
    slots = r.setdefault("_unk_map", {})
    if key not in slots:
        r["_unk"] += 1
        slots[key] = r["_unk"]
    return slots[key]


def fresh_init_for_commit(sc) -> bool:
    """Was the target repo of this commit **created by `git init` in the same command string** (pure function).
    Criterion = a `git init` segment exists that is **before the commit segment** and **at the same address** (see _seg_addr).
    ⚠ Only init (used by `block-mirror-harness-write`, a deliberately stricter gate); `commit_target` uses `fresh_repo_for_commit`."""
    return _fresh_in(sc, "init_addrs")


def fresh_repo_for_commit(sc) -> bool:
    """Was the target repo of this commit **created / cloned in the same command string** (pure function; `fresh_init` of `commit_target`).

    ★ `git clone <src> <dest>` **creates a repo at dest** just like `git init <dest>` (bk-xxxxxxxx,
      hit three times in one dispatch): `git clone -q $SRC $S/x && R=$S/x … git -C $R commit` commits into a temp clone,
      while the old init-only criterion said "not freshly made" → fell back to cwd (harness worktree) → recorded the worktree's uncommitted changes as review debt.
    Criterion same as init: the clone segment is **before the commit segment** and dest is at the **same address** as the commit segment."""
    return _fresh_in(sc, "init_addrs") or _fresh_in(sc, "clone_addrs")


def _fresh_in(sc, key: str) -> bool:
    if not isinstance(sc, dict):
        return False
    addr, seq = sc.get("commit_addr"), sc.get("commit_seq")
    if addr is None or seq is None:
        return False
    return any(s < seq and a == addr for s, a in sc.get(key) or [])


#: **Value-taking** options of `git clone` (value is the next token; attached `--depth=1` starts with `-`, skipped naturally).
#: Missing one = its value taken as `<repo>` / `<dir>` ⇒ wrong dest ⇒ different address from commit ⇒ falls back to cwd as before (= pre-change behaviour, no loosening).
CLONE_VAL_OPTS = {"-o", "--origin", "-b", "--branch", "-u", "--upload-pack", "--reference",
                  "--reference-if-able", "--separate-git-dir", "--depth", "--shallow-since",
                  "--shallow-exclude", "-j", "--jobs", "--template", "-c", "--config", "--filter",
                  "--server-option", "--bundle-uri", "--ref-format", "--revision"}


def clone_dest(args):
    """Arguments of a `git clone` segment → **raw text** of the target directory (pure function); unrecognized → None.

    `git clone [<options>…] <repo> [<dir>]`: the second non-option word is dir; without dir → git takes the "humanish" part of repo
    (last component without `.git` / trailing `/`) —— derived only when repo is literal (with `git clone $SRC` where it lands is unknown → None)."""
    pos, skip = [], False
    for t in args or []:
        if skip:
            skip = False
            continue
        if t == "--":
            continue
        if t.startswith("-"):
            skip = t in CLONE_VAL_OPTS
            continue
        pos.append(t)
    if len(pos) >= 2:
        return pos[1]
    if len(pos) == 1 and is_literal_path(pos[0]):
        base = pos[0].rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        if base.endswith(".git"):
            base = base[:-4]
        return base or None
    return None


#: **Value-taking** options of `git init` (value is the next token; attached `--initial-branch=main` starts with `-`, skipped naturally).
#: `--shared` is not included: its value can only be attached (`--shared[=<perm>]`); written alone, the next word is the directory.
#: Missing one = its value taken as `<dir>` ⇒ different address from commit ⇒ falls back to cwd (bk-xxxxxxxx was exactly a missing `-b`).
INIT_VAL_OPTS = {"-b", "--initial-branch", "--template", "--separate-git-dir", "--object-format",
                 "--ref-format"}


def init_dir(args):
    """Arguments of a `git init` segment → **raw text** of the directory argument (pure function); no directory → None (= created in the current directory).

    `git init [<options>…] [<dir>]`: the first non-option word; values of value-taking options (`INIT_VAL_OPTS`) do not count."""
    skip = False
    for t in args or []:
        if skip:
            skip = False
            continue
        if t == "--":
            continue
        if t.startswith("-"):
            skip = t in INIT_VAL_OPTS
            continue
        return t
    return None


def _resolve_known(word, assigns, _depth: int = 0):
    """Substitute variable references in a word that have **exactly one certain candidate**, leave the rest as is (pure function; **only for judging "same address"**).

    ★ Why not `expand_word` (bk-xxxxxxxx): that one is all or nothing —— with `R=$S/x`, `S=$(mktemp -d)`,
      `$R` as a whole is uncomputable → registered as the unknown of `$R`, while `git clone … $S/x` registers as the unknown of `$S` + `x`
      ⇒ the same address yet never equal. Here only `$R` is replaced by `$S/x`; `$S` is left for `_unk_addr` to normalize.
    ⛔ Takes **`assigns_certain`** only (loosening direction: judged same address → more likely "freshly made repo" → allowed), same reason as `_cd_target`.
    ⛔ **Values containing command substitution are not substituted** (`S=$(mktemp -d)`): two `$(mktemp -d)` look identical once hoisted, substituting would judge
      two different temp directories as the same address (`A=$(…); B=$(…); git init $A; git -C $B commit` would become a "freshly made repo").
    ⛔ A variable with **non-unique candidates** → the whole word returned as is (cannot be told statically, no loosening)."""
    if not isinstance(word, str) or "$" not in word or not assigns or _depth > _EXPAND_DEPTH_MAX:
        return word
    out, pos, changed = [], 0, False
    for m in _VAR_REF.finditer(word):
        name = m.group(1) or m.group(2)
        vals = assigns.get(name) or []
        if len(vals) > 1:
            return word
        out.append(word[pos:m.start()])
        v = vals[0] if vals else None
        if v is not None and "$(" not in v and "`" not in v and v != m.group(0):
            out.append(v)
            changed = True
        else:
            out.append(m.group(0))
        pos = m.end()
    out.append(word[pos:])
    res = "".join(out)
    return _resolve_known(res, assigns, _depth + 1) if changed else res


_ASSIGN_CMDS = {"export", "declare", "local", "typeset", "readonly"}
#: How many candidate values are recorded per variable at most (beyond → stop; an incompletely recorded variable at worst makes `expand_word` say "uncomputable" sooner,
#: still the strict direction). Keeps pathological long commands from blowing up the scan result.
_ASSIGN_MAX_VALS = 16


def _put_assign(r: dict, token: str, certain: bool = True) -> None:
    """Record a `NAME=value` token into `r["assigns"]` (all values of the same name, deduplicated, bounded).

    ★ `certain=False` = this assignment **may never have run** (on the same line as a control structure, or after `||`).
      It still goes into `assigns` (consumers there are all **strict**; one more candidate only makes them more conservative), but **not**
      `assigns_certain` —— the latter serves **loosening** consumers (`cd` directory resolution), which may only
      take "assignments that definitely ran", or `if false; then D=/tmp/x; fi; cd $D && git commit` becomes a bypass."""
    k, v = token.split("=", 1)
    vals = r.setdefault("assigns", {}).setdefault(k, [])
    if v not in vals and len(vals) < _ASSIGN_MAX_VALS:
        vals.append(v)
    if certain:
        cvals = r.setdefault("assigns_certain", {}).setdefault(k, [])
        if v not in cvals and len(cvals) < _ASSIGN_MAX_VALS:
            cvals.append(v)


#: **Environment variable** forms of repo hints that change "which repo this git command hits" (bk-xxxxxxxx, following bk-xxxxxxxx).
#: The bug: `GIT_DIR=<this repo>/.git git commit` (cwd in another worktree or outside the repo) passed both commit gates with **rc=0**,
#: yet the code really landed in this repo —— `shelllex.strip_prefix` drops leading assignments, and the criterion only looked at `--git-dir=`/`--work-tree=`.
#: Priority versus explicit options follows git's real semantics: **explicit options win** (`GIT_DIR=a git --git-dir=b commit` hits b).
#: ★ `GIT_INDEX_FILE` is in this table too (bk-xxxxxxxx), but it is **not a repo hint** ——
#:   it swaps the **index**, and git has no `--index-file` global option ⇒ it can only be passed to the query process via `env=`. So:
#:   ① `ropts` picks only the two keys `git_dir`/`work_tree` (written key by key in `_walk` below, not the whole dict poured in);
#:   ② the index path goes through `index_file_for()` + `query_env()`, entirely separate from repo hints.
#:   (This table used to leave it out on purpose: "mixing it in gives a fake implementation that looks wired but is not" —— now it is really wired:
#:    every query takes an `env` parameter; regression locks are the temp index cases in tests/test_require_dev_review.py.)
GIT_ENV_KEYS = {"GIT_DIR": "git_dir", "GIT_WORK_TREE": "work_tree",
                "GIT_INDEX_FILE": "index_file"}
#: Sentinel when the index this git command really reads / writes cannot be computed as a literal. ⛔ Consumers must **fail closed**:
#:   then "what is in the shared index" has nothing to do with "what this commit takes", and the computed file set is not trustworthy.
INDEX_FILE_UNKNOWN = "__GIT_INDEX_FILE_UNKNOWN__"
_UNSET_CMDS = {"unset"}


def _lead_assigns(seg) -> list:
    """List of **deterministically visible** `NAME=value` tokens at the segment start (skips wrapper words such as `env`/`sudo` and brace groups;
    same rules as `shelllex.strip_prefix`, so `env GIT_DIR=x git …` and `GIT_DIR=x git …` are treated alike).
    ★ Shell reserved words are stripped first here too (bk-xxxxxxxx): the assignment prefix of `then GIT_DIR=x git commit` comes after `then`."""
    seg = strip_shell_keywords(seg or [])
    out, i, n = [], 0, len(seg)
    while i < n:
        t = seg[i]
        if _SL.ASSIGN.match(t):
            out.append(t); i += 1; continue
        if t in _SL.GROUP_TOKENS or os.path.basename(t) in _SL.WRAPPERS:
            i += 1; continue
        break
    return out


def seg_git_call(seg):
    """Segment → `(subcmd|None, args_after_subcmd, [(env name, env value), …])` (pure function, all at once).

    ★ Why it is needed (iron rule 5, bk see the header note of `lib/gatebypass.py`): a consumer judging "does the **env prefix** of this `git push`
      switch off some check" needs **three things aligned at once** —— the subcommand, the arguments after it,
      and the segment's own env prefix. In this module these are `git_sub` / `_strip_prefix` / `_lead_assigns`,
      **the latter two private**; a consumer stripping the prefix itself = sooner or later one layer short (reserved word `then` / wrapper `env`
      / brace group), and one layer short shows as **the whole command being invisible**, not as judging wide —— exactly the bk-xxxxxxxx form.
      So a public shell is provided here; `gatebypass` and similar future consumers go through it, ⛔ do not rewrite prefix stripping outside the module.

    · `subcmd is None` → the command position of this segment is not git (or git has no subcommand).
    · `args_after_subcmd` includes extra arguments brought by alias expansion (the `-a` of `alias.ci='commit -a'`).
      ⛔ **Redirections are deliberately not removed here**, **intentionally unlike** the `gargs` in `scan_stream` (used by the path / write target legs) ——
      this went wrong once, in the most expensive place: the only consumer of this function is `lib/gatebypass` (the gate banning
      `--no-verify`), which asks "**is some flag present** in this argv". After shlex eats the quotes,
      the value in `-m ">"` looks exactly like a real redirection operator ⇒ `strip_redirs` would remove `>` **and the token after it**
      ⇒ the `--no-verify` of `git commit -m '>' --no-verify` **vanishes on the spot**, and that absolute-ban gate goes completely
      blind to this form (it is `if not hits: allow()`, no second leg behind it).
      The two kinds of consumers fail in opposite directions, so there must be two views:
        · asking "which paths are written / which pathspecs committed" → remove (otherwise `>` / log names / fd numbers count as paths, see the
          three real hits in the header note of `strip_redirs`); wrongly removing a value at worst counts one path fewer = strict direction.
        · asking "is this flag in argv" → **must not remove** (wrongly removing a value may swallow the flag itself = permissive direction).
    · Values in the env pairs are **raw text** (may be non-literal like `$X`) —— "can it be computed as a literal" is up to the consumer's own
      failure direction; this function does not decide for it.
    """
    s = _strip_prefix(seg)
    sub, j, _hint, extra, _opts = git_sub(seg)
    # ⛔ Do not remove redirections —— reason in the ★ paragraph above (removing would swallow the flag in `-m '>' --no-verify`).
    # ★ Concatenation **order** matches `gargs` in `_walk` (dev-review nit#28): **alias arguments first**
    #   —— that is how real git expands (`alias.ci='commit -a'` + `git ci foo` → `git commit -a foo`).
    #   The only consumer today (`lib/gatebypass`) asks "is some flag present" = order independent,
    #   but two places giving **different orders** for the same thing is itself a source of drift: the next consumer reading arguments by position would trip on it.
    args = (list(extra) + list(s[j:])) if sub is not None else []
    pairs = [(t.split("=", 1)[0], t.split("=", 1)[1]) for t in _lead_assigns(seg)]
    return sub, args, pairs


def seg_git_env(seg) -> dict:
    """Repo hints in the segment's **own** env prefix → `{"git_dir": …, "work_tree": …}` (pure function).
    With several assignments of a name the **last** wins (as in shell: `GIT_DIR=a GIT_DIR=b git …` uses b)."""
    out: dict = {}
    for t in _lead_assigns(seg):
        k, v = t.split("=", 1)
        if k in GIT_ENV_KEYS:
            out[GIT_ENV_KEYS[k]] = v
    return out


def _record_assigns(r: dict, seg, certain: bool = True) -> None:
    """Record the **deterministically visible** variable assignments of this segment → `r["assigns"][name] = [raw values…]` (pure function, only writes r).

    `certain` see `_put_assign`: False = this segment may not have run; goes only into `assigns`, not `assigns_certain`.

    Three forms: leading assignments (whole segment `B=main` / prefix `B=main git push …`, with wrapper words like `env`/`{` in between),
    `export|declare|local|typeset|readonly B=main`. **All values of a name are kept** (consumers judge each candidate = strict).

    ★ Why not "take the last assignment in order": for scoping / reassignment such as `( B=main ) ; git push origin $B`,
      `B=main; B=bug/1; git push origin $B`, static lexing gives no reliable answer ——
      **keeping all = if `B` may be main once in this string, block as trunk**, the fail-closed direction.
    ★ Invisible assignments (`read B`, `B=$(git branch --show-current)`, export by another process) → `expand_word` judges the variable
      "uncomputable" → consumers are strict too. So this function **only adds, never removes** judging power; a miss never becomes an allow.
    """
    for t in _lead_assigns(seg):                       # segment start: assignments + wrapper words / brace groups (same rules as strip_prefix)
        _put_assign(r, t, certain)
    s = _strip_prefix(seg)
    if s and os.path.basename(s[0]) in _ASSIGN_CMDS:   # `export B=main`
        for t in s[1:]:
            if _SL.ASSIGN.match(t):
                _put_assign(r, t, certain)


#: **Value-taking** options of `git push` (value is the next token, must be skipped, not taken as a refspec).
#: Attached forms (`--repo=x`) start with `-` and are skipped naturally.
PUSH_VAL_OPTS = {"--repo", "-o", "--push-option", "--receive-pack", "--exec"}


def push_ref_words(args, with_remote: bool = False) -> list:
    """Arguments of a `git push` segment → candidate words for "which ref is pushed" (pure function, **no policy**).

    git syntax is `git push [<options>…] [<repository> [<refspec>…]]` → **the first non-option word is the remote slot**,
    only non-option words after it are refspecs. By default returns refspec words only; `with_remote=True` includes the remote slot.

    ★ Why the remote slot is **not a ref candidate** by default (the consumer `require-expert-cmd` blocks strictly on an "uncomputable ref"):
      a variable in the remote slot (`git push $REMOTE bug/1`) expands to a remote name / URL and **does not decide which branch is pushed**; counting it
      = manufacturing false positives; and what a push with "no refspec at all" (`git push` / `git push origin` / `git push $R`)
      pushes is decided by upstream/push.default —— that is a **known existing limit** of the gate (a bare `git push` was never blocked),
      which the variable leg must not override on its own, or blocking `git push $R` while allowing `git push origin` = self-contradiction.
      Consumers can still use `with_remote=True` to check the remote slot **and block only when a literal can be computed deterministically**
      (deliberate constructions like `R="origin main"; git push $R`); that side produces no false positives.
    ★ Words after `--` are kept (git push has no pathspec semantics; after `--` they are still refspecs).
    """
    out, seen_remote, skip = [], False, False
    for t in list(args or []):
        if skip:
            skip = False
            continue
        if not isinstance(t, str) or t == "--":
            continue
        if t.startswith("-") and t != "-":
            if t in PUSH_VAL_OPTS:
                skip = True
            continue
        if not seen_remote:
            seen_remote = True
            if with_remote:
                out.append(t)
            continue
        out.append(t)
    return out


_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_EXPAND_DEPTH_MAX = 6            # self-referencing assignment (`B=$B`) / long chain → "uncomputable" at the cap
_EXPAND_CANDS_MAX = 32           # combinatorial explosion → "uncomputable" (never truncate candidates just to give an answer)


def expand_word(word, assigns, _depth: int = 0):
    """Expand `$B` / `${B}` into literal candidates using **assignments visible in the same command string** (pure function).

    → `[literals…]` (deduplicated, order kept); **uncomputable → None** (the caller must be strict).
    "Uncomputable" = variable of unknown origin (`$BRANCH` with no assignment in the string) / command substitution (`$(…)`, backticks) / unrecognized expansion form
    (`${B:-main}`, `$1`, `$@`) / self-reference too deep / candidate combinations over the cap. **If even one `$` remains after expansion it does not count**.

    ★ The consumer (`require-expert-cmd` push-to-trunk gate) uses it to tell two pushes with variables apart:
      `B=main; git push origin $B` **computes = pushes to trunk** → block;
      `git push origin $BRANCH` **does not compute** → block strictly (the deny text points to "use a literal branch name").
      "Which names are protected refs" is the caller's policy; this function knows nothing of it.
    """
    if not isinstance(word, str):
        return None
    if "$(" in word or "`" in word:      # command substitution: cannot be computed statically (**must be judged first**, backticks may have no `$`)
        return None
    if "$" not in word:
        return [word]
    if _depth > _EXPAND_DEPTH_MAX:
        return None
    m = _VAR_REF.search(word)
    if not m:
        return None                      # has `$` but not a recognizable variable form (`${B:-main}`/`$1`/`$@`) → uncomputable
    name = m.group(1) or m.group(2)
    vals = (assigns or {}).get(name)
    if not vals:
        return None                      # variable of unknown origin
    out = []
    for v in vals:
        sub = expand_word(word[:m.start()] + v + word[m.end():], assigns, _depth + 1)
        if sub is None:
            return None                  # one candidate uncomputable → all uncomputable (never give a "partial answer")
        for x in sub:
            if x not in out:
                out.append(x)
        if len(out) > _EXPAND_CANDS_MAX:
            return None
    return out


# ── Command substitution: first "hoist" the body out as its own command, then mask that part of the word (bk-xxxxxxxx + bk-xxxxxxxx) ──
#
# The bug (measured: neither hard commit gate **fired at all**, and no trace left):
#     GIT_INDEX_FILE=$(mktemp -d)/index git commit -m x   → scan_command judged commit=False
#   The root cause is lexical: `(` `)` are **segment separators** of `shelllex`, so the command was cut into
#     ['GIT_INDEX_FILE=$'] ( ['mktemp','-d'] ) ['/index','git','commit','-m','x']
#   —— the value's tail `/index` lands at **the command position of the last segment**, pushing `git` to second ⇒ `git_sub()` does not see a
#   git command ⇒ "is this a commit" is judged no altogether. Note this is not "judged wide": the gate **never saw the commit**.
#
# Fix (criteria separated, as bk-xxxxxxxx requires):
#   · "Recognizing commit" must be stable → hoist the **body** of `$( … )` / backticks as is to **before** that simple command (`( body ) ;`),
#     and replace that part of the word with `CMD_SUBST_MASK`. The word becomes a clean `NAME=value` token again and the command position is `git`.
#   · "Computing index / repo path" is strict when uncomputable → `CMD_SUBST_MASK` **contains backticks**, so it naturally falls into the two existing
#     strict paths: the first line of `expand_word` (backticks = command substitution = uncomputable → None → `INDEX_FILE_UNKNOWN`) and
#     `_NONLITERAL` (→ `is_literal_path` no → target repo `certain=False`). **No new way to get off.**
#   · **Hoist, not delete**: the body may really run something (`FOO=$(git commit -m x)` really commits). Deleting = a new
#     hole; hoisted, it is still scanned as a command. Command substitution runs **before** the main command anyway, so hoisting matches the semantics.
#   · ★ On the path `scan_command` takes (`keep_link=True`): the **connector** between the hoisted `( body )` and the original command = **the linking
#     operator that preceded the original command** (bk-xxxxxxxx, `_hoist_link`; other consumers still get `;`, reason in the `hoist_substitutions` docstring):
#     preceded by `&&` / `||` → copy it; subshell opening `(` → `&&`; otherwise (string start / `;` / newline / `&` / `|`) → `;`.
#     ⛔ It once always inserted `;`, with a comment saying "making the next one unconditional = strict" —— wrong: `_walk` treats `;` as **a broken `&&` chain**,
#     the `cd` trusted within the chain immediately turns unknown and falls back to the payload cwd. Hit for real:
#       `git clone … /tmp/x/bp && cd /tmp/x/bp && R=$(git -C <src> rev-parse …) && git commit -qam m`
#     → a commit in a throwaway clone was judged a harness worktree commit and recorded false review debt (bk-xxxxxxxx);
#     the reverse (on a real machine): `true && cd <this repo> && R=$(…) && git commit` (payload cwd in /tmp) falls back to /tmp ⇒
#     a real commit **records no debt at all**; on the push-to-trunk gate it was a false block —— cwd in a team repo, `… && cd <this repo> && B=$(…) && git push
#     origin main`, target judged "uncertain" ⇒ no exemption for this repo (that gate exempts only when `certain`, so not an allow).
#     Copying `&&` / `||`, the conditional context of the original command in `_walk` is **literally the same** as without substitution;
#     `||` must be copied, ⛔ do not uniformly write `&&` (it would loosen the assignment / cd of `A || R=… cd …` from "may not have run" to "ran").
#
# ★ Reach extended from "leading assignment position" to "**every substitution not protected by quotes**" (bk-xxxxxxxx). The second form of the same family:
#     git -C $(pwd) commit -m x            → `commit` lands at the command position of **the next segment** ⇒ judged no altogether
#     git --git-dir=$(pwd)/.git commit     → same
#   The line is drawn by **quotes**, not position: shlex keeps the quoted part as **one** token (`-m "$(date)"` is never split)
#   ⇒ substitutions inside quotes are not this bug; touching them would only turn the message into the sentinel —— and that is where `require-docs-sync` reads
#   the `Docs-Sync:` trailer. So `_word_span` returns a `quoted` flag with each substitution, and mid-command only those with `quoted=False` are taken.
#   ⛔ Bodies are always hoisted to **the start of this simple command**, not to where the substitution appears: inserting `( body ) ;` mid-command
#      cuts the command in two on the spot (the command position of `git -C ( pwd ) ; <sentinel> commit` becomes the sentinel, commit still invisible).
#
# Limits (**forms not covered, listed as is**; all fall into "unrecognized ⇒ old behaviour" rather than "a new permissive path"):
#   · unbalanced quotes / unclosed substitution → whole string returned as is, behaviour identical to before;
#   · substitutions **inside quotes** are never touched ⇒ the commit in `echo "$(git commit -m x)"` is still invisible
#     (bare `echo $(git commit -m x)` is visible);
#   · command **name** itself a substitution (`$(echo git) commit -m x`) → command position becomes the sentinel, still unrecognized;
#   · `$'…'` / `$"…"`, process substitution `<(…)`, `${ …;}` (bash5.3 funsub) etc. are not recognized;
#   · more than `_HOIST_MAX` substitutions in a string → returned as is (keeps pathological input from blowing up the string).
#: Sentinel left in the word after hoisting a substitution. **Must contain backticks**: that is the only reason downstream consistently judges it "uncomputable"
#: (first line of `expand_word` + `_NONLITERAL`); do not change it into a clean-looking plain string —— the index path would then become
#: a "computable literal" and both gates would allow on the wrong file set.
CMD_SUBST_MASK = "`\x01cmd-subst\x01`"

_LEAD_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_RAW_OP_CHARS = ";&|()"
_HOIST_MAX = 64


def _quoted_end(cmd: str, i: int):
    """`cmd[i]` is `\'` or `"` → index **after** the matching quote; unbalanced → None."""
    q, n = cmd[i], len(cmd)
    i += 1
    while i < n:
        c = cmd[i]
        if q == '"' and c == "\\":
            i += 2; continue
        if c == q:
            return i + 1
        i += 1
    return None


def _subst_end(cmd: str, i: int):
    """`cmd[i:]` starts with `$(` or a backtick → index **after the whole** command substitution; unbalanced → None.
    `$( )` is matched by depth (handles `$(dirname $(mktemp -u))`); parentheses inside quotes do not count."""
    n = len(cmd)
    if cmd[i] == "`":
        j = i + 1
        while j < n:
            if cmd[j] == "\\":
                j += 2; continue
            if cmd[j] == "`":
                return j + 1
            j += 1
        return None
    depth, j = 0, i + 1                      # cmd[i] == "$",cmd[i+1] == "("
    while j < n:
        c = cmd[j]
        if c == "\\":
            j += 2; continue
        if c in "'\"":
            e = _quoted_end(cmd, j)
            if e is None:
                return None
            j = e; continue
        if c == "(":
            depth += 1; j += 1; continue
        if c == ")":
            depth -= 1; j += 1
            if depth == 0:
                return j
            continue
        j += 1
    return None


def _word_span(cmd: str, i: int):
    """Scan one shell **word** from i → `(index after the word, [(start, end, inside double quotes)…])`; unbalanced → `(None, [])`.
    Command substitution is still recognized inside double quotes (`"$(mktemp -d)/index"`), never inside single quotes (shell semantics).

    ★ The third item `quoted` was added by bk-xxxxxxxx and decides whether a substitution **mid-command** is touched: **not one character of the quoted ones may be changed**
      —— lexing never splits them anyway (shlex treats the whole as **one** token); changing them would only replace the message of `-m "$(date)"`."""
    n, subs = len(cmd), []
    while i < n:
        c = cmd[i]
        if c.isspace() or c in _RAW_OP_CHARS:
            break
        if c == "\\":
            i += 2; continue
        if c == "'":
            e = _quoted_end(cmd, i)
            if e is None:
                return None, []
            i = e; continue
        if c == '"':
            j = i + 1
            while j < n and cmd[j] != '"':
                if cmd[j] == "\\":
                    j += 2; continue
                if cmd.startswith("$(", j) or cmd[j] == "`":
                    e = _subst_end(cmd, j)
                    if e is None:
                        return None, []
                    subs.append((j, e, True)); j = e; continue
                j += 1
            if j >= n:
                return None, []
            i = j + 1; continue
        if cmd.startswith("$(", i) or c == "`":
            e = _subst_end(cmd, i)
            if e is None:
                return None, []
            subs.append((i, e, False)); i = e; continue
        i += 1
    return i, subs


def _hoist_link(ops: str) -> str:
    """The run of operators / newlines **before** a simple command (`ops`, original order, no spaces) → what follows the hoisted `( body )` (pure function).

    ★ Why not always `;` (bk-xxxxxxxx, see the long note above): `;` in `_walk` is **a broken `&&` chain** and turns the `cd` trusted within the chain
      into unknown. Only by copying the original operator does the original command see in `_walk` the same conditional context as without substitution.
      · ends with `&&` / `||` (newlines after it = continuation, shelllex normalizes them into a skipped `;`) → copy it;
      · ends with `(` (subshell opening, not a broken chain) → `&&`: the next one becomes "`&&` conditional" —— the only difference in `_walk`
        is that a `cd` in it is recorded as trusted within the chain (void on a real break) = only stricter, never looser;
      · otherwise (string start / `;` / newline / `&` / `|` / `|&` / `;;`) → `;`: the chain was already broken before the original command, `;` changes nothing."""
    core = ops.rstrip("\n")
    if core.endswith("&&"):
        return "&&"
    if core.endswith("||"):
        return "||"
    if core.endswith("("):
        return "&&"
    return ";"


def hoist_substitutions(cmd: str, keep_link: bool = False) -> str:
    """Command substitutions **not protected by quotes** → body hoisted as its own command before that simple command (`( body ) ;`) + that part of the word replaced with
    `CMD_SUBST_MASK` (pure function, see the long note above). Unrecognized / unbalanced / over the cap → **returned as is** (identical to before).

    `keep_link=True` (passed only by this module's `scan_command`, bk-xxxxxxxx): after `( body )` comes the operator that preceded the original command
    (`_hoist_link`) instead of `;` —— `_walk` treats `;` as a broken `&&` chain, and always `;` would void the `cd` trusted within the chain.
    ⛔ The default stays `;`; do not flip it for the sake of "one rule": `cardreadonly` feeds the hoisted string to `shelllex.write_targets`,
    and that model **evaluates** the exit codes of `true` / `false` ⇒ with `cd /ok && echo $(false) > /outside` hoisted into
    `( false ) && echo … > /outside` it judges echo not to run and the write target vanishes (measured `[]`; with `;` it was `['/outside']`)
    = the read-only gate allows a real write. A real shell ignores the substitution's exit code for non-assignment commands; `&&` is lossless only for
    **non-evaluating** consumers like `_walk`."""
    if not isinstance(cmd, str) or ("$(" not in cmd and "`" not in cmd):
        return cmd
    n, i, at_start, need_start, cmd_start = len(cmd), 0, True, True, 0
    plans, cur, hoisted = [], [], 0
    ops, link = "", ";"                    # operators / newlines since the last word; the leading operator of the current simple command

    def _close():
        """Close the current simple command: attach the bodies it owes to **its start** (⛔ not where the substitution appeared ——
        inserting `( body ) ;` mid-command cuts the command in two on the spot and loses the whole message after `git commit -m`)."""
        if cur:
            plans.append((cmd_start, link, list(cur)))
            del cur[:]

    while i < n:
        c = cmd[i]
        if c.isspace():
            if c == "\n":
                _close(); at_start = need_start = True
                ops += c
            i += 1; continue
        if c in _RAW_OP_CHARS:
            _close(); at_start = need_start = True
            ops += c
            i += 1; continue
        s = i
        e, subs = _word_span(cmd, i)
        if e is None or e <= s:
            return cmd
        if need_start:
            cmd_start, need_start = s, False      # start of this simple command (including its assignment / wrapper word prefix)
            link = _hoist_link(ops) if keep_link else ";"
        ops = ""
        w = cmd[s:e]
        if at_start and _LEAD_ASSIGN_RE.match(w):
            take = [(a, b) for a, b, _q in subs]          # leading assignment: hoist quoted or not (the value must become a clean token as a whole)
        elif at_start and (w in _SL.GROUP_TOKENS or w in SHELL_KEYWORDS or w in _KW_WITH_NAME
                           or os.path.basename(w) in _SL.WRAPPERS):
            take = []                                     # wrapper word / brace group / `!` / reserved word: command position not reached yet
        else:
            take = [(a, b) for a, b, q in subs if not q]  # command position and after: only those **not protected by quotes**
            at_start = False
        hoisted += len(take)
        if hoisted > _HOIST_MAX:
            return cmd
        cur.extend(take)
        i = e
    _close()
    if not plans:
        return cmd
    out, last = [], 0
    for start, conn, spans in plans:
        out.append(cmd[last:start])
        for a, b in spans:               # hoist bodies **before** this simple command (subshell form: cd does not leak)
            #                              ★ followed by the original command's leading operator, ⛔ do not hardcode `;` (bk-xxxxxxxx, see `_hoist_link`)
            out.append("( " + (cmd[a + 2:b - 1] if cmd[a] == "$" else cmd[a + 1:b - 1]) + " ) " + conn + " ")
        prev = start
        for a, b in spans:               # that part of the word → sentinel (the word is one clean token again)
            out.append(cmd[prev:a]); out.append(CMD_SUBST_MASK); prev = b
        last = prev
    out.append(cmd[last:])
    return "".join(out)


#: Command name of `commit-mine` + the verb that prepares a commit (bk-xxxxxxxx; `finish` only checks + clears the temp index, does not count).
COMMIT_MINE_CMD = "commit-mine"
COMMIT_MINE_PLAN_VERB = "plan"


def _new_scan() -> dict:
    return {"commit": False, "commit_hint": None, "commit_cd": "", "add_hint": None, "assigns": {},
            "commit_git_dir": None, "commit_work_tree": None, "commit_index_file": None,
            "init": False, "push_segs": [],
            "stash_segs": [], "rm_segs": [], "readtree_segs": [], "treewrite_segs": [],
            # Every `git commit` segment / every `commit-mine plan` segment (bk-xxxxxxxx, consumer `block-mirror-harness-write`).
            # ★ **Coexists** with the single-value `commit_*` fields above: those record only the **last** commit segment (old contract of the two commit gates),
            #   so committing two repos in one string overwrites the former —— the mirror commit gate needs "does **any segment** hit the harness repo".
            "commit_segs": [], "commitmine_segs": [],
            # `git merge|cherry-pick|revert|rebase --continue` segments (bk-xxxxxxxx): finishing them **is** a commit (git runs commit
            # internally, the whole index goes in), but the subcommand is not commit. Record only; whether to treat as commit is up to consumer `promote_continue`
            # (only require-dev-review / require-docs-sync use it —— the commit hygiene legs presuppose the argument shape of `git commit`).
            "continue_segs": [],
            "init_addrs": [], "clone_addrs": [], "commit_addr": None, "commit_seq": None,
            "commit_assigns": {}, "reset_segs": [],
            "_seq": 0, "_unk": 0,
            "all_flag": False, "add_all": False, "add_paths": [], "messages": [],
            "message_files": [], "amend": False, "pathspec": [], "bare_args": [],
            "include": False, "add_groups": [], "cd_unknown": False,
            # commit's `--pathspec-from-file` / `--pathspec-file-nul` (bk-xxxxxxxx): the list is in a file →
            # pathspec uncomputable (consumers are all strict: supply source over the whole repo, never --only narrowing).
            "pathspec_unknown": False, "pathspec_files": []}


def _walk(stream, r: dict, cwd_rel, depth: int = 0, unk=(0, ""), genv=None):
    """Walk the token stream **in order**, accounting segment by segment (pure function; returns the cwd after the walk).

    ★ Why it must be per segment + scoped (dev-review R2 M1/M2/M3, all five measured bypasses / false blocks came from here):
      · `( … )` = **subshell**: a `cd` inside ends at the parenthesis → save on `(`, restore on `)`;
      · `sh -c '…'` / `bash -c '…'` hold **literal** commands and must be **recursed** into (otherwise `bash -c "git add -A && git commit"`
        yields no git at all → empty file set → both gates silently allow); a cd in the `-c` child shell does not leak either → restore cwd after recursing;
      · **each add / commit segment records its own `(cwd, -C)`**: in `git -C /other-repo add -A ; git add lib/x.py && git commit`
        the first segment's `-C` must never leak into a later one (measured: it both bypasses the gate and drags other agents' WIP in to block falsely).
    ★ A `cd` after `&&` was once always recorded "unknown" (strict), but that was a **source of false blocks** (bk-xxxxxxxx): the target repo of `cd /tmp/t && git init && git commit`
      fell back to the payload cwd (= harness repo) → a diff made in a throwaway fixture repo was asked for a receipt too. Correct semantics: a cd in an `&&` chain
      **either ran (the later commit sees the new cwd) or the chain broke before it (the commit never runs)** → trusted within the chain
      (recorded `prov`=provisional), void once the chain is broken by `;`/`||`/`&`/`|`/`)` (turns unknown). **Only a `;` right after `&&`/`||`** is
      a product of newline normalization (shelllex `_split_merged_ops`) and does not break the chain. A cd after `||` is still unknown (the chain may continue, the cd may not have run).
    """
    cond_next = False                                  # is the next segment conditional (previous operator was && / ||)
    cond_op = None                                     # the operator that made it conditional (&& / ||)
    prov = False                                       # does the current cwd come from a "conditional cd inside an &&-chain" (void when the chain breaks)
    # ★ git repo hints already `export`ed (bk-xxxxxxxx): the x of `export GIT_DIR=x && git commit`
    #   applies to **every later segment**, so it must accumulate along the stream. Same scoping as cwd: restored on leaving `( … )`,
    #   recursion into `sh -c '…'` uses a **copy** (a child shell's export does not leak).
    #   ⛔ A plain assignment segment `GIT_DIR=x` (**without export**) is not taken: that is only a shell variable, never in the child's environment;
    #      treating it as a hint would out of nothing judge an ordinary commit of this repo onto another repo = wrong both ways.
    genv = dict(genv or {})
    saved: list = []                                   # (cwd, prov, unk, genv) save stack for `(`
    prev_kind = None                                   # previous stream element ("op" / "seg")
    prev_op = None                                     # previous operator token

    def _to_unknown(token=None):
        """cwd turns unknown. ★ Unknown states are numbered by the **raw target text** (dev-review R2 must-fix#1): `cd "$T"` twice is
        **the same place**; a new number each time would make `git init "$T"` and the later commit never the same address → fixture repos falsely blocked again.
        No raw text (`popd` / bare `cd`) → new number (we really do not know where we went)."""
        r["cd_unknown"] = True
        return None, False, _unk_addr(r, token)       # `cd $T/r` = subdirectory `r` of the unknown state `$T` (bk-xxxxxxxx)

    for kind, item in stream or []:
        if kind == "op":
            # ★ Only a `;` right after `&&`/`||` is a **newline normalization product** (shelllex `_split_merged_ops`).
            #   It used to be "right after any op" → `)` counted too → with `false && cd /x && ( echo hi )` + newline **a real chain break was swallowed**,
            #   the cd target kept being trusted = bypass (dev-review R1 M1 measured rc=0 allow, HEAD baseline rc=2).
            if item == ";" and prev_kind == "op" and prev_op in ("&&", "||"):
                continue
            if item == "(":
                saved.append((cwd_rel, prov, unk, dict(genv)))
            elif item == ")":
                if saved:
                    cwd_rel, prov, unk, genv = saved.pop()                  # subshell ends → cd/export void
            elif item != "&&" and prov:
                # chain break: the earlier conditional cd may not have run while later segments still run → turn unknown (strict)
                cwd_rel, prov, unk = _to_unknown()
            cond_next = item in ("&&", "||")
            cond_op = item if cond_next else None
            prev_kind, prev_op = "op", item
            continue
        seg = item
        prev_kind = "seg"
        r["_seq"] += 1
        seq = r["_seq"]
        conditional, cond_next = cond_next, False
        # ★ Assignments already certain **before** this segment runs (bk-xxxxxxxx): in `R=x git -C $R commit`, `$R` expands to the **old value**
        #   (a leading assignment only goes into the child's environment), so commit / init / clone segments may only look at this snapshot for their `-C` / directory arguments,
        #   ⛔ not at what `_record_assigns` below leaves (that would count this segment's own prefix assignment).
        pre_assigns = {k: list(v) for k, v in (r.get("assigns_certain") or {}).items()}
        # ★ `certain` = did this segment **definitely run** (on the same line as a control structure / after `||` → may not have).
        #   Literally the same strict rule as the cd leg below; only `assigns_certain` may be consumed by loosening consumers.
        _record_assigns(r, seg, not kw_led(seg) and not (conditional and cond_op == "||"))
        # ↑ must be **before** `if not s: continue`: a pure assignment segment
        s = _strip_prefix(seg)                            #   (`B=main`) is empty after prefix stripping; placed after, not one would be recorded

        if not s:
            continue
        name = os.path.basename(s[0])
        # ---- shell -c '<script>': recurse (subshell, cd does not leak) ----
        if name in _SL.SHELLS and depth < 4:
            sub_script = None
            for i, t in enumerate(s[1:]):
                if t == "-c" and i + 2 <= len(s) - 1:
                    sub_script = s[i + 2]
                    break
            if sub_script:
                inner = _SL.segment_stream(sub_script)
                if inner is None:
                    r["cd_unknown"] = True             # inner lexing failed → conservatively unknown
                else:
                    # subshell: neither cd nor export leaks (genv passed as a copy), unknown states carry over
                    _walk(inner, r, cwd_rel, depth + 1, unk, dict(genv))
                continue
        # ---- git repo hints of export / unset (bk-xxxxxxxx; only exported ones reach the child's environment) ----
        if name in _ASSIGN_CMDS:
            for t in s[1:]:
                if _SL.ASSIGN.match(t):
                    k, v = t.split("=", 1)
                    if k in GIT_ENV_KEYS:
                        genv[GIT_ENV_KEYS[k]] = v
            continue
        if name in _UNSET_CMDS:
            for t in s[1:]:
                if t in GIT_ENV_KEYS:
                    genv.pop(GIT_ENV_KEYS[t], None)    # `unset GIT_DIR && git commit`: the hint ends here
            continue
        # ---- cd / pushd / popd ----
        if name in _CD_CMDS:
            raw = _cd_raw_target(s)                    # **raw text** of the target (unknown states are numbered by it, see _to_unknown)
            tgt = _cd_target(s, r.get("assigns_certain"))
            if tgt is None or kw_led(seg) or (conditional and cond_op == "||"):
                # Target uncomputable / **cd on the same line as a control structure** / cd after `||` (chain may continue, cd may not have run) → unknown
                # ★ `if false; then cd /elsewhere; fi ; git commit`: that cd may never have run; believing it = counting this commit
                #   against another repo = allow. Recognizing the command position (bk-xxxxxxxx) must be stable; where cd goes is strict when uncomputable.
                # ★ After `||` a literal target is not believed either, but the **unknown state is still registered by raw text**: repeated `cd "$T"` counts as the same address.
                cwd_rel, prov, unk = _to_unknown(raw if tgt is None else None)
            else:
                if os.path.isabs(tgt):
                    cwd_rel = tgt
                elif cwd_rel is None:
                    # already unknown: a relative cd into a subdirectory → **another subpath of the same unknown state** (number unchanged, relative fragments accumulate),
                    # so `cd "$T" && … && cd sub && cd "$T"` returning to `$T` is again the same address as the init segment.
                    unk = (unk[0], os.path.normpath(os.path.join(unk[1], tgt)))
                else:
                    cwd_rel = os.path.normpath(os.path.join(cwd_rel, tgt)) if cwd_rel else os.path.normpath(tgt)
                if conditional:                        # conditional cd inside an `&&` chain: trusted within, void when broken (see header note)
                    prov = True
            continue
        if name == "popd":
            cwd_rel, prov, unk = _to_unknown()         # directory stack not tracked → conservatively unknown (no raw text → new number)
            continue
        # ---- commit-mine plan(bk-xxxxxxxx)----
        # It does not commit itself, but its **only use** is to prepare a commit of this repo and print that `git commit` line;
        # the mirror commit gate blocks at this step, one beat earlier than when that line is copied. Record only, no judging.
        if name == COMMIT_MINE_CMD:
            pos = [t for t in s[1:] if not t.startswith("-")]
            if pos and pos[0] == COMMIT_MINE_PLAN_VERB:
                r["commitmine_segs"].append({"cd": cwd_rel, "seq": seq})
            continue
        # ---- git ----
        sub, j, hint, alias_extra, ropts = git_sub(seg)
        # ★ The repo hint actually effective for this segment (bk-xxxxxxxx): **explicit options > segment env prefix > exported env**
        #   (git's real priority). `ropts` holds only this segment's own options, so **only** this segment's own env prefix is mixed in too.
        eff = dict(genv)
        eff.update(seg_git_env(seg))
        #  ⛔ Take only these two repo hint keys —— `eff` also has `index_file`, which must never become a `--git-dir=`/
        #     `--work-tree=` option (a different matter, handled by `index_file_for` + `query_env`).
        ropts = {"git_dir": ropts.get("git_dir") or eff.get("git_dir"),
                 "work_tree": ropts.get("work_tree") or eff.get("work_tree")}
        # ★ **Argument view** of this git call (single truth, bk-xxxxxxxx): extra arguments expanded from `alias.ci='commit -a'`
        #   + tokens after the subcommand, **with redirection operators and their operands removed first**.
        #   ⛔ Every consuming leg below uses it; do not write `list(alias_extra) + list(s[j:])` again each —— that raw token
        #   stream holds `>` / `$SP/c.log` / `2` / `>&` / `1`, bitten in all three directions (see the header note of `shelllex.strip_redirs`:
        #   bare pathspec collapses the range / whole-tree switch becomes invisible / claim ledger records fake paths).
        gargs = _SL.strip_redirs(list(alias_extra) + list(s[j:]))
        _tw_args = gargs
        if ((sub in TREE_WRITE_SUBS and tree_write_is_effective(sub, _tw_args))
                # ★ Second opaque form (bk-xxxxxxxx): the **whole tree** spellings of `git checkout <branch>` / `git restore .`.
                #   Pathspec forms still do not come here (`write_targets` extracts those, classified file by file).
                or (sub in WORKTREE_SWITCH_SUBS and worktree_switch_is_whole_tree(sub, _tw_args))):
            # ★ Record only; this module does not judge "block or not" —— the consumer is `block-mirror-harness-write` (bk-xxxxxxxx).
            #   **A separate `if`, not in the elif chain below**: `reset` already has its own `reset_segs` (another consumer),
            #   hanging it in the chain would make two consumers fight for one slot.
            r["treewrite_segs"].append({"cd": cwd_rel, "hint": hint, "sub": sub,
                                        "git_dir": ropts.get("git_dir"),
                                        "work_tree": ropts.get("work_tree"),
                                        "args": list(gargs), "seq": seq})
        if sub in CONTINUE_SUBS and "--continue" in gargs:
            r["continue_segs"].append({"sub": sub, "cd": cwd_rel, "hint": hint,
                                       "git_dir": ropts.get("git_dir"), "work_tree": ropts.get("work_tree"),
                                       "index_file": eff.get("index_file"),
                                       "addr": _seg_addr(r, cwd_rel, unk, hint or ropts.get("work_tree")),
                                       "seq": seq})
        if sub == "commit":
            r["commit"] = True
            r["commit_hint"] = hint                    # ★ only **this segment's** own -C (never inherited from another, M1③)
            r["commit_cd"] = cwd_rel
            r["commit_git_dir"] = ropts.get("git_dir")     # likewise: only this segment's own --git-dir/--work-tree
            r["commit_work_tree"] = ropts.get("work_tree")
            # ★ The **index** this segment really reads / writes (bk-xxxxxxxx): segment env prefix > exported env
            #   (there is no command-line option for it, so no third tier). The value itself is resolved in `index_file_for`.
            r["commit_index_file"] = eff.get("index_file")
            # ★ Variables in the address are first substituted by assignments certain before this segment (bk-xxxxxxxx: `R=$S/x; git -C $R commit` and
            #   `git clone … $S/x` are the same address); `commit_assigns` is kept for `commit_target` to resolve the literal of `-C $R`.
            r["commit_addr"] = _seg_addr(r, cwd_rel, unk, _resolve_known(hint or ropts.get("work_tree"), pre_assigns))
            r["commit_assigns"] = pre_assigns
            r["commit_seq"] = seq
            r["commit_segs"].append({"cd": cwd_rel, "hint": hint,
                                     "git_dir": ropts.get("git_dir"),
                                     "work_tree": ropts.get("work_tree"), "seq": seq})
            _scan_commit_args(list(gargs), r)
        elif sub == "push":
            # ★ Record only; this module does not judge —— the consumer is `require-expert-cmd` (push-to-trunk gate).
            #   Same as commit segments: **only this segment's own** -C / --git-dir / --work-tree, never inherited (M1③).
            r["push_segs"].append({"cd": cwd_rel, "hint": hint,
                                   "git_dir": ropts.get("git_dir"), "work_tree": ropts.get("work_tree"),
                                   "args": list(gargs), "seq": seq})
        elif sub == "stash":
            # ★ Record only; this module does not judge —— the consumer is `block-git-stash` (criteria `lib/gitstash.py`).
            #   Same as commit/push segments: only **this segment's own** -C / --git-dir / --work-tree (never inherited).
            #   ⚠ **Must go through `git_sub`, not "is stash in the token set"**: the token set of `git stash push origin main`
            #   holds both `stash` and `push`, and a bare token criterion cannot tell which is the subcommand (that is exactly how bk-xxxxxxxx
            #   misjudged it as a push to trunk, see the header note of `git_verb_intent`). `git_sub` already skips global options + expands
            #   aliases and is the only correct source of "what is the direct subcommand".
            r["stash_segs"].append({"cd": cwd_rel, "hint": hint,
                                    "git_dir": ropts.get("git_dir"), "work_tree": ropts.get("work_tree"),
                                    "args": list(gargs), "seq": seq})
        elif sub == "rm":
            # ★ Record only; this module does not judge —— the consumer is the "ghost revert" leg of `require-commit-hygiene`
            #   (criteria `lib/commitrevert.py`): `git rm --cached <p>` in the same command is positive evidence of a **deliberate untrack**,
            #   used to exonerate that path (otherwise untracking a file still on disk is falsely blocked as a ghost
            #   deletion of a stale index). Likewise **only this segment's own** -C / --git-dir / --work-tree, never inherited;
            #   ⚠ must also go through `git_sub` (the token sets of `git rm --cached` and `git commit -m "rm --cached"`
            #   look alike; a bare token criterion cannot tell the subcommand).
            r["rm_segs"].append({"cd": cwd_rel, "hint": hint,
                                 "git_dir": ropts.get("git_dir"), "work_tree": ropts.get("work_tree"),
                                 "args": list(gargs), "seq": seq})
        elif sub == "reset":
            # ★ Record only; this module does not judge —— same consumer as rm_segs: the ghost revert leg of `require-commit-hygiene`.
            #   Running a **whole** `git reset` (mixed) earlier in the same command ⇒ by commit time index == HEAD,
            #   no ghost entry of a stale index remains ⇒ this commit reverts nothing (criteria resets_whole_index).
            #   Without it, `git reset && git add -- <my paths> && git commit`, the **most natural recovery move**,
            #   would be denied —— and it is the very path the deny text recommends (caught by a test case on the spot).
            r["reset_segs"].append({"cd": cwd_rel, "hint": hint,
                                    "git_dir": ropts.get("git_dir"), "work_tree": ropts.get("work_tree"),
                                    "args": list(gargs), "seq": seq})
        elif sub == "read-tree":
            # ★ Record only; this module does not judge —— the consumer is `rebuilds_commit_index` (function below).
            #   Why it must be recorded (bk-xxxxxxxx, hit for real): this repo's recommended "commit only my part" move is
            #   `GIT_INDEX_FILE=$S/idx git read-tree HEAD && … git add -- <mine> && … git commit`,
            #   while the consuming gate runs at **PreToolUse** —— at that moment `$S/idx` **does not exist yet**, so `git diff --cached`
            #   reports every file in the repo as `D` ⇒ the ghost revert leg judges "you are deleting the whole repo" ⇒ exit2. What the blocked person copies from the deny
            #   text is exactly this command ⇒ **no way through** (`--no-verify` is globally banned).
            #   ⚠ Likewise must go through `git_sub`: the token sets of `git commit -m 'read-tree HEAD'` look alike.
            #   ★ This segment's own `GIT_INDEX_FILE` must be recorded (value resolved in `rebuilds_commit_index`) ——
            #     a read-tree into **another** index cannot save this commit.
            r["readtree_segs"].append({"cd": cwd_rel, "hint": hint,
                                       "git_dir": ropts.get("git_dir"),
                                       "work_tree": ropts.get("work_tree"),
                                       "index_file": eff.get("index_file"),
                                       "args": list(gargs), "seq": seq})
        elif sub == "init":
            # The repo is being created → judged together with "target uncomputable" (see header note). **Address + order must be recorded** (dev-review R1 M2):
            # a whole-string boolean would be bypassed by "init elsewhere / init after commit". The directory argument of `git init <dir>` counts into the address too.
            # ★ For the directory argument skip values of value-taking options (bk-xxxxxxxx): the old handling of `git init -q -b main .` took `main` as the directory ⇒
            #   different address from commit ⇒ judged "not freshly made" ⇒ fell back to the session cwd ⇒ recorded the commit of a one-off /tmp repo as worktree debt.
            d = init_dir(gargs)
            r["init"] = True                           # compatibility field (the real judgement is fresh_init_for_commit)
            r["init_addrs"].append((seq, _seg_addr(r, cwd_rel, unk, _resolve_known(hint, pre_assigns),
                                                   _resolve_known(d, pre_assigns) if d else None)))
        elif sub == "clone":
            # Same as init: a repo is freshly made at dest (bk-xxxxxxxx). ⚠ A separate table `clone_addrs`, ⛔ not merged into `init_addrs`:
            #   `block-mirror-harness-write` only recognizes init (`fresh_init_for_commit`), a deliberately stricter gate.
            dest = clone_dest(gargs)
            if dest is not None:
                r["clone_addrs"].append((seq, _seg_addr(r, cwd_rel, unk, _resolve_known(hint, pre_assigns),
                                                        _resolve_known(dest, pre_assigns))))
        elif sub == "add":
            if hint and not r["add_hint"]:
                r["add_hint"] = hint                   # compatibility field (per-segment truth is in add_groups)
            group = {"paths": [], "hint": hint, "cd": cwd_rel, "all": False,
                     "git_dir": ropts.get("git_dir"), "work_tree": ropts.get("work_tree")}
            for t in gargs:
                if t in (".", ":/", "*"):
                    group["all"] = True
                elif not t.startswith("-"):
                    group["paths"].append(t)
                elif add_is_all(t):
                    group["all"] = True
                elif t.startswith("--pathspec-from-file") or t == "--pathspec-file-nul":
                    # path list is in a **file**, invisible lexically → uncomputable → strictly treat as everything (R3 S1; never allow as an empty set)
                    group["all"] = True
            if group["all"]:
                r["add_all"] = True                    # compatibility field; the real judgement goes by the group's repo (M1⑤)
            r["add_paths"].extend(group["paths"])
            r["add_groups"].append(group)
    return cwd_rel


def scan_stream(stream) -> dict:
    """Token stream (output of shelllex.segment_stream) → commit intent summary (pure function). See the _walk header note."""
    r = _new_scan()
    _walk(stream, r, "")
    return r


def scan_segments(segs) -> dict:
    """Segment list (no operators) → commit intent summary (pure function).
    ★ No operators = no `( )` scoping or `&&` condition information → a **backward compatibility** entry only;
      internally always go through `scan_command`/`scan_stream` (operators kept)."""
    return scan_stream([("seg", s) for s in (segs or [])])


def scan_command(cmd: str):
    """Command string → commit intent summary; lexing failure → None (the caller fails open)."""
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    # ★ `( )` in command substitution are segment separators and push the command position away ⇒ hoist first, then split (see hoist_substitutions).
    #   If it cannot be lexed after hoisting (should not happen) → fall back to the original string, never turn a visible commit into None because of it.
    #   ★ `keep_link=True` (bk-xxxxxxxx): the hoisted `( body )` keeps the original command's leading operator, so an artificial `;`
    #     does not pose as a broken `&&` chain in `_walk` (that would drop the target of `… && cd <clone> && R=$(…) && git commit` back to cwd).
    src = hoist_substitutions(cmd, keep_link=True)
    stream = _SL.segment_stream(src)
    if stream is None and src != cmd:
        stream = _SL.segment_stream(cmd)
    if stream is None:
        return None
    return scan_stream(stream)


VERB_YES = "yes"          # it really is git's direct subcommand
VERB_NO = "no"            # computed for certain that it is **not** (every token of that name sits in a safe position)
VERB_UNKNOWN = "unknown"  # cannot judge —— the caller must fail closed (fall back to the old criterion / block as before)

#: The **arguments** of these git subcommands cannot hide "another command to execute" → a literal `push`/`commit`
#: in an argument position is certainly just a literal (stash action name / path / ref name / config value).
#: ⚠ This is an **allowlist**; anything not listed counts as "cannot explain" → `unknown` → the caller blocks as before.
#: ⛔ Never add ones that **run other commands**, such as `submodule` / `bisect` / `rebase` / `filter-branch`:
#:   `git submodule foreach git push origin main` **really pushes main**; counting it as "safe arguments" = a hole.
SAFE_ARG_SUBS = frozenset({
    "stash", "add", "rm", "mv", "checkout", "switch", "restore", "diff", "log", "show", "status",
    "branch", "tag", "config", "remote", "reset", "revert", "cherry-pick", "merge", "fetch", "pull",
    "clean", "grep", "ls-files", "ls-tree", "ls-remote", "apply", "format-patch", "describe",
    "blame", "reflog", "notes", "worktree", "update-ref", "rev-parse", "rev-list", "cat-file",
    "hash-object", "commit-tree", "read-tree", "write-tree", "update-index", "archive", "bundle",
    "init", "clone", "symbolic-ref", "for-each-ref", "merge-base", "check-ignore",
})


#: Commands whose "arguments are only data and are never executed as commands" (used by `git_verb_intent`, bk-xxxxxxxx): when the command position after prefix stripping is one of them
#: ⇒ a same-named token in the segment is its argument and can be explained as "not a git subcommand". `grep -n push <file>; git diff main` is daily use,
#: and this segment used to be unexplainable → fell back to the token set → with `main` judged a push to trunk and blocked entirely.
#: ⛔ Only commands that **cannot execute arguments**: find (`-exec`) / xargs / sed (GNU `e`) / awk (`system()`) / rg (`--pre`) /
#:   parallel / watch / any shell or wrapper word are all excluded —— including one = treating a command that runs commands for you as data = permissive direction.
#: Command substitution `grep $(git push origin main) f` is not covered here: the hook checks bodies separately (`_subst_bodies`).
DATA_ONLY_CMDS = frozenset({"echo", "printf", "grep", "egrep", "fgrep", "cat", "head", "tail", "wc", "ls"})
#: These markers in a segment = the arguments embed **commands that will be executed** (process substitution `<(…)` / `>(…)` is lexically in the same segment as the arguments, backticks likewise),
#: and the `DATA_ONLY_CMDS` relaxation **does not apply** (`grep x <(git push origin main)` really pushes).
_SUBST_MARKS = ("<(", ">(", "$(", "`")


def git_verb_intent(cmd: str, verb: str) -> str:
    """**Is `verb` (such as `push` / `commit`) git's direct subcommand** in this command. → yes / no / unknown.

    ★ Why it is needed (bk-xxxxxxxx, **root cause**): the hook side used to judge push-to-trunk intent by "is `push` in the token set",
      and a token set cannot tell "`push` is **git's** subcommand" from "`push` is **an argument of another subcommand**" ——
      the token set of `git stash push origin main` is `{git, stash, push, origin, main}`, so
      `require-expert-cmd` judged it a push to trunk and exit2'd on the spot (`git stash push -m wip` / `git stash push <path>`
      same family). "Is it the direct subcommand" is something `git_sub()` had long computed correctly (skips `-C/-c/--git-dir/…`, expands
      aliases), **do not write another token judgement in the hook** —— that is exactly why this module exists.

    ★ Three states, not a boolean (this is the whole difficulty of the function). Answering only yes/no **opens holes on balance**: measured
        · `for b in main; do git push origin $b; done`   —— `segment_stream` does not model control structures,
          the command position of the `do git push …` segment is `do` → no push segment is found;
        · `git submodule foreach git push origin main`   —— the direct subcommand is `submodule`,
          yet it really pushes main;
        · `echo main | xargs git push origin`            —— the command hides in xargs arguments.
      All three were **blocked** by the old token criterion; a new criterion looking only at the direct subcommand would allow them all.
      So: `no` may be answered only when **every** same-named token can be placed in "an argument position of some `SAFE_ARG_SUBS` subcommand" or "an argument
      of a `DATA_ONLY_CMDS` command";
      any one unexplained → `unknown` → the caller falls back to the old criterion (= keeps the original blocking direction).

    ★ Looks only at bare tokens of **top-level** segments: the `push` in `bash -c 'git push origin main'` is not a bare token
      (the whole script is one token), and the caller's token set cannot see it either —— both sides agree; this function loosens nothing.
    """
    sc = scan_command(cmd)
    if not isinstance(sc, dict):
        return VERB_UNKNOWN                      # lexing failed = cannot judge
    if verb == "push" and sc.get("push_segs"):
        return VERB_YES
    if verb == "commit" and sc.get("commit"):
        return VERB_YES
    stream = _SL.segment_stream(cmd)
    if stream is None:
        return VERB_UNKNOWN
    for kind, seg in stream:
        if kind != "seg":
            continue
        s = _strip_prefix(seg)
        if not s or verb not in [os.path.basename(t) for t in s]:
            continue                             # this segment does not have this bare token at all
        if os.path.basename(s[0]) in DATA_ONLY_CMDS and not any(m in t for t in s for m in _SUBST_MARKS):
            continue                             # `grep -n push f` / `echo push`: arguments are data (DATA_ONLY_CMDS)
        sub, j, _hint, _extra, _opts = git_sub(seg)
        if sub is None or sub not in SAFE_ARG_SUBS:
            return VERB_UNKNOWN                  # non-git segment / git segment that runs other commands → unexplainable
        if verb in [os.path.basename(t) for t in s[:j]]:
            return VERB_UNKNOWN                  # appears before the subcommand position = not an argument, unexplainable
    return VERB_NO


def parse_name_status(raw: str) -> dict:
    """Parse `git diff --name-status -z` output → {relpath: status} (pure function).
    R/C (rename / copy) record only the **new path**, as "A": the old path either no longer exists (nothing to review) or is unchanged (recording it would block falsely)."""
    out: dict = {}
    toks = [t for t in (raw or "").split("\0") if t != ""]
    i, n = 0, len(toks)
    while i < n:
        st = toks[i]; i += 1
        if not st or not st[0].isalpha():
            continue                                   # defensive: unrecognized chunk, skip
        code = st[0].upper()
        if code in ("R", "C"):
            if i + 1 < n:
                out[toks[i + 1]] = "A"
            i += 2
        else:
            if i < n:
                out[toks[i]] = code
            i += 1
    return out


def merge_status(dst: dict, src: dict) -> dict:
    """Merge src's {path: status} into dst, for the same path taking the higher by _STATUS_RANK (A/D outrank M). Modifies dst in place and returns it."""
    for p, st in (src or {}).items():
        cur = dst.get(p)
        if cur is None or _STATUS_RANK.get(st, 1) > _STATUS_RANK.get(cur, 1):
            dst[p] = st
    return dst


_LEAD_DOTSLASH = re.compile(r"^(?:\./)+")


def suffix_glob_specs(p: str) -> list:
    """**Bounded strict** expansion of a single named pathspec when cwd is unknown: repo-root relative ∪ suffix match at any depth (R7 S4: the add leg and
    the commit leg share this helper, do not write one each —— two copies are exactly the breeding ground of the R7 M1 shadow-variable kind of bug).
    ★ Strip only a leading `./`, **never** lstrip("./") (that would eat `.claude/x` into `claude/x`, glob too wide)."""
    clean = _LEAD_DOTSLASH.sub("", p)
    return [p, ":(glob)**/" + clean]


def _rel_within(ap: str, root: str):
    """`ap` inside `root` → repo-root relative path; outside → None (pure function, string computation only)."""
    rel = os.path.relpath(os.path.normpath(ap), os.path.normpath(root))
    return None if rel == ".." or rel.startswith(".." + os.sep) else rel


def normalize_pathspecs(paths, repo: str, base_dir: str) -> list:
    """Normalize the pathspec of `git add <path>` from "relative to base_dir (the command's cwd / its own -C directory)"
    to "relative to the repo root". See header note "pathspec base" —— without normalization, committing from a subdirectory bypasses the gate.

      · magic pathspec (starting with `:`, e.g. `:(exclude)x`, `:/`) passed through as is (git interprets it from the repo root);
      · absolute / relative paths are both converted to repo-root relative;
      · landing **outside the repo** after normalization (starting with `..`) → **dropped** (counting less = fail-open, never blocks another repo falsely);
      · empty base_dir → treated as the repo root (same as the old behaviour without cwd).

    ★ **Absolute pathspecs need a second try by realpath** (bk-xxxxxxxx): `repo` usually comes from
      `rev-parse --show-toplevel` (**already realpath**, e.g. `/private/var/folders/…`), while the absolute path written in the command
      is often the unresolved symlink form (`/var/folders/…`, on macOS `/var → private/var` hits 100%).
      relpath on the raw text alone gives `../..` → dropped as **outside** ⇒ specs collapse to empty ⇒ the supply legs of both commit gates are lost.
      So: judge once by the **raw text**, and if outside judge again by **realpath (both sides)** —— drop only if outside both times.
      **Only adds, never removes** (whatever the raw text could compute stays), so cases computable today are not broken.
    ⛔ **Never realpath relative paths**: `lib/x.py` in the repo may itself be a symlink pointing outside the repo
      (this repo's test fixtures symlink `lib/gitcommitscan.py` exactly that way), while git pathspecs know only **paths in the tree**
      and never resolve symlinks —— realpath on a relative path computes it as outside → dropped → the gate goes silently blind.
    """
    out: list = []
    base = base_dir or repo
    for p in paths or []:
        if not isinstance(p, str) or not p:
            continue
        if p.startswith(":"):                          # magic pathspec: hand to git as is
            out.append(p); continue
        if os.path.isabs(p):
            rel = _rel_within(p, repo)
            if rel is None:                            # raw text outside the repo → judge again with realpath on both sides
                rel = _rel_within(os.path.realpath(p), os.path.realpath(repo))
        else:
            rel = _rel_within(os.path.join(base, p), repo)
        if rel is None:
            continue                                   # outside the repo → dropped
        out.append(rel)
    return out


def rm_cached_paths(sc: dict, repo: str, cwd: str = "") -> list:
    """Paths named by `git rm --cached <paths…>` in the same command string → normalized to **repo-root relative** (pure function, no disk access).

    Consumer = the "ghost revert" leg of `require-commit-hygiene`: a **deliberate untrack** (removing a file from git,
    keeping it on disk) and a "ghost deletion of a stale shared index" look **exactly alike** in `git diff --cached` (both are
    `D` + worktree file still there + content equal to HEAD), inseparable by shape —— the only positive evidence that separates them is
    "this very command just `git rm --cached` it".
    ★ Only segments with `--cached` (or `--cache`): `git rm <p>` (real delete) is not included.
    ★ Segment cwd uncomputable (`cd $VAR`) → that whole segment does not count (exonerating evidence must be **exact**, guesses do not count).
    """
    out: list = []
    for seg in sc.get("rm_segs") or []:
        args = seg.get("args") or []
        if not any(a in ("--cached", "--cache") for a in args):
            continue
        cd = seg.get("cd")
        if cd is None:                                 # cwd uncomputable → no exoneration
            continue
        # ★ realpath both sides before computing the relative path (same pitfall as target_files, hits 100% on macOS): `repo` comes from
        #   `rev-parse --show-toplevel`, already realpath (/private/var/…), while the payload cwd is often unresolved
        #   (/var/…) —— without unifying, **the same repo** computes `../..` and is dropped as outside ⇒ the exonerating evidence can never be computed
        #   ⇒ the 3rd sanctioned path in the deny text (retry with evidence) can never pass = deadlock. Caught on the spot in a hermetic test case.
        base = os.path.realpath(resolve_dir(cwd or repo, cd))
        paths, seen_ddash = [], False
        for a in args:
            if a == "--":
                seen_ddash = True; continue
            if not seen_ddash and a.startswith("-"):
                continue                               # options (`-r`/`-f`/`--cached`…)
            paths.append(a)
        out.extend(normalize_pathspecs(paths, os.path.realpath(repo), base))
    return out


#: Among the mode options of `git reset`, those that **pull the whole index back to HEAD**. ⛔ `--soft` is not included (it does not touch the
#: index at all, ghost entries stay); nor `-p`/`--patch` (interactive partial revert, result uncomputable).
_RESET_INDEX_MODES = ("--mixed", "--hard", "--merge", "--keep")
_RESET_NOOP_OPTS = ("-q", "--quiet", "--no-quiet", "--refresh", "--no-refresh", "--pathspec-file-nul")


def resets_whole_index(sc: dict, repo: str, cwd: str = "") -> bool:
    """Did a `git reset` that "pulls the whole index back to HEAD" run **before** `git commit` in the same command string?

    True ⇒ by commit time the shared index already matches HEAD, no ghost entry of a stale index remains,
    this commit cannot revert anything → the ghost revert leg is skipped entirely (consumer: `require-commit-hygiene`).

    ★ Why it is needed (caught on the spot while writing the lock "every sanctioned path must really pass the gate"): after being blocked by this gate,
      the most natural recovery move is `git reset && git add -- <my paths> && git commit -m x` —— while
      `add_covered` exonerates only **paths named by add**, other ghost entries still hit ⇒ following the deny text would not pass either.
    ★ Always **strict** (cannot compute → no exoneration; rather block once more than miss a real revert):
      · with any non-option argument (pathspec or commit-ish: `git reset -- a` / `git reset HEAD~2`) → does not count
        (the former resets only part, the latter pulls the index to **another** tree and may create a real revert);
      · `--soft` / `-p` → does not count (see `_RESET_INDEX_MODES`);
      · the segment has `-C` / `--git-dir` / `--work-tree`, or cwd is uncomputable, or the resolved directory is not inside this repo → does not count
        (that reset is in **another repo** and unrelated to this commit).
      · appearing **after** the commit (`git commit … && git reset`) → does not count.
    """
    cseq = sc.get("commit_seq")
    root = os.path.realpath(repo) if repo else ""
    for seg in sc.get("reset_segs") or []:
        if seg.get("hint") or seg.get("git_dir") or seg.get("work_tree"):
            continue                                   # points elsewhere → unrelated to this commit
        if cseq is not None and seg.get("seq") is not None and seg["seq"] > cseq:
            continue                                   # reset comes after commit → cannot save this commit
        cd = seg.get("cd")
        if cd is None or not root:
            continue                                   # cwd uncomputable → exonerating evidence must be exact
        here = os.path.realpath(resolve_dir(cwd or repo, cd))
        if here != root and not here.startswith(root + os.sep):
            continue                                   # reset run outside the repo
        # ★ Allowlist style (**the only load-bearing point of strictness**): only `_RESET_INDEX_MODES` + `_RESET_NOOP_OPTS` + `--`.
        #   `--soft` / `-p` / pathspec / commit-ish / any unseen option falls into `bad` = no exoneration.
        #   ⛔ Do not add a "denylist" here against `--soft`: mutation testing showed the allowlist already stops it,
        #     that denylist was dead code (deleting it left tests green = no teeth), and when two defences cover each other neither can be tested.
        bad = False
        for a in list(seg.get("args") or []):
            if a == "--" or a in _RESET_INDEX_MODES or a in _RESET_NOOP_OPTS:
                continue
            bad = True                                 # non-option argument (pathspec / commit-ish) or unseen option
            break
        if not bad:
            return True
    return False


#: Options of `git read-tree` that **do not change the result** (allowlist; anything unlisted gets no exoneration —— see the "strict" part below).
_READTREE_NOOP_OPTS = ("-q", "--quiet", "-v", "--verbose", "--no-recurse-submodules")
#: Only **this one** tree-ish: `read-tree HEAD~5` would pull the index to another tree, which is a real revert.
_READTREE_TREEISH = "HEAD"


def rebuilds_commit_index(sc: dict, repo: str, cwd: str = "") -> bool:
    """Was **the index this commit is about to use** rebuilt wholly from HEAD with `git read-tree HEAD`
    **before** `git commit` in the same command string?

    True ⇒ **what is in that index on disk right now is unrelated to this commit** (it either does not exist yet or is about to be overwritten) ——
    any consumer that "reads the index to judge what this commit writes" must judge differently, or it concludes the opposite of the truth.

    ★ Why it is needed (bk-xxxxxxxx, hit for real, reproduced rc=2 in a hermetic fixture repo): consumers run at
      **PreToolUse** = before the command **has run**. This repo's recommended "commit only my part" move
        `GIT_INDEX_FILE=$S/idx git read-tree HEAD && … git add -- <mine> && … git commit`
      has no `$S/idx` at that moment ⇒ `git diff --cached` compares an empty index to HEAD ⇒ **every file reported `D`** ⇒
      the ghost revert leg judges "this commit deletes the whole repo" ⇒ exit2. And the sanctioned path in its deny text **is this very command** ⇒
      whoever hits it has no way through (`--no-verify` is globally banned). Knowledge card of the same family:
      `pretooluse-gate-reads-the-index-before-your-command-builds-it`.

    ★ Must **not** degrade into "exonerate if the index file does not exist": measured, `GIT_INDEX_FILE=<brand new file> git commit`
      (without read-tree) **returns rc=0 and really deletes every file in the repo** (probe: `2 files changed,
      2 deletions`). That is exactly the form this gate should block —— the only exonerating evidence is "this command itself will build it from HEAD".

    ★ Always **strict** (cannot compute → no exoneration, rules matching `resets_whole_index` one by one):
      · the segment has `-C` / `--git-dir` / `--work-tree`, or cwd is uncomputable, or the resolved directory is not inside this repo → does not count;
      · appearing **after** the commit → does not count (cannot save this commit);
      · what is written is **not** the commit's index (the two resolved `GIT_INDEX_FILE` differ / either has no literal) → does not count;
      · tree-ish not exactly one `HEAD` (`--empty` / `HEAD~2` / merge form `-m A B`) → does not count;
      · any option outside the `_READTREE_NOOP_OPTS` allowlist (`--index-output=` / `--prefix=` / `-u` …) → does not count.
    """
    cseq = sc.get("commit_seq")
    root = os.path.realpath(repo) if repo else ""
    if not root:
        return False
    ci = index_file_for(sc, cwd)
    if ci == INDEX_FILE_UNKNOWN:
        return False                                   # cannot even compute which index commit uses → no "same one" to speak of
    for seg in sc.get("readtree_segs") or []:
        if seg.get("hint") or seg.get("git_dir") or seg.get("work_tree"):
            continue                                   # points elsewhere → unrelated to this commit
        if cseq is not None and seg.get("seq") is not None and seg["seq"] > cseq:
            continue                                   # read-tree comes after commit → cannot save this commit
        cd = seg.get("cd")
        if cd is None:
            continue                                   # cwd uncomputable → exonerating evidence must be exact
        here = os.path.realpath(resolve_dir(cwd or repo, cd))
        if here != root and not here.startswith(root + os.sep):
            continue                                   # read-tree run outside the repo
        raw = seg.get("index_file")
        si = None if raw is None else _resolve_index_value(raw, sc.get("assigns") or {}, here)
        if si == INDEX_FILE_UNKNOWN or si != ci:
            continue                                   # builds **another** index (or uncomputable) → cannot save this commit
        trees, bad = [], False
        for a in list(seg.get("args") or []):
            if a == "--" or a in _READTREE_NOOP_OPTS:
                continue
            if a.startswith("-"):
                bad = True                             # unseen option (`--empty` / `--index-output=` / `-m` …)
                break
            trees.append(a)
        if bad or trees != [_READTREE_TREEISH]:
            continue
        return True
    return False


def message_from_scan(sc: dict) -> str:
    """Join the -m/--message pieces extracted by scan into the commit message (git joins multiple -m with blank lines). Pure function, reads no files."""
    return "\n\n".join(sc.get("messages") or [])


# ─────────────────────────── thin IO shell ───────────────────────────

def resolve_dir(cwd: str, cd_rel) -> str:
    """(payload cwd, in-segment cwd from scan) → the segment's real working directory. `cd_rel` None (unknown) / "" → fall back to cwd."""
    base = cwd or os.getcwd()
    if not cd_rel:
        return base
    return cd_rel if os.path.isabs(cd_rel) else os.path.join(base, cd_rel)


def _git_opt_args(repo_hint, cwd: str, git_dir=None, work_tree=None) -> list:
    """Build a git prefix with **the same set** of global options as the scanned command (`-C base [--git-dir=…] [--work-tree=…]`)."""
    base = cwd or os.getcwd()
    path = repo_hint or base
    if repo_hint and not os.path.isabs(repo_hint):
        path = os.path.join(base, repo_hint)
    args = ["git", "-C", path]
    if git_dir:
        args.append("--git-dir=" + git_dir)
    if work_tree:
        args.append("--work-tree=" + work_tree)
    return args


#: ── Remaining budget injection (bk-xxxxxxxx) ───────────────────────────────
#: The timeout of each git spawned in this module defaults to its own static value (`_rev_parse` 10s / `git_text` 15s).
#: The hook registered by the caller (`claude/hooks/require-commit-hygiene.py`) has a **registration timeout**; exceeding it gets it
#: killed ⇒ rc≠2 ⇒ **silent allow** (the shape of the real bk-xxxxxxxx incident). So the caller may inject a
#: "seconds left" getter, so every subprocess here takes its timeout from the **remaining budget** instead of its own default.
#: ⛔ Only clamps down, never up: whatever is injected, no git call gets a longer timeout than it wants.
#: Not injected (None) = old behaviour unchanged (other callers have no notion of budget).
_BUDGET_LEFT = None


def set_budget_provider(fn) -> None:
    """Register / unregister the "seconds left" getter (`fn() -> float`); pass None to unregister and return to static timeouts."""
    global _BUDGET_LEFT  # —— process-level injection point, same lifetime as the hook's _T0
    _BUDGET_LEFT = fn


#: ⛔ Do not add a short circuit here that "returns None without even starting once the budget is spent" (written once and withdrawn):
#:   it turns "slow" into "cannot judge", and callers treat "cannot judge" as **no judgement = allow** ⇒ the
#:   `_budget_deny` leg for an exhausted budget becomes unreachable (measured with `COMMIT_HYGIENE_BUDGET_S=0`: rc went from 2 to 0 = gate switched off).
#:   Total wall time is covered by **`_out_of_budget()` in the caller's legs** (it knows whether it has other work), not here.


def _timeout_for(want: float) -> float:
    """How much timeout this git call gets: the **smaller** of wanted vs remaining; floor 0.5s (do not pass 0 to subprocess).
    The getter itself raising → fall back to the static value (a diagnostic path must never crash the main criterion)."""
    if _BUDGET_LEFT is None:
        return want
    try:
        left = float(_BUDGET_LEFT())
    except Exception:
        return want
    return max(0.5, min(float(want), left))


#: Static cap of `rev-parse`. **Deliberately not taken from the remaining budget** (bk-xxxxxxxx, gone back and forth twice writing this):
#: ① it must be ≪ the caller's registration timeout —— the old 10s equalled the registration timeout of `require-commit-hygiene`,
#:    one call was enough to exceed it, while `rev-parse` on a healthy repo takes **milliseconds**; 10s was simply never calculated;
#: ② but it **must not** be clamped below a second: `repo_identity` is the **precondition** of every gate leg judging "which repo this commit belongs to";
#:    if it fails the leg goes "uncomputable → no judgement" = **allow**. So the leg that should deny on "budget exhausted"
#:    was clamped away by its own budget (measured with `COMMIT_HYGIENE_BUDGET_S=0`: rc dropped from 2 to 0 = gate switched off).
#: 2s satisfies both: ample on a healthy repo, and several calls summed are still far below the registration timeout.
REV_PARSE_TIMEOUT_S = 2


def _rev_parse(args: list, what: str, base: str):
    """Run `<args> rev-parse <what>` → absolute realpath (relative output resolved against base); failure → None."""
    try:
        p = subprocess.run([*args, "rev-parse", what], capture_output=True, text=True,
                           timeout=REV_PARSE_TIMEOUT_S)
    except Exception:
        return None
    if p.returncode != 0 or not p.stdout.strip():
        return None
    out = p.stdout.strip()
    if not os.path.isabs(out):
        out = os.path.join(base, out)
    return os.path.realpath(out)


def repo_identity(repo_hint, cwd: str, git_dir=None, work_tree=None) -> dict:
    """→ {"repo": worktree base (for file queries), "common_dir": **repo identity** (which repo receives this commit)}; both None if not located.

    ★ **Identity must use the git directory, not `--show-toplevel`** (dev-review R1 M3, measured both ways):
      `--show-toplevel` answers "where is the worktree" ——
        · `git --work-tree=/tmp/x commit` (cwd in this repo): the commit **lands in this repo**, yet toplevel is /tmp/x → allow = bypass;
        · `git --git-dir=<other repo>/.git commit` (no work-tree): lands in the **other repo**, yet toplevel is this repo → false block.
      So identity takes `--git-common-dir` (linked worktrees merge into the main repo automatically), and **only when these two options are present**
      does the file query base switch to "the identity repo's worktree" (`dirname(common_dir)`); otherwise toplevel as before
      (a linked worktree must look up files in **its own** worktree and must not be swapped for the main one)."""
    base = cwd or os.getcwd()
    args = _git_opt_args(repo_hint, base, git_dir, work_tree)
    common = _rev_parse(args, "--git-common-dir", args[2])
    top = _rev_parse(args, "--show-toplevel", args[2])
    if (git_dir or work_tree) and common:
        # ★ Base switching must **verify candidates one by one** (dev-review R2 must-fix#2): unconditionally switching to `dirname(common_dir)` counts
        #   a linked worktree's commit against the **main worktree** —— clean main tree → empty file set → `git --work-tree=<wt> commit`
        #   escapes the gate entirely (measured: same fixture, `cd <wt> && git commit` rc=2, adding `--work-tree=<wt>` gave rc=0).
        #   Priority: ① what `--work-tree` points to, if it **is itself a valid worktree of the same repo** → use it;
        #             ② else the worktree "found purely by cwd without these two options" (if same repo) —— with `--git-dir=<this repo>/.git`
        #                and cwd in some worktree, the files really come from that tree;
        #             ③ only if neither holds (e.g. `--work-tree=/tmp/x` pointing at a non-repo directory) fall back to `dirname(common_dir)`.
        cands = []
        if work_tree:
            cands.append(work_tree if os.path.isabs(work_tree) else os.path.join(args[2], work_tree))
        cands.append(_rev_parse(["git", "-C", base], "--show-toplevel", base))
        picked = None
        for c in cands:
            if not c or not os.path.isdir(c):
                continue
            c_top = _rev_parse(["git", "-C", c], "--show-toplevel", c)
            c_common = _rev_parse(["git", "-C", c], "--git-common-dir", c)
            if c_top and c_common == common and os.path.realpath(c_top) == os.path.realpath(c):
                picked = c_top; break
        if picked:
            top = picked
        elif os.path.basename(common) == ".git":
            cand = os.path.dirname(common)
            # nit: with `git init --separate-git-dir` the parent of gitdir is **not** the repo's worktree → must verify
            if os.path.isdir(cand):
                cand_top = _rev_parse(["git", "-C", cand], "--show-toplevel", cand)
                if cand_top and os.path.realpath(cand_top) == os.path.realpath(cand):
                    top = os.path.realpath(cand)
        # ★ Last verification (bk-xxxxxxxx, a false block of the receipt gate that an adversarial reviewer actually produced): the chosen `top` must **really belong**
        #   to the identity repo `common`, otherwise this (worktree, repo identity) pair is **mismatched**. Real shape:
        #     `git --git-dir=<separate bare repo> commit`, where that gitdir's `core.worktree` points at **this repo's worktree**
        #   → `--show-toplevel` faithfully returns core.worktree (= this repo), while `--git-common-dir` is that bare repo
        #   → the receipt gate computes files from "this repo's worktree + someone else's index", the whole tree becomes "unreviewed code" = false block;
        #     the docs gate happened to judge right by comparing common_dir in `identity_matches` (which is why only one gate failed before).
        #   No consistent pair → `repo=None` → `commit_target.trusted=False` → both gates allow.
        #   (This shape can only be deliberate; this module's stance is "guard benign agents from taking a wrong turn, not against adversaries", so taken as fail-open.)
        if top:
            t_common = _rev_parse(["git", "-C", top], "--git-common-dir", top)
            if t_common != common:
                top = None
    return {"repo": top, "common_dir": common,
            "git_dir": _rev_parse(args, "--absolute-git-dir", args[2])}


def resolve_repo(repo_hint, cwd: str, git_dir=None, work_tree=None):
    """(repo_hint=value of `git -C`, cwd[, `--git-dir`, `--work-tree`]) → realpath of the target worktree root;
    not located → None (the caller fails open). For **repo identity** use `repo_identity`/`commit_target` (see M3)."""
    return repo_identity(repo_hint, cwd, git_dir, work_tree)["repo"]


def git_common_dir(repo: str):
    """realpath of `git rev-parse --git-common-dir` —— **identical for all worktrees of one repo**. Unavailable → None."""
    d = (git_text(repo, ["rev-parse", "--git-common-dir"]) or "").strip()
    if not d:
        return None
    if not os.path.isabs(d):
        d = os.path.join(repo, d)
    return os.path.realpath(d)


# ⛔ `main_worktree(repo)` was deleted (bk-xxxxxxxx): only one call site was left in the whole repo, `bin/prqa-asset-finalizer`,
#    and it was asking "which repo roots should be checked for receipts" —— **the same question with two criteria** as the two dev-review consumers
#    (it used `[worktree, main_worktree(repo)]`, the gate `repo_worktrees(repo)`). Criteria merged into
#    `lib/devreview/receipt.py::gate_roots`, leaving this function with no call sites. **If you want "the main worktree", ask what for first**:
#    for receipt / state questions the answer is `repo_worktrees` (the full set), not "the main tree".

def repo_worktrees(repo) -> list:
    """**All worktrees** of the repo (main tree + all linked worktrees), from `git worktree list --porcelain`;
    unavailable → `[repo]` (degrades to looking at itself only, same direction). Order-preserving dedup, only existing directories kept.

    ★ Why the "full set" (dev-review R4): **content, index and receipts of one repo may live in different trees** ——
      · finding **file content**: `--git-dir=<main>/.git --work-tree=<wt> add -A` stages wt's files into the main index,
        looking in the main tree at commit time gives "file missing → skipped as deleted" → unreviewed code enters the repo silently (R4 should#1 measured);
      · finding / revoking **receipts**: a receipt may exist only in the main tree (or only some wt) —— found but not revocable = false allow (R3 M6 / R4 should#3).
      So "check receipts / revoke receipts / find content" all use this full set, one criterion for all three.

    ★ **In-process memo** (bk-xxxxxxxx): the consumer is a PreToolUse hook, one invocation asks about the same repo several times
      (the receipt leg + content leg + `mechanism_state` of `require-dev-review`), each spawning a
      `git worktree list`. Measured here: 10 times = 0.22s ⇒ ~0.07s burnt per hook, while this gate's whole
      registration budget is 10s, and exceeding it gets it killed = silent fail-open (bk-xxxxxxxx).
    ⛔ Cache is **in-process only**: hook / CLI are short-lived processes and cannot get stale answers. Do not move it to disk ——
      after `git worktree add/remove` that copy becomes a lie, and it lies towards "one tree fewer" = receipt not found = **false block**.
      A long-lived process (daemon) using this function calls `repo_worktrees.cache_clear()` as needed (below)."""
    # ⛔ key = **the very value passed by the caller**, not its realpath (dev-review nit#27).
    #   The first returned item deliberately keeps the caller's spelling (the consumer passes it to `git -C`), and keying by realpath would make
    #   `/repo` and `/repo/`, symlink name and real name **share one slot** ⇒ a later caller gets **someone else's spelling**;
    #   `repo=None` and `repo=""` would also fold into the same `""`, while their return values are `[None]` / `[""]`.
    #   The only cost is "two spellings of one repo each ask git once" —— they should, their answers differ.
    key = repo
    hit = _WORKTREES_MEMO.get(key)
    if hit is not None:
        return list(hit)                               # return a copy: a caller's extend / sort must not pollute the cache
    out, seen = [], set()
    for cand in [repo] + [ln[len("worktree "):].strip()
                          for ln in (git_text(repo, ["worktree", "list", "--porcelain"]) or "").splitlines()
                          if ln.startswith("worktree ")]:
        if not cand or not os.path.isdir(cand):
            continue
        rp = os.path.realpath(cand)
        if rp not in seen:
            seen.add(rp); out.append(cand)
    res = out or [repo]
    _WORKTREES_MEMO[key] = list(res)
    return list(res)


#: In-process memo of `repo_worktrees` (see its header note ★). key = **the very repo value passed by the caller**
#: (⛔ do not change back to `realpath`: see the paragraph in the function —— the two spellings have different return values anyway).
_WORKTREES_MEMO: dict = {}


def _repo_worktrees_cache_clear() -> None:
    """Clear the memo —— for **long-lived processes** and "tests that really create / delete worktrees". ⛔ Do not call on production paths."""
    _WORKTREES_MEMO.clear()


repo_worktrees.cache_clear = _repo_worktrees_cache_clear


def same_repo(a, b) -> bool:
    """Do two paths belong to **the same git repo** (linked worktrees included).
    ★ Comparing repo roots is not enough: `~/.brain-wt` is a full checkout of this repo's brain branch —— comparing roots only, `git -C ~/.brain-wt commit`
      changing code escapes both commit gates entirely. Comparing `--git-common-dir` is consistent across all worktrees of a repo.
      common-dir unavailable (old git / error) → fall back to comparing repo root realpaths (same direction: governing less ≠ false block)."""
    if not a or not b:
        return False
    if os.path.realpath(a) == os.path.realpath(b):
        return True
    ca, cb = git_common_dir(a), git_common_dir(b)
    return bool(ca and cb and ca == cb)


def is_literal_path(v) -> bool:
    """Is a path argument value **literal** (no variable interpolation / command substitution / glob). See the M4 note of commit_target.
    ★ `~` / `$HOME` prefixes are expanded before judging (**same rule** as `_cd_target`, dev-review R2 should#2): otherwise
      `git -C ~/dev_harness commit` would fail open as "uncomputable" while `cd ~/dev_harness && git commit` is blocked."""
    if not isinstance(v, str) or v == "":
        return False
    return not any(c in _expand_home(v) for c in _NONLITERAL)


def commit_target(sc, cwd: str = "") -> dict:
    """**Target repo + trustworthiness** of this `git commit` (the only entry for both hard commit gates to judge "is this commit ours"; see header note).

    Returns {"repo", "common_dir", "certain", "fresh_init", "trusted"}
      · repo       = realpath of the worktree root for file queries; `common_dir` = **repo identity** (which repo receives the commit, see repo_identity);
      · certain    = the target is **definite** (commit segment cwd known, or the segment has an **absolute and literal** -C/--git-dir/--work-tree);
      · fresh_init = a `git init` in the same string **before this commit and at the same address** (see fresh_init_for_commit);
      · trusted    = repo non-empty and **not** "fresh_init and not certain".
                     `trusted=False` → the caller **allows** (when unsure do not block, fail-open).
    ★ Untrusted only when **both hold**: a plain `cd $VAR && git commit` (no init) still blocks by the payload cwd's repo,
      no loosening (otherwise `cd $REPO && git commit` becomes a bypass).
    ★ **Non-literal option values are always dropped, falling back to the payload cwd's repo** (dev-review R1 M4): `git --work-tree=$PWD commit`
      is just an ordinary commit of this repo in a real shell; feeding `$PWD` to git as is would fail to resolve → repo=None → allow,
      giving an entry that **can be steered onto fail-open**. Dropped, it still blocks as usual (only certain=False)."""
    if not isinstance(sc, dict):
        return {"repo": None, "common_dir": None, "certain": False, "fresh_init": False, "trusted": False}
    t = _seg_target(sc.get("commit_cd"), sc.get("commit_hint"),
                    sc.get("commit_git_dir"), sc.get("commit_work_tree"), cwd,
                    assigns=sc.get("commit_assigns"))
    fresh = fresh_repo_for_commit(sc)
    return {"repo": t["repo"], "common_dir": t["common_dir"], "certain": t["certain"],
            "fresh_init": fresh, "trusted": bool(t["repo"]) and not (fresh and not t["certain"])}


def _seg_target(cd, hint_raw, git_dir_raw, work_tree_raw, cwd: str, assigns=None) -> dict:
    """**Target repo + trustworthiness** of a git segment (commit / push / …) —— the criterion **shared** by `commit_target` and `push_targets`
    (do not write one each: two copies drift into one strong one weak, which is why this module exists).

    → {"repo", "common_dir", "certain"}
      · certain = in-segment cwd known (`cd` traceable) **or** the segment has an **absolute and literal** `-C`/`--git-dir`/`--work-tree`,
        and none of the three values is non-literal (`$VAR` etc.);
      · non-literal values are always **dropped, falling back to the payload cwd's repo** (R1 M4: feeding them to git as is fails → repo=None,
        giving an entry that can be steered onto fail-open).
      · ★ `assigns` (passed only by `commit_target`, = assignments certain to have run **before** the commit segment, `commit_assigns`):
        non-literal values are first `expand_word`ed with it (bk-xxxxxxxx: `R=<other repo>; git -C $R commit` used to fall back to cwd = harness
        worktree changes recorded as debt). **The expansion is believed only if all three hold**, otherwise nothing changes (R1 M4 not loosened):
          ① every option expands to a **unique** literal (`$PWD` / command substitution / multiple candidates / only one expanded while `--git-dir="$G"` is still a variable → not believed:
             git's explicit option wins, and `$G` may point back at this repo);
          ② after expansion git **recognizes a repo** (`repo_identity` non-empty) —— without a repo identity it may not be judged "another repo"
             (same strict rule as `require-commit-hygiene._named_other_repo`, lock `tests/test_commit_revert_gate.py`).
        `push_targets` / `commit_targets` do not pass it = unchanged behaviour."""
    raw = (hint_raw, git_dir_raw, work_tree_raw)
    if assigns:
        exp = tuple(_expand_unique_literal(v, assigns) for v in raw)
        if exp != raw and all(not v or is_literal_path(v) for v in exp):
            t = _seg_target_of(cd, exp, cwd)
            if t["repo"]:
                return t
    return _seg_target_of(cd, raw, cwd)


def _seg_target_of(cd, raw, cwd: str) -> dict:
    """Body of `_seg_target` (the three option values already settled)."""
    opts_unknown = any(v and not is_literal_path(v) for v in raw)
    # literal values get `~`/`$HOME` expanded uniformly before going to git (same as the cd leg, R2 should#2).
    hint, gd, wt = (_expand_home(v) if is_literal_path(v) else None for v in raw)
    abs_hint = any(isinstance(x, str) and os.path.isabs(x) for x in (hint, gd, wt))
    certain = ((cd is not None) or abs_hint) and not opts_unknown
    ident = repo_identity(hint, resolve_dir(cwd, cd), gd, wt)
    return {"repo": ident["repo"], "common_dir": ident["common_dir"], "certain": certain}


def _expand_unique_literal(v, assigns):
    """`v` is non-literal and expands by `assigns` to **exactly one literal** → that literal; otherwise as is (pure function)."""
    if not assigns or not isinstance(v, str) or not v or is_literal_path(v):
        return v
    cands = expand_word(v, assigns)
    if cands and len(cands) == 1 and is_literal_path(cands[0]):
        return cands[0]
    return v


def push_targets(sc, cwd: str = "") -> list:
    """Target repo + trustworthiness of **every** `git push` segment in the command string (consumer: the push-to-trunk gate of `require-expert-cmd`).

    → [{"repo", "common_dir", "certain", "args", "seq"}] (in order of appearance); no push segment → `[]`.
    ★ Why **per segment** rather than one answer for the whole string: with `cd /other-repo && git push origin main ; git push origin main`,
      two repos pushed in one string, if **one segment** is not the exempted repo the caller must block as usual —— a whole-string boolean
      necessarily lies in one direction (same reason as per-segment accounting in `_walk`).
    ★ This module **only answers "which repo is hit"**, not "block or not" (policy belongs to the caller)."""
    out = []
    if not isinstance(sc, dict):
        return out
    for seg in sc.get("push_segs") or []:
        t = _seg_target(seg.get("cd"), seg.get("hint"), seg.get("git_dir"), seg.get("work_tree"), cwd)
        out.append({"repo": t["repo"], "common_dir": t["common_dir"], "certain": t["certain"],
                    "args": list(seg.get("args") or []), "seq": seg.get("seq")})
    return out


def push_remote_word(args):
    """**Remote slot** of a `git push` segment (first non-option word, as is, may contain variables) → str; not written → None (pure function).
    Not written = the destination is decided by upstream / `push.default` / `--repo` = uncomputable. The value of `--repo` is **not** the remote slot
    (`push_ref_words` skips it as a value-taking option; when a remote slot is on the command line git also goes by it, see git-push(1) `--repo`)."""
    w = push_ref_words(args, with_remote=True)
    return w[0] if w else None


#: The two remote spellings `remote_slug` recognizes: `scheme://[user@]host[:port]/path` and scp style `[user@]host:path`.
_URL_REMOTE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(?:[^@/]+@)?([^/:@]+)(?::\d*)?/(.+)$")
_SCP_REMOTE = re.compile(r"^(?:[^@/:]+@)?([^/:@]+):(?!//)(.+)$")


def remote_slug(url):
    """Remote URL → `<host>/<owner>/<repo>` (all lowercase, trailing `/` and `.git` removed) (pure function); unrecognized (local path / `file://` / empty) → None.
    `git@github.com:o/r.git` · `ssh://git@github.com:22/o/r.git` · `https://github.com/o/r` give the same
    `github.com/o/r`. ⛔ Host aliases of ssh config (`Host gh-x`) are not resolved —— an alias is an alias; no match counts as unrecognized."""
    u = (url or "").strip() if isinstance(url, str) else ""
    m = _URL_REMOTE.match(u)
    if m:
        if m.group(1).lower() == "file":
            return None
        host, path = m.group(2), m.group(3)
    else:
        m = _SCP_REMOTE.match(u)
        if not m:
            return None
        host, path = m.group(1), m.group(2)
    path = path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4].rstrip("/")
    parts = path.split("/")
    if not path or any(p in ("", ".", "..") for p in parts):
        return None
    return f"{host.lower()}/{path.lower()}"


def push_dest_urls(target, args, assigns=None):
    """The remotes a `git push` segment **definitely** pushes to → `[push URL…]` (already expanded by `insteadOf` / `pushInsteadOf`); uncomputable → None.

    Consumer: the "owner private repo" exemption of the `require-expert-cmd` push-to-trunk gate (bk-xxxxxxxx). This module **only answers where it pushes**, not block or not.
    Only this form is recognized: definite target repo (`certain` of the `push_targets` segment) + the remote slot is (or deterministically computes from same-string assignments to)
    **a remote name configured in the target repo**, with URLs from `git remote get-url --push --all` (git does the rewriting itself, ⛔ no guessing here).
    · remote slot not written / variable uncomputable → None (the value of `--repo` is not taken as the remote slot);
    · a URL / path instead of a configured remote name → None (get-url does not recognize it);
    · a remote with several pushurls → all returned (the caller requires every one to satisfy)."""
    if not isinstance(target, dict) or not target.get("certain") or not target.get("common_dir"):
        return None
    word = push_remote_word(args)
    if word is None:
        return None
    names = expand_word(word, assigns or {})
    if not names:
        return None
    urls = []
    for name in names:
        if not name or name.startswith("-") or any(c.isspace() for c in name):
            return None
        try:
            p = subprocess.run(["git", "--git-dir", target["common_dir"], "remote", "get-url", "--push", "--all",
                                name], capture_output=True, text=True, timeout=REV_PARSE_TIMEOUT_S)
        except Exception:
            return None
        got = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()] if p.returncode == 0 else []
        if not got:
            return None
        urls += [u for u in got if u not in urls]
    return urls


def commit_targets(sc, cwd: str = "") -> list:
    """Target repo + trustworthiness of **every** `git commit` segment in the command string (consumer: the commit leg of `block-mirror-harness-write`, bk-xxxxxxxx).

    → `[{"repo", "common_dir", "certain", "seq"}…]` (in order of appearance); no commit segment → `[]`.
    Same shape as `push_targets`, sharing `_seg_target` (one semantics for cd / `-C` / `--git-dir` / `--work-tree`).
    ⛔ Does not replace `commit_target`: that is the old contract of the two commit gates (last segment only + the `fresh_init` trust criterion).
    This module **only answers "which repo is hit"**, not "block or not"."""
    out = []
    if not isinstance(sc, dict):
        return out
    for seg in sc.get("commit_segs") or []:
        t = _seg_target(seg.get("cd"), seg.get("hint"), seg.get("git_dir"), seg.get("work_tree"), cwd)
        out.append({"repo": t["repo"], "common_dir": t["common_dir"], "certain": t["certain"],
                    "seq": seg.get("seq")})
    return out


def commitmine_dirs(sc, cwd: str = "") -> list:
    """**Which directory** each `commit-mine plan` segment in the command string runs in (it identifies the repo by cwd). → `[{"dir", "cd_known", "seq"}…]`."""
    out = []
    if not isinstance(sc, dict):
        return out
    base_cwd = cwd or os.getcwd()
    for seg in sc.get("commitmine_segs") or []:
        cd = seg.get("cd")
        out.append({"dir": os.path.normpath(os.path.expanduser(resolve_dir(base_cwd, cd))),
                    "cd_known": cd is not None, "seq": seg.get("seq")})
    return out


#: git subcommands that **rewrite the whole worktree** (bk-xxxxxxxx) —— "which files were written" is decided by **patch body / archive content / git history**,
#: argv has no target path at all ⇒ `shelllex.write_targets` structurally cannot extract them (see its header note ★known limit ③).
#: The consumer (`block-mirror-harness-write`) therefore goes **fail-closed**: no extractable target = treated as possibly writing anything.
#: ⛔ **`checkout` / `restore` / `switch` are not taken as whole families**: their pathspec forms `write_targets` **can already extract**,
#:   taking the family would also block legitimate operations on the **writable side** such as `git checkout -- hermes/fixtures/x.json` = false block
#:   (writing fixtures on the mirror machine is explicitly allowed by design). Their **whole-tree forms** (`git checkout <branch>` / `git restore .`)
#:   go through the **per-form** leg `WORKTREE_SWITCH_SUBS` + `worktree_switch_is_whole_tree` (bk-xxxxxxxx).
#: ⛔ The **interpreter family** is deliberately not taken either (`python3 -c` / `node -e` / `make` / `npm run` / any script): measured on a real corpus,
#:   of 108473 deduplicated commands, 24964 were `python3` with cwd inside the harness repo —— failing closed on it equals
#:   banning all script execution on the mirror machine. That family can only be handled by **payload parsing** (the old `lib/pysrcwrite.py` did so for the Hermes execute_code channel,
#:   removed with Hermes), not something this leg can solve.
TREE_WRITE_SUBS = frozenset({"apply", "am", "merge", "pull", "rebase", "cherry-pick",
                             "revert", "reset", "clean", "stash", "submodule"})


def tree_write_is_effective(sub, args) -> bool:
    """Does this `git <sub>` segment **really rewrite the worktree** (pure function)? Read-only / dry-run / index-only forms → False.

    ★ Why they must be told apart (measured on a real corpus; without it, pure false blocks): `git stash list`, `git clean -nd`,
      `git apply --check`, bare `git reset` (mixed, index only) are **daily read operations** in this repo,
      appearing in the corpus more often than real writes. Criteria checked one by one against git(1):
        · `stash`: first non-option is `list`/`show` → read-only; **bare `git stash` = `push`** ⇒ write.
        · `clean`: with `-n`/`--dry-run` (including merged short options like `-nd`) → read-only.
        · `apply`: with `--check`/`--stat`/`--summary`/`--numstat` → nothing lands; `--cached` touches only the index.
        · `reset`: only `--hard`/`--merge`/`--keep` touch the worktree (`--soft`/`--mixed`/default do not).
        · `submodule`: only `update`/`foreach` write submodule worktrees.
      The rest (`merge`/`pull`/`rebase`/`cherry-pick`/`revert`/`am`) always count as writes (their `--abort`/`--continue`
      change the worktree too).
    ⛔ Cannot judge → counts as **write** (fail-closed): the leg exists for "be strict when no target can be extracted".
    """
    a = [str(x) for x in (args or [])]
    pos = [x for x in a if not x.startswith("-")]
    if sub == "stash":
        return not (pos and pos[0] in ("list", "show"))
    if sub == "clean":
        return not any(x == "--dry-run" or
                       (x.startswith("-") and not x.startswith("--") and "n" in x[1:]) for x in a)
    if sub == "apply":
        return not any(x in ("--check", "--stat", "--summary", "--numstat", "--cached") for x in a)
    if sub == "reset":
        return any(x in ("--hard", "--merge", "--keep") for x in a)
    if sub == "submodule":
        return bool(pos) and pos[0] in ("update", "foreach")
    if sub in ("merge", "pull"):
        # ★ `--ff-only` is the **only** form that cannot create content not on origin (it either fast-forwards or fails) ——
        #   and this leg exists because "the mirror machine's worktree must be able to ff to trunk". So ff-only is not a write.
        #   Measured on a real corpus: without this cell, `git pull --ff-only` / `git merge --ff-only` made up 60% of all hits
        #   (188/289), and they are exactly what brain-sync itself does every 300s = pure false blocks.
        return not any(x == "--ff-only" for x in a)
    return True


#: `git checkout|restore|switch` —— **the second form of opaque writes** (bk-xxxxxxxx).
#: They have both the form "pathspec named in argv" (`write_targets` extracts it → classified file by file, fixtures allowed as normal)
#: and the "**whole tree**" form (`git checkout <branch>` / `git switch <branch>` / `git restore .` /
#: `git checkout -f`) —— for the latter, which files are written is decided by **git history**, argv has no path at all ⇒ exactly
#: the same type as `TREE_WRITE_SUBS`, must take the same fail-closed leg. Criterion telling the forms apart = `worktree_switch_is_whole_tree`.
WORKTREE_SWITCH_SUBS = frozenset({"checkout", "restore", "switch"})

#: "Create branch" options —— with them and **no start-point**, git opens the branch on HEAD and not one byte of the worktree changes.
_BRANCH_CREATE_OPTS = frozenset({"-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"})

#: Pathspec literals meaning "the whole worktree" (magic pathspec `:/` = repo root; `.`/`./` at the repo root is the whole repo).
#: Directory pathspecs ending in `/` count too (see that judgement in `worktree_switch_is_whole_tree`).
_WHOLE_TREE_SPECS = frozenset({".", "./", "*", ":/", ":/.", ":(top)", ":(top)."})


def worktree_switch_is_whole_tree(sub, args) -> bool:
    """Is this `git checkout|restore|switch` segment a **whole-tree form** (= argv names no file)? Pure function.

    Three ways to be True (each seen in the real corpus):
      · **no pathspec**: `git checkout main` / `git switch -f main` / `git checkout -f` /
        `git checkout HEAD~1` (a single positional argument cannot be told lexically as branch or path → strictly whole tree);
      · **the pathspec is the whole tree**: `git restore .` / `git checkout -- .` / `git restore lib/`;
      · **create branch with a start-point**: `git checkout -b feat/x origin/main` (it switches the worktree to the
        start-point, not "open a branch on HEAD").
    False (= the write targets of this segment are extracted by `shelllex.write_targets` / it does not write the worktree at all):
      · specific files named: `git checkout -- hermes/fixtures/a.json`, `git restore --worktree src/a.ts`;
      · **pure branch creation**: `git checkout -b feat/x` / `git switch -c feat/x` (worktree untouched);
      · `git restore --staged <path>` (changes only the index).
    ⛔ The criterion asks argv only, **no disk access**: the same command must give the same answer on different machines (gates must be reproducible).
    ⛔ Splitting pathspecs **must** ask `shelllex.git_worktree_pathspecs` (single truth, see its header note) ——
      writing another here = "extractable" and "not extractable" criteria fork: false block one way, silent allow the other.
    """
    if sub not in WORKTREE_SWITCH_SUBS:
        return False
    parsed = _SL.git_worktree_pathspecs(sub, args)
    if parsed["index_only"]:
        return False                              # `git restore --staged x`: index only
    specs = parsed["specs"]
    if specs:
        # pathspecs named: if any one **equals the whole tree / is a directory**, argv names no file → whole tree.
        for p in specs:
            p = str(p)
            if p in _WHOLE_TREE_SPECS or p.endswith("/"):
                return True
        # ★ Non-literal pathspecs are **always strictly treated as whole tree** (the checkout half of bk-xxxxxxxx, measured):
        #   False means "`shelllex.write_targets` extracts this segment's write targets and classifies file by file" ——
        #   yet for `$F` / `$(cat list.txt)` it extracts the **empty set** (`_literal_targets` keeps literals only).
        #   So with `git checkout -- $F` both legs said no ⇒ this worktree write was **completely invisible** to
        #   `block-mirror-harness-write` (measured: whole_tree=False and write_targets=[]).
        #   ⇒ do not claim to extract what you cannot. Of 565 checkout/restore/switch segments in the real corpus only 3 fall here.
        if any(not is_literal_path(str(p)) for p in specs):
            return True
        return False
    # no pathspec at all —— the only form that does not write the worktree is "create a branch on HEAD" (no start-point).
    if (parsed["seen"] & _BRANCH_CREATE_OPTS) and not parsed["pos"]:
        return False
    return True


def tree_write_targets(sc, cwd: str = "") -> list:
    """**Which directory** each git segment in the command string that **rewrites a whole worktree** runs in (consumer: `block-mirror-harness-write`).

    → `[{"dir", "cd_known", "sub", "args", "seq"}…]` (in order of appearance); none → `[]`.
    The directory is chosen **by the same rules** as `stash_targets` (`--work-tree` > `-C` > in-segment cwd; non-literal values dropped, falling back to in-segment cwd)
    —— because it asks the same question: "which tree does this command touch".
    ★ This module **only answers "which directory is touched"**, not "block or not" (policy is in `block-mirror-harness-write`).
    """
    out = []
    if not isinstance(sc, dict):
        return out
    base_cwd = cwd or os.getcwd()
    for seg in sc.get("treewrite_segs") or []:
        cd = seg.get("cd")
        base = resolve_dir(base_cwd, cd)
        d = base
        for v in (seg.get("work_tree"), seg.get("hint")):
            if v and is_literal_path(v):
                v = _expand_home(v)
                d = v if os.path.isabs(v) else os.path.join(base, v)
                break
        out.append({"dir": os.path.normpath(os.path.expanduser(d)), "cd_known": cd is not None,
                    "sub": seg.get("sub"), "args": list(seg.get("args") or []), "seq": seg.get("seq")})
    return out


def stash_targets(sc, cwd: str = "") -> list:
    """**Which directory** each `git stash` segment in the command string runs in (consumer: the `block-git-stash` hard gate).

    → `[{"dir", "cd_known", "args", "seq"}…]` (in order of appearance); no stash segment → `[]`.
    ★ The difference from `push_targets` is **deliberate**: that one answers "which **repo** is hit" (repo root via `git rev-parse`),
      this one answers "which **directory** is touched" —— because the reach criterion of `git stash` is the path shape (harness repo / pod),
      and `git stash` can perfectly well run in a directory that **is not yet a git repo** (then `repo_identity` gives None,
      and judging by repo would silently miss the whole segment).
    ★ Directory precedence: `--work-tree` (it is "the tree being changed") > `-C` > in-segment cwd; non-literal values (`$VAR`)
      are dropped, falling back to in-segment cwd —— same rules as `_seg_target`, and the direction is fail-closed (falling back only judges more within reach).
    ★ `cd_known=False` = the segment's cwd is **uncomputable** (`cd $VAR` / `popd`); then `dir` is the fallback payload cwd.
      The caller chooses its wording accordingly (do not speak as if confirmed).
    ★ This module **only answers "which directory it runs in"**, not "block or not" (policy is in `lib/gitstash.py`)."""
    out = []
    if not isinstance(sc, dict):
        return out
    base_cwd = cwd or os.getcwd()
    for seg in sc.get("stash_segs") or []:
        cd = seg.get("cd")
        base = resolve_dir(base_cwd, cd)
        d = base
        for v in (seg.get("work_tree"), seg.get("hint")):
            if v and is_literal_path(v):
                v = _expand_home(v)
                d = v if os.path.isabs(v) else os.path.join(base, v)
                break
        out.append({"dir": os.path.normpath(os.path.expanduser(d)), "cd_known": cd is not None,
                    "args": list(seg.get("args") or []), "seq": seg.get("seq")})
    return out


def identity_matches(target, repo) -> bool:
    """Is the result of `commit_target` the **given repo** (compared by `--git-common-dir` → includes all its linked worktrees).
    common-dir unavailable (old git / error) → fall back to comparing worktree realpaths (same direction: governing less ≠ false block)."""
    if not isinstance(target, dict) or not repo:
        return False
    cd, rd = target.get("common_dir"), git_common_dir(repo)
    if cd and rd:
        return cd == rd
    tr = target.get("repo")
    return bool(tr) and os.path.realpath(tr) == os.path.realpath(repo)


def _abs_git_dir(hint, base: str, git_dir=None, work_tree=None):
    """The **absolute gitdir** a git segment actually uses (= who owns the index it reads / writes); uncomputable / unsure → None.

    ★ Any path value non-literal (`--git-dir=$G`) → None right away (dev-review R5 should#1): the gitdir computed by cwd fallback after dropping it
      is **not** the one this command really uses, and using it to **exclude** add segments is the loosening direction ——
      contradicting "uncomputable → strictly counted in"."""
    if any(v and not is_literal_path(v) for v in (hint, git_dir, work_tree)):
        return None
    return repo_identity(hint if is_literal_path(hint) else None, base,
                         _expand_home(git_dir) if is_literal_path(git_dir) else None,
                         _expand_home(work_tree) if is_literal_path(work_tree) else None).get("git_dir")


def _index_opts(sc: dict, cwd: str, repo: str) -> list:
    """Global options for running file queries (diff/ls-files) —— **present only when the command itself has `--git-dir`/`--work-tree`**.

    ★ Why required (dev-review R3 MF-A, measured: both gates allowed + unreviewed code really entered the repo): the **index** of the real commit
      follows the gitdir, not the worktree. With `git add -A && git --work-tree=<same-repo worktree> commit` (cwd in the main tree)
      the index is the **main tree's**; a gate running only `git -C <picked worktree>` by toplevel queries **another index** → file set
      computed empty → allow. Passing `--git-dir=<absolute gitdir>` through to the queries matches git's own resolution exactly.
    ★ Without these two options (99% daily path) → returns `[]`, queries behave **literally unchanged** (zero regression surface)."""
    gd_raw, wt_raw = sc.get("commit_git_dir"), sc.get("commit_work_tree")
    if not (gd_raw or wt_raw):
        return []
    gd = _expand_home(gd_raw) if is_literal_path(gd_raw) else None
    wt = _expand_home(wt_raw) if is_literal_path(wt_raw) else None
    if not (gd or wt):
        return []                                      # non-literal value: dropped per M4, not passed to queries either
    hint = sc.get("commit_hint")
    hint = _expand_home(hint) if is_literal_path(hint) else None
    ident = repo_identity(hint, resolve_dir(cwd or repo, sc.get("commit_cd")), gd, wt)
    return ["--git-dir=" + ident["git_dir"]] if ident.get("git_dir") else []


def index_file_for(sc: dict, cwd: str = ""):
    """The **index** this `git commit` really reads / writes (bk-xxxxxxxx). Pure function + path joining.

    → `None`               this command did not swap the index (99% daily path: repo default, behaviour literally unchanged);
    → absolute path str    `GIT_INDEX_FILE=<value with a computable literal> git commit`;
    → `INDEX_FILE_UNKNOWN` no literal computable (`$T/index`, `$(mktemp -d)/index`) → the caller is **strict**.

    ★ Why it must be wired (measured hermetically, fixture repo + real hook): in a shared worktree "commit only your own paths with a **temp index**"
      is **this repo's recommended safe practice** (dodging a co-resident agent's `git add`, see
      `autodev/cacheinfo-plumbing-two-aftereffects §③`). But the gate computes the file set with `git diff --cached`,
      which **reads the shared index** ⇒ often empty ⇒ judged "no code files this time" ⇒ **allowed, without even recording review debt**,
      while `git commit` really committed `lib/foo.py`. All four spellings measured (`GIT_INDEX_FILE=… git commit`,
      `export GIT_INDEX_FILE=… && git commit`, `env GIT_INDEX_FILE=… git commit`) passed silently with rc=0.
    ★ The trigger is **narrower than "always broken"** (bk-xxxxxxxx noted "it fired normally under a temp index", a true observation):
      with `git add <path>` in the same command string, the file set comes from `add_groups` → the gate fires as usual.
      What fails is "**the previous** Bash staged with a temp index, **this one** only commits".
    ★ Variables go through `expand_word` (same-string assignments) —— the same criterion as the push-to-trunk gate judging whether `$B` is main; do not write another.
      Multiple candidates = uncomputable (never pick one), same strict rule as `expand_word`.
    """
    raw = (sc or {}).get("commit_index_file")
    if raw is None:
        return None
    # relative paths are read against the commit segment's own cwd
    return _resolve_index_value(raw, (sc or {}).get("assigns") or {},
                                resolve_dir(cwd, (sc or {}).get("commit_cd")))


def _resolve_index_value(raw, assigns: dict, base: str):
    """Value of `GIT_INDEX_FILE=<raw>` → absolute path / `INDEX_FILE_UNKNOWN` (pure string + path joining).

    ★ Single truth: `index_file_for` (commit segment) and `rebuilds_commit_index` (read-tree segment) both use it ——
      two parsers would sooner or later drift on "is it the same index", and drift towards **exoneration** (silent failure).
    """
    cands = expand_word(raw, assigns or {})
    if not cands:
        return INDEX_FILE_UNKNOWN
    vals = {_expand_home(c) for c in cands if c}
    if len(vals) != 1:
        return INDEX_FILE_UNKNOWN                      # uncomputable / multiple candidates → strict
    v = vals.pop()
    if not v or not is_literal_path(v):
        return INDEX_FILE_UNKNOWN
    if os.path.isabs(v):
        return os.path.normpath(v)
    if not base or not os.path.isabs(base):
        return INDEX_FILE_UNKNOWN
    return os.path.normpath(os.path.join(base, v))


def query_env(index_file=None) -> dict:
    """env for running file queries: `GIT_INDEX_FILE` is **always** handled explicitly, never inherited.

    · `index_file` is a path → use it (= read the same index as the scanned command);
    · `None` / `INDEX_FILE_UNKNOWN` → **strip** the `GIT_INDEX_FILE` inherited by this process
      (the scanned command did not swap the index, so the gate should read the repo default; inheriting one from elsewhere = the same bug reversed).
    ⚠ Only the index key is handled here: the `GIT_DIR`/`GIT_WORK_TREE` family is given explicitly by `-C` + `--git-dir=` options
      (see `_index_opts`), and process-level isolation also exists in `lib/gitenv` (stripped by pytest conftest and pre-push each).
    """
    env = dict(os.environ)
    env.pop("GIT_INDEX_FILE", None)
    if index_file and index_file != INDEX_FILE_UNKNOWN:
        env["GIT_INDEX_FILE"] = index_file
    return env


@contextlib.contextmanager
def query_index_env(repo: str, sc: dict, cwd: str = "", opts=()):
    """env for running file queries —— **the right entry to `query_env`**; everything answering "which files will this commit write"
    goes through it (`target_files` / `pathspec_covered`; do not call `query_env(index_file_for(...))` directly again).

    The only difference from `query_env`: when the command **itself first builds that index with `git read-tree HEAD`**
    (`rebuilds_commit_index` true), the index on disk right now is **fake** (not there yet or about to be overwritten) ——
    then a temp index **built from HEAD** is made for the queries and deleted afterwards.

    ★ Why it must be done (bk-xxxxxxxx, reproduced hermetically): PreToolUse runs when the command **has not run yet**;
      in this repo's recommended practice
        `GIT_INDEX_FILE=$S/idx git read-tree HEAD && … git add -- keep.py && … git commit`
      `$S/idx` does not exist at that moment ⇒ every query takes an **empty index** as the tracked set ⇒ the whole repo reported `D`
      (measured, a two-file repo gives `{'keep.py':'D','other.py':'D'}`, the right answer being `{'keep.py':'M'}`).
      Consequence: `D` entries are mostly treated by `require-dev-review` / `require-docs-sync` as "no receipt needed / no behaviour-surface signal"
      ⇒ **silently allowed with no debt recorded**, and this is the very command the repo tells everyone to use.
    ⚠ **Do not just skip the `diff --cached` line** —— measured not enough on the previous item: `git diff HEAD -- <spec>` and
      `ls-files --others` also judge tracked by the index; skipping one line still gives `{'keep.py':'D'}`. The poison is in **env**,
      so fix env (one change and the three query legs + `commit_specs` / `specs_matched` all follow).

    Cannot build it (unborn HEAD / git error) → **fall back to the previous behaviour** (use the index the command itself names):
    in that case the scanned command's own `read-tree HEAD` fails too ⇒ that commit never happens.
    """
    idx = index_file_for(sc, cwd)
    if not repo or not rebuilds_commit_index(sc, repo, cwd):
        yield query_env(idx)                           # 99% daily path: behaviour literally unchanged
        return
    d = tempfile.mkdtemp(prefix="gitcommitscan-idx-")  # ★ lands in the system TMPDIR, do not build a path from the pid
    try:
        env = query_env(os.path.join(d, "index"))
        # `git_text` returns "" on success (read-tree is silent), None on failure —— test `is None`, not truthiness.
        if git_text(repo, ["read-tree", _READTREE_TREEISH], opts=opts, env=env) is None:
            yield query_env(idx)
        else:
            yield env
    finally:
        shutil.rmtree(d, ignore_errors=True)


def git_text(repo: str, args: list, timeout: int = 15, opts=(), env=None):
    """Run `git -C repo [opts] <args>` and take stdout text; failure (non-zero / exception) → None.
    `opts` = the same set of global options as the scanned command (see _index_opts; omitted = old behaviour).
    `env`  = environment with the same **index** as the scanned command (see query_env; omitted = inherit this process env = old behaviour)."""
    try:
        p = subprocess.run(["git", "-C", repo, *(opts or []), *args],
                           capture_output=True, timeout=_timeout_for(timeout), env=env)
    except Exception:
        return None
    if p.returncode != 0:
        return None
    return p.stdout.decode("utf-8", "replace")


def git_names(repo: str, args: list, opts=(), env=None) -> list:
    """Run `git -C repo [opts] <args>` (needs -z) → path list; failure → []."""
    out = git_text(repo, args, opts=opts, env=env)
    return [x for x in (out or "").split("\0") if x]


def name_status(repo: str, args: list, opts=(), env=None) -> dict:
    """Run `git -C repo [opts] <args>` (needs --name-status -z) → {path: status}; failure → {}."""
    return parse_name_status(git_text(repo, args, opts=opts, env=env) or "")


# Pathspecs that "equal the whole repo / cannot be reasoned one by one": still usable to **supply** (git interprets them), but no string-level reasoning on them.
def _is_whole_repo_spec(p: str) -> bool:
    return p.strip() in (".", "./", "", ":/")


_GLOB_CHARS = "*?["


def _literal_spec_hit(spec: str, known, unknown_cwd: bool) -> bool:
    """Does `spec` hit anything in `known` (path set returned by git) by **literal pathspec semantics**? (pure function, strings only)

    Literal semantics = "path equals it" or "path is under this directory" —— git's definition for pathspecs without wildcards.
    ★ Return True only when **certain**, otherwise False so the caller falls back to probing one by one (see the batch leg of `commit_specs`):
      · magic spec (starting with `:`) / contains wildcard → semantics not reasoned here;
      · cwd uncomputable (probing uses `:(glob)**/x` suffix match) → not reasoned here either.
    """
    if unknown_cwd or not spec or spec.startswith(":") or any(ch in spec for ch in _GLOB_CHARS):
        return False
    s = _LEAD_DOTSLASH.sub("", spec).rstrip("/")
    if not s:
        return False
    return any(p == s or p.startswith(s + "/") for p in known)


def _hint_base_is_certain(sc: dict) -> bool:
    """Can this commit's `-C` value serve as the **base directory** of pathspecs (no `-C` = use cwd, computable)."""
    hint = sc.get("commit_hint")
    return (not hint) or is_literal_path(hint)


def expand_pathspecs(raw, assigns):
    """Expand variables in pathspecs by **same-string assignments** → `(expanded list, **raw text** of those that cannot be expanded)` (bk-xxxxxxxx).

    **Same rules** as `-F "$M"` (`_message_file_paths`), `cd $D`, `GIT_INDEX_FILE=$T`:
    only a **unique** candidate (a name assigned several times in the string = unsure). For one that cannot expand → the caller is strict,
    ⛔ do not just drop it (dropping = remaining specs form a narrower set = permissive direction).

    ⛔ This function has **only two** "uncomputable" legs (`not vals` / `len(vals) != 1`), do not add a third:
      · a shortcut "skip expansion without interpolation marks" —— `expand_word` is already **identity** for words without variables (including glob `lib/*.py`,
        magic `:(exclude)…`, `.`, `:/`);
      · a fallback "check interpolation marks again after expansion" —— `expand_word` itself returns `None` on leftover interpolation
        (`expand_word('$A', {'A': ['$B']})` → `None`, measured).
      Both are **dead branches posing as criteria**, deleted after mutation testing judged each `no-teeth`
      (`no-teeth-means-delete-the-branch-not-add-a-test`).
    """
    out, unresolved = [], []
    for p in raw:
        vals = expand_word(p, assigns or {})
        if not vals or len(vals) != 1:
            unresolved.append(p); continue                # ★ keep the raw text: consumers use it in human-facing text
        out.append(vals[0])
    return out, unresolved


def commit_specs(repo: str, sc: dict, cwd: str = "", opts=None, env=None) -> list:
    """Path limiting of `git commit` (**--only semantics**) → spec list normalized to the repo root, ready for git; no limit → [].

    ★ Single truth (dev-review R6 M1 + iron rule 5): `git commit -m x -- <path>` and `git commit -m x <path>` (**without `--`**,
      legal and common) mean the same; both spellings ① **supply** (commit the worktree content of these paths without `git add`)
      ② **limit the scope** (--only: other paths in the index are not committed this time). Only the `--` form used to be recognized, and only as an "upper bound" →
      the bare spelling made both gates a no-op (measured: 20 files could be committed with zero receipts).
    · A bare token may be the value of `-C <ref>` → treated as pathspec **only if all are really existing paths** (guessing wrong blocks falsely).
    · cwd unknown (`cd $VAR && git commit -m x -- p`) → named specs take the **bounded strict** "repo-root relative ∪ `:(glob)**/p`"
      (R6 M1b: same criterion as the add leg, do not degrade into an empty-set allow); a "whole repo" spec returns [] = unlimited (strict).
    """
    if sc.get("pathspec_unknown"):
        # `--pathspec-from-file` (bk-xxxxxxxx): the list is in a file, invisible lexically → **strict**:
        # supply over the whole repo; `target_files` also **skips --only narrowing** (narrowing = dropping files = permissive).
        return [":/"]
    raw = [p for p in (sc.get("pathspec") or []) if isinstance(p, str)]
    bare_unresolved = False
    if raw:
        raw, unresolved = expand_pathspecs(raw, sc.get("assigns"))
        if unresolved:
            # ★ **pathspec with no computable literal ⇒ as strict as `--pathspec-from-file`** (bk-xxxxxxxx,
            #   found by replaying the command of a real incident). The incident: `git commit -F "$M" --
            #   $(tr '\n' ' ' < "$SP/paths.txt")` committed 26 files, while both commit gates normalized the pathspec into
            #   a spec matching nothing ⇒ **file set collapsed to empty** ⇒ `require-dev-review` judged "no code
            #   files this time" → rc=0 allow **and not one review debt recorded** (the ledger really is empty for that period).
            #   "Recorded but unreviewed" is still visible; "never recorded" = nobody will ever close those files.
            #   ⇒ Take the same path as its family (`--pathspec-from-file` bk-xxxxxxxx, non-literal `GIT_INDEX_FILE` bk-xxxxxxxx):
            #   supply over the whole repo, `target_files` skips `--only` narrowing.
            #   False-block surface measured: of 2162 real `git commit`s in the corpus only **9** have non-literal specs after `--`
            #   (`${FILES[@]}` / `$(…)` / backticks), and **variables assigned in the same string are expanded first** (the `$K/x.md` ones
            #   are still judged precisely) —— strictness falls only on what really cannot be computed.
            return [":/"]
    opts = _index_opts(sc, cwd, repo) if opts is None else opts     # index ownership (R3 MF-A)
    # ★ `env` = same index as the scanned command (bk-xxxxxxxx). The `ls-files` below reads the index ——
    #   without it = answering "which paths will this command commit" from the **shared index**, and the two can be unrelated.
    env = query_env(index_file_for(sc, cwd)) if env is None else env
    # ★ Whether the pathspec **base directory** is computable is the OR of two things: cwd uncomputable, **or the `-C` value uncomputable** (bk-xxxxxxxx,
    #   a same-family miss found on a real repo while fixing `git -C $(pwd) commit`, and `git -C "$PWD" commit -m x -- lib/x.py`,
    #   written with no intent to bypass, **always** hit it): a non-literal hint got joined into the base as is →
    #   a spec like `$PWD/lib/x.py` matches no file ⇒ file set collapses ⇒ **the gate allows while git really commits**.
    #   ⇒ Take **the same existing strict path** as uncomputable cwd (repo-root relative ∪ `:(glob)**/p`), ⛔ no new way to get off.
    #   (`commit_target` had long dropped non-literal hints —— the same thing was missing here; the two must agree.)
    unknown0 = sc.get("commit_cd") is None or not _hint_base_is_certain(sc)
    if not raw:
        # A bare token may be a pathspec or the value of `-C <ref>` → judge eligibility **one by one** (R7 M3: it used to be "all or nothing",
        # one unqualified dropped the whole group → both false blocks [bare pathspec pointing at a **deleted** file no longer narrowed by --only] and bypasses
        # [in `git commit -C HEAD <path>`, HEAD is not a path → whole group dropped → empty file set]).
        # Eligibility = exists on disk **or** git knows it (tracked / formerly tracked deletions); suffix match also allowed with unknown cwd (R7 M2).
        base_dir = resolve_dir(cwd or repo, sc.get("commit_cd"))
        cands = [a for a in (sc.get("bare_args") or []) if isinstance(a, str)]
        # ★ **Same rules** as the after-`--` family (bk-xxxxxxxx): variables are expanded by **same-string assignments** first, and those that cannot expand are
        #   accounted separately —— ⛔ do not drop them as before. The failure direction of dropping has two tiers, only the second is permissive:
        #     · bare args **all** uncomputable ⇒ `raw` empty ⇒ this function returns `[]` = no narrowing = computed over the whole index,
        #       while real git commits only those paths ⇒ **for the `target_files` leg** the gate sees a superset, strict;
        #       ⛔ **but for the `pathspec_covered` consumer it is permissive** (dev-review must-fix#2):
        #         it reads `[]` as "no path sourced from the worktree" ⇒ files in status D need no receipt ⇒ unreviewed content enters the repo silently.
        #         ⇒ that tier is made **strict separately** in `pathspec_covered` (criterion `bare_pathspec_uncertain`),
        #         **not** by returning `:/` here —— `:/` is truthy and would make legs ③/④ of `require-commit-hygiene`
        #         `if commit_specs(...): return None` exempt the whole command, permissive in another direction.
        #     · bare args with **both computable and uncomputable** ⇒ `raw` keeps only the former ⇒ **narrower** than the real commit set
        #       ⇒ `require-dev-review` would miss the latter files (judging "no code files" = allow with no debt).
        #   ⇒ Only the second tier is made strict as `:/` (criterion in the `bare_unresolved and raw` line below).
        #   False-block surface measured (3173 real commands containing `git commit` / 3170 commit segments):
        #   **only 5** fall into the second tier, and the "computable" part of all 5 is commit body fragments (`at` / `json` / `verb`
        #   / `in` / `with` —— lexical noise from a body not fully stripped in `git commit -m "$(cat <<'EOF' … EOF)"`);
        #   they do not exist on disk and git does not know them ⇒ fail the eligibility check below ⇒ `raw` stays empty ⇒ **none is made strict**.
        cands, bare_unresolved = expand_pathspecs(cands, sc.get("assigns"))
        # ★ Ask git once in a batch first (bk-xxxxxxxx): 2 git runs per candidate means ~40 subprocesses for a commit of 20 deleted paths,
        #   and the gate hangs on PreToolUse —— slow costs everyone. Batching **does not change the criterion**:
        #   `ls-files -- A B C` returns exactly the **union** of each spec's matches, so
        #     · empty union ⇒ no spec matches anything (settled with 0 individual probes);
        #     · a candidate with a hit in the union by **literal pathspec semantics** (equals it / under its directory) ⇒ it qualifies.
        #   Only "union non-empty but no literal hit for this candidate" falls back to probing —— that tier is left for
        #   wildcard / magic spec / `core.ignorecase` matching beyond literal semantics (rather run git twice more
        #   than change the criterion with locally guessed matching semantics).
        need = [c for c in cands if not os.path.exists(os.path.join(base_dir, c))]
        probes = {c: (suffix_glob_specs(c) if unknown0 else [c]) for c in need}
        known: set = set()
        batched = False
        if len(need) > 1:
            allp = [p for c in need for p in probes[c]]
            known = set(git_names(repo, ["ls-files", "-z", "--", *allp], opts, env))
            known |= set(name_status(repo, ["diff", "--name-status", "-z", "HEAD", "--", *allp], opts, env))
            batched = True
        for c in cands:
            if os.path.exists(os.path.join(base_dir, c)):
                raw.append(c); continue
            if batched:
                if not known:
                    continue                           # empty union → no spec matches, settled
                if _literal_spec_hit(c, known, unknown0):
                    raw.append(c); continue
            probe = probes.get(c) or [c]
            if git_names(repo, ["ls-files", "-z", "--", *probe], opts, env) or \
               name_status(repo, ["diff", "--name-status", "-z", "HEAD", "--", *probe], opts, env):
                raw.append(c)
    if bare_unresolved and raw:
        # Bare args with both uncomputable and computable ones ⇒ keeping only the computable = **narrower than the real commit set** = permissive.
        # Same strict path as `--pathspec-from-file` (bk-xxxxxxxx) / non-literal after `--` (bk-xxxxxxxx).
        return [":/"]
    if not raw:
        return []
    if unknown0:
        # cwd uncomputable: named specs bounded strict (repo-root relative ∪ suffix match); "whole repo" spec → whole repo (`:/`).
        out = []
        for p in raw:
            if _is_whole_repo_spec(p):
                out.append(":/")
            elif p.startswith(":"):
                out.append(p)                          # magic (incl. :(exclude)…) passed through to git
            else:
                out.extend(suffix_glob_specs(p))
        return out
    base = resolve_dir(cwd or repo, sc.get("commit_cd"))
    hint = sc.get("commit_hint")
    if hint:
        base = hint if os.path.isabs(hint) else os.path.join(base, hint)
    repo_real, base_real = os.path.realpath(repo), os.path.realpath(base)
    if _rel_within(base_real, repo_real) is None:
        # ★ When cwd is **outside the repo**, git's pathspec prefix is the **repo root** (verified by really running:
        #   `cd /tmp/out && git --git-dir=<R>/.git --work-tree=<R> commit -m x -- lib/x.py`
        #   **the commit succeeds** and what is written to HEAD is exactly `lib/x.py`). This branch can only occur with the
        #   `--git-dir=`/`--work-tree=`/`GIT_DIR=` family (payload cwd outside the repo, target repo derived from option/env) ——
        #   in other forms cwd is either inside the repo or the whole command was already allowed with `trusted=False`.
        #   Without this fallback = `normalize_pathspecs` drops all named specs as outside ⇒ specs collapse ⇒ file set only the index
        #   ⇒ **the gate allows while git really commits** (same-family miss found on a real repo while fixing bk-xxxxxxxx).
        base_real = repo_real
    out, named = [], []
    for p in raw:
        if _is_whole_repo_spec(p):
            # `.`/`./` = everything **under that command's cwd** (not unconditionally the whole repo): repo root → `:/`; subdirectory → that subdirectory.
            # ★ Do not early-return (R7 S3): the same string may also have `:(exclude)…`; losing it counts excluded items in (false block).
            if p.strip() == ":/" or base_real == repo_real:
                out.append(":/")
            else:
                rel = os.path.relpath(base_real, repo_real)
                out.append(rel if not rel.startswith("..") else ":/")
        elif p.startswith(":"):
            out.append(p)                              # magic passed through
        else:
            named.append(p)
    out.extend(normalize_pathspecs(named, repo_real, base_real))
    return out


def _add_group_tree(repo: str, cwd: str, g: dict, commit_gd=None):
    """A `git add` segment with **known cwd** → `(worktree of the segment, segment base directory)`; unrelated to this commit → None (single truth).

    Three ownership checks (each has a measured lesson, do not simplify; `target_files` (file set) and `add_segment_trees` (content lookup) **share it** ——
    two copies would drift; the R5 MF-B consequence was exactly such drift):
      ① segment base not under `repo` → **judge by repo identity, not path prefix** (R4 MF-1: `repo` may have been replaced by
         another same-repo worktree chosen by commit; judging by prefix drops the main tree's segment entirely → empty file set → both gates allow);
      ② truly another repo → None;
      ③ **what is written is not the index commit reads** → None (R4: `git add -A` [writes wt's index] +
         `git --git-dir=<main>/.git commit` [reads main index] really run says nothing to commit; counting it in = false block).
         Either side's gitdir uncomputable → dare not claim they differ → **counted as before** (strict).
    ★ Once `hint` is folded into `base` it **must never be passed to repo_identity/_abs_git_dir again** (R5 MF-A, a net-loss bypass):
      `_git_opt_args` would join the hint once more → `<base>/<hint>/<hint>`; if that happens to be another git repo
      (nested fixture) → segment gitdir differs from commit's → the whole segment dropped → allow (measured `git -C lib add -A && git commit`).
    """
    repo_real = os.path.realpath(repo)
    base = resolve_dir(cwd or repo, g.get("cd") or "")
    hint = g.get("hint")
    if hint:
        base = hint if os.path.isabs(hint) else os.path.join(base, hint)
    # the add segment's own `--git-dir`/`--work-tree` (R4 should#1: the whole segment used to be dropped →
    # the staging effect of `git --git-dir=<main>/.git --work-tree=<wt> add -A && git commit` was invisible → allow).
    g_gd, g_wt = g.get("git_dir"), g.get("work_tree")
    if g_gd or g_wt:
        gi = repo_identity(None, base,                 # ← hint already folded into base, do not join again (MF-A)
                           _expand_home(g_gd) if is_literal_path(g_gd) else None,
                           _expand_home(g_wt) if is_literal_path(g_wt) else None)
        if gi["repo"]:
            base = gi["repo"]
    base_real = os.path.realpath(base)
    seg_root = repo_real
    if base_real != repo_real and not base_real.startswith(repo_real + os.sep):
        if not same_repo(base_real, repo):
            return None                                # ②
        seg_root = os.path.realpath(repo_identity(None, base_real)["repo"] or base_real)   # ①
    seg_gd = _abs_git_dir(None, base_real, g_gd, g_wt)  # ← same as MF-A: base_real already includes hint, do not join again
    if commit_gd and seg_gd and os.path.realpath(seg_gd) != os.path.realpath(commit_gd):
        return None                                    # ③
    return seg_root, base_real


def add_segment_trees(repo: str, sc: dict, cwd: str = "") -> list:
    """The **worktree of each** `git add` segment in this command (deduplicated in order of appearance; only segments really counted into this commit).

    ★ Why the gate needs it (dev-review R5 MF-B, measured **false allow**: unreviewed content really entered the repo): file **content** must be
      taken from "the tree that really staged it" —— with `git add -A` (main tree) + `git --work-tree=<wt> commit`,
      `repo` is the wt chosen by commit but the content comes from the main tree; when same-named files differ between the trees, hashing by `repo` hashes
      **the other one** (which may happen to be reviewed) → allow, while what is committed is the unreviewed one.
      So the content root order of the hook = **trees of add segments → repo → other worktrees of the repo** (see require-dev-review._content_roots)."""
    if not isinstance(sc, dict):
        return []
    commit_gd = None
    if sc.get("commit_cd") is not None:
        commit_gd = _abs_git_dir(sc.get("commit_hint"), resolve_dir(cwd or repo, sc.get("commit_cd")),
                                 sc.get("commit_git_dir"), sc.get("commit_work_tree"))
    out, seen = [], set()
    for g in (sc.get("add_groups") or []):
        if g.get("cd", "") is None or not (g.get("paths") or g.get("all")):
            continue                                   # segments with uncomputable cwd have no definite tree
        placed = _add_group_tree(repo, cwd, g, commit_gd)
        if not placed:
            continue
        rp = os.path.realpath(placed[0])
        if rp not in seen:
            seen.add(rp); out.append(placed[0])
    return out


def target_files(repo: str, sc: dict, cwd: str = "") -> dict:
    """Files this commit will write → {relpath: status} (see the union rule in the header note, strict).
    `cwd` = working directory of that Bash command (payload cwd); used to normalize `git add <path>` pathspecs to the repo root
    (see header note "pathspec base"; omitted = repo root, compatible with old callers)."""
    # ★ All queries carry "the same set as the scanned command" of global options (R3 MF-A: the index follows gitdir, not worktree).
    opts = _index_opts(sc, cwd, repo)
    # ★ And **the same index** (bk-xxxxxxxx: `GIT_INDEX_FILE=…` can only be passed via env; git has no matching option).
    #   With `INDEX_FILE_UNKNOWN`, `query_env` only strips inheritance and sets nothing —— then the file set itself is untrustworthy
    #   and the caller is strict by `index_unknown()` (see require-dev-review).
    #   ★ When the command itself rebuilds the index with `read-tree HEAD`, use a temp index built from HEAD (bk-xxxxxxxx);
    #     criterion and lifecycle are both in `query_index_env` —— do not write another here.
    with query_index_env(repo, sc, cwd, opts) as env:
        return _target_files(repo, sc, cwd, opts, env)


def _target_files(repo: str, sc: dict, cwd: str, opts: list, env: dict) -> dict:
    """Implementation of `target_files`. Split out only so the index lifecycle (`with`) wraps the whole query,
    logic literally unchanged from before the split —— `env` / `opts` computed once by the caller and fed in."""
    out: dict = {}
    repo_real = os.path.realpath(repo)
    # ownership of the index commit really reads (used below to decide whether add segments count; uncomputable → None = dare not claim → strictly counted).
    # ★ Do **not** do this exclusion when the commit segment's cwd is uncomputable (R5 should#2): the gitdir computed from the payload cwd fallback is not the one really used,
    #   using it to exclude add segments = loosening.
    commit_gd = None
    if sc.get("commit_cd") is not None:
        commit_gd = _abs_git_dir(sc.get("commit_hint"), resolve_dir(cwd or repo, sc.get("commit_cd")),
                                 sc.get("commit_git_dir"), sc.get("commit_work_tree"))

    def _add_full(base=None):
        """The whole tree (= real semantics of `git add -A`: independent of cwd, whole repo). `base` = the segment's own worktree (see R4 MF-1)."""
        b = base or repo
        merge_status(out, name_status(b, ["diff", "--name-status", "-z", "HEAD"], opts, env))
        for p in git_names(b, ["ls-files", "--others", "--exclude-standard", "-z"], opts, env):
            out.setdefault(p, "A")

    def _add_spec(specs, base=None):
        b = base or repo
        merge_status(out, name_status(b, ["diff", "--name-status", "-z", "HEAD", "--", *specs], opts, env))
        for p in git_names(b, ["ls-files", "--others", "--exclude-standard", "-z", "--", *specs], opts, env):
            out.setdefault(p, "A")

    # ★ Two sides of `git commit [--] <paths…>` (dev-review R5 M1 + R6 M1/M1b/M2; both spellings mean the same, see commit_specs):
    #   ① **supply**: commits the **worktree content** of these paths without `git add` (tracked only: git itself refuses untracked);
    #   ② **--only limit**: paths in the index **outside** the pathspec are not committed —— so `--cached` must be narrowed by specs too,
    #     or in a shared worktree **files staged by other agents** count into my commit (the receipt gate demands receipts for others' WIP = stuck).
    #   Intersections are always **decided by git** (`-- <specs>`), no string-level path reasoning in Python.
    specs = commit_specs(repo, sc, cwd, opts, env)
    # ★ When this command itself first builds the index with `read-tree HEAD`, `env` has been replaced by `query_index_env` with
    #   one built from HEAD (the "whole repo reported D" fixed by bk-xxxxxxxx), so the three query legs below are right too.
    merge_status(out, name_status(repo, ["diff", "--cached", "--name-status", "-z"], opts, env))
    if sc.get("all_flag"):                             # commit -a → tracked worktree changes (whole repo)
        merge_status(out, name_status(repo, ["diff", "--name-status", "-z", "HEAD"], opts, env))
    if specs:                                          # ① **supply**: tracked worktree changes within the pathspec
        merge_status(out, name_status(repo, ["diff", "--name-status", "-z", "HEAD", "--", *specs], opts, env))
    # ★ `--amend` looks **only at the increment** (staged / worktree changes relative to HEAD), not merged with HEAD's own set (dev-review R3 M3).
    #   Merging HEAD's file set was tried and was wrong in three places: ① the receipt gate demanded re-review of a "message-only amend" (content unchanged)
    #   ② the docs gate blocked a "zero-change amend" (signal inherited from HEAD, justification not) ③ reverse miss: if HEAD carried docs,
    #   `--amend` could slip in brand-new code with zero new docs. Increment only is right in all three and consistent with non-amend commits
    #   (HEAD's set was checked by the same gates at its own commit).

    # `git add …`: accounted **per segment** —— each with its **own** cwd (after tracking `cd`) + its own `-C`,
    # and **only segments inside this repo** count (dev-review R2 M1④⑤: in `git -C /other-repo add -A ; git add lib/x.py && git commit`
    # the first segment must neither count into this repo nor leak its `-C` / add-all semantics to the next —— leaking both bypasses and blocks falsely).
    # ★ realpath both sides before the relative computation: repo comes from `rev-parse --show-toplevel`, already realpath (/private/var/…),
    #   payload cwd is often unresolved (/var/…) —— without unifying, **the same repo** computes `../..` and is wrongly dropped (100% on macOS).
    groups = sc.get("add_groups")
    if groups is None:                                 # backward compatibility entry (external / old calls give only add_paths/add_hint;
        groups = [{"paths": sc.get("add_paths") or [],  # both in-repo hooks pass the full sc, see scan_stream)
                   "hint": sc.get("add_hint"), "cd": "", "all": bool(sc.get("add_all"))}]
    for g in groups:
        paths, unknown_cwd = g.get("paths") or [], g.get("cd", "") is None
        if not paths and not g.get("all"):
            continue
        if unknown_cwd:
            # The segment's cwd is uncomputable (`cd $VAR` / conditional cd / `popd`). **Strict but bounded** (R2 M5: the whole tree would count other agents'
            # untracked WIP → normal commits falsely blocked): a full add is independent of cwd anyway → everything;
            # named pathspecs take the union of "repo-root relative" ∪ "path suffix at any depth".
            if g.get("all"):
                _add_full()
            else:
                # ★ The variable must never be named specs (root bug of R7 M1): that **shadows** the commit `specs` computed above,
                #   making the final --only filter use the wrong set —— wrong both ways (falsely blocks legit commits and misses files that need receipts).
                gspecs = []
                for p in paths:
                    if p.startswith(":"):
                        gspecs.append(p)               # magic pathspec handed to git
                    else:
                        gspecs.extend(suffix_glob_specs(p))
                if gspecs:
                    _add_spec(gspecs)
            continue
        placed = _add_group_tree(repo, cwd, g, commit_gd)
        if placed is None:
            continue                                   # another repo / writes not the commit's index → unrelated
        seg_root, base_real = placed
        if g.get("all"):
            _add_full(seg_root)
        if paths:
            norm_paths = normalize_pathspecs(paths, seg_root, base_real)
            if norm_paths:
                _add_spec(norm_paths, seg_root)
    # ② **--only limit** (R6 M2): `git commit [--] <path>` commits only what the pathspec hits —— paths **outside** it, in the index (or
    #   added by a same-string `git add`), do not enter this commit. So finally filter the whole set by specs; the hit set is **computed by git**
    #   (ls-files covers tracked + untracked, two diffs add deletions), magic pathspec semantics not guessed in Python.
    #   `-i/--include` = whole index ∪ pathspec → no filtering.
    #   Consequence of not doing so (measured): files staged by other agents in a shared worktree count into my commit → the receipt gate wants receipts for
    #   **other people's WIP** (unobtainable = stuck), while `git commit -m x -- <my files>` is exactly the recommended practice for parallel pods.
    #   `--pathspec-from-file` (bk-xxxxxxxx): specs is an **uncomputable** whole-repo placeholder (`:/`) → never narrow with it
    #   (narrowing = dropping files = permissive; `:/` nominally equals the whole repo, but saving these 3 git runs is simpler and harder to get wrong).
    if specs and not sc.get("include") and not sc.get("pathspec_unknown"):
        out = {k: v for k, v in out.items() if k in specs_matched(repo, specs, opts, env)}
    return out


def bare_pathspec_uncertain(sc) -> bool:
    """Does this commit's **bare pathspec** (without `--`) contain an uncomputable one (pure function, no disk, no git).

    ★ Why it exists separately (dev-review must-fix#2): for "bare args all uncomputable" `commit_specs`
      returns `[]`, and `[]` **means the opposite** to its two consumers ——
        · `--only` narrowing of `target_files`: `[]` = no narrowing = computed over the whole index = **superset** = strict ✔
        · `pathspec_covered`: `[]` = "no path sourced from the worktree" ⇒ files in status D **need no receipt**
          ⇒ unreviewed content enters the repo silently ✘ (real git pathspecs **supply**, and those D are written as M)
      ⇒ the two cannot share one `[]`. ⛔ Nor can `commit_specs` go back to `:/`: it is truthy and
      would make legs ③/④ of `require-commit-hygiene` `if commit_specs(...): return None` exempt the whole command.
    Criterion is **the same** as the bare args leg of `commit_specs` (`expand_pathspecs` + same-string assignments), ⛔ do not write another.
    False-block direction, recorded: "the bare token is a ref, not a pathspec" such as `git commit -C "$REF"` also gives True ⇒
    coverage computed over the whole repo ⇒ a few more receipts wanted (one more record), **no deny deadlock**.
    """
    if not isinstance(sc, dict):
        return False
    cands = [a for a in (sc.get("bare_args") or []) if isinstance(a, str)]
    if not cands:
        return False
    _resolved, unresolved = expand_pathspecs(cands, sc.get("assigns"))
    return bool(unresolved)


def pathspec_covered(repo: str, sc: dict, cwd: str = "") -> set:
    """**Paths covered** by this `git commit`'s pathspec (no pathspec → empty set) = "which paths are sourced **from the worktree**".

    Consumer = `require-dev-review._missing_receipts` (bk-xxxxxxxx: status D and not covered = delete only,
    no content enters the repo → no receipt). `opts` (index ownership) computed once here and fed to both sides, so two computations cannot drift."""
    opts = _index_opts(sc, cwd, repo)
    # same index as the scanned command (bk-xxxxxxxx); when the command rebuilds it with read-tree, use a temp index from HEAD
    # (bk-xxxxxxxx —— otherwise `ls-files --cached` returns an empty set from an empty index, coverage shrinks out of nothing = permissive).
    with query_index_env(repo, sc, cwd, opts) as env:
        specs = commit_specs(repo, sc, cwd, opts, env)
        if not specs and bare_pathspec_uncertain(sc):
            # ★ "This command **has** a pathspec, I just cannot compute what it is" ≠ "this command has no pathspec".
            #   In the former, D files are **sourced from the worktree** (git writes them as M) ⇒ receipts required ⇒ coverage over the whole repo.
            #   ⛔ This strictness applies to **this function** only; `commit_specs` still returns `[]` (reason in its comment).
            specs = [":/"]
        return specs_matched(repo, specs, opts, env)


def specs_matched(repo: str, specs, opts=(), env=None) -> set:
    """Path set the pathspecs `specs` hit in **this repo** (tracked + untracked + deletions; empty specs → empty set).

    ★ Single truth (iron rule 5): both consumers must use the same answer ——
      ① the final `--only` narrowing of `target_files` (index entries outside the pathspec are not committed);
      ② `require-dev-review._missing_receipts` judging "is the status D file really sourced **from the worktree** by this commit"
         (bk-xxxxxxxx: a delete-only commit with no content entering should not need receipts).
      The hit set is **always computed by git** (`-- <specs>`), magic pathspec semantics not guessed in Python.
    """
    if not specs:
        return set()
    out = set(git_names(repo, ["ls-files", "-z", "--cached", "--others",
                               "--exclude-standard", "--", *specs], opts, env))
    out |= set(name_status(repo, ["diff", "--cached", "--name-status", "-z", "--", *specs], opts, env).keys())
    out |= set(name_status(repo, ["diff", "--name-status", "-z", "HEAD", "--", *specs], opts, env).keys())
    return out


#: Subcommands whose finishing **is a commit** (with `--continue`, bk-xxxxxxxx) → which gitdir file holds this commit's message
#: (first existing one in order; git uses it when finishing, `--continue` itself takes no `-m`).
CONTINUE_SUBS = ("merge", "cherry-pick", "revert", "rebase")
CONTINUE_MSG_FILES = {"merge": ("MERGE_MSG",), "cherry-pick": ("MERGE_MSG",), "revert": ("MERGE_MSG",),
                      "rebase": ("rebase-merge/message", "rebase-apply/msg", "MERGE_MSG")}


def promote_continue(sc):
    """Treat `git <merge|cherry-pick|revert|rebase> --continue` as a `git commit` (bk-xxxxxxxx) → new dict;
    a `git commit` segment already present / no continue segment / `sc` is None → returned as is.

    ★ Same fields as a commit segment (`commit_hint` / `commit_cd` / `commit_git_dir` / `commit_work_tree` / `commit_index_file`
      / `commit_addr` / `commit_seq`), taking the **last** continue segment; plus `commit_continue = <subcommand>` (`commit_message`
      uses it to read MERGE_MSG and the like in gitdir). No pathspec, no `-a`: finishing commits the whole index.
    ⛔ Only for the two gates that look at **what gets written** ("record review debt / docs sync"); the commit hygiene legs look at the argument shape of `git commit`."""
    if not isinstance(sc, dict) or sc.get("commit") or not sc.get("continue_segs"):
        return sc
    seg = sc["continue_segs"][-1]
    out = dict(sc)
    out.update({"commit": True, "commit_continue": seg["sub"], "commit_hint": seg.get("hint"),
                "commit_cd": seg.get("cd") or "", "commit_git_dir": seg.get("git_dir"),
                "commit_work_tree": seg.get("work_tree"), "commit_index_file": seg.get("index_file"),
                "commit_addr": seg.get("addr"), "commit_seq": seg.get("seq"),
                "commit_segs": list(sc.get("commit_segs") or []) + [
                    {"cd": seg.get("cd") or "", "hint": seg.get("hint"), "git_dir": seg.get("git_dir"),
                     "work_tree": seg.get("work_tree"), "seq": seg.get("seq")}]})
    return out


def _continue_message(repo: str, sub: str) -> str:
    """The message an in-progress merge / cherry-pick / revert / rebase will use when finishing (read from that file in gitdir); unreadable → ""."""
    gd = (git_text(repo, ["rev-parse", "--absolute-git-dir"]) or "").strip()
    if not gd:
        return ""
    for rel in CONTINUE_MSG_FILES.get(sub, ()):
        try:
            with open(os.path.join(gd, rel), encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            continue
    return ""


def commit_message(repo: str, cwd: str, sc: dict) -> str:
    """The message text **explicitly given** to this commit (each `-m`/`--message=` piece + `-F`/`--file=` file content).
    Unreadable → return what was obtained; nothing at all → "" (the caller treats it as "no message", never raises for it).

    ★ `-F <file>` is resolved against the **commit segment's own cwd** (after tracking `cd`; dev-review R2 S4:
      `cd lib && … && git commit -F msg.txt` once failed to read because the file was looked up by payload cwd → a legitimate escape valve falsely blocked).
    ★ `--amend` **does not inherit HEAD's message** (R2 S6): otherwise "first land a commit with `Docs-Sync: n/a — reason`,
      then `--amend --no-edit` in brand-new code" = the escape valve spreads without end, silent exemption. An amend wanting the escape valve must **rewrite the trailer explicitly**
      (`--amend -m "… Docs-Sync: n/a — reason"`). Paired with: `target_files` looks **only at the increment** for amend (HEAD's set not merged in,
      see its comment) → a message-only amend has no signal and is not falsely blocked; an amend slipping in new code is judged as usual."""
    if sc.get("commit_continue"):                  # `<subcommand> --continue`: the message is in gitdir(bk-xxxxxxxx)
        return _continue_message(repo, sc["commit_continue"])
    parts = [x for x in (sc.get("messages") or []) if isinstance(x, str)]
    for path in _message_file_paths(repo, cwd, sc)[0]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                parts.append(fh.read())
        except OSError:
            continue
    return "\n\n".join(parts)


#: **Reason tiers** when `-F <…>` cannot be read (bk-xxxxxxxx). ⛔ The three **have completely different fixes**; lumping them = pointing to the wrong path.
MSGFILE_STDIN = "stdin"            #: `-F -` —— the message comes from stdin, the gate cannot get it
MSGFILE_UNRESOLVED = "unresolved"  #: the path **has no computable literal** (from external env / `$(…)` / same-named variable with several values)
MSGFILE_MISSING = "missing"        #: the path was computed, but **the file is not on disk yet**


def _message_file_paths(repo: str, cwd: str, sc: dict):
    """Each `-F`/`--file` piece → `([locatable absolute paths…], [{raw, why, path} …])`.

    ★ **Variable interpolation must be expanded by same-string assignments** (hit for real; the most common commit practice in this repo): the dev-harnessdev path is
      `M="$SCRATCH/commit-msg-x.txt"; … && git commit -F "$M"` (scratchpad paths are too long, so it almost always goes through a variable).
      Not expanding = the gate cannot read the message ⇒ ① `require-docs-sync` does not see the `Docs-Sync: n/a — <reason>` escape valve
      and exit2s a commit **whose trailer was already written the right way** (measured: `-F <literal>` rc=0, the same message passed as
      `-F "$M"` rc=2); ② the landing reconciliation of `require-dev-review` gets no subject and falls back every time to the weakest
      `single` attribution leg (bk-xxxxxxxx).
    ★ Expansion accepts only a **unique** candidate (`expand_word` giving several = a name assigned several times in the string) —— unsure counts as cannot locate,
      do not read one that "may be this or may be that" to open the escape valve (the allow direction must be certain).
    ★ **⛔ Do not use the hook's own `os.environ` to resolve paths derived from external env such as `-F $SCRATCH/msg.txt`**
      (bk-xxxxxxxx, **measured**, do not reopen the idea). Only two kinds are lexically uncomputable:
      `$(…)` command-substitution derived, and external env; the latter looks like "just look it up in environ". Measured not to hold, each of three is enough:
        ① **the hook's env ≠ the env of the Bash shell** (measured on mac: hook 66 keys / shell 69 keys;
           `CLAUDE_CODE_EXECPATH`/`CLAUDE_CODE_VERSION`/`GIT_EDITOR` are **shell side only**,
           even `PATH` differs) —— those three are **injected by the shell startup snapshot**, `$SCRATCH` has the same mechanism and blind spot;
        ② PreToolUse fires **before** the command runs, so an `export SCRATCH=…` inside it has not executed yet;
        ③ using the wrong file is the **allow** direction for the `require-docs-sync` escape valve (someone else's message taken as your trailer).
      The measuring tool stays in the repo for re-measurement: `bin/hook-env-dump` (off by default, switch `HOOK_ENV_DUMP_DIR` via the repo-root `.env`);
      differences and conclusion in `docs/design/hook-env-dump.md` §3. Scraping env with `ps -ewwo command=`, tried earlier,
      is **untrustworthy** on macOS (argv and env split by spaces on one line; values with spaces yield fake `KEY=VAL`; bk-xxxxxxxx).
    ★ **"Path uncomputable" and "path computed but the file does not exist yet" must be separate** (bk-xxxxxxxx, exit2 hit 3 times in a row):
      PreToolUse judges **before** the command runs, and the recommended dev-harnessdev practice is, in one command,
      `cat > <file> <<EOF … ; git commit -F <file>` —— the file is not written out at that moment. The old implementation also reported this tier as
      "the path has no assignment in this command string" and gave a **dead-end path** (neither a literal path nor a same-string assignment changes "does not exist yet"),
      leaving no way through, while `--no-verify` is globally banned. So tier by `why`; consumers give the right path per tier.
    """
    base_dir = resolve_dir(cwd or repo, sc.get("commit_cd"))
    ok, bad = [], []
    for f in sc.get("message_files") or []:
        if not isinstance(f, str):
            continue
        if f == "-":                                   # `-F -` (stdin) cannot be read
            bad.append({"raw": f, "why": MSGFILE_STDIN, "path": None}); continue
        cand = f
        if not is_literal_path(f):
            vals = expand_word(f, sc.get("assigns"))
            if not vals or len(vals) != 1:             # unknown origin / multiple candidates → path uncomputable
                bad.append({"raw": f, "why": MSGFILE_UNRESOLVED, "path": None}); continue
            cand = vals[0]
        cand = os.path.expanduser(_expand_home(cand))
        path = cand if os.path.isabs(cand) else os.path.join(base_dir, cand)
        if os.path.isfile(path):
            ok.append(path)
        else:                                          # path computed but not on disk yet —— report **raw text** + computed path
            bad.append({"raw": f, "why": MSGFILE_MISSING, "path": path})
    return ok, bad


def resolved_message_files(repo: str, cwd: str, sc: dict) -> list:
    """The absolute paths in `-F <…>` that **can be located** (variables expanded by same-string assignments; the other half of `unresolved_message_files`).

    Consumer = leg ①b of `require-commit-hygiene` (judging "was the message file on disk written by this session") ——
    ⛔ do not write another path parser in the gate: the one in `commithygiene.classify` **does not expand variables**, while the most common
    commit practice here is exactly `-F "$M"`; two criteria drifting apart means "the gate never fires on the most common form".
    """
    return _message_file_paths(repo, cwd, sc)[0]


def message_file_issues(repo: str, cwd: str, sc: dict) -> list:
    """Those in `-F <…>` that **cannot be read** → `[{raw: raw text, why: MSGFILE_*, path: computed absolute path or None}, …]`.

    Consumer = deny text: "cannot judge" must be **said** (otherwise it looks exactly like "you wrote no escape valve" in the output),
    and **different paths must be given by why** —— the fixes of the three tiers do not carry over (bk-xxxxxxxx):
      · `MSGFILE_UNRESOLVED` → put the assignment and commit in one command / write a literal / use `-m`;
      · `MSGFILE_MISSING`    → the file is **not written yet**: write it first with a separate Bash call (or the `Write` tool),
                               commit in the next call (PreToolUse judges before the command runs and cannot see a file this command will write);
      · `MSGFILE_STDIN`      → the gate cannot read stdin; use `-m` or write a file first, then `-F <file>`.
    """
    return _message_file_paths(repo, cwd, sc)[1]


def unresolved_message_files(repo: str, cwd: str, sc: dict) -> list:
    """**Raw-text view** of `message_file_issues` (derived, not a second criterion): the raw text of the `-F`s that cannot be read."""
    return [i["raw"] for i in message_file_issues(repo, cwd, sc)]
