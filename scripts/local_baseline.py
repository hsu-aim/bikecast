"""로컬 검증용: SageMaker와 같은 설정으로 학습해 기준 성능 확인"""
import sys, numpy as np, pandas as pd, xgboost as xgb
base = sys.argv[1]
for k in (1, 2, 3):
    tr = pd.read_csv(f"{base}/h{k}/train.csv", header=None); va = pd.read_csv(f"{base}/h{k}/validation.csv", header=None)
    te = pd.read_csv(f"{base}/h{k}/test_with_meta.csv")
    feats = te.columns[5:]
    dtr = xgb.DMatrix(tr.iloc[:, 1:].values, label=tr[0]); dva = xgb.DMatrix(va.iloc[:, 1:].values, label=va[0])
    params = dict(objective=sys.argv[2] if len(sys.argv)>2 else "reg:absoluteerror", eta=0.1, max_depth=6, subsample=0.8, colsample_bytree=0.8,
                  min_child_weight=5, eval_metric="mae", tree_method="hist")
    m = xgb.train(params, dtr, 1000, evals=[(dva, "validation")], early_stopping_rounds=30, verbose_eval=False)
    pred = np.clip(te.parked_now + m.predict(xgb.DMatrix(te[feats].values), iteration_range=(0, m.best_iteration + 1)), 0, None)
    y = te[f"y_h{k}"]
    mae = np.abs(pred - y).mean(); rmse = np.sqrt(np.mean((pred - y) ** 2))
    naive = np.abs(te.parked_now - y).mean()
    lw = te[f"parked_lastweek_h{k}"]; lw_mae = np.abs(lw - y)[lw.notna()].mean()
    zero = y == 0; rec0 = ((np.round(pred) <= 0) & zero).sum() / max(zero.sum(), 1)
    print(f"h{k}: rounds={m.best_iteration+1}  MAE={mae:.3f}  RMSE={rmse:.3f}  "
          f"naive={naive:.3f} ({(1-mae/naive)*100:.1f}% 개선)  "
          f"지난주값={lw_mae:.3f} ({(1-mae/lw_mae)*100:.1f}% 개선)  0대 재현율={rec0:.2f}")
