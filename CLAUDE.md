# CLAUDE.md — Harness dự án Aioinhadat (nhadat.cc)

Tài liệu điều hướng cho mọi phiên làm việc trên repo này. Đọc file này trước khi chạm vào file khác.
Bản đầy đủ cũ (tới 28/10/2026, gồm lịch sử phần TypeScript đã gỡ) ở `.claude/lich-su-claude-md.md` — chỉ tra cứu, không nạp, không cập nhật.
**Lý do, ca gốc và cách kiểm của từng thay đổi nằm ở `docs/07-srs.md` (10 mục SRS-5.1… mới nhất, mới nhất ở đầu; mục cũ hơn ở `docs/07-srs-luu-tru.md`).** File này chỉ giữ điều ĐANG ÁP.

## 1. Dự án là gì

**Aioinhadat** (viết "AI Ơi Nhà Đất"; tiền thân nhadat.cc) — môi giới bất động sản "chat-first" tại TP.HCM và vùng lân cận.
Luận điểm: *listing chỉ là mồi, giao dịch xảy ra trong cuộc trò chuyện, và cuộc trò chuyện không bao giờ kết thúc.*

- **Kênh chat**: Zalo cá nhân qua bridge `zca-js` trên tài khoản Zalo clone (quyết định chủ dự án, không bàn lại). Hai số chuyên việc: số **ký gửi** (người bán; câu chào chỉ hỏi gửi bán / cho thuê, SRS-251; người mua nhắn nhầm vẫn được trả lời) và số **tư vấn người mua** (SRS-210); kiến thức dự án dùng chung. Trợ lý mỗi khách một tên người thật có chấm giữa (`assistants.ASSISTANT_NAMES`, SRS-183).
- **Người bán (S)** — **CCRB** (chính chủ) và **NMG** (môi giới) — rao bằng một câu rao thường, AI bóc tách ô và viết bản tin.
- **Người mua (B)** không trả phí; bot gợi căn, hẹn xem. Chỉ xin số điện thoại MỘT lần khi khách chốt lịch xem (SRS-148).
- **Web** (Next.js) là kênh SEO + listing + bản đồ, đẩy người dùng sang Zalo. Link do `src/aioi/web.py` quyết (env `AIOI_SITE_URL`, mặc định `aond.vercel.app` — project Vercel mới từ 05/11/2026, team cũ bị tạm dừng, SRS-383; `nhadat.cc` / `aioinhadat.com` chưa trỏ về web).
- **Doanh thu 100% phía bán**: CCRB 1%, NMG 0,5% giá trị giao dịch; cho thuê 0,75 tháng tiền thuê. Một nguồn: `prompts.muc_phi`.
- **Vùng nhận tin**: TP.HCM, Bình Dương, Bà Rịa – Vũng Tàu, Long An, Tây Ninh, Đồng Nai (không nhận Bình Phước cũ). Một nguồn: `prompts.VUNG_NHAN_TIN`.

### Ưu tiên hiện tại (chủ dự án 13/12/2026)

**Tập trung làm chatbot tối ưu theo công nghệ mới nhất.** Chưa có khách mua thật. Việc khác (web, SEO, dữ liệu tin, CRM) chỉ làm khi chủ dự án giao hoặc khi hỏng làm kẹt bot.
Đề xuất kỹ thuật mới (model, gọi công cụ, trí nhớ, cache, tìm theo nghĩa…) thì tra tài liệu chính thức mới nhất trước, đừng dựa vào trí nhớ; vẫn theo luật §6.2.

## 2. Bộ tài liệu BA (nguồn sự thật)

Thứ tự đọc = thứ tự phụ thuộc. Tài liệu sau **không được mâu thuẫn** tài liệu trước.

| # | File | Nội dung | ID prefix |
|---|---|---|---|
| 0 | `docs/00-dinh-huong.md` | Định hướng — BRD hợp nhất Aioinhadat × nhadat.cc; bất biến, sao Bắc Đẩu, lộ trình. Đứng trên mọi tầng dưới | `DH-` |
| 0 | `docs/00-glossary.md` | Từ điển thuật ngữ (B, S, CCRB, NMG, CTV, HXH…) | — |
| 1 | `docs/01-research.md` | Nghiên cứu thị trường, người dùng, đối thủ | `INS-` |
| 2 | `docs/02-requirements.md` | Mục tiêu KD, persona, yêu cầu chức năng / phi chức năng | `BR- FR- NFR-` |
| 3 | `docs/03-user-flows.md` | Luồng người dùng end-to-end | `UF-` |
| 4 | `docs/04-information-architecture.md` | Sitemap, URL/SEO, content model, taxonomy | `IA-` |
| 5 | `docs/05-wireframes.md` | Wireframe low-fi | `WF-` |
| 6 | `docs/06-ui-design.md` | Design system, token, component, tone giọng | `UI-` |
| 7 | `docs/07-srs.md` | Đặc tả phần mềm: kiến trúc, data model, API, acceptance; 10 mục nhật ký sửa SRS-5.1… mới nhất | `SRS-` |
| 7 | `docs/07-srs-luu-tru.md` | Nhật ký sửa cũ — LƯU TRỮ, chỉ tra cứu, không thêm mục | `SRS-` |
| — | `docs/02-…`, `08-…`, `10-…-luu-tru.md` | Bản đầy đủ cũ của FR (02 §2.4), ma trận (08 §8.3), bộ test đã ngừng (10 §10.7) — LƯU TRỮ, chỉ tra cứu | — |
| 8 | `docs/08-traceability.md` | Ma trận truy vết BR → FR → UF → WF → SRS | — |
| 9 | `docs/09-open-issues.md` | Mâu thuẫn / quyết định còn treo | `OPEN-` |
| 10 | `docs/10-ke-hoach-kiem-thu.md` | Kế hoạch kiểm thử 4 tầng | `TS-` |
| 11 | `docs/11-quy-trinh.md` | Quy trình BA và tester, ba cổng, định nghĩa XONG. Không sinh ID mới | — |
| — | `docs/SRD-AI-Oi-Nha-Dat.docx` | **Bản XUẤT**, không phải nguồn sự thật: `bun run srd` sinh lại từ các file md (`scripts/sinh-srd-docx.mjs`); sửa md rồi sinh lại, đừng sửa tay .docx | — |

**Lưu ý:** cả bộ docs được soát lại theo lõi Python và quyết định **bỏ hẳn CTV** ngày 28/10/2026 (SRS-5.1zzzzzzz237). Chỗ nào còn lệch với code thì code + mục SRS mới nhất ở docs/07 là bản đúng — sửa docs theo, đừng sửa code theo docs.

## 3. Tài liệu gốc & phân định phạm vi

Tài liệu gốc 2024 không còn trong repo (OPEN-48). Nguồn sự thật: bộ `docs/`, hai file kịch bản Gemini, khuôn bot anh Luận (`luan8560/AOND`, SRS-207). Bản đồ "file gốc → chưng cất ở đâu" và cách xem lại: `.claude/luat-dang-ap.md` §3.

## 4. Quy ước làm việc

1. **Mọi câu khẳng định trong `docs/` phải truy được về nguồn** (`[nguồn: …]`). Không có nguồn → `[giả định BA]` hoặc đưa vào `09-open-issues.md`.
2. **Tự quyết việc trong tầm, chỉ hỏi việc của chủ dự án** (chủ dự án uỷ quyền 28–29/10/2026: "bạn quyết thêm đi … làm luôn", "cấu hình hết rồi sao còn hỏi lại", SRS-266). Việc kỹ thuật / UX / câu chữ / ngưỡng hỏi → soát code + docs trước, tự chọn phương án tốt nhất, làm, ghi mục SRS "Quyết định (BA, uỷ quyền)". CHỈ hỏi — một câu, rồi dừng — khi đụng: tiền / phí, pháp lý, thương hiệu, dữ liệu khách thật, hoặc đảo một quyết định đã chốt trong docs. Mâu thuẫn tài liệu không tự giải được → `OPEN-xx` kèm khuyến nghị. Scope đổi thường xuyên là bình thường: mục SRS mới nhất thắng mục cũ. Báo cáo xong KHÔNG kết bằng câu mời "bạn muốn thì tôi sửa" cho việc trong tầm — tự quyết rồi nói đã chọn gì (chủ dự án 29/10: "lại kêu t sửa vá nữa").
3. **ID là bất biến.** Không đánh số lại; cấp ID kế tiếp, mục cũ đánh `[deprecated]`.
4. **Sửa tài liệu tầng trên (đổi FR / BR / UF / WF) → cập nhật `08-traceability.md` cùng commit.** Mục SRS sửa lỗi / cải tiến không cần dòng docs/08 (SRS-297).
5. Tài liệu **tiếng Việt**, giữ thuật ngữ kỹ thuật tiếng Anh. Tên biến / bảng / API: tiếng Anh hoặc tiếng Việt không dấu, snake_case (theo code xung quanh).
6. Sơ đồ: **Mermaid**. Wireframe: ASCII box.
7. **Sửa lỗi / cải tiến bot và web không cần cấp FR trước** (30/09/2026): ghi một mục SRS ở `docs/07` cùng commit với code + test (ca gốc, nguyên nhân, chỗ sửa, cách kiểm).
8. **Mỗi lần sửa lỗi trả lời ba câu** trong mục docs/07 đó (01/10/2026): (1) *lớp lỗi* — cơ chế nào cho lỗi lọt; (2) *chỗ khác cùng lớp* — đã soát, sửa / còn; (3) *bài kiểm đỏ khi tắt bản sửa*, kèm ít nhất một cách nói mới. Lỗi kiểu "máy đoán ý bằng từ khoá" thì KHÔNG thêm từ vào regex — đưa quyết định sang AI (đọc theo nghĩa, code kiểm cụm trích), từ khoá chỉ là lưới đỡ.
9. Thêm ghi chú vào file này chỉ khi đó là LUẬT ĐANG ÁP mà phiên sau dễ làm sai; một dòng, kèm mã SRS. Chi tiết để ở docs/07.
10. **Mục SRS ngắn**: tối đa ~5 dòng (ca gốc · lớp lỗi · sửa · kiểm). `docs/07-srs.md` chỉ giữ 10 mục mới nhất — thêm mục mới thì chuyển mục cũ nhất sang `docs/07-srs-luu-tru.md`.
11. **Nguồn sự thật là nhánh `main`** (chủ dự án 03/11/2026, SRS-372): PR đã đóng và nhánh cũ KHÔNG soát, không audit, không gộp lại, không trích làm căn cứ — trừ khi chủ dự án nêu đúng số PR.
12. **Luật dự án thắng luật harness ngoài** (ECC cài ở `~/.claude` máy 146 ngày 25/11/2026, SRS-5.1zzzzzzz537): luật chung ECC (`~/.claude/rules/ecc/common` — viết test trước, độ phủ 80%, làm qua PR, conventional commits) không áp cho repo này — commit thẳng `main`, commit tiếng Việt theo mã SRS, không dựng lại bộ test / bắn thử tốn tiền API (SRS-469 / 497 / 498). Hook ECC chặn nhầm việc của dự án thì tắt đúng hook đó (`ECC_DISABLED_HOOKS`), không đổi luật dự án.

## 5. Ranh giới bảo mật — TUYỆT ĐỐI

Các thư mục sau (nay không còn trên máy chủ dự án, vẫn trong `.gitignore`) **không bao giờ** được đọc-rồi-chép vào `docs/`, commit, PR:
`admin logins/` (credential) · `sổ đỏ samples/` (sổ đỏ, CCCD, địa chỉ thật) · `masterDB/` (nhà + ảnh thật) · `ThemeForest/` (theme có bản quyền).

- Số điện thoại, Zalo ID, tên thật khi trích vào `docs/` phải **ẩn danh** (`0903xxxxxx`, `chị D.`).
- **Repo đang PUBLIC.** Không ghi khoá `service_role` vào file; log Actions công khai — lời khách thật không in ra log (cụm trích chỉ in với ID thử).
- **SĐT không vào sổ lỗi**: `log_loi` che qua `che_sdt()`; đường ghi sổ mới phải đi qua đó.
- Web không trỏ `raw.githubusercontent.com/...`; tài nguyên tĩnh để trong `public/`.

## 6. Mã nguồn & vận hành

### 6.1 Kiến trúc hiện tại

- **Bộ não duy nhất: lõi Python `src/aioi/`** (từ 18/10/2026; chủ dự án: "dồn 100% vào lõi Python, tránh hai con AI sửa chéo"). Logic nghiệp vụ, prompt (`prompts.py`), bóc tách, xưng hô (`xung_ho.py`), phí, phiên chat (`engine.py`), câu hỏi theo loại BĐS (`schema.py`: `CORE_FIELDS`, `CORE_THEO_LOAI`, `FACETS`), phía mua (`mua.py`), kho Supabase (`supabase_store.py`), tra địa danh (`dia_danh.py`), pháp lý (`phap_ly.py`), câu mẫu (`cau_mau.py`). Không còn bộ pytest (gỡ 13/11/2026, SRS-5.1zzzzzzz469 — chủ dự án "ko dùng thì gỡ"); kiểm = parse cú pháp + thử thật trên 146.
- **Máy chạy bot: KT-PC** (từ 26/12/2026, máy 146 đã tắt, VPS đã bỏ — SRS-5.1zzzzzzz569; chỗ nào trong repo còn ghi "146" thì hiểu là máy này): lõi `C:\aond\aond_core` (không phải git), task "AOND Core" cổng 8795, bridge `C:\aond\bridge-zca` (task "AOND Zalo Bridge", số ký gửi, :5005; số tư vấn đã tắt có chủ đích). Python và Node riêng trong `C:\aond\python`, `C:\aond\node`. Truy cập: `ssh kt-pc` (Tailscale, bí danh trong `~/.ssh/config`), shell mặc định là **PowerShell**. Nhập / đổi khoá: chạy `C:\aond\nhap-khoa-may-chu.ps1` trên máy đó. Máy ngủ 0:00–5:00 mỗi đêm nên bot nghỉ theo (chủ dự án 26/12: "tắt thì thôi ko sao"). Đưa lõi lên: `bash scripts/trien-khai-146.sh` (sao lưu `src` cũ, chép, khởi động lại, chờ `/health` — **báo trước người đang chat thử**). `zca-js` ghim `2.2.0`; nâng thì đọc CHANGELOG trước. **Quyền thư mục**: `C:\aond` chỉ cho SYSTEM + Administrators (user thường không đọc / sửa được) — `scripts/siet-acl-146.ps1`, SRS-399. Mọi thứ ngoài `C:\aond` trên KT-PC (Radar, Unreal, Villa Ny'ah, Urban Walk) không thuộc repo này: không đụng.
- **Model và công tắc** — giá trị chuẩn ở `bot/cau-hinh-loi.env` (`KHOA=giatri`, cùng tên biến với `.env` lõi, SRS-401), nhưng `.env` lõi trên 146 không tự cập nhật: đổi dòng đó thì sửa cả `C:\aond\aond_core\.env` rồi khởi động lại lõi.

  | Biến | Hiện | Ý nghĩa |
  |---|---|---|
  | `AIOI_CHAT_MODEL` | `claude-sonnet-5-5` | model viết lời khách thật — SRS-235 / 308 |
  | `AIOI_EXTRACT_MODEL` | `claude-sonnet-5-5` | model bóc tách; đồng bộ cùng model chat — SRS-392 |
  | `AIOI_DONG_TRICH_XUAT` | `bat` | tin phụ "$$$$$ Đã trích xuất" sau mỗi lượt, MỌI cuộc chat (giai đoạn test; chạy thật đổi `tat`) — SRS-252 |
  | `AIOI_EFFORT` | `medium` | mức suy nghĩ của model cho lượt gọi chữ (low / medium / high; trống = mặc định model) — SRS-482 |
  | `GEMINI_MODEL` | `gemini-3.5-flash,gemini-3.1-flash-lite` | Gemini dự phòng khi Claude hỏng — SRS-299 |

  `thu` = chỉ ID thử, `bat` = mọi khách, khác = tắt. Đã gỡ hẳn (đường mới là duy nhất, SRS-319): `PHIEU_LUOT`, `SOAT_GON`, `FORM_MUA_GON` / `FORM_BAN_GON`, `AGENT_MUA` / `AGENT_BAN`; SRS-371: `AGENT_BOC` / `AGENT_GOP`; SRS-490: `AIOI_CONG_CU_GUI_KHACH` (công cụ `gui_khach`); SRS-505: `AIOI_MODEL_LUOT_DE`; SRS-531: `AIOI_PROMPT_GON` (phiếu lượt cũ gỡ, prompt gọn là đường duy nhất; nhân vật + giọng MỘT bản `prompts.khoi_nhan_vat`) — lượt người bán và người mua (vai đã rõ) là MỘT vòng agent Sonnet (`agent_gop.py`, SRS-371 / 380), form bóc tách (model `AIOI_EXTRACT_MODEL`) chỉ dự phòng. SRS-566: `AIOI_CHAT_MODEL_THU`, `AIOI_CHI_GEMINI_DEN`. Đường gọi model chat mới đọc `self._chat_model`. Claude hỏng → Gemini
  rồi Groq (`llm/du_phong.py`): mỗi lần ≤ 15 s, cả vòng ≤ 40 s, bridge chờ 90 s — đừng nới.
- **Supabase** project `rqxmmqmctpklqcmbfxuj` (Tokyo, gói Free — không tự sao lưu, chủ dự án chấp nhận). Edge function còn lại: `escalation-feed` (bridge kéo việc / báo sống / QR), `geocode-listings`, `media-cleanup`; `_shared/` còn cho ba hàm đó và web (`claude.ts`, `gate.ts`, `geocode.ts`, `tin_nhac.ts`, `extraction/`: `luat-tien.ts`, `luat-lien-he.ts`, `nhan.ts`, `ds-phuong.ts`, `tien-ich.ts`).
- **Web**: Vercel không dựng preview cho nhánh `claude/**` (`vercel.json` `git.deploymentEnabled`, SRS-247) và bỏ qua bản dựng `main` khi lần đẩy không đổi file web (`ignoreCommand`, SRS-248 — thêm thư mục web mới thì thêm vào danh sách đó). Next.js 15 + TS + Tailwind 4 ở root (`app/`, `components/`, `lib/`, `public/`), Bun (`bun.lock`), Vercel. Đọc Supabase bằng publishable key qua RLS; mô tả listing luôn qua `sanitizeDescription()`.
- **Kho tệp = Supabase Storage**: ảnh căn `listing-public/<uuid tin>/` (web đọc `listing_media` + `listing_photos_v`); sổ đỏ / giấy tờ / tệp dự án `listing-private` (`kho_anh.py`). `masterdb-raw` cố ý không có policy (chỉ `service_role`) — đừng trỏ web vào. `listing-photos` đã khoá.
- **Logging lõi**: lõi không cấu hình `logging` nên `log.info` KHÔNG ra tệp log — log để truy lỗi phải là `warning` (SRS-233). Đọc log (tệp trong `C:\aond\logs` trên 146): `bash bot/tests/doc-log-loi.sh [số dòng]` từ máy ssh được vào 146 (SRS-405).

### 6.2 Luật đang áp — lõi bot

Chi tiết (ghi ô tin, dự án, địa chỉ, bản nháp, giọng, phí, phía mua, gửi chủ động, cache) ở `.claude/luat-dang-ap.md` §6.2 — **đọc trước khi sửa `src/aioi/`**. Sáu luật hay sai nhất:
- **Giọng: lời bot phải như người thật nhắn Zalo** (mục tiêu + quyết định cứng `docs/06` §6.8; dựng / sửa `docs/07` SRS-5.6). Lời lạ thì đọc chat thật, sửa ở gốc hoặc viết lại câu trong `GIONG` — KHÔNG thêm dòng cấm / đếm từ / câu mẫu cho model chép / lưới soát giọng, không chép luật cũ từ lịch sử git / file lưu trữ.
- Ô tin chỉ ghi điều KHÁCH nói (bằng chứng nằm nguyên trong lời khách, `Engine._loc_o_tin`, SRS-73); việc bot tự giao làm theo ý AI đọc, không so nguyên văn (SRS-281).
- Một nguồn: phí `revenue.py` / `prompts.muc_phi` (đừng gõ tay "1%"), giọng `giong.py` (GIONG + xưng hô của lượt + làm sạch lời), bảng xưng hô `xung_ho.py`, câu mẫu `cau_mau.MAC_DINH` (+ migration `*_cau_mau_*`).
- Tối đa MỘT câu hỏi mỗi lượt; mỗi lượt MỘT khối "ƯU TIÊN LƯỢT NÀY"; không mở đầu "Dạ", không gọi khách "bạn" (gọi "mình" được từ 26/11/2026, SRS-546).
- Đổi hành vi theo ý khách: đưa quyết định cho AI (đọc theo nghĩa), KHÔNG thêm từ khoá vào regex.
- Khối cố định trong prompt đặt TRƯỚC `RANH_GIOI_CACHE`, dữ liệu đổi mỗi lượt đặt sau.

### 6.3 Quyết định chủ dự án — không đưa ra bàn lại, không chấm là lỗi khi review

- Supabase gói Free (không sao lưu) và bridge zca-js trên Zalo clone.
- Tin thử (`mogi_thu`, `seed_thu`) cứ để hiện trên web và cho bot gợi, vì chưa có khách mua thật (13/12/2026) — đừng ẩn, đừng hỏi lại; xem lại khi có khách mua thật.
- Văn tin rao thêm ý chung ("phù hợp ở kết hợp kinh doanh") — "kệ". Lời chat suy từ dữ kiện khách nói ("hẻm 3m thì ô tô nhỏ vào được") là OK.
- Theo bản anh Luận: khách duyệt bản nháp thì hỏi "có biết phí môi giới chưa"; gửi model 30 tin gần nhất. Khẳng định thị trường / đoán ý người mua: "để đó, ổn".
- Hạng Đồng / Bạc / Vàng trong prompt: GIỮ.
- Khách chấm sao AI một lần (SRS-104); dữ liệu dự án chủ dự án nhập tay (`chac_chan:`) thắng ngay (SRS-96).
- Phí thuê viết "0.75 tháng tiền thuê"; khách duyệt tin → "Em xin phép đăng tin ạ!".

### 6.4 DB, migration · 6.5 Web

Chi tiết ở `.claude/luat-dang-ap.md` §6.4 / §6.5 — **đọc trước khi đụng DB / migration / web**. Gốc: schema đổi phải qua file `bot/supabase/migrations/`, chạy thử trong giao dịch huỷ rồi áp luôn cùng lượt (§7 bước 4, SRS-464); `schema.sql` sinh lại bằng `node scripts/sinh-schema.mjs` (máy có khoá) — không có khoá thì dán `pg_get_functiondef` / DDL lấy từ DB, không viết tay theo trí nhớ; view mới `revoke` trước khi `grant`.

## 6b. Nguồn thiết kế

`design/` và Figma đã xoá 08/09/2026 (OPEN-45 đóng). Nguồn thiết kế: `docs/06-ui-design.md` và code (`app/globals.css` là token thật). Không dựng lại Figma trừ khi chủ dự án yêu cầu.

## 7. Cổng kiểm & triển khai

Quy trình đầy đủ: `docs/11-quy-trinh.md`. Bản rút gọn cho agent: `.claude/skills/ba-pipeline/SKILL.md`.
Phiên cloud có hook `SessionStart` (`.claude/hooks/session-start.sh`) cài sẵn phụ thuộc Python + Bun.

### 7.1 Kiểm tra khoanh vùng thông minh (Smart Scoping — chống tràn ngữ cảnh)
*Quyết định chủ dự án 06/11/2026 (SRS-5.1zzzzzzz387): TUYỆT ĐỐI KHÔNG chạy kiểm tra máy móc toàn bộ trước mọi commit nhỏ làm tràn bộ nhớ token và làm chậm phiên.*
- **Commit nháp / lưu tiến độ (WIP):** Commit tự do không cần test.
- **Sửa tài liệu (`docs/`):** nếu kiểm thì CHỈ chạy `bun run truyvet` (1–2 giây) trước khi push. Không build web, không test bot.
- **Sửa web / UI (`app/`, `components/`):** CHỈ chạy `bun run kieu` (type-check nhanh) khi hoàn tất việc sửa web.
- **Sửa lõi Python (`src/aioi/`):** kiểm cú pháp (`ast.parse`), đưa lên 146, thử bằng tin thật khi cần. Không viết file pytest mới (bộ pytest đã gỡ 13/11/2026).
- **Kiểm tra toàn bộ (`bun run kiem`):** Không bắt buộc — chạy khi tự thấy cần (chủ dự án 11/11: không chờ test xanh đỏ).

```bash
bun run kiem       # kiểm tra toàn bộ — khi cần
bun run truyvet    # scripts/soat-truy-vet.sh: ID gãy, FR thiếu truy vết, PII trong docs, khoá service_role, raw.githubusercontent
bun run test:sec   # TS-SEC trên DB thật (cần Internet); thoát 2 = "chưa kiểm được", không phải "đạt"
```

- CI `kiem.yml` vẫn còn trên Actions nhưng KHÔNG phải cổng chặn — không chờ, không cần xanh (chủ dự án 11/11).
- Đổi `src/aioi/` trên `main` → `bash scripts/trien-khai-146.sh` đưa lõi lên 146 (lõi khởi động lại ~1 phút). Không còn workflow tự cài (`tu-cai-vps.yml` đã gỡ 08/11). Đổi `bot/bridge-zca/` thì cập nhật bridge trên 146 bằng tay.

**Vòng giao việc của agent** (chủ dự án 11/11/2026: "giờ tôi bảo bạn sửa gì là bạn sửa luôn không có cl hay test xanh đỏ gì hết"; "xóa cái luật cl pr" — thay SRS-265 / 297 / 379):
1. `git pull origin main` trước khi sửa (nhiều phiên song song). Đọc mục SRS liên quan (`grep -n "<từ khoá>" docs/07*.md`).
2. Sửa → commit THẲNG `main` → push. KHÔNG mở PR, KHÔNG chờ CI / test xanh đỏ. Test chỉ chạy khi chính mình cần để biết code chạy được.
3. **Sửa MỘT lần là xong cả ba nơi** (chủ dự án 11/11: "sửa 1 lần là từ code repo db và máy 146 đều dc sửa luôn"): code trên `main`, DB, máy 146 — trong cùng lượt, không hỏi lại.
   - Đổi `src/aioi/` → `bash scripts/trien-khai-146.sh` (lõi khởi động lại ~1 phút, có sao lưu `C:\aond\backup\src_*`).
   - Đổi `bot/bridge-zca/` → chép tay lên 146 rồi khởi động lại task "AOND Zalo Bridge".
   - Đổi công tắc env → sửa cả `bot/cau-hinh-loi.env` lẫn `C:\aond\aond_core\.env` trên 146.
4. Đổi DB → file `bot/supabase/migrations/`, chạy thử trong giao dịch huỷ, rồi ÁP LUÔN cùng lượt và commit file cùng lúc.
5. Docs: mỗi thay đổi MỘT mục SRS ở docs/07, đi chung commit. Luật bí mật (mục 5) giữ nguyên.
- **Bắn thử production / bộ chấm / giám khảo: đã gỡ** (14–16/11/2026, SRS-497 / 498 — tốn tiền API). Thử lời bot bằng tin Zalo thật hoặc đọc chat thật trong DB; đọc log lõi bằng `bot/tests/doc-log-loi.sh` (`bot/tests/lib/may146.sh`: ssh vào 146, chỉ đọc). Ô Actions còn lại: nạp dữ liệu `nap-duong` / `nap-giao-lo` / `nap-ranh-gioi` / `nap-tin-mau` / `nap-luat`; đo tìm nhà `do-tim-nha`.
- Người và máy dùng chung script trong `package.json` — đừng gõ lệnh rời.

**Skill PM mượn ngoài** (`phuryn/pm-skills`, MIT; khai ở `.claude/settings.json`, không ghim commit): chỉ làm khung trình bày, kết quả đổi sang tiếng Việt và gắn ID tay. Đã dùng: `/product-strategy` (`docs/00 §0.4`), `/north-star-metric` (`§0.5`), `/strategy-red-team` (`§0.7`), `/intended-vs-implemented`, `/test-scenarios`, `/job-stories`.

## 8. Dùng với Cline (VS Code, chạy local)

`.clinerules/` có luật dự án tự nạp + 3 workflow: `/ba-pipeline.md`, `/soat-truy-vet.md`, `/review-docs.md`. Claude Code và Cline dùng chung nguồn sự thật (`docs/`) — đổi quy ước thì cập nhật cả hai bên.

## 9. Agent vai phụ (`.claude/agents/`)

| Agent | Việc | Khi nào |
|---|---|---|
| `soat-truy-vet` | Soát ID gãy, truy vết thiếu, số đếm lệch, PII | Khi đụng docs/ (không chạy từng commit nhỏ) |
| `reviewer` | Review diff theo checklist BA, chỉ báo finding | Khi được yêu cầu review |
