# UI Automation checks for the real-tasks set on Windows (scripts/e2e/real_words.py).
# Exit 0 when the check passes, 1 when it does not.
#
#   win_uia.ps1 -Mode window -Title Notepad -Proc notepad [-NeedTitle]
#       a top-level window that belongs to Proc (Title alone when no Proc);
#       with -NeedTitle, a window of Proc whose name contains Title (a title the
#       case asks for, or an app whose process also runs other windows)
#   win_uia.ps1 -Mode front -Title Calculator -Proc CalculatorApp
#       the foreground window is that window
#   win_uia.ps1 -Mode value -Title Calculator -Proc CalculatorApp,win32calc -Text "Display is 4" [-Match contains] [-Alt 4]
#       some element in that window has this value or name; or, with -Alt, a
#       Text element (never a button) is named Alt (win32calc's display)
#   win_uia.ps1 -Mode value -Title Settings -Proc SystemSettings -Text Display -Class BreadcrumbBarItem
#       with -Class, only an element whose class name contains Class counts
#       (Settings' page: the breadcrumb, System > Display)
#   A Store app's window is ApplicationFrameHost's frame (Settings, Calculator):
#   a top-level window belongs to Proc when it, or a window right under it
#   (the app's CoreWindow), is Proc's.
#   win_uia.ps1 -Mode selftest
#       the window match rule alone, no UI Automation: exit 0 when it holds
param(
    [Parameter(Mandatory = $true)][ValidateSet("window", "front", "value", "selftest")][string]$Mode,
    [string]$Title = "",
    [string[]]$Proc = @(),
    [string]$Text = "",
    [ValidateSet("equals", "contains")][string]$Match = "equals",
    [string]$Alt = "",
    [string]$Class = "",
    [switch]$NeedTitle
)
$ErrorActionPreference = "Stop"

# A top-level window counts when it belongs to one of the process ids, or, when
# no process was asked for, when its name contains Title; with -NeedTitle, only
# a window of those processes (any, when no process was asked for) whose name
# contains Title. A title alone never stands for a process: another app's
# window can carry it (Notepad's "Calculator.txt" is not Calculator).
function Test-WindowMatch([string]$name, [int]$procId, [string]$title, [int[]]$procIds, [bool]$needTitle) {
    $titled = [bool]$title -and $name -like "*$title*"
    $owned = $procIds -contains $procId
    if ($needTitle) { return $titled -and ($procIds.Count -eq 0 -or $owned) }
    if ($procIds.Count -gt 0) { return $owned }
    return $titled
}

if ($Mode -eq "selftest") {
    $cases = @(
        # name, pid, title, pids, needTitle, expected
        @("Home - File Explorer", 10, "Public", @(10), $true, $false),  # right process, wrong title
        @("Public - File Explorer", 10, "Public", @(10), $true, $true),
        @("Public - File Explorer", 11, "Public", @(10), $true, $false),  # right title, another process
        @("Home - File Explorer", 10, "Public", @(10), $false, $true),  # without -NeedTitle the process is enough
        @("Calculator.txt - Notepad", 30, "Calculator", @(10), $false, $false),  # the title, another app's window
        @("Calculator", 10, "Calculator", @(10), $false, $true),
        @("Untitled - Notepad", 20, "Notepad", @(), $true, $true),
        @("Untitled - Notepad", 20, "Notepad", @(), $false, $true)  # no process asked for: the title
    )
    foreach ($c in $cases) {
        $got = Test-WindowMatch $c[0] $c[1] $c[2] $c[3] $c[4]
        if ($got -ne $c[5]) { Write-Output "selftest failed: $($c[0]) / $($c[2]) need=$($c[4]): $got"; exit 1 }
    }
    Write-Output "selftest ok"
    exit 0
}

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class E2EUser32 {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}
"@

$pids = @()
if ($Proc) {
    $pids = @(Get-Process -Name $Proc -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
    # A Store app's frame (ApplicationFrameHost) can stay listed after the app
    # itself quit: with no process of the app, its window is not open.
    if ($pids.Count -eq 0) { exit 1 }
}

function Get-Windows {
    $root = [Windows.Automation.AutomationElement]::RootElement
    $all = $root.FindAll([Windows.Automation.TreeScope]::Children, [Windows.Automation.Condition]::TrueCondition)
    foreach ($w in $all) {
        $name = $w.Current.Name
        $owner = $w.Current.ProcessId
        if ($pids.Count -gt 0 -and -not ($pids -contains $owner) -and $w.Current.ClassName -eq "ApplicationFrameWindow") {
            # The frame is ApplicationFrameHost's; the app's own window is a child.
            $kids = $w.FindAll([Windows.Automation.TreeScope]::Children, [Windows.Automation.Condition]::TrueCondition)
            foreach ($k in $kids) { if ($pids -contains $k.Current.ProcessId) { $owner = $k.Current.ProcessId; break } }
        }
        if (Test-WindowMatch $name $owner $Title $pids $NeedTitle.IsPresent) { $w }
    }
}

function Test-Value([string]$v) {
    if ($null -eq $v -or $v -eq "") { return $false }
    if ($Match -eq "contains") { return $v.Contains($Text) }
    return $v -eq $Text
}

$windows = @(Get-Windows)
if ($Mode -eq "window") {
    if ($windows.Count -gt 0) { exit 0 } else { exit 1 }
}
if ($Mode -eq "front") {
    $fg = [E2EUser32]::GetForegroundWindow()
    foreach ($w in $windows) {
        if ([IntPtr]$w.Current.NativeWindowHandle -eq $fg) { exit 0 }
    }
    exit 1
}
foreach ($w in $windows) {
    $els = $w.FindAll([Windows.Automation.TreeScope]::Descendants, [Windows.Automation.Condition]::TrueCondition)
    foreach ($e in $els) {
        if ($Class -and -not $e.Current.ClassName.Contains($Class)) { continue }
        if (Test-Value $e.Current.Name) { exit 0 }
        if ($Alt -and $e.Current.ControlType -eq [Windows.Automation.ControlType]::Text -and $e.Current.Name.Trim() -eq $Alt) { exit 0 }
        try {
            $vp = $e.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
            if (Test-Value $vp.Current.Value) { exit 0 }
        } catch { }
        try {
            $tp = $e.GetCurrentPattern([Windows.Automation.TextPattern]::Pattern)
            if (Test-Value $tp.DocumentRange.GetText(100000)) { exit 0 }
        } catch { }
    }
}
exit 1
