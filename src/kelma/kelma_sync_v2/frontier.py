"""Card prerequisites: which cards wait.

A link "A -> B" says card A must be answered correctly before card B is
studied. A card waits while one of its prerequisites hasn't been answered
correctly on its latest review, or waits itself. Suspended or missing
prerequisites are ignored, links inside a cycle are ignored, and a deck with
prerequisites switched off never holds its cards back (the dependent card's
deck decides). A link made only until B is learned (a learning path's) counts
while B has never been answered.

The same rule runs in KelmaSync (internal/frontier), Kelma Review
(ReviewFrontier.kt), the web and Immersion (review-core/frontier.js); each
checks the shared fixture kelma-frontier-cases.v1.json.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

Key = tuple[str, int]  # (note guid, card ord)

NONE, AGAIN, PASS = "none", "again", "pass"


@dataclass(frozen=True)
class FrontierCard:
    answer: str = NONE  # none (never answered or reset), again, pass (Hard, Good, Easy)
    suspended: bool = False
    deck_on: bool = True


def waiting(
    links: Iterable[tuple[Key, Key] | tuple[Key, Key, bool]], cards: dict[Key, FrontierCard]
) -> dict[Key, list[tuple[Key, str]]]:
    """Every waiting card with its blockers (sorted by note, then ord) and why:
    'waiting' (it waits itself), 'new' or 'again'. Cards missing from `cards`
    no longer exist. A link is (prerequisite, dependent) or, with whether it
    counts only until the dependent is learned, (prerequisite, dependent, True);
    both kinds between two cards: the plain one counts."""
    links = list(links)
    if not links:
        return {}
    successors: dict[Key, dict[Key, bool]] = {}
    nodes: set[Key] = set()
    for prerequisite, dependent, *kind in links:
        nodes.update((prerequisite, dependent))
        between = successors.setdefault(prerequisite, {})
        between[dependent] = bool(kind and kind[0]) and between.get(dependent, True)
    ordered = sorted(nodes)
    index = {key: position for position, key in enumerate(ordered)}
    following = [sorted(index[key] for key in successors.get(node, ())) for node in ordered]
    component = _components(following)
    prerequisites: list[list[int]] = [[] for _ in ordered]
    indegree = [0] * len(ordered)
    for source, targets in enumerate(following):
        for target in targets:
            if component[source] != component[target]:
                prerequisites[target].append(source)
                indegree[target] += 1
    ready = [position for position, count in enumerate(indegree) if count == 0]
    waits = [False] * len(ordered)
    result: dict[Key, list[tuple[Key, str]]] = {}
    while ready:
        current = ready.pop()
        card = cards.get(ordered[current])
        if card is not None and not card.suspended and card.deck_on:
            blockers = []
            for prerequisite in prerequisites[current]:
                blocker = cards.get(ordered[prerequisite])
                if blocker is None or blocker.suspended:
                    continue
                if card.answer != NONE and successors[ordered[prerequisite]][ordered[current]]:
                    continue
                if waits[prerequisite]:
                    blockers.append((ordered[prerequisite], "waiting"))
                elif blocker.answer == NONE:
                    blockers.append((ordered[prerequisite], "new"))
                elif blocker.answer == AGAIN:
                    blockers.append((ordered[prerequisite], "again"))
            if blockers:
                waits[current] = True
                result[ordered[current]] = blockers
        for target in following[current]:
            if component[current] != component[target]:
                indegree[target] -= 1
                if indegree[target] == 0:
                    ready.append(target)
    return result


def _components(following: list[list[int]]) -> list[int]:
    """Strongly connected components (iterative Tarjan: no recursion limit)."""
    count = len(following)
    visit_index = [-1] * count
    low = [0] * count
    on_stack = [False] * count
    component = [0] * count
    stack: list[int] = []
    counter = 0
    found = 0
    for root in range(count):
        if visit_index[root] != -1:
            continue
        work: list[list[int]] = []

        def visit(node: int) -> None:
            nonlocal counter
            visit_index[node] = low[node] = counter
            counter += 1
            stack.append(node)
            on_stack[node] = True
            work.append([node, 0])

        visit(root)
        while work:
            frame = work[-1]
            node, position = frame
            if position < len(following[node]):
                frame[1] += 1
                target = following[node][position]
                if visit_index[target] == -1:
                    visit(target)
                elif on_stack[target]:
                    low[node] = min(low[node], visit_index[target])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == visit_index[node]:
                while True:
                    member = stack.pop()
                    on_stack[member] = False
                    component[member] = found
                    if member == node:
                        break
                found += 1
    return component
