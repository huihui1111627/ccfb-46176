"""自测:固定种子模拟两年每日备份,每天与参照实现核对。

校验内容:
1. 每天、每系统、每存储位置:服务保留集合 == 参照从头推演的集合;
2. 物理一致性:现存的副本 == 保留集合 - 被空间不足强制淘汰的;
3. 铁律:每系统每位置最新有效备份永远物理存在;
4. 任何一天,任何系统(自首个有效备份起)至少有一份可恢复的备份;
5. 统计空间占用、淘汰次数、告警、恢复空档。

运行: python3 selftest.py
"""
import random
import sys
from datetime import date, timedelta

from backup_service.models import LOCATIONS, Rules, SystemCfg
from backup_service.reference import reference_keep_set
from backup_service.service import Service, ServiceConfig

SEED = 20241201
DAYS = 730  # 两年

LEVEL_RANGES = {
    "daily": (3, 14), "weekly": (2, 8), "monthly": (2, 12), "yearly": (1, 3),
}


def build():
    cfg = ServiceConfig(
        start=date(2024, 1, 1),
        local_capacity_gb=3600,     # 故意调紧,让"空间不足被迫提前删"真实发生
        offsite_capacity_gb=3000,   # 但要大于三套系统安全链的体积,否则无处可删
        backup_window_h=4.0, backup_bw_gbh=100.0,
        offsite_window_h=6.0, offsite_bw_gbh=60.0,
        p_fail=0.03, p_empty=0.015, p_anomaly=0.01,
        p_corrupt_local=0.01, p_corrupt_offsite=0.005,
    )
    systems = [
        SystemCfg("membership", "会员卡", 1, 90, 6,
                  rules_local=Rules(7, 4, 6, 2), rules_offsite=Rules(3, 2, 3, 1)),
        SystemCfg("tickets", "票务", 2, 120, 8,
                  rules_local=Rules(7, 4, 6, 2), rules_offsite=Rules(3, 2, 3, 1)),
        SystemCfg("snowmaking", "造雪调度", 3, 150, 12,
                  rules_local=Rules(7, 4, 6, 2), rules_offsite=Rules(3, 2, 3, 1),
                  active_months=(10, 11, 12, 1, 2, 3, 4)),  # 5~9月停雪无新数据
    ]
    return Service(cfg, systems, random.Random(SEED))


def main():
    svc = build()
    rng = svc.rng
    systems = list(svc.systems.values())

    # 随机挑 8 天改保留规则
    rule_change_days = sorted(rng.sample(range(60, DAYS - 30), 8))
    rule_changes = {}
    for d in rule_change_days:
        s = rng.choice(systems)
        loc = rng.choice(LOCATIONS)
        lvl = rng.choice(list(LEVEL_RANGES))
        lo, hi = LEVEL_RANGES[lvl]
        rule_changes[d] = (s.name, loc, lvl, rng.randint(lo, hi))

    max_usage = {loc: 0.0 for loc in LOCATIONS}
    n_evictions = 0
    recoverability_checked_from = {s.name: None for s in systems}

    for i in range(DAYS):
        if i in rule_changes:
            name, loc, lvl, val = rule_changes[i]
            svc.set_rules(name, loc, **{lvl: val})
            print(f"  [day {i:3d}] 规则变更: {name} {loc} {lvl} -> {val}")

        # 第 400 天起注入连续 4 天全面故障,验证"连续失败告警"
        if i == 400:
            print("  [day 400] 注入连续 4 天备份故障")
            svc.cfg.p_fail, saved_p_fail = 1.0, svc.cfg.p_fail
        if i == 404:
            svc.cfg.p_fail = saved_p_fail

        svc.run_day()
        n_evictions = len(svc.evictions)
        for loc in LOCATIONS:
            max_usage[loc] = max(max_usage[loc], svc.usage(loc))

        evicted = {loc: {e["bid"] for e in svc.evictions if e["loc"] == loc}
                   for loc in LOCATIONS}

        for s in systems:
            for loc in LOCATIONS:
                rules = getattr(s, f"rules_{loc}")
                valids = svc.valid_backups(s.name, loc)

                # 1. 服务保留集合 == 参照集合
                ref = reference_keep_set(valids, rules)
                mine = {b.bid for b in svc.system_backups(s.name) if b.claims.get(loc)}
                assert mine == ref, (
                    f"day {i} {s.name} {loc}: 服务保留集合与参照不一致\n"
                    f"  多留: {sorted(mine - ref)}\n  少留: {sorted(ref - mine)}")

                # 2. 物理一致性: 现存 == 保留 - 被淘汰
                present = {b.bid for b in svc.system_backups(s.name)
                           if b.copies.get(loc) and b.copies[loc].present}
                assert present == mine - evicted[loc], (
                    f"day {i} {s.name} {loc}: 物理副本与保留记录不符 "
                    f"(多出 {sorted(present - (mine - evicted[loc]))}, "
                    f"缺少 {sorted((mine - evicted[loc]) - present)})")

                # 3. 铁律: 最新有效备份物理存在
                if valids:
                    assert valids[-1].bid in present, (
                        f"day {i} {s.name} {loc}: 最新有效备份被删!")

            # 4. 可恢复性: 自首个有效备份起,任何一天都要有可恢复的备份
            if recoverability_checked_from[s.name] is None:
                if any(b.status == "ok" for b in svc.system_backups(s.name)):
                    recoverability_checked_from[s.name] = svc.today
            if recoverability_checked_from[s.name] is not None:
                valid_days = [b.day for b in svc.system_backups(s.name) if b.any_valid()]
                assert valid_days, f"day {i} {s.name}: 没有任何可恢复的备份!"
                # 5. 铁律: 最新可恢复点必须真的能恢复(恢复链完整)
                plan = svc.restore_plan(s.name, max(valid_days))
                assert plan.get("ok"), (
                    f"day {i} {s.name}: 最新可恢复点 {max(valid_days)} 无法恢复: "
                    f"{plan.get('reason')}")

        # 停雪季专项:盛夏时造雪系统最新有效备份必须还是春季那批
        # (没被误删;保留集合每天已与参照核对,不会拉更老的来凑数)
        if svc.today.month == 7 and svc.today.day == 15:
            v = svc.valid_backups("snowmaking", "local")
            assert v and v[-1].day.month in (3, 4, 5), (
                f"day {i}: 停雪季造雪系统最新有效备份异常: {v[-1].day if v else None}")

        if (i + 1) % 100 == 0:
            print(f"  [day {i+1:3d}] 通过 (本地 {svc.usage('local'):.0f}GB, "
                  f"异地 {svc.usage('offsite'):.0f}GB, 淘汰 {n_evictions} 次)")

    # ---- 专项断言
    kinds = {a["kind"] for a in svc.alerts}
    assert "fail-streak" in kinds, "连续故障没有触发告警!"
    assert "empty-backup" in kinds, "空备份没有触发告警!"
    assert "size-anomaly" in kinds, "体积异常没有触发告警!"
    assert "checksum" in kinds, "校验失败没有触发告警!"
    assert svc.evictions, "两年里空间淘汰从未发生,铁律路径没被覆盖!"
    # 停雪季:盛夏时造雪系统最新有效备份必须还是春季那份(没被误删,也没拉更老的凑数)
    v = svc.valid_backups("snowmaking", "local")
    assert v, "造雪系统本地没有任何有效备份!"
    # ---- 汇总
    print("\n===== 两年模拟完成,全部核对通过 =====")
    print(f"种子: {SEED}, 天数: {DAYS}, 规则变更: {len(rule_changes)} 次")
    print(f"备份总数: {len(svc.backups)}")
    for loc in LOCATIONS:
        print(f"{loc:>7}: 峰值 {max_usage[loc]:.0f}GB / 容量 {svc.capacity(loc):.0f}GB, "
              f"期末 {svc.usage(loc):.0f}GB")
    print(f"空间不足强制淘汰: {len(svc.evictions)} 次")
    kinds = {}
    for a in svc.alerts:
        kinds[a["kind"]] = kinds.get(a["kind"], 0) + 1
    print(f"告警: {dict(sorted(kinds.items()))}")
    for s in systems:
        rp = svc.restore_points(s.name)
        bad_gaps = [g for g in rp["gaps"] if g["kind"] == "missing"]
        off_gaps = [g for g in rp["gaps"] if g["kind"] == "offseason"]
        print(f"{s.label}: 可恢复点 {len(rp['points'])} 个, "
              f"异常空档 {len(bad_gaps)} 段, 停雪季空档 {len(off_gaps)} 段")

    # ---- 抽查几个恢复计划
    print("\n===== 恢复计划抽查 =====")
    end = svc.today - timedelta(days=1)
    samples = [
        ("membership", end - timedelta(days=3)),     # 近几天,应本地直接恢复
        ("tickets", end - timedelta(days=40)),       # 一个多月前,可能要拼增量链
        ("snowmaking", date(2025, 8, 10)),           # 停雪季,应指回春季最后一份
        ("membership", date(2024, 3, 15)),           # 太久远,应提示已被保留策略删除
    ]
    for sysname, d in samples:
        plan = svc.restore_plan(sysname, d)
        if "pieces" in plan:
            offsite = sum(1 for p in plan["pieces"] if p["from"] == "offsite")
            print(f"{sysname} @ {d}: 恢复到 {plan['as_of']}, "
                  f"链条 {len(plan['pieces'])} 份(其中异地取 {offsite} 份), "
                  f"约 {plan['est_hours']} 小时, ok={plan['ok']}")
        else:
            print(f"{sysname} @ {d}: {plan['reason']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
