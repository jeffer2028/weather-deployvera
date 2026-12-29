# weather-deployvera

DeployVera weather station for the weather-push dashboard (https://weather.2088x.com).

Pure stdlib Python, no pip dependencies. One 5-minute loop:

1. Open-Meteo `current` -> fallback wttr.in -> fallback Open-Meteo `hourly`
2. `POST https://weather.2088x.com/weather` with `platform=deployvera`
3. On total failure the last good reading is re-pushed with its original `ts`
   so the heartbeat stays alive without faking a fresh observation.

`GET /health` on `$PORT` (default 3000) returns the loop state, so the
weather-push worker can probe this node as type `http`.

## Env (defaults baked in for DeployVera)

| var | default |
|---|---|
| `WW_PLATFORM` | `deployvera` |
| `WW_CITY` | `乞拉朋齐` |
| `WW_FLAG` | `🇮🇳` |
| `WW_NAME` | `DeployVera` |
| `WW_TZ` | `Asia/Kolkata` |
| `WW_LAT` / `WW_LON` | `25.3000` / `91.7000` |
| `WW_INTERVAL` | `300` |
| `WW_PUSH_URL` | `https://weather.2088x.com/weather` |
| `WW_UA` | `DeployVeraWeather/1.0 (+https://weather.2088x.com)` |

## Build

Dockerfile: `python:3.12-slim`, `COPY app.py`, `CMD ["python","-u","app.py"]`.
