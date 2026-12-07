"""AWS 리소스 과금 없이 bikecast-predict-api Lambda 핸들러의 정상·오류 동작을 로컬에서 검증한다.

검증 항목:
  1) OPTIONS 프리플라이트 -> 200 및 CORS 헤더
  2) POST /predict 정상 요청(대여소 1302 -> 01302 정규화, 24개 피처 수 일치, DynamoDB Decimal 기록) -> 200
  3) POST /predict 성북구 외 미등록 대여소(99999) -> 404 STATION_NOT_FOUND 및 오류 이력 기록
  4) POST /predict 잘못된 입력(station_id 누락, 잘못된 datetime) -> 400 INVALID_REQUEST
  5) 엔드포인트 미기동 상태 시뮬레이션 -> 503 ENDPOINT_UNAVAILABLE

사용법:
  python3 scripts/test_predict_api_local.py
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
HANDLER_PATH = ROOT / "lambda/predict_api/lambda_function.py"


def _ensure_boto_stubs_if_missing() -> None:
    """시스템 python3에 boto3가 설치되지 않은 환경에서도 단위 시험이 돌아가도록 최소 스텁을 주입한다."""
    try:
        import boto3  # noqa: F401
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

    sys.modules["botocore"] = botocore_mod
    sys.modules["botocore.config"] = cfg_mod
    sys.modules["botocore.exceptions"] = exc_mod
    sys.modules["boto3"] = boto3_mod


class FakeSecretsClient:
    class _Exceptions:
        class ResourceNotFoundException(Exception):
            pass

    exceptions = _Exceptions()

    def get_secret_value(self, SecretId: str):
        raise self.exceptions.ResourceNotFoundException("no secret in local test")


class FakeSageMakerRuntime:
    def __init__(self, fail_missing_endpoint: bool = False):
        self.fail_missing_endpoint = fail_missing_endpoint
        self.calls: list[dict] = []

    def invoke_endpoint(self, EndpointName: str, ContentType: str, TargetModel: str, Body: str):
        from botocore.exceptions import ClientError

        if self.fail_missing_endpoint:
            raise ClientError(
                {"Error": {"Code": "ValidationError", "Message": f"Could not find endpoint {EndpointName}"}},
                "InvokeEndpoint",
            )
        self.calls.append(
            {
                "EndpointName": EndpointName,
                "ContentType": ContentType,
                "TargetModel": TargetModel,
                "Body": Body,
            }
        )
        # h1: -0.8, h2: -1.5, h3: -2.1 반환 시뮬레이션
        delta_map = {"h1": "-0.8\n", "h2": "-1.5\n", "h3": "-2.1\n"}
        horizon = next(h for h in ("h1", "h2", "h3") if f"bikecast-{h}-" in TargetModel)
        return {"Body": io.BytesIO(delta_map[horizon].encode("utf-8"))}


class FakeDynamoTable:
    def __init__(self):
        self.items: list[dict] = []

    def put_item(self, Item: dict):
        # 실제 DynamoDB처럼 float가 남아 있으면 즉시 실패시켜 Decimal 변환을 검증
        def _check_no_float(v):
            if isinstance(v, float):
                raise TypeError("Float types are not supported. Use Decimal types instead.")
            if isinstance(v, dict):
                for sub in v.values():
                    _check_no_float(sub)
            elif isinstance(v, list):
                for sub in v:
                    _check_no_float(sub)

        _check_no_float(Item)
        self.items.append(Item)


def load_handler_module():
    _ensure_boto_stubs_if_missing()
    os.environ["LOCAL_PROFILES_PATH"] = str(PROFILES_PATH)
    os.environ["DATASET_VERSION"] = "v1"
    os.environ["MODEL_STAMP"] = "v1-20261128-1455"
    os.environ["ENDPOINT_NAME"] = "bikecast-endpoint"

    spec = importlib.util.spec_from_file_location("predict_lambda", HANDLER_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def run_tests() -> int:
    if not PROFILES_PATH.exists():
        print(f"Error: {PROFILES_PATH} 파일이 없습니다. 먼저 build_station_profiles.py를 실행하세요.", file=sys.stderr)
        return 1

    mod = load_handler_module()
    fake_ddb = FakeDynamoTable()
    fake_sm = FakeSageMakerRuntime()
    mod._CLIENTS["secretsmanager"] = FakeSecretsClient()
    mod._CLIENTS["sagemaker-runtime"] = fake_sm
    mod._CLIENTS["requests_table"] = fake_ddb

    # 1) OPTIONS 프리플라이트
    r_opt = mod.lambda_handler({"requestContext": {"http": {"method": "OPTIONS"}}}, None)
    assert r_opt["statusCode"] == 200, r_opt
    assert r_opt["headers"]["Access-Control-Allow-Origin"] == "*"

    # 2) 정상 요청 (200 OK)
    ok_event = {
        "requestContext": {"http": {"method": "POST"}},
        "body": json.dumps(
            {
                "station_id": "1302",
                "datetime": "2026-11-29T18:00:00+09:00",
                "options": {"temp": 7.5, "rain": 0.0, "wind": 2.1, "humidity": 55.0},
            }
        ),
    }
    r_ok = mod.lambda_handler(ok_event, None)
    assert r_ok["statusCode"] == 200, r_ok
    body_ok = json.loads(r_ok["body"])
    assert body_ok["station_id"] == "01302"
    assert body_ok["error"] is None
    assert set(body_ok["predictions"].keys()) == {"h1", "h2", "h3"}
    assert len(fake_sm.calls) == 3
    for call in fake_sm.calls:
        cols = call["Body"].split(",")
        assert len(cols) == 24, f"피처 개수 불일치: {len(cols)}"
    assert len(fake_ddb.items) == 1
    assert fake_ddb.items[0]["status"] == "OK"
    assert isinstance(fake_ddb.items[0]["parked_now"], Decimal)

    # 3) 미등록 대여소 (404 STATION_NOT_FOUND)
    not_found_event = {
        "httpMethod": "POST",
        "body": json.dumps({"station_id": "99999", "datetime": "2026-11-29T18:00:00+09:00"}),
    }
    r_404 = mod.lambda_handler(not_found_event, None)
    assert r_404["statusCode"] == 404, r_404
    body_404 = json.loads(r_404["body"])
    assert body_404["error"]["code"] == "STATION_NOT_FOUND"
    assert fake_ddb.items[-1]["status"] == "ERROR"
    assert fake_ddb.items[-1]["error_type"] == "STATION_NOT_FOUND"

    # 4) 잘못된 입력 (400 INVALID_REQUEST)
    r_400_missing = mod.lambda_handler({"httpMethod": "POST", "body": "{}"}, None)
    assert r_400_missing["statusCode"] == 400
    assert json.loads(r_400_missing["body"])["error"]["code"] == "INVALID_REQUEST"

    r_400_dt = mod.lambda_handler(
        {"httpMethod": "POST", "body": json.dumps({"station_id": "01302", "datetime": "not-a-date"})},
        None,
    )
    assert r_400_dt["statusCode"] == 400

    # 5) 엔드포인트 미기동 상태 (503 ENDPOINT_UNAVAILABLE)
    mod._CLIENTS["sagemaker-runtime"] = FakeSageMakerRuntime(fail_missing_endpoint=True)
    r_503 = mod.lambda_handler(ok_event, None)
    assert r_503["statusCode"] == 503, r_503
    assert json.loads(r_503["body"])["error"]["code"] == "ENDPOINT_UNAVAILABLE"

    # 6) 기상청 단기예보 API 키 인코딩·강수량 파싱·자동 기상 조회 시뮬레이션 검증
    enc_from_decoded = mod._encode_kma_service_key("abc+def/123=")
    enc_from_encoded = mod._encode_kma_service_key("abc%2Bdef%2F123%3D")
    assert enc_from_decoded == enc_from_encoded == "abc%2Bdef%2F123%3D"
    assert mod.parse_kma_precip("강수없음") == 0.0
    assert mod.parse_kma_precip("1.0mm 미만") == 0.5
    assert mod.parse_kma_precip("30.0~50.0mm") == 40.0
    assert mod.parse_kma_precip("8.5mm") == 8.5

    mod._CLIENTS["sagemaker-runtime"] = FakeSageMakerRuntime()
    orig_fetch_kma = mod.fetch_kma_weather_for_datetime
    mod.fetch_kma_weather_for_datetime = lambda req_dt, now_dt=None, nx=None, ny=None: (
        {"temp": 3.4, "rain": 0.5, "wind": 2.3, "humidity": 61.0},
        "kma_vilage_fcst",
    )
    try:
        kma_auto_event = {
            "requestContext": {"http": {"method": "POST"}},
            "body": json.dumps(
                {
                    "station_id": "01302",
                    "datetime": "2026-12-08T09:00:00+09:00",
                    "options": {"temp": None, "rain": None, "wind": None, "humidity": None},
                }
            ),
        }
        r_kma = mod.lambda_handler(kma_auto_event, None)
        assert r_kma["statusCode"] == 200, r_kma
        body_kma = json.loads(r_kma["body"])
        assert body_kma["weather_source"] == "kma_vilage_fcst"
        assert body_kma["weather"] == {"temp": 3.4, "rain": 0.5, "wind": 2.3, "humidity": 61.0}
    finally:
        mod.fetch_kma_weather_for_datetime = orig_fetch_kma

    print("\n=== 로컬 검증 통과 요약 ===")
    print("1) OPTIONS CORS 응답:", r_opt["statusCode"])
    print("2) 200 정상 응답 샘플:", json.dumps(body_ok, ensure_ascii=False, indent=2))
    print("3) 404 미등록 대여소 응답:", json.dumps(body_404, ensure_ascii=False))
    print("4) 400 입력 오류 응답:", r_400_missing["body"])
    print("5) 503 엔드포인트 미기동 응답:", r_503["body"])
    return 0


if __name__ == "__main__":
    sys.exit(run_tests())
