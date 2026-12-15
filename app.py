import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from urllib.parse import urlparse

from datetime import datetime
from flask import Flask, jsonify, render_template, request
from google import genai

try:
    from dotenv import load_dotenv
    load_dotenv(override=True)
except ImportError:
    pass

from alert_service import (
    DataStore,
    is_email_configured,
    is_valid_email,
    run_alerts_for_subscriptions,
    send_alert_email,
)
from domain_finder import find_domain_contacts, normalize_domain
from news_engine import (
    VN_TZ,
    discover_articles,
    format_vn_time,
    normalize_nfc,
    parse_yyyy_mm_dd,
    process_source_candidates,
    search_google_articles,
)

app = Flask(__name__)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
ai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
store = DataStore.from_env()

PER_PAGE = 10
JOB_DIR = os.path.join(tempfile.gettempdir(), "daily_news_bot_jobs")
os.makedirs(JOB_DIR, exist_ok=True)


def _format_source_label(url: str) -> str:
    parsed = urlparse(url)
    path_tail = [seg for seg in parsed.path.split("/") if seg][-1:]
    return f"{parsed.netloc} ({path_tail[0]})" if path_tail else parsed.netloc


def _friendly_db_error(err: Exception) -> str:
    msg = str(err)
    lower = msg.lower()
    if "permission denied" in lower or "42501" in lower:
        return (
            "Supabase chưa cấp quyền (GRANT) cho role anon trên bảng Alert. "
            "Hãy chạy lệnh GRANT trong file supabase_schema.sql ở Supabase SQL Editor. "
            f"(Chi tiết: {msg})"
        )
    if "row-level security" in lower:
        return (
            "Supabase đang bật RLS (Row Level Security) chặn quyền ghi/đọc trên bảng Alert. "
            "Hãy chạy lệnh: 'alter table public.alert_subscriptions disable row level security; "
            "alter table public.alert_notifications disable row level security;' trong Supabase SQL Editor. "
            f"(Chi tiết: {msg})"
        )
    if "pgrst205" in lower or "42p01" in lower or "does not exist" in lower or "could not find the table" in lower:
        return (
            "Bảng hoặc schema cache của Supabase chưa sẵn sàng. "
            "Vui lòng chạy lại file supabase_schema.sql (kèm notify pgrst, 'reload schema';) trong Supabase SQL Editor. "
            f"(Chi tiết: {msg})"
        )
    return msg


# ---------------------------------------------------------------------------
# Background Job State
# ---------------------------------------------------------------------------

def _job_path(job_id: str) -> str:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)
    return os.path.join(JOB_DIR, f"{safe_id}.json")


def _write_job(job_id: str, payload: dict):
    path = _job_path(job_id)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)


def _read_job(job_id: str) -> dict | None:
    path = _job_path(job_id)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _run_search_job(
    job_id: str,
    urls: list[str],
    kws: list[str],
    start_dt,
    end_dt,
    include_undated: bool,
    max_pages: int,
    max_candidates: int,
    use_google: bool,
    max_results: int | None,
    match_all: bool,
):
    limit_label = f"tối đa {max_results} bài" if max_results is not None else "không giới hạn số bài"
    state = {
        "ok": True,
        "status": "running",
        "progress_text": (
            f"Đang tìm kiếm trên Google theo từ khóa ({limit_label})..."
            if use_google
            else f"Đang khởi tạo quét {len(urls)} nguồn..."
        ),
        "total_sources": 1 if use_google else len(urls),
        "current_source": 0,
        "scanned": 0,
        "matched": 0,
        "skipped_date": 0,
        "skipped_undated": 0,
        "skipped_keyword": 0,
        "errors": [],
        "source_reports": [],
        "results": [],
    }
    _write_job(job_id, state)

    try:
        if use_google:
            state["current_source"] = 1
            candidates = search_google_articles(
                keywords=kws,
                start_dt=start_dt,
                end_dt=end_dt,
                ai_client=ai_client,
                max_results=max_results,
                match_all=match_all,
            )
            if not candidates:
                state["source_reports"].append({
                    "source": "Google Search",
                    "url": "",
                    "discovered": 0,
                    "matched": 0,
                    "note": "Không tìm thấy bài viết nào từ Google khớp từ khóa và khung ngày.",
                })
                state["status"] = "done"
                state["progress_text"] = "Hoàn tất! Không tìm thấy bài viết nào khớp trên Google."
                _write_job(job_id, state)
                return

            state["progress_text"] = (
                f"Đã tìm thấy {len(candidates)} liên kết từ Google. "
                f"Đang đọc bài, lọc từ khóa & tóm tắt AI ({limit_label})..."
            )
            _write_job(job_id, state)

            res = process_source_candidates(
                candidates=candidates,
                keywords=kws,
                start_dt=start_dt,
                end_dt=end_dt,
                include_undated=include_undated,
                ai_client=ai_client,
                max_workers=6,
                match_all=match_all,
                max_matched=max_results,
            )

            for art in res["matched_articles"]:
                row = {
                    "source_name": art.get("source_name") or "Google Search",
                    "title": art["title"],
                    "link": art["link"],
                    "summary": art["summary"],
                    "matched_keywords": art["matched_keywords"],
                    "published_at": art["published_at"],
                }
                store.upsert_article(row)
                row_ui = dict(row)
                row_ui["formatted_date"] = format_vn_time(row.get("published_at"))
                state["results"].append(row_ui)

            state["scanned"] = res["scanned"]
            state["matched"] = len(res["matched_articles"])
            state["skipped_date"] = res["skipped_date"]
            state["skipped_undated"] = res["skipped_undated"]
            state["skipped_keyword"] = res["skipped_keyword"]
            state["source_reports"].append({
                "source": "Google Search (News + Web)",
                "url": "",
                "discovered": res["discovered"],
                "scanned": res["scanned"],
                "matched": len(res["matched_articles"]),
                "skipped_date": res["skipped_date"],
                "skipped_undated": res["skipped_undated"],
                "skipped_keyword": res["skipped_keyword"],
            })
            state["status"] = "done"
            state["progress_text"] = (
                f"Hoàn tất! Đã quét {state['scanned']} bài từ Google, lọc và tóm tắt {state['matched']} bài phù hợp."
            )
            _write_job(job_id, state)
            return

        for idx, src_url in enumerate(urls, start=1):
            remaining_quota = (max_results - state["matched"]) if max_results is not None else None
            if remaining_quota is not None and remaining_quota <= 0:
                break

            src_name = _format_source_label(src_url)
            state["current_source"] = idx
            state["progress_text"] = f"Đang khám phá bài viết từ nguồn {idx}/{len(urls)}: {src_name}..."
            _write_job(job_id, state)

            try:
                candidates, is_single = discover_articles(
                    src_url,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    max_pages=max_pages,
                    max_candidates=max_candidates,
                )
            except Exception as e:
                err_msg = f"Không truy cập được {src_url}: {e}"
                state["errors"].append(err_msg)
                state["source_reports"].append({
                    "source": src_name,
                    "url": src_url,
                    "discovered": 0,
                    "matched": 0,
                    "error": str(e),
                })
                _write_job(job_id, state)
                continue

            if not candidates:
                state["source_reports"].append({
                    "source": src_name,
                    "url": src_url,
                    "discovered": 0,
                    "matched": 0,
                    "note": "Không tìm thấy bài viết nào trong khung ngày / cấu trúc trang.",
                })
                _write_job(job_id, state)
                continue

            mode_label = "bài viết đơn lẻ" if is_single else f"{len(candidates)} liên kết"
            state["progress_text"] = (
                f"Nguồn {idx}/{len(urls)} ({src_name}): Đang đọc & lọc {mode_label}..."
            )
            _write_job(job_id, state)

            res = process_source_candidates(
                candidates=candidates,
                keywords=kws,
                start_dt=start_dt,
                end_dt=end_dt,
                include_undated=include_undated,
                ai_client=ai_client,
                max_workers=6,
                match_all=match_all,
                max_matched=remaining_quota,
            )

            for art in res["matched_articles"]:
                row = {
                    "source_name": src_name,
                    "title": art["title"],
                    "link": art["link"],
                    "summary": art["summary"],
                    "matched_keywords": art["matched_keywords"],
                    "published_at": art["published_at"],
                }
                store.upsert_article(row)
                row_ui = dict(row)
                row_ui["formatted_date"] = format_vn_time(row.get("published_at"))
                state["results"].append(row_ui)

            state["scanned"] += res["scanned"]
            state["matched"] += len(res["matched_articles"])
            state["skipped_date"] += res["skipped_date"]
            state["skipped_undated"] += res["skipped_undated"]
            state["skipped_keyword"] += res["skipped_keyword"]
            state["source_reports"].append({
                "source": src_name,
                "url": src_url,
                "discovered": res["discovered"],
                "scanned": res["scanned"],
                "matched": len(res["matched_articles"]),
                "skipped_date": res["skipped_date"],
                "skipped_undated": res["skipped_undated"],
                "skipped_keyword": res["skipped_keyword"],
            })
            _write_job(job_id, state)

        state["status"] = "done"
        state["progress_text"] = (
            f"Hoàn tất! Đã quét {state['scanned']} bài, tìm thấy {state['matched']} bài khớp yêu cầu."
        )
        _write_job(job_id, state)
    except Exception as e:
        state["status"] = "error"
        state["ok"] = False
        state["error"] = str(e)
        state["progress_text"] = f"Lỗi xử lý: {e}"
        _write_job(job_id, state)


def _run_alert_job(job_id: str, subscriptions: list[dict] | None = None):
    state = {
        "ok": True,
        "status": "running",
        "progress_text": "Đang quét bài viết mới nhất cho các Alert đang theo dõi...",
        "new_articles": 0,
        "emails_sent": 0,
        "email_errors": [],
        "details": [],
    }
    _write_job(job_id, state)
    try:
        lookback = int(os.environ.get("LOOKBACK_HOURS", "24"))
        result = run_alerts_for_subscriptions(
            store=store,
            ai_client=ai_client,
            subscriptions=subscriptions,
            lookback_hours=lookback,
            send_email=True,
        )
        state.update({
            "status": "done",
            "checked_subscriptions": result["checked_subscriptions"],
            "new_articles": result["new_articles"],
            "emails_sent": result["emails_sent"],
            "email_errors": result["email_errors"],
            "details": result["details"],
            "progress_text": (
                f"Đã kiểm tra {result['checked_subscriptions']} Alert: "
                f"tìm thấy {result['new_articles']} bài mới, "
                f"gửi thành công {result['emails_sent']} email."
            ),
        })
        _write_job(job_id, state)
    except Exception as e:
        state["status"] = "error"
        state["ok"] = False
        state["error"] = _friendly_db_error(e)
        state["progress_text"] = f"Lỗi chạy Alert: {state['error']}"
        _write_job(job_id, state)


def _run_domain_job(job_id: str, raw_domain: str):
    clean_domain = normalize_domain(raw_domain)
    state = {
        "ok": True,
        "status": "running",
        "progress_text": f"Đang quét website @{clean_domain} và các trang công khai để tìm email, số điện thoại...",
        "result": None,
    }
    _write_job(job_id, state)
    try:
        res = find_domain_contacts(clean_domain, ai_client=ai_client, max_pages=24)
        state.update({
            "status": "done",
            "result": res,
            "progress_text": (
                f"Hoàn tất! Tìm thấy {res['total_emails']} email @{res['domain']} "
                f"({res['department_count']} phòng ban, {res['individual_count']} cá nhân) "
                f"trên {res['pages_scanned']} trang."
            ),
        })
        _write_job(job_id, state)
    except Exception as e:
        state["status"] = "error"
        state["ok"] = False
        state["error"] = str(e)
        state["progress_text"] = f"Lỗi tìm kiếm domain: {e}"
        _write_job(job_id, state)


# ---------------------------------------------------------------------------
# Routes: Trang chủ & Tìm kiếm
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def index():
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1

    sources = store.get_sources()
    all_articles = store.get_articles(limit=100)

    alert_subs = []
    alert_notifs = []
    alert_schema_error = None
    try:
        alert_subs = store.get_alert_subscriptions()
        alert_notifs = store.get_alert_notifications(limit=50)
    except Exception as e:
        alert_schema_error = _friendly_db_error(e)

    for n in alert_notifs:
        n["formatted_date"] = format_vn_time(n.get("published_at") or n.get("created_at"))
    unread_count = sum(1 for n in alert_notifs if not n.get("is_read"))

    total_items = len(all_articles)
    total_pages = max(1, math.ceil(total_items / PER_PAGE))
    if page > total_pages:
        page = total_pages

    start_idx = (page - 1) * PER_PAGE
    end_idx = start_idx + PER_PAGE
    paged_articles = all_articles[start_idx:end_idx]

    for art in paged_articles:
        art["formatted_date"] = format_vn_time(art.get("published_at"))

    urls_text = "\n".join([s["rss_url"] for s in sources])
    email_ready, email_provider = is_email_configured()

    return render_template(
        "index.html",
        sources=sources,
        articles=paged_articles,
        total_items=total_items,
        page=page,
        total_pages=total_pages,
        urls_text=urls_text,
        has_ai=bool(ai_client),
        storage_mode=store.mode_name,
        email_ready=email_ready,
        email_provider=email_provider,
        alert_subs=alert_subs,
        alert_notifs=alert_notifs,
        unread_count=unread_count,
        alert_schema_error=alert_schema_error,
    )


@app.route("/search", methods=["POST"])
def search_and_summarize():
    data = request.get_json(silent=True) or {}
    raw_urls = data.get("urls", "")
    raw_keywords = data.get("keywords", "")
    from_date_str = data.get("from_date", "")
    to_date_str = data.get("to_date", "")
    include_undated = bool(data.get("include_undated", False))
    match_all = bool(data.get("match_all", False))
    scan_depth = (data.get("scan_depth") or "standard").strip().lower()
    search_mode = (data.get("search_mode") or "auto").strip().lower()

    limit_enabled = bool(data.get("limit_enabled", True))
    max_results = None
    if limit_enabled:
        raw_max = data.get("max_results", 20)
        if raw_max not in (None, ""):
            try:
                max_results = max(1, min(500, int(raw_max)))
            except (TypeError, ValueError):
                max_results = 20
        else:
            max_results = 20

    depth_map = {
        "quick": (2, 60),
        "standard": (5, 120),
        "deep": (10, 200),
    }
    max_pages, max_candidates = depth_map.get(scan_depth, (5, 120))

    try:
        start_dt = parse_yyyy_mm_dd(from_date_str, end_of_day=False)
        end_dt = parse_yyyy_mm_dd(to_date_str, end_of_day=True)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    if start_dt and end_dt and start_dt > end_dt:
        return jsonify({"ok": False, "error": "Ngày bắt đầu không được lớn hơn ngày kết thúc."}), 400

    urls = []
    for u in re.split(r"[\r\n,]+", raw_urls):
        clean_u = u.strip()
        if clean_u and not clean_u.startswith(("http://", "https://")) and "." in clean_u:
            clean_u = f"https://{clean_u}"
        if clean_u.startswith(("http://", "https://")) and clean_u not in urls:
            urls.append(clean_u)

    kws = []
    for k in re.split(r"[,\r\n]+", normalize_nfc(raw_keywords)):
        clean_k = k.strip()
        if clean_k and clean_k.lower() not in [x.lower() for x in kws]:
            kws.append(clean_k)

    if not kws:
        return jsonify({"ok": False, "error": "Vui lòng nhập ít nhất 1 từ khóa cần lọc."}), 400

    if search_mode == "urls" and not urls:
        return jsonify({"ok": False, "error": "Vui lòng nhập ít nhất 1 URL hợp lệ hoặc chọn chế độ Tự tìm kiếm trên Google."}), 400

    use_google = (search_mode == "google") or (search_mode == "auto" and not urls)

    store.sync_sources(urls)

    job_id = uuid.uuid4().hex
    worker_thread = threading.Thread(
        target=_run_search_job,
        args=(
            job_id,
            urls,
            kws,
            start_dt,
            end_dt,
            include_undated,
            max_pages,
            max_candidates,
            use_google,
            max_results,
            match_all,
        ),
        daemon=True,
    )
    worker_thread.start()

    return jsonify({"ok": True, "job_id": job_id, "mode": "google" if use_google else "urls"})


@app.route("/search/status/<job_id>", methods=["GET"])
def search_status(job_id: str):
    state = _read_job(job_id)
    if not state:
        return jsonify({"ok": False, "error": "Không tìm thấy tiến trình tìm kiếm."}), 404
    return jsonify(state)


@app.route("/clear-articles", methods=["POST"])
def clear_articles():
    store.clear_articles()
    return jsonify({"ok": True})


@app.route("/api/articles", methods=["GET"])
def list_search_history():
    try:
        articles = store.get_articles(limit=100)
        for art in articles:
            art["formatted_date"] = format_vn_time(art.get("published_at"))
        return jsonify({"ok": True, "total": len(articles), "articles": articles})
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500


# ---------------------------------------------------------------------------
# Routes: Lưu từ khóa & Google Alert
# ---------------------------------------------------------------------------

@app.route("/api/keywords/save", methods=["POST"])
def save_keywords_to_db():
    data = request.get_json(silent=True) or {}
    raw_keywords = data.get("keywords", "")
    terms = [k.strip() for k in re.split(r"[,\r\n]+", normalize_nfc(raw_keywords)) if k.strip()]
    if not terms:
        return jsonify({"ok": False, "error": "Vui lòng nhập ít nhất 1 từ khóa để lưu."}), 400
    try:
        saved = store.add_keywords(terms)
        all_kws = store.get_keywords()
        return jsonify({"ok": True, "saved": saved, "total": len(all_kws), "keywords": all_kws})
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500


@app.route("/api/alerts", methods=["GET"])
def list_alerts_and_notifications():
    try:
        subs = store.get_alert_subscriptions()
        notifs = store.get_alert_notifications(limit=50)
        for n in notifs:
            n["formatted_date"] = format_vn_time(n.get("published_at") or n.get("created_at"))
        unread = sum(1 for n in notifs if not n.get("is_read"))
        email_ready, email_provider = is_email_configured()
        return jsonify({
            "ok": True,
            "subscriptions": subs,
            "notifications": notifs,
            "unread_count": unread,
            "email_ready": email_ready,
            "email_provider": email_provider,
        })
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500


@app.route("/api/alerts", methods=["POST"])
def create_alert():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip()
    keywords = (data.get("keywords") or "").strip()
    match_all = bool(data.get("match_all", False))
    run_now = bool(data.get("run_now", True))
    try:
        max_results = int(data.get("max_results", 10))
    except (TypeError, ValueError):
        max_results = 10

    if not is_valid_email(email):
        return jsonify({"ok": False, "error": "Vui lòng nhập địa chỉ Email hợp lệ."}), 400
    if not keywords:
        return jsonify({"ok": False, "error": "Vui lòng nhập từ khóa cần theo dõi."}), 400

    try:
        sub = store.upsert_alert_subscription(
            email=email,
            keywords=keywords,
            match_all=match_all,
            max_results=max_results,
        )
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500

    job_id = None
    if run_now and sub:
        job_id = uuid.uuid4().hex
        threading.Thread(
            target=_run_alert_job,
            args=(job_id, [sub]),
            daemon=True,
        ).start()

    return jsonify({"ok": True, "subscription": sub, "job_id": job_id})


@app.route("/api/alerts/<int:sub_id>/toggle", methods=["POST"])
def toggle_alert(sub_id: int):
    data = request.get_json(silent=True) or {}
    is_active = bool(data.get("is_active", True))
    try:
        store.update_subscription_status(sub_id, is_active=is_active)
        return jsonify({"ok": True, "is_active": is_active})
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500


@app.route("/api/alerts/<int:sub_id>", methods=["DELETE"])
def delete_alert(sub_id: int):
    try:
        store.delete_alert_subscription(sub_id)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500


@app.route("/api/alerts/run", methods=["POST"])
def run_all_alerts_now():
    try:
        subs = store.get_alert_subscriptions(active_only=True)
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500

    if not subs:
        return jsonify({"ok": False, "error": "Chưa có Alert nào đang bật để quét."}), 400

    job_id = uuid.uuid4().hex
    threading.Thread(
        target=_run_alert_job,
        args=(job_id, subs),
        daemon=True,
    ).start()
    return jsonify({"ok": True, "job_id": job_id})


@app.route("/api/alerts/notifications/read", methods=["POST"])
def mark_alert_notifications_read():
    data = request.get_json(silent=True) or {}
    notif_id = data.get("id")
    try:
        store.mark_notifications_read(int(notif_id) if notif_id is not None else None)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": _friendly_db_error(e)}), 500


@app.route("/api/alerts/test-email", methods=["POST"])
def test_alert_email():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip()
    if not is_valid_email(email):
        return jsonify({"ok": False, "error": "Vui lòng nhập địa chỉ Email hợp lệ để gửi thử."}), 400

    ready, provider = is_email_configured()
    if not ready:
        return jsonify({"ok": False, "error": provider}), 400

    sample_article = [{
        "title": "Email kiểm tra kết nối thành công từ Daily News Bot",
        "link": "https://avkpkvuzqmanveffpnaz.supabase.co",
        "source_name": "Hệ thống News Alert",
        "published_at": datetime.now(VN_TZ).isoformat(),
        "matched_keywords": "kiểm tra kết nối",
        "summary": (
            f"• Kênh gửi đang hoạt động: {provider}\n"
            "• Từ nay các bài viết mới khớp từ khóa theo dõi sẽ được gửi tự động về địa chỉ email này."
        ),
    }]
    ok, err = send_alert_email(email, "Kiểm tra gửi Email Alert", sample_article)
    if not ok:
        return jsonify({"ok": False, "error": err or "Gửi email thất bại."}), 500
    return jsonify({"ok": True, "provider": provider})


@app.route("/api/domain-emails", methods=["POST"])
def search_domain_emails():
    data = request.get_json(silent=True) or {}
    raw_domain = (data.get("domain") or "").strip()
    clean_domain = normalize_domain(raw_domain)
    if not clean_domain:
        return jsonify({"ok": False, "error": "Domain không hợp lệ. Ví dụ: hungthinhland.com"}), 400

    job_id = uuid.uuid4().hex
    threading.Thread(
        target=_run_domain_job,
        args=(job_id, clean_domain),
        daemon=True,
    ).start()
    return jsonify({"ok": True, "job_id": job_id, "domain": clean_domain})


# ---------------------------------------------------------------------------
# Auto In-App Alert Scheduler (mặc định BẬT, tắt bằng ENABLE_IN_APP_ALERT_SCHEDULER=false)
# ---------------------------------------------------------------------------

def _start_background_alert_scheduler():
    if os.environ.get("ENABLE_IN_APP_ALERT_SCHEDULER", "true").strip().lower() == "false":
        return
    interval_min = max(5, int(os.environ.get("ALERT_CHECK_INTERVAL_MINUTES", "15")))

    def loop():
        while True:
            time.sleep(interval_min * 60)
            try:
                subs = store.get_alert_subscriptions(active_only=True)
                if subs:
                    run_alerts_for_subscriptions(
                        store=store,
                        ai_client=ai_client,
                        subscriptions=subs,
                        lookback_hours=int(os.environ.get("LOOKBACK_HOURS", "24")),
                        send_email=True,
                    )
            except Exception as e:
                print(f"[Alert Scheduler Error] {e}")

    t = threading.Thread(target=loop, daemon=True)
    t.start()


_start_background_alert_scheduler()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
