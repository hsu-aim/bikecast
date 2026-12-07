"""AWS 리소스 과금 없이 bikecast-batch-forecast -> bikecast-get-forecasts 연동을 로컬에서 검증한다.

검증 항목:
  1) batch_forecast (SageMaker 엔드포인트 모드): 2개 대여소 × 24시간 = 48행 단일 호출 추론 및 DynamoDB 적재
  2) get_forecasts 정상 조회 (200 OK): 대여소 1302 -> 01302 정규화, 24개 시간순 반환, batch_run_id 일치
  3) batch_forecast 엔드포인트 미기동 시: 기본 503 반환 / use_profile_fallback=true 지정 시 200 폴백 적재
  4) get_forecasts 미등록 대여소(99999) -> 404 STATION_NOT_FOUND
  5) get_forecasts 잘못된 날짜 형식 / station_id 누락 -> 400 INVALID_REQUEST
  6) get_forecasts OPTIONS CORS 프리플라이트 -> 200

사용법:
  python3 scripts/test_forecasts_local.py
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import types
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILES_PATH = ROOT / "data/processed/v1/station_profiles.json"
BATCH_HANDLER_PATH = ROOT / "lambda/batch_forecast/lambda_function.py"
GET_HANDLER_PATH = ROOT / "lambda/get_forecasts/lambda_function.py"


class _KeyCond:
    def __init__(self, name: str, op: str = "", val=None, parts=None):
        self.name = name
        self.op = op
        self.val = val
        self.parts = parts or [(name, op, val)]

    def eq(self, val):
        return _KeyCond(self.name, "eq", val)

    def begins_with(self, val):
        return _KeyCond(self.name, "begins_with", val)

    def __and__(self, other: _KeyCond):
        return _KeyCond("", "and", None, self.parts + other.parts)


def _ensure_boto_stubs_if_missing() -> None:
    try:
        import boto3  # noqa: F401
        import boto3.dynamodb.conditions  # noqa: F401
        import botocore.exceptions  # noqa: F401
        return
    except ImportError:
        pass

    botocore_mod = types.ModuleType("botocore")
    cfg_mod = types.ModuleType("botocore.config")
    exc_mod = types.ModuleType("botocore.exceptions")

    class Config:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ClientError(Exception):
        def __init__(self, error_response, operation_name):
            super().__init__(str(error_response))
            self.response = error_response
            self.operation_name = operation_name

    cfg_mod.Config = Config
    exc_mod.ClientError = ClientError
    botocore_mod.config = cfg_mod
    botocore_mod.exceptions = exc_mod

    boto3_mod = types.ModuleType("boto3")
    boto3_mod.client = lambda *a, **kw: None
    boto3_mod.resource = lambda *a, **kw: None

    ddb_mod = types.ModuleType("boto3.dynamodb")
    cond_mod = types.ModuleType("boto3.dynamodb.conditions")
    cond_mod.Key = lambda name: _KeyCond(name)
    ddb_mod.conditions = cond_mod
    boto3_mod.dynamodb = ddb_mod

    sys.modules["botocore"] = botocore_mod
    sys.modules["botocore.config"] = cfg_mod
    sys.modules["botocore.exceptions"] = exc_mod
    sys.modules["boto3"] = boto3_mod
    sys.modules["boto3.dynamodb"] = ddb_mod
    sys.modules["boto3.dynamodb.conditions"] = cond_mod


class FakeForecastsTable:
    def __init__(self):
        self.store: dict[tuple[str, str], dict] = {}

    def _check_no_float(self, v):
        if isinstance(v, float):
            raise TypeError("Float types are not supported. Use Decimal types instead.")
        if isinstance(v, dict):
            for sub in v.values():
                self._check_no_float(sub)
        elif isinstance(v, list):
            for sub in v:
                self._check_no_float(sub)

    def put_item(self, Item: dict):
        self._check_no_float(Item)
        self.store[(Item["station_id"], Item["forecast_datetime"])] = Item

    def batch_writer(self):
        table = self

        class _Writer:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def put_item(self, Item: dict):
                table.put_item(Item=Item)

        return _Writer()

    def query(self, KeyConditionExpression, ScanIndexForward: bool = True, Limit: int | None = None):
        # 실제 boto3 Key 객체와 로컬 스텁 _KeyCond 둘 다 지원
        sid_filter = None
        prefix_filter = None
        if hasattr(KeyConditionExpression, "parts"):
            for name, op, val in KeyConditionExpression.parts:
                if name == "station_id" and op == "eq":
                    sid_filter = val
                elif name == "forecast_datetime" and op == "begins_with":
                    prefix_filter = val
        else:
            expr = KeyConditionExpression.get_expression()
            vals = expr["values"]
            if expr["operator"] == "=":
                sid_filter = vals[1]
            elif expr["operator"] == "AND":
                sid_filter = vals[0].get_expression()["values"][1]
                prefix_filter = vals[1].get_expression()["values"][1]

        matched = [
            item
            for (sid, fc_dt), item in self.store.items()
            if (sid_filter is None or sid == sid_filter)
            and (prefix_filter is None or fc_dt.startswith(prefix_filter))
        ]
        matched.sort(key=lambda x: x["forecast_datetime"], reverse=not ScanIndexForward)
        if Limit is not None:
            matched = matched[:Limit]
        return {"Items": matched}


class FakeBatchSageMakerRuntime:
    def __init__(self, fail_missing: bool = False):
        self.fail_missing = fail_missing
        self.calls: list[dict] = []

    def invoke_endpoint(self, EndpointName: str, ContentType: str, TargetModel: str, Body: str):
        from botocore.exceptions import ClientError

        if self.fail_missing:
            raise ClientError(
                {"Error": {"Code": "ValidationError", "Message": f"Could not find endpoint {EndpointName}"}},
                "InvokeEndpoint",
            )
        lines = Body.split("\n")
        self.calls.append({"EndpointName": EndpointName, "TargetModel": TargetModel, "line_count": len(lines), "lines": lines})
        # 실제 SageMaker XGBoost 1.7-1 다중 행 응답 형식([v1, v2, ...]) 시뮬레이션
        out = "[" + ", ".join("-0.4" for _ in lines) + "]"
        return {"Body": io.BytesIO(out.encode("utf-8"))}


def _load_module(mod_name: str, path: Path):
    _ensure_boto_stubs_if_missing()
    os.environ["LOCAL_PROFILES_PATH"] = str(PROFILES_PATH)
    os.environ["DATASET_VERSION"] = "v1"
    os.environ["MODEL_STAMP"] = "v1-20261128-1455"
    os.environ["ENDPOINT_NAME"] = "bikecast-endpoint"

    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def run_tests() -> int:
    if not PROFILES_PATH.exists():
        print(f"Error: {PROFILES_PATH} 파일이 없습니다.", file=sys.stderr)
        return 1

    batch_mod = _load_module("batch_forecast_lambda", BATCH_HANDLER_PATH)
    get_mod = _load_module("get_forecasts_lambda", GET_HANDLER_PATH)

    shared_table = FakeForecastsTable()
    fake_sm = FakeBatchSageMakerRuntime()
    batch_mod._CLIENTS["forecasts_table"] = shared_table
    batch_mod._CLIENTS["sagemaker-runtime"] = fake_sm
    get_mod._CLIENTS["forecasts_table"] = shared_table

    # 1) 배치 생성 (대여소 2곳 × 24시간 = 48행 단일 추론 호출 검증)
    r_batch = batch_mod.lambda_handler(
        {"date": "2026-11-30", "station_ids": ["1302", "01303"]},
        None,
    )
    assert r_batch["statusCode"] == 200, r_batch
    b_summary = json.loads(r_batch["body"])
    assert b_summary["item_count"] == 48
    assert b_summary["inference_source"] == "sagemaker_endpoint"
    assert len(fake_sm.calls) == 1
    assert fake_sm.calls[0]["line_count"] == 48
    for line in fake_sm.calls[0]["lines"]:
        assert len(line.split(",")) == 24
    assert len(shared_table.store) == 48
    sample_stored = next(iter(shared_table.store.values()))
    assert isinstance(sample_stored["predicted_bikes"], Decimal)

    # 2) 배치 조회 API 정상 호출 (200 OK, 24개 시간순 정렬 검증)
    r_get = get_mod.lambda_handler(
        {
            "requestContext": {"http": {"method": "GET"}},
            "pathParameters": {"station_id": "1302"},
            "queryStringParameters": {"date": "2026-11-30"},
        },
        None,
    )
    assert r_get["statusCode"] == 200, r_get
    g_body = json.loads(r_get["body"])
    assert g_body["station_id"] == "01302"
    assert g_body["count"] == 24
    assert g_body["batch_run_id"] == b_summary["batch_run_id"]
    assert g_body["items"][0]["forecast_datetime"].startswith("2026-11-30T00:00:00")
    assert g_body["items"][-1]["forecast_datetime"].startswith("2026-11-30T23:00:00")

    # 3) 엔드포인트 미기동 상태: 기본 503 / use_profile_fallback=true 시 200 폴백 적재
    batch_mod._CLIENTS["sagemaker-runtime"] = FakeBatchSageMakerRuntime(fail_missing=True)
    r_batch_503 = batch_mod.lambda_handler({"date": "2026-12-01", "station_ids": ["01302"]}, None)
    assert r_batch_503["statusCode"] == 503

    r_batch_fb = batch_mod.lambda_handler(
        {"date": "2026-12-01", "station_ids": ["01302"], "use_profile_fallback": True},
        None,
    )
    assert r_batch_fb["statusCode"] == 200
    assert json.loads(r_batch_fb["body"])["inference_source"] == "station_profile_fallback"

    # 4) 미등록 대여소 조회 (404 STATION_NOT_FOUND)
    r_404 = get_mod.lambda_handler({"pathParameters": {"station_id": "99999"}}, None)
    assert r_404["statusCode"] == 404
    assert json.loads(r_404["body"])["error"]["code"] == "STATION_NOT_FOUND"

    # 5) 잘못된 날짜 형식 및 station_id 누락 (400 INVALID_REQUEST)
    r_400_date = get_mod.lambda_handler(
        {"pathParameters": {"station_id": "01302"}, "queryStringParameters": {"date": "2026/11/30"}},
        None,
    )
    assert r_400_date["statusCode"] == 400
    r_400_missing = get_mod.lambda_handler({"httpMethod": "GET"}, None)
    assert r_400_missing["statusCode"] == 400

    # 6) OPTIONS CORS 응답
    r_opt = get_mod.lambda_handler({"httpMethod": "OPTIONS"}, None)
    assert r_opt["statusCode"] == 200

    # 7) 기상청 단기예보 시간대별 기상 연동 -> 배치 적재 -> 조회 응답 라운드트립 검증
    orig_fetch_map = batch_mod.fetch_kma_hourly_map
    batch_mod.fetch_kma_hourly_map = lambda target_date, now_dt: {
        (target_date.strftime("%Y%m%d"), f"{hr:02d}00"): {
            "temp": round(-1.0 + hr * 0.3, 1),
            "rain": 0.5 if hr in (14, 15) else 0.0,
            "wind": 2.2,
            "humidity": 54.0,
        }
        for hr in range(24)
    }
    try:
        r_kma_batch = batch_mod.lambda_handler(
            {"date": "2026-12-08", "station_ids": ["01354"], "use_profile_fallback": True},
            None,
        )
        assert r_kma_batch["statusCode"] == 200, r_kma_batch
        kb_body = json.loads(r_kma_batch["body"])
        assert kb_body["weather_source"] == "kma_vilage_fcst"
        assert kb_body["weather_summary"]["rain_max"] == 0.5

        r_kma_get = get_mod.lambda_handler(
            {"pathParameters": {"station_id": "01354"}, "queryStringParameters": {"date": "2026-12-08"}},
            None,
        )
        assert r_kma_get["statusCode"] == 200
        kg_body = json.loads(r_kma_get["body"])
        assert kg_body["forecast_type"] == "reference_batch"
        assert kg_body["weather_source"] == "kma_vilage_fcst"
        assert kg_body["weather_summary"]["rain_max"] == 0.5
        assert kg_body["items"][14]["weather"]["rain"] == 0.5
    finally:
        batch_mod.fetch_kma_hourly_map = orig_fetch_map

    print("\n=== 배치 적재 및 조회 로컬 검증 통과 요약 ===")
    print("1) 배치 적재 요약:", json.dumps(b_summary, ensure_ascii=False))
    print("2) 조회 API 200 응답 (앞 2개 시간대 샘플):", json.dumps({**g_body, "items": g_body["items"][:2]}, ensure_ascii=False, indent=2))
    print("3) 엔드포인트 미기동 폴백 적재 요약:", r_batch_fb["body"])
    print("4) 미등록 대여소 404 응답:", r_404["body"])
    print("5) 날짜 형식 오류 400 응답:", r_400_date["body"])
    return 0


if __name__ == "__main__":
    sys.exit(run_tests())
