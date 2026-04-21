"""
═══════════════════════════════════════════════════════════════════════
  BUNDLED CONFIG — Yahan apni keys daal de, fir .exe build kar.
  Friends ko .exe bhejne par koi .env file ki zarurat NAHI padegi.
═══════════════════════════════════════════════════════════════════════

⚠️  WARNING: Yeh file aapki keys .exe ke andar bake kar degi.
    Friends jab use karenge, aapka Gemini quota aur Gmail use hoga.
    Galat haathon mein gayi toh keys leak ho sakti hain.
"""

# Apna Gemini API key yahan paste karo (https://aistudio.google.com/app/apikey)
BUNDLED_GEMINI_API_KEY = "AIzaSyBmHULj3lSnK96qHYzHQbFX5DBK-XPKEdI"

# Apna Gmail (admin approval emails ke liye)
BUNDLED_EMAIL_ADDRESS = "akshathpatel779@gmail.com"

# Gmail App Password (16 chars, no spaces) — myaccount.google.com/apppasswords
BUNDLED_EMAIL_APP_PASSWORD = "dvdx tknw olnd hrae"

# Admin email (jaha approval requests aayengi)
BUNDLED_ADMIN_EMAIL = "akshathpatel779@gmail.com"

# Session secret (koi bhi random string)
BUNDLED_SESSION_SECRET = "noobxmod-super-secret-random-string-change-this-12345"

# Database — blank rakho toh local SQLite file ban jayegi har user ke PC pe
BUNDLED_DATABASE_URL = "postgresql://neondb_owner:npg_fkHaPbGvN35Y@ep-blue-darkness-am9djudc-pooler.c-5.us-east-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"

# Optional: Ollama (agar friends ke pas Ollama install hai aur OLLAMA_MODEL env var set kiya)
# Bundled config mein blank chhodo — har friend apni choice kar lega
BUNDLED_OLLAMA_MODEL = ""
