import os
import re
import datetime
import time
import requests
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
import pandas as pd

now = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
DB_FILE = "history_db.csv"
TOP3_DB_FILE = "top3_history_db.csv"
INV_DB_FILE = "inverse_db.csv"
REPORT_FILE = "WIN_RATE_REPORT.md"
NIGHT_FUTURES_FILE = "NIGHT_FUTURES.md"
TOP_N_VOL = 30  # 거래대금 상위 40위 -> 30위로 기준 압축

# [2026-12-23] 뉴하트 검색식 조건 가점. 종합 TOP 3 '보정 점수'에만 더한다.
# 공식 승률(교집합 승률), history_db.csv, 1·2·3차 TOP 5 표에는 쓰지 않는다.
BONUS = {
    "신고가": 3.0,        # 종가가 120봉 중 최고 종가
    "끼도주종베": 3.0,    # 끼도주 상따 조건 + 신고가 + 지수 20일선 위일 때만
    "2주강세섹터": 3.0,   # 직전 10거래일 중 3일 이상, 주도주 검색식에 같은 섹터 2종목 이상
    "오늘뭉친섹터": 1.0,  # 그날 주도주 검색식에서 종목 수가 가장 많은 섹터(2종목 이상)
}
BONUS_START = "20261223"  # 이 날짜 추천부터 가점 적용 (이전 기록을 새로 채울 때는 가점 없음)
KKI_TOP_VOL = 35     # 끼도주 검색식 거래대금 순위
KKI_MIN_FLUC = 7.0   # 끼도주 '등락률 상위 100' 대용 (과거 날짜의 전체 시장 순위는 네이버에 없음)
MARKET_OF = {}       # 종목코드 -> KOSPI/KOSDAQ

# [2026-12-26] 표시용 보정 승률: 과거 기록이 적은 승률을 전체 평균 쪽으로 당기고(평균 성적 20건을 섞음) 75%를 넘지 않게 한다.
# 공식 승률, 순위, history_db.csv에는 쓰지 않는다. Apps Script의 FS_SHRINK, FS_CAP과 같은 값으로 유지할 것.
SHRINK_N = 20
RATE_CAP = 75.0
CLOSE_HM = 1540      # 이 시각 전에는 오늘 일봉이 덜 끝난 것으로 본다
TOP3_LOCK_COLS = ["Locked_At", "D0_Rank", "Official_Rank", "Shrunk_Rate", "Traits", "Alert"]


def is_day_unfinished(day):
    """day가 오늘이고 아직 장 마감 자료가 확정되기 전이면 True (장중 고가로 채점이 굳는 것 방지)"""
    return str(day) == now.strftime("%Y%m%d") and now.hour * 100 + now.minute < CLOSE_HM


def shrunk_rate(official, raw, n, base):
    """공식 승률 + 표본 보정, 상한 75%. raw = 가감점 전 추정 승률, base = 같은 차수의 전체 평균 승률"""
    fix = round((base - raw) * SHRINK_N / (n + SHRINK_N), 1)
    return round(max(0.0, min(RATE_CAP, official + fix)), 1)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

ETF_KEYWORDS = (
    "KODEX", "TIGER", "KBSTAR", "ACE", "SOL", "ARIRANG", "HANARO",
    "KOSEF", "PLUS", "RISE", "TIMEFOLIO", "WOORI", "히어로즈", "마이티", "ETN", "스팩"
)

def is_pure_stock(name):
    if not name:
        return False
    for kw in ETF_KEYWORDS:
        if kw in name.upper():
            return False
    return True

def to_float(val):
    if val is None:
        return 0.0
    s = str(val).replace(",", "").replace("+", "").replace("%", "").strip()
    if not s or s == "-":
        return 0.0
    try:
        return float(s)
    except Exception:
        return 0.0

def get_popular_top10():
    """네이버 인기 검색 TOP 10 티커 ([수정 2026-12-23] lastsearch2 페이지 폐지 -> 모바일 searchTop API)"""
    try:
        stocks = requests.get("https://m.stock.naver.com/api/stocks/searchTop/all?page=1&pageSize=20",
                              headers=HEADERS, timeout=8).json().get("stocks", [])
        codes = [str(x.get("itemCode", "")) for x in stocks if x.get("stockType") == "domestic"]
        return set([c for c in codes if len(c) == 6][:10])
    except Exception as e:
        print(f"[경고] 인기 검색 조회 실패: {e}")
        return set()

def get_market_alert_watch_codes(codes):
    """현재 시장경보 종목 {코드: '투자경고' 등}
    ([수정 2026-12-23] 시장경보 페이지 폐지 -> 종목 기본정보의 marketAlertType)"""
    alerts, fail = {}, 0
    for code in codes:
        try:
            info = requests.get(f"https://m.stock.naver.com/api/stock/{code}/basic", headers=HEADERS, timeout=6).json()
            text = (info.get("marketAlertType") or {}).get("text", "")
            if text:
                alerts[code] = text
        except Exception:
            fail += 1
    print(f"  - 시장경보: {len(alerts)}종목 (조회 실패 {fail})")
    return alerts

def get_morning_10am_high(ticker, target_date):
    """[수정 2026-12-22] sise_time.naver 폐지 -> 네이버 fchart 1분봉(최근 약 6거래일).
    09:00~10:00 1분봉 종가 중 최고값 (실제 고가보다 0~0.5% 낮을 수 있음 = 보수적 채점).
    조회 불가 시 None -> 호출부에서 일봉 고가 폴백."""
    try:
        target_str = str(target_date).strip()
        if len(target_str) != 8 or not target_str.isdigit():
            return None
        url = f"https://fchart.stock.naver.com/sise.nhn?symbol={ticker}&timeframe=minute&count=3000&requestType=0"
        txt = requests.get(url, headers=HEADERS, timeout=8).text
        best = 0.0
        for row in re.findall(r'data="([^"]+)"', txt):
            parts = row.split("|")
            t = parts[0]
            if len(t) >= 12 and t[:8] == target_str and 900 <= int(t[8:12]) <= 1000:
                best = max(best, to_float(parts[4]))
        return best if best > 0 else None
    except Exception:
        return None

def get_major_universe():
    """코스피/코스닥 시가총액 및 거래 활발 상위 순수 개별주(ETF 제외) 확보"""
    tickers = {}
    for market in ["KOSPI", "KOSDAQ"]:
        for page in [1, 2, 3, 4]:
            url = f"https://m.stock.naver.com/api/stocks/marketValue/{market}?page={page}&pageSize=50"
            try:
                res = requests.get(url, headers=HEADERS, timeout=8)
                if res.status_code == 200:
                    stocks = res.json().get("stocks", [])
                    for s in stocks:
                        code = s.get("itemCode")
                        name = s.get("stockName")
                        if code and name and is_pure_stock(name):
                            tickers[code] = name
                            MARKET_OF[code] = market
            except Exception:
                pass
    return tickers

def get_ticker_sector_map(universe_codes):
    """[수정 2026-12-22] 업종 목록 페이지 구조 변경 -> 네이버 모바일 업종 API (79개 업종, 페이지당 100)"""
    sector_map = {}
    try:
        groups = requests.get("https://m.stock.naver.com/api/stocks/industry?page=1&pageSize=100",
                              headers=HEADERS, timeout=8).json().get("groups", [])
        for g in groups:
            for page in range(1, 6):
                try:
                    r = requests.get(f"https://m.stock.naver.com/api/stocks/industry/{g['no']}?page={page}&pageSize=100",
                                     headers=HEADERS, timeout=8)
                    stocks = r.json().get("stocks", [])
                except Exception:
                    break
                for st in stocks:
                    c = str(st.get("itemCode", ""))
                    if c in universe_codes and c not in sector_map:
                        sector_map[c] = g.get("name", "기타")
                if len(stocks) < 100:
                    break
                time.sleep(0.1)
    except Exception:
        pass
    print(f"  - 섹터 매핑: {len(sector_map)}/{len(universe_codes)}종목")
    return sector_map

def build_daily_sector_stats(days_to_scan, chart_cache, sector_map, top30_by_day):
    """
    [핵심] 과거 모든 거래일(D0)별로 어떤 섹터가 강세였는지 일봉 캐시로 초고속 역산
    - 조건 A: 해당 일자(D0)에 섹터 내 유니버스 평균 등락률이 +1.5% 이상이면서 당일 상위 TOP 5 섹터인 경우
    - 조건 B: 해당 일자(D0) 거래대금 상위 30위 양봉 주도주 안에 동일 섹터 종목이 2개 이상 동반 진입한 경우 (주도 섹터 집중)
    """
    hot_sectors_by_day = {}
    sector_fluc_by_day = {}
    sector_lead_cnt_by_day = {}

    for d_str in days_to_scan:
        sec_flucs = {}
        for code, df_c in chart_cache.items():
            sec = sector_map.get(code, "")
            if not sec or sec == "기타":
                continue
            sub = df_c[df_c["Date"] == d_str]
            if not sub.empty:
                fluc = float(sub.iloc[0]["Fluc"])
                sec_flucs.setdefault(sec, []).append(fluc)

        avg_sec_map = {sec: round(sum(vals) / len(vals), 2) for sec, vals in sec_flucs.items() if len(vals) >= 2}
        sector_fluc_by_day[d_str] = avg_sec_map

        sorted_secs = sorted(avg_sec_map.items(), key=lambda x: x[1], reverse=True)
        top_fluc_secs = set([sec for sec, avg_f in sorted_secs[:5] if avg_f >= 1.5])

        lead_counts = {}
        for _, code in top30_by_day.get(d_str, []):
            sec = sector_map.get(code, "")
            if sec and sec != "기타":
                lead_counts[sec] = lead_counts.get(sec, 0) + 1
        sector_lead_cnt_by_day[d_str] = lead_counts

        multi_lead_secs = set([sec for sec, cnt in lead_counts.items() if cnt >= 2 and avg_sec_map.get(sec, 0.0) >= 0.5])

        hot_sectors_by_day[d_str] = top_fluc_secs.union(multi_lead_secs)

    return hot_sectors_by_day, sector_fluc_by_day, sector_lead_cnt_by_day

def get_naver_chart_df(ticker, count=260):
    """일봉 로드 (개별주 및 KOSPI 지수 공통 지원, 1년=260거래일 대응)"""
    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={ticker}&timeframe=day&count={count}&requestType=0"
    try:
        res = requests.get(url, headers=HEADERS, timeout=8)
        root = ET.fromstring(res.text)
        rows = []
        for item in root.findall(".//item"):
            d = item.attrib.get("data", "").split("|")
            if len(d) >= 6:
                rows.append({
                    "Date": d[0].strip(),
                    "Open": to_float(d[1]),
                    "High": to_float(d[2]),
                    "Low": to_float(d[3]),
                    "Close": to_float(d[4]),
                    "Volume": to_float(d[5])
                })
        df = pd.DataFrame(rows)
        if not df.empty:
            df["Prev_Close"] = df["Close"].shift(1)
            df["Fluc"] = ((df["Close"] - df["Prev_Close"]) / df["Prev_Close"] * 100).fillna(0.0)
            df["Is_Bullish"] = (df["Close"] > df["Open"]) & (df["Fluc"] >= 1.0)
            df["Is_Candle_Plus"] = df["Close"] > df["Open"]
            df["Val_Approx"] = df["Close"] * df["Volume"]
        return df
    except Exception:
        return pd.DataFrame()

def get_investor_data(ticker, max_pages=8):
    """기관/외국인 순매수 수량 {YYYYMMDD: (기관, 외국인)}, 최근 max_pages*20거래일
    ([수정 2026-12-23] page 값이 무시되고 frgn 페이지도 폐지됨 -> bizdate로 60일씩 과거로 이동)"""
    inv_map = {}
    need, before = max_pages * 20, ""
    while len(inv_map) < need:
        url = f"https://m.stock.naver.com/api/stock/{ticker}/trend?pageSize=60" + (f"&bizdate={before}" if before else "")
        items = None
        for _ in range(2):
            try:
                items = requests.get(url, headers=HEADERS, timeout=6).json()
                break
            except Exception:
                time.sleep(0.3)
        if not isinstance(items, list) or not items:
            break
        size = len(inv_map)
        for item in items:
            inv_map[str(item.get("bizdate", ""))] = (
                to_float(item.get("organPureBuyQuant", 0)), to_float(item.get("foreignerPureBuyQuant", 0)))
        before = str(items[-1].get("bizdate", ""))
        if len(inv_map) == size:
            break
    return inv_map

def get_kospi_market_investor(max_pages=28, dates=None):
    """[수정 2026-12-22] investorDealTrendDay 폐지 -> m.stock 지수 수급 API (일자별 조회, 억원 단위)
    반환: {YYYYMMDD: (기관, 외국인)}"""
    mkt_map = {}
    if not dates:
        dates = []
        d = now
        for _ in range(max_pages * 14):
            if d.weekday() < 5:
                dates.append(d.strftime("%Y%m%d"))
            d -= datetime.timedelta(days=1)
    for dt_str in dates:
        try:
            j = requests.get(f"https://m.stock.naver.com/api/index/KOSPI/trend?bizdate={dt_str}",
                             headers=HEADERS, timeout=6).json()
            if str(j.get("bizdate")) != dt_str:
                continue
            inst = to_float(j.get("institutionalValue", 0))
            frgn = to_float(j.get("foreignValue", 0))
            if inst != 0.0 or frgn != 0.0:
                mkt_map[dt_str] = (inst, frgn)
        except Exception:
            continue
    return mkt_map

def check_overheat_warning_imminent(code, df_until, fluc0, c0, val0, avg_val_20d, alert_watch_codes=None):
    """
    20시 KRX 단기과열(단일가)·투자경고 확정 공시 전 사전 예측용 휴리스틱
    - 당일 실시간 시장경보/예고 포착 + 일봉 기반 3일(+42%↑)/5일(+55%↑)/15일(+90%↑) 및 단기과열 요건 역산
    """
    reasons = []
    if alert_watch_codes and code in alert_watch_codes and fluc0 > 0:
        reasons.append("시장경보·예고포착")

    closes = df_until["Close"].astype(float).tolist()
    highs = df_until["High"].astype(float).tolist()
    lows = df_until["Low"].astype(float).tolist()
    opens = df_until["Open"].astype(float).tolist()

    is_15d_close_high = (len(closes) >= 15) and (c0 >= max(closes[-15:]) * 0.998)
    ret_3d = ((c0 - closes[-4]) / closes[-4] * 100) if len(closes) >= 4 and closes[-4] > 0 else 0.0
    ret_5d = ((c0 - closes[-6]) / closes[-6] * 100) if len(closes) >= 6 and closes[-6] > 0 else 0.0
    ret_15d = ((c0 - closes[-16]) / closes[-16] * 100) if len(closes) >= 16 and closes[-16] > 0 else 0.0

    if is_15d_close_high and (ret_3d >= 42.0 or ret_5d >= 55.0 or ret_15d >= 90.0):
        reasons.append("투경임계근접")

    last3_flucs = df_until["Fluc"].iloc[-3:].astype(float).tolist() if len(df_until) >= 3 else [fluc0]
    is_3d_up = len(last3_flucs) == 3 and all(x > 0 for x in last3_flucs)
    o0 = float(opens[-1]) if opens[-1] > 0 else c0
    h0 = float(highs[-1])
    l0 = float(lows[-1])
    day_range_pct = ((h0 - l0) / o0 * 100) if o0 > 0 else 0.0
    vol_surge = (avg_val_20d > 0) and (val0 >= avg_val_20d * 5.0)

    if is_3d_up and (ret_3d >= 30.0 or (vol_surge and day_range_pct >= 12.0)):
        reasons.append("단기과열임박")

    is_warn = 1 if len(reasons) > 0 else 0
    return is_warn, reasons

def evaluate_signals(
    code, target_day, d_m1, d_m2, chart_cache, inv_cache, pop_set, sector_map, hot_sectors_by_day,
    alert_watch_codes=None
):
    """특정 기준일(D0)의 14대 시그널(S1~S14) + 과열·경고 주의 플래그(R1_과열경고임박) 산출"""
    df_c = chart_cache[code]
    df_until = df_c[df_c["Date"] <= target_day]
    cur = df_until.iloc[-1]
    c0 = float(cur["Close"])
    h0 = float(cur["High"])
    fluc0 = float(cur["Fluc"])
    val0 = float(cur["Val_Approx"])

    high_60d = float(df_until["High"].iloc[-60:].max())
    avg_val_20d = float(df_until["Val_Approx"].iloc[-21:-1].mean()) if len(df_until) > 20 else val0
    ma5 = float(df_until["Close"].iloc[-5:].mean())
    ma20 = float(df_until["Close"].iloc[-20:].mean())
    ma60 = float(df_until["Close"].iloc[-60:].mean()) if len(df_until) >= 60 else ma20

    inv_data = inv_cache.get(code, {})
    inst_0, for_0 = inv_data.get(target_day, (0.0, 0.0))
    inst_m1, for_m1 = inv_data.get(d_m1, (0.0, 0.0))
    inst_m2, for_m2 = inv_data.get(d_m2, (0.0, 0.0))

    sec_name = sector_map.get(code, "기타")
    hot_secs_today = hot_sectors_by_day.get(target_day, set())

    s1_pop = 1 if (code in pop_set) else 0
    s2_for = 1 if for_0 > 0 else 0
    s3_for3 = 1 if (for_0 > 0 and for_m1 > 0 and for_m2 > 0) else 0
    s4_inst = 1 if inst_0 > 0 else 0
    s5_inst3 = 1 if (inst_0 > 0 and inst_m1 > 0 and inst_m2 > 0) else 0
    s6_high = 1 if c0 >= high_60d * 0.95 else 0
    s7_vol = 1 if (avg_val_20d > 0 and val0 >= avg_val_20d * 2.5) else 0
    s8_twin = 1 if (s2_for == 1 and s4_inst == 1) else 0
    s9_major = 1 if ((s2_for == 1 or s4_inst == 1) and val0 >= avg_val_20d * 1.5) else 0
    s10_candle = 1 if (fluc0 >= 3.0 and h0 > 0 and c0 >= h0 * 0.98) else 0
    s11_trend = 1 if (ma5 > ma20 > ma60) else 0
    s12_scombo = 1 if (s8_twin == 1 and (s6_high == 1 or s10_candle == 1)) else 0
    s13_hot_sec = 1 if (sec_name != "기타" and sec_name in hot_secs_today) else 0
    s14_limit_up = 1 if (fluc0 >= 29.5 or (fluc0 >= 29.0 and h0 > 0 and c0 >= h0 * 0.995)) else 0

    r1_warn, warn_reasons = check_overheat_warning_imminent(
        code, df_until, fluc0, c0, val0, avg_val_20d, alert_watch_codes=alert_watch_codes
    )

    sig_dict = {
        "S1_인기검색TOP10": s1_pop,
        "S2_외국인순매수": s2_for,
        "S3_외국인3일연속": s3_for3,
        "S4_기관순매수": s4_inst,
        "S5_기관3일연속": s5_inst3,
        "S6_신고가가시권": s6_high,
        "S7_거래대금폭발": s7_vol,
        "S8_외인기관양매수": s8_twin,
        "S9_메이저수급집중": s9_major,
        "S10_꽉찬양봉마감": s10_candle,
        "S11_이평선정배열": s11_trend,
        "S12_S급복합시그널": s12_scombo,
        "S13_당일강세섹터": s13_hot_sec,
        "S14_상한가마감": s14_limit_up,
        "R1_과열경고임박": r1_warn,
    }
    pos_sig_cols = [k for k in sig_dict.keys() if re.match(r"^S\d+_", k)]
    sig_count = sum(sig_dict[k] for k in pos_sig_cols)

    traits = []
    if r1_warn:
        traits.append(f"⚠️과열경고주의({','.join(warn_reasons)})")
    if s14_limit_up:
        traits.append("🔒상한가마감(D1가중)")
    if s13_hot_sec:
        traits.append(f"🚀강세섹터({sec_name})")
    if s1_pop:
        traits.append("🔥인기TOP10")
    if s8_twin:
        traits.append("양매수")
    elif s2_for:
        traits.append("외인매수")
    elif s4_inst:
        traits.append("기관매수")
    if s3_for3 or s5_inst3:
        traits.append("3일연속수급")
    if s9_major:
        traits.append("메이저수급")
    if s6_high:
        traits.append("신고가가시권")
    if s7_vol:
        traits.append("대금폭발")
    if s10_candle:
        traits.append("꽉찬양봉")
    if s11_trend:
        traits.append("정배열")

    return c0, fluc0, sig_dict, sig_count, (", ".join(traits) if traits else "양봉 주도주")

def estimate_combo_win_rate(sig_dict, bet_stage, hist_df, pos_sig_cols, detail=None):
    """
    [신설] 특정 종목(bet_stage: 'D0'|'D1'|'D2')이 보유한 시그널 조합의
    과거 누적(hist_df) 기준 종합 예상 승률(%) 산출 (미래 데이터 누수 방지).
    - 1순위: 보유한 핵심 시그널 중 상위 3개 교집합(표본 >= 5건)의 실제 승률
    - 2순위: 보유 시그널 개별 승률 가중 평균 (표본 부족 시)
    - R1_과열경고임박 == 1이면 -8.0%p 페널티 적용
    - detail(dict)을 주면 가감점 전 추정값(raw)과 전체 평균(base)을 담아 준다 (표시용 보정 승률 계산에만 사용)
    """
    win_col = {"D0": "Bet1_Win_3Pct", "D1": "Bet2_Win_3Pct", "D2": "Bet3_Win_3Pct"}[bet_stage]
    if hist_df.empty or win_col not in hist_df.columns:
        base_wr = 50.0
        if detail is not None:
            detail.update(raw=base_wr, base=base_wr)
        penalty = -8.0 if sig_dict.get("R1_과열경고임박", 0) == 1 else 0.0
        return round(max(0.0, min(100.0, base_wr + penalty)), 1), 0, "기본값"

    active_cols = [c for c in pos_sig_cols if sig_dict.get(c, 0) == 1 and c in hist_df.columns]
    if not active_cols:
        base_wr = round(float(hist_df[win_col].mean()) * 100, 1)
        if detail is not None:
            detail.update(raw=base_wr, base=base_wr)
        penalty = -8.0 if sig_dict.get("R1_과열경고임박", 0) == 1 else 0.0
        return round(max(0.0, min(100.0, base_wr + penalty)), 1), len(hist_df), "모수평균"

    # 개별 시그널 승률 계산 후 상위 3개 시그널 추출
    indiv_rates = []
    for c in active_cols:
        sub = hist_df[hist_df[c] == 1]
        if len(sub) >= 3:
            indiv_rates.append((c, float(sub[win_col].mean()) * 100, len(sub)))

    indiv_rates.sort(key=lambda x: x[1], reverse=True)
    top_cols = [x[0] for x in indiv_rates[:3]]

    # 1순위: 상위 시그널 교집합(3개 -> 2개 순차 탐색, 표본 >= 5건)
    est_wr = None
    sample_n = 0
    method = "개별평균"
    for k in [3, 2]:
        if len(top_cols) >= k:
            mask = pd.Series(True, index=hist_df.index)
            for c in top_cols[:k]:
                mask = mask & (hist_df[c] == 1)
            inter = hist_df[mask]
            if len(inter) >= 5:
                est_wr = float(inter[win_col].mean()) * 100
                sample_n = len(inter)
                method = f"교집합({k}개)"
                break

    # 2순위: 개별 시그널 평균
    if est_wr is None:
        if indiv_rates:
            est_wr = sum(x[1] for x in indiv_rates) / len(indiv_rates)
            sample_n = min(x[2] for x in indiv_rates)
        else:
            est_wr = float(hist_df[win_col].mean()) * 100
            sample_n = len(hist_df)

    if detail is not None:
        detail.update(raw=est_wr, base=float(hist_df[win_col].mean()) * 100)

    # D0 상한가 보너스 / R1 과열경고 페널티
    if bet_stage == "D0" and sig_dict.get("S14_상한가마감", 0) == 1:
        est_wr += 3.0
    if sig_dict.get("R1_과열경고임박", 0) == 1:
        est_wr -= 8.0

    return round(max(0.0, min(100.0, est_wr)), 1), int(sample_n), method

def build_newheart_context(chart_cache, sector_map, days):
    """뉴하트 검색식을 네이버 일봉으로 재현하기 위한 날짜별 자료 (유니버스: 코스피·코스닥 시총 상위 각 200위)
    - leads: 주도주 검색식 = 거래대금 상위 30 & 등락률 +1% 이상
    - kki: 끼도주 종베 검색식 = 거래대금 상위 35 & 양봉 & 등락률 상위(+7%로 대신) & 120봉 최고 종가"""
    leads, kki, sec_cnt = {}, {}, {}
    by_day = {d: [] for d in days}
    for code, df_c in chart_cache.items():
        high120 = df_c["Close"].rolling(120, min_periods=60).max()
        for d, o, c, fl, val, hc in zip(df_c["Date"], df_c["Open"], df_c["Close"], df_c["Fluc"], df_c["Val_Approx"], high120):
            if d in by_day:
                by_day[d].append((val, code, fl, c >= o, c >= hc))
    for d, rows in by_day.items():
        rows.sort(reverse=True)
        leads[d] = [r[1] for r in rows[:TOP_N_VOL] if r[2] >= 1.0]
        kki[d] = [r[1] for r in rows[:KKI_TOP_VOL] if r[3] and r[2] >= KKI_MIN_FLUC and r[4]]
        cnt = {}
        for code in leads[d]:
            sec = sector_map.get(code, "기타")
            if sec != "기타":
                cnt[sec] = cnt.get(sec, 0) + 1
        sec_cnt[d] = cnt
    index_up = {}
    for mk in ("KOSPI", "KOSDAQ"):
        df_i = get_naver_chart_df(mk, count=260)
        index_up[mk] = {} if df_i.empty else dict(zip(df_i["Date"], df_i["Close"] > df_i["Close"].rolling(20).mean()))
    return {"days": list(days), "leads": leads, "kki": kki, "sec_cnt": sec_cnt, "index_up": index_up}

def strong_days_2w(ctx, sector, d0):
    """d0 직전 10거래일 중 주도주 검색식에 같은 섹터가 2종목 이상 뜬 날 수"""
    if d0 not in ctx["days"]:
        return 0
    pos = ctx["days"].index(d0)
    return sum(ctx["sec_cnt"][d].get(sector, 0) >= 2 for d in ctx["days"][max(0, pos - 10):pos])

def newheart_bonus(ctx, chart_cache, sector_map, code, d0, bet_day):
    """D0에 뜬 종목을 bet_day 종가에 살 때의 (가점, 표시 문구). 지수 20일선은 bet_day 기준."""
    if ctx is None or bet_day < BONUS_START or code not in chart_cache or d0 not in ctx["sec_cnt"]:
        return 0.0, ""
    df_c = chart_cache[code]
    df_u = df_c[df_c["Date"] <= d0]
    if df_u.empty or str(df_u["Date"].iloc[-1]) != d0:
        return 0.0, ""
    cur = df_u.iloc[-1]
    high_close = float(df_u["Close"].iloc[-120:].max())
    is_high = len(df_u) >= 60 and cur["Close"] >= high_close
    is_kki = is_high and cur["Fluc"] >= KKI_MIN_FLUC and cur["Close"] >= cur["Open"]
    market = MARKET_OF.get(code, "KOSPI")
    up = ctx["index_up"].get(market, {}).get(bet_day)

    score, tags = 0.0, []
    def add(key, label):
        nonlocal score
        score += BONUS[key]
        tags.append(f"{label}+{BONUS[key]:g}")
    if is_high:
        add("신고가", "신고가")
    elif cur["Close"] >= high_close * 0.95:
        tags.append("신고가도전(0)")
    if is_kki and up:
        add("끼도주종베", "끼도주·지수20일선위")
    elif is_kki:
        tags.append("⚠️끼도주·지수20일선아래(0)")
    sec = sector_map.get(code, "기타")
    cnt = ctx["sec_cnt"][d0]
    if sec != "기타":
        days_2w = strong_days_2w(ctx, sec, d0)
        if days_2w >= 3:
            add("2주강세섹터", f"2주강세섹터({days_2w}일)")
        if cnt.get(sec, 0) >= 2 and cnt[sec] == max(cnt.values()):
            add("오늘뭉친섹터", f"뭉친섹터({cnt[sec]}종목)")
    return score, ", ".join(tags)

def get_market_flow():
    """코스피 시장 전체 외국인·기관·프로그램 순매수(억원). 종목별 프로그램 매매는 네이버에 없음."""
    try:
        j = requests.get("https://m.stock.naver.com/api/index/KOSPI/integration", headers=HEADERS, timeout=8).json()
        deal, prog = j.get("dealTrendInfo") or {}, j.get("programTrendInfo") or {}
        return {"date": str(deal.get("bizdate", "")), "외국인": deal.get("foreignValue"), "기관": deal.get("institutionalValue"),
                "프로그램": prog.get("indexTotalReal") if prog.get("bizdate") == deal.get("bizdate") else None}
    except Exception:
        return {}

def build_newheart_section(ctx, universe, chart_cache, sector_map, day0):
    """리포트용: 지수 20일선, 시장 수급, 주도주·끼도주 검색식 판독"""
    sec = [f"\n### 🧭 뉴하트 검색식 판독 ({day0})"]
    pos = []
    for mk, nm in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
        up = ctx["index_up"][mk].get(day0)
        pos.append(f"{nm} 20일선 {'확인 불가' if up is None else ('위 ✅' if up else '아래 ⚠️')}")
    sec.append(f"- **지수 위치:** {' / '.join(pos)} (20일선 위일 때만 끼도주 가점)")
    flow = get_market_flow()
    if flow.get("date") == day0:
        sec.append("- **코스피 수급(억원):** " + " / ".join(f"{k} {flow[k]}" for k in ("외국인", "기관", "프로그램") if flow.get(k)))
    ranked = sorted(ctx["sec_cnt"].get(day0, {}).items(), key=lambda x: -x[1])
    txt = [f"**{nm}** {n}종목(직전 2주 {strong_days_2w(ctx, nm, day0)}일 강세)" for nm, n in ranked if n >= 2][:4]
    sec.append(f"- **주도주 검색식에 뭉친 섹터:** {', '.join(txt) if txt else '2종목 이상 뭉친 섹터 없음'}")
    names = []
    for code in ctx["kki"].get(day0, []):
        cur = chart_cache[code][chart_cache[code]["Date"] == day0].iloc[0]
        names.append(f"**{universe.get(code, code)}**(+{cur['Fluc']:.1f}%, {sector_map.get(code, '기타')})")
    sec.append(f"- **끼도주 종베 검색식(신고가):** {', '.join(names) if names else '없음'}")
    return sec

def rank_top3_pool(pool, limit=3):
    """
    [2026-12-23] 종합 TOP 3 정렬: 보정 점수(공식 승률 + 가점) -> 동점이면 D0 거래대금 순위 -> 시그널 수.
    공식 승률(Est_Win_Rate) 값은 바꾸지 않는다. Official_Rank = 가점 없이 공식 승률로만 줄 세운 순위.
    """
    def unique_by_ticker(items):
        seen, out = set(), []
        for it in items:
            if it["Ticker"] not in seen:
                seen.add(it["Ticker"])
                out.append(it)
        return out

    for it in pool:
        it["Adj_Score"] = round(it["Est_Win_Rate"] + it.get("Bonus", 0.0), 1)
    official = unique_by_ticker(sorted(pool, key=lambda x: (-x["Est_Win_Rate"], x["D0_Rank"], -x["Sig_Count"])))
    off_rank = {it["Ticker"]: n for n, it in enumerate(official, 1)}
    ranked = unique_by_ticker(sorted(pool, key=lambda x: (-x["Adj_Score"], x["D0_Rank"], -x["Sig_Count"])))
    for it in ranked:
        it["Official_Rank"] = off_rank[it["Ticker"]]
    return ranked[:limit]

def load_locked_top3(top3_df, day):
    """이미 고정된 그날의 TOP 3를 리포트에 쓰는 모양으로 되살린다. 고정된 기록이 없으면 빈 목록."""
    if top3_df.empty or any(c not in top3_df.columns for c in TOP3_LOCK_COLS):
        return []
    sub = top3_df[(top3_df["Trade_Date"].astype(str) == str(day)) & top3_df["Locked_At"].fillna("").astype(str).ne("")]
    items = []
    for _, r in sub.sort_values("Top3_Rank").iterrows():
        it = {k: ("" if pd.isna(v) else v) for k, v in r.to_dict().items()}
        it["Ticker"] = str(it["Ticker"]).zfill(6)
        for c in ("D0_Rank", "Official_Rank", "Sig_Count", "Sample_N"):
            it[c] = int(float(it[c]))
        items.append(it)
    return items

def build_and_update_top3_db(
    db_df, all_days, chart_cache, pos_sig_cols, today_b1, today_b2, today_b3, day_0_latest, sector_map,
    ctx=None, alerts=None
):
    """
    [신설 핵심 엔진] D0(1차) + D1(2차) + D2(3차) 통합 종합 추천 TOP 3 영구 DB 구축 및 채점
    1) 과거 거래일(trade_date): 해당일 기준 D0(Base_Date==T), D1(D1_Date==T), D2(D2_Date==T)의
       TOP 5 후보를 한 테이블에 모아 (과거 데이터만으로 계산한) 종합 예상 승률 상위 3종목 선정 및 채점.
    2) 최근 거래일(어제 추천 -> 오늘 검증): 네이버 09:00~10:00 분봉 최고가(Morning10) 정밀 채점 시도!
       (조회 성공 시 Morning10_Max_Ret / Morning10_Win_3Pct 기록, 과거 일자는 Daily_Max_Ret 폴백)
    3) 당일(day_0_latest) 마감 시점의 신규 종합 추천 TOP 3도 '대기' 상태로 DB에 영구 기록!
    """
    if os.path.exists(TOP3_DB_FILE):
        try:
            top3_df = pd.read_csv(TOP3_DB_FILE, dtype={"Trade_Date": str, "Next_Date": str, "Ticker": str})
            if "Top3_Logic_V1" not in top3_df.columns:
                top3_df = pd.DataFrame()
        except Exception:
            top3_df = pd.DataFrame()
    else:
        top3_df = pd.DataFrame()

    # 1. 기존 '대기' 행 중 이제 Next_Date(다음 거래일) 일봉/분봉이 열린 행 우선 정밀 채점
    if not top3_df.empty and "Status" in top3_df.columns:
        for idx, row in top3_df[top3_df["Status"] == "대기"].iterrows():
            t_dt = str(row["Trade_Date"])
            code = str(row["Ticker"]).zfill(6)
            if t_dt not in all_days or code not in chart_cache:
                continue
            t_pos = all_days.index(t_dt)
            if t_pos + 1 >= len(all_days):
                continue
            next_dt = all_days[t_pos + 1]
            if is_day_unfinished(next_dt):
                continue  # 오늘 장이 덜 끝났으면 채점하지 않고 '대기' 유지 (장중 고가로 굳는 것 방지)
            df_c = chart_cache[code]
            sub_cur = df_c[df_c["Date"] == t_dt]
            sub_nxt = df_c[df_c["Date"] == next_dt]
            if sub_cur.empty or sub_nxt.empty:
                continue
            base_close = float(sub_cur.iloc[0]["Close"])
            nxt_high = float(sub_nxt.iloc[0]["High"])
            if base_close <= 0:
                continue

            daily_ret = round(((nxt_high - base_close) / base_close) * 100, 2)
            daily_win = 1 if daily_ret >= 3.0 else 0

            # 최근 3거래일 이내면 09:00~10:00 분봉 최고가 정밀 조회 시도
            m10_high = get_morning_10am_high(code, next_dt) if next_dt in all_days[-3:] else None
            if m10_high is not None and m10_high > 0:
                m10_ret = round(((m10_high - base_close) / base_close) * 100, 2)
                m10_win = 1 if m10_ret >= 3.0 else 0
                eval_mode = "10시전분봉"
                final_ret, final_win = m10_ret, m10_win
            else:
                m10_ret, m10_win = None, None
                eval_mode = "일봉고가"
                final_ret, final_win = daily_ret, daily_win

            top3_df.at[idx, "Next_Date"] = next_dt
            top3_df.at[idx, "Base_Close"] = int(base_close)
            top3_df.at[idx, "Daily_Max_Ret"] = daily_ret
            top3_df.at[idx, "Daily_Win_3Pct"] = daily_win
            top3_df.at[idx, "Morning10_Max_Ret"] = m10_ret
            top3_df.at[idx, "Morning10_Win_3Pct"] = m10_win
            top3_df.at[idx, "Final_Max_Ret"] = final_ret
            top3_df.at[idx, "Final_Win_3Pct"] = final_win
            top3_df.at[idx, "Eval_Mode"] = eval_mode
            top3_df.at[idx, "Status"] = "완료"

    # 2. 과거 history_db.csv 기반 미기록 거래일 백필 (누적/월별/주별 즉시 산출용)
    existing_trade_dates = set(top3_df["Trade_Date"].dropna().astype(str).unique()) if not top3_df.empty else set()
    top5_only = db_df[db_df["Is_Top5"] == 1].copy()

    # Trade_Date 후보: db_df의 Base_Date들 중 다음 거래일이 확정된 날
    candidate_trade_dates = sorted(list(set(
        db_df["Base_Date"].dropna().astype(str).tolist()
        + db_df["D1_Date"].dropna().astype(str).tolist()
        + db_df["D2_Date"].dropna().astype(str).tolist()
    )))
    # 최소 10거래일 누적 이후부터 백필 (초기 과적합 방지)
    unique_base_dates = sorted(db_df["Base_Date"].dropna().astype(str).unique())
    min_backfill_date = unique_base_dates[10] if len(unique_base_dates) > 10 else unique_base_dates[0]

    new_top3_rows = []
    for t_dt in candidate_trade_dates:
        if t_dt < min_backfill_date or t_dt in existing_trade_dates or t_dt >= day_0_latest:
            continue
        if t_dt not in all_days:
            continue
        t_pos = all_days.index(t_dt)
        if t_pos + 1 >= len(all_days):
            continue
        next_dt = all_days[t_pos + 1]
        if is_day_unfinished(next_dt):
            continue

        # 미래 누수 방지: 1·2·3차 결과가 t_dt까지 모두 나온 행만 사용 (당일 추천 계산과 같은 기준)
        hist_past = db_df[db_df["D3_Date"].astype(str) <= t_dt]
        if len(hist_past) < 30:
            continue

        pool = []
        # D0 후보 (Base_Date == t_dt)
        for _, r in top5_only[top5_only["Base_Date"] == t_dt].iterrows():
            s_dict = {c: int(r[c]) for c in pos_sig_cols if c in r}
            if "R1_과열경고임박" in r:
                s_dict["R1_과열경고임박"] = int(r["R1_과열경고임박"])
            est_wr, smp, mtd = estimate_combo_win_rate(s_dict, "D0", hist_past, pos_sig_cols)
            pool.append({
                "Stage": "D0(1차)", "Ticker": str(r["Ticker"]).zfill(6), "Name": r["Name"],
                "Sector": r.get("Sector", "기타"), "Sig_Count": int(r["Sig_Count"]),
                "Est_Win_Rate": est_wr, "Sample_N": smp, "Est_Method": mtd, "D0_Date": str(r["Base_Date"]),
                "D0_Rank": int(r["Rank"]), "Base_Close": int(r["D0_Close"]), "Daily_Max_Ret": float(r["Bet1_Max_Ret"]),
                "Daily_Win_3Pct": int(r["Bet1_Win_3Pct"])
            })
        # D1 후보 (D1_Date == t_dt)
        for _, r in top5_only[top5_only["D1_Date"] == t_dt].iterrows():
            s_dict = {c: int(r[c]) for c in pos_sig_cols if c in r}
            if "R1_과열경고임박" in r:
                s_dict["R1_과열경고임박"] = int(r["R1_과열경고임박"])
            est_wr, smp, mtd = estimate_combo_win_rate(s_dict, "D1", hist_past, pos_sig_cols)
            pool.append({
                "Stage": "D1(2차)", "Ticker": str(r["Ticker"]).zfill(6), "Name": r["Name"],
                "Sector": r.get("Sector", "기타"), "Sig_Count": int(r["Sig_Count"]),
                "Est_Win_Rate": est_wr, "Sample_N": smp, "Est_Method": mtd, "D0_Date": str(r["Base_Date"]),
                "D0_Rank": int(r["Rank"]), "Base_Close": int(r["D1_Close"]), "Daily_Max_Ret": float(r["Bet2_Max_Ret"]),
                "Daily_Win_3Pct": int(r["Bet2_Win_3Pct"])
            })
        # D2 후보 (D2_Date == t_dt)
        for _, r in top5_only[top5_only["D2_Date"] == t_dt].iterrows():
            s_dict = {c: int(r[c]) for c in pos_sig_cols if c in r}
            if "R1_과열경고임박" in r:
                s_dict["R1_과열경고임박"] = int(r["R1_과열경고임박"])
            est_wr, smp, mtd = estimate_combo_win_rate(s_dict, "D2", hist_past, pos_sig_cols)
            pool.append({
                "Stage": "D2(3차)", "Ticker": str(r["Ticker"]).zfill(6), "Name": r["Name"],
                "Sector": r.get("Sector", "기타"), "Sig_Count": int(r["Sig_Count"]),
                "Est_Win_Rate": est_wr, "Sample_N": smp, "Est_Method": mtd, "D0_Date": str(r["Base_Date"]),
                "D0_Rank": int(r["Rank"]), "Base_Close": int(r["D2_Close"]), "Daily_Max_Ret": float(r["Bet3_Max_Ret"]),
                "Daily_Win_3Pct": int(r["Bet3_Win_3Pct"])
            })

        if not pool:
            continue

        for it in pool:
            it["Bonus"], it["Bonus_Tags"] = newheart_bonus(ctx, chart_cache, sector_map, it["Ticker"], it["D0_Date"], t_dt)

        # 보정 점수 -> (동점 시) D0 거래대금 순위 -> 시그널 수 순 정렬, 중복 종목 제거하여 TOP 3 확정
        for rank_no, item in enumerate(rank_top3_pool(pool), 1):
            # 최근 3거래일 내 next_dt면 10시 전 분봉 정밀 조회 시도
            m10_high = get_morning_10am_high(item["Ticker"], next_dt) if next_dt in all_days[-3:] else None
            if m10_high is not None and m10_high > 0 and item["Base_Close"] > 0:
                m10_ret = round(((m10_high - item["Base_Close"]) / item["Base_Close"]) * 100, 2)
                m10_win = 1 if m10_ret >= 3.0 else 0
                eval_mode = "10시전분봉"
                final_ret, final_win = m10_ret, m10_win
            else:
                m10_ret, m10_win = None, None
                eval_mode = "일봉고가"
                final_ret, final_win = item["Daily_Max_Ret"], item["Daily_Win_3Pct"]

            new_top3_rows.append({
                "Trade_Date": t_dt,
                "YearMonth": f"{t_dt[:4]}-{t_dt[4:6]}",
                "Next_Date": next_dt,
                "Top3_Rank": rank_no,
                "Stage": item["Stage"],
                "Ticker": item["Ticker"],
                "Name": item["Name"],
                "Sector": item["Sector"],
                "Sig_Count": item["Sig_Count"],
                "Est_Win_Rate": item["Est_Win_Rate"],
                "Sample_N": item["Sample_N"],
                "Est_Method": item["Est_Method"],
                "Base_Close": item["Base_Close"],
                "Daily_Max_Ret": item["Daily_Max_Ret"],
                "Daily_Win_3Pct": item["Daily_Win_3Pct"],
                "Morning10_Max_Ret": m10_ret,
                "Morning10_Win_3Pct": m10_win,
                "Final_Max_Ret": final_ret,
                "Final_Win_3Pct": final_win,
                "Eval_Mode": eval_mode,
                "Status": "완료",
                "Top3_Logic_V1": 1,
                "Adj_Score": item["Adj_Score"],
                "Bonus_Tags": item["Bonus_Tags"],
            })

    # 3. 금일(day_0_latest) 신규 종합 추천 TOP 3 선정 및 '대기' 등록
    today_pool = []
    for stage_lbl, stage_key, df_cand, d0_date in [
        ("D0(1차)", "D0", today_b1, all_days[-1]), ("D1(2차)", "D1", today_b2, all_days[-2]), ("D2(3차)", "D2", today_b3, all_days[-3])
    ]:
        if df_cand is None or df_cand.empty:
            continue
        for _, r in df_cand.head(5).iterrows():
            s_dict = r.get("Sig_Dict", {})
            det = {}
            est_wr, smp, mtd = estimate_combo_win_rate(s_dict, stage_key, db_df, pos_sig_cols, det)
            code = str(r["Ticker"]).zfill(6)
            base_c = 0
            if code in chart_cache:
                sub_t = chart_cache[code][chart_cache[code]["Date"] == day_0_latest]
                if not sub_t.empty:
                    base_c = int(float(sub_t.iloc[0]["Close"]))
            bonus, bonus_tags = newheart_bonus(ctx, chart_cache, sector_map, code, d0_date, day_0_latest)
            today_pool.append({
                "Stage": stage_lbl, "Ticker": code, "Name": r["Name"],
                "Sector": sector_map.get(code, "기타"), "Sig_Count": int(r["Sig_Count"]),
                "Est_Win_Rate": est_wr, "Sample_N": smp, "Est_Method": mtd,
                "Shrunk_Rate": shrunk_rate(est_wr, det["raw"], smp, det["base"]),
                "D0_Rank": int(r["Rank"]), "Base_Close": base_c, "Traits": r.get("Traits", ""),
                "Bonus": bonus, "Bonus_Tags": bonus_tags, "Alert": (alerts or {}).get(code, "")
            })

    today_top3_list = rank_top3_pool(today_pool)

    # [2026-12-26] 장 마감 뒤 처음 계산한 TOP 3를 그날 추천으로 고정한다.
    # 저녁에 외인·기관 값이 들어온 뒤 다시 돌아도 5시 보고에 나간 추천과 채점 대상이 바뀌지 않는다.
    locked_list = load_locked_top3(top3_df, day_0_latest)
    if locked_list:
        print(f"  - {day_0_latest} TOP 3는 {locked_list[0]['Locked_At']}에 고정됨: 다시 뽑지 않음")
        today_top3_list = locked_list
    elif not top3_df.empty:
        # 고정 전(장중 계산분)이면 최신 계산으로 바꾼다
        top3_df = top3_df[top3_df["Trade_Date"] != day_0_latest].copy()
    locked_at = "" if is_day_unfinished(day_0_latest) else now.strftime("%Y-%m-%d %H:%M")

    for rank_no, item in enumerate([] if locked_list else today_top3_list, 1):
        new_top3_rows.append({
            "Trade_Date": day_0_latest,
            "YearMonth": f"{day_0_latest[:4]}-{day_0_latest[4:6]}",
            "Next_Date": "",
            "Top3_Rank": rank_no,
            "Stage": item["Stage"],
            "Ticker": item["Ticker"],
            "Name": item["Name"],
            "Sector": item["Sector"],
            "Sig_Count": item["Sig_Count"],
            "Est_Win_Rate": item["Est_Win_Rate"],
            "Sample_N": item["Sample_N"],
            "Est_Method": item["Est_Method"],
            "Base_Close": item["Base_Close"],
            "Daily_Max_Ret": None,
            "Daily_Win_3Pct": None,
            "Morning10_Max_Ret": None,
            "Morning10_Win_3Pct": None,
            "Final_Max_Ret": None,
            "Final_Win_3Pct": None,
            "Eval_Mode": "대기",
            "Status": "대기",
            "Top3_Logic_V1": 1,
            "Adj_Score": item["Adj_Score"],
            "Bonus_Tags": item["Bonus_Tags"],
            "Locked_At": locked_at,
            "D0_Rank": item["D0_Rank"],
            "Official_Rank": item["Official_Rank"],
            "Shrunk_Rate": item["Shrunk_Rate"],
            "Traits": item["Traits"],
            "Alert": item["Alert"],
        })

    if new_top3_rows:
        top3_df = pd.concat([top3_df, pd.DataFrame(new_top3_rows)], ignore_index=True)

    if not top3_df.empty:
        top3_df.drop_duplicates(subset=["Trade_Date", "Top3_Rank"], keep="last", inplace=True)
        top3_df.sort_values(by=["Trade_Date", "Top3_Rank"], ascending=[True, True], inplace=True)
        top3_df.to_csv(TOP3_DB_FILE, index=False, encoding="utf-8-sig")

    return top3_df, today_top3_list

def build_top3_report_section(top3_df, today_top3_list, day_0_latest):
    """WIN_RATE_REPORT.md에 삽입할 종합 추천 TOP 3 (D0+D1+D2) 누적/월별/주별 승률 섹션 생성"""
    sec = ["\n---", "## 🏆 0-4. [종합 추천 TOP 3 (D0·D1·D2 통합)] 실제 승률 검증 (누적 · 월별 · 주별)"]
    if top3_df is None or top3_df.empty:
        sec.append("- 아직 검증 완료된 종합 추천 TOP 3 표본이 없습니다.")
        return sec

    done = top3_df[top3_df["Status"] == "완료"].copy()
    if done.empty:
        sec.append("- 검증 완료 표본 대기 중입니다.")
        return sec

    t_dates = sorted(done["Trade_Date"].astype(str).unique())
    m10_done = done[done["Eval_Mode"] == "10시전분봉"]

    def summarize_t3(sub):
        if sub.empty:
            return 0, 0, 0, 0.0, 0.0
        tot = len(sub)
        wins = int((sub["Final_Win_3Pct"] == 1).sum())
        losses = tot - wins
        wr = round(wins / tot * 100, 1)
        avg_r = round(float(sub["Final_Max_Ret"].mean()), 2)
        return tot, wins, losses, wr, avg_r

    sec.append(
        f"- **채점 기준:** 익일 **09:00~10:00 분봉 최고가 +3%↑**(최근 거래일 정밀 채점 {len(m10_done)}건) / "
        f"과거 백필분은 일봉 최고가 +3%↑ 기준 (총 **{len(t_dates)}거래일**, **{len(done)}건** 완료)\n"
    )
    sec.append("| 조회 구간 | 거래일수 | 완료 표본 | 승 / 패 | ⭐ **종합 TOP 3 실제 승률** | 평균 최고수익률 |")
    sec.append("| :--- | :---: | :---: | :---: | :---: | :---: |")

    for label, d_slice in [
        ("🌐 **전체 누적 (All-Time)**", t_dates),
        ("🗓️ **최근 1개월 (20거래일)**", t_dates[-20:]),
        ("⚡ **최근 1주 (5거래일)**", t_dates[-5:]),
    ]:
        sub = done[done["Trade_Date"].isin(d_slice)]
        tot, w, l, wr, avg_r = summarize_t3(sub)
        sec.append(f"| {label} | {len(d_slice)}일 | {tot}건 | {w}승 {l}패 | 🔥 **{wr}%** | **+{avg_r}%** |")

    # 월별 성적표
    sec.extend([
        "\n### 🗓️ 종합 추천 TOP 3 월별(YYYY-MM) 실제 승률",
        "| 년-월 | 완료 표본 | 승 / 패 | ⭐ **월별 실제 승률** | 평균 최고수익률 |",
        "| :---: | :---: | :---: | :---: | :---: |"
    ])
    for ym in sorted(done["YearMonth"].dropna().unique()):
        sub = done[done["YearMonth"] == ym]
        tot, w, l, wr, avg_r = summarize_t3(sub)
        sec.append(f"| **{ym}** | {tot}건 | {w}승 {l}패 | **{wr}%** | +{avg_r}% |")

    # 최근 3거래일 실제 채점 내역
    sec.extend([
        "\n### 🏅 최근 3거래일 종합 추천 TOP 3 실제 채점 내역 (10시 전 분봉 우선)",
        "| 추천일 | 순위 | 구분 | 종목명 (티커) | 예상승률 | 실제최고 | 채점기준 | 결과 |",
        "| :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: |"
    ])
    recent_d = t_dates[-3:]
    for _, r in done[done["Trade_Date"].isin(recent_d)].sort_values(by=["Trade_Date", "Top3_Rank"], ascending=[False, True]).iterrows():
        res_mk = "⭕ **승**" if r["Final_Win_3Pct"] == 1 else "❌ 패"
        sec.append(
            f"| {r['Trade_Date']} | **TOP {int(r['Top3_Rank'])}** | {r['Stage']} | **{r['Name']}** ({r['Ticker']}) | "
            f"{r['Est_Win_Rate']}% | **{r['Final_Max_Ret']:+.2f}%** | {r['Eval_Mode']} | {res_mk} |"
        )

    # 금일 신규 종합 TOP 3
    if today_top3_list:
        sec.extend([
            f"\n### 🎯 금일({day_0_latest}) D0·D1·D2 통합 종합 추천 TOP 3 (익일 10시 전 +3% 자동 채점 대기)",
            "| 순위 | 구분 | 종목명 (티커) | 소속 섹터 | D0 대금순위 | **기존 공식 승률 / 보정 점수** | 표본보정 승률 | 공식 순위 | 뉴하트 검색식 가점 | 보유옵션 | 핵심 시그널 상세 |",
            "| :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :---: | :--- |"
        ])
        for idx, item in enumerate(today_top3_list, 1):
            alert_txt = f" 🚨{item['Alert']}" if item["Alert"] else ""
            sec.append(
                f"| ⭐ **TOP {idx}** | {item['Stage']} | **{item['Name']}** ({item['Ticker']}){alert_txt} | "
                f"{item['Sector']} | {item['D0_Rank']}위 | "
                f"🔥 **{item['Est_Win_Rate']}%** ({item['Est_Method']}) / **{item['Adj_Score']}점** | "
                f"{item['Shrunk_Rate']}% (기록 {item['Sample_N']}건) | {item['Official_Rank']}위 | "
                f"{item['Bonus_Tags'] or '없음'} | {item['Sig_Count']}개 | {item['Traits']} |"
            )
        sec.append(
            "\n- **정렬 기준:** 보정 점수(공식 승률 + 검색식 가점) → 동점이면 D0 거래대금 순위 → 보유옵션 수. "
            "보정 점수는 순서를 정하는 점수이고 승률이 아닙니다. 가점은 2026-12-23 추천부터 적용됩니다. "
            "표본보정 승률은 과거 기록이 적은 승률을 전체 평균 쪽으로 당긴 참고값(상한 75%)이고 순서에는 쓰지 않습니다."
        )

    return sec

def evaluate_inverse_signals(d0_date, df_kospi, kospi_mkt_inv, kodex200_inv, gobbus_inv, df_nasdaq_proxy):
    """특정일(D0) 오후 3시 30분 기준 코스피 인버스(하락) 10대 요건 판독"""
    df_k_until = df_kospi[df_kospi["Date"] <= d0_date]
    if len(df_k_until) < 20:
        return None

    cur = df_k_until.iloc[-1]
    c0 = float(cur["Close"])
    h0 = float(cur["High"])
    fluc0 = float(cur["Fluc"])

    last3 = df_k_until.iloc[-3:]
    last4 = df_k_until.iloc[-4:]
    is_3bull = int(all((r["Close"] > r["Open"]) or (r["Fluc"] > 0) for _, r in last3.iterrows()))
    is_4bull = int(all((r["Close"] > r["Open"]) or (r["Fluc"] > 0) for _, r in last4.iterrows()))

    ma20 = float(df_k_until["Close"].iloc[-20:].mean())
    disparity20 = (c0 / ma20 * 100) if ma20 > 0 else 100.0
    is_overheat = 1 if (disparity20 >= 102.0 or fluc0 >= 1.2) else 0

    is_upper_wick = 1 if (h0 > 0 and ((h0 - c0) / h0 * 100) >= 0.5) else 0

    inst_k, for_k = kospi_mkt_inv.get(d0_date, (0.0, 0.0))

    is_twin_sell = 1 if (for_k < 0 and inst_k < 0) else 0
    is_for_only_sell = 1 if (for_k < 0 and inst_k >= 0) else 0
    is_inst_only_sell = 1 if (inst_k < 0 and for_k >= 0) else 0

    inst_gob, for_gob = gobbus_inv.get(d0_date, (0.0, 0.0))
    is_fut_short_bet = 1 if (for_gob > 0 or (for_gob + inst_gob) > 0) else 0

    nas_sub = df_nasdaq_proxy[df_nasdaq_proxy["Date"] == d0_date] if not df_nasdaq_proxy.empty else pd.DataFrame()
    if not nas_sub.empty:
        nas_r = nas_sub.iloc[0]
        nas_fluc = float(nas_r["Fluc"])
        nas_bear = 1 if nas_fluc <= -0.2 else 0
    else:
        nas_fluc = 0.0
        nas_bear = 0

    supply_hit = (is_twin_sell == 1) or (is_for_only_sell == 1) or (is_fut_short_bet == 1)
    chart_hit = (is_3bull == 1) or (is_4bull == 1) or (is_overheat == 1) or (nas_bear == 1) or (is_upper_wick == 1)
    is_s_inverse = 1 if (supply_hit and chart_hit) else 0

    inv_signals = {
        "I1_코스피3연속양봉": is_3bull,
        "I2_코스피4연속양봉": is_4bull,
        "I3_외인기관동시양매도": is_twin_sell,
        "I4_외인단독순매도": is_for_only_sell,
        "I5_기관단독순매도": is_inst_only_sell,
        "I6_외인선물인버스매집": is_fut_short_bet,
        "I7_오후3시반나스닥약세": nas_bear,
        "I8_코스피단기이격과열": is_overheat,
        "I9_장중윗꼬리저항출현": is_upper_wick,
        "I10_S급인버스복합타점": is_s_inverse,
    }
    inv_sig_cnt = sum(inv_signals.values())

    active_tags = []
    if is_4bull:
        active_tags.append("🔥4연속양봉")
    elif is_3bull:
        active_tags.append("3연속양봉")
    if is_twin_sell:
        active_tags.append("🚨외인기관양매도")
    elif is_for_only_sell:
        active_tags.append("외인단독매도")
    elif is_inst_only_sell:
        active_tags.append("기관단독매도")
    if is_fut_short_bet:
        active_tags.append("📉곱버스ETF외인매수")
    if nas_bear:
        active_tags.append(f"🇺🇸나스닥ETF약세({nas_fluc:+.1f}%)")
    if is_overheat:
        active_tags.append("단기과열")
    if is_upper_wick:
        active_tags.append("윗꼬리저항")
    if is_s_inverse:
        active_tags.append("⭐S급복합타점")

    return {
        "KOSPI_Close": round(c0, 2),
        "KOSPI_Fluc": round(fluc0, 2),
        "Nasdaq_1530_Fluc": round(nas_fluc, 2),
        "Inv_Sig_Count": inv_sig_cnt,
        "Inv_Traits": ", ".join(active_tags) if active_tags else "특이 하락 시그널 없음",
        "Signals": inv_signals
    }

def run_inverse_backtest_and_report():
    """최근 1년 코스피 인버스 종가베팅 역추적 및 DB 영구 누적"""
    print("Step 4: 코스피 지수 및 인버스/나스닥 프록시 최근 1년(260거래일) 데이터 수집 중...")
    df_kospi = get_naver_chart_df("KOSPI", count=260)
    if not df_kospi.empty and now.weekday() < 5 and 800 <= (now.hour * 100 + now.minute) < 1001 and str(df_kospi["Date"].iloc[-1]) == now.strftime("%Y%m%d"):
        df_kospi = df_kospi.iloc[:-1].copy()  # 10시 전 실행이면 오늘 캔들 제외 (14:47 실행은 장중 미리보기로 유지)
    df_gobbus = get_naver_chart_df("252670", count=260)
    df_nasdaq = get_naver_chart_df("379810", count=260)

    if df_kospi.empty or df_gobbus.empty:
        return []

    kospi_mkt_inv = get_kospi_market_investor(dates=[str(x) for x in df_kospi["Date"].tolist()[-260:]])
    kodex200_inv = get_investor_data("069500", max_pages=15)
    gobbus_inv = get_investor_data("252670", max_pages=15)

    if os.path.exists(INV_DB_FILE):
        try:
            inv_db = pd.read_csv(INV_DB_FILE, dtype={"Base_Date": str})
            if "Inv_Logic_V2" not in inv_db.columns or "I10_S급인버스복합타점" not in inv_db.columns:
                inv_db = pd.DataFrame()
                existing_inv_dates = set()
            else:
                existing_inv_dates = set(inv_db["Base_Date"].dropna().astype(str).unique())
        except Exception:
            inv_db = pd.DataFrame()
            existing_inv_dates = set()
    else:
        inv_db = pd.DataFrame()
        existing_inv_dates = set()

    k_days = df_kospi["Date"].tolist()
    eval_k_days = [d for d in k_days[:-1] if d not in existing_inv_dates]

    new_inv_rows = []
    for d0 in eval_k_days:
        idx = k_days.index(d0)
        if idx < 20 or idx + 1 >= len(k_days):
            continue
        d_next = k_days[idx + 1]

        res = evaluate_inverse_signals(d0, df_kospi, kospi_mkt_inv, kodex200_inv, gobbus_inv, df_nasdaq)
        if not res:
            continue

        sub_k_next = df_kospi[df_kospi["Date"] == d_next]
        sub_g_cur = df_gobbus[df_gobbus["Date"] == d0]
        sub_g_next = df_gobbus[df_gobbus["Date"] == d_next]
        if sub_k_next.empty or sub_g_cur.empty or sub_g_next.empty:
            continue

        k_c0 = res["KOSPI_Close"]
        k_low_next = float(sub_k_next.iloc[0]["Low"])
        k_open_next = float(sub_k_next.iloc[0]["Open"])

        kospi_max_drop = round(((k_low_next - k_c0) / k_c0) * 100, 2)
        kospi_open_drop = round(((k_open_next - k_c0) / k_c0) * 100, 2)

        g_c0 = float(sub_g_cur.iloc[0]["Close"])
        g_high_next = float(sub_g_next.iloc[0]["High"])
        gobbus_max_ret = round(((g_high_next - g_c0) / g_c0) * 100, 2) if g_c0 > 0 else 0.0

        win_drop_05 = 1 if (kospi_max_drop <= -0.5 or gobbus_max_ret >= 1.0) else 0
        win_drop_10 = 1 if (kospi_max_drop <= -1.0 or gobbus_max_ret >= 2.0) else 0

        row = {
            "Base_Date": d0,
            "Next_Date": d_next,
            "KOSPI_Close": k_c0,
            "KOSPI_Fluc": res["KOSPI_Fluc"],
            "Nasdaq_1530_Fluc": res["Nasdaq_1530_Fluc"],
            "Inv_Sig_Count": res["Inv_Sig_Count"],
            "Next_KOSPI_Open_Drop": kospi_open_drop,
            "Next_KOSPI_Max_Drop": kospi_max_drop,
            "Gobbus_Max_Ret": gobbus_max_ret,
            "Win_Drop_05Pct": win_drop_05,
            "Win_Drop_10Pct": win_drop_10,
            "Inv_Logic_V2": 1,
        }
        row.update(res["Signals"])
        new_inv_rows.append(row)

    if new_inv_rows:
        inv_db = pd.concat([inv_db, pd.DataFrame(new_inv_rows)], ignore_index=True)
        inv_db.drop_duplicates(subset=["Base_Date"], keep="last", inplace=True)
        inv_db.sort_values(by="Base_Date", ascending=True, inplace=True)
        inv_db.to_csv(INV_DB_FILE, index=False, encoding="utf-8-sig")

    if inv_db.empty:
        return []

    inv_sig_cols = [c for c in inv_db.columns if re.match(r"^I\d+_", c)]
    total_inv_days = len(inv_db)
    base_w05 = round(inv_db["Win_Drop_05Pct"].mean() * 100, 1)
    base_w10 = round(inv_db["Win_Drop_10Pct"].mean() * 100, 1)
    base_g_ret = round(inv_db["Gobbus_Max_Ret"].mean(), 2)

    inv_stats = []
    for col in inv_sig_cols:
        sub = inv_db[inv_db[col] == 1]
        cnt = len(sub)
        if cnt == 0:
            continue
        w05 = round(sub["Win_Drop_05Pct"].mean() * 100, 1)
        w10 = round(sub["Win_Drop_10Pct"].mean() * 100, 1)
        avg_drop = round(sub["Next_KOSPI_Max_Drop"].mean(), 2)
        avg_gob = round(sub["Gobbus_Max_Ret"].mean(), 2)
        s_title = col.split("_", 1)[1]
        inv_stats.append((s_title, cnt, w05, w10, avg_drop, avg_gob))

    valid_top5_pool = [x for x in inv_stats if x[1] >= 8]
    if len(valid_top5_pool) < 5:
        valid_top5_pool = inv_stats[:]
    valid_top5_pool.sort(key=lambda x: (x[2], x[3], x[5]), reverse=True)
    inv_stats.sort(key=lambda x: (x[2], x[3], x[5]), reverse=True)

    latest_k_day = k_days[-1]
    today_inv_eval = evaluate_inverse_signals(
        latest_k_day, df_kospi, kospi_mkt_inv, kodex200_inv, gobbus_inv, df_nasdaq
    )

    sec_lines = [
        "\n---",
        "## 📉 4. [코스피 인버스 / 곱버스(252670) 종가베팅] 최근 1년 역추적 승률 TOP 5 & 당일 판독기",
        f"- **누적 검증 기간:** `{inv_db['Base_Date'].min()}` ~ `{inv_db['Base_Date'].max()}` (최근 **{total_inv_days}거래일** 전수 추적)",
        f"- **아무 날이나 진입 시 기본 확률(Baseline):** 익일 코스피 -0.5%↓(곱버스 +1%↑) **{base_w05}%** / 코스피 -1.0%↓(곱버스 +2%↑) **{base_w10}%** (곱버스 평균최고 **+{base_g_ret}%**)\n",
        "### 🏆 4-1. 다음 날 오전 10시경 코스피 하락(인버스 수익) 확률이 가장 높은 조건 TOP 5",
        "| 순위 | 핵심 인버스(숏) 진입 조건 | 1년중 발생일수 | **익일 코스피 -0.5%↓ 확률 (곱버스 +1%↑)** | 🔥 **익일 코스피 -1.0%↓ 확률 (곱버스 +2%↑)** | 코스피 평균최대하락 | **곱버스 평균최고수익** |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: |"
    ]

    for idx, (s_title, cnt, w05, w10, avg_drop, avg_gob) in enumerate(valid_top5_pool[:5], 1):
        sec_lines.append(
            f"| **TOP {idx}** | **{s_title}** | {cnt}일 | **{w05}%** | 🔥 **{w10}%** | {avg_drop}% | **+{avg_gob}%** |"
        )

    sec_lines.extend([
        "\n### 📊 4-2. 10대 인버스 요건 전체 비교 (양매도 vs 외인단독 vs 기관단독 vs 연속양봉 등)",
        "| 순위 | 인버스 세부 요건 | 1년 발생일수 | **익일 -0.5%↓ 승률** | 익일 -1.0%↓ 승률 | 익일 코스피 평균저점 | 곱버스 평균최고수익 |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: |"
    ])
    for idx, (s_title, cnt, w05, w10, avg_drop, avg_gob) in enumerate(inv_stats, 1):
        sec_lines.append(
            f"| {idx}위 | **{s_title}** | {cnt}일 | **{w05}%** | {w10}% | {avg_drop}% | +{avg_gob}% |"
        )

    if today_inv_eval:
        t_cnt = today_inv_eval["Inv_Sig_Count"]
        t_traits = today_inv_eval["Inv_Traits"]
        recommend_msg = (
            "🚨 **[인버스 종가베팅 적극 고려]** 핵심 하락 시그널이 다수 중첩되었습니다! (오후 3:15~3:20 KODEX 인버스 / 곱버스 종가 매수 ➔ 내일 10시 전 익절 노림수)"
            if t_cnt >= 3 else
            "⚠️ **[인버스 진입 보류 / 주도주 집중]** 뚜렷한 지수 하락 시그널이 부족합니다. 무리한 숏 베팅보다 상단 1·2차 양봉 주도주 종가베팅이 유리합니다."
        )
        sec_lines.extend([
            f"\n### 🎯 4-3. 금일({latest_k_day}) 오후 3시 30분 기준 코스피 인버스 진입 판독기",
            f"- **금일 코스피 마감:** `{today_inv_eval['KOSPI_Close']}` ({today_inv_eval['KOSPI_Fluc']:+}%) / **15:30 나스닥 흐름:** `{today_inv_eval['Nasdaq_1530_Fluc']:+}%`",
            f"- **포착된 인버스 요건 ({t_cnt}개):** {t_traits}",
            f"- **실전 행동 지침:** {recommend_msg}\n"
        ])

    sec_lines.extend([
        "### 🏅 4-4. 최근 5거래일 코스피 인버스(곱버스) 실제 채점 기록",
        "| 기준일(D0) | 당일 코스피 등락 | 15:30 나스닥 | 포착된 숏 옵션수 | 익일 코스피 최대하락 | **익일 곱버스 최고수익** | -0.5%↓ 성공 | **-1.0%↓ 대승** |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    ])
    for _, r in inv_db.tail(5).iloc[::-1].iterrows():
        w05_mk = "⭕" if r["Win_Drop_05Pct"] == 1 else "❌"
        w10_mk = "🔥 **⭕**" if r["Win_Drop_10Pct"] == 1 else "❌"
        sec_lines.append(
            f"| {r['Base_Date']} | {r['KOSPI_Fluc']:+}% | {r['Nasdaq_1530_Fluc']:+}% | **{r['Inv_Sig_Count']}개** | "
            f"{r['Next_KOSPI_Max_Drop']}% | **+{r['Gobbus_Max_Ret']}%** | {w05_mk} | {w10_mk} |"
        )

    return sec_lines

def main():
    print("Step 1: 유니버스 및 전체 영업일 로드 중...")
    universe = get_major_universe()
    if not universe:
        return

    df_ref = get_naver_chart_df("005930", count=210)
    if df_ref.empty:
        return
    all_days = df_ref["Date"].tolist()
    _hm = now.hour * 100 + now.minute
    if now.weekday() < 5 and 800 <= _hm < 1001 and all_days and all_days[-1] == now.strftime("%Y%m%d"):
        all_days = all_days[:-1]
        print("  - 장중 10시 전 실행: 오늘을 제외하고 전 거래일 기준으로 계산")

    if os.path.exists(DB_FILE):
        try:
            db_df = pd.read_csv(DB_FILE, dtype={"Ticker": str, "Base_Date": str, "D1_Date": str, "D2_Date": str, "D3_Date": str})
            has_april = any(str(d).startswith("202604") for d in db_df["Base_Date"].dropna().unique())
            if (
                "Bet3_Win_3Pct" not in db_df.columns
                or "Logic_V6" not in db_df.columns
                or "S14_상한가마감" not in db_df.columns
                or "R1_과열경고임박" not in db_df.columns
                or not has_april
            ):
                print(f"거래대금 상위 {TOP_N_VOL}위 + S14_상한가마감 + R1_과열경고임박(Logic_V6) 적용을 위해 전체 기간 통합 DB 역추적을 다시 시작합니다.")
                db_df = pd.DataFrame()
                existing_dates = set()
            else:
                existing_dates = set(db_df["Base_Date"].dropna().astype(str).unique())
        except Exception:
            db_df = pd.DataFrame()
            existing_dates = set()
    else:
        db_df = pd.DataFrame()
        existing_dates = set()

    print("Step 2: 개별 종목 210일 일봉 차트 캐싱 및 업종(섹터) 매핑 중...")
    chart_cache = {}
    for code in universe.keys():
        df_c = get_naver_chart_df(code, count=210)
        if not df_c.empty and len(df_c) >= 60:
            chart_cache[code] = df_c

    sector_map = get_ticker_sector_map(set(chart_cache.keys()))

    # D3가 오늘이고 장이 덜 끝났으면 다음 실행으로 미룬다 (3차 최고수익률이 장중 고가로 굳는 문제 수정, 2026-12-26)
    done_days = all_days[:-4] if is_day_unfinished(all_days[-1]) else all_days[:-3]
    possible_eval_days = [d for d in done_days if d >= "20260401"]
    eval_days = [d for d in possible_eval_days if d not in existing_dates]

    day_0_latest = all_days[-1]
    day_m1_latest = all_days[-2]
    day_m2_latest = all_days[-3]
    d_m3_latest = all_days[-4]
    d_m4_latest = all_days[-5]

    top30_by_day = {}
    top_vol_top10_by_day = {}
    tracked_tickers = set()

    recent_5_days = [day_0_latest, day_m1_latest, day_m2_latest, d_m3_latest, d_m4_latest]
    days_to_scan = sorted(list(set(eval_days + recent_5_days)))

    for d_str in days_to_scan:
        daily_stocks = []
        all_vol_pool = []
        for code, df_c in chart_cache.items():
            sub = df_c[df_c["Date"] == d_str]
            if not sub.empty:
                r = sub.iloc[0]
                val = float(r["Val_Approx"])
                fluc = float(r["Fluc"])
                is_bull = bool(r["Is_Bullish"])
                daily_stocks.append((code, val, is_bull, fluc))
                all_vol_pool.append((code, val * abs(fluc)))

        daily_stocks.sort(key=lambda x: x[1], reverse=True)
        top_vol_stocks = daily_stocks[:TOP_N_VOL]

        selected_bullish_in_top30 = [
            (vol_rank, code)
            for vol_rank, (code, val, is_bull, fluc) in enumerate(top_vol_stocks, 1)
            if is_bull and fluc >= 1.0
        ]

        all_vol_pool.sort(key=lambda x: x[1], reverse=True)

        top30_by_day[d_str] = selected_bullish_in_top30
        top_vol_top10_by_day[d_str] = set([x[0] for x in all_vol_pool[:10]])
        tracked_tickers.update([code for _, code in selected_bullish_in_top30])

    hot_sectors_by_day, sector_fluc_by_day, sector_lead_cnt_by_day = build_daily_sector_stats(
        days_to_scan, chart_cache, sector_map, top30_by_day
    )

    pages_to_fetch = 8 if len(eval_days) > 10 else 3
    print(f"Step 3: 대금 상위 {TOP_N_VOL}위 내 양봉 주도주 {len(tracked_tickers)}개의 수급 데이터({pages_to_fetch}페이지) 수집 중...")
    inv_cache = {}
    for code in tracked_tickers:
        inv_cache[code] = get_investor_data(code, max_pages=pages_to_fetch)
        time.sleep(0.01)

    popular_now = get_popular_top10()
    recent_codes = {c for d in (day_0_latest, day_m1_latest, day_m2_latest) for _, c in top30_by_day.get(d, [])}
    alert_watch_now = get_market_alert_watch_codes(sorted(recent_codes))

    new_records = []
    if eval_days:
        print(f"신규 평가 대상일({len(eval_days)}거래일) 1·2·3차 종가베팅 채점 시작...")
        for d0_date in eval_days:
            idx = all_days.index(d0_date)
            if idx < 2 or idx + 3 >= len(all_days):
                continue
            d_minus1 = all_days[idx - 1]
            d_minus2 = all_days[idx - 2]
            d_plus1 = all_days[idx + 1]
            d_plus2 = all_days[idx + 2]
            d_plus3 = all_days[idx + 3]
            pop_proxies = top_vol_top10_by_day.get(d0_date, set())

            for vol_rank, code in top30_by_day.get(d0_date, []):
                name = universe.get(code, code)
                df_c = chart_cache[code]
                df_until = df_c[df_c["Date"] <= d0_date]
                if len(df_until) < 20:
                    continue

                c0, fluc0, sig_dict, sig_count, _ = evaluate_signals(
                    code, d0_date, d_minus1, d_minus2, chart_cache, inv_cache, pop_proxies, sector_map, hot_sectors_by_day
                )
                if c0 <= 0:
                    continue

                sub_p1 = df_c[df_c["Date"] == d_plus1]
                sub_p2 = df_c[df_c["Date"] == d_plus2]
                sub_p3 = df_c[df_c["Date"] == d_plus3]
                if sub_p1.empty or sub_p2.empty or sub_p3.empty:
                    continue

                h_p1, c_p1 = float(sub_p1.iloc[0]["High"]), float(sub_p1.iloc[0]["Close"])
                h_p2, c_p2 = float(sub_p2.iloc[0]["High"]), float(sub_p2.iloc[0]["Close"])
                h_p3, c_p3 = float(sub_p3.iloc[0]["High"]), float(sub_p3.iloc[0]["Close"])
                if c_p1 <= 0 or c_p2 <= 0:
                    continue

                bet1_ret = round(((h_p1 - c0) / c0) * 100, 2)
                bet1_win = 1 if bet1_ret >= 3.0 else 0

                bet2_ret = round(((h_p2 - c_p1) / c_p1) * 100, 2)
                bet2_win = 1 if bet2_ret >= 3.0 else 0

                bet3_ret = round(((h_p3 - c_p2) / c_p2) * 100, 2)
                bet3_win = 1 if bet3_ret >= 3.0 else 0

                rec = {
                    "Base_Date": d0_date,
                    "YearMonth": f"{str(d0_date)[:4]}-{str(d0_date)[4:6]}",
                    "D1_Date": d_plus1,
                    "D2_Date": d_plus2,
                    "D3_Date": d_plus3,
                    "Rank": vol_rank,
                    "Ticker": code,
                    "Name": name,
                    "Sector": sector_map.get(code, "기타"),
                    "D0_Close": int(c0),
                    "D0_Fluc": round(fluc0, 2),
                    "D1_Close": int(c_p1),
                    "D2_Close": int(c_p2),
                    "Sig_Count": sig_count,
                    "Pick_Rank": 0,
                    "Is_Top5": 0,
                    "Bet1_Max_Ret": bet1_ret,
                    "Bet1_Win_3Pct": bet1_win,
                    "Bet2_Max_Ret": bet2_ret,
                    "Bet2_Win_3Pct": bet2_win,
                    "Bet3_Max_Ret": bet3_ret,
                    "Bet3_Win_3Pct": bet3_win,
                    "Logic_V6": 1,
                }
                rec.update(sig_dict)
                new_records.append(rec)

        if new_records:
            new_df = pd.DataFrame(new_records)
            db_df = pd.concat([db_df, new_df], ignore_index=True)

    if db_df.empty:
        print("DB에 데이터가 없습니다.")
        return

    for drop_col in ["Regime", "Logic_V2", "Logic_V3", "Logic_V4", "Logic_V5"]:
        if drop_col in db_df.columns:
            db_df.drop(columns=[drop_col], inplace=True)

    db_df = db_df[db_df["Rank"] <= TOP_N_VOL].copy()
    if sector_map:
        db_df["Sector"] = db_df["Ticker"].astype(str).str.zfill(6).map(lambda x: sector_map.get(x, "기타"))

    pos_signal_cols = sorted(
        [c for c in db_df.columns if re.match(r"^S\d+_", c)],
        key=lambda x: int(x.split("_")[0][1:]) if x.split("_")[0][1:].isdigit() else 99
    )
    risk_signal_cols = sorted([c for c in db_df.columns if c.startswith("R") and "_" in c])
    report_signal_cols = pos_signal_cols + risk_signal_cols

    db_df["Base_Date"] = db_df["Base_Date"].astype(str)
    db_df["YearMonth"] = db_df["Base_Date"].str.slice(0, 4) + "-" + db_df["Base_Date"].str.slice(4, 6)
    db_df["Sig_Count"] = db_df[pos_signal_cols].sum(axis=1)

    db_df.drop_duplicates(subset=["Base_Date", "Ticker"], keep="last", inplace=True)
    if "R1_과열경고임박" in db_df.columns:
        db_df["_Net_Score"] = db_df["Sig_Count"] - (db_df["R1_과열경고임박"] * 2.5)
        db_df.sort_values(by=["Base_Date", "_Net_Score", "D0_Fluc", "Rank"], ascending=[True, False, False, True], inplace=True)
        db_df.drop(columns=["_Net_Score"], inplace=True)
    else:
        db_df.sort_values(by=["Base_Date", "Sig_Count", "D0_Fluc", "Rank"], ascending=[True, False, False, True], inplace=True)

    db_df["Pick_Rank"] = db_df.groupby("Base_Date").cumcount() + 1
    db_df["Is_Top5"] = (db_df["Pick_Rank"] <= 5).astype(int)

    db_df.sort_values(by=["Base_Date", "Rank"], ascending=[True, True], inplace=True)
    db_df.to_csv(DB_FILE, index=False, encoding="utf-8-sig")
    print(f"영구 DB(총 {len(db_df)}건, 대금 상위 {TOP_N_VOL}위 & 14대 시그널 + 과열경고임박 기준) 업데이트 완료!")

    def build_candidate_table(target_d0, d_m1, d_m2, apply_d1_limit_weight=False):
        rows = []
        pop_set = top_vol_top10_by_day.get(target_d0, set())
        if target_d0 == day_0_latest:
            pop_set = pop_set.union(popular_now)

        watch_codes_for_day = alert_watch_now if target_d0 == day_0_latest else set()
        d0_sec_flucs = sector_fluc_by_day.get(target_d0, {})
        hot_secs_d0 = hot_sectors_by_day.get(target_d0, set())

        for vol_rank, code in top30_by_day.get(target_d0, []):
            if code not in chart_cache:
                continue
            c0, fluc0, sig_dict, sig_cnt, traits_str = evaluate_signals(
                code, target_d0, d_m1, d_m2, chart_cache, inv_cache, pop_set, sector_map, hot_sectors_by_day,
                alert_watch_codes=watch_codes_for_day
            )
            today_sub = chart_cache[code][chart_cache[code]["Date"] == day_0_latest]
            today_fluc = float(today_sub.iloc[0]["Fluc"]) if not today_sub.empty else float(chart_cache[code].iloc[-1]["Fluc"])

            sec_nm = sector_map.get(code, "기타")
            sec_avg = d0_sec_flucs.get(sec_nm, 0.0)
            if sec_nm != "기타":
                badge = "🔥" if sec_nm in hot_secs_d0 else ""
                sec_display = f"{badge}{sec_nm}({sec_avg:+.1f}%)"
            else:
                sec_display = "기타"

            is_limit_up = sig_dict.get("S14_상한가마감", 0) == 1
            is_warn_imminent = sig_dict.get("R1_과열경고임박", 0) == 1

            d1_bonus = 1.5 if (apply_d1_limit_weight and is_limit_up) else 0.0
            warn_penalty = -2.5 if is_warn_imminent else 0.0
            sort_score = sig_cnt + d1_bonus + warn_penalty

            rows.append({
                "Rank": vol_rank,
                "Ticker": code,
                "Name": universe.get(code, code),
                "Sector_Info": sec_display,
                "Base_Fluc": round(fluc0, 2),
                "Today_Fluc": round(today_fluc, 2),
                "Sig_Count": sig_cnt,
                "Sort_Score": sort_score,
                "Traits": traits_str,
                "Sig_Dict": sig_dict,
            })
        df_cand = pd.DataFrame(rows)
        if not df_cand.empty:
            df_cand.sort_values(by=["Sort_Score", "Base_Fluc", "Rank"], ascending=[False, False, True], inplace=True)
            df_cand["Pick_Rank"] = range(1, len(df_cand) + 1)
        return df_cand

    df_b1 = build_candidate_table(day_0_latest, day_m1_latest, day_m2_latest, apply_d1_limit_weight=True)
    df_b2 = build_candidate_table(day_m1_latest, day_m2_latest, d_m3_latest, apply_d1_limit_weight=False)
    df_b3 = build_candidate_table(day_m2_latest, d_m3_latest, d_m4_latest, apply_d1_limit_weight=False)

    ctx = build_newheart_context(chart_cache, sector_map, all_days)
    print("Step 3-2: D0·D1·D2 통합 종합 추천 TOP 3 영구 DB 구축 및 10시 전 분봉 정밀 채점 중...")
    top3_df, today_top3_list = build_and_update_top3_db(
        db_df, all_days, chart_cache, pos_signal_cols, df_b1, df_b2, df_b3, day_0_latest, sector_map,
        ctx=ctx, alerts=alert_watch_now
    )

    total_cnt = len(db_df)
    unique_dates = sorted(db_df["Base_Date"].unique())
    total_days = len(unique_dates)
    min_dt = unique_dates[0]
    max_dt = unique_dates[-1]

    top5_df = db_df[db_df["Is_Top5"] == 1].copy()
    top5_cnt = len(top5_df)

    def calc_metrics(sub):
        if len(sub) == 0:
            return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
        return (
            round(sub["Bet1_Win_3Pct"].mean() * 100, 1),
            round(sub["Bet1_Max_Ret"].mean(), 2),
            round(sub["Bet2_Win_3Pct"].mean() * 100, 1),
            round(sub["Bet2_Max_Ret"].mean(), 2),
            round(sub["Bet3_Win_3Pct"].mean() * 100, 1),
            round(sub["Bet3_Max_Ret"].mean(), 2),
        )

    b1_w, b1_r, b2_w, b2_r, b3_w, b3_r = calc_metrics(db_df)
    t1_w, t1_r, t2_w, t2_r, t3_w, t3_r = calc_metrics(top5_df)

    dates_3m = unique_dates[-60:]
    dates_1m = unique_dates[-20:]
    days_3m_cnt = len(dates_3m)
    days_1m_cnt = len(dates_1m)
    note_3m = f"최근 3개월({days_3m_cnt}거래일)" if total_days >= 60 else f"최근 3개월(누적 {days_3m_cnt}거래일)"
    note_1m = f"최근 1개월({days_1m_cnt}거래일)"

    lines = [
        "# 🎯 트레이더 진 주도주 릴레이 종가베팅(1·2·3차) & 코스피 인버스 영구 누적 리포트",
        f"- **최종 업데이트:** {now.strftime('%Y-%m-%d %H:%M')} (KST)",
        f"- **누적 검증 기간:** `{min_dt}` ~ `{max_dt}` (총 **{total_days}거래일** / 전체 표본 **{total_cnt:,}개** / TOP 5 표본 **{top5_cnt:,}개**)",
        f"- **선정 기준:** 당일 **거래대금 상위 {TOP_N_VOL}위 선(先)확정** 후 ➔ 그중 **+1% 이상 양봉 마감 종목** 엄선 / **상한가 D+1 가중(+1.5)** & **단기과열·투경임박 사전 감점(-2.5)**\n",
        f"## 🏆 0-1. [전체 모수(대금 {TOP_N_VOL}위 내 양봉) vs 깃허브 추천 픽(TOP 5)] 실전 승률 비교",
        "| 구분 | 1차 종베(D0➔D1) 승률 | 1차 평균최고 | **2차 종베(D1➔D2) 승률** | 2차 평균최고 | 3차 종베(D2➔D3) 승률 | 3차 평균최고 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| **대금 {TOP_N_VOL}위 내 양봉 주도주** | {b1_w}% | +{b1_r}% | **{b2_w}%** | +{b2_r}% | {b3_w}% | +{b3_r}% |",
        f"| ⭐ **깃허브 추천 TOP 5 (일 5개)** | **{t1_w}%** | **+{t1_r}%** | 🔥 **{t2_w}%** | **+{t2_r}%** | **{t3_w}%** | **+{t3_r}%** |\n",
        "## 📈 0-2. 최근 시황 흐름별(Rolling Window) 동적 승률 추이 (장세 자동 감지)",
        "| 조회 구간 (시황 온도계) | 거래일수 | 전체 1차 종베 | 전체 2차 종베 | ⭐ **TOP 5 1차 종베** | 🔥 **TOP 5 2차 종베** | ⭐ **TOP 5 3차 종베** |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |"
    ]

    windows = [
        ("🌐 **전체 누적 (All-Time)**", unique_dates),
        (f"📅 **{note_3m}**", dates_3m),
        (f"🗓️ **{note_1m}**", dates_1m),
        ("⚡ **최근 5거래일 (이번 주 체감)**", unique_dates[-5:])
    ]
    for w_label, d_list in windows:
        sub_all = db_df[db_df["Base_Date"].isin(d_list)]
        sub_t5 = sub_all[sub_all["Is_Top5"] == 1]
        aw1, _, aw2, _, _, _ = calc_metrics(sub_all)
        tw1, _, tw2, _, tw3, _ = calc_metrics(sub_t5)
        lines.append(f"| {w_label} | {len(d_list)}일 | {aw1}% | {aw2}% | **{tw1}%** | **{tw2}%** | **{tw3}%** |")

    lines.extend([
        "\n## 🗓️ 0-3. 월별(YYYY-MM) 자동 누적 성적표 (미래 영구 확장형)",
        "| 년-월 (YYYY-MM) | 검증 표본(전체/TOP5) | 전체 1차 승률 | 전체 2차 승률 | ⭐ **TOP 5 1차 승률** | 🔥 **TOP 5 2차 승률** | ⭐ **TOP 5 3차 승률** |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    ])

    for ym in sorted(db_df["YearMonth"].unique()):
        sub_ym = db_df[db_df["YearMonth"] == ym]
        sub_ym_t5 = sub_ym[sub_ym["Is_Top5"] == 1]
        aw1, _, aw2, _, _, _ = calc_metrics(sub_ym)
        tw1, _, tw2, _, tw3, _ = calc_metrics(sub_ym_t5)
        lines.append(f"| **{ym}** | {len(sub_ym)}건 / {len(sub_ym_t5)}건 | {aw1}% | {aw2}% | **{tw1}%** | **{tw2}%** | **{tw3}%** |")

    # [신설] 0-4. 종합 추천 TOP 3 (D0+D1+D2 통합) 실제 승률 섹션 삽입
    lines.extend(build_top3_report_section(top3_df, today_top3_list, day_0_latest))
    lines.extend(build_newheart_section(ctx, universe, chart_cache, sector_map, day_0_latest))

    top5_3m = top5_df[top5_df["Base_Date"].isin(dates_3m)]
    top5_1m = top5_df[top5_df["Base_Date"].isin(dates_1m)]

    lines.extend([
        "\n---",
        f"## 🔍 1-1. [깃허브 추천 TOP 5 전용] 시그널 항목별 (전체 누적 vs {note_3m} vs {note_1m}) 승률 비교",
        "| 순위 | TOP 5 내 시그널 항목 | 누적/3M/1M 표본 | **1차 종베 (누적 / 3개월 / 1개월)** | 🔥 **2차 종베 (누적 / 3개월 / 1개월)** | **1개월 트렌드(1차/2차)** |",
        "| :---: | :--- | :---: | :---: | :---: | :---: |"
    ])

    t5_sig_trends = []
    for col in report_signal_cols:
        s_name = col.split("_", 1)[1]
        sub_all_s = top5_df[top5_df[col] == 1]
        sub_3m_s = top5_3m[top5_3m[col] == 1]
        sub_1m_s = top5_1m[top5_1m[col] == 1]

        c_all, c_3m, c_1m = len(sub_all_s), len(sub_3m_s), len(sub_1m_s)
        w1_all, _, w2_all, _, _, _ = calc_metrics(sub_all_s)
        w1_3m, _, w2_3m, _, _, _ = calc_metrics(sub_3m_s)
        w1_1m, _, w2_1m, _, _, _ = calc_metrics(sub_1m_s)

        diff_w1 = round(w1_1m - w1_all, 1) if c_1m > 0 else 0.0
        diff_w2 = round(w2_1m - w2_all, 1) if c_1m > 0 else 0.0

        t5_sig_trends.append({
            "name": s_name,
            "c_all": c_all, "c_3m": c_3m, "c_1m": c_1m,
            "w1_all": w1_all, "w1_3m": w1_3m, "w1_1m": w1_1m,
            "w2_all": w2_all, "w2_3m": w2_3m, "w2_1m": w2_1m,
            "diff_w1": diff_w1, "diff_w2": diff_w2
        })

    t5_sig_trends.sort(key=lambda x: (x["w2_1m"], x["w1_1m"], x["w2_all"]), reverse=True)

    for idx, item in enumerate(t5_sig_trends, 1):
        d1_str = f"{item['diff_w1']:+.1f}%p"
        d2_str = f"{item['diff_w2']:+.1f}%p"
        trend_badge = "🔥강세" if (item["diff_w1"] >= 3.0 or item["diff_w2"] >= 3.0) else ("❄️둔화" if (item["diff_w1"] <= -5.0 and item["diff_w2"] <= -5.0) else "➖유지")
        lines.append(
            f"| {idx}위 | **{item['name']}** | {item['c_all']}/{item['c_3m']}/{item['c_1m']}건 | "
            f"{item['w1_all']}% / {item['w1_3m']}% / **{item['w1_1m']}%** | "
            f"{item['w2_all']}% / {item['w2_3m']}% / **{item['w2_1m']}%** | "
            f"{trend_badge} ({d1_str} / {d2_str}) |"
        )

    all_t5_w1, _, all_t5_w2, _, _, _ = calc_metrics(top5_df)
    m3_t5_w1, _, m3_t5_w2, _, _, _ = calc_metrics(top5_3m)
    m1_t5_w1, _, m1_t5_w2, _, _, _ = calc_metrics(top5_1m)

    valid_1m_sigs = [x for x in t5_sig_trends if x["c_1m"] >= 3]
    if not valid_1m_sigs:
        valid_1m_sigs = t5_sig_trends[:]

    hot_1st = sorted(valid_1m_sigs, key=lambda x: (x["w1_1m"], x["diff_w1"]), reverse=True)[:3]
    hot_2nd = sorted(valid_1m_sigs, key=lambda x: (x["w2_1m"], x["diff_w2"]), reverse=True)[:3]
    cool_sigs = sorted(valid_1m_sigs, key=lambda x: (x["diff_w1"] + x["diff_w2"]))[:2]

    hot_1st_str = ", ".join([f"**{x['name']}**(1개월 {x['w1_1m']}%, 누적대비 {x['diff_w1']:+.1f}%p)" for x in hot_1st])
    hot_2nd_str = ", ".join([f"**{x['name']}**(1개월 {x['w2_1m']}%, 누적대비 {x['diff_w2']:+.1f}%p)" for x in hot_2nd])
    cool_str = ", ".join([f"**{x['name']}**(1차 {x['w1_1m']}% / 2차 {x['w2_1m']}%)" for x in cool_sigs])

    today_lead_cnts = sector_lead_cnt_by_day.get(day_0_latest, {})
    today_sec_flucs = sector_fluc_by_day.get(day_0_latest, {})
    top_today_secs = sorted(today_lead_cnts.items(), key=lambda x: (x[1], today_sec_flucs.get(x[0], 0.0)), reverse=True)[:4]
    lead_sec_str = ", ".join([
        f"**{sec}**({cnt}종목, 평균 {today_sec_flucs.get(sec, 0.0):+.1f}%)"
        for sec, cnt in top_today_secs
    ]) if top_today_secs else "개별 종목 장세"

    if m1_t5_w2 > m1_t5_w1 + 3.0:
        regime_msg = (
            f"최근 1개월은 당일 바로 쏘는 1차 종베(**{m1_t5_w1}%**)보다 하루 쉬어간 뒤 재돌파하는 **2차 종베({m1_t5_w2}%)의 승률이 +{round(m1_t5_w2 - m1_t5_w1, 1)}%p 더 높은 '눌림목·N자형 순환매 장세'**입니다. "
            f"당일 급등주 추격보다 D+1일 차 조정을 버틴 주도주 종가 공략이 훨씬 유리합니다."
        )
    elif m1_t5_w1 > m1_t5_w2 + 3.0:
        regime_msg = (
            f"최근 1개월은 **1차 종베 승률({m1_t5_w1}%)**이 2차 종베(**{m1_t5_w2}%**)를 앞서는 **'강한 당일 모멘텀·돌파 장세'**입니다. "
            f"대금 상위 30위 내 수급과 강세 섹터가 집중된 당일 대장주를 1차 종가베팅으로 공략하는 것이 효과적입니다."
        )
    else:
        regime_msg = (
            f"최근 1개월은 **1차 종베({m1_t5_w1}%)**와 **2차 종베({m1_t5_w2}%)**가 균형을 이루는 **'주도주 연속성 장세'**입니다. "
            f"아래 최근 1개월 강세 시그널을 보유한 TOP 5 종목 위주로 1·2차 릴레이 공략이 모두 유효합니다."
        )

    lines.extend([
        "\n### 🧭 1-2. [시황 나침반] TOP 5 데이터로 본 요즘 시장 흐름 자동 판독 브리핑",
        f"- **TOP 5 전체 승률 추이:** 전체 누적(1차 **{all_t5_w1}%** / 2차 **{all_t5_w2}%**) ➔ {note_3m}(1차 **{m3_t5_w1}%** / 2차 **{m3_t5_w2}%**) ➔ **{note_1m}(1차 {m1_t5_w1}% / 2차 {m1_t5_w2}%)**",
        f"- **금일({day_0_latest}) 대금 30위 내 양봉 집중 강세 섹터:** {lead_sec_str}",
        f"- **현재 장세 성격 진단:** {regime_msg}",
        f"- 🔥 **최근 1개월 [1차 종베] 최고 승률 조건:** {hot_1st_str}",
        f"- 🔥 **최근 1개월 [2차 종베] 최고 승률 조건:** {hot_2nd_str}",
        f"- ⚠️ **최근 1개월 탄력이 둔화된 조건 (비중 축소 권장):** {cool_str}"
    ])

    lines.extend([
        "\n---",
        f"## 📊 1-3. [전체 모수(대금 {TOP_N_VOL}위 내 양봉)] 시그널 옵션별 1·2·3차 누적 승률 랭킹",
        "| 순위 | D0 발생 옵션 (시그널) | 누적 표본 | **1차 종베 승률(D0➔D1)** | 1차 최고 | **2차 종베 승률(D1➔D2)** | 2차 최고 | **3차 종베 승률(D2➔D3)** | 3차 최고 |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    ])

    stats = []
    for col in report_signal_cols:
        sub = db_df[db_df[col] == 1]
        cnt = len(sub)
        w1, r1, w2, r2, w3, r3 = calc_metrics(sub)
        s_name = col.split("_", 1)[1]
        stats.append((s_name, cnt, w1, r1, w2, r2, w3, r3))

    stats.sort(key=lambda x: (x[4], x[2], x[6]), reverse=True)
    for idx, (s_name, cnt, w1, r1, w2, r2, w3, r3) in enumerate(stats, 1):
        lines.append(
            f"| {idx}위 | **{s_name}** | {cnt:,}건 | "
            f"**{w1}%** | +{r1}% | "
            f"**{w2}%** | +{r2}% | "
            f"**{w3}%** | +{r3}% |"
        )

    lines.extend([
        "\n---",
        "## 🏅 2. 최근 깃허브 추천 TOP 5 종목의 실제 채점 결과 (최근 3거래일 검증 완료분)",
        "| 기준일(D0) | 추천순위 | 종목명 (티커) | 소속 섹터 | 대금순위 | 보유옵션 | 1차 종베(D0➔D1) | **2차 종베(D1➔D2)** | 3차 종베(D2➔D3) |",
        "| :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |"
    ])
    recent_3days = unique_dates[-3:]
    recent_t5 = top5_df[top5_df["Base_Date"].isin(recent_3days)].sort_values(by=["Base_Date", "Pick_Rank"], ascending=[False, True])
    for _, r in recent_t5.iterrows():
        m1 = f"⭕ +{r['Bet1_Max_Ret']}%" if r["Bet1_Win_3Pct"] == 1 else f"❌ {r['Bet1_Max_Ret']}%"
        m2 = f"⭕ **+{r['Bet2_Max_Ret']}%**" if r["Bet2_Win_3Pct"] == 1 else f"❌ {r['Bet2_Max_Ret']}%"
        m3 = f"⭕ +{r['Bet3_Max_Ret']}%" if r["Bet3_Win_3Pct"] == 1 else f"❌ {r['Bet3_Max_Ret']}%"
        sec_txt = r.get("Sector", sector_map.get(str(r["Ticker"]), "기타"))
        lines.append(
            f"| {r['Base_Date']} | **TOP {r['Pick_Rank']}** | **{r['Name']}** ({r['Ticker']}) | "
            f"{sec_txt} | {r['Rank']}위 | {r['Sig_Count']}개 | {m1} | {m2} | {m3} |"
        )

    lines.append(f"\n---\n## 🚀 3. 다음 거래일 오전(10시 전) +3% 매도 목표 — 금일({day_0_latest}) 실전 TOP 5 추천 리스트 (상한가 D+1 가중 & 과열경고 사전 감점)\n")

    if not df_b1.empty:
        lines.append(f"### 🎯 [1차 종가베팅 TOP 5] 당일({day_0_latest}) 신규 주도주 (오늘 종가 매수 ➔ 내일 10시 전 매도 / 상한가 D+1 가중 & 경고 감점)")
        lines.append("| 픽 순위 | 대금순위 | 종목명 (티커) | 소속 섹터(당일평균) | 당일 등락률 | 보유 옵션 수 | 포착된 핵심 옵션 상세 |")
        lines.append("| :---: | :---: | :--- | :---: | :---: | :---: | :--- |")
        for _, r in df_b1.head(5).iterrows():
            lines.append(
                f"| ⭐ **TOP {r['Pick_Rank']}** | {r['Rank']}위 | **{r['Name']}** ({r['Ticker']}) | "
                f"{r['Sector_Info']} | +{r['Base_Fluc']}% | **{r['Sig_Count']}개** | {r['Traits']} |"
            )

    if not df_b2.empty:
        lines.append(f"\n### 🔄 [2차 종가베팅 TOP 5] 전일({day_m1_latest}) 주도주의 D+1일 차 (오늘 종가 재진입 ➔ 내일 10시 전 매도)")
        lines.append("| 픽 순위 | 전일대금순위 | 종목명 (티커) | 소속 섹터(D0평균) | 전일(D0) 등락 | **금일(D+1) 등락** | D0 옵션 수 | D0 핵심 옵션 |")
        lines.append("| :---: | :---: | :--- | :---: | :---: | :---: | :---: | :--- |")
        for _, r in df_b2.head(5).iterrows():
            t_fl = f"+{r['Today_Fluc']}%" if r["Today_Fluc"] > 0 else f"{r['Today_Fluc']}%"
            lines.append(
                f"| 🔥 **TOP {r['Pick_Rank']}** | {r['Rank']}위 | **{r['Name']}** ({r['Ticker']}) | "
                f"{r['Sector_Info']} | +{r['Base_Fluc']}% | **{t_fl}** | **{r['Sig_Count']}개** | {r['Traits']} |"
            )

    if not df_b3.empty:
        lines.append(f"\n### ⚡ [3차 종가베팅 TOP 5] 2일 전({day_m2_latest}) 주도주의 D+2일 차 (오늘 종가 재진입 ➔ 내일 10시 전 매도)")
        lines.append("| 픽 순위 | D0대금순위 | 종목명 (티커) | 소속 섹터(D0평균) | 2일전(D0) 등락 | **금일(D+2) 등락** | D0 옵션 수 | D0 핵심 옵션 |")
        lines.append("| :---: | :---: | :--- | :---: | :---: | :---: | :---: | :--- |")
        for _, r in df_b3.head(5).iterrows():
            t_fl = f"+{r['Today_Fluc']}%" if r["Today_Fluc"] > 0 else f"{r['Today_Fluc']}%"
            lines.append(
                f"| ⭐ **TOP {r['Pick_Rank']}** | {r['Rank']}위 | **{r['Name']}** ({r['Ticker']}) | "
                f"{r['Sector_Info']} | +{r['Base_Fluc']}% | **{t_fl}** | **{r['Sig_Count']}개** | {r['Traits']} |"
            )

    inv_report_lines = run_inverse_backtest_and_report()
    if inv_report_lines:
        lines.extend(inv_report_lines)

    # 야간선물 블록(NIGHT_FUTURES.md)을 리포트 맨 앞에 보존 (w 모드 덮어쓰기로 사라지지 않도록)
    night_block = ""
    if os.path.exists(NIGHT_FUTURES_FILE):
        try:
            with open(NIGHT_FUTURES_FILE, "r", encoding="utf-8") as f:
                night_block = f.read().strip()
        except Exception as e:
            print(f"[경고] {NIGHT_FUTURES_FILE} 읽기 실패 → 야간선물 블록 없이 저장: {e}")
            night_block = ""

    report_body = "\n".join(lines)
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        if night_block:
            f.write(night_block + "\n\n")
        f.write(report_body)
    print("미래 확장형 롤링 윈도우 & 종합 TOP 3(D0·D1·D2 통합 + 10시전 분봉 정밀채점) & 코스피 인버스 통합 리포트 생성 완료!")

if __name__ == "__main__":
    main()
