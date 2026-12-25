# atif-cli

cyclopts CLI composing the atif-sql workspace — the composition root, and the
only package allowed to import atif-converter, atif-corpus, atif-duck,
atif-embed, and atif-analytics together (import-linter independence
contract).

Commands (`docs/CONTRACT.md` §CLI plus the wave-2 additions in
`docs/CONTRACT-V2.md`):

```
atif-sql convert <session.jsonl> [--to atif|atif-events|atif-v1]
                                       # one transcript to an ATIF document on
                                       #   stdout (+edges.jsonl next to
                                       #   --trajectory-out); writes no corpus
atif-sql export <session> [--to atif|atif-events|atif-v1] [-o FILE]
                                       # one stored session as an ATIF document
atif-sql materialize [--force] [--quiesce-seconds N]
                     [--source-root P] [--corpus-root P]
                     [--sessions id,id]   # contract-compatible extension:
                                          #   plan only the named sessions
atif-sql status                        # corpus freshness, read-only
atif-sql status --vector-probe         # time search's exact kNN over the store
                                       #   (no model call; the nightly compact
                                       #   lane logs it per corpus)
atif-sql query 'SQL' [--format auto|table|json|csv]
atif-sql schema                        # static catalog, no duckdb bind, <50ms
atif-sql examples                      # tested example queries per view/macro
                                       #   (alias: atif-sql query --examples)
atif-sql analyze                       # v2 analytics pipelines; dry-run by
                                       #   default, spends only with --no-dry-run
atif-sql embed --all --no-dry-run      # embed corpus steps into the Lance store
                                       #   (a real run needs --all or --limit N)
atif-sql search '<text>'               # rank past steps by their text; no model
                                       #   (--mode dense embeds the text, then kNN)
atif-sql cron install | status         # print the refresh crontab block, or
                                       #   report lane locks + last runs
atif-sql lake rebuild | verify | status | compact
                                       # build, check, report on, and compact
                                       #   the DuckLake every query reads
atif-sql corpus slim [--no-dry-run]    # compress a corpus into the current
                                       #   layout; a dry run by default
```

Conventions: `--format auto` resolves to a table on a TTY and JSON on a pipe;
DuckDB errors classify to stable exit codes (64 parse / 65 catalog / 70
runtime) with JSON error envelopes on non-TTY; heavy imports (duckdb, the ATIF models,
boto3) are deferred into command bodies (pinned by the lean-import test).
