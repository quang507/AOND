#!/usr/bin/env bun
// tien-ich.mjs — "TÌM NHÀ GẦN BỆNH VIỆN 1 KM" (11/09/2026).
//
// Hàm thuần (19/10/2026: nửa đọc câu khách mua `docGanTienIch` gỡ cùng bot TypeScript):
//   `_shared/geocode.ts`: địa chỉ tin → câu tra Nominatim (BỎ số nhà, có nấc
//      không quận / không dấu), khoảng cách.
// SQL `tin_gan_tien_ich` / `khoang_cach_m` dùng cùng công thức khoảng cách.
import {
  khoangCachM, queriesDuAn, queriesFor, tenDuong, trongVung,
  trongVungQuan, viewboxQuan, vungQuan,
} from "../supabase/functions/_shared/geocode.ts";

let dat = 0, hong = 0;
const la = (ten, thuc, mong) => {
  const ok = JSON.stringify(thuc) === JSON.stringify(mong);
  if (ok) { dat++; console.log(`\x1b[32m✓\x1b[0m ${ten}`); }
  else { hong++; console.log(`\x1b[31m✗\x1b[0m ${ten}\n    thật ${JSON.stringify(thuc)}\n    mong ${JSON.stringify(mong)}`); }
};
const dung = (ten, ok, chiTiet = "") => la(ten + (ok ? "" : ` — ${chiTiet}`), !!ok, true);

console.log("2. ĐỊA CHỈ → CÂU TRA (không số nhà)\n");
la("tenDuong: hẻm + số", tenDuong("hẻm 12 Hồ Ngọc Lãm"), "Hồ Ngọc Lãm");
la("tenDuong: số/số + phường sau phẩy", tenDuong("123/45 Nguyễn Trãi, P.3"), "Nguyễn Trãi");
la("tenDuong: số nhà + hẻm", tenDuong("số 5 hẻm 12 Trần Hưng Đạo"), "Trần Hưng Đạo");
la("tenDuong: 'Đường 3/2' giữ nguyên", tenDuong("Đường 3/2"), "Đường 3/2");
la("tenDuong: mặt tiền", tenDuong("mặt tiền Trần Hưng Đạo"), "Trần Hưng Đạo");
la("tenDuong: 12A", tenDuong("12A Hùng Vương"), "Hùng Vương");
la("tenDuong: chỉ có số → rỗng", tenDuong("123"), "");

const ehome = queriesFor({ location_raw: "hẻm 12 Hồ Ngọc Lãm", street: null, ward: null, district: "Quận 8", quan_mac_dinh: false });
dung("ehome 3 (11/09): có nấc không quận, không dấu — câu duy nhất Nominatim trả điểm",
  ehome.some((c) => c.q === "Ho Ngoc Lam, Ho Chi Minh City" && c.muc === "duong"), JSON.stringify(ehome));
dung("KHÔNG câu tra nào mang số nhà/số hẻm", ehome.every((c) => !/\b12\b/.test(c.q)), JSON.stringify(ehome));
la("câu đầu hẹp nhất: đường + quận + thành phố", ehome[0], { q: "Hồ Ngọc Lãm, Quận 8, Thành phố Hồ Chí Minh", muc: "duong" });

const q5 = queriesFor({ location_raw: "12 Nguyễn Trãi", street: null, ward: "Phường 3", district: "Quận 5", quan_mac_dinh: true });
dung("quận mặc định (chưa rõ) → không dán 'Quận 5' vào câu tra", q5.every((c) => !/Quận 5|Quan 5/.test(c.q)), JSON.stringify(q5));
const ngoai = queriesFor({ location_raw: "đường ĐT830", street: null, ward: null, district: "Bến Lức, Long An", quan_mac_dinh: false });
dung("tỉnh lân cận → đuôi 'Việt Nam', không phải TP.HCM", ngoai.every((c) => !/Hồ Chí Minh|Ho Chi Minh/.test(c.q)), JSON.stringify(ngoai));
const soChung = queriesFor({ location_raw: "Đường số 7", street: null, ward: "Phường An Lạc", district: null, quan_mac_dinh: false });
dung("'Đường số 7' trùng khắp nơi → luôn kèm phường", soChung.filter((c) => c.muc === "duong").every((c) => /An Lac|An Lạc/.test(c.q)), JSON.stringify(soChung));
const chiPhuong = queriesFor({ location_raw: null, street: null, ward: "Phường 4", district: "Quận 5", quan_mac_dinh: false });
dung("chỉ có phường → mức 'phuong' (không dùng đo 1 km)", chiPhuong.length > 0 && chiPhuong.every((c) => c.muc === "phuong"), JSON.stringify(chiPhuong));
// 14/09/2026 (bắn thật): "bán đất Củ Chi" chỉ có huyện — trước không có câu tra nào.
const chiHuyen = queriesFor({ location_raw: null, street: null, ward: null, district: "Huyện Củ Chi", quan_mac_dinh: false });
dung("chỉ có huyện → câu tra tâm huyện, mức 'quan'", chiHuyen.length > 0 && chiHuyen.every((c) => c.muc === "quan") && chiHuyen[0].q === "Huyện Củ Chi, Thành phố Hồ Chí Minh", JSON.stringify(chiHuyen));
dung("chỉ có quận MẶC ĐỊNH (chưa ai nói) → không tra gì", queriesFor({ location_raw: null, street: null, ward: null, district: "Quận 5", quan_mac_dinh: true }).length === 0);
dung("có phường thì KHÔNG lùi về tâm quận", chiPhuong.every((c) => c.muc !== "quan"), JSON.stringify(chiPhuong));
dung("có đường thì KHÔNG lùi về tâm quận", ehome.every((c) => c.muc !== "quan"), JSON.stringify(ehome));
dung("street (cột đã bóc) thắng location_raw", queriesFor({ location_raw: "nhà đẹp gần chợ", street: "Hồ Ngọc Lãm", ward: null, district: null, quan_mac_dinh: false })[0]?.q === "Hồ Ngọc Lãm, Thành phố Hồ Chí Minh");

const da = queriesDuAn({
  name: "Glory Heights - Vinhomes Grand Park", location_raw: "Vành Đai 3, Phường Long Bình, Quận 9 (TP. Thủ Đức), TPHCM",
  ward: "Phường Long Bình", district: "Quận 9 (TP. Thủ Đức)",
});
la("dự án: TÊN trước (bỏ phần sau ' - '), có dấu rồi không dấu", da.slice(0, 2).map((c) => c.q),
  ["Glory Heights, Thành phố Hồ Chí Minh", "Glory Heights, Ho Chi Minh City"]);
dung("dự án: sau tên là địa chỉ", da.some((c) => c.q === "Vành Đai 3, Thành phố Hồ Chí Minh"), JSON.stringify(da));
dung("dự án: giữ số nhà (địa chỉ dự án công khai)",
  queriesDuAn({ name: "Landmark 81", location_raw: "208 Nguyễn Hữu Cảnh, Phường 22, Quận Bình Thạnh, TPHCM", ward: null, district: "Quận Bình Thạnh" })
    .some((c) => c.q === "208 Nguyễn Hữu Cảnh, Thành phố Hồ Chí Minh"));

// Khoá vùng quanh quận cũ — bắt từ lượt chạy thật 11/09: "Trần Bình Trọng, Q5"
// ra một đường cùng tên cách ~7 km.
const v5 = vungQuan("Quận 5");
dung("vungQuan: Quận 5 → tâm + bán kính 4 km", v5 && Math.abs(v5.lat - 10.754) < 0.01 && v5.r_km === 4, JSON.stringify(v5));
dung("vungQuan: 'Q.5', 'Quận 9 (TP. Thủ Đức)', 'Huyện Bình Chánh', 'Quận Bình Thạnh' đều nhận",
  vungQuan("Q.5")?.r_km === 4 && vungQuan("Quận 9 (TP. Thủ Đức)")?.r_km === 10 && !!vungQuan("Huyện Bình Chánh") && !!vungQuan("Quận Bình Thạnh"));
dung("vungQuan: tỉnh ngoài / chưa rõ → null (không khoá vùng)", vungQuan("Bến Lức, Long An") === null && vungQuan(null) === null);
dung("11/09 thật: điểm 'Trần Bình Trọng' 10.8125,106.6882 (đường khác, ~7 km) → LOẠI cho Quận 5", !trongVungQuan(10.8125, 106.6882, v5));
dung("… điểm Trần Bình Trọng thật ở Quận 5 → nhận", trongVungQuan(10.7585, 106.6806, v5));
dung("11/09 thật: Hồ Ngọc Lãm 10.7229,106.6107 vẫn nhận cho Quận 8", trongVungQuan(10.7229, 106.6107, vungQuan("Quận 8")));
const hop = viewboxQuan(v5).split(",").map(Number);
dung("viewboxQuan: hộp trái,trên,phải,dưới bao tâm quận",
  hop[0] < v5.lng && hop[2] > v5.lng && hop[1] > v5.lat && hop[3] < v5.lat, viewboxQuan(v5));

dung("trongVung: Hồ Ngọc Lãm", trongVung(10.7229, 106.6107));
dung("trongVung: Hà Nội bị chặn (trùng tên đường)", !trongVung(21.03, 105.85));
dung("trongVung: tỉnh ngoài dùng khung Nam Bộ", trongVung(10.64, 106.48, true) && !trongVung(21.03, 105.85, true));

console.log("\n3. KHOẢNG CÁCH + KHO TIỆN ÍCH NẠP SẴN\n");
const motDo = khoangCachM(10, 106, 11, 106);
dung("khoangCachM: 1 độ vĩ ≈ 111,2 km", Math.abs(motDo - 111195) < 5, String(motDo));
{
  // SRS-5.1zzzzzzz568: tin mới tính tiện ích từ kho `tien_ich` nạp sẵn. Đỏ khi: edge quay lại hỏi Overpass cho từng tin.
  const { readFileSync } = await import("node:fs");
  const src = readFileSync(new URL("../supabase/functions/geocode-listings/index.ts", import.meta.url), "utf8");
  dung("geocode-listings đọc kho qua tien_ich_gan_diem, không gọi Overpass từng tin",
    /rpc\("tien_ich_gan_diem"/.test(src) && !/tra_overpass|interpreter/.test(src), "geocode-listings/index.ts");
}

console.log(`\n${dat} đạt, ${hong} hỏng`);
process.exit(hong ? 1 : 0);
