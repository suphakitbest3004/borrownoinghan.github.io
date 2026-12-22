@echo off
chcp 65001 >nul
title ระบบบริการยืม-คืนวัสดุและครุภัณฑ์ - วิทยาลัยการอาชีพหนองหาน
color 0B

echo.
echo ===================================================================
echo     ระบบบริการยืม-คืนวัสดุและครุภัณฑ์พร้อมการแจ้งเตือน
echo            วิทยาลัยการอาชีพหนองหาน จ.อุดรธานี
echo ===================================================================
echo.

cd /d "%~dp0"

echo [*] กำลังตรวจสอบตัวจัดการ Python...
where uv >nul 2>&1
if not errorlevel 1 goto run_with_uv

python --version >nul 2>&1
if not errorlevel 1 goto run_with_python

color 0C
echo [!] ไม่พบทั้ง uv และ Python ที่ใช้งานได้
echo     ติดตั้ง uv หรือ Python แล้วลองเปิดไฟล์นี้อีกครั้ง
goto finish

:run_with_uv
echo [*] ใช้ uv ตรวจสอบและเตรียม dependencies จาก requirements.txt
echo [*] กำลังเริ่ม Flask Server ที่ http://127.0.0.1:5000
echo.
start "" http://127.0.0.1:5000
uv run --with-requirements requirements.txt python app.py
if errorlevel 1 echo [!] เซิร์ฟเวอร์หยุดทำงานหรือเริ่มไม่สำเร็จ ตรวจสอบข้อความผิดพลาดด้านบน
goto finish

:run_with_python
echo [*] กำลังเริ่ม Flask Server ที่ http://127.0.0.1:5000
echo.
start "" http://127.0.0.1:5000
python app.py
if errorlevel 1 echo [!] เซิร์ฟเวอร์หยุดทำงานหรือเริ่มไม่สำเร็จ ตรวจสอบข้อความผิดพลาดด้านบน

:finish
echo.
echo  ปิดหน้าต่างนี้เมื่อต้องการหยุดระบบ
pause
