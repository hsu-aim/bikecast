"""따릉이 잔여 대수 예측 - 학습 데이터 준비
사용법: python prepare_data.py <parked.csv> <asos.csv> <out_dir>
출력: out_dir/h{1,2,3}/{train,validation,test}.csv  (SageMaker 내장 XGBoost 형식: 첫 열=라벨, 헤더 없음)
      out_dir/h{k}/test_with_meta.csv, out_dir/meta.json
"""
import sys, json, hashlib, os
import pandas as pd

parked_path, asos_path, out = sys.argv[1], sys.argv[2], sys.argv[3]
p = pd.read_csv(parked_path, encoding="utf-8-sig", dtype={"station_id": str})
w = pd.read_csv(asos_path, encoding="cp949")

# 기상: 요청 시점(t)에 관측된 값만 사용 -> 미래 정보 누출 없음
w = w.rename(columns={"일시": "request_time", "기온(°C)": "temp", "강수량(mm)": "rain",
                      "풍속(m/s)": "wind", "습도(%)": "humidity"})[["request_time", "temp", "rain", "wind", "humidity"]]
w["rain"] = w["rain"].fillna(0.0)          # ASOS는 무강수 시 빈칸
w["request_time"] = pd.to_datetime(w["request_time"])
p["request_time"] = pd.to_datetime(p["request_time"])
df = p.merge(w, on="request_time", how="left")

# 대여소 특성: train 기간의 평균 주차 대수 (valid/test 정보는 사용하지 않음)
st_mean = df[df.split == "train"].groupby("station_id")["parked_now"].mean().rename("station_mean_parked")
df = df.merge(st_mean, on="station_id", how="left")
df["station_code"] = df["station_id"].astype(int)
# 최근 활동량(과거 값만 사용): 계절에 따라 이용량이 크게 달라져서 추가
df = df.sort_values(["station_id", "request_time"])
g = df.groupby("station_id")
df["rentals_24h"] = g["rentals_lag1"].transform(lambda s: s.rolling(24, min_periods=6).sum())
df["abs_chg_7d"] = g["parked_chg_1h"].transform(lambda s: s.abs().rolling(168, min_periods=24).mean())
df["parked_mean_24h"] = g["parked_now"].transform(lambda s: s.rolling(24, min_periods=6).mean())

common = ["parked_now", "parked_lag1", "parked_lag2", "parked_lag3", "parked_chg_1h", "parked_chg_3h",
          "rentals_lag1", "rentals_last3h", "hour", "dow", "is_weekend", "is_holiday",
          "temp", "rain", "wind", "humidity", "station_mean_parked", "station_code",
          "rentals_24h", "abs_chg_7d", "parked_mean_24h"]
meta = {"source_files": {}, "horizons": {}}
for f in (parked_path, asos_path):
    meta["source_files"][os.path.basename(f)] = hashlib.sha256(open(f, "rb").read()).hexdigest()[:12]

for k in (1, 2, 3):
    feats = common + [f"parked_lastweek_h{k}", f"target_hour_h{k}", f"target_holiday_h{k}"]
    label = f"delta_h{k}"                  # 예측 대상: k시간 뒤 주차대수 - 현재 주차대수
    d = os.path.join(out, f"h{k}"); os.makedirs(d, exist_ok=True)
    for split, name in (("train", "train"), ("valid", "validation"), ("test", "test")):
        part = df[df.split == split]
        part[[label] + feats].to_csv(os.path.join(d, f"{name}.csv"), header=False, index=False)
        if split == "test":
            part[["station_id", "request_time", "parked_now", f"y_h{k}", label] + feats].to_csv(
                os.path.join(d, "test_with_meta.csv"), index=False)
    meta["horizons"][f"h{k}"] = {"label": label, "features": feats,
                                 "rows": df.split.value_counts().to_dict()}
json.dump(meta, open(os.path.join(out, "meta.json"), "w"), ensure_ascii=False, indent=2)
print("done:", out)
