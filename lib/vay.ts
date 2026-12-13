// SRS-5.1zzzzzzz562: MỘT nguồn cho số vay trên web (/tinh-lai-vay, /thue-hay-mua), khớp `src/aioi/tai_chinh.py` của bot: vay 70 %, 20 năm,
// 7,5 %/năm, dư nợ giảm dần (gốc chia đều, lãi tính trên dư nợ còn lại). Bên đó đổi số mặc định thì đổi ở đây.
export const VAY_MAC_DINH = { traTruocPt: 30, soNam: 20, laiNam: 7.5 };
export const LAI_THAM_KHAO = "7–9%/năm, gói ưu đãi khoảng 7,5% trong năm đầu";

const kep = (x: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, x));

/** Dư nợ giảm dần. `goc` trả đều mỗi tháng; lãi tháng m = dư nợ đầu tháng × lãi/12, nên tháng đầu cao nhất. */
export function tinhVay(gia: number, traTruocPt: number, soNam: number, laiNam: number) {
  const n = Math.round(kep(soNam, 1, 35)) * 12;
  const i = kep(laiNam, 0, 30) / 100 / 12;
  const vay = Math.round(Math.max(0, gia) * (1 - kep(traTruocPt, 0, 100) / 100));
  const goc = vay / n;
  const tongLai = (vay * i * (n + 1)) / 2;
  return {
    vay, goc, i, n, tongLai,
    traTruoc: Math.max(0, gia) - vay,
    laiDau: vay * i,
    thangDau: goc + vay * i,
    thangCuoi: goc * (1 + i),
    duNo: (thang: number) => Math.max(0, vay - goc * thang),
  };
}
