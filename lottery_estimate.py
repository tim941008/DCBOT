"""志願序中籤機率估算。

台科大初選為志願序分發。官方抽選規則（電算中心「新選課系統說明會」
簡報，教務處網站 544158721.ppsx）：
- 由第 1 志願開始逐輪抽：先抽完所有課程的志願 1 登記者，
  再抽志願 2，依此類推；某課在前面志願輪已抽滿，後面志願不再抽。
- 每人有分數（志願 1 輪 2400 分、志願 3 輪 2300 分，逐輪遞減），
  前面志願已中籤者該輪扣 50 分，依分數排序優先權；連中不連續扣分。
- 衝堂、同課名、體育已中一門、通識上限（四年制 3 門）等會排除後續志願。

官方不公布各志願序登記人數，本模組以可取得的「登記／已選人數 vs 名額上限」
做透明估算，並明示假設，避免把估算講成保證：

假設其他登記者的志願序偏向前面：P(第 k 志願) 正比於 0.75^(k-1)，
k=1..10（熱門課多數人排前面，均勻分布會高估第一志願機率）。
排在你前面志願序的人先分發，同志願序的人與你一起抽剩餘名額：

    前面人數 ~ Binomial(總人數, P(志願序比你前面))
    同序人數 ≈ 總人數 × P(與你同序)
    機率 ≈ E[min(1, (名額上限 - 前面人數) / (同序人數 + 1))]
"""

from __future__ import annotations

ASSUMED_RANK_SPREAD = 10


def estimate_lottery_probability(
    applicants: int,
    capacity: int,
    rank: int,
    *,
    rank_spread: int = ASSUMED_RANK_SPREAD,
) -> float:
    """估算某志願序的中籤機率（0..1）。

    applicants: 目前登記／已選人數（含自己與否影響極小，視為總競爭人數）
    capacity: 名額上限；<=0 或不限人數時回傳 1.0
    rank: 你的志願序（1 起）
    """
    if capacity <= 0:
        return 1.0
    if applicants <= capacity:
        return 1.0
    rank = max(1, int(rank))
    spread = max(1, int(rank_spread))
    weights = [0.75**k for k in range(spread)]
    weight_total = sum(weights)
    p_ahead = sum(weights[: min(rank - 1, spread)]) / weight_total
    p_same = (weights[rank - 1] / weight_total) if rank <= spread else 0.0
    same_rank = applicants * p_same
    # 前面志願序人數 A ~ Binomial(applicants, p_ahead)，以常態近似積分，
    # 避免期望值近似在臨界點出現 100% -> 1% 的不合理斷崖。
    mean_ahead = applicants * p_ahead
    var_ahead = applicants * p_ahead * (1 - p_ahead)
    if var_ahead <= 0:
        remaining = capacity - mean_ahead
        if remaining <= 0:
            return 0.0
        return max(0.0, min(1.0, remaining / (same_rank + 1)))
    import math

    sd = math.sqrt(var_ahead)
    total = 0.0
    steps = 200
    lo, hi = mean_ahead - 4 * sd, mean_ahead + 4 * sd
    for i in range(steps + 1):
        a = lo + (hi - lo) * i / steps
        weight = math.exp(-0.5 * ((a - mean_ahead) / sd) ** 2)
        remaining = capacity - a
        win = 0.0 if remaining <= 0 else min(1.0, remaining / (same_rank + 1))
        total += weight * win * (0.5 if i in (0, steps) else 1.0)
    norm = sum(
        math.exp(-0.5 * (((lo + (hi - lo) * i / steps) - mean_ahead) / sd) ** 2)
        * (0.5 if i in (0, steps) else 1.0)
        for i in range(steps + 1)
    )
    return max(0.0, min(1.0, total / norm))


def format_lottery_estimate(applicants: int, capacity: int, *, unlimited: bool = False) -> str:
    """課程卡用的一行估算文字；未超額時回傳空字串（不佔版面）。

    選課比例與不分志願序中籤率採社群工具（NTUST-Tool 志願序助手）的
    既有算法：比例 = 登記人數 / 名額上限，中籤率 = min(100%, 上限/人數)。
    各志願序機率為本模組模型估算，官方未公布分發演算法。
    """
    if unlimited or capacity <= 0 or applicants <= capacity:
        return ""
    ratio = applicants / capacity
    base_pct = min(100.0, capacity / applicants * 100)
    parts = []
    for rank in (1, 2, 3, 5):
        pct = estimate_lottery_probability(applicants, capacity, rank) * 100
        parts.append(f"第{rank}志願約 {pct:.0f}%")
    return (
        f"🎲 選課比例 {ratio:.1f}（{applicants} 人搶 {capacity} 名額）"
        f"｜不分志願序中籤率約 {base_pct:.0f}%｜"
        + "｜".join(parts)
        + "（估算，非保證）"
    )
