import os
import time
import ssl
import hashlib
import traceback
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import aiohttp
import resend
import httpx
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(debug=True)

# --- CORS (чтобы сайт мог отправлять запросы) ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # Для теста разрешаем всем, потом можно сузить до своего домена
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

# Твои реальные ссылки на сайт (Punycode)
SITE_URL = "https://xn--e1aarvi7a.shop"

resend.api_key = RESEND_API_KEY

class OrderRequest(BaseModel):
    items: list
    sample_qty: int
    sample_price: int
    email: str
    name: str = "Не указано"
    address: str = "Не указано"

def calculate_discount(cans):
    discount = 0
    if cans >= 2:
        discount += 200
        if cans > 2:
            extra = cans - 2
            discount += round(extra * 2600 * 0.15)
    return discount

def get_total(cans, sample_price):
    base = cans * 2600 + sample_price
    return base - calculate_discount(cans)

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
async def create_order(req: OrderRequest):
    @app.post("/api/create-order")
async def create_order(req: OrderRequest):
    try:
        # 1. Считаем банки и пробники
        cans = len([i for i in req.items if i.get('name') == 'Протеин SHELTER'])
        
        # Если корзина вообще пуста, не даем создать платеж
        if cans == 0 and req.sample_qty == 0:
            raise HTTPException(status_code=400, detail="Корзина пуста. Добавьте товар.")

        # 2. Считаем итоговую сумму (с учетом скидок)
        total_rub = get_total(cans, req.sample_price)
        amount_kopecks = total_rub * 100
        order_id = f"SH-{int(time.time())}"

        # 3. Формируем базовый payload
        payload = {
            "TerminalKey": TB_TERMINAL_KEY,
            "Amount": amount_kopecks,
            "OrderId": order_id,
            "Description": f"Заказ SHELTER",
            "SuccessURL": f"{SITE_URL}/?order_id=${{OrderId}}",
            "FailURL": f"{SITE_URL}/?fail=${{OrderId}}",
        }

        payload["Token"] = generate_token(payload, TB_PASSWORD)

        # 4. Формируем чек (Receipt) ПРАВИЛЬНО
        receipt_items = []
        
        # --- БАНКИ ---
        if cans > 0:
            # Считаем сумму для банок с учетом скидки (чтобы Price * Quantity = Amount)
            # Если 2 банки за 5000, то Price = 2500, Quantity = 2, Amount = 5000
            # Если 3 банки, то скидка 15% и т.д.
            can_discount = calculate_discount(cans)
            can_total = (cans * 2600) - can_discount # Общая сумма за банки в рублях
            can_price_per_item = can_total // cans   # Цена за 1 шт с учетом скидки
            can_amount_kopecks = can_total * 100

            receipt_items.append({
                "Name": "Протеин SHELTER",
                "Price": can_price_per_item * 100, # Цена в копейках
                "Quantity": cans,
                "Amount": can_amount_kopecks,      # Сумма в копейках
                "Tax": "none",
                "PaymentMethod": "full_prepayment",
                "PaymentObject": "commodity"
            })

        # --- ПРОБНИКИ ---
        if req.sample_qty > 0:
            # req.sample_price - это общая сумма за пробники в рублях
            sample_amount_kopecks = req.sample_price * 100
            sample_price_per_item = (req.sample_price // req.sample_qty) * 100

            receipt_items.append({
                "Name": "Пробники SHELTER",
                "Price": sample_price_per_item, 
                "Quantity": req.sample_qty,
                "Amount": sample_amount_kopecks,
                "Tax": "none",
                "PaymentMethod": "full_prepayment",
                "PaymentObject": "commodity"
            })

        # Добавляем чек в payload
        payload["Receipt"] = {
            "Email": req.email,
            "Taxation": "usn_income",
            "Items": receipt_items
        }

        # 5. Отправляем запрос в Т-Банк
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
                    error_msg = data.get("Message", "Unknown error")
                    print(f"T-Bank error: {data}")
                    raise HTTPException(status_code=400, detail=f"T-Bank error: {error_msg}")
                    
    except Exception as e:
        print(f"CRITICAL ERROR: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/tbank-webhook")
async def tbank_webhook(request: Request):
    try:
        data = await request.json()
        print(f"!!! ВЕБХУК: {data}")
        
        status = data.get("Status")
        if status in ["CONFIRMED", "AUTHORIZED"]:
            order_id = data.get("OrderId", "Неизвестно")
            amount = data.get("Amount", 0) / 100
            await send_telegram_notification(order_id, amount, "✅ Успешная оплата!")
        elif status in ["REJECTED", "CANCELED"]:
            order_id = data.get("OrderId", "Неизвестно")
            amount = data.get("Amount", 0) / 100
            await send_telegram_notification(order_id, amount, f"❌ Ошибка: {status}")
            
        return "OK"
    except Exception as e:
        print(f"Webhook error: {e}")
        return "OK"

async def send_email_resend(to_email, link, amount):
    try:
        params: resend.Emails.SendParams = {
            "from": "SHELTER <noreply@xn--e1aarvi7a.shop>", # Твой домен в Punycode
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

async def send_telegram_notification(order_id, amount, status_text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    text = f"🔔 *{status_text}*\n\nЗаказ: `{order_id}`\nСумма: *{amount} ₽*"
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient() as client:
        await client.post(url, json={
            "chat_id": TG_CHAT_ID,
            "text": text,
            "parse_mode": "Markdown"
        })
