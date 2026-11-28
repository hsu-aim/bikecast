"""dataset v1: 성북구 대여소의 '목표 시각 주차대수' 예측용 학습 데이터를 만든다.

기간: 2025-07-01 00시 ~ 2025-12-31 23시
행 1개 = 대여소 1곳 × 요청 시각 t(1시간 단위)
타겟: t+1, t+2, t+3시간 뒤 주차대수(y_h1~3)와 변화량(delta_h1~3 = y_hk - 현재 주차대수)

입력
  data/raw/available_bikes/*.zip      대여가능 수량(1시간 단위), cp949, 열: 일시,대여소번호,대여소명,시간대,거치대수량
  data/interim/seongbuk_hourly/seongbuk_hourly_2025MM.csv  성북구 시간대별 이용정보(대여건수)
  공공자전거 대여소 정보(26.6월 기준)_성북구.xlsx           성북구 대여소 번호 81개
출력
  data/processed/v1/seongbuk_parked_202507_202512.csv (utf-8-sig, 엑셀에서 열림)

누수 방지 규칙
  - 요청 시각 t에 알 수 있는 값만 피처로 쓴다.
  - 대여건수는 t시 구간(t:00~t:59)이 아직 끝나지 않았으므로 t-1시까지만 쓴다.
  - '지난주 같은 시각 주차대수'는 목표 시각(t+h) 기준 168시간 전이므로 t 시점에 이미 알 수 있다.
"""
import zipfile
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW_ZIP = ROOT / "data/raw/available_bikes"
RENT = ROOT / "data/interim/seongbuk_hourly"
STATIONS = ROOT / "공공자전거 대여소 정보(26.6월 기준)_성북구.xlsx"
OUT = ROOT / "data/processed/v1/seongbuk_parked_202507_202512.csv"
MONTHS = ["202507", "202508", "202509", "202510", "202511", "202512"]
HORIZONS = [1, 2, 3]
# 2025년 7~12월 공휴일(대체공휴일 포함). holidays 패키지(KR) 결과와 대조함.
HOLIDAYS = pd.to_datetime(["2025-08-15", "2025-10-03", "2025-10-05", "2025-10-06",
                           "2025-10-07", "2025-10-08", "2025-10-09", "2025-12-25"])


def station_ids():
    df = pd.read_excel(STATIONS, header=None, skiprows=5)
    ids = pd.to_numeric(df[0], errors="coerce").dropna().astype(int)
    return {f"{i:05d}" for i in ids}


def load_parked(ids):
    parts = []
    for zp in sorted(RAW_ZIP.glob("*.zip")):
        with zipfile.ZipFile(zp) as z:
            for name in z.namelist():
                if not name.endswith(".csv"):
                    continue
                for ch in pd.read_csv(z.open(name), encoding="cp949", dtype=str, chunksize=500_000):
                    parts.append(ch[ch["대여소번호"].isin(ids)])
    df = pd.concat(parts, ignore_index=True)
    df["ts"] = pd.to_datetime(df["일시"]) + pd.to_timedelta(df["시간대"].astype(int), unit="h")
    df["parked"] = pd.to_numeric(df["거치대수량"])
    df = df.rename(columns={"대여소번호": "station_id"})
    # 같은 대여소·시각에 중복 행이 있으면 평균
    return df.groupby(["station_id", "ts"], as_index=False)["parked"].mean()


def load_rentals():
    parts = []
    for m in MONTHS:
        d = pd.read_csv(RENT / f"seongbuk_hourly_{m}.csv", dtype=str, encoding="utf-8-sig")
        d["ts"] = pd.to_datetime(d["대여일자"]) + pd.to_timedelta(d["대여시간"].astype(int), unit="h")
        d["rentals"] = pd.to_numeric(d["이용건수"])
        parts.append(d.rename(columns={"대여소번호": "station_id"}))
    d = pd.concat(parts, ignore_index=True)
    return d.groupby(["station_id", "ts"], as_index=False)["rentals"].sum()


def main():
    ids = station_ids()
    parked = load_parked(ids)
    rentals = load_rentals()

    # 대여소 × 1시간 격자(빠진 시각도 행을 만들어 둠)
    hours = pd.date_range("2025-07-01 00:00", "2025-12-31 23:00", freq="h")
    grid = pd.MultiIndex.from_product([sorted(ids), hours], names=["station_id", "ts"]).to_frame(index=False)
    df = grid.merge(parked, on=["station_id", "ts"], how="left").merge(rentals, on=["station_id", "ts"], how="left")
    df["rentals"] = df["rentals"].fillna(0)
    df = df.sort_values(["station_id", "ts"]).reset_index(drop=True)
    g = df.groupby("station_id")

    # 현재·과거 주차대수
    df["parked_now"] = df["parked"]
    for k in (1, 2, 3):
        df[f"parked_lag{k}"] = g["parked"].shift(k)
    df["parked_chg_1h"] = df["parked_now"] - df["parked_lag1"]
    df["parked_chg_3h"] = df["parked_now"] - df["parked_lag3"]
    # 최근 대여건수(완료된 구간만)
    df["rentals_lag1"] = g["rentals"].shift(1)
    df["rentals_last3h"] = g["rentals"].shift(1) + g["rentals"].shift(2) + g["rentals"].shift(3)
    # 요청 시각 달력 피처
    df["hour"] = df["ts"].dt.hour
    df["dow"] = df["ts"].dt.dayofweek  # 0=월
    df["is_weekend"] = (df["dow"] >= 5).astype(int)
    df["is_holiday"] = df["ts"].dt.normalize().isin(HOLIDAYS).astype(int)

    # 타겟과 목표 시각 기준 피처
    for h in HORIZONS:
        tgt = df["ts"] + pd.Timedelta(hours=h)
        df[f"y_h{h}"] = g["parked"].shift(-h)
        df[f"delta_h{h}"] = df[f"y_h{h}"] - df["parked_now"]
        df[f"parked_lastweek_h{h}"] = g["parked"].shift(168 - h)  # 목표 시각의 1주 전
        df[f"target_hour_h{h}"] = tgt.dt.hour
        df[f"target_holiday_h{h}"] = tgt.dt.normalize().isin(HOLIDAYS).astype(int)

    # 시간 순서 분할: 학습 7~10월, 검증 11월, 테스트 12월
    df["split"] = np.select([df["ts"] < "2025-11-01", df["ts"] < "2025-12-01"], ["train", "valid"], "test")

    # 현재 주차대수와 3시간 뒤 타겟이 모두 있는 행만 남김(지난주 값은 첫 주에 비어 있어도 둠)
    out = df.dropna(subset=["parked_now", "y_h1", "y_h2", "y_h3"]).drop(columns=["parked", "rentals"])
    out = out.rename(columns={"ts": "request_time"})
    out.to_csv(OUT, index=False, encoding="utf-8-sig")

    # 요약
    print("격자 행:", len(df), "주차대수 결측 비율:", round(df["parked"].isna().mean(), 4))
    print("저장 행:", len(out), "대여소:", out["station_id"].nunique(),
          "기간:", out["request_time"].min(), "~", out["request_time"].max())
    print(out["split"].value_counts().to_string())
    print("0대 비율(y_h1):", round((out["y_h1"] == 0).mean(), 4))
    print("주차대수 분포:", out["parked_now"].describe()[["mean", "50%", "max"]].round(2).to_dict())
    print("주차대수 데이터가 없는 대여소:", sorted(set(ids) - set(parked["station_id"])))


if __name__ == "__main__":
    main()
