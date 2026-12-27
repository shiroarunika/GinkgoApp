# Cari rule yang nama file programnya persis ginkgo.exe
$rules = @(Get-NetFirewallApplicationFilter |
    Where-Object { $_.Program -like "*\ginkgoapp.exe" } |
    Get-NetFirewallRule)

if ($rules.Count -eq 0) {
    Write-Host "Tidak ada rule untuk ginkgoapp.exe." -ForegroundColor Yellow
    return
}

# Tampilkan dulu, lengkap dengan path programnya
$rules | ForEach-Object {
    [PSCustomObject]@{
        Nama    = $_.DisplayName
        Arah    = $_.Direction
        Aksi    = $_.Action
        Program = ($_ | Get-NetFirewallApplicationFilter).Program
    }
} | Format-List

if ((Read-Host "Hapus $($rules.Count) rule di atas? (y/n)") -eq "y") {
    $rules | Remove-NetFirewallRule
    Write-Host "Perintah hapus sudah dijalankan. Periksa jika ada pesan error." -ForegroundColor Green
} else {
    Write-Host "Dibatalkan."
}