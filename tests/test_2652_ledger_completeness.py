"""Completeness guard for docs/internal/2652-migration-ledger.md [part of #2652].

The ledger lists every `sqlite3.connect(` line in tracked `src/engram`, one
Section-2 row per line. tools/check_2652_ledger.py compares, PER FILE, the
number of rows naming the file with the number of matching lines in it.
Per-file (not file:line) so unrelated edits that shift line numbers stay green.

Each test runs the script as a subprocess against a temp git repo; the real
ledger is only read, never edited.
"""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "check_2652_ledger.py"

STATES = ("owner", "direct", "direct-by-design", "behind-flag", "flag-on", "retired")
OOS = "out of scope"
TABLE_HEAD = (
    "| # | site (function) | kind | target | access | component | state | A6 delta | macOS |\n"
    "|---|---|---|---|---|---|---|---|---|\n"
)
FOOTER = "\nPaths are relative to `src/engram/`.\n\n## 3. Registry\n\nnothing path-shaped here\n"


def C(path, n, fn="<module>"):
    """Section-2 first cell, new form: `path` `function()` `anchor`, anchored on
    the fixture line `c<n> = sqlite3.connect(` (see `L`)."""
    shown = fn if fn in ("<module>", "—") else fn + "()"
    return f"`{path}` `{shown}` `c{n} = sqlite3.connect(`"


def L(*ns):
    """Fixture source: one distinct connect line per number (anchors stay unique)."""
    return "".join(f"c{n} = sqlite3.connect(p)\n" for n in ns)


KINDS = ("call", "prose")
TARGETS = ("live store", "parameter", "other DB", "n/a (prose)", "unresolved")


def _target_cell(cat):
    """A realistic target cell: the category, then free text."""
    return "n/a — comment text" if cat == "n/a (prose)" else f"{cat}: free text"


def _row(n, spec, state="direct", kind="call", target="live store", access="rw"):
    return f"| {n} | {spec} | {kind} | {_target_cell(target)} | {access} | x | {state} | — | — |\n"


def _tally(states):
    c = {k: 0 for k in STATES + (OOS,)}
    for s in states:
        # A `direct-by-design: <phase>` cell tallies under the bare state name.
        key = s.split(":")[0]
        c[key] = c.get(key, 0) + 1
    return c


def _summary_line(c):
    live = sum(c[k] for k in STATES)
    parts = " · ".join(f"**{k} {c[k]}**" + (" (x)" if k == "direct" else "") for k in STATES)
    return (
        f"- **State of the {live} live-store lines** (calls): {parts}. "
        f"The other {c[OOS]} lines are out of scope (other databases, or prose).\n"
    )


def _state_line(c):
    return "- **state:** " + " · ".join(f"{k} {c[k]}" for k in STATES + (OOS,)) + "\n"


def _count(values, keys):
    return {k: sum(1 for v in values if v == k) for k in keys}


def _kind_line(c):
    return "- **kind:** " + " · ".join(f"{k} {c[k]}" for k in KINDS) + "\n"


def _target_line(c):
    return "- **target:** " + " · ".join(f"{k} {c[k]}" for k in TARGETS) + "\n"


def _unit_line(ncall, nlines=None, nconnects=None):
    nlines = ncall if nlines is None else nlines
    nconnects = ncall + 1 if nconnects is None else nconnects
    return (
        f"- **unit:** one row per matching LINE. Row 5 has two connects, so "
        f"the {ncall} `call` rows are {nlines} lines and {nconnects} connects.\n"
    )


def _ceiling_line(n):
    return f"- **direct ceiling:** {n} (free text: who may raise it)\n"


def _ledger(rows, states=None, summary=None, state_line=None, kinds=None, targets=None,
            kind_line=None, target_line=None, unit_line=None, ceiling_line=None,
            accesses=None):
    """summary/state_line/kind_line/target_line/unit_line/ceiling_line: None =
    consistent default, "" = omit, else verbatim."""
    states = list(states) if states is not None else ["direct"] * len(rows)
    kinds = list(kinds) if kinds is not None else ["call"] * len(rows)
    targets = list(targets) if targets is not None else ["live store"] * len(rows)
    accesses = list(accesses) if accesses is not None else ["rw"] * len(rows)
    c = _tally(states)
    sm = _summary_line(c) if summary is None else summary
    sl = _state_line(c) if state_line is None else state_line
    kl = _kind_line(_count(kinds, KINDS)) if kind_line is None else kind_line
    tl = _target_line(_count(targets, TARGETS)) if target_line is None else target_line
    ul = _unit_line(kinds.count("call")) if unit_line is None else unit_line
    cl = _ceiling_line(c["direct"]) if ceiling_line is None else ceiling_line
    head = (
        f"# ledger\n\n## Summary\n\n{sm}\n## 1. Population\n\ntext\n{ul}{kl}{tl}{sl}{cl}\n"
        "## 2. The ledger\n\n" + TABLE_HEAD
    )
    body = "".join(
        _row(i + 1, r, states[i], kinds[i], targets[i], accesses[i]) for i, r in enumerate(rows)
    )
    return head + body + FOOTER


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


def _make_repo(tmp_path, files, rows, untracked=None, ledger_text=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "init", "-q")
    for rel, text in files.items():
        p = tmp_path / "src" / "engram" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (tmp_path / "docs" / "internal").mkdir(parents=True)
    (tmp_path / "docs" / "internal" / "2652-migration-ledger.md").write_text(
        ledger_text if ledger_text is not None else _ledger(rows), encoding="utf-8"
    )
    _git(tmp_path, "add", "-A")
    for rel, text in (untracked or {}).items():
        p = tmp_path / "src" / "engram" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def _run(root):
    return subprocess.run(
        [sys.executable, str(TOOL), "--root", str(root)],
        capture_output=True, text=True,
    )




def test_clause1_real_ledger_matches_real_tree():
    r = _run(REPO)
    assert r.returncode == 0, r.stdout + r.stderr


def test_clause2_added_connect_without_row_fails_naming_file_and_counts(tmp_path):
    root = _make_repo(
        tmp_path,
        {"a.py": "x\n" + L(1, 2), "b.py": L(1)},
        [C("a.py", 2), C("b.py", 1)],
    )
    r = _run(root)
    assert r.returncode == 1
    assert "a.py: ledger 1 rows, tree 2 lines" in r.stdout
    assert "b.py" not in r.stdout.split("add/remove")[0]
    assert "add/remove a Section-2 row in docs/internal/2652-migration-ledger.md" in r.stdout


def test_clause3_row_for_file_without_connect_fails(tmp_path):
    root = _make_repo(
        tmp_path,
        {"a.py": L(1), "gone.py": "nothing here\n"},
        [C("a.py", 1), C("gone.py", 7)],
    )
    r = _run(root)
    assert r.returncode == 1
    assert "gone.py: ledger 1 rows, tree 0 lines" in r.stdout


def test_clause4_line_drift_only_passes(tmp_path):
    root = _make_repo(
        tmp_path,
        {"a.py": "\n\n\n" + L(1, 2)},
        [C("a.py", 1), C("a.py", 2)],
    )
    r = _run(root)
    assert r.returncode == 0, r.stdout + r.stderr


def test_clause5_untracked_file_not_counted(tmp_path):
    root = _make_repo(
        tmp_path,
        {"a.py": L(1)},
        [C("a.py", 1)],
        untracked={"scratch.py": L(1)},
    )
    r = _run(root)
    assert r.returncode == 0, r.stdout + r.stderr


def test_clause6_unparseable_section2_fails_loudly(tmp_path):
    root = _make_repo(
        tmp_path,
        {"a.py": L(1)},
        [],
        ledger_text="# ledger\n\n## 2. The ledger\n\nno table here\n\n## 3. x\n",
    )
    r = _run(root)
    assert r.returncode == 1
    assert "could not parse" in (r.stdout + r.stderr)


def test_clause6b_no_section2_heading_fails_loudly(tmp_path):
    root = _make_repo(tmp_path, {"a.py": L(1)}, [], ledger_text="# nothing\n")
    r = _run(root)
    assert r.returncode == 1
    assert "could not parse" in (r.stdout + r.stderr)


def test_clause7_unreadable_tracked_file_fails_loudly_naming_it(tmp_path):
    # An unreadable file may hide connect lines; skipping it would let the
    # guard report consistent. Root reads anyway, so the setup cannot hold.
    import os

    import pytest

    if os.geteuid() == 0:
        pytest.skip("root can read a chmod 000 file")
    root = _make_repo(
        tmp_path, {"a.py": L(1), "locked.py": L(1)}, [C("a.py", 1), C("locked.py", 1)]
    )
    locked = root / "src" / "engram" / "locked.py"
    locked.chmod(0)
    try:
        r = _run(root)
    finally:
        locked.chmod(0o644)
    assert r.returncode == 1
    assert "could not read src/engram/locked.py:" in r.stdout
    assert "a.py" not in r.stdout


def test_clause8_section3_row_naming_a_file_is_not_counted(tmp_path):
    # Section 3 rows have the same `| N | `file:line` ...` shape as Section 2
    # rows. Counting them would turn a consistent ledger red (a.py would read
    # 2 rows vs 1 line; zzz.py 1 row vs 0 lines).
    text = _ledger([C("a.py", 1)]).replace(
        "nothing path-shaped here\n",
        "| 1 | `a.py:1` (x) |\n| 2 | `zzz.py:9` (x) |\n",
    )
    assert "`zzz.py:9`" in text and "## 3." in text
    root = _make_repo(tmp_path, {"a.py": L(1)}, [], ledger_text=text)
    r = _run(root)
    assert r.returncode == 0, r.stdout + r.stderr


def test_clause9_outside_a_checkout_exits_1_with_one_line(tmp_path):
    (tmp_path / "docs" / "internal").mkdir(parents=True)
    (tmp_path / "docs" / "internal" / "2652-migration-ledger.md").write_text(
        _ledger([C("a.py", 1)]), encoding="utf-8"
    )
    r = _run(tmp_path)
    assert r.returncode == 1
    assert r.stdout.strip() == f"not a git checkout: {tmp_path}"
    assert "Traceback" not in r.stderr


# ---- Section-1 state tally vs the Section-2 rows (contract C1-C7) ----

FILES1 = {"a.py": L(1)}


def _run_ledger(tmp_path, text):
    return _run(_make_repo(tmp_path, FILES1, [], ledger_text=text))


def test_c1_consistent_tally_passes(tmp_path):
    text = _ledger([C("a.py", 1)], states=["behind-flag"])
    r = _run_ledger(tmp_path, text)
    assert r.returncode == 0, r.stdout + r.stderr


def test_c1b_mixed_states_consistent_passes(tmp_path):
    files = {"a.py": L(*range(1, 6))}
    states = ["owner", "direct", "behind-flag", "flag-on", OOS]
    text = _ledger([C("a.py", i + 1) for i in range(5)], states=states)
    r = _run(_make_repo(tmp_path, files, [], ledger_text=text))
    assert r.returncode == 0, r.stdout + r.stderr


def test_c2_state_line_disagrees_names_state_numbers_and_line(tmp_path):
    c = _tally(["direct"])
    c["direct"] = 39
    text = _ledger([C("a.py", 1)], state_line=_state_line(c))
    r = _run_ledger(tmp_path, text)
    assert r.returncode == 1
    assert "section 1 state line: direct says 39, rows give 1" in r.stdout
    assert "summary sentence" not in r.stdout


def test_c3_summary_sentence_disagrees_names_that_line(tmp_path):
    c = _tally(["direct"])
    c["direct"] = 38
    c["behind-flag"] = 1
    text = _ledger([C("a.py", 1)], summary=_summary_line(c))
    r = _run_ledger(tmp_path, text)
    assert r.returncode == 1
    assert "section 1 summary sentence: direct says 38, rows give 1" in r.stdout
    assert "section 1 summary sentence: behind-flag says 1, rows give 0" in r.stdout
    assert "state line" not in r.stdout


def test_c3b_summary_total_must_equal_sum_of_live_states(tmp_path):
    good = _summary_line(_tally(["direct"]))
    bad = good.replace("State of the 1 live-store", "State of the 9 live-store")
    assert bad != good
    r = _run_ledger(tmp_path, _ledger([C("a.py", 1)], summary=bad))
    assert r.returncode == 1
    assert "section 1 summary sentence: total says 9, rows give 1" in r.stdout


def test_c4_missing_state_line_fails_loudly(tmp_path):
    r = _run_ledger(tmp_path, _ledger([C("a.py", 1)], state_line=""))
    assert r.returncode == 1
    assert "could not parse section 1 tally: no `- **state:**` line" in r.stdout


def test_c4b_missing_summary_sentence_fails_loudly(tmp_path):
    r = _run_ledger(tmp_path, _ledger([C("a.py", 1)], summary=""))
    assert r.returncode == 1
    assert "could not parse section 1 tally: no summary sentence" in r.stdout


def test_c4c_unparseable_tally_line_fails_loudly(tmp_path):
    r = _run_ledger(
        tmp_path, _ledger([C("a.py", 1)], state_line="- **state:** direct one · owner none\n")
    )
    assert r.returncode == 1
    assert "could not parse section 1 tally" in r.stdout


def test_c4d_tally_line_missing_a_state_key_fails_loudly(tmp_path):
    r = _run_ledger(
        tmp_path, _ledger([C("a.py", 1)], state_line="- **state:** direct 1 · out of scope 0\n")
    )
    assert r.returncode == 1
    assert "could not parse section 1 tally" in r.stdout


def test_c5_no_recognised_state_value_fails_loudly(tmp_path):
    # Every row carries a state the guard does not know: zero parsed states
    # must not read as a consistent (0 = 0) tally.
    text = _ledger([C("a.py", 1)], states=["flagon"])
    r = _run_ledger(tmp_path, text)
    assert r.returncode == 1
    assert "could not parse Section 2 states" in r.stdout


def test_c5b_no_state_column_in_header_fails_loudly(tmp_path):
    text = _ledger([C("a.py", 1)]).replace(" state |", " status |", 1)
    r = _run_ledger(tmp_path, text)
    assert r.returncode == 1
    assert "could not parse Section 2 states" in r.stdout


def test_c6_unknown_state_value_names_row_and_value(tmp_path):
    files = {"a.py": L(1, 2, 3)}
    rows = [C("a.py", 1), C("a.py", 2), C("a.py", 3)]
    text = _ledger(rows, states=["direct", "behind flag", "direct"])
    r = _run(_make_repo(tmp_path, files, [], ledger_text=text))
    assert r.returncode == 1
    assert "row 2: unknown state 'behind flag'" in r.stdout


def test_c6b_flagon_typo_names_row_and_value(tmp_path):
    text = _ledger([C("a.py", 1)], states=["direct"]).replace("| direct |", "| flagon |", 1)
    r = _run_ledger(tmp_path, text)
    assert r.returncode == 1
    assert "row 1: unknown state 'flagon'" in r.stdout


def test_c6c_state_found_by_header_name_not_index(tmp_path):
    # State column moved to position 3 and another column holds the word
    # `retired` in free text: a fixed index would read the wrong cell.
    files = {"a.py": L(1, 2)}
    head = (
        "# l\n\n## Summary\n\n" + _summary_line(_tally(["direct", "owner"]))
        + "\n## 1. P\n\n" + _unit_line(2) + _kind_line({"call": 2, "prose": 0})
        + _target_line(_count(["live store"] * 2, TARGETS))
        + _state_line(_tally(["direct", "owner"])) + _ceiling_line(1)
        + "\n## 2. The ledger\n\n| # | site | kind | target | state | note |\n|---|---|---|---|---|---|\n"
    )
    body = (
        "| 1 | " + C("a.py", 1) + " | call | live store | direct | retired soon |\n"
        "| 2 | " + C("a.py", 2) + " | call | live store | owner | x |\n"
    )
    r = _run(_make_repo(tmp_path, files, [], ledger_text=head + body + FOOTER))
    assert r.returncode == 0, r.stdout + r.stderr


def test_c6d_row_with_wrong_cell_count_fails_loudly(tmp_path):
    text = _ledger([C("a.py", 1)]).replace("| rw | x |", "| rw | x | y |", 1)
    r = _run_ledger(tmp_path, text)
    assert r.returncode == 1
    assert "row 1: has 10 cells, header has 9" in r.stdout


def test_c7_real_ledger_tally_matches_rows():
    r = _run(REPO)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "section 1" not in r.stdout


# ---- kind / target / unit tallies are derived from the rows too (#2652) ----


def _two(**kw):
    return _ledger([C("a.py", 1), C("a.py", 2)], **kw)


def _run2(tmp_path, text):
    return _run(_make_repo(tmp_path, {"a.py": L(1, 2)}, [], ledger_text=text))


def test_k1_consistent_mixed_kinds_and_targets_pass(tmp_path):
    kinds = ["call", "prose", "call", "call", "prose"]
    targets = ["live store", "n/a (prose)", "parameter", "other DB", "n/a (prose)"]
    text = _ledger([C("a.py", i + 1) for i in range(5)], kinds=kinds, targets=targets)
    r = _run(_make_repo(tmp_path, {"a.py": L(*range(1, 6))}, [], ledger_text=text))
    assert r.returncode == 0, r.stdout + r.stderr


def test_k2_kind_line_number_alone_changed_fails_and_only_kind_fires(tmp_path):
    # Discriminating control: mutate ONLY the kind line's number.
    good = _two()
    bad = good.replace("- **kind:** call 2 · prose 0", "- **kind:** call 3 · prose 0")
    assert bad != good
    assert _run2(tmp_path / "good", good).returncode == 0
    r = _run2(tmp_path / "bad", bad)
    assert r.returncode == 1
    assert "section 1 kind: call says 3, rows give 2" in r.stdout
    assert "section 1 state" not in r.stdout and "row " not in r.stdout


def test_k3_prose_count_disagrees(tmp_path):
    text = _two(kinds=["call", "prose"], targets=["live store", "n/a (prose)"],
                kind_line="- **kind:** call 2 · prose 0\n")
    r = _run2(tmp_path, text)
    assert r.returncode == 1
    assert "section 1 kind: call says 2, rows give 1" in r.stdout
    assert "section 1 kind: prose says 0, rows give 1" in r.stdout


def test_k4_unknown_kind_names_row_and_value(tmp_path):
    text = _two().replace("| call |", "| calls |", 1)
    r = _run2(tmp_path, text)
    assert r.returncode == 1
    assert "row 1: unknown kind 'calls'" in r.stdout


def test_k5_kind_found_by_header_name_and_not_by_substring(tmp_path):
    # Decoy: a whole-row substring count of `call` would see the word in the
    # prose row's target and note. Columns are also reordered.
    files = {"a.py": L(1, 2)}
    head = (
        "# l\n\n## Summary\n\n" + _summary_line(_tally(["direct", "direct"]))
        + "\n## 1. P\n\n" + _unit_line(1) + _kind_line({"call": 1, "prose": 1})
        + _target_line({"live store": 1, "parameter": 0, "other DB": 0,
                        "n/a (prose)": 1, "unresolved": 0})
        + _state_line(_tally(["direct", "direct"])) + _ceiling_line(2)
        + "\n## 2. The ledger\n\n| # | site | note | target | state | kind |\n|---|---|---|---|---|---|\n"
    )
    body = (
        "| 1 | " + C("a.py", 1) + " | call call call | live store: call | direct | call |\n"
        "| 2 | " + C("a.py", 2) + " | call it | n/a — call in a comment | direct | prose |\n"
    )
    r = _run(_make_repo(tmp_path, files, [], ledger_text=head + body + FOOTER))
    assert r.returncode == 0, r.stdout + r.stderr


def test_k6_missing_or_unparseable_kind_line_fails_loudly(tmp_path):
    r = _run2(tmp_path / "a", _two(kind_line=""))
    assert r.returncode == 1
    assert "could not parse section 1 tally: no `- **kind:**` line" in r.stdout
    r = _run2(tmp_path / "b", _two(kind_line="- **kind:** call two\n"))
    assert r.returncode == 1
    assert "could not parse section 1 tally: `- **kind:**` line lacks call, prose" in r.stdout
    r = _run2(tmp_path / "c", _two(kind_line="- **kind:** call 2 · prose 0\n" * 2))
    assert r.returncode == 1
    assert "more than one `- **kind:**` line" in r.stdout


def test_g1_target_line_disagrees_names_category_and_numbers(tmp_path):
    text = _two(targets=["live store", "parameter"],
                target_line="- **target:** live store 2 · parameter 0 · other DB 0 · "
                            "n/a (prose) 0 · unresolved 0\n")
    r = _run2(tmp_path, text)
    assert r.returncode == 1
    assert "section 1 target: live store says 2, rows give 1" in r.stdout
    assert "section 1 target: parameter says 0, rows give 1" in r.stdout


def test_g2_every_category_prefix_form_classifies(tmp_path):
    cells = {
        "live store": ["live store", "live store — free", "live store: free"],
        "parameter": ["parameter (`<db path>` placeholder)", "parameter — free"],
        "other DB": ["other DB: free", "other DB"],
        "n/a (prose)": ["n/a (site: module docstring)", "n/a — docstring", "n/a (prose)"],
        "unresolved": ["unresolved — who knows"],
    }
    flat = [(cat, cell) for cat, cs in cells.items() for cell in cs]
    n = len(flat)
    c = _count([cat for cat, _ in flat], TARGETS)
    text = _ledger([C("a.py", i + 1) for i in range(n)], target_line=_target_line(c))
    for i, (_cat, cell) in enumerate(flat):
        old = f"| {i + 1} | {C('a.py', i + 1)} | call | live store: free text |"
        assert old in text
        text = text.replace(old, f"| {i + 1} | {C('a.py', i + 1)} | call | {cell} |", 1)
    r = _run(_make_repo(tmp_path, {"a.py": L(*range(1, n + 1))}, [], ledger_text=text))
    assert r.returncode == 0, r.stdout + r.stderr


def test_g3_unknown_target_names_row_and_prefix(tmp_path):
    text = _two().replace("live store: free text", "elsewhere: free text", 1)
    r = _run2(tmp_path, text)
    assert r.returncode == 1
    assert "row 1: unknown target 'elsewhere'" in r.stdout


def test_g3b_category_must_end_at_a_word_boundary(tmp_path):
    text = _two().replace("live store: free text", "live stores: free text", 1)
    r = _run2(tmp_path, text)
    assert r.returncode == 1
    assert "row 1: unknown target 'live stores'" in r.stdout


def test_g4_missing_or_unparseable_target_line_fails_loudly(tmp_path):
    r = _run2(tmp_path / "a", _two(target_line=""))
    assert r.returncode == 1
    assert "could not parse section 1 tally: no `- **target:**` line" in r.stdout
    r = _run2(tmp_path / "b", _two(target_line="- **target:** live store 2 · parameter 0\n"))
    assert r.returncode == 1
    assert "`- **target:**` line lacks other DB, n/a (prose), unresolved" in r.stdout


def test_u1_unit_line_call_count_must_equal_derived_call_rows(tmp_path):
    r = _run2(tmp_path / "a", _two(unit_line=_unit_line(3, nlines=2)))
    assert r.returncode == 1
    assert "section 1 unit: call rows says 3, rows give 2" in r.stdout
    r = _run2(tmp_path / "b", _two(unit_line=_unit_line(2, nlines=5)))
    assert r.returncode == 1
    assert "section 1 unit: lines says 5, rows give 2" in r.stdout


def test_u2_connects_number_is_not_checked(tmp_path):
    assert _run2(tmp_path, _two(unit_line=_unit_line(2, nconnects=999))).returncode == 0


def test_u3_missing_or_unparseable_unit_line_fails_loudly(tmp_path):
    r = _run2(tmp_path / "a", _two(unit_line=""))
    assert r.returncode == 1
    assert "could not parse section 1 tally: no `- **unit:**` line" in r.stdout
    r = _run2(tmp_path / "b", _two(unit_line="- **unit:** one row per line.\n"))
    assert r.returncode == 1
    assert "`- **unit:**` line lacks 'the N `call` rows are N lines'" in r.stdout


def test_u4_unit_counts_call_rows_not_all_rows(tmp_path):
    text = _two(kinds=["call", "prose"], targets=["live store", "n/a (prose)"])
    assert _run2(tmp_path, text).returncode == 0


# ---- round 2: claimed-but-absent, every target category, failure paths ----


def _target_line_with(**override):
    base = {"live store": 2, "parameter": 0, "other DB": 0, "n/a (prose)": 0, "unresolved": 0}
    base.update({k.replace("_", " "): v for k, v in override.items()})
    return "- **target:** " + " · ".join(f"{k} {base[k]}" for k in TARGETS) + "\n"


def test_r1_claimed_but_absent_category_is_reported(tmp_path):
    # Section 1 claims a count for a category NO row has: the rows give 0.
    # Catches an implementation that iterates only over the keys the rows hold.
    r = _run2(tmp_path / "t", _two(target_line=_target_line_with(unresolved=3)))
    assert r.returncode == 1
    assert "section 1 target: unresolved says 3, rows give 0" in r.stdout
    assert r.stdout.count("section 1 target:") == 1
    r = _run2(tmp_path / "k", _two(kind_line="- **kind:** call 2 · prose 5\n"))
    assert r.returncode == 1
    assert "section 1 kind: prose says 5, rows give 0" in r.stdout
    assert r.stdout.count("section 1 kind:") == 1


def test_r2_each_target_category_is_compared_on_its_own(tmp_path):
    # Rows give live store 1 plus one row of the category under test; Section 1
    # drops that one category's count to 0 and nothing else. Catches an
    # implementation that compares only a subset of the five categories.
    for i, cat in enumerate(("parameter", "other DB", "n/a (prose)", "unresolved")):
        kinds = ["call", "prose" if cat == "n/a (prose)" else "call"]
        claimed = {k: 0 for k in TARGETS}
        claimed["live store"] = 1
        line = "- **target:** " + " · ".join(f"{k} {claimed[k]}" for k in TARGETS) + "\n"
        r = _run2(tmp_path / str(i), _two(targets=["live store", cat], kinds=kinds,
                                          target_line=line))
        assert r.returncode == 1, cat
        assert f"section 1 target: {cat} says 0, rows give 1" in r.stdout, cat
        assert r.stdout.count("section 1 target:") == 1, cat


def test_r3_missing_kind_or_target_column_fails_loudly(tmp_path):
    good = _two()
    r = _run2(tmp_path / "k", good.replace(" kind |", " type |", 1))
    assert r.returncode == 1
    assert "could not parse Section 2 kinds: no `kind` column in the table header" in r.stdout
    assert "could not parse Section 2 targets" not in r.stdout
    r = _run2(tmp_path / "t", good.replace(" target |", " dest |", 1))
    assert r.returncode == 1
    assert "could not parse Section 2 targets: no `target` column in the table header" in r.stdout
    assert "could not parse Section 2 kinds" not in r.stdout


def test_r4_repeated_target_or_unit_line_fails_loudly(tmp_path):
    r = _run2(tmp_path / "t", _two(target_line=_target_line_with() * 2))
    assert r.returncode == 1
    assert "could not parse section 1 tally: more than one `- **target:**` line" in r.stdout
    r = _run2(tmp_path / "u", _two(unit_line=_unit_line(2) * 2))
    assert r.returncode == 1
    assert "could not parse section 1 tally: more than one `- **unit:**` line" in r.stdout


# ---- Section-2 citations are function + anchor, verified (contract A1-A11, #3704) ----

SRC_A = (
    "import sqlite3\n\n"
    "def one(p):\n"
    "    first = sqlite3.connect(p)\n"
    "    return first\n\n"
    "def two(p):\n"
    "    second = sqlite3.connect(p)\n"
    "    return second\n\n"
    "class K:\n"
    "    def meth(self, p):\n"
    "        self.h = sqlite3.connect(p)\n"
)
GOOD_A = [
    ("a.py", "one()", "first = sqlite3.connect("),
    ("a.py", "two()", "second = sqlite3.connect("),
    ("a.py", "K.meth()", "self.h = sqlite3.connect("),
]


def _cite(path, fn, anchor):
    return f"`{path}` `{fn}` `{anchor}`"


def _cites_run(tmp_path, files, cites):
    return _run(_make_repo(tmp_path, files, [_cite(*c) for c in cites]))


def _with(i, cite):
    """GOOD_A with row i (0-based) replaced."""
    out = list(GOOD_A)
    out[i] = cite
    return out


def test_a1_unique_anchor_in_named_function_on_a_connect_line_passes(tmp_path):
    r = _cites_run(tmp_path, {"a.py": SRC_A}, GOOD_A)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a1b_module_level_and_non_python_citations_pass(tmp_path):
    files = {
        "a.py": "import sqlite3\nm = sqlite3.connect(p)\n",
        "d.md": "text\n`s = sqlite3.connect(x)` in a doc\n",
    }
    cites = [("a.py", "<module>", "m = sqlite3.connect("), ("d.md", "—", "s = sqlite3.connect(")]
    r = _cites_run(tmp_path, files, cites)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a2_anchor_absent_in_function_names_row_file_function_anchor(tmp_path):
    r = _cites_run(
        tmp_path, {"a.py": SRC_A}, _with(1, ("a.py", "two()", "nothere = sqlite3.connect("))
    )
    assert r.returncode == 1
    assert "row 2: a.py two(): anchor not found: `nothere = sqlite3.connect(`" in r.stdout
    assert "row 1" not in r.stdout and "row 3" not in r.stdout


def test_a3_anchor_twice_in_function_is_ambiguous(tmp_path):
    src = "import sqlite3\ndef f(p):\n    c = sqlite3.connect(p)\n    c = sqlite3.connect(q)\n"
    r = _cites_run(tmp_path, {"a.py": src}, [("a.py", "f()", "c = sqlite3.connect(")])
    assert r.returncode == 1
    assert "row 1: a.py f(): ambiguous anchor (2 occurrences, 1 row): `c = sqlite3.connect(`" in r.stdout


def test_a4_anchor_unique_in_file_but_outside_function_fails(tmp_path):
    r = _cites_run(
        tmp_path, {"a.py": SRC_A}, _with(0, ("a.py", "one()", "second = sqlite3.connect("))
    )
    assert r.returncode == 1
    assert "row 1: a.py one(): anchor not in function: `second = sqlite3.connect(`" in r.stdout
    assert "row 2" not in r.stdout


def test_a5_named_function_does_not_exist(tmp_path):
    r = _cites_run(
        tmp_path, {"a.py": SRC_A}, _with(0, ("a.py", "nope()", "first = sqlite3.connect("))
    )
    assert r.returncode == 1
    assert "row 1: a.py nope(): function not found" in r.stdout


def test_a5b_method_needs_its_class_qualifier(tmp_path):
    r = _cites_run(
        tmp_path, {"a.py": SRC_A}, _with(2, ("a.py", "meth()", "self.h = sqlite3.connect("))
    )
    assert r.returncode == 1
    assert "row 3: a.py meth(): function not found" in r.stdout


def test_a6_anchor_line_without_connect_fails(tmp_path):
    # `return first` is unique in one() but is not a connect line: a row must
    # not be anchorable to an arbitrary unique string.
    r = _cites_run(tmp_path, {"a.py": SRC_A}, _with(0, ("a.py", "one()", "return first")))
    assert r.returncode == 1
    assert "row 1: a.py one(): anchor line has no sqlite3.connect(: `return first`" in r.stdout


def test_a7_old_line_number_form_is_rejected(tmp_path):
    text = _ledger([C("a.py", 1)]).replace(C("a.py", 1), "`a.py:1` (fn)")
    assert "`a.py:1` (fn)" in text
    r = _run(_make_repo(tmp_path, {"a.py": L(1)}, [], ledger_text=text))
    assert r.returncode == 1
    assert "row 1: line-number citation `a.py:1`" in r.stdout


def test_a7b_cell_not_in_the_three_part_form_fails(tmp_path):
    text = _ledger([C("a.py", 1)]).replace(C("a.py", 1), "`a.py` (fn)")
    r = _run(_make_repo(tmp_path, {"a.py": L(1)}, [], ledger_text=text))
    assert r.returncode == 1
    assert "row 1: citation is not `path` `function()` `anchor`" in r.stdout


def test_a8_line_drift_above_cited_line_stays_green(tmp_path):
    files = {"a.py": SRC_A, "b.py": L(1)}
    root = _make_repo(
        tmp_path, files, [_cite(*c) for c in GOOD_A + [("b.py", "<module>", "c1 = sqlite3.connect(")]]
    )
    assert _run(root).returncode == 0
    a = root / "src" / "engram" / "a.py"
    a.write_text("import os\n" * 37 + a.read_text(encoding="utf-8"), encoding="utf-8")
    r = _run(root)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a9_unparseable_python_file_fails_not_skipped(tmp_path):
    r = _cites_run(
        tmp_path,
        {"a.py": "def (:\nc = sqlite3.connect(p)\n"},
        [("a.py", "f()", "c = sqlite3.connect(")],
    )
    assert r.returncode == 1
    assert "row 1: a.py: could not parse as Python" in r.stdout


def test_a9b_python_shebang_script_without_suffix_is_parsed_as_python(tmp_path):
    src = "#!/usr/bin/env python3\nimport sqlite3\ndef f(p):\n    c = sqlite3.connect(p)\n"
    ok = _cites_run(tmp_path / "ok", {"tool": src}, [("tool", "f()", "c = sqlite3.connect(")])
    assert ok.returncode == 0, ok.stdout + ok.stderr
    bad = _cites_run(tmp_path / "bad", {"tool": src}, [("tool", "g()", "c = sqlite3.connect(")])
    assert bad.returncode == 1
    assert "row 1: tool g(): function not found" in bad.stdout


def test_a9c_function_slot_must_match_file_kind(tmp_path):
    files = {"a.py": SRC_A, "d.md": "s = sqlite3.connect(x)\n"}
    cites = _with(0, ("a.py", "—", "first = sqlite3.connect(")) + [
        ("d.md", "f()", "s = sqlite3.connect(")
    ]
    r = _cites_run(tmp_path, files, cites)
    assert r.returncode == 1
    assert "row 1: a.py —: Python file needs a function or <module>" in r.stdout
    assert "row 4: d.md f(): non-Python file takes — as its function" in r.stdout


def test_a10_per_file_count_still_fails_when_citations_are_valid(tmp_path):
    src = (
        "import sqlite3\ndef f(p):\n    a = sqlite3.connect(p)\n"
        "    b = sqlite3.connect(p)\n    c = sqlite3.connect(p)\n"
    )
    r = _cites_run(
        tmp_path,
        {"a.py": src},
        [("a.py", "f()", "a = sqlite3.connect("), ("a.py", "f()", "b = sqlite3.connect(")],
    )
    assert r.returncode == 1
    assert "a.py: ledger 2 rows, tree 3 lines" in r.stdout
    assert "anchor" not in r.stdout


def test_a11_real_ledger_citations_all_verify():
    r = _run(REPO)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "line-number citation" not in r.stdout and "anchor" not in r.stdout


# ---- shared anchors: N rows citing one (path, function, anchor) need N occurrences ----

TWICE = "import sqlite3\ndef f(p):\n    c = sqlite3.connect(p)\n    c = sqlite3.connect(q)\n"
TWICE_CITE = ("a.py", "f()", "c = sqlite3.connect(")


def test_s1_two_rows_sharing_an_anchor_that_occurs_twice_pass(tmp_path):
    r = _cites_run(tmp_path, {"a.py": TWICE}, [TWICE_CITE] * 2)
    assert r.returncode == 0, r.stdout + r.stderr


def test_s2_two_rows_sharing_an_anchor_that_occurs_once_fail_naming_both(tmp_path):
    src = "import sqlite3\ndef f(p):\n    c = sqlite3.connect(p)\n"
    r = _cites_run(tmp_path, {"a.py": src}, [TWICE_CITE] * 2)
    assert r.returncode == 1
    assert "rows 1, 2: a.py f(): anchor cited by 2 rows, found 1: `c = sqlite3.connect(`" in r.stdout


def test_s3_one_row_whose_anchor_occurs_twice_is_ambiguous(tmp_path):
    r = _cites_run(tmp_path, {"a.py": TWICE}, [TWICE_CITE])
    assert r.returncode == 1
    assert "row 1: a.py f(): ambiguous anchor (2 occurrences, 1 row): `c = sqlite3.connect(`" in r.stdout


def test_s4_three_rows_anchor_occurs_twice_fails(tmp_path):
    r = _cites_run(tmp_path, {"a.py": TWICE}, [TWICE_CITE] * 3)
    assert r.returncode == 1
    assert "rows 1, 2, 3: a.py f(): anchor cited by 3 rows, found 2" in r.stdout


# ---- line numbering must match ast (F) and <module> scope (M) ----


def test_f1_form_feed_between_defs_does_not_shift_the_later_function(tmp_path):
    # str.splitlines() also splits on \f, so its numbers drift from ast's.
    src = "import sqlite3\ndef a(p):\n    x = 1\n\x0c\ndef b(p):\n    c = sqlite3.connect(p)\n"
    r = _cites_run(tmp_path, {"a.py": src}, [("a.py", "b()", "c = sqlite3.connect(")])
    assert r.returncode == 0, r.stdout + r.stderr


def test_f2_drift_must_not_move_a_connect_line_into_the_wrong_function(tmp_path):
    # The connect line is in a(); with drifted numbering it lands inside b()'s
    # ast span, so a row citing b() would wrongly pass.
    src = "import sqlite3\n\x0c\ndef a(p):\n    c = sqlite3.connect(p)\ndef b(p):\n    return 1\n"
    r = _cites_run(tmp_path, {"a.py": src}, [("a.py", "b()", "c = sqlite3.connect(")])
    assert r.returncode == 1
    assert "row 1: a.py b(): anchor not in function: `c = sqlite3.connect(`" in r.stdout


def test_f3_other_unicode_line_separators_do_not_shift_numbering(tmp_path):
    src = "import sqlite3\n# a\u2028b \x85 \x1c\ndef a(p):\n    c = sqlite3.connect(p)\ndef b(p):\n    return 1\n"
    r = _cites_run(tmp_path, {"a.py": src}, [("a.py", "a()", "c = sqlite3.connect(")])
    assert r.returncode == 0, r.stdout + r.stderr


def test_m1_module_scope_excludes_defs_with_the_same_anchor(tmp_path):
    src = "import sqlite3\ndef f(p):\n    c = sqlite3.connect(p)\nc = sqlite3.connect(p)\n"
    r = _cites_run(
        tmp_path, {"a.py": src},
        [("a.py", "f()", "c = sqlite3.connect("), ("a.py", "<module>", "c = sqlite3.connect(")],
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_m2_class_body_line_counts_as_module_level(tmp_path):
    src = "import sqlite3\nclass K:\n    c = sqlite3.connect(p)\n    def m(self):\n        return 1\n"
    r = _cites_run(tmp_path, {"a.py": src}, [("a.py", "<module>", "c = sqlite3.connect(")])
    assert r.returncode == 0, r.stdout + r.stderr


# ---- colleague-review fold: survivors of two mutations ----


def test_t1_out_of_scope_count_in_state_line_must_match_rows(tmp_path):
    c = _tally(["direct"])
    c[OOS] = 5
    r = _run_ledger(tmp_path, _ledger([C("a.py", 1)], state_line=_state_line(c)))
    assert r.returncode == 1
    assert "section 1 state line: out of scope says 5, rows give 0" in r.stdout
    assert "summary sentence" not in r.stdout


def test_t1b_out_of_scope_count_in_summary_sentence_must_match_rows(tmp_path):
    c = _tally(["direct"])
    c[OOS] = 5
    r = _run_ledger(tmp_path, _ledger([C("a.py", 1)], summary=_summary_line(c)))
    assert r.returncode == 1
    assert "section 1 summary sentence: out of scope says 5, rows give 0" in r.stdout
    assert "state line" not in r.stdout


def test_t2_function_defined_twice_cannot_be_cited(tmp_path):
    src = "import sqlite3\ndef f():\n    pass\ndef f():\n    c = sqlite3.connect(p)\n"
    r = _cites_run(tmp_path, {"a.py": src}, [("a.py", "f()", "c = sqlite3.connect(")])
    assert r.returncode == 1
    assert "row 1: a.py f(): function defined 2 times, cannot pick one" in r.stdout


def test_sa_every_occurrence_of_a_shared_anchor_must_be_a_connect_line(tmp_path):
    # Two rows share the anchor, which occurs exactly twice; the FIRST is a
    # connect line, the SECOND is not (no open paren). Checking only the first
    # occurrence would pass.
    src = (
        "import sqlite3\ndef f(p):\n    c = sqlite3.connect(p)\n"
        "    note = 'c = sqlite3.connect'\n"
    )
    r = _cites_run(tmp_path, {"a.py": src}, [("a.py", "f()", "c = sqlite3.connect")] * 2)
    assert r.returncode == 1
    assert "rows 1, 2: a.py f(): anchor line has no sqlite3.connect(: `c = sqlite3.connect`" in r.stdout


# ---- direct-by-design: a live-store state with a CLOSED phase set (#2652 tools-11) ----


def _dbd_run(tmp_path, state):
    return _run_ledger(tmp_path, _ledger([C("a.py", 1)], states=[state]))


def test_l1_direct_by_design_pre_owner_passes(tmp_path):
    r = _dbd_run(tmp_path, "direct-by-design: pre-owner")
    assert r.returncode == 0, r.stdout + r.stderr


def test_l1b_direct_by_design_exclusive_maintenance_passes(tmp_path):
    r = _dbd_run(tmp_path, "direct-by-design: exclusive-maintenance")
    assert r.returncode == 0, r.stdout + r.stderr


def test_l1c_direct_by_design_without_a_phase_fails_naming_the_row(tmp_path):
    files = {"a.py": L(1, 2)}
    rows = [C("a.py", 1), C("a.py", 2)]
    text = _ledger(rows, states=["direct", "direct-by-design"])
    r = _run(_make_repo(tmp_path, files, [], ledger_text=text))
    assert r.returncode == 1
    assert "row 2: direct-by-design needs a phase" in r.stdout
    assert "pre-owner" in r.stdout and "exclusive-maintenance" in r.stdout
    assert "row 1:" not in r.stdout


def test_l1d_direct_by_design_with_a_phase_outside_the_set_fails_naming_the_row(tmp_path):
    r = _dbd_run(tmp_path, "direct-by-design: slower")
    assert r.returncode == 1
    assert "row 1: direct-by-design needs a phase" in r.stdout
    assert "'slower'" in r.stdout


def test_l1e_phase_near_misses_fail_naming_the_row(tmp_path):
    # The phase set is closed and matched exactly: case variants, prefixes,
    # extra words and trailing annotations never pass as a member.
    near = (
        "direct-by-design: Pre-Owner",
        "direct-by-design: pre-owner-ish",
        "direct-by-design: pre-owner, slower",
        "direct-by-design: pre-owner (bootstrap)",
    )
    for n, bad in enumerate(near):
        r = _dbd_run(tmp_path / f"case{n}", bad)
        assert r.returncode == 1, bad + r.stdout
        assert "row 1: direct-by-design needs a phase" in r.stdout, bad
        assert f"(got '{bad.split(':', 1)[1].strip()}')" in r.stdout, bad


def test_l1g_whitespace_around_the_colon_is_not_significant(tmp_path):
    # Deliberate: the phase is `.strip()`ped, like every other cell the guard
    # reads, so `direct-by-design:pre-owner` (no space) is the member `pre-owner`.
    r = _dbd_run(tmp_path, "direct-by-design:pre-owner")
    assert r.returncode == 0, r.stdout + r.stderr


def test_l1f_direct_by_design_is_its_own_state_in_both_section1_lines(tmp_path):
    files = {"a.py": L(1, 2)}
    rows = [C("a.py", 1), C("a.py", 2)]
    states = ["direct", "direct-by-design: pre-owner"]
    text = _ledger(rows, states=states)
    # The generated lines carry it as its own entry, and the live total counts it.
    assert "**direct-by-design 1**" in text
    assert "direct-by-design 1 ·" in text
    assert "State of the 2 live-store lines" in text
    assert _run(_make_repo(tmp_path / "ok", files, [], ledger_text=text)).returncode == 0
    # A stale count in either place is reported against that place.
    c = _tally(states)
    c["direct-by-design"] = 0
    bad_state = _ledger(rows, states=states, state_line=_state_line(c))
    r = _run(_make_repo(tmp_path / "s", files, [], ledger_text=bad_state))
    assert r.returncode == 1
    assert "section 1 state line: direct-by-design says 0, rows give 1" in r.stdout
    assert "summary sentence" not in r.stdout
    bad_sum = _ledger(rows, states=states, summary=_summary_line(c))
    r = _run(_make_repo(tmp_path / "m", files, [], ledger_text=bad_sum))
    assert r.returncode == 1
    assert "section 1 summary sentence: direct-by-design says 0, rows give 1" in r.stdout


# ---- direct ceiling: a new plain `direct` row is a visible decision (#2652 unit 01) ----
# Contract: Section 1 carries exactly one `- **direct ceiling:** N` line; the
# plain-`direct` count derived from the rows must equal N. Above -> a new
# direct open (three ways out named); below -> lower the ceiling; missing,
# repeated or non-numeric -> could not parse. `direct-by-design` is not counted.


def _three(states, ceiling_line=None):
    files = {"a.py": L(1, 2, 3)}
    rows = [C("a.py", 1), C("a.py", 2), C("a.py", 3)]
    return files, _ledger(rows, states=states, ceiling_line=ceiling_line)


def _run3(tmp_path, states, ceiling_line=None):
    files, text = _three(states, ceiling_line)
    return _run(_make_repo(tmp_path, files, [], ledger_text=text))


def test_dc1_real_ledger_carries_one_ceiling_equal_to_its_direct_rows():
    text = (REPO / "docs" / "internal" / "2652-migration-ledger.md").read_text(encoding="utf-8")
    section1 = text.split("\n## 2.", 1)[0]
    lines = [l for l in section1.splitlines() if l.lstrip().startswith("- **direct ceiling:**")]
    assert len(lines) == 1, lines
    r = _run(REPO)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "direct ceiling" not in r.stdout


def test_dc1b_ceiling_equal_to_direct_rows_passes(tmp_path):
    r = _run3(tmp_path, ["direct", "direct", "behind-flag"])
    assert r.returncode == 0, r.stdout + r.stderr


def test_dc2_new_direct_row_with_tallies_bumped_but_ceiling_kept_fails(tmp_path):
    # The discriminating cell: the tallies agree with the rows (3 direct), so
    # before the ceiling existed this ledger was green.
    r = _run3(tmp_path, ["direct"] * 3, ceiling_line=_ceiling_line(2))
    assert r.returncode == 1
    assert (
        "section 1 direct ceiling: rows give 3 direct, ceiling is 2: "
        "a new direct open of the live store"
    ) in r.stdout
    assert "`engramd.*_via_owner`" in r.stdout
    assert "`direct-by-design: <phase>`" in r.stdout
    assert "raise the ceiling in the same PR" in r.stdout
    assert "says" not in r.stdout  # no tally line disagrees


def test_dc3_direct_row_moved_behind_flag_without_lowering_the_ceiling_fails(tmp_path):
    r = _run3(tmp_path, ["direct", "direct", "behind-flag"], ceiling_line=_ceiling_line(3))
    assert r.returncode == 1
    assert (
        "section 1 direct ceiling: rows give 2 direct, ceiling is 3: lower the ceiling to 2"
    ) in r.stdout
    assert "a new direct open" not in r.stdout


def test_dc4_missing_ceiling_line_fails_loudly(tmp_path):
    r = _run3(tmp_path, ["direct"] * 3, ceiling_line="")
    assert r.returncode == 1
    assert "could not parse section 1 tally: no `- **direct ceiling:**` line" in r.stdout


def test_dc5_ceiling_line_twice_fails_loudly(tmp_path):
    r = _run3(tmp_path, ["direct"] * 3, ceiling_line=_ceiling_line(3) * 2)
    assert r.returncode == 1
    assert (
        "could not parse section 1 tally: more than one `- **direct ceiling:**` line"
    ) in r.stdout


def test_dc6_ceiling_without_a_number_fails_loudly(tmp_path):
    for i, value in enumerate(("eighteen", "eighteen (was 3)", "", "3.5", "-3", "٣")):
        r = _run3(tmp_path / str(i), ["direct"] * 3,
                  ceiling_line=f"- **direct ceiling:** {value}\n")
        assert r.returncode == 1, value
        assert "`- **direct ceiling:**` line lacks a number" in r.stdout, value


def test_dc6b_free_text_after_the_number_is_allowed(tmp_path):
    for i, value in enumerate(("3", "3.", "3. Only the epic owner raises it", "3 (was 2)")):
        r = _run3(tmp_path / str(i), ["direct"] * 3,
                  ceiling_line=f"- **direct ceiling:** {value}\n")
        assert r.returncode == 0, value + ": " + r.stdout


def test_dc7_direct_by_design_row_is_not_counted_against_the_ceiling(tmp_path):
    r = _run3(tmp_path, ["direct", "direct", "direct-by-design: pre-owner"],
              ceiling_line=_ceiling_line(2))
    assert r.returncode == 0, r.stdout + r.stderr


def test_dc8_ceiling_failure_does_not_hide_a_disagreeing_tally(tmp_path):
    states = ["direct"] * 3
    c = _tally(states)
    c["owner"] = 5
    files = {"a.py": L(1, 2, 3)}
    rows = [C("a.py", 1), C("a.py", 2), C("a.py", 3)]
    text = _ledger(rows, states=states, state_line=_state_line(c), ceiling_line=_ceiling_line(2))
    r = _run(_make_repo(tmp_path, files, [], ledger_text=text))
    assert r.returncode == 1
    assert "section 1 direct ceiling: rows give 3 direct, ceiling is 2" in r.stdout
    assert "section 1 state line: owner says 5, rows give 0" in r.stdout


def test_dc9_the_phrase_in_prose_is_not_a_ceiling_line(tmp_path):
    files, text = _three(["direct"] * 3)
    text = text.replace("## 1. Population\n\ntext\n",
                        "## 1. Population\n\nThe direct ceiling: 99 is mentioned here.\n"
                        "Also **direct ceiling:** 99 mid-line.\n", 1)
    r = _run(_make_repo(tmp_path, files, [], ledger_text=text))
    assert r.returncode == 0, r.stdout + r.stderr


# ---- direct-by-design: independent-check, the third phase (#4799, part of #4647) ----
# Contract (the #2652 epic owner's ruling on #4799): the phase set stays CLOSED,
# now three. `independent-check` is allowed ONLY on a row whose `access` column
# (read by header name) is `ro`, and only with a REASON in the state cell after
# the phase: `direct-by-design: independent-check — <reason>`. The two older
# phases keep their behaviour, access and all. The ceiling stays 15.

REASON = "reads the live store to compare it with the copy: through the owner it would check itself"


def _ic(reason=REASON, sep=" — "):
    return "direct-by-design: independent-check" + (sep + reason if reason is not None else "")


def _ic_run(tmp_path, state, access="ro"):
    text = _ledger([C("a.py", 1)], states=[state], accesses=[access])
    return _run_ledger(tmp_path, text)


def test_i1_independent_check_on_a_ro_row_with_a_reason_passes(tmp_path):
    r = _ic_run(tmp_path, _ic(), "ro")
    assert r.returncode == 0, r.stdout + r.stderr


def test_i2_independent_check_on_a_non_ro_row_fails_whatever_the_reason_says(tmp_path):
    for n, access in enumerate(("rw", "—", "ro, rw", "RO", "")):
        r = _ic_run(tmp_path / f"a{n}", _ic("it only reads, honest"), access)
        assert r.returncode == 1, access + r.stdout
        assert "row 1: direct-by-design: independent-check needs access `ro`" in r.stdout, access
        assert f"(got '{access}')" in r.stdout, access


def test_i3_independent_check_without_a_reason_fails_naming_the_row(tmp_path):
    for n, state in enumerate((
        "direct-by-design: independent-check",
        "direct-by-design: independent-check —",
        "direct-by-design: independent-check — ",
    )):
        r = _ic_run(tmp_path / f"r{n}", state, "ro")
        assert r.returncode == 1, state + r.stdout
        assert "row 1: direct-by-design: independent-check needs a reason" in r.stdout, state


def test_i4_unknown_phase_still_fails_and_the_failure_names_all_three(tmp_path):
    for n, bad in enumerate((
        "direct-by-design: slower",
        "direct-by-design: independent-checks — " + REASON,
        "direct-by-design: independent-check-ish — " + REASON,
        "direct-by-design: Independent-Check — " + REASON,
        "direct-by-design: independent — " + REASON,
    )):
        r = _ic_run(tmp_path / f"u{n}", bad, "ro")
        assert r.returncode == 1, bad + r.stdout
        assert "row 1: direct-by-design needs a phase" in r.stdout, bad
        for phase in ("pre-owner", "exclusive-maintenance", "independent-check"):
            assert phase in r.stdout, (bad, phase)


def test_i5_the_two_older_phases_are_unaffected_by_the_ro_rule(tmp_path):
    # Not `ro`, and still green: the ro rule applies to the new phase only.
    for n, state in enumerate(("direct-by-design: pre-owner",
                               "direct-by-design: exclusive-maintenance")):
        r = _ic_run(tmp_path / f"o{n}", state, "rw")
        assert r.returncode == 0, state + r.stdout + r.stderr
    # And they still take no reason text (l1e), the new phase's separator included.
    r = _ic_run(tmp_path / "x", "direct-by-design: pre-owner — because", "ro")
    assert r.returncode == 1
    assert "row 1: direct-by-design needs a phase" in r.stdout


def test_i6_access_is_read_by_header_name_not_by_index(tmp_path):
    # `access` sits at a different position and a neighbouring cell says `ro`
    # (or `rw`) in free text: a fixed index would read the wrong cell.
    files = {"a.py": L(1)}

    def ledger(access, note):
        c = _tally(["direct-by-design"])
        head = (
            "# l\n\n## Summary\n\n" + _summary_line(c)
            + "\n## 1. P\n\n" + _unit_line(1) + _kind_line({"call": 1, "prose": 0})
            + _target_line(_count(["live store"], TARGETS))
            + _state_line(c) + _ceiling_line(0)
            + "\n## 2. The ledger\n\n| # | site | kind | target | state | access | note |\n"
            "|---|---|---|---|---|---|---|\n"
        )
        body = f"| 1 | {C('a.py', 1)} | call | live store | {_ic()} | {access} | {note} |\n"
        return head + body + FOOTER

    ok = _run(_make_repo(tmp_path / "ok", files, [], ledger_text=ledger("ro", "rw")))
    assert ok.returncode == 0, ok.stdout + ok.stderr
    bad = _run(_make_repo(tmp_path / "bad", files, [], ledger_text=ledger("rw", "ro")))
    assert bad.returncode == 1
    assert "row 1: direct-by-design: independent-check needs access `ro`" in bad.stdout
    assert "(got 'rw')" in bad.stdout


def test_i7_independent_check_row_is_not_counted_against_the_ceiling(tmp_path):
    files = {"a.py": L(1, 2, 3)}
    text = _ledger([C("a.py", 1), C("a.py", 2), C("a.py", 3)],
                   states=["direct", "direct", _ic()], accesses=["rw", "rw", "ro"])
    r = _run(_make_repo(tmp_path, files, [], ledger_text=text))
    assert r.returncode == 0, r.stdout + r.stderr


def _real_ledger_text():
    return (REPO / "docs" / "internal" / "2652-migration-ledger.md").read_text(encoding="utf-8")


def _real_checker():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_2652_ledger_real", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_i8_real_ledger_direct_count_is_13_and_equals_the_ceiling():
    # The decision on #4799 was ROUTE 1: the ceiling stayed 15. #2652 unit 04 then removed row 81 (the
    # installer's own count, now tools/store_read.py node-count), so direct and the ceiling are 14. Row 44 (the health
    # exam's FTS check, now tools/fts_integrity_check.py behind a flag) then moved out of `direct`: 13. Row 43 (the
    # health exam's schema-version snippet, now `tools/store_read.py user-version`) then left the ledger with its
    # connect line: 12. S-1 (tool_timing.db, row 40 moved to `other DB`) took it to 11. B-2 (#5063) moved rows 3 and 15
    # behind `engramd.commit_snapshot_reads_via_owner`: 9; row 12 stays `direct` (its pre-migration caller has no flag,
    # S-2). #5093 then moved row 6 (`engram_backup.py` `verify_roundtrip()`) behind
    # `engramd.engram_backup_cli_reads_via_owner`: 8. Row 33 (the shared hook opener, whose callers are all behind
    # their own flags) then moved to `behind-flag` (#5099): 7. Row 84 (`_refuse_config_missing`, the config-missing
    # refusal's classification, now behind `engramd.config_missing_reads_via_owner`) then moved too (#5098): 6. S-2 (#2652) moved rows 5 and 12 behind
    # `engramd.setup_via_owner`: 4. Slice 4 of #5100 then moved row 76 (the viz opener, which now opens only owner-published snapshot files) out of the direct class: 3.
    # (The name keeps its stable test id.)
    # Population: the Section-2 rows whose state cell is exactly plain `direct`.
    mod = _real_checker()
    text = _real_ledger_text()
    states, problems = mod.row_states(text)
    assert not problems, problems
    plain_direct = [n for n, v in states if v == "direct"]
    ceiling, problem = mod.section1_ceiling(text)
    assert problem is None, problem
    assert len(plain_direct) == 3, plain_direct
    assert ceiling == 3


def test_i9_real_row_87_is_direct_by_design_under_independent_check_and_ro():
    mod = _real_checker()
    text = _real_ledger_text()
    states = dict(mod.row_states(text)[0])
    access = dict(mod.row_column(text, "access", "access", report_width=False)[0])
    assert states["87"].startswith("direct-by-design: independent-check"), states["87"]
    assert access["87"] == "ro"
    assert _run(REPO).returncode == 0


def _section_1(text):
    start = text.index("## 1. ")
    return text[start:text.index("\n## 2. ", start)]


def test_i10_section_1_defines_independent_check_in_one_sentence():
    # The epic owner's point 4 on #4799: Section 1 (not only the Section 2 column notes) defines the phase in one
    # sentence: what it is, who may use it, and that writes never qualify.
    sec1 = _section_1(_real_ledger_text())
    lines = [ln for ln in sec1.splitlines() if "independent-check" in ln]
    assert lines, "Section 1 does not mention the independent-check phase"
    line = " ".join(lines)
    assert "a read-only open of the live store by an operator tool whose job is to check the store or its backups" in line
    assert "going through the owner would make the check depend on what it checks" in line
    assert "writes never qualify" in line
    assert "`ro`" in line and "em dash" in line, "the definition states the ro-only rule and where the reason goes"


def test_i10_the_access_column_text_does_not_say_ro_is_only_mode_ro():
    # `ro` also covers the restore drill's immutable=1 open of a store with no -wal file.
    text = _real_ledger_text()
    assert "`ro` is `mode=ro`;" not in text
    assert "`immutable=1`" in text.split("**access:**", 1)[1].split("**state**", 1)[0]

