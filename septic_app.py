#!/usr/bin/env python3
"""
Учёт откачки септиков — Streamlit + Google Sheets.
День начинается в 08:00 по Красноярскому времени (Asia/Krasnoyarsk).

Для работы нужны секреты Streamlit (см. README).
"""

import streamlit as st
import pandas as pd
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
import itertools
import json
from typing import List, Dict, Optional
import gspread
from google.oauth2.service_account import Credentials

# ==================== КОНФИГУРАЦИЯ ====================
TZ = ZoneInfo("Asia/Krasnoyarsk")
DAY_START_HOUR = 8

TRUCK_OPTIONS = {
    "10+10": [10, 10],
    "10+12": [10, 12],
    "10+10+12": [10, 10, 12],
}

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

@st.cache_resource
def get_gspread_client():
    try:
        creds_dict = dict(st.secrets["gcp_service_account"])
        credentials = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
        return gspread.authorize(credentials)
    except Exception as e:
        st.error(
            "Не удалось подключиться к Google Sheets.\n\n"
            "Проверьте Secrets: секции [gcp_service_account] и [gsheets].\n\n"
            f"Ошибка: {e}"
        )
        st.stop()

@st.cache_resource
def get_spreadsheet():
    client = get_gspread_client()
    spreadsheet_id = st.secrets["gsheets"]["spreadsheet_id"]
    return client.open_by_key(spreadsheet_id)

def get_or_create_worksheet(spreadsheet, title: str, headers: List[str]):
    try:
        ws = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=title, rows=1000, cols=len(headers) + 2)
        ws.append_row(headers)
    return ws

@st.cache_resource
def init_sheets():
    ss = get_spreadsheet()
    get_or_create_worksheet(ss, "clients", ["id", "address", "name", "phone", "notes", "created_at"])
    get_or_create_worksheet(ss, "orders", ["id", "client_id", "address", "volume_m3", "amount", "scheduled_at", "status", "notes", "created_at"])
    get_or_create_worksheet(ss, "daily_settings", ["day_date", "capacities", "created_at"])
    return ss

@st.cache_data(ttl=10)
def get_sheet_records(worksheet_title: str):
    """Короткий кэш чтения, чтобы не превышать лимит Google Sheets API."""
    return init_sheets().worksheet(worksheet_title).get_all_records()

def clear_sheet_cache():
    """Сбрасываем кэш после любой записи, чтобы сразу видеть новые данные."""
    get_sheet_records.clear()

def now_kras():
    return datetime.now(TZ)

def today_kras() -> date:
    return now_kras().date()

def parse_dt(s: str) -> datetime:
    if not s:
        return now_kras()
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)

def next_id(ws) -> int:
    records = get_sheet_records(ws.title)
    if not records:
        return 1
    ids = [int(r.get("id", 0) or 0) for r in records]
    return max(ids) + 1 if ids else 1

# ==================== КЛИЕНТЫ ====================
def get_all_clients_df() -> pd.DataFrame:
    ss = init_sheets()
    ws = ss.worksheet("clients")
    records = get_sheet_records("clients")
    if not records:
        return pd.DataFrame(columns=["id", "address", "name", "phone", "notes", "created_at", "orders_count", "total_spent", "total_volume"])
    
    clients = pd.DataFrame(records)
    orders_ws = ss.worksheet("orders")
    orders = pd.DataFrame(get_sheet_records("orders"))
    
    if orders.empty:
        clients["orders_count"] = 0
        clients["total_spent"] = 0.0
        clients["total_volume"] = 0.0
    else:
        done = orders[orders["status"] == "done"]
        if not done.empty:
            stats = done.groupby("client_id").agg(orders_count=("id", "count"), total_spent=("amount", "sum"), total_volume=("volume_m3", "sum")).reset_index()
            clients = clients.merge(stats, left_on="id", right_on="client_id", how="left")
            clients = clients.drop(columns=["client_id"], errors="ignore")
        clients["orders_count"] = clients.get("orders_count", 0).fillna(0).astype(int)
        clients["total_spent"] = clients.get("total_spent", 0).fillna(0.0)
        clients["total_volume"] = clients.get("total_volume", 0).fillna(0.0)
    
    return clients.sort_values(["total_spent", "orders_count"], ascending=False)

def get_client_by_address(address: str) -> Optional[Dict]:
    if not address or not address.strip():
        return None
    ss = init_sheets()
    ws = ss.worksheet("clients")
    for r in get_sheet_records("clients"):
        if str(r.get("address", "")).strip() == address.strip():
            orders = [o for o in get_sheet_records("orders") if o.get("client_id") == r["id"]]
            orders = sorted(orders, key=lambda x: x.get("scheduled_at", ""), reverse=True)[:5]
            return {"id": r["id"], "address": r["address"], "name": r.get("name"), "phone": r.get("phone"), "notes": r.get("notes"), "history": orders}
    return None

def get_all_addresses() -> List[str]:
    ss = init_sheets()
    return sorted([str(r["address"]) for r in get_sheet_records("clients") if r.get("address")])

def get_or_create_client(address: str, name: str = None, phone: str = None) -> int:
    ss = init_sheets()
    ws = ss.worksheet("clients")
    records = get_sheet_records("clients")
    for i, r in enumerate(records):
        if str(r.get("address", "")).strip() == address.strip():
            row_num = i + 2
            if name:
                ws.update_cell(row_num, 3, name)
                clear_sheet_cache()
            if phone:
                ws.update_cell(row_num, 4, phone)
                clear_sheet_cache()
            return int(r["id"])
    new_id = next_id(ws)
    ws.append_row([new_id, address.strip(), name or "", phone or "", "", now_kras().isoformat()])
    clear_sheet_cache()
    return new_id

# ==================== ЗАКАЗЫ ====================
def add_order(address: str, volume: float, amount: float, scheduled_at: datetime, name: str = None, phone: str = None, notes: str = None) -> int:
    client_id = get_or_create_client(address, name, phone)
    ss = init_sheets()
    ws = ss.worksheet("orders")
    new_id = next_id(ws)
    ws.append_row([new_id, client_id, address.strip(), float(volume), float(amount), scheduled_at.isoformat(), "pending", notes or "", now_kras().isoformat()])
    clear_sheet_cache()
    return new_id

def get_orders_for_day(day: date, status: Optional[str] = None) -> pd.DataFrame:
    ss = init_sheets()
    records = get_sheet_records("orders")
    if not records:
        return pd.DataFrame()
    df = pd.DataFrame(records)
    df["scheduled_at"] = df["scheduled_at"].astype(str)
    def in_day(s):
        try:
            return parse_dt(s).date() == day
        except Exception:
            return False
    df = df[df["scheduled_at"].apply(in_day)]
    if status:
        df = df[df["status"] == status]
    clients = {int(c["id"]): c for c in get_sheet_records("clients")}
    df["client_name"] = df["client_id"].apply(lambda x: clients.get(int(x), {}).get("name", ""))
    df["client_phone"] = df["client_id"].apply(lambda x: clients.get(int(x), {}).get("phone", ""))
    return df.sort_values("scheduled_at")

def update_order_status(order_id: int, status: str):
    ss = init_sheets()
    ws = ss.worksheet("orders")
    for i, r in enumerate(get_sheet_records("orders")):
        if int(r.get("id", 0)) == int(order_id):
            ws.update_cell(i + 2, 7, status)
            clear_sheet_cache()
            break

# ==================== ДНЕВНЫЕ НАСТРОЙКИ ====================
def set_daily_capacities(day: date, capacities: List[float]):
    ss = init_sheets()
    ws = ss.worksheet("daily_settings")
    day_str = day.isoformat()
    for i, r in enumerate(get_sheet_records("daily_settings")):
        if r.get("day_date") == day_str:
            ws.update_cell(i + 2, 2, json.dumps(capacities))
            ws.update_cell(i + 2, 3, now_kras().isoformat())
            clear_sheet_cache()
            return
    ws.append_row([day_str, json.dumps(capacities), now_kras().isoformat()])
    clear_sheet_cache()

def get_daily_capacities(day: date) -> List[float]:
    ss = init_sheets()
    for r in get_sheet_records("daily_settings"):
        if r.get("day_date") == day.isoformat():
            try:
                return json.loads(r["capacities"])
            except Exception:
                pass
    return [10, 10, 12]

def get_available_capacities(day: date) -> List[float]:
    return sorted(get_daily_capacities(day), reverse=True)

# ==================== РЕКОМЕНДАЦИИ ====================
def recommend_combinations(orders_df: pd.DataFrame, capacities: List[float]) -> List[Dict]:
    if orders_df.empty:
        return []
    df = orders_df.copy().sort_values(by=["volume_m3", "scheduled_at"], ascending=[False, True])
    remaining = df.to_dict("records")
    suggestions = []
    for cap_idx, capacity in enumerate(capacities):
        if not remaining:
            break
        best_combo = None
        best_volume = -1
        best_amount = 0
        for order in remaining:
            v = float(order["volume_m3"])
            if v <= capacity and v > best_volume:
                best_combo = [order]
                best_volume = v
                best_amount = float(order["amount"])
        for i, j in itertools.combinations(range(len(remaining)), 2):
            o1, o2 = remaining[i], remaining[j]
            total_v = float(o1["volume_m3"]) + float(o2["volume_m3"])
            if total_v <= capacity and total_v > best_volume:
                best_combo = [o1, o2]
                best_volume = total_v
                best_amount = float(o1["amount"]) + float(o2["amount"])
        if len(remaining) >= 3:
            for idxs in itertools.combinations(range(len(remaining)), 3):
                combo = [remaining[k] for k in idxs]
                total_v = sum(float(o["volume_m3"]) for o in combo)
                if total_v <= capacity and total_v > best_volume:
                    best_combo = combo
                    best_volume = total_v
                    best_amount = sum(float(o["amount"]) for o in combo)
        if best_combo:
            suggestions.append({"truck": f"Машина {cap_idx + 1} ({capacity} м³)", "capacity": capacity, "orders": best_combo, "total_volume": best_volume, "total_amount": best_amount, "free_space": round(capacity - best_volume, 1)})
            used_ids = {o["id"] for o in best_combo}
            remaining = [o for o in remaining if o["id"] not in used_ids]
    if remaining:
        suggestions.append({"truck": "⚠ Не размещены", "capacity": 0, "orders": remaining, "total_volume": sum(float(o["volume_m3"]) for o in remaining), "total_amount": sum(float(o["amount"]) for o in remaining), "free_space": 0})
    return suggestions

def get_day_stats(day: date) -> Dict:
    df = get_orders_for_day(day)
    if df.empty:
        return {"total_orders": 0, "done_count": 0, "pending_count": 0, "total_amount_done": 0.0, "total_volume_done": 0.0, "total_amount_all": 0.0, "total_volume_all": 0.0}
    done = df[df["status"] == "done"]
    return {"total_orders": len(df), "done_count": len(done), "pending_count": len(df[df["status"] == "pending"]), "total_amount_done": float(done["amount"].sum()) if not done.empty else 0.0, "total_volume_done": float(done["volume_m3"].sum()) if not done.empty else 0.0, "total_amount_all": float(df["amount"].sum()), "total_volume_all": float(df["volume_m3"].sum())}

# ==================== UI ====================
def main():
    st.set_page_config(page_title="Откачка септиков — учёт", page_icon="🚛", layout="wide", initial_sidebar_state="expanded")
    
    if "gcp_service_account" not in st.secrets or "gsheets" not in st.secrets:
        st.error("""### Нужно настроить Google Sheets

1. Создайте пустую Google-таблицу
2. Создайте Service Account в Google Cloud Console → скачайте JSON-ключ
3. Поделитесь таблицей с email сервисного аккаунта (права **Редактор**)
4. В Streamlit Cloud → ⚙ Settings → Secrets вставьте:

```toml
[gcp_service_account]
type = "service_account"
project_id = "..."
private_key_id = "..."
private_key = "-----BEGIN PRIVATE KEY-----\\n...\\n-----END PRIVATE KEY-----\\n"
client_email = "...@....iam.gserviceaccount.com"
client_id = "..."
auth_uri = "https://accounts.google.com/o/oauth2/auth"
token_uri = "https://oauth2.googleapis.com/token"
auth_provider_x509_cert_url = "https://www.googleapis.com/oauth2/v1/certs"
client_x509_cert_url = "..."

[gsheets]
spreadsheet_id = "ID_ВАШЕЙ_ТАБЛИЦЫ"
```

ID таблицы — строка в URL между `/d/` и `/edit`.
""")
        st.stop()
    
    init_sheets()
    
    st.title("🚛 Учёт откачки септиков")
    st.caption(f"Красноярское время: **{now_kras().strftime('%d.%m.%Y %H:%M')}**  |  День с 08:00  |  База: Google Sheets")
    
    page = st.sidebar.radio("Разделы", ["➕ Новая заявка", "📅 План и очередь", "👥 База клиентов", "💰 Отчёт за день", "⚙️ Настройки машин", "📋 Все заявки"])
    
    today_caps = get_daily_capacities(today_kras())
    st.sidebar.markdown("---")
    st.sidebar.markdown("**Машины сегодня:**")
    st.sidebar.write(" + ".join([f"{c} м³" for c in sorted(today_caps, reverse=True)]))
    
    if page == "➕ Новая заявка":
        st.header("Добавить заявку на откачку")
        known_addresses = get_all_addresses()
        st.subheader("Клиент")
        client_mode = st.radio("Тип клиента", ["Новый адрес", "Повторный клиент (выбрать из базы)"], horizontal=True, key="client_mode_radio")
        address = ""
        name = ""
        phone = ""
        suggested_volume = 5.0
        suggested_amount = 5000.0
        
        if client_mode == "Повторный клиент (выбрать из базы)":
            if not known_addresses:
                st.warning("В базе пока нет клиентов.")
            else:
                addr_choice = st.selectbox("Выберите адрес клиента", options=[""] + known_addresses, format_func=lambda x: x if x else "— выберите —", key="repeat_client_select")
                if addr_choice:
                    selected_client = get_client_by_address(addr_choice)
                    if selected_client:
                        address = selected_client["address"]
                        name = selected_client["name"] or ""
                        phone = selected_client["phone"] or ""
                        st.success(f"Клиент найден: **{name or 'без имени'}** | {phone or 'нет телефона'}")
                        if selected_client["history"]:
                            st.markdown("**Последние заказы:**")
                            hist_data = [{"Дата": parse_dt(h["scheduled_at"]).strftime("%d.%m.%Y"), "Объём м³": h["volume_m3"], "Сумма ₽": h["amount"], "Статус": h["status"]} for h in selected_client["history"]]
                            st.dataframe(pd.DataFrame(hist_data), use_container_width=True, hide_index=True)
                            last = selected_client["history"][0]
                            suggested_volume = float(last["volume_m3"])
                            suggested_amount = float(last["amount"])
                            st.info(f"💡 Предлагаю **{suggested_volume} м³** и **{suggested_amount:,.0f} ₽")
        else:
            address = st.text_input("Адрес *", placeholder="ул. Ленина, 15", key="new_address_input")
            if address and len(address.strip()) >= 3:
                matches = [a for a in known_addresses if address.lower() in a.lower()]
                if matches:
                    st.caption("Похожие: " + " · ".join(matches[:5]))
        
        with st.form("new_order_form", clear_on_submit=True):
            col1, col2 = st.columns(2)
            with col1:
                volume = st.number_input("Объём септика, м³ *", min_value=0.5, max_value=30.0, value=float(suggested_volume), step=0.5)
                amount = st.number_input("Сумма, ₽ *", min_value=0.0, value=float(suggested_amount), step=500.0)
            with col2:
                name_input = st.text_input("Имя клиента", value=name)
                phone_input = st.text_input("Телефон", value=phone)
                notes = st.text_area("Примечание", height=70)
            c1, c2 = st.columns(2)
            with c1:
                order_date = st.date_input("Дата", value=today_kras())
            with c2:
                order_time = st.time_input("Время", value=time(DAY_START_HOUR, 0))
            if st.form_submit_button("💾 Сохранить заявку", type="primary", use_container_width=True):
                final_address = address if client_mode.startswith("Повторный") else st.session_state.get("new_address_input", "")
                if not final_address or not str(final_address).strip():
                    st.error("Адрес обязателен")
                else:
                    scheduled = datetime.combine(order_date, order_time, tzinfo=TZ)
                    oid = add_order(str(final_address).strip(), volume, amount, scheduled, name_input.strip() or None, phone_input.strip() or None, notes.strip() or None)
                    st.success(f"✅ Заявка #{oid} сохранена!")
                    st.balloons()
    
    elif page == "📅 План и очередь":
        st.header("План и очередь заявок")
        view_mode = st.radio("Показать", ["Сегодня", "Завтра", "Ближайшие 7 дней", "Выбрать дату"], horizontal=True)
        if view_mode == "Сегодня":
            target_days = [today_kras()]
        elif view_mode == "Завтра":
            target_days = [today_kras() + timedelta(days=1)]
        elif view_mode == "Ближайшие 7 дней":
            target_days = [today_kras() + timedelta(days=i) for i in range(7)]
        else:
            target_days = [st.date_input("Дата", value=today_kras())]
        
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
                m1.metric("Всего", len(all_day))
                m2.metric("Ожидают", len(pending))
                m3.metric("Выполнено", len(all_day[all_day["status"] == "done"]) if not all_day.empty else 0)
                stats = get_day_stats(day)
                m4.metric("Заработано", f"{stats['total_amount_done']:,.0f} ₽")
                if not pending.empty:
                    st.markdown("#### 💡 Рекомендации по объединению")
                    for sug in recommend_combinations(pending, capacities):
                        st.markdown(f"**{sug['truck']} — {sug['total_volume']:.1f}/{sug['capacity']} м³ (свободно {sug['free_space']} м³) | {sug['total_amount']:,.0f} ₽**")
                        for o in sug["orders"]:
                            t = parse_dt(o["scheduled_at"]).strftime("%H:%M")
                            st.markdown(f"- **#{o['id']}** {o['address']} — **{o['volume_m3']} м³** / {o['amount']:,.0f} ₽ в {t}")
                        st.markdown("---")
                else:
                    st.info("Нет ожидающих заявок.")
                if not all_day.empty:
                    st.markdown("#### Все заявки дня")
                    for _, row in all_day.iterrows():
                        c1, c2, c3, c4 = st.columns([4, 1, 1, 1])
                        icon = {"pending": "⏳", "done": "✅", "cancelled": "❌"}.get(row["status"], "")
                        c1.write(f"{icon} **#{row['id']}** {str(row['address'])[:40]} — {row['volume_m3']} м³ / {row['amount']:,.0f} ₽ в {parse_dt(row['scheduled_at']).strftime('%H:%M')}")
                        if c2.button("✅", key=f"d_{day}_{row['id']}"):
                            update_order_status(row["id"], "done")
                            st.rerun()
                        if c3.button("⏳", key=f"p_{day}_{row['id']}"):
                            update_order_status(row["id"], "pending")
                            st.rerun()
                        if c4.button("❌", key=f"c_{day}_{row['id']}"):
                            update_order_status(row["id"], "cancelled")
                            st.rerun()
    
    elif page == "👥 База клиентов":
        st.header("База клиентов")
        clients = get_all_clients_df()
        if clients.empty:
            st.info("Клиентов пока нет.")
        else:
            st.metric("Всего клиентов", len(clients))
            display = clients[["id", "address", "name", "phone", "orders_count", "total_spent", "total_volume"]].copy()
            display.columns = ["ID", "Адрес", "Имя", "Телефон", "Заказов", "Потрачено ₽", "Объём м³"]
            st.dataframe(display, use_container_width=True, hide_index=True)
    
    elif page == "💰 Отчёт за день":
        st.header("Учёт заработанных денег")
        report_date = st.date_input("Дата отчёта", value=today_kras())
        stats = get_day_stats(report_date)
        orders = get_orders_for_day(report_date)
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Заявок", stats["total_orders"])
        c2.metric("Выполнено", stats["done_count"])
        c3.metric("Заработано", f"{stats['total_amount_done']:,.0f} ₽")
        c4.metric("Объём", f"{stats['total_volume_done']:.1f} м³")
        if not orders.empty:
            for status, label in [("done", "✅ Выполнено"), ("pending", "⏳ Ожидает"), ("cancelled", "❌ Отменено")]:
                subset = orders[orders["status"] == status]
                if not subset.empty:
                    st.markdown(f"**{label}** — {len(subset)} шт. на {subset['amount'].sum():,.0f} ₽")
                    show = subset[["id", "address", "volume_m3", "amount", "scheduled_at"]].copy()
                    show["scheduled_at"] = show["scheduled_at"].apply(lambda x: parse_dt(x).strftime("%H:%M"))
                    show.columns = ["ID", "Адрес", "м³", "Сумма", "Время"]
                    st.dataframe(show, use_container_width=True, hide_index=True)
    
    elif page == "⚙️ Настройки машин":
        st.header("Настройки машин на день")
        current_caps = get_daily_capacities(today_kras())
        current_key = next((k for k, v in TRUCK_OPTIONS.items() if sorted(v) == sorted(current_caps)), "10+10+12")
        choice = st.radio("Конфигурация", list(TRUCK_OPTIONS.keys()), index=list(TRUCK_OPTIONS.keys()).index(current_key),
                          format_func=lambda x: {"10+10": "Две по 10 м³", "10+12": "10 + 12 м³", "10+10+12": "Все три: 10+10+12"}[x], horizontal=True)
        st.write(f"Выбрано: **{' + '.join(str(c) for c in TRUCK_OPTIONS[choice])} м³**")
        if st.button("💾 Сохранить", type="primary"):
            set_daily_capacities(today_kras(), TRUCK_OPTIONS[choice])
            st.success("Сохранено")
            st.rerun()
    
    elif page == "📋 Все заявки":
        st.header("Все заявки")
        filter_status = st.selectbox("Статус", ["Все", "pending", "done", "cancelled"])
        days_back = st.slider("За последние N дней", 1, 90, 14)
        ss = init_sheets()
        orders = get_sheet_records("orders")
        if not orders:
            st.info("Заявок нет")
        else:
            df = pd.DataFrame(orders)
            since = today_kras() - timedelta(days=days_back)
            df = df[df["scheduled_at"].apply(lambda s: parse_dt(s).date() >= since)]
            if filter_status != "Все":
                df = df[df["status"] == filter_status]
            if not df.empty:
                df["scheduled_at"] = df["scheduled_at"].apply(lambda x: parse_dt(x).strftime("%d.%m.%Y %H:%M"))
                st.dataframe(df, use_container_width=True, hide_index=True)
            else:
                st.info("Нет заявок")

if __name__ == "__main__":
    main()
