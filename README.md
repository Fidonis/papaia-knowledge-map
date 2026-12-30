# papaia-knowledge-map

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
Maintained by **Fidonis** · See [TRADEMARK.md](TRADEMARK.md) for the trademark notice.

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

## Tools, resource, prompt

| Tool | Purpose |
|---|---|
| `find_knowledge_source(need, domain?, k?)` | Rank the sources for a distilled information need. Returns match grades, reasoning, every access path the caller may use with what it is best for, freshness — or an abstention with a machine-readable `abstention_code`. |
| `plan_lookup(needs)` | Route the parts of a multi-subject question in one call; returns the routing per part and the combined access paths to enable. |
| `find_agent(task)` | Rank agents (delegation targets) for a whole task — kept apart from the knowledge sources. An agent's `uses` lists only servers and entries the caller may know exist. |
| `describe_source(source_id)` | The full manifest of one entry, access paths and an agent's `uses` trimmed to the caller's roles. |
| `list_topics()` | Compact role-trimmed index of all usable sources and agents, plus connected servers the map knows nothing about. |
| `list_candidates(questions?, data_class?)` | The tool servers this account may be offered for a conversation, with the text a caller's model chooses by, and the servers left out with their reason. See [Candidates](#candidates-for-a-conversation). |
| `report_outcome(need, source_id, outcome, better_source_id?)` | Feedback after using a source: `answered`, `partial`, `empty` or `wrong_source`. Raw material for refinement suggestions. |
| `describe_access()` | Standard operation of the platform contract: the ids of the entries this account may read (`resource_type: source`, right `read`) and that it may report outcomes (`outcome_report`, `*`, right `write`), with `as_of`, when the map was loaded. Ids only, no titles or content; entries that are only acknowledged (`on_denied: acknowledge`) are not readable. |
| `check_access(resources, right)` | Standard operation: per entry (`{"type": "source", "id": ...}`, 1 to 100), in the given order, whether this account has `right` (`read`, `write`, `delete`). `read` follows the role trimming; `write` and `delete` are never granted, the map is maintained through the admin API. Unknown, hidden and acknowledged entries are all `false`. |

Input limits are the same on every surface: `need`, `domain`, `task` and each of the (at most 3) `questions` at
most 500 characters, ids at most 200, at most 20 needs per `plan_lookup`
(every one of them is routed), `k` an integer. MCP tools answer a violation
with a tool error, REST and the admin API (including a malformed probe
draft) with 400; REST bodies over 16 KB get 413. `describe_access` takes no
field and `check_access` exactly `resources` and `right`; input that does not
fit either is refused with a JSON-RPC error whose `data` is the error envelope
of class `invalid_input` (`PK-INPUT-001`) with the sent correlation id.

| Resource / prompt | Purpose |
|---|---|
| `knowledge-map://index` | The role-trimmed index as compact plain text (< 2 KB for ~10 sources), for a system prompt. |
| prompt `navigator` | The working rules for an assistant that answers through the map, so every client follows the same loop. |

## Design rules

- **Deterministic access control before the model.** Incoming bearer tokens
  pass the shared [check chain](#check-chain) (issuer, single audience,
  released client, persons only); map entries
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
- **Ranking quality depends on the embedding model; the word matcher needs
  none.** Routing runs either on one embedding centroid per source (any
  OpenAI-compatible endpoint) or on a deterministic word matcher over the
  structured fields of each source (system name, topic labels and synonyms,
  example queries, coverage). Choose with `KM_RANKING` (`auto`, `lexical`,
  `embedding`; see [Configuration](#configuration)) and measure on your own
  map with `eval/turn/README.md`.

## Map input

The server reads a rendered map from `KM_MAP_DIR`:

```
<KM_MAP_DIR>/index.yaml            # compact topic index
<KM_MAP_DIR>/manifests/<id>.yaml   # one manifest per entry
```

Every entry has a `kind`:

| kind | What | Routed by |
|---|---|---|
| `source` (default) | A knowledge source — where information lives | `find_knowledge_source` |
| `reference` | A place where information lives that no tool reaches (a file share without a connector, a paper archive). Results tell the caller to name the location and call nothing. | `find_knowledge_source` |
| `mcp` | A connected MCP server, inventoried from the [platform catalog](#connected-servers-from-the-platform-catalog). With `undeclared: true` (no source describes it) it is routed as an *unverified* last hint, or only named in `no_match_unmapped` abstentions (`KM_ROUTE_UNDECLARED=false`). | see left |
| `agent` | A delegation target bundling access paths and instructions, in the chat client or over Agent2Agent | `find_agent` |

A source can be reachable over **several access paths** — the wiki live over
its MCP server *and* as a snapshot in the vector index. Each path says what it
is best for; paths may narrow visibility with their own `required_roles`:

```yaml
id: wiki.main
kind: source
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
access:
  - via: mcp                    # mcp | rag | a2a | none
    target: MediaWiki           # MCP server name / Agent Card URL
    key_tools: [search_pages, get_page]
    best_for: "current pages, exact titles"
    freshness: live
  - via: rag
    target: Qdrant
    collection: wiki
    key_tools: [search_collection_by_text]
    best_for: "semantic search across all pages"
    freshness: "nightly snapshot"
    required_roles: [staff]     # optional, narrows this path only
content_hash: "sha256:…"
generated_at: 2026-11-13T02:10:00Z
valid_until: 2026-11-20T02:10:00Z
```

An agent reachable over Agent2Agent:

```yaml
id: agent.offers
kind: agent
system: "Offer assistant"
coverage: "Prepares customer offers: checks customer status, fetches prices"
delegate_when: "the user wants an offer drafted"
uses: [CRM, ERP]
required_roles: [sales]
access:
  - { via: a2a, target: "https://agents.example.org/offers/.well-known/agent-card.json",
      skills: [draft_offer] }
```

The v0.1 single-path form (`mcp_server` + `key_tools`, top level or under
`access:`) is still read and becomes one `mcp` path. Routing results still
carry the v0.1 fields `mcp_server` and `key_tools`; both are derived from the
paths the caller may use, so a path's own `required_roles` hide its server
and tools there as well.

### Connected servers from the platform catalog

Inside the platform the core renders the catalog `platform/services.json`
(format `papaia.platform-services/1`) and mounts it read-only. The server
reads it from `KM_CATALOG_FILE` with the platform kit's catalog reader:
schema check with unknown fields rejected, per-entry `content_hash`, the last
valid version kept when the file is broken, a changed file picked up within
30 seconds. The reader is the one of the vendored papaia-kit 0.6.0
(`kit.lock`), so it reads every catalog field of that kit release, among them
the start-page `widgets` of an entry, the operator-lowered
`data_class_declared` and model names without the `papaia-` prefix. Widgets
are display hints for the start page: the map neither serves nor routes to
them, and an entry with widgets yields the same map entry as without. Every
entry with `kind: mcp` becomes one entry of kind `mcp` with the id
`mcp.<catalog id>`:

- **A new catalog entry appears in the map without any change** to the map or
  the settings; a removed one leaves it.
- **Ids are shared.** A source whose `id` equals the catalog entry's `id`, or
  that names that `id` as the `target` of an `mcp` or `rag` access path,
  describes the server; every other server is `undeclared`.
- **`access[].key_tools` are operation names of the catalog entry.** A name the
  entry does not declare is dropped from the answer and logged: a tool without
  a description has an unknown effect and the highest data class, so the map
  never recommends it. The inventory entry itself recommends only operations
  with effect `read`.
- `describe_source` shows each operation with `effect` and `data_class_max`
  exactly as the catalog declares them, and the entry's provenance (`id`,
  `provider`, `version`, `content_hash`). Internal addresses, audiences,
  approved clients and schemas never reach a caller.
- An inventoried server inherits the roles of the sources that reach it, so a
  server behind a hidden source stays hidden too.
- The catalog is the only inventory: while the file exists, rendered
  manifests of kind `mcp` are ignored. Without the file (stand-alone
  operation without the platform) the rendered map is served as it is.
- The catalog's entry of this server (audience `OIDC_AUDIENCE`) is not listed.

The admin map view (`/admin/api/map`) reports the reader's state under
`catalog` (`ok`, `absent`, `error` naming place and rule only, `digest`).

## Handling labels

A manifest may carry a **handling label** — the effective classification and
personal-data category of the entry, as set by the operator in the platform's
governance file:

```yaml
handling:
  classification: confidential  # public | internal | confidential | strictly_confidential | unclassified
  personal_data: ordinary       # none | ordinary | special | criminal | unknown
```

The label is a transparency label. It is passed through to `describe_source`
and to every visible result of `find_knowledge_source` / `plan_lookup` so an
assistant can mention it to the user where it matters. It grants no access,
removes no entry from any answer and selects no model. The class limits that
`list_candidates` applies come from the platform catalog (`data_class_max` per
operation), not from this label. Each target system still checks the person's
token and rights itself, and which model may process which data is a matter of
the model gateway's teams and keys (e.g. LiteLLM) and of the agent bindings in
the chat client.

Rules the server applies:

- Only the two enum fields are kept. A label with a missing field, a value
  outside the enums or anything but plain enum strings is dropped as a whole;
  extra keys are discarded. Free text cannot reach the model through it.
- Callers who cannot see an entry get no label: `acknowledge` stubs carry
  only the source id, system name and required roles.
- Governance metadata itself (classification and personal data as entered by
  the operator, data subjects, record-of-processing references, exceptions,
  add-on `governance_proposal` blocks) belongs in the operator's governance
  file, not in manifests. Should a manifest carry such keys anyway — or any
  key starting with `governance`, or the renderer's wiring facts
  `chat_menu`, `static_credentials`, `model` — they are stripped from
  `describe_source`, the REST API and the admin map view, and they never
  feed the routing text, the topic index or `list_topics`.

## Candidates for a conversation

The map says which tool servers may be offered for a person and for the data
class of a conversation; each server still checks the person's token itself,
and the caller's own model decides which of the offered servers a question
needs. `list_candidates` (MCP) and `POST /api/v1/candidates` (REST, same
bearer and role trimming as every other operation) return those servers, the
texts a model needs to choose among them, and the servers left out with the
reason.

Request, both fields optional:

```json
{ "questions": ["How many vacation days do I have left?"], "data_class": "employee" }
```

A request without a body is the request without both fields. A body that is
not a JSON object, or that carries any other field, is a 400 (a tool error over
MCP): a misspelled `data_class` must not be answered as "no class given".

- `questions`: up to 3 strings, newest last. They **never filter**. They only
  order the candidates, by the word matcher over the entries the person may
  see (no embedding call, nothing recorded in the telemetry), so that a caller
  that has to cut the list can cut at a sensible place. Order is score
  descending (the newest question counts fully, older ones less), then
  `server_id`; without questions it is `server_id`. Entries the person cannot
  see do not influence it.
- `data_class`: the class of the conversation on the platform scale (`public`,
  `internal`, `partner_contact`, `personal`, `employee`, `confidential`,
  `special`, `professional_secret`). An unknown label is a 422 (REST) or a tool
  error (MCP).

Response:

```json
{
  "candidates": [
    {
      "server_id": "hr",
      "source_ids": ["hr.leave"],
      "system": "Human resources",
      "text": "Covers: Leave requests and absences.\nTopics: leave (vacation, absence)\nNot covered: leave policy itself -> Company wiki [server: wiki]\nExample questions: how many vacation days are left?",
      "key_tools": ["get_leave"],
      "tools": [{ "name": "get_leave", "effect": "read", "max_class": "employee" }],
      "tools_withheld": 0,
      "max_class": "employee",
      "class_checked": true
    }
  ],
  "excluded": [{ "server_id": "crm", "reason": "no_access" }],
  "class_checked": true,
  "limits": "catalog",
  "map_hash": "sha256:...",
  "as_of": "2026-12-26T08:00:00Z"
}
```

- `server_id` is the catalog id of the server (the access-path target of the
  sources that reach it); `source_ids` are the entries that describe it,
  `system` its catalog title.
- `text` is one plain-text field for the caller's model, trimmed to the
  roles exactly as `describe_source` trims (a `not covered` pointer to an entry
  the person may not know is cut, the statement stays). Lines in reading
  order: `Covers`, `Topics` (with synonyms), `Not covered` (with where to look
  instead and that server's id), `Example questions`. Length budget: 1600
  characters. Space is given in another order: coverage first (at most 40 %;
  every source of the server gets a share), then the `Not covered` notes (a
  note that points back to the same server is left out; one note per distinct
  target server comes first, and long notes are clipped before any is
  dropped), then topics, then examples. Pressure therefore cuts examples and
  synonyms first. A server described by very many sources can still lose the
  notes of its last sources.
- `tools`, `key_tools`, `tools_withheld`, `max_class`: every operation of the
  server counts, whatever its effect. With `data_class` given, a tool whose
  `data_class_max` (the platform catalog's limit, the highest class the
  operation may receive) is below the conversation's class is not listed and
  counted in `tools_withheld`. `max_class` is the lowest limit among the tools
  that remain, the class up to which everything listed is usable; absent when
  no limit is known. `key_tools` are the names the map recommends, from the
  remaining tools.
- `class_checked` on an entry is true only when a class was given and the
  server has tools, all with a known limit. A valid platform catalog states
  `data_class_max` for every operation, so a tool without a limit does not
  occur there. These cases leave an entry unchecked or doubtful, and the
  top-level `limits` says which one applies:
  - `limits: "catalog"`, a server without operations in the catalog: it has no
    tools to limit, stays on offer and is `class_checked: false`.
  - `limits: "none"`, no catalog configured (or none on disk): no limits are
    known, every entry is `class_checked: false` and `tools` is empty.
  - `limits: "invalid"`, a catalog is configured but no valid version could be
    read (one missing limit invalidates the whole catalog): the map serves no
    connected servers and no limits, every entry is `class_checked: false`.
    The operator sees one warning line in the log and the rule in the admin
    map view.
  - `limits: "stale"`, a valid catalog was read, but the file has since become
    invalid or has gone: the map keeps using the last valid catalog (dropping
    it would be worse), so servers and limits are those of the last valid
    version and a lowered limit in the broken file is **not** applied. Entries
    keep `class_checked: true` for what that catalog states. A caller that
    must act on current limits should treat `stale` like unchecked data (offer
    nothing, or only what it considers safe) and may tell the user the map is
    out of date; a caller that accepts the last valid state can go on. The
    operator sees one warning line and the rule in the admin map view; the
    answer names no path.
  An unchecked server stays on offer for every class, the highest included,
  because the platform treats an undeclared class as the highest; a caller
  that must not offer unchecked servers has to drop the entries with
  `class_checked: false` itself, and can use `limits` to tell the user why
  nothing is left. The top-level `class_checked` is true only when a class was
  given and every candidate is checked.
- `unverified: true`: the server is inventoried, nothing declared reaches it
  and so no entry describes it; its text is its catalog description and tools.
  A server reached only through entries the person cannot see does not appear.
  A server whose entries are all about tools withheld for the class is marked
  `unverified` as well, because nothing describes what is left for this
  conversation: `source_ids` is empty, and the text says why and names the tools
  that remain.
- `excluded[].reason`: `class_too_high` (every tool of the server is limited
  below the conversation's class) or `no_access` (the person lacks the role;
  only the servers whose own inventory entry `describe_source` acknowledges to
  this person as existing, nothing more). Servers hidden from the person
  appear in neither list and cannot be told from unknown ones.
- `abstention_code: "no_visible_sources"`: `candidates` and `excluded` are
  both empty, so this account may be offered nothing (this includes a person
  who sees only references, which no tool reaches).
- `map_hash`: hash over id and content hash of the entries the person may see;
  `as_of`: when the map was loaded. Neither says anything about hidden entries.

## Abstentions and the no-harm contract

The map orders a caller's sources and, through `list_candidates`, says which servers may be offered; an abstention is not a refusal to look elsewhere where the caller offers it.

| `abstention_code` | Meaning | Expected caller behaviour |
|---|---|---|
| `no_match` | No mapped source covers the need | Say the information is not available in the connected systems — final |
| `no_match_unmapped` | No mapped source covers it, but `unmapped_servers` are connected that describe nothing | Use one only if the caller offers it for this conversation (`list_candidates` marks it `unverified`), and say it is undescribed; never before a described source |
| `no_visible_sources` | This account may see no source | Say access is missing, not that the information does not exist |

`degraded: true` (embedding backend down, ranked by the word matcher alone)
likewise allows broader searching. Every routing answer carries `mode`:
`embedding`, or `lexical` when the word matcher alone ranked the request.

## Integrating other assistants

Any MCP client or server — a team assistant, a bot, a workflow engine — can
use the map **with the identity of its user**, never with a service account:
the map must not become a way around role trimming.

1. **Identity.** Exchange the user's token for one with this server's
   audience (OAuth 2.0 Token Exchange, RFC 8693). The token must carry
   exactly the audience `mcp-knowledge-map`, and the calling client (`azp`)
   must be released for it in the allow list (see [Check chain](#check-chain)).
   Tokens of service accounts are refused.
2. **Surface.** MCP at `MCP_PATH`, or REST with the same bearer:

   | Method | Path | Body |
   |---|---|---|
   | POST | `/api/v1/route` | `{"need": "...", "domain"?: "...", "k"?: 4}` |
   | POST | `/api/v1/plan` | `{"needs": ["...", "..."]}` |
   | POST | `/api/v1/agents` | `{"task": "..."}` |
   | GET | `/api/v1/topics` | — |
   | POST | `/api/v1/candidates` | `{"questions"?: ["..."], "data_class"?: "internal"}` |
   | GET | `/api/v1/sources/{id}` | — |
   | POST | `/api/v1/outcome` | `{"need", "source_id", "outcome", "better_source_id"?}` |

3. **Contract.** Send a distilled need, not the raw question; use only the
   returned access paths and `key_tools`; call nothing for a `reference`;
   honour `abstention_code`; report the outcome afterwards (best effort).

A server built on FastMCP can mount the map as a proxied sub-server and
forward the user's bearer per request; the map then appears inside the
assistant's own tool list.

## Check chain

Every request on the MCP path and under `/api/v1/` passes the check chain
that all servers of the platform share, in this order:

1. Signature (RS256 or ES256) against the issuer's keys, exact `iss`, access
   token type (`typ: Bearer`), `exp`/`iat`/`nbf` with 30 s tolerance.
2. `aud` is exactly `OIDC_AUDIENCE`. A token with several audiences passes
   only with `AUTHZ_TRUST=platform` and only from the chat client.
3. `azp` is released for this audience in the allow list.
4. The token belongs to a person (it carries a session id `sid`). Service
   accounts are refused with 403, also when the allow list names their client.
5. The effect `read` is released for that `azp`.

The `scope` claim is never read. Roles come from the flat `roles` claim only;
`realm_access` and `resource_access` are ignored.

The allow list is a JSON file, generated from the released pairings and
mounted read-only:

```json
{
  "version": 1,
  "audiences": {
    "mcp-knowledge-map": {
      "papaia-studio-gateway": ["read"],
      "assist-gate": ["read"],
      "flow-engine": ["read"]
    }
  }
}
```

A changed file is read again without a restart. Mount the directory that
holds the file, not the file itself (the compose example does): a generator
that replaces the file (write and rename) is then seen inside the container,
while a single-file mount would keep the old list until a restart. A missing,
empty or invalid file refuses every token. Refusals answer with `application/problem+json`
(`PK-AUTH-001` with 401, `PK-ACCESS-001` with 403) and never tell the reason;
the reason is in the server log. Each refusal writes one `papaia.audit/1` row
(`result: denied`, catalog id `knowledge-map`, with `sub`, `azp`, `aud` and the
correlation id, never any part of the token) as a JSON line to the logger
`papaia_knowledge_map.audit`.
That logger has its own level and handler: the rows go to standard error as
plain JSON lines regardless of `LOG_LEVEL` and are not passed to the root
logger.

Every recorded `report_outcome` writes one `papaia.audit/1` row of its own to the
same logger: `event: operation`, `result: allowed`, `role: server`, catalog id
`knowledge-map`, operation `report_outcome`, effect `write`, with `sub`,
`azp`, `aud` and the correlation id of the request. Reading tools write no row.

The admin API is not part of the chain; it stays behind `KM_ADMIN_TOKEN`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `OIDC_ISSUER_URL` | — (required) | Exact issuer of the tokens (`iss`), https |
| `OIDC_AUDIENCE` | — (required) | The one audience of this server, `mcp-knowledge-map` |
| `OIDC_JWKS_CACHE_TTL` | `300` | Seconds after which the issuer's keys are fetched again (30–3600) |
| `AUTHZ_ALLOWLIST_FILE` | `/run/papaia/security/azp-allowlist.json` | Allow list of calling clients; mount its directory read-only |
| `AUTHZ_TRUST` | `addon` | `platform` admits a token with several audiences from the chat client |
| `AUTHZ_UPSTREAM_ORIGINS` | — | JSON object: chain holder → its one allowed origin |
| `KM_MAP_DIR` | `/map` | Rendered map directory (read-only) |
| `KM_CATALOG_FILE` | `/run/papaia/platform/services.json` | Platform catalog (read-only), absolute path; absent → stand-alone operation |
| `KM_RANKING` | `auto` | `auto`: embedding when an endpoint is configured, else the word matcher. `lexical`: the word matcher even with an endpoint; no embedding call is ever made. `embedding`: as `auto` with an endpoint; startup error without one. Quality depends on the embedding model; measure with `eval/turn/README.md` |
| `KM_EMBEDDING_API_URL` | — | OpenAI-compatible base URL (`…/v1`); unset → word matcher |
| `KM_EMBEDDING_API_KEY` | — | Key for that endpoint |
| `KM_EMBEDDING_MODEL` | `nomic-embed-text` | Embedding model name |
| `KM_ABSTENTION_THRESHOLD` | `0.25` | Relevance floor below which the server abstains |
| `KM_LEXICAL_ABSTENTION_THRESHOLD` | `0.3` | The floor when the word matcher alone ranks (`KM_RANKING=lexical`, no endpoint, or the endpoint failed); its score is a share of the need's weighted words, not a cosine, so `KM_ABSTENTION_THRESHOLD` does not apply there |
| `KM_AMBIGUITY_MARGIN` | `0.05` | Top-2 margin reported as ambiguous |
| `KM_DEFAULT_K` / `KM_MAX_K` | `4` / `8` | Result list size |
| `KM_ROUTE_UNDECLARED` | `true` | Route undeclared MCP servers as unverified candidates |
| `KM_TELEMETRY_DIR` | — | JSONL routing telemetry and refinement state; unset → off |
| `KM_TELEMETRY_RETENTION_DAYS` | `30` | Raw records older than this are deleted on the next write and never read again; `0` disables telemetry |
| `KM_LEARNING_MODE` | `aggregate` | `off`: no need texts kept; `aggregate`: need texts masked when written, timestamps at day precision; `full`: need texts verbatim, full timestamps |
| `KM_REFINE_MIN_OCCURRENCES` / `KM_REFINE_MIN_PROFILES` | `5` / `3` | Support a refinement candidate needs |
| `KM_REFINE_MAX_LEARNED_EXAMPLES` | `10` | Cap on learned example queries per source |
| `KM_ADMIN_TOKEN` | — | Bearer for the admin API, at least 24 random characters (e.g. `openssl rand -hex 32`); unset, shorter or placeholder-like (`CHANGE_ME`, `GENERATE_…`) → admin API absent, with a log line |
| `KM_GOLDSET_PATH` | — | Gold set used by the admin API (evaluation, counter-checks) |
| `MCP_HOST` / `MCP_PORT` / `MCP_PATH` | `0.0.0.0` / `8200` / `/mcp` | Transport (streamable-http) |
| `LOG_LEVEL` | `INFO` | Logging verbosity; audit rows of refusals are written at every level |

## Admin API

For a management interface; guarded by `KM_ADMIN_TOKEN` (not OIDC — the
caller is the management service, which checks its administrators and audits
on its own side). Absent unless a usable token is set (see
`KM_ADMIN_TOKEN`).

| Method | Path | Returns |
|---|---|---|
| GET | `/admin/api/map` | Every entry, unrestricted (governance keys stripped, handling label kept), plus effective settings |
| POST | `/admin/api/simulate` | Routing and agents for `{"need", "roles": [...] \| null}` — not recorded |
| POST | `/admin/api/probe` | Where up to 10 questions would land if an unsaved entry `{"entry", "questions", "replaces"?}` were part of the map; each question is ranked against the entry without itself among its examples, as the administrator, not recorded and not cached |
| GET | `/admin/api/stats?days=14` | Telemetry aggregates plus the `telemetry` block below; an unmatched need appears only with at least 3 occurrences from at least `KM_REFINE_MIN_PROFILES` distinct role profiles |
| GET | `/admin/api/goldset` | The configured gold set |
| POST | `/admin/api/eval` | Gold-set run (all / development / held-out), appended to the history |
| GET | `/admin/api/eval/history` | Past runs |
| GET | `/admin/api/suggestions?days=28` | Refinement suggestions with evidence and counter-check |
| POST | `/admin/api/suggestions/{id}/decision` | `{"decision": "accepted" \| "rejected"}` |

`/admin/api/stats` and `/admin/api/suggestions` carry the rules the telemetry
runs under, so a management UI can show them next to the data:

```json
"telemetry": {
  "enabled": true,
  "learning_mode": "aggregate",
  "retention_days": 30,
  "min_profiles": 3,
  "min_occurrences": 5
}
```

The `settings` of `/admin/api/map` carry the same values as
`learning_mode`, `telemetry_retention_days`, `refine_min_profiles` and
`refine_min_occurrences`.

## Refinement

The map improves from use, but never by itself. Weekly (or on demand) the
server mines its telemetry and outcome reports for five kinds of
**suggestions**: example queries, delimitations (`not_covered` with
`instead`), source-of-truth decisions, declarations for undeclared servers,
and new gold questions. An administrator accepts or rejects each; accepted
ones become operator overrides at render time.

Guardrails: minimum support from several distinct role profiles (one user
cannot mint a suggestion), masking of mail addresses, phone and long numbers,
an injection screen, a cap on learned examples per source, a counter-check
against the development part of the gold set (a held-out 30 % stays
untouched), and rejected suggestions never return.

Need texts are personal data as soon as they derive from user questions.
In the default `aggregate` mode need and domain texts are masked before they
are written (mail addresses, phone numbers, IBAN-like strings, long digit
runs) and records keep the day only, not the time; `off` keeps neither text.
Callers appear only as a keyed hash (HMAC-SHA256) over their role set; the
key is a random salt created per installation in the telemetry directory
(`telemetry-salt`, mode 0600) — keep it with the records, delete it to make
old hashes unlinkable to new ones. That is pseudonymised, aggregated material — masking catches
common patterns, not every name. Keep the retention short, choose
`KM_LEARNING_MODE=off` where needs must not be stored at all, reserve `full`
for short, deliberate analysis periods, and list the telemetry in your record
of processing activities.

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
`eval/` ships a gold-set format (question → expected sources, optionally the
role set to ask as) and a runner that routes every question exactly as a
caller would and reports Hit@1/Hit@3, completeness for multi-source
questions, MRR and abstention precision/recall/F1 — for ten or more questions
also split into development and held-out parts:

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

Tests are hermetic: routing runs on the word matcher (or a fake embedder) over
a temp-dir map, no network, no model.

The image's base is pinned by tag and digest. Debian security fixes the
pinned base does not carry yet are taken in the runtime stage as exact
versions, each with its CVE id. The builder stage leaves out the kit's two
token-shaped test vectors (`audit.v1.json`, `correlation-id.json`), so the
secret scan of the image stays on without an exception. After a build, check
the package versions, the absence of those two files and the presence of the
kit in the image:

```sh
docker build -t papaia-knowledge-map:dev .
docker/check-image-packages.sh papaia-knowledge-map:dev
```

## About Fidonis

`papaia-knowledge-map` is built and maintained by **Fidonis** as part of the
papAIa stack. We help companies run their own AI infrastructure end to end —
open source, open standards, no vendor lock-in.

If you are building a similar self-hosted stack and want to talk shop, drop
by at [fidonis.de](https://fidonis.de).

## License

`papaia-knowledge-map` is released under the [MIT license](LICENSE) —
*Copyright (c) 2026 Fidonis GmbH and contributors.*

- See [`TRADEMARK.md`](TRADEMARK.md) for the trademark notice covering the
  name "Fidonis" and the project name `papaia-knowledge-map`.
- See [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) for the licenses
  of the third-party Python dependencies bundled with this project.
- The platform kit `papaia-kit` is vendored (wheel and its `LICENSE`, pinned
  by SHA-256 in `kit.lock`). It is MIT-licensed.
- See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the *Inbound = Outbound (MIT)*
  rule and the list of license categories that contributions may not
  introduce without prior approval.
