"""SageMaker 내장 XGBoost로 h1/h2/h3 모델을 학습 (boto3만 사용 - SDK 버전 영향 없음)
사용법: python train_sagemaker.py <bucket> <sagemaker_role_arn> [dataset_version=v1] [instance_type=ml.m5.large] [spot]
  실제 사용(2026-11-28, 모델 bikecast-h{1,2,3}-v1-20261128-1455):
    python scripts/train_sagemaker.py <bucket> <role> v1 ml.g5.8xlarge
  - 이 계정은 ml.m5.large 학습 할당량이 0이라 기본값으로는 ResourceLimitExceeded가 난다
  - 스팟(예: ml.g5.xlarge spot)은 18분 넘게 Starting에서 배정되지 않아 중지하고 온디맨드 GPU로 학습
  - 학습 할당량이 1대라 h1 → h2 → h3를 하나씩 순서대로 실행한다
전제: s3://<bucket>/processed/<ver>/h{k}/{train,validation}.csv 업로드 완료
"""
import sys, time, json, boto3
bucket, role = sys.argv[1], sys.argv[2]
ver = sys.argv[3] if len(sys.argv) > 3 else "v1"
instance = sys.argv[4] if len(sys.argv) > 4 else "ml.m5.large"
spot = len(sys.argv) > 5 and sys.argv[5] == "spot"
print("instance:", instance, "| spot:", spot)
region = boto3.session.Session().region_name or "ap-northeast-2"   # 프로젝트 리전(서울), CLI 프로필 값 우선
# 리전별 내장 XGBoost 1.7-1 이미지 (AWS 문서 'Docker 레지스트리 경로' 기준)
IMAGES = {"ap-southeast-2": "783357654285.dkr.ecr.ap-southeast-2.amazonaws.com/sagemaker-xgboost:1.7-1",
          "ap-northeast-2": "366743142698.dkr.ecr.ap-northeast-2.amazonaws.com/sagemaker-xgboost:1.7-1"}
if region not in IMAGES:
    sys.exit(f"지원하지 않는 리전: {region} (프로젝트 리전은 ap-northeast-2)")
image = IMAGES[region]
print("region:", region)
sm = boto3.client("sagemaker", region_name=region)
stamp = time.strftime("%Y%m%d-%H%M")
hp = {"objective": "reg:absoluteerror", "eval_metric": "mae", "num_round": "1000",
      "early_stopping_rounds": "30", "eta": "0.1", "max_depth": "6", "subsample": "0.8",
      "colsample_bytree": "0.8", "min_child_weight": "5"}
jobs = []
for k in (1, 2, 3):
    name = f"bikecast-h{k}-{ver}-{stamp}"          # 이 이름을 model_version으로 사용
    ch = lambda c: {"ChannelName": c, "ContentType": "text/csv",
                    "DataSource": {"S3DataSource": {"S3DataType": "S3Prefix", "S3DataDistributionType": "FullyReplicated",
                                                    "S3Uri": f"s3://{bucket}/processed/{ver}/h{k}/{c}.csv"}}}
    sm.create_training_job(
        TrainingJobName=name, RoleArn=role, HyperParameters=hp,
        AlgorithmSpecification={"TrainingImage": image, "TrainingInputMode": "File"},
        InputDataConfig=[ch("train"), ch("validation")],
        OutputDataConfig={"S3OutputPath": f"s3://{bucket}/models/"},
        ResourceConfig={"InstanceType": instance, "InstanceCount": 1, "VolumeSizeInGB": 5},
        StoppingCondition=({"MaxRuntimeInSeconds": 3600, "MaxWaitTimeInSeconds": 7200} if spot
                           else {"MaxRuntimeInSeconds": 3600}),
        EnableManagedSpotTraining=spot,
        Tags=[{"Key": "project", "Value": "bikecast"}, {"Key": "dataset_version", "Value": ver}])
    jobs.append(name); print("started:", name, "(할당량 1대라 하나씩 순서대로 실행)")
    sm.get_waiter("training_job_completed_or_stopped").wait(TrainingJobName=name,
                                                            WaiterConfig={"Delay": 30, "MaxAttempts": 240})
for name in jobs:
    d = sm.describe_training_job(TrainingJobName=name)
    print(json.dumps({"job": name, "status": d["TrainingJobStatus"],
                      "model": d.get("ModelArtifacts", {}).get("S3ModelArtifacts"),
                      "metrics": d.get("FinalMetricDataList", [])}, default=str, ensure_ascii=False))
