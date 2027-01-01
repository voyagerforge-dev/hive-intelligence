"""Typed settings for the OKF serving + eval package (env / .env backed)."""
from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from hive.gen.config import parse_temperature


class Settings(BaseSettings):
    # populate_by_name keeps constructor kwargs working on the renamed System One fields;
    # the environment names they read are the aliases below.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    bifrost_base: str = ""
    bifrost_api_key: str = ""
    # Evaluation harness only; serving makes no model calls. Provider ids, not gateway
    # aliases: the estate calls OpenRouter directly since 2026-09-06 and OpenRouter has
    # no alias layer, so an id missing that prefix - `deepseek-v4-flash` rather than
    # `deepseek/deepseek-v4-flash` - resolves nowhere.
    #
    # Selection stays on the April release, not the dated July 31 one that was asked for: on real
    # selection prompts 0731, unlike this one, produced no usable `card_ids` list,
    # emitting a different JSON schema (`doc_id`, `score`) or nothing at all.
    #
    # The id below carries no date suffix, and is provider-qualified already. Observed on
    # OpenRouter 2026-09-06: `deepseek/deepseek-v4-flash` and the `-0731` id were separate
    # catalogue entries with different creation timestamps and different context windows,
    # and the floating alias carried a distinct `-latest` name - so the undated id named
    # the April 0423 release rather than tracking the newest Flash. Its entry is listed
    # 2026-04-24 03:17 UTC, which is 2026-04-23 US Pacific: a catalogue listing time, not
    # the release date the 0423 name comes from. That catalogue is a third party's and
    # nothing here can check it: if those entries are ever collapsed or the undated id
    # repointed, selection moves onto the rejected release with no error, so re-read the
    # catalogue rather than trusting this note.
    select_model: str = "deepseek/deepseek-v4-flash"
    answer_model: str = "deepseek/deepseek-v4-pro"
    judge_model: str = "deepseek/deepseek-v4-pro"
    bifrost_timeout_s: int = 300
    # Sampling temperature for the gateway's chat calls. Unset or blank sends 0, as the engine
    # always did. `omit` sends no `temperature` field, which a model that rejects it needs
    # (current Claude models answer HTTP 400 "`temperature` is deprecated for this model").
    bifrost_temperature: float | None = 0.0

    @field_validator("bifrost_temperature", mode="before")
    @classmethod
    def _temperature(cls, v: object) -> object:
        return parse_temperature(v, "BIFROST_TEMPERATURE")

    max_cards: int = 8
    # 40K chars is ~10K tokens. The old 80K produced bundles that overran the MCP client's
    # per-result token cap and spilled to a file, forcing chunked re-reads.
    max_chars: int = 40000
    resolve_depth: int = 1
    # The corpus folder that holds corpus-manifest.yaml. Optional: it makes the manifest
    # required, and its schema one this engine supports. The folders served are still the ones
    # below, which a deployment may stage under other names.
    corpus_dir: str = ""
    # The corpus concept cards. No default, deliberately, and the reason is the same one
    # LEDGER_DSN has: the previous default, `../../concepts`, was resolved against the
    # *working directory* of the process, so two identically configured deployments
    # started from two different directories served two different corpora, or one corpus
    # and one refusal, with nothing in the logs to tell them apart. Worse, `require_dir`'s
    # unset branch was unreachable: a stray `concepts/` two levels up was accepted and its
    # markdown served as concept cards. Empty reaches that branch and the server refuses.
    concepts_dir: str = ""
    # Client-scoped cards. Also no default, for the same reason - but empty here means
    # *off*, not a refusal: client memory is legitimately optional and `.env.example` and
    # docs/reference/configuration.md both promise it is never a startup refusal.
    # `resolver.clients_base` is the single boundary that reads empty as off, so a
    # deployment with no client memory needs no setting and reads no stray tree.
    clients_dir: str = ""
    # Shared records (documents, mappings, tables and diagrams that hive-ingest wrote), one folder
    # for each product, for `find_records` and `get_record`. Empty means no shared records; a
    # value that is not a directory of such records refuses at startup. The records of a client
    # sit under its folder of CLIENTS_DIR and need no setting of their own.
    records_dir: str = ""
    # The search index that `hive index build` wrote over the three folders above, read-only.
    # Empty means none, and every search reads the folders. A path that names no file refuses
    # at startup; a file that is damaged or behind its folders is not used, and the log says why.
    index_path: str = ""
    # External visual asset store (flat diagrams, screenshots, floorplans, photos) outside the
    # corpus Git repository, for `get_asset` and the optional plain-text availability notice on
    # `get_card`. Empty disables visual asset serving cleanly; a value that does not name an
    # existing directory, or that overlaps a corpus directory, refuses at startup.
    assets_dir: str = ""
    # The deployment's own skills folder, served over MCP with the Skills extension
    # (io.modelcontextprotocol/skills): one subfolder per skill, each with a SKILL.md. Skills
    # name a corpus's products and vocabulary, so they ship with the corpus and the engine has
    # none of its own. Empty means no skills and no extension; a value that is not a directory
    # of valid skills refuses at startup.
    skills_dir: str = ""
    # Labelled eval sets, for the evaluation harness only. No default, deliberately: sets
    # name real card ids, so they ship with a corpus and there is nowhere here they could
    # plausibly be. A bare qa-set name used to resolve inside this package, a directory
    # the 2026-08-11 corpus split removed.
    eval_dir: str = ""
    # Retained: hive-serve still writes non-ledger scratch here. The LEDGER no longer
    # lives in it, see ledger_dsn below.
    okf_data_dir: str = "./.data"
    # The objective/memory ledger, Postgres since 2026-08-19. No default, deliberately:
    # the previous setting defaulted to a path, so a misconfigured deployment quietly got
    # a fresh empty SQLite file and served an empty ledger while looking healthy. An empty
    # DSN now fails at startup instead.
    ledger_dsn: str = ""
    host: str = "127.0.0.1"
    port: int = 8000
    transport: str = "stdio"
    # Which MCP tools this server registers. `full`, the default and all there was before this
    # setting, is every tool, including the ledger and memory tools that write. `retrieval` is
    # the eight read-only corpus retrieval tools and no ledger at all, for a connector that
    # must not be able to write. `mcp_app.tool_profile` validates it and refuses anything
    # else, naming TOOL_PROFILE.
    tool_profile: str = "full"
    okf_default_owner: str = "local-operator"
    identity_header: str = "x-forwarded-email"

    # --- Optional semantic layer (TypeSafe System One) ----------------------------------
    # OFF by default and gated ENTIRELY on the key: with `typesafe_api_key` empty the serving
    # path builds no client, makes no model call, and behaves byte-for-byte as it does today
    # (keyless, LLM-free, portable). It is turned on only by configuring an approved key,
    # which is a separate provisioning decision. The thresholds below are calibratable
    # placeholders with conservative defaults; they take effect only once the layer is on,
    # and must be calibrated on held-out in-domain data before being relied on (never a
    # cookbook constant). See docs/reference/hive-serve.md and the semantic module.
    #
    # The model id is an OPAQUE identifier passed through to the service in the `model`
    # field of every request; nothing here checks a name or prefix. `jev-1.13.0` is the
    # built-in validated posture (the reference-tested model this engine ships with). Any
    # other id - versioned or alias - may be configured, but its judgments cannot influence
    # ranking, facets, sufficiency or consequential advice unless the operator explicitly
    # declares a calibration posture for it in `systemone_calibrated_models` after
    # calibrating the thresholds on held-out in-domain data; without one, reads serve the
    # labelled deterministic fallback and consequential judgments abstain.
    #
    # Every field below keeps its documented `JEV_*` environment name as a legacy alias, so
    # existing deployments read unchanged. New primary names are `SYSTEMONE_*`.
    typesafe_api_key: str = ""
    systemone_model: str = Field(
        default="jev-1.13.0",  # pin the version, not a floating alias
        validation_alias=AliasChoices("SYSTEMONE_MODEL", "JEV_MODEL"))
    systemone_timeout_s: float = Field(
        default=30.0, validation_alias=AliasChoices("SYSTEMONE_TIMEOUT_S", "JEV_TIMEOUT_S"))
    systemone_keyword_limit: int = Field(
        default=40,  # width of the union's keyword arm
        validation_alias=AliasChoices("SYSTEMONE_KEYWORD_LIMIT", "JEV_KEYWORD_LIMIT"))
    systemone_max_candidates: int = Field(
        default=60,  # hard cap on |candidate union| sent to the model
        validation_alias=AliasChoices("SYSTEMONE_MAX_CANDIDATES", "JEV_MAX_CANDIDATES"))
    # Upper bound on one relevance request, in bytes of its body as sent (compact UTF-8 JSON).
    # Every egress-eligible candidate of a query is judged in ONE request when it fits - a
    # 60-card union of title-and-description questions measured about 32 KB on a public
    # corpus - else in as few bounded requests as the budget allows, never one per candidate.
    # A budget under 1 KB is refused: it holds a question or two at most, which is a value
    # meant in KB, not a budget.
    systemone_batch_max_bytes: int = Field(default=64_000, ge=1024)
    systemone_relevance_floor: float = Field(
        default=0.5,  # Noul P(relevant) to keep a candidate (calibratable)
        validation_alias=AliasChoices("SYSTEMONE_RELEVANCE_FLOOR", "JEV_RELEVANCE_FLOOR"))
    systemone_sufficiency_floor: float = Field(
        default=0.5,  # Noul P(bundle supports an answer) (calibratable)
        validation_alias=AliasChoices("SYSTEMONE_SUFFICIENCY_FLOOR", "JEV_SUFFICIENCY_FLOOR"))
    systemone_confidence_floor: float = Field(
        default=0.6,  # Choice confidence to act on routing (calibratable)
        validation_alias=AliasChoices("SYSTEMONE_CONFIDENCE_FLOOR", "JEV_CONFIDENCE_FLOOR"))
    systemone_cache_ttl_s: float = Field(
        default=300.0,  # query-time judgment cache TTL
        validation_alias=AliasChoices("SYSTEMONE_CACHE_TTL_S", "JEV_CACHE_TTL_S"))
    systemone_breaker_threshold: int = Field(
        default=5,  # consecutive failures before the breaker opens
        validation_alias=AliasChoices("SYSTEMONE_BREAKER_THRESHOLD", "JEV_BREAKER_THRESHOLD"))
    systemone_breaker_cooldown_s: float = Field(
        default=30.0,  # cool-down before a single probe re-closes it
        validation_alias=AliasChoices("SYSTEMONE_BREAKER_COOLDOWN_S", "JEV_BREAKER_COOLDOWN_S"))
    # Path to the closed, code-enumerated facet taxonomy (YAML). Empty -> no query-time facet
    # routing arm (the union keeps its keyword and related-graph arms). Calibratable.
    facet_taxonomy_path: str = ""
    # Comma-separated client identifiers to redact from a query string before it is egressed to
    # the model (e.g. "AcmeCorp, Beta LLC"). The owner id and client selector are never given
    # to the layer and client-scoped card text is refused structurally; this only guards
    # free-text client names an operator knows may appear inside the query itself. Empty
    # redacts nothing.
    systemone_query_denylist: str = Field(
        default="", validation_alias=AliasChoices("SYSTEMONE_QUERY_DENYLIST", "JEV_QUERY_DENYLIST"))
    # Comma-separated model ids for which the operator declares the configured thresholds were
    # calibrated on held-out in-domain data. `jev-1.13.0` is always postured (the validated
    # compatibility default); any other id must be listed here before its judgments may
    # influence decisions, otherwise the layer serves the deterministic fallback / abstains.
    systemone_calibrated_models: str = ""

    @property
    def semantic_enabled(self) -> bool:
        """The single gate: the semantic layer runs only when an approved key is configured."""
        return bool(self.typesafe_api_key.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()
