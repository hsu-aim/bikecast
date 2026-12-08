# 배포 인프라 구성 기록 (API Gateway · EventBridge · Secrets Manager · SageMaker 엔드포인트)

작성: 이승우 · 리전: 서울(`ap-northeast-2`)

공용 자원(S3, DynamoDB, 실행 역할, 팀 정책, 예산)은 `infra/team-setup.yaml` 스택으로 만들고, 그 위에 서비스를 연결하는 자원은 아래 순서로 구성했습니다. 계정 ID는 `<ACCOUNT_ID>`로 표기합니다.

## 1. 권한 추가분 (`infra/team-setup.yaml`에 병합됨)

팀원 계정은 최소 권한이라 IAM·스택을 고칠 수 없습니다. 그래서 필요한 권한을 템플릿 추가분(`lambda-apigw-addition.yaml`)으로 작성하고, 관리자 계정이 스택에 반영했습니다(PR로 병합 완료).

| 추가한 권한 | 이유 |
|---|---|
| `bikecast-lambda-exec-role` | Lambda가 엔드포인트 호출, DynamoDB 2개 테이블, S3 `processed/*`, `bikecast/*` 시크릿만 쓰도록 제한 |
| 팀원 `iam:PassRole` (Lambda 역할 → lambda.amazonaws.com 한정) | Lambda 함수 생성 시 실행 역할을 지정하기 위해 |
| 팀원 API Gateway (서울 리전 한정) | API Gateway ARN에는 API 이름이 없어 이름 제한이 불가능 → 리전으로 제한 |
| 팀원 EventBridge (`rule/bikecast-*` 한정) | 배치 규칙 생성·비활성화 |
| 팀원 Secrets Manager (`bikecast/*`, 값 조회 권한 없음) | 키를 넣을 수만 있고 꺼내 볼 수는 없게 |

## 2. 서울시·기상청 API 키 (Secrets Manager)

- 시크릿 이름: `bikecast/seoul-api-key`
- 값 형식: `{"api_key": "<서울시 키>", "kma_key": "<기상청 Decoding 키>"}` (두 키를 한 시크릿에 JSON으로 보관)
- 팀원 계정에는 값 조회 권한이 없어 콘솔 편집이 막히므로, 값은 CLI로 덮어씁니다. 키를 담은 임시 파일은 실행 직후 삭제합니다.

```powershell
notepad secret.json   # {"api_key": "...", "kma_key": "..."} 입력 후 저장
aws secretsmanager put-secret-value --secret-id bikecast/seoul-api-key --secret-string file://secret.json --region ap-northeast-2 --profile bikecast
del secret.json
```

## 3. API Gateway (HTTP API `bikecast-api`)

| 항목 | 값 |
|---|---|
| 유형 | HTTP API, 스테이지 `$default`(자동 배포) |
| 라우트 | `POST /predict` → `bikecast-predict-api`, `GET /forecasts/{station_id}` → `bikecast-get-forecasts` |
| CORS | Origin `*`, Headers `content-type`, Methods `GET, POST, OPTIONS` |
| 호출 주소 | `https://<API_ID>.execute-api.ap-northeast-2.amazonaws.com` |

콘솔에서 만들었으며, 같은 구성을 CLI로 재현하면 다음과 같습니다.

```bash
aws apigatewayv2 create-api --name bikecast-api --protocol-type HTTP \
  --cors-configuration AllowOrigins="*",AllowHeaders="content-type",AllowMethods="GET,POST,OPTIONS"
# 라우트마다 Lambda 프록시 통합을 만들고 연결
aws apigatewayv2 create-integration --api-id <API_ID> --integration-type AWS_PROXY \
  --integration-uri arn:aws:lambda:ap-northeast-2:<ACCOUNT_ID>:function:bikecast-predict-api --payload-format-version 2.0
aws apigatewayv2 create-route --api-id <API_ID> --route-key "POST /predict" --target integrations/<INTEGRATION_ID>
aws apigatewayv2 create-stage --api-id <API_ID> --stage-name '$default' --auto-deploy
# API Gateway가 Lambda를 호출할 수 있게 허용
aws lambda add-permission --function-name bikecast-predict-api --statement-id apigw-predict \
  --action lambda:InvokeFunction --principal apigateway.amazonaws.com \
  --source-arn "arn:aws:execute-api:ap-northeast-2:<ACCOUNT_ID>:<API_ID>/*/*/predict"
```

배포 주소에서 확인한 응답: `GET /forecasts/99999` → 404, `POST /predict`(99999) → 404, `GET /forecasts/01302` → 200, 엔드포인트가 꺼진 상태의 `POST /predict` → 503.

## 4. EventBridge 배치 규칙

콘솔에서는 이벤트 버스 목록 조회 권한이 없고 일정 규칙 메뉴가 없어, 팀 정책이 허용하는 CLI로 만들었습니다.

```bash
aws events put-rule --name bikecast-daily-batch --schedule-expression "cron(30 14 * * ? *)" \
  --state DISABLED --region ap-northeast-2 --profile bikecast        # 매일 23:30 KST
aws lambda add-permission --function-name bikecast-batch-forecast --statement-id eventbridge-daily \
  --action lambda:InvokeFunction --principal events.amazonaws.com \
  --source-arn arn:aws:events:ap-northeast-2:<ACCOUNT_ID>:rule/bikecast-daily-batch
aws events put-targets --rule bikecast-daily-batch \
  --targets "Id"="batch","Arn"="arn:aws:lambda:ap-northeast-2:<ACCOUNT_ID>:function:bikecast-batch-forecast"
```

- 평소에는 **DISABLED**로 둡니다. 엔드포인트가 꺼져 있을 때 배치가 돌면 실패만 쌓이기 때문입니다.
- 12/8 확인: 규칙 `DISABLED`, `cron(30 14 * * ? *)`, 대상 `bikecast-batch-forecast` (`reports/evidence/seungwoo/endpoint_deleted_rule.png`).

## 5. SageMaker 멀티 모델 엔드포인트

- `scripts/deploy_endpoint.py`: h1·h2·h3 모델 3개를 엔드포인트 `bikecast-endpoint`(ml.c6i.large) 하나에 올리고 정상 호출까지 확인합니다. 인스턴스 1대로 서빙 비용을 1/3로 줄입니다.
- `scripts/delete_endpoint.py`: 엔드포인트·엔드포인트 구성·모델을 한 번에 지우고 삭제 기록 JSON을 남깁니다.
- 12/7 종단 간 시험 후 삭제했고, 12/8 확인 결과 엔드포인트 0개입니다.
