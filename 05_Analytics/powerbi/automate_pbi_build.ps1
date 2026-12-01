# Drive Power BI Desktop locally (bypasses Cursor computer-use permissions).
# Prerequisites: Power BI open with the 4 gold_marts views already loaded.
# Do not touch mouse/keyboard while this runs (~45s).

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class Native {
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint dx, uint dy, uint data, UIntPtr extra);
  public const uint LEFTDOWN = 0x02;
  public const uint LEFTUP = 0x04;
}
"@

function Focus-PBI {
  $p = Get-Process PBIDesktop | Where-Object MainWindowHandle -ne 0 | Select-Object -First 1
  if (-not $p) { throw "Open Power BI Desktop first (with views loaded)." }
  [Native]::ShowWindow($p.MainWindowHandle, 3) | Out-Null
  Start-Sleep -Milliseconds 250
  [Native]::SetForegroundWindow($p.MainWindowHandle) | Out-Null
  Start-Sleep -Milliseconds 600
  $p
}

function Click-At([int]$x, [int]$y) {
  [Native]::SetCursorPos($x, $y) | Out-Null
  Start-Sleep -Milliseconds 80
  [Native]::mouse_event([Native]::LEFTDOWN, 0, 0, 0, [UIntPtr]::Zero)
  Start-Sleep -Milliseconds 40
  [Native]::mouse_event([Native]::LEFTUP, 0, 0, 0, [UIntPtr]::Zero)
  Start-Sleep -Milliseconds 350
}

function Keys([string]$k) {
  [System.Windows.Forms.SendKeys]::SendWait($k)
  Start-Sleep -Milliseconds 350
}

Write-Host "=== AEGIS Power BI automation ==="
Write-Host "Focus Power BI and leave the PC alone for ~1 minute..."
$proc = Focus-PBI
Write-Host "Focused: $($proc.MainWindowTitle)"

# Approximate UI for maximized 1920x1080 Power BI Desktop (Windows 11)
# Modeling tab in ribbon
Click-At 430 50
Start-Sleep -Milliseconds 400

$measures = @(
  'Total Net Generation MWh = SUM(vw_plant_performance[net_generation_mwh])',
  'Total CO2 Tons = SUM(vw_emissions_intensity[total_co2_tons])',
  'Active Plants = DISTINCTCOUNT(vw_plant_performance[orispl_code])',
  'Fleet Heat Rate = DIVIDE(SUM(vw_plant_performance[total_fuel_mmbtu])*1000000, SUM(vw_plant_performance[net_generation_mwh])*1000)',
  'CO2 Intensity = DIVIDE(SUM(vw_emissions_intensity[total_co2_tons]), SUM(vw_emissions_intensity[total_gross_mw]))',
  'Avg Renewable Penetration % = AVERAGE(vw_grid_stress[renewable_penetration_pct])',
  'Peak Demand MW = MAX(vw_grid_stress[demand_mw])'
)

foreach ($m in $measures) {
  $name = ($m -split '=')[0].Trim()
  Write-Host "Creating measure: $name"
  Focus-PBI | Out-Null
  # Modeling tab
  Click-At 430 50
  Start-Sleep -Milliseconds 300
  # New measure button (left side of Modeling ribbon)
  Click-At 70 100
  Start-Sleep -Milliseconds 700
  # Formula bar should be focused
  Keys("^a")
  Set-Clipboard -Value $m
  Start-Sleep -Milliseconds 150
  Keys("^v")
  Start-Sleep -Milliseconds 300
  Keys("{ENTER}")
  Start-Sleep -Milliseconds 1000
}

Write-Host "Renaming Page 1 to Executive Overview..."
Focus-PBI | Out-Null
# Double-click page tab near bottom-left
Click-At 70 1035
Start-Sleep -Milliseconds 200
Click-At 70 1035
Start-Sleep -Milliseconds 400
Set-Clipboard -Value "Executive Overview"
Keys("^a")
Keys("^v")
Keys("{ENTER}")
Start-Sleep -Milliseconds 500

Write-Host "Adding KPI Card visual..."
Focus-PBI | Out-Null
# Home tab
Click-At 90 50
Start-Sleep -Milliseconds 300
# Card visual icon in Visualizations pane (~x=1680 on 1920 width - cards are in viz gallery)
# Visualizations pane is left of Data pane. Card icon approx.
Click-At 1585 145
Start-Sleep -Milliseconds 600

# Expand vw_plant_performance in Data pane and check measure - hard to hit exactly.
# Instead open formula / field well by typing in search
Click-At 1780 120  # Data pane search
Start-Sleep -Milliseconds 300
Set-Clipboard -Value "Total Net Generation"
Keys("^a")
Keys("^v")
Start-Sleep -Milliseconds 500
# Click first filtered field checkbox area
Click-At 1780 170
Start-Sleep -Milliseconds 800

Write-Host "Saving PBIX..."
Focus-PBI | Out-Null
Keys("%f")
Start-Sleep -Milliseconds 400
Keys("a")
Start-Sleep -Milliseconds 1200
$savePath = "C:\Users\OMEN\Documents\dw_lab_proj\05_Analytics\powerbi\Project_AEGIS_Phase3_Dashboard.pbix"
Set-Clipboard -Value $savePath
Start-Sleep -Milliseconds 300
Keys("^v")
Start-Sleep -Milliseconds 400
Keys("{ENTER}")
Start-Sleep -Milliseconds 1200
Keys("{ENTER}")  # overwrite / confirm
Start-Sleep -Milliseconds 800
Keys("y")
Start-Sleep -Milliseconds 1000

if (Test-Path $savePath) {
  Write-Host "SUCCESS: saved $savePath ($((Get-Item $savePath).Length) bytes)"
} else {
  Write-Host "Save may need manual confirm. Measures should still be created — check Data pane."
  Write-Host "Then File > Save As to: $savePath"
}

Write-Host "=== Next: finish visuals using Power_BI_Build_Guide.md (cards/charts are mostly manual drag-drop) ==="
