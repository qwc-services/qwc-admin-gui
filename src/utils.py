import json
import logging
import os
import pathlib

# Load translation strings, English is used for the strings missing in the
# locale
DEFAULT_LOCALE = os.environ.get('DEFAULT_LOCALE', 'en')
FALLBACK_LOCALE = 'en'
translations = {}
for locale in dict.fromkeys([DEFAULT_LOCALE, FALLBACK_LOCALE]):
    try:
        # Get the directory of utils.py
        script_directory = pathlib.Path(__file__).resolve().parent
        # Adjust the path based on the script directory
        path = script_directory / f'translations/{locale}.json'
        with open(path) as f:
            translations[locale] = json.load(f)
    except Exception as e:  # noqa: PERF203
        logging.error(
            f"Failed to load translation strings for locale '{locale}' from {path}\n{e}"
        )

def lookup_translation(value, locale = DEFAULT_LOCALE, fallback = True):
    """Return the translation string of a message id in a locale, or in the
    fallback locale if it is missing there, or None if it is missing in both.

    :param str value: Message id
    :param str locale: Locale
    :param bool fallback: Whether to look in the fallback locale
    """
    # traverse translations dict for locale, then for the fallback locale
    parts = value.split('.')
    for lookup_locale in (locale, FALLBACK_LOCALE) if fallback else (locale,):
        lookup = translations.get(lookup_locale, {})
        for part in parts:
            # get next lookup level, if available
            lookup = lookup.get(part) if isinstance(lookup, dict) else None
            if lookup is None:
                break
        if isinstance(lookup, str):
            return lookup
    return None

def i18n(value, args = None, locale = DEFAULT_LOCALE):
    args = args or []
    text = lookup_translation(value, locale)
    # return input value if not found
    return (value if text is None else text).format(*args)
