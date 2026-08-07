import os
import sqlite3
import threading
import urllib.request
import json
import io
from datetime import datetime
from typing import List
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import uvicorn
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

app = FastAPI(title="Crypto Tracker & Price Alerts App")

DB_PATH = "app_data.db"
_plot_lock = threading.Lock()
_db_lock = threading.Lock()

_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.execute("PRAGMA journal_mode=WAL;")
_conn.execute("PRAGMA busy_timeout=5000;")
_conn.execute("PRAGMA synchronous=NORMAL;")
_conn.row_factory = sqlite3.Row


def db_read(query, params=()):
    with _db_lock:
        return _conn.execute(query, params).fetchall()


def db_read_one(query, params=()):
    with _db_lock:
        return _conn.execute(query, params).fetchone()


def db_write(query, params=()):
    with _db_lock:
        _conn.execute(query, params)
        _conn.commit()


def db_write_many(query, param_list):
    with _db_lock:
        _conn.executemany(query, param_list)
        _conn.commit()


def db_write_batch(operations):
    with _db_lock:
        for query, params in operations:
            _conn.execute(query, params)
        _conn.commit()



_conn.execute("""
    CREATE TABLE IF NOT EXISTS tracked_symbols (
        symbol TEXT PRIMARY KEY
    )
""")
_conn.execute("""
    CREATE TABLE IF NOT EXISTS price_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        symbol TEXT NOT NULL,
        price REAL NOT NULL
    )
""")
_conn.execute("""
    CREATE TABLE IF NOT EXISTS price_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        target_price REAL NOT NULL,
        condition TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'АКТИВЕН',
        created_at TEXT NOT NULL
    )
""")
_conn.execute("""
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        message TEXT NOT NULL,
        type TEXT NOT NULL DEFAULT 'info'
    )
""")
_conn.commit()

row = _conn.execute("SELECT COUNT(*) FROM tracked_symbols").fetchone()
if row[0] == 0:
    db_write_many("INSERT INTO tracked_symbols (symbol) VALUES (?)", [
        ("BTCUSDT",), ("ETHUSDT",), ("BNBUSDT",), ("SOLUSDT",)
    ])


class TrackedSymbolRequest(BaseModel):
    symbol: str


class PriceAlertRequest(BaseModel):
    symbol: str
    target_price: float
    condition: str


def add_notification(message: str, notif_type: str = "info"):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db_write(
        "INSERT INTO notifications (timestamp, message, type) VALUES (?, ?, ?)",
        (ts, message, notif_type)
    )


def fetch_binance_price(symbol: str) -> float:
    sym = symbol.upper().strip()
    try:
        url = f"https://api.binance.com/api/v3/ticker/price?symbol={sym}"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            p = float(data.get('price', 0))
            if p > 0:
                return p
    except Exception:
        pass
    row = db_read_one(
        "SELECT price FROM price_history WHERE symbol = ? AND price > 0 ORDER BY id DESC LIMIT 1",
        (sym,)
    )
    return float(row[0]) if row else 0.0


def fetch_binance_usdt_symbols() -> List[str]:
    url = "https://api.binance.com/api/v3/ticker/price"
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode('utf-8'))
        return sorted([item['symbol'] for item in data if item['symbol'].endswith('USDT')])


def check_alerts_and_changes(symbol: str, current_price: float):
    if current_price <= 0:
        return
    sym = symbol.upper()
    row = db_read_one(
        "SELECT price FROM price_history WHERE symbol = ? AND price > 0 ORDER BY id DESC LIMIT 1",
        (sym,)
    )
    prev_price = float(row[0]) if row else 0.0

    if prev_price > 0:
        diff = current_price - prev_price
        pct = (diff / prev_price) * 100
        if abs(pct) >= 0.5:
            direction = "выросла" if diff > 0 else "упала"
            add_notification(
                f"Цена {sym} {direction} на {abs(pct):.2f}% (текущая: ${current_price:.2f})",
                "warning"
            )

    alerts = db_read(
        "SELECT id, target_price, condition FROM price_alerts WHERE symbol = ? AND status = 'АКТИВЕН'",
        (sym,)
    )
    ops = []
    for alert_id, target_price, condition in alerts:
        triggered = False
        cond_str = condition.upper()
        if cond_str in ("ABOVE", "ВЫШЕ") and current_price >= target_price:
            triggered = True
        elif cond_str in ("BELOW", "НИЖЕ") and current_price <= target_price:
            triggered = True
        if triggered:
            ops.append(("UPDATE price_alerts SET status = 'СРАБОТАЛ' WHERE id = ?", (alert_id,)))
            add_notification(
                f"Сработал алерт для {sym}! Достигнут порог {condition} ${target_price:.2f} (текущая: ${current_price:.2f})",
                "alert"
            )
    if ops:
        db_write_batch(ops)


@app.get("/api/symbols")
def get_available_symbols():
    try:
        return {"symbols": fetch_binance_usdt_symbols()}
    except Exception:
        return {"symbols": ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "ADAUSDT", "XRPUSDT", "DOGEUSDT"]}


@app.get("/api/tracked")
def get_tracked_symbols():
    rows = db_read("SELECT symbol FROM tracked_symbols")
    symbols = [row[0] for row in rows]

    fetched = []
    for s in symbols:
        p = fetch_binance_price(s)
        fetched.append((s, p))

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for s, p in fetched:
        if p > 0:
            check_alerts_and_changes(s, p)

    history_ops = []
    for s, p in fetched:
        if p > 0:
            history_ops.append((
                "INSERT INTO price_history (timestamp, symbol, price) VALUES (?, ?, ?)",
                (ts, s, p)
            ))
    if history_ops:
        db_write_batch(history_ops)

    return {"tracked": [{"symbol": s, "price": p, "timestamp": ts} for s, p in fetched]}


@app.post("/api/tracked")
def add_tracked_symbol(payload: TrackedSymbolRequest):
    sym = payload.symbol.upper().strip()
    if not sym:
        raise HTTPException(status_code=400, detail="Тикер не может быть пустым")
    p = fetch_binance_price(sym)
    if p <= 0:
        raise HTTPException(status_code=400, detail=f"Не удалось получить корректную цену для '{sym}' на Binance")
    db_write("INSERT OR IGNORE INTO tracked_symbols (symbol) VALUES (?)", (sym,))
    add_notification(f"Монета {sym} успешно добавлена в отслеживаемые", "success")
    return {"message": f"Монета {sym} добавлена"}


@app.delete("/api/tracked/{symbol}")
def remove_tracked_symbol(symbol: str):
    sym = symbol.upper().strip()
    db_write("DELETE FROM tracked_symbols WHERE symbol = ?", (sym,))
    add_notification(f"Монета {sym} удалена из отслеживаемых", "info")
    return {"message": f"Монета {sym} удалена"}


@app.get("/api/alerts")
def get_alerts():
    rows = db_read("SELECT id, symbol, target_price, condition, status, created_at FROM price_alerts ORDER BY id DESC")
    return {"alerts": [dict(row) for row in rows]}


@app.post("/api/alerts")
def create_alert(payload: PriceAlertRequest):
    sym = payload.symbol.upper().strip()
    cond = payload.condition.upper().strip()
    if cond not in ("ABOVE", "BELOW", "ВЫШЕ", "НИЖЕ"):
        raise HTTPException(status_code=400, detail="Условие должно быть 'ВЫШЕ' или 'НИЖЕ'")
    norm_cond = "ВЫШЕ" if cond in ("ABOVE", "ВЫШЕ") else "НИЖЕ"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db_write(
        "INSERT INTO price_alerts (symbol, target_price, condition, status, created_at) VALUES (?, ?, ?, 'АКТИВЕН', ?)",
        (sym, payload.target_price, norm_cond, ts)
    )
    add_notification(f"Создан алерт: {sym} {norm_cond} ${payload.target_price:.2f}", "success")
    return {"message": f"Алерт создан для {sym}"}


@app.delete("/api/alerts/{alert_id}")
def delete_alert(alert_id: int):
    db_write("DELETE FROM price_alerts WHERE id = ?", (alert_id,))
    add_notification(f"Алерт #{alert_id} удален", "info")
    return {"message": "Алерт удален"}


@app.get("/api/notifications")
def get_notifications():
    rows = db_read("SELECT id, timestamp, message, type FROM notifications ORDER BY id DESC LIMIT 20")
    return {"notifications": [dict(row) for row in rows]}


@app.get("/api/chart/{symbol}")
def get_symbol_chart(symbol: str):
    sym = symbol.upper().strip()
    rows = db_read(
        "SELECT timestamp, price FROM price_history WHERE symbol = ? AND price > 0 ORDER BY id DESC LIMIT 100",
        (sym,)
    )

    if not rows:
        with _plot_lock:
            plt.figure(figsize=(7, 3.5))
            plt.text(0.5, 0.5, f"Нет данных для {sym}\nДождитесь накопления истории цен",
                     ha='center', va='center', fontsize=14, color='#94a3b8')
            plt.axis('off')
            plt.tight_layout()
            buf = io.BytesIO()
            plt.savefig(buf, format='png', facecolor='#1e293b')
            plt.close()
            buf.seek(0)
        return Response(content=buf.getvalue(), media_type="image/png")

    rows = list(reversed(rows))
    timestamps = [r[0].split(" ")[-1] if " " in r[0] else r[0] for r in rows]
    prices = [r[1] for r in rows]

    step = max(1, len(timestamps) // 15)
    display_ts = [t if i % step == 0 else "" for i, t in enumerate(timestamps)]

    with _plot_lock:
        fig, ax = plt.subplots(figsize=(7, 3.5))
        ax.plot(range(len(prices)), prices, marker='o', markersize=3, color='#38bdf8', linewidth=2)
        ax.set_title(f"Динамика цены {sym}", color='#f8fafc', fontsize=12)
        ax.set_xlabel("Время", color='#94a3b8')
        ax.set_ylabel("Цена (USDT)", color='#94a3b8')
        ax.set_xticks(range(len(display_ts)))
        ax.set_xticklabels(display_ts, rotation=45, fontsize=7, color='#94a3b8')
        ax.tick_params(axis='y', colors='#94a3b8', labelsize=8)
        ax.grid(True, linestyle='--', alpha=0.3)
        ax.set_facecolor('#1e293b')
        fig.patch.set_facecolor('#1e293b')
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format='png')
        plt.close(fig)
        buf.seek(0)

    return Response(content=buf.getvalue(), media_type="image/png")


@app.get("/", response_class=HTMLResponse)
def serve_webapp():
    html_content = """<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Студия мониторинга криптовалют и ценовых алертов</title>
    <style>
        :root {
            --bg-color: #0f172a;
            --card-bg: #1e293b;
            --text-main: #f8fafc;
            --text-sub: #94a3b8;
            --accent: #38bdf8;
            --accent-hover: #0284c7;
            --success: #22c55e;
            --danger: #ef4444;
            --warning: #f59e0b;
            --border: #334155;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }
        body { background: var(--bg-color); color: var(--text-main); padding: 20px; line-height: 1.5; }
        header { text-align: center; margin-bottom: 25px; }
        header h1 { font-size: 2rem; color: var(--accent); margin-bottom: 5px; }
        header p { color: var(--text-sub); }
        .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 20px; margin-bottom: 25px; }
        .card { background: var(--card-bg); border: 1px solid var(--border); border-radius: 12px; padding: 20px; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); }
        .card h2 { font-size: 1.2rem; margin-bottom: 15px; border-bottom: 1px solid var(--border); padding-bottom: 8px; color: var(--accent); }
        .form-group { margin-bottom: 12px; }
        label { display: block; font-size: 0.85rem; color: var(--text-sub); margin-bottom: 4px; }
        input, select { width: 100%; padding: 10px; background: #0f172a; border: 1px solid var(--border); border-radius: 6px; color: #fff; font-size: 0.95rem; }
        input:focus, select:focus { border-color: var(--accent); outline: none; }
        button { width: 100%; padding: 10px; background: var(--accent); color: #000; font-weight: bold; border: none; border-radius: 6px; cursor: pointer; transition: background 0.2s; }
        button:hover { background: var(--accent-hover); color: #fff; }
        .btn-small { width: auto; padding: 5px 10px; font-size: 0.8rem; border-radius: 4px; font-weight: normal; }
        .btn-chart { background: #0ea5e9; color: #fff; margin-right: 5px; }
        .btn-chart:hover { background: #0284c7; }
        .btn-danger { background: var(--danger); color: #fff; }
        .btn-danger:hover { background: #dc2626; }
        table { width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 0.9rem; }
        th, td { text-align: left; padding: 10px; border-bottom: 1px solid var(--border); }
        th { color: var(--text-sub); font-weight: 600; }
        .badge { display: inline-block; padding: 3px 8px; border-radius: 12px; font-size: 0.75rem; font-weight: bold; }
        .badge-active { background: rgba(34, 197, 94, 0.2); color: var(--success); }
        .badge-triggered { background: rgba(239, 68, 68, 0.2); color: var(--danger); }
        .price-up { color: var(--success); font-weight: bold; }
        .flex-row { display: flex; gap: 10px; align-items: flex-end; }
        .search-box { margin-bottom: 10px; }

        .modal { display: none; position: fixed; z-index: 100; left: 0; top: 0; width: 100%; height: 100%; background-color: rgba(0,0,0,0.7); }
        .modal-content { background-color: var(--card-bg); margin: 10% auto; padding: 20px; border: 1px solid var(--border); border-radius: 12px; width: 90%; max-width: 750px; text-align: center; }
        .close { color: var(--text-sub); float: right; font-size: 28px; font-weight: bold; cursor: pointer; }
        .close:hover { color: #fff; }
        .notif-list { max-height: 250px; overflow-y: auto; }
        .notif-item { padding: 8px 12px; border-bottom: 1px solid var(--border); font-size: 0.85rem; display: flex; justify-content: space-between; }
        .notif-time { color: var(--text-sub); margin-left: 10px; white-space: nowrap; }
        .notif-alert { color: var(--danger); font-weight: bold; }
        .notif-warning { color: var(--warning); }
        .notif-success { color: var(--success); }
    </style>
</head>
<body>
    <header>
        <h1>Студия мониторинга криптовалют и ценовых алертов</h1>
        <p>Мониторинг котировок Binance в реальном времени, алерты и графики динамики</p>
    </header>

    <div class="grid">
        <div class="card">
            <h2>Добавить криптовалюту для отслеживания</h2>
            <div class="form-group search-box">
                <label for="symbolSearch">Поиск валютной пары:</label>
                <input type="text" id="symbolSearch" placeholder="Введите тикер, например BTC, ETH..." oninput="filterSymbols()">
            </div>
            <div class="form-group">
                <label for="symbolSelect">Выберите торговую пару Binance:</label>
                <select id="symbolSelect" size="4">
                    <option value="">Загрузка списка пар...</option>
                </select>
            </div>
            <button onclick="addTrackedSymbol()">+ Отслеживать выбранную монету</button>
        </div>

        <div class="card">
            <h2>Настройка ценового алерта</h2>
            <div class="form-group">
                <label for="alertSymbol">Тикер валютной пары:</label>
                <input type="text" id="alertSymbol" placeholder="например, BTCUSDT">
            </div>
            <div class="flex-row">
                <div class="form-group" style="flex: 1;">
                    <label for="alertPrice">Целевая цена ($):</label>
                    <input type="number" id="alertPrice" step="any" placeholder="65000">
                </div>
                <div class="form-group" style="flex: 1;">
                    <label for="alertCond">Условие срабатывания:</label>
                    <select id="alertCond">
                        <option value="ВЫШЕ">ВЫШЕ (&ge;)</option>
                        <option value="НИЖЕ">НИЖЕ (&le;)</option>
                    </select>
                </div>
            </div>
            <button onclick="createAlert()">Создать алерт</button>
        </div>
    </div>

    <div class="grid">
        <div class="card" style="grid-column: span 2;">
            <h2>Котировки отслеживаемых криптовалют</h2>
            <table id="trackedTable">
                <thead>
                    <tr>
                        <th>Тикер</th>
                        <th>Текущая цена (USDT)</th>
                        <th>Время обновления</th>
                        <th>Действия</th>
                    </tr>
                </thead>
                <tbody></tbody>
            </table>
        </div>

        <div class="card">
            <h2>Журнал уведомлений и событий</h2>
            <div class="notif-list" id="notifContainer">
                <div class="notif-item">Загрузка уведомлений...</div>
            </div>
        </div>
    </div>

    <div class="card" style="margin-bottom: 25px;">
        <h2>Активные и сработавшие алерты</h2>
        <table id="alertsTable">
            <thead>
                <tr>
                    <th>Тикер</th>
                    <th>Целевая цена</th>
                    <th>Условие</th>
                    <th>Статус</th>
                    <th>Время создания</th>
                    <th>Действие</th>
                </tr>
            </thead>
            <tbody></tbody>
        </table>
    </div>

    <div id="chartModal" class="modal">
        <div class="modal-content">
            <span class="close" onclick="closeChartModal()">&times;</span>
            <h2 id="modalChartTitle" style="margin-bottom: 15px;">График цен</h2>
            <div id="chartLoading" style="display:none; color: var(--text-sub); padding: 40px;">Загрузка графика...</div>
            <img id="chartImage" src="" alt="График динамики цен" style="max-width: 100%; border-radius: 8px; display: none;">
        </div>
    </div>

    <script>
        let allSymbolsList = [];
        let pollTimeoutId = null;
        const targetIntervalMs = 2000;
        let pollingActive = true;

        async function pollCycle() {
            if (!pollingActive) return;
            const startTime = Date.now();
            try {
                await Promise.all([loadTracked(), loadAlerts(), loadNotifications()]);
            } catch(e) {
                console.error(e);
            }
            if (pollingActive) {
                const elapsed = Date.now() - startTime;
                const delay = Math.max(100, targetIntervalMs - elapsed);
                pollTimeoutId = setTimeout(pollCycle, delay);
            }
        }

        async function loadAvailableSymbols() {
            try {
                const res = await fetch('/api/symbols');
                const data = await res.json();
                allSymbolsList = data.symbols || [];
                filterSymbols();
            } catch(e) { console.error(e); }
        }

        function filterSymbols() {
            const query = document.getElementById('symbolSearch').value.toUpperCase().trim();
            const sel = document.getElementById('symbolSelect');
            sel.innerHTML = '';
            const filtered = allSymbolsList.filter(s => s.includes(query));
            const displayList = filtered.length > 0 ? filtered.slice(0, 100) : allSymbolsList.slice(0, 100);
            displayList.forEach(s => {
                const opt = document.createElement('option');
                opt.value = s;
                opt.textContent = s;
                sel.appendChild(opt);
            });
            if (sel.options.length > 0) sel.selectedIndex = 0;
        }

        async function loadTracked() {
            try {
                const res = await fetch('/api/tracked');
                if (!res.ok) return;
                const data = await res.json();
                if (!data || !data.tracked) return;
                const tbody = document.querySelector('#trackedTable tbody');

                const existingRows = new Map();
                tbody.querySelectorAll('tr[data-symbol]').forEach(row => {
                    existingRows.set(row.getAttribute('data-symbol'), row);
                });

                const currentSymbols = new Set(data.tracked.map(i => i.symbol));
                existingRows.forEach((row, sym) => {
                    if (!currentSymbols.has(sym)) row.remove();
                });

                data.tracked.forEach(item => {
                    const priceFormatted = item.price > 0 ? '$' + item.price.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2}) : 'Загрузка...';
                    if (existingRows.has(item.symbol)) {
                        const tr = existingRows.get(item.symbol);
                        const priceCell = tr.querySelector('.price-cell');
                        const timeCell = tr.querySelector('.time-cell');
                        if (priceCell) priceCell.textContent = priceFormatted;
                        if (timeCell) timeCell.textContent = item.timestamp;
                    } else {
                        const tr = document.createElement('tr');
                        tr.setAttribute('data-symbol', item.symbol);
                        tr.innerHTML = `
                            <td><strong>${item.symbol}</strong></td>
                            <td class="price-up price-cell">${priceFormatted}</td>
                            <td class="time-cell">${item.timestamp}</td>
                            <td>
                                <button class="btn-small btn-chart" onclick="openChartModal('${item.symbol}')">График цен</button>
                                <button class="btn-small btn-danger" onclick="removeTracked('${item.symbol}')">Удалить</button>
                            </td>
                        `;
                        tbody.appendChild(tr);
                    }
                });
            } catch(e) { console.error(e); }
        }

        async function addTrackedSymbol() {
            const sel = document.getElementById('symbolSelect');
            const searchInput = document.getElementById('symbolSearch');
            let sym = sel.value || searchInput.value.toUpperCase().trim();
            if(!sym) return alert('Пожалуйста, выберите или введите тикер пары.');
            try {
                const res = await fetch('/api/tracked', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({symbol: sym})
                });
                if(!res.ok) {
                    const err = await res.json();
                    alert(err.detail || 'Не удалось добавить монету');
                    return;
                }
                loadTracked();
                loadNotifications();
            } catch(e) { alert('Ошибка при добавлении монеты: ' + e); }
        }

        async function removeTracked(sym) {
            await fetch('/api/tracked/' + sym, { method: 'DELETE' });
            const row = document.querySelector(`tr[data-symbol="${sym}"]`);
            if (row) row.remove();
            loadNotifications();
        }

        async function loadAlerts() {
            try {
                const res = await fetch('/api/alerts');
                if (!res.ok) return;
                const data = await res.json();
                const tbody = document.querySelector('#alertsTable tbody');
                tbody.innerHTML = '';
                data.alerts.forEach(item => {
                    const badgeClass = item.status === 'СРАБОТАЛ' ? 'badge-triggered' : 'badge-active';
                    const tr = document.createElement('tr');
                    tr.innerHTML = `
                        <td><strong>${item.symbol}</strong></td>
                        <td>$${item.target_price.toLocaleString()}</td>
                        <td>${item.condition}</td>
                        <td><span class="badge ${badgeClass}">${item.status}</span></td>
                        <td>${item.created_at}</td>
                        <td><button class="btn-small btn-danger" onclick="deleteAlert(${item.id})">Удалить</button></td>
                    `;
                    tbody.appendChild(tr);
                });
            } catch(e) { console.error(e); }
        }

        async function createAlert() {
            const symbolInput = document.getElementById('alertSymbol');
            const priceInput = document.getElementById('alertPrice');
            const symbol = symbolInput.value.trim().toUpperCase();
            const target_price = parseFloat(priceInput.value);
            const condition = document.getElementById('alertCond').value;
            if(!symbol || isNaN(target_price)) return alert('Пожалуйста, введите корректный тикер и целевую цену.');
            try {
                const res = await fetch('/api/alerts', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({symbol, target_price, condition})
                });
                if(!res.ok) {
                    const err = await res.json();
                    alert(err.detail || 'Ошибка создания алерта');
                    return;
                }
                symbolInput.value = '';
                priceInput.value = '';
                loadAlerts();
                loadNotifications();
            } catch(e) { alert('Ошибка создания алерта: ' + e); }
        }

        async function deleteAlert(id) {
            await fetch('/api/alerts/' + id, { method: 'DELETE' });
            loadAlerts();
            loadNotifications();
        }

        async function loadNotifications() {
            try {
                const res = await fetch('/api/notifications');
                if (!res.ok) return;
                const data = await res.json();
                const container = document.getElementById('notifContainer');
                container.innerHTML = '';
                if (!data.notifications || data.notifications.length === 0) {
                    container.innerHTML = '<div class="notif-item" style="color: var(--text-sub);">Нет уведомлений</div>';
                    return;
                }
                data.notifications.forEach(item => {
                    const div = document.createElement('div');
                    let typeClass = 'notif-info';
                    if (item.type === 'alert') typeClass = 'notif-alert';
                    else if (item.type === 'warning') typeClass = 'notif-warning';
                    else if (item.type === 'success') typeClass = 'notif-success';
                    div.className = 'notif-item ' + typeClass;
                    const timePart = item.timestamp && item.timestamp.includes(' ') ? item.timestamp.split(' ')[1] : item.timestamp;
                    div.innerHTML = `<span>${item.message}</span><span class="notif-time">${timePart}</span>`;
                    container.appendChild(div);
                });
            } catch(e) { console.error(e); }
        }

        function openChartModal(symbol) {
            const modal = document.getElementById('chartModal');
            const img = document.getElementById('chartImage');
            const loading = document.getElementById('chartLoading');
            const title = document.getElementById('modalChartTitle');
            title.textContent = 'График динамики цены для ' + symbol;
            img.style.display = 'none';
            loading.style.display = 'block';
            loading.textContent = 'Загрузка графика...';
            modal.style.display = 'block';
            const newImg = new Image();
            newImg.onload = function() {
                img.src = newImg.src;
                img.style.display = 'block';
                loading.style.display = 'none';
            };
            newImg.onerror = function() {
                loading.textContent = 'Не удалось загрузить график. Дождитесь накопления данных.';
            };
            newImg.src = '/api/chart/' + symbol + '?t=' + new Date().getTime();
        }

        function closeChartModal() {
            document.getElementById('chartModal').style.display = 'none';
            document.getElementById('chartLoading').style.display = 'none';
        }

        window.onclick = function(event) {
            const modal = document.getElementById('chartModal');
            if (event.target === modal) closeChartModal();
        }

        loadAvailableSymbols();
        pollCycle();
    </script>
</body>
</html>"""
    return HTMLResponse(content=html_content, status_code=200)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
