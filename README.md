# BikeCast – 따릉이 잔여 대수 예측 (팀 따르릉)

## 데이터
| 파일 | 내용 | S3 위치 |
|---|---|---|
| seongbuk_parked_202507_202512.csv | 성북구 81개 대여소, 시간별 주차·대여 특징과 1~3시간 뒤 타겟 | s3://<BUCKET>/raw/2025H2/ |
| OBS_ASOS_TIM_*.csv | 기상청 ASOS 서울(108) 시간별 관측 | s3://<BUCKET>/raw/2025H2/ |

분할: train 7~10월 / validation 11월 / test 12월 (시간 순서)

## 실행 순서
```bash
pip install pandas xgboost boto3
# 1) 전처리 (로컬에서 실행, 수 초)
python scripts/prepare_data.py raw/seongbuk_parked_202507_202512.csv raw/OBS_ASOS_TIM.csv data/processed/v1
# 2) (선택) 로컬 기준 성능 확인
python scripts/local_baseline.py data/processed/v1
# 3) S3 업로드
aws s3 cp raw/ s3://<BUCKET>/raw/2025H2/ --recursive
aws s3 cp data/processed/v1/ s3://<BUCKET>/processed/v1/ --recursive
# 4) SageMaker 학습 (h1, h2, h3 세 개 Job, 할당량 1대라 순서대로)
#    이 계정은 ml.m5.large 학습 할당량이 0 → 할당량이 있는 온디맨드 GPU로 학습 (v1 모델은 ml.g5.8xlarge)
python scripts/train_sagemaker.py <BUCKET> arn:aws:iam::<ACCOUNT_ID>:role/bikecast-sagemaker-exec-role v1 ml.g5.8xlarge
#    (대체 경로) SageMaker 학습이 막히면 같은 설정으로 로컬 학습 후 S3에 업로드
python scripts/train_local_upload.py data/processed/v1 <BUCKET> v1
# 5) 모델 내려받아 테스트 평가 + manifest 생성
aws s3 cp s3://<BUCKET>/models/<JOB_NAME>/output/model.tar.gz .
python scripts/evaluate.py model.tar.gz data/processed/v1 1 <JOB_NAME> v1
aws s3 cp manifest_h1.json s3://<BUCKET>/models/<JOB_NAME>/manifest.json
```

## 모델 정의
- 예측 대상: `delta_hk` = k시간 뒤 주차 대수 − 현재 주차 대수 → 최종값 = 현재 + 예측(0 미만은 0)
- 특징: 현재·과거 주차 대수, 최근 대여량, 시간·요일·공휴일, 요청 시점 기상, 대여소 평균, 최근 24시간·7일 활동량, 지난주 같은 시간 주차 대수
- 미래 정보 누출 방지: 모든 특징은 요청 시점까지의 값만 사용

## 버전 규칙
- dataset_version: processed/v{n} (전처리 코드나 원본이 바뀌면 n 증가)
- model_version: SageMaker Training Job 이름 (bikecast-h{k}-v{n}-YYYYMMDD-HHMM)
- 각 모델 폴더의 manifest.json에 데이터 버전, 모델 해시, Git 커밋, 테스트 지표 기록

## 비밀정보
AWS 키는 저장소에 올리지 않습니다. 각자 `aws configure sso` 또는 `aws configure`로 로컬에 설정합니다.
