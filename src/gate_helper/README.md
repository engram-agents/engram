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
or paragraph separator characters are removed) and cut to 2,000 characters. The token check
reads each string after the removal and BEFORE the cut, so a token that straddles the cut or
lies past it still turns the whole reply into the fixed `error`. A reply that is
still over 32 KiB is replaced by the same fixed `error`. An end of file, a reset or a timeout on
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

## Install (an admin; most steps as root; steps 2b and 5's render run as the ordinary user, and the reads in steps 3 and 5 run as the checkout owner through `runuser`; nothing here is run by the repository)

Use placeholders; fill in the real accounts, paths and the digest of the INSTALLED module.

The rule for every root command below: **root never opens a path that an ordinary account
controls.** GNU `install`, `cp` and `cat` follow symlinks, so a root `install` from a checkout
or a scratch directory could be made to copy a root-only file (the token file, `/etc/shadow`)
into a world-readable one. The ordinary account does the reading and root only writes:
`runuser -u <owner> -- cat <path> | install -o root -g root -m 0644 /dev/stdin <destination>`.
A symlink to a file the owner cannot read fails at the owner's read and nothing is written.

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
    #     The four sha256 values in the merged PR's body (two programs, two unit templates) may be for
    #     the PR head, not the merge commit. Compute them at the merge commit and compare all four
    #     with the PR body, one by one: line 1 below is gate_helper.py, line 2 is baton_gate.py,
    #     line 3 is the SOCKET template, line 4 is the SERVICE template (engram-gate-helper@.service.template).
    #     If any differs, STOP the install and ask the merge seat for the values at the merge commit.
    git -C <checkout> show <merge commit>:src/gate_helper/gate_helper.py | sha256sum
    git -C <checkout> show <merge commit>:src/engram/tools/baton_gate.py | sha256sum
    git -C <checkout> show <merge commit>:src/gate_helper/deploy/engram-gate-helper.socket.template | sha256sum
    git -C <checkout> show <merge commit>:src/gate_helper/deploy/engram-gate-helper@.service.template | sha256sum

    # 3. the program and the gate module: the checkout owner reads, root writes the root-owned,
    #    not-group-or-other-writable copy. Root never opens a path inside the checkout.
    runuser -u <checkout owner> -- cat <checkout>/src/gate_helper/gate_helper.py | install -o root -g root -m 0644 /dev/stdin /usr/local/lib/engram-gate-helper/gate_helper.py
    runuser -u <checkout owner> -- cat <checkout>/src/engram/tools/baton_gate.py | install -o root -g root -m 0644 /dev/stdin /usr/local/lib/engram-gate-helper/baton_gate.py

    # 3b. compare the sha256 of the two INSTALLED files with the same two values (the ones that
    #     matched in 2b). The copy in step 3 is read by the checkout owner, so a symlink in the
    #     checkout can expose nothing that owner could not already read. An agent can still write
    #     the checkout, so this check, which reads the root-owned copies and nothing else, catches
    #     any content that is not the merge commit's.
    sha256sum /usr/local/lib/engram-gate-helper/gate_helper.py /usr/local/lib/engram-gate-helper/baton_gate.py

    # 4. a NEW read-only token for the helper alone (Pull requests, Actions, Commit statuses,
    #    Metadata), in a root-owned 0600 file outside any home directory,
    #    in a directory only root can write
    install -m 0600 -o root -g root /dev/null <token file>      # then put the token in it

    # 5. render the units as an ORDINARY user (not root) into a new scratch directory, with the
    #    digest of the INSTALLED gate module. No repository script is run as root: a checkout is
    #    not a trusted source (see 3b), and the script only needs to read the installed module.
    #    The user's commands:
    scratch=$(mktemp -d)
    digest=$(sha256sum /usr/local/lib/engram-gate-helper/baton_gate.py | cut -d' ' -f1)
    <checkout>/src/gate_helper/deploy/render-units.sh --engine-account <engine account> --engine-uid <uid> \
        --helper-account <helper account> --gate-sha256 "$digest" \
        --login-map <path of the root-owned login map, not under /home> \
        --login-map-admin-uid <uid> --pool-marker pool:merge-seat \
        --token-file <token file> --out "$scratch"
    echo "$scratch"
    # as root: root's shell does not have the user's variable, so set it to the path the user
    # just printed. Copy both files ONCE into a new root-owned staging directory (mktemp -d gives
    # 0700); the checkout owner (the same account that rendered) does the reading, so root never
    # opens the scratch directory, which belongs to a user who could swap a file or plant a symlink.
    scratch=<the path the ordinary user printed>
    stage=$(mktemp -d)
    runuser -u <checkout owner> -- cat "$scratch/engram-gate-helper.socket" | install -o root -g root -m 0644 /dev/stdin "$stage/engram-gate-helper.socket"
    runuser -u <checkout owner> -- cat "$scratch/engram-gate-helper@.service" | install -o root -g root -m 0644 /dev/stdin "$stage/engram-gate-helper@.service"
    # Stage the two TEMPLATES the same way, from the merge commit's git objects (not the working
    # tree, which an agent can write): the checkout owner runs git, root opens only the pipe.
    runuser -u <checkout owner> -- git -C <checkout> show <merge commit>:src/gate_helper/deploy/engram-gate-helper.socket.template | install -o root -g root -m 0644 /dev/stdin "$stage/engram-gate-helper.socket.template"
    runuser -u <checkout owner> -- git -C <checkout> show <merge commit>:src/gate_helper/deploy/engram-gate-helper@.service.template | install -o root -g root -m 0644 /dev/stdin "$stage/engram-gate-helper@.service.template"
    # The staged templates must hash to the two template values from 2b, each to its own: the
    # staged engram-gate-helper.socket.template to the SOCKET template value (2b line 3), the staged
    # engram-gate-helper@.service.template to the SERVICE template value (2b line 4). Any
    # difference: STOP, install nothing.
    sha256sum "$stage/engram-gate-helper.socket.template" "$stage/engram-gate-helper@.service.template"
    # BYTE SCAN, before the diff. A file's own bytes can blank or disguise a comparison (a NUL byte
    # makes plain diff print only "Binary files ... differ"), so the bytes are checked first, by a
    # command, not by eye. It lists every line that holds a byte outside printable ASCII (space to
    # tilde): NUL, tab, carriage return, escape, any non-ASCII byte. `cat -v` makes those bytes
    # visible instead of letting them act on the terminal.
    LC_ALL=C grep -a -n '[^ -~]' "$stage/engram-gate-helper.socket" "$stage/engram-gate-helper@.service" \
        "$stage/engram-gate-helper.socket.template" "$stage/engram-gate-helper@.service.template" 2>&1 | cat -v
    #   The rule: it must print NOTHING (an error line, such as a missing file, counts as output).
    #   Any output at all: STOP, install nothing. For this reason the values you give the renderer
    #   must be printable ASCII.
    # The check is a DIFF, not a list of what to look for. The script only replaces {{...}}
    # placeholders in a template, so each rendered file must equal its verified template except
    # on the lines that carry a placeholder. `diff -a` compares as text even when a file holds a
    # NUL byte, and `cat -A` shows every control character (an escape appears as ^[, a carriage
    # return as ^M), so nothing in the diff can hide.
    diff -a "$stage/engram-gate-helper.socket.template" "$stage/engram-gate-helper.socket" | cat -A
    diff -a "$stage/engram-gate-helper@.service.template" "$stage/engram-gate-helper@.service" | cat -A
    #   The rule: the diff must show EXACTLY the changed lines listed below, each one, no fewer and
    #   no more, each going from its template line (the "<" side, placeholder text) to the rendered
    #   line (the ">" side), and, for the login map, the added --login-map-admin-uid lines. An empty
    #   diff, or one with fewer changes than listed, is a STOP: a placeholder was left unrendered or
    #   a template was served in place of the render. Any other added, removed or changed line, any
    #   output line that is not part of a normal diff hunk for those changes ("Binary files ... differ"
    #   and "\ No newline at end of file" included), or any ^ sequence other than the $ that cat -A
    #   puts at each line end: STOP, install nothing. The diff covers every line the template fixes
    #   (the [Unit], [Socket], [Install] and hardening lines, every Exec* line, the sections and the
    #   comments); no list of them is kept here.
    #   Socket unit (engram-gate-helper.socket), one changed line:
    #   1. SocketUser={{ENGINE_ACCOUNT}} becomes SocketUser=<engine account>.
    #   Service unit (engram-gate-helper@.service), these lines only:
    #   2. User={{HELPER_ACCOUNT}} becomes User=<helper account from step 1>.
    #   3. --engine-uid {{ENGINE_UID}} \ becomes --engine-uid <the engine's uid> \
    #   4. --gate-sha256 {{GATE_SHA256}} \ becomes --gate-sha256 <the 3b value for baton_gate.py> \
    #   5. --login-map {{LOGIN_MAP}}{{LOGIN_MAP_ADMIN_ARGS}} \ becomes --login-map <the root-owned map> \
    #      followed by exactly one added line "    --login-map-admin-uid <uid> \" per admin uid you
    #      gave, and no other added line.
    #   6. --pool-marker {{POOL_MARKER}} \ becomes --pool-marker <the marker you gave> \
    #   7. LoadCredential=gh-token:{{TOKEN_FILE}} becomes LoadCredential=gh-token:<the token file from step 4>
    #   Compare each value on those lines with your own input; the diff proves nothing else changed.
    install -o root -g root -m 0644 "$stage/engram-gate-helper.socket" \
        "$stage/engram-gate-helper@.service" /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now engram-gate-helper.socket

The pool marker must be a text no agent can be named; the helper refuses to run if it could
be. Every later change of `baton_gate.py` needs a new copy and a new digest, by the admin;
until then the helper keeps running the old, pinned copy. The helper program must sit in the
same directory as the gate module: the install-directory check refuses otherwise.

The helper needs the login map. Where the forum skips the anchor binding and the author check
when no login map is configured, the helper fails closed: `--login-map` is required and a map
that cannot be loaded is a 503, because every GitHub answer it gives depends on the anchor binding.

### Install check (only the real host can give it)

    a) the engine's account sends one `terminal` request for a real MERGED PR (its baton id prefix
       is in the map's `repos` table for that repository) and gets verdict `answer`, state `merged`:
       {"v": 1, "op": "terminal", "baton_id": "PR-<N>", "fields": {"github": "pr/<owner>/<repo>/<N>"}}
    b) another agent's account gets "Permission denied"
    c) root connects and gets the 403 line

Until (a) and (b) are run, the socket access rule is not shown. (a) also shows the token and `gh`
working: a `classify` request would get an answer without running `gh` or reading the token.
