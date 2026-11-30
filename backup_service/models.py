"""数据模型:保留规则、备份记录、副本、系统配置。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

LOCATIONS = ("local", "offsite")
LOCATION_CN = {"local": "本地", "offsite": "异地"}
LEVEL_CN = {
    "daily": "按天",
    "weekly": "按周",
    "monthly": "按月",
    "yearly": "按年",
    "safety": "安全保底",
}


@dataclass
class Rules:
    """GFS 分级保留规则:每一级保留多少份。"""
    daily: int = 7
    weekly: int = 4
    monthly: int = 6
    yearly: int = 2

    def as_dict(self):
        return {"daily": self.daily, "weekly": self.weekly,
                "monthly": self.monthly, "yearly": self.yearly}


@dataclass
class Copy:
    """某个存储位置上的一份物理副本。"""
    location: str
    size_gb: float
    checksum_ok: bool = True
    present: bool = True


@dataclass
class Backup:
    """一次逻辑备份;本地/异地各是一份 Copy。"""
    bid: int
    system: str
    day: date
    kind: str            # 'full' | 'inc'
    size_gb: float
    status: str = "ok"   # 'ok' | 'empty' | 'anomaly'
    copies: dict = field(default_factory=dict)   # location -> Copy
    claims: dict = field(default_factory=dict)   # location -> set(保留级别)

    def copy_valid(self, loc: str) -> bool:
        """该位置的副本是否可用来恢复/计入保留份数。

        空备份、异常偏小备份、校验失败的副本一律不算数——
        有问题的备份不能拿来凑保留份数。
        """
        c = self.copies.get(loc)
        return bool(c and c.present and c.checksum_ok) and self.status == "ok" and self.size_gb > 0

    def any_valid(self) -> bool:
        return any(self.copy_valid(loc) for loc in LOCATIONS)


@dataclass
class SystemCfg:
    """一个业务系统的备份配置。"""
    name: str
    label: str
    priority: int                 # 越小越重要,夜里窗口不够时先保
    full_gb: float
    inc_gb: float
    rules_local: Rules = field(default_factory=Rules)
    rules_offsite: Rules = field(default_factory=Rules)
    active_months: tuple = tuple(range(1, 13))   # 停雪季不产生新备份
    growth_per_day: float = 0.001
