# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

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

[Unreleased]: https://github.com/Fidonis/papaia-knowledge-map/commits/main
