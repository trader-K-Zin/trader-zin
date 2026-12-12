import os
import re
import csv
import datetime
from playwright.sync_api import sync_playwright

URL = "https://esignal.co.kr/kospi200-futures-night/"
CSV_FILE = "night_futures_db.csv"
MD_FILE = "NIGHT_FUTURES.md"
REPORT_FILE = "WIN_RATE_REPORT.md"

START_MARKER = "<!-- NIGHT_FUTURES_START -->"
END_MARKER = "<!-- NIGHT_FUTURES_END -->"


def fetch_night_futures():
    """esignal.co.kr 야간선물 페이지에서 JS 렌더링 완료 후 마감 수치 추출"""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="ko-KR",
        )
        page = context.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=45000)

        # 숫자(예: 789.05 (+15.45, +2.00%))가 JS로 채워질 때까지 최대 20초 대기
        try:
            page.wait_for_function(
                """() => {
                    const text = document.body ? document.body.innerText : '';
                    return /\\d{2,4}\\.\\d{2}\\s*\\([+-]?\\d+\\.\\d{2},\\s*[+-]?\\d+\\.\\d{2}%\\)/.test(text);
                }""",
                timeout=20000,
            )
        except Exception:
            page.wait_for_timeout(5000)

        body_text = page.inner_text("body")
        browser.close()

    # 1) 현재가/마감가 및 등락폭·등락률 파싱: 예) 789.05 (+15.45, +2.00%)
    main_match = re.search(
        r"(\d{2,4}\.\d{2})\s*\(([+-]?\d+\.\d{2}),\s*([+-]?\d+\.\d{2}%)\)",
        body_text,
    )
    if not main_match:
        raise RuntimeError(
            "야간선물 메인 수치를 찾지 못했습니다. 페이지 텍스트 일부:\n"
            + body_text[:600]
        )

    close_val, diff_val, pct_val = main_match.groups()

    def extract_after(label, pattern=r"(\d{2,4}\.\d{2})"):
        m = re.search(rf"{re.escape(label)}[\s\t\n]+{pattern}", body_text)
        return m.group(1) if m else "-"

    # 2) 표 항목 파싱 (시가/고가/저가, 주간종가/실현변동성/갱신시간)
    row1 = re.search(
        r"시가\s+고가\s+저가\s+(\d{2,4}\.\d{2})\s+(\d{2,4}\.\d{2})\s+(\d{2,4}\.\d{2})",
        body_text,
    )
    if row1:
        open_val, high_val, low_val = row1.groups()
    else:
        open_val = extract_after("시가")
        high_val = extract_after("고가")
        low_val = extract_after("저가")

    row2 = re.search(
        r"주간종가\s+실현변동성\s+갱신시간\s+(\d{2,4}\.\d{2})\s+(\d{1,3}\.\d{2})\s+(\d{2}:\d{2}:\d{2})",
        body_text,
    )
    if row2:
        day_close, rv_val, upd_time = row2.groups()
    else:
        day_close = extract_after("주간종가")
        rv_val = extract_after("실현변동성", r"(\d{1,3}\.\d{2})")
        upd_time = extract_after("갱신시간", r"(\d{2}:\d{2}:\d{2})")

    now_kst = datetime.datetime.utcnow() + datetime.timedelta(hours=9)
    return {
        "Date": now_kst.strftime("%Y-%m-%d"),
        "Close": close_val,
        "Diff": diff_val,
        "Pct": pct_val,
        "Open": open_val,
        "High": high_val,
        "Low": low_val,
        "Day_Close": day_close,
        "RV": rv_val,
        "Updated_Time": upd_time,
        "Fetched_At_KST": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
    }


def save_csv(record):
    fieldnames = [
        "Date", "Close", "Diff", "Pct",
        "Open", "High", "Low", "Day_Close",
        "RV", "Updated_Time", "Fetched_At_KST",
    ]
    rows = []
    if os.path.exists(CSV_FILE):
        with open(CSV_FILE, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for r in reader:
                if r.get("Date") != record["Date"]:
                    rows.append(r)
    rows.append(record)
    rows.sort(key=lambda x: x.get("Date", ""))

    with open(CSV_FILE, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def build_md_block(record):
    sign_icon = "🔴" if record["Pct"].startswith("+") else ("🔵" if record["Pct"].startswith("-") else "⚪")
    return "\n".join([
        START_MARKER,
        "## 🌙 최신 코스피200 야간선물 마감 현황 (자동 수집)",
        f"- **기준일**: `{record['Date']}` (갱신시각 `{record['Updated_Time']}` / 수집 `{record['Fetched_At_KST']} KST`)",
        f"- **야간선물 마감**: {sign_icon} **`{record['Close']}` (`{record['Diff']}`, `{record['Pct']}`)** (주간종가 `{record['Day_Close']}` 대비)",
        f"- **시가 / 고가 / 저가**: `{record['Open']}` / `{record['High']}` / `{record['Low']}` · **실현변동성**: `{record['RV']}`",
        END_MARKER,
    ])


def save_markdown_and_inject_report(record):
    block = build_md_block(record)

    # 1) 독립 파일 NIGHT_FUTURES.md 저장
    with open(MD_FILE, "w", encoding="utf-8") as f:
        f.write(block + "\n")

    # 2) 기존 WIN_RATE_REPORT.md 상단에 자동 삽입/갱신 (기존 Apps Script 동기화 그대로 활용)
    if os.path.exists(REPORT_FILE):
        with open(REPORT_FILE, "r", encoding="utf-8") as f:
            content = f.read()

        if START_MARKER in content and END_MARKER in content:
            pattern = re.compile(
                rf"{re.escape(START_MARKER)}.*?{re.escape(END_MARKER)}",
                flags=re.DOTALL,
            )
            new_content = pattern.sub(block, content)
        else:
            lines = content.splitlines()
            if lines and lines[0].startswith("#"):
                new_content = lines[0] + "\n\n" + block + "\n\n" + "\n".join(lines[1:])
            else:
                new_content = block + "\n\n" + content

        with open(REPORT_FILE, "w", encoding="utf-8") as f:
            f.write(new_content)


def main():
    record = fetch_night_futures()
    save_csv(record)
    save_markdown_and_inject_report(record)
    print(f"[OK] 야간선물 수집 완료: {record['Close']} ({record['Diff']}, {record['Pct']})")


if __name__ == "__main__":
    main()
