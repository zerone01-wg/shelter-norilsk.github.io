import os
import time
import ssl
from fastapi import Request
import httpx # Для отправки запросов в Telegram
import hashlib
import traceback
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import aiohttp
import resend # <-- НОВЫЙ ИМПОРТ
from dotenv import load_dotenv

load_dotenv()

app = FastAPI(debug=True)
from fastapi.middleware.cors import CORSMiddleware

# Разрешаем твоему сайту обращаться к серверу
origins = [
    "https://xn--e1aarvi7a.shop",      # Твой сайт (Punycode)
    "https://шелтер.shop",             # Твой сайт (кириллица, на всякий случай)
    "http://localhost:3000",          # Для локальной разработки (если нужно)
    "http://127.0.0.1:5500",          # Для локальной разработки (если нужно)
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],              # Разрешаем все методы (GET, POST и т.д.)
    allow_headers=["*"],              # Разрешаем все заголовки
)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    traceback.print_exception(exc)
    return JSONResponse(status_code=500, content={"detail": str(exc)})

# Переменные окружения
TB_TERMINAL_KEY = os.getenv('TB_TERMINAL_KEY')
TB_PASSWORD = os.getenv('TB_PASSWORD')
RESEND_API_KEY = os.getenv('RESEND_API_KEY') # <-- НОВАЯ ПЕРЕМЕННАЯ
SITE_URL = os.getenv('SITE_URL', 'http://localhost:8000')
TG_BOT_TOKEN = os.getenv('TG_BOT_TOKEN')
TG_CHAT_ID = os.getenv('TG_CHAT_ID')
# Инициализация Resend
resend.api_key = RESEND_API_KEY

class OrderRequest(BaseModel):
    items: list
    sample_qty: int
    sample_price: int
    email: str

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
    try:
        cans = len([i for i in req.items if i.get('name') == 'Протеин SHELTER'])
        total_rub = get_total(cans, req.sample_price)
        
        amount_kopecks = total_rub * 100
        order_id = f"SH-{int(time.time())}"

        payload = {
            "TerminalKey": TB_TERMINAL_KEY,
            "Amount": amount_kopecks,
            "OrderId": order_id,
            "Description": f"Заказ SHELTER: {cans} банок",
            "SuccessURL": f"{SITE_URL}/success",
            "FailURL": f"{SITE_URL}/fail",
        }

        payload["Token"] = generate_token(payload, TB_PASSWORD)

        # Чек (оставляем, раз тестовый терминал его принимает)
        payload["Receipt"] = {
            "Email": req.email,
            "Taxation": "usn_income",
            "Items": [{
                "Name": "Протеин SHELTER",
                "Price": 260000,
                "Quantity": cans,
                "Amount": 260000 * cans,
                "Tax": "none"
            }]
        }

        ssl_context = ssl.create_default_context()
        ssl_context.load_verify_locations(cafile="russian_trusted_root_ca_pem.crt")
        ssl_context.load_verify_locations(cafile="russian_trusted_sub_ca_pem.crt")
        connector = aiohttp.TCPConnector(ssl=ssl_context)
        timeout = aiohttp.ClientTimeout(total=15)

        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            async with session.post(
                "https://securepay.tinkoff.ru/v2/Init",
                json=payload
            ) as resp:
                data = await resp.json()
                
                if data.get("Success") and data.get("PaymentURL"):
                    payment_url = data["PaymentURL"]
                    # Вызываем новую асинхронную функцию отправки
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
        # Т-Банк присылает статус CONFIRMED при успешной оплате [citation:3][citation:7]
        if data.get("Status") == "CONFIRMED":
            order_id = data.get("OrderId")
            amount = data.get("Amount", 0) / 100  # Переводим копейки в рубли
            # Email Т-Банк в вебхуке не присылает, но мы можем найти его по OrderId в базе (если бы она была)
            # Пока просто отправим то, что есть
            await send_telegram_notification(order_id, amount, "см. заказ")
            
        # Важно: Т-Банк ждёт ответ "OK" [citation:8][citation:11]
        return "OK"
    except Exception as e:
        print(f"Webhook error: {e}")
        return "OK"

# НОВАЯ ФУНКЦИЯ ОТПРАВКИ ЧЕРЕЗ RESEND
async def send_email_resend(to_email, link, amount):
    try:
        params: resend.Emails.SendParams = {
            "from": "SHELTER <noreply@xn--e1aarvi7a.shop>", # На бесплатном тарифе отправитель должен быть таким
            "to": [to_email],
            "subject": f'Оплата заказа SHELTER на {amount} ₽',
            "html": f"""
                <p>Привет! Твой заказ принят.</p>
                <p>Сумма к оплате: <b>{amount} ₽</b></p>
                <p>Оплатить можно по ссылке: <a href="{link}">{link}</a></p>
                <p>Ссылка действует 2 часа.</p>
            """
        }
        email = await resend.Emails.send_async(params)
        print(f"Resend email sent: {email}")
    except Exception as e:
        print(f"Resend email error: {e}")
async def send_telegram_notification(order_id, amount, email):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("Telegram credentials not set")
        return
    text = f"🎉 *Оплачен заказ!*\n\nЗаказ: `{order_id}`\nСумма: *{amount} ₽*\nEmail: {email}"
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient() as client:
        await client.post(url, json={
            "chat_id": TG_CHAT_ID,
            "text": text,
            "parse_mode": "Markdown"
        })
