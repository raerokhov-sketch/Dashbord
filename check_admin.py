# -*- coding: utf-8 -*-
"""
Проверка: считывается ли ФИО администратора из шапки отчёта.

Запуск:
    python check_admin.py
"""

from pathlib import Path

from marked_clients_yesterday import read_admin_from_report

file = Path("Отчёт_183947_20261204.xlsx")

print(f"Файл: {file}")
print(f"Администратор: {read_admin_from_report(file) or 'НЕ НАЙДЕН'}")