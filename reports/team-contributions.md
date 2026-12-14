# 팀원별 수행 실적 및 산출물 명세

팀명: **따르릉** (이승우 · 정한솔)

## 1. 역할 분담 및 주요 산출물

| 이름 | 담당 영역 | 실제 수행 작업 | 주요 산출물 |
|---|---|---|---|
| **이승우** | 데이터 엔지니어링 · 클라우드 인프라 · 배포 자동화 | - 서울 열린데이터광장 3종 + 기상청 ASOS 병합 및 개인정보 열 삭제, 성북구 81개소 시계열 데이터셋(`v1`, 355,965행) 구축<br>- CloudFormation 공용 스택(`bikecast-team`), 최소 권한 IAM 역할·그룹 정책, 월 `$5` 예산 알림 설계·배포<br>- SageMaker 멀티 모델 엔드포인트 배포·워밍업 검증 및 즉시 삭제 자동화 스크립트 구현<br>- API Gateway 라우팅, EventBridge 배치 규칙(`DISABLED`), Secrets Manager 구성 및 인프라 문서화 | `scripts/filter_seongbuk.py`<br>`scripts/build_dataset_v1.py`<br>`scripts/prepare_data.py`<br>`infra/team-setup.yaml`<br>`scripts/deploy_endpoint.py`<br>`scripts/delete_endpoint.py`<br>`reports/data-pipeline.md`<br>`reports/infra-setup.md` |
| **정한솔** | AI 모델 학습/평가 · 서버리스 서빙 API · 외부 API 연동 · Web UI | - SageMaker 내장 XGBoost `h1~h3` 학습(쿼터 제한 대응 `ml.g5.8xlarge` 전환)·로컬 대체 학습 및 12월 테스트 정량 평가(`MAE`/`RMSE`/고갈 재현율)<br>- 서빙용 대여소 프로파일 추출 및 실시간·배치(`1,944`건 단일 추론)·조회 Lambda 3종 구현, 다중 행 배치 응답 파싱 해결<br>- 서울시 실시간 따릉이 API 및 기상청 단기예보 API(초단기실황·단기예보) 실시간/배치 연동 및 과금 없는 로컬 테스트 구현<br>- 정적 Web UI 대시보드 개발, 정상(`200`)·오류(`404`/`503`) 시연 검증, CloudWatch `42`건 운영 지표·실제 청구 비용(`$0.50`) 및 자원 정리 문서화 | `scripts/train_sagemaker.py`<br>`scripts/train_local_upload.py`<br>`scripts/evaluate.py`<br>`scripts/build_station_profiles.py`<br>`lambda/predict_api/*`<br>`lambda/batch_forecast/*`<br>`lambda/get_forecasts/*`<br>`scripts/test_*_local.py`<br>`web/*`, `README.md`<br>`reports/model-evaluation.md`<br>`reports/operations.md` |

## 2. 단계별 GitHub Pull Request 협업 이력

| PR / 브랜치 | 담당 | 반영 내용 요약 |
|---|---|---|
| `PR #1` (`feat/deploy-scripts`) | 이승우 | 데이터셋 `v1` 생성 스크립트 및 멀티 모델 엔드포인트 배포·삭제 자동화 |
| `PR #2` (`feature/training-reproducibility`) | 정한솔 · 이승우 | CloudFormation 템플릿 버전 관리, 학습 재현성 및 로컬 대체 학습 경로 추가 |
| `PR #3 ~ #5` (`feature/predict-api`, `forecasts-api`) | 정한솔 | API 계약 명세화, 대여소 프로파일 추출, 실시간·배치·조회 Lambda 3종 및 로컬 단위·통합 테스트 |
| `PR #6 ~ #8` (`feature/web-ui`, `station-names`) | 정한솔 | 정적 Web UI 대시보드, 성북구 81개 한글 대여소 매핑, RMSE 평가 지표 확장 및 README 작성 |
| `PR #9` (`feature/kma-weather-and-ui`) | 정한솔 | 기상청 단기예보 API 실시간·배치 연동, XGBoost 다중 행 대괄호 파싱 수정, Web UI `참고 예측` 개선 |
| `PR #10` (`seungwoo/infra-docs`) | 이승우 · 정한솔 | 데이터·인프라 구축 기록, `12/7` 종단 간 시험 `42`건 CloudWatch 집계, 실제 청구 비용(`$0.50`) 및 자원 정리 절차 증빙 |
