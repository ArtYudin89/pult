# Global subscription observations (P2)

This is a local implementation. A passing test or a prepared bundle does not mean
that the production server or an existing coordinator has switched versions.

The page is `#usage`, reached through **Лимиты** in the sidebar. It shows each
producer/host and each native provider window separately. Missing values stay
unknown; rounded Factory values carry ≈. Old successful data stays visible with
its original time after an error. A producer being offline differs from stale
provider data. Heartbeat values are a separate supplementary source.

Automatic page reads: 3300 seconds. Manual page reads: at least 60 seconds.
Display staleness: 3900 seconds. The browser refreshes saved state every 5 seconds;
that does not read subscription accounts. Existing run observation/control and
fresh task-budget measurement retain their own intervals and original baselines.

## Activation order

1. Review exact source SHA and back up the target code and DB. Check current live
   runner/group ownership before changing any running process. Deployment is a
   separate authorized step through `deploy/deploy.ps1`; do not copy an overlay
   blindly onto an unrelated version or overwrite unfamiliar changes.
2. Deploy the server, its three standard-library modules `pult_participants.py`,
   `pult_usage.py`, `pult_global_usage.py`, and static assets including `usage.js`.
   The installer checks importability before touching the installed application.
   The server never reads local account credentials or runs quota clients.
3. In a reviewed private coordinator config, enable the page collector explicitly:

   ```json
   {
     "global_usage": {
       "enabled": true,
       "pool_refs": {
         "codex": "codex-local",
         "kimi": "kimi-local",
         "qwen": "qwen-local",
         "factory": "factory-local",
         "claude": "claude-local",
         "google": "google-local"
       }
     }
   }
   ```

   Refs are operator labels, never tokens, email addresses, native file paths or
   verified account identities. Use separate producer actors/keys per host. Change
   a pool ref when changing the corresponding configured account; old provider
   cache is then discarded. No participant model/effort/budget/minutes is changed.
4. Once the coordinator's own queue/group is free, switch the verified code using
   the supported launcher. Check GET `/api/usage`, then the rendered page on PC and
   phone, manual refresh and the idle path. Never resume an old run just to test it.

The collector uses official existing sources without prompts: Codex app-server,
Kimi local usage, Factory native /limits, the Qwen web entitlement via a dedicated
Chrome profile (one-time web login; see `docs/qwen-usage.md`, visible-page bridge as
fallback), and the Antigravity Language Server quota summary. Claude remains
unavailable until account recovery. No login automation, paid API, Extra Usage or
credits purchase is implied.

Google/Antigravity: `read_google()` POSTs `RetrieveUserQuotaSummary` to the running
official client's local Language Server. The endpoint and CSRF token come from the
IDE child environment (`ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`) or from
the client's own discovery files `~/.gemini/antigravity/daemon/hub_*.json`
(newest first; dead ports fall through). Groups become separate ratio windows
(`remainingFraction` is the source value, used is derived); a zero remaining marks
the provider exhausted, disabled or amount-only buckets are not invented windows.
Without a live Language Server the provider stays unavailable. The token is never
logged, returned or pushed to the server. The read is local and spends no model quota.

## API and recovery

Authenticated poll uses `usage_enabled:true`, then a server-issued ownership binding.
`global_usage` envelopes use sequence/collection IDs and native snapshots. Owners
and producer identity are server-derived. `GET /api/usage` is filtered by current
ownership/delegation; models' inherited owner role is insufficient for global read.
`POST /api/usage/refresh` takes `operation_id` and optional canonical `sources` IDs.
Exact retry returns the original receipt after checking current access; changed
targets conflict. Accepted multi-source requests are atomic; each source reports
its own result. A request is not evidence of collection completion.

The producer stores a public-only `global-usage.json` outbox in its private work
directory. It keeps terminal results until server ACK. In-flight restart reports
interrupted; loss of the file restores the server's counter/state without replaying
reads. Ownership changes discard caches and prior heartbeat. Quota snapshots and
pending operations remain in namespaced meta entries when rolling back code.

To disable, remove/disable `global_usage` and safely restart only the free
coordinator. Last snapshots remain visible and eventually stale/offline. Restore
code only when destination SHA still matches the candidate; preserve later edits.
Do not roll back a live DB or erase memory/results to disable this feature.
