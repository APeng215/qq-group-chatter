"""Opt-in daily weather for the current bot and group."""
import asyncio
import json
import re
from datetime import datetime
from pathlib import Path

import httpx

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
    chance = f"，最高降水概率 {rain}%" if rain is not None else ""
    return f"{name}：{sky(daily['weather_code'][0])}，{low:g}～{high:g}℃{chance}"


def explicit_enable(text):
    text = re.sub(r"[\s，,。！!]", "", text)
    return bool(re.fullmatch(
        r"(?:神奈)?(?:请|帮我|给我|帮忙|麻烦|给本群|给这个群)*(?:开启|开通|打开|启用|订阅|启动)"
        r"(?:本群|每天|每日|早上|上午|早晨|九点|9点|的|定时|自动|群里)*天气(?:预报|播报|早报|推送|提醒|订阅|报道)*"
        r"(?:吧|啦|一下)?", text))


class Weather:
    def __init__(self, path=None, bot_provider=_get_bot, record_sent_message=None):
        self.path = Path(path or setting("WEATHER_SUBSCRIPTIONS_PATH", ".mem0/weather.json"))
        self.bot_provider = bot_provider
        self.record = record_sent_message
        self.worker = None

    def tool(self):
        return AgentTool("group_weather", "当前群每天北京时间09:00天气订阅。status查看，add登记单个城市（city只填城市名，region填省或国家，重名追问），remove用列表全名删除。登记不会开启。仅本轮明确要求开启天气播报才enable，disable关闭保留地点。查今日天气用搜索。",
            {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["status", "add", "remove", "enable", "disable"]},
                "city": {"type": "string", "minLength": 1, "maxLength": 100},
                "region": {"type": "string", "maxLength": 50}},
             "required": ["action"], "additionalProperties": False},
            self.configure, requires_context=True, cacheable=False)

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)

    async def configure(self, *, context, action, city="", region=""):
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
        if action == "enable":
            if not explicit_enable(context.weather_request):
                return {"error": "请在本群单独说「神奈，开启天气播报」确认，不得自行开启"}
            if not cities:
                return {"error": "请先登记城市，当前未开启"}
            sub["enabled"] = True
        elif action == "disable":
            sub["enabled"] = False
        elif action == "add":
            cities.update(matches)
        elif action == "remove":
            if city not in cities:
                return {"error": "请使用已登记的地点全名", "cities": list(cities)}
            del cities[city]
            if not cities:
                sub["enabled"] = False
        if action != "status":
            self.write(data)
        return {"enabled": sub["enabled"], "cities": list(cities), "time": "北京时间 09:00"}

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
        if (current.hour, current.minute) != (9, 0):
            return
        day = current.date().isoformat()
        await asyncio.gather(*(self.report(key, sub, day) for key, sub in self.read().items()
            if sub.get("enabled") is True and sub.get("cities") and sub.get("attempt") != day))

    async def report(self, key, sub, day):
        try:
            bot_id, group = key.split(":")
            bot = self.bot_provider(bot_id)
            results = await asyncio.gather(*(forecast(k, v) for k, v in sub["cities"].items()),
                                           return_exceptions=True)
            lines = []
            for name, result in zip(sub["cities"], results):
                if isinstance(result, Exception):
                    record_error("weather_forecast", result)
                else:
                    lines.append(result)
            if not lines:
                return
            data = self.read()
            current = now()
            if data.get(key) != sub or current.strftime("%Y-%m-%d %H:%M") != day + " 09:00":
                return
            # Reserve before sending. QQ may accept a message even if the call times out.
            data[key]["attempt"] = day
            self.write(data)
            text = "早上好！今天的天气（北京时间）\n" + "\n".join(lines) + "\n数据来源 Open-Meteo"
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
