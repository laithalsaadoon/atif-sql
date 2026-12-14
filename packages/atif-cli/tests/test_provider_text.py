# SPDX-License-Identifier: Apache-2.0

"""What the CLI says about a provider or a host is what the tables hold.

Two tables decide who can be billed: atif-embed's provider table (who embeds)
and atif-models' host list (who answers ``analyze``). The CLI and atif-duck say
it in words: help pages, hints, warnings, the catalog's descriptions, the
comments ``cron install`` prints. Some of that text is built from a table at
run time, and these tests read it for every row. The rest is literal, because
its module stays off the table's package (the lean import path, or the
independence contract between atif-duck and atif-embed), and these tests hold
each literal to the table, so a provider or a host added there fails here
until the text names it.

The phrases "each of the others" and "every provider but gemma" are true only
while ``gemma`` is the one provider that does not bill, which
:func:`test_gemma_is_the_one_provider_that_does_not_bill` pins.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from atif_cli.app import _other_store_note, analyze, embed, search
from atif_cli.cron import (
    API_KEY_VARIABLES,
    API_KEYS_FILE_DEFAULT,
    API_KEYS_FILE_ENV,
    cost_note,
    credentials_note,
    install as cron_install,
)
from atif_cli.errors import EMBED_COST, EMBED_HINT
from atif_cli.search_text import SearchMode, provider_note, ranking_text
from atif_duck.domain.catalog import DESCRIPTIONS
from atif_embed.domain.provider_table import (
    PAID_PROVIDERS,
    PROVIDERS,
    STORE_DIRNAME,
    paid_providers_text,
)
from atif_embed.infrastructure.providers import HYBRID_SIM_FLOORS
from atif_models.domain.registry import HOSTS, SIZE_ALIASES, Host
from atif_models.infrastructure.readiness import HOST_KEY_VARIABLES

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]


def page(command: object) -> str:
    """A command's help text as one line, without the code marks."""
    return " ".join((inspect.getdoc(command) or "").replace("`", "").split())


def test_gemma_is_the_one_provider_that_does_not_bill() -> None:
    assert [name for name, spec in PROVIDERS.items() if not spec.paid] == ["gemma"]
    assert set(PAID_PROVIDERS) == set(PROVIDERS) - {"gemma"}


def test_no_paid_provider_has_a_hybrid_similarity_floor() -> None:
    """``search --help`` says so, and the ranking line says it per search."""
    assert set(HYBRID_SIM_FLOORS) == {"gemma"}
    assert "no paid provider has such a floor" in page(search)


class TestTheSharedCostSentence:
    def test_it_names_where_each_provider_runs_as_the_table_has_it(self) -> None:
        local = PROVIDERS["gemma"].host
        from_the_table = (
            f"embedding is free under the gemma provider, which runs on {local}, and calls a "
            f"paid model under each of the others: {paid_providers_text()}"
        )
        assert from_the_table == EMBED_COST

    def test_the_hint_ends_with_it(self) -> None:
        assert EMBED_HINT.endswith(f"; {EMBED_COST}")


class TestRankingLabels:
    @pytest.mark.parametrize("name", list(PROVIDERS))
    def test_every_provider_has_a_label_that_says_where_and_whether_it_is_paid(
        self, name: str
    ) -> None:
        spec = PROVIDERS[name]
        label = provider_note(name)
        assert label.startswith(f"{name}, on {spec.host}, ")
        assert ("paid" in label) == spec.paid
        assert ("free" in label) == (not spec.paid)
        assert ranking_text(SearchMode.DENSE, provider=name).startswith(f"dense ({label}): ")

    def test_the_two_labels_the_help_page_quotes(self) -> None:
        assert provider_note("gemma") == "gemma, on this machine, free"
        assert provider_note("cohere") == "cohere, on Amazon Bedrock, one paid query embedding"
        for label in (provider_note("gemma"), provider_note("cohere")):
            assert label in page(search)

    def test_a_name_with_no_row_is_printed_as_it_is(self) -> None:
        assert provider_note("no-such-provider") == "no-such-provider"


class TestLeftOutStoreNotes:
    @pytest.mark.parametrize("store", list(STORE_DIRNAME))
    def test_every_store_key_has_a_note_naming_the_setting_that_reads_it(self, store: str) -> None:
        note = _other_store_note(store)
        provider = "gemma" if store.startswith("gemma") else store
        assert f"ATIF_SQL_EMBED_PROVIDER={provider}" in note
        spec = PROVIDERS[provider]
        if spec.paid:
            assert f"its vectors are {spec.label}'s" in note
            assert f"pays for one embedding on {spec.host}" in note
        else:
            variant = "q4" if store == "gemma-q4" else "fp32"
            assert f"ATIF_SQL_GEMMA_VARIANT={variant} reads it" in note
            assert "pays" not in note


class TestHelpPagesNameEveryProvider:
    @pytest.mark.parametrize("name", list(PAID_PROVIDERS))
    def test_embed_help_gives_each_paid_providers_model_store_and_credential(
        self, name: str
    ) -> None:
        spec = PROVIDERS[name]
        text = page(embed)
        assert f"{name}:" in text
        assert spec.default_model in text
        assert f"{spec.store_dirname} for {name}" in text
        for variable in spec.key_variables:
            assert variable in text
        if spec.extra is not None:
            assert f"uv tool install 'atif-sql[{spec.extra}]'" in text

    def test_embed_help_gives_the_local_providers_stores(self) -> None:
        text = page(embed)
        assert f"{STORE_DIRNAME['gemma-q4']} under its q4 variant" in text
        assert f"{STORE_DIRNAME['gemma']} under fp32" in text

    def test_search_help_names_the_paid_providers(self) -> None:
        listed = ", ".join(PAID_PROVIDERS[:-1]) + f" or {PAID_PROVIDERS[-1]}"
        assert f"is a paid one: {listed}." in page(search)


class TestCatalogDescriptions:
    @pytest.mark.parametrize("macro", ["semantic_search", "hybrid_search"])
    def test_the_vector_macros_say_which_provider_is_free(self, macro: str) -> None:
        text = " ".join(DESCRIPTIONS[macro].split())
        assert "free under the gemma provider and paid under each of the others" in text
        assert "cohere" not in text
        assert "Bedrock" not in text


class TestCronNotes:
    def test_the_cost_note_names_every_paid_provider_and_every_host(self) -> None:
        note = " ".join(line.lstrip("# ") for line in cost_note().splitlines())
        assert f"paid under each of the others: {paid_providers_text()}" in note
        assert "bedrock (Amazon Bedrock, the default), openai, anthropic or google" in note
        assert HOSTS == ("bedrock", "openai", "anthropic", "google")

    def test_the_key_names_are_the_ones_the_hosts_and_providers_read(self) -> None:
        """Every vendor API key variable, and nothing that is not one."""
        wanted = {
            variable
            for host, variables in HOST_KEY_VARIABLES.items()
            if host != "bedrock"
            for variable in variables
        } | {
            variable
            for spec in PROVIDERS.values()
            if spec.kind == "api"
            for variable in spec.key_variables
        }
        assert set(API_KEY_VARIABLES) == wanted
        assert len(API_KEY_VARIABLES) == len(wanted)
        printed = credentials_note()
        assert ", ".join(API_KEY_VARIABLES) in printed
        assert all(line.startswith("#") for line in printed.splitlines())
        # The refresh script takes exactly these names from the keys file.
        script = (ROOT / "scripts" / "atif-sql-refresh.sh").read_text()
        assert script.count(f"      {'|'.join(API_KEY_VARIABLES)}) ;;\n") == 1

    def test_install_help_and_the_printed_note_name_the_keys_file(self) -> None:
        for text in (page(cron_install), " ".join(credentials_note().split())):
            assert API_KEYS_FILE_ENV in text
            assert API_KEYS_FILE_DEFAULT in text
        script = (ROOT / "scripts" / "atif-sql-refresh.sh").read_text()
        default = API_KEYS_FILE_DEFAULT.replace("~", "$HOME")
        assert f'API_KEYS_FILE="${{{API_KEYS_FILE_ENV}:-{default}}}"' in script

    def test_bedrocks_key_goes_in_the_token_file_and_not_in_the_keys_file(self) -> None:
        assert HOST_KEY_VARIABLES["bedrock"] == ("AWS_BEARER_TOKEN_BEDROCK",)
        assert "AWS_BEARER_TOKEN_BEDROCK" not in API_KEY_VARIABLES
        assert "ATIF_SQL_BEDROCK_TOKEN_FILE" in credentials_note()


class TestAnalyzeHelp:
    @pytest.mark.parametrize("host", list(HOSTS))
    def test_it_names_every_host_and_the_variables_its_key_is_read_from(self, host: Host) -> None:
        text = page(analyze)
        assert f"- {host}" in text
        for variable in HOST_KEY_VARIABLES[host]:
            assert variable in text

    def test_it_names_the_four_size_classes(self) -> None:
        sizes = list(dict.fromkeys(size for _, size in SIZE_ALIASES))
        assert sizes == ["small", "medium", "large", "xlarge"]
        assert "small, medium, large or xlarge" in page(analyze)
