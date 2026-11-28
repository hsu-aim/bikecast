"""시간대별 따릉이 이용정보 CSV에서 성북구 대여소만 골라 월별 CSV로 저장한다.

입력:  data/raw/ddareungi_hourly/*.csv (cp949)
       공공자전거 대여소 정보(26.6월 기준)_성북구.xlsx (대여소 번호 목록)
출력:  data/interim/seongbuk_hourly/seongbuk_hourly_YYYYMM.csv (utf-8-sig, 엑셀에서 바로 열림)
사용:  python scripts/filter_seongbuk.py [YYYYMM ...]   # 인자가 없으면 전체 월
"""
import sys
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data/raw/ddareungi_hourly"
OUT = ROOT / "data/interim/seongbuk_hourly"
STATIONS = ROOT / "공공자전거 대여소 정보(26.6월 기준)_성북구.xlsx"


def seongbuk_station_ids():
    df = pd.read_excel(STATIONS, header=None, skiprows=5)
    ids = pd.to_numeric(df[0], errors="coerce").dropna().astype(int)
    return {f"{i:05d}" for i in ids}  # CSV의 대여소번호는 '01302'처럼 5자리 문자열


def filter_month(path, ids):
    parts = []
    for chunk in pd.read_csv(path, encoding="cp949", dtype=str, chunksize=500_000):
        parts.append(chunk[chunk["대여소번호"].isin(ids)])
    out = pd.concat(parts, ignore_index=True)
    ym = path.stem[-6:]
    dest = OUT / f"seongbuk_hourly_{ym}.csv"
    out.to_csv(dest, index=False, encoding="utf-8-sig")
    return ym, len(out), out["대여소번호"].nunique(), out["대여일자"].min(), out["대여일자"].max()


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    ids = seongbuk_station_ids()
    months = set(sys.argv[1:])
    for p in sorted(RAW.glob("*.csv")):
        if months and p.stem[-6:] not in months:
            continue
        print(*filter_month(p, ids), flush=True)
