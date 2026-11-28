"""剪接方案求解。

模型
----
- 全片共 S 句（由原录句界推出），每句指派一个覆盖它的版本；
- 只有在「可换版句界」处，相邻两句才允许取不同版本；
- 成片总采样点数不得超过上限 max_output_samples；
- 目标：先最小化换版次数；并列时取成片更短者（更贴合节目空档）。

求解
----
按句做动态规划：每个 (句, 版本) 状态维护 (换版次数, 成片长度) 的
Pareto 前沿（两者都小才占优）。长度只增不减，因此超过上限的条目
可以直接剪枝。版本数 <= 4、句数有限，前沿规模很小。

无解分三类，均给出原因且不生成成片：
- uncovered_sentence            某句没有任何可用版本（覆盖不足 / 约束过严）
- locked_run_no_common_version  不可换版的连续句段没有共同版本
- exceeds_cap                   结构可行，但最短可行成片仍超上限
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import ANY_PICKUP, KNOWN_VERSION_IDS, ORIGINAL, PlanSpec


class PlanInputError(ValueError):
    """spec 与音频元数据对不上（对应 HTTP 422）。"""

    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


@dataclass
class Failure:
    code: str
    message: str
    details: dict = field(default_factory=dict)


@dataclass
class Solution:
    assignment: list[str]  # 每句选用的版本 id，按原句序
    switch_count: int
    total_samples: int


@dataclass
class SolveOutcome:
    solution: Solution | None = None
    failure: Failure | None = None


@dataclass
class PlanContext:
    spec: PlanSpec
    sentence_count: int
    version_ids: list[str]          # 固定顺序：original 在前，其余按 id 排序
    switchable: set[int]            # 可换版句界
    covering: list[set[str]]        # 每句被哪些版本覆盖
    constraint: list[str | None]    # 每句的约束（None / 版本 id / any_pickup）
    allowed: list[set[str]]         # 每句可用版本 = 覆盖 ∩ 约束
    seg_len: dict[tuple[int, str], int]  # (句子, 版本) -> 该句在该版本中的采样数


def build_context(spec: PlanSpec, frames: dict[str, int]) -> PlanContext:
    """把 spec 与各版本音频帧数对齐，构造求解上下文。不合格抛 PlanInputError。"""
    unknown = sorted(set(spec.versions) - KNOWN_VERSION_IDS)
    if unknown:
        raise PlanInputError(f"未知版本 id：{unknown}", {"unknown_versions": unknown})
    if ORIGINAL not in spec.versions:
        raise PlanInputError("versions 必须包含 original（原录）")
    orig = spec.versions[ORIGINAL]
    if orig.first_sentence != 0:
        raise PlanInputError("original.first_sentence 必须为 0（原录覆盖全部句子）")
    sentence_count = orig.sentence_count
    if sentence_count < 1:
        raise PlanInputError("original 至少需要一句（boundaries 至少 2 个点）")

    version_ids = [ORIGINAL] + sorted(v for v in spec.versions if v != ORIGINAL)

    for vid, vs in spec.versions.items():
        last = vs.first_sentence + vs.sentence_count - 1
        if last > sentence_count - 1:
            raise PlanInputError(
                f"{vid} 覆盖到第 {last} 句，超出全片句数 {sentence_count}",
                {"version": vid, "last_sentence": last, "sentence_count": sentence_count},
            )
        if vid in frames and vs.boundaries[-1] > frames[vid]:
            raise PlanInputError(
                f"{vid} 的句界终点 {vs.boundaries[-1]} 超出音频长度 {frames[vid]} 个采样点",
                {"version": vid, "boundary_end": vs.boundaries[-1], "n_frames": frames[vid]},
            )

    switchable = set(spec.switchable_boundaries)
    bad = sorted(b for b in switchable if not 1 <= b <= sentence_count - 1)
    if bad:
        raise PlanInputError(
            f"可换版句界必须在 1..{sentence_count - 1} 之间，非法值：{bad}",
            {"invalid_boundaries": bad, "sentence_count": sentence_count},
        )

    constraint: list[str | None] = [None] * sentence_count
    for c in spec.sentence_constraints:
        if c.sentence >= sentence_count:
            raise PlanInputError(
                f"约束指向第 {c.sentence} 句，超出全片句数 {sentence_count}",
                {"sentence": c.sentence, "sentence_count": sentence_count},
            )
        if c.version != ANY_PICKUP and c.version not in spec.versions:
            raise PlanInputError(
                f"第 {c.sentence} 句的约束引用了未提供的版本 {c.version!r}",
                {"sentence": c.sentence, "version": c.version},
            )
        if constraint[c.sentence] is not None:
            raise PlanInputError(f"第 {c.sentence} 句有重复约束", {"sentence": c.sentence})
        constraint[c.sentence] = c.version

    covering: list[set[str]] = [set() for _ in range(sentence_count)]
    seg_len: dict[tuple[int, str], int] = {}
    for vid, vs in spec.versions.items():
        for j in range(vs.sentence_count):
            i = vs.first_sentence + j
            covering[i].add(vid)
            seg_len[(i, vid)] = vs.boundaries[j + 1] - vs.boundaries[j]

    allowed: list[set[str]] = []
    for i in range(sentence_count):
        ok = set(covering[i])
        c = constraint[i]
        if c == ANY_PICKUP:
            ok -= {ORIGINAL}
        elif c is not None:
            ok &= {c}
        allowed.append(ok)

    return PlanContext(
        spec=spec,
        sentence_count=sentence_count,
        version_ids=version_ids,
        switchable=switchable,
        covering=covering,
        constraint=constraint,
        allowed=allowed,
        seg_len=seg_len,
    )


@dataclass
class _Entry:
    """DP 前沿条目：到某句为止、以某版本结尾的一种前缀方案。"""

    switches: int
    length: int
    prev_version: str | None  # 上一句所用版本；首句为 None
    prev_index: int           # 上一句前沿列表中的下标；首句为 -1


def _prune(entries: list[_Entry]) -> list[_Entry]:
    """保留 Pareto 最优：按 (换版次数, 长度) 排序后，长度不再严格下降即被占优。"""
    entries.sort(key=lambda e: (e.switches, e.length))
    kept: list[_Entry] = []
    best_len: int | None = None
    for e in entries:
        if best_len is not None and e.length >= best_len:
            continue  # 换版不更少、长度也不更短 -> 被占优
        kept.append(e)
        best_len = e.length
    return kept


def _locked_runs(sentence_count: int, switchable: set[int]) -> list[tuple[int, int]]:
    """按可换版句界把句子切成「不可换版连续句段」[a, b]。"""
    runs: list[tuple[int, int]] = []
    start = 0
    for i in range(1, sentence_count):
        if i in switchable:
            runs.append((start, i - 1))
            start = i
    runs.append((start, sentence_count - 1))
    return runs


def _min_possible_length(ctx: PlanContext, runs: list[tuple[int, int]]) -> int:
    """完全不考虑换版次数时的最短成片长度（按句段独立取最短共同版本）。"""
    total = 0
    for a, b in runs:
        common = set(ctx.allowed[a])
        for i in range(a + 1, b + 1):
            common &= ctx.allowed[i]
        total += min(
            sum(ctx.seg_len[(i, v)] for i in range(a, b + 1)) for v in common
        )
    return total


def solve(ctx: PlanContext) -> SolveOutcome:
    """在上限内求换版次数最少的方案；无解时返回带原因的 Failure。"""
    spec = ctx.spec
    sentence_count = ctx.sentence_count
    cap = spec.max_output_samples

    # 1) 逐句可用性
    for i in range(sentence_count):
        if not ctx.allowed[i]:
            return SolveOutcome(failure=Failure(
                code="uncovered_sentence",
                message=f"第 {i} 句没有任何可用版本（覆盖不足或约束过严）",
                details={
                    "sentence": i,
                    "constraint": ctx.constraint[i],
                    "covering_versions": sorted(ctx.covering[i]),
                },
            ))

    # 2) 不可换版句段必须有共同版本
    runs = _locked_runs(sentence_count, ctx.switchable)
    for a, b in runs:
        common = set(ctx.allowed[a])
        for i in range(a + 1, b + 1):
            common &= ctx.allowed[i]
        if not common:
            return SolveOutcome(failure=Failure(
                code="locked_run_no_common_version",
                message=(
                    f"第 {a}–{b} 句之间不允许换版，"
                    "但没有任何一个版本能同时覆盖这些句子"
                ),
                details={
                    "run": [a, b],
                    "allowed_per_sentence": {
                        str(i): sorted(ctx.allowed[i]) for i in range(a, b + 1)
                    },
                },
            ))

    def exceeds_cap_failure() -> SolveOutcome:
        min_possible = _min_possible_length(ctx, runs)
        return SolveOutcome(failure=Failure(
            code="exceeds_cap",
            message=(
                f"最短可行成片为 {min_possible} 个采样点，"
                f"仍超过上限 {cap}（超出 {min_possible - cap}）"
            ),
            details={
                "min_possible_samples": min_possible,
                "max_output_samples": cap,
            },
        ))

    # 3) DP：状态 (句, 版本) -> Pareto 前沿；超过上限的条目直接剪枝
    order = ctx.version_ids
    first: dict[str, list[_Entry]] = {}
    for v in order:
        if v in ctx.allowed[0]:
            length = ctx.seg_len[(0, v)]
            if length <= cap:
                first[v] = [_Entry(0, length, None, -1)]
    if not first:
        return exceeds_cap_failure()
    frontiers: list[dict[str, list[_Entry]]] = [first]

    for i in range(1, sentence_count):
        cur: dict[str, list[_Entry]] = {v: [] for v in order if v in ctx.allowed[i]}
        for u, entries in frontiers[-1].items():
            for idx, e in enumerate(entries):
                for v in cur:
                    if u != v and i not in ctx.switchable:
                        continue  # 该句界不允许换版
                    nlen = e.length + ctx.seg_len[(i, v)]
                    if nlen > cap:
                        continue
                    cur[v].append(_Entry(
                        e.switches + (1 if u != v else 0), nlen, u, idx,
                    ))
        cur = {v: _prune(es) for v, es in cur.items() if es}
        if not cur:
            # 第 2 步已保证结构可行，这里空集只能是上限所致
            return exceeds_cap_failure()
        frontiers.append(cur)

    # 4) 终点选最优：先换版次数，后成片长度；版本顺序固定保证结果确定
    best_v: str | None = None
    best_e: _Entry | None = None
    for v in order:
        for e in frontiers[-1].get(v, []):
            if best_e is None or (e.switches, e.length) < (best_e.switches, best_e.length):
                best_v, best_e = v, e
    if best_v is None or best_e is None:  # 理论不可达，保险
        return exceeds_cap_failure()

    switch_count, total_samples = best_e.switches, best_e.length
    assignment = [""] * sentence_count
    v, e, i = best_v, best_e, sentence_count - 1
    while True:
        assignment[i] = v
        if e.prev_version is None:
            break
        prev_v, prev_i = e.prev_version, e.prev_index
        e = frontiers[i - 1][prev_v][prev_i]
        v, i = prev_v, i - 1

    return SolveOutcome(solution=Solution(
        assignment=assignment,
        switch_count=switch_count,
        total_samples=total_samples,
    ))
