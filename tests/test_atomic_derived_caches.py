"""The incidents and cornerstone-anchor caches are rebuilt by atomic replace
(#4380 burn-down).

Both caches are read by the lesson-tripwire hook on tool calls while a rebuild
may be running. A truncating write lets a reader see an empty or half-written
file. Contract:
  (a) a failure mid-write leaves the previous cache byte-identical and leaves no
      temp file behind;
  (b) a reader polling during repeated rebuilds never sees an empty or
      unparseable file;
  (c) a symlink planted at the cache path is never written through: the rebuild
      replaces the link itself (os.replace swaps the directory entry) and the
      link's target is untouched.
"""

import json
import os
import shutil
import sys
import tempfile
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

CACHES = ["incidents", "cornerstone"]


def _call(fn, **p):
    return json.loads(fn(payload_json=json.dumps(p)))


def _obs(server, tag):
    r = _call(
        server.engram_add_observation,
        url=f"https://example.com/{tag}", title=f"Src {tag}",
        quoted_text=f"{tag} verbatim quote text.",
        interpretation=f"{tag} interpretation text here.",
        claim=f"{tag} granite quarry output rose in spring.",
        quote_type="hard_data",
    )
    assert "observation_id" in r, r
    return r["observation_id"]


@pytest.fixture
def env():
    d = tempfile.mkdtemp(prefix="engram_test_atomic_caches_")
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(d)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    import engram_core

    oid = _obs(server, "lessonsrc")
    r = _call(
        server.engram_add_lesson,
        claim="When a quarry report arrives, check the season first.",
        incident_ids=oid,
        scaffolding_nudge="Check the season before reading the quarry figure.",
        logical_chain="The single quarry incident shows seasonality confounds output.",
        situation_pattern="quarry output report received",
    )
    assert "lesson_id" in r, r
    r = _call(
        server.engram_add_cornerstone,
        tag="atomic-axis", title="Check the season before reading output",
        new_frame="Season first, quarry figure second.",
        prior_frame="Quarry figure first.",
        triggering_experience="A spring rise read as a trend.",
    )
    cs = r.get("cornerstone_id") or r.get("node_id")
    ex = _obs(server, "exemplar")
    rr = _call(server.engram_register_exemplar, target_id=cs, exemplar_id=ex)
    assert "error" not in rr, rr
    yield engram_core
    shutil.rmtree(d, ignore_errors=True)


def _spec(core, which):
    if which == "incidents":
        return core._rebuild_incidents_cache, core.ERROR_INCIDENTS_PATH
    return core._rebuild_cornerstone_anchors_cache, core.CORNERSTONE_ANCHORS_PATH


def _leftovers(path):
    d = os.path.dirname(path)
    base = os.path.basename(path)
    # The sibling .lockdir directory is permanent by design; only temp files leftover.
    return [n for n in os.listdir(d)
            if n != base and base in n and not n.endswith(".lockdir")]


@pytest.mark.parametrize("which", CACHES)
def test_rebuild_output_is_valid_json_indent2(env, which):
    rebuild, path = _spec(env, which)
    rebuild()
    text = open(path).read()
    assert json.loads(text)
    assert text == json.dumps(json.loads(text), indent=2)


@pytest.mark.parametrize("which", CACHES)
def test_failure_mid_dump_keeps_old_cache_and_leaves_no_temp(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    rebuild()
    before = open(path, "rb").read()
    assert before

    def boom(*a, **k):
        raise RuntimeError("injected mid-write failure")

    # Cover both the streaming and the string form of the serializer.
    monkeypatch.setattr(env.json, "dump", boom)
    monkeypatch.setattr(env.json, "dumps", boom)
    with pytest.raises(RuntimeError):
        rebuild()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


@pytest.mark.parametrize("which", CACHES)
def test_failure_after_partial_temp_write_keeps_old_cache(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    rebuild()
    before = open(path, "rb").read()
    real = env._regular_io.write_regular_bytes_synced

    def half_then_fail(p, data):
        real(p, data[: len(data) // 2])
        raise OSError("injected disk failure")

    monkeypatch.setattr(env._regular_io, "write_regular_bytes_synced", half_then_fail)
    with pytest.raises(OSError):
        rebuild()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


@pytest.mark.parametrize("which", CACHES)
def test_failure_at_replace_keeps_old_cache_and_leaves_no_temp(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    rebuild()
    before = open(path, "rb").read()

    def no_replace(*a, **k):
        raise OSError("injected replace failure")

    monkeypatch.setattr(env.os, "replace", no_replace)
    with pytest.raises(OSError):
        rebuild()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


@pytest.mark.parametrize("which", CACHES)
def test_reader_never_sees_empty_or_partial_file(env, which, monkeypatch):
    rebuild, path = _spec(env, which)
    big = "x" * 1_500_000
    monkeypatch.setattr(
        env, "_metadata_dict",
        lambda blob: {"scaffolding_nudge": big, "anchor_line": big},
    )
    rebuild()
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            try:
                with open(path) as f:
                    text = f.read()
            except FileNotFoundError:
                bad.append("missing")
                continue
            if not text:
                bad.append("empty")
                continue
            try:
                json.loads(text)
            except ValueError:
                bad.append("unparseable")

    t = threading.Thread(target=reader)
    t.start()
    try:
        for _ in range(200):
            rebuild()
    finally:
        stop.set()
        t.join()
    assert bad == [], f"{len(bad)} bad reads, first: {bad[:3]}"


@pytest.mark.parametrize("which", CACHES)
def test_symlink_at_cache_path_is_replaced_not_written_through(env, which, tmp_path):
    rebuild, path = _spec(env, which)
    target = tmp_path / "victim.json"
    target.write_text("PRECIOUS")
    if os.path.lexists(path):
        os.unlink(path)
    os.symlink(str(target), path)
    rebuild()
    assert target.read_text() == "PRECIOUS"
    assert not os.path.islink(path)
    assert json.loads(open(path).read())
    assert _leftovers(path) == []


# ---------------------------------------------------------------------------
# _update_incident_index: atomic write + cross-process lock (#4380 burn-down)
# ---------------------------------------------------------------------------

import subprocess
import time

_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
_PRELUDE = (
    "import sys, os, json, time\n"
    f"sys.path[:0] = [{_SRC!r}, {os.path.join(_SRC, 'engram')!r}]\n"
    "os.environ['ENGRAM_NO_EMBEDDINGS'] = '1'\n"
    "import engram_core as core\n"
    "import engram_epistemic as ep\n"
    "core.ERROR_INCIDENTS_PATH = sys.argv[1]\n"
)
_WORKER = _PRELUDE + (
    "tag, n = sys.argv[2], int(sys.argv[3])\n"
    "while not os.path.exists(sys.argv[4]):\n"
    "    time.sleep(0.001)\n"
    "for i in range(n):\n"
    "    ep._update_incident_index('ls_' + tag, 'claim', 'nudge', [f'{tag}_{i}'])\n"
)
_HOLDER = _PRELUDE + (
    "with core._incident_index_lock(sys.argv[1]):\n"
    "    print('held', flush=True)\n"
    "    time.sleep(120)\n"
)
_ONE_UPDATE = _PRELUDE + (
    "ep._update_incident_index('ls_x', 'c', 'n', ['after_kill'])\n"
)


def _py(code, *args, **kw):
    return subprocess.Popen([sys.executable, "-c", code, *args], **kw)


_LOCK_CELL_BOUND_S = 15


@pytest.fixture
def lock_watchdog():
    """Fail (not hang) a cell that waits on a lock held by another process.

    A regression to a plain blocking flock would otherwise block these cells
    forever. SIGALRM interrupts the blocked syscall; the handler raises, so the
    cell's own finally blocks still kill the holder/child processes.
    """
    import signal

    def _expired(signum, frame):
        pytest.fail(
            f"lock-waiting cell exceeded {_LOCK_CELL_BOUND_S}s: the lock wait is "
            "unbounded (blocking flock without a deadline?)",
            pytrace=False,
        )

    old = signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, _LOCK_CELL_BOUND_S)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


@pytest.fixture
def idx(tmp_path):
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import engram_core
    import engram_epistemic
    path = str(tmp_path / "error_incidents.json")
    old = engram_core.ERROR_INCIDENTS_PATH
    engram_core.ERROR_INCIDENTS_PATH = path
    yield engram_core, engram_epistemic, path
    engram_core.ERROR_INCIDENTS_PATH = old


def test_update_incident_index_failure_keeps_old_file_and_no_temp(idx, monkeypatch):
    core, ep, path = idx
    ep._update_incident_index("ls_1", "claim", "nudge", ["ob_1"])
    before = open(path, "rb").read()
    assert before

    def boom(*a, **k):
        raise RuntimeError("injected")

    monkeypatch.setattr(core.json, "dump", boom)
    monkeypatch.setattr(core.json, "dumps", boom)
    ep._update_incident_index("ls_2", "claim", "nudge", ["ob_2"])  # swallows
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


def test_update_incident_index_output_bytes_indent2(idx):
    core, ep, path = idx
    ep._update_incident_index("ls_1", "claim", "nudge", ["ob_1"])
    text = open(path).read()
    assert text == json.dumps(json.loads(text), indent=2)
    assert json.loads(text)["ob_1"]["lesson_id"] == "ls_1"


def test_two_processes_updating_lose_no_entries(tmp_path):
    path = str(tmp_path / "error_incidents.json")
    # A big pre-existing index makes each read-modify-write slow enough to overlap.
    with open(path, "w") as f:
        json.dump({f"pre_{i}": {"lesson_id": "l", "lesson_claim": "c" * 50,
                                "scaffolding_nudge": "n"} for i in range(4000)}, f)
    go = str(tmp_path / "go")
    n = 25
    procs = [_py(_WORKER, path, tag, str(n), go) for tag in ("A", "B")]
    open(go, "w").close()
    for p in procs:
        assert p.wait(timeout=180) == 0
    got = json.load(open(path))
    missing = [f"{t}_{i}" for t in "AB" for i in range(n) if f"{t}_{i}" not in got]
    assert missing == []
    assert all(f"pre_{i}" in got for i in range(4000))


def test_lock_held_past_bound_update_skips_with_stderr_line(tmp_path, lock_watchdog):
    # (q) Held by a live process longer than the bound: the update returns
    # within bound + margin, writes nothing, and says so on stderr.
    path = str(tmp_path / "error_incidents.json")
    holder = _py(_HOLDER, path, stdout=subprocess.PIPE, text=True)
    upd = None
    try:
        assert holder.stdout.readline().strip() == "held"
        t0 = time.time()
        upd = _py(_ONE_UPDATE, path, stderr=subprocess.PIPE, text=True)
        _, err = upd.communicate(timeout=30)
        elapsed = time.time() - t0
        assert upd.returncode == 0
        assert elapsed < 2.0 + 8.0, f"update blocked {elapsed:.1f}s"
        assert not os.path.exists(path)
        lines = [l for l in err.splitlines() if "ls_x" in l]
        assert len(lines) == 1, err
        assert "Timeout" in lines[0]
    finally:
        if upd is not None and upd.poll() is None:
            upd.kill()
            upd.wait()
        holder.kill()
        holder.wait()


def test_bounded_lock_raises_timeout_for_rebuild_path(tmp_path, monkeypatch, lock_watchdog):
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import engram_core as core
    path = str(tmp_path / "error_incidents.json")
    holder = _py(_HOLDER, path, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        monkeypatch.setattr(core, "_INCIDENT_LOCK_TIMEOUT_S", 0.3)
        with pytest.raises(core.IncidentIndexLockTimeout) as ei:
            with core._incident_index_lock(path):
                pass
        assert not isinstance(ei.value, TimeoutError)
    finally:
        holder.kill()
        holder.wait()


def test_swallowed_update_error_prints_one_stderr_line(idx, monkeypatch, capsys):
    # (r) A write error is swallowed (never raises) but is no longer silent.
    core, ep, path = idx

    def boom(*a, **k):
        raise RuntimeError("injected")

    monkeypatch.setattr(core, "_write_json_cache_atomic", boom)
    ep._update_incident_index("ls_77", "claim", "nudge", ["ob_1"])
    err = capsys.readouterr().err
    lines = [l for l in err.splitlines() if "ls_77" in l]
    assert len(lines) == 1, err
    assert "RuntimeError" in lines[0]


def test_held_lock_makes_update_wait_then_kill_releases_it(tmp_path, lock_watchdog):
    # Round 3: the update WAITS (bounded poll) while a live process holds the
    # lock, and proceeds once a killed holder's flock is dropped, if that
    # happens inside the bound.
    path = str(tmp_path / "error_incidents.json")
    holder = _py(_HOLDER, path, stdout=subprocess.PIPE, text=True)
    upd = None
    try:
        assert holder.stdout.readline().strip() == "held"
        upd = _py(_ONE_UPDATE, path)
        time.sleep(0.5)
        assert upd.poll() is None, "update ran while another process held the lock"
        assert not os.path.exists(path)
        holder.kill()  # SIGKILL: no cleanup runs in the holder
        holder.wait(timeout=10)
        assert upd.wait(timeout=30) == 0
        assert "after_kill" in json.load(open(path))
    finally:
        if upd is not None and upd.poll() is None:
            upd.kill()
            upd.wait()
        holder.kill()
        holder.wait()


def test_update_after_killed_holder_completes_within_bound(tmp_path, lock_watchdog):
    path = str(tmp_path / "error_incidents.json")
    holder = _py(_HOLDER, path, stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    holder.kill()
    holder.wait(timeout=10)
    t0 = time.time()
    assert _py(_ONE_UPDATE, path).wait(timeout=30) == 0
    assert time.time() - t0 < 30
    assert "after_kill" in json.load(open(path))


def test_lock_dir_symlink_is_refused(idx, tmp_path):
    core, ep, path = idx
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("PRECIOUS")
    os.symlink(str(victim), path + ".lockdir")
    ep._update_incident_index("ls_1", "c", "n", ["ob_1"])  # best-effort: swallowed
    assert sorted(os.listdir(victim)) == ["keep"]
    assert (victim / "keep").read_text() == "PRECIOUS"
    assert not os.path.exists(path)
    with pytest.raises(core.IncidentIndexLockUnusable):
        with core._incident_index_lock(path):
            pass
    assert sorted(os.listdir(victim)) == ["keep"]


def test_lock_dir_regular_file_squatter_is_refused(idx):
    core, ep, path = idx
    with open(path + ".lockdir", "w") as f:
        f.write("squatter")
    ep._update_incident_index("ls_1", "c", "n", ["ob_1"])  # best-effort: swallowed
    assert not os.path.exists(path)
    with pytest.raises(core.IncidentIndexLockUnusable):
        with core._incident_index_lock(path):
            pass
    assert open(path + ".lockdir").read() == "squatter"


def test_lock_dir_is_0700_after_first_use(idx):
    core, ep, path = idx
    ep._update_incident_index("ls_1", "c", "n", ["ob_1"])
    import stat
    st = os.stat(path + ".lockdir")
    assert stat.S_ISDIR(st.st_mode)
    assert stat.S_IMODE(st.st_mode) == 0o700


def test_holder_releasing_inside_budget_lets_waiter_write(tmp_path, lock_watchdog):
    path = str(tmp_path / "error_incidents.json")
    holder = _py(_HOLDER, path, stdout=subprocess.PIPE, text=True)
    upd = None
    try:
        assert holder.stdout.readline().strip() == "held"
        upd = _py(_ONE_UPDATE, path)
        time.sleep(0.3)
        assert upd.poll() is None
        holder.kill()  # releases well inside the 2s budget
        holder.wait(timeout=10)
        assert upd.wait(timeout=30) == 0
        assert "after_kill" in json.load(open(path))
    finally:
        if upd is not None and upd.poll() is None:
            upd.kill()
            upd.wait()
        holder.kill()
        holder.wait()


def test_incident_lock_is_a_policy_on_the_shared_primitive_not_a_second_lock_nb_loop():
    # C-a (the repo-wide count is pinned by test_store_maint_lock_3882 C7; not duplicated here).
    import inspect
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import engram_core as core
    src = inspect.getsource(core._incident_index_lock)
    assert "LOCK_NB" not in src
    assert "_acquire_lock_dir(" in src


# ---------------------------------------------------------------------------
# principle_triggers.json: atomic replace (round 3)
# ---------------------------------------------------------------------------

def test_principle_triggers_failure_mid_dump_keeps_old_file(env, monkeypatch):
    path = env.PRINCIPLE_TRIGGERS_PATH
    env._rebuild_principle_triggers()
    before = open(path, "rb").read()
    assert before

    def boom(*a, **k):
        raise RuntimeError("injected")

    monkeypatch.setattr(env.json, "dump", boom)
    monkeypatch.setattr(env.json, "dumps", boom)
    with pytest.raises(Exception):
        env._rebuild_principle_triggers()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


def test_principle_triggers_failure_at_replace_keeps_old_file(env, monkeypatch):
    path = env.PRINCIPLE_TRIGGERS_PATH
    env._rebuild_principle_triggers()
    before = open(path, "rb").read()

    def no_replace(*a, **k):
        raise OSError("injected replace failure")

    monkeypatch.setattr(env.os, "replace", no_replace)
    with pytest.raises(OSError):
        env._rebuild_principle_triggers()
    assert open(path, "rb").read() == before
    assert _leftovers(path) == []


def test_principle_triggers_output_bytes_indent2(env):
    env._rebuild_principle_triggers()
    text = open(env.PRINCIPLE_TRIGGERS_PATH).read()
    assert text == json.dumps(json.loads(text), indent=2)


def test_principle_triggers_reader_never_sees_empty_or_partial(env, monkeypatch):
    path = env.PRINCIPLE_TRIGGERS_PATH
    big = "x" * 1_500_000
    monkeypatch.setattr(
        env, "_metadata_dict",
        lambda blob: {"scaffolding_nudge": big, "anchor_line": big},
    )
    env._rebuild_principle_triggers()
    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            try:
                with open(path) as f:
                    text = f.read()
            except FileNotFoundError:
                bad.append("missing")
                continue
            if not text:
                bad.append("empty")
                continue
            try:
                json.loads(text)
            except ValueError:
                bad.append("unparseable")

    t = threading.Thread(target=reader)
    t.start()
    try:
        for _ in range(200):
            env._rebuild_principle_triggers()
    finally:
        stop.set()
        t.join()
    assert bad == [], f"{len(bad)} bad reads, first: {bad[:3]}"


def test_same_process_writes_use_distinct_temp_paths(tmp_path, monkeypatch):
    # Two writes in ONE process (same pid) to the same target must not share a
    # temp path: the pid alone is not a unique suffix.
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import engram_core as core
    target = str(tmp_path / "cache.json")
    seen = []
    real = core._regular_io.write_regular_bytes_synced

    def record(tmp, data, *a, **k):
        seen.append(tmp)
        return real(tmp, data, *a, **k)

    monkeypatch.setattr(core._regular_io, "write_regular_bytes_synced", record)
    core._write_json_cache_atomic(target, {"a": 1})
    core._write_json_cache_atomic(target, {"a": 2})
    assert len(seen) == 2
    assert seen[0] != seen[1], seen
    assert json.load(open(target)) == {"a": 2}


def test_rebuild_lock_timeout_leaves_cache_byte_identical(env, monkeypatch, lock_watchdog):
    # The rebuild's write is inside the lock: while another process holds the
    # lock past the budget, the rebuild raises and writes nothing.
    core = env
    path = core.ERROR_INCIDENTS_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # A sentinel that differs from anything the rebuild would produce, so a
    # write outside the lock would change the bytes.
    sentinel = b'{"sentinel": "must-survive"}'
    with open(path, "wb") as f:
        f.write(sentinel)
    holder = _py(_HOLDER, path, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        monkeypatch.setattr(core, "_INCIDENT_LOCK_TIMEOUT_S", 0.3)
        with pytest.raises(core.IncidentIndexLockTimeout):
            core._rebuild_incidents_cache()
        assert open(path, "rb").read() == sentinel
        assert _leftovers(path) == []
    finally:
        holder.kill()
        holder.wait()
