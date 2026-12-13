-- 20261213a_phia_mua_audit — SRS-5.1zzzzzzz560 (audit phía mua 13/12/2026, chủ dự án duyệt sửa hết). Đi cùng bản lõi Python cùng mã; áp DB TRƯỚC —
-- lõi cũ vẫn chạy trên DB mới (tham số mới của `tim_nha` đều có mặc định).
-- (1) Chủ nhà bị nhắn khuya: câu khách hỏi lúc 23h nhắn chủ ngay. Nay tin cho CHỦ NHÀ chỉ đến hạn trong 8–21 giờ VN (`gio_gui_chu_nha`), hạn trả
--     lời tính từ lúc đó; tin cho admin vẫn đi ngay.
-- (2) `tim_nha`: nhiều khu ("Quận 1; Quận 3"), sàn giá và căn loại trừ lọc TRONG DB (lọc sau khi đã cắt p_limit thì ra rỗng dù kho có căn).
-- (3) Lịch xem: admin quên xác nhận thì được nhắc lại một lần (câu `xac_nhan_lich` trước đây không có hạn). Câu cũ sla_due_at rỗng giữ nguyên.
-- (4) Khách đổi giờ / huỷ lịch: trigger mới báo admin, dọn nhắc cũ, mở lại / đóng câu `xac_nhan_lich`. Không tự chốt lịch (SRS-552).
-- (5) Khoá "một câu chờ" theo (tin, câu) chặn luôn khách THỨ HAI hẹn xem / hỏi cùng câu ở cùng căn → thêm khách vào khoá.
begin;

-- (1) ------------------------------------------------------------------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.gio_gui_chu_nha(p timestamptz)
 RETURNS timestamptz
 LANGUAGE sql
 STABLE
 SET search_path TO 'public'
AS $function$
  -- Trong 8–21 giờ VN: chính lúc đó; ngoài khung: 8 giờ sáng kế tiếp (cùng khung với `gui_nhac` / `bao_can_moi` của lõi).
  select case when extract(hour from t) between 8 and 20 then p
              else (date_trunc('day', t) + case when extract(hour from t) < 8 then interval '8 hours' else interval '32 hours' end)
                   at time zone 'Asia/Ho_Chi_Minh' end
    from (select p at time zone 'Asia/Ho_Chi_Minh' as t) x
$function$
;
revoke all on function public.gio_gui_chu_nha(timestamptz) from public, anon, authenticated;
grant execute on function public.gio_gui_chu_nha(timestamptz) to service_role;

CREATE OR REPLACE FUNCTION public.notify_info_request_escalation()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
declare
  v_code   text;
  v_seller uuid;
  v_hoi    text;
  v_dia_chi text;
  v_goi    text;
  v_gom    int;
begin
  if coalesce(new.question, '') in ('xac_nhan_lich', 'con_ban') then return new; end if;

  select l.code, l.seller_id, coalesce(nullif(btrim(l.location_raw), ''), l.ward, 'của mình')
    into v_code, v_seller, v_dia_chi from listings l where l.id = new.listing_id;
  v_hoi := coalesce(new.question, 'thông tin');

  if new.assignee = 'admin' then
    -- Gom vào việc admin còn chờ của cùng căn (nếu có).
    with g as (
      update reminders set note = note || ' · khách hỏi thêm: "' || v_hoi || '"'
       where kind = 'escalation' and status = 'pending' and listing_id = new.listing_id
         and seller_id is null
         and created_at > now() - interval '15 minutes'
      returning 1
    ) select count(*) into v_gom from g;
    if v_gom = 0 then
      insert into reminders (kind, listing_id, due_at, note)
      values ('escalation', new.listing_id, now(),
        '❓ Khách hỏi căn #' || coalesce(v_code, '?') || ': "' || v_hoi
        || '" — tin không có chủ nhà trên hệ thống. Admin hỏi chủ rồi nhắn bot "#'
        || coalesce(v_code, '?') || ': câu trả lời".');
    end if;

  elsif new.assignee = 'seller' and v_seller is not null
        and coalesce(new.source, '') = 'buyer_ask' then
    select coalesce(xung_ho, 'anh/chị') into v_goi from sellers where id = v_seller;
    with g as (
      update reminders set note = note || ' Khách hỏi thêm: "' || v_hoi || '".'
       where kind = 'escalation' and status = 'pending' and listing_id = new.listing_id
         and seller_id = v_seller
         and (created_at > now() - interval '15 minutes' or due_at > now())   -- 20261213a: gom cả tin đang chờ tới sáng
      returning 1
    ) select count(*) into v_gom from g;
    if v_gom = 0 then
      insert into reminders (kind, listing_id, seller_id, due_at, note)
      values ('escalation', new.listing_id, v_seller, public.gio_gui_chu_nha(now()),
        '💬 ' || initcap(left(v_goi, 1)) || substr(v_goi, 2) || ' ơi, có khách đang hỏi căn ' || v_dia_chi
        || ': "' || v_hoi || '". ' || initcap(left(v_goi, 1)) || substr(v_goi, 2)
        || ' trả lời giúp em ở đây để em báo khách liền nha.');
    end if;
  end if;
  return new;
end $function$
;

CREATE OR REPLACE FUNCTION public.route_info_request()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
declare v_seller_zalo text; v_district text; v_source text;
begin
  if new.assignee is not null then return new; end if;
  select s.zalo_user_id, l.district, l.source into v_seller_zalo, v_district, v_source
    from listings l join sellers s on s.id = l.seller_id where l.id = new.listing_id;
  if v_seller_zalo is not null and v_source is distinct from 'seed_thu' then
    new.assignee := 'seller';
    if new.source = 'buyer_ask' then
      new.sla_due_at := public.gio_gui_chu_nha(now()) + make_interval(hours => public.chu_nha_han_gio());   -- 20261213a: hạn tính từ lúc chủ nhà được nhắn
    end if;
    return new;
  end if;
  new.assignee := 'admin';   -- 20261024a: không có chủ nhà trên hệ thống thì giao thẳng admin; 20261029c: căn rổ mẫu cũng vậy
  if new.source = 'buyer_ask' and coalesce(new.question, '') <> 'xac_nhan_lich' then
    new.sla_due_at := now() + make_interval(hours => public.admin_han_gio());   -- 20261028c: hạn admin 5 giờ
  end if;
  return new;
end $function$
;

-- (2) ------------------------------------------------------------------------------------------------------------------------------------------
drop function if exists public.tim_nha(text, text, bigint, text, numeric, integer, boolean, double precision[], integer, text[], integer);
CREATE OR REPLACE FUNCTION public.tim_nha(p_deal text, p_loai text DEFAULT NULL::text, p_gia_max bigint DEFAULT NULL::bigint, p_khu text DEFAULT NULL::text, p_dt_min numeric DEFAULT NULL::numeric, p_pn_min integer DEFAULT NULL::integer, p_xe_hoi boolean DEFAULT false, p_vec double precision[] DEFAULT NULL::double precision[], p_limit integer DEFAULT 3, p_tien_ich text[] DEFAULT NULL::text[], p_tang_min integer DEFAULT NULL::integer, p_gia_min bigint DEFAULT NULL::bigint, p_loai_tru uuid[] DEFAULT NULL::uuid[])
 RETURNS TABLE(can jsonb, diem numeric, ly_do text)
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'public', 'extensions', 'pg_temp'
AS $function$
  -- 20261127a (SRS-553): khớp TRỌN tên khu trên chữ bỏ dấu — số không dính số khác ("quan 1" không khớp "quan 10"); "Q1" / "Q.1" → "quan 1".
  -- 20261213a (SRS-560): p_khu nhận NHIỀU khu cách nhau ";" / "," — trúng khu nào cũng là đúng khu. p_gia_min / p_loai_tru lọc trước khi cắt p_limit.
  with khu as (
    select '(^|[^0-9])(' || string_agg(regexp_replace(v, '([.^$|?*+()\[\]{}\\])', '\\\1', 'g'), '|') || ')([^0-9]|$)' as mau
      from (select regexp_replace(regexp_replace(btrim(x), '\s+', ' ', 'g'),
                                  '^(q|quan)\s*\.?\s*([0-9]{1,2})$', 'quan \2') as v
              from regexp_split_to_table(public.bo_dau(coalesce(p_khu, '')), '[;,]') x) s
     where v <> ''
  ),
  chon as (
    select l.*,
      case when k.mau is not null
                and (public.bo_dau(coalesce(l.ward, '')) ~ k.mau or public.bo_dau(coalesce(l.district, '')) ~ k.mau
                     or public.bo_dau(coalesce(l.street, '')) ~ k.mau) then 3 else 0 end as d_khu,
      case when p_dt_min is not null and l.area_m2 >= p_dt_min then 1 else 0 end as d_dt,
      case when p_pn_min is not null and l.bedrooms >= p_pn_min then 1 else 0 end as d_pn,
      case when p_tang_min is not null and l.floors >= p_tang_min then 1 else 0 end as d_tang,
      case when coalesce(p_xe_hoi, false)
                and (l.access_type::text in ('mat_tien', 'hem_xe_tai', 'hem_xe_hoi') or coalesce(l.car_in_house, false)) then 2 else 0 end as d_xe,
      case when p_vec is not null and l.nhung is not null
           then greatest(0, 1 - (l.nhung <=> (p_vec::extensions.halfvec(768)))) * 4 else 0 end as d_vec,
      case when p_tien_ich is not null and jsonb_typeof(l.tien_ich_gan) = 'array'
           then (select count(*) from jsonb_array_elements(l.tien_ich_gan) t
                  where t->>'loai' = any(p_tien_ich) and coalesce((t->>'m')::numeric, 99999) <= 1000) * 2
           else 0 end as d_ti
      from public.listings l cross join khu k
     where l.status in ('dang_ban', 'dang_quan_tam', 'da_coc')
       and l.deal::text = p_deal
       and (p_loai is null or l.property_type::text = p_loai)
       and (p_gia_max is null or l.price_vnd <= p_gia_max)
       and (p_gia_min is null or l.price_vnd is null or l.price_vnd >= p_gia_min)
       and (p_loai_tru is null or l.id <> all(p_loai_tru))
  ),
  cham as materialized (
    select c.*, (c.d_khu + c.d_dt + c.d_pn + c.d_tang + c.d_xe + c.d_vec + c.d_ti)::numeric as d_tong from chon c
  ),
  -- SRS-5.1zzzzzzz361: mức khớp của suất cuối cùng — chỉ các căn có mức khớp >= mốc này còn tranh chỗ, nên chỉ tính hạng người rao
  -- cho họ (diem_nguoi_ban chấm mọi tin của người rao — tính cho cả kho thì chậm).
  moc as materialized (
    select d_tong from cham order by d_tong desc, updated_at desc
    offset greatest(1, least(coalesce(p_limit, 3), 10)) - 1 limit 1
  ),
  hang as materialized (
    select t.seller_id, public.hang_so_nguoi_ban(t.seller_id) as hang_so
      from (select distinct seller_id from cham where d_tong >= coalesce((select d_tong from moc), -1)) t
  )
  select jsonb_build_object(
           'id', c.id, 'code', c.code, 'property_type', c.property_type, 'deal', c.deal, 'street', c.street, 'ward', c.ward,
           'district', c.district, 'area_m2', c.area_m2, 'price_raw', c.price_raw, 'price_vnd', c.price_vnd, 'bedrooms', c.bedrooms,
           'floors', c.floors, 'floors_text', c.floors_text, 'legal_status', c.legal_status, 'direction', c.direction,
           'access_type', c.access_type, 'alley_width_m', c.alley_width_m, 'status', c.status, 'tien_ich_gan', c.tien_ich_gan, 'can_kiem_chung', c.can_kiem_chung,
           'chinh_chu', (select s.seller_type = 'ccrb' from public.sellers s where s.id = c.seller_id)) as can,
         (c.d_khu + c.d_dt + c.d_pn + c.d_tang + c.d_xe + c.d_vec + c.d_ti)::numeric as diem,
         nullif(concat_ws('; ',
           case when c.d_khu > 0 then 'đúng khu vực khách chọn'
                when nullif(btrim(p_khu), '') is not null then 'KHÁC khu vực khách chọn' end,
           case when c.d_xe > 0 then 'xe hơi vào được' end,
           case when c.d_dt > 0 then 'đủ diện tích' end,
           case when c.d_pn > 0 then 'đủ phòng ngủ' end,
           case when c.d_tang > 0 then 'đủ số tầng' end,
           case when c.d_ti > 0 then
             (select string_agg('gần ' || (t->>'ten') || ' ~' || (t->>'m') || ' m', ', ' order by (t->>'m')::numeric)
                from jsonb_array_elements(c.tien_ich_gan) t
               where t->>'loai' = any(p_tien_ich) and coalesce((t->>'m')::numeric, 99999) <= 1000) end), '') as ly_do
    from cham c
    left join hang h on h.seller_id is not distinct from c.seller_id
   -- Mức khớp trước; cùng mức khớp thì uy tín người rao (Vàng > Bạc > Đồng — gamification anh Luận: Đồng "xếp cuối luồng ưu tiên");
   -- hạng KHÔNG thắng mức khớp và không ra kết quả (hạng ẩn khỏi khách / web).
   order by c.d_tong desc, coalesce(h.hang_so, 1) desc, c.updated_at desc
   limit greatest(1, least(coalesce(p_limit, 3), 10));
$function$
;

revoke all on function public.tim_nha(text, text, bigint, text, numeric, integer, boolean, double precision[], integer, text[], integer, bigint, uuid[]) from public, anon, authenticated;
grant execute on function public.tim_nha(text, text, bigint, text, numeric, integer, boolean, double precision[], integer, text[], integer, bigint, uuid[]) to service_role;

-- (3) ------------------------------------------------------------------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.viewings_bao_admin_va_email()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
declare
  v_listing uuid; v_code text; v_uid text; v_ten text; v_gio text; v_note text;
begin
  v_listing := new.listing_id;
  if v_listing is null and new.listing_code is not null then
    select id into v_listing from listings where code = new.listing_code;
  end if;
  select code into v_code from listings where id = v_listing;
  v_code := coalesce(v_code, new.listing_code, '?');
  select b.zalo_user_id, b.name into v_uid, v_ten from buyers b where b.id = new.buyer_id;
  v_gio := coalesce(to_char(new.slot at time zone 'Asia/Ho_Chi_Minh', 'HH24:MI DD/MM'), new.time_text, '?');

  -- 20261102c (SRS-330): ID thử (`la_id_thu`, cùng danh sách với lõi) — lịch hẹn vẫn ghi, KHÔNG nhắc admin, không giao câu xác nhận
  -- lịch, không email. Bắn thử ban-thu-mua 02/11 từng nhắn admin thật lịch xem của "Khách thử".
  if public.la_id_thu(v_uid) then return null; end if;

  -- (a) nhắc admin ngay
  begin
    v_note := 'Lịch xem #' || v_code || ' · ' || v_gio || ' · khách ' || coalesce(v_ten, '(chưa biết tên)')
           || ', xác nhận với chủ nhà rồi nhắn lại em "#' || v_code || ': ok ' || coalesce(to_char(new.slot at time zone 'Asia/Ho_Chi_Minh', 'HH24"h"'), 'giờ') || '" nha';
    insert into reminders (kind, buyer_id, listing_id, viewing_id, due_at, note)
    values ('escalation', new.buyer_id, v_listing, new.id, now(), v_note);
  exception when others then
    perform public.log_loi('viewings_bao_admin', left(sqlerrm, 400), null::integer);
  end;

  -- (b) câu xác nhận lịch giao admin để lời "#mã: ok giờ" đóng được nó (info_request_bao_lai_khach chốt lịch + báo khách)
  if v_listing is not null and new.buyer_id is not null and new.status in ('proposed', 'pending') then
    begin
      insert into info_requests (listing_id, buyer_id, question, status, source, assignee, sla_due_at)
      values (v_listing, new.buyer_id, 'xac_nhan_lich', 'pending', 'buyer_ask', 'admin',
              now() + make_interval(hours => public.admin_han_gio()));   -- 20261213a: có hạn thì mới nhắc lại được
    exception when others then
      perform public.log_loi('viewings_xac_nhan_lich', left(sqlerrm, 400), null::integer);
    end;
  end if;

  -- (c) email [VIEWING] (FR-57/81)
  perform public.email_admin('VIEWING', v_uid,
    'Khách: ' || coalesce(v_ten, '(chưa biết tên)') || E'\nGiờ hẹn: ' || v_gio
    || coalesce(E'\nSĐT khách: ' || new.phone, '') || E'\nTrạng thái: ' || new.status, v_listing);
  return null;
end $function$
;

CREATE OR REPLACE FUNCTION public.info_request_sla_tick()
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
declare r record; n int := 0;
begin
  for r in
    select q.id, q.question, q.listing_id, l.code, coalesce(nullif(btrim(l.location_raw), ''), l.ward, '?') as dia_chi
    from info_requests q join listings l on l.id = q.listing_id
    where q.status = 'pending' and q.source = 'buyer_ask' and q.assignee = 'seller'
      and q.sla_due_at < now() and q.chu_nha_qua_han_at is null
    limit 50
  loop
    update info_requests set assignee = 'admin', chu_nha_qua_han_at = now(),
      sla_due_at = now() + make_interval(hours => public.admin_han_gio()) where id = r.id;
    insert into reminders (kind, listing_id, due_at, note)
    values ('escalation', r.listing_id, now(),
      '❓ Khách hỏi căn #' || coalesce(r.code, '?') || ': "' || coalesce(r.question, '')
      || '" — chủ nhà ' || public.chu_nha_han_gio() || ' giờ chưa trả lời. Admin hỏi chủ rồi nhắn bot "#'
      || coalesce(r.code, '?') || ': câu trả lời".');
    n := n + 1;
  end loop;

  -- 20261028c: CTV bỏ hẳn — vòng 2 là ADMIN quá hạn (mặc định 5 giờ): nhắc lại admin một lần + email.
  for r in
    select q.id, q.buyer_id, q.listing_id, l.code,
           -- 20261213a: lịch xem chưa ai xác nhận cũng được nhắc lại, nói giờ khách hẹn thay cho mã nội bộ
           case when q.question = 'xac_nhan_lich' then 'xác nhận lịch xem ' || coalesce((
                  select v.time_text from viewings v where v.buyer_id = q.buyer_id and v.listing_id = q.listing_id
                     and v.status in ('proposed', 'pending') order by v.created_at desc limit 1), '(chưa rõ giờ)')
                else q.question end as question,
           b.zalo_user_id as buyer_uid, b.name as buyer_name
    from info_requests q
    join listings l on l.id = q.listing_id
    left join buyers b on b.id = q.buyer_id
    where q.status = 'pending' and q.source = 'buyer_ask' and q.assignee = 'admin'
      and q.sla_due_at < now() and q.sla_missed_at is null
    limit 50
  loop
    insert into reminders (kind, listing_id, due_at, note)
    values ('escalation', r.listing_id, now(),
      '⏰ Câu khách hỏi căn #' || coalesce(r.code, '?') || ' ("' || coalesce(r.question, '')
      || '") đã quá ' || public.admin_han_gio() || ' giờ chưa trả lời. Admin hỏi chủ rồi nhắn bot "#'
      || coalesce(r.code, '?') || ': câu trả lời".');
    update info_requests set sla_missed_at = now() where id = r.id;
    perform public.email_admin('QUESTION', r.buyer_uid,
      'Khách: ' || coalesce(r.buyer_name, '(chưa biết tên)') || E'\nCâu hỏi: "' || coalesce(r.question, '')
      || E'"\nQuá ' || public.admin_han_gio() || ' giờ chưa trả lời', r.listing_id);
    n := n + 1;
  end loop;
  return n;
end $function$
;

-- (4) ------------------------------------------------------------------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.viewings_doi_gio_huy()
 RETURNS trigger
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public'
AS $function$
declare
  v_listing uuid; v_code text; v_uid text; v_ten text; v_han timestamptz; v_huy boolean;
begin
  v_huy := new.status = 'cancelled' and old.status in ('proposed', 'pending', 'confirmed');
  -- Đổi giờ = còn chờ xác nhận mà giờ khác, hoặc lịch đã chốt quay về chờ. Admin chốt lịch (status → confirmed) không vào đây.
  if not v_huy and not (new.status in ('proposed', 'pending')
                        and (new.time_text is distinct from old.time_text or old.status = 'confirmed')) then
    return null;
  end if;
  select b.zalo_user_id, b.name into v_uid, v_ten from buyers b where b.id = new.buyer_id;
  if public.la_id_thu(v_uid) then return null; end if;

  select id, code into v_listing, v_code from listings
   where id = new.listing_id or (new.listing_id is null and code = new.listing_code) limit 1;
  v_code := coalesce(v_code, new.listing_code, '?');

  -- Nhắc cũ của lịch này nói giờ cũ: bỏ. `feedback` giữ lại — lõi tự bỏ khi lịch không còn chốt, chốt lại thì trigger khác dời giờ.
  update reminders set status = 'cancelled'
   where viewing_id = new.id and status = 'pending' and kind in ('escalation', 'followup', 'viewing');

  if v_listing is not null and new.buyer_id is not null then
    if v_huy then
      update info_requests set status = 'expired'
       where listing_id = v_listing and buyer_id = new.buyer_id and question = 'xac_nhan_lich' and status = 'pending';
    else
      v_han := now() + make_interval(hours => public.admin_han_gio());
      update info_requests set sla_due_at = v_han, sla_missed_at = null
       where listing_id = v_listing and buyer_id = new.buyer_id and question = 'xac_nhan_lich' and status = 'pending';
      if not found then
        insert into info_requests (listing_id, buyer_id, question, status, source, assignee, sla_due_at)
        values (v_listing, new.buyer_id, 'xac_nhan_lich', 'pending', 'buyer_ask', 'admin', v_han);
      end if;
    end if;
  end if;

  insert into reminders (kind, buyer_id, listing_id, viewing_id, due_at, note)
  values ('escalation', new.buyer_id, v_listing, new.id, now(),
    case when v_huy then
      '🚫 Khách ' || coalesce(v_ten, '(chưa biết tên)') || ' HUỶ lịch xem #' || v_code || ' (' || coalesce(old.time_text, '?') || ')'
      || case when old.status = 'confirmed' then ' — lịch này đã chốt, báo lại chủ nhà giúp em' else '' end || '.'
    else
      'Khách ' || coalesce(v_ten, '(chưa biết tên)') || ' ĐỔI GIỜ xem #' || v_code || ': ' || coalesce(new.time_text, '?')
      || ' (trước là ' || coalesce(old.time_text, '?') || case when old.status = 'confirmed' then ', đã chốt' else '' end
      || '), xác nhận lại với chủ nhà rồi nhắn em "#' || v_code || ': ok giờ" nha' end);
  return null;
exception when others then   -- báo hụt không được chặn khách đổi / huỷ lịch
  perform public.log_loi('viewings_doi_gio_huy', left(sqlerrm, 400), null::integer);
  return null;
end $function$
;
drop trigger if exists trg_viewings_doi_gio_huy on public.viewings;
CREATE TRIGGER trg_viewings_doi_gio_huy AFTER UPDATE OF time_text, status ON public.viewings FOR EACH ROW EXECUTE FUNCTION viewings_doi_gio_huy();
revoke all on function public.viewings_doi_gio_huy() from public, anon, authenticated;
grant execute on function public.viewings_doi_gio_huy() to service_role;

-- (5) ------------------------------------------------------------------------------------------------------------------------------------------
drop index if exists public.info_requests_mot_cau_cho_idx;
CREATE UNIQUE INDEX info_requests_mot_cau_cho_idx ON public.info_requests USING btree
  (listing_id, question, coalesce(buyer_id, '00000000-0000-0000-0000-000000000000'::uuid)) WHERE (status = 'pending'::request_status);

notify pgrst, 'reload schema';
commit;
