import os
import json
import logging
import requests
from datetime import datetime, timedelta
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ───────────────────────────────────────────
# Настройка логов (чтобы видеть ошибки в Railway)
# ───────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ───────────────────────────────────────────
# Секретные ключи — берутся из переменных Railway
# ───────────────────────────────────────────
TG_TOKEN       = os.environ["TG_TOKEN"]           # Токен Telegram бота
VK_CLIENT_ID   = os.environ["VK_CLIENT_ID"]       # Client ID из VK Рекламы
VK_CLIENT_SECRET = os.environ["VK_CLIENT_SECRET"] # Client Secret из VK Рекламы
CHAT_ID        = os.environ["CHAT_ID"]             # Ваш Telegram chat_id
REPORT_HOUR    = int(os.environ.get("REPORT_HOUR", "9"))  # Час отправки отчёта (по умолч. 9:00)

# ───────────────────────────────────────────
# Файл для хранения KPI (сохраняется прямо на сервере)
# ───────────────────────────────────────────
KPI_FILE = "kpi.json"

def load_kpi():
    """Загружает сохранённые KPI из файла."""
    if os.path.exists(KPI_FILE):
        with open(KPI_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_kpi(data: dict):
    """Сохраняет KPI в файл."""
    with open(KPI_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

# ───────────────────────────────────────────
# Работа с VK Ads API
# ───────────────────────────────────────────

def get_vk_token() -> str:
    """Получает токен доступа к VK Ads API."""
    resp = requests.post(
        "https://ads.vk.com/api/v2/oauth2/token.json",
        data={
            "grant_type":    "client_credentials",
            "client_id":     VK_CLIENT_ID,
            "client_secret": VK_CLIENT_SECRET,
            "permanent":     "true",
        }
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def get_campaigns(token: str) -> list:
    """Возвращает список всех кампаний из рекламного кабинета."""
    headers = {"Authorization": f"Bearer {token}"}
    all_items = []
    offset = 0
    limit = 50
    while True:
        resp = requests.get(
            "https://ads.vk.com/api/v2/ad_plans.json",
            headers=headers,
            params={"offset": offset, "limit": limit}
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items", [])
        all_items.extend(items)
        if len(items) < limit:
            break
        offset += limit
    return all_items


def get_campaign_stats(token: str, campaign_id: int, date: str) -> dict:
    """
    Возвращает статистику по кампании за конкретный день.
    date — строка формата YYYY-MM-DD
    """
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.get(
        "https://ads.vk.com/api/v2/statistics/ad_plans/day.json",
        headers=headers,
        params={
            "ids":       campaign_id,
            "date_from": date,
            "date_to":   date,
        }
    )
    resp.raise_for_status()
    data = resp.json()

    # Достаём нужные поля из ответа API
    items = data.get("items", [])
    if not items:
        return {}

    rows = items[0].get("rows", [])
    if not rows:
        return {}

    row = rows[0]
    spent   = float(row.get("spent",   {}).get("value", 0))
    reach   = int(  row.get("reach",   {}).get("value", 0))
    clicks  = int(  row.get("clicks",  {}).get("value", 0))
    joins   = int(  row.get("joinings",{}).get("value", 0))  # подписчики
    shows   = int(  row.get("shows",   {}).get("value", 0))  # показы

    ctr = (clicks / shows  * 100) if shows  > 0 else 0.0
    cpm = (spent  / shows  * 1000) if shows  > 0 else 0.0
    cpc = (spent  / clicks)        if clicks > 0 else 0.0
    cpf = (spent  / joins)         if joins  > 0 else 0.0

    return {
        "spent":  spent,
        "reach":  reach,
        "clicks": clicks,
        "joins":  joins,
        "shows":  shows,
        "ctr":    round(ctr, 2),
        "cpm":    round(cpm, 2),
        "cpc":    round(cpc, 2),
        "cpf":    round(cpf, 2),
    }


# ───────────────────────────────────────────
# Формирование текста отчёта
# ───────────────────────────────────────────

def format_plan_fact(label: str, fact, plan, unit: str = "", lower_is_better: bool = False) -> str:
    """Форматирует одну строку план/факт с индикатором выполнения."""
    if plan and plan > 0:
        pct = fact / plan * 100
        if lower_is_better:
            icon = "✅" if fact <= plan else "🔴"
        else:
            icon = "✅" if pct >= 90 else ("⚠️" if pct >= 70 else "🔴")
        bar = f"{pct:.0f}%"
    else:
        icon = "—"
        bar  = "KPI не задан"

    fact_str = f"{fact:,.2f}{unit}" if isinstance(fact, float) else f"{fact:,}{unit}"
    plan_str = f"{plan:,.2f}{unit}" if plan and isinstance(plan, float) else (f"{plan:,}{unit}" if plan else "—")

    return f"{icon} {label}\n   Факт: {fact_str}  |  План: {plan_str}  |  {bar}\n"


def build_report(stats: dict, kpi: dict, campaign_name: str, date: str) -> str:
    """Собирает полный текст ежедневного отчёта."""
    lines = [
        f"📊 <b>Отчёт за {date}</b>",
        f"📌 Кампания: <i>{campaign_name}</i>\n",
    ]

    lines.append(format_plan_fact(
        "💰 Бюджет (₽)",
        stats.get("spent", 0),
        kpi.get("spent"),
        unit="₽",
        lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "👁 Охват",
        stats.get("reach", 0),
        kpi.get("reach")
    ))
    lines.append(format_plan_fact(
        "🖱 Клики",
        stats.get("clicks", 0),
        kpi.get("clicks")
    ))
    lines.append(format_plan_fact(
        "📈 CTR (%)",
        stats.get("ctr", 0),
        kpi.get("ctr"),
        unit="%"
    ))
    lines.append(format_plan_fact(
        "📣 CPM (₽ за 1000 показов)",
        stats.get("cpm", 0),
        kpi.get("cpm"),
        unit="₽",
        lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "🖱 CPC (₽ за клик)",
        stats.get("cpc", 0),
        kpi.get("cpc"),
        unit="₽",
        lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "👥 CPF (₽ за подписчика)",
        stats.get("cpf", 0),
        kpi.get("cpf"),
        unit="₽",
        lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "➕ Подписчики",
        stats.get("joins", 0),
        kpi.get("joins")
    ))

    lines.append("\n<i>✅ выполнено  ⚠️ почти  🔴 не выполнено</i>")
    return "\n".join(lines)


# ───────────────────────────────────────────
# Команды Telegram бота
# ───────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Команда /start — приветствие и список команд."""
    text = (
        "👋 <b>Привет! Я бот для отчётов VK Рекламы.</b>\n\n"
        "Доступные команды:\n"
        "/campaigns — показать список кампаний\n"
        "/setkpi — задать KPI для отчётов\n"
        "/report — получить отчёт прямо сейчас\n"
        "/kpi — посмотреть текущие KPI\n"
        "/myid — узнать ваш Telegram ID"
    )
    await update.message.reply_html(text)


async def cmd_myid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Команда /myid — показывает chat_id пользователя."""
    await update.message.reply_text(f"Ваш Telegram ID: {update.effective_chat.id}")


async def cmd_campaigns(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Команда /campaigns — список всех кампаний с их ID."""
    await update.message.reply_text("⏳ Загружаю список кампаний...")
    try:
        token = get_vk_token()
        campaigns = get_campaigns(token)
        if not campaigns:
            await update.message.reply_text("Кампаний не найдено.")
            return
        lines = ["📋 <b>Ваши кампании:</b>\n"]
        for c in campaigns:
            lines.append(f"• ID: <code>{c['id']}</code> — {c.get('name', 'без названия')}")
        lines.append("\nID нужен для команды /setkpi")
        await update.message.reply_html("\n".join(lines))
    except Exception as e:
        logger.error(f"Ошибка при получении кампаний: {e}")
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def cmd_setkpi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """
    Команда /setkpi — задать KPI для кампании.

    Формат:
    /setkpi <ID кампании> <название метрики> <значение плана>

    Примеры:
    /setkpi 123456 spent 5000
    /setkpi 123456 cpf 50
    /setkpi 123456 joins 100
    """
    args = ctx.args
    if len(args) < 3:
        help_text = (
            "📝 <b>Как задать KPI:</b>\n\n"
            "<code>/setkpi ID_кампании метрика значение</code>\n\n"
            "Доступные метрики:\n"
            "• <code>spent</code> — дневной бюджет (₽)\n"
            "• <code>reach</code> — охват\n"
            "• <code>clicks</code> — клики\n"
            "• <code>ctr</code> — CTR (%)\n"
            "• <code>cpm</code> — CPM (₽)\n"
            "• <code>cpc</code> — CPC (₽)\n"
            "• <code>cpf</code> — CPF (₽ за подписчика)\n"
            "• <code>joins</code> — количество подписчиков\n\n"
            "Примеры:\n"
            "<code>/setkpi 123456 spent 5000</code>\n"
            "<code>/setkpi 123456 cpf 50</code>"
        )
        await update.message.reply_html(help_text)
        return

    campaign_id = args[0]
    metric      = args[1].lower()
    try:
        value = float(args[2])
    except ValueError:
        await update.message.reply_text("❌ Значение должно быть числом. Например: /setkpi 123456 cpf 50")
        return

    valid_metrics = {"spent", "reach", "clicks", "ctr", "cpm", "cpc", "cpf", "joins"}
    if metric not in valid_metrics:
        await update.message.reply_text(f"❌ Неизвестная метрика «{metric}». Используйте: {', '.join(valid_metrics)}")
        return

    kpi_data = load_kpi()
    if campaign_id not in kpi_data:
        kpi_data[campaign_id] = {}
    kpi_data[campaign_id][metric] = value
    save_kpi(kpi_data)

    await update.message.reply_html(
        f"✅ KPI сохранён!\n"
        f"Кампания: <code>{campaign_id}</code>\n"
        f"Метрика: <b>{metric}</b> = {value}"
    )


async def cmd_kpi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Команда /kpi — показывает все сохранённые KPI."""
    kpi_data = load_kpi()
    if not kpi_data:
        await update.message.reply_text("KPI ещё не заданы. Используйте /setkpi")
        return
    lines = ["📋 <b>Текущие KPI:</b>\n"]
    for campaign_id, metrics in kpi_data.items():
        lines.append(f"<b>Кампания {campaign_id}:</b>")
        for metric, value in metrics.items():
            lines.append(f"  • {metric}: {value}")
        lines.append("")
    await update.message.reply_html("\n".join(lines))


async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Команда /report — немедленный отчёт за вчера по всем кампаниям с KPI."""
    kpi_data = load_kpi()
    if not kpi_data:
        await update.message.reply_text("❌ KPI не заданы. Сначала выполните /setkpi")
        return

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    await update.message.reply_text(f"⏳ Загружаю данные за {yesterday}...")

    try:
        token     = get_vk_token()
        campaigns = get_campaigns(token)
        camp_map  = {str(c["id"]): c.get("name", "Без названия") for c in campaigns}

        for campaign_id, kpi in kpi_data.items():
            name  = camp_map.get(campaign_id, f"Кампания {campaign_id}")
            stats = get_campaign_stats(token, int(campaign_id), yesterday)
            if not stats:
                await update.message.reply_text(f"Нет данных по кампании {name} за {yesterday}")
                continue
            report = build_report(stats, kpi, name, yesterday)
            await update.message.reply_html(report)

    except Exception as e:
        logger.error(f"Ошибка при формировании отчёта: {e}")
        await update.message.reply_text(f"❌ Ошибка при получении данных: {e}")


# ───────────────────────────────────────────
# Автоматическая ежедневная рассылка
# ───────────────────────────────────────────

async def send_daily_report(app):
    """Отправляет автоматический отчёт каждый день в заданное время."""
    kpi_data = load_kpi()
    if not kpi_data:
        logger.info("KPI не заданы — автоотчёт пропущен")
        return

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        token     = get_vk_token()
        campaigns = get_campaigns(token)
        camp_map  = {str(c["id"]): c.get("name", "Без названия") for c in campaigns}

        for campaign_id, kpi in kpi_data.items():
            name  = camp_map.get(campaign_id, f"Кампания {campaign_id}")
            stats = get_campaign_stats(token, int(campaign_id), yesterday)
            if not stats:
                continue
            report = build_report(stats, kpi, name, yesterday)
            await app.bot.send_message(
                chat_id=CHAT_ID,
                text=report,
                parse_mode="HTML"
            )
    except Exception as e:
        logger.error(f"Ошибка автоотчёта: {e}")
        await app.bot.send_message(
            chat_id=CHAT_ID,
            text=f"❌ Не удалось получить данные из VK Рекламы:\n{e}"
        )


# ───────────────────────────────────────────
# Запуск бота
# ───────────────────────────────────────────

def main():
    app = Application.builder().token(TG_TOKEN).build()

    # Регистрируем команды
    app.add_handler(CommandHandler("start",     cmd_start))
    app.add_handler(CommandHandler("myid",      cmd_myid))
    app.add_handler(CommandHandler("campaigns", cmd_campaigns))
    app.add_handler(CommandHandler("setkpi",    cmd_setkpi))
    app.add_handler(CommandHandler("kpi",       cmd_kpi))
    app.add_handler(CommandHandler("report",    cmd_report))

    # Планировщик ежедневных отчётов
    scheduler = AsyncIOScheduler(timezone="Europe/Moscow")
    scheduler.add_job(
        send_daily_report,
        trigger="cron",
        hour=REPORT_HOUR,
        minute=0,
        args=[app]
    )
    scheduler.start()
    logger.info(f"Бот запущен. Автоотчёт каждый день в {REPORT_HOUR}:00 МСК")

    app.run_polling()


if __name__ == "__main__":
    main()
