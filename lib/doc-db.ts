// SRS-5.1zzzzzzz562: đọc Supabase cho web — lỗi thì NÉM (trang ISR giữ bản cũ, `unstable_cache` không nhớ kết quả rỗng), và đọc theo trang
// vì PostgREST chỉ trả tối đa 1.000 dòng một lượt dù `.limit()` ghi lớn hơn.
type Loi = { message: string; code?: string } | null;

const MOI_LUOT = 1000;

/** Ném khi truy vấn lỗi. Trang xin quá trang cuối (PGRST103) không phải lỗi. Lúc `next build` chỉ ghi log: DB chớp không làm hỏng lượt triển khai. */
export function nemLoi(error: Loi, cho: string): void {
  if (!error || error.code === "PGRST103") return;
  const chu = `Đọc ${cho} lỗi: ${error.message}`;
  if (process.env.NEXT_PHASE !== "phase-production-build") throw new Error(chu);
  console.error(chu);
}

/** Đọc HẾT dòng của một truy vấn, mỗi lượt 1.000. `trang` phải `.order()` tới một khoá duy nhất (id) rồi `.range(tu, den)`. */
export async function docHet<T>(
  trang: (tu: number, den: number) => PromiseLike<{ data: unknown[] | null; error: Loi }>,
  cho: string,
): Promise<T[]> {
  const ra: T[] = [];
  for (let tu = 0; ; tu += MOI_LUOT) {
    const { data, error } = await trang(tu, tu + MOI_LUOT - 1);
    nemLoi(error, cho);
    ra.push(...((data ?? []) as T[]));
    if ((data?.length ?? 0) < MOI_LUOT) return ra;
  }
}
