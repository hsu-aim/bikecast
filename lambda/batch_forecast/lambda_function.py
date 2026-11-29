"""BikeCast 다음 날 24시간 배치 예측 생성·적재 Lambda 핸들러 (bikecast-batch-forecast).

동작 요약:
  1) EventBridge 스케줄 이벤트 또는 수동 테스트 이벤트를 받아 목표 날짜(기본: 내일 KST)의
     00:00~23:00(24시간) 예측 대상을 구성한다.
  2) S3의 processed/<ver>/station_profiles.json에서 성북구 81개 대여소 프로파일과
     24개 피처 순서를 로드한다.
  3) 기본 경로는 SageMaker 멀티 모델 엔드포인트(bikecast-endpoint)의 h1 모델에
     다중 행 CSV를 1회 호출하여 전체 예측값을 산출한다.
     테스트 이벤트에서 use_profile_fallback=true가 지정된 경우(또는 엔드포인트 미기동 시 허용된 경우)
     대여소 요일·시간대 기준값으로 대체하여 과금 없이 파이프라인 검증을 수행할 수 있다.
  4) DynamoDB bikecast-forecasts 테이블에 batch_writer()로 일괄 적재하고 CloudWatch 구조화 로그를 남긴다.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone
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
FORECASTS_TABLE = os.environ.get("FORECASTS_TABLE", "bikecast-forecasts")
LOCAL_PROFILES_PATH = os.environ.get("LOCAL_PROFILES_PATH", "")

KST = timezone(timedelta(hours=9))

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
    read_timeout=25,
)

_CLIENTS: dict = {}
_PROFILES_CACHE: dict | None = None


class BatchError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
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
        raise BatchError("CONFIG_ERROR", "환경 변수 BUCKET_NAME이 설정되지 않았습니다.")

    key = f"processed/{ver}/station_profiles.json"
    s3 = _get_s3()
    try:
        with s3.get_object(Bucket=bucket, Key=key)["Body"] as body:
            _PROFILES_CACHE = json.loads(body.read().decode("utf-8"))
        return _PROFILES_CACHE
    except ClientError as exc:
        raise BatchError("PROFILE_LOAD_ERROR", f"대여소 프로파일을 불러오지 못했습니다: {key}") from exc


def classify_level(predicted_bikes: float, thresholds: dict) -> str:
    low_lt = float(thresholds.get("low_lt", 4.0))
    high_gte = float(thresholds.get("high_gte", 15.0))
    if predicted_bikes < low_lt:
        return "low"
    if predicted_bikes >= high_gte:
        return "high"
    return "normal"


def _parse_target_date(raw_date: str | None, now_dt: datetime) -> date:
    if not raw_date:
        return (now_dt + timedelta(days=1)).date()
    try:
        return datetime.strptime(str(raw_date).strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise BatchError("INVALID_DATE", f"유효하지 않은 날짜 형식입니다(YYYY-MM-DD): {raw_date}") from exc


def _build_h1_feature_row(
    feature_names: list[str],
    station_profile: dict,
    req_dt: datetime,
    tgt_dt: datetime,
    weather: dict,
) -> tuple[str, float]:
    """목표 시각 tgt_dt의 1시간 전(req_dt) 기준 상태를 구성해 h1 모델 입력 행과 기준 대수를 반환한다."""
    p_grid = station_profile["parked_by_dow_hour"]
    r_grid = station_profile["rentals_lag1_by_dow_hour"]

    dow = req_dt.weekday()
    hour = req_dt.hour
    parked_now = float(p_grid[dow][hour])

    dt_1 = req_dt - timedelta(hours=1)
    dt_2 = req_dt - timedelta(hours=2)
    dt_3 = req_dt - timedelta(hours=3)

    parked_lag1 = float(p_grid[dt_1.weekday()][dt_1.hour])
    parked_lag2 = float(p_grid[dt_2.weekday()][dt_2.hour])
    parked_lag3 = float(p_grid[dt_3.weekday()][dt_3.hour])

    rentals_lag1 = float(r_grid[dow][hour])
    rentals_last3h = round(
        rentals_lag1
        + float(r_grid[dt_1.weekday()][dt_1.hour])
        + float(r_grid[dt_2.weekday()][dt_2.hour]),
        3,
    )
    parked_lastweek_h1 = float(p_grid[tgt_dt.weekday()][tgt_dt.hour])

    fmap = {
        "parked_now": parked_now,
        "parked_lag1": parked_lag1,
        "parked_lag2": parked_lag2,
        "parked_lag3": parked_lag3,
        "parked_chg_1h": round(parked_now - parked_lag1, 3),
        "parked_chg_3h": round(parked_now - parked_lag3, 3),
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
        "parked_mean_24h": station_profile["parked_mean_24h"],
        "parked_lastweek_h1": parked_lastweek_h1,
        "target_hour_h1": tgt_dt.hour,
        "target_holiday_h1": 1 if tgt_dt.strftime("%Y-%m-%d") in KR_HOLIDAYS else 0,
    }
    return ",".join(str(fmap[col]) for col in feature_names), parked_now


def _invoke_batch_h1(csv_lines: list[str], stamp: str, endpoint_name: str) -> list[float]:
    rt = _get_sm_runtime()
    target_model = f"bikecast-h1-{stamp}/output/model.tar.gz"
    body_str = "\n".join(csv_lines)
    try:
        resp = rt.invoke_endpoint(
            EndpointName=endpoint_name,
            ContentType="text/csv",
            TargetModel=target_model,
            Body=body_str,
        )
        with resp["Body"] as stream:
            text = stream.read().decode("utf-8").strip()
    except ClientError as exc:
        err_code = exc.response.get("Error", {}).get("Code", "")
        msg = exc.response.get("Error", {}).get("Message", str(exc))
        if err_code in ("ValidationError", "EndpointNotFound") or "Could not find endpoint" in msg:
            raise BatchError(
                "ENDPOINT_UNAVAILABLE",
                f"현재 추론 엔드포인트({endpoint_name})가 실행 중이 아닙니다.",
            ) from exc
        raise BatchError("INFERENCE_ERROR", f"배치 추론 호출 실패: {err_code}") from exc

    tokens = [tok.strip() for tok in text.replace("\n", ",").split(",") if tok.strip()]
    if len(tokens) != len(csv_lines):
        raise BatchError(
            "INFERENCE_COUNT_MISMATCH",
            f"예측 결과 개수({len(tokens)})가 요청 행 수({len(csv_lines)})와 일치하지 않습니다.",
        )
    return [float(tok) for tok in tokens]


def _to_decimal(obj):
    if isinstance(obj, float):
        return Decimal(str(round(obj, 4)))
    if isinstance(obj, dict):
        return {k: _to_decimal(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_to_decimal(v) for v in obj]
    return obj


def lambda_handler(event, context):
    t0 = time.perf_counter()
    now_dt = datetime.now(KST).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    batch_run_id = f"batch-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"

    dataset_ver = os.environ.get("DATASET_VERSION", DATASET_VERSION)
    stamp = os.environ.get("MODEL_STAMP", MODEL_STAMP)
    endpoint_name = os.environ.get("ENDPOINT_NAME", ENDPOINT_NAME)
    model_version = f"bikecast-h1-{stamp}"

    ev = event if isinstance(event, dict) else {}
    allow_fallback = bool(ev.get("use_profile_fallback", False))

    try:
        target_date = _parse_target_date(ev.get("date"), now_dt)
        target_date_str = target_date.strftime("%Y-%m-%d")

        raw_weather = ev.get("weather") or {}
        weather = {
            "temp": float(raw_weather.get("temp", 8.0)),
            "rain": float(raw_weather.get("rain", 0.0)),
            "wind": float(raw_weather.get("wind", 2.0)),
            "humidity": float(raw_weather.get("humidity", 55.0)),
        }

        profiles = load_station_profiles()
        stations_map = profiles.get("stations", {})
        h1_features = profiles["horizons_features"]["h1"]
        thresholds = profiles.get("level_thresholds", {"low_lt": 4.0, "high_gte": 15.0})

        req_sids = ev.get("station_ids")
        if req_sids:
            selected_sids = []
            for raw_sid in req_sids:
                s = str(raw_sid).strip()
                sid = f"{int(s):05d}" if s.isdigit() and len(s) <= 5 else s
                if sid not in stations_map:
                    raise BatchError("STATION_NOT_FOUND", f"성북구 대상 대여소가 아닙니다: {sid}")
                selected_sids.append(sid)
        else:
            selected_sids = sorted(stations_map.keys())

        meta_rows: list[tuple[str, str, float, float]] = []
        csv_lines: list[str] = []
        for sid in selected_sids:
            st_prof = stations_map[sid]
            p_grid = st_prof["parked_by_dow_hour"]
            for hr in range(24):
                tgt_dt = datetime(
                    target_date.year, target_date.month, target_date.day, hr, 0, 0, tzinfo=KST
                )
                req_dt = tgt_dt - timedelta(hours=1)
                csv_line, base_parked = _build_h1_feature_row(
                    feature_names=h1_features,
                    station_profile=st_prof,
                    req_dt=req_dt,
                    tgt_dt=tgt_dt,
                    weather=weather,
                )
                prof_tgt = float(p_grid[tgt_dt.weekday()][tgt_dt.hour])
                csv_lines.append(csv_line)
                meta_rows.append((sid, tgt_dt.isoformat(), base_parked, prof_tgt))

        inference_source = "sagemaker_endpoint"
        preds: list[float] = []
        try:
            deltas = _invoke_batch_h1(csv_lines, stamp=stamp, endpoint_name=endpoint_name)
            preds = [round(max(0.0, base + d), 1) for (_, _, base, _), d in zip(meta_rows, deltas)]
        except BatchError as b_err:
            if b_err.code == "ENDPOINT_UNAVAILABLE" and allow_fallback:
                inference_source = "station_profile_fallback"
                preds = [round(max(0.0, prof_tgt), 1) for (_, _, _, prof_tgt) in meta_rows]
            else:
                raise

        table = _get_forecasts_table()
        with table.batch_writer() as batch:
            for (sid, fc_iso, _, _), pred_bikes in zip(meta_rows, preds):
                item = {
                    "station_id": sid,
                    "forecast_datetime": fc_iso,
                    "predicted_bikes": pred_bikes,
                    "level": classify_level(pred_bikes, thresholds),
                    "batch_run_id": batch_run_id,
                    "inference_source": inference_source,
                    "dataset_version": dataset_ver,
                    "model_version": model_version,
                    "created_at": now_iso,
                }
                batch.put_item(Item=_to_decimal(item))

        latency_ms = round((time.perf_counter() - t0) * 1000)
        summary = {
            "status": "OK",
            "batch_run_id": batch_run_id,
            "target_date": target_date_str,
            "station_count": len(selected_sids),
            "item_count": len(meta_rows),
            "inference_source": inference_source,
            "dataset_version": dataset_ver,
            "model_version": model_version,
            "latency_ms": latency_ms,
        }
        print(
            json.dumps(
                {"timestamp": now_iso, "route": "BATCH /forecasts", **summary, "error_type": None},
                ensure_ascii=False,
            )
        )
        return {"statusCode": 200, "body": json.dumps(summary, ensure_ascii=False)}

    except BatchError as err:
        latency_ms = round((time.perf_counter() - t0) * 1000)
        http_status = 503 if err.code == "ENDPOINT_UNAVAILABLE" else 400
        err_payload = {
            "status": "ERROR",
            "batch_run_id": batch_run_id,
            "dataset_version": dataset_ver,
            "model_version": model_version,
            "latency_ms": latency_ms,
            "error": {"code": err.code, "message": err.message},
        }
        print(
            json.dumps(
                {
                    "timestamp": now_iso,
                    "route": "BATCH /forecasts",
                    "batch_run_id": batch_run_id,
                    "status": "ERROR",
                    "http_status": http_status,
                    "dataset_version": dataset_ver,
                    "model_version": model_version,
                    "error_type": err.code,
                    "latency_ms": latency_ms,
                },
                ensure_ascii=False,
            )
        )
        return {"statusCode": http_status, "body": json.dumps(err_payload, ensure_ascii=False)}
