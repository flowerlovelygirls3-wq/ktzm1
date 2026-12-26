import telebot
from telebot import types
import json
import os
import random
import string
import uuid
import requests
from datetime import datetime
import pytz
import urllib3
import time
import re
import traceback
import html
import shutil
import threading

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- Configuration ---
API_TOKEN = "8684402273:AAGM1H3ljAllicvHuoRyTBSuh7aN85hohrU"
ADMIN_IDS = {5432748871, 7413757844}  # both admins can manage the bot
ADMIN_ID = 7413757844  # primary admin (fallback for single-recipient notices)

def is_admin(uid):
    return uid in ADMIN_IDS

def notify_admins(text, **kwargs):
    """Send a notice to every admin; one failing admin does not block others."""
    for admin_id in ADMIN_IDS:
        try:
            bot.send_message(admin_id, text, **kwargs)
        except Exception as error:
            print(f"[admin] notice to {admin_id} failed: {error}")
bot = telebot.TeleBot(API_TOKEN, threaded=False)  # one update at a time: protects balance/stock data

_pending_next_step_chats = set()

def register_next_step(sent_message, handler, *args, **kwargs):
    """register_next_step_handler + remember the chat is mid-flow, so the
    ticket relay does not swallow inputs meant for another flow."""
    chat_id = sent_message.chat.id
    _pending_next_step_chats.add(chat_id)
    def _wrapped(message, _handler=handler, _args=args, _kwargs=kwargs):
        _pending_next_step_chats.discard(message.chat.id)
        return _handler(message, *_args, **_kwargs)
    return bot.register_next_step_handler(sent_message, _wrapped)

# --- Telegram group gate + purchase posts ---
# Fill these in on your own server, and add this bot to the group as ADMIN
# (needed to check members and to post purchases).
GROUP_USERNAME = "nikodigitalsalemanagement"   # group username WITHOUT @
GROUP_CHAT_ID = -1005626993924     # group chat id as a number (or "@groupusername")
PURCHASE_EMOJI_ID = "5447410659077661506"    # premium emoji shown beside purchase post lines

# --- Persistent data -------------------------------------------------------
# All bot data (balances, purchase history, stock, users, pending orders)
# lives in a "bot_data" folder NEXT TO this .py file, no matter which
# folder the bot is started from. Replacing/updating this .py file and
# re-running it does NOT erase the data. Never delete the bot_data folder.
# Optional: set BOT_DATA_DIR to keep data in a fixed place instead.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("BOT_DATA_DIR") or os.path.join(BASE_DIR, "bot_data")
os.makedirs(DATA_DIR, exist_ok=True)

_DATA_FILENAMES = {
    "PENDING_FILE": "formula_x_pending.json",
    "USAGE_FILE": "formula_x_usage.json",
    "STOCK_FILE": "formula_x_stock.json",
    "USERS_FILE": "formula_x_users.json",
    "HISTORY_FILE": "formula_x_history.json",
    "SETTINGS_FILE": "formula_x_settings.json",
    "KEYS_FILE": "formula_x_keys.json",
    "BALANCE_FILE": "formula_x_balances.json",
    "TICKETS_FILE": "formula_x_tickets.json",
}

def _migrate_legacy_data():
    """First run only: copy old formula_x_*.json files (beside the .py or in
    the start folder) into bot_data, so existing balances/history/stock
    carry over. Originals are left untouched as an extra backup."""
    for filename in _DATA_FILENAMES.values():
        target = os.path.join(DATA_DIR, filename)
        if os.path.exists(target):
            continue
        candidates = []
        for folder in {BASE_DIR, os.getcwd()}:
            path = os.path.join(folder, filename)
            if os.path.isfile(path) and os.path.abspath(path) != os.path.abspath(target):
                candidates.append(path)
        if candidates:
            newest = max(candidates, key=os.path.getmtime)
            try:
                shutil.copyfile(newest, target)
                print(f"[data] migrated {filename} -> {target}")
            except Exception as error:
                print(f"[data] could not migrate {filename}: {error}")

_migrate_legacy_data()

PENDING_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["PENDING_FILE"])
USAGE_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["USAGE_FILE"])
STOCK_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["STOCK_FILE"])
USERS_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["USERS_FILE"])
HISTORY_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["HISTORY_FILE"])
SETTINGS_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["SETTINGS_FILE"])
KEYS_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["KEYS_FILE"])
BALANCE_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["BALANCE_FILE"])
TICKETS_FILE = os.path.join(DATA_DIR, _DATA_FILENAMES["TICKETS_FILE"])
MAX_LIMIT_GB = 3000

# --- Database Management ---
_DB_LOCK = threading.RLock()

def _read_json_file(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def backup_db_file(file, label):
    """Copy a data file into bot_data/backups with a timestamp. Returns path or None."""
    if not os.path.isfile(file):
        return None
    backup_dir = os.path.join(DATA_DIR, "backups")
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{label}-{stamp}.json"
    target = os.path.join(backup_dir, name)
    counter = 1
    while os.path.exists(target):
        counter += 1
        target = os.path.join(backup_dir, f"{label}-{stamp}-{counter}.json")
    shutil.copyfile(file, target)
    return target

def save_db(file, data):
    """Atomic save: write a temp file, keep the previous good copy as .bak,
    then replace. A crash mid-save cannot wipe balances/history/stock."""
    with _DB_LOCK:
        os.makedirs(os.path.dirname(file) or ".", exist_ok=True)
        tmp_file = file + ".tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        if os.path.isfile(file):
            try:
                _read_json_file(file)  # only back up a valid previous copy
                shutil.copyfile(file, file + ".bak")
            except Exception:
                pass
        os.replace(tmp_file, file)

def load_db(file):
    """Load data; if the main file is damaged, restore the .bak copy instead
    of silently starting from empty."""
    with _DB_LOCK:
        if not os.path.exists(file):
            if os.path.isfile(file + ".bak"):
                try:
                    shutil.copyfile(file + ".bak", file)
                    print(f"[data] restored missing {os.path.basename(file)} from backup")
                except Exception:
                    return {}
            else:
                return {}
        try:
            return _read_json_file(file)
        except Exception:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            try:
                shutil.copyfile(file, f"{file}.corrupt-{stamp}")
            except Exception:
                pass
            if os.path.isfile(file + ".bak"):
                try:
                    data = _read_json_file(file + ".bak")
                    shutil.copyfile(file + ".bak", file)
                    print(f"[data] {os.path.basename(file)} was damaged; restored from .bak")
                    return data
                except Exception:
                    pass
            print(f"[data] WARNING: {os.path.basename(file)} is damaged and no valid backup exists")
            return {}

# --- Group membership gate ---
_member_cache = {}  # uid -> (is_member, checked_at)

def _group_username():
    name = str(GROUP_USERNAME).strip()
    name = re.sub(r"^https?://t\.me/", "", name)
    return name.lstrip("@").strip("/")

def _group_chat_id():
    value = GROUP_CHAT_ID
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    return value

def _group_configured():
    return ("PUT_" not in str(GROUP_USERNAME) and "PUT_" not in str(GROUP_CHAT_ID)
            and bool(_group_username()))

def is_group_member(uid, force=False):
    if is_admin(uid):
        return True
    if not _group_configured():
        return False
    now = time.time()
    cached = _member_cache.get(uid)
    if cached and not force and now - cached[1] < 300:
        return cached[0]
    try:
        member = bot.get_chat_member(_group_chat_id(), uid)
        status = getattr(member, "status", "")
        is_member = status in ("member", "administrator", "creator") or (
            status == "restricted" and getattr(member, "is_member", False))
    except Exception as error:
        print(f"[group] membership check failed for {uid}: {error}")
        is_member = False
    _member_cache[uid] = (is_member, now)
    return is_member

def check_access(uid):
    """Only group members (and the admin) may use bot features."""
    return is_group_member(uid)

def send_join_gate(chat_id, message_id=None, not_joined_yet=False):
    if not _group_configured():
        text = "⚠️ <b>Group မသတ်မှတ်ရသေးပါ။</b>\nAdmin ကို ဆက်သွယ်ပါ။"
        kb = {"inline_keyboard": []}
    else:
        text = "🔒 <b>Bot ကို အသုံးပြုရန် group အရင် join ပါ။</b>\n\n"
        if not_joined_yet:
            text += "❌ Group join ထားတာ မတွေ့သေးပါ။ Join ပြီးမှ Verify ကို ထပ်နှိပ်ပါ။\n\n"
        text += "1. <b>Join Group</b> ကို နှိပ်ပြီး group ဝင်ပါ။\n2. ပြီးရင် <b>Verify</b> ကို နှိပ်ပါ။"
        kb = {"inline_keyboard": [
            [{"text": "Join Group", "url": f"https://t.me/{_group_username()}"}],
            [{"text": "✅ Verify", "callback_data": "verify_join"}],
        ]}
    send_styled(chat_id, text, kb, message_id)

# --- Custom Settings & Stock Logic ---
def toggle_visibility(prod):
    db = load_db(SETTINGS_FILE)
    hidden = db.get("hidden_prods", [])
    # Clean up the old bug that stored "japan" instead of "japan_tiktok".
    if prod == "japan_tiktok" and "japan" in hidden:
        hidden.remove("japan")
        if "japan_tiktok" not in hidden:
            hidden.append("japan_tiktok")
        db["hidden_prods"] = hidden
        save_db(SETTINGS_FILE, db)
        return
    if prod in hidden: hidden.remove(prod)
    else: hidden.append(prod)
    db["hidden_prods"] = hidden
    save_db(SETTINGS_FILE, db)

def is_hidden(prod):
    hidden = load_db(SETTINGS_FILE).get("hidden_prods", [])
    if prod in hidden:
        return True
    # Old buggy toggle stored "japan"; treat it as japan_tiktok hidden.
    return prod == "japan_tiktok" and "japan" in hidden

def _visibility_key_for_callback(data):
    """Map a product callback to its visibility key, or None."""
    if data.startswith("prod_"):
        return data[5:]
    if data.startswith(("srv_out_", "plan_out_")):
        return "out"
    if data.startswith(("srv_hid_", "plan_hid_")):
        return "hid"
    if data.startswith("buy_tgacc_"):
        return "tgacc"
    if data.startswith("desc_"):
        prod = data[5:]
        for parent in ("amazon_prime", "muse_ai", "windscribe", "peacock"):
            if prod == parent or prod.startswith(parent + "_"):
                return parent
        return prod
    if data.startswith("buy_acc_"):
        prod = data[8:].rsplit("_", 1)[0]
        for parent in ("chatgpt", "spotify", "grok", "gemini", "express", "proton", "letsvpn", "netflix", "amazon_prime", "muse_ai", "windscribe", "peacock"):
            if prod == parent or prod.startswith(parent + "_"):
                return parent
        return prod
    return None

def get_stock(prod):
    return load_db(STOCK_FILE).get(prod, [])

def pop_stock(prod):
    db = load_db(STOCK_FILE)
    if prod not in db or len(db[prod]) == 0: return None
    acc = db[prod].pop(0) 
    save_db(STOCK_FILE, db)
    return acc

def pop_stock_many(prod, qty):
    """Pop qty stock items, or None (popping nothing) if stock is short."""
    db = load_db(STOCK_FILE)
    items = db.get(prod, [])
    if len(items) < qty:
        return None
    taken = items[:qty]
    db[prod] = items[qty:]
    save_db(STOCK_FILE, db)
    return taken

def restore_stock_many(prod, items):
    db = load_db(STOCK_FILE)
    db[prod] = list(items) + db.get(prod, [])
    save_db(STOCK_FILE, db)

def add_user(uid, name):
    db = load_db(USERS_FILE)
    if str(uid) not in db:
        db[str(uid)] = {
            "name": name, 
            "joined": datetime.now(pytz.timezone('Asia/Yangon')).strftime("%Y-%m-%d %H:%M"),
            "is_authorized": True
        }
        save_db(USERS_FILE, db)

def add_order_history(uid, oid, prod_desc, status, date_str):
    db = load_db(HISTORY_FILE)
    if str(uid) not in db: db[str(uid)] = []
    db[str(uid)].append({"oid": oid, "desc": prod_desc, "status": status, "date": date_str})
    save_db(HISTORY_FILE, db)

def update_order_history(uid, oid, new_status):
    db = load_db(HISTORY_FILE)
    if str(uid) in db:
        for item in db[str(uid)]:
            if isinstance(item, dict) and item.get("oid") == oid:
                item["status"] = new_status
        save_db(HISTORY_FILE, db)

def get_server_usage(server_id):
    data = load_db(USAGE_FILE)
    return data.get(server_id, 0)

def add_server_usage(server_id, gb):
    data = load_db(USAGE_FILE)
    data[server_id] = data.get(server_id, 0) + gb
    save_db(USAGE_FILE, data)

# --- Balance Management ---
def get_balance_data(uid):
    data = load_db(BALANCE_FILE)
    record = data.get(str(uid), {})
    return {
        "balance": int(record.get("balance", 0)),
        "total_usage": int(record.get("total_usage", 0))
    }

def add_balance(uid, amount):
    data = load_db(BALANCE_FILE)
    record = data.get(str(uid), {"balance": 0, "total_usage": 0})
    record["balance"] = int(record.get("balance", 0)) + amount
    record["total_usage"] = int(record.get("total_usage", 0)) + amount
    record["updated_at"] = datetime.now(pytz.timezone('Asia/Yangon')).strftime("%Y-%m-%d %H:%M")
    data[str(uid)] = record
    save_db(BALANCE_FILE, data)
    return record

def deduct_balance(uid, amount):
    """Deduct a purchase amount only when the user has sufficient balance."""
    data = load_db(BALANCE_FILE)
    record = data.get(str(uid), {"balance": 0, "total_usage": 0})
    current_balance = int(record.get("balance", 0))
    if amount <= 0 or current_balance < amount:
        return None

    record["balance"] = current_balance - amount
    record["updated_at"] = datetime.now(pytz.timezone('Asia/Yangon')).strftime("%Y-%m-%d %H:%M")
    data[str(uid)] = record
    save_db(BALANCE_FILE, data)
    return record

def refund_balance(uid, amount):
    """Return a balance payment if automatic delivery cannot be completed."""
    data = load_db(BALANCE_FILE)
    record = data.get(str(uid), {"balance": 0, "total_usage": 0})
    record["balance"] = int(record.get("balance", 0)) + amount
    record["updated_at"] = datetime.now(pytz.timezone('Asia/Yangon')).strftime("%Y-%m-%d %H:%M")
    data[str(uid)] = record
    save_db(BALANCE_FILE, data)
    return record

# --- Emoji IDs ---
def tg_emoji(emoji_id, fallback):
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'

# Premium Emojis
E_CHATGPT_ID = "6242255100924924923"
E_ALIGHT_ID = "6239810925231084514"
E_BACK_ID = "6084482488078437565"
E_GEMINI_ID = "5796314805564346672"
E_ZOOM_ID = "6239869452750428117"
E_KPAY_ID = "6201684659458280710"
E_WAVE_ID = "6201616575636704005"
E_AYA_ID = "6163736536044016964"
E_SPOTIFY_ID = "6073663731747788502"
E_NETFLIX_ID = "6073409035892169363"
E_AMAZON_PRIME_ID = "4947457194304996489"
E_MUSE_AI_ID = "5229064374403998351"
E_GROK_ID = "5454065032298009119"
E_YOUTUBE_ID = "5934029049260150525"
E_STOCK_ADD_ID = "5370604433233177619"
E_HIDE_ID = "5872988737826197458" 
E_PLUS_ID = "5274008024585871702"
E_LINK_ID = "5271604874419647061"
E_BULB_ID = "5422439311196834318"
E_OUTLINE_ID = "5866384714507491897"
E_HIDDIFY_ID = "5940644462832127906"
E_EXPRESS_ID = "5814184382071574423"
E_PROTON_ID = "5796504385420792898"
E_LETSVPN_ID = "5798530750991045278"
E_WINDSCRIBE_ID = "5816668767249239368"
E_PEACOCK_ID = "5068817735840957230"
E_APPLE_TV_ID = "5318795767454923927"
E_TICKET_ID = "5282843764451195532"
E_MYINFO_ID = "5258011929993026890"
E_VERIFIED_ID = "5206607081334906820"
E_CONTACT_ID = "5458603043203327669"
E_CAPCUT_ID = "5364339557712020484"
E_DAYS_ID = "5382194935057372936"
E_SUMMARY_ID = "4960766907113276588"
E_QTY_ID = "5823347218056221496"
E_STORE_ID = "5229064374403998351" 
E_ORDER_ID = "5841276284155467413" 
E_HELP_ID = "5461117441612462242"   
E_MENU_ID = "5427168083074628963"   
E_QUESTION_ID = "5436113877181941026"
E_DOWN_ID = "5406745015365943482"
E_EMAIL_PREM_ID = "5253742260054409879"
E_PASS_PREM_ID = "5307843983102204243"
E_ACCESS_ID = "5296369303661067030"
E_WELCOME_ID = "5461151367559141950"
E_TOTAL_ID = "5409048419211682843"
E_TGACC_ID = "6163441050883987508"
E_TGACC_PLAN_ID = "5282843764451195532"
E_WAVE_TG_ID = E_WAVE_ID
E_NOTICE_ID = "5424818078833715060"
E_GMAIL_ID = "6161275159006156680"
E_JAPAN_TIKTOK_ID = "6163363651278347058"
E_FACEBOOK_ID = "6210532601325687713"
E_GMAIL_BUY_ID = "5206607081334906820"
E_JAPAN_TIKTOK_BUY_ID = "5409048419211682843"
E_TOPUP_BUTTON_ID = "5409048419211682843"
E_TOPUP_PROMPT_ID = "5458603043203327669"
E_BALANCE_USER_ID = "6334554845764131634"
E_BALANCE_AMOUNT_ID = "5233326571099534068"
E_TOTAL_USAGE_ID = "5231200819986047254"
E_TOPUP_SUCCESS_ID = "5337080053119336309"

# Tags
E_TIP = tg_emoji("5841359499146825803", "⌨️")
E_STORE = tg_emoji(E_STORE_ID, "🛍️")
E_OUTLINE = tg_emoji(E_OUTLINE_ID, "📱")
E_HIDDIFY = tg_emoji(E_HIDDIFY_ID, "🔑")
E_EXPRESS = tg_emoji(E_EXPRESS_ID, "🛡️")
E_PROTON = tg_emoji(E_PROTON_ID, "🛡️")
E_LETSVPN = tg_emoji(E_LETSVPN_ID, "🛡️")
E_WINDSCRIBE = tg_emoji(E_WINDSCRIBE_ID, "🛡️")
E_PEACOCK = tg_emoji(E_PEACOCK_ID, "🦚")
E_APPLE_TV = tg_emoji(E_APPLE_TV_ID, "🍎")
E_TICKET = tg_emoji(E_TICKET_ID, "🎫")
E_CAPCUT = tg_emoji(E_CAPCUT_ID, "✂️")
E_ALIGHT = tg_emoji(E_ALIGHT_ID, "🌀")
E_CHATGPT = tg_emoji(E_CHATGPT_ID, "🤖")
E_SPOTIFY = tg_emoji(E_SPOTIFY_ID, "🎵")
E_NETFLIX = tg_emoji(E_NETFLIX_ID, "🎬")
E_AMAZON_PRIME = tg_emoji(E_AMAZON_PRIME_ID, "🎥")
E_MUSE_AI = tg_emoji(E_MUSE_AI_ID, "🤖")
E_GEMINI = tg_emoji(E_GEMINI_ID, "✨")
E_ZOOM = tg_emoji(E_ZOOM_ID, "📹")
E_GROK = tg_emoji(E_GROK_ID, "👁")
E_YOUTUBE = tg_emoji(E_YOUTUBE_ID, "▶️")
E_ORDER = tg_emoji(E_ORDER_ID, "🆔") 
E_PRICE = tg_emoji("5197434882321567830", "💲")
E_LINK = tg_emoji(E_LINK_ID, "🔗")
E_BULB = tg_emoji(E_BULB_ID, "💡")
E_PLUS = tg_emoji(E_PLUS_ID, "➕")
E_WAVE = tg_emoji(E_WAVE_ID, "🌊")
E_KPAY = tg_emoji(E_KPAY_ID, "🔵")
E_AYA = tg_emoji(E_AYA_ID, "🏦")
E_MYINFO = tg_emoji(E_MYINFO_ID, "👤") 
E_VERIFIED = tg_emoji(E_VERIFIED_ID, "✅")
E_DAYS = tg_emoji(E_DAYS_ID, "⏳")
E_SUMMARY = tg_emoji(E_SUMMARY_ID, "📦") 
E_QTY = tg_emoji(E_QTY_ID, "📦")
E_QUESTION = tg_emoji(E_QUESTION_ID, "❓")
E_DOWN = tg_emoji(E_DOWN_ID, "⬇️")
E_EMAIL_PREM = tg_emoji(E_EMAIL_PREM_ID, "📧")
E_PASS_PREM = tg_emoji(E_PASS_PREM_ID, "🔑")
E_ACCESS = tg_emoji(E_ACCESS_ID, "🔒")
E_WELCOME = tg_emoji(E_WELCOME_ID, "🎉")
E_TOTAL = tg_emoji(E_TOTAL_ID, "💰") 
E_TGACC = tg_emoji(E_TGACC_ID, "📱")
E_WAVE_TG = tg_emoji(E_WAVE_TG_ID, "🌊")
E_NOTICE = tg_emoji(E_NOTICE_ID, "📢")
E_GMAIL = tg_emoji(E_GMAIL_ID, "📧")
E_JAPAN_TIKTOK = tg_emoji(E_JAPAN_TIKTOK_ID, "🎵")
E_FACEBOOK = tg_emoji(E_FACEBOOK_ID, "📘")
E_PHONE = tg_emoji(E_TGACC_ID, "📱")
E_TOPUP = tg_emoji(E_TOPUP_BUTTON_ID, "💳")
E_TOPUP_PROMPT = tg_emoji(E_TOPUP_PROMPT_ID, "💬")
E_BALANCE = tg_emoji(E_TOPUP_BUTTON_ID, "💰")
E_BALANCE_USER = tg_emoji(E_BALANCE_USER_ID, "🆔")
E_BALANCE_AMOUNT = tg_emoji(E_BALANCE_AMOUNT_ID, "💰")
E_TOTAL_USAGE = tg_emoji(E_TOTAL_USAGE_ID, "📊")
E_TOPUP_SUCCESS = tg_emoji(E_TOPUP_SUCCESS_ID, "✅")

PROD_INFO = {
    "capcut": (E_CAPCUT, "CapCut Pro", "30 Days"),
    "alight": (E_ALIGHT, "Alight Motion", "Private - 1 Year"),
    "gemini_pro": (E_GEMINI, "Gemini Pro", "1 Year"),
    "gemini_veo": (E_GEMINI, "Veo3 Ultra", "25K Credit"),
    "zoom": (E_ZOOM, "Zoom Premium", "100p | 28 Days"),
    "grok_7": (E_GROK, "Grok", "Super 7 Days"),
    "grok_15": (E_GROK, "Grok", "Super 15 Days"),
    "youtube": (E_YOUTUBE, "YouTube Premium", "Individual 1 Month"),
    "chatgpt_plus": (E_CHATGPT, "ChatGPT Plus", "1 Month"),
    "chatgpt_renew": (E_CHATGPT, "ChatGPT Plus Renew", "1 Month"),
    "chatgpt_biz": (E_CHATGPT, "ChatGPT Business", "1 Month"),
    "spotify_2": (E_SPOTIFY, "Spotify Premium", "2 Months Individual"),
    "spotify_3": (E_SPOTIFY, "Spotify Premium", "3 Months"),
    "netflix_profile": (E_NETFLIX, "Netflix Premium", "1 Profile"),
    "amazon_prime_6m": (E_AMAZON_PRIME, "Amazon Prime", "6 Months"),
    "muse_ai_1b": (E_MUSE_AI, "Muse AI", "1B Token"),
    "gmail": (E_GMAIL, "Gmail", "1 Account"),
    "japan_tiktok": (E_JAPAN_TIKTOK, "Japan TikTok", "1 Account"),
    "facebook": (E_FACEBOOK, "Facebook", "1 Account"),
    "tgacc_3": (E_TGACC, "Telegram Account", "3 Account"),
    "tgacc_5": (E_TGACC, "Telegram Account", "5 Account"),
    "tgacc_10": (E_TGACC, "Telegram Account", "10 Account"),
    "tgacc_20": (E_TGACC, "Telegram Account", "20 Account"),
    "express_1m": (E_EXPRESS, "Express VPN", "1 Month"),
    "express_1y": (E_EXPRESS, "Express VPN", "1 Year"),
    "proton_1m": (E_PROTON, "Proton VPN Premium", "1 Month"),
    "letsvpn_1m": (E_LETSVPN, "Let's VPN", "1 Month"),
    "windscribe_1m": (E_WINDSCRIBE, "Windscribe VPN Pro", "1 Month"),
    "peacock_apple_1m": (E_PEACOCK, "Peacock TV + Apple TV Bundle", "1 Month")
}

# Fixed prices for account products (never trust the price inside callback data)
ACCOUNT_PRICES = {
    "capcut": 6000, "alight": 1000,
    "chatgpt_plus": 20000, "chatgpt_renew": 35000, "chatgpt_biz": 25000,
    "spotify_2": 9000, "spotify_3": 10000,
    "netflix_profile": 10000, "amazon_prime_6m": 12000, "muse_ai_1b": 5000,
    "gemini_pro": 10000, "gemini_veo": 16000, "zoom": 8000,
    "grok_7": 4000, "grok_15": 8000, "youtube": 8000,
    "gmail": 2000, "japan_tiktok": 5000, "facebook": 2000,
    "express_1m": 1500, "express_1y": 10000, "proton_1m": 5000, "letsvpn_1m": 30000,
    "windscribe_1m": 5000, "peacock_apple_1m": 6000,
}
VPN_ACCOUNT_PRICES = ACCOUNT_PRICES

# --- Outline VPN: stock-based (admin fills ss:// keys, no Outline API) ---
OUTLINE_SERVERS = {
    "sg": ("🇸🇬", "Singapore"),
    "jp": ("🇯🇵", "Japan"),
}
# Same prices for Singapore and Japan. 1 Month plans: GB -> MMK
OUTLINE_PLANS = {100: 1000, 200: 2000, 300: 3000, 500: 7000}
# Retired plan: existing 50GB stock stays sellable at the old price while
# stock remains; the button disappears once it runs out. Data is kept.
LEGACY_OUTLINE_PLANS = {50: 2000}
ALL_OUTLINE_PLANS = {**LEGACY_OUTLINE_PLANS, **OUTLINE_PLANS}

def outline_stock_key(server, gb):
    return f"outline_{server}_{gb}"

def outline_plan_price(gb):
    return ALL_OUTLINE_PLANS.get(int(gb))

def outline_visible_plans(server):
    """Current plans, plus legacy 50GB only while its stock remains."""
    plans = {}
    for gb, price in ALL_OUTLINE_PLANS.items():
        if gb in OUTLINE_PLANS or len(get_stock(outline_stock_key(server, gb))) > 0:
            plans[gb] = price
    return plans

for _srv, (_flag, _srv_name) in OUTLINE_SERVERS.items():
    for _gb in ALL_OUTLINE_PLANS:
        PROD_INFO[outline_stock_key(_srv, _gb)] = (
            E_OUTLINE, f"Outline VPN {_flag} {_srv_name}", f"{_gb} GB | 1 Month"
        )

# Telegram Account packages are stored and delivered independently.
TGACC_PACKAGES = {
    3: {"stock_key": "tgacc_3", "price": 3750},
    5: {"stock_key": "tgacc_5", "price": 6250},
    10: {"stock_key": "tgacc_10", "price": 12000},
    20: {"stock_key": "tgacc_20", "price": 24000},
}

# --- Beautiful Account Formatting ---
def format_acc_details(raw_data):
    raw = str(raw_data).strip()
    email = ""
    pwd = ""
    
    if ":" in raw:
        parts = raw.split(":", 1)
        email, pwd = parts[0].strip(), parts[1].strip()
    elif "\n" in raw:
        parts = raw.split("\n", 1)
        email, pwd = parts[0].strip(), parts[1].strip()
    else:
        return f"<code>{raw}</code>"
        
    formatted = f"{E_EMAIL_PREM} <b>Email:</b>\n<code>{email}</code>\n\n"
    formatted += f"{E_PASS_PREM} <b>Password:</b>\n<code>{pwd}</code>"
    return formatted

def format_username_acc_details(raw_data):
    raw = str(raw_data).strip()
    if ":" in raw:
        username, pwd = [part.strip() for part in raw.split(":", 1)]
    elif "\n" in raw:
        username, pwd = [part.strip() for part in raw.split("\n", 1)]
    else:
        return f"<code>{html.escape(raw)}</code>"
    formatted = f"{E_MYINFO} <b>Username:</b>\n<code>{html.escape(username)}</code>\n\n"
    formatted += f"{E_PASS_PREM} <b>Password:</b>\n<code>{html.escape(pwd)}</code>"
    return formatted

def format_phone_acc_details(raw_data):
    raw = str(raw_data).strip()
    if ":" in raw:
        phone, pwd = [part.strip() for part in raw.split(":", 1)]
    elif "\n" in raw:
        phone, pwd = [part.strip() for part in raw.split("\n", 1)]
    else:
        return f"<code>{raw}</code>"

    formatted = f"{E_PHONE} <b>Phone:</b>\n<code>{phone}</code>\n\n"
    formatted += f"{E_PASS_PREM} <b>Password:</b>\n<code>{pwd}</code>"
    return formatted

# --- Raw API Requests ---
def send_styled(chat_id, text, kb_json, mid=None):
    payload = {
        "chat_id": chat_id, "text": text, "parse_mode": "HTML", 
        "reply_markup": kb_json, "link_preview_options": {"is_disabled": True}
    }
    if mid:
        payload["message_id"] = mid
        res = requests.post(f"https://api.telegram.org/bot{API_TOKEN}/editMessageText", json=payload)
        if not res.json().get('ok'):
            requests.post(f"https://api.telegram.org/bot{API_TOKEN}/deleteMessage", json={"chat_id": chat_id, "message_id": mid})
            del payload["message_id"]
            return requests.post(f"https://api.telegram.org/bot{API_TOKEN}/sendMessage", json=payload)
        return res
    else:
        return requests.post(f"https://api.telegram.org/bot{API_TOKEN}/sendMessage", json=payload)

def send_photo_with_raw_keyboard(chat_id, photo_url, caption, reply_markup=None):
    payload = {"chat_id": chat_id, "photo": photo_url, "caption": caption, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    res = requests.post(f"https://api.telegram.org/bot{API_TOKEN}/sendPhoto", data=payload)
    if not res.json().get('ok'):
        payload_text = {"chat_id": chat_id, "text": caption, "parse_mode": "HTML"}
        if reply_markup:
            payload_text["reply_markup"] = json.dumps(reply_markup)
        requests.post(f"https://api.telegram.org/bot{API_TOKEN}/sendMessage", data=payload_text)

# --- Reply Keyboard ---
def get_reply_keyboard():
    return {
        "keyboard": [
            [{"text": "Discover Products", "icon_custom_emoji_id": "5229064374403998351"}],
            [{"text": "ငွေဖြည့်ထားရန်", "icon_custom_emoji_id": E_TOPUP_BUTTON_ID}],
            [{"text": "လက်ကျန်ငွေ", "icon_custom_emoji_id": E_TOPUP_BUTTON_ID}],
            [
                {"text": "Contact Admin", "icon_custom_emoji_id": "5458603043203327669"},
                {"text": "My Info", "icon_custom_emoji_id": "5258011929993026890"}
            ],
            [{"text": "Order History", "icon_custom_emoji_id": "5841276284155467413"}],
            [{"text": "Help", "icon_custom_emoji_id": "5461117441612462242"}],
            [{"text": "Main Menu", "icon_custom_emoji_id": "5427168083074628963"}]
        ],
        "resize_keyboard": True
    }

def refresh_reply_keyboard(chat_id):
    payload = {
        "chat_id": chat_id,
        "text": f"{E_STORE} <b>Menu updated.</b>",
        "parse_mode": "HTML",
        "reply_markup": json.dumps(get_reply_keyboard())
    }
    return requests.post(f"https://api.telegram.org/bot{API_TOKEN}/sendMessage", json=payload)

# --- Keyboards ---
# --- Stock counts shown on item buttons ---
PRODUCT_STOCK_KEYS = {
    "out": [outline_stock_key(srv, gb) for srv in OUTLINE_SERVERS for gb in ALL_OUTLINE_PLANS],
    "express": ["express_1m", "express_1y"],
    "proton": ["proton_1m"],
    "letsvpn": ["letsvpn_1m"],
    "windscribe": ["windscribe_1m"],
    "peacock": ["peacock_apple_1m"],
    "capcut": ["capcut"],
    "alight": ["alight"],
    "chatgpt": ["chatgpt_plus", "chatgpt_renew", "chatgpt_biz"],
    "spotify": ["spotify_2", "spotify_3"],
    "netflix": ["netflix_profile"],
    "amazon_prime": ["amazon_prime_6m"],
    "muse_ai": ["muse_ai_1b"],
    "grok": ["grok_7", "grok_15"],
    "gemini": ["gemini_pro", "gemini_veo"],
    "youtube": ["youtube"],
    "zoom": ["zoom"],
    "gmail": ["gmail"],
    "japan_tiktok": ["japan_tiktok"],
    "facebook": ["facebook"],
    "tgacc": [package["stock_key"] for package in TGACC_PACKAGES.values()],
}

def stock_label(name, count):
    """e.g. 'CapCut (× 10)' when stocked, 'CapCut (Stock Out)' when empty."""
    return f"{name} (× {count})" if count else f"{name} (Stock Out)"

def product_stock_label(name, prod_key, stock_db=None):
    db = stock_db if stock_db is not None else load_db(STOCK_FILE)
    keys = PRODUCT_STOCK_KEYS.get(prod_key, [prod_key])
    count = sum(len(db.get(k, [])) for k in keys)
    return stock_label(name, count)

def plan_stock_button(label, stock_key, callback_data, emoji_id=None, style=None):
    """Plan button with its own stock count; empty plans go to Stock Out."""
    count = len(get_stock(stock_key))
    button = {
        "text": stock_label(label, count),
        "callback_data": callback_data if count else "out_of_stock",
    }
    if emoji_id:
        button["icon_custom_emoji_id"] = emoji_id
    if style:
        button["style"] = style
    return button


def get_main_menu(uid):
    rows = []
    stock_db = load_db(STOCK_FILE)
    if not is_hidden("out"): rows.append([{"text": product_stock_label("Outline VPN", "out", stock_db), "callback_data": "prod_out", "icon_custom_emoji_id": E_OUTLINE_ID, "style": "success"}])
    if not is_hidden("hid"): rows.append([{"text": "Hiddify / V2Ray", "callback_data": "prod_hid", "icon_custom_emoji_id": E_HIDDIFY_ID, "style": "primary"}])
    if not is_hidden("express"): rows.append([{"text": product_stock_label("Express VPN", "express", stock_db), "callback_data": "prod_express", "icon_custom_emoji_id": E_EXPRESS_ID, "style": "success"}])
    if not is_hidden("proton"): rows.append([{"text": product_stock_label("Proton VPN", "proton", stock_db), "callback_data": "prod_proton", "icon_custom_emoji_id": E_PROTON_ID, "style": "success"}])
    if not is_hidden("letsvpn"): rows.append([{"text": product_stock_label("Let's VPN", "letsvpn", stock_db), "callback_data": "prod_letsvpn", "icon_custom_emoji_id": E_LETSVPN_ID, "style": "success"}])
    if not is_hidden("windscribe"): rows.append([{"text": product_stock_label("Windscribe VPN Pro", "windscribe", stock_db), "callback_data": "prod_windscribe", "icon_custom_emoji_id": E_WINDSCRIBE_ID, "style": "success"}])
    # Button text cannot carry two premium emoji: icon = Peacock, Apple shown as unicode in label.
    if not is_hidden("peacock"): rows.append([{"text": product_stock_label("🍎 Peacock TV + Apple TV Bundle", "peacock", stock_db), "callback_data": "prod_peacock", "icon_custom_emoji_id": E_PEACOCK_ID, "style": "success"}])
    
    all_prods = [
        ("CapCut", "capcut", "5364339557712020484"), ("Alight Motion", "alight", E_ALIGHT_ID),
        ("ChatGPT", "chatgpt", E_CHATGPT_ID), ("Spotify Premium", "spotify", E_SPOTIFY_ID),
        ("Netflix Premium", "netflix", E_NETFLIX_ID), ("Amazon Prime", "amazon_prime", E_AMAZON_PRIME_ID),
        ("Muse AI", "muse_ai", E_MUSE_AI_ID),
        ("Grok", "grok", E_GROK_ID), ("Gemini", "gemini", E_GEMINI_ID),
        ("YouTube", "youtube", E_YOUTUBE_ID), ("Zoom", "zoom", E_ZOOM_ID),
        ("Gmail", "gmail", E_GMAIL_ID), ("Japan TikTok", "japan_tiktok", E_JAPAN_TIKTOK_ID),
        ("Facebook", "facebook", E_FACEBOOK_ID), ("Telegram Account", "tgacc", E_TGACC_ID)
    ]
    
    visible_prods = [p for p in all_prods if not is_hidden(p[1])]
    for i in range(0, len(visible_prods), 2):
        row = []
        for p in visible_prods[i:i+2]:
            row.append({"text": product_stock_label(p[0], p[1], stock_db), "callback_data": f"prod_{p[1]}", "icon_custom_emoji_id": p[2]})
        rows.append(row)
        
    rows.append([{"text": "Ticket", "callback_data": "ticket_open", "icon_custom_emoji_id": E_TICKET_ID, "style": "success"}])
    if is_admin(uid):
        _open_tickets = sum(1 for t in load_db(TICKETS_FILE).get("tickets", {}).values() if t.get("status") == "open")
        rows.append([{"text": f"🎫 Tickets ({_open_tickets} open)", "callback_data": "admin_tickets", "icon_custom_emoji_id": E_TICKET_ID, "style": "primary"}])
        rows.append([
            {"text": "Add Stock", "callback_data": "admin_stock_btn", "icon_custom_emoji_id": E_STOCK_ADD_ID, "style": "primary"},
            {"text": "Visibility", "callback_data": "admin_vis_btn", "icon_custom_emoji_id": E_HIDE_ID}
        ])
        rows.append([
            {"text": "User Balances", "callback_data": "admin_balances", "icon_custom_emoji_id": E_BALANCE_AMOUNT_ID, "style": "success"}
        ])
    return {"inline_keyboard": rows}

def contact_admin_kb(back_data="back_home"):
    return {"inline_keyboard": [
        [{"text": "Contact Admin", "url": "https://t.me/minkhant8792", "icon_custom_emoji_id": "5458603043203327669"}],
        [{"text": "Back", "callback_data": back_data, "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
    ]}

# --- Payment Details ---
PAYMENT_ACCOUNT_NAME = "Thant Zin Maung"
PAYMENT_METHODS = {
    "kpy": (E_KPAY, "KPay", "09682764695", E_KPAY_ID),
    "wav": (E_WAVE, "Wave", "09682764695", E_WAVE_ID),
    "aya": (E_AYA, "Aya", "09682764695", E_AYA_ID),
}

def payment_details_text():
    lines = [
        f"{logo} <b>{name}</b> - <code>{number}</code>"
        for logo, name, number, _emoji_id in PAYMENT_METHODS.values()
    ]
    lines.append(f"{E_MYINFO} <b>Account Name</b> - {PAYMENT_ACCOUNT_NAME}")
    lines.append(f"{E_NOTICE} <b>Notice</b> - ငွေလွှဲပြီးပါက Screenshot ပို့ပါ")
    return "\n".join(lines)

def payment_method_keyboard(oid):
    rows = [
        [{"text": name, "callback_data": f"pay_{code}_{oid}", "icon_custom_emoji_id": emoji_id}]
        for code, (_logo, name, _number, emoji_id) in PAYMENT_METHODS.items()
    ]
    rows.append([{"text": "Cancel Order", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
    return {"inline_keyboard": rows}

# --- Admin: view / deduct user balances ---
def _balance_amount(record):
    try:
        return int(record.get("balance", 0)) if isinstance(record, dict) else int(record)
    except Exception:
        return 0

def _admin_balance_rows():
    balances = load_db(BALANCE_FILE)
    users = load_db(USERS_FILE)
    rows = []
    for uid_text, record in balances.items():
        amount = _balance_amount(record)
        if amount <= 0:
            continue
        user = users.get(str(uid_text), {})
        name = user.get("name") if isinstance(user, dict) else None
        rows.append({
            "uid": str(uid_text),
            "name": str(name) if name else "Unknown",
            "balance": amount,
            "total_usage": int(record.get("total_usage", 0)) if isinstance(record, dict) else 0,
            "updated_at": record.get("updated_at", "") if isinstance(record, dict) else "",
        })
    rows.sort(key=lambda r: (-r["balance"], r["uid"]))
    return rows

def admin_balances_screen(page=0):
    rows = _admin_balance_rows()
    per_page = 10
    pages = max(1, (len(rows) + per_page - 1) // per_page)
    page = min(max(int(page), 0), pages - 1)
    total = sum(r["balance"] for r in rows)
    text = f"{E_BALANCE} <b>User Balances</b>\n"
    text += f"Users with balance: <b>{len(rows)}</b>\n"
    text += f"Total balance: <b>{total:,} MMK</b>\n\n"
    if rows:
        text += "User တစ်ယောက်ကို နှိပ်ပြီး လက်ကျန်ကြည့်ပါ၊ balance နုတ်ပါ။"
    else:
        text += "Balance ရှိတဲ့ user မရှိသေးပါ။"
    kb_rows = []
    for r in rows[page * per_page:(page + 1) * per_page]:
        label = f"{r['name']} ({r['uid']}) - {r['balance']:,} MMK"
        kb_rows.append([{"text": label[:64], "callback_data": f"admin_bal_user_{r['uid']}", "icon_custom_emoji_id": E_BALANCE_USER_ID}])
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Prev", "callback_data": f"admin_balances_{page - 1}"})
    if page < pages - 1:
        nav.append({"text": "Next ➡️", "callback_data": f"admin_balances_{page + 1}"})
    if nav:
        kb_rows.append(nav)
    kb_rows.append([{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
    return text, {"inline_keyboard": kb_rows}

def admin_balance_detail_screen(target_uid):
    users = load_db(USERS_FILE)
    user = users.get(str(target_uid), {})
    name = user.get("name") if isinstance(user, dict) and user.get("name") else "Unknown"
    record = get_balance_data(target_uid)
    text = f"{E_BALANCE_USER} <b>{html.escape(str(name))}</b>\n"
    text += f"User ID: <code>{target_uid}</code>\n"
    text += f"{E_BALANCE_AMOUNT} <b>Balance:</b> {record['balance']:,} MMK\n"
    text += f"{E_TOTAL_USAGE} <b>Total top-up:</b> {record['total_usage']:,} MMK"
    kb = {"inline_keyboard": [
        [{"text": "➖ Deduct Balance", "callback_data": f"admin_bal_deduct_{target_uid}", "style": "danger"}],
        [{"text": "Back to User Balances", "callback_data": "admin_balances", "icon_custom_emoji_id": E_BACK_ID}],
        [{"text": "Main Menu", "callback_data": "back_home", "icon_custom_emoji_id": E_MENU_ID}],
    ]}
    return text, kb

def process_admin_balance_deduct(message, target_uid):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if raw.lower() in ("cancel", "/cancel"):
        text, kb = admin_balance_detail_screen(target_uid)
        send_styled(message.chat.id, text, kb)
        return
    try:
        amount = int(raw.replace(",", "").replace("ks", "").replace("MMK", "").strip())
        if amount <= 0:
            raise ValueError
    except ValueError:
        sent = bot.reply_to(message, "⚠️ Amount ကို ဂဏန်းပဲ ပို့ပါ။ ဥပမာ <code>5000</code>\nမလုပ်ချင်ရင် <code>cancel</code> ပို့ပါ။", parse_mode="HTML")
        register_next_step(sent, process_admin_balance_deduct, target_uid)
        return
    balance = get_balance_data(target_uid)["balance"]
    if amount > balance:
        sent = bot.reply_to(message, f"⚠️ Balance မလောက်ပါ။ လက်ကျန် <b>{balance:,} MMK</b> ပဲ ရှိပါတယ်။ Amount အသစ် ပို့ပါ၊ ဒါမှမဟုတ် <code>cancel</code> ပို့ပါ။", parse_mode="HTML")
        register_next_step(sent, process_admin_balance_deduct, target_uid)
        return
    text = f"⚠️ <b>Confirm deduction</b>\n\nUser ID: <code>{target_uid}</code>\n"
    text += f"Deduct: <b>{amount:,} MMK</b>\n"
    text += f"Balance: {balance:,} MMK ➜ <b>{balance - amount:,} MMK</b>"
    kb = {"inline_keyboard": [
        [{"text": f"✅ Confirm Deduct {amount:,} MMK", "callback_data": f"admin_bal_deduct_confirm_{target_uid}_{amount}", "style": "danger"}],
        [{"text": "Cancel", "callback_data": f"admin_bal_user_{target_uid}", "icon_custom_emoji_id": E_BACK_ID}],
    ]}
    send_styled(message.chat.id, text, kb)


def order_item_name(order):
    prod_type = order.get("product", "")
    if prod_type == "hid":
        name = f"Hiddify / V2Ray - {order.get('gb', '')} GB | 1 Month"
    else:
        info = PROD_INFO.get(prod_type)
        name = f"{info[1]} — {info[2]}" if info else str(prod_type)
    qty = int(order.get("qty", 1) or 1)
    return f"{qty}x {name}" if qty > 1 else name

def post_purchase_to_group(order, pay_method):
    """Auto-post every completed purchase to the group (bold + premium emoji)."""
    if order.get("product") == "balance_topup":
        return
    if not _group_configured():
        print("[group] purchase post skipped: group not configured")
        return
    emoji = tg_emoji(PURCHASE_EMOJI_ID, "🛒")
    text = f"{emoji} <b>New Purchase!</b>\n"
    text += f"{emoji} <b>User ID - {order.get('uid')}</b>\n"
    text += f"{emoji} <b>Item Name - {html.escape(order_item_name(order))}</b>\n"
    text += f"{emoji} <b>Pay Method - {html.escape(str(pay_method))}</b>\n"
    text += f"{emoji} <b>Pay Amount - {int(order.get('total', 0)):,} MMK</b>"
    try:
        bot.send_message(_group_chat_id(), text, parse_mode="HTML")
    except Exception as error:
        print(f"[group] purchase post failed ({error}); retrying without premium emoji")
        try:
            bot.send_message(_group_chat_id(), text.replace(emoji, "🛒"), parse_mode="HTML")
        except Exception as retry_error:
            print(f"[group] purchase post retry failed: {retry_error}")

# --- Automatic Balance Payment and Delivery ---
def _stock_entry_data(entry):
    return entry.get("data", "") if isinstance(entry, dict) else str(entry)

def _account_details_text(prod_type, entry):
    raw = _stock_entry_data(entry)
    if prod_type == "facebook":
        return format_phone_acc_details(raw)
    if prod_type == "windscribe_1m":
        return format_username_acc_details(raw)
    if prod_type == "muse_ai_1b":
        return f"<code>{html.escape(str(raw).strip())}</code>"
    return format_acc_details(raw)

def _account_instructions(prod_type, entries):
    """Delivery instructions + extra keyboard rows for account products."""
    rows = []
    if prod_type.startswith("express_"):
        text = "<b>Instructions:</b>\n• Sign in to Express VPN with Email & Password.\n• ⚠️ <b>Do NOT change Password</b>"
    elif prod_type == "windscribe_1m":
        text = "<b>Instructions:</b>\n• Sign in to Windscribe VPN Pro with Username & Password.\n• Device - 3 (Mac, Laptop, Android, iOS)\n• ⚠️ <b>Do NOT change Password</b>"
    elif prod_type == "peacock_apple_1m":
        text = "<b>Instructions:</b>\n• App (၂) ခုလုံးတွင် သီးခြားစီ Login ဝင်ကြည့်ရမည်။\n• Peacock TV အတွက် US VPN လိုအပ်ပါသည်။\n• Device: Peacock TV - ၆ လုံး / Apple TV - ၃ လုံး\n• ⚠️ <b>Do NOT change Password</b>"
    elif prod_type.startswith("letsvpn_"):
        text = "<b>Instructions:</b>\n• Sign in to Let's VPN with Email & Password.\n• ⚠️ <b>Do NOT change Password</b>"
    elif prod_type.startswith("proton_"):
        text = "<b>Proton VPN Premium</b>\n• Device - 10\n• ⚠️ <b>Do Not Change Password</b>"
    elif prod_type == "capcut":
        text = "<b>Instructions:</b>\n• Sign in to CapCut with Email & Password.\n• Allowed: 2/3 Devices 📱\n• ⚠️ <b>Do NOT change Password</b>"
    elif prod_type == "alight":
        text = "<b>Instructions:</b>\n• Open Alight Motion ➔ Sign in.\n• Choose 'Sign in with email' & enter the Email.\n• Open Inbox via button below for the login link."
        for entry in entries:
            email_match = re.search(r'[\w\.-]+@[\w\.-]+', str(_stock_entry_data(entry)))
            if email_match:
                rows.append([{"text": "Mail Access 📥", "url": f"https://generator.email/{email_match.group(0)}"}])
    elif prod_type == "netflix_profile":
        text = "<b>Instructions:</b>\n• Sign in to Netflix with the details above.\n• Use your assigned profile only.\n• ⚠️ Do NOT change Password / Profile PIN."
    elif prod_type == "amazon_prime_6m":
        text = "<b>Instructions:</b>\n• Sign in to Amazon Prime Video with the details above.\n• For OTPs or replacements, use: https://otpqube.com/lookup\n• ⚠️ Do NOT change Password."
    elif prod_type == "muse_ai_1b":
        text = "<b>Instructions:</b>\n• Format: mail | link mail box\n• Mail site: https://otp.haiproxy.top\n• Log into muse.ai by the mail, and OTP will be sent to mail box."
    elif "spotify" in prod_type:
        text = "<b>Instructions:</b>\n• Open Spotify App.\n• Sign in with the credentials above.\n• ⚠️ Keep credentials private. Do not change password."
    elif "chatgpt" in prod_type:
        text = "<b>Instructions:</b>\n• Go to chatgpt.com or use the App.\n• Login using the provided details.\n• ⚠️ Do not change any settings."
    elif "grok" in prod_type:
        text = "<b>Instructions:</b>\n• Sign in with the credentials above.\n• ⚠️ <b>Do NOT change Mail & Password</b>."
    else:
        text = "<b>Instructions:</b>\n• Sign in with the credentials above.\n• Use within agreed terms."
    return text, rows

def _accounts_message_text(prod_type, entries):
    if len(entries) == 1:
        return f"<b>Your account:</b>\n{_account_details_text(prod_type, entries[0])}\n\n"
    parts = [f"<b>Your accounts ({len(entries)}):</b>"]
    for i, entry in enumerate(entries, 1):
        parts.append(f"<b>Account {i}:</b>\n{_account_details_text(prod_type, entry)}")
    return "\n\n".join(parts) + "\n\n"

def deliver_balance_paid_order(oid, order):
    """Deliver a fully paid order without requiring an admin payment confirmation."""
    prod_type = order.get("product", "")
    uid = order["uid"]

    if isinstance(prod_type, str) and prod_type.startswith("outline_"):
        return deliver_outline_stock(oid, order, "Balance payment successful!")

    if prod_type == "hid":
        srv_key = f"{prod_type}_{order.get('server', 'sg')}"
        links = generate_3xui_keys(30, order["gb"], uid, order["qty"])
        if len(links) != order["qty"]:
            return False, "VPN key generation failed"
        links_text = "\n\n".join([f"{E_LINK} Link {i + 1}:\n<code>{link}</code>" for i, link in enumerate(links)])
        message = f"{E_VERIFIED} <b>Balance payment successful!</b>\n\nHere are your Hiddify/V2Ray links:\n{links_text}\n\n{E_BULB} <b>How to use:</b>\n1. Copy link.\n2. Open Hiddify App.\n3. Click {E_PLUS} and Add from Clipboard."
        bot.send_message(uid, message, parse_mode="HTML")
        add_server_usage(srv_key, order["gb"] * order["qty"])
        return True, "VPN keys sent"

    if isinstance(prod_type, str) and prod_type.startswith("tgacc_"):
        qty = int(order.get("qty", 1) or 1)
        account_files = pop_stock_many(prod_type, qty)
        package_info = PROD_INFO.get(prod_type, (E_TGACC, "Telegram Account", f"{order.get('tgacc_qty', '')} Account"))
        package_name = package_info[2]
        if not account_files or any(not isinstance(f, dict) or "file_id" not in f for f in account_files):
            if account_files:
                restore_stock_many(prod_type, account_files)
            return False, f"{package_name} is out of stock"

        sent_count = 0
        try:
            for account_file in account_files:
                caption = f"{E_VERIFIED} <b>Balance payment successful!</b>\n\n"
                caption += f"{E_TGACC} <b>Telegram Account - {package_name}</b>\n"
                caption += f"{E_ORDER} Order ID: #{oid}\n\n"
                caption += "Your account file is attached above.\n⚠️ <b>Do not share this file with anyone.</b>"
                bot.send_document(uid, account_file["file_id"], caption=caption, parse_mode="HTML")
                sent_count += 1
        except Exception:
            restore_stock_many(prod_type, account_files[sent_count:])
            raise
        return True, f"Telegram Account {package_name} file sent"

    qty = int(order.get("qty", 1) or 1)
    accounts = pop_stock_many(prod_type, qty)
    if not accounts:
        return False, f"{prod_type} is out of stock"

    icon, product_name, plan_desc = PROD_INFO.get(prod_type, (E_STORE, prod_type.replace('_', ' ').title(), ""))
    message = f"{E_VERIFIED} <b>Balance payment successful!</b>\n\n"
    message += f"{icon} <b>{product_name} — {plan_desc}</b>\n"
    message += f"{E_ORDER} Order ID: #{oid}\n\n"
    message += _accounts_message_text(prod_type, accounts)
    instructions, extra_rows = _account_instructions(prod_type, accounts)
    message += instructions

    markup = {"inline_keyboard": list(extra_rows)}
    markup["inline_keyboard"].append([{"text": "Contact Admin (if problem)", "url": "https://t.me/minkhant8792", "icon_custom_emoji_id": E_CONTACT_ID}])
    try:
        bot.send_message(uid, message, reply_markup=json.dumps(markup), parse_mode="HTML")
    except Exception:
        restore_stock_many(prod_type, accounts)
        raise
    return True, f"{product_name} details sent"

def attempt_balance_payment(oid):
    """Return status, detail, balance_record. Status is paid, insufficient, or failed."""
    pending = load_db(PENDING_FILE)
    order = pending.get(oid)
    if not order:
        return "failed", "Order not found", None

    balance_record = deduct_balance(order["uid"], int(order["total"]))
    if balance_record is None:
        return "insufficient", "Insufficient balance", None

    try:
        delivered, detail = deliver_balance_paid_order(oid, order)
    except Exception as error:
        delivered, detail = False, str(error)

    if not delivered:
        refunded = refund_balance(order["uid"], int(order["total"]))
        pending.pop(oid, None)
        save_db(PENDING_FILE, pending)
        bot.send_message(
            order["uid"],
            f"⚠️ <b>Automatic delivery failed.</b>\nYour {order['total']:,} MMK balance has been refunded. Please contact admin.",
            parse_mode="HTML"
        )
        return "failed", detail, refunded

    pending.pop(oid, None)
    save_db(PENDING_FILE, pending)
    tz = pytz.timezone('Asia/Yangon')
    date_str = datetime.now(tz).strftime('%Y-%m-%d')
    product_info = PROD_INFO.get(order.get("product"), (E_STORE, order.get("product", "Product"), ""))
    add_order_history(order["uid"], oid, f"{order_item_name(order)} — Balance payment {order['total']:,} MMK", "confirmed", date_str)
    post_purchase_to_group(order, "Balance")
    bot.send_message(
        order["uid"],
        f"{E_BALANCE} <b>Balance payment completed.</b>\n\n{E_PRICE} Used: <b>{order['total']:,} MMK</b>\n{E_BALANCE_AMOUNT} Remaining Balance: <b>{balance_record['balance']:,} MMK</b>",
        parse_mode="HTML"
    )

    product_label = order_item_name(order)
    admin_notice = f"{E_NOTICE} <b>Balance Purchase Auto-Approved</b>\n\n"
    admin_notice += f"{E_BALANCE_USER} <b>User ID:</b> <code>{order['uid']}</code>\n"
    admin_notice += f"{E_BALANCE} <b>Payment Method:</b> Balance\n"
    admin_notice += f"{E_STORE} <b>Product Name:</b> {product_label}\n"
    admin_notice += f"{E_PRICE} <b>Price:</b> {order['total']:,} MMK"
    try:
        notify_admins(admin_notice, parse_mode="HTML")
    except Exception:
        pass

    return "paid", detail, balance_record


# --- Balance purchase: quantity choice + confirmation ---
# Balance users are never charged instantly: they choose a quantity, see a
# confirmation screen, and only Confirm deducts balance and delivers stock.
HIDDIFY_PRICES = {50: 1500, 100: 3000, 150: 4000, 200: 5000}

def _order_unit_price(order):
    prod_type = order.get("product", "")
    if isinstance(prod_type, str) and prod_type.startswith("outline_"):
        return outline_plan_price(int(order.get("gb", 0) or 0))
    if prod_type == "hid":
        return HIDDIFY_PRICES.get(int(order.get("gb", 0) or 0))
    if isinstance(prod_type, str) and prod_type.startswith("tgacc_"):
        package = TGACC_PACKAGES.get(int(order.get("tgacc_qty", 0) or 0))
        return package["price"] if package else None
    return ACCOUNT_PRICES.get(prod_type)

def _order_stock_cap(order):
    """How many units could be delivered right now (stock / server limit)."""
    prod_type = order.get("product", "")
    if prod_type == "hid":
        gb = int(order.get("gb", 0) or 0)
        if gb <= 0:
            return 0
        remaining = MAX_LIMIT_GB - get_server_usage(f"hid_{order.get('server', 'sg')}")
        return max(0, remaining // gb)
    return len(get_stock(prod_type))

def _order_base_name(order):
    prod_type = order.get("product", "")
    if prod_type == "hid":
        return f"Hiddify / V2Ray - {order.get('gb', '')} GB | 1 Month"
    info = PROD_INFO.get(prod_type)
    return f"{info[1]} — {info[2]}" if info else str(prod_type)

def _balance_qty_cap(order):
    unit = _order_unit_price(order)
    if not unit:
        return 0, None, 0
    balance = get_balance_data(order["uid"])["balance"]
    return min(_order_stock_cap(order), balance // unit), unit, balance

def show_balance_quantity(oid, chat_id, message_id=None):
    """Show quantity choices for a balance purchase. True if shown."""
    pending = load_db(PENDING_FILE)
    order = pending.get(oid)
    if not order or order.get("product") == "balance_topup":
        return False
    cap, unit, balance = _balance_qty_cap(order)
    if cap < 1:
        return False
    order["awaiting_balance_confirm"] = True
    order["unit_price"] = unit
    pending[oid] = order
    save_db(PENDING_FILE, pending)

    options = sorted({n for n in (1, 2, 3, 5, 10, int(order.get("qty", 1) or 1)) if 1 <= n <= cap})
    rows = [[{"text": f"{n} ×", "callback_data": f"balqty_{oid}_{n}", "style": "success"} for n in options]]
    rows.append([
        {"text": "Pay by Screenshot", "callback_data": f"balshot_{oid}"},
        {"text": "❌ Cancel", "callback_data": f"balcancel_{oid}", "style": "danger"},
    ])
    text = f"{E_BALANCE} <b>Balance Payment</b>\n\n"
    text += f"{E_STORE} <b>{html.escape(_order_base_name(order))}</b>\n"
    text += f"{E_PRICE} Unit Price: <b>{unit:,} MMK</b>\n"
    text += f"{E_BALANCE_AMOUNT} Your Balance: <b>{balance:,} MMK</b>\n"
    text += f"{E_QTY} Available: <b>{_order_stock_cap(order)}</b>\n\n"
    text += "<b>Quantity ရွေးပါ / Select quantity:</b>"
    send_styled(chat_id, text, {"inline_keyboard": rows}, message_id)
    return True

def show_balance_confirmation(oid, qty, chat_id, message_id=None):
    pending = load_db(PENDING_FILE)
    order = pending.get(oid)
    if not order:
        return False
    cap, unit, balance = _balance_qty_cap(order)
    if qty < 1 or qty > cap:
        return show_balance_quantity(oid, chat_id, message_id)
    order["qty"] = qty
    order["total"] = unit * qty
    order["unit_price"] = unit
    order["awaiting_balance_confirm"] = True
    pending[oid] = order
    save_db(PENDING_FILE, pending)

    text = f"✅ <b>Confirm Purchase</b>\n\n"
    text += f"{E_STORE} Item: <b>{html.escape(_order_base_name(order))}</b>\n"
    text += f"{E_QTY} Quantity: <b>{qty}</b>\n"
    text += f"{E_PRICE} Unit Price: <b>{unit:,} MMK</b>\n"
    text += f"{E_TOTAL} Total: <b>{unit * qty:,} MMK</b>\n"
    text += f"{E_BALANCE_AMOUNT} Current Balance: <b>{balance:,} MMK</b>\n"
    text += f"{E_BALANCE_AMOUNT} Balance After Purchase: <b>{balance - unit * qty:,} MMK</b>\n\n"
    text += "Confirm နှိပ်မှ balance ဖြတ်ပြီး item ပို့ပေးပါမယ်။"
    kb = {"inline_keyboard": [
        [{"text": "✅ Confirm", "callback_data": f"balconfirm_{oid}", "style": "success"},
         {"text": "❌ Cancel", "callback_data": f"balcancel_{oid}", "style": "danger"}],
        [{"text": "Change Quantity", "callback_data": f"balbackqty_{oid}"}],
    ]}
    send_styled(chat_id, text, kb, message_id)
    return True

def _balance_confirm_expired(uid, chat_id, message_id):
    send_styled(chat_id, "⚠️ <b>This confirmation has expired.</b>\nNo balance was deducted. Please choose the item again.", get_main_menu(uid), message_id)

def handle_balance_callback(data, uid, chat_id, message_id):
    """balqty_/balconfirm_/balcancel_/balbackqty_/balshot_ callbacks."""
    parts = data.split("_")
    action, oid = parts[0], parts[1] if len(parts) > 1 else ""
    pending = load_db(PENDING_FILE)
    order = pending.get(oid)
    if not order or order.get("uid") != uid or not order.get("awaiting_balance_confirm"):
        _balance_confirm_expired(uid, chat_id, message_id)
        return

    if action == "balcancel":
        del pending[oid]
        save_db(PENDING_FILE, pending)
        send_styled(chat_id, "❌ <b>Order cancelled.</b>\nNo balance was deducted.", get_main_menu(uid), message_id)
        return

    if action == "balshot":
        order.pop("awaiting_balance_confirm", None)
        pending[oid] = order
        save_db(PENDING_FILE, pending)
        text = f"{E_STORE} <b>{html.escape(order_item_name(order))}</b>\n"
        text += f"{E_ORDER} Order ID: #{oid}\n"
        text += f"{E_PRICE} Total: <b>{int(order.get('total', 0)):,} MMK</b>\n\n"
        text += "Select Payment Method:"
        send_styled(chat_id, text, payment_method_keyboard(oid), message_id)
        return

    if action == "balbackqty":
        show_balance_quantity(oid, chat_id, message_id)
        return

    if action == "balqty":
        try:
            qty = int(parts[2])
        except (IndexError, ValueError):
            _balance_confirm_expired(uid, chat_id, message_id)
            return
        show_balance_confirmation(oid, qty, chat_id, message_id)
        return

    if action == "balconfirm":
        # Re-validate stock and balance at confirm time; consume the
        # confirmation first so a double tap cannot charge twice.
        qty = int(order.get("qty", 1) or 1)
        unit = _order_unit_price(order)
        balance = get_balance_data(uid)["balance"]
        if not unit or qty > _order_stock_cap(order):
            del pending[oid]
            save_db(PENDING_FILE, pending)
            send_styled(chat_id, "⚠️ <b>Out of Stock!</b>\nStock မလောက်တော့ပါ။ No balance was deducted.", get_main_menu(uid), message_id)
            return
        order["total"] = unit * qty
        order["unit_price"] = unit
        if balance < order["total"]:
            order.pop("awaiting_balance_confirm", None)
            pending[oid] = order
            save_db(PENDING_FILE, pending)
            text = f"⚠️ <b>Insufficient balance.</b>\nYour Balance: <b>{balance:,} MMK</b>\nTotal: <b>{order['total']:,} MMK</b>\n\nSelect Payment Method:"
            send_styled(chat_id, text, payment_method_keyboard(oid), message_id)
            return
        order.pop("awaiting_balance_confirm", None)
        pending[oid] = order
        save_db(PENDING_FILE, pending)

        status, detail, balance_record = attempt_balance_payment(oid)
        if status == "paid":
            message = f"{E_VERIFIED} <b>Order Auto-Approved!</b>\n\n"
            message += f"{E_BALANCE} Your balance was used successfully.\n"
            message += f"{E_BALANCE_AMOUNT} Remaining Balance: <b>{balance_record['balance']:,} MMK</b>\n\n"
            message += f"{E_NOTICE} Product information has been sent to you."
            send_styled(chat_id, message, get_main_menu(uid), message_id)
        elif status == "insufficient":
            send_styled(chat_id, "⚠️ <b>Insufficient balance.</b>\nNo balance was deducted.", get_main_menu(uid), message_id)
        else:
            message = f"⚠️ <b>Automatic delivery could not be completed.</b>\n\n{detail}\nYour balance has been refunded. Please contact admin or try again later."
            send_styled(chat_id, message, contact_admin_kb("back_home"), message_id)
        return

def try_auto_balance_checkout(oid, chat_id, message_id=None):
    """Balance buyers choose quantity + confirm first; never charge instantly.

    Returns True when the quantity screen was shown (balance covers at
    least 1 unit). Returns False when balance is insufficient, so the
    caller falls through to the usual screenshot payment flow.
    """
    return show_balance_quantity(oid, chat_id, message_id)

# --- VPN API Logic ---


# Outline keys come from admin-filled stock (ss:// links). No Outline API is used.
def outline_server_label(server):
    info = OUTLINE_SERVERS.get(server)
    return f"{info[0]} {info[1]}" if info else "Unknown server"

def _stock_item_text(item):
    if isinstance(item, dict):
        return str(item.get("data", "")).strip()
    return str(item).strip()

def deliver_outline_stock(oid, order, heading):
    """Send qty Outline keys from stock. Returns (delivered, detail)."""
    prod_type = order.get("product", "")
    qty = int(order.get("qty", 1))
    items = pop_stock_many(prod_type, qty)
    if items is None:
        return False, "Outline key is out of stock"
    keys = [_stock_item_text(item) for item in items]
    if any(not key.startswith("ss://") for key in keys):
        restore_stock_many(prod_type, items)
        return False, "Outline stock format is invalid. Please contact admin."
    icon, product_name, plan_desc = PROD_INFO.get(
        prod_type, (E_OUTLINE, "Outline VPN", f"{order.get('gb', '')} GB | 1 Month"))
    links_text = "\n\n".join(
        f"{E_LINK} Key {i + 1}:\n<code>{html.escape(key)}</code>"
        for i, key in enumerate(keys))
    message = f"{E_VERIFIED} <b>{heading}</b>\n\n"
    message += f"{icon} <b>{product_name} — {plan_desc}</b>\n"
    message += f"{E_ORDER} Order ID: #{oid}\n\n"
    message += f"Here are your Outline VPN keys:\n\n{links_text}\n\n"
    message += f"{E_BULB} <b>How to use:</b>\n1. Copy key.\n2. Open Outline App.\n3. Click {E_PLUS} to add server."
    try:
        bot.send_message(order["uid"], message, parse_mode="HTML")
    except Exception:
        restore_stock_many(prod_type, items)
        raise
    return True, "Outline keys sent"

def generate_3xui_keys(days, gb, user_id, qty):
    session = requests.Session()
    try:
        login_res = session.post(f"{XUI_URL}/login", data={"username": XUI_USERNAME, "password": XUI_PASSWORD}, verify=False, timeout=10)
        if not login_res.json().get('success'): return []
        sub_links = []
        add_client_url = f"{XUI_URL}/panel/api/inbounds/addClient"
        total_bytes = int(gb) * 1024 * 1024 * 1024
        expiry_time = int((time.time() + (days * 86400)) * 1000)
        for _ in range(qty):
            client_uuid = str(uuid.uuid4())
            sub_id = ''.join(random.choices(string.ascii_lowercase + string.digits, k=16))
            payload = {"id": INBOUND_ID, "settings": json.dumps({"clients": [{"id": client_uuid, "flow": "xtls-rprx-vision", "email": f"FX-{user_id}-{uuid.uuid4().hex[:8]}", "totalGB": total_bytes, "expiryTime": expiry_time, "enable": True, "tgId": "", "subId": sub_id}]})}
            res = session.post(add_client_url, json=payload, headers={"Accept": "application/json", "Content-Type": "application/json"}, verify=False, timeout=15)
            if res.json().get('success'): sub_links.append(f"{SUB_URL_BASE}{sub_id}")
            time.sleep(0.5)
        return sub_links
    except: return []

PEACOCK_DESCRIPTION = (
    "🎬 <b>Peacock TV + Apple TV Bundle (2-in-1)</b> 🔥 တစ်ခုဝယ်ရုံနဲ့ Platform (၂) ခုလုံးကို ဈေးသက်သာစွာ ကြည့်ရှုနိုင်မယ့် Combo Plan!\n"
    "🍎 <b>Apple TV:</b> Apple Originals Series &amp; Movies (No Ads + Offline Download) + F1 &amp; MLS Live\n"
    "🦚 <b>Peacock TV:</b> Universal Movies, NBC/Bravo Shows + Premier League, NFL, NBA Live Sports\n"
    "✅ <b>အာမခံချက်:</b> 100% Official Account + Full Warranty &amp; Support\n"
    "📱 <b>အသုံးပြုပုံ:</b> App (၂) ခုလုံးတွင် သီးခြားစီ Login ဝင်ကြည့်ရမည် (Peacock အတွက် US VPN လိုအပ်ပါသည်)\n\n"
    "<b>Device အရေအတွက်အနေဖြင့်</b>\n"
    "Peacock TV အတွက် - ၆ လုံး\n"
    "Apple TV အတွက် - ၃ လုံး"
)

# --- Handlers ---

@bot.message_handler(commands=['alert'])
def alert_cmd(m):
    if not is_admin(m.from_user.id):
        return

    sent = bot.reply_to(
        m,
        "<b>Alert message ကို ယခုပို့ပါ။</b>\n\nPremium custom emoji၊ text formatting၊ photo၊ video သို့မဟုတ် document ပါပါကလည်း original အတိုင်း user များထံပို့ပေးပါမည်.",
        parse_mode="HTML"
    )
    register_next_step(sent, broadcast_alert)

def broadcast_alert(message):
    if not is_admin(message.from_user.id):
        return

    users = load_db(USERS_FILE)
    sent_count = 0
    failed_count = 0

    for uid_text in users:
        try:
            target_uid = int(uid_text)
            # copyMessage preserves the original message entities, including custom premium emojis.
            response = requests.post(
                f"https://api.telegram.org/bot{API_TOKEN}/copyMessage",
                json={
                    "chat_id": target_uid,
                    "from_chat_id": message.chat.id,
                    "message_id": message.message_id
                },
                timeout=20
            )
            if response.json().get("ok"):
                sent_count += 1
            else:
                failed_count += 1
        except Exception:
            failed_count += 1

    bot.send_message(
        message.from_user.id,
        f"{E_NOTICE} <b>Alert Broadcast Complete</b>\n\n"
        f"✅ Sent: <b>{sent_count}</b>\n"
        f"⚠️ Failed: <b>{failed_count}</b>",
        parse_mode="HTML"
    )

@bot.message_handler(commands=['clearstock'])
def clear_stock_cmd(m):
    if not is_admin(m.from_user.id):
        return
    if "CONFIRM" not in (m.text or ""):
        bot.reply_to(m, "⚠️ This deletes ALL stock. A backup is saved first.\nSend <code>/clearstock CONFIRM</code> to continue.", parse_mode="HTML")
        return
    backup_path = backup_db_file(STOCK_FILE, "stock-before-clear")
    save_db(STOCK_FILE, {})
    note = f"\nBackup saved: <code>{os.path.basename(backup_path)}</code>" if backup_path else ""
    bot.reply_to(m, f"✅ <b>All stock has been successfully cleared.</b>{note}", parse_mode="HTML")

@bot.message_handler(commands=['datastatus'])
def data_status_cmd(m):
    """Admin check after a restart: confirm balances/history/stock survived."""
    if not is_admin(m.from_user.id):
        return
    balances = load_db(BALANCE_FILE)
    total_balance = 0
    for record in balances.values():
        try:
            total_balance += int(record.get("balance", 0)) if isinstance(record, dict) else int(record)
        except Exception:
            pass
    stock = load_db(STOCK_FILE)
    stock_lines = [f"• {name}: {len(items)}" for name, items in sorted(stock.items()) if items]
    history = load_db(HISTORY_FILE)
    history_count = sum(len(v) for v in history.values() if isinstance(v, list))
    users = load_db(USERS_FILE)
    text = "<b>Bot data status</b>\n"
    text += f"Data folder: <code>{html.escape(DATA_DIR)}</code>\n"
    text += f"Users: <b>{len(users)}</b>\n"
    text += f"Balance accounts: <b>{len(balances)}</b> (total {total_balance:,} MMK)\n"
    text += f"Purchase history records: <b>{history_count}</b>\n"
    _tickets = load_db(TICKETS_FILE).get("tickets", {})
    _open_t = sum(1 for t in _tickets.values() if t.get("status") == "open")
    text += f"Tickets: <b>{len(_tickets)}</b> (open {_open_t})\n"
    text += "<b>Stock:</b>\n" + ("\n".join(stock_lines) if stock_lines else "• (empty)")
    bot.reply_to(m, text, parse_mode="HTML")

# --- Access Generation for Admin ---
@bot.message_handler(commands=['genkey'])
def genkey_cmd(m):
    if not is_admin(m.from_user.id): return
    try:
        qty = int(m.text.split()[1])
    except:
        qty = 1
        
    db = load_db(KEYS_FILE)
    if "keys" not in db: db["keys"] = []
    
    new_keys = []
    for _ in range(qty):
        k = f"FX-{uuid.uuid4().hex[:6].upper()}"
        db["keys"].append(k)
        new_keys.append(k)
        
    save_db(KEYS_FILE, db)
    keys_str = "\n".join([f"<code>{k}</code>" for k in new_keys])
    bot.reply_to(m, f"✅ <b>Generated {qty} Keys:</b>\n\n{keys_str}", parse_mode="HTML")

@bot.message_handler(commands=['add'])
def add_balance_cmd(m):
    if not is_admin(m.from_user.id):
        return

    try:
        _, target_uid_text, amount_text = m.text.split(maxsplit=2)
        target_uid = int(target_uid_text)
        amount = int(amount_text.replace(',', ''))
        if amount <= 0:
            raise ValueError
    except (ValueError, IndexError):
        bot.reply_to(m, "⚠️ Format: <code>/add USER_ID AMOUNT</code>\nExample: <code>/add 123456789 5000</code>", parse_mode="HTML")
        return

    record = add_balance(target_uid, amount)

    # A manual admin credit completes any outstanding top-up request for this user.
    pending = load_db(PENDING_FILE)
    completed_order_ids = [
        oid for oid, order in pending.items()
        if order.get('uid') == target_uid and order.get('product') == 'balance_topup' and order.get('total') == amount
    ]
    for oid in completed_order_ids:
        del pending[oid]
    save_db(PENDING_FILE, pending)

    tz = pytz.timezone('Asia/Yangon')
    date_str = datetime.now(tz).strftime('%Y-%m-%d')
    add_order_history(target_uid, f"TOPUP-{int(time.time())}", f"Balance top-up {amount:,} MMK", "confirmed", date_str)

    success_text = f"{E_TOPUP_SUCCESS} <b>ငွေဖြည့်သွင်းမှု အောင်မြင်ပါသည်</b>\n\n"
    success_text += f"{E_BALANCE_AMOUNT} <b>Amount:</b> {amount:,} MMK\n"
    success_text += f"{E_BALANCE_AMOUNT} <b>Balance:</b> {record['balance']:,} MMK"
    try:
        bot.send_message(target_uid, success_text, parse_mode="HTML")
    except Exception as error:
        bot.reply_to(m, f"⚠️ Balance added, but user notification could not be sent: {error}", parse_mode="HTML")
        return

    bot.reply_to(m, f"✅ <b>{amount:,} MMK added successfully.</b>\nUser ID: <code>{target_uid}</code>\nNew Balance: <b>{record['balance']:,} MMK</b>", parse_mode="HTML")

@bot.message_handler(commands=['balances'])
def balances_cmd(m):
    if not is_admin(m.from_user.id):
        return
    text, kb = admin_balances_screen(0)
    send_styled(m.chat.id, text, kb)

@bot.message_handler(commands=['deduct'])
def deduct_balance_cmd(m):
    if not is_admin(m.from_user.id):
        return
    try:
        _, target_uid_text, amount_text = m.text.split(maxsplit=2)
        target_uid = int(target_uid_text)
        amount = int(amount_text.replace(',', ''))
        if amount <= 0:
            raise ValueError
    except (ValueError, IndexError):
        bot.reply_to(m, "⚠️ Format: <code>/deduct USER_ID AMOUNT</code>\nExample: <code>/deduct 123456789 5000</code>\nဒါမှမဟုတ် Main Menu က <b>User Balances</b> ကနေ နုတ်ပါ။", parse_mode="HTML")
        return
    balance = get_balance_data(target_uid)["balance"]
    if amount > balance:
        bot.reply_to(m, f"⚠️ Balance မလောက်ပါ။ User <code>{target_uid}</code> လက်ကျန် <b>{balance:,} MMK</b> ပဲ ရှိပါတယ်။", parse_mode="HTML")
        return
    text = f"⚠️ <b>Confirm deduction</b>\n\nUser ID: <code>{target_uid}</code>\n"
    text += f"Deduct: <b>{amount:,} MMK</b>\n"
    text += f"Balance: {balance:,} MMK ➜ <b>{balance - amount:,} MMK</b>"
    kb = {"inline_keyboard": [
        [{"text": f"✅ Confirm Deduct {amount:,} MMK", "callback_data": f"admin_bal_deduct_confirm_{target_uid}_{amount}", "style": "danger"}],
        [{"text": "Cancel", "callback_data": f"admin_bal_user_{target_uid}", "icon_custom_emoji_id": E_BACK_ID}],
    ]}
    send_styled(m.chat.id, text, kb)


# --- User Access System ---
@bot.message_handler(commands=['access'])
def access_cmd(m):
    if check_access(m.from_user.id):
        bot.reply_to(m, "✅ You already have access to the bot!")
    else:
        send_join_gate(m.chat.id)

@bot.message_handler(commands=['start'])
def start_cmd(m):
    uid = m.from_user.id
    add_user(uid, m.from_user.first_name)
    if not check_access(uid):
        send_join_gate(m.chat.id)
        return
    
    img_url = ""
    
    tz = pytz.timezone('Asia/Yangon')
    now = datetime.now(tz).strftime("%A, %B %d")
    
    reply_markup = get_reply_keyboard()
    
    caption = f"{m.from_user.first_name} — Hope your day is going smoothly\nTime: <i>{now}</i>.\n\n{E_TIP} <b>Tip:</b> Use the menu below your message box."
    send_photo_with_raw_keyboard(m.chat.id, img_url, caption, reply_markup)
    send_styled(m.chat.id, f"{E_STORE} <b>Discover our products:</b>", get_main_menu(uid))

def process_topup_amount(message):
    if not check_access(message.from_user.id):
        return

    try:
        amount = int(message.text.strip().replace(',', ''))
        if amount <= 0:
            raise ValueError
    except (ValueError, AttributeError):
        sent = bot.send_message(
            message.chat.id,
            f"{E_TOPUP_PROMPT} <b>မှန်ကန်သော ငွေပမာဏကို ရိုက်ပို့ပါ</b>",
            parse_mode="HTML"
        )
        register_next_step(sent, process_topup_amount)
        return

    oid = ''.join(random.choices(string.digits, k=5))
    pending = load_db(PENDING_FILE)
    pending[oid] = {
        "uid": message.from_user.id,
        "username": message.from_user.username or message.from_user.first_name or "No username",
        "product": "balance_topup",
        "total": amount,
        "qty": 1,
        "gb": 0,
        "server": "none",
        "payment_method": "Not selected"
    }
    save_db(PENDING_FILE, pending)

    summary = f"{E_TOPUP} <b>ငွေဖြည့်ထားရန်</b>\n\n"
    summary += f"{E_PRICE} <b>Amount:</b> {amount:,} MMK\n"
    summary += f"{E_ORDER} <b>Order ID:</b> #{oid}\n\n"
    summary += "Select Payment Method:"
    send_styled(message.chat.id, summary, payment_method_keyboard(oid))

# --- Ticket system -------------------------------------------------------
# One open ticket per user. User messages relay to both admins; admins reply
# or close from buttons. Precedence: a registered next-step flow (top-up
# amount, stock add, VPN qty, admin reply/deduct, broadcast) always wins over
# ticket relay; a photo goes to the ticket while one is open, unless its
# caption says payment/slip, in which case it is treated as a payment slip.
TICKET_AUTO_TEXT = (
    "Niko Store Bot ကိုအသုံးပြုခြင်းအတွက် အထူးပင်ကျေးဇူးတင်ရှိပါသည်။\n"
    "လူကြီးမင်းအနေနဲ့ ဝယ်ယူထားသော Premium နှင့်ပက်သက်၍ Report ဝင်လိုပါက\n"
    "လူကြီးမင်းဝယ်ယူထားသော Premium Product Info များကို Copy ကာ ဤ Ticket Chat တွင်ပို့ဆောင်ပေးပါ။\n"
    "ထိုသို့မဟုတ်ဘဲ Premium Product နှင့်ပက်သက်၍ နားမလည်တာမျိုးရှိပါက လူကြီးမင်း သိလိုသောPremium အကြောင်းကို မေးမြန်းပါ။ 30 မိနစ် - 45 မိနစ်အတွင်း ဤ Ticket Chat တွင် စာပြန်ပေးပါမည်။"
)

def _ticket_now():
    return datetime.now(pytz.timezone('Asia/Yangon')).strftime("%Y-%m-%d %H:%M")

def _load_tickets():
    db = load_db(TICKETS_FILE)
    if not isinstance(db, dict) or "tickets" not in db:
        db = {"next_id": 1, "tickets": {}}
    return db

def _open_ticket_for(uid):
    for ticket in _load_tickets()["tickets"].values():
        if ticket.get("uid") == uid and ticket.get("status") == "open":
            return ticket
    return None

def _ticket_admin_kb(ticket_id):
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton("↩️ Reply", callback_data=f"ticket_reply_{ticket_id}"),
        types.InlineKeyboardButton("🔒 Close Ticket", callback_data=f"ticket_close_{ticket_id}"),
    )
    markup.row(types.InlineKeyboardButton("📜 History", callback_data=f"ticket_view_{ticket_id}"))
    return markup

def _ticket_user_kb():
    return {"inline_keyboard": [
        [{"text": "📜 My Ticket History", "callback_data": "ticket_history", "icon_custom_emoji_id": E_TICKET_ID}],
        [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}],
    ]}

def _append_ticket_message(ticket_id, sender, uid, name, text=None, photo_file_id=None, caption=None):
    db = _load_tickets()
    ticket = db["tickets"].get(str(ticket_id))
    if not ticket or ticket.get("status") != "open":
        return None
    ticket.setdefault("messages", []).append({
        "from": sender, "uid": uid, "name": name or "",
        "text": text or "", "photo_file_id": photo_file_id,
        "caption": caption or "", "at": _ticket_now(),
    })
    db["tickets"][str(ticket_id)] = ticket
    save_db(TICKETS_FILE, db)
    return ticket

def _relay_ticket_to_admins(ticket, text=None, photo_file_id=None, caption=None):
    header = (f"{E_TICKET} <b>Ticket #{ticket['id']}</b>\n"
              f"{E_MYINFO} <b>User:</b> {html.escape(str(ticket.get('name') or ''))} "
              f"(<code>{ticket.get('uid')}</code>)")
    for admin_id in ADMIN_IDS:
        try:
            if photo_file_id:
                cap = header
                if caption:
                    cap += f"\n\n{html.escape(caption)}"
                bot.send_photo(admin_id, photo_file_id, caption=cap,
                               parse_mode="HTML", reply_markup=_ticket_admin_kb(ticket["id"]))
            else:
                bot.send_message(admin_id, header + f"\n\n{html.escape(text or '')}",
                                 parse_mode="HTML", reply_markup=_ticket_admin_kb(ticket["id"]))
        except Exception as error:
            print(f"[ticket] relay to admin {admin_id} failed: {error}")

def open_or_continue_ticket(uid, chat_id, name, username, message_id=None):
    ticket = _open_ticket_for(uid)
    created = False
    if not ticket:
        db = _load_tickets()
        ticket_id = int(db.get("next_id", 1))
        db["next_id"] = ticket_id + 1
        ticket = {
            "id": ticket_id, "uid": uid, "name": name or "",
            "username": username or "", "status": "open",
            "created_at": _ticket_now(), "closed_at": None,
            "closed_by": None, "messages": [],
        }
        db["tickets"][str(ticket_id)] = ticket
        save_db(TICKETS_FILE, db)
        created = True
    text = f"{E_TICKET} <b>Ticket #{ticket['id']}</b>\n\n" + html.escape(TICKET_AUTO_TEXT)
    send_styled(chat_id, text, _ticket_user_kb(), message_id)
    if created:
        _relay_ticket_to_admins(ticket, text="🆕 Ticket အသစ် ဖွင့်လိုက်ပါသည်။")
    return ticket

def _ticket_history_text(ticket):
    lines = [f"{E_TICKET} <b>Ticket #{ticket['id']}</b> — {html.escape(str(ticket.get('status', '')))}",
             f"{E_MYINFO} User: {html.escape(str(ticket.get('name') or ''))} (<code>{ticket.get('uid')}</code>)",
             f"Opened: {html.escape(str(ticket.get('created_at') or ''))}"]
    if ticket.get("closed_at"):
        lines.append(f"Closed: {html.escape(str(ticket['closed_at']))}")
    lines.append("")
    for msg in ticket.get("messages", []):
        who = "Admin" if msg.get("from") == "admin" else "User"
        body = msg.get("text") or msg.get("caption") or ""
        if msg.get("photo_file_id"):
            body = ("[Photo] " + body).strip()
        lines.append(f"<b>{who}</b> ({html.escape(str(msg.get('at') or ''))}): {html.escape(body)}")
    if not ticket.get("messages"):
        lines.append("(No messages yet)")
    return "\n".join(lines)[:3900]

def process_ticket_admin_reply(message, ticket_id):
    if not is_admin(message.from_user.id):
        return
    db = _load_tickets()
    ticket = db["tickets"].get(str(ticket_id))
    if not ticket or ticket.get("status") != "open":
        bot.reply_to(message, "⚠️ ဒီ ticket က ပိတ်ပြီးသားပါ။")
        return
    photo_file_id = message.photo[-1].file_id if getattr(message, "photo", None) else None
    text = message.text or ""
    caption = message.caption or ""
    if not text and not photo_file_id:
        sent = bot.reply_to(message, "✍️ Reply စာ ရိုက်ပို့ပါ (ဒါမှမဟုတ် photo ပို့ပါ):")
        register_next_step(sent, process_ticket_admin_reply, ticket_id)
        return
    _append_ticket_message(ticket_id, "admin", message.from_user.id,
                           message.from_user.first_name, text=text,
                           photo_file_id=photo_file_id, caption=caption)
    header = f"{E_TICKET} <b>Ticket #{ticket_id} — Admin Reply</b>"
    try:
        if photo_file_id:
            cap = header + (f"\n\n{html.escape(caption)}" if caption else "")
            bot.send_photo(ticket["uid"], photo_file_id, caption=cap, parse_mode="HTML")
        else:
            bot.send_message(ticket["uid"], header + f"\n\n{html.escape(text)}", parse_mode="HTML")
        bot.reply_to(message, f"✅ Ticket #{ticket_id} ကို reply ပို့ပြီးပါပြီ။",
                     reply_markup=_ticket_admin_kb(ticket_id))
    except Exception as error:
        bot.reply_to(message, f"⚠️ Reply ပို့မရပါ: {error}")

def handle_ticket_callback(data, call, uid, cid, mid):
    """Ticket callbacks. Returns True if handled."""
    if data == "ticket_open":
        open_or_continue_ticket(uid, cid, call.from_user.first_name,
                                call.from_user.username, mid)
        return True
    if data == "ticket_history":
        mine = [t for t in _load_tickets()["tickets"].values() if t.get("uid") == uid]
        mine.sort(key=lambda t: t.get("id", 0), reverse=True)
        if not mine:
            send_styled(cid, f"{E_TICKET} <b>My Ticket History</b>\n\nTicket မရှိသေးပါ။",
                        _ticket_user_kb(), mid)
            return True
        rows = [[{"text": f"Ticket #{t['id']} — {t.get('status')} — {t.get('created_at')}",
                  "callback_data": f"ticket_my_{t['id']}", "icon_custom_emoji_id": E_TICKET_ID}]
                for t in mine[:20]]
        rows.append([{"text": "Back", "callback_data": "ticket_open",
                      "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
        send_styled(cid, f"{E_TICKET} <b>My Ticket History</b>", {"inline_keyboard": rows}, mid)
        return True
    if data.startswith("ticket_my_"):
        ticket = _load_tickets()["tickets"].get(data.rsplit("_", 1)[1])
        if not ticket or ticket.get("uid") != uid:
            send_styled(cid, "⚠️ Ticket မတွေ့ပါ။", _ticket_user_kb(), mid)
            return True
        send_styled(cid, _ticket_history_text(ticket), _ticket_user_kb(), mid)
        return True
    if data == "admin_tickets":
        if not is_admin(uid):
            return True
        tickets = sorted(_load_tickets()["tickets"].values(),
                           key=lambda t: (t.get("status") != "open", -int(t.get("id", 0))))
        if not tickets:
            send_styled(cid, f"{E_TICKET} <b>Tickets</b>\n\nTicket မရှိသေးပါ။",
                        get_main_menu(uid), mid)
            return True
        rows = [[{"text": f"#{t['id']} {t.get('status')} — {t.get('name') or t.get('uid')} — {t.get('created_at')}",
                  "callback_data": f"ticket_view_{t['id']}", "icon_custom_emoji_id": E_TICKET_ID}]
                for t in tickets[:30]]
        rows.append([{"text": "Back", "callback_data": "back_home",
                      "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
        send_styled(cid, f"{E_TICKET} <b>Tickets</b> (open အရင် ပြထားပါတယ်)",
                    {"inline_keyboard": rows}, mid)
        return True
    if data.startswith(("ticket_view_", "ticket_reply_", "ticket_close_")):
        if not is_admin(uid):
            send_styled(cid, "⚠️ Admin only.", get_main_menu(uid), mid)
            return True
        ticket_id = data.rsplit("_", 1)[1]
        ticket = _load_tickets()["tickets"].get(ticket_id)
        if not ticket:
            send_styled(cid, "⚠️ Ticket မတွေ့ပါ။", get_main_menu(uid), mid)
            return True
        if data.startswith("ticket_view_"):
            kb = {"inline_keyboard": []}
            if ticket.get("status") == "open":
                kb["inline_keyboard"].append([
                    {"text": "↩️ Reply", "callback_data": f"ticket_reply_{ticket_id}"},
                    {"text": "🔒 Close Ticket", "callback_data": f"ticket_close_{ticket_id}", "style": "danger"},
                ])
            kb["inline_keyboard"].append([{"text": "Back", "callback_data": "admin_tickets",
                                           "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
            send_styled(cid, _ticket_history_text(ticket), kb, mid)
            return True
        if ticket.get("status") != "open":
            send_styled(cid, f"⚠️ Ticket #{ticket_id} က ပိတ်ပြီးသားပါ။", get_main_menu(uid), mid)
            return True
        if data.startswith("ticket_reply_"):
            sent = bot.send_message(
                cid,
                f"✍️ <b>Ticket #{ticket_id}</b> (User <code>{ticket.get('uid')}</code>) ကို reply ရိုက်ပို့ပါ:",
                parse_mode="HTML")
            register_next_step(sent, process_ticket_admin_reply, int(ticket_id))
            return True
        # ticket_close_
        db = _load_tickets()
        ticket = db["tickets"][ticket_id]
        ticket["status"] = "closed"
        ticket["closed_at"] = _ticket_now()
        ticket["closed_by"] = uid
        db["tickets"][ticket_id] = ticket
        save_db(TICKETS_FILE, db)
        try:
            bot.send_message(
                ticket["uid"],
                f"{E_TICKET} <b>Ticket #{ticket_id} ကို Admin က ပိတ်လိုက်ပါပြီ။</b>\n"
                "နောက်ထပ် မေးစရာရှိရင် Main Menu က <b>Ticket</b> button ကို နှိပ်ပြီး ticket အသစ် ဖွင့်နိုင်ပါတယ်။",
                parse_mode="HTML")
        except Exception:
            pass
        send_styled(cid, f"🔒 <b>Ticket #{ticket_id} ပိတ်ပြီးပါပြီ။</b>", get_main_menu(uid), mid)
        return True
    return False

@bot.message_handler(func=lambda m: bool(m.text) and not m.text.startswith("/")
                     and not is_admin(m.from_user.id)
                     and m.chat.id not in _pending_next_step_chats
                     and _open_ticket_for(m.from_user.id) is not None)
def ticket_text_relay(m):
    uid = m.from_user.id
    if not check_access(uid):
        send_join_gate(m.chat.id)
        return
    ticket = _open_ticket_for(uid)
    if not ticket:
        return
    _append_ticket_message(ticket["id"], "user", uid, m.from_user.first_name, text=m.text)
    _relay_ticket_to_admins(ticket, text=m.text)
    bot.reply_to(m, f"{E_TICKET} <b>Ticket #{ticket['id']}</b> သို့ ပို့ပြီးပါပြီ။ Admin က 30-45 မိနစ်အတွင်း စာပြန်ပေးပါမည်။",
                 parse_mode="HTML")

@bot.message_handler(func=lambda m: m.text and any(btn in m.text for btn in ["Discover", "Contact", "My Info", "History", "Help", "Main Menu", "ငွေဖြည့်ထားရန်", "လက်ကျန်ငွေ"]))
def text_reply(m):
    uid = m.from_user.id
    text = m.text
    if not check_access(uid):
        send_join_gate(m.chat.id)
        return
    if "ငွေဖြည့်ထားရန်" in text:
        sent = bot.send_message(
            m.chat.id,
            f"{E_TOPUP_PROMPT} <b>ဖြည့်သွင်းလိုသည့် ငွေပမာဏ ရိုက်ပို့ပါ</b>",
            parse_mode="HTML"
        )
        register_next_step(sent, process_topup_amount)

    elif "လက်ကျန်ငွေ" in text:
        balance_data = get_balance_data(uid)
        msg = f"{E_BALANCE} <b>လက်ကျန်ငွေ</b>\n\n"
        msg += f"{E_BALANCE_USER} <b>User ID:</b> <code>{uid}</code>\n"
        msg += f"{E_BALANCE_AMOUNT} <b>Balance:</b> <b>{balance_data['balance']:,} MMK</b>\n"
        msg += f"{E_TOTAL_USAGE} <b>Total Usage:</b> <b>{balance_data['total_usage']:,} MMK</b>"
        send_styled(m.chat.id, msg, contact_admin_kb())

    elif "Discover" in text or "Main Menu" in text:
        # Refresh the persistent lower keyboard, including the new balance buttons.
        refresh_reply_keyboard(m.chat.id)
        msg = f"{E_WELCOME} <b>Welcome to Niko Store Bot!</b>\n\n"
        msg += f"{E_OUTLINE} <b>Outline VPN</b> – Instant keys for lightweight, reliable VPN access.\n"
        msg += f"{E_HIDDIFY} <b>Hiddify / V2Ray</b> – Vless configs for unlimited devices.\n"
        msg += f"{E_EXPRESS} <b>Express VPN</b> – 1 Month / 1 Year.\n"
        msg += f"{E_PROTON} <b>Proton VPN Premium</b> – 1 Month, Device 10.\n"
        msg += f"{E_LETSVPN} <b>Let's VPN</b> – 1 Month.\n"
        msg += f"{E_WINDSCRIBE} <b>Windscribe VPN Pro</b> – 1 Month, Device 3.\n"
        msg += f"{E_PEACOCK} <b>Peacock TV + Apple TV Bundle</b> – 1 Month.\n"
        msg += f"{E_CAPCUT} <b>CapCut Pro</b> – 30 days plan.\n"
        msg += f"{E_ALIGHT} <b>Alight Motion</b> – Private 1 year (email + inbox link).\n"
        msg += f"{E_CHATGPT} <b>ChatGPT</b> – 1 month account upgrade.\n"
        msg += f"{E_GROK} <b>Grok</b> – Super 7 days plan.\n"
        msg += f"{E_YOUTUBE} <b>YouTube</b> – Premium Individual 1 month.\n"
        msg += f"{E_ZOOM} <b>Zoom</b> – 100 participants | 28 days.\n\n"
        msg += f"Choose an option below {E_DOWN}"
        send_styled(m.chat.id, msg, get_main_menu(uid))
        
    elif "Contact" in text:
        msg = "<b>Contact Admin</b>\nNeed help? Reach out anytime:\n@minkhant8792"
        send_styled(m.chat.id, msg, contact_admin_kb())
        
    elif "My Info" in text:
        db = load_db(USERS_FILE)
        joined = db.get(str(uid), {}).get("joined", "Unknown")
        history = load_db(HISTORY_FILE).get(str(uid), [])
        recent_lines = []
        for item in history:
            if isinstance(item, dict) and item.get("status") == "confirmed":
                recent_lines.append(f"• {item.get('desc', 'Unknown Item')} - confirmed")
            elif isinstance(item, str) and "confirmed" in item.lower():
                recent_lines.append(item)
                
        history_text = "\n".join(recent_lines[-10:]) if recent_lines else "No recent orders."
        msg = f"{E_MYINFO} <b>My Info</b>\n\n<b>Name:</b> {m.from_user.first_name}\n<b>ID:</b> <code>{uid}</code>\n<b>Joined at:</b> {joined}\n\n<b>Recent Orders:</b>\n{history_text}"
        send_styled(m.chat.id, msg, contact_admin_kb())
        
    elif "History" in text:
        history = load_db(HISTORY_FILE).get(str(uid), [])
        history_lines = []
        for item in reversed(history): 
            if isinstance(item, dict):
                history_lines.append(f"• #{item.get('oid', 'N/A')} {item.get('desc', 'Unknown')} – {item.get('status', 'unknown')} – {item.get('date', '')}")
            else:
                history_lines.append(str(item))
                
        history_text = "\n".join(history_lines[:15]) if history_lines else "No orders found yet."
        msg = f"{E_ORDER} <b>Order History</b>\n\n{history_text}"
        send_styled(m.chat.id, msg, contact_admin_kb())
        
    elif "Help" in text:
        msg = f"{E_QUESTION} <b>Help</b>\n\n"
        msg += f"{E_OUTLINE} <b>Outline VPN</b> – Instant keys for lightweight, reliable VPN access.\n"
        msg += f"{E_HIDDIFY} <b>Hiddify / V2Ray</b> – Vless configs for unlimited devices.\n"
        msg += f"{E_LETSVPN} <b>Let's VPN</b> – 1 Month.\n"
        msg += f"{E_WINDSCRIBE} <b>Windscribe VPN Pro</b> – 1 Month, Device 3.\n"
        msg += f"{E_PEACOCK} <b>Peacock TV + Apple TV Bundle</b> – 1 Month.\n"
        msg += f"{E_TICKET} <b>Ticket</b> – Report / မေးမြန်းရန် Ticket button ကို နှိပ်ပါ။\n"
        msg += f"{E_CAPCUT} <b>CapCut Pro</b> – 30 days plan (pay → screenshot)\n"
        msg += f"{E_ALIGHT} <b>Alight Motion</b> – Private 1 year (pay → screenshot)\n"
        msg += f"{E_CHATGPT} <b>ChatGPT</b> – 1 month account upgrade\n"
        msg += f"{E_GROK} <b>Grok</b> – Super 7 days (pay → screenshot)\n"
        msg += f"{E_YOUTUBE} <b>YouTube</b> – Premium Individual 1 month (pay → screenshot)\n"
        msg += f"{E_ZOOM} <b>Zoom</b> – 100p | 28 days (pay → screenshot)\n\n"
        msg += "Choose a product → Select plan → Pay → Send payment screenshot.\n\n"
        msg += "<b>Payment:</b> Transfer to the Wave Pay or KPay account shown. Then send a screenshot of the payment confirmation. Your order is verified automatically.\n\n"
        msg += "<b>Support:</b> Contact @minkhant8792 if you have questions."
        send_styled(m.chat.id, msg, contact_admin_kb())

@bot.callback_query_handler(func=lambda call: True)
def query_handler(call):
    try: bot.answer_callback_query(call.id)
    except: pass
    
    uid, cid, mid = call.from_user.id, call.message.chat.id, call.message.message_id
    data = call.data

    if data == "verify_join":
        if is_group_member(uid, force=True):
            send_styled(cid, "✅ <b>Verified!</b>\n\n" + f"{E_STORE} <b>Discover our products:</b>", get_main_menu(uid), mid)
        else:
            send_join_gate(cid, mid, not_joined_yet=True)
        return

    if not check_access(uid):
        send_join_gate(cid, mid)
        return

    _vkey = _visibility_key_for_callback(data)
    if _vkey and is_hidden(_vkey) and not data.startswith(("admin_", "tvis_", "astk_")):
        send_styled(cid, "⚠️ <b>This item is currently unavailable.</b>", get_main_menu(uid), mid)
        return

    if data.startswith("prod_") and data not in ["prod_out", "prod_hid"]:
        stock_map = {
            "prod_capcut": ["capcut"],
            "prod_alight": ["alight"],
            "prod_youtube": ["youtube"],
            "prod_zoom": ["zoom"],
            "prod_chatgpt": ["chatgpt_plus", "chatgpt_renew", "chatgpt_biz"],
            "prod_spotify": ["spotify_2", "spotify_3"],
            "prod_grok": ["grok_7", "grok_15"],
            "prod_gemini": ["gemini_pro", "gemini_veo"],
            "prod_gmail": ["gmail"],
            "prod_japan_tiktok": ["japan_tiktok"],
            "prod_facebook": ["facebook"],
            "prod_tgacc": [package["stock_key"] for package in TGACC_PACKAGES.values()],
            "prod_express": ["express_1m", "express_1y"],
            "prod_proton": ["proton_1m"],
            "prod_letsvpn": ["letsvpn_1m"],
            "prod_windscribe": ["windscribe_1m"],
            "prod_peacock": ["peacock_apple_1m"],
            "prod_netflix": ["netflix_profile"],
            "prod_amazon_prime": ["amazon_prime_6m"],
            "prod_muse_ai": ["muse_ai_1b"]
        }
        if data in stock_map:
            keys = stock_map[data]
            db = load_db(STOCK_FILE)
            if all(len(db.get(k, [])) == 0 for k in keys):
                text = f"⚠️ <b>Out of Stock!</b>\nThis item is currently out of stock.\n\nPlease contact admin to purchase."
                send_styled(cid, text, contact_admin_kb("back_home"), mid)
                return

    if data.startswith(("balqty_", "balconfirm_", "balcancel_", "balbackqty_", "balshot_")):
        handle_balance_callback(data, uid, cid, mid)
        return

    if data == "ticket_open" or data == "ticket_history" or data == "admin_tickets" or data.startswith(("ticket_my_", "ticket_view_", "ticket_reply_", "ticket_close_")):
        handle_ticket_callback(data, call, uid, cid, mid)
        return

    if data == "back_home":
        send_styled(cid, f"{E_STORE} <b>Discover our products:</b>", get_main_menu(uid), mid)
        
    elif data == "out_of_stock":
        text = f"⚠️ <b>Out of Stock!</b>\nThis item is currently out of stock.\n\nPlease contact admin to purchase."
        send_styled(cid, text, contact_admin_kb("back_home"), mid)

    elif data == "prod_out":
        stock_db = load_db(STOCK_FILE)
        kb = {"inline_keyboard": [
            [{"text": stock_label("🇸🇬 Singapore", sum(len(stock_db.get(outline_stock_key("sg", gb), [])) for gb in ALL_OUTLINE_PLANS)), "callback_data": "srv_out_sg"}],
            [{"text": stock_label("🇯🇵 Japan", sum(len(stock_db.get(outline_stock_key("jp", gb), [])) for gb in ALL_OUTLINE_PLANS)), "callback_data": "srv_out_jp"}],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_OUTLINE} <b>Select Outline VPN Server:</b>", kb, mid)

    elif data == "prod_hid":
        kb = {"inline_keyboard": [[{"text": "🇸🇬 Singapore", "callback_data": "srv_hid_sg"}], [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, f"{E_HIDDIFY} <b>Select Hiddify Server:</b>", kb, mid)

    elif data == "prod_express":
        kb = {"inline_keyboard": [
            [plan_stock_button("1 Month | 1,500 MMK", "express_1m", "buy_acc_express_1m_1500", E_EXPRESS_ID, "success")],
            [plan_stock_button("1 Year | 10,000 MMK", "express_1y", "buy_acc_express_1y_10000", E_EXPRESS_ID, "success")],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_EXPRESS} <b>Express VPN:</b>\n\nSelect a plan:", kb, mid)

    elif data == "prod_proton":
        kb = {"inline_keyboard": [
            [plan_stock_button("1 Month | 5,000 MMK", "proton_1m", "buy_acc_proton_1m_5000", E_PROTON_ID, "success")],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        text = f"{E_PROTON} <b>Proton VPN Premium</b>\n"
        text += "• Device - 10\n"
        text += "• ⚠️ <b>Do Not Change Password</b>\n\n"
        text += "Select a plan:"
        send_styled(cid, text, kb, mid)

    elif data == "prod_letsvpn":
        kb = {"inline_keyboard": [
            [plan_stock_button("1 Month - 30,000 Ks", "letsvpn_1m", "buy_acc_letsvpn_1m_30000", E_LETSVPN_ID, "success")],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_LETSVPN} <b>Let's VPN:</b>\n\nSelect a plan:", kb, mid)

    elif data == "prod_windscribe":
        kb = {"inline_keyboard": [
            [plan_stock_button("1 Month - 5,000 Ks", "windscribe_1m", "desc_windscribe_1m", E_WINDSCRIBE_ID, "success")],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_WINDSCRIBE} <b>Windscribe VPN Pro:</b>\n\nSelect a plan:", kb, mid)

    elif data == "desc_windscribe_1m":
        stock_count = len(get_stock("windscribe_1m"))
        if not stock_count:
            send_styled(cid, "⚠️ <b>Out of Stock!</b>\nThis item is currently out of stock.\n\nPlease contact admin to purchase.", contact_admin_kb("prod_windscribe"), mid)
            return
        text = f"{E_WINDSCRIBE} <b>Windscribe VPN Pro</b>\n\n"
        text += f"{E_VERIFIED} <b>Warranty</b> - 1 Month\n"
        text += f"{E_PHONE} <b>Device</b> - 3\n"
        text += f"{E_BULB} <b>Use Device</b> - Mac, Laptop, Android, iOS\n"
        text += f"{E_MYINFO} <b>Account Format</b> - Username : Password\n\n"
        text += f"{E_PRICE} Price: <b>5,000 MMK</b> (× {stock_count})"
        kb = {"inline_keyboard": [
            [{"text": "Buy - 5,000 MMK", "callback_data": "buy_acc_windscribe_1m_5000", "icon_custom_emoji_id": E_WINDSCRIBE_ID, "style": "success"}],
            [{"text": "Back", "callback_data": "prod_windscribe", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, text, kb, mid)

    elif data == "prod_peacock":
        kb = {"inline_keyboard": [
            [plan_stock_button("1 Month - 6,000 Ks", "peacock_apple_1m", "desc_peacock_apple_1m", E_PEACOCK_ID, "success")],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_PEACOCK} <b>Peacock TV + Apple TV Bundle</b> {E_APPLE_TV}:\n\nSelect a plan:", kb, mid)

    elif data == "desc_peacock_apple_1m":
        stock_count = len(get_stock("peacock_apple_1m"))
        if not stock_count:
            send_styled(cid, "⚠️ <b>Out of Stock!</b>\nThis item is currently out of stock.\n\nPlease contact admin to purchase.", contact_admin_kb("prod_peacock"), mid)
            return
        text = PEACOCK_DESCRIPTION
        text += f"\n\n{E_PRICE} Price: <b>6,000 MMK</b> (× {stock_count})"
        kb = {"inline_keyboard": [
            [{"text": "Buy - 6,000 MMK", "callback_data": "buy_acc_peacock_apple_1m_6000", "icon_custom_emoji_id": E_PEACOCK_ID, "style": "success"}],
            [{"text": "Back", "callback_data": "prod_peacock", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, text, kb, mid)

    elif data == "prod_capcut":
        kb = {"inline_keyboard": [[plan_stock_button("Pro | 30 Days | 6,000 MMK", "capcut", "buy_acc_capcut_6000")], [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, f"{E_CAPCUT} <b>CapCut Pro:</b>", kb, mid)

    elif data == "prod_alight":
        kb = {"inline_keyboard": [[plan_stock_button("Private - 1 Year | 1,000 MMK", "alight", "buy_acc_alight_1000")], [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, f"{E_ALIGHT} <b>Alight Motion:</b>", kb, mid)

    elif data == "prod_chatgpt":
        kb = {"inline_keyboard": [
            [plan_stock_button("Plus 1 Month | 20,000 MMK", "chatgpt_plus", "buy_acc_chatgpt_plus_20000")],
            [plan_stock_button("Plus Renew 1 Month | 35,000 MMK", "chatgpt_renew", "buy_acc_chatgpt_renew_35000")],
            [plan_stock_button("BUSINESS 1 Month | 25,000 MMK", "chatgpt_biz", "buy_acc_chatgpt_biz_25000")],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        text = f"{E_CHATGPT} <b>Select a plan:</b>\n\n• <b>Plus & Plus Renew:</b> Private, Full Warranty.\n• <b>Business:</b> Private, 1 Time Replacement."
        send_styled(cid, text, kb, mid)
        
    elif data == "prod_spotify":
        kb = {"inline_keyboard": []}
        db = load_db(STOCK_FILE)
        text = f"{E_SPOTIFY} <b>Select a Spotify Premium plan:</b>\n\n"
        for prod, duration, price, title in [("spotify_2", 60, 9000, "2 Months Individual"), ("spotify_3", 90, 10000, "3 Months")]:
            stock = db.get(prod, [])
            if stock:
                acc = stock[0]
                ts = acc.get("timestamp", time.time())
                days_passed = int((time.time() - ts) / 86400)
                days_left = max(0, duration - days_passed)
                text += f"• <b>{title}</b>\n  {E_PRICE} {price:,} MMK • {E_DAYS} {days_left} days left\n\n"
                kb["inline_keyboard"].append([plan_stock_button(f"{title} - {price:,} MMK", prod, f"buy_acc_{prod}_{price}", E_SPOTIFY_ID)])
            else:
                text += f"• <b>{title}</b>\n  ❌ Out of Stock\n\n"
                kb["inline_keyboard"].append([{"text": f"{title} - {price:,} MMK (Stock Out)", "callback_data": "out_of_stock", "icon_custom_emoji_id": E_SPOTIFY_ID}])
                
        kb["inline_keyboard"].append([{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
        send_styled(cid, text, kb, mid)

    elif data == "prod_netflix":
        stock_count = len(get_stock("netflix_profile"))
        kb = {"inline_keyboard": [
            [plan_stock_button("1 Profile - 10,000 MMK", "netflix_profile", "buy_acc_netflix_profile_10000", E_NETFLIX_ID)],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_NETFLIX} <b>Netflix Premium:</b>\n\nSelect a plan:", kb, mid)

    elif data == "prod_amazon_prime":
        stock_count = len(get_stock("amazon_prime_6m"))
        kb = {"inline_keyboard": [
            [plan_stock_button("6 Months - 12,000 MMK", "amazon_prime_6m", "desc_amazon_prime_6m", E_AMAZON_PRIME_ID)],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_AMAZON_PRIME} <b>Amazon Prime:</b>\n\nSelect a plan:", kb, mid)

    elif data == "desc_amazon_prime_6m":
        stock_count = len(get_stock("amazon_prime_6m"))
        if not stock_count:
            send_styled(cid, "⚠️ <b>Out of Stock!</b>\nThis item is currently out of stock.\n\nPlease contact admin to purchase.", contact_admin_kb("prod_amazon_prime"), mid)
            return
        text = f"{E_AMAZON_PRIME} <b>Amazon Prime - 6 Months</b>\n\n"
        text += "Enjoy Amazon Prime Video 6 Month Plan Private.\n"
        text += "Watch Your Favorite Movies and Serials Any Time Anywhere.\n"
        text += "Very Cheap Price.\n"
        text += "Use this site for Otps or getting replacements:\n"
        text += "https://otpqube.com/lookup\n\n"
        text += "No Warranty - 1 Months\n\n"
        text += f"{E_PRICE} Price: <b>12,000 MMK</b> (× {stock_count})"
        kb = {"inline_keyboard": [
            [{"text": "Buy - 12,000 MMK", "callback_data": "buy_acc_amazon_prime_6m_12000", "icon_custom_emoji_id": E_AMAZON_PRIME_ID, "style": "success"}],
            [{"text": "Back", "callback_data": "prod_amazon_prime", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, text, kb, mid)

    elif data == "prod_muse_ai":
        stock_count = len(get_stock("muse_ai_1b"))
        kb = {"inline_keyboard": [
            [plan_stock_button("1B Token - 5,000 MMK", "muse_ai_1b", "desc_muse_ai_1b", E_MUSE_AI_ID)],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_MUSE_AI} <b>Muse AI:</b>\n\nSelect a plan:", kb, mid)

    elif data == "desc_muse_ai_1b":
        stock_count = len(get_stock("muse_ai_1b"))
        if not stock_count:
            send_styled(cid, "⚠️ <b>Out of Stock!</b>\nThis item is currently out of stock.\n\nPlease contact admin to purchase.", contact_admin_kb("prod_muse_ai"), mid)
            return
        text = f"{E_MUSE_AI} <b>Muse AI — 1B Tokens (NW)</b>\n\n"
        text += "MUSE AI 1 BILLION TOKEN - NON WARRANTY\n\n"
        text += "- Cheapest price in the market\n\n"
        text += "- Format: mail | link mail box\n\n"
        text += "- Mail site: https://otp.haiproxy.top\n\n"
        text += "- Log into muse.ai by the mail, and otp will be sent to mail box.\n\n"
        text += f"{E_PRICE} Price: <b>5,000 MMK</b> (× {stock_count})"
        kb = {"inline_keyboard": [
            [{"text": "Buy - 5,000 MMK", "callback_data": "buy_acc_muse_ai_1b_5000", "icon_custom_emoji_id": E_MUSE_AI_ID, "style": "success"}],
            [{"text": "Back", "callback_data": "prod_muse_ai", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, text, kb, mid)

    elif data == "prod_gemini":
        kb = {"inline_keyboard": [
            [plan_stock_button("Gemini Pro | 1 Year | 10,000 MMK", "gemini_pro", "buy_acc_gemini_pro_10000")],
            [plan_stock_button("Veo3 Ultra | 25K Credit | 16,000 MMK", "gemini_veo", "buy_acc_gemini_veo_16000")],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_GEMINI} <b>Select Gemini Plan:</b>", kb, mid)

    elif data == "prod_zoom":
        kb = {"inline_keyboard": [[plan_stock_button("100p | 28 Days | 8,000 MMK", "zoom", "buy_acc_zoom_8000")], [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, f"{E_ZOOM} <b>Zoom Premium:</b>", kb, mid)

    elif data == "prod_grok":
        kb = {"inline_keyboard": [[plan_stock_button("Super 7 Days | 4,000 MMK", "grok_7", "buy_acc_grok_7_4000")], [plan_stock_button("Super 15 Days | 8,000 MMK", "grok_15", "buy_acc_grok_15_8000")], [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, f"{E_GROK} <b>Grok Select Plan:</b>", kb, mid)

    elif data == "prod_youtube":
        kb = {"inline_keyboard": [[plan_stock_button("Premium Individual 1 Month | 8,000 MMK", "youtube", "buy_acc_youtube_8000")], [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, f"{E_YOUTUBE} <b>YouTube Premium:</b>", kb, mid)

    elif data == "prod_gmail":
        kb = {"inline_keyboard": [
            [plan_stock_button("Buy - 2,000 MMK", "gmail", "buy_acc_gmail_2000", E_GMAIL_BUY_ID)],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_GMAIL} <b>Gmail:</b>\n\nSelect a purchase option.", kb, mid)

    elif data == "prod_japan_tiktok":
        kb = {"inline_keyboard": [
            [plan_stock_button("Buy - 5,000 MMK", "japan_tiktok", "buy_acc_japan_tiktok_5000", E_JAPAN_TIKTOK_BUY_ID)],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_JAPAN_TIKTOK} <b>Japan TikTok:</b>\n\nSelect a purchase option.", kb, mid)

    elif data == "prod_facebook":
        kb = {"inline_keyboard": [
            [plan_stock_button("Buy - 2,000 MMK", "facebook", "buy_acc_facebook_2000", E_GMAIL_BUY_ID)],
            [{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, f"{E_FACEBOOK} <b>Facebook:</b>\n\nSelect a purchase option.", kb, mid)

    elif data == "prod_tgacc":
        kb = {"inline_keyboard": []}
        for qty, package in TGACC_PACKAGES.items():
            stock_key = package["stock_key"]
            price = package["price"]
            kb["inline_keyboard"].append([
                plan_stock_button(f"{qty} Account - {price:,} MMK", stock_key, f"buy_tgacc_{qty}", E_TGACC_PLAN_ID)
            ])
        kb["inline_keyboard"].append([{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
        send_styled(cid, f"{E_TGACC} <b>Telegram Account:</b>\n\nSelect an available package.", kb, mid)

    elif data.startswith("buy_tgacc_"):
        try:
            qty = int(data.split("_")[-1])
        except ValueError:
            return

        package = TGACC_PACKAGES.get(qty)
        if not package:
            return

        stock_key = package["stock_key"]
        total = package["price"]
        if not get_stock(stock_key):
            text = f"⚠️ <b>Out of Stock!</b>\nThe {qty} Account package is currently out of stock.\n\nPlease contact admin to purchase."
            send_styled(cid, text, contact_admin_kb("prod_tgacc"), mid)
            return

        oid = ''.join(random.choices(string.digits, k=5))
        pending = load_db(PENDING_FILE)
        pending[oid] = {
            "uid": uid,
            "product": stock_key,
            "total": total,
            "qty": 1,
            "tgacc_qty": qty,
            "gb": 0,
            "server": "none"
        }
        save_db(PENDING_FILE, pending)

        if try_auto_balance_checkout(oid, cid, mid):
            return

        text = f"{E_TGACC} <b>Telegram Account</b> - {qty} Account\n"
        text += f"{E_ORDER} Order ID: #{oid}\n"
        text += f"{E_PRICE} Total: <b>{total:,} MMK</b>\n\n"
        text += "Select Payment Method:"
        send_styled(cid, text, payment_method_keyboard(oid), mid)

    elif (data == "admin_balances" or data.startswith("admin_balances_")) and is_admin(uid):
        page = 0
        if data.startswith("admin_balances_"):
            try:
                page = int(data.rsplit("_", 1)[1])
            except ValueError:
                page = 0
        text, kb = admin_balances_screen(page)
        send_styled(cid, text, kb, mid)

    elif data.startswith("admin_bal_user_") and is_admin(uid):
        try:
            target_uid = int(data.rsplit("_", 1)[1])
        except ValueError:
            return
        text, kb = admin_balance_detail_screen(target_uid)
        send_styled(cid, text, kb, mid)

    elif data.startswith("admin_bal_deduct_confirm_") and is_admin(uid):
        parts = data.split("_")
        try:
            target_uid = int(parts[-2])
            amount = int(parts[-1])
        except (ValueError, IndexError):
            return
        record = deduct_balance(target_uid, amount)
        if record is None:
            text, kb = admin_balance_detail_screen(target_uid)
            send_styled(cid, "⚠️ <b>Deduction failed.</b> Balance မလောက်တော့ပါ။\n\n" + text, kb, mid)
            return
        tz = pytz.timezone('Asia/Yangon')
        date_str = datetime.now(tz).strftime('%Y-%m-%d')
        add_order_history(target_uid, f"DEDUCT-{int(time.time())}", f"Balance deduction {amount:,} MMK", "confirmed", date_str)
        try:
            bot.send_message(
                target_uid,
                f"{E_BALANCE} <b>Balance deducted by admin</b>\n\n"
                f"{E_BALANCE_AMOUNT} <b>Deducted:</b> {amount:,} MMK\n"
                f"{E_BALANCE_AMOUNT} <b>Remaining Balance:</b> {record['balance']:,} MMK",
                parse_mode="HTML"
            )
        except Exception:
            pass
        text, kb = admin_balance_detail_screen(target_uid)
        send_styled(cid, f"✅ <b>{amount:,} MMK deducted successfully.</b>\n\n" + text, kb, mid)

    elif data.startswith("admin_bal_deduct_") and is_admin(uid):
        try:
            target_uid = int(data.rsplit("_", 1)[1])
        except ValueError:
            return
        balance = get_balance_data(target_uid)["balance"]
        sent = bot.send_message(
            cid,
            f"➖ <b>Deduct Balance</b>\nUser ID: <code>{target_uid}</code>\n"
            f"Current Balance: <b>{balance:,} MMK</b>\n\n"
            f"နုတ်ချင်တဲ့ amount ပို့ပါ။ ဥပမာ <code>5000</code>\nမလုပ်ချင်ရင် <code>cancel</code> ပို့ပါ။",
            parse_mode="HTML"
        )
        register_next_step(sent, process_admin_balance_deduct, target_uid)

    elif data == "admin_stock_btn" and is_admin(uid):
        prods = [
            (f"Outline {flag} {srv_name} {gb}GB", outline_stock_key(srv, gb), E_OUTLINE_ID)
            for srv, (flag, srv_name) in OUTLINE_SERVERS.items()
            for gb in ALL_OUTLINE_PLANS
        ] + [
            ("Express 1M", "express_1m", E_EXPRESS_ID), ("Express 1Y", "express_1y", E_EXPRESS_ID),
            ("Proton 1M", "proton_1m", E_PROTON_ID), ("Let's VPN 1M", "letsvpn_1m", E_LETSVPN_ID),
            ("Windscribe 1M", "windscribe_1m", E_WINDSCRIBE_ID), ("Peacock+Apple 1M", "peacock_apple_1m", E_PEACOCK_ID),
            ("CapCut", "capcut", "5364339557712020484"), ("Alight Motion", "alight", E_ALIGHT_ID), 
            ("Gemini Pro", "gemini_pro", E_GEMINI_ID), ("Gemini Veo", "gemini_veo", E_GEMINI_ID), 
            ("Zoom", "zoom", E_ZOOM_ID), ("Grok 7D", "grok_7", E_GROK_ID), 
            ("Grok 15D", "grok_15", E_GROK_ID), ("YouTube", "youtube", E_YOUTUBE_ID),
            ("CGPT Plus", "chatgpt_plus", E_CHATGPT_ID), ("CGPT Renew", "chatgpt_renew", E_CHATGPT_ID),
            ("CGPT Biz", "chatgpt_biz", E_CHATGPT_ID), ("Spotify 2M", "spotify_2", E_SPOTIFY_ID),
            ("Spotify 3M", "spotify_3", E_SPOTIFY_ID),
            ("Netflix Profile", "netflix_profile", E_NETFLIX_ID),
            ("Amazon Prime 6M", "amazon_prime_6m", E_AMAZON_PRIME_ID),
            ("Muse AI 1B", "muse_ai_1b", E_MUSE_AI_ID),
            ("Gmail", "gmail", E_GMAIL_ID),
            ("Japan TikTok", "japan_tiktok", E_JAPAN_TIKTOK_ID), ("Facebook", "facebook", E_FACEBOOK_ID),
            ("3 Account", "tgacc_3", E_TGACC_ID),
            ("5 Account", "tgacc_5", E_TGACC_ID), ("10 Account", "tgacc_10", E_TGACC_ID),
            ("20 Account", "tgacc_20", E_TGACC_ID)
        ]
        stock_db = load_db(STOCK_FILE)
        kb = {"inline_keyboard": [[{"text": stock_label(n, len(stock_db.get(p, []))), "callback_data": f"astk_{p}", "icon_custom_emoji_id": e}] for n, p, e in prods] + [[{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, "<b>Admin: Select product to add stock:</b>", kb, mid)

    elif data == "admin_vis_btn" and is_admin(uid):
        prods = [
            ("Outline", "out", E_OUTLINE_ID), ("Hiddify", "hid", E_HIDDIFY_ID),
            ("Express VPN", "express", E_EXPRESS_ID), ("Proton VPN", "proton", E_PROTON_ID), ("Let's VPN", "letsvpn", E_LETSVPN_ID),
            ("Windscribe VPN Pro", "windscribe", E_WINDSCRIBE_ID), ("Peacock+Apple Bundle", "peacock", E_PEACOCK_ID),
            ("CapCut", "capcut", "5364339557712020484"), ("Alight", "alight", E_ALIGHT_ID), 
            ("ChatGPT", "chatgpt", E_CHATGPT_ID), ("Spotify Premium", "spotify", E_SPOTIFY_ID),
            ("Netflix Premium", "netflix", E_NETFLIX_ID), ("Amazon Prime", "amazon_prime", E_AMAZON_PRIME_ID),
            ("Muse AI", "muse_ai", E_MUSE_AI_ID),
            ("Grok", "grok", E_GROK_ID), ("Gemini", "gemini", E_GEMINI_ID), 
            ("YouTube", "youtube", E_YOUTUBE_ID), ("Zoom", "zoom", E_ZOOM_ID),
            ("Gmail", "gmail", E_GMAIL_ID), ("Japan TikTok", "japan_tiktok", E_JAPAN_TIKTOK_ID),
            ("Facebook", "facebook", E_FACEBOOK_ID), ("Telegram Account", "tgacc", E_TGACC_ID)
        ]
        kb = {"inline_keyboard": []}
        for n, p, e in prods:
            status = "🔴 Hidden" if is_hidden(p) else "🟢 Visible"
            kb["inline_keyboard"].append([{"text": f"{n} [{status}]", "callback_data": f"tvis_{p}", "icon_custom_emoji_id": e}])
        kb["inline_keyboard"].append([{"text": "Back", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
        send_styled(cid, f"{tg_emoji(E_HIDE_ID, '👁‍🗨')} <b>Manage Visibility:</b>\nClick to toggle Hide/Show", kb, mid)

    elif data.startswith("tvis_") and is_admin(uid):
        p = data.split("_", 1)[1]  # keep full key, e.g. japan_tiktok
        toggle_visibility(p)
        query_handler(types.CallbackQuery(id=call.id, from_user=call.from_user, data="admin_vis_btn", chat_instance=call.chat_instance, message=call.message, json_string=""))

    elif data.startswith("astk_") and is_admin(uid):
        p = data.split("_", 1)[1]
        if p.startswith("outline_"):
            product_name = PROD_INFO.get(p, (E_OUTLINE, p.upper(), ""))[1]
            plan_desc = PROD_INFO.get(p, (E_OUTLINE, "", ""))[2]
            sent = bot.send_message(
                cid,
                f"✍️ Send <b>{product_name} — {plan_desc}</b> Outline key(s):\n"
                f"<code>ss://...</code>\n\n"
                f"One key per line. You can send many keys in one message.",
                parse_mode="HTML"
            )
            register_next_step(sent, process_outline_stock, p)
        elif p.startswith("tgacc_"):
            package_info = PROD_INFO.get(p, (E_TGACC, "Telegram Account", p.replace("tgacc_", "") + " Account"))
            package_name = package_info[2]
            sent = bot.send_message(
                cid,
                f"📎 Send the <b>{package_name}</b> account file as a <b>Document/File</b> (not text or photo):",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock_file, p)
        elif p == "windscribe_1m":
            sent = bot.send_message(
                cid,
                "✍️ Send <b>Windscribe VPN Pro - 1 Month</b> stock:\n"
                "<code>Username:Password</code>\n\n"
                "Account တစ်ခုကို message တစ်ခုနဲ့ ပို့ပါ။ (Email မဟုတ်ပါ၊ Username ပါ)",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)
        elif p == "peacock_apple_1m":
            sent = bot.send_message(
                cid,
                "✍️ Send <b>Peacock TV + Apple TV Bundle - 1 Month</b> stock:\n"
                "<code>Email:Password</code>\n\n"
                "Account တစ်ခုကို message တစ်ခုနဲ့ ပို့ပါ။",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)
        elif p == "netflix_profile":
            sent = bot.send_message(
                cid,
                "✍️ Send <b>Netflix Premium - 1 Profile</b> stock:\n"
                "<code>Email:Password</code>\n"
                "Profile name / PIN ရှိရင် နောက်တစ်ကြောင်းမှာ ထည့်ရေးပါ။\n\n"
                "Account တစ်ခုကို message တစ်ခုနဲ့ ပို့ပါ။",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)
        elif p == "amazon_prime_6m":
            sent = bot.send_message(
                cid,
                "✍️ Send <b>Amazon Prime - 6 Months</b> stock:\n"
                "<code>Email:Password</code>\n\n"
                "Account တစ်ခုကို message တစ်ခုနဲ့ ပို့ပါ။",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)
        elif p == "muse_ai_1b":
            sent = bot.send_message(
                cid,
                "✍️ Send <b>Muse AI - 1B Token</b> stock:\n"
                "<code>mail | link mail box</code>\n\n"
                "Account တစ်ခုကို message တစ်ခုနဲ့ ပို့ပါ။",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)
        elif p in ["gmail", "japan_tiktok"]:
            product_name = PROD_INFO[p][1]
            sent = bot.send_message(
                cid,
                f"✍️ Send <b>{product_name}</b> stock in this format:\n<code>Email:Password</code>\n\nYou can also send Email and Password on separate lines.",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)
        elif p == "facebook":
            sent = bot.send_message(
                cid,
                "✍️ Send <b>Facebook</b> stock in this format:\n<code>Phone:Password</code>\n\nYou can also send Phone and Password on separate lines.",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)
        else:
            sent = bot.send_message(
                cid,
                f"✍️ Send account details for <b>{p.upper()}</b>\n(Email and Password will be auto-formatted beautifully):",
                parse_mode="HTML"
            )
            register_next_step(sent, process_stock, p)

    elif data.startswith("srv_"):
        parts = data.split("_")
        prod_type = parts[1]
        server = parts[2]

        if prod_type == "out":
            if server not in OUTLINE_SERVERS:
                return
            flag, srv_name = OUTLINE_SERVERS[server]
            text = f"{E_OUTLINE} <b>Outline VPN - {flag} {srv_name}</b>\n\nSelect a plan:"
            rows = []
            for gb, price in outline_visible_plans(server).items():
                stock_count = len(get_stock(outline_stock_key(server, gb)))
                if stock_count:
                    rows.append([{"text": f"{gb} GB | {price:,} MMK | 1 Month (× {stock_count})",
                                  "callback_data": f"plan_out_{server}_{gb}"}])
                else:
                    rows.append([{"text": f"{gb} GB | {price:,} MMK | 1 Month (Stock Out)",
                                  "callback_data": "out_of_stock"}])
            rows.append([{"text": "Back", "callback_data": "prod_out", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}])
            send_styled(cid, text, {"inline_keyboard": rows}, mid)
            return

        if prod_type != "hid" or server != "sg":
            return
        text = f"{E_HIDDIFY} <b>Hiddify / V2Ray - 🇸🇬 Singapore</b>\n\nSelect a plan:"
        kb = {"inline_keyboard": [
            [{"text": "50 GB | 1,500 MMK | 1 Month", "callback_data": f"plan_{prod_type}_{server}_50"}],
            [{"text": "100 GB | 3,000 MMK | 1 Month", "callback_data": f"plan_{prod_type}_{server}_100"}],
            [{"text": "150 GB | 4,000 MMK | 1 Month", "callback_data": f"plan_{prod_type}_{server}_150"}],
            [{"text": "200 GB | 5,000 MMK | 1 Month", "callback_data": f"plan_{prod_type}_{server}_200"}],
            [{"text": "Back", "callback_data": "prod_hid", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]
        ]}
        send_styled(cid, text, kb, mid)

    elif data.startswith("plan_"):
        parts = data.split("_")
        prod_type = parts[1]
        server = parts[2]
        gb_val = int(parts[3])
        if prod_type == "out" and (server not in OUTLINE_SERVERS or gb_val not in ALL_OUTLINE_PLANS):
            return
        if prod_type == "hid" and gb_val not in (50, 100, 150, 200):
            return
        if prod_type not in ("out", "hid"):
            return
        sent = bot.send_message(cid, "✍️ <b>Please type the quantity you want to buy (e.g., 5):</b>", parse_mode="HTML")
        register_next_step(sent, process_vpn_qty, prod_type, server, gb_val)

    elif data.startswith("buy_acc_"):
        stripped = data[8:]
        last_us_idx = stripped.rfind('_')
        prod = stripped[:last_us_idx]
        price = ACCOUNT_PRICES.get(prod, int(stripped[last_us_idx+1:]))
        
        if not get_stock(prod):
            text = f"⚠️ <b>Out of Stock!</b>\nThis item is currently out of stock.\n\nPlease contact admin to purchase."
            send_styled(cid, text, contact_admin_kb("back_home"), mid)
            return

        oid = ''.join(random.choices(string.digits, k=5))
        pending = load_db(PENDING_FILE)
        pending[oid] = {"uid": uid, "product": prod, "total": price, "qty": 1, "gb": 0, "server": "none"}
        save_db(PENDING_FILE, pending)

        if try_auto_balance_checkout(oid, cid, mid):
            return
        
        kb = payment_method_keyboard(oid)
        
        icon = PROD_INFO.get(prod, (E_STORE, "Product", ""))[0]
        prod_name = PROD_INFO.get(prod, (E_STORE, prod.replace('_', ' ').title(), ""))[1]
        plan_desc = PROD_INFO.get(prod, (E_STORE, "", ""))[2]
        
        summary = f"{tg_emoji('4960766907113276588', '📦')} <b>Order Summary</b>\n\n"
        if plan_desc:
            summary += f"{icon} {prod_name} - {plan_desc}\n"
        else:
            summary += f"{icon} {prod_name}\n"
        summary += f"{tg_emoji('5823347218056221496', '📦')} Quantity: 1\n"
        summary += f"{E_PRICE} Total: <b>{price:,} MMK</b>\n"
        summary += f"{tg_emoji('5841276284155467413', '🆔')} Order ID: #{oid}\n\n"
        summary += f"Select Payment Method:"
        
        send_styled(cid, summary, kb, mid)

    elif data.startswith("pay_"):
        parts = data.split("_")
        method = parts[1]
        oid = parts[-1]
        
        pending = load_db(PENDING_FILE)
        if oid not in pending: return
        order = pending[oid]
        prod_type = order['product']
        total = order['total']

        payment_method = PAYMENT_METHODS.get(method)
        if not payment_method:
            return
        bank_logo, bank_name, _, _ = payment_method
        order["payment_method"] = bank_name
        pending[oid] = order
        save_db(PENDING_FILE, pending)

        if prod_type == "hid": 
            icon, prod_name, plan_desc = E_HIDDIFY, "Hiddify / V2Ray", f"{order['gb']} GB | 1 Month"
        else:
            info = PROD_INFO.get(prod_type, (E_STORE, prod_type.replace('_', ' ').title(), ""))
            icon, prod_name, plan_desc = info[0], info[1], info[2]
            
        summary = f"{icon} {order['qty']}x {prod_name}"
        if plan_desc:
            summary += f" - {plan_desc}"
        summary += f"\n{E_PRICE} Price: <b>{total:,} MMK</b>\n"
        summary += f"{tg_emoji('5841276284155467413', '🆔')} Order ID: #{oid}\n\n"
        summary += f"{bank_logo} <b>{bank_name}</b> payment selected.\n\n"
        summary += payment_details_text()
        
        kb = {"inline_keyboard": [[{"text": "Cancel Order", "callback_data": "back_home", "icon_custom_emoji_id": E_BACK_ID, "style": "danger"}]]}
        send_styled(cid, summary, kb, mid)

    elif data.startswith("approve_"):
        if not is_admin(uid):
            return
        bot.edit_message_reply_markup(cid, mid, reply_markup=None)
        oid = call.data.split("_")[1]
        pending = load_db(PENDING_FILE)
        if oid not in pending:
            try:
                bot.edit_message_caption(f"✅ <b>Order #{oid} already processed by another admin.</b>", cid, mid, parse_mode="HTML")
            except Exception:
                pass
            return
        
        order = pending[oid]
        bot.edit_message_caption(f"⌛ <b>Processing Order #{oid}...</b>", cid, mid, parse_mode="HTML")
        
        prod_type = order.get('product')
        tz = pytz.timezone('Asia/Yangon')
        date_str = datetime.now(tz).strftime('%Y-%m-%d')
        
        if isinstance(prod_type, str) and prod_type.startswith("outline_"):
            delivered, detail = deliver_outline_stock(oid, order, "Order confirmed!")
            if not delivered:
                notify_admins( f"❌ <b>OUT OF STOCK!</b>\nCannot deliver Outline key for Order #{oid}. Add stock, then press Approve again.", parse_mode="HTML")
                retry_markup = {"inline_keyboard": [[
                    {"text": "Approve", "callback_data": f"approve_{oid}", "icon_custom_emoji_id": E_VERIFIED_ID, "style": "success"},
                    {"text": "Reject", "callback_data": f"reject_{oid}", "icon_custom_emoji_id": E_VERIFIED_ID, "style": "danger"}
                ]]}
                bot.edit_message_caption(f"❌ <b>FAILED:</b> Out of Stock for Order #{oid}. Add stock and approve again.", cid, mid, parse_mode="HTML", reply_markup=json.dumps(retry_markup))
                return
            bot.send_message(order['uid'], f"{tg_emoji('5206607081334906820', '✅')} <b>Payment Verified!</b>\nPlease check the above message for your keys.", parse_mode="HTML")
            bot.edit_message_caption(f"{tg_emoji('5206607081334906820', '✅')} <b>DELIVERED:</b> Order #{oid}\nOutline keys sent.", cid, mid, parse_mode="HTML")
            update_order_history(order['uid'], oid, "confirmed")
            post_purchase_to_group(order, order.get('payment_method', 'Screenshot'))
            del pending[oid]

        elif prod_type == "hid":
            srv_key = f"{prod_type}_{order.get('server', 'sg')}"
            links = generate_3xui_keys(30, order['gb'], order['uid'], order['qty'])
            if len(links) == order['qty']:
                links_text = "\n\n".join([f"{E_LINK} Link {i+1}:\n<code>{l}</code>" for i, l in enumerate(links)])
                success_msg = f"{tg_emoji('5206607081334906820', '✅')} <b>Order confirmed!</b>\n\nHere are your Hiddify/V2Ray links:\n\n{links_text}\n\n{E_BULB} <b>How to use:</b>\n1. Copy link.\n2. Open Hiddify App.\n3. Click {E_PLUS} and Add from Clipboard."
                bot.send_message(order['uid'], success_msg, parse_mode="HTML")
                bot.send_message(order['uid'], f"{tg_emoji('5206607081334906820', '✅')} <b>Payment Verified!</b>\nPlease check the above message for your links.", parse_mode="HTML")
                bot.edit_message_caption(f"{tg_emoji('5206607081334906820', '✅')} <b>DELIVERED:</b> Order #{oid}\nHiddify keys sent.", cid, mid, parse_mode="HTML")
                add_server_usage(srv_key, order['gb'] * order['qty'])
                update_order_history(order['uid'], oid, "confirmed")
                post_purchase_to_group(order, order.get('payment_method', 'Screenshot'))
                del pending[oid]
            else:
                notify_admins( f"⚠️ Error: API failed for Order #{oid}.")

        elif isinstance(prod_type, str) and prod_type.startswith("tgacc_"):
            qty = int(order.get("qty", 1) or 1)
            accs = pop_stock_many(prod_type, qty)
            package_info = PROD_INFO.get(
                prod_type,
                (E_TGACC, "Telegram Account", f"{order.get('tgacc_qty', '')} Account")
            )
            package_name = package_info[2]
            if not accs or any(not isinstance(a, dict) or "file_id" not in a for a in accs):
                if accs:
                    restore_stock_many(prod_type, accs)
                notify_admins( f"❌ <b>OUT OF STOCK!</b>\nCannot deliver {package_name} for Order #{oid}. Please manually send to user <code>{order['uid']}</code>.", parse_mode="HTML")
                bot.edit_message_caption(f"❌ <b>FAILED:</b> Out of Stock for Order #{oid}.", cid, mid, parse_mode="HTML")
                return

            for acc in accs:
                doc_caption = f"{tg_emoji(E_VERIFIED_ID, '✅')} <b>Order confirmed!</b>\n\n"
                doc_caption += f"{E_TGACC} <b>Telegram Account - {package_name}</b>\n"
                doc_caption += f"{tg_emoji('5841276284155467413', '🆔')} Order ID: #{oid}\n\n"
                doc_caption += f"Your account file is attached above.\n⚠️ <b>Do not share this file with anyone.</b>"
                bot.send_document(order['uid'], acc['file_id'], caption=doc_caption, parse_mode="HTML")
            bot.send_message(order['uid'], f"{tg_emoji(E_VERIFIED_ID, '✅')} <b>Payment Verified!</b>\nPlease check the above file for your {package_name}.", parse_mode="HTML")
            bot.edit_message_caption(f"{tg_emoji(E_VERIFIED_ID, '✅')} <b>DELIVERED:</b> Order #{oid}\nTelegram Account {package_name} file sent.", cid, mid, parse_mode="HTML")
            update_order_history(order['uid'], oid, "confirmed")
            post_purchase_to_group(order, order.get('payment_method', 'Screenshot'))
            del pending[oid]

        else:
            qty = int(order.get("qty", 1) or 1)
            accs = pop_stock_many(prod_type, qty)
            if not accs:
                notify_admins( f"❌ <b>OUT OF STOCK!</b>\nCannot deliver {prod_type} for Order #{oid}. Please manually send to user <code>{order['uid']}</code>.", parse_mode="HTML")
                bot.edit_message_caption(f"❌ <b>FAILED:</b> Out of Stock for Order #{oid}.", cid, mid, parse_mode="HTML")
                return

            info = PROD_INFO.get(prod_type, (E_STORE, prod_type.replace('_', ' ').title(), ""))
            icon, prod_name, plan_desc = info[0], info[1], info[2]

            text = f"{tg_emoji('5206607081334906820', '✅')} <b>Order confirmed!</b>\n\n"
            text += f"{icon} <b>{prod_name} — {plan_desc}</b>\n"
            text += f"{tg_emoji('5841276284155467413', '🆔')} Order ID: #{oid}\n\n"
            text += _accounts_message_text(prod_type, accs)
            instructions, extra_rows = _account_instructions(prod_type, accs)
            text += instructions

            markup = {"inline_keyboard": list(extra_rows)}
            markup["inline_keyboard"].append([{"text": "Contact Admin (if problem)", "url": "https://t.me/minkhant8792", "icon_custom_emoji_id": E_CONTACT_ID}])

            bot.send_message(order['uid'], text, reply_markup=json.dumps(markup), parse_mode="HTML")
            bot.send_message(order['uid'], f"{tg_emoji('5206607081334906820', '✅')} <b>Payment Verified!</b>\nPlease check the above message for your account details.", parse_mode="HTML")

            bot.edit_message_caption(f"{tg_emoji('5206607081334906820', '✅')} <b>DELIVERED:</b> Order #{oid}\n{prod_name} details sent.", cid, mid, parse_mode="HTML")
            update_order_history(order['uid'], oid, "confirmed")
            post_purchase_to_group(order, order.get('payment_method', 'Screenshot'))
            del pending[oid]

        save_db(PENDING_FILE, pending)

    elif data.startswith("reject_") or data.startswith("rjw_"):
        if not is_admin(uid):
            return
        bot.edit_message_reply_markup(cid, mid, reply_markup=None)
        if data.startswith("reject_"):
            oid = data.split("_")[1]
            pending = load_db(PENDING_FILE)
            if oid in pending:
                uid_to_notify = pending[oid]['uid']
                del pending[oid]
                save_db(PENDING_FILE, pending)
                bot.send_message(uid_to_notify, "❌ <b>Payment Rejected</b>\n\nYour payment slip was invalid or incomplete. Please contact the admin for support.", parse_mode="HTML")
                update_order_history(uid_to_notify, oid, "cancelled")
        else:
            uid_to_notify = data.split("_")[1]
            bot.send_message(uid_to_notify, "❌ <b>Payment Rejected</b>\n\nYour web order payment slip was invalid or incomplete. Please contact the admin for support.", parse_mode="HTML")
        
        caption = call.message.caption or ""
        new_caption = caption + "\n\n❌ <b>ORDER REJECTED</b>"
        bot.edit_message_caption(new_caption, cid, mid, parse_mode="HTML")

def process_vpn_qty(message, prod_type, server, gb_val):
    if not check_access(message.from_user.id):
        send_join_gate(message.chat.id)
        return
    try:
        qty_str = message.text.strip()
        if not qty_str.isdigit():
            sent = bot.send_message(message.chat.id, "⚠️ Invalid input. Enter a number:", parse_mode="HTML")
            register_next_step(sent, process_vpn_qty, prod_type, server, gb_val)
            return

        qty = int(qty_str)
        if qty <= 0: raise ValueError
        uid = message.from_user.id

        if prod_type == "out":
            if server not in OUTLINE_SERVERS or gb_val not in ALL_OUTLINE_PLANS:
                bot.send_message(message.chat.id, "⚠️ Invalid plan.", parse_mode="HTML")
                return
            stock_key = outline_stock_key(server, gb_val)
            available = len(get_stock(stock_key))
            if available < qty:
                bot.send_message(message.chat.id, f"⚠️ <b>Out of Stock!</b>\nOnly {available} key(s) available for this plan. Please choose a smaller quantity or contact admin.", parse_mode="HTML")
                return
            total = outline_plan_price(gb_val) * qty
            product = stock_key
        else:
            srv_key = f"{prod_type}_{server}"
            current_usage = get_server_usage(srv_key)
            if (current_usage + (gb_val * qty)) > MAX_LIMIT_GB:
                remaining = MAX_LIMIT_GB - current_usage
                bot.send_message(message.chat.id, f"⚠️ <b>Out of Stock!</b>\nServer limit reached. Remaining: {remaining} GB.", parse_mode="HTML")
                return
            prices = {50: 1500, 100: 3000, 150: 4000, 200: 5000}
            total = prices[gb_val] * qty
            product = prod_type

        oid = ''.join(random.choices(string.digits, k=5))
        pending = load_db(PENDING_FILE)
        while oid in pending:
            oid = ''.join(random.choices(string.digits, k=5))
        pending[oid] = {"uid": uid, "product": product, "server": server, "gb": gb_val, "qty": qty, "total": total}
        save_db(PENDING_FILE, pending)

        if try_auto_balance_checkout(oid, message.chat.id):
            return

        kb = payment_method_keyboard(oid)
        if prod_type == "out":
            icon, prod_name, plan_desc = PROD_INFO[product]
            summary_line = f"{icon} {prod_name} - {plan_desc}"
        else:
            summary_line = f"{E_HIDDIFY} Hiddify / V2Ray - {gb_val} GB | 1 Month"

        summary = f"{tg_emoji('4960766907113276588', '📦')} <b>Order Summary</b>\n\n"
        summary += f"{summary_line}\n"
        summary += f"{tg_emoji('5823347218056221496', '📦')} Quantity: {qty}\n"
        summary += f"{E_PRICE} Total: <b>{total:,} MMK</b>\n"
        summary += f"{tg_emoji('5841276284155467413', '🆔')} Order ID: #{oid}\n\n"
        summary += f"Select Payment Method:"

        send_styled(message.chat.id, summary, kb)
    except Exception:
        bot.send_message(message.chat.id, "⚠️ Invalid quantity.", parse_mode="HTML")

def process_outline_stock(m, p):
    if not is_admin(m.from_user.id):
        return
    lines = [line.strip() for line in (m.text or "").splitlines() if line.strip()]
    keys = [line for line in lines if line.startswith("ss://")]
    invalid = len(lines) - len(keys)
    if not keys:
        sent = bot.reply_to(m, "⚠️ No valid Outline key found. Send key(s) starting with <code>ss://</code>, one per line:", parse_mode="HTML")
        register_next_step(sent, process_outline_stock, p)
        return
    db = load_db(STOCK_FILE)
    if p not in db: db[p] = []
    for key in keys:
        db[p].append({"data": key, "timestamp": time.time()})
    save_db(STOCK_FILE, db)
    product_name = PROD_INFO.get(p, (E_OUTLINE, p.upper(), ""))[1]
    plan_desc = PROD_INFO.get(p, (E_OUTLINE, "", ""))[2]
    reply = f"✅ Added <b>{len(keys)}</b> Outline key(s) to <b>{product_name} — {plan_desc}</b>.\nTotal Available: {len(db[p])}"
    if invalid:
        reply += f"\n⚠️ Skipped {invalid} line(s) that did not start with ss://"
    bot.reply_to(m, reply, parse_mode="HTML")

def process_stock(m, p):
    if not is_admin(m.from_user.id):
        return
    db = load_db(STOCK_FILE)
    if p not in db: db[p] = []
    
    db[p].append({
        "data": m.text,
        "timestamp": time.time()
    })
    
    save_db(STOCK_FILE, db)
    product_name = PROD_INFO.get(p, (E_STORE, p.upper(), ""))[1]
    bot.reply_to(m, f"✅ Stock successfully added to <b>{product_name}</b>.\nTotal Available: {len(db[p])}", parse_mode="HTML")

def process_stock_file(m, p):
    if not is_admin(m.from_user.id):
        return
    if m.content_type != 'document':
        sent = bot.reply_to(m, "⚠️ Please send the account as a <b>File/Document</b> (not text or photo). Try again:", parse_mode="HTML")
        register_next_step(sent, process_stock_file, p)
        return

    db = load_db(STOCK_FILE)
    if p not in db: db[p] = []

    db[p].append({
        "file_id": m.document.file_id,
        "file_name": m.document.file_name,
        "timestamp": time.time()
    })

    save_db(STOCK_FILE, db)
    package_name = PROD_INFO.get(p, (E_TGACC, p.upper(), ""))[2] or p.upper()
    bot.reply_to(m, f"✅ Stock file successfully added to <b>{package_name}</b>.\nTotal Available: {len(db[p])}", parse_mode="HTML")

@bot.message_handler(content_types=['photo'])
def handle_payment_slip(message):
    uid = message.from_user.id
    if not check_access(uid): return

    # Ticket photo relay wins while a ticket is open, unless the caption
    # marks it as a payment slip.
    _caption = (message.caption or "").lower()
    _is_slip = any(word in _caption for word in ("payment", "slip", "ငွေလွှဲ", "ငွေချေ"))
    if not is_admin(uid) and not _is_slip and message.chat.id not in _pending_next_step_chats:
        _ticket = _open_ticket_for(uid)
        if _ticket:
            _append_ticket_message(_ticket["id"], "user", uid, message.from_user.first_name,
                                   photo_file_id=message.photo[-1].file_id,
                                   caption=message.caption or "")
            _relay_ticket_to_admins(_ticket, photo_file_id=message.photo[-1].file_id,
                                    caption=message.caption or "")
            bot.reply_to(message, f"{E_TICKET} <b>Ticket #{_ticket['id']}</b> သို့ photo ပို့ပြီးပါပြီ။",
                         parse_mode="HTML")
            return
    
    pending = load_db(PENDING_FILE)
    user_orders = [oid for oid, val in pending.items() if val.get('uid') == uid and not val.get('awaiting_balance_confirm')]
    if not user_orders:
        return 
        
    order_id = user_orders[-1]
    
    for old_oid in user_orders[:-1]:
        del pending[old_oid]
    save_db(PENDING_FILE, pending)

    order = pending[order_id]
    prod_type = order.get('product', '')

    if prod_type == "balance_topup":
        markup = {"inline_keyboard": []}
    else:
        markup = {"inline_keyboard": [[
            {"text": "Approve", "callback_data": f"approve_{order_id}", "icon_custom_emoji_id": E_VERIFIED_ID, "style": "success"},
            {"text": "Reject", "callback_data": f"reject_{order_id}", "icon_custom_emoji_id": E_VERIFIED_ID, "style": "danger"}
        ]]}
    
    if prod_type == "balance_topup":
        prod_desc = "Balance Top-up"
    elif isinstance(prod_type, str) and prod_type.startswith("outline_"):
        product_info = PROD_INFO.get(prod_type, (E_OUTLINE, "Outline VPN", ""))
        prod_desc = f"{product_info[1]} - {product_info[2]}"
    elif prod_type == "hid":
        prod_desc = f"Hiddify {outline_server_label(order.get('server'))} {order.get('gb', 0)}GB 1mo"
    else:
        product_info = PROD_INFO.get(prod_type, ("", prod_type.title(), ""))
        prod_desc = product_info[1]
        if product_info[2]:
            prod_desc += f" - {product_info[2]}"
        if 'total' in order:
            prod_desc += f" {order['total']:,} MMK"

    username = order.get('username') or message.from_user.username or message.from_user.first_name or "No username"
    username_display = f"@{username}" if message.from_user.username else username
    payment_method = order.get('payment_method', 'Not selected')

    caption = f"{tg_emoji('5458603043203327669', '🔔')} <b>New Payment Slip!</b>\n\n"
    caption += f"{tg_emoji('5258011929993026890', '👤')} Username: <b>{username_display}</b>\n"
    caption += f"{E_BALANCE_USER} User ID: <code>{uid}</code>\n"
    caption += f"{tg_emoji('5409048419211682843', '💰')} Total: {order['total']:,} MMK\n"
    caption += f"{E_KPAY} Payment Method: <b>{payment_method}</b>\n"
    caption += f"{tg_emoji('4960766907113276588', '📦')} Product: {prod_desc} (Qty: {order['qty']})"
    if prod_type == "balance_topup":
        caption += f"\n\n{E_TOPUP} <b>Balance top-up:</b> Use <code>/add {uid} {order['total']}</code> after verifying this payment."

    for _admin_id in ADMIN_IDS:
        try:
            send_photo_with_raw_keyboard(_admin_id, message.photo[-1].file_id, caption, markup)
        except Exception as error:
            print(f"[admin] payment slip to {_admin_id} failed: {error}")
    bot.reply_to(message, "⏳ <b>Verifying your receipt...</b>\nPlease wait a moment while the admin checks your payment.", parse_mode="HTML")
    
    tz = pytz.timezone('Asia/Yangon')
    date_str = datetime.now(tz).strftime('%Y-%m-%d')
    add_order_history(uid, order_id, prod_desc, "pending", date_str)

# --- Resilient Bot Polling ---
# A temporary network delay to api.telegram.org must not stop the bot.
POLLING_TIMEOUT = 60
LONG_POLLING_TIMEOUT = 30
RECONNECT_DELAY_SECONDS = 5

if __name__ == "__main__":
    print(f"[data] balances/history/stock folder: {DATA_DIR}")
    if not _group_configured():
        print("[group] WARNING: fill GROUP_USERNAME and GROUP_CHAT_ID, and add the bot to the group as admin")
    while True:
        try:
            bot.infinity_polling(
                timeout=POLLING_TIMEOUT,
                long_polling_timeout=LONG_POLLING_TIMEOUT,
                skip_pending=False
            )
        except requests.exceptions.RequestException as error:
            print(f"Temporary Telegram connection error: {error}")
            print(f"Retrying in {RECONNECT_DELAY_SECONDS} seconds...")
            time.sleep(RECONNECT_DELAY_SECONDS)
        except Exception as error:
            print(f"Unexpected bot polling error: {error}")
            traceback.print_exc()
            print(f"Retrying in {RECONNECT_DELAY_SECONDS} seconds...")
            time.sleep(RECONNECT_DELAY_SECONDS)