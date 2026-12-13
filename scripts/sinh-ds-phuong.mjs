#!/usr/bin/env bun
// sinh-ds-phuong.mjs — sinh lại bot/supabase/functions/_shared/extraction/ds-phuong.ts (bản CODE của bảng `wards`, cho form
// /admin/dang-tin, /quan-ly) và lib/ds-phuong-cu.ts (phường cũ → mới, cho ô tìm của web — SRS-5.1zzzzzzz562) từ migration dữ liệu 20260915a qua bộ nạp của DB giả e2e (`napPhuongThat`) — một chỗ đọc migration, nên DB giả và
// bảng thật không lệch nhau. Bảng phường CŨ của bot (`phuong_cu`) ở DB, lõi Python tra qua REST.
//
//   bun scripts/sinh-ds-phuong.mjs          ghi lại file
//   bun scripts/sinh-ds-phuong.mjs --kiem   chỉ so: lệch → thoát 1 (bot/tests/phuong-cu-truoc-2025.mjs gọi)
//
// Thêm dòng phường cũ = sửa migration dữ liệu (file mới), rồi chạy lệnh này. KHÔNG sửa tay ds-phuong.ts.
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { napPhuongCuThat, napPhuongThat } from "../bot/tests/lib/phuong-that.mjs";

const DICH = new URL("../bot/supabase/functions/_shared/extraction/ds-phuong.ts", import.meta.url);
const DICH_CU = new URL("../lib/ds-phuong-cu.ts", import.meta.url);

export async function noiDungDsPhuong() {
  const moi = napPhuongThat().map((w) => [w.ten, w.ten_day_du, w.quan_cu]);
  return [
    `// ds-phuong.ts — DỮ LIỆU (không phải luật): ${moi.length} phường / xã mới TP.HCM (NQ 1685, bảng \`wards\`, migration 20260915a) — danh sách`,
    "// chọn phường của form /admin/dang-tin. SINH TỰ ĐỘNG — đừng sửa tay; sinh lại bằng `bun scripts/sinh-ds-phuong.mjs` khi migration dữ",
    "// liệu wards đổi. Phường cũ trước 07/2025 → phường mới: bảng `phuong_cu` (DB), lõi Python tra.",
    "",
    "/** [tên ngắn, tên đầy đủ, quận cũ] */",
    `export const PHUONG_MOI: ReadonlyArray<readonly [string, string, string]> = ${JSON.stringify(moi)};`,
    "",
  ].join("\n");
}

/** Phường cũ → phường mới cho web: chỉ giữ cặp (phường cũ, quận cũ) về ĐÚNG MỘT phường mới. */
export async function noiDungDsPhuongCu() {
  const dayDu = new Map(napPhuongThat().map((w) => [w.ten, w.ten_day_du]));
  const gom = new Map();
  for (const c of await napPhuongCuThat()) {
    const k = JSON.stringify([c.ten, c.quan_cu]);
    gom.set(k, (gom.get(k) ?? new Set()).add(dayDu.get(c.phuong_moi)));
  }
  const ds = [...gom].filter(([, m]) => m.size === 1).map(([k, m]) => [...JSON.parse(k), ...m]);
  return [
    `// ds-phuong-cu.ts — DỮ LIỆU: ${ds.length} phường / xã cũ về đúng một phường mới (migration 20260930a + 20261009d). Phường tách về nhiều`,
    "// phường mới không có ở đây. SINH TỰ ĐỘNG — đừng sửa tay; sinh lại bằng `bun scripts/sinh-ds-phuong.mjs`.",
    "",
    "/** [phường cũ, quận cũ, tên đầy đủ phường mới] */",
    `export const PHUONG_CU: ReadonlyArray<readonly [string, string, string]> = ${JSON.stringify(ds)};`,
    "",
  ].join("\n");
}

if (import.meta.main) {
  const kiem = process.argv.includes("--kiem");
  for (const [dich, moi] of [[DICH, await noiDungDsPhuong()], [DICH_CU, await noiDungDsPhuongCu()]]) {
    const ten = dich.pathname.split("/").pop();
    const cu = existsSync(dich) ? readFileSync(dich, "utf8") : "";
    if (cu === moi) console.log(`${ten} khớp migration dữ liệu`);
    else if (kiem) { console.log(`${ten} LỆCH migration dữ liệu — chạy: bun scripts/sinh-ds-phuong.mjs`); process.exitCode = 1; }
    else { writeFileSync(dich, moi); console.log(`đã ghi lại ${ten}`); }
  }
}
