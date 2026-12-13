// geocode-listings — điền lat/lng cho listing từ địa chỉ (FR-122) và nạp tiện
// ích quanh nó (11/09/2026). Nominatim/OSM free: 1 req/s, có User-Agent. Cache
// theo câu tra để các tin cùng đường dùng chung kết quả.
//
// ĐƯA VÀO REPO 27/08/2026 (soát mã nguồn). Trước đó function này ACTIVE trên
// Supabase từ 25/08 mà KHÔNG có một dòng nào trong git: dựng lại project từ
// repo là mất hẳn, mà sửa hay review thì không có gì để đọc.
//
// 11/09/2026 — "tìm nhà gần bệnh viện cách 1 km": đo thật thì 0/37 tin có toạ
// độ. Hàm này không có cron nên không ai gọi, và câu tra luôn kèm quận có dấu
// — OSM TP.HCM bỏ ranh giới quận từ 07/2025 nên Nominatim trả rỗng. Bản này:
//   - lấy việc qua RPC `tin_can_geocode` (migration 20260911g), cron
//     `geocode-tick` gọi 10 phút một lần khi CÓ việc;
//   - câu tra dựng ở `_shared/geocode.ts`: bỏ số nhà (toạ độ chỉ tới mức
//     đường, đúng lời /ban-do hứa), thêm nấc không quận, nấc không dấu;
//   - có toạ độ thì ghi `tien_ich_gan` từ kho `tien_ich` nạp sẵn (SRS-5.1zzzzzzz568,
//     `nap_tien_ich_vung` mỗi tháng) — không gọi Overpass cho từng tin nữa.
import { serviceClient } from "../_shared/claude.ts";
import { congBiMat } from "../_shared/gate.ts";
import {
  laTinhNgoai, queriesDuAn, queriesFor, trongVung, trongVungQuan, viewboxQuan, type VungQuan, vungQuan,
} from "../_shared/geocode.ts";

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const CHAN_THOI_GIAN_MS = 110_000; // dưới wall-clock 150s; chạy lại là tiếp

type Viec = {
  id: string; location_raw: string | null; street: string | null; ward: string | null;
  district: string | null; quan_mac_dinh: boolean; lat: number | null; lng: number | null;
  toa_do_muc: string | null; du_an_lat: number | null; du_an_lng: number | null;
};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const loiChu = (e: unknown) => e instanceof Error ? e.message : String(e);

Deno.serve(async (req) => {
  const db = serviceClient();

  // ── CỔNG (soát bảo mật 29/08/2026) ───────────────────────────────────────
  // Gọi bằng publishable key từng CHẠY được: người lạ bắn vòng lặp gọi
  // Nominatim/OSM bằng User-Agent của dự án (dễ ăn ban IP của bên thứ ba) và
  // ghi đè toạ độ tin. 02/09 (FR-171 k): dùng cổng chung `_shared/gate.ts`.
  const chan = await congBiMat(req, db, "geocode-listings");
  if (chan) return chan;

  // FR-152: đừng nuốt lỗi — hàm này trả 200 kèm `failed`, không có sổ thì một
  // đợt OSM chặn IP nhìn hệt như "địa chỉ khó tra".
  const ghiLoi = (detail: string) =>
    db.rpc("log_loi", { p_source: "geocode-listings", p_detail: detail.slice(0, 400), p_code: null });

  const { data: viec, error: vErr } = await db.rpc("tin_can_geocode", { p_limit: 40 });
  if (vErr) {
    await ghiLoi(`tin_can_geocode → ${vErr.message}`);
    return json({ error: vErr.message }, 500);
  }

  const cache = new Map<string, [number, number] | null>();
  let updated = 0, failed = 0, calls = 0, poi = 0;
  let lanNominatim = 0;
  const loiMang: string[] = []; // gọi Nominatim hỏng vì mạng (không phải địa chỉ khó tra)
  const t0 = Date.now();

  // `vung`: quận cũ của tin → chỉ tìm trong hộp quanh quận đó (xem vungQuan).
  const traNominatim = async (q: string, vung: VungQuan | null = null): Promise<[number, number] | null> => {
    const hop = vung ? `&viewbox=${viewboxQuan(vung)}&bounded=1` : "";
    const khoa = `${q}|${hop}`;
    if (cache.has(khoa)) return cache.get(khoa)!;
    const cho = 1100 - (Date.now() - lanNominatim);
    if (cho > 0) await sleep(cho);
    lanNominatim = Date.now();
    calls++;
    let point: [number, number] | null = null;
    try {
      // 25/09/2026 (FR-227): gọi thẳng từ edge thì Nominatim trả trang "Access denied" (chặn dải IP Supabase Edge) —
      // sổ lỗi 24–25/09 toàn "Unexpected token 'A'". Nay nhờ DB gọi qua RPC `tra_nominatim` (20260925f), cùng URL và UA.
      const { data: js, error } = await db.rpc("tra_nominatim", { p_q: q, p_viewbox: vung ? viewboxQuan(vung) : null });
      if (error) throw new Error(error.message);
      const r = Array.isArray(js) ? js[0] : null;
      // Khớp cả thành phố/tỉnh (câu tra quá rộng) = không có điểm: ghim vào
      // tâm TP.HCM rồi đo "cách bệnh viện 1 km" là sai cả chục km.
      if (r && !/^(city|state|province|country|municipality|region)$/.test(String(r.addresstype ?? r.type ?? ""))) {
        point = [Number(r.lat), Number(r.lon)];
      }
    } catch (e) {
      loiMang.push(`${q} → ${loiChu(e)}`);
      return null; // không nhớ vào cache: tin sau cùng đường được thử lại
    }
    // Hộp chỉ là gợi ý cho Nominatim; kiểm lại bằng khoảng cách tới tâm quận.
    if (point && vung && !trongVungQuan(point[0], point[1], vung)) point = null;
    cache.set(khoa, point);
    return point;
  };

  for (const row of (viec ?? []) as Viec[]) {
    if (Date.now() - t0 > CHAN_THOI_GIAN_MS) break;
    const luc = new Date().toISOString();
    const loiTruoc = loiMang.length;
    let lat = row.lat, lng = row.lng, muc = row.toa_do_muc;

    // ── Bước 1: toạ độ ──
    if (lat == null || lng == null) {
      let point: [number, number] | null = null;
      let mucMoi: string | null = null;
      if (row.du_an_lat != null && row.du_an_lng != null) {
        point = [row.du_an_lat, row.du_an_lng];
        mucMoi = "du_an";
      } else {
        // 27/10/2026 (SRS-5.1zzzzzzz224): từ điển đường của mình (`duong`, OSM theo phường MỚI, 100% có toạ độ) trước Nominatim. Tin
        // "Dương Bá Trạc, Phường Chánh Hưng" ra tâm phường (cách đường 2,4 km) vì Nominatim chưa biết tên phường mới.
        const tenDuongTin = (row.street ?? "").trim();
        if (tenDuongTin && row.ward) {
          const { data: d, error: dErr } = await db.from("duong").select("lat,lng")
            .eq("loai", "duong").ilike("ten", tenDuongTin).eq("phuong", row.ward).not("lat", "is", null).limit(1);
          if (dErr) await ghiLoi(`duong ${row.id} → ${dErr.message}`);
          else if (d?.length) {
            point = [Number(d[0].lat), Number(d[0].lng)];
            mucMoi = "duong";
          }
        }
      }
      if (!point && !(row.du_an_lat != null && row.du_an_lng != null)) {
        const ngoai = laTinhNgoai(row.district);
        const vung = row.quan_mac_dinh ? null : vungQuan(row.district);
        for (const c of queriesFor(row)) {
          if (Date.now() - t0 > CHAN_THOI_GIAN_MS) break;
          const p = await traNominatim(c.q, vung);
          if (p && trongVung(p[0], p[1], ngoai)) {
            point = p;
            mucMoi = c.muc;
            break;
          }
        }
      }
      if (!point) {
        failed++;
        // Hỏng vì mạng thì lùi 11 giờ để thử lại sau ~1 giờ; địa chỉ khó tra thì 12 giờ.
        const hen = loiMang.length > loiTruoc ? new Date(Date.now() - 11 * 3600e3).toISOString() : luc;
        await db.from("listings").update({ geocode_at: hen }).eq("id", row.id);
        continue;
      }
      [lat, lng] = point;
      muc = mucMoi;
      const { error } = await db.from("listings")
        .update({ lat, lng, toa_do_muc: muc, geocode_at: luc }).eq("id", row.id);
      if (error) {
        await ghiLoi(`ghi toạ độ ${row.id} → ${error.message}`);
        continue;
      }
      updated++;
    }

    // ── Bước 2: tiện ích quanh tin ──
    // Tâm phường / tâm quận-huyện không đủ để đo "cách 1 km" — đánh dấu đã xét, không nạp.
    if (muc === "phuong" || muc === "quan") {
      await db.from("listings").update({ tien_ich_gan: null, tien_ich_at: luc }).eq("id", row.id);
      continue;
    }
    const { data: gan, error: gErr } = await db.rpc("tien_ich_gan_diem", { p_lat: lat, p_lng: lng });
    if (gErr) {
      await ghiLoi(`tien_ich_gan_diem ${row.id} → ${gErr.message}`);
      continue;
    }
    await db.from("listings").update({ tien_ich_gan: gan, tien_ich_at: luc, geocode_at: luc }).eq("id", row.id);
    poi++;
  }

  // ── Bước 3: toạ độ DỰ ÁN (mốc "gần Ehome 3"), chỉ bằng thời gian còn dư ──
  let duAn = 0, duAnHong = 0;
  if (Date.now() - t0 < CHAN_THOI_GIAN_MS - 10_000) {
    const { data: das, error: dErr } = await db.rpc("du_an_can_geocode", { p_limit: 30 });
    if (dErr) await ghiLoi(`du_an_can_geocode → ${dErr.message}`);
    for (const p of (das ?? []) as Array<{ id: string; name: string | null; location_raw: string | null; ward: string | null; district: string | null }>) {
      if (Date.now() - t0 > CHAN_THOI_GIAN_MS) break;
      const ngoai = laTinhNgoai(p.district);
      const vung = vungQuan(p.district);
      let point: [number, number] | null = null;
      for (const c of queriesDuAn(p)) {
        if (Date.now() - t0 > CHAN_THOI_GIAN_MS) break;
        const pt = await traNominatim(c.q, vung);
        if (pt && trongVung(pt[0], pt[1], ngoai)) {
          point = pt;
          break;
        }
      }
      const luc = new Date().toISOString();
      await db.from("projects")
        .update(point ? { lat: point[0], lng: point[1], geocode_at: luc } : { geocode_at: luc })
        .eq("id", p.id);
      if (point) duAn++;
      else duAnHong++;
    }
  }

  if (loiMang.length) await ghiLoi(`nominatim: ${loiMang.length} lượt tra hỏng vì mạng — ${loiMang[0]}`);

  const { data: con } = await db.rpc("tin_can_geocode", { p_limit: 200 });
  return json({
    updated, failed, api_calls: calls, tien_ich_nap: poi,
    du_an: duAn, du_an_hong: duAnHong, con_viec: (con ?? []).length,
  });
});
