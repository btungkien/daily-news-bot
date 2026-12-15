// Dán toàn bộ code này vào https://script.google.com -> Dự án mới -> Code.gs
// Sau đó bấm: Triển khai (Deploy) -> Triển khai mới (New deployment) -> Ứng dụng web (Web app)
// - Thực thi dưới dạng (Execute as): Tôi (Me)
// - Ai có quyền truy cập (Who has access): Bất kỳ ai (Anyone)

const SECRET_TOKEN = "AKfycby_Rmk5Zk6pjTJaHpkw_MJTfAXOuI90W3qMKtRfDjzKGtX2csDdgmCHnfftfKWH_xmB";

function doPost(e) {
  try {
    const raw = (e && e.postData && e.postData.contents) ? e.postData.contents : "{}";
    const data = JSON.parse(raw);

    if (SECRET_TOKEN && data.secret !== SECRET_TOKEN) {
      return jsonResponse({ ok: false, error: "Invalid secret token" });
    }

    if (!data.to || !data.subject) {
      return jsonResponse({ ok: false, error: "Missing 'to' or 'subject'" });
    }

    MailApp.sendEmail({
      to: String(data.to).trim(),
      subject: String(data.subject),
      body: String(data.text || ""),
      htmlBody: String(data.html || ""),
    });

    return jsonResponse({ ok: true });
  } catch (err) {
    return jsonResponse({ ok: false, error: String(err) });
  }
}

function doGet() {
  return jsonResponse({ ok: true, service: "Daily News Bot Mailer" });
}

function jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
