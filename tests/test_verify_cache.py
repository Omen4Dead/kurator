"""Кеш верификации пар второго яруса (ROADMAP 0.26).

В запросе находок картинки не декодируются: веб читает только готовые
результаты из pair_verify, а заполняет их фоновый проход после
индексации (run_verification) или live-режим консольных команд.
"""

import numpy as np
import pytest
from PIL import Image

from kurator.db import Photo, Store
from kurator.dedupe import NEAR_STRONG, near_groups


def _hash(bits: int) -> str:
    return format(bits, "016x")


def _photo(rel: str, phash: str, vector: list[float]) -> Photo:
    return Photo(
        rel_path=rel,
        size=1000,
        mtime=0.0,
        phash=phash,
        embed=np.array(vector, dtype=np.float32),
        embed_model="test",
    )


def _embeds(cosine: float, dim: int = 768) -> tuple[list[float], list[float]]:
    """Два единичных вектора с заданным косинусом."""
    a = [0.0] * dim
    a[0] = 1.0
    b = [0.0] * dim
    b[0] = cosine
    b[1] = float(np.sqrt(max(0.0, 1.0 - cosine * cosine)))
    return a, b


def _pair_store(tmp_path, cosine: float = 0.95, distance: int = 10):
    """Хранилище с парой фото: косинус cosine, pHash-расстояние distance."""
    root = tmp_path / "album"
    root.mkdir()
    store = Store.open(root)
    left, right = _embeds(cosine)
    a = 0xFFFFFFFFFFFFFFFF
    b = a ^ ((1 << distance) - 1)  # ровно distance отличающихся бит
    photos = [
        _photo("a.jpg", _hash(a), left),
        _photo("b.jpg", _hash(b), right),
    ]
    for p in photos:
        store.upsert(p)
    store.commit()
    return root, store, photos


def test_cache_mode_accepts_verified_pair(tmp_path):
    _, store, photos = _pair_store(tmp_path)
    store.verify_save([("a.jpg", "b.jpg", 10, 0.95, True)])
    store.commit()

    groups = near_groups(photos, distance=4, store=store, verify="cache")

    assert len(groups) == 1
    assert groups[0].kind == NEAR_STRONG
    assert groups[0].detail["verified"] is True


def test_cache_mode_skips_rejected_and_missing_pairs(tmp_path):
    _, store, photos = _pair_store(tmp_path)

    # Записи нет — пара не должна дойти до декодирования.
    assert near_groups(photos, distance=4, store=store, verify="cache") == []

    store.verify_save([("a.jpg", "b.jpg", 10, 0.95, False)])
    store.commit()
    assert near_groups(photos, distance=4, store=store, verify="cache") == []


def test_gate_cosine_below_threshold_never_verifies(tmp_path):
    # Косинус ниже гейта яруса 2: пара не должна появиться ни в каком режиме.
    _, store, photos = _pair_store(tmp_path, cosine=0.80)

    store.verify_save([("a.jpg", "b.jpg", 10, 0.80, True)])
    store.commit()

    assert near_groups(photos, distance=4, store=store, verify="cache") == []
    assert near_groups(photos, distance=4, store=store, verify="live") == []


def test_live_mode_verifies_and_fills_cache(tmp_path):
    root, store, photos = _pair_store(tmp_path)
    # Одинаковые картинки: верификатор обязан подтвердить пару.
    img = Image.new("RGB", (64, 64), (120, 80, 40))
    for name in ("a.jpg", "b.jpg"):
        img.save(root / name)

    groups = near_groups(photos, distance=4, store=store, verify="live")
    assert len(groups) == 1
    assert groups[0].detail["verified"] is True

    cache = store.verify_load()
    assert ("a.jpg", "b.jpg") in cache
    assert cache[("a.jpg", "b.jpg")][2] is True

    # Повторный запрос в cache-режиме читает то, что записал live.
    again = near_groups(photos, distance=4, store=store, verify="cache")
    assert [g.members for g in again] == [g.members for g in groups]


def test_run_verification_checks_only_missing_pairs(tmp_path):
    from kurator.dedupe import run_verification

    root, store, photos = _pair_store(tmp_path)
    img = Image.new("RGB", (64, 64), (120, 80, 40))
    for name in ("a.jpg", "b.jpg"):
        img.save(root / name)

    stats = run_verification(store, photos)
    assert stats["checked"] == 1
    assert stats["verified"] == 1

    # Кеш тёплый — второй проход ничего не проверяет.
    assert run_verification(store, photos)["checked"] == 0
