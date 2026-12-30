# Find firewall rules whose program executable is ginkgoapp.exe
$rules = @(Get-NetFirewallApplicationFilter |
    Where-Object { $_.Program -like "*\ginkgoapp.exe" } |
    Get-NetFirewallRule)

if ($rules.Count -eq 0) {
    Write-Host "No firewall rules found for ginkgoapp.exe." -ForegroundColor Yellow
    return
}

# Display matching rules along with their program paths first
$rules | ForEach-Object {
    [PSCustomObject]@{
        Name      = $_.DisplayName
        Direction = $_.Direction
        Action    = $_.Action
        Program   = ($_ | Get-NetFirewallApplicationFilter).Program
    }
} | Format-List

if ((Read-Host "Delete the $($rules.Count) rule(s) above? (y/n)") -eq "y") {
    $rules | Remove-NetFirewallRule
    Write-Host "Delete command completed. Check for any error messages." -ForegroundColor Green
} else {
    Write-Host "Cancelled."
}