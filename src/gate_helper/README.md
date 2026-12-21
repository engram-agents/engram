# Gate helper (baton board, slice 4)

A small standard-library program that systemd starts once per connection. It answers one
JSON question on a unix socket and exits. It alone holds a read-only GitHub token. It
writes nothing anywhere except one lock file per check and one journal line.

It loads the pinned bytes of the shared gate module (`src/engram/tools/baton_gate.py`) and
answers one of six operations from it. The list is closed: any other operation name is
refused like an unknown one. What each operation needs is a row of one table in the program
(its request keys, whether it takes the lock, needs the token, needs the login map, needs the
id-to-anchor binding before GitHub, and the word of its yes), not a step written six times.

| Operation | Asks | Reads GitHub | Yes-word | Token, map, lock |
|---|---|---|---|---|
| `classify` | Is this a PR baton, and is this flip a merge-seat flip? | nothing | `answer` | none of the three |
| `advance` | May this baton move from `peer` to `merge`? | CI, reviews | `pass` | all three; the gate binds the anchor |
| `recheck` | The baton is already at `merge`: may its turn go to a merge seat again? Same code as `advance`; the helper hands the gate `peer` | CI, reviews | `pass` | as `advance` |
| `review_ci` | What is the CI state before a review request? | CI | `answer` | all three, and the binding |
| `anchor_check` | Is this the PR the id names, does it exist, is its author on the baton? | the PR and its author | `pass` | all three, and the binding |
| `terminal` | Is the anchored PR merged, closed or open? | the PR state | `answer` | all three, and the binding |

`pass` is a permission and comes only from `advance`, `recheck` and `anchor_check`; `answer`
is a fact, never a permission, and comes only from `classify`, `review_ci` and `terminal`.
An unreadable PR or an unknown state is `error` (503), never an answer.

## Files

| File | Role |
|---|---|
| `gate_helper.py` | the program (standard library only, runs under `python3 -I`) |
| `deploy/engram-gate-helper.socket.template` | root-owned socket unit, `Accept=yes`, cap of 4 connections |
| `deploy/engram-gate-helper@.service.template` | one instance per connection, hardened |
| `deploy/render-units.sh` | prints the two units (or writes them into `--out`); writes nothing else |

## Request and reply

One line of UTF-8 JSON each way, newline-ended. Request at most 16 KiB, reply at most 32 KiB.

    {"v": 1, "op": "advance", "baton_id": "PR-123", "to": "name",
     "fields": {"github": "pr/<owner>/<repo>/123", "status": "open", "phase": "peer",
                "turn": "name", "colleague": "name", "author": "name", "participants": ["a", "b"]}}

Verdicts: `pass` (permits a write), `answer` (a fact), `refuse` (codes 403, 409, 422) and
`error` (503). Every string in the reply is cleaned
(newline, carriage return and tab become a space; other control, format, surrogate and line
or paragraph separator characters are removed) and cut to 2,000 characters. A reply that is
still over 32 KiB is replaced by the fixed `error`. An end of file, a reset or a timeout on
the engine's side is a refusal.

`status` must be `open`, `in_progress` or `review` (else 409). `phase` must be `fairy` or
`peer`; `merge` is 409 "use recheck". `turn` and `author` may not be empty. The pool marker
is refused in every field. There is no `noop` verdict.

## What the tests show, and what they do not

`tests/test_gate_helper.py` runs the real program against the real gate module and a fake
`gh`, with files owned by the test's own uid. The trusted owners and the trust anchor are
test-only arguments (`--test-only-*`, default root and `/`) that the rendered units must
not carry; a cell checks that.

**None of the install commands below has been run by the tests or by the author.** The
tests also do not show that any other account is refused by the socket, that `SocketUser`
works with a second uid, that root is refused, or a real GitHub call. Those belong to the
install check.

## Install (an admin; most steps as root, steps 2b and 5's render as an ordinary user; nothing here is run by the repository)

Use placeholders; fill in the real accounts, paths and the digest of the INSTALLED module.

    # 1. a system account for the helper: no login, not an agent, in no agent group
    useradd --system --no-create-home --shell /usr/sbin/nologin <helper account>

    # 2. the install directory and its empty subdirectory, root-owned, 0755
    install -d -o root -g root -m 0755 /usr/local/lib/engram-gate-helper
    install -d -o root -g root -m 0755 /usr/local/lib/engram-gate-helper/empty

    # 2b. put the checkout at the PR's merge commit, detached, and confirm it. Run this as the ORDINARY
    #     user who owns the checkout, not root: root running git there would run the repository's hooks
    #     (for example .git/hooks/post-checkout) as root, and recent git refuses it as "dubious ownership".
    #     The copy in step 3,
    #     the hash check in 3b and the render in step 5 all use this commit and no other.
    git -C <checkout> checkout --detach <merge commit>
    git -C <checkout> rev-parse HEAD

    # 3. the program and the gate module, copied as root, root-owned, not writable by others
    install -o root -g root -m 0644 <checkout>/src/gate_helper/gate_helper.py /usr/local/lib/engram-gate-helper/gate_helper.py
    install -o root -g root -m 0644 <checkout>/src/engram/tools/baton_gate.py /usr/local/lib/engram-gate-helper/baton_gate.py

    # 3b. compare the sha256 of the two INSTALLED files with the two values written in the merged
    #     PR. A checkout that an agent can write is not a trusted source by itself.
    sha256sum /usr/local/lib/engram-gate-helper/gate_helper.py /usr/local/lib/engram-gate-helper/baton_gate.py

    # 4. a NEW read-only token for the helper alone (Pull requests, Actions, Commit statuses,
    #    Metadata), in a root-owned 0600 file outside any home directory
    install -m 0600 -o root -g root /dev/null <token file>      # then put the token in it

    # 5. render the units as an ORDINARY user (not root) into a new scratch directory, with the
    #    digest of the INSTALLED gate module. No repository script is run as root: a checkout is
    #    not a trusted source (see 3b), and the script only needs to read the installed module.
    scratch=$(mktemp -d)
    digest=$(sha256sum /usr/local/lib/engram-gate-helper/baton_gate.py | cut -d' ' -f1)
    <checkout>/src/gate_helper/deploy/render-units.sh --engine-account <engine account> --engine-uid <uid> \
        --helper-account <helper account> --gate-sha256 "$digest" \
        --login-map <path of the root-owned login map, not under /home> \
        --login-map-admin-uid <uid> --pool-marker pool:merge-seat \
        --token-file <token file> --out "$scratch"
    # read both rendered files before they go anywhere
    cat "$scratch/engram-gate-helper.socket" "$scratch/engram-gate-helper@.service"
    # then, as root, install them
    install -o root -g root -m 0644 "$scratch/engram-gate-helper.socket" \
        "$scratch/engram-gate-helper@.service" /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now engram-gate-helper.socket

The pool marker must be a text no agent can be named; the helper refuses to run if it could
be. Every later change of `baton_gate.py` needs a new copy and a new digest, by the admin;
until then the helper keeps running the old, pinned copy. The helper program must sit in the
same directory as the gate module: the install-directory check refuses otherwise.

### Install check (only the real host can give it)

    a) the engine's account connects and gets an answer
    b) another agent's account gets "Permission denied"
    c) root connects and gets the 403 line

Until (a) and (b) are run, the socket access rule is not shown.
