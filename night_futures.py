import os
import re
import csv
import datetime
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
        sign = infer_sign(dir_word or clean[max(0, m1.start() - 15):m1.end() + 25], raw_pct[0] if raw_pct[0] in "+-" else "")
        diff_num = raw_diff.lstrip("+-")
        pct_num = raw_pct.lstrip("+-")
        diff_val = f"{sign}{diff_num}"
        pct_val = f"{sign}{pct_num}%"
        if raw_close and 200 <= float(raw_close) <= 2500:
            close_val = raw_close

    # 패턴 2: "2.05% 하락한 987.60에 마감" / "4.32% 급락"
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

    # 패턴 4: 등락폭 보조 추출 ("50.10포인트 상승한 855.10")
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


def fetch_article_text(url: str) -> str:
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.encoding = r.apparent_encoding or "utf-8"
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        return soup.get_text(" ", strip=True)[:6000]
    except Exception:
        return ""


def search_naver_news():
    """네이버 뉴스 최신순 검색으로 야간선물 마감 속보 수집"""
    candidates = []
    queries = ['"코스피200 야간선물" 마감', '"코스피 야간선물" 마감']
    for q in queries:
        url = (
            "https://search.naver.com/search.naver?where=news&sort=1&query="
            + urllib.parse.quote(q)
        )
        try:
            res = requests.get(url, headers=HEADERS, timeout=15)
            soup = BeautifulSoup(res.text, "html.parser")
            for a in soup.select("a.news_tit, a[data-heatmap-target='.tit']"):
                title = a.get_text(" ", strip=True)
                href = a.get("href", "")
                if not title or "야간선물" not in title and "선물" not in title:
                    continue
                parent = a.find_parent("li") or a.find_parent("div")
                snippet = parent.get_text(" ", strip=True) if parent else title
                candidates.append({"title": title, "snippet": snippet, "url": href, "source": "네이버뉴스"})
        except Exception as e:
            print(f"[경고] 네이버 뉴스 검색 실패 ({q}): {e}")
    return candidates


def search_google_news_rss():
    """구글 뉴스 RSS 백업 검색"""
    candidates = []
    queries = ['"코스피200 야간선물"', '"코스피 야간선물" 마감']
    for q in queries:
        rss_url = (
            "https://news.google.com/rss/search?q="
            + urllib.parse.quote(q)
            + "&hl=ko&gl=KR&ceid=KR:ko"
        )
        try:
            res = requests.get(rss_url, headers=HEADERS, timeout=15)
            root = ET.fromstring(res.content)
            for item in root.findall(".//item")[:8]:
                title = (item.findtext("title") or "").strip()
                desc = BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ", strip=True)
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                candidates.append({
                    "title": title,
                    "snippet": f"{title} {desc}",
                    "url": link,
                    "pub_date": pub,
                    "source": "구글뉴스RSS",
                })
        except Exception as e:
            print(f"[경고] 구글 뉴스 RSS 실패 ({q}): {e}")
    return candidates


def fetch_night_futures():
    now_kst = datetime.datetime.now(KST)
    candidates = search_naver_news() + search_google_news_rss()

    seen_titles = set()
    for item in candidates:
        title = item["title"]
        if title in seen_titles:
            continue
        seen_titles.add(title)

        # 1차: 제목 + 스니펫 파싱
        close_val, diff_val, pct_val = parse_futures_metrics(item["snippet"])

        # 2차: 수치가 부족하고 직접 기사 URL이면 원문 본문 파싱
        if (close_val == "-" or pct_val == "-") and item["url"].startswith("http") and "news.google.com" not in item["url"]:
            body = fetch_article_text(item["url"])
            if body:
                c2, d2, p2 = parse_futures_metrics(f"{title} {body}")
                close_val = close_val if close_val != "-" else c2
                diff_val = diff_val if diff_val != "-" else d2
                pct_val = pct_val if pct_val != "-" else p2

        if pct_val != "-" or close_val != "-":
            return {
                "Date": now_kst.strftime("%Y-%m-%d"),
                "Close": close_val,
                "Diff": diff_val,
                "Pct": pct_val,
                "Source": item["source"],
                "Article_Title": title.replace("|", " "),
                "Article_URL": item["url"],
                "Fetched_At_KST": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
            }

    # 보합장 또는 휴장일로 속보 기사가 없을 때도 워크플로우를 정상 기록
    return {
        "Date": now_kst.strftime("%Y-%m-%d"),
        "Close": "-",
        "Diff": "-",
        "Pct": "속보 미발행 (보합/휴장)",
        "Source": "뉴스 미탐지",
        "Article_Title": "당일 야간선물 마감 속보 없음 (장전 웹검색 보조 확인 필요)",
        "Article_URL": "-",
        "Fetched_At_KST": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
    }


def save_csv(record):
    fieldnames = [
        "Date", "Close", "Diff", "Pct",
        "Source", "Article_Title", "Article_URL", "Fetched_At_KST",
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
        f"- **참고 기사**: {record['Article_Title']}\n"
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
