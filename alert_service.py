import html
import json
import os
import re
import smtplib
import threading
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import urlparse

import requests
from supabase import Client, create_client

from news_engine import (
    VN_TZ,
    format_vn_time,
    normalize_nfc,
    parse_any_datetime,
    process_source_candidates,
    search_google_articles,
)

DEFAULT_SUPABASE_URL = "https://avkpkvuzqmanveffpnaz.supabase.co"
LOCAL_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_data.json")
MAX_ARTICLES_STORE = 100
PRUNE_NOTIFICATIONS_KEEP = 30
MAX_NOTIFICATIONS_HARD_CAP = 50
_db_lock = threading.Lock()


def is_valid_email(email: str | None) -> bool:
    if not email:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", email.strip()))


def is_email_configured() -> tuple[bool, str]:
    if os.environ.get("GAS_WEBHOOK_URL", "").strip():
        return True, "Google Apps Script (HTTPS)"
    if os.environ.get("RESEND_API_KEY", "").strip():
        return True, "Resend API"
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
    if smtp_user and smtp_pass:
        return True, f"SMTP ({os.environ.get('SMTP_HOST', 'smtp.gmail.com')})"
    return False, "Chưa cấu hình GAS_WEBHOOK_URL (hoặc SMTP/Resend)"


def _format_source_label(url: str) -> str:
    parsed = urlparse(url)
    path_tail = [seg for seg in parsed.path.split("/") if seg][-1:]
    return f"{parsed.netloc} ({path_tail[0]})" if path_tail else parsed.netloc


class DataStore:
    """Lớp lưu trữ dùng chung cho app.py & worker.py (Supabase chính, fallback local_data.json)."""

    def __init__(self, supabase_client: Client | None):
        self.supabase = supabase_client

    @classmethod
    def from_env(cls) -> "DataStore":
        url = os.environ.get("SUPABASE_URL", DEFAULT_SUPABASE_URL).strip()
        key = os.environ.get("SUPABASE_KEY", "").strip()
        client = create_client(url, key) if (url and key) else None
        return cls(client)

    @property
    def mode_name(self) -> str:
        return "Supabase" if self.supabase else "Local JSON"

    def _read_local(self) -> dict:
        if not os.path.exists(LOCAL_DB_PATH):
            return {
                "sources": [],
                "keywords": [],
                "articles": [],
                "alert_subscriptions": [],
                "alert_notifications": [],
            }
        try:
            with open(LOCAL_DB_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {
                "sources": data.get("sources", []),
                "keywords": data.get("keywords", []),
                "articles": data.get("articles", []),
                "alert_subscriptions": data.get("alert_subscriptions", []),
                "alert_notifications": data.get("alert_notifications", []),
            }
        except Exception:
            return {
                "sources": [],
                "keywords": [],
                "articles": [],
                "alert_subscriptions": [],
                "alert_notifications": [],
            }

    def _write_local(self, data: dict):
        tmp = f"{LOCAL_DB_PATH}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, LOCAL_DB_PATH)

    # ---------------- Sources / Keywords / Articles ----------------

    def get_sources(self) -> list[dict]:
        if self.supabase:
            return self.supabase.table("sources").select("*").order("id").execute().data
        with _db_lock:
            return self._read_local()["sources"]

    def get_keywords(self) -> list[dict]:
        if self.supabase:
            return self.supabase.table("keywords").select("*").order("id").execute().data
        with _db_lock:
            return self._read_local()["keywords"]

    def add_keywords(self, terms: list[str]) -> list[str]:
        """Thêm một hoặc nhiều từ khóa vào bảng keywords mà không ghi đè mất từ khóa cũ."""
        clean_terms = []
        for t in terms:
            c = normalize_nfc(t).strip()
            if c and c.lower() not in [x.lower() for x in clean_terms]:
                clean_terms.append(c)
        if not clean_terms:
            return []

        if self.supabase:
            existing = {r["term"].strip().lower() for r in self.get_keywords() if r.get("term")}
            for term in clean_terms:
                if term.lower() not in existing:
                    self.supabase.table("keywords").upsert({"term": term}, on_conflict="term").execute()
            return clean_terms

        with _db_lock:
            data = self._read_local()
            kws = data["keywords"]
            existing = {r["term"].strip().lower() for r in kws if r.get("term")}
            next_id = max((r.get("id", 0) for r in kws), default=0) + 1
            for term in clean_terms:
                if term.lower() not in existing:
                    kws.append({"id": next_id, "term": term})
                    existing.add(term.lower())
                    next_id += 1
            self._write_local(data)
            return clean_terms

    def sync_sources(self, urls: list[str]):
        if self.supabase:
            existing_sources = self.supabase.table("sources").select("id, rss_url").execute().data
            for row in existing_sources:
                if row["rss_url"] not in urls:
                    self.supabase.table("sources").delete().eq("id", row["id"]).execute()
            for u in urls:
                self.supabase.table("sources").upsert(
                    {"name": _format_source_label(u), "rss_url": u},
                    on_conflict="rss_url",
                ).execute()
            return
        with _db_lock:
            data = self._read_local()
            data["sources"] = [
                {"id": i + 1, "name": _format_source_label(u), "rss_url": u}
                for i, u in enumerate(urls)
            ]
            self._write_local(data)

    def sync_config(self, urls: list[str], kws: list[str]):
        if self.supabase:
            existing_sources = self.supabase.table("sources").select("id, rss_url").execute().data
            for row in existing_sources:
                if row["rss_url"] not in urls:
                    self.supabase.table("sources").delete().eq("id", row["id"]).execute()
            for u in urls:
                self.supabase.table("sources").upsert(
                    {"name": _format_source_label(u), "rss_url": u},
                    on_conflict="rss_url",
                ).execute()

            existing_kws = self.supabase.table("keywords").select("id, term").execute().data
            target_lower = {k.lower() for k in kws}
            for row in existing_kws:
                if row["term"].strip().lower() not in target_lower:
                    self.supabase.table("keywords").delete().eq("id", row["id"]).execute()
            for k in kws:
                self.supabase.table("keywords").upsert({"term": k}, on_conflict="term").execute()
            return

        with _db_lock:
            data = self._read_local()
            data["sources"] = [
                {"id": i + 1, "name": _format_source_label(u), "rss_url": u}
                for i, u in enumerate(urls)
            ]
            data["keywords"] = [{"id": i + 1, "term": k} for i, k in enumerate(kws)]
            self._write_local(data)

    def get_articles(self, limit: int = MAX_ARTICLES_STORE) -> list[dict]:
        if self.supabase:
            return (
                self.supabase.table("articles")
                .select("*")
                .order("id", desc=True)
                .limit(limit)
                .execute()
                .data
            )
        with _db_lock:
            arts = self._read_local()["articles"]
            arts.sort(key=lambda a: a.get("id", 0), reverse=True)
            return arts[:limit]

    def clear_articles(self):
        if self.supabase:
            self.supabase.table("articles").delete().neq("id", 0).execute()
            return
        with _db_lock:
            data = self._read_local()
            data["articles"] = []
            self._write_local(data)

    def upsert_article(self, article_row: dict):
        if self.supabase:
            self.supabase.table("articles").upsert(article_row, on_conflict="link").execute()
            self._prune_supabase_table("articles", order_col="id", keep_count=MAX_ARTICLES_STORE)
            return
        with _db_lock:
            data = self._read_local()
            articles = data["articles"]
            idx = next((i for i, a in enumerate(articles) if a.get("link") == article_row["link"]), None)
            if idx is not None:
                article_row["id"] = articles[idx].get("id", idx + 1)
                articles[idx] = article_row
            else:
                next_id = max((a.get("id", 0) for a in articles), default=0) + 1
                article_row["id"] = next_id
                articles.append(article_row)
            if len(articles) > MAX_ARTICLES_STORE:
                articles.sort(key=lambda a: a.get("id", 0), reverse=True)
                data["articles"] = articles[:MAX_ARTICLES_STORE]
            self._write_local(data)

    def _prune_supabase_table(self, table_name: str, order_col: str, keep_count: int):
        if not self.supabase:
            return
        try:
            rows = (
                self.supabase.table(table_name)
                .select("id")
                .order(order_col, desc=True)
                .order("id", desc=True)
                .execute()
                .data
            )
            if len(rows) > keep_count:
                old_ids = [r["id"] for r in rows[keep_count:] if r.get("id") is not None]
                if old_ids:
                    self.supabase.table(table_name).delete().in_("id", old_ids).execute()
        except Exception:
            pass

    # ---------------- Alert Subscriptions & Notifications ----------------

    def get_alert_subscriptions(self, active_only: bool = False) -> list[dict]:
        if self.supabase:
            q = self.supabase.table("alert_subscriptions").select("*").order("id", desc=True)
            if active_only:
                q = q.eq("is_active", True)
            return q.execute().data
        with _db_lock:
            subs = self._read_local()["alert_subscriptions"]
            if active_only:
                subs = [s for s in subs if s.get("is_active", True)]
            return sorted(subs, key=lambda s: s.get("id", 0), reverse=True)

    def upsert_alert_subscription(
        self,
        email: str,
        keywords: str,
        match_all: bool = False,
        max_results: int = 10,
    ) -> dict:
        clean_email = email.strip().lower()
        clean_kws = ", ".join(
            [k.strip() for k in re.split(r"[,\r\n]+", normalize_nfc(keywords)) if k.strip()]
        )
        now_iso = datetime.now(VN_TZ).isoformat()

        # Đồng thời lưu từng từ khóa vào bảng keywords của DB
        self.add_keywords([k.strip() for k in clean_kws.split(",") if k.strip()])

        if self.supabase:
            res = (
                self.supabase.table("alert_subscriptions")
                .upsert(
                    {
                        "email": clean_email,
                        "keywords": clean_kws,
                        "match_all": bool(match_all),
                        "max_results": max(1, min(50, int(max_results))),
                        "is_active": True,
                    },
                    on_conflict="email,keywords",
                )
                .execute()
            )
            if res.data:
                return res.data[0]
            rows = (
                self.supabase.table("alert_subscriptions")
                .select("*")
                .eq("email", clean_email)
                .eq("keywords", clean_kws)
                .limit(1)
                .execute()
                .data
            )
            return rows[0] if rows else {}

        with _db_lock:
            data = self._read_local()
            subs = data["alert_subscriptions"]
            existing = next(
                (s for s in subs if s.get("email") == clean_email and s.get("keywords", "").lower() == clean_kws.lower()),
                None,
            )
            if existing:
                existing["match_all"] = bool(match_all)
                existing["max_results"] = max(1, min(50, int(max_results)))
                existing["is_active"] = True
                row = existing
            else:
                next_id = max((s.get("id", 0) for s in subs), default=0) + 1
                row = {
                    "id": next_id,
                    "email": clean_email,
                    "keywords": clean_kws,
                    "match_all": bool(match_all),
                    "max_results": max(1, min(50, int(max_results))),
                    "is_active": True,
                    "last_checked_at": None,
                    "created_at": now_iso,
                }
                subs.append(row)
            self._write_local(data)
            return row

    def update_subscription_status(self, sub_id: int, is_active: bool | None = None, last_checked_at: str | None = None):
        patch = {}
        if is_active is not None:
            patch["is_active"] = bool(is_active)
        if last_checked_at is not None:
            patch["last_checked_at"] = last_checked_at
        if not patch:
            return
        if self.supabase:
            self.supabase.table("alert_subscriptions").update(patch).eq("id", sub_id).execute()
            return
        with _db_lock:
            data = self._read_local()
            for s in data["alert_subscriptions"]:
                if s.get("id") == sub_id:
                    s.update(patch)
                    break
            self._write_local(data)

    def delete_alert_subscription(self, sub_id: int):
        if self.supabase:
            self.supabase.table("alert_subscriptions").delete().eq("id", sub_id).execute()
            return
        with _db_lock:
            data = self._read_local()
            data["alert_subscriptions"] = [s for s in data["alert_subscriptions"] if s.get("id") != sub_id]
            data["alert_notifications"] = [n for n in data["alert_notifications"] if n.get("subscription_id") != sub_id]
            self._write_local(data)

    def get_sent_links_for_subscription(self, sub_id: int) -> set[str]:
        if self.supabase:
            rows = (
                self.supabase.table("alert_notifications")
                .select("link")
                .eq("subscription_id", sub_id)
                .execute()
                .data
            )
            return {r["link"] for r in rows if r.get("link")}
        with _db_lock:
            return {
                n["link"]
                for n in self._read_local()["alert_notifications"]
                if n.get("subscription_id") == sub_id and n.get("link")
            }

    def record_alert_notifications(self, rows: list[dict]):
        if not rows:
            return
        if self.supabase:
            for r in rows:
                self.supabase.table("alert_notifications").upsert(
                    r, on_conflict="subscription_id,link"
                ).execute()
            # Nếu vượt quá 30 bài thông báo (tối đa lưu 50 bài), tự động xóa các bài cũ nhất
            self._prune_supabase_table(
                "alert_notifications",
                order_col="created_at",
                keep_count=PRUNE_NOTIFICATIONS_KEEP,
            )
            return
        with _db_lock:
            data = self._read_local()
            notifs = data["alert_notifications"]
            next_id = max((n.get("id", 0) for n in notifs), default=0) + 1
            for r in rows:
                exists = any(
                    n.get("subscription_id") == r.get("subscription_id") and n.get("link") == r.get("link")
                    for n in notifs
                )
                if not exists:
                    new_row = dict(r)
                    new_row["id"] = next_id
                    next_id += 1
                    notifs.append(new_row)
            if len(notifs) > PRUNE_NOTIFICATIONS_KEEP:
                notifs.sort(key=lambda n: (n.get("created_at") or "", n.get("id", 0)), reverse=True)
                data["alert_notifications"] = notifs[:PRUNE_NOTIFICATIONS_KEEP]
            self._write_local(data)

    def get_alert_notifications(self, limit: int = MAX_NOTIFICATIONS_HARD_CAP) -> list[dict]:
        if self.supabase:
            return (
                self.supabase.table("alert_notifications")
                .select("*")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
                .data
            )
        with _db_lock:
            notifs = self._read_local()["alert_notifications"]
            notifs_sorted = sorted(notifs, key=lambda n: n.get("created_at") or "", reverse=True)
            return notifs_sorted[:limit]

    def mark_notifications_read(self, notif_id: int | None = None):
        if self.supabase:
            if notif_id is not None:
                self.supabase.table("alert_notifications").update({"is_read": True}).eq("id", notif_id).execute()
            else:
                self.supabase.table("alert_notifications").update({"is_read": True}).eq("is_read", False).execute()
            return
        with _db_lock:
            data = self._read_local()
            for n in data["alert_notifications"]:
                if notif_id is None or n.get("id") == notif_id:
                    n["is_read"] = True
            self._write_local(data)


# ---------------------------------------------------------------------------
# Email Builder & Sender (SMTP / Resend API)
# ---------------------------------------------------------------------------

def build_alert_email_content(
    keyword_query: str,
    articles: list[dict],
) -> tuple[str, str, str]:
    subject = f"[News Alert] {len(articles)} bài viết mới về: {keyword_query}"
    if len(subject) > 120:
        subject = f"[News Alert] {len(articles)} bài viết mới"

    plain_lines = [
        f"Google Alert - Cập nhật bài viết mới cho từ khóa: {keyword_query}",
        f"Tìm thấy {len(articles)} bài viết mới phù hợp:",
        "",
    ]
    html_cards = []

    for art in articles:
        title = art.get("title") or art.get("link") or "Không có tiêu đề"
        link = art.get("link") or "#"
        source = art.get("source_name") or "Web"
        pub_str = format_vn_time(art.get("published_at"))
        summary = art.get("summary") or ""
        matched_kws = art.get("matched_keywords") or keyword_query

        plain_lines.extend([
            f"* {title}",
            f"  Nguồn: {source} | Đăng lúc: {pub_str} | Từ khóa: {matched_kws}",
            f"  {summary}",
            f"  Link: {link}",
            "",
        ])

        esc_summary = re.sub(
            r"^- ([^:\n]+:) (.*)$",
            lambda match: f"- <strong>{match[1]}</strong> " + (
                f"<em>{match[2]}</em>" if match[2] == "Chưa có thông tin" else match[2]
            ),
            html.escape(summary),
            flags=re.MULTILINE,
        ).replace("\n", "<br/>")
        html_cards.append(
            f"""
            <div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:16px;margin-bottom:14px;">
              <div style="font-size:12px;color:#64748b;margin-bottom:6px;">
                <strong style="color:#1d4ed8;">{html.escape(source)}</strong> &bull; {html.escape(pub_str)}
              </div>
              <div style="font-size:16px;font-weight:700;margin-bottom:8px;">
                <a href="{html.escape(link)}" style="color:#0f172a;text-decoration:none;">{html.escape(title)}</a>
              </div>
              <div style="font-size:12px;color:#92400e;background:#fef3c7;display:inline-block;padding:2px 8px;border-radius:999px;margin-bottom:10px;">
                Từ khóa khớp: {html.escape(matched_kws)}
              </div>
              <div style="font-size:13px;color:#334155;line-height:1.55;background:#f8fafc;padding:12px;border-radius:8px;margin-bottom:10px;">
                {esc_summary}
              </div>
              <a href="{html.escape(link)}" style="display:inline-block;font-size:13px;font-weight:600;color:#2563eb;text-decoration:none;">
                Đọc bài viết gốc &rarr;
              </a>
            </div>
            """
        )

    html_body = f"""
    <html>
      <body style="font-family:Arial,Helvetica,sans-serif;background:#f1f5f9;padding:20px;margin:0;">
        <div style="max-width:680px;margin:0 auto;">
          <div style="background:#1e293b;color:#ffffff;padding:18px 20px;border-radius:12px;margin-bottom:16px;">
            <div style="font-size:18px;font-weight:700;">🔔 Thông báo Tin tức Tự động (News Alert)</div>
            <div style="font-size:13px;color:#cbd5e1;margin-top:4px;">
              Từ khóa theo dõi: <strong>{html.escape(keyword_query)}</strong> &bull; {len(articles)} bài viết mới
            </div>
          </div>
          {''.join(html_cards)}
          <div style="font-size:11px;color:#64748b;text-align:center;margin-top:16px;">
            Email được gửi tự động từ hệ thống Daily News Bot.
          </div>
        </div>
      </body>
    </html>
    """
    return subject, "\n".join(plain_lines), html_body


def send_alert_email(to_email: str, keyword_query: str, articles: list[dict]) -> tuple[bool, str | None]:
    if not articles:
        return True, None
    if not is_valid_email(to_email):
        return False, f"Email '{to_email}' không hợp lệ."

    subject, plain_body, html_body = build_alert_email_content(keyword_query, articles)

    # 1. Ưu tiên Google Apps Script Web App (HTTPS 443 - miễn phí, không cần domain, không bị Render chặn SMTP)
    gas_url = os.environ.get("GAS_WEBHOOK_URL", "").strip()
    if gas_url:
        gas_secret = os.environ.get("GAS_WEBHOOK_SECRET", "").strip()
        try:
            resp = requests.post(
                gas_url,
                json={
                    "secret": gas_secret,
                    "to": to_email.strip(),
                    "subject": subject,
                    "html": html_body,
                    "text": plain_body,
                },
                timeout=20,
                allow_redirects=True,
            )
            if not (200 <= resp.status_code < 300):
                if resp.status_code == 403:
                    return False, (
                        "Google Apps Script HTTP 403: Kiểm tra GAS_WEBHOOK_URL kết thúc bằng '/exec' "
                        "và quyền Web App 'Who has access' là 'Anyone' (Bất kỳ ai) ở phiên bản Deploy mới nhất."
                    )
                return False, f"Google Apps Script HTTP {resp.status_code}"
            try:
                res_json = resp.json()
            except ValueError:
                return False, (
                    "Google Apps Script không trả về JSON. Hãy kiểm tra quyền truy cập Web App là 'Anyone' (Bất kỳ ai)."
                )
            if res_json.get("ok") is True:
                return True, None
            return False, f"Google Apps Script từ chối: {res_json.get('error', 'Unknown error')}"
        except Exception as e:
            return False, f"Lỗi gọi Google Apps Script: {e}"

    # 2. Resend API nếu có RESEND_API_KEY
    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    if resend_key:
        sender = os.environ.get("RESEND_FROM", "Daily News Alert <onboarding@resend.dev>").strip()
        try:
            resp = requests.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": sender,
                    "to": [to_email],
                    "subject": subject,
                    "html": html_body,
                    "text": plain_body,
                },
                timeout=15,
            )
            if 200 <= resp.status_code < 300:
                return True, None
            return False, f"Resend HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            return False, f"Lỗi gửi Resend: {e}"

    # 3. SMTP (chạy tốt ở local / GitHub Actions; lưu ý Render Free chặn cổng 25/465/587)
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
    if not smtp_user or not smtp_pass:
        return False, "Chưa cấu hình GAS_WEBHOOK_URL, RESEND_API_KEY hoặc SMTP_USER/SMTP_PASSWORD"

    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_from = os.environ.get("SMTP_FROM", smtp_user).strip()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_from
    msg["To"] = to_email
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_from, [to_email], msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_from, [to_email], msg.as_string())
        return True, None
    except Exception as e:
        return False, f"Lỗi gửi SMTP: {e}"


# ---------------------------------------------------------------------------
# Alert Runner
# ---------------------------------------------------------------------------

def run_alerts_for_subscriptions(
    store: DataStore,
    ai_client,
    subscriptions: list[dict] | None = None,
    lookback_hours: int = 24,
    send_email: bool = True,
) -> dict:
    if subscriptions is None:
        subscriptions = store.get_alert_subscriptions(active_only=True)

    now_vn = datetime.now(VN_TZ)
    summary = {
        "checked_subscriptions": 0,
        "new_articles": 0,
        "emails_sent": 0,
        "email_errors": [],
        "details": [],
    }

    for sub in subscriptions:
        if not sub.get("is_active", True):
            continue
        sub_id = sub["id"]
        email = sub["email"]
        kw_raw = sub["keywords"]
        kws = [k.strip() for k in re.split(r"[,\r\n]+", kw_raw) if k.strip()]
        if not kws:
            continue

        summary["checked_subscriptions"] += 1
        last_checked = parse_any_datetime(sub.get("last_checked_at"))
        if last_checked:
            start_dt = max(now_vn - timedelta(days=2), last_checked - timedelta(minutes=30))
        else:
            # Lần đầu thêm từ khóa: lấy bài mới nhất trong lookback_hours (mặc định 24-48h)
            start_dt = now_vn - timedelta(hours=max(lookback_hours, 48))

        max_res = max(1, min(50, int(sub.get("max_results") or 10)))
        match_all = bool(sub.get("match_all", False))

        candidates = search_google_articles(
            keywords=kws,
            start_dt=start_dt,
            end_dt=now_vn,
            ai_client=ai_client,
            max_results=max_res,
            match_all=match_all,
        )

        sent_links = store.get_sent_links_for_subscription(sub_id)
        fresh_candidates = [c for c in candidates if c["link"] not in sent_links]

        matched_articles = []
        if fresh_candidates:
            res = process_source_candidates(
                candidates=fresh_candidates,
                keywords=kws,
                start_dt=start_dt,
                end_dt=now_vn,
                include_undated=False,
                ai_client=ai_client,
                max_workers=5,
                match_all=match_all,
                max_matched=max_res,
            )
            matched_articles = res["matched_articles"]
            # Bảo vệ thêm: nếu bài cũ hơn last_checked - 30 phút (trường hợp đã bị prune khỏi bảng thông báo) thì bỏ qua
            if last_checked:
                cutoff = last_checked - timedelta(minutes=30)
                matched_articles = [
                    a for a in matched_articles
                    if not a.get("published_at") or (parse_any_datetime(a["published_at"]) or now_vn) >= cutoff
                ]

        email_ok = False
        email_err = None
        if matched_articles and send_email:
            email_ok, email_err = send_alert_email(email, kw_raw, matched_articles)
            if email_ok:
                summary["emails_sent"] += 1
            elif email_err:
                summary["email_errors"].append(f"{email}: {email_err}")

        notif_rows = []
        for art in matched_articles:
            notif_rows.append({
                "subscription_id": sub_id,
                "email": email,
                "keyword_query": kw_raw,
                "source_name": art.get("source_name") or "Google Alert",
                "title": art["title"],
                "link": art["link"],
                "summary": art["summary"],
                "matched_keywords": art["matched_keywords"],
                "published_at": art["published_at"] or now_vn.isoformat(),
                "email_sent": email_ok,
                "email_error": email_err,
                "is_read": False,
                "created_at": now_vn.isoformat(),
            })

        if notif_rows:
            store.record_alert_notifications(notif_rows)
            summary["new_articles"] += len(notif_rows)

        store.update_subscription_status(sub_id, last_checked_at=now_vn.isoformat())
        summary["details"].append({
            "subscription_id": sub_id,
            "email": email,
            "keywords": kw_raw,
            "new_articles": len(matched_articles),
            "email_sent": email_ok,
            "email_error": email_err,
        })

    return summary
