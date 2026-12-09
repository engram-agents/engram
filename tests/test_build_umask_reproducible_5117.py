"""#5117: the plugin build owns its output modes, so its tree digest is reproducible.

`tools/engram-selfreload/bin/selfreload_check.py digest <root>` hashes every entry
as `<sha256> <octal mode> <path>`. A build that inherits its modes from the
process umask (and from the modes of the checkout its sources came from) therefore
produces a digest only a seat sharing that environment can reproduce. The build
normalizes the assembled tree instead: directories 0o755, regular files 0o755 when
any execute bit is set and 0o644 otherwise.

Contract clauses, one cell each:
  C1  two builds of the same commit under umask 022 and umask 077, same
      SOURCE_DATE_EPOCH, have EQUAL digests (called through selfreload_check.py,
      never reimplemented here).
  C2  the execute bit is the only source mode carried forward: an executable
      source ships as 0o755, a non-executable one as 0o644, and every regular
      file in the tree is one of those two modes — under umask 077.
  C3  every directory in the built tree is 0o755, under umask 077.
  C4  `_normalize_tree_modes` is idempotent — a second call leaves the digest
      unchanged.

All cells pin SOURCE_DATE_EPOCH so the clock never enters.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELFRELOAD_CHECK = os.path.join(
    REPO_ROOT, "tools", "engram-selfreload", "bin", "selfreload_check.py"
)
EPOCH = "1700000000"


@contextlib.contextmanager
def _umask(mask):
    old = os.umask(mask)
    try:
        yield
    finally:
        os.umask(old)


def _build(repo_root, out, mask, epoch=EPOCH):
    from tools.engine.build import build_plugin

    old_epoch = os.environ.get("SOURCE_DATE_EPOCH")
    os.environ["SOURCE_DATE_EPOCH"] = epoch
    try:
        with _umask(mask):
            build_plugin(repo_root=repo_root, plugin_root=str(out), tier="essential")
    finally:
        if old_epoch is None:
            os.environ.pop("SOURCE_DATE_EPOCH", None)
        else:
            os.environ["SOURCE_DATE_EPOCH"] = old_epoch


def _digest_rows(root):
    """Call the shipped digest helper; returns (digest, mode rows).

    Rows are the tool's own `<sha256> <octal mode> <path>` lines (from `--lines`),
    so a mode difference is reported by the tool, not by a reimplementation here.
    """
    out = subprocess.run(
        [sys.executable, SELFRELOAD_CHECK, "digest", str(root), "--lines"],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = out.stdout.splitlines()
    return lines[-1], lines[:-1]


def _digest(root):
    return _digest_rows(root)[0]


def _mode(path):
    return os.lstat(path).st_mode & 0o777


@pytest.fixture(scope="module")
def built_077(tmp_path_factory):
    """One build of the real repo under umask 077, shared by C2-C4."""
    out = tmp_path_factory.mktemp("built077") / "tree"
    _build(REPO_ROOT, out, 0o077)
    return str(out)


# ---- C1: the defect --------------------------------------------------------


def test_two_umasks_same_commit_have_equal_digest(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", EPOCH)
    _build(REPO_ROOT, tmp_path / "umask022", 0o022)
    _build(REPO_ROOT, tmp_path / "umask077", 0o077)

    digest_a, rows_a = _digest_rows(tmp_path / "umask022")
    digest_b, rows_b = _digest_rows(tmp_path / "umask077")
    if digest_a != digest_b:
        differing = sorted(set(rows_a) ^ set(rows_b))
        pytest.fail(
            "tree digest depends on the build umask: "
            f"{digest_a} (022) != {digest_b} (077)\n"
            "entries that differ (mode rows from selfreload_check.py):\n"
            + "\n".join(differing)
        )
    assert digest_a == digest_b


# ---- C2: the execute bit is carried ----------------------------------------


def test_exec_bit_carried_and_no_other_mode_survives(built_077):
    root = built_077

    # Non-circular half: a file the source marks executable ships 0o755; one the
    # source does not mark executable ships 0o644. Both are copied, so the mode
    # originates in the source checkout, not in the umask.
    executable_source = os.path.join("src", "engram", "launch-engram-server.sh")
    plain_source = os.path.join("src", "engram", "server.py")
    assert os.stat(os.path.join(REPO_ROOT, executable_source)).st_mode & 0o111
    assert not (os.stat(os.path.join(REPO_ROOT, plain_source)).st_mode & 0o111)

    assert _mode(os.path.join(root, "launch-engram-server.sh")) == 0o755
    assert _mode(os.path.join(root, "server.py")) == 0o644

    # Every regular file in the assembled tree is exactly one of the two modes.
    # Without the normalization, build-generated files (the manifest, hooks.json,
    # platform.json, plugin.json) are 0o600 under umask 077.
    offenders = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            mode = _mode(path)
            if mode not in (0o755, 0o644):
                offenders.append((os.path.relpath(path, root), oct(mode)))
    assert offenders == [], f"files outside 0755/0644 under umask 077: {offenders}"


# ---- C3: directories -------------------------------------------------------


def test_every_directory_is_0755(built_077):
    root = built_077
    offenders = []
    for dirpath, dirnames, _filenames in os.walk(root):
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            if _mode(path) != 0o755:
                offenders.append(os.path.relpath(path, root))
    assert offenders == [], f"directories not 0755 under umask 077: {offenders}"
    # The root itself is part of the assembled tree.
    assert _mode(root) == 0o755


# ---- C4: idempotent --------------------------------------------------------


def test_normalize_tree_modes_is_idempotent(built_077):
    from tools.engine.build import _normalize_tree_modes

    _normalize_tree_modes(built_077)
    after_first = _digest(built_077)
    _normalize_tree_modes(built_077)
    after_second = _digest(built_077)
    assert after_second == after_first


# ---- C5/C6: the function's own contract on a synthetic tree ------------------
#
# Added after the reviewer-fairy round found that C2 and the symlink guarantee
# were not discriminating: a normalizer that handled only the four generated
# files plus directories passed all four cells, and so did one that followed
# symlinks. Both are reachable only on a tree the build cannot produce — an
# arbitrary source mode, or a link — so they are pinned here directly.


def _normalize(root):
    from tools.engine.build import _normalize_tree_modes

    _normalize_tree_modes(str(root))


def test_normalizes_arbitrary_source_modes(tmp_path):
    """C5: an arbitrary source mode is rewritten to 0644/0755 by the execute bit alone.

    This is what the narrowed implementation (generated files plus directories
    only) fails: the .txt is 0666 and the .sh is 0700, and neither is one of the
    four generated paths.
    """
    root = tmp_path / "tree"
    (root / "sub").mkdir(parents=True)
    plain = root / "a.txt"
    plain.write_text("x", encoding="utf-8")
    os.chmod(plain, 0o666)
    script = root / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(script, 0o700)
    nested = root / "sub" / "b.txt"
    nested.write_text("y", encoding="utf-8")
    os.chmod(nested, 0o600)

    _normalize(root)

    assert _mode(plain) == 0o644
    assert _mode(script) == 0o755
    assert _mode(nested) == 0o644
    assert _mode(root / "sub") == 0o755
    assert _mode(root) == 0o755


def test_never_chmods_through_a_symlink(tmp_path):
    """C6: a file symlink, a directory symlink and a FIFO are left alone, and the
    targets outside the tree keep their modes.

    This is what the guard-removed mutant (chmod every entry, following links)
    fails: os.chmod follows links, so without the islink check the outside
    target's mode moves.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "secret.txt"
    target.write_text("z", encoding="utf-8")
    os.chmod(target, 0o600)
    outdir = outside / "dir"
    outdir.mkdir()
    os.chmod(outdir, 0o700)

    root = tmp_path / "tree"
    root.mkdir()
    os.symlink(target, root / "link.txt")
    os.symlink(outdir, root / "linkdir")
    fifo = root / "pipe"
    os.mkfifo(fifo)

    _normalize(root)

    assert _mode(target) == 0o600, "chmod followed a file symlink out of the tree"
    assert _mode(outdir) == 0o700, "chmod followed a directory symlink out of the tree"
    assert os.path.islink(root / "link.txt")
    assert os.path.islink(root / "linkdir")
    assert os.path.exists(fifo)


def test_missing_root_returns_silently(tmp_path):
    """C6b: a missing root is a no-op, not a raise."""
    _normalize(tmp_path / "does-not-exist")  # must not raise


def test_idempotent_from_arbitrary_input(tmp_path):
    """C4b: a second call on an arbitrary-mode tree changes nothing."""
    root = tmp_path / "tree"
    root.mkdir()
    f = root / "a.txt"
    f.write_text("x", encoding="utf-8")
    os.chmod(f, 0o666)
    _normalize(root)
    first = {p: _mode(p) for p in (root, f)}
    _normalize(root)
    assert {p: _mode(p) for p in (root, f)} == first


def test_any_execute_bit_not_owner_only(tmp_path):
    """C5b: group-exec without owner-exec still counts as executable.

    Added from the colleague round: a mutant testing `mode & 0o100` (owner-exec
    only) passed all eight earlier cells, because every executable fixture was
    0700. 0o614 is rw- --x r--, so only the group execute bit is set.
    """
    root = tmp_path / "tree"
    root.mkdir()
    f = root / "group-exec"
    f.write_text("x", encoding="utf-8")
    os.chmod(f, 0o614)

    _normalize(root)

    assert _mode(f) == 0o755, "only the group execute bit was set; it must count"


def test_symlinked_root_is_normalised_through_the_link(tmp_path):
    """C6c: a symlinked root has the directory it names normalised too.

    Before this cell the root chmod was skipped for a link while the walk still
    reached the children, so the named directory stayed at its old mode.
    """
    real = tmp_path / "real"
    real.mkdir()
    os.chmod(real, 0o700)
    child = real / "f"
    child.write_text("x", encoding="utf-8")
    os.chmod(child, 0o600)
    link = tmp_path / "link"
    os.symlink(real, link)

    _normalize(link)

    assert _mode(real) == 0o755
    assert _mode(child) == 0o644
    assert os.path.islink(link)
