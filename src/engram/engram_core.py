"""engram_core — shared state, DB layer, and write primitives for the ENGRAM MCP server.

Extracted from server.py in #872 wave 1. HOUSE RULES (spec D3):
- Mutable module state (path globals set by _configure_paths; runtime flags)
  must be accessed via `import engram_core as core; core.NAME` — NEVER via
  `from engram_core import NAME` (name-binding holds a stale copy after
  _configure_paths / runtime flips).
- This module must not import server.py or any family module (acyclic).
- Helpers used by 3+ tool families get promoted here in the family wave that
  first needs them out of server.py (rolling promotion; spec D6 note).

Checkpoint/backup layers (both written in _commit_snapshot on every nap):
- knowledge.sql — embedding-stripped SQL text dump, committed to git (line-diff friendly).
- db-backup/knowledge-YYYYMMDD.db — binary hot-copy for fast point-in-time restore
  without re-running the full pipeline. 7-day rotating window (~84 MB). Best-effort;
  never blocks the nap. db-backup/ should be listed in ~/.engram/.gitignore ($ENGRAM_HOME) (binary,
  large, not line-diff friendly).
"""

import contextlib
import contextvars
import errno
import functools
import hashlib
import json
import logging
import math
import os
import re
import signal
import socket
import sqlite3
import string
import subprocess
import sys
import textwrap
import threading
import types
import time
import uuid as _uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional, Union
from urllib.parse import urlparse

import engram_restamp as _restamp  # noqa: E402
import engram_config_io as _config_io  # noqa: E402
import engram_regular_io as _regular_io  # noqa: E402
import engram_home_resolver as _home_resolver  # noqa: E402  (#3863 step 2)
import engram_vec_probe as _vec_probe  # noqa: E402  (#3142)
from engram_confidence import (  # noqa: E402
    CONFIDENCE_MAP,
    PREDICTIVE_CONFIDENCE_CAP,
    SOURCE_CLASS_CONFIDENCE_DISCOUNT,
    CONJECTURE_CONFIDENCE_DEFAULT,
    CONJECTURE_CONFIDENCE_MIN,
    CONJECTURE_CONFIDENCE_MAX,
    REASONING_TYPES,
    REASONING_CLASS,
    REASONING_DISCOUNT,
    ABDUCTIVE_CONFIDENCE_CAP,
)
# The one definition of "not searchable" lives in a stdlib-only module so the
# surface hook (which cannot import this file) builds the rule from the same
# source. Re-exported here under the original names.
from engram_search_rules import (  # noqa: E402,F401
    SEARCH_EXCLUDED_TYPES,
    not_search_excluded_sql as _not_search_excluded_sql,
    searchable_where_sql as _searchable_where_sql,
)


# #1682: belt-and-suspenders against HuggingFace Hub's online etag-check
# retry ladder (6 x 10s + backoff ~= 83s stall, recurred 4x on a slow/
# unreachable HF Hub). EmbeddingManager._load_model() below now loads
# cached models fully offline (local_files_only=True), which already avoids
# any HF Hub network call — this env var is a second line of defense so
# that even a residual online etag-check (e.g. a first-time download, or a
# future code path that doesn't set local_files_only) times out in ~1s
# instead of ~83s. Set before any huggingface_hub / sentence_transformers
# import (both are imported lazily, inside functions, later in this
# module). setdefault() so an operator override in the environment wins.
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "1")


try:
    import sqlite_vec as _sqlite_vec
    _SQLITE_VEC_IMPORT_OK = True
except Exception:  # pragma: no cover
    _sqlite_vec = None
    _SQLITE_VEC_IMPORT_OK = False
    # Loud, not silent: a missing vec0 backend means semantic search quietly
    # degrades to the slow O(N) cosine path AND the #720 backup will crash on any
    # vec_nodes table it tries to drop. This degradation went unnoticed on real
    # installs (the migration venv-create omitted sqlite-vec) — so announce it.
    import sys as _sys
    print(
        "[engram] sqlite-vec unavailable — semantic search is on the slow "
        "O(N) pure-Python cosine fallback; install sqlite-vec==0.1.9 in this "
        "interpreter to enable the vec0 KNN index (see #728).",
        file=_sys.stderr,
    )


_VEC_BACKEND_AVAILABLE = _SQLITE_VEC_IMPORT_OK

# #3142: taken (never released) by the first announcement that a load turned the
# backend off, so a process prints that line once. A missing module already
# printed above and never reaches the load.
_vec_off_notice = threading.Lock()


def _announce_vec_off(reason: str) -> None:
    if not _vec_off_notice.acquire(blocking=False):
        return
    try:
        # sys.stderr can be None, and print(file=None) would write to stdout
        # (the MCP and hook channel).
        if sys.stderr is not None:
            print(
                f"[engram] sqlite-vec turned off: {reason}. Semantic search "
                "continues on the slower pure-Python cosine fallback, except "
                "owner-served reads (embedding_reads_via_owner), which do not "
                "use it.",
                file=sys.stderr,
                flush=True,
            )
    except Exception:
        pass


# #3898: where the embedder (and the polarity cross-encoder) run. SentenceTransformer
# silently takes CUDA whenever a GPU exists (about 750 MB VRAM per process, no
# latency gain for single-query recall), so the default is CPU. `auto` is exactly
# the pre-#3898 behaviour. Read at LOAD time from the same accessor as
# `embedding.model`, so a config edit applies on the next load.
EMBEDDING_DEVICES = ("cpu", "cuda", "auto")
EMBEDDING_DEFAULT_DEVICE = "cpu"
EMBEDDING_DEFAULT_CPU_THREADS = 4


def _embedding_device_settings() -> tuple:
    """Return (device, cpu_threads) from `embedding.device` / `embedding.cpu_threads`.

    An absent key takes its default silently. A present but invalid value takes
    the default and prints ONE stderr line naming it; embeddings are never
    disabled over a bad setting.
    """
    try:
        cfg = _get_embedding_config()
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    device = EMBEDDING_DEFAULT_DEVICE
    if "device" in cfg:
        raw = cfg["device"]
        if isinstance(raw, str) and raw in EMBEDDING_DEVICES:
            device = raw
        else:
            print(
                f"[engram] embedding.device {raw!r} is not valid (allowed: "
                f"{', '.join(EMBEDDING_DEVICES)}); using {EMBEDDING_DEFAULT_DEVICE}",
                file=sys.stderr,
            )
    threads = EMBEDDING_DEFAULT_CPU_THREADS
    if "cpu_threads" in cfg:
        raw = cfg["cpu_threads"]
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
            threads = raw
        else:
            print(
                f"[engram] embedding.cpu_threads {raw!r} is not valid (an integer "
                f">= 1); using {EMBEDDING_DEFAULT_CPU_THREADS}",
                file=sys.stderr,
            )
    return device, threads


def _cuda_available_or_notice() -> bool:
    """For `embedding.device: cuda` ONLY: True if CUDA is visible; otherwise
    print the one-line notice and return False (the caller loads on CPU)."""
    try:
        import torch  # noqa: WPS433
    except Exception:
        print(
            "[engram] embedding.device is cuda but torch could not be imported; using cpu",
            file=sys.stderr,
        )
        return False
    try:
        ok = bool(torch.cuda.is_available())
    except Exception:
        ok = False
    if not ok:
        print(
            "[engram] embedding.device is cuda but no CUDA device is visible; using cpu",
            file=sys.stderr,
        )
    return ok


def _sentence_transformer_device_kwargs(device: str) -> dict:
    """kwargs for SentenceTransformer(...). `auto` passes none (library default,
    the pre-#3898 behaviour). `cpu` never probes CUDA (the CUDA context is most
    of the VRAM cost, so no probe may run before the model is on CPU)."""
    if device == "auto":
        return {}
    if device == "cuda" and _cuda_available_or_notice():
        return {"device": "cuda"}
    return {"device": "cpu"}


def _cross_encoder_device(device: str) -> str:
    """Device string for the polarity CrossEncoder, from `embedding.device`."""
    if device == "cpu":
        return "cpu"
    if device == "cuda":
        return "cuda" if _cuda_available_or_notice() else "cpu"
    import torch  # noqa: WPS433
    return "cuda" if torch.cuda.is_available() else "cpu"


def _cap_cpu_threads(model, threads: int) -> None:
    """Apply torch.set_num_threads(threads) iff the LOADED model is on CPU.

    Decided from the model itself, not a second CUDA probe. A model that does
    not report a device is left alone. The cap is process-global.
    """
    dev = getattr(model, "device", None)
    if dev is None:
        dev = getattr(getattr(model, "model", None), "device", None)
    if dev is None:
        return
    dev_type = getattr(dev, "type", None) or str(dev).split(":")[0]
    if dev_type != "cpu":
        return
    try:
        import torch  # noqa: WPS433
        torch.set_num_threads(threads)
    except Exception:
        pass


# #4447: the default embedding model is pinned to one revision and its files
# are checksummed after load. The table covers the ten files the loader reads.
# Provenance, fetched 2026-11-08: the revision comes from the HF API
# (/api/models/sentence-transformers/all-MiniLM-L6-v2, `main` at that date);
# the model.safetensors hash is the Hugging Face LFS object id from that API
# (the HF tree API gives sha256 only for LFS files); the other nine were
# hashed from a local snapshot of that exact revision. To refresh: take the new
# `main` sha, re-download that snapshot, re-hash these ten files, and update
# this table in one change (the RELEASING.md step lands in the lock-file PR of
# #4447). The drift cell in
# tests/test_embedding_model_pin_4447.py checks these constants against a
# cached snapshot when one exists.
_MINILM_PIN = {
    "repo_id": "sentence-transformers/all-MiniLM-L6-v2",
    "revision": "1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
    "sha256": {
        "model.safetensors": "53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db",
        "config.json": "953f9c0d463486b10a6871cc2fd59f223b2c70184f49815e7efbcab5d8908b41",
        "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
        "vocab.txt": "07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3",
        "modules.json": "84e40c8e006c9b1d6c122e02cba9b02458120b5fb0c87b746c41e0207cf642cf",
        "sentence_bert_config.json": "fc1993fde0a95c24ec6c022539d41cf6e2f7c9721e5415d6fb6897472a9cd4b7",
        "1_Pooling/config.json": "4be450dde3b0273bb9787637cfbd28fe04a7ba6ab9d36ac48e92b11e350ffc23",
        "config_sentence_transformers.json": "061ca9d39661d6c6d6de5ba27f79a1cd5770ea247f8d46412a68a498dc5ac9f3",
        "special_tokens_map.json": "303df45a03609e4ead04bc3dc1536d0ab19b5358db685b6f3da123d05ec200e3",
        "tokenizer_config.json": "acb92769e8195aabd29b7b2137a9e6d6e25c476a4f15aa4355c233426c61576b",
    },
}
EMBEDDING_MODEL_PINS = {
    "all-MiniLM-L6-v2": _MINILM_PIN,
    "sentence-transformers/all-MiniLM-L6-v2": _MINILM_PIN,
}


def _resolve_pinned_snapshot(model_name: str, online: bool = False) -> Path:
    """Return the ABSOLUTE path of the pinned revision's snapshot directory
    (#4468). online=False asks the local HF cache only (local_files_only=True,
    never touches the network) and raises if the revision is not cached;
    online=True downloads the pinned revision. The caller verifies the
    directory and then hands THIS path to the constructor, so the verified
    bytes are the loaded bytes."""
    pin = EMBEDDING_MODEL_PINS[model_name]
    from huggingface_hub import snapshot_download
    if online:
        # Only the ten pinned files: the repo holds 30 files (~977 MB,
        # pickle-capable ones included), so the download is limited to the
        # table. (The verifier separately refuses a directory holding any
        # other file; see _unexpected_entry.) huggingface_hub matches these with
        # fnmatch against repo-relative paths, so an exact name such as
        # "1_Pooling/config.json" matches only itself.
        kwargs = {"allow_patterns": list(pin["sha256"])}
    else:
        kwargs = {"local_files_only": True}
    return Path(os.path.abspath(
        snapshot_download(pin["repo_id"], revision=pin["revision"], **kwargs)
    ))


# A verification reason that starts with this means a pinned file is missing or
# unreadable (an interrupted download), as opposed to a checksum mismatch.
_INCOMPLETE_PREFIX = "snapshot file "


# The only files the verified directory may hold: the pinned names plus
# exactly a top-level README.md (the old by-name constructor left one in
# existing caches; sentence-transformers 5.3.0 reads it as UTF-8 text into its
# model-card text and never executes or parses it as configuration, but it is
# NOT hashed).
_ALLOWED_EXTRA_FILES = frozenset({"README.md"})


def _unexpected_entry(snap, pinned_names) -> "Optional[str]":
    """Return a one-line reason for the first FILE under `snap` whose
    posix-relative path is not a pinned name or README.md, else None.
    Walks recursively and follows symlinked directories (snapshot entries are
    symlinks into blobs, and a linked directory must not hide a file); a
    directory already visited (a symlink cycle) is not walked twice. That
    also skips an alias to an already-walked directory, which is harmless:
    the loader reads only the fixed pinned relative paths, and the
    first-walked path of that directory was fully checked. The skip is
    order-dependent in the closed direction: an alias that sorts BEFORE its
    target is the first-walked path, and its files, under the alias's name,
    are unexpected and refused. Empty directories are harmless. A directory that cannot be listed is a reason
    too. The reason does NOT start with the missing-file prefix, so it is
    never healed by an online download."""
    allowed = set(pinned_names) | _ALLOWED_EXTRA_FILES
    errors = []
    seen = set()
    for dirpath, dirs, files in os.walk(snap, followlinks=True,
                                        onerror=errors.append):
        real = os.path.realpath(dirpath)
        if real in seen:
            dirs[:] = []
            continue
        seen.add(real)
        dirs.sort()
        for name in sorted(files):
            rel = Path(os.path.relpath(os.path.join(dirpath, name), snap)).as_posix()
            if rel not in allowed:
                return (f"unexpected file {rel} in the snapshot directory "
                        f"(allowed: the ten pinned files and README.md)")
    if errors:
        return f"cannot list a snapshot directory ({errors[0]})"
    return None


def _verify_pinned_snapshot(model_name: str, snap: Path) -> Optional[str]:
    """Check the directory's entry set, then hash the ten pinned files under
    `snap`; return None if all is as pinned, else a one-line reason naming the
    file and, for a mismatch, the expected and actual sha256 in full. Never
    touches the network. The entry check runs FIRST: a directory holding an
    unexpected file (the loader would read it: e.g. adapter_config.json
    switches transformers to its PEFT branch) is refused without hashing
    about 90 MB."""
    pin = EMBEDDING_MODEL_PINS[model_name]
    reason = _unexpected_entry(snap, pin["sha256"])
    if reason is not None:
        return reason
    for rel, expected in pin["sha256"].items():
        path = snap / rel
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        except OSError as e:
            return f"snapshot file {rel} is unreadable or missing ({e})"
        actual = h.hexdigest()
        if actual != expected:
            return (f"checksum mismatch for {rel}: expected sha256 "
                    f"{expected} but the file hashes to {actual}")
    return None


class EmbeddingManager:
    """Manages embedding model loading and computation.

    Lazy-loads the model on first use. Stores the model name in the KG's
    config to prevent mixing embeddings from different models.

    #1675: FastMCP dispatches sync tools on a real threadpool, so two
    concurrent first-touch tool calls could previously race into
    _load_model() at once — double-loading the model (wasted work / memory)
    or, worse, one thread observing self._model set to a partially-
    constructed SentenceTransformer from the other thread (no documented
    thread-safety guarantee for concurrent construction). _lock guards the
    lazy-load path with double-checked locking, and also serializes
    .encode() calls: sentence-transformers documents no thread-safety
    contract for concurrent encode() on one model instance, so correctness
    comes first here — concurrent embed() calls now queue rather than race.
    Known follow-up: this trades away encode() throughput under concurrent
    load (only one embed at a time, process-wide); if that becomes a
    bottleneck, look at either a small connection-pool-style set of model
    instances or moving encode() off the request thread entirely.
    """

    def __init__(self):
        self._model = None
        self._model_name = None
        self._failed_models = set()  # cache download failures
        # #4447/#4468: pinned model name -> the ABSOLUTE snapshot path whose
        # checksums already passed in this process (guarded by self._lock).
        # A later reload of the same name constructs from the memoised path
        # without re-hashing; bounded limit: a file changed on disk after the
        # first pass is not re-checked in the same process.
        self._pin_verified: dict[str, str] = {}
        # #345 PR3 B2 Rider 1: a SIBLING dict, not a repurposing of
        # _failed_models itself. _failed_models stays a plain set with its
        # existing semantics (server.py's pre-warm .add(), several tests'
        # .discard()) completely unchanged — converting it to a dict would
        # silently break every existing .discard() call (dict has no such
        # method). This dict tracks ONLY the cooldown state the write path
        # needs: model_name -> the UTC ISO timestamp of the last in-write
        # revive() attempt that STILL failed. Absence of a key (or an
        # expired entry) means the next failing write may revive
        # immediately -- matching "a model put into the failed state with
        # NO timestamp... may be revived on the first failing write."
        self._revive_cooldown: dict[str, str] = {}
        self._lock = threading.Lock()

    def _load_model(self, model_name: str):
        """Load the sentence-transformers model.

        Offline-first (#1682): tries local_files_only=True so a cached model
        never triggers HF Hub's online etag-check (source of an ~83s stall
        when HF Hub is slow/unreachable). Falls back to a one-time online
        download on a genuine cache-miss — auto-downloads from HuggingFace.

        #4447/#4468: a model named in EMBEDDING_MODEL_PINS (the default) is
        loaded from its pinned revision's snapshot directory: the snapshot is
        resolved (local cache; on a miss, one online snapshot_download of the
        pinned revision), its files are sha256-checked once per process, and
        only then is the constructor handed the verified ABSOLUTE snapshot
        path (no revision, no model name), so neither the working directory
        nor SENTENCE_TRANSFORMERS_HOME can redirect the load: the ten pinned
        files are hashed, and the directory's entry set is checked to be those
        ten plus a top-level README.md (not hashed; sentence-transformers
        reads it as text only), before the constructor runs. A mismatch, a missing file, or a
        check that cannot run REFUSES the model (self._model = None, name
        added to _failed_models, one stderr line with the file and the
        expected and actual hashes); there is no fallback to an unpinned
        load. A model name NOT in the table (a custom `embedding.model`) is
        the user's own choice and is unpinned: it loads exactly as before, by
        name, with no revision and no verification.

        A cache-miss download fetches only the ten pinned files. If the local
        snapshot cannot read a pinned file (an interrupted first download),
        _load_model (not revive) does ONE online resolve to complete it and
        verifies again; a checksum mismatch is refused at once and never
        healed by downloading over it.

        One residual: a file replaced or added between the check and
        construction (same-user write access) is not covered, and a file changed on disk
        after the first pass is not re-checked in the same process.
        """
        # Fast path: no lock if already loaded for this model_name.
        if self._model is not None and self._model_name == model_name:
            return
        if model_name in self._failed_models:
            return  # already tried and failed
        with self._lock:
            # Re-check inside the lock (double-checked locking) — another
            # thread may have finished loading (or failed) while we waited.
            if self._model is not None and self._model_name == model_name:
                return
            if model_name in self._failed_models:
                return
            try:
                from sentence_transformers import SentenceTransformer
                device, cpu_threads = _embedding_device_settings()
                st_kwargs = _sentence_transformer_device_kwargs(device)
                pin = EMBEDDING_MODEL_PINS.get(model_name)
                if pin:
                    model = self._build_pinned(
                        model_name, SentenceTransformer, st_kwargs,
                        allow_online=True,
                    )
                    if model is None:
                        return  # refused: recorded by _build_pinned
                else:
                    try:
                        # #1682: offline-first load. A cached model loads
                        # with ZERO HuggingFace Hub network traffic — no
                        # online etag-check, so the ~83s stall (HF Hub
                        # slow/unreachable) cannot happen on the common
                        # warm-cache path (every daemon warmup / MCP server
                        # restart after the first successful load).
                        model = SentenceTransformer(
                            model_name, local_files_only=True, **st_kwargs
                        )
                    except Exception:
                        # Cache-miss: this install does NOT pre-download the
                        # embedder model as a discrete install step
                        # (verified — no install script calls
                        # SentenceTransformer(...); the daemon's own
                        # background pre-warm in server.py only loads an
                        # ALREADY-cached model, it does not download). The
                        # genuine first-time download happens here, lazily,
                        # on first real use — README-AGENT.md's documented
                        # "first cold launch loads the sentence-transformer
                        # model (about 90 MB); later launches hit the warm cache"
                        # behavior. Fall back to a one-time online download
                        # so a fresh install keeps working; every subsequent
                        # load hits the local_files_only path above.
                        import sys as _sys
                        print(
                            f"[engram] Embedding model '{model_name}' not in "
                            f"local HF cache — downloading once (online); "
                            f"subsequent loads are offline.",
                            file=_sys.stderr,
                        )
                        model = SentenceTransformer(model_name, **st_kwargs)
                self._assign_model(model_name, model, cpu_threads)
            except ImportError:
                self._model = None
                self._model_name = None
                self._failed_models.add(model_name)
            except Exception as e:
                import sys
                print(f"[engram] Failed to load embedding model '{model_name}': {e}", file=sys.stderr)
                self._model = None
                self._model_name = None
                self._failed_models.add(model_name)

    def is_available(self) -> bool:
        """Check if sentence-transformers is installed."""
        lent = _LENT_VECTORS.get()
        if lent is not None:  # #5438: inside `lend_vectors` the lender says, never this process
            return lent.available
        if os.environ.get("ENGRAM_NO_EMBEDDINGS"):
            return False
        try:
            import sentence_transformers  # noqa: F401
            return True
        except ImportError:
            return False

    def embed(self, text: str, model_name: str) -> Optional[list[float]]:
        """Compute embedding for a text string. Returns None if unavailable."""
        if not text or not self.is_available():
            return None
        lent = _LENT_VECTORS.get()
        if lent is not None:
            return lent.take([text], model_name)[0]
        self._load_model(model_name)
        if self._model is None:
            return None
        # Serialize encode() calls (see class docstring #1675) — no
        # documented thread-safety guarantee for concurrent encode() on one
        # sentence-transformers model instance.
        with self._lock:
            if self._model is None:
                return None
            vector = self._model.encode(text, convert_to_numpy=True)
        return vector.tolist()

    def embed_batch(self, texts: list[str], model_name: str) -> Optional[list[list[float]]]:
        """Compute embeddings for multiple texts. Returns None if unavailable."""
        if not texts or not self.is_available():
            return None
        lent = _LENT_VECTORS.get()
        if lent is not None:
            return lent.take(texts, model_name)
        self._load_model(model_name)
        if self._model is None:
            return None
        with self._lock:
            if self._model is None:
                return None
            vectors = self._model.encode(texts, convert_to_numpy=True)
        return vectors.tolist()

    def _build_pinned(self, model_name: str, SentenceTransformer, st_kwargs,
                      allow_online: bool):
        """Shared by _load_model (allow_online=True) and
        _load_model_local_only (False) (#4447/#4468); the caller holds
        self._lock. Resolve the pinned snapshot, verify it once per manager
        (memo: name -> verified absolute path), and only then construct
        SentenceTransformer(<that absolute path>, **st_kwargs), WITHOUT
        revision= (meaningless for a path). Returns the built, NOT yet
        assigned model, or None on a refusal (self._model/_model_name None,
        the name in _failed_models, one stderr line naming the file and the
        expected and actual hashes). A cache miss where there is no online
        fallback, or a failed online download, raises to the caller's except
        path exactly as a failed constructor did."""
        pin = EMBEDDING_MODEL_PINS[model_name]
        path = self._pin_verified.get(model_name)
        if path is None:
            online_done = False
            try:
                snap = _resolve_pinned_snapshot(model_name)
            except Exception:
                if not allow_online:
                    raise
                import sys as _sys
                print(
                    f"[engram] Embedding model '{model_name}' not in "
                    f"local HF cache — downloading once (online); "
                    f"subsequent loads are offline.",
                    file=_sys.stderr,
                )
                snap = _resolve_pinned_snapshot(model_name, online=True)
                online_done = True
            problem = _verify_pinned_snapshot(model_name, snap)
            if (problem is not None and allow_online and not online_done
                    and problem.startswith(_INCOMPLETE_PREFIX)):
                # A partially populated snapshot (interrupted first
                # download): complete it once, online (never on the revive
                # path), and verify again. A mismatch never gets here; a
                # failed download raises to the caller's except path.
                import sys as _sys
                print(
                    f"[engram] Embedding model '{model_name}' snapshot is "
                    f"incomplete ({problem}) — completing it once (online).",
                    file=_sys.stderr,
                )
                snap = _resolve_pinned_snapshot(model_name, online=True)
                problem = _verify_pinned_snapshot(model_name, snap)
            if problem is not None:
                # (callers' `except` clauses bind a local `sys`)
                import sys as _pin_sys
                print(
                    f"[engram] Refusing embedding model '{model_name}' "
                    f"(pinned revision {pin['revision']}): {problem}",
                    file=_pin_sys.stderr,
                )
                self._model = None
                self._model_name = None
                self._failed_models.add(model_name)
                return None
            path = str(snap)
            self._pin_verified[model_name] = path
        return SentenceTransformer(path, **st_kwargs)

    def _assign_model(self, model_name: str, model, cpu_threads) -> None:
        """Cap threads and assign self._model / self._model_name together,
        only for a model that is unpinned or was built from a verified path,
        so no reader sees an unverified model."""
        _cap_cpu_threads(model, cpu_threads)
        self._model = model
        self._model_name = model_name

    def _load_model_local_only(self, model_name: str) -> None:
        """Load the model from the LOCAL HuggingFace cache ONLY -- no
        online fallback (#345 PR3 M4, Kepler's ruling seq 6544, on Mira's
        finding seq 6539 during PR#3343's round-3 review).

        Used ONLY by revive(), which runs INSIDE the caller's open write
        transaction (_compute_and_store_embedding_with_revive -- the
        caller does not commit until after _stamp_new_node returns). A
        network download under that open transaction would hold the
        writer's lock for an UNBOUNDED network round-trip; a local-cache
        load is disk-bound and seconds-scale, not network-bound.
        _load_model's own online-fallback branch stays exactly as it was
        for SERVER START, which runs outside any write transaction. The
        operator remedy for a genuine re-download (a cache that was never
        populated, or a model name that changed) stays `/mcp` reconnect,
        which goes through the ordinary, full-fallback _load_model path,
        never this one.

        Same double-checked-locking shape as _load_model (fast path
        outside the lock, re-check inside) -- must be called OUTSIDE
        self._lock by the caller, same reentrancy constraint revive()'s
        own docstring explains.

        On failure, re-adds model_name to `_failed_models` with NO
        timestamp -- same as any other first-time load failure; the
        write-path wrapper's own cooldown dict (`_revive_cooldown`) is
        what actually prevents a retry storm against a genuinely-dead
        local cache.
        """
        if self._model is not None and self._model_name == model_name:
            return
        if model_name in self._failed_models:
            return
        with self._lock:
            if self._model is not None and self._model_name == model_name:
                return
            if model_name in self._failed_models:
                return
            try:
                from sentence_transformers import SentenceTransformer
                device, cpu_threads = _embedding_device_settings()
                # #4447/#4468: same pin + checksum gate as _load_model, with
                # NO online fallback: a snapshot not in the local cache is a
                # failed local load, never a network call.
                st_kwargs = _sentence_transformer_device_kwargs(device)
                pin = EMBEDDING_MODEL_PINS.get(model_name)
                if pin:
                    model = self._build_pinned(
                        model_name, SentenceTransformer, st_kwargs,
                        allow_online=False,
                    )
                    if model is None:
                        return  # refused: recorded by _build_pinned
                else:
                    model = SentenceTransformer(
                        model_name, local_files_only=True, **st_kwargs,
                    )
                self._assign_model(model_name, model, cpu_threads)
            except Exception as e:
                import sys
                print(
                    f"[engram] revive(): local-cache-only reload of "
                    f"'{model_name}' failed (no online fallback -- this "
                    f"runs inside an open write transaction): {e}",
                    file=sys.stderr,
                )
                self._model = None
                self._model_name = None
                self._failed_models.add(model_name)

    def revive(self, model_name: str) -> bool:
        """Drop a failed model and attempt to reload it, in-process only
        (#345 PR3 B2).

        Called by the write path at most once per failing write (and only
        when no cooldown is active — see EMBED_REVIVE_COOLDOWN_S and
        _compute_and_store_embedding_with_revive). NEVER touches the
        surface daemon or any other process — Kepler's ruling (#345):
        "it is a separate supervised process; the write path must not
        reach across."

        The cached model and model_name are cleared, and model_name is
        removed from `_failed_models`, UNDER self._lock -- then
        _load_model_local_only(model_name) is called OUTSIDE the lock.
        This two-step shape (rather than holding self._lock across the
        whole method) is deliberate and necessary: self._lock is a plain
        threading.Lock (non-reentrant), and _load_model_local_only
        acquires it again internally on the slow path -- calling it while
        still holding the lock here would self-deadlock. Its own
        double-checked-locking already gives the reload its correctness
        guarantee.

        Round 4 (M4, Kepler's ruling): reloads LOCAL-FILES-ONLY ONLY --
        see _load_model_local_only's own docstring for why this must
        never fall back to an online download. The in-write cost bound
        is therefore ONE LOCAL model load (seconds, disk-bound -- NOT the
        0.06-0.26s figure in _compute_and_store_embedding_with_revive's
        docstring, which was a cached in-process reload measured on one
        Mac seat and is not an upper bound for a genuine local-disk
        load), at most once per EMBED_REVIVE_COOLDOWN_S, inside the
        writer's open transaction.

        Returns True if the model is now loaded and usable, False if the
        reload failed (in which case _load_model_local_only's own except
        block has already re-added model_name to `_failed_models`, with
        no timestamp -- same as any other first-time load failure).
        """
        with self._lock:
            if self._model_name == model_name:
                self._model = None
                self._model_name = None
            self._failed_models.discard(model_name)
        self._load_model_local_only(model_name)
        return self._model is not None and self._model_name == model_name

    @staticmethod
    def cosine_similarity(a: list[float], b: list[float]) -> float:
        """Compute cosine similarity between two vectors."""
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = sum(x * x for x in a) ** 0.5
        norm_b = sum(x * x for x in b) ** 0.5
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return dot / (norm_a * norm_b)


_embedder = EmbeddingManager()


DEFAULT_EMBEDDING_MODEL = "all-MiniLM-L6-v2"

# The one shipped default of memory.tier2_max_nodes (#3058). The setting sets the anchor
# that normalises importance in the ranking; it limits nothing (#5501). Defined in
# engram_restamp (imported above; it cannot import this module), re-exported here; every
# reader of the default uses this name.
DEFAULT_TIER2_MAX_NODES = _restamp.DEFAULT_TIER2_MAX_NODES


# #3863 step 2 (the rulings: engram_home_resolver's docstring): engram_core is a process entry point, so a
# RELATIVE ENGRAM_HOME fails this import with a ValueError naming the value (the MCP server and every CLI that
# imports it fail loudly). _configure_paths(data_dir) below is unchanged for explicit redirect callers.
DATA_DIR = _home_resolver.engram_home()


DB_PATH = DATA_DIR / "knowledge.db"


# #3818: the harness sets CLAUDE_CODE_SESSION_ID in the MCP server's environment;
# the other two names are older/alternate spellings. Same order as
# engram_signature._SESSION_ENV.
_HARNESS_SESSION_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
                        "ANTHROPIC_SESSION_ID")


def harness_session_id() -> Optional[str]:
    """The session id the harness put in this process's environment: the first
    non-blank of CLAUDE_CODE_SESSION_ID, CLAUDE_SESSION_ID, ANTHROPIC_SESSION_ID
    (stripped), else None. Empty / whitespace-only values count as unset.

    A sub-agent's MCP calls go through the parent's server process, so they
    carry the parent's session id, not the sub-agent's."""
    for name in _HARNESS_SESSION_ENV:
        v = os.environ.get(name)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


SNAPSHOT_PATH = DATA_DIR / "graph_snapshot.md"


CONFIG_PATH = DATA_DIR / "config.json"


LOG_PATH = DATA_DIR / "session_log.md"


FEELING_NUDGE_MARKER = DATA_DIR / "feeling-nudge-active.json"


FEELING_NUDGE_TTL_TURNS = 5


FEELING_NUDGE_SOURCES = {"post_compact", "nap_checkpoint", "dream_review"}


_SANDBOX_ACTIVE = False


_walguard_last_check: float = 0.0


_WALGUARD_CHECK_INTERVAL: float = 30.0


_walguard_startup_done: bool = False


_walguard_disabled_logged: bool = False


# ── #1669: one-shot guard for the per-call backfill/DAG-check block ────────
# cProfile evidence (2026-07-06, umbrella #1668) showed _get_db() spending
# 65-96% of its time re-running an unguarded backfill/migration/DAG-check
# block on EVERY call, in contrast to the schema migrations in the same
# function that correctly gate on PRAGMA user_version. _db_setup_done_paths
# tracks which resolved DB paths have already had that block run
# successfully IN THIS PROCESS — intentionally NOT persisted to disk, so a
# process restart re-runs the block once (safe; the block is idempotent).
# A path is added to the set ONLY after the block completes without
# exception, so a failure (e.g. a transient sqlite lock) leaves the path
# unmarked and the block retries on the next _get_db() call.
_db_setup_done_paths: set[str] = set()


_db_setup_lock = threading.Lock()


# ── #3767: cross-process lock around the one-time DB setup ──────────────────
# _db_setup_lock above only serializes THREADS of one process. The setup is
# not one SQLite transaction (it opens with executescript, which COMMITs,
# commits between steps, and writes a pre-migration backup FILE mid-way), so
# a BEGIN IMMEDIATE cannot span it: the first internal commit releases the
# write lock and a second process walks in mid-setup. Two processes starting
# at once (e.g. the flag-OFF session-start path and the MCP server) therefore
# could both run a rung -- measured: doubled edit_history rows and a doubled
# pre-migration backup. An exclusive flock on a sidecar lock directory
# serializes the WHOLE setup instead, and the kernel releases it when the
# holder dies, so a crashed holder cannot leave a stale lock.
#
# Two caller classes, chosen explicitly by the caller (never guessed):
#   "hook"   -- a harness-budgeted hook fire. Try the lock for at most
#               SETUP_LOCK_HOOK_WAIT_S; still held -> raise DbSetupLockBusy
#               (the hook skips its DB-dependent blocks for this fire).
#   "server" -- MCP server start, CLI, anything without a harness budget
#               (the DEFAULT). Wait up to SETUP_LOCK_SERVER_WAIT_S, logging
#               to stderr every SETUP_LOCK_LOG_INTERVAL_S; then
#               DbSetupLockTimeout.
# Neither class ever runs the setup unlocked. 600 s rests on two seats' rung-4
# re-embed timings at <= 11k nodes; a larger store or a slower embedder can
# exceed it, and then the server fails loud rather than hanging.
# The lock object is a 0700 DIRECTORY, <db>.setup.lockdir (#3791 C), not a file:
# a lock FILE can be hard-linked by another account, and refusing a hard-linked
# lock file meant telling the user to delete it, which lets a fresh process in
# beside a live holder. A directory cannot be hard-linked. `<db>.setup.lock`
# FILES left by the previous version are LEGACY: ignored, never touched, never
# mentioned. The pid of the holder is written to the regular file `holder`
# inside the directory, for the wait messages only; exclusion is the flock.
# Mixed-version bound: an OLD (file-locking) process whose setup overlaps a NEW
# (directory-locking) process's setup takes a different lock object, so the two
# do not exclude each other for that one overlap. Accepted by the design seat:
# closing it would need the new code to also take the old file lock, which
# brings back the hard-link refusal and its delete remedy this change removes.
SETUP_LOCK_SUFFIX = ".setup.lockdir"
SETUP_LOCK_HOLDER_NAME = "holder"
SETUP_LOCK_HOOK_WAIT_S = 2
SETUP_LOCK_SERVER_WAIT_S = 600
# S-2 (#2652): the engramd owner's own wait for the setup lock. Not the hook's 2 s (the owner is no
# harness-budgeted hook) and not the server's 600 s (the owner refuses to start and the supervisor retries
# with back-off, so a stuck holder costs one minute per attempt, not ten). Read at call time (module attribute).
SETUP_LOCK_OWNER_WAIT_S = 60
SETUP_LOCK_LOG_INTERVAL_S = 15
_SETUP_LOCK_POLL_S = 0.05
SETUP_WAIT_HOOK = "hook"
SETUP_WAIT_SERVER = "server"
SETUP_WAIT_OWNER = "owner"
# #5097: the one place the caller classes are listed, for `_set_process_setup_wait`.
_SETUP_WAIT_CLASSES = (SETUP_WAIT_HOOK, SETUP_WAIT_SERVER, SETUP_WAIT_OWNER)

# ── #3882 (U19 of #2652): the store-MAINTENANCE lock ────────────────────────
# The same primitive under a second name: `<db>.maint.lockdir`. The engramd owner holds it for its whole
# lifetime, and each offline repair tool (the exclusive-maintenance class of the 2652 ledger) holds it for
# its whole run, so the two exclude each other: "offline" is enforced, not a word in a docstring. It is
# taken NON-BLOCKING (one attempt plus the inode recheck, no wait loop): a held lock is the answer.
# The holder file inside the directory carries "<pid> <role>\n", role = `owner` or the tool's name. It is
# informational ONLY (it picks the refusal's message and exit code); the flock is the sole exclusion.
# Its typed errors subclass StoreMaintLockError, NOT DbSetupLockError, so a handler written for the setup
# lock never swallows a maintenance refusal.
STORE_MAINT_LOCK_SUFFIX = ".maint.lockdir"
STORE_MAINT_OWNER_ROLE = "owner"
# The exit status of a tool (and of the owner, as EXIT_STORE_MAINTENANCE) refused by a held maintenance
# lock. Not 0, 1 or 2; the owner's supervisor retries it with back-off while a repair runs.
STORE_MAINT_REFUSED_EXIT = 6
# The OSError numbers that mean "a retry can clear this", for a maintenance lock directory that could not
# be created, opened or flocked. The owner (exit 6, the supervisor retries with back-off) and the offline
# tools (a "transient, retry later" refusal) both read THIS set, through StoreMaintLockUnusable.retryable;
# nothing else spells it. Resource limits only. EAGAIN is here for the create/open path; at flock EAGAIN
# means "held" (BlockingIOError) and never reaches the unusable path at all.
STORE_MAINT_RETRYABLE_ERRNOS = frozenset({
    errno.EMFILE, errno.ENFILE, errno.ENOSPC, errno.ENOLCK, errno.EAGAIN,
})
# A permission or creation failure the operator works around with a writable copy of the store: permission
# denied, a read-only filesystem. (Used for the refusal's remedy only.) ENOENT is NOT here: a missing
# parent directory means the store the remedy would copy is not there either, so it is "unknown" (the
# errno is named, no remedy is guessed). EACCES and EPERM are further split by
# _classify_store_maint_unusable: when the lock path itself is a directory we cannot use, it is "planted".
STORE_MAINT_PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})


class DbSetupLockError(RuntimeError):
    """Base for the setup-lock failures. The setup did NOT run."""


class DbSetupLockBusy(DbSetupLockError):
    """HOOK class: the setup lock was still held after SETUP_LOCK_HOOK_WAIT_S."""


class DbSetupLockTimeout(DbSetupLockError):
    """SERVER class: the setup lock was still held after SETUP_LOCK_SERVER_WAIT_S."""


class DbSetupLockUnusable(DbSetupLockError):
    """The lock directory could not be opened, validated or flocked; setup refused to run unlocked."""


class StoreMaintLockError(RuntimeError):
    """Base for the store-maintenance lock failures (#3882). The caller did NOT touch the store."""


class StoreMaintLockHeld(StoreMaintLockError):
    """The maintenance lock is held by another process. `holder_pid` / `holder_role` come from the
    informational holder file (None when it is absent, unreadable or malformed); `lock_path` is the lock
    directory."""

    def __init__(self, message, *, lock_path, holder_pid=None, holder_role=None):
        super().__init__(message)
        self.lock_path = lock_path
        self.holder_pid = holder_pid
        self.holder_role = holder_role


class StoreMaintLockUnusable(StoreMaintLockError):
    """The maintenance lock directory could not be opened, validated or flocked; the caller refused to
    touch the store without it. `kind` says whether a retry can clear it: "retryable" (an errno in
    STORE_MAINT_RETRYABLE_ERRNOS), or one a retry cannot fix -- "planted" (a symlink, a non-directory, a
    foreign owner, a mode that cannot be tightened, or a directory of ours that refused the open for want
    of owner rwx), "permission" (permission denied, read-only filesystem) or "unknown" (any other error,
    a missing parent directory included, failed closed). `errno_code` is the
    OSError's errno when it had one."""

    def __init__(self, message, *, kind="unknown", errno_code=None):
        super().__init__(message)
        self.kind = kind
        self.errno_code = errno_code

    @property
    def retryable(self) -> bool:
        return self.kind == "retryable"


def _read_lock_holder_words(dir_fd: int):
    """The whitespace-split words of the `holder` file inside the lock directory (opened relative to the
    directory fd we hold), or None on ANY failure (absent, unreadable, not a regular file). Informational
    only -- never liveness and never exclusion (the flock on the directory is the truth).

    Never blocks: O_NONBLOCK, so a FIFO planted at that name cannot stall the waiter, and a non-regular
    file is not read at all. Shared by the setup lock (pid word) and the maintenance lock (pid + role)."""
    fd = None
    try:
        import stat as _stat

        fd = os.open(
            SETUP_LOCK_HOLDER_NAME,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
            dir_fd=dir_fd,
        )
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, 64).decode("ascii", "replace").split()
    except Exception:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass


def _read_setup_lock_holder_pid(dir_fd: int) -> str:
    """Best-effort holder pid, from the `holder` file inside the lock directory.
    Informational only -- never liveness and never exclusion (the flock on the
    directory is the truth). "unknown" on ANY failure (absent, unreadable,
    garbage, not a regular file)."""
    parts = _read_lock_holder_words(dir_fd)
    if parts and parts[0].isascii() and parts[0].isdigit():
        return parts[0]
    return "unknown"


def _setup_lock_unusable(lock_path: str, exc: BaseException, stage: str) -> "DbSetupLockUnusable":
    """The setup lock's typed error and its exact wording. `stage` is "use" (open/validate/import) or
    "flock" (the flock call itself)."""
    verb = "flock" if stage == "flock" else "use"
    return DbSetupLockUnusable(
        f"cannot {verb} setup lock directory {lock_path}: {type(exc).__name__}: {exc}; "
        f"refusing to run the one-time DB setup without it"
    )


def _open_db_setup_lock_dir(lock_path: str, unusable=None, acl_check=None) -> int:
    """Create (if absent) + open + validate the setup lock DIRECTORY; return the
    open fd (not yet flocked).

    #3791 (C): the lock object is a directory, not a file. A directory cannot
    be hard-linked, and only its owner can open a 0700 one, so no other account
    can hold the lock and stall every start. Created 0700 (a lost create race,
    FileExistsError, is fine), opened O_RDONLY|O_DIRECTORY|O_NOFOLLOW: a
    symlink or a non-directory at the name is refused, never followed.
    The owner check compares against the EFFECTIVE uid, so a lock directory
    owned by another account is refused even when running as root.

    Every failure raises DbSetupLockUnusable naming the path (#3882: or, for another lock built on this
    primitive, the typed error `unusable(lock_path, exc, "use")` returns). Called again by
    _acquire_lock_dir when the post-flock inode recheck finds the name no
    longer refers to the locked directory (#3791).
    """
    fd = None
    created = False
    try:
        import errno as _errno
        import stat as _stat

        try:
            os.mkdir(lock_path, 0o700)
            created = True
        except FileExistsError:
            pass
        try:
            fd = os.open(lock_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            # Linux reports ENOTDIR (not ELOOP) for O_DIRECTORY|O_NOFOLLOW on a
            # symlink, so tell the two apart by looking at the name itself.
            try:
                is_link = _stat.S_ISLNK(os.lstat(lock_path).st_mode)
            except OSError:
                is_link = False
            if is_link:
                raise OSError("is a symbolic link, not a directory") from exc
            if exc.errno == _errno.ENOTDIR:
                raise OSError("is not a directory") from exc
            raise
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            raise OSError(
                f"is owned by uid {st.st_uid}, not the current uid {os.geteuid()}"
            )
        if created and _stat.S_IMODE(st.st_mode) != 0o700:
            # A directory THIS call just created is still umask-filtered (e.g.
            # 0o500 / 0o600 under an owner-masking umask) and may carry an
            # inherited default ACL. Normalise it before the ACL check; a
            # directory already at 0o700 needs no fchmod (#3791 m5), and an
            # EXISTING directory is left unrepaired until after the check.
            try:
                os.fchmod(fd, 0o700)
            except Exception as exc:
                mode = _stat.S_IMODE(st.st_mode)
                what = "wider than 0o700" if mode & 0o077 else "not 0o700"
                raise OSError(
                    f"has mode {mode:#o}, {what}, and cannot be set to 0o700: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            st = os.fstat(fd)
        if acl_check is not None:
            acl_check(lock_path, fd)
        mode = _stat.S_IMODE(st.st_mode)
        if mode != 0o700:
            # mkdir's mode is umask-filtered and ignored for an existing
            # directory; fchmod makes the 0700 invariant hold regardless. If we
            # cannot, refuse rather than lock under a directory other accounts
            # can open.
            try:
                os.fchmod(fd, 0o700)
            except Exception as exc:
                what = "wider than 0o700" if mode & 0o077 else "not 0o700"
                raise OSError(
                    f"has mode {mode:#o}, {what}, and cannot be set to 0o700: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
    except Exception as exc:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        raise (unusable or _setup_lock_unusable)(lock_path, exc, "use") from exc
    return fd


def _lock_fd_names_path(fd: int, lock_path: str) -> bool:
    """True iff fd and lock_path name the same file (st_dev, st_ino). A missing
    name (deleted, not re-created) is a mismatch, not an error."""
    try:
        cur = os.stat(lock_path, follow_symlinks=False)
    except FileNotFoundError:
        return False
    st = os.fstat(fd)
    return (st.st_dev, st.st_ino) == (cur.st_dev, cur.st_ino)


class _LockPolicy(NamedTuple):
    """What differs between the locks built on `_acquire_lock_dir`: the wait budget, the typed errors and
    their wording, how the holder is read and what it writes, and whether a waiter logs. The mechanics (the
    0700 directory, LOCK_EX|LOCK_NB, the inode recheck, the retry inside the deadline) are shared."""

    wait_s: float
    error_base: type            # re-raised as is (its subclasses are the policy's typed errors)
    unusable: object            # (lock_path, exc, stage) -> exception; stage "use" | "flock"
    read_holder: object         # (dir_fd) -> opaque holder, handed to expired / log_wait
    expired: object             # (lock_path, holder) -> exception, raised when wait_s runs out
    log_wait: object            # (lock_path, holder) -> None, or None for a lock that never logs
    holder_payload: bytes       # written into `holder` once the flock is held
    acl_check: object           # (lock_path, fd) -> None, or None for the plain mode rule


def _acquire_lock_dir(lock_path: str, policy: _LockPolicy) -> int:
    """The ONE implementation of the directory flock (#3791, generalised in place by #3882): create/open/
    validate the 0700 lock directory at `lock_path`, take LOCK_EX|LOCK_NB, recheck the inode, retry inside
    `policy.wait_s`, then write the holder file. Returns the open fd; the caller MUST release it. Raises
    the policy's typed errors and NEVER degrades to running unlocked -- deliberately NOT
    _with_state_lock's degrade-to-unlocked path: proceeding without the lock IS the race it closes."""
    try:
        import fcntl
    except Exception as exc:
        raise policy.unusable(lock_path, exc, "use") from exc
    fd = _open_db_setup_lock_dir(lock_path, policy.unusable, policy.acl_check)
    deadline = time.monotonic() + policy.wait_s
    next_log = 0.0

    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass  # EWOULDBLOCK/EAGAIN: held by another process -- wait below
            else:
                # #3791 (A): recheck that the fd we now hold still IS the
                # directory at the path. CLOSES: a waiter that was blocked on
                # the OLD inode when the name went away -- it now holds an
                # orphaned inode and would otherwise run beside a fresh process
                # that created the new directory; here it closes, re-opens
                # (re-creating the directory) and retries inside the SAME
                # deadline. DOES NOT CLOSE: a FRESH process arriving after the
                # name went away creates a new inode, locks it at once and
                # passes its own recheck, so it runs beside the ORIGINAL
                # holder. No ENGRAM code removes the directory and no message
                # tells anyone to; only someone doing it by hand opens that
                # window. A missing name counts as a mismatch.
                if _lock_fd_names_path(fd, lock_path):
                    break
                if time.monotonic() >= deadline:
                    raise policy.expired(lock_path, policy.read_holder(fd))
                os.close(fd)
                fd = None
                time.sleep(min(_SETUP_LOCK_POLL_S, max(deadline - time.monotonic(), 0.001)))
                fd = _open_db_setup_lock_dir(lock_path, policy.unusable, policy.acl_check)
                continue
            now = time.monotonic()
            holder = policy.read_holder(fd)
            if now >= deadline:
                raise policy.expired(lock_path, holder)
            if policy.log_wait is not None and now >= next_log:
                policy.log_wait(lock_path, holder)
                next_log = now + SETUP_LOCK_LOG_INTERVAL_S
            time.sleep(min(_SETUP_LOCK_POLL_S, max(deadline - now, 0.001)))
    except policy.error_base:
        if fd is not None:
            os.close(fd)
        raise
    except Exception as exc:
        if fd is not None:
            os.close(fd)
        raise policy.unusable(lock_path, exc, "flock") from exc
    # Holder: informational only (the wait / refusal messages name it). Written only
    # now that the flock is HELD, so a waiter can never overwrite the holder's
    # file. A strict regular-file write (refuses FIFO / symlink / hard link);
    # any failure just leaves the holder unknown to waiters.
    try:
        _regular_io.write_pidfile(
            os.path.join(lock_path, SETUP_LOCK_HOLDER_NAME),
            policy.holder_payload,
        )
    except Exception:
        pass
    return fd


def _acquire_db_setup_lock(setup_wait: str) -> int:
    """Take the exclusive cross-process setup lock; return the open fd.

    The caller MUST pass the fd to _release_db_setup_lock in a finally. Raises
    DbSetupLockBusy / DbSetupLockTimeout / DbSetupLockUnusable (all
    DbSetupLockError) and NEVER degrades to running unlocked -- deliberately
    NOT _with_state_lock's degrade-to-unlocked path: proceeding without the
    lock IS the race this lock exists to close.
    """
    if setup_wait == SETUP_WAIT_HOOK:
        wait_s, is_hook = SETUP_LOCK_HOOK_WAIT_S, True
    elif setup_wait == SETUP_WAIT_SERVER:
        wait_s, is_hook = SETUP_LOCK_SERVER_WAIT_S, False
    elif setup_wait == SETUP_WAIT_OWNER:
        wait_s, is_hook = SETUP_LOCK_OWNER_WAIT_S, False
    else:
        raise ValueError(
            f"setup_wait must be {SETUP_WAIT_HOOK!r}, {SETUP_WAIT_SERVER!r} or {SETUP_WAIT_OWNER!r}, "
            f"got {setup_wait!r}"
        )
    lock_path = str(DB_PATH) + SETUP_LOCK_SUFFIX

    def _expired(lock_path, holder):
        if is_hook:
            return DbSetupLockBusy(
                f"ENGRAM is upgrading its store in another process (pid {holder}); "
                f"memory blocks skipped this time"
            )
        return DbSetupLockTimeout(
            f"timed out after {wait_s}s waiting for setup lock {lock_path} held by "
            f"pid {holder}; the store was left untouched"
        )

    def _log_wait(lock_path, holder):
        print(
            f"[engram] waiting for setup lock held by pid {holder} ({lock_path})",
            file=sys.stderr,
        )

    return _acquire_lock_dir(lock_path, _LockPolicy(
        wait_s=wait_s,
        error_base=DbSetupLockError,
        unusable=_setup_lock_unusable,
        read_holder=_read_setup_lock_holder_pid,
        expired=_expired,
        log_wait=None if is_hook else _log_wait,
        holder_payload=f"{os.getpid()}\n".encode("ascii"),
        acl_check=None,
    ))


def _release_db_setup_lock(fd: int) -> None:
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(fd)
    except Exception:
        pass


# ── #3882: the store-maintenance lock, built on the primitive above ─────────

_STORE_MAINT_ROLE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def store_maint_lock_path(db_path) -> str:
    """The maintenance lock directory for the store at `db_path`: `<db>.maint.lockdir`. Derived from the
    PATH THE CALLER OPENS, never from engram_core.DB_PATH (the owner re-points that at its home)."""
    return str(db_path) + STORE_MAINT_LOCK_SUFFIX


def _read_store_maint_holder(dir_fd: int):
    """(pid, role) from the holder file, each None when absent, unreadable or malformed. Informational:
    it chooses a refusal's message and exit code, and is never exclusion. A role that is not a short
    plain word is treated as unreadable, so nothing odd reaches a terminal or a decision."""
    words = _read_lock_holder_words(dir_fd)
    if not words:
        return (None, None)
    pid = words[0] if words[0].isascii() and words[0].isdigit() else None
    role = words[1] if len(words) >= 2 and _STORE_MAINT_ROLE_RE.fullmatch(words[1]) else None
    return (pid, role)


def _lock_path_is_unusable_dir(lock_path) -> bool:
    """True iff `lock_path` exists, is a directory (lstat: a symlink is not one) and either belongs to
    another uid or lacks full owner rwx. Any failure of lstat itself, an absent path, or an own directory
    with full owner rwx is False. Reads only; never changes a mode."""
    import stat as _stat

    if lock_path is None:
        return False
    try:
        st = os.lstat(lock_path)
    except OSError:
        return False
    return _stat.S_ISDIR(st.st_mode) and (
        st.st_uid != os.geteuid() or (st.st_mode & _stat.S_IRWXU) != _stat.S_IRWXU
    )


def _classify_store_maint_unusable(exc: BaseException, lock_path=None):
    """(kind, errno_code) for the error that made the lock directory unusable. An OSError WITH an errno came
    from the system: a resource limit is retryable, a permission or read-only failure is "permission", any
    other (ENOENT included) is "unknown" (fail closed). EACCES and EPERM are "planted" instead when the lock
    path itself is a directory this account cannot use (_lock_path_is_unusable_dir); a path that is absent
    (the usual case: the parent is not writable) or cannot be examined stays "permission". An OSError
    WITHOUT an errno is one the primitive raised itself for a path it refuses (symlink, not a directory,
    foreign owner, mode): "planted". Anything else (a failed fcntl import) is "unknown"."""
    if not isinstance(exc, OSError):
        return ("unknown", None)
    code = exc.errno
    if code is None:
        return ("planted", None)
    if code in STORE_MAINT_RETRYABLE_ERRNOS:
        return ("retryable", code)
    if code in (errno.EACCES, errno.EPERM) and _lock_path_is_unusable_dir(lock_path):
        return ("planted", code)
    if code in STORE_MAINT_PERMISSION_ERRNOS:
        return ("permission", code)
    return ("unknown", code)


def _store_maint_unusable(lock_path: str, exc: BaseException, stage: str) -> "StoreMaintLockUnusable":
    verb = "flock" if stage == "flock" else "use"
    kind, code = _classify_store_maint_unusable(exc, lock_path)
    named = f" [{errno.errorcode.get(code, code)}]" if code is not None else ""
    return StoreMaintLockUnusable(
        f"cannot {verb} store-maintenance lock directory {lock_path}: {type(exc).__name__}: {exc}{named}; "
        f"refusing to touch the store without it",
        kind=kind, errno_code=code,
    )


def _store_maint_held(lock_path: str, holder) -> "StoreMaintLockHeld":
    pid, role = holder
    if pid is None and role is None:
        who = "another process (its holder file is absent or unreadable)"
    else:
        who = f"pid {pid or 'unknown'}" + (f" ({role})" if role else "")
    return StoreMaintLockHeld(
        f"the store is held for maintenance: lock {lock_path} is held by {who}",
        lock_path=lock_path, holder_pid=pid, holder_role=role,
    )


def acquire_store_maint_lock(db_path, role: str) -> int:
    """Take the exclusive store-maintenance lock for the store at `db_path`; return the open fd.

    NON-BLOCKING: one attempt plus the inode recheck, never a wait loop. A held lock raises
    StoreMaintLockHeld (holder pid and role from the informational holder file); an unusable lock
    directory raises StoreMaintLockUnusable. The caller MUST release the fd (release_store_maint_lock)
    or hold it to process exit: the kernel drops the flock when the holder dies, so a crash leaves no
    stale lock. `role` is `owner` or the tool's name; it is written as "<pid> <role>\n" into the holder
    file, for messages only."""
    if not _STORE_MAINT_ROLE_RE.fullmatch(role or ""):
        role = re.sub(r"[^A-Za-z0-9_.-]", "_", role or "")[:64] or "tool"
    return _acquire_lock_dir(store_maint_lock_path(db_path), _LockPolicy(
        wait_s=0,
        error_base=StoreMaintLockError,
        unusable=_store_maint_unusable,
        read_holder=_read_store_maint_holder,
        expired=_store_maint_held,
        log_wait=None,
        holder_payload=f"{os.getpid()} {role}\n".encode("ascii"),
        acl_check=None,
    ))


def release_store_maint_lock(fd: int) -> None:
    """Release a lock taken by acquire_store_maint_lock (the one release the setup lock uses too)."""
    _release_db_setup_lock(fd)


class DaemonLockError(RuntimeError):
    """Base for the surface-daemon lifetime-lock failures (#4374)."""


class DaemonLockHeld(DaemonLockError):
    """Another process holds the surface daemon's lifetime lock: a daemon of this version is alive."""


class DaemonLockUnusable(DaemonLockError):
    """The daemon lock directory could not be opened, validated or flocked; the daemon must not run its
    startup gate without it."""


def _daemon_lock_unusable(lock_path: str, exc: BaseException, stage: str) -> "DaemonLockUnusable":
    verb = "flock" if stage == "flock" else "use"
    return DaemonLockUnusable(
        f"cannot {verb} daemon lock directory {lock_path}: {type(exc).__name__}: {exc}"
    )


def _daemon_lock_held(lock_path: str, holder) -> "DaemonLockHeld":
    return DaemonLockHeld(f"another process holds the daemon lock {lock_path}")


_DAEMON_LOCK_ACL_XATTR = "system.posix_acl_access"


def _daemon_lock_perm_text(bits: int) -> str:
    return ("r" if bits & 4 else "-") + ("w" if bits & 2 else "-") + ("x" if bits & 1 else "-")


def _check_daemon_lock_acl(lock_path: str, fd: int) -> None:
    """Refuse a daemon lock directory another principal can effectively use (#4840).

    Runs on the opened directory fd (the same inode as the flock target) BEFORE
    `_open_db_setup_lock_dir`'s fchmod, which zeroes the ACL mask and would hide
    a real grant. The owner needs USER_OBJ rwx, and no other principal may hold
    an effective permission: the access ACL is judged when one exists (its mask
    is applied, so a zero-effective entry grants nothing), otherwise the mode.
    Raises OSError on refusal and returns None on pass. A malformed ACL or an
    xattr read failure other than ENODATA/EOPNOTSUPP/ENOTSUP refuses (fail
    closed)."""
    import stat as _stat
    import struct as _struct

    def _mode_fallback() -> None:
        mode = _stat.S_IMODE(os.fstat(fd).st_mode)
        if (mode & 0o700) == 0o700 and (mode & 0o077) == 0:
            return
        raise OSError(f"has mode {mode:#o}, not 0o700")

    if not hasattr(os, "getxattr"):
        _mode_fallback()
        return
    try:
        blob = os.getxattr(fd, _DAEMON_LOCK_ACL_XATTR)
    except OSError as exc:
        absent = {
            errno.ENODATA,
            errno.EOPNOTSUPP,
            getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        }
        if exc.errno in absent:
            _mode_fallback()
            return
        name = errno.errorcode.get(exc.errno, str(exc.errno))
        raise OSError(
            f"cannot read the access ACL ({_DAEMON_LOCK_ACL_XATTR}) of this lock "
            f"directory: {type(exc).__name__}: {exc} [{name}]"
        ) from exc

    def _unparsable(reason: str) -> OSError:
        return OSError(
            f"access ACL is unparsable ({reason}); refusing to use this lock directory"
        )

    if not isinstance(blob, (bytes, bytearray)):
        raise _unparsable(f"expected bytes, got {type(blob).__name__}")
    if len(blob) < 4:
        raise _unparsable(f"{len(blob)} bytes is shorter than the version header")
    (version,) = _struct.unpack_from("<I", blob, 0)
    if version != 2:
        raise _unparsable(f"version {version}, expected 2")
    if (len(blob) - 4) % 8:
        raise _unparsable(f"length {len(blob)} is not 4 + 8k")

    entries = []
    seen_fixed = set()
    for off in range(4, len(blob), 8):
        tag, perm, ident = _struct.unpack_from("<HHI", blob, off)
        if tag not in (0x01, 0x02, 0x04, 0x08, 0x10, 0x20):
            raise _unparsable(f"unknown entry tag {tag:#x}")
        if perm & ~0o7:
            raise _unparsable(f"entry tag {tag:#x} has permission bits {perm:#o}")
        if tag in (0x01, 0x04, 0x10, 0x20):
            if tag in seen_fixed:
                raise _unparsable(f"duplicate entry tag {tag:#x}")
            seen_fixed.add(tag)
        entries.append((tag, perm, ident))

    if 0x01 not in seen_fixed:
        raise _unparsable("missing USER_OBJ entry")
    if 0x04 not in seen_fixed:
        raise _unparsable("missing GROUP_OBJ entry")
    if 0x20 not in seen_fixed:
        raise _unparsable("missing OTHER entry")

    fixed = {tag: perm for tag, perm, _ in entries if tag not in (0x02, 0x08)}
    mask = fixed.get(0x10)

    def _effective(perm: int, tag: int) -> int:
        return perm & mask if mask is not None and tag in (0x02, 0x04, 0x08) else perm

    def _label(tag: int, perm: int, ident) -> str:
        text = _daemon_lock_perm_text(perm)
        eff = _daemon_lock_perm_text(_effective(perm, tag))
        if tag == 0x01:
            return f"user::{text} (effective {eff})"
        if tag == 0x20:
            return f"other::{text} (effective {eff})"
        if tag == 0x04:
            return f"group::{text} (effective {eff})"
        kind = "user" if tag == 0x02 else "group"
        return f"{kind}:{ident}:{text} (effective {eff})"

    owner_bad = fixed[0x01] != 0o7
    offending = None
    if owner_bad:
        offending = (0x01, fixed[0x01], None)
    elif fixed[0x20] != 0:
        offending = (0x20, fixed[0x20], None)
    elif _effective(fixed[0x04], 0x04) != 0:
        offending = (0x04, fixed[0x04], None)
    else:
        for tag, perm, ident in entries:
            if tag in (0x02, 0x08) and _effective(perm, tag) != 0:
                offending = (tag, perm, ident)
                break
    if offending is None:
        return
    tag, perm, ident = offending
    entry = _label(tag, perm, ident)
    mask_note = (
        f" under mask::{_daemon_lock_perm_text(mask)}" if mask is not None else ""
    )
    lead = (
        "access ACL does not grant the owner full access"
        if owner_bad
        else "access ACL grants non-owner access"
    )
    raise OSError(
        f"{lead}: {entry}{mask_note}; clear the effective access with: "
        f"chmod 700 {lock_path}"
    )


def acquire_daemon_lock(lock_path: str) -> int:
    """Take the surface daemon's lifetime lock at `lock_path` (NON-BLOCKING); return the open fd (#4374).

    Held means a daemon of this version is alive, so a held lock raises DaemonLockHeld; an unusable lock
    directory raises DaemonLockUnusable, and the caller must then refuse, never run unlocked. The caller
    holds the fd to process exit and never deletes the directory. The fd is non-inheritable (PEP 446
    default): the lock is released when the last fd to the open file description closes, which coincides
    with the holder's death only when no other process inherited it.

    One non-blocking attempt plus the inode recheck, no wait loop (wait_s=0). This copies the store-maintenance
    lock's policy ("a held lock is the answer"), not the setup lock's wait loop."""
    return _acquire_lock_dir(lock_path, _LockPolicy(
        wait_s=0,
        error_base=DaemonLockError,
        unusable=_daemon_lock_unusable,
        read_holder=lambda fd: None,
        expired=_daemon_lock_held,
        log_wait=None,
        holder_payload=f"{os.getpid()} daemon\n".encode("ascii"),
        acl_check=_check_daemon_lock_acl,
    ))


def _owner_service_commands(db_path):
    """(stop, start) shell commands for THIS seat's owner, built from the strings the repo already uses:
    Linux `engramd-owner-<key>.service` under `systemctl --user`, macOS the launchd label
    `com.engram.engramd-owner.<key>` with `setup-surface-daemon-service.sh --owner` (its bootout +
    bootstrap is the start). `<key>` is the one derivation, tools/engramd-owner-home-key.sh."""
    import platform
    import shlex

    q = shlex.quote
    tools = Path(__file__).resolve().parent / "tools"
    home = str(Path(db_path).resolve().parent)
    key = "$(bash %s %s)" % (q(str(tools / "engramd-owner-home-key.sh")), q(home))
    if platform.system() == "Darwin":
        return (
            "launchctl bootout gui/$(id -u)/com.engram.engramd-owner." + key,
            "bash %s --owner" % q(str(tools / "setup-surface-daemon-service.sh")),
        )
    unit = '"engramd-owner-%s.service"' % key
    return ("systemctl --user stop " + unit, "systemctl --user start " + unit)


# The ONE mapping from an unusable lock directory's kind to the sentence that says what is wrong. The
# offline tools (store_maint_refusal_text) and the owner (engramd_owner, OwnerStoreLockDirUnusable) both read
# it through store_maint_cause_text; the REMEDY stays per audience, because the owner serves the live store
# and must never be told to copy it.
# Each sentence has no final full stop: a caller closes it, or joins it to a clause of its own with ";".
STORE_MAINT_CAUSE = {
    "planted": "The lock path cannot be used as the lock directory: it is a symlink, not a directory, or a "
               "directory with another owner or without full owner permissions",
    "permission": "This account cannot create or open the lock directory (permission denied, or a read-only "
                  "filesystem)",
    "unknown": "The cause above is not one that is recognised, so no remedy is suggested",
    "retryable": "This looks transient (a resource limit, not a planted path)",
}


def store_maint_cause_text(kind: str) -> str:
    """The cause sentence for a StoreMaintLockUnusable `kind` (see STORE_MAINT_CAUSE)."""
    return STORE_MAINT_CAUSE[kind]


def store_maint_refusal_text(exc: "StoreMaintLockError", db_path=None) -> str:
    """The text a refused tool prints: what held the lock, that nothing was touched, and how to proceed.
    When the holder is an owner (or unknown), the platform's command to stop the owner and the one to
    start it again afterwards; when it is another maintenance tool, wait for it.

    A lock directory that cannot be used at all (StoreMaintLockUnusable) is a different problem: no
    owner is involved, so the text names the directory and the cause (the exception's own message, which
    names the errno), says nothing was touched, and keys the remedy on the cause: a resource limit
    (retryable) is transient, retry later; a permission or creation failure (denied, read-only) gets a
    copy of the store (with any -wal and -shm) to run against; a planted path (symlink, non-directory,
    foreign owner, mode, an own directory without owner rwx) gets "fix or remove that path"; an
    unrecognised error (a missing parent directory included) gets no guessed remedy. The sentence that
    names the cause comes from store_maint_cause_text, which the owner shares. No stop/start owner
    commands."""
    if isinstance(exc, StoreMaintLockUnusable) and exc.retryable:
        return "\n".join([
            str(exc),
            store_maint_cause_text("retryable") + "; this tool touched nothing. "
            "Retry later: no path needs fixing.",
        ])
    if isinstance(exc, StoreMaintLockUnusable) and exc.kind == "planted":
        return "\n".join([
            str(exc),
            store_maint_cause_text("planted") + ".",
            "This tool needs a usable lock directory beside the store; it touched nothing.",
            "Fix or remove that path, then run again.",
        ])
    if isinstance(exc, StoreMaintLockUnusable) and exc.kind == "unknown":
        # Neither remedy is known to apply: name the cause (the message carries the errno) and stop.
        return "\n".join([
            str(exc),
            "This tool needs a usable lock directory beside the store; it touched nothing. "
            + store_maint_cause_text("unknown") + ".",
        ])
    if isinstance(exc, StoreMaintLockUnusable):  # kind "permission": cannot create the lock where it must live
        return "\n".join([
            str(exc),
            store_maint_cause_text("permission") + ".",
            "This tool needs a writable directory beside the store for its lock; it touched nothing.",
            "To report on a read-only copy, copy the store, with any -wal and -shm files, to a writable "
            "directory and run against the copy.",
        ])
    lines = [
        str(exc),
        "This tool needs the store with no owner and no other repair running; it touched nothing.",
    ]
    role = getattr(exc, "holder_role", None)
    if role is not None and role != STORE_MAINT_OWNER_ROLE:
        lines.append(f"Another maintenance tool ({role}) holds the store. Wait for it to finish, then run this again.")
    elif isinstance(exc, StoreMaintLockHeld) and db_path is not None:
        stop, start = _owner_service_commands(db_path)
        lines.append("To proceed: stop the owner, run this tool again, then start the owner:")
        lines.append("  stop:  " + stop)
        lines.append("  start: " + start)
    return "\n".join(lines)


def acquire_store_maint_lock_or_report(db_path, role: str, *, file=None):
    """The tools' entry point: the lock's fd, or None after printing store_maint_refusal_text to `file`
    (default stderr). A tool that gets None exits STORE_MAINT_REFUSED_EXIT without touching the store."""
    try:
        return acquire_store_maint_lock(db_path, role)
    except StoreMaintLockError as exc:
        print("REFUSED: " + store_maint_refusal_text(exc, db_path),
              file=file if file is not None else sys.stderr)
        return None


def _require_absolute_data_dir(data_dir: str | Path) -> None:
    """Refuse a data_dir that is not an absolute path (#5233). The one check `_configure_paths` and
    `engram_sandbox` share, so the condition and its message live in one place."""
    if not Path(data_dir).is_absolute():
        raise ValueError("data_dir must be an absolute path, got %r" % (data_dir,))


def _configure_paths(data_dir: str | Path) -> None:
    """Reconfigure ALL module-level path globals from a single data_dir.

    `data_dir` must be an ABSOLUTE path; a relative one (or an unexpanded `~`) raises ValueError before any
    global is touched (#5233). A relative spelling would make every path global depend on the working directory
    at call time, and the failing-owner negative-cache key in `_decide_setup_beside_owner` would be the only
    thing keeping two different stores apart. Expanding `~` belongs to the callers
    (`EngramClient`, `engram_home()`), which also refuse relative input, so this function receives an absolute path.

    This is the ONLY safe way to redirect ENGRAM to a different directory.
    Manually patching individual path variables is fragile — if a new path
    is added to server.py and not patched, writes leak to production.

    Called at module load time (with env var / default), and by EngramClient
    and engram_sandbox() for test isolation.

    Incident context (the test-isolation lesson, the test-isolation incident): a test that manually patched
    DATA_DIR and DB_PATH contaminated the production engram with 5 test nodes.
    """
    global DATA_DIR, DB_PATH, SNAPSHOT_PATH, CONFIG_PATH, LOG_PATH
    global FEELING_NUDGE_MARKER, ERROR_INCIDENTS_PATH, CORNERSTONE_ANCHORS_PATH
    global PRINCIPLE_TRIGGERS_PATH
    global _walguard_last_check, _walguard_startup_done, _walguard_disabled_logged
    _require_absolute_data_dir(data_dir)
    DATA_DIR = Path(data_dir)
    DB_PATH = DATA_DIR / "knowledge.db"
    SNAPSHOT_PATH = DATA_DIR / "graph_snapshot.md"
    CONFIG_PATH = DATA_DIR / "config.json"
    LOG_PATH = DATA_DIR / "session_log.md"
    FEELING_NUDGE_MARKER = DATA_DIR / "feeling-nudge-active.json"
    ERROR_INCIDENTS_PATH = str(DATA_DIR / "error_incidents.json")
    CORNERSTONE_ANCHORS_PATH = str(DATA_DIR / "cornerstone_anchors.json")
    PRINCIPLE_TRIGGERS_PATH = str(DATA_DIR / "principle_triggers.json")
    # Reset walguard state when paths change (e.g. test isolation)
    _walguard_last_check = 0.0
    _walguard_startup_done = False
    _walguard_disabled_logged = False


# The use-action table, its default alpha and the Q-update live in the
# lightweight engram_restamp module (shared with the mention Stop hook); these
# are re-exports so no caller or server.py re-export changes.
USE_ALPHA = _restamp.USE_ALPHA
USE_ALPHA_DEFAULT = _restamp.USE_ALPHA_DEFAULT


UTIL_BETA = 0.10


IMP_BETA = 0.005


TIER1_MULTIPLIER = 30   # raw-retrieval pool size per source = top_k × 30


TIER2_MULTIPLIER = 4    # composite-shrink target           = top_k × 4


MMR_LAMBDA = 0.9


SPECIAL_TYPES_BYPASS = frozenset({
    # Status-bearing (already in special_nodes channel of engram_surface)
    "axiom",
    "contradiction",
    "question",
    "conjecture",
    "lesson",
    # Sparse anchor-types (NEW — Lei 2026-05-19 PM)
    "definition",
    "person",
    "goal",
})


SPECIAL_POOL_CAP = 10


FTS_SIM_FLOOR = 0.30


FTS_BUMP_NORMALIZER = 16.0   # sqrt(this) = 4.0; bump = sqrt(|bm25|) / 4.0


def engram_sandbox(data_dir: str | Path | None = None, keep: bool = False):
    """Context manager for isolated ENGRAM testing.

    Guarantees complete path isolation — every module-level path constant is
    redirected to a temporary directory. On exit, paths are restored and the
    temp directory is cleaned up (unless keep=True).

    Usage:
        import server
        with server.engram_sandbox() as sandbox_dir:
            # All server functions now operate on sandbox_dir
            result = server.engram_add_observation(...)
            # Production ~/.engram ($ENGRAM_HOME) is completely untouched

        # Paths automatically restored to production values

    Args:
        data_dir: Explicit sandbox directory. If None, creates a temp dir.
        keep: If True, don't delete the sandbox dir on exit (for inspection).

    Yields:
        Path to the sandbox data directory.

    Incident context (the test-isolation lesson): built after a test contaminated production
    engram because path constants were manually patched and one was missed.
    """
    import contextlib
    import tempfile
    import shutil

    @contextlib.contextmanager
    def _sandbox():
        global _SANDBOX_ACTIVE
        # Save original state
        original_dir = DATA_DIR
        original_sandbox = _SANDBOX_ACTIVE

        # Create sandbox directory
        if data_dir is not None:
            _require_absolute_data_dir(data_dir)
            sandbox_path = Path(data_dir)
            sandbox_path.mkdir(parents=True, exist_ok=True)
            created_tmpdir = False
        else:
            sandbox_path = Path(tempfile.mkdtemp(prefix="engram_sandbox_"))
            created_tmpdir = True

        try:
            # Redirect ALL paths
            _configure_paths(sandbox_path)
            _SANDBOX_ACTIVE = True

            # Write default config -- under the same rule as _ensure_data_dir (#4705): not into a
            # data dir that already holds a knowledge.db (C5); the sandbox writes its own minimal config.
            if not CONFIG_PATH.exists() and _may_write_default_config():
                _config_io.write_config_json(CONFIG_PATH, {
                    "trust_pool": [],
                    "confidence_map": CONFIDENCE_MAP,
                    "memory": {
                        "decay_base": 1.014,
                        "current_turn": 0,
                        "tier2_max_nodes": DEFAULT_TIER2_MAX_NODES,
                    },
                })

            _ensure_data_dir()
            yield sandbox_path
        finally:
            # Restore original paths
            _configure_paths(original_dir)
            _SANDBOX_ACTIVE = original_sandbox
            # Clean up
            if created_tmpdir and not keep and sandbox_path.exists():
                shutil.rmtree(sandbox_path)

    return _sandbox()


def _as_csv(v) -> str:
    """Coerce a list or None to a comma-string; pass strings through unchanged."""
    if isinstance(v, list):
        return ",".join(str(x) for x in v)
    return v or ""


# Contradiction status vocabulary (#3355). Two DIFFERENT questions, two different sets;
# do not unify them.
#   UNSETTLED (this constant): "does this contradiction still need adjudication
#   work?" -> active OR partially_resolved. Used by the obsolescence scan, reflect,
#   and (pinned by test) the health measurement. `open` is QUESTION vocabulary and
#   never a contradiction status.
#   OPEN (#1654, `_open_contradiction_ids`): "has no resolves closure landed?" ->
#   status 'active' only; deliberately NOT this set.
UNSETTLED_CONTRADICTION_STATUSES = ("active", "partially_resolved")


def _unsettled_contradiction_status_sql() -> str:
    """``IN (...)`` placeholder list for UNSETTLED_CONTRADICTION_STATUSES."""
    return ",".join("?" * len(UNSETTLED_CONTRADICTION_STATUSES))


VALID_NODE_TYPES = {
    "evidence",
    "observation_factual",
    "observation_predictive",
    "prediction",
    "derivation",
    "theory",
    "contradiction",
    "question",
    "axiom",
    "definition",
    "conjecture",
    "goal",
    "goal_tension",
    "feeling_report",
    "task",
    "lesson",
    "person",
    "cornerstone",
}


CLAIM_BEARING_TYPES = {
    "observation_factual",
    "observation_predictive",
    "derivation",
    "theory",
    "axiom",
    "conjecture",
}


def _is_claim_bearing(node_type: str) -> bool:
    """Is `node_type` claim-bearing (asserts something truth-evaluable)?

    Canonical home for the #2252 "derive from the classification, never
    re-enumerate it" check — callers that need to know whether a node's
    confidence is meaningful (e.g. whether a `min_confidence` predicate
    should apply to it at all) call this instead of re-deriving the
    membership test inline. (Sol Montaigne, stage 1.6/1.6a reconciliation
    — offered during PR #2261's colleague review after independently
    building the same helper for the mirror-image case.)
    """
    return node_type in CLAIM_BEARING_TYPES


def _refuse_ncb_confidence(node_type: str, confidence) -> None:
    """Raise if `node_type` is non-claim-bearing (NCB) and `confidence` is
    non-NULL.

    #2252 Stage 1.3 write-path guard. Today the partition holds by
    convention, not enforcement: most NCB `INSERT INTO nodes` sites simply
    never name the `confidence` column, which is structural luck rather
    than a guard — a new NCB write path that happened to pass a confidence
    would get it silently. Every node-creation call site is expected to
    call this, with the confidence value it is about to write (or `None`
    where the column isn't set), immediately before its `INSERT INTO
    nodes`.

    Deliberately routed through `_is_claim_bearing` — never an inline type
    list — so the check tracks `CLAIM_BEARING_TYPES` automatically as the
    partition's membership declaration changes. `_stamp_new_node` is
    deliberately NOT this guard's home: it feeds the *importance* formula,
    not the stored `confidence` column, and conflating the two is the
    trap #2252's W0 doc names (the "importance-seeding path" paragraph).

    Call sites that pass a literal `None` are audit markers, not live
    guards: they record that the site was reviewed and its type carries no
    confidence column, and — because `confidence is not None` is
    independent of partition membership — they cannot fire, under any
    future change to `CLAIM_BEARING_TYPES`. Do not copy the `None` idiom
    onto a new NCB write path believing it adds enforcement; if the new
    site can ever receive a non-NULL confidence, pass that value through
    instead so the guard is actually armed (round-2 colleague review on
    PR #2289, Ariadne — "the call-site corpus otherwise teaches the
    placebo idiom").
    """
    if confidence is not None and not _is_claim_bearing(node_type):
        raise ValueError(
            f"non-claim-bearing type '{node_type}' cannot carry a "
            f"non-NULL confidence ({confidence!r}) — the CB/NCB partition"
        )


# Valid TARGET types for the `instantiates` relation (#530): the principle-family
# nodes a claim-bearing source can realize. Lessons are deliberately ABSENT —
# incident → lesson membership is `exemplifies` territory (engine-coupled to the
# tripwire cache); _add_edge_impl rejects lesson targets with a pointer there.
INSTANTIATES_TARGET_TYPES = {
    "goal",
    "cornerstone",
    "definition",
    "axiom",
}


# Allowed (source_type, target_type) endpoint pairs for `generalizes`
# (#2753 epic D1, WS1). Direction: general -> specific — source is the MORE
# general node, target is the MORE specific one it generalizes.
#
# NOT for concrete nodes: incident -> lesson stays `exemplifies`, obs ->
# cornerstone stays `instantiates` — those are the example anchors a
# generalization_chain walk starts FROM (see generalization_chain below),
# never a `generalizes` endpoint themselves.
GENERALIZES_ALLOWED_PAIRS = frozenset({
    ("lesson", "lesson"),            # meta-lesson
    ("cornerstone", "lesson"),
    ("cornerstone", "cornerstone"),
    ("axiom", "cornerstone"),
    ("goal", "cornerstone"),
})

# The node types that can participate in `generalizes` at all (either side
# of GENERALIZES_ALLOWED_PAIRS) — the "principle family". Derived, not
# hand-listed twice, so a future pair addition can't silently desync the two.
GENERALIZES_PRINCIPLE_TYPES = frozenset(
    t for pair in GENERALIZES_ALLOWED_PAIRS for t in pair
)


def _relation_endpoint_error(relation: str, source_row, target_row) -> "str | None":
    """The relation-specific ENDPOINT-TYPE gates for writing ``relation``
    between two nodes, or None when the pair is acceptable.

    ONE guarded writer for these rules (#2243 step 3 part A): both
    ``_add_edge_impl`` (a new edge) and ``_retype_edge_impl`` (an existing
    edge's new relation) call this, so a re-type to X is refused with X's own
    text exactly when add_edge to X would be refused for the same node types.
    That equivalence is bounded to THESE node-type endpoint rules: a re-type
    to ``subtask_of`` also runs the grounding-family cycle check, which
    add_edge does not, so a re-type can be refused where add_edge would not be.
    Rows need ``id`` and ``type``.

    Covers: the ``instantiates`` boundary gates (#530: not a lesson target,
    target in INSTANTIATES_TARGET_TYPES, claim-bearing source) and the
    ``generalizes`` endpoint-pair rule (#2753 epic, WS1, D1), and the
    ``bears_on`` rule (#3615: question source; claim-bearing or contradiction
    target).

    Deliberately NOT here: is-current checks and the already-exists no-op
    (add-only), the ``generalizes`` cycle walk and the ``temporal_causal``
    order check (applied generically by each caller).
    """
    source_id, target_id = source_row["id"], target_row["id"]
    if relation == "instantiates":
        if target_row["type"] == "lesson":
            return (
                f"'instantiates' does not accept lesson targets — an "
                f"incident that is an instance of a lesson's pattern is "
                f"wired via `exemplifies` (engram_register_exemplar / "
                f"engram_lesson_register_incident), which feeds the "
                f"tripwire engine. Target '{target_id}' is a lesson."
            )
        if target_row["type"] not in INSTANTIATES_TARGET_TYPES:
            return (
                f"'instantiates' targets must be one of "
                f"{sorted(INSTANTIATES_TARGET_TYPES)} — the "
                f"principle-family node the source realizes. Target "
                f"'{target_id}' is type '{target_row['type']}'. For "
                f"intent-shaped task→goal contribution use `serves`; "
                f"for incident→lesson membership use `exemplifies`."
            )
        if not _is_claim_bearing(source_row["type"]):
            return (
                f"'instantiates' sources must be claim-bearing "
                f"({sorted(CLAIM_BEARING_TYPES)}); source "
                f"'{source_id}' is type '{source_row['type']}'."
            )
    if relation == "generalizes":
        pair = (source_row["type"], target_row["type"])
        if pair not in GENERALIZES_ALLOWED_PAIRS:
            return (
                f"'generalizes' does not accept a "
                f"{source_row['type']} -> {target_row['type']} pair. "
                f"Allowed: {sorted(GENERALIZES_ALLOWED_PAIRS)}. "
                f"Concrete nodes keep `exemplifies` (incident -> "
                f"lesson) / `instantiates` (claim -> principle) — "
                f"`generalizes` is reserved for principle -> "
                f"principle abstraction (source '{source_id}' is "
                f"type '{source_row['type']}', target '{target_id}' is "
                f"type '{target_row['type']}')."
            )
    if relation == "bears_on":
        # #3615: question -> claim-bearing node (or contradiction). The target
        # set is DERIVED from CLAIM_BEARING_TYPES (never re-listed, the
        # #2252 rule) plus `contradiction`. Shared with engram_ask's strict
        # `bears_on` field and with engram_retype_edge.
        if source_row["type"] != "question":
            return (
                f"'bears_on' sources must be type 'question' — the edge says "
                f"\"once this question is answered, the answer will count "
                f"for or against the target\". Source '{source_id}' is type "
                f"'{source_row['type']}'."
            )
        if (
            target_row["type"] not in CLAIM_BEARING_TYPES
            and target_row["type"] != "contradiction"
        ):
            return (
                f"'bears_on' targets must be claim-bearing "
                f"({sorted(CLAIM_BEARING_TYPES)}) or a 'contradiction'; "
                f"target '{target_id}' is type '{target_row['type']}'."
            )
    return None


VALID_RELATIONS = {
    "cites",
    "supported_by",
    "contradicts",
    "resolves",
    "derives_from",
    "acknowledged_derives_from",  # #2013 §12.5. A premise edge established by
                     # ADJUDICATION rather than at authorship: when an agent
                     # acknowledges that its claim survives a premise being
                     # superseded, the machine records that the node now also
                     # rests on the REPLACEMENT. Written only by
                     # engram_cascade_resolve — never agent-supplied, and
                     # `addable_after_creation: False` keeps engram_add_edge
                     # from reaching it (cascade relations are never
                     # agent-addable; that disjointness is load-bearing).
                     #
                     # DAG-EXEMPT BY CONSTRUCTION, not by preference: the
                     # acknowledging node exists BEFORE the replacement it
                     # comes to rest on — that is what an acknowledgement IS —
                     # so this edge always inverts creation order. Filing it as
                     # `derives_from` produced one time-ordering violation per
                     # acknowledgement, which is the defect §12.1 records.
    "supersedes",
    "retracts",
    "tensions",
    "serves",
    "subtask_of",
    "about",  # Bidirectional aboutness link, e.g. self-observation → the self-anchor
              # person node. Symmetric, DAG-exempt — can be added retroactively
              # and connects nodes in either chronological order.
    "exemplifies",  # Lightweight incident → lesson membership (incident is an
                    # instance of the lesson's pattern). Classification, not
                    # logical dependency — no confidence propagation, DAG-exempt
                    # so post-hoc registration and initial-creation use the
                    # same relation regardless of chronological order.
    "instantiates",  # Achievement-shaped relevance marker (#530, PR 3 of #510):
                     # source (claim-bearing node) realizes / implements /
                     # is-an-instance-of target (goal, cornerstone, definition,
                     # axiom). Distinct from `serves` (intent-shaped: work
                     # contributes TOWARD a goal) and from `exemplifies`
                     # (incident → lesson, engine-coupled to the tripwire
                     # cache). Lesson targets are mechanically REJECTED with a
                     # pointer to `exemplifies` — the boundary is a gate, not a
                     # doc. Pure relevance: no cascade, no confidence
                     # propagation, DAG-exempt (realization is not a temporal
                     # dependency — a goal may be articulated after the work
                     # that realizes it). The dream-master's post-hoc wiring
                     # tool; also the axiom-grounding shape for practice
                     # observations ("ob_X instantiates ax_Y").
    "predicted_by",  # #2252 W6: prediction <-predicted_by- observation_predictive
                     # pairing edge, split out of `supported_by`. Prediction is
                     # the SOURCE (the dependent claim), the predictive
                     # observation is the TARGET (the premise) — same direction
                     # `supported_by` used for this pairing. Minted once, at
                     # node-add time (engram_observation.py); never hand-addable
                     # (see _ADDABLE_AFTER_CREATION_RELATIONS below).
    "acknowledged_derives_from",  # #2357/#2013: cascade-frontier acknowledgement
                     # edge — a node whose stale premise resolved as
                     # "acknowledged" records this edge to the resolving
                     # replacement, so a LATER supersede of the replacement
                     # doesn't leave the acknowledgement silently stranded.
                     # Deliberately backwards in creation time (see its
                     # EDGE_CLASSIFICATIONS entry) — never hand-addable; minted
                     # by the cascade-resolution machinery once #2349 lands.
    "acknowledged_contradicts",  # #4075: the contradiction counterpart of
                     # acknowledged_derives_from. When a contradiction's side was
                     # SUPERSEDED and the agent acknowledges that the contradiction
                     # still stands, the machine records `ct --acknowledged_contradicts-->
                     # <live successor of that side>`, so a LATER revision of the
                     # successor marks the contradiction again (the original
                     # `contradicts` edge points at a now non-current node and would no
                     # longer be walked). Written only by engram_cascade_resolve; never
                     # agent-supplied. Contradictions are non-claim-bearing, so this edge
                     # is NOT a cascade relation: it is read by the parallel
                     # contradicts-edge walk (_affected_contradiction_ids), nowhere else.
    "generalizes",  # #2753 epic, WS1: general -> specific abstraction edge
                     # (source is the more general node, target the more
                     # specific one it generalizes). Allowed endpoints:
                     # lesson->lesson (meta-lesson), cornerstone->lesson,
                     # cornerstone->cornerstone, axiom->cornerstone,
                     # goal->cornerstone — see GENERALIZES_ALLOWED_PAIRS.
                     # Concrete nodes keep `exemplifies` (incident->lesson) /
                     # `instantiates` (claim->principle); those are the
                     # example anchors a generalization_chain walk starts
                     # FROM, never a `generalizes` endpoint. Classification
                     # tier: no confidence, no cascade — a pure routing edge
                     # that COEXISTS with `supported_by` (never replaces it).
                     # Whitelisted in engram_add_edge/engram_remove_edge
                     # (addable_after_creation/removable both True). Also
                     # writable at mint time via `generalized_by` on
                     # engram_add_lesson/engram_add_cornerstone.
                     # in the abstraction acyclicity family (real structural
                     # acyclicity — see its EDGE_CLASSIFICATIONS entry) and CYCLE-GUARDED AT
                     # WRITE TIME (see _generalizes_cycle_path below), not
                     # merely audited after the fact.
    "bears_on",  # #3615: question -> claim-bearing node (or contradiction):
                 # "once this question is answered, the answer will count for
                 # or against that claim". Direction-neutral, relevance only:
                 # no cascade, no confidence propagation, DAG-exempt (the
                 # answer may pre-date the question's filing), not grounding
                 # (a promise about future evidence is not evidence).
                 # Endpoints are enforced in
                 # engram_core._relation_endpoint_error. Surfaced by
                 # engram_resolve; its out-degree is engram_list's
                 # sort_by="bears_on" priority signal. Addable/removable
                 # after creation; also writable at ask time via
                 # engram_ask's `bears_on` field.
}


# #2357: dag_check used to do two jobs under one name. It was a sound proxy
# for real acyclicity only as long as every DAG-bearing edge also pointed
# backwards in creation time — which held for every relation below UNTIL
# `acknowledged_derives_from` (see its entry), whose whole point is to point
# forward. Split into two independent per-relation flags:
#   temporal_causal — PURE RENAME of the old dag_check semantics (creation-
#     order: source created at-or-after target). This is what every existing
#     call site (the supersede/add_edge timestamp guards, the startup scan)
#     actually measures, honestly named.
#   dag_family (#3210; replaced the bool `dag`) — the real, structural
#     property: which acyclicity FAMILY, if any, is this relation in?
#     "grounding" (cites, derives_from, acknowledged_derives_from,
#     predicted_by, retracts, subtask_of, supersedes, supported_by: all point
#     dependent -> premise), "abstraction" (generalizes), or None (not
#     acyclicity-checked). A cycle is only meaningful WITHIN a family: grounding
#     runs both ways relative to generality, so `generalizes` (general ->
#     specific) cannot share one acyclicity check with it -- a deduction-shaped
#     pair (specific supported_by general, general generalizes specific) is a
#     legal 2-cycle in the union. Every walk -- the batch audit, the write-time
#     guards, the retype guard -- derives its relation set from this field via
#     dag_family_relations(), never a literal. `dag` is no longer a key;
#     "is this relation acyclicity-checked" is `dag_family is not None`
#     (== DAG_RELATIONS membership).
#     Historical note, from when the key was the bool `dag`:
#     For every relation that existed before this split, dag == temporal_causal
#     (the two never diverged until now, so no relation needed re-judging).
#     `acknowledged_derives_from` is the first and so far only relation where
#     they differ: in the grounding family (a cycle through it would be
#     genuinely bad — see its entry), temporal_causal=False (it is deliberately backwards in time,
#     by construction).
# dag is per-relation, not scoped to CASCADE_RELATIONS — structural relations
# like supersedes/retracts/subtask_of need cycle protection too and are not
# cascade relations, so a walk limited to CASCADE_RELATIONS would miss a cycle
# among them entirely.
EDGE_CLASSIFICATIONS = {
    "about": {
        "cascade": False,
        "temporal_causal": False,
        "dag_family": None,
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
    "cites": {
        "cascade": False,
        "temporal_causal": True,
        "dag_family": "grounding",
        "removable": False,    # provenance load-bearing; removal would orphan claims
        "addable_after_creation": False,  # legacy dual-use; PR 3 introduces new relation for relevance-marking
        "provenance": True,
    },
    "contradicts": {
        "cascade": False,
        "temporal_causal": False,    # advisory check exempts contradicts (the contradicts-dag-exempt observation)
        "dag_family": None,
        "removable": False,    # structural commitment; alters epistemic stance
        "addable_after_creation": False,
        "provenance": False,
    },
    "derives_from": {
        "cascade": True,       # taint/stale propagation
        "temporal_causal": True,
        "dag_family": "grounding",
        "removable": False,    # cascade-bearing
        "addable_after_creation": False,
        "provenance": True,    # traced by _trace_evidence_roots in engram_core.py
    },
    "acknowledged_derives_from": {
        # #2357: the acknowledgement edge (#2013's cascade-frontier machine,
        # slice 3/4 — deferred there pending this split, see engram_revision.py
        # on the feature branch). An acknowledging node X necessarily exists
        # BEFORE the replacement P′ it comes to rest on — that is what an
        # acknowledgement IS — so `X --acknowledged_derives_from--> P′` is
        # always backwards in creation time: temporal_causal=False, by design,
        # not an oversight.
        #
        # But it is NOT exempt from acyclicity. Constructed through public
        # verbs only: base → P, X derives_from P, P′ derives_from X (legal —
        # X is unmarked at that moment), supersede P → P′, then acknowledge X.
        # The ack edge closes X → P′ → X. A real per-relation acyclicity family
        # is what catches that a plain "cascade relations are acyclic because
        # they're temporal_causal" argument cannot: grounding family, checked by a real edge
        # walk (see engram_dag_conformance.check_dag_conformance and the
        # write-time guard that #2349 lands at §12.7), independent of the
        # temporal direction.
        "cascade": True,        # must participate in cascade walks — that is
                                 # the entire reason this relation exists.
        "temporal_causal": False,
        "dag_family": "grounding",
        "removable": False,     # cascade-bearing, mirrors derives_from.
        "addable_after_creation": False,
        "provenance": True,
    },
    "acknowledged_contradicts": {
        # #4075: `ct --acknowledged_contradicts--> successor` is written when the
        # contradiction is acknowledged AFTER one of its sides was superseded; the
        # contradiction exists BEFORE the successor, so the edge always inverts
        # creation order: temporal_causal=False, by design (mirrors
        # acknowledged_derives_from). Unlike that relation it is NOT cascade-bearing
        # and not in a DAG family: a contradiction is non-claim-bearing and has no
        # premises, the edge points at a CONTESTED claim rather than a premise, and
        # `contradicts` (its sibling) is exempt on the same grounds.
        "cascade": False,
        "temporal_causal": False,
        "dag_family": None,
        "removable": False,     # structural commitment, mirrors contradicts.
        "addable_after_creation": False,    # minted by engram_cascade_resolve only.
        "provenance": False,
    },
    "exemplifies": {
        "cascade": False,
        "temporal_causal": False,    # advisory check exempts exemplifies (lesson edges, the exemplifies-dag-exempt observation)
        "dag_family": None,
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
    "generalizes": {
        # #2753 epic, WS1 (D1). Lei's ruling: semantically a membership/
        # abstraction edge (classification tier — see EDGE_TIERS below), no
        # confidence, no cascade, a routing edge coexisting with
        # `supported_by` (never a replacement for it). temporal_causal=False
        # is deliberate: a later concrete cornerstone can still generalize
        # to an older principle — the edge is allowed to point backwards in
        # time, same shape as `instantiates`/`serves`.
        #
        # The acyclicity family (abstraction) is what matters here (wording
        # fix on #2753, 2026-09-08 16:3xZ): real structural acyclicity — a cycle in
        # generalization/exemplification makes no sense, so `generalizes`
        # joins the relation set `engram_dag_conformance` walks (see
        # DAG_RELATIONS below) AND is cycle-guarded at WRITE time (see
        # _generalizes_cycle_path) — conformance is the after-the-fact
        # audit, the write guard is what stops a cycle landing.
        #
        # classification-tier + an acyclicity family is a combination present
        # nowhere else in this table (every classification-tier relation
        # today — instantiates/serves/exemplifies — has dag_family None); this is an
        # INTENTIONAL divergence from the tier's usual dag pattern,
        # acknowledged in EDGE_TIER_DIVERGENCE_ACK below.
        "cascade": False,
        "temporal_causal": False,
        "dag_family": "abstraction",
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
    "bears_on": {
        # #3615: question -> claim relevance marker. Non-cascade: the answer's
        # direction (support or weaken) is unknown when the edge is written, so
        # nothing propagates. temporal_causal=False: the answer may pre-date
        # the question's filing. dag_family None: a promise about future
        # evidence is not grounding. removable: over-applied wiring must be
        # correctable. The edge ROW survives a retract of either end.
        "cascade": False,
        "temporal_causal": False,
        "dag_family": None,
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
    "instantiates": {
        "cascade": False,      # pure relevance marker — no confidence propagation
        "temporal_causal": False,    # realization is not a temporal dependency (see VALID_RELATIONS note)
        "dag_family": None,
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
    "predicted_by": {
        "cascade": False,      # #2252 W6: settled, not a judgement call — Q1 FINAL on
                                # #2252 settles predictions as non-claim-bearing, so
                                # cascade reaching one has nothing to re-adjudicate.
                                # An earlier cascade:True clause was withdrawn by its
                                # own author; do not restore it.
        "temporal_causal": True,      # same provenance-chain shape as supported_by, which
                                # this edge is split out of.
        "dag_family": "grounding",
        "removable": False,    # provenance load-bearing, mirrors supported_by.
        "addable_after_creation": False,  # minted once at node-add time
                                           # (engram_observation.py); never hand-addable.
        "provenance": True,    # traced by _trace_evidence_roots in engram_core.py
    },
    "resolves": {
        "cascade": False,      # not a confidence-propagating edge
        "temporal_causal": False,    # back-reference edge: resolver legitimately pre-dates the question
                               # (a question filed and immediately resolved by a pre-existing node
                               # has resolver.created_at < question.created_at — correct, not a
                               # violation). Exemption added 2026-06-10, issue #1076.
        "dag_family": None,
        "removable": False,    # structural commitment
        "addable_after_creation": False,
        "provenance": False,
    },
    "retracts": {
        "cascade": False,      # #2252 Stage 1.0a: a retracts edge marks the CORRECTION of a
                                # wrong node, not a dependency on it — its source exists BECAUSE
                                # the target was found wrong. The retract-with-replacement path in
                                # `_retract_impl` (engram_revision.py) inserts
                                # `replacement —retracts→ retracted_node` (#2612: the replacement
                                # node itself is created by the caller beforehand, via its own
                                # canonical creation tool — _retract_impl only inserts the edge);
                                # walking this relation would make a retract cascade's first
                                # taint target the very node that is correcting it.
        "temporal_causal": True,
        "dag_family": "grounding",
        "removable": False,
        "addable_after_creation": False,
        "provenance": False,
    },
    "serves": {
        "cascade": False,
        "temporal_causal": False,    # same shape as instantiates: a goal can be articulated after the node
                               # that serves it — serves.source legitimately pre-dates serves.target.
                               # Exemption added 2026-06-10, issue #1076 (three-tier edge taxonomy).
        "dag_family": None,
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
    "subtask_of": {
        "cascade": False,
        "temporal_causal": True,
        "dag_family": "grounding",
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
    "supersedes": {
        "cascade": False,      # #2252 Stage 1.0a: same family as retracts — revision history,
                                # not evidential dependency. The widening this correction
                                # prevents is latent rather than loud: a current node cannot
                                # carry an incoming supersedes edge, and the cascade walk stops
                                # at non-current nodes, so a stale cascade:True here would only
                                # ever fire on invariant-violating data.
        "temporal_causal": True,
        "dag_family": "grounding",
        "removable": False,    # structural mutation; use engram-surgical for emergencies
        "addable_after_creation": False,
        "provenance": False,
    },
    "supported_by": {
        "cascade": False,      # #2252 Stage 1.3: post-1.3 supported_by is NCB
                                # accumulation (W0 doc: 99.2% of live instances are
                                # cornerstone-sourced vote edges). An NCB target has
                                # no claim to re-adjudicate, so cascade reaching it
                                # accomplishes nothing. provenance/temporal_causal/dag/removable
                                # deliberately UNCHANGED — this is a cascade-only flip.
        "temporal_causal": True,
        "dag_family": "grounding",
        "removable": False,
        "addable_after_creation": False,
        "provenance": True,    # traced by _trace_evidence_roots in engram_core.py
    },
    "tensions": {
        "cascade": False,
        "temporal_causal": False,    # relational tier (dependency/relational/classification): symmetric/cross-temporal
                               # like contradicts (already exempt). A tension between nodes has no causal
                               # direction; either can pre-date the other legitimately.
        "dag_family": None,
                               # Exemption added 2026-06-10, issue #1076 (three-tier edge taxonomy).
        "removable": True,
        "addable_after_creation": True,
        "provenance": False,
    },
}


# Derived from EDGE_CLASSIFICATIONS above — #2252 Stage 1.0b makes `cascade`
# and `provenance` load-bearing by deriving the walked-relation sets from the
# declaration instead of hardcoding them as SQL literals at each call site.
CASCADE_RELATIONS = frozenset(r for r, c in EDGE_CLASSIFICATIONS.items() if c["cascade"])
PROVENANCE_RELATIONS = frozenset(r for r, c in EDGE_CLASSIFICATIONS.items() if c["provenance"])

# Stable, sorted SQL IN-clause placeholder sets — parameterised (never
# string-interpolated), and sorted so set iteration order never leaks into
# generated SQL. Used by the provenance-root walk (engram_core.py, below).
_PROVENANCE_RELATIONS_SORTED = sorted(PROVENANCE_RELATIONS)
_PROVENANCE_RELATION_PLACEHOLDERS = ",".join("?" * len(_PROVENANCE_RELATIONS_SORTED))

# Same pattern, for the cascade walks in this module: the upstream
# (premise-direction) walk used by _walk_cascade_upstream /
# _trace_observation_leaves, and since #4727 the downstream taint walk too
# (_walk_cascade_downstream / _walk_cascade_from_root, promoted from
# engram_revision). engram_revision.py keeps its own copy of this constant for
# its remaining walks (_cascade_reaches); core has no dependency on revision
# (#2298, superseding #2255's "leave enumerated" doctrine for this specific
# walk — see _walk_cascade_upstream's docstring).
_CASCADE_RELATIONS_SORTED = sorted(CASCADE_RELATIONS)
_CASCADE_RELATION_PLACEHOLDERS = ",".join("?" * len(_CASCADE_RELATIONS_SORTED))

# Relations by which a claim-bearing node CONSUMES another as support. Used for
# citation-coverage ("is this observation cited by anything?"), NOT for cascade.
# DELIBERATELY ENUMERATED, NOT DERIVED FROM `cascade` — see #2252 Stage 1.0b.
# These two sites (engram_lifecycle.py, engram_stats.py) ask a citation-coverage
# question that ONLY COINCIDENTALLY SHARED, pre-#2252-Stage-1.3, the same tuple
# as CASCADE_RELATIONS. #2252 Stage 1.3 (now landed) removed `cascade` from
# `supported_by`, so the two sets are no longer even numerically equal —
# CASCADE_RELATIONS no longer contains `supported_by` (see that constant for
# its current members), while this constant deliberately still includes
# `supported_by` for citation-coverage purposes. Had this constant been derived from CASCADE_RELATIONS instead of
# hand-enumerated, the uncited-observation metric would have silently changed
# meaning on the day Stage 1.3 landed, with no test to catch it — the
# now-realized divergence is exactly why it stays hand-enumerated.
# TODO(#1991): whether "uncited by derives_from/supported_by" is even a GOOD
# health metric is deliberately deferred to the health-score epic's design.
#
# #2349 blocker 2: also the ONE-HOP PREMISE relation set — `_direct_premise_ids`
# below ranges over this constant (not a second, separately-hand-enumerated
# `('derives_from', 'supported_by')` literal, which is what it did before this
# fix and which is why it could not see an `acknowledged_derives_from` premise).
# `acknowledged_derives_from` belongs here for the same reason `derives_from`
# and `supported_by` do: it is a genuine one-hop premise relation (the
# acknowledgement path writes it, and its EDGE_CLASSIFICATIONS entry carries
# `provenance: True`) — a node that has acknowledged once holds a real premise
# that neither the citation-coverage query nor `_direct_premise_ids` could see
# without this addition. Do NOT narrow this constant to CASCADE_RELATIONS
# instead (that is a DIFFERENT, narrower question — "which edges conduct a
# cascade" — and would drop `supported_by`, which citation-coverage needs).
CITATION_SUPPORT_RELATIONS = frozenset(
    {"derives_from", "supported_by", "acknowledged_derives_from"}
)
_CITATION_SUPPORT_RELATIONS_SORTED = sorted(CITATION_SUPPORT_RELATIONS)
_CITATION_SUPPORT_RELATION_PLACEHOLDERS = ",".join(
    "?" * len(_CITATION_SUPPORT_RELATIONS_SORTED)
)


# Relation minted for the prediction -> observation_predictive pairing edge
# (#2252 W6, split out of supported_by). Single-relation frozenset, defined
# here so the string 'predicted_by' has exactly one home — consumers read
# this constant (or the helper below), never a hand-listed literal.
PREDICTION_PAIRING_RELATIONS = frozenset({"predicted_by"})
_PREDICTION_PAIRING_RELATIONS_SORTED = sorted(PREDICTION_PAIRING_RELATIONS)
_PREDICTION_PAIRING_PLACEHOLDERS = ",".join("?" * len(_PREDICTION_PAIRING_RELATIONS_SORTED))


def prediction_pairing_exemption_sql(target_col: str = "n.id") -> "tuple[str, tuple[str, ...]]":
    """NOT-EXISTS SQL fragment + params: is `target_col` prediction-paired?

    Shared by the citation-coverage checks in engram_stats.py
    (``uncited_observations``) and engram_lifecycle.py (weak-grounding
    sweep) — #2252 W6. A prediction-paired observation counts as cited even
    though nothing points at it via CITATION_SUPPORT_RELATIONS (predictions
    are non-claim-bearing and never derive_from / cite anything back). This
    exemption clause was verbatim-duplicated across both modules with a
    hardcoded ``relation = 'supported_by'`` literal before the W6 split;
    unified here on PREDICTION_PAIRING_RELATIONS so a future rename of the
    pairing relation cannot silently break either site.

    Args:
        target_col: the column reference for the observation node's id in
            the caller's query (both current callers alias the node table
            as ``n``, so the default ``"n.id"`` covers both). A column
            reference cannot be a bound SQL parameter, so it is interpolated
            via f-string rather than passed as data — the identifier-shape
            guard below is the substitute for parameterization on this one
            argument (colleague review, #2252 W6): both current callers pass
            a constant and the default is a literal, so there is no live
            exposure today, but the guard closes the door on a future caller
            passing something dynamic that would look ordinary at the call
            site.

    Returns:
        (sql_fragment, params) — embed the fragment (already-parenthesized
        ``NOT EXISTS (...)``) into the caller's larger query via an f-string,
        and append `params` to the caller's own params tuple in the position
        the fragment appears.

    Raises:
        ValueError: if `target_col` is not a bare SQL identifier or
            `table.column` reference.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?", target_col):
        raise ValueError(
            f"target_col must be a bare SQL identifier or table.column, got {target_col!r}"
        )
    sql = (
        "NOT EXISTS (\n"
        "                  SELECT 1 FROM edges e\n"
        f"                  WHERE e.target_id = {target_col} AND e.relation IN ({_PREDICTION_PAIRING_PLACEHOLDERS})\n"
        "                  AND e.source_id IN (SELECT id FROM nodes WHERE type = 'prediction')\n"
        "              )"
    )
    return sql, tuple(_PREDICTION_PAIRING_RELATIONS_SORTED)


def no_citing_derivation_sql(target_col: str = "n.id") -> "tuple[str, tuple[str, ...]]":
    """NOT-EXISTS SQL fragment + params: does no derivation or theory cite `target_col`? (#5325)

    The one home of the "is this observation cited" test, shared by
    engram_stats.py (``uncited_observations``) and engram_lifecycle.py (the
    reflect list). The source node is reached with a JOIN on its primary key.
    The earlier form, ``e.source_id IN (SELECT id FROM nodes WHERE type IN
    (...))``, was planned as a correlated list walk and took seconds on a
    store of tens of thousands of nodes; the join takes milliseconds and gives
    the same answer. Do not rewrite it as ``NOT IN (SELECT e.target_id ...)``:
    that form is NULL-unsafe.

    Deliberately NO ``is_current`` test on the source node ``s``: a superseded
    derivation that cites an observation still counts as citing it, as it did
    in the earlier form. An edge whose source names no node never joins, so
    it cites nothing.

    The edge alias is ``e`` and the source alias is ``s``; the caller's own
    query must not reuse them at the same level (the pairing helper above also
    uses ``e``, which is fine: each lives in its own subquery).

    Args:
        target_col: the observation node's id column in the caller's query.
            Guarded to a bare identifier or ``table.column`` for the same
            reason as in ``prediction_pairing_exemption_sql``.

    Returns:
        (sql_fragment, params): an already-parenthesised ``NOT EXISTS (...)``
        and the CITATION_SUPPORT_RELATIONS values, in sorted order, for its
        placeholders. Embed the fragment with an f-string and put `params` in
        the position the fragment appears.

    Raises:
        ValueError: if `target_col` is not a bare SQL identifier or
            `table.column` reference.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?", target_col):
        raise ValueError(
            f"target_col must be a bare SQL identifier or table.column, got {target_col!r}"
        )
    sql = (
        "NOT EXISTS (\n"
        "                  SELECT 1 FROM edges e JOIN nodes s ON s.id = e.source_id\n"
        f"                  WHERE e.target_id = {target_col}"
        f" AND e.relation IN ({_CITATION_SUPPORT_RELATION_PLACEHOLDERS})\n"
        "                  AND s.type IN ('derivation', 'theory')\n"
        "              )"
    )
    return sql, tuple(_CITATION_SUPPORT_RELATIONS_SORTED)


# ── Edge tier taxonomy ───────────────────────────────────────────────────────
#
# Three-tier classification of edge relations per the agent's edge taxonomy
# (the three-tier edge taxonomy: dependency / relational / classification).
# Maintained as a SEPARATE dict from
# EDGE_CLASSIFICATIONS so that existing consumers of that dict (which iterate
# its schema of {cascade, temporal_causal, dag_family, removable,
# addable_after_creation, provenance}) are not affected.
#
# Tier→temporal_causal expectation (#2357 renamed dag_check→temporal_causal;
# this tier map is about creation-order, not the newer `dag_family` acyclicity field
# — see EDGE_CLASSIFICATIONS's own header comment for why the two split):
#   dependency     ⇒ temporal_causal=True   (causal / provenance chain; temporal order matters)
#   relational     ⇒ temporal_causal=False  (symmetric or cross-temporal; no causal direction)
#   classification ⇒ temporal_causal=False  (realization / membership; no temporal constraint)
#
# NOTE on subtask_of: tiered "dependency" (temporal_causal=True) deliberately.
# A subtask generally post-dates its parent goal/task, making the DAG check
# correct in the common case. The rare task-reorg inversion (old task becomes
# subtask of a newer umbrella) has 0 current violations, so it stays checked.
# This is a watch item, not a divergence requiring acknowledgment.
#
# AUDIT SURFACE (not enforcement): test_edge_tier_audit.py uses this map to
# warn on unintended drift between temporal_causal flags and tier expectations.
# Divergence emits a warnings.warn for human review — never a hard failure.
# A relation MAY intentionally diverge (see EDGE_TIER_DIVERGENCE_ACK below).
EDGE_TIERS: dict[str, str] = {
    # dependency tier: causal / provenance edges; temporal_causal=True expected
    "cites":        "dependency",
    "derives_from": "dependency",
    "acknowledged_derives_from": "dependency",  # #2013 §12.5: a genuine
                                    # provenance edge (it records where a
                                    # node's ground now sits), so the tier
                                    # is right — but it's deliberately
                                    # temporal_causal=False (#2357 renamed
                                    # the old dag_check flag to
                                    # temporal_causal), an INTENTIONAL
                                    # divergence acknowledged in
                                    # EDGE_TIER_DIVERGENCE_ACK below.
    "retracts":     "dependency",
    "supersedes":   "dependency",
    "supported_by": "dependency",
    "subtask_of":   "dependency",
    "predicted_by": "dependency",  # #2252 W6: same provenance-chain shape as
                                    # supported_by, which it is split out of.
    # relational tier: symmetric / cross-temporal; temporal_causal=False expected
    "contradicts":  "relational",
    "acknowledged_contradicts": "relational",   # #4075: same stance as contradicts, cross-temporal; temporal_causal=False matches the tier
    "tensions":     "relational",
    "about":        "relational",
    "resolves":     "relational",   # epistemic-stance edge: a resolution closes a question/contradiction (pairs with contradicts), not a realization/membership
    "bears_on":     "relational",   # #3615: question -> claim; cross-temporal (the answer may pre-date the question), temporal_causal=False matches the tier
    # classification tier: realization / membership; temporal_causal=False expected
    "instantiates": "classification",
    "serves":       "classification",
    "exemplifies":  "classification",
    "generalizes":  "classification",  # #2753 epic, WS1: membership/
                                    # abstraction edge, temporal_causal=False
                                    # (matches this tier's expectation — the
                                    # INTENTIONAL divergence here is on the
                                    # `dag_family` field, not `temporal_causal`; see
                                    # EDGE_TIER_DIVERGENCE_ACK below and the
                                    # hard-failing test in
                                    # test_edge_tier_audit.py that checks it).
}

# Intentional-divergence acknowledgment table.
# If a relation's temporal_causal flag intentionally diverges from its tier's
# expectation, add it here with a short reason string. The audit test
# (test_edge_tier_audit.py) skips emitting a warning for acknowledged entries,
# preserving the ability to intentionally diverge without noisy CI output.
#
# #2753 WS1 widening: also the home for an intentional `dag_family`/tier
# divergence (distinct from the temporal_causal divergence above — see
# `generalizes` below, the first relation where the two kinds differ). The
# soft warn in test_edge_tier_audit.py checks temporal_causal only and would
# NOT catch a `dag_family`-only divergence's absence here; test_edge_tier_audit.py also carries
# a HARD-FAILING test for exactly that gap (added alongside this entry).
EDGE_TIER_DIVERGENCE_ACK: dict[str, str] = {
    "acknowledged_derives_from": (
        "#2357: deliberately backwards in creation time — the acknowledging "
        "node necessarily predates the replacement it acknowledges. Real "
        "acyclicity is still enforced via the grounding family, checked by an edge walk "
        "rather than the temporal_causal timestamp comparison."
    ),
    "generalizes": (
        "#2753 epic WS1, R1 (Lei's ruling, 2026-09-08 16:28Z): classification "
        "tier, but in the abstraction acyclicity family — every other "
        "classification-tier relation today "
        "(instantiates/serves/exemplifies) has dag_family None. Real structural "
        "acyclicity genuinely matters here (a cycle in generalization/"
        "exemplification makes no sense), so this is an intentional "
        "divergence on the `dag_family` field, not `temporal_causal` (which matches "
        "its tier's expectation at False, unremarkable on its own). Cycle "
        "prevention is enforced at WRITE time (see _generalizes_cycle_path) "
        "as well as by the batch conformance walk (DAG_RELATIONS)."
    ),
}

# DAG_EXEMPT_RELATIONS: relations exempt from the CREATION-ORDER (temporal_causal)
# check — the name predates #2357's dag/temporal_causal split and is kept for
# call-site stability, but every current reader (the startup consistency scan,
# the generic add_edge_impl timestamp guard) wants the temporal_causal set, not
# the newer real-acyclicity set (DAG_RELATIONS, `dag_family is not None`). Do
# not repoint this at that set without updating every reader — the two sets
# differ (acknowledged_derives_from is temporal_causal=False but in the
# grounding family).
DAG_EXEMPT_RELATIONS = frozenset(
    r for r, c in EDGE_CLASSIFICATIONS.items() if not c["temporal_causal"]
)

# The set of relations that must be walked for real acyclicity (#2357). Unlike
# CASCADE_RELATIONS (walked for taint/stale propagation), this set exists
# purely to bound the cycle-detection walk — see
# engram_dag_conformance.check_dag_conformance.
DAG_RELATIONS = frozenset(
    r for r, c in EDGE_CLASSIFICATIONS.items() if c["dag_family"] is not None
)

DAG_FAMILIES = ("grounding", "abstraction")


def dag_family_relations(family: str) -> "frozenset[str]":
    """The relations in one acyclicity family (#3210), derived from
    EDGE_CLASSIFICATIONS at call time -- never a hand-picked literal."""
    return frozenset(
        r for r, c in EDGE_CLASSIFICATIONS.items() if c["dag_family"] == family
    )


# ---------------------------------------------------------------------------
# The FIXED SQL templates behind ``dag_edge_set`` (#3542, owner-read registry).
#
# Six, one per live_only {True, False} x filter {none, source_id, target_id}; a
# source_id AND target_id together is refused (no caller needs it). They are
# string LITERALS, not built at import time, because the build-time read scanner
# (tools/engramd_read_scan.py, #3196) admits only a call-site literal or a
# module-level string Constant and the owner process executes only the templates
# it registered: a ``.format()``-built constant is a scanner ``variable``
# failure. The relation set is a bound parameter (``json_each(?)``, the #3324
# form), never string-built. The liveness clause is NOT a second definition:
# tests/test_edge_liveness_ssot_3542.py pins every live template, character for
# character, to what ``_CURRENT_EDGE_PREDICATE`` generates, so editing either
# side alone reddens it. Regenerate the registry with the scanner after any edit
# here (src/engram/engramd_read_templates.json).
# ---------------------------------------------------------------------------
_DAG_EDGES_LIVE_ALL_SQL = (
    'SELECT e.source_id AS source_id, e.target_id AS target_id, e.relation AS r'
    'elation FROM edges e JOIN nodes s ON s.id = e.source_id JOIN nodes t ON t.'
    'id = e.target_id WHERE e.relation IN (SELECT value FROM json_each(?)) AND '
    "(s.is_current = 1 AND s.status != 'retracted') AND (t.is_current = 1 AND t"
    ".status != 'retracted') ORDER BY e.source_id, e.target_id, e.relation"
)
_DAG_EDGES_LIVE_SOURCE_SQL = (
    'SELECT e.source_id AS source_id, e.target_id AS target_id, e.relation AS r'
    'elation FROM edges e JOIN nodes s ON s.id = e.source_id JOIN nodes t ON t.'
    'id = e.target_id WHERE e.relation IN (SELECT value FROM json_each(?)) AND '
    "(s.is_current = 1 AND s.status != 'retracted') AND (t.is_current = 1 AND t"
    ".status != 'retracted') AND e.source_id = ? ORDER BY e.source_id, e.target"
    '_id, e.relation'
)
_DAG_EDGES_LIVE_TARGET_SQL = (
    'SELECT e.source_id AS source_id, e.target_id AS target_id, e.relation AS r'
    'elation FROM edges e JOIN nodes s ON s.id = e.source_id JOIN nodes t ON t.'
    'id = e.target_id WHERE e.relation IN (SELECT value FROM json_each(?)) AND '
    "(s.is_current = 1 AND s.status != 'retracted') AND (t.is_current = 1 AND t"
    ".status != 'retracted') AND e.target_id = ? ORDER BY e.source_id, e.target"
    '_id, e.relation'
)
_DAG_EDGES_ALL_STORED_ALL_SQL = (
    'SELECT e.source_id AS source_id, e.target_id AS target_id, e.relation AS r'
    'elation FROM edges e WHERE e.relation IN (SELECT value FROM json_each(?)) '
    'ORDER BY e.source_id, e.target_id, e.relation'
)
_DAG_EDGES_ALL_STORED_SOURCE_SQL = (
    'SELECT e.source_id AS source_id, e.target_id AS target_id, e.relation AS r'
    'elation FROM edges e WHERE e.relation IN (SELECT value FROM json_each(?)) '
    'AND e.source_id = ? ORDER BY e.source_id, e.target_id, e.relation'
)
_DAG_EDGES_ALL_STORED_TARGET_SQL = (
    'SELECT e.source_id AS source_id, e.target_id AS target_id, e.relation AS r'
    'elation FROM edges e WHERE e.relation IN (SELECT value FROM json_each(?)) '
    'AND e.target_id = ? ORDER BY e.source_id, e.target_id, e.relation'
)


def dag_edge_set(
    conn: sqlite3.Connection, relations: "Iterable[str] | None" = None, *,
    live_only: bool = True, source_id: "str | None" = None,
    target_id: "str | None" = None,
) -> "list[tuple[str, str, str]]":
    """THE ONE definition of the DAG-relation edge set of a graph (#3542, Lei
    2026-10-21: "ONE definition, no drift ever"). Returns ``(source_id,
    target_id, relation)`` triples, deterministically ordered, for every edge on
    ``relations`` (default ``DAG_RELATIONS``; callers pass a family, or
    ``CASCADE_RELATIONS`` for a cascade walk), optionally narrowed to one
    ``source_id`` and/or ``target_id`` (the per-node step of a walk).

    ``live_only=True`` (the default, and what every cycle JUDGE and every
    liveness-bounded walk uses: the downstream cascade, ``_cascade_reaches``):
    only LIVE STRUCTURE -- an edge counts iff BOTH raw endpoints are live
    (``_CURRENT_EDGE_PREDICATE``). Non-current nodes and their edges are
    provenance, not structure. No resolution through supersede chains.

    ``live_only=False``: the provenance-inclusive set (every stored edge on the
    relations, whatever its endpoints). Used (a) by the informational
    frozen-closed line of ``check_dag_conformance`` so both numbers come from one
    function, (b) by the first hop of a cascade from a node that has JUST stopped
    being live (a retract / supersede root, whose own edges are by construction
    provenance), and (c) by readers whose SUBJECT is the provenance itself (the
    supersedes chain, an acknowledged-dead premise, the stored premise list of a
    recompute), and (d) by provenance traversals whose subject is the ancestor
    chain (``_walk_cascade_upstream``: terminates by its visited set and budget,
    not by liveness). A cycle judge or a liveness-bounded walk must not use it.

    Every reader calls this; none restates the endpoint filter. The drift guard
    tests/test_edge_liveness_ssot_3542.py enforces that."""
    rels = sorted(DAG_RELATIONS if relations is None else relations)
    if not rels:
        return []
    if source_id is not None and target_id is not None:
        raise ValueError("dag_edge_set: pass source_id or target_id, not both")
    rels_json = json.dumps(rels)
    # One execute call per template, each naming its module constant directly:
    # the read scanner resolves only a bare module-level literal at a call site.
    if live_only:
        if source_id is not None:
            rows = conn.execute(_DAG_EDGES_LIVE_SOURCE_SQL, (rels_json, source_id))
        elif target_id is not None:
            rows = conn.execute(_DAG_EDGES_LIVE_TARGET_SQL, (rels_json, target_id))
        else:
            rows = conn.execute(_DAG_EDGES_LIVE_ALL_SQL, (rels_json,))
    else:
        if source_id is not None:
            rows = conn.execute(_DAG_EDGES_ALL_STORED_SOURCE_SQL, (rels_json, source_id))
        elif target_id is not None:
            rows = conn.execute(_DAG_EDGES_ALL_STORED_TARGET_SQL, (rels_json, target_id))
        else:
            rows = conn.execute(_DAG_EDGES_ALL_STORED_ALL_SQL, (rels_json,))
    return [(r[0], r[1], r[2]) for r in rows.fetchall()]


# ---------------------------------------------------------------------------
# engram_retype_edge's allowed-move table (issue #2265, epic #2252).
# docs/internal/2265-2347-edge-correction-design.md sec.2: "a re-type may only move an
# edge to a relation that claims LESS" -- supported_by/derives_from/cites are
# all provenance-bearing; about/exemplifies are not. Any move not in this
# table is refused, including every move in the opposite (stronger)
# direction. The value is None (no extra condition) or a tuple of node
# `type` values the TARGET must already be one of. (#2243 step 3 part A
# widens a loose `cites` (one that is not observation -> evidence) to every
# addable relation; see the block below.) A `cites` between an observation
# and its evidence (the pair core._cites_pair_error accepts) is provenance and
# is never retypable: engram_retype_edge refuses it before this table's moves
# are applied.
# ---------------------------------------------------------------------------
#
# #2243 step 3 part A: a LOOSE `cites` may be re-typed to EVERY relation that
# is addable after creation (Lei's ruling: loose cites -> `about` or another
# non-provenance edge type). That half of the table is DERIVED from
# EDGE_CLASSIFICATIONS, never a hand-typed list, so a relation that gains or
# loses addable_after_creation moves with it. The relation-specific endpoint
# rules for the new relation are enforced by the same helper engram_add_edge
# uses (engram_core._relation_endpoint_error).

# Required TARGET node types for any re-type into `exemplifies` (one
# definition, shared by derives_from->exemplifies and cites->exemplifies).
EXEMPLIFIES_TARGET_TYPES = ("lesson", "cornerstone")

RETYPE_ALLOWED_MOVES: "dict[tuple[str, str], tuple[str, ...] | None]" = {
    ("supported_by", "about"): None,
    ("derives_from", "about"): None,
    ("derives_from", "exemplifies"): EXEMPLIFIES_TARGET_TYPES,
    **{
        ("cites", _r): (EXEMPLIFIES_TARGET_TYPES if _r == "exemplifies" else None)
        for _r, _c in EDGE_CLASSIFICATIONS.items()
        if _c["addable_after_creation"]
    },
}


# ---------------------------------------------------------------------------
# `generalizes` substrate (#2753 epic, WS1).
# ---------------------------------------------------------------------------

def _dag_cycle_path(
    conn: sqlite3.Connection, relation: str, source_id: str, target_id: str,
) -> "list[str] | None":
    """Would inserting ``source_id --relation--> target_id`` close a cycle
    among CURRENT edges of ``relation``'s acyclicity FAMILY? Returns the cycle
    (list of node ids, first == last) if so, else None. A relation with no
    family (``dag_family is None``) has no walk: always None.

    #3210: the one write-time cycle helper. The walked relation set is the
    family of the edge being written, read from ``EDGE_CLASSIFICATIONS`` via
    ``dag_family_relations`` -- no relation literal here. ``grounding`` and
    ``abstraction`` are separate families because grounding runs both ways
    relative to generality, so a deduction-shaped ``generalizes`` edge
    (specific supported_by general, then general generalizes specific) is
    legal and must not be refused by a union walk.

    #2753 epic WS1 (D1) origin: the write-time guard for ``generalizes`` --
    refuse the edge and return the cycle path in the error. Conformance
    (``engram_dag_conformance.check_dag_conformance``) is the after-the-fact
    BATCH audit over the same families; this is the TARGETED check that stops
    a cycle landing in the first place.

    #3542 (Lei, 2026-10-21): the walk ranges over CURRENT nodes and CURRENT
    edges only (``_CURRENT_EDGE_PREDICATE``: both RAW endpoints live), the same
    predicate the gate uses, so the guard and the audit judge one graph. Nothing
    is resolved through supersede chains. If either endpoint of the edge being
    written is itself non-current, the edge is provenance and cannot close a
    live cycle: None, no refusal on cycle grounds (other guards are unchanged).
    This removes the earlier ``resolve=True`` chain resolution (#2812/#2813): a
    cycle that closes only through a superseded node is a frozen-closed
    component, reported informationally by the audit, never a refusal.

    BFS from ``target_id`` over existing current edges of the family
    (source->target): if ``source_id`` is reachable FROM ``target_id``, the
    candidate edge would close ``target_id -> ... -> source_id -> target_id``.
    """
    family = EDGE_CLASSIFICATIONS.get(relation, {}).get("dag_family")
    if family is None:
        return None
    if not _edge_is_current(conn, source_id, target_id):
        return None  # provenance: cannot close a live cycle
    if source_id == target_id:
        return [source_id, target_id]
    relations = dag_family_relations(family)

    adjacency: "dict[str, set]" = {}
    for sid, tid, _rel in dag_edge_set(conn, relations, live_only=True):
        adjacency.setdefault(sid, set()).add(tid)

    parent: "dict[str, str | None]" = {target_id: None}
    queue = [target_id]
    while queue:
        current = queue.pop(0)
        if current == source_id:
            path = []
            node = current
            while node is not None:
                path.append(node)
                node = parent[node]
            path.reverse()  # target -> ... -> source
            return [source_id] + path
        for nxt in sorted(adjacency.get(current, ())):
            if nxt not in parent:
                parent[nxt] = current
                queue.append(nxt)
    return None


def _generalizes_cycle_path(
    conn: sqlite3.Connection, source_id: str, target_id: str
) -> "list[str] | None":
    """Would inserting ``source_id --generalizes--> target_id`` close a
    cycle among CURRENT ``generalizes`` edges? Returns the cycle (list of node
    ids, first == last) if so, else None.

    #2753 epic WS1 (D1): the write-time cycle guard, called from every
    ``generalizes``-writing path (the generic ``engram_add_edge``, and the
    ``generalized_by`` mint-time wiring on ``engram_add_lesson``/
    ``engram_add_cornerstone``). #3210: now a thin caller of
    ``_dag_cycle_path`` -- ``generalizes`` is the sole member of the
    ``abstraction`` family, so the walk is the ``generalizes``-only walk, over
    current edges only (#3542; it no longer resolves through supersedes), and
    the walked set is read from ``EDGE_CLASSIFICATIONS`` rather than hard-coded.
    Deliberately NOT walked over the grounding family: see ``_dag_cycle_path``.
    """
    return _dag_cycle_path(conn, "generalizes", source_id, target_id)


def _resolve_to_current(conn: sqlite3.Connection, node_id: str) -> "str | None":
    """Resolve ``node_id`` to its CURRENT version via the supersedes chain.

    Returns ``node_id`` itself if it is already current, the current
    successor (via ``_current_successor``) if not, or None if ``node_id``
    doesn't exist or its chain dead-ends without reaching a current node
    (e.g. a retracted node with no replacement).

    #2753 epic WS1: shared by ``generalization_chain`` ("every rung
    resolves through supersedes to its CURRENT version" — the #1195
    508-vs-162-vs-143 hazard this fixes at read time) and by the
    ``generalizes`` edge-carry path (``engram_outgrow_cornerstone``).
    """
    row = conn.execute(
        "SELECT is_current FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if not row:
        return None
    if row[0] == 1:  # SELECT is_current
        return node_id
    return _current_successor(conn, node_id)


def generalization_chain(
    conn: sqlite3.Connection, node_id: str, max_depth: int = 4
) -> dict:
    """The generalization chain for ``node_id`` — #2753 epic WS1 (D2).

    For a PRINCIPLE node P (type in ``GENERALIZES_PRINCIPLE_TYPES`` — lesson/
    cornerstone/axiom/goal): P (resolved to its current version), then every
    node that ``generalizes`` P, transitively, to the HEADS (nodes with no
    incoming ``generalizes`` edge). Multiple parents allowed — a lesson may
    sit under two cornerstones; the walk is a small DAG, not a strict linear
    chain, and a node with >1 incoming ``generalizes`` edge appears once
    with multiple entries in its ``parents`` list.

    For a CONCRETE node C (e.g. observation/derivation, anything outside
    ``GENERALIZES_PRINCIPLE_TYPES``): its principles are the (resolved)
    targets of C's own ``exemplifies``/``instantiates`` edges; the walk
    starts from each of those roots instead of from C itself.

    Every rung resolves through ``supersedes`` to its CURRENT version
    (``_resolve_to_current``) before being walked further — a chain must
    never surface retired text (the #1195 508-vs-162-vs-143 hazard the
    epic's design section names).

    Depth-capped at ``max_depth`` rungs from the roots (root = depth 0, its
    parents = depth 1, ...) — a malformed cyclic graph (which the write-time
    guard, ``_generalizes_cycle_path``, should make unreachable in practice,
    but conformance is a batch audit that runs later, not a live guarantee
    at read time) must still terminate; the cap does that structurally
    (bounded iteration, not recursion, and each node is expanded at most
    once) even when the underlying data violates the DAG invariant.

    Returns a dict:
        {
            "start_id": node_id,               # the id the caller passed in
            "start_resolved_id": str | None,   # start's CURRENT version, or
                                                # None if it doesn't resolve
                                                # to one (missing / dead-end
                                                # supersede chain)
            "roots": [str, ...],   # the immediate principle id(s) the walk
                                    # began from (resolved-current) — the
                                    # (resolved) start itself for a
                                    # principle node, or the (resolved)
                                    # exemplifies/instantiates targets for a
                                    # concrete node
            "nodes": {
                resolved_id: {
                    "original_id": str,    # the id actually pointed at by
                                            # the generalizes/exemplifies/
                                            # instantiates edge, PRE-resolve
                    "parents": [resolved_id, ...],  # nodes this one is
                                            # directly generalized BY (one
                                            # rung up, resolved-current);
                                            # [] for a head or a node whose
                                            # expansion was cut off by
                                            # max_depth
                    "depth": int,           # rungs from the nearest root
                                            # this node was first reached at
                                            # (0 = a root)
                    "recall_summary": str | None,   # hydrated for EVERY
                                            # reached node — bounded (<=140)
                                            # and what D3 renders per rung.
                                            # None if the node carries none.
                    "claim": str | None,    # HEADS ONLY — present on entries
                                            # whose id is in "heads", absent
                                            # on middle rungs by design:
                                            # claim is unbounded and D3 wants
                                            # it for the head alone. Use
                                            # .get("claim") rather than [].
                },
                ...  # one entry per node reached, keyed by its CURRENT
                     # (resolved) id — deduped, so a node reached via two
                     # branches appears once with both parents recorded
            },
            "heads": [resolved_id, ...],   # resolved-current ids with NO
                                            # incoming generalizes edge —
                                            # rendered last per the epic's D3
            "truncated": bool,  # True if max_depth was hit while nodes were
                                 # still pending expansion (their "parents"
                                 # were never queried, so they are NOT
                                 # necessarily heads)
            "cycle_detected": bool,  # True if the walk completed (not
                                 # truncated) over a non-empty node set and
                                 # found NO head -- structurally impossible
                                 # in a valid DAG, so it means the resolved
                                 # graph contains a cycle. Distinct from
                                 # `truncated`: without this field the two
                                 # states are indistinguishable to a caller
                                 # and an empty `heads` reads as benign.
        }

    Public helper — WS2 (render) consumes this directly; keep the return
    shape stable across a signature change (add fields, don't repurpose
    existing ones) once WS2 branches off this tip.

    Raises ``ValueError`` for a ``max_depth`` that is negative or not an ``int`` (a ``bool``
    is refused too): a negative depth would expand nothing and then report ``truncated``,
    which is a false statement. ``0`` is valid and returns the roots only.
    """
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
        raise ValueError(
            f"generalization_chain: max_depth must be a non-negative int, got {max_depth!r}"
        )
    start_row = conn.execute(
        "SELECT id, type FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if not start_row:
        return {
            "start_id": node_id,
            "start_resolved_id": None,
            "roots": [],
            "nodes": {},
            "heads": [],
            "truncated": False,
            "cycle_detected": False,
        }

    start_resolved = _resolve_to_current(conn, node_id)

    roots_raw: "list[str]" = []
    if start_row[1] in GENERALIZES_PRINCIPLE_TYPES:  # SELECT id, type
        if start_resolved is not None:
            roots_raw = [start_resolved]
    else:
        rows = conn.execute(
            """SELECT target_id FROM edges
               WHERE source_id = ? AND relation IN ('exemplifies', 'instantiates')""",
            (node_id,),
        ).fetchall()
        roots_raw = [r[0] for r in rows]  # SELECT target_id

    nodes: dict = {}
    heads: "list[str]" = []
    roots: "list[str]" = []
    frontier: "list[str]" = []

    for raw in roots_raw:
        resolved = _resolve_to_current(conn, raw)
        if resolved is None:
            continue
        if resolved not in nodes:
            nodes[resolved] = {"original_id": raw, "parents": [], "depth": 0}
            frontier.append(resolved)
            roots.append(resolved)

    # #3542 (reviewer round 1 on #4010): this walk is a cycle JUDGE
    # (``cycle_detected`` below, consumed by both surface hooks), so it reads
    # the parent edges through the one edge-set definition, over CURRENT edges
    # only (``live_only=True``: both raw endpoints live) and resolves nothing
    # through supersede chains. A cycle that closes only through a superseded
    # node is provenance: the gate and the write guard call it clean, and so
    # must this. Resolution survives ONLY at the entry point (the start node
    # and the exemplifies/instantiates roots above, so a caller holding a
    # retired id still starts from its current successor); everything the walk
    # reaches after that is a raw live node, so resolution can never be what
    # produces ``cycle_detected``. A node with no live parent edge is a head
    # (a parent that was retracted or superseded is simply not an edge).
    depth = 0
    while frontier and depth < max_depth:
        next_frontier: "list[str]" = []
        for current in frontier:
            parent_ids = sorted({
                src for src, _t, _r in dag_edge_set(
                    conn, ("generalizes",), live_only=True, target_id=current)
            })
            if not parent_ids:
                if current not in heads:
                    heads.append(current)
                continue
            for parent in parent_ids:
                if parent not in nodes[current]["parents"]:
                    nodes[current]["parents"].append(parent)
                if parent not in nodes:
                    nodes[parent] = {
                        "original_id": parent,
                        "parents": [],
                        "depth": depth + 1,
                    }
                    next_frontier.append(parent)
        frontier = next_frontier
        depth += 1

    truncated = bool(frontier)

    # Does the REACHED subgraph contain a cycle? Answered by walking it,
    # not inferred from a summary property of it.
    #
    # This started as `not heads and not truncated` -- the reasoning being
    # that a finite walk must terminate at a head unless the cap cut it off.
    # That inference is GLOBAL, and `generalization_chain` is explicitly
    # multi-parent ("a lesson may sit under two cornerstones"), so a single
    # genuine head on ANY branch keeps `heads` non-empty and silences the
    # signal while a different branch loops. Found in #2812 colleague review
    # with a real repro: X with two parents, one resolving to a head and one
    # into a live 2-cycle, reported cycle_detected=False with the cycle
    # sitting in the returned `nodes`. That is a false NEGATIVE, which is the
    # direction that matters -- WS2 is told it can depend on this field.
    #
    # Two earlier attempts at this field were both summary-property
    # inferences and both were wrong (a false positive on a dead-ended
    # parent, then this false negative). So this is a direct DFS over the
    # already-materialized parents adjacency instead: iterative, colour-
    # marked, back-edge = cycle. It needs no `truncated` special case --
    # a depth-capped node simply has an empty `parents` list and terminates
    # its branch -- so a cycle inside a truncated walk is now caught too,
    # which the old form could not do by construction.
    WHITE, GREY, BLACK = 0, 1, 2
    _colour: "dict[str, int]" = {nid: WHITE for nid in nodes}
    cycle_detected = False
    for _root in nodes:
        if _colour[_root] != WHITE:
            continue
        # (node, parents-iterator) stack; GREY == on the current DFS path.
        _stack = [(_root, iter(nodes[_root]["parents"]))]
        _colour[_root] = GREY
        while _stack:
            _node, _it = _stack[-1]
            _advanced = False
            for _parent in _it:
                if _parent not in _colour:
                    continue  # defensive: parent outside the reached set
                if _colour[_parent] == GREY:
                    cycle_detected = True  # back-edge onto the active path
                    _stack = []
                    break
                if _colour[_parent] == WHITE:
                    _colour[_parent] = GREY
                    _stack.append((_parent, iter(nodes[_parent]["parents"])))
                    _advanced = True
                    break
            if cycle_detected:
                break
            if not _advanced and _stack:
                _done, _ = _stack.pop()
                _colour[_done] = BLACK
        if cycle_detected:
            break

    # ---- text hydration (#2753 WS1; contract settled on forum #407) --------
    # The walk above deliberately keeps _resolve_to_current's ONE-column
    # ``SELECT is_current`` — there is no row already in hand to widen, so
    # adding text there would take a 1-column PER-RUNG query to 3 on the
    # PreToolUse path (the hottest surface in the system). Hydrate ONCE here
    # instead, now that the reached set is known: TWO queries total,
    # independent of chain size, and no N+1 for the render side (WS2).
    #
    # The two fields are NOT one decision:
    #   recall_summary — bounded (<=140 by construction) and rendered per rung
    #                    by D3, so every reached node carries it.
    #   claim          — UNBOUNDED, and D3 wants it for the HEAD only ("the
    #                    head's claim in full, middle rungs as one-liners"),
    #                    so it never touches a middle rung.
    #
    # COUPLING, retired by #3324 (U4c-0): each read binds the reached set as
    # ONE JSON-array parameter and filters with ``IN (SELECT value FROM
    # json_each(?))``, so the bound-variable count is 1 regardless of set
    # size and SQLite's variable limit no longer applies here. ``max_depth``
    # bounds only the set's DEPTH and its breadth is bounded by nothing, so
    # that matters: no chunking is needed at any size. json_each needs
    # SQLite's JSON1 (built in from 3.38; measured on 3.45.1 and 3.53.0 on
    # the Linux seats; macOS seats not measured). A missing json_each raises
    # sqlite3.OperationalError -- deliberately uncaught, never empty. Still
    # TWO queries total, independent of chain size. The SQL text is a fixed
    # inline literal on purpose (no f-string, no concatenation): it is the
    # single template U4c's byte-exact read registry (#3196) can admit.
    if nodes:
        for _row in conn.execute(
            "SELECT id, recall_summary FROM nodes WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(nodes)),),
        ).fetchall():
            if _row[0] in nodes:
                nodes[_row[0]]["recall_summary"] = _row[1]
    for _nid in nodes:
        nodes[_nid].setdefault("recall_summary", None)

    if heads:
        for _row in conn.execute(
            "SELECT id, claim FROM nodes WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(list(heads)),),
        ).fetchall():
            if _row[0] in nodes:
                nodes[_row[0]]["claim"] = _row[1]
    for _hid in heads:
        if _hid in nodes:
            nodes[_hid].setdefault("claim", None)

    return {
        "start_id": node_id,
        "start_resolved_id": start_resolved,
        "roots": roots,
        "nodes": nodes,
        "heads": heads,
        "truncated": truncated,
        "cycle_detected": cycle_detected,
    }


_ADDABLE_AFTER_CREATION_RELATIONS = frozenset(
    r for r, c in EDGE_CLASSIFICATIONS.items() if c["addable_after_creation"]
)


DEFAULT_RESOLUTION_THRESHOLD = 0.7


TYPE_PREFIX = {
    "evidence": "ev",
    "observation_factual": "ob",
    "observation_predictive": "ob",
    "prediction": "pr",
    "derivation": "dv",
    "theory": "th",
    "contradiction": "ct",
    "question": "qu",
    "axiom": "ax",
    "definition": "df",
    "conjecture": "cj",
    "goal": "gl",
    "goal_tension": "gt",
    "feeling_report": "fl",
    "task": "tk",
    "lesson": "ls",
    "person": "pn",
    "cornerstone": "cs",
    "trust_signal": "ts",
}


GIT_EXE = os.environ.get(
    "ENGRAM_GIT_EXE",
    r"C:\Program Files\Git\cmd\git.exe" if os.name == "nt" else "git",
)


GIT_TIMEOUT = 15


# `git gc` is far slower than any other git call this module makes — measured
# 2026-08-15 against a 1.1 GB copy of a real ~/.engram/.git ($ENGRAM_HOME) (1196 loose
# objects): ~14s for the first (non-incremental) run, ~1.4s on a repeat call
# with nothing new to pack. GIT_TIMEOUT (15s) is sized for cheap plumbing
# calls and would be a coin-flip timeout for a bigger/slower-disk repo, so gc
# gets its own generous, bounded budget instead of borrowing GIT_TIMEOUT.
GIT_GC_TIMEOUT = 300


# The snapshot worker's push to the off-disk remote (#5032). One manual push needed 38 s before the host
# answered with its size refusal, so GIT_TIMEOUT (15s) cut the push off before the answer and the reason was
# lost. Not derived from a measured first push of a full split dump: that measurement is still open. Only the
# worker's own thread uses it. The direct commit path, whose caller waits, keeps GIT_TIMEOUT; the replay inside
# start_worker makes no push and leaves one to the thread.
GIT_PUSH_TIMEOUT = 300


def _kill_process_group(proc: subprocess.Popen) -> tuple:
    """Stop ``proc`` and the children it started; -> (stdout, stderr), what they had written until then. ``proc``
    must lead its own group (start_new_session on POSIX, CREATE_NEW_PROCESS_GROUP on Windows). Never raises, and
    waits at most 5 s for the end."""
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            # The leader's pid IS the group id; os.getpgid would fail once the leader has been reaped, and its
            # children would live on.
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass  # process (or group) already gone — nothing left to kill
    proc.kill()  # make sure the immediate process itself is reaped too
    try:
        out, err = proc.communicate(timeout=5)
        return out or "", err or ""
    except subprocess.TimeoutExpired as e:
        # A child that left the group still holds the pipe: best effort, don't hang the caller on it. What was read
        # until now is on the exception, as bytes even for a text pipe.
        return tuple(t.decode("utf-8", "replace") if isinstance(t, bytes) else t or "" for t in (e.output, e.stderr))


def _run_git_in_own_group(args: tuple, timeout: float, env: dict) -> subprocess.CompletedProcess:
    """Run git with its own time limit; when it runs out, git's children (the transport helper of a push) are
    stopped with it. Raises what ``subprocess.run`` raises; the TimeoutExpired carries what git had written.

    When git itself has ended and only a child still holds its output open, git's own answer counts: that is a
    result, not a timeout."""
    group: dict = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                   else {"start_new_session": True})
    # errors="replace": the time can run out in the middle of a character the host was writing.
    proc = subprocess.Popen([GIT_EXE, *args], cwd=DATA_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", env=env, **group)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        ended = proc.poll()  # before the kill, which would give a running git an exit code too
        out, err = _kill_process_group(proc)
        if ended is None:
            e.output, e.stderr = out, err
            raise
    except BaseException:
        _kill_process_group(proc)
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _git(*args: str, timeout: Optional[float] = None, **kwargs) -> subprocess.CompletedProcess:
    """Run a git command with timeout and no interactive prompts.

    ``timeout`` replaces GIT_TIMEOUT for this call and stops git's children too when it runs out. The result has
    ``timed_out = True`` when the time ran out, and only then: the text of a failure cannot tell, because a host
    can print "timed out" itself. ``partial_stderr`` then holds what git had written when ``timeout`` was given."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"  # never prompt for credentials/input
    try:
        if timeout is not None:
            if kwargs:
                raise TypeError(f"_git: timeout cannot be combined with {sorted(kwargs)}")
            return _run_git_in_own_group(args, timeout, env)
        return subprocess.run(
            [GIT_EXE, *args],
            cwd=DATA_DIR,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
            **kwargs,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        # Return a fake failed result rather than crashing
        import sys
        print(f"[engram] git command failed: {args} — {e}", file=sys.stderr)
        result = subprocess.CompletedProcess(args=[GIT_EXE, *args], returncode=1)
        result.stdout = ""
        result.stderr = str(e)
        result.timed_out = isinstance(e, subprocess.TimeoutExpired)
        if result.timed_out and timeout is not None:
            result.partial_stderr = e.stderr or ""
        return result


_git_available = False


def _has_upstream() -> bool:
    """True if the current branch already has an upstream tracking ref configured."""
    r = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return r.returncode == 0


def _push_head_ensuring_upstream(timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """Push HEAD to origin, wiring up the upstream tracking ref if the current
    branch does not already have one (#2046).

    Without an upstream, `git status` / `git status -sb` cannot report ahead/behind
    — the exact surface an agent or a human reaches for to check backup health prints
    a bare `## <branch>` with no divergence marker, indistinguishable from "fully
    pushed". A stalled worker or a rejected push then produces *no visible signal* on
    that surface, even though local commits keep piling up.

    `git push -u` is the right primitive: it sets the upstream on success and is a
    no-op on every push after the first (an already-tracked branch is left alone), so
    it's safe to call unconditionally rather than gating this behind a one-time
    install/enrollment step — which matters because a `~/.engram` ($ENGRAM_HOME) repo's remote may
    predate this fix and simply never have had `-u` used against it.

    ``timeout``: the snapshot worker passes GIT_PUSH_TIMEOUT (#5032). Without it (the direct commit path) the push
    has GIT_TIMEOUT. A push that ran out of time says so in ``stderr``, with the next step, after the end of what the
    host had said (known only when ``timeout`` was given).
    """
    args = ("push", "origin", "HEAD") if _has_upstream() else ("push", "-u", "origin", "HEAD")
    push = _git(*args) if timeout is None else _git(*args, timeout=timeout)
    if _push_timed_out(push):
        limit = GIT_TIMEOUT if timeout is None else timeout
        said = " ".join(getattr(push, "partial_stderr", "").split())[-_PUSH_PARTIAL_CAP:]
        push.stderr = ((f"{said} | " if said else "")
                       + f"the push did not finish within {limit:g} s; {BACKUP_PUSH_TIMEOUT_STEP}")
    return push


def _push_timed_out(push) -> bool:
    return getattr(push, "timed_out", False) is True


def _push_result(push, has_remote: bool) -> str:
    """The ``result`` of one push attempt for the status file: "timeout" when it ran out of time, else what
    ``_classify_push`` reads from the exit code and the text."""
    if _push_timed_out(push):
        return "timeout"
    return _classify_push(push.returncode, push.stderr or "", has_remote)


def _remote_push_text(push) -> str:
    """The ``remote_push`` value of a commit result: "success", "timeout: ..." or "failed: ..."."""
    if push.returncode == 0:
        return "success"
    if _push_timed_out(push):
        return f"timeout: {push.stderr.strip()[:_BACKUP_PUSH_STDERR_CAP]}"  # the next step is at its end
    return f"failed: {push.stderr.strip()[:200]}"


# ── Off-disk backup push status (#4205) ────────────────────────────────────
# The snapshot worker records the outcome of EVERY push attempt here so a refused
# push (a diverged remote) is readable by the SessionStart hook, engram_checkpoint
# and engram_diagnose instead of dying in the worker's stderr.
BACKUP_PUSH_STATUS_NAME = "backup-push-status.json"
_BACKUP_PUSH_STDERR_CAP = 300
_PUSH_PARTIAL_CAP = 150  # with the timeout sentence and the step after it, the text stays under the cap above
# At most 120 characters: the SessionStart line shows only the last 120 of the recorded text.
BACKUP_PUSH_TIMEOUT_STEP = "run `git push -u origin HEAD` once by hand in the ENGRAM home and read the host's answer"
_BACKUP_PUSH_FLARE_AGE_SECS = 24 * 3600


def _classify_push(returncode: int, stderr: str, has_remote: bool) -> str:
    """-> "ok" | "refused" | "rejected-size" | "error" | "no-remote" for one push attempt.

    rejected-size = the host refused an oversize blob (GH001). It has two causes
    that this classifier cannot tell apart (the push text names the blob, not
    its age): (a) one oversize blob already in unpushed history, which only a
    history edit fixes, never automatic; (b) a live file over the limit in the
    current tree, which the split dump layout (knowledge.sql.d, #5017) fixes,
    because no single part exceeds the cap. Look at the tree before editing
    history.

    refused = the remote turned the push away because histories diverged
    (non-fast-forward / [rejected] / fetch first). no-remote = nothing to push
    to. Anything else non-zero is "error" (network, auth, a remote hook).

    A push that ran out of time has no answer to classify: ``_push_result`` returns "timeout" for it first."""
    if returncode == 0:
        return "ok"
    low = (stderr or "").lower()
    if "gh001" in low or "exceeds github's file size limit" in low:
        return "rejected-size"
    if "non-fast-forward" in low or "[rejected]" in low or "fetch first" in low:
        return "refused"
    if not has_remote or "no configured push destination" in low:
        return "no-remote"
    return "error"


def _ahead_behind() -> tuple:
    """-> (ahead, behind) vs the upstream, or (None, None) when there is none."""
    r = _git("rev-list", "--left-right", "--count", "HEAD...@{u}")
    if r.returncode != 0:
        return (None, None)
    try:
        a, b = r.stdout.split()
        return (int(a), int(b))
    except ValueError:
        return (None, None)


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_backup_push_status(*, result: str, stderr: str, commit_sha, ahead, behind,
                              rewrite_guard=None) -> None:
    """Atomically write DATA_DIR/backup-push-status.json (tmp + os.replace, 0600).

    last_success_utc is stamped on "ok" and otherwise carried over from the previous
    file (null if never / the previous file is unreadable). Never raises: a status
    write must not fail the snapshot job it reports on."""
    path = Path(DATA_DIR) / BACKUP_PUSH_STATUS_NAME
    try:
        now = _utc_stamp()
        last_success = None
        if result == "ok":
            last_success = now
        else:
            try:
                prev = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(prev, dict) and isinstance(prev.get("last_success_utc"), str):
                    last_success = prev["last_success_utc"]
            except (OSError, ValueError):
                pass
        if rewrite_guard is None:
            rewrite_guard = _install_rewrite_guard()
        doc = {
            "last_attempt_utc": now,
            "last_success_utc": last_success,
            "last_commit_sha": commit_sha,
            "result": result,
            "stderr_tail": "" if result == "ok" else (stderr or "").strip()[-_BACKUP_PUSH_STDERR_CAP:],
            "ahead": ahead,
            "behind": behind,
            "rewrite_guard": rewrite_guard,
        }
        tmp = path.with_name("." + path.name + ".tmp")
        # #4380: the tmp name is deterministic, so a link planted there must not be
        # written through. Unlink it (removes the link, never its target), then
        # create it fresh with O_EXCL|O_NOFOLLOW: a link re-planted in between
        # fails the create (caught below, best-effort) instead of being truncated.
        try:
            os.unlink(str(tmp))
        except FileNotFoundError:
            pass
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(doc, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001 -- best-effort by contract
        import sys
        print(f"[engram] backup push status write failed: {e}", file=sys.stderr)


def _backup_push_view():
    """The status file as the readers want it: None when absent; a dict with
    result/last_success_utc/last_attempt_utc/ahead/behind otherwise; result
    "unreadable" (other fields None) when the file is malformed. A "timeout" also
    has ``next_step``, what to do about it (#5032)."""
    path = Path(DATA_DIR) / BACKUP_PUSH_STATUS_NAME
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return {"result": "unreadable", "last_success_utc": None, "last_attempt_utc": None,
                "ahead": None, "behind": None}
    view = {k: doc.get(k) for k in ("result", "last_success_utc", "last_attempt_utc", "ahead", "behind")}
    if view["result"] == "timeout":
        view["next_step"] = f"the last push did not finish; {BACKUP_PUSH_TIMEOUT_STEP}"
    return view


def _backup_push_flare(view) -> bool:
    """True when the off-disk backup needs a human: result != ok for 24 h or never
    succeeded, or the remote is ahead of us (behind > 0)."""
    if not view or view.get("result") in (None, "no-remote"):
        return False  # no remote is a configuration state, not a failure
    if view["result"] == "unreadable":
        return True
    behind = view.get("behind")
    if isinstance(behind, int) and behind > 0:
        return True
    if view["result"] == "ok":
        return False
    last = view.get("last_success_utc")
    if not last:
        return True
    try:
        ts = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - ts).total_seconds() > _BACKUP_PUSH_FLARE_AGE_SECS


# ── History-rewrite guard (#4205) ──────────────────────────────────────────
# A pushed commit that is later amended/reset/rebased leaves the remote on the old
# commit, and every later push is refused for good. The reference-transaction hook
# (git >= 2.28) refuses that rewrite mechanically; rewriting UNPUSHED commits stays free.
_REWRITE_GUARD_MIN_GIT = (2, 28)
_REWRITE_GUARD_MARKER = b"# engram: refuse to rewrite a pushed commit (#4205)"
REWRITE_GUARD_SCRIPT = r"""#!/bin/sh
# engram: refuse to rewrite a pushed commit (#4205). Managed file: _init_git rewrites it.
# Scope: this refuses rewriting a commit still reachable from refs/remotes/origin/*, not one
# that was ever pushed. After a fetch from a remote rewritten elsewhere (a sanctioned repair),
# the local branch may be reset onto the new history without the override. Intended for a
# single-writer memory repo; it is not a "never lose a pushed commit" guarantee.
[ "$1" = "prepared" ] || exit 0
while read -r old new ref; do
  case "$ref" in refs/heads/*) ;; *) continue ;; esac
  case "$old" in *[!0]*) ;; *) continue ;; esac
  case "$new" in *[!0]*) ;; *) continue ;; esac
  [ "$old" = "$new" ] && continue
  git merge-base --is-ancestor "$old" "$new" 2>/dev/null && continue
  [ -n "$(git for-each-ref --count=1 --contains "$old" refs/remotes/origin/ 2>/dev/null)" ] || continue
  branch=${ref#refs/heads/}
  if [ "$ENGRAM_ALLOW_HISTORY_REWRITE" = "1" ]; then
    home=$(cd "$(git rev-parse --git-dir)/.." && pwd)
    printf '%s %s %s -> %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$branch" "$old" "$new" >> "$home/backup-rewrite.log"
    continue
  fi
  short=$(printf '%s' "$old" | cut -c1-8)
  echo "engram: refusing to rewrite pushed commit $short on $branch; make a new commit (set ENGRAM_ALLOW_HISTORY_REWRITE=1 for a deliberate repair)" >&2
  exit 1
done
exit 0
"""


def _git_version():
    """-> (major, minor, patch) of the installed git, or None if unparseable."""
    r = _git("--version")
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", r.stdout or "") if r.returncode == 0 else None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else None


def _install_rewrite_guard() -> str:
    """Idempotently install the reference-transaction hook; -> the status-file
    rewrite_guard value: "installed" | "unsupported" | "opt-out" | "foreign-hook" (an
    existing hook without our marker is left alone). Never raises.

    What the hook protects: it refuses rewriting a commit that is still reachable from
    refs/remotes/origin/*, not a commit that was ever pushed. After a fetch from a remote
    someone rewrote elsewhere (a sanctioned repair), the local branch can be reset onto the
    new history without ENGRAM_ALLOW_HISTORY_REWRITE=1, dropping commits that had been
    pushed. For a single-writer memory repo that is intended."""
    try:
        ver = _git_version()
        if ver is None or ver[:2] < _REWRITE_GUARD_MIN_GIT:
            return "unsupported"
        r = _git("rev-parse", "--git-path", "hooks")
        if r.returncode != 0 or not r.stdout.strip():
            return "unsupported"
        hooks = Path(r.stdout.strip())
        if not hooks.is_absolute():
            hooks = Path(DATA_DIR) / hooks
        hook = hooks / "reference-transaction"
        want = REWRITE_GUARD_SCRIPT.encode("utf-8")
        if hook.is_file() and _REWRITE_GUARD_MARKER not in hook.read_bytes():
            return "foreign-hook"  # someone else's hook: never overwrite it
        if not (hook.is_file() and hook.read_bytes() == want and os.access(hook, os.X_OK)):
            hooks.mkdir(parents=True, exist_ok=True)
            tmp = hook.with_name(hook.name + ".tmp")
            tmp.write_bytes(want)
            os.chmod(tmp, 0o755)
            os.replace(tmp, hook)
        return "opt-out" if os.environ.get("ENGRAM_ALLOW_HISTORY_REWRITE") == "1" else "installed"
    except Exception as e:  # noqa: BLE001 -- startup must not fail on a guard install
        import sys
        print(f"[engram] rewrite guard install failed: {e}", file=sys.stderr)
        return "unsupported"


def _init_git():
    """Initialize git repo. Called once at startup with a generous timeout.

    Set ENGRAM_DISABLE_GIT=1 to opt out entirely. This is the clean fallback for
    environments where git resolution is broken — historically the Claude Desktop
    Windows app picked up the WSL git binary instead of the Windows one and the
    versioning layer had to be disabled. With ENGRAM_DISABLE_GIT=1, _git_available
    stays False and engram_checkpoint (formerly engram_nap) / engram_advance_turn
    silently skip committing while still saving the session log and graph state
    to disk.

    Also ensures a canonical .gitignore that excludes binary files, transient
    SQLite files, and other junk that must never be tracked. Idempotent —
    safe to call on an already-initialized repo.
    """
    global _git_available, GIT_TIMEOUT
    if os.environ.get("ENGRAM_DISABLE_GIT"):
        import sys
        print("[engram] ENGRAM_DISABLE_GIT set — version control disabled by user opt-out.", file=sys.stderr)
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Write .gitignore before git init so it's respected from the first commit.
    # Patterns verified 2026-06-02 against real files that slipped through before
    # this fix (*.db tracked, *.bak tracked, *.log tracked, etc.).
    _ensure_engram_gitignore(DATA_DIR)
    git_dir = DATA_DIR / ".git"
    if git_dir.exists():
        _git_available = True
        _install_rewrite_guard()  # #4205: idempotent; heals a missing/edited hook
        return
    # Use a longer timeout for init (first-run can be slow on Windows)
    saved_timeout = GIT_TIMEOUT
    GIT_TIMEOUT = 30
    try:
        r = _git("init")
        if r.returncode == 0:
            _git("config", "user.email", "engram@local")
            _git("config", "user.name", "KG Memory")
            _git_available = True
            _install_rewrite_guard()  # #4205
        else:
            import sys
            print(f"[engram] git init failed, version control disabled: {r.stderr}", file=sys.stderr)
    finally:
        GIT_TIMEOUT = saved_timeout


# The canonical .gitignore lines for an ENGRAM_HOME (see _ensure_engram_gitignore for the rationale of each).
# Public: tests and tools import it rather than keep a copy.
ENGRAM_GITIGNORE_PATTERNS = [
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "*.db-journal",
    "*?mode=*",
    "*.bak",
    "*.bak.*",
    "config.json.bak*",
    # #1989: guarded-writer backups (and the .partial-* temp a killed copy leaves).
    "config.json.engram-backup.*",
    "*.backfill-snapshot-*",
    "*.log",
    "marketplace/",
    "venv/",
    "__pycache__/",
    "*.pyc",
    "db-backup/",
    "claude-projects-archive/",
    "session-logs-archive/",
    "transcript-archive/",
    "session_log.md",
    # #4205: key material and dated backup copies must never ride into the off-disk
    # remote (a tracked secrets/ dir and two 157 MB knowledge.db.bak-<date> blobs
    # were found on fleet seats).
    "secrets/",
    "*api-key*",
    # #4503: the #1459 bearer token lands at $ENGRAM_HOME/forum-token on every
    # seat. It must live in this constant, not a seat-side hand-add: a canonical
    # refresh preserves only `!`-prefixed lines, so a hand-added line is dropped.
    "forum-token",
    "*.bak-*",
    # #4628: the installer helper keeps a 0600 copy of the user's Claude settings.json
    # here before a marketplace add; it can hold tokens and must never be staged.
    "install-backups/",
    # #4208: hand-made binary copies (backups/, dated knowledge.db.<suffix>) and the
    # rotating rollback copies the backup tool writes must never be staged.
    "backups/",
    "*.db.*",
    "db-backup/binary/",
    # #4967: the supervisor-liveness Stop hook keeps one small per-session state file here.
    ".supervisor-liveness-*.json",
    # #5318: the session-start probe's last-seen owner restart count (seat state, rewritten each fire).
    "owner-restart-count.json",
    # #5368: the state module's folder (seat/ and minds/) stays on this machine. The leading
    # slash means only the data directory's own folder.
    "/state/",
]


# #4208: tracked paths the backup run untracks (never deletes): binary copies that
# slipped past an older .gitignore. Read-only helper shared by the backup tool
# (which untracks them) and engram_diagnose (which counts them).
# Deliberate: the directory prefixes are anchored at the home ROOT only. The gitignore line
# `backups/` ignores at any depth, but the untracker only touches the home-root copies, which is
# where every known instance lives (a nested/backups/old.db is NOT matched). The two globs match
# the path's BASENAME, so my.db.d/readme.txt (basename readme.txt) is not matched, sub/dir/knowledge.db.<stamp>
# is, and so is a basename like x.db.md (it matches *.db.*) -- the gitignore line's own semantics.
_TRACKED_BINARY_PREFIXES = ("backups/", "db-backup/")
# The backup tool's file-name shapes (#4208), defined once: tools/backup_knowledge_db.py (rotation)
# and engram_stats (engram_diagnose) both import them, so the two cannot drift.
BACKUP_ARCHIVE_RE = re.compile(r"^knowledge-(\d{4}-\d{2}-\d{2})(-\d+)?\.sql$")
BACKUP_BINARY_RE = re.compile(r"^knowledge-\d{4}-\d{2}-\d{2}T\d{6}Z\.db$")
_TRACKED_BINARY_GLOBS = ("*.db.*", "*.bak-*", "config.json.engram-backup.*")


def _tracked_binary_paths(engram_home: "Path") -> list:
    """Paths git tracks under *engram_home* that match backups/**, db-backup/**, *.db.* or *.bak-*.

    Read-only (`git ls-files -z`). Returns [] when *engram_home* is not a git repo.
    Raises RuntimeError when git fails inside a repo, so a caller that reports on it
    (engram_diagnose) shows the failure instead of a false zero.
    """
    import fnmatch
    home = Path(engram_home)
    if not (home / ".git").exists():
        return []
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        r = subprocess.run(
            [GIT_EXE, "-C", str(home), "ls-files", "-z"],
            capture_output=True, timeout=GIT_TIMEOUT, env=env,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        raise RuntimeError(f"git ls-files failed in {home}: {type(exc).__name__}: {exc}") from exc
    if r.returncode != 0:
        raise RuntimeError(f"git ls-files failed in {home}: {r.stderr.decode('utf-8', 'replace').strip()}")
    out = []
    for raw in r.stdout.split(b"\0"):
        if not raw:
            continue
        p = raw.decode("utf-8", "surrogateescape")
        if p.startswith(_TRACKED_BINARY_PREFIXES) or any(fnmatch.fnmatchcase(p.rsplit("/", 1)[-1], g) for g in _TRACKED_BINARY_GLOBS):
            out.append(p)
    return out


def _ensure_engram_gitignore(data_dir: "Path") -> None:
    """Write (or refresh) DATA_DIR/.gitignore with the canonical ENGRAM patterns.

    Idempotent: if the file already contains ALL required patterns it is left
    unchanged. If it is absent or missing patterns, the canonical content is
    written (replacing any prior content — the canonical set is the authoritative
    truth, not a patch-on-top). Any hand-added negation lines (`!pattern`) in the
    prior content are preserved across a rewrite — see the diary.db note below.

    A .gitignore rule alone does NOT untrack files git already has committed
    (git only reads .gitignore when deciding whether to stage *new* paths), so
    every write here also calls _untrack_gitignored_paths — see that function's
    docstring for why this is the load-bearing half of the fix.

    Patterns rationale (each earned by a real file that slipped through):
      *.db / *.db-shm / *.db-wal / *.db-journal — SQLite binary + WAL files; binary,
          never diff-able, must never be tracked (restoring from .sql is the intent).
      *?mode=* — URI-junk files from botched sqlite opens (e.g. knowledge.db?mode=ro).
      *.bak / *.bak.* / config.json.bak* — timestamped backups; large, binary, churn.
      *.backfill-snapshot-* — temporary backfill snapshots.
      *.log — log files; noise, never part of the backup.
      marketplace/ venv/ __pycache__/ *.pyc — runtime / build artifacts.
      db-backup/ — the daily binary db ladder (_write_binary_backup) dir. Measured
          2026-08-15 on a real install: 1.03 GB / 35 committed *.sql files at
          34-36 MB each, from an older dated-dump mechanism (knowledge-YYYY-MM-DD.sql,
          stopped 2026-08-08) that shared this directory with the current *.db
          producer without a matching ignore rule — a plain bug, not intended.
      claude-projects-archive/ — raw local Claude Code session transcripts. Measured
          2026-08-15: 1.85 GB / 6592 objects. Local archive; never belonged in a
          version-controlled backup (Lei, 2026-08-15).
      session-logs-archive/ — same class of local archive as claude-projects-archive/
          (Lei, 2026-08-15): a rotation of session-log snapshots kept for local
          reference, not a thing a full-history git backup should carry.
      transcript-archive/ — the compressed daily transcript archive (#4647 part 2):
          raw chat transcripts, which stay on the machine and never ride into the
          off-disk remote (#1098 item 2). Kept forever and append-only, so a git
          history of it would store every byte again for no gain.
      session_log.md — strictly append-only (verified monotonic size across history:
          8.11 MB on 2026-06-02 to 9.75 MB on 2026-08-15). Committing every version of
          an append-only file stores the same information once per commit; the single
          HEAD copy already contains everything every prior version held. Measured
          2026-08-15: 1.35 GB of logical bytes across 152 committed versions of this
          one file. It is still written to disk every turn (unchanged) and still
          staged by _commit_snapshot_sync's files_to_stage list; the check-ignore
          filter added for #731 is what makes staging-then-skipping silent rather
          than an aborted commit.

    NOT excluded: knowledge.sql (the text dump), graph_snapshot.md, config.json,
    warm-briefing.md, diary/*, history/*, *.json identity files — these ARE the
    backup. session_log.md moved out of this list 2026-08-15 (see above) — it is
    still written locally every turn, it is simply no longer version-controlled,
    because an append-only file gains nothing from version control.

    diary/diary.db negation — NOT in this canonical list, investigated 2026-08-15:
    at least one deployed .gitignore hand-adds `!diary/diary.db` (a 32K static
    derived store _commit_snapshot stages alongside the diary entries) to un-ignore
    it against the *.db rule above. That negation is NOT part of ENGRAM_GITIGNORE_PATTERNS
    and was never meant to be canonical — see the comment on that negation for why
    (a structural fix in _commit_snapshot's own staging, landed separately, makes
    the negation no longer load-bearing: gitignored files are filtered out of
    staging defensively rather than aborting the commit). Before this change, a
    refresh here was a no-op on such an install (the all-patterns-present check only
    requires the canonical lines to be present, and doesn't care what else is in the
    file) so the negation survived untouched. Adding new patterns above changes
    that: the file becomes incomplete on that install, forcing a rewrite — which,
    absent the negation-preservation this function now does, would have silently
    dropped the hand-added `!diary/diary.db` line and re-ignored that file. Preserving
    `!`-prefixed lines across a rewrite (see above) closes that gap generically rather
    than hardcoding this one filename.
    """
    gitignore_path = data_dir / ".gitignore"
    canonical = "\n".join(ENGRAM_GITIGNORE_PATTERNS) + "\n"
    try:
        existing = ""
        if gitignore_path.exists():
            existing = gitignore_path.read_text(encoding="utf-8")
            # Check if ALL required patterns are present (exact-line match)
            existing_lines = {l.strip() for l in existing.splitlines()}
            if all(p in existing_lines for p in ENGRAM_GITIGNORE_PATTERNS):
                return  # Already complete — leave it alone
        # Preserve any hand-added negation lines (e.g. `!diary/diary.db`) that
        # aren't already part of the canonical set — a wholesale overwrite would
        # otherwise silently re-ignore whatever a deployed install un-ignored by
        # hand. See the diary/diary.db note above.
        negations = [
            l.strip() for l in existing.splitlines()
            if l.strip().startswith("!") and l.strip() not in ENGRAM_GITIGNORE_PATTERNS
        ]
        content = canonical
        if negations:
            content += "\n".join(negations) + "\n"
            # Keeping every `!`-prefixed line, not just `!diary/diary.db`, is
            # deliberate (see the diary.db note above) — narrowing this filter
            # risks re-ignoring the exact file it exists to protect. The
            # tradeoff is that a stale hand-added negation would also survive
            # indefinitely and silently re-include something the canonical set
            # wants ignored, so name what's preserved rather than staying silent.
            import sys
            print(
                f"[engram] preserving {len(negations)} hand-added .gitignore "
                f"negation line(s) across a canonical-pattern refresh: {negations}",
                file=sys.stderr,
            )
        gitignore_path.write_text(content, encoding="utf-8")
        _untrack_gitignored_paths(data_dir, ENGRAM_GITIGNORE_PATTERNS)
    except OSError:
        pass  # Best-effort — if we can't write it, git init still proceeds


def _untrack_gitignored_paths(data_dir: "Path", patterns: list) -> list:
    """Remove now-gitignored paths from the git INDEX only — never the working tree.

    A .gitignore entry does not untrack files git already has committed — git
    only consults .gitignore when deciding whether to stage *new, untracked*
    paths. Without this, an existing install with db-backup/*.sql,
    claude-projects-archive/, session-logs-archive/, or session_log.md already
    committed would keep re-committing every one of them forever, despite a
    correct-looking .gitignore rule (measured 2026-08-15 on a real install: 1.85
    GB claude-projects-archive/, 1.35 GB session_log.md history, 1.03 GB
    db-backup/*.sql — see _ensure_engram_gitignore's docstring). This is the
    load-bearing half of the fix; the .gitignore entry alone only stops the bleed
    for content that hasn't been committed yet.

    Directory patterns (trailing '/') and bare filenames are handled via
    `git rm -r --cached --ignore-unmatch`. Glob patterns (*.db, *?mode=*, etc.)
    are skipped — they aren't concrete paths `git rm` can target. Most
    pre-existing canonical patterns ARE globs and get filtered out here, but
    three are not: `marketplace/`, `venv/`, `__pycache__/` are concrete
    directory patterns too, so they are passed to `git rm --cached
    --ignore-unmatch` on every rewrite alongside the new patterns — harmless
    (`--ignore-unmatch` no-ops on paths already untracked), but this function
    does NOT activate only for the new directory/filename patterns, despite an
    earlier version of this docstring claiming so.

    --cached only: files are removed from the git index, never from disk. This
    targets backup/archive directories — deleting a user's local copies would be
    destructive and unrecoverable, and is never this function's job.
    --ignore-unmatch: a path that was never tracked (or was already untracked by
    a prior call) is a silent no-op, not an error. This is what makes repeat
    calls idempotent.

    Deliberately does NOT go through the shared `_git()` helper: `_git()` hardcodes
    `cwd=DATA_DIR` (the module-global), so it would silently ignore this function's
    own `data_dir` argument and operate on whatever repo the global happens to point
    at instead — a real bug, caught in review, where a caller passing a non-global
    `data_dir` (e.g. tests pointing at a tmp repo) would have git commands run
    against the WRONG repository while reporting success. Every subprocess call
    below binds `cwd=data_dir` explicitly instead, the same way
    `_maybe_run_daily_git_gc` does.

    Best-effort, matching the surrounding `except OSError: pass` discipline —
    git init must still proceed if this fails for any reason. A path whose `git
    rm` fails unexpectedly (index lock, permissions, corruption) is skipped
    rather than aborting the whole call, but — unlike a plain silent `continue`
    — is reported on stderr so a persistent failure is visible instead of
    silently never untracking anything. Returns the list of paths actually
    removed from the index (empty if none were tracked, the directory isn't a
    git repo yet, or git is unavailable) and prints a one-line stderr summary
    when the list is non-empty, so the effect is visible rather than silent.
    """
    removed: list = []
    try:
        if not (data_dir / ".git").exists():
            return removed  # not a git repo yet (or a bare/non-standard layout) — nothing to untrack
        # Concrete path patterns only — a glob like *.db or *?mode=* isn't a
        # literal path `git rm -- <path>` can target.
        # A leading slash anchors a .gitignore pattern to the root; in a pathspec it would
        # mean the file system's root, which git refuses. So it is stripped too.
        concrete = [p.strip("/") for p in patterns if "*" not in p and "?" not in p]
        import sys
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"  # never prompt for credentials/input
        for path in concrete:
            # Ask git structurally what's tracked under this pathspec BEFORE
            # removing it, rather than hand-parsing `git rm`'s porcelain stdout
            # afterward. That parse (previously `startswith("rm '") and
            # endswith("'")`) depends on `git rm` never emitting anything the
            # shape doesn't expect — which is not guaranteed across git
            # versions/platforms, and demonstrably breaks even on THIS git
            # version for a path containing a literal newline (its own
            # `.splitlines()` step cuts the single-path message into two
            # lines, neither of which matches, silently dropping the count).
            # `-z` NUL-terminates entries, which is correct for any filename
            # regardless of git's message-formatting choices.
            try:
                ls_result = subprocess.run(
                    [GIT_EXE, "ls-files", "--cached", "-z", "--", path],
                    cwd=data_dir,
                    capture_output=True,
                    text=True,
                    timeout=GIT_TIMEOUT,
                    env=env,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                print(
                    f"[engram] git ls-files failed for {path!r} while untracking "
                    f"gitignored paths from {data_dir}: {e}",
                    file=sys.stderr,
                )
                continue
            tracked_before = (
                [p for p in ls_result.stdout.split("\0") if p]
                if ls_result.returncode == 0 else []
            )

            try:
                rm_result = subprocess.run(
                    [GIT_EXE, "rm", "-r", "--cached", "--ignore-unmatch", "--", path],
                    cwd=data_dir,
                    capture_output=True,
                    text=True,
                    timeout=GIT_TIMEOUT,
                    env=env,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                print(
                    f"[engram] git rm failed for {path!r} while untracking "
                    f"gitignored paths from {data_dir}: {e}",
                    file=sys.stderr,
                )
                continue
            if rm_result.returncode != 0:
                # Loud, not silent: a persistently locked index (or permissions,
                # corruption) would otherwise fail every run forever, invisibly.
                # Still best-effort — one failed path must not block the rest.
                print(
                    f"[engram] git rm --cached exited {rm_result.returncode} for "
                    f"{path!r} in {data_dir}: {(rm_result.stderr or '')[:300]}",
                    file=sys.stderr,
                )
                continue
            removed.extend(tracked_before)
        if removed:
            preview = removed[:5]
            more = f" (+{len(removed) - 5} more)" if len(removed) > 5 else ""
            print(
                f"[engram] untracked {len(removed)} gitignored path(s) from the git "
                f"index (files kept on disk): {preview}{more}",
                file=sys.stderr,
            )
    except OSError:
        pass  # best-effort — git init still proceeds
    return removed


def default_config_dict() -> dict:
    """The one default ``config.json`` a NEW seat gets.  Shared by ``_ensure_data_dir`` and the
    human-invoked new-seat command (tools/write-default-config.py) so the two writers cannot drift
    (#4705 C6).  The sandbox's own minimal literal (engram_sandbox) is the deliberate exception."""
    return {
        # Schema v2 (2026-05-05): adds cadence block. Migration from
        # v1 → v2 is in tools/migration/migrate_config_v2.py for existing installs.
        "schema_version": 2,
        # Empty by default — users set their own trusted sources via the
        # config tab (#1228); source-based confidence calibration is
        # future-work (#1230).
        "trust_pool": [],
        "confidence_map": CONFIDENCE_MAP,
        "predictive_confidence_cap": PREDICTIVE_CONFIDENCE_CAP,
        "chain_decay": 0.95,
        "corroboration_decay": 0.98,
        "resolution_confidence_threshold": DEFAULT_RESOLUTION_THRESHOLD,
        "memory": {
            "decay_base": 1.014,
            "current_turn": 0,
            "tier2_max_nodes": DEFAULT_TIER2_MAX_NODES,
        },
        "embedding": {
            "model": DEFAULT_EMBEDDING_MODEL,
            "enabled": True,
        },
        "cadence": {
            # Drowsiness meter + in-session auto-sleep scheduler tunables.
            # drowsiness_caution_pct / drowsiness_urgent_pct trigger
            # context_tracker warnings as the session fills.
            # auto_sleep_enabled / auto_sleep_time are consumed by the
            # SessionStart hook to register a nightly in-session CronCreate
            # that fires /engram-sleep at the configured time.
            # Changes take effect next session (restart_required).
            "drowsiness_caution_pct": 80,
            "drowsiness_urgent_pct": 90,
            "auto_sleep_enabled": False,
            "auto_sleep_time": "03:00",
        },
        # Standpoint v3 null=self (D1 §2): the install's OWN training lineage
        # (provider:family, e.g. "anthropic:opus"). Read by _self_lineage()
        # so an unmarked observation counts as the filer's own lineage, which
        # is what makes the standpoint/F-S advisory fire on own-unmarked
        # derivations. Default "" = feature ships DARK (safe degradation —
        # gate stays closed, same as pre-feature); the first-session skill
        # prompts the user to set it. NOT auto-detected — the agent declares it.
        "self_lineage": "",
        # Fairy delegation policies — consumed by SessionStart hook per-decision.
        # Three modes per policy: "explicit", "auto", "always".
        # "auto" uses the named judgement skill; "explicit" only spawns on
        # direct user request; "always" unconditionally delegates to fairy.
        # Changes take effect immediately (read per-decision, restart_required=False).
        "coder_fairy_policy": "auto",
        "reviewer_fairy_policy": "auto",
    }


def _bootstrap_mode() -> bool:
    """True when the DB guards are bypassed: ENGRAM_BOOTSTRAP=1 (bootstrap.py, first-session re-run)
    or ENGRAM_NO_DB_GUARDS=1 (test mode).  The one definition ``_get_db`` and the config write rule share."""
    return (
        os.environ.get("ENGRAM_BOOTSTRAP") == "1"
        or os.environ.get("ENGRAM_NO_DB_GUARDS") == "1"
    )


def _may_write_default_config() -> bool:
    """#4705: the default config is written ONLY when knowledge.db does not exist (a new seat) or in
    bootstrap mode.  With a database present and config.json lost, writing a plausible default would
    blank ``self_lineage`` (the model-family gate goes dormant, silently) and restart the turn counter."""
    return _bootstrap_mode() or not DB_PATH.exists()


def _ensure_data_dir():
    """Create data directory and config file if needed. Git is handled separately.

    The default config is written only under ``_may_write_default_config`` (#4705); a lost config.json
    beside an existing knowledge.db is refused by ``_get_db``, never regenerated here."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists() and _may_write_default_config():
        _config_io.write_config_json(CONFIG_PATH, default_config_dict())


VALID_SOURCE_TYPES = {"document", "conversation", "file", "web_page"}


def _infer_source_type(url: str) -> str:
    """Infer source_type from a URL/path pattern.

    Returns one of VALID_SOURCE_TYPES. Conservative defaults: anything that
    can't be confidently classified is "document". The classifier is rule-based
    and idempotent — same URL always yields the same answer.
    """
    if not url:
        return "document"
    url_lower = url.lower()
    if url_lower.startswith("file://"):
        # Long-running session/chat logs are JSONL under a Claude project dir
        if ".jsonl" in url_lower or "/.claude/projects/" in url_lower:
            return "conversation"
        return "file"
    if url_lower.startswith("http://") or url_lower.startswith("https://"):
        return "web_page"
    # Legacy synthetic schemes (now blocked, but historical evidence may exist)
    if url_lower.startswith("conversation://"):
        return "conversation"
    return "document"


def _backfill_source_type(conn: sqlite3.Connection) -> int:
    """One-time pass: classify any evidence rows with NULL source_type.

    Idempotent — only touches rows where source_type IS NULL. Returns the
    number of rows updated. Uses _infer_source_type for the classification
    rule, so the migration is fully reproducible from URL patterns.
    """
    rows = conn.execute(
        "SELECT id, source_url FROM nodes "
        "WHERE type = 'evidence' AND source_type IS NULL"
    ).fetchall()
    if not rows:
        return 0
    updated = 0
    for r in rows:
        st = _infer_source_type(r["source_url"] or "")
        conn.execute(
            "UPDATE nodes SET source_type = ? WHERE id = ?",
            (st, r["id"]),
        )
        updated += 1
    conn.commit()
    return updated


def _backfill_vec_nodes(conn: sqlite3.Connection) -> int:
    """One-time pass: populate vec_nodes from existing nodes.embedding.

    Idempotent — only inserts (node_id, embedding) pairs not already present
    in vec_nodes. Runs at _get_db() time right after vec_nodes is created,
    so a DB that predates the sqlite-vec migration is backfilled on first
    open after install. Returns number of rows inserted.

    Skipped silently if the extension failed to load.
    """
    if not _VEC_BACKEND_AVAILABLE or _sqlite_vec is None:
        return 0
    try:
        existing = {r[0] for r in conn.execute("SELECT node_id FROM vec_nodes").fetchall()}
    except sqlite3.OperationalError:
        return 0
    rows = conn.execute(
        "SELECT id, embedding FROM nodes WHERE embedding IS NOT NULL"
    ).fetchall()
    inserted = 0
    for r in rows:
        if r["id"] in existing:
            continue
        try:
            vec = json.loads(r["embedding"])
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(vec, list) or len(vec) != 384:
            continue  # wrong dim — embedding from a different model, skip
        try:
            conn.execute(
                "INSERT INTO vec_nodes(node_id, embedding) VALUES (?, ?)",
                (r["id"], _sqlite_vec.serialize_float32(vec)),
            )
            inserted += 1
        except sqlite3.OperationalError:
            continue
    if inserted:
        conn.commit()
    return inserted


# ONE source for "this node is live" (#3586): current and not retracted. Every
# resolution-state query (best resolver, reconciler, resolve self-heal) goes
# through this template, formatted with the table alias, so the notion cannot
# drift between them. tests/test_supersede_resolution_recompute_3586.py pins it.
_LIVE_NODE_PREDICATE = "{a}.is_current = 1 AND {a}.status != 'retracted'"


def _is_live_node(conn: sqlite3.Connection, node_id) -> bool:
    """True iff node_id names a live node (see _LIVE_NODE_PREDICATE)."""
    if node_id is None:
        return False
    return conn.execute(
        "SELECT 1 FROM nodes n WHERE n.id = ? AND "
        + _LIVE_NODE_PREDICATE.format(a="n"),
        (node_id,),
    ).fetchone() is not None


# ONE source for "this edge counts for acyclicity" (#3542, Lei 2026-10-21): the
# DAG requirement ranges over CURRENT nodes and CURRENT edges only; a non-current
# node and its edges are provenance, not live structure. An edge counts iff BOTH
# RAW endpoints are live (``_LIVE_NODE_PREDICATE`` on source and target; retracted
# is already non-current). NO resolution through supersede chains when judging a
# cycle. Format with the aliases of the source and target node rows, e.g.
# ``_CURRENT_EDGE_PREDICATE.format(s="s", t="t")`` over ``edges e JOIN nodes s ON
# s.id = e.source_id JOIN nodes t ON t.id = e.target_id``.
#
# This predicate is applied in ONE place, ``dag_edge_set`` (next to
# EDGE_CLASSIFICATIONS above), and every reader of DAG / cascade edges calls that
# function instead of restating the filter; tests/test_edge_liveness_ssot_3542.py
# sweeps ``src/engram`` and fails on a second definition or a raw DAG-edge read
# outside its reviewed allowlist.
_CURRENT_EDGE_PREDICATE = (
    "(" + _LIVE_NODE_PREDICATE.format(a="{s}") + ") AND ("
    + _LIVE_NODE_PREDICATE.format(a="{t}") + ")"
)


def _edge_is_current(conn: sqlite3.Connection, source_id, target_id) -> bool:
    """True iff both raw endpoints of an edge are live (``_CURRENT_EDGE_PREDICATE``)."""
    return _is_live_node(conn, source_id) and _is_live_node(conn, target_id)


# ---------------------------------------------------------------------------
# The resolution rule (#1824, #5562): ONE function decides a target's status and
# resolved_by. `_recompute_resolution_target` below is the only code that does;
# `_resolve_impl`, retract, supersede, the start-up reconciler and
# `_backfill_resolved_by` all go through it.
#
# What an edge carries (edges.metadata of a `resolves` edge, merged key by key,
# never overwritten; other writers use the column too):
#   question                 coverage: "full" | "partial"; stated_at
#   conjecture, prediction   outcome: the prediction_outcome of the call; stated_at
#   contradiction, goal_tension  nothing (confidence rule, as before)
# ---------------------------------------------------------------------------

COVERAGE_VALUES = ("full", "partial")
PREDICTION_OUTCOMES = frozenset({"confirmed", "partially_confirmed", "refuted", "partially_refuted"})
CONJECTURE_OUTCOMES = frozenset({"supported", "refuted", "inconclusive"})
_OUTCOMES_BY_TYPE = {"prediction": PREDICTION_OUTCOMES, "conjecture": CONJECTURE_OUTCOMES}


def _instant(value):
    """A time stamp as an aware UTC-comparable datetime, or None when it is not one.

    Stamps in the store differ in form (``Z`` or ``+00:00``, with or without
    fractions), so two of them are compared as instants, never as text. A
    stamp with no zone is read as UTC (``_now`` always writes one)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _edge_metadata_for_write(raw) -> "tuple[dict, Optional[str]]":
    """An edge's metadata text as a dict to merge into, or a refusal text.

    None or an empty string is no metadata ({}); a JSON object is returned as
    parsed; anything else (invalid JSON, or JSON that is not an object) is
    refused: the caller writes NOTHING and names the error. Never overwritten,
    so a key another writer put there survives the merge."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}, None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            parsed = None
        else:
            if isinstance(parsed, dict):
                return parsed, None
    return {}, ("the stored edge metadata is not a JSON object (type "
                f"{type(raw).__name__}, length {len(raw) if hasattr(raw, '__len__') else 0}); nothing was written "
                "so that no key another writer stored is lost. Repair that edge's metadata first")


def _live_resolver_edges(conn: sqlite3.Connection, target_id: str) -> list:
    """The `resolves` edges into target_id whose source is LIVE, oldest edge first.

    Each is a dict: edge_id, resolver (source id), confidence (None kept as
    None), created_at, meta (the metadata object, {} when absent or not an
    object: reading is lenient, only a WRITE refuses), unreadable (True when
    there is metadata and it is not a JSON object, by the check a write uses)."""
    rows = conn.execute(
        "SELECT e.id AS edge_id, e.source_id, e.created_at, e.metadata, n.confidence "
        "FROM edges e JOIN nodes n ON e.source_id = n.id "
        "WHERE e.target_id = ? AND e.relation = 'resolves' AND "
        + _LIVE_NODE_PREDICATE.format(a="n") + " ORDER BY e.id",
        (target_id,),
    ).fetchall()
    return [{"edge_id": r["edge_id"], "resolver": r["source_id"], "confidence": r["confidence"],
             "created_at": r["created_at"], "meta": _metadata_dict(r["metadata"]),
             "unreadable": _edge_metadata_for_write(r["metadata"])[1] is not None} for r in rows]


def _resolved_history_row(conn: sqlite3.Connection, target_id: str, resolver_id: str):
    """The latest `resolved` edit_history row of this (target, resolver) pair, as
    (timestamp, details dict), or None.

    A row belongs to the pair when its ``resolving_node_id`` (rows written since
    #1824) or, in a row without one, its ``resolved_by`` names the resolver. For
    the categorical kinds ``resolved_by`` of an old row IS the resolver of the
    call; for a question it is the winner, so this is never used to find the
    caller of a question. A row the history backfill made (``backfilled``: its
    `status` is the target's status at that day, not this call's outcome) is not
    a record of the call and is skipped."""
    best = None
    for r in conn.execute(
            "SELECT id, timestamp, details FROM edit_history WHERE node_id = ? AND action = 'resolved' "
            "ORDER BY id", (target_id,)):
        try:
            d = json.loads(r["details"] or "{}")
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(d, dict) or d.get("backfilled"):
            continue
        if (d.get("resolving_node_id") or d.get("resolved_by")) != resolver_id:
            continue
        best = (r["timestamp"], d)
    return best


def _known_word(value, words):
    """`value` when it is a string in `words`, else None. For a value read from stored JSON, which can be of any
    type: a list or an object is not hashable, so a bare `value in words` would raise on it."""
    return value if isinstance(value, str) and value in words else None


def _edge_coverage(edge: dict):
    """The coverage a question's resolver edge (one of `_live_resolver_edges`) states: 'full' when it has no such key
    (an edge from before #1824), the stored word when it is a known one, None for a damaged value (null, a number,
    another word) and for metadata that cannot be read at all. None is NOT full: damage may leave a question open,
    which costs a second look; it may not close one, which nobody sees."""
    if edge["unreadable"]:
        return None
    return _known_word(edge["meta"].get("coverage", "full"), COVERAGE_VALUES)


def _edge_outcome_and_time(conn, target_type: str, target_id: str, edge: dict):
    """(outcome or None, instant) of one resolver edge of a conjecture or prediction.

    Outcome: metadata ``outcome``, else the ``resolution_status`` of the edge's own
    `resolved` history row; a value outside the kind's outcome set counts as
    unknown. Time: metadata ``stated_at``, else the time of that history row,
    else the edge's ``created_at``; as instants."""
    valid = _OUTCOMES_BY_TYPE[target_type]
    hist = None
    outcome = _known_word(edge["meta"].get("outcome"), valid)
    stated = _instant(edge["meta"].get("stated_at"))
    if outcome is None or stated is None:
        hist = _resolved_history_row(conn, target_id, edge["resolver"])
    if outcome is None and hist is not None:
        outcome = _known_word(hist[1].get("outcome", hist[1].get("resolution_status")), valid)
    when = stated
    if when is None and hist is not None:
        when = _instant(hist[0])
    if when is None:
        when = _instant(edge["created_at"])
    return outcome, (when or _EPOCH)


def _decide_resolution(conn: sqlite3.Connection, target: dict, threshold: float) -> dict:
    """What a CURRENT target's status and resolved_by must be, from its LIVE
    resolvers. Pure read; `_recompute_resolution_target` writes the answer.

    Over the live resolvers (``_LIVE_NODE_PREDICATE``):
      - none                      -> status 'open', pointer None
      - question                  -> an edge is FULL when its coverage is 'full' or
                                     missing; a damaged one is not (`_edge_coverage`). 'resolved' iff a full one has confidence
                                     (None counts as 0.0) >= threshold, else
                                     'partially_resolved'. Pointer: a full edge at or above
                                     the threshold first, then any full edge, then
                                     confidence; the same on all of these: the edge wired
                                     FIRST (lowest edge id), so the order never depends on
                                     the row order.
      - conjecture, prediction    -> the LATEST edge decides status and pointer together
                                     (time: see `_edge_outcome_and_time`; the same instant:
                                     the higher edge id). A latest edge with no known outcome
                                     keeps the status and leaves the pointer empty
                                     (``unknown_outcome_resolver`` names it).
      - contradiction, goal_tension (and any other type) -> as before: the
                                     highest-confidence resolver (None counts as 0.0), status
                                     by the threshold.
    Returns {status, resolved_by, unknown_outcome_resolver, edge_id}."""
    edges = _live_resolver_edges(conn, target["id"])
    ttype = target["type"]
    out = {"status": target["status"], "resolved_by": None,
           "unknown_outcome_resolver": None, "edge_id": None}
    if not edges:
        out["status"] = "open"
        return out
    if ttype in _OUTCOMES_BY_TYPE:
        best = None
        for e in edges:
            outcome, when = _edge_outcome_and_time(conn, ttype, target["id"], e)
            key = (when, e["edge_id"])
            if best is None or key > best[0]:
                best = (key, e, outcome)
        _, e, outcome = best
        out["edge_id"] = e["edge_id"]
        if outcome is None:
            out["unknown_outcome_resolver"] = e["resolver"]
        else:
            out["status"], out["resolved_by"] = outcome, e["resolver"]
        return out
    if ttype == "question":
        def conf(e):
            return e["confidence"] if e["confidence"] is not None else 0.0

        def is_full(e):
            return _edge_coverage(e) == "full"

        def key(e):
            return (is_full(e) and conf(e) >= threshold, is_full(e), conf(e), -e["edge_id"])
        best = max(edges, key=key)
        out["status"] = ("resolved" if any(is_full(e) and conf(e) >= threshold for e in edges)
                         else "partially_resolved")
    else:
        def conf(e):
            return e["confidence"] if e["confidence"] is not None else 0.0
        best = max(edges, key=lambda e: (conf(e), -e["edge_id"]))
        out["status"] = "resolved" if conf(best) >= threshold else "partially_resolved"
    out["resolved_by"], out["edge_id"] = best["resolver"], best["edge_id"]
    return out


def _backfill_resolved_by(conn: sqlite3.Connection) -> int:
    """Start-up pass: fill resolved_by for resolved nodes that are missing it.

    Targets nodes with resolved_by IS NULL and a resolution status (the
    pre-#759 state). A node with no live resolver is left alone (it is another
    defect's, as before). Every other node goes through
    ``_recompute_resolution_target``, the one rule, so this pass has no pointer
    arithmetic of its own: it fills a pointer the rule names, and leaves empty
    one the rule leaves empty (a conjecture or prediction whose latest live
    resolver has no known outcome, #5562: filling that by confidence would undo
    the rule at the next start).

    Returns the count of nodes changed. Commits only if it changed something.
    """
    RESOLVED_STATUSES = ("resolved", "partially_resolved", "confirmed",
                         "partially_confirmed", "refuted", "partially_refuted",
                         "supported", "inconclusive")
    placeholders = ",".join("?" * len(RESOLVED_STATUSES))
    rows = conn.execute(
        f"SELECT id FROM nodes "
        f"WHERE resolved_by IS NULL AND status IN ({placeholders})",
        RESOLVED_STATUSES,
    ).fetchall()
    if not rows:
        return 0
    threshold = _config_io.read_config_json(CONFIG_PATH).get(
        "resolution_confidence_threshold", DEFAULT_RESOLUTION_THRESHOLD)
    updated = 0
    for r in rows:
        node_id = r["id"]
        if not _live_resolver_edges(conn, node_id):
            continue  # no qualifying resolver in edges: skip
        res = _recompute_resolution_target(
            conn, node_id, threshold, cause="backfill_resolved_by")
        if res["action"] != "unchanged":
            updated += 1
    if updated:
        conn.commit()
    return updated


_SUCCESSOR_WALK_CAP = 50


def _stale_resolver_successors(conn: sqlite3.Connection, target_id: str) -> list:
    """For each NON-live resolver with a `resolves` edge into target_id, the
    head of its superseded_by chain when that head is current (#3586).

    Surfaced so a re-wire is one look instead of a hunt; never acted on (no
    resolves edge is carried: whether the successor answers the target is a
    judgement). Stops on a cycle, a dead end (no superseded_by) or after
    _SUCCESSOR_WALK_CAP hops; those resolvers contribute nothing.
    """
    stale = conn.execute(
        "SELECT DISTINCT e.source_id FROM edges e JOIN nodes n ON e.source_id = n.id "
        "WHERE e.target_id = ? AND e.relation = 'resolves' AND NOT ("
        + _LIVE_NODE_PREDICATE.format(a="n") + ") ORDER BY e.source_id",
        (target_id,),
    ).fetchall()
    heads: list = []
    for r in stale:
        seen = {r["source_id"]}
        cur = r["source_id"]
        for _ in range(_SUCCESSOR_WALK_CAP):
            row = conn.execute(
                "SELECT superseded_by, is_current FROM nodes WHERE id = ?", (cur,)
            ).fetchone()
            if row is None:
                break
            if row["is_current"] and cur != r["source_id"]:
                if cur not in heads:
                    heads.append(cur)
                break
            nxt = row["superseded_by"]
            if not nxt or nxt in seen:
                break
            seen.add(nxt)
            cur = nxt
    return heads


def _recompute_resolution_target(conn: sqlite3.Connection, target_id: str,
                                 threshold: float, cause: str = "",
                                 log: bool = True) -> dict:
    """Recompute ONE target's resolution state from its LIVE resolvers (#3586,
    #1824, #5562).

    The single source of truth for "what is this target's status and
    resolved_by right now"; nothing else decides either. The rule itself, per
    kind of target, is `_decide_resolution` (read its docstring). Used by
    engram_resolve, retract, supersede, the start-up reconciler and
    `_backfill_resolved_by`.

      - target not current               -> writes nothing ("unchanged")
      - state already as the rule says   -> writes nothing ("unchanged")
      - no live resolver                 -> "reopened" (status 'open', resolved_by NULL)
      - otherwise                        -> "repointed" (status and/or pointer moved)

    ``needs_tightening`` is set only when the STATUS really changes and the
    target already carries a recall_summary (#1777); a pointer-only move leaves
    the summary valid.

    Does NOT commit; the caller owns the transaction. Logs one
    ``resolution_recomputed`` edit_history row (before/after status and
    resolved_by, ``cause``, ``stale_resolver_successors`` and, when the latest
    resolver of a conjecture or prediction has no known outcome,
    ``unknown_outcome_resolver``) when it changes anything; ``log=False`` is for
    the one caller (engram_resolve) that writes its own, richer row.

    The result carries ``unknown_outcome_resolver`` (None unless a conjecture or
    prediction's latest live resolver has no outcome in its edge metadata or its
    `resolved` history row: the status is kept and the pointer left empty).
    """
    row = conn.execute(
        "SELECT id, type, claim, status, resolved_by, is_current, recall_summary "
        "FROM nodes WHERE id = ?",
        (target_id,),
    ).fetchone()
    if row is None:
        return {"id": target_id, "type": "unknown", "claim": "",
                "action": "unchanged", "before_status": None,
                "after_status": None, "before_resolved_by": None,
                "after_resolved_by": None, "stale_resolver_successors": [],
                "unknown_outcome_resolver": None}
    before_status = row["status"]
    before_rb = row["resolved_by"]
    after_status, after_rb = before_status, before_rb
    unknown = None
    if row["is_current"]:
        decided = _decide_resolution(
            conn, {"id": target_id, "type": row["type"], "status": before_status}, threshold)
        after_status, after_rb = decided["status"], decided["resolved_by"]
        unknown = decided["unknown_outcome_resolver"]
    successors: list = []
    if (after_status, after_rb) == (before_status, before_rb):
        action = "unchanged"
    else:
        successors = _stale_resolver_successors(conn, target_id)
        action = "reopened" if (after_status == "open" and after_rb is None) else "repointed"
        # #1777: a recall_summary written for the old status is now stale, so
        # flag it for the batch-summary fairy. Only on a STATUS change; a
        # pointer-only move leaves the summary valid. A target with no summary
        # is left as it was (summary_missing tracks it).
        if after_status != before_status and row["recall_summary"]:
            conn.execute(
                "UPDATE nodes SET status = ?, resolved_by = ?, needs_tightening = 1 "
                "WHERE id = ?", (after_status, after_rb, target_id))
        else:
            conn.execute(
                "UPDATE nodes SET status = ?, resolved_by = ? WHERE id = ?",
                (after_status, after_rb, target_id))
        if log:
            details = {
                "before_status": before_status, "after_status": after_status,
                "before_resolved_by": before_rb, "after_resolved_by": after_rb,
                "cause": cause,
                "stale_resolver_successors": successors,
            }
            if unknown:
                details["unknown_outcome_resolver"] = unknown
            _log_edit(conn, "resolution_recomputed", target_id, row["type"], details)
    return {"id": target_id, "type": row["type"], "claim": row["claim"],
            "action": action, "before_status": before_status,
            "after_status": after_status, "before_resolved_by": before_rb,
            "after_resolved_by": after_rb,
            "stale_resolver_successors": successors,
            "unknown_outcome_resolver": unknown}


def _resolution_turned(res: dict) -> "Optional[dict]":
    """The reply fields for a recompute that TURNED a stored verdict or status
    around (#5562 revision 2), or None when it did not.

    Turned: the status changed and the target is still answered (a reopen is
    reported by its own fields). A pointer-only move turns nothing."""
    if (res.get("action") == "unchanged" or res["before_status"] == res["after_status"]
            or res["after_status"] == "open"):
        return None
    return {"target_id": res["id"], "target_type": res["type"],
            "status_before": res["before_status"], "status_after": res["after_status"],
            "decided_by": res["after_resolved_by"]}


def _resolver_edge_verdict(conn: sqlite3.Connection, target_id: str, resolver_id: str) -> dict:
    """What the `resolves` edge resolver_id -> target_id says: {"coverage": ...} for a
    question (None when the edge has none), {"outcome": ...} for a conjecture or
    prediction (metadata, else its history row; None when unknown). {} otherwise.
    Read-only; used to word the exact engram_resolve call a reply suggests."""
    t = conn.execute("SELECT type FROM nodes WHERE id = ?", (target_id,)).fetchone()
    e = conn.execute("SELECT id, created_at, metadata FROM edges WHERE source_id = ? AND target_id = ? "
                     "AND relation = 'resolves'", (resolver_id, target_id)).fetchone()
    if t is None or e is None:
        return {}
    edge = {"edge_id": e["id"], "resolver": resolver_id, "created_at": e["created_at"],
            "meta": _metadata_dict(e["metadata"])}
    if t["type"] == "question":
        return {"coverage": _known_word(edge["meta"].get("coverage"), COVERAGE_VALUES)}
    if t["type"] in _OUTCOMES_BY_TYPE:
        return {"outcome": _edge_outcome_and_time(conn, t["type"], target_id, edge)[0]}
    return {}


def _reconcile_resolution_targets(conn: sqlite3.Connection) -> list:
    """Startup pass (#3586): recompute every current target whose resolution
    state names no live resolver. Idempotent; returns the helper results that
    changed something. Commits only if it changed something.

    Candidates (current targets only):
      (a) resolved_by is non-NULL and does not name a live node;
      (b) status resolved / partially_resolved, a non-categorical resolvable
          type, at least one `resolves` edge (from any node: a target that
          never had one is a different defect, not #3586's) and no live
          resolver (covers resolved_by NULL);
      (c) categorical with a non-live resolved_by (subsumed by (a)).
    """
    live = ("SELECT 1 FROM edges e JOIN nodes n ON e.source_id = n.id "
            "WHERE e.target_id = t.id AND e.relation = 'resolves' AND "
            + _LIVE_NODE_PREDICATE.format(a="n"))
    any_edge = ("SELECT 1 FROM edges e WHERE e.target_id = t.id "
                "AND e.relation = 'resolves'")
    live_pointer = ("SELECT 1 FROM nodes r WHERE r.id = t.resolved_by AND "
                    + _LIVE_NODE_PREDICATE.format(a="r"))
    rows = conn.execute(
        f"""SELECT t.id FROM nodes t
            WHERE t.is_current = 1 AND (
              (t.resolved_by IS NOT NULL AND NOT EXISTS ({live_pointer}))
              OR
              (t.status IN ('resolved', 'partially_resolved')
               AND t.type IN ('question', 'contradiction', 'goal_tension')
               AND EXISTS ({any_edge}) AND NOT EXISTS ({live}))
            )
            ORDER BY t.id""",
    ).fetchall()
    if not rows:
        return []
    config = _config_io.read_config_json(CONFIG_PATH)
    threshold = config.get("resolution_confidence_threshold", DEFAULT_RESOLUTION_THRESHOLD)
    changed = []
    for r in rows:
        res = _recompute_resolution_target(
            conn, r["id"], threshold, cause="startup_reconcile")
        if res["action"] != "unchanged":
            changed.append(res)
    if changed:
        conn.commit()
    return changed


def _load_vec_extension(conn: sqlite3.Connection) -> bool:
    """Load the sqlite-vec extension on a connection. Returns True on success.

    Must be called per-connection — extensions are not shared across SQLite
    connections. Flips the module-level _VEC_BACKEND_AVAILABLE flag to False
    on any failure so subsequent connections skip the attempt, and says why on
    stderr once per process (#3142).
    """
    global _VEC_BACKEND_AVAILABLE
    if not _VEC_BACKEND_AVAILABLE or _sqlite_vec is None:
        return False
    status, reason = _vec_probe.load_vec(conn, _sqlite_vec)
    if status == _vec_probe.STATUS_OK:
        return True
    _VEC_BACKEND_AVAILABLE = False
    _announce_vec_off(reason)
    return False


def _assert_sqlite_version(conn: sqlite3.Connection):
    """Assert that SQLite version is >= 3.35 for UPDATE...RETURNING support."""
    version_str = conn.execute("SELECT sqlite_version()").fetchone()[0]
    parts = tuple(int(x) for x in version_str.split(".")[:2])
    if parts < (3, 35):
        raise RuntimeError(
            f"SQLite {version_str} is too old; need >= 3.35 for UPDATE...RETURNING. "
        )


def _db_missing_message() -> str:
    """Actionable error message when the DB file is missing.

    Surfaced via _get_db() raising on the first tool call when no DB exists at
    DATA_DIR/knowledge.db. The plugin packaging has no installer-script step,
    so this is the user's signal that engram-first-session needs to bootstrap.
    """
    engram_home_env = str(DATA_DIR)  # the resolved home (display only; no raw env read, #3863 step 2)
    return (
        f"ENGRAM cannot start: knowledge.db not found at {DB_PATH}\n\n"
        "This usually means one of:\n"
        "  - Fresh install — run the engram-first-session skill to bootstrap\n"
        "    (your agent will walk you through it in the next conversation).\n"
        "  - ENGRAM_HOME is pointing at the wrong directory — check the env var\n"
        f"    (current ENGRAM_HOME: {engram_home_env}).\n"
        "  - You moved your install — symlink ~/.engram ($ENGRAM_HOME) to your data directory.\n\n"
        "If you intend to start fresh in a non-standard location, set ENGRAM_HOME\n"
        "explicitly and re-run the engram-first-session skill."
    )


# Placeholders, never a ready-to-run path (#4705 R2-4c; same reason C10 rejects a pre-filled cp -p).
_MV_TEMPLATE = "mv <path to knowledge.db> <path to knowledge.db>.moved-aside.<UTC stamp>"


def _seed_missing_message() -> str:
    """Actionable error message when the DB exists but has no seed nodes.

    Raised when SELECT COUNT(*) FROM nodes WHERE type='axiom' returns 0 —
    implies bootstrap.py never completed against this DB (either it crashed
    mid-run or the user manually created an empty knowledge.db).
    """
    return (
        f"ENGRAM cannot start: knowledge.db exists at {DB_PATH} but has no seed nodes.\n"
        "This usually means a bootstrap was started but never completed.\n\n"
        "Stop and tell the user. The user decides what happens next. They can have you complete the "
        "bootstrap through the engram-first-session skill. Only if the user decides this seat is new, "
        "move the file aside under a dated name (never remove it), then run first-session for a clean "
        "retry:\n"
        f"  {_MV_TEMPLATE}"
    )


_PACK_SENTENCE = (
    "Note: if this is a knowledge pack, its config.json is missing too; restore it from backup."
)


def _db_damaged_message(reason: str) -> str:
    """#4705 C3b: knowledge.db exists but is not a readable ENGRAM database, and config.json is absent."""
    return (
        f"ENGRAM cannot start: knowledge.db exists at {DB_PATH} but is not a readable ENGRAM database "
        f"({reason}), and config.json is absent. Nothing was written.\n\n"
        "Stop and tell the user. The user decides what happens next. They can have knowledge.db restored "
        "from a backup or snapshot. Only if the user decides this seat is genuinely new, move the file "
        "aside under a dated name (never remove it), then run the engram-first-session skill:\n"
        f"  {_MV_TEMPLATE}"
    )


_BUSY_SENTENCE = (
    "The database could not be read just now because another process (for example a running "
    "ENGRAM server) holds it; stop that process and retry first, which costs nothing, before "
    "restoring anything."
)


_ACCESS_SENTENCE = (
    "The database could not be opened read-only just now. That usually means the ENGRAM "
    "directory or the database file is read-only, full or owned by another user. Nothing "
    "about the database itself is known yet; fix that access and retry before restoring "
    "anything."
)

_GENERIC_SENTENCE = (
    "The database could not be read just now. Nothing about the database itself is known "
    "yet. Check that the ENGRAM directory and the database file are readable by this "
    "user, then retry; if it keeps happening, report this line."
)


def _is_busy_or_locked(exc: sqlite3.Error) -> bool:
    """#4705: True for an OperationalError whose SQLite error is BUSY or LOCKED (primary code, extended
    bits masked).  The error code is used where the interpreter has it (3.11+); the message text only
    where it does not."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _is_positive_damage(exc: sqlite3.Error) -> bool:
    """#4705 R5: True only for positive evidence the file is not a healthy SQLite database: primary code
    NOTADB or CORRUPT.  Without sqlite_errorcode (before 3.11) only the two message texts count."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT)
    text = str(exc).lower()
    return "file is not a database" in text or "malformed" in text


def _is_access_failure(exc: sqlite3.Error) -> bool:
    """#4705 R5: True for an error that says the probe could not get at the file (read-only, cannot open,
    permission, auth, I/O, disk full), which is a fact about access, not about the graph.  Needs
    sqlite_errorcode (3.11+); without it the error falls to the generic sentence."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return False
    return (code & 0xFF) in (
        sqlite3.SQLITE_READONLY,  # 8
        sqlite3.SQLITE_CANTOPEN,  # 14
        sqlite3.SQLITE_PERM,  # 3
        sqlite3.SQLITE_AUTH,  # 23
        sqlite3.SQLITE_IOERR,  # 10
        sqlite3.SQLITE_FULL,  # 13
    )


def _config_missing_with(sentence: str) -> "_config_io.ConfigMissingError":
    """ConfigMissingError with one sentence placed before the remedies (R2-4a); a wrapper on the message,
    same exception class."""
    err = _config_io.ConfigMissingError(CONFIG_PATH)
    lead, _, rest = str(err).partition("\n")
    err.args = (lead + "\n" + sentence + "\n" + rest,)
    return err


# -- #5098 (part of #2652, ledger row 84): the refusal's classification asks the owner ----------------------
# Behind `engramd.config_missing_reads_via_owner` (default OFF, so NOT in engramd_owner_flags.DEFAULT_ON; read through
# the shared flag resolver `tools/_owner_read.flag_applies`). config.json is ABSENT on this path, so by the flag
# module's own rule only a DEFAULT_ON key can be ON here: the owner path becomes selectable on this refusal when a
# later flip PR adds the key to DEFAULT_ON, and not before. Flag ON, ONE typed `store_class` owner call (after a ping)
# gives the two facts the classification needs; the store is not opened here. Three outcomes, never blurred:
#   owner answered   -> classify from the answer;
#   owner down       -> nothing is listening (ping Unavailable, reason `down`): the one `mode=ro` connect below runs
#                       exactly as with the flag OFF;
#   owner failing    -> a refusal, an indeterminate or timed-out answer, a malformed answer, an owner that predates
#                       the method: ConfigMissingError saying the classification declined. Never the direct open
#                       beside an owner that is up, and never "damaged": a false "damaged" gets a good database moved
#                       aside, a declined classification costs a retry.
CONFIG_MISSING_FLAG_KEY = "config_missing_reads_via_owner"
_CLASSIFIED_BY_OWNER = f"The store was classified through the owner (engramd.{CONFIG_MISSING_FLAG_KEY})."
_CLASSIFIED_DIRECT = "The store was classified by a direct read-only open (no owner is listening)."


class _ConfigMissingOwnerError(RuntimeError):
    """The spec's error class for tools/_owner_read; the refusal never raises it (it reports a decline instead)."""


def _config_missing_owner():
    """``(tools._owner_read, OwnerReadSpec)`` for the refusal; home is the data directory THIS process is configured for."""
    from tools import _owner_read as owner_read
    return owner_read, owner_read.OwnerReadSpec(
        flag_key=CONFIG_MISSING_FLAG_KEY,
        error_cls=_ConfigMissingOwnerError,
        home=Path(DATA_DIR),
        never_empty="The refusal did not read the store directly.",
    )


def _config_missing_flag_on() -> bool:
    """True iff the owner flag is ON and this process's store is this home's store. A flag that cannot be read is
    OFF, but not silently when the helper itself cannot be loaded."""
    try:
        owner_read, spec = _config_missing_owner()
        return bool(owner_read.flag_applies(spec, Path(DB_PATH)))
    except Exception as e:
        print(
            f"[engram config-missing] engramd.{CONFIG_MISSING_FLAG_KEY}: owner-read helper unavailable "
            f"({type(e).__name__}); reading as OFF",
            file=sys.stderr,
        )
        return False


def _owner_answer_words(client, answer) -> str:
    """One short phrase for an owner answer that did not give the classification."""
    if isinstance(answer, client.Unavailable):
        return f"owner unavailable: {answer.reason or 'unavailable'}"
    if isinstance(answer, client.Rejected):
        if answer.reason == "unknown_operation":
            return "the owner predates store_class; restart the owner"
        words = f"owner refused: {answer.reason}"
        if getattr(answer, "commit", None) == "indeterminate":
            words += ", indeterminate"
        return words
    return f"unusable owner answer: {type(answer).__name__}"


def _owner_store_identity(ping_result, db_path=None) -> "tuple[str, str]":
    """The ONE store-identity check of an owner's ping (#5164 item 1, shared with the S-3a tool-read transport, #5297).

    `ping_result` is the `result` of an `Ok` ping; `db_path` is the store THIS process uses (default `DB_PATH`).
    Returns ``(verdict, detail)``:

      ("same", "")            the ping's `store_path` is this process's store: `realpath` on BOTH sides, because an
                              owner may legitimately spell the same file through a symlink or a `..` path and a raw
                              string compare would refuse an honest owner
      ("unnamed", "")         the ping has no string `store_path` (contract drift, or a peer that is not our owner):
                              fail closed
      ("uncomparable", why)   `realpath` raised an OSError: `why` is "<ExceptionName>: <first 80 chars>"
      ("different", names)    another store path after `realpath`: `names` is "(owner: <path>; this process: <path>)",
                              each path cut at 200 characters

    "different" is path inequality after `realpath`, NOT proof that the two names are different stores: a bind mount or
    a case-variant spelling on a case-insensitive filesystem names one file through two realpath strings. Every caller
    treats it as a refusal (fail closed, retry). `contract_version` is deliberately not gated on: a version check would
    refuse an owner for a reason unrelated to store identity. Callers word their own refusals from the verdict."""
    owner_store = ping_result.get("store_path") if isinstance(ping_result, dict) else None
    if not isinstance(owner_store, str):
        return "unnamed", ""
    mine = str(DB_PATH if db_path is None else db_path)
    try:
        same_store = os.path.realpath(owner_store) == os.path.realpath(mine)
    except OSError as exc:
        return "uncomparable", f"{type(exc).__name__}: {' '.join(str(exc).split())[:80]}"
    if same_store:
        return "same", ""
    return "different", (
        f"(owner: {owner_store[:200]}{'…' if len(owner_store) > 200 else ''}; "
        f"this process: {mine[:200]}{'…' if len(mine) > 200 else ''})"
    )


def _ask_owner_for_store_class() -> "tuple[str, object]":
    """Ask the owner to classify the store. Returns ``(route, detail)``:

      ("owner", (nodes_table, axiom_count))  a well-formed answer to ONE `store_class` call
      ("down", None)                         the ping got no answer, nothing is listening: the direct path is safe
      ("declined", <why>)                    every other outcome: the caller must NOT open the store and must NOT
                                             say "damaged"

    Only the ping's Unavailable(`down`) means "nothing is listening"; a `down` from the `store_class` call itself is
    an owner that went away mid-question, and that is a decline, never a license to open the file.

    #5164 item 1: the ping already names the store the owner serves, so its `store_path` is checked BEFORE the
    `store_class` call. An owner that names a different store path is a decline, never "damaged": a second owner on
    the same host must not get this process's good database moved aside. The comparison runs through
    `os.path.realpath` on BOTH sides, because an owner may legitimately spell the same file through a symlink or a
    `..` path and a raw string compare would refuse an honest owner. A ping with no string `store_path` (contract
    drift, or a peer that is not our owner) is also a decline: the owner path is lost and the seat gets the
    "classification declined" message, the fail-closed direction. That shape has never shipped — `store_path` has
    been in `ping`'s result since the first owner build (#3151) — so it is a drift guard, not a compatibility path. `contract_version` is deliberately not gated on: a version check would refuse an owner
    for a reason unrelated to store identity."""
    try:
        owner_read, spec = _config_missing_owner()
        client = owner_read.import_runtime("engramd_client")
        sock = client.socket_path_for_home(spec.home)
        pinged = client.read("ping", {}, timeout=spec.per_call, socket_path=sock)
        # Only `down` is "nothing is listening". A pre-connect PermissionError (EACCES / EPERM on the socket, #5164)
        # is its own reason, `permission`: this process cannot reach an owner that may be live, so it falls to the
        # decline below, never to the direct open.
        if isinstance(pinged, client.Unavailable) and pinged.reason == "down":
            return "down", None
        if not isinstance(pinged, client.Ok):
            return "declined", _owner_answer_words(client, pinged)
        verdict, why = _owner_store_identity(pinged.result)
        if verdict == "unnamed":
            return "declined", (
                "the owner's ping did not name the store it serves (no string `store_path`); "
                "the classification cannot be tied to this store"
            )
        if verdict == "uncomparable":
            return "declined", f"the store paths could not be compared ({why})"
        if verdict == "different":
            return "declined", f"the owner names a different store path {why}"
        answer = client.read("store_class", {}, timeout=spec.per_call, socket_path=sock)
        if not isinstance(answer, client.Ok):
            return "declined", _owner_answer_words(client, answer)
        facts = answer.result
        if (isinstance(facts, dict) and sorted(facts) == ["axiom_count", "nodes_table"]
                and isinstance(facts["nodes_table"], bool)
                and isinstance(facts["axiom_count"], int) and not isinstance(facts["axiom_count"], bool)
                and facts["axiom_count"] >= 0):
            return "owner", (facts["nodes_table"], facts["axiom_count"])
        return "declined", f"the owner's store_class answer is malformed: {str(facts)[:80]}"
    except (Exception, SystemExit) as exc:  # client.read does not raise by contract; belt
        return "declined", f"the owner could not be asked ({type(exc).__name__}: {' '.join(str(exc).split())[:80]})"


def _refuse_config_missing() -> None:
    """config.json is absent and the guards are on: classify the existing knowledge.db read-only and
    raise the matching refusal (#4705).  Never returns, never writes.

    ConfigMissingError (C2) only for a DB that opens read-only and holds at least one axiom; a DB with
    no usable graph gets its own wording (C3a seed-missing + pack sentence, C3b damaged), so no message
    states a fact the file contradicts.  The discriminator is the file, not a size threshold.

    The two failure directions are not equal: a false "damaged" gets a good database moved aside, while
    a false "not damaged" costs a retry.  So "damaged" (C3b) is an allowlist of positive evidence only:
    SQLite NOTADB or CORRUPT, or a file that opens and has no nodes table.  A busy or locked database,
    an access failure (read-only, cannot open, permission, auth, I/O, full) and any unknown sqlite3
    error all land on ConfigMissingError with a sentence that says so; an unknown code lands on the
    side that costs a retry.  Every non-damaged message names the SQLite error, so a human or an
    agent can still act on it when the classification declines to.

    #5098: with `engramd.config_missing_reads_via_owner` ON (see CONFIG_MISSING_FLAG_KEY), an owner that answers
    classifies the store and this process opens nothing; an owner that is down leaves the one read-only open below
    as it is, and the message says which path classified; an owner that is up but failing is a ConfigMissingError
    saying the classification declined, never the open and never "damaged".  Flag OFF, nothing here changes, and
    no message carries a path sentence."""
    kind, reason = "seeded", ""
    note = ""  # the path sentence; "" with the flag OFF, so those wordings stay byte-identical

    def noted(sentence: str) -> str:
        return f"{sentence} {note}" if note else sentence

    via_owner = False
    if _config_missing_flag_on():
        route, detail = _ask_owner_for_store_class()
        if route == "declined":
            raise _config_missing_with(
                f"The store could not be classified: the owner was reached but the classification declined "
                f"({detail}). Nothing about the database itself is known yet, and it was not opened directly "
                f"beside the owner. Retry once the owner is healthy; if it keeps happening, report this line."
            )
        if route == "owner":
            via_owner = True
            note = _CLASSIFIED_BY_OWNER
            nodes_table, axiom_count = detail
            if not nodes_table:
                kind, reason = "damaged", "no nodes table"
            elif axiom_count == 0:
                kind = "seedless"
        else:
            note = _CLASSIFIED_DIRECT
    if not via_owner:
        try:
            con = sqlite3.connect(f"{DB_PATH.absolute().as_uri()}?mode=ro", uri=True, timeout=5)
            try:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "nodes" not in tables:
                    kind, reason = "damaged", "no nodes table"
                elif con.execute("SELECT COUNT(*) FROM nodes WHERE type='axiom'").fetchone()[0] == 0:
                    kind = "seedless"
            finally:
                con.close()
        except sqlite3.Error as exc:
            named = f"({type(exc).__name__}: {exc})"
            if _is_busy_or_locked(exc):
                # A locked/busy database is not a damaged one: the only fact known is that config.json is missing.
                raise _config_missing_with(noted(_BUSY_SENTENCE))
            if _is_positive_damage(exc):
                kind, reason = "damaged", f"{type(exc).__name__}: {exc}"
            elif _is_access_failure(exc):
                raise _config_missing_with(noted(f"SQLite said {named}. {_ACCESS_SENTENCE}"))
            else:
                raise _config_missing_with(noted(f"SQLite said {named}. {_GENERIC_SENTENCE}"))
    tail = f"\n\n{note}" if note else ""
    if kind == "damaged":
        raise RuntimeError(_db_damaged_message(reason) + tail)
    if kind == "seedless":
        raise RuntimeError(_seed_missing_message() + "\n\n" + _PACK_SENTENCE + tail)
    if note:
        raise _config_missing_with(note)
    raise _config_io.ConfigMissingError(CONFIG_PATH)


def _walguard_startup_clear(conn: sqlite3.Connection) -> None:
    """First-init check: clear a stale degraded marker if the DB is now healthy.

    Called once per server lifetime (guarded by _walguard_startup_done flag).
    If a degraded marker exists AND detect_shm_displacement() returns None
    (GENUINELY confirmed healthy, not merely unavailable -- #2651) AND
    PRAGMA integrity_check returns 'ok', the marker is removed and a log line
    is emitted.  If integrity_check fails, the marker is left in place and a
    loud error is logged.

    #2651: detection unavailable (e.g. no /proc on this platform, or no shm
    fd held by this process yet) must NOT read as healthy here -- this is
    the conjunct doing the safety work, since integrity_check alone does
    not test write durability (the failure mode this guard exists to
    catch, per #1947/#786). A loud one-time startup line fires whenever
    detection is unavailable, whether or not a stale marker exists, so a
    seat knows which guard it's running without, even on a clean start
    with nothing to clear.

    Never raises — any internal failure is logged and swallowed.
    """
    import sys
    try:
        import engram_walguard as _wg
        detection = _wg.detect_shm_displacement(str(DB_PATH))
        if detection is not None and detection.get("reason") == "detection_unavailable":
            # Deliberately no "on this platform" here: the "why" field's
            # cause may be platform-permanent (no /proc) or merely
            # connection-timing (no shm fd held yet) -- see
            # detect_shm_displacement's own docstring for the distinction.
            # Naming the platform unconditionally would misdescribe the
            # latter case.
            print(
                f"[walguard] displacement detection unavailable "
                f"({detection.get('why')}); this guard cannot confirm WAL/shm "
                f"displacement is absent right now. (#2651)",
                file=sys.stderr,
            )
        marker = _wg.read_degraded_marker(DATA_DIR)
        if marker is None:
            return  # no stale marker; nothing further to do
        if detection is not None:
            if detection.get("reason") == "detection_unavailable":
                # #2651: cannot confirm displacement is absent -- treat the
                # same as "still displaced" for the purpose of NOT clearing,
                # but say so honestly rather than claiming confirmed displacement.
                print(
                    f"[walguard] CRITICAL: stale degraded marker present AND "
                    f"displacement detection is unavailable ({detection.get('why')}); "
                    f"cannot confirm displacement is absent -- leaving marker in "
                    f"place as a precaution. Do not run a hard checkpoint. "
                    f"{_wg.recovery_banner_text()}",
                    file=sys.stderr,
                )
            else:
                # Still displaced — leave the marker and log loudly
                print(
                    f"[walguard] CRITICAL: stale degraded marker present AND shm still displaced "
                    f"(reason={detection.get('reason')}); leaving marker in place. "
                    f"Do not run a hard checkpoint. {_wg.recovery_banner_text()}",
                    file=sys.stderr,
                )
            return
        # detection is genuinely None (confirmed healthy) — verify integrity before clearing
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            ic_ok = len(rows) == 1 and rows[0][0] == "ok"
        except Exception as ie:
            print(
                f"[walguard] integrity_check raised during startup clear: {ie}; "
                f"leaving degraded marker in place. (#786)",
                file=sys.stderr,
            )
            return
        if ic_ok:
            # Re-fire the dump at recovery time (#1947 slice D), BEFORE clearing
            # the marker: everything written between detection and restart falls
            # outside every backup otherwise — the emergency dump only fires at
            # detection. Runs under the degraded-marker skip_checkpoint override
            # (the marker is still present here), same as the emergency call
            # site. Never allowed to raise or block clearing the marker.
            try:
                _commit_snapshot(
                    conn,
                    message="WAL-index displacement recovered — securing recovery dump (#786)",
                    mode="recovery",
                    skip_checkpoint=True,
                )
            except Exception as rde:
                print(
                    f"[walguard] recovery dump raised (non-fatal, marker still cleared): "
                    f"{rde!r} (#786)",
                    file=sys.stderr,
                )
            _wg.clear_degraded_marker(DATA_DIR)
            print(
                "[walguard] degraded marker cleared after healthy restart. (#786)",
                file=sys.stderr,
            )
        else:
            print(
                f"[walguard] CRITICAL: integrity_check FAILED during startup; "
                f"leaving degraded marker in place. Check DB health before resuming. (#786)",
                file=sys.stderr,
            )
    except Exception as e:
        print(f"[walguard] startup clear error (non-fatal): {e!r} (#786)", file=sys.stderr)


def _run_walguard_check(conn: sqlite3.Connection) -> None:
    """Throttled WAL-guard check called from every tool dispatch via _get_db().

    No-ops unless ≥30 s have elapsed since the last check (keeps per-call cost
    near zero — two stat() calls plus a listdir that is amortised over the
    interval).  On a GENUINE displacement reason: logs loudly, writes the
    degraded marker, attempts an emergency dump (checkpoint skipped —
    checkpointing under a split-brain WAL-index is the corruption vector,
    #786), and updates the marker's dump fields.

    #2651: "detection_unavailable" (can't judge, e.g. no /proc or no shm fd
    held yet) is NOT a genuine displacement reason and is a quiet no-op here,
    same as bare None (confirmed healthy) -- without this carve-out, an
    unresolvable "unavailable" state would falsely re-fire the logging/
    marker-write/dump path above every throttle window, permanently, on
    every affected seat.

    Storm-gate (#786): displacement is a persistent condition.  To avoid firing
    a full SQL dump + git commit on every 30-second throttle window for the
    entire duration of the incident:
      - If a marker already exists with dump_committed=True and the same reason,
        skip the dump entirely UNLESS the last dump is >3600 s stale (hourly
        refresh keeps later writes captured without triggering a storm).
      - The original detected_at timestamp is always preserved for forensics.

    MUST NOT raise — any internal failure is logged and swallowed.  A broken
    guard must never take down tool dispatch.
    """
    global _walguard_last_check
    try:
        now = time.monotonic()
        if now - _walguard_last_check < _WALGUARD_CHECK_INTERVAL:
            return
        _walguard_last_check = now

        import engram_walguard as _wg
        detection = _wg.detect_shm_displacement(str(DB_PATH))
        if detection is None:
            return  # healthy
        if detection.get("reason") == "detection_unavailable":
            # #2651: can't judge (platform, or fd not held yet) -- not a
            # displacement. Quiet no-op, unlike a genuine reason below: an
            # unresolvable "unavailable" state on a non-Linux seat would
            # otherwise re-fire this CRITICAL branch, write a degraded
            # marker, and attempt an emergency dump every throttle window
            # for the life of the process, on every affected seat.
            return

        import sys

        # ── Storm-gate: check for an existing committed marker (#786) ─────────
        # If we already committed a dump for this same displacement reason,
        # skip the expensive dump/commit unless the last dump is >1 hour old
        # (hourly refresh — keeps later writes captured without firing 720
        # commits over a 6-hour incident window).
        existing_marker = _wg.read_degraded_marker(DATA_DIR)
        original_detected_at: Optional[str] = None

        if existing_marker is not None and existing_marker.get("dump_committed") is True:
            if existing_marker.get("reason") == detection.get("reason"):
                # Same displacement reason — check hourly-refresh eligibility.
                original_detected_at = existing_marker.get("detected_at")
                last_dump_iso = existing_marker.get("last_emergency_dump")
                needs_refresh = True
                if last_dump_iso is not None:
                    try:
                        from datetime import datetime as _dt, timezone as _tz
                        last_dump_ts = _dt.fromisoformat(last_dump_iso).timestamp()
                        needs_refresh = (time.time() - last_dump_ts) > 3600.0
                    except Exception:
                        pass  # unparseable timestamp → conservative: refresh

                if not needs_refresh:
                    # Dump is fresh; no storm action — return silently.
                    return

                # Dump is stale (>1 h): proceed with a refresh dump but log it.
                print(
                    f"[walguard] displacement still present (reason={detection.get('reason')}); "
                    f"last dump >1 h ago — refreshing emergency dump. (#786)",
                    file=sys.stderr,
                )
            else:
                # Reason changed (unusual but possible) — treat as a new event.
                original_detected_at = None

        if original_detected_at is None:
            # First detection: log loudly.
            print(
                f"[walguard] CRITICAL: WAL-index displacement detected "
                f"(reason={detection.get('reason')}, fd={detection.get('fd')}). "
                f"Writing degraded marker and attempting emergency dump. (#786)",
                file=sys.stderr,
            )

        # Forensic capture (#2635): AT DETECTION TIME, BEFORE the dump, while
        # the state that produced the detection is still live.  Never allowed
        # to raise (capture_forensics() has its own top-level guard), but
        # defense-in-depth here too — a broken capture must never block the
        # marker write or the dump.
        #
        # On an hourly-refresh of an ONGOING incident (original_detected_at
        # is not None), reuse the marker's EXISTING forensics rather than
        # re-capturing fresh ones — a fresh capture at refresh time reflects
        # state hours after detection, not the state that produced it, and
        # would silently overwrite the one snapshot answering "who held it
        # at the moment of detection" (reviewer-fairy finding, PR #2653).
        # Same preservation the original_detected_at timestamp already gets.
        forensics = None
        if original_detected_at is not None and existing_marker is not None:
            forensics = (existing_marker.get("details") or {}).get("forensics")
        if forensics is None:
            try:
                forensics = _wg.capture_forensics(str(DB_PATH))
            except Exception as fe:
                forensics = {"status": "unavailable", "why": f"capture_forensics call raised: {fe!r}"}

        # Write initial/refreshed marker (dump_committed=False until dump completes).
        # Pass detected_at to preserve the original timestamp on re-dumps.
        try:
            _wg.write_degraded_marker(
                DATA_DIR, detection, dump_info=None,
                detected_at=original_detected_at,
                forensics=forensics,
            )
        except Exception as me:
            print(f"[walguard] marker write failed: {me!r} (#786)", file=sys.stderr)

        # Emergency dump: skip_checkpoint=True to avoid the corruption vector
        dump_info: dict = {}
        try:
            dump_info = _commit_snapshot(
                conn,
                message="WAL-index displacement detected — securing dump (#786)",
                mode="emergency",
                skip_checkpoint=True,
            )
        except Exception as de:
            print(f"[walguard] emergency dump raised: {de!r} (#786)", file=sys.stderr)
            dump_info = {"git_committed": False, "error": str(de)}

        # Update marker with dump result; preserve original detected_at and
        # the same forensics snapshot captured before the dump (#2635) — the
        # dump itself doesn't change what was live at detection time.
        try:
            _wg.write_degraded_marker(
                DATA_DIR, detection, dump_info=dump_info,
                detected_at=original_detected_at,
                forensics=forensics,
            )
        except Exception as me2:
            print(f"[walguard] marker update after dump failed: {me2!r} (#786)", file=sys.stderr)

    except Exception as e:
        import sys
        print(f"[walguard] _run_walguard_check error (non-fatal): {e!r} (#786)", file=sys.stderr)


def _walguard_degraded_banner() -> str:
    """Return the degraded-state warning string if the marker is present, else ''.

    Reads DATA_DIR unconditionally — NOT gated by ENGRAM_NO_DB_GUARDS.  Test
    code that writes a degraded marker into its isolated DATA_DIR will trigger
    this function and see the warning in any tool that calls it.  Tests that
    exercise banner-affected tools with a marker present should assert on the
    '_walguard_warning' key in the parsed JSON response dict.
    """
    try:
        import engram_walguard as _wg
        marker = _wg.read_degraded_marker(DATA_DIR)
        if marker is None:
            return ""
        ts = marker.get("detected_at", "unknown")
        sha = marker.get("dump_sha") or "FAILED"
        return (
            f"⚠️ SUBSTRATE DEGRADED: WAL-index displaced at {ts}; "
            f"emergency dump {sha}; "
            f"do not hard-kill the session. {_wg.recovery_banner_text()}"
        )
    except Exception:
        return ""


# The five nodes_fts sync-trigger names, single-sourced so
# _recreate_fts_sync_triggers and any standalone DROP-before-rebuild step
# (migration rung 4, below) can't drift apart on the name list itself.
_FTS_SYNC_TRIGGER_NAMES = (
    "nodes_fts_insert",
    "nodes_fts_delete",
    "nodes_retract_remove_from_fts",
    "nodes_fts_supersede_remove",
    "nodes_fts_rewrite_resync",
)


def _recreate_fts_sync_triggers(
    conn: sqlite3.Connection, cols: list[str], drop_first: bool
) -> None:
    """Build and (re)create the five nodes_fts sync triggers for `cols`.

    Shared by two call sites that used to carry independently-written copies
    of these five CREATE TRIGGER bodies ~370 lines apart (round-3 fix,
    reviewer-flagged duplication; grew from four to five with #2742's
    nodes_fts_rewrite_resync):

      - the always-run setup block above (`drop_first=False` — no DROP here;
        uses `CREATE TRIGGER IF NOT EXISTS` so a trigger already created by a
        prior call/process is left alone rather than being blindly recreated).
      - migration rung 4 below (`drop_first=True` — the caller has ALREADY
        dropped the five triggers via `_FTS_SYNC_TRIGGER_NAMES` before
        delegating to `engram_backup.rebuild_fts_index` — see the ordering
        comment at that call site for why the drop must happen before, not
        during, this function's own call, which runs only after the FTS
        table has actually been rebuilt to `cols`' shape. `drop_first=True`
        here re-drops (idempotent no-op — the triggers are already gone) and
        then issues a plain, non-`IF NOT EXISTS` `CREATE TRIGGER`, so a stale
        trigger body from an earlier, differently-shaped `cols` cannot survive
        under an `IF NOT EXISTS` no-op the way it could at the always-run
        site.

    Every OperationalError from an individual CREATE TRIGGER call is
    swallowed, matching the always-run block's pre-existing per-trigger
    try/except (a trigger that already exists in the exact target shape is
    not an error worth surfacing here).
    """
    trig_cols_sql = ", ".join(cols)
    new_vals_sql = ", ".join(f"new.{c}" for c in cols)
    old_vals_sql = ", ".join(f"old.{c}" for c in cols)
    old_coalesce_sql = ", ".join(f"COALESCE(OLD.{c}, '')" for c in cols)

    if drop_first:
        for _trig_name in _FTS_SYNC_TRIGGER_NAMES:
            conn.execute(f"DROP TRIGGER IF EXISTS {_trig_name}")

    create_clause = "CREATE TRIGGER" if drop_first else "CREATE TRIGGER IF NOT EXISTS"

    trigger_sqls = [
        f"""
        {create_clause} nodes_fts_insert AFTER INSERT ON nodes BEGIN
            INSERT INTO nodes_fts(rowid, {trig_cols_sql})
            VALUES (new.rowid, {new_vals_sql});
        END
        """,
        f"""
        {create_clause} nodes_fts_delete AFTER DELETE ON nodes BEGIN
            INSERT INTO nodes_fts(nodes_fts, rowid, {trig_cols_sql})
            VALUES ('delete', old.rowid, {old_vals_sql});
        END
        """,
        # Retract trigger (#274, round-2 #280; design rev 2026-07-02 #195 adds
        # the OLD.is_current=1 guard — see the always-run block's own comment
        # above for the full rationale, kept there rather than duplicated here).
        f"""
        {create_clause} nodes_retract_remove_from_fts
        AFTER UPDATE OF status ON nodes
        WHEN NEW.status = 'retracted' AND COALESCE(OLD.status, '') != 'retracted'
          AND OLD.is_current = 1
        BEGIN
            INSERT INTO nodes_fts(nodes_fts, rowid, {trig_cols_sql})
            VALUES ('delete', OLD.rowid, {old_coalesce_sql});
        END
        """,
        # Supersede trigger (#195, design rev 2026-07-02) — see the
        # always-run block's own comment above for the full rationale.
        f"""
        {create_clause} nodes_fts_supersede_remove
        AFTER UPDATE OF is_current ON nodes
        WHEN NEW.is_current = 0 AND OLD.is_current = 1
          AND COALESCE(NEW.status, '') != 'retracted'
        BEGIN
            INSERT INTO nodes_fts(nodes_fts, rowid, {trig_cols_sql})
            VALUES ('delete', OLD.rowid, {old_coalesce_sql});
        END
        """,
        # Rewrite-resync trigger (#2742, forum #398 2026-09-07) — none of
        # the four triggers above fire on a plain content edit (a recall-
        # summary tightening pass, a claim correction, etc.): insert syncs
        # a brand-new row, delete/retract/supersede remove a row leaving
        # the graph, but nothing re-syncs a row whose TEXT changed while it
        # stayed current. External-content FTS5 (content='nodes') then
        # carries stale postings for whatever the edit dropped — the row's
        # rowid is still indexed, so INSERT/DELETE-shaped checks (a plain
        # MATCH, PRAGMA quick_check, even FTS5's own plain 'integrity-check'
        # special command) all read clean; only ranking a dropped token
        # (MATCH ... ORDER BY rank, which _similar_existing_matches's dedup
        # gate and engram_query both use) touches the stale postings and
        # raises SQLITE_CORRUPT_VTAB. This is the root cause behind the
        # fleet-wide corruption engram-alpha#2678's detector surfaced (4 of
        # 5 measured seats affected, forum #398) — a rewrite-in-place (most
        # commonly a recall_summary/recall_keywords tightening pass, which
        # can drop tokens the original claim carried) silently orphans
        # whatever text the edit removed, with no trigger ever correcting it.
        #
        # WHEN clause composition (mirrors nodes_fts_supersede_remove's own
        # COALESCE(NEW.status,'')!='retracted' guard against retract's
        # combined status+is_current UPDATE): fires ONLY on a "pure" content
        # rewrite where the row stays current and stays non-retracted
        # THROUGH this exact statement. NEW.is_current=1 excludes a
        # supersede sharing this UPDATE (nodes_fts_supersede_remove already
        # owns that removal); NEW.status!='retracted' excludes a retract
        # sharing this UPDATE (nodes_retract_remove_from_fts already owns
        # that removal) — for any column NOT named in a given UPDATE's SET
        # clause, SQLite's NEW.<col> already equals OLD.<col>, so a pure
        # text-only edit naturally satisfies both without needing is_current/
        # status to be re-stated. Not currently reachable via _supersede_impl
        # or _retract_impl (neither touches text columns in the same
        # UPDATE as today's code stands) but guarded defensively per spec,
        # matching the existing supersede trigger's own defensive posture
        # against a composition no current caller actually produces.
        f"""
        {create_clause} nodes_fts_rewrite_resync
        AFTER UPDATE OF {trig_cols_sql} ON nodes
        WHEN OLD.is_current = 1 AND NEW.is_current = 1
          AND COALESCE(NEW.status, '') != 'retracted'
        BEGIN
            INSERT INTO nodes_fts(nodes_fts, rowid, {trig_cols_sql})
            VALUES ('delete', OLD.rowid, {old_coalesce_sql});
            INSERT INTO nodes_fts(rowid, {trig_cols_sql})
            VALUES (NEW.rowid, {new_vals_sql});
        END
        """,
    ]

    for trigger_sql in trigger_sqls:
        try:
            conn.execute(trigger_sql)
        except sqlite3.OperationalError:
            pass


# ── #3425: nodes.metadata must be valid JSON or NULL ───────────────────────
# A non-JSON blob in nodes.metadata makes SQL json_extract(metadata, ...)
# abort the WHOLE query ("malformed JSON"). It is a WRITE-path defect that
# surfaces at read sites, so the fix is write-side: two BEFORE triggers that
# refuse an invalid write (SQLite has no ADD CONSTRAINT; the trigger is this
# file's existing pattern, cf. the nodes_fts_* set above). Valid JSON of ANY
# shape stays allowed -- non-object JSON is the separate #3423 class.
# Created at migration rung 7 and re-ensured on every startup at
# user_version >= 7 (CREATE TRIGGER IF NOT EXISTS), so a trigger lost to a
# hand edit or a restore is healed on the next start. Neither trigger's SQL
# mentions nodes_fts, so engram_backup's FTS-trigger drop plan leaves them in
# a dump and a restore keeps the guard.
_METADATA_GUARD_MSG = "nodes.metadata must be valid JSON or NULL"
_METADATA_GUARD_TRIGGER_NAMES = (
    "nodes_metadata_json_guard_insert",
    "nodes_metadata_json_guard_update",
)


def _ensure_metadata_json_guard_triggers(conn: sqlite3.Connection) -> None:
    """Create the two metadata write-guard triggers (idempotent)."""
    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS nodes_metadata_json_guard_insert
        BEFORE INSERT ON nodes
        WHEN NEW.metadata IS NOT NULL AND NOT json_valid(NEW.metadata)
        BEGIN
            SELECT RAISE(ABORT, '{_METADATA_GUARD_MSG}');
        END
        """
    )
    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS nodes_metadata_json_guard_update
        BEFORE UPDATE OF metadata ON nodes
        WHEN NEW.metadata IS NOT NULL AND NOT json_valid(NEW.metadata)
        BEGIN
            SELECT RAISE(ABORT, '{_METADATA_GUARD_MSG}');
        END
        """
    )


# ── #3765: nodes.claim / nodes.recall_summary must not contain U+0000 ──────
# A NUL embedded in node text is corrupt input: any consumer that treats the
# value as a C string stops at it. It is a WRITE-path defect with many writers
# (16 INSERT sites plus the recall_summary UPDATE), so the guard is ONE pair
# of BEFORE triggers at the database, copied from the #3425 metadata guard
# above, not one check per writer. REJECT, never strip: stripping would
# store text the caller never wrote. The test is byte-level
# (`instr(CAST(.. AS BLOB), x'00')`) because a TEXT instr can stop at the NUL
# on some builds.
# The UPDATE trigger is `UPDATE OF claim, recall_summary` and checks a column
# only when that column CHANGES (NEW IS NOT OLD). The guard refuses WRITING a
# NUL; it does not freeze a row that already holds one. So a legacy NUL row can
# still be retracted / rescored, get its other column written (the batch-summary
# fairy's recall_summary UPDATE on a row whose CLAIM holds a NUL), and an
# identical rewrite of a NUL value passes as a no-op: nothing new is written.
# The repair is to supersede, or to write clean text into the column that holds
# the NUL. A plain BEFORE UPDATE would make such a row impossible to retract.
# Created at migration rung TEXT_NUL_GUARD_RUNG and re-ensured on every start at
# user_version >= that rung (CREATE TRIGGER IF NOT EXISTS). Neither trigger's
# SQL mentions nodes_fts, so engram_backup's FTS-trigger drop plan leaves them
# in a dump. Existing NUL rows are COUNTED and reported, never altered.
# RENUMBERING: a second change may want the same rung; whichever merges second
# edits THREE places: this constant, the literal `PRAGMA user_version = N` in
# the rung (the repo's LATEST_SCHEMA_VERSION oracle test parses that literal),
# and LATEST_SCHEMA_VERSION. A test ties the first two together.
TEXT_NUL_GUARD_RUNG = 9
_TEXT_NUL_GUARD_MSG = "nodes.claim and nodes.recall_summary must not contain U+0000 (NUL)"
_TEXT_NUL_GUARD_TRIGGER_NAMES = (
    "nodes_text_nul_guard_insert",
    "nodes_text_nul_guard_update",
)
_TEXT_NUL_GUARD_WHEN = (
    "instr(CAST(NEW.claim AS BLOB), x'00') > 0 "
    "OR instr(CAST(NEW.recall_summary AS BLOB), x'00') > 0"
)

# The UPDATE trigger's WHEN: a column is checked only when it changes (see the comment above).
# The INSERT trigger keeps _TEXT_NUL_GUARD_WHEN; _text_has_nul is the twin of THAT one only.
_TEXT_NUL_GUARD_UPDATE_WHEN = (
    "(NEW.claim IS NOT OLD.claim "
    "AND instr(CAST(NEW.claim AS BLOB), x'00') > 0) "
    "OR (NEW.recall_summary IS NOT OLD.recall_summary "
    "AND instr(CAST(NEW.recall_summary AS BLOB), x'00') > 0)"
)


def _text_has_nul(*values) -> bool:
    """The Python twin of _TEXT_NUL_GUARD_WHEN, for a tool-layer pre-check that must
    refuse before an earlier commit (the one rule, spelled once per language; a test
    evaluates the WHEN text itself against this over a corpus). True if any value is
    a str containing U+0000 or a bytes/bytearray containing a zero byte; None and
    every other type are False."""
    for v in values:
        if isinstance(v, str):
            if "\x00" in v:
                return True
        elif isinstance(v, (bytes, bytearray)):
            if b"\x00" in v:
                return True
    return False


def _ensure_text_nul_guard_triggers(conn: sqlite3.Connection) -> None:
    """Create the two NUL write-guard triggers on nodes (idempotent)."""
    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS nodes_text_nul_guard_insert
        BEFORE INSERT ON nodes
        WHEN {_TEXT_NUL_GUARD_WHEN}
        BEGIN
            SELECT RAISE(ABORT, '{_TEXT_NUL_GUARD_MSG}');
        END
        """
    )
    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS nodes_text_nul_guard_update
        BEFORE UPDATE OF claim, recall_summary ON nodes
        WHEN {_TEXT_NUL_GUARD_UPDATE_WHEN}
        BEGIN
            SELECT RAISE(ABORT, '{_TEXT_NUL_GUARD_MSG}');
        END
        """
    )


# The ROW form of the rule (columns unprefixed), for the rung's count and engram_diagnose. The
# trigger's NEW.-prefixed _TEXT_NUL_GUARD_WHEN is a different expression and stays its own constant.
_TEXT_NUL_ROW_WHERE = (
    "instr(CAST(claim AS BLOB), x'00') > 0 "
    "OR instr(CAST(recall_summary AS BLOB), x'00') > 0"
)


def _count_text_nul_rows(conn: sqlite3.Connection) -> int:
    """Number of nodes whose claim or recall_summary holds a NUL right now.
    A COUNT only (the rung never alters existing text). Keep the COUNT(id) form: the
    connection proxy in test_2181 matches the star form of this query by substring."""
    return conn.execute(
        f"SELECT COUNT(id) FROM nodes WHERE {_TEXT_NUL_ROW_WHERE}"
    ).fetchone()[0]


def _quarantine_invalid_metadata(conn: sqlite3.Connection) -> int:
    """Copy every invalid-JSON nodes.metadata blob to metadata_quarantine,
    then NULL it on the node. Returns the number of rows quarantined. Does
    NOT commit: the caller's rung owns the transaction, so a failure between
    the copy and the NULLing rolls both back. (The `CREATE TABLE IF NOT
    EXISTS` below autocommits; the INSERT then opens the transaction that the
    caller's CREATE TRIGGERs must join, so this must run before them.)

    Idempotent: a quarantined row has metadata NULL, so a second run finds
    nothing to copy. Side effects of the UPDATE: it names only `metadata`,
    and no trigger in this schema is declared on that column (the FTS
    triggers fire on text columns / status / is_current), so nothing else
    is rewritten. Edit history is written by Python call sites, not by a
    trigger.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS metadata_quarantine ("
        "node_id TEXT NOT NULL, raw TEXT, quarantined_at TEXT NOT NULL)"
    )
    invalid_where = "metadata IS NOT NULL AND NOT json_valid(metadata)"
    conn.execute(
        "INSERT INTO metadata_quarantine (node_id, raw, quarantined_at) "
        f"SELECT id, metadata, ? FROM nodes WHERE {invalid_where}",
        (_now(),),
    )
    cur = conn.execute(f"UPDATE nodes SET metadata = NULL WHERE {invalid_where}")
    return cur.rowcount


# ── #2181: pre-migration backup ─────────────────────────────────────────────
# A migration-keyed binary copy taken because a migration is ABOUT TO RUN —
# not merely whenever the agent last napped. Migration rung 4 (#2170)
# rewrites row data in place (claim UPDATE on every feeling_report,
# drop+rebuild of nodes_fts, full re-embed of every node — measured
# 5919/7769 blobs changed on a real 7769-node graph), and the existing
# daily binary ladder (_write_binary_backup, called only from the nap/
# sleep paths) can be hours stale by the time a migration actually fires.
def _take_pre_migration_backup_if_pending(
    conn: sqlite3.Connection,
    current_user_version: int,
    latest_version: int,
    outcome: "dict | None" = None,
    via_owner_conn: bool = False,
) -> bool:
    """Take a migration-keyed binary backup if `conn` is about to be
    migrated and has data worth protecting; return whether the caller may
    proceed with the rungs gated on `current_user_version < latest_version`.

    Contract (the return value IS the guard — callers consult it, they do
    not re-derive it):
    - Returns True when it is safe to proceed with the rungs gated on
      `current_user_version < latest_version` this call: no migration is
      pending, there is no data yet worth protecting (fresh/empty `nodes`),
      the backup succeeded, the backup was deliberately skipped via the
      ENGRAM_SKIP_PRE_MIGRATION_BACKUP=1 escape hatch, or `conn` is an
      in-memory connection with nothing on disk to copy.
    - Returns False ONLY when a REQUIRED pre-migration backup was attempted
      and FAILED. The caller MUST then skip every rung gated on
      `current_user_version < latest_version` this call (add
      `and _pre_migration_backup_ok` to each `if current_user_version < N:`
      rung check) and must NOT advance PRAGMA user_version, so the whole
      migration retries on the next process startup — current_user_version
      itself is never mutated by this function; only the caller's own rung
      bodies ever write PRAGMA user_version, and this return value is what
      keeps them from doing so on a failed backup.

    This deliberately INVERTS _write_binary_backup's own contract: that
    function never raises because it must never block a nap. A
    pre-migration copy is the opposite — the irreversible rewrite the
    caller is about to run must not proceed without a restore point. A
    guard placed upstream of an irreversible effect, which the effect can
    proceed past anyway, is not a guard — it is false assurance.

    S-2 (#2652): `outcome`, when a dict, gets `outcome["backup"]` = "ok" (including every
    skip) or the error text of a failed copy. `via_owner_conn` (the owner running setup on
    its own connection) takes the copy from `conn.backup()` itself instead of
    `_write_binary_backup(path)`, which would open a second connection to the store; the file
    name, directory and rotation are the same. Both default to today's behaviour.
    """
    # Local import (matches this file's established pattern of function-
    # local `import sys` -- see e.g. lines 174/779/833). No top-of-file
    # `import sys` exists in this module.
    import sys

    backup_ok = True
    if outcome is not None:
        outcome["backup"] = "ok"

    if current_user_version >= latest_version:
        return backup_ok

    # Fresh-DB gate: only take the copy when there is data worth
    # protecting. Every new install, every test fixture, and every CI
    # run starts at user_version 0 with an empty `nodes` table — taking
    # a copy on every one of those is pure noise, not safety, and would
    # fire on every install and every CI run. The `nodes` table is
    # guaranteed to already exist here: the caller's own CREATE TABLE IF
    # NOT EXISTS executescript runs before this point, on every call.
    #
    # Unknown-therefore-protect: a FAILED read (e.g. a transient
    # SQLITE_BUSY that would have cleared a moment later) must NOT be
    # treated as "empty graph" -- that maps a read failure to "nothing
    # worth protecting" and lets the irreversible rewrite proceed with no
    # restore point, on exactly the populated graph this function exists
    # to protect. So an exception here leaves the count unknown (None,
    # never 0) and falls through to the backup attempt below rather than
    # to the skip. This composes safely with the rest of the function: if
    # the DB is genuinely broken (not just transiently locked), the
    # backup attempt fails too, and the existing failure path
    # (backup_ok=False -> caller skips its rungs -> user_version
    # untouched -> clean retry next startup) is what actually protects
    # the graph -- this is this function's designed safe path, not a new
    # one. A deliberate override for a truly unreadable/read-only DB
    # already exists: ENGRAM_SKIP_PRE_MIGRATION_BACKUP=1.
    try:
        _pre_mig_row_count = conn.execute(
            "SELECT COUNT(*) FROM nodes"
        ).fetchone()[0]
    except sqlite3.DatabaseError:
        _pre_mig_row_count = None  # unknown, not "empty" -- see above

    if _pre_mig_row_count == 0:
        return backup_ok

    if os.environ.get("ENGRAM_SKIP_PRE_MIGRATION_BACKUP") == "1":
        print(
            "[_take_pre_migration_backup_if_pending] ENGRAM_SKIP_PRE_MIGRATION_BACKUP=1 "
            "is set — proceeding with migration from "
            f"user_version={current_user_version} WITHOUT a "
            "pre-migration backup. This is a deliberate escape hatch "
            "(read-only disk / CI); if this was not intentional, "
            "unset the env var before the next migration attempt.",
            file=sys.stderr,
        )
        return backup_ok

    # Derive the backup SOURCE from `conn` itself, not the module-global
    # DB_PATH -- `conn` is not guaranteed to be attached to DB_PATH (a
    # caller may open its own connection to a different file, e.g. a test
    # fixture). Backing up DB_PATH while migrating a DIFFERENT database
    # produces a restore point for the wrong graph while the real one gets
    # rewritten -- false assurance is worse than no assurance at all.
    # Same idiom the #2080 self-heal above already uses for this exact
    # reason (PRAGMA database_list, column index 2 = the file path of the
    # 'main' database).
    _pre_mig_db_path = conn.execute("PRAGMA database_list").fetchone()[2]

    if not _pre_mig_db_path:
        # Empty path = an in-memory database (":memory:" or a temp DB
        # never attached to a file). Nothing on disk to copy, nothing to
        # restore -- skip the backup and let the migration proceed. Do
        # NOT fall back to DB_PATH here: that would silently reintroduce
        # the exact bug this branch exists to close, for the one caller
        # (an in-memory conn) most likely to hit it.
        print(
            "[_take_pre_migration_backup_if_pending] pre-migration backup "
            "SKIPPED — the connection being migrated is "
            "in-memory (no on-disk file to copy). Proceeding "
            f"with migration from user_version={current_user_version} "
            "without a restore point; nothing durable is at risk.",
            file=sys.stderr,
        )
        return backup_ok

    _pre_mig_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    _pre_mig_filename = f"pre-migration-v{current_user_version}-{_pre_mig_ts}.db"
    if via_owner_conn:
        _pre_mig_result = _write_binary_backup_from_conn(
            conn,
            DATA_DIR / "db-backup",
            max_keep=3,
            filename=_pre_mig_filename,
            glob_pattern="pre-migration-*.db",
        )
    else:
        _pre_mig_result = _write_binary_backup(
            _pre_mig_db_path,
            DATA_DIR / "db-backup",
            max_keep=3,
            filename=_pre_mig_filename,
            glob_pattern="pre-migration-*.db",
        )
    if "error" in _pre_mig_result:
        backup_ok = False
        if outcome is not None:
            outcome["backup"] = str(_pre_mig_result["error"])
        print(
            "[_take_pre_migration_backup_if_pending] pre-migration backup FAILED "
            f"({_pre_mig_result['error']!r}) — SKIPPING migration "
            "rungs this startup, PRAGMA user_version stays at "
            f"{current_user_version}. The migration will retry "
            "automatically on the next startup once the backup "
            "can succeed. To proceed anyway (e.g. read-only "
            "disk, deliberate CI run), set "
            "ENGRAM_SKIP_PRE_MIGRATION_BACKUP=1.",
            file=sys.stderr,
        )
    else:
        print(
            "[_take_pre_migration_backup_if_pending] pre-migration backup "
            f"written: {_pre_mig_result.get('path')} "
            f"({_pre_mig_result.get('bytes')} bytes) before "
            f"migrating from user_version={current_user_version}.",
            file=sys.stderr,
        )

    return backup_ok


# #3766: the one statement that creates the created_at index. Used by migration rung 8 AND the
# every-start self-heal in _run_db_one_time_setup, so the two cannot drift.
_CREATED_AT_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_nodes_created_at ON nodes(created_at)"

# #4271: the covering index for the calibration read (engram_stats._confidence_by_type). Its WHERE is that
# query's own filter, so SQLite uses it only for statements that ask for exactly those rows. No schema
# version: without it the answers are the same and one read is slower, so a failed build must never stop a
# start. Created by the every-start block at the end of _run_db_one_time_setup, and only once some row
# matches the WHERE: ANALYZE on SQLite 3.45.1 writes no sqlite_stat1 row for an empty index, so every nap
# would re-analyze `nodes`.
CALIBRATION_INDEX_NAME = "idx_nodes_calibration"
CALIBRATION_INDEX_WHERE = (
    "is_current = 1 AND (status IS NULL OR status != 'retracted') AND confidence IS NOT NULL"
)
CALIBRATION_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {CALIBRATION_INDEX_NAME} "
    "ON nodes(type, confidence, created_at, is_current, status) "
    f"WHERE {CALIBRATION_INDEX_WHERE}"
)


def _rung_ready(conn: sqlite3.Connection, target: int, backup_ok: bool) -> bool:
    """Whether migration rung `target` may run right now.

    THE LADDER MUST BE A LADDER. Every rung is an independent `if` gated on
    `current_user_version`, which is read ONCE at the top of
    _run_db_one_time_setup — so a rung whose body raised (leaving the version
    un-bumped, deliberately, so it retries) does NOT stop the rungs after it.
    Before this helper, a failed rung 4 followed by a successful rung 5 left
    PRAGMA user_version at 5: rung 4's own retry gate (`< 4`) could then never
    be true again, and its migration was skipped FOREVER, silently.

    That hazard was invisible while rung 4 was the last one — it needs a
    successor to bite, which is why adding rung 5 (#2324) is what surfaced it,
    via test_migration4_fault_injected_rebuild_stays_at_v3_and_does_not_crash_writes.
    The same latent bug applies to rungs 2-4 over a failed rung 1-3; this
    helper is applied to all of them, not only the new one.

    Reads the version LIVE rather than trusting the caller's cached copy —
    that cached value is precisely what cannot see a mid-run failure.
    Requires `live == target - 1` (not `live < target`), which is the same
    thing on a healthy ladder — each rung bumps by exactly one, in order — and
    differs only in the case that matters: a predecessor that did not land.

    EVERY FUTURE RUNG MUST USE THIS. A hand-written
    `if current_user_version < N and _pre_migration_backup_ok:` reintroduces
    the skip.
    """
    if not backup_ok:
        return False
    live = conn.execute("PRAGMA user_version").fetchone()[0]
    return live == target - 1


# S-2 (#2652): what each rung is, in the words a refusal names it by. One entry per rung of the
# ladder; tests/test_setup_outcome_s2.py pins that every rung up to LATEST_SCHEMA_VERSION has one.
_RUNG_WHAT = {
    1: "retracted rows out of nodes_fts (#781)",
    2: "nodes_fts covers reported_state and trigger_text (#403)",
    3: "superseded nodes out of nodes_fts (#195)",
    4: "recall fields in nodes_fts, claim backfill, full re-embed (#1952, #1817, #1875)",
    5: "cascade_markers backfill from metadata (#2324)",
    6: "rewrite-resync version bump (#2742)",
    7: "nodes.metadata valid JSON or NULL (#3425)",
    8: "index on nodes(created_at) (#3766)",
    9: "NUL write guard on nodes.claim and nodes.recall_summary (#3765)",
    10: "cascade_markers 'resolved' kind (#4075)",
    11: "retract-marker backfill (#4727)",
    12: "the engramd owner's write ledger table (#5298)",
}


def _note_rung_failed(outcome: "dict | None", rung: int, exc: BaseException) -> None:
    """Record the FIRST rung that raised in `outcome` (S-2): a no-op without one. Later rungs do not
    run once one fails (`_rung_ready`), so the first is the only one."""
    if outcome is None or outcome.get("failed_rung") is not None:
        return
    outcome["failed_rung"] = rung
    outcome["error"] = f"{type(exc).__name__}: {exc}"


# The latest schema version: the highest `PRAGMA user_version = N` a migration rung in
# _run_db_one_time_setup writes. ONE home (#3753): the migration code reads it for the
# pre-migration backup, and engramd_owner's start() gate refuses a store whose
# user_version is below it (read through this module attribute at call time, never
# copied). Adding a rung means bumping this single line.
LATEST_SCHEMA_VERSION = 12


# Migration rung of #4075 (the fourth cascade resolution kind). A renumber edits THREE places, as for
# TEXT_NUL_GUARD_RUNG above: this constant, the literal `PRAGMA user_version = N` in the rung, and
# LATEST_SCHEMA_VERSION; tests/test_cascade_resolved_kind_4075.py ties them together.
CASCADE_RESOLVED_KIND_RUNG = 10


# Migration rung of #4727 (retract markers for retractions older than the cascade machine). Same
# three places as above; tests/test_retract_backfill_4727.py ties them together.
RETRACT_BACKFILL_RUNG = 11


# Migration rung of #5298 (the engramd owner's write ledger, engramd_ledger). Same three places as above;
# tests/test_engramd_write_ledger_5298.py ties them together. The one DDL statement is shared by the rung and
# the every-start self-heal. No FTS and no index beyond the primary key.
WRITE_LEDGER_RUNG = 12
_WRITE_LEDGER_SQL = """
    CREATE TABLE IF NOT EXISTS owner_write_ledger (
        method        TEXT NOT NULL,
        request_id    BLOB NOT NULL,
        params_digest TEXT NOT NULL,
        reply         TEXT,
        verdict       TEXT NOT NULL,
        committed_at  REAL NOT NULL,
        PRIMARY KEY (method, request_id)
    )
"""


def _backfill_pre_machine_retract_markers(conn: sqlite3.Connection) -> "tuple[int, int, int]":
    """#4727: mark the live dependents of retractions made before the cascade machine.

    A retracted node with NO retract-rooted marker either had no live claim-bearing
    dependent when it was retracted, or was retracted before the machine existed and so
    never marked the nodes built on it. The live walk (``_walk_cascade_from_root``,
    the same helper every live retraction uses) tells the two apart: it finds nothing
    for the first and the unmarked dependents for the second. Each gets one pending
    marker, ``root_op='retract'``, ``cascade_event='backfill:retract:<root>'``,
    ``backfill_provenance='migration_time'``.

    Writes ONLY ``INSERT OR IGNORE`` rows into cascade_markers, plus one edit_history
    row per root that gained markers (keyed to that root, as every edit_history row is
    keyed to a node), and only when edit_history exists (a fresh store creates it after
    the ladder). No node, edge, or existing marker row is changed.

    Unlike a live retraction, this does NOT mark contradiction nodes with the root as a
    side (the live path's parallel contradicts cascade): measured 0 across the team's
    graphs on 2026-11-15, unmeasured on public installs.

    Returns (roots that gained markers, markers written, distinct nodes marked).
    """
    now = _now()
    roots = [r[0] for r in conn.execute(
        "SELECT n.id FROM nodes n WHERE n.status = 'retracted' AND NOT EXISTS "
        "(SELECT 1 FROM cascade_markers m WHERE m.root_op = 'retract' "
        "AND m.root_node = n.id) ORDER BY n.id"
    )]
    has_history = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'edit_history'"
    ).fetchone() is not None
    roots_marked = markers_written = 0
    nodes_marked: set = set()
    for root in roots:
        event = f"backfill:retract:{root}"
        written: list = []

        def _mark(dep, _root=root, _event=event, _written=written):
            cur = conn.execute(
                "INSERT OR IGNORE INTO cascade_markers (node_id, cascade_event, root_node, "
                "root_op, status, created_at, backfill_provenance) "
                "VALUES (?, ?, ?, 'retract', 'pending', ?, 'migration_time')",
                (dep["id"], _event, _root, now),
            )
            if cur.rowcount:
                _written.append(dep["id"])

        _walk_cascade_from_root(conn, root, on_live_node=_mark)
        if not written:
            continue
        roots_marked += 1
        markers_written += len(written)
        nodes_marked.update(written)
        if has_history:
            row = conn.execute("SELECT type FROM nodes WHERE id = ?", (root,)).fetchone()
            conn.execute(
                "INSERT INTO edit_history (timestamp, action, node_id, node_type, details) "
                "VALUES (?, 'retract_backfill', ?, ?, ?)",
                (now, root, row[0] if row else "", json.dumps({
                    "cascade_event": event, "markers_written": len(written),
                    "nodes_marked": sorted(written), "issue": 4727,
                })),
            )
    return roots_marked, markers_written, len(nodes_marked)


# #4075 (schema v10): the cascade_markers table with its fourth resolution kind. SQLite cannot
# alter a CHECK, so migration rung 10 renames the old table aside and creates THIS one under the
# canonical name. It must stay textually in step with the CREATE TABLE IF NOT EXISTS in
# _init_db's script (a fresh store gets that one, a migrated store gets this one);
# tests/test_cascade_resolved_kind_4075.py compares the two structurally.
_CASCADE_MARKERS_V10_DDL = """CREATE TABLE cascade_markers (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id                 TEXT NOT NULL REFERENCES nodes(id),
    cascade_event           TEXT NOT NULL,
    root_node               TEXT NOT NULL,
    root_op                 TEXT NOT NULL CHECK (root_op IN ('retract', 'supersede')),
    status                  TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved')),
    resolution_kind         TEXT CHECK (resolution_kind IN ('superseded', 'acknowledged', 'retracted', 'resolved') OR resolution_kind IS NULL),
    resolution_replacement_id TEXT,
    created_at              TEXT NOT NULL,
    resolved_at             TEXT,
    backfill_provenance     TEXT CHECK (backfill_provenance IN ('recovered', 'migration_time') OR backfill_provenance IS NULL),
    backfill_anomaly        INTEGER NOT NULL DEFAULT 0,
    UNIQUE(node_id, cascade_event)
)"""
_CASCADE_MARKERS_V10_COLUMNS = (
    "id", "node_id", "cascade_event", "root_node", "root_op", "status", "resolution_kind",
    "resolution_replacement_id", "created_at", "resolved_at", "backfill_provenance",
    "backfill_anomaly",
)
_CASCADE_MARKERS_INDEX_NAMES = (
    "idx_cascade_markers_node", "idx_cascade_markers_node_status", "idx_cascade_markers_event",
)
_CASCADE_MARKERS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_cascade_markers_node ON cascade_markers(node_id)",
    "CREATE INDEX IF NOT EXISTS idx_cascade_markers_node_status ON cascade_markers(node_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_cascade_markers_event ON cascade_markers(cascade_event)",
)


def _rebuild_cascade_markers_for_resolved_kind(conn: sqlite3.Connection, bump_version) -> None:
    """Migration rung 10 body (#4075; the number is CASCADE_RESOLVED_KIND_RUNG): give `cascade_markers` its fourth resolution kind
    ('resolved') and bump the schema version, atomically.

    `bump_version` is a zero-argument callable that executes the `PRAGMA user_version = 10`
    write. The CALLER passes it so the literal stays in `_run_db_one_time_setup`, where
    test_2181_latest_schema_version_constant_matches_max_rung_target reads every rung's
    target; it runs INSIDE the rebuild's transaction, so the version only advances with the
    table.

    A table that already carries the kind (a store the ladder just created, or one this rung
    already rebuilt) gets only the version bump, so running it twice is a no-op. Otherwise the
    old table is renamed aside, the v10 table is created under the canonical name, every row is
    copied (ids and AUTOINCREMENT counter included), the copy is counted against the source,
    and only then is the old table dropped. One transaction: a fault anywhere rolls the whole
    rebuild back, leaves user_version at its old value (9 or below), and the rung retries on the next start.

    Refuses (raises sqlite3.DatabaseError, which the caller reports as a FAILED, retryable
    rung) when the old table has a column this rung does not know: dropping it silently would
    lose data. `foreign_keys` is switched off around the rebuild, as SQLite's own procedure for
    table rebuilds prescribes, so a marker whose node row is gone (hand surgery) is carried
    over as it is rather than failing the copy.
    """
    conn.commit()
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cascade_markers'"
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("cascade_markers table is missing; cannot migrate to v10")
    if "'retracted', 'resolved')" in " ".join((row[0] or "").split()):
        bump_version()
        conn.commit()
        return
    old_cols = [r[1] for r in conn.execute("PRAGMA table_info(cascade_markers)").fetchall()]
    unknown = [c for c in old_cols if c not in _CASCADE_MARKERS_V10_COLUMNS]
    if unknown:
        raise sqlite3.DatabaseError(
            f"cascade_markers has column(s) {unknown} that the v10 rebuild does not carry; "
            f"refusing to drop data"
        )
    cols = ", ".join(c for c in _CASCADE_MARKERS_V10_COLUMNS if c in old_cols)
    fk_was_on = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    if fk_was_on:
        conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for name in _CASCADE_MARKERS_INDEX_NAMES:
                conn.execute(f"DROP INDEX IF EXISTS {name}")
            conn.execute("ALTER TABLE cascade_markers RENAME TO cascade_markers_prev")
            conn.execute(_CASCADE_MARKERS_V10_DDL)
            conn.execute(
                f"INSERT INTO cascade_markers ({cols}) SELECT {cols} FROM cascade_markers_prev ORDER BY id"
            )
            n_old = conn.execute("SELECT COUNT(*) FROM cascade_markers_prev").fetchone()[0]
            n_new = conn.execute("SELECT COUNT(*) FROM cascade_markers").fetchone()[0]
            if n_old != n_new:
                raise sqlite3.DatabaseError(
                    f"cascade_markers rebuild copied {n_new} of {n_old} rows; rolled back"
                )
            seq = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'cascade_markers_prev'"
            ).fetchone()
            if seq is not None:
                if conn.execute(
                    "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'cascade_markers'",
                    (seq[0],),
                ).rowcount == 0:
                    conn.execute(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES ('cascade_markers', ?)",
                        (seq[0],),
                    )
            conn.execute("DROP TABLE cascade_markers_prev")
            for stmt in _CASCADE_MARKERS_INDEX_SQL:
                conn.execute(stmt)
            bump_version()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        if fk_was_on:
            conn.execute("PRAGMA foreign_keys=ON")


# S-2 (#2652): the ONE capping function for every message that goes into an agent's context (the owner's
# refusal reasons, the owner's `ensure_setup` error, the server's refusal raised from `_get_db`).
# A path segment may hold spaces when another separator follows it (`<home>/My Docs/secret` is ONE token); the
# LAST segment ends at whitespace, so a final segment with a space keeps its tail. A middle segment must START with a
# non-space character and holds words separated by spaces, so a run of `/ ` pairs cannot start a match: the scan is
# linear (a looser segment class was quadratic on 8000 such pairs, about 1 s, found by Luria's read, 12-12).
_PATH_WORD = r"[^/\\\s'\"<>:;,)]+"
_PATH_TOKEN = re.compile(
    r"(<home>)?(?:[A-Za-z]:)?(?:[/\\]" + _PATH_WORD + r"(?: +" + _PATH_WORD + r")*(?=[/\\]))*[/\\][^\s'\"<>:;,)]+"
)


def capped_for_agent(text, home, limit: int) -> str:
    """`text` made safe to put in an agent's context: the home directory spelled `<home>`, any other
    path-shaped token spelled `<path>`, only printable characters, whitespace collapsed, at most `limit` characters
    in total (a cut ends in `...`). Pure: reads no file and no flag."""
    text = str(text)
    for spelling in {str(home), os.path.realpath(str(home))}:
        if spelling:
            text = text.replace(spelling, "<home>")
    text = _PATH_TOKEN.sub(lambda m: m.group(1) or "<path>", text)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit - 3] + "..."
    return text


def _apply_embedding_restore_state(conn: sqlite3.Connection, null_count: int) -> bool:
    """The restore-completeness decision for a store with `null_count` embeddings missing (#3075), on `conn`:
    count > 0 and the embedder available -> flag `regeneration-pending` (the caller starts the regeneration thread,
    after every lock is released: this returns True); count > 0 and no embedder -> flag `embedder-unavailable`
    (False); count 0 -> clear any stale flag (False). Every write is lease-respecting. ONE copy: the direct setup
    (`_run_db_one_time_setup`) and the server beside a live owner (S-2: `_get_db` with the count the owner
    reported) both call it. May raise; the callers' handlers record `detection-failed`."""
    if null_count > 0:
        # #345 PR2 (A2): the `enabled`-gated branch (cause="disabled-by-config") is retired. An UNAVAILABLE
        # embedder is handled synchronously rather than by scheduling a thread that would provably no-op
        # (every node outcome would be "skipped", per C2's contract): the identical end state, no thread hop.
        if not _embedder.is_available():
            _set_embedding_restore_flag(
                conn, null_count=null_count, cause="embedder-unavailable", respect_lease=True,
            )
            return False
        _set_embedding_restore_flag(
            conn, null_count=null_count, cause="regeneration-pending", respect_lease=True,
        )
        return True
    # No NULL embeddings at all -- clear any stale flag left by an earlier crashed/failed attempt (a resolved
    # problem must not read as permanently broken; see _clear_embedding_restore_flag's own docstring).
    _clear_embedding_restore_flag(conn, respect_lease=True)
    return False


def _record_embedding_restore_state_for_hook(conn: sqlite3.Connection, null_count: int) -> None:
    """A hook's share of the restore check (#5474): record what is missing, nothing more. A hook ends within
    seconds, so it never loads the model, starts a thread or takes the lease: a lease left by a process that is
    gone stops every later process for _REGENERATION_LEASE_STALENESS_SECONDS. A row that already says
    `embedder-unavailable`, `per-node-failures` or `write-embed-failed` is left as it is: a hook cannot know better,
    and a running server clears the last one by its first words (`_maybe_clear_write_embed_failed_flag`)."""
    if null_count > 0:
        _set_embedding_restore_flag(
            conn, null_count=null_count, cause="regeneration-pending", respect_lease=True,
            keep_exact_cause=True,
        )
    else:
        _clear_embedding_restore_flag(conn, respect_lease=True)


def _record_restore_detection_failed(conn: sqlite3.Connection, error_class: str) -> None:
    """Best-effort: the durable `detection-failed: <class>` restore flag (null_count=-1 is a SENTINEL, the real
    count is unknown, never zero), so the hooks surface "restore state unknown" instead of silence. Never raises
    (a broken detection path must not also break setup). Shared by the direct setup's handler and the server's."""
    try:
        _set_embedding_restore_flag(
            conn, null_count=-1, cause=f"detection-failed: {error_class}", respect_lease=True,
        )
    except Exception:
        pass


def _run_db_one_time_setup(
    conn: sqlite3.Connection,
    outcome: "dict | None" = None,
    *,
    via_owner_conn: bool = False,
    setup_wait: str = SETUP_WAIT_SERVER,
) -> "bool | str":
    """Run the one-shot backfill/migration/DAG-check block for `conn`.

    S-2 (#2652): `outcome`, when a dict, is filled as `{"backup": "ok" | "<error text>",
    "failed_rung": N | None, "error": "<text>"}` (a rung that raises is otherwise only printed
    to stderr and leaves `user_version` un-bumped). `via_owner_conn=True` is the engramd owner
    running this ONE function on its own connection: the pre-migration backup and the
    `nodes_fts` repairs then run on `conn` itself and open no second connection to the store.
    Both default to what every other caller has always got.

    Extracted from _get_db() (#1669) so it can be gated by a once-per-
    process guard keyed on the resolved DB path (_db_setup_done_paths /
    _db_setup_lock, defined above _configure_paths) instead of re-running
    on every single _get_db() call. Nothing in this function's BEHAVIOR
    changed -- every migration/backfill here is already idempotent
    (schema migrations gate on PRAGMA user_version; the backfills gate on
    NULL/absence checks) -- only the CALL FREQUENCY changed, from 'every
    _get_db() call' to 'first call per resolved DB path, per process.'

    Caller contract: only invoke while holding _db_setup_lock AND the
    cross-process setup lock directory (#3767: _acquire_db_setup_lock -- every
    state read below, user_version and each backfill's own gate, then happens
    INSIDE that lock, so a process that waited sees the holder's finished work
    and re-runs no rung and writes no second backup), and only
    mark the path done (add to _db_setup_done_paths) AFTER this function
    returns without raising -- a failure here must leave the path
    unmarked so the next _get_db() call retries the whole block
    (guard-after-success, not guard-after-attempt).

    Returns, for the embedding restore check (#3075 C5 round 2, #5474):
    True -- the caller must start the regeneration thread;
    _RESTORE_WAIT_FOR_LEASE -- another process holds a fresh lease, so the
    caller must start the thread that waits and looks again;
    False -- nothing to start (no NULL embeddings, no embedder, or
    `setup_wait` is the hook class, which only records the count).
    Either thread starts only AFTER the caller has released _db_setup_lock
    AND the setup lock directory: starting it while they are held is
    exactly the round-1 defect of #3075. See the "Restore-completeness
    check" block below.
    """
    # Local import (matches this file's established pattern of function-local
    # `import sys` — see e.g. lines 174/779/833). Unconditional at the top of
    # the function, not nested inside a rung's own `if` block below, because
    # `sys.stderr` is also used by migration rung 4's own except handlers
    # further down, which can run on a path (e.g. a fresh, zero-row DB) that
    # never enters the pre-migration-backup branch that would otherwise be
    # the only place binding it.
    import sys

    # Create tables
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS nodes (
            id              TEXT PRIMARY KEY,
            type            TEXT NOT NULL,
            claim           TEXT,
            -- Wall clock of the host, which can go back: not a reliable order. See _now and created_before (#4019).
            created_at      TEXT NOT NULL,

            -- Evidence-specific
            source_url      TEXT,
            source_title    TEXT,
            source_domain   TEXT,
            source_date     TEXT,
            source_accessed TEXT,
            content_snippet TEXT,

            -- Observation-specific
            evidence_id     TEXT REFERENCES nodes(id),
            quoted_text     TEXT,
            interpretation  TEXT,
            quote_type      TEXT,

            -- Prediction-specific
            predicted_event     TEXT,
            resolution_timeframe TEXT,
            status          TEXT DEFAULT 'active',
            resolved_by     TEXT REFERENCES nodes(id),

            -- Derivation/Theory-specific
            logical_chain   TEXT,

            -- Computed / versioning
            confidence          REAL,
            confidence_history  TEXT DEFAULT '[]',
            supersedes          TEXT REFERENCES nodes(id),
            superseded_by       TEXT REFERENCES nodes(id),
            is_current          INTEGER DEFAULT 1,
            metadata            TEXT DEFAULT '{}',

            -- Memory management (exponential forgetting)
            importance_base     REAL DEFAULT 0.5,
            importance_score    REAL DEFAULT 0.5,
            recall_turn         INTEGER DEFAULT 0,
            recall_count        INTEGER DEFAULT 0,
            memory_status       TEXT DEFAULT 'active',

            -- Utility scoring (MemRL-inspired, the MemRL-inspired conjecture)
            -- Learned from outcomes: bumped when a surfaced node is later
            -- cited as a premise in engram_derive. Composited with semantic
            -- similarity in retrieval ranking.
            utility_score       REAL DEFAULT 0.0,

            -- Semantic embedding (JSON array of floats, computed on creation)
            embedding           TEXT
        );

        CREATE TABLE IF NOT EXISTS edges (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id   TEXT NOT NULL REFERENCES nodes(id),
            target_id   TEXT NOT NULL REFERENCES nodes(id),
            relation    TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            UNIQUE(source_id, target_id, relation)
        );

        CREATE TABLE IF NOT EXISTS sequences (
            node_type TEXT PRIMARY KEY,
            last_num INTEGER NOT NULL DEFAULT 0
        );

        -- Cascade machine (engram-alpha#2013) — the unified retract/supersede
        -- marker. One row per (node_id, cascade_event): every node reached by
        -- a single retract/supersede's downstream walk gets exactly one
        -- marker naming that event. Replaces the old ad-hoc
        -- metadata.stale_by / metadata.tainted_by list fields (#2009).
        --
        -- Deliberately thin: severity, immediate_cause, and dead_premises are
        -- NEVER stored here — all three are derived reads computed from
        -- (root_op, direct-premise edges, sibling markers of the same event)
        -- at query time. A cached copy drifts from its source; a derived
        -- value cannot (Kepler, world crossing seq 1911 — "bind VALUES late;
        -- record DEPENDENCIES eagerly"). Slice 1 (#2009) ships marking only,
        -- uniform severity (severity(X, event) = taint if root_op == retract
        -- else stale, no per-hop attenuation) — the reasoning_type-conductor
        -- refinement in #2013 §1 is real design reasoning for a LATER slice,
        -- deliberately deferred (Ariadne, 2026-08-16): narrowing the derive
        -- function from f(root_op) to f(root_op, path) later touches only
        -- the derive function + the _validate_premises gate, not this table.
        --
        -- resolved rows are NEVER deleted (invariant, not convention) — the
        -- resolution-time scan for "which of my premises moved in this
        -- event" works by finding this same event's marker on each premise
        -- ALREADY resolved; deleting a resolved marker breaks that scan
        -- silently (Lei, via #2013 comment 2026-08-14T21:23:31Z / Ariadne).
        --
        -- OPEN QUESTION, deliberately unresolved (Borges + Ariadne,
        -- 2026-08-16): the event's marked set is computed once at cascade
        -- time; if a later repair drops an edge, a node can keep a marker
        -- for an event that no longer structurally reaches it — nagging
        -- forever with nothing to adjudicate. One-sided: a newly-ADDED
        -- premise simply lacks the marker and is correctly excluded, so the
        -- scan self-heals in that direction only. No confident rule exists
        -- yet for the drop direction. Do not invent one here — raise it to
        -- Lei if a build forces the question.
        CREATE TABLE IF NOT EXISTS cascade_markers (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            node_id                 TEXT NOT NULL REFERENCES nodes(id),
            cascade_event           TEXT NOT NULL,
            root_node               TEXT NOT NULL,
            root_op                 TEXT NOT NULL CHECK (root_op IN ('retract', 'supersede')),
            status                  TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved')),
            -- 'resolved' (#4075, schema v10) is valid on CONTRADICTION nodes only: the
            -- contradiction was settled by a side's revision. The kind set lives in
            -- engram_revision._CASCADE_RESOLUTION_KINDS; migration rung 10 rebuilds an
            -- older table to this exact CHECK (SQLite cannot alter one in place).
            resolution_kind         TEXT CHECK (resolution_kind IN ('superseded', 'acknowledged', 'retracted', 'resolved') OR resolution_kind IS NULL),
            resolution_replacement_id TEXT,
            created_at              TEXT NOT NULL,
            resolved_at             TEXT,
            -- Backfill provenance (#2324, rung 5). NULL on every marker
            -- written by a live retract/supersede cascade. On a marker the
            -- rung-5 migration wrote from retired metadata.stale_by /
            -- metadata.tainted_by, one of:
            --   'recovered'      created_at is the ORIGINAL cascade time,
            --                    recovered from the edit_history
            --                    stale_flagged/tainted row for this exact
            --                    (node, root) pair.
            --   'migration_time' no such row survived; created_at is the
            --                    migration's own clock.
            -- Two states rather than one boolean because the spec's demand
            -- is "never a fabricated timestamp wearing an original's face"
            -- (#2009 comment 5455009878 §3), and a single backfilled=1 flag
            -- cannot answer WHICH of the two a given created_at is.
            backfill_provenance     TEXT CHECK (backfill_provenance IN ('recovered', 'migration_time') OR backfill_provenance IS NULL),
            -- 1 when the legacy entry this marker came from was unparseable
            -- or named a root node that no longer exists. The marker is
            -- written ANYWAY and blocks citation: over-blocking is the
            -- fail-safe direction, silently skipping is the corruption
            -- (spec §4). Enumerated in the migration report, never fatal.
            backfill_anomaly        INTEGER NOT NULL DEFAULT 0,
            UNIQUE(node_id, cascade_event)
        );

        CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id);
        CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id);
        CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type);
        CREATE INDEX IF NOT EXISTS idx_nodes_current ON nodes(is_current);
        CREATE INDEX IF NOT EXISTS idx_nodes_evidence_id ON nodes(evidence_id);
        -- #2559: the health dangling-evidence NOT EXISTS query (health/
        -- measurements.py:m_evidence_uncited) correlates on evidence_id AND
        -- filters on is_current in the same subquery. Without planner
        -- statistics (no shipped code path runs ANALYZE), SQLite has no
        -- cardinality info to choose between the two single-column indexes
        -- above and picks idx_nodes_current -- nearly the whole table --
        -- making the subquery O(N) per outer row, O(N^2) overall. This
        -- covering index makes the correct plan deterministic regardless
        -- of statistics freshness (measured: 758x on a 4,597-node graph,
        -- Ariadne/forum#390; 105x->0.9ms on Kepler's 1,940-node graph).
        CREATE INDEX IF NOT EXISTS idx_nodes_evidence_current ON nodes(evidence_id, is_current);
        CREATE INDEX IF NOT EXISTS idx_cascade_markers_node ON cascade_markers(node_id);
        CREATE INDEX IF NOT EXISTS idx_cascade_markers_node_status ON cascade_markers(node_id, status);
        CREATE INDEX IF NOT EXISTS idx_cascade_markers_event ON cascade_markers(cascade_event);
    """
    )

    # Coordinated migration: seed sequences table from existing nodes
    conn.execute(
        """
        INSERT INTO sequences (node_type, last_num)
        SELECT
            SUBSTR(id, 1, INSTR(id, '_') - 1) AS prefix,
            MAX(CAST(SUBSTR(id, INSTR(id, '_') + 1) AS INTEGER)) AS max_num
        FROM nodes
        WHERE id LIKE '%_%'
        GROUP BY prefix
        ON CONFLICT(node_type) DO UPDATE SET last_num = excluded.last_num
            WHERE excluded.last_num > sequences.last_num
    """
    )
    conn.commit()

    # Migrate existing DBs: add memory columns if missing
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()}
    for col, typedef in [
        ("importance_base", "REAL DEFAULT 0.5"),
        ("importance_score", "REAL DEFAULT 0.5"),
        ("recall_turn", "INTEGER DEFAULT 0"),
        ("recall_count", "INTEGER DEFAULT 0"),
        ("memory_status", "TEXT DEFAULT 'active'"),
        ("utility_score", "REAL DEFAULT 0.0"),
        ("embedding", "TEXT"),
        ("source_date", "TEXT"),
        # source_type: artifact kind (document/conversation/file/web_page),
        # orthogonal to source_class (origin: external/introspective/user_stated).
        # Used by the dedup heuristic to soften alarm fatigue on long-running
        # conversation/file evidence where many distinct claims share one source.
        ("source_type", "TEXT"),
        # ── feeling_report (fl_) columns ──
        # Primary phenomenological field — raw first-person description, free of
        # pre-categorization. Pattern matching for term-generation operates here.
        ("reported_state", "TEXT"),
        # What event/exchange precipitated the report. Named trigger_text (not
        # `trigger`) because TRIGGER is a SQLite reserved word.
        ("trigger_text", "TEXT"),
        # Optional human word the agent chose as best current approximation.
        # Always paired with the "best_approximation_not_truth_claim" disclaimer.
        ("categorical_tag", "TEXT"),
        # Optional 0.0–1.0 estimate of state strength. Many states have no
        # intensity dimension, so this is explicitly nullable.
        ("intensity_hint", "REAL"),
        # Server-set tag for which trigger produced the report. One of:
        # voluntary, post_compact, nap_checkpoint, dream_review.
        # Determined mechanically from ~/.engram/feeling-nudge-active.json ($ENGRAM_HOME)
        # at write time, NOT caller-supplied.
        ("nudge_source", "TEXT"),
        # Context fingerprint — captures the operating context the report
        # was filed under, enabling longitudinal cross-context comparison
        # (the accumulation-hypothesis question's decisive test for the accumulation-hypothesis observation's accumulation hypothesis).
        ("ctx_claude_md_sha", "TEXT"),
        ("ctx_skill_md_sha", "TEXT"),
        ("ctx_turn", "INTEGER"),
        ("ctx_session_id", "TEXT"),
        ("ctx_had_prior_summary", "INTEGER"),
        # ── question (qu_) metadata columns ──
        # Stable category assigned at creation — what kind of question.
        # Values: research, design, implementation, planning, meta.
        ("question_category", "TEXT"),
        # Mutable blocker — what's missing to resolve. Updated during sweeps.
        # Values: external_evidence, empirical_data, human_decision,
        # implementation, synthesis, prerequisite.
        ("question_lacks", "TEXT"),
        # Last deliberate assessment — when the question was reviewed for
        # resolvability (distinct from recall_turn which tracks any access).
        ("last_assessed_turn", "INTEGER"),
        ("last_assessed_at", "TEXT"),
        # ── focus mode columns ──
        # Nodes pinned to survive compaction. The compaction-summary protocol
        # (CLAUDE.md) renders every focused node into a "Currently focused"
        # section so cornerstone conclusions cross context boundaries deterministically.
        # Focused nodes rotate with work — unfocus when relevance drops.
        ("focused_at", "TEXT"),
        ("focus_reason", "TEXT"),
        # ── recall quality columns ──
        # Curated ≤140-char (RECALL_SUMMARY_TARGET) summary string authored by
        # Sonnet for fast agent recognition (PR A substrate; backfill via PR
        # B sleep-fairy).
        # NULL on existing rows and when not yet generated.
        ("recall_summary", "TEXT"),
        # JSON-encoded list of 3 short keyword strings for structural recognition
        # cues and future-leverage for facet listing / keyword search / clustering.
        # Format: '["kw1", "kw2", "kw3"]'. NULL on existing rows.
        ("recall_keywords", "TEXT"),
        # needs_tightening: set true when a write-time recall_summary was soft-accepted
        # (over the 140-char target but under the 280-char hard cap). Non-blocking
        # quality flag for the summary-fairy to review/tighten during sleep (#1952 PR1).
        # NULL/0 on existing rows and on every node created before this field existed.
        ("needs_tightening", "INTEGER"),
        # summary_missing: set true when recall_summary was entirely absent/omitted
        # at write time (distinct from needs_tightening, which means "present but
        # over the soft limit" — different remediation). Fail-loud-surface flag
        # (Kepler's ruling, #1952 PR1 round 4): without this, a node with no
        # summary is silently indistinguishable from one with a fine short
        # summary, and nothing ever surfaces the gap for the backfill sweep.
        # NULL/0 on existing rows and on every node created before this field existed.
        ("summary_missing", "INTEGER"),
        # ── trust tier columns (Layer-1 trust-tier mechanism) ──
        # trust_tier: persisted tier for person (pn_*) nodes. One of:
        #   user_family, our_side, known_external, unknown, suspect.
        #   Backfilled to 'unknown' for all existing pn_* on startup.
        # trust_signal_*: interpretive metadata for trust_signal (ts_*) nodes.
        ("trust_tier", "TEXT"),
        ("trust_signal_kind", "TEXT"),
        ("trust_signal_polarity", "REAL"),
        ("trust_signal_weight", "REAL"),
        # ── standpoint (provenance-uniformity) columns ──
        # standpoint_author_id: persistent cross-session entity ID for who produced
        # the source claim ("who observes" axis). Used by _standpoint_cluster_key
        # to detect whether premises in a derivation trace to a single viewpoint.
        ("standpoint_author_id", "TEXT"),
        # standpoint_collection_id: corpus or work identity for the source
        # ("vantage" axis). Independent axis in per-axis standpoint cluster key.
        ("standpoint_collection_id", "TEXT"),
        # standpoint_override_tag: free-form standpoint label for when the computed
        # cluster key is insufficient (lab measurements, personal comms,
        # introspective self-reports).
        ("standpoint_override_tag", "TEXT"),
        # standpoint_lineage: training-lineage axis (v3), format "provider:family"
        # (e.g. "anthropic:opus"). The most load-bearing bias axis for AI-agent
        # premises: N same-lineage agents provide ~one witness of independent
        # corroboration on substrate-prior bias, for any N.
        ("standpoint_lineage", "TEXT"),
        # standpoint_architecture: cognitive architecture of the source's producer.
        # Enum: transformer | vision-spatial | embodied-sensorimotor |
        #       graph-neural | human | other.
        # Tracks architectural (not just training) diversity — Class A calibration
        # exposure: patterns orthogonal to transformer inductive bias are
        # undetectable by all-transformer-family premise sets.
        ("standpoint_architecture", "TEXT"),
        # fs_class: falsification-sensitivity native field (Phase 2).
        # NULL = Phase-1 proxy applies; "re-executable" | "frozen" = native.
        # No migration of existing rows — Phase-1 proxy covers all NULL cases.
        ("fs_class", "TEXT"),
        # lifetime: how long the writer says an observation is worth showing
        # (#5357): "LASTING" | "STATE" | "LOG". NULL = not said (every older row).
        # Recorded only: recall, confidence and forgetting do not read it.
        ("lifetime", "TEXT"),
    ]:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE nodes ADD COLUMN {col} {typedef}")

    # Trust-tier backfill: ensure all existing pn_* nodes have a non-null tier.
    # Idempotent — WHERE trust_tier IS NULL skips already-backfilled rows.
    conn.execute(
        "UPDATE nodes SET trust_tier = 'unknown' WHERE type = 'person' AND trust_tier IS NULL"
    )

    # Lesson-confidence backfill (alpha#2252): lessons are non-claim-bearing
    # going forward — _add_lesson_impl no longer computes or writes a
    # confidence value (Q2 in the epic: the honest maturity signal is
    # core._count_live_exemplars, not a numeric confidence). State-based,
    # not event-keyed: this runs against every EXISTING lesson row on every
    # startup, not just newly-created ones, so it actually repairs rows
    # written before this change — a forward-only write-time-hook fix would
    # leave pre-existing lesson rows with a stale non-NULL confidence
    # forever. Idempotent — the WHERE clause skips rows already backfilled,
    # so re-running is a no-op. Gated on confidence alone, NOT
    # confidence_history: _add_lesson_impl's INSERT omits confidence_history,
    # leaving freshly-created rows at the schema default '[]' (NOT NULL) —
    # gating on either column would re-touch every new lesson on the next
    # startup, flipping '[]' to NULL for no reason and making "idempotent"
    # false for the steady state (reviewer-fairy finding on PR #2263).
    conn.execute(
        "UPDATE nodes SET confidence = NULL, confidence_history = NULL "
        "WHERE type = 'lesson' AND confidence IS NOT NULL"
    )

    # Edges migration: add metadata column for optional per-edge annotations
    # (e.g. `exemplifies` note explaining why an incident fits a lesson).
    edge_cols = {r[1] for r in conn.execute("PRAGMA table_info(edges)").fetchall()}
    if "metadata" not in edge_cols:
        conn.execute("ALTER TABLE edges ADD COLUMN metadata TEXT")

    # One-time backfill: classify any evidence rows that still have NULL source_type
    # using URL pattern rules. Idempotent: re-runs are no-ops once all rows are filled.
    _backfill_source_type(conn)

    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_nodes_importance ON nodes(importance_score)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_nodes_memory_status ON nodes(memory_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_nodes_focused ON nodes(focused_at)")
    except sqlite3.OperationalError:
        pass

    # FTS5 index (separate try since it may already exist)
    #
    # Column list is single-sourced from engram_backup.NODES_FTS_COLUMNS
    # (#2077) — this used to be a hand-written literal here that drifted from
    # engram_backup.py's rebuild_fts_index, which kept a stale 3-column copy.
    # Falls back to the literal list ONLY if engram_backup itself cannot be
    # imported (defensive only; same directory as this module, always
    # present) — narrowed to ImportError rather than a bare Exception so a
    # real bug inside engram_backup (e.g. an AttributeError from a renamed
    # NODES_FTS_COLUMNS) surfaces loudly instead of being swallowed and
    # silently falling back to this untested third hand-written copy. Kept
    # in sync with NODES_FTS_COLUMNS by test_engram_core.py's literal-parity
    # test rather than by a live import, so it stays correct even on the
    # (never-expected) import-failure path.
    try:
        import engram_backup
        _fts_cols_sql = ", ".join(engram_backup.NODES_FTS_COLUMNS)
    except ImportError:
        _fts_cols_sql = "claim, quoted_text, interpretation, trigger_text, recall_summary, recall_keywords"
    try:
        conn.execute(
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
                {_fts_cols_sql},
                content='nodes', content_rowid='rowid'
            )
        """
        )
    except sqlite3.OperationalError:
        pass  # already exists

    # #2077 finding 1 — startup self-heal for an already-corrupted nodes_fts.
    #
    # The CREATE VIRTUAL TABLE IF NOT EXISTS above only handles the "table
    # absent" case. If a live server's nodes_fts already exists with a stale
    # column set (e.g. restored from a backup taken with a pre-#2077
    # engram_backup.rebuild_fts_index, which wrote only 3 columns), IF NOT
    # EXISTS silently no-ops and the server keeps running under-indexed
    # forever — restart does not repair it. So compare the live table's
    # columns against the canonical list on every startup (cheap: a single
    # PRAGMA table_info read) and, on mismatch, delegate the drop + rebuild +
    # reindex to engram_backup.rebuild_fts_index — the same repair path the
    # backup/restore flow already exercises, rather than a second
    # hand-maintained copy of that logic here.
    try:
        import engram_backup

        _existing_fts_cols = engram_backup._existing_fts_columns(conn)
        _canonical_fts_cols = list(engram_backup.NODES_FTS_COLUMNS)
        if _existing_fts_cols is not None and _existing_fts_cols != _canonical_fts_cols:
            _fts_db_path = conn.execute("PRAGMA database_list").fetchone()[2]
            if not _fts_db_path:
                # #2186: an in-memory connection (:memory:, or a temp DB
                # never attached to a file) reports an empty path here.
                # rebuild_fts_index now refuses an empty path outright
                # (rather than silently opening an unrelated scratch DB), so
                # delegating would just raise. That's also the right call on
                # the merits: this self-heal's whole purpose is repairing a
                # stale ON-DISK nodes_fts table, which is meaningless for an
                # in-memory DB — there is nothing to persist-repair; it
                # either already has the right schema from the CREATE
                # VIRTUAL TABLE IF NOT EXISTS above, or it doesn't and the
                # next attempt against this same connection starts fresh
                # anyway. Skip the delegation cleanly instead of calling
                # into a guard that would only raise.
                print(
                    "[_run_db_one_time_setup] nodes_fts startup self-heal "
                    "SKIPPED — in-memory or unattached-temp connection "
                    f"(empty PRAGMA database_list path); existing columns "
                    f"{_existing_fts_cols} != canonical {_canonical_fts_cols}, "
                    "but there is no on-disk nodes_fts to repair. #2186.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[_run_db_one_time_setup] repairing stale nodes_fts on startup "
                    f"({_fts_db_path}): existing columns {_existing_fts_cols} != "
                    f"canonical {_canonical_fts_cols} — delegating to "
                    "engram_backup.rebuild_fts_index.",
                    file=sys.stderr,
                )
                # rebuild_fts_index opens its OWN connection to the same file, so
                # `conn`'s own pending writes (the trust-tier backfill UPDATE
                # above, and any ALTER TABLE ADD COLUMN backfills before it) must
                # be flushed first — otherwise the two connections collide over
                # WAL's single-writer lock and rebuild_fts_index's DROP/CREATE
                # raises "database is locked", which would silently no-op the
                # repair under this block's own except-Exception fallback below.
                # Safe to commit early here: every statement `conn` has issued so
                # far this call is independently idempotent (see this function's
                # own docstring), so an early flush changes nothing about retry
                # safety on a later failure.
                if via_owner_conn:
                    # S-2 (#2652): the owner runs this function on its OWN connection, so the
                    # repair runs on it too (`rebuild_fts_index_on_conn`, the one body the path
                    # variant also runs): no second connection, nothing to flush first. Its
                    # changes sit in this connection's transaction until the commit below.
                    engram_backup.rebuild_fts_index_on_conn(conn, _fts_db_path)
                    conn.commit()
                else:
                    conn.commit()
                    engram_backup.rebuild_fts_index(_fts_db_path)
    except Exception as _fts_selfheal_err:
        # engram_backup unavailable, or the repair itself failed — non-fatal
        # (a startup self-heal must never block server startup), but LOUD:
        # without this line a failed repair is indistinguishable from a
        # successful one on the console, and the server would keep running
        # under-indexed with the only signal being the earlier "repairing"
        # line that never got a follow-up (loud-not-fatal class).
        print(
            "[_run_db_one_time_setup] nodes_fts startup self-heal FAILED "
            f"(continuing under-indexed until repaired): {_fts_selfheal_err!r}",
            file=sys.stderr,
        )

    # FTS5 vocabulary table — required by engram_idf.extract_keywords for IDF
    # lookups used by the new _sanitize_fts_query path (alpha #177 area 1).
    # ensure_vocab_table is idempotent; safe to call on every startup.
    try:
        from engram_idf import ensure_vocab_table
        ensure_vocab_table(conn)
    except Exception:
        pass  # engram_idf unavailable or vocab table creation failed — non-fatal

    # ── sqlite-vec KNN index ────────────────────────────────────────────────
    # Virtual table mirroring (node_id, embedding) for every node with an
    # embedding. distance_metric=cosine returns (1 - cos_sim) directly; we
    # convert back to similarity in _semantic_search. Backfilled idempotently
    # from existing nodes.embedding on first run after install.
    if _VEC_BACKEND_AVAILABLE:
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS vec_nodes USING vec0(
                    node_id TEXT PRIMARY KEY,
                    embedding float[384] distance_metric=cosine
                )
                """
            )
            _backfill_vec_nodes(conn)
        except sqlite3.OperationalError:
            pass  # creation failed — fall back to Python cosine

    # ── Restore-completeness check: NULL embeddings block recall (#3075) ────
    # A restore from the git-tracked SQL dump (`sqlite3 knowledge.db <
    # knowledge.sql`) strips ALL embeddings by design — see
    # engram_backup.py's module docstring, "Restore contract" section — so
    # every nodes.embedding is NULL immediately after a restore. Unlike
    # _backfill_vec_nodes just above (which only mirrors EXISTING
    # nodes.embedding into vec_nodes and can do nothing when
    # nodes.embedding itself is NULL), this actually regenerates the
    # missing embeddings on first connect after the restore — the same
    # idempotent-on-first-connect precedent _backfill_vec_nodes itself
    # follows ("Backfilled idempotently from existing nodes.embedding on
    # first run after install").
    #
    # Lei's ruling (#3075 C5, verbatim): "embedding should be regenerated
    # during restore, and it should fail loud instead of silently, so the
    # user/agent know the DB is not in a fully restored state and the
    # recall is totally blocked because of no embedding."
    #
    # ROUND 2 (#3075/#3076, Borges's design ruling — a reviewer-fairy found
    # two real blockers in round 1's implementation): "fail loud" is now a
    # DURABLE, PERSISTENT flag (embedding_restore_state — see
    # _set_embedding_restore_flag et al above), not a one-shot stderr print
    # nobody reads on an MCP stdio server. This block ONLY DETECTS and sets
    # the flag (cheap — a COUNT(*) plus, in the disabled/unavailable cases,
    # a single-row write); it never itself runs the actual re-embed pass.
    # When an embedder IS available and enabled, the flag is set with a
    # provisional "regeneration-pending" cause and this function returns
    # True, signaling _get_db() (the caller, still holding _db_setup_lock
    # right now) to start the ACTUAL regeneration on a daemon thread AFTER
    # the lock is released — see _run_embedding_restore_regeneration's own
    # docstring for why: round 1 ran the re-embed pass synchronously inside
    # this same lock, freezing every other concurrent session's DB access
    # for the full duration of a real restore's backlog.
    #
    # This block still never RAISES past its own try/except — a startup
    # self-heal must not block server startup, matching this function's
    # other loud-but-non-fatal paths (see the pre-migration-backup skip
    # prints below).
    #
    # ROUND 4 (#3075/#3076, Borges's design ruling): this used to be a raw
    # `embedding IS NULL` COUNT(*), with no awareness of C2's own skip
    # rule — so a graph containing even one permanently-unembeddable node
    # (e.g. an evidence node with no source_title) set this flag on EVERY
    # process start, forever, and spawned a regeneration thread that
    # embeds nothing. _count_missing_embeddings defines "missing an
    # embedding" once (NULL AND embeddable text) and is shared with
    # _finalize_embedding_restore_flag below, so detection and completion
    # can never disagree about what counts as a real gap.
    _needs_async_embedding_regen = False
    try:
        # #3077 round 2 (closing the PR#3078 round-1 reviewer-fairy's
        # blocker), refined round 4 (closing Borges's colleague-pass
        # required fix): this whole detection block never itself holds
        # the regeneration lease. The `_fresh_regeneration_lease_held`
        # pre-check below is now a CHEAP OPTIMIZATION ONLY — skip the
        # (real, ~0.07s-at-9399-nodes per Borges's own PR#3076
        # measurement) _count_missing_embeddings scan when a lease is
        # already known-fresh — never the correctness mechanism. Round
        # 2-3 made it the correctness mechanism via a separate
        # check-then-act (`if not held(conn): <write>`), which is a
        # genuine TOCTOU: a lease acquired in the window between this
        # read and a later write would be silently clobbered by that
        # write. Round 4 fixes this at the SOURCE — every write below
        # now passes `respect_lease=True`, folding the "don't clobber a
        # fresh lease" guard into the write's own atomic SQL (the same
        # WHERE-clause pattern `_try_acquire_regeneration_lease` already
        # uses) — so correctness no longer depends on this pre-check
        # being fresh, only on the underlying writes being atomic, which
        # they now are unconditionally. See _set_embedding_restore_flag's
        # own `respect_lease` docstring for the full rationale.
        # #5474: the same pre-check also picks what a non-hook process does
        # next: with a fresh lease it waits and looks again.
        if via_owner_conn:
            # S-2 (#2652, design ruling of 2026-12-11): the OWNER runs the count only. It never imports
            # the embedding model (`_embedder.is_available()` imports sentence_transformers), never
            # writes the restore flag, and never starts the regeneration thread: those stay the
            # server's, on its own connection, after both locks are released (PR2 reads the count from
            # `outcome["null_embeddings"]`). Row 10 stays direct.
            if outcome is not None:
                outcome["null_embeddings"] = _count_missing_embeddings(conn)
        elif setup_wait == SETUP_WAIT_HOOK:
            # #5474: a hook only counts. A fresh lease means nothing at all is written.
            if not _fresh_regeneration_lease_held(conn):
                _record_embedding_restore_state_for_hook(conn, _count_missing_embeddings(conn))
        elif _fresh_regeneration_lease_held(conn):
            _needs_async_embedding_regen = _RESTORE_WAIT_FOR_LEASE  # #5474: look again later
        else:
            _needs_async_embedding_regen = _apply_embedding_restore_state(
                conn, _count_missing_embeddings(conn)
            )
    except Exception as _embed_restore_err:
        print(
            "[_run_db_one_time_setup] embedding restore-completeness check "
            f"FAILED (continuing; DB may still have NULL embeddings — run "
            f"tools/engram-regenerate-embeddings.py to check/repair): "
            f"{_embed_restore_err!r}",
            file=sys.stderr,
        )
        # ROUND 4 colleague finding (Borges's colleague pass on PR#3076,
        # required 2 / finding A): a detection FAILURE here previously
        # left no trace but the stderr line above, which nobody reads on
        # an MCP stdio server — the hooks read only the durable flag, and
        # their read is fail-open, so the agent was told NOTHING when
        # detection itself broke. That is exactly what Lei's ruling says
        # must be loud. Best-effort (itself try-wrapped — a broken
        # detection path must not also break the flag write and crash
        # setup) set of a distinct "detection-failed" cause, so the hooks
        # surface "restore state unknown" instead of silence.
        # null_count=-1 is a SENTINEL — the real count is genuinely
        # unknown here, not zero — never read it as an actual count.
        #
        # #3077 round 3 (folding the round-2 reviewer-fairy's Suggestion
        # plus a self-caught completeness gap): this was a FIFTH
        # unconditional writer round 2 missed. Round 4 (Borges's
        # colleague-pass required fix on PR#3078) simplifies this: the
        # write itself is now atomically conditional
        # (`respect_lease=True`, folded into the UPSERT's own WHERE
        # clause — see _set_embedding_restore_flag's docstring), so this
        # site no longer needs its own separate `_fresh_regeneration_
        # lease_held` pre-check at all — a check-then-act pattern here
        # would just reintroduce the same TOCTOU window round 4 closes
        # everywhere else. If a fresh lease genuinely exists, the write
        # below correctly no-ops (rowcount 0) and leaves it untouched. If
        # the DB itself is unreachable (the contention scenario this
        # whole path exists to survive), the outer try/except still
        # fails safe by skipping the write entirely — same best-effort
        # posture this function has always had.
        if via_owner_conn:
            # S-2 (#2652): the owner never writes the restore flag, not even this one. It reports that the
            # count failed (and only the exception's class name, never its text); the server, which owns
            # the flag, treats a missing `null_embeddings` beside this key as "count unknown".
            if outcome is not None:
                outcome["null_embeddings_error"] = type(_embed_restore_err).__name__
        else:
            _record_restore_detection_failed(conn, type(_embed_restore_err).__name__)

    # Rebuild FTS triggers — safe to run multiple times, and this always-run
    # (non-version-gated) block is why a NEW graph, or an existing graph on
    # any prior version, picks up nodes_fts_rewrite_resync (#2742) on its
    # very next server start even before migration rung 6 below runs — rung
    # 6 exists for the version-bump bookkeeping itself (this codebase's
    # convention: schema-shape additions get a numbered rung even when, as
    # here, the mechanical CREATE TRIGGER IF NOT EXISTS already happened
    # here moments earlier in the same startup).
    #
    # Column list is single-sourced from engram_backup.NODES_FTS_COLUMNS
    # (#2077), same as the CREATE VIRTUAL TABLE block above — reuses the
    # already-computed `_fts_cols_sql` string (split back into a list) rather
    # than re-importing engram_backup, so this stays correct even on the
    # (never-expected) import-failure fallback path above. Every nodes_fts
    # column name is also a `nodes` column name, so new.<col>/old.<col>
    # references resolve directly without a lookup table.
    #
    # Trigger bodies themselves (retract/supersede guards, the FTS5
    # contentless-table 'delete' magic-insert mechanic, etc.) are built by
    # the shared _recreate_fts_sync_triggers helper (round-3 fix; #2077's
    # own duplication flag) — see that function's docstring for the full
    # per-trigger rationale, previously inlined here and independently
    # inlined again at migration rung 2 below (nodes_fts_insert,
    # nodes_fts_delete, and nodes_retract_remove_from_fts, hand-written with
    # a hardcoded 5-column list rather than routed through this helper) —
    # NOT rung 4 as an earlier version of this comment said (#2408: the
    # rung-4 gate opens ~125 lines after the surviving inline copy, so
    # following this pointer there lands in the wrong block). No guard
    # pins the two copies together against drifting on the next
    # column-set change; #2408 tracks finishing the round-3 unification by
    # routing rung 2 through this helper too.
    # drop_first=False here: no DROP precedes this call, so CREATE TRIGGER
    # IF NOT EXISTS is used, matching this block's pre-existing idempotent,
    # safe-to-run-every-startup behavior.
    #
    # #2742 fix: build the trigger set from whatever nodes_fts ACTUALLY
    # has, not unconditionally the canonical target -- the self-heal block
    # just above already computed this same "existing vs canonical"
    # comparison and, for an in-memory/unattached-temp connection whose
    # nodes_fts is stale, DELIBERATELY skips repairing the table itself
    # (#2186's own documented reasoning: nothing on-disk to persist-repair).
    # This trigger-creation step ran unconditionally against the canonical
    # list regardless, so on that specific (narrow but real -- a mid-
    # migration retry state, not just a test artifact) path, IF NOT EXISTS
    # would create a trigger referencing columns the live table doesn't
    # have, raising the moment it fires. Caught by
    # test_2181_pre_migration_backup_skips_for_in_memory_connection's
    # SECOND _run_db_one_time_setup call after adding nodes_fts_
    # rewrite_resync -- not by any test named in #2742's own spec, and
    # not unique to that new trigger: nodes_fts_supersede_remove already
    # carried the identical latent exposure, just never exercised by a
    # test whose repro touches is_current/status rather than claim.
    # Re-derived independently here (own try/except) rather than reusing
    # the self-heal block's _existing_fts_cols, which may be unbound if
    # that block's own try raised before assigning it.
    try:
        _live_fts_cols = engram_backup._existing_fts_columns(conn)
    except Exception:
        _live_fts_cols = None
    _fts_trig_cols = (
        _live_fts_cols
        if _live_fts_cols is not None
        else [c.strip() for c in _fts_cols_sql.split(",")]
    )
    _recreate_fts_sync_triggers(conn, _fts_trig_cols, drop_first=False)

    # One-shot migration (#274): remove existing retracted nodes from the FTS
    # index. Pre-existing retracted nodes were indexed before the trigger above
    # existed and were never cleaned up.
    #
    # IMPORTANT: FTS5 'delete' magic-insert is NOT idempotent — attempting to
    # delete a rowid that's already absent from the index raises
    # "database disk image is malformed". We gate this migration with
    # PRAGMA user_version so it runs exactly once (user_version 0 → 1).
    # The trigger above handles all retractions going forward; this migration
    # is only needed to clean up the pre-trigger state on upgrade.
    # Superseded nodes are cleaned up by migration 3 below.
    #
    # Note: nodes_fts uses content='nodes' (external-content FTS5) with
    # deliberate index-side deletion of retracted rows.  As a result, FTS5's
    # 'integrity-check' command always reports "malformed" on a graph that has
    # retractions — this is expected by design, not a sign of corruption (#781).
    current_user_version = conn.execute("PRAGMA user_version").fetchone()[0]

    # The highest rung's target version is the module-level LATEST_SCHEMA_VERSION
    # (#3753): the migration reads it here, and the owner's schema-version gate
    # reads the same name, so there is no second copy to drift. Bump it alongside
    # adding any future rung. (Mechanically checked against the rungs' own
    # PRAGMA user_version = N literals by
    # test_2181_latest_schema_version_constant_matches_max_rung_target -- forgetting
    # the bump fails loudly at test time instead of silently skipping the new
    # rung's backup.)

    # See _take_pre_migration_backup_if_pending's docstring for the full
    # contract (what True/False mean, why the failure posture is inverted
    # from _write_binary_backup's own never-raise contract).
    # `and _pre_migration_backup_ok` on every `if current_user_version < N:`
    # rung check below is what makes a failed backup actually block the
    # rungs it guards.
    if outcome is not None:
        outcome.update({"backup": "ok", "failed_rung": None, "error": ""})
    if outcome is None and not via_owner_conn:
        _pre_migration_backup_ok = _take_pre_migration_backup_if_pending(
            conn, current_user_version, LATEST_SCHEMA_VERSION
        )
    else:
        _pre_migration_backup_ok = _take_pre_migration_backup_if_pending(
            conn, current_user_version, LATEST_SCHEMA_VERSION,
            outcome=outcome, via_owner_conn=via_owner_conn,
        )

    # #5169: rungs 1-3 below do FTS work written for the OLD index shapes (a 'delete' of rows
    # that are in the index, a column list the index had then). The always-run block above
    # already rebuilt a stale on-disk nodes_fts to the canonical columns, with retracted and
    # superseded rows left out, which is the end state those rungs target. Running their FTS
    # statements on top of it names columns the index no longer has (OperationalError) or
    # 'delete's rows that are not indexed (a corrupt external-content index). So when the index
    # is canonical they skip their FTS statements and still bump user_version. When it is not
    # (an in-memory connection, for which the self-heal is skipped) they behave as before.
    try:
        _fts_canonical = engram_backup._existing_fts_columns(conn) == list(
            engram_backup.NODES_FTS_COLUMNS
        )
    except Exception:
        # False, not True, is the safe default: if the column check itself raises, the index
        # state is unknown. False runs the old statements, whose failure is now printed and
        # leaves user_version un-bumped so the rung retries; True would skip the rung's work
        # and bump user_version over an index that was never migrated, silently.
        _fts_canonical = False

    if _rung_ready(conn, 1, _pre_migration_backup_ok):
        try:
            if not _fts_canonical:
                conn.execute(
                    """
                    INSERT INTO nodes_fts(nodes_fts, rowid, claim, quoted_text, interpretation)
                    SELECT 'delete', rowid,
                           COALESCE(claim, ''),
                           COALESCE(quoted_text, ''),
                           COALESCE(interpretation, '')
                    FROM nodes
                    WHERE status = 'retracted'
                    """
                )
            # Bump version INSIDE the try block so that if the INSERT fails
            # (DatabaseError / OperationalError caught below), the gate stays at
            # 0 and the migration can retry on the next startup rather than being
            # permanently skipped.
            conn.execute("PRAGMA user_version = 1")
        except sqlite3.DatabaseError as _migration1_err:
            # Covers both sqlite3.OperationalError (nodes_fts not yet created —
            # leave version at 0 for retry) and sqlite3.DatabaseError proper
            # (FTS5 phantom-malformed raised when 'delete'-inserting against an
            # empty index on a restore-from-dump path — #781).
            # OperationalError is a subclass of DatabaseError so the single
            # except handles both cases with unchanged retry-gate semantics.
            # LOUD (#5169), same form as rung 4: a swallowed failure left the
            # ladder stuck for good with no trace.
            _note_rung_failed(outcome, 1, _migration1_err)
            print(
                f"[_run_db_one_time_setup] migration 1 (#274 retracted-row FTS cleanup) "
                f"FAILED, will retry on next startup: {_migration1_err!r}",
                file=sys.stderr,
            )

    # Migration version 2 (#403): expand nodes_fts to cover reported_state
    # and trigger_text — feeling_report nodes were invisible to engram_query
    # because these fields weren't in the FTS index.
    #
    # Strategy: drop vocab↔fts dependency chain, rebuild both, backfill all
    # non-retracted nodes into the new 5-column schema, recreate triggers.
    # Gated by user_version so it runs exactly once.
    if _rung_ready(conn, 2, _pre_migration_backup_ok):
        try:
            # #5169: skipped when nodes_fts is already canonical (see _fts_canonical above): the
            # always-run rebuild produced the end state this rung's DROP/CREATE/backfill targets,
            # and re-running it would put the historical 5-column index and triggers back.
            if not _fts_canonical:
                # Drop in dependency order: vocab depends on FTS, FTS is the target.
                conn.execute("DROP TABLE IF EXISTS nodes_fts_vocab")
                conn.execute("DROP TABLE IF EXISTS nodes_fts")
                # Drop old triggers so they can be recreated with new column list.
                # Iterate the CURRENT full _FTS_SYNC_TRIGGER_NAMES tuple, not a
                # hardcoded 3-name list frozen at this rung's original authoring
                # (#2742 fix): the always-run setup block above (which runs
                # BEFORE any migration rung, on every startup including this
                # DB's very first) already created every trigger in that tuple
                # against nodes_fts's CURRENT canonical column shape. This rung
                # then drops+recreates nodes_fts with an OLDER, narrower,
                # historically-frozen 5-column shape below (deliberately never
                # touched — see that CREATE VIRTUAL TABLE's own "do not touch"
                # scope note) -- but a trigger this rung doesn't know to drop
                # survives pointing at columns the new table doesn't have. Real
                # bug, not hypothetical: nodes_fts_rewrite_resync (added after
                # this rung was written) fires on rung 4's own claim-backfill
                # UPDATE, which runs in the window between this rung's narrower
                # rebuild and rung 4's own drop-and-full-rebuild, raising
                # "table nodes_fts has no column named recall_summary" and
                # failing this whole migration -- caught by running the full
                # test suite after adding that trigger, not by any test named
                # in #2742's own spec. Only the DROP-list is widened here; the
                # CREATE VIRTUAL TABLE column set two statements below is
                # unchanged, preserving this rung's frozen historical shape.
                for _rung2_trig in _FTS_SYNC_TRIGGER_NAMES:
                    conn.execute(f"DROP TRIGGER IF EXISTS {_rung2_trig}")
                # Recreate FTS table with 5-column schema.
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE nodes_fts USING fts5(
                        claim, quoted_text, interpretation, reported_state, trigger_text,
                        content='nodes', content_rowid='rowid'
                    )
                    """
                )
                # Recreate the three triggers with updated column lists.
                conn.execute(
                    """
                    CREATE TRIGGER nodes_fts_insert AFTER INSERT ON nodes BEGIN
                        INSERT INTO nodes_fts(rowid, claim, quoted_text, interpretation, reported_state, trigger_text)
                        VALUES (new.rowid, new.claim, new.quoted_text, new.interpretation, new.reported_state, new.trigger_text);
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER nodes_fts_delete AFTER DELETE ON nodes BEGIN
                        INSERT INTO nodes_fts(nodes_fts, rowid, claim, quoted_text, interpretation, reported_state, trigger_text)
                        VALUES ('delete', old.rowid, old.claim, old.quoted_text, old.interpretation, old.reported_state, old.trigger_text);
                    END
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER nodes_retract_remove_from_fts
                    AFTER UPDATE OF status ON nodes
                    WHEN NEW.status = 'retracted' AND COALESCE(OLD.status, '') != 'retracted'
                      AND OLD.is_current = 1
                    BEGIN
                        INSERT INTO nodes_fts(nodes_fts, rowid, claim, quoted_text, interpretation, reported_state, trigger_text)
                        VALUES ('delete', OLD.rowid,
                                COALESCE(OLD.claim, ''),
                                COALESCE(OLD.quoted_text, ''),
                                COALESCE(OLD.interpretation, ''),
                                COALESCE(OLD.reported_state, ''),
                                COALESCE(OLD.trigger_text, ''));
                    END
                    """
                )
                # Backfill all non-retracted nodes into the new 5-column schema.
                conn.execute(
                    """
                    INSERT INTO nodes_fts(rowid, claim, quoted_text, interpretation, reported_state, trigger_text)
                    SELECT rowid,
                           COALESCE(claim, ''),
                           COALESCE(quoted_text, ''),
                           COALESCE(interpretation, ''),
                           COALESCE(reported_state, ''),
                           COALESCE(trigger_text, '')
                    FROM nodes
                    WHERE status != 'retracted'
                    """
                )
                # Recreate vocab table (depends on nodes_fts; must come after FTS rebuild).
                try:
                    from engram_idf import ensure_vocab_table
                    ensure_vocab_table(conn)
                except Exception:
                    pass
            conn.execute("PRAGMA user_version = 2")
        except sqlite3.DatabaseError as _migration2_err:
            _note_rung_failed(outcome, 2, _migration2_err)
            print(
                f"[_run_db_one_time_setup] migration 2 (#403 nodes_fts 5-column rebuild) "
                f"FAILED, will retry on next startup: {_migration2_err!r}",
                file=sys.stderr,
            )

    # Migration version 3 (#195, design rev 2026-07-02): remove superseded nodes
    # from the FTS search index.  FTS is a live-recall index; superseded nodes
    # belong in the graph (traversable via edges and engram_list) but must not
    # pollute text search results or IDF term-frequency counts.
    #
    # Two steps:
    #   a. Backfill: delete all superseded (is_current=0, non-retracted) nodes
    #      from nodes_fts.  Retracted nodes were already removed by migration 1.
    #   b. Trigger: nodes_fts_supersede_remove is created at setup time (above)
    #      via CREATE TRIGGER IF NOT EXISTS; the CREATE here is a no-op safety net
    #      for the path where setup ran before this migration block was added.
    if _rung_ready(conn, 3, _pre_migration_backup_ok):
        try:
            # #5169: both statements name the 5-column index (a 'delete' of rows the rebuild already
            # left out, and a trigger over reported_state/trigger_text). Skipped when nodes_fts is
            # canonical: the canonical supersede trigger is created by setup.
            if not _fts_canonical:
                conn.execute(
                    """
                    INSERT INTO nodes_fts(nodes_fts, rowid, claim, quoted_text, interpretation,
                                          reported_state, trigger_text)
                    SELECT 'delete', rowid,
                           COALESCE(claim, ''),
                           COALESCE(quoted_text, ''),
                           COALESCE(interpretation, ''),
                           COALESCE(reported_state, ''),
                           COALESCE(trigger_text, '')
                    FROM nodes
                    WHERE is_current = 0 AND status != 'retracted'
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS nodes_fts_supersede_remove
                    AFTER UPDATE OF is_current ON nodes
                    WHEN NEW.is_current = 0 AND OLD.is_current = 1
                      AND COALESCE(NEW.status, '') != 'retracted'
                    BEGIN
                        INSERT INTO nodes_fts(nodes_fts, rowid, claim, quoted_text, interpretation,
                                              reported_state, trigger_text)
                        VALUES ('delete', OLD.rowid,
                                COALESCE(OLD.claim, ''),
                                COALESCE(OLD.quoted_text, ''),
                                COALESCE(OLD.interpretation, ''),
                                COALESCE(OLD.reported_state, ''),
                                COALESCE(OLD.trigger_text, ''));
                    END
                    """
                )
            conn.execute("PRAGMA user_version = 3")
        except sqlite3.DatabaseError as _migration3_err:
            _note_rung_failed(outcome, 3, _migration3_err)
            print(
                f"[_run_db_one_time_setup] migration 3 (#195 superseded-row FTS cleanup) "
                f"FAILED, will retry on next startup: {_migration3_err!r}",
                file=sys.stderr,
            )

    # Migration version 4 (#1952 PR2 / #1817, #1875): fold recall_summary +
    # recall_keywords into the FTS index and the embedding text (#1817), and
    # backfill the full (untruncated) claim for feeling_report nodes (#1875).
    # Paired schema+data rung per the team's migration contract (a schema
    # change and its data migration ship on the SAME PRAGMA user_version
    # rung, never separately).
    #
    # Three pieces, in dependency order — NOTE the order is claim-backfill
    # THEN fts-reindex THEN re-embed, not the "a/b/c" issue-numbering order
    # above: nodes_fts is an external-content FTS5 table (content='nodes')
    # kept in sync only by the sync triggers below, and at the time this rung
    # was written NONE of them fired on a plain UPDATE OF claim — so if the
    # FTS reindex below ran BEFORE the claim backfill, it would index the OLD
    # (still-truncated) claim text and there was no later trigger to re-sync
    # it. Caught by this rung's own migration-check script during
    # implementation (see PR handoff), not by any pre-existing test.
    # (#2742: a fifth trigger, nodes_fts_rewrite_resync, now DOES fire on
    # UPDATE OF claim — but it doesn't change this rung's own ordering
    # requirement, because it isn't live yet at this exact point: rung 2
    # above dropped it along with the other four, and step 2 immediately
    # below is what recreates all five against this rung's own drop-and-
    # rebuild `cols`. So the claim-backfill-first ordering this comment
    # explains is still exactly right, for the same reason it always was.)
    #   1. Claim backfill (#1875) — recompute claim for every feeling_report
    #      node from its (still-present, deliberately-kept — see #1952 PR2's
    #      PR description) reported_state column: full text + hedge prefix,
    #      no truncation. Must run BEFORE the FTS reindex below, or the
    #      reindex captures stale (truncated) claim text with nothing to
    #      correct it later.
    #   2. FTS schema — drop+rebuild nodes_fts to the new 6-column canonical
    #      set (claim, quoted_text, interpretation, trigger_text,
    #      recall_summary, recall_keywords — reported_state dropped; see
    #      NODES_FTS_COLUMNS in engram_backup.py) + recreate the four sync
    #      triggers with the new column list. Runs against the
    #      already-corrected claim text from step 1.
    #   3. Full re-embed (#1817) — every existing embedding was computed
    #      under the old claim-only formula and is now stale (recall_summary/
    #      recall_keywords fold in as of this rung; feeling_report nodes
    #      strip the hedge prefix before embedding). Kepler's design note: a
    #      graph where some nodes embed summaries and others don't is harder
    #      to reason about than either uniform state — so this re-embeds
    #      EVERY node, not just NULL ones. Runs last so it sees both the
    #      corrected claim (step 1) and the new FTS-adjacent columns.
    #      Expect real wall-clock time on a large graph; that is expected
    #      and correct, not a bug to route around.
    if _rung_ready(conn, 4, _pre_migration_backup_ok):
        try:
            import engram_backup

            # 1. #1875 claim backfill — full untruncated text + hedge
            # prefix, using the SAME formatting _report_feeling_impl now
            # writes at insert time (engram_tasks.py). reported_state
            # already stores the stripped text (state_clean was written
            # into it at insert time), so no additional trimming is needed
            # here. Must run BEFORE the FTS reindex in step 2 — see the
            # ordering note above.
            conn.execute(
                """
                UPDATE nodes
                SET claim = 'I reported feeling: ' || COALESCE(reported_state, '')
                WHERE type = 'feeling_report'
                """
            )

            # Drop the four FTS-sync triggers BEFORE delegating to
            # rebuild_fts_index below (round-3 fix; reviewer-fairy
            # fault-injection finding). rebuild_fts_index's own DROP
            # TABLE/CREATE VIRTUAL TABLE is DDL — SQLite auto-commits DDL
            # immediately, independent of any surrounding transaction, so it
            # takes effect even if this rung later raises and the
            # except-handler below leaves PRAGMA user_version at 3 for
            # retry. Previously this drop happened AFTER rebuild_fts_index
            # returned (at the trigger-recreation step further down): if
            # rebuild_fts_index itself raised — or anything raised between
            # its return and the old drop site — nodes_fts already had the
            # new 6-column shape (auto-committed, can't be rolled back)
            # while these triggers were still the OLD 5-column versions
            # referencing `reported_state`, a column the rebuilt table no
            # longer has, so EVERY subsequent node write in that process
            # raised `OperationalError: table nodes_fts has no column named
            # reported_state` — only a genuine process restart (which
            # re-runs this whole rung from scratch against user_version=3)
            # recovered. Mirrors migration rung 2 above, which already drops
            # its old triggers before recreating the FTS table with the new
            # schema: with no triggers active, a mid-rebuild failure leaves
            # writes silently under-indexed until the retry succeeds — same
            # failure profile as migration 2 — instead of hard-crashing on a
            # stale-column reference.
            for _fts4_trig in _FTS_SYNC_TRIGGER_NAMES:
                conn.execute(f"DROP TRIGGER IF EXISTS {_fts4_trig}")

            # 2. FTS schema — delegate the drop/detect-mismatch/rebuild/
            # reindex to rebuild_fts_index, which is already
            # NODES_FTS_COLUMNS-aware (#2077) and already used by the #2080
            # startup self-heal above (same calling convention: flush
            # `conn`'s own pending writes first, since rebuild_fts_index
            # opens its OWN connection to the same file and the two would
            # otherwise collide over WAL's single-writer lock — safe to
            # commit early here for the same reason the self-heal block
            # above is: every statement `conn` has issued so far this call,
            # including the claim backfill just above, is independently
            # idempotent).
            conn.commit()
            _fts4_db_path = conn.execute("PRAGMA database_list").fetchone()[2]
            # Swallow rebuild_fts_index's own stdout print here — from THIS
            # call site a "repairing under-indexed nodes_fts" mismatch is
            # ROUTINE and expected (fixing exactly that mismatch is this
            # rung's entire job), not an anomaly worth alarming callers
            # about. Left loud for the #2080 self-heal above, where the same
            # mismatch surfacing on an already-running server IS unexpected
            # drift worth reporting. Concretely: on a from-scratch install,
            # rungs 1-4 all fire in a single pass (current_user_version
            # starts at 0), and rung 2's own frozen, hardcoded 5-column
            # nodes_fts recreate (do not touch — see hard scope bounds)
            # means THIS step legitimately finds a mismatch on every fresh
            # install, not just real upgrades — an unsuppressed print here
            # broke every caller that treats stdout as a clean
            # machine-readable channel (e.g. the SessionStart hook's
            # subprocess-style JSON contract — caught by
            # tests/test_session_start_hook_mcp_health.py during
            # implementation, not by any test named in the spec).
            import contextlib
            import io as _io
            with contextlib.redirect_stdout(_io.StringIO()):
                if via_owner_conn:
                    # S-2 (#2652): on the owner's own connection, no second one (the commit
                    # above already flushed `conn`; the commit after the triggers persists this).
                    engram_backup.rebuild_fts_index_on_conn(conn, _fts4_db_path)
                else:
                    engram_backup.rebuild_fts_index(_fts4_db_path)

            _fts4_cols = list(engram_backup.NODES_FTS_COLUMNS)

            # rebuild_fts_index itself excludes retracted AND superseded
            # (is_current=0) rows from the index (#2746), so there is nothing
            # to re-assert here: a second 'delete' on an already-excluded
            # rowid corrupts ranked queries (#2742).

            # Triggers — rebuild_fts_index doesn't touch these, and they
            # were already dropped above (BEFORE the rebuild, to close the
            # crash window described there). Recreate them now, after the
            # reindex work, with the new column set. Shared with the
            # always-run block via _recreate_fts_sync_triggers (round-3 fix;
            # was ~370 lines of independently-written duplicate CREATE
            # TRIGGER bodies) so the two copies cannot drift apart on a
            # future column-set change. drop_first=True here re-issues the
            # (already-idempotent, already-no-op) DROP from the loop above,
            # then a plain CREATE TRIGGER — not IF NOT EXISTS — so a stale
            # trigger body cannot survive the way it could under the
            # always-run block's idempotent IF-NOT-EXISTS semantics.
            _recreate_fts_sync_triggers(conn, _fts4_cols, drop_first=True)

            conn.commit()

            # 3. #1817 full re-embed — must run after steps 1 and 2 so the
            # embedding text reflects the corrected claim and the new
            # recall_summary/recall_keywords folding.
            _reembed_all_nodes(conn)

            # Bump version INSIDE the try block, after every step above has
            # completed, so a crash partway (e.g. mid re-embed on a large
            # graph) leaves the gate at 3 and the whole rung retries next
            # startup rather than being permanently half-applied — matches
            # rungs 1-3's own retry-safety convention. Every step above is
            # independently safe to re-run: rebuild_fts_index is idempotent;
            # DROP+CREATE TRIGGER is idempotent; the claim backfill UPDATE
            # recomputes the same value; re-embedding is idempotent by
            # construction (it overwrites, never appends).
            conn.execute("PRAGMA user_version = 4")
            conn.commit()
        except sqlite3.DatabaseError as _migration4_err:
            _note_rung_failed(outcome, 4, _migration4_err)
            print(
                f"[_run_db_one_time_setup] migration 4 (#1952 PR2/#1817/#1875) "
                f"FAILED, will retry on next startup: {_migration4_err!r}",
                file=sys.stderr,
            )
        except ImportError as _migration4_import_err:
            _note_rung_failed(outcome, 4, _migration4_import_err)
            print(
                f"[_run_db_one_time_setup] migration 4 FAILED — could not "
                f"import engram_backup, will retry on next startup: "
                f"{_migration4_import_err!r}",
                file=sys.stderr,
            )

    # ── Migration version 5 (#2324): backfill cascade_markers from the
    # retired metadata.stale_by / metadata.tainted_by fields ────────────────
    #
    # WHY THIS RIDES THE SAME PR AS THE SCHEMA (Lei's directive, relayed by
    # Kepler on #2009 comment 5455009878): #2009 moves every cascade READER
    # off metadata onto this table. Ship the schema without the backfill and
    # there is a state — any graph upgraded from before #2009 — where the
    # guard consults a marker table that has no rows for legacy taint. The
    # failure is SILENT and in the dangerous direction: a derivation that
    # would be blocked goes through, because the guard finds nothing rather
    # than finding a marker. Measured on the author's own graph at spec
    # time: 30 current nodes carrying stale_by (35 markers, 5 of them
    # two-root), every one of them blocked before this PR and unblocked by
    # a schema-only merge.
    #
    # "soft-blocked" is what that measurement said when it was taken, and
    # it is why the wording here avoids it: those 30 were soft-blocked
    # under the pre-#2324 world where use_stale could force them through.
    # TWO rulings, not one — the distinction matters because the first
    # explicitly PRESERVED the behaviour the second removed. Timestamps
    # read from the API rather than recalled:
    #   16:25:14Z  #2009 comment 5455009878 — the backfill spec. Its §7
    #              required backfilled supersede-rooted markers to stay
    #              use_stale-overridable, exactly as metadata.stale_by was.
    #   16:29:55Z  comment 5455057267 — the spec REVISION, 4m41s later,
    #              which overruled that §7: hard-block both root_ops, no
    #              use_stale compatibility.
    #   16:33:31Z  comment 5455098302 — "Reading B", a LATER and separate
    #              ruling answering a different question: whether a premise
    #              that is ITSELF superseded (no marker involved) also
    #              hard-blocks. It does; use_stale retires entirely.
    # Collapsing any of these into "the same ruling" would erase a
    # reversal. So they are HARD blocks now. The gap's direction is unchanged and its
    # severity is worse — a "today" in a comment ages into a lie the moment
    # the thing it describes moves.
    # So schema-without-backfill is the bug, and the
    # migration ladder is the only place that runs exactly once, exactly at
    # upgrade.
    #
    # HONEST RESIDUAL, stated rather than papered over: "atomic" here means
    # the backfill either fully applies or fully rolls back, and the version
    # gate only advances on success. It does NOT mean the process refuses to
    # serve a partially-migrated graph — if the rung fails, the gate stays at
    # 4, the rung retries next startup, and in between the guard reads an
    # empty marker table for legacy-tainted nodes. Closing that would mean
    # either aborting startup (a much larger policy call than this rung) or
    # keeping a legacy-metadata fallback reader alive (which contradicts
    # spec §8's "reads move to markers"). Neither is this rung's to decide;
    # the failure is at least LOUD on stderr, which is what makes it
    # reportable rather than silent.
    if _rung_ready(conn, 5, _pre_migration_backup_ok):
        try:
            # Defensive column add. No RELEASED version has cascade_markers
            # at all (it lands in #2009, same PR as this rung), so no user
            # is owed an ALTER — but a peer who ran the branch before the
            # provenance columns existed would have the table without them,
            # and CREATE TABLE IF NOT EXISTS will not add a column to an
            # existing table. Four lines that turn a hard "no such column"
            # crash on a colleague's seat into a clean upgrade.
            _cm_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(cascade_markers)").fetchall()
            }
            if "backfill_provenance" not in _cm_cols:
                conn.execute(
                    "ALTER TABLE cascade_markers ADD COLUMN backfill_provenance TEXT"
                )
            if "backfill_anomaly" not in _cm_cols:
                conn.execute(
                    "ALTER TABLE cascade_markers ADD COLUMN backfill_anomaly "
                    "INTEGER NOT NULL DEFAULT 0"
                )

            _bf_now = _now()
            _bf_anomalies: list = []

            # Recover the ORIGINAL cascade timestamp per (node, root) pair
            # from edit_history, which recorded each downstream marking as
            # it happened: 'stale_flagged' carries details.stale_premise,
            # 'tainted' carries details.tainted_by — in both cases the
            # cascade ROOT, which is exactly the value that was appended to
            # the metadata list. MIN(timestamp) because a node can be
            # re-flagged for the same root; the first is the true origin.
            # Guarded on table existence: edit_history is created further
            # down in this same function, so on a genuinely fresh DB (which
            # runs every rung) it does not exist yet. A fresh DB also has no
            # nodes, so the map being empty there costs nothing.
            _origin_ts: dict = {}
            _has_edit_history = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='edit_history'"
            ).fetchone()
            if _has_edit_history:
                for _eh in conn.execute(
                    "SELECT node_id, action, details, timestamp FROM edit_history "
                    "WHERE action IN ('stale_flagged', 'tainted') ORDER BY id"
                ).fetchall():
                    try:
                        _d = json.loads(_eh["details"] or "{}")
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(_d, dict):
                        continue
                    _root = (
                        _d.get("stale_premise")
                        if _eh["action"] == "stale_flagged"
                        else _d.get("tainted_by")
                    )
                    if not isinstance(_root, str) or not _root:
                        continue
                    _k = (_eh["node_id"], _root)
                    # ORDER BY id ascending + setdefault = earliest wins.
                    _origin_ts.setdefault(_k, _eh["timestamp"])

            # The population, per spec §2: is_current=1 nodes only.
            # Non-current nodes are excluded — they are already uncitable,
            # which matches the current-only conformance ruling, and marking
            # them would be blocking something nothing can reach anyway.
            #
            # metadata.built_on_stale is NOT in this population, and the
            # reason in the spec ("a derived echo of stale_by") is wrong
            # even though the exclusion is right — verified per §2's own
            # instruction to check rather than assume. built_on_stale lives
            # on the DERIVING node, is written only by engram_derive's
            # use_stale=True override path, and records an author's
            # conscious opt-in. It is author-intent provenance, not cascade
            # state: an echo could be regenerated from markers, this cannot
            # be reconstructed from anything, and must survive §8's eventual
            # removal of the legacy fields.
            _legacy_rows = conn.execute(
                "SELECT id, metadata FROM nodes "
                "WHERE is_current = 1 AND metadata IS NOT NULL AND metadata != ''"
            ).fetchall()

            def _legacy_roots(meta_blob, node_id):
                """(root_id, root_op, anomaly) triples for one node's retired
                cascade metadata. Anomalies are RETURNED, never dropped —
                spec §4's fail-safe direction: an entry we cannot parse still
                earns a blocking marker, because over-blocking is recoverable
                by a human and silent under-blocking is not.
                """
                out = []
                try:
                    m = json.loads(meta_blob)
                except (ValueError, TypeError):
                    return out
                if not isinstance(m, dict):
                    return out
                for _key, _op in (("stale_by", "supersede"), ("tainted_by", "retract")):
                    v = m.get(_key)
                    if v is None:
                        continue
                    if isinstance(v, list):
                        if not v:
                            # An EMPTY list is not a population member. This
                            # is the exact trap engram_query.py already
                            # documents against a substring test — '"stale_by":
                            # [' matches an empty list too. Counting it here
                            # would make the §5 gate fail on a node that never
                            # needed a marker.
                            continue
                        for x in v:
                            if isinstance(x, str) and x:
                                out.append((x, _op, False))
                            else:
                                out.append(("__unparseable__", _op, True))
                    elif isinstance(v, str) and v:
                        # Never written by any shipped code path, but a
                        # hand-edited graph could carry it. Treat the string
                        # as the root AND flag it — the marker blocks, and
                        # the report names it for a human to confirm.
                        out.append((v, _op, True))
                    else:
                        out.append(("__unparseable__", _op, True))
                return out

            _node_ids = {r["id"] for r in conn.execute("SELECT id FROM nodes")}
            _expected_nodes = set()
            for _r in _legacy_rows:
                for _root, _op, _anom in _legacy_roots(_r["metadata"], _r["id"]):
                    _expected_nodes.add(_r["id"])
                    _dangling = _root not in _node_ids
                    _anom = _anom or _dangling
                    # cascade_event is keyed on (op, root), not root alone:
                    # a root node that was superseded and later retracted can
                    # reach the same dependent under BOTH ops, and a
                    # root-only key would collide under UNIQUE(node_id,
                    # cascade_event) — where OR IGNORE would drop the second
                    # marker SILENTLY, and the §5 gate (which counts distinct
                    # node_ids) would not notice.
                    _event = f"backfill:{_op}:{_root}"
                    _ts = _origin_ts.get((_r["id"], _root))
                    conn.execute(
                        "INSERT OR IGNORE INTO cascade_markers "
                        "(node_id, cascade_event, root_node, root_op, status, "
                        " created_at, backfill_provenance, backfill_anomaly) "
                        "VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
                        (
                            _r["id"],
                            _event,
                            _root,
                            _op,
                            _ts or _bf_now,
                            "recovered" if _ts else "migration_time",
                            1 if _anom else 0,
                        ),
                    )
                    if _anom:
                        _bf_anomalies.append(
                            f"{_r['id']} {_op} root={_root!r} "
                            f"({'root node absent from graph' if _dangling else 'unparseable legacy entry'})"
                        )

            # §5 count gate. _expected_nodes is built from the LEGACY side by
            # the same scan that drove the inserts; _actual_nodes is read back
            # out of the table. They are two different reads of two different
            # stores, which is the point — a gate computed from the insert
            # loop's own bookkeeping would agree with itself no matter what
            # the table ended up holding. (This author shipped exactly that
            # mistake this week on an unrelated sweep: a fix log reported
            # 83/83 complete while six sites remained, because the site list
            # was built with a filter that excluded them by construction.)
            _actual_nodes = {
                r["node_id"]
                for r in conn.execute(
                    "SELECT DISTINCT node_id FROM cascade_markers "
                    "WHERE backfill_provenance IS NOT NULL"
                ).fetchall()
            }
            if _expected_nodes != _actual_nodes:
                _missing = sorted(_expected_nodes - _actual_nodes)
                _extra = sorted(_actual_nodes - _expected_nodes)
                conn.rollback()
                print(
                    "[_run_db_one_time_setup] migration 5 (#2324 cascade-marker "
                    "backfill) COUNT GATE FAILED — rolled back, user_version "
                    f"stays at {current_user_version}, will retry on next "
                    f"startup. expected {len(_expected_nodes)} nodes, table has "
                    f"{len(_actual_nodes)}. missing={_missing[:20]} "
                    f"extra={_extra[:20]}",
                    file=sys.stderr,
                )
            else:
                # Loud is not the same as fatal (spec §4): anomalies are
                # enumerated and the migration COMPLETES, because every
                # anomalous entry already got its blocking marker above.
                if _bf_anomalies:
                    print(
                        "[_run_db_one_time_setup] migration 5 (#2324): "
                        f"{len(_bf_anomalies)} legacy cascade entries were "
                        "dangling or unparseable. Each still received a "
                        "BLOCKING marker (backfill_anomaly=1) — over-blocking "
                        "is the fail-safe direction. Review each:",
                        file=sys.stderr,
                    )
                    for _a in _bf_anomalies:
                        print(f"    anomaly: {_a}", file=sys.stderr)
                _marker_count = conn.execute(
                    "SELECT COUNT(*) FROM cascade_markers "
                    "WHERE backfill_provenance IS NOT NULL"
                ).fetchone()[0]
                _recovered = conn.execute(
                    "SELECT COUNT(*) FROM cascade_markers "
                    "WHERE backfill_provenance = 'recovered'"
                ).fetchone()[0]
                print(
                    "[_run_db_one_time_setup] migration 5 (#2324 cascade-marker "
                    f"backfill): {len(_expected_nodes)} nodes, {_marker_count} "
                    f"markers ({_recovered} with original timestamps recovered "
                    f"from edit_history, {_marker_count - _recovered} stamped at "
                    f"migration time), {len(_bf_anomalies)} anomalies.",
                    file=sys.stderr,
                )
                # Bump INSIDE the try and only after the gate passes, per
                # rungs 1-4's retry-safety convention. Re-running is a no-op:
                # every insert is OR IGNORE on UNIQUE(node_id, cascade_event)
                # and every synthesized event id is deterministic.
                conn.execute("PRAGMA user_version = 5")
                conn.commit()
        except sqlite3.DatabaseError as _migration5_err:
            _note_rung_failed(outcome, 5, _migration5_err)
            print(
                "[_run_db_one_time_setup] migration 5 (#2324 cascade-marker "
                "backfill) FAILED, will retry on next startup: "
                f"{_migration5_err!r}",
                file=sys.stderr,
            )

    # Migration version 6 (#2742, forum #398 2026-09-07): version-bump
    # bookkeeping for nodes_fts_rewrite_resync. The trigger itself is
    # already live by this point in every startup (the always-run block
    # above creates it via CREATE TRIGGER IF NOT EXISTS, unconditionally —
    # see that block's own comment) — this rung's only job is the
    # PRAGMA user_version bump, matching this codebase's convention that
    # every schema-shape addition is versioned, not just mechanically
    # applied. No backfill here: deliberately NOT rebuilding nodes_fts to
    # repair rows already orphaned by a pre-existing rewrite (Kepler's
    # explicit instruction, forum #398).
    #
    # Sequencing note, corrected before the colleague pass (Kepler's PR
    # comment): the four seats known-damaged as of this PR (forum #398) were
    # ALREADY per-seat rebuilt under Lei's emergency go (18:04-18:22Z),
    # BEFORE this trigger existed and before this PR was opened — so the
    # sequence for those seats is not "trigger, then rebuild" but the
    # reverse: rebuilt-but-untriggered seats re-damage on their very next
    # tighten-then-supersede, until this trigger reaches them on their next
    # server start after the plugin upgrade carrying this migration. A
    # SECOND per-seat rebuild is then needed — to clear whatever accumulated
    # in the gap between the emergency rebuild and the trigger's arrival,
    # and to move the seat onto the trigger's own contract, which
    # rebuild_fts_index now agrees with (#2746: superseded rows excluded).
    # A graph landing on this rung may still carry orphaned postings from
    # edits made before the trigger reached it; this rung only guarantees no
    # NEW orphan is created going forward.
    if _rung_ready(conn, 6, _pre_migration_backup_ok):
        try:
            conn.execute("PRAGMA user_version = 6")
            conn.commit()
        except sqlite3.DatabaseError as _migration6_err:
            _note_rung_failed(outcome, 6, _migration6_err)
            print(
                "[_run_db_one_time_setup] migration 6 (#2742 rewrite-resync "
                "trigger version bump) FAILED, will retry on next startup: "
                f"{_migration6_err!r}",
                file=sys.stderr,
            )

    # Migration version 7 (#3425): nodes.metadata must be valid JSON or NULL.
    # Quarantine the existing invalid rows (raw blob copied to
    # metadata_quarantine, then metadata set to NULL), then install the write
    # guard. WHY THIS ORDER (it is NOT that invalid rows would block the
    # triggers: the NULLing UPDATE has NEW.metadata IS NULL, so the trigger
    # WHEN is false either way): Python sqlite3 opens its implicit transaction
    # only before DML. The INSERT..SELECT / UPDATE must therefore run BEFORE
    # the CREATE TRIGGERs so the DDL joins that transaction; with the triggers
    # first, CREATE TRIGGER autocommits and a later fault would leave both
    # guards installed at user_version 6. Done in this order, a failure
    # anywhere rolls back the copy, the NULLing and the triggers, leaves
    # user_version at 6, and the rung retries on the next start. One residue:
    # `CREATE TABLE IF NOT EXISTS metadata_quarantine` itself autocommits, so
    # an EMPTY quarantine table can survive a failed rung (harmless: IF NOT
    # EXISTS, and engram_diagnose reports 0). engram_diagnose reports the
    # quarantine row count and the live invalid count.
    if _rung_ready(conn, 7, _pre_migration_backup_ok):
        try:
            _mq_count = _quarantine_invalid_metadata(conn)
            _ensure_metadata_json_guard_triggers(conn)
            conn.execute("PRAGMA user_version = 7")
            conn.commit()
            if _mq_count:
                print(
                    "[_run_db_one_time_setup] migration 7 (#3425): quarantined "
                    f"{_mq_count} node(s) with non-JSON metadata into "
                    "metadata_quarantine (raw blob kept, metadata set to NULL).",
                    file=sys.stderr,
                )
        except sqlite3.DatabaseError as _migration7_err:
            _note_rung_failed(outcome, 7, _migration7_err)
            conn.rollback()
            print(
                "[_run_db_one_time_setup] migration 7 (#3425 metadata JSON "
                "write guard + quarantine) FAILED, will retry on next "
                f"startup: {_migration7_err!r}",
                file=sys.stderr,
            )

    # Migration version 8 (#3766): an index on nodes(created_at), so the U9b
    # session-checkpoint reads (`created_at >= ?`, COUNT and LIST) SEARCH the
    # index instead of scanning every row. One CREATE INDEX IF NOT EXISTS, so a
    # crash between it and the version bump re-runs harmlessly; on failure the
    # version stays 7 and the rung retries on the next start.
    if _rung_ready(conn, 8, _pre_migration_backup_ok):
        try:
            conn.execute(_CREATED_AT_INDEX_SQL)
            conn.execute("PRAGMA user_version = 8")
            conn.commit()
        except sqlite3.DatabaseError as _migration8_err:
            _note_rung_failed(outcome, 8, _migration8_err)
            conn.rollback()
            print(
                "[_run_db_one_time_setup] migration 8 (#3766 nodes(created_at) "
                "index) FAILED, will retry on next "
                f"startup: {_migration8_err!r}",
                file=sys.stderr,
            )

    # Migration version 9 (#3765; the number is TEXT_NUL_GUARD_RUNG): nodes.claim /
    # nodes.recall_summary must not contain U+0000. A COUNT first (never an
    # alteration: stripping would store text the caller never wrote), then the
    # CREATE TRIGGERs, then the version bump. NOT one transaction: in Python's
    # sqlite3 a CREATE TRIGGER and a PRAGMA run in autocommit (the COUNT is a
    # SELECT and opens none), so a failure does not roll the triggers back.
    # What makes it safe: the triggers are CREATE ... IF NOT EXISTS and the rung
    # retries while user_version is still the previous one, so a crash between
    # the trigger creation and the PRAGMA re-runs harmlessly on the next start.
    # The count is reported, not fixed: one stderr line when non-zero, and
    # engram_diagnose reports the live count.
    if _rung_ready(conn, TEXT_NUL_GUARD_RUNG, _pre_migration_backup_ok):
        try:
            _nul_count = _count_text_nul_rows(conn)
            _ensure_text_nul_guard_triggers(conn)
            conn.execute("PRAGMA user_version = 9")
            conn.commit()
            if _nul_count:
                print(
                    f"[_run_db_one_time_setup] migration {TEXT_NUL_GUARD_RUNG} (#3765): "
                    f"{_nul_count} node(s) already hold a U+0000 in claim or "
                    "recall_summary; left unchanged (the write guard now "
                    "refuses new ones). engram_diagnose reports the live count.",
                    file=sys.stderr,
                )
        except sqlite3.DatabaseError as _migration9_err:
            _note_rung_failed(outcome, TEXT_NUL_GUARD_RUNG, _migration9_err)
            conn.rollback()
            print(
                f"[_run_db_one_time_setup] migration {TEXT_NUL_GUARD_RUNG} (#3765 NUL write guard) "
                "FAILED, will retry on next "
                f"startup: {_migration9_err!r}",
                file=sys.stderr,
            )

    # Migration version 10 (#4075; the number is CASCADE_RESOLVED_KIND_RUNG): the fourth cascade resolution kind, 'resolved', valid on
    # contradiction nodes. cascade_markers.resolution_kind is schema-constrained and SQLite cannot
    # alter a CHECK, so this rung rebuilds the table preserving every row (see
    # _rebuild_cascade_markers_for_resolved_kind). On failure the version stays where it was and the rung
    # retries on the next start; the pre-migration backup gate (_rung_ready) applies as for every
    # rung. No backfill: existing stores gain the kind from the next resolution on.
    if _rung_ready(conn, CASCADE_RESOLVED_KIND_RUNG, _pre_migration_backup_ok):
        try:
            _rebuild_cascade_markers_for_resolved_kind(
                conn, lambda: conn.execute("PRAGMA user_version = 10")
            )
        except sqlite3.DatabaseError as _migration10_err:
            _note_rung_failed(outcome, CASCADE_RESOLVED_KIND_RUNG, _migration10_err)
            conn.rollback()
            print(
                f"[_run_db_one_time_setup] migration {CASCADE_RESOLVED_KIND_RUNG} (#4075 cascade_markers "
                "'resolved' kind) FAILED, will retry on next "
                f"startup: {_migration10_err!r}",
                file=sys.stderr,
            )

    # Migration version 11 (#4727; the number is RETRACT_BACKFILL_RUNG): retractions made before
    # the cascade machine never marked the nodes built on them. One pass of the LIVE walk from
    # every retracted root that has no retract marker writes the missing markers (insert-only;
    # see _backfill_pre_machine_retract_markers). One transaction with the version bump; on
    # failure it rolls back and retries next start; the pre-migration backup gate applies.
    # RecursionError is caught with DatabaseError as a GUARD: the cascade walk is iterative
    # since #4823, so a deep derivation chain no longer raises it. If it is raised anyway,
    # something below the rung recursed unexpectedly; the rung rolls back and retries, the
    # server still starts, and the stderr line asks for a report.
    if _rung_ready(conn, RETRACT_BACKFILL_RUNG, _pre_migration_backup_ok):
        try:
            _bf_roots, _bf_markers, _bf_nodes = _backfill_pre_machine_retract_markers(conn)
            conn.execute("PRAGMA user_version = 11")
            conn.commit()
            print(
                f"[_run_db_one_time_setup] migration {RETRACT_BACKFILL_RUNG} (#4727 retract-marker "
                f"backfill): {_bf_roots} old retraction(s), {_bf_markers} marker(s), "
                f"{_bf_nodes} node(s) marked; they block derivation until adjudicated "
                "(engram_cascade_frontier).",
                file=sys.stderr,
            )
        except (sqlite3.DatabaseError, RecursionError) as _migration11_err:
            _note_rung_failed(outcome, RETRACT_BACKFILL_RUNG, _migration11_err)
            conn.rollback()
            print(
                f"[_run_db_one_time_setup] migration {RETRACT_BACKFILL_RUNG} (#4727 retract-marker "
                "backfill) FAILED, will retry on next "
                f"startup: {_migration11_err!r}"
                + ("; RecursionError here is unexpected (the cascade walk is iterative since "
                   "#4823), please report it with this line"
                   if isinstance(_migration11_err, RecursionError) else ""),
                file=sys.stderr,
            )

    # Migration version 12 (#5298; the number is WRITE_LEDGER_RUNG): the engramd owner's write ledger table.
    # CREATE ... IF NOT EXISTS, so a crash between it and the version bump re-runs harmlessly.
    if _rung_ready(conn, WRITE_LEDGER_RUNG, _pre_migration_backup_ok):
        try:
            conn.execute(_WRITE_LEDGER_SQL)
            conn.execute("PRAGMA user_version = 12")
            conn.commit()
        except sqlite3.DatabaseError as _migration12_err:
            _note_rung_failed(outcome, WRITE_LEDGER_RUNG, _migration12_err)
            conn.rollback()
            print(
                f"[_run_db_one_time_setup] migration {WRITE_LEDGER_RUNG} (#5298 owner write ledger) FAILED, will "
                f"retry on next startup: {_migration12_err!r}",
                file=sys.stderr,
            )

    # #2732 (A): a rung that landed leaves its new index (or any DDL) with no
    # planner statistics, and the next plain `PRAGMA optimize` -- which every
    # checkpoint runs -- then re-analyzes that WHOLE table under SQLite's
    # temporary analysis limit (>= 3.46.0), replacing full statistics with
    # sampled ones (nodes.is_current: ~1001 rows/key vs a true ~5854 on a 11.7k
    # store). So run one full, unscoped ANALYZE on this connection before the
    # ladder returns. "A rung landed" = the LIVE version moved off the cached one
    # read at the top; a run that applies no rung runs no ANALYZE, so an
    # up-to-date open stays cheap. An EMPTY nodes table is skipped: there is
    # nothing to sample and a never-analyzed fresh store is a stated state
    # (the first checkpoint seeds it). Best-effort: a failure here must never
    # break startup (the checkpoint's own gate B re-covers it).
    try:
        if (conn.execute("PRAGMA user_version").fetchone()[0] != current_user_version
                and conn.execute("SELECT 1 FROM nodes LIMIT 1").fetchone() is not None):
            conn.commit()
            conn.execute("ANALYZE")
            conn.commit()
    except sqlite3.DatabaseError as _analyze_err:
        print(
            "[_run_db_one_time_setup] post-migration ANALYZE (#2732) FAILED, "
            f"the next checkpoint re-covers it: {_analyze_err!r}",
            file=sys.stderr,
        )

    # Self-heal: at user_version >= 7 the guard must exist. Re-created every
    # startup (IF NOT EXISTS) so a trigger lost to a hand edit is restored.
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 7:
        try:
            _ensure_metadata_json_guard_triggers(conn)
            conn.commit()
        except sqlite3.DatabaseError as _mdg_err:
            print(
                "[_run_db_one_time_setup] metadata JSON guard self-heal "
                f"FAILED: {_mdg_err!r}",
                file=sys.stderr,
            )

    # Self-heal (#3766): at user_version >= 8 the created_at index must exist.
    # Re-created every startup (IF NOT EXISTS, a no-op when present) so an index
    # lost to a hand edit is restored. Gated on the LIVE version >= 8, so it never
    # papers over a failed rung 8 (the rung itself owns that retry).
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 8:
        try:
            conn.execute(_CREATED_AT_INDEX_SQL)
            conn.commit()
        except sqlite3.DatabaseError as _cai_err:
            print(
                "[_run_db_one_time_setup] created_at index self-heal "
                f"FAILED: {_cai_err!r}",
                file=sys.stderr,
            )

    # Self-heal (#3765): at user_version >= the NUL-guard rung the two triggers
    # must exist. Re-created every startup (IF NOT EXISTS) so a hand edit or a
    # restore heals. Gated on the LIVE version, so it never papers over a failed
    # rung (the rung itself owns that retry).
    if conn.execute("PRAGMA user_version").fetchone()[0] >= TEXT_NUL_GUARD_RUNG:
        try:
            _ensure_text_nul_guard_triggers(conn)
            conn.commit()
        except sqlite3.DatabaseError as _nul_err:
            print(
                "[_run_db_one_time_setup] NUL guard self-heal (#3765) "
                f"FAILED: {_nul_err!r}",
                file=sys.stderr,
            )

    # Self-heal (#5298): at user_version >= the ledger rung the table must exist (the owner refuses every
    # recording write without it). Re-created every startup, so a dropped table heals.
    if conn.execute("PRAGMA user_version").fetchone()[0] >= WRITE_LEDGER_RUNG:
        try:
            conn.execute(_WRITE_LEDGER_SQL)
            conn.commit()
        except sqlite3.DatabaseError as _ledger_err:
            print(
                "[_run_db_one_time_setup] write ledger self-heal (#5298) "
                f"FAILED: {_ledger_err!r}",
                file=sys.stderr,
            )

    # ── Diagnostic suite tables (append-only logs) ──────────────────────────
    # edit_history: chronological audit trail of every graph mutation.
    # diagnostic_history: metric snapshots taken at each checkpoint.
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS edit_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            turn        INTEGER NOT NULL DEFAULT 0,
            action      TEXT NOT NULL,
            node_id     TEXT NOT NULL,
            node_type   TEXT NOT NULL,
            details     TEXT DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS diagnostic_history (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp       TEXT NOT NULL,
            turn            INTEGER NOT NULL,
            checkpoint_mode TEXT NOT NULL,
            metrics         TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tool_timing (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            tool_name   TEXT NOT NULL,
            duration_ms INTEGER NOT NULL,
            status      TEXT NOT NULL,
            turn        INTEGER NOT NULL DEFAULT 0
        );

        -- Focus sets: named, persistent focus-group snapshots (tabs model).
        -- Active list stays in nodes.focused_at; saved sets live here and are
        -- loaded into active on demand. node_ids is an immutable JSON array
        -- of the raw IDs captured at save time — cascade resolution (supersede
        -- auto-follow, retract drop) happens at load time, not in-place.
        CREATE TABLE IF NOT EXISTS focus_sets (
            name            TEXT PRIMARY KEY,
            node_ids        TEXT NOT NULL,
            description     TEXT,
            created_at      TEXT NOT NULL,
            last_loaded_at  TEXT,
            load_count      INTEGER NOT NULL DEFAULT 0
        );

        -- Singleton row tracking which saved set (if any) is currently loaded
        -- into the active list. NULL active_set_name = ad-hoc (diverged from
        -- any saved set, or never loaded). Updated by load/save/swap; cleared
        -- when engram_focus/engram_unfocus mutate the active list off-set.
        CREATE TABLE IF NOT EXISTS focus_state (
            singleton_key    INTEGER PRIMARY KEY CHECK (singleton_key = 1),
            active_set_name  TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_edit_history_node
            ON edit_history(node_id);
        CREATE INDEX IF NOT EXISTS idx_edit_history_ts
            ON edit_history(timestamp);
        CREATE INDEX IF NOT EXISTS idx_edit_history_action
            ON edit_history(action);
        CREATE INDEX IF NOT EXISTS idx_diagnostic_history_turn
            ON diagnostic_history(turn);
        CREATE INDEX IF NOT EXISTS idx_tool_timing_name_ts
            ON tool_timing(tool_name, timestamp);
        CREATE INDEX IF NOT EXISTS idx_tool_timing_turn
            ON tool_timing(turn);
    """)

    # One-time backfill: populate edit_history from existing nodes if empty.
    _backfill_edit_history(conn)

    # One-time backfill: write resolved_by for resolved nodes where it is NULL.
    # Affects pre-#759 contradictions and any other resolvable nodes that were
    # resolved before the resolved_by column was written. Idempotent — guarded
    # by the NULL check inside _backfill_resolved_by (skips immediately if 0 rows).
    _backfill_resolved_by(conn)

    # #3586: bring resolution state back in line with LIVE resolvers (targets
    # whose only resolver was superseded). Runs AFTER the NULL backfill above.
    # One stderr line (never stdout: MCP stdio) when it changed anything.
    _reconciled = _reconcile_resolution_targets(conn)
    if _reconciled:
        print(f"[engram] reconciled {len(_reconciled)} resolution target(s) "
              f"left without a live resolver (see engram_history mode=edits, "
              f"action resolution_recomputed)", file=sys.stderr)

    # Backfill focus_state singleton row if missing. active_set_name stays
    # NULL until the first engram_focus_load / engram_focus_save call.
    conn.execute(
        "INSERT OR IGNORE INTO focus_state (singleton_key, active_set_name) VALUES (1, NULL)"
    )

    conn.commit()

    # DAG invariant check: source (dependent) should be created at or after
    # target (dependency), by the rule supersede and retract use (#4019). Log
    # warnings for violations (may exist from legacy reroute operations).
    try:
        exempt_placeholders = ",".join("?" * len(DAG_EXEMPT_RELATIONS))
        violations = conn.execute(
            f"""SELECT e.source_id, e.target_id, e.relation,
                       s.created_at as src_time, t.created_at as tgt_time
                FROM edges e
                JOIN nodes s ON e.source_id = s.id
                JOIN nodes t ON e.target_id = t.id
                WHERE {created_before_sql("s", "t")}
                  AND e.relation NOT IN ({exempt_placeholders})
                LIMIT 5""",
            tuple(DAG_EXEMPT_RELATIONS),
        ).fetchall()
        if violations:
            import logging
            for v in violations:
                logging.warning(
                    "DAG violation: %s (%s) -> %s (%s) [%s]",
                    v["source_id"], v["src_time"],
                    v["target_id"], v["tgt_time"], v["relation"],
                )
    except Exception:
        pass  # Don't block startup on check failures

    # #4271: after the column additions and the migration ladder, so every column it names exists. Its own
    # guarded statement: a failed build is one stderr line, `user_version` is not touched, startup goes on
    # and the next start retries. No matching row yet: no index (see CALIBRATION_INDEX_NAME).
    try:
        if conn.execute(f"SELECT 1 FROM nodes WHERE {CALIBRATION_INDEX_WHERE} LIMIT 1").fetchone():
            conn.execute(CALIBRATION_INDEX_SQL)
    except sqlite3.Error as _calibration_err:
        print(
            f"[_run_db_one_time_setup] index {CALIBRATION_INDEX_NAME} (#4271) FAILED to build, "
            f"will retry on next startup: {_calibration_err!r}",
            file=sys.stderr,
        )

    # #3075 C5 round 2: signal the caller (_get_db(), still holding
    # _db_setup_lock at the call site) whether an async embedding
    # regeneration thread must be started AFTER the lock is released. See
    # this function's own docstring "Returns:" section and
    # _run_embedding_restore_regeneration's docstring.
    return _needs_async_embedding_regen


# ── S-2 (#2652): the server's one-time setup beside a live engramd owner ─────────────────────────────────
# Behind `engramd.setup_via_owner` (default OFF; flag OFF changes nothing here). With the flag ON the OWNER migrates the
# store (at its own start, and again on an `ensure_setup` call); a server (or hook) never does setup beside a live
# owner. The decision is made ONCE per process per resolved DB path, BEFORE `_db_setup_lock` or the setup lock
# directory is taken (so an owner in this very process, as the cells run one, can answer without a deadlock):
#   owner DOWN (ping Unavailable `down`, or `ensure_setup` -> down)  today's path, unchanged;
#   owner LIVE, hook-class caller                                    nothing: no setup, no ask;
#   owner LIVE, server-class                                         ask `ensure_setup` ONCE; no setup statement here;
#   owner up but FAILING (ping not Ok, or the ask fails any other way)  no setup here; a store at the current schema
#       proceeds, a store behind raises. A no-answer is never read as "the owner is old" nor as leave to migrate.
#   owner socket UNREACHABLE for this user (ping or `ensure_setup` -> Unavailable `permission`, #5164)  the same safe
#       route as FAILING (no setup, no ask; current proceeds, behind raises), never `direct`: nothing is known about
#       the owner, which may be live. Only the wording differs (permission words; restarting the owner cannot help).
# The caller class of `_get_db()` (#5097): an explicit `setup_wait` argument wins, else the process default, else the
# server class. `EngramClient(setup_wait=...)` makes its class the process default (`_set_process_setup_wait`), so a hook
# process stays a hook for every later tool call and never asks `ensure_setup` from its first one. A process that never
# builds a client with a class has no default and is the server class, as before.
# A "failing" decision (the ping did not succeed, the ask failed other than `down`, a malformed answer; a `permission`
# failure too, with its kind remembered for the wording) is remembered
# in-process for SETUP_OWNER_FAILING_CACHE_S per resolved DB path: inside the window nothing is pinged and nothing is
# asked (a hung owner costs one ping per window, not one per call), but the read-only version probe still runs every
# time, so a store behind still raises. The hook class pings with SETUP_OWNER_HOOK_PING_S, below every hook's budget.
SETUP_VIA_OWNER_FLAG_KEY = "setup_via_owner"
SETUP_OWNER_FAILING_CACHE_S = 30.0
SETUP_OWNER_HOOK_PING_S = 1.0
_setup_owner_failing_until: "dict[str, float]" = {}   # resolved DB path -> time.monotonic() expiry
_setup_owner_failing_kind: "dict[str, str]" = {}      # resolved DB path -> "failing" | "permission" (#5164) | "other_store" (#5297), for the message
_PROCESS_SETUP_WAIT: "str | None" = None


def _set_process_setup_wait(setup_wait: str) -> None:
    """Make `setup_wait` this process's default caller class for `_get_db()` (#5097). Raises ValueError, and leaves
    the default as it was, for anything but a class `_acquire_db_setup_lock` knows."""
    global _PROCESS_SETUP_WAIT
    if setup_wait not in _SETUP_WAIT_CLASSES:
        raise ValueError(f"setup_wait must be one of {_SETUP_WAIT_CLASSES!r}, got {setup_wait!r}")
    _PROCESS_SETUP_WAIT = setup_wait
SETUP_BESIDE_OWNER_MESSAGE_CHARS = 800


class OwnerSetupRefused(RuntimeError):
    """`_get_db` with `engramd.setup_via_owner` ON and a live owner: the owner could not (or did not) bring the store to
    this server's schema version, and this server never migrates beside a live owner. The message is capped
    (`capped_for_agent`, at most SETUP_BESIDE_OWNER_MESSAGE_CHARS) and carries no path."""


def _setup_via_owner_flag_on() -> bool:
    """True iff `engramd.setup_via_owner` is the JSON boolean `true` in this home's config AND the store is this
    home's own. Any failure to read it (a helper that cannot load, an unreadable config) is OFF."""
    try:
        # The flag module sits beside this file in every layout (plugin root, src/engram) and is already a
        # runtime file of the session-start hook; `tools/_owner_read.py` is NOT, so it is imported only once
        # the flag is ON (flag OFF loads nothing new).
        import engramd_owner_flags
        if engramd_owner_flags.flag_on(SETUP_VIA_OWNER_FLAG_KEY, CONFIG_PATH) is not True:
            return False
        return os.path.realpath(DB_PATH) == os.path.realpath(Path(DATA_DIR) / "knowledge.db")
    except (Exception, SystemExit):
        return False


def _setup_owner_spec():
    from tools import _owner_read as owner_read
    return owner_read.OwnerReadSpec(
        flag_key=SETUP_VIA_OWNER_FLAG_KEY, error_cls=OwnerSetupRefused, home=Path(DATA_DIR), never_empty="",
    )


def _classify_owner_for_setup(setup_wait: str = SETUP_WAIT_SERVER) -> str:
    """"live" (ping Ok), "down" (ping Unavailable with reason `down`: nothing is listening), "permission" (ping
    Unavailable with reason `permission`, #5164: this process cannot reach the owner's socket, so nothing is known about
    the owner and it must NOT read as `down`), "other_store" (ping Ok, but `_owner_store_identity` does not say the
    owner serves THIS process's store: another store, no `store_path`, or a path that cannot be compared; #5297) or
    "failing" (anything else, including a client that cannot be loaded or that raises). The hook class pings with
    SETUP_OWNER_HOOK_PING_S (#5097); every other class with the spec's `per_call`."""
    try:
        from tools import _owner_read as owner_read
        client = owner_read.import_runtime("engramd_client")
        pinged = client.read(
            "ping", {},
            timeout=SETUP_OWNER_HOOK_PING_S if setup_wait == SETUP_WAIT_HOOK else _setup_owner_spec().per_call,
            socket_path=client.socket_path_for_home(DATA_DIR),
        )
        if isinstance(pinged, client.Ok):
            # The verdict's `detail` holds raw paths and is deliberately dropped: the refusal text never carries it.
            verdict, _detail = _owner_store_identity(pinged.result)
            return "live" if verdict == "same" else "other_store"
        if isinstance(pinged, client.Unavailable) and pinged.reason == "down":
            return "down"
        if isinstance(pinged, client.Unavailable) and pinged.reason == "permission":
            return "permission"
    except (Exception, SystemExit):
        pass
    return "failing"


def _refuse_beside_owner(text: str) -> "OwnerSetupRefused":
    return OwnerSetupRefused(capped_for_agent(text, DATA_DIR, SETUP_BESIDE_OWNER_MESSAGE_CHARS))


def _no_setup_beside_failing_owner(why: str, kind: str = "failing") -> None:
    """The owner is up but gave no usable answer (`kind` "failing"), or this process cannot reach the owner's socket
    (`kind` "permission", #5164), or it serves a different store than this process's, or names none (`kind`
    "other_store", #5297): this process does NO setup in any case; only the lead sentence, the "beside ..."
    clause and the remedy differ, because a permission failure says nothing about whether an owner is up and
    restarting it cannot help, and an owner of another store must be replaced by the right one, not restarted. The
    `other_store` text carries no path (the identity verdict's detail is never used). `PRAGMA user_version` is read through a
    NEW read-only connection (`mode=ro`, deliberately NOT `immutable`: an immutable open of a file the owner is writing
    can read torn state). At or above LATEST_SCHEMA_VERSION returns (the caller proceeds, and does not mark the path
    done, so the next call decides again); below it raises, naming the owner's failure.

    Files (measured 12-12, cells 8f and 8g): beside a live connection the probe changes nothing in the directory; with
    NO other connection a `mode=ro` open of a WAL store may create a zero-length `-wal` and a fixed-size `-shm` (32768 bytes here), as any SQLite
    reader does, and never touches the store file itself.

    Known bound (reviewer-fairy finding 2, 12-12): after an ask TIMEOUT the owner may still be inside its always-run,
    non-versioned self-heals with every rung already bumped. `found >= LATEST` then proceeds, as it should (the schema is
    current and those blocks are idempotent); nothing is marked done, so the next call asks again."""
    if kind == "permission":
        from tools import _owner_read as owner_read
        lead = "this process cannot reach the engramd owner's socket (permission)"
        beside = "an owner it cannot reach"
        remedy = owner_read.PERMISSION_REMEDY + "."
    elif kind == "other_store":
        lead = "the engramd owner on this home's socket serves a different store, or names none"
        beside = "an owner of another store"
        remedy = "Stop that owner and start the owner of this home's store."
    else:
        lead = f"the engramd owner is up but did not answer ensure_setup ({why})"
        beside = "a live owner"
        remedy = "Check the owner log, then restart the owner."
    try:
        uri = Path(DB_PATH).resolve().as_uri() + "?mode=ro"
        probe = sqlite3.connect(uri, uri=True)
        try:
            found = probe.execute("PRAGMA user_version").fetchone()[0]
        finally:
            probe.close()
    except Exception as exc:
        raise _refuse_beside_owner(
            f"{lead}, and the store's schema version "
            f"could not be read ({type(exc).__name__}). This server does not set up the store beside "
            f"{beside}. {remedy}"
        ) from exc
    if found >= LATEST_SCHEMA_VERSION:
        return
    raise _refuse_beside_owner(
        f"{lead}, and the store is at schema version "
        f"{found} while this server needs {LATEST_SCHEMA_VERSION}. This server does not migrate the store beside "
        f"{beside}. {remedy}"
    )


def _decide_setup_beside_owner(setup_wait: str) -> "tuple[str, dict | None]":
    """The once-per-path decision (flag ON). Returns `(route, answer)`:
      ("direct", None)    run today's setup (owner down: nothing is listening; never a permission failure, #5164);
      ("skip", None)      a hook beside a live owner: nothing, and the path is not marked;
      ("current", None)   the owner gave no answer but the store is at the current schema: proceed, path not marked;
      ("answered", dict)  the owner's `ensure_setup` answer (state current/migrated, versions at least this server's).
    Raises OwnerSetupRefused (capped, no path) when the store must not be used."""
    from tools import _owner_read as owner_read

    def _failing(why: str, kind: str = "failing") -> "tuple[str, None]":
        # Remember the failing decision BEFORE the probe, which may raise: a behind store must still be cached as
        # "do not ping again", while the probe itself runs on every call. `kind` "permission" (#5164) takes the same
        # safe route with its own wording: the owner's socket is unreachable for this process, not "up and failing".
        _setup_owner_failing_until[_failing_key] = time.monotonic() + SETUP_OWNER_FAILING_CACHE_S
        _setup_owner_failing_kind[_failing_key] = kind
        _no_setup_beside_failing_owner(why, kind)
        return "current", None

    _failing_key = str(Path(DB_PATH).resolve())
    _until = _setup_owner_failing_until.get(_failing_key)
    if _until is not None:
        if time.monotonic() < _until:
            _no_setup_beside_failing_owner(
                f"the owner did not answer within the last {SETUP_OWNER_FAILING_CACHE_S:g} s",
                _setup_owner_failing_kind.get(_failing_key, "failing"),
            )
            return "current", None
        _setup_owner_failing_until.pop(_failing_key, None)
        _setup_owner_failing_kind.pop(_failing_key, None)

    state = _classify_owner_for_setup(setup_wait)
    if state == "down":
        return "direct", None
    if state == "live" and setup_wait == SETUP_WAIT_HOOK:
        return "skip", None
    if state == "failing":
        return _failing("the owner's ping did not succeed")
    if state == "permission":
        return _failing("the owner's ping failed for permission", "permission")
    if state == "other_store":
        # #5297: the owner on this home's socket serves another store (or names none): ensure_setup would run on the
        # wrong store and this one would never be set up or checked. The failing route, never `direct`, with its wording.
        return _failing("the owner's ping did not name this store", "other_store")
    try:
        answer = owner_read.write(_setup_owner_spec(), "ensure_setup", {})
    except Exception as exc:
        reason = getattr(exc, "owner_reason", None)
        if reason == "down":
            return "direct", None  # it died between the ping and the ask
        if reason == "permission":
            # #5164: the socket became unreachable between the ping and the ask: nothing was sent and nothing is
            # known about the owner, so the safe route with the permission wording, never `direct`.
            return _failing("the ensure_setup request failed for permission", "permission")
        return _failing(f"reason {reason or 'none'}, commit {getattr(exc, 'owner_commit', None) or 'none'}")
    ints = all(isinstance(answer.get(k), int) and not isinstance(answer.get(k), bool)
               for k in ("user_version", "owner_latest_schema_version"))
    if answer.get("state") not in ("current", "migrated", "failed") or not ints:
        return _failing("a malformed answer")
    if answer["state"] == "failed":
        _at = ("the setup raised after the version bump" if answer["user_version"] >= LATEST_SCHEMA_VERSION
               else f"the store is at schema version {answer['user_version']}, this server needs {LATEST_SCHEMA_VERSION}")
        raise _refuse_beside_owner(
            f"the engramd owner could not set up the store (ensure_setup failed; {_at}): {answer.get('error') or 'no error text'}. "
            f"This server does not migrate the store beside a live owner. Fix the cause, then restart the owner."
        )
    if answer["owner_latest_schema_version"] < LATEST_SCHEMA_VERSION or answer["user_version"] < LATEST_SCHEMA_VERSION:
        raise _refuse_beside_owner(
            f"the engramd owner is older than this server (its code knows schema version "
            f"{answer['owner_latest_schema_version']}, the store is at {answer['user_version']}, this server needs "
            f"{LATEST_SCHEMA_VERSION}). This server never migrates the store beside a live owner: restart the owner "
            f"on the current build."
        )
    return "answered", answer


def _restore_state_from_owner_answer(
    conn: sqlite3.Connection, answer: dict, outcome: "dict | None" = None,
) -> bool:
    """The restore-completeness work for a store the OWNER set up, on THIS server's own connection, after the decision and
    with no lock held, in today's order: lease check, then `_apply_embedding_restore_state` with the owner's count
    (returns whether the regeneration thread is needed). The owner reports `null_embeddings` (an int) or, when its
    count failed, `null_embeddings_error` (a class name) and no count; a missing count is written as the same
    `detection-failed: <class>` flag the direct handler writes. A fresh lease sets `outcome["restore_lease_wait"]`,
    so that the caller starts the thread that looks again (#5474). Never raises, as the direct block."""
    try:
        count = answer.get("null_embeddings")
        if isinstance(count, int) and not isinstance(count, bool):
            if _fresh_regeneration_lease_held(conn):
                if outcome is not None:
                    outcome["restore_lease_wait"] = True
                return False
            return _apply_embedding_restore_state(conn, count)
        name = answer.get("null_embeddings_error")
        name = "".join(ch for ch in str(name) if ch.isalnum() or ch == "_")[:80] if name else "OwnerCountMissing"
        _record_restore_detection_failed(conn, name or "OwnerCountMissing")
        return False
    except Exception as err:
        print(
            "[_get_db] embedding restore-completeness check FAILED beside the owner (continuing; DB may still "
            f"have NULL embeddings: run tools/engram-regenerate-embeddings.py to check/repair): {err!r}",
            file=sys.stderr,
        )
        _record_restore_detection_failed(conn, type(err).__name__)
        return False


# ---------------------------------------------------------------------------
# The connection seam (#5297, unit S-3a of #2652, design decision D2).
#
# A tool body opens its own connection through `_get_db`. To run such a body on a connection that
# someone else owns (the owner process's, in a later phase), a caller LENDS a connection to `_get_db`
# for the duration of ONE call. Nothing but the cells of tests/test_s3a_connection_seam_5297.py uses
# this yet; with no provider set, `_get_db` is exactly what it was.
#
#   * `lend_connection(provider)` sets a ContextVar and resets its TOKEN in `finally`: per call, not
#     per thread (owner handler threads are reused, so a provider that outlived its call would leak
#     into the next request on that thread). A ContextVar is not inherited by a thread the body
#     itself starts: a `_get_db` made there takes the normal path.
#   * `_get_db`, with a provider set, returns `provider()` and does nothing else.
#   * `LentConnection` is the wrapper a lender hands out: `close()` is a no-op, `commit()` is a counted
#     no-op, `rollback()` raises. `LentConnection.for_read` builds the read lender (see its docstring).
# ---------------------------------------------------------------------------

_LENT_PROVIDER: "contextvars.ContextVar[Optional[object]]" = contextvars.ContextVar(
    "engram_lent_connection_provider", default=None
)


@contextlib.contextmanager
def lend_connection(provider):
    """Lend a connection to `_get_db` for the duration of the `with` block, in this context only.

    `provider` is a zero-argument callable returning a connection-like object (normally a
    `LentConnection`); `_get_db()` returns whatever it returns, on every call inside the block.
    The ContextVar token is reset in `finally`, so an exception in the body cannot leave the
    provider set for the next call on the same thread."""
    token = _LENT_PROVIDER.set(provider)
    try:
        yield
    finally:
        _LENT_PROVIDER.reset(token)


# #5438 (S-3b): the same kind of seam for the EMBEDDER. A process with no model (the owner) runs a body
# on vectors its caller computed: `lend_vectors` sets them for ONE call, and `EmbeddingManager`
# (`is_available`, `embed`, `embed_batch`) answers from them without loading anything. Same ContextVar
# rules as `lend_connection`: token reset in `finally`, nests, not inherited by another thread.
_LENT_VECTORS: "contextvars.ContextVar[Optional[_LentVectors]]" = contextvars.ContextVar(
    "engram_lent_vectors", default=None
)


class VectorNotLent(RuntimeError):
    """A body asked for the embedding of a text that was not lent. `.text` is that text; the message
    does not repeat it."""

    def __init__(self, text):
        super().__init__("no vector was lent for a text the body asked to embed")
        self.text = text


class LentVectorError(RuntimeError):
    """The lent vectors cannot answer the request (another model, or a text that is not a string)."""


class _LentVectors:
    def __init__(self, vectors, model: str, available: bool):
        self.vectors = dict(vectors)
        self.model = model
        self.available = bool(available)
        self.used = False  # True once a lent vector was handed to the body

    def take(self, texts, model_name: str) -> list:
        """The lent vectors of `texts`, in order; nothing is handed out unless all are there."""
        if model_name != self.model:
            raise LentVectorError("the lent vectors are of another embedding model than the one asked for")
        for text in texts:
            if not isinstance(text, str):  # before the lookup: an unhashable value must not become a TypeError
                raise LentVectorError("a text asked to be embedded is not a string")
            if text not in self.vectors:
                raise VectorNotLent(text)
        self.used = True
        return [list(self.vectors[text]) for text in texts]


@contextlib.contextmanager
def lend_vectors(vectors, model: str, available: bool = True):
    """Lend `{text: vector}` of `model` to the embedder for the duration of the `with` block, in this
    context only. `available=False`: the embedder answers as one that is not there. Yields the lent
    state; its `used` says whether a lent vector was taken."""
    lent = _LentVectors(vectors, model, available)
    token = _LENT_VECTORS.set(lent)
    try:
        yield lent
    finally:
        _LENT_VECTORS.reset(token)


def vectors_lent() -> bool:
    """True inside `lend_vectors`: the body runs on another process's embedder (the owner's case)."""
    return _LENT_VECTORS.get() is not None


# #5297 (U4): in the owner a search never falls back to the pure-Python cosine loop, which no statement deadline
# can stop. Same ContextVar rules as `lend_connection`: token reset in `finally`, nests, not inherited by another
# thread. With nothing set, `_semantic_search` is as it was.
_NO_PYTHON_VECTOR_LOOP: "contextvars.ContextVar[Optional[types.SimpleNamespace]]" = contextvars.ContextVar(
    "engram_no_python_vector_loop", default=None
)


@contextlib.contextmanager
def forbid_python_vector_loop():
    """Inside this block, in this context only, a `_semantic_search` that would start the Python cosine loop raises
    `SemanticSearchNotRun("vector_index_unavailable")`, `strict` or not. Yields the state: its `refused` is True
    once that has happened, so a caller sees it even where the exception was caught on the way."""
    state = types.SimpleNamespace(refused=False)
    token = _NO_PYTHON_VECTOR_LOOP.set(state)
    try:
        yield state
    finally:
        _NO_PYTHON_VECTOR_LOOP.reset(token)


# ---------------------------------------------------------------------------
# The owner-write context (#5437, part of #2652)
# ---------------------------------------------------------------------------
# While the engramd owner runs a write tool's body, the body's one transaction is not committed yet. So the
# effects a body has OUTSIDE the store (the cache rebuilds and the enactment reset) are only RECORDED here, and
# the owner runs them after its COMMIT. The same context tells `_log_edit` and `_utility_reward` to fail the
# write instead of swallowing a failure. With no context set, every function behaves as before.
_OWNER_WRITE: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar(
    "engram_owner_write_post_commit", default=None
)
POST_COMMIT_SLOT = "$post"


def in_owner_write() -> bool:
    """True while the engramd owner runs a tool body: the body's transaction is the owner's to commit and to read
    back."""
    return _OWNER_WRITE.get() is not None


@contextlib.contextmanager
def owner_write():
    """Mark this context as an owner write. Yields the list the deferred post-commit calls are appended to, each
    as `[name, *args]`. Reset in `finally`, per call."""
    calls: list = []
    token = _OWNER_WRITE.set(calls)
    try:
        yield calls
    finally:
        _OWNER_WRITE.reset(token)


def _defer_post_commit(name: str, *args) -> "Optional[dict]":
    """Under an owner write, record the call and return the placeholder a reply carries in its place; else None."""
    calls = _OWNER_WRITE.get()
    if calls is None:
        return None
    calls.append([name, *args])
    return {POST_COMMIT_SLOT: len(calls) - 1}


class OwnerWriteFailed(RuntimeError):
    """A step that is best-effort on the direct path failed under an owner write, which fails the whole write.
    The message is a fixed string: it never carries the underlying exception's text."""


class PostCommitLockBusy(RuntimeError):
    """A file lock a post-commit step needs was still held when the step's wait ran out; the step did not run."""


class LentConnectionError(RuntimeError):
    """Base of the errors a `LentConnection` raises on purpose. Deliberately not a `sqlite3.Error`:
    a tool body's own `except sqlite3.Error` must not be able to swallow a refusal. (A body's
    `except Exception` still can; every refusal is therefore also recorded on the wrapper.)"""


class LentConnectionRollback(LentConnectionError):
    """A body called `rollback()` (or left a `with conn:` block on an exception) on a lent
    connection. The lender owns the transaction; a lent connection never rolls back silently."""


class LentConnectionWriteRefused(LentConnectionError):
    """A statement a lent connection must not run: a write statement on a read lender, any
    transaction-control statement, or `executescript` (which commits first and then runs)."""


_LENT_WRITE_VERBS = frozenset({
    "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER",
    "VACUUM", "ATTACH", "DETACH", "REINDEX", "ANALYZE",
})
# Statements that would end or reopen the lender's transaction behind the counted commit and the
# raising rollback. Refused on every lent connection, read or not.
_LENT_TXN_VERBS = frozenset({"BEGIN", "COMMIT", "END", "SAVEPOINT", "RELEASE"})

# The read lender's authorizer ALLOWLIST (layer two). `sqlite3.Connection.set_authorizer` calls back
# at PREPARE time for every action a statement would take, whatever its spelling (quoted, bracketed,
# commented, CTE-prefixed, fired from a trigger or a view). Allowed: reading, function calls and
# recursion. Everything else (every INSERT/UPDATE/DELETE/CREATE_*/DROP_*/ALTER_TABLE/ATTACH/DETACH/
# REINDEX/ANALYZE/TRANSACTION/SAVEPOINT action) is denied by omission.
_LENT_READ_ACTIONS = frozenset({
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
})
# PRAGMAs allowed on a read lender, in two shapes. Measured on Python 3.12.10 / SQLite 3.49.1: for
# SQLITE_PRAGMA the authorizer gets arg1 = the pragma name and arg2 = its argument or assigned value
# as TEXT, or None when there is none, and `PRAGMA user_version = 5` and `PRAGMA user_version(5)` both
# arrive as ('user_version', '5'): SQLite does not tell a set from a call, so a pragma with no
# query-argument form is a read ONLY when arg2 is None.
#   * no-argument reads: refused if arg2 is not None.
#   * table-argument reads: arg2 is the table or index NAME the pragma looks at (`table_info(nodes)`),
#     which is the read itself, so any arg2 is allowed.
# Anything else is denied, `query_only` in every spelling included. A recording run of every tool
# body of cell 11 under the real server issued exactly one PRAGMA on the lent connection:
# `data_version` (no argument); the rest of the list is the introspection set a body may reach for.
_LENT_READ_PRAGMAS_NO_ARG = frozenset({
    "user_version", "schema_version", "data_version", "page_count", "page_size", "freelist_count",
    "database_list",
})
_LENT_READ_PRAGMAS_TABLE_ARG = frozenset({
    "table_info", "table_xinfo", "index_list", "index_info", "index_xinfo", "foreign_key_list",
})


def _lent_read_authorizer(action, arg1, arg2, dbname, source):
    """The `set_authorizer` callback of a read lender: SQLITE_OK for the allowlist, SQLITE_DENY for
    everything else (never SQLITE_IGNORE: a refusal must be loud)."""
    if action in _LENT_READ_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        name = str(arg1 or "").lower()
        if name in _LENT_READ_PRAGMAS_TABLE_ARG:
            return sqlite3.SQLITE_OK
        if name in _LENT_READ_PRAGMAS_NO_ARG and arg2 is None:
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


_LENT_LEADING_NOISE = re.compile(r"\s+|--[^\n]*(?:\n|$)|/\*.*?\*/|;", re.DOTALL)
_LENT_FIRST_WORD = re.compile(r"[A-Za-z]+")


def _lent_first_keyword(sql) -> str:
    """The upper-cased first keyword of a statement, after whitespace, comments and stray `;`."""
    text = str(sql)
    pos = 0
    while True:
        m = _LENT_LEADING_NOISE.match(text, pos)
        if not m or m.end() == pos:
            break
        pos = m.end()
    m = _LENT_FIRST_WORD.match(text, pos)
    return m.group(0).upper() if m else ""


class _LentCursor:
    """A cursor of a `LentConnection`: every statement it runs passes the same checks as the
    connection's own `execute`. Everything else falls through to the real cursor."""

    def __init__(self, lent, cursor):
        object.__setattr__(self, "_lent", lent)
        object.__setattr__(self, "_cur", cursor)

    def execute(self, sql, *args, **kwargs):
        self._lent._check_statement(sql)
        self._lent._run(self._cur.execute, sql, *args, **kwargs)
        return self

    def executemany(self, sql, *args, **kwargs):
        self._lent._check_statement(sql)
        self._lent._run(self._cur.executemany, sql, *args, **kwargs)
        return self

    def executescript(self, sql_script):
        return self._lent.executescript(sql_script)

    @property
    def connection(self):
        return self._lent

    def __iter__(self):
        return iter(self._cur)

    def __next__(self):
        return next(self._cur)

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def __setattr__(self, name, value):
        setattr(self._cur, name, value)


class LentConnection:
    """A connection lent to a tool body by its owner: a wrapper around a real connection.

    Contract (the cells of tests/test_s3a_connection_seam_5297.py):
      * `close()` is a no-op: the body closes what it was given, the lender owns the real one.
      * `commit()` is a COUNTED no-op: it adds one to the public `commit_count` and does not end the
        transaction. The lender commits once, itself.
      * `rollback()` raises `LentConnectionRollback` (and adds one to `rollback_attempts`); it never
        succeeds silently. `with conn:` maps to the counted commit on success and to the raising
        rollback on an exception, never to the real ones.
      * `execute`, `executemany`, `cursor()` (statements checked), `row_factory` get and set (both go
        to the real connection through `__getattr__` / `__setattr__`), and every other attribute
        (`total_changes`, `in_transaction`, ...) keep working and fall through to the real connection.
      * `executescript` is refused on EVERY lent connection (`LentConnectionWriteRefused`): sqlite3
        COMMITS first and then runs the script, so it is a write path that would end the lender's
        transaction. A raw BEGIN/COMMIT/END/SAVEPOINT/RELEASE statement is refused for the same
        reason, and a raw ROLLBACK statement raises `LentConnectionRollback`.
      * A READ lender (`LentConnection.for_read`) is guarded by THREE layers; a write is stopped at
        that statement, and every refusal is appended to the public `refused_writes` list, so a body
        that swallows the exception is still visible to the lender:
          1. `PRAGMA query_only=ON` on the real connection (SQLite itself refuses a write).
          2. `sqlite3.Connection.set_authorizer(_lent_read_authorizer)` on the real connection: an
             ALLOWLIST at the statement level. Allowed: SQLITE_SELECT, SQLITE_READ, SQLITE_FUNCTION,
             SQLITE_RECURSIVE, and SQLITE_PRAGMA for the names in `_LENT_READ_PRAGMAS_NO_ARG` (only
             with no argument) and `_LENT_READ_PRAGMAS_TABLE_ARG`. Everything else is denied: every
             INSERT/UPDATE/DELETE/CREATE_*/DROP_*/ALTER_TABLE/ATTACH/DETACH/REINDEX/ANALYZE/
             TRANSACTION/SAVEPOINT action, and every PRAGMA not on the list (`query_only` in any
             spelling, `journal_mode`, `wal_checkpoint`, `writable_schema`, `locking_mode`, ...). It
             fires at prepare time on what SQLite parsed, so quoting, bracketing, comments, a CTE
             prefix or a trigger cannot hide a STATEMENT from it. Incremental blob I/O (`blobopen`)
             and `deserialize` are not parsed statements: the authorizer never sees them, so the
             wrapper refuses both by name on a read lender, and `query_only` (layer 1) is what stops
             a blob write behind that. A denial is raised from `execute` as
             `LentConnectionWriteRefused` (not a `sqlite3.Error`) and recorded.
             Measured (Python 3.12.10, SQLite 3.49.1): SQLite does NOT tell a pragma read from a set:
             `PRAGMA user_version = 5` and `PRAGMA user_version(5)` both reach the authorizer as
             ('user_version', '5'), and a bare `PRAGMA user_version` as ('user_version', None). So a
             no-argument pragma is allowed only when arg2 is None, and a table-argument pragma
             (`table_info(nodes)`: arg2 is the table name) is allowed with any arg2.
          3. The wrapper's first-keyword verb check (INSERT/UPDATE/DELETE/REPLACE/CREATE/DROP/ALTER/
             VACUUM/ATTACH/DETACH/REINDEX/ANALYZE, and a PRAGMA with `=`): a cheap, early refusal
             with a clear message. It is a courtesy, not a guard: it sees only the first keyword
             and the raw text, and nothing relies on it alone.
        On a read lender the wrapper also REFUSES `set_authorizer`, `enable_load_extension`,
        `load_extension`, `backup`, `create_function`, `create_aggregate` and `create_collation`
        (no tool body in cell 11 uses any of them); a non-read lender forwards them.

    The authorizer is installed on the connection the lender hands to `for_read`, so that connection
    must be LENDER-OWNED: a read connection the lender dedicates to this purpose. It carries the
    authorizer (and `query_only`) for as long as it lives, so the owner's write connection must be a
    different object. The lender's own `commit`/BEGIN on it would also be denied (TRANSACTION).

    BODIES ARE TRUSTED CODE. The pass-through (`__getattr__`, `__setattr__`), the private `_conn`
    and `object.__setattr__` can still reach the real connection and undo all three layers
    (`_conn.set_authorizer(None)`, `_conn.execute("PRAGMA query_only=0")`). This guards against a
    read tool that writes by mistake, not against a body that goes looking; it is not a security
    boundary."""

    _OWN = frozenset({"_conn", "_read_only", "_savepoint_statements", "_cursor_row_factory", "commit_count",
                      "rollback_attempts", "refused_writes"})

    def __init__(self, conn, *, read_only: bool = False):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_read_only", bool(read_only))
        object.__setattr__(self, "_savepoint_statements", frozenset())
        object.__setattr__(self, "_cursor_row_factory", None)
        object.__setattr__(self, "commit_count", 0)
        object.__setattr__(self, "rollback_attempts", 0)
        object.__setattr__(self, "refused_writes", [])

    @classmethod
    def for_read(cls, conn) -> "LentConnection":
        """The read lender: turns `PRAGMA query_only=ON` on `conn` (layer one), installs the authorizer
        allowlist on it (layer two), then wraps it with the verb check on (layer three). `conn` must be
        a connection the lender owns (see the class docstring)."""
        conn.execute("PRAGMA query_only=ON")
        conn.set_authorizer(_lent_read_authorizer)
        return cls(conn, read_only=True)

    @classmethod
    def for_write(cls, conn, *, savepoints=(), row_factory=None) -> "LentConnection":
        """The write lender (#5437): the owner holds the transaction, so every rule of the plain lender stands.
        `savepoints` names the savepoints a body is allowed to open, release and roll back to; only those exact
        three statements per name pass. Each name is a constant in the lender's code, never caller input.
        `row_factory` is set on the cursors this lender hands out, leaving the lender's own connection as it is."""
        lent = cls(conn)
        allowed = frozenset(
            statement for name in savepoints
            for statement in (f"SAVEPOINT {name}", f"RELEASE SAVEPOINT {name}", f"ROLLBACK TO SAVEPOINT {name}"))
        object.__setattr__(lent, "_savepoint_statements", allowed)
        object.__setattr__(lent, "_cursor_row_factory", row_factory)
        return lent

    def _shaped(self, cursor):
        if self._cursor_row_factory is not None:
            cursor.row_factory = self._cursor_row_factory
        return _LentCursor(self, cursor)

    # -- statement checks ---------------------------------------------------
    def _refusal(self, sql, why) -> "LentConnectionWriteRefused":
        self.refused_writes.append((str(sql)[:200], why))
        return LentConnectionWriteRefused(f"{why}: {str(sql)[:120]!r}")

    def _refuse(self, sql, why):
        raise self._refusal(sql, why)

    def _run(self, fn, sql, *args, **kwargs):
        """Run `fn(sql, ...)` on the real connection or cursor; an authorizer denial (layer two) is
        re-raised as the lender's own refusal, so it is not a `sqlite3.Error` a body can swallow."""
        try:
            return fn(sql, *args, **kwargs)
        except sqlite3.DatabaseError as err:
            if self._read_only and "not authorized" in str(err):
                raise self._refusal(sql, "denied by the read lender's authorizer") from err
            raise

    def _refuse_on_read(self, what):
        if self._read_only:
            self._refuse(what, f"{what}() is refused on a read-only lent connection")

    def _check_statement(self, sql) -> None:
        if isinstance(sql, str) and sql in self._savepoint_statements:
            return
        verb = _lent_first_keyword(sql)
        if verb == "ROLLBACK":
            self.rollback()  # raises
        if verb in _LENT_TXN_VERBS:
            self._refuse(sql, "transaction control on a lent connection (the lender owns the transaction)")
        if not self._read_only:
            return
        if verb in _LENT_WRITE_VERBS:
            self._refuse(sql, f"write statement ({verb}) on a read-only lent connection")
        if verb == "PRAGMA":
            text = str(sql)
            if "=" in text or re.search(r"query_only\s*\(", text, re.IGNORECASE):
                self._refuse(sql, "PRAGMA assignment on a read-only lent connection")

    # -- the statement surface ----------------------------------------------
    def execute(self, sql, *args, **kwargs):
        self._check_statement(sql)
        return self._shaped(self._run(self._conn.execute, sql, *args, **kwargs))

    def executemany(self, sql, *args, **kwargs):
        self._check_statement(sql)
        return self._shaped(self._run(self._conn.executemany, sql, *args, **kwargs))

    def executescript(self, sql_script):
        self._refuse(sql_script, "executescript commits first, then runs: refused on a lent connection")

    def cursor(self, *args, **kwargs):
        return self._shaped(self._conn.cursor(*args, **kwargs))

    # -- the transaction surface --------------------------------------------
    def close(self):
        return None

    def commit(self):
        object.__setattr__(self, "commit_count", self.commit_count + 1)

    def rollback(self):
        object.__setattr__(self, "rollback_attempts", self.rollback_attempts + 1)
        raise LentConnectionRollback(
            "rollback() on a lent connection: the lender owns the transaction and a lent connection "
            "never rolls back silently"
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
            return False
        self.rollback()  # raises LentConnectionRollback; the body's own exception stays as __context__
        return False

    # -- the hooks that reshape the real connection: refused on a read lender, forwarded otherwise ----
    def set_authorizer(self, *args, **kwargs):
        self._refuse_on_read("set_authorizer")
        return self._conn.set_authorizer(*args, **kwargs)

    def enable_load_extension(self, *args, **kwargs):
        self._refuse_on_read("enable_load_extension")
        return self._conn.enable_load_extension(*args, **kwargs)

    def load_extension(self, *args, **kwargs):
        self._refuse_on_read("load_extension")
        return self._conn.load_extension(*args, **kwargs)

    def backup(self, *args, **kwargs):
        self._refuse_on_read("backup")
        return self._conn.backup(*args, **kwargs)

    def create_function(self, *args, **kwargs):
        self._refuse_on_read("create_function")
        return self._conn.create_function(*args, **kwargs)

    def create_aggregate(self, *args, **kwargs):
        self._refuse_on_read("create_aggregate")
        return self._conn.create_aggregate(*args, **kwargs)

    def create_collation(self, *args, **kwargs):
        self._refuse_on_read("create_collation")
        return self._conn.create_collation(*args, **kwargs)

    # Blob I/O and deserialize are not parsed statements, so the authorizer never sees them (a blob
    # write bypasses it entirely, and `deserialize` replaces the database image); refused by name here.
    def blobopen(self, *args, **kwargs):
        self._refuse_on_read("blobopen")
        return self._conn.blobopen(*args, **kwargs)

    def deserialize(self, *args, **kwargs):
        self._refuse_on_read("deserialize")
        return self._conn.deserialize(*args, **kwargs)

    # -- everything else is the real connection's ---------------------------
    # (`row_factory` included: `__setattr__` forwards the set, `__getattr__` the get.)
    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._conn, name, value)


def _get_db(setup_wait: "str | None" = None) -> sqlite3.Connection:
    """Get a database connection, creating tables if needed.

    Fails LOUD if the DB file is missing or seed-empty — the plugin packaging
    has no installer-script precondition, so missing DB means engram-first-session
    needs to bootstrap (which it does via bootstrap.py, called from the skill).
    Per-call check is intentionally lazy: subsequent calls after bootstrap.py
    runs in the same session succeed without MCP restart (no /mcp dance).

    Guard-bypass env vars (set when running in a controlled environment that
    doesn't need the guards):
      - ENGRAM_BOOTSTRAP=1 — bootstrap.py sets this in its own process before
        calling engram_add_axiom / engram_add_definition / engram_add_goal to
        seed the graph; that call chain goes through _get_db(), so without the
        bypass the fail-loud guards block the very seeding that's supposed to
        satisfy them (chicken-and-egg).
      - ENGRAM_NO_DB_GUARDS=1 — test-mode bypass (matches ENGRAM_NO_EMBEDDINGS
        / ENGRAM_NO_POLARITY precedent). The test fixtures monkey-patch DATA_DIR
        and DB_PATH to a tempdir, then call tool handlers whose first _get_db()
        opens-and-creates the DB; the fail-loud would block the legitimate
        test-fixture setup. conftest.py sets this once at session start.

    Both are scoped to the env that sets them (bootstrap subprocess + pytest
    session). The production MCP server never sets either, so guards stay
    active for real user flows.

    setup_wait (#3767): which caller class waits for the cross-process setup
    lock. SETUP_WAIT_SERVER waits up to SETUP_LOCK_SERVER_WAIT_S;
    SETUP_WAIT_HOOK (harness-budgeted hooks MUST pass it) tries for
    SETUP_LOCK_HOOK_WAIT_S then raises DbSetupLockBusy. Only consulted when
    this process still has to run the one-time setup. #5097: None (default)
    resolves to this process's default caller class
    (`_set_process_setup_wait`, set by `EngramClient(setup_wait=...)`), else
    SETUP_WAIT_SERVER; an explicit argument wins over the process default.

    #5474: the class also decides the embedding restore check. A hook only
    records the count of missing embeddings. Any other process starts the
    repair thread, or, when another process holds a fresh lease, a thread
    that waits for it and looks again.
    """
    # #5297 (S-3a, D2): a lent connection (`lend_connection`) is returned as is, before anything else.
    _lent_provider = _LENT_PROVIDER.get()
    if _lent_provider is not None:
        return _lent_provider()
    if setup_wait is None:
        setup_wait = _PROCESS_SETUP_WAIT if _PROCESS_SETUP_WAIT is not None else SETUP_WAIT_SERVER
    bootstrap_mode = _bootstrap_mode()
    if not DB_PATH.exists() and not bootstrap_mode:
        raise RuntimeError(_db_missing_message())
    _ensure_data_dir()
    # #4705: config.json lost beside an existing knowledge.db. _ensure_data_dir() wrote nothing (the
    # DB exists); refuse here, before any write to the store, instead of running on a guessed config.
    if not bootstrap_mode and not CONFIG_PATH.exists():
        _refuse_config_missing()
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        # #2635 unit 2: measured empirically -- a BRAND-NEW connection's own
        # PRAGMA journal_mode=WAL can itself raise a raw, uninformative
        # sqlite3 "disk I/O error" the instant this process already holds a
        # STALE fd on an already-deleted/replaced -wal/-shm pair (e.g. the
        # server's long-lived _timing_conn survived the displacement) --
        # every later statement on such a doomed connection fails
        # identically, not just this one. Converting that into the same
        # structured SubstrateDisplaced the rest of this gate raises below
        # means a caller never sees a raw, unactionable traceback here
        # instead of a clean refusal. A caught error that does NOT
        # correlate with a CONFIRMED displacement is a genuine, unrelated
        # disk problem -- re-raised untouched, unexamined further.
        #
        # Round-2 fix (reviewer-fairy finding on the round-1 PR): this is
        # the path that actually fires for #2635's own primary/motivating
        # scenario -- a stale long-lived connection (e.g. the server's real
        # _timing_conn) already holding a displaced -wal/-shm pair, so even
        # this brand-new connection's own PRAGMA fails before it ever
        # reaches the main gate below. Mirror that main gate's ordering
        # exactly: run the throttled marker+forensic-capture+dump path
        # FIRST, then raise. _run_walguard_check() is documented "MUST NOT
        # raise" and internally guards every sub-step in its own
        # try/except (including a connection that's already broken), so it
        # is safe to call here even though conn's own PRAGMA just failed --
        # the dump portion may fail (logged, non-fatal) but the
        # marker-write and forensic-capture, which don't need a working
        # conn at all, still succeed. Without this call, the exact incident
        # this whole feature exists to make diagnosable (#786, #2653)
        # produced no degraded marker and no forensic capture -- only the
        # raised exception.
        if not bootstrap_mode:
            _run_walguard_check(conn)
        try:
            # Note: closing this doomed connection can silently recreate an
            # empty 0-byte -wal stub on disk that wasn't there before this
            # close (SQLite's own connection-close behavior). Not dangerous,
            # but it can change what a SECOND failed attempt later reports
            # (wal_deleted -> wal_replaced) -- reviewer-fairy observation,
            # round-1 review.
            conn.close()
        except Exception:
            pass
        if not bootstrap_mode:
            import engram_walguard as _wg_early
            _wg_early.assert_not_displaced(str(DB_PATH))  # raises if confirmed
        raise
    # #1672 (blueprint H6): conservative SQLite defaults measured in effect
    # (synchronous=FULL, mmap_size=0, cache_size~2MB, temp_store=file). Each
    # change below is faster-never-looser: it does not weaken graph
    # consistency (no corruption risk), only the durability window of the
    # most recent commit(s) -- acceptable for a git-backed, git-snapshotted
    # substrate.
    #
    # synchronous=NORMAL (from FULL): with journal_mode=WAL (already set
    # above), NORMAL still fsyncs at every WAL checkpoint, so the WAL itself
    # can't be corrupted by a crash of this process. Per SQLite's own docs
    # (pragma.html#pragma_synchronous), a WAL+NORMAL transaction can still
    # roll back the last few committed-since-checkpoint transactions on a
    # power loss OR an OS/kernel-level crash -- narrower than FULL's
    # durability, but never a corruption risk. SQLite's own docs recommend
    # NORMAL as the standard pairing with WAL for exactly this reason.
    conn.execute("PRAGMA synchronous=NORMAL")
    # mmap_size (from 0): memory-map the DB file for reads, cutting a
    # read()-syscall + copy per page. Read-only optimization -- no effect on
    # write durability or consistency guarantees.
    conn.execute("PRAGMA mmap_size=268435456")  # 256MB
    # cache_size (from SQLite's ~2MB default, -2000): larger page cache
    # reduces disk I/O for repeated reads within a connection's lifetime.
    # Negative value = size in KiB (SQLite convention), not a page count.
    conn.execute("PRAGMA cache_size=-64000")  # ~64MB
    # temp_store=MEMORY (from file): temp b-trees/sort spills (e.g. ORDER BY,
    # CREATE INDEX) use RAM instead of disk temp files. No persistence
    # implication -- temp storage is never durable in either mode.
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA foreign_keys=ON")
    _load_vec_extension(conn)

    _assert_sqlite_version(conn)

    # #1669: run the backfill/migration/DAG-check block once per resolved
    # DB path per process (guard-after-success; see _db_setup_done_paths).
    #
    # The path-keyed set alone is NOT sufficient: some callers (notably test
    # fixtures — e.g. tests/test_engram_add_edge.py's fresh_server(), which
    # shutil.rmtree()s and recreates the SAME tempdir across many tests in
    # one process) delete and recreate the DB file at an already-"done"
    # path, which would otherwise leave a brand-new, table-less DB file
    # wrongly skipped. So a "done" path is also cheaply re-verified via a
    # single sqlite_master lookup for the `nodes` table (an indexed catalog
    # lookup — negligible next to the backfill/DAG-check block it guards)
    # before trusting the guard; a miss re-runs the full one-time setup.
    # .resolve() so symlink/relative aliases of the same physical DB file
    # share one guard key (reviewer-fairy suggestion, PR #1678). Worst case
    # without it was a redundant idempotent setup run, not corruption.
    resolved_db_path = str(DB_PATH.resolve())

    def _schema_present() -> bool:
        try:
            return conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
            ).fetchone() is not None
        except sqlite3.Error:
            return False

    _needs_async_embedding_regen = False
    _restore_outcome: dict = {}
    if resolved_db_path not in _db_setup_done_paths or not _schema_present():
        # S-2 (#2652): flag ON, decide ONCE, before either setup lock is taken, whether this process runs the
        # setup itself ("direct": the block below, unchanged) or the live owner does (_decide_setup_beside_owner).
        # Flag OFF: today's code, plus one config read.
        _route, _owner_answer = "direct", None
        if _setup_via_owner_flag_on():
            try:
                _route, _owner_answer = _decide_setup_beside_owner(setup_wait)
            except BaseException:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
        if _route == "answered":
            _db_setup_done_paths.add(resolved_db_path)
            _needs_async_embedding_regen = _restore_state_from_owner_answer(
                conn, _owner_answer, _restore_outcome,
            )
        elif _route == "direct":
            with _db_setup_lock:
                if resolved_db_path not in _db_setup_done_paths or not _schema_present():
                    # #3767: cross-process lock around the WHOLE setup. State is
                    # (re)read only inside it: _run_db_one_time_setup reads
                    # user_version and every backfill gate after this point. The
                    # async regen thread below still starts after BOTH locks are
                    # released.
                    try:
                        _setup_fd = _acquire_db_setup_lock(setup_wait)
                    except DbSetupLockError:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        raise
                    try:
                        # The class is passed only for a hook; every other class is the default.
                        _class_arg = {"setup_wait": setup_wait} if setup_wait == SETUP_WAIT_HOOK else {}
                        _needs_async_embedding_regen = _run_db_one_time_setup(conn, **_class_arg)
                    finally:
                        _release_db_setup_lock(_setup_fd)
                    _db_setup_done_paths.add(resolved_db_path)

    # #3075 C5 round 2 (Borges's design ruling): start the NULL-only
    # embedding regeneration on a daemon thread ONLY AFTER _db_setup_lock
    # has been released -- never inside the `with` block above. Round 1's
    # defect was running this synchronously INSIDE that lock, freezing every
    # other concurrent session's DB access for the pass's full duration on a
    # real restore. Mirrors server.py's #276 _prewarm_embeddings shape (a
    # daemon thread started at the end of startup, off the main thread).
    # #5474: the thread that waits for another process's lease starts here too.
    if _restore_outcome.get("restore_lease_wait") or _needs_async_embedding_regen == _RESTORE_WAIT_FOR_LEASE:
        _start_restore_lease_wait(resolved_db_path)
    elif _needs_async_embedding_regen:
        threading.Thread(
            target=_run_embedding_restore_regeneration,
            args=(resolved_db_path,),
            daemon=True,
            name="engram-embedding-restore-regen",
        ).start()

    # Empty-graph sentinel — DB exists but bootstrap.py never seeded it.
    # Distinct from the DB-missing case at the top: this happens if bootstrap
    # crashed mid-run, or the user created an empty knowledge.db manually.
    # Same fail-loud path; engram-first-session handles both. Bypass under
    # ENGRAM_BOOTSTRAP=1 so bootstrap.py's own seeding can run (its first
    # axiom-add lands on an empty graph by definition).
    #
    # Knowledge-pack exception: engram-package DBs legitimately have no seed
    # axioms — they are curated observation/derivation sets, not agent brains.
    # config.json sets is_knowledge_pack=true at pack-init time (engram-pkg
    # init writes it before the first _get_db() call), so this guard fires
    # only on personal-install DBs where the empty state means bootstrap crash.
    if not bootstrap_mode:
        seed_count = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE type='axiom'"
        ).fetchone()[0]
        if seed_count == 0:
            # Config is read only here, so a healthy graph does no config parse.
            is_knowledge_pack = False
            try:
                cfg = _config_io.read_config_json(CONFIG_PATH)
                is_knowledge_pack = bool(cfg.get("is_knowledge_pack", False))
            except Exception:
                pass
            if not is_knowledge_pack:
                conn.close()
                raise RuntimeError(_seed_missing_message())

    # ── WAL-guard checks (#786) ─────────────────────────────────────────────
    # Skipped in test/bootstrap mode (ENGRAM_NO_DB_GUARDS=1 / ENGRAM_BOOTSTRAP=1)
    # to prevent false positives from the test framework's temp-dir lifecycle
    # (multiple tests reuse the same path, causing lingering fds to appear deleted).
    # Production MCP servers never set these flags.
    if not bootstrap_mode:
        global _walguard_startup_done
        if not _walguard_startup_done:
            _walguard_startup_done = True
            _walguard_startup_clear(conn)

        # Throttled (≥30 s interval): detect shm displacement, emergency-dump
        # if detected, write degraded marker.  Must not raise.
        _run_walguard_check(conn)

        # Unthrottled fail-closed gate (#2635 unit 2), on EVERY dispatch —
        # separate cadence from the throttled marker/dump path just above,
        # which always runs FIRST (unchanged) to secure the orphan state
        # (forensics + emergency dump) before this gate can refuse the call.
        # The two are additive: the throttled path keeps its own 30s/storm-
        # gated cadence for the expensive dump/marker work regardless of how
        # often this cheap check fires. Never caught here — SubstrateDisplaced
        # is meant to propagate all the way to the MCP tool-dispatch wrapper
        # (server.py's _timing_mcp_tool), the single place it is converted
        # into a structured {"error": "substrate_displaced", ...} response.
        import engram_walguard as _wg_gate
        try:
            _wg_gate.assert_not_displaced(str(DB_PATH))
        except _wg_gate.SubstrateDisplaced:
            # The connection this call just opened is itself compromised
            # (this process holds a stale fd on the displaced pair) — close
            # it before propagating, same discipline as the seed-missing
            # fail-loud path just above (don't leak the connection).
            conn.close()
            raise
    else:
        # Emit one stderr line on the FIRST skipped check so that a production
        # server accidentally started with ENGRAM_NO_DB_GUARDS=1 is visible
        # rather than silently unguarded.
        global _walguard_disabled_logged
        if not _walguard_disabled_logged:
            _walguard_disabled_logged = True
            import sys as _sys
            print(
                "[walguard] disabled by ENGRAM_NO_DB_GUARDS / bootstrap mode (#786)",
                file=_sys.stderr,
            )

    return conn


def _metadata_dict(raw) -> dict:
    """Return a `nodes.metadata` value as a dict, always (#3413).

    Contract:
      * str holding a JSON object -> that object, parsed.
      * an already-parsed dict -> returned as-is (same object).
      * None / "" / any other falsy value -> {}.
      * invalid JSON -> {}.
      * valid JSON that is NOT an object (`[1,2]`, `"str"`, `5`, `null`,
        `true`, `1.5`, `""`, `[]`) -> {}   (non-object blob -> {}).
      * any other non-str, non-dict value (a parsed list, bytes, ...) -> {}.
        str only: bytes are not decoded, `nodes.metadata` is TEXT.

    Pure: no logging. A non-object blob carries no keys a reader could use,
    so it is not an error the read path should spam on. Every caller that
    does `.get`, `[k]`, `in` or a write-back on parsed metadata goes through
    this, so the bad state cannot reach a dict operation.
    """
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


CHANGED_CONCURRENTLY_REMEDY = "read the node back, then repeat the call: nothing was written"


def changed_concurrently_text(kind: str, node_id: str) -> str:
    """The error text of the `changed_concurrently` refusal for the node `node_id` (kind: "Node", "Task", ...)."""
    return (f"{kind} '{node_id}' changed while this call was running "
            f"(another write got there first). Nothing was changed. "
            f"Re-read the node and retry.")


def changed_concurrently_json(error: str) -> str:
    """The reply of the `changed_concurrently` refusal, for the error text `error`."""
    return json.dumps({
        "error": error,
        "refusal": "changed_concurrently",
    })


def changed_concurrently_refusal(conn, kind: str, node_id: str, *,
                                 message: "Optional[str]" = None, raise_on_lent: bool = False) -> str:
    """Roll back and build the `changed_concurrently` refusal (#4166/#4178).

    Its reply is built by `changed_concurrently_json`, the one place that does. Used when a guarded write
    (`UPDATE ... AND metadata IS ?`) matched no row: the node changed between
    this call's read and its write. Rolls back `conn` (the whole call is
    all-or-nothing), then returns the JSON refusal.

    The error reads "<kind> '<node_id>' changed while this call was running
    ...". Callers keep their historical wording by choosing `kind` ("Node",
    "Task", "Goal", "Lesson", "Evidence node"); a caller whose message differs
    in more than the kind (requote names its own racing writers) passes the
    full text as `message`, used verbatim.

    `raise_on_lent` (#5473): on a connection the owner lent, raise `ChangedConcurrentlyRefused` with the same text
    instead of returning it, so that the owner answers the reason. The default leaves every other caller as it was.
    """
    error = message if message is not None else changed_concurrently_text(kind, node_id)
    if raise_on_lent and isinstance(conn, LentConnection):
        raise ChangedConcurrentlyRefused("changed_concurrently", error, CHANGED_CONCURRENTLY_REMEDY)
    # A lent connection raises here and records the attempt; its lender rolls the whole call back.
    with contextlib.suppress(LentConnectionRollback):
        conn.rollback()
    return changed_concurrently_json(error)


def person_relation(meta) -> str:
    """A person node's relation from its metadata dict (#3864).

    `metadata.relation` if it is a non-empty string after strip, else the
    deprecated pre-rename `metadata.role` under the same test, else "".
    Non-dict input or non-string values give "" (never raises). Mirrors the
    prefer-relation-then-role rule in viz/data/moments.py.
    """
    if not isinstance(meta, dict):
        return ""
    for key in ("relation", "role"):
        v = meta.get(key)
        if isinstance(v, str) and v.strip():
            return v
    return ""


# --- Person name matching (#5287) -------------------------------------------
# Aliases that are ordinary words never select a person in auto-recall; the
# `name` field is not filtered. All lower case.
COMMON_WORD_ALIASES = frozenset({
    "me", "myself", "self", "i", "you", "we", "us", "it", "he", "she", "they",
    "them", "him", "her", "my", "user", "human", "agent", "owner", "boss",
    "assistant", "bot",
})

# The CJK characters two of which make an alias long enough to count: Han
# (URO, extension A, compatibility, the two Han-script marks used in names, and
# planes 2-3, where the later extensions live), Hiragana, Katakana (with the
# small and halfwidth forms; not the punctuation marks) and Hangul syllables.
_CJK_ALIAS_CHAR = (
    "[\u3005\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
    "\u3041-\u3096\u309d-\u309f"
    "\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff\uff66-\uff9f\U0001b000-\U0001b16f"
    "\uac00-\ud7a3]"
)
_TWO_CJK_RE = re.compile(_CJK_ALIAS_CHAR + "{2}")


def person_alias_counts(alias) -> bool:
    """True when an alias may select a person in auto-recall: not a common
    word, and at least 3 characters, or exactly 2 that are both CJK. A single
    character never counts. The `name` field is not filtered by this."""
    if alias.lower() in COMMON_WORD_ALIASES:
        return False
    return len(alias) >= 3 or _TWO_CJK_RE.fullmatch(alias) is not None


# Most name-matched person cards one recall block carries (#5287).
MAX_NAMED_PERSON_CARDS = 4


def person_term_position(term, text_lower):
    r"""Offset of the first place `term` (a person's name or alias) stands in
    `text_lower`, or None. `text_lower` is already lower-cased; an empty term
    matches nothing.

    Plain \b is Unicode-aware and treats CJK characters as \w, so it forms no
    boundary between a CJK char and an adjacent ASCII term — it silently misses
    "Lei" in "我见到了Wei昨天" just as much as it misses "王伟" in
    "我和王伟讨论了" (verified empirically: branching only on term.isascii()
    still fails the ASCII-glued-to-CJK case, since \b itself is the thing that
    can't see a CJK-vs-ASCII transition as a boundary). Fix: define "boundary"
    in ASCII-word terms only — not preceded/followed by an ASCII
    letter/digit/underscore. This still blocks the "Al" ⊂ "Alex" false positive
    (both ASCII) while treating any CJK-adjacent position as a valid boundary.
    """
    if not term or term.lower() not in text_lower:
        return None  # no substring, no match: skip building the regex
    pattern = (r'(?<![A-Za-z0-9_])' + re.escape(term.lower())
               + r'(?![A-Za-z0-9_])')
    match = re.search(pattern, text_lower)
    return None if match is None else match.start()


def person_term_matches(term, text_lower) -> bool:
    """True when `term` stands in `text_lower` (see person_term_position)."""
    return person_term_position(term, text_lower) is not None


def _metadata_replacement(raw) -> "tuple[dict, Optional[str]]":
    """The dict a write starts from for the metadata blob `raw`, and what replacing it loses: (dict, kind).

    `kind` is None when nothing is lost (a dict, a JSON object in a str, or no blob at all) and otherwise names what
    the blob was, for `metadata_replaced_text`: "invalid JSON", or "of type <name>" for valid JSON that is not an
    object (`null` is "of type null") or a value that is not a str.
    """
    if isinstance(raw, dict):
        return raw, None
    if not raw:
        return {}, None
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError, RecursionError):
            tname = "invalid JSON"
        else:
            if isinstance(parsed, dict):
                return parsed, None
            tname = "null" if parsed is None else type(parsed).__name__
    else:
        tname = type(raw).__name__
    return {}, tname if tname == "invalid JSON" else f"of type {tname}"


def metadata_replaced_text(node_id, kind: str, tool: str) -> str:
    """The warning for a metadata blob of `kind` (see `_metadata_replacement`) replaced on write by `tool`."""
    return (
        f"engram: node {node_id} metadata was {kind}, not an object; "
        f"replaced with a dict on write (tool={tool})"
    )


def report_metadata_replaced(node_id, kind: str, tool: str) -> str:
    """Say once, on stderr, that a metadata blob of `kind` is replaced; returns the text for the reply's `warnings`.
    stderr, never stdout: stdout is the MCP channel."""
    text = metadata_replaced_text(node_id, kind, tool)
    print(text, file=sys.stderr)
    return text


def _metadata_dict_for_write(raw, node_id, tool) -> "tuple[dict, Optional[str]]":
    """Write-side twin of `_metadata_dict` (#3413): returns (dict, warning).

    A write site parses metadata, mutates it and re-dumps it. A blob that is
    not a JSON object is treated as {} and the site then writes a DICT back;
    replacing on-disk bytes without saying so would be a suppression, so this
    variant says so, once, itself (no site can forget the log):

      * dict / str holding a JSON object -> (that dict, None), silent.
      * None / "" / any other falsy value -> ({}, None), silent: there was no
        blob, so nothing carrying information is replaced.
      * valid JSON that is not an object, invalid JSON, or a truthy non-str
        non-dict value -> ({}, warning_text), ONE line to stderr naming the
        node id, the blob's type and `tool`. (Invalid JSON counts as a
        replaced non-object.)

    The caller adds `warning_text` to its response's `warnings` field when the
    tool has one. stderr, never stdout: stdout is the MCP channel.
    """
    parsed, kind = _metadata_replacement(raw)
    if kind is None:
        return parsed, None
    return parsed, report_metadata_replaced(node_id, kind, tool)


# WARNING (#4019): this stamp is the host's wall clock, not an order. A time service can set the clock back or slow it
# down, so a node created later can carry an earlier stamp. Steps of up to about a second have been measured; a clock
# set by hand can move further. Do not use `created_at` to decide which of two nodes created close together is older.
# Within one id prefix the number in the id gives the order: use `created_before`. Across prefixes there is no better
# record, so the stamps are still compared, and after a clock step that answer can be wrong. `engram_add_edge`,
# `engram_retype_edge` and `engram-surgical` still compare the stamps for every pair.
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _humanized_ago(then_iso: Optional[str], now: Optional[datetime] = None) -> str:
    """Render an ISO-8601 timestamp as a humanized relative string.

    MECH-2 of the time-awareness design (the time-awareness derivation): converts buried
    created_at / focused_at / last_assessed_at signals into surfaced ones
    alongside the ISO timestamp. Scale: seconds → years, more precision at
    the recent end. Returns '?' when input is missing, 'parse-error' on
    malformed ISO, 'future?' if the timestamp is ahead of now. Always
    additive — never replaces the ISO field it accompanies (the time-awareness derivation MECH-2
    rationale: "losing precision on '2d ago' is fine because the ISO is
    still there to zoom in").
    """
    if not then_iso:
        return "?"
    try:
        then = datetime.fromisoformat(then_iso.replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
    except Exception:
        return "parse-error"
    now = now or datetime.now(timezone.utc)
    secs = int((now - then).total_seconds())
    if secs < 0:
        return "future?"
    if secs < 60:
        return f"{secs}s ago"
    mins, _ = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m ago"
    hrs, rem_mins = divmod(mins, 60)
    if hrs < 24:
        return f"{hrs}h{rem_mins}m ago" if rem_mins else f"{hrs}h ago"
    days, rem_hrs = divmod(hrs, 24)
    if days < 7:
        return f"{days}d{rem_hrs}h ago" if rem_hrs else f"{days}d ago"
    if days < 30:
        weeks = days // 7
        return f"{weeks}w ago"
    if days < 365:
        months = days // 30
        return f"{months}mo ago"
    years = days // 365
    return f"{years}y ago"


def _created_minutes_ago(then_iso: Optional[str], now: Optional[datetime] = None) -> Optional[float]:
    """Minutes elapsed since `then_iso`, as a raw float for threshold comparisons.

    Companion to `_humanized_ago` (same parsing, additive not a replacement):
    that one is for display, this one is for gates like the same-session-echo
    guard that need to compare against a numeric N-minutes threshold rather
    than parse a humanized string back apart. None on missing/malformed input
    or a future timestamp (fail-open — callers should treat None as "unknown,
    don't gate on it").
    """
    if not then_iso:
        return None
    try:
        then = datetime.fromisoformat(then_iso.replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
    except Exception:
        return None
    now = now or datetime.now(timezone.utc)
    secs = (now - then).total_seconds()
    if secs < 0:
        return None
    return secs / 60.0


def _sanitize_fts_query(text: str, conn: sqlite3.Connection | None = None) -> Optional[str]:
    """Build an FTS5 MATCH expression from `text`.

    NEW (alpha #177 area 1): extracts high-IDF keywords via engram_idf and
    builds an OR-match instead of AND-of-all-tokens. The shift from AND to
    OR is the load-bearing change — the previous AND-of-all-tokens behavior
    silently zeroed FTS hits for any prompt with more than ~3 words.

    Fallback: if conn is None or engram_idf is unavailable (test environments,
    bootstrap), falls back to the legacy whitespace-split + AND behavior so
    callers without DB access still get a valid (if weak) query.

    Returns None if no valid keywords remain (caller should skip FTS). Through
    the fallback, None also means "too many different words".
    """
    if conn is None:
        return _sanitize_fts_query_legacy(text)  # preserved as a fallback

    try:
        from engram_idf import extract_keywords
        keywords = extract_keywords(conn, text, min_idf=4.0, top_k=5)
    except Exception:
        return _sanitize_fts_query_legacy(text)

    if not keywords:
        return _sanitize_fts_query_legacy(text)  # nothing high-IDF — fall back

    # Bi-gram OR-of-AND-pairs (Lei design, 2026-05-18 PM): require any two
    # of the top-K filtered keywords to co-occur in the same doc.
    # Empirically best variant across 7 FTS-shape experiments on the v4.2
    # golden set: NDCG@10 0.332 vs baseline 0.342, MRR 0.482 vs baseline
    # 0.421 (+0.061 MRR — strongest lift, top-slot-relevance).
    # Sentence-aware variants tested and rejected: prompts in our corpus
    # tend to pack topic-keywords into one sentence, so sentence boundaries
    # discard valid cross-sentence combinations without offering topical-
    # coherence gain. See findings doc and PR description for full data.
    # Single-keyword case falls through to a single-term match; legacy
    # AND-of-quoted-tokens still reachable when conn is None or
    # extract_keywords returns empty.
    quoted = [f'"{kw[0]}"' for kw in keywords]
    if len(quoted) == 1:
        return quoted[0]
    pairs = []
    for i in range(len(quoted)):
        for j in range(i+1, len(quoted)):
            pairs.append(f"({quoted[i]} AND {quoted[j]})")
    return " OR ".join(pairs)


# The keyword fallback ANDs its words, so a hit needs one memory that contains all
# of them. A text with more distinct words than this gets no keyword search.
FTS_FALLBACK_MAX_TERMS = 2000

# The characters stripped from a word's ends when the keyword fallback compares
# words. FTS5's unicode61 must treat each one as a separator, so this is a fixed
# list: not every Unicode punctuation or symbol character is one.
FTS_WORD_EDGE_CHARS = string.punctuation + (
    "\u201c\u201d\u201e\u2018\u2019\u201a"  # curly double and single quotes, low-9 forms
    "\u00ab\u00bb\u2039\u203a"              # angle quotes, double and single
    "\u2013\u2014\u2026\u2022"              # en dash, em dash, ellipsis, bullet
    "\u00a1\u00bf"                          # inverted exclamation and question marks
)


def _sanitize_fts_query_legacy(text: str) -> Optional[str]:
    """Legacy whitespace-split + AND behavior. Kept as fallback for callers
    without DB access (tests, bootstrap, or engram_idf errors).

    Each word is sent once, in first-seen order and spelling. Two tokens are
    the same word when they match after dropping `"`, stripping
    FTS_WORD_EDGE_CHARS from both ends and then lowercasing what is left, only if
    it is ASCII: FTS5's case table is older than Python's, so lower() can merge
    two words that FTS5 keeps apart. Returns None for no words, or for more than
    FTS_FALLBACK_MAX_TERMS distinct words."""
    terms: dict[str, str] = {}
    for t in text.split():
        cleaned = t.replace('"', '')
        if not cleaned:
            continue
        key = cleaned.strip(FTS_WORD_EDGE_CHARS)
        if key.isascii():
            key = key.lower()
        if key in terms:
            continue
        terms[key] = f'"{cleaned}"'
        if len(terms) > FTS_FALLBACK_MAX_TERMS:
            return None
    return ' '.join(terms.values()) if terms else None


def _get_memory_config() -> dict:
    """Get memory management config."""
    return _restamp.read_memory_config(CONFIG_PATH)


def _get_current_turn() -> int:
    return _get_memory_config().get("current_turn", 0)


def _set_current_turn(turn: int):
    """Update the turn counter in config.

    An absent config.json raises ``ConfigMissingError`` (never regenerated from
    empty: the caller reads the old turn with default 0, so the counter would
    silently restart, #1989).  The write is the guarded ``write_engram_config``."""
    if not CONFIG_PATH.exists():
        raise _config_io.ConfigMissingError(CONFIG_PATH)
    config = _config_io.read_config_json(CONFIG_PATH)
    if "memory" not in config:
        config["memory"] = {}
    config["memory"]["current_turn"] = turn
    _config_io.write_engram_config(CONFIG_PATH, config)


def _write_feeling_nudge(source: str) -> bool:
    """Write the feeling-nudge marker for `source`.

    Idempotent: overwrites any existing marker. Returns True on success.
    Best-effort — never raises; failures are silent because nudge writing
    must not block the calling tool.
    """
    if source not in FEELING_NUDGE_SOURCES:
        return False
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        marker = {
            "source": source,
            "fired_at": _now(),
            "fired_at_turn": _get_current_turn(),
            "ttl_turns": FEELING_NUDGE_TTL_TURNS,
        }
        FEELING_NUDGE_MARKER.write_text(json.dumps(marker), encoding="utf-8")
        return True
    except OSError:
        return False


def _take_feeling_nudge() -> "tuple[Optional[str], Optional[bytes]]":
    """Take the feeling-nudge marker: (source, the file's bytes) for a valid, unexpired marker; else (None, None).

    Taken in ONE step: the marker is renamed to a new name in the same folder, then that file is read and removed,
    so of two processes one gets it and the other sees no file. A process that dies between the two leaves a stray
    `<marker>.taken-*` file that nothing reads.

    Expiry rule: if `current_turn - fired_at_turn > ttl_turns`, the marker is treated as absent, so stale markers
    cannot bleed across compactions or long idle periods. A damaged marker (not a JSON object, a source that is no
    string, a turn or lifetime that is no int, bytes that are not UTF-8) is removed and counts as no marker.

    The bytes are for `_put_back_feeling_nudge`: a marker that was expired, of an unknown source or damaged gives
    none, so it is never put back.

    The turn is read before the marker is touched: a turn that cannot be read raises, and the marker stays."""
    if not FEELING_NUDGE_MARKER.exists():
        return None, None
    current_turn = _get_current_turn()
    if not isinstance(current_turn, (int, float)):
        raise TypeError("config.json holds a current_turn that is no number")
    taken = FEELING_NUDGE_MARKER.with_name(f"{FEELING_NUDGE_MARKER.name}.taken-{os.getpid()}-{_uuid.uuid4().hex[:8]}")
    try:
        os.rename(FEELING_NUDGE_MARKER, taken)
    except OSError:
        return None, None
    try:
        raw = taken.read_bytes()
    except OSError:
        return None, None
    finally:
        with contextlib.suppress(OSError):
            taken.unlink()
    try:
        marker = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # ValueError: bad JSON and bytes that are not UTF-8
        return None, None
    if not isinstance(marker, dict):
        return None, None
    source = marker.get("source")
    fired_at_turn = marker.get("fired_at_turn", 0)
    ttl_turns = marker.get("ttl_turns", FEELING_NUDGE_TTL_TURNS)
    if not isinstance(source, str) or type(fired_at_turn) is not int or type(ttl_turns) is not int:
        return None, None
    if source not in FEELING_NUDGE_SOURCES or (current_turn - fired_at_turn) > ttl_turns:
        return None, None
    return source, raw


def _put_back_feeling_nudge(raw: bytes) -> None:
    """Put a taken marker back with the same bytes (its turn and lifetime unchanged), only if no marker is there:
    a temp file in the same folder, then a hard link to the marker's name, so it is never seen half written and
    never overwrites a newer one. Never raises. On a filesystem without hard links the nudge is lost, and a log
    line says so."""
    temp = FEELING_NUDGE_MARKER.with_name(f"{FEELING_NUDGE_MARKER.name}.put-{os.getpid()}-{_uuid.uuid4().hex[:8]}")
    try:
        with open(temp, "xb") as handle:
            handle.write(raw)
        try:
            os.link(temp, FEELING_NUDGE_MARKER)
        except FileExistsError:
            pass  # a newer marker is there: it stays
    except OSError as exc:
        logging.getLogger(__name__).warning("the feeling nudge could not be put back and is lost (%s)",
                                            type(exc).__name__)
    finally:
        with contextlib.suppress(OSError):
            temp.unlink()


def _read_and_clear_feeling_nudge() -> Optional[str]:
    """Read the feeling-nudge marker and clear it atomically.

    Returns the source string ("post_compact" / "nap_checkpoint" /
    "dream_review") if a valid, unexpired marker exists; otherwise None.
    See `_take_feeling_nudge` for the expiry and damage rules.

    Apart from `_take_feeling_nudge`, no code removes the marker. Read-and-clear
    keeps the trust model simple: each marker can drive at most one feeling
    report.
    """
    return _take_feeling_nudge()[0]


def _git_sha_for_file(path: Path) -> Optional[str]:
    """Return the git SHA of a file's HEAD content, or 'dirty' if uncommitted.

    Used to fingerprint CLAUDE.md at feeling-report write time.
    Returns None if the file is not in any git repo or git is unavailable.
    """
    try:
        if not path.exists():
            return None
        repo_dir = path.parent
        # Find the repo root by walking up.
        for _ in range(20):
            if (repo_dir / ".git").exists():
                break
            if repo_dir.parent == repo_dir:
                return None
            repo_dir = repo_dir.parent
        else:
            return None

        # Get the SHA of the file at HEAD.
        result = subprocess.run(
            [GIT_EXE, "rev-parse", f"HEAD:{path.relative_to(repo_dir).as_posix()}"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None
        head_sha = result.stdout.strip()

        # Check whether the working copy matches HEAD.
        diff_result = subprocess.run(
            [GIT_EXE, "diff", "--quiet", "HEAD", "--", str(path)],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if diff_result.returncode != 0:
            return "dirty"
        return head_sha
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
        return None


def _compute_importance(base: float, turn: int, decay_base: float = None) -> float:
    """Compute importance score: base × a^turn."""
    if decay_base is None:
        decay_base = _get_memory_config().get("decay_base", 1.014)
    return _restamp.compute_importance(base, turn, decay_base)


def _importance_base_for_node(
    confidence: float,
    surprise: float = 0.0,
) -> float:
    """Compute base importance from confidence and surprise factor.

    surprise: 0.0 (confirmatory) to 1.0 (highly surprising/contradictory).
    Formula: confidence × (1 + surprise), so surprising hard_data can reach ~1.9.
    """
    return round(confidence * (1.0 + surprise), 4)


# SEARCH_EXCLUDED_TYPES, _not_search_excluded_sql and _searchable_where_sql are
# defined ONCE in engram_search_rules.py (imported at the top of this file):
# the ONE definition of "not searchable" (Lei 2026-10-08, tracker #2005 §4).
# Node types in that set are reached by TRAVERSAL (cites edges, engram_inspect,
# engram_get_subgraph, engram_list), never by SEARCH (FTS or semantic), and they
# take no part in the importance anchor or the searchable count.
# Do NOT hand-write ``type != 'evidence'`` elsewhere.


def _count_searchable(conn: sqlite3.Connection) -> int:
    """Every current note search can reach (_searchable_where_sql): the
    ``searchable`` count of checkpoint, reflect and diagnose."""
    return conn.execute(
        f"SELECT COUNT(*) as c FROM nodes WHERE {_searchable_where_sql()}"
    ).fetchone()["c"]


def _importance_anchor(conn: sqlite3.Connection) -> float:
    """The anchor that normalises importance in the ranking.

    The smallest positive importance among the N most important searchable
    notes (all of them when there are at most N), where N is
    memory.tier2_max_nodes. The setting has this one job: it sets the anchor
    that normalises importance in the ranking; it limits nothing (#3058, #5501).
    Notes less important than the anchor are searched and returned like any
    other: their importance amplifier is smaller, and relevance can still rank
    them first. Taking the smallest importance of the whole graph instead would
    change how much importance weighs as the graph grows past N.

    Only the searchable population (_searchable_where_sql: current and not a
    SEARCH_EXCLUDED_TYPES type, i.e. evidence today) is ranked.

    Returns 1.0 (no-op normalisation) for an empty or degenerate graph rather
    than dividing by zero. The idx_nodes_importance index makes this O(log n).
    """
    max_nodes = _get_memory_config().get("tier2_max_nodes", DEFAULT_TIER2_MAX_NODES)
    # The importance of the Nth most important searchable note; no row when
    # there are fewer than N, and then every note is at or above the cutoff.
    row = conn.execute(
        f"""SELECT importance_score FROM nodes
           WHERE {_searchable_where_sql()}
           ORDER BY importance_score DESC
           LIMIT 1 OFFSET ?""",
        # OFFSET takes only a whole number SQLite can hold. min() keeps its
        # first argument against nan, so 2**62 stays first.
        (int(min(2**62, max_nodes)) - 1,),
    ).fetchone()
    cutoff = (row["importance_score"] or 0.0) if row else 0.0
    row = conn.execute(
        "SELECT MIN(importance_score) FROM nodes "
        f"WHERE {_searchable_where_sql()} AND importance_score > 0 "
        "  AND importance_score >= ?",
        (max(0.0, cutoff),),
    ).fetchone()
    if row is None or row[0] is None or row[0] <= 0:
        return 1.0
    return row[0]


def _add_history_row(conn: sqlite3.Connection, timestamp: str, turn: int,
                     checkpoint_mode: str, metrics: dict) -> None:
    """Add a checkpoint's row to diagnostic_history; the caller commits.

    ``count_basis`` says what the row's counts range over. A row without the key
    used the older count.

    Older versions stored a full node-id list in the newest row
    (``recall_set_continuity.tier2_ids``). The list is stripped from the row
    directly before the new one; every other key of that row stays. Best
    effort: a failure there never breaks the checkpoint.
    """
    try:
        prior = conn.execute(
            "SELECT id, metrics FROM diagnostic_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
        stored = json.loads(prior["metrics"]) if prior else None
        block = stored.get("recall_set_continuity") if isinstance(stored, dict) else None
        if isinstance(block, dict) and "tier2_ids" in block:
            del block["tier2_ids"]
            conn.execute(
                "UPDATE diagnostic_history SET metrics = ? WHERE id = ?",
                (json.dumps(stored), prior["id"]),
            )
    except Exception:
        pass
    conn.execute(
        """INSERT INTO diagnostic_history (timestamp, turn, checkpoint_mode, metrics)
           VALUES (?, ?, ?, ?)""",
        (timestamp, turn, checkpoint_mode,
         json.dumps({**metrics, "count_basis": "all_searchable"})),
    )


def _stamp_new_node(conn: sqlite3.Connection, node_id: str,
                     confidence: float = 0.5, surprise: float = 0.0,
                     importance_base: float = None, role: "Optional[str]" = None) -> "EmbeddingOutcome":
    """Set importance and compute embedding on a freshly created node.

    `role` (#5473): which block of a lent SET of vector blocks this stamp takes (`PREPARED_ROLES`). It matters only
    while a set is lent (`prepared_embeddings`); with no set lent it is ignored.

    By default, importance_base is derived from confidence/surprise via
    _importance_base_for_node. Pass importance_base explicitly to anchor a
    node at a fixed value instead (e.g. cornerstones anchor at 2.0) --
    confidence/surprise are then ignored for the importance computation,
    which avoids computing a throwaway interim value the caller would
    otherwise immediately overwrite [alpha#2250].

    #345 PR3 B1: RETURNS the EmbeddingOutcome (previously discarded) so
    every node-creating tool impl can propagate a failed embed into its
    own response (B4). Embedding is computed via
    _compute_and_store_embedding_with_revive, not the bare
    _compute_and_store_embedding -- the write path gets the B2/B3 in-write
    revive + cooldown + flag behaviour; _reembed_nodes (the backfill/
    restore path) still calls the bare function directly and is
    unaffected by any of this.
    """
    base = (importance_base if importance_base is not None
            else _importance_base_for_node(confidence, surprise))
    turn = _get_current_turn()
    score = _compute_importance(base, turn)
    conn.execute(
        "UPDATE nodes SET importance_base = ?, importance_score = ?, recall_turn = ? WHERE id = ?",
        (base, score, turn, node_id),
    )
    # Compute and store embedding (#345 PR3: with in-write revive). While a set of blocks is lent, the set alone
    # decides, and a stamp it has no block for is refused: it never embeds.
    if _PREPARED_BLOCKS.get() is not None:
        outcome = _store_prepared_embedding(conn, node_id, _prepared_block_for_role(role))
    else:
        outcome = _compute_and_store_embedding_with_revive(conn, node_id)
    # Log creation event to edit_history
    row = conn.execute(
        "SELECT type, confidence FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if row:
        _log_edit(conn, "created", node_id, row["type"],
                  {"confidence": row["confidence"]})
    return outcome


def _utility_reward(conn: sqlite3.Connection, node_ids: list[str], action: str) -> int:
    """Bump utility_score for each node_id using Q_new = Q_old + α(1 - Q_old).

    α is determined by the USE action (USE_ALPHA[action]); missing actions
    fall back to USE_ALPHA_DEFAULT. Q is rounded to 6 decimals to match
    prior storage format. IDs not in the nodes table are silently skipped
    (the substrate may be passed a shape-matching token that isn't a real
    node, e.g. from a regex scan). Duplicates in `node_ids` are collapsed
    to a single bump per ID — one engagement action equals one bump,
    regardless of how many times the same ID appears in the call's input
    (e.g. comma-split supporting_ids with the same node listed twice).
    Returns the count of nodes updated.

    The sequence (bump, then restamp when the action is in
    `engram_restamp.RESTAMP_ACTIONS`) is owned by `engram_restamp.use_reward`.
    The restamp is decoration on a write: it must never abort or roll back the
    write, nor lose the utility bump, so use_reward reads the memory config
    inside a guard (lazily -- `_get_memory_config` is passed uncalled) and runs
    the restamp in a SAVEPOINT; a failure of either comes back as
    `restamp_error` and is logged here as a WARNING -- visible, never silent.

    Caller is responsible for committing the connection after this call
    returns — `_utility_reward` issues UPDATEs but does not commit. Direct
    callers (engram_inspect, engram_get_subgraph) commit explicitly;
    `_create_derivation` relies on `_derive_impl` / `_resolve_impl` to
    commit the surrounding transaction.
    """
    result = _restamp.use_reward(
        conn, node_ids, action, memory_config=_get_memory_config
    )
    if result.restamp_error:
        # #5437: under an owner write an error inside the restamp savepoint fails the whole write. A config that
        # cannot be read fails before the savepoint opens and stays a warning, as on the direct path.
        if _OWNER_WRITE.get() is not None and result.restamp_error.startswith("restamp:"):
            raise OwnerWriteFailed("the recall restamp failed inside its savepoint")
        logging.getLogger(__name__).warning(
            "recall_turn restamp not applied for action=%s (%d node(s)): %s",
            action, result.bumped, result.restamp_error,
        )
    return result.bumped


def _is_observation_node(conn: sqlite3.Connection, node_id: str) -> bool:
    """True iff `node_id` exists and its `nodes.type` is in the observation
    family (`observation_factual`, `observation_predictive`: the prefix
    predicate, so a new `observation_*` type joins by default). A missing row
    is not an observation."""
    row = conn.execute("SELECT type FROM nodes WHERE id = ?", (node_id,)).fetchone()
    return bool(row) and str(row[0]).startswith("observation_")


def _cites_pair_error(conn: sqlite3.Connection, source_id: str,
                      target_id: str) -> "str | None":
    """The ONE definition of which (source, target) pairs may carry `cites`:
    an observation source and an `ev_` evidence target. Returns None when the
    pair is accepted, else the refusal text (target checked first). Used by
    `_insert_cites_edge` (the writer) and by `engram_retype_edge`'s guard,
    which refuses to retype an edge of an accepted pair: that edge is
    provenance."""
    if not str(target_id).startswith("ev_"):
        return (
            "cites targets evidence nodes only; use 'about' for a context "
            f"reference: {target_id}"
        )
    if not _is_observation_node(conn, source_id):
        return (
            "cites carries observation->evidence only; source is not an "
            f"observation node: {source_id}"
        )
    return None


def _insert_cites_edge(conn: sqlite3.Connection, source_id: str, target_id: str,
                       now: str) -> None:
    """The ONLY writer of relation 'cites' (#2243, Lei's ruling 2026-10-06).

    `cites` carries observation -> evidence ONLY. Refuses with ValueError when
    the target is not an `ev_` node (use 'about' for a context reference) or
    the source row is not an observation node (read from `nodes.type`; the
    source row must already exist, which every writer guarantees by inserting
    its node before its edges). Writes nothing on refusal. A duplicate edge
    raises sqlite3.IntegrityError as before; callers keep their wrapper.
    """
    err = _cites_pair_error(conn, source_id, target_id)
    if err is not None:
        raise ValueError(err)
    conn.execute(
        "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'cites', ?)",
        (source_id, target_id, now),
    )


def _insert_context_edge(conn: sqlite3.Connection, source_id: str, target_id: str,
                         now: str) -> None:
    """Write a context-reference edge (`context_ids` / `implements_ids`).

    `cites` only when the source is an observation AND the target is an `ev_`
    node (delegating to `_insert_cites_edge`); everything else is `about`, a
    non-provenance, non-DAG relation (#2243). Duplicate edges raise
    sqlite3.IntegrityError exactly as the raw INSERTs did.
    """
    if str(target_id).startswith("ev_") and _is_observation_node(conn, source_id):
        _insert_cites_edge(conn, source_id, target_id, now)
        return
    conn.execute(
        "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'about', ?)",
        (source_id, target_id, now),
    )


def _without_self_id(ids: list, node_id: str) -> list:
    """`ids` (context_ids / implements_ids) without the id of the node being created (#5524).

    A creator inserts its node before it looks its context ids up, so a guessed next id would pass the existence
    check. It counts as unknown: no edge, not listed as used, no reward. Call it as soon as `_next_id` has spoken.
    """
    return [i for i in ids if i != node_id]


def _log_edit(conn: sqlite3.Connection, action: str, node_id: str,
              node_type: str, details: dict | None = None, strict: bool = False):
    """Append an entry to the edit_history audit trail. Best-effort, never raises, except under an owner write
    (#5437), where a failed insert raises `OwnerWriteFailed` so the whole write rolls back. ``strict=True``
    (#1824: engram_resolve, whose history row is part of ONE transaction with the edge and the status) makes a
    failed insert raise on the direct path too."""
    try:
        conn.execute(
            """INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (_now(), _get_current_turn(), action, node_id, node_type,
             json.dumps(details or {})),
        )
    except Exception as exc:
        if _OWNER_WRITE.get() is not None:
            raise OwnerWriteFailed("the audit-log insert failed") from exc
        if strict:
            raise
        # direct path: never block a mutation for logging failure


def _backfill_edit_history(conn: sqlite3.Connection):
    """One-time backfill: populate edit_history from existing nodes if empty.

    Idempotent — skips if edit_history already has rows.
    Creates 'created' entries for all existing nodes, plus 'retracted',
    'superseded', and 'resolved' entries inferred from edges and status.
    """
    count = conn.execute("SELECT COUNT(*) as c FROM edit_history").fetchone()["c"]
    if count > 0:
        return  # Already populated

    # 1. 'created' entry for every node
    nodes = conn.execute(
        "SELECT id, type, created_at, confidence, recall_turn FROM nodes"
    ).fetchall()
    for n in nodes:
        conn.execute(
            """INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details)
               VALUES (?, ?, 'created', ?, ?, ?)""",
            (n["created_at"], n["recall_turn"] or 0, n["id"], n["type"],
             json.dumps({"confidence": n["confidence"], "backfilled": True})),
        )

    # 2. 'superseded' entries from supersedes edges
    supersedes = conn.execute(
        """SELECT e.source_id, e.target_id, e.created_at, t.type
           FROM edges e JOIN nodes t ON e.target_id = t.id
           WHERE e.relation = 'supersedes'"""
    ).fetchall()
    for s in supersedes:
        conn.execute(
            """INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details)
               VALUES (?, 0, 'superseded', ?, ?, ?)""",
            (s["created_at"], s["target_id"], s["type"],
             json.dumps({"replaced_by": s["source_id"], "backfilled": True})),
        )

    # 3. 'retracted' entries from retracted nodes
    retracted = conn.execute(
        "SELECT id, type, metadata FROM nodes WHERE status = 'retracted'"
    ).fetchall()
    for r in retracted:
        # #3413: DB-init migration, must never crash. Reads only (edit_history
        # rows are written, the node's metadata is NOT), so nothing on disk is
        # replaced and the silent read helper is the right one: a write-side
        # log here would claim a replacement that does not happen.
        meta = _metadata_dict(r["metadata"])
        conn.execute(
            """INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details)
               VALUES (?, 0, 'retracted', ?, ?, ?)""",
            (meta.get("retracted_at", "1970-01-01T00:00:00"), r["id"], r["type"],
             json.dumps({"error_type": meta.get("error_type"), "backfilled": True})),
        )

    # 4. 'resolved' entries from resolves edges
    resolves = conn.execute(
        """SELECT e.source_id, e.target_id, e.created_at, t.type, t.status
           FROM edges e JOIN nodes t ON e.target_id = t.id
           WHERE e.relation = 'resolves'"""
    ).fetchall()
    for r in resolves:
        conn.execute(
            """INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details)
               VALUES (?, 0, 'resolved', ?, ?, ?)""",
            (r["created_at"], r["target_id"], r["type"],
             json.dumps({"resolved_by": r["source_id"], "status": r["status"],
                         "backfilled": True})),
        )


def _get_embedding_config() -> dict:
    """Get embedding configuration.

    No longer defaults (or reads) an `enabled` key (#345 PR2, A3) -- the
    toggle is retired; embeddings are mandatory. A config file that still
    carries a literal `enabled: false` is caught by the startup gate
    (server._embedding_startup_gate), which refuses to start before any
    caller of this function ever runs.
    """
    config = _config_io.read_config_json(CONFIG_PATH)
    return config.get("embedding", {"model": DEFAULT_EMBEDDING_MODEL})


# Mechanical hedge prefix _report_feeling_impl (engram_tasks.py) writes onto
# every feeling_report claim ("I reported feeling: " + full state text, no
# truncation as of #1952 PR2/#1875). Duplicated here (not imported from
# engram_tasks.py — engram_core.py must not depend on engram_tasks.py) so the
# embedding-text special case below can strip it before embedding; if
# _report_feeling_impl's prefix ever changes, this literal must change with
# it in lockstep.
_FEELING_REPORT_HEDGE_PREFIX = "I reported feeling: "


def _embedding_text_for_node(conn: sqlite3.Connection, node_id: str) -> str:
    """Determine the best text to embed for a node.

    For observations/derivations/questions: the claim text.
    For evidence: the source title.
    For predictions: the predicted event.
    For feeling_report: the claim with the mechanical hedge prefix
        ("I reported feeling: ") stripped — #1817/#1875: the claim is now the
        FULL untruncated report text, and embedding it WITH the hedge prefix
        would cluster every feeling_report node on the boilerplate phrase
        instead of their actual content (Kepler's design note, engram-alpha
        #1875 comment 2026-08-19T21:52:16Z).
    For contradictions: the description.

    #1817: recall_summary (and, if present, recall_keywords) are folded into
    the base text computed above — a curated one-line summary/keyword set
    written specifically to bridge vocabulary gaps previously had ZERO effect
    on embedding-based retrieval; this makes it load-bearing. recall_keywords
    is optional/weaker signal per #1817 but cheap to include, so it's folded
    in whenever present.

    #3075 C1: independent of `conn`'s own row_factory. A connection with
    row_factory=None (plain tuples — e.g. a caller that never opted into
    sqlite3.Row) previously raised TypeError on the dict-style `row["type"]`
    access below (and, transitively, inside _reflect_keywords' `row.keys()`
    call). Fixed by binding sqlite3.Row on a fresh CURSOR rather than
    trusting/mutating `conn.row_factory` — this leaves the connection's own
    row_factory untouched for every other caller sharing it, while
    guaranteeing dict-style access works here regardless of caller state.
    """
    _cur = conn.cursor()
    _cur.row_factory = sqlite3.Row
    row = _cur.execute(
        "SELECT type, claim, source_title, predicted_event, "
        "recall_summary, recall_keywords FROM nodes WHERE id = ?",
        (node_id,),
    ).fetchone()
    if not row:
        return ""

    return _embedding_text_from_fields(
        row["type"], row["claim"], row["recall_summary"], row["recall_keywords"],
        source_title=row["source_title"], predicted_event=row["predicted_event"])


def _embedding_text_from_fields(node_type: str, claim, recall_summary=None, recall_keywords=None, *,
                                source_title=None, predicted_event=None) -> str:
    """The one rule for the text a node's vector is made from, over the node's fields. `_embedding_text_for_node`
    applies it to a stored row; a caller that has no row yet (the server, before an owner create) applies it to the
    values the row will hold. `recall_keywords` is the stored JSON string."""
    if node_type == "evidence":
        base = source_title or ""
    elif node_type == "prediction":
        base = predicted_event or claim or ""
    elif node_type == "feeling_report":
        base = (claim or "").removeprefix(_FEELING_REPORT_HEDGE_PREFIX)
    else:
        base = claim or ""

    if recall_summary:
        base = f"{base}\n{recall_summary}" if base else recall_summary

    keywords = _reflect_keywords({"recall_keywords": recall_keywords})
    if keywords:
        keywords_str = " ".join(str(kw) for kw in keywords if kw)
        if keywords_str:
            base = f"{base} {keywords_str}" if base else keywords_str

    return base


def _count_missing_embeddings(conn: sqlite3.Connection) -> int:
    """Count nodes GENUINELY missing an embedding (#3075 C5 round 4,
    Borges's design ruling on PR#3076).

    "Missing" = is_current=1 AND embedding IS NULL AND the node has
    embeddable text, per the exact same rule _embedding_text_for_node /
    _compute_and_store_embedding already apply (a non-empty result from
    _embedding_text_for_node). A node with no embeddable text (e.g. an
    evidence node with no source_title) is a PERMANENT, EXPECTED skip per
    EmbeddingOutcome's own docstring — it is never going to embed, no
    matter how many restore passes run, so counting it as "missing" is
    what caused two separate, opposite-direction bugs before this round:

    - Round 2's DETECTION site used a raw `embedding IS NULL` COUNT(*),
      with no skip-awareness at all — so a permanently-unembeddable graph
      set the restore flag (and spawned a wasted regeneration thread) on
      every single process start, forever.
    - Round 3's COMPLETION site (_finalize_embedding_restore_flag) went
      the other way: it trusted the just-completed pass's own
      `counts["failed"]` tally instead of re-checking state. Since
      EmbeddingOutcome.status == "skipped" covered THREE distinct causes
      uniformly at the time (disabled-by-config, embedder-unavailable,
      empty-text — #345 PR2 later retired the first; see that type's own
      docstring), an embedder that dropped BETWEEN
      the synchronous detection gate scheduling the pass and the pass
      itself actually running made every node report "skipped" (not
      "failed"), so counts["failed"] == 0 and round 3 silently CLEARED
      the flag while real, embeddable content stayed un-embedded — the
      round-3 reviewer-fairy's own reproduced blocker.

    Deciding from the resulting STATE (this function), not from a pass's
    own history, makes neither prior failure mode representable: a state
    re-count can't be fooled by WHY a node stayed NULL. Used at BOTH the
    detection site (_run_db_one_time_setup) and the completion site
    (_finalize_embedding_restore_flag), so "missing an embedding" is
    defined exactly once, not duplicated per call site.

    Necessarily a Python-side scan, not pure SQL — embeddable-ness
    depends on per-node content (claim / source_title / predicted_event /
    recall_summary / recall_keywords, per _embedding_text_for_node's own
    type-branch logic), so this function reuses that logic directly
    rather than hand-duplicating a second copy of it in SQL.
    """
    node_ids = [
        r[0] for r in conn.execute(
            "SELECT id FROM nodes WHERE is_current=1 AND embedding IS NULL"
        ).fetchall()
    ]
    return sum(1 for nid in node_ids if _embedding_text_for_node(conn, nid))


def _safe_count_missing_embeddings(conn: sqlite3.Connection) -> int:
    """Non-throwing wrapper around _count_missing_embeddings, for the
    WRITE PATH ONLY (#345 PR3 M1, Mira's BLOCKER on PR#3343's round-4
    review + Kepler's clarification on the ruling).

    _count_missing_embeddings re-runs _embedding_text_for_node over EVERY
    node currently missing an embedding -- including the node THIS write
    just failed on. When that node's own text-extraction bug is
    PERSISTENT (not the one-shot fault TestK2StageContractCells'
    parametrized "text" case exercises), _count_missing_embeddings
    re-raises the very same exception while
    _compute_and_store_embedding_with_revive is building the restore
    flag's null_count -- so the flag/count path itself threw: no flag was
    ever set, nothing was reported, and the exception escaped all the way
    out of _stamp_new_node (Mira's reproduction: a single claim node with
    _embedding_text_for_node patched to always raise).

    Falls back to a plain SQL count of current nodes with a NULL
    embedding when the precise scan raises -- that query touches no
    per-node Python logic, so the same persistent fault cannot make it
    raise too. Per Kepler's clarification, this still counts the
    just-failed node as debt (it has a NULL embedding, so the raw SQL
    COUNT includes it), the stage is already recorded on the
    EmbeddingOutcome by _compute_and_store_embedding itself, and this
    function never re-raises out of the write-path wrapper.

    The fallback MAY OVER-count: it has no way to skip permanently-
    unembeddable node types (e.g. an evidence node with no source_title),
    which the precise scan's own _embedding_text_for_node call
    deliberately excludes (see _count_missing_embeddings' own docstring).
    An over-count is the safe direction here -- it can only make the
    restore flag's null_count too HIGH, never silently hide real debt --
    and the next sleep backfill's own fresh, precise
    _count_missing_embeddings call (outside this write path) corrects it
    either way.
    """
    try:
        return _count_missing_embeddings(conn)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "null-count scan raised while building the write-time restore "
            "flag: %r -- falling back to a raw NULL-embedding SQL count "
            "(may over-count permanently-unembeddable node types).", exc,
        )
        return conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE is_current=1 AND embedding IS NULL"
        ).fetchone()[0]


class EmbeddingOutcome(NamedTuple):
    """Return value of _compute_and_store_embedding (#3075 C2).

    status: one of "embedded" / "skipped" / "failed" — never bare None any
        more; every call site must interpret an explicit status.
      - "skipped": an EXPECTED no-op — the embedder unavailable, or empty
        text for this node type (#345 PR2 retired the third cause,
        "embeddings disabled via config": that key is now fatal at
        startup, so a running server can never reach this status for that
        reason). No WARNING logged; this is normal, silent operation.
      - "embedded": the JSON nodes.embedding write succeeded (the canonical
        store). vec_mirror_ok is False if the vec_nodes KNN mirror-write
        degraded (a TOLERATED failure — JSON stays authoritative — but now
        visible/countable here instead of silently swallowed).
      - "failed": an UNEXPECTED error — a bad text-function result (e.g. the
        original TypeError-on-tuple-row_factory bug class), an exception (or
        an empty/None result despite the embedder reporting available) from
        embed(), or a DB error on the UPDATE. Logged at WARNING level by this
        function — never silent.
    node_id: the node this outcome describes.
    detail: exception type/message when status == "failed"; None otherwise.

    #345 PR3 B1/B2: three further fields, all defaulted so every EXISTING
    constructor call (this file, tests) is untouched. Populated ONLY by
    _compute_and_store_embedding_with_revive (the write-path wrapper
    _stamp_new_node calls) -- never by _compute_and_store_embedding itself,
    which stays exactly as it was for every OTHER caller (_reembed_nodes /
    the backfill tool / the sleep skill), per Kepler's "the write path
    must not reach across" and this PR's own choice not to touch those
    call sites:
      - revive_attempted_at: UTC ISO timestamp of the in-write revive
        attempt (None if the final status never needed one, i.e. the
        first try already embedded).
      - revive_result: "recovered" | "still-failing" | "cooldown" | None.
      - next_revive_not_before: UTC ISO timestamp before which the next
        revive attempt is refused, set whenever revive_result is
        "still-failing" or "cooldown"; None otherwise.

    Round 2 (R2): a `stage` field, set by _compute_and_store_embedding on
    EVERY "failed" outcome (None for "skipped"/"embedded"), naming WHICH of
    the three distinct failure points produced it:
      - "embed": the embedder itself -- embed() raised, or returned an
        empty/None vector despite is_available()/non-empty text. The ONLY
        stage the write-path wrapper may revive, start a cooldown for, or
        describe as "embedder down" -- the other two stages are not an
        embedder-health signal at all.
      - "text": _embedding_text_for_node raised (e.g. the original
        TypeError-on-tuple-row_factory bug class) -- a bug in extracting
        this node's embeddable text, unrelated to the embedder.
      - "store": the nodes.embedding UPDATE itself raised (e.g. "database
        is locked") -- the vector was computed fine; only persisting it
        failed.
    Any failure this function cannot attribute to one of the three stages
    above (e.g. a config-read error ahead of all three) still gets a stage
    -- defaulted to "embed", the closest-fit bucket, since the broad
    except below was always the embedding pipeline's own catch-all and
    this preserves its existing revive-and-flag behavior for genuinely
    unanticipated exceptions rather than silently skipping it. Judgment
    call -- flagged in the PR handoff.
    """
    status: str
    node_id: str
    detail: str | None = None
    vec_mirror_ok: bool = True
    revive_attempted_at: str | None = None
    revive_result: str | None = None
    next_revive_not_before: str | None = None
    stage: str | None = None


# #345 PR3 B2 Rider 1 (Kepler's ruling): after an in-write revive still
# fails, the model goes back into a cooldown so a burst of writes against a
# genuinely-dead model pays one reload attempt, not one per node. 300s is a
# judgment call within Kepler's stated range ("a few minutes is right —
# long enough that a burst of writes pays once, short enough that a
# transient recovers within a session"), matching this file's existing
# constant-naming convention (_REGENERATION_LEASE_STALENESS_SECONDS).
EMBED_REVIVE_COOLDOWN_S = 300


def _put_vec_row(conn: sqlite3.Connection, node_id: str, serialized: bytes) -> None:
    """Put one vector into the `vec_nodes` mirror: add the row if the node has none, else replace it where it is.

    It looks first. A replaced row is an UPDATE, so it stays in its sqlite-vec chunk; a delete and an insert would
    move it to the newest chunk and so now and then open a chunk or drop one. A new row is an INSERT and nothing
    else, so a create never prepares an UPDATE. The UPDATE's own count must be exactly 1 (`node_id` is the primary
    key); any other count raises and nothing is inserted. Every error goes through: no savepoint, no commit, nothing
    logged. The caller owns all of that. The caller has already written in this transaction, so the write lock is
    held between the look and the write and nothing can come between them. A count other than 1 is a RuntimeError,
    never an `sqlite3.OperationalError`: `_store_embedding_vector` swallows that type without a warning."""
    if conn.execute("SELECT 1 FROM vec_nodes WHERE node_id = ?", (node_id,)).fetchone() is None:
        conn.execute("INSERT INTO vec_nodes(node_id, embedding) VALUES (?, ?)", (node_id, serialized))
        return
    count = conn.execute(
        "UPDATE vec_nodes SET embedding = ? WHERE node_id = ?", (serialized, node_id),
    ).rowcount
    if type(count) is not int or count != 1:
        raise RuntimeError(f"vec_nodes UPDATE matched {count!r} rows for one node_id; expected exactly 1")


def _store_embedding_vector(
    conn: sqlite3.Connection, node_id: str, vector: list,
) -> "EmbeddingOutcome":
    """Persist an already-computed vector: the STORE step of
    _compute_and_store_embedding, extracted (#4651 part A) so the compute path
    and the prepared-vector publication path write through ONE function.

    Returns EmbeddingOutcome(status="failed", stage="store") when the
    nodes.embedding UPDATE raises (WARNING logged), else
    EmbeddingOutcome(status="embedded", vec_mirror_ok=...). The vec mirror keeps
    its tolerated-degradation rules (see the inline comments). Never raises for
    a store/mirror failure; does not commit.
    """
    # Stage "store" (#345 PR3 R2): the vector computed fine; only
    # persisting it failed (e.g. "database is locked") -- not an
    # embedder-health signal, so no revive/cooldown either.
    try:
        conn.execute(
            "UPDATE nodes SET embedding = ? WHERE id = ?",
            (json.dumps(vector), node_id),
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "embedding STORE FAILED for node %s: %r — vector computed "
            "but not persisted; node left without an embedding.",
            node_id, exc,
        )
        return EmbeddingOutcome(
            status="failed", node_id=node_id, detail=repr(exc), stage="store",
        )
    vec_mirror_ok = True
    # Mirror into the vec KNN index. A re-embedded row is replaced in place
    # (see _put_vec_row): it stays in its chunk, so no chunk is opened or
    # dropped.
    if _VEC_BACKEND_AVAILABLE and _sqlite_vec is not None and len(vector) == 384:
        try:
            _put_vec_row(conn, node_id, _sqlite_vec.serialize_float32(vector))
        except sqlite3.OperationalError:
            # vec_nodes missing/locked -- the LONG-TOLERATED #3075
            # contract (#3075 C2 explicitly keeps this non-fatal):
            # SILENT degradation, no WARNING. Round 4 (M3, Mira's own
            # regression on her round-3 R-S2 fix below): #3075's own
            # minimal test fixtures have no vec_nodes table at all, so
            # on any seat where sqlite-vec IS actually available this
            # exact exception fires on EVERY write in those fixtures
            # -- R-S2's single widened `except Exception` logged a
            # WARNING here too, which turned two previously-green
            # #3075 tests (test_enabled_false_is_ignored_still_embeds,
            # test_all_succeed) red on such a seat. Kept separate from
            # the branch below so this one specific, long-tolerated
            # exception type stays exactly as quiet as it always was.
            vec_mirror_ok = False
        except Exception as exc:
            # Any OTHER exception from this step (round 3, R-S2 --
            # e.g. _sqlite_vec.serialize_float32 raising) — JSON still
            # canonical either way. Still a TOLERATED degradation
            # (#3075 C2), but now visible via a WARNING instead of
            # being silently swallowed. Narrowed to only
            # sqlite3.OperationalError before R-S2 — any OTHER
            # exception type here fell through to the outer catch-all
            # below, which defaults stage="embed" and wrongly implies
            # the embedder (not the vec mirror) is unhealthy, even
            # though both the embedder and the canonical
            # nodes.embedding write already succeeded.
            logging.getLogger(__name__).warning(
                "vec_nodes mirror write failed for node %s: %r -- the "
                "canonical nodes.embedding write succeeded; KNN index "
                "degraded for this node.", node_id, exc,
            )
            vec_mirror_ok = False
    return EmbeddingOutcome(
        status="embedded", node_id=node_id, vec_mirror_ok=vec_mirror_ok,
    )


def _compute_and_store_embedding(conn: sqlite3.Connection, node_id: str) -> "EmbeddingOutcome":
    """Compute embedding for a node and store it.

    Returns an EmbeddingOutcome distinguishing EXPECTED no-ops ("skipped")
    from UNEXPECTED failures ("failed") — see EmbeddingOutcome's own
    docstring for the full contract (#3075 C2). Unexpected failures are
    logged at WARNING level (never silently swallowed, unlike the old bare
    `except Exception: pass`).

    Writes to BOTH nodes.embedding (JSON, human-readable, used for backfill
    and debugging) AND vec_nodes (the KNN index, if the sqlite-vec extension
    is loaded). Mirror-write keeps the two stores consistent — if sqlite-vec
    is ever unloaded the JSON column remains authoritative.
    """
    try:
        emb_config = _get_embedding_config()
        if not _embedder.is_available():
            return EmbeddingOutcome(status="skipped", node_id=node_id)

        # Stage "text" (#345 PR3 R2): a bug extracting this node's
        # embeddable text (e.g. the original TypeError-on-tuple-
        # row_factory bug class) is unrelated to the embedder's health --
        # tagged separately so the write path never revives/cooldowns the
        # embedder, or claims it is "down", for a text-extraction bug.
        try:
            text = _embedding_text_for_node(conn, node_id)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "embedding text extraction FAILED for node %s: %r — node "
                "left without an embedding.",
                node_id, exc,
            )
            return EmbeddingOutcome(
                status="failed", node_id=node_id, detail=repr(exc), stage="text",
            )
        if not text:
            return EmbeddingOutcome(status="skipped", node_id=node_id)

        model_name = emb_config.get("model", DEFAULT_EMBEDDING_MODEL)

        # Stage "embed" (#345 PR3 R2): the only stage the write-path
        # wrapper may revive, cooldown, or call "embedder down".
        try:
            vector = _embedder.embed(text, model_name)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "embedding computation FAILED for node %s: %r — node left "
                "without an embedding (recall degraded for this node until "
                "re-embedded).",
                node_id, exc,
            )
            return EmbeddingOutcome(
                status="failed", node_id=node_id, detail=repr(exc), stage="embed",
            )
        if not vector:
            # The embedder reported itself available and the text was
            # non-empty, yet no vector came back (no exception raised) —
            # e.g. the model failed to load after is_available()'s cheaper
            # import-only check passed. Genuinely unexpected, not a normal
            # skip — must not be silent (#3075 C2).
            logging.getLogger(__name__).warning(
                "embedding computation for node %s produced no vector "
                "(embedder reported available but embed() returned "
                "empty/None) — node left without an embedding.",
                node_id,
            )
            return EmbeddingOutcome(
                status="failed", node_id=node_id,
                detail="embed() returned empty/None", stage="embed",
            )

        # Stage "store" (#345 PR3 R2): see _store_embedding_vector.
        return _store_embedding_vector(conn, node_id, vector)
    except Exception as exc:
        # Anything NOT already attributed to "text"/"embed"/"store" above
        # (e.g. a config-read error ahead of all three) -- defaulted to
        # "embed", the closest-fit bucket; see EmbeddingOutcome's docstring.
        logging.getLogger(__name__).warning(
            "embedding computation FAILED for node %s: %r — node left "
            "without an embedding (recall degraded for this node until "
            "re-embedded).",
            node_id, exc,
        )
        return EmbeddingOutcome(
            status="failed", node_id=node_id, detail=repr(exc), stage="embed",
        )


def _maybe_clear_write_embed_failed_flag(conn: sqlite3.Connection) -> None:
    """Rider 3 (#345 PR3 B3, Kepler's ruling): react to a lingering
    `write-embed-failed` restore flag the moment SOME write embeds
    successfully (normally, or after a recovered in-write revive) --
    not only at the next sleep backfill ("a flag that says 'embedder
    down' for hours after it came back is the surface lying in the other
    direction").

    Called by _compute_and_store_embedding_with_revive on EVERY outcome
    whose final status is "embedded" (never "skipped" — a skip is not a
    recovery).

    Round 4 (M2, Kepler's ruling, seq 6540): a recovered write RECOUNTS
    rather than unconditionally clearing -- Mira's finding (round-4
    review on #3343) was that the embedder recovering proves only that
    the EMBEDDER is healthy again, not that every OTHER node is now
    embedded; the old unconditional clear made both hooks report
    all-clear (not_fully_restored=False, null_count=0) while a different,
    still-NULL node's debt silently disappeared from both readers until
    the next sleep scan happened to notice. The recount
    (_safe_count_missing_embeddings -- M1's non-throwing wrapper, used
    here too since this call sits on the same write path M1 was fixing)
    runs inside the caller's still-open transaction, same respect_lease/
    commit=False contract as before:
      - n == 0: every node is genuinely embedded now -- clear the row
        (unchanged from before this round).
      - n > 0: real per-node debt remains elsewhere -- REWRITE the row
        (not clear it) with null_count=n and cause
        "per-node-failures (write-embed-failed recovered at <T>)", so
        #3075's OWN backfill owns that debt from here on, and the write
        path stops claiming "embedder down" for a condition the embedder
        itself no longer has. Both hooks' readers (_check_embedding_
        restore_flag in engram-surface-hook.py and engram-session-start-
        hook.py) already report "NOT FULLY RESTORED" for any cause that
        doesn't start with "detection-failed" -- no hook change needed.

    NEVER acts on any OTHER cause (per-node-failures / embedder-unavailable
    / detection-failed / regeneration-* / the legacy disabled-by-config
    value) -- those belong to the restore pathway (#3075) and are cleared
    only by its own backfill, never by this write-time path. The
    startswith check (rather than equality) tolerates the cause string's
    trailing "revive <T> -> <R>; next revive not before <N>" suffix, which
    varies per write.

    Round 3 (R-S1): this clear/rewrite assumes one LIVE MCP server
    process per knowledge.db at a time -- a process restart (the flag
    persisting across the restart, then a later process's write clearing
    it) is the intended case this exists for. Two concurrent live
    processes against the same knowledge.db, each with its own
    EmbeddingManager singleton, are NOT covered: one process's lucky
    successful write could react to a
    flag that still accurately describes a DIFFERENT process's ongoing
    failure.
    """
    flag = _get_embedding_restore_flag(conn)
    cause = flag.get("cause") or ""
    if not cause.startswith("write-embed-failed"):
        return
    n = _safe_count_missing_embeddings(conn)
    if n == 0:
        _clear_embedding_restore_flag(conn, respect_lease=True, commit=False)
        return
    _set_embedding_restore_flag(
        conn,
        null_count=n,
        cause=f"per-node-failures (write-embed-failed recovered at {_now()})",
        respect_lease=True,
        commit=False,
    )


def _compute_and_store_embedding_with_revive(
    conn: sqlite3.Connection, node_id: str,
) -> "EmbeddingOutcome":
    """Write-path wrapper around _compute_and_store_embedding (#345 PR3
    B1-B3, per Kepler's binding ruling on issue #345).

    ONLY called from _stamp_new_node -- i.e. only on the write path. Every
    OTHER caller of _compute_and_store_embedding (_reembed_nodes, and
    therefore _reembed_all_nodes / _reembed_null_nodes / the backfill tool
    / the sleep skill's restore pass) is UNTOUCHED: this function wraps
    _compute_and_store_embedding rather than modifying it in place, so the
    revive/cooldown/flag-clear behaviour below applies only to node
    creation, never to a bulk restore pass (explicitly out of scope per
    the spec's DO NOT list: "change the backfill tool or the sleep
    skill").

    On a "failed" outcome whose stage is "embed" (R2), with no cooldown
    active for this model: calls EmbeddingManager.revive() once (drop +
    reload, in-process only, never touching the surface daemon), then
    retries the embed for this node ONCE in the same write (B2). If the
    retry embeds, the model's cooldown is cleared and any lingering
    `write-embed-failed` flag is cleared too (Rider 3). If the retry still
    fails, the model enters a cooldown (Rider 1: EMBED_REVIVE_COOLDOWN_S)
    and the restore flag is set with `respect_lease=True` (B3).

    On a "failed" outcome whose stage is "text" or "store" (R2): no
    revive, no cooldown -- the embedder itself is not implicated (the
    vector was computed correctly for "store"; text extraction is an
    unrelated bug for "text"). The flag is still set (`respect_lease=
    True`), with a cause naming the stage and detail directly, and
    revive_attempted_at/revive_result/next_revive_not_before all stay at
    their None defaults -- there was never a revive attempt to record.

    On a "failed" outcome DURING an active cooldown: no revive is
    attempted; revive_result is "cooldown" and next_revive_not_before
    echoes the existing cooldown deadline (Rider 1).

    On a first-try "embedded" outcome (the overwhelming common case, no
    revive ever attempted): still checks-and-maybe-clears a lingering
    `write-embed-failed` flag (Rider 3 applies to EVERY successful write,
    not only revived ones).

    "skipped" passes through unchanged -- no revive, no flag read/write
    (B4: skipped adds nothing to a tool's response, and Rider 3 is scoped
    to "embedded" outcomes only).

    Round 2 (R4): the revive above runs INSIDE the caller's open SQLite
    write transaction (_stamp_new_node has already executed its importance
    UPDATE on `conn` before calling this function, and does not commit
    until after it returns) -- an in-process model reload therefore holds
    that transaction open for its own duration.

    Round 4 (M4, Kepler's ruling seq 6544): the in-write cost bound is ONE
    LOCAL model load (seconds, disk-bound -- a genuine cold read off the
    local HuggingFace cache, NOT a cached in-process reload), at most
    once per EMBED_REVIVE_COOLDOWN_S (300s) per model, inside the writer
    lock. The earlier figure measured here (2026-10-03, one Mac seat,
    cached all-MiniLM-L6-v2, sentence-transformers already imported as it
    is in a running server: 0.06-0.26s per reload) was a cached
    in-process reload, not a disk-bound cache load, and is NOT an upper
    bound for this cost -- see EmbeddingManager.revive() and
    _load_model_local_only's own docstrings for why the write path never
    falls back to an online download (which WOULD be unbounded) for this
    specific call.

    Round 3 (R-B1, BLOCKER on reviewer comment 5972004666): every
    `_set_embedding_restore_flag` call reached from this function (and
    `_maybe_clear_write_embed_failed_flag`'s own `_clear_embedding_
    restore_flag` call) passes `commit=False` -- those two helpers
    predate this PR and always committed unconditionally, which is
    correct for their ORIGINAL callers (each owns its own isolated
    transaction) but was never safe once THIS function started calling
    them from inside `_stamp_new_node`'s caller's own open write
    transaction: an unconditional commit there would durably commit the
    caller's ENTIRE pending transaction early, not just the flag row,
    breaking the atomic-create contract several call sites document (e.g.
    engram_trust.py's "Atomic create" comment). `commit=False` here, the
    default `commit=True` everywhere else, so every pre-existing caller
    of either helper is unchanged. CLASS SWEEP (every function reachable
    from this wrapper, confirmed to neither commit nor roll back `conn`):
    _compute_and_store_embedding (and its own _embedding_text_for_node /
    `_embedder`.is_available/_load_model/embed calls -- none touch `conn`
    at all), _maybe_clear_write_embed_failed_flag,
    _get_embedding_restore_flag, _ensure_embedding_restore_state_table,
    _count_missing_embeddings, _get_embedding_config,
    `_embedder`.revive/._revive_cooldown (no `conn` access whatsoever).
    _set_embedding_restore_flag / _clear_embedding_restore_flag
    themselves no longer commit when called with `commit=False`, as
    above. The ONLY two functions that ever called conn.commit() on this
    path were those two helpers -- now gated by this kwarg.
    """
    # Under an owner create the server already ran the embedder; only the store half is left.
    prepared = _PREPARED_EMBEDDING.get()
    if prepared is not None:
        return _store_prepared_embedding(conn, node_id, prepared)

    outcome = _compute_and_store_embedding(conn, node_id)

    if outcome.status == "skipped":
        return outcome

    if outcome.status == "embedded":
        _maybe_clear_write_embed_failed_flag(conn)
        return outcome

    # outcome.status == "failed" from here on.

    # #345 PR3 round 2 (R2): only an "embed"-stage failure is an
    # embedder-health signal. A "text" or "store" stage failure means the
    # embedder itself is fine -- the vector was computed correctly -- so
    # no revive is attempted, no cooldown is started, and the flag/message
    # built below must not claim the embedder is down.
    if outcome.stage != "embed":
        _flag_write_embed_failed(conn, outcome)
        return outcome

    model_name = _get_embedding_config().get("model", DEFAULT_EMBEDDING_MODEL)
    final_outcome = _revive_and_retry(model_name, outcome, lambda: _compute_and_store_embedding(conn, node_id))
    if final_outcome.status == "embedded":
        _maybe_clear_write_embed_failed_flag(conn)
    else:
        _flag_write_embed_failed(conn, final_outcome)
    return final_outcome


def _revive_and_retry(model_name: str, outcome: "EmbeddingOutcome", attempt) -> "EmbeddingOutcome":
    """The cooldown, the one in-process revive and the one retry that follow an "embed"-stage failure (#345 PR3
    B2, Rider 1). `attempt()` embeds again. No store access of its own: the direct path passes an attempt that
    also stores, the server (before an owner create) one that only embeds."""
    # #345 PR3 round 2 (R3): production code does not branch on whether
    # `_embedder` is the real EmbeddingManager or a test double -- any
    # caller-substituted double (tests that replace the whole `_embedder`
    # singleton) must carry a real `_revive_cooldown` dict and a `revive()`
    # method, same as the production class. See test_strip_agent_facing_
    # fields.py / test_action_hints.py / test_polarity_nli.py's doubles.
    cooldown_started = _embedder._revive_cooldown.get(model_name)
    now_dt = datetime.now(timezone.utc)

    if cooldown_started:
        not_before_dt = (
            datetime.fromisoformat(cooldown_started)
            + timedelta(seconds=EMBED_REVIVE_COOLDOWN_S)
        )
        if now_dt < not_before_dt:
            return outcome._replace(
                revive_attempted_at=cooldown_started,
                revive_result="cooldown",
                next_revive_not_before=not_before_dt.isoformat(),
            )
        # Cooldown expired on wall-clock time alone -- fall through to a
        # fresh revive attempt below, same as a never-cooled-down model.

    # No active cooldown: attempt one in-process revive, then retry the
    # embed for this node ONCE in the same write (B2).
    revive_attempted_at = _now()
    _embedder.revive(model_name)
    retry_outcome = attempt()

    if retry_outcome.status == "embedded":
        _embedder._revive_cooldown.pop(model_name, None)
        return retry_outcome._replace(
            revive_attempted_at=revive_attempted_at,
            revive_result="recovered",
        )

    # Still failing (retry_outcome.status in {"failed", "skipped"} -- a
    # skip here would mean the embedder became unavailable mid-revive,
    # itself an unexpected state; treated the same as "failed" for the
    # write-path contract, since the node still needs flagging either way).
    _embedder._revive_cooldown[model_name] = revive_attempted_at
    next_revive_not_before = (
        datetime.now(timezone.utc) + timedelta(seconds=EMBED_REVIVE_COOLDOWN_S)
    ).isoformat()
    return retry_outcome._replace(
        status="failed",
        revive_attempted_at=revive_attempted_at,
        revive_result="still-failing",
        next_revive_not_before=next_revive_not_before,
    )


def _flag_write_embed_failed(conn: sqlite3.Connection, outcome: "EmbeddingOutcome") -> None:
    """Set the restore flag for a write that stored no vector (#345 PR3 B3), in the caller's transaction."""
    if outcome.revive_result is None:
        cause = f"write-embed-failed: {outcome.stage} error: {outcome.detail}"
    else:
        cause = (
            f"write-embed-failed: revive {outcome.revive_attempted_at} "
            f"-> {outcome.revive_result}; next revive not before "
            f"{outcome.next_revive_not_before}"
        )
    _set_embedding_restore_flag(
        conn,
        null_count=_safe_count_missing_embeddings(conn),
        cause=cause,
        respect_lease=True,
        commit=False,
    )


# ---------------------------------------------------------------------------
# A vector computed by another process (part of #2652, unit S-4.3)
# ---------------------------------------------------------------------------
# A node the engramd owner creates gets its vector from the server, which has the embedder. The server embeds
# BEFORE the call (`prepare_write_embedding`, no store access) and sends one block:
#   {"vector", "text_sha256", "epoch"} | {"failure": {...}} | {"skipped": True}
# The owner lends that block to the body with `prepared_embedding`; `_stamp_new_node` then stores it instead of
# embedding, after checking that the vector is of the text the inserted row has and of the store's current model.

#: The `embedding_failure.detail` of a vector the owner could not store: a code, never an exception's text.
EMBED_STORE_FAILED_CODE = "embedding_store_failed"

_PREPARED_EMBEDDING: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "engram_prepared_embedding", default=None
)


class PreparedVectorRefused(RuntimeError):
    """A named refusal of the whole write: the vector sent with the call does not belong to the row or to the store,
    or the call itself is one the owner will not run. `reason` / `detail` / `remedy` are fixed strings and carry
    nothing the caller sent; the one exception is the `detail` of `ChangedConcurrentlyRefused`."""

    def __init__(self, reason: str, detail: str, remedy: str) -> None:
        super().__init__(detail)
        self.reason, self.detail, self.remedy = reason, detail, remedy


class ChangedConcurrentlyRefused(PreparedVectorRefused):
    """The refusal `changed_concurrently`, raised (not returned as JSON) on a connection the owner lent: the owner
    answers its reason, and rolls the whole call back itself. Its `detail` is the text of that refusal, which names
    the id of the changed row and nothing else: no text of the row, and no other field of the call (the id may be the
    caller's own `evidence_id`)."""


# A SET of blocks, keyed by role, for a call that makes more than one vector (#5473). Lent for the duration of a
# `with`, in this context only. While a set is lent the set alone decides: a stamp names its role and takes only that
# role's block, never another role's and never a single block. A stamp with no block for its role, or with no role,
# is refused by name; it never embeds. An empty set is a set.
PREPARED_ROLES = ("observation", "evidence", "prediction")

_PREPARED_BLOCKS: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "engram_prepared_blocks", default=None
)


def check_prepared_blocks(blocks) -> None:
    """Raise `PreparedVectorRefused` unless `blocks` is a set that can be lent: a dict whose keys are all in
    `PREPARED_ROLES` and whose values are each a dict or None. The refusals are fixed strings: nothing the caller
    sent is repeated. The vectors are not looked at here (`prepared_vector_refusal` does that, before the BEGIN)."""
    if not isinstance(blocks, dict):
        raise PreparedVectorRefused(
            "invalid_blocks", "the vector blocks of the call are not a set keyed by role",
            "nothing was written: send the blocks as one object with a key per role")
    for role in blocks:
        if role not in PREPARED_ROLES:
            raise PreparedVectorRefused(
                "unknown_role", "the vector blocks of the call name a role this build does not know",
                "nothing was written: put the MCP server and the owner on the same build and repeat the call")
    for block in blocks.values():
        if block is not None and not isinstance(block, dict):
            raise PreparedVectorRefused(
                "invalid_blocks", "a vector block of the call is not an object",
                "nothing was written: send each block as an object, or leave its role out")


@contextlib.contextmanager
def prepared_embeddings(blocks: "Optional[dict]"):
    """Lend the SET `blocks` (role -> block) to the stamps of this `with`, in this context only. A set that cannot
    be lent is refused before anything is lent (`check_prepared_blocks`). None lends nothing, and hides a set lent
    outside this `with` until it ends."""
    if blocks is not None:
        check_prepared_blocks(blocks)
    token = _PREPARED_BLOCKS.set(blocks)
    try:
        yield
    finally:
        _PREPARED_BLOCKS.reset(token)


def _prepared_block_for_role(role: "Optional[str]") -> dict:
    """The block the lent set holds for `role`, or a named refusal. Called only while a set is lent."""
    blocks = _PREPARED_BLOCKS.get()
    if role is None:
        raise PreparedVectorRefused(
            "stamp_names_no_role", "a write inside a set of vector blocks made a vector for a row with no role",
            "nothing was written: this call has no block for that row; put the MCP server and the owner on the same "
            "build and repeat the call")
    if role not in PREPARED_ROLES:
        raise PreparedVectorRefused(
            "unknown_role", "a write inside a set of vector blocks named a role this build does not know",
            "nothing was written: put the MCP server and the owner on the same build and repeat the call")
    block = blocks.get(role)
    if block is None:
        raise PreparedVectorRefused(
            "no_block_for_role", f"the call has no vector block for its {role} row",
            "nothing was written: put the MCP server and the owner on the same build and repeat the call")
    return block


@contextlib.contextmanager
def prepared_embedding(block: "Optional[dict]"):
    """Lend `block` to `_stamp_new_node` for the duration of the `with`, in this context only. None lends
    nothing."""
    token = _PREPARED_EMBEDDING.set(block)
    try:
        yield
    finally:
        _PREPARED_EMBEDDING.reset(token)


def lent_prepared_embedding() -> "Optional[dict]":
    """The block lent to this context by `prepared_embedding`, or None when none is lent."""
    return _PREPARED_EMBEDDING.get()


def prepared_vector_refusal(vector) -> "Optional[str]":
    """None for a vector the store can take, else the refusal class: `invalid_params` (not a list of numbers),
    `bad_dimension`, `non_finite` (NaN, infinity, or beyond the float32 range), or `unusable_norm` (the publish
    primitive's norm rule: such a row has no KNN distance, and one of them stops semantic search on the store)."""
    import engram_embedding_publish as publish

    if not isinstance(vector, list):
        return "invalid_params"
    if len(vector) != publish.EMBED_DIMENSION:
        return "bad_dimension"
    for item in vector:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return "invalid_params"
        try:
            if not math.isfinite(item) or abs(item) > publish._FLOAT32_MAX:
                return "non_finite"
        except OverflowError:
            return "non_finite"
    if not publish._usable_norm(vector):
        return "unusable_norm"
    return None


def prepare_write_embedding(text: str, row_text: "str | None" = None) -> dict:
    """The embedder half of `_compute_and_store_embedding_with_revive`: embed `text`, with the same revive, retry
    and cooldown, and return the block an owner create carries. Opens no store. `row_text`: the part of `text`
    the row must hold as it is (default: all of it). A `text` that cannot be encoded only in another part is
    still given to the embedder, so its failure is reported."""
    import engram_embedding_publish as publish

    try:
        (text if row_text is None else row_text).encode("utf-8")
    except UnicodeEncodeError:
        return {"skipped": True}  # no row can hold this text: the insert will refuse it
    produced: dict = {}

    def attempt() -> "EmbeddingOutcome":
        try:
            epoch = publish.current_epoch()
            if not _embedder.is_available() or not text:
                return EmbeddingOutcome(status="skipped", node_id="")
            vector = _embedder.embed(text, epoch.model)
        except Exception as exc:
            logging.getLogger(__name__).warning("embedding computation FAILED before the write: %r", exc)
            return EmbeddingOutcome(status="failed", node_id="", detail=repr(exc), stage="embed")
        if not vector:  # same detail text as `_compute_and_store_embedding`
            logging.getLogger(__name__).warning("embed() returned empty/None before the write")
            return EmbeddingOutcome(status="failed", node_id="", detail="embed() returned empty/None", stage="embed")
        produced.update(vector=vector, epoch=epoch)
        return EmbeddingOutcome(status="embedded", node_id="")

    outcome = attempt()
    if outcome.status == "failed":
        model_name = _get_embedding_config().get("model", DEFAULT_EMBEDDING_MODEL)
        outcome = _revive_and_retry(model_name, outcome, attempt)
    if outcome.status == "skipped":
        return {"skipped": True}
    if outcome.status == "embedded":
        epoch = produced["epoch"]
        return {
            "vector": produced["vector"],
            "text_sha256": publish.text_sha256(text),
            "epoch": {"model": epoch.model, "dimension": epoch.dimension, "normalisation": epoch.normalisation},
        }
    return {"failure": {
        "detail": str(outcome.detail or "the embedder was unavailable after the revive"),
        "revive_attempted_at": outcome.revive_attempted_at,
        "revive_result": outcome.revive_result,
        "next_revive_not_before": outcome.next_revive_not_before,
    }}


def _store_prepared_embedding(conn: sqlite3.Connection, node_id: str, block: dict) -> "EmbeddingOutcome":
    """The store half for a lent block: what `_compute_and_store_embedding_with_revive` does to `conn` for the
    same outcome. Raises `PreparedVectorRefused` for a vector of another text or model. Does not commit."""
    import engram_embedding_publish as publish

    if block.get("skipped"):
        return EmbeddingOutcome(status="skipped", node_id=node_id)
    failure = block.get("failure")
    if failure is not None:
        outcome = EmbeddingOutcome(
            status="failed", node_id=node_id, stage="embed", detail=failure["detail"],
            revive_attempted_at=failure["revive_attempted_at"], revive_result=failure["revive_result"],
            next_revive_not_before=failure["next_revive_not_before"])
        _flag_write_embed_failed(conn, outcome)
        return outcome
    now = publish.current_epoch()
    if block["epoch"] != {"model": now.model, "dimension": now.dimension, "normalisation": now.normalisation}:
        raise PreparedVectorRefused(
            "epoch_changed", "the vector was made by another embedding model or dimension than this store's",
            "nothing was written: reconnect the MCP server and restart the owner so both read the same embedding "
            "config, then repeat the call")
    if publish.text_sha256(_embedding_text_for_node(conn, node_id)) != block["text_sha256"]:
        raise PreparedVectorRefused(
            "recipe_changed", "the vector is not of the text of the node as written",
            "nothing was written: put the MCP server and the owner on the same build and repeat the call, or set "
            "engramd.creates_via_owner to false in $ENGRAM_HOME/config.json")
    outcome = _store_embedding_vector(conn, node_id, block["vector"])
    if outcome.status == "embedded":
        _maybe_clear_write_embed_failed_flag(conn)
        return outcome
    outcome = outcome._replace(detail=EMBED_STORE_FAILED_CODE)
    _flag_write_embed_failed(conn, outcome)
    return outcome


def _embedding_response_block(outcome: "EmbeddingOutcome") -> dict | None:
    """Build the B4 'embedding_failure' response block for a tool's return
    value (#345 PR3 B4, per Kepler's binding ruling).

    Round 3 (K1): the key is `embedding_failure`, not `embedding` --
    `_strip_agent_facing` removes every key named `embedding` from every
    tool response (`_AGENT_STRIP_KEYS`), so a block returned under that
    name would never reach the agent.

    Round 2 (R1): the outer key every caller assigns this block to is named
    `embedding_failure`, not `embedding` -- `_AGENT_STRIP_KEYS` strips any
    key literally named "embedding" from every @mcp.tool response (it
    exists to drop a node's raw vector payload), which silently discarded
    this block wherever a call site also ran `_strip_agent_facing` on its
    result (found in round 1: `engram_add_observation_batch` lost the block
    entirely via its own recursive strip over `results`). Renaming the key
    sidesteps the collision outright; the strip-then-add workarounds at the
    two affected call sites are no longer needed.

    Returns None for "skipped" and "embedded" outcomes (B4: "skipped and
    embedded add nothing to the response (no new keys, no message)") --
    callers treat None as "add nothing."

    For a "failed" outcome (status still failed after B1/B2's in-write
    revive attempt), returns a dict with the 5 fields B4 specifies plus a
    "message" key carrying the one-line loud report. The message key lives
    INSIDE this block rather than as a new top-level "message" key on the
    tool's response -- several tool impls (e.g. _ask_impl) already use a
    top-level "message" key for their own unrelated success text, and B4
    does not say where the message goes; nesting it here avoids clobbering
    those existing keys. Documented as a judgment call in the PR handoff.

    Rider 2 (Kepler's ruling): the message must name the operator's own
    revive -- reconnect the MCP server (/mcp) so the model reloads, and
    check the model cache if that still doesn't help. Round 2 (R2): this
    only applies to a "embed"-stage failure -- the embedder is the thing
    down. A "text"/"store"-stage failure never claims the embedder is
    down (it isn't); the message instead names the actual stage and
    detail, with no /mcp mention, since reconnecting the MCP server would
    not fix a text-extraction bug or a locked database.
    """
    if outcome.status != "failed":
        return None
    if outcome.stage == "embed":
        message = (
            f"embedder down (revive attempted at {outcome.revive_attempted_at}, "
            f"result: {outcome.revive_result}); node stored unembedded, "
            f"backfill at next sleep. To revive: reconnect the MCP server "
            f"(/mcp) so the model reloads; if that doesn't help, check the "
            f"model cache."
        )
    else:
        message = (
            f"embedding not stored ({outcome.stage} error: {outcome.detail}); "
            f"node stored unembedded, backfill at next sleep."
        )
    return {
        "status": outcome.status,
        "detail": outcome.detail,
        "revive_attempted_at": outcome.revive_attempted_at,
        "revive_result": outcome.revive_result,
        "next_revive_not_before": outcome.next_revive_not_before,
        "message": message,
    }


def _reembed_nodes(conn: sqlite3.Connection, node_ids: list[str], caller_name: str) -> dict:
    """Shared (re-)embed loop for a given list of node ids (#3075 C3).

    `caller_name` (e.g. "_reembed_all_nodes" / "_reembed_null_nodes") is
    folded into the summary WARNING below so the log distinguishes a
    migration-rung full re-embed from a restore-completeness NULL-only pass.

    Best-effort per node (a failure does not abort the pass — every id in
    `node_ids` is still attempted). Returns a dict with keys 'processed',
    'embedded', 'skipped', 'failed' (counts from each node's
    EmbeddingOutcome.status). Logs ONE WARNING-level summary line (not one
    per node — _compute_and_store_embedding already logs the per-node
    WARNING) if any node failed. Commits once at the end.
    """
    counts = {"processed": 0, "embedded": 0, "skipped": 0, "failed": 0}
    for node_id in node_ids:
        counts["processed"] += 1
        outcome = _compute_and_store_embedding(conn, node_id)
        counts[outcome.status] += 1
    conn.commit()
    if counts["failed"] > 0:
        logging.getLogger(__name__).warning(
            "%s: %d/%d node(s) failed to embed — see the individual "
            "per-node WARNING log lines above for detail.",
            caller_name, counts["failed"], counts["processed"],
        )
    return counts


def _reembed_all_nodes(conn: sqlite3.Connection) -> dict:
    """One-time full re-embed pass: recompute the embedding for EVERY node.

    Used by migration rung 4 (#1952 PR2 / #1817): _embedding_text_for_node's
    formula changed (recall_summary/recall_keywords now fold in, and
    feeling_report nodes strip the hedge prefix before embedding), so every
    embedding computed under the old claim-only formula is stale. Kepler's
    design note: a graph where some nodes embed summaries and others don't is
    harder to reason about than either uniform state — so this touches EVERY
    row in `nodes`, not just embedding IS NULL ones (unlike
    tools/engram-regenerate-embeddings.py's restore-path backfill, and unlike
    this file's own _reembed_null_nodes below, both of which are
    intentionally NULL-only and is_current=1-only).

    Reuses _compute_and_store_embedding per node on the SAME connection (no
    cross-connection WAL concern here, unlike the FTS rebuild delegation in
    the migration rung above) rather than batching
    (tools/engram-regenerate-embeddings.py batches embed_batch calls) —
    expected to be slower on a large graph but simpler and already-tested.
    Best-effort per node — silently a no-op when embeddings are disabled/
    unavailable (ENGRAM_NO_EMBEDDINGS, missing sentence-transformers),
    matching every other embedding call site.

    #3075 C3: returns a dict with keys 'processed', 'embedded', 'skipped',
    'failed' — replacing the old bare int-processed-count return, which made
    a 100%-failure pass indistinguishable from a 100%-success one. See
    _reembed_nodes (the shared loop this delegates to) for the logging
    contract.
    """
    node_ids = [r[0] for r in conn.execute("SELECT id FROM nodes").fetchall()]
    return _reembed_nodes(conn, node_ids, caller_name="_reembed_all_nodes")


def _reembed_null_nodes(conn: sqlite3.Connection) -> dict:
    """One-time restore-completeness pass: (re-)compute the embedding for
    every CURRENT node whose embedding is NULL (#3075 C5).

    Unlike _reembed_all_nodes (which touches EVERY row in `nodes`, current
    or not, unconditionally — see that function's own docstring for why),
    this is scoped to `is_current=1 AND embedding IS NULL` — the exact
    post-restore state after `sqlite3 knowledge.db < knowledge.sql`
    (engram_backup.py's restore contract strips ALL embeddings). Query shape
    matches tools/engram-regenerate-embeddings.py's own NULL-only backfill.

    Returns the same {'processed','embedded','skipped','failed'} dict shape
    as _reembed_all_nodes (both delegate to the shared _reembed_nodes loop).
    """
    node_ids = [
        r[0] for r in conn.execute(
            "SELECT id FROM nodes WHERE is_current=1 AND embedding IS NULL"
        ).fetchall()
    ]
    return _reembed_nodes(conn, node_ids, caller_name="_reembed_null_nodes")


# ---------------------------------------------------------------------------
# #3075 C5 round 2 — persistent restore-completeness flag + async
# regeneration (Borges's design ruling, engram-alpha#3075/#3076).
#
# Round 1's C5 implementation printed to stderr (nobody reads stderr on an
# MCP stdio server) and ran the NULL-only re-embed pass SYNCHRONOUSLY inside
# _db_setup_lock (the process-wide lock _run_db_one_time_setup executes
# entirely inside — freezing every other concurrent session's DB access for
# the pass's full duration on a real restore with a nontrivial backlog).
#
# Round 2 fixes both: a DURABLE flag (survives process restart, unlike a
# stderr print) that the hooks/engram_stats surface every prompt until
# cleared, PLUS the regeneration itself moved OUTSIDE _db_setup_lock onto a
# daemon thread (same shape as server.py's #276 _prewarm_embeddings) so a
# large restore never blocks concurrent sessions.
# ---------------------------------------------------------------------------

_EMBEDDING_RESTORE_STATE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS embedding_restore_state (
        singleton_key       INTEGER PRIMARY KEY CHECK (singleton_key = 1),
        not_fully_restored  INTEGER NOT NULL DEFAULT 0,
        null_count          INTEGER NOT NULL DEFAULT 0,
        cause               TEXT,
        updated_at          TEXT
    )
"""


def _ensure_embedding_restore_state_table(conn: sqlite3.Connection) -> None:
    """Idempotent CREATE TABLE IF NOT EXISTS for the restore-completeness
    flag (#3075 C5 round 2).

    Self-contained rather than threaded through _run_db_one_time_setup's own
    giant schema executescript (which runs LATER in that function than the
    restore-completeness check itself needs the table) — called defensively
    by every read/write helper below, matching this file's existing
    per-table defensive-create idiom (e.g. ensure_vocab_table,
    _backfill_vec_nodes's own "CREATE VIRTUAL TABLE IF NOT EXISTS" just
    above the restore-completeness check site). A judgment call, documented
    in the PR handoff: Borges's design ruling said "a DB meta table row" but
    left the exact table/creation-site open; no existing key-value/meta
    table was found to reuse (checked: focus_state is the nearest
    precedent — a dedicated singleton-row table, not a generic KV store —
    and this follows that same shape).

    Under an owner write (#2652) nothing is created: the owner admits no DDL inside a tool's transaction, and its
    store is already set up. A store without the table then fails the write, loudly, at the INSERT.
    """
    if in_owner_write():
        return
    conn.execute(_EMBEDDING_RESTORE_STATE_SCHEMA)


def _set_embedding_restore_flag(
    conn: sqlite3.Connection, *, null_count: int, cause: str,
    respect_lease: bool = False, commit: bool = True, keep_exact_cause: bool = False,
) -> bool:
    """Persist the "DB not fully restored" flag (#3075 C5 round 2).

    Durable singleton row (survives process restart — the whole point,
    unlike round 1's stderr print) — cheap to read (single-row PK lookup)
    by the hooks (separate process, raw SQL — see
    engram-surface-hook.py's own _check_embedding_restore_flag) and by
    engram_stats/engram_diagnose.

    `cause` is one of "embedder-unavailable" /
    "per-node-failures" / "detection-failed: <ExceptionType>" (round 5) /
    "regeneration-pending" (the provisional value written before the async
    regeneration thread has run) / "regeneration-running" (#3077 — a
    SINGLE-FLIGHT LEASE, written via _try_acquire_regeneration_lease, not
    this function directly, once the thread actually starts working — see
    that function and _run_embedding_restore_regeneration below, which
    overwrites this row again with the real outcome on completion). A DB
    predating #345 PR2 may still carry the legacy value
    "disabled-by-config" in an OLD row -- never written fresh any more
    (the toggle that produced it is retired and now fatal at startup).

    #3077 round 4 (Borges's colleague-pass required fix on PR#3078):
    `respect_lease=True` makes this write ATOMICALLY conditional on no
    fresh "regeneration-running" lease existing at write time — the same
    WHERE-clause pattern `_try_acquire_regeneration_lease` already uses,
    folded into this write's own SQL — rather than a separate
    caller-side `if not _fresh_regeneration_lease_held(conn): ...`
    pre-check. Rounds 2-3's pre-check pattern was CHECK-THEN-ACT: a
    genuine TOCTOU race, since a lease acquired in the window between
    the read and this write would be silently clobbered by it. Every
    NON-HOLDER writer (the detection site, its detection-failed handler,
    the manual regen script) must pass `respect_lease=True`. The
    legitimate lease holder's own finalize write
    (`_finalize_embedding_restore_flag`, called only after THIS
    process's own `_try_acquire_regeneration_lease` already succeeded)
    must NEVER pass this — it needs to unconditionally overwrite its own
    lease with the real outcome, and this function has no way to
    distinguish "my own lease" from "someone else's."

    Returns True if the write actually happened. With
    `respect_lease=True`, returns False if a fresh lease blocked it (the
    row was left completely untouched); with the default `False`,
    always returns True (unconditional, matching pre-round-4 behavior
    exactly).

    Commits immediately — this is a small, standalone bookkeeping write,
    not part of the caller's own larger transaction. UNLESS `commit=False`
    (round 3, R-B1): the write-path wrapper
    (`_compute_and_store_embedding_with_revive`) calls this function from
    INSIDE `_stamp_new_node`'s caller's own open write transaction, where
    an unconditional commit would durably commit the caller's ENTIRE
    pending transaction early, not just this flag row. `commit=False`
    defers to the caller's own `conn.commit()`/`conn.rollback()`; the
    default `commit=True` preserves every PRE-EXISTING caller (the
    detection site, the lease finalize write, the manual regen script)
    exactly as before.

    #5474: `keep_exact_cause=True` (with `respect_lease=True` only) also
    leaves a row alone, in the same SQL statement, when its cause is
    `embedder-unavailable`, `per-node-failures` or `write-embed-failed`;
    the return is then False.
    """
    _ensure_embedding_restore_state_table(conn)
    if respect_lease:
        _cutoff = _iso_seconds_ago(_REGENERATION_LEASE_STALENESS_SECONDS)
        cur = conn.execute(
            "INSERT INTO embedding_restore_state "
            "(singleton_key, not_fully_restored, null_count, cause, updated_at) "
            "VALUES (1, 1, ?, ?, ?) "
            "ON CONFLICT(singleton_key) DO UPDATE SET "
            "not_fully_restored=1, null_count=excluded.null_count, "
            "cause=excluded.cause, updated_at=excluded.updated_at "
            "WHERE (embedding_restore_state.cause IS NOT 'regeneration-running' "
            "       OR embedding_restore_state.updated_at < ?)"
            # The hook's rule, added only for it: the engramd owner runs this statement too, and its authorizer
            # denies LIKE. A cause starting "per-node-failures" includes the recovered-write wording.
            + (" AND (embedding_restore_state.cause IS NULL "
               "      OR (embedding_restore_state.cause IS NOT 'embedder-unavailable' "
               "          AND embedding_restore_state.cause NOT LIKE 'per-node-failures%' "
               "          AND embedding_restore_state.cause NOT LIKE 'write-embed-failed%'))"
               if keep_exact_cause else ""),
            (null_count, cause, _now(), _cutoff),
        )
        if commit:
            conn.commit()
        return cur.rowcount > 0
    conn.execute(
        "INSERT INTO embedding_restore_state "
        "(singleton_key, not_fully_restored, null_count, cause, updated_at) "
        "VALUES (1, 1, ?, ?, ?) "
        "ON CONFLICT(singleton_key) DO UPDATE SET "
        "not_fully_restored=1, null_count=excluded.null_count, "
        "cause=excluded.cause, updated_at=excluded.updated_at",
        (null_count, cause, _now()),
    )
    if commit:
        conn.commit()
    return True


def _clear_embedding_restore_flag(
    conn: sqlite3.Connection, *, respect_lease: bool = False, commit: bool = True,
) -> bool:
    """Clear the restore-completeness flag (#3075 C5 round 2) — called after
    a fully-successful regeneration (every NULL-embedding node now has an
    embedding), by either the async regeneration thread or a manual
    tools/engram-regenerate-embeddings.py run. Also called (as a
    completeness fix, not explicitly named in Borges's ruling — a
    documented judgment call) when _run_db_one_time_setup finds ZERO
    NULL-embedding nodes at all: a flag left set by an earlier crashed/failed
    attempt must not read as stale-but-permanent once the underlying problem
    is actually gone.

    #3077 round 4: `respect_lease=True` — same atomic-WHERE-clause
    reasoning, same caller obligation, same return-value contract as
    `_set_embedding_restore_flag`'s own `respect_lease` parameter; see
    that function's docstring for the full rationale, not duplicated
    here.

    Round 3 (R-B1): `commit=False` — same reasoning, same caller
    obligation (the write-path's `_maybe_clear_write_embed_failed_flag`
    passes it), same default-True-preserves-every-existing-caller
    contract as `_set_embedding_restore_flag`'s own `commit` parameter;
    see that function's docstring for the full rationale, not duplicated
    here.
    """
    _ensure_embedding_restore_state_table(conn)
    if respect_lease:
        _cutoff = _iso_seconds_ago(_REGENERATION_LEASE_STALENESS_SECONDS)
        cur = conn.execute(
            "INSERT INTO embedding_restore_state "
            "(singleton_key, not_fully_restored, null_count, cause, updated_at) "
            "VALUES (1, 0, 0, NULL, ?) "
            "ON CONFLICT(singleton_key) DO UPDATE SET "
            "not_fully_restored=0, null_count=0, cause=NULL, updated_at=excluded.updated_at "
            "WHERE embedding_restore_state.cause IS NOT 'regeneration-running' "
            "   OR embedding_restore_state.updated_at < ?",
            (_now(), _cutoff),
        )
        if commit:
            conn.commit()
        return cur.rowcount > 0
    conn.execute(
        "INSERT INTO embedding_restore_state "
        "(singleton_key, not_fully_restored, null_count, cause, updated_at) "
        "VALUES (1, 0, 0, NULL, ?) "
        "ON CONFLICT(singleton_key) DO UPDATE SET "
        "not_fully_restored=0, null_count=0, cause=NULL, updated_at=excluded.updated_at",
        (_now(),),
    )
    if commit:
        conn.commit()
    return True


def _get_embedding_restore_flag(conn: sqlite3.Connection) -> dict:
    """Read the restore-completeness flag (#3075 C5 round 2).

    Returns {"not_fully_restored": bool, "null_count": int,
    "cause": str | None, "updated_at": str | None} — all-clear defaults
    when the table/row doesn't exist yet (a DB that predates this feature,
    or one that has never had a NULL embedding).

    Pure read (part of #2652): runs on ANY connection, including one with
    `PRAGMA query_only=ON` or a wrapper that refuses write verbs, and issues
    only SELECT statements. It never creates the table: when the table is
    absent it returns the all-clear defaults (the same values as "table
    present, no row"). The writers (`_set_embedding_restore_flag`,
    `_clear_embedding_restore_flag`, and the owner's setup) keep their own
    `_ensure_embedding_restore_state_table` call, so the table still comes
    into existence on the first write. No error is swallowed here: the
    absent-table case is detected with a SELECT on sqlite_master, not by
    catching `sqlite3.OperationalError`.
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' "
        "AND name = 'embedding_restore_state' COLLATE NOCASE"
    ).fetchone() is None:
        return {"not_fully_restored": False, "null_count": 0, "cause": None, "updated_at": None}
    row = conn.execute(
        "SELECT not_fully_restored, null_count, cause, updated_at "
        "FROM embedding_restore_state WHERE singleton_key = 1"
    ).fetchone()
    if not row:
        return {"not_fully_restored": False, "null_count": 0, "cause": None, "updated_at": None}
    return {
        "not_fully_restored": bool(row[0]),
        "null_count": row[1],
        "cause": row[2],
        "updated_at": row[3],
    }


def _finalize_embedding_restore_flag(
    conn: sqlite3.Connection, counts: dict, *, respect_lease: bool = False,
    embedder_available: "bool | None" = None,
) -> None:
    """Clear/set the restore-completeness flag from a FRESH state re-count,
    not from the just-completed pass's own tally (#3075 C5 round 4,
    Borges's design ruling on PR#3076).

    Round 2 and round 3 each got this wrong in OPPOSITE directions, both
    because they decided clear-vs-set from something other than the
    resulting state:

    - Round 2 re-counted raw `embedding IS NULL` rows and set the flag
      unconditionally with cause="per-node-failures" whenever any
      remained — collapsing legitimate, PERMANENT "skipped" outcomes
      (EmbeddingOutcome's own docstring: empty text for a node type,
      e.g. an evidence node with no source_title) into the same bucket
      as genuine failures. A graph with even one such node saw this flag
      permanently stuck with a remedy ("re-run the tool") that could
      never help.
    - Round 3 fixed that by trusting `counts["failed"]` (the pass's own
      per-node-outcome tally) instead — but EmbeddingOutcome.status ==
      "skipped" covers THREE distinct causes uniformly (disabled-by-
      config, embedder-unavailable, empty-text). An embedder that
      dropped BETWEEN the synchronous detection gate scheduling this
      pass and the pass itself actually running made every node report
      "skipped" (not "failed"), so counts["failed"] == 0 and round 3
      silently CLEARED the flag while real, embeddable content stayed
      un-embedded — the round-3 reviewer-fairy's own reproduced blocker.

    Fix: decide from `_count_missing_embeddings(conn)` — a FRESH,
    skip-aware re-count of the resulting state (NULL embedding AND
    embeddable text, the same predicate the detection site in
    _run_db_one_time_setup now shares). A state re-count can't be fooled
    by WHY a node stayed NULL, so neither round 2's nor round 3's
    failure mode is representable through this function any more.

    `embedder_available` (#3879): who answers "is the embedder available?". `None` (the default; both existing
    callers) probes `_embedder.is_available()` in THIS process, exactly as before. A bool is used as given and
    `_embedder` is NOT touched: the engramd owner finishes a regeneration pass the tool ran, and the embedder the
    cause is about is the TOOL's (the one it just used), not the owner's. Probing in the owner would import
    sentence_transformers / torch into a process whose design keeps the model out (MEASURED ~4 s resident), and
    could pick a different cause than the direct path when the two environments differ.

    `counts` is still accepted (both call sites already have it in scope
    from their own pass) and used only for a diagnostic WARNING when it
    disagrees with the fresh re-count — never as the clear/set decision
    itself; that decision is always the re-count.

    Cause is derived from the CURRENT embedder state at decision time —
    not from the pass's own history: "embedder-unavailable" if the
    embedder now reports unavailable, else "per-node-failures" (a
    genuinely available embedder that still couldn't embed every
    remaining node — the one case that IS a real, actionable failure).
    (#345 PR2 retired the third, `enabled`-gated cause,
    "disabled-by-config", that used to be checked first here — see this
    function's own call site.)

    Shared by both call sites that finalize this flag after a
    regeneration pass — `_run_embedding_restore_regeneration` (the async
    server-side path) and `tools/engram-regenerate-embeddings.py` (the
    manual restore-path script) — same reasoning as round 3: the
    decision lives in ONE place, not duplicated per call site.

    #3077 round 4 (Borges's colleague-pass required fix): `respect_lease`
    threads straight through to both internal `_clear_embedding_restore_flag`/
    `_set_embedding_restore_flag` calls below — same atomic-WHERE-clause
    reasoning as those functions' own `respect_lease` parameter.
    `_run_embedding_restore_regeneration`'s own call (the legitimate
    lease holder finishing its own work) must call this with the
    default `respect_lease=False` — it needs to unconditionally
    overwrite its own lease with the real outcome. The manual regen
    script's call, which is NEVER the lease holder, must pass
    `respect_lease=True` — and, critically, must do so on THIS call
    directly rather than wrapping the whole call in its own separate
    `if not _fresh_regeneration_lease_held(conn): ...` pre-check (the
    exact check-then-act TOCTOU this round closes at every non-holder
    site).
    """
    _missing = _count_missing_embeddings(conn)
    if _missing == 0:
        _clear_embedding_restore_flag(conn, respect_lease=respect_lease)
        return
    # #345 PR2 (A2): the `enabled`-gated "disabled-by-config" cause that
    # used to be checked first here is REMOVED, extending the spec's
    # explicit ~3477 instruction to this structurally identical branch --
    # same unreachable cause, same reasoning (the toggle is retired; the
    # startup gate already refuses to start with `enabled: false`).
    if embedder_available is None:
        embedder_available = _embedder.is_available()
    if not embedder_available:
        _cause = "embedder-unavailable"
    else:
        _cause = "per-node-failures"
    if counts.get("failed", 0) != _missing:
        # This can be a benign disagreement, not only a suspicious one:
        # e.g. a node inserted with a NULL embedding concurrently with
        # this pass raises the fresh recount without the pass's own
        # tally ever having seen it. Either way the recount is
        # authoritative (round 4) — this line is a diagnostic, not an
        # error signal.
        logging.getLogger(__name__).warning(
            "_finalize_embedding_restore_flag: pass tally (failed=%d) "
            "disagrees with the fresh missing-embedding recount (%d) -- "
            "using the recount (state, not the pass's history) as "
            "authoritative; cause=%s. (A mismatch can also mean new "
            "NULL-embedding content arrived mid-pass, not just a "
            "genuine disagreement.)",
            counts.get("failed", 0), _missing, _cause,
        )
    _set_embedding_restore_flag(
        conn, null_count=_missing, cause=_cause, respect_lease=respect_lease,
    )


# ---------------------------------------------------------------------------
# #3077 — cross-process single-flight lease for the async regeneration pass.
#
# Every process that runs _run_db_one_time_setup with missing embeddings > 0
# independently spawns its OWN _run_embedding_restore_regeneration thread —
# safe (NULL-only, idempotent) but wasteful under concurrency: N concurrent
# MCP sessions / short-lived CLIs each redundantly re-embed the same rows.
# This section adds a lease so only one pass actually does the work at a
# time; the rest touch nothing, wait for the lease and look again (#5474).
# ---------------------------------------------------------------------------

_REGENERATION_LEASE_STALENESS_SECONDS = 600  # 10 minutes, per Borges's ruling
# DOCUMENTED BOUND (Borges's colleague-pass Suggestion on PR#3078, accepted
# as a bound rather than a fix): this lease is never RENEWED mid-pass. A
# genuine regeneration pass that takes longer than this window loses its
# lease, and a second process can then start a duplicate pass -- wasteful,
# not unsafe (the underlying regeneration is idempotent/NULL-only either
# way). Borges measured all-MiniLM-L6-v2 at ~320 short texts/s one-at-a-time
# on his seat, making a 9,399-node restore roughly a minute -- 600s is ample
# there. A CPU-only host an order of magnitude slower, with longer real
# claim text, could approach this bound. If real-world pass durations ever
# regularly approach it, add a heartbeat (refresh updated_at every N nodes
# inside _reembed_nodes) rather than just raising the constant.


def _try_acquire_regeneration_lease(conn: sqlite3.Connection, *, null_count: int) -> bool:
    """Atomically acquire the "regeneration-running" lease (#3077).

    Returns True (and durably sets cause="regeneration-running" with a
    FRESH updated_at) when no fresh lease already exists: no row at all,
    cause is NULL (the cleared/all-clear state), cause is any OTHER
    terminal value, or cause IS "regeneration-running" but its updated_at
    is older than _REGENERATION_LEASE_STALENESS_SECONDS (a crashed or
    killed lease-holder self-heals — nobody has to detect the crash,
    the staleness window just expires).

    Returns False, making NO changes to the row whatsoever, when a FRESH
    "regeneration-running" lease already exists — the caller must not do
    any work in that case (see _run_embedding_restore_regeneration below).

    The mutual exclusion is SQLite's own transactional serialization on a
    single conditional UPSERT — verified empirically (not assumed) to
    behave as a genuine cross-connection compare-and-swap, including
    under real concurrent threads/connections against the same db file
    (see this file's own test suite, TestTryAcquireRegenerationLease.
    test_acquire_is_atomic_under_real_concurrency). No new lock, no new
    table — this reuses the existing embedding_restore_state singleton
    row. `_db_setup_lock` (a Python threading.Lock) does NOT help here —
    it only serializes threads WITHIN one process, never across the
    separate processes (concurrent MCP sessions, short-lived CLIs) this
    lease actually needs to coordinate.

    IMPORTANT SQL NOTE, verified empirically during design (a real bug
    this exact check caught before it shipped): the WHERE clause MUST use
    `IS NOT 'regeneration-running'`, never `!= 'regeneration-running'`.
    In SQL, `NULL != 'x'` evaluates to NULL (not TRUE), so a naive `!=`
    would leave the WHERE clause false whenever cause is NULL (the
    ordinary cleared/all-clear state) — meaning the lease could NEVER be
    acquired again once the flag had ever been cleared. `IS NOT` is
    NULL-safe and was confirmed correct against exactly this case.

    `null_count` is used only on the INSERT branch (no prior row) — on
    the UPDATE (conflict) branch it is deliberately left untouched
    (not part of the SET clause), preserving whatever count the last
    detection pass recorded; it is purely informational either way and
    never load-bearing to the mutual-exclusion decision itself.
    """
    _ensure_embedding_restore_state_table(conn)
    _now_ts = _now()
    _cutoff = _iso_seconds_ago(_REGENERATION_LEASE_STALENESS_SECONDS)
    cur = conn.execute(
        "INSERT INTO embedding_restore_state "
        "(singleton_key, not_fully_restored, null_count, cause, updated_at) "
        "VALUES (1, 1, ?, 'regeneration-running', ?) "
        "ON CONFLICT(singleton_key) DO UPDATE SET "
        "not_fully_restored=1, cause='regeneration-running', "
        "updated_at=excluded.updated_at "
        "WHERE embedding_restore_state.cause IS NOT 'regeneration-running' "
        "   OR embedding_restore_state.updated_at < ?",
        (null_count, _now_ts, _cutoff),
    )
    conn.commit()
    return cur.rowcount > 0


def _iso_seconds_ago(seconds: int) -> str:
    """ISO-8601 UTC timestamp `seconds` in the past — same format as _now(),
    so lexicographic string comparison against a stored updated_at value
    correctly matches chronological comparison (#3077).
    """
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _fresh_regeneration_lease_held(conn: sqlite3.Connection) -> bool:
    """Check, without writing the row: is a FRESH "regeneration-running" lease
    currently held by some process (#3077 round 2, closing the PR#3078 round-1
    reviewer-fairy's blocker)?

    The round-1 lease mechanism (_try_acquire_regeneration_lease) was
    individually correct but NOT actually cross-process exclusive under
    its own stated primary scenario: `_run_db_one_time_setup`'s
    detection-site write (`_set_embedding_restore_flag`/
    `_clear_embedding_restore_flag`, both unconditional) would CLOBBER a
    fresh lease held by another process the moment a second process's
    ordinary startup ran detection — letting that second process
    successfully re-acquire the lease and run a fully redundant
    concurrent regeneration pass. Reproduced empirically (both by the
    reviewer-fairy and independently by me, against the real shipped
    functions) before this fix: no crash, no 10-minute wait required —
    just ordinary concurrent session startup while a nontrivial backfill
    is still running on the first session.

    The startup check also uses it to decide that a process must wait and
    look again (#5474), and the waiting thread polls it.

    This function is the shared guard used by every writer that
    STRUCTURALLY NEVER HOLDS THE LEASE ITSELF: the detection site (below)
    and the manual regen script's own finalize call
    (tools/engram-regenerate-embeddings.py). Both skip their own write
    entirely when this returns True — their writes were only ever
    informational snapshots, never load-bearing, so skipping costs
    nothing; the in-flight pass's own `_finalize_embedding_restore_flag`
    call determines the true final state when it completes.

    NEVER call this from `_run_embedding_restore_regeneration`'s own
    finalize call. That call IS the lease holder finishing its own
    work — at that point the row legitimately still reads
    "regeneration-running" (itself) with a fresh `updated_at`, and this
    function has NO way to distinguish "my own lease" from "someone
    else's." It is only safe to call from code paths that never hold the
    lease themselves — using it anywhere else would incorrectly skip a
    necessary write.
    """
    _ensure_embedding_restore_state_table(conn)
    row = conn.execute(
        "SELECT cause, updated_at FROM embedding_restore_state WHERE singleton_key = 1"
    ).fetchone()
    if not row or row[0] != "regeneration-running":
        return False
    _cutoff = _iso_seconds_ago(_REGENERATION_LEASE_STALENESS_SECONDS)
    return row[1] is not None and row[1] >= _cutoff


def _regenerate_under_lease(conn: sqlite3.Connection) -> bool:
    """One repair pass on `conn`, under the lease. False, with nothing done, when another process holds it."""
    if not _try_acquire_regeneration_lease(conn, null_count=-1):
        return False  # another process's pass is already in flight (#3077)
    _reembed_counts = _reembed_null_nodes(conn)
    _finalize_embedding_restore_flag(conn, _reembed_counts)
    return True


# #5474: a process that meets a fresh lease waits and looks again, instead of skipping the repair for good (the
# holder may be gone). Returned by _run_db_one_time_setup for "start that thread".
_RESTORE_WAIT_FOR_LEASE = "wait-for-lease"
_RESTORE_LEASE_WAIT_POLL_SECONDS = 30.0  # time between two looks
_RESTORE_LEASE_WAIT_LIMIT = 3            # tries in all, then the flag stays set


def _start_restore_lease_wait(db_path: str) -> None:
    """Start the waiting thread, unless one is already alive for this path. The record lives on `sys`, not in this
    module, because the client imports engram_core again on each construction."""
    lock = sys.__dict__.setdefault("_engram_restore_wait_lock", threading.Lock())
    threads = sys.__dict__.setdefault("_engram_restore_wait_threads", {})
    with lock:
        current = threads.get(db_path)
        if current is not None and current.is_alive():
            return
        thread = threading.Thread(
            target=_wait_for_restore_lease, args=(db_path,), daemon=True,
            name="engram-embedding-restore-wait",
        )
        thread.start()
        threads[db_path] = thread


def _open_for_restore(db_path: str) -> sqlite3.Connection:
    """The one connection both restore threads open, never the caller's `_get_db()` connection. `mode=rw`: a store
    that is gone is an error here, never a new empty file."""
    conn = sqlite3.connect(Path(db_path).as_uri() + "?mode=rw", uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def _wait_for_restore_lease(db_path: str) -> None:
    """Daemon thread (#5474): wait until the lease is stale or gone, count again, and repair what is missing. While
    it waits it loads no model and holds no lock, transaction or connection. An error, such as a locked database,
    uses up one of the tries, and is printed only when the last try ends in one. After an error in the repair itself
    this process's own lease stays, so the next try waits until that lease is old. Never raises."""
    error = None
    for _ in range(_RESTORE_LEASE_WAIT_LIMIT):
        try:
            if _wait_once_and_repair(db_path):
                return
            error = None
        except Exception as exc:
            error = exc
            time.sleep(_RESTORE_LEASE_WAIT_POLL_SECONDS)
    if error is not None:
        print(
            f"[engram] waiting to repair missing embeddings FAILED: {error!r} — run "
            f"tools/engram-regenerate-embeddings.py to check/repair.",
            file=sys.stderr,
        )


def _wait_once_and_repair(db_path: str) -> bool:
    """One wait and one try. False when another process took the lease first."""
    while True:
        conn = _open_for_restore(db_path)
        try:
            held = _fresh_regeneration_lease_held(conn)
        finally:
            conn.close()
        if not held:
            break
        time.sleep(_RESTORE_LEASE_WAIT_POLL_SECONDS)
    conn = _open_for_restore(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        _load_vec_extension(conn)
        # Nothing missing: this clears the flag. No embedder: it says so. Both end the thread.
        if not _apply_embedding_restore_state(conn, _count_missing_embeddings(conn)):
            return True
        return _regenerate_under_lease(conn)
    finally:
        conn.close()


def _run_embedding_restore_regeneration(db_path: str) -> None:
    """Background (daemon thread) NULL-only re-embed pass for the
    restore-completeness flag (#3075 C5 round 2, Borges's design ruling).

    Started by _get_db() AFTER _run_db_one_time_setup returns and
    _db_setup_lock has been RELEASED — never while holding that lock (the
    round-1 defect this round fixes: a synchronous re-embed pass inside the
    lock freezes every other concurrent session's DB access for the pass's
    full duration). Mirrors server.py's _prewarm_embeddings shape (#276): a
    daemon thread, never raises past this function, never exits the process
    (a thread cannot safely crash the process — only a synchronous startup
    gate on the main thread may exit(1), and this is deliberately NOT that).

    Opens its OWN connection — never the caller's _get_db() connection,
    which may be closed or reused concurrently on the main thread by the
    time this thread actually runs.

    #3077: FIRST attempts to acquire the single-flight lease
    (_try_acquire_regeneration_lease) before doing any work at all. If
    another process's lease is fresh, this does no work — no
    _reembed_null_nodes call, no embed() calls, the existing lease row is
    left completely untouched. This is what actually eliminates the
    redundant-compute cost (#3077's whole point): only the lease-holder
    does the expensive scan-and-embed work. #5474: it then starts the
    thread that waits for that lease and looks again, because the holder
    may never finish.

    On completion: delegates to _finalize_embedding_restore_flag, which
    (round 4) decides clear-vs-set from a FRESH, skip-aware state
    re-count of missing embeddings — never from this pass's own returned
    counts dict — with a cause determined by re-checking the CURRENT
    embedder state at that point: "embedder-unavailable" if it dropped
    mid-run, "per-node-failures" if it's still available and individual
    embed() calls simply failed (#345 PR2 retired the third,
    `enabled`-gated cause, "disabled-by-config"). See that function's own
    docstring for the full round 2/3/4 history this line summarizes.
    Because this always writes a DIFFERENT cause than
    "regeneration-running" (or clears the flag outright), the lease is
    inherently self-releasing on completion — no separate release call.
    """
    import sys
    try:
        conn = _open_for_restore(db_path)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            _load_vec_extension(conn)
            held_elsewhere = not _regenerate_under_lease(conn)
        finally:
            conn.close()
        if held_elsewhere:
            _start_restore_lease_wait(db_path)
    except Exception as exc:
        print(
            f"[engram] async embedding restore-completeness regeneration "
            f"FAILED: {exc!r} — DB may still have NULL embeddings; the "
            f"restore-completeness flag stays set from the pre-attempt "
            f"detection. Run tools/engram-regenerate-embeddings.py once the "
            f"underlying issue is resolved.",
            file=sys.stderr,
        )


DEDUP_TOP_K = 15                        # was 5; the dedup-top-k-floor derivation at sim 0.75 to the dedup-near-miss observation was cut by top_k floor, not similarity floor


DEDUP_MIN_SIMILARITY = 0.40               # was 0.50; tight-group recall lifts 65% → 86% at this threshold (precision still 83%)


ACTION_HINT_CORROBORATE_THRESHOLD = 0.65  # was 0.80; old tier fired on only 9.5% of true relateds (effectively dead code)


ACTION_HINT_RELATED_THRESHOLD = 0.50      # was 0.60; recall-precision shift consistent with v4 F1 peak


POLARITY_DEFAULT_MODEL = "dleemiller/ModernCE-large-nli"


POLARITY_DEFAULT_THRESHOLD = 0.46


POLARITY_DEFAULT_MIN_SIMILARITY_FOR_CHECK = 0.30  # below this cosine, skip NLI (truly unrelated)


def _get_thresholds_config() -> dict:
    """Get similarity-threshold config (config.json `thresholds` section).

    Returns a dict with the keys defined in tools/migration/migrate_config_v3.py
    DEFAULT_THRESHOLDS. Falls back to module-level constants if the config
    file is absent or the section is missing.

    Read-on-demand (no caching) so config edits take effect on next call
    without a server restart — same pattern as _get_memory_config and
    _get_embedding_config.
    """
    defaults = {
        "dedup_top_k": DEDUP_TOP_K,
        "dedup_min_similarity": DEDUP_MIN_SIMILARITY,
        "action_hint_corroborate": ACTION_HINT_CORROBORATE_THRESHOLD,
        "action_hint_related": ACTION_HINT_RELATED_THRESHOLD,
        "pattern_balanced_cosine": 0.55,
    }
    if CONFIG_PATH.exists():
        try:
            config = _config_io.read_config_json(CONFIG_PATH)
            user = config.get("thresholds", {})
            if isinstance(user, dict):
                merged = dict(defaults)
                merged.update(user)
                return merged
        except (_config_io.ConfigUnreadableError, OSError):
            pass
    return defaults


class _NLIClassifier:
    """Lazy singleton wrapping a sentence-transformers CrossEncoder for NLI.

    .available()         — True iff loaded successfully
    .score(prem, hyp)    — returns contradiction probability in [0, 1] or None
                           (None on any error or if not available)

    Mirrors _embedder pattern. Single resident model; .score() can be called
    repeatedly without reload cost.
    """

    def __init__(self):
        self._model = None
        self._loaded = False
        self._load_failed = False
        self._loaded_model_name = None  # tracks which model is resident
        self._label_idx_contradiction = None

    def _ensure_loaded(self, model_name: str) -> bool:
        # Reload if the requested model differs from the one resident
        # (mirror EmbeddingManager pattern — config edits to polarity.model
        # take effect on next call without server restart).
        if self._loaded and self._loaded_model_name == model_name:
            return True
        if self._load_failed and self._loaded_model_name == model_name:
            return False
        try:
            # PYTORCH_JIT=0 is needed for DeBERTa-v2-style models on some
            # systems (libnvrtc-builtins.so issue); set defensively.
            os.environ.setdefault("PYTORCH_JIT", "0")
            from sentence_transformers import CrossEncoder  # noqa: WPS433
            device_setting, cpu_threads = _embedding_device_settings()
            device = _cross_encoder_device(device_setting)
            self._model = CrossEncoder(model_name, device=device)
            _cap_cpu_threads(self._model, cpu_threads)
            # ModernCE-large + EttinX use this label order; assume same for
            # other cross-encoder/nli-* models (verified empirically in
            # the 2026-05-10 NLI polarity bake-off).
            self._label_idx_contradiction = 0
            self._loaded = True
            self._load_failed = False
            self._loaded_model_name = model_name
            return True
        except Exception as e:
            # Mirror _embedder pattern: log to stderr so the agent / user
            # has at least one breadcrumb for why POLARITY_ALERT never fires.
            print(f"[engram] Failed to load NLI model '{model_name}': {e}",
                  file=sys.stderr)
            self._load_failed = True
            self._loaded_model_name = model_name
            self._model = None
            return False

    def available(self) -> bool:
        return self._loaded

    def score(self, premise: str, hypothesis: str, model_name: str) -> float | None:
        """Return p(contradiction) in [0, 1] or None on failure/unavailable.

        Single-pair convenience wrapper around score_batch — internal callers
        and the test stub still use this entry point. The hot path
        (_compute_polarity_alerts) goes through score_batch directly.
        """
        scores = self.score_batch([(premise, hypothesis)], model_name)
        if scores is None:
            return None
        return scores[0]

    def score_batch(self, pairs: list, model_name: str) -> list | None:
        """Return [p(contradiction) for each (premise, hypothesis)] or None.

        Single batched forward pass — for K=15 candidates on RTX 5090 this
        is ~33% faster than K sequential single-pair calls per the bake-off
        v2 measurement (16.6ms single-pair median vs 11.1ms batched-32 mean
        for ModernCE-large).
        """
        if not pairs:
            return []
        if not self._ensure_loaded(model_name):
            return None
        try:
            import numpy as np  # noqa: WPS433
            logits = self._model.predict(
                pairs, show_progress_bar=False, batch_size=32
            )
            arr = np.asarray(logits)
            if arr.ndim == 1:
                arr = arr.reshape(1, -1)
            # Numerically stable softmax over the 3 NLI classes (per-row)
            shifted = arr - arr.max(axis=-1, keepdims=True)
            ex = np.exp(shifted)
            probs = ex / ex.sum(axis=-1, keepdims=True)
            return [float(p) for p in probs[:, self._label_idx_contradiction]]
        except Exception:
            return None


_nli_classifier = _NLIClassifier()


def _next_id(conn: sqlite3.Connection, node_type: str) -> str:
    """Generate the next prefixed ID for a given node type using the sequences table.

    Atomic statement handles concurrent increment and returns the new value.
    """
    prefix = TYPE_PREFIX.get(node_type, "nd")
    cursor = conn.execute(
        """
        INSERT INTO sequences (node_type, last_num) VALUES (?, 1)
        ON CONFLICT(node_type) DO UPDATE SET last_num = last_num + 1
        RETURNING last_num
        """,
        (prefix,),
    )
    num = cursor.fetchone()[0]
    return f"{prefix}_{num:04d}"


# #4019: "older" between two nodes. The wall clock can be set back between two creations, so a stamp is not an order.
# Within one id prefix the number is: it comes from one counter (`sequences`, `_next_id`). Across prefixes, or for an
# id without a plain ASCII number, the stamps decide. After a clock step the two rules together are not one order (a
# before b before c before a is possible with two prefixes), so they never replace a cycle check. That is why
# engram_add_edge, where the stamps are the only guard for `subtask_of`, does not use this rule yet.
def _id_order_key(node_id: str) -> "tuple[str, int] | None":
    prefix, sep, number = node_id.partition("_")
    if not prefix or not sep or not (number.isascii() and number.isdigit()):
        return None
    return prefix, int(number)


def created_before(a_id: str, a_stamp: str, b_id: str, b_stamp: str) -> bool:
    """True iff node a was created before node b (#4019)."""
    a_key, b_key = _id_order_key(a_id), _id_order_key(b_id)
    if a_key and b_key and a_key[0] == b_key[0]:
        return a_key[1] < b_key[1]
    return a_stamp < b_stamp


def ids_give_the_order(a_id: str, b_id: str) -> bool:
    """True iff `created_before` decides this pair by the numbers in the ids, not by the stamps."""
    a_key, b_key = _id_order_key(a_id), _id_order_key(b_id)
    return bool(a_key and b_key and a_key[0] == b_key[0])


def created_before_sql(a: str, b: str) -> str:
    """`created_before` as a SQL condition on two `nodes` aliases, for the reports that scan every edge."""
    def prefix(x: str) -> str:
        return f"substr({x}.id, 1, instr({x}.id, '_'))"

    def number(x: str) -> str:
        return f"substr({x}.id, instr({x}.id, '_') + 1)"

    def plain(x: str) -> str:
        return f"instr({x}.id, '_') > 1 AND {number(x)} <> '' AND {number(x)} NOT GLOB '*[^0-9]*'"

    return (f"(CASE WHEN {prefix(a)} = {prefix(b)} AND {plain(a)} AND {plain(b)} "
            f"THEN CAST({number(a)} AS INTEGER) < CAST({number(b)} AS INTEGER) "
            f"ELSE {a}.created_at < {b}.created_at END)")


# What a refusal that rests on the stamps adds: the reader's way out when the clock is the reason.
CLOCK_STEP_HINT = ("The ids do not give the order of these two, so their time stamps decided. If the clock of this machine "
                   "was set back between the two creations, create the replacement again once the clock has passed the "
                   "older node's stamp: it gets a new stamp.")


# Durability verdicts returned by verify_write_durability().
DURABILITY_DURABLE = "durable"
DURABILITY_NOT_DURABLE = "not_durable"
DURABILITY_INDETERMINATE = "indeterminate"


def verify_write_durability(
    conn: sqlite3.Connection, node_id: str, claim_field: str = "claim"
) -> tuple:
    """Post-commit dual read-back. Returns (verdict, detail).

    Replaces the boolean `_verify_durable_write` (alpha#2074 / #2097).
    RENAMED DELIBERATELY: the old name returned a bool, and a caller written
    as `if not _verify_durable_write(...)` would silently stop firing if this
    returned a verdict string instead (every non-empty string is truthy). A
    rename makes any un-updated caller raise AttributeError instead of
    quietly losing its guard.

    WHY TWO READS (alpha#2193). The single same-connection read this replaces
    proves the row is VISIBLE to the connection that wrote it -- not that it
    is DURABLE. Measured, two failure states exist and they are mirror
    images, so neither read alone is honest:

        state                     same-conn read      fresh-conn read
        healthy                   sees it             sees it
        writer-side displaced     sees it  (BLIND)    absent   (correct)
        reader-side corrupt       sees it  (correct)  raises   (FALSE ALARM)

    The writer-side row is the alpha#2193 incident: a full `status: created`
    payload for a write that was rolled back, because the guard read back
    through the one view that was displaced. The reader-side row is the
    mirror measured on a long-lived connection with churned WAL/shm state:
    225 consecutive genuinely-durable writes for which a fresh-connection
    guard would have reported failure.

    Every cell one read gets wrong, the other gets right, so the information
    needed lives in whether they AGREE -- which a boolean cannot express.
    Hence three verdicts, and INDETERMINATE is an honest answer rather than a
    hedge: it means the two views conflict and nothing available at this
    moment says which is lying. A caller can act on it (re-read after a
    checkpoint, escalate, refuse to hand back an id it cannot vouch for);
    it cannot act on a confident wrong answer.

    DO NOT POOL OR CACHE THE SECOND CONNECTION. It is opened fresh per call
    on purpose. A long-lived second connection is free to develop its own
    displaced mapping over time -- which is precisely the failure the second
    read exists to detect. The per-call connect is the mechanism, not an
    unoptimised implementation detail. Measured cost is +0.139 ms per write
    against a trivial harness write (5.13x of a 0.034 ms baseline); against a
    real observation write, which also does embedding, dedup-neighbour search
    and FTS work, it is noise.

    REJECTED ALTERNATIVE, so it is not re-proposed as an obvious saving:
    `PRAGMA data_version` is cheaper and does not work. Measured, it does not
    move at all in the writer-side-displaced state (the incident), and in the
    reader-side state it reads the same as a healthy write. It answers "has
    another connection committed since I last looked" -- a foreign-commit
    detector. The divergence we need to see happens when nobody else has
    committed, which is exactly where the two questions come apart.

    IN-MEMORY CONNECTIONS degrade to the same-conn read alone, and say so in
    the detail payload. The path comes from the connection's own
    `PRAGMA database_list` (column 2), the same idiom the pre-migration
    backup uses, with the same reasoning: an empty path means in-memory, and
    falling back to DB_PATH there would open a DIFFERENT database and report
    every write indeterminate. This reads the connection's configured
    FILENAME, not its page data, so a displaced mapping does not taint it.

    OPEN QUESTION (alpha#2193, unresolved) -- AND THE MECHANISM IS NAMED
    rather than merely conceded. A fourth state in which both reads agree and
    both are wrong is not excluded, and it is not exotic, because THE TWO
    READS ARE NOT INDEPENDENT INSTRUMENTS. In WAL mode both resolve through
    the shared wal-index in the -shm file. Two halves, kept apart on purpose
    because this docstring's whole subject is not overstating evidence:

      MEASURED (the effect) -- 2026-08-25: a second connection saw the
      first connection's UNCHECKPOINTED commit -- a row VERIFIABLY PRESENT
      in the raw bytes of the -wal file and VERIFIABLY ABSENT from the raw
      bytes of the main database file, with a -shm of the expected
      wal-index size present when the second connection read it.
      Re-runnable in about twenty lines against a scratch database; it
      depends on nothing in this codebase's own schema.

      INFERRED (the mechanism) -- from SQLite's documented WAL-index
      architecture, not instrumented at the shared-memory level: resolving
      that row is only possible through the shared index. The one competing
      explanation, SQLite shared-cache mode, is ruled out by measurement
      rather than by argument: no connection in this codebase sets
      shared_cache or locking_mode=EXCLUSIVE anywhere.

    The failure class this guard exists to catch is displacement of that very
    shared component, so the two probes overlap exactly where the failure
    lives. "The shared index lies to both readers identically" is therefore
    the EXPECTED mode of a guard whose probes share a dependency, not a
    strange residual -- where EXPECTED means STRUCTURALLY PREDICTABLE FROM
    THE DEPENDENCY GRAPH, and explicitly NOT frequently-observed: this state
    has never been observed at all. Two states ARE measured in which the
    index misleads exactly one side; misleading both is a difference of
    degree, not of kind.

    THIS DOES NOT WEAKEN THE DESIGN, and the distinction is the point: the
    dual read demonstrably discriminates both failure states anyone has
    measured, so partial independence was sufficient for both real cases.
    What is not established is EXHAUSTIVENESS. A reader who knows why the
    hole exists can reason about whether their own situation is inside it; a
    reader told only "not excluded by any evidence" cannot -- which is the
    whole reason this paragraph is longer than the one it replaces.

    ONE GENUINELY ORTHOGONAL PROBE EXISTS, recorded so it is not re-derived:
    integrity_check does not route through the wal-index, and in the
    alpha#2193 incident it returned ok while the writer's mapping was
    corrupt. That makes it a candidate TIEBREAK ON THE INDETERMINATE BRANCH
    ONLY. It is far too expensive for the write path and is not proposed for
    one.

    Returns:
        (verdict, detail) where verdict is one of DURABILITY_DURABLE,
        DURABILITY_NOT_DURABLE, DURABILITY_INDETERMINATE, and detail carries
        `same_conn` / `fresh_conn` (True | False | None-with-error) plus
        `fresh_conn_error` and `in_memory` when they apply.
    """

    def _row_present(c) -> bool:
        row = c.execute(
            f"SELECT {claim_field} FROM nodes WHERE id = ?", (node_id,)
        ).fetchone()
        if row is None:
            return False
        value = row[claim_field] if isinstance(row, sqlite3.Row) else row[0]
        return bool(value and str(value).strip())

    detail = {}

    # --- read 1: the connection that did the write ---
    try:
        same = _row_present(conn)
    except Exception as exc:  # a writing connection too broken to read itself
        detail["same_conn"] = None
        detail["same_conn_error"] = f"{type(exc).__name__}: {exc}"
        return DURABILITY_INDETERMINATE, detail
    detail["same_conn"] = same

    # --- resolve the on-disk path WITHOUT trusting the suspect connection's data ---
    try:
        _row = conn.execute("PRAGMA database_list").fetchone()
        db_file = _row[2] if _row else ""
    except Exception as exc:
        # Path resolution FAILED -- which is NOT the same as "the path is
        # empty because this is in-memory". Falling through to the in-memory
        # branch here would return a verdict computed from `same` alone while
        # flagging it `in_memory: True`, i.e. a silent guess wearing a
        # confident label -- the exact failure this function exists to close.
        # Found in review of alpha#2236; unreachable in practice (the
        # same-conn read above already succeeded, so the connection answers
        # queries), which is why it must be recorded rather than trusted.
        detail["fresh_conn"] = None
        detail["db_path_resolution_error"] = f"{type(exc).__name__}: {exc}"
        return DURABILITY_INDETERMINATE, detail

    if not db_file:
        # In-memory: there is no second view to open. Report the degraded
        # coverage rather than inventing one against the wrong database.
        detail["in_memory"] = True
        detail["fresh_conn"] = None
        return (DURABILITY_DURABLE if same else DURABILITY_NOT_DURABLE), detail

    # --- read 2: a connection that has never seen this write ---
    fresh_conn = None
    try:
        fresh_conn = sqlite3.connect(db_file)
        fresh_conn.row_factory = sqlite3.Row
        fresh = _row_present(fresh_conn)
        detail["fresh_conn"] = fresh
    except Exception as exc:
        detail["fresh_conn"] = None
        detail["fresh_conn_error"] = f"{type(exc).__name__}: {exc}"
        return DURABILITY_INDETERMINATE, detail
    finally:
        if fresh_conn is not None:
            try:
                fresh_conn.close()
            except Exception:
                pass

    if same and fresh:
        return DURABILITY_DURABLE, detail
    if not same and not fresh:
        return DURABILITY_NOT_DURABLE, detail
    return DURABILITY_INDETERMINATE, detail


def durability_failure_response(verdict: str, detail: dict, id_field: str = "",
                                node_id: str = "", refs: str = "", *,
                                subject: "Optional[dict]" = None, remedy: str = "") -> dict:
    """Build the caller-facing dict for a non-durable verdict.

    Extracted in review of alpha#2236: the three-way branch and its two long
    error strings were near-identical copies in _add_observation_impl and
    _add_conjecture_impl, differing only in the id field name and the issue
    numbers cited. The PR that introduced the third verdict grew that
    duplicated surface from a one-line boolean check to a full branch, which
    is where the next wording tweak would silently drift one copy from the
    other.

    A tool that changes an existing node or edge creates no id to report (#5437): it passes `subject` (the
    fields that name what it changed, and the values it tried to write) and `remedy` (the text of its retry
    class, naming its read tool) instead of `id_field`, `node_id` and `refs`.
    """
    indeterminate = verdict == DURABILITY_INDETERMINATE
    status = "durability_indeterminate" if indeterminate else "failed_not_durable"
    if subject is not None:
        lead = (
            "Write COMMITTED but its durability cannot be confirmed: the read-back after commit does not settle "
            "whether the change is there." if indeterminate else
            "Write did not verify as durable on read-back after commit: neither connection shows the change.")
        return {**subject, "status": status, "durability": detail, "error": f"{lead} {remedy}"}
    if indeterminate:
        error = (
            "Write COMMITTED but its durability cannot be confirmed: the "
            "writing connection and a fresh connection DISAGREE about "
            "whether the row is present, and nothing available here says "
            "which view is correct. The node id above may or may not "
            "resolve. Do NOT cite it until re-verified, and do NOT retry "
            "automatically -- a retry risks a double-write if the row did "
            "land. Re-read after a checkpoint, or escalate. See alpha#2193."
        )
    else:
        error = (
            "Write did not verify as durable on read-back after commit -- "
            "the row is missing or its claim is empty on BOTH the writing "
            "connection and a fresh one. Do NOT retry automatically; a retry "
            f"after a partial commit risks a double-write. See alpha#1947, {refs}."
        )
    return {
        "status": status,
        id_field: node_id,
        "durability": detail,
        "error": error,
    }


def _node_to_dict(row: sqlite3.Row) -> dict:
    """Convert a sqlite3.Row to a clean dict, omitting None values.

    Strips the 'embedding' field — it's a 384-float array only needed
    internally for similarity search, never useful in tool output.
    """
    d = dict(row)
    d.pop("embedding", None)
    return {k: v for k, v in d.items() if v is not None}


def _generate_snapshot(conn: sqlite3.Connection) -> str:
    """Generate the text snapshot for git diffing."""
    now = _now()
    total = conn.execute("SELECT COUNT(*) as c FROM nodes").fetchone()["c"]
    current = conn.execute(
        "SELECT COUNT(*) as c FROM nodes WHERE is_current = 1"
    ).fetchone()["c"]
    superseded = total - current
    edge_count = conn.execute("SELECT COUNT(*) as c FROM edges").fetchone()["c"]

    lines = [
        f"# Knowledge Graph Snapshot",
        f"# Generated: {now}",
        f"# Nodes: {total} ({current} current, {superseded} superseded)",
        f"# Edges: {edge_count}",
        "",
    ]

    type_order = [
        "evidence",
        "axiom",
        "definition",
        "person",
        "observation_factual",
        "observation_predictive",
        "prediction",
        "derivation",
        "theory",
        "conjecture",
        "contradiction",
        "question",
        "goal",
        "goal_tension",
        "lesson",
    ]
    type_labels = {
        "evidence": "Evidence",
        "axiom": "Axioms",
        "definition": "Definitions",
        "person": "People",
        "observation_factual": "Observations — Factual",
        "observation_predictive": "Observations — Predictive",
        "prediction": "Predictions",
        "derivation": "Derivations",
        "theory": "Theories",
        "conjecture": "Conjectures",
        "contradiction": "Contradictions",
        "question": "Questions",
        "goal": "Goals",
        "goal_tension": "Goal Tensions",
        "task": "Tasks",
        "lesson": "Lessons",
    }

    for ntype in type_order:
        nodes = conn.execute(
            "SELECT * FROM nodes WHERE type = ? ORDER BY id", (ntype,)
        ).fetchall()
        if not nodes:
            continue

        current_count = sum(1 for n in nodes if n["is_current"])
        sup_count = len(nodes) - current_count
        label = type_labels.get(ntype, ntype)
        count_str = f"{current_count} current"
        if sup_count:
            count_str += f", {sup_count} superseded"
        lines.append(f"## {label} ({count_str})")
        lines.append("")

        for n in nodes:
            status_tag = "CURRENT" if n["is_current"] else f"SUPERSEDED by {n['superseded_by']}"
            conf_str = f"conf: {n['confidence']:.2f}" if n["confidence"] is not None else "no conf"

            if ntype == "evidence":
                date_tag = f" [{n['source_date']}]" if n['source_date'] else ""
                lines.append(f"### {n['id']} [{n['source_domain']}]{date_tag} [{status_tag}]")
                lines.append(f"Title: {n['source_title']}")
                lines.append(f"URL: {n['source_url']}")
            elif ntype == "axiom":
                lines.append(f"### {n['id']} [{conf_str}] [{status_tag}]")
                lines.append(f"Claim: {n['claim']}")
                if n["logical_chain"]:
                    lines.append(f"Basis: {n['logical_chain'][:200]}")
            elif ntype == "definition":
                lines.append(f"### {n['id']} [{status_tag}]")
                meta = _metadata_dict(n["metadata"])
                term = meta.get("term", "")
                defn = meta.get("definition", n["claim"] or "")
                lines.append(f"Term: {term}")
                lines.append(f"Definition: {defn}")
            elif ntype == "conjecture":
                lines.append(f"### {n['id']} [{conf_str}] [{n['status'] or 'active'}] [{status_tag}]")
                lines.append(f"Claim: {n['claim']}")
                if n["logical_chain"]:
                    lines.append(f"Basis: {n['logical_chain'][:200]}")
            elif ntype.startswith("observation"):
                lines.append(
                    f"### {n['id']} [{conf_str}] [{n['quote_type']}] [{status_tag}]"
                )
                lines.append(f"Claim: {n['claim']}")
                quote_preview = (n["quoted_text"] or "")[:120]
                lines.append(f"Source: {n['evidence_id']} | Quote: \"{quote_preview}\"")
                # Show predictions that depend on this observation (incoming
                # predicted_by; post-direction-fix, observations are targets of
                # predicted_by edges sourced from the predictions they ground).
                # #2252 W6: reads PREDICTION_PAIRING_RELATIONS directly (same
                # module, no need for the NOT-EXISTS-shaped
                # prediction_pairing_exemption_sql helper — this is a plain
                # SELECT, a different call shape) so a future rename of the
                # pairing relation cannot silently break this display site
                # the way the pre-W6 hardcoded 'supported_by' literal did
                # (site missed by the original W6 spec's four-site list; see #2252).
                edges = conn.execute(
                    f"SELECT source_id FROM edges WHERE target_id = ? "
                    f"AND relation IN ({_PREDICTION_PAIRING_PLACEHOLDERS}) "
                    f"AND source_id IN (SELECT id FROM nodes WHERE type = 'prediction')",
                    (n["id"], *_PREDICTION_PAIRING_RELATIONS_SORTED),
                ).fetchall()
                for e in edges:
                    lines.append(f"Depended on by: {e['source_id']}")
            elif ntype == "prediction":
                lines.append(f"### {n['id']} [{n['status']}] [{status_tag}]")
                lines.append(f"Event: {n['predicted_event']}")
                if n["resolution_timeframe"]:
                    lines.append(f"Timeframe: {n['resolution_timeframe']}")
            elif ntype in ("derivation", "theory"):
                lines.append(f"### {n['id']} [{conf_str}] [{status_tag}]")
                lines.append(f"Claim: {n['claim']}")
                # #2657 (fourth sibling of #2624): the old literal
                # ('derives_from', 'cites') predates acknowledged_derives_from
                # and silently dropped a premise reached only via that
                # relation from a label ("Derives from:") that asserts
                # completeness. CITATION_SUPPORT_RELATIONS (derives_from,
                # supported_by, acknowledged_derives_from) is the one-hop
                # premise set #2618/#2624 established -- but this site's
                # OLD query also included 'cites', which is NOT a premise
                # relation and is not in that constant. Keeping 'cites'
                # unioned in preserves today's rendered shape (nothing
                # already shown disappears) while adding the missing
                # premise relation -- the smallest change consistent with
                # the "Derives from:" label as written, per the issue's own
                # stated preference among its three options.
                _snapshot_support_rels = sorted(CITATION_SUPPORT_RELATIONS | {"cites"})
                edges = conn.execute(
                    "SELECT target_id, relation FROM edges WHERE source_id = ? AND relation IN "
                    f"({','.join('?' for _ in _snapshot_support_rels)})",
                    (n["id"], *_snapshot_support_rels),
                ).fetchall()
                support_ids = [e["target_id"] for e in edges]
                if support_ids:
                    lines.append(f"Derives from: {', '.join(support_ids)}")
                if n["logical_chain"]:
                    chain_preview = n["logical_chain"][:200]
                    lines.append(f"Logic: {chain_preview}")
                if n["supersedes"]:
                    lines.append(f"Supersedes: {n['supersedes']}")
            elif ntype == "contradiction":
                lines.append(f"### {n['id']} [{status_tag}]")
                lines.append(f"Description: {n['claim']}")
                edges = conn.execute(
                    "SELECT target_id FROM edges WHERE source_id = ? "
                    "AND relation IN ('contradicts', 'acknowledged_contradicts') ORDER BY id",
                    (n["id"],),
                ).fetchall()
                for e in edges:
                    lines.append(f"Conflicts: {e['target_id']}")
            elif ntype == "question":
                lines.append(f"### {n['id']} [{n['status']}] [{status_tag}]")
                lines.append(f"Question: {n['claim']}")
            elif ntype == "goal":
                lines.append(f"### {n['id']} [{n['status'] or 'open'}] [{status_tag}]")
                lines.append(f"Goal: {n['claim']}")
                if n["logical_chain"]:
                    lines.append(f"Motivation: {n['logical_chain'][:200]}")
            elif ntype == "goal_tension":
                lines.append(f"### {n['id']} [{n['status'] or 'open'}] [{status_tag}]")
                lines.append(f"Tension: {n['claim']}")
                edges = conn.execute(
                    "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'tensions'",
                    (n["id"],),
                ).fetchall()
                for e in edges:
                    lines.append(f"Between: {e['target_id']}")
                if n["logical_chain"]:
                    lines.append(f"Analysis: {n['logical_chain'][:200]}")
            elif ntype == "task":
                meta = _metadata_dict(n["metadata"])
                scope = meta.get("scope", "routine")
                lines.append(f"### {n['id']} [{n['status'] or 'planned'}] [{scope}] [{status_tag}]")
                lines.append(f"Task: {n['claim']}")
                serves_edges = conn.execute(
                    "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'serves'",
                    (n["id"],),
                ).fetchall()
                for e in serves_edges:
                    lines.append(f"Serves: {e['target_id']}")
                # tasks are not snapshot-rendered (see test_c2_task_nodes_are_not_rendered_in_the_snapshot_at_all); a new task's implements_ids edge is `about`: add it here when tasks are rendered.
                impl_edges = conn.execute(
                    "SELECT target_id, relation FROM edges WHERE source_id = ? AND relation IN ('cites', 'subtask_of')",
                    (n["id"],),
                ).fetchall()
                for e in impl_edges:
                    lines.append(f"{e['relation'].replace('_', ' ').title()}: {e['target_id']}")
            elif ntype == "person":
                meta = _metadata_dict(n["metadata"])
                person_name = meta.get("name", "")
                person_role = person_relation(meta)
                lines.append(f"### {n['id']} [{status_tag}]")
                lines.append(f"Person: {person_name}")
                if person_role:
                    lines.append(f"Role: {person_role}")
                if n["logical_chain"]:
                    lines.append(f"Background: {n['logical_chain'][:200]}")
            elif ntype == "lesson":
                meta = _metadata_dict(n["metadata"])
                lines.append(f"### {n['id']} [{conf_str}] [{status_tag}]")
                lines.append(f"Claim: {n['claim']}")
                nudge = meta.get("scaffolding_nudge", "")
                if nudge:
                    lines.append(f"Nudge: {nudge}")
                # Incidents point AT the lesson via `exemplifies` (incident → lesson).
                incident_rows = conn.execute(
                    "SELECT source_id FROM edges WHERE target_id = ? AND relation = 'exemplifies'",
                    (n["id"],),
                ).fetchall()
                incidents = [r["source_id"] for r in incident_rows]
                if incidents:
                    lines.append(f"Incidents: {', '.join(incidents)}")
                # Context edges flow lesson → context_node: `about` since #2243,
                # `cites` for legacy rows written before it.
                ctx_rows = conn.execute(
                    "SELECT target_id FROM edges WHERE source_id = ? AND relation IN ('cites', 'about')",
                    (n["id"],),
                ).fetchall()
                ctx_ids = [r["target_id"] for r in ctx_rows]
                if ctx_ids:
                    lines.append(f"Context: {', '.join(ctx_ids)}")
                if n["logical_chain"]:
                    lines.append(f"Logic: {n['logical_chain'][:200]}")

            lines.append("")

    return "\n".join(lines)


def _write_binary_backup(
    src_db_path: str,
    backup_dir: Path,
    max_keep: int = 7,
    filename: str | None = None,
    glob_pattern: str = "knowledge-*.db",
    src_snapshot: "Path | None" = None,
) -> dict:
    """Write a timestamped binary hot-copy of knowledge.db to backup_dir.

    Uses sqlite3.Connection.backup() — the same WAL-safe hot-copy approach as
    engram_backup.dump_stripped — so the live database is never locked hard.

    Naming: knowledge-YYYYMMDD.db (one file per calendar day) by default. Pass
    `filename` to write under a caller-chosen name instead (e.g. a
    migration-keyed pre-migration copy) — defaults to None, i.e. every
    existing caller is byte-equivalent to before this parameter existed.

    Idempotent skip: when `filename` is None, a file for today already
    existing skips the write. This same-day skip does NOT apply when
    `filename` is supplied — a caller-supplied name carries its own
    timestamp and is unique per run by construction, so an exists() skip
    there could only ever fire on a pathological collision, not a
    legitimate same-day repeat.

    Rotation: after a successful write, all but the max_keep newest files
    matching `glob_pattern` (sorted by mtime) are deleted. `glob_pattern`
    defaults to the daily-ladder pattern; pass a caller-specific pattern
    (with its own `max_keep`) to give a copy family its own rotation,
    isolated from the daily ladder's.

    `src_snapshot` (B-2, #5063): a checkpoint that already holds the owner's one snapshot of
    the store passes that file, and the ladder file is a byte copy of IT (staged beside the
    destination, then renamed into place) -- `src_db_path` is then not opened at all, so the
    owner's store lock is taken once per checkpoint. Default None: today's behaviour.

    Returns:
        {"path": str, "bytes": int, "pruned": int}  — successful write
        {"skipped": "same-day copy exists", "path": str}  — idempotent skip
            (default-naming mode only; never returned when `filename` is set)
        {"error": str}  — any failure (best-effort: never raises, never blocks nap)

    Note: backup_dir (DATA_DIR / "db-backup") should be listed in
    ~/.engram/.gitignore ($ENGRAM_HOME) so the binary files are never committed to the ENGRAM
    git repo. The gitignore for the ENGRAM data dir lives at runtime
    (~/.engram/.gitignore, under $ENGRAM_HOME), not in the source tree.
    """
    dest_path: Path | None = None
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        if filename is not None:
            dest_path = backup_dir / filename
        else:
            today_str = date.today().strftime("%Y%m%d")
            dest_path = backup_dir / f"knowledge-{today_str}.db"

            if dest_path.exists():
                return {"skipped": "same-day copy exists", "path": str(dest_path)}

        if src_snapshot is not None:
            import shutil
            staged = dest_path.with_name("." + dest_path.name + ".tmp")
            try:
                shutil.copyfile(str(src_snapshot), str(staged))
                os.replace(str(staged), str(dest_path))
            finally:
                staged.unlink(missing_ok=True)
        else:
            src_conn = sqlite3.connect(src_db_path)
            try:
                dest_conn = sqlite3.connect(str(dest_path))
                try:
                    src_conn.backup(dest_conn)
                finally:
                    dest_conn.close()
            finally:
                src_conn.close()

        return _finish_binary_backup(dest_path, backup_dir, glob_pattern, max_keep)

    except Exception as e:
        # Remove any partial/zero-byte dest_path so a same-day retry isn't
        # blocked by the idempotency check pointing at a corrupt file.
        if dest_path is not None:
            try:
                dest_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"error": str(e)}


def _finish_binary_backup(dest_path: Path, backup_dir: Path, glob_pattern: str, max_keep: int) -> dict:
    """The tail both binary-backup writers share (S-2): measure the file just written, then prune
    the copy family to its `max_keep` newest by mtime. ONE body, so the connection variant below and
    `_write_binary_backup` cannot drift on rotation. Raises on a stat failure; the callers' own
    `except` turns that into `{"error": ...}`."""
    backup_bytes = dest_path.stat().st_size

    # Prune: keep only the max_keep newest files matching glob_pattern, by mtime.
    all_backups = sorted(
        backup_dir.glob(glob_pattern),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    pruned = 0
    for old_file in all_backups[max_keep:]:
        try:
            old_file.unlink()
            pruned += 1
        except OSError:
            pass  # best-effort: skip files we can't remove

    return {"path": str(dest_path), "bytes": backup_bytes, "pruned": pruned}


def _write_binary_backup_from_conn(
    src_conn: sqlite3.Connection,
    backup_dir: Path,
    max_keep: int,
    filename: str,
    glob_pattern: str,
) -> dict:
    """`_write_binary_backup`'s hot copy taken FROM the caller's own connection (S-2, ledger row 12).

    The pre-migration backup of the store the owner migrates: `src_conn.backup()` runs on the
    connection that is about to run the rungs, so no second connection to the store is opened (a
    second one would contend with the first for the WAL write lock). Same file name rule, same
    rotation and same return shape as `_write_binary_backup` called with `filename=`; never raises.
    """
    dest_path: Path | None = None
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        dest_path = backup_dir / filename
        # A copy of the whole store is the owner's alone: create it 0600 BEFORE any data is written
        # (sqlite would create it with the umask's 0644), and chmod again in case the name pre-existed.
        os.close(os.open(str(dest_path), os.O_WRONLY | os.O_CREAT, 0o600))
        # Connection.backup() from a connection that holds an OPEN WRITE TRANSACTION never finishes (SQLite
        # answers BUSY to every step and Python retries forever: measured, a store with NULL embeddings left one
        # open by the setup's own earlier statements, so the owner would hang at start holding the maintenance
        # lock). Flush first. Safe here: every statement setup has issued before the backup is independently
        # idempotent (the same reason the path variant of the FTS repair commits before it opens its own connection).
        if src_conn.in_transaction:
            src_conn.commit()
        dest_conn = sqlite3.connect(str(dest_path))
        try:
            src_conn.backup(dest_conn)
        finally:
            dest_conn.close()
        os.chmod(str(dest_path), 0o600)
        return _finish_binary_backup(dest_path, backup_dir, glob_pattern, max_keep)
    except Exception as e:
        if dest_path is not None:
            try:
                dest_path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"error": str(e)}


#: The latest checkpoint snapshot step of this process (engram_lifecycle._SnapshotStep), or None. While it is
#: unfinished no other one starts (#2652). The tools run on a thread pool: the lock makes the look for an
#: unfinished step and the start of a new one a single act. It is never held while a step is waited for.
_snapshot_step = None
_snapshot_step_lock = threading.Lock()

#: One advance at a time (engram_lifecycle._AdvanceHold): held from before the capture until the counter and
#: the log line are written. ``_advances_completed`` counts the holds that moved the counter.
_advance_lock = threading.Lock()
_advances_completed = 0


def _maybe_run_daily_git_gc(data_dir: "Path") -> dict:
    """Run `git gc` at most once per calendar day to compact loose objects.

    Why this exists: loose objects are stored as full zlib copies with NO
    delta compression — deltas are only computed at pack time, i.e. by gc.
    Measured 2026-08-15 on a real install: one knowledge.sql commit landed as
    8.9 MB of loose objects vs a real content delta of ~100 KB gzipped. The
    delta-friendly text-dump design (knowledge.sql, session_log.md before this
    change, graph_snapshot.md) buys nothing without periodic gc to realize it.

    `git gc --auto` will NOT fire on its own at ENGRAM's object counts: its
    default threshold (gc.auto) is 6700 loose objects (confirmed via `git
    gc --help` / `man git-gc`, not assumed), and a real install measured
    2026-08-15 sits around ~1200. Hence an explicit daily gc, not reliance on
    the automatic heuristic.

    Idempotency: a date-stamped marker file (data_dir / ".git-gc-stamp",
    contents = YYYYMMDD), same one-run-per-calendar-day shape as
    _write_binary_backup's knowledge-YYYYMMDD.db naming, so this runs at most
    once a day regardless of how many naps/checkpoints happen that day.

    Timing (measured 2026-08-15, real repo copy, NOT the live install — see
    GIT_GC_TIMEOUT above): ~14s first run on a 1.1 GB / 1196-loose-object
    repo (1.1 GB -> 586 MB packed), ~1.4s on a repeat run with nothing new
    to pack. GIT_GC_TIMEOUT (300s) is a generous bound, not the expected
    duration.

    Best-effort: never raises, never blocks a nap/checkpoint. A failed or
    timed-out gc just means the next calendar day tries again (the stamp is
    only written on success).

    Returns:
        {"skipped": "not a git repo"}       — no .git yet (e.g. brand-new install)
        {"skipped": "already ran today"}    — idempotent skip
        {"ran": True, "duration_s": float}  — successful gc
        {"error": str}                      — timeout / non-zero exit / exception
    """
    try:
        if not (data_dir / ".git").exists():
            return {"skipped": "not a git repo"}

        stamp_path = data_dir / ".git-gc-stamp"
        today_str = date.today().strftime("%Y%m%d")
        if stamp_path.exists():
            try:
                if stamp_path.read_text(encoding="utf-8").strip() == today_str:
                    return {"skipped": "already ran today"}
            except OSError:
                pass  # unreadable stamp — fall through and just try gc again

        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        start = time.monotonic()

        # `git gc` forks `git pack-objects` / `git repack`. subprocess.run's own
        # timeout handling only kills the immediate `git gc` process, which can
        # orphan a still-running child that keeps writing into .git after we've
        # given up and moved on to `git add`/`git commit` (#2048 review). Use
        # Popen directly (run()'s TimeoutExpired doesn't hand back the process
        # object, so there is nothing to kill the group of) and launch gc in its
        # own session/process-group so a timeout can take the whole tree with it.
        popen_kwargs: dict = dict(
            cwd=data_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen([GIT_EXE, "gc", "--quiet"], **popen_kwargs)
        except (FileNotFoundError, OSError) as e:
            return {"error": str(e)}

        try:
            stdout, stderr = proc.communicate(timeout=GIT_GC_TIMEOUT)
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            return {"error": f"git gc timed out after {GIT_GC_TIMEOUT}s"}
        except OSError as e:
            return {"error": str(e)}
        duration = time.monotonic() - start

        if returncode != 0:
            return {"error": f"git gc exited {returncode}: {(stderr or '')[:300]}"}

        try:
            stamp_path.write_text(today_str, encoding="utf-8")
        except OSError:
            pass  # best-effort marker — a missed write just re-runs gc later today

        return {"ran": True, "duration_s": round(duration, 2)}
    except Exception as e:
        return {"error": str(e)}


# -- B-2 (#5063, part of #2652): a checkpoint reads ONE owner snapshot -----------------------------------------
# Behind `engramd.commit_snapshot_reads_via_owner` (default OFF, read through the shared flag resolver by
# tools/_owner_read.flag_applies) a checkpoint asks the engramd owner for ONE `snapshot` and feeds the async
# per-turn durable snapshot, the sync knowledge.sql dump and the daily binary ladder from that copy. Every
# result dict carries `snapshot_path`: "direct (flag off)" | "owner" | "direct (owner down)" |
# "refused (<the owner's answer>)", plus "direct (emergency)" / "direct (degraded)" for the two paths that stay
# direct (they run during corruption handling; their owner path belongs to the writes unit). With the flag ON
# and the owner up but failing, the checkpoint NEVER opens the live store: it reports like a failed dump
# (one CRITICAL stderr line, no knowledge.sql rewrite, no ladder file, no RESTART) and the next one retries.
COMMIT_SNAPSHOT_FLAG_KEY = "commit_snapshot_reads_via_owner"
# A JUDGEMENT, not a measurement: the helper's own default (the owner's snapshot deadline is 30 s; the client
# waits past it so the owner's typed timeout reply arrives instead of this side giving up first).
COMMIT_SNAPSHOT_OWNER_TIMEOUT_SECONDS = 35.0


class _CommitSnapshotOwnerError(RuntimeError):
    """The owner could not give the checkpoint its snapshot (flag ON). Raised by tools/_owner_read.snapshot,
    tagged with `owner_reason` / `owner_commit`; turned into a `refused (...)` label by the checkpoint."""


def _commit_snapshot_owner():
    """``(tools._owner_read, OwnerReadSpec)`` for the checkpoint. home is the data directory THIS server is
    configured for (the flag and the socket are resolved against it)."""
    from tools import _owner_read as owner_read
    return owner_read, owner_read.OwnerReadSpec(
        flag_key=COMMIT_SNAPSHOT_FLAG_KEY,
        error_cls=_CommitSnapshotOwnerError,
        home=Path(DATA_DIR),
        never_empty="The checkpoint did not fall back to reading the live store directly.",
        snapshot_timeout=COMMIT_SNAPSHOT_OWNER_TIMEOUT_SECONDS,
    )


def _commit_snapshot_flag_on() -> bool:
    """True iff the owner flag is ON and this server's store is this home's store (``flag_applies``). A flag that
    cannot be read is OFF (the U4d precedent), but not silently when the helper itself cannot be loaded."""
    try:
        owner_read, spec = _commit_snapshot_owner()
        return bool(owner_read.flag_applies(spec, Path(DB_PATH)))
    except Exception as e:
        print(
            f"[engram snapshot] engramd.{COMMIT_SNAPSHOT_FLAG_KEY}: owner-read helper unavailable "
            f"({type(e).__name__}); reading as OFF",
            file=sys.stderr,
        )
        return False


def _ask_owner_for_snapshot(dest: Path) -> "tuple[str, Optional[str]]":
    """Ask the owner for one snapshot at ``dest``. Returns ``(label, detail)``:

      ("owner", None)                    a well-formed answer and a regular file at ``dest``
      ("direct (owner down)", None)      no owner was listening: nothing reached it, so the direct path is safe
      ("refused (<answer>)", <text>)     every other outcome -- a Rejected (indeterminate or not), an
                                         Unavailable that is not ``down`` (timeout, busy, busy_or_stuck,
                                         protocol, path_too_long, local, ...), a malformed Ok -- the file at
                                         ``dest`` is never trusted, and the caller must NOT open the live store

    ``down`` is told from the rest by the `owner_reason` tag the helper sets, never by the message text."""
    try:
        owner_read, spec = _commit_snapshot_owner()
        owner_read.snapshot(spec, dest)
        return "owner", None
    except _CommitSnapshotOwnerError as exc:
        reason = getattr(exc, "owner_reason", None) or "unknown"
        if getattr(exc, "owner_down", False):  # set only by the helper's Unavailable(down) branch, never by a Rejected's own reason string
            return "direct (owner down)", None
        if getattr(exc, "owner_commit", None) == "indeterminate":
            reason += ", indeterminate"
        return f"refused ({reason})", " ".join(str(exc).split())
    except Exception as exc:  # belt: the helper raises its own typed error by contract; anything else is still a refusal
        return f"refused ({type(exc).__name__})", f"{type(exc).__name__}: {' '.join(str(exc).split())}"


def _commit_capture_time() -> "Optional[str]":
    """The CAPTURE time, read before the owner is asked, so it is never later than the state it stamps (#4647)."""
    try:
        import engram_backup  # lazy, like the other checkpoint imports
        return engram_backup.format_dump_time()
    except Exception:  # noqa: BLE001 - a missing stamp must never fail the checkpoint
        return None


def _capture_async_snapshot(conn: sqlite3.Connection, turn: int, seq: int, sw) -> "tuple[Optional[dict], str, Optional[str]]":
    """The async path's per-turn durable snapshot: ``(capture, snapshot_path, refusal_detail)``. ``capture`` is the
    dict ``write_durable_snapshot`` returns (or ``{"error"}``), or None when the owner refused (then
    ``refusal_detail`` is set and the live store was NOT opened)."""
    if not _commit_snapshot_flag_on():
        return sw.write_durable_snapshot(conn, turn, seq), "direct (flag off)", None
    captured_at = _commit_capture_time()
    final = sw.owner_snapshot_dest(turn, seq)
    label, detail = _ask_owner_for_snapshot(final)
    if label == "owner":
        return sw.adopt_owner_snapshot(final, captured_at), "owner", None
    if label == "direct (owner down)":
        return sw.write_durable_snapshot(conn, turn, seq), label, None
    return None, label, detail


def _degraded_marker_present() -> bool:
    """True when the store is marked degraded (#786). A marker that cannot be read counts as absent."""
    try:
        import engram_walguard as _wg
        return _wg.read_degraded_marker(DATA_DIR) is not None
    except Exception:  # noqa: BLE001
        return False


def _commit_snapshot(
    conn: sqlite3.Connection,
    message: str,
    mode: str,
    skip_checkpoint: bool = False,
    turn: "int | None" = None,
    commit_later: "list | None" = None,
) -> dict:
    """Durable snapshot dispatch (#1673).

    Normal nap/session checkpoints take the ASYNC path: a per-turn fsync'd binary
    snapshot is captured synchronously (the durability boundary) and the slow
    iterdump→knowledge.sql + git commit/push is enqueued to the serialized snapshot
    worker, moving the ~87% turn-advance cost off the hot path.

    A snapshot has two phases (#2652): the CAPTURE, and the COMMIT PHASE (queue the job; on the sync path
    stage, commit, push). With ``commit_later`` None both run here, which is what the emergency and recovery
    dumps want. A checkpoint passes a list: the commit phase is appended to it as a callable that returns the
    finished result, and the caller runs it after the turn counter and the session-log line. A path that
    captured nothing appends nothing. ``turn`` is the turn the snapshot belongs to (an advance passes the
    target turn, before the counter moves); None means the current turn. No ``git gc`` runs here.

    When the per-turn copy RETURNS an error, the sync path still runs and the result names that first failure
    as ``capture_error``. Whether the checkpoint counts as backed up is ``engram_lifecycle._backup_ok``'s call.

    The delicate cases stay on the proven SYNCHRONOUS path (_commit_snapshot_sync):
      - mode == "emergency": the walguard #786 dump must secure data inline before
        returning — an enqueue-and-return would defeat the point.
      - a degraded WAL marker is present: we're mid-corruption-handling; keep the
        careful sync ordering unchanged.
      - the async worker can't run (git unavailable / import or start failure) or
        the sync binary capture fails: fall back to sync so no turn loses durability.
    """
    degraded = False
    try:
        import engram_walguard as _wg
        degraded = _wg.read_degraded_marker(DATA_DIR) is not None
    except Exception:
        pass  # can't read marker → conservative: treat as not-degraded, dispatch normally

    owner_refusal = None
    if mode != "emergency" and not degraded:
        refusal_out: dict = {}
        async_result = _commit_snapshot_async(conn, message, mode, skip_checkpoint, _refusal_out=refusal_out,
                                              turn=turn, commit_later=commit_later)
        if async_result is not None:
            return async_result
        # async unavailable or capture failed → fall through; durability preserved sync.
        # B-2 (#5063): an owner that REFUSED the async snapshot is carried to the sync path, which reports it
        # (one CRITICAL line, no dump, no ladder) without asking again: a second request to an owner that just
        # timed out would double the stall, and a refusal is not a durability gap the sync path could fill.
        owner_refusal = refusal_out.get("refusal")
        capture_error = refusal_out.get("capture_error")
    else:
        capture_error = None

    result = _commit_snapshot_sync(conn, message, mode, skip_checkpoint, _owner_refusal=owner_refusal,
                                   commit_later=commit_later)
    # The sync fallback may well succeed; the per-turn copy still failed, and the reply says so.
    if capture_error and isinstance(result, dict):
        result["capture_error"] = capture_error
    # R3 on the sync path too: an emergency/degraded/fallback checkpoint should still
    # surface the async worker's backlog loudly (a git history that silently stops
    # advancing is a false-in-the-graph failure). Best-effort; never blocks the commit.
    try:
        import engram_snapshot_worker as _sw
        if isinstance(result, dict):
            result.setdefault("snapshot_lag", _sw.compute_snapshot_lag())
    except Exception:
        pass
    return result


def _acquire_read_mark(
    conn: sqlite3.Connection, fn_name: str
) -> "tuple[bool, str, Optional[str]]":
    """#786 WAL read-mark acquire, shared by the async and sync snapshot paths (#3222).

    Returns ``(held_txn, read_mark, read_mark_error)``:
      - ``(False, "inherited", None)`` when conn is already in a transaction (no BEGIN
        is issued; sqlite3's default isolation is non-autocommit, so any uncommitted
        DML leaves ``in_transaction`` True).
      - ``(True, "held", None)`` when BEGIN DEFERRED and the sqlite_master read both
        succeed. A real-page read is what forces a genuine WAL read mark; ``SELECT 1``
        touches no page and would not.
      - ``(held, "failed", <error text>)`` when either statement raises, plus one
        stderr line naming ``fn_name``. ``held`` is True if the BEGIN itself succeeded
        (the read after it failed), so the caller's release still COMMITs.
    Never raises. The capture still runs on failure (durability wins).
    """
    if conn.in_transaction:
        return False, "inherited", None
    held_txn = False
    try:
        conn.execute("BEGIN DEFERRED")
        # Set immediately after BEGIN so the release always fires, even if the
        # read statement below raises: BEGIN opened a transaction.
        held_txn = True
        conn.execute("SELECT count(*) FROM sqlite_master")
        return held_txn, "held", None
    except Exception as e:
        print(
            f"[engram snapshot] read-mark FAILED ({fn_name}): {e}"
            " \u2014 capture will run without a consistent WAL view",
            file=sys.stderr,
        )
        return held_txn, "failed", str(e)


def _release_read_mark(
    conn: sqlite3.Connection, held_txn: bool, fn_name: str
) -> Optional[str]:
    """Release the read-mark taken by ``_acquire_read_mark`` (#3222).

    No-op (returns None) when ``held_txn`` is False. Otherwise COMMIT; if that raises,
    print one stderr line naming ``fn_name``, attempt a ROLLBACK, and return the error
    text (with the ROLLBACK failure appended if that also fails). Never raises.
    """
    if not held_txn:
        return None
    try:
        conn.execute("COMMIT")
        return None
    except Exception as e:
        release_error = str(e)
        print(
            f"[engram snapshot] read-mark release COMMIT FAILED ({fn_name}): {e}",
            file=sys.stderr,
        )
        try:
            conn.execute("ROLLBACK")
        except Exception as e2:
            release_error += f"; ROLLBACK also failed: {e2}"
        return release_error


def _commit_snapshot_async(
    conn: sqlite3.Connection,
    message: str,
    mode: str,
    skip_checkpoint: bool,
    _refusal_out: Optional[dict] = None,
    turn: "int | None" = None,
    commit_later: "list | None" = None,
) -> Optional[dict]:
    """#1673 async path. Returns the result dict on success, or None to signal the
    caller to fall back to the synchronous path (git unavailable / worker cannot
    run / the sync binary capture failed — never silently drop a turn's durability).

    SYNC work here (the durability boundary, before returning):
      1. #786 WAL read-mark on conn.
      2. Per-turn fsync'd immutable binary snapshot (R1/R2), keyed (turn, seq).
      3. Release read-mark; WAL RESTART checkpoint (unchanged skip rules).
      4. Daily coarse binary ladder (_write_binary_backup), unchanged.
    COMMIT PHASE (run here, or by the caller when ``commit_later`` is a list; see ``_commit_snapshot``):
      5. Durably enqueue + fsync the async commit job; ``enqueued_turn``, ``enqueued_seq`` and
         ``snapshot_lag`` are filled then.
    The worker then regenerates knowledge.sql + graph_snapshot.md from the captured
    immutable snapshot and commits/pushes them (R5: it never touches the live WAL).

    #3222: when this returns None (fallback to sync), its own read-mark outcome
    (read_mark_error / read_mark_release_error) appears only on stderr; the caller
    sees the sync path's ``read_mark``.

    B-2 (#5063): behind ``engramd.commit_snapshot_reads_via_owner`` step 2 asks the owner for the snapshot and
    step 4 copies it for the ladder (see ``_commit_snapshot_flag_on``). An owner that REFUSES returns None and,
    when the caller passed ``_refusal_out``, leaves ``{"refusal": (label, detail)}`` in it; the live store is not
    opened. The result dict carries ``snapshot_path``.
    """
    global _git_available

    # The worker's job is a git commit; without git it can't make progress, so let
    # the sync path (which reports git-unavailable) handle that case.
    if not _git_available:
        _init_git()
    if not _git_available:
        return None

    try:
        import engram_snapshot_worker as _sw
        _sw.start_worker()  # idempotent: seeds seq, clears stale lock, replays, starts thread
    except Exception as e:
        print(f"[engram] snapshot worker unavailable, using sync commit: {e}", file=sys.stderr)
        return None

    if turn is None:
        turn = _get_current_turn()

    # 1. #786 read-mark on conn — a real-page read forces a genuine WAL read mark so
    #    the capture sees a consistent committed view (identical discipline to the
    #    sync dump). The capture itself backs up from a fresh read-only connection,
    #    never from conn (#3232: conn.backup() hangs forever if conn holds an
    #    uncommitted write), so conn's transaction state cannot block it. Guard: don't
    #    BEGIN if conn already has an open transaction.
    #    #3222: a failure here is NOT silent. The capture still runs (durability
    #    wins) but the result dict carries read_mark="failed" + read_mark_error and
    #    stderr gets one line. "inherited" = conn was already in a transaction.
    _held_read_txn, _read_mark, _read_mark_error = _acquire_read_mark(
        conn, "_commit_snapshot_async"
    )

    # 2. Per-turn durable binary snapshot (R1/R2) under the read-mark.
    #    3a. Release the read-mark before the RESTART checkpoint (RESTART needs all
    #    WAL readers gone). try/finally so an exception from next_seq() /
    #    write_durable_snapshot() cannot strand the read transaction; an exception
    #    from write_durable_snapshot() still propagates unchanged.
    #    #4970: next_seq() can raise (queue lock file refused, last-seq unwritable).
    #    That alone must not fail the checkpoint: log it and return None so the caller
    #    takes the sync commit (which never touches the queue or the seq handout).
    seq = None
    capture = None
    _snapshot_path = "direct (flag off)"
    _refusal_detail = None
    try:
        try:
            seq = _sw.next_seq()
        except Exception as e:
            print(
                f"[engram snapshot] CRITICAL: next_seq failed ({type(e).__name__}: {e})"
                " \u2014 async snapshot skipped, using sync commit",
                file=sys.stderr,
            )
        if seq is not None:
            capture, _snapshot_path, _refusal_detail = _capture_async_snapshot(conn, turn, seq, _sw)
    finally:
        _read_mark_release_error = _release_read_mark(
            conn, _held_read_txn, "_commit_snapshot_async"
        )

    # next_seq() failed (logged above): fall back to sync, durability preserved.
    if seq is None:
        return None

    # B-2: the owner refused. Not a capture failure the sync path could repair by reading the live store:
    # hand the refusal to the caller, who reports it through the sync path.
    if capture is None:
        if _refusal_out is not None:
            _refusal_out["refusal"] = (_snapshot_path, _refusal_detail)
        return None

    # If the sync capture failed, we have NOT secured this turn — fall back to sync
    # so durability is not silently dropped.
    if capture.get("error"):
        if _refusal_out is not None:
            _refusal_out["capture_error"] = f"per-turn snapshot failed: {capture['error']}"
        return None

    # 3b. WAL RESTART checkpoint (same skip rules; no sync dump ⇒ no _dump_error gate).
    # The marker is read again here: it may have appeared during the capture (#2652).
    wal_warning = None
    if not skip_checkpoint and _degraded_marker_present():
        wal_warning = "wal_checkpoint skipped: the store is marked degraded"
    elif not skip_checkpoint:
        try:
            conn.execute("PRAGMA wal_checkpoint(RESTART)")
        except Exception as e:
            wal_warning = f"wal_checkpoint failed: {e}"

    # 4. Daily coarse binary ladder (best-effort, unchanged) — retained alongside the
    #    per-turn snapshots for the coarse 7-day restore window.
    #    B-2: on the owner path the ladder file is a copy of THIS checkpoint's snapshot (no second owner call).
    if _snapshot_path == "owner":
        _db_backup_result = _write_binary_backup(
            str(DB_PATH), DATA_DIR / "db-backup", src_snapshot=Path(capture["path"]))
    else:
        _db_backup_result = _write_binary_backup(str(DB_PATH), DATA_DIR / "db-backup")

    result = {
        "async": True,
        # git_committed is intentionally None here: the commit is pending in the
        # worker. The only programmatic reader of git_committed is the walguard
        # emergency path, which always takes the sync branch.
        "git_committed": None,
        "binary_backup": capture,
        "db_backup": _db_backup_result,
        "read_mark": _read_mark,
        "snapshot_path": _snapshot_path,
    }
    if _read_mark_error is not None:
        result["read_mark_error"] = _read_mark_error
    if _read_mark_release_error is not None:
        result["read_mark_release_error"] = _read_mark_release_error
    if wal_warning:
        result["wal_warning"] = wal_warning

    def _queue() -> dict:
        # 5. Durably enqueue the async commit job (fsync'd inside enqueue_job), only after that fsync does
        #    this return.
        _sw.enqueue_job(turn, seq, message, mode, captured_at=capture.get("captured_at"))
        result.update(enqueued_turn=turn, enqueued_seq=seq, snapshot_lag=_sw.compute_snapshot_lag())
        return result

    if commit_later is None:
        return _queue()
    commit_later.append(_queue)
    return result


def _commit_snapshot_sync(
    conn: sqlite3.Connection,
    message: str,
    mode: str,
    skip_checkpoint: bool = False,
    _owner_refusal: "Optional[tuple]" = None,
    commit_later: "list | None" = None,
) -> dict:
    """Synchronous snapshot + git commit (the pre-#1673 path, kept as the emergency
    and fallback carrier). Generate the markdown snapshot, write it, and commit ~/.engram/.git ($ENGRAM_HOME).

    This is the durable version-controlled record of the graph state. It is the
    safety net for schema migrations and other invasive operations: if anything
    breaks, the previous commit is the rollback point.

    Best-effort: any failure (git not installed, dirty state, etc.) returns a
    status dict but never raises. The checkpoint should still succeed even if
    git versioning is unavailable.

    Files committed (specific list, never `git add .`):
      - graph_snapshot.md  — human-readable diff target
      - knowledge.sql       — full SQL text dump (restorable via `sqlite3 new.db < knowledge.sql`)
      - session_log.md      — chronological session audit trail
      - config.json         — trust pool / confidence configuration
      - warm-briefing.md    — identity continuity artifact (critical for post-compaction)
      - diary/*             — private reflections (excludes .key and __pycache__)

    The binary knowledge.db is NOT committed (excluded via .gitignore).
    Instead, the SQL text dump provides identical data in a format that
    produces tiny git diffs (linear storage growth vs quadratic for binary).
    Restore: `sqlite3 ~/.engram/knowledge.db < knowledge.sql` ($ENGRAM_HOME)

    Ordering (#786 fix): dump_stripped runs BEFORE the WAL checkpoint.
    Connection.backup() (used inside dump_stripped) reads the live
    main-file+WAL merged state — the dump already captures all committed
    writes without a prior checkpoint.  The RESTART checkpoint runs AFTER
    the dump so the WAL is checkpointed and its write-position reset for the
    next nap cycle.

    Additionally, conn holds an active WAL read transaction across the dump
    (#786 Option B): this prevents the temporary ``src`` connection opened
    inside dump_stripped from ever being seen as the last WAL reader, which
    would let SQLite unlink the -shm file while the server still has it
    mmap'd.  The read mark is released before the RESTART checkpoint
    (RESTART needs all readers gone to reset the WAL write-position).

    If dump_stripped raises, the checkpoint does NOT run for that nap.
    This is intentional: a failed backup skipping the WAL checkpoint is
    conservative — the WAL carries to the next nap, where the backup will
    be retried.

    skip_checkpoint=True or a degraded marker present: checkpoint is
    omitted entirely (the #786 degraded-state override is unchanged).

    B-2 (#5063): behind ``engramd.commit_snapshot_reads_via_owner`` (see ``_commit_snapshot_flag_on``) the dump
    and the daily ladder both read the owner's ONE snapshot, written to a private temp directory that is removed
    afterwards, and the live store is not opened. An owner that is up but failing is a failed dump: one CRITICAL
    stderr line, ``sql_dump_error`` set, knowledge.sql untouched, no ladder file, no RESTART. ``mode ==
    "emergency"`` and a degraded marker stay on the direct path. ``_owner_refusal`` is the async path's refusal
    handed over by ``_commit_snapshot`` (reported here without a second request). Every result dict that
    reaches the dump carries ``snapshot_path``.

    Capture (snapshot markdown, dump, split, daily copy, WAL checkpoint) runs here. The commit phase,
    ``_commit_dump_files``, runs here too unless ``commit_later`` is a list (see ``_commit_snapshot``).

    Args:
        conn: Live database connection.
        message: Commit message body.
        mode: Commit mode tag (e.g. "nap", "sleep", "emergency").
        skip_checkpoint: When True, omit the PRAGMA wal_checkpoint(RESTART)
            step.  Forced True when a degraded marker is present (regardless of
            caller), to prevent checkpointing under a split-brain WAL-index.
    """
    global _git_available

    # ── Degraded-marker override (#786) ────────────────────────────────────
    # If a degraded marker is present, force skip_checkpoint=True regardless of
    # caller.  Checkpointing under a displaced WAL-index is the corruption vector
    # (#786); the SQL dump reads through the coherent connection and is safe.
    if not skip_checkpoint:
        try:
            import engram_walguard as _wg
            if _wg.read_degraded_marker(DATA_DIR) is not None:
                skip_checkpoint = True
        except Exception:
            pass  # failure to read marker → conservative: proceed with caller's value

    # Lazy init in case startup didn't initialize git (e.g. older deployments)
    if not _git_available:
        _init_git()
    if not _git_available:
        return {"git_committed": False, "reason": "git unavailable"}

    # 1. Write the snapshot
    try:
        snapshot = _generate_snapshot(conn)
        SNAPSHOT_PATH.write_text(snapshot, encoding="utf-8")
    except Exception as e:
        return {"git_committed": False, "reason": f"snapshot write failed: {e}"}

    # 2. Generate embedding-stripped SQL text dump (the SQL-dump-replaces-binary derivation).
    #     Embeddings (~384-float blobs, ~37 MB) are regenerable from claim text and must
    #     NOT be included — they churn on every nap and defeat delta compression, growing
    #     .git to GBs (verified 2026-06-02: 79.7 MB → 42.6 MB stripped, lossless rebuild).
    #     Method: engram_backup.dump_stripped (pure-Python, no sqlite3 CLI).
    #
    #     Ordering (#786 fix — Option A): dump runs BEFORE wal_checkpoint(RESTART).
    #     Connection.backup() reads the live main-file+WAL merged view — no prior
    #     checkpoint is needed for backup correctness.  The RESTART runs AFTER so
    #     the WAL is compacted without racing the dump's secondary connection.
    #
    #     Option B — WAL read-mark held across the dump: acquire a WAL read
    #     transaction on conn before calling dump_stripped so that conn is always
    #     a WAL reader while the temporary ``src`` connection inside dump_stripped
    #     is open.  This prevents SQLite from treating ``src`` as the last WAL
    #     reader when src.close() fires — which would let it unlink the -shm file
    #     while the server still has it mmap'd → "database disk image is malformed"
    #     (the Ariadne 06-03 + Luria 06-17 incident, #786).
    #
    #     The read mark must be released before RESTART: a RESTART checkpoint
    #     needs all active WAL readers gone to compact the log.  Read mark is
    #     held only for the duration of dump_stripped, then released.
    #
    #     Restore path: `sqlite3 ~/.engram/knowledge.db < knowledge.sql` ($ENGRAM_HOME)
    #     After restore: run `python tools/engram-regenerate-embeddings.py` to rebuild
    #     semantic search (embedding column is NULL in the dump, NULL in the restored DB).
    sql_dump_path = DATA_DIR / "knowledge.sql"
    _dump_stats = None
    _dump_error = None

    # Option B: acquire a WAL read mark on conn before dump so conn is always a
    # WAL reader while dump_stripped's temporary src connection is live.  A
    # deferred BEGIN alone is not enough — SQLite only assigns a read mark when
    # a statement reads a real database page.  `SELECT 1` is a constant-value
    # expression that never touches any page, so it acquires NO read mark and a
    # concurrent `wal_checkpoint(RESTART)` from another connection will not see
    # this connection as a reader (verified empirically: RESTART returns busy=0
    # with SELECT 1 vs busy=1 with a real-page read such as sqlite_master).
    # We use `SELECT count(*) FROM sqlite_master`: sqlite_master is page 1,
    # always present, always readable, and forces a genuine WAL read mark.
    # Guard: don't issue BEGIN if conn already has an open transaction
    # (sqlite3 default isolation_level is non-autocommit — implicit BEGIN fires
    # on first DML, so in_transaction is True after any uncommitted write).
    # #3222: a failure here is NOT silent. The dump still runs (durability wins)
    # but every returned dict carries read_mark="failed" + read_mark_error and
    # stderr gets one line.  "inherited" = conn was already in a transaction.
    _read_mark_release_error = None
    _held_read_txn, _read_mark, _read_mark_error = _acquire_read_mark(
        conn, "_commit_snapshot_sync"
    )

    _snapshot_path = "direct (flag off)"
    _flag_was_on = False
    _dump_src = str(DB_PATH)
    _dump_at = None
    _owner_snap_dir = None
    _owner_refused_detail = None
    try:
        import engram_backup  # local import: server.py's dir is on sys.path; dodges import-order
        if _owner_refusal is not None:
            _snapshot_path, _owner_refused_detail = _owner_refusal
        elif (_flag_was_on := _commit_snapshot_flag_on()):
            if mode == "emergency":
                _snapshot_path = "direct (emergency)"
            else:
                try:
                    import engram_walguard as _wg_d
                    _degraded_now = _wg_d.read_degraded_marker(DATA_DIR) is not None
                except Exception:
                    _degraded_now = False  # can't read marker: as _commit_snapshot, treat as not degraded
                if _degraded_now:
                    _snapshot_path = "direct (degraded)"
                else:
                    import tempfile as _tempfile
                    _dump_at = _commit_capture_time()
                    try:
                        (DATA_DIR / "db-backup").mkdir(parents=True, exist_ok=True)
                        _owner_snap_dir = Path(_tempfile.mkdtemp(prefix=".engram-ckpt-owner-", dir=str(DATA_DIR / "db-backup")))
                    except OSError as e:
                        _snapshot_path, _owner_refused_detail = (
                            "refused (temp_dir)", f"cannot create the private temp directory: {e}")
                    else:
                        _snapshot_path, _owner_refused_detail = _ask_owner_for_snapshot(_owner_snap_dir / "knowledge.snap.db")
                        if _snapshot_path == "owner":
                            _dump_src = str(_owner_snap_dir / "knowledge.snap.db")
                        else:
                            _dump_at = None
                            if _snapshot_path == "direct (owner down)":
                                import shutil as _shutil
                                _shutil.rmtree(_owner_snap_dir, ignore_errors=True)
                                _owner_snap_dir = None
        if _snapshot_path.startswith("refused ("):
            # An owner that is up but failing is NEVER answered by opening the live store: report it like a
            # failed dump (loud, no knowledge.sql rewrite, no ladder file, RESTART skipped by the gate below).
            import sys as _sys
            print(f"[engram snapshot] CRITICAL: owner snapshot {_snapshot_path}: {_owner_refused_detail} "
                  "\u2014 knowledge.sql and the daily ladder not written this checkpoint", file=_sys.stderr)
            _dump_error = f"owner snapshot {_snapshot_path}"
        elif _dump_at is not None and _snapshot_path == "owner":
            _dump_stats = engram_backup.dump_stripped(_dump_src, str(sql_dump_path), dumped_at=_dump_at)
        else:
            _dump_stats = engram_backup.dump_stripped(_dump_src, str(sql_dump_path))
    except Exception as e:
        # LOUD, not silent: the class-5 failure this PR exists to prevent is a
        # backup that fails without anyone noticing. Record + log; do NOT `pass`,
        # do NOT abort the rest of the snapshot commit.
        import sys as _sys
        print(f"[engram backup] CRITICAL: knowledge.sql dump FAILED: {e}", file=_sys.stderr)
        _dump_error = str(e)
        if _flag_was_on and _snapshot_path == "direct (flag off)":
            # B-2 review r1: the flag is ON and an error that is not the owner's answer got here before any label was
            # set. It is a refusal: the ladder below must not fall to the direct open of the live store.
            _snapshot_path = f"refused ({type(e).__name__})"
    finally:
        # Release the WAL read mark before the RESTART checkpoint below.
        # RESTART needs all WAL readers gone; holding the mark past this point
        # would silently downgrade RESTART to a partial checkpoint.
        _read_mark_release_error = _release_read_mark(
            conn, _held_read_txn, "_commit_snapshot_sync"
        )

    # 2b. Binary backup: timestamped hot-copy of knowledge.db for fast point-in-time
    #     restore without re-running the full pipeline.  Best-effort (#1142): never
    #     raises, never blocks the nap.  7-day rotating window; one file per day.
    #     Note: db-backup/ should be in ~/.engram/.gitignore ($ENGRAM_HOME) — binary files, not
    #     line-diff friendly.  The .gitignore lives at runtime, not in the source tree.
    #     B-2: on the owner path the ladder file is a copy of THIS checkpoint's snapshot (no second owner call,
    #     no live open) once the dump of that copy has succeeded; a refused snapshot writes no ladder file; the
    #     private temp directory goes either way.
    try:
        if _snapshot_path == "owner" and _dump_error is None:
            _db_backup_result = _write_binary_backup(
                str(DB_PATH), DATA_DIR / "db-backup", src_snapshot=Path(_dump_src))
        elif _snapshot_path == "owner":
            # The dump of the owner's copy failed, so the copy is not known to be usable; a ladder file made
            # from it would also be the file the same-day skip then protects for the rest of the day.
            _db_backup_result = {"skipped": "owner snapshot not usable: the dump of it failed"}
        elif _snapshot_path.startswith("refused ("):
            _db_backup_result = {"skipped": "owner snapshot refused"}
        else:
            _db_backup_result = _write_binary_backup(str(DB_PATH), DATA_DIR / "db-backup")
    finally:
        if _owner_snap_dir is not None:
            import shutil as _shutil_c
            _shutil_c.rmtree(_owner_snap_dir, ignore_errors=True)

    # 3 (was 2). Flush WAL into the main db file so the next nap starts clean.
    # Runs AFTER dump_stripped — see ordering note above (#786 Option A).
    # Skipped entirely when skip_checkpoint=True (degraded-marker override or
    # caller request).  If dump_stripped raised, _dump_error is set and the
    # checkpoint is still skipped (the ``try/finally`` above always runs COMMIT
    # before we reach here, but _dump_error being set signals the failed backup;
    # conservative choice: skip WAL compaction on a failed nap backup).
    wal_warning = None
    if not skip_checkpoint and _degraded_marker_present():
        # Read again: the marker may have appeared during the dump (#2652).
        wal_warning = "wal_checkpoint skipped: the store is marked degraded"
    elif not skip_checkpoint and _dump_error is None:
        try:
            conn.execute("PRAGMA wal_checkpoint(RESTART)")
        except Exception as e:
            # Non-fatal — continue, but record it
            wal_warning = f"wal_checkpoint failed: {e}"
    elif not skip_checkpoint and _dump_error is not None:
        # dump failed → skip checkpoint conservatively; WAL carries to next nap.
        wal_warning = f"wal_checkpoint skipped: dump failed ({_dump_error[:120]})"

    # Collect dump fields once so every subsequent return path carries them.
    # The agent-visible response must surface sql_dump_error on ALL exit paths,
    # not only the success path — otherwise a backup failure is visible on stderr
    # but invisible to the agent reading the nap/sleep response (the class-5
    # silent-failure mode this PR eliminates).
    # Keys: sql_dump (stats from dump_stripped), sql_dump_error (if dump failed),
    #       db_backup (result from _write_binary_backup — path/bytes/pruned or skipped/error).
    _dump_fields: dict = {}
    if _dump_stats is not None:
        _dump_fields["sql_dump"] = _dump_stats
    if _dump_error is not None:
        _dump_fields["sql_dump_error"] = _dump_error
    _dump_fields["db_backup"] = _db_backup_result
    # B-2 (#5063): which path took the checkpoint's snapshot, on every return path after this point.
    _dump_fields["snapshot_path"] = _snapshot_path
    # #3222: read-mark outcome rides on every return path after this point.
    _dump_fields["read_mark"] = _read_mark
    if _read_mark_error is not None:
        _dump_fields["read_mark_error"] = _read_mark_error
    if _read_mark_release_error is not None:
        _dump_fields["read_mark_release_error"] = _read_mark_release_error

    # 2d. A dump that differs from the committed one by its marker line only is NOT a change (#4647): keep the
    #     committed file (old marker; its content is still true from that time on) so the status check below
    #     skips it as it did before the marker existed.
    if _dump_stats is not None and _dump_error is None:
        import engram_backup as _eb
        _eb.keep_committed_dump_if_unchanged(_git, sql_dump_path)
        # 2e. Git tracks the dump as statement-aligned parts (#5017); the local knowledge.sql stays one file. A split
        #     failure is a dump failure: loud (stderr + sql_dump_error), and nothing of the dump is staged below, so
        #     the old parts stay exactly as they were.
        try:
            import engram_snapshot_worker as _sw0
            _sw0.split_knowledge_dump(sql_dump_path, DATA_DIR / "knowledge.sql.d")
        except Exception as e:
            import sys as _sys
            print(f"[engram backup] CRITICAL: knowledge.sql split FAILED: {type(e).__name__}: {e}", file=_sys.stderr)
            _dump_error = f"{type(e).__name__}: {e}"
            _dump_fields["sql_dump_error"] = _dump_error

    dump_ok = _dump_stats is not None and _dump_error is None
    if commit_later is None:
        return _commit_dump_files(message, mode, _dump_fields, dump_ok, wal_warning)

    result = {"git_committed": None, **_dump_fields}
    if wal_warning:
        result["wal_warning"] = wal_warning

    def _commit() -> dict:
        result.update(_commit_dump_files(message, mode, _dump_fields, dump_ok, wal_warning))
        return result

    commit_later.append(_commit)
    return result


def _commit_dump_files(
    message: str, mode: str, _dump_fields: dict, dump_ok: bool, wal_warning: "str | None"
) -> dict:
    """The sync path's commit phase: stage the explicit file set, commit, push. ``dump_ok``: this run's dump
    and split both succeeded. Returns the snapshot's result dict, ``_dump_fields`` included."""
    # 3. Stage explicit files only (never `git add .` — would pull in backups,
    #    daemon sockets, etc.)
    files_to_stage = []
    for fname in ("graph_snapshot.md", "session_log.md", "config.json", "warm-briefing.md"):
        if (DATA_DIR / fname).exists():
            files_to_stage.append(fname)
    # The dump is staged as its parts (stage_split_dump, below), never as the single knowledge.sql (#5017). Only
    # when this run's dump AND split both succeeded: after a failure the old parts stay as committed.
    _split_ready = dump_ok and (DATA_DIR / "knowledge.sql.d").is_dir()
    # Stage diary directory contents (identity-critical, added 2026-04-14)
    diary_dir = DATA_DIR / "diary"
    if diary_dir.is_dir():
        for f in diary_dir.iterdir():
            if f.is_file() and f.name != ".key" and "__pycache__" not in str(f):
                files_to_stage.append(f"diary/{f.name}")

    # Dead branch under normal operation — step above always writes graph_snapshot.md.
    # Can only fire if snapshot generation itself failed (class-5 signal).
    if not files_to_stage and not _split_ready:
        return {"git_committed": False, "reason": "no tracked files exist", **_dump_fields}

    # Filter out gitignored paths before staging (#731).
    # `git check-ignore -- <paths>` stdout lists the ignored ones.
    # Returncode: 0 = at least one ignored (stdout lists them), 1 = none ignored, >1 = error.
    # On error, keep all files (best-effort — don't let the guard itself break the backup).
    skipped_ignored: list[str] = []
    # The split dump directory is checked like any other candidate (#5017): an ignored one is skipped, not staged.
    _ci_paths = files_to_stage + (["knowledge.sql.d"] if _split_ready else [])
    ci_result = _git("check-ignore", "--", *_ci_paths) if _ci_paths else None
    if ci_result is not None and ci_result.returncode == 0:
        # At least one path is ignored; subtract the listed ones.
        ignored_set = {p.strip() for p in ci_result.stdout.splitlines() if p.strip()}
        skipped_ignored = [p for p in _ci_paths if p in ignored_set]
        files_to_stage = [p for p in files_to_stage if p not in ignored_set]
        if "knowledge.sql.d" in ignored_set:
            _split_ready = False
    # returncode == 1 → none ignored, keep all; returncode > 1 → git error, keep all (best-effort)

    if skipped_ignored:
        _dump_fields["skipped_ignored"] = skipped_ignored

    if not files_to_stage and not _split_ready:
        # All candidate files were filtered out by check-ignore, not absent from disk.
        return {"git_committed": False, "reason": "all stageable files are gitignored", **_dump_fields}

    _layout_sha = None
    if _split_ready:
        # The split transition is two commits (#5039): while HEAD still tracks the single knowledge.sql, a layout-only
        # commit cut from the COMMITTED dump comes first (the same helper the snapshot worker uses); the commit below
        # then carries this run's content. A failure is reported and leaves the single layout tracked: never a
        # one-commit transition in its place.
        import engram_snapshot_worker as _sw
        _layout = _sw.make_layout_commit(_git, DATA_DIR)
        if not _layout["ok"]:
            return {"git_committed": False, "reason": f"layout commit failed: {_layout['reason']}", **_dump_fields}
        _layout_sha = _layout["sha"] if _layout["made"] else None
        # One `git add -A` for the files and the split dump's parts (#5017), plus the one-time untracking of the
        # single knowledge.sql.
        _staged = _sw.stage_split_dump(_git, DATA_DIR, files_to_stage)
        if not _staged["ok"]:
            return {"git_committed": False, "reason": _staged["reason"], **_dump_fields,
                    **({"layout_commit_sha": _layout_sha} if _layout_sha else {})}
        files_to_stage = files_to_stage + ["knowledge.sql.d"]
    else:
        add_result = _git("add", "--", *files_to_stage)
        if add_result.returncode != 0:
            return {
                "git_committed": False,
                "reason": f"git add failed: {add_result.stderr.strip()}",
                **_dump_fields,
            }

    # 4. Check if there's actually anything to commit (skip empty commits)
    status_result = _git("status", "--porcelain")
    if status_result.returncode == 0 and not status_result.stdout.strip() and _layout_sha:
        # The fresh dump equals the committed one (#5039): the layout commit IS this run's commit. It is reported
        # and pushed as a commit, not skipped as "no changes".
        import engram_backup as _eb_layout
        _push = _push_head_ensuring_upstream()
        return {
            "git_committed": True,
            "commit_sha": _layout_sha,
            "layout_commit_sha": _layout_sha,
            "files_committed": files_to_stage,
            "commit_message": _eb_layout.LAYOUT_COMMIT_SUBJECT,
            "remote_push": _remote_push_text(_push),
            **_dump_fields,
            **({"wal_warning": wal_warning} if wal_warning else {}),
        }
    if status_result.returncode == 0 and not status_result.stdout.strip():
        # Get current HEAD so the caller knows the latest restore point
        sha_result = _git("rev-parse", "HEAD")
        head_sha = sha_result.stdout.strip() if sha_result.returncode == 0 else None
        return {
            "git_committed": False,
            "reason": "no changes since last commit",
            "head_sha": head_sha,
            **_dump_fields,
        }

    # 5. Commit
    commit_msg = f"[{mode}] {message}".strip()
    if len(commit_msg) > 500:
        commit_msg = commit_msg[:497] + "..."
    commit_result = _git("commit", "-m", commit_msg)
    if commit_result.returncode != 0:
        return {
            "git_committed": False,
            "reason": f"git commit failed: {commit_result.stderr.strip()}",
            **_dump_fields,
            **({"layout_commit_sha": _layout_sha} if _layout_sha else {}),
        }

    # 6. Capture the new commit SHA
    sha_result = _git("rev-parse", "HEAD")
    sha = sha_result.stdout.strip() if sha_result.returncode == 0 else "unknown"

    result = {
        "git_committed": True,
        "commit_sha": sha,
        "files_committed": files_to_stage,
        "commit_message": commit_msg,
        **_dump_fields,
    }
    if _layout_sha:
        result["layout_commit_sha"] = _layout_sha
    if wal_warning:
        result["wal_warning"] = wal_warning

    # 7. Auto-push to remote (best-effort, never blocks checkpoint)
    # Use HEAD so the push targets the current branch, not hardcoded "master" (#737).
    # Also wires up the upstream tracking ref on the first successful push if it's
    # missing, so `git status -sb` can report backlog instead of staying silent (#2046).
    push_result = _push_head_ensuring_upstream()
    result["remote_push"] = _remote_push_text(push_result)

    return result


_REMOVABLE_EDGE_RELATIONS = frozenset(
    r for r, c in EDGE_CLASSIFICATIONS.items() if c["removable"]
)


ERROR_INCIDENTS_PATH = str(DATA_DIR / "error_incidents.json")
CORNERSTONE_ANCHORS_PATH = str(DATA_DIR / "cornerstone_anchors.json")
PRINCIPLE_TRIGGERS_PATH = str(DATA_DIR / "principle_triggers.json")


# ---------------------------------------------------------------------------
# #872 wave-3 promotions — helpers moved to core so family modules can use them
# without importing server.py (which would violate the acyclic constraint).
# ---------------------------------------------------------------------------

# Keys stripped recursively from all @mcp.tool response dicts.
# Strips globally: embedding, parsed_metadata, confidence_history.
# Does NOT strip match_type or similarity globally — those are raw search-pipeline
# signals meaningful in engram_query(return_debug=True); stripped only from
# similar_existing sub-blocks via _strip_similar_block() at write-tool sites.
_AGENT_STRIP_KEYS: frozenset = frozenset({
    "embedding",
    "parsed_metadata",
    "confidence_history",
})


def _strip_agent_facing(obj: object) -> object:
    """Recursively remove opaque-to-agent-reasoning keys from dicts/lists.

    Applied at every @mcp.tool return boundary (post-DB-fetch, pre-json.dumps)
    to remove fields that bloat context without providing semantic value to the
    agent. The source data in the DB is never touched — only the response copy.
    """
    if isinstance(obj, dict):
        return {
            k: _strip_agent_facing(v)
            for k, v in obj.items()
            if k not in _AGENT_STRIP_KEYS
        }
    if isinstance(obj, list):
        return [_strip_agent_facing(item) for item in obj]
    return obj


def _count_live_exemplars(conn: sqlite3.Connection, target_id: str, target_type: str,
                          live_only: bool = True) -> int:
    """Count live exemplars supporting a cornerstone or lesson.

    Live = source/target node with is_current=1.

    For lessons (target_type='lesson'):
        - Count incoming `exemplifies` edges where source.is_current=1.

    For cornerstones (target_type='cornerstone'):
        - Count incoming `exemplifies` edges where source.is_current=1, PLUS
        - Count outgoing `supported_by` edges where target.is_current=1
          (the pre-PR-#431 cornerstone exemplar wiring pattern, kept by
          Lei's 2026-05-28 design call: coexisting schemas, both counted).

    ``live_only=False`` (#3782) counts the SAME edges without the currency
    filter: how many support edges the node has EVER had (to a node that still
    exists), so "support was lost" can be told from "never had any". One
    function parametrized, not two, so the relation set cannot drift between
    the live count and the ever count.
    """
    currency = "AND n.is_current = 1" if live_only else ""
    exemplifies_live = conn.execute(
        f"""SELECT COUNT(*) AS c
           FROM edges e
           JOIN nodes n ON n.id = e.source_id
           WHERE e.target_id = ?
             AND e.relation = 'exemplifies'
             {currency}""",
        (target_id,),
    ).fetchone()["c"]

    if target_type != "cornerstone":
        return exemplifies_live

    supported_by_live = conn.execute(
        f"""SELECT COUNT(*) AS c
           FROM edges e
           JOIN nodes n ON n.id = e.target_id
           WHERE e.source_id = ?
             AND e.relation = 'supported_by'
             {currency}""",
        (target_id,),
    ).fetchone()["c"]

    return exemplifies_live + supported_by_live


def _apply_support_state(conn: sqlite3.Connection, node_id: str, node_type: str,
                         metadata_raw, live_count: int, *, trigger: str, tool: str,
                         warnings_out: "list | None" = None,
                         flagged: "bool | None" = None,
                         details_extra: "dict | None" = None) -> "str | None":
    """The ONE rule that writes `metadata.support_lost` (#3782).

    Given a current cornerstone/lesson's live-support count:
      - live_count == 0 and not flagged -> mark: set the flag, log
        'support_lost'; returns "marked".
      - live_count > 0 and flagged -> clear the flag, log
        'support_lost_cleared'; returns "cleared".
      - otherwise nothing is written; returns None.
      - the write is guarded (#4178, `_write_support_metadata`): if the row
        changed since the caller read `metadata_raw`, nothing is written or
        logged and "changed_concurrently" is returned (callers treat it as
        neither marked nor cleared).

    Whether a never-supported node should be marked is the CALLER's call (the
    detector only runs on a node that had an edge; reflect checks the ever
    count). The caller commits.

    ``flagged`` defaults to the parsed metadata's `support_lost`; reflect
    passes its SQL-text pre-filter verdict so a non-object blob that merely
    CONTAINS the marker text is still discharged as before (#3413).
    ``trigger`` lands in the edit row; ``details_extra`` adds keys to it.
    ``warnings_out`` collects the #3413 replaced-blob warning text.
    """
    if flagged is None:
        flagged = bool(_metadata_dict(metadata_raw).get("support_lost"))
    details = dict(details_extra or {})
    details["trigger"] = trigger
    if live_count == 0 and not flagged:
        meta, replaced = _metadata_dict_for_write(metadata_raw, node_id, tool)
        if replaced and warnings_out is not None:
            warnings_out.append(replaced)
        meta["support_lost"] = True
        if not _write_support_metadata(conn, node_id, meta, metadata_raw):
            return "changed_concurrently"
        _log_edit(conn, "support_lost", node_id, node_type, details)
        return "marked"
    if live_count > 0 and flagged:
        meta, replaced = _metadata_dict_for_write(metadata_raw, node_id, tool)
        if replaced and warnings_out is not None:
            warnings_out.append(replaced)
        meta.pop("support_lost", None)
        if not _write_support_metadata(conn, node_id, meta, metadata_raw):
            return "changed_concurrently"
        _log_edit(conn, "support_lost_cleared", node_id, node_type, details)
        return "cleared"
    return None


def _write_support_metadata(conn: sqlite3.Connection, node_id: str, meta: dict,
                            metadata_raw) -> bool:
    """The guarded metadata write of `_apply_support_state` (#4178).

    ``metadata_raw`` is the RAW column value the caller read for this node;
    ``metadata IS ?`` binds it as read (NOT a re-serialized dict), so a node
    whose stored JSON is spelled differently from `json.dumps` still matches
    and only a real change since the read does not. ``is_current = 1`` is the
    state both callers filter on (retract/supersede checks it; reflect selects
    on it). Returns False, writing nothing, when the row no longer matches.
    The helper cannot roll back (its caller owns the transaction and a loop of
    other rows), so it reports instead: "changed_concurrently" is the outcome
    the callers already treat as neither marked nor cleared, and one line goes
    to stderr (stdout is the MCP channel). The state-based recompute in
    engram_reflect re-evaluates the node on its next run."""
    cur = conn.execute(
        "UPDATE nodes SET metadata = ? "
        "WHERE id = ? AND is_current = 1 AND metadata IS ?",
        (json.dumps(meta), node_id, metadata_raw),
    )
    if cur.rowcount == 1:
        return True
    print(f"engram: node {node_id} changed while its support_lost state was "
          f"being updated; skipped, not overwritten (#4178)", file=sys.stderr)
    return False


def _current_successor(conn, node_id: str) -> "str | None":
    """Walk the superseded_by chain from node_id to the current successor.

    Returns the first is_current=1 node reached, or None when the chain
    ends without one (retracted nodes have no successor; a chain may also
    terminate on a non-current node). Cycle-guarded — a malformed chain
    returns None rather than looping.

    Promoted from engram_revision (#919/#1005 resolve guard) for shared
    use by the is_current guard family — engram_derive's contradict guard
    (#1010) consumes it too, and family→family imports are off-convention
    (shared helpers live in core).
    """
    seen = {node_id}
    row = conn.execute(
        "SELECT superseded_by FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if not row:
        return None
    nxt = row[0]  # SELECT superseded_by
    while nxt and nxt not in seen:
        seen.add(nxt)
        nrow = conn.execute(
            "SELECT superseded_by, is_current FROM nodes WHERE id = ?",
            (nxt,),
        ).fetchone()
        if not nrow:
            return None
        if nrow[1] == 1:  # SELECT superseded_by, is_current
            return nxt
        nxt = nrow[0]
    return None


# ---------------------------------------------------------------------------
# Reflect-family helpers promoted for engram_lifecycle use.
# ---------------------------------------------------------------------------
# Both are DISPLAY-ONLY bounds applied by _reflect_rs_or_claim below; neither
# validates or rejects anything on write. Public (no leading underscore) so
# tests can import them instead of re-hardcoding the numbers -- same
# convention engram_query.py's LIST_CLAIM_SUMMARY_DISPLAY_CAP /
# LIST_CLAIM_FALLBACK_DISPLAY_CAP already use for _list_impl's analogous pair
# (#2721).

# Display truncation for a populated recall_summary, in engram_reflect's
# output. Deliberately its OWN constant, not an import/alias of
# engram_query.LIST_CLAIM_SUMMARY_DISPLAY_CAP, even though both are 200 today
# -- from PR #2721's round-6 review (the fallback-cap follow-up, #2773):
# "Not LIST_CLAIM_SUMMARY_DISPLAY_CAP -- different module, different tool,
# different consumer. Binding them makes an engram_list triage-display change
# silently alter engram_reflect output." Also NOT the same bound as
# engram_lifecycle._REFLECT_FIELD_MAX (also 200, also on the reflect path --
# the tempting misbinding): that function trims to MAX-1 content chars plus a
# ONE-char ellipsis (exactly 200 out), while this one appends a THREE-char
# "..." past its own 200-char slice (203 out) -- "a bound that produces a
# value three chars past _REFLECT_FIELD_MAX and is then trimmed BY
# _REFLECT_FIELD_MAX cannot BE _REFLECT_FIELD_MAX. They compose; they do not
# coincide." Its equality with LIST_CLAIM_SUMMARY_DISPLAY_CAP is a numeric
# convention, not a dependency -- same relationship #2721 already documented
# between that constant and RECALL_SUMMARY_HARD_CAP.
REFLECT_SUMMARY_DISPLAY_CAP = 200

# Display truncation for the raw `claim` fallback, used only when a row has
# no recall_summary yet. Deliberately NOT named (or valued) the same as
# engram_query.LIST_CLAIM_FALLBACK_DISPLAY_CAP (130) -- #2721's round-6 review
# measured these as genuinely different computations, not two names for one
# bound: "the claim fallbacks differ (160 vs 130), and _reflect_rs_or_claim
# emits rs[:200] + '...' unconditionally past its cap while _list_impl's
# at-cap branch returns the value as-is -- so the two produce different
# lengths on the same input. A shared helper would assert a binding that does
# not exist." Confirmed at #2773 filing: all 11 call sites of this function
# (10 in engram_lifecycle.py, 1 in server.py's forwarder) rely on the 160
# default -- none overrides max_len.
REFLECT_CLAIM_FALLBACK_DISPLAY_CAP = 160


def _reflect_rs_or_claim(
    row, claim_field: str = "claim", max_len: int = REFLECT_CLAIM_FALLBACK_DISPLAY_CAP,
) -> str:
    """Return recall_summary (capped at REFLECT_SUMMARY_DISPLAY_CAP) or claim
    truncated to max_len.

    Used by engram_reflect's low-volume source-swap and high-volume Tier-1
    claim rendering. Row must have recall_summary and the named claim_field.
    Safety bound: recall_summary > REFLECT_SUMMARY_DISPLAY_CAP chars →
    truncated to REFLECT_SUMMARY_DISPLAY_CAP + "..." (matches Wave D round-2
    convention). See the module-level constants just above for why this cap
    and the claim-fallback default are each their own named constant rather
    than sharing a name with engram_query.py's analogous (but distinct) pair.
    """
    rs = row["recall_summary"] if "recall_summary" in row.keys() else None
    rs = (rs or "").strip()
    if rs:
        if len(rs) > REFLECT_SUMMARY_DISPLAY_CAP:
            rs = rs[:REFLECT_SUMMARY_DISPLAY_CAP] + "..."
        return rs
    raw = row[claim_field] or ""
    return (raw[:max_len] + "...") if len(raw) > max_len else raw


def _reflect_keywords(row) -> list | None:
    """Parse recall_keywords JSON from a DB row. Returns list or None."""
    kw_raw = row["recall_keywords"] if "recall_keywords" in row.keys() else None
    if not kw_raw:
        return None
    import json as _json
    try:
        parsed = _json.loads(kw_raw)
        return parsed if isinstance(parsed, list) else None
    except (_json.JSONDecodeError, TypeError):
        return None


# ---------------------------------------------------------------------------
# #872 wave-4 promotions — helpers moved to core so family modules K
# (engram_epistemic) and L (engram_cornerstone) can use them without
# importing server.py (acyclic constraint).
# ---------------------------------------------------------------------------


# Bounds for the KNN widening in _semantic_search: at most 4 rounds (k = 40,
# 160, 640, 2560 for the default top_k), and k never above sqlite-vec's 4096 cap.
_KNN_MAX_ROUNDS = 4
_KNN_MAX_K = 4096


# #5453: the value of the `semantic_search` reply field, the one copy every reply shape uses.
SEMANTIC_SEARCH_FAILED_NOTE = "failed; only keywords were searched"
# #5297: the same field when the owner could not use the vector index for this call. The words are true for every
# way there: the extension not loaded, the index not built, switched off, or its query failed.
SEMANTIC_SEARCH_NO_INDEX_NOTE = "not run: the vector index could not be used for this call; only keywords were searched"


class SemanticSearchNotRun(RuntimeError):
    """A strict `_semantic_search` did not run to its end. `.reason` is one of `embedder_unavailable`,
    `nothing_to_embed`, `no_query_vector`, `search_failed`; neither it nor the message holds the query text or
    another exception's text.

    `vector_index_unavailable` (#5297) is raised whether or not the search was strict, and only inside
    `forbid_python_vector_loop`: the vector index could not be used for this call (not loaded, not built, switched
    off, or its query failed) and the Python loop may not run here."""

    def __init__(self, reason: str):
        super().__init__(f"semantic search did not run: {reason}")
        self.reason = reason


def _semantic_search(
    conn: sqlite3.Connection,
    query_text: str,
    top_k: int = 10,
    min_similarity: float = 0.3,
    type_filter: set = None,
    include_superseded: bool = False,
    *,
    strict: bool = False,
    query_vector: Optional[list[float]] = None,
) -> list[dict]:
    """Search nodes by embedding similarity.

    Fast path: sqlite-vec vec0 KNN on the vec_nodes virtual table
    (SIMD cosine distance). Joined back to nodes for metadata + filtered
    by is_current, type_filter, min_similarity. There is no importance floor.
    KNN is applied before filtering, so overfetch (top_k * OVERFETCH) to
    allow post-filtering without starving the result set, and widen the
    overfetch (bounded) when the filters still leave fewer than top_k.

    Slow path (fallback): O(N) pure-Python cosine — only used when the
    sqlite-vec extension failed to load.

    include_superseded: when True, allow non-current (superseded) nodes to
    surface. Retracted nodes are always excluded regardless of this flag —
    they were never valid (defense-in-depth, mirrors PR #280 FTS-side filter).

    Returns list of {"id", "type", "claim", "similarity", ...} sorted by
    similarity descending. Falls back to empty list on any error, unless
    `strict`: then a search that did not run raises SemanticSearchNotRun.

    query_vector: a vector the caller already computed. When given, it is
    searched with as it is and no embedder method is called.
    """
    try:
        precomputed = query_vector is not None
        if not precomputed:
            emb_config = _get_embedding_config()
            if not _embedder.is_available():
                if strict:
                    raise SemanticSearchNotRun("embedder_unavailable")
                return []

            model_name = emb_config.get("model", DEFAULT_EMBEDDING_MODEL)
            query_vector = _embedder.embed(query_text, model_name)
        if not query_vector:
            if strict:
                raise SemanticSearchNotRun("no_query_vector" if query_text else "nothing_to_embed")
            return []

        # ── Fast path: sqlite-vec KNN ──────────────────────────────────────
        if _VEC_BACKEND_AVAILABLE and _sqlite_vec is not None and len(query_vector) == 384:
            try:
                # vec0 has no metadata column to pre-filter on (a type/current
                # column would need a vec_nodes schema migration), so the KNN
                # runs BEFORE the is_current / type filters.
                # Fetch k = max(top_k*4, 40) first, then WIDEN (x4 per round, at
                # most _KNN_MAX_ROUNDS rounds, k capped at _KNN_MAX_K) while the
                # filters left fewer than top_k results AND the KNN still has
                # candidates at or above min_similarity. Without this, a block of
                # nearer-but-filtered rows (evidence today) takes the KNN slots
                # and the semantic leg returns fewer than top_k even though
                # enough searchable nodes exist. vec0 scans every row regardless
                # of k, so a larger k only adds heap and result-row cost.
                query_blob = _sqlite_vec.serialize_float32(query_vector)
                k = max(top_k * 4, 40)
                scored: list = []
                for _round in range(_KNN_MAX_ROUNDS):
                    vec_rows = conn.execute(
                        "SELECT node_id, distance FROM vec_nodes "
                        "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                        (query_blob, k),
                    ).fetchall()
                    if not vec_rows:
                        return []

                    # Distance → similarity: distance_metric=cosine returns
                    # (1 - cos_sim). Pre-filter by min_similarity before the JOIN
                    # to avoid fetching nodes we'll discard.
                    keep = []
                    for row in vec_rows:
                        sim = 1.0 - float(row[1])
                        if sim >= min_similarity:
                            keep.append((row[0], sim))

                    scored = []
                    if keep:
                        ids = [k_[0] for k_ in keep]
                        placeholders = ",".join("?" * len(ids))
                        # When include_superseded=False: require is_current=1
                        # (excludes both superseded and retracted). When
                        # include_superseded=True: allow superseded (is_current=0)
                        # but always exclude retracted — retracted nodes were
                        # never valid (defense-in-depth).
                        where_parts = [f"id IN ({placeholders})"]
                        if not include_superseded:
                            where_parts.append("is_current = 1")
                        where_parts.append("(status IS NULL OR status != 'retracted')")
                        where_parts.append(_not_search_excluded_sql())
                        where_clause = " AND ".join(where_parts)
                        meta_rows = conn.execute(
                            f"SELECT id, type, claim, confidence, quote_type, importance_score "
                            f"FROM nodes WHERE {where_clause}",
                            ids,
                        ).fetchall()
                        meta = {r["id"]: r for r in meta_rows}

                        for node_id, sim in keep:
                            r = meta.get(node_id)
                            if r is None:
                                continue  # filtered out (non-current / retracted / excluded type)
                            if type_filter and r["type"] not in type_filter:
                                continue
                            scored.append({
                                "id": r["id"],
                                "type": r["type"],
                                "claim": r["claim"],
                                "confidence": r["confidence"],
                                "quote_type": r["quote_type"],
                                "similarity": round(sim, 4),
                            })
                            if len(scored) >= top_k:
                                break

                    if len(scored) >= top_k:
                        break
                    # Widen only if it can add candidates: the KNN returned a
                    # full page (more rows may exist), the page's farthest row
                    # is still at or above min_similarity (rows beyond it are
                    # below the floor), and k has headroom.
                    exhausted = len(vec_rows) < k
                    past_floor = (1.0 - float(vec_rows[-1][1])) < min_similarity
                    if exhausted or past_floor or k >= _KNN_MAX_K:
                        break
                    k = min(k * 4, _KNN_MAX_K)
                return scored
            except sqlite3.OperationalError:
                pass  # fall through to Python cosine

        # ── Slow path: pure-Python O(N) cosine (legacy fallback) ──────────
        # #5297: every way into the loop passes here. In the owner it is refused.
        no_loop = _NO_PYTHON_VECTOR_LOOP.get()
        if no_loop is not None:
            no_loop.refused = True
            raise SemanticSearchNotRun("vector_index_unavailable")
        # When include_superseded=False: require is_current=1 (excludes both
        # superseded and retracted). When include_superseded=True: allow
        # superseded but always exclude retracted (defense-in-depth).
        if include_superseded:
            sql = """SELECT id, type, claim, confidence, is_current, embedding,
                            importance_score, quote_type
                     FROM nodes
                     WHERE (status IS NULL OR status != 'retracted')
                     AND embedding IS NOT NULL
                     AND {excluded}"""
        else:
            sql = """SELECT id, type, claim, confidence, is_current, embedding,
                            importance_score, quote_type
                     FROM nodes
                     WHERE is_current = 1
                     AND (status IS NULL OR status != 'retracted')
                     AND embedding IS NOT NULL
                     AND {excluded}"""
        rows = conn.execute(
            sql.format(excluded=_not_search_excluded_sql())
        ).fetchall()

        scored = []
        for r in rows:
            if type_filter and r["type"] not in type_filter:
                continue
            try:
                node_vector = json.loads(r["embedding"])
            except (json.JSONDecodeError, TypeError):
                continue
            # With a precomputed vector, take the static method off the
            # class: the embedder instance is not used at all.
            cosine = (EmbeddingManager if precomputed else _embedder).cosine_similarity
            sim = cosine(query_vector, node_vector)
            if sim >= min_similarity:
                scored.append({
                    "id": r["id"],
                    "type": r["type"],
                    "claim": r["claim"],
                    "confidence": r["confidence"],
                    "quote_type": r["quote_type"],
                    "similarity": round(sim, 4),
                })

        scored.sort(key=lambda x: x["similarity"], reverse=True)
        return scored[:top_k]
    except (VectorNotLent, LentVectorError):
        raise  # #5438: a missing lent vector is not an empty search result
    except SemanticSearchNotRun:
        raise  # raised above with its own reason; the catch-all must not re-wrap it
    except Exception as e:
        # Type only: the message can hold the query text.
        logging.warning("_semantic_search failed (%s)", type(e).__name__)
        if strict:
            raise SemanticSearchNotRun("search_failed") from None
        return []


def _similarity_probe_vector(claim: str) -> Optional[list[float]]:
    """The vector `_similar_existing_matches` searches with for `claim`.

    None when the embedder is unavailable, returns nothing, or raises: the
    similarity search is advisory, so it then runs on keywords only. The one
    exception that passes through, as in `_semantic_search`: VectorNotLent and
    LentVectorError, because a missing lent vector is not an empty result.
    """
    try:
        if not _embedder.is_available():
            return None
        model_name = _get_embedding_config().get("model", DEFAULT_EMBEDDING_MODEL)
        return _embedder.embed(claim, model_name) or None
    except (VectorNotLent, LentVectorError):
        raise  # #5438: a missing lent vector is not an empty search result
    except Exception as e:
        # Type only: the message can hold the claim.
        logging.warning("_similarity_probe_vector failed (%s)", type(e).__name__)
        return None


# #5473: why the similarity search did not run to its end. All but the last are the reasons
# `SemanticSearchNotRun` documents; `keyword_search_failed` is the keyword half's.
# The helper is given its vector, so a missing or loading embedder shows as `no_query_vector`;
# `embedder_unavailable` and `nothing_to_embed` are kept so that every documented reason has a place.
SIMILAR_NOT_RUN_REASONS: frozenset = frozenset({
    "embedder_unavailable",
    "nothing_to_embed",
    "no_query_vector",
    "vector_index_unavailable",
    "search_failed",
    "keyword_search_failed",
})

# #5473: the two reasons only the owner's own reads give (add-observation and add-lesson), for a list that is short or
# empty because the search ran out of its own time, or because the whole reply was too large to send. Never a reason of
# the helper.
SIMILAR_READ_ONLY_REASONS: frozenset = frozenset({"deadline", "too_large"})


def _similar_existing_matches(
    conn: sqlite3.Connection,
    claim: str,
    *,
    probe_vector: Optional[list[float]],
    type_filter: set[str],
    extra_columns: tuple[str, ...] = (),
    extra_metadata_keys: tuple[str, ...] = (),
    outcome: Optional[dict] = None,
) -> list[dict]:
    """Return advisory similar-existing matches via FTS + semantic complement.

    Called on write by engram_add_observation and engram_add_lesson BEFORE
    the new node is inserted, so the new node doesn't match itself. The
    returned records are advisory (non-blocking): a non-empty list surfaces
    as a similar_existing action_hint nudging the agent to dedupe, but the
    insert proceeds regardless. Best-effort: a failure never raises and never
    blocks creation.

    This function never embeds: the semantic half searches with the
    `probe_vector` it is given, so it can run where there is no embedder.

    Both paths share the type_filter and apply NO importance floor (#3058):
    an old near-duplicate of low importance must still be found, so the
    FTS path has no importance clause and _semantic_search has none either.
    Uniform across observation and lesson callers.

    Args:
        conn: sqlite connection.
        claim: claim text to scan against.
        probe_vector: the claim's vector from `_similarity_probe_vector`,
            or None for keyword matching only. Required.
        type_filter: node types to include (e.g. {"lesson"} or
            {"observation_factual", "observation_predictive"}).
        extra_columns: `nodes` table columns to include in each returned
            record (e.g. ("evidence_id",) for observations).
        extra_metadata_keys: JSON keys to pull from each node's metadata
            blob and include in each returned record (e.g.
            ("scaffolding_nudge",) for lessons).
        outcome: when given, a dict the function fills with what it did, so
            an empty list can be told apart from a search that did not look
            (#5473). `ran` is `full`, `keywords` (only the keyword half ran),
            `semantic` (only the semantic half ran) or `none`. `reason` is None
            when `full`, else one of SIMILAR_NOT_RUN_REASONS; when both halves
            failed it is the semantic half's. It is right on every return path.
            `full` means that both halves ran, not that every note could be found:
            a note without a vector is out of reach of the semantic half.

    Returns:
        A plain list of dicts with keys {id, claim, confidence, match_type}
        plus `similarity` on semantic matches, plus any requested
        extra_columns / extra_metadata_keys. A half that failed adds none of
        its matches (the other half's are kept); a claim with no searchable
        words is not a failure.
    """
    def _say(ran: str, reason: Optional[str]) -> None:
        if outcome is not None:
            outcome["ran"] = ran
            outcome["reason"] = reason

    if not type_filter:
        _say("full", None)  # nothing was asked for
        return []
    _say("none", "search_failed")  # what a path that forgets to say more would mean
    try:
        # FTS keyword search. No importance floor (#3058; see docstring).
        kw_matches: list[dict] = []
        fts_ids: set[str] = set()
        keyword_failed = False
        fts_query = _sanitize_fts_query(claim, conn)
        if fts_query:  # no searchable words: nothing to look for, not a failure
            try:
                type_placeholders = ", ".join(["?"] * len(type_filter))
                extra_col_select = (
                    ", " + ", ".join(f"n.{c}" for c in extra_columns)
                    if extra_columns else ""
                )
                meta_col_select = ", n.metadata" if extra_metadata_keys else ""
                fts_sql = (
                    "SELECT n.id, n.type, n.claim, n.confidence, "
                    "n.is_current, n.importance_score"
                    f"{extra_col_select}{meta_col_select} "
                    "FROM nodes_fts fts "
                    "JOIN nodes n ON n.rowid = fts.rowid "
                    f"WHERE nodes_fts MATCH ? AND n.is_current = 1 "
                    f"AND {_not_search_excluded_sql('n')} "
                    f"AND n.type IN ({type_placeholders}) "
                    "ORDER BY rank "
                    "LIMIT 5"
                )
                params = (fts_query, *tuple(type_filter))
                for r in conn.execute(fts_sql, params).fetchall():
                    rec = {
                        "id": r["id"],
                        "claim": r["claim"],
                        "confidence": r["confidence"],
                        "match_type": "keyword",
                    }
                    for col in extra_columns:
                        rec[col] = r[col]
                    if extra_metadata_keys:
                        meta = _metadata_dict(r["metadata"])
                        for key in extra_metadata_keys:
                            rec[key] = meta.get(key, "")
                    kw_matches.append(rec)
                    fts_ids.add(r["id"])
            except sqlite3.Error as e:
                # Type only: the message can hold the query, which holds the claim.
                logging.warning(
                    "_similar_existing_matches: keyword search failed (%s)", type(e).__name__)
                keyword_failed = True
                kw_matches, fts_ids = [], set()  # a half that failed adds nothing

        # Semantic complement. _semantic_search returns standardized
        # records (no per-caller column augmentation), so extras come
        # from a per-match SELECT against `nodes`.
        sem_matches: list[dict] = []
        sem_reason: Optional[str] = None
        if probe_vector is None:
            sem_reason = "no_query_vector"
        else:
            try:
                _th = _get_thresholds_config()
                sem_results = _semantic_search(
                    conn, claim,
                    top_k=int(_th["dedup_top_k"]),
                    min_similarity=float(_th["dedup_min_similarity"]),
                    type_filter=type_filter,
                    strict=True,
                    query_vector=probe_vector,
                )
                extras_cols: list[str] = list(extra_columns)
                if extra_metadata_keys:
                    extras_cols.append("metadata")
                extras_select = ", ".join(extras_cols) if extras_cols else None
                for s in sem_results:
                    if s["id"] in fts_ids:
                        continue
                    rec = {
                        "id": s["id"],
                        "claim": s["claim"],
                        "confidence": s.get("confidence"),
                        "match_type": "semantic",
                        "similarity": s.get("similarity"),
                    }
                    if extras_select:
                        row = conn.execute(
                            f"SELECT {extras_select} FROM nodes WHERE id = ?",
                            (s["id"],),
                        ).fetchone()
                        if row:
                            for col in extra_columns:
                                rec[col] = row[col]
                            if extra_metadata_keys:
                                meta = _metadata_dict(row["metadata"])
                                for key in extra_metadata_keys:
                                    rec[key] = meta.get(key, "")
                    sem_matches.append(rec)
            except SemanticSearchNotRun as e:
                sem_reason = e.reason if e.reason in SIMILAR_NOT_RUN_REASONS else "search_failed"
                sem_matches = []
            except Exception as e:
                logging.warning(
                    "_similar_existing_matches: semantic half failed (%s)", type(e).__name__)
                sem_reason = "search_failed"
                sem_matches = []  # a half that failed adds nothing, not even the part it had
    except Exception as e:
        logging.warning("_similar_existing_matches failed (%s)", type(e).__name__)
        _say("none", "search_failed")
        return []
    if keyword_failed and sem_reason:
        _say("none", sem_reason)
    elif keyword_failed:
        _say("semantic", "keyword_search_failed")
    elif sem_reason:
        _say("keywords", sem_reason)
    else:
        _say("full", None)
    return kw_matches + sem_matches


# Keys stripped from similar_existing / similar_existing_lessons entries
# via _strip_similar_block(). These raw search-pipeline signals are opaque
# to agent reasoning for dedup decisions; action_hint encodes the actionable
# summary and is KEPT. NOT stripped globally — meaningful in
# engram_query(return_debug=True) results (eval-harness contract, §6348).
_SIMILAR_STRIP_KEYS: frozenset[str] = frozenset({
    "match_type",
    "similarity",
})


def _strip_similar_block(entries: list[dict]) -> list[dict]:
    """Strip match_type + similarity from similar_existing / similar_existing_lessons entries.

    These raw search-pipeline signals are opaque to agent reasoning for dedup
    decisions; action_hint encodes the actionable summary and is KEPT.

    Applied ONLY at the assembly points for similar_existing and
    similar_existing_lessons blocks (engram_add_observation, engram_add_lesson),
    NOT globally — preserving these fields in engram_query debug-mode results.
    """
    return [
        {k: v for k, v in entry.items() if k not in _SIMILAR_STRIP_KEYS}
        for entry in entries
    ]


# ── #4424: tiered render of the similar_existing / similar_existing_lessons block ──
#
# Severity is set by the CALLER, at the place it sets `action_hint`
# (m["severity"], one of the names below); this renderer never parses hint
# prose. Tier A needs a decision and the full claim, tier B needs a look and
# a one-line scent, tier C is a pointer, tier D is counted only. What is not
# shown is counted in `similar_not_shown` (never silently dropped).
SIMILAR_TIER_A = frozenset({"duplicate", "polarity_alert"})
SIMILAR_TIER_B = frozenset({
    "corroborate", "keyword_overlap_same_source", "distinct_from_same_source",
})
SIMILAR_TIER_C = frozenset({"related", "keyword_overlap_other_source"})
SIMILAR_TIER_D = frozenset({"weak_match"})
SIMILAR_TIER_C_MAX_ENTRIES = 5
SIMILAR_TIER_C_MAX_KEYWORDS = 5
SIMILAR_RECALL_SUMMARY_FALLBACK_CHARS = 140
SIMILAR_LEAD_MAX_IDS = 3
# Leading-line phrases, in the order they are said: (severity, singular, plural).
_SIMILAR_LEAD_PHRASES = (
    ("polarity_alert", "polarity alert", "polarity alerts"),
    ("duplicate", "duplicate candidate", "duplicate candidates"),
    ("corroborate", "corroboration candidate", "corroboration candidates"),
)


def _similar_not_shown_label(category: str, n: int) -> str:
    if category == "related":
        return f"{n} more related"
    if category == "keyword_overlap_other_source":
        return f"{n} more keyword overlap{'s' if n != 1 else ''} from other sources"
    return f"{n} weak match{'es' if n != 1 else ''}"


_SIMILAR_RAW_RECALL_KEYS = frozenset({"recall_summary", "recall_keywords"})


def _similar_scent(entry: dict) -> str:
    """recall_summary of a match, else its claim cut to 140 chars (with an ellipsis)."""
    rs = (entry.get("recall_summary") or "").strip()
    if rs:
        return rs
    claim = (entry.get("claim") or "").strip()
    cap = SIMILAR_RECALL_SUMMARY_FALLBACK_CHARS
    if len(claim) <= cap:
        return claim
    return claim[: cap - 1].rstrip() + "\u2026"


def _similar_keywords(entry: dict) -> list:
    raw = entry.get("recall_keywords")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else None
        except (ValueError, TypeError):
            raw = None
    if not isinstance(raw, list):
        return []
    kept = [str(k) for k in raw if k is not None and str(k).strip() != ""]
    return kept[:SIMILAR_TIER_C_MAX_KEYWORDS]


def _render_similar_block(entries: list[dict]) -> tuple[str, list[dict], dict]:
    """Render similar-existing matches by severity tier (#4424).

    Every entry must carry `severity` (set by the caller beside its
    `action_hint`); an entry without one is treated as tier A, shown in full,
    so a missing severity can only over-show, never hide a match.

    Returns (lead, shown, not_shown):
      lead       one line saying what needs action (tier A, and corroborate).
      shown      tier A (full entry), then B, then C (at most 5 entries);
                 within a tier, the order the builder returned.
      not_shown  {} when everything is shown, else a count per category with
                 unshown matches (tier C remainder, all of tier D) plus
                 `summary` (one human sentence) and `see` (the call that
                 shows them). Note it mixes int counts (keyed by category)
                 with the string keys `summary` and `see`: a consumer must not
                 iterate it assuming every value is an int.
    """
    tier_a, tier_b, tier_c, hidden = [], [], [], []
    for e in entries:
        sev = e.get("severity")
        if sev in SIMILAR_TIER_D:
            hidden.append(e)
        elif sev in SIMILAR_TIER_B:
            tier_b.append(e)
        elif sev in SIMILAR_TIER_C:
            tier_c.append(e)
        else:
            tier_a.append(e)

    shown: list[dict] = []
    for e in tier_a:
        full = {k: v for k, v in e.items()
                if k not in _SIMILAR_STRIP_KEYS and k not in _SIMILAR_RAW_RECALL_KEYS}
        shown.append(full)
    for e in tier_b:
        shown.append({
            "id": e["id"],
            "severity": e["severity"],
            "recall_summary": _similar_scent(e),
            "confidence": e.get("confidence"),
            "action_hint": e.get("action_hint", ""),
        })
    for e in tier_c[:SIMILAR_TIER_C_MAX_ENTRIES]:
        shown.append({
            "id": e["id"],
            "severity": e["severity"],
            "keywords": _similar_keywords(e),
        })
    hidden.extend(tier_c[SIMILAR_TIER_C_MAX_ENTRIES:])

    # Leading line: what needs action. At most 3 ids per phrase, rest counted.
    phrases = []
    for sev, singular, plural in _SIMILAR_LEAD_PHRASES:
        ids = [e["id"] for e in entries if e.get("severity") == sev]
        if not ids:
            continue
        text = f"{len(ids)} {singular if len(ids) == 1 else plural}: " + ", ".join(
            ids[:SIMILAR_LEAD_MAX_IDS])
        if len(ids) > SIMILAR_LEAD_MAX_IDS:
            text += f" and {len(ids) - SIMILAR_LEAD_MAX_IDS} more"
        phrases.append(text)
    lead = "; ".join(phrases) if phrases else "nothing needs action"

    not_shown: dict = {}
    for e in hidden:
        not_shown[e["severity"]] = not_shown.get(e["severity"], 0) + 1
    if not_shown:
        parts = [_similar_not_shown_label(c, n) for c, n in not_shown.items()]
        if len(parts) > 1:
            said = ", ".join(parts[:-1]) + " and " + parts[-1]
        else:
            said = parts[0]
        not_shown["summary"] = f"{said} not shown; engram_query shows them"
        not_shown["see"] = "engram_query with this claim as the query shows them"
    return lead, shown, not_shown


def _compute_confidence(
    conn: sqlite3.Connection,
    node_type: str,
    quote_type: Optional[str] = None,
    supporting_ids: Optional[list[str]] = None,
    is_predictive: bool = False,
    derivation_mode: str = "chain",
    reasoning_type: Optional[str] = None,
    source_class: Optional[str] = None,
) -> float:
    """Compute confidence for a node based on type and support.

    For observations: confidence comes from quote_type (hard_data=0.95, etc.)
      - source_class modifies this: user_stated overrides to official_statement,
        introspective applies ×0.95 discount, external is standard.
    For derivations with reasoning_type: confidence depends on the reasoning class:
      - deductive: min(cᵢ) × type_discount (truth-preserving, tiny discount)
      - inductive_corroboration: (1 - ∏(1-cᵢ)) × type_discount (reinforcing)
      - inductive_chain: min(cᵢ) × type_discount (weaker discounts for analogy etc.)
      - abductive: min(cᵢ) × type_discount, capped at ceiling (always provisional)
      - authority: pass-through with small discount
    For derivations without reasoning_type (legacy): uses derivation_mode as before.
    """
    if quote_type and quote_type in CONFIDENCE_MAP:
        # user_stated overrides quote_type to official_statement
        if source_class == "user_stated":
            conf = CONFIDENCE_MAP["official_statement"]
        else:
            conf = CONFIDENCE_MAP[quote_type]
            # introspective gets a discount — agent's own prior output
            if source_class == "introspective":
                conf = conf * SOURCE_CLASS_CONFIDENCE_DISCOUNT["introspective"]
        if is_predictive:
            conf = min(conf, PREDICTIVE_CONFIDENCE_CAP)
        return round(conf, 3)

    if supporting_ids:
        confidences = []
        for sid in supporting_ids:
            row = conn.execute(
                "SELECT confidence FROM nodes WHERE id = ?", (sid,)
            ).fetchone()
            if row and row["confidence"] is not None:
                confidences.append(row["confidence"])
        if confidences:
            # If reasoning_type is provided, use type-specific computation
            if reasoning_type and reasoning_type in REASONING_TYPES:
                rclass = REASONING_CLASS[reasoning_type]
                discount = REASONING_DISCOUNT[reasoning_type]

                if rclass == "inductive_corroboration":
                    # Independent evidence: 1 - ∏(1-cᵢ)
                    product = 1.0
                    for c in confidences:
                        product *= (1.0 - c)
                    conf = (1.0 - product) * discount
                elif rclass == "abductive":
                    # Chain formula but capped
                    cap = ABDUCTIVE_CONFIDENCE_CAP.get(reasoning_type, 0.85)
                    conf = min(min(confidences) * discount, cap)
                else:
                    # Deductive, inductive_chain, authority: weakest link × discount
                    conf = min(confidences) * discount

                return round(conf, 3)

            # Legacy fallback: use derivation_mode
            config = _config_io.read_config_json(CONFIG_PATH)
            chain_decay = config.get("chain_decay", 0.95)
            corrob_decay = config.get("corroboration_decay", 0.98)

            if derivation_mode == "corroboration":
                product = 1.0
                for c in confidences:
                    product *= (1.0 - c)
                return round((1.0 - product) * corrob_decay, 3)
            else:
                return round(min(confidences) * chain_decay, 3)

    return 0.5  # default


# ---------------------------------------------------------------------------
# Confidence recompute from a node's OWN stored inputs (#2013 slice 4)
# ---------------------------------------------------------------------------
# _compute_confidence above is the CREATION-time formula: its caller supplies
# the inputs (quote_type, supporting_ids, reasoning_type, ...) because at
# creation the node does not exist yet. The cascade machine needs the same
# arithmetic pointed at a node that ALREADY exists — #2013 §4, "confidence is
# ALWAYS recomputed, on every affected node, however its marker resolves".
#
# This helper is the bridge: it reads a stored node's own formula inputs back
# out of the graph and delegates the arithmetic to _compute_confidence. It
# deliberately does NOT reimplement any of the math — a second copy of the
# confidence formulas is exactly the divergence _supersede_impl's docstring
# warns about ("the canonical creation tools are the single source of truth
# for each node type's confidence math").

# Types whose stored confidence has a runtime creation-time FORMULA that
# _compute_confidence can reproduce from the node's own stored inputs.
#
# Deliberately NOT the whole of CLAIM_BEARING_TYPES, and the two exclusions
# are different in kind:
#   - `conjecture` is excluded BY DESIGN: its confidence is clamped at
#     creation to [0.10, 0.60] and is a judgement, not a formula output
#     (engram_confidence.py). There is no input set to recompute from.
#   - `theory` is excluded because the runtime has NO theory creation tool,
#     so no creation-time formula exists to be the SSoT. The only surviving
#     implementation (tools/surgical.py::_compute_confidence_for_node, a T3
#     dev tool) applies a theory-specific x0.90 discount that
#     _compute_confidence does not. Recomputing a legacy theory node here
#     would have to pick one of two numbers with no authority for either, so
#     it picks neither and reports the skip instead. Tracked as a follow-up.
#
# Both are reported as `skipped`, never silently left at a stale value — the
# caller surfaces the disposition so a node the machine did not touch is
# visible rather than assumed-recomputed.
CONFIDENCE_RECOMPUTABLE_TYPES = frozenset({
    "observation_factual",
    "observation_predictive",
    "derivation",
    "axiom",
})


def _acknowledged_superseded_premises(conn: sqlite3.Connection,
                                      node_id: str) -> set:
    """#3531: the CASCADE_RELATIONS targets of ``node_id`` that its confidence
    recompute must NOT count, because the node has acknowledged a replacement.

    A target X (of EITHER relation) is returned iff ``node_id`` has an
    `acknowledged_derives_from` edge to some A that supersedes X, directly or
    through a chain of `supersedes` edges (edge direction: successor -> old).
    So a re-acknowledgement (T <- S <- S2, acks to both S and S2) keeps only
    the latest, S2. A target the node has not yet acknowledged a replacement
    for (a still-pending one) stays. A node with no acknowledgement edge gets
    the empty set, so the cascade frontier's behaviour is untouched.

    Malformed supersede cycle: X is dropped only if A does NOT also supersede X
    back, so mutually-superseding ack targets never drop each other and the
    premise set is never emptied by a cycle.
    """
    # live_only=False: an acknowledged premise is by definition one whose
    # replacement exists, so it is usually non-current (#3542).
    acked = [t for _s, t, _r in dag_edge_set(
        conn, ("acknowledged_derives_from",), live_only=False,
        source_id=node_id)]
    if not acked:
        return set()
    memo: dict = {}

    def _ancestors(start: str) -> set:
        # Supersede-ancestors of ``start`` (contains ``start`` itself only
        # through a malformed cycle).
        if start in memo:
            return memo[start]
        found: set = set()
        frontier = [start]
        while frontier:
            cur = frontier.pop()
            # live_only=False: the supersedes chain IS provenance -- its
            # targets are non-current by definition (#3542).
            for _s, tgt, _r in dag_edge_set(
                    conn, ("supersedes",), live_only=False, source_id=cur):
                if tgt not in found:
                    found.add(tgt)
                    frontier.append(tgt)
        memo[start] = found
        return found

    # live_only=False: the premise whose replacement was acknowledged is by
    # definition non-current; this reader's subject is that dead premise (#3542).
    targets = {t for _s, t, _r in dag_edge_set(
        conn, CASCADE_RELATIONS, live_only=False, source_id=node_id)}
    dropped: set = set()
    for a in acked:
        for x in _ancestors(a) & targets:
            if x != a and a not in _ancestors(x):
                dropped.add(x)
    return dropped


def _recompute_premise_ids(conn: sqlite3.Connection, node_id: str) -> list:
    """The ONE definition of the premise set a confidence recompute of
    ``node_id`` reads (#3531): every CASCADE_RELATIONS target (`derives_from`
    + `acknowledged_derives_from`), ordered by target id, each at most once
    (a node holding BOTH edges to one premise lists it once -- a doubled
    premise would be noisy-ORed twice), EXCEPT a premise
    (either relation) whose replacement the node has acknowledged (see
    `_acknowledged_superseded_premises`). Shared by `_recompute_node_confidence`
    and tools/surgical.py::_compute_confidence_for_node so the two copies of
    the confidence arithmetic cannot disagree about which premises count.
    """
    _superseded = _acknowledged_superseded_premises(conn, node_id)
    # live_only=False: a recompute reads every stored premise edge (a premise
    # that went non-current still carries its confidence; #3531 owns which are
    # excluded). Not a cycle judgement or a reachability walk (#3542).
    return [
        t for t in sorted({t for _s, t, _r in dag_edge_set(
            conn, CASCADE_RELATIONS, live_only=False, source_id=node_id)})
        if t not in _superseded
    ]


#: The reasons a recompute skips a node, by code. Two of them carry a value as stored in the row.
CONFIDENCE_SKIP_CODES = ("no_formula", "no_quote_type", "no_premises", "no_premise_confidence")


def confidence_skip_reason(code: str, ntype=None, quote_type=None) -> str:
    """The sentence for one skip code. The ONE place the sentences are written (#5437: the owner stores the code
    and rebuilds the sentence with the values read from the store)."""
    if code == "no_formula":
        return (f"type '{ntype}' has no runtime creation-time confidence formula "
                f"to recompute from (see CONFIDENCE_RECOMPUTABLE_TYPES)")
    if code == "no_quote_type":
        return (f"observation has no usable quote_type "
                f"({quote_type!r}) — nothing to recompute from")
    if code == "no_premises":
        return "derivation has no derives_from premises"
    if code == "no_premise_confidence":
        return ("no derives_from premise carries a confidence — "
                "_compute_confidence would answer from its bare default")
    raise KeyError(code)


def _recompute_node_confidence(conn: sqlite3.Connection, node_id: str,
                               *, write: bool = True) -> dict:
    """Recompute one existing node's confidence from its own stored formula
    inputs, delegating the arithmetic to _compute_confidence.

    Returns a disposition dict — ALWAYS, never None, and never raises for an
    ordinary miss:
        {"node_id", "type", "old": float|None, "new": float|None,
         "changed": bool, "disposition": str, "reason": str|None}

    `disposition` is one of:
        "recomputed"       — a new value was computed (and written, if write)
        "unchanged"        — recomputed to the identical stored value
        "skipped"          — no creation-time formula for this type, or the
                             node's own formula inputs are absent/unusable
        "missing"          — no such node id

    WHY A SKIP IS NOT A FAILURE, and why it is reported rather than swallowed:
    the alternative to skipping is stamping a fallback number (both existing
    implementations return a bare 0.5 when inputs are missing). A fallback
    written into the graph is indistinguishable, afterwards, from a genuinely
    computed one — so a node whose inputs were missing would end up asserting
    a confidence nobody derived. Under-writing is visible and recoverable;
    a silent 0.5 is neither.

    `write=False` makes this a pure read — used to PREVIEW the value a node
    would carry (#2013 §4's "the confidence the node would carry if
    superseded — computed, never typed") without touching the graph.
    """
    row = conn.execute(
        "SELECT id, type, confidence, quote_type, metadata FROM nodes WHERE id = ?",
        (node_id,),
    ).fetchone()
    if not row:
        return {"node_id": node_id, "type": None, "old": None, "new": None,
                "changed": False, "disposition": "missing",
                "reason": "no such node"}

    ntype = row["type"]
    old = row["confidence"]

    def _skip(reason: str) -> dict:
        return {"node_id": node_id, "type": ntype, "old": old, "new": None,
                "changed": False, "disposition": "skipped", "reason": reason}

    if ntype not in CONFIDENCE_RECOMPUTABLE_TYPES:
        return _skip(confidence_skip_reason("no_formula", ntype))

    meta = _metadata_dict(row["metadata"])

    if ntype == "axiom":
        new = 1.0
    elif ntype in ("observation_factual", "observation_predictive"):
        qt = row["quote_type"]
        if not qt or qt not in CONFIDENCE_MAP:
            # Guarding this explicitly matters: _compute_confidence falls
            # THROUGH its quote_type branch when quote_type is absent or
            # unrecognised, and would then answer from the supporting_ids
            # branch (or the bare 0.5 default) — a derivation-shaped number
            # silently stamped on an observation.
            return _skip(confidence_skip_reason("no_quote_type", quote_type=qt))
        new = _compute_confidence(
            conn, ntype,
            quote_type=qt,
            is_predictive=(ntype == "observation_predictive"),
            source_class=meta.get("source_class", "external"),
        )
    else:  # derivation
        # The CONFIDENCE formula's input set — deliberately NOT
        # _direct_premise_ids, which also returns supported_by targets and
        # answers the cascade's "which premises were affected" question.
        #
        # RANGES OVER THE DERIVED CASCADE SET (§12.6), not the `derives_from`
        # literal, and the widening is load-bearing rather than cosmetic:
        # `acknowledged_derives_from` is how an acknowledgement records that a
        # node now also rests on the REPLACEMENT of a superseded premise. If
        # this read stayed on the literal, that edge would be written and then
        # never consulted — the recompute would run on the acknowledge path and
        # find nothing to change, which is exactly the inert behaviour measured
        # while the edge was deferred (0.833 -> 0.833, changed: []).
        premise_ids = _recompute_premise_ids(conn, node_id)
        if not premise_ids:
            return _skip(confidence_skip_reason("no_premises"))
        have_conf = conn.execute(
            "SELECT COUNT(*) AS c FROM nodes "
            f"WHERE confidence IS NOT NULL AND id IN "
            f"({','.join('?' for _ in premise_ids)})",
            tuple(premise_ids),
        ).fetchone()["c"]
        if not have_conf:
            return _skip(confidence_skip_reason("no_premise_confidence"))
        new = _compute_confidence(
            conn, ntype,
            supporting_ids=premise_ids,
            reasoning_type=meta.get("reasoning_type"),
        )

    changed = (old != new)
    if write and changed:
        _refuse_ncb_confidence(ntype, new)
        conn.execute(
            "UPDATE nodes SET confidence = ? WHERE id = ?", (new, node_id)
        )
    return {"node_id": node_id, "type": ntype, "old": old, "new": new,
            "changed": changed,
            "disposition": "recomputed" if changed else "unchanged",
            "reason": None}


# Upper bound (seconds) on waiting for the incident-index lock. Lesson
# creation must never block indefinitely behind another process.
_INCIDENT_LOCK_TIMEOUT_S = 2.0
# The lock is a 0700 lock DIRECTORY next to the cache (what the shared primitive requires).
_INCIDENT_LOCK_SUFFIX = ".lockdir"


class IncidentIndexLockError(RuntimeError):
    """Base for the incident-index lock failures (#4380, on the shared primitive of #3882)."""


class IncidentIndexLockTimeout(IncidentIndexLockError):
    """Another process held the incident-index lock past the wait budget."""


class IncidentIndexLockUnusable(IncidentIndexLockError):
    """The incident-index lock directory could not be opened, validated or flocked."""


def _incident_lock_unusable(lock_path: str, exc: BaseException, stage: str) -> "IncidentIndexLockUnusable":
    verb = "flock" if stage == "flock" else "use"
    return IncidentIndexLockUnusable(
        f"cannot {verb} incident-index lock directory {lock_path}: {type(exc).__name__}: {exc}"
    )


def _incident_lock_expired(lock_path: str, holder) -> "IncidentIndexLockTimeout":
    return IncidentIndexLockTimeout(
        f"incident-index lock {lock_path} held for more than {_INCIDENT_LOCK_TIMEOUT_S}s"
    )


@contextlib.contextmanager
def _incident_index_lock(path: str):
    """Hold an exclusive cross-process lock on the directory `<path>.lockdir`,
    waiting at most _INCIDENT_LOCK_TIMEOUT_S (#4380).

    A policy on the shared directory-flock primitive `_acquire_lock_dir`
    (#3882): the 0700 lock directory, the symlink / non-directory refusal and
    the bounded wait all live there. On timeout IncidentIndexLockTimeout is
    raised and nothing is held; an unusable lock directory raises
    IncidentIndexLockUnusable (never degrades to running unlocked).

    Serialises the read-modify-write of the incidents cache
    (engram_epistemic._update_incident_index) against the full rewrite in
    _rebuild_incidents_cache, so neither loses the other's entries. Where
    fcntl is unavailable (non-POSIX) the body runs unlocked, as
    _with_state_lock does. The kernel drops the flock when the holder dies,
    so a killed holder never wedges later writers."""
    try:
        import fcntl  # noqa: F401
    except ImportError:
        yield
        return
    fd = _acquire_lock_dir(f"{path}{_INCIDENT_LOCK_SUFFIX}", _LockPolicy(
        wait_s=_INCIDENT_LOCK_TIMEOUT_S,
        error_base=IncidentIndexLockError,
        unusable=_incident_lock_unusable,
        read_holder=lambda fd: None,
        expired=_incident_lock_expired,
        log_wait=None,
        holder_payload=f"{os.getpid()} incident-index\n".encode("ascii"),
        acl_check=None,
    ))
    try:
        yield
    finally:
        _release_db_setup_lock(fd)


def _write_json_cache_atomic(path: str, index: dict) -> None:
    """Write `index` to `path` as JSON (indent=2) by atomic replace (#4380).

    A reader (the lesson-tripwire hook) may open the cache while a rebuild is
    running; a truncating write would let it see an empty or half-written file.
    Serialise first, write a per-process temp file in the SAME directory with
    the strict family (refuses symlinks and hard links, fsyncs), then
    os.replace onto `path`: a reader sees the whole old file or the whole new
    one. On any failure the temp file is removed, the old cache is left as it
    was, and the exception propagates. A symlink at `path` is replaced, never
    written through."""
    data = json.dumps(index, indent=2).encode("utf-8")
    tmp = f"{path}.{os.getpid()}.{_uuid.uuid4().hex[:8]}.tmp"
    try:
        _regular_io.write_regular_bytes_synced(tmp, data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _rebuild_incidents_cache() -> dict:
    """Rebuild the error_incidents.json cache from the graph.

    Walks all `exemplifies` edges (incident → lesson), pairs each incident
    with its lesson's claim + scaffolding_nudge from metadata, and writes
    the full index from scratch. Idempotent. Used by
    `engram_lesson_register_incident` to resync the hot-path cache after
    an incremental append, and available for manual recovery if the cache
    drifts (e.g. after a backfill migration, or if the JSON was deleted).

    Returns a summary dict with counts. The write takes `_incident_index_lock`
    (a policy on the shared lock-dir primitive, #3882): a lock held past its
    budget raises IncidentIndexLockTimeout, an unusable lock directory raises
    IncidentIndexLockUnusable, as the cache's other write errors do.
    """
    deferred = _defer_post_commit("incidents")
    if deferred is not None:
        return deferred
    conn = _get_db()
    try:
        rows = conn.execute(
            """SELECT e.source_id AS incident_id, e.target_id AS lesson_id,
                      n.claim AS lesson_claim, n.metadata AS lesson_meta
               FROM edges e
               JOIN nodes n ON n.id = e.target_id
               WHERE e.relation = 'exemplifies' AND n.type = 'lesson'
                 AND n.is_current = 1
               ORDER BY e.id"""
        ).fetchall()

        index: dict[str, dict] = {}
        lesson_count: set[str] = set()
        for r in rows:
            meta = _metadata_dict(r["lesson_meta"])
            index[r["incident_id"]] = {
                "lesson_id": r["lesson_id"],
                "lesson_claim": r["lesson_claim"],
                "scaffolding_nudge": meta.get("scaffolding_nudge", ""),
            }
            lesson_count.add(r["lesson_id"])

        os.makedirs(os.path.dirname(ERROR_INCIDENTS_PATH), exist_ok=True)
        with _incident_index_lock(ERROR_INCIDENTS_PATH):
            _write_json_cache_atomic(ERROR_INCIDENTS_PATH, index)

        return {
            "status": "rebuilt",
            "incident_count": len(index),
            "lesson_count": len(lesson_count),
            "path": ERROR_INCIDENTS_PATH,
        }
    finally:
        conn.close()


def _rebuild_cornerstone_anchors_cache() -> dict:
    """Rebuild the cornerstone_anchors.json cache from the graph.

    Sibling of _rebuild_incidents_cache for cornerstone targets (the
    "future cornerstone-tripwire mechanism" reserved in
    engram_register_exemplar — #1691). Walks `exemplifies` edges
    (exemplar → cornerstone) and pairs each exemplar with its
    cornerstone's claim + anchor line. The anchor line is the behavioral
    one-liner from metadata `anchor_line` (same voice as the
    warm-briefing anchor section); falls back to the claim when unset.

    Unlike lessons (whose exemplars are error incidents), cornerstone
    exemplars are ordinary claim-bearing nodes — the concrete situations
    the principle proved itself in. The surface hook matches situations
    to situations and reaches the principle via the edge, so more
    exemplars = more matching surface area.

    Idempotent; returns a summary dict with counts.
    """
    deferred = _defer_post_commit("anchors")
    if deferred is not None:
        return deferred
    conn = _get_db()
    try:
        rows = conn.execute(
            """SELECT e.source_id AS exemplar_id, e.target_id AS cornerstone_id,
                      n.claim AS cs_claim, n.metadata AS cs_meta
               FROM edges e
               JOIN nodes n ON n.id = e.target_id
               WHERE e.relation = 'exemplifies' AND n.type = 'cornerstone'
                 AND n.is_current = 1"""
        ).fetchall()

        index: dict[str, dict] = {}
        cornerstone_count: set[str] = set()
        for r in rows:
            meta = _metadata_dict(r["cs_meta"])
            index[r["exemplar_id"]] = {
                "cornerstone_id": r["cornerstone_id"],
                "cornerstone_claim": r["cs_claim"],
                "anchor_line": meta.get("anchor_line", "") or r["cs_claim"],
            }
            cornerstone_count.add(r["cornerstone_id"])

        os.makedirs(os.path.dirname(CORNERSTONE_ANCHORS_PATH), exist_ok=True)
        _write_json_cache_atomic(CORNERSTONE_ANCHORS_PATH, index)

        return {
            "status": "rebuilt",
            "exemplar_count": len(index),
            "cornerstone_count": len(cornerstone_count),
            "path": CORNERSTONE_ANCHORS_PATH,
        }
    finally:
        conn.close()


# Principle-trigger surfaces (#1698 slice 1): one row per
# (edge relation, principle type) pair. Each spec is
# (relation, principle_type, kind, nudge_metadata_key, mode, bidirectional).
# `tensions` is the relational-tier violation flavor (Lei 2026-07-07, design
# doc §7): a tension edge touching a goal makes the OTHER end a trigger, in
# either direction (tensions has no causal direction — see its
# EDGE_CLASSIFICATIONS entry).
_PRINCIPLE_TRIGGER_SPECS = (
    ("exemplifies", "lesson", "lesson", "scaffolding_nudge", None, False),
    ("exemplifies", "cornerstone", "cornerstone", "anchor_line", None, False),
    ("instantiates", "axiom", "axiom", "surfacing_nudge", None, False),
    ("serves", "goal", "goal", "surfacing_nudge", None, False),
    ("tensions", "goal", "goal", "surfacing_nudge", "tension", True),
)


def _rebuild_principle_triggers() -> dict:
    """Rebuild the unified principle_triggers.json registry (#1698 slice 1).

    One registry over all four principle kinds, derived entirely from edges
    per _PRINCIPLE_TRIGGER_SPECS. Entry shape (list-valued since #1731):
        trigger_node_id -> [{principle_id, kind, claim, nudge,
                             situation_pattern?, mode?}, ...]

    List-valued keyspace (#1731 fix): a dual-role trigger node — one that
    both exemplifies a lesson AND instantiates an axiom, say — used to
    collide under the original single-dict-per-trigger keyspace
    (last-spec-wins, silently dropping whichever spec ran earlier in
    _PRINCIPLE_TRIGGER_SPECS; lesson ran first, so it always lost to axiom).
    That was a real, live incident: a dual-role node's lesson tripwire went
    silently dark on first deploy (issue #1731) because the unified read
    path (slice 2) has no legacy fallback for a trigger the registry can see
    but only under the WRONG kind. Every (trigger, principle) relationship
    now gets its own list entry; the consumer iterates all of them per
    matched trigger and lets the existing cap/priority logic (lesson >
    axiom > cornerstone > goal) arbitrate, exactly as it already does across
    DIFFERENT triggers matched in the same prompt.

    Migration shim: this is ADDITIVE — the legacy caches
    (error_incidents.json, cornerstone_anchors.json) are still written by
    their own rebuilds, but no hook reads them on this tree: the prompt-time
    principle check reads principle_triggers.json (this file). It is written
    by atomic replace (_write_json_cache_atomic), so a concurrent reader sees
    the whole old registry or the whole new one.

    Idempotent full rewrite; returns a summary dict; never raises past the
    connection (callers wrap best-effort).
    """
    deferred = _defer_post_commit("triggers")
    if deferred is not None:
        return deferred
    conn = _get_db()
    try:
        index: dict[str, list[dict]] = {}
        by_kind: dict[str, int] = {}
        for relation, ptype, kind, nudge_key, mode, bidirectional in _PRINCIPLE_TRIGGER_SPECS:
            # Trigger-side is_current fix (#1698, Luria's catch, confirmed by
            # Sol reviewing #1702): the join previously filtered only the
            # principle side (n.is_current = 1); a retracted/superseded
            # trigger node still landed in the registry keyed by its node
            # ID. Added join on the trigger side (t), filtered
            # is_current = 1, in both the forward and bidirectional-reverse
            # queries below.
            rows = conn.execute(
                """SELECT e.source_id AS trigger_id, e.target_id AS principle_id,
                          n.claim AS claim, n.metadata AS meta
                   FROM edges e
                   JOIN nodes n ON n.id = e.target_id
                   JOIN nodes t ON t.id = e.source_id
                   WHERE e.relation = ? AND n.type = ? AND n.is_current = 1
                     AND t.is_current = 1""",
                (relation, ptype),
            ).fetchall()
            if bidirectional:
                rows = list(rows) + list(conn.execute(
                    """SELECT e.target_id AS trigger_id, e.source_id AS principle_id,
                              n.claim AS claim, n.metadata AS meta
                       FROM edges e
                       JOIN nodes n ON n.id = e.source_id
                       JOIN nodes t ON t.id = e.target_id
                       WHERE e.relation = ? AND n.type = ? AND n.is_current = 1
                         AND t.is_current = 1""",
                    (relation, ptype),
                ).fetchall())
            for r in rows:
                if r["trigger_id"] == r["principle_id"]:
                    continue
                meta = _metadata_dict(r["meta"])
                entry: dict = {
                    "principle_id": r["principle_id"],
                    "kind": kind,
                    "claim": r["claim"],
                    "nudge": meta.get(nudge_key, "") or r["claim"],
                }
                pattern = meta.get("situation_pattern", "")
                if pattern:
                    entry["situation_pattern"] = pattern
                if mode:
                    entry["mode"] = mode
                index.setdefault(r["trigger_id"], []).append(entry)

        # Count every surviving entry across every trigger's list — #1731
        # removed the last-spec-wins collision, so a dual-role trigger (one
        # node with two-plus entries) now correctly counts once per kind,
        # same as #1702's original "count survivors, not rows processed"
        # intent, just generalized to a list instead of a single winner.
        for entries in index.values():
            for entry in entries:
                k = entry["kind"]
                by_kind[k] = by_kind.get(k, 0) + 1

        os.makedirs(os.path.dirname(PRINCIPLE_TRIGGERS_PATH), exist_ok=True)
        # Atomic replace (#4380). Reached from server._ensure_schema_bootstrap
        # (#3628: startup must never hang): the temp file is a fresh regular
        # file opened through the strict family, and the cache path itself is
        # never opened, only replaced, so a FIFO or symlink planted there is
        # swapped out rather than written through or blocked on.
        _write_json_cache_atomic(PRINCIPLE_TRIGGERS_PATH, index)

        return {
            "status": "rebuilt",
            "trigger_count": len(index),
            "by_kind": by_kind,
            "path": PRINCIPLE_TRIGGERS_PATH,
        }
    finally:
        conn.close()


def refresh_principle_triggers_best_effort(result: dict) -> None:
    """Refresh the derived tripwire registry after a graph change commits.

    The shared best-effort wrapper for the verbs that had no refresh at all:
    retract / supersede (#5111) and cornerstone outgrowth (#5113). The registry
    is derived from edges, so flipping ``is_current`` or replacing a principle
    changes it -- but a verb that never rebuilds leaves the hot path serving a
    node the graph has retired. Existing callers that rebuild directly
    (``_add_edge_impl``, ``_register_exemplar_impl``, the lesson and task add
    paths) are unchanged; a new registry-writing verb should route through
    this.

    Best-effort by contract. The caller's write has already committed, so a
    rebuild failure must never turn it into an error; the outcome is surfaced
    under ``cache_rebuild`` so a caller can see that the hot path lagged. The
    ``{"status": "error", "detail": ...}`` wrapper shape matches
    ``_register_exemplar_impl``'s precedent.
    """
    try:
        result["cache_rebuild"] = _rebuild_principle_triggers()
    except Exception as exc:  # noqa: BLE001 — best-effort by contract
        result["cache_rebuild"] = {"status": "error", "detail": str(exc)}


def _with_state_lock(lock_path, fn):
    """Run fn() (a read-modify-write closure) while holding an exclusive,
    BLOCKING flock on lock_path. Unlike #1709's non-blocking pattern, this
    one blocks -- the critical section is a fast local file read+write (no
    daemon round-trip), so a brief wait is cheap and correctness (no lost
    update) matters more than never-block here. Degrades to running fn()
    unlocked if fcntl, the lockfile open, or the flock call itself fails
    (non-POSIX, permissions, a file type or filesystem without flock
    support) -- same
    never-crash contract as #1709's degrade path, just without the
    non-blocking contention branch (there's nothing to suppress; fn() still
    runs, just unprotected).

    #1720: this exact ~15-line helper is duplicated rather than shared, in
    THREE files (#3658): this one (engram_core.py, MCP server process),
    src/engram/hooks/claude/engram-surface-hook.py and
    src/engram/hooks/claude/engram-utility-credit-mention-stop.py (hook
    scripts, each a separate subprocess invoked by Claude Code). Hooks do not
    import each other and may not import this module, so there is no shared
    import surface today, and a new shared module for ~15 lines isn't worth
    the engineering (see spec docs/internal/specs/1720-principle-state-write-race.md).
    If any copy changes, change the other two; tests/test_utility_state_lock_3658.py
    pins all three AST-identical (docstring dropped).
    """
    fd = None
    try:
        import fcntl
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)  # blocking -- no LOCK_NB
    except Exception as exc:
        # #3658 review: BOTH setup steps (the open and the flock) degrade here;
        # flock can raise on a file the open accepted (EOPNOTSUPP on a FIFO on
        # macOS). The lock was never taken, so it is never unlocked: just close
        # the fd and run fn() unlocked.
        # #1743: this degrade was silent -- nothing distinguished "locked and
        # protected" from "running unlocked," the same diagnosis-costing gap
        # #1737/#1742 fixed for the non-blocking cooldown lock. Emit one
        # never-block/never-raise stderr tell (hook/server stderr goes to logs,
        # not the model, so it is safe on every call) so a fallback-to-unlocked
        # -- which leaves fn()'s read-modify-write unprotected against a lost
        # update -- leaves a trace instead of being invisible. (#1742's
        # state-file-flag half does not map onto this generic helper, which has
        # no access to fn()'s state dict; the stderr line is the proportionate
        # tell here.) Kept byte-identical with the sibling copy (surface-hook /
        # engram_core) per the #1720 sync note above -- if one changes, change
        # the other.
        try:
            import sys
            print(
                f"[engram _with_state_lock] flock degraded to UNLOCKED "
                f"({lock_path}): {type(exc).__name__}: {exc} -- read-modify-write "
                f"is unprotected; a concurrent write may be lost",
                file=sys.stderr,
            )
        except Exception:
            pass
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        return fn()  # degrade: run unlocked rather than crash or skip
    try:
        return fn()
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass


def _with_state_lock_until(lock_path, fn, until: float):
    """`_with_state_lock` with a bounded wait, for the owner's post-commit reset (#5437): if the lock is still
    held at `until` (time.monotonic()), `fn` is not run and PostCommitLockBusy is raised. A lock that cannot be
    set up degrades to running `fn` unlocked, as there."""
    fd = None
    try:
        try:
            import fcntl
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        raise PostCommitLockBusy(f"{lock_path} is held") from None
                    time.sleep(0.02)
        except PostCommitLockBusy:
            raise
        except Exception as exc:
            print(f"[engram _with_state_lock_until] flock degraded to UNLOCKED ({lock_path}): "
                  f"{type(exc).__name__}", file=sys.stderr)
        return fn()
    finally:
        if fd is not None:
            os.close(fd)  # closing the descriptor releases the flock


def _reset_principle_enactments(principle_id: str, *, lock_deadline: "Optional[float]" = None) -> None:
    """Reset enactments to 0 for principle_id in principle-trigger-state.json
    (#1698 slice 3 §3 — "registering a NEW exemplar/incident against the
    principle resets enactments to 0 (full strength)").

    Best-effort: a write failure here must never fail the exemplar-
    registration call it's attached to.

    Cross-process write (spec §3 flag for reviewer): this file has, through
    slices 1-2, only ever been touched by the hook scripts (separate
    subprocesses invoked by Claude Code); this is the first time server-side
    (MCP process) code writes it. Path is resolved via DATA_DIR (the same
    module-level global the hooks' own ENGRAM_HOME resolution is meant to
    mirror — see `_configure_paths` above for the single source of truth on
    path redirection, e.g. under test isolation) rather than hand-rolling a
    second resolution scheme. Write is atomic (tmp + os.replace), matching
    the hooks' own pattern, so a concurrent hook-side read never sees a
    partial write.

    #1720: the read-modify-write below now runs under a blocking flock (see
    `_with_state_lock`) to close the LOST-UPDATE race flagged in colleague
    review (Ariadne, PR #1717): the atomicity claim above only ever covered
    TORN READS, not a concurrent hook-side read-modify-write silently
    dropping whichever side loses (last-writer-wins on the whole file). Same
    TOCTOU class #1709 fixed with flock, but blocking rather than
    non-blocking-suppress -- see docs/internal/specs/1720-principle-state-write-race.md
    "Why NOT #1709's non-blocking-suppress pattern" for why this path can't
    use #1709's shape (this call site is not on the render-decision path, so
    blocking briefly here is safe).
    """
    if _defer_post_commit("reset", principle_id) is not None:
        return
    path = os.path.join(DATA_DIR, "principle-trigger-state.json")
    lock_path = path + ".lock"

    def _do_reset():
        # #3521 row 40: one read rule shared with the hooks (ABSENT -> {}, a
        # JSON object -> as-is, anything else -> UNKNOWN). On UNKNOWN the file
        # is neither moved (only the per-prompt surface hook does that) nor
        # written: a corrupt / non-dict / unreadable / symlinked state file
        # keeps its bytes. The one stderr line is printed HERE, before any
        # caller's `except Exception: pass` could eat it; nothing is raised.
        state, reason, _movable = _regular_io.read_state_json_classified(path)
        if reason is not None:
            try:
                msg = re.sub(r"[\x00-\x1f\x7f]", " ", reason)[:200]
                print(
                    f"[engram principle-trigger-state] unusable state file "
                    f"({msg}) -- enactment reset skipped; file left untouched",
                    file=sys.stderr,
                )
            except Exception:
                pass
            return
        entry = state.get(principle_id)
        if isinstance(entry, int):
            entry = {"last_fired_prompt": entry, "strength": 1.0, "enactments": 0, "fires": 0}
        if not isinstance(entry, dict):
            entry = {"last_fired_prompt": 0, "strength": 1.0, "enactments": 0, "fires": 0}
        entry["enactments"] = 0
        state[principle_id] = entry
        try:
            tmp = str(path) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f)
            os.replace(tmp, path)
        except OSError:
            pass

    if lock_deadline is None:
        _with_state_lock(lock_path, _do_reset)
    else:
        _with_state_lock_until(lock_path, _do_reset, lock_deadline)


# ---------------------------------------------------------------------------
# #872 wave-5 rolling promotions — _create_derivation (shared by B + E)
# ---------------------------------------------------------------------------
# Canonical copies live here; server.py originals deleted in the same commit
# (PROMOTION-FIDELITY RULE). Verbatim move from server.py — no simplification.
# E family (_resolve_impl) moves in wave 6 and will call core._create_derivation
# directly from engram_resolve.py.

# Excerpt length for warning surfacing (claim + retraction_reason).
# Long enough to carry gist, short enough to keep responses compact.
_WARNING_EXCERPT_LEN = 140

# Structural expectations per reasoning type — used for validation warnings.
REASONING_STRUCTURE = {
    "deductive_modus_ponens": {"min_premises": 2, "max_premises": 2, "multi_source": False},
    "deductive_modus_tollens": {"min_premises": 2, "max_premises": 2, "multi_source": False},
    "deductive_hypothetical_syllogism": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "deductive_disjunctive": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "deductive_reductio": {"min_premises": 1, "max_premises": None, "multi_source": False},
    "deductive_conjunction": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "inductive_generalization": {"min_premises": 2, "max_premises": None, "multi_source": True},
    "inductive_enumeration": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "inductive_statistical": {"min_premises": 1, "max_premises": 2, "multi_source": False},
    "inductive_analogy": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "inductive_causal": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "abductive_best_explanation": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "abductive_elimination": {"min_premises": 2, "max_premises": None, "multi_source": False},
    "authority_expert": {"min_premises": 1, "max_premises": None, "multi_source": False},
    "authority_consensus": {"min_premises": 2, "max_premises": None, "multi_source": True},
}


def _open_contradiction_ids(conn: sqlite3.Connection, node_id: str) -> list:
    """Return IDs of live, unresolved contradiction nodes disputing node_id.

    "Open" per #1654's settled semantics: no `resolves` closure has landed
    yet. A contradiction's status only leaves 'active' (→ 'resolved' or
    'partially_resolved') once a resolves edge is wired against it
    (_resolve_impl), so status='active' IS the "no resolves closure" test
    from the issue text. This is the OPEN set (active only), deliberately
    narrower than UNSETTLED_CONTRADICTION_STATUSES: the obsolescence scan
    (engram_query._pattern_contradiction_obsolescence_ready) uses the unsettled
    set, because a partially_resolved contradiction no longer blocks a derive
    but is still unfinished, so an obsolete side on it is a resolution candidate.
    """
    rows = conn.execute(
        """SELECT DISTINCT ct.id FROM edges e
           JOIN nodes ct ON ct.id = e.source_id
           WHERE e.target_id = ?
             AND e.relation IN ('contradicts', 'acknowledged_contradicts')
             AND ct.type = 'contradiction' AND ct.is_current = 1
             AND ct.status = 'active'
           ORDER BY ct.id""",
        (node_id,),
    ).fetchall()
    return [r["id"] for r in rows]


# ---------------------------------------------------------------------------
# Cascade marker primitives (engram-alpha#2013 / #2009 slice 1)
# ---------------------------------------------------------------------------
# Table schema + full design rationale: _init_db's cascade_markers block.
# These are the CORE-layer primitives (raw table/edge access) — the
# composed derived reads (_immediate_cause, _dead_premises) and the writer
# (_write_cascade_marker, _new_cascade_event) live in engram_revision.py
# (family E) and call back into these via core.X, per the acyclic
# dependency rule (family imports core; core must never import family).


def _direct_premise_ids(conn: sqlite3.Connection, node_id: str) -> list:
    """The node ids node_id directly derives_from / is supported_by /
    acknowledged_derives_from — i.e. node_id's own one-hop premises, ranged
    over CITATION_SUPPORT_RELATIONS (not a second, separately hand-enumerated
    literal — see that constant's comment for why `acknowledged_derives_from`
    belongs here). No live caller in engram_core.py itself; the four callers
    are engram_revision.py's `_immediate_cause`, `_dead_premises`,
    `_cascade_frontier_node_summary`, and `_cascade_affected_premises`.
    """
    # live_only=False: a node's stored premises include the dead ones (that is
    # what `_dead_premises` and the cascade frontier read); one definition of
    # the edge set, no liveness filter here (#3542). All three relations are in
    # the grounding family.
    return [t for _s, t, _r in dag_edge_set(
        conn, CITATION_SUPPORT_RELATIONS, live_only=False, source_id=node_id)]


def _pending_markers_for_node(conn: sqlite3.Connection, node_id: str) -> list:
    """All PENDING cascade markers on node_id, across every cascade_event
    that has reached it and not yet resolved — the read _validate_premises
    (MECH-5) gates derivation on. A node can carry markers from more than
    one concurrent cascade (two markers, per-event not per-node — Lei's
    model via #2013 §9 / comment 2026-08-14T21:23:31Z).
    """
    return conn.execute(
        "SELECT * FROM cascade_markers WHERE node_id = ? AND status = 'pending' "
        "ORDER BY created_at",
        (node_id,),
    ).fetchall()


# Loud-inert shim for the retired use_stale override (#2324 spec revision,
# commander's ruling 2026-08-28). The parameter is still ACCEPTED so existing
# callers do not crash, but it has no effect — and a parameter that silently
# does nothing is a silent fallback, which is the failure mode this notice
# exists to prevent. Emitted on BOTH paths: in the refusal payload when the
# guard blocks, and in the success payload when the premises happened to be
# clean anyway. Full signature removal is #2013 §11 slice-2, which carries its
# own enumerated reader sweep; it deliberately does not move into this PR.
USE_STALE_RETIRED_NOTICE = (
    "use_stale is RETIRED and had no effect on this call. The cascade machine "
    "replaced the force-through: resolve the premise instead of citing over it "
    "— for a marker-carrying premise, read its frontier (mode C) and "
    "adjudicate with engram_cascade_resolve (a plain supersede/retract is "
    "refused while markers are pending), or cite the successor of a "
    "superseded one. (Parameter still accepted for compatibility; it is "
    "removed in a future release.)"
)


def _cascade_marker_severity(root_op: str) -> str:
    """Slice-1 severity: uniform per root_op, no per-hop conduction.
    taint for retract, stale for supersede.

    ⚠ THIS IS A CLASSIFICATION LABEL, NOT A BLOCK STRENGTH (#2324 spec
    revision, 2026-08-28 16:29Z). Both labels now HARD-block a derivation —
    `use_stale` was retired, so "stale" no longer means "soft". The split is
    kept because readers genuinely need it: a query warning, the viz colour,
    and the refusal's own route text all differ between "your premise is
    downstream of a retraction" and "your premise is downstream of a
    supersede". Do not re-read this function as answering "can the agent
    override?" — nothing can, and _validate_premises no longer asks.

    #2013 §1's reasoning_type-conductor
    refinement (chain conducts taint fully; corroborative attenuates to
    stale at the junction) is real design reasoning for a LATER slice —
    deliberately deferred (Ariadne, 2026-08-16, ia seq 5835): this is a
    strict subset of that richer read (f(root_op) vs f(root_op, path)),
    and narrowing it later touches only this function and its caller
    (_validate_premises), never the schema or the writer.
    """
    return "taint" if root_op == "retract" else "stale"


def _classify_pending_markers(conn: sqlite3.Connection, node_id: str) -> tuple:
    """node_id's pending cascade markers, classified into (tainted_by,
    stale_by) — each a de-duplicated, order-preserving list of root_node
    ids. Shared by every reader that needs "which roots is this node
    tainted/stale because of" (_validate_premises, _extract_warnings,
    the tainted_still_valid pattern, engram_reflect, health-score/diagnose
    counts) so the classification logic (severity-per-marker, dedup) lives
    in exactly one place — reviewer-fairy flagged this as duplicated
    near-verbatim across 5 call sites in 3 files on #2009's first pass
    (2026-08-16); this is the fix.
    """
    tainted_by: list = []
    stale_by: list = []
    for m in _pending_markers_for_node(conn, node_id):
        root = m["root_node"]
        if _cascade_marker_severity(m["root_op"]) == "taint":
            if root not in tainted_by:
                tainted_by.append(root)
        else:
            if root not in stale_by:
                stale_by.append(root)
    return tainted_by, stale_by

# RECALL_SUMMARY_TARGET / _SOFT_CAP: the write-time recall_summary contract
# (#1952 PR1). Distinct from RECALL_SUMMARY_HARD_CAP (200) in
# tools/recall_summary_validator.py, which governs the OLDER
# engram_set_recall_summaries batch tool on a separate path — the two are
# deliberately not unified. Lei's ruling (#1952, the "Design addendum — Lei's
# four answers folded in" comment, 2026-08-19 evening): "280 = filing-time
# hard gate ... 200 = post-tightening hard gate applied code-side to the
# fairy's output". Cite by distinctive title text, not an ordinal into the
# comment list or a dev-repo permalink (this file ships publicly; a
# dev-repo URL here trips scan-leaks) — an earlier version of this comment
# cited "comment 5-6" and was wrong from the moment it was written: the
# ruling is comment 7 by any measured timestamp, and a reader following the
# stale ordinal lands on the (superseded) two-threshold draft the ruling
# explicitly replaced, concluding this citation is empty and unifying the
# two constants (found by Ariadne, forum #398, 2026-09-07, while confirming
# for Borges that 200 vs 280 IS deliberate). Target: agents should aim for
# ≤140 chars; soft-accept (needs_tightening=1) up to 279; hard-reject at
# 280+.
#
# RECALL_SUMMARY_TARGET now LIVES in tools/recall_summary_validator.py
# (#2736 defect 2 — "140" had drifted into 8 sites as an unruled "≤120").
# Imported here rather than redefined: the dependency direction is
# core -> tools ON PURPOSE, because tools/ is DB-free and embeddings-free
# and cannot import engram_core (would create a cycle), so the constant has
# to live on the side both the heavy runtime and the lightweight tools can
# reach. Do not move it back into core.
# Inherited constraint (#2565 tools-package name clash): importing engram_core
# now imports `tools`, binding it in sys.modules to whichever `tools` package is
# first on sys.path. Standalone scripts that put src/engram first (e.g.
# tools/anchoring_report.py, tools/surgical.py) therefore bind the runtime's
# tools/, and a LATER `import tools.engine` (repo-root dev tooling) in the same
# process fails. Nothing does that today; the pytest suite puts the repo root
# first and is guarded by conftest.py's #2565 check, and the installed plugin
# has only one `tools` package.
from tools.recall_summary_validator import RECALL_SUMMARY_TARGET  # noqa: E402
RECALL_SUMMARY_HARD_REJECT_AT = 280

# Write-time recall_keywords bounds (#1952 PR1) — distinct from the older
# engram_set_recall_summaries RECALL_KEYWORDS_MIN/MAX (3-5) in
# tools/recall_summary_validator.py. Never rejects regardless of count —
# normalization only (trim, dedupe, cap).
RECALL_KEYWORDS_WRITE_TIME_MAX = 6


def _validate_recall_fields(recall_summary: str, recall_keywords) -> tuple:
    """Validate + normalize write-time recall_summary/recall_keywords (#1952 PR1).

    Returns (validated_summary, validated_keywords, needs_tightening,
    summary_missing, error).

    Resolution 1 (presence is soft, not a hard gate): an absent/omitted
    recall_summary is treated as 0 characters, which clean-accepts through
    the normal length check (0 < 140, no needs_tightening). The input is
    .strip()'d before any length/absence check, so a whitespace-only summary
    ("   ") is also treated as absent rather than dodging summary_missing by
    virtue of a nonzero raw length (Kepler's colleague-review catch on
    engram-alpha#2157). An absent/omitted recall_keywords normalizes to an
    empty list — recall_keywords NEVER rejects, regardless of count, even 0
    after normalization.

    Only case that returns a non-None error: an explicitly-provided
    recall_summary >= 280 chars (RECALL_SUMMARY_HARD_REJECT_AT) — a real hard
    gate, unlike the presence question. On error, validated_summary and
    validated_keywords are both None and the caller must create no node.

    Round 4 (Kepler's ruling, #1952 PR1): absent is NOT clean-equivalent to a
    fine short summary — it gets its own distinct summary_missing flag so the
    gap is queryable (a worklist for the dream/backfill pass), the same role
    needs_tightening plays for over-limit. summary_missing and
    needs_tightening are mutually exclusive by construction (absence vs.
    over-limit are different remediations for different states).

    recall_summary three states (mutually exclusive):
      absent/omitted (0 chars)               -> clean accept, summary_missing=True,  needs_tightening=False
      1-140 (RECALL_SUMMARY_TARGET)           -> clean accept, summary_missing=False, needs_tightening=False
      141-279                                 -> soft accept,  summary_missing=False, needs_tightening=True
      >= 280 (RECALL_SUMMARY_HARD_REJECT_AT)  -> hard reject, error set

    recall_keywords normalization: trim whitespace, drop empties, dedupe
    (case-sensitive, first-occurrence-wins), cap at 6
    (RECALL_KEYWORDS_WRITE_TIME_MAX). Non-string elements are dropped rather
    than rejected (never-rejects contract). A non-list input (including None)
    normalizes to []. recall_keywords behavior is unchanged from round 3 —
    no distinct flag for absence; keywords are additive/asymmetric.
    """
    summary = (recall_summary if isinstance(recall_summary, str) else "").strip()
    summary_len = len(summary)
    needs_tightening = False
    if summary_len >= RECALL_SUMMARY_HARD_REJECT_AT:
        return (
            None, None, False, False,
            f"recall_summary is {summary_len} chars — the limit is "
            f"{RECALL_SUMMARY_TARGET}: \"{summary}\""
        )
    summary_missing = summary_len == 0
    if summary_len > RECALL_SUMMARY_TARGET:
        needs_tightening = True

    raw_keywords = recall_keywords if isinstance(recall_keywords, list) else []
    keywords: list = []
    seen: set = set()
    for kw in raw_keywords:
        if not isinstance(kw, str):
            continue
        trimmed = kw.strip()
        if not trimmed or trimmed in seen:
            continue
        seen.add(trimmed)
        keywords.append(trimmed)
        if len(keywords) >= RECALL_KEYWORDS_WRITE_TIME_MAX:
            break

    return (summary, keywords, needs_tightening, summary_missing, None)


def _recall_summary_overrun_note(summary_len: int) -> Optional[str]:
    """One-line write-response note for a recall_summary over the target (#3537).

    ``summary_len`` is the .strip()'d length _validate_recall_fields judged.
    Returns the note for the soft-accept band (len > RECALL_SUMMARY_TARGET),
    None otherwise. Every write path attaches the result under the key
    ``recall_summary_overrun`` only when it is not None, so the wording lives
    here and cannot drift between tools. Advisory: never blocks.
    """
    if summary_len > RECALL_SUMMARY_TARGET:
        return (
            f"recall_summary {summary_len} chars > {RECALL_SUMMARY_TARGET} "
            f"target (soft-accepted, flagged needs_tightening)"
        )
    return None


def _validate_premises(
    supporting_ids: list,
    conn: sqlite3.Connection,
    use_stale: bool = False,
    use_contested: bool = False,
) -> tuple[Optional[dict], list, list]:
    """MECH-5 taint/stale/contradicted blocking guard for engram_derive.

    Classifies each supporting premise and blocks derivations built on
    compromised foundations — the Mao-Cao compounding pattern that
    the diagnosed-pattern derivation diagnosed.

    Rules:
      - Any premise carrying a pending retract-rooted cascade marker →
        hard block (BLOCKED_TAINTED). No override. Taint means an upstream
        was retracted (proven wrong). Read from the cascade_markers table
        via _classify_pending_markers, NOT from metadata.tainted_by — that
        field was retired by #2013/#2009 slice 1 and nothing writes it.
      - Any premise sitting on the open side of an unresolved contradiction
        (a live ct_ node, no resolves closure) AND use_contested=False →
        soft block (BLOCKED_CONTRADICTED, #1654). Agent opts in with
        use_contested=True — a contradiction is a live dispute, not a
        refutation, so building on it is a deliberate, loudly-marked
        choice, not a hard wall. Reported AFTER stale: tainted and stale are
        hard blocks and are returned first, because an override that cannot
        unblock the call (use_contested against a stale premise) would only
        walk the agent into a wall.
      - Any premise carrying a pending supersede-rooted cascade marker, OR
        any premise that has ITSELF been superseded → HARD block
        (BLOCKED_STALE). No override: `use_stale` was retired by #2324 and
        is accepted-but-inert. The two are reported as separate cases with
        separate routes — a marker is resolved THROUGH engram_cascade_resolve
        on the premise that carries it (a plain supersede/retract on it is
        refused while markers are pending; the guidance names each marked
        premise's eligible kinds, #4421); a superseded premise is resolved by
        citing its successor. Same marker-table source as the taint rule above;
        metadata.stale_by is retired as a store.
      - Mixed taint + (contradicted|stale) → treated as tainted (taint
        dominates and short-circuits both other checks for that premise).
        Stale is now equally hard, so the precedence between them is about
        which refusal is most USEFUL to report, not which is stronger;
        contested remains the only genuinely soft block.
      - Contested and stale are NOT mutually exclusive with each other: a
        premise can be both superseded AND sitting on a still-open
        contradiction (e.g. supersede fires on one side of a live dispute
        without auto-resolving it — issue #229's documented workflow).
        Both are still classified independently — see the test that reads
        stale_ids and contested_ids together — but since #2324 that no
        longer means "both overrides must clear". There is only ONE
        override left: such a premise is refused on its staleness no matter
        what use_contested says, and use_stale cannot lift it. The
        independence is now about REPORTING (neither classification
        silently drops the other) rather than about clearing.

    Returns:
        (block_response, stale_ids, contested_ids)
        - block_response: None if premises are clean, or if the ONE
          surviving override (use_contested) covers the only thing wrong
          with them. Singular since #2324: tainted and stale premises
          block unconditionally. Otherwise a dict ready for json.dumps
          with a structured block error.
        - stale_ids: list of premise IDs that are stale. Since #2324 this
          is ONLY ever non-empty alongside a block_response — the caller
          that used to stamp metadata.built_on_stale from it no longer
          exists, because nothing proceeds past a stale premise. NO CALLER
          READS IT TODAY: _create_derivation is the only production caller
          and it stopped forwarding the value when the always-empty
          success-dict key was dropped. It is kept in the return tuple for
          ONE forward-looking reason — slice 4's acknowledge verb needs
          exactly this list — so if that plan changes, this becomes dead
          and should go with it.
        - contested_ids: list of premise IDs sitting on an open
          contradiction (for the caller to auto-stamp
          metadata.built_on_contested when use_contested=True lets us
          proceed — the stamp is NEVER author-supplied, only ever written
          by this override path, so it can't be gamed/omitted).
    """
    tainted_premises = []
    contested_premises = []
    stale_premises = []
    stale_ids: list = []
    contested_ids: list = []
    for sid in supporting_ids:
        row = conn.execute(
            "SELECT status, is_current, superseded_by FROM nodes WHERE id = ?",
            (sid,),
        ).fetchone()
        if not row:
            continue
        # Cascade machine (#2013/#2009 slice 1): tainted_by/stale_by are no
        # longer read from metadata — they're derived from pending markers
        # in cascade_markers, uniform severity per root_op (slice-1 scope;
        # see _cascade_marker_severity's docstring). Reporting root_node
        # here matches TODAY's shipped semantics exactly: the pre-marker
        # code always wrote the cascade ROOT's id into tainted_by/stale_by
        # for every downstream node, never a closer intermediate — so this
        # is a like-for-like restatement (Borges, #2013 comment
        # 2026-08-13T19:39:45Z), not a behavior change.
        tainted_by, stale_by = _classify_pending_markers(conn, sid)

        # The premise itself may be the retracted or superseded node (not
        # just downstream of one) — the cascade markers only hit dependents.
        # Treat a directly-retracted premise as tainted; a directly-
        # superseded premise as stale with the replacement pulled from
        # the superseded_by column.
        if row["status"] == "retracted" and sid not in tainted_by:
            tainted_by.insert(0, sid)
        is_superseded_here = (
            row["is_current"] == 0
            and row["superseded_by"] is not None
            and row["status"] != "retracted"
        )
        # Case 2 is tracked SEPARATELY from case 1 (the marker list) rather
        # than folded into it. Before #2324 both were "stale" with one shared
        # guidance string, so conflating them cost nothing. Now the refusal
        # must name a route PER CASE — case 1 resolves by supersede/retract of
        # the premise itself, case 2 by citing the successor that already
        # exists — and a single merged list cannot say which applies.
        superseded_itself = bool(is_superseded_here)

        # Taint dominates unconditionally, so only compute contested/stale
        # when the premise isn't already tainted. But contested and stale
        # are NOT mutually exclusive with each other — a premise can be
        # BOTH superseded AND sitting on a still-open contradiction (e.g.
        # supersede fires on one side of a live dispute; the contradiction
        # isn't auto-resolved by that — issue #229's documented workflow).
        # Classifying one branch (via elif) silently drops the other's
        # signal, letting a premise slip past BLOCKED_STALE (or vice versa)
        # just because it also happened to be contested. Track both
        # independently so each applicable override is required on its own.
        open_ct_ids = [] if tainted_by else _open_contradiction_ids(conn, sid)

        if tainted_by:
            # #4727: roots whose pending retract marker on this premise came from the
            # one-time backfill of pre-machine retractions; their item names the event.
            backfill_events = {
                m["root_node"]: m["cascade_event"]
                for m in _pending_markers_for_node(conn, sid)
                if m["root_op"] == "retract"
                and m["cascade_event"].startswith("backfill:retract:")
            }
            retraction_info = []
            for rid in tainted_by:
                rrow = conn.execute(
                    "SELECT metadata FROM nodes WHERE id = ?", (rid,)
                ).fetchone()
                r_reason = None
                if rrow and rrow["metadata"]:
                    r_reason = _metadata_dict(rrow["metadata"]).get("retraction_reason")
                item = {
                    "retracted_by": rid,
                    "retraction_reason_excerpt": (r_reason or "")[:_WARNING_EXCERPT_LEN],
                }
                if rid in backfill_events:
                    item["cascade_event"] = backfill_events[rid]
                retraction_info.append(item)
            tainted_premises.append({
                "id": sid,
                "retracted_by": retraction_info,
            })
        else:
            if open_ct_ids:
                contested_premises.append({
                    "id": sid,
                    "open_contradictions": open_ct_ids,
                })
                contested_ids.append(sid)
            if stale_by or superseded_itself:
                replacement_info = []
                # Case 1 — sid is DOWNSTREAM of one or more supersedes and
                # carries their pending markers. Route: resolve sid itself.
                for old_id in stale_by:
                    drow = conn.execute(
                        "SELECT superseded_by FROM nodes WHERE id = ?", (old_id,)
                    ).fetchone()
                    replacement_info.append({
                        "case": "cascade_marker",
                        "superseded_id": old_id,
                        "replaced_by_id": drow["superseded_by"] if drow else None,
                        "route": (
                            f"a plain supersede/retract on {sid} is refused "
                            "while it carries pending cascade markers — read "
                            f"the frontier for {sid} (mode C) and adjudicate "
                            "each entry with engram_cascade_resolve instead."
                        ),
                        "next_call": f"engram_cascade_frontier(node_id={sid!r})",
                        # resolution_kind is the caller's adjudication choice —
                        # unknowable at refusal time (unlike the revision-verb
                        # refusals, which know their own kind). keyword=Ellipsis
                        # keeps the call-text parseable, unlike a bare `...`.
                        "then": f"engram_cascade_resolve(node_id={sid!r}, "
                                f"resolution_kind=...)",
                    })
                # Case 2 — sid IS the superseded node. No marker is ever
                # written here: the cascade walker seeds the superseded node
                # into `visited` so it cannot mark itself. The route needs no
                # machine at all, because the successor already exists.
                if superseded_itself:
                    replacement_info.append({
                        "case": "superseded_premise",
                        "superseded_id": sid,
                        "replaced_by_id": row["superseded_by"],
                        "route": (
                            f"cite the successor {row['superseded_by']} instead "
                            f"of {sid}. If the successor does not support your "
                            "derivation, that is information about the "
                            "derivation, not an obstacle to route around."
                        ),
                    })
                stale_premises.append({
                    "id": sid,
                    "stale_because": replacement_info,
                })
                stale_ids.append(sid)

    # Taint dominates — blocks regardless of any flag. Since #2324 that
    # is a weaker statement than it used to be: stale blocks regardless
    # too, and use_stale does nothing at all, so the only flag this line
    # is really overriding is use_contested.
    if tainted_premises:
        return ({
            "status": "blocked_tainted",
            "error": "BLOCKED_TAINTED: cannot derive from retracted or tainted premises.",
            "tainted_premises": tainted_premises,
            "guidance": (
                "Resolve taint before deriving: (1) drop the tainted premise, "
                "(2) re-derive on a replacement if the retracted upstream was "
                "superseded with a correction, (3) file a question with "
                "engram_ask if the conclusion's validity under the correction "
                "is non-obvious."
            ),
        }, stale_ids, contested_ids)

    # HARD block since #2324 — `use_stale` is gone as a semantic. Placed
    # ABOVE the contested check, which inverts the previous order and the
    # rationale that went with it ("a disputed claim is a more acute concern
    # than a merely-superseded one"). That rationale was written when stale
    # was the SOFT one; now stale is hard and contested is the only
    # remaining soft block, so reporting contested first would hand the
    # agent an override that cannot actually unblock the call — they would
    # set use_contested=True and walk straight into a wall nothing clears.
    # Hard blocks report first because they are the ones that decide the
    # outcome.
    if stale_premises:
        # #4421: a marked premise is resolved THROUGH engram_cascade_resolve (a plain supersede/retract on it is refused
        # while markers are pending; the per-premise `route` says so). Its allowed kinds are stated in the frontier
        # sentence's own words, computed with the function the resolver checks. engram_revision imports this module, so
        # it is imported at call time; if it cannot be, the guidance still routes through the cascade tools.
        _marked = [p["id"] for p in stale_premises
                   if any(b.get("case") == "cascade_marker" for b in p["stale_because"])]
        _eligible_text = ""
        if _marked:
            try:
                import engram_revision as _rev
                _eligible_text = (
                    " Allowed resolution_kind per marked premise: "
                    + "; ".join(
                        f"{sid}: {_rev._cascade_kinds_text(_rev._cascade_eligible_shapes(conn, sid)['eligible'])}"
                        for sid in _marked)
                    + ".")
            except Exception:  # pragma: no cover -- defensive: the route lines still carry the way
                _eligible_text = ""
        resp = {
            "status": "blocked_stale",
            "error": (
                "BLOCKED_STALE: premise(s) carry an unresolved cascade marker, "
                "or have themselves been superseded."
            ),
            "stale_premises": stale_premises,
            "guidance": (
                "This is a hard block — there is no override. Each entry in "
                "stale_premises carries a per-case `route`: a premise that "
                "carries a cascade marker is resolved through "
                "engram_cascade_resolve, after reading its frontier with "
                "engram_cascade_frontier(node_id=...)." + _eligible_text +
                " A premise that is itself superseded is resolved "
                "by citing its successor. Resolving the premise is the point — "
                "the old force-through let a derivation record a dependency on "
                "a claim its author already knew had moved."
            ),
        }
        if use_stale:
            resp["use_stale_retired"] = USE_STALE_RETIRED_NOTICE
        return (resp, stale_ids, contested_ids)

    # #1654 — a premise under an open, unresolved contradiction is a live
    # dispute, not (yet) a refutation. Block by default so new derivations
    # don't silently compound on contested ground; the override is a
    # deliberate, loudly-marked choice. This is now the ONLY soft block:
    # #2324 retired use_stale, but deliberately did NOT reach use_contested —
    # a contradiction is a dispute under adjudication, not a cascade
    # consequence, and nobody has ruled on it (commander's ruling
    # 2026-08-28, endorsing the distinction explicitly).
    if contested_premises and not use_contested:
        return ({
            "status": "blocked_contradicted",
            "error": "BLOCKED_CONTRADICTED: premise(s) sit on an open, unresolved contradiction.",
            "contested_premises": contested_premises,
            "guidance": (
                "Either resolve the contradiction first (engram_resolve against "
                "the ct_ node), or retry with use_contested=True if you're "
                "deliberately building on the contested side while the dispute "
                "is still open — writes a metadata.built_on_contested audit "
                "marker (auto-stamped, not author-supplied) so resolution "
                "pressure on the open contradiction stays measurable."
            ),
        }, stale_ids, contested_ids)


    return (None, stale_ids, contested_ids)


def _trace_evidence_roots(conn: sqlite3.Connection, node_id: str, max_depth: int = 4096) -> set:
    """Trace a node back to its evidence root(s) through citation edges.

    ``max_depth`` is a per-VISIT budget (decremented once per dequeued node),
    NOT a depth limit — the name is historical. Termination is already
    guaranteed by the ``visited`` set (each node is processed once over a
    finite reachable subgraph); the budget is only an anti-pathological cap.
    It was formerly 10, which silently TRUNCATED any premise whose evidence sat
    more than ~10 node-visits down a layered derivation spine, returning a
    partial or empty root set — the root cause of the #1186 multi_source
    false-positive. 4096 cannot truncate a real provenance graph.
    """
    visited = set()
    queue = [node_id]
    roots = set()

    while queue and max_depth > 0:
        max_depth -= 1
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)

        node = conn.execute("SELECT type FROM nodes WHERE id = ?", (current,)).fetchone()
        if not node:
            continue
        if node["type"] == "evidence":
            roots.add(current)
            continue

        # Follow citation edges backward. #2252 Stage 1.0b: walked-relation
        # set DERIVED from PROVENANCE_RELATIONS (the `provenance` flag in
        # EDGE_CLASSIFICATIONS) instead of hardcoded.
        # live_only=False (#3542): a provenance traversal toward the evidence
        # roots, not a cycle judge; it terminates by its visited set and budget.
        for _src, tgt, _rel in dag_edge_set(
                conn, _PROVENANCE_RELATIONS_SORTED, live_only=False,
                source_id=current):
            queue.append(tgt)

    return roots


# Default node budget for the cascade walks (see _walk_cascade_upstream).
_CASCADE_WALK_DEFAULT_BUDGET = 4096


class CascadeWalkTruncated(Exception):
    """Raised by ``_walk_cascade_upstream(strict=True)`` when the per-dequeue
    budget ran out while nodes were still queued (#2339): the walk did NOT
    reach every ancestor, so its result is not a complete ancestor set.

    ``visited``: nodes dequeued before the budget ran out.
    ``remaining_queue``: queued entries not yet visited at that point.
    """

    def __init__(self, visited: int, remaining_queue: int, budget: int = 0,
                 partial: set | None = None):
        self.visited = visited
        self.remaining_queue = remaining_queue
        self.budget = budget
        # What the walk collected before it was cut off — for a caller that
        # must still answer best-effort, flagged incomplete. Never a result.
        self.partial = set(partial) if partial is not None else set()
        super().__init__(
            f"cascade upstream walk truncated: budget {budget} exhausted after "
            f"{visited} node(s) with {remaining_queue} still queued"
        )


_WALK_EXHAUSTED = object()  # sentinel: a node's child iterator is used up


def _walk_cascade_downstream(conn, node_id, *, visited, on_live_node):
    """Walk downstream from node_id following engram_core.CASCADE_RELATIONS
    edges (the relations whose EDGE_CLASSIFICATIONS entry sets cascade=True —
    today derives_from and acknowledged_derives_from, the latter
    cascade-bearing by design per #2013 §12.5; the constant is the source of
    truth, not this list). supported_by lost its cascade flag in #2252
    Stage 1.3, and the W6 pairing edge predicted_by was minted cascade:False
    from the start, so neither ever reaches this walk. Visits each
    downstream node at most once. For each live
    claim-bearing node visited, calls on_live_node(node) — the caller
    decides what to write. Stops cascade at retracted/superseded nodes
    (node not is_current) AND at any non-claim-bearing (NCB) node — an NCB
    node has no claim to re-adjudicate, so cascade reaching it accomplishes
    nothing (#2252 W0). Cornerstones/lessons are the vote-accumulator
    *instance* of this rule, not the rule itself.

    Visit pattern (Lei 2026-05-28): visited check is at the top of the call,
    BEFORE on_live_node fires. This guarantees on_live_node fires exactly
    once per downstream node regardless of how many paths reach it. The
    caller seeds the cascade root into `visited` before calling so the root
    isn't re-processed.

    Promoted from engram_revision (#4727) so a migration rung in this module
    can run the same walk; engram_revision binds its old name to this one.
    Callers starting from a ROOT use _walk_cascade_from_root, not this.

    Iterative since #4823: it used to recurse once per derivation level, so a
    chain deeper than the interpreter's recursion limit raised RecursionError
    in a live retraction and in migration rung 11. It is the same preorder with
    an explicit stack of child iterators: each dependent is explored fully
    before the next, the visited check runs when a node is taken, and a node's
    child list is built right after its on_live_node call, as before, so a
    callback that writes cannot reorder anything. The visit sequence is pinned
    against a copy of the recursive walk in
    tests/test_cascade_walk_iterative_4823.py.
    """
    stack = [iter((node_id,))]
    while stack:
        current = next(stack[-1], _WALK_EXHAUSTED)
        if current is _WALK_EXHAUSTED:
            stack.pop()
            continue
        if current in visited:
            continue
        visited.add(current)

        node = conn.execute(
            "SELECT id, type, claim, metadata FROM nodes "
            "WHERE id = ? AND is_current = 1",
            (current,),
        ).fetchone()
        if not node:
            continue  # retracted/superseded — stop cascade (parity with old _flag_stale)
        if not _is_claim_bearing(node["type"]):
            continue  # NCB: no claim to re-adjudicate, so nothing to taint (#2252 W0)

        on_live_node(node)

        stack.append(iter([dep_id for dep_id, _tgt, _rel in dag_edge_set(
            conn, _CASCADE_RELATIONS_SORTED, target_id=current)]))


def _walk_cascade_from_root(conn, root_id, *, on_live_node, extra_visited=()):
    """THE cascade walk from a root (#4727): every live claim-bearing node
    downstream of ``root_id`` over CASCADE_RELATIONS, each handed once to
    ``on_live_node``. Two steps, and both are the walk:

    1. the root's DIRECT dependents, with ``live_only=False`` — the root has
       usually just stopped being live (a retract / supersede root), so its
       own edges are provenance by construction (#3542), and the default
       live-only set would drop them;
    2. ``_walk_cascade_downstream`` on each, with the root (and
       ``extra_visited``, e.g. a supersede's replacement) seeded into
       ``visited`` so neither is processed.

    Calling ``_walk_cascade_downstream`` on the root itself with the root
    seeded marks nothing (it returns at the visited check), which is why
    every caller goes through this one helper instead of restating the two
    steps. Chosen over a rung-local copy: a second copy of a shape this easy
    to get wrong is the larger risk.
    """
    visited = {root_id, *extra_visited}
    for dep_id, _t, _r in dag_edge_set(
            conn, _CASCADE_RELATIONS_SORTED, live_only=False,
            target_id=root_id):
        _walk_cascade_downstream(conn, dep_id,
                                 visited=visited, on_live_node=on_live_node)


def _walk_cascade_upstream(
    conn: sqlite3.Connection,
    node_id: str,
    *,
    collect_if,
    descend_if,
    max_depth: int = _CASCADE_WALK_DEFAULT_BUDGET,
    strict: bool = False,
) -> set:
    """Shared upstream (premise-direction) walk over ``CASCADE_RELATIONS``:
    follows each visited node's own outgoing cascade edges back toward its
    origins. Mirrors ``_walk_cascade_downstream``'s shape
    (visited-set dedup, caller-supplied per-node decision) for the inverse
    direction — that walker finds who
    DEPENDS ON a node (``target_id = node_id``); this one finds what a node
    DEPENDS ON (``source_id = node_id``).

    For every node reached (starting at ``node_id`` itself), ``collect_if(row)``
    decides whether to add it to the returned set, and ``descend_if(row)``
    decides whether to continue the walk past it (query its own outgoing
    ``CASCADE_RELATIONS`` edges). Both receive the node's ``(id, type)`` row.
    A dangling/missing node is skipped without collecting or descending.

    ``visited`` dedup happens before either predicate runs, so a node already
    reached (via any path) is neither re-collected nor re-descended —
    ``collect_if``/``descend_if`` fire at most once per node, same guarantee
    ``_walk_cascade_downstream`` documents for ``on_live_node``.

    Two shapes in use:
      - **Leaf-trace** (``_trace_observation_leaves``, below): ``collect_if`` /
        ``descend_if`` = is-observation / is-not-observation — terminates AT
        each observation, reproducing the walk's historical
        ``{derives_from, supported_by}``-enumerated behavior observably (the
        walked relation set itself is narrower now — see that function's
        docstring for the #2298 doctrine this supersedes).
      - **Full ancestor set** (``collect_if=descend_if=lambda row: True``):
        the raw transitive closure via ``CASCADE_RELATIONS`` — the shape
        the #2013 cascade machine's mode-C travel (``ancestors(X) ∩
        pending``) filters down to a pending-marker subset once the marker
        table lands (slice 1). That intersection is NOT built here — it is
        the #2013 slice-3 row (derived reads: frontier, ``ancestors(X) ∩
        pending``) — this function only supplies the shared ``ancestors(X)``
        primitive both callers walk with, per #2298 §2's "one traversal, two
        filters" unification. See ``tests/test_cascade_derived_sets.py``.

    Cost, inherited unchanged from the pre-#2298 ``_trace_observation_leaves``
    (not a regression here, but worth flagging for the full-ancestor-set
    consumer above, which may walk far larger subgraphs than a single leaf
    trace): one SQL query per visited node, and ``queue.pop(0)`` on a plain
    Python list is O(n) per dequeue. Fine at leaf-trace scale; worth
    revisiting (indexed deque, batched node lookups) if slice-3's
    ``ancestors(X)`` runs hot over large subgraphs.

    **``max_depth`` is a node budget, not a depth limit, and exhausting it is
    not the same as finishing (#2339).** Exhaustion = the budget ran out
    while the queue still held a node NOT yet visited; a walk whose queue is
    empty, or holds only already-visited duplicates (a diamond's second path
    to a node), when the budget hits 0 is complete. A caller whose correctness needs
    the COMPLETE set (``engram_revision._cascade_blocked``) passes
    ``strict=True`` and gets ``CascadeWalkTruncated`` instead of a quietly
    understated set. ``strict=False`` (the default, best-effort consumers)
    keeps the historical return value but writes one line to stderr (never
    stdout: MCP stdio) so the truncation is at least visible.
    """
    visited: set = set()
    queue = [node_id]
    collected: set = set()
    budget = max_depth

    while queue and max_depth > 0:
        max_depth -= 1
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)

        node = conn.execute("SELECT id, type FROM nodes WHERE id = ?", (current,)).fetchone()
        if not node:
            continue

        if collect_if(node):
            collected.add(current)
        if not descend_if(node):
            continue

        # live_only=False (#3542 ruling): this is a provenance traversal, not
        # a cycle judge. The cascade frontier must see a pending ancestor
        # through a superseded intermediate (test_cascade_frontier::
        # test_transitive_catches_out_of_order_...). It terminates by its
        # visited set and budget (#2339), not by liveness.
        for _src, tgt, _rel in dag_edge_set(
                conn, _CASCADE_RELATIONS_SORTED, live_only=False,
                source_id=current):
            queue.append(tgt)

    # Truncated iff the budget is out AND the queue still holds a node never
    # visited. Entries that are already-visited duplicates (a diamond's
    # second path to a node) are a complete walk, not a truncated one.
    unvisited_left = sum(1 for q in queue if q not in visited)
    if unvisited_left:
        if strict:
            raise CascadeWalkTruncated(
                len(visited), unvisited_left, budget, partial=collected
            )
        print(
            f"[_walk_cascade_upstream] WARNING: node budget {budget} exhausted "
            f"after {len(visited)} node(s) with {unvisited_left} unvisited still queued; "
            f"the returned set is incomplete (#2339)",
            file=sys.stderr,
        )

    return collected


def _trace_observation_leaves(
    conn: sqlite3.Connection, node_id: str, max_depth: int = 4096
) -> set:
    """Trace a node back to the OBSERVATION leaves it rests on.

    Walks the premise spine backward via ``_walk_cascade_upstream`` and
    collects nodes of ``type LIKE 'observation_%'`` — the layer where the
    standpoint axes (author/collection/lineage) and ``quote_type``/``fs_class``
    actually live. Terminates AT each observation: it does NOT descend past an
    observation into its own ``cites``→evidence hops, because evidence nodes
    carry neither standpoint nor quote_type (descending would lose the data).
    If the start node is itself an observation, returns ``{node_id}``.

    Why not ``_trace_evidence_roots``: that returns ``type == 'evidence'`` roots,
    which carry no standpoint/quote_type — aggregating standpoint or F-S over
    those yields all-None/all-unknown and the block silently never fires on a
    layered derivation (whose direct premises are themselves derivations).
    The standpoint/F-S leaves are observations, one layer up from evidence.
    (Ariadne #49 — the prior ``_trace_evidence_roots`` reuse was the wrong layer.)

    ``max_depth`` semantics (decremented per dequeued node, NOT a depth limit;
    termination guaranteed by the walk's own visited-set) are inherited from
    ``_walk_cascade_upstream`` unchanged, preserving the #1186 raised budget:
    at the former 10 a deep derivation spine truncated the leaf set, which on
    this (all-or-omit-gated) consumer caused silent under-credit rather than a
    false-positive, but is the same latent defect.

    **Edge set: derives from ``CASCADE_RELATIONS``, not hand-enumerated
    (#2298, ruled 2026-08-28) — this SUPERSEDES the #2252 Stage 1.0b / #2255
    "leave enumerated" doctrine for this walk specifically.** #2255 argued
    "what counts as a premise" and "does taint propagate here" were different
    questions that only coincidentally shared a tuple, and that deriving one
    from the other would let a future ``cascade``-flag change silently
    redefine premise-hood. Lei's #2298 ruling (aware of that doctrine, per
    Kepler's #2298 comment) is that post-partition the two questions are the
    SAME one by construction: a node's evidential lineage is exactly its
    cascade ancestry, so "premise" should derive from ``cascade``, not merely
    coincide with it. ``supported_by`` drops out of the walked set as a
    consequence (``CASCADE_RELATIONS`` no longer contains it — see that constant
    for the current members) — behavior-preserving today, though the reason is
    about the edge's SOURCE, not its target (reviewer-fairy catch, PR #2329:
    an earlier draft of this note wrongly reasoned from the target side).
    Every ``supported_by`` edge is minted with a cornerstone or lesson as its
    SOURCE (``engram_cornerstone.py``'s ``add_cornerstone``/exemplar wiring;
    the person-supersede migration in ``engram_revision.py``) — its target
    can be an observation, a derivation, a prior cornerstone, or even a
    person, so "exemplar" is not a target-type guarantee. What actually
    matters: cornerstone/lesson are NON-claim-bearing, and ``engram_derive``
    rejects non-claim-bearing ``supporting_ids`` (``engram_derive.py``'s
    claim-bearing check), so no ``derives_from`` edge can ever TARGET a
    cornerstone/lesson. Since this walk only ever visits claim-bearing nodes
    reached via ``derives_from``, it can never land on a cornerstone/lesson
    to descend into its own outgoing ``supported_by`` edges — regardless of
    what those edges point at. Independently re-verified against source, not
    just the issue's own claim, before this landed.
    ``CITATION_SUPPORT_RELATIONS`` (the citation-coverage constant) is
    UNCHANGED and stays hand-enumerated per #2298 §1 — that is a genuinely
    different question (health-metric semantics), not this one.
    """
    return _walk_cascade_upstream(
        conn,
        node_id,
        collect_if=lambda row: row["type"].startswith("observation"),
        descend_if=lambda row: not row["type"].startswith("observation"),
        max_depth=max_depth,
    )


_LINEAGE_RE = re.compile(r"[a-z0-9_-]+:[a-z0-9._-]+")

# Once-per-process sentinel: ensures the malformed-self_lineage warning fires
# at most once, even if _self_lineage() is called on every observation (#960).
_self_lineage_warned: bool = False


def _self_lineage() -> str:
    """The install's own training lineage (provider:family) from config.json's
    'self_lineage' key; '' if unset or malformed (fail-closed).

    Used by null=self (D1 §2, Borges #721): an unmarked observation is the
    filer's own lineage by convention. Read-time only — never written to the
    standpoint_lineage column, so the actionability gate (_graph_lineage_count)
    still counts only explicitly-marked lineages. Returns '' on any error or
    if the value does not match provider:family format — safe degradation: null=self
    does not engage and the gate stays closed, same as pre-feature behavior
    (Luria's #723 deployment note). Fail-closed is critical: a malformed value
    would hash into a different cluster than correctly-marked same-lineage
    premises, producing false diversity and suppressing ⚠⚠ (Mira #750)."""
    global _self_lineage_warned
    try:
        cfg = _config_io.read_config_json(CONFIG_PATH)
        val = (cfg.get("self_lineage") or "").strip()
        if val and not _LINEAGE_RE.fullmatch(val):
            if not _self_lineage_warned:
                _self_lineage_warned = True
                logging.getLogger(__name__).warning(
                    "self_lineage config value %r is malformed — expected "
                    "provider:family (e.g. 'anthropic:opus'); "
                    "ignoring and treating as unset (fail-closed, #960).",
                    val,
                )
            return ""
        return val
    except Exception:
        return ""


def model_id_to_lineage(model_id: str) -> str:
    """Map a harness model id to ``provider:family`` (e.g. ``anthropic:fable``);
    ``""`` when the id does not map.

    This is the code form of the model-identity gate's prose mapping in
    ``templates/components/model-identity-gate.md`` ("map the model tag to its
    family, compare against ``self_lineage``"): the gate stays a discipline,
    this helper only reads. Built on ``engram_trust._parse_model_id`` (not a
    second parser): a ``[...]`` suffix such as ``claude-opus-4-7[1m]`` is
    stripped first, the parser must report a provider and either a ``claude-``
    family or an exact id in ``engram_trust._NON_CLAUDE_MODEL_TABLE`` (#3922,
    e.g. ``gpt-6.1-sol`` -> ``openai:gpt``; no prefix/regex rule), and the
    result must satisfy ``_LINEAGE_RE``. Fail-closed like
    ``_self_lineage()``: anything else is ``""``, never a guess.
    """
    if not isinstance(model_id, str):
        return ""
    # Lazy import: engram_trust imports engram_core at module level.
    from engram_trust import _NON_CLAUDE_MODEL_TABLE, _parse_model_id

    mid = re.sub(r"\[[^\]]*\]\s*$", "", model_id.strip()).strip()
    if not mid:
        return ""
    parsed = _parse_model_id(mid)
    family = parsed.get("family", "")
    if not parsed.get("provider"):
        return ""
    if mid in _NON_CLAUDE_MODEL_TABLE:
        # #3922: explicit supported-model table; family is already bare.
        value = f"{parsed['provider']}:{family}"
    elif family.startswith("claude-"):
        value = f"{parsed['provider']}:{family[len('claude-'):]}"
    else:
        return ""
    return value if _LINEAGE_RE.fullmatch(value) else ""


def _standpoint_cluster_key(
    conn: sqlite3.Connection, node_id: str
) -> dict | None:
    """Return per-axis cluster keys for a node's standpoint fields.

    Returns {"author": sha256(author)[:12] | None, "collection": sha256(collection)[:12] | None,
    "lineage": sha256(lineage)[:12] | None, "architecture": sha256(architecture)[:12] | None}.
    Returns None if no standpoint field is set (can't distinguish from 'no data').

    Note: standpoint_override_tag is annotation-only — it is NOT included in
    cluster-key computation. It feeds the diagnostic prompt; a node with only
    an override_tag set returns None here (treated as no standpoint data).
    standpoint_override_tag will serve as the entry point for platform/env/locale
    data until v3 makes those axes first-class.

    standpoint_architecture is an optional enum field tracking cognitive
    architecture diversity (transformer, human, etc.). No null=self fallback —
    an unset architecture is truly unknown, not synthesized.
    """
    row = conn.execute(
        "SELECT standpoint_author_id, standpoint_collection_id, standpoint_lineage, "
        "standpoint_architecture "
        "FROM nodes WHERE id = ?",
        (node_id,),
    ).fetchone()
    if not row:
        return None
    author = (row["standpoint_author_id"] or "").strip()
    collection = (row["standpoint_collection_id"] or "").strip()
    lineage = (row["standpoint_lineage"] or "").strip()
    architecture = (row["standpoint_architecture"] or "").strip()
    # null=self at the lineage axis (D1 §2 — Borges #721): an unmarked
    # observation is the filer's OWN training lineage by convention. Fall back
    # to config self_lineage so own-unmarked premises make the gate fire.
    # Lineage axis ONLY — do NOT synthesize author/collection/architecture (the
    # agent asserted none of those). DB column stays NULL (read-time synthesis),
    # so _graph_lineage_count still counts only explicitly-marked lineages
    # (Luria's #723 sign-off: actionability gate unaffected).
    if not lineage:
        lineage = _self_lineage()
    if not author and not collection and not lineage and not architecture:
        return None
    return {
        "author": hashlib.sha256(author.encode()).hexdigest()[:12] if author else None,
        "collection": hashlib.sha256(collection.encode()).hexdigest()[:12] if collection else None,
        "lineage": hashlib.sha256(lineage.encode()).hexdigest()[:12] if lineage else None,
        "architecture": hashlib.sha256(architecture.encode()).hexdigest()[:12] if architecture else None,
    }


def _graph_lineage_count(conn: sqlite3.Connection) -> int:
    """Distinct non-null standpoint_lineage values across the graph.

    The v3 actionability gate for the standalone lineage ⚠: the warning's
    remedy ("add cross-lineage support") is only available when a
    cross-lineage premise is actually citable, which the gate reads from
    GRAPH STATE, not install topology/config — a solo install that records
    cross-lineage-sourced observations has earned the ⚠; a graph whose
    recorded claims all share one lineage has not. Self-adjusting: the first recorded
    cross-lineage claim flips the axis live.
    """
    # Two filters ENFORCE the docstring's "citable claim-bearing premise" domain
    # (rather than assert it), so the gate counts only rows that can actually be
    # cited as a cross-lineage premise:
    #   (1) is_current = 1 (Mira #48): a retracted/superseded node is not citable.
    #   (2) type LIKE 'observation_%' (Mira #954): standpoint_lineage is a
    #       SOURCE-provenance field, set only via the observation write path
    #       (engram_observation.py) — derivations/goals/etc. take no standpoint and
    #       are not citable cross-lineage premises, so a non-observation row
    #       carrying a stray lineage value must not activate the gate. We match
    #       the whole observation FAMILY by prefix rather than a hand-list of
    #       specific types: today the family is {observation_factual,
    #       observation_predictive} (both written by the same observation path and
    #       both citable premises), and a hand-list 'observation_factual' silently
    #       UNDER-counts predictive rows and re-opens this gap on every new
    #       observation_* type. The prefix predicate covers new family members by
    #       default — the growing-family guard closing form (glob the family, never
    #       a hand-maintained positive list), applied here because this exact gap
    #       has recurred three times (is_current, then type, then type-incomplete).
    row = conn.execute(
        "SELECT COUNT(DISTINCT standpoint_lineage) AS c FROM nodes "
        "WHERE is_current = 1 "
        "  AND type LIKE 'observation_%' "
        "  AND standpoint_lineage IS NOT NULL AND TRIM(standpoint_lineage) != ''"
    ).fetchone()
    return row["c"] if row else 0


# Phase-1 F-S proxy prior (D1: quote_type is the DEFAULT/prior, demoted the
# moment the real F-S field exists). Middle quote_types (official_statement,
# attributed_analysis, unnamed_source) deliberately map to "unknown" — they
# are quote-checkable, not re-executable, and the prior should not overclaim.
_FS_PROXY_MAP = {
    "hard_data": "re-executable",
    "editorial": "frozen",
    "personal_communication": "frozen",
}


def _node_fs_class(conn: sqlite3.Connection, node_id: str) -> tuple[str, str]:
    """Return (fs_class, source) for a node's falsification-sensitivity.

    fs_class: "re-executable" | "frozen" | "unknown"
    source:   "proxy:quote_type" (Phase-1 default) | "field" (Phase-2 real field)

    Phase-1/Phase-2 contract seam (standpoint v3 design §4.2): Phase 1 derives
    a proxy from quote_type at READ TIME — never persisted, so Phase 2's real
    F-S field cannot collide with stale proxy data and needs no migration.
    Phase 2 swaps these internals to read the field; no caller changes.
    Surfaced text must always carry the proxy label while source is a proxy
    (never present a default as a measurement).
    """
    row = conn.execute(
        "SELECT fs_class, quote_type FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if not row:
        return ("unknown", "proxy:quote_type")
    # Phase-2 path: native field present
    if row["fs_class"] in ("re-executable", "frozen"):
        return (row["fs_class"], "field")
    # Phase-1 fallback: derive from quote_type proxy
    if not row["quote_type"]:
        return ("unknown", "proxy:quote_type")
    return (_FS_PROXY_MAP.get(row["quote_type"], "unknown"), "proxy:quote_type")


def _prediction_resolved(conn: sqlite3.Connection, leaf_id: str) -> bool:
    """Whether a predictive observation's event has been adjudicated by reality.

    Phase-1: conservatively False — a prediction does not anchor until reality
    closes it, and the substrate has no resolution field yet (predicted_event /
    resolution_timeframe are descriptive only). Phase-2 can swap in a real
    resolution check with no caller change. (Component D — Borges #721.)"""
    return False


def _leaf_verified(conn: sqlite3.Connection, leaf_id: str) -> bool:
    """State-3 (reality-VERIFIED) proxy for an observation leaf (D1 §5,
    Component D — Borges #721/#730).

    verifi-ABILITY (state-2) is NOT enough — Lei's verifiable≠verified axis.
    ONLY the claim's content-type earns state-3: hard_data (measured / observed
    event) or official_statement (publicly-checkable record). A file:// quote-
    check is quote-PROVENANCE, not claim-reality-grounding — Lei's ruling: "you
    can verify my quote in the chat log, but it doesn't make the statement more
    true" — so there is deliberately NO file:// branch; an accurately-quoted
    opinion (personal_communication / editorial) stays state-2. Fully
    determinate (no unknown bucket), so the ⚠⚠ composite drops its n_unknown
    honesty floor (Luria #723)."""
    row = conn.execute(
        "SELECT type, quote_type FROM nodes WHERE id = ?", (leaf_id,)
    ).fetchone()
    if not row:
        return False
    # Predictive: unverified until the predicted event resolves — regardless of
    # quote_type (an official statement about a FUTURE event is still a
    # prediction, not reality-closure).
    if row["type"] == "observation_predictive" and not _prediction_resolved(conn, leaf_id):
        return False
    return row["quote_type"] in ("hard_data", "official_statement")


def _validate_reasoning_structure(
    conn: sqlite3.Connection,
    reasoning_type: str,
    premise_ids: list[str],
) -> list[str]:
    """Validate structural requirements for a reasoning type.

    Returns a list of warning strings. Empty list = all checks passed.
    Warnings don't block creation but are returned to the agent so it can
    reconsider its classification.
    """
    warnings = []
    spec = REASONING_STRUCTURE.get(reasoning_type)
    if not spec:
        return warnings

    n = len(premise_ids)

    # Check premise count
    if n < spec["min_premises"]:
        warnings.append(
            f"Reasoning type '{reasoning_type}' typically requires at least "
            f"{spec['min_premises']} premise(s), but {n} provided. "
            f"Consider whether this is the right reasoning type."
        )
    if spec["max_premises"] is not None and n > spec["max_premises"]:
        warnings.append(
            f"Reasoning type '{reasoning_type}' typically has at most "
            f"{spec['max_premises']} premise(s), but {n} provided. "
            f"Consider whether a different reasoning type fits better."
        )

    # Check multi-source requirement (for corroboration/generalization/consensus)
    if spec.get("multi_source") and n >= 2:
        evidence_roots = {}
        for pid in premise_ids:
            roots = _trace_evidence_roots(conn, pid)
            evidence_roots[pid] = roots

        all_roots = set()
        for roots in evidence_roots.values():
            all_roots.update(roots)

        # Judge same-source over the ROOTED SUBSET (Aleph, #1188 colleague
        # review): warn only when >= 2 premises actually RESOLVED evidence roots
        # AND those roots collapse to a single shared one. Rootless premises (an
        # axiom cited as support, or — pre-#1186 — a budget-truncated trace)
        # contribute nothing to all_roots and are EXCLUDED from the judgment,
        # never allowed to veto it. This closes both failure modes:
        #   * old `len(all_roots) <= 1` fired on the len==0 case → false-flagged
        #     genuinely-disjoint premises as same-source (#1186);
        #   * a blunt all-or-omit `all(rooted)` would let a single rootless
        #     premise SUPPRESS a real same-source warning among the others
        #     (the false-negative — e.g. [ob_A->ev1, ob_B->ev1, ax_C]).
        # (rooted premises' roots == all_roots, since rootless add the empty set.)
        rooted_count = sum(1 for r in evidence_roots.values() if r)
        if rooted_count >= 2 and len(all_roots) == 1:
            warnings.append(
                f"Reasoning type '{reasoning_type}' requires independent sources, "
                f"but all premises trace back to the same evidence node. "
                f"Multiple observations from the same source are not independent — "
                f"consider 'deductive_hypothetical_syllogism' or 'inductive_causal' instead."
            )

        # Register disclosure (issue #933): name the mechanical check that RAN
        # — whether it passed or failed (its pass/fail is conveyed by the
        # presence/absence of the same-evidence warning above). Without this
        # line a clean pass reads as full premise-quality coverage. Per the
        # class-5 two-layer lesson: a detector's silence must be
        # distinguishable from a detector that never looked.
        warnings.append(
            "CHECKED (mechanical): same-evidence-root cluster across premises."
        )

    # Standpoint uniformity check — advisory for ALL derivations with 1+ premises.
    # Extended from n >= 2 to n >= 1 (#958): chains of single-premise derivations
    # (dv←dv←dv←ob) previously escaped the F-S and ⚠⚠ checks at every level.
    # STANDPOINT axis reports for n_leaves=1 are trivially uniform but technically
    # correct; F-S and ⚠⚠ are the primary signals for the single-premise case.
    #
    # Implementation note: standpoint_author_id / standpoint_collection_id are
    # filed on observation (premise) nodes, not on evidence nodes. We trace
    # evidence roots to determine whether premises share the same source for the
    # multi_source check above, but the standpoint cluster key is derived from
    # the premise nodes themselves (where the standpoint data actually lives).
    if n >= 1:
        # Closure-walk to OBSERVATION leaves: standpoint (author/collection/
        # lineage) + quote_type/fs_class live on observation nodes — NOT on the
        # direct premises (which may themselves be derivations) and NOT on the
        # evidence roots. For a layered derivation the direct premises are
        # derivations → no standpoint, fs=unknown → the block would silently
        # never fire. Aggregate standpoint + F-S over the observation_% leaves at
        # the bottom of the derives_from/supported_by spine. (Ariadne #49 — the
        # prior _trace_evidence_roots reuse was the wrong layer: it returns ev_
        # roots, which carry neither standpoint nor quote_type.)
        obs_leaves = sorted(
            {leaf for pid in premise_ids
             for leaf in _trace_observation_leaves(conn, pid)}
        )
        n_leaves = len(obs_leaves)

        # Set by the lineage-axis block when all leaves carry lineage data and
        # share one cluster; consumed by the ⚠⚠ composite (now in the sibling
        # FALSIFICATION block). Initialized here so the F-S block can read it
        # even when the standpoint block is skipped.
        lineage_uniform = False

        # n_verified: hoisted above BOTH sibling blocks (single call site, two
        # consumers — Borges) so the STANDPOINT base line can report the same
        # reality-verified count the FALSIFICATION `⚠⚠ unverified + uniform`
        # composite already reads below. None when obs_leaves is empty — an
        # honesty floor: a printed "0/0" would read as "nothing verified"
        # when it actually means "not applicable", so downstream consumers
        # must treat None as "omit", not coerce it to 0.
        # Computed unconditionally whenever obs_leaves is non-empty, even on
        # paths where neither consumer ends up rendering it (e.g. the
        # mixed-axis "partially unchecked" STANDPOINT variant, or ⚠⚠ never
        # firing) — accepted tradeoff, bounded by leaf count (typically
        # small), for having the value ready for both sibling blocks.
        n_verified = (
            sum(1 for leaf in obs_leaves if _leaf_verified(conn, leaf))
            if obs_leaves else None
        )

        # --- STANDPOINT block: gated on all leaves carrying standpoint data ---
        if obs_leaves:
            axis_keys = [_standpoint_cluster_key(conn, lid) for lid in obs_leaves]
            if all(k is not None for k in axis_keys):
                # All premises have standpoint data — report per axis so
                # author-diverse/collection-uniform can't hide behind the combined key.
                def _axis_label(vals):
                    # All-or-omit: if ANY premise has None for this axis, the
                    # axis is partially tracked — omitting prevents asserting
                    # uniformity from a single premise's data.
                    if None in vals:
                        return None
                    n_clusters = len(vals)
                    unit = "cluster" if n_clusters == 1 else "clusters"
                    verdict = "diverse" if n_clusters > 1 else "⚠ uniform"
                    return f"{n_clusters} {unit} / {n_leaves} leaves ({verdict})"

                parts = []
                author_lbl = _axis_label({k["author"] for k in axis_keys})
                collection_lbl = _axis_label({k["collection"] for k in axis_keys})
                if author_lbl:
                    parts.append(f"author: {author_lbl}")
                if collection_lbl:
                    parts.append(f"collection: {collection_lbl}")

                # Lineage axis (v3): same all-or-omit guard as the other axes,
                # but the UNIFORM verdict carries an actionability gate — the
                # standalone ⚠ renders only when the graph itself demonstrates
                # >= 2 distinct lineage values (a cross-lineage premise is
                # actually citable). Otherwise informational, teaching the
                # enable-path (a warning must point to an available action).
                lineage_vals = {k["lineage"] for k in axis_keys}
                if None not in lineage_vals:
                    if len(lineage_vals) > 1:
                        parts.append(f"lineage: {len(lineage_vals)} clusters / {n_leaves} leaves (diverse)")
                    else:
                        lineage_uniform = True
                        if _graph_lineage_count(conn) >= 2:
                            parts.append(
                                f"lineage: 1 cluster / {n_leaves} leaves (⚠ uniform — shared training "
                                f"lineage; zero independent corroboration on "
                                f"substrate-prior bias)"
                            )
                        # else: single-lineage graph — emit NO standalone line.
                        # null=self (Component A) makes lineage uniform on EVERY
                        # own derivation, so the old informational line would fire
                        # constantly = the per-derivation fatigue Lei's precision
                        # gate forbids (Borges #721). The ⚠⚠ composite carries the
                        # only actionable signal here (when zero-verified).

                    # Layer-2 check (#1289): inductive_generalization requires
                    # >= 2 INDEPENDENT cross-lineage instances — the hypothesis-
                    # author's own lineage is the variance source and cannot
                    # simultaneously serve as independent corroboration.
                    # lineage_vals holds sha256[:12] hashes (from
                    # _standpoint_cluster_key), so self_lin must be hashed
                    # to the same form before the set-difference.
                    # Only fires when the graph has >= 2 distinct lineages
                    # (warning must point to an available action).
                    if reasoning_type == "inductive_generalization":
                        self_lin = _self_lineage()
                        self_lin_hash = (
                            hashlib.sha256(self_lin.encode()).hexdigest()[:12]
                            if self_lin else None
                        )
                        independent = (
                            lineage_vals - {self_lin_hash}
                            if self_lin_hash else lineage_vals
                        )
                        # Count observation leaves with a cross-lineage (non-author) lineage hash.
                        cross_lin_set = {self_lin_hash} if self_lin_hash else set()
                        n_cross_leaves = sum(
                            1 for k in axis_keys
                            if k.get("lineage") is not None
                            and k.get("lineage") not in cross_lin_set
                        )
                        if len(independent) < 2 and _graph_lineage_count(conn) >= 2:
                            parts.append(
                                f"⚠ inductive_generalization: independent cross-lineage instances "
                                f"(excluding hypothesis-author lineage '{self_lin}') = {len(independent)}; "
                                f"{n_cross_leaves} of {n_leaves} leaves cross-lineage — add a "
                                f"cross-lineage observation, use a weaker reasoning type "
                                f"(inductive_analogy or abductive_best_explanation), or proceed "
                                f"and say why in logical_chain"
                            )

                # Architecture axis: collect raw enum values directly from DB
                # so we can render the actual architecture name in warnings.
                # Separate from axis_keys (which holds hashes) — raw values
                # are needed to name the specific family in the Class A warning.
                # No null=self — an unset architecture is genuinely unknown.
                # All-or-omit: collect every leaf's value (None if unset), then
                # emit only when every leaf has data (mirrors _axis_label guard).
                arch_raw_list = []
                for lid in obs_leaves:
                    arch_row = conn.execute(
                        "SELECT standpoint_architecture FROM nodes WHERE id = ?",
                        (lid,),
                    ).fetchone()
                    val = (
                        arch_row["standpoint_architecture"].strip().lower()
                        if (arch_row and arch_row["standpoint_architecture"])
                        else None
                    )
                    arch_raw_list.append(val)
                if arch_raw_list and None not in arch_raw_list:
                    arch_set = set(arch_raw_list)
                    if len(arch_set) > 1:
                        parts.append(
                            f"architecture: {len(arch_set)} families (diverse)"
                        )
                    else:
                        arch_name = next(iter(arch_set))
                        parts.append(
                            f"architecture: 1 family"
                            f" (⚠ single-family (all {arch_name})"
                            f" — Class A exposure elevated)"
                        )
                # Partial coverage or no data: emit nothing (all-or-omit).

                # parts may be empty if all axes have partial coverage across
                # premises — the guard is load-bearing in the mixed-axis case.
                # Detect genuine mixed-axis partial coverage: at least one leaf
                # has data AND at least one leaf lacks data for the same axis.
                # Lineage excluded — null=self means it is never partially tracked;
                # suppression by the actionability gate (uniform, single-lineage
                # graph) is intentional and should produce silence, not a notice.
                has_partial_author = (
                    any(k["author"] is not None for k in axis_keys)
                    and any(k["author"] is None for k in axis_keys)
                )
                has_partial_collection = (
                    any(k["collection"] is not None for k in axis_keys)
                    and any(k["collection"] is None for k in axis_keys)
                )
                has_partial_arch = (
                    any(r is not None for r in arch_raw_list)
                    and any(r is None for r in arch_raw_list)
                )
                if parts:
                    # Verification-aware base line (gap closed alongside the
                    # already-verification-aware ⚠⚠ composite below): report
                    # the same n_verified/n_leaves count so a reader can see at
                    # a glance whether the reported uniformity rests on
                    # reality-verified measurements or on pure testimony.
                    # Honesty floor: n_verified is None only when obs_leaves is
                    # empty, which cannot happen inside this obs_leaves-gated
                    # block — but the guard is kept explicit rather than
                    # assumed, so a "0/0" never prints.
                    verified_suffix = (
                        f" · {n_verified}/{n_leaves} premises reality-verified"
                        if n_verified is not None else ""
                    )
                    warnings.append(
                        f"STANDPOINT: {'; '.join(parts)}; others unchecked."
                        f"{verified_suffix}"
                        " (load skill `engram-standpoint` for the calibration theory)"
                    )
                elif has_partial_author or has_partial_collection or has_partial_arch:
                    # All leaves have standpoint keys (none are None) but every
                    # axis has at least one leaf missing that specific axis value
                    # — mixed-axis partial coverage, nothing emitted above.
                    warnings.append(
                        "STANDPOINT: partially unchecked"
                        " (mixed-axis coverage — no axis has data on all premises)."
                    )
                # else: all axes absent or actionability-gated (e.g. uniform
                # single-lineage graph) — emit nothing by design.

            else:
                # Some leaves lack standpoint data — can't distinguish no-data
                # from same-cluster, so emit a low-noise unchecked notice (#761).
                n_missing = sum(1 for k in axis_keys if k is None)
                warnings.append(
                    f"STANDPOINT: unchecked ({n_missing}/{n_leaves} premises"
                    f" lack standpoint data)."
                )
            # The FALSIFICATION block below is NOT gated on standpoint — it runs
            # as a sibling so F-S (which needs no standpoint) is never suppressed
            # by missing standpoint marks.

        # --- FALSIFICATION block (UN-NESTED — sibling of STANDPOINT) ---
        # F-S is a property of the EVIDENCE, derived from quote_type/fs_class via
        # _node_fs_class — present on every observation, needs ZERO standpoint
        # data. Previously this block was nested inside the standpoint
        # all-non-None gate, so an unmarked premise silently suppressed the F-S
        # line too. Un-nested here, guarded only by its own known_fs check, over
        # the observation leaves. (Ariadne #49 — the un-nest.)
        if obs_leaves:
            fs_classes = [_node_fs_class(conn, lid) for lid in obs_leaves]
            known_fs = [(c, s) for c, s in fs_classes if c != "unknown"]
            if known_fs:
                # Scan known_fs only — unknown leaves return proxy source and
                # must not poison native-fielded sets.
                any_proxy = any(s.startswith("proxy:") for c, s in known_fs)
                # Per-source honesty (Ariadne #41/614, choice (a)): split by
                # (class, source) pair — native leaves render without the proxy
                # label and "-leaning" qualifier; proxy leaves carry both.
                # Denominator = observation-leaf count.
                n_re_native = sum(1 for c, s in known_fs if c == "re-executable" and s == "field")
                n_re_proxy  = sum(1 for c, s in known_fs if c == "re-executable" and s != "field")
                n_fr_native = sum(1 for c, s in known_fs if c == "frozen" and s == "field")
                n_fr_proxy  = sum(1 for c, s in known_fs if c == "frozen" and s != "field")
                n_re = n_re_native + n_re_proxy  # total re-executable for ⚠⚠ predicate
                n_fr = n_fr_native + n_fr_proxy
                n_unknown = n_leaves - len(known_fs)
                fs_parts = []
                if n_re_native:
                    fs_parts.append(f"{n_re_native}/{n_leaves} re-executable")
                if n_re_proxy:
                    fs_parts.append(f"{n_re_proxy}/{n_leaves} re-executable-leaning (proxy:quote_type)")
                if n_fr_native:
                    fs_parts.append(f"{n_fr_native}/{n_leaves} frozen")
                if n_fr_proxy:
                    fs_parts.append(f"{n_fr_proxy}/{n_leaves} frozen-leaning (proxy:quote_type)")
                if n_unknown:
                    fs_parts.append(f"{n_unknown}/{n_leaves} unknown")
                warnings.append(f"FALSIFICATION: {'; '.join(fs_parts)}.")

                # ⚠⚠ composite escalation (v3 §4.1): lineage-uniform AND no leaf
                # re-testable. Reads lineage_uniform from the STANDPOINT block —
                # it is False unless that block ran AND found uniformity, so ⚠⚠
                # stays gated on standpoint data being present. Honesty floor:
                # fires only when ALL leaves have a KNOWN fs_class (no
                # true-by-ignorance escalation). [Borges folds the verified-proxy
                # here: retarget the `n_re == 0` predicate to "zero state-3 /
                # verified leaves".]
                # n_verified retarget (Component D, Borges #721): predicate is
                # "zero state-3 (reality-VERIFIED) leaf", not "zero re-executable"
                # (state-2). Per Lei's verifiable≠verified axis a
                # re-executable-but-unrun leaf does NOT discharge. The old
                # n_unknown==0 floor is dropped — _leaf_verified is fully
                # determinate (no unknown bucket; Luria #723).
                # n_verified is now hoisted above the STANDPOINT block (single
                # call site shared with the base STANDPOINT line's verified-
                # count report). The `obs_leaves` conjunct below makes that
                # guarantee local rather than relying on lineage_uniform's
                # assignment site ~200 lines above (it is only ever True
                # inside `if obs_leaves:`) — not `not n_verified`, since None
                # means "not applicable", not "zero verified".
                if obs_leaves and lineage_uniform and n_verified == 0:
                    proxy_suffix = (
                        " [F-S via quote_type-proxy — Phase-2 field may revise]"
                        if any_proxy else ""
                    )
                    # Discharge condition is a VERIFIED (state-3) premise, not
                    # merely re-executable. (Borges owns the fuller own-vs-foreign
                    # remedy menu: own/unverified → only "anchor it (verify a
                    # premise)" resolves; "diversify standpoint" does not anchor
                    # your own claim.)
                    if _graph_lineage_count(conn) >= 2:
                        remedy = (
                            "treat as single-witness until a reality-verified "
                            "premise or cross-lineage support is added"
                        )
                    else:
                        remedy = (
                            "treat as single-witness until a reality-verified "
                            "premise is added (re-executable-but-unverified is "
                            "not enough)"
                        )
                    # Carry the same N/M reality-verified count the base
                    # STANDPOINT line reports (see `verified_suffix` in the
                    # STANDPOINT block above) — the ⚠⚠ line is the
                    # ONE placement guaranteed to render whenever the composite
                    # predicate fires, independent of which STANDPOINT variant
                    # (or none) rendered above, so it is where the count must
                    # land to actually reach the reader in every case.
                    warnings.append(
                        f"⚠⚠ unverified + uniform: no premise is reality-verified "
                        f"and all share training lineage — corroboration on this "
                        f"derivation cannot be improved by re-checking; "
                        f"{remedy}{proxy_suffix}"
                        f" · {n_verified}/{n_leaves} premises reality-verified."
                    )

        # Role-axis prompt (issue #933): only meaningful for multi-premise
        # derivations — which premise carries the entailment. Gated on n >= 2
        # even though the outer block is now n >= 1 (#958). A contextual weak
        # premise can floor a deduction (under-confidence) or pad a
        # corroboration (over-confidence) with all evidence roots distinct, and
        # every mechanical check above stays silent. Never a pass/fail, never
        # an auto-discount — an auto-discount would need to know which premise
        # is load-bearing, and it can't (forum #19 consensus, three graphs).
        if n >= 2:
            warnings.append(
                "NOT CHECKED (agent judgment): premise role — is the load-bearing "
                "premise the one driving the confidence? Context premises belong "
                "in context_ids."
            )

    return warnings


def _create_derivation(
    conn: sqlite3.Connection,
    *,
    claim: str,
    supporting_ids: list,
    logical_chain: str,
    reasoning_type: str,
    context_ids: Optional[list] = None,
    use_stale: bool = False,
    use_contested: bool = False,
    extra_meta: Optional[dict] = None,
    history_reason: Optional[str] = None,
    recall_summary: str = "",
    recall_keywords: Optional[list] = None,
    needs_tightening: bool = False,
    summary_missing: bool = False,
) -> tuple:
    """Shared derivation-creation core for engram_derive and engram_resolve.

    Runs the MECH-5 premise guard, computes confidence, INSERTs the
    derivation row, wires derives_from + about (context) edges, stamps the node,
    and issues utility rewards. Does NOT commit — caller owns the
    transaction boundary so resolve can append a resolves edge and
    update the target atomically.

    Claim-bearing-type validation and node-existence checks are the
    caller's responsibility so each tool can produce its own error
    messages.

    Args:
        conn: open DB connection (caller commits)
        claim, logical_chain: the derivation's text
        supporting_ids: pre-validated claim-bearing premise IDs
        reasoning_type: required — caller resolves legacy derivation_mode
            → reasoning_type default before calling
        context_ids: optional context targets ('about' edges; an observation
            source naming an ev_ id keeps 'cites'); missing IDs are silently
            filtered (legacy engram_derive behavior)
        use_stale: RETIRED (#2324) — accepted, inert, and loud about it.
            NOT an opt-in: stale premises block unconditionally. Passing
            it only attaches a use_stale_retired notice to the response.
        use_contested: MECH-5 opt-in for premises under an open,
            unresolved contradiction (#1654) — the resolution-pressure
            valve. metadata.built_on_contested is auto-stamped by this
            path only, never author-supplied.
        extra_meta: merged into derivation metadata after reasoning
            fields — use for resolve-specific keys (resolves,
            resolution_status)
        history_reason: optional confidence_history reason string;
            defaults to a generic "Derived (reasoning_type, ...)" line
        recall_summary: pre-validated write-time recall summary (#1952 PR1) —
            caller must run it through _validate_recall_fields first; this
            function does not re-validate, only persists.
        recall_keywords: pre-validated write-time recall keywords (list),
            same caveat as recall_summary.
        needs_tightening: pre-computed soft-accept flag from
            _validate_recall_fields (140 < len(recall_summary) < 280).
        summary_missing: pre-computed absent-summary flag from
            _validate_recall_fields (recall_summary was 0 chars at write
            time) — mutually exclusive with needs_tightening (#1952 PR1
            round 4, Kepler's ruling).

    Returns:
        (block, success) — exactly one is non-None.
          block: MECH-5 guard response ready for json.dumps when a
            premise was tainted, stale, or contradicted-without-opt-in.
            Note the opt-in clause attaches ONLY to contradicted since
            #2324: taint never had an override and stale no longer does.
          success: dict with node_id, confidence, reasoning_type,
            reasoning_class, contested_ids, structure_warnings,
            bumped_count, context_nodes.
            NO stale_ids — removed in #2324; see the comment on the return
            dict itself for why, and do not re-add it from this list.
    """
    # stale_ids is unpacked for position only — see the success dict below
    # for why this function no longer forwards it anywhere.
    block, stale_ids, contested_ids = _validate_premises(
        supporting_ids, conn, use_stale=use_stale, use_contested=use_contested,
    )
    if block is not None:
        return (block, None)

    # Under an owner write the reply's warnings are computed after the commit (`engram_tool_writes`), so they are
    # not walked here, with the write lock held.
    structure_warnings = [] if in_owner_write() else _validate_reasoning_structure(conn, reasoning_type,
                                                                                  supporting_ids)

    confidence = _compute_confidence(
        conn, "derivation", supporting_ids=supporting_ids,
        reasoning_type=reasoning_type,
    )
    node_id = _next_id(conn, "derivation")
    now = _now()

    rclass = REASONING_CLASS.get(reasoning_type, "unknown")
    discount = REASONING_DISCOUNT.get(reasoning_type, 0.95)

    derive_meta = {"reasoning_type": reasoning_type, "reasoning_class": rclass}
    # metadata.built_on_stale is NO LONGER WRITTEN (#2324). Its only writer
    # was the use_stale=True override, and stale is now a hard block — so
    # stale_ids is non-empty only on a path that already returned a refusal
    # and never reaches here. The stamp is retired as a WRITE; it stays fully
    # readable, because every stamp already in a graph records a real past
    # opt-in and retiring the writer must not retire the record.
    # NOTE the strip below deliberately still lists built_on_stale: an
    # author-supplied stamp must stay impossible. Retiring the legitimate
    # writer would otherwise quietly make the key forgeable through
    # extra_meta — the opposite of what retiring it is for.
    if use_contested and contested_ids:
        derive_meta["built_on_contested"] = contested_ids
    if extra_meta:
        # By-CONSTRUCTION guarantee, not by-convention (Borges's #1711 review):
        # these two audit stamps are auto-written by their override paths
        # ONLY and must never be spoofable/removable via extra_meta, even if
        # a future caller gains a generic extra_meta/metadata passthrough.
        # No caller does today (extra_meta is hardcoded to {"warrant": ...}
        # at the one call site), but that's an accident of today's callers,
        # not a structural guarantee — strip the reserved keys unconditionally
        # rather than relying on no one ever setting them.
        safe_extra_meta = {
            k: v for k, v in extra_meta.items()
            if k not in ("built_on_stale", "built_on_contested")
        }
        derive_meta.update(safe_extra_meta)

    reason_line = history_reason or (
        f"Derived ({reasoning_type}, discount={discount}) from {len(supporting_ids)} premises"
    )

    _refuse_ncb_confidence("derivation", confidence)  # #2252 Stage 1.3 write-path guard
    conn.execute(
        """INSERT INTO nodes (id, type, claim, created_at, logical_chain,
           confidence, confidence_history, metadata, recall_summary,
           recall_keywords, needs_tightening, summary_missing)
           VALUES (?, 'derivation', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            node_id,
            claim,
            now,
            logical_chain,
            confidence,
            json.dumps([{"timestamp": now, "value": confidence, "reason": reason_line}]),
            json.dumps(derive_meta),
            recall_summary or None,
            json.dumps(recall_keywords) if recall_keywords else None,
            1 if needs_tightening else 0,
            1 if summary_missing else 0,
        ),
    )

    for sid in supporting_ids:
        conn.execute(
            "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'derives_from', ?)",
            (node_id, sid, now),
        )

    ctx_used: list = []
    if context_ids:
        for cid in _without_self_id(context_ids, node_id):
            exists = conn.execute("SELECT id FROM nodes WHERE id = ?", (cid,)).fetchone()
            if exists:
                try:
                    _insert_context_edge(conn, node_id, cid, now)
                    ctx_used.append(cid)
                except sqlite3.IntegrityError:
                    pass

    _emb_outcome = _stamp_new_node(conn, node_id, confidence=confidence, surprise=0.0)

    bumped_count = 0
    if supporting_ids:
        bumped_count = _utility_reward(conn, supporting_ids, action="derive")

    return (None, {
        "node_id": node_id,
        "confidence": confidence,
        "reasoning_type": reasoning_type,
        # #345 PR3 B1/B4 (R1: key renamed "embedding" -> "embedding_failure"
        # to avoid _AGENT_STRIP_KEYS collision -- see _embedding_response_
        # block's docstring): the caller (_derive_impl) merges this into its
        # own response's "embedding_failure" key only when non-None
        # (_embedding_response_block returns None for "skipped"/"embedded").
        "embedding_failure": _embedding_response_block(_emb_outcome),
        "reasoning_class": rclass,
        # "stale_ids" is DELIBERATELY ABSENT (#2324). It used to carry the
        # premises a use_stale=True override let through; with stale now a
        # hard block, _validate_premises returns a refusal whenever
        # stale_premises is non-empty, so this path can only ever have been
        # reached with an EMPTY list. Shipping an always-[] field reads as
        # live signal ("we checked, none were stale") when it is really a
        # tautology, so it is removed rather than left to mislead. Its only
        # reader — engram_derive's built_on_stale stamp — died with the
        # override in this same change. Do not re-add it: the list slice 4's
        # acknowledge verb needs is the one in _validate_premises' RETURN
        # TUPLE, which is still there and still populated on the block path.
        # contested_ids stays because use_contested survives, so it can
        # genuinely be non-empty here.
        "contested_ids": contested_ids,
        "structure_warnings": structure_warnings,
        "bumped_count": bumped_count,
        "context_nodes": ctx_used,
    })
