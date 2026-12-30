import hashlib, hmac, json, logging, os, time
from urllib.parse import parse_qsl
from aiohttp import web
from aiogram.types import MenuButtonWebApp, WebAppInfo, BufferedInputFile, User

HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kabinet.html")

def check_init_data(init_data, token):
    """Telegram imzosini tekshiradi: boshqa odamning kabinetini ochib bo'lmaydi."""
    data = dict(parse_qsl(init_data))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, got) or time.time() - int(data.get("auth_date", 0)) > 86400:
        return None
    return json.loads(data["user"])

async def start_kabinet(m):
    url = os.getenv("WEBAPP_URL", "").strip()
    if not url:
        logging.warning("WEBAPP_URL yo'q - kabinet o'chiq")
        return
    me = await m.bot.get_me()
    busy = set()  # ikki marta bosishdan himoya
    q = lambda sql, *a: m.cursor.execute(sql, a).fetchall()
    fail = lambda text: web.json_response({"error": text}, status=400)

    def api(fn, need_sub=True):
        async def handler(request):
            u = check_init_data(request.headers.get("X-Init-Data", ""), m.BOT_TOKEN)
            if not u:
                return web.json_response({"error": "Kabinetni bot ichidan qayta oching"}, status=401)
            user = User(id=u["id"], is_bot=False, first_name=u.get("first_name", "-"),
                        last_name=u.get("last_name"), username=u.get("username"))
            if need_sub and not await m.is_subscribed(user.id):
                return fail("Avval botdagi kanalga obuna bo'ling")
            if not m.db_get_user(user.id):
                return fail("Avval botda /start bosing")
            if request.method == "POST":
                if user.id in busy:
                    return fail("Oldingi amal tugashini kuting")
                busy.add(user.id)
            try:
                return await fn(request, user)
            finally:
                if request.method == "POST":
                    busy.discard(user.id)
        return handler

    async def context(user, **data):
        state = m.dp.fsm.get_context(bot=m.bot, chat_id=user.id, user_id=user.id)
        await state.clear()
        await state.update_data(**data)
        return state

    async def info(request, user):
        uid = user.id
        t = m.get_tariff_status(uid)
        labels = lambda d: [v for k, v in d.items() if not k.endswith("custom")]
        return web.json_response({
            "name": user.first_name, "id": uid, "balance": m.db_get_user(uid)[0],
            "tariff": t["tariff"], "phase": t["phase"], "songs": t["songs_left"],
            "cooldown": not t["cooldown_ok"], "bonusToday": t["bonus_available_today"],
            "invited": q("SELECT COUNT(*) FROM referrals WHERE referrer_id=? AND paid=1", uid)[0][0],
            "bonus": m.REF_BONUS, "topBonus": m.REF_TOPUP_BONUS, "short": m.SONG_PRICE_SHORT, "full": m.SONG_PRICE_FULL,
            "plus": [m.PLUS_PRICE, m.PLUS_SONGS, m.PLUS_DURATION_DAYS],
            "pro": [m.PRO_PRICE, m.PRO_SONGS, m.PRO_DURATION_DAYS],
            "card": m.CARD_NUMBER, "bot": me.username, "admin": m.ADMIN_USERNAME.lstrip("@"),
            "topics": labels(m.TOPIC_LABELS), "voices": labels(m.VOICE_LABELS), "genres": labels(m.GENRE_LABELS),
            "orders": q("SELECT topic, genre, song_type, created_at FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 20", uid),
            "history": q("SELECT amount, status, created_at FROM deposits WHERE user_id=? ORDER BY id DESC LIMIT 10", uid),
            "samples": q("SELECT id, title, description FROM samples"),
        })

    async def receipt(request, user):
        form = await request.post()
        amount, photo = str(form.get("amount", "")), form.get("photo")
        if not amount.isdigit() or int(amount) < m.SONG_PRICE_SHORT:
            return fail(f"Minimal summa {m.SONG_PRICE_SHORT:,} so'm")
        if not hasattr(photo, "file"):
            return fail("Chek rasmini tanlang")
        last = lambda: (q("SELECT id, status FROM deposits WHERE user_id=? ORDER BY id DESC LIMIT 1", user.id) or [(0, "")])[0]
        before = last()[0]
        try:
            sent = await m.bot.send_photo(user.id, BufferedInputFile(photo.file.read(), "chek.jpg"), caption="Kabinetdan yuborilgan chek")
        except Exception:
            return fail("Rasm yuborilmadi. Boshqa rasm tanlang")
        # botdagi tekshiruvning o'zi ishlaydi
        message = sent.model_copy(update={"from_user": user}).as_(m.bot)
        await m.process_receipt(message, await context(user, deposit_amount=int(amount)))
        new_id, status = last()
        text = {"accepted": "Chek tasdiqlandi", "pending": "Chek adminga yuborildi"}.get(status) if new_id != before else None
        return web.json_response({"message": text or "Chek qabul qilinmadi. Sababi botdagi xabarda"})

    async def order(request, user):
        d = await request.json()
        t = m.get_tariff_status(user.id)
        topic, text = str(d.get("topic", "")).strip()[:300], str(d.get("text", "")).strip()[:2500]
        voice, genre = str(d.get("voice", ""))[:50], str(d.get("genre", ""))[:50]
        if not topic or (not text and "Instrumental" not in voice):
            return fail("Mavzu va matnni to'ldiring")
        data = dict(topic_label=topic, topic_text=topic, voice_label=voice, genre_label=genre, song_text=text)
        if t["phase"] == "bonus":
            data.update(use_tariff=t["tariff"], use_bonus=True)
        elif t["phase"] == "active" and t["cooldown_ok"]:
            data.update(use_tariff=t["tariff"], use_bonus=False)
        else:
            full = d.get("full") and t["phase"] != "active"
            data.update(use_tariff=None, song_type="3 daqiqalik" if full else "1-2 daqiqalik",
                        song_price=m.SONG_PRICE_FULL if full else m.SONG_PRICE_SHORT)
        count = lambda: q("SELECT COUNT(*) FROM orders WHERE user_id=?", user.id)[0][0]
        before = count()
        note = await m.bot.send_message(user.id, "Kabinetdan buyurtma:")
        await m.finalize_song_order(note, await context(user, **data), user_override=user)
        if count() == before:
            return fail("Buyurtma qabul qilinmadi. Sababi botdagi xabarda")
        return web.json_response({"message": "Buyurtma qabul qilindi. 24 soat ichida yuboriladi"})

    async def lyrics(request, user):
        d = await request.json()
        if m.db_get_user(user.id)[0] < m.SONG_PRICE_SHORT and m.get_tariff_status(user.id)["phase"] == "none":
            return fail("Avval balansni to'ldiring")
        text = await m.generate_song_lyrics(*(str(d.get(k, ""))[:300] for k in ("topic", "voice", "genre", "topic")))
        if text.startswith("Matnni AI yoza olmadi"):
            return fail(text)
        return web.json_response({"text": text})

    async def tariff(request, user):
        name = (await request.json()).get("name")
        if name not in ("plus", "pro"):
            return fail("Tarif topilmadi")
        price = m.PLUS_PRICE if name == "plus" else m.PRO_PRICE
        if m.get_tariff_status(user.id)["phase"] in ("active", "bonus"):
            return fail("Sizda allaqachon faol tarif bor")
        if m.db_get_user(user.id)[0] < price:
            return fail("Balans yetarli emas")
        m.db_deduct_balance(user.id, price)
        m.db_activate_tariff(user.id, name)
        return web.json_response({"message": "Tarif faollashtirildi"})

    async def ask(request, user):
        question = str((await request.json()).get("q", "")).strip()[:600]
        if not question:
            return fail("Savol yozing")
        answer, reason = await m.ask_ai_assistant(question)
        if reason:
            await m.safe_send_message(m.ADMIN_ID, f"AI yordamchi: muammo\nID: {user.id}\nSavol: {question}\nSabab: {reason}")
        return web.json_response({"text": answer})

    async def sample(request, user):
        rows = q("SELECT file_id FROM samples WHERE id=?", request.query.get("id"))
        if not rows or not rows[0][0]:
            return fail("Audio yo'q")
        buf = await m.bot.download(rows[0][0])
        return web.Response(body=buf.getvalue(), content_type="audio/mpeg")

    async def page(request):
        return web.FileResponse(HTML)

    app = web.Application(client_max_size=10 * 1024 * 1024)
    app.router.add_get("/", page)
    app.router.add_get("/api/me", api(info, need_sub=False))
    app.router.add_get("/api/sample", api(sample))
    for name, fn in (("receipt", receipt), ("order", order), ("lyrics", lyrics), ("tariff", tariff), ("ask", ask)):
        app.router.add_post("/api/" + name, api(fn))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()
    await m.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Kabinet", web_app=WebAppInfo(url=url)))
