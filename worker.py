import os
from datetime import datetime, timedelta

from google import genai

try:
    from dotenv import load_dotenv
    load_dotenv(override=True)
except ImportError:
    pass

from alert_service import DataStore, run_alerts_for_subscriptions
from news_engine import VN_TZ

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
LOOKBACK_HOURS = int(os.environ.get("LOOKBACK_HOURS", "24"))

store = DataStore.from_env()
ai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


def run_alert_subscriptions(now_vn: datetime):
    print("=== Kiểm tra Google Alert & gửi email thông báo ===")
    try:
        result = run_alerts_for_subscriptions(
            store=store,
            ai_client=ai_client,
            lookback_hours=LOOKBACK_HOURS,
            send_email=True,
        )
        print(
            f"[Alerts] Đã kiểm tra {result['checked_subscriptions']} Alert | "
            f"{result['new_articles']} bài mới | {result['emails_sent']} email đã gửi."
        )
        if result["email_errors"]:
            print("[Alerts Email Warning]", "; ".join(result["email_errors"]))
    except Exception as e:
        print(f"[Alerts Error] {e}")


def main():
    now_vn = datetime.now(VN_TZ)
    run_alert_subscriptions(now_vn)
    print("=== Hoàn tất quy trình quét & tóm tắt ===")


if __name__ == "__main__":
    main()
