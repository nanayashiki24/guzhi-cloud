import json


def make_stock_js(code="000001", name="甲", price=10.0, data_timestamp="2026-12-24"):
    obj = {
        "code": code, "name": name, "market": "sz",
        "snapshot": {"price": price, "marketCap": 100.0, "peTTM": 10.0, "pb": 1.0,
                     "divYield": 0.0, "epsTTM": 1.0, "bps": 10.0,
                     "epsFwd": 1.0, "dps": 0.0},
        "fairRange": {"low": 5.0, "high": 15.0, "lowCap": 50.0, "highCap": 150.0},
        "levels": {"fairLow": 5.0, "buyZone": 8.0, "watchLine": 10.0,
                   "midPoint": 10.0, "fairHigh": 15.0},
        "zones": [
            {"min": 0, "max": 8, "label": "击球区", "tone": "green"},
            {"min": 8, "max": 10, "label": "偏低区", "tone": "blue"},
            {"min": 10, "max": 15, "label": "偏贵区", "tone": "amber"},
            {"min": 15, "max": 9999, "label": "极端定价", "tone": "red"},
        ],
        "dataTimestamp": data_timestamp, "shares": 10.0,
        "traps": [], "segments": [], "scenarios": {}, "peers": {},
        "marketPricing": "", "triggers": [], "gaps": [], "footer": "",
    }
    return ('window.GUZHI = window.GUZHI || {};\n'
            f'window.GUZHI["{code}"] = {json.dumps(obj, ensure_ascii=False)};\n')
