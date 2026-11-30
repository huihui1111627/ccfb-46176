"""参照实现:每天从全部历史从头推演一遍应保留的备份集合。

与 backup_service.retention 独立编写(不同的代码路径),
供自测每天核对:服务在线维护的保留集合必须与参照完全一致。
"""
from itertools import groupby


def _group_representatives(bs, keyfn):
    """每组代表:组内最新的全量;没有全量则取最新一份。按组键升序返回 [(key, bid)]。"""
    out = []
    for key, grp in groupby(bs, keyfn):
        members = list(grp)  # bs 已按日期升序
        fulls = [b for b in members if b.kind == "full"]
        out.append((key, (fulls[-1] if fulls else members[-1]).bid))
    return out


def reference_keep_set(backups, rules):
    """返回应保留的 bid 集合。"""
    bs = sorted(backups, key=lambda b: (b.day, b.bid))
    keep = set()
    if not bs:
        return keep

    # 按天:最新 daily 份
    if rules.daily > 0:
        keep.update(b.bid for b in bs[-rules.daily:])

    # 按周/月/年:分组取代表,再取最新若干组
    if rules.weekly > 0:
        reps = _group_representatives(bs, lambda b: (b.day.isocalendar()[0], b.day.isocalendar()[1]))
        keep.update(bid for _, bid in reps[-rules.weekly:])
    if rules.monthly > 0:
        reps = _group_representatives(bs, lambda b: (b.day.year, b.day.month))
        keep.update(bid for _, bid in reps[-rules.monthly:])
    if rules.yearly > 0:
        reps = _group_representatives(bs, lambda b: b.day.year)
        keep.update(bid for _, bid in reps[-rules.yearly:])

    # 安全保底:最新全量及其之后的全部备份(最新可恢复点的恢复链)
    fulls = [i for i, b in enumerate(bs) if b.kind == "full"]
    if fulls:
        keep.update(b.bid for b in bs[fulls[-1]:])
    else:
        keep.add(bs[-1].bid)
    return keep
