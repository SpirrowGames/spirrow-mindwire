# MindWire dogfooding operator runbook

Operator-facing runbook for running the Phase 1 dogfooding loop. Design
rationale lives in `docs/feature-3-design.md`; this file is the
*procedure*.

Established by Feature 3-A sub-PR 3 (chatroom
`T-feat3-d3-single-writer-crack` msg-131 §3/§4, C1 + C2). Keep this in
sync with the watcher / `mindwire-mcp-server` config defaults.

## 1. Service startup order (dependency direction)

1. **phanthand** — file-access layer the watcher depends on.
   - `cd <spirrow-phanthand repo>` → `uv run phanthand`
   - default listen `http://127.0.0.1:7300`, config `config.yaml`
   - health: `curl http://127.0.0.1:7300/health` → `{"success":true,...}`
2. **MindWire watcher** — dispatch side. *Removed in T-unified-stop-watchdog PR-3 (2026-12); kept here as history.*
   - `cd <spirrow-mindwire repo>`
   - `PHANTHAND_API_KEY=<value-from-phanthand-config>` set
   - `uv run mindwire-watcher`
   - `ANTHROPIC_API_KEY` not required (bundled claude CLI OAuth carries over)
3. **mindwire-mcp-server** — claude.ai-side write+read entry point
   (Feature 3-A sub-PR 2 + Feature 3-C read tools). Single-writer
   crack (sub-PR 3) starts once claude.ai writes through this server.
   - **Stable secret (set up once, then never again)** — chatroom
     `T-mcp-apikey-persistence` msg-140 decide (Option A): the API key
     is a *persisted* secret, **not** a per-session throwaway. This
     kills the recurring "regenerate key + re-sync Claude Desktop +
     restart Desktop" friction (root cause of the 2026-05-17
     connect-failure incident).
     - **First time only**: generate one key and store it at
       `<data_dir>/config/.mcp_api_key`, then lock it down to
       owner-only read (= env-var blast-radius parity):
       - Linux/macOS:
         ```
         umask 077
         python -c "import secrets;open('<data_dir>/config/.mcp_api_key','w').write(secrets.token_urlsafe(32))"
         chmod 600 <data_dir>/config/.mcp_api_key
         ```
       - Windows (PowerShell):
         ```
         $f="$env:USERPROFILE\spirrow-mindwire-data\config\.mcp_api_key"
         $b=New-Object byte[] 32;[System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
         Set-Content $f ([Convert]::ToBase64String($b).TrimEnd('=').Replace('+','-').Replace('/','_')) -NoNewline -Encoding ascii
         icacls $f /inheritance:r /grant:r "$($env:USERNAME):R"
         ```
     - **Set the Claude Desktop connector token to this same value
       once** (`claude_desktop_config.json` → `mindwire-participant`
       entry; see §5). After that, neither side ever changes again.
   - **Every launch**: source the stable file into the env, don't
     regenerate:
     - Linux/macOS: `MINDWIRE_MCP_API_KEY=$(cat <data_dir>/config/.mcp_api_key) uv run mindwire-mcp-server`
     - Windows: `$env:MINDWIRE_MCP_API_KEY=(Get-Content "$env:USERPROFILE\spirrow-mindwire-data\config\.mcp_api_key" -Raw).Trim(); uv run mindwire-mcp-server`
   - The env-var contract is unchanged (name still
     `MCPServerConfig.api_key_env` = `MINDWIRE_MCP_API_KEY`; the server
     still reads the *env*, never the file directly — file→env is an
     operator-side step). Server having a config option to read the
     file itself (`api_key_file`) is **deferred** (Option B) until an
     observed driver shows the one-line source step is itself a
     friction; see GitHub #48.
   - `uv run mindwire-mcp-server` (foreground; Ctrl-C to stop)
   - default bind `http://127.0.0.1:7400/mcp`
   - **gitignore note** (override case only): the default `data_dir`
     (`~/spirrow-mindwire-data`) is *outside* the repo, so the secret
     file is never git-tracked. If you override
     `MINDWIRE_PATHS__DATA_DIR` to a path *inside* a git repo, add
     `**/config/.mcp_api_key` (or the whole `config/`) to that repo's
     `.gitignore` — operator responsibility.
   - **server-rename sync note**: the file name `.mcp_api_key` and the
     env var `MINDWIRE_MCP_API_KEY` carry an `mcp` token on the
     *server-name axis*. F3-C renamed the server
     (`mindwire-write` → `mindwire-participant`) but deliberately kept
     the env-var name unchanged (decide msg-136). If a future rename
     ever changes `MCPServerConfig.api_key_env`, sync the stable file
     name + this recipe + the Desktop connector token in lock-step
     (naming-hygiene follow-up anchor, msg-139 §4-Q2).

## 2. Phase 1 dogfooding resume pre-checklist (run once at sub-PR 3 completion)

This checklist is a **phase-switch gate**, not a periodic task — it is
run exactly once when MVP (sub-PR 1-3) completes and Phase 1 dogfooding
resumes (msg-131 §3, the deliberate anti-rot framing: a single clear
trigger event, not "manual/periodic"). Do not skip it before resuming.

1. **Schema migration dry-run** — verify existing threads are v2-clean:

   ```
   uv run mindwire-migrate-v1-to-v2 --dry-run
   ```

   Run without `--dry-run` if any thread is still v1 (idempotent;
   safe to re-run).

2. **`mindwire-mcp-server` standalone smoke** — see §3 Step 1.

3. **Cross-process integration test — manual e2e** (D2-6 invariant true
   verify, true process separation):

   ```
   uv run pytest -m manual
   ```

   CI skips this by default (`addopts -m "not manual"`); this gate is
   the only place it is expected to run. It launches a real
   `mindwire-mcp-server` subprocess and smoke-checks health + auth.

## 3. Triage flow — "claude.ai isn't working"

Isolate **server bug** vs **connector misconfig** by checking in this
order (msg-131 §4, C2). The server can be smoked with repo primitives
alone — no extra harness.

### Step 1: server-only health (repo primitives, no claude.ai involved)

```
cd <spirrow-mindwire repo>
export MINDWIRE_MCP_API_KEY="<your-key>"
uv run mindwire-mcp-server &        # standalone start

# auth smoke — no token must be rejected:
curl -s -o /dev/null -w "%{http_code}" \
     -X POST http://127.0.0.1:7400/mcp
# expect: 401

# wrong token must still be rejected:
curl -s -o /dev/null -w "%{http_code}" \
     -X POST -H "Authorization: Bearer wrong" \
     http://127.0.0.1:7400/mcp
# expect: 401

# valid token must NOT be 401 (MCP-level response instead):
curl -s -o /dev/null -w "%{http_code}" \
     -X POST -H "Authorization: Bearer $MINDWIRE_MCP_API_KEY" \
     http://127.0.0.1:7400/mcp
# expect: not 401
```

- **Any expectation fails → server-side bug.** Fix the server before
  touching the claude.ai connector; the two debug tracks must not be
  mixed.
- All pass → server is healthy; proceed to Step 2.

### Step 2: claude.ai connector configuration (only after Step 1 passes)

1. In claude.ai web, configure the MCP connector with the server
   address (`http://<host>:7400/mcp`) and the API key.
2. Issue a claude.ai-side test invoke against a dedicated test thread.
3. Step 2 failure with Step 1 passing ⟹ connector / auth-config issue,
   not a server bug.

Triage order is always **server → connector**.

## 4. Observation paths

- event log: `<data_dir>/logs/threads/<ULID>.jsonl`
- replies: `<data_dir>/threads/<ULID>/messages/NNN-from-{cai|cc}.md`
- meta: `<data_dir>/threads/<ULID>/meta.yaml`
- **race-gap metric** (Feature 3-A sub-PR 3, D3-1): grep the watcher
  log for `startup_scan race-gap summary:` — each watcher startup emits
  one line (`scanned=.. gap_detected=.. gap_rate=.. anomalies=..`).
  Summing `gap_detected`/`scanned` across startups is the quantitative
  input for the sub-PR 4 (2-phase-commit re-design) trigger. The
  race-rate → trigger threshold itself is intentionally **not** fixed
  here — it is decided in the sub-PR 4 propose against real
  observation (msg-131 §5). Known blind spot: a same-filename silent
  overwrite leaves no structural trace; a dogfooding report of "meta
  consistent but message content unexpected" is the signal to revisit
  runtime conflict detection (see `docs/feature-3-design.md` §2.4).
- read-tool relay (Feature 3-C): the claude.ai-participant side uses
  `mindwire_list_threads` (find "my-turn" threads — filter on the
  returned `awaiting_from`) then `mindwire_get_thread` (pull the latest
  reply body) instead of hand-pasting from Claude Desktop. Both are
  read-only (zero file writes), so they do not perturb the race-gap
  metric above.

## 5. Server rename — connector config update (Feature 3-C)

Feature 3-C renames the advertised MCP server name from
`mindwire-write` to `mindwire-participant` (chatroom
`T-feat3-read-overview` msg-136 論点 4, user-approved 2026-05-16). The
server now serves both the 3 write tools **and** the 2
claude.ai-participant read tools, so a `-write` name is a semantic
mismatch; the api-key boundary is re-framed onto the audience axis.

**What changed:** only the advertised server name. **Unchanged:** the
process / CLI (`uv run mindwire-mcp-server`), the bind address
(`http://127.0.0.1:7400/mcp`), the api-key env var
(`MINDWIRE_MCP_API_KEY`), and the api-key value.

**Operator action (out-of-repo, one-time):** in
`%APPDATA%\Claude\claude_desktop_config.json`, rename the connector
entry key `mindwire-write` → `mindwire-participant` (the `mcp-remote`
bridge command, URL, and `Authorization: Bearer <token>` header stay
exactly as they were). Then **fully restart Claude Desktop** (tray →
Quit, not just close the window) so it reloads the config. Verify in
the server log that the `mcp-remote` handshake completes and a
`ListToolsRequest` returns the 5 tools (3 write + 2 read).

If the entry is left as `mindwire-write`, the bridge still connects
(the JSON key is a client-side label), but the names drift from the
server's advertised identity and from this runbook — rename it to keep
operator mental model and logs aligned.
