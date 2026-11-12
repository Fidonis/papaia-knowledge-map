# papaia-knowledge-map

A knowledge-source directory for company assistants, exposed as an
OIDC-secured MCP server.

When one assistant sits in front of several company systems (CRM, wiki,
document archive, vector search, …), picking the *right* source is the
dominant failure mode — not generating the answer. This server holds a small,
machine-generated map of where knowledge lives, what each source explicitly
does **not** cover, and how to reach it, and lets the model ask:

```
find_knowledge_source(need="escalation procedure for a service incident")
→ ranked references: source, match grade, why, tools to use, freshness
```

The map answers with references, never with content — a directory, not a
search engine.

## Tools

| Tool | Purpose |
|---|---|
| `find_knowledge_source(need, domain?, k?)` | Rank the sources for a distilled information need. Returns match grades, reasoning, access hints, freshness — or a calibrated abstention when nothing fits. |
| `describe_source(source_id)` | The full manifest of one source: coverage, explicit non-coverage, example queries, access path. |
| `list_topics()` | Compact role-trimmed index of all usable sources. |

## Design rules

- **Deterministic access control before the model.** Incoming bearer tokens
  are validated against the OIDC issuer (JWKS, audience, expiry); map entries
  are trimmed to the caller's realm roles before any ranking or serialisation.
  The language model consumes a pre-trimmed map — it is never the policy
  enforcer. By default a denied entry is invisible (its existence can itself
  be sensitive); entries may opt into `on_denied: acknowledge` to surface as
  an explicit "exists, requires role X" stub instead.
- **Negative knowledge is first-class.** Each source declares what it does
  *not* cover and where that content lives instead; the router demotes
  declared non-coverage and boosts the declared alternative. Thematically
  adjacent-but-wrong sources are the failure mode that matters.
- **Honesty over confidence.** Entries carry a freshness TTL and are served
  *marked* as stale, never silently dropped; when no source clears the
  relevance floor the server abstains instead of ranking noise; a too-close
  call is reported as ambiguous instead of silently resolved.
- **Generated, not hand-maintained.** The map is rendered by the platform
  from machine-readable declarations; this server only reads it. Manual
  knowledge belongs in overrides at render time.
- **Runs without a GPU.** Routing uses one embedding centroid per source via
  any OpenAI-compatible endpoint; without one it falls back to a
  deterministic lexical scorer, so the server stays functional with zero
  model dependencies.

## Map input

The server reads a rendered map from `KM_MAP_DIR`:

```
<KM_MAP_DIR>/index.yaml            # compact topic index
<KM_MAP_DIR>/manifests/<id>.yaml   # one manifest per source
```

A manifest (unknown keys are tolerated):

```yaml
id: wiki.main
system: "Company Wiki"
coverage: "Process documentation, onboarding, error-code knowledge; since 2021"
topics:
  - { id: org.processes, label: "Processes", synonyms: [SOP, workflow] }
not_covered:
  - { what: "customer contacts and deals", instead: crm.main }
example_queries: ["how do I request vacation"]
counter_examples: ["revenue of customer X"]
required_roles: [user]          # realm roles that may see this entry
on_denied: hidden               # hidden (default) | acknowledge
source_of_truth_for: [org.processes]
mcp_server: wiki
key_tools: [search_pages, get_page]
content_hash: "sha256:…"
generated_at: 2026-11-13T02:10:00Z
valid_until: 2026-11-20T02:10:00Z
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `OIDC_ISSUER_URL` | — (required) | Issuer / realm URL |
| `OIDC_AUDIENCE` | — (required) | Expected `aud` claim |
| `OIDC_JWKS_CACHE_TTL` | `3600` | JWKS cache, seconds |
| `OIDC_ROLES_CLAIM` | `roles` | Flat claim carrying realm roles (`realm_access.roles` fallback) |
| `KM_MAP_DIR` | `/map` | Rendered map directory (read-only) |
| `KM_EMBEDDING_API_URL` | — | OpenAI-compatible base URL (`…/v1`); unset → lexical fallback |
| `KM_EMBEDDING_API_KEY` | — | Key for that endpoint |
| `KM_EMBEDDING_MODEL` | `nomic-embed-text` | Embedding model name |
| `KM_ABSTENTION_THRESHOLD` | `0.25` | Relevance floor below which the server abstains |
| `KM_AMBIGUITY_MARGIN` | `0.05` | Top-2 margin reported as ambiguous |
| `KM_DEFAULT_K` / `KM_MAX_K` | `4` / `8` | Result list size |
| `KM_TELEMETRY_DIR` | — | JSONL routing telemetry (role-hash only, no identifiers); unset → off |
| `MCP_HOST` / `MCP_PORT` / `MCP_PATH` | `0.0.0.0` / `8200` / `/mcp` | Transport (streamable-http) |
| `LOG_LEVEL` | `INFO` | Logging |

## Running

```sh
cd src
uv sync
OIDC_ISSUER_URL=https://auth.example.org/realms/myrealm \
OIDC_AUDIENCE=mcp-knowledge-map \
KM_MAP_DIR=/path/to/map \
uv run python main.py
```

Or via container: see `docker/docker-compose.yml`. `/health` is auth-exempt.

## Evaluation

Routing quality is deployment-specific — measure it, do not assume it.
`eval/` ships a gold-set format (question → expected sources) and a runner
that reports Hit@k, completeness for multi-source questions and abstention
precision against a configured embedder:

```sh
cd src && uv run python ../eval/run_eval.py ../eval/goldenset.example.yaml
```

Calibrate `KM_ABSTENTION_THRESHOLD` against your gold set before trusting
abstentions.

## Development

```sh
cd src
uv run ruff check .
uv run pytest
```

Tests are hermetic: they use the lexical embedder and a temp-dir map, no
network, no model.
