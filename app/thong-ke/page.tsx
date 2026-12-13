// Thống kê giá theo quận, phường (FR-120 — port ý tưởng từ NhaDat-Radar /thong-ke, tính từ chính kho tin của mình). SSR + ISR 1h.
// SRS-5.1zzzzzzz562: cả kho chứ không riêng Quận 5; nhà, căn hộ, đất tính riêng vì giá mỗi m² ba loại không so được với nhau.
import type { Metadata } from "next";
import Link from "next/link";
import { docHet } from "@/lib/doc-db";
import { supabase, TRANG_THAI_HIEN } from "@/lib/supabase";
import { zaloLink } from "@/lib/format";

export const revalidate = 3600;
export const metadata: Metadata = {
  title: "Giá nhà đất Sài Gòn & Long An theo quận, phường",
  description:
    "Giá rao trung bình mỗi m² của nhà phố, căn hộ và đất ở Sài Gòn, Long An theo từng quận, phường, tính từ tin đang rao trên AI Ơi Nhà Đất.",
};

const VND = new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 0 });

const NHOM = [
  { ten: "Nhà phố, nhà cấp 4, biệt thự", loai: ["nha_pho", "nha_cap4", "biet_thu"] },
  { ten: "Căn hộ chung cư", loai: ["chung_cu"] },
  { ten: "Đất", loai: ["dat"] },
];

type Tin = { district: string | null; ward: string | null; property_type: string | null; price_vnd: number; area_m2: number };
type Dong = { ten: string; count: number; avg: number };

// "Quận Gò Vấp" và "Gò Vấp" là một; quận số giữ chữ "Quận" để /mua-ban lọc đúng tên.
const tenQuan = (d: string) => (/^Quận \d+$/.test(d) ? d : d.replace(/^(Quận|Huyện|Thành phố|Thị xã|TP\.?)\s+/, ""));

/** Giá rao trung bình / m² theo khoá, bỏ nhóm dưới 2 tin, đắt trước. */
function gop(tin: Tin[], khoa: (t: Tin) => string | null | undefined): Dong[] {
  const m = new Map<string, number[]>();
  for (const t of tin) {
    const k = khoa(t)?.trim();
    if (k) m.set(k, [...(m.get(k) ?? []), Number(t.price_vnd) / Number(t.area_m2)]);
  }
  return [...m]
    .filter(([, g]) => g.length >= 2)
    .map(([ten, g]) => ({ ten, count: g.length, avg: g.reduce((a, b) => a + b, 0) / g.length }))
    .sort((a, b) => b.avg - a.avg);
}

function Hang({ d, max, href, phuong }: { d: Dong; max: number; href: string; phuong?: boolean }) {
  return (
    <Link
      href={href}
      className={`flex items-center gap-4 border-b border-line px-5 transition last:border-0 hover:bg-cream ${phuong ? "py-2.5 text-sm" : "py-3.5"}`}
    >
      <span className={`w-28 shrink-0 sm:w-48 ${phuong ? "pl-3 text-mute sm:pl-5" : "font-semibold"}`}>{d.ten}</span>
      <span className="relative h-2 flex-1 overflow-hidden rounded-full bg-cream">
        <span
          className={`absolute inset-y-0 left-0 rounded-full ${phuong ? "bg-brand/30" : "bg-brand/70"}`}
          style={{ width: `${(d.avg / max) * 100}%` }}
        />
      </span>
      <span className={`w-24 text-right tabular-nums sm:w-28 ${phuong ? "font-semibold text-navy" : "font-bold text-brand"}`}>
        {VND.format(Math.round(d.avg / 1_000_000))} tr/m²
      </span>
      <span className="hidden w-14 text-right text-xs text-mute tabular-nums sm:block">{d.count} tin</span>
    </Link>
  );
}

export default async function Page() {
  const tin = (await docHet<Tin>((tu, den) => supabase
    .from("tin_cong_khai")
    .select("district, ward, property_type, price_vnd, area_m2")
    .eq("deal", "ban")
    .in("status", TRANG_THAI_HIEN) // FR-139: thống kê trên tin đang bán
    .in("property_type", NHOM.flatMap((n) => n.loai))
    .gt("price_vnd", 0)
    .gt("area_m2", 0)
    .order("id").range(tu, den), "thống kê giá")).filter((t) => t.district);

  const khoi = NHOM.map((n) => {
    const cua = tin.filter((t) => n.loai.includes(t.property_type ?? ""));
    const quan = gop(cua, (t) => tenQuan(t.district!)).map((q) => ({
      ...q,
      phuong: gop(cua.filter((t) => tenQuan(t.district!) === q.ten), (t) => t.ward),
    }));
    return { ...n, quan, so: cua.length, max: Math.max(1, ...quan.flatMap((q) => [q.avg, ...q.phuong.map((p) => p.avg)])) };
  }).filter((k) => k.quan.length > 0);

  return (
    <div className="mx-auto max-w-4xl px-4 py-10">
      <h1 className="text-3xl font-extrabold [text-wrap:balance]">
        Giá nhà đất Sài Gòn & Long An - nhìn theo quận, phường
      </h1>
      <p className="mt-2 max-w-xl text-mute">
        Tính từ {tin.length} tin đang rao bán có đủ giá và diện tích trên AI Ơi Nhà Đất.
        Đây là giá rao, không phải giá chốt - muốn biết giá chốt thật của khu nào,
        nhắn tụi em.
      </p>

      {khoi.map((k) => (
        <section key={k.ten} className="mt-8">
          <h2 className="text-xl font-extrabold">
            {k.ten} <span className="text-sm font-semibold text-mute tabular-nums">{k.so} tin</span>
          </h2>
          <div className="mt-3 overflow-hidden rounded-king border border-line bg-white">
            {k.quan.flatMap((q) => {
              const loc = `loai=${k.loai.join(",")}&quan=${encodeURIComponent(q.ten)}`;
              return [
                <Hang key={q.ten} d={q} max={k.max} href={`/mua-ban?${loc}`} />,
                ...q.phuong.map((p) => (
                  <Hang key={`${q.ten}/${p.ten}`} d={p} max={k.max} href={`/mua-ban?${loc}&phuong=${encodeURIComponent(p.ten)}`} phuong />
                )),
              ];
            })}
          </div>
        </section>
      ))}
      {khoi.length === 0 && (
        <p className="mt-8 rounded-king border border-line bg-white p-8 text-center text-mute">
          Chưa đủ dữ liệu để thống kê - quay lại sau vài ngày nữa.
        </p>
      )}

      <p className="mt-3 text-xs text-mute/70">
        Giá trung bình mỗi m² của từng loại, làm tròn. Quận, phường có dưới 2 tin không được tính để tránh lệch. Mặt bằng, kho xưởng,
        toà nhà, đất nông nghiệp không nằm trong bảng này.
      </p>

      <a
        href={zaloLink("thongke")}
        className="mt-8 inline-block rounded-md bg-zalo px-6 py-3 font-bold text-white transition hover:opacity-90 active:scale-[0.98]"
      >
        Hỏi giá thật khu anh chị đang nhắm
      </a>
    </div>
  );
}
