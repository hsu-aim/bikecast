# BikeCast Web UI

성북구 81개 따릉이 대여소의 **실시간 1~3시간 잔여 대수 예측(`POST /predict`, 서울시 실시간 따릉이·기상청 단기예보 API 연동)** 과 **24시간 사전 배치 참고 예측 조회(`GET /forecasts/{station_id}`)** 를 호출하고 시연하는 정적 웹 대시보드입니다.

---

## 파일 구성

| 파일 | 설명 |
|---|---|
| `index.html` | 대시보드 레이아웃 (대여소 목록·검색 선택, `기상청 API 자동` 및 기상 시나리오 입력, 1~3시간 예측 카드, 24시간 참고 예측 막대 차트·표, 추적 바, 원본 JSON 뷰어) |
| `styles.css` | 반응형 대시보드 스타일 및 잔여 수준(`low` / `normal` / `high`) 색상 규칙 |
| `stations.js` | `data/processed/v1/station_profiles.json`에서 추출한 성북구 81개 대여소 목록 및 시간대 기준치 |
| `app.js` | API Gateway 연동(`live`) 및 오프라인 데모 시뮬레이션(`mock`), `404` 오류 시연 스크립트 |

---

## 실행 방법

외부 빌드 도구나 패키지 설치 없이 GitHub Pages 또는 로컬에서 바로 열 수 있습니다.

- **GitHub Pages 웹 접속**: https://hsu-aim.github.io/bikecast/

```bash
# 방법 1) 로컬 정적 서버로 열기
python3 -m http.server 8000 -d web
# 브라우저에서 http://localhost:8000 접속

# 방법 2) 파일 직접 열기
open web/index.html
```

---

## AWS API Gateway 연결 및 시연 순서

1. 상단 **API Gateway 기본 URL** 입력칸에 배포된 스테이지 주소(예: `https://<api-id>.execute-api.ap-northeast-2.amazonaws.com`)를 붙여 넣고 **저장**을 클릭하면 자동으로 `AWS API Gateway 연동` 모드로 전환됩니다.
2. **정상 시연 (`200 OK`)**:
   - 좌측에서 대여소(예: `01302`)를 선택하고 기상 입력을 **`기상청 API 자동`**(기본값) 또는 시나리오 프리셋(`평시 맑음` / `출근 한파` / `우천 시나리오`)으로 둔 뒤 **실시간 1~3시간 잔여 대수 예측 실행** 클릭
   - 결과 상단 요약 바에서 현재 대수 출처(`서울시 실시간 API`)와 적용 기상 조건·기상 데이터 출처(`기상청 초단기실황 API` / `기상청 단기예보 API`)를 확인합니다.
   - 우측 상단 추적 바의 **`request_id` 복사** 버튼을 눌러 DynamoDB(`bikecast-requests`)와 CloudWatch Logs에서 동일 `request_id` 레코드를 대조합니다.
3. **배치 참고 예측 조회 시연 (`200 OK`)**:
   - 조회 날짜를 선택하고 **24시간 참고 예측 결과 조회** 클릭 -> `사전 배치 · 참고 예측` 구분 배지, `batch_run_id`, 기상 데이터 출처·요약, `00시~23시` 막대 그래프 및 시간대별 적용 기상 표 확인
4. **오류 처리 시연 (`404 Not Found`)**:
   - 좌측 **`미등록 대여소(99999) 404 오류 바로 시연`** 버튼 클릭 -> `[HTTP 404] STATION_NOT_FOUND` 응답 배너 및 원본 JSON, DynamoDB/CloudWatch 오류 로그 기록을 제시합니다.
