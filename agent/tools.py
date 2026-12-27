"""Agent 可调用工具：天气查询（Open-Meteo 地理编码 + 预报，免费、无需密钥）。"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .config import Settings, get_settings

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# WMO 天气现象代码 → 中文描述
WMO_TEXT: dict[int, str] = {
    0: "晴", 1: "大部晴朗", 2: "局部多云", 3: "阴",
    45: "雾", 48: "冻雾",
    51: "轻微毛毛雨", 53: "毛毛雨", 55: "浓毛毛雨",
    56: "轻微冻毛毛雨", 57: "浓冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "轻微冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "小阵雨", 81: "中阵雨", 82: "强阵雨",
    85: "小阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴小冰雹", 99: "雷阵雨伴强冰雹",
}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "查询指定城市当前的天气实况与未来 3 天天气预报，包含气温、体感温度、湿度、风速、天气现象与降水概率。",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {
                        "type": "string",
                        "description": "城市名称，支持中文或英文，例如「北京」「上海」「Shenzhen」",
                    }
                },
                "required": ["city"],
            },
        },
    }
]

# 工具名 → 前端事件 node / 详情展示标签
TOOL_NODES: dict[str, str] = {"get_weather": "tool:weather"}
TOOL_LABELS: dict[str, str] = {"get_weather": "weather / get_weather"}


def weather_text(code: Any) -> str:
    try:
        return WMO_TEXT.get(int(code), f"未知天气码({code})")
    except (TypeError, ValueError):
        return "未知"

async def get_weather(city: str, settings: Settings | None = None) -> dict[str, Any]:
    """根据城市名查询实况与未来 3 天预报；失败时返回结构化 ok=False 供模型兜底。"""
    s = settings or get_settings()
    city = str(city or "").strip()
    if not city:
        return {"ok": False, "city": city, "error": "缺少城市名称，请提供要查询的城市"}

    try:
        async with httpx.AsyncClient(timeout=s.weather_timeout, follow_redirects=True) as client:
            geo_resp = await client.get(
                GEOCODE_URL,
                params={"name": city, "count": 5, "language": "zh", "format": "json"},
            )
            geo_resp.raise_for_status()
            results = geo_resp.json().get("results") or []
            if not results:
                return {"ok": False, "city": city, "error": f"未找到城市「{city}」，请核对城市名称"}

            # 同名地点优先取中国境内、人口最多的城市
            place = max(
                results,
                key=lambda r: (r.get("country_code") == "CN", int(r.get("population") or 0)),
            )
            forecast_resp = await client.get(
                FORECAST_URL,
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "current": (
                        "temperature_2m,relative_humidity_2m,apparent_temperature,"
                        "weather_code,wind_speed_10m"
                    ),
                    "daily": (
                        "weather_code,temperature_2m_max,temperature_2m_min,"
                        "precipitation_probability_max"
                    ),
                    "timezone": place.get("timezone") or "auto",
                    "forecast_days": 3,
                },
            )
            forecast_resp.raise_for_status()
            data = forecast_resp.json()
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "city": city, "error": f"天气服务请求失败：{exc}"}

    current = data.get("current") or {}
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    codes = daily.get("weather_code") or []
    highs = daily.get("temperature_2m_max") or []
    lows = daily.get("temperature_2m_min") or []
    pops = daily.get("precipitation_probability_max") or []

    return {
        "ok": True,
        "city": place["name"],
        "region": " / ".join(x for x in (place.get("admin1"), place.get("country")) if x),
        "timezone": data.get("timezone"),
        "coordinates": {"latitude": place["latitude"], "longitude": place["longitude"]},
        "observed_at": current.get("time"),
        "current": {
            "weather": weather_text(current.get("weather_code")),
            "temperature_c": current.get("temperature_2m"),
            "apparent_temperature_c": current.get("apparent_temperature"),
            "humidity_percent": current.get("relative_humidity_2m"),
            "wind_kmh": current.get("wind_speed_10m"),
        },
        "daily": [
            {
                "date": dates[i],
                "weather": weather_text(codes[i]) if i < len(codes) else "未知",
                "max_c": highs[i] if i < len(highs) else None,
                "min_c": lows[i] if i < len(lows) else None,
                "precipitation_probability_percent": pops[i] if i < len(pops) else None,
            }
            for i in range(len(dates))
        ],
        "source": "Open-Meteo",
    }


ToolHandler = Callable[[dict[str, Any], Settings | None], Awaitable[dict[str, Any]]]


async def _run_get_weather(args: dict[str, Any], settings: Settings | None) -> dict[str, Any]:
    return await get_weather(str(args.get("city") or ""), settings)


TOOL_HANDLERS: dict[str, ToolHandler] = {"get_weather": _run_get_weather}


async def call_tool(
    name: str, arguments: dict[str, Any], settings: Settings | None = None
) -> dict[str, Any]:
    """按函数名分发工具调用，统一返回可回填给模型的 JSON 对象。"""
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        return {"ok": False, "error": f"未知工具：{name}"}
    if not isinstance(arguments, dict):
        return {"ok": False, "error": "工具参数必须是 JSON 对象"}
    return await handler(arguments, settings)
