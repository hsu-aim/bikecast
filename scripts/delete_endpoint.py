"""BikeCast 엔드포인트·엔드포인트 설정·모델을 모두 삭제해 과금을 멈춘다.

사용법:  python scripts/delete_endpoint.py          # 삭제할 목록을 보여주고 확인을 받음
         python scripts/delete_endpoint.py --yes    # 확인 없이 삭제

삭제 대상: 이름이 bikecast- 로 시작하는 SageMaker 엔드포인트, 엔드포인트 설정, 모델
삭제하지 않는 것: S3의 model.tar.gz, 학습 작업 기록 (다시 배포할 때 필요)
결과는 docs/evidence/delete_<시각>.json 에 남긴다 (보고서의 '자원 정리' 증빙).
"""
import json
import os
import sys
import time

import boto3

REGION = "ap-northeast-2"
PREFIX = "bikecast-"


def names(pager, key, field):
    out = []
    for page in pager.paginate(NameContains=PREFIX):
        out += [x[field] for x in page[key] if x[field].startswith(PREFIX)]
    return out


def main():
    sm = boto3.client("sagemaker", region_name=REGION)
    eps = names(sm.get_paginator("list_endpoints"), "Endpoints", "EndpointName")
    cfgs = names(sm.get_paginator("list_endpoint_configs"), "EndpointConfigs", "EndpointConfigName")
    models = names(sm.get_paginator("list_models"), "Models", "ModelName")
    print("엔드포인트:", eps or "없음")
    print("엔드포인트 설정:", cfgs or "없음")
    print("모델:", models or "없음")
    if not (eps or cfgs or models):
        print("삭제할 자원이 없습니다. 과금 중인 엔드포인트 없음.")
        return
    if "--yes" not in sys.argv and input("모두 삭제할까요? (y/N) ").strip().lower() != "y":
        print("취소했습니다.")
        return

    for e in eps:                                   # 과금 대상인 엔드포인트부터 삭제
        sm.delete_endpoint(EndpointName=e)
        print("엔드포인트 삭제 요청:", e)
    for e in eps:
        sm.get_waiter("endpoint_deleted").wait(EndpointName=e,
                                               WaiterConfig={"Delay": 15, "MaxAttempts": 40})
        print("엔드포인트 삭제 완료:", e)
    for c in cfgs:
        sm.delete_endpoint_config(EndpointConfigName=c)
    for m in models:
        sm.delete_model(ModelName=m)

    left = names(sm.get_paginator("list_endpoints"), "Endpoints", "EndpointName")
    print("남은 bikecast 엔드포인트:", left or "없음 ✅")
    os.makedirs("docs/evidence", exist_ok=True)
    path = f"docs/evidence/delete_{time.strftime('%Y%m%d-%H%M')}.json"
    json.dump({"deleted_endpoints": eps, "deleted_endpoint_configs": cfgs, "deleted_models": models,
               "remaining_endpoints": left, "deleted_at": time.strftime("%Y-%m-%d %H:%M:%S")},
              open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("기록 저장:", path)


if __name__ == "__main__":
    main()
