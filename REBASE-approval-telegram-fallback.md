# Maintaining this fork: `approval-telegram-fallback`

This repo is a **fork**, not a rewrite. It carries one small, additive patch on top of upstream
`kaishi00/hermes-conduit-notifier`, and it is installed on this host as a **pinned** git plugin, so
the patch survives Conduit reconnecting, `hermes plugins update`, and the Desktop's Update button.

- **Upstream:** `https://github.com/kaishi00/hermes-conduit-notifier.git` (remote name `upstream`)
- **Fork:** `https://github.com/ajaywood/hermes-conduit-notifier.git` (remote name `origin`)
- **Patch branch:** `approval-telegram-fallback`
- **Base it was cut from:** `f31eacc9cd89d37550b9058643d3cabf10f8101a` (upstream `main`, v0.243.8 —
  the revision the host was running when the patch was made)
- **Local clone:** `/opt/data/git/hermes-conduit-notifier`

## What the patch is

| File | Change |
| --- | --- |
| `approval_fallback.py` | **new** — the whole fallback. Self-contained. |
| `__init__.py` | 3 hunks: import the module; `approval_fallback.install(ctx)` in `register()`; ask over Telegram in `_pre_approval_request` when `enqueue()` dropped, and `approval_fallback.dismiss(...)` in `_post_approval_response`. |

It does exactly one thing: when a Conduit approval push is **dropped** (the relay refused the
pairing, or the local queue was full) for a session that has no chat of its own, the prompt is
re-sent to the profile's Telegram home chat with Approve/Deny buttons, and a tap resolves the *same*
gateway approval. Nothing else in the plugin is touched. See the module docstring in
`approval_fallback.py` for the reasoning and the three invariants (one prompt when the push goes;
never a second prompt for a chat that can show it itself; fail closed on the write, never fail
silent on the ask).

It arms itself two ways, both idempotent per PTB `Application`: the platform-handler factory at
`connect()` (the normal boot path), and `_arm_from_live_gateway()` — which takes the runner the way
`gateway_chats._runner` already does, its `_gateway_loop`, and the adapter's own `_app`. The second
matters because the gateway's late-load re-wire (`gateway/run_plugin_rewire.py`, subscribed in
`run_startup.py:1190`) only fires where the runner could subscribe it: install this plugin into an
already-running gateway and the factory never runs. `install()` and `present()` both call the
self-arm, so a plugin loaded late still asks on the first dropped push.

If upstream ever implements an equivalent, **drop this pin** (see "Abandon the fork" below).

## Re-verifying after a rebase

`tests/test_approval_fallback.py` (in this branch) is the test that justifies the pin, and it is the
step to run after every rebase — it fails loudly if a rebase changes what an approval does when its
push is dropped:

```bash
cd <checkout of this branch>
python -m pytest --rootdir=tests tests/test_approval_fallback.py -q     # 12 passed
```

It drives the real `_pre_approval_request` hook with the suite's own fakes (a Conduit relay that
drops, a Telegram bot that records) and pins: a dropped push asks on Telegram with the whole command
and four choices; the tap resolves the *same* gateway wait through `calls._resolve_approval`; a push
that went asks only through Conduit; a session the platform already shows the wait to gets no second
prompt; a coalesced follower asks nothing; a long command offers only Deny; an answered-elsewhere
prompt is struck off and its stale tap reaches nothing; a plugin loaded into a running gateway arms
itself once from `_ACTIVE_RUNNER`; and the chat id never reaches a log line.

The earlier end-to-end run of the same three cases against the *installed* plugin — real Telegram
message, real tap resolving a real pending approval — was a one-off harness, not this file: it needed
a live bot and Hermes' own approval gate, so it is not kept in the repo. These tests cover the same
paths hermetically, which is what CI can run.

## Check what is installed

```bash
python3 - <<'PY'
import json
d = json.load(open("/opt/data/plugins/.install-metadata.json"))
print(json.dumps(d.get("conduit_push", {}), indent=1))
PY
```

A pinned install prints `"pinned": true` and the `revision` it is frozen at. The plugin tree lives at
`/opt/data/plugins/conduit_push`; `git -C /opt/data/plugins/conduit_push log -1` shows the same SHA.

## Rebase onto upstream (when upstream moves on)

```bash
cd /opt/data/git/hermes-conduit-notifier
git fetch upstream
git log --oneline -5 upstream/main          # see how far upstream has moved

# Replay the patch commit(s) on top of the new upstream main:
git checkout approval-telegram-fallback
git rebase upstream/main
#   Only __init__.py can conflict, and only in those 3 small hunks. If a hunk no longer applies,
#   re-apply it by hand: the import line, the install() call beside the pre_approval_request hook,
#   the `elif not kwargs.get("coalesced"):` branch after `if queued:`, and the dismiss() call in
#   _post_approval_response. approval_fallback.py is a new file and never conflicts.

git push --force-with-lease origin approval-telegram-fallback
NEW_SHA=$(git rev-parse approval-telegram-fallback)
echo "$NEW_SHA"
```

Then re-pin the install to the rebased commit (hermes picks the new tree up on the next plugin
reload/restart):

```bash
hermes plugins install https://github.com/ajaywood/hermes-conduit-notifier.git \
  --ref "$NEW_SHA" --force --yes-deps --enable
```

`--ref` **must** be a full 40-character commit SHA. `--force` reinstalls over the existing tree
(untracked files are kept); `--yes-deps` answers the dependency-consent gate non-interactively;
`--enable` skips the enable prompt.

## Abandon the fork (return to plain upstream)

```bash
hermes plugins install https://github.com/kaishi00/hermes-conduit-notifier.git --force --yes-deps --enable
```

That re-records `pinned: false` and the plugin returns to tracking upstream `main`, auto-updating as
before. Prefer this the moment upstream carries the fallback itself.

## Why the pin matters

`conduit_push` is a tracked, self-updating git install. An unpinned local edit is silently clobbered
by `hermes plugins update`, the Desktop "Update" button, or config-driven auto-apply
(`hermes_cli/plugins_auto_update.py`). A `--ref` install records `pinned: true`, and the auto-updater
skips pinned trees — that is the whole reason for this fork.

## If the plugin misbehaves after a rebase

```bash
# See the live plugin's log lines (the fallback logs to the gateway/agent log):
grep -n "Telegram approval fallback" /opt/data/logs/agent.log /opt/data/logs/gateway.log
# Roll back to the exact revision this fork was based on:
hermes plugins install https://github.com/kaishi00/hermes-conduit-notifier.git \
  --ref f31eacc9cd89d37550b9058643d3cabf10f8101a --force --yes-deps --enable
```
