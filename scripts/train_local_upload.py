"""대체 경로: SageMaker 학습을 쓸 수 없을 때 로컬에서 같은 설정으로 학습하고 S3에 올린다.

사용법:
  python scripts/train_local_upload.py <processed_dir> <bucket> [dataset_version=v1] [--no-upload]
  예) python scripts/train_local_upload.py data/processed/v1 <BUCKET> v1
      python scripts/train_local_upload.py data/processed/v1 - v1 --no-upload   # 업로드 없이 시험

언제 쓰나:
  학습 인스턴스 할당량이 0이거나 스팟 인스턴스가 배정되지 않을 때 (수행계획서 8장 대체 경로).
  2026-11-28 실제 모델(bikecast-h{1,2,3}-v1-20261128-1455)은 SageMaker에서 학습했고,
  이 스크립트는 같은 결과를 SageMaker 없이 재현하는 근거로 남겨 둔다.

결과 (SageMaker Training Job과 같은 경로 구조):
  s3://<bucket>/models/bikecast-h{k}-<ver>-local-<시각>/output/model.tar.gz   (안에 xgboost-model)
  s3://<bucket>/models/bikecast-h{k}-<ver>-local-<시각>/manifest.json
  로컬에도 manifest_h{k}_local.json 을 남긴다.

주의:
  - 하이퍼파라미터는 train_sagemaker.py와 같다. 다만 로컬 XGBoost(3.x)는 시작값(base_score)을
    데이터에서 계산하고 SageMaker 1.7은 0.5로 고정해서, 결과가 소수점 단위로 조금 다를 수 있다.
  - 로컬 XGBoost 3.x로 저장한 모델은 SageMaker 내장 XGBoost 1.7 엔드포인트에서 읽지 못할 수 있다.
    이 모델은 Lambda 컨테이너 같은 대체 서빙 경로용으로 쓰고, 엔드포인트에는 SageMaker 학습 모델을 쓴다.
"""
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import time

import numpy as np
import pandas as pd
import xgboost as xgb

# train_sagemaker.py 의 hp 와 같은 값
PARAMS = dict(objective="reg:absoluteerror", eval_metric="mae", eta=0.1, max_depth=6,
              subsample=0.8, colsample_bytree=0.8, min_child_weight=5, tree_method="hist")
NUM_ROUND, EARLY_STOP = 1000, 30


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) < 2:
        sys.exit(__doc__)
    base, bucket = args[0], args[1]
    ver = args[2] if len(args) > 2 else "v1"
    upload = "--no-upload" not in sys.argv
    meta = json.load(open(f"{base}/meta.json", encoding="utf-8"))
    stamp = time.strftime("%Y%m%d-%H%M")
    try:
        commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True,
                                         stderr=subprocess.DEVNULL).strip()
    except Exception:
        commit = None
    s3 = None
    if upload:
        import boto3
        s3 = boto3.client("s3", region_name=boto3.session.Session().region_name or "ap-northeast-2")

    for k in (1, 2, 3):
        mv = f"bikecast-h{k}-{ver}-local-{stamp}"
        feats = meta["horizons"][f"h{k}"]["features"]
        # train/validation: 첫 열이 라벨(delta_hk), 헤더 없음 (SageMaker 내장 XGBoost 형식)
        tr = pd.read_csv(f"{base}/h{k}/train.csv", header=None)
        va = pd.read_csv(f"{base}/h{k}/validation.csv", header=None)
        dtr = xgb.DMatrix(tr.iloc[:, 1:].values, label=tr[0])
        dva = xgb.DMatrix(va.iloc[:, 1:].values, label=va[0])
        bst = xgb.train(PARAMS, dtr, NUM_ROUND, evals=[(dva, "validation")],
                        early_stopping_rounds=EARLY_STOP, verbose_eval=False)
        # 조기 종료 지점 이후의 트리는 버리고 저장 (엔드포인트에서도 같은 예측이 나오도록)
        bst = bst[: bst.best_iteration + 1]

        # 12월 테스트 평가 (evaluate.py 와 같은 지표)
        te = pd.read_csv(f"{base}/h{k}/test_with_meta.csv")
        x = te.iloc[:, 5:].values                     # 앞 5열은 메타 정보, 나머지가 피처
        now = te.iloc[:, 2]                           # 메타의 parked_now
        y = te[f"y_h{k}"]
        pred = np.clip(now + bst.predict(xgb.DMatrix(x)), 0, None)
        zero = y == 0
        lw = te[f"parked_lastweek_h{k}"]
        lw_valid = lw.notna()
        mae = float(np.abs(pred - y).mean())
        mae_naive = float(np.abs(now - y).mean())
        mae_lw = float(np.abs(lw[lw_valid] - y[lw_valid]).mean())
        metrics = {
            "mae": mae,
            "rmse": float(np.sqrt(np.mean((pred - y) ** 2))),
            "mae_naive_persistence": mae_naive,
            "rmse_naive_persistence": float(np.sqrt(np.mean((now - y) ** 2))),
            "mae_lastweek": mae_lw,
            "rmse_lastweek": float(np.sqrt(np.mean((lw[lw_valid] - y[lw_valid]) ** 2))),
            "improvement_vs_lastweek_pct": round((1.0 - mae / mae_lw) * 100.0, 2),
            "improvement_vs_persistence_pct": round((1.0 - mae / mae_naive) * 100.0, 2),
            "zero_recall": float(((np.round(pred) <= 0) & zero).sum() / max(int(zero.sum()), 1)),
        }

        # SageMaker와 같은 형식으로 묶기: model.tar.gz 안에 xgboost-model
        os.makedirs("model_tmp", exist_ok=True)
        bst.save_model("model_tmp/xgboost-model")
        tgz = f"model_h{k}_local.tar.gz"
        with tarfile.open(tgz, "w:gz") as t:
            t.add("model_tmp/xgboost-model", arcname="xgboost-model")
        man = {"model_version": mv, "horizon_h": k, "dataset_version": ver, "git_commit": commit,
               "trained_on": "local", "xgboost_version": xgb.__version__,
               "best_iteration": int(bst.num_boosted_rounds()),
               "model_sha256_12": hashlib.sha256(open(tgz, "rb").read()).hexdigest()[:12],
               "features": feats, "test_period": "2025-12", "metrics": metrics}
        json.dump(man, open(f"manifest_h{k}_local.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        print(f"h{k}: rounds={man['best_iteration']}  MAE={metrics['mae']:.3f}  "
              f"naive={metrics['mae_naive_persistence']:.3f}  0대 재현율={metrics['zero_recall']:.2f}")

        if upload:
            s3.upload_file(tgz, bucket, f"models/{mv}/output/model.tar.gz")
            s3.upload_file(f"manifest_h{k}_local.json", bucket, f"models/{mv}/manifest.json")
            print(f"  업로드: s3://{bucket}/models/{mv}/")


if __name__ == "__main__":
    main()
