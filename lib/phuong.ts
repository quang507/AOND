// SRS-5.1zzzzzzz562: tên phường khách gõ (mới, hoặc cũ kèm quận) → `wards.ten_day_du`, giá trị duy nhất cột `listings.ward` nhận.
// Phường cũ tách về nhiều phường mới thì không có trong bảng → trả undefined, nơi gọi bỏ lọc phường và giữ quận.
import { PHUONG_MOI } from "@/bot/supabase/functions/_shared/extraction/ds-phuong";
import { PHUONG_CU } from "@/lib/ds-phuong-cu";

const boDau = (s: string) =>
  s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/[đĐ]/g, "d").toLowerCase().replace(/\s+/g, " ").trim();
const boCap = (s: string) => boDau(s).replace(/^(phuong|xa|thi tran|dac khu|quan|huyen|thanh pho|thi xa|tp\.?) (?!\d)/, "");

const MOI = new Map(PHUONG_MOI.map(([ten, dayDu]) => [boDau(ten), dayDu]));
const CU = new Map<string, Array<readonly [string, string]>>();
for (const [ten, quan, moi] of PHUONG_CU) CU.set(boCap(ten), [...(CU.get(boCap(ten)) ?? []), [boCap(quan), moi]]);
const TEN = [...new Set([...MOI.keys(), ...CU.keys()])].filter((t) => !/\d/.test(t)).sort((a, b) => b.length - a.length);

/** "Phường 5" + "Quận 5" → "Phường An Đông"; "phường Chợ Quán" → "Phường Chợ Quán". Phường số bắt buộc có quận. */
export function phuongMoi(ten: string, quan?: string): string | undefined {
  const k = boCap(ten);
  if (MOI.has(k)) return MOI.get(k);
  const cung = CU.get(k) ?? [];
  const trongQuan = quan ? cung.filter(([q]) => q === boCap(quan)) : [];
  const ds = new Set((trongQuan.length || /\d/.test(k) ? trongQuan : cung).map(([, moi]) => moi));
  return ds.size === 1 ? [...ds][0] : undefined;
}

/** Cụm phường trong câu ĐÃ BỎ DẤU ("phuong 5", "p5", "phuong cho quan"): tên + vị trí, tên dài nhất thắng. */
export function timPhuong(t: string): { ten: string; tu: number; den: number; ro: boolean } | undefined {
  const so = /(^|[^a-z])(phuong|p)\.?\s*(\d{1,2})(?![0-9])/.exec(t);
  if (so) return { ten: `Phường ${Number(so[3])}`, tu: so.index + so[1].length, den: so.index + so[0].length, ro: so[2] === "phuong" };
  for (const m of t.matchAll(/(^|[^a-z])(phuong|xa|p)(\.\s*|\s+)(?=[a-z])/g)) {
    const tu = m.index + m[0].length;
    const ten = TEN.find((x) => t.startsWith(x, tu) && !/[a-z0-9]/.test(t[tu + x.length] ?? ""));
    if (ten) return { ten, tu: m.index + m[1].length, den: tu + ten.length, ro: m[2] !== "p" };
  }
  return undefined;
}
