#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeployVera weather station — weather-push collector (pure stdlib, no pip deps).

Push contract (weather-push worker, verified 2026-12-11):
  POST https://weather.2088x.com/weather
  {"platform":"deployvera","city":"...","flag":"...","name":"DeployVera",
   "temp":..,"desc":..,"code":..,"humidity":..,"wind":..,"rain":..,"source":..,"ts":..}
Worker keys: w:<platform> (weather) + hb:<platform> (heartbeat). No auth.
The worker throttles the weather write if the last push was < 15 min ago but
always refreshes hb — so a 5 min loop keeps hb fresh and the reading current.

Sources, in order: Open-Meteo current -> wttr.in -> Open-Meteo hourly.
On total failure the last good reading is re-pushed with its original ts so the
heartbeat stays alive without faking a fresh observation.

Also serves /health on $PORT (default 3000) so the worker can probe this node
as type "http" instead of heartbeat-only.

All settings come from env vars with DeployVera defaults baked in:
  WW_PLATFORM WW_CITY WW_FLAG WW_NAME WW_TZ WW_LAT WW_LON WW_INTERVAL WW_PUSH_URL
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLATFORM = os.environ.get("WW_PLATFORM", "deployvera")
CITY = os.environ.get("WW_CITY", "乞拉朋齐")
FLAG = os.environ.get("WW_FLAG", "🇮🇳")
NAME = os.environ.get("WW_NAME", "DeployVera")
TZ = os.environ.get("WW_TZ", "Asia/Kolkata")
LAT = float(os.environ.get("WW_LAT", "25.3000"))
LON = float(os.environ.get("WW_LON", "91.7000"))
PUSH_URL = os.environ.get("WW_PUSH_URL", "https://weather.2088x.com/weather")
INTERVAL = int(os.environ.get("WW_INTERVAL", "300"))
UA = os.environ.get("WW_UA", "DeployVeraWeather/1.0 (+https://weather.2088x.com)")
HTTP_TIMEOUT = 20

WMO = {
    0: "晴", 1: "少云", 2: "多云", 3: "阴",
    45: "雾", 48: "冻雾",
    51: "小毛雨", 53: "毛雨", 55: "大毛雨",
    56: "冻毛雨", 57: "强冻毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "米雪",
    80: "阵雨", 81: "强阵雨", 82: "暴阵雨",
    85: "阵雪", 86: "强阵雪",
    95: "雷暴", 96: "雷暴伴小冰雹", 99: "雷暴伴大冰雹",
}

STATE = {
    "started": time.time(),
    "last_try": None,
    "last_ok": None,
    "last_source": None,
    "last_error": None,
    "pushes_ok": 0,
    "pushes_fail": 0,
    "last_push_code": None,
}


def log(msg):
    try:
        print("[%s] %s" % (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), msg), flush=True)
    except Exception:  # noqa: BLE001
        pass


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fmt_err(e):
    if isinstance(e, urllib.error.HTTPError):
        return "HTTP %s %s" % (e.code, e.reason)
    if isinstance(e, urllib.error.URLError):
        return "URLError %s" % (e.reason,)
    return "%s: %s" % (type(e).__name__, e)


def http_get(url, timeout=HTTP_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def from_open_meteo():
    u = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
         "&current=temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,precipitation"
         "&timezone=%s&wind_speed_unit=kmh") % (LAT, LON, TZ.replace("/", "%2F"))
    j = json.loads(http_get(u))
    c = j["current"]
    code = int(c.get("weather_code", -1))
    return {
        "temp": round(float(c["temperature_2m"]), 1),
        "desc": WMO.get(code, "未知(%d)" % code),
        "code": code,
        "humidity": int(c.get("relative_humidity_2m", 0)),
        "wind": round(float(c.get("wind_speed_10m", 0)), 1),
        "rain": round(float(c.get("precipitation", 0) or 0), 1),
        "source": "Open-Meteo",
    }


def from_wttr():
    u = "https://wttr.in/%s?format=j1" % CITY.replace(" ", "%20")
    j = json.loads(http_get(u))
    cur = j["current_condition"][0]
    return {
        "temp": round(float(cur["temp_C"]), 1),
        "desc": (cur["lang_zh"][0]["value"] if cur.get("lang_zh") else cur["weatherDesc"][0]["value"]),
        "code": int(cur.get("weatherCode", -1)),
        "humidity": int(cur.get("humidity", 0)),
        "wind": round(float(cur.get("windspeedKmph", 0)), 1),
        "rain": round(float(cur.get("precipMM", 0) or 0), 1),
        "source": "wttr.in",
    }


def from_open_meteo_hourly():
    u = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
         "&hourly=temperature_2m,weather_code,relative_humidity_2m&forecast_days=1&timezone=UTC") % (LAT, LON)
    j = json.loads(http_get(u))
    h = j["hourly"]
    i = len(h["time"]) - 1
    code = int(h["weather_code"][i])
    return {
        "temp": round(float(h["temperature_2m"][i]), 1),
        "desc": WMO.get(code, "未知(%d)" % code),
        "code": code,
        "humidity": int(h["relative_humidity_2m"][i]),
        "wind": None,
        "rain": None,
        "source": "Open-Meteo(hourly)",
    }


def collect():
    errors = []
    for fn in (from_open_meteo, from_wttr, from_open_meteo_hourly):
        try:
            got = fn()
            log("collect ok via %s: %s" % (got["source"], json.dumps(got, ensure_ascii=False)))
            return got
        except Exception as e:  # noqa: BLE001
            errors.append("%s: %s" % (fn.__name__, fmt_err(e)))
            log("collect fail %s: %s" % (fn.__name__, fmt_err(e)))
    log("all sources failed: %s" % "; ".join(errors))
    STATE["last_error"] = "; ".join(errors)
    return None


def push(rec):
    body = dict(rec)
    body.update({
        "platform": PLATFORM,
        "city": CITY,
        "flag": FLAG,
        "name": NAME,
        "ts": rec.get("ts") or now_iso(),
    })
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        PUSH_URL, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            txt = r.read().decode("utf-8", "replace")
            STATE["last_push_code"] = r.status
            STATE["pushes_ok"] += 1
            STATE["last_ok"] = now_iso()
            log("push %s HTTP %d %s" % (PLATFORM, r.status, txt[:200]))
            return r.status == 200
    except Exception as e:  # noqa: BLE001
        STATE["pushes_fail"] += 1
        STATE["last_push_code"] = getattr(e, "code", None)
        STATE["last_error"] = "push: " + fmt_err(e)
        log("push %s fail: %s" % (PLATFORM, fmt_err(e)))
        return False


class Health(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/health", "/", "/healthz"):
            payload = json.dumps({
                "ok": True,
                "platform": PLATFORM,
                "city": CITY,
                "name": NAME,
                "up": int(time.time() - STATE["started"]),
                "last_try": STATE["last_try"],
                "last_ok": STATE["last_ok"],
                "last_source": STATE["last_source"],
                "last_push_code": STATE["last_push_code"],
                "pushes_ok": STATE["pushes_ok"],
                "pushes_fail": STATE["pushes_fail"],
                "last_error": STATE["last_error"],
            }, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *_a):
        pass


def serve():
    port = int(os.environ.get("SERVER_PORT") or os.environ.get("PORT") or 3000)
    srv = ThreadingHTTPServer(("0.0.0.0", port), Health)
    log("health server on 0.0.0.0:%d" % port)
    srv.serve_forever()


def main():
    log("start platform=%s city=%s lat=%s lon=%s tz=%s interval=%ds push=%s"
        % (PLATFORM, CITY, LAT, LON, TZ, INTERVAL, PUSH_URL))
    threading.Thread(target=serve, daemon=True).start()
    last_good = None
    while True:
        STATE["last_try"] = now_iso()
        try:
            rec = collect()
            if rec:
                rec["ts"] = now_iso()
                last_good = dict(rec)
                STATE["last_source"] = rec["source"]
                push(rec)
            elif last_good:
                # keep the original ts: heartbeat refreshes, weather time stays honest
                log("no data; re-push last good ts=%s for heartbeat" % last_good.get("ts"))
                push(last_good)
            else:
                push({"temp": None, "desc": None, "code": None, "humidity": None,
                      "wind": None, "rain": None, "source": "collector(no-data)"})
        except Exception as e:  # noqa: BLE001
            STATE["last_error"] = "loop: " + fmt_err(e)
            log("loop error: %s" % fmt_err(e))
        time.sleep(INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
