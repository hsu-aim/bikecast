"""SageMaker 내장 XGBoost로 h1/h2/h3 모델을 학습 (boto3만 사용 - SDK 버전 영향 없음)
사용법: python train_sagemaker.py <bucket> <sagemaker_role_arn> [dataset_version=v1]
전제: s3://<bucket>/processed/<ver>/h{k}/{train,validation}.csv 업로드 완료
"""
import sys, time, json, boto3
bucket, role = sys.argv[1], sys.argv[2]
ver = sys.argv[3] if len(sys.argv) > 3 else "v1"
region = "ap-northeast-2"
# 서울 리전 내장 XGBoost 1.7-1 이미지 (콘솔/문서의 'Docker 레지스트리 경로'에서 재확인 권장)
image = "366743142698.dkr.ecr.ap-northeast-2.amazonaws.com/sagemaker-xgboost:1.7-1"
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
        ResourceConfig={"InstanceType": "ml.m5.large", "InstanceCount": 1, "VolumeSizeInGB": 5},
        StoppingCondition={"MaxRuntimeInSeconds": 3600},
        Tags=[{"Key": "project", "Value": "bikecast"}, {"Key": "dataset_version", "Value": ver}])
    jobs.append(name); print("started:", name)
for name in jobs:
    sm.get_waiter("training_job_completed_or_stopped").wait(TrainingJobName=name)
    d = sm.describe_training_job(TrainingJobName=name)
    print(json.dumps({"job": name, "status": d["TrainingJobStatus"],
                      "model": d.get("ModelArtifacts", {}).get("S3ModelArtifacts"),
                      "metrics": d.get("FinalMetricDataList", [])}, default=str, ensure_ascii=False))
