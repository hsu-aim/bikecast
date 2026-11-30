"""학습 데이터(train.csv)에서 성북구 81개 대여소 프로파일 JSON을 생성한다.

생성 파일:
  data/processed/<ver>/station_profiles.json

용도:
  - 실시간 예측 및 배치 조회 Lambda가 S3(s3://<BUCKET>/processed/<ver>/station_profiles.json)에서
    1회 로드하여 메모리에 캐싱한다.
  - 성북구 81개 대상 대여소 여부 검증(미등록 대여소 404 반환)에 사용한다.
  - 서울시 실시간 API가 제공하지 않는 과거 이력·통계 피처(station_mean_parked, abs_chg_7d,
    rentals_24h, 요일·시간대별 주차 대수 및 대여량)의 기준값을 제공한다.

사용법:
  python3 scripts/build_station_profiles.py [processed_dir=data/processed/v1]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path


def build_profiles(processed_dir: Path) -> dict:
    meta_path = processed_dir / "meta.json"
    train_path = processed_dir / "h1" / "train.csv"
    if not meta_path.exists() or not train_path.exists():
        raise FileNotFoundError(f"필수 파일이 없습니다: {meta_path} 또는 {train_path}")

    names_path = Path(__file__).resolve().parent / "seongbuk_stations.json"
    station_info_map: dict = {}
    if names_path.exists():
        with open(names_path, encoding="utf-8") as nf:
            station_info_map = json.load(nf)

    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)

    feats = meta["horizons"]["h1"]["features"]
    idx = {name: i + 1 for i, name in enumerate(feats)}  # 0번 열은 delta_h1 라벨

    st_mean_parked = {}
    st_abs_chg_sum = defaultdict(float)
    st_rentals24_sum = defaultdict(float)
    st_parked24_sum = defaultdict(float)
    st_count = defaultdict(int)

    # (station_id, dow, hour) 누적
    dh_parked_sum = defaultdict(float)
    dh_rentals_sum = defaultdict(float)
    dh_count = defaultdict(int)

    # (station_id, hour) 누적 (특정 요일·시간대 결측 대비 폴백)
    h_parked_sum = defaultdict(float)
    h_rentals_sum = defaultdict(float)
    h_count = defaultdict(int)

    with open(train_path, encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            code = int(float(row[idx["station_code"]]))
            sid = f"{code:05d}"
            parked_now = float(row[idx["parked_now"]])
            hour = int(float(row[idx["hour"]]))
            dow = int(float(row[idx["dow"]]))

            if sid not in st_mean_parked:
                st_mean_parked[sid] = float(row[idx["station_mean_parked"]])

            st_count[sid] += 1
            if row[idx["abs_chg_7d"]]:
                st_abs_chg_sum[sid] += float(row[idx["abs_chg_7d"]])
            if row[idx["rentals_24h"]]:
                st_rentals24_sum[sid] += float(row[idx["rentals_24h"]])
            if row[idx["parked_mean_24h"]]:
                st_parked24_sum[sid] += float(row[idx["parked_mean_24h"]])

            rentals_lag1 = float(row[idx["rentals_lag1"]]) if row[idx["rentals_lag1"]] else 0.0

            dh_key = (sid, dow, hour)
            dh_parked_sum[dh_key] += parked_now
            dh_rentals_sum[dh_key] += rentals_lag1
            dh_count[dh_key] += 1

            h_key = (sid, hour)
            h_parked_sum[h_key] += parked_now
            h_rentals_sum[h_key] += rentals_lag1
            h_count[h_key] += 1

    stations = {}
    for sid in sorted(st_mean_parked):
        cnt = max(st_count[sid], 1)
        mean_parked = st_mean_parked[sid]
        abs_chg_7d = round(st_abs_chg_sum[sid] / cnt, 4)
        rentals_24h = round(st_rentals24_sum[sid] / cnt, 2)
        parked_mean_24h = round(st_parked24_sum[sid] / cnt, 4)

        parked_grid = []
        rentals_grid = []
        for d in range(7):
            p_row = []
            r_row = []
            for hr in range(24):
                dh_key = (sid, d, hr)
                h_key = (sid, hr)
                if dh_count[dh_key] > 0:
                    p_val = dh_parked_sum[dh_key] / dh_count[dh_key]
                    r_val = dh_rentals_sum[dh_key] / dh_count[dh_key]
                elif h_count[h_key] > 0:
                    p_val = h_parked_sum[h_key] / h_count[h_key]
                    r_val = h_rentals_sum[h_key] / h_count[h_key]
                else:
                    p_val = mean_parked
                    r_val = rentals_24h / 24.0
                p_row.append(round(p_val, 2))
                r_row.append(round(r_val, 2))
            parked_grid.append(p_row)
            rentals_grid.append(r_row)

        meta_info = station_info_map.get(sid) or {}
        stations[sid] = {
            "station_code": int(sid),
            "station_name": meta_info.get("name", ""),
            "address": meta_info.get("address", ""),
            "rack_count": meta_info.get("rack_count"),
            "station_mean_parked": round(mean_parked, 6),
            "abs_chg_7d": abs_chg_7d,
            "rentals_24h": rentals_24h,
            "parked_mean_24h": parked_mean_24h,
            "parked_by_dow_hour": parked_grid,
            "rentals_lag1_by_dow_hour": rentals_grid,
        }

    return {
        "dataset_version": processed_dir.name,
        "station_count": len(stations),
        "level_thresholds": {"low_lt": 4.0, "high_gte": 15.0},
        "horizons_features": {
            f"h{k}": meta["horizons"][f"h{k}"]["features"] for k in (1, 2, 3)
        },
        "stations": stations,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build station_profiles.json from train.csv")
    parser.add_argument(
        "processed_dir",
        nargs="?",
        default="data/processed/v1",
        help="Path to processed dataset directory (default: data/processed/v1)",
    )
    args = parser.parse_args()

    base = Path(args.processed_dir)
    try:
        profiles = build_profiles(base)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    out_path = base / "station_profiles.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(profiles, f, ensure_ascii=False, separators=(",", ":"))

    size_kb = out_path.stat().st_size / 1024.0
    print(f"saved: {out_path} ({profiles['station_count']} stations, {size_kb:.1f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
