"""BikeCast 시간대별 배치 예측 조회 Lambda 핸들러 (bikecast-get-forecasts).

동작 요약:
  1) API Gateway(REST v1 / HTTP v2)의 GET /forecasts/{station_id}?date=YYYY-MM-DD
     또는 Lambda 콘솔 직접 호출 이벤트를 파싱한다.
  2) S3의 processed/<ver>/station_profiles.json으로 성북구 81개 대상 대여소 여부를 검증한다
     (미등록 대여소는 404 STATION_NOT_FOUND 반환).
  3) DynamoDB bikecast-forecasts 테이블에서 파티션 키(station_id)와 정렬 키 접두사(date)로
     Query하여 시간순 예측 목록을 반환하고 CloudWatch 단일 라인 JSON 로그를 남긴다.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-northeast-2"
BUCKET_NAME = os.environ.get("BUCKET_NAME", "")
DATASET_VERSION = os.environ.get("DATASET_VERSION", "v1")
MODEL_STAMP = os.environ.get("MODEL_STAMP", "v1-20261128-1455")
FORECASTS_TABLE = os.environ.get("FORECASTS_TABLE", "bikecast-forecasts")
LOCAL_PROFILES_PATH = os.environ.get("LOCAL_PROFILES_PATH", "")

KST = timezone(timedelta(hours=9))
CORS_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}

_BOTO_CFG = Config(
    retries={"total_max_attempts": 2, "mode": "standard"},
    connect_timeout=3,
    read_timeout=10,
)

_CLIENTS: dict = {}
_PROFILES_CACHE: dict | None = None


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


def _get_forecasts_table():
    if "forecasts_table" not in _CLIENTS:
        ddb = boto3.resource("dynamodb", region_name=REGION, config=_BOTO_CFG)
        _CLIENTS["forecasts_table"] = ddb.Table(FORECASTS_TABLE)
    return _CLIENTS["forecasts_table"]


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


def _extract_method(event: dict) -> str:
    if isinstance(event, dict):
        if "httpMethod" in event:
            return str(event["httpMethod"]).upper()
        http_ctx = event.get("requestContext", {}).get("http", {})
        if "method" in http_ctx:
            return str(http_ctx["method"]).upper()
    return "GET"


def _extract_params(event: dict) -> tuple[str, str | None]:
    if not isinstance(event, dict):
        raise ApiError(400, "INVALID_REQUEST", "요청 형식이 올바르지 않습니다.")

    path_params = event.get("pathParameters") or {}
    query_params = event.get("queryStringParameters") or {}

    raw_sid = path_params.get("station_id")
    if raw_sid is None and "station_id" in event:
        raw_sid = event.get("station_id")
    if raw_sid is None:
        raw_path = str(event.get("rawPath") or event.get("path") or "").strip("/")
        parts = raw_path.split("/")
        if len(parts) >= 2 and parts[-2] == "forecasts":
            raw_sid = parts[-1]

    if raw_sid is None or str(raw_sid).strip() == "":
        raise ApiError(400, "INVALID_REQUEST", "경로 파라미터 station_id가 필요합니다.")

    s = str(raw_sid).strip()
    station_id = f"{int(s):05d}" if s.isdigit() and len(s) <= 5 else s

    raw_date = query_params.get("date")
    if raw_date is None and "date" in event:
        raw_date = event.get("date")

    date_str: str | None = None
    if raw_date is not None and str(raw_date).strip() != "":
        date_str = str(raw_date).strip()
        try:
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError as exc:
            raise ApiError(400, "INVALID_REQUEST", f"date는 YYYY-MM-DD 형식이어야 합니다: {date_str}") from exc

    return station_id, date_str


def _num_to_float(val) -> float:
    if isinstance(val, Decimal):
        return float(val)
    return float(val)


def _convert_weather_dict(raw_w) -> dict[str, float] | None:
    if not isinstance(raw_w, dict):
        return None
    out: dict[str, float] = {}
    for k in ("temp", "rain", "wind", "humidity"):
        if raw_w.get(k) is None:
            return None
        try:
            out[k] = round(_num_to_float(raw_w[k]), 2 if k == "rain" else 1)
        except (TypeError, ValueError):
            return None
    return out


def _summarize_item_weather(weather_list: list[dict[str, float]]) -> dict[str, float] | None:
    if not weather_list:
        return None
    return {
        "temp_min": round(min(w["temp"] for w in weather_list), 1),
        "temp_max": round(max(w["temp"] for w in weather_list), 1),
        "rain_max": round(max(w["rain"] for w in weather_list), 2),
        "wind_avg": round(sum(w["wind"] for w in weather_list) / len(weather_list), 1),
        "humidity_avg": round(sum(w["humidity"] for w in weather_list) / len(weather_list), 1),
    }


def _json_response(status_code: int, body_dict: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body_dict, ensure_ascii=False),
    }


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
    print(
        json.dumps(
            {
                "timestamp": now_iso,
                "request_id": request_id,
                "route": "GET /forecasts/{station_id}",
                "station_id": station_id,
                "status": status,
                "http_status": http_status,
                "dataset_version": dataset_version,
                "model_version": model_version,
                "error_type": error_type,
                "latency_ms": latency_ms,
            },
            ensure_ascii=False,
        )
    )


def lambda_handler(event, context):
    t0 = time.perf_counter()
    if _extract_method(event) == "OPTIONS":
        return {"statusCode": 200, "headers": CORS_HEADERS, "body": ""}

    now_dt = datetime.now(KST).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    req_id = f"req-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"

    dataset_ver = os.environ.get("DATASET_VERSION", DATASET_VERSION)
    stamp = os.environ.get("MODEL_STAMP", MODEL_STAMP)
    default_model_version = f"bikecast-h1-{stamp}"
    station_id = "UNKNOWN"

    try:
        station_id, date_str = _extract_params(event)

        profiles = load_station_profiles()
        stations_map = profiles.get("stations", {})
        if station_id not in stations_map:
            raise ApiError(404, "STATION_NOT_FOUND", f"성북구 대상 대여소가 아닙니다: {station_id}")

        station_name = stations_map[station_id].get("station_name") or ""
        table = _get_forecasts_table()

        try:
            if date_str:
                resp = table.query(
                    KeyConditionExpression=Key("station_id").eq(station_id)
                    & Key("forecast_datetime").begins_with(date_str),
                    ScanIndexForward=True,
                )
                raw_items = resp.get("Items", [])
            else:
                resp = table.query(
                    KeyConditionExpression=Key("station_id").eq(station_id),
                    ScanIndexForward=False,
                    Limit=24,
                )
                raw_items = sorted(resp.get("Items", []), key=lambda x: x.get("forecast_datetime", ""))
        except ClientError as exc:
            err_code = exc.response.get("Error", {}).get("Code", "Unknown")
            raise ApiError(500, "DDB_QUERY_ERROR", f"배치 예측 조회에 실패했습니다: {err_code}") from exc

        items = []
        valid_weathers: list[dict[str, float]] = []
        for row in raw_items:
            w_dict = _convert_weather_dict(row.get("weather"))
            if w_dict is not None:
                valid_weathers.append(w_dict)
            item_out = {
                "forecast_datetime": row["forecast_datetime"],
                "predicted_bikes": round(_num_to_float(row["predicted_bikes"]), 1),
                "level": row.get("level", "normal"),
            }
            if w_dict is not None:
                item_out["weather"] = w_dict
            items.append(item_out)

        latest = raw_items[-1] if raw_items else {}
        resolved_date = date_str or (
            items[0]["forecast_datetime"][:10] if items else now_dt.strftime("%Y-%m-%d")
        )
        batch_run_id = latest.get("batch_run_id")
        model_version = latest.get("model_version") or default_model_version
        rec_dataset_ver = latest.get("dataset_version") or dataset_ver
        inference_source = latest.get("inference_source")
        weather_source = latest.get("weather_source") or ("default_fallback" if raw_items else None)
        weather_summary = _summarize_item_weather(valid_weathers)

        latency_ms = round((time.perf_counter() - t0) * 1000)
        body = {
            "request_id": req_id,
            "station_id": station_id,
            "station_name": station_name,
            "date": resolved_date,
            "count": len(items),
            "forecast_type": "reference_batch",
            "batch_run_id": batch_run_id,
            "inference_source": inference_source,
            "weather_source": weather_source,
            "weather_summary": weather_summary,
            "dataset_version": rec_dataset_ver,
            "model_version": model_version,
            "items": items,
            "latency_ms": latency_ms,
            "error": None,
        }
        _emit_structured_log(
            now_iso=now_iso,
            request_id=req_id,
            station_id=station_id,
            status="OK",
            http_status=200,
            dataset_version=rec_dataset_ver,
            model_version=model_version,
            error_type=None,
            latency_ms=latency_ms,
        )
        return _json_response(200, body)

    except ApiError as err:
        latency_ms = round((time.perf_counter() - t0) * 1000)
        err_body = {
            "request_id": req_id,
            "station_id": station_id,
            "dataset_version": dataset_ver,
            "model_version": default_model_version,
            "latency_ms": latency_ms,
            "error": {"code": err.code, "message": err.message},
        }
        _emit_structured_log(
            now_iso=now_iso,
            request_id=req_id,
            station_id=station_id,
            status="ERROR",
            http_status=err.http_status,
            dataset_version=dataset_ver,
            model_version=default_model_version,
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
            "model_version": default_model_version,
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
            model_version=default_model_version,
            error_type="INTERNAL_ERROR",
            latency_ms=latency_ms,
        )
        return _json_response(500, err_body)
