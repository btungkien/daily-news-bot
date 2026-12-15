import html
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from bs4 import BeautifulSoup

from news_engine import fetch_raw, normalize_nfc, normalize_url

PRIORITY_PATH_KEYWORDS = (
    "lien-he", "contact", "gioi-thieu", "about", "tuyen-dung", "career", "jobs",
    "doi-ngu", "team", "nhan-su", "chi-nhanh", "branch", "he-thong", "van-phong",
    "office", "ho-tro", "support", "cskh", "chinh-sach", "privacy", "terms",
    "dieu-khoan", "bao-mat", "cong-bo", "tin-tuc", "du-an",
)

SKIP_DOMAIN_HOSTS = (
    "google.com", "bing.com", "duckduckgo.com", "facebook.com", "instagram.com",
    "youtube.com", "tiktok.com", "twitter.com", "x.com", "linkedin.com",
)

DEPARTMENT_PREFIX_MAP = {
    "info": "Liên hệ chung / Thông tin",
    "contact": "Bộ phận Liên hệ",
    "lienhe": "Bộ phận Liên hệ",
    "lien-he": "Bộ phận Liên hệ",
    "hello": "Liên hệ chung",
    "hi": "Liên hệ chung",
    "office": "Văn phòng",
    "vanphong": "Văn phòng",
    "admin": "Hành chính / Quản trị",
    "hanhchinh": "Phòng Hành chính",
    "support": "Hỗ trợ khách hàng",
    "hotro": "Hỗ trợ khách hàng",
    "cskh": "Chăm sóc khách hàng",
    "customercare": "Chăm sóc khách hàng",
    "care": "Chăm sóc khách hàng",
    "service": "Dịch vụ khách hàng",
    "dichvu": "Dịch vụ khách hàng",
    "sales": "Phòng Kinh doanh / Bán hàng",
    "sale": "Phòng Kinh doanh / Bán hàng",
    "kinhdoanh": "Phòng Kinh doanh",
    "kd": "Phòng Kinh doanh",
    "banhang": "Bộ phận Bán hàng",
    "b2b": "Kinh doanh B2B",
    "booking": "Đặt chỗ / Giao dịch",
    "order": "Đơn hàng / Giao dịch",
    "duan": "Phòng Dự án",
    "dautu": "Phòng Đầu tư",
    "marketing": "Phòng Marketing",
    "mkt": "Phòng Marketing",
    "pr": "Truyền thông / PR",
    "media": "Truyền thông / Báo chí",
    "press": "Báo chí / Truyền thông",
    "baochi": "Báo chí / Truyền thông",
    "hr": "Phòng Nhân sự (HR)",
    "nhansu": "Phòng Nhân sự",
    "tuyendung": "Bộ phận Tuyển dụng",
    "recruitment": "Bộ phận Tuyển dụng",
    "recruit": "Bộ phận Tuyển dụng",
    "career": "Bộ phận Tuyển dụng",
    "careers": "Bộ phận Tuyển dụng",
    "jobs": "Bộ phận Tuyển dụng",
    "ketoan": "Phòng Kế toán",
    "accounting": "Phòng Kế toán",
    "account": "Phòng Kế toán",
    "finance": "Phòng Tài chính",
    "taichinh": "Phòng Tài chính",
    "billing": "Thanh toán / Kế toán",
    "it": "Phòng Công nghệ thông tin (IT)",
    "tech": "Phòng Kỹ thuật",
    "kythuat": "Phòng Kỹ thuật",
    "legal": "Phòng Pháp chế",
    "phapche": "Phòng Pháp chế",
    "procurement": "Phòng Mua hàng",
    "muahang": "Phòng Mua hàng",
    "ir": "Quan hệ nhà đầu tư (IR)",
    "investor": "Quan hệ nhà đầu tư",
    "partnership": "Hợp tác đối tác",
    "doitac": "Hợp tác đối tác",
    "noreply": "Email hệ thống tự động",
    "no-reply": "Email hệ thống tự động",
    "webmaster": "Quản trị website",
}

TAX_OR_FAX_BEFORE_RE = re.compile(
    r"(?:mst|mã\s*số\s*thuế|tax\s*(?:code|id)|gpkd|đkkd|stk|số\s*tài\s*khoản|cmnd|cccd|fax)\s*[:\-]?\s*$",
    re.I,
)

PHONE_RE = re.compile(
    r"(?<!\d)("
    r"(?:1800|1900)[\s.\-]?\d{3,4}(?:[\s.\-]?\d{3,4})?"
    r"|(?:\+?84|0|\(0\d{2,3}\))[\s.\-]?(?:\d[\s.\-]?){7,10}\d"
    r")(?!\d)"
)


def normalize_domain(raw_input: str) -> str:
    s = (raw_input or "").strip().lower()
    if not s:
        return ""
    if "@" in s and "://" not in s:
        s = s.split("@", 1)[1]
    if "://" in s:
        s = urlparse(s).netloc
    else:
        s = s.split("/")[0].split("?")[0]
    s = s.split(":")[0].strip().removeprefix("www.")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9\-]{1,63})+", s):
        return ""
    return s


def _decode_cfemail(hex_str: str) -> str:
    try:
        hex_str = hex_str.strip()
        key = int(hex_str[:2], 16)
        chars = [chr(int(hex_str[i : i + 2], 16) ^ key) for i in range(2, len(hex_str), 2)]
        return "".join(chars).strip()
    except Exception:
        return ""


def _unprotect_soup_emails(soup: BeautifulSoup):
    """Giải mã các thẻ Cloudflare email protection trong HTML thành text thật trước khi tách ngữ cảnh."""
    for el in soup.select("[data-cfemail]"):
        decoded = _decode_cfemail(el.get("data-cfemail") or "")
        if decoded and "@" in decoded:
            el.string = f" {decoded} "
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/cdn-cgi/l/email-protection#" in href:
            hex_part = href.split("#", 1)[1]
            decoded = _decode_cfemail(hex_part)
            if decoded and "@" in decoded:
                a["href"] = f"mailto:{decoded}"
                if "protected" in a.get_text(strip=True).lower():
                    a.string = f" {decoded} "


def _extract_phones_from_text(text: str) -> list[str]:
    if not text:
        return []
    phones = []
    seen_digits = set()
    for m in PHONE_RE.finditer(text):
        prefix_window = text[max(0, m.start() - 28) : m.start()]
        if TAX_OR_FAX_BEFORE_RE.search(prefix_window):
            continue
        raw_phone = " ".join(m.group(1).split()).strip(".- ")
        digits = re.sub(r"\D", "", raw_phone)
        if digits.startswith(("1800", "1900")):
            if not (8 <= len(digits) <= 10):
                continue
        elif not (9 <= len(digits) <= 12):
            continue
        if digits in seen_digits:
            continue
        seen_digits.add(digits)
        phones.append(raw_phone)
    return phones[:6]


def _extract_emails_with_context(html_text: str, page_url: str, domain: str) -> tuple[list[dict], list[str]]:
    soup = BeautifulSoup(html_text, "html.parser")
    _unprotect_soup_emails(soup)
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()

    domain_re = re.compile(
        r"(?<![a-zA-Z0-9._+\-%])([a-zA-Z0-9][a-zA-Z0-9._+\-]{0,63}@(?:[a-zA-Z0-9\-]+\.)*"
        + re.escape(domain)
        + r")(?![a-zA-Z0-9\-])",
        re.I,
    )

    found: list[dict] = []
    seen_in_page = set()

    # 1. Tìm trong thẻ <a href="mailto:..."> và vùng bao quanh thẻ đó
    for a in soup.find_all("a", href=True):
        href = unquote(a["href"].strip())
        if not href.lower().startswith("mailto:"):
            continue
        addr = href[7:].split("?")[0].strip().lower()
        if not domain_re.fullmatch(addr):
            continue
        ctx_node = a
        for _ in range(3):
            if ctx_node.parent and ctx_node.parent.name not in ("body", "html"):
                if len(ctx_node.parent.get_text(" ", strip=True)) <= 450:
                    ctx_node = ctx_node.parent
                else:
                    break
        ctx_text = normalize_nfc(" ".join(ctx_node.get_text(" ", strip=True).split()))
        seen_in_page.add(addr)
        found.append({
            "email": addr,
            "context": ctx_text[:400],
            "phones": _extract_phones_from_text(ctx_text),
            "source_url": page_url,
        })

    # 2. Tìm trên toàn bộ văn bản hiển thị của trang + JSON-LD
    page_text = normalize_nfc(" ".join(soup.get_text(" \n ", strip=True).split()))
    decoded_html = html.unescape(unquote(html_text))

    for m in domain_re.finditer(page_text):
        addr = m.group(1).lower()
        if addr in seen_in_page:
            continue
        seen_in_page.add(addr)
        start = max(0, m.start() - 180)
        end = min(len(page_text), m.end() + 220)
        ctx_text = page_text[start:end].strip()
        found.append({
            "email": addr,
            "context": ctx_text,
            "phones": _extract_phones_from_text(ctx_text),
            "source_url": page_url,
        })

    # 3. Fallback trên raw HTML (ví dụ nằm trong JSON-LD / thuộc tính meta)
    for m in domain_re.finditer(decoded_html):
        addr = m.group(1).lower()
        if addr in seen_in_page:
            continue
        seen_in_page.add(addr)
        found.append({
            "email": addr,
            "context": "",
            "phones": [],
            "source_url": page_url,
        })

    page_phones = _extract_phones_from_text(page_text)
    return found, page_phones


def _classify_email_rule_based(email: str, context: str) -> tuple[str, str]:
    local = email.split("@", 1)[0].lower()
    base_token = re.split(r"[._\-0-9]", local)[0]

    if local in DEPARTMENT_PREFIX_MAP:
        return "Phòng ban", DEPARTMENT_PREFIX_MAP[local]
    if base_token in DEPARTMENT_PREFIX_MAP:
        return "Phòng ban", DEPARTMENT_PREFIX_MAP[base_token]

    for key, label in DEPARTMENT_PREFIX_MAP.items():
        if len(key) >= 4 and key in local:
            return "Phòng ban", label

    # Kiểm tra dấu hiệu cá nhân (tên riêng hoặc Mr/Ms/Anh/Chị gần email)
    if re.search(r"\b(mr|mrs|ms|anh|chị|ông|bà|giám đốc|trưởng phòng|chuyên viên|liên hệ\s*:\s*[A-ZÀ-Ỹ])", context, re.I):
        return "Cá nhân", f"Cá nhân ({local})"
    if "." in local or "_" in local:
        parts = [p for p in re.split(r"[._]", local) if p]
        if len(parts) >= 2 and all(p.isalpha() for p in parts):
            return "Cá nhân", f"Cá nhân ({' '.join(p.title() for p in parts)})"

    return "Chưa rõ", "Liên hệ chung / Cần xác minh thêm"


def _discover_site_urls(domain: str) -> list[str]:
    roots = [f"https://{domain}", f"https://www.{domain}"]
    candidate_urls: list[str] = []
    seen = set()

    def add_u(u: str):
        nu = normalize_url(u)
        if nu and nu not in seen:
            seen.add(nu)
            candidate_urls.append(nu)

    base_origin = f"https://{domain}"
    for r_url in roots:
        try:
            raw, final_url, _ = fetch_raw(r_url, timeout=12, allow_playwright=False)
            base_origin = f"{urlparse(final_url).scheme}://{urlparse(final_url).netloc}"
            add_u(final_url)
            soup = BeautifulSoup(raw, "html.parser")
            for a in soup.find_all("a", href=True):
                full = normalize_url(a["href"], base_url=final_url)
                if not full:
                    continue
                netloc = urlparse(full).netloc.removeprefix("www.")
                if netloc != domain and not netloc.endswith(f".{domain}"):
                    continue
                combo = f"{full.lower()} {a.get_text(' ', strip=True).lower()}"
                if any(k in combo for k in PRIORITY_PATH_KEYWORDS):
                    add_u(full)
            break
        except Exception:
            continue

    # Bổ sung các đường dẫn liên hệ phổ biến nếu trang chủ không gắn link rõ
    for suffix in ("/lien-he", "/contact", "/contact.html", "/gioi-thieu", "/about", "/tuyen-dung", "/careers"):
        add_u(f"{base_origin}{suffix}")

    return candidate_urls[:16]


def _search_web_for_domain(domain: str, ai_client=None) -> tuple[list[str], list[dict]]:
    """Tìm thêm URL công khai và snippet có nhắc @domain qua DuckDuckGo, Bing và Gemini Google Search."""
    urls: list[str] = []
    snippet_contacts: list[dict] = []
    seen_urls = set()

    def add_ext(u: str):
        nu = normalize_url(u)
        if not nu or nu in seen_urls:
            return
        host = urlparse(nu).netloc.lower()
        if any(h in host for h in SKIP_DOMAIN_HOSTS):
            return
        seen_urls.add(nu)
        urls.append(nu)

    # 1. DuckDuckGo HTML
    try:
        ddg_url = f"https://html.duckduckgo.com/html/?q=%22%40{domain}%22"
        raw, _, _ = fetch_raw(ddg_url, timeout=12)
        found, _ = _extract_emails_with_context(raw, ddg_url, domain)
        snippet_contacts.extend(found)
        soup = BeautifulSoup(raw, "html.parser")
        for a in soup.select("a.result__a, a.result__url"):
            href = a.get("href", "")
            if "uddg=" in href:
                qs = parse_qs(urlparse(href).query)
                if qs.get("uddg"):
                    add_ext(qs["uddg"][0])
            elif href.startswith("http"):
                add_ext(href)
    except Exception:
        pass

    # 2. Bing Search
    try:
        bing_url = f"https://www.bing.com/search?q=%22%40{domain}%22"
        raw, _, _ = fetch_raw(bing_url, timeout=12)
        found, _ = _extract_emails_with_context(raw, bing_url, domain)
        snippet_contacts.extend(found)
        soup = BeautifulSoup(raw, "html.parser")
        for a in soup.select("li.b_algo h2 a[href]"):
            add_ext(a["href"])
    except Exception:
        pass

    # 3. Gemini Google Search Grounding (nếu có GEMINI_API_KEY)
    if ai_client:
        try:
            from google.genai import types
            prompt = (
                f'Tìm các trang web công khai có hiển thị địa chỉ email đuôi "@{domain}" '
                f'(trang liên hệ, tuyển dụng, báo chí, phòng ban, nhân sự) kèm số điện thoại liên hệ nếu có.'
            )
            resp = ai_client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                ),
            )
            txt = (resp.text or "")
            if txt:
                found, _ = _extract_emails_with_context(txt, f"https://{domain}", domain)
                snippet_contacts.extend(found)
            for cand in (getattr(resp, "candidates", None) or []):
                gm = getattr(cand, "grounding_metadata", None)
                for ch in (getattr(gm, "grounding_chunks", None) or []):
                    web = getattr(ch, "web", None)
                    if web and getattr(web, "uri", None):
                        add_ext(web.uri)
        except Exception:
            pass

    return urls[:14], snippet_contacts


def _enrich_contacts_with_ai(ai_client, domain: str, contacts: list[dict]) -> list[dict]:
    if not ai_client or not contacts:
        return contacts

    payload = [
        {
            "email": c["email"],
            "phones_nearby": c["phones"],
            "context": c["context"][:300],
        }
        for c in contacts[:30]
    ]
    prompt = (
        f"Bạn là trợ lý phân tích thông tin liên hệ doanh nghiệp cho domain '{domain}'.\n"
        "Dựa CHỈ vào dữ liệu context và phones_nearby bên dưới (tuyệt đối KHÔNG tự bịa số điện thoại hoặc tên người không có trong dữ liệu), "
        "hãy phân loại mỗi email và trả về JSON array các object có dạng:\n"
        '[{"email": "...", "category": "Phòng ban" hoặc "Cá nhân" hoặc "Chưa rõ", '
        '"label": "tên phòng ban hoặc tên/chức vụ cá nhân ngắn gọn bằng tiếng Việt", '
        '"phones": ["các số điện thoại thực sự liên quan đến email này"]}]\n\n'
        f"Dữ liệu:\n{json.dumps(payload, ensure_ascii=False)}"
    )
    try:
        resp = ai_client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        raw = (resp.text or "").strip()
        m = re.search(r"\[.*\]", raw, re.S)
        if not m:
            return contacts
        parsed = json.loads(m.group(0))
        by_email = {str(x.get("email", "")).lower(): x for x in parsed if isinstance(x, dict)}
        for c in contacts:
            ai_info = by_email.get(c["email"])
            if not ai_info:
                continue
            cat = ai_info.get("category")
            if cat in ("Phòng ban", "Cá nhân", "Chưa rõ"):
                c["category"] = cat
            if ai_info.get("label"):
                c["label"] = normalize_nfc(str(ai_info["label"]).strip())
            ai_phones = ai_info.get("phones")
            if isinstance(ai_phones, list) and ai_phones:
                # Chỉ giữ các số có thật trong tập extracted
                valid_set = set(c["phones"])
                filtered = [p for p in ai_phones if p in valid_set]
                if filtered:
                    c["phones"] = filtered
    except Exception:
        pass
    return contacts


def find_domain_contacts(raw_domain: str, ai_client=None, max_pages: int = 24) -> dict:
    domain = normalize_domain(raw_domain)
    if not domain:
        raise ValueError("Domain không hợp lệ. Ví dụ đúng: hungthinhland.com")

    site_urls = _discover_site_urls(domain)
    ext_urls, snippet_contacts = _search_web_for_domain(domain, ai_client=ai_client)

    all_urls = []
    seen = set()
    for u in site_urls + ext_urls:
        if u not in seen:
            seen.add(u)
            all_urls.append(u)
    all_urls = all_urls[:max_pages]

    aggregated: dict[str, dict] = {}
    all_site_phones: list[str] = []
    seen_site_phones = set()
    pages_scanned = 0

    def merge_contact(item: dict):
        email = item["email"]
        rec = aggregated.get(email)
        if not rec:
            rec = {
                "email": email,
                "phones": [],
                "contexts": [],
                "source_urls": [],
            }
            aggregated[email] = rec
        for p in item.get("phones") or []:
            if p not in rec["phones"]:
                rec["phones"].append(p)
        ctx = (item.get("context") or "").strip()
        if ctx and ctx not in rec["contexts"]:
            rec["contexts"].append(ctx)
        src = item.get("source_url") or ""
        if src and src not in rec["source_urls"]:
            rec["source_urls"].append(src)

    for sc in snippet_contacts:
        merge_contact(sc)

    def fetch_and_parse(u: str):
        raw, final_u, ct = fetch_raw(u, timeout=12, allow_playwright=False)
        if "pdf" in ct or not raw:
            return [], [], final_u
        found, page_phones = _extract_emails_with_context(raw, final_u, domain)
        return found, page_phones, final_u

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(fetch_and_parse, u) for u in all_urls]
        for fut in as_completed(futs):
            pages_scanned += 1
            try:
                found, page_phones, final_u = fut.result()
                for item in found:
                    merge_contact(item)
                # Chỉ gom số hotline chung từ chính website công ty
                if domain in urlparse(final_u).netloc.lower():
                    for p in page_phones:
                        if p not in seen_site_phones:
                            seen_site_phones.add(p)
                            all_site_phones.append(p)
            except Exception:
                continue

    contacts = []
    for email, rec in aggregated.items():
        best_ctx = max(rec["contexts"], key=len) if rec["contexts"] else ""
        cat, label = _classify_email_rule_based(email, best_ctx)
        phones = rec["phones"][:4]
        if not phones and all_site_phones and any(domain in u for u in rec["source_urls"]):
            phones = all_site_phones[:2]
        contacts.append({
            "email": email,
            "category": cat,
            "label": label,
            "phones": phones,
            "context": best_ctx[:320],
            "source_urls": rec["source_urls"][:3],
        })

    contacts = _enrich_contacts_with_ai(ai_client, domain, contacts)
    order_rank = {"Phòng ban": 0, "Cá nhân": 1, "Chưa rõ": 2}
    contacts.sort(key=lambda c: (order_rank.get(c["category"], 2), c["email"]))

    return {
        "domain": domain,
        "pages_scanned": pages_scanned,
        "total_emails": len(contacts),
        "department_count": sum(1 for c in contacts if c["category"] == "Phòng ban"),
        "individual_count": sum(1 for c in contacts if c["category"] == "Cá nhân"),
        "all_site_phones": all_site_phones[:8],
        "contacts": contacts,
    }
