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

KST = datetime.timezone(datetime.timedelta(hours=9))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9",
}

UP_WORDS = ("상승", "오른", "올라", "급등", "강세", "점프", "반등", "플러스", "웃돌")
DOWN_WORDS = ("하락", "내린", "내려", "급락", "약세", "밀린", "떨어진", "마이너스", "털썩", "하방")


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
        sign = infer_sign(
            dir_word or clean[max(0, m1.start() - 15):m1.end() + 25],
            raw_pct[0] if raw_pct[0] in "+-" else "",
        )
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
            sign = infer_sign(dir_word or ctx, raw_pct[0] if raw_pct[0] in "+-" else "")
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
            print(f"[경고] 구글 뉴스 RSS 실패 ({q}): {e}")

    # 반드시 최신 발행 시각순으로 정렬
    candidates.sort(key=lambda x: x["pub_dt"], reverse=True)
    return candidates


def fetch_night_futures():
    now_kst = datetime.datetime.now(KST)
    candidates = search_google_news_rss(now_kst)

    for item in candidates:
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

    # 최근 18시간(월요일 60시간) 이내 마감 속보가 없으면 옛날 기사를 쓰지 않고 투명하게 표시
    return {
        "Date": now_kst.strftime("%Y-%m-%d"),
        "Close": "-",
        "Diff": "-",
        "Pct": "속보 미발행 (보합/휴장)",
        "Article_Date": "-",
        "Source": "최신 속보 없음",
        "Article_Title": "최근 마감 속보 기사 없음 (장전 웹검색 보조 확인 필요)",
        "Article_URL": "-",
        "Fetched_At_KST": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
    }


def save_csv(record):
    fieldnames = [
        "Date", "Close", "Diff", "Pct",
        "Article_Date", "Source", "Article_Title", "Article_URL", "Fetched_At_KST",
    ]
    rows = []
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for r in reader:
                if r.get("Date") != record["Date"]:
                    rows.append({k: r.get(k, "-") for k in fieldnames})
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
