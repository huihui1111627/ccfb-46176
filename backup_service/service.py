"""备份保留管理服务本体。

模拟要素:
- 时钟: self.today,每天 run_day() 推进一步,可快进;
- 夜间备份窗口: 带宽 x 时长 = 当夜可写总量,按系统优先级排队,装不下的顺延;
- 本地 + 异地两处存储,各有容量上限和各自的保留规则;
- 空间不足时强制提前淘汰,但每系统最新有效备份永不删;
- 告警: 连续失败、空备份、体积异常偏小、校验失败、存储将满。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta

from .models import LOCATIONS, LOCATION_CN, Backup, Copy, SystemCfg
from .retention import select_keep


@dataclass
class ServiceConfig:
    start: date
    local_capacity_gb: float = 5000.0
    offsite_capacity_gb: float = 3000.0
    backup_window_h: float = 4.0        # 夜间备份窗口时长
    backup_bw_gbh: float = 100.0        # 备份写入带宽
    offsite_window_h: float = 6.0       # 异地复制窗口时长
    offsite_bw_gbh: float = 60.0        # 异地链路带宽
    restore_bw_gbh: float = 150.0       # 本地恢复读取带宽
    offsite_restore_bw_gbh: float = 40.0  # 异地取回带宽
    offsite_latency_h: float = 1.0      # 异地取回固定延迟
    fail_streak_alert: int = 3          # 连续多少天无有效备份触发告警
    # 模拟故障概率(自测注入用)
    p_fail: float = 0.0
    p_empty: float = 0.0
    p_anomaly: float = 0.0
    p_corrupt_local: float = 0.0
    p_corrupt_offsite: float = 0.0


class Service:
    def __init__(self, cfg: ServiceConfig, systems, rng: random.Random | None = None):
        self.cfg = cfg
        self.systems = {s.name: s for s in systems}
        self.today = cfg.start
        self.rng = rng or random.Random()
        self.backups: list[Backup] = []
        self.next_bid = 1
        self.offsite_queue: list[int] = []   # 待复制到异地的 bid
        self.log: list[dict] = []
        self.alerts: list[dict] = []
        self.evictions: list[dict] = []
        self.fail_streak = {s.name: 0 for s in systems}
        self._streak_alerted = {s.name: False for s in systems}
        self._watermark = {loc: False for loc in LOCATIONS}

    # ---------------------------------------------------------------- 基础

    def _log(self, kind, msg):
        self.log.append({"day": self.today.isoformat(), "kind": kind, "msg": msg})
        if len(self.log) > 2000:
            del self.log[:1000]

    def _alert(self, system, level, kind, message):
        self.alerts.append({"day": self.today.isoformat(), "system": system,
                            "level": level, "kind": kind, "message": message})

    def _active(self, s: SystemCfg, day: date) -> bool:
        return day.month in s.active_months

    def system_backups(self, name):
        return [b for b in self.backups if b.system == name]

    def valid_backups(self, name, loc):
        return sorted((b for b in self.system_backups(name) if b.copy_valid(loc)),
                      key=lambda b: (b.day, b.bid))

    def usage(self, loc) -> float:
        return round(sum(c.size_gb for b in self.backups
                         for c in [b.copies.get(loc)] if c and c.present), 2)

    def capacity(self, loc) -> float:
        return self.cfg.local_capacity_gb if loc == "local" else self.cfg.offsite_capacity_gb

    def set_rules(self, system, loc, **kw):
        rules = getattr(self.systems[system], f"rules_{loc}")
        for k, v in kw.items():
            assert k in ("daily", "weekly", "monthly", "yearly") and int(v) >= 0
            setattr(rules, k, int(v))
        self._log("rules", f"{self.systems[system].label} {LOCATION_CN[loc]}保留规则改为 {rules.as_dict()}")

    # ---------------------------------------------------------------- 主循环

    def run_days(self, n):
        for _ in range(int(n)):
            self.run_day()

    def run_day(self):
        day = self.today
        self._nightly_window(day)
        self._offsite_sync(day)
        self._prune(day)
        self._update_streaks(day)
        self._check_storage_watermark()
        self.today += timedelta(days=1)

    # ---------------------------------------------------------------- 夜间备份窗口

    def _planned_size(self, s, kind, day):
        base = s.full_gb if kind == "full" else s.inc_gb
        days = (day - self.cfg.start).days
        grown = base * (1.0 + s.growth_per_day) ** days
        return round(grown * self.rng.uniform(0.9, 1.1), 2)

    def _detect_status(self, s, kind, size):
        """质量检测:空备份、体积突然比平时小很多 -> 判为无效,不得凑保留份数。"""
        if size <= 0:
            return "empty"
        hist = [b.size_gb for b in self.backups
                if b.system == s.name and b.kind == kind and b.status == "ok"][-10:]
        if len(hist) >= 5:
            med = sorted(hist)[len(hist) // 2]
            if size < 0.5 * med:
                return "anomaly"
        return "ok"

    def _nightly_window(self, day):
        budget = self.cfg.backup_window_h * self.cfg.backup_bw_gbh  # 当夜可写 GB
        jobs = [s for s in self.systems.values() if self._active(s, day)]
        jobs.sort(key=lambda s: s.priority)  # 窗口不够时先保重要的
        self._made_valid = set()
        for s in jobs:
            # 距上次有效全量满 7 天就做全量(周日没排上的,工作日补做),否则增量;
            # 系统首次备份必为全量(否则没有恢复基线)
            last_full = max((b.day for b in self.system_backups(s.name)
                             if b.kind == "full" and b.status == "ok"), default=None)
            kind = "full" if last_full is None or (day - last_full).days >= 7 else "inc"
            size = self._planned_size(s, kind, day)

            if self.rng.random() < self.cfg.p_fail:
                self._log("miss", f"{s.label} 备份任务失败(模拟故障)")
                continue
            if size > budget:
                self._log("miss", f"{s.label} 夜间窗口不足,今晚未备份(已按优先级顺延)")
                continue
            budget -= size

            r = self.rng.random()
            if r < self.cfg.p_empty:
                size = 0.0
            elif r < self.cfg.p_empty + self.cfg.p_anomaly:
                size = round(size * 0.1, 2)

            status = self._detect_status(s, kind, size)
            b = Backup(self.next_bid, s.name, day, kind, size, status)
            self.next_bid += 1
            corrupt = self.rng.random() < self.cfg.p_corrupt_local
            b.copies["local"] = Copy("local", size, checksum_ok=not corrupt)
            self.backups.append(b)

            if status == "empty":
                self._alert(s.name, "critical", "empty-backup",
                            f"{s.label} {day} 产生空备份,已判无效,不计入保留份数")
            elif status == "anomaly":
                self._alert(s.name, "critical", "size-anomaly",
                            f"{s.label} {day} 备份体积 {size}GB 远小于平时,已隔离不计入保留份数")
            if corrupt:
                self._alert(s.name, "critical", "checksum",
                            f"{s.label} {day} 本地副本校验失败,不计入保留份数")
            if status == "ok" and not corrupt:
                self._made_valid.add(s.name)
                self.offsite_queue.append(b.bid)

    # ---------------------------------------------------------------- 异地复制

    def _offsite_sync(self, day):
        budget = self.cfg.offsite_window_h * self.cfg.offsite_bw_gbh
        by_id = {b.bid: b for b in self.backups}
        pending = []
        for bid in self.offsite_queue:
            b = by_id[bid]
            src = b.copies.get("local")
            if not (src and src.present and src.checksum_ok):
                self._log("miss", f"{self.systems[b.system].label} {b.day} 本地副本不可用,异地复制取消")
                continue
            if b.size_gb > budget:
                pending.append(bid)  # 链路不够,排队等明晚
                continue
            budget -= b.size_gb
            corrupt = self.rng.random() < self.cfg.p_corrupt_offsite
            b.copies["offsite"] = Copy("offsite", b.size_gb, checksum_ok=not corrupt)
            if corrupt:
                self._alert(b.system, "warning", "checksum",
                            f"{self.systems[b.system].label} {b.day} 异地副本校验失败")
        self.offsite_queue = pending

    # ---------------------------------------------------------------- 保留与淘汰

    def _prune(self, day):
        for s in self.systems.values():
            for loc in LOCATIONS:
                rules = getattr(s, f"rules_{loc}")
                valids = self.valid_backups(s.name, loc)
                claims = select_keep(valids, rules)
                for b in self.system_backups(s.name):
                    c = b.copies.get(loc)
                    if c and c.present and b.bid not in claims:
                        c.present = False
                        self._log("delete", f"{s.label} {b.day} {b.kind} 从{LOCATION_CN[loc]}删除(保留策略)")
                    b.claims[loc] = claims.get(b.bid, set())
        for loc in LOCATIONS:
            self._forced_evict(loc)

    def _protected(self, loc):
        """每系统在该位置不可淘汰的集合:最新可恢复点 + 它的完整恢复链。

        即:最新的有效全量及其之后的所有有效备份(恢复链),
        没有全量时退化为只保最新一份有效备份。
        """
        protected = set()
        for s in self.systems.values():
            valids = self.valid_backups(s.name, loc)
            if not valids:
                continue
            full_idx = [i for i, b in enumerate(valids) if b.kind == "full"]
            if full_idx:
                for b in valids[full_idx[-1]:]:
                    protected.add(b.bid)
            else:
                protected.add(valids[-1].bid)
        return protected

    def _forced_evict(self, loc):
        """空间不足被迫提前删。铁律:每系统最新可恢复点及其恢复链永不删。"""
        other = {"local": "offsite", "offsite": "local"}
        guard = 0
        while self.usage(loc) > self.capacity(loc) and guard < 100000:
            guard += 1
            protected = self._protected(loc)
            cands = []
            for s in self.systems.values():
                for b in self.valid_backups(s.name, loc):
                    if b.bid in protected:
                        continue
                    cands.append((0 if b.copy_valid(other[loc]) else 1,  # 另一处还有副本的优先删
                                  len(b.claims.get(loc, ())),            # 认领级别少的优先删
                                  b.day, b.bid, b))                      # 越老越先删
            if not cands:
                self._alert(None, "critical", "storage-full",
                            f"{LOCATION_CN[loc]}存储超限,但只剩各系统最新恢复链,拒绝删除")
                break
            cands.sort(key=lambda t: t[:4])
            victim = cands[0][4]
            victim.copies[loc].present = False
            victim.claims[loc] = set()  # 已物理删除,不再计入保留集合
            self.evictions.append({"day": self.today.isoformat(), "system": victim.system,
                                   "backup_day": victim.day.isoformat(), "loc": loc, "bid": victim.bid})
            self._log("evict", f"空间不足,提前删除 {self.systems[victim.system].label} "
                               f"{victim.day} 的{LOCATION_CN[loc]}副本")

    # ---------------------------------------------------------------- 告警

    def _update_streaks(self, day):
        for s in self.systems.values():
            if not self._active(s, day):
                continue  # 停雪季没有新数据是计划内的,不算失败
            if s.name in self._made_valid:
                self.fail_streak[s.name] = 0
                self._streak_alerted[s.name] = False
            else:
                self.fail_streak[s.name] += 1
                n = self.fail_streak[s.name]
                if n >= self.cfg.fail_streak_alert and not self._streak_alerted[s.name]:
                    self._streak_alerted[s.name] = True
                    self._alert(s.name, "critical", "fail-streak",
                                f"{s.label} 已连续 {n} 天没有有效备份")

    def _check_storage_watermark(self):
        for loc in LOCATIONS:
            hot = self.usage(loc) > 0.9 * self.capacity(loc)
            if hot and not self._watermark[loc]:
                self._alert(None, "warning", "storage-watermark",
                            f"{LOCATION_CN[loc]}存储占用超过 90%({self.usage(loc)}/{self.capacity(loc)}GB)")
            self._watermark[loc] = hot

    # ---------------------------------------------------------------- 查询:下一批将被删除

    def next_deletions(self, system, loc):
        """假设今晚再来一份新备份,哪些现在保留的备份会掉出保留集合。"""
        s = self.systems[system]
        rules = getattr(s, f"rules_{loc}")
        valids = self.valid_backups(system, loc)
        if not valids:
            return []
        now = set(select_keep(valids, rules))
        fake = Backup(bid=10 ** 9, system=system, day=self.today, kind="inc", size_gb=1.0)
        nxt = set(select_keep(valids + [fake], rules))
        dropped = now - nxt
        return [b.day.isoformat() for b in valids if b.bid in dropped]

    # ---------------------------------------------------------------- 查询:恢复规划

    def restore_plan(self, system, target_day: date):
        """回答:要查 target_day 的数据,用哪份备份、先恢复哪几份增量、大概多久。"""
        bs = [b for b in self.system_backups(system)
              if b.day <= target_day and b.any_valid()]
        if not bs:
            ever = [b for b in self.system_backups(system) if b.day <= target_day]
            avail = [b.day for b in self.system_backups(system) if b.any_valid()]
            if ever:
                reason = (f"该日期之前的备份已按保留策略全部删除"
                          + (f",目前最早可恢复到 {min(avail)}" if avail else ""))
            else:
                reason = "该日期之前从未产生过备份"
            return {"ok": False, "reason": reason}
        target = max(bs, key=lambda b: (b.day, b.bid))
        fulls = [b for b in bs if b.kind == "full" and b.day <= target.day]
        if not fulls:
            return {"ok": False, "reason": "缺少全量备份,无法恢复"}
        base = max(fulls, key=lambda b: (b.day, b.bid))
        chain = [base] + sorted((b for b in bs if b.kind == "inc" and base.day < b.day <= target.day),
                                key=lambda b: (b.day, b.bid))
        pieces, total_h, missing = [], 0.0, 0
        for b in chain:
            if b.copy_valid("local"):
                src, t = "local", b.size_gb / self.cfg.restore_bw_gbh
            elif b.copy_valid("offsite"):
                src = "offsite"
                t = b.size_gb / self.cfg.offsite_restore_bw_gbh + self.cfg.offsite_latency_h
            else:
                src, t, missing = None, 0.0, missing + 1
            total_h += t
            pieces.append({"bid": b.bid, "day": b.day.isoformat(), "kind": b.kind,
                           "size_gb": b.size_gb, "from": src or "缺失"})
        return {
            "ok": missing == 0,
            "system": system,
            "requested": target_day.isoformat(),
            "as_of": target.day.isoformat(),
            "coverage_gap_days": (target_day - target.day).days,
            "pieces": pieces,
            "est_hours": round(total_h, 2),
            "reason": "" if missing == 0 else f"链条中有 {missing} 份备份两处都不可用",
        }

    # ---------------------------------------------------------------- 查询:可恢复时间点与空档

    def restore_points(self, system):
        s = self.systems[system]
        days = sorted({b.day for b in self.system_backups(system) if b.any_valid()})
        points = [d.isoformat() for d in days]
        gaps = []
        for a, b in zip(days, days[1:]):
            if (b - a).days > 1:
                gaps.append(self._make_gap(s, a + timedelta(days=1), b - timedelta(days=1)))
        if days and days[-1] < self.today - timedelta(days=1):
            gaps.append(self._make_gap(s, days[-1] + timedelta(days=1),
                                       self.today - timedelta(days=1), ongoing=True))
        return {"points": points, "gaps": gaps}

    def _make_gap(self, s, start, end, ongoing=False):
        if all(not self._active(s, start + timedelta(days=i))
               for i in range((end - start).days + 1)):
            kind = "offseason"      # 停雪季,计划内
        elif end >= self.today - timedelta(days=s.rules_local.daily):
            kind = "missing"        # 按天级别覆盖范围内缺备份:异常(连续失败/窗口不足)
        else:
            kind = "thinned"        # 更老的备份被周/月/年级别稀疏化:策略正常
        return {"from": start.isoformat(), "to": end.isoformat(),
                "days": (end - start).days + 1,
                "kind": kind, "ongoing": ongoing}

    # ---------------------------------------------------------------- 汇总状态(网页用)

    def state(self):
        protected = {loc: self._protected(loc) for loc in LOCATIONS}
        systems = []
        for s in sorted(self.systems.values(), key=lambda x: x.priority):
            entries = []
            cutoff = self.today - timedelta(days=60)
            for b in sorted(self.system_backups(s.name), key=lambda b: (b.day, b.bid), reverse=True):
                retained = any(b.claims.get(loc) for loc in LOCATIONS)
                present = any(b.copies.get(loc) and b.copies[loc].present for loc in LOCATIONS)
                if not (retained or present or b.day >= cutoff):
                    continue
                entries.append({
                    "bid": b.bid, "day": b.day.isoformat(), "kind": b.kind,
                    "size_gb": b.size_gb, "status": b.status,
                    "claims_local": sorted(b.claims.get("local", ())),
                    "claims_offsite": sorted(b.claims.get("offsite", ())),
                    "protected_local": b.bid in protected["local"],
                    "protected_offsite": b.bid in protected["offsite"],
                    "local": self._copy_state(b, "local"),
                    "offsite": self._copy_state(b, "offsite"),
                })
            rp = self.restore_points(s.name)
            systems.append({
                "name": s.name, "label": s.label, "priority": s.priority,
                "active_now": self._active(s, self.today),
                "fail_streak": self.fail_streak[s.name],
                "rules_local": s.rules_local.as_dict(),
                "rules_offsite": s.rules_offsite.as_dict(),
                "backups": entries,
                "next_deletions": {loc: self.next_deletions(s.name, loc) for loc in LOCATIONS},
                "gaps": rp["gaps"], "n_points": len(rp["points"]),
                "latest_point": rp["points"][-1] if rp["points"] else None,
            })
        return {
            "today": self.today.isoformat(),
            "storage": {loc: {"used": self.usage(loc), "cap": self.capacity(loc)}
                        for loc in LOCATIONS},
            "offsite_queue": list(self.offsite_queue),
            "alerts": self.alerts[::-1][:60],
            "log": self.log[::-1][:120],
            "systems": systems,
        }

    @staticmethod
    def _copy_state(b, loc):
        c = b.copies.get(loc)
        if not c:
            return "-"
        if not c.present:
            return "deleted"
        if not c.checksum_ok:
            return "corrupt"
        if b.status != "ok":
            return "invalid"
        return "ok"
