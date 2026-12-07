"""BikeCast 실시간 잔여 대수 예측 Lambda 핸들러 (bikecast-predict-api).

동작 요약:
  1) API Gateway(REST v1 / HTTP v2) 또는 Lambda 콘솔 직접 호출 이벤트를 파싱한다.
  2) S3의 processed/<ver>/station_profiles.json을 로드(웜 컨테이너 메모리 캐시)하여
     성북구 81개 대상 대여소 여부를 검증한다 (미등록 대여소는 404 STATION_NOT_FOUND).
  3) 현재 주차 대수(parked_now)를 options 입력값 -> 서울시 실시간 따릉이 API(Secrets Manager)
     -> 대여소 요일·시간대 평균 순으로 확보하고, 기상 조건(temp, rain, wind, humidity)은
     options 입력값 -> 기상청 단기예보 API(초단기실황/단기예보, 성북구 격자 61,127) -> 기본값 순으로 확보한다.
  4) meta.json 순서와 동일한 24개 피처 CSV로 SageMaker 멀티 모델 엔드포인트(bikecast-endpoint)의
     h1, h2, h3 타겟 모델을 호출한다.
  5) 요청·결과(정상 및 4xx/5xx 오류 포함)를 DynamoDB(bikecast-requests)와 CloudWatch 구조화 로그에 남긴다.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-northeast-2"
BUCKET_NAME = os.environ.get("BUCKET_NAME", "")
DATASET_VERSION = os.environ.get("DATASET_VERSION", "v1")
MODEL_STAMP = os.environ.get("MODEL_STAMP", "v1-20261128-1455")
ENDPOINT_NAME = os.environ.get("ENDPOINT_NAME", "bikecast-endpoint")
REQUESTS_TABLE = os.environ.get("REQUESTS_TABLE", "bikecast-requests")
SEOUL_SECRET_ID = os.environ.get("SEOUL_SECRET_ID", "bikecast/seoul-api-key")
KMA_SECRET_ID = os.environ.get("KMA_SECRET_ID", "bikecast/kma-api-key")
KMA_NX = int(os.environ.get("KMA_NX", "61"))
KMA_NY = int(os.environ.get("KMA_NY", "127"))
LOCAL_PROFILES_PATH = os.environ.get("LOCAL_PROFILES_PATH", "")

DEFAULT_WEATHER = {"temp": 10.0, "rain": 0.0, "wind": 2.0, "humidity": 60.0}

KST = timezone(timedelta(hours=9))
CORS_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}

# 2025~2026 대한민국 공휴일(대체공휴일 포함)
KR_HOLIDAYS = {
    "2025-01-01", "2025-01-27", "2025-01-28", "2025-01-29", "2025-01-30",
    "2025-03-01", "2025-03-03", "2025-05-05", "2025-05-06", "2025-06-03",
    "2025-06-06", "2025-08-15", "2025-10-03", "2025-10-05", "2025-10-06",
    "2025-10-07", "2025-10-08", "2025-10-09", "2025-12-25",
    "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18", "2026-03-01",
    "2026-03-02", "2026-05-05", "2026-05-24", "2026-05-25", "2026-06-03",
    "2026-06-06", "2026-08-15", "2026-08-17", "2026-09-24", "2026-09-25",
    "2026-09-26", "2026-10-03", "2026-10-05", "2026-10-09", "2026-12-25",
}

_BOTO_CFG = Config(
    retries={"total_max_attempts": 2, "mode": "standard"},
    connect_timeout=3,
    read_timeout=10,
)

# 웜 컨테이너 재사용을 위한 모듈 캐시
_CLIENTS: dict = {}
_PROFILES_CACHE: dict | None = None
_SECRET_CACHE: dict = {"key": None, "loaded_at": 0.0}
_KMA_KEY_CACHE: dict = {"key": None, "loaded_at": 0.0}
_SEOUL_CACHE: dict = {"stations": {}, "fetched_at": 0.0}
_KMA_FCST_CACHE: dict = {}
SEOUL_CACHE_TTL_SEC = 60.0
SECRET_CACHE_TTL_SEC = 300.0
KMA_CACHE_TTL_SEC = 600.0


class ApiError(Exception):
    def __init__(self, http_status: int, code: str, message: str):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message


def _get_s3():
    if "s3" not in _CLIENTS:
        _CLIENTS["s3"] = boto3.client("s3", region_name=REGION, config=_BOTO_CFG)
    return _CLIENTS["s3"]


def _get_sm_runtime():
    if "sagemaker-runtime" not in _CLIENTS:
        _CLIENTS["sagemaker-runtime"] = boto3.client(
            "sagemaker-runtime", region_name=REGION, config=_BOTO_CFG
        )
    return _CLIENTS["sagemaker-runtime"]


def _get_secrets():
    if "secretsmanager" not in _CLIENTS:
        _CLIENTS["secretsmanager"] = boto3.client(
            "secretsmanager", region_name=REGION, config=_BOTO_CFG
        )
    return _CLIENTS["secretsmanager"]


def _get_requests_table():
    if "requests_table" not in _CLIENTS:
        ddb = boto3.resource("dynamodb", region_name=REGION, config=_BOTO_CFG)
        _CLIENTS["requests_table"] = ddb.Table(REQUESTS_TABLE)
    return _CLIENTS["requests_table"]


def load_station_profiles() -> dict:
    global _PROFILES_CACHE
    if _PROFILES_CACHE is not None:
        return _PROFILES_CACHE

    local_path = LOCAL_PROFILES_PATH or os.environ.get("LOCAL_PROFILES_PATH", "")
    if local_path and Path(local_path).exists():
        with open(local_path, encoding="utf-8") as f:
            _PROFILES_CACHE = json.load(f)
        return _PROFILES_CACHE

    bucket = os.environ.get("BUCKET_NAME", BUCKET_NAME)
    ver = os.environ.get("DATASET_VERSION", DATASET_VERSION)
    if not bucket:
        raise ApiError(500, "CONFIG_ERROR", "환경 변수 BUCKET_NAME이 설정되지 않았습니다.")

    key = f"processed/{ver}/station_profiles.json"
    s3 = _get_s3()
    try:
        with s3.get_object(Bucket=bucket, Key=key)["Body"] as body:
            _PROFILES_CACHE = json.loads(body.read().decode("utf-8"))
        return _PROFILES_CACHE
    except ClientError as exc:
        raise ApiError(500, "PROFILE_LOAD_ERROR", f"대여소 프로파일을 불러오지 못했습니다: {key}") from exc


def _get_seoul_api_key() -> str | None:
    now = time.time()
    if _SECRET_CACHE["key"] and (now - _SECRET_CACHE["loaded_at"]) < SECRET_CACHE_TTL_SEC:
        return _SECRET_CACHE["key"]

    secret_id = os.environ.get("SEOUL_SECRET_ID", SEOUL_SECRET_ID)
    if not secret_id:
        return None

    sm = _get_secrets()
    try:
        resp = sm.get_secret_value(SecretId=secret_id)
    except sm.exceptions.ResourceNotFoundException:
        return None
    except ClientError:
        return None

    raw = (resp.get("SecretString") or "").strip()
    if not raw:
        return None

    key = raw
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                key = (
                    parsed.get("seoul_api_key")
                    or parsed.get("api_key")
                    or parsed.get("SEOUL_API_KEY")
                    or parsed.get("key")
                    or (next(iter(parsed.values())) if len(parsed) == 1 else "")
                )
        except ValueError:
            key = raw

    key = str(key).strip()
    if key:
        _SECRET_CACHE["key"] = key
        _SECRET_CACHE["loaded_at"] = now
    return key or None


def fetch_seoul_realtime(station_id: str) -> tuple[float | None, str]:
    """서울시 실시간 따릉이 API에서 현재 주차 대수와 대여소 이름을 조회한다."""
    now = time.time()
    if _SEOUL_CACHE["stations"] and (now - _SEOUL_CACHE["fetched_at"]) < SEOUL_CACHE_TTL_SEC:
        hit = _SEOUL_CACHE["stations"].get(station_id)
        if hit:
            return hit["parked_now"], hit["station_name"]
        return None, ""

    api_key = _get_seoul_api_key()
    if not api_key:
        return None, ""

    merged = {}
    for start, end in ((1, 1000), (1001, 2000), (2001, 3000)):
        url = f"http://openapi.seoul.go.kr:8088/{api_key}/json/bikeList/{start}/{end}/"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            break

        rows = payload.get("rentBikeStatus", {}).get("row") or []
        if not rows:
            break
        for row in rows:
            raw_name = str(row.get("stationName") or "").strip()
            if "." not in raw_name:
                continue
            num_part, name_part = raw_name.split(".", 1)
            num_part = num_part.strip()
            if not num_part.isdigit():
                continue
            sid = f"{int(num_part):05d}"
            try:
                cnt = float(row.get("parkingBikeTotCnt", 0))
            except (TypeError, ValueError):
                continue
            merged[sid] = {"parked_now": cnt, "station_name": name_part.strip()}
        if len(rows) < 1000:
            break

    if merged:
        _SEOUL_CACHE["stations"] = merged
        _SEOUL_CACHE["fetched_at"] = now
        hit = merged.get(station_id)
        if hit:
            return hit["parked_now"], hit["station_name"]
    return None, ""


def _encode_kma_service_key(raw_key: str) -> str:
    """공공데이터포털 일반 인증키(Encoding/Decoding 형태 모두)를 단일 URL 인코딩 문자열로 정규화한다."""
    k = raw_key.strip()
    if "%" in k:
        k = urllib.parse.unquote(k)
    return urllib.parse.quote(k, safe="")


def _get_kma_api_key() -> str | None:
    """기상청 단기예보 API 인증키를 환경변수 -> bikecast/kma-api-key -> bikecast/seoul-api-key(JSON) 순으로 조회한다."""
    env_key = (os.environ.get("KMA_API_KEY") or "").strip()
    if env_key:
        return env_key

    now = time.time()
    if _KMA_KEY_CACHE["key"] and (now - _KMA_KEY_CACHE["loaded_at"]) < SECRET_CACHE_TTL_SEC:
        return _KMA_KEY_CACHE["key"]

    sm = _get_secrets()
    kma_secret_id = os.environ.get("KMA_SECRET_ID", KMA_SECRET_ID)
    seoul_secret_id = os.environ.get("SEOUL_SECRET_ID", SEOUL_SECRET_ID)

    # 1) 전용 시크릿(bikecast/kma-api-key) 조회 시도
    if kma_secret_id:
        try:
            resp = sm.get_secret_value(SecretId=kma_secret_id)
            raw = (resp.get("SecretString") or "").strip()
            if raw:
                key = raw
                if raw.startswith("{"):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        key = (
                            parsed.get("kma_api_key")
                            or parsed.get("kma-api-key")
                            or parsed.get("KMA_API_KEY")
                            or parsed.get("kma_key")
                            or parsed.get("serviceKey")
                            or parsed.get("api_key")
                            or parsed.get("key")
                            or (next(iter(parsed.values())) if len(parsed) == 1 else "")
                        )
                key = str(key).strip()
                if key:
                    _KMA_KEY_CACHE["key"] = key
                    _KMA_KEY_CACHE["loaded_at"] = now
                    return key
        except Exception:
            pass

    # 2) 기존 시크릿(bikecast/seoul-api-key) 내 JSON 필드(kma_api_key) 폴백 조회
    if seoul_secret_id:
        try:
            resp = sm.get_secret_value(SecretId=seoul_secret_id)
            raw = (resp.get("SecretString") or "").strip()
            if raw.startswith("{"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    key = str(
                        parsed.get("kma_api_key")
                        or parsed.get("kma-api-key")
                        or parsed.get("KMA_API_KEY")
                        or parsed.get("kma_key")
                        or parsed.get("serviceKey")
                        or ""
                    ).strip()
                    if key:
                        _KMA_KEY_CACHE["key"] = key
                        _KMA_KEY_CACHE["loaded_at"] = now
                        return key
        except Exception:
            pass

    return None


def parse_kma_precip(raw_val) -> float:
    """기상청 강수량 문자열('강수없음', '1.0mm 미만', '30.0~50.0mm', '50.0mm 이상', '3.5mm')을 mm 실수로 변환한다."""
    if raw_val is None:
        return 0.0
    s = str(raw_val).strip()
    if not s or s in ("강수없음", "없음", "0", "0.0", "-"):
        return 0.0
    if "미만" in s:
        return 0.5
    if "~" in s:
        nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", s)]
        if len(nums) >= 2:
            return round(max(0.0, (nums[0] + nums[1]) / 2.0), 2)
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", s)]
    if not nums:
        return 0.0
    val = nums[0]
    if val <= -900 or val >= 900:
        return 0.0
    return round(max(0.0, val), 2)


def _kma_ultra_ncst_base(now_dt: datetime) -> tuple[str, str]:
    """초단기실황 API 제공 시각(매시 정각 + 약 10분)을 고려해 15분 여유를 둔 base_date, base_time을 계산한다."""
    ref = now_dt.astimezone(KST) - timedelta(minutes=15)
    return ref.strftime("%Y%m%d"), f"{ref.hour:02d}00"


def _kma_vilage_fcst_base(now_dt: datetime) -> tuple[str, str]:
    """단기예보 API 발표 시각(02,05,08,11,14,17,20,23시 + 약 10분)을 고려해 최신 base_date, base_time을 계산한다."""
    ref = now_dt.astimezone(KST) - timedelta(minutes=15)
    slots = (23, 20, 17, 14, 11, 8, 5, 2)
    for hr in slots:
        if ref.hour >= hr:
            return ref.strftime("%Y%m%d"), f"{hr:02d}00"
    prev_day = ref - timedelta(days=1)
    return prev_day.strftime("%Y%m%d"), "2300"


def _call_kma_api(op_name: str, base_date: str, base_time: str, num_rows: int, nx: int, ny: int) -> list[dict]:
    """기상청 단기예보 2.0 REST 엔드포인트를 호출하고 item 배열을 반환한다 (10분 메모리 캐시)."""
    cache_key = (op_name, base_date, base_time, nx, ny)
    now_ts = time.time()
    cached = _KMA_FCST_CACHE.get(cache_key)
    if cached and (now_ts - cached["fetched_at"]) < KMA_CACHE_TTL_SEC:
        return cached["items"]

    api_key = _get_kma_api_key()
    if not api_key:
        return []

    enc_key = _encode_kma_service_key(api_key)
    qs = (
        f"serviceKey={enc_key}&pageNo=1&numOfRows={num_rows}&dataType=JSON"
        f"&base_date={base_date}&base_time={base_time}&nx={nx}&ny={ny}"
    )

    payload = None
    for scheme in ("http", "https"):
        url = f"{scheme}://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/{op_name}?{qs}"
        try:
            req = urllib.request.Request(url, method="GET", headers={"User-Agent": "BikeCast/1.0"})
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
            if raw_text.lstrip().startswith("<"):
                break
            payload = json.loads(raw_text)
            break
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            continue

    if not isinstance(payload, dict):
        return []

    header = payload.get("response", {}).get("header", {})
    if str(header.get("resultCode")) != "00":
        return []

    raw_items = payload.get("response", {}).get("body", {}).get("items", {})
    items = raw_items.get("item") if isinstance(raw_items, dict) else []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []

    if items:
        _KMA_FCST_CACHE[cache_key] = {"items": items, "fetched_at": now_ts}
    return items


def fetch_kma_weather_for_datetime(
    req_dt: datetime,
    now_dt: datetime | None = None,
    nx: int | None = None,
    ny: int | None = None,
) -> tuple[dict | None, str]:
    """요청 시각(req_dt)에 맞춰 기상청 초단기실황 또는 단기예보 API에서 성북구 기상 4개 변수를 조회한다."""
    now_kst = (now_dt or datetime.now(KST)).astimezone(KST)
    target_kst = req_dt.astimezone(KST)
    grid_x = nx if nx is not None else int(os.environ.get("KMA_NX", str(KMA_NX)))
    grid_y = ny if ny is not None else int(os.environ.get("KMA_NY", str(KMA_NY)))

    diff_hours = (target_kst - now_kst).total_seconds() / 3600.0

    # 1) 현재 시각 부근(-1.5시간 ~ +1.0시간)은 초단기실황(실측값) 우선 조회
    if -1.5 <= diff_hours <= 1.0:
        b_date, b_time = _kma_ultra_ncst_base(now_kst)
        ncst_items = _call_kma_api("getUltraSrtNcst", b_date, b_time, num_rows=60, nx=grid_x, ny=grid_y)
        vals: dict[str, float] = {}
        for it in ncst_items:
            cat = str(it.get("category") or "")
            raw_v = it.get("obsrValue")
            try:
                if cat == "RN1":
                    vals["rain"] = parse_kma_precip(raw_v)
                elif cat in ("T1H", "WSD", "REH"):
                    fv = float(raw_v)
                    if -90.0 < fv < 900.0:
                        if cat == "T1H":
                            vals["temp"] = round(fv, 1)
                        elif cat == "WSD":
                            vals["wind"] = round(max(0.0, fv), 1)
                        elif cat == "REH":
                            vals["humidity"] = round(min(100.0, max(0.0, fv)), 1)
            except (TypeError, ValueError):
                continue
        if all(k in vals for k in ("temp", "rain", "wind", "humidity")):
            return vals, "kma_ultra_srt_ncst"

    # 2) 단기예보 조회 (-3시간 ~ +72시간 범위)
    if -3.0 <= diff_hours <= 75.0:
        b_date, b_time = _kma_vilage_fcst_base(now_kst)
        fcst_items = _call_kma_api("getVilageFcst", b_date, b_time, num_rows=1000, nx=grid_x, ny=grid_y)
        by_slot: dict[tuple[str, str], dict[str, float]] = {}
        for it in fcst_items:
            f_date = str(it.get("fcstDate") or "")
            f_time = str(it.get("fcstTime") or "")
            cat = str(it.get("category") or "")
            raw_v = it.get("fcstValue")
            if not f_date or not f_time:
                continue
            slot = by_slot.setdefault((f_date, f_time), {})
            try:
                if cat == "PCP":
                    slot["rain"] = parse_kma_precip(raw_v)
                elif cat in ("TMP", "WSD", "REH"):
                    fv = float(raw_v)
                    if -90.0 < fv < 900.0:
                        if cat == "TMP":
                            slot["temp"] = round(fv, 1)
                        elif cat == "WSD":
                            slot["wind"] = round(max(0.0, fv), 1)
                        elif cat == "REH":
                            slot["humidity"] = round(min(100.0, max(0.0, fv)), 1)
            except (TypeError, ValueError):
                continue

        exact_key = (target_kst.strftime("%Y%m%d"), f"{target_kst.hour:02d}00")
        candidate = by_slot.get(exact_key)
        if not candidate or not all(k in candidate for k in ("temp", "rain", "wind", "humidity")):
            # 가장 가까운 시각(±2시간 이내) 슬롯 탐색
            for delta_h in (-1, 1, -2, 2):
                alt_dt = target_kst + timedelta(hours=delta_h)
                alt_slot = by_slot.get((alt_dt.strftime("%Y%m%d"), f"{alt_dt.hour:02d}00"))
                if alt_slot and all(k in alt_slot for k in ("temp", "rain", "wind", "humidity")):
                    candidate = alt_slot
                    break

        if candidate and all(k in candidate for k in ("temp", "rain", "wind", "humidity")):
            return (
                {
                    "temp": candidate["temp"],
                    "rain": candidate["rain"],
                    "wind": candidate["wind"],
                    "humidity": candidate["humidity"],
                },
                "kma_vilage_fcst",
            )

    return None, ""


def _extract_method(event: dict) -> str:
    if isinstance(event, dict):
        if "httpMethod" in event:
            return str(event["httpMethod"]).upper()
        http_ctx = event.get("requestContext", {}).get("http", {})
        if "method" in http_ctx:
            return str(http_ctx["method"]).upper()
    return "POST"


def _parse_body(event: dict) -> dict:
    if not isinstance(event, dict):
        raise ApiError(400, "INVALID_REQUEST", "요청 형식이 올바르지 않습니다.")

    if "body" in event:
        raw_body = event["body"]
        if raw_body is None or raw_body == "":
            raise ApiError(400, "INVALID_REQUEST", "요청 본문(body)이 비어 있습니다.")
        if event.get("isBase64Encoded") and isinstance(raw_body, str):
            try:
                raw_body = base64.b64decode(raw_body).decode("utf-8")
            except Exception as exc:
                raise ApiError(400, "INVALID_REQUEST", "Base64 디코딩에 실패했습니다.") from exc
        if isinstance(raw_body, str):
            try:
                data = json.loads(raw_body)
            except ValueError as exc:
                raise ApiError(400, "INVALID_REQUEST", "유효한 JSON 형식이 아닙니다.") from exc
        elif isinstance(raw_body, dict):
            data = raw_body
        else:
            raise ApiError(400, "INVALID_REQUEST", "요청 본문은 JSON 객체여야 합니다.")
    else:
        data = event

    if not isinstance(data, dict):
        raise ApiError(400, "INVALID_REQUEST", "요청 본문은 JSON 객체여야 합니다.")
    return data


def _normalize_station_id(raw_station_id) -> str:
    if raw_station_id is None:
        raise ApiError(400, "INVALID_REQUEST", "station_id는 필수 입력 항목입니다.")
    s = str(raw_station_id).strip()
    if not s:
        raise ApiError(400, "INVALID_REQUEST", "station_id가 비어 있습니다.")
    if s.isdigit() and len(s) <= 5:
        return f"{int(s):05d}"
    return s


def _parse_request_datetime(raw_dt) -> datetime:
    if raw_dt is None or str(raw_dt).strip() == "":
        return datetime.now(KST).replace(microsecond=0)
    s = str(raw_dt).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ApiError(400, "INVALID_REQUEST", f"유효하지 않은 datetime 형식입니다: {raw_dt}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=KST, microsecond=0)
    return dt.astimezone(KST).replace(microsecond=0)


def _parse_number(opts: dict, key: str, default: float | None, low: float, high: float) -> float | None:
    val = opts.get(key)
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        raise ApiError(400, "INVALID_REQUEST", f"options.{key}는 숫자여야 합니다.")
    try:
        fval = float(val)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "INVALID_REQUEST", f"options.{key}는 숫자여야 합니다: {val}") from exc
    if not (low <= fval <= high):
        raise ApiError(400, "INVALID_REQUEST", f"options.{key} 허용 범위({low}~{high})를 벗어났습니다.")
    return fval


def classify_level(predicted_bikes: float, thresholds: dict) -> str:
    low_lt = float(thresholds.get("low_lt", 4.0))
    high_gte = float(thresholds.get("high_gte", 15.0))
    if predicted_bikes < low_lt:
        return "low"
    if predicted_bikes >= high_gte:
        return "high"
    return "normal"


def build_feature_row(
    horizon_k: int,
    feature_names: list[str],
    station_profile: dict,
    req_dt: datetime,
    parked_now: float,
    weather: dict,
) -> str:
    """meta.json에 정의된 24개 피처를 정확한 순서의 CSV 문자열 1행으로 조립한다."""
    p_grid = station_profile["parked_by_dow_hour"]
    r_grid = station_profile["rentals_lag1_by_dow_hour"]

    dow = req_dt.weekday()
    hour = req_dt.hour
    prof_now = float(p_grid[dow][hour])

    dt_1 = req_dt - timedelta(hours=1)
    dt_2 = req_dt - timedelta(hours=2)
    dt_3 = req_dt - timedelta(hours=3)

    prof_1 = float(p_grid[dt_1.weekday()][dt_1.hour])
    prof_2 = float(p_grid[dt_2.weekday()][dt_2.hour])
    prof_3 = float(p_grid[dt_3.weekday()][dt_3.hour])

    # 현재 주차 대수와 시간대 평균 변화 기울기를 결합하여 과거 1~3시간 추정치 산출
    parked_lag1 = max(0.0, round(parked_now - (prof_now - prof_1), 3))
    parked_lag2 = max(0.0, round(parked_now - (prof_now - prof_2), 3))
    parked_lag3 = max(0.0, round(parked_now - (prof_now - prof_3), 3))
    parked_chg_1h = round(parked_now - parked_lag1, 3)
    parked_chg_3h = round(parked_now - parked_lag3, 3)

    rentals_lag1 = float(r_grid[dow][hour])
    rentals_last3h = round(
        rentals_lag1
        + float(r_grid[dt_1.weekday()][dt_1.hour])
        + float(r_grid[dt_2.weekday()][dt_2.hour]),
        3,
    )

    tgt_dt = req_dt + timedelta(hours=horizon_k)
    parked_lastweek = float(p_grid[tgt_dt.weekday()][tgt_dt.hour])

    # 현재 재고 편차를 24시간 평균에도 완만하게 반영
    parked_mean_24h = max(
        0.0,
        round(float(station_profile["parked_mean_24h"]) + 0.25 * (parked_now - prof_now), 4),
    )

    fmap = {
        "parked_now": parked_now,
        "parked_lag1": parked_lag1,
        "parked_lag2": parked_lag2,
        "parked_lag3": parked_lag3,
        "parked_chg_1h": parked_chg_1h,
        "parked_chg_3h": parked_chg_3h,
        "rentals_lag1": rentals_lag1,
        "rentals_last3h": rentals_last3h,
        "hour": hour,
        "dow": dow,
        "is_weekend": 1 if dow >= 5 else 0,
        "is_holiday": 1 if req_dt.strftime("%Y-%m-%d") in KR_HOLIDAYS else 0,
        "temp": weather["temp"],
        "rain": weather["rain"],
        "wind": weather["wind"],
        "humidity": weather["humidity"],
        "station_mean_parked": station_profile["station_mean_parked"],
        "station_code": station_profile["station_code"],
        "rentals_24h": station_profile["rentals_24h"],
        "abs_chg_7d": station_profile["abs_chg_7d"],
        "parked_mean_24h": parked_mean_24h,
        f"parked_lastweek_h{horizon_k}": parked_lastweek,
        f"target_hour_h{horizon_k}": tgt_dt.hour,
        f"target_holiday_h{horizon_k}": 1 if tgt_dt.strftime("%Y-%m-%d") in KR_HOLIDAYS else 0,
    }
    return ",".join(str(fmap[col]) for col in feature_names)


def invoke_multi_model_endpoint(csv_rows: dict[int, str], stamp: str, endpoint_name: str) -> dict[int, float]:
    rt = _get_sm_runtime()
    deltas: dict[int, float] = {}
    for k in (1, 2, 3):
        target_model = f"bikecast-h{k}-{stamp}/output/model.tar.gz"
        try:
            resp = rt.invoke_endpoint(
                EndpointName=endpoint_name,
                ContentType="text/csv",
                TargetModel=target_model,
                Body=csv_rows[k],
            )
            with resp["Body"] as stream:
                cleaned = stream.read().decode("utf-8").replace("[", "").replace("]", "").strip()
                raw_pred = cleaned.split(",")[0].strip()
            deltas[k] = float(raw_pred)
        except ClientError as exc:
            err_code = exc.response.get("Error", {}).get("Code", "")
            msg = exc.response.get("Error", {}).get("Message", str(exc))
            if err_code in ("ValidationError", "EndpointNotFound") or "Could not find endpoint" in msg:
                raise ApiError(
                    503,
                    "ENDPOINT_UNAVAILABLE",
                    f"현재 추론 엔드포인트({endpoint_name})가 실행 중이 아닙니다.",
                ) from exc
            raise ApiError(502, "INFERENCE_ERROR", f"모델 추론 호출에 실패했습니다(h{k}): {err_code}") from exc
    return deltas


def _to_decimal(obj):
    if isinstance(obj, float):
        return Decimal(str(round(obj, 4)))
    if isinstance(obj, dict):
        return {k: _to_decimal(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_to_decimal(v) for v in obj]
    return obj


def _save_request_record(item: dict) -> None:
    if os.environ.get("SKIP_DDB_WRITE") == "1":
        return
    try:
        table = _get_requests_table()
        table.put_item(Item=_to_decimal(item))
    except ClientError as exc:
        err_code = exc.response.get("Error", {}).get("Code", "Unknown")
        print(json.dumps({"level": "WARN", "event": "ddb_write_failed", "error_code": err_code}))


def _emit_structured_log(
    now_iso: str,
    request_id: str,
    station_id: str,
    status: str,
    http_status: int,
    dataset_version: str,
    model_version: str,
    error_type: str | None,
    latency_ms: int,
) -> None:
    log_entry = {
        "timestamp": now_iso,
        "request_id": request_id,
        "route": "POST /predict",
        "station_id": station_id,
        "status": status,
        "http_status": http_status,
        "dataset_version": dataset_version,
        "model_version": model_version,
        "error_type": error_type,
        "latency_ms": latency_ms,
    }
    print(json.dumps(log_entry, ensure_ascii=False))


def _json_response(status_code: int, body_dict: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body_dict, ensure_ascii=False),
    }


def lambda_handler(event, context):
    t0 = time.perf_counter()
    method = _extract_method(event)
    if method == "OPTIONS":
        return {"statusCode": 200, "headers": CORS_HEADERS, "body": ""}

    now_dt = datetime.now(KST).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    req_id = f"req-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"

    dataset_ver = os.environ.get("DATASET_VERSION", DATASET_VERSION)
    stamp = os.environ.get("MODEL_STAMP", MODEL_STAMP)
    endpoint_name = os.environ.get("ENDPOINT_NAME", ENDPOINT_NAME)
    model_version = f"bikecast-h{{1,2,3}}-{stamp}"

    station_id = "UNKNOWN"
    req_dt_iso = now_iso
    weather_opts: dict = {}

    try:
        payload = _parse_body(event)
        station_id = _normalize_station_id(payload.get("station_id"))
        req_dt = _parse_request_datetime(payload.get("datetime"))
        req_dt_iso = req_dt.isoformat()

        raw_opts = payload.get("options") or {}
        if not isinstance(raw_opts, dict):
            raise ApiError(400, "INVALID_REQUEST", "options는 JSON 객체여야 합니다.")

        u_temp = _parse_number(raw_opts, "temp", None, -40.0, 50.0)
        u_rain = _parse_number(raw_opts, "rain", None, 0.0, 500.0)
        u_wind = _parse_number(raw_opts, "wind", None, 0.0, 60.0)
        u_humidity = _parse_number(raw_opts, "humidity", None, 0.0, 100.0)
        force_kma = bool(raw_opts.get("use_kma", False))
        override_parked = _parse_number(raw_opts, "parked_now", None, 0.0, 500.0)

        user_weather = {
            "temp": u_temp,
            "rain": u_rain,
            "wind": u_wind,
            "humidity": u_humidity,
        }
        all_user_provided = all(v is not None for v in user_weather.values())

        if all_user_provided and not force_kma:
            weather_opts = {k: float(v) for k, v in user_weather.items()}
            weather_source = "user_override"
        else:
            kma_weather, kma_source = fetch_kma_weather_for_datetime(req_dt, now_dt=now_dt)
            base_weather = kma_weather if kma_weather is not None else DEFAULT_WEATHER
            if force_kma and kma_weather is not None:
                weather_opts = dict(kma_weather)
                weather_source = kma_source
            else:
                weather_opts = {
                    k: (float(user_weather[k]) if user_weather[k] is not None else float(base_weather[k]))
                    for k in ("temp", "rain", "wind", "humidity")
                }
                any_user_provided = any(v is not None for v in user_weather.values())
                if kma_weather is not None:
                    weather_source = f"{kma_source}+user_override" if any_user_provided else kma_source
                else:
                    weather_source = "user_override" if any_user_provided else "default_fallback"

        profiles = load_station_profiles()
        stations_map = profiles.get("stations", {})
        if station_id not in stations_map:
            raise ApiError(404, "STATION_NOT_FOUND", f"성북구 대상 대여소가 아닙니다: {station_id}")

        st_prof = stations_map[station_id]
        station_name = st_prof.get("station_name") or ""

        if override_parked is not None:
            parked_now = override_parked
            parked_source = "user_override"
        else:
            live_cnt, live_name = fetch_seoul_realtime(station_id)
            if live_name and not station_name:
                station_name = live_name
            if live_cnt is not None:
                parked_now = live_cnt
                parked_source = "seoul_realtime_api"
            else:
                parked_now = float(st_prof["parked_by_dow_hour"][req_dt.weekday()][req_dt.hour])
                parked_source = "station_profile_fallback"

        horizons_features = profiles["horizons_features"]
        csv_rows = {
            k: build_feature_row(
                horizon_k=k,
                feature_names=horizons_features[f"h{k}"],
                station_profile=st_prof,
                req_dt=req_dt,
                parked_now=parked_now,
                weather=weather_opts,
            )
            for k in (1, 2, 3)
        }

        deltas = invoke_multi_model_endpoint(csv_rows, stamp=stamp, endpoint_name=endpoint_name)
        thresholds = profiles.get("level_thresholds", {"low_lt": 4.0, "high_gte": 15.0})

        predictions = {}
        for k in (1, 2, 3):
            tgt_iso = (req_dt + timedelta(hours=k)).isoformat()
            pred_delta = round(deltas[k], 3)
            pred_bikes = round(max(0.0, parked_now + deltas[k]), 1)
            predictions[f"h{k}"] = {
                "horizon_h": k,
                "target_datetime": tgt_iso,
                "pred_delta": pred_delta,
                "predicted_bikes": pred_bikes,
                "level": classify_level(pred_bikes, thresholds),
            }

        latency_ms = round((time.perf_counter() - t0) * 1000)
        resp_body = {
            "request_id": req_id,
            "station_id": station_id,
            "station_name": station_name,
            "request_datetime": req_dt_iso,
            "parked_now": round(parked_now, 1),
            "parked_source": parked_source,
            "weather": weather_opts,
            "weather_source": weather_source,
            "predictions": predictions,
            "dataset_version": dataset_ver,
            "model_version": model_version,
            "latency_ms": latency_ms,
            "error": None,
        }

        _save_request_record(
            {
                "request_id": req_id,
                "timestamp": now_iso,
                "station_id": station_id,
                "request_datetime": req_dt_iso,
                "status": "OK",
                "http_status": 200,
                "parked_now": round(parked_now, 1),
                "parked_source": parked_source,
                "weather_source": weather_source,
                "options": weather_opts,
                "predictions": predictions,
                "dataset_version": dataset_ver,
                "model_version": model_version,
                "latency_ms": latency_ms,
            }
        )
        _emit_structured_log(
            now_iso=now_iso,
            request_id=req_id,
            station_id=station_id,
            status="OK",
            http_status=200,
            dataset_version=dataset_ver,
            model_version=model_version,
            error_type=None,
            latency_ms=latency_ms,
        )
        return _json_response(200, resp_body)

    except ApiError as err:
        latency_ms = round((time.perf_counter() - t0) * 1000)
        err_body = {
            "request_id": req_id,
            "station_id": station_id,
            "dataset_version": dataset_ver,
            "model_version": model_version,
            "latency_ms": latency_ms,
            "error": {"code": err.code, "message": err.message},
        }
        _save_request_record(
            {
                "request_id": req_id,
                "timestamp": now_iso,
                "station_id": station_id,
                "request_datetime": req_dt_iso,
                "status": "ERROR",
                "http_status": err.http_status,
                "error_type": err.code,
                "dataset_version": dataset_ver,
                "model_version": model_version,
                "latency_ms": latency_ms,
            }
        )
        _emit_structured_log(
            now_iso=now_iso,
            request_id=req_id,
            station_id=station_id,
            status="ERROR",
            http_status=err.http_status,
            dataset_version=dataset_ver,
            model_version=model_version,
            error_type=err.code,
            latency_ms=latency_ms,
        )
        return _json_response(err.http_status, err_body)

    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000)
        print(json.dumps({"level": "ERROR", "request_id": req_id, "unhandled": str(exc)}))
        err_body = {
            "request_id": req_id,
            "station_id": station_id,
            "dataset_version": dataset_ver,
            "model_version": model_version,
            "latency_ms": latency_ms,
            "error": {"code": "INTERNAL_ERROR", "message": "서버 내부 오류가 발생했습니다."},
        }
        _emit_structured_log(
            now_iso=now_iso,
            request_id=req_id,
            station_id=station_id,
            status="ERROR",
            http_status=500,
            dataset_version=dataset_ver,
            model_version=model_version,
            error_type="INTERNAL_ERROR",
            latency_ms=latency_ms,
        )
        return _json_response(500, err_body)
