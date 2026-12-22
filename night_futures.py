import os
import re
import csv
import datetime
import email.utils
import urllib.parse
import xml.etree.ElementTree as ET
import requests
from bs4 import BeautifulSoup

CSV_FILE = "night_futures_db.csv"
MD_FILE = "NIGHT_FUTURES.md"
REPORT_FILE = "WIN_RATE_REPORT.md"

START_MARKER = "<!-- NIGHT_FUTURES_START -->"
END_MARKER = "<!-- NIGHT_FUTURES_END -->"

FAIL_NETWORK = "수집 실패 · 뉴스 접속 오류"
FAIL_NO_ARTICLE = "자동수집 못 함 · 웹검색으로 확인 필요"
# 리포트를 읽는 제미나이에게 남기는 안내. "웹검색 보조 확인" 문구를 빼면 스스로 찾아보지 않으므로 지우지 말 것
FAIL_GUIDE = (
    "장전 웹검색 보조 확인 필요: '코스피200 야간선물' 검색 또는 "
    "https://esignal.co.kr/kospi200-futures-night/ (추정가) 확인 후 값·출처·시각을 함께 표시. "
    "보합·휴장이라는 뜻 아님, 못 찾으면 '미확인'으로 표시"
)
OLD_FAIL = "속보 미발행 (보합/휴장)"  # 예전 문구 → 저장할 때 새 문구로 바꿈

KST = datetime.timezone(datetime.timedelta(hours=9))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}

UP_WORDS = ("상승", "오른", "올라", "급등", "강세", "점프", "반등", "플러스", "웃돌", "↑", "▲")
DOWN_WORDS = ("하락", "내린", "내려", "급락", "약세", "밀린", "떨어진", "마이너스", "털썩", "하방", "↓", "▼")


def infer_sign(text: str, raw_sign: str = "") -> str:
    if raw_sign in ("+", "-"):
        return raw_sign
    has_up = any(w in text for w in UP_WORDS)
    has_down = any(w in text for w in DOWN_WORDS)
    if has_down and not has_up:
        return "-"
    if has_up and not has_down:
        return "+"
    return ""


def parse_futures_metrics(text: str):
    """기사 제목·본문에서 코스피200 야간선물 마감가, 등락폭, 등락률 추출"""
    clean = re.sub(r"\s+", " ", text)
    # 가격제한폭(±8%) 문구 오탐 방지
    clean = re.sub(r"(?:가격\s*상하한|제한폭)[^.,\n]{0,20}", "", clean)

    close_val, diff_val, pct_val = "-", "-", "-"

    # 패턴 1: "51.30포인트(7.06%) 오른 777.95" / "8.90포인트(1.10%) 하락한 780.10"
    m1 = re.search(
        r"([+-]?\d{1,3}(?:\.\d{1,2})?)\s*(?:포인트|p|P)\s*\(\s*([+-]?\d{1,2}(?:\.\d{1,2})?)%\s*\)\s*"
        r"([가-힣]{1,6})?\s*(?:(\d{3,4}\.\d{2}))?",
        clean,
    )
    if m1:
        raw_diff, raw_pct, dir_word, raw_close = m1.groups()
        raw_sign = raw_pct[0] if raw_pct[0] in "+-" else ""
        # 바로 뒤 단어가 방향을 말해 주지 않으면("에", "로" 등) 앞뒤 문맥으로 판단
        sign = infer_sign(dir_word or "", raw_sign) or infer_sign(clean[max(0, m1.start() - 15):m1.end() + 25])
        diff_val = f"{sign}{raw_diff.lstrip('+-')}"
        pct_val = f"{sign}{raw_pct.lstrip('+-')}%"
        if raw_close and 200 <= float(raw_close) <= 2500:
            close_val = raw_close

    # 패턴 2: "야간선물 ... 2.05% 하락" / "코스피 야간선물 1.2% 상승"
    if pct_val == "-":
        m2 = re.search(
            r"야간선물[^.\n]{0,45}?([+-]?\d{1,2}(?:\.\d{1,2})?)%\s*([가-힣]{1,6})?",
            clean,
        )
        if m2:
            raw_pct, dir_word = m2.groups()
            ctx = clean[max(0, m2.start() - 10):m2.end() + 25]
            raw_sign = raw_pct[0] if raw_pct[0] in "+-" else ""
            near = clean[m2.end(1) + 1:m2.end(1) + 3]  # "1.16%↑" 처럼 바로 붙은 화살표 우선
            sign = infer_sign(near, raw_sign) or infer_sign(dir_word or "") or infer_sign(ctx)
            pct_val = f"{sign}{raw_pct.lstrip('+-')}%"

    # 패턴 3: 마감가 보조 추출 ("777.95에 거래를 마감", "855.10으로 거래를 마쳤다")
    if close_val == "-":
        m3 = re.search(
            r"(\d{3,4}\.\d{2})\s*(?:에|으로|로)?\s*(?:거래를\s*)?(?:마감|마쳤|종료|기록)",
            clean,
        )
        if m3 and 200 <= float(m3.group(1)) <= 2500:
            close_val = m3.group(1)

    # 패턴 4: 등락폭 보조 추출 ("50.10포인트 상승")
    if diff_val == "-":
        m4 = re.search(
            r"([+-]?\d{1,3}\.\d{1,2})\s*(?:포인트|p|P)\s*([가-힣]{1,6})",
            clean,
        )
        if m4:
            raw_diff, dir_word = m4.groups()
            sign = infer_sign(dir_word, raw_diff[0] if raw_diff[0] in "+-" else "")
            diff_val = f"{sign}{raw_diff.lstrip('+-')}"

    return close_val, diff_val, pct_val


def search_google_news_rss(now_kst: datetime.datetime):
    """구글 뉴스 RSS에서 최신 기간 내 야간선물 기사만 수집 후 최신순 정렬"""
    # 월요일(weekday==0)은 금요일 밤(토요일 06시 마감)까지 포함해 60시간, 평일은 18시간 이내만 허용
    is_monday = now_kst.weekday() == 0
    when_param = "when:3d" if is_monday else "when:1d"
    max_age_hours = 60 if is_monday else 18

    queries = [
        f'"코스피200 야간선물" {when_param}',
        f'"코스피 야간선물" {when_param}',
        f'야간선물 코스피 마감 {when_param}',
    ]

    candidates = []
    seen_titles = set()
    failed = 0

    for q in queries:
        rss_url = (
            "https://news.google.com/rss/search?q="
            + urllib.parse.quote(q)
            + "&hl=ko&gl=KR&ceid=KR:ko"
        )
        try:
            res = requests.get(rss_url, headers=HEADERS, timeout=15)
            root = ET.fromstring(res.content)
            for item in root.findall(".//item"):
                title = (item.findtext("title") or "").strip()
                pub_raw = (item.findtext("pubDate") or "").strip()
                if not title or title in seen_titles or not pub_raw:
                    continue
                if "야간선물" not in title and "코스피" not in title:
                    continue

                try:
                    pub_dt = email.utils.parsedate_to_datetime(pub_raw).astimezone(KST)
                except Exception:
                    continue

                age_hours = (now_kst - pub_dt).total_seconds() / 3600.0
                if age_hours < -1 or age_hours > max_age_hours:
                    continue

                seen_titles.add(title)
                desc = BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ", strip=True)
                link = (item.findtext("link") or "").strip()
                candidates.append({
                    "title": title,
                    "snippet": f"{title} {desc}",
                    "url": link,
                    "pub_dt": pub_dt,
                    "pub_str": pub_dt.strftime("%Y-%m-%d %H:%M KST"),
                    "source": "구글뉴스RSS",
                })
        except Exception as e:
            failed += 1
            print(f"[경고] 구글 뉴스 RSS 실패 ({q}): {e}")

    # 반드시 최신 발행 시각순으로 정렬
    candidates.sort(key=lambda x: x["pub_dt"], reverse=True)
    return candidates, failed == len(queries)


def load_rows():
    if not os.path.exists(CSV_FILE):
        return []
    with open(CSV_FILE, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def has_value(row):
    return row.get("Close", "-") != "-" or "%" in row.get("Pct", "")


def fetch_night_futures():
    now_kst = datetime.datetime.now(KST)
    today = now_kst.strftime("%Y-%m-%d")
    rows = load_rows()
    # 같은 기사가 며칠 뒤 새 날짜로 다시 올라오는 경우가 있어, 이전 날짜에 쓴 기사는 제외
    used = {r.get("Article_Title") for r in rows if r.get("Date") != today and has_value(r)}
    candidates, all_failed = search_google_news_rss(now_kst)

    for item in candidates:
        if item["title"].replace("|", " ") in used:
            print(f"[건너뜀] 이전 날짜에 이미 쓴 기사: {item['title']}")
            continue
        close_val, diff_val, pct_val = parse_futures_metrics(item["snippet"])
        if pct_val != "-" or close_val != "-":
            return {
                "Date": now_kst.strftime("%Y-%m-%d"),
                "Close": close_val,
                "Diff": diff_val,
                "Pct": pct_val,
                "Article_Date": item["pub_str"],
                "Source": item["source"],
                "Article_Title": item["title"].replace("|", " "),
                "Article_URL": item["url"],
                "Fetched_At_KST": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
            }

    # 오늘 이미 받아 둔 값이 있으면 재실행 실패로 지우지 않는다
    for r in rows:
        if r.get("Date") == today and has_value(r):
            print("[유지] 새 기사 없음 → 오늘 이미 수집한 값 유지")
            return r

    # 값을 못 구한 것은 '보합/휴장'이 아니라 '모름'이므로 그대로 표시
    return {
        "Date": today,
        "Close": "-",
        "Diff": "-",
        "Pct": FAIL_NETWORK if all_failed else FAIL_NO_ARTICLE,
        "Article_Date": "-",
        "Source": "뉴스 접속 오류" if all_failed else "마감 기사 못 찾음",
        "Article_Title": FAIL_GUIDE,
        "Article_URL": "-",
        "Fetched_At_KST": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
    }


def save_csv(record):
    fieldnames = [
        "Date", "Close", "Diff", "Pct",
        "Article_Date", "Source", "Article_Title", "Article_URL", "Fetched_At_KST",
    ]
    rows = []
    for r in load_rows():
        if r.get("Date") != record["Date"]:
            row = {k: r.get(k, "-") for k in fieldnames}
            if row["Pct"] == OLD_FAIL:
                row["Pct"] = FAIL_NO_ARTICLE
            rows.append(row)
    rows.append(record)
    rows.sort(key=lambda x: x["Date"], reverse=True)

    with open(CSV_FILE, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def build_md_block(record):
    return (
        f"{START_MARKER}\n"
        f"## 🌙 최신 코스피200 야간선물 마감 현황 ({record['Date']} KST 기준)\n"
        f"- **마감가**: `{record['Close']}` | **전일 주간종가 대비**: `{record['Diff']} ({record['Pct']})`\n"
        f"- **참고 기사**: {record['Article_Title']} (`{record['Article_Date']}`)\n"
        f"- **수집 출처**: {record['Source']} | **수집 시각**: `{record['Fetched_At_KST']} KST`\n"
        f"{END_MARKER}"
    )


def update_markdown_files(record):
    block = build_md_block(record)

    with open(MD_FILE, "w", encoding="utf-8") as f:
        f.write(block + "\n")

    if os.path.exists(REPORT_FILE):
        with open(REPORT_FILE, "r", encoding="utf-8") as f:
            content = f.read()
        pattern = re.compile(
            rf"{re.escape(START_MARKER)}.*?{re.escape(END_MARKER)}",
            re.DOTALL,
        )
        if pattern.search(content):
            new_content = pattern.sub(block, content, count=1)
        else:
            new_content = block + "\n\n" + content
        with open(REPORT_FILE, "w", encoding="utf-8") as f:
            f.write(new_content)
    else:
        with open(REPORT_FILE, "w", encoding="utf-8") as f:
            f.write(block + "\n")


def main():
    record = fetch_night_futures()
    save_csv(record)
    update_markdown_files(record)
    print("수집 완료:", record)


if __name__ == "__main__":
    main()
