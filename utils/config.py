"""
Configuration Module
Loads and validates all environment variables
"""

from typing import Optional
import os
import re
import logging
import secrets
from dotenv import load_dotenv

load_dotenv()

if not os.getenv('TWITCH_TOKEN') and os.getenv('\ufeffTWITCH_TOKEN'):
    for key in list(os.environ.keys()):
        if key.startswith('\ufeff'):
            clean_key = key.lstrip('\ufeff')
            os.environ[clean_key] = os.environ.pop(key)

class Config:
    """Application configuration"""

    @staticmethod
    def _get_int(key, default=None):
        """Helper to safely fetch and convert env vars to int"""
        val = os.getenv(key)
        if val and val.strip().isdigit():
            return int(val)
        return default

    @staticmethod
    def _clean_path(val):
        """Clean file paths, stripping surrounding quotes and repairing \\b backspace escapes from .env"""
        if not val:
            return val
        s = val.strip().strip('"').strip("'")
        if "\x08" in s:
            s = s.replace("\x08", "\\b")
        return s

    # General Config
    IS_PRODUCTION = os.getenv('IS_PRODUCTION', 'true').lower() == 'true'

    # Auth Tokens
    TWITCH_TOKEN = os.getenv('TWITCH_TOKEN')
    TWITCH_CHANNEL = os.getenv('TWITCH_CHANNEL')
    DISCORD_TOKEN = (lambda t: t.strip().strip('"').strip("'") if t else None)(os.getenv('DISCORD_TOKEN'))

    # Discord IDs (Safe Integer Casting)
    GUILD_ID = _get_int('GUILD_ID')
    CATEGORY_ID = _get_int('SUB_CATEGORY_ID')
    FREE_CATEGORY_ID = _get_int('FREE_CATEGORY_ID')
    LOG_CHANNEL_ID = _get_int('CHANNEL_ID')
    ISLAND_ACCESS_ROLE = _get_int('ISLAND_ACCESS_ROLE', 1077997850165772398)
    FIND_BOT_CHANNEL_ID = _get_int('FIND_BOT_CHANNEL_ID', 1450554092626903232)
    # Staff channel holding the Dodo reveal log panel (/revealpanel deploys here by default)
    DODO_REVEAL_PANEL_CHANNEL_ID = _get_int('DODO_REVEAL_PANEL_CHANNEL_ID', 1510392165946359900)
    # Role required to see #chorder-bot and related order channels.
    ANIMAL_CROSSING_ROLE_ID = _get_int('ANIMAL_CROSSING_ROLE_ID', 890283161471295488)
    SUB_RULES_ROLE_ID = _get_int('SUB_RULES_ROLE_ID', 1077997850165772398)
    ORDER_RULES_ROLE_ID = _get_int('ORDER_RULES_ROLE_ID', 1176191811438510231)
    AI_LEARN_CHANNEL_ID = _get_int('AI_LEARN_CHANNEL_ID', 907642922906845264)
    FREE_DODO_BOARD_CHANNEL_ID = _get_int('FREE_DODO_BOARD_CHANNEL_ID', 1500493205672825056)
    AUTOREPLY_CHANNELS = [907642922906845264, 1175875039954993306]
    ALWAYS_AUTOREPLY_CHANNELS = [1515569228453773482]
    ISLAND_STATUS_CHANNEL_ID = _get_int('ISLAND_STATUS_CHANNEL_ID', 1530536651338809415)
    CONTROL_PANEL_CHANNEL_ID = _get_int('CONTROL_PANEL_CHANNEL_ID', 1559482907762884630)
    CONTROL_PANEL_ROLE_ID = _get_int('CONTROL_PANEL_ROLE_ID', 1559583848050851980)


    # Environment Specific Channels
    if IS_PRODUCTION:
        FLIGHT_LISTEN_CHANNEL_ID = _get_int('FLIGHT_LISTEN_CHANNEL_ID', 809295405128089611)
        FREE_ISLAND_FLIGHT_LISTEN_CHANNEL_ID = _get_int('FREE_ISLAND_FLIGHT_LISTEN_CHANNEL_ID')
        FLIGHT_LOG_CHANNEL_ID = _get_int('FLIGHT_LOG_CHANNEL_ID')
        IGNORE_CHANNEL_ID = _get_int('IGNORE_CHANNEL_ID')
        SUB_MOD_CHANNEL_ID = _get_int('SUB_MOD_CHANNEL_ID')
        XLOG_VERBOSE_CHANNEL_ID = _get_int('XLOG_VERBOSE_CHANNEL_ID', 1486899475631968367)
    else:
        # Development / Fallback IDs
        FLIGHT_LISTEN_CHANNEL_ID = 809295405128089611
        FREE_ISLAND_FLIGHT_LISTEN_CHANNEL_ID = None
        FLIGHT_LOG_CHANNEL_ID = 1473286727224524915
        IGNORE_CHANNEL_ID = 809295405128089611
        SUB_MOD_CHANNEL_ID = 1473286794995830845
        XLOG_VERBOSE_CHANNEL_ID = 1491101080430579964

    SUB_FLIGHT_CHANNEL_ID = _get_int('SUB_FLIGHT_CHANNEL_ID', 809295405128089611)


    # Patreon
    PATREON_TOKEN = os.getenv("PATREON_TOKEN")
    PATREON_CAMPAIGN_ID = os.getenv("PATREON_CAMPAIGN_ID")

    # Nookipedia
    NOOKIPEDIA_KEY = os.getenv("NOOKIPEDIA_KEY")

    # AI providers (optional)
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "").strip()
    AI_PROVIDER = os.getenv("AI_PROVIDER", "auto").strip().lower()
    GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
    OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

    # Web Dashboard (mod-only)
    DASHBOARD_SECRET = os.getenv("DASHBOARD_SECRET", "")
    DASHBOARD_FRONTEND_URL = os.getenv("DASHBOARD_FRONTEND_URL", "").strip().rstrip("/")

    # Discord webhook for logging dodo code reveals on the website
    DODO_LOG_WEBHOOK_URL = os.getenv("DODO_LOG_WEBHOOK_URL", "")
    SUGGESTIONS_WEBHOOK_URL = os.getenv("SUGGESTIONS_WEBHOOK_URL", "")
    SUB_FLIGHT_WEBHOOK_URL = os.getenv("SUB_FLIGHT_WEBHOOK_URL", "").strip()

    _FLASK_SECRET_ENV = os.getenv("FLASK_SECRET_KEY", "").strip()
    FLASK_SECRET_KEY: str = _FLASK_SECRET_ENV or DASHBOARD_SECRET or secrets.token_hex(32)
    FLASK_SESSION_DAYS = _get_int("FLASK_SESSION_DAYS", 30)
    AUTH_TOKEN_TTL_DAYS = _get_int("AUTH_TOKEN_TTL_DAYS", 30)
    AUTH_DISCORD_REFRESH_SECONDS = _get_int("AUTH_DISCORD_REFRESH_SECONDS", 300)
    AUTH_DISCORD_STALE_GRACE_SECONDS = _get_int("AUTH_DISCORD_STALE_GRACE_SECONDS", 3600)
    # bot.log (utils/bot_log.py): next to ChoBot, rotated at LOG_MAX_MB into LOG_BACKUPS old copies
    LOG_FILE = os.path.abspath(os.getenv("LOG_FILE", "").strip()
                               or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot.log"))
    LOG_MAX_MB = _get_int("LOG_MAX_MB", 10)
    LOG_BACKUPS = _get_int("LOG_BACKUPS", 5)
    BACKUP_DIR = os.getenv("BACKUP_DIR", "backups").strip() or "backups"
    BACKUP_INTERVAL_HOURS = _get_int("BACKUP_INTERVAL_HOURS", 24)
    # MariaDB backups (utils/db_backup.py): a PRIVATE R2 bucket, never the public maps bucket
    R2_BACKUP_BUCKET = os.getenv("R2_BACKUP_BUCKET", "chobot-backups").strip()
    BACKUP_KEEP = _get_int("BACKUP_KEEP", 5)               # copies kept in R2
    BACKUP_KEEP_LOCAL = _get_int("BACKUP_KEEP_LOCAL", 5)   # copies kept in BACKUP_DIR
    HEALTH_CACHE_MAX_AGE_SECONDS = _get_int("HEALTH_CACHE_MAX_AGE_SECONDS", 7200)
    SERVICE_HEARTBEAT_INTERVAL_SECONDS = _get_int("SERVICE_HEARTBEAT_INTERVAL_SECONDS", 60)

    DISCORD_CLIENT_ID     = os.getenv("DISCORD_CLIENT_ID", "")
    DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
    WEBSITE_LOGIN_LOG_CHANNEL_ID = _get_int("WEBSITE_LOGIN_LOG_CHANNEL_ID", 1510672689998860440)
    API_BASE_URL = os.getenv("API_BASE_URL", "https://console.chopaeng.com").strip().rstrip("/")
    # Where the API listens. The Cloudflare Tunnel connects to localhost; 0.0.0.0 would let anyone
    # who can reach this machine skip Cloudflare and set their own CF-Connecting-IP.
    API_HOST = os.getenv("API_HOST", "127.0.0.1").strip() or "127.0.0.1"
    API_PORT = _get_int("API_PORT", 8100)
    API_THREADS = _get_int("API_THREADS", 48)   # worker threads besides the ones live presence streams hold
    # Sites allowed to call the API with the visitor's cookie (CORS, the cookie CSRF check and
    # /api/auth/session). The localhost entries are the Vite dev server: it proxies /api to this
    # API and forwards Origin: http://localhost:3000, so without them local sign-in fails.
    # Set FRONTEND_ORIGINS (comma-separated) to drop them once nobody develops against this API.
    _FRONTEND_ORIGINS_ENV = os.getenv(
        "FRONTEND_ORIGINS",
        "https://www.chopaeng.com,https://chopaeng.com,http://localhost:5173,http://localhost:3000,https://beta.chopaeng.com",
    )
    FRONTEND_ORIGINS = [
        origin.strip()
        for origin in _FRONTEND_ORIGINS_ENV.split(",")
        if origin.strip()
    ]

    ADMIN_ROLE_ID = _get_int("ADMIN_ROLE_ID")

    R2_ACCOUNT_ID       = os.getenv("R2_ACCOUNT_ID", "")
    R2_ACCESS_KEY_ID    = os.getenv("R2_ACCESS_KEY_ID", "")
    R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "")
    R2_BUCKET_NAME      = os.getenv("R2_BUCKET_NAME", "chobot-maps")
    R2_PUBLIC_URL       = os.getenv("R2_PUBLIC_URL", "")

    DB_BACKEND = os.getenv("DB_BACKEND", "sqlite").strip().lower()
    SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", "")
    DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

    MYSQL_HOST = os.getenv("MYSQL_HOST") or os.getenv("DB_HOST") or os.getenv("MARIADB_HOST", "localhost")
    MYSQL_PORT = _get_int("MYSQL_PORT", _get_int("DB_PORT", _get_int("MARIADB_PORT", 3306)))
    MYSQL_USER = os.getenv("MYSQL_USER") or os.getenv("DB_USER") or os.getenv("MARIADB_USER", "root")
    MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD") or os.getenv("DB_PASSWORD") or os.getenv("MARIADB_PASSWORD", "")
    MYSQL_DATABASE = os.getenv("MYSQL_DATABASE") or os.getenv("DB_NAME") or os.getenv("DB_DATABASE") or os.getenv("MARIADB_DATABASE", "chobot")

    DB_HOST = MYSQL_HOST
    DB_PORT = MYSQL_PORT
    DB_USER = MYSQL_USER
    DB_PASSWORD = MYSQL_PASSWORD
    DB_NAME = MYSQL_DATABASE

    MARIADB_HOST = MYSQL_HOST
    MARIADB_PORT = MYSQL_PORT
    MARIADB_USER = MYSQL_USER
    MARIADB_PASSWORD = MYSQL_PASSWORD
    MARIADB_DATABASE = MYSQL_DATABASE

    # Google Sheets
    WORKBOOK_NAME = os.getenv('WORKBOOK_NAME')
    JSON_KEYFILE = 'service_account.json'
    CACHE_REFRESH_HOURS = 1
    # Data Source (nhl | sheets | auto)
    ITEM_DATA_SOURCE = os.getenv('ITEM_DATA_SOURCE', 'nhl').strip().lower()

    ORDER_BOT_ISLAND = os.getenv('ORDER_BOT_ISLAND', 'Sinta')
    ORDER_BOT_CHANNEL_ID = _get_int('ORDER_BOT_CHANNEL_ID', 1175672083183829075)
    # Seconds the Order Bot gate stays open after the Dodo code is given (shown as a countdown; SysBot doesn't report it).
    ORDER_GATE_SECONDS = _get_int('ORDER_GATE_SECONDS', 180)
    ORDER_BOT_DISCORD_ID = _get_int('ORDER_BOT_DISCORD_ID', 1175671093445537802)
    ORDER_BOT_TWITCH_CHANNEL = os.getenv('ORDER_BOT_TWITCH_CHANNEL') or TWITCH_CHANNEL

    # ChoPaeng Console Order API ({API_BASE_URL}/api/order)
    ORDER_API_URL = (os.getenv('ORDER_API_URL') or '').rstrip('/') or f"{API_BASE_URL}/api/order"


    # SysBot.ACNHOrders HTTP REST API
    # Set SYSBOT_API_URL to the address where SysBot is running, e.g. http://localhost:5202
    # Leave blank to disable live SysBot API integration.
    SYSBOT_API_URL = (os.getenv('SYSBOT_API_URL') or '').rstrip('/')
    # Optional: matches the ApiKey set in SysBot's server.json. Leave blank if no key is configured.
    SYSBOT_API_KEY = os.getenv('SYSBOT_API_KEY', '')

    # Multi-SysBot Port & URL Routing
    SYSBOT_BASE_PORT = _get_int("SYSBOT_BASE_PORT", 8201)
    SYSBOT_URL_TEMPLATE = os.getenv("SYSBOT_URL_TEMPLATE", "").strip()
    SYSBOT_ISLAND_URLS: dict[str, str] = {}
    # Ask SysBot /api/players/positions for live player tiles. Off by default: each request
    # makes SysBot read Switch memory and (re)start its position poller, which competes with
    # the bot's main loop (Dodo codes, arrivals, drops) for the Switch connection. Turn on once
    # SysBot reliably reports visitor_tracking "ok".
    PLAYER_POSITIONS_ENABLED = os.getenv("PLAYER_POSITIONS_ENABLED", "true").strip().lower() in ("true", "1", "yes", "on")

    # Multi-Provider OAuth Settings (Discord, Twitch, Patreon, YouTube)
    DISCORD_LOGIN_ENABLED = os.getenv("DISCORD_LOGIN_ENABLED", "true").lower() in ("true", "1", "yes")
    DISCORD_REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI", "")
    TWITCH_CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "")
    TWITCH_CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "")
    TWITCH_BROADCASTER_ID = os.getenv("TWITCH_BROADCASTER_ID", "")
    # Channel whose live status the website shows (Helix "Get Streams" by login name).
    TWITCH_CHANNEL = os.getenv("TWITCH_CHANNEL", "chopaeng").strip().lower()
    TWITCH_REDIRECT_URI = os.getenv("TWITCH_REDIRECT_URI", "")

    PATREON_CLIENT_ID = os.getenv("PATREON_CLIENT_ID", "")
    PATREON_CLIENT_SECRET = os.getenv("PATREON_CLIENT_SECRET", "")
    PATREON_REDIRECT_URI = os.getenv("PATREON_REDIRECT_URI", "")

    # Patreon / Twitch sign-in (utils/provider_auth.py). A linked account's tier is re-checked
    # this often while its session is in use, and stops counting this long after the last
    # successful check (an account nobody uses is not re-checked).
    PROVIDER_TIER_REFRESH_SECONDS = max(int(os.getenv("PROVIDER_TIER_REFRESH_SECONDS", "1800") or 1800), 300)
    PROVIDER_TIER_MAX_AGE_SECONDS = max(int(os.getenv("PROVIDER_TIER_MAX_AGE_SECONDS", "86400") or 86400), 3600)
    # Optional Fernet key for stored Twitch refresh tokens (Twitch subs can only be re-checked with
    # the viewer's own token). Unset: a key is derived from FLASK_SECRET_KEY / DASHBOARD_SECRET
    # (utils/provider_auth.py). Set one to keep tokens readable across a change of that secret:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    TOKEN_ENC_KEY = os.getenv("TOKEN_ENC_KEY", "").strip()

    YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "")
    YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "")
    # ChoPaeng TV; also used for the website's YouTube live status.
    YOUTUBE_CHANNEL_ID = os.getenv("YOUTUBE_CHANNEL_ID", "UCNKiq8m-qlXcev9fl0rHNBg").strip()
    YOUTUBE_REDIRECT_URI = os.getenv("YOUTUBE_REDIRECT_URI", "")

    # 20 Sub Islands (indices 0..19 -> ports 8201..8220)
    SUB_ISLANDS = [
        "Hiraya", "Tagumpay", "Bahaghari", "Alapaap", "Bituin",
        "Lakan", "Galak", "Aruga", "Likha", "Dalisay",
        "Marahuyo", "Diwa", "Bonita", "Gabay", "Dakila",
        "Kalangitan", "Malaya", "Pangarap", "Giliw", "Adhika",
    ]

    # Sequential Island Port Allocation Order (48 islands)
    ALL_ISLAND_PORT_ORDER = [
        # 20 Sub Islands (indices 0..19 -> ports 8201..8220)
        *SUB_ISLANDS,
        # 27 Free Islands (indices 20..46 -> ports 8221..8247)
        "Kakanggata", "Kalawakan", "Kundiman", "Kilig", "Bathala",
        "Dalangin", "Gunita", "Kaulayaw", "Tala", "Sinagtala",
        "Tinig", "Tadhana", "Maharlika", "Pagsamo", "Harana",
        "Pagsuyo", "Matahom", "Paraluman", "Marilag", "Babaylan",
        "Amihan", "Silakbo", "Banaag", "Dangal", "Kariktan",
        "Sinag", "Giting",
        # 1 Order Bot Island (index 47 -> port 8248)
        "Sinta",
    ]

    @classmethod
    def get_island_name_from_port(cls, port: int | str) -> Optional[str]:
        """Map a network port back to its configured island name."""
        try:
            p = int(port)
        except (ValueError, TypeError):
            return None
        base_port = int(getattr(cls, "SYSBOT_BASE_PORT", 8201) or 8201)
        idx = p - base_port
        if 0 <= idx < len(cls.ALL_ISLAND_PORT_ORDER):
            return cls.ALL_ISLAND_PORT_ORDER[idx]
        return None

    @classmethod
    def resolve_known_island(cls, island_name: str | None) -> Optional[str]:
        """Canonical name of a configured island, or None.

        Accepts a configured island name (any case, optional "Sub Island " prefix) or one of
        their SysBot ports. URLs, arbitrary ports and unknown names are rejected: the result is
        used to build SysBot URLs that carry SYSBOT_API_KEY, so request input must not reach it.
        """
        cleaned = re.sub(r"^sub\s+island\s+", "", str(island_name or "").strip(), flags=re.IGNORECASE).strip()
        if not cleaned:
            return None
        if cleaned.isdigit():
            return cls.get_island_name_from_port(cleaned)
        known = [*cls.ALL_ISLAND_PORT_ORDER, cls.ORDER_BOT_ISLAND, *cls.SYSBOT_ISLAND_URLS.keys()]
        for name in known:
            if name and name.lower() == cleaned.lower():
                return name
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", cleaned) and os.getenv(f"SYSBOT_API_{cleaned.upper()}"):
            return cleaned.title()
        return None

    @classmethod
    def get_island_sysbot_url(cls, island_name: str) -> str:
        """Resolve the SysBot API endpoint for a given island."""
        cleaned = re.sub(r"^sub\s+island\s+", "", (str(island_name or "")).strip(), flags=re.IGNORECASE).strip()
        if not cleaned:
            return (getattr(cls, "SYSBOT_API_URL", "http://localhost:8248") or "http://localhost:8248").rstrip("/")

        # Check if direct URL was supplied
        if cleaned.lower().startswith(("http://", "https://")):
            return cleaned.rstrip("/")

        # Check if numeric port was supplied (e.g. 8220)
        if cleaned.isdigit():
            port_num = int(cleaned)
            if 1024 <= port_num <= 65535:
                return f"http://localhost:{port_num}"

        env_key = f"SYSBOT_API_{cleaned.upper()}"
        env_val = os.getenv(env_key)
        if env_val:
            return env_val.rstrip("/")

        for k, v in cls.SYSBOT_ISLAND_URLS.items():
            if k.lower() == cleaned.lower():
                return v.rstrip("/")

        if cls.SYSBOT_URL_TEMPLATE:
            return cls.SYSBOT_URL_TEMPLATE.format(island=cleaned.lower()).rstrip("/")

        canonical_lower = {name.lower(): idx for idx, name in enumerate(cls.ALL_ISLAND_PORT_ORDER)}
        idx = canonical_lower.get(cleaned.lower())
        base_port = int(getattr(cls, "SYSBOT_BASE_PORT", 8201) or 8201)
        if idx is not None:
            return f"http://localhost:{base_port + idx}"

        return (getattr(cls, "SYSBOT_API_URL", "http://localhost:8248") or "http://localhost:8248").rstrip("/")

    @classmethod
    def get_all_island_sysbot_urls(cls) -> dict[str, str]:
        """Return a mapping of all island names to their SysBot API URLs."""
        return {name: cls.get_island_sysbot_url(name) for name in cls.ALL_ISLAND_PORT_ORDER}

    @classmethod
    def is_order_api_configured(cls) -> bool:
        """Return True if ORDER_API_URL is configured."""
        return bool(cls.ORDER_API_URL)

    @classmethod
    def is_sysbot_configured(cls) -> bool:
        """Return True if SYSBOT_API_URL is set."""
        return bool(cls.SYSBOT_API_URL)


    # Island Lists (fallback defaults; dynamically updated at runtime from Discord sub-category)
    SUB_ISLANDS = [
        "Adhika", "Alapaap", "Aruga", "Bahaghari", "Bituin", "Bonita", "Dakila",
        "Dalisay", "Diwa", "Gabay", "Galak", "Giliw", "Hiraya", "Kalangitan",
        "Lakan", "Likha", "Malaya", "Marahuyo", "Pangarap", "Tagumpay"
    ]

    TWITCH_SUB_ISLANDS = SUB_ISLANDS  

    FREE_ISLANDS = [
        "Kakanggata", "Kalawakan", "Kundiman", "Kilig", "Bathala", "Dalangin",
        "Gunita", "Kaulayaw", "Tala", "Sinagtala", "Tinig", "Tadhana", "Maharlika",
        "Pagsamo", "Harana", "Pagsuyo", "Matahom", "Paraluman", "Marilag", "Babaylan",
        "Amihan", "Silakbo", "Banaag", "Dangal", "Kariktan", "Sinag", "Giting",
    ]

    ORDER_BOT_ISLANDS = [ORDER_BOT_ISLAND] if ORDER_BOT_ISLAND else []

    ISLAND_BOT_ROLE_ID = _get_int('ISLAND_BOT_ROLE_ID')

    # Mod roles — members with these bypass all island access restrictions.
    SENIOR_MOD_ROLE_ID = _get_int("SENIOR_MOD_ROLE_ID")
    BABY_MOD_ROLE_ID   = _get_int("BABY_MOD_ROLE_ID")
    BABY_ISLANDER_ROLE_ID = _get_int("BABY_ISLANDER_ROLE_ID", 782911959422468117)

    # Subscription Tier Role IDs (Patreon, Twitch, YouTube, Server Booster)
    ROLE_CHOSOUP        = _get_int("ROLE_CHOSOUP", 1031974843656192080)
    ROLE_Y_CHOSOUP      = _get_int("ROLE_Y_CHOSOUP", 1048323845771247681)
    ROLE_CHOTATO_CLUB   = _get_int("ROLE_CHOTATO_CLUB", 898373041799696454)
    ROLE_Y_CHOTATO_CLUB = _get_int("ROLE_Y_CHOTATO_CLUB", 1048323845771247679)
    ROLE_CHOCOLATE      = _get_int("ROLE_CHOCOLATE", 1039516557405081601)
    ROLE_Y_CHOCOLATE    = _get_int("ROLE_Y_CHOCOLATE", 1048323845771247680)
    ROLE_CHOFRIES       = _get_int("ROLE_CHOFRIES", 1031974954113179729)
    ROLE_SERVER_BOOSTER = _get_int("ROLE_SERVER_BOOSTER", 760256226448638006)


    # Discord Embed Assets
    EMOJI_SEARCH = "<a:heartside:784055539881214002>"
    EMOJI_FAIL = "<a:CampWarning:1172346431542140961>"
    STAR_PINK = "<a:starpink:784055540321091584>"
    FOOTER_LINE = "https://i.ibb.co/wybN7Xn/lg4jVMT.gif"
    INDENT = "<a:starsparkle1:766724172474220574>"
    DROPBOT_INFO = "Try using <@&807096897453031425> to drop the specific item.\nCheck <#782872507551055892> for help."
    DEFAULT_PFP = "https://static-cdn.jtvnw.net/jtv_user_pictures/cf6b6d6c-f9b6-4bad-b034-391d7d32b9c3-profile_image-70x70.png"

    @classmethod
    def validate(cls, needs_twitch: bool = True):
        """Validate required environment variables exist and are not empty"""
        required_vars = [
            'DISCORD_TOKEN',
            'WORKBOOK_NAME', 'GUILD_ID', 'CATEGORY_ID',
            'PATREON_TOKEN', 'PATREON_CAMPAIGN_ID'
        ]
        if needs_twitch:
            required_vars.extend(['TWITCH_TOKEN', 'TWITCH_CHANNEL'])

        missing = []
        for var in required_vars:
            val = getattr(cls, var, None)
            
            # Check for None (Missing)
            if val is None:
                missing.append(var)
            # Check for Empty Strings (if it's a string)
            elif isinstance(val, str) and not val.strip():
                missing.append(var)

        if missing:
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        if cls.IS_PRODUCTION and not cls.DASHBOARD_SECRET:
            raise ValueError("DASHBOARD_SECRET is required in production")

        if cls.IS_PRODUCTION and not (cls._FLASK_SECRET_ENV or cls.DASHBOARD_SECRET):
            raise ValueError("FLASK_SECRET_KEY or DASHBOARD_SECRET is required in production")

        # Warnings, not errors: a running deployment must not stop starting over them.
        # DASHBOARD_SECRET is a bearer password (admin, acting for any mod, OTA update) that can be
        # tried on any route, so only its length keeps guessing it out of reach.
        if cls.IS_PRODUCTION and cls.DASHBOARD_SECRET and len(cls.DASHBOARD_SECRET) < 32:
            logging.getLogger("Config").warning(
                "DASHBOARD_SECRET is %d characters; use 32+ random ones "
                "(python -c \"import secrets; print(secrets.token_urlsafe(32))\")",
                len(cls.DASHBOARD_SECRET))
        if cls.IS_PRODUCTION and not cls._FLASK_SECRET_ENV:
            logging.getLogger("Config").warning(
                "FLASK_SECRET_KEY is not set, so session cookies are signed with DASHBOARD_SECRET. "
                "Set a separate FLASK_SECRET_KEY (and TOKEN_ENC_KEY first if it isn't set: stored "
                "Patreon/Twitch tokens are encrypted with a key derived from these secrets).")

        if cls.DB_BACKEND not in {"sqlite", "mysql", "mariadb"}:
            raise ValueError("DB_BACKEND must be one of: sqlite, mysql, mariadb")

        if cls.DB_BACKEND in {"mysql", "mariadb"} and not cls.DATABASE_URL:
            mysql_missing = [
                name for name, value in {
                    "MYSQL_HOST": cls.MYSQL_HOST,
                    "MYSQL_USER": cls.MYSQL_USER,
                    "MYSQL_DATABASE": cls.MYSQL_DATABASE,
                }.items()
                if not value
            ]
            if mysql_missing:
                raise ValueError(f"Missing MySQL database settings: {', '.join(mysql_missing)}")

        return True

