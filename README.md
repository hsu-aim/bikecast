# BikeCast - 성북구 공공자전거(따릉이) 잔여 대수 예측 서비스

> 클라우드컴퓨팅 학기 프로젝트 (팀 **따르릉**: 이승우 · 정한솔)

**BikeCast**는 서울시 성북구 81개 공공자전거 대여소를 대상으로 시간대·요일·기상 조건과 이용 이력을 결합하여 **1~3시간 뒤 실시간 예상 잔여 주차 대수**와 **다음 날 24시간 시간대별 사전 배치 참고 예측**을 제공하는 AWS 기반 서버리스 AI 예측 서비스입니다.

- **운영자(재배치 담당)**: 고갈 위험(`low < 4대`) 대여소를 사전에 파악하여 보충 우선순위 판단에 활용합니다.
- **일반 이용자**: 목표 시각의 대여소별 예상 잔여 자전거 수준(`low` / `normal` / `high`)을 사전에 조회합니다.

---

## 1. 시스템 아키텍처

모든 클라우드 리소스는 **AWS 서울 리전(`ap-northeast-2`)** 에 배포되며, 실시간 추론 경로와 일일 배치 조회 경로를 분리하여 운영합니다.

```mermaid
flowchart LR
    UI["Web UI (web/)"] -->|"POST /predict"| APIGW["API Gateway"]
    UI -->|"GET /forecasts/{station_id}"| APIGW

    APIGW --> PredictFn["Lambda: bikecast-predict-api"]
    APIGW --> GetFn["Lambda: bikecast-get-forecasts"]

    EB["EventBridge Schedule"] --> BatchFn["Lambda: bikecast-batch-forecast"]

    PredictFn -->|"TargetModel h1, h2, h3"| MME["SageMaker Multi-Model Endpoint (bikecast-endpoint)"]
    BatchFn -->|"Batch CSV (h1)"| MME

    PredictFn -->|"실시간 거치 대수"| SeoulAPI["서울 열린데이터광장 API"]
    PredictFn -->|"초단기실황·단기예보"| KmaAPI["기상청 단기예보 API (성북구 61,127)"]
    BatchFn -->|"시간대별 단기예보"| KmaAPI
    PredictFn -->|"API Key 조회"| SM["Secrets Manager"]
    BatchFn -->|"API Key 조회"| SM
    PredictFn -->|"프로파일 캐시"| S3["Amazon S3 (raw / processed / models)"]
    BatchFn --> S3
    GetFn --> S3
    MME --> S3

    PredictFn -->|"요청 및 오류 기록"| ReqDDB["DynamoDB: bikecast-requests"]
    BatchFn -->|"24시간 예측 적재"| FcDDB["DynamoDB: bikecast-forecasts"]
    GetFn -->|"파티션+정렬키 Query"| FcDDB

    PredictFn --> CW["CloudWatch Logs & Metrics"]
    BatchFn --> CW
    GetFn --> CW
```

---

## 2. 데이터셋 및 AI 모델

### 2.1 데이터 구성 및 분할 (`dataset_version = v1`)
- **대상 범위**: 서울시 성북구 81개 따릉이 대여소, 2025년 하반기(2025.07 ~ 2025.12, 1시간 단위 격자)
- **원천 데이터**: 서울 열린데이터광장 공공자전거 시간대별 대여가능 수량·이용정보, 기상청 ASOS 서울(108) 시간별 관측자료 (개인식별정보 미포함)
- **시간 순서 분할 (총 355,965행)**:
  - **Train**: 2025-07 ~ 2025-10 (`238,328`행)
  - **Validation**: 2025-11 (`57,940`행, 조기 종료 기준)
  - **Test**: 2025-12 (`59,697`행, 최종 성능 보고 구간)

### 2.2 피처 설계 및 미래 정보 누출(Leakage) 방지
- **예측 대상**: `delta_hk = y_hk - parked_now` (`k = 1, 2, 3`시간 뒤 변화량 학습 후 `max(0, parked_now + pred_delta)` 복원)
- **입력 피처 (24개)**:
  - 현재 및 과거 주차 대수(`parked_now`, `parked_lag1~3`, `parked_chg_1h`, `parked_chg_3h`, `parked_mean_24h`)
  - 완료된 과거 구간 대여량(`rentals_lag1`, `rentals_last3h`, `rentals_24h`, `abs_chg_7d`) — 요청 시각 `t`의 미완료 구간 대여량은 제외
  - 달력·공휴일 피처(`hour`, `dow`, `is_weekend`, `is_holiday`, `target_hour_hk`, `target_holiday_hk`)
  - 요청 시점 기상 관측·예보·시나리오(`temp`, `rain`, `wind`, `humidity` — 미지정 시 기상청 초단기실황·단기예보 API 자동 조회)
  - 대여소 고유 특성(`station_code`, `Train` 구간에서만 산출한 `station_mean_parked`, 목표 시각 168시간 전 `parked_lastweek_hk`)
- **잔여 수준(`level`) 구간 정의**: `Train` 데이터 분포 분위수(`q33 = 4.0`, 중앙값 `9.0`, `q67 = 15.0`) 기준
  - `low` (`< 4.0`대): 부족 (재배치 보충 필요)
  - `normal` (`4.0 ~ 15.0`대 미만): 보통
  - `high` (`>= 15.0`대): 여유

### 2.3 테스트 구간(2025-12) 평가 결과
SageMaker 내장 XGBoost(`1.7-1`, `reg:absoluteerror`)로 학습한 `bikecast-h{1,2,3}-v1-20261128-1455` 모델의 12월 테스트(`59,697`행) 성적입니다.

| 예측 시점 | 모델 MAE | 모델 RMSE | 전주 동시간대 MAE / RMSE | 전주 기준선 대비 MAE 개선율 | 현재값 유지 MAE / RMSE | 0대 고갈 재현율 (`zero_recall`) |
|---|---:|---:|---:|---:|---:|---:|
| **+1시간 (`h1`)** | **0.771** | **1.576** | 5.827 / 8.025 | **86.77%** | 0.767 / 1.578 | **84.3%** |
| **+2시간 (`h2`)** | **1.215** | **2.119** | 5.823 / 8.019 | **79.13%** | 1.196 / 2.257 | **70.0%** |
| **+3시간 (`h3`)** | **1.490** | **2.511** | 5.818 / 8.013 | **74.39%** | 1.546 / 2.777 | **59.8%** |

- **성능 분석**: 수행계획서 기준선인 전주 동시간대(`parked_lastweek`) 대비 전 구간에서 **74.4% ~ 86.8%의 MAE 감소**(목표 15% 이상 대폭 달성)를 기록했습니다. 겨울철(12월) 특성상 1~2시간 내 변동이 0인 정체 시간대가 많아 단순 현재값 유지(`persistence`)의 평균 절대 오차도 낮게 나타나지만, 급격한 유출입이 발생하는 시간대의 큰 오차를 반영하는 **RMSE 기준으로는 `h1`, `h2`, `h3` 전 구간에서 모델이 현재값 유지 기준선보다 낮은 오차**를 보이며, 3시간 뒤(`h3`)에서는 MAE와 RMSE 모두 현재값 유지 기준선을 앞섭니다.

---

## 3. 클라우드 보안 · 운영 · 비용 설계

- **최소 권한 IAM 분리 (`infra/team-setup.yaml`)**:
  - `bikecast-sagemaker-exec-role`: 프로젝트 전용 S3 버킷과 SageMaker 로그/ECR 이미지만 접근 허용
  - `bikecast-lambda-exec-role`: `bikecast-endpoint` 추론 호출, 지정된 DynamoDB 2개 테이블(`bikecast-requests`, `bikecast-forecasts`), S3 `processed/*` 읽기, `bikecast/*` 비밀값(서울시·기상청 API 키) 조회만 허용
- **비밀정보 보호**: AWS 자격 증명과 서울시 Open API·기상청 단기예보 API 인증키는 저장소에 포함하지 않으며, 런타임에 AWS Secrets Manager에서 로드합니다.
- **멀티 모델 엔드포인트(MME) 기반 비용 절감**: `h1`, `h2`, `h3` 세 모델을 엔드포인트 3개로 띄우는 대신 `bikecast-endpoint` 단일 인스턴스에 통합 배포하여 시간당 서빙 비용을 **1/3로 절감**하고, 시연·시험 종료 직후 `scripts/delete_endpoint.py`로 즉시 삭제합니다. AWS Budgets 월 예산 임계치 알림(50%, 100%)을 함께 적용합니다.
- **버전 추적 및 관측성**: 모든 API 요청과 오류(`404 STATION_NOT_FOUND` 포함)에 서버 생성 `request_id`, `dataset_version`, `model_version`, `latency_ms`를 부여해 DynamoDB와 CloudWatch 단일 라인 JSON 로그에 동일하게 남깁니다.
- **실측 운영 지표 및 실제 청구 비용 (`2026-12-08` 기준)**: 종단 간 통합 시험 `42`건(`200` 정상 `33`건, `404` 미등록 `6`건, `503` 엔드포인트 미기동 `3`건) 모두 설계한 응답 코드로 처리되었으며, 전체 프로젝트 AWS 사용 금액은 **`$0.50`**(학습 `$0.32` · 엔드포인트 `$0.08` · Secrets Manager `$0.10`, 프리티어 크레딧 차감 실청구액 **`$0`**)으로 확인되었습니다. 상세 증빙과 발표 후 자원 정리 절차는 [reports/operations.md](reports/operations.md)에 정리되어 있습니다.

---

## 4. 저장소 구조

```text
bikecast/
├── infra/
│   └── team-setup.yaml              # CloudFormation 공용 인프라 템플릿 (S3, DynamoDB, IAM, Budget)
├── scripts/
│   ├── filter_seongbuk.py           # 원본 이용이력에서 성북구 81개 대여소 추출
│   ├── build_dataset_v1.py          # 시간 격자 집계 및 누출 방지 피처·타겟 생성
│   ├── prepare_data.py              # 기상 결합 및 SageMaker 학습/검증/테스트 CSV 분할
│   ├── build_station_profiles.py    # 서빙용 대여소 프로파일(station_profiles.json) 추출
│   ├── local_baseline.py            # 로컬 기준 성능 검증
│   ├── train_sagemaker.py           # SageMaker 내장 XGBoost 학습 작업 실행 (h1~h3)
│   ├── train_local_upload.py        # 학습 할당량 제한 대비 로컬 동일 설정 학습·S3 업로드 대체 경로
│   ├── evaluate.py                  # 테스트 구간 평가(MAE, RMSE, 기준선 비교) 및 manifest 생성
│   ├── deploy_endpoint.py           # 멀티 모델 엔드포인트 배포, 워밍업 호출 검증, 증빙 기록
│   ├── delete_endpoint.py           # 과금 방지를 위한 엔드포인트·설정·모델 일괄 정리 및 증빙 기록
│   ├── test_predict_api_local.py    # 실시간 예측 Lambda 과금 없는 로컬 단위 시험
│   └── test_forecasts_local.py      # 배치 생성·조회 Lambda 과금 없는 로컬 통합 시험
├── lambda/
│   ├── README.md                    # API 입출력 계약, 오류 코드, DynamoDB/로그 상세 명세
│   ├── predict_api/lambda_function.py     # POST /predict 핸들러 (bikecast-predict-api)
│   ├── get_forecasts/lambda_function.py   # GET /forecasts/{station_id} 핸들러 (bikecast-get-forecasts)
│   └── batch_forecast/lambda_function.py  # 일일 24시간 배치 예측 적재 핸들러 (bikecast-batch-forecast)
├── web/
│   ├── README.md                    # Web UI 실행 및 시연 가이드
│   ├── index.html                   # 실시간·배치 예측 대시보드 화면
│   ├── styles.css                   # 대시보드 스타일
│   ├── stations.js                  # 성북구 81개 대여소 목록 및 시간대 기준치
│   └── app.js                       # API Gateway 연동 및 오프라인 데모 시뮬레이션 로직
├── reports/
│   ├── data-pipeline.md             # 데이터 수집·전처리 및 누출 방지 설계 기록
│   ├── model-evaluation.md          # 2025-12 테스트 정량 평가 및 실배포 기상 반응 검증
│   ├── infra-setup.md               # API Gateway · EventBridge · Secrets · MME 배포 기록
│   ├── operations.md                # IAM 권한 · CloudWatch 42건 운영 지표 · 실제 비용($0.50) · 자원 정리
│   ├── team-contributions.md        # 팀원별 수행 실적 및 PR 협업 이력
│   └── evidence/                    # 청구서 · 크레딧 · 외부 API 적재 · 엔드포인트 삭제 캡처 증빙
└── submission/
    ├── BikeCast_최종발표자료.pptx     # 기말 최종 발표 슬라이드 (11장)
    ├── BikeCast_시스템구성도.png      # 최종 AWS 시스템 아키텍처 구성도 이미지
    ├── BikeCast_최종시스템구성도.pdf  # 최종 시스템 구성도 및 서비스별 역할 명세서 (PDF)
    ├── BikeCast_AI품질평가결과.pdf    # AI 모델 품질 평가 결과 보고서 (PDF)
    ├── BikeCast_팀원별수행실적.pdf    # 팀원별 수행 실적 및 산출물 명세서 (PDF)
    └── BikeCast_백업시연영상.mp4      # 실제 서비스 및 AWS 콘솔 증빙 백업 시연 영상 (2분 15초)
```

### 문서 및 최종 제출 산출물 바로가기
- **기술·운영 상세 문서**:
  - 데이터 전처리 파이프라인: [reports/data-pipeline.md](reports/data-pipeline.md)
  - AI 모델 품질 평가 보고서: [reports/model-evaluation.md](reports/model-evaluation.md)
  - 배포 인프라 구성 기록: [reports/infra-setup.md](reports/infra-setup.md)
  - 운영 증빙 · 실제 비용(`$0.50`) · 자원 정리 절차: [reports/operations.md](reports/operations.md)
  - 팀원별 수행 실적 명세: [reports/team-contributions.md](reports/team-contributions.md)
  - 상세 API 스키마 및 Web UI 안내: [lambda/README.md](lambda/README.md) · [web/README.md](web/README.md)
- **기말 최종 제출 파일 (`submission/`)**:
  - 최종 발표 자료(PPTX): [submission/BikeCast_최종발표자료.pptx](submission/BikeCast_최종발표자료.pptx)
  - 최종 시스템 구성도(PNG / PDF): [submission/BikeCast_시스템구성도.png](submission/BikeCast_시스템구성도.png) · [submission/BikeCast_최종시스템구성도.pdf](submission/BikeCast_최종시스템구성도.pdf)
  - AI 품질 평가 결과(PDF): [submission/BikeCast_AI품질평가결과.pdf](submission/BikeCast_AI품질평가결과.pdf)
  - 팀원별 수행 실적(PDF): [submission/BikeCast_팀원별수행실적.pdf](submission/BikeCast_팀원별수행실적.pdf)
  - 백업 시연 영상(MP4): [submission/BikeCast_백업시연영상.mp4](submission/BikeCast_백업시연영상.mp4)

---

## 5. 재현 및 실행 순서

### 5.1 데이터 전처리 및 S3 업로드
```bash
pip install pandas xgboost boto3

# 1) 학습용 데이터셋 분할 및 대여소 서빙 프로파일 생성
python scripts/prepare_data.py raw/seongbuk_parked_202507_202512.csv raw/OBS_ASOS_TIM.csv data/processed/v1
python3 scripts/build_station_profiles.py data/processed/v1

# 2) S3 업로드
aws s3 cp raw/ s3://<BUCKET>/raw/2025H2/ --recursive
aws s3 cp data/processed/v1/ s3://<BUCKET>/processed/v1/ --recursive
```

### 5.2 모델 학습 및 테스트 평가
```bash
# SageMaker 학습 (h1, h2, h3 순차 실행)
python scripts/train_sagemaker.py <BUCKET> arn:aws:iam::<ACCOUNT_ID>:role/bikecast-sagemaker-exec-role v1 ml.g5.8xlarge

# (대체 경로) 할당량 제한 시 로컬 동일 하이퍼파라미터 학습 후 S3 업로드
python scripts/train_local_upload.py data/processed/v1 <BUCKET> v1

# 모델 아티팩트 다운로드 및 2025-12 테스트 평가(MAE, RMSE, manifest 생성)
aws s3 cp s3://<BUCKET>/models/<JOB_NAME>/output/model.tar.gz .
python scripts/evaluate.py model.tar.gz data/processed/v1 1 <JOB_NAME> v1
aws s3 cp manifest_h1.json s3://<BUCKET>/models/<JOB_NAME>/manifest.json
```

### 5.3 서빙 엔드포인트 및 Lambda 배포 · 로컬 시험
```bash
# 과금 없는 Lambda 로컬 정상·오류(200/400/404/503/CORS) 단위 시험
python3 scripts/test_predict_api_local.py
python3 scripts/test_forecasts_local.py

# Lambda 업로드용 ZIP 패키징 (외부 레이어 불필요)
zip -j predict_api.zip lambda/predict_api/lambda_function.py
zip -j get_forecasts.zip lambda/get_forecasts/lambda_function.py
zip -j batch_forecast.zip lambda/batch_forecast/lambda_function.py

# 시연·시험 시 멀티 모델 엔드포인트 배포 및 종료 직후 즉시 삭제
python scripts/deploy_endpoint.py <BUCKET> arn:aws:iam::<ACCOUNT_ID>:role/bikecast-sagemaker-exec-role v1-20261128-1455
python scripts/delete_endpoint.py
```

### 5.4 Web UI 실행 (GitHub Pages 또는 로컬 서버)
- **GitHub Pages 배포 주소**: https://hsu-aim.github.io/bikecast/ (접속 후 상단에 API Gateway URL 입력, 미입력 시 데모 시뮬레이션 동작)
```bash
# 로컬에서 직접 실행할 경우
python3 -m http.server 8000 -d web
# 브라우저에서 http://localhost:8000 접속
```

---

## 6. 팀원 및 역할 분담

| 이름 | 담당 영역 | 주요 수행 내용 |
|---|---|---|
| **정한솔** | AI · API · Web UI | XGBoost `h1~h3` 모델 학습·평가(`MAE`/`RMSE`), API 계약 정의, 실시간·배치 Lambda 및 서울시·기상청 API 연동, Web UI 대시보드, 정상·오류(`404`) 시연 검증 및 운영 지표·비용 문서화 |
| **이승우** | 데이터 · 클라우드 · 운영 | 성북구 데이터셋(`v1`) 구축, CloudFormation 공용 인프라·최소 권한 IAM 설계, 멀티 모델 엔드포인트 배포·자원 삭제 자동화, API Gateway·EventBridge·Secrets Manager 구성 |
