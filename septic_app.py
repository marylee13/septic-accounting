#!/usr/bin/env python3
"""
Приложение для предпринимателя по откачке септиков.
Streamlit + SQLite.
День начинается в 08:00 по Красноярскому времени (Asia/Krasnoyarsk).

Улучшения:
- Выбор конкретных машин: 10+10 / 10+12 / 10+10+12
- Повторные клиенты: при вводе адреса показываем историю и предлагаем прошлый объём/цену
- Очередь на несколько дней вперёд
"""

import streamlit as st
import sqlite3
import pandas as pd
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import itertools
import json
from typing import List, Dict, Optional

# ==================== КОНФИГУРАЦИЯ ====================
TZ = ZoneInfo("Asia/Krasnoyarsk")
DB_PATH = Path(__file__).parent / "septic_data.db"
DAY_START_HOUR = 8

# Возможные конфигурации машин
TRUCK_OPTIONS = {
    "10+10": [10, 10],
    "10+12": [10, 12],
    "10+10+12": [10, 10, 12],
}

# ==================== БАЗА ДАННЫХ ====================
def get_connection():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_connection()
    cur = conn.cursor()
    
    cur.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL UNIQUE,
            name TEXT,
            phone TEXT,
            notes TEXT,
            created_at TEXT NOT NULL
        )
    """)
    
    cur.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER,
            address TEXT NOT NULL,
            volume_m3 REAL NOT NULL,
            amount REAL NOT NULL,
            scheduled_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            notes TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (client_id) REFERENCES clients(id)
        )
    """)
    
    # capacities храним как JSON-строку, например "[10, 12]"
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_settings (
            day_date TEXT PRIMARY KEY,
            capacities TEXT NOT NULL,
            notes TEXT,
            created_at TEXT NOT NULL
        )
    """)
    
    cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_reports (
            day_date TEXT PRIMARY KEY,
            total_amount REAL,
            total_volume REAL,
            orders_count INTEGER,
            closed_at TEXT,
            notes TEXT
        )
    """)
    
    conn.commit()
    conn.close()

def now_kras():
    return datetime.now(TZ)

def today_kras() -> date:
    return now_kras().date()

def parse_dt(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)

# ==================== КЛИЕНТЫ ====================
def get_or_create_client(address: str, name: str = None, phone: str = None) -> int:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id FROM clients WHERE address = ?", (address.strip(),))
    row = cur.fetchone()
    if row:
        client_id = row["id"]
        if name or phone:
            updates, params = [], []
            if name:
                updates.append("name = ?")
                params.append(name)
            if phone:
                updates.append("phone = ?")
                params.append(phone)
            params.append(client_id)
            cur.execute(f"UPDATE clients SET {', '.join(updates)} WHERE id = ?", params)
            conn.commit()
    else:
        cur.execute(
            "INSERT INTO clients (address, name, phone, notes, created_at) VALUES (?, ?, ?, ?, ?)",
            (address.strip(), name, phone, None, now_kras().isoformat())
        )
        client_id = cur.lastrowid
        conn.commit()
    conn.close()
    return client_id

def get_all_clients() -> pd.DataFrame:
    conn = get_connection()
    df = pd.read_sql_query("""
        SELECT c.id, c.address, c.name, c.phone, c.notes, c.created_at,
               COUNT(o.id) as orders_count,
               COALESCE(SUM(CASE WHEN o.status = 'done' THEN o.amount ELSE 0 END), 0) as total_spent,
               COALESCE(SUM(CASE WHEN o.status = 'done' THEN o.volume_m3 ELSE 0 END), 0) as total_volume
        FROM clients c
        LEFT JOIN orders o ON c.id = o.client_id
        GROUP BY c.id
        ORDER BY total_spent DESC, orders_count DESC
    """, conn)
    conn.close()
    return df

def get_client_by_address(address: str) -> Optional[Dict]:
    """Возвращает данные клиента + последний заказ."""
    if not address or not address.strip():
        return None
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM clients WHERE address = ?", (address.strip(),))
    client = cur.fetchone()
    if not client:
        conn.close()
        return None
    
    cur.execute("""
        SELECT volume_m3, amount, scheduled_at, status
        FROM orders
        WHERE client_id = ?
        ORDER BY scheduled_at DESC
        LIMIT 5
    """, (client["id"],))
    history = [dict(r) for r in cur.fetchall()]
    conn.close()
    
    return {
        "id": client["id"],
        "address": client["address"],
        "name": client["name"],
        "phone": client["phone"],
        "notes": client["notes"],
        "history": history
    }

def get_all_addresses() -> List[str]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT address FROM clients ORDER BY address")
    addrs = [r["address"] for r in cur.fetchall()]
    conn.close()
    return addrs

# ==================== ЗАКАЗЫ ====================
def add_order(address: str, volume: float, amount: float, scheduled_at: datetime,
              name: str = None, phone: str = None, notes: str = None) -> int:
    client_id = get_or_create_client(address, name, phone)
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO orders (client_id, address, volume_m3, amount, scheduled_at, status, notes, created_at)
        VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
    """, (client_id, address.strip(), volume, amount, scheduled_at.isoformat(), notes, now_kras().isoformat()))
    order_id = cur.lastrowid
    conn.commit()
    conn.close()
    return order_id

def get_orders_for_day(day: date, status: Optional[str] = None) -> pd.DataFrame:
    conn = get_connection()
    start = datetime.combine(day, time(0, 0), tzinfo=TZ).isoformat()
    end = datetime.combine(day, time(23, 59, 59), tzinfo=TZ).isoformat()
    
    query = """
        SELECT o.*, c.name as client_name, c.phone as client_phone
        FROM orders o
        LEFT JOIN clients c ON o.client_id = c.id
        WHERE o.scheduled_at >= ? AND o.scheduled_at <= ?
    """
    params = [start, end]
    if status:
        query += " AND o.status = ?"
        params.append(status)
    query += " ORDER BY o.scheduled_at"
    
    df = pd.read_sql_query(query, conn, params=params)
    conn.close()
    return df

def get_orders_range(start_day: date, end_day: date, status: Optional[str] = "pending") -> pd.DataFrame:
    """Заявки в диапазоне дат."""
    conn = get_connection()
    start = datetime.combine(start_day, time(0, 0), tzinfo=TZ).isoformat()
    end = datetime.combine(end_day, time(23, 59, 59), tzinfo=TZ).isoformat()
    
    query = """
        SELECT o.*, c.name as client_name, c.phone as client_phone
        FROM orders o
        LEFT JOIN clients c ON o.client_id = c.id
        WHERE o.scheduled_at >= ? AND o.scheduled_at <= ?
    """
    params = [start, end]
    if status:
        query += " AND o.status = ?"
        params.append(status)
    query += " ORDER BY o.scheduled_at"
    
    df = pd.read_sql_query(query, conn, params=params)
    conn.close()
    return df

def update_order_status(order_id: int, status: str):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
    conn.commit()
    conn.close()

# ==================== ДНЕВНЫЕ НАСТРОЙКИ ====================
def set_daily_capacities(day: date, capacities: List[float]):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT OR REPLACE INTO daily_settings (day_date, capacities, created_at)
        VALUES (?, ?, ?)
    """, (day.isoformat(), json.dumps(capacities), now_kras().isoformat()))
    conn.commit()
    conn.close()

def get_daily_capacities(day: date) -> List[float]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT capacities FROM daily_settings WHERE day_date = ?", (day.isoformat(),))
    row = cur.fetchone()
    conn.close()
    if row:
        try:
            return json.loads(row["capacities"])
        except Exception:
            pass
    # По умолчанию все три машины
    return [10, 10, 12]

def get_available_capacities(day: date) -> List[float]:
    caps = get_daily_capacities(day)
    return sorted(caps, reverse=True)

# ==================== РЕКОМЕНДАЦИИ (упаковка) ====================
def recommend_combinations(orders_df: pd.DataFrame, capacities: List[float]) -> List[Dict]:
    """
    Жадно + перебор комбинаций 1-3 заявок.
    Поддерживает объединения вида 4+6, 3+3+4 и т.д.
    """
    if orders_df.empty:
        return []
    
    df = orders_df.copy()
    df = df.sort_values(by=["volume_m3", "scheduled_at"], ascending=[False, True])
    remaining = df.to_dict("records")
    suggestions = []
    
    for cap_idx, capacity in enumerate(capacities):
        if not remaining:
            break
        
        best_combo = None
        best_volume = -1
        best_amount = 0
        
        # 1 заявка
        for order in remaining:
            v = order["volume_m3"]
            if v <= capacity and v > best_volume:
                best_combo = [order]
                best_volume = v
                best_amount = order["amount"]
        
        # 2 заявки
        for i, j in itertools.combinations(range(len(remaining)), 2):
            o1, o2 = remaining[i], remaining[j]
            total_v = o1["volume_m3"] + o2["volume_m3"]
            if total_v <= capacity and total_v > best_volume:
                best_combo = [o1, o2]
                best_volume = total_v
                best_amount = o1["amount"] + o2["amount"]
        
        # 3 заявки
        if len(remaining) >= 3:
            for idxs in itertools.combinations(range(len(remaining)), 3):
                combo = [remaining[k] for k in idxs]
                total_v = sum(o["volume_m3"] for o in combo)
                if total_v <= capacity and total_v > best_volume:
                    best_combo = combo
                    best_volume = total_v
                    best_amount = sum(o["amount"] for o in combo)
        
        if best_combo:
            suggestions.append({
                "truck": f"Машина {cap_idx + 1} ({capacity} м³)",
                "capacity": capacity,
                "orders": best_combo,
                "total_volume": best_volume,
                "total_amount": best_amount,
                "free_space": round(capacity - best_volume, 1)
            })
            used_ids = {o["id"] for o in best_combo}
            remaining = [o for o in remaining if o["id"] not in used_ids]
    
    if remaining:
        suggestions.append({
            "truck": "⚠ Не размещены (нужна ещё машина или другой день)",
            "capacity": 0,
            "orders": remaining,
            "total_volume": sum(o["volume_m3"] for o in remaining),
            "total_amount": sum(o["amount"] for o in remaining),
            "free_space": 0
        })
    
    return suggestions

# ==================== ОТЧЁТЫ ====================
def get_day_stats(day: date) -> Dict:
    df = get_orders_for_day(day)
    done = df[df["status"] == "done"] if not df.empty else pd.DataFrame()
    pending = df[df["status"] == "pending"] if not df.empty else pd.DataFrame()
    
    return {
        "total_orders": len(df),
        "done_count": len(done),
        "pending_count": len(pending),
        "total_amount_done": float(done["amount"].sum()) if not done.empty else 0.0,
        "total_volume_done": float(done["volume_m3"].sum()) if not done.empty else 0.0,
        "total_amount_all": float(df["amount"].sum()) if not df.empty else 0.0,
        "total_volume_all": float(df["volume_m3"].sum()) if not df.empty else 0.0,
    }

# ==================== UI ====================
def main():
    st.set_page_config(
        page_title="Откачка септиков — учёт",
        page_icon="🚛",
        layout="wide",
        initial_sidebar_state="expanded"
    )
    
    init_db()
    
    st.title("🚛 Учёт откачки септиков")
    st.caption(f"Красноярское время: **{now_kras().strftime('%d.%m.%Y %H:%M')}**  |  День начинается с 08:00")
    
    page = st.sidebar.radio(
        "Разделы",
        [
            "➕ Новая заявка",
            "📅 План и очередь",
            "👥 База клиентов",
            "💰 Отчёт за день",
            "⚙️ Настройки машин",
            "📋 Все заявки"
        ]
    )
    
    # Боковая информация о машинах
    today_caps = get_daily_capacities(today_kras())
    st.sidebar.markdown("---")
    st.sidebar.markdown("**Машины сегодня:**")
    st.sidebar.write(" + ".join([f"{c} м³" for c in sorted(today_caps, reverse=True)]))
    st.sidebar.caption("Изменить → «Настройки машин»")
    
    # ---------- НОВАЯ ЗАЯВКА + ПОВТОРНЫЕ КЛИЕНТЫ ----------
    if page == "➕ Новая заявка":
        st.header("Добавить заявку на откачку")
        
        known_addresses = get_all_addresses()
        
        st.subheader("Клиент")
        client_mode = st.radio(
            "Тип клиента",
            ["Новый адрес", "Повторный клиент (выбрать из базы)"],
            horizontal=True,
            key="client_mode_radio"
        )
        
        address = ""
        name = ""
        phone = ""
        suggested_volume = 5.0
        suggested_amount = 5000.0
        
        if client_mode == "Повторный клиент (выбрать из базы)":
            if not known_addresses:
                st.warning("В базе пока нет клиентов. Добавьте первую заявку как «Новый адрес».")
            else:
                addr_choice = st.selectbox(
                    "Выберите адрес клиента",
                    options=[""] + known_addresses,
                    format_func=lambda x: x if x else "— выберите —",
                    key="repeat_client_select"
                )
                if addr_choice:
                    selected_client = get_client_by_address(addr_choice)
                    if selected_client:
                        address = selected_client["address"]
                        name = selected_client["name"] or ""
                        phone = selected_client["phone"] or ""
                        
                        st.success(f"Клиент найден: **{name or 'без имени'}** | {phone or 'нет телефона'}")
                        
                        if selected_client["history"]:
                            st.markdown("**Последние заказы этого клиента:**")
                            hist_data = []
                            for h in selected_client["history"]:
                                hist_data.append({
                                    "Дата": parse_dt(h["scheduled_at"]).strftime("%d.%m.%Y"),
                                    "Объём м³": h["volume_m3"],
                                    "Сумма ₽": h["amount"],
                                    "Статус": h["status"]
                                })
                            st.dataframe(pd.DataFrame(hist_data), use_container_width=True, hide_index=True)
                            
                            last = selected_client["history"][0]
                            suggested_volume = float(last["volume_m3"])
                            suggested_amount = float(last["amount"])
                            st.info(
                                f"💡 Предлагаю объём **{suggested_volume} м³** и сумму **{suggested_amount:,.0f} ₽** "
                                f"(из последнего заказа). Можно изменить ниже."
                            )
        else:
            address = st.text_input(
                "Адрес *",
                placeholder="ул. Ленина, 15 / СНство / СНство",
                key="new_address_input"
            )
            if address and len(address.strip()) >= 3:
                matches = [a for a in known_addresses if address.lower() in a.lower()]
                if matches:
                    st.caption("Похожие адреса в базе: " + " · ".join(matches[:5]))
        
        # Форма с остальными полями
        with st.form("new_order_form", clear_on_submit=True):
            col1, col2 = st.columns(2)
            with col1:
                volume = st.number_input(
                    "Объём септика, м³ *",
                    min_value=0.5, max_value=30.0,
                    value=float(suggested_volume), step=0.5,
                    key="form_volume"
                )
                amount = st.number_input(
                    "Сумма, ₽ *",
                    min_value=0.0,
                    value=float(suggested_amount), step=500.0,
                    key="form_amount"
                )
            with col2:
                name_input = st.text_input("Имя клиента", value=name, key="form_name")
                phone_input = st.text_input("Телефон", value=phone, key="form_phone")
                notes = st.text_area("Примечание", height=70, key="form_notes")
            
            st.subheader("Когда нужно приехать")
            c1, c2 = st.columns(2)
            with c1:
                order_date = st.date_input("Дата", value=today_kras(), key="form_date")
            with c2:
                order_time = st.time_input("Время", value=time(DAY_START_HOUR, 0), key="form_time")
            
            submitted = st.form_submit_button("💾 Сохранить заявку", type="primary", use_container_width=True)
            
            if submitted:
                # Адрес берём извне формы (он не внутри form)
                if client_mode == "Повторный клиент (выбрать из базы)":
                    final_address = address
                else:
                    final_address = st.session_state.get("new_address_input", "")
                
                if not final_address or not str(final_address).strip():
                    st.error("Адрес обязателен")
                elif volume <= 0:
                    st.error("Объём должен быть больше 0")
                else:
                    scheduled = datetime.combine(order_date, order_time, tzinfo=TZ)
                    oid = add_order(
                        str(final_address).strip(),
                        volume,
                        amount,
                        scheduled,
                        name_input.strip() or None,
                        phone_input.strip() or None,
                        notes.strip() or None
                    )
                    st.success(f"✅ Заявка #{oid} сохранена! Клиент добавлен/обновлён в базе.")
                    st.balloons()
    
    # ---------- ПЛАН И ОЧЕРЕДЬ ----------
    elif page == "📅 План и очередь":
        st.header("План и очередь заявок")
        
        # Выбор периода
        col1, col2, col3 = st.columns([2, 2, 1])
        with col1:
            view_mode = st.radio(
                "Показать",
                ["Сегодня", "Завтра", "Ближайшие 7 дней", "Выбрать дату"],
                horizontal=True
            )
        
        if view_mode == "Сегодня":
            target_days = [today_kras()]
        elif view_mode == "Завтра":
            target_days = [today_kras() + timedelta(days=1)]
        elif view_mode == "Ближайшие 7 дней":
            target_days = [today_kras() + timedelta(days=i) for i in range(7)]
        else:
            selected = st.date_input("Дата", value=today_kras())
            target_days = [selected]
        
        # Показываем по дням
        for day in target_days:
            is_today = day == today_kras()
            day_label = day.strftime("%d.%m.%Y (%A)")
            if is_today:
                day_label = f"🔥 Сегодня — {day_label}"
            elif day == today_kras() + timedelta(days=1):
                day_label = f"Завтра — {day_label}"
            
            with st.expander(day_label, expanded=is_today or len(target_days) == 1):
                capacities = get_available_capacities(day)
                st.caption(f"Машины: {' + '.join(str(c) for c in capacities)} м³")
                
                all_day = get_orders_for_day(day)
                pending = all_day[all_day["status"] == "pending"] if not all_day.empty else pd.DataFrame()
                
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Всего заявок", len(all_day))
                m2.metric("Ожидают", len(pending))
                m3.metric("Выполнено", len(all_day[all_day["status"] == "done"]) if not all_day.empty else 0)
                stats = get_day_stats(day)
                m4.metric("Заработано", f"{stats['total_amount_done']:,.0f} ₽")
                
                # Рекомендации только если есть pending
                if not pending.empty:
                    st.markdown("#### 💡 Рекомендации по объединению в бочки")
                    suggestions = recommend_combinations(pending, capacities)
                    
                    for sug in suggestions:
                        free = sug["free_space"]
                        title = (
                            f"{sug['truck']} — "
                            f"**{sug['total_volume']:.1f}/{sug['capacity']} м³** "
                            f"(свободно {free} м³) | {sug['total_amount']:,.0f} ₽"
                        )
                        with st.container():
                            st.markdown(f"**{title}**")
                            for o in sug["orders"]:
                                t = parse_dt(o["scheduled_at"]).strftime("%H:%M")
                                name_part = f" ({o.get('client_name')})" if o.get("client_name") else ""
                                st.markdown(
                                    f"- **#{o['id']}** {o['address']} — "
                                    f"**{o['volume_m3']} м³** / {o['amount']:,.0f} ₽ в {t}{name_part}"
                                )
                            st.markdown("---")
                else:
                    st.info("Нет ожидающих заявок на этот день.")
                
                # Список всех заявок дня + быстрые кнопки статуса
                if not all_day.empty:
                    st.markdown("#### Все заявки дня")
                    for _, row in all_day.iterrows():
                        c1, c2, c3, c4, c5 = st.columns([3.5, 1.2, 1, 1, 1])
                        status_icon = {"pending": "⏳", "done": "✅", "cancelled": "❌"}.get(row["status"], "")
                        c1.write(
                            f"{status_icon} **#{row['id']}** {row['address'][:45]} "
                            f"— {row['volume_m3']} м³ / {row['amount']:,.0f} ₽ "
                            f"в {parse_dt(row['scheduled_at']).strftime('%H:%M')}"
                        )
                        if c2.button("✅", key=f"d_{day}_{row['id']}", help="Выполнено"):
                            update_order_status(row["id"], "done")
                            st.rerun()
                        if c3.button("⏳", key=f"p_{day}_{row['id']}", help="В ожидании"):
                            update_order_status(row["id"], "pending")
                            st.rerun()
                        if c4.button("❌", key=f"c_{day}_{row['id']}", help="Отмена"):
                            update_order_status(row["id"], "cancelled")
                            st.rerun()
    
    # ---------- БАЗА КЛИЕНТОВ ----------
    elif page == "👥 База клиентов":
        st.header("База клиентов")
        clients = get_all_clients()
        
        if clients.empty:
            st.info("Клиентов пока нет. Они появятся автоматически при добавлении заявок.")
        else:
            st.metric("Всего клиентов", len(clients))
            
            display = clients[["id", "address", "name", "phone", "orders_count", "total_spent", "total_volume"]].copy()
            display.columns = ["ID", "Адрес", "Имя", "Телефон", "Заказов", "Потрачено ₽", "Объём м³"]
            st.dataframe(display, use_container_width=True, hide_index=True)
            
            st.subheader("История клиента")
            selected_id = st.selectbox(
                "Выберите клиента",
                options=clients["id"].tolist(),
                format_func=lambda x: f"#{x} — {clients.loc[clients['id']==x, 'address'].values[0]}"
            )
            if selected_id:
                conn = get_connection()
                hist = pd.read_sql_query(
                    "SELECT id, volume_m3, amount, scheduled_at, status, notes FROM orders WHERE client_id = ? ORDER BY scheduled_at DESC",
                    conn, params=[selected_id]
                )
                conn.close()
                if not hist.empty:
                    hist["scheduled_at"] = hist["scheduled_at"].apply(lambda x: parse_dt(x).strftime("%d.%m.%Y %H:%M"))
                    hist.columns = ["ID", "м³", "Сумма", "Когда", "Статус", "Примечание"]
                    st.dataframe(hist, use_container_width=True, hide_index=True)
                else:
                    st.write("Нет заказов.")
    
    # ---------- ОТЧЁТ ЗА ДЕНЬ ----------
    elif page == "💰 Отчёт за день":
        st.header("Учёт заработанных денег")
        
        report_date = st.date_input("Дата отчёта", value=today_kras())
        stats = get_day_stats(report_date)
        orders = get_orders_for_day(report_date)
        
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Заявок всего", stats["total_orders"])
        c2.metric("Выполнено", stats["done_count"])
        c3.metric("Заработано (выполнено)", f"{stats['total_amount_done']:,.0f} ₽")
        c4.metric("Объём выполненного", f"{stats['total_volume_done']:.1f} м³")
        
        st.subheader("Детализация")
        if not orders.empty:
            for status, label in [("done", "✅ Выполнено"), ("pending", "⏳ Ожидает"), ("cancelled", "❌ Отменено")]:
                subset = orders[orders["status"] == status]
                if not subset.empty:
                    st.markdown(f"**{label}** — {len(subset)} шт. на {subset['amount'].sum():,.0f} ₽")
                    show = subset[["id", "address", "volume_m3", "amount", "scheduled_at"]].copy()
                    show["scheduled_at"] = show["scheduled_at"].apply(lambda x: parse_dt(x).strftime("%H:%M"))
                    show.columns = ["ID", "Адрес", "м³", "Сумма", "Время"]
                    st.dataframe(show, use_container_width=True, hide_index=True)
        else:
            st.info("Нет заявок за выбранную дату.")
    
    # ---------- НАСТРОЙКИ МАШИН ----------
    elif page == "⚙️ Настройки машин":
        st.header("Настройки машин на день")
        
        st.write(f"Текущая дата (Красноярск): **{today_kras().strftime('%d.%m.%Y')}**")
        
        current_caps = get_daily_capacities(today_kras())
        current_key = None
        for k, v in TRUCK_OPTIONS.items():
            if sorted(v) == sorted(current_caps):
                current_key = k
                break
        
        st.subheader("Какие машины выехали сегодня?")
        
        choice = st.radio(
            "Конфигурация",
            options=list(TRUCK_OPTIONS.keys()),
            index=list(TRUCK_OPTIONS.keys()).index(current_key) if current_key else 2,
            format_func=lambda x: {
                "10+10": "Две машины по 10 м³",
                "10+12": "10 м³ + 12 м³",
                "10+10+12": "Все три: 10 + 10 + 12 м³"
            }[x],
            horizontal=True
        )
        
        st.write(f"Выбрано: **{' + '.join(str(c) for c in TRUCK_OPTIONS[choice])} м³**")
        
        if st.button("💾 Сохранить конфигурацию на сегодня", type="primary"):
            set_daily_capacities(today_kras(), TRUCK_OPTIONS[choice])
            st.success(f"Сохранено: {choice}")
            st.rerun()
        
        st.markdown("---")
        st.write("**Доступный парк:**")
        st.write("- 2 × МАЗ 10 м³")
        st.write("- 1 × 12 м³")
        st.caption("Вы можете выбрать любую комбинацию на каждый день.")
    
    # ---------- ВСЕ ЗАЯВКИ ----------
    elif page == "📋 Все заявки":
        st.header("Все заявки")
        
        col1, col2 = st.columns(2)
        with col1:
            filter_status = st.selectbox("Статус", ["Все", "pending", "done", "cancelled"])
        with col2:
            days_back = st.slider("За последние N дней", 1, 90, 14)
        
        conn = get_connection()
        since = (today_kras() - timedelta(days=days_back)).isoformat()
        query = """
            SELECT o.id, o.address, o.volume_m3, o.amount, o.scheduled_at, o.status, o.notes,
                   c.name as client_name
            FROM orders o
            LEFT JOIN clients c ON o.client_id = c.id
            WHERE date(o.scheduled_at) >= ?
        """
        params = [since]
        if filter_status != "Все":
            query += " AND o.status = ?"
            params.append(filter_status)
        query += " ORDER BY o.scheduled_at DESC"
        
        df = pd.read_sql_query(query, conn, params=params)
        conn.close()
        
        if not df.empty:
            df["scheduled_at"] = df["scheduled_at"].apply(lambda x: parse_dt(x).strftime("%d.%m.%Y %H:%M"))
            st.dataframe(df, use_container_width=True, hide_index=True)
            st.caption(f"Найдено: {len(df)}")
        else:
            st.info("Заявок не найдено.")

if __name__ == "__main__":
    main()
