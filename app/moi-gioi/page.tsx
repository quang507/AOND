// Trang môi giới (FR-125 — port ý tưởng agents từ NhaDat-Radar).
// Đọc view agents_public: chỉ tên + loại + số tin, không lộ liên hệ (FR-104).
//
// KHÔNG hiện sao/đánh giá nữa (soát 27/08/2026). `sellers.rating_sum` và
// `rating_count` chỉ từng được ghi bởi bảng `ratings` — bảng đó đã xoá theo
// OPEN-23, không còn trigger hay hàm nào đụng tới hai cột đó (kiểm: 0 trigger
// trên `sellers`, 0 hàm nhắc `rating_`, 0 seller có điểm). Để lại phần hiển
// thị nghĩa là hứa với khách một thứ VĨNH VIỄN không xảy ra — mọi môi giới sẽ
// mang nhãn "chưa có đánh giá" tới hết đời. Muốn có điểm NMG thật thì phải
// dựng nguồn ghi mới trước (OPEN-12), rồi hãy đưa lại lên trang.
//
// CŨNG KHÔNG hiện hạng Đồng/Bạc/Vàng (quyết định chủ dự án 27/08/2026: "ẩn hạng
// khỏi web đi" — OPEN-26 phương án b). Hạng vẫn được tính và vẫn xem được trong
// `/admin`; chỉ là chưa đưa ra trước mặt khách. Lý do: kho chưa có giao dịch
// `da_chot` nào nên KHÔNG NGƯỜI NÀO có thể lên Vàng — đưa lên web lúc này là
// dựng một cái thang mà bậc trên cùng bị bịt, đúng lỗi vừa gỡ ở đoạn trên.
// Đưa lại khi có giao dịch thật đầu tiên và khi chốt được hạng kèm quyền lợi gì.
import type { Metadata } from "next";
import Link from "next/link";
import { nemLoi } from "@/lib/doc-db";
import { supabase } from "@/lib/supabase";
import { zaloLink } from "@/lib/format";
import { PT_MG } from "@/lib/phi";

export const revalidate = 3600;
export const metadata: Metadata = {
  title: "Nhà môi giới Sài Gòn & Long An",
  description:
    "Mạng lưới nhà môi giới Sài Gòn và Long An của AI Ơi Nhà Đất, mỗi người chuyên một khu - giữ tối thiểu 10 tin đang rao và tỷ lệ chốt từ 5%.",
};

type Agent = {
  id: string;
  name: string | null;
  listing_count: number;
};

export default async function Page() {
  const { data, error } = await supabase
    .from("agents_public")
    .select("*")
    .order("listing_count", { ascending: false });
  nemLoi(error, "nhà môi giới"); // SRS-5.1zzzzzzz562
  const agents = (data ?? []) as Agent[];

  return (
    <div className="mx-auto max-w-4xl px-4 py-10">
      <h1 className="text-3xl font-extrabold [text-wrap:balance]">Nhà môi giới chuyên từng khu - Sài Gòn & Long An</h1>
      <p className="mt-2 max-w-xl text-mute">
        Mạng lưới môi giới chuyên một quận, giữ tối thiểu 10 tin đang rao. Anh
        chị không cần chọn người - nhắn Zalo là tụi em điều phối.
      </p>

      <div className="mt-8 grid gap-4 sm:grid-cols-2">
        {agents.map((a) => {
          return (
            <div key={a.id} className="flex items-center gap-4 rounded-king border border-line bg-white p-5">
              <span className="grid h-12 w-12 shrink-0 place-items-center rounded-md bg-brand/10 text-lg font-extrabold text-brand">
                {(a.name ?? "M").trim().charAt(0).toUpperCase()}
              </span>
              <div className="min-w-0">
                <p className="truncate font-bold">{a.name ?? "Nhà môi giới"}</p>
                <p className="text-sm text-mute tabular-nums">
                  {a.listing_count} tin đang rao
                </p>
              </div>
            </div>
          );
        })}
        {agents.length === 0 && (
          <div className="rounded-king border border-line bg-white p-8 text-center text-mute sm:col-span-2">
            Mạng lưới đang tuyển - mục tiêu 20 nhà môi giới, khởi điểm khu Quận 5 cũ rồi mở ra các phường Sài Gòn và Long An.
          </div>
        )}
      </div>

      <div className="mt-10 rounded-king bg-navy px-6 py-8 text-white">
        <h2 className="text-xl font-extrabold">Anh chị là môi giới ở Sài Gòn hay Long An?</h2>
        <p className="mt-1 max-w-lg text-white/70">
          Vào mạng lưới: phí {PT_MG} mỗi giao dịch thành công, khách tụi em chuyển
          tận nơi. Yêu cầu giữ tối thiểu 10 tin và tỷ lệ chốt từ 5%.
        </p>
        {/* SRS-5.1zzzzzzz523: đăng ký bằng form (admin xem ở /admin/moi-gioi); Zalo vẫn là lối đi thứ hai. */}
        <div className="mt-4 flex flex-wrap items-center gap-3">
          <Link
            href="/moi-gioi/dang-ky"
            className="inline-block rounded-md bg-brand px-6 py-2.5 font-bold text-white transition hover:bg-brand-dark active:scale-[0.98]"
          >
            Đăng ký tham gia
          </Link>
          <a
            href={zaloLink("nmg-apply")}
            className="inline-block rounded-md border border-white/30 px-6 py-2.5 font-bold text-white transition hover:bg-white/10 active:scale-[0.98]"
          >
            Hoặc nhắn Zalo
          </a>
        </div>
      </div>
    </div>
  );
}
