"""h1/h2/h3 모델 3개를 SageMaker 엔드포인트 1개(멀티 모델)로 배포하고 정상 호출까지 확인한다.

사용법:
  python scripts/deploy_endpoint.py <bucket> <sagemaker_role_arn> <model_stamp> [instance_type=ml.c6i.large]
  예) python scripts/deploy_endpoint.py <BUCKET> \
        arn:aws:iam::<ACCOUNT_ID>:role/bikecast-sagemaker-exec-role v1-20261128-1455

왜 멀티 모델인가:
  h1/h2/h3를 엔드포인트 3개로 띄우면 인스턴스 비용이 3배다. 내장 XGBoost는 멀티 모델
  엔드포인트를 지원하므로 인스턴스 1대에 세 모델을 올리고, 호출할 때 TargetModel로 고른다.

결과:
  - 엔드포인트 이름은 항상 bikecast-endpoint (Lambda 환경변수를 바꾸지 않아도 되도록 고정)
  - docs/evidence/deploy_<model_stamp>.json 에 모델·설정·호출 결과 기록 (보고서 증빙용)
  - ⚠️ 켜져 있는 동안 과금된다. 시험이 끝나면 바로 delete_endpoint.py 실행.
"""
import csv
import io
import json
import os
import sys
import time

import boto3
from botocore.exceptions import ClientError

REGION = "ap-northeast-2"
IMAGE = "366743142698.dkr.ecr.ap-northeast-2.amazonaws.com/sagemaker-xgboost:1.7-1"
ENDPOINT = "bikecast-endpoint"


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    bucket, role, stamp = sys.argv[1], sys.argv[2], sys.argv[3]
    instance = sys.argv[4] if len(sys.argv) > 4 else "ml.c6i.large"
    ver = stamp.split("-")[0]                       # v1-20261128-1455 -> v1

    sm = boto3.client("sagemaker", region_name=REGION)
    rt = boto3.client("sagemaker-runtime", region_name=REGION)
    s3 = boto3.client("s3", region_name=REGION)
    tags = [{"Key": "project", "Value": "bikecast"}, {"Key": "model_stamp", "Value": stamp}]

    # 1) 세 모델 파일이 모두 있는지 먼저 확인 (없으면 아무것도 만들지 않고 종료)
    targets = {}
    for k in (1, 2, 3):
        key = f"models/bikecast-h{k}-{stamp}/output/model.tar.gz"
        s3.head_object(Bucket=bucket, Key=key)
        targets[f"h{k}"] = key[len("models/"):]     # TargetModel은 ModelDataUrl 기준 상대 경로
    print("모델 파일 확인:", targets)

    # 2) 모델(멀티 모델) → 엔드포인트 설정 → 엔드포인트
    run = time.strftime("%Y%m%d-%H%M")
    model_name = f"bikecast-mme-{run}"
    config_name = f"bikecast-epc-{run}"
    sm.create_model(
        ModelName=model_name, ExecutionRoleArn=role, Tags=tags,
        PrimaryContainer={"Image": IMAGE, "Mode": "MultiModel",
                          "ModelDataUrl": f"s3://{bucket}/models/"})
    sm.create_endpoint_config(
        EndpointConfigName=config_name, Tags=tags,
        ProductionVariants=[{"VariantName": "AllTraffic", "ModelName": model_name,
                             "InstanceType": instance, "InitialInstanceCount": 1}])
    try:
        sm.describe_endpoint(EndpointName=ENDPOINT)
        sm.update_endpoint(EndpointName=ENDPOINT, EndpointConfigName=config_name)
        print("기존 엔드포인트를 새 설정으로 교체:", ENDPOINT)
    except ClientError:
        sm.create_endpoint(EndpointName=ENDPOINT, EndpointConfigName=config_name, Tags=tags)
        print("엔드포인트 생성 시작:", ENDPOINT, "(보통 5~10분)")
    t0 = time.time()
    sm.get_waiter("endpoint_in_service").wait(EndpointName=ENDPOINT,
                                              WaiterConfig={"Delay": 30, "MaxAttempts": 40})
    print(f"InService ({time.time() - t0:.0f}초)")

    # 3) 정상 호출 시험: 테스트 데이터 첫 행(라벨 제외)으로 h1/h2/h3 각각 호출
    calls = {}
    for k in (1, 2, 3):
        body = s3.get_object(Bucket=bucket, Key=f"processed/{ver}/h{k}/test.csv")["Body"]
        first = next(csv.reader(io.TextIOWrapper(body, encoding="utf-8")))
        label, feats = float(first[0]), ",".join(first[1:])
        t = time.time()
        r = rt.invoke_endpoint(EndpointName=ENDPOINT, ContentType="text/csv",
                               TargetModel=targets[f"h{k}"], Body=feats)
        pred = float(r["Body"].read().decode().strip().split(",")[0])
        calls[f"h{k}"] = {"pred_delta": round(pred, 3), "true_delta": label,
                          "latency_ms": round((time.time() - t) * 1000)}
        print(f"h{k}:", calls[f"h{k}"])
    # 첫 호출은 모델을 메모리에 올리느라 느리다 → 한 번 더 호출해 실제 지연시간 기록
    t = time.time()
    rt.invoke_endpoint(EndpointName=ENDPOINT, ContentType="text/csv",
                       TargetModel=targets["h1"], Body=feats)
    warm_ms = round((time.time() - t) * 1000)
    print("두 번째 호출 지연시간(ms):", warm_ms)

    # 4) 증빙 기록
    os.makedirs("docs/evidence", exist_ok=True)
    rec = {"endpoint": ENDPOINT, "model_name": model_name, "endpoint_config": config_name,
           "instance_type": instance, "image": IMAGE, "model_data_url": f"s3://{bucket}/models/",
           "target_models": targets, "test_calls": calls, "warm_latency_ms": warm_ms,
           "deployed_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    path = f"docs/evidence/deploy_{stamp}.json"
    json.dump(rec, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print("기록 저장:", path)
    print("⚠️ 시험이 끝나면: python scripts/delete_endpoint.py")


if __name__ == "__main__":
    main()
