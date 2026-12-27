"""Experimental QUBO proposals. Offline samplers never supply evidence or bounds."""

from __future__ import annotations

import cmath
import math
import random
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from rco.optimization import Relations
from rco.profiling import timed

type Ids = tuple[str, ...]


@dataclass(frozen=True)
class Qubo:
    """Upper triangular Q, indexed from zero. PR ids[i] maps to bit i, least significant first."""

    ids: Ids
    terms: dict[tuple[int, int], int]
    offset: int = 0

    def energy(self, bits: int) -> int:
        return self.offset + sum(
            value for (i, j), value in self.terms.items() if bits & (1 << i) and bits & (1 << j)
        )

    def decode(self, bits: int) -> Ids:
        if bits < 0 or bits >= (1 << len(self.ids)):
            raise ValueError("sample outside the QUBO domain")
        return tuple(pr for i, pr in enumerate(self.ids) if bits & (1 << i))

    def condition(self, free: Ids, selected: set[str]) -> Qubo:
        """Fix all other bits to their incumbent values, retaining the exact offset."""
        rank = {pr: i for i, pr in enumerate(free)}
        terms = defaultdict(int)
        offset = self.offset
        for (i, j), value in self.terms.items():
            left, right = self.ids[i], self.ids[j]
            a, b = rank.get(left), rank.get(right)
            if a is not None and b is not None:
                terms[min(a, b), max(a, b)] += value
            elif a is not None and right in selected:
                terms[a, a] += value
            elif b is not None and left in selected:
                terms[b, b] += value
            elif a is None and b is None and left in selected and right in selected:
                offset += value
        return Qubo(free, dict(terms), offset)


def build_qubo(ids: Ids, relations: Relations) -> Qubo:
    """Minimize -cardinality plus (n+1) for each violated binary policy condition."""
    rank = {pr: i for i, pr in enumerate(ids)}
    penalty = len(ids) + 1
    terms = defaultdict(int)
    offset = 0

    def add(a: str, b: str, coefficient: int) -> None:
        i, j = sorted((rank[a], rank[b]))
        terms[i, j] += coefficient

    for pr in ids:
        add(pr, pr, -1)
        if pr in relations.must_include:
            add(pr, pr, -penalty)
            offset += penalty
        if pr in relations.must_exclude:
            add(pr, pr, penalty)
    for left, right in relations.incompatible:
        add(left, right, penalty)
    for dependent, support in relations.dependencies:
        add(dependent, dependent, penalty)
        add(dependent, support, -penalty)
    for group in relations.groups:
        for member in group[1:]:
            add(member, member, penalty)
            add(group[0], group[0], penalty)
            add(member, group[0], -2 * penalty)
    return Qubo(ids, dict(terms), offset)


# A sampler consumes a small conditional QUBO and yields local integer masks. No service
# is contacted. A caller can inject a local adapter returning samples in this same format.
type Sampler = Callable[[Qubo, random.Random, int], Iterable[int]]
MAX_BITS = 10


def anneal(problem: Qubo, rng: random.Random, reads: int) -> Iterator[int]:
    """Short seeded classical Metropolis anneals for comparison to the circuit simulator."""
    n = len(problem.ids)
    if not 1 <= n <= MAX_BITS:
        raise ValueError("annealing block must contain 1 to 10 variables")
    scale = max(1, max(map(abs, problem.terms.values()), default=1))
    for _ in range(reads):
        state = rng.randrange(1 << n)
        energy = problem.energy(state)
        for step in range(8 * n):
            trial = state ^ (1 << rng.randrange(n))
            value = problem.energy(trial)
            temperature = scale * 0.001 ** (step / (8 * n))
            if value <= energy or rng.random() < math.exp((energy - value) / temperature):
                state, energy = trial, value
        yield state


def probabilities(energies: list[int], gamma: float, beta: float) -> list[float]:
    """One QAOA layer: equal superposition, diagonal phase separator, exp(-i beta X) mixer."""
    size = len(energies)
    if size < 2 or size > (1 << MAX_BITS) or size & (size - 1):
        raise ValueError("QAOA requires 1 to 10 qubits")
    state = [cmath.exp(-1j * gamma * e) / math.sqrt(size) for e in energies]
    diagonal, off = math.cos(beta), -1j * math.sin(beta)
    stride = 1
    while stride < size:
        for start in range(0, size, 2 * stride):
            for i in range(start, start + stride):
                j = i + stride
                a, b = state[i], state[j]
                state[i], state[j] = diagonal * a + off * b, off * a + diagonal * b
        stride *= 2
    return [abs(amplitude) ** 2 for amplitude in state]


def qaoa(problem: Qubo, rng: random.Random, reads: int) -> list[int]:
    """Small CPU state-vector experiment, p=1, fixed angle grid and seeded measurements."""
    n = len(problem.ids)
    if not 1 <= n <= MAX_BITS:
        raise ValueError("QAOA requires 1 to 10 qubits")
    energies = [problem.energy(bits) - problem.offset for bits in range(1 << n)]
    scale = max(1, max(energies) - min(energies))
    grid = (
        probabilities(energies, angle / scale, beta)
        for angle in (0, math.pi / 2, math.pi, 2 * math.pi)
        for beta in (-math.pi / 4, -math.pi / 8, math.pi / 8)
    )
    best = min(grid, key=lambda p: sum(e * w for e, w in zip(energies, p, strict=True)))
    return rng.choices(range(len(energies)), weights=best, k=reads)


@dataclass
class QuboSource:
    model: Qubo
    sampler: Sampler
    reads: int

    @timed("qubo_sampling")
    def suggest(self, incumbent: Ids, rng: random.Random) -> list[Ids]:
        free = self.model.ids
        if len(free) > MAX_BITS:
            free = tuple(rng.sample(free, MAX_BITS))
        fixed = set(incumbent).difference(free)
        problem = self.model.condition(free, fixed)
        samples = self.sampler(problem, rng, self.reads)
        unique = {sample for sample in samples if 0 <= sample < 1 << len(free)}
        return [
            tuple(sorted(fixed)) + problem.decode(bits)
            for bits in sorted(unique, key=lambda b: (problem.energy(b), b))
        ]
