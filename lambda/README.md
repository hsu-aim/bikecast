# BikeCast API 및 Lambda 명세

BikeCast 서빙 계층(API Gateway + AWS Lambda + SageMaker Multi-Model Endpoint + DynamoDB)의 입출력 계약과 운영 규칙을 정의합니다.

---

## 1. AWS 리소스 및 이름 규칙

`infra/team-setup.yaml`의 최소 권한 IAM 정책과 일치해야 하는 고정 이름 규칙입니다.

| 구분 | 리소스 / 이름 | 비고 |
|---|---|---|
| 리전 | `ap-northeast-2` (서울) | 전 리소스 동일 |
| 실시간 예측 Lambda | `bikecast-predict-api` | `bikecast-*` 접두사 필수 |
| 배치 조회 Lambda | `bikecast-get-forecasts` | `bikecast-*` 접두사 필수 |
| 배치 생성 Lambda | `bikecast-batch-forecast` | EventBridge `bikecast-*` 규칙 연결 |
| Lambda 실행 역할 | `bikecast-lambda-exec-role` | S3 `processed/*`, DynamoDB 2개 테이블, Endpoint 호출, Secrets Manager 읽기 |
| SageMaker 엔드포인트 | `bikecast-endpoint` | 멀티 모델 엔드포인트 (`h1`, `h2`, `h3` 통합) |
| 요청 이력 테이블 | `bikecast-requests` | PK: `request_id` (String) |
| 배치 예측 테이블 | `bikecast-forecasts` | PK: `station_id` (String), SK: `forecast_datetime` (String) |
| 외부 API 비밀값 | `bikecast/seoul-api-key`, `bikecast/kma-api-key` | AWS Secrets Manager (단일 시크릿 JSON 통합 저장 지원) |
| 대여소 프로파일 | `s3://<BUCKET>/processed/v1/station_profiles.json` | 성북구 81개 대여소 목록 및 시간대별 기준 피처 |

---

## 2. 공통 규칙 (CORS · 시간대 · 대여소 ID)

- **CORS 헤더**: 모든 응답(`200`, `4xx`, `5xx`, `OPTIONS`)에 아래 헤더를 포함합니다.
  - `Content-Type: application/json; charset=utf-8`
  - `Access-Control-Allow-Origin: *`
  - `Access-Control-Allow-Methods: GET,POST,OPTIONS`
  - `Access-Control-Allow-Headers: Content-Type`
- **시간대**: 모든 입출력 시각은 한국 표준시(`KST`, `UTC+09:00`) ISO-8601 문자열(`YYYY-MM-DDTHH:MM:SS+09:00`)을 기준으로 처리합니다.
- **대여소 ID 정규화**: `"1302"` 또는 `"01302"`처럼 숫자 문자열이 입력되면 5자리 zero-padding(`"01302"`)으로 정규화한 뒤 성북구 81개 대상 대여소 목록과 대조합니다. 목록에 없으면 즉시 `404`를 반환합니다.

---

## 3. 잔여 대수 수준(`level`) 구간 정의

수행계획서 기준에 따라 학습 데이터(`train`, 2025-07 ~ 2025-10, 238,328행)의 `parked_now` 분포(평균 `12.89`대, 중앙값 `9.0`대, 33분위수 `4.0`대, 67분위수 `15.0`대)를 기준으로 3단계를 정의합니다.

| `level` | 구간 (`predicted_bikes`) | 의미 (운영 기준) | 분포 근거 |
|---|---|---|---|
| `low` | `< 4.0` | 잔여 자전거 부족 (재배치 보충 필요, 0대 고갈 위험 포함) | 학습 데이터 하위 약 33% (`q33 = 4.0`) |
| `normal` | `4.0 <= 값 < 15.0` | 보통 | 학습 데이터 중위 구간 (`q33 ~ q67`) |
| `high` | `>= 15.0` | 여유 (거치 여유 충분) | 학습 데이터 상위 약 33% (`q67 = 15.0`) |

---

## 4. 엔드포인트 명세

### 4.1 실시간 잔여 대수 예측: `POST /predict`

요청 시각 기준 **1시간(`h1`), 2시간(`h2`), 3시간(`h3`) 뒤 예상 잔여 주차 대수**를 반환합니다.

#### 요청 Body (`application/json`)
```json
{
  "station_id": "01302",
  "datetime": "2026-11-29T18:00:00+09:00",
  "options": {
    "temp": 8.5,
    "rain": 0.0,
    "wind": 2.3,
    "humidity": 55.0,
    "parked_now": null
  }
}
```

| 필드 | 필수 | 타입 | 설명 및 기본값 |
|---|---|---|---|
| `station_id` | 필수 | `string` | 성북구 대여소 번호 (예: `"01302"` 또는 `"1302"`). 미등록 번호는 `404` |
| `datetime` | 선택 | `string` | 기준 시각(ISO-8601). 생략 시 서버 현재 시각(KST) |
| `options.temp` | 선택 | `number \| null` | 기온(°C). 생략/`null` 시 기상청 초단기실황·단기예보 API(성북구 격자 `61, 127`) 자동 조회, 장애 시 기본값(`10.0`) 폴백 |
| `options.rain` | 선택 | `number \| null` | 1시간 강수량(mm). 생략/`null` 시 기상청 API 자동 조회 (`"강수없음"` -> `0.0`, `"1mm 미만"` -> `0.5` 등 자동 변환), 장애 시 `0.0` |
| `options.wind` | 선택 | `number \| null` | 풍속(m/s). 생략/`null` 시 기상청 API 자동 조회, 장애 시 `2.0` |
| `options.humidity` | 선택 | `number \| null` | 습도(%). 생략/`null` 시 기상청 API 자동 조회, 장애 시 `60.0` |
| `options.parked_now` | 선택 | `number \| null` | 직접 지정 시 해당 현재 주차 대수로 시나리오 예측 수행 (`source="user_override"`). 생략/`null`이면 서울시 실시간 API 조회 (`source="seoul_realtime_api"`), API 미연결·장애 시 대여소 시간대 평균으로 대체 (`source="station_profile_fallback"`) |

#### 정상 응답 (`200 OK`)
```json
{
  "request_id": "req-20261129180000-a1b2c3d4",
  "station_id": "01302",
  "station_name": "한성대입구역 2번출구",
  "request_datetime": "2026-11-29T18:00:00+09:00",
  "parked_now": 4.0,
  "parked_source": "seoul_realtime_api",
  "weather": {
    "temp": 8.5,
    "rain": 0.0,
    "wind": 2.3,
    "humidity": 55.0
  },
  "weather_source": "kma_ultra_srt_ncst",
  "predictions": {
    "h1": {
      "horizon_h": 1,
      "target_datetime": "2026-11-29T19:00:00+09:00",
      "pred_delta": -0.8,
      "predicted_bikes": 3.2,
      "level": "low"
    },
    "h2": {
      "horizon_h": 2,
      "target_datetime": "2026-11-29T20:00:00+09:00",
      "pred_delta": -1.9,
      "predicted_bikes": 2.1,
      "level": "low"
    },
    "h3": {
      "horizon_h": 3,
      "target_datetime": "2026-11-29T21:00:00+09:00",
      "pred_delta": -2.4,
      "predicted_bikes": 1.6,
      "level": "low"
    }
  },
  "dataset_version": "v1",
  "model_version": "bikecast-h{1,2,3}-v1-20261128-1455",
  "latency_ms": 84,
  "error": null
}
```
- 예측식: `predicted_bikes = max(0.0, round(parked_now + pred_delta, 1))`
- SageMaker 호출 규격:
  - `EndpointName`: `bikecast-endpoint`
  - `TargetModel`: `bikecast-h{k}-<MODEL_STAMP>/output/model.tar.gz` (`k = 1, 2, 3`)
  - `ContentType`: `"text/csv"` (`data/processed/v1/meta.json`의 `horizons.h{k}.features` 24개 순서, 헤더·라벨 제외)

---

### 4.2 배치 참고 예측 조회: `GET /forecasts/{station_id}`

EventBridge 스케줄(또는 수동 배치 실행)로 사전 생성되어 `bikecast-forecasts` 테이블에 적재된 24시간 참고 예측 결과를 반환합니다. 배치 생성 시 목표 날짜가 단기예보 범위 내이면 기상청 단기예보 API(`getVilageFcst`)의 시간대별 예보값을 반영합니다.

#### 요청 파라미터
- **Path**: `station_id` (필수, 성북구 81개 외 대여소는 `404`)
- **Query**: `date` (선택, `YYYY-MM-DD` 형식. 지정 시 `forecast_datetime`이 해당 날짜로 시작하는 행만 조회하며, 생략 시 해당 대여소의 최신 배치 예측 목록을 반환)

#### 정상 응답 (`200 OK`)
```json
{
  "request_id": "req-20261129180500-f9e8d7c6",
  "station_id": "01302",
  "station_name": "한성대입구역 2번출구",
  "date": "2026-12-08",
  "count": 24,
  "forecast_type": "reference_batch",
  "batch_run_id": "batch-20261207150915-0ed7a7",
  "inference_source": "sagemaker_endpoint",
  "weather_source": "kma_vilage_fcst",
  "weather_summary": {
    "temp_min": 8.0,
    "temp_max": 10.0,
    "rain_max": 0.5,
    "wind_avg": 2.1,
    "humidity_avg": 83.5
  },
  "dataset_version": "v1",
  "model_version": "bikecast-h1-v1-20261128-1455",
  "items": [
    {
      "forecast_datetime": "2026-12-08T00:00:00+09:00",
      "predicted_bikes": 5.4,
      "level": "normal",
      "weather": {
        "temp": 8.0,
        "rain": 0.0,
        "wind": 2.0,
        "humidity": 80.0
      }
    }
  ],
  "latency_ms": 18,
  "error": null
}
```

---

### 4.3 오류 응답 규격 (`POST /predict`, `GET /forecasts/{station_id}` 공통)

오류 발생 시에도 `request_id`, `model_version`, `latency_ms`를 항상 포함하며, CloudWatch Logs와 `bikecast-requests` 테이블(실시간 예측의 경우)에 오류 기록을 남깁니다.

```json
{
  "request_id": "req-20261129180112-11223344",
  "station_id": "99999",
  "dataset_version": "v1",
  "model_version": "bikecast-h{1,2,3}-v1-20261128-1455",
  "latency_ms": 5,
  "error": {
    "code": "STATION_NOT_FOUND",
    "message": "성북구 대상 대여소가 아닙니다: 99999"
  }
}
```

| HTTP 상태 | `error.code` | 발생 조건 |
|---|---|---|
| `400` | `INVALID_REQUEST` | JSON 파싱 실패, `station_id` 누락, 잘못된 `datetime`·숫자 범위 입력 |
| `404` | `STATION_NOT_FOUND` | 성북구 81개 대상 대여소 목록에 없는 `station_id` 요청 (필수 시연 항목) |
| `503` | `ENDPOINT_UNAVAILABLE` | 비용 절감을 위해 `bikecast-endpoint`가 삭제·미기동 상태일 때 |
| `500` | `INTERNAL_ERROR` | 기타 예기치 못한 서버 내부 오류 |

---

## 5. DynamoDB 적재 및 CloudWatch 로그 규격

### 5.1 `bikecast-requests` 테이블 항목 (`POST /predict`)
- `request_id` (`S`, PK): 서버 생성 고유 ID
- `timestamp` (`S`): 요청 수신 시각 (ISO-8601 KST)
- `station_id` (`S`): 정규화된 대여소 번호 (미입력 시 `"UNKNOWN"`)
- `request_datetime` (`S`): 예측 기준 시각
- `status` (`S`): `"OK"` 또는 `"ERROR"`
- `http_status` (`N`): `200`, `400`, `404`, `503`, `500`
- `error_type` (`S`, 오류 시): `STATION_NOT_FOUND` 등 오류 코드
- `parked_now` (`N`, 성공 시), `parked_source` (`S`, 성공 시), `weather_source` (`S`, 성공 시)
- `options` (`M`, 실제 적용된 기상 수치), `predictions` (`M`, 성공 시)
- `dataset_version` (`S`), `model_version` (`S`), `latency_ms` (`N`)

### 5.2 `bikecast-forecasts` 테이블 항목 (배치 참고 예측)
- `station_id` (`S`, PK): 5자리 대여소 번호
- `forecast_datetime` (`S`, SK): 예측 목표 시각 (`YYYY-MM-DDTHH:MM:SS+09:00`)
- `predicted_bikes` (`N`), `level` (`S`)
- `weather` (`M`), `weather_source` (`S`), `inference_source` (`S`)
- `batch_run_id` (`S`), `dataset_version` (`S`), `model_version` (`S`), `created_at` (`S`)

### 5.3 CloudWatch Logs 구조화 로그 (단일 라인 JSON)
Lambda는 매 요청 종료 시 아래 형식의 한 줄 JSON을 표준 출력으로 남겨 CloudWatch Logs Insights에서 즉시 필터링할 수 있도록 합니다.
```json
{"timestamp":"2026-11-29T18:00:00+09:00","request_id":"req-20261129180000-a1b2c3d4","route":"POST /predict","station_id":"01302","status":"OK","http_status":200,"dataset_version":"v1","model_version":"bikecast-h{1,2,3}-v1-20261128-1455","error_type":null,"latency_ms":84}
```

---

## 6. Lambda 환경 변수 설정

| 변수명 | 예시 / 기본값 | 설명 |
|---|---|---|
| `BUCKET_NAME` | `<BUCKET>` (필수 지정) | 프로젝트 공용 S3 버킷 이름 |
| `DATASET_VERSION` | `v1` | `processed/<DATASET_VERSION>/station_profiles.json` 참조 |
| `MODEL_STAMP` | `v1-20261128-1455` | 멀티 모델 `TargetModel` 스탬프 |
| `ENDPOINT_NAME` | `bikecast-endpoint` | SageMaker 멀티 모델 엔드포인트 이름 |
| `REQUESTS_TABLE` | `bikecast-requests` | 실시간 요청 기록 DynamoDB 테이블 |
| `FORECASTS_TABLE` | `bikecast-forecasts` | 배치 예측 조회 DynamoDB 테이블 |
| `SEOUL_SECRET_ID` | `bikecast/seoul-api-key` | 서울시 실시간 따릉이 API 키(및 통합 JSON 내 `kma_api_key`) 시크릿 이름 |
| `KMA_SECRET_ID` | `bikecast/kma-api-key` | 기상청 단기예보 API 인증키 전용 시크릿 이름 (선택) |
| `KMA_NX`, `KMA_NY` | `61`, `127` | 기상청 단기예보 격자 좌표 (서울특별시 성북구 기준) |

---

## 7. 프로파일 업로드 · 로컬 시험 · 패키징 절차

```bash
# 1) 성북구 81개 대여소 프로파일 생성 및 S3 업로드
python3 scripts/build_station_profiles.py data/processed/v1
aws s3 cp data/processed/v1/station_profiles.json s3://<BUCKET>/processed/v1/station_profiles.json

# 2) 과금 없는 로컬 정상·오류(200/400/404/503/CORS) 단위 시험
python3 scripts/test_predict_api_local.py
python3 scripts/test_forecasts_local.py

# 3) AWS Lambda 업로드용 ZIP 생성 (외부 패키지 불필요)
zip -j predict_api.zip lambda/predict_api/lambda_function.py
zip -j get_forecasts.zip lambda/get_forecasts/lambda_function.py
zip -j batch_forecast.zip lambda/batch_forecast/lambda_function.py
```

