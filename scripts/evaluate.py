"""학습된 model.tar.gz를 테스트 기간(2025-12)으로 평가하고 manifest_h{k}.json을 생성한다.

산출 지표:
  - mae, rmse: 모델 예측 오차
  - mae_naive_persistence, rmse_naive_persistence: 현재 주차 대수 유지 기준선
  - mae_lastweek, rmse_lastweek: 전주 동시간대 주차 대수 기준선 (수행계획서 기준선)
  - improvement_vs_lastweek_pct, improvement_vs_persistence_pct: 기준선 대비 MAE 개선율(%)
  - zero_recall: 실제 0대(고갈) 시점 재현율

사용법:
  python scripts/evaluate.py <model.tar.gz> <processed_dir> <h(1|2|3)> <model_version> [dataset_version=v1]
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile

import numpy as np
import pandas as pd
import xgboost as xgb


def evaluate_model(tgz: str, base: str, k: int, model_version: str, dataset_version: str) -> dict:
    os.makedirs("model_tmp", exist_ok=True)
    with tarfile.open(tgz) as tf:
        tf.extractall("model_tmp", filter="data")

    bst = xgb.Booster()
    bst.load_model("model_tmp/xgboost-model")

    te = pd.read_csv(f"{base}/h{k}/test_with_meta.csv")
    meta_path = os.path.join(base, "meta.json")
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as mf:
            feats = json.load(mf)["horizons"][f"h{k}"]["features"]
    else:
        feats = [c[:-2] if c.endswith(".1") else c for c in te.columns[5:]]

    x = te.iloc[:, 5:].values
    now = te.iloc[:, 2]
    y = te[f"y_h{k}"]
    lw = te[f"parked_lastweek_h{k}"]
    lw_valid = lw.notna()

    pred = np.clip(now + bst.predict(xgb.DMatrix(x)), 0, None)
    zero = y == 0

    mae = float(np.abs(pred - y).mean())
    rmse = float(np.sqrt(np.mean((pred - y) ** 2)))
    mae_naive = float(np.abs(now - y).mean())
    rmse_naive = float(np.sqrt(np.mean((now - y) ** 2)))
    mae_lw = float(np.abs(lw[lw_valid] - y[lw_valid]).mean())
    rmse_lw = float(np.sqrt(np.mean((lw[lw_valid] - y[lw_valid]) ** 2)))

    metrics = {
        "mae": mae,
        "rmse": rmse,
        "mae_naive_persistence": mae_naive,
        "rmse_naive_persistence": rmse_naive,
        "mae_lastweek": mae_lw,
        "rmse_lastweek": rmse_lw,
        "improvement_vs_lastweek_pct": round((1.0 - mae / mae_lw) * 100.0, 2),
        "improvement_vs_persistence_pct": round((1.0 - mae / mae_naive) * 100.0, 2),
        "zero_recall": float(((np.round(pred) <= 0) & zero).sum() / max(int(zero.sum()), 1)),
    }

    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], text=True, stderr=subprocess.DEVNULL
        ).strip()
    except Exception:
        commit = None

    with open(tgz, "rb") as bf:
        sha12 = hashlib.sha256(bf.read()).hexdigest()[:12]

    manifest = {
        "model_version": model_version,
        "horizon_h": k,
        "dataset_version": dataset_version,
        "git_commit": commit,
        "model_sha256_12": sha12,
        "features": list(feats),
        "test_period": "2025-12",
        "metrics": metrics,
    }
    out_file = f"manifest_h{k}.json"
    with open(out_file, "w", encoding="utf-8") as out_f:
        json.dump(manifest, out_f, ensure_ascii=False, indent=2)
    return manifest


def main() -> int:
    if len(sys.argv) < 5:
        print(__doc__, file=sys.stderr)
        return 1
    tgz, base, k, mv = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
    dv = sys.argv[5] if len(sys.argv) > 5 else "v1"
    man = evaluate_model(tgz, base, k, mv, dv)
    print(json.dumps(man["metrics"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
