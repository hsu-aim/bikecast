"""학습된 model.tar.gz를 테스트 기간(12월)으로 평가하고 manifest.json 생성
사용법: python evaluate.py <model.tar.gz> <processed_dir> <h(1|2|3)> <model_version> [dataset_version=v1]
"""
import sys, tarfile, hashlib, json, subprocess, numpy as np, pandas as pd, xgboost as xgb
tgz, base, k, mv = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
dv = sys.argv[5] if len(sys.argv) > 5 else "v1"
tarfile.open(tgz).extractall("model_tmp", filter="data")
bst = xgb.Booster(); bst.load_model("model_tmp/xgboost-model")
te = pd.read_csv(f"{base}/h{k}/test_with_meta.csv")
feats = te.columns[5:]
pred = np.clip(te.parked_now + bst.predict(xgb.DMatrix(te[feats].values)), 0, None)
y = te[f"y_h{k}"]; zero = y == 0
res = {"mae": float(np.abs(pred - y).mean()),
       "mae_naive_persistence": float(np.abs(te.parked_now - y).mean()),
       "mae_lastweek": float(np.abs(te[f"parked_lastweek_h{k}"] - y).mean()),
       "zero_recall": float(((np.round(pred) <= 0) & zero).sum() / zero.sum())}
try: commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
except Exception: commit = None
man = {"model_version": mv, "horizon_h": k, "dataset_version": dv, "git_commit": commit,
       "model_sha256_12": hashlib.sha256(open(tgz, "rb").read()).hexdigest()[:12],
       "features": list(feats), "test_period": "2025-12", "metrics": res}
json.dump(man, open(f"manifest_h{k}.json", "w"), ensure_ascii=False, indent=2)
print(json.dumps(man["metrics"], indent=2))
