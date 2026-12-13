-- 13/12/2026 (SRS-5.1zzzzzzz568). Chủ dự án: "sửa luôn lỗi bản đồ đi".
-- Trước: mỗi tin mới hỏi Overpass một lượt. Hai lỗi gốc làm máy nào cũng "hỏng": extension http chỉ chờ kết nối 1 giây (mặc định), và RPC
-- từ edge bị cắt ở 8 giây (statement_timeout của authenticator) dù code ghi chờ 35 giây → "HTTP request cancelled".
-- Nay: nạp sẵn tiện ích CẢ VÙNG nhận tin vào `tien_ich` mỗi tháng (một lượt ~1 phút, pg_cron chạy nên không dính trần 8 giây); tin mới tính
-- tại chỗ bằng `tien_ich_gan_diem`, không gọi ra ngoài.

-- Tiện ích gần nhất mỗi loại trong 3 km, dạng cột `listings.tien_ich_gan`: [{loai, ten, m}] xếp theo mét.
create or replace function public.tien_ich_gan_diem(p_lat double precision, p_lng double precision)
 returns jsonb language sql stable set search_path to 'public'
as $function$
  select coalesce(jsonb_agg(jsonb_build_object('loai', loai, 'ten', ten, 'm', m) order by m), '[]'::jsonb)
    from (select distinct on (loai) loai, ten, (round(kc / 10) * 10)::int as m
            from (select loai, ten, public.khoang_cach_m(p_lat, p_lng, lat, lng) as kc from public.tien_ich
                   where loai <> 'dia_diem' and lat between p_lat - 0.028 and p_lat + 0.028
                     and lng between p_lng - 0.028 and p_lng + 0.028) x
           where kc <= 3000 order by loai, kc) y
$function$;

create or replace function public.nap_tien_ich_vung()
 returns text language plpgsql security definer set search_path to 'public', 'extensions'
as $function$
declare
  v_luc timestamptz := clock_timestamp();
  v_q text; v_may text; v_loi text := ''; v_n int; v_cu int;
  res extensions.http_response;
begin
  -- Hộp 1: TP.HCM mới, Tây Ninh mới, Đồng Nai cũ. Hộp 2: Côn Đảo.
  select '[out:json][timeout:100];(' || string_agg('nwr' || h || l || ';', '') || ');out tags center;' into v_q
    from unnest(array['(10.30,105.50,11.80,107.80)', '(8.50,106.45,8.85,106.80)']) h,
         unnest(array['["amenity"="hospital"]', '["amenity"~"^(school|kindergarten|university|college)$"]', '["amenity"="marketplace"]',
                      '["shop"~"^(supermarket|mall|department_store)$"]', '["leisure"="park"]']) l;
  select count(*) into v_cu from public.tien_ich where loai <> 'dia_diem';
  perform extensions.http_set_curlopt('CURLOPT_CONNECTTIMEOUT', '15');
  perform extensions.http_set_curlopt('CURLOPT_TIMEOUT', '120');
  foreach v_may in array array['https://overpass-api.de/api/interpreter', 'https://overpass.openstreetmap.fr/api/interpreter',
                               'https://overpass.private.coffee/api/interpreter'] loop
    begin
      res := extensions.http(('POST', v_may,
               array[extensions.http_header('User-Agent', 'nhadatcc-geocoder/1.0 (admin.buyerside@nhadat.cc)'),
                     extensions.http_header('Accept', 'application/json')],
               'application/x-www-form-urlencoded', 'data=' || extensions.urlencode(v_q))::extensions.http_request);
      if res.status <> 200 then raise exception 'HTTP %', res.status; end if;
      create temp table if not exists _ti (osm_id text primary key, loai text, ten text, ten_kd text, lat float8, lng float8) on commit drop;
      truncate _ti;
      insert into _ti
      select osm_id, loai, ten, btrim(regexp_replace(regexp_replace(public.bo_dau(ten), '[^a-z0-9 ]+', '', 'g'), ' +', ' ', 'g')), lat, lng
        from (select (e->>'type') || '/' || (e->>'id') as osm_id,
                     case when t->>'amenity' = 'hospital' then 'benh_vien'
                          when t->>'amenity' in ('school', 'kindergarten', 'university', 'college') then 'truong_hoc'
                          when t->>'amenity' = 'marketplace' then 'cho'
                          when t->>'shop' in ('supermarket', 'mall', 'department_store') then 'sieu_thi'
                          when t->>'leisure' = 'park' then 'cong_vien' end as loai,
                     btrim(normalize(coalesce(t->>'name:vi', t->>'name', ''), NFC)) as ten,
                     coalesce(e->>'lat', e->'center'->>'lat')::float8 as lat, coalesce(e->>'lon', e->'center'->>'lon')::float8 as lng
                from jsonb_array_elements(res.content::jsonb -> 'elements') e, lateral (select e->'tags' as t) g) s
       where ten <> '' and loai is not null and lat is not null and lng is not null
          on conflict do nothing;
      -- OSM hay gắn nhầm "hospital" cho nhà thuốc, thú y, phòng xét nghiệm, nha khoa.
      delete from _ti where loai = 'benh_vien'
         and ten_kd ~ '(nha thuoc|pharma|thu y|veterinar|phong thi nghiem|xet nghiem|nha khoa|dental)';
      select count(*) into v_n from _ti;
      -- Máy trả 200 mà thiếu dữ liệu (cắt giữa chừng) thì giữ kho cũ.
      if v_n < greatest(3000, v_cu * 0.8) then raise exception 'chỉ % điểm (đang có %)', v_n, v_cu; end if;
      insert into public.tien_ich (osm_id, loai, ten, ten_kd, lat, lng, cap_nhat_at) select osm_id, loai, ten, ten_kd, lat, lng, v_luc from _ti
        on conflict (osm_id) do update set loai = excluded.loai, ten = excluded.ten, ten_kd = excluded.ten_kd, lat = excluded.lat,
                                           lng = excluded.lng, cap_nhat_at = excluded.cap_nhat_at;
      delete from public.tien_ich where loai <> 'dia_diem' and cap_nhat_at < v_luc;
      perform extensions.http_reset_curlopt();
      return v_n || ' điểm từ ' || v_may;
    exception when others then
      v_loi := v_loi || split_part(v_may, '/', 3) || ' → ' || left(sqlerrm, 100) || '; ';
    end;
  end loop;
  perform extensions.http_reset_curlopt();
  perform public.log_loi('nap-tien-ich', 'không nạp được tiện ích vùng (kho cũ vẫn dùng, đêm sau thử lại): ' || v_loi, null);
  return 'hỏng: ' || v_loi;
end $function$;

revoke all on function public.nap_tien_ich_vung() from public, anon, authenticated;
revoke all on function public.tien_ich_gan_diem(double precision, double precision) from public, anon, authenticated;
grant execute on function public.nap_tien_ich_vung() to service_role;
grant execute on function public.tien_ich_gan_diem(double precision, double precision) to service_role;
comment on function public.nap_tien_ich_vung() is '[RỔ HÀNG] Nạp sẵn tiện ích OSM cả vùng nhận tin vào tien_ich (cron nap-tien-ich-tick). SRS-5.1zzzzzzz568.';
comment on function public.tien_ich_gan_diem(double precision, double precision) is
  '[RỔ HÀNG] Tiện ích gần nhất mỗi loại trong 3 km quanh một điểm, từ tien_ich. geocode-listings ghi vào listings.tien_ich_gan. SRS-5.1zzzzzzz568.';

-- 02:40 giờ VN mỗi đêm, chỉ chạy thật khi kho đã quá 25 ngày → thực tế mỗi tháng một lần, hỏng thì đêm sau thử lại.
select cron.schedule('nap-tien-ich-tick', '40 19 * * *',
  $c$set statement_timeout = '10min'; select public.nap_tien_ich_vung() where (select count(*) from public.tien_ich where cap_nhat_at > now() - interval '25 days') < 3000$c$);

drop function if exists public.tra_overpass(text, text, integer);

-- Cùng lỗi ở tra toạ độ: chờ kết nối 5 giây thay vì 1, và tự dừng ở 7 giây (trước trần 8 giây của RPC) để lỗi nói đúng lý do.
CREATE OR REPLACE FUNCTION public.tra_nominatim(p_q text, p_viewbox text DEFAULT NULL::text, p_limit integer DEFAULT 1, p_chi_tiet boolean DEFAULT false, p_cho_giay integer DEFAULT 7)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'extensions'
AS $function$
declare res extensions.http_response; u text;
begin
  if coalesce(btrim(p_q), '') = '' or length(p_q) > 200 then return null; end if;
  if p_viewbox is not null and p_viewbox !~ '^[0-9.,-]+$' then raise exception 'viewbox không hợp lệ'; end if;
  u := 'https://nominatim.openstreetmap.org/search?format=jsonv2&countrycodes=vn'
       || '&limit=' || greatest(1, least(coalesce(p_limit, 1), 10))
       || case when p_chi_tiet then '&addressdetails=1' else '' end
       || case when p_viewbox is not null then '&viewbox=' || p_viewbox || '&bounded=1' else '' end
       || '&q=' || extensions.urlencode(p_q);
  perform extensions.http_set_curlopt('CURLOPT_CONNECTTIMEOUT', '5');
  perform extensions.http_set_curlopt('CURLOPT_TIMEOUT', greatest(1, least(coalesce(p_cho_giay, 7), 7))::text);
  res := extensions.http(('GET', u, array[extensions.http_header('User-Agent', 'nhadatcc-geocoder/1.0 (admin.buyerside@nhadat.cc)')], null, null)::extensions.http_request);
  if res.status <> 200 then raise exception 'nominatim HTTP %: %', res.status, left(res.content, 120); end if;
  return res.content::jsonb;
end $function$;
