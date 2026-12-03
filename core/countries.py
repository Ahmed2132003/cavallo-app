"""
Part CT1 - single source of truth for countries (the 22 Arab League members).

Everything that needs a country list or an ISO2 check imports it from here:
the public GET /api/v1/countries/ endpoint (core/views.py), the profile
serializers (businesses/serializers.py), the legacy-data migration
(businesses/migrations/0012_ct1_country_iso2.py) and the search country filter
(search/services.py). Do not copy these definitions anywhere else.

Two lookups, deliberately different in strictness:

* normalize_iso2()          - STRICT. Used for every new write and for search.
                              Accepts only a registered ISO2 code (trimmed,
                              case-insensitive). Country names are rejected.
* resolve_country_value()   - LENIENT. Used only by the data migration to map
                              old free text (English or Arabic name) to ISO2.
                              Returns None for anything it does not recognise,
                              so unknown values are never guessed.
"""

from typing import NamedTuple, Optional


class Country(NamedTuple):
    iso2: str
    name_en: str
    name_ar: str
    dial_code: str


# Stable order: English name, A-Z. The public endpoint returns this order.
ARAB_COUNTRIES = (
    Country("DZ", "Algeria", "الجزائر", "+213"),
    Country("BH", "Bahrain", "البحرين", "+973"),
    Country("KM", "Comoros", "جزر القمر", "+269"),
    Country("DJ", "Djibouti", "جيبوتي", "+253"),
    Country("EG", "Egypt", "مصر", "+20"),
    Country("IQ", "Iraq", "العراق", "+964"),
    Country("JO", "Jordan", "الأردن", "+962"),
    Country("KW", "Kuwait", "الكويت", "+965"),
    Country("LB", "Lebanon", "لبنان", "+961"),
    Country("LY", "Libya", "ليبيا", "+218"),
    Country("MR", "Mauritania", "موريتانيا", "+222"),
    Country("MA", "Morocco", "المغرب", "+212"),
    Country("OM", "Oman", "عُمان", "+968"),
    Country("PS", "Palestine", "فلسطين", "+970"),
    Country("QA", "Qatar", "قطر", "+974"),
    Country("SA", "Saudi Arabia", "السعودية", "+966"),
    Country("SO", "Somalia", "الصومال", "+252"),
    Country("SD", "Sudan", "السودان", "+249"),
    Country("SY", "Syria", "سوريا", "+963"),
    Country("TN", "Tunisia", "تونس", "+216"),
    Country("AE", "United Arab Emirates", "الإمارات العربية المتحدة", "+971"),
    Country("YE", "Yemen", "اليمن", "+967"),
)

COUNTRIES_BY_ISO2 = {country.iso2: country for country in ARAB_COUNTRIES}

# Arabic short-vowel marks (U+064B..U+0652) and tatweel (U+0640) are ignored
# when matching legacy names, so "عمان" and "عُمان" are the same name.
_ARABIC_MARKS = dict.fromkeys([*range(0x064B, 0x0653), 0x0640])


def _fold_name(text: str) -> str:
    """Trim, collapse inner whitespace, drop Arabic marks, case-fold."""
    return " ".join(text.translate(_ARABIC_MARKS).split()).casefold()


_ISO2_BY_LEGACY_NAME = {}
for _country in ARAB_COUNTRIES:
    _ISO2_BY_LEGACY_NAME[_fold_name(_country.name_en)] = _country.iso2
    _ISO2_BY_LEGACY_NAME[_fold_name(_country.name_ar)] = _country.iso2


def normalize_iso2(value) -> Optional[str]:
    """Return the upper-case ISO2 code for `value`, or None if it is not one.

    Trims whitespace and ignores case ("  eg " -> "EG"). Country names
    ("Egypt", "مصر") and unregistered codes ("XX") return None.
    """
    if not isinstance(value, str):
        return None
    code = value.strip()
    # isascii(): keep look-alike characters (e.g. Turkish dotless i) out.
    if not code.isascii():
        return None
    code = code.upper()
    return code if code in COUNTRIES_BY_ISO2 else None


def resolve_country_value(value) -> Optional[str]:
    """Migration-only. ISO2 code for an ISO2 code OR a legacy English/Arabic name.

    Returns None when nothing matches; the caller must then leave the stored
    value untouched. Never use this for new writes - see normalize_iso2().
    """
    if not isinstance(value, str):
        return None
    return normalize_iso2(value) or _ISO2_BY_LEGACY_NAME.get(_fold_name(value))


def countries_as_dicts() -> list:
    """Public payload: exactly iso2, name_en, name_ar, dial_code per country."""
    return [
        {
            "iso2": country.iso2,
            "name_en": country.name_en,
            "name_ar": country.name_ar,
            "dial_code": country.dial_code,
        }
        for country in ARAB_COUNTRIES
    ]
