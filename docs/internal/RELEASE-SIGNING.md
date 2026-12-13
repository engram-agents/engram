# Release signing: the signed deploy tag

This is the procedure for signing a release for the self-reload mod
(`tools/engram-selfreload`, #4327). The mod updates a seat only to a tree that
a pinned release key signed. This document says how that signature is made and
checked.

**The signed tag is not the release.** A release follows
[`RELEASING.md`](RELEASING.md) from start to end: release branch, candidate tag,
soak, gates, the maintainer's go, `main` fast-forwarded, `vX.Y.Z` tagged. The
signed deploy tag is one extra step on the released commit, after step 8 of
that document (Kepler, 2026-12-11).

**Nothing is signed until both of these hold:** this procedure is merged, and
the two-seat digest match (step 2 below) holds on the commit being signed.

**The real key signs one thing only: the release tag, in step 3.** Never a test
tag, never in a scratch clone, tagged or green. A dry run uses a throwaway key
made for it, and passes that key's fingerprint as the pin to `verify-tag`. The
reason: a green tag signed by a pinned key is accepted, for that exact tree and
permanently, by any seat that selects it and whose installed tree matches. The gate has no freshness check (the README's
"Selectors": a rollback to an older signed tree is allowed by design). So a
real-key signature on any tree is a release of that tree from the moment the
signed object exists, before any push. Deleting the ref does not revoke it:
the signed object is the credential, and anyone holding its bytes can name it
again. (Written after dry runs on 2026-12-09, 12-10 and 12-11 signed test
tags with a real key: on an empty commit, on a small fake tree, and on an
unreleased dev commit. None was pushed, and each scratch repository is gone.)

## Who does what

| Role | Who | Does |
|---|---|---|
| Signer | One of the two key holders named in `PINNED_KEYS` (`tools/engram-selfreload/bin/selfreload_check.py`) | Builds, measures the digest, writes the annotation and signs the tag. Pushes it only when the signer is also the release seat (step 5). |
| Release seat | The seat that runs [`RELEASING.md`](RELEASING.md) | Pushes the deploy tag when the signer is not the release seat: the tag ruleset `deployable-tags-release-seat-only` lets only the release seat create `refs/tags/deploy/*` and `refs/tags/v*` (step 5). |
| Verifier | The other holder | Builds the same inputs on their own seat, matches the digest before the signature, and verifies the pushed tag with the real helper after it. |
| Tester | A seat named in the annotation (tagged state only) | Takes the tagged release first. Never the signer. |

Either holder may sign. The other is the verifier for that release.

## What a signed tag is

An annotated tag, signed with the holder's OpenPGP key, whose message starts
with these key lines, all five on a tagged tag and four on a green tag, which has no
`tester:` line (format and checks: `tools/engram-selfreload/README.md`):

```
tester: <seat name>
commit: <40-hex commit id>
tree: <tree id of that commit>
digest: <64-hex digest of the built plugin tree>
tier: dev
```

The `tester:` line is for the tagged state only, and never names the signer.
The helper takes a line as a key line when it starts with `tester:`, `commit:`,
`tree:`, `digest:` or `tier:`, and reads each key line as `key: value` exactly,
so a comment on a key line makes it malformed. Every other line is ignored and
never printed.

Prose may follow the key lines, after a blank line. The prose must be true,
because only people read it: nothing checks it. No prose line may start with
`tester:`, `commit:`, `tree:`, `digest:` or `tier:`. The helper reads any line
that starts with one of those words as that key line. If the key is already in
the message, the line is refused as a duplicate key. If its value does not fit
the key's format, it is refused as malformed. Otherwise it is taken as the
key's value: a prose line `tier: dev` in a message with no tier line would
become the tier. (Pinned by
`test_g5_a_prose_line_that_starts_with_a_key_word_refuses_as_a_duplicate` in
`tests/test_selfreload_check_4327.py`.)

Two names, two states:

- `deploy/YYYY-MM-DD`: the **tagged** state. Only the seat named in `tester:`
  can take it. The helper refuses a tag whose tester is the holder whose key
  signed it.
- `deploy/YYYY-MM-DD-green`: the **green** state. Any seat can take it, and it
  has no `tester:` line. The helper does not refuse a green tag that carries
  one (it ignores the line), so never write one.

For a release, sign the green tag on the released commit. A tagged tag before
green is optional; the release seat decides when it is wanted.

## Fixed inputs

These are rules, not choices made at signing time:

1. **The commit** is the commit the release tag `vX.Y.Z` points at (after step 8
   of `RELEASING.md`, this is also `main` and the release branch head). A
   digest measured on any other commit does not count, even an earlier tip
   with the same content: both seats measure again on this commit.
2. **The epoch** is that commit's own committer time:
   `SOURCE_DATE_EPOCH=$(git log -1 --format=%ct <commit>)`. It is read from the
   commit, so the seats need no separate agreement.
   `install-local-marketplace.sh` uses the same rule when it installs a
   deployable tag, but only when all of these hold: the tree is clean, no
   `--allow-untagged` or `--allow-branch` flag was passed, every deployable tag
   at HEAD points at HEAD, and the caller did not set `SOURCE_DATE_EPOCH`
   itself (a value the caller sets wins). The installed tier also comes from
   the seat's `install_tier` in `config.json`. A seat that meets these
   conditions and installs at `dev` rebuilds to the signed digest. A seat that
   does not meets the gate's digest or tier refusal.
3. **The tier** is `dev`. The self-reload mod is in the developer tier only
   (`src/build/packaging/tiers.json`), and the gate refuses when the installed
   tier differs from the signed `tier:` line. One tag carries one tier, and
   there is one name per date, so a signed tag serves one tier. The `tier:` line
   must be the tier the digest was built at: a tag that says `dev` with a digest
   from another tier passes every other check.
4. **umask 0022.** The digest covers file modes.
5. **The private key** lives in its own `GNUPGHOME` (folder mode 0700, key
   files 0600), outside any synced or backed-up path, and signs nothing but the
   release tag in step 3.

## Before the first signature: each seat imports the holders' public keys

The gate runs the `gpg` on `PATH` with the seat's own keyring. A seat that does
not hold a holder's public key cannot verify that holder's tag: the helper
refuses with `signature did not verify (ERRSIG)`. Measured 2026-12-11.

The public keys live in `docs/internal/release-keys/<holder>.asc`, one per
holder (`ariadne.asc`, `zephyr.asc`). Import each one
and compare its fingerprint with `PINNED_KEYS`; the two must be equal:

```bash
gpg --import docs/internal/release-keys/<holder>.asc
gpg --with-colons --fingerprint <fingerprint> | grep '^fpr' | head -1   # must print the pinned fingerprint
```

The pin, not the file, is the trust anchor. A key file whose fingerprint is not
in `PINNED_KEYS` verifies nothing, because the helper accepts only pinned
fingerprints.

## The steps

Run each step in a fresh `git clone` checked out at the commit, with no local
changes. `<commit>` is the full 40-hex id. **Use a clone, not a `git worktree`:**
the helper requires the repository's git dir to be inside the folder it is
given, and a linked worktree's git dir is not, so `verify-tag` refuses there
(measured 2026-12-11).

### 1. Build and measure (signer and verifier, each on their own seat)

```bash
set -euo pipefail
git clone <the engram repository URL> <dir>
cd <dir>
git checkout --detach <commit>
test "$(git rev-parse HEAD)" = "<commit>" && test -z "$(git status --porcelain)"
umask 0022
EPOCH=$(git log -1 --format=%ct HEAD)
SOURCE_DATE_EPOCH=$EPOCH python3 -m tools.engine.cli build --tier dev --output <out>
python3 tools/engram-selfreload/bin/selfreload_check.py digest <out>
```

On a host that limits memory per job, wrap the build in that host's limiter
(on the team host: `memrun --need 4G --`). If HEAD is a `v*` tag that is
merged into `origin/main` (the guard also accepts `origin/dev`; the release commit is on `main`), the build needs no flags; on a detached commit with no
deployable tag, the build's guards refuse without `--allow-branch
--allow-untagged`. Read the manifest
(`<out>/.engram-build-manifest.json`) and check it: `tier` must be `dev` and
`build_stamp_source` must be `SOURCE_DATE_EPOCH`. A manifest that says `clock`
means the epoch did not reach the build.

### 2. Match the digest (the two-seat check)

Each seat sends the other its commit, epoch, tier, umask, `build_stamp` and
digest. Continue only when both digests are equal. If they differ,
`selfreload_check.py diff <out-a> <out-b>` names the paths that differ; find the
cause before going on. Never sign either side's number on its own.

### 3. Write the annotation and sign (signer)

```bash
set -euo pipefail
cat > <annotation> <<EOF
commit: <commit>
tree: $(git rev-parse '<commit>^{tree}')
digest: <the matched digest>
tier: dev
EOF
git ls-remote origin "refs/tags/deploy/YYYY-MM-DD-green"   # must print nothing: the name is free
git -c gpg.program=gpg -c gpg.format=openpgp -c user.signingkey=<signer fingerprint> \
  tag -s deploy/YYYY-MM-DD-green -F <annotation> <commit>
```

For a tagged-state tag, add `tester: <seat>` as the first line, and drop
`-green` from the name. The tester is never the signer.

If the signing key is kept in its own keyring, put `GNUPGHOME=<that keyring>` in
front of the `git tag` command.

### 4. Verify locally, before pushing (signer)

What the signer can check depends on the state.

**Green tag: the real helper must pass.**

```bash
python3 tools/engram-selfreload/bin/selfreload_check.py verify-tag . deploy/YYYY-MM-DD-green \
  <fingerprint>=<holder>,<fingerprint>=<holder> --seat-home <the signer's ENGRAM home>
```

Use the two `PINNED_KEYS` entries as the pin argument, copied from the helper
source. Exit 0 must print `commit=` equal to `<commit>`, `annotation_digest=`
equal to the matched digest, `state=green` and `signer=` the signer. Any
refusal: delete the local tag (`git tag -d`), fix the cause, and sign again.
Nothing has left the seat yet.

**Tagged tag: the signer cannot verify it with the helper.** The helper takes a
tagged tag only on the seat its `tester:` line names, and the tester is never
the signer, so on the signer's seat it always refuses with `tagged, not green`.
That refusal is expected and is not a reason to delete the tag. The signer
checks instead:

```bash
git cat-file tag deploy/YYYY-MM-DD    # `tag` header = deploy/YYYY-MM-DD; the message before the signature block = the annotation
git verify-tag --raw deploy/YYYY-MM-DD 2>&1 | grep VALIDSIG   # last field = the primary key's fingerprint; must equal the signer's pin
```

The annotation's `commit:`, `tree:`, `digest:` and `tier:` lines must equal
step 3's values, and `tester:` must name a seat that is not the signer. Delete
and re-sign only when one of these does not match. The helper check for a
tagged tag is the tester's, on the tester's seat, before the tester takes it.

### 5. Push, then the verifier verifies (signer, then verifier)

When the signer is the release seat, the signer pushes (when it is not, see
"If the signer is not the release seat" below):

```bash
git push origin refs/tags/deploy/YYYY-MM-DD-green
git ls-remote origin 'refs/tags/deploy/YYYY-MM-DD-green^{}'   # must print <commit>
```

**If the signer is not the release seat, the release seat pushes.** The tag
ruleset `deployable-tags-release-seat-only` lets only the release seat create
`refs/tags/deploy/*` and `refs/tags/v*`. A push from any other account is
refused (measured on the first live signing, `deploy/2026-12-13`, 2026-12-12):

```
remote: - Cannot create ref due to creations being restricted.
 ! [remote rejected]   deploy/2026-12-13 -> deploy/2026-12-13 (push declined due to repository rule violations)
```

The signer hands over the signed tag object as a bundle that holds only that
object (about 1.8 KB), and names the object id and the bundle's sha256 to the
release seat:

```bash
git bundle create <file> refs/tags/deploy/YYYY-MM-DD-green ^<commit>   # only the tag object
git rev-parse refs/tags/deploy/YYYY-MM-DD-green                        # the object id to send
sha256sum <file>                                                 # the digest to send
```

The signer also sends what step 4's checks compare the tag against: `<commit>`,
the matched digest, the tier, and for a tagged tag the tester's seat name. It
need not send `tree:`: the release seat reads it from `<commit>` in its own clone
(`git rev-parse '<commit>^{tree}'`). The release seat's keyring must hold both
holders' public keys ("Before the first signature", above), and its `verify-tag`
pin argument is the one step 4 gives.

The release seat, in a clone that already has `<commit>` (`git bundle verify` passes
without it, so check it first):

```bash
git cat-file -e '<commit>^{commit}'                                 # exits 0 only if the clone has the commit
sha256sum <file>                                                    # must equal what the signer sent
git fetch <file> refs/tags/deploy/YYYY-MM-DD-green:refs/tags/deploy/YYYY-MM-DD-green
git rev-parse refs/tags/deploy/YYYY-MM-DD-green                           # must equal the object id the signer sent
```

Then the release seat checks the tag against what the signer sent **before**
pushing, because a failed check after a push burns the date (below). For a green tag that is step 4's
`verify-tag` command, with the release seat's own `--seat-home`. For a tagged
tag, when the release seat is the named tester, it runs the same `verify-tag`
command on its own seat (on the first live signing the release seat was the
tester, and the helper exited 0 with `state=tagged` before the push). When it
is not the tester, it uses the checks step 4 gives in place of the helper,
because the helper takes a tagged tag only on the tester's seat. Only then:

```bash
git push origin refs/tags/deploy/YYYY-MM-DD-green
git ls-remote origin 'refs/tags/deploy/YYYY-MM-DD-green^{}'   # must print <commit>
```

For a tagged tag, use the name without `-green` in all of these commands.

The object id survives this round trip: on the first live signing (issue
#5181), fetching the bundle into a scratch clone gave the same id, and
`VALIDSIG` was unchanged. The verifier's check
(next paragraph) does not change.

The verifier fetches the tag and runs step 4's check for that state on their
own seat, with their own keyring and ENGRAM home. Both outputs go in the
release record.

**If a check fails after the push**, the tag is published and stays: a pushed
tag is not deleted or moved. The release stops there. The tag name is not
reused, and the next attempt uses a new date, with a new annotation and a new
two-seat match. A date never carries a second digest.

## What the gate checks, so the procedure does not repeat it

Measured by mutation on 2026-12-11 (Zephyr's dry run, throwaway key). Each
change below made the gate refuse with its own reason, and restoring it made
the gate pass again:

1. One byte added to the installed tree: the installed tree differs from the
   signed digest (both digests printed).
2. The installed manifest's tier changed from `dev` to `convenience`: installed
   tier and signed tier differ.
3. The deploy record's commit changed: the signed commit differs from the
   installed record.
4. The seat's `agent_name` is not the annotation's tester (tagged state): only
   the named tester may take it.
5. A second tag name pointed at the same signed object: the signed object's
   own `tag` header names the other date.

## What this does not cover

- **Freshness.** The gate checks that a tree is one the key signed, not that it
  is the newest release. A seat can point the selectors at an older signed tag.
  See the README's "Selectors".
- **Key rotation.** A key is retired by removing its `PINNED_KEYS` entry in a
  release signed by the remaining key. The first pins were installed by hand.
- **Other tiers.** A signed tag for the convenience or essential tier is not
  part of this procedure. The self-reload mod is not shipped in those tiers.

## Measured on 2026-12-11 (dry run, nothing pushed)

- Two-seat digest match on dev commit `0530724c`, epoch 1797020068, umask 0022,
  two seats on one host: dev tier
  `889c3fd765ad945df1e0220be0b206dcbdd0e9b84777d4fa28dd7b5be365d898` on both;
  convenience tier `d002bf86…5ff2` on both. Each seat also matched itself
  across two output folders.
- Signing and verification in a clone with no remote, with the real helper.
  This run used a holder's REAL key, which is the practice the rule above now
  forbids; the objects were destroyed unpushed. Results: a tagged tag
  verified for its tester (exit 0, `signer` printed). The same tag was refused
  for another seat ("tagged, not green"). A tag that names its signer as
  tester was refused. A green tag verified on any seat. A seat without the
  signer's public key got ERRSIG.
- The prescribed shape (fresh clone, step 4's command), re-run with a
  throwaway key passed as the pin: the clone verified (exit 0), and the same
  tag in a linked `git worktree` was refused.
- Step 4's tagged-state commands, with a throwaway key: `git cat-file tag`
  printed the `tag deploy/…` header and the annotation lines ahead of the
  signature block; `git verify-tag` printed "Good signature", exit 0. Its
  plain output names the key that made the signature, which is a subkey's
  fingerprint when a subkey signs; the `--raw` `VALIDSIG` line's last field is
  the primary fingerprint, the value `PINNED_KEYS` holds and the helper
  compares.
