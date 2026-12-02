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


def _tri_store(tmp_path):
    """Тройка взаимно похожих файлов: ab, ac — ярус 1, bc — ярус 2.

    Вектора на единичной окружности с шагом 12°: косинусы 0.978 (ab, bc)
    и 0.914 (ac) — все выше гейтов. pHash: a — все единицы, b отличается
    в 2 битах, c — в 3, так что d(b, c) = 5 (ярус 2 при distance=4).
    """
    import math

    root = tmp_path / "album"
    root.mkdir()
    store = Store.open(root)
    a = 0xFFFFFFFFFFFFFFFF
    b = a ^ 0b00011
    c = a ^ 0b11100

    def vec(angle_deg: float) -> list[float]:
        v = [0.0] * 768
        v[0] = math.cos(math.radians(angle_deg))
        v[1] = math.sin(math.radians(angle_deg))
        return v

    photos = [
        _photo("a.jpg", _hash(a), vec(-12)),
        _photo("b.jpg", _hash(b), vec(0)),
        _photo("c.jpg", _hash(c), vec(12)),
    ]
    for p in photos:
        store.upsert(p)
    store.commit()
    return root, store, photos


def test_near_groups_merges_verified_triangle_into_one_group(tmp_path):
    """Тройка взаимно похожих кадров — одна группа, а не пересекающиеся
    пары со скриншота 02.12.2026 (ROADMAP 0.27)."""
    _, store, photos = _tri_store(tmp_path)
    store.verify_save([("b.jpg", "c.jpg", 5, 0.978, True)])
    store.commit()

    groups = near_groups(photos, distance=4, store=store, verify="cache")

    assert len(groups) == 1
    assert groups[0].members == ["a.jpg", "b.jpg", "c.jpg"]
    assert groups[0].kind == NEAR_STRONG


def test_near_groups_triangle_without_verification_stays_pairs(tmp_path):
    """Без верифицированного ребра клика не собирается: слияние в группу
    — заявка сильнее пары, непроверенных троек недостаточно."""
    _, store, photos = _tri_store(tmp_path)
    store.verify_save([("b.jpg", "c.jpg", 5, 0.978, False)])
    store.commit()

    groups = near_groups(photos, distance=4, store=store, verify="cache")

    assert sorted(tuple(g.members) for g in groups) == [
        ("a.jpg", "b.jpg"),
        ("a.jpg", "c.jpg"),
    ]


def test_near_groups_tier1_triangle_merges_with_cached_verification(tmp_path):
    """Пары яруса 1 подхватывают готовую верификацию из кеша: при
    поднятом пороге «Похожесть кадра» тройка иначе не собралась бы —
    фоновый проход считает такую пару ярусом 2 при дефолтном пороге."""
    import math

    root = tmp_path / "album"
    root.mkdir()
    store = Store.open(root)
    a = 0xFFFFFFFFFFFFFFFF
    b = a ^ 0b00011  # d = 2
    c = a ^ 0b01100  # d = 2; d(b, c) = 4 — всё ещё ярус 1 при distance=4

    def vec(angle_deg: float) -> list[float]:
        v = [0.0] * 768
        v[0] = math.cos(math.radians(angle_deg))
        v[1] = math.sin(math.radians(angle_deg))
        return v

    photos = [
        _photo("a.jpg", _hash(a), vec(-12)),
        _photo("b.jpg", _hash(b), vec(0)),
        _photo("c.jpg", _hash(c), vec(12)),
    ]
    for p in photos:
        store.upsert(p)
    store.verify_save([("a.jpg", "b.jpg", 2, 0.978, True)])
    store.commit()

    groups = near_groups(photos, distance=4, store=store, verify="cache")

    assert len(groups) == 1
    assert groups[0].members == ["a.jpg", "b.jpg", "c.jpg"]
