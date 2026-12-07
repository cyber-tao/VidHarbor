import numpy as np
import pytest

from app.localization.speaker_count import estimate_speaker_count

DIM = 192


def _blobs(k, per=60, noise=0.35, seed=0, sizes=None):
    rng = np.random.default_rng(seed)
    centers = rng.normal(size=(k, DIM))
    centers /= np.linalg.norm(centers, axis=1, keepdims=True)
    sizes = sizes or [per] * k
    rows = [
        c + noise * rng.normal(size=(m, DIM)) / np.sqrt(DIM)
        for c, m in zip(centers, sizes)
    ]
    x = np.vstack(rows)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def test_empty_and_tiny_inputs_return_one():
    assert estimate_speaker_count(np.zeros((0, DIM))) == 1
    assert estimate_speaker_count([]) == 1
    assert estimate_speaker_count(_blobs(1, per=3)) == 1


def test_invalid_rows_are_ignored():
    x = _blobs(1, per=80)
    bad = np.vstack([x, np.zeros((5, DIM)), np.full((5, DIM), np.nan)])
    assert estimate_speaker_count(bad) == 1


def test_single_speaker():
    for seed in range(5):
        assert estimate_speaker_count(_blobs(1, per=200, seed=seed)) == 1


@pytest.mark.parametrize("k", [2, 3])
def test_two_and_three_clusters(k):
    for seed in range(3):
        assert estimate_speaker_count(_blobs(k, per=80, seed=seed)) == k


def test_many_identities_are_recoverable():
    for k in (6, 8, 12):
        assert estimate_speaker_count(_blobs(k, per=40, seed=k)) == k


def test_order_does_not_matter():
    x = _blobs(4, per=70, seed=3)
    perm = np.random.default_rng(1).permutation(len(x))
    assert estimate_speaker_count(x[perm]) == estimate_speaker_count(x) == 4


def test_single_outlier_does_not_add_identity():
    x = _blobs(2, per=80, seed=2)
    outlier = np.random.default_rng(9).normal(size=(1, DIM))
    outlier /= np.linalg.norm(outlier)
    assert estimate_speaker_count(np.vstack([x, outlier])) == 2
    assert estimate_speaker_count(np.vstack([_blobs(1, per=100), outlier])) == 1


def test_sparse_or_noisy_points_return_one():
    rng = np.random.default_rng(5)
    noise = rng.normal(size=(300, DIM))
    assert estimate_speaker_count(noise) == 1
    assert estimate_speaker_count(_blobs(3, per=2)) <= 3


def test_max_speakers_is_only_an_upper_bound():
    x = _blobs(3, per=80, seed=4)
    assert estimate_speaker_count(x, max_speakers=10) == 3
    assert estimate_speaker_count(x, max_speakers=2) == 2
    assert estimate_speaker_count(x, max_speakers=1) == 1
    assert estimate_speaker_count(_blobs(1, per=100), max_speakers=8) == 1


def test_large_input_is_bounded():
    x = _blobs(4, per=1000, seed=6)
    assert estimate_speaker_count(x) == 4
