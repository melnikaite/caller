"""Language codes (ISO 639-1) → English name (for prompts) and native name (for the UI).

The call language only needs the realtime call model and the transcription model, which cover these
widely. The owner language is also the interpreter's output language, so it must be one of the
`gpt-realtime-translate` output languages (TRANSLATE_OUTPUT; verified source in AGENTS.md).
"""

from __future__ import annotations

LANGUAGES: dict[str, tuple[str, str]] = {
    "af": ("Afrikaans", "Afrikaans"),
    "ar": ("Arabic", "العربية"),
    "bg": ("Bulgarian", "Български"),
    "bn": ("Bengali", "বাংলা"),
    "ca": ("Catalan", "Català"),
    "cs": ("Czech", "Čeština"),
    "da": ("Danish", "Dansk"),
    "de": ("German", "Deutsch"),
    "el": ("Greek", "Ελληνικά"),
    "en": ("English", "English"),
    "es": ("Spanish", "Español"),
    "et": ("Estonian", "Eesti"),
    "fa": ("Persian", "فارسی"),
    "fi": ("Finnish", "Suomi"),
    "fr": ("French", "Français"),
    "he": ("Hebrew", "עברית"),
    "hi": ("Hindi", "हिन्दी"),
    "hr": ("Croatian", "Hrvatski"),
    "hu": ("Hungarian", "Magyar"),
    "hy": ("Armenian", "Հայերեն"),
    "id": ("Indonesian", "Bahasa Indonesia"),
    "it": ("Italian", "Italiano"),
    "ja": ("Japanese", "日本語"),
    "ka": ("Georgian", "ქართული"),
    "kk": ("Kazakh", "Қазақ"),
    "ko": ("Korean", "한국어"),
    "lt": ("Lithuanian", "Lietuvių"),
    "lv": ("Latvian", "Latviešu"),
    "ms": ("Malay", "Bahasa Melayu"),
    "nl": ("Dutch", "Nederlands"),
    "no": ("Norwegian", "Norsk"),
    "pl": ("Polish", "Polski"),
    "pt": ("Portuguese", "Português"),
    "ro": ("Romanian", "Română"),
    "ru": ("Russian", "Русский"),
    "sk": ("Slovak", "Slovenčina"),
    "sl": ("Slovenian", "Slovenščina"),
    "sr": ("Serbian", "Српски"),
    "sv": ("Swedish", "Svenska"),
    "sw": ("Swahili", "Kiswahili"),
    "ta": ("Tamil", "தமிழ்"),
    "th": ("Thai", "ไทย"),
    "tl": ("Tagalog", "Tagalog"),
    "tr": ("Turkish", "Türkçe"),
    "uk": ("Ukrainian", "Українська"),
    "ur": ("Urdu", "اردو"),
    "vi": ("Vietnamese", "Tiếng Việt"),
    "zh": ("Chinese", "中文"),
}

# gpt-realtime-translate output languages (`audio.output.language`), see AGENTS.md for the source.
TRANSLATE_OUTPUT = frozenset({"en", "es", "pt", "fr", "ja", "ru", "zh", "de", "ko", "hi", "id", "vi", "it"})

# The bot's "one moment, I'll check" when it asks the owner; said verbatim. Other languages get an
# instruction instead (see prompts.wait_instruction); the planner may also supply one per call.
WAIT_PHRASES = {
    "de": "Moment, ich frage kurz nach.",
    "en": "One moment, let me just check.",
    "es": "Un momento, lo consulto.",
    "fr": "Un instant, je vérifie.",
    "it": "Un attimo, chiedo subito.",
    "pt": "Um momento, vou verificar.",
    "nl": "Een moment, ik vraag het even na.",
    "pl": "Chwileczkę, zaraz sprawdzę.",
    "ru": "Минутку, сейчас уточню.",
    "uk": "Хвилинку, зараз уточню.",
    "tr": "Bir dakika, hemen soruyorum.",
}


def norm(code: str | None, default: str) -> str:
    return (code or default).strip().lower() or default


def name(code: str) -> str:
    """English name, for prompts; unknown codes are passed through."""
    return LANGUAGES.get(code, (code, code))[0]


def native(code: str) -> str:
    return LANGUAGES.get(code, (code, code))[1]


def known(code: str) -> bool:
    return code in LANGUAGES
