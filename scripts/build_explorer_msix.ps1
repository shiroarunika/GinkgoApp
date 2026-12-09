<#
 Bangun paket MSIX "sparse" BERTANDA TANGAN untuk entri menu utama klik kanan Windows 11.

 Dijalankan di PC build (bukan PC pengguna), setelah scripts\Nuitka_build.bat. Butuh:
   * Windows SDK  -> makeappx.exe dan signtool.exe   (https://developer.microsoft.com/windows/downloads/windows-sdk/)
   * Python proyek (.venv dari Nuitka_build.bat, atau python di PATH) - hanya untuk menulis manifest
 Langkah: tulis manifest + logo (sumber tunggal: core\explorer_menu_win11.py) -> siapkan sertifikat self-signed di
 CurrentUser\My (dibuat sekali, dipakai ulang) -> makeappx pack -> signtool sign -> ekspor .cer (kunci PUBLIK).

 Hasil di native\explorer_cmd\package\ :
   GinkgoExplorerMenu.msix   paket bertanda tangan (tanpa isi: hanya manifest + logo)
   GinkgoExplorerMenu.cer    sertifikat publik; installer memasukkannya ke LocalMachine\TrustedPeople

 Kunci privat sertifikat TIDAK pernah keluar dari PC ini (NonExportable, kecuali -Exportable) dan TIDAK ikut
 ke installer. Siapa pun yang memegang kunci itu bisa menandatangani program yang dipercaya PC pengguna.
 Pakai ulang di PC build lain = buat sertifikat baru, lalu pasang ulang installer di PC pengguna.

 Contoh:
   scripts\build_explorer_msix.bat
   powershell -ExecutionPolicy Bypass -File scripts\build_explorer_msix.ps1 -SdkBin "C:\Program Files (x86)\Windows Kits\10\bin\10.0.28000.0\x64"
#>
param(
    [string]$SdkBin = "",                 # folder berisi makeappx.exe dan signtool.exe (otomatis dicari kalau kosong)
    [string]$Python = "",                 # python.exe (otomatis: .venv, lalu py -3, lalu python)
    [string]$ExeName = "GinkgoApp.exe",   # nama exe aplikasi (ExternalLocation = folder pemasangan)
    [string]$TimestampUrl = "",           # opsional, mis. http://timestamp.digicert.com
    [switch]$Exportable                   # izinkan kunci privat diekspor (untuk cadangan); default: tidak
)

$ErrorActionPreference = "Stop"
$root   = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$outDir = Join-Path $root "native\explorer_cmd\package"
$stage  = Join-Path $root "build_msix\stage"
$msix   = Join-Path $outDir "GinkgoExplorerMenu.msix"
$cer    = Join-Path $outDir "GinkgoExplorerMenu.cer"

function Find-SdkTool([string]$name, [string]$hint) {
    if ($hint) {
        $p = Join-Path $hint $name
        if (Test-Path $p) { return $p }
        throw "$name tidak ada di -SdkBin '$hint'."
    }
    $bin = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin"
    if (Test-Path $bin) {
        $versions = Get-ChildItem $bin -Directory | Where-Object { $_.Name -like "10.*" } | Sort-Object { [version]$_.Name } -Descending
        foreach ($v in $versions) {
            $p = Join-Path $v.FullName "x64\$name"
            if (Test-Path $p) { return $p }
        }
    }
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "$name tidak ditemukan. Pasang Windows SDK (komponen 'Windows SDK Signing Tools for Desktop Apps') atau beri -SdkBin."
}

function Invoke-Checked([string]$what, [scriptblock]$cmd) {
    & $cmd
    if ($LASTEXITCODE -ne 0) { throw "$what gagal (kode $LASTEXITCODE)." }
}

Write-Host "[1/5] Mencari alat..."
$makeappx = Find-SdkTool "makeappx.exe" $SdkBin
$signtool = Find-SdkTool "signtool.exe" $SdkBin

# Pastikan folder SDK (tempat AppxSip.dll berada) ada di PATH sesi ini agar signtool mengenali format .msix
$sdkDir = Split-Path $signtool -Parent
if ($env:PATH -notlike "*$sdkDir*") {
    $env:PATH = "$sdkDir;$env:PATH"
}

if (-not $Python) {
    $venv = Join-Path $root ".venv\Scripts\python.exe"
    if (Test-Path $venv) { $Python = $venv }
    elseif (Get-Command python -ErrorAction SilentlyContinue) { $Python = (Get-Command python).Source }
    else { throw "Python tidak ditemukan. Jalankan Nuitka_build.bat dulu (membuat .venv) atau beri -Python." }
}
Write-Host "      makeappx : $makeappx"
Write-Host "      signtool : $signtool"
Write-Host "      python   : $Python"

Write-Host "[2/5] Menulis manifest + logo ke $stage ..."
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Force -Path $stage, $outDir | Out-Null
$env:PYTHONPATH = Join-Path $root "src"
Invoke-Checked "Penulisan manifest" {
    & $Python -c "import sys; from core import explorer_menu_win11 as w; w.write_package_files(sys.argv[1], sys.argv[2])" $stage $ExeName
}
$manifest = Join-Path $stage "AppxManifest.xml"
if (-not (Test-Path $manifest)) { throw "AppxManifest.xml tidak terbentuk." }
$publisher = ([xml](Get-Content -Raw -Encoding UTF8 $manifest)).Package.Identity.Publisher
Write-Host "      Publisher di manifest: $publisher"

Write-Host "[3/5] Menyiapkan sertifikat penanda tangan (CurrentUser\My, subjek $publisher) ..."
$cert = Get-ChildItem "Cert:\CurrentUser\My" |
    Where-Object { $_.Subject -eq $publisher -and $_.HasPrivateKey -and $_.NotAfter -gt (Get-Date).AddDays(30) } |
    Sort-Object NotAfter -Descending | Select-Object -First 1
if ($cert) {
    Write-Host "      Memakai sertifikat yang sudah ada: $($cert.Thumbprint) (berlaku sampai $($cert.NotAfter.ToString('yyyy-MM-dd')))"
} else {
    $policy = if ($Exportable) { "Exportable" } else { "NonExportable" }
    $cert = New-SelfSignedCertificate -Type Custom -Subject $publisher -KeyUsage DigitalSignature `
        -FriendlyName "Ginkgo App Explorer menu" -CertStoreLocation "Cert:\CurrentUser\My" `
        -KeyExportPolicy $policy -NotAfter (Get-Date).AddYears(5) `
        -TextExtension @("2.5.29.37={text}1.3.6.1.5.5.7.3.3", "2.5.29.19={text}")
    Write-Host "      Sertifikat baru dibuat: $($cert.Thumbprint) ($policy, 5 tahun)"
}
Export-Certificate -Cert $cert -FilePath $cer -Type CERT | Out-Null

Write-Host "[4/5] makeappx pack ..."
# /nv: paket sparse merujuk exe dan DLL yang ada di folder aplikasi (bukan di dalam paket), jadi validasi isi dilewati.
Invoke-Checked "makeappx" { & $makeappx pack /d $stage /p $msix /nv /o }

Write-Host "[5/5] signtool sign ..."
Push-Location $sdkDir
try {
    if ($TimestampUrl) {
        Invoke-Checked "signtool" { & $signtool sign /fd SHA256 /s My /sha1 $cert.Thumbprint /tr $TimestampUrl /td SHA256 $msix }
    } else {
        Invoke-Checked "signtool" { & $signtool sign /fd SHA256 /s My /sha1 $cert.Thumbprint $msix }
    }
} finally {
    Pop-Location
}

Write-Host ""
Write-Host "Selesai:"
Write-Host "  $msix"
Write-Host "  $cer   (SHA-1: $($cert.Thumbprint))"
Write-Host "Kompilasi installer berikutnya (ISCC.exe installer\GinkgoApp.iss) akan menyertakan keduanya."