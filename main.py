import os
import sys
import re
import time
import json
import imaplib
import smtplib
import email
import zipfile
import requests
import subprocess
from email.mime.text import MIMEText
from email.header import Header
from datetime import datetime, timezone, timedelta
from pathlib import Path
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

GMAIL_USER = os.environ.get('GMAIL_USER')
GMAIL_PASS = os.environ.get('GMAIL_PASS')
SAFIE_ID = os.environ.get('SAFIE_ID')
SAFIE_PW = os.environ.get('SAFIE_PW')
CHAT_WEBHOOK_URL = os.environ.get('CHAT_WEBHOOK_URL')

# メール通知用
SENDER_EMAIL = os.environ.get('SENDER_EMAIL')
NOTIFY_TO_EMAIL = os.environ.get('NOTIFY_TO_EMAIL')

DRIVE_TARGET_PATH = Path("/home/runner/upload_staging")
ROOT_FOLDER_ID = "17lDpuOIqM7iLQPLm_1EVOHqBxEQ7195K"
CACHE_FILE = Path("/home/runner/result_cache.json")

# ログを即座に画面へ出力させる（遅延防止）
sys.stdout.reconfigure(line_buffering=True)

# ==============================================================================
# Google Chatへリプライ（返信）を送る関数
# ==============================================================================
def send_google_chat_reply(text, case_no):
    if not CHAT_WEBHOOK_URL:
        print("⚠️ CHAT_WEBHOOK_URL が設定されていないため、通知をスキップします。")
        return
        
    url = CHAT_WEBHOOK_URL + "&messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
    payload = {
        "text": text,
        "thread": {
            "threadKey": f"yoom_case_{case_no}"
        }
    }
    try:
        res = requests.post(url, json=payload, timeout=10)
        if res.status_code == 200:
            print(f"💬 案件No.{case_no} のメッセージへ正常にリプライを送信しました。")
        else:
            print(f"❌ Google Chat通知エラー ({res.status_code}): {res.text}")
    except Exception as e:
        print(f"❌ Google Chat通信エラー: {e}")

# ==============================================================================
# 完了報告メールを送信する関数（テスト時は NOTIFY_TO_EMAIL 優先）
# ==============================================================================
def send_completion_email(to_email, subject, body_text):
    # テスト用アドレスが指定されていればそちらを優先、未設定なら依頼者アドレスへ送信
    target_email = NOTIFY_TO_EMAIL.strip() if NOTIFY_TO_EMAIL else to_email
    # 差出人表示は予備メールを優先（未設定なら親アカウント）
    from_display = SENDER_EMAIL.strip() if SENDER_EMAIL else GMAIL_USER

    if not target_email:
        print("⚠️ 送信先メールアドレスが取得できないため、メール通知をスキップします。")
        return
    if not GMAIL_USER or not GMAIL_PASS:
        print("⚠️ GMAIL_USER / GMAIL_PASS が設定されていないため、メール通知をスキップします。")
        return

    msg = MIMEText(body_text, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = from_display
    msg["To"] = target_email

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(GMAIL_USER, GMAIL_PASS)
            smtp.send_message(msg)
        print(f"📧 完了報告メールを送信しました: {from_display} -> {target_email}")
    except Exception as e:
        print(f"❌ メール送信エラー ({target_email}): {e}")

# ==============================================================================
# アップロード完了済みのGoogleドライブから固有URLを取得する関数
# ==============================================================================
def get_uploaded_drive_folder_url(parent_folder_name):
    try:
        print(f"🔎 アップロード完了済みの店舗フォルダIDを検索中... (`{parent_folder_name}`)")
        
        dirid_res = subprocess.run(
            ["rclone", "backend", "dirid", "drive:", parent_folder_name],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30
        )
        f_id = dirid_res.stdout.strip()
        if f_id and not dirid_res.stderr and "error" not in f_id.lower():
            print(f"🎯 固有IDの取得に成功しました: {f_id}")
            return f"https://drive.google.com/drive/folders/{f_id}"

        result = subprocess.run(
            ["rclone", "lsjson", "drive:", "--dirs-only", "--max-depth", "1", "--no-modtime", "--no-mimetype"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=90
        )
        
        if result.stdout:
            folders = json.loads(result.stdout)
            for item in folders:
                path_name = item.get("Path", "").strip()
                item_name = item.get("Name", "").strip()
                target_name = parent_folder_name.strip()
                
                if path_name == target_name or item_name == target_name:
                    folder_id = item.get("ID")
                    if folder_id:
                        print(f"🎯 lsjson経由で固有IDを取得しました: {folder_id}")
                        return f"https://drive.google.com/drive/folders/{folder_id}"

    except Exception as e:
        print(f"⚠️ URL取得中にエラーが発生しました: {e}")
    
    print("⚠️ フォルダIDが検出されなかったため、ルートフォルダのURLを使用します。")
    return f"https://drive.google.com/drive/folders/{ROOT_FOLDER_ID}"

# ==============================================================================
# Gmail解析（Python側でのTO判定・複数URL・データ名・期間・依頼者抽出対応）
# ==============================================================================
def fetch_all_download_urls():
    email_tasks = []
    mail = None
    
    for attempt in range(1, 4):
        try:
            print(f"🔓 Gmailサーバーへ接続中... (試行 {attempt}/3)")
            import socket
            socket.setdefaulttimeout(30)
            
            mail = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
            mail.login(GMAIL_USER, GMAIL_PASS)
            mail.select("inbox")
            
            status, messages = mail.search(None, '(UNSEEN FROM "noreply@safie.jp")')
            
            if not messages[0]:
                print("📭 新しい未読通知メールはありませんでした。")
                try: mail.logout()
                except: pass
                return []
                
            mail_ids = messages[0].split()
            print(f"📩 未読メールを {len(mail_ids)} 通検知しました。解析中...")
            
            for m_id in mail_ids:
                status, data = mail.fetch(m_id, "(RFC822)")
                raw_email = data[0][1]
                msg = email.message_from_bytes(raw_email)
                
                to_header = msg.get("To", "")
                if GMAIL_USER and GMAIL_USER.lower() not in to_header.lower():
                    print(f"⏭️ 宛先が一致しないためスキップしました ({to_header})")
                    continue
                
                body = ""
                if msg.is_multipart():
                    for part in msg.walk():
                        if part.get_content_type() in ["text/html", "text/plain"]:
                            payload = part.get_payload(decode=True).decode("utf-8", errors="ignore")
                            body += "\n" + payload
                else:
                    body = msg.get_payload(decode=True).decode("utf-8", errors="ignore")
                
                clean_body = body.replace("&amp;", "&")
                
                # 1. mediaid= を含むダウンロードURLをすべて抽出（重複除外・順序保持）
                found_urls = re.findall(r'https://next-cloudview\.safie\.link/download/media\?mediaid=[^\s"\'><]+', clean_body)
                unique_urls = list(dict.fromkeys(found_urls))
                
                # 2. メール本文から「データ名 :」を抽出
                data_name_match = re.search(r'データ名\s*[:：]\s*([^\r\n<]+)', clean_body)
                data_name = data_name_match.group(1).strip() if data_name_match else ""
                
                # 3. メール本文から「リクエスト期間 :」を抽出
                period_str = ""
                period_match = re.search(
                    r'リクエスト期間\s*[:：]\s*(\d{4})年\s*(\d{2})月\s*(\d{2})日\s*(\d{2})時\s*(\d{2})分[^～~]*[～~]\s*(\d{4})年\s*(\d{2})月\s*(\d{2})日\s*(\d{2})時\s*(\d{2})分',
                    clean_body
                )
                if period_match:
                    y1, m1, d1, h1, min1, y2, m2, d2, h2, min2 = period_match.groups()
                    period_str = f"{y1}-{m1}-{d1} {h1}:{min1}〜{y2}-{m2}-{d2} {h2}:{min2}"
                
                # 4. メール冒頭の「（t_noda@dd-grp.com）様」から依頼者アドレスを抽出
                requester_match = re.search(r'[（(]([^（）()\s]+@[^（）()\s]+)[）)]\s*様', clean_body)
                requester_email = requester_match.group(1).strip() if requester_match else ""
                
                if unique_urls:
                    print(f"🔗 メールID {m_id.decode()} から {len(unique_urls)} 件のDLリンクを検出しました。")
                    email_tasks.append({
                        "urls": unique_urls,
                        "id": m_id,
                        "data_name": data_name,
                        "period_str": period_str,
                        "requester_email": requester_email
                    })
                    
            try: mail.logout()
            except: pass
            return email_tasks

        except Exception as e:
            print(f"⚠️ Gmail接続エラー ({e})。再接続します...")
            if mail:
                try: mail.logout()
                except: pass
            time.sleep(3)
            
    return []

# ==============================================================================
# メール既読化関数
# ==============================================================================
def mark_email_as_read(email_id):
    try:
        m = imaplib.IMAP4_SSL("imap.gmail.com", timeout=15)
        m.login(GMAIL_USER, GMAIL_PASS)
        m.select("inbox")
        m.store(email_id, '+FLAGS', '\\Seen')
        m.logout()
        return True
    except Exception as e:
        print(f"⚠️ 既読スキップ: {e}")
        return False

# ==============================================================================
# Safieログイン ＆ ダウンロード
# ==============================================================================
def login_and_download(download_url):
    download_dir = Path("./downloads")
    if download_dir.exists():
        for f in download_dir.glob("*"): 
            try: f.unlink()
            except: pass
    download_dir.mkdir(exist_ok=True)

    options = Options()
    options.add_argument('--headless')
    options.add_argument('--no-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    options.add_argument('--window-size=1920,1080')
    options.add_argument('--disable-gpu')
    
    prefs = {"download.default_directory": str(download_dir.resolve()), "download.prompt_for_download": False}
    options.add_experimental_option("prefs", prefs)
    
    driver = webdriver.Chrome(options=options)
    driver.set_page_load_timeout(15)
    is_success = False
    
    try:
        print(f"🔗 Safieアクセス中: {download_url}")
        driver.get(download_url)
        wait = WebDriverWait(driver, 10)
        
        id_xpath = "//sf-login-page//sf-login//form/div[2]/div[2]//input"
        pw_xpath = "//sf-login-page//sf-login//form/div[2]/div[4]//input"
        
        wait.until(EC.element_to_be_clickable((By.XPATH, id_xpath))).send_keys(SAFIE_ID)
        driver.find_element(By.XPATH, pw_xpath).send_keys(SAFIE_PW)
        
        login_btn = "//sf-login-page//sf-login//form/div[2]/div[6]//sf-button-v1/div"
        driver.execute_script("arguments[0].click();", wait.until(EC.element_to_be_clickable((By.XPATH, login_btn))))
        
        timeout = 0
        while timeout < 600:
            crdownloads = list(download_dir.glob("*.crdownload"))
            zip_files = list(download_dir.glob("*.zip"))
            
            if crdownloads and timeout % 10 == 0:
                print(f"⏳ 大容量ファイルをダウンロード中... ({timeout}秒経過)")
                
            if not crdownloads and zip_files:
                is_success = True
                print(f"✅ ZIPダウンロードが100%完了しました（所要時間: {timeout}秒）")
                break
            time.sleep(3)
            timeout += 3
    except Exception as e:
        print(f"❌ ブラウザエラー: {e}")
    finally:
        try: driver.quit()
        except: pass
    return is_success

# ==============================================================================
# ローカル解凍 ＆ フォルダ展開（容量自動削減ロジック付き）
# ==============================================================================
def save_to_dest_folder(mail_data_name="", mail_period_str=""):
    download_dir = Path("./downloads")
    zip_files = list(download_dir.glob("*.zip"))
    if not zip_files: 
        print("❌ ZIPが見つかりません")
        return False
        
    target_zip = zip_files[0]
    zip_name = target_zip.stem
    
    case_no = "unknown"
    parent_folder_name = ""
    date_folder_name = "unknown_date"
    time_str = ""
    
    # 1. ZIPファイル名から日付（YYYY-MM-DD）を取得
    date_match = re.search(r'(\d{4}-\d{2}-\d{2})', zip_name)
    if date_match:
        date_folder_name = date_match.group(1)

    # 2. メール本文の「データ名」があれば案件No・店舗フォルダ名に優先使用
    if mail_data_name:
        cleaned_data_name = re.sub(r'_\d{4}-\d{2}-\d{2}$', '', mail_data_name).strip()
        parent_folder_name = cleaned_data_name
        c_match = re.match(r'^(\d+)', cleaned_data_name)
        if c_match:
            case_no = c_match.group(1)
    else:
        match = re.match(r'^(\d+)_(.+)_(\d{4}-\d{2}-\d{2})', zip_name)
        if match:
            case_no = match.group(1)
            shop_name = match.group(2)
            date_folder_name = match.group(3)
            parent_folder_name = f"{case_no}_{shop_name}"
        else:
            case_match = re.match(r'^(\d+)', zip_name)
            if case_match:
                case_no = case_match.group(1)
            parent_folder_name = zip_name.replace(f"_{date_folder_name}", "") if date_match else zip_name

    print(f"📦 ZIPファイルの解凍を開始します: {target_zip.name}")
    extracted_count = 0

    try:
        with zipfile.ZipFile(target_zip, 'r') as zip_ref:
            infolist = zip_ref.infolist()
            total_files = len(infolist)
            
            for file_info in infolist:
                filename = os.path.basename(file_info.filename)
                if not filename or filename.startswith('.') or '__MACOSX' in file_info.filename:
                    continue
                    
                if not time_str and filename.endswith('.mp4'):
                    time_match = re.search(r'\d{4}-\d{2}-\d{2}[_T](\d{2})-(\d{2})', filename)
                    if time_match:
                        time_str = f" {time_match.group(1)}:{time_match.group(2)}〜"
                    
                output_folder = DRIVE_TARGET_PATH / parent_folder_name / date_folder_name
                output_folder.mkdir(parents=True, exist_ok=True)
                
                final_path = output_folder / filename
                file_data = zip_ref.read(file_info.filename)
                with open(final_path, 'wb') as f:
                    f.write(file_data)
                    
                extracted_count += 1
                if extracted_count % 5 == 0 or extracted_count == total_files:
                    print(f"🚀 解凍進捗: [{extracted_count}/{total_files}] {final_path.name}")
                    
    except Exception as extract_err:
        print(f"❌ 解凍処理中にエラーが発生しました: {extract_err}")
        return False
    finally:
        try:
            target_zip.unlink()
            print(f"🧹 ディスク容量確保のため、解凍済みのZIP（{target_zip.name}）を削除しました。")
        except Exception as del_err:
            print(f"⚠️ ZIP削除スキップ: {del_err}")

    display_date = mail_period_str if mail_period_str else f"{date_folder_name}{time_str}"
    return {"case_no": case_no, "parent": parent_folder_name, "date": display_date}

# ==============================================================================
# メイン処理
# ==============================================================================
if __name__ == "__main__":
    # テスト用：メール送信のみを実行するモード
    if len(sys.argv) > 1 and sys.argv[1] == "--test-email":
        print("🧪 メール送信テストを開始します...")
        jst = timezone(timedelta(hours=9))
        now_jst = datetime.now(jst).strftime("%Y-%m-%d %H:%M")

        test_subject = "【テスト送信】自動保存完了通知メールの確認"
        test_body = (
            f"これはメール送信機能のテスト通知です。\n"
            f"内容をご確認ください。\n\n"
            f"■ 対象店舗: テスト店舗（ダミー）\n"
            f"■ 対象日時: 2026-12-23 10:00〜12:00\n"
            f"■ 共有URL: https://drive.google.com/drive/folders/{ROOT_FOLDER_ID}\n"
            f"■ 完了時刻: {now_jst}\n\n"
            f"お問い合わせ先: 情報システム部まで\n"
        )
        send_completion_email(
            to_email="",
            subject=test_subject,
            body_text=test_body
        )
        sys.exit(0)
        
    # ステップ3用：ドライブ同期完了後のチャット通知・メール通知送信モード
    if len(sys.argv) > 1 and sys.argv[1] == "--notify-only":
        if CACHE_FILE.exists():
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                processed_cases = json.load(f)
                
            jst = timezone(timedelta(hours=9))
            now_jst = datetime.now(jst).strftime("%Y-%m-%d %H:%M")
            
            print("\n📢 アップロード完了後のGoogleドライブから個別URLを取得して通知を送信中...")
            for case_no, res_item in processed_cases.items():
                folder_url = get_uploaded_drive_folder_url(res_item["parent"])
                dates_display = " / ".join(res_item["dates"])
                
                # Google Chat 通知
                reply_text = (
                    f"└ ✅ *自動保存完了*\n"
                    f"📂 ドライブへの同期アップロードが正常に完了しました。\n"
                    f"🏢 対象店舗: `{res_item['parent']}`\n"
                    f"📅 対象日時: `{dates_display}`\n"
                    f"🔗 <{folder_url}|【共有URL】この案件の固定フォルダはこちら>\n"
                    f"⏳ 完了時刻: {now_jst}"
                )
                send_google_chat_reply(reply_text, case_no)

                # 完了報告メール通知
                email_subject = f"【自動保存完了】カメラ映像（{res_item['parent']}）"
                email_body = (
                    f"カメラ映像のGoogleドライブへの自動保存が完了しました。\n"
                    f"内容をご確認ください。\n\n"
                    f"■ 対象店舗: {res_item['parent']}\n"
                    f"■ 対象日時: {dates_display}\n"
                    f"■ 共有URL: {folder_url}\n"
                    f"■ 完了時刻: {now_jst}\n\n"
                    f"お問い合わせ先: 情報システム部まで\n"
                )
                send_completion_email(
                    to_email=res_item.get("requester_email", ""),
                    subject=email_subject,
                    body_text=email_body
                )
        else:
            print("📭 通知対象の情報が存在しませんでした。")
        sys.exit(0)

    # ステップ1用：ダウンロード ＆ ローカル展開モード
    DRIVE_TARGET_PATH.mkdir(parents=True, exist_ok=True)

    print("🔍 Gmailスキャン開始...")
    email_tasks = fetch_all_download_urls()
    
    if email_tasks:
        print(f"🎯 対象メール件数: {len(email_tasks)} 通")
        result_info_list = []
        
        for idx, task in enumerate(email_tasks, 1):
            urls = task["urls"]
            data_name = task["data_name"]
            period_str = task["period_str"]
            requester_email = task["requester_email"]
            print(f"\n=== ［{idx} / {len(email_tasks)} 通目］（URL数: {len(urls)} 件） ===")
            all_urls_succeeded = True
            
            for u_idx, url in enumerate(urls, 1):
                print(f"--- ［ファイル {u_idx} / {len(urls)}］ ---")
                if login_and_download(url):
                    info = save_to_dest_folder(mail_data_name=data_name, mail_period_str=period_str)
                    if info:
                        info["requester_email"] = requester_email
                        result_info_list.append(info)
                    else:
                        all_urls_succeeded = False
                else:
                    all_urls_succeeded = False
                time.sleep(1)
            
            if all_urls_succeeded:
                mark_email_as_read(task["id"])
            else:
                print(f"⚠️ メールID {task['id'].decode()} の一部URLでエラーが発生したため未読のまま残します。")
            
        print("\n✨ 動画のローカル展開完了")
        
        processed_cases = {}
        for item in result_info_list:
            c_no = item["case_no"]
            if c_no not in processed_cases:
                processed_cases[c_no] = {
                    "case_no": c_no,
                    "parent": item["parent"],
                    "dates": [item["date"]],
                    "requester_email": item.get("requester_email", "")
                }
            else:
                if item["date"] not in processed_cases[c_no]["dates"]:
                    processed_cases[c_no]["dates"].append(item["date"])
        
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(processed_cases, f, ensure_ascii=False, indent=2)
    else:
        print("📭 新着の対象メールはありませんでした。")
