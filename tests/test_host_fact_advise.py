"""Contract cells for tools/host_fact_advise.py (engram issue 5134, item 2).

The tool is an ADVISORY scanner: it reports where a host fact (a home path, an
ACL entry, a numeric gid) appears in PR text, never what the text was. These
cells were written before the tool.

FIXTURES ARE ASSEMBLED FROM PARTS AT RUNTIME. The repo's own leak scrubs read a
complete home path or ACL entry written as one literal in a tracked file as a
host fact, so no shape below is a single string literal.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "host_fact_advise.py"
WORKFLOW = REPO / ".github" / "workflows" / "pr-checks.yml"

H = "ho" + "me"
U = "Us" + "ers"
ACLU = "us" + "er:"
ACLG = "gr" + "oup:"
SEP = "/"


def linux(name, rest="x"):
    return SEP + H + SEP + name + SEP + rest


def mac(name, rest="x"):
    return SEP + U + SEP + name + SEP + rest


def acl(name, perms="r-x", kind=ACLU):
    return kind + name + ":" + perms


def _load():
    spec = importlib.util.spec_from_file_location("host_fact_advise_under_test", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tool():
    return _load()


def fams(tool, text, label="t"):
    return sorted({f for (_l, _n, f) in tool.scan_text(label, text)})


def run_cli(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(TOOL), *map(str, args)],
        capture_output=True, text=True, cwd=cwd, timeout=60,
    )


def mkdiff(path, added, *, old_lines=(), ctx_before=(), ctx_after=(), start=1):
    """A one-hunk unified diff: context, removed, added, context."""
    old = list(ctx_before) + list(old_lines) + list(ctx_after)
    new = list(ctx_before) + list(added) + list(ctx_after)
    out = [
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
        f"@@ -{start},{len(old)} +{start},{len(new)} @@",
    ]
    out += [" " + c for c in ctx_before]
    out += ["-" + r for r in old_lines]
    out += ["+" + a for a in added]
    out += [" " + c for c in ctx_after]
    return "\n".join(out) + "\n"


# (a)/(c) and (b): long-form ACL ------------------------------------------------
def test_a_placeholder_acl_quiet(tool):
    assert fams(tool, acl("alice")) == []


def test_c_real_looking_acl_fires(tool):
    assert fams(tool, acl("quux")) == ["acl-long"]
    assert fams(tool, acl("quux", "rwx", ACLG)) == ["acl-long"]
    assert fams(tool, "default:" + acl("quux", "rwx")) == ["acl-long"]


def test_b_angle_and_var_never_match(tool):
    assert fams(tool, acl("<reader>")) == []
    assert fams(tool, acl("$READER")) == []
    assert fams(tool, SEP + H + SEP + "<name>" + SEP) == []
    assert fams(tool, SEP + H + SEP + "$USER" + SEP) == []


# (d) home paths -----------------------------------------------------------------
@pytest.mark.parametrize("maker,fam", [(mac, "home-mac"), (linux, "home-linux")])
def test_d_home_pairs(tool, maker, fam):
    assert fams(tool, maker("seat")) == []
    assert fams(tool, maker("quux")) == [fam]


def test_d_every_listed_placeholder_is_quiet(tool):
    names = ("seat user me you example runner shared x alice bob carol dave someone "
             "nobody root daemon wheel staff admin everyone YOUR_USER PLACEHOLDER_ONE "
             "placeholder_two 1007").split()
    for n in names:
        assert fams(tool, linux(n)) == [], n
        assert fams(tool, mac(n)) == [], n
        assert fams(tool, acl(n)) == [], n


# (e) uid and gid ----------------------------------------------------------------
def test_e_uid_quiet_gid_fires(tool):
    assert fams(tool, "uid=1007 (agent-" + "sol)") == []
    assert fams(tool, "gid=1007") == ["gid"]
    assert fams(tool, "gid=x") == []


# (f) self-exclusion by whole path -------------------------------------------------
HIT_LINE = "see " + linux("quux")


@pytest.mark.parametrize("path", [
    "tools/host_fact_advise.py",
    "tests/test_host_fact_advise.py",
])
def test_f_own_paths_quiet_other_paths_fire(tmp_path, path):
    d = tmp_path / "own.diff"
    d.write_text(mkdiff(path, [HIT_LINE]))
    r = run_cli("--diff-file", d)
    assert r.returncode == 0 and r.stdout == "", (r.stdout, r.stderr)
    d.write_text(mkdiff("other/" + path, [HIT_LINE]))
    r = run_cli("--diff-file", d)
    assert r.stdout.strip() == "other/" + path + ":1 home-linux"
    d.write_text(mkdiff("docs/x.md", [HIT_LINE]))
    assert run_cli("--diff-file", d).stdout.strip() == "docs/x.md:1 home-linux"


def test_f_the_workflow_file_is_scanned_and_the_shipped_one_is_clean(tool, tmp_path):
    # the gate-machinery file is the likeliest place for a runner path to land: it must not be exempt
    d = tmp_path / "wf.diff"
    d.write_text(mkdiff(".github/workflows/pr-checks.yml", [HIT_LINE]))
    assert run_cli("--diff-file", d).stdout.strip() == ".github/workflows/pr-checks.yml:1 home-linux"
    # ...and the file as shipped holds none (the step's own text included)
    assert tool.scan_text("wf", WORKFLOW.read_text()) == []


def test_f_same_base_name_other_directory_is_scanned(tmp_path):
    d = tmp_path / "d.diff"
    d.write_text(mkdiff("sub/tools/host_fact_advise.py", [HIT_LINE]))
    assert run_cli("--diff-file", d).stdout.strip() == "sub/tools/host_fact_advise.py:1 home-linux"


# (g) substring rule and the harness worktree id --------------------------------------
def test_g_substring_rule_and_worktree_id(tool):
    assert fams(tool, "../../.." + linux("quux")) == ["home-linux"]
    assert fams(tool, "../../.." + mac("quux")) == ["home-mac"]
    assert fams(tool, linux("agent-0123456789abcdef0")) == []
    assert fams(tool, linux("agent-quux")) == ["home-linux"]
    assert fams(tool, linux("agent-0123456789abcdef0-extra")) == ["home-linux"]


# (h) case folding and shorthand --------------------------------------------------------
def test_h_case_and_shorthand(tool):
    for n in ("Carol", "CAROL", "carol"):
        assert fams(tool, acl(n)) == [], n
    assert fams(tool, "d:u:quux:rX") == ["acl-short"]
    assert fams(tool, "d:u:carol:rX") == []
    assert fams(tool, "d:u:CAROL:rX") == []


# (i) diff: added lines only, new-file line numbers ----------------------------------------
def test_i_removed_and_context_quiet_added_fires(tmp_path):
    d = tmp_path / "i.diff"
    d.write_text(mkdiff(
        "docs/a.md", ["added " + linux("quux")],
        old_lines=["removed " + linux("quux")],
        ctx_before=["ctx " + linux("quux"), "plain"], ctx_after=["ctx2 " + linux("quux")],
        start=10,
    ))
    r = run_cli("--diff-file", d)
    assert r.returncode == 0
    assert r.stdout.strip().splitlines() == ["docs/a.md:12 home-linux"]


def test_i_added_line_that_looks_like_a_header_is_still_a_line(tmp_path):
    d = tmp_path / "q.diff"
    d.write_text(mkdiff("docs/b.md", ["++ " + linux("quux")]))
    assert run_cli("--diff-file", d).stdout.strip() == "docs/b.md:1 home-linux"


def test_i_second_file_numbering(tmp_path):
    d = tmp_path / "m.diff"
    d.write_text(
        mkdiff("a.txt", ["clean"])
        + mkdiff("b.txt", ["x", linux("quux")], start=5)
    )
    assert run_cli("--diff-file", d).stdout.strip().splitlines() == ["b.txt:6 home-linux"]


# (j) the found text is never printed ----------------------------------------------------------
def test_j_found_text_never_printed(tmp_path):
    token = "MARKERZZ" + "TOKEN"
    body = tmp_path / "body.txt"
    body.write_text(
        acl("quux" + token) + "\n" + linux("quux" + token) + "\n" + "gid=1007 " + token + "\n"
    )
    dif = tmp_path / "j.diff"
    dif.write_text(mkdiff("docs/j.md", [mac("quux" + token)]))
    r = run_cli("--text", f"body={body}", "--diff-file", dif)
    assert r.returncode == 0
    assert r.stdout.strip() != ""
    assert token not in r.stdout and token not in r.stderr
    assert "quux" not in r.stdout + r.stderr


# (k) exit codes ----------------------------------------------------------------------------------
def test_k_exit_codes(tmp_path):
    body = tmp_path / "b.txt"
    body.write_text(linux("quux"))
    assert run_cli("--text", f"body={body}").returncode == 0
    clean = tmp_path / "c.txt"
    clean.write_text("nothing here")
    r = run_cli("--text", f"body={clean}")
    assert r.returncode == 0 and r.stdout == ""
    assert run_cli("--text", f"body={tmp_path / 'missing.txt'}").returncode == 2
    assert run_cli("--diff-file", tmp_path / "missing.diff").returncode == 2
    assert run_cli().returncode == 2
    assert run_cli("--bogus").returncode == 2


# (l) two families on one line, each once ----------------------------------------------------------
def test_l_two_families_one_line(tool):
    line = acl("quux", "rwx") + " " + "u:quux:rX"
    hits = tool.scan_text("t", line)
    assert sorted(hits) == [("t", 1, "acl-long"), ("t", 1, "acl-short")]
    two = tool.scan_text("t", linux("quux") + " " + linux("quux", "y"))
    assert two == [("t", 1, "home-linux")]


# (m) never reads the real repository ------------------------------------------------------------------
def test_m_no_repo_access(tmp_path):
    src = TOOL.read_text()
    assert "subprocess" not in src and "os.system" not in src and "import git" not in src
    f = tmp_path / "t.txt"
    f.write_text(linux("quux"))
    r = run_cli("--text", f"title={f}", cwd=tmp_path)
    assert r.stdout.strip() == "title:1 home-linux"
    # no inputs -> usage error, never an implicit scan of the cwd
    assert run_cli(cwd=tmp_path).returncode == 2


# (n) gid spellings ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "gid=1007", "gid: 1007", "gid 1007", "group: 1000", "group=1000", "group 1000", "groups=4",
])
def test_n_gid_fires(tool, text):
    assert fams(tool, text) == ["gid"], text


@pytest.mark.parametrize("text", [
    "gid=x", "group:", "groups=", "uid=1007", "mask::rwx", "user::rwx", "group::r-x",
])
def test_n_quiet(tool, text):
    assert fams(tool, text) == [], text


# (o) labels never carry an absolute path ---------------------------------------------------------------------
def test_o_labels_and_messages(tmp_path):
    planted = tmp_path / "plantedDIRNAME"
    planted.mkdir()
    body = planted / "body.txt"
    body.write_text(linux("quux"))
    r = run_cli("--text", f"body={body}")
    assert r.stdout.strip() == "body:1 home-linux"
    assert "plantedDIRNAME" not in r.stdout + r.stderr

    r = run_cli("--text", f"{planted}/x={body}")
    assert r.returncode == 2
    assert "plantedDIRNAME" not in r.stdout + r.stderr
    assert run_cli("--text", f"bad label={body}").returncode == 2
    assert run_cli("--text", "nolabelsep").returncode == 2

    r = run_cli("--text", f"body={planted / 'missing.txt'}")
    assert r.returncode == 2
    assert "plantedDIRNAME" not in r.stdout + r.stderr
    r = run_cli("--diff-file", planted / "missing.diff")
    assert r.returncode == 2
    assert "plantedDIRNAME" not in r.stdout + r.stderr


def test_o_diff_header_paths_outside_repo(tmp_path):
    abs_hdr = SEP + "srv" + SEP + "elsewhere" + SEP + "f.txt"
    absdiff = (
        f"diff --git a{abs_hdr} b{abs_hdr}\n--- {abs_hdr}\n+++ {abs_hdr}\n"
        f"@@ -1,1 +1,1 @@\n+{linux('quux')}\n"
    )
    dif = tmp_path / "o.diff"
    dif.write_text(
        mkdiff("../up/f.txt", [linux("quux")])
        + mkdiff("a/../b.txt", [linux("quux")], start=3)
        + absdiff
    )
    r = run_cli("--diff-file", dif)
    assert r.returncode == 0
    lines = r.stdout.splitlines()
    assert lines, r.stderr
    assert all(ln.startswith("<outside-repo>:") for ln in lines), lines
    assert not any(ln.startswith("/") for ln in lines)
    assert "elsewhere" not in r.stdout + r.stderr and "up/f" not in r.stdout


# (p) shorthand lookbehind ---------------------------------------------------------------------------------------
def test_p_shorthand_boundary(tool):
    assert fams(tool, "legu:quux:rwx") == []
    assert fams(tool, "u:quux:rwx") == ["acl-short"]
    assert fams(tool, " ,d:u:quux:rX") == ["acl-short"]


# extras ---------------------------------------------------------------------------------------------------------
def test_adjacent_hits_are_not_swallowed(tool):
    # the quiet placeholder match must not consume the separator the real one starts on
    line = SEP + H + SEP + "seat" + SEP + H + SEP + "quux" + SEP
    assert fams(tool, line) == ["home-linux"]


def test_scan_text_returns_label_lineno_family(tool):
    text = "clean\n" + linux("quux") + "\nclean\n" + mac("quux") + "\n"
    assert tool.scan_text("body", text) == [("body", 2, "home-linux"), ("body", 4, "home-mac")]


# -- the workflow step --------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def wf():
    return yaml.safe_load(WORKFLOW.read_text())


def _step(wf):
    found = [s for s in wf["jobs"]["pr-checks"]["steps"] if str(s.get("name", "")).startswith("host-fact-advise")]
    assert len(found) == 1, [s.get("name") for s in found]
    return found[0]


def test_workflow_step_exists_advisory_and_guarded(wf):
    s = _step(wf)
    assert s.get("continue-on-error") is True
    cond = str(s.get("if", "")).strip()
    assert cond.startswith("github.event_name == 'pull_request'")
    assert "merge_group" not in cond
    steps = [x.get("name", "") for x in wf["jobs"]["pr-checks"]["steps"]]
    last_name_leak = max(i for i, n in enumerate(steps) if n.startswith("name-leak-warn"))
    assert steps.index(s["name"]) > last_name_leak
    assert "tools/host_fact_advise.py" in str(s["run"])


def test_workflow_step_never_interpolates_title_or_body_into_run(wf):
    s = _step(wf)
    run = str(s["run"])
    assert "github.event.pull_request" not in run
    for expr in re.findall(r"\$\{\{.*?\}\}", run):
        assert "github.event" not in expr, expr
    blob = json.dumps(s.get("env", {}))
    assert "github.event.pull_request.title" in blob and "github.event.pull_request.body" in blob
    assert "printf" in run


def test_workflow_step_emits_family_only_annotation(wf):
    run = str(_step(wf)["run"])
    assert "::warning file=" in run and "host-fact advise:" in run
    assert "GITHUB_STEP_SUMMARY" in run


def _run_step(wf, tmp_path, tool_path=None, file_name="f.txt"):
    bash = shutil.which("bash", path="/usr/bin:/bin")
    if bash is None or shutil.which("git") is None:
        pytest.skip("needs bash and git")
    run = str(_step(wf)["run"]).replace("tools/host_fact_advise.py", str(tool_path or TOOL))
    # the shipped script is run as written: it holds no workflow expression at all
    assert "${{" not in run
    repo = tmp_path / "r"
    repo.mkdir()

    def git(*a):
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.x", *a],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    (repo / file_name).write_text("one\n")
    git("add", file_name)
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    (repo / file_name).write_text("one\n" + linux("quux") + "\n")
    git("add", file_name)
    git("commit", "-q", "-m", "msg " + acl("quux", "rwx"))
    summary = tmp_path / "summary.md"
    env = {
        "PATH": "/usr/bin:/bin:" + str(Path(sys.executable).parent),
        "BASE_REF": base,
        "PR_TITLE": "clean title",
        "PR_BODY": "body " + "gid=1007",
        "GITHUB_STEP_SUMMARY": str(summary),
        "HOME": str(tmp_path),
    }
    r = subprocess.run([bash, "-eo", "pipefail", "-c", run], cwd=repo, env=env,
                       capture_output=True, text=True, timeout=60)
    return r, r.stdout + r.stderr, summary.read_text() if summary.exists() else ""


def test_workflow_step_executes_and_reports_labels_only(wf, tmp_path):
    r, out, text = _run_step(wf, tmp_path)
    assert r.returncode == 0, out
    assert "::warning file=f.txt,line=2::host-fact advise: home-linux" in out, out
    assert "quux" not in out + text
    assert "body:1 gid" in text and "f.txt:2 home-linux" in text
    assert re.search(r"commit:[0-9a-f]{7}:1 acl-long", text), text


def test_workflow_step_says_did_not_run_when_the_scanner_fails(wf, tmp_path):
    # continue-on-error would turn a crashed scan green; the step must say so itself
    r, out, text = _run_step(wf, tmp_path, tool_path=tmp_path / "missing_tool.py")
    assert r.returncode != 0, out
    assert "DID NOT RUN" in text, text
    assert "flagged" not in text, text


def test_workflow_base_ref_reaches_git_only_as_a_quoted_variable(wf):
    run = str(_step(wf)["run"])
    assert "${{" not in run
    assert run.count('"$BASE_REF"') >= 2 or run.count('"$BASE_REF..HEAD"') + run.count('"$BASE_REF"...HEAD') >= 2


# -- line splitting: only a newline ends a line ------------------------------------------------------------------
@pytest.mark.parametrize("sep", ["\x0c", "\x1c", "\x85", "\u2028", "\r"])
def test_q_odd_line_separators_do_not_shift_text_line_numbers(tool, sep):
    text = "a" + sep + "b\n" + linux("quux") + "\n"
    assert tool.scan_text("body", text) == [("body", 2, "home-linux")]


@pytest.mark.parametrize("sep", ["\x0c", "\x1c", "\x85", "\u2028", "\r"])
def test_q_odd_line_separators_do_not_break_diff_counts(tool, sep):
    diff = (
        "diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -0,0 +1,2 @@\n"
        "+a" + sep + "b\n+" + linux("quux") + "\n"
    )
    assert tool.scan_diff(diff) == [("f.txt", 2, "home-linux")]


def test_workflow_warning_property_is_escaped(wf, tmp_path):
    # a changed file whose name holds a comma or a colon must not break out of the ::warning file= property
    r, out, text = _run_step(wf, tmp_path, file_name="a,b:c.txt")
    assert r.returncode == 0, out
    assert "file=a%2Cb%3Ac.txt,line=2::host-fact advise: home-linux" in out, out
