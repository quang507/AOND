-- 13/12/2026 (audit 13/12, SRS-5.1zzzzzzz562). Chủ dự án: "Sửa hết".
-- 1. Ảnh tin không hiện trên web công khai: `listing_photos_v` chạy quyền người đọc (security_invoker) mà anon đã mất SELECT `listings`
--    từ 20261120a → 42501. View tự lọc bucket công khai, `an_khoi_web`, trạng thái nên cho chạy quyền chủ view.
alter view public.listing_photos_v set (security_invoker = false);

-- 2. Ai đăng nhập bằng email cũng đọc được mọi cột của tin đang hiện (mô tả gốc, địa chỉ có số nhà, toạ độ, boc_tach). Web công khai đọc
--    `tin_cong_khai` / `listing_photos_v`; admin và chủ tin có policy riêng (listings_admin_read, listings_own_read).
drop policy if exists anon_read_listings on public.listings;
--    Cùng lớp: đường dẫn ảnh đã ẩn khỏi web đọc được thẳng từ `listing_media`. Ảnh công khai đi qua view ở mục 1.
drop policy if exists listing_media_doc_cong_khai on public.listing_media;

-- 3. Tin đăng ở /quan-ly: thêm loại giao dịch (bản cũ ghi cứng 'ban').
drop function if exists public.dang_tin_web(text, text, text, text);
CREATE OR REPLACE FUNCTION public.dang_tin_web(p_mo_ta text, p_phuong text, p_quan text, p_gia text, p_deal text DEFAULT 'ban'::text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
declare
  v_uid uuid := auth.uid();
  v_mo_ta text := btrim(coalesce(p_mo_ta, ''));
  v_seller uuid;
  v_ma text;
  v_hom_nay int;
  l listings;
begin
  if v_uid is null then
    raise exception 'Chưa đăng nhập.' using errcode = '42501';
  end if;
  select id, ma_moi_gioi into v_seller, v_ma from sellers where auth_user_id = v_uid;
  if v_seller is null then
    raise exception 'Tài khoản chưa có hồ sơ người bán — tải lại trang giúp em.' using errcode = 'P0002';
  end if;
  if length(v_mo_ta) < 15 or length(v_mo_ta) > 3000 then
    raise exception 'Câu rao cần từ 15 đến 3000 ký tự.' using errcode = '22023';
  end if;
  if length(coalesce(p_phuong, '')) > 100 or length(coalesce(p_quan, '')) > 100 or length(coalesce(p_gia, '')) > 100 then
    raise exception 'Phường, quận, giá mỗi ô tối đa 100 ký tự.' using errcode = '22023';
  end if;
  if coalesce(p_deal, 'ban') not in ('ban', 'cho_thue') then
    raise exception 'Loại tin chỉ nhận bán hoặc cho thuê.' using errcode = '22023';
  end if;
  select count(*) into v_hom_nay from listings where seller_id = v_seller and created_at > now() - interval '1 day';
  if v_hom_nay >= 20 then
    raise exception 'Mỗi tài khoản đăng tối đa 20 tin một ngày.' using errcode = '53400';
  end if;
  insert into listings (seller_id, deal, district, ward, description, price_raw, status, source, can_chu_duyet)
  values (v_seller, coalesce(p_deal, 'ban')::listing_deal, nullif(btrim(p_quan), ''), nullif(btrim(p_phuong), ''), v_mo_ta, nullif(btrim(p_gia), ''),
          'cho_thong_tin', 'web', v_ma is null)
  returning * into l;
  return jsonb_build_object(
    'id', l.id, 'code', l.code, 'deal', l.deal, 'district', l.district, 'ward', l.ward, 'location_raw', l.location_raw,
    'price_raw', l.price_raw, 'price_vnd', l.price_vnd, 'description', l.description, 'status', l.status,
    'can_chu_duyet', l.can_chu_duyet, 'created_at', l.created_at);
end $function$;

revoke all on function public.dang_tin_web(text, text, text, text, text) from public, anon;
grant execute on function public.dang_tin_web(text, text, text, text, text) to authenticated, service_role;

-- 4. Nhúng tin để tìm theo nghĩa: 660 / 1.204 tin đang hiện chưa có vector.
CREATE OR REPLACE FUNCTION public.nhung_tick()
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'extensions', 'pg_temp'
AS $function$
declare
  v record;
  r record;
  v_key text;
  v_txt text;
  v_md5 text;
  v_vals jsonb;
  v_gui int := 0;
  v_tran int;
  v_loi int;
  v_dung timestamptz;
  v_tu_choi boolean := false;
  v_ma int;
  v_mau text;
  v_ngay boolean := false;
  v_reset timestamp;
  v_ok boolean := false;
begin
  -- (1) Thu kết quả lượt trước (tin + dự án). Chưa có phản hồi thì chờ; quá 10 phút thì bỏ, lượt sau gửi lại.
  for v in
    select nv.listing_id as id, 'tin' as loai, nv.md5, nv.gui_luc, h.status_code, h.content, h.error_msg
      from public.nhung_viec nv left join net._http_response h on h.id = nv.request_id
    union all
    select nd.project_id, 'du_an', nd.md5, nd.gui_luc, h.status_code, h.content, h.error_msg
      from public.nhung_viec_du_an nd left join net._http_response h on h.id = nd.request_id
  loop
    if v.status_code is null and v.error_msg is null then
      if v.gui_luc < now() - interval '10 minutes' then
        if v.loai = 'tin' then delete from public.nhung_viec where listing_id = v.id;
        else delete from public.nhung_viec_du_an where project_id = v.id; end if;
      end if;
      continue;
    end if;
    if v.status_code = 200 then
      v_vals := (v.content::jsonb) -> 'embedding' -> 'values';
      if jsonb_typeof(v_vals) = 'array' and jsonb_array_length(v_vals) = 768 then
        if v.loai = 'tin' then
          update public.listings set nhung = (v_vals::text)::extensions.halfvec, nhung_md5 = v.md5, nhung_luc = now() where id = v.id;
        else
          update public.projects set nhung = (v_vals::text)::extensions.halfvec, nhung_md5 = v.md5, nhung_luc = now() where id = v.id;
        end if;
        v_ok := true;
      else
        perform public.log_loi('nhung-tick', 'Gemini embed trả khuôn lạ cho ' || v.loai || ' ' || v.id, null);
      end if;
    else
      v_tu_choi := true;
      v_ma := coalesce(v_ma, v.status_code);
      v_mau := coalesce(v_mau, left(coalesce(v.error_msg, v.content, ''), 200));
      v_ngay := v_ngay or coalesce(v.content, '') ilike '%PerDay%';
    end if;
    if v.loai = 'tin' then delete from public.nhung_viec where listing_id = v.id;
    else delete from public.nhung_viec_du_an where project_id = v.id; end if;
  end loop;

  -- Giãn nhịp: Gemini từ chối → tạm dừng 2, 4, 8 … 60 phút (402 hết tiền: 60 phút ngay); ghi sổ một lần mỗi đợt.
  v_loi := coalesce(nullif(public.cau_hinh('nhung_lan_loi'), '')::int, 0);
  -- 20261018d: 429 (hết hạn mức) → đổi sang khoá kế trong vòng và gửi tiếp ngay; chỉ khi cả vòng đều 429 mới giãn nhịp / dừng
  -- tới lúc Google cấp lại hạn mức như cũ.
  if v_tu_choi and v_ma = 429 and public.nhung_doi_khoa() then
    v_tu_choi := false;
  end if;
  if v_tu_choi then
    v_loi := v_loi + 1;
    v_dung := now() + make_interval(mins => case when v_ma = 402 then 60 else least(60, (2 ^ least(v_loi, 6))::int) end);
    -- 20261002c: hết hạn mức NGÀY (quotaId ...PerDay...) thì thử lại mỗi 60 phút chỉ đốt thêm 429 — dừng tới lúc Google cấp
    -- lại hạn mức (nửa đêm giờ Thái Bình Dương ≈ 07:00–08:00 UTC; lấy 08:00 cho chắc).
    if v_ngay then
      v_reset := date_trunc('day', now() at time zone 'UTC') + interval '8 hours';
      if v_reset <= (now() at time zone 'UTC') then v_reset := v_reset + interval '1 day'; end if;
      v_dung := greatest(v_dung, v_reset at time zone 'UTC');
    end if;
    update public.app_config set value = v_loi::text where key = 'nhung_lan_loi';
    update public.app_config set value = to_char(v_dung at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') where key = 'nhung_tam_dung_den';
    if v_loi = 1 or v_loi % 12 = 0 then
      perform public.log_loi('nhung-tick',
        'Gemini embed từ chối HTTP ' || coalesce(v_ma::text, '?') || ' (lần ' || v_loi || ') — tạm dừng tới '
          || to_char(v_dung at time zone 'Asia/Ho_Chi_Minh', 'HH24:MI DD/MM') || ' giờ VN. ' || coalesce(v_mau, ''),
        null);
    end if;
  elsif v_ok and coalesce(nullif(public.cau_hinh('nhung_khoa_vong'), '')::int, 0) > 0 then
    update public.app_config set value = '0' where key = 'nhung_khoa_vong';
    if v_loi > 0 then
      update public.app_config set value = '0' where key = 'nhung_lan_loi';
      update public.app_config set value = '' where key = 'nhung_tam_dung_den';
    end if;
  elsif v_ok and v_loi > 0 then
    update public.app_config set value = '0' where key = 'nhung_lan_loi';
    update public.app_config set value = '' where key = 'nhung_tam_dung_den';
  end if;

  -- (2) Gửi mẻ mới: tin còn sống đổi văn bản trước, rồi dự án. Một mẻ một lúc; đang tạm dừng thì thôi.
  if coalesce(public.cau_hinh('tim_theo_nghia'), 'tat') <> 'bat' then return; end if;
  v_dung := nullif(public.cau_hinh('nhung_tam_dung_den'), '')::timestamptz;
  if v_dung is not null and v_dung > now() then return; end if;
  if exists (select 1 from public.nhung_viec) or exists (select 1 from public.nhung_viec_du_an) then return; end if;
  -- 20260930e: khoá thứ hai (nếu có) gánh việc nhúng NỀN, để khoá chính còn hạn mức cho câu tìm của khách.
  -- 20261018d: xoay vòng khoá nhúng nền (app_config.nhung_khoa_ds), khoá chính GEMINI_API_KEY để dành câu tìm của khách.
  v_key := public.khoa_nhung_nen();
  if v_key is null then return; end if;
  v_tran := greatest(1, least(coalesce(nullif(public.cau_hinh('nhung_moi_tick'), '')::int, 10), 50));

  for r in
    select l.id, l.nhung_md5 from public.listings l
     where l.status in ('dang_ban', 'dang_quan_tam', 'da_coc')
     -- 20261213b: tin CHƯA nhúng đứng trước — bản cũ chỉ xét 300 tin cập nhật gần nhất, 660 tin ngoài cửa sổ không bao giờ được nhúng.
     order by (l.nhung is null) desc, l.updated_at desc nulls last
     limit 300
  loop
    exit when v_gui >= v_tran;
    v_txt := public.van_ban_nhung(r.id);
    if v_txt is null or length(v_txt) < 10 then continue; end if;
    v_md5 := md5(v_txt);
    if r.nhung_md5 is not distinct from v_md5 then continue; end if;
    insert into public.nhung_viec (listing_id, request_id, md5)
    values (r.id, net.http_post(
      url := 'https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent',
      headers := jsonb_build_object('Content-Type', 'application/json', 'x-goog-api-key', v_key),
      body := jsonb_build_object(
        'content', jsonb_build_object('parts', jsonb_build_array(jsonb_build_object('text', left(v_txt, 6000)))),
        'taskType', 'RETRIEVAL_DOCUMENT', 'outputDimensionality', 768),
      timeout_milliseconds := 20000), v_md5);
    v_gui := v_gui + 1;
  end loop;

  -- 20261009e (chủ dự án 09/10: "địa danh TP.HCM trước"): còn địa danh TP.HCM chưa nhúng (quận cũ, phường mới, phường cũ, tên
  -- đường TP.HCM không tính hẻm) thì CHỈ nhúng dự án TP.HCM; dự án tỉnh khác chờ. Hàng dự án rỗng thì nhung_dia_danh_tick mới
  -- gửi mẻ (nó đợi nhung_viec_du_an trống), nên giữ dự án tỉnh khác lại là nhường hạn mức cho địa danh TP.HCM.
  -- 20261018g (chủ dự án "vector hóa hết"): bỏ cổng "địa danh TP.HCM trước" — dự án mọi tỉnh nhúng ngay.
  for r in
    select p.id, p.nhung_md5 from public.projects p
     where (p.nhung_md5 is null or p.updated_at > coalesce(p.nhung_luc, '-infinity'::timestamptz))
     order by (p.province is distinct from 'Hồ Chí Minh'), p.is_partner desc nulls last, p.priority nulls last, p.updated_at desc nulls last
     limit 200
  loop
    exit when v_gui >= v_tran;
    v_txt := public.van_ban_du_an(r.id);
    -- 20261105a (SRS-5.1zzzzzzz385): dự án không có chữ / chữ không đổi → ghi mốc đã soát để lượt sau không băm lại (409 dự án bị băm lại
    -- mỗi 2 phút: updated_at đổi mà văn bản không đổi, hoặc thiếu chữ). Bảng projects không có trigger cập nhật updated_at.
    if v_txt is null or length(v_txt) < 10 then
      update public.projects set nhung_md5 = coalesce(nhung_md5, ''), nhung_luc = now() where id = r.id;
      continue;
    end if;
    v_md5 := md5(v_txt);
    if r.nhung_md5 is not distinct from v_md5 then
      update public.projects set nhung_luc = now() where id = r.id;
      continue;
    end if;
    insert into public.nhung_viec_du_an (project_id, request_id, md5)
    values (r.id, net.http_post(
      url := 'https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent',
      headers := jsonb_build_object('Content-Type', 'application/json', 'x-goog-api-key', v_key),
      body := jsonb_build_object(
        'content', jsonb_build_object('parts', jsonb_build_array(jsonb_build_object('text', left(v_txt, 6000)))),
        'taskType', 'RETRIEVAL_DOCUMENT', 'outputDimensionality', 768),
      timeout_milliseconds := 20000), v_md5);
    v_gui := v_gui + 1;
  end loop;
end $function$;

notify pgrst, 'reload schema';
