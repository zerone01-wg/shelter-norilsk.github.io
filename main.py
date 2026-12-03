import os
import hashlib
import time
import ssl
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import aiohttp
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from dotenv import load_dotenv

load_dotenv()
app = FastAPI(debug=True)

# Переменные окружения (проверь названия!)
TB_TERMINAL_KEY = os.getenv('TB_TERMINAL_KEY')  # Ключ терминала (не ID!)
TB_PASSWORD = os.getenv('TB_PASSWORD')          # Пароль терминала
MAIL_USER = os.getenv('MAIL_USER')
MAIL_PASS = os.getenv('MAIL_PASS')              # Пароль для внешних приложений!
SITE_URL = os.getenv('SITE_URL', 'http://localhost:8000')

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
    """
    Генерирует Token для API Т-Банка.
    Правила:
    1. Берём только корневые параметры (без вложенных объектов).
    2. Добавляем Password.
    3. Сортируем по ключу.
    4. Конкатенируем значения.
    5. SHA-256.
    """
    # Фильтруем: исключаем сам Token и любые словари/списки (Receipt, DATA)
    token_data = {
        k: v for k, v in params.items()
        if k != "Token" and v is not None and not isinstance(v, (dict, list))
    }
    # Добавляем пароль
    token_data["Password"] = password
    
    # Сортируем по ключу и склеиваем значения
    # Важно: для булевых значений используем "true"/"false", для остальных str()
    raw_string = "".join(
        str(token_data[k]).lower() if isinstance(token_data[k], bool) else str(token_data[k])
        for k in sorted(token_data.keys())
    )
    
    return hashlib.sha256(raw_string.encode('utf-8')).hexdigest()

@app.post("/api/create-order")
async def create_order(req: OrderRequest):
    cans = len([i for i in req.items if i.get('name') == 'Протеин SHELTER'])
    total_rub = get_total(cans, req.sample_price)
    
    # Эквайринг работает в копейках!
    amount_kopecks = total_rub * 100
    order_id = f"SH-{int(time.time())}"

    # Базовые параметры для Init
    payload = {
        "TerminalKey": TB_TERMINAL_KEY,
        "Amount": amount_kopecks,
        "OrderId": order_id,
        "Description": f"Заказ SHELTER: {cans} банок",
        "SuccessURL": f"{SITE_URL}/success",
        "FailURL": f"{SITE_URL}/fail",
    }

    # Генерируем токен для этого запроса
    payload["Token"] = generate_token(payload, TB_PASSWORD)

    # Добавляем чек (уже после генерации токена!)
    # ВАЖНО: Для тестового терминала чек можно не передавать, но для боевого он нужен.
    payload["Receipt"] = {
        "Email": req.email,
        "Taxation": "usn_income",  # Проверь свою систему налогообложения
        "Items": [{
            "Name": "Протеин SHELTER",
            "Price": 260000,  # 2600 руб. в копейках
            "Quantity": cans,
            "Amount": 260000 * cans,
            "Tax": "none"
        }]
    }

        # Создаём SSL-контекст с сертификатами Минцифры
    ssl_context = ssl.create_default_context()
    ssl_context.load_verify_locations(cafile="russian_trusted_root_ca_pem.crt")
    ssl_context.load_verify_locations(cafile="russian_trusted_sub_ca_pem.crt")
    
    # Создаём коннектор, который будет использовать эти сертификаты
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    
    # Создаём сессию с нашим коннектором
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.post(
            "https://securepay.tinkoff.ru/v2/Init",
            json=payload
        ) as resp:
            data = await resp.json()
            
            if data.get("Success") and data.get("PaymentURL"):
                payment_url = data["PaymentURL"]
                send_email(req.email, payment_url, total_rub)
                return {"payment_link": payment_url}
            else:
                error_msg = data.get("Message", "Unknown error")
                # Для отладки можно вывести data в консоль
                print(f"T-Bank error: {data}")
                raise HTTPException(status_code=500, detail=f"T-Bank error: {error_msg}")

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
    msg.attach(MIMEText(body, 'plain', 'utf-8'))
    
    try:
        server = smtplib.SMTP_SSL('smtp.mail.ru', 465)
        server.login(MAIL_USER, MAIL_PASS)
        server.send_message(msg)
        server.quit()
        print(f"Email sent to {to_email}")
    except Exception as e:
        print(f"Email error: {e}")
