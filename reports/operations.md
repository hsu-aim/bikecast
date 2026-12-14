# 운영 증빙 · 비용 · 자원 정리

리전: 서울(`ap-northeast-2`) · 기준일: 2026-12-08

## 1. IAM 역할별 권한

모든 권한은 CloudFormation 스택 `bikecast-team`(`infra/team-setup.yaml`)으로 관리하고, 이름이 `bikecast-`로 시작하는 자원으로 범위를 제한했습니다.

| 주체 | 역할·정책 | 허용 작업 | 범위 |
|---|---|---|---|
| 팀원(사람) | 그룹 `bikecast-team` + `bikecast-team-policy` | S3 읽기·쓰기, SageMaker 학습·모델·엔드포인트 생성·삭제, DynamoDB 읽기·쓰기, Lambda 관리, API Gateway·EventBridge 규칙 관리, 시크릿 생성·값 덮어쓰기, 로그·지표·비용 조회 | `bikecast-*` 자원, 서울 리전 |
| Lambda 3종 | `bikecast-lambda-exec-role` | 로그 쓰기, `InvokeEndpoint`, DynamoDB 쓰기·조회, 외부 API 키(서울시·기상청) 읽기, S3 프로파일 읽기 | 엔드포인트 1개, 테이블 2개, 시크릿 `bikecast/*`, `processed/*` |
| SageMaker | `bikecast-sagemaker-exec-role` | S3 데이터·모델 읽기·쓰기, 학습 로그·지표, 내장 XGBoost 이미지 | 프로젝트 버킷, `/aws/sagemaker/*` 로그 |
| API Gateway | Lambda 리소스 기반 호출 허용 | `predict-api`, `get-forecasts` 호출 | `bikecast-api` 라우트 |
| EventBridge | Lambda 리소스 기반 호출 허용 | `batch-forecast` 호출 | 규칙 `bikecast-daily-batch` |
| 관리자 | 관리자 계정 | 스택·IAM 변경 | 템플릿 반영만 담당 |

- 팀원은 시크릿 값을 넣을 수만 있고 꺼내 볼 수 없습니다. 키 값은 Lambda 실행 역할만 읽습니다.
- `iam:PassRole`은 각 실행 역할을 해당 서비스(SageMaker, Lambda)에 넘길 때만 허용합니다.

## 2. CloudWatch 운영 지표 (12/7 종단 간 시험)

로그 그룹 `/aws/lambda/bikecast-predict-api`, `/aws/lambda/bikecast-get-forecasts`의 구조화 JSON 로그를 Logs Insights로 집계했습니다(12/7 13:09~15:19).

| 응답 | 요청 수 | 평균 지연 | p95 지연 | 의미 |
|---|---|---|---|---|
| 200 | 33 | 520ms | 1,872ms | 정상 예측·조회 |
| 404 | 6 | 230ms | 1,380ms | 대상 외 대여소(`99999`) |
| 503 | 3 | 2,389ms | 3,046ms | 엔드포인트를 끈 상태의 예측 요청 |
| 합계 | 42 | | | |

```
fields http_status, latency_ms
| filter ispresent(http_status)
| stats count(*) as requests, avg(latency_ms) as avg_ms, pct(latency_ms, 95) as p95_ms by http_status
```

- 42건 모두 설계한 응답 코드로 처리되었습니다.
- DynamoDB `bikecast-requests` 기록에서 `parked_source = seoul_realtime_api`, `weather_source = kma_ultra_srt_ncst`를 확인해 외부 API 두 개가 실제로 동작했음을 확인했습니다([evidence/operations/requests_sources.png](evidence/operations/requests_sources.png)).

## 3. 비용 (청구서 기준, 크레딧 차감 전)

| 항목 | 사용량 | 단가 | 금액 |
|---|---|---|---|
| SageMaker 학습 (`ml.g5.8xlarge`, 11월) | 0.085시간 | $3.76265/시간 | $0.32 |
| SageMaker 엔드포인트 (`ml.c6i.large`, 12월) | 0.658시간 | $0.115/시간 | $0.08 |
| Secrets Manager | 시크릿 1개(일할) | 월 $0.40 | $0.10 |
| Lambda · API Gateway · DynamoDB · S3 · CloudWatch | 프리티어 범위 | – | $0.00 |
| **합계** | | | **$0.50** |

- 예상 비용(약 $2~3)보다 적게 나왔고, 전액 프리티어 크레딧으로 처리되어 실제 청구액은 $0입니다. 크레딧 잔액 약 $178.
- 비용 통제: 멀티 모델 엔드포인트(인스턴스 1대), 시험 직후 `delete_endpoint.py`로 삭제, 월 $5 예산 알림(50%·100%).
- 증빙: [evidence/operations/bill_nov_sagemaker.png](evidence/operations/bill_nov_sagemaker.png), [bill_dec_sagemaker.png](evidence/operations/bill_dec_sagemaker.png), [credits.png](evidence/operations/credits.png).

## 4. 자원 정리 절차 (발표 후)

비용이 나가는 자원부터 지웁니다. 명령에는 `--region ap-northeast-2`를 붙입니다.

| 순서 | 자원 | 명령 | 확인 |
|---|---|---|---|
| 1 | 엔드포인트·구성·모델 | `python scripts/delete_endpoint.py` | `aws sagemaker list-endpoints` 결과 0개 |
| 2 | EventBridge 규칙 | `aws events remove-targets --rule bikecast-daily-batch --ids batch` → `aws events delete-rule --name bikecast-daily-batch` | `list-rules` 결과 없음 |
| 3 | API Gateway | `aws apigatewayv2 delete-api --api-id <API_ID>` | 호출 주소 접속 실패 |
| 4 | Lambda 3종 | `aws lambda delete-function --function-name <이름>` | `list-functions`에 `bikecast-` 없음 |
| 5 | 시크릿 | `aws secretsmanager delete-secret --secret-id bikecast/seoul-api-key --recovery-window-in-days 7` | 삭제 예정 상태 |
| 6 | S3 객체 | `aws s3 rm s3://<BUCKET>/ --recursive` | 목록 비어 있음 |
| 7 | 스택 `bikecast-team` | `aws cloudformation delete-stack --stack-name bikecast-team` (관리자) | `DELETE_COMPLETE` |
| 8 | S3 버킷(Retain)·로그 그룹 | 콘솔에서 버킷 비우기(이전 버전 포함) 후 삭제, `/aws/lambda/bikecast-*` 로그 그룹 삭제 (관리자) | 목록에 없음 |

- 버킷은 템플릿에서 `Retain`이고 버전 관리가 켜져 있어 스택을 지워도 남습니다.
- 최종 보고서에 필요한 모델 파일·`manifest.json`·증빙은 1단계 전에 로컬에 백업합니다.
- 다음 날 청구서에서 추가 비용이 0인지 확인합니다.
