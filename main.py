import os
import time
import ssl
import hashlib
import traceback
import sqlite3
from collections import defaultdict
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
import aiohttp
import resend
import httpx
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(debug=True)

# --- CORS (ЗАЩИЩЕНО) ---
origins = [
    "https://xn--e1aarvi7a.shop",
    "https://шелтер.shop",
    "http://localhost:3000",
    "http://127.0.0.1:5500"
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Переменные окружения ---
TB_TERMINAL_KEY = os.getenv('TB_TERMINAL_KEY')
TB_PASSWORD = os.getenv('TB_PASSWORD')
RESEND_API_KEY = os.getenv('RESEND_API_KEY')
TG_BOT_TOKEN = os.getenv('TG_BOT_TOKEN')
TG_CHAT_ID = os.getenv('TG_CHAT_ID')
ADMIN_SECRET = os.getenv('ADMIN_SECRET', 'shelter_super_secret_2026')

SITE_URL = "https://xn--e1aarvi7a.shop"
resend.api_key = RESEND_API_KEY

# --- Защита от спама (Rate Limit) ---
request_history = defaultdict(list)

def check_rate_limit(ip: str):
    now = time.time()
    request_history[ip] = [t for t in request_history[ip] if now - t < 60]
    if len(request_history[ip]) >= 5:
        raise HTTPException(status_code=429, detail="Слишком много запросов. Попробуйте позже.")
    request_history[ip].append(now)

# --- База данных SQLite ---
conn = sqlite3.connect('shelter.db', check_same_thread=False)
cursor = conn.cursor()
cursor.execute('''
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT UNIQUE,
    name TEXT,
    email TEXT,
    address TEXT,
    amount INTEGER,
    status TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
''')
conn.commit()

# --- Хранилище активных заказов (для вебхука) ---
active_orders = {}
# --- Защита от дублей вебхуков ---
processed_orders = set()

class OrderRequest(BaseModel):
    items: list
    sample_qty: int
    sample_price: int
    email: str
    name: str = "Не указано"
    address: str = "Не указано"

SAMPLE_PRICES = {1: 100, 5: 450, 10: 900}

def calculate_discount(cans):
    discount = 0
    if cans >= 2:
        discount += 200
        if cans > 2:
            extra = cans - 2
            discount += round(extra * 2600 * 0.15)
    return discount

def get_total(cans, sample_qty):
    base = cans * 2600
    sample_total = 0
    if sample_qty in SAMPLE_PRICES:
        sample_total = SAMPLE_PRICES[sample_qty]
    elif sample_qty > 0:
        sample_total = sample_qty * 100
    return base + sample_total - calculate_discount(cans)

def generate_token(params: dict, password: str) -> str:
    token_data = {
        k: v for k, v in params.items()
        if k != "Token" and v is not None and not isinstance(v, (dict, list))
    }
    token_data["Password"] = password
    raw_string = "".join(
        str(token_data[k]).lower() if isinstance(token_data[k], bool) else str(token_data[k])
        for k in sorted(token_data.keys())
    )
    return hashlib.sha256(raw_string.encode('utf-8')).hexdigest()

@app.post("/api/create-order")
async def create_order(request: Request, req: OrderRequest):
    client_ip = request.client.host
    check_rate_limit(client_ip)

    try:
        cans = len([i for i in req.items if i.get('name') == 'Протеин SHELTER'])
        
        if cans == 0 and req.sample_qty == 0:
            raise HTTPException(status_code=400, detail="Корзина пуста.")

        total_rub = get_total(cans, req.sample_qty)
        amount_kopecks = total_rub * 100
        order_id = f"SH-{int(time.time())}"

        payload = {
            "TerminalKey": TB_TERMINAL_KEY,
            "Amount": amount_kopecks,
            "OrderId": order_id,
            "Description": f"Заказ SHELTER",
            "SuccessURL": f"{SITE_URL}/success.html?order_id=${{OrderId}}",
            "FailURL": f"{SITE_URL}/fail.html?order_id=${{OrderId}}",
        }

        payload["Token"] = generate_token(payload, TB_PASSWORD)

        receipt_items = []
        
        if cans > 0:
            can_discount = calculate_discount(cans)
            can_total = (cans * 2600) - can_discount
            can_price_per_item = can_total // cans
            receipt_items.append({
                "Name": "Протеин SHELTER",
                "Price": can_price_per_item * 100,
                "Quantity": cans,
                "Amount": can_total * 100,
                "Tax": "none",
                "PaymentMethod": "full_prepayment",
                "PaymentObject": "commodity"
            })

        if req.sample_qty > 0:
            sample_total_rub = SAMPLE_PRICES.get(req.sample_qty, req.sample_qty * 100)
            sample_amount_kopecks = sample_total_rub * 100
            sample_price_per_item = (sample_total_rub // req.sample_qty) * 100
            receipt_items.append({
                "Name": "Пробники SHELTER",
                "Price": sample_price_per_item, 
                "Quantity": req.sample_qty,
                "Amount": sample_amount_kopecks,
                "Tax": "none",
                "PaymentMethod": "full_payment",
                "PaymentObject": "commodity"
            })

        payload["Receipt"] = {
            "Email": req.email,
            "Taxation": "usn_income",
            "Items": receipt_items
        }

        # Сохраняем в БД и в память
        cursor.execute(
            "INSERT INTO orders (order_id, name, email, address, amount, status) VALUES (?, ?, ?, ?, ?, ?)",
            (order_id, req.name, req.email, req.address, total_rub, "PENDING")
        )
        conn.commit()
        active_orders[order_id] = {"name": req.name, "email": req.email, "address": req.address}

        ssl_context = ssl.create_default_context()
        ssl_context.load_verify_locations(cafile="russian_trusted_root_ca_pem.crt")
        ssl_context.load_verify_locations(cafile="russian_trusted_sub_ca_pem.crt")
        connector = aiohttp.TCPConnector(ssl=ssl_context)
        timeout = aiohttp.ClientTimeout(total=15)

        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            async with session.post("https://securepay.tinkoff.ru/v2/Init", json=payload) as resp:
                data = await resp.json()
                
                if data.get("Success") and data.get("PaymentURL"):
                    payment_url = data["PaymentURL"]
                    await send_email_resend(req.email, payment_url, total_rub)
                    return {"payment_link": payment_url}
                else:
                    print(f"T-Bank error: {data}")
                    raise HTTPException(status_code=400, detail="Ошибка создания платежа.")
                    
    except HTTPException:
        raise
    except Exception as e:
        print(f"CRITICAL ERROR: {e}")
        raise HTTPException(status_code=500, detail="Внутренняя ошибка сервера")

@app.post("/api/tbank-webhook")
async def tbank_webhook(request: Request):
    try:
        data = await request.json()
        
        # --- ПРОВЕРКА ПОДПИСИ ---
        received_token = data.get("Token")
        if received_token:
            check_data = {k: v for k, v in data.items() if k != "Token"}
            expected_token = generate_token(check_data, TB_PASSWORD)
            if received_token != expected_token:
                print("!!! ПОПЫТКА ФЕЙКОВОГО ВЕБХУКА !!!")
                return "OK"
        else:
            print("!!! ВЕБХУК БЕЗ ТОКЕНА !!!")
            return "OK"
            
        status = data.get("Status")
        order_id = data.get("OrderId", "Неизвестно")
        
        # --- ЗАЩИТА ОТ ДУБЛЕЙ ---
        if order_id in processed_orders:
            print(f"!!! ДУБЛЬ ВЕБХУКА ДЛЯ {order_id} — ПРОПУСКАЕМ !!!")
            return "OK"
        
        amount = data.get("Amount", 0) / 100
        
        if status in ["CONFIRMED", "AUTHORIZED"]:
            cursor.execute("UPDATE orders SET status = 'PAID' WHERE order_id = ?", (order_id,))
            conn.commit()
        elif status in ["REJECTED", "CANCELED"]:
            cursor.execute("UPDATE orders SET status = 'FAILED' WHERE order_id = ?", (order_id,))
            conn.commit()

        # Данные покупателя из БД (приоритет) или из памяти
        cursor.execute("SELECT name, email, address FROM orders WHERE order_id = ?", (order_id,))
        row = cursor.fetchone()
        if row:
            name, email, address = row
            customer_info = f"👤 ФИО: {name}\n📧 Email: {email}\n📍 Адрес: {address}"
        else:
            customer = active_orders.get(order_id, {})
            customer_info = f"👤 ФИО: {customer.get('name','—')}\n📧 Email: {customer.get('email','—')}\n📍 Адрес: {customer.get('address','—')}"

        if status in ["CONFIRMED", "AUTHORIZED"]:
            await send_telegram_notification(order_id, amount, "✅ Успешная оплата!", customer_info)
        elif status in ["REJECTED", "CANCELED"]:
            await send_telegram_notification(order_id, amount, f"❌ Ошибка: {status}", customer_info)
        
        # Помечаем заказ как обработанный ТОЛЬКО после успешной отправки
        processed_orders.add(order_id)
            
        return "OK"
    except Exception as e:
        print(f"Webhook error: {e}")
        return "OK"

@app.get("/admin/orders", response_class=HTMLResponse)
async def view_orders(secret: str = ""):
    if secret != ADMIN_SECRET:
        raise HTTPException(status_code=404, detail="Not Found")
        
    cursor.execute("SELECT order_id, name, email, address, amount, status, created_at FROM orders ORDER BY created_at DESC")
    orders = cursor.fetchall()
    
    html = "<html><head><meta charset='utf-8'><title>Заказы</title></head><body style='font-family:sans-serif; padding:20px;'>"
    html += "<h1>Заказы SHELTER</h1><table border='1' style='width:100%; text-align:left; border-collapse: collapse;'>"
    html += "<tr style='background:#eee;'><th>Дата</th><th>Номер</th><th>ФИО</th><th>Email</th><th>Адрес</th><th>Сумма</th><th>Статус</th></tr>"
    
    for o in orders:
        color = "green" if o[5] == "PAID" else ("red" if o[5] == "FAILED" else "orange")
        html += f"<tr><td>{o[6]}</td><td>{o[0]}</td><td>{o[1]}</td><td>{o[2]}</td><td>{o[3]}</td><td>{o[4]} ₽</td><td style='color:{color}; font-weight:bold;'>{o[5]}</td></tr>"
    
    html += "</table></body></html>"
    return html

async def send_email_resend(to_email, link, amount):
    try:
        params: resend.Emails.SendParams = {
            "from": "SHELTER <noreply@xn--e1aarvi7a.shop>",
            "to": [to_email],
            "subject": f'Оплата заказа SHELTER на {amount} ₽',
            "html": f"""
                <p>Привет! Твой заказ принят.</p>
                <p>Сумма к оплате: <b>{amount} ₽</b></p>
                <p>Оплатить можно по ссылке: <a href="{link}">{link}</a></p>
                <p>Ссылка действует 2 часа.</p>
            """
        }
        await resend.Emails.send_async(params)
        print(f"Email sent to {to_email}")
    except Exception as e:
        print(f"Email error: {e}")

async def send_telegram_notification(order_id, amount, status_text, description):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    token = str(TG_BOT_TOKEN).strip()
    chat_id = str(TG_CHAT_ID).strip()
    
    text = f"🔔 *{status_text}*\n\n" \
           f"Заказ: `{order_id}`\n" \
           f"Сумма: *{amount} ₽*\n\n" \
           f"👤 *Детали:*\n{description}"
           
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=5.0) as client:
        await client.post(url, json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown"
        })
