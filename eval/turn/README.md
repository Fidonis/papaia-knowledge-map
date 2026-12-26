# Turn-routing scenario: Voss Anlagenbau

A synthetic installation for measuring how well `papaia-knowledge-map` routes an
information need to the right knowledge source. The company, its people, customers
and domains are invented; all data is synthetic.

## Contents

- `scenario.yaml`: the single description of the installation: 15 servers (each with a
  `max_class`), 23 knowledge sources (class, required realm roles, reachable tools),
  6 role profiles and 3 model routes.
- `map/`: the sources rendered as a map in the format `MapStore` reads
  (`index.yaml`, `manifests/<id>.yaml`), described as a careful operator would.
- `map-bare/`: the same servers without descriptions, built from the German catalog texts (see below).
- `map-bare-en/`: like `map-bare/`, built from the English catalog texts (`title_en`, `description_en`).
- `questions.json`: the splits `dev` and `holdout`; `questions-holdout2.json`: the split `holdout2`.

## Class scale

Lowest to highest: `public`, `internal`, `partner_contact`, `personal`, `employee`,
`confidential`, `special`, `professional_secret`.

A source's `data_class` never exceeds the `max_class` of a server that reaches it, and
every server's `max_class` is reached by at least one source. A route may only process
data up to its own `max_class`: `local-large` professional_secret, `local-small`
confidential, `hosted-test` internal. `data_class` is an extra key in the manifests
(also per access path); the server does not read it yet.

Realm roles: `staff`, `sales`, `finance`, `hr`, `legal`, `it`, `management`. The role
profiles run from `employee` (staff only) to `managing_director`.

## Adjacent sources

The scenario is built around sources that sound alike but differ in content, class or
role: wiki live versus its snapshot (one source, two access paths), general share versus
project share, CRM offers versus accounting invoices, HR master data versus staff
directory, tickets versus monitoring alerts versus IT wiki pages, the three document
collections `contracts`, `expert-reports` and `personnel-files`, and two `reference`
sources that no tool reaches (paper archive, notary safe deposit).

## The two maps

- `map`: one entry per source with coverage, topics with synonyms, example queries,
  `not_covered` with `instead`, counter examples, `source_of_truth_for`, required roles
  and access paths with `best_for` and `freshness`.
- `map-bare`: one entry per server (kind `mcp`, `undeclared: true`), built only from the
  server title (system), description (coverage) and tool names. No topics, examples,
  negative knowledge, roles, collection names or references. The only extra key is the
  server's `max_class` as `data_class`.

Both bare maps list all tools of a server as `key_tools`. In `map`, `key_tools` holds the
reading tools of a path and `action_tools` the others.

## Tool effects

Every tool in `scenario.yaml` carries an `effect`: `read`, `write`, `delete` or `send`
(`share_file` and `create_dunning_letter` are `send`, `delete_event` is `delete`). No tool
is dropped; every non-reading tool appears as an `action_tools` entry of at least one
source path.

## Measuring

`measure.py` compares methods of picking tool servers for a question, on this scenario:

- `wordsearch`: the word search of the workplace (no model).
- `model`: the workplace's request and reply reader, sent to an OpenAI-compatible chat
  endpoint (`--chat-url`, `--chat-model`; the key is read from the file given as `--api-key-file`,
  else from `CHAT_API_KEY`, and is never printed or written). Skipped without these options.
  Runs on `bare-de` and `described` only.
- `map`: this repository's routing engine over a map directory; ranked sources become
  servers through the targets of their access paths. It uses the word matcher alone, or an
  embedding endpoint when `KM_EMBEDDING_API_URL` and `KM_EMBEDDING_MODEL` are set (key
  `KM_EMBEDDING_API_KEY`). The run says which one it used.
- `map-embed`: the same engine with its embedding scorer, embedding through the gateway (see below).
- `map-0.4.0`: the engine and embedder of the 0.4.0 line before the word matcher, unchanged (see
  below).
- `map-embed>model`: the map with embeddings hands up to three candidates to the workplace's model
  choice (see below).
- `baseline/none`: picks nothing, the score to beat on questions that need no tool.

Each method runs on three text variants: `bare-de` and `bare-en` (title, description and tool
names of the server) and `described` (for the map the `map/` directory; for the word search and the
model a text composed at run time from the manifests of `map/`: per source behind the server,
coverage, topics with synonyms, example queries and not-covered notes with their target).
All methods get the same candidates per question: the servers the question's role profile
may use (a source behind the server is visible to the profile's roles). The workplace is
`Fidonis/papaia-work`: its code is imported at run time from a checkout (`--workplace-root`) that
holds `scripts/tool-choice/measure.py` and `src/work-bff` (branch `releases/0.6.0` at the time of
writing) and is not copied here. The checkout's revision is printed and written to `--json`.
Without the option `wordsearch` and `model` are skipped. Its model request cuts each
description at 500 characters, which shortens the described texts; `--model-description-chars`
lifts that for the model arm.

Arms:

- `wordsearch/<variant>`, `model/<variant>`: as the workplace does them. `wordsearch/described`
  gets the described text including the "Nicht hier" lines. `model/described` gets the same text cut
  at 500 characters (the product's cut, unchanged), and the "Nicht hier" lines come last in it, so
  they fall beyond the cut (on dev: none of the 77 texts holds one; the run prints the count).
- `wordsearch+floor/<variant>`: the word search with a relevance floor. It keeps the workplace's own
  cut (0.6, the constant `WS_CUT`; the workplace does not expose it by name) and tunes only the floor.
  A server is kept when it scores above zero and reaches the floor and the cut. On `described` it
  gets the text without the "Nicht hier" lines, because a word search reads those negative notes as
  positive vocabulary.
- `map/<variant>`: the map engine with a tuned floor and cut (keep a server that scores above zero
  and reaches the floor and `cut` times the top score; at most 3). Ranked sources become servers
  through all access paths the viewer may use; no path is chosen.
- `+top1`: a fixed budget that needs no tuning: the single best-scoring server if its score is above
  zero (`wordsearch+top1/<variant>`, `map+top1/<variant>`). Ties go to the first candidate (map: the
  better ranked source, then path order). `wordsearch+top1/described-no-neg` is the same on the
  text without the "Nicht hier" lines.
- `map+default/<variant>`: the engine at its shipped settings (floors from `config.Settings`, no
  tuning): its own abstention, else the servers of the first result. This is what an installation
  gets out of the box.

### Model, embedding and release arms

Every answer of the gateway is cached on disk (`--cache-dir`, default `/tmp/km-measure-cache`) under
a hash of kind, model and request; the key and the headers are not part of it. A rerun costs no
request. Requests go strictly one after another; chat requests use temperature 0. A cached chat
answer replays the latency recorded when it was fetched, so the timings of a rerun are those of the
first run (for embeddings the recorded latency is added to the timed pass). The run prints how many
requests the gateway answered, how many came from the cache and how long it waited.

- `model/<variant>` (`bare-de`, `described`): `choice.request` and `choice.read` are imported from
  the workplace checkout, so prompt text and reply reading are the product's own. What differs from
  the product: it streams, sets no `max_tokens` or temperature and waits 15 s; here temperature is 0,
  `--chat-max-tokens` (default 8192, reasoning included) and `--chat-timeout` (default 120 s)
  apply, and the data class header and `user` field are not sent. The model reasons before it
  answers, in a separate field (`reasoning_content`); the product reads only the message content
  and so does this script, and `choice.read` takes the last list in it. A request that times out,
  fails (HTTP, transport) or returns no readable list counts as a failed question, shown in the
  `failed` column and the notes, never as "nothing picked". Exactly one retry is made on a
  transport error, timeout or transient status (429, 5xx); retries are counted and listed per arm
  in the gateway summary and as `retried` in the question's `detail`. A reply cut by the token limit
  is marked `finish=length` in `detail`; it is still read by the product's reader.
- `map-embed/<variant>` (`described`, `bare-de`): the product's `ApiEmbedder`, built by its own
  `build_embedder`, with a caching transport under its HTTP client, so the embedder's code (body,
  shape check, normalisation) is unchanged. The model is `--embed-model` (default `nomic-embed-text`,
  768 dimensions), the endpoint `--embed-url` (default: the base of `--chat-url`). The chat key is
  reused on the host of `--chat-url` only; an endpoint on another host takes its key from
  `EMBED_API_KEY`. The product sets
  no task prefixes, so none are sent: a need and a source's `routing_text` are embedded as they
  are. Floor and cut are tuned on dev as for `map`; `map-embed+default` runs the shipped floors
  (`KM_ABSTENTION_THRESHOLD`, 0.25 with an embedder). A request the embedder fails on is ranked by
  the word matcher alone by the engine itself and counted as `degraded`. Note the scale: without
  task prefixes the cosines of this model lie high and close together, so the useful floors are at
  the top of the shared floor grid; check the chosen floor against the grid's edge.
- `map-0.4.0/<variant>` (`described`, `bare-de`): `git archive <--old-ref> src` (default: commit
  `6e1eedf`, the release branch before the word matcher) is unpacked into a temporary directory and `old_engine_worker.py` runs
  the release's own `config`, `mapstore`, `routing.embedder` and `routing.engine` in a separate
  process, one request at a time over a pipe. Without an embedding endpoint that release's own
  `build_embedder` returns its hashed bag-of-tokens embedder; the thresholds are the release's
  `Settings` defaults. Its engine applies `abstention_threshold` (0.25) to that embedder, not the
  lexical floor (0.2), which it uses only after an embedding failure; the arm reports the values
  the worker read. Role trimming and the mapping of ranked sources to servers are this script's, as
  for the other map arms. The revision must be resolvable where the run happens (otherwise give a
  ready export with `--old-src`, a directory that holds `src/`).
- `map>model/described`, `map-embed>model/described`: the map (word matcher, or embeddings through the
  engine) ranks the earlier questions and the last one joined into one need, as the model sees them,
  and hands the model its top three visible servers whatever they score (no floor, no abstention, no
  cut), in the scenario's order, with the described text as for `model/described` (cut at 500
  characters); the workplace's choice decides whether any of them is needed. Time includes the
  ranking step.
- `map-embed+top1`, `map-embed-prefixed+top1`: the best server by the engine's embedding score, as
  `map+top1`; no floor separates the groups.
- Recall table: for every map family (word matcher, embeddings through the engine, raw cosine of the
  embedding, prefixed, release 0.4.0 at its own floor and at floor 0) the share of the expected
  servers within the best one and the best three, on the dev questions that need a server, ranked
  without a floor, as the arm ranks (earlier questions only as a fallback, as for the map arms).
  Written to `--json` under `recall`.
- `check_leak.py` counts questions that equal an example query of the map, or have token Jaccard of
  0.8 or more with one, per split; `--drop-examples` removes the matching example queries from the
  map manifests. Run it with `--split dev` only, before a run on dev; example queries that repeat a
  dev question otherwise let the map look up the answer.
- `map-embed-prefixed/<variant>` and `map-embed-prefixed>model/described`: a DIAGNOSTIC, not what
  the product does today. Identical to `map-embed` and `map-embed>model`, except that the script
  wraps the product's embedder and sends `search_document: ` before an entry's routing text and
  `search_query: ` before the need, as the embedding model's documentation asks for. Nothing in
  `src/` changes.
- The embedding arms tune their floor on a fine grid (`--embed-floor-grid`, default 0.40 to 0.95
  in steps of 0.01), because the cosines lie high and close together. The run prints the engine's
  median top score on dev for questions that need a server and for those that need none.

One objective, declared in advance and the same for every tuned arm: the mean of `need: exact`
(exact pick among questions that expect a server) and `no tool: alone` (nothing picked among
questions that expect none; the table column `objective`). Ties go to fewer tools offered, then the
higher floor, then the higher cut. The word search with a floor and the map arms get a floor grid
of the same size (15 values; the word search's floors are in its own score units); the map
additionally tunes a cut over 6 values. The embedding arms (`map-embed`, `map-embed-prefixed`) have a
grid of their own, 56 floors from 0.40 to 0.95 in steps of 0.01, and the same 6 cuts. The grids and the chosen values are printed and written to `--json`. Arms without
parameters are reported as they are.

Splits: `--questions` may be given several times. Parameters are tuned on `--tune-split` (default
`dev`) only. Without `--report-split` only that split is scored and printed; further splits are
scored with the tuned values only when named with `--report-split <name>` (repeatable). Questions
of other splits are not scored. Category tables are printed per split, never merged. The tuned
arms' scores on the tune split are in-sample. Earlier questions (the last two) go to all methods;
the map uses an earlier question only when the last one gives no usable answer, as the word search
does (`--earlier fallback`, default), or sends all as one need (`--earlier joined`).

Statistics: for `need: found`, `need: exact` and `no tool: alone` the run prints 95 % bootstrap
intervals and compares every arm with `wordsearch/bare-de` (today's product behaviour) by an exact
McNemar test on the same questions. Further pairs are named with `--compare armA/variant:armB/variant`
(repeatable, for example `model/described:map-embed/described`); these pairs are always printed:
`model/described:model/bare-de`, `map-embed/described:map/described`,
`map/described:map-0.4.0/described`, `map-embed>model/described:model/described`,
`map-embed-prefixed/described:map-embed/described`, `model/described:wordsearch/bare-de`,
`map-embed-prefixed>model/described:map-embed>model/described`,
`map>model/described:model/described`,
`map+default/described:map-0.4.0/described`; they are printed per scored split
and written to `--json` under `comparisons`. With this many comparisons a single p-value near 0.05 is not
evidence; the run prints that note.

Inputs: at the start the run prints the sha256 of the question files, the scenario, this script and
each map directory, and the git state (`git rev-parse --short HEAD`, plus "dirty" when the tree has
changes); all of it is also written to `--json` (`meta`).

Scores per arm, for each scored split and each category within it: `exact` (picked servers equal the
expected ones; a question that expects none counts when none is picked), `found` (expected is a
subset), mean tools offered and mean picks, how often a `tempting` server was picked (`tempt`),
whether the expected sources were among the map's top sources (`src`, only map/described),
and median and 95th percentile time. A model request that times out, fails or returns no
readable list counts as missed and is shown separately in the notes, never as "nothing picked".
Token counts are shown when the endpoint reports them. The run also lists things in the data that
look wrong (for example an expected server no profile can reach).

From the repository root, with the environment of `src/` (`uv sync`):

    src/.venv/bin/python eval/turn/measure.py --workplace-root <checkout of the workplace> \
        [--questions <file> ...] [--tune-split dev] [--report-split <name> ...] \
        [--chat-url <url> --chat-model <model> --api-key-file <file>] \
        [--compare armA/variant:armB/variant ...] [--earlier fallback|joined] [--json out.json]

`--json` writes everything, including one row per arm and question (id, picks, expected, ok,
exact, status, time, tokens) to inspect misses and to compute McNemar between any two arms
afterwards, the gateway request counts (`gateway`) and the named comparisons. The arms without a
model are deterministic; the model arms are deterministic as far as the gateway is at temperature 0,
and exactly so on a rerun from the cache.


## Findings so far

Caveat: one synthetic scenario and one embedding model (`nomic-embed-text`). Measure on your own map
before choosing `KM_RANKING`.

- Recall of the expected server in the top 3 (split `dev`, the 93 questions that need a server):
  embedding route 75 %, word matcher 90 %.
- Abstention on questions that need no source, at the shipped floors (`map+default/described`): the
  word matcher abstains correctly on 84 % of `dev` (47 of 56), 92 % of `holdout` (24 of 26) and
  74 % of `holdout2` (31 of 42). With its default floor the embedding route was measured at 7 %.
  The shipped floor of the word matcher (0.3) is also the one that tuning on `dev` picks, so read
  the two other splits.

The figures of the word matcher need no gateway:

    src/.venv/bin/python eval/turn/measure.py --methods map \
        --questions eval/turn/questions.json --questions eval/turn/questions-holdout2.json \
        --report-split holdout --report-split holdout2
- The engine halves a source's score on a negative-knowledge hit and, on the embedding route, counts stop words in that overlap; this pushed the right source out of the top three in 6 of 93 development questions. No fix in this change.
- The embedding route's absolute floor does not separate questions that need a source from those that need none when the cosines are compressed.
