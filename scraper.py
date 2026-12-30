import os, time, json, re
from bs4 import BeautifulSoup
from datetime import datetime, timedelta, timezone
import gspread
from google.oauth2.service_account import Credentials
from gspread.utils import rowcol_to_a1
from selenium import webdriver
from selenium.webdriver.chrome.options import Options

from ingredient_utils import MfdsClient, clean_ingredient, extract_from_name, is_missing

# 1. 설정
scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
gcp_secret = os.environ.get("GCP_SERVICE_ACCOUNT")
sheet_id = os.environ.get("GOOGLE_SHEET_ID")
mfds_api_key = os.environ.get("MFDS_API_KEY") 

credentials = Credentials.from_service_account_info(json.loads(gcp_secret), scopes=scope)
gc = gspread.authorize(credentials)
worksheet = gc.open_by_key(sheet_id).sheet1

# 2. 날짜 설정 (최근 10일)
KST = timezone(timedelta(hours=9))
today = datetime.now(KST)
start_date = today - timedelta(days=10) 

# 3. 셀레니움 설정 (식약처 봇 탐지 우회 및 렌더러 충돌 방지)
chrome_options = Options()
chrome_options.add_argument("--headless=new")           
chrome_options.add_argument("--no-sandbox")              
chrome_options.add_argument("--disable-dev-shm-usage")   
chrome_options.add_argument("--disable-gpu")             
chrome_options.add_argument("--remote-debugging-port=9222")
chrome_options.add_argument("--disable-extensions")      
chrome_options.add_argument("--blink-settings=imagesEnabled=false") 

# 봇(Bot) 탐지 방어 회피 옵션
chrome_options.add_argument("--disable-blink-features=AutomationControlled")
chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
chrome_options.add_experimental_option("useAutomationExtension", False)
chrome_options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

driver = webdriver.Chrome(options=chrome_options)

# 브라우저 내부의 'webdriver' 식별자를 강제로 지워 일반 브라우저처럼 위장
driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {
    'source': '''
        Object.defineProperty(navigator, 'webdriver', {
          get: () => undefined
        })
    '''
})

driver.set_page_load_timeout(45) # 네트워크가 차단되어 무한 대기하는 현상을 막기 위해 45초 타임아웃 지정

def safe_clean(td):
    text = td.get_text(separator=" ", strip=True)
    labels = ["제품명", "업체명", "허가일자", "전문/일반", "취소/취하일자", "분류"]
    for label in labels:
        text = text.replace(label, "").strip()
    return text

def parse_ingredients(soup):
    """상세페이지 '원료약품 및 분량' 표의 '성분명' 열을 읽는다. (표 밖의 첨가제는 제외)"""
    names = []
    for table in soup.find_all("table"):
        header_row = next((tr for tr in table.find_all("tr") if tr.find("th")), None)
        if not header_row: continue
        headers = ["".join(c.get_text().split()) for c in header_row.find_all(["th", "td"])]
        if not {"성분명", "분량", "규격"} <= set(headers): continue
        idx = headers.index("성분명")
        for tr in table.find_all("tr"):
            cells = tr.find_all(["th", "td"])
            if tr is header_row or len(cells) != len(headers): continue
            name = " ".join(cells[idx].get_text(" ", strip=True).split())
            name = re.sub(r"^성분명\s*", "", name) # 모바일용 라벨이 칸 안에 있는 경우 제거
            if name and name not in names: names.append(name)
    return clean_ingredient(", ".join(names))

def get_detail_info(item_seq):
    url = f"https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetail?itemSeq={item_seq}"
    mfg, rv_type, detail_ingr = "", "", ""
    try:
        driver.get(url)
        time.sleep(2.0) # 로드 속도에 따라 충분한 대기 부여
        soup = BeautifulSoup(driver.page_source, "html.parser")
        
        th_mfg = soup.find("th", string=lambda t: t and "위탁제조업체" in t)
        if th_mfg: mfg = th_mfg.find_next_sibling("td").text.strip()
        
        th_rv = soup.find("th", string=lambda t: t and "허가심사유형" in t)
        if th_rv: rv_type = th_rv.find_next_sibling("td").text.strip()
        
        detail_ingr = parse_ingredients(soup)
    except Exception as e:
        print(f"      ⚠️ 상세페이지 로드 실패로 기본 처리 (코드: {item_seq}), 원인: {e}")
    return mfg, rv_type, detail_ingr

def backfill_ingredients(records):
    """주성분이 비어 있던 기존 행을 상세페이지에서 채우고, AI_분류를 비워 다음 단계(ai_analyst)에서 재분류되게 한다."""
    targets = [(i, str(r.get('품목기준코드', '')).strip()) for i, r in enumerate(records, start=2) if is_missing(r.get('주성분'))]
    targets = [(i, seq) for i, seq in targets if seq]
    if not targets: return
    print(f"=== 🔧 주성분 누락 {len(targets)}건 보완 시작 ===")
    header = [h.strip() for h in worksheet.row_values(1)]
    ingr_col, cat_col = header.index("주성분") + 1, header.index("AI_분류") + 1
    filled = 0
    for r_num, item_seq in targets:
        ingr = get_detail_info(item_seq)[2]
        if not ingr:
            print(f"   ➖ [{r_num}행] 상세페이지에서 성분을 찾지 못함 (코드: {item_seq})")
            continue
        try:
            worksheet.batch_update([
                {"range": rowcol_to_a1(r_num, ingr_col), "values": [[ingr]]},
                {"range": rowcol_to_a1(r_num, cat_col), "values": [[""]]},
            ])
            filled += 1
            print(f"   ✅ [{r_num}행] {ingr}")
        except Exception as e:
            print(f"   ❌ [{r_num}행] 시트 저장 실패: {e}")
        time.sleep(1.0)
    print(f"🔧 주성분 {filled}/{len(targets)}건 보완 완료")

def run_scraper():
    print(f"=== 🚀 안정화 수집 시작 ({start_date.strftime('%Y-%m-%d')} ~) ===")
    search_url = (f"https://nedrug.mfds.go.kr/pbp/CCBAE01/getItemPermitIntro?page=1&limit=100&searchYn=true&sDateGb=date&"
                  f"sYear={today.year}&sMonth={today.month}&sPermitDateStart={start_date.strftime('%Y-%m-%d')}&"
                  f"sPermitDateEnd={today.strftime('%Y-%m-%d')}&btnSearch=")
    
    rows = []
    # 메인 목록 조회 자체를 최대 3회까지 재시도하는 안정화 장치 추가
    for attempt in range(1, 4):
        try:
            print(f"🔄 식약처 메인 목록 호출 시도 중 ({attempt}/3)...")
            driver.get(search_url)
            time.sleep(8) 
            tbody = BeautifulSoup(driver.page_source, "html.parser").find("tbody")
            if tbody:
                rows = tbody.find_all("tr")
                if rows:
                    break
        except Exception as e:
            print(f"⚠️ {attempt}회차 메인 목록 호출 실패: {e}")
            time.sleep(5)
            
    if not rows:
        print("❌ 식약처 메인 서버 다운 또는 응답 없음으로 수집을 중단합니다.")
        driver.quit()
        raise RuntimeError("식약처 사이트 연결 불가") # 깃허브 액션에서 비정상 종료 코드로 인식하도록 처리

    existing_seqs = []
    try:
        records = worksheet.get_all_records()
        existing_seqs = [str(r.get('품목기준코드', '')) for r in records]
    except Exception as e:
        # 기존 목록을 모르는 채로 진행하면 전부 신규로 보고 중복 저장하므로 중단
        driver.quit()
        raise RuntimeError(f"구글 시트 로드 실패: {e}")

    count = 0
    mfds = MfdsClient(mfds_api_key)

    for row in rows:
        cols = row.find_all("td")
        if len(cols) < 6: continue
        
        cancel_date = safe_clean(cols[4])
        if cancel_date and re.search(r'\d', cancel_date): 
            continue

        try:
            item_seq = re.search(r"(\d{9})", str(cols[1].find("a"))).group(1)
            if item_seq in existing_seqs: continue
            
            product_name = safe_clean(cols[1])
            
            mfg, rv_type, detail_ingr = get_detail_info(item_seq)
            
            # 주성분 우선순위: 상세페이지 → 식약처 API → 제품명 괄호
            clean_ingr = (
                detail_ingr
                or (mfds.fetch(item_seq) or {}).get("ingredient")
                or extract_from_name(product_name)
                or "-"
            )
            
            new_row = [
                item_seq, product_name, clean_ingr, safe_clean(cols[2]), 
                safe_clean(cols[3]), safe_clean(cols[5]), mfg, rv_type, 
                f'=HYPERLINK("https://nedrug.mfds.go.kr/pbp/CCBBB01/getItemDetail?itemSeq={item_seq}", "클릭")',
                "", 
                today.strftime("%Y-%m-%d %H:%M:%S") 
            ]
            
            worksheet.append_row(new_row, value_input_option='USER_ENTERED')
            existing_seqs.append(item_seq)
            count += 1
            print(f"   ✅ 수집됨: {product_name}")
            time.sleep(1.0) # 네트워크 부하 방지용 지연시간 추가
        except Exception as item_err:
            print(f"   ⏩ 특정 품목 처리 중 에러 발생(스킵): {item_err}")
            continue

    print(f"🏁 신규 {count}건 업데이트 시도 완료!")
    backfill_ingredients(records)
    driver.quit()

if __name__ == "__main__":
    run_scraper()
