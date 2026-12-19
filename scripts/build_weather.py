"""
몽글몽글 배경화면 펫 RPG — 지역 날씨 (기상청 단기예보 getVilageFcst)

REGIONS 의 도시마다 시간별 하늘(SKY)·강수형태(PTY)·기온(TMP)을 받아 data/weather.json 으로 만든다.
앱은 이 파일을 3시간마다 받아 "지금 시각" 칸을 읽어 비·눈·흐림을 그린다.

- 좌표→격자 변환, 발표 시각, 호출·재시도·키 마스킹은 MotoGacha(motogacha-courses) 스크립트와 같다.
- 어떤 지역을 못 받으면 이전 파일의 그 지역 데이터를 그대로 둔다(아직 유효할 수 있으니).
- 전체 실패(키 오류 등)면 기존 파일을 그대로 두고 종료코드 1.
- 키는 환경변수 KMA_SERVICE_KEY(공공데이터포털 Decoding 키). 표준 라이브러리만 사용.
- ⚠️ REGIONS 의 id 는 앱(WeatherStore.REGIONS)과 같아야 한다.
"""
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "weather.json"

KST = timezone(timedelta(hours=9))
API_URL = "http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
ISSUE_HOURS = (2, 5, 8, 11, 14, 17, 20, 23)  # 매 3시간 발표
SLEEP_BETWEEN = 0.2
MAX_TRIES = 3  # 실패 시 재시도 포함 최대 시도 횟수
TIMEOUT = 20
SOURCE = "기상청 단기예보"

# 인증 키 자체 오류 — 재시도·이전 발표 시각 시도 없이 바로 중단
AUTH_ERROR_CODES = {"20", "21", "30", "31", "32", "33"}
AUTH_ERROR_MARKERS = (
    "SERVICE_KEY",
    "ACCESS_DENIED",
    "DEADLINE",
    "UNREGISTERED_IP",
    "UNSIGNED_CALL",
)

SKY_LABEL = {"1": "맑음", "2": "구름많음", "3": "구름많음", "4": "흐림"}
SKY_RANK = {"맑음": 0, "구름많음": 1, "흐림": 2}
PTY_LABEL = {
    "1": "비",
    "2": "비/눈",
    "3": "눈",
    "4": "소나기",
    "5": "빗방울",
    "6": "빗방울눈날림",
    "7": "눈날림",
}
PTY_RANK = {
    "소나기": 1,
    "빗방울": 1,
    "비": 2,
    "빗방울눈날림": 2,
    "눈날림": 2,
    "비/눈": 3,
    "눈": 3,
}

SERVICE_KEY = os.environ.get("KMA_SERVICE_KEY", "").strip()

# 실행 중 채워지는 카운터
call_count = 0
_last_call_at = 0.0


class AuthError(Exception):
    """인증 키 자체 오류(resultCode/resultMsg)."""

    def __init__(self, code: str, msg: str):
        super().__init__(f"resultCode={code}, resultMsg={msg}")
        self.code = code
        self.msg = msg


class FetchError(Exception):
    """일시적 호출 실패(네트워크, HTTP 5xx 등)."""


def log(msg: str) -> None:
    print(msg, flush=True)


def mask(text: object) -> str:
    """로그에 키가 새지 않도록 마스킹."""
    s = str(text)
    if SERVICE_KEY:
        s = s.replace(SERVICE_KEY, "***")
        s = s.replace(urllib.parse.quote(SERVICE_KEY, safe=""), "***")
    s = re.sub(r"(serviceKey=)[^&\s'\"<>]+", r"\1***", s)
    return s


# ---------------- 좌표 → 격자 (기상청 LCC DFS) ----------------

def latlon_to_grid(lat: float, lon: float) -> tuple[int, int]:
    """기상청 단기예보 격자 좌표(nx, ny). 서울시청 (37.5665, 126.9780) → (60, 127)."""
    RE = 6371.00877
    GRID = 5.0
    SLAT1 = 30.0
    SLAT2 = 60.0
    OLON = 126.0
    OLAT = 38.0
    XO = 43
    YO = 136
    DEGRAD = math.pi / 180.0

    re_grid = RE / GRID
    slat1 = SLAT1 * DEGRAD
    slat2 = SLAT2 * DEGRAD
    olon = OLON * DEGRAD
    olat = OLAT * DEGRAD

    sn = math.tan(math.pi * 0.25 + slat2 * 0.5) / math.tan(math.pi * 0.25 + slat1 * 0.5)
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / math.log(sn)
    sf = math.tan(math.pi * 0.25 + slat1 * 0.5)
    sf = math.pow(sf, sn) * math.cos(slat1) / sn
    ro = math.tan(math.pi * 0.25 + olat * 0.5)
    ro = re_grid * sf / math.pow(ro, sn)

    ra = math.tan(math.pi * 0.25 + lat * DEGRAD * 0.5)
    ra = re_grid * sf / math.pow(ra, sn)
    theta = lon * DEGRAD - olon
    if theta > math.pi:
        theta -= 2.0 * math.pi
    if theta < -math.pi:
        theta += 2.0 * math.pi
    theta *= sn

    x = math.floor(ra * math.sin(theta) + XO + 0.5)
    y = math.floor(ro - ra * math.cos(theta) + YO + 0.5)
    return int(x), int(y)


# ---------------- 발표 시각 ----------------

def base_times(now: datetime) -> tuple[datetime, datetime]:
    """
    (가장 최근 발표 시각, 그 이전 발표 시각) — KST.
    '지금보다 10분 이상 지난' 발표 시각 중 가장 최근 것.
    예: 00:05 → 전날 2300, 02:10 → 당일 0200.
    """
    now = now.astimezone(KST)
    cutoff = now - timedelta(minutes=10)
    candidates = []
    for shift in (0, -1, -2):
        d = (cutoff + timedelta(days=shift)).date()
        for h in ISSUE_HOURS:
            candidates.append(datetime(d.year, d.month, d.day, h, 0, tzinfo=KST))
    eligible = [c for c in candidates if c <= cutoff]
    latest = max(eligible)
    return latest, latest - timedelta(hours=3)


# ---------------- API 호출 ----------------

def _parse_response(raw: str) -> tuple[str, str, list[dict]]:
    """(resultCode, resultMsg, items). JSON·XML 오류 응답 모두 처리."""
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        data = None
    if isinstance(data, dict) and "response" in data:
        resp = data.get("response") or {}
        header = resp.get("header") or {}
        code = str(header.get("resultCode", "")).strip()
        msg = str(header.get("resultMsg", "")).strip()
        body = resp.get("body") or {}
        items = (body.get("items") or {}).get("item") or []
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            items = []
        return code, msg, items

    code = ""
    msg = ""
    m = re.search(r"<returnReasonCode>\s*([^<]+?)\s*</returnReasonCode>", raw)
    if m:
        code = m.group(1).strip()
    m = re.search(r"<returnAuthMsg>\s*([^<]+?)\s*</returnAuthMsg>", raw)
    if m:
        msg = m.group(1).strip()
    if not msg:
        m = re.search(r"<resultMsg>\s*([^<]+?)\s*</resultMsg>", raw)
        if m:
            msg = m.group(1).strip()
    if not code:
        m = re.search(r"<resultCode>\s*([^<]+?)\s*</resultCode>", raw)
        if m:
            code = m.group(1).strip()
    return code, msg, []


def _is_auth_error(code: str, msg: str) -> bool:
    if code in AUTH_ERROR_CODES:
        return True
    up = (msg or "").upper()
    return any(marker in up for marker in AUTH_ERROR_MARKERS)


def _call_api(nx: int, ny: int, base: datetime) -> tuple[str, str, list[dict]]:
    global call_count, _last_call_at
    if call_count > 0:
        wait = SLEEP_BETWEEN - (time.monotonic() - _last_call_at)
        if wait > 0:
            time.sleep(wait)
    params = {
        "serviceKey": SERVICE_KEY,
        "dataType": "JSON",
        "pageNo": "1",
        "numOfRows": "1500",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base.strftime("%H%M"),
        "nx": str(nx),
        "ny": str(ny),
    }
    url = API_URL + "?" + urllib.parse.urlencode(params, safe="")
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    call_count += 1
    _last_call_at = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        code, msg, _ = _parse_response(body)
        if _is_auth_error(code, msg) or e.code in (401, 403):
            if _is_auth_error(code, msg) or not code:
                raise AuthError(code or str(e.code), msg or f"HTTP {e.code}")
        raise FetchError(f"HTTP {e.code} (resultCode={code}, resultMsg={msg})")
    except Exception as e:  # noqa: BLE001
        # URL 이 들어갈 수 있는 예외 메시지는 마스킹해서 남긴다
        raise FetchError(f"{type(e).__name__}: {mask(e)}")
    code, msg, items = _parse_response(raw)
    return code, msg, items


def fetch_grid(nx: int, ny: int, bases: tuple[datetime, datetime]) -> tuple[list[dict] | None, datetime | None]:
    """
    한 격자의 예보를 받는다. 최신 발표 시각 → (데이터 없음/오류) 이전 발표 시각 한 번 더.
    일시 오류는 최대 3회 시도. 인증 키 오류면 AuthError 를 그대로 올린다.
    """
    latest, prev = bases
    for base in (latest, prev):
        transient = 0
        while transient < MAX_TRIES:
            try:
                code, msg, items = _call_api(nx, ny, base)
            except AuthError:
                raise
            except FetchError as e:
                transient += 1
                log(f"  ! 격자 ({nx},{ny}) {base:%Y%m%d %H%M} 호출 실패 {transient}/{MAX_TRIES}: {mask(e)}")
                continue
            if code == "00" and items:
                return items, base
            if _is_auth_error(code, msg):
                raise AuthError(code, msg)
            # NO_DATA(03)·빈 결과 등 → 이전 발표 시각으로 한 번 더
            log(
                f"  · 격자 ({nx},{ny}) {base:%Y%m%d %H%M} 예보 없음/오류 "
                f"(resultCode={code}, resultMsg={msg}) — 이전 발표 시각으로 재시도"
            )
            break
        else:
            # 일시 오류 3회 시도 모두 실패
            return None, None
    return None, None



# ---------------- 지역 (앱 WeatherStore.REGIONS 와 같은 순서·id) ----------------
REGIONS = [
    ("seoul", "서울", 37.5665, 126.9780),
    ("incheon", "인천", 37.4563, 126.7052),
    ("suwon", "수원", 37.2636, 127.0286),
    ("chuncheon", "춘천", 37.8813, 127.7298),
    ("wonju", "원주", 37.3422, 127.9202),
    ("gangneung", "강릉", 37.7519, 128.8761),
    ("cheongju", "청주", 36.6424, 127.4890),
    ("cheonan", "천안", 36.8151, 127.1139),
    ("daejeon", "대전", 36.3504, 127.3845),
    ("sejong", "세종", 36.4800, 127.2890),
    ("jeonju", "전주", 35.8242, 127.1480),
    ("gwangju", "광주", 35.1595, 126.8526),
    ("mokpo", "목포", 34.8118, 126.3922),
    ("yeosu", "여수", 34.7604, 127.6622),
    ("daegu", "대구", 35.8714, 128.6014),
    ("andong", "안동", 36.5684, 128.7294),
    ("pohang", "포항", 36.0190, 129.3435),
    ("ulsan", "울산", 35.5384, 129.3114),
    ("busan", "부산", 35.1796, 129.0756),
    ("changwon", "창원", 35.2280, 128.6811),
    ("jinju", "진주", 35.1800, 128.1076),
    ("jeju", "제주", 33.4996, 126.5312),
    ("seogwipo", "서귀포", 33.2541, 126.5600),
]
MAX_HOURS = 72


def hourly(items: list[dict]) -> dict | None:
    """시간별 SKY/PTY/TMP → {"t0": "yyyyMMddHH", "sky": "1134..", "pty": "0001..", "tmp": [..]}"""
    by: dict[str, dict[str, str]] = {}
    for it in items:
        cat = it.get("category")
        if cat not in ("SKY", "PTY", "TMP"):
            continue
        key = f"{str(it.get('fcstDate', '')).strip()}{str(it.get('fcstTime', '')).strip()[:2]}"
        if len(key) != 10:
            continue
        by.setdefault(key, {})[cat] = str(it.get("fcstValue", "")).strip()
    keys = sorted(k for k, v in by.items() if "SKY" in v and "PTY" in v)
    if not keys:
        return None
    t0 = datetime.strptime(keys[0], "%Y%m%d%H")
    sky, pty, tmp = [], [], []
    for i in range(MAX_HOURS):
        k = (t0 + timedelta(hours=i)).strftime("%Y%m%d%H")
        v = by.get(k)
        if not v or "SKY" not in v or "PTY" not in v:
            break  # 빈 칸이 생기면 거기까지만
        sky.append(v["SKY"][:1] if v["SKY"][:1] in "1234" else "1")
        pty.append(v["PTY"][:1] if v["PTY"][:1] in "01234567" else "0")
        n = _num(v.get("TMP"))
        tmp.append(int(round(n)) if n is not None else None)
    return {"t0": keys[0], "sky": "".join(sky), "pty": "".join(pty), "tmp": tmp}


def _num(v: object) -> float | None:
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def main() -> int:
    if not SERVICE_KEY:
        log("오류: 환경변수 KMA_SERVICE_KEY 가 비어 있습니다.")
        return 1
    now = datetime.now(KST)
    bases = base_times(now)
    log(f"발표 시각: 최신 {bases[0]:%Y%m%d %H%M} / 이전 {bases[1]:%Y%m%d %H%M}")

    old_regions: dict = {}
    if OUT.exists():
        try:
            old_regions = json.loads(OUT.read_text(encoding="utf-8")).get("regions") or {}
        except Exception:  # noqa: BLE001
            old_regions = {}

    regions: dict[str, dict] = {}
    got, kept, used = 0, 0, []
    grid_cache: dict[tuple[int, int], dict | None] = {}
    try:
        for rid, name, lat, lon in REGIONS:
            g = latlon_to_grid(lat, lon)
            if g not in grid_cache:
                items, base = fetch_grid(g[0], g[1], bases)
                grid_cache[g] = hourly(items) if items else None
                if base is not None:
                    used.append(base)
            h = grid_cache[g]
            if h:
                regions[rid] = h
                got += 1
                log(f"  · {name} 격자{g}: {h['t0']}부터 {len(h['sky'])}시간")
            elif rid in old_regions:
                regions[rid] = old_regions[rid]
                kept += 1
                log(f"  ! {name} 받기 실패 — 이전 데이터 유지")
            else:
                log(f"  ! {name} 받기 실패")
    except AuthError as e:
        log(f"인증 키 오류로 중단: resultCode={e.code}, resultMsg={e.msg}")
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"오류: {type(e).__name__}: {mask(e)}")
        return 1

    log(f"지역 {len(REGIONS)}곳 · 새로 받음 {got} · 이전 유지 {kept} · 호출 {call_count}번")
    if got == 0:
        log("오류: 새로 받은 지역이 없습니다. 기존 data/weather.json 을 유지합니다.")
        return 1

    base = max(used) if used else bases[0]
    payload = {
        "generatedAt": now.isoformat(timespec="seconds"),
        "base": f"{base:%Y%m%d %H%M}",
        "source": SOURCE,
        "regions": regions,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    log(f"저장: data/weather.json (base {payload['base']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
