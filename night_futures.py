


YML 아이콘
night_futures
name: 코스피200 야간선물 아침 자동 수집

on:
  schedule:
    # UTC 21:15 (일~목) = 한국시간(KST) 오전 06:15 (월~금)
    - cron: '15 21 * * 0-4'
  workflow_dispatch:

permissions:
  contents: write

jobs:
  fetch-night-futures:
    runs-on: ubuntu-latest
    steps:
      - name: 저장소 체크아웃
        uses: actions/checkout@v4

      - name: Python 설정
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Playwright 및 Chromium 설치
        run: |
          pip install playwright
          playwright install chromium

      - name: 야간선물 마감 데이터 수집
        run: python night_futures.py

      - name: 수집 결과 자동 커밋 및 푸시
        run: |
          git config --local user.email "actions@github.com"
          git config --local user.name "GitHub Actions"
          git add night_futures_db.csv NIGHT_FUTURES.md WIN_RATE_REPORT.md
          git diff --quiet && git diff --staged --quiet || git commit -m "야간선물 마감 데이터 자동 업데이트"
          git push
