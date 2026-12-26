# nhap-khoa-may-chu.ps1 - dien khoa cho loi va cau Zalo tren may chay bot, roi bat bot (SRS-5.1zzzzzzz569).
# Chay TREN may chay bot, quyen admin. Chi hoi 2 khoa (go vao khong hien ra man hinh): service_role cua Supabase va Groq (bo trong duoc).
# Khoa Claude, Gemini, BRIDGE_SECRET tu lay o Vault qua get_secret(). Khong in khoa nao. Chay lai duoc: ban .env cu cat vao C:\aond\backup.
# Tep nay de KHONG DAU: PowerShell 5.1 doc .ps1 theo ANSI.
$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$D = 'C:\aond'; $URL = 'https://rqxmmqmctpklqcmbfxuj.supabase.co'
function Read-Khoa($nhan) {
  $s = Read-Host $nhan -AsSecureString
  $p = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
  try { ([Runtime.InteropServices.Marshal]::PtrToStringBSTR($p)).Trim() } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p) }
}
$sr = Read-Khoa 'Dan khoa bi mat Supabase (API Keys > Secret keys > sb_secret_...)'
if (-not $sr) { 'Chua dan khoa, dung.'; exit 1 }
$h = @{ apikey = $sr; Authorization = "Bearer $sr" }
# Supabase tu choi khoa sb_secret_ khi User-Agent giong trinh duyet; mac dinh cua PowerShell la Mozilla/5.0 nen phai dat ten rieng.
function Get-Vault($ten) {
  Invoke-RestMethod -UserAgent 'aond-nhap-khoa' -Method Post -Uri "$URL/rest/v1/rpc/get_secret" -Headers $h -ContentType 'application/json' -Body (@{ secret_name = $ten } | ConvertTo-Json) -TimeoutSec 20
}
try { $bs = Get-Vault 'BRIDGE_SECRET' } catch { "Supabase tu choi khoa: $($_.Exception.Message) $($_.ErrorDetails.Message). Chua ghi gi."; exit 1 }
$cl = Get-Vault 'ANTHROPIC_API_KEY'
$gm = @('GEMINI_API_KEY', 'GEMINI_API_KEY_2', 'GEMINI_API_KEY_3', 'GEMINI_API_KEY_4' | ForEach-Object { Get-Vault $_ } | Where-Object { $_ } | Select-Object -Unique)
if (-not $bs -or -not $cl) { 'Vault thieu BRIDGE_SECRET hoac ANTHROPIC_API_KEY. Chua ghi gi.'; exit 1 }
$gq = Read-Khoa 'Dan khoa Groq (nghe tin thoai, du phong; Enter de bo qua)'
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
$nb = [Convert]::ToBase64String($b).TrimEnd('=').Replace('+', '-').Replace('/', '_')
$chuan = Get-Content "$D\cau-hinh-loi.env" -Encoding UTF8 | Where-Object { $_ -match '^[A-Z_]+=' }
$loi = @("ANTHROPIC_API_KEY=$cl", "GEMINI_API_KEYS=$($gm -join ',')", "SUPABASE_URL=$URL", "SUPABASE_SERVICE_ROLE_KEY=$sr", "AIOI_NOI_BO_KEY=$nb",
  'GROQ_WHISPER_MODEL=whisper-large-v3-turbo', "AIOI_DB_PATH=$D\aond_core\aioi.db") + $chuan
if ($gq) { $loi += "GROQ_API_KEY=$gq" }
$luc = Get-Date -Format 'yyyyMMdd_HHmmss'
foreach ($x in @(@("$D\aond_core\.env", $loi), @("$D\bridge-zca\.env", @("BRIDGE_SECRET=$bs", "AIOI_NOI_BO_KEY=$nb")))) {
  if (Test-Path $x[0]) { Copy-Item $x[0] ("$D\backup\env_{0}_{1}" -f (Split-Path (Split-Path $x[0]) -Leaf), $luc) }
  [IO.File]::WriteAllLines($x[0], [string[]]$x[1], (New-Object Text.UTF8Encoding $false))
}
"Da ghi .env: Claude co, Gemini $($gm.Count) khoa, Groq $(if ($gq) { 'co' } else { 'bo trong' })."
foreach ($t in 'AOND Core', 'AOND Zalo Bridge') {
  Enable-ScheduledTask -TaskName $t | Out-Null
  Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
}
Start-Sleep 2; Start-ScheduledTask -TaskName 'AOND Core'
$ok = $false
for ($i = 0; $i -lt 40 -and -not $ok; $i++) {
  Start-Sleep 2
  try { $ok = (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 'http://127.0.0.1:8795/health').Content -match '"status":"ok"' } catch {}
}
if (-not $ok) { 'Loi chua len, xem C:\aond\logs\aond-core.log'; exit 1 }
Start-ScheduledTask -TaskName 'AOND Zalo Bridge'
'Bot da chay. Mo trang /admin, quet ma QR bang dien thoai cam so Zalo ky gui.'
