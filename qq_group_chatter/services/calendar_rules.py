"""Calendar schedules use local Beijing minutes, never shell crontabs."""
from datetime import timedelta

from cronsim import CronSim, CronSimError

RULE = {"type": "string", "description":
        "北京时间五段 cron（分 时 日 月 星期，周一=1，周日=0）。工作日早八点 0 8 * * 1-5，每月1日 0 9 1 * *。按用户意图填写，不让用户写表达式。"}


def occurrence(rule, moment, *, previous=False):
    if len(rule.split()) != 5 or not rule.isascii():
        raise ValueError("expected five fields")
    try:
        return next(CronSim(rule, moment, reverse=previous))
    except (CronSimError, StopIteration, OverflowError) as exc:
        raise ValueError("invalid or unreachable calendar schedule") from exc


def matches(rule, now):
    minute = now.replace(second=0, microsecond=0)
    return occurrence(rule, minute - timedelta(minutes=1)) == minute
