// Bridge zca-js — chạy trên máy 146 (Task Scheduler "AOND Zalo Bridge" :5005, số tư vấn "AOND Zalo Bridge Tu Van" :5006; SRS-5.1zzzzzzz401).
// Quét QR bằng ACC ZALO CLONE (đừng dùng acc chính — zca-js là API không chính
// thức, Zalo có thể khoá acc). Tin nhắn đến → gọi lõi Python `aond-core`
// (http://127.0.0.1:8795/chat-reply, bộ não từ 18/10/2026) → gửi câu trả lời (kèm hình nếu có) lại. Cài & chạy tay:
//   cd bot/bridge-zca && npm init -y && npm i zca-js@2.2.0 && node index.mjs   (ghim phiên bản — SRS-5.1zzzzzzz177)
// Lần đầu cần quét QR: zca-js KHÔNG in QR ra terminal (nó ghi qr.png — bắt
// 08/09/2026 khi dựng VPS, tài liệu cũ nói sai), nên bridge nhận ảnh QR qua
// callback rồi PHÁT TẠM qua http ở một đường dẫn ngẫu nhiên; mở link đó trên
// điện thoại/trình duyệt → Zalo app (acc clone) → quét. Cookie lưu
// ./zalo-session.json, lần sau khỏi quét lại.
// Từ 11/09 (FR-203): ảnh QR còn hiện ngay trên /admin, và phiên chết (lỗi
// `zpw_sek`) thì bridge tự cất phiên sang bên + thoát để systemd dựng lại vào
// luồng QR — khỏi ssh vào VPS.
import * as zca from "zca-js";
import fs from "node:fs";
import http from "node:http";
import crypto from "node:crypto";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { kichThuocAnh } from "./kich-thuoc-anh.mjs";

// Nạp bot/bridge-zca/.env — KHÔNG cần thư viện nào.
// Vì sao cần: BRIDGE_SECRET (FR-151) phải có trong env, mà `set BRIDGE_SECRET=…`
// trong cmd chỉ sống đúng cửa sổ đó — đóng cửa sổ hay reboot là mất, chạy
// `node index.mjs` từ cửa sổ mới là dính ngay "bridge secret sai" (401/403).
// Đọc theo đường dẫn của CHÍNH FILE NÀY, không theo thư mục đang đứng: chạy
// `node bot/bridge-zca/index.mjs` từ gốc repo thì cwd khác, mà .env vẫn phải tìm ra.
// Biến đã có sẵn trong env thật thì KHÔNG đè — máy chủ/CI đặt gì thì thắng.
// `import.meta.dirname` chỉ có từ Node 20.11. Đường lùi phải đi qua
// fileURLToPath: trên Windows, `new URL(...).pathname` trả "/C:/qc/..." — cái
// dấu / thừa đằng trước làm fs không mở được file.
const HERE = import.meta.dirname ?? path.dirname(fileURLToPath(import.meta.url));
const ENV_FILE = path.join(HERE, ".env");
if (fs.existsSync(ENV_FILE)) {
  const tuFile = {};
  for (const line of fs.readFileSync(ENV_FILE, "utf8").split(/\r?\n/)) {
    const m = /^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$/.exec(line);
    if (!m || line.trim().startsWith("#")) continue;
    const val = m[2].trim()
      // Bỏ nháy bao ngoài — dán từ Dashboard hay dính thêm nháy hoặc dấu cách
      // vô hình, mà secret lệch một ký tự là 401.
      .replace(/^(['"])(.*)\1$/, "$2")
      // Bỏ ngoặc nhọn bao ngoài: hướng dẫn viết "BRIDGE_SECRET=<dán giá trị>"
      // nên người ta gõ luôn cả cặp <>. Base64 không bao giờ có < hay > nên
      // cắt là an toàn. (Lỗi này xảy ra thật 27/08.)
      .replace(/^<(.*)>$/, "$1");
    // DÒNG SAU ĐÈ DÒNG TRƯỚC, và giá trị RỖNG thì bỏ qua hẳn. Bản đầu lấy
    // "dòng đầu thắng" nên `.env` chép từ `.env.example` — vốn có sẵn một dòng
    // `BRIDGE_SECRET=` trống ở trên — khoá luôn biến thành chuỗi rỗng, dòng
    // thật gõ bên dưới không bao giờ tới lượt. Im lặng và rất khó đoán.
    if (val) tuFile[m[1]] = val;
  }
  // env thật của máy vẫn thắng .env — máy chủ/CI đặt gì thì giữ nguyên.
  for (const [k, v] of Object.entries(tuFile)) {
    if (!(k in process.env)) process.env[k] = v;
  }
  console.log(`Đã nạp ${ENV_FILE} (${Object.keys(tuFile).join(", ") || "không có biến nào"})`);
}

// SRS-5.1zzzzzzz210 (chủ dự án 26/10/2026: "1 số điện thoại nhận đầu vào kí gửi 1 số điện thoại nhận đầu ra tư vấn người mua", "đặt trên VPS"):
// cùng một file chạy HAI tiến trình — `SO_NHAN` trống / "ky_gui" = số ký gửi (số cũ, giữ nguyên mọi đường dẫn / cổng cũ), "tu_van" = số tư vấn
// người mua (service `nhadat-bridge-tu-van`). Mỗi số một file phiên, một cổng QR / gửi, một dòng `bridge_dang_nhap` (1 / 2). Tin nội bộ + nhắc
// người bán chỉ đi số ký gửi: escalation-feed trả hàng việc rỗng cho số tư vấn.
const SO_NHAN = String(process.env.SO_NHAN || "").trim().toLowerCase() === "tu_van" ? "tu_van" : "ky_gui";
const LA_TU_VAN = SO_NHAN === "tu_van";
const DUOI = LA_TU_VAN ? "-tu-van" : "";

// Bộ não là lõi Python AOND (`src/aioi/server.py`, task "AOND Core" cổng 8795 trên cùng máy 146 — README; SRS-5.1zzzzzzz561: bỏ cổng 8000, app khác trên 146 cũng nghe). 18/10/2026: từng đổi
// nhầm sang chat-reply TypeScript trên Supabase; chủ dự án chốt lõi Python, bỏ lõi TypeScript.
const CHAT_REPLY_URL =
  process.env.CHAT_REPLY_URL || "http://127.0.0.1:8795/chat-reply";
const ANON_KEY =
  "sb_publishable_f4wNO8jQcCDWn1QmNZQ7-g_BXDtYM3Y"; // key công khai, chỉ gọi được function

// Nói thẳng lúc khởi động thay vì để nó chết lặng ở lượt gọi đầu. Cổng
// BRIDGE_SECRET bật ở phía server rồi mà bridge không có secret thì mọi request
// đều 401/403 — không có tin nào tới khách, mà terminal chỉ hiện một dòng
// "bridge secret sai" giữa đống log khác.
if (!process.env.BRIDGE_SECRET) {
  console.log(
    "⚠ CHƯA CÓ BRIDGE_SECRET. Cổng FR-151 đang bật trên Supabase nên bridge sẽ\n" +
    "  bị chặn 401/403 ở MỌI lượt gọi. Cách sửa (làm một lần):\n" +
    `  1. Supabase Dashboard → Project Settings → Vault → copy giá trị BRIDGE_SECRET\n` +
    `  2. Trong file ${ENV_FILE}, điền vào dòng BRIDGE_SECRET= giá trị vừa copy.\n` +
    "     Dán TRẦN, không ngoặc nhọn, không nháy. Ví dụ đúng:\n" +
    "       BRIDGE_SECRET=aB3xY9...=\n" +
    "  3. Chạy lại `node index.mjs`. (File .env đã nằm trong .gitignore.)",
  );
}

// FR-203: báo trạng thái đăng nhập acc clone (kèm ảnh QR khi chờ quét) lên
// /admin qua escalation-feed. Đặt TRƯỚC khối đăng nhập vì callback QR chạy
// ngay trong lúc đăng nhập — các hằng khai báo phía dưới lúc đó chưa tồn tại.
// KHÔNG BAO GIỜ ném: mất mạng thì vẫn còn link http tạm + qr.png như cũ.
const FEED_URL_DN =
  "https://rqxmmqmctpklqcmbfxuj.supabase.co/functions/v1/escalation-feed";
async function baoDangNhap(trang_thai, qr_png = null, ghi_chu = null) {
  // Giờ SỰ KIỆN, chụp trước khi gửi: server xếp các lệnh theo giờ này chứ không
  // theo giờ request tới — hai lệnh gửi sát nhau có thể tới ngược thứ tự.
  const luc = new Date().toISOString();
  try {
    await fetch(FEED_URL_DN, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${ANON_KEY}`,
        "Content-Type": "application/json",
        ...(process.env.BRIDGE_SECRET ? { "x-bridge-secret": process.env.BRIDGE_SECRET } : {}),
      },
      body: JSON.stringify({ action: "qr", trang_thai, qr_png, ghi_chu, luc, so_nhan: SO_NHAN }),
      signal: AbortSignal.timeout(10_000),
    });
  } catch { /* còn đường http tạm + qr.png */ }
}

// Bám theo thư mục của script, không theo cwd: chạy từ gốc repo cũng phải tìm
// ra đúng session cũ, đừng bắt quét QR lại vô cớ.
const SESSION_FILE = path.join(HERE, `zalo-session${DUOI}.json`);

const { Zalo, ThreadType } = zca;
// SRS-5.1zzzzzzz177 (25/10/2026): zca-js ≥ 2.0 bắt buộc `imageMetadataGetter` khi gửi ảnh theo đường dẫn file — thiếu thì MỌI tấm hỏng
// ("Missing imageMetadataGetter", sổ lỗi 23–24/10 ×9) trong khi lõi vẫn nói "ảnh em gửi ngay sau tin này". Đọc tay JPEG / PNG / GIF /
// WebP (kich-thuoc-anh.mjs), không thêm thư viện; không đọc ra thì gửi 0×0 (zca-js chỉ cần số). zca-js ghim 2.2.0 (CLAUDE.md §6.1).
async function imageMetadataGetter(filePath) {
  const data = await fs.promises.readFile(filePath);
  const kt = kichThuocAnh(data) || { width: 0, height: 0 };
  return { width: kt.width, height: kt.height, size: data.length };
}
// SRS-5.1zzzzzzz555 (audit chat Zalo P1-1): bật selfListen — thiếu cờ này zca-js bỏ mọi tin acc tự gửi, nhánh "người thật vào cuộc" (FR-141) chưa từng chạy.
const zalo = new Zalo({ imageMetadataGetter, selfListen: true });
let api;
// SRS-5.1zzzzzzz543 (audit ECC P2-3): khởi động lúc mạng chưa lên (máy vừa reboot, DNS chưa chạy) thì `zalo.login` ném lỗi MẠNG — bản trước
// coi mọi lỗi là "session hết hạn" và vào luồng QR chờ người quét, dù phiên vẫn sống. Nay lỗi mạng / Zalo trả HTTP lỗi lúc lấy thông tin
// đăng nhập → thoát mã 1, vòng `svc_nhadat_bridge.cmd` bật lại sau 10 s với phiên cũ. Lỗi khác (phiên chết thật: Zalo trả dữ liệu rỗng →
// "Đăng nhập thất bại") vẫn vào QR như cũ — không nhận ra lỗi thì rơi về hành vi cũ, không kẹt vòng khởi động lại.
const laLoiMangKhiDangNhap = (e) => {
  const ma = String(e?.cause?.code ?? e?.code ?? "");
  return /^(ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENETUNREACH|EHOSTUNREACH|UND_ERR_)/.test(ma)
    || e?.name === "TimeoutError" || /fetch failed|Failed to fetch login info:/i.test(String(e?.message ?? ""));
};
if (fs.existsSync(SESSION_FILE)) {
  try {
    api = await zalo.login(JSON.parse(fs.readFileSync(SESSION_FILE, "utf8")));
    console.log("Đăng nhập lại bằng session đã lưu.");
  } catch (e) {
    if (laLoiMangKhiDangNhap(e)) {
      console.log(`Đăng nhập lỗi mạng (${e?.cause?.code ?? e?.message ?? e}) — phiên vẫn giữ, thoát để vòng khởi động thử lại.`);
      process.exit(1);
    }
    console.log(`Session cũ hết hạn (${e?.message ?? e}) — quét QR lại.`);
  }
}
if (!api) {
  // Ảnh QR đi ra bằng HAI đường: file qr.png cạnh index.mjs, và một http server
  // tạm (cổng QR_PORT, mặc định 8787) ở đường dẫn có token ngẫu nhiên — chỉ ai
  // đọc được log mới biết link, và server đóng ngay khi đăng nhập xong. Chạy
  // dưới systemd thì link nằm trong `journalctl -u nhadat-bridge`, không cần
  // tmux. Tên sự kiện lấy từ enum của zca-js, có số dự phòng nếu bản mới
  // không export enum (0 = sinh QR, 1 = hết hạn, 2 = đã quét, 3 = từ chối).
  const EV = zca.LoginQRCallbackEventType ?? {};
  const QR_FILE = path.join(HERE, `qr${DUOI}.png`);
  const QR_PORT = Number(process.env.QR_PORT || (LA_TU_VAN ? 8788 : 8787));
  const token = crypto.randomBytes(6).toString("hex");
  const ipMay = () =>
    Object.values(os.networkInterfaces()).flat()
      .find((i) => i && i.family === "IPv4" && !i.internal)?.address ?? "<IP máy này>";
  let qrPng = null;
  let qrServer = null;
  const dongQr = () => {
    try { qrServer?.close(); } catch { /* đã đóng */ }
    qrServer = null;
    try { fs.unlinkSync(QR_FILE); } catch { /* không có file */ }
  };
  api = await zalo.loginQR({ qrPath: QR_FILE }, (ev) => {
    const type = ev?.type;
    if (type === (EV.QRCodeGenerated ?? 0) && ev?.data?.image) {
      qrPng = Buffer.from(String(ev.data.image).replace(/^data:image\/png;base64,/, ""), "base64");
      try { fs.writeFileSync(QR_FILE, qrPng); } catch { /* đĩa chỉ đọc thì còn đường http */ }
      // FR-203: đẩy ảnh lên /admin — quét ngay trên CRM.
      void baoDangNhap("cho_quet", `data:image/png;base64,${qrPng.toString("base64")}`);
      if (!qrServer) {
        qrServer = http.createServer((req, res) => {
          if (req.url === `/qr-${token}.png` && qrPng) {
            res.writeHead(200, { "Content-Type": "image/png", "Cache-Control": "no-store" });
            res.end(qrPng);
          } else {
            res.writeHead(404);
            res.end();
          }
        });
        qrServer.on("error", (e) =>
          console.log(`Không mở được cổng ${QR_PORT} (${e.message}) — tải file ${QR_FILE} về máy mà quét.`));
        qrServer.listen(QR_PORT);
      }
      console.log(
        `\n▶ QUÉT QR bằng acc Zalo CLONE:\n` +
        `  1. Mở trên điện thoại hoặc trình duyệt:  http://${ipMay()}:${QR_PORT}/qr-${token}.png\n` +
        `     (không mở được thì mở cổng ${QR_PORT} ở Firewall của nhà cung cấp, hoặc tải ${QR_FILE} về máy)\n` +
        `  2. Zalo app → biểu tượng QR ở thanh tìm kiếm → quét ảnh đó.\n` +
        `  QR hết hạn thì bridge sinh mã mới ở cùng link — tải lại trang (hoặc xem ở /admin).`,
      );
    } else if (type === (EV.QRCodeScanned ?? 2)) {
      console.log("Đã quét — xác nhận đăng nhập trên điện thoại.");
      void baoDangNhap("da_quet");
    } else if (type === (EV.QRCodeExpired ?? 1)) {
      // zca-js 2.x KHÔNG tự sinh mã mới khi mình có callback: nó chỉ gọi
      // callback kèm `actions.retry`. Bản trước in "đang sinh mã mới" rồi đứng
      // im mãi — ai mở link sau 100 giây là gặp mã chết (đọc
      // dist/apis/loginQR.js bản 2.1.2 trên VPS, 11/09).
      console.log("QR hết hạn, sinh mã mới…");
      // BÁO XONG rồi mới sinh mã mới. Bắn song song thì hai lệnh chạy đua: 11/09
      // 09:27 mã mới lên DB lúc :26.7, rồi lệnh "het_han" (gửi TRƯỚC, tới SAU)
      // lúc :27.9 xoá mất ảnh — /admin trống QR suốt 100 giây tới lượt sau.
      void baoDangNhap("het_han", null, "mã QR hết hạn, đang sinh mã mới")
        .finally(() => ev?.actions?.retry?.());
    } else if (type === (EV.QRCodeDeclined ?? 3)) {
      console.log("Điện thoại từ chối đăng nhập — sinh QR mới.");
      void baoDangNhap("tu_choi").finally(() => ev?.actions?.retry?.());
    }
  });
  dongQr();
  try {
    fs.writeFileSync(SESSION_FILE, JSON.stringify(api.getContext?.() ?? {}));
  } catch { /* zca-js đổi API thì bỏ qua, chỉ mất tính năng nhớ session */ }
}
await baoDangNhap("dang_nhap");
console.log("Bridge sẵn sàng — nhắn thử vào acc clone từ một acc khác.");

// Header gửi escalation-feed trên Supabase: BRIDGE_SECRET (FR-151) đặt ở CẢ hai nơi
// (Vault của Supabase + env máy chạy bridge) là feed chỉ nhận request từ bridge.
const feedHeaders = {
  Authorization: `Bearer ${ANON_KEY}`,
  "Content-Type": "application/json",
  ...(process.env.BRIDGE_SECRET ? { "x-bridge-secret": process.env.BRIDGE_SECRET } : {}),
};

// SRS-5.1zzzzzzz400 (audit N3 + C5): chặng bridge ↔ lõi dùng khoá RIÊNG `AIOI_NOI_BO_KEY`
// (cùng giá trị trong .env của lõi và .env của bridge). Lõi từ chối mọi request không
// có khoá; bridge /send cũng vậy. BRIDGE_SECRET không còn đi tới lõi — trước đây ai
// chiếm cổng của lõi lúc lõi khởi động lại là lấy được khoá mở escalation-feed.
// Khoá nội bộ cũng KHÔNG gửi lên Supabase (feedHeaders ở trên không có nó).
const NOI_BO_KEY = String(process.env.AIOI_NOI_BO_KEY || "").trim();
if (!NOI_BO_KEY) {
  console.error("⚠️ Thiếu AIOI_NOI_BO_KEY trong bot/bridge-zca/.env — lõi sẽ trả 503, /send từ chối mọi tin chủ động.");
}
const brainHeaders = {
  "Content-Type": "application/json",
  ...(NOI_BO_KEY ? { "x-noi-bo-key": NOI_BO_KEY } : {}),
};
const dungKhoaNoiBo = (v) => {
  if (!NOI_BO_KEY || typeof v !== "string") return false;
  const a = Buffer.from(v.trim()), b = Buffer.from(NOI_BO_KEY);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
};

// FR-141: phân biệt tin bot vừa gửi vs NGƯỜI THẬT gõ tay trên acc clone —
// nhớ ~80 tin bot gửi gần nhất (10 phút); tin đi ra không nằm trong đó = người thật.
// SRS-5.1zzzzzzz555 (audit chat Zalo P1-1): so chữ đã chuẩn hoá (NFC, khoảng trắng / xuống dòng) và msgId Zalo trả khi gửi — bật selfListen mà
// nhận nhầm tin bot thành tin người thật thì bot tự nhường sân 30 phút.
const botSent = [];
const botMsgIds = new Map();
const chuanTin = (t) => String(t ?? "").normalize("NFC").replace(/\s+/g, " ").trim();
const rememberSent = (t) => {
  botSent.push({ t: chuanTin(t), at: Date.now() });
  if (botSent.length > 300) botSent.shift();
};
const rememberMsgId = (res) => {
  const id = res?.message?.msgId;
  if (id == null) return;
  botMsgIds.set(String(id), Date.now());
  if (botMsgIds.size > 300) botMsgIds.delete(botMsgIds.keys().next().value);
};
const wasBotSent = (t, msgId) =>
  (msgId != null && botMsgIds.has(String(msgId))) ||
  botSent.some((b) => b.t === chuanTin(t) && Date.now() - b.at < 10 * 60e3);
const CHO_XET_TIN_MINH_MS = 2000;   // tin vọng lại có thể tới trước khi lượt gửi trả msgId

// undici chỉ ném "fetch failed"; mã lỗi thật (ENOTFOUND/ECONNRESET/UND_ERR_*,
// lỗi chứng thư TLS…) nằm ở e.cause — không in ra thì không cách nào chẩn đoán.
const errDetail = (e) => {
  const c = e?.cause;
  const code = c?.code ?? c?.errno ?? c?.name;
  return [e?.message ?? String(e), code, c?.message !== e?.message ? c?.message : null]
    .filter(Boolean).join(" · ");
};

const FEED_URL = FEED_URL_DN;

// FR-152: đẩy lỗi lên sổ chung `bot_errors` (xem ở /admin). console.error chỉ
// sống trong cửa sổ terminal đang mở — đóng cửa sổ là mất, mà bridge thì chạy
// nền hàng tuần. Dùng luôn cổng escalation-feed đã có secret, khỏi mở cửa mới.
// KHÔNG BAO GIỜ ném: mọi nơi gọi hàm này đều đang trong catch.
async function ghiLoi(source, detail) {
  console.error(`${source}:`, detail);
  try {
    await fetch(FEED_URL, {
      method: "POST",
      headers: feedHeaders,
      body: JSON.stringify({ action: "log", source: LA_TU_VAN ? `tư vấn ${source}` : source, detail: String(detail), so_nhan: SO_NHAN }),
      signal: AbortSignal.timeout(10_000),   // SRS-5.1zzzzzzz561: nơi gọi có await (cả `phienChet`) — mạng treo không được giữ bridge
    });
  } catch { /* mất mạng thì thôi, đừng làm hỏng thêm luồng đang lỗi */ }
}

// FR-203: PHIÊN ZALO CHẾT — cookie `zpw_sek` hết hiệu lực (Zalo đá phiên khi
// acc đăng nhập nơi khác, hoặc để lâu). Bản trước cứ thế gửi: mỗi phút một
// dòng lỗi cho từng việc, từ chiều 10/09 tới sáng 11/09, mà không có gì nói
// ra "phải quét QR lại". Nay: cất phiên chết sang bên, báo /admin, thoát —
// systemd (Restart=always) dựng lại, không còn phiên thì vào luồng QR và ảnh
// QR hiện trên /admin. Cất sang bên chứ không xoá: còn soi được; lượt QR sau
// ghi file phiên mới.
let dangThoat = false;
async function phienChet(lyDo) {
  if (dangThoat) return;
  dangThoat = true;
  console.log(`Phiên Zalo chết (${lyDo}) — bỏ phiên, khởi động lại để quét QR.`);
  try { fs.renameSync(SESSION_FILE, path.join(HERE, `zalo-session${DUOI}.het-han.json`)); } catch { /* không có file */ }
  await baoDangNhap("het_han", null, String(lyDo).slice(0, 200));
  await ghiLoi("phien zalo", `phiên chết: ${lyDo} — quét QR lại ở /admin`);
  process.exit(1);
}
const laPhienChet = (e) => /zpw_sek/i.test(errDetail(e));

// Mạng nhà/VPS rớt vài giây là chuyện thường: hết giờ thì thử lại 1 lần trước
// khi kêu lỗi, để một cú nghẽn không làm mất luôn lượt trả lời khách.
//
// HẠN CHỜ PHẢI DÀI HƠN VIỆC PHÍA SERVER, nếu không là tự đá vào chân mình.
// Bản trước để cứng 20 giây cho MỌI lượt gọi. Nhưng lượt gọi bộ não có kèm
// gọi model với prompt to (giọng + luật + từ điển lóng + ví dụ + kho tin), chậm
// hơn 20 giây là chuyện thường. Khi đó: client cắt ngang → thử lại → lượt thử
// lại đụng đúng lượt đầu vẫn đang chạy nên nhận `in_flight` → rơi vào vòng chờ
// 3 lần × 5 giây. Cộng dồn xấu nhất là KHOẢNG BA PHÚT khách ngồi nhìn màn hình
// trống, trong khi server đã trả lời xong từ giây thứ 25.
// Nay tách hạn chờ theo loại việc: lượt gọi bộ não được 90 giây (đủ cho model),
// còn lượt hỏi-lại và lượt ghi sổ chỉ 10 giây vì chúng trả về ngay.
//
// 19/10/2026 (SRS-5.1zzzzzzz76): lõi đang khởi động lại (cài code) thì cổng lõi TỪ CHỐI kết nối vài giây đến vài chục giây — một lần
// thử lại sau 1,5 giây không đủ, tin khách rơi mất (ca 15:29 "diện tích đất, diện tích sàn là 240m" không được trả lời). Kết nối bị
// từ chối nghĩa là request CHƯA tới lõi nên gửi lại an toàn: thử tới khoảng một phút. Hết giờ chờ thì vẫn chỉ thử lại một lần như cũ
// (lõi có thể đang chạy lượt đó).
const CHO_LOI_KHOI_DONG = [2_000, 4_000, 8_000, 15_000, 30_000];
const laTuChoiKetNoi = (e) => e?.cause?.code === "ECONNREFUSED";
// SRS-5.1zzzzzzz561: app khác giữ cổng của lõi (404 / 405 / không phải JSON), hay lõi bị tắt giữa lượt (socket đóng khi chưa có phản hồi) = lõi
// chưa lên → chờ như ECONNREFUSED. Gửi lại không trả lời trùng: lượt cũ chưa có lời; lõi còn sống thì sổ msg_id trả `in_flight`.
const laLoiChuaLen = (e) => laTuChoiKetNoi(e) || e?.chuaLen === true ||
  /^(ECONNRESET|EPIPE|UND_ERR_SOCKET|HPE_|HTTPParserError)/.test(String(e?.cause?.code ?? e?.cause?.name ?? ""));
const docLoi = async (res) => {
  const than = await res.text();
  let json;
  try { json = JSON.parse(than); } catch { /* không phải JSON */ }
  if (res.status === 404 || res.status === 405 || (json === undefined && res.status < 500)) {
    throw Object.assign(new Error(`Cổng lõi trả ${res.status} không phải của lõi: ${than.slice(0, 80)}`), { chuaLen: true });
  }
  return { than, json };
};

async function postJson(url, headers, payload, hanCho = 20_000) {
  let last;
  let lanTuChoi = 0;
  const laLoi = String(url).endsWith("/chat-reply");
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const res = await fetch(url, {
        method: "POST", headers, body: JSON.stringify(payload),
        signal: AbortSignal.timeout(hanCho),
      });
      if (!laLoi) return await res.json();
      const { than, json } = await docLoi(res);
      // SRS-5.1zzzzzzz400: lõi từ chối vì khoá nội bộ (thiếu / lệch giữa hai .env) → ném lỗi rõ ràng thay vì
      // coi {"detail": …} là một câu trả lời rỗng rồi im lặng.
      if (res.status === 401 || res.status === 503) {
        throw new Error(`Lõi từ chối ${res.status} — kiểm AIOI_NOI_BO_KEY hai .env có trùng không`);
      }
      // SRS-5.1zzzzzzz543 (audit ECC P2-1): lõi trả 500 / 422 (hỏng ngoài engine) thì bản trước đọc `{"detail": …}` như một câu trả lời rỗng →
      // khách im, sổ lỗi trống. Nay ném: thử lại một lần như lỗi mạng, hụt nữa thì nơi gọi ghi sổ ("xử lý tin gom", "mark_sent"…).
      if (!res.ok) throw new Error(`Lõi trả ${res.status}: ${than.slice(0, 200)}`);
      return json;
    } catch (e) {
      last = e;
      if ((laLoi ? laLoiChuaLen(e) : laTuChoiKetNoi(e)) && lanTuChoi < CHO_LOI_KHOI_DONG.length) {
        console.warn(`[Bridge] Lõi chưa nhận kết nối (${e?.cause?.code ?? e.message}) — chờ ${CHO_LOI_KHOI_DONG[lanTuChoi] / 1000}s rồi gửi lại`);
        await new Promise((r) => setTimeout(r, CHO_LOI_KHOI_DONG[lanTuChoi++]));
        attempt--;
        continue;
      }
      if (attempt === 0) await new Promise((r) => setTimeout(r, 1500));
    }
  }
  throw last;
}

const HAN_CHO_BO_NAO = 90_000; // lượt gọi có kèm model
const HAN_CHO_NGAN = 10_000;   // hỏi lại / ghi sổ — trả về ngay

// G?i m?t tin (k?m ?nh n?u b? n?o tr? v?) ? d?ng chung cho tin nh?n v? reaction
const userProfileCache = new Map();
// SRS-5.1zzzzzzz163: giới tính trên hồ sơ Zalo ("nam" / "nu") — gợi ý gọi khách anh / chị từ câu chào đầu; không có thì không gửi.
const userGenderCache = new Map();
async function layTenZalo(tid) {
  if (userProfileCache.has(tid)) return userProfileCache.get(tid);
  try {
    const res = await api.getUserInfo(String(tid));
    const p = res?.changed_profiles?.[tid] || res?.unchanged_profiles?.[tid];
    const ten = p?.displayName || p?.zaloName || "";
    // Ghi GIÁ TRỊ THÔ (chỉ con số / null, không dữ liệu khác) để biết Zalo trả gì cho tài khoản ẩn giới tính — chưa kiểm được (SRS-5.1zzzzzzz164).
    console.log(`[Bridge] hồ sơ Zalo ${tid}: gender=${JSON.stringify(p?.gender ?? null)}`);
    if (p?.gender === 0 || p?.gender === 1) userGenderCache.set(tid, p.gender === 1 ? "nu" : "nam");
    if (ten) {
      userProfileCache.set(tid, ten);
      return ten;
    }
  } catch (e) {
    console.warn(`[Bridge] Kh?ng l?y ???c t?n Zalo ${tid}:`, e?.message);
  }
  return "";
}

// Trạng thái "đang soạn" của Zalo (zca-js `sendTypingEvent`) tắt sau vài giây nên nhắc lại mỗi 4 giây tới khi có lời. Hỏng thì
// chỉ ghi sổ lỗi LẦN ĐẦU của tiến trình — đây là tô điểm, không chặn lượt trả lời, ghi mỗi 4 giây là thành tiếng ồn.
const NHAC_DANG_SOAN_MS = 4000;
let daGhiLoiDangSoan = false;
function batDangSoan(threadId) {
  if (typeof api.sendTypingEvent !== "function") return () => {};
  const go = () =>
    api.sendTypingEvent(String(threadId), ThreadType.User).catch(async (e) => {
      if (daGhiLoiDangSoan) return;
      daGhiLoiDangSoan = true;
      await ghiLoi("đang soạn", errDetail(e));
    });
  go();
  const t = setInterval(go, NHAC_DANG_SOAN_MS);
  return () => clearInterval(t);
}

// SRS-5.1zzzzzzz163: thả tim lên tin khách (lời chào / duyệt tin / "ok" / vừa cho địa chỉ — lõi trả `tha_tim`). zca-js addReaction cần cả
// msgId lẫn cliMsgId của tin; thiếu thì thôi. Là tô điểm: hỏng chỉ ghi sổ LẦN ĐẦU của tiến trình, không chặn lượt trả lời.
let daGhiLoiThaTim = false;
async function thaTim(threadId, dich) {
  if (!dich?.msgId || !dich?.cliMsgId) return;
  try {
    if (typeof api.addReaction !== "function" || !zca.Reactions?.HEART) return;
    await api.addReaction(zca.Reactions.HEART, {
      data: { msgId: String(dich.msgId), cliMsgId: String(dich.cliMsgId) },
      threadId: String(threadId),
      type: ThreadType.User,
    });
  } catch (e) {
    if (daGhiLoiThaTim) return;
    daGhiLoiThaTim = true;
    await ghiLoi("thả tim", errDetail(e));
  }
}

// SRS-5.1zzzzzzz543 (audit ECC P2-2): một bong bóng gửi hụt (Zalo nghẽn một nhịp) thì bản trước ném luôn — các bong bóng sau và ảnh mất,
// khách cầm nửa câu trả lời. Nay thử lại MỘT lần sau 1,5 s; phiên chết (`zpw_sek`) thì ném ngay để `phienChet` lo. Lần thử lại có thể làm
// khách nhận trùng một bong bóng nếu lần đầu thật ra đã tới — chấp nhận, nhẹ hơn mất nửa lời.
const CHO_GUI_LAI_BONG_BONG_MS = 1500;
async function guiBongBong(bubble, threadId) {
  try {
    rememberMsgId(await api.sendMessage(bubble, String(threadId), ThreadType.User));
  } catch (e) {
    if (laPhienChet(e)) throw e;
    console.warn(`[Bridge] gửi bong bóng hụt (${errDetail(e)}) — thử lại một lần`);
    await new Promise((r) => setTimeout(r, CHO_GUI_LAI_BONG_BONG_MS));
    rememberMsgId(await api.sendMessage(bubble, String(threadId), ThreadType.User));
  }
}

async function handleIncoming(threadId, text, imageUrls, msgId, tep, sticker, cliMsgId, quote, suKien) {
  const imgList = Array.isArray(imageUrls) ? imageUrls : (imageUrls ? [imageUrls] : []);
  const imgDesc = imgList.length > 1 ? `[${imgList.length} ?nh]` : (imgList.length === 1 ? "[?nh]" : "");
  console.log(`? [${threadId}] ${text || (tep ? `[file ${tep.ten ?? ""}]` : (imgDesc || "[tin nh?n]"))}`);
  const zaloName = await layTenZalo(String(threadId));
  const payload = {
    external_user_id: String(threadId),
    sender_name: zaloName || undefined,
    user_name: zaloName || undefined,
    text: typeof text === "string" ? text : "",
    image_urls: imgList,
    image_url: imgList[0] || null,
    // SRS-5.1zzj (05/10/2026): file (PDF / CSV / XLSX) ng??i b?n g?i qua Zalo c? nh?n ? b? n?o t?i v? v? ??c.
    file_url: tep?.url,
    file_name: tep?.ten,
    // SRS-5.1zzzzzzz122 (22/10/2026): link ảnh sticker để bộ não ĐỌC nghĩa (khách gửi sticker "HI!" = lời chào).
    sticker_url: sticker?.url,
    sticker_text: sticker?.text,
    // SRS-5.1zzzzzzz270 (chủ dự án 29/10: "người ta bấm nút trả lời thì bot có đọc chính xác hơn dc ko"): khách bấm "Trả lời" một tin trên
    // Zalo → zca-js để nội dung tin được trích ở `message.data.quote.msg`; chuyển cho lõi để biết khách đang đáp tin nào.
    quote_text: quote || undefined,
    // SRS-5.1zzzzzzz364: loại sự kiện ("reaction" = khách thả cảm xúc) — lõi quyết có trả lời không theo loại, không đọc chữ.
    su_kien: suKien || undefined,
    gioi_tinh: userGenderCache.get(String(threadId)),
    msg_id: msgId,
    channel: "zalo_personal_test",
    // SRS-5.1zzzzzzz210: lõi đặt vai mặc định theo số khách nhắn tới và gửi tin chủ động về đúng số đó.
    so_nhan: SO_NHAN,
  };

  // 20/10/2026 (đánh giá UX: lượt bot 9–25 giây im lặng, khách tưởng treo): hiện "đang soạn" từ lúc gửi bộ não tới lúc có lời.
  const tatDangSoan = batDangSoan(threadId);
  let out;
  try {
    out = await postJson(CHAT_REPLY_URL, brainHeaders, payload, HAN_CHO_BO_NAO);
    // FR-162: in_flight = một bản sao của CÙNG tin này đang được xử lý — thường
    // là chính lượt đầu của postJson bị timeout 20s nên lượt thử lại chạm mặt nó.
    // Đừng bỏ đi tay không: chờ rồi hỏi lại, lượt kia xong là
    // server PHÁT LẠI câu trả lời đã lưu trong sổ — không gọi model lần hai.
    // SRS-5.1zzzzzzz529 (20/11): lõi Python nay trả in_flight thật (sổ msg_id ở server.py); 3 × 5 s quá ngắn cho lượt đã
    // quá 90 s (bridge bỏ đi tay không, câu trả lời của lượt đầu không ai nhận) → chờ tới 12 × 5 s.
    for (let i = 0; i < 12 && out?.in_flight; i++) {
      await new Promise((r) => setTimeout(r, 5000));
      out = await postJson(CHAT_REPLY_URL, brainHeaders, payload, HAN_CHO_NGAN);
    }
  } finally {
    tatDangSoan();
  }
  // SRS-5.1zzzzzzz541 (audit ECC P1-8): hết 12 × 5 s mà lõi vẫn chạy lượt này — bản trước bỏ đi im lặng (`bubbles = []`, không ghi sổ):
  // khách không nhận gì, lời lõi viết xong nằm trong sổ msg_id không ai lấy. Nay ghi sổ rồi chờ tiếp (tắt "đang soạn") tới 5 phút, mỗi
  // 15 s hỏi lại — lõi xong là phát lại lời đã lưu (`replayed`), khách nhận lời muộn thay vì mất hẳn.
  if (out?.in_flight) {
    await ghiLoi("chat-reply chậm", `${msgId}: lượt quá ~150 s, lõi vẫn chạy — chờ thêm tới 5 phút`);
    for (let i = 0; i < 20 && out?.in_flight; i++) {
      await new Promise((r) => setTimeout(r, 15_000));
      out = await postJson(CHAT_REPLY_URL, brainHeaders, payload, HAN_CHO_NGAN).catch(() => out);
    }
    if (out?.in_flight) return await ghiLoi("chat-reply chậm", `${msgId}: quá ~7 phút vẫn chưa có lời — bỏ lượt này`);
  }
  const { reply, replies, photos, error, replayed, already_sent } = out ?? {};
  if (error) return await ghiLoi("chat-reply", error);

  // FR-162: cùng `msg_id` giao lần hai VÀ lần trước đã gửi đủ → im.
  // `zalo-webhook` kiểm đúng cặp cờ này từ lâu, bridge thì không — nên riêng
  // kênh acc clone, một tin giao trùng là khách nhận lại y nguyên loạt bong
  // bóng. Chạm được thật: hai lượt thả tim trên cùng một tin đều quy về
  // `react-<tid>-<gMsgID>`, tức CÙNG một msg_id.
  if (replayed && already_sent) {
    console.log(`↩ [${threadId}] ${msgId} đã trả lời và đã gửi xong — bỏ bản trùng`);
    return;
  }

  if (out?.tha_tim) await thaTim(threadId, { msgId, cliMsgId });

  const bubbles = Array.isArray(replies) && replies.length ? replies : reply ? [reply] : [];

  // Quyết định 25/08: KHÔNG delay nhân tạo — bong bóng đầu đi ngay lập tức,
  // giữa các bong bóng chỉ chừa 300ms cho Zalo giao đúng thứ tự.
  // SRS-5.1zzm (05/10/2026): bộ não trả `nhip_go[]` khi `app_config.nhip_go = bat` → nghỉ "đang gõ" theo độ dài tin trước;
  // không có thì 300 ms như cũ. Bridge không tự tính nhịp — cùng một nhịp với webhook OA.
  const nhipGo = Array.isArray(out?.nhip_go) ? out.nhip_go.map((x) => Math.min(3000, Math.max(0, Number(x) || 0))) : [];
  let daGui = 0;
  try {
    for (const [i, bubble] of bubbles.entries()) {
      if (i > 0) await new Promise((r) => setTimeout(r, nhipGo[i] ?? 300));
      rememberSent(bubble);
      await guiBongBong(bubble, threadId);
      daGui = i + 1;
      console.log(`→ ${bubble.slice(0, 80)}…`);
    }
  } finally {
    // Ghi vào sổ là ĐÃ GỬI. Không có bước này thì `already_sent` bên trên vĩnh
    // viễn false và cái cổng vừa thêm là chữ chết: bridge không cầm service key
    // nên phải nhờ `chat-reply` ghi hộ (cửa `mark_sent`, cùng bí mật cổng).
    // Đặt trong `finally` để tin gửi hụt GIỮA CHỪNG cũng kịp ghi được đã đi tới
    // đâu — ném ra mà không ghi thì sổ nói "chưa gửi gì" trong khi khách đã cầm
    // ba bong bóng đầu.
    // Hạn còn lại, biết mà chưa vá: bridge chưa TIẾP TỤC từ `sent_bubbles`, nên
    // gửi hụt giữa chừng rồi giao lại vẫn phát từ bong bóng đầu. Muốn hết thì
    // `claim_inbound` phải trả thêm `sent_bubbles` — đổi chữ ký hàm DB, để dịp
    // khác chứ không nhét vào bản vá này.
    if (msgId && bubbles.length) {
      try {
        await postJson(CHAT_REPLY_URL, brainHeaders, {
          external_user_id: String(threadId),   // SRS-5.1zzzzzzz561: sổ msg_id của lõi theo `uid|msg_id` — thiếu uid thì không bao giờ `already_sent`
          mark_sent: msgId, sent_bubbles: daGui, done: daGui === bubbles.length,
        }, HAN_CHO_NGAN);
      } catch (e) {
        await ghiLoi("mark_sent", errDetail(e));
      }
    }
  }

  // FR-143: đính kèm hình thật (URL chính chủ gửi, bộ não chọn) — tải về file
  // tạm rồi gửi như ảnh đính kèm; lỗi một tấm thì bỏ qua tấm đó.
  await guiAnhQuaUrl(threadId, Array.isArray(photos) ? photos : []);   // SRS-5.1zzzzzzz280: mọi ảnh một lần

  // SRS-5.1zzzzzzz26 (18/10/2026): bỏ lượt POST `sync_turn` gửi sau mỗi lượt — chat-reply đã ghi lời khách và lời bot vào
  // `messages` ngay trong lượt chính, lượt đồng bộ thêm làm mỗi câu bot nằm hai lần trong sổ hội thoại (CRM + lịch sử model).
}


// --- BỘ ĐỆM GOM TIN NHẮN GIẬT CỤC (Debounce Buffer) ---
// Khách gõ nhiều tin ngắn liên tiếp: gom thành 1 tin trọn vẹn trước khi chuyển AI xử lý.
// SRS-5.1zzzzzzz482 (chủ dự án 13/11/2026: "đừng để nó chờ nó chậm nữa, rep càng nhanh càng tốt, gộp thì gộp kiểu thông minh hơn"): trước đây
// MỌI tin chờ cố định 2,5 s. Nay thời gian chờ theo HÌNH THỨC tin vừa tới (không đoán ý bằng từ khoá): tin trông đã trọn ý (kết bằng dấu câu
// hoặc dài từ 8 từ) đi gần như ngay; mảnh ngắn chờ thêm chút vì khách hay gõ tiếp; ảnh / tệp chờ lâu hơn vì album về từng tấm. Có trần tính
// từ tin đầu để khách gõ liên tục cũng không bị treo. Gom hụt không sao: lõi vẫn gộp tin tới lúc đang soạn (SRS-5.1zzzzzzz91 / 279).
const bufferTin = new Map();
const GOM_TRON_Y_MS = 500;
const GOM_DANG_DO_MS = 1200;
const GOM_ANH_TEP_MS = 1800;
const GOM_TOI_DA_MS = 4000;

function choGom(text, coAnhTep, batDau) {
  const t = String(text || "").trim();
  const soTu = t.split(/\s+/).filter(Boolean).length;
  const cho = coAnhTep ? GOM_ANH_TEP_MS : /[?.!…]$/.test(t) || soTu >= 8 ? GOM_TRON_Y_MS : GOM_DANG_DO_MS;
  return Math.max(0, Math.min(cho, GOM_TOI_DA_MS - (Date.now() - batDau)));
}

// SRS-5.1zzzzzzz544 (audit ECC chat Zalo P1-2): TRẦN LƯỢT MỖI KHÁCH. Log 25/11 14:56–15:56: một tài khoản bot khác nhắn 54 tin / 60 phút (41 lần
// cùng một câu chào), bot đáp ~57 bong bóng — hai bot nói với nhau vô hạn (rủi ro Zalo khoá acc, tốn model), lõi chỉ có trần theo giờ / ngày.
// Đếm theo LƯỢT đã gom (album 10 ảnh là một lượt): quá TRAN_LUOT_CUA_SO lượt trong 10 phút, hoặc cùng một câu (chuẩn hoá) TRAN_LAP_CUNG_CAU lần
// → ngừng chuyển tin khách đó NGHI_KHI_VUOT_MS, ghi sổ lỗi một lần. Người thật hiếm khi gõ 20 lượt / 10 phút hay lặp y một câu 5 lần.
const CUA_SO_LUOT_MS = 10 * 60 * 1000;
const TRAN_LUOT_CUA_SO = 20;
const TRAN_LAP_CUNG_CAU = 5;
const NGHI_KHI_VUOT_MS = 30 * 60 * 1000;
// SRS-5.1zzzzzzz545 (rà lại 544): chỉ đếm lặp với CHỮ khách gõ — chuỗi giữ chỗ của bridge ("[Khách gửi tin nhắn thoại/ghi âm]", "[khách gửi
// sticker]") giống nhau dù là tin khác nhau, câu ngắn ("ok", "dạ", "vâng") người thật hay lặp; lượt kèm ảnh / tệp / sticker cũng không đếm lặp.
const LAP_TOI_THIEU_KY_TU = 15;
// Tid miễn trần (admin / máy thử), phẩy ngăn cách — đặt trong .env của bridge.
const MIEN_TRAN = new Set(String(process.env.BRIDGE_MIEN_TRAN || "").split(",").map((x) => x.trim()).filter(Boolean));
const nhipKhach = new Map();   // tid → { moc: number[], cau: Map<câu chuẩn hoá, number[]>, nghiDen: number }

function chuanCau(t) {
  return String(t || "").normalize("NFC").toLowerCase().replace(/\s+/g, " ").trim();
}

// Trả lý do khi phải chặn ("đang nghỉ" cho các lượt sau lần chặn đầu), null khi được chuyển. `coTep`: lượt kèm ảnh / tệp / sticker.
function vuotTranLuot(tid, textGom, bayGio = Date.now(), coTep = false) {
  if (MIEN_TRAN.has(tid)) return null;
  if (nhipKhach.size > 5000) {
    for (const [k, v] of nhipKhach) {
      if (v.nghiDen < bayGio && !v.moc.some((t) => t > bayGio - CUA_SO_LUOT_MS)) nhipKhach.delete(k);
    }
  }
  let n = nhipKhach.get(tid);
  if (!n) {
    n = { moc: [], cau: new Map(), nghiDen: 0 };
    nhipKhach.set(tid, n);
  }
  if (n.nghiDen > bayGio) return "đang nghỉ";
  const tu = bayGio - CUA_SO_LUOT_MS;
  n.moc = n.moc.filter((t) => t > tu);
  n.moc.push(bayGio);
  for (const [k, ds] of n.cau) {
    const con = ds.filter((t) => t > tu);
    if (con.length) n.cau.set(k, con); else n.cau.delete(k);
  }
  let lap = 0;
  const c = chuanCau(textGom);
  if (c && !coTep && !c.startsWith("[") && c.length >= LAP_TOI_THIEU_KY_TU) {
    const ds = n.cau.get(c) || [];
    ds.push(bayGio);
    n.cau.set(c, ds);
    lap = ds.length;
  }
  const lyDo = n.moc.length > TRAN_LUOT_CUA_SO ? `${n.moc.length} lượt trong 10 phút`
    : lap >= TRAN_LAP_CUNG_CAU ? `lặp cùng một câu ${lap} lần trong 10 phút` : null;
  if (lyDo) {
    n.nghiDen = bayGio + NGHI_KHI_VUOT_MS;
    n.moc = [];
    n.cau.clear();
  }
  return lyDo;
}

function queueIncoming(threadId, text, imageUrl, msgId, tep, sticker, cliMsgId, quote) {
  const tid = String(threadId);
  const cu = bufferTin.get(tid);
  if (cu && tep && cu.tep) {   // SRS-5.1zzzzzzz555 (audit chat Zalo P1-3): tệp thứ hai trong một lần gom — xả lượt có tệp trước (bản trước ghi đè)
    clearTimeout(cu.timer);
    bufferTin.delete(tid);
    xaTinGom(tid, cu);
  }
  const hienTai = bufferTin.get(tid) || {
    texts: [],
    imageUrls: [],
    timer: null,
    tep: null,
    sticker: null,
    lastMsgId: null,
    lastCliMsgId: null,
    quote: null,
    batDau: Date.now(),
  };
  if (text) hienTai.texts.push(text.trim());
  if (imageUrl && !hienTai.imageUrls.includes(imageUrl)) {
    hienTai.imageUrls.push(imageUrl);
  }
  if (tep) hienTai.tep = tep;
  if (sticker?.url) hienTai.sticker = sticker;
  hienTai.lastMsgId = msgId || hienTai.lastMsgId;
  hienTai.lastCliMsgId = cliMsgId || hienTai.lastCliMsgId;
  if (quote) hienTai.quote = quote;

  if (hienTai.timer) clearTimeout(hienTai.timer);

  hienTai.timer = setTimeout(() => {
    bufferTin.delete(tid);
    xaTinGom(tid, hienTai);
  }, choGom(text, Boolean(imageUrl || tep || sticker?.url), hienTai.batDau));

  bufferTin.set(tid, hienTai);
}

async function xaTinGom(tid, hienTai) {
  const textGom = hienTai.texts.filter(Boolean).join("\n");
  if (!textGom && !hienTai.imageUrls.length && !hienTai.tep) return;
  const coTep = Boolean(hienTai.imageUrls.length || hienTai.tep || hienTai.sticker?.url);
  const vuot = vuotTranLuot(tid, textGom, Date.now(), coTep);
  if (vuot) {
    console.log(`⏸️ khách [...${tid.slice(-4)}] ${vuot} — không cho bot trả lời, chỉ ghi CRM`);
    if (vuot !== "đang nghỉ") {
      await ghiLoi("tran luot khach", `khách ...${tid.slice(-4)}: ${vuot} — bot ngừng trả lời khách này ${NGHI_KHI_VUOT_MS / 60000} phút, tin vẫn ghi CRM`);
    }
    // SRS-5.1zzzzzzz545: tin lúc nghỉ vẫn sang lõi với cờ `chi_ghi_crm` — lõi chỉ ghi CRM, không gọi model (bản 544 bỏ hẳn, admin không đọc được).
    try {
      await postJson(CHAT_REPLY_URL, brainHeaders, {
        external_user_id: tid,
        text: textGom || (hienTai.tep ? "[Khách gửi tệp]" : hienTai.imageUrls.length ? `[Khách gửi ${hienTai.imageUrls.length} ảnh]` : "[Khách gửi tin nhắn]"),
        msg_id: hienTai.lastMsgId || undefined,
        channel: "zalo_personal_test",
        so_nhan: SO_NHAN,
        chi_ghi_crm: true,
        // SRS-5.1zzzzzzz561: lõi cất tệp của khách (không gọi model) — trước đây ảnh gửi lúc đang nghỉ là mất.
        ...(hienTai.imageUrls.length ? { image_urls: hienTai.imageUrls } : {}),
        ...(hienTai.tep ? { file_url: hienTai.tep.url, file_name: hienTai.tep.ten } : {}),
      }, HAN_CHO_NGAN);
    } catch (e) {
      await ghiLoi("tran luot khach ghi crm", errDetail(e));
    }
    return;
  }
  try {
    await handleIncoming(tid, textGom, hienTai.imageUrls, hienTai.lastMsgId, hienTai.tep, hienTai.sticker, hienTai.lastCliMsgId, hienTai.quote);
  } catch (e) {
    if (laPhienChet(e)) return await phienChet(errDetail(e));
    await ghiLoi("xử lý tin gom", errDetail(e));
  }
}

async function xuLyTin(message) {
  try {
    if (message.type !== ThreadType.User) return; // chỉ chat 1-1, bỏ qua nhóm

    // FR-141: tin ĐI RA từ acc clone mà không phải bot vừa gửi = admin đang
    // gõ tay → báo bộ não ghi log + nhường sân 30 phút, đừng trả lời chen ngang.
    if (message.isSelf) {
      const selfText = typeof message.data?.content === "string" ? message.data.content : "";
      if (!selfText) return;
      await new Promise((r) => setTimeout(r, CHO_XET_TIN_MINH_MS));
      if (wasBotSent(selfText, message.data?.msgId)) return;
      // Ghi hụt chỗ này KHÔNG được nuốt. Đây là tin báo "người thật đã vào
      // cuộc"; mất nó là bot không biết mà nhường sân, rồi chen ngang đúng lúc
      // cộng tác viên đang thương lượng giá với khách. Bản trước dùng
      // `.catch(() => {})` — hỏng hoàn toàn im lặng.
      try {
        await postJson(CHAT_REPLY_URL, brainHeaders, {
          external_user_id: String(message.threadId),
          text: selfText,
          human_note: true,
          msg_id: message.data?.msgId != null ? String(message.data.msgId) : undefined,   // SRS-5.1zzzzzzz555 (P1-14): gửi lại không ghi hai lần
          channel: "zalo_personal_test",
        }, HAN_CHO_BO_NAO);   // lõi đặt nhường sân ngay, phần ghi chờ lượt bot đang soạn xong
      } catch (e) {
        await ghiLoi("bao nguoi that vao cuoc", errDetail(e));
      }
      console.log(`👤 người thật nhắn [${message.threadId}] — bot nhường sân 30 phút`);
      return;
    }

    let text = message.data?.content;
    let sticker;
    let imageUrl;
    let tep; // SRS-5.1zzj: file đính kèm {url, ten}
    const msgType = String(message.data?.msgType ?? "");

    // 1. Phân tích tin nhắn Vị trí (Location / GPS / Bản đồ)
    if (/location|map/i.test(msgType) || (text && typeof text === "object" && (text.lat != null || text.latitude != null))) {
      const lat = text?.lat ?? text?.latitude;
      const lon = text?.lon ?? text?.lng ?? text?.longitude;
      const diaChi = text?.address ?? text?.title ?? text?.description ?? "";
      if (lat != null && lon != null) {
        text = `[Vị trí GPS]: ${diaChi ? diaChi + " " : ""}(tọa độ: ${lat}, ${lon})`;
      } else if (diaChi) {
        text = `[Vị trí đã chia sẻ]: ${diaChi}`;
      }
    }
    // 2. Phân tích tin nhắn Thoại (Voice / Audio)
    else if (/voice|audio/i.test(msgType) || (text && typeof text === "object" && (text.voiceUrl || (text.href && /\.(m4a|aac|mp3|wav|ogg)$/i.test(text.href))))) {
      const voiceUrl = text?.voiceUrl || text?.href || message.data?.voiceUrl || message.data?.url || (typeof text === 'string' && text.startsWith('http') ? text : '');
      console.log(`[Bridge Voice] Nhan tin nhan thoai tu ${message.threadId}: url=${voiceUrl || '(chua co link)'}`);
      text = "[Khách gửi tin nhắn thoại/ghi âm]";
      if (voiceUrl) {
        tep = { url: voiceUrl, ten: "tin_nhan_thoai.m4a" };
      }
    }
    // 3. Phân tích tệp hoặc ảnh thông thường
    else if (text && typeof text === "object") {
      if (text.href && (/file/i.test(msgType) || /\.(pdf|csv|xlsx?|docx?)$/i.test(String(text.title ?? text.fileName ?? "")))) {
        // zca-js: file chia sẻ cũng mang `href` + `title` — trước đây bị coi là ảnh, phân loại hỏng rồi rơi thành URL tạm.
        tep = { url: text.href, ten: String(text.title ?? text.fileName ?? "").slice(0, 200) || undefined };
        text = "";
      } else if (/video/i.test(msgType)) {
        // SRS-5.1zzzzzzz463 (rà loại tin 13/11): video (chat.video.msg) mang `href` nên trước đây rơi vào nhánh ảnh — lõi tải file .mp4
        // như ảnh, hỏng "loại tệp không hỗ trợ". Lõi chưa xem được video: báo đúng điều đó bằng chữ để bot trả lời thật và xin ảnh.
        const tieuDe = typeof text.title === "string" ? text.title.trim() : "";
        text = "[Khách gửi một video — hệ thống chưa xem được video, chỉ đọc được ảnh và chữ]" + (tieuDe ? "\n" + tieuDe : "");
      } else if (/recommen?ed\.user/i.test(String(text.action ?? ""))) {
        // SRS-5.1zzzzzzz463: danh thiếp Zalo (chat.recommended, action recommened.user) — trước đây đi nhánh thẻ link: lõi nhận link ảnh
        // đại diện. Gửi tên + số (nếu Zalo kèm) dạng chữ.
        let p = {};
        try { p = typeof text.params === "string" ? JSON.parse(text.params) : (text.params ?? {}); } catch { p = {}; }
        const ten = typeof text.title === "string" && text.title.trim() ? text.title.trim() : "không rõ tên";
        const sdt = String(p?.phone ?? p?.phoneNumber ?? "").trim();
        text = `[Khách gửi danh thiếp Zalo: ${ten}${sdt ? " — số " + sdt : ""}]`;
      } else if (text.href && (/recommend|link/i.test(msgType) || /link/i.test(String(text.action ?? "")))) {
        // SRS-5.1zzzzzzz460: thẻ link Zalo tự tạo khi khách dán link (msgType chat.recommended, action recommened.link) — trước đây
        // rơi vào nhánh ảnh dưới: lõi tải trang HTML như ảnh rồi trả "em chưa mở được link". Gửi dạng chữ: tiêu đề + mô tả + link,
        // lõi tự đọc trang (`Engine._doc_link_web`); trang chặn máy đọc thì vẫn còn tiêu đề / mô tả thẻ.
        text = [text.title, text.description, text.href].map((x) => (typeof x === "string" ? x.trim() : "")).filter(Boolean).join("\n");
      } else if (text.href) { // FR-134: ảnh có href
        imageUrl = text.href;
        text = text.title ?? "";
      } else if (text.catId != null || text.id != null) {
        // 18/10/2026 (SRS-5.1zzzzzzz22) — STICKER KHÔNG tự coi là ĐỒNG Ý. Lớp lỗi: mọi sticker (vui, giận, buồn, khóc)
        // đều bị gán "[sticker cảm xúc]" → khớp `EMOJI_VUI` (`\[sticker`) → `laDongY`/AGREE_RULES hiểu là
        // GẬT: chủ nhà gửi sticker bực lúc bot hỏi duyệt tin là tin tự lên kệ. zca-js KHÔNG cho sắc thái
        // sticker tin cậy được, nên gán chuỗi TRUNG TÍNH `[khách gửi sticker]` (không khớp EMOJI_VUI,
        // không khớp `laThaCamXuc`); chat-reply nhận nó bằng `laStickerTrungTinh`: không gật, không ghi vào tin. Tim / like THẬT đi
        // qua listener `reaction` riêng (bên dưới) với icon rõ ràng, vẫn là tín hiệu đồng ý như cũ.
        const stickerId = text.id;
        text = "[khách gửi sticker]";
        // SRS-5.1zzzzzzz122: lấy link ảnh sticker (zca-js getStickersDetail) cho bộ não đọc nghĩa; hụt / quá 4 giây thì thôi,
        // vẫn là chuỗi trung tính — sticker không được làm chậm hay hỏng lượt chat.
        try {
          const sid = Number(stickerId);
          if (Number.isFinite(sid) && typeof api.getStickersDetail === "function") {
            const ct = await Promise.race([api.getStickersDetail(sid), new Promise((_, rj) => setTimeout(() => rj(new Error("quá 4 giây")), 4000))]);
            const d = Array.isArray(ct) ? ct[0] : ct;
            const url = d?.stickerUrl || d?.stickerWebpUrl || d?.stickerSpriteUrl;
            if (url) sticker = { url: String(url), text: d?.text ? String(d.text).slice(0, 60) : undefined };
          }
        } catch (e) {
          console.log(`[Bridge Sticker] không lấy được chi tiết sticker: ${errDetail(e)}`);
        }
      } else {
        text = "";
      }
    }
    if ((typeof text !== "string" || !text.trim()) && !imageUrl && !tep) return;
    queueIncoming(
      message.threadId,
      text,
      imageUrl,
      message.data?.msgId ? String(message.data.msgId) : undefined,
      tep,
      sticker,
      message.data?.cliMsgId ? String(message.data.cliMsgId) : undefined,
      typeof message.data?.quote?.msg === "string" && message.data.quote.msg.trim()
        ? message.data.quote.msg.trim().slice(0, 1500) : undefined,
    );
  } catch (e) {
    if (laPhienChet(e)) return await phienChet(errDetail(e));
    await ghiLoi("xử lý tin", errDetail(e));
  }
}
api.listener.on("message", xuLyTin);

// FR-142: khách thả cảm xúc (tim/like) lên tin nhắn — cũng là tín hiệu đồng ý.
// zca-js bản cũ không có event này thì try/catch bỏ qua, không sao.
try {
  api.listener.on("reaction", async (r) => {
    try {
      if (r?.isSelf) return;
      const tid = String(r?.threadId ?? r?.data?.threadId ?? "");
      if (!tid) return;
      const icon = r?.data?.content?.rIcon ?? r?.data?.rIcon ?? "❤️";
      // msg_id BẮT BUỘC có: postJson() thử lại khi mạng nghẽn, mà chat-reply
      // chống trả lời hai lần bằng khoá trùng zalo_msg_id. Đường tin nhắn
      // thường có sẵn msgId; đường reaction thì phải tự dựng.
      // Id phải vừa GIỐNG nhau giữa hai lượt thử của CÙNG cú thả tim (nên tính
      // MỘT lần ở đây, ngoài postJson), vừa KHÁC nhau giữa hai cú thả tim khác
      // nhau — lấy icon làm khoá là khách thả tim lần hai bị bot ngó lơ vĩnh
      // viễn, vì khoá trùng nằm vĩnh viễn trong DB.
      const rMsgId = r?.data?.content?.rMsg?.[0]?.gMsgID ?? r?.data?.msgId ??
        r?.data?.content?.rMsgId ?? Date.now();
      await handleIncoming(
        tid,
        `[khách thả cảm xúc ${icon}]`,
        undefined,
        `react-${tid}-${rMsgId}`,
        undefined, undefined, undefined, undefined, "reaction",
      );
    } catch (e) {
      // FR-152 d: `console.error` một mình là MẤT — bridge chạy nền hàng tuần,
      // đóng cửa sổ terminal là hết dấu vết. Khách thả tim mà bot ngó lơ là
      // một lượt tương tác rơi, phải nhìn thấy được ở /admin như mọi lỗi khác.
      await ghiLoi("reaction", errDetail(e));
    }
  });
} catch { /* phiên bản zca-js không hỗ trợ reaction */ }

// FR-140/144: mỗi phút kéo việc "hỏi chính chủ / báo admin" từ
// escalation-feed, resolve SĐT → uid Zalo rồi nhắn từ acc clone, xong ack.
// OA duyệt xong thì nudge tự gửi phía server, vòng này tự hết việc.
const uidCache = new Map(); // SĐT → uid, khỏi findUser lặp lại

// CHỐNG CHỒNG LƯỢT. `setInterval` cứ 60 giây là bắn một lượt, KHÔNG cần biết
// lượt trước xong chưa. Mỗi việc phải đi ba lượt mạng (tìm người → nhắn → báo
// đã xong), nên khi hàng đợi dồn (đang 85 việc) hoặc mạng chậm, một lượt vượt
// 60 giây là chuyện thường → hai lượt chạy chồng nhau.
// Mà cửa `pull` chỉ SELECT theo trạng thái `pending`, KHÔNG giành việc. Hai lượt
// chồng nhau thấy đúng cùng một danh sách và CÙNG GỬI → cộng tác viên nhận tin
// đúp. Đây đúng là cảnh mà bên `nudge` đã phải dựng cơ chế giành việc để chặn;
// đường này chưa có, nên chặn tạm bằng một cái cờ ngay trong tiến trình.
let dangKeoViec = false;

// LÙI DẦN KHI RỖNG (FR-171 c). Kéo mỗi 60 giây bất kể có việc hay không là
// 1.440 lượt lambda/ngày, mỗi lượt 3 câu SQL, trong khi hàng đợi trống 99%
// thời gian. Nay: có việc → 60 s; rỗng → nhân đôi tới trần 5 phút; có việc trở
// lại → về 60 s. Trần 5 phút chứ không 10 vì `bot_health_tick` coi bridge là
// chết khi 15 phút không thấy nhịp tim (nhịp tim đi kèm mỗi lượt kéo) — phải
// còn dư hai lượt trước ngưỡng đó.
const NHIP_NHANH = 60_000;
const NHIP_TRAN = 5 * 60_000;
let nhipKeo = NHIP_NHANH;

// SRS-5.1zzzzzzz540 (audit ECC P1-7): việc ĐÃ GỬI mà ack hụt (mạng rớt sau khi gửi, cổng trả 503, server ghi hụt) — giữ ở đây,
// lượt sau chỉ ack lại, KHÔNG gửi lại và KHÔNG báo `hut` (báo hụt = server hẹn gửi lại = người nhận nhận đúp). Bản trước gửi + ack
// chung một try: ack ném lỗi → báo hụt → 5 phút sau gửi lại, tối đa 5 lần; ack bị cổng trả 503 thì `postJson` vẫn coi là xong.
// Nằm trong bộ nhớ tiến trình: khởi động lại giữa lúc gửi và ack thì vẫn có thể đúp một lần — hiếm hơn hẳn bản cũ.
const daGuiChuaAck = new Map(); // id việc → payload ack

async function ackViec(payload) {
  try {
    const r = await postJson(FEED_URL, feedHeaders, payload, HAN_CHO_NGAN);
    return r?.ok === true;
  } catch {
    return false;
  }
}

async function pumpEscalations() {
  if (dangKeoViec) return;
  dangKeoViec = true;
  try {
    // P1-7: ack lại các việc đã gửi lượt trước mà ack hụt — TRƯỚC khi kéo, để việc ack xong không quay lại danh sách.
    for (const [id, payload] of daGuiChuaAck) {
      if (await ackViec(payload)) daGuiChuaAck.delete(id);
    }
    const { items, error, quet_lai } = await postJson(FEED_URL, feedHeaders, { action: "pull", so_nhan: SO_NHAN });
    if (error) return await ghiLoi("escalation-feed", error);
    // FR-203: admin bấm "Đăng nhập lại" ở /admin.
    if (quet_lai) return await phienChet("admin yêu cầu đăng nhập lại từ /admin");
    nhipKeo = items?.length ? NHIP_NHANH : Math.min(nhipKeo * 2, NHIP_TRAN);
    for (const it of items ?? []) {
      if (daGuiChuaAck.has(it.id)) continue; // đã gửi, ack vẫn hụt — không gửi lại
      let uid = it.zalo_user_id;
      let uidTuSdt = false;
      try {
        if (!uid && it.phone) {
          // CHỈ NHỚ KHI TÌM RA. Bản trước nhớ cả kết quả thất bại: `findUser`
          // hụt một lần vì mạng chớp hay Zalo chặn tần suất là số đó bị ghim
          // `null` VĨNH VIỄN tới lúc khởi động lại tiến trình. Từ đó mỗi phút
          // ghi một dòng "không resolve được", còn lời nhắc thì nằm `pending`
          // mãi mãi. Nhiều khả năng đây là lý do việc dồn ứ ngay cả lúc cầu
          // nối còn sống.
          if (uidCache.has(it.phone)) {
            uid = uidCache.get(it.phone);
          } else {
            const u = await api.findUser(it.phone).catch(() => null);
            uid = u?.uid ?? u?.userId ?? null;
            if (uid) uidCache.set(it.phone, uid);
          }
          uidTuSdt = !!uid;
        }
        if (!uid) {
          // SRS-5.1zzzzzzz540 (audit ECC P1-6): báo hụt để server lùi hẹn (5 phút × lần) rồi bỏ sau 5 lần. Bản trước chỉ ghi sổ rồi
          // `continue` — việc nằm `pending` mãi, mỗi phút một dòng lỗi, 10 việc như thế chiếm hết chỗ của lượt kéo.
          await ghiLoi("escalation", `${it.id}: không resolve được ${it.name}`);
          await postJson(FEED_URL, feedHeaders, { action: "hut", id: it.id, loi: `không tìm ra Zalo của ${it.name}` }, HAN_CHO_NGAN)
            .catch(() => {});
          continue;
        }
        // SRS-5.1zzzzzzz134 (22/10/2026): tin NỘI BỘ (admin: 🙋 khách cần người thật, ⭐ chấm sao thấp, 🩺 sức khoẻ, 📊 báo cáo)
        // mở bằng "$$$$$ " như tin phụ chế độ test — chủ dự án: "tin nào là tin debug tin nào là tin cho khách thật phải phân tách rõ".
        // Tin cho khách thật (chủ nhà / người mua) không có tiền tố. Cờ do escalation-feed quyết theo đích (`noi_bo`).
        const msg = (it.noi_bo ? "$$$$$ " : "") + (it.text ?? `🔔 nhadat.cc: ${it.note}. Anh/chị check giúp rồi trả lời khách sớm nha.`);
        rememberSent(msg);
        rememberMsgId(await api.sendMessage(msg, String(uid), ThreadType.User));
      } catch (e) {
        if (laPhienChet(e)) return await phienChet(errDetail(e));
        await ghiLoi("escalation", `${it.id}: ${errDetail(e)}`);
        // SRS-5.1zzzzzzz276: báo hụt → server hẹn thử lại (5 phút × số lần), quá 5 lần thì bỏ việc — trước đây giữ pending, mỗi phút gửi lại mãi.
        await postJson(FEED_URL, feedHeaders, { action: "hut", id: it.id, loi: errDetail(e) }).catch(() => {});
        continue;
      }
      // ĐÃ GỬI. Từ đây không báo hụt nữa (P1-7). Uid chỉ kèm theo khi vừa tra từ SĐT của CHỦ NHÀ (P1-5): tin nội bộ đi admin,
      // uid đó là uid admin — gửi kèm là server ghi uid admin vào hồ sơ chủ nhà. Server cũng tự kiểm lại.
      const ack = { action: "ack", id: it.id, ...(uidTuSdt && !it.noi_bo ? { zalo_user_id: String(uid) } : {}) };
      console.log(`🔔 đã nhắn ${it.name}: ${String(it.note).slice(0, 70)}…`);
      if (!(await ackViec(ack))) {
        daGuiChuaAck.set(it.id, ack);
        await ghiLoi("escalation ack", `${it.id}: đã gửi nhưng ack hụt — giữ lại để ack lượt sau, không gửi lại`);
      }
    }
  } catch (e) {
    await ghiLoi("pumpEscalations", errDetail(e));
  } finally {
    // Phải nằm trong `finally`: nhánh `return` giữa chừng ở trên mà không hạ cờ
    // là kẹt cứng, từ đó không lượt nào chạy nữa và hàng đợi đứng im mãi.
    dangKeoViec = false;
  }
}
// `setTimeout` xích nhau thay cho `setInterval`: nhịp đọc lại sau MỖI lượt,
// và một lượt kéo dài không bao giờ bị lượt sau đè lên (cờ `dangKeoViec` vẫn
// giữ làm lưới thứ hai).
async function vongKeo() {
  await pumpEscalations();
  setTimeout(vongKeo, nhipKeo);
}
// Kiểm phiên NGAY lúc khởi động (FR-203): `login(session)` qua được KHÔNG có
// nghĩa là gửi được — 10/09 nó qua, rồi mọi lượt gửi đều "zpw_sek bị thiếu".
// Lỗi khác (mạng, zca-js đổi tên hàm) thì bỏ qua: đừng bắt quét QR lại vô cớ.
try {
  await api.fetchAccountInfo?.();
} catch (e) {
  if (laPhienChet(e)) await phienChet(errDetail(e));
}

vongKeo();


// Tải một ảnh theo URL về file tạm rồi gửi như ảnh đính kèm. Dùng chung cho lượt chat (`photos` của chat-reply, FR-143) và tin chủ động
// (`photos` của /send, SRS-5.1zzzzzzz151). Trả true nếu đã gửi; lỗi thì ghi sổ và trả false — một tấm hỏng không chặn các tấm sau.
// SRS-5.1zzzzzzz280 (chủ dự án 29/10: "ảnh gửi 1 lần có được ko, nhìn nó phóng trên zalo to lắm"): tải HẾT ảnh rồi gửi MỘT tin nhiều
// tệp — Zalo hiện thành một khối ảnh nhỏ thay vì từng tấm phóng to. Gửi gộp hỏng thì gửi lẻ từng tấm (khách vẫn nhận ảnh). Trả số tấm đã gửi.
async function guiAnhQuaUrl(threadId, urls) {
  const ds = (Array.isArray(urls) ? urls : [urls]).filter((u) => typeof u === "string" && u);
  if (!ds.length) return 0;
  const tep = [];
  try {
    // Hạn chờ BẮT BUỘC: một URL ảnh treo mà không có hạn là kẹt luôn cả vòng
    // gửi ảnh, khách chờ mãi không thấy tấm nào.
    const tai = await Promise.all(ds.map(async (url) => {
      try {
        const img = await fetch(url, { signal: AbortSignal.timeout(15_000) });
        if (!img.ok) return null;
        const f = path.join(os.tmpdir(), `nhadat-${Date.now()}-${Math.random().toString(36).slice(2)}.jpg`);
        fs.writeFileSync(f, Buffer.from(await img.arrayBuffer()));
        return f;
      } catch (e) {
        await ghiLoi("tải ảnh", errDetail(e));
        return null;
      }
    }));
    tep.push(...tai.filter(Boolean));
    if (!tep.length) return 0;
    try {
      await api.sendMessage({ msg: "", attachments: tep }, String(threadId), ThreadType.User);
      console.log(`→ 📷 ${tep.length} ảnh gửi một lần`);
      return tep.length;
    } catch (e) {
      await ghiLoi("gửi ảnh gộp", errDetail(e));
      let n = 0;
      for (const f of tep) {
        try {
          await api.sendMessage({ msg: "", attachments: [f] }, String(threadId), ThreadType.User);
          n++;
        } catch (e2) {
          await ghiLoi("gửi ảnh", errDetail(e2));
        }
      }
      return n;
    }
  } finally {
    for (const f of tep) {
      try { fs.unlinkSync(f); } catch { /* tệp tạm đã mất */ }
    }
  }
}

// Local HTTP Send API on 127.0.0.1:5005 for proactive messages (follow-up, reminders)
const SEND_PORT = process.env.SEND_PORT || (LA_TU_VAN ? 5006 : 5005);   // SRS-5.1zzzzzzz210: lõi gửi tin chủ động số tư vấn qua 5006
// SRS-5.1zzzzzzz561: lõi hết giờ chờ ≠ chưa gửi. Cùng `id` gọi lại → dùng kết quả lượt trước (đang gửi thì chờ chung), không gửi lần hai.
const NHO_ID_MS = 2 * 3600_000, ID_TREO_MS = 4 * 60_000;
const idDaGui = new Map();   // id → { luc, xong, viec: Promise<số ảnh đã gửi> }
function guiMotLan(id, gui) {
  if (!id) return gui();
  const bayGio = Date.now();
  for (const [k, v] of idDaGui) if (bayGio - v.luc > NHO_ID_MS) idDaGui.delete(k);
  const cu = idDaGui.get(id);
  if (cu && (cu.xong || bayGio - cu.luc < ID_TREO_MS)) return cu.viec;
  const muc = { luc: bayGio, xong: false };
  muc.viec = gui().then((n) => { muc.xong = true; return n; },
    (e) => { if (idDaGui.get(id) === muc) idDaGui.delete(id); throw e; });   // gửi hụt thật → lần sau được gửi lại
  idDaGui.set(id, muc);
  return muc.viec;
}
const traLoiLoi = (res, ma, loi) => { res.writeHead(ma, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ error: loi })); };
try {
  const sendServer = http.createServer(async (req, res) => {
    if (req.method === 'POST' && req.url === '/send') {
      // SRS-5.1zzzzzzz400 (audit N3): chỉ lõi gửi được — khoá nội bộ (so hằng thời gian), chỉ JSON, body tối đa 64 KB.
      // Trước đây tiến trình nào trên máy 146 cũng nhắn Zalo tuỳ ý từ số clone tới mọi uid, và đẩy body vô hạn vào RAM.
      const traLoi = (ma, loi) => traLoiLoi(res, ma, loi);
      if (!NOI_BO_KEY) { traLoi(503, 'bridge chưa đặt AIOI_NOI_BO_KEY'); req.resume(); return; }
      if (!dungKhoaNoiBo(req.headers['x-noi-bo-key'])) { traLoi(401, 'sai khoá nội bộ'); req.resume(); return; }
      if (!String(req.headers['content-type'] || '').toLowerCase().startsWith('application/json')) { traLoi(415, 'chỉ nhận application/json'); req.resume(); return; }
      const TRAN_BODY = 64 * 1024;
      let body = '';
      let qua = false;
      req.setEncoding('utf8');
      req.on('data', (chunk) => {
        if (qua) return;
        body += chunk;
        if (Buffer.byteLength(body) > TRAN_BODY) { qua = true; body = ''; traLoi(413, 'body quá 64 KB'); req.destroy(); }
      });
      req.on('end', async () => {
        if (qua) return;
        try {
          const { threadId, message, photos, id } = JSON.parse(body || '{}');
          if (threadId && message) {
            const anhDaGui = await guiMotLan(id ? `${threadId}|${id}` : '', async () => {
              rememberSent(message);
              if (!/^\d{6,}$/.test(String(threadId))) {
                console.log('📡 [Proactive Mock Test] -> [' + threadId + ']: ' + message.slice(0, 80));
                return 0;
              }
              rememberMsgId(await api.sendMessage(message, String(threadId), ThreadType.User));
              console.log(`📡 [Proactive Send] -> [${threadId}]: ${message.slice(0, 80)}…`);
              // SRS-5.1zzzzzzz151: ảnh kèm tin chủ động (báo căn mới) — chỉ https, tối đa 4, sau bong bóng chữ.
              const anh = (Array.isArray(photos) ? photos : []).filter((u) => typeof u === 'string' && u.startsWith('https://')).slice(0, 4);
              return await guiAnhQuaUrl(threadId, anh);   // SRS-5.1zzzzzzz280: mọi ảnh một lần
            });
            res.writeHead(200, { 'Content-Type': 'application/json' });
            res.end(JSON.stringify({ ok: true, anh_da_gui: anhDaGui }));
            return;
          }
          res.writeHead(400, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ error: 'Missing threadId or message' }));
        } catch (err) {
          res.writeHead(500, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ error: String(err) }));
        }
      });
      return;
    }
    res.writeHead(404).end();
  });
  // SRS-5.1zzzzzzz561: cổng bị chiếm (bản cũ chưa tắt hẳn) mà không nghe "error" là cả bridge sập → ghi sổ một lần, thử nghe lại mỗi 10 giây.
  const ngheSend = () => sendServer.listen(SEND_PORT, '127.0.0.1');
  let daBaoLoiSend = false;
  sendServer.on('listening', () => { daBaoLoiSend = false; console.log(`📡 Local Send API listening on 127.0.0.1:${SEND_PORT}`); });
  sendServer.on('error', (e) => {
    if (!daBaoLoiSend) ghiLoi('cổng /send', errDetail(e));
    daBaoLoiSend = true;
    if (!sendServer.listening) setTimeout(ngheSend, 10_000);
  });
  ngheSend();
} catch (e) {
  console.error('Failed to start sendServer:', e);
}

// SRS-5.1zzzzzzz449 (12/11/2026): KẾT NỐI NGHE ĐÓNG THÌ PHẢI BIẾT. Bản trước chỉ gọi `start()` trần, không nghe `closed`: Zalo đóng websocket (mạng
// chớp, Zalo xoay máy chủ, acc mở Zalo Web nơi khác — mã 3000) là tiến trình vẫn sống, `/send` vẫn gửi được, còi vẫn thấy bridge "chạy",
// nhưng KHÔNG NHẬN TIN NÀO NỮA. Đã gặp thật: từ 21:36 tối 11/11 tới 17:33 chiều 12/11 không tin khách nào vào, chủ dự án nhắn "chào em"
// không ai đáp. Nay: zca-js tự nối lại với các mã nó cho thử lại (`retryOnClose`); hết lượt thử / mã không thử lại → ghi lỗi rồi thoát,
// vòng `svc_nhadat_bridge*.cmd` trên máy 146 dựng lại sau 10 giây, đăng nhập lại bằng session đã lưu (session chết thì vào luồng QR như cũ).
// SRS-5.1zzzzzzz561: EventEmitter phát "error" mà không ai nghe là tiến trình sập. Socket hỏng thật thì `closed` bên dưới lo nối lại.
api.listener.on("error", (e) => console.log(`Kết nối nghe Zalo lỗi: ${errDetail(e?.error ?? e)} — ${new Date().toISOString()}`));
api.listener.on("disconnected", (code, reason) => {
  console.log(`Kết nối nghe Zalo rớt (mã ${code}${reason ? `, ${reason}` : ""}) — ${new Date().toISOString()}`);
});
// 19/11/2026: NỐI LẠI NGAY TRONG TIẾN TRÌNH. Lệnh dò sống 510 (dưới) cắt socket ~mỗi giờ khi vắng tin (Zalo chỉ đáp 510 ~10 phút đầu mỗi
// kết nối); mã 1006 không nằm trong danh sách zca-js tự thử lại nên trước đây lần nào cũng thoát → vòng .cmd chờ 10 s → đăng nhập lại:
// hở ~12 s, tin khách rơi vào đó là mất. Nay: mở socket mới ngay (cookie / phiên còn nguyên trong bộ nhớ), hở ~1–2 s. Giới hạn
// NOI_TRONG_TOI_DA lần liên tiếp (kết nối sống quá 5 phút thì đếm lại từ 0); không mở lại được trong 30 s, hay quá số lần → thoát như cũ
// để vòng .cmd đăng nhập lại từ đầu (phiên chết thì vào luồng QR).
const NOI_TRONG_TOI_DA = 3;
let noiTrongLienTiep = 0;
let lanMoCuoi = 0;
// SRS-5.1zzzzzzz561: tự cắt để nối lại khi vắng tin là bình thường (~2 lần / giờ, chiếm 613/732 dòng sổ lỗi 7 ngày) → chỉ log cục bộ. Ghi sổ khi
// bất thường: rớt lại trong 5 phút sau khi nối, đủ ROT_BAT_THUONG lần trong một giờ, hoặc nối lại không được.
const ROT_BAT_THUONG = 5;
let lanRot = [];
api.listener.on("connected", () => { lanMoCuoi = Date.now(); });
api.listener.on("closed", async (code, reason) => {
  if (dangThoat) return;
  if (lanMoCuoi && Date.now() - lanMoCuoi > 5 * 60_000) noiTrongLienTiep = 0;
  if (noiTrongLienTiep < NOI_TRONG_TOI_DA) {
    noiTrongLienTiep++;
    const moc = Date.now();
    console.log(`Kết nối nghe Zalo đóng (mã ${code}${reason ? `, ${reason}` : ""}) — nối lại ngay trong tiến trình (lần ${noiTrongLienTiep}/${NOI_TRONG_TOI_DA}). ${new Date().toISOString()}`);
    lanRot = [...lanRot.filter((t) => moc - t < 3_600_000), moc];
    if (noiTrongLienTiep >= 2 || lanRot.length === ROT_BAT_THUONG) {
      ghiLoi("listener zalo", `kết nối nghe rớt bất thường (mã ${code}, ${lanRot.length} lần trong một giờ, ${noiTrongLienTiep} lần liền) — đang nối lại`);
    }
    setTimeout(() => {
      if (dangThoat) return;
      try { api.listener.start({ retryOnClose: true }); }
      catch (e) { console.log(`Nối lại trong tiến trình lỗi: ${errDetail(e)}`); }
    }, 1000);
    setTimeout(async () => {
      if (dangThoat || lanMoCuoi >= moc) return;
      dangThoat = true;
      console.log(`Không nối lại được trong 30 giây — thoát để chạy lại bằng session đã lưu. ${new Date().toISOString()}`);
      await Promise.race([ghiLoi("listener zalo", "nối lại trong tiến trình không được — bridge tự khởi động lại"), new Promise((r) => setTimeout(r, 5000))]);
      process.exit(1);
    }, 30_000);
    return;
  }
  dangThoat = true;
  console.log(`Kết nối nghe Zalo đóng hẳn (mã ${code}${reason ? `, ${reason}` : ""}) — thoát để chạy lại bằng session đã lưu. ${new Date().toISOString()}`);
  await Promise.race([ghiLoi("listener zalo", `kết nối nghe đóng (mã ${code}) — bridge tự khởi động lại`), new Promise((r) => setTimeout(r, 5000))]);
  process.exit(1);
});
// SRS-5.1zzzzzzz453 (13/11/2026): KẾT NỐI CHẾT LẶNG. Sau SRS-449 bridge khởi động lại 19:43 12/11, TCP tới Zalo vẫn "Established" mà tới 1 giờ sáng
// 13/11 không nhận tin nào — chủ dự án nhắn không thấy đáp. Socket không đóng nên `closed` không bao giờ bắn; zca-js gửi ping của nó nhưng không
// đo đáp. Nay: mỗi phút gửi ping tầng websocket (RFC 6455, máy chủ buộc trả pong); quá CAM_NGHE_MS không có khung nào về (pong hay tin) thì
// cắt socket → đi đúng đường đóng ở trên (zca-js nối lại / thoát để vòng .cmd dựng lại). Chỉ canh khi Zalo đã từng trả pong trong tiến trình
// này — máy chủ không đáp ping thì không cắt (khỏi vòng nối lại vô tận). Mỗi giờ ghi một dòng số khung đã nhận để soi log.
const NHIP_NGHE_MS = 60_000;
const CAM_NGHE_MS = Number(process.env.BRIDGE_CAM_NGHE_MS || 180_000);
let khungCuoi = Date.now();
let khungTinCuoi = Date.now();   // SRS-5.1zzzzzzz467: khung dữ liệu cuối từ máy chủ (không tính pong) — có khung về là kết nối sống
let soKhungGio = 0;
let daCoPong = false;
api.listener.on("connected", () => {
  khungCuoi = khungTinCuoi = Date.now();
  console.log(`Kết nối nghe Zalo mở — ${new Date().toISOString()}`);
  const ws = api.listener.ws;
  if (!ws || typeof ws.on !== "function") return;
  ws.on("pong", () => {
    khungCuoi = Date.now();
    if (!daCoPong) console.log("Zalo trả pong — bật canh kết nối chết lặng.");
    daCoPong = true;
  });
  ws.on("message", () => { khungCuoi = khungTinCuoi = Date.now(); soKhungGio++; });
});
setInterval(() => {
  const ws = api.listener.ws;
  if (!ws || ws.readyState !== 1 || dangThoat) return;
  const im = Date.now() - khungCuoi;
  if (daCoPong && im > CAM_NGHE_MS) {
    console.log(`Kết nối nghe Zalo im ${Math.round(im / 1000)} giây, không trả pong — cắt để nối lại. ${new Date().toISOString()}`);
    khungCuoi = Date.now();
    ws.terminate();
    return;
  }
  try { ws.ping(); } catch (e) { console.log(`Ping Zalo lỗi: ${errDetail(e)}`); }
}, NHIP_NGHE_MS);
setInterval(() => {
  console.log(`Nghe Zalo: ${soKhungGio} khung trong 60 phút qua — ${new Date().toISOString()}`);
  soKhungGio = 0;
}, 3_600_000);
// SRS-5.1zzzzzzz459 (13/11/2026): bridge điếc LẦN HAI dù canh pong SRS-453 đang chạy — 02:11 → 12:21 không một khung tin nào, chủ dự án nhắn
// "em ơi" 12:20 không thấy đáp. Pong tầng websocket vẫn về (có thể chỉ từ lớp trung gian), nên canh pong không cắt. Đo thẳng ở nguồn: mỗi
// DO_SONG_MS gửi lệnh ứng dụng `requestOldMessages` (510) trên chính socket nghe — chỉ máy chủ Zalo thật trả `old_messages`; quá CHO_DAP_MS
// không trả → cắt socket để zca-js nối lại. Tin khách nhắn lúc socket điếc thì MẤT: 510 trả tin đồng bộ cũ (đo 13/11: mới nhất 02/11), zca-js
// không có API đọc lịch sử chat 1-1 — nên chỉ rút ngắn khoảng điếc, không bù được.
// SRS-5.1zzzzzzz467 (chủ dự án 13/11: "sao zalo bridge bây giờ lâu lâu nó tắt"): bản đầu dò đều 5 phút một lần → log 13/11 cắt-nối ĐÚNG 12 phút
// một lần cả hai số: Zalo đáp 510 hai lần đầu mỗi kết nối, lần ba im dù tin khách vẫn về (12:39 nối lại xong có ngay "Mình cần tìm nhà phú
// nhuận"). Mỗi lần nối ~13 giây, tin rơi đúng lúc đó mất. Nay chỉ dò khi socket IM: không khung dữ liệu nào về trong DO_SONG_MS (tin về đều
// đã là bằng chứng sống) — đang có khách thì không bao giờ cắt; im lâu (đêm) thì vẫn dò, Zalo không đáp thì cắt để nối lại như cũ.
// Đo lại sau triển khai 13/11: số tư vấn (vắng tin) vẫn cắt đúng 12 phút với ngưỡng 10 phút — Zalo chỉ đáp 510 trong khoảng ~10 phút ĐẦU mỗi
// kết nối (theo tuổi kết nối, không theo số lần dò), quá đó thì không đáp dù socket sống. Không phân biệt được "im mà sống" với "điếc" sau
// mốc đó, nên ngưỡng nâng lên 30 phút: số vắng nối lại ~32 phút một lần thay vì 12, khoảng điếc tối đa ~32 phút.
const DO_SONG_MS = Number(process.env.BRIDGE_DO_SONG_MS || 1_800_000);
const CHO_DAP_MS = 90_000;
let choDoSong = 0;
let lanDoCuoi = 0;
let daBaoDoSong = false;
function doSong(lyDo) {
  const ws = api.listener.ws;
  if (!ws || ws.readyState !== 1 || dangThoat || typeof api.listener.requestOldMessages !== "function") return;
  lanDoCuoi = Date.now();
  if (!choDoSong) choDoSong = Date.now();
  try { api.listener.requestOldMessages(ThreadType.User, null); } catch (e) { console.log(`Dò sống Zalo lỗi (${lyDo}): ${errDetail(e)}`); }
}
api.listener.on("old_messages", (msgs, loai) => {
  if (loai !== ThreadType.User) return;
  choDoSong = 0;
  khungCuoi = Date.now();
  if (!daBaoDoSong) {   // lần đáp đầu sau mỗi lần nối: một dòng để soi log; định kỳ thì im
    daBaoDoSong = true;
    console.log(`Dò sống: máy chủ Zalo đáp lệnh 510 (${Array.isArray(msgs) ? msgs.length : 0} tin) — dò lại khi im ${Math.round(DO_SONG_MS / 60000)} phút.`);
  }
});
api.listener.on("connected", () => { daBaoDoSong = false; setTimeout(() => doSong("vừa nối"), 3000); });
setInterval(() => {
  const ws = api.listener.ws;
  if (!ws || ws.readyState !== 1 || dangThoat) return;
  if (choDoSong && Date.now() - choDoSong > CHO_DAP_MS) {
    console.log(`Zalo không đáp lệnh dò sống ${Math.round((Date.now() - choDoSong) / 1000)} giây — cắt kết nối nghe để nối lại.`);
    choDoSong = 0;
    ws.terminate();
    return;
  }
  if (!choDoSong && Date.now() - Math.max(lanDoCuoi, khungTinCuoi) > DO_SONG_MS) doSong("im lâu");
}, 30_000);

api.listener.start({ retryOnClose: true });
