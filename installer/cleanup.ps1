$ErrorActionPreference = "SilentlyContinue"
Stop-ScheduledTask -TaskName "DesktopFlowCoordinator"
Unregister-ScheduledTask -TaskName "DesktopFlowCoordinator" -Confirm:$false
Get-NetFirewallRule -DisplayName "桌面流程协同服务" | Remove-NetFirewallRule
Get-NetFirewallRule -DisplayName "桌面流程主电脑发现" | Remove-NetFirewallRule
Write-Host "协同服务和防火墙规则已移除。数据库与任务数据已保留。"
