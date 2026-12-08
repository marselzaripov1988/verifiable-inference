@echo off
rem Табло для записи ролика: запустите, затем задайте вопрос боту в Telegram.
chcp 65001 >nul
mode con cols=120 lines=50
cd /d "%~dp0"
python tablo.py ^
  --who "Бот-заказчик=axm1uq57waxxcajk6cwumvcl8lv3wcv5xmdw00nnxy" ^
  --who "Узел 1=axm1fvfvjp5w6nutyhfs47tmqatr9zjtprdg9fu7jx" ^
  --who "Узел 2=axm12qql8th0yfucdkjchs90kvzhu4kejka8uw54eh" ^
  --who "Узел 3=axm1a67wmlrp6c4zklz0atpnfne9lcxhwzzu4stz6g"
pause
