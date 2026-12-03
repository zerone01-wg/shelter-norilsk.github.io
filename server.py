import os
import json
import time
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import aiohttp
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from dotenv import load_dotenv

load_dotenv()

app = FastAPI()

# Переменные окружения
TB_TERMINAL_ID = os.getenv('TB_TERMINAL_ID')
TB_PASSWORD = os.getenv('TB_PASSWORD')
MAIL_USER = os.getenv('MAIL_USER')
MAIL_PASS = os.getenv('MAIL_PASS')
SITE_URL = os.getenv('SITE_URL', 'http://localhost:8000')

class OrderRequest(BaseModel):
    items: list
    sample_qty: int
    sample_price: int
    email: str

def calculate_discount(cans):
    discount = 0
    if cans >= 2:
        discount += 200  # акция 2 за 5000
        if cans > 2:
            extra = cans - 2
            discount += round(extra * 2600 * 0.15)
    return discount

def get_total(cans, sample_price):
    base = cans * 2600 + sample_price
    return base - calculate_discount(cans)

@app.post("/api/create-order")
async def create_order(req: dict):
    cans = len([i for i in req.items if i.get('name') == 'Протеин SHELTER'])
    
    total_amount = get_total(cans, req.sample_price)
    
    # Формируем запрос к Т-Банку (тестовый режим)
    payload = {
        "amount": total_amount,
        "orderNumber": f"SH-{int(time.time())}",
        "description": f"Заказ протеина: {cans} шт",
        "customerDetails": {"email": req.email}
    }
    
    headers = {
        "Authorization": f"Bearer {TB_TERMINAL_ID}:{TB_PASSWORD}"
    }
    
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"https://secure.tbank.ru/api/v1/payments/init",
            json=payload,
            headers=headers
        ) as resp:
            data = await resp.json()
            
            if resp.status == 200 and data.get("paymentLink"):
                # Отправляем письмо клиенту
                send_email(req.email, data["paymentLink"], total_amount)
                return {"payment_link": data["paymentLink"]}
            else:
                raise HTTPException(status_code=500, detail="Error creating payment")

def send_email(to_email, link, amount):
    msg = MIMEMultipart()
    msg['From'] = MAIL_USER
    msg['To'] = to_email
    msg['Subject'] = f'Оплата заказа SHELTER на {amount} ₽'
    
    body = f"""
    Привет! Твой заказ принят.
    Сумма к оплате: {amount} ₽
    
    Оплатить можно по ссылке:
    {link}
    
    Ссылка действует 2 часа.
    """
    msg.attach(MIMEText(body, 'plain'))
    
    try:
        server = smtplib.SMTP_SSL('smtp.mail.ru', 465)
        server.login(MAIL_USER, MAIL_PASS)
        server.send_message(msg)
        server.quit()
    except Exception as e:
        print(f"Email error: {e}")
