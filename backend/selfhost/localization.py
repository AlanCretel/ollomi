"""User-facing text the server itself writes into conversations.

The transcription language is already chosen per user, but titles, fallback
labels and the summary prompt used to be Spanish for everyone. This module is
the single owner of those strings and of the language a summary must use.
"""

DEFAULT_LANGUAGE = "es"

LABELS = {
    "es": {
        "new_conversation": "Nueva conversación",
        "conversation": "Conversación",
        "no_speech": "Sin voz detectada",
        "transcription_failed": "No se pudo transcribir el audio",
        "summary_failed": "No se pudo resumir la conversación",
    },
    "ca": {
        "new_conversation": "Conversa nova",
        "conversation": "Conversa",
        "no_speech": "No s'ha detectat veu",
        "transcription_failed": "No s'ha pogut transcriure l'àudio",
        "summary_failed": "No s'ha pogut resumir la conversa",
    },
    "en": {
        "new_conversation": "New conversation",
        "conversation": "Conversation",
        "no_speech": "No speech detected",
        "transcription_failed": "The audio could not be transcribed",
        "summary_failed": "The conversation could not be summarized",
    },
    "fr": {
        "new_conversation": "Nouvelle conversation",
        "conversation": "Conversation",
        "no_speech": "Aucune voix détectée",
        "transcription_failed": "L'audio n'a pas pu être transcrit",
        "summary_failed": "La conversation n'a pas pu être résumée",
    },
}

# Small local models follow a language name far better than an ISO code.
LANGUAGE_NAMES = {
    "ca": "Catalan",
    "de": "German",
    "en": "English",
    "es": "Spanish",
    "eu": "Basque",
    "fr": "French",
    "gl": "Galician",
    "it": "Italian",
    "nl": "Dutch",
    "pl": "Polish",
    "pt": "Portuguese",
}


def base_language(language):
    """Reduce `fr-FR`/`fr_FR` to `fr`; unset, `auto` and `multi` mean unknown."""
    code = (language or "").strip().lower().replace("_", "-").split("-")[0]
    return "" if code in {"", "auto", "multi"} else code


def label(key, language=None):
    code = base_language(language) or DEFAULT_LANGUAGE
    # A language without a translation reads better in English than in Spanish.
    return LABELS.get(code, LABELS["en"])[key]


def output_language_rule(language=None):
    """Prompt line fixing the language of a summary, whatever the prompt's own language."""
    code = base_language(language)
    if not code:
        return "OUTPUT LANGUAGE: write every text value in the same language as the transcript."
    name = LANGUAGE_NAMES.get(code, f'the language with ISO code "{code}"')
    return (
        f"OUTPUT LANGUAGE: write every text value in {name}, even though these instructions are in another language. "
        "Keep JSON keys, enum values and every source_quote exactly as specified or spoken."
    )
