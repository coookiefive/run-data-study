@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
title 步道乐跑 · 分享版

echo ============================================
echo   步道乐跑 一键提交工具（分享版）
echo ============================================
echo.
echo [1] 从模拟器/真机获取 token（需微信已登录并打开过乐跑小程序）
echo [2] 干跑检查（不提交）
echo [3] 立即提交（--end-now）
echo [4] 按真实时长等待提交（--real）
echo [5] 自检（不联网）
echo [0] 退出
echo.
set /p "SEL=请选择: "
if "%SEL%"=="0" goto :eof
if "%SEL%"=="5" (
  %PY% tools\submit\submit.py selftest
  pause
  goto :eof
)
set /p "UID=你的 uid（取 token 时必填，其它可留空回车）: "
if not "%UID%"=="" set "UID_ARG=--uid %UID%"
if "%SEL%"=="1" (
  %PY% tools\submit\get_token.py %UID_ARG%
  pause
  goto :eof
)
set /p "DIST=里程 km（默认 3.5）: "
if "%DIST%"=="" set "DIST=3.5"
if "%SEL%"=="2" set "MODE=--dry-run"
if "%SEL%"=="3" set "MODE=--end-now"
if "%SEL%"=="4" set "MODE=--real"
%PY% tools\submit\daily.py --distance %DIST% --cp-epoch %MODE%
pause
