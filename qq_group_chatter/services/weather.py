"""Opt-in daily weather for the current bot and group."""
import asyncio
from .calendar_rules import RULE, matches as schedule_matches, occurrence
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import httpx

from qq_group_chatter.agent.identity import BOT_IDENTITY_PROMPT
from qq_group_chatter.prompt_loader import load_prompt
from qq_group_chatter.agent.tools import AgentTool, setting
from qq_group_chatter.models import build_group_conversation_context
from qq_group_chatter.observability import record_error
from qq_group_chatter.services.group_tools import _get_bot
from qq_group_chatter.time_utils import LOCAL_TIMEZONE


def now():
    return datetime.now(LOCAL_TIMEZONE)


def sky(code):
    for codes, label in [
        ((0, 1), "晴"), ((2,), "多云"), ((3,), "阴"), ((45, 48), "雾"),
        ((51, 53, 55), "毛毛雨"), ((56, 57, 66, 67), "冻雨"),
        ((61, 63, 65), "雨"), ((80, 81, 82), "阵雨"),
        ((71, 73, 75, 77, 85, 86), "雪"), ((95, 96, 99), "雷暴"),
    ]:
        if code in codes:
            return label
    return "天气状况未知"


async def lookup(city, region):
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get("https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city.removesuffix("市"), "language": "zh", "count": 30})
        results = response.raise_for_status().json().get("results", [])
    places = {}
    for item in results:
        if not item.get("feature_code", "").startswith("PPL"):
            continue
        area = " ".join(filter(None, [item.get(k) for k in ("country", "admin1", "admin2")]))
        if region and region.removesuffix("省") not in area:
            continue
        if item["name"].removesuffix("市").casefold() != city.removesuffix("市").casefold():
            continue
        label = area if area.endswith(item["name"] + "市") else f"{area} {item['name']}".strip()
        places[label] = [item["latitude"], item["longitude"]]
    return places


async def forecast(name, coords):
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": coords[0], "longitude": coords[1], "timezone": "Asia/Shanghai",
            "forecast_days": 1, "daily": "weather_code,temperature_2m_min,temperature_2m_max,precipitation_probability_max"})
        daily = response.raise_for_status().json()["daily"]
    low, high = daily["temperature_2m_min"][0], daily["temperature_2m_max"][0]
    rain = daily["precipitation_probability_max"][0]
    return Forecast(sky(daily["weather_code"][0]), low, high, rain)


@dataclass(frozen=True)
class Forecast:
    sky: str
    low: float
    high: float
    rain: int | None

    def facts(self):
        rain = f"，最高降水概率 {self.rain}%" if self.rain is not None else ""
        return f"{self.sky}，{self.low:g}～{self.high:g}℃{rain}"


def city_names(labels):
    short = [label.split()[-1].removesuffix("市") for label in labels]
    return [name if name and short.count(name) == 1 else label
            for label, name in zip(labels, short)]


class Weather:
    def __init__(self, path=None, bot_provider=_get_bot, record_sent_message=None, llm=None):
        self.path = Path(path or setting("WEATHER_SUBSCRIPTIONS_PATH", ".mem0/weather.json"))
        self.bot_provider = bot_provider or _get_bot
        self.record = record_sent_message
        self.llm = llm
        self.worker = None

    async def compose(self, forecasts, day):
        facts = {city: f.facts() for city, f in forecasts.items()}
        if self.llm is not None:
            try:
                async with asyncio.timeout(max(0.1, min(25, 56 - now().second))):
                    raw = await self.llm.ainvoke(
                        json.dumps({"日期": day, "北京时间": now().strftime("%H:%M"), "各地预报": {k: asdict(v) for k, v in forecasts.items()}},
                                   ensure_ascii=False),
                        system_prompt=BOT_IDENTITY_PROMPT + "\n" + load_prompt("weather_morning.txt"),
                        response_format={"type": "json_object"},
                        trace_context={"component": "weather", "operation": "morning_report"})
                parts = json.loads(raw)
                if not isinstance(parts, dict) or set(parts) != set(facts):
                    raise ValueError("Missing forecast")
                paragraphs = []
                for city, text in parts.items():
                    f = forecasts[city]
                    if not isinstance(text, str) or city not in text or re.search(
                            r"来源|数据来自|提供商|open[\s_-]*meteo|https?://|www\.|[{}<>]|\[CQ:", text, re.I):
                        raise ValueError("Invalid weather prose")
                    expected = [f.low, f.high]
                    if f.rain is not None:
                        expected.append(f.rain)
                    numbers = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", text.replace("−", "-"))]
                    chances = re.findall(r"(\d+)\s*[%％]", text)
                    if sorted(numbers) != sorted(expected) or chances != ([] if f.rain is None else [str(f.rain)]):
                        raise ValueError("Weather values changed")
                    paragraphs.append(text.strip())
                return "\n".join(paragraphs)
            except Exception as exc:
                record_error("weather_compose", exc)
        return "\n".join(f"{city}今天{fact}" for city, fact in facts.items())

    def tool(self):
        return AgentTool("group_weather", "群友想让你每天早上报天气、顺便报另一个城市或以后不用报了。默认北京时间09:00，只管本群。schedule 修改周期不改变开关，enable 也可传 cron。status查看，add登记单个城市（city只填城市名，region填省或国家，重名追问），remove可用城市简称，重名时先问清。按实际变化回答，没变化时别重复报喜。登记不会开启。本轮明确要求开启或结合上文明确确认（如“开启”）即可enable，无固定口令，disable关闭保留地点。查今日天气用搜索。",
            {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["status", "add", "remove", "enable", "disable", "schedule"]},
                "cron": RULE,
                "city": {"type": "string", "minLength": 1, "maxLength": 100},
                "region": {"type": "string", "maxLength": 50}},
             "required": ["action"], "additionalProperties": False},
            self.configure, requires_context=True, group_only=True, cacheable=False)

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)

    async def configure(self, *, context, action, city="", region="", cron=None):
        if not context or context.conversation_type != "group" or not context.bot_user_id or not context.group_id:
            return {"error": "group_only"}
        key = f"{context.bot_user_id}:{context.group_id}"
        if action in ("add", "remove") and not city.strip():
            return {"error": "city_required"}
        if action == "add":
            matches = await lookup(city.strip(), region.strip())
            if len(matches) != 1:
                return {"error": "请补充省份或更准确的城市名", "candidates": list(matches)}
        # No awaits between reading and atomically replacing the file.
        data = self.read()
        sub = data.setdefault(key, {"enabled": False, "cities": {}})
        cities = sub["cities"]
        before = sub.copy(), list(cities)
        if action == "schedule" and cron is None:
            return {"error": "missing_schedule"}
        if cron is not None:
            if action not in ("enable", "schedule"):
                return {"error": "use_schedule_or_enable"}
            try:
                occurrence(cron, now())
            except ValueError:
                return {"error": "invalid_schedule"}
            sub["cron"] = " ".join(cron.split())
        if action == "enable":
            if not cities:
                return {"error": "还没说要报哪里的天气，问问群友想听哪个城市"}
            sub["enabled"] = True
        elif action == "disable":
            sub["enabled"] = False
        elif action == "add":
            cities.update(matches)
        elif action == "remove":
            city = city.strip()
            candidates = [city] if city in cities else [
                label for label in cities
                if label.split()[-1].removesuffix("市") == city.removesuffix("市")
                and (not region or region.removesuffix("省") in label)]
            if len(candidates) != 1:
                return {"error": "有好几个同名的地方，问清是哪一个" if candidates else "本群没在报这个地方",
                        "cities": candidates or list(cities)}
            del cities[candidates[0]]
            if not cities:
                sub["enabled"] = False
        if action != "status":
            self.write(data)
        return {"enabled": sub["enabled"], "cities": list(cities), "time": "北京时间 " + sub.get("cron", "09:00"),
                "changed": before != (sub, list(cities))}

    async def start(self):
        if self.worker is None:
            self.worker = asyncio.create_task(self.run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception as exc:
                record_error("weather_schedule", exc)
            await asyncio.sleep(10)

    async def tick(self):
        current = now()
        minute = current.strftime("%Y-%m-%d %H:%M")
        due = []
        for key, sub in self.read().items():
            if not sub.get("enabled") or not sub.get("cities"):
                continue
            attempt = sub.get("attempt", "")
            if attempt == minute or attempt + " 09:00" == minute:
                continue
            if schedule_matches(sub.get("cron", "0 9 * * *"), current):
                due.append(self.report(key, sub, minute))
        await asyncio.gather(*due)

    async def report(self, key, sub, day):
        try:
            bot_id, group = key.split(":")
            bot = self.bot_provider(bot_id)
            results = await asyncio.gather(*(forecast(k, v) for k, v in sub["cities"].items()),
                                           return_exceptions=True)
            forecasts = {}
            for name, result in zip(city_names(sub["cities"]), results):
                if isinstance(result, Exception):
                    record_error("weather_forecast", result)
                else:
                    forecasts[name] = result
            if not forecasts:
                return
            text = await self.compose(forecasts, day.split()[0])
            data = self.read()
            current = now()
            if data.get(key) != sub or current.strftime("%Y-%m-%d %H:%M") != day:
                return
            # Reserve before sending. QQ may accept a message even if the call times out.
            data[key]["attempt"] = day
            self.write(data)
            async with asyncio.timeout(15):
                result = await bot.call_api("send_group_msg", group_id=int(group),
                    message=[{"type": "text", "data": {"text": text}}])
            if self.record:
                mid = result.get("message_id") if isinstance(result, dict) else None
                ctx = build_group_conversation_context(group_id=group, user_id=bot_id,
                    bot_user_id=bot_id, message_id=mid or "", nickname="神奈", timestamp=current.timestamp())
                await self.record(context=ctx, content=text, message_id=mid)
        except Exception as exc:
            record_error("weather_report", exc)
