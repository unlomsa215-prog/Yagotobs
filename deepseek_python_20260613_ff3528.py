import os
import telebot
from telebot import types
import sqlite3
import re
import threading
import time
import requests
from datetime import datetime, timedelta

# --- НАСТРОЙКИ (вынесите в .env для безопасности) ---
TOKEN = os.getenv("BOT_TOKEN", "8603818784:AAEdP3Pno_3HSWbkijEkPUf_RLSToRkO7nI")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8644165935"))
BOT_USERNAME = "RCK_MAX_BOT"

bot = telebot.TeleBot(TOKEN)
db_lock = threading.Lock()
admin_state = {}
forward_target = {}

# Словари для хранения таймеров подтверждения активности
# key: user_id, value: { 'timer': threading.Timer, 'phone_id': int, 'cycle_timer': threading.Timer }
user_activity_timers = {}

# --- ИНИЦИАЛИЗАЦИЯ БД (безопасная) ---
def init_db():
    with db_lock:
        conn = sqlite3.connect('database.db', check_same_thread=False)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute('''CREATE TABLE IF NOT EXISTS users
                          (user_id INTEGER PRIMARY KEY,
                           balance REAL DEFAULT 0,
                           accs_count INTEGER DEFAULT 0,
                           state TEXT DEFAULT 'main',
                           current_phone_id INTEGER DEFAULT 0,
                           referrer_id INTEGER DEFAULT NULL,
                           referral_earnings REAL DEFAULT 0,
                           last_bonus_time TIMESTAMP DEFAULT NULL,
                           bonus_until TIMESTAMP DEFAULT NULL,
                           bonus_rate REAL DEFAULT 0)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS queue
                          (id INTEGER PRIMARY KEY AUTOINCREMENT,
                           user_id INTEGER,
                           phone TEXT,
                           status TEXT DEFAULT 'waiting')''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS config
                          (key TEXT PRIMARY KEY, value TEXT)''')
        cursor.execute("INSERT OR IGNORE INTO config (key, value) VALUES ('status', 'работает')")
        cursor.execute("INSERT OR IGNORE INTO config (key, value) VALUES ('price', '6')")
        cursor.execute('''CREATE TABLE IF NOT EXISTS withdrawals
                          (id INTEGER PRIMARY KEY AUTOINCREMENT,
                           user_id INTEGER,
                           amount REAL,
                           username TEXT,
                           status TEXT DEFAULT 'pending',
                           created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS transactions
                          (id INTEGER PRIMARY KEY AUTOINCREMENT,
                           user_id INTEGER,
                           type TEXT,
                           amount REAL,
                           description TEXT,
                           created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        
        # Безопасная проверка столбцов без опасной миграции
        cursor.execute("PRAGMA table_info(users)")
        columns = [col[1] for col in cursor.fetchall()]
        for col in ['last_bonus_time', 'bonus_until', 'bonus_rate']:
            if col not in columns:
                col_type = "TIMESTAMP" if col != 'bonus_rate' else "REAL"
                cursor.execute(f"ALTER TABLE users ADD COLUMN {col} {col_type} DEFAULT NULL")
        
        # Если balance всё ещё INTEGER (старая схема) – преобразуем через временную таблицу
        cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")
        sql = cursor.fetchone()[0]
        if 'INTEGER' in sql and 'balance' in sql:
            cursor.execute("ALTER TABLE users RENAME TO users_old")
            cursor.execute('''CREATE TABLE users (
                                user_id INTEGER PRIMARY KEY,
                                balance REAL DEFAULT 0,
                                accs_count INTEGER DEFAULT 0,
                                state TEXT DEFAULT 'main',
                                current_phone_id INTEGER DEFAULT 0,
                                referrer_id INTEGER DEFAULT NULL,
                                referral_earnings REAL DEFAULT 0,
                                last_bonus_time TIMESTAMP DEFAULT NULL,
                                bonus_until TIMESTAMP DEFAULT NULL,
                                bonus_rate REAL DEFAULT 0)''')
            cursor.execute('''INSERT INTO users (user_id, balance, accs_count, state, current_phone_id, referrer_id, referral_earnings, last_bonus_time, bonus_until, bonus_rate)
                              SELECT user_id, balance, accs_count, state, current_phone_id, referrer_id, referral_earnings, NULL, NULL, 0 FROM users_old''')
            cursor.execute("DROP TABLE users_old")
        conn.commit()
        conn.close()

init_db()

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
def execute_db(query, args=(), fetchone=False, fetchall=False, commit=False):
    with db_lock:
        conn = sqlite3.connect('database.db', check_same_thread=False)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(query, args)
        res = None
        if fetchone:
            res = cursor.fetchone()
        if fetchall:
            res = cursor.fetchall()
        if commit:
            conn.commit()
        conn.close()
        return res

def add_transaction(user_id, trans_type, amount, description):
    execute_db("INSERT INTO transactions (user_id, type, amount, description) VALUES (?, ?, ?, ?)",
               (user_id, trans_type, amount, description), commit=True)

def get_user(user_id, referrer_id=None):
    # Безопасное создание пользователя – избегаем гонки
    while True:
        user = execute_db("SELECT balance, accs_count, state, current_phone_id, referrer_id, referral_earnings, last_bonus_time, bonus_until, bonus_rate FROM users WHERE user_id = ?", (user_id,), fetchone=True)
        if user:
            return dict(user)
        # Пытаемся создать
        if referrer_id:
            execute_db("INSERT OR IGNORE INTO users (user_id, referrer_id) VALUES (?, ?)", (user_id, referrer_id), commit=True)
        else:
            execute_db("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,), commit=True)
        # Если вставка не удалась из-за гонки – следующий цикл подхватит существующего

def update_state(user_id, state, phone_id=0):
    execute_db("UPDATE users SET state = ?, current_phone_id = ? WHERE user_id = ?", (state, phone_id, user_id), commit=True)

def format_phone(phone_str):
    digits = re.sub(r'\D', '', phone_str)
    if len(digits) == 11 and digits.startswith(('7', '8')):
        return '+7' + digits[1:]
    elif len(digits) == 10 and digits.startswith('9'):
        return '+7' + digits
    return None

def get_username(user_id):
    try:
        chat = bot.get_chat(user_id)
        return chat.username or f"user{user_id}"
    except:
        return f"user{user_id}"

def get_current_price():
    return float(execute_db("SELECT value FROM config WHERE key = 'price'", fetchone=True)['value'])

def set_current_price(price):
    execute_db("UPDATE config SET value = ? WHERE key = 'price'", (str(price),), commit=True)

def get_user_price(user_id):
    base = get_current_price()
    user = get_user(user_id)
    bonus_until = user.get('bonus_until')
    bonus_rate = user.get('bonus_rate', 0)
    if bonus_until and datetime.now() < datetime.fromisoformat(bonus_until):
        return base + bonus_rate
    return base

def format_price(price):
    # Выводим с одним знаком после запятой, если он не .0
    return f"{price:.1f}".rstrip('0').rstrip('.') if price % 1 != 0 else f"{int(price)}"

def send_safe(chat_id, text, parse_mode='Markdown', reply_markup=None, as_photo=False, photo_url=None):
    try:
        if as_photo and photo_url:
            response = requests.get(photo_url, timeout=5)
            if response.status_code == 200:
                bot.send_photo(chat_id, response.content, caption=text, reply_markup=reply_markup, parse_mode=parse_mode)
                return
        bot.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception as e:
        print(f"Ошибка отправки сообщения {chat_id}: {e}")

def edit_safe(message, text, parse_mode='Markdown', reply_markup=None):
    try:
        bot.edit_message_text(text, chat_id=message.chat.id, message_id=message.message_id, parse_mode=parse_mode, reply_markup=reply_markup)
    except Exception as e:
        print(f"Ошибка редактирования сообщения: {e}")

def send_status_notification(user_id, phone, new_status, details=""):
    if new_status == "taken":
        text = f"🔄 **Номер {phone} взят в обработку оператором.**\nОжидайте запрос кода."
    elif new_status == "waiting_code":
        text = f"📩 **Номер {phone} обработан. Оператор запрашивает код подтверждения.**\nПожалуйста, отправьте код из СМС."
    elif new_status == "approved":
        price = get_user_price(user_id)
        text = f"✅ **Номер {phone} успешно подтверждён!**\nНачислено {format_price(price)}$."
    elif new_status == "wrong_number":
        text = f"❌ **Номер {phone} признан оператором неверным.**\nПожалуйста, проверьте и отправьте снова."
    elif new_status == "wrong_code":
        text = f"⚠️ **Код для номера {phone} неверный.**\nПопробуйте ещё раз отправить код."
    else:
        text = f"ℹ️ **Статус номера {phone} изменён: {new_status}**\n{details}"
    send_safe(user_id, text)

def send_main_menu(user_id):
    bot_status = execute_db("SELECT value FROM config WHERE key = 'status'", fetchone=True)[0]
    status_emoji = "🟢" if bot_status == "работает" else "🔴"
    price = get_user_price(user_id)
    
    markup = types.InlineKeyboardMarkup(row_width=2)
    btn1 = types.InlineKeyboardButton("📌 Сдать MAX", callback_data="submit_max")
    btn2 = types.InlineKeyboardButton("📉 Баланс", callback_data="balance")
    btn3 = types.InlineKeyboardButton("💱 Вывести средства", callback_data="withdraw")
    btn4 = types.InlineKeyboardButton("🔮 История операций", callback_data="history")
    btn5 = types.InlineKeyboardButton("🌀 О нас", callback_data="about")
    btn6 = types.InlineKeyboardButton("⚡️ Рефералы", callback_data="referrals")
    btn7 = types.InlineKeyboardButton("🎁 Еженедельный бонус", callback_data="weekly_bonus")
    btn8 = types.InlineKeyboardButton("🌐 Сайт", url="https://t.me/RCK_MAX_BOT/RentMax")
    btn9 = types.InlineKeyboardButton("❓ Помощь", callback_data="faq")
    markup.add(btn1, btn2, btn3, btn4, btn5, btn6, btn7, btn8, btn9)
    
    text = (f"🌟 **Добро пожаловать в RCK!**\n"
            f"💰 **Цена за 1 аккаунт: {format_price(price)}$**\n"
            f"🤖 **Статус бота: {bot_status} {status_emoji}**")
    
    photo_url = "https://i.ibb.co/bRW9dGvG/photo.jpg"
    send_safe(user_id, text, as_photo=True, photo_url=photo_url, reply_markup=markup)

# --- УПРАВЛЕНИЕ ТАЙМЕРАМИ ПОДТВЕРЖДЕНИЯ АКТИВНОСТИ ---
def stop_activity_timers(user_id):
    if user_id in user_activity_timers:
        timers = user_activity_timers[user_id]
        if 'timer' in timers and timers['timer']:
            timers['timer'].cancel()
        if 'cycle_timer' in timers and timers['cycle_timer']:
            timers['cycle_timer'].cancel()
        if 'admin_timeout_timer' in timers and timers['admin_timeout_timer']:
            timers['admin_timeout_timer'].cancel()
        del user_activity_timers[user_id]

def start_activity_verification(user_id, phone_id, phone):
    stop_activity_timers(user_id)
    
    def send_verification():
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("✅ Я тут", callback_data=f"im_here_{phone_id}"))
        send_safe(user_id, 
                  "🔔 **Подтвердите, что вы тут!**\n"
                  "⏰ У вас есть **2 минуты**, чтобы нажать кнопку **«✅ Я тут»**.\n"
                  "❌ Если не нажмёте — номер будет удалён из очереди, и вам придётся сдать его заново.",
                  reply_markup=markup)
        
        def timeout_callback():
            queue_item = execute_db("SELECT id, phone FROM queue WHERE id = ? AND status = 'waiting_code'", (phone_id,), fetchone=True)
            if queue_item:
                execute_db("DELETE FROM queue WHERE id = ?", (phone_id,), commit=True)
                update_state(user_id, 'main')
                send_safe(user_id, 
                          "⏰ **Время истекло! Вы не подтвердили активность.**\n"
                          "❌ Номер удалён из очереди. Чтобы сдать номер, нажмите снова «📌 Сдать MAX».")
            stop_activity_timers(user_id)
        
        timeout_timer = threading.Timer(120, timeout_callback)
        timeout_timer.daemon = True
        timeout_timer.start()
        if user_id in user_activity_timers:
            user_activity_timers[user_id]['timer'] = timeout_timer
        else:
            user_activity_timers[user_id] = {'timer': timeout_timer, 'phone_id': phone_id}
    
    cycle_timer = threading.Timer(240, send_verification)
    cycle_timer.daemon = True
    cycle_timer.start()
    user_activity_timers[user_id] = {'cycle_timer': cycle_timer, 'phone_id': phone_id}

def start_admin_timeout(user_id, phone_id):
    """Запускает таймер на случай, если администратор долго не отвечает (20 минут)"""
    def admin_timeout_callback():
        queue_item = execute_db("SELECT id FROM queue WHERE id = ? AND status = 'waiting_code'", (phone_id,), fetchone=True)
        if queue_item:
            execute_db("DELETE FROM queue WHERE id = ?", (phone_id,), commit=True)
            update_state(user_id, 'main')
            send_safe(user_id, "⏰ **Оператор слишком долго не отвечал. Номер удалён. Попробуйте сдать заново.**")
        stop_activity_timers(user_id)
    timer = threading.Timer(1200, admin_timeout_callback)  # 20 минут
    timer.daemon = True
    timer.start()
    if user_id in user_activity_timers:
        user_activity_timers[user_id]['admin_timeout_timer'] = timer
    else:
        user_activity_timers[user_id] = {'admin_timeout_timer': timer, 'phone_id': phone_id}

# --- ОБРАБОТЧИК КНОПКИ "Я ТУТ" ---
@bot.callback_query_handler(func=lambda call: call.data.startswith("im_here_"))
def i_am_here(call):
    user_id = call.message.chat.id
    phone_id = int(call.data.split('_')[2])
    queue_item = execute_db("SELECT id, phone FROM queue WHERE id = ? AND status = 'waiting_code'", (phone_id,), fetchone=True)
    if not queue_item:
        bot.answer_callback_query(call.id, "❌ Номер уже не в очереди или уже обработан.", show_alert=True)
        return
    stop_activity_timers(user_id)
    bot.answer_callback_query(call.id, "✅ Спасибо! Ожидание продолжается.")
    edit_safe(call.message, "✅ **Активность подтверждена!** Ожидайте запрос кода от оператора.")
    start_activity_verification(user_id, phone_id, queue_item['phone'])

# --- ЕЖЕНЕДЕЛЬНЫЙ БОНУС ---
@bot.callback_query_handler(func=lambda call: call.data == "weekly_bonus")
def weekly_bonus_callback(call):
    user_id = call.message.chat.id
    user = get_user(user_id)
    last_bonus = user.get('last_bonus_time')
    now = datetime.now()
    if last_bonus:
        last_date = datetime.fromisoformat(last_bonus)
        if now - last_date < timedelta(days=7):
            remaining = timedelta(days=7) - (now - last_date)
            days_left = remaining.days
            hours_left = remaining.seconds // 3600
            bot.answer_callback_query(call.id, f"⏳ Бонус можно будет активировать через {days_left} дн. {hours_left} ч.", show_alert=True)
            return
    bonus_until = now + timedelta(hours=3)
    execute_db("UPDATE users SET bonus_rate = 0.5, bonus_until = ?, last_bonus_time = ? WHERE user_id = ?",
               (bonus_until.isoformat(), now.isoformat(), user_id), commit=True)
    text = ("🎉✨ **БОНУС АКТИВИРОВАН!** ✨🎉\n\n"
            "💰 **Теперь вы получаете +0.5$ за каждый номер!**\n"
            "⏰ **Бонус действует ровно 3 часа.**\n"
            "🚀 **Удачи воркать!**\n\n"
            "🔜 **Следующий бонус можно будет получить через 7 дней.**")
    send_safe(user_id, text)
    bot.answer_callback_query(call.id, "Бонус успешно выдан! Действует 3 часа.")

# --- FAQ (Помощь) ---
@bot.callback_query_handler(func=lambda call: call.data == "faq")
def faq_callback(call):
    text = (
        "❓ **Часто задаваемые вопросы**\n\n"
        "**1. Как сдать номер?**\n"
        "Нажмите «📌 Сдать MAX», введите номер телефона (можно несколько через enter). После этого номер попадёт в очередь к оператору.\n\n"
        "**2. Как я узнаю, что номер обработан?**\n"
        "Вы будете получать уведомления о каждом изменении статуса: когда номер взяли в работу, когда запросили код, и когда подтвердили или отклонили.\n\n"
        "**3. Сколько платят за один номер?**\n"
        "Базовая цена указана в главном меню. Также вы можете активировать еженедельный бонус +0.5$ на 3 часа.\n\n"
        "**4. Как вывести деньги?**\n"
        "Нажмите «💱 Вывести средства», введите сумму (не более баланса). Заявку рассматривает администратор.\n\n"
        "**5. Сколько ждать выплаты?**\n"
        "Обычно в течение 24 часов. Статус заявки можно отследить в истории операций.\n\n"
        "**6. Что делать, если код не пришёл или неверный?**\n"
        "Сообщите оператору – он пометит номер как «неверный», и вы сможете отправить его заново.\n\n"
        "**7. Как получить реферальный бонус?**\n"
        "Приглашайте друзей по своей ссылке из раздела «⚡️ Рефералы». Вы получаете 3% от суммы вывода каждого реферала.\n\n"
        "**8. Бот не принимает номера – что делать?**\n"
        "Иногда администратор останавливает приём. Проверьте статус бота в главном меню.\n\n"
        "По остальным вопросам пишите администратору: @RCK_MAX_BOT"
    )
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔴 Назад", callback_data="back_to_main"))
    send_safe(call.message.chat.id, text, reply_markup=markup)
    bot.answer_callback_query(call.id)

# --- ОСНОВНЫЕ КОЛБЭКИ ПОЛЬЗОВАТЕЛЯ ---
@bot.message_handler(commands=['start'])
def start_command(message):
    user_id = message.chat.id
    referrer_id = None
    if len(message.text.split()) > 1:
        ref_part = message.text.split()[1]
        if ref_part.startswith('ref_'):
            try:
                referrer_id = int(ref_part.split('_')[1])
                if referrer_id == user_id:
                    referrer_id = None
            except:
                pass
    get_user(user_id, referrer_id)
    update_state(user_id, 'main')
    send_main_menu(user_id)

@bot.callback_query_handler(func=lambda call: call.data in ["submit_max", "balance", "withdraw", "confirm_withdraw", "cancel_withdraw", "about", "referrals", "history", "back_to_main"])
def user_callbacks(call):
    user_id = call.message.chat.id
    
    if call.data == "submit_max":
        bot_status = execute_db("SELECT value FROM config WHERE key = 'status'", fetchone=True)[0]
        if bot_status == 'не работает':
            bot.answer_callback_query(call.id, "❌ Бот в данный момент не принимает номера!", show_alert=True)
            return
        update_state(user_id, 'waiting_phone')
        text = ("📱 **ВВОД НОМЕРА**\n\n"
                "📝 **Вы можете отправить несколько номеров сразу (максимум 5 за раз), каждый с новой строки!**\n\n"
                "📌 **Формат:**\n"
                "`8 (999) 123-45-67`\n"
                "`+7 999 123 45 67`\n"
                "`9991234567`\n\n"
                "⚠️ **Бот автоматически отформатирует любой российский номер!**")
        send_safe(user_id, text)
        bot.answer_callback_query(call.id)
        
    elif call.data == "balance":
        user = get_user(user_id)
        price = get_user_price(user_id)
        text = f"💳 **Ваш текущий баланс: {user['balance']}$**\n📊 **Сдано номеров: {user['accs_count']}**\n💰 **Текущая цена за номер: {format_price(price)}$**"
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔴 Назад", callback_data="back_to_main"))
        send_safe(user_id, text, reply_markup=markup)
        bot.answer_callback_query(call.id)
        
    elif call.data == "history":
        transactions = execute_db("SELECT type, amount, description, created_at FROM transactions WHERE user_id = ? ORDER BY created_at DESC LIMIT 10", (user_id,), fetchall=True)
        if not transactions:
            text = "📭 **История операций пуста.**"
        else:
            text = "📜 **Последние операции:**\n\n"
            for t in transactions:
                emoji = "➕" if t['type'] == 'deposit' else "➖"
                text += f"{emoji} {t['created_at'][:16]} | {t['amount']}$ | {t['description']}\n"
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔴 Назад", callback_data="back_to_main"))
        send_safe(user_id, text, reply_markup=markup)
        bot.answer_callback_query(call.id)
        
    elif call.data == "withdraw":
        user = get_user(user_id)
        if user['balance'] <= 0:
            bot.answer_callback_query(call.id, "❌ Ваш баланс пуст!", show_alert=True)
            return
        send_safe(user_id, "💸 **Введите сумму для вывода (целое число, не более баланса):**")
        update_state(user_id, 'waiting_withdraw_amount')
        bot.answer_callback_query(call.id)
        
    elif call.data == "cancel_withdraw":
        try:
            bot.delete_message(call.message.chat.id, call.message.message_id)
        except:
            pass
        send_main_menu(user_id)

    elif call.data == "about":
        text = ("🔴 **О нас:**\n\nМы занимаемся скупом аккаунтов в MAX. Гарантируем выплаты, безопасность и отличного бота.\n\nУдачи с номерами!")
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔴 Назад", callback_data="back_to_main"))
        send_safe(user_id, text, reply_markup=markup)
        bot.answer_callback_query(call.id)

    elif call.data == "referrals":
        user = get_user(user_id)
        ref_count = execute_db("SELECT COUNT(*) FROM users WHERE referrer_id = ?", (user_id,), fetchone=True)[0]
        bot_username = bot.get_me().username
        ref_link = f"https://t.me/{bot_username}?start=ref_{user_id}"
        text = (f"👥 **Реферальная система**\n\n"
                f"🔗 **Ваша ссылка:**\n`{ref_link}`\n\n"
                f"📊 **Приглашено:** {ref_count}\n"
                f"💰 **Заработано:** {user['referral_earnings']}$\n\n"
                f"💡 **Вы получаете 3% от суммы вывода каждого реферала!**")
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔴 Назад", callback_data="back_to_main"))
        send_safe(user_id, text, reply_markup=markup)
        bot.answer_callback_query(call.id)

    elif call.data == "back_to_main":
        send_main_menu(user_id)

@bot.message_handler(content_types=['text'])
def handle_text(message):
    user_id = message.chat.id
    user = get_user(user_id)
    state = user['state']
    text = message.text.strip()
    
    # Режим связи админа с пользователем
    if user_id == ADMIN_ID and forward_target.get(ADMIN_ID):
        target_user = forward_target[ADMIN_ID]
        try:
            bot.send_message(target_user, f"📨 **Сообщение от оператора:**\n{text}", parse_mode='Markdown')
            send_safe(ADMIN_ID, f"✅ **Сообщение отправлено пользователю.**\n\nЧтобы завершить режим связи, снова откройте админ‑панель командой /adminownerorkssss17732")
        except Exception as e:
            send_safe(ADMIN_ID, f"❌ **Ошибка отправки:** {e}")
        return
    
    if state == 'waiting_phone':
        lines = text.split('\n')[:5]
        valid_phones = []
        for line in lines:
            phone = format_phone(line)
            if phone:
                # Проверка дублей для этого пользователя (не обработанные)
                existing = execute_db("SELECT id FROM queue WHERE user_id = ? AND phone = ? AND status IN ('waiting', 'processing', 'waiting_code')", (user_id, phone), fetchone=True)
                if existing:
                    send_safe(user_id, f"⚠️ Номер {phone} уже ожидает обработки. Пропущен.")
                    continue
                valid_phones.append(phone)
                execute_db("INSERT INTO queue (user_id, phone) VALUES (?, ?)", (user_id, phone), commit=True)
        if valid_phones:
            phones_str = "\n".join(valid_phones)
            send_safe(user_id, f"✅ **Номера приняты:**\n`{phones_str}`\n⏳ **Ожидайте оператора.**")
        else:
            send_safe(user_id, "❌ **Ни один номер не распознан или все уже в очереди. Попробуйте снова в формате +7...**")
        update_state(user_id, 'main')
        
    elif state == 'waiting_withdraw_amount':
        try:
            amount = float(text)
            if amount <= 0:
                send_safe(user_id, "❌ **Сумма должна быть положительным числом.**")
                update_state(user_id, 'main')
                send_main_menu(user_id)
                return
            if amount > user['balance']:
                send_safe(user_id, f"❌ **Сумма превышает ваш баланс ({user['balance']}$).**")
                update_state(user_id, 'main')
                send_main_menu(user_id)
                return
            username = get_username(user_id)
            execute_db("INSERT INTO withdrawals (user_id, amount, username, status) VALUES (?, ?, ?, 'pending')", (user_id, amount, username), commit=True)
            send_safe(user_id, f"✅ **Заявка на вывод {format_price(amount)}$ отправлена администратору.**")
            send_safe(ADMIN_ID, f"📢 **Новая заявка на вывод!**\n👤 @{username}\n💰 Сумма: {format_price(amount)}$")
            update_state(user_id, 'main')
        except ValueError:
            send_safe(user_id, "❌ **Введите целое или дробное число (например 100 или 50.5).**")
            update_state(user_id, 'main')
            send_main_menu(user_id)
            
    elif state == 'waiting_code':
        req = execute_db("SELECT phone FROM queue WHERE id = ?", (user['current_phone_id'],), fetchone=True)
        if req:
            phone = req['phone']
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("✅ Подошло", callback_data=f"correct_{user['current_phone_id']}"),
                types.InlineKeyboardButton("❌ Код не верный", callback_data=f"wrong_{user['current_phone_id']}"),
                types.InlineKeyboardButton("⚠️ Неправильный номер", callback_data=f"wrong_number_{user['current_phone_id']}")
            )
            send_safe(ADMIN_ID, f"📩 **Код от пользователя (номер {phone}):**\n`{text}`", reply_markup=markup)
            send_safe(user_id, "🔄 **Код отправлен оператору.**")
            update_state(user_id, 'main')
            # После отправки кода останавливаем циклические таймеры и запускаем один длинный (на случай бездействия админа)
            stop_activity_timers(user_id)
            start_admin_timeout(user_id, user['current_phone_id'])

# --- АДМИН ПАНЕЛЬ ---
@bot.message_handler(commands=['adminownerorkssss17732'])
def admin_panel(message):
    if message.chat.id != ADMIN_ID:
        return
    if ADMIN_ID in forward_target:
        del forward_target[ADMIN_ID]
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("📞 Номера (ожидают кода)", callback_data="admin_numbers"),
        types.InlineKeyboardButton("🟢 Изменить статус работы", callback_data="admin_toggle_status"),
        types.InlineKeyboardButton("💰 Изменить цену за номер", callback_data="admin_change_price"),
        types.InlineKeyboardButton("💸 Заявки на вывод", callback_data="admin_withdrawals"),
        types.InlineKeyboardButton("📊 Статистика", callback_data="admin_stats"),
        types.InlineKeyboardButton("📢 Рассылка", callback_data="admin_mailing"),
        types.InlineKeyboardButton("💬 Связь с человеком", callback_data="admin_contact_user"),
        types.InlineKeyboardButton("🏠 Назад в главное меню", callback_data="back_to_main")
    )
    bot_status = execute_db("SELECT value FROM config WHERE key = 'status'", fetchone=True)[0]
    price = get_current_price()
    send_safe(ADMIN_ID, f"👑 **Админ панель**\n\nСтатус: **{bot_status}**\nЦена за номер: **{format_price(price)}$**", reply_markup=markup)

@bot.callback_query_handler(func=lambda call: call.data.startswith(("admin_", "approve_", "reject_", "take_", "ready_", "correct_", "wrong_", "wrong_number_", "ignore_", "set_price_", "contact_")))
def admin_callbacks(call):
    if call.message.chat.id != ADMIN_ID:
        return
    
    # --- Обработка ignore_ (просто закрыть заявку) ---
    if call.data.startswith("ignore_"):
        withdrawal_id = int(call.data.split('_')[1])
        execute_db("UPDATE withdrawals SET status = 'ignored' WHERE id = ?", (withdrawal_id,), commit=True)
        bot.answer_callback_query(call.id, "Заявка проигнорирована (скрыта из списка)", show_alert=True)
        show_withdrawals(call.message)
        return
    
    if call.data.startswith("set_price_"):
        price = int(call.data.split('_')[2])
        set_current_price(price)
        bot.answer_callback_query(call.id, f"✅ Цена изменена на {price}$", show_alert=True)
        admin_panel(call.message)
        return
    
    if call.data == "admin_change_price":
        markup = types.InlineKeyboardMarkup(row_width=3)
        for p in [5, 6, 7, 8, 9, 10]:
            markup.add(types.InlineKeyboardButton(f"{p}$", callback_data=f"set_price_{p}"))
        edit_safe(call.message, "💰 **Выберите новую цену за 1 номер:**", reply_markup=markup)
        bot.answer_callback_query(call.id)
        return
    
    if call.data.startswith("approve_") or call.data.startswith("reject_"):
        action, withdrawal_id = call.data.split('_')
        withdrawal_id = int(withdrawal_id)
        withdraw_req = execute_db("SELECT user_id, amount, status FROM withdrawals WHERE id = ?", (withdrawal_id,), fetchone=True)
        if not withdraw_req or withdraw_req['status'] != 'pending':
            bot.answer_callback_query(call.id, "❌ Заявка уже обработана", show_alert=True)
            return
        user_id = withdraw_req['user_id']
        amount = withdraw_req['amount']
        
        if action == "approve":
            user = get_user(user_id)
            new_balance = user['balance'] - amount
            execute_db("UPDATE users SET balance = ? WHERE user_id = ?", (new_balance, user_id), commit=True)
            add_transaction(user_id, 'withdraw', amount, f"Вывод средств {amount}$")
            execute_db("UPDATE withdrawals SET status = 'approved' WHERE id = ?", (withdrawal_id,), commit=True)
            referrer = execute_db("SELECT referrer_id FROM users WHERE user_id = ?", (user_id,), fetchone=True)
            if referrer and referrer['referrer_id']:
                ref_id = referrer['referrer_id']
                bonus = round(amount * 0.03, 2)
                if bonus > 0:
                    execute_db("UPDATE users SET balance = balance + ?, referral_earnings = referral_earnings + ? WHERE user_id = ?",
                               (bonus, bonus, ref_id), commit=True)
                    add_transaction(ref_id, 'deposit', bonus, f"Реферальный бонус от {user_id}")
                    send_safe(ref_id, f"🎉 **Ваш реферал вывел {amount}$, вам начислено {bonus}$!")
            send_safe(user_id, f"✅ **Ваша заявка на вывод {format_price(amount)}$ одобрена! Деньги будут отправлены в ближайшее время.**")
            bot.answer_callback_query(call.id, "✅ Заявка одобрена")
        else:
            execute_db("UPDATE withdrawals SET status = 'rejected' WHERE id = ?", (withdrawal_id,), commit=True)
            send_safe(user_id, f"❌ **Заявка на вывод {format_price(amount)}$ отклонена. Баланс не списан.**")
            bot.answer_callback_query(call.id, "❌ Заявка отклонена")
        show_withdrawals(call.message)
        return
    
    if call.data == "admin_toggle_status":
        current = execute_db("SELECT value FROM config WHERE key = 'status'", fetchone=True)[0]
        new_status = "не работает" if current == "работает" else "работает"
        execute_db("UPDATE config SET value = ? WHERE key = 'status'", (new_status,), commit=True)
        bot.answer_callback_query(call.id, f"🔄 Статус изменён на {new_status}", show_alert=True)
        admin_panel(call.message)
        
    elif call.data == "admin_numbers":
        numbers = execute_db("SELECT id, phone FROM queue WHERE status = 'waiting' LIMIT 15", fetchall=True)
        if not numbers:
            bot.answer_callback_query(call.id, "📭 Нет номеров в очереди", show_alert=True)
            return
        markup = types.InlineKeyboardMarkup(row_width=1)
        for num in numbers:
            markup.add(types.InlineKeyboardButton(f"📞 Взять: {num['phone']}", callback_data=f"take_{num['id']}"))
        send_safe(ADMIN_ID, "📋 **Номера в очереди:**", reply_markup=markup)
        
    elif call.data == "admin_withdrawals":
        show_withdrawals(call.message)
        
    elif call.data == "admin_stats":
        total_users = execute_db("SELECT COUNT(*) FROM users", fetchone=True)[0]
        total_withdrawn = execute_db("SELECT SUM(amount) FROM withdrawals WHERE status = 'approved'", fetchone=True)[0] or 0
        total_numbers = execute_db("SELECT SUM(accs_count) FROM users", fetchone=True)[0] or 0
        total_balance = execute_db("SELECT SUM(balance) FROM users", fetchone=True)[0] or 0
        text = (f"📊 **Статистика**\n\n"
                f"👥 Пользователей: **{total_users}**\n"
                f"📞 Сдано номеров: **{total_numbers}**\n"
                f"💰 Выплачено всего: **{total_withdrawn}$**\n"
                f"💎 Текущий баланс всех: **{total_balance}$**")
        send_safe(ADMIN_ID, text)
        bot.answer_callback_query(call.id)
        
    elif call.data == "admin_mailing":
        send_safe(ADMIN_ID, "📢 **Введите текст рассылки (можно с Markdown):**")
        admin_state[ADMIN_ID] = "waiting_mail_text"
        bot.answer_callback_query(call.id)
    
    elif call.data == "admin_contact_user":
        send_safe(ADMIN_ID, "✍️ **Введите user_id пользователя, с которым хотите связаться:**")
        admin_state[ADMIN_ID] = "waiting_contact_user_id"
        bot.answer_callback_query(call.id)
    
    # Взятие номера
    elif call.data.startswith("take_"):
        num_id = int(call.data.split('_')[1])
        req = execute_db("SELECT user_id, phone FROM queue WHERE id = ? AND status = 'waiting'", (num_id,), fetchone=True)
        if not req:
            bot.answer_callback_query(call.id, "❌ Номер уже обрабатывается или не найден", show_alert=True)
            return
        client_id = req['user_id']
        phone = req['phone']
        execute_db("UPDATE queue SET status = 'processing' WHERE id = ?", (num_id,), commit=True)
        send_status_notification(client_id, phone, "taken")
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton("✅ Готово", callback_data=f"ready_{num_id}"),
            types.InlineKeyboardButton("❌ Неправильный номер", callback_data=f"wrong_number_{num_id}")
        )
        send_safe(ADMIN_ID, f"📱 **Вы взяли номер {phone}.**\nНажмите 'Готово' после отправки СМС или 'Неправильный номер' для отмены.", reply_markup=markup)
    
    # Готово (запрос кода) + запуск таймеров активности
    elif call.data.startswith("ready_"):
        num_id = int(call.data.split('_')[1])
        req = execute_db("SELECT user_id, phone FROM queue WHERE id = ? AND status = 'processing'", (num_id,), fetchone=True)
        if not req:
            bot.answer_callback_query(call.id, "❌ Номер уже не в обработке", show_alert=True)
            return
        client_id = req['user_id']
        phone = req['phone']
        execute_db("UPDATE queue SET status = 'waiting_code' WHERE id = ?", (num_id,), commit=True)
        update_state(client_id, 'waiting_code', num_id)
        send_status_notification(client_id, phone, "waiting_code")
        send_safe(ADMIN_ID, f"⏳ **Запрос кода отправлен для {phone}.**")
        # Запускаем систему подтверждения активности
        start_activity_verification(client_id, num_id, phone)
    
    # Код верный
    elif call.data.startswith("correct_"):
        num_id = int(call.data.split('_')[1])
        req = execute_db("SELECT user_id, phone FROM queue WHERE id = ?", (num_id,), fetchone=True)
        if not req:
            bot.answer_callback_query(call.id, "❌ Номер не найден", show_alert=True)
            return
        client_id = req['user_id']
        phone = req['phone']
        stop_activity_timers(client_id)  # остановить все таймеры
        price = get_user_price(client_id)
        execute_db("UPDATE users SET balance = balance + ?, accs_count = accs_count + 1 WHERE user_id = ?", (price, client_id), commit=True)
        add_transaction(client_id, 'deposit', price, f"Оплата за номер {phone}")
        execute_db("DELETE FROM queue WHERE id = ?", (num_id,), commit=True)
        update_state(client_id, 'main')
        send_status_notification(client_id, phone, "approved")
        edit_safe(call.message, f"✅ **Номер {phone} оплачен ({format_price(price)}$).**")
    
    # Код не верный
    elif call.data.startswith("wrong_"):
        num_id = int(call.data.split('_')[1])
        req = execute_db("SELECT user_id, phone FROM queue WHERE id = ?", (num_id,), fetchone=True)
        if req:
            client_id = req['user_id']
            phone = req['phone']
            send_status_notification(client_id, phone, "wrong_code")
            # Таймеры активности не останавливаем – пользователь может прислать код снова
        bot.answer_callback_query(call.id, "🔁 Пользователь уведомлён об ошибке")
    
    # Неправильный номер
    elif call.data.startswith("wrong_number_"):
        num_id = int(call.data.split('_')[2]) if len(call.data.split('_')) > 2 else int(call.data.split('_')[1])
        req = execute_db("SELECT user_id, phone FROM queue WHERE id = ?", (num_id,), fetchone=True)
        if req:
            client_id = req['user_id']
            phone = req['phone']
            stop_activity_timers(client_id)
            send_status_notification(client_id, phone, "wrong_number")
            execute_db("DELETE FROM queue WHERE id = ?", (num_id,), commit=True)
            update_state(client_id, 'main')
            edit_safe(call.message, f"❌ **Номер {phone} отклонён (неправильный).**")
        else:
            bot.answer_callback_query(call.id, "❌ Номер не найден", show_alert=True)

def show_withdrawals(msg):
    pending = execute_db("SELECT id, user_id, amount, username, created_at FROM withdrawals WHERE status = 'pending' ORDER BY created_at ASC", fetchall=True)
    if not pending:
        edit_safe(msg, "📭 **Нет активных заявок на вывод.**")
        return
    markup = types.InlineKeyboardMarkup(row_width=2)
    for w in pending:
        markup.add(types.InlineKeyboardButton(f"👤 @{w['username']} | {w['amount']}$ | {w['created_at'][:16]}", callback_data=f"ignore_{w['id']}"))
        markup.add(
            types.InlineKeyboardButton("✅ Одобрить", callback_data=f"approve_{w['id']}"),
            types.InlineKeyboardButton("❌ Отклонить", callback_data=f"reject_{w['id']}")
        )
    edit_safe(msg, "📋 **Заявки на вывод:**", reply_markup=markup)

# --- РАССЫЛКА ---
@bot.message_handler(func=lambda message: message.chat.id == ADMIN_ID and admin_state.get(ADMIN_ID) == "waiting_mail_text")
def handle_mailing_text(message):
    text = message.text
    admin_state.pop(ADMIN_ID, None)
    users = execute_db("SELECT user_id FROM users", fetchall=True)
    if not users:
        send_safe(ADMIN_ID, "❌ **Нет пользователей для рассылки.**")
        return
    sent = 0
    failed = 0
    send_safe(ADMIN_ID, f"⏳ **Начинаю рассылку для {len(users)} пользователей...**")
    for row in users:
        try:
            bot.send_message(row['user_id'], text, parse_mode='Markdown')
            sent += 1
        except Exception as e:
            failed += 1
            print(f"Ошибка отправки {row['user_id']}: {e}")
        time.sleep(0.05)
    send_safe(ADMIN_ID, f"✅ **Рассылка завершена!**\n📨 Отправлено: {sent}\n❌ Ошибок: {failed}")

# --- РЕЖИМ "СВЯЗЬ С ЧЕЛОВЕКОМ" ---
@bot.message_handler(func=lambda message: message.chat.id == ADMIN_ID and admin_state.get(ADMIN_ID) == "waiting_contact_user_id")
def handle_contact_user_id(message):
    try:
        target_id = int(message.text.strip())
        admin_state.pop(ADMIN_ID, None)
        forward_target[ADMIN_ID] = target_id
        send_safe(ADMIN_ID, f"✅ **Режим связи с пользователем {target_id} активирован.**\nТеперь все ваши сообщения будут пересылаться ему. Чтобы выйти, снова откройте админ‑панель командой /adminownerorkssss17732")
    except ValueError:
        send_safe(ADMIN_ID, "❌ **Неверный user_id. Введите число.**")
        admin_state[ADMIN_ID] = "waiting_contact_user_id"

# --- ВОССТАНОВЛЕНИЕ ТАЙМЕРОВ ПОСЛЕ ПЕРЕЗАПУСКА ---
def restore_activity_timers():
    """При старте бота находим все номера в статусе waiting_code и запускаем для них таймеры"""
    waiting_code_items = execute_db("SELECT id, user_id, phone FROM queue WHERE status = 'waiting_code'", fetchall=True)
    for item in waiting_code_items:
        start_activity_verification(item['user_id'], item['id'], item['phone'])
    print(f"Восстановлено {len(waiting_code_items)} таймеров активности")

if __name__ == '__main__':
    print("✅ Бот запущен с системой подтверждения активности (капча каждые 4 минуты)!")
    restore_activity_timers()
    bot.infinity_polling()