# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]


### Changed

- The knowledge map builds and checks with papaia-kit 0.6.0.

## [0.4.0] - 2026-12-26

The map can say which tool servers may be offered to a person for a
conversation, ranks by a word matcher on request without any embedding call,
offers the standard operations of the platform contract and reads catalogs
with widgets. Nothing needs to change in a deployment to start; the notes under
Migration list what behaves differently after the update.

### Added

- `describe_access` and `check_access`, the standard operations of the kit's
  `exposes.v1` ("Rights check"), as MCP tools. `describe_access` names the ids
  of the entries the account may read (`source` scope, sorted, present also
  when empty) and that it may report outcomes, with `as_of`. `check_access`
  answers per asked entry, in the asked order, whether the account has `read`,
  `write` or `delete`: `read` follows the role trimming; `write` and `delete`
  are never granted; unknown, hidden and acknowledged entries are all `false`.
  Input that does not fit is refused with the `invalid_input` error envelope
  and the sent correlation id. Every recorded `report_outcome` writes one
  `papaia.audit/1` row (#19).
- `list_candidates` (MCP) and `POST /api/v1/candidates`: the tool servers
  that may be offered to a person for a conversation of a given `data_class`.
  The map lists what it permits for that person and class; it does not
  enforce access, each server still checks the person's token itself. Each
  candidate has `server_id`, `source_ids`, `system`, a role-trimmed plain-text
  `text` for the caller's model (coverage, topics with synonyms, what is not
  covered and where to look instead, example questions; 1600 characters), the
  remaining `tools` (every operation counts; a tool whose class limit is below
  the conversation's class is withheld), `key_tools`, `tools_withheld`,
  `max_class` (the lowest limit among the remaining tools), `class_checked` and
  `unverified`. `excluded` lists servers with the reason `class_too_high` (no
  tool left) or `no_access` (what `describe_source` acknowledges to the
  person). Further fields: `abstention_code` (`no_visible_sources` when
  `candidates` and `excluded` are both empty), `map_hash`, `as_of`. The
  optional `questions` (up to 3) only order the list, by the word matcher over
  the entries the person may see; no embedding call is made and nothing is
  recorded in the telemetry. Servers hidden from the person appear nowhere.
  - A tool or server without a known class limit is kept and marked
    `class_checked: false`; a caller that must not offer unchecked servers has
    to drop them itself. The top-level `limits` says where the limits come
    from: `catalog` (read), `none` (no catalog), `invalid` (a catalog is
    configured but never read validly) or `stale` (a valid catalog was read
    and the file has since broken or gone: the last valid catalog stays in
    use and a lowered limit in the broken file is not applied). The operator
    gets one warning line for `invalid` and `stale`.
  - A server whose describing entries only concern tools withheld for the
    class is `unverified`, and its text says why. A source declares the
    server of the same id also without an access path.
  - Answers: an unknown `data_class` is 422 over REST and a tool error over
    MCP; any other bad input (more than 3 questions, a question that is not a
    non-empty string of at most 500 characters, a body that is not a JSON
    object or carries another field than `questions` and `data_class`) is 400.
  - The text budget keeps one note per distinct target server and clips long
    notes before it drops any.
- `KM_RANKING` (`auto`, `lexical`, `embedding`; default `auto`, the behaviour
  of 0.3.1). `lexical` ranks by the word matcher even when an embedding
  endpoint is configured and never calls it; `embedding` fails at startup
  without an endpoint. Ranking quality depends on the embedding model, the
  word matcher needs none, and `eval/turn/README.md` shows how to measure on
  one's own map.
- Routing answers carry `mode`: `embedding`, or `lexical` when the word
  matcher alone ranked the request (no endpoint, or the endpoint failed).
  The draft check of the entry editor reports it as well.

### Changed

- Without an embedding endpoint, routing ranks by a word matcher over the
  structured fields of each source (system name, topic labels and synonyms,
  example queries, coverage), with German and English stop words, light
  stemming, compound matching and rarity weights counted over the whole map.
  It replaces the hashed bag-of-tokens fallback; scores are the share of the
  need's weighted words a source accounts for, between 0 and 1. A request on
  which a configured embedding endpoint fails is ranked by the same word
  matcher, stays marked `degraded` and is judged against the lexical floor.
- Negative knowledge (`not_covered`, `counter_examples`) of requests ranked by
  the word matcher compares normalised words (case, umlauts, stop words,
  stems), so a note declared as "Rechnung" fires on "Rechnungen". Requests
  ranked by an embedding keep the exact-token comparison of 0.3.1, and scores,
  grades and ambiguity are unchanged there.
- The vendored `papaia-kit` is the kit release v0.5.0 (commit `6ca6c8a`, wheel
  SHA-256 `8b812f9b...ce09ef`). A platform catalog whose entries carry start-page
  `widgets`, an operator-lowered `data_class_declared` or a gateway model name
  without the `papaia-` prefix is read. Before, the reader refused such a
  catalog as a whole, and the map kept the last valid inventory, or none on the
  first start. Widgets are not part of the map (#26).
- A path of an inventoried server is visible when the entry and the path are:
  a person sees the server over a path only if they satisfy the roles of the
  entry and of the path (before, the path's roles replaced the entry's). This
  applies to `describe_source`, `list_topics` and `list_candidates`.
- Errors of the MCP tools that are not input errors, and a map that was never
  loaded, no longer name the map directory to the caller (REST answers 503);
  the detail stays in the log.
- The audit rows of this server are recorded under the catalog id
  `knowledge-map` (before: `knowledge-map.sources`).
- The startup log and the admin settings report what actually ranks (`lexical`
  under `KM_RANKING=lexical`, also with an endpoint set).
- The reason text of `no_match_unmapped` and the navigator prompt now say that
  an undescribed server is used only when the caller offers it, and last. The
  prompt no longer describes the `handling` label as a note for the user only
  and points the model to `list_candidates`.

### Migration

None is required. What differs after the update without any setting changed:

1. **Ranking.** Without `KM_EMBEDDING_API_URL` the relevance floor is now
   `KM_LEXICAL_ABSTENTION_THRESHOLD` (default 0.3) instead of
   `KM_ABSTENTION_THRESHOLD` (default 0.25). The score is a different quantity
   (a share of the need's weighted words, not a cosine), so a value you
   calibrated for the old fallback does not carry over; set the new variable
   if you did. With an endpoint, scores, floor, grades and ambiguity are
   unchanged, except that a request on which the endpoint fails is ranked by
   the word matcher against the lexical floor, whose default rose from 0.2 to
   0.3.
2. **Path visibility.** A person must satisfy the roles of the entry and of the
   path to see a server over a path. Where a path carried roles the entry did
   not allow, `describe_source` and `list_topics` now show less than before.
3. **Errors.** MCP callers see a neutral message instead of the text of an
   unexpected server error; the detail is in the log. REST answers 503 for a
   map that could not be loaded.
4. **Audit.** Rows carry the catalog id `knowledge-map`; adjust a filter that
   matches `knowledge-map.sources`.
5. **Callers.** The map offers three more tools (`describe_access`,
   `check_access`, `list_candidates`); a caller that lists tools sees nine.

## [0.3.1] - 2026-12-16

Security release: the image takes further Debian fixes. The server itself is
unchanged; no configuration change is needed.

### Security

- The image takes the Debian 13 security fixes for CVE-2026-136270 (`libc6`,
  `libc-bin` 2.41-12+deb13u6), CVE-2026-107494 and CVE-2026-124709
  (`libssl3t64`, `openssl`, `openssl-provider-legacy` 3.5.10-1~deb13u1) and
  CVE-2026-150246 (`passwd`, `login.defs` 1:4.17.5-0+deb13u1).
  `docker/check-image-packages.sh` asserts these versions as well.

## [0.3.0] - 2026-11-30

Tokens are checked by the shared check chain of the platform kit, and
connected MCP servers are inventoried from the platform catalog. Both changes
are breaking; the steps under Migration carry a 0.2.0 deployment over.

### Changed

- **Breaking:** tokens are checked by the shared check chain of the platform
  kit (`papaia-kit` 0.1.0, vendored). A token must carry exactly the audience
  `OIDC_AUDIENCE`, come from a client released in the allow list file
  (`AUTHZ_ALLOWLIST_FILE`) and belong to a person; service account tokens are
  refused. The `scope` claim, `realm_access` and `resource_access` are never
  read; roles come from the flat `roles` claim (#10).
- **Breaking:** `OIDC_AUDIENCE` takes one audience. `OIDC_ALLOWED_AZP` and
  `OIDC_ROLES_CLAIM` are no longer read; the server refuses to start when
  they are set, so no deployment runs with weaker checks than it expects.
  `OIDC_ISSUER_URL` must be the exact https issuer. `OIDC_JWKS_CACHE_TTL`
  now ranges from 30 to 3600 (default 300).
- Refusals answer with `application/problem+json` (`PK-AUTH-001`,
  `PK-ACCESS-001`) and write one `papaia.audit/1` row to the logger
  `papaia_knowledge_map.audit`. The rows go to standard error as plain JSON
  lines regardless of `LOG_LEVEL`.
- **Breaking:** connected MCP servers are inventoried from the platform
  catalog (`KM_CATALOG_FILE`, default `/run/papaia/platform/services.json`),
  read with the kit's catalog reader. A new catalog entry appears as
  `mcp.<catalog id>` without a change to the map or the settings.
  `access[].key_tools` of a path into a catalog entry are that entry's
  operation names; undeclared names are dropped and logged. While the
  catalog file exists, rendered manifests of kind `mcp` are ignored (#11).
- The admin map view reports the catalog reader's state under `catalog`.
- CI checks the catalog reader against the shared reader vectors of the
  pinned kit (`papaia-kit conformance catalog-consumer`).
- The vendored `papaia-kit` is the kit release v0.1.0, the kit's first
  release (commit `b0d9d81`, wheel SHA-256 `e95ed57a...89a7e2`), copied
  unchanged from the GitHub release and checked against its `SHA256SUMS`.
  The kit's `LICENSE` (MIT) lies next to the wheel; the kit brings
  `jinja2` and `markupsafe`.

### Migration

1. Mount the directory holding the allow list (`azp-allowlist.json`)
   read-only and point `AUTHZ_ALLOWLIST_FILE` at the file in it (the compose
   example takes the host directory from `AUTHZ_SECURITY_HOST_DIR`). Without
   a valid file every token is refused.
2. Remove `OIDC_ALLOWED_AZP` and `OIDC_ROLES_CLAIM`; set `OIDC_AUDIENCE` to
   `mcp-knowledge-map` only.
3. Callers that forwarded tokens of another audience exchange them for this
   audience instead.
4. Mount the platform directory holding `services.json` read-only (the
   compose example takes it from `PAPAIA_PLATFORM_HOST_DIR`). Point access
   paths at catalog ids (`target: paperless.documents`) instead of chat client
   server names, and name only operations the entry declares in `key_tools`.

### Removed

- `python-jose` (with `ecdsa`, `rsa`, `pyasn1`, `six`).

### Security

- The image takes the Debian 13 security fixes for CVE-2026-124851
  (`libzstd1` 1.5.7+dfsg-1+deb13u1) and CVE-2026-85091 (`zlib1g`
  1:1.3.dfsg+really1.3.1-1+deb13u1). Both build stages start from
  `python:3.12-slim` pinned by digest; the runtime stage upgrades only these
  two packages to the exact fixed versions.
- CI builds the image on every pull request, checks the fixed package
  versions (`docker/check-image-packages.sh`) and fails on any HIGH or
  CRITICAL Debian finding that has a fixed version.
- The image leaves out two test vectors of the vendored kit
  (`papaia_kit/_data/vectors/audit.v1.json` and `correlation-id.json`).
  They hold token-shaped example values that a receiver must refuse; no
  runtime code reads them. The builder stage removes exactly these two files
  and fails when either is missing; the vendored wheel is unchanged (its
  dist-info `RECORD` still lists them). `docker/check-image-packages.sh`
  asserts that both are absent and the kit is present.
- The image scan in CI sets `scanners: vuln,secret` explicitly and fails on
  any secret found in the image as well as on fixable HIGH or CRITICAL
  Debian findings.
- The CI workflow also runs on pushes to `releases/**`, so every milestone
  head gets the full CI.

## [0.2.0] - 2026-11-16

First published release; 0.1.0 was never released on its own, so this
entry also lists the initial server.

### Added

- Handling labels: a manifest's `handling` (`classification`,
  `personal_data`, enum values only) is passed to `describe_source` and to
  every visible routing result as an informational label. Invalid labels are
  dropped as a whole; `acknowledge` stubs never carry one.
- Entry kinds `source`, `reference`, `mcp` and `agent`; several access paths
  per source (`mcp`, `rag`, `a2a`, `none`) with `best_for`, freshness and
  per-path roles.
- Abstention codes `no_match`, `no_match_unmapped` and `no_visible_sources`;
  undeclared MCP servers are routed as unverified hints.
- Tools `plan_lookup`, `find_agent` and `report_outcome`, the resource
  `knowledge-map://index` and the prompt `navigator`.
- REST API under `/api/v1/` with the same authentication and trimming.
- Several accepted audiences and an authorized-party allowlist.
- Admin API under `/admin/api/` (map, simulation as a role, telemetry
  aggregates, gold-set runs with history, refinement suggestions).
- Admin probe of an unsaved entry (`/admin/api/probe`): where its example
  questions would land, before the entry is written, for the manager's entry
  editor.
- Refinement suggestions mined from telemetry and outcome reports, with
  support thresholds, masking, injection screen, caps and gold-set
  counter-check.
- Telemetry retention, learning modes and outcome records; gold-set
  evaluation with a development / held-out split shared by CLI and admin API.

- Initial MCP server: `find_knowledge_source`, `describe_source` and
  `list_topics` over a platform-rendered knowledge map, with OIDC/JWKS
  authentication, deterministic role-based trimming (`hidden` /
  `acknowledge`), centroid routing with negative-knowledge redirects,
  calibrated abstention, ambiguity reporting, a lexical fallback embedder
  and JSONL routing telemetry.

### Changed

- Governance metadata (any key starting with `governance`, plus
  `classification`, `personal_data`, `data_subjects`, `ropa_ref`,
  `exceptions` and the renderer's wiring facts `chat_menu`,
  `static_credentials`, `model`) is stripped from `describe_source`, the
  REST API and the admin map view, also inside access paths. It never feeds
  routing text or the topic index.
- Telemetry in `aggregate` learning mode (the default) masks need and domain
  texts when writing them and stores timestamps at day precision; `full`
  keeps them verbatim with full timestamps; `off` drops both.
- The role-profile hash in telemetry is an HMAC-SHA256 keyed with a random
  per-installation salt (`telemetry-salt` in the telemetry directory, mode
  0600). Hashes written before this change are not comparable with new ones;
  they age out with the retention window.
- Admin stats list an unmatched need only when it comes from at least
  `KM_REFINE_MIN_PROFILES` distinct role profiles (and at least three times).
- Admin stats and suggestions carry a `telemetry` block (`enabled`,
  `learning_mode`, `retention_days`, `min_profiles`, `min_occurrences`); the
  admin map settings add `refine_min_profiles` and `refine_min_occurrences`.
- The navigator prompt states that handling labels are informational.
- Masking moved into its own module shared by telemetry and refinement.
- Dependencies: the `fastmcp` requirement is `>=3.2,<5` (#6); the locked
  version stays at 3.4.11.

### Security

- `find_agent` and `describe_source` name in an agent's `uses` only servers
  and entries the caller may know exist; an agent bundling a hidden source
  no longer reveals it.
- The v0.1 fields `mcp_server` and `key_tools` of a routing result, and the
  tools listed for `unmapped_servers`, come only from the access paths the
  caller may use: a path's own `required_roles` hide its server and tools
  there as well.
- Input caps on every surface: need, domain and task at most 500 characters,
  ids at most 200, at most 20 needs per plan (each of them routed), `k` must
  be an integer. REST answers violations with 400 and bodies over 16 KB with
  413; MCP tools answer with a tool error. Admin simulation validates `roles`
  and `k`; the admin probe answers a malformed draft with 400.
- Telemetry views never read day files past the retention window, also while
  no write has deleted them yet.
- An admin token that is shorter than 24 characters or looks like a
  placeholder (`CHANGE_ME`, `GENERATE_…`, …) disables the admin API with a
  log line instead of guarding it.

[Unreleased]: https://github.com/Fidonis/papaia-knowledge-map/compare/v0.4.0...main
[0.4.0]: https://github.com/Fidonis/papaia-knowledge-map/releases/tag/v0.4.0
[0.3.1]: https://github.com/Fidonis/papaia-knowledge-map/releases/tag/v0.3.1
[0.3.0]: https://github.com/Fidonis/papaia-knowledge-map/releases/tag/v0.3.0
[0.2.0]: https://github.com/Fidonis/papaia-knowledge-map/releases/tag/v0.2.0
