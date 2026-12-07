"""Estimate the number of distinct speakers from sampled voice embeddings.

The estimate uses the eigengap of the normalized adjacency of a symmetric kNN
graph, evaluated at several neighbour scales. Isolated outliers and tiny
spurious clusters are discarded, so weak evidence yields 1.
"""

from __future__ import annotations

import math

import numpy as np

MAX_EMBEDDINGS = 512
MAX_SPEAKERS = 32
MIN_EMBEDDINGS = 8
NEIGHBOR_FRACTIONS = (0.04, 0.06, 0.09, 0.12)
MIN_GAP = 0.12
MIN_EIGENVALUE = 0.55
MIN_CLUSTER_FRACTION = 0.02
MIN_CLUSTER_SIZE = 3
_EPS = 1e-12


def estimate_speaker_count(embeddings, max_speakers: int | None = None) -> int:
    """Return a stable speaker count in 1..32; ``max_speakers`` is only an upper bound."""
    cap = MAX_SPEAKERS
    if max_speakers is not None:
        cap = max(1, min(MAX_SPEAKERS, int(max_speakers)))
    x = _clean(embeddings)
    n = len(x)
    if cap == 1 or n < MIN_EMBEDDINGS:
        return 1
    sim = x @ x.T
    min_size = max(MIN_CLUSTER_SIZE, math.ceil(MIN_CLUSTER_FRACTION * n))
    counts = []
    for fraction in NEIGHBOR_FRACTIONS:
        k = min(n - 1, max(3, round(fraction * n)))
        counts.append(_count_at_scale(sim, k, min_size))
    counts.sort()
    # Lower median: a count must be supported by at least half of the scales.
    stable = counts[(len(counts) - 1) // 2]
    return int(max(1, min(stable, cap, MAX_SPEAKERS)))


def speaker_templates(embeddings, max_speakers: int | None = None) -> np.ndarray:
    """Fit reusable prototypes in the original voice-embedding space."""
    x = _clean(embeddings)
    if not len(x):
        return x
    count = estimate_speaker_count(x, max_speakers)
    sim = x @ x.T
    neighbors = max(1, min(len(x), max(5, len(x) // 30)))
    density = np.maximum(np.partition(sim, -neighbors, axis=1)[:, -neighbors:].mean(axis=1), 0)
    centers = [x[int(sim.mean(axis=1).argmax())]]
    for _ in range(1, count):
        novelty = np.maximum(0, 1 - (x @ np.array(centers).T).max(axis=1))
        centers.append(x[int((novelty * density**2).argmax())])
    centroids = np.array(centers)
    previous = None
    for _ in range(40):
        labels = (x @ centroids.T).argmax(axis=1)
        if np.array_equal(labels, previous):
            break
        sums = np.zeros_like(centroids)
        np.add.at(sums, labels, x)
        norms = np.linalg.norm(sums, axis=1)
        nonempty = norms > _EPS
        centroids[nonempty] = sums[nonempty] / norms[nonempty, None]
        previous = labels
    minimum = 1 if count == 1 else max(MIN_CLUSTER_SIZE, math.ceil(MIN_CLUSTER_FRACTION * len(x)))
    return centroids[np.bincount(labels, minlength=count) >= minimum]


def _clean(embeddings) -> np.ndarray:
    try:
        x = np.asarray(embeddings, dtype=np.float64)
    except (TypeError, ValueError):
        return np.zeros((0, 0))
    if x.ndim != 2 or x.shape[0] == 0 or x.shape[1] == 0:
        return np.zeros((0, 0))
    x = x[np.isfinite(x).all(axis=1)]
    norms = np.linalg.norm(x, axis=1)
    keep = norms > _EPS
    x = x[keep] / norms[keep, None]
    if len(x) > MAX_EMBEDDINGS:
        idx = np.random.default_rng(0).choice(len(x), MAX_EMBEDDINGS, replace=False)
        x = x[np.sort(idx)]
    return x


def _count_at_scale(sim: np.ndarray, k: int, min_size: int) -> int:
    n = len(sim)
    work = sim.copy()
    np.fill_diagonal(work, -np.inf)
    nbr = np.argpartition(-work, k - 1, axis=1)[:, :k]
    mask = np.zeros((n, n), dtype=bool)
    mask[np.arange(n)[:, None], nbr] = True
    mask |= mask.T
    w = np.where(mask, np.maximum(sim, 0.0), 0.0)
    deg = w.sum(axis=1)
    if np.any(deg <= _EPS):
        return 1
    inv = 1.0 / np.sqrt(deg)
    a = w * inv[:, None] * inv[None, :]
    vals, vecs = np.linalg.eigh(a)
    vals = vals[::-1]
    vecs = vecs[:, ::-1]
    top = min(MAX_SPEAKERS + 1, n - 1)
    gaps = vals[:top - 1] - vals[1:top]
    # candidate count c means vals[c-1] is the last eigenvalue before the gap
    best = 1
    best_gap = 0.0
    for c in range(2, top):
        gap = gaps[c - 1]
        if gap > best_gap and vals[c - 1] >= MIN_EIGENVALUE:
            best, best_gap = c, gap
    if best < 2 or best_gap < MIN_GAP:
        return 1
    labels = _kmeans(vecs[:, :best], best)
    sizes = np.bincount(labels, minlength=best)
    supported = int(np.sum(sizes >= min_size))
    return supported if supported >= 2 else 1


def _kmeans(u: np.ndarray, c: int) -> np.ndarray:
    norms = np.linalg.norm(u, axis=1, keepdims=True)
    u = u / np.maximum(norms, _EPS)
    # deterministic farthest-point initialisation
    centers = [u[int(np.argmax(np.linalg.norm(u - u.mean(axis=0), axis=1)))]]
    for _ in range(1, c):
        d = np.min([np.sum((u - m) ** 2, axis=1) for m in centers], axis=0)
        centers.append(u[int(np.argmax(d))])
    cen = np.array(centers)
    labels = np.zeros(len(u), dtype=int)
    for _ in range(30):
        d = ((u[:, None, :] - cen[None, :, :]) ** 2).sum(axis=2)
        new = d.argmin(axis=1)
        if np.array_equal(new, labels) and _ > 0:
            break
        labels = new
        for j in range(c):
            members = u[labels == j]
            if len(members):
                cen[j] = members.mean(axis=0)
    return labels
