"""A prompt with half a character still gets its recall (engram 5462).

A client that cuts a text inside an emoji sends a lone surrogate. JSON carries it, UTF-8 does not, so
any step that needs bytes raises. The real recall hook runs here as a script on a seeded store, with a
temporary ENGRAM_HOME and HOME. Without a recall daemon the keyword fallback answers; one test listens as one.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from _short_socket import short_socket_path

SRC = Path(__file__).resolve().parents[1] / "src" / "engram"
HOOKS = SRC / "hooks" / "claude"
SURFACE = HOOKS / "engram-surface-hook.py"
HIGH, LOW = "\ud83d", "\ude00"  # the two halves of one emoji
SEED = """
import sys
sys.path.insert(0, sys.argv[1])
from engram_client import EngramClient
reply = EngramClient().call("engram_add_observation", {
    "claim": "The zanzibar ledger is kept in the harbour office",
    "quoted_text": "The zanzibar ledger is kept in the harbour office",
    "interpretation": "where the ledger is", "url": "https://example.org/ledger", "title": "ledger",
    "quote_type": "hard_data", "source_class": "external"})
print(reply if isinstance(reply, str) else __import__("json").dumps(reply))
"""


def _env(root):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ENGRAM_", "CLAUDE"))}
    env.update(HOME=str(root / "user"), ENGRAM_HOME=str(root / "home"), ENGRAM_NO_EMBEDDINGS="1",
               ALPHA_DIR=str(SRC.parents[1]), ALPHA_TEMPLATES_DIR=str(SRC / "templates"),
               CLAUDE_HOME=str(root / "user" / ".claude"), PYTHON_BIN=sys.executable, PYTHONDONTWRITEBYTECODE="1")
    return env


@pytest.fixture
def seat(tmp_path):
    (tmp_path / "user").mkdir()
    made = subprocess.run([sys.executable, str(SRC / "bootstrap.py")], env=_env(tmp_path), cwd=tmp_path,
                          capture_output=True, text=True, timeout=120)
    assert made.returncode == 0, made.stdout + made.stderr
    done = subprocess.run([sys.executable, "-c", SEED, str(SRC)], env=_env(tmp_path), cwd=tmp_path,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and '"ob_' in done.stdout, done.stdout + done.stderr
    return tmp_path


def fire(seat, prompt, home=None, **more):
    payload = {"session_id": "half-character", "hook_event_name": "UserPromptSubmit", "prompt": prompt, **more}
    # A fresh stamp reads as "the daemon is starting": without it the hook would start the real launcher.
    (seat / "home" / "daemon-launch-attempt").write_text(str(int(time.time())))
    env = _env(seat)
    if home:
        env["ENGRAM_HOME"] = str(home)
    done = subprocess.run([sys.executable, str(SURFACE)], input=json.dumps(payload), env=env,
                          cwd=seat, capture_output=True, text=True, timeout=120)
    assert "relaunch" not in done.stdout
    return done


@pytest.mark.parametrize("prompt", [
    "where is the zanzibar ledger",  # control: the seeded store answers an ordinary prompt
    "where is the zanzibar ledger " + HIGH,
    LOW + " where is the zanzibar ledger",
    "where is the " + HIGH + "zanzibar" + HIGH + " ledger",
])
def test_the_prompt_gets_its_recall(seat, prompt):
    done = fire(seat, prompt)
    assert done.returncode == 0, done.stderr
    assert "zanzibar ledger" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


def _daemon(path, got):
    """Listens like the recall daemon, keeps the request and closes without an answer."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    server.listen(1)
    server.settimeout(60)

    def serve():
        conn, _ = server.accept()
        with conn:
            conn.settimeout(10)
            data = b""
            while not data.endswith(b"\n"):
                part = conn.recv(65536)
                if not part:
                    break
                data += part
            got.append(json.loads(data))
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return server, thread


def test_the_daemon_gets_whole_characters_only(seat):
    """The prompt and the end of the last reply, which the hook reads from the transcript."""
    log = seat / "transcript.jsonl"
    log.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "the ledger moved " + HIGH}]}}) + "\n")
    (seat / "home" / "config.json").write_text(json.dumps({"auto_surface": {
        "idf_gate_enabled": False, "short_prompt_threshold_chars": 500}}))
    got = []
    with short_socket_path() as spare:  # tmp_path can be too long for a socket: reach the home by a short link
        home = spare.parent / "home"
        home.symlink_to(seat / "home")
        server, thread = _daemon(home / "recall-daemon.sock", got)
        try:
            done = fire(seat, "and now " + LOW, home=home, transcript_path=str(log))
            thread.join(30)
        finally:
            server.close()
    assert done.returncode == 0, done.stderr
    texts = [v for v in got[0].values() if isinstance(v, str)]
    assert any("the ledger moved" in t for t in texts), got  # the last reply did travel
    for text in texts:
        text.encode("utf-8")  # raises on half a character


def test_only_half_characters_change():
    spec = importlib.util.spec_from_file_location("_hooklib_5462", HOOKS / "_hooklib.py")
    lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lib)
    prompt_fire_key, whole_characters = lib.prompt_fire_key, lib.whole_characters
    for same in ("", "plain", "é 漢 \U0001f600", "a\nb\x00c"):
        assert whole_characters(same) == same
    assert whole_characters("a" + HIGH + "b" + LOW) == "a\ufffdb\ufffd"
    assert prompt_fire_key("plain") == hashlib.sha256(b"plain").hexdigest()[:16]
    assert prompt_fire_key("a" + HIGH) == prompt_fire_key("a\ufffd")
