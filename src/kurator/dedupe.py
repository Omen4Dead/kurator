"""Поиск дубликатов: точных, визуально похожих и burst-серий."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .config import (
    BURST_PHASH_DISTANCE,
    BURST_WINDOW_SECONDS,
    NEAR_DUP_COSINE_STRONG,
    NEAR_DUP_COSINE_WEAK,
    NEAR_DUP_PHASH_DISTANCE,
    NEAR_TIER2_COSINE,
    NEAR_TIER2_PHASH,
)
from .db import Photo, Store
from .hashing import hamming_many

SUFFIX_RE = re.compile(r"\((\d+)\)$")
PAIR_CHUNK = 2048

EXACT = "exact"
NEAR_STRONG = "near-strong"
NEAR_WEAK = "near-weak"
BURST = "burst"


@dataclass
class Group:
    kind: str
    members: list[str]
    keeper: str | None = None
    detail: dict = field(default_factory=dict)

    @property
    def size(self) -> int:
        return len(self.members)

    @property
    def reclaimable(self) -> int:
        return max(0, self.size - 1)

    def victims(self) -> list[str]:
        if self.keeper is None or len(self.members) < 2:
            return []
        return [m for m in self.members if m != self.keeper]


def exact_groups(photos: list[Photo]) -> list[Group]:
    buckets: dict[str, list[str]] = {}
    for photo in photos:
        if photo.md5:
            buckets.setdefault(photo.md5, []).append(photo.rel_path)
    groups = []
    for digest, members in buckets.items():
        if len(members) < 2:
            continue
        group = Group(kind=EXACT, members=sorted(members))
        group.detail = {"md5": digest}
        groups.append(group)
    return groups


def _phash_array(photos: list[Photo]) -> np.ndarray:
    return np.array([photo.phash_int for photo in photos], dtype=np.uint64)


def _candidate_vectors(
    candidates: list[Photo], store: Store | None
) -> tuple[Any | None, Any | None]:
    """Эмбеддинги кандидатов в их порядке: матрица и маска «есть embed».

    Строки без эмбеддинга остаются нулевыми: косинус с ними 0.0 — ниже
    любого порога, поэтому для яруса 2 они отсеиваются маской, а ярус 1
    проверяет наличие эмбеддинга отдельно и ведёт себя как раньше
    (косинус None → NEAR_STRONG).
    """
    if store is None:
        return None, None
    _, all_paths, vectors = store.embeddings()
    if not vectors.shape[0]:
        return None, None
    positions = {p: i for i, p in enumerate(all_paths)}
    unit = np.zeros((len(candidates), vectors.shape[1]), dtype=np.float32)
    filled = np.zeros(len(candidates), dtype=bool)
    for ci, photo in enumerate(candidates):
        pi = positions.get(photo.rel_path)
        if pi is not None:
            unit[ci] = vectors[pi]
            filled[ci] = True
    unit = unit / np.clip(np.linalg.norm(unit, axis=1, keepdims=True), 1e-9, None)
    return unit, filled


def _pair_gates(
    candidates: list[Photo],
    store: Store | None,
    distance: int,
    tier2_phash: int,
    tier2_cosine: float,
) -> tuple[list[tuple[int, int, int, float | None]], list[tuple[int, int, int, float]]]:
    """Оба яруса кандидатов за один векторный проход.

    Гейты pHash и косинуса накладываются ВМЕСТЕ, до питоновского цикла:
    маска расстояний считается по чанкам, косинус — матричным умножением
    тех же чанков. На живом архиве 12k+ файлов окно pHash ≤ 44 одно
    пропускает ~73 млн пар; материализовать их списком — 12 ГБ памяти и
    минуты работы (ROADMAP 0.26). С обоими гейтами остаются десятки
    тысяч пар, и дальше питоновский цикл дёшев.

    Возвращает (tier1, tier2): tier1 — (i, j, dist, cosine|None),
    tier2 — (i, j, dist, cosine).
    """
    hashes = _phash_array(candidates)
    md5s = [p.md5 for p in candidates]
    unit, filled = _candidate_vectors(candidates, store)

    # md5 кодируем числами, чтобы сравнение совпадений тоже было векторным.
    md5_code = np.zeros(len(candidates), dtype=np.int32)
    md5_seen = np.zeros(len(candidates), dtype=bool)
    codes: dict[str, int] = {}
    for idx, digest in enumerate(md5s):
        if digest:
            md5_seen[idx] = True
            code = codes.setdefault(digest, len(codes) + 1)
            md5_code[idx] = code

    tier1: list[tuple[int, int, int, float | None]] = []
    tier2: list[tuple[int, int, int, float]] = []
    col_idx = np.arange(len(candidates))[None, :]
    for start in range(0, len(candidates), PAIR_CHUNK):
        block = hashes[start : start + PAIR_CHUNK]
        dist = hamming_many(block[:, None], hashes[None, :])
        # Верхний треугольник без диагонали: каждая пара ровно один раз.
        lower = np.arange(start, start + block.shape[0])[:, None] >= col_idx
        near1 = (dist <= distance) & ~lower
        r1, c1 = np.nonzero(near1)
        sim = None
        if unit is not None:
            sim = unit[start : start + PAIR_CHUNK] @ unit.T
            # Оба гейта ВМЕСТЕ, до nonzero: иначе пары окна pHash (~73 млн
            # на 12k-архиве) материализуются int64-массивами — это и был
            # пик в 12 ГБ (ROADMAP 0.26). После гейта косинуса остаются
            # десятки тысяч.
            t2mask = (
                (dist > distance)
                & (dist <= tier2_phash)
                & (sim >= tier2_cosine)
                & ~lower
            )
            r2, c2 = np.nonzero(t2mask)
            d2 = dist[r2, c2]
            for ii, jj, dd, cos in zip(
                (r2 + start).tolist(),
                c2.tolist(),
                d2.tolist(),
                sim[r2, c2].tolist(),
            ):
                if not (filled[ii] and filled[jj]):
                    continue  # косинус пустышки 0.0 сюда не доходит, страхуемся
                if md5_seen[ii] and md5_seen[jj] and md5_code[ii] == md5_code[jj]:
                    continue
                tier2.append((ii, jj, int(dd), float(cos)))
        # tier1: мал (сотни пар), косинус — прямым индексированием.
        d1 = dist[r1, c1]
        for k in range(len(r1)):
            ii, jj, dd = int(r1[k] + start), int(c1[k]), int(d1[k])
            if md5_seen[ii] and md5_seen[jj] and md5_code[ii] == md5_code[jj]:
                continue
            cosine = (
                float(sim[r1[k], c1[k]])
                if (sim is not None and filled[ii] and filled[jj])
                else None
            )
            tier1.append((ii, jj, dd, cosine))
    return tier1, tier2


def tier2_candidates(
    photos: list[Photo],
    store: Store,
    distance: int = NEAR_DUP_PHASH_DISTANCE,
    tier2_phash: int = NEAR_TIER2_PHASH,
    tier2_cosine: float = NEAR_TIER2_COSINE,
) -> list[tuple[str, str, int, float]]:
    """Пары второго яруса с обоими гейтами, канонический ключ a < b.

    Для фонового прохода верификации: сначала дешёвый векторный отбор,
    декодирование картинок — только для выживших.
    """
    candidates = [p for p in photos if p.phash]
    _, tier2 = _pair_gates(candidates, store, distance, tier2_phash, tier2_cosine)
    paths = [p.rel_path for p in candidates]
    out = []
    for i, j, d, cosine in tier2:
        a, b = sorted((paths[i], paths[j]))
        out.append((a, b, d, cosine))
    return out


def run_verification(
    store: Store,
    photos: list[Photo],
    distance: int = NEAR_DUP_PHASH_DISTANCE,
    tier2_phash: int = NEAR_TIER2_PHASH,
    tier2_cosine: float = NEAR_TIER2_COSINE,
    progress=None,
    batch_size: int = 500,
) -> dict:
    """Фоновый проход: верифицировать пары яруса 2, результат — в кеш.

    Проверка пары — декодирование обоих кадров с диска; на большом
    архиве это основное время индексации. Кладём результаты в
    pair_verify пачками, чтобы прогресс был виден и обрыв не терял всё.
    """
    from .verify import pair_match

    candidates = tier2_candidates(photos, store, distance, tier2_phash, tier2_cosine)
    cache = store.verify_load()
    todo = [c for c in candidates if (c[0], c[1]) not in cache]
    checked = verified = 0
    for start in range(0, len(todo), batch_size):
        batch = todo[start : start + batch_size]
        results = []
        for a, b, d, cosine in batch:
            ok = bool(pair_match(store.root, a, b))
            results.append((a, b, d, cosine, ok))
            verified += ok
        checked += len(batch)
        store.verify_save(results)
        store.commit()
        if progress:
            progress(f"  проверка пар {checked}/{len(todo)}")
    return {"candidates": len(candidates), "checked": checked, "verified": verified}


def near_groups(
    photos: list[Photo],
    distance: int = NEAR_DUP_PHASH_DISTANCE,
    store: Store | None = None,
    strong_cosine: float = NEAR_DUP_COSINE_STRONG,
    weak_cosine: float = NEAR_DUP_COSINE_WEAK,
    tier2_phash: int = NEAR_TIER2_PHASH,
    tier2_cosine: float = NEAR_TIER2_COSINE,
    verify: str = "live",
) -> list[Group]:
    """Группы near-дублей из пар двух ярусов (1.13).

    Ярус 1 — pHash ≤ distance: квалификация косинусом, как раньше.
    Ярус 2 — distance < pHash ≤ tier2_phash и cosine ≥ tier2_cosine:
    кандидаты на верификацию содержимого (verify.py). Эмбеддинг уверенно
    говорит «похожи», но не отличает деформированный снимок от чужой
    сцены с той же композицией — этим занимается верификатор.

    Пары, прошедшие отбор, складываются в группы двумя фазами. Плотные
    кластеры — клики: жадно от сильных рёбер, новый член принимается,
    только если похож на всех уже в группе. Так серия почти одинаковых
    кадров A~B, B~C с похожим C на A рисуется одной группой {A, B, C},
    а не двумя пересекающимися парами (скриншот 02.12.2026, ROADMAP
    0.27), и при этом одна пара-ловушка не склеивает две сцены в blob
    — чистая транзитивность давала группу из 25 файлов и 216 ложных
    пар на эталоне. Рёбра вне клик остаются парами со старой жадной
    покраской: без третьей стороны треугольника один файл может
    показаться в двух группах — его соседи между собой не похожи, и
    это честнее насильного слияния.

    verify="live" — пары без записи в кеш проверяются прямо здесь
    (консоль: dups/report/apply, evaluate); результат дописывается в кеш.
    verify="cache" — только готовые результаты из pair_verify; пары без
    записи пропускаются (веб: их проверяет фоновый проход после
    индексации, иначе запрос висел бы часами — ROADMAP 0.26).
    """
    # Burst-кадры в near-разборе не участвуют: analyze и так вычищает
    # их из групп, но без досрочного исключения фаза клик сковывает
    # серийные кадры с чужими файлами, и после вычистки остаются
    # склеенные между собой чужие группы.
    protected = burst_members(photos)
    candidates = [p for p in photos if p.phash and p.rel_path not in protected]
    if len(candidates) < 2:
        return []
    paths = [p.rel_path for p in candidates]

    tier1, tier2 = _pair_gates(candidates, store, distance, tier2_phash, tier2_cosine)
    cache = store.verify_load() if store is not None else {}

    # (a, b, dist, cosine, strong, verified) — strong: пара вносит в
    # группу квалификацию «вероятный дубль»; weak-пары — нет. Списки
    # держим в прежнем порядке обхода: ярус 1 по расстоянию, ярус 2
    # по убыванию косинуса — фаза 2 повторяет старую покраску шаг в шаг.
    accepted1: list[tuple[str, str, int, float | None, bool, bool]] = []
    accepted2: list[tuple[str, str, int, float | None, bool, bool]] = []

    for i, j, dist, cosine in sorted(tier1, key=lambda t: t[2]):
        a, b = paths[i], paths[j]
        if cosine is not None:
            strong = cosine >= strong_cosine
            if not strong and cosine < weak_cosine:
                continue
        else:
            strong = True
        # Верификация яруса 2 не обязательна для пары яруса 1, но если
        # фоновый проход уже проверял эту пару (при дефолтном пороге
        # она была ярусом 2), отметим её — иначе клики из таких пар
        # не соберутся при поднятом пороге «Похожесть кадра» (0.27).
        hit = cache.get(tuple(sorted((a, b))))
        accepted1.append((a, b, dist, cosine, strong, bool(hit and hit[2])))

    # Ярус 2: косинус уже наложен гейтами, осталась верификация
    # содержимого. Без store корня нет — пропускаем ярус.
    if tier2 and store is not None:
        from .verify import pair_match

        fresh: list[tuple[str, str, int, float, bool]] = []
        scored = sorted(tier2, key=lambda t: -t[3])
        for i, j, dist, cosine in scored:
            a, b = sorted((paths[i], paths[j]))
            hit = cache.get((a, b))
            if verify == "cache":
                if hit is None or not hit[2]:
                    continue
            else:
                if hit is not None:
                    ok = hit[2]
                else:
                    ok = bool(pair_match(store.root, a, b))
                    fresh.append((a, b, dist, cosine, ok))
                if not ok:
                    continue
            accepted2.append((a, b, dist, cosine, True, True))
        if fresh:
            store.verify_save(fresh)

    accepted = accepted1 + accepted2

    # Граф принятых пар. Две фазы:
    # 1. Плотные кластеры — клики: новый член принимается, только если
    #    похож на всех уже в группе. Цепочка A~B, B~C с похожим C на A
    #    рисуется одной группой {A, B, C}, а не двумя пересекающимися
    #    парами (скриншот 02.12.2026, ROADMAP 0.27). Полная связность
    #    не даёт одной паре-ловушке склеить две сцены в blob — чистая
    #    транзитивность давала группу из 25 файлов и 216 ложных пар
    #    на эталоне.
    # 2. Остальные рёбра — пары со старой жадной покраской: без третьей
    #    стороны треугольника группа не оправдана, и один файл может
    #    показаться в двух группах — его соседи между собой не похожи,
    #    это честнее, чем насильное слияние. Заодно поведение на
    #    несвязных данных остаётся прежним, эталон не дёргается.
    adj: dict[str, set[str]] = {}
    edge_of: dict[tuple[str, str], tuple[str, str, int, float | None, bool, bool]] = {}
    for a, b, dist, cosine, strong, verified in accepted:
        key = tuple(sorted((a, b)))
        edge_of[key] = (a, b, dist, cosine, strong, verified)
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)

    def pair_key(t: tuple[str, str, int, float | None, bool, bool]):
        a, b, dist, cosine, strong, verified = t
        return (
            not strong,
            dist,
            -(cosine if cosine is not None else -1.0),
            a,
            b,
        )

    def build_group(members: set[str]) -> Group:
        internal = [
            edge_of[tuple(sorted((m1, m2)))]
            for m1 in members
            for m2 in members
            if m1 < m2 and tuple(sorted((m1, m2))) in edge_of
        ]
        best = min(internal, key=pair_key)
        _, _, dist, cosine, _, verified = best
        detail: dict = {"phash_distance": dist, "cosine": cosine}
        if verified:
            detail["verified"] = True
        return Group(
            kind=NEAR_STRONG if any(e[4] for e in internal) else NEAR_WEAK,
            members=sorted(members),
            detail=detail,
        )

    edges_sorted = sorted(edge_of.values(), key=pair_key)

    # Фаза 1: клики. Кандидат, похожий на всех членов финальной группы,
    # обязан быть похожим на a и b семени — одного прохода по соседям
    # достаточно, добавление членов условие не ослабляет. Слияние в
    # группу — заявка сильнее, чем одиночная пара: просит выбрать
    # единственного оставляемого, поэтому у клики должен быть хотя бы
    # один верифицированный контентом член (см. 0.24: unverified-пары
    # яруса 1 с pHash 0 между чужими сценами — главный источник FP).
    cliques: list[set[str]] = []
    in_clique: set[str] = set()
    for a, b, *_ in edges_sorted:
        if a in in_clique or b in in_clique:
            continue
        members = {a, b}
        for v in sorted(adj.get(a, set()) | adj.get(b, set())):
            if v in in_clique or v in members:
                continue
            if all(tuple(sorted((v, m))) in edge_of for m in members):
                members.add(v)
        verified = any(
            edge_of[tuple(sorted((m1, m2)))][5]
            for m1 in members
            for m2 in members
            if m1 < m2 and tuple(sorted((m1, m2))) in edge_of
        )
        if len(members) > 2 and verified:
            cliques.append(members)
            in_clique |= members

    groups: list[Group] = [build_group(members) for members in cliques]

    # Фаза 2: рёбра вне клик — пары со старой покраской, обход шаг в
    # шаг как раньше: ярус 1 по расстоянию, ярус 2 по убыванию
    # косинуса; пропуск только если оба конца заняты. Ребро внутри
    # клики уже репортнуто как часть группы; рёбра между разными
    # кликами и к кликам наружу рисуются как раньше — один файл может
    # оказаться в паре и в клике одновременно, это те же пересечения,
    # что были до 0.27.
    used: set[str] = set()

    def _emit_pairs(edges: list[tuple[str, str, int, float | None, bool, bool]]):
        for a, b, dist, cosine, strong, verified in edges:
            if any(a in c and b in c for c in cliques):
                continue
            if a in used and b in used:
                continue
            used.update([a, b])
            detail: dict = {"phash_distance": dist, "cosine": cosine}
            if verified:
                detail["verified"] = True
            groups.append(
                Group(
                    kind=NEAR_STRONG if strong else NEAR_WEAK,
                    members=sorted([a, b]),
                    detail=detail,
                )
            )

    _emit_pairs(accepted1)
    _emit_pairs(accepted2)
    return groups


def store_paths(store: Store) -> list[str]:
    rows = store.query(
        "SELECT rel_path FROM photos WHERE embed IS NOT NULL "
        "ORDER BY COALESCE(taken_at, ''), rel_path"
    )
    return [r["rel_path"] for r in rows]


def _parse_stem(rel: str) -> tuple[str, int | None]:
    stem = Path(rel).stem
    match = SUFFIX_RE.search(stem)
    if match:
        return stem[: match.start()].strip(), int(match.group(1))
    return stem, None


def _drop_identical(members: list[str], by_path: dict[str, Photo]) -> list[str]:
    """Кадры с одинаковым md5 — это не burst, а побайтный дубль: убираем их."""
    counts: dict[str, int] = {}
    for rel in members:
        digest = by_path[rel].md5
        if digest:
            counts[digest] = counts.get(digest, 0) + 1
    top = max(counts.values(), default=0)
    if top < 2:
        return members
    primary = next(digest for digest, count in counts.items() if count == top)
    if counts[primary] == len(members):
        return []
    return [rel for rel in members if by_path[rel].md5 != primary]


def burst_groups(photos: list[Photo]) -> list[Group]:
    groups: list[Group] = []
    claimed: set[str] = set()
    by_path = {p.rel_path: p for p in photos}

    by_key: dict[tuple[str, str], list[Photo]] = {}
    for photo in photos:
        if photo.is_video:
            continue
        stem, index = _parse_stem(photo.rel_path)
        if index is None:
            continue
        key = (str(Path(photo.rel_path).parent), stem)
        by_key.setdefault(key, []).append(photo)

    for (folder, stem), items in sorted(by_key.items()):
        if len(items) < 2:
            continue
        members = _drop_identical(sorted(p.rel_path for p in items), by_path)
        if len(members) < 2:
            continue
        groups.append(
            Group(
                kind=BURST,
                members=members,
                detail={"reason": "серия с суффиксами (N)", "folder": folder, "stem": stem},
            )
        )
        claimed.update(members)

    by_folder: dict[str, list[Photo]] = {}
    for photo in photos:
        if photo.rel_path in claimed:
            continue
        by_folder.setdefault(str(Path(photo.rel_path).parent), []).append(photo)

    for folder, items in sorted(by_folder.items()):
        stamped = []
        for photo in items:
            if not photo.taken_at:
                continue
            try:
                stamped.append((dt.datetime.fromisoformat(photo.taken_at), photo))
            except ValueError:
                continue
        stamped.sort(key=lambda pair: pair[0])
        for group in _burst_by_time_and_look(stamped, by_path):
            group.detail["folder"] = folder
            groups.append(group)

    return groups


def _looks_like_same_moment(left: Photo, right: Photo) -> bool:
    """Серия снимается залпом: кадры рядом по времени И похожи между собой.

    Одного времени мало. Если снять сцену последовательно, кадры тоже
    окажутся в паре секунд друг от друга, и без этой проверки две трети
    архива окажутся защищены от разбора.

    Если хешей нет (видео), защиту оставляем: на всякий случай.
    """
    if not left.phash or not right.phash:
        return True
    distance = hamming_many(
        np.array([left.phash_int], dtype=np.uint64),
        np.array([right.phash_int], dtype=np.uint64),
    )
    return int(distance.reshape(-1)[0]) <= BURST_PHASH_DISTANCE


def _burst_by_time_and_look(
    stamped: list[tuple[dt.datetime, Photo]],
    by_path: dict[str, Photo],
) -> list[Group]:
    parent: dict[str, str] = {}

    def find(rel: str) -> str:
        while parent[rel] != rel:
            parent[rel] = parent[parent[rel]]
            rel = parent[rel]
        return rel

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        if ra < rb:
            parent[rb] = ra
        else:
            parent[ra] = rb

    for index, (moment, photo) in enumerate(stamped):
        parent.setdefault(photo.rel_path, photo.rel_path)
        for other_moment, other in stamped[index + 1 :]:
            if (other_moment - moment).total_seconds() > BURST_WINDOW_SECONDS:
                break
            parent.setdefault(other.rel_path, other.rel_path)
            if _looks_like_same_moment(photo, other):
                union(photo.rel_path, other.rel_path)

    buckets: dict[str, list[str]] = {}
    for rel in parent:
        buckets.setdefault(find(rel), []).append(rel)

    out: list[Group] = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        kept = _drop_identical(sorted(members), by_path)
        if len(kept) < 2:
            continue
        out.append(
            Group(
                kind=BURST,
                members=kept,
                keeper=None,
                detail={
                    "reason": f"снято подряд и кадры похожи, ≤ {BURST_WINDOW_SECONDS:g} с",
                },
            )
        )
    return out


def burst_members(photos: list[Photo]) -> set[str]:
    found: set[str] = set()
    for group in burst_groups(photos):
        found.update(group.members)
    return found


def choose_keepers(groups: list[Group], photos: list[Photo]) -> None:
    index = {p.rel_path: p for p in photos}

    def rank(rel: str) -> tuple:
        photo = index[rel]
        pixels = (photo.width or 0) * (photo.height or 0)
        suffixed = 1 if SUFFIX_RE.search(Path(rel).stem) else 0
        return (suffixed, -pixels, -photo.size, rel)

    for group in groups:
        if group.kind == BURST:
            group.keeper = None
            continue
        ranked = sorted(group.members, key=rank)
        group.keeper = ranked[0] if ranked else None


def calibration(
    store: Store,
    photos: list[Photo],
    cosine_thresholds: tuple[float, ...] = (0.80, 0.85, 0.90, 0.95, 0.98, 0.99),
    phash_thresholds: tuple[int, ...] = (0, 2, 4, 6, 8, 10, 14),
) -> dict:
    hash_rows = [p for p in photos if p.phash]
    phash_counts: dict[int, int] = {}
    if len(hash_rows) > 1:
        hashes = _phash_array(hash_rows)
        counts: dict[int, int] = {}
        for start in range(0, len(hashes), PAIR_CHUNK):
            dist = hamming_many(hashes[start : start + PAIR_CHUNK, None], hashes[None, :])
            for t in phash_thresholds:
                counts[t] = counts.get(t, 0) + int((dist <= t).sum())
        phash_counts = {t: counts.get(t, 0) // 2 for t in phash_thresholds}

    _, paths, vectors = store.embeddings()
    cosine_counts: dict[float, int] = {}
    if len(paths) > 1 and vectors.shape[0] > 1:
        unit = vectors / np.clip(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9, None)
        counts = {}
        for start in range(0, unit.shape[0], PAIR_CHUNK):
            sim = unit[start : start + PAIR_CHUNK] @ unit.T
            for t in cosine_thresholds:
                counts[t] = counts.get(t, 0) + int((sim >= t).sum())
        cosine_counts = {t: counts.get(t, 0) // 2 for t in cosine_thresholds}

    return {
        "photos": len(photos),
        "embedded": len(paths),
        "phash_pairs": phash_counts,
        "cosine_pairs": cosine_counts,
    }


def group_signature(kind: str, members: list[str]) -> str:
    """Устойчивый и уникальный отпечаток группы.

    Ключ из вида группы и первого файла не годится: при широком пороге
    две группы начинают с одного и того же файла, получают одинаковый
    ключ и делят между собой состояние выбора в интерфейсе.
    """
    joined = "\x1f".join(sorted(members)).encode("utf-8")
    h = 0xCBF29CE484222325
    for byte in joined:
        h = ((h ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{kind}:{h:016x}"


def apply_burst_protection(
    groups: list[Group],
    photos: list[Photo],
    include_burst: bool = True,
) -> tuple[list[Group], set[str]]:
    """Убирает из групп-дублей всё, что относится к burst-сериям.

    Единая точка правды: и dups, и report, и apply, и веб-интерфейс
    обязаны считать кандидатов именно так, иначе они разойдутся.
    """
    protected = burst_members(photos)
    kept: list[Group] = []
    for group in groups:
        members = [rel for rel in group.members if rel not in protected]
        if len(members) < 2:
            continue
        kept.append(
            Group(kind=group.kind, members=sorted(members), keeper=group.keeper, detail=group.detail)
        )
    if include_burst:
        kept += burst_groups(photos)
    return kept, protected


def analyze(
    photos: list[Photo],
    store: Store | None = None,
    phash_distance: int = NEAR_DUP_PHASH_DISTANCE,
    strong_cosine: float = NEAR_DUP_COSINE_STRONG,
    include_burst: bool = True,
    verify: str = "live",
) -> tuple[list[Group], set[str]]:
    """Полный разбор фотографий. Единая точка входа для всех команд."""
    groups = exact_groups(photos) + near_groups(
        photos,
        phash_distance,
        store,
        strong_cosine=strong_cosine,
        weak_cosine=max(0.0, strong_cosine - 0.15),
        verify=verify,
    )
    protected = burst_members(photos)
    kept: list[Group] = []
    for group in groups:
        members = [rel for rel in group.members if rel not in protected]
        if len(members) < 2:
            continue
        kept.append(
            Group(kind=group.kind, members=sorted(members), keeper=None, detail=group.detail)
        )
    if include_burst:
        kept += burst_groups(photos)
    choose_keepers(kept, photos)
    return kept, protected


def summarize(groups: list[Group]) -> dict[str, int]:
    out: dict[str, int] = {}
    for group in groups:
        out[group.kind] = out.get(group.kind, 0) + 1
    return out


def reclaimable_bytes(groups: list[Group], photos: list[Photo], kinds: set[str]) -> int:
    index = {p.rel_path: p for p in photos}
    total = 0
    for group in groups:
        if group.kind not in kinds:
            continue
        for rel in group.victims():
            total += index[rel].size
    return total