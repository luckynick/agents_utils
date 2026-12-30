"""Install the files a build changed in a copy of the usage guard into the live guard folder, safely.

A build works on a copy of the live folder (work), next to an untouched copy made at the same moment (base).
This tool lists every file that is new or changed in work against base (never a deletion; __pycache__,
.pytest_cache and *.pyc are skipped) and:

  check    prints the list and the verdict, copies nothing;
  install  copies each listed file into live, each one through a temporary file in the target's own folder
           and os.replace (a running hook reads either the old file or the new one, never half of one), then
           proves every listed file in live now equals work, and prints the list.

Both REFUSE, with exit code 1 and nothing copied, when live moved since the copy was made: a listed file whose
live copy differs from both base and work (a new file: exists in live and differs from work).

A listed file whose live copy already equals work counts as done and is not copied again, so a re-run finishes
an install that stopped halfway (a failed copy, Ctrl-C, the session killed) instead of refusing it.

Order of the copies (install replaces files one after another under running hooks): new files first (no old
file imports them), then the changed top-level Python modules callee first (a module before every listed module
that imports it), then everything else. So any moment of the install has new callees under old or new callers.
A changed module whose imports cannot be read or parsed leaves that order unknown: both refuse, nothing copied.

usage: guard_install_from_copy.py check|install --base <folder> --work <folder> --live <folder>
exit:  0 done (check: nothing refused), 1 refused or failed, 2 usage error
"""
import ast
import os
import pathlib
import sys
import tempfile

SKIP_DIRS = {'__pycache__', '.pytest_cache'}
SKIP_SUFFIXES = {'.pyc'}


def _files(root: pathlib.Path) -> set:
    """Every file under root, as paths relative to it, without caches."""
    out = set()
    for path in root.rglob('*'):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts) or path.suffix in SKIP_SUFFIXES or not path.is_file():
            continue
        out.add(rel)
    return out


def _same(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def listed(base: pathlib.Path, work: pathlib.Path) -> tuple:
    """(new files, changed files) of work against base, each a sorted list of relative paths."""
    in_base = _files(base)
    new, changed = [], []
    for rel in sorted(_files(work)):
        if rel not in in_base:
            new.append(rel)
        elif not _same(base / rel, work / rel):
            changed.append(rel)
    return new, changed


class UnreadableModule(Exception):
    """A changed module whose imports cannot be read or parsed: the callee-first order is unknown."""


def _imports(path: pathlib.Path) -> set:
    try:
        tree = ast.parse(path.read_text(), filename=str(path))
    except (OSError, SyntaxError, ValueError) as exc:     # ValueError: also a file that is no UTF-8
        raise UnreadableModule(f"{path}: {exc.__class__.__name__}: {exc}") from exc
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split('.')[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split('.')[0])
    return names


def install_order(work: pathlib.Path, new: list, changed: list) -> list:
    """New files, then the changed top-level modules callee first (cycles and ties alphabetical), then the rest.
    Raises UnreadableModule when a changed module's imports cannot be read."""
    modules = {rel.stem: rel for rel in changed if len(rel.parts) == 1 and rel.suffix == '.py'}
    deps = {name: (_imports(work / rel) & set(modules)) - {name} for name, rel in modules.items()}
    ordered, done = [], set()
    while len(done) < len(modules):
        ready = sorted(n for n in modules if n not in done and deps[n] <= done)
        pick = ready[0] if ready else sorted(n for n in modules if n not in done)[0]
        ordered.append(modules[pick])
        done.add(pick)
    rest = [rel for rel in changed if rel not in ordered]
    return list(new) + ordered + rest


def refusals(base: pathlib.Path, work: pathlib.Path, live: pathlib.Path, new: list, changed: list) -> list:
    """Why live may not be written: it moved since the copy was made. A listed file live already holds from
    work is done (an install that stopped halfway), not moved."""
    out = [f"{rel}: already exists in live and differs from work (a new file of the build)"
           for rel in new if (live / rel).exists() and not _same(live / rel, work / rel)]
    out += [f"{rel}: live differs from both base and work (live moved since the copy was made)"
            for rel in changed if not _same(live / rel, base / rel) and not _same(live / rel, work / rel)]
    return out


def _copy(src: pathlib.Path, dst: pathlib.Path) -> None:
    """dst becomes src's bytes in one step: a temporary file in dst's own folder, then os.replace. The mode is
    the live file's when there is one, else the source's."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    mode = (dst if dst.exists() else src).stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(dir=str(dst.parent), prefix=f'.{dst.name}.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(src.read_bytes())
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse(argv: list):
    if not argv or argv[0] not in ('check', 'install'):
        return None
    opts = {}
    rest = argv[1:]
    while rest:
        if len(rest) < 2 or rest[0] not in ('--base', '--work', '--live') or rest[0] in opts:
            return None
        opts[rest[0]] = pathlib.Path(rest[1])
        rest = rest[2:]
    if set(opts) != {'--base', '--work', '--live'} or not all(p.is_dir() for p in opts.values()):
        return None
    return argv[0], opts['--base'], opts['--work'], opts['--live']


def main(argv=None) -> int:
    parsed = _parse(sys.argv[1:] if argv is None else list(argv))
    if parsed is None:
        print(__doc__)
        return 2
    action, base, work, live = parsed
    new, changed = listed(base, work)
    try:
        order = install_order(work, new, changed)
    except UnreadableModule as exc:
        print(f"{len(new) + len(changed)} file(s) new or changed in {work} against {base}:")
        for rel in list(new) + list(changed):
            print(f"  {'new    ' if rel in new else 'changed'} {rel}")
        print(f"REFUSED: a changed module's imports cannot be read, so the callee-first order is unknown; "
              f"nothing copied:\n  {exc}")
        return 1
    done = [rel for rel in order if _same(live / rel, work / rel)]
    print(f"{len(order)} file(s) new or changed in {work} against {base}:")
    for rel in order:
        print(f"  {'new    ' if rel in new else 'changed'} {rel}{'  (live already equals work: done)' if rel in done else ''}")
    refused = refusals(base, work, live, new, changed)
    if refused:
        print(f"REFUSED: {live} moved since the copy was made; nothing copied:")
        for line in refused:
            print(f"  {line}")
        return 1
    pending = [rel for rel in order if rel not in done]
    if action == 'check':
        print(f"OK: {live} equals base or work on every listed file; install would copy the {len(pending)} file(s) "
              f"not done yet, in the order above.")
        return 0
    copied = []
    try:
        for rel in pending:
            _copy(work / rel, live / rel)
            copied.append(rel)
    except OSError as exc:
        print(f"FAILED after {len(copied)} of {len(pending)} file(s) ({exc}); copied: "
              + (", ".join(str(r) for r in copied) or "none")
              + "; run install again to finish (files live already holds from work count as done)")
        return 1
    wrong = [rel for rel in order if not _same(live / rel, work / rel)]
    if wrong:
        print("FAILED: live does not equal work on: " + ", ".join(str(r) for r in wrong))
        return 1
    print(f"INSTALLED: {len(copied)} file(s) copied into {live} ({len(done)} already done); each of the "
          f"{len(order)} now equals work:")
    for rel in order:
        print(f"  {rel}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
