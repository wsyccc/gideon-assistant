# -*- coding: utf-8 -*-
"""Recognize "which files a shell command writes" — for the rules write gate (`hook pre-bash` / `hook codex-pre`).

Why: the write gate used to hang only on the Write/Edit tools; a session once changed backlog.py / cli.py / relay.py
via `python - <<'EOF'` and the gate didn't block it. Recognized forms:

- redirects `>` `>>` `>|` `&>` `>&file` (`2>&1`, `/dev/null` don't count);
- targets of `tee`, `sed -i` / `perl -i`, `cp` / `mv` / `install` / `ln` (into an existing dir = dir/source name), `rm` / `touch` /
  `truncate`, `dd of=`, `patch`;
- `git=True` (domain dev gate only): sources of links (`ln` incl. -s, `cp -l / -s`, `rsync --link-dest`, `link`; writing
  a link = writing its source; relative `ln -s` sources are also resolved against the link's dir); paths of git rm / mv /
  restore / checkout / reset; apply / am / revert / cherry-pick count as the whole worktree, with the worktree decided the
  way git does (`--work-tree` / GIT_WORK_TREE / core.worktree in the git dir config, `docs/design/bash-git-worktree.md`);
  path-based changes under `--icase-pathspecs` / GIT_ICASE_PATHSPECS (except mv) count as the whole worktree; gate file
  names newly carried in with cp -r / mv / rsync / ln -s sources (`new_trees`, `docs/design/bash-copy-carried.md`):
  in-repo source dirs report landing spots per source file name, out-of-repo / unrecognized sources report the landing spot wholesale;
- file-writing calls in inline `python` / `node` / `ruby` code (`-c`, `-`, heredoc);
- `bash -c` / `sh -c` / `bash <<EOF` parsed recursively; `cd dir &&` changes the base of later relative paths.
- Variables: assignments earlier in the same command (`SP=/x; …`, `export SP=/x`) first, then the hook process env (a
  main session's `SP=<scratchpad>; cat > "$SP/a.sql"` was once misblocked as writing repo code).

Writing for sure but target unrecognized (inline scripts, `sed -i` files from stdin, targets with unexpanded variables) ->
returns UNKNOWN; the caller requires the global rules if any dir this command passes through (start, `cd` / `pushd` /
`git -C` targets, `unknown_at`) is inside the repo. Read-only commands (grep / cat / sed -n / git …) return nothing.
Best-effort parsing, not a shell implementation; the last line of defense is still the pre-push full suite.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import stat
from pathlib import Path

UNKNOWN = "<unknown>"          # writing for sure, but where is unrecognized

_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_CONTROL = {"&&", "||", ";", "|", "&", "|&", "(", ")", ";;"}
_REDIR_OUT = {">", ">>", ">|", "&>", "&>>", ">&"}
_REDIR_IN = {"<", "<<", "<<-", "<<<", "<>", "<&"}
_WRAPPERS = {"sudo", "env", "command", "nohup", "time", "nice", "builtin", "exec", "xargs", "quiet-run.sh"}
_INTERP_RE = re.compile(r"(python[\d.]*|gideon-python|node|ruby)")
_SHELL_RE = re.compile(r"(bash|sh|zsh|dash)")
# signs of "writing a file" in inline code
_CODE_WRITE_RE = re.compile(
    r"write_text|write_bytes|\.write\(|\bopen\([^)]*,\s*['\"][rbt]*[wax+][rwabxt+]*['\"]|mode\s*=\s*['\"][rbt]*[wax+]"
    r"|os\.(replace|rename|remove|unlink|truncate)\b|shutil\.(copy|move|rmtree)|\.unlink\(|\.rename\("
    r"|\.touch\(|writeFile|appendFile|renameSync|rmSync|unlinkSync|File\.(write|open)")
_STR_RE = re.compile(r"""(?:'([^'\n]+)'|"([^"\n]+)")""")
_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)
_VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_DECLARE = {"export", "declare", "typeset", "local", "readonly"}
#: git subcommands changing the worktree / index by path arguments (only with `git=True`, for the domain dev gate):
#: every argument is treated as a path (a tree-ish in `checkout HEAD~3 -- x`, branch names land on nonexistent in-repo paths, uncovered -> pass; rather more than less).
_GIT_PATH_SUBS = {"rm", "mv", "restore", "checkout", "reset"}
#: Changing files per patch / commit content, invisible from the command line -> UNKNOWN. pull / rebase / merge / switch
#: aren't included (dispatch wrap-up needs `git pull --rebase` to catch up with origin/main; those are others' landed changes).
_GIT_OPAQUE_SUBS = {"apply", "am", "revert", "cherry-pick", "read-tree", "checkout-index", "update-index"}
#: git global options taking a separate value (the next word is the value, not a subcommand; incl. --config-env / --attr-source)
_GIT_OPTS_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env", "--attr-source",
                      "--super-prefix"}
_GIT_APPLY_READONLY = {"--check", "--stat", "--numstat", "--summary"}
_GIT_RESET_MODES = {"--hard", "--soft", "--mixed", "--merge", "--keep"}


def _split_heredocs(cmd: str) -> tuple[str, list[str]]:
    """Strip heredoc bodies out of the command (a `>` in a body isn't a redirect) -> (remaining command line, [bodies…])."""
    lines = cmd.split("\n")
    out, bodies, i = [], [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in _HEREDOC_RE.finditer(line):
            dash, tag = m.group(1), m.group(3)
            body = []
            while i < len(lines):
                cur = lines[i].lstrip("\t") if dash else lines[i]
                i += 1
                if cur.strip() == tag:
                    break
                body.append(lines[i - 1])
            bodies.append("\n".join(body))
    return "\n".join(out), bodies


def _tokens(cmd: str) -> list[str]:
    cmd = cmd.replace("\\\n", " ")
    cmd = re.sub(r"(?<![\w$&<>])\d+(?=>)", "", cmd)        # fd number of `2>x`: drop it, not an argument
    cmd = cmd.replace("\n", " ; ")
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        return list(lex)
    except ValueError:                                      # unbalanced quotes: fall back to a rough split
        return re.findall(r"&>>|&>|>>|>\||>&|[;&|()<>]+|[^\s;&|()<>]+", cmd)


def _simple_commands(toks: list[str]) -> list[list[str]]:
    cmds, cur = [], []
    for t in toks:
        if t in _CONTROL or set(t) <= set("&|;()") and t:
            if cur:
                cmds.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        cmds.append(cur)
    return cmds


#: Cap on "possible current dirs" in strict mode: every relative cd derives from all candidates; past the cap one
#: "unrecognized" is added and nothing more (consecutive relative cds don't grow exponentially).
_MAX_DIRS = 16


def _expand(word: str, env: dict[str, str] | None) -> str:
    """Expand `$X` / `${X}`: assignments in this command first, then the hook process env; neither -> left as is (-> unrecognized).
    `~` also checks a HOME assigned in this command first (`HOME=<repo>; cd ~` must not use the hook process's home)."""
    def sub(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        if env and name in env:
            return env[name]
        return os.environ.get(name, m.group(0))
    w = _VAR_RE.sub(sub, word)
    if env and "HOME" in env and (w == "~" or w.startswith("~/")):
        return env["HOME"] + w[1:]
    return os.path.expanduser(w)


def _resolve(word: str, cwd: Path | None, env: dict[str, str] | None = None) -> str:
    """cwd = None: the current dir is unrecognized (strict mode `cd` into an unrecognized dir) -> relative paths are unrecognized too; absolute paths still recognized."""
    w = _expand(word, env)
    if "$" in w or "`" in w:
        return UNKNOWN
    p = Path(w)
    if p.is_absolute():
        return str(p)
    return UNKNOWN if cwd is None else str(cwd / p)


def _non_flags(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-") or a == "-"]


def _inline_code(args: list[str], bodies: list[str]) -> str | None:
    """Interpreter arguments -> inline code text; running a script file / -m module -> None."""
    if "-m" in args:
        return None
    if "-c" in args or "-e" in args:
        i = args.index("-c") if "-c" in args else args.index("-e")
        return args[i + 1] if i + 1 < len(args) else ""
    rest = [a for a in args if not a.startswith("-") or a == "-"]
    if not rest or rest[0] == "-":
        return "\n".join(bodies)
    return None


def _code_targets(code: str, cwd: Path | None, rel: set[str] | None = None) -> list[str]:
    """Path literals of file-writing calls in inline code -> targets; rel: if given, records resolutions of relative literals (strict mode computes one per possible dir)."""
    if not _CODE_WRITE_RE.search(code):
        return []
    inside, outside = [], False
    for m in _STR_RE.finditer(code):
        s = m.group(1) or m.group(2)
        if "/" not in s and "." not in s or " " in s or len(s) > 300:
            continue
        r = _resolve(s, cwd)
        if r == UNKNOWN:
            continue
        if Path(s).is_absolute() or s.startswith("~"):
            outside = True
        elif rel is not None:
            rel.add(r)
        inside.append(r)
    if not inside and not outside:
        return [UNKNOWN]
    # with an unrecognized current dir, relative file names (incl. dotless / slashless ones like `Makefile`) are undecidable: don't drop them just because one absolute path was recognized
    return inside + ([UNKNOWN] if cwd is None else [])


def _into(dd: str, src: str, slash_contents: bool) -> tuple[list[str], bool]:
    """Put source src into an existing dir dd -> (certain landing spots, whether to add "anything inside dd") (docs
    `docs/design/bash-copy-contents.md`). Last segment of the source (trailing / removed) is `.` / `..` -> copies the
    source dir's contents straight into dd (measured with GNU cp 9.4: `cp -r a/. d`, `a/./`, `a/sub/..` all write
    d/<contents>; never use Path for the name — it normalizes `a/.` to `a`). slash_contents (cp): a source ending in /
    writes dd/a with GNU but copies contents with BSD / macOS `cp -R a/ d` -> report both (union)."""
    last = src.rstrip("/").rsplit("/", 1)[-1]
    if last in ("", ".", ".."):
        return [], True
    return [str(Path(dd) / last)], slash_contents and src.endswith("/")


#: Cap on names `_contents` lists in dd; beyond it stop listing and add "dd/.*" (can expand to .rules-gate -> the role-record gate blocks; fail closed).
_MAX_NAMES = 512


def _contents(dd: str) -> list[str]:
    """Write targets for "copy anything into dd": dd itself + `dd/*` + every name **already** in dd.
    - `dd/*`: downstream gates already understand the wildcard text (the domain dev gate judges the dir before the
      wildcard as a whole, the coordination gate by the `src/` prefix, the rules write gate by path rules); never report
      dd alone (those three gates don't treat a dir as "any file inside").
    - dd itself: when dd is an ancestor of this repo, `hooks._above_repo` judges the whole repo (`dd/*` literally isn't recognized).
    - existing names listed one by one: copying contents overwrites them — dot-leading ones (bash's `*` excludes them; the
      repo root's `.rules-gate`, which the role-record gate detects in paths), symlinks pointing elsewhere (cp writes
      through existing target links; `_repo_rel` resolves each), rules / feature cards registered by exact path.
      Never report "dd/.*" instead of listing (it can expand to .rules-gate, so copying contents into any dir would be blocked as forging role records).
    - incomplete listing (over `_MAX_NAMES`, dir enterable but not listable / unreadable) -> add "dd/.*" and fail closed;
      dd missing / not a dir -> nothing to overwrite.
    - only (link-followed) regular files / dirs are listed: named pipes / devices / dangling links can't overwrite
      protected content, and listing them makes downstream read them (a `.toml` FIFO under config/ would hang the domain
      dev gate reading registries); `DirEntry.is_file / is_dir` only stat, never open.
    Symlinks / exact paths in subdirs aren't expanded (known limitation, see the docs' "Boundaries")."""
    out, names, dots = [dd, str(Path(dd) / "*")], [], str(Path(dd) / ".*")
    try:
        with os.scandir(dd) as it:
            for k, e in enumerate(it):
                if k >= _MAX_NAMES:     # counts scanned entries (skipped ones too), not kept ones
                    return out + [dots]
                try:
                    if e.is_file() or e.is_dir():
                        names.append(e.name)
                except OSError:         # can't stat (permissions / link loop) -> assume it may be overwritten, list it for downstream
                    names.append(e.name)
    except (FileNotFoundError, NotADirectoryError):
        return out
    except OSError:
        return out + [dots]
    return out + [str(Path(dd) / n) for n in sorted(names)]


def _strips_slashes(rest: list[str]) -> bool:
    """GNU cp's `--strip-trailing-slashes` (incl. unique prefix `--st…`): the source's trailing / is removed, `a/` is `a`; BSD
    cp has no such option (given = GNU) -> no "copy contents" union. Only before `--` (after it, the same name is a source file)."""
    opts = rest[:rest.index("--")] if "--" in rest else rest
    return any(len(a) >= 4 and "--strip-trailing-slashes".startswith(a) for a in opts)


#: Value-taking options (value attached or separate; `cp -tDIR` and the x in `rsync --exclude x src dst` used to be misread):
#: short option letters / long option names. coreutils accepts unique prefixes of long options; rsync (popt) only full names (rsync 3.2.8 reports `--dry-r` as unknown).
_ARG_SHORT = {"cp": "St", "mv": "St", "ln": "St", "install": "Stmog", "rsync": "eBfMT@"}
_ARG_LONG = {
    "cp": ("--suffix", "--target-directory"), "mv": ("--suffix", "--target-directory"),
    "ln": ("--suffix", "--target-directory"),
    "install": ("--suffix", "--target-directory", "--mode", "--owner", "--group", "--strip-program"),
    "rsync": ("--rsh", "--rsync-path", "--filter", "--exclude", "--include", "--exclude-from", "--include-from",
              "--files-from", "--temp-dir", "--compare-dest", "--copy-dest", "--link-dest", "--backup-dir", "--suffix",
              "--chmod", "--chown", "--usermap", "--groupmap", "--max-size", "--min-size", "--max-delete", "--partial-dir",
              "--log-file", "--log-file-format", "--out-format", "--password-file", "--bwlimit", "--timeout", "--contimeout",
              "--port", "--sockopts", "--address", "--compress-choice", "--zc", "--compress-level", "--zl",
              "--skip-compress", "--checksum-choice", "--cc", "--block-size", "--modify-window", "--read-batch",
              "--write-batch", "--only-write-batch", "--protocol", "--iconv", "--info", "--debug", "--remote-option",
              "--copy-as", "--stop-after", "--stop-at", "--max-alloc", "--early-input", "--stderr", "--outbuf",
              "--checksum-seed", "--time-limit"),
}
_NOARG_LONG = {"install": ("--strip",)}    # a prefix of a value-taking long option that takes no value itself: match by full name, never swallow the next word as an abbreviation


def _operands(prog: str, rest: list[str]) -> tuple[list[str], str | None]:
    """Operands of cp / mv / ln / install / rsync and the value of `-t` / `--target-directory` (rsync has no such option; its
    `-t` is --times): values of value-taking options aren't operands; everything after `--` is an operand (incl. ones starting with `-`)."""
    return _parse_args(prog, rest)[:2]


def _flags(prog: str, rest: list[str]) -> tuple[set[str], list[str]]:
    """Short option letters and long option names given before `--` (before `=`; same rule as `_operands`): within a
    bundle, what follows a value-taking letter is its value, not options (`-st./d` = -s -t ./d, `-sS.bak` = -s -S .bak);
    values of value-taking options (-T in `-S -T` is a suffix) and file names after `--` aren't options."""
    return _parse_args(prog, rest)[2:]


def _parse_args(prog: str, rest: list[str]) -> tuple[list[str], str | None, set[str], list[str]]:
    short, longs, noarg = _ARG_SHORT.get(prog, ""), _ARG_LONG.get(prog, ()), _NOARG_LONG.get(prog, ())
    ops: list[str] = []
    letters: set[str] = set()
    names: list[str] = []
    tdir, i = None, 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            ops += rest[i + 1:]
            break
        val = None
        if a.startswith("--"):
            key, eq, v = a.partition("=")
            names.append(key)
            hit = next((n for n in longs if n == key or (prog != "rsync" and len(key) >= 3 and n.startswith(key))), None)
            if hit and key not in noarg:
                val = v if eq else (rest[i + 1] if i + 1 < len(rest) else "")
                i += 0 if eq else 1
                if hit == "--target-directory":
                    tdir = val
        elif a.startswith("-") and a != "-":
            for k, ch in enumerate(a[1:], 1):
                letters.add(ch)
                if ch in short:
                    val = a[k + 1:] or (rest[i + 1] if i + 1 < len(rest) else "")
                    i += 0 if a[k + 1:] else 1
                    if ch == "t" and prog != "rsync":
                        tdir = val
                    break
        else:
            ops.append(a)
        i += 1
    return ops, tdir, letters, names


def _has_long(names: list[str], *full: str) -> bool:
    """A long option from full is given: GNU accepts unique prefixes; too short (`--x`) doesn't count."""
    return any(len(o) > 3 and n.startswith(o) for o in names for n in full)


def _no_target(prog: str, rest: list[str]) -> bool:
    """`-T` / `--no-target-directory` (GNU accepts the unique prefix `--no-t…`): the last operand is the landing spot itself,
    not a dir to put things into. Only options really given before `--` (`_flags`)."""
    letters, names = _flags(prog, rest)
    return "T" in letters or any(len(a) >= 6 and "--no-target-directory".startswith(a) for a in names)


def _copy_dests(prog: str, rest: list[str], res, sure: bool = False,
                places: list[tuple[str, str, str]] | None = None) -> tuple[list[str], list[str]]:
    """Landing spots and sources of cp / mv / install / ln / rsync: `-t dir` / `--target-directory=dir` or the last operand
    (`_operands`). Target is an existing dir (or ends in /) -> dir/source name (only one file goes into the dir; the dir
    isn't replaced — `cp a.md docs/` used to count as changing all of docs/); source is "the dir's contents" (`a/.`;
    cp's `a/` and `-T`) -> "anything in the dir" (`_into` / `_contents`; sure = the claims ledger only wants certain
    targets, not added). A source name with a variable / command substitution -> that source counts as "anything".
    rsync's `src/` is "the dir's contents"; the default mode doesn't expand it (reports the target only). cp follows cp
    semantics (trailing / and `-T` copy contents); for mv / ln / install `-T` means "the target is itself"; ln with a
    single operand = same-named link in the current dir.
    places (strict mode): records (source text, path it lands at, how) per source; `_carried` uses it to compute gate file
    names newly carried in; how "name" = the landing spot's last segment comes from the source name, "into" = the
    source's contents / unrecognized names land directly in it, "self" = the landing spot is the given target; source
    text UNKNOWN = both name and content unrecognized (rsync pulling from a remote, `--files-from`, `--read-batch`)."""
    into_dir, cp = prog != "rsync", prog == "cp"
    ops, tdir = _operands(prog, rest)
    opts = rest[:rest.index("--")] if "--" in rest else rest
    batch = not into_dir and any(a == "--read-batch" or a.startswith("--read-batch=") for a in opts)
    if tdir is not None:
        d, srcs = tdir, [a for a in ops if a != tdir]
    elif batch and ops:                    # rsync --read-batch gives only the target
        d, srcs = ops[-1], []
    elif len(ops) >= 2:
        d, srcs = ops[-1], ops[:-1]
    elif prog == "ln" and ops:
        d, srcs = ".", ops
    else:
        return [], ops
    dd = res(d)
    # `-T` (the target is itself): `cp -rT a d` writes a's contents directly into d = copying contents (reporting only d
    # let the coordination gate's `src/` prefix check miss it); d an existing file -> it; GNU accepts the unique prefix
    # `--no-t…`; cp only (`ln -sfnT` swaps the link itself, don't list the dir it points to). `--parents` (landing = dir/whole source path) isn't expanded; falls back to the dir itself (coarse on purpose)
    no_t = _no_target(prog, rest)
    put = places.append if places is not None and dd != UNKNOWN else (lambda _p: None)
    if not into_dir and re.match(r"[^/]*:", d):
        put = (lambda _p: None)            # rsync pushing to a remote (host:path / rsync://…): nothing lands locally
    elif batch or (not into_dir and any(a == "--files-from" or a.startswith("--files-from=") for a in opts)):
        put((UNKNOWN, dd, "into"))         # names landing here are in the list / batch file, unrecognizable
        put = (lambda _p: None)
    if into_dir and cp and no_t and "--parents" not in rest and dd != UNKNOWN and not sure and not Path(dd).is_file():
        for a in srcs:
            put((a, dd, "self"))
        return _contents(dd), srcs
    keep = "--parents" in rest or no_t
    if into_dir and not keep and dd != UNKNOWN and srcs and (d.endswith("/") or tdir is not None or Path(dd).is_dir()):
        slash_contents = cp and not _strips_slashes(rest)
        outs, inside = [], False
        for a in srcs:
            if "$" in a or "`" in a:       # unrecognized source name -> any name in dd; other sources' certain landing spots still count
                inside = True
                put((a, dd, "into"))
                continue
            exact, more = _into(dd, a, slash_contents)
            outs += [] if (sure and more) else exact   # claims ledger: a source ending in / lands differently on GNU / BSD, so not certain
            inside |= more
            for x in exact:
                put((a, x, "name"))
            if more:
                put((a, dd, "into"))
        return list(dict.fromkeys(outs + (_contents(dd) if inside and not sure else []))), srcs
    alone = len(srcs) == 1 and not d.endswith("/") and dd != UNKNOWN and not Path(dd).is_dir()
    for a in srcs:
        var = "$" in a or "`" in a
        if not into_dir:                   # rsync: `src/` / `src/.` = contents land in dd, otherwise dd/source name (also when dd doesn't exist)
            last = a.rstrip("/").rsplit("/", 1)[-1]
            if var or re.match(r"[^/]*:", a):
                put((UNKNOWN, dd, "into"))  # pulling from a remote: both name and content unrecognizable (used to be joined into a local path and pass on zero glob matches)
            elif a.endswith("/") or last in ("", ".", ".."):
                put((a, dd, "into"))
            else:
                # single source, target not an existing dir: renamed to dd, or possibly dd/source name (dd created earlier in the
                # same command) -> both count ("a plain file only renames" was withdrawn: `mkdir d && rsync conftest.py d` slipped through)
                if alone:
                    put((a, dd, "self"))
                put((a, str(Path(dd) / last), "name"))
        elif "--parents" in rest:          # cp --parents: dd/whole source path
            put((a, dd, "into") if var else (a, str(Path(dd) / a.lstrip("/")), "name"))
        else:                              # rename (target not an existing dir) / mv, ln -T: the landing spot is dd
            put((a, dd, "self"))
    return [dd], srcs


#: Strict mode "gate file names newly carried in with the source" (docs `docs/design/bash-copy-carried.md`): cap on entries
#: scanned in an in-repo source dir; beyond it, reported wholesale as incomplete; same cap for wildcard expansions.
_MAX_SCAN = 2048
#: In-repo prefixes where writes skip the gate (= what `hooks._repo_rel` strips; reconciled by `test_bash_carried_ungated_matches_repo_rel`): sources here are uncontrolled.
_UNGATED = (".rules-gate", ".venv", ".git/")
_GLOB_CH = re.compile(r"[*?\[{]")


def _carries(prog: str, rest: list[str]) -> tuple[bool, bool]:
    """cp / mv / ln / link / rsync / install -> (can place a whole dir or a symlink, places a symlink pointing at the source).
    Only options before `--`; bundled short options read letter by letter, long options by unique prefix (GNU); lenient: misreading as recursive only costs an extra scan. Non-recursive cp (copies contents through links) / install only place regular files."""
    short, longs = _flags(prog, rest)

    def has(*names: str) -> bool:
        return _has_long(longs, *names)
    if prog == "mv":
        return True, False
    if prog in ("ln", "link"):             # hard links can also place a symlink itself (GNU ln defaults to -P)
        live = prog == "ln" and ("s" in short or has("--symbolic"))
        return True, live
    if prog == "cp":                       # -d / -P don't follow links: the copy is still a link; -s creates a link pointing at the source
        live = "s" in short or has("--symbolic-link")
        return live or bool(short & set("rRadP")) or has("--recursive", "--archive", "--no-dereference"), live
    if prog == "rsync":                    # -l: links copied as links; -d: copies top-level files without recursing; -R is --relative
        return bool(short & set("rald")) or has("--recursive", "--archive", "--links", "--dirs"), False
    return False, False


def _controlled(p: str | Path, top: Path) -> bool:
    """p (link-resolved) is inside the worktree top and not where writes skip the gate — content there can only change through gated writes."""
    try:
        rel = str(Path(p).resolve().relative_to(top.resolve()))
    except (ValueError, OSError, RuntimeError):
        return False
    return not (rel.startswith(_UNGATED) or rel == ".git")


def _entry(p: str | Path) -> Path:
    """Real path of the entry itself: parents resolved through links, but a trailing symlink isn't followed (mv / ln -T replace
    this entry, not what it points to; an in-repo link pointing outside replaced by a whole dir used to be judged by its outside target and missed)."""
    q = Path(p)
    return q.resolve() if q.name in ("", ".", "..") else q.parent.resolve() / q.name


def _touches(land: str, root: Path) -> bool:
    """The landing spot is inside root, is root, or is its ancestor (ancestor dirs reported wholesale -> callers judge the whole
    repo). Both the entry itself and the link-followed path count (an outside dir link pointing into the repo as landing spot: copying contents writes inside)."""
    try:
        r = root.resolve()
        forms = {_entry(land), Path(land).resolve()}
    except (OSError, RuntimeError, ValueError):
        return True
    return any(lp == r or r in lp.parents or lp in r.parents for lp in forms)


def _linked_below(land: str, path: str) -> bool:
    """Which existing level between land and path (incl. land, excl. path) is a symlink: rsync replaces it with a real dir
    inside the repo by default, cp writes through it elsewhere — landing spots can't be judged by path (scanned conftest.py landing spots got resolved outside by downstream and dropped)."""
    q = Path(land)
    if os.path.islink(q):
        return True
    for part in Path(path).relative_to(land).parts[:-1]:
        q = q / part
        if os.path.islink(q):
            return True
    return False


def _spellings(p: str) -> set[str]:
    """Equivalent spellings of a path: literal normalization (`a/../b`) and the link-resolved one; both count when comparing "touched or not"."""
    out = {os.path.normpath(p)}
    try:
        out.add(os.path.realpath(p))
    except (OSError, ValueError):
        pass
    return out


def _related(src: str, prior: list[str]) -> bool:
    """A write target recognized earlier in the same command touched src (is it, is under it, or it is under that target), or an earlier write was unrecognized."""
    if UNKNOWN in prior:
        return True
    ss = _spellings(src)
    for t in prior:
        for a in _spellings(t):
            for s in ss:
                if a == s or a.startswith(s.rstrip("/") + "/") or s.startswith(a.rstrip("/") + "/"):
                    return True
    return False


def _scan(src: str, land: str, names: tuple[str, ...]) -> tuple[list[str], bool]:
    """In-repo source dir src lands as land: entries named like gate files -> the corresponding paths under land; incomplete
    scan (over `_MAX_SCAN`, unreadable) or symlinks inside (cp -r / mv copy them as links verbatim; relative ones point
    elsewhere after landing and their target can change any time) -> undecidable (second return value). Lists and counts
    as it goes (never os.walk, which lists a whole level first; big dirs would push the hook past its timeout)."""
    out: list[str] = []
    n, stack = 0, [src]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    n += 1
                    if n > _MAX_SCAN or e.is_symlink():
                        return out, True
                    if e.name in names:
                        out.append(str(Path(land) / os.path.relpath(e.path, src)))
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
        except OSError:
            return out, True
    return out, False


def _glob_one(d: str, seg: str, dots: bool) -> list[str] | None:
    """Entries in dir d whose name matches seg (bash semantics: `*` / `?` don't match dot-leading names unless seg starts with
    a dot or dots); lists and counts as it goes; over `_MAX_SCAN` or unlistable -> None (never glob.iglob, which lists every non-match before the first match)."""
    out: list[str] = []
    try:
        with os.scandir(d) as it:
            for k, e in enumerate(it):
                if k >= _MAX_SCAN:
                    return None
                if e.name.startswith(".") and not (dots or seg.startswith(".")):
                    continue
                if fnmatch.fnmatchcase(e.name, seg):
                    out.append(os.path.join(d, e.name))
    except FileNotFoundError:
        return []
    except OSError:
        return None
    return out


def _carried(src: str, land: str, kind: str, top: Path, names: tuple[str, ...], dir_ok: bool, live: bool,
             prior: list[str], expand: bool = True) -> tuple[list[str], list[str]]:
    """(Strict mode) source src (resolved; UNKNOWN = unrecognized) lands as land (kind as in `_copy_dests` places) ->
    (landing spots of gate files newly carried in, landing spots to report wholesale). dir_ok / live as in `_carries`;
    prior = write targets recognized earlier in the same command.
    - unrecognized sources: ones that can place dirs -> report land wholesale; file-only ones -> wholesale only when the name is unrecognized (kind "into").
    - wildcards: prefix dir controlled -> expand and judge each (report names that are gate file names; expand even if a
      literal file exists — bash doesn't care); uncontrolled -> report wholesale if it can place dirs or its last segment
      can match a gate file name. Expansion counts and stops (cap `_MAX_SCAN`).
    - file-only (non-recursive cp / install): literal source names are already in the landing spot; downstream recognizes them by name; nothing here.
    - missing / unreadable -> wholesale (maybe a dir or link created earlier in the same command); symlinks -> wholesale
      (copied / moved / hard-linked they stay links whose relative target changes after landing and whose content can
      change any time; the repo registers no symlinks); dirs -> scanned if controlled (`_scan`), wholesale otherwise;
      out-of-repo plain files -> wholesale only if a link pointing at it is created, or it was touched earlier (may have been replaced by a dir)."""
    if src == UNKNOWN:
        return [], [land] if (dir_ok or kind == "into") else []
    if expand and _GLOB_CH.search(src):
        braces = "{" in src
        pat = re.sub(r"\{[^}]*\}", "*", src)          # braces judged as * leniently, and * also matches dot-leading names (`{.pytest.ini,x}`)
        tail = kind == "name" and bool(_GLOB_CH.search(Path(src).name))
        at = str(Path(land).parent) if tail else land  # name unrecognized too -> report its containing dir wholesale
        hd, seg = os.path.split(pat)
        if _GLOB_CH.search(hd) or not _controlled(hd or "/", top):   # only wildcards in the last segment are expanded; ones in middle segments count as unrecognized
            could = dir_ok or (tail and any(fnmatch.fnmatchcase(n, Path(pat).name) for n in names))
            return [], [at] if could else []
        hits = _glob_one(hd or "/", seg, braces)
        if hits is None:
            return [], [at]
        if os.path.lexists(src) and src not in hits:   # quoted means exactly that literal (quotes aren't visible after splitting; count both)
            hits.append(src)
        extra, marks = [], []
        for h in sorted(hits):
            sub = str(Path(land).parent / Path(h).name) if tail else land
            e, k = _carried(h, sub, kind, top, names, dir_ok, live, prior, expand=False)
            extra += e + ([sub] if tail and Path(h).name in names else [])
            marks += k
        return extra, marks
    if not dir_ok:
        return [], []
    try:
        st = os.lstat(src)
    except (OSError, ValueError):
        return [], [land]
    if stat.S_ISLNK(st.st_mode):
        return [], [land]
    if stat.S_ISDIR(st.st_mode):
        if not _controlled(src, top):
            return [], [land]
        extra, bad = _scan(src, land, names)
        return extra, [land] if bad or any(_linked_below(land, x) for x in extra) else []
    if stat.S_ISREG(st.st_mode) and not _controlled(src, top) and (live or _related(src, prior)):
        return [], [land]
    return [], []


#: All long options of GNU ln (coreutils 9.4): unique prefixes accepted as getopt_long does (`--r` is --relative).
_LN_LONG = ("--backup", "--directory", "--force", "--interactive", "--logical", "--no-dereference", "--physical",
            "--relative", "--symbolic", "--suffix", "--target-directory", "--no-target-directory", "--verbose",
            "--help", "--version")


def _ln_long(names: list[str], full: str) -> bool:
    """ln was given long option full: the full name, or just its unique prefix (ambiguous ones make ln itself fail without running; not counted)."""
    return any(o == full or (len(o) > 2 and full.startswith(o) and [n for n in _LN_LONG if n.startswith(o)] == [full])
               for o in names)


def _symlink_homes(rest: list[str]) -> list[str]:
    """Which dir the link created by `ln -s` lives in (rest already variable-expanded; returns raw text, not yet resolved
    against the current dir; "" = current dir; UNKNOWN = unrecognized): `-t dir` is it; a single operand = the current dir;
    two or more sources = the last operand must be a dir and the link lives in it; one source + target: if the target is a
    dir (existing, ending in /, or mkdir'ed earlier in the same command) the link lives in it, otherwise it's the new link
    name in its parent — the hook runs before the whole command, so count both (lenient; don't pick by the disk state at
    hook time); `-T` counts only the parent; a last segment of . / .. counts only itself."""
    ops, tdir = _operands("ln", rest)
    if tdir is None and len(ops) < 2:
        return [""]
    d = tdir if tdir is not None else ops[-1]
    if "$" in d or "`" in d:
        return [UNKNOWN]
    if tdir is not None or sum(1 for a in ops[:-1] if "$" not in a and "`" not in a) > 1:
        return [d]                         # an unrecognized variable may be an option / expand to nothing; not counted as a source
    last = d.rstrip("/").rsplit("/", 1)[-1]
    homes = [] if _no_target("ln", rest) and not d.endswith("/") else [d]
    if not d.endswith("/") and last not in ("", ".", ".."):
        homes.append(os.path.dirname(d))
    return homes or [d]


def _redirected(home: str, prior: list[str]) -> bool:
    """An earlier write in the same command touched home itself or its ancestor — it may have created / replaced a dir
    symlink on the path (`ln -sfn X d && ln -s ../a d/x`), so resolving link dirs from the disk at hook time doesn't count; an earlier unrecognized write counts too."""
    if UNKNOWN in prior:
        return True
    hs = _spellings(home)
    return any(h == a or h.startswith(a.rstrip("/") + "/") for t in prior for a in _spellings(t) for h in hs)


def _hardlink_sources(prog: str, rest: list[str], srcs: list[str], dests: list[str], res,
                      env: dict[str, str] | None = None, base: Path | None = None,
                      prior: list[str] | None = None) -> list[str]:
    """A link is created, so writing the link = writing the source: sources of `ln` (symlinks too — created and then
    written in the same command, the link doesn't exist yet at hook time), sources of `cp -l|--link` /
    `cp -s|--symbolic-link`, `rsync --link-dest[=]dir` (relative paths relative to the target dir as rsync does, plus one
    relative to the current dir, leniently). Options are recognized after variable expansion (`F=-s; ln $F …`); an
    unrecognized variable may be -s (-r isn't trusted). Relative `ln -s` sources resolve against **the link's dir** (GNU
    ln 9.4 measured): one per possible link dir from `_symlink_homes`, joined from raw text (relative link dirs still
    derive per possible current dir via res); if that dir or its ancestor was touched by an earlier write in the same
    command (base = current dir, prior = earlier recognized targets) -> also report UNKNOWN (`_redirected`). The one
    relative to the current dir is kept too (hard links use the current dir; `ln -sr` / `--relative` sources convert
    from the current dir, not the link dir). GNU only allows relative `cp -s` sources in the current dir ("can make
    relative symbolic links only in current directory"), so the current dir is right. Joined paths aren't literally
    normpath'ed: downstream `_repo_rel` / samefile resolve real paths (through dir symlinks, then .., as the kernel does)."""
    erest = [_expand(a, env) for a in rest]
    vague = any("$" in a or "`" in a for a in erest)
    flags = [a for a in erest if a.startswith("-") and not a.startswith("--")]
    if prog == "ln":
        out = [res(a) for a in srcs]
        letters, names = _flags(prog, erest)
        sym = vague or "s" in letters or _ln_long(names, "--symbolic")
        if sym and (vague or not ("r" in letters or _ln_long(names, "--relative"))):
            ops, tdir = _operands(prog, erest)
            rel = [a for a in (ops if tdir is not None else (ops[:-1] or ops))
                   if "$" not in a and "`" not in a and not os.path.isabs(a)]   # unrecognized / absolute: the current-dir one is it
            for h in (_symlink_homes(erest) if rel else []):  # one per command (recomputing per source grew quadratically)
                if h == UNKNOWN:
                    out.append(UNKNOWN)
                    continue
                out += [res(os.path.join(h, a)) for a in rel]
                if _redirected(_resolve(h or ".", base, env), prior or []):
                    out.append(UNKNOWN)
        return list(dict.fromkeys(out))
    if prog == "cp" and ({"--link", "--symbolic-link"} & set(erest) or any(set(a[1:]) & {"l", "s"} for a in flags)):
        return [res(a) for a in srcs]
    if prog == "rsync":
        vals = [a.split("=", 1)[1] for a in rest if a.startswith("--link-dest=")]
        vals += [rest[k + 1] for k, a in enumerate(rest) if a == "--link-dest" and k + 1 < len(rest)]
        out = [res(v) for v in vals]
        out += [str(Path(d) / v) for v in vals if not v.startswith("/") for d in dests if d != UNKNOWN]
        return out
    return []


def _sed_files(prog: str, rest: list[str]) -> list[str]:
    """File arguments of `sed -i` / `perl -i`: skip values of `-e` / `-f` / `--expression` / `--file`; without `-e` / `-f` the first non-option is the script."""
    out, skip, script_given = [], False, False
    for a in rest:
        if skip:
            skip = False
        elif a in ("--expression", "--file"):
            skip = script_given = True
        elif a.startswith(("--expression=", "--file=")):
            script_given = True
        elif a.startswith("-") and not a.startswith("--") and a != "-":
            for k, ch in enumerate(a[1:]):         # short options read one by one: after -i comes the backup suffix; what follows -e / -f directly is the value, at the end of the bundle the value is the next word
                if ch == "i":
                    break
                if ch in "ef":
                    script_given, skip = True, k == len(a) - 2
                    break
        elif not a.startswith("-") or a == "-":
            out.append(a)
    return out if script_given else out[1:]


def _chdir(prog: str, rest: list[str], cwd: Path | None, stack: list[Path | None], res,
           home: str, env: dict[str, str]) -> tuple[Path | None, list[Path | None]]:
    """`cd` / `pushd` / `popd` / `dirs` with bash semantics (assumed to succeed) -> (new current dir, dir stack); unrecognized
    = None. The end of stack = bash `dirs` item 1 (the one below the current dir). `pushd -n` only pushes without changing
    dir (bash resolves relative dirs only at popd -> recorded as unrecognized); `+N` / `-N` rotations and `popd` with
    arguments deleting other stack items -> dir and stack unrecognized; home is the HOME this command sees (empty = `cd` stays put)."""
    flags = [a for a in rest if a.startswith("-") and a != "-"]
    dest = _non_flags(rest)
    if prog == "dirs":
        return cwd, ([] if any("c" in f for f in flags) else stack)
    if prog == "cd":
        if not dest:
            if home == "":
                return cwd, stack
            return (Path(home) if "$" not in home and os.path.isabs(home) else None), stack
        r = UNKNOWN if dest[0] == "-" else res(dest[0])
        return (None if r == UNKNOWN else Path(r)), stack
    rot = any(f != "-n" for f in flags) or bool(dest and re.fullmatch(r"\+\d+", dest[0]))
    if prog == "popd":
        if rot or dest:
            return None, [None] * max(len(stack) - 1, 0)
        if flags:                      # popd -n: only removes item 1, no dir change
            return cwd, stack[:-1]
        return (stack[-1], stack[:-1]) if stack else (None, [])
    if rot:
        return None, [None] * (len(stack) + 1)
    if not dest:                       # pushd without a dir = swap with item 1
        return (stack[-1], stack[:-1] + [cwd]) if stack else (cwd, stack)
    if flags:                          # pushd -n dir: push only; relative ones resolve against the dir current at popd
        a = _resolve(dest[0], None, env)
        return cwd, stack + [None if a == UNKNOWN else Path(a)]
    r = res(dest[0])
    return (None if r == UNKNOWN else Path(r)), stack + [cwd]


def _git_top(base: Path) -> Path:
    """Root of the git worktree containing base (look upward for a `.git` file / dir; git isn't run); none found -> base."""
    for p in (base, *base.parents):
        if (p / ".git").exists():
            return p
    return base


_UNREAD = object()                     # `_read_small`: the file exists but couldn't be read fully (not a regular file / too big / read error)


def _read_small(p: Path, limit: int = 4 << 20):
    """Read a small regular file (git config / `.git` pointer / commondir) -> text; missing -> None; present but not fully
    readable (FIFO / device / over limit / read error) -> `_UNREAD` (callers treat it as unrecognized, never as absent: the
    effective core.worktree may sit in the truncated second half). Opened non-blocking (a FIFO must not hang the hook until the CLI times out = pass); never raises (exceptions in hooks fail open)."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return _UNREAD
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return _UNREAD
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return _UNREAD if len(data) > limit else data.decode("utf-8", "replace")
    except OSError:
        return _UNREAD
    finally:
        os.close(fd)


def _gitfile(p: Path) -> Path | None:
    """git dir candidate -> real git dir: a `gitdir: X` pointer file (a `.git` file, or `--git-dir` / GIT_DIR pointing at it) is
    followed (relative to the pointer file's dir); a dir / missing -> as is; pointer not fully readable -> None (unrecognized)."""
    if p.is_dir() or not p.exists():
        return p
    text = _read_small(p)
    if text is _UNREAD:
        return None
    m = re.match(r"gitdir:\s*(.+)", (text or "").strip())
    if not m:
        return p
    q = Path(m.group(1).strip())
    return q if q.is_absolute() else p.parent / q


def _git_dir_of(top: Path) -> Path | None:
    """Worktree root found -> its git dir (the `.git` dir, or what the `gitdir:` in a `.git` file points to); none / unrecognized -> None."""
    g = top / ".git"
    return _gitfile(g) if g.exists() else None


_CFG_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]*")


def _cfg_skip_line(text: str, i: int) -> int:
    j = text.find("\n", i)
    return len(text) if j < 0 else j + 1


def _cfg_parse_value(text: str, i: int) -> tuple[str, int]:
    """Read one value the way git's config.c parse_value does (from after `=`) -> (value, position after the newline):
    whitespace outside quotes collapsed and trimmed; `"` toggles quoting; `\\` escapes (`\\n` `\\t` `\\b`), `\\` + newline =
    continuation; outside quotes `#` / `;` starts a comment, and a backslash inside a comment does **not** continue (joining continuations per physical line first would swallow the line after a comment)."""
    out: list[str] = []
    quote = comment = False
    space = 0
    n = len(text)
    while i < n:
        c = text[i]
        i += 1
        if c == "\n":
            break
        if comment:
            continue
        if c in " \t\r\f\v" and not quote:
            space += 1 if out else 0
            continue
        if c in "#;" and not quote:
            comment = True
            continue
        out.append(" " * space)
        space = 0
        if c == "\\":
            d = text[i] if i < n else ""
            i += 1
            if d == "\r" and i < n and text[i] == "\n":
                i += 1
                continue
            if d == "\n":
                continue
            out.append({"t": "\t", "b": "\b", "n": "\n"}.get(d, d))
        elif c == '"':
            quote = not quote
        else:
            out.append(c)
    return "".join(out), i


def _cfg_core_worktrees(text: str) -> list[str]:
    """All values of `[core] worktree` in config text (later ones override earlier; all count). Walks characters per git's
    syntax: leading BOM, line comments, section headers (quoted subsections; `[core "x"]` is core.x.* and doesn't count), keys after a header on the same line, values via `_cfg_parse_value`. Unrecognized lines are skipped."""
    text = text.removeprefix("\ufeff")
    vals: list[str] = []
    sect, i, n = "", 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t\r\n\f\v":
            i += 1
        elif c in "#;":
            i = _cfg_skip_line(text, i)
        elif c == "[":
            j, quote = i + 1, False
            while j < n and text[j] != "\n" and (quote or text[j] != "]"):
                if text[j] == "\\" and quote:
                    j += 1
                elif text[j] == '"':
                    quote = not quote
                j += 1
            m = re.fullmatch(r'\s*([A-Za-z0-9.-]+)\s*("(?:[^"\\]|\\.)*")?\s*', text[i + 1:j])
            sect = (m.group(1).lower() + ('"' if m.group(2) else "")) if m else "?"
            i = j + 1 if j < n and text[j] == "]" else _cfg_skip_line(text, j)
        else:
            m = _CFG_KEY_RE.match(text, i)
            if not m:
                i = _cfg_skip_line(text, i)
                continue
            i = m.end()
            while i < n and text[i] in " \t":
                i += 1
            if i < n and text[i] == "=":
                v, i = _cfg_parse_value(text, i + 1)
                if sect == "core" and m.group(0).lower() == "worktree" and v:
                    vals.append(v)
            else:
                i = _cfg_skip_line(text, i)
    return vals


def _git_commons(gitdir: Path, env: dict[str, str]) -> list[Path] | None:
    """git dir + its commondir (linked worktree) + `GIT_COMMON_DIR` -> where config is read; commondir not fully readable -> None."""
    commons = [gitdir]
    common = _read_small(gitdir / "commondir")
    if common is _UNREAD:
        return None
    if (common or "").strip():
        commons.append(gitdir / common.strip())           # an absolute path replaces it directly with `/`
    cdir = env.get("GIT_COMMON_DIR", os.environ.get("GIT_COMMON_DIR", ""))
    if cdir:
        commons.append(Path(cdir))
    return list(dict.fromkeys(commons))


def _cfg_worktrees(gitdir: Path, env: dict[str, str]) -> list[Path | None]:
    """`core.worktree` from the git dir's config -> [worktrees…] (relative values resolve against the git dir; not fully
    readable = None, unrecognized). git only reads it from config files (not `-c core.worktree=` / include; measured on
    git 2.43); whether linked worktrees apply the shared config and when `config.worktree` takes effect differ between
    versions -> read both `config` and `config.worktree` under `_git_commons` and count all (callers also add the tree used
    without the setting, leniently). Never raises: errors -> [None]."""
    try:
        commons = _git_commons(gitdir, env)
        if commons is None:
            return [None]
        out: list[Path | None] = []
        for d in commons:
            for name in ("config", "config.worktree"):
                text = _read_small(d / name)
                if text is _UNREAD:
                    out.append(None)
                    continue
                for v in _cfg_core_worktrees(text or ""):
                    v = os.path.expanduser(v)
                    out.append(Path(v) if os.path.isabs(v) else (gitdir / v).resolve())
        return out
    except Exception:  # undecidable means unrecognized; never let exceptions reach the hook entry (fail-open would pass the whole command)
        return [None]


def _inside(p: Path, top: Path) -> bool:
    """p is inside top (equality included; compared by real path, as git decides whether the cwd is in the worktree)."""
    try:
        p.resolve().relative_to(top.resolve())
        return True
    except (ValueError, OSError, RuntimeError):
        return False


def _forms(p: str | Path) -> list[Path]:
    """Literal normalized form of a path + its real path (writes through dir symlinks are recognized too)."""
    out = [Path(os.path.normpath(p))]
    try:
        out.append(Path(p).resolve())
    except (OSError, RuntimeError, ValueError):
        pass
    return list(dict.fromkeys(out))


def _touches_git_dir(prior: list[str], gitdirs: list[Path], base: Path | None) -> bool:
    """An earlier part of the same command already wrote / may have created the git dir or commondir used by this git
    (`cp x <git dir>/config`, `echo >> .git/config`, `cp -r …/.git <dir>/`, `git config -f <git dir>/config …`; literal and
    real paths compared) -> the config the hook reads now doesn't count (config changed before running git isn't written yet at hook time)."""
    gs = [f for g in gitdirs for f in _forms(g)]
    bs = [] if base is None else _forms(base)
    for t in prior:
        if t == UNKNOWN:
            continue
        for p in _forms(t):
            if any(p == g or g in p.parents or p in g.parents for g in gs):
                return True
            if ".git" in p.parts:               # the found .git (counts even if not created yet): its dir is base or an ancestor of base
                top = Path(*p.parts[:p.parts.index(".git")])
                if any(top == b or top in b.parents for b in bs):
                    return True
    return False


def _work_trees(base: Path | None, opt: dict[str, str], env: dict[str, str], pre: dict[str, str],
                prior: list[str]) -> list[Path | None]:
    """Which worktrees this git really uses (possibly several -> all count; unrecognized = None). git's precedence:
    `--work-tree` > GIT_WORK_TREE > core.worktree in the git dir config > with an explicit git dir (`--git-dir` / GIT_DIR)
    the current dir / otherwise the dir of the `.git` found upward. Only the first two are certain: a prefix assignment
    (`GIT_WORK_TREE=x git …`) counts only that tree; values assigned earlier in this command / inherited from the hook
    process env / after a wrapper that may clear the env (moved into env by the caller) may be unset -> the later ones are
    added too. Anything derived from config always also adds "the tree used without the setting" (whether linked
    worktrees apply the shared config; `--unset` in the same command). `.git` is searched by both literal and real path
    (git uses getcwd's real path; parents differ when entering via a symlink). Relative `--work-tree` / `--git-dir` / env
    values resolve against the dir after all `-C`s (git chdirs while parsing options, before setting up the worktree)."""
    def at(v: str) -> Path | None:
        r = _resolve(v, base, env)
        return None if r == UNKNOWN else Path(r)

    def var(k: str) -> tuple[str, bool]:
        return (pre[k], True) if k in pre else (env.get(k, os.environ.get(k, "")), False)

    if "--work-tree" in opt:
        return [at(opt["--work-tree"])]
    wt, sure = var("GIT_WORK_TREE")
    out: list[Path | None] = [at(wt)] if wt else []
    if wt and sure:
        return out
    cenv = {**env, **pre}
    gd, gsure = (opt["--git-dir"], True) if "--git-dir" in opt else var("GIT_DIR")
    gitdirs: list[Path] = []
    if gd:
        g = at(gd)
        g = None if g is None else _gitfile(g)
        if g is None:
            out.append(None)
        else:
            gitdirs.append(g)
            out += [*_cfg_worktrees(g, cenv), base]
    if not (gd and gsure):
        bases: list[Path | None] = [base]
        if base is not None:
            try:
                bases.append(base.resolve())
            except (OSError, RuntimeError, ValueError):
                bases.append(None)
        for b in dict.fromkeys(bases):
            top = None if b is None else _git_top(b)
            g = None if top is None else _git_dir_of(top)
            if g is not None:
                gitdirs.append(g)
                out += _cfg_worktrees(g, cenv)
            elif top is not None and (top / ".git").exists():
                out.append(None)                # `.git` exists, pointer not fully readable
            out.append(top)
    commons = [c for g in gitdirs for c in (_git_commons(g, cenv) or [g])]
    if _touches_git_dir(prior, commons, base):
        out.append(None)
    return list(dict.fromkeys(out))


#: `git config` forms that write a config file even without a value
_GIT_CONFIG_WRITE = {"--unset", "--unset-all", "--add", "--replace-all", "--remove-section", "--rename-section", "-e", "--edit",
                     "set", "unset", "rename-section", "remove-section", "edit"}
#: `git config` read-only forms (write no config file)
_GIT_CONFIG_READ = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool", "-l",
                    "--list", "get", "list"}
#: `git config` options taking a separate value (the value isn't a key / value; `--type bool`'s bool used to be taken as a positional)
_GIT_CONFIG_OPT_ARG = {"--type", "--default", "--comment", "--value", "--blob"}


def _config_targets(args: list[str], base: Path | None, env: dict[str, str]) -> list[str]:
    """Write targets of `git config …`:
    - `--file X` / `-f X` / `-fX`: writes X itself (any non-read form; if X is exactly some git dir's config, later git calls are caught by `_touches_git_dir`);
    - writing this repo's config to set core.worktree: later git calls use that tree as the worktree (not yet written at hook
      time, unreadable) -> target = that tree (absolute value) / UNKNOWN (relative values resolve against the git dir,
      undecidable); `--edit` / `--rename-section` (renaming another section to core) unrecognized -> UNKNOWN;
    - reads / other keys -> []."""
    fl, k = None, 0
    pos: list[str] = []
    while k < len(args):
        a = args[k]
        if a in ("-f", "--file") or a in _GIT_CONFIG_OPT_ARG:
            if a in ("-f", "--file") and k + 1 < len(args):
                fl = args[k + 1]
            k += 2
            continue
        if a.startswith("--file="):
            fl = a.split("=", 1)[1]
        elif a.startswith("-f") and not a.startswith("--") and len(a) > 2:
            fl = a[2:]                                   # attached `-fpath`
        elif not a.startswith("-"):
            pos.append(a)
        k += 1
    keys = [i for i, a in enumerate(args) if a.lower() == "core.worktree"]
    head = args[:keys[0]] if keys else args
    if any(a in _GIT_CONFIG_READ for a in head):
        return []
    if fl is not None:                               # key + value, or delete / add / rename / edit = writes X; key only = read
        return [_resolve(fl, base, env)] if (len(pos) >= 2 or any(a in _GIT_CONFIG_WRITE for a in args)) else []
    if any(a in ("-e", "--edit", "edit", "--rename-section", "rename-section") for a in head):
        return [UNKNOWN]
    if not keys or any(a in ("--unset", "--unset-all", "unset", "--remove-section", "remove-section") for a in head):
        return []                                    # deleting core.worktree: later git falls back to the tree without the setting (`_work_trees` adds it anyway)
    vals = [a for a in args[keys[0] + 1:] if not a.startswith("-")]
    if not vals:
        return []                                    # key only = read
    v = _expand(vals[0], env)
    return [str(Path(v))] if os.path.isabs(v) and "$" not in v and "`" not in v else [UNKNOWN]


#: Explicitly false forms of git boolean env vars (`git_config_bool`: words case-insensitive; numbers per strtoimax base + k/m/g units, value 0 = false);
#: anything else counts as true (unrecognized `$X`, `2`, garbage git would reject — all on, leniently)
_GIT_FALSE_RE = re.compile(r"(|false|no|off|[+-]?(0[x])?0+[kmg]?)")
_ICASE_ENV = "GIT_ICASE_PATHSPECS"
#: GIT_ICASE_PATHSPECS got a true value earlier in this command (export / assignment): the parser's env keeps only the last
#: assignment, and if `export …=1 || export …=0` never ran the second part it is still true -> a sticky marker (not a valid variable name; `_expand` can't touch it)
_ICASE_SEEN = "\0icase-seen"
#: An outer prefix assignment certainly carried a false value into the `bash -c` subshell: inside it, values inherited from the hook process env are no longer added
_ICASE_SURE = "\0icase-sure"


def _git_true(v: str) -> bool:
    return not _GIT_FALSE_RE.fullmatch(v.strip().lower())


def _icase_value(raw: str, env: dict[str, str]) -> str:
    """Value assigned to GIT_ICASE_PATHSPECS: values referencing variables / command substitutions stay raw (= true; the
    parser's env keeps only the last assignment, and in `V=1; false && V=0; …=$V` V is really 1), otherwise expanded normally."""
    return raw if ("$" in raw or "`" in raw) else _expand(raw, env)


def _icase_pathspecs(flags: list[str], env: dict[str, str], pre: dict[str, str]) -> bool:
    """Does this git match pathspecs case-insensitively: the global option `--icase-pathspecs`, or GIT_ICASE_PATHSPECS true
    (git's `--icase-pathspecs` just sets this variable). A prefix assignment certainly takes effect -> only it counts;
    exported in this command (incl. a true value followed by a false one, `_ICASE_SEEN`) / after a wrapper (may be
    cleared) / inherited from the hook process env (except a prefix assignment carried into a subshell, `_ICASE_SURE`) ->
    any true counts. `core.ignorecase` doesn't affect pathspec matching (measured with git 2.43: checkout / restore / rm / mv / reset are all literal), so it's not here."""
    if "--icase-pathspecs" in flags:
        return True
    if _ICASE_ENV in pre:
        return _git_true(pre[_ICASE_ENV])
    if _ICASE_SEEN in env:
        return True
    vals = [env.get(_ICASE_ENV)] + ([] if _ICASE_SURE in env else [os.environ.get(_ICASE_ENV)])
    return any(v is not None and _git_true(v) for v in vals)


def _git_targets(rest: list[str], cwd: Path | None, env: dict[str, str], pre: dict[str, str] | None = None,
                 prior: list[str] | None = None) -> tuple[list[str], list[Path | None]]:
    """Paths that `git [global options] <subcommand> …` changes in the worktree / index (see _GIT_PATH_SUBS /
    _GIT_OPAQUE_SUBS); `-C dir` changes the base; the worktree comes from `_work_trees` (with `--work-tree` / GIT_WORK_TREE
    / core.worktree pointing elsewhere, the cwd used to be assumed, so `git --work-tree=<repo> checkout -- <gate file>`
    from outside passed) -> (targets, for UNKNOWN the "possible locations": the dir git runs in + worktrees it isn't in;
    unrecognized = None). Relative paths as git does: relative to the cwd if it's inside the worktree, else to the worktree
    root. An unrecognized base only counts for subcommands that really change things (`git -C $X status` isn't a write);
    then whole-tree changes and relative paths are UNKNOWN, absolute paths still recognized.
    pre: this command's prefix assignments; prior: write targets recognized earlier in the same command (`_touches_git_dir`)."""
    i, base, lost = 0, cwd, False
    opt: dict[str, str] = {}
    flags: list[str] = []
    while i < len(rest) and rest[i].startswith("-"):
        t = rest[i]
        k, eq, v = t.partition("=")
        if eq and k in ("--work-tree", "--git-dir"):
            opt[k] = v
            i += 1
        elif t in _GIT_OPTS_WITH_ARG and i + 1 < len(rest):
            if t == "-C":
                b = _resolve(rest[i + 1], base, env)
                base = None if b == UNKNOWN else Path(b)
                lost = lost or base is None
            elif t in ("--work-tree", "--git-dir"):
                opt[t] = rest[i + 1]
            i += 2
        else:
            flags.append(t)
            i += 1
    try:
        trees = _work_trees(base, opt, env, pre or {}, prior or [])
    except Exception:  # undecidable worktree = unrecognized (fail closed); never let exceptions reach the hook entry (fail-open would pass the whole command)
        trees = [None]
    where = list(dict.fromkeys([base, *(w for w in trees if w is None or base is None or not _inside(base, w))]))
    if i >= len(rest):                 # unquoted `git -C $(…) restore x`: no subcommand visible after splitting, undecidable -> report;
        # same for `--work-tree=$(…)` / `--git-dir $(…)` / `-c x=$(…)`
        # (a `-C <repo>` may also have been cut off: where it runs is unrecognized too)
        cut = lost or any("$" in t or "`" in t for t in rest)
        return ([UNKNOWN], [*where, None]) if cut else ([], where)
    sub, args = rest[i], rest[i + 1:]
    if sub == "config":
        return _config_targets(args, base, env), [*where, None]
    # whole-tree changes (what changes depends on the patch / commit) -> target = the worktree root, computed from the base after `-C` / the given worktree,
    # so `git -C repo apply` / `git --work-tree=repo apply` from outside are recognized as changing this repo; read-only `git apply --check / --stat` don't count
    whole = list(dict.fromkeys(UNKNOWN if w is None else str(w) for w in trees))

    def rel(a: str) -> list[str]:      # relative paths: relative to the cwd if inside the worktree (git's prefix), else to the worktree root
        out = []
        for w in trees:
            r = _resolve(a, base if (w is not None and base is not None and _inside(base, w)) else
                         (w if base is not None else None), env)
            out.append(r)
            if r == UNKNOWN and w is not None and base is None:
                out.append(_resolve(a, w, env))         # cwd unrecognized: it may be outside the worktree too -> compute one from the tree root as well
        return out

    if sub == "apply" and "--apply" not in args and any(a in _GIT_APPLY_READONLY for a in args):
        return [], where
    if sub in _GIT_OPAQUE_SUBS or (sub == "stash" and args[:1] and args[0] in ("pop", "apply", "branch")):
        return whole, where
    if sub not in _GIT_PATH_SUBS:
        return [], where
    opts = args[:args.index("--")] if "--" in args else args
    # rm / mv `-n` / `--dry-run` still count as writes: allowing dry runs was withdrawn after `--no-dry-run` later in the command and
    # `--pathspec-from-file -n`'s value were found to bypass it; fail closed (precise dry-run detection is a separate backlog item)
    if any(a.startswith("--pathspec-from-file") for a in args):
        return whole, where                      # paths are in a file
    # non-options before `--`: commits (tree-ish) for checkout / reset; paths for rm / mv / restore too (`git rm --cached <gate file> -- x`;
    # only paths after `--` used to be recognized)
    paths = ([a for a in opts if not a.startswith("-")] if sub in ("rm", "mv", "restore") else []) + \
        (args[len(opts) + 1:] if "--" in args else [])
    if "--" not in args:
        paths = [a for a in args if not a.startswith("-")]
    if any(a.startswith(":") for a in paths):
        return whole, where                      # pathspec magic (`:/rules`, `:(top)…`, `:!x`) counts as the whole tree
    if sub != "mv" and _icase_pathspecs(flags, env, pre or {}):
        # case-insensitive matching: git searches the index / commits case-insensitively, so `.CLAUDE/SETTINGS.JSON` changes .claude/settings.json;
        # the on-disk view is incomplete (index-only entries, dirs shadowed by files, links pointing outside) -> whole tree. mv is literal (measured: bad source)
        return whole, where
    resolved = [rel(a) for a in paths]
    if sub == "reset" and "--" not in args and (any(a in _GIT_RESET_MODES for a in args)
                                                or (paths and not any(Path(r).exists() for rs in resolved for r in rs
                                                                      if r != UNKNOWN))):
        return whole, where                      # `reset --hard X` / `reset HEAD~3`: switching to another commit = whole tree
    return list(dict.fromkeys(r for rs in resolved for r in rs)), where


def write_targets(cmd: str, cwd: str | Path | None, _depth: int = 0, sure_only: bool = False,
                  _env: dict[str, str] | None = None, git: bool = False, *,
                  unknown_at: list[Path | None] | None = None, _seen: list[Path | None] | None = None,
                  _prior: list[str] | None = None, new_trees: list[str] | None = None, root: Path | None = None,
                  gate_names: tuple[str, ...] = ()) -> list[str]:
    """Files the command writes -> [absolute paths or UNKNOWN…]; read-only commands -> [].
    sure_only: skip inline interpreter code (paths there are guessed from string literals; mentioning != writing); the
    commit-hygiene claims ledger only uses certain targets.
    git: strict mode, for the domain dev gate only — also recognizes files changed by path via git subcommands
    (`_git_targets`) and link sources; dirs are the union of "possible locations": cd may fail, or not apply later inside
    subshells / pipes / background / `||`, so every `cd` / `pushd` / `popd` only **adds** candidate dirs without dropping
    old ones (relative ones derive from every candidate, capped at `_MAX_DIRS`, beyond which "unrecognized" is recorded),
    and targets under the current dir count once per candidate; going somewhere unrecognized -> None among the candidates, all relative targets UNKNOWN.
    Default mode (rules write gate / main-session coordination gate): as before only follows `cd dir` (not pushd / popd;
    stays put when going somewhere unrecognized) and ignores git (a main session's `git restore` of its own changes
    shouldn't be blocked, and the write gate's required set shouldn't fork by identity).
    unknown_at: pass a list -> on every UNKNOWN, append every dir this command **may be in** at that point: the start, dirs
    reached by `cd` / `pushd` / `popd`, `git -C` targets (unrecognized = None, strict mode only). Callers decide whether an
    unrecognized target is an in-repo write by "any of them in the repo or unrecognized" (only the tool's start dir used
    to count, so unrecognized writes after `git -C repo …` / `cd repo && …` from outside passed).
    new_trees (strict mode only): pass a list -> compute gate file names (names in gate_names) newly carried in with
    cp -r / mv / rsync / ln -s sources: for controlled in-repo sources (root; default: the git worktree of the landing
    spot) landing spots per source file name are added to the returned targets; out-of-repo / unrecognized / missing /
    symlinked / incompletely scanned sources can't be judged -> landing spots appended to new_trees (callers block them wholesale). See `_carried`."""
    if _depth > 3 or not cmd.strip():
        return []
    cwd = None if cwd is None else Path(cwd)
    env = dict(_env or {})                 # variables assigned in this command (`SP=/x;` / `export SP=/x`)
    dirs: list[Path | None] = list(_seen or [])     # dirs visited / possibly in
    stack: list[Path | None] = []          # dirs pushed by pushd (strict mode)

    relout: set[str] = set()               # strict mode: targets / dirs resolved from relative forms (only these count once per possible dir)

    def res(word: str) -> str:
        r = _resolve(word, cwd, env)
        if git and r != UNKNOWN and not os.path.isabs(_expand(word, env)):
            relout.add(r)
        return r

    def from_rel(t: str) -> bool:
        return t in relout or any(t.startswith(x.rstrip("/") + "/") for x in relout)

    def see(*ds: Path | None) -> None:     # record "visited"; only strict mode records "unrecognized"; past the cap, record one unrecognized and stop adding
        for d in ds:
            if (d is None and not git) or d in dirs:
                continue
            if git and len(dirs) >= _MAX_DIRS:  # only strict-mode derivation can blow up; the default mode only records visited dirs, linear, no cap
                if None not in dirs:
                    dirs.append(None)
                return
            dirs.append(d)

    def add(items: list[str], *extra: Path | None) -> None:
        out = list(items)
        if git and cwd is not None and len(dirs) > 1:      # strict mode: targets from relative forms count once per possible dir
            for t in items:
                try:
                    rel = Path(t).relative_to(cwd) if t != UNKNOWN and from_rel(t) else None
                except ValueError:
                    rel = None
                if rel is not None:
                    out += [UNKNOWN if d is None else str(d / rel) for d in dirs if d != cwd]
        targets.extend(out)
        if unknown_at is not None and UNKNOWN in out:
            unknown_at.extend(dict.fromkeys([*dirs, *extra]))

    def at(t: str, d: Path | None) -> str:  # move a path from a relative form under candidate dir d (same as add)
        if d == cwd or cwd is None or t == UNKNOWN or not from_rel(t):
            return t
        try:
            return UNKNOWN if d is None else str(d / Path(t).relative_to(cwd))
        except ValueError:
            return t

    def carried(prog: str, rest: list[str], places: list[tuple[str, str, str]], prior: list[str]) -> None:
        """Strict mode: gate file names newly carried in with sources (`_carried`); once per possible dir (relative forms of sources / landing spots moved over).
        Never let exceptions escape (the hook entry's fail-open would pass the whole command): not computable -> report the landing spot wholesale."""
        if new_trees is None or not places:
            return
        dir_ok, live = _carries(prog, rest)
        seen: set[tuple[str, str]] = set()
        for a, land, kind in places:
            for d in [cwd, *(x for x in dirs if x != cwd)]:
                ld = at(land, d)
                if ld == UNKNOWN or (root is not None and not _touches(ld, root)):
                    continue
                srcs = [UNKNOWN] if (a == UNKNOWN or "$" in a or "`" in a) else [_resolve(a, d, env)]
                if live and srcs[0] != UNKNOWN and not os.path.isabs(_expand(a, env)):
                    srcs.append(_resolve(a, Path(ld).parent, env))   # relative symlink sources resolve against the link's dir (plus one against the current dir)
                for s in srcs:
                    if (s, ld) in seen:
                        continue
                    seen.add((s, ld))
                    try:
                        extra, marks = _carried(s, ld, kind, root or _git_top(Path(ld)), gate_names, dir_ok, live, prior)
                    except Exception:  # undecidable = fail closed
                        extra, marks = [], [ld]
                    # rsync's default-mode targets are only the target dir: landing spots named after the source (`rsync /tmp/conftest.py d/`) must be added as write targets
                    targets.extend(extra + ([ld] if prog == "rsync" and kind == "name" else []))
                    new_trees.extend(x for x in marks if x not in new_trees)

    see(cwd)
    text, bodies = _split_heredocs(cmd)
    targets: list[str] = []
    for argv in _simple_commands(_tokens(text)):
        relout.clear()                     # only "from relative forms" within this one command (leftovers across commands would map later absolute paths too)
        args: list[str] = []
        it = iter(range(len(argv)))
        for i in it:
            t = argv[i]
            if t in _REDIR_OUT or t in _REDIR_IN:
                nxt = argv[i + 1] if i + 1 < len(argv) else ""
                next(it, None)
                if t in _REDIR_OUT and nxt and not (t == ">&" and (nxt.isdigit() or nxt == "-")) \
                        and not nxt.startswith("&"):
                    add([res(nxt)])
                continue
            args.append(t)
        declare = bool(args) and args[0] in _DECLARE
        decl = [a for a in (args[1:] if declare else args) if not a.startswith("-")]
        # pure assignments, or export / declare … (assignments inside are recorded even when mixed with names without
        # values; `export A=1 B` used to be dropped entirely): kept for expanding later commands (unrecognized `$…` in values stays raw)
        if declare or (decl and all(_ASSIGN_RE.fullmatch(a) for a in decl)):
            for a in decl:
                m = _ASSIGN_RE.fullmatch(a)
                if not m:
                    continue
                k = m.group(1)
                env[k] = _icase_value(m.group(2), env) if k == _ICASE_ENV else _expand(m.group(2), env)
                if k == _ICASE_ENV and _git_true(env[k]):
                    env[_ICASE_SEEN] = "1"     # a later false value doesn't revoke it (that statement may not run)
            continue
        pre: dict[str, str] = {}           # prefix assignments (`HOME=/x cd`, `HOME=/x bash -c …`: only for this one command)
        loose: dict[str, str] = {}         # prefix assignments followed by a wrapper that may clear the env (sudo / env -u / -i) -> only "possibly"
        while args and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", args[0])
                        or Path(args[0]).name in _WRAPPERS):
            if _ASSIGN_RE.fullmatch(args[0]):
                k, v = args[0].split("=", 1)
                pre[k] = _icase_value(v, env) if k == _ICASE_ENV else _expand(v, env)
            w = Path(args.pop(0)).name
            cleared = w == "sudo"
            while args and args[0].startswith("-") and (args[0] != "-" or w == "env"):   # the wrapper's own options
                o = args.pop(0)
                if w == "env" and (o in ("-", "--ignore-environment") or o.startswith("--unset")
                                   or re.match(r"-[a-zA-Z]*[iu]", o)):
                    cleared = True             # `GIT_WORK_TREE=x env -u GIT_WORK_TREE git …`
                    if (o == "--unset" or re.fullmatch(r"-[a-zA-Z]*u", o)) and args:
                        args.pop(0)            # variable name given separately to `-u NAME`; not the program name
            if cleared:
                loose.update(pre)
                pre = {}
        if not args:
            continue
        prog, rest = Path(args[0]).name, args[1:]
        if prog in ("cd", "pushd", "popd", "dirs"):
            home = pre["HOME"] if "HOME" in pre else _expand("~", env)
            new, new_stack = _chdir(prog, rest, cwd, stack, lambda w: _resolve(w, cwd, env), home, env)
            stack = new_stack              # both modes follow the dir stack (the default mode must also record `pushd -n repo && popd` reaching the repo)
            if git:
                dest = _non_flags(rest)
                moves = prog == "cd" or (prog == "pushd" and not any(a.startswith("-") and a != "-" for a in rest))
                # relative dir: every candidate may be where cd ran (an earlier cd failed / was in a subshell) -> derive from each; `pushd -n` doesn't change dir
                derived = [] if not (moves and dest and dest[0] != "-" and new is not None
                                     and not os.path.isabs(_expand(dest[0], env))) else \
                    [None if d is None else Path(_resolve(dest[0], d, env)) for d in list(dirs)]
                cwd = new
                see(new, *derived)
            elif prog == "cd" and new is not None and _non_flags(rest) and _non_flags(rest)[0] != "-":
                cwd = new                  # default mode: only follows `cd dir` (original semantics; pushd / popd only record visits)
                see(new)
            else:
                see(new)
            continue
        if prog == "git":
            if git:
                # strict mode: git may run in any candidate dir (an earlier cd may not apply) -> compute per candidate with its own worktree / relative paths
                prior = [*(_prior or []), *targets]   # write targets recognized before this git (incl. outer ones; never include ones computed for other candidates of this one)
                for d in [cwd, *(d for d in dirs if d != cwd)]:
                    gt, where = _git_targets(rest, d, {**env, **loose}, pre, prior=prior)
                    add(gt, *where)
            continue
        if prog == "tee":
            add([res(a) for a in _non_flags(rest) if a != "-"])
        elif prog in ("sed", "gsed", "perl"):
            inplace = any(a.startswith("--in-place") or re.fullmatch(r"-[A-Za-z]*i.*", a) for a in rest
                          if not a.startswith("--") or a.startswith("--in-place"))
            if inplace:
                ops = _non_flags(rest)
                alts = [d for d in dirs if d is not None and d != cwd] if git else []
                files = [r for a, r in ((a, res(a)) for a in ops) if r != UNKNOWN and (
                    Path(r).is_file() or any((d / _expand(a, env)).is_file() for d in alts))]   # strict mode: present in any candidate counts
                # with an unrecognized cwd relative file names are undecidable: don't drop them because one absolute path was recognized (the script argument doesn't count)
                lost = cwd is None and any(not os.path.isabs(_expand(a, env)) for a in _sed_files(prog, rest))
                add(files + [UNKNOWN] if (lost or not files) else files)
        elif prog in ("cp", "install", "ln", "rsync"):
            places: list[tuple[str, str, str]] = []
            prior = [*(_prior or []), *targets]
            dests, srcs = _copy_dests(prog, rest, res, sure=sure_only, places=places if git else None)
            add(dests)
            if git:                        # strict mode of the domain dev gate: a hard link = the source file can later be changed through it
                add(_hardlink_sources(prog, rest, srcs, dests, res, env, cwd, prior))
                carried(prog, rest, places, prior)
        elif prog == "link" and git:
            ops = _non_flags(rest)
            prior = [*(_prior or []), *targets]
            add([res(a) for a in ops])
            if len(ops) == 2:              # link src newname: if src is a symlink the new name is that link too (same as hard ln)
                carried(prog, rest, [(ops[0], res(ops[1]), "self")], prior)
        elif prog == "mv":
            places = []
            prior = [*(_prior or []), *targets]
            dests, srcs = _copy_dests(prog, rest, res, sure=sure_only, places=places if git else None)
            add([res(a) for a in srcs] + dests)
            if git:
                carried(prog, rest, places, prior)
        elif prog in ("rm", "touch", "truncate", "unlink", "rmdir"):
            add([res(a) for a in _non_flags(rest)])
        elif prog == "dd":
            add([res(a[3:]) for a in rest if a.startswith("of=")])
        elif prog == "patch":
            add([UNKNOWN])
        elif _SHELL_RE.fullmatch(prog):    # recursion: inside, track its own visited dirs; prefix assignments (`HOME=… bash -c`) carried in
            sub = dict(unknown_at=unknown_at, _seen=dirs, _prior=[*(_prior or []), *targets], new_trees=new_trees,
                       root=root, gate_names=gate_names)
            senv = {**env, **loose, **pre}
            if _ICASE_ENV in pre:          # a prefix assignment is certainly carried into the subshell: true -> sticky; false -> the hook process env is no longer added inside
                senv.pop(_ICASE_SEEN, None)
                senv.pop(_ICASE_SURE, None)
                senv[_ICASE_SEEN if _git_true(pre[_ICASE_ENV]) else _ICASE_SURE] = "1"
            if "-c" in rest or any(re.fullmatch(r"-[a-z]*c", a) for a in rest):
                i = next(k for k, a in enumerate(rest) if a == "-c" or re.fullmatch(r"-[a-z]*c", a))
                if i + 1 < len(rest):
                    targets.extend(write_targets(rest[i + 1], cwd, _depth + 1, sure_only, senv, git, **sub))
            elif not _non_flags(rest):
                targets.extend(t for b in bodies for t in write_targets(b, cwd, _depth + 1, sure_only, senv, git, **sub))
        elif _INTERP_RE.fullmatch(prog) and not sure_only:
            code = _inline_code(rest, bodies)
            if code is not None:
                add(_code_targets(code, cwd, relout if git else None))
    return list(dict.fromkeys(targets))


def segments(cmd: str) -> list[str]:
    """Simple commands split by shell control characters outside quotes (`;` `&&` `||` `|` newline, parens; words unquoted
    and joined by spaces) + each heredoc body as its own segment. For text checks like "what does one segment name" (`hooks.forges_role`)."""
    text, bodies = _split_heredocs(cmd or "")
    return [" ".join(argv) for argv in _simple_commands(_tokens(text))] + bodies


def _strip_prefix(argv: list[str]) -> tuple[list[str], bool]:
    """Strip redirects, prefix assignments and wrappers (as in `write_targets`) -> (remaining words, whether prefix assignments include GIT_WORK_TREE / GIT_DIR)."""
    args: list[str] = []
    skip = False
    for t in argv:
        if skip:
            skip = False
        elif t in _REDIR_OUT or t in _REDIR_IN:
            skip = True
        else:
            args.append(t)
    moved = False
    while args and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", args[0]) or Path(args[0]).name in _WRAPPERS):
        moved = moved or args[0].startswith(("GIT_WORK_TREE=", "GIT_DIR="))
        args.pop(0)
        while args and args[0].startswith("-") and args[0] != "-":
            args.pop(0)
    return args, moved


def git_clean_starts(cmd: str, cwd: str | Path | None, _depth: int = 0,
                     _env: dict[str, str] | None = None) -> list[str]:
    """Where `git clean` starts deleting when it deletes ignored files (`-x` / `-X`, and the last flag isn't `-n` /
    `--dry-run` list-only) — can it take `.rules-gate` with it: with pathspecs -> each resolved against the dir at that
    point; none -> that dir (git clean deletes from the cwd down). `cd` / `git -C` change the base: `cd` only **adds**
    candidate bases (cd inside a subshell `( cd x … )` or `cd x || …` may not apply later); any candidate covering it
    counts; `cd` somewhere unrecognized -> an extra "unrecognized" candidate. `bash -c` / `eval` / wrappers / git by
    absolute path / heredocs fed to a shell are all recognized; options parsed in order (what follows `-e` is a pattern,
    not a flag; `--no-dry-run` revokes `-n`; long options by git's unique prefixes `--d` `--e` `--no-d`). pathspec magic
    (`:`) / wildcards / unrecognized variables / unrecognized base, `--work-tree` / `--git-dir`, GIT_WORK_TREE / GIT_DIR in
    this command or the hook process env changing the worktree -> UNKNOWN."""
    if _depth > 3 or not (cmd or "").strip():
        return []
    bases: list[Path | None] = [Path(cwd) if cwd else None]
    env = dict(_env or {})
    text, bodies = _split_heredocs(cmd)
    out: list[str] = []
    for argv in _simple_commands(_tokens(text)):
        decl = [a for a in (argv[1:] if argv and argv[0] in _DECLARE else argv) if not a.startswith("-")]
        if decl and all(_ASSIGN_RE.fullmatch(a) for a in decl):
            for a in decl:
                m = _ASSIGN_RE.fullmatch(a)
                env[m.group(1)] = _expand(m.group(2), env)
            continue
        args, moved = _strip_prefix(argv)
        if not args:
            continue
        prog, rest = Path(args[0]).name, args[1:]
        if prog == "cd":
            dest = _non_flags(rest)
            for b in list(bases):
                if not dest:
                    nb: Path | None = Path(os.path.expanduser("~"))
                else:
                    r = UNKNOWN if (dest[0] == "-" or b is None) else _resolve(dest[0], b, env)
                    nb = None if r == UNKNOWN else Path(r)
                if nb not in bases:
                    bases.append(nb)
            continue
        for base in list(bases):
            if prog == "eval":
                out += git_clean_starts(" ".join(rest), base, _depth + 1, env)
            elif _SHELL_RE.fullmatch(prog):
                if "-c" in rest or any(re.fullmatch(r"-[a-z]*c", a) for a in rest):
                    i = next(k for k, a in enumerate(rest) if a == "-c" or re.fullmatch(r"-[a-z]*c", a))
                    if i + 1 < len(rest):
                        out += git_clean_starts(rest[i + 1], base, _depth + 1, env)
                elif not _non_flags(rest):
                    out += [t for b in bodies for t in git_clean_starts(b, base, _depth + 1, env)]
            elif prog == "git":
                moved_env = any(k in env or os.environ.get(k) for k in ("GIT_WORK_TREE", "GIT_DIR"))
                out += _clean_starts(rest, base, env, moved or moved_env)
    return list(dict.fromkeys(out))


def _clean_starts(rest: list[str], base: Path | None, env: dict[str, str], moved: bool) -> list[str]:
    i = 0
    while i < len(rest):
        t = rest[i]
        if t == "-C" and i + 1 < len(rest):
            r = UNKNOWN if base is None else _resolve(rest[i + 1], base, env)
            base = None if r == UNKNOWN else Path(r)
            i += 2
        elif t in ("--git-dir", "--work-tree") or t.startswith(("--git-dir=", "--work-tree=")):
            moved = True
            i += 1 if "=" in t else 2
        elif t in _GIT_OPTS_WITH_ARG:
            i += 2
        elif t.startswith("-"):
            i += 1
        else:
            break
    if i >= len(rest) or rest[i] != "clean":
        return []
    dry = wipe = False
    specs: list[str] = []
    args, k, opts = rest[i + 1:], 0, True
    while k < len(args):
        a = args[k]
        k += 1
        if opts and a == "--":
            opts = False
        elif opts and a.startswith("--"):
            name = a.split("=", 1)[0]
            if len(name) >= 3 and "--dry-run".startswith(name):
                dry = True
            elif len(name) >= 6 and "--no-dry-run".startswith(name):
                dry = False
            elif len(name) >= 3 and "--exclude".startswith(name) and "=" not in a:
                k += 1
        elif opts and a.startswith("-") and a != "-":
            body = a[1:]
            for n, ch in enumerate(body):
                if ch == "e":                   # everything after -e is a pattern; -e at the end of a bundle -> the pattern is the next word
                    k += 1 if n == len(body) - 1 else 0
                    break
                if ch == "n":
                    dry = True
                elif ch in "xX":
                    wipe = True
        else:
            specs.append(a)
    if dry or not wipe:
        return []
    if moved or base is None:
        return [UNKNOWN]
    if not specs:
        return [str(base)]
    return [UNKNOWN if (s.startswith(":") or any(c in s for c in "*?[")) else _resolve(s, base, env) for s in specs]
