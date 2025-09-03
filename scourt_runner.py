#!/usr/bin/env python3
"""
scourt_runner.py — 대법원 공고 게시판 크롤러 → 노션 업로드

매핑
- Name  → 매각기관(seller)
- Court → 관할법원(court)  # 항상 rich_text 저장
- Title → 제목(title)      # rich_text
- Phone → 전화번호(phone)  # phone_number 우선, 없으면 rich_text
- Posted/Expire → 작성일/공고만료일
- 첨부: PDF/HWP 다운로드 후 Direct Upload(≤20MB), 실패 시 외부링크 폴백
- javascript:download(...)는 Selenium 클릭 다운로드(옵션)

필요 패키지
  pip install requests beautifulsoup4 lxml python-dotenv tenacity notion-client selenium webdriver-manager

.env 예시
  NOTION_API_TOKEN=secret_xxx
  NOTION_DATABASE_ID=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
  SC_MAX_PAGES=3
  SC_MODE=since-last           # today | since-last | full
  SC_DOWNLOAD_DIR=             # 비우면 ./downloads/날짜/
  SC_USE_SELENIUM=1            # javascript:download(...) 처리
  SC_HEADLESS=1
"""
import os, re, json, time, pathlib, datetime as dt
from dataclasses import dataclass
from typing import Optional, Iterable
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from tenacity import retry, stop_after_attempt, wait_exponential_jitter
from notion_client import Client

# Selenium (옵션)
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

# -------------------------- 설정 --------------------------
load_dotenv()

BASE_LIST = "https://www.scourt.go.kr/portal/notice/realestate/RealNoticeList.work"
UA = (
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
)
HEADERS = {"User-Agent": UA}

MAX_PAGES = int(os.getenv("SC_MAX_PAGES", "3"))
MODE = os.getenv("SC_MODE", "since-last").lower().strip()
DOWNLOAD_DIR = os.getenv("SC_DOWNLOAD_DIR", "").strip()

NOTION_TOKEN = os.getenv("NOTION_API_TOKEN", "").strip()
NOTION_DB = os.getenv("NOTION_DATABASE_ID", "").strip()

USE_SELENIUM = os.getenv("SC_USE_SELENIUM", "1").strip() in ("1", "true", "True")
HEADLESS = os.getenv("SC_HEADLESS", "1").strip() in ("1", "true", "True")

STATE_PATH = pathlib.Path(".state.json")
TIMEOUT = 20

# -------------------------- 모델 --------------------------
@dataclass
class Notice:
  seq_id: str
  seller: str           # 매각기관
  court: str            # 관할법원
  title: str            # 제목
  posted: Optional[dt.date]
  expire: Optional[dt.date]
  phone: Optional[str]
  view_url: str
  pdf_url: Optional[str]
  pdf_name: Optional[str]

# -------------------------- HTTP --------------------------
@retry(stop=stop_after_attempt(3), wait=wait_exponential_jitter(1, 5))
def http_get(url: str, **kw) -> requests.Response:
  kw.setdefault("headers", HEADERS)
  kw.setdefault("timeout", TIMEOUT)
  r = requests.get(url, **kw)
  r.raise_for_status()
  return r

def parse_date(text: Optional[str]) -> Optional[dt.date]:
  """단일 날짜 2025.10.02 / 2025. 10. 02 모두 지원"""
  if not text:
    return None
  # 숫자와 구분자 사이 공백 허용
  m = re.search(r"(20\d{2})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})", text)
  if not m:
    return None
  y, mo, d = map(int, m.groups())
  return dt.date(y, mo, d)

def parse_date_range(text: Optional[str]) -> tuple[Optional[dt.date], Optional[dt.date]]:
  """
  '2025.09.03 ~ 2025.10.02' 같은 범위에서 (start, end) 추출.
  공백/다양한 구분자 허용.
  """
  if not text:
    return None, None
  # ~ 기준으로 양쪽에서 날짜 후보 2개 찾기
  # 1) 전체 문자열에서 날짜 2개 추출
  dates = re.findall(r"(20\d{2})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})", text)
  if len(dates) >= 2:
    s = dt.date(*map(int, dates[0]))
    e = dt.date(*map(int, dates[1]))
    return s, e
  # 2) 날짜 1개만 있으면 단일로 간주
  if len(dates) == 1:
    y, mo, d = map(int, dates[0])
    single = dt.date(y, mo, d)
    return single, None
  return None, None

# -------------------------- 파싱 --------------------------
def find_pdf_in_detail(soup: BeautifulSoup, base_url: str) -> tuple[Optional[str], Optional[str]]:
  selectors = [
    "a[href^='javascript:download']",
    "a[href$='.pdf']", "a[href$='.PDF']",
    "a[href$='.hwp']", "a[href$='.HWP']",
    "a[href*='download']", "a[href*='Download']",
  ]
  for sel in selectors:
    for a in soup.select(sel):
      href = (a.get("href") or "").strip()
      if not href:
        continue
      text = (a.get_text() or "").strip()
      url = urljoin(base_url, href)
      name = text or pathlib.Path(href).name
      return url, name
  return None, None

def td_after(label_regex: str, soup: BeautifulSoup) -> str:
  """
  표 <tr>을 훑되, 행 안의 모든 th/td를 라벨 후보로 본다.
  라벨이 매칭되면 그 이후에 나오는 '첫 번째 td'를 값으로 반환.
  td가 없으면 라벨 셀 텍스트를 반환(보수적 폴백).
  """
  pat = re.compile(label_regex)
  for tr in soup.select("tr"):
    cells = tr.find_all(["th", "td"])
    for i, cell in enumerate(cells):
      label_txt = (cell.get_text(strip=True) or "")
      if pat.search(label_txt):
        # 매칭된 셀 이후에서 첫 번째 td를 값으로 사용
        for j in range(i + 1, len(cells)):
          if cells[j].name == "td":
            return cells[j].get_text(strip=True)
        # td가 없으면 라벨 텍스트라도 반환(폴백)
        return label_txt
  return ""


def parse_detail(html: str, detail_url: str, seq_id: str, title_fallback: str, court_fallback: str) -> Notice:
  soup = BeautifulSoup(html, 'lxml')

  seller = td_after(r"매각기관", soup) or ""
  court  = td_after(r"관할법원", soup) or ""
  if court.strip() in ("관할법원 찾기", "관할법원찾기"):
    court = ""
  title  = td_after(r"제목", soup) or title_fallback
  posted = parse_date(td_after(r"작성일|게시일|등록일", soup))
  expire = parse_date(td_after(r"공고\s*만료|만료\s*일|공고만료일|만료", soup))
  if not expire:
    period_txt = td_after(r"(공고|게시|게재)\s*기간", soup)
    if period_txt:
      _, end_d = parse_date_range(period_txt)
      if end_d:
        expire = end_d

  phone  = td_after(r"전화번호|연락처", soup) or None

  pdf_url, pdf_name = find_pdf_in_detail(soup, detail_url)

  return Notice(seq_id, seller, court, title, posted, expire, phone, detail_url, pdf_url, pdf_name)

def iter_list_pages(max_pages: int) -> Iterable[tuple[str, str]]:
  for page in range(1, max_pages + 1):
    url = f"{BASE_LIST}?pageIndex={page}"
    yield url, http_get(url).text

def extract_rows(list_html: str) -> list[dict]:
  soup = BeautifulSoup(list_html, 'lxml')
  rows = []
  for tr in soup.select('table tbody tr'):
    a = tr.find('a', href=True)
    if not a:
      continue
    href = a['href']
    view_url = urljoin(BASE_LIST, href)
    m = re.search(r"seq_id=(\d+)", href)
    seq_id = m.group(1) if m else re.sub(r"\D", "", href)
    title = a.get_text(strip=True)
    tds = [td.get_text(strip=True) for td in tr.find_all('td')]
    court = tds[1] if len(tds) >= 2 else ''
    rows.append({
      'seq_id': seq_id or '',
      'title': title,
      'court': court,
      'view_url': view_url,
    })
  return rows

# -------------------------- 상태 --------------------------
def load_state() -> dict:
  if STATE_PATH.exists():
    try:
      return json.loads(STATE_PATH.read_text('utf-8'))
    except Exception:
      return {"last_seq_id": None, "last_run": None}
  return {"last_seq_id": None, "last_run": None}

def save_state(state: dict):
  STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), 'utf-8')

def should_pick(notice: Notice, state: dict) -> bool:
  if MODE == 'full':
    return True
  if MODE == 'today':
    return (notice.posted == dt.date.today()) if notice.posted else False
  last_seq = state.get('last_seq_id')
  if not last_seq or not last_seq.isdigit() or not (notice.seq_id or '').isdigit():
    return True
  return int(notice.seq_id) > int(last_seq)

# -------------------------- 다운로드 --------------------------
def _download_file(url: str, dest_dir: pathlib.Path, suggested_name: str | None) -> Optional[str]:
  try:
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = suggested_name or pathlib.Path(url).name or f"doc_{int(time.time())}.pdf"
    if not re.search(r"\.(pdf|hwp)$", name, re.I):
      name += '.pdf'
    path = dest_dir / name
    with requests.get(url, headers=HEADERS, timeout=60, stream=True) as r:
      r.raise_for_status()
      with open(path, 'wb') as f:
        for chunk in r.iter_content(chunk_size=8192):
          if chunk:
            f.write(chunk)
    return str(path)
  except Exception as e:
    print(f"[download] 실패: {url} :: {e}")
    return None

def _make_driver(download_dir: pathlib.Path) -> webdriver.Chrome:
  opts = Options()
  if HEADLESS:
    opts.add_argument("--headless=new")
  opts.add_argument("--disable-gpu")
  opts.add_argument("--no-sandbox")
  opts.add_argument("--disable-dev-shm-usage")
  opts.add_argument("--window-size=1280,2000")
  prefs = {
    "download.default_directory": str(download_dir.resolve()),
    "download.prompt_for_download": False,
    "download.directory_upgrade": True,
    "plugins.always_open_pdf_externally": True,
    "safebrowsing.enabled": True
  }
  opts.add_experimental_option("prefs", prefs)
  service = Service(ChromeDriverManager().install())
  return webdriver.Chrome(service=service, options=opts)

def _wait_for_download(dir_path: pathlib.Path, expected_name: Optional[str], timeout: int = 90) -> Optional[str]:
  end = time.time() + timeout
  expected_norm = (expected_name or '').strip()
  while time.time() < end:
    files = list(dir_path.glob("*"))
    busy = any(f.suffix == ".crdownload" for f in files)
    done = [f for f in files if f.is_file() and f.suffix != ".crdownload"]
    if expected_norm:
      for f in done:
        if f.name == expected_norm:
          return str(f)
    if done and not busy and not expected_norm:
      latest = max(done, key=lambda p: p.stat().st_mtime)
      return str(latest)
    time.sleep(0.5)
  return None

def _selenium_download(detail_url: str, download_dir: pathlib.Path, target_js: Optional[str]) -> Optional[str]:
  driver = _make_driver(download_dir)
  try:
    driver.get(detail_url)
    anchors = driver.find_elements(By.CSS_SELECTOR, "a[href^='javascript:download']")
    target = None
    if target_js:
      for a in anchors:
        href = a.get_attribute('href') or ''
        if href.strip() == target_js.strip():
          target = a
          break
    if not target and anchors:
      target = anchors[0]
    if not target:
      return None
    real_nm = None
    m = re.search(r"javascript:download\(['\"][^'\"]+['\"],['\"]([^'\"]+)['\"]\)", target_js or "")
    if m:
      real_nm = m.group(1)
    target.click()
    return _wait_for_download(download_dir, real_nm)
  finally:
    try:
      driver.quit()
    except Exception:
      pass

# -------------------------- 노션 --------------------------
def _normalize_phone(p: str) -> str:
  p = re.sub(r"[^0-9-]", "", p or "")
  p = re.sub(r"-{2,}", "-", p).strip("-")
  return p

def _date_prop(d: Optional[dt.date]) -> dict:
  """Notion date property helper: None이면 {'date': None}"""
  return {"date": {"start": d.isoformat()}} if d else {"date": None}

class Notion:
  def __init__(self, token: str, db_id: str):
    self.client = Client(auth=token)
    self.db_id = db_id
    self.rest_headers = {
      "Authorization": f"Bearer {token}",
      "Notion-Version": "2022-06-28"
    }
    try:
      meta = self.client.databases.retrieve(database_id=db_id)
      props = meta.get("properties", {})
      self.prop_types = {k: v.get("type") for k, v in props.items()}
    except Exception:
      self.prop_types = {}

  def exists(self, seq_id: str) -> bool:
    if not seq_id:
      return False
    try:
      resp = self.client.databases.query(
        **{
          "database_id": self.db_id,
          "filter": {"property": "SeqID", "rich_text": {"equals": seq_id}},
          "page_size": 1
        }
      )
      return bool(resp.get('results'))
    except Exception as e:
      print(f"[notion.exists] 오류: {e}")
      return False

  def _direct_upload(self, file_path: str, mime: str) -> Optional[str]:
    try:
      r = requests.post(
        "https://api.notion.com/v1/file_uploads",
        json={"filename": pathlib.Path(file_path).name, "content_type": mime},
        headers={**self.rest_headers, "content-type": "application/json"},
        timeout=30
      )
      r.raise_for_status()
      fu_id = r.json()["id"]
      with open(file_path, "rb") as f:
        files = {"file": (pathlib.Path(file_path).name, f, mime)}
        r2 = requests.post(
          f"https://api.notion.com/v1/file_uploads/{fu_id}/send",
          headers=self.rest_headers,
          files=files,
          timeout=120
        )
        r2.raise_for_status()
      return fu_id
    except Exception as e:
      print(f"[notion.upload] direct upload 실패: {e}")
      return None

  def create_page(self, n: Notice, local_file: Optional[str] = None, mime: str = "application/pdf"):
    props = {}
    # Name(title) ← seller
    props["Name"] = {"title": [{"text": {"content": (n.seller or "(매각기관 미상)")[:200]}}]}

    # Court ← 항상 rich_text
    court_val = (n.court or "미상")[:100]
    props["Court"] = {"rich_text": [{"text": {"content": court_val}}]}

    # Title ← rich_text
    props["Title"] = {"rich_text": [{"text": {"content": n.title[:200] if n.title else ""}}]}

    # Posted / Expire
    props["Posted"] = _date_prop(n.posted)
    props["Expire"] = _date_prop(n.expire)

    # Phone (phone_number 또는 rich_text)
    if n.phone:
      phone_val = _normalize_phone(n.phone)
      if self.prop_types.get("Phone") == "phone_number":
        props["Phone"] = {"phone_number": phone_val}
      else:
        props["Phone"] = {"rich_text": [{"text": {"content": phone_val}}]}

    # SeqID / Source
    props["SeqID"] = {"rich_text": [{"text": {"content": n.seq_id}}]}
    if self.prop_types.get("Source") == "url":
      props["Source"] = {"url": n.view_url}
    else:
      props["Source"] = {"rich_text": [{"text": {"content": n.view_url}}]}

    page = self.client.pages.create(parent={"database_id": self.db_id}, properties=props)
    page_id = page["id"]

    # 파일 첨부
    attached = False

    def append_file_block(file_obj: dict):
      self.client.blocks.children.append(page_id, children=[
        {"object": "block", "type": "file", "file": file_obj}
      ])

    if local_file and os.path.exists(local_file) and os.path.getsize(local_file) <= 20 * 1024 * 1024:
      fu_id = self._direct_upload(local_file, mime)
      if fu_id:
        append_file_block({"type": "file_upload", "file_upload": {"id": fu_id}})
        try:
          self.client.pages.update(page_id=page_id, properties={
            "PDF": {"type": "files", "files": [
              {"type": "file_upload", "file_upload": {"id": fu_id}, "name": pathlib.Path(local_file).name}
            ]}
          })
        except Exception:
          pass
        attached = True

    if not attached and n.pdf_url and n.pdf_url.lower().startswith(("http://", "https://")):
      append_file_block({"type": "external", "external": {"url": n.pdf_url}})
      try:
        self.client.pages.update(page_id=page_id, properties={
          "PDF": {"type": "files", "files": [
            {"type": "external", "name": n.pdf_name or "첨부", "external": {"url": n.pdf_url}}
          ]}
        })
      except Exception:
        pass

    return page

# -------------------------- 메인 --------------------------
def crawl_one_detail(row: dict) -> Optional[Notice]:
  url = row['view_url']
  try:
    html = http_get(url).text
  except Exception as e:
    print(f"[detail] 요청 실패: {url} :: {e}")
    return None
  try:
    n = parse_detail(html, url, row['seq_id'], row['title'], row['court'])
    return n
  except Exception as e:
    print(f"[detail] 파싱 실패: {url} :: {e}")
    return None

def main():
  use_notion = bool(NOTION_TOKEN and NOTION_DB)
  notion = Notion(NOTION_TOKEN, NOTION_DB) if use_notion else None

  state = load_state()

  picked: list[Notice] = []
  newest_seq_observed: Optional[str] = None

  for list_url, list_html in iter_list_pages(MAX_PAGES):
    rows = extract_rows(list_html)
    if not rows:
      print(f"[list] 빈 페이지: {list_url}")
      continue
    for row in rows:
      detail = crawl_one_detail(row)
      if not detail:
        continue
      if newest_seq_observed is None:
        newest_seq_observed = detail.seq_id or newest_seq_observed
      if should_pick(detail, state):
        picked.append(detail)

    if MODE == 'since-last' and state.get('last_seq_id') and rows and rows[-1].get('seq_id'):
      try:
        last_seq = int(state.get('last_seq_id')) if str(state.get('last_seq_id')).isdigit() else None
        tail_seq = int(rows[-1]['seq_id']) if str(rows[-1]['seq_id']).isdigit() else None
        if last_seq and tail_seq and tail_seq <= last_seq:
          break
      except Exception:
        pass

  if not picked:
    print("[info] 신규 항목 없음.")
    if newest_seq_observed:
      state['last_seq_id'] = newest_seq_observed
      state['last_run'] = dt.datetime.now().isoformat()
      save_state(state)
    return

  picked.sort(key=lambda x: int(x.seq_id) if (x.seq_id and x.seq_id.isdigit()) else -1, reverse=True)

  base_dir = pathlib.Path(DOWNLOAD_DIR) if DOWNLOAD_DIR else pathlib.Path('downloads') / dt.date.today().isoformat()

  created = 0
  for n in picked:
    local_path = None
    if n.pdf_url:
      if n.pdf_url.startswith('javascript:download(') and USE_SELENIUM:
        local_path = _selenium_download(n.view_url, base_dir, n.pdf_url)
      elif n.pdf_url.lower().startswith(("http://", "https://")):
        local_path = _download_file(n.pdf_url, base_dir, n.pdf_name)

    # 로그
    print("----- 공고 -----")
    print(f"SeqID: {n.seq_id}")
    print(f"매각기관: {n.seller}")
    print(f"관할법원: {n.court}")
    print(f"제목: {n.title}")
    print(f"작성일: {n.posted}")
    print(f"공고만료일: {n.expire}")
    print(f"전화번호: {n.phone}")
    print(f"상세 URL: {n.view_url}")
    print(f"첨부 URL: {n.pdf_url}")
    print(f"다운로드 경로: {local_path}")

    # 노션 업로드
    if notion is not None:
      try:
        if notion.exists(n.seq_id):
          print(f"[skip] 이미 존재: {n.seq_id} {n.title}")
        else:
          mime = "application/pdf"
          if local_path and local_path.lower().endswith('.hwp'):
            mime = "application/x-hwp"
          notion.create_page(n, local_file=local_path, mime=mime)
          created += 1
          print(f"[ok] 업로드: {n.seq_id} {n.title}")
      except Exception as e:
        print(f"[err] 업로드 실패: {n.seq_id} {n.title} :: {e}")

    print("---------------")
    time.sleep(0.2)

  # 상태 업데이트
  max_seq = None
  for n in picked:
    if n.seq_id and n.seq_id.isdigit():
      v = int(n.seq_id)
      max_seq = v if max_seq is None else max(max_seq, v)
  if max_seq is not None:
    state['last_seq_id'] = str(max_seq)
  elif newest_seq_observed:
    state['last_seq_id'] = newest_seq_observed
  state['last_run'] = dt.datetime.now().isoformat()
  save_state(state)

  if notion is not None:
    print(f"[done] 신규 {created}건 업로드 완료. (총 후보 {len(picked)}건)")
  else:
    print(f"[done] 신규 {len(picked)}건 로그 출력 완료. (.env에 NOTION_* 설정 시 업로드 수행)")

if __name__ == '__main__':
  main()
