import os
import json
import logging
import requests
from datetime import datetime, timedelta
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ───────────────────────────────────────────
# Настройка логов
# ───────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# ───────────────────────────────────────────
# Секретные ключи — берутся из переменных окружения
# ───────────────────────────────────────────
TG_TOKEN         = os.environ["TG_TOKEN"]
VK_CLIENT_ID     = os.environ["VK_CLIENT_ID"]
VK_CLIENT_SECRET = os.environ["VK_CLIENT_SECRET"]
CHAT_ID          = os.environ["CHAT_ID"]
REPORT_HOUR      = int(os.environ.get("REPORT_HOUR", "9"))

# ───────────────────────────────────────────
# Хранилище KPI
# ───────────────────────────────────────────
KPI_FILE = "kpi.json"

def load_kpi():
    if os.path.exists(KPI_FILE):
        with open(KPI_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_kpi(data: dict):
    with open(KPI_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

# ───────────────────────────────────────────
# VK Ads API
# ───────────────────────────────────────────
VK_TOKEN_FILE = "vk_token.json"

def get_vk_token() -> str:
    """Возвращает токен из кеша. Если кеша нет — запрашивает новый."""
    if os.path.exists(VK_TOKEN_FILE):
        with open(VK_TOKEN_FILE, "r") as f:
            data = json.load(f)
            if data.get("access_token"):
                return data["access_token"]
    resp = requests.post(
        "https://ads.vk.com/api/v2/oauth2/token.json",
        data={
            "grant_type":    "client_credentials",
            "client_id":     VK_CLIENT_ID,
            "client_secret": VK_CLIENT_SECRET,
            "permanent":     "true",
        }
    )
    if not resp.ok:
        raise RuntimeError(f"VK API {resp.status_code}: {resp.text[:500]}")
    token_data = resp.json()
    with open(VK_TOKEN_FILE, "w") as f:
        json.dump(token_data, f)
    return token_data["access_token"]


def get_campaigns(token: str) -> list:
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


def parse_base(base: dict) -> dict:
    """
    Парсит блок "base" из строки статистики VK Ads API.
    Структура ответа: row["base"]["shows"], row["base"]["clicks"] и т.д.
    Числовые поля spent/cpm/cpc/cpa приходят как строки — конвертируем.
    Подписки хранятся в vk.result для кампаний на вступление в сообщество.
    """
    shows  = int(  base.get("shows",  0))
    clicks = int(  base.get("clicks", 0))
    spent  = float(base.get("spent",  0))
    ctr    = float(base.get("ctr",    0))

    # Подписки — в блоке vk.result (для кампаний на вступление в сообщество)
    vk_block = base.get("vk", {})
    joins  = int(vk_block.get("result", 0))

    # Пересчитываем метрики сами — точнее чем брать из API
    cpm = round(spent / shows  * 1000 if shows  > 0 else 0, 2)
    cpc = round(spent / clicks         if clicks > 0 else 0, 2)
    cpf = round(spent / joins          if joins  > 0 else 0, 2)
    ctr = round(ctr * 100 if ctr < 1 else ctr, 2)  # API отдаёт CTR как долю (0.65), переводим в %

    return {
        "spent":  spent,
        "shows":  shows,
        "clicks": clicks,
        "joins":  joins,
        "ctr":    ctr,
        "cpm":    cpm,
        "cpc":    cpc,
        "cpf":    cpf,
    }


def get_campaign_stats(token: str, campaign_id: int, date: str) -> dict:
    """
    Возвращает статистику по конкретной кампании за день.
    API возвращает ВСЕ кампании — фильтруем по ID.
    """
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.get(
        "https://ads.vk.com/api/v2/statistics/ad_plans/day.json",
        headers=headers,
        params={"ids": campaign_id, "date_from": date, "date_to": date}
    )
    resp.raise_for_status()
    data  = resp.json()
    items = data.get("items", [])

    # Ищем нашу кампанию по ID среди всех возвращённых
    for item in items:
        if str(item.get("id")) == str(campaign_id):
            rows = item.get("rows", [])
            if rows:
                return parse_base(rows[0].get("base", {}))
            # Если rows пусты — берём total
            total = item.get("total", {}).get("base", {})
            if total:
                return parse_base(total)

    return {}


# ───────────────────────────────────────────
# Формирование отчёта
# ───────────────────────────────────────────

def format_plan_fact(label: str, fact, plan, unit: str = "", lower_is_better: bool = False) -> str:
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
    plan_str = (
        f"{plan:,.2f}{unit}" if plan and isinstance(plan, float)
        else (f"{plan:,}{unit}" if plan else "—")
    )
    return f"{icon} {label}\n   Факт: {fact_str}  |  План: {plan_str}  |  {bar}\n"


def build_report(stats: dict, kpi: dict, campaign_name: str, date: str) -> str:
    lines = [
        f"📊 <b>Отчёт за {date}</b>",
        f"📌 Кампания: <i>{campaign_name}</i>\n",
    ]
    lines.append(format_plan_fact(
        "💰 Бюджет (₽)",
        stats.get("spent", 0), kpi.get("spent"),
        unit="₽", lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "🖥 Показы",
        stats.get("shows", 0), kpi.get("shows")
    ))
    lines.append(format_plan_fact(
        "🖱 Клики",
        stats.get("clicks", 0), kpi.get("clicks")
    ))
    lines.append(format_plan_fact(
        "📈 CTR (%)",
        stats.get("ctr", 0), kpi.get("ctr"), unit="%"
    ))
    lines.append(format_plan_fact(
        "📣 CPM (₽ за 1000 показов)",
        stats.get("cpm", 0), kpi.get("cpm"),
        unit="₽", lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "🖱 CPC (₽ за клик)",
        stats.get("cpc", 0), kpi.get("cpc"),
        unit="₽", lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "👥 CPF (₽ за подписку)",
        stats.get("cpf", 0), kpi.get("cpf"),
        unit="₽", lower_is_better=True
    ))
    lines.append(format_plan_fact(
        "➕ Подписки",
        stats.get("joins", 0), kpi.get("joins")
    ))
    lines.append("\n<i>✅ выполнено  ⚠️ почти  🔴 не выполнено</i>")
    return "\n".join(lines)


# ───────────────────────────────────────────
# Команды бота
# ───────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 <b>Привет! Я бот для отчётов VK Рекламы.</b>\n\n"
        "Доступные команды:\n"
        "/campaigns — список кампаний\n"
        "/stats — статистика за любую дату\n"
        "/setkpi — задать KPI\n"
        "/report — отчёт план/факт за вчера\n"
        "/kpi — текущие KPI\n"
        "/rawstats — сырой ответ API (для отладки)\n"
        "/myid — ваш Telegram ID"
    )
    await update.message.reply_html(text)


async def cmd_myid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Ваш Telegram ID: {update.effective_chat.id}")


async def cmd_rawstats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Показывает сырой ответ VK API для отладки."""
    args = ctx.args
    if not args:
        await update.message.reply_text(
            "Использование:\n/rawstats ID_кампании ДАТА\n\n"
            "Пример:\n/rawstats 123456 2026-03-23"
        )
        return
    campaign_id = args[0]
    date = args[1] if len(args) > 1 else (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    await update.message.reply_text(f"⏳ Запрашиваю сырые данные за {date}...")
    try:
        token   = get_vk_token()
        headers = {"Authorization": f"Bearer {token}"}
        resp = requests.get(
            "https://ads.vk.com/api/v2/statistics/ad_plans/day.json",
            headers=headers,
            params={"ids": campaign_id, "date_from": date, "date_to": date}
        )
        try:
            pretty = json.dumps(resp.json(), ensure_ascii=False, indent=2)
        except Exception:
            pretty = resp.text
        chunks = [pretty[i:i+3800] for i in range(0, len(pretty), 3800)]
        for i, chunk in enumerate(chunks[:3]):
            await update.message.reply_text(f"Статус: {resp.status_code} | Часть {i+1}:\n\n{chunk}")
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def cmd_campaigns(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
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
        lines.append("\nID нужен для команд /setkpi и /stats")
        await update.message.reply_html("\n".join(lines))
    except Exception as e:
        logger.error(f"Ошибка при получении кампаний: {e}")
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def cmd_setkpi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = ctx.args
    if len(args) < 3:
        help_text = (
            "📝 <b>Как задать KPI:</b>\n\n"
            "<code>/setkpi ID_кампании метрика значение</code>\n\n"
            "Доступные метрики:\n"
            "• <code>spent</code>  — дневной бюджет (₽)\n"
            "• <code>shows</code>  — показы\n"
            "• <code>clicks</code> — клики\n"
            "• <code>ctr</code>    — CTR (%)\n"
            "• <code>cpm</code>    — CPM (₽)\n"
            "• <code>cpc</code>    — CPC (₽)\n"
            "• <code>cpf</code>    — CPF (₽ за подписку)\n"
            "• <code>joins</code>  — подписки\n\n"
            "Примеры:\n"
            "<code>/setkpi 123456 spent 5000</code>\n"
            "<code>/setkpi 123456 shows 1500</code>\n"
            "<code>/setkpi 123456 cpf 150</code>"
        )
        await update.message.reply_html(help_text)
        return

    campaign_id = args[0]
    metric      = args[1].lower()
    try:
        value = float(args[2])
    except ValueError:
        await update.message.reply_text("❌ Значение должно быть числом.")
        return

    valid_metrics = {"spent", "shows", "clicks", "ctr", "cpm", "cpc", "cpf", "joins"}
    if metric not in valid_metrics:
        await update.message.reply_text(
            f"❌ Неизвестная метрика «{metric}».\n"
            f"Доступные: {', '.join(sorted(valid_metrics))}"
        )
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


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = ctx.args
    if not args:
        await update.message.reply_html(
            "📅 <b>Статистика за любую дату</b>\n\n"
            "Форматы:\n"
            "<code>/stats ID</code> — за вчера\n"
            "<code>/stats ID 2026-03-01</code> — за конкретный день\n"
            "<code>/stats ID 2026-03-01 2026-03-20</code> — за период\n\n"
            "ID кампании: /campaigns"
        )
        return

    campaign_id = args[0]
    yesterday   = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    date_from   = args[1] if len(args) >= 2 else yesterday
    date_to     = args[2] if len(args) >= 3 else date_from
    period_label = f"за {date_from}" if date_from == date_to else f"за период {date_from} — {date_to}"

    for d in [date_from, date_to]:
        try:
            datetime.strptime(d, "%Y-%m-%d")
        except ValueError:
            await update.message.reply_text(
                f"❌ Неверный формат даты: {d}\nИспользуйте: ГГГГ-ММ-ДД, например 2026-03-15"
            )
            return

    await update.message.reply_text(f"⏳ Загружаю статистику {period_label}...")
    try:
        token     = get_vk_token()
        campaigns = get_campaigns(token)
        camp_map  = {str(c["id"]): c.get("name", "Без названия") for c in campaigns}
        camp_name = camp_map.get(campaign_id, f"Кампания {campaign_id}")
        headers   = {"Authorization": f"Bearer {token}"}

        resp = requests.get(
            "https://ads.vk.com/api/v2/statistics/ad_plans/day.json",
            headers=headers,
            params={"ids": campaign_id, "date_from": date_from, "date_to": date_to}
        )
        resp.raise_for_status()
        items = resp.json().get("items", [])

        # Находим нужную кампанию по ID
        camp_item = next((i for i in items if str(i.get("id")) == str(campaign_id)), None)
        if not camp_item:
            await update.message.reply_text(f"📭 Нет данных по кампании {camp_name} {period_label}.")
            return

        rows = camp_item.get("rows", [])
        if not rows:
            await update.message.reply_text(f"📭 Нет данных по кампании {camp_name} {period_label}.")
            return

        # Суммируем все дни периода
        totals = {"spent": 0.0, "shows": 0, "clicks": 0, "joins": 0}
        for row in rows:
            parsed = parse_base(row.get("base", {}))
            totals["spent"]  += parsed["spent"]
            totals["shows"]  += parsed["shows"]
            totals["clicks"] += parsed["clicks"]
            totals["joins"]  += parsed["joins"]

        s, sh, cl, j = totals["spent"], totals["shows"], totals["clicks"], totals["joins"]
        ctr  = round(cl / sh  * 100  if sh  > 0 else 0, 2)
        cpm  = round(s  / sh  * 1000 if sh  > 0 else 0, 2)
        cpc  = round(s  / cl          if cl  > 0 else 0, 2)
        cpf  = round(s  / j           if j   > 0 else 0, 2)
        days = len(rows)

        if date_from == date_to:
            kpi   = load_kpi().get(campaign_id, {})
            stats = {"spent": s, "shows": sh, "clicks": cl, "joins": j,
                     "ctr": ctr, "cpm": cpm, "cpc": cpc, "cpf": cpf}
            await update.message.reply_html(build_report(stats, kpi, camp_name, date_from))
        else:
            lines = [
                f"📊 <b>Статистика {period_label}</b>",
                f"📌 Кампания: <i>{camp_name}</i>",
                f"📆 Дней в периоде: {days}\n",
                f"💰 Потрачено: <b>{s:,.2f} ₽</b>  (в среднем {s/days:,.2f} ₽/день)",
                f"🖥 Показы:    <b>{sh:,}</b>",
                f"🖱 Клики:     <b>{cl:,}</b>",
                f"➕ Подписки:  <b>{j:,}</b>\n",
                f"📈 CTR: <b>{ctr}%</b>  |  CPM: <b>{cpm} ₽</b>",
                f"🖱 CPC: <b>{cpc} ₽</b>  |  CPF: <b>{cpf} ₽</b>",
            ]
            await update.message.reply_html("\n".join(lines))

    except Exception as e:
        logger.error(f"Ошибка /stats: {e}")
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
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
            await update.message.reply_html(build_report(stats, kpi, name, yesterday))

    except Exception as e:
        logger.error(f"Ошибка /report: {e}")
        await update.message.reply_text(f"❌ Ошибка: {e}")


async def cmd_deletetoken(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Удаляю все токены...")
    try:
        if os.path.exists("vk_token.json"):
            os.remove("vk_token.json")
        resp = requests.post(
            "https://ads.vk.com/api/v2/oauth2/token/delete.json",
            data={"client_id": VK_CLIENT_ID, "client_secret": VK_CLIENT_SECRET}
        )
        await update.message.reply_text(f"Статус: {resp.status_code}\nОтвет: {resp.text[:300]}")
        if resp.status_code == 200:
            await update.message.reply_text("✅ Токены удалены! Напишите /campaigns")
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")


# ───────────────────────────────────────────
# Автоматический ежедневный отчёт
# ───────────────────────────────────────────

async def send_daily_report(app):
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
            await app.bot.send_message(
                chat_id=CHAT_ID,
                text=build_report(stats, kpi, name, yesterday),
                parse_mode="HTML"
            )
    except Exception as e:
        logger.error(f"Ошибка автоотчёта: {e}")
        await app.bot.send_message(
            chat_id=CHAT_ID,
            text=f"❌ Не удалось получить данные из VK Рекламы:\n{e}"
        )


# ───────────────────────────────────────────
# Запуск
# ───────────────────────────────────────────

def main():
    app = Application.builder().token(TG_TOKEN).build()

    app.add_handler(CommandHandler("start",       cmd_start))
    app.add_handler(CommandHandler("myid",        cmd_myid))
    app.add_handler(CommandHandler("campaigns",   cmd_campaigns))
    app.add_handler(CommandHandler("rawstats",    cmd_rawstats))
    app.add_handler(CommandHandler("stats",       cmd_stats))
    app.add_handler(CommandHandler("setkpi",      cmd_setkpi))
    app.add_handler(CommandHandler("kpi",         cmd_kpi))
    app.add_handler(CommandHandler("report",      cmd_report))
    app.add_handler(CommandHandler("deletetoken", cmd_deletetoken))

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
