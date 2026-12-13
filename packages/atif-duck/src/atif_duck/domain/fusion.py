# SPDX-License-Identifier: Apache-2.0

"""The fusion of the lexical and the dense rankings of one search: the lexical arm leads.

``atif-sql search --mode hybrid`` has two rankings of steps: the lexical one
(BM25 over the text index, ``search_text``) and the dense one (cosine
similarity of step message embeddings to the query's). Their scores are not
comparable: a BM25 score depends on the query's words and the index, a
cosine similarity on the embedding model. Their RANKS are, so the fusion
reads ranks only, as reciprocal rank fusion does::

    fused(step) = lexical_weight / (k + r) + dense_weight / (k + e)

where ``r`` is the step's lexical rank and ``e`` its effective dense rank,
both counted from 1, and steps that tie in an arm share the better rank.

What a rank, and a missing rank, means in each arm
--------------------------------------------------
The two arms do not see the same things, and the rule counts only what an
arm knows.

*The lexical arm* reads every surface of every step the text index holds:
the message, the tool calls' arguments and the tool results.

* A lexical rank is knowledge, and counts as it is.
* A missing lexical rank is knowledge too: the step holds none of the
  query's words, or fewer than the steps the arm kept. It counts nothing:
  a step only the dense arm found is worth its dense share alone.
* The one thing the lexical arm does not know is a step whose session the
  text index has not taken yet (the index is behind the lake). Nothing is
  known about its words, so it is taken one place behind its dense rank.

*The dense arm* reads one text per step, the message, and only of steps that
were embedded.

* A dense rank better than the lexical rank is knowledge: the message is
  closer in meaning than the words alone say. It counts as it is, and
  raises the step.
* A dense rank worse than the lexical rank is not knowledge that the step
  is a worse answer: the words may be in a tool call or a tool result,
  which the arm cannot read. It counts as the lexical rank.
* A missing dense rank is not a vote against the step either. The step may
  have no vector (embedding lags the history, and a short message is never
  embedded), or its match may be in a tool call or a result. It is taken
  one place behind its lexical rank, so that a step the dense arm did find
  outranks an otherwise equal one it did not.

So the dense arm can raise a step the lexical arm found and never lowers
it, and each arm's ignorance is treated the same way: one place behind what
the other arm said. The rule does not separate "the dense arm could not
look" from "it looked and ranked the step low". Counting the second as a
vote against was the rule this one replaced, and it has a defect in each
direction: an identifier in a tool result lost first place to weaker hits
that merely had vectors, and once only the first is excused, a best hit
that happens to have a vector loses to every hit that has none.

What follows from the rule
--------------------------
These hold for the constants below, and the property tests hold them:

* The lexical arm's first step is the fused first step.
* A step passes another with a better lexical rank only when the dense arm
  ranks it strictly better than that other step's lexical rank.
* Of two steps with the same lexical rank, one the dense arm found
  outranks one it did not.
* A step only the dense arm found never outranks the lexical arm's first
  :data:`LEXICAL_LEAD` steps. It shows where the lexical arm found fewer
  steps than were asked for, which is what the fusion is for: a paraphrase
  that shares few words with its passage.

What the constants cost
-----------------------
:data:`LEXICAL_WEIGHT`, :data:`DENSE_WEIGHT` and :data:`RRF_K` were chosen on
a small labeled set of questions (exact identifiers, misspellings, inflected
forms, paraphrases) for plain reciprocal rank fusion, before a missing dense
rank stopped counting against a step. They were kept, not chosen again, and
should be settled on a larger set. Under this rule they cost:

* A question that shares no word with its answer is not answered when
  :data:`LEXICAL_LEAD` or more other steps hold its words: those keep their
  places. The dense ranking alone answers it, which is why ``--mode dense``
  stays.
* The dense arm moves a step up by a few places, not to the top: a step the
  lexical arm ranks tenth and the dense arm first comes sixth, and one the
  lexical arm ranks third and the dense arm first comes second. A step
  below lexical rank :data:`TOP_TEN_REACH` cannot reach the first ten when
  ten other steps hold the words.
* A tool result is never ranked by meaning. Only its words count.

Each arm contributes its first :func:`arm_candidates` steps. The rule is
written twice: as :func:`fuse` here, which the property tests hold, and as
the SQL of ``hybrid_search`` (:mod:`atif_duck.infrastructure.hybrid_search`),
which reads the same constants; a test ranks the same arms both ways.

Pure: no duckdb import, no I/O.
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence


class Rankable(Hashable, Protocol):
    """What a ranked key is: hashable (keys are counted in a dict), and ordered among its own kind."""

    def __lt__(self, other: Any, /) -> bool:
        """Keys that tie on the fused score are sorted."""
        ...


#: The arms, in the order a hit lists the ones that found it.
LEXICAL: str = "lexical"
DENSE: str = "dense"
ARMS: tuple[str, ...] = (LEXICAL, DENSE)

#: What a rank in each arm is worth (see the module docstring).
LEXICAL_WEIGHT: float = 2.0
DENSE_WEIGHT: float = 1.0
WEIGHTS: dict[str, float] = {LEXICAL: LEXICAL_WEIGHT, DENSE: DENSE_WEIGHT}

#: The constant added to every rank. The usual value is 60; 20 makes the
#: first places of each arm count for more than the rest.
RRF_K: int = 20

#: How far behind the other arm's rank a step is taken in an arm that could
#: not rank it: one place, so an actual rank there always beats an assumed one.
ASSUMED_BEHIND: int = 1

#: How many of the lexical arm's first steps no step found by the dense arm
#: alone can outrank, with the constants above: the dense arm's first is worth
#: ``1 / 21``, less than a lexical step at rank 42 and more than one at 43.
LEXICAL_LEAD: int = 42

#: The lowest lexical rank from which the dense arm's first place still lifts
#: a step into the first ten, when ten other steps hold the words.
TOP_TEN_REACH: int = 18

#: How many steps each arm ranks before the fusion: this many per step
#: wanted, and at least the minimum. Two per step wanted reaches every step
#: that can enter the first ten (:data:`TOP_TEN_REACH`), and the minimum
#: keeps a search for one or two hits from fusing two rankings of one.
ARM_CANDIDATES_PER_HIT: int = 2
ARM_MIN_CANDIDATES: int = 20


def arm_candidates(top_k: int) -> int:
    """How many steps each arm contributes to a fusion that returns ``top_k``."""
    return max(ARM_MIN_CANDIDATES, ARM_CANDIDATES_PER_HIT * top_k)


@dataclass(frozen=True, slots=True)
class Fused[Key: Rankable]:
    """One step of the fused ranking."""

    key: Key
    #: The fused value the ranking is ordered by. It compares hits of one search only.
    score: float
    #: The arms that found the step, in :data:`ARMS` order.
    arms: tuple[str, ...]
    #: The step's rank in each arm that found it, counted from 1.
    ranks: dict[str, int]


def _places[Key: Rankable](ranking: Sequence[Key] | Mapping[Key, int]) -> dict[Key, int]:
    """An arm's ranking as ``key -> rank``: a sequence is ranked from 1, a mapping is taken as given."""
    if isinstance(ranking, Mapping):
        if any(rank < 1 for rank in ranking.values()):
            problem = "a rank is counted from 1"
            raise ValueError(problem)
        return dict(ranking)
    places: dict[Key, int] = {}
    for place, key in enumerate(ranking, start=1):
        places.setdefault(key, place)
    return places


def fuse[Key: Rankable](
    rankings: Mapping[str, Sequence[Key] | Mapping[Key, int]],
    *,
    unindexed: Collection[Key] = (),
    weights: Mapping[str, float] = WEIGHTS,
    k: int = RRF_K,
) -> list[Fused[Key]]:
    """Fuse the lexical and the dense ranking of one search, best first.

    ``rankings`` maps :data:`LEXICAL` and :data:`DENSE` to that arm's
    ranking: a sequence of keys, best first, or a mapping of key to rank for
    an arm whose ties share a rank. An arm may be absent. ``unindexed`` names
    the keys the lexical arm could not have ranked (their session is not in
    the text index). The module docstring has the rule.

    Keys that tie on the fused value come in their own order, so the result
    does not depend on the order the arms are given in.

    Raises
    ------
    ValueError
        For an arm other than the two, a weight that is not positive, a
        negative ``k``, or a rank below 1.
    """
    unknown = [arm for arm in rankings if arm not in ARMS]
    if unknown:
        problem = f"the arms are {', '.join(ARMS)}; got {', '.join(sorted(unknown))}"
        raise ValueError(problem)
    if k < 0 or any(weights.get(arm, 0.0) <= 0 for arm in ARMS):
        problem = "each arm needs a positive weight, and k is not negative"
        raise ValueError(problem)
    lexical = _places(rankings.get(LEXICAL, ()))
    dense = _places(rankings.get(DENSE, ()))
    lexical_weight, dense_weight = weights[LEXICAL], weights[DENSE]
    fused: list[Fused[Key]] = []
    for key in {**lexical, **dense}:
        rank, near = lexical.get(key), dense.get(key)
        if rank is not None:
            # The dense arm raises a lexical hit and never lowers it.
            effective = min(near, rank) if near is not None else rank + ASSUMED_BEHIND
            score = lexical_weight / (k + rank) + dense_weight / (k + effective)
            ranks = {LEXICAL: rank} if near is None else {LEXICAL: rank, DENSE: near}
        elif near is not None:
            score = dense_weight / (k + near)
            if key in unindexed:
                # The lexical arm could not look: one place behind the dense rank.
                score += lexical_weight / (k + near + ASSUMED_BEHIND)
            ranks = {DENSE: near}
        else:  # pragma: no cover - a key comes from one of the two arms
            continue
        fused.append(Fused(key, score, tuple(arm for arm in ARMS if arm in ranks), ranks))
    return sorted(fused, key=lambda hit: (-hit.score, hit.key))


__all__ = [
    "ARMS",
    "ARM_CANDIDATES_PER_HIT",
    "ARM_MIN_CANDIDATES",
    "ASSUMED_BEHIND",
    "DENSE",
    "DENSE_WEIGHT",
    "LEXICAL",
    "LEXICAL_LEAD",
    "LEXICAL_WEIGHT",
    "RRF_K",
    "TOP_TEN_REACH",
    "WEIGHTS",
    "Fused",
    "Rankable",
    "arm_candidates",
    "fuse",
]
