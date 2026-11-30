"""服务侧保留策略引擎:GFS(祖父-父-子)分级保留。

语义(针对某个系统、某个存储位置,输入为该位置的有效备份,按日期升序):

- daily   最新的 N 份;
- weekly  每个 ISO 周的代表:该周最新的全量(该周没有全量则取最新一份),
          保留最新 W 个"有备份的周"的代表;
- monthly 每个自然月的代表(同上,全量优先),保留最新 M 个"有备份的月"的代表;
- yearly  每年的代表(同上,全量优先),保留最新 Y 个"有备份的年"的代表;
- safety  最新可恢复点的完整恢复链(最新一份全量及其后的所有备份)永远保留——
  任何情况下不得让每系统最新的可恢复点变得不可恢复;没有全量时退化为保最新一份。

周/月/年代表优先取全量,是为了让每个长期保留点都能独立恢复,
而不是留下一条全量早已删除、拼不回去的增量链。

要点:
- 一份备份可同时被多级认领,某一级认领了它不影响其他级的计数;
- 没有新备份的时段(如造雪系统停雪季)不产生新的周/月分组,
  因此既不会把更老的备份"拉来凑数",已有的保留份也不会因时间流逝被挤掉或误删;
- 空备份、异常偏小备份、校验失败的副本在进入本引擎前已被过滤,不参与计数。
"""


def select_keep(backups, rules):
    """backups: 有效备份列表,按 (日期, id) 升序。
    返回 {bid: set(级别)}。"""
    claims = {}
    if not backups:
        return claims

    def claim(b, level):
        claims.setdefault(b.bid, set()).add(level)

    n = len(backups)

    if rules.daily > 0:
        for b in backups[n - min(rules.daily, n):]:
            claim(b, "daily")

    def group_reps(keyfn):
        """每组代表:最新的全量;组内没有全量则取最新一份。"""
        reps = {}
        for b in backups:  # 升序遍历,后者覆盖前者
            key = keyfn(b)
            cur = reps.get(key)
            if cur is None or b.kind == "full" or cur.kind != "full":
                reps[key] = b
        return reps

    if rules.weekly > 0:
        reps = group_reps(lambda b: (b.day.isocalendar()[0], b.day.isocalendar()[1]))
        for key in sorted(reps)[-rules.weekly:]:
            claim(reps[key], "weekly")

    if rules.monthly > 0:
        reps = group_reps(lambda b: (b.day.year, b.day.month))
        for key in sorted(reps)[-rules.monthly:]:
            claim(reps[key], "monthly")

    if rules.yearly > 0:
        reps = group_reps(lambda b: b.day.year)
        for key in sorted(reps)[-rules.yearly:]:
            claim(reps[key], "yearly")

    # 安全保底:最新全量及其后的所有备份(最新可恢复点的完整恢复链)
    full_idx = [i for i, b in enumerate(backups) if b.kind == "full"]
    if full_idx:
        for b in backups[full_idx[-1]:]:
            claim(b, "safety")
    else:
        claim(backups[-1], "safety")
    return claims
