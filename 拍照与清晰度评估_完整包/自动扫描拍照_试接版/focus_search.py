"""单视野的局部峰搜索。采样与电机边界由调用方负责。"""
import math


def find_focus(sample, low, high, start, direction, coarse, fine, budget, *, adaptive_steps=False, allow_reverse_probe=True):
    rows = {}

    def take(target, purpose):
        if target not in rows:
            if len(rows) >= budget:
                raise RuntimeError('达到拍摄预算，尚未确认焦点；已保留试拍图')
            row = sample(target, purpose)
            score = row['Tenengrad']
            if not math.isfinite(score) or score < 0:
                raise RuntimeError('清晰度分数无效')
            rows[target] = row
        return rows[target]['Tenengrad']

    def bracket():
        ordered = sorted(rows, key=lambda key: rows[key]['实际Z'])
        best = max(ordered, key=lambda key: rows[key]['Tenengrad'])
        winners = [i for i, key in enumerate(ordered) if rows[key]['Tenengrad'] == rows[best]['Tenengrad']]
        first, last = winners[0], winners[-1]
        if first > 0 and last < len(ordered) - 1:
            left, right = ordered[first - 1], ordered[last + 1]
            return min(left, right), best, max(left, right)
        return None

    target = start
    score = take(target, '起始试拍')
    step = coarse
    max_step = max(coarse, min(8 * coarse, (high - low) // 12)) if adaptive_steps else 2 * coarse
    limits = None
    while True:
        available = high - target if direction > 0 else target - low
        if available < fine:
            # A coarse step can cross a peak and still leave the edge as
            # the strongest sampled point. Recheck inward without extending Z.
            ordered = sorted(rows, reverse=direction > 0)
            while len(ordered) >= 2 and abs(ordered[0] - ordered[1]) >= 2 * fine:
                mid = (ordered[0] + ordered[1]) // 2
                take(mid, '边缘内侧补拍')
                limits = bracket()
                if limits:
                    break
                ordered.insert(1, mid)
            if limits:
                break
            raise RuntimeError('已到安全搜索边缘，尚未找到两侧分数都较低的焦点')
        advance = min(step, available)
        # Avoid leaving a remainder smaller than a usable sampling step.
        if available - advance < fine:
            advance = available
        target += direction * advance
        next_score = take(target, '粗搜索')
        if allow_reverse_probe and len(rows) == 2 and next_score < score:
            # With a reused start there can still be room on the glass side.
            # Probe that side only inside the already inset command window.
            opposite_room = start - low if direction > 0 else high - start
            if opposite_room >= fine:
                opposite = start - direction * min(coarse, opposite_room)
                opposite_score = take(opposite, '反向试探')
                if opposite_score > score:
                    target, next_score = opposite, opposite_score
                    direction = -direction
        if adaptive_steps and len(rows) == 2 and next_score <= score:
            # Check for a peak skipped by the first step near the safe start.
            near, far = start, target
            while abs(near - far) >= 2 * fine and len(rows) < budget - 6:
                mid = (near + far) // 2
                if take(mid, '起始附近补拍') > score:
                    break
                far = mid
        limits = bracket()
        if limits:
            break
        if next_score > score:
            step = min(max_step, max(coarse, step * 3 // 2))
        else:
            # A drop without a bracket can be a long descent away from the
            # start. Keep covering Z at a coarse spacing until a peak is bounded.
            step = max(coarse if adaptive_steps else fine, step // 2)
        score = next_score

    left, best, right = limits
    # A weak peak needs closer inspection. Keep refining until the bracket
    # fits the positional resolution or there are only enough frames to scan it.
    while right - left > 6 * fine and (not adaptive_steps or budget - len(rows) > 6):
        known = sorted(key for key in rows if left <= key <= right)
        a, b = max(zip(known, known[1:]), key=lambda gap: gap[1] - gap[0])
        if b - a < 2 * fine:
            break
        take((a + b) // 2, '缩小范围')
        limits = bracket()
        if limits is None:
            raise RuntimeError('缩小范围后未能确认局部峰值；请检查已保存照片')
        left, best, right = limits

    # Subdivide each remaining gap evenly to avoid a tiny last move.
    min_gap = fine
    if adaptive_steps:
        remaining = budget - len(rows)
        if remaining < 1 and right - left > 2 * fine:
            raise RuntimeError('剩余照片不足以细扫；请增加最多照片数或缩小安全搜索范围')
        fine = max(fine, math.ceil((right - left) / max(1, min(6, remaining + 1))))
    known = sorted(key for key in rows if left <= key <= right)
    if adaptive_steps and len(rows) < budget:
        a, b = max(zip(known, known[1:]), key=lambda gap: gap[1] - gap[0])
        if b - a >= 2 * min_gap and all(y - x < 2 * fine for x, y in zip(known, known[1:])):
            take((a + b) // 2, '细扫')
    for a, b in zip(known, known[1:]):
        segments = max(1, (b - a) // fine)
        for index in range(1, segments):
            take(a + round((b - a) * index / segments), '细扫')

    winner = max(rows.values(), key=lambda row: row['Tenengrad'])
    if bracket() is None or sum(row['Tenengrad'] == winner['Tenengrad'] for row in rows.values()) != 1:
        raise RuntimeError('没有唯一的区间内部最高分；保留照片，未执行回位')
    return winner
