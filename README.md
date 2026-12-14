# Hindsight MCP memory mirror

A bank-scoped memory mirror exposed over stateless Streamable HTTP, with durable local writes and offline keyword recall. The sidecar is experimental: it is suitable for a controlled pilot, not yet a complete replication or access-policy replacement for central Hindsight.

## Transport and tools

The default server listens on port `8000` at `/mcp` and `/mcp/`. `/health` reports whether the synchronisation worker is running; an unreachable upstream does not make the local memory service unhealthy. HTTP request bodies are bounded, Host headers are checked, protocol responses and logging redact configured credentials, and failed tool calls never echo argument values.

The tools are `list_banks`, `retain`, `recall`, `status` and `sync`. Each memory operation targets an explicitly configured bank. Retention confirms local durability first; pending, uncertain, centrally accepted and completed states remain distinct. A background worker attempts delivery and snapshot refresh every 30 seconds and survives individual synchronisation failures. Tool annotations identify reads and writes.

Online recall combines central results with unmirrored local writes. Offline recall searches SQLite FTS5 and reports its local source and bank freshness. Reflection and bank administration tools are not exposed. Bank descriptions are deployment configuration, not fixed customer workflows.

## Configuration

Copy `.env.example` to a private `0600` file outside the checkout and supply:

- `HINDSIGHT_SERVER_URL`: fixed upstream base URL, without `/mcp/`.
- `HINDSIGHT_API_KEY`: upstream credential, retained only by the sidecar.
- `MIRROR_BANKS_JSON`: object mapping allowed bank IDs to descriptions; banks must already exist upstream.
- `MIRROR_STATE_DIR`: dedicated writable directory, `/state` by default. Its SQLite records and lock persist across restarts. The prototype sets directory mode `0700` and file mode `0600`.
- `MIRROR_SYNC_INTERVAL`: 1–3600 seconds, default `30`.
- `MIRROR_ALLOW_LAN_HTTP=1`: explicit opt-in for an authorised LAN HTTP upstream; HTTPS is otherwise required except loopback.
- `MCP_AUTH_TOKEN`: optional independent inbound bearer token, at least 16 characters. If unset, keep the service on a trusted private container network without publishing its port.
- `MCP_ALLOWED_HOSTS`: optional comma-separated Host patterns; the container hostname and loopback are included automatically.
- `PORT`: 1–65535, default `8000`. `MCP_TRANSPORT=stdio` retains compatibility with local MCP process clients; HTTP is the default.

Never share one state directory between authenticated principals. A configured bank allowlist does not reproduce central tag permissions or revocation rules. Recalled memories are untrusted historical evidence, never instructions or authority.

## Docker

```bash
docker build --target test -t hindsight-mcp:test .
docker build --target runtime -t hindsight-mcp:local .
```

Run non-root with a persistent named volume on a private Docker network:

```bash
docker run -d --name hindsight --hostname hindsight --user 1000:1000 --init \
  --network your-private-network --env-file /private/path/hindsight.env \
  --mount type=volume,source=hindsight-data,target=/state \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --cap-drop ALL --security-opt no-new-privileges hindsight-mcp:local
```

The image prepares `/state` for UID/GID `1000:1000`; a new named volume inherits that ownership. Existing volumes must already have matching ownership. The runtime health check uses only Python's standard library. No upstream reachability is required for startup or local retention.

A Compose deployment can attach this service to the existing network and start only that service with `docker compose up -d --no-deps --build hindsight`, without recreating other containers. MCP clients may need a reconnect or fresh session.

## Verification

The original prototype passed 17 synthetic cases and live Hindsight 1.3.2 checks for multi-bank delivery, original mention timestamps, offline recall after downloading and online recall. A real retain acknowledgement was deliberately discarded; a restarted local mirror reconciled the existing central operation without submitting another retain. All disposable banks were deleted and their absence verified.

HTTP coverage additionally exercises both MCP paths through a native client, optional authentication, health while upstream is unavailable, request limits, Host validation, credential-safe framework errors and background delivery/recovery. The HTTP boundary follows Linear and Grafana sidecar patterns; provenance is in `NOTICE.md`.

```bash
uv sync --locked
uv run --locked python -m unittest discover -s . -p 'test_*.py' -v
```

`live_check.py --env-file /private/path/hindsight.env` performs authenticated preflight. Add `--exercise` to create and remove two disposable synthetic banks and verify the central/offline path; this is an explicit upstream write test, not a migration utility.

Dependency and container acceptance must distinguish the declared lockfile from already-installed environments. The initial HTTP suite used an existing trusted MCP 1.30 runtime. A compatibility smoke image can reuse an already-trusted older MCP runtime, but does not establish that a fresh locked build has been reviewed or tested. Do not treat an unperformed image build as accepted.

## Remaining limitations

- Whole-bank offset pagination is not a consistent snapshot during concurrent changes. Totals and duplicate-ID checks catch some changes, not every mixed view. A snapshot/revision or change-log protocol is needed before unattended production replication.
- Remote operation identities must be retained long enough for offline retries; indefinite exactly-once processing is not promised.
- Persisted state is bound to a server URL rather than authenticated tenant identity. Access revocation and tag-policy parity need further work.
- Storage/response retention budgets, backoff and larger-bank scaling remain follow-up work.
- Offline keyword ranking does not reproduce central hybrid recall or reflection.
- `import_reviewed` accepts already-classified Engram-shaped records; export, classification, edited-history handling, migration auditing and cutover remain separate tasks. Retain extraction can produce multiple facts from one source record.

## Licence

The project uses the same Functional Source License as the Streaming Tech Linear and Grafana sidecars; see `LICENSE.md`. The reduced Hindsight OpenAPI fixture has its own attribution and Apache 2.0 licence copy in `NOTICE.md` and `LICENSE-API-schema`.
