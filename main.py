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

# --- CORS ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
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

SITE_URL = "https://xn--e1aarvi7a.shop"

resend.api_key = RESEND_API_KEY

class OrderRequest(BaseModel):
    items: list
    sample_qty: int
    sample_price: int # Оставляем для совместимости, но сервер его игнорирует
    email: str
    name: str = "Не указано"
    address: str = "Не указано"

# Защита от подмены цены: жестко задаем стоимость пробников на сервере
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
    
    # Сервер сам считает стоимость пробников, не доверяя фронтенду
    sample_total = 0
    if sample_qty in SAMPLE_PRICES:
        sample_total = SAMPLE_PRICES[sample_qty]
    elif sample_qty > 0:
        sample_total = sample_qty * 100 # Если количество странное, считаем по 100 руб
        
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
async def create_order(req: OrderRequest):
    try:
        cans = len([i for i in req.items if i.get('name') == 'Протеин SHELTER'])
        
        if cans == 0 and req.sample_qty == 0:
            raise HTTPException(status_code=400, detail="Корзина пуста. Добавьте товар.")

        # Пересчитываем сумму на сервере (защита от взлома)
        total_rub = get_total(cans, req.sample_qty)
        amount_kopecks = total_rub * 100
        order_id = f"SH-{int(time.time())}"

        payload = {
            "TerminalKey": TB_TERMINAL_KEY,
            "Amount": amount_kopecks,
            "OrderId": order_id,
            "Description": f"Заказ SHELTER. ФИО: {req.name}, Email: {req.email}",
            "SuccessURL": f"{SITE_URL}/?order_id=${{OrderId}}",
            "FailURL": f"{SITE_URL}/?fail=${{OrderId}}",
        }

        payload["Token"] = generate_token(payload, TB_PASSWORD)

        receipt_items = []
        
        # --- БАНКИ ---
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

        # --- ПРОБНИКИ ---
        if req.sample_qty > 0:
            # Берем цену из нашего защищенного словаря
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
        order_id = data.get("OrderId", "Неизвестно")
        amount = data.get("Amount", 0) / 100
        description = data.get("Description", "Данные не переданы") 

        if status in ["CONFIRMED", "AUTHORIZED"]:
            await send_telegram_notification(order_id, amount, "✅ Успешная оплата!", description)
        elif status in ["REJECTED", "CANCELED"]:
            await send_telegram_notification(order_id, amount, f"❌ Ошибка: {status}", description)
            
        return "OK"
    except Exception as e:
        print(f"Webhook error: {e}")
        return "OK"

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
    async with httpx.AsyncClient() as client:
        await client.post(url, json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown"
        })
