"""Map freeform location strings onto ISO country codes.

Deliberately small: it only needs to resolve the places you would actually move
to, plus the handful of phrasings boards use for "remote, but only from here".
"""

from __future__ import annotations

import re

from carodi.models import Opportunity, Remote, slug

# country code -> phrases that imply it. Cities included because postings very
# often say "Berlin" and never say "Germany".
COUNTRY_HINTS: dict[str, tuple[str, ...]] = {
    "GB": ("united kingdom", "uk", "england", "scotland", "wales", "london", "manchester",
           "cambridge", "oxford", "edinburgh", "bristol", "leeds", "glasgow", "birmingham",
           "belfast", "cardiff", "sheffield", "nottingham", "liverpool", "newcastle",
           "southampton", "brighton", "aberdeen", "guildford", "milton keynes", "great britain"),
    "IE": ("ireland", "dublin", "cork", "galway", "limerick"),
    "DE": ("germany", "deutschland", "berlin", "munich", "münchen", "hamburg", "frankfurt",
           "cologne", "köln", "stuttgart", "karlsruhe", "leipzig", "düsseldorf", "dusseldorf",
           "nuremberg", "nürnberg", "dresden", "hannover", "hanover", "bremen", "bonn", "aachen",
           "darmstadt", "mannheim", "heidelberg", "dortmund", "freiburg", "walldorf", "potsdam"),
    "NL": ("netherlands", "holland", "amsterdam", "rotterdam", "utrecht", "eindhoven",
           "the hague", "den haag", "delft", "groningen", "haarlem", "leiden", "nijmegen", "arnhem",
           "veldhoven", "hilversum", "enschede", "tilburg", "breda"),
    "SE": ("sweden", "stockholm", "gothenburg", "göteborg", "malmö", "lund", "uppsala",
           "linköping", "västerås", "umeå", "örebro", "solna", "luleå", "helsingborg"),
    "DK": ("denmark", "copenhagen", "københavn", "aarhus", "odense", "aalborg"),
    "NO": ("norway", "oslo", "bergen", "trondheim", "stavanger"),
    "FI": ("finland", "helsinki", "espoo", "tampere", "oulu", "turku"),
    "FR": ("france", "paris", "lyon", "toulouse", "grenoble", "nantes", "sophia antipolis",
           "lille", "bordeaux", "marseille", "strasbourg", "rennes", "montpellier"),
    "ES": ("spain", "madrid", "barcelona", "valencia", "seville", "sevilla", "málaga",
           "malaga", "bilbao", "zaragoza"),
    "PT": ("portugal", "lisbon", "lisboa", "porto", "braga"),
    "IT": ("italy", "milan", "milano", "rome", "roma", "turin", "torino", "bologna", "pisa",
           "genoa"),
    "CH": ("switzerland", "zurich", "zürich", "geneva", "lausanne", "basel", "bern", "genève",
           "zug", "lugano", "winterthur"),
    "AT": ("austria", "vienna", "wien", "graz", "linz", "salzburg", "innsbruck"),
    "BE": ("belgium", "brussels", "antwerp", "ghent", "leuven", "gent", "antwerpen",
           "bruxelles", "brussel"),
    "PL": ("poland", "warsaw", "krakow", "kraków", "wroclaw", "wrocław", "gdansk", "gdańsk",
           "poznan", "poznań", "lodz", "łódź", "katowice", "warszawa"),
    "CZ": ("czech", "prague", "praha", "brno"),
    "EE": ("estonia", "tallinn", "tartu"),
    "LU": ("luxembourg",),
    "IS": ("iceland", "reykjavik", "reykjavík"),
    "MT": ("malta", "valletta", "sliema"),
    "US": ("united states", "usa", "u.s.", "new york", "san francisco", "seattle", "austin",
           "boston", "chicago", "denver", "los angeles", "california", "texas", "remote us",
           "us remote", "nyc", "bay area", "palo alto", "mountain view", "menlo park", "sunnyvale",
           "san jose", "santa clara", "san diego", "san mateo", "redwood city", "cupertino",
           "washington dc", "washington d c", "atlanta", "miami", "dallas", "houston",
           "philadelphia", "pittsburgh", "phoenix", "minneapolis", "detroit", "raleigh",
           "nashville", "salt lake city", "brooklyn", "sf"),
    "CA": ("canada", "toronto", "vancouver", "montreal", "montréal", "ottawa", "waterloo",
           "calgary", "edmonton", "kitchener", "winnipeg"),
    "TR": ("turkey", "türkiye", "istanbul", "ankara", "izmir"),
    "AE": ("uae", "united arab emirates", "dubai", "abu dhabi"),
    "JO": ("jordan", "amman"),
    "CY": ("cyprus", "nicosia", "lefkosa", "lefkoşa", "limassol", "larnaca", "famagusta"),
    # Some of the below are targets (JP, KR, SG, AU, NZ, SA, QA, KW, BH); the
    # rest are not. Both belong here: a location this table cannot recognize
    # falls through to a description scan and can be mislabelled entirely, so
    # knowing a place exists matters even when you would never move there.
    "CN": ("china", "beijing", "shanghai", "shenzhen", "hangzhou", "guangzhou"),
    "IN": ("india", "bengaluru", "bangalore", "hyderabad", "mumbai", "pune", "gurgaon",
           "gurugram", "chennai", "delhi", "noida"),
    "JP": ("japan", "tokyo", "osaka", "kyoto"),
    "KR": ("south korea", "seoul"),
    "SG": ("singapore",),
    "AU": ("australia", "sydney", "melbourne", "brisbane", "perth"),
    "NZ": ("new zealand", "auckland", "wellington"),
    "BR": ("brazil", "brasil", "são paulo", "sao paulo", "rio de janeiro", "belo horizonte"),
    "MX": ("mexico", "méxico", "mexico city", "guadalajara", "monterrey"),
    "AR": ("argentina", "buenos aires", "córdoba"),
    "IL": ("israel", "tel aviv", "herzliya", "haifa"),
    "ZA": ("south africa", "cape town", "johannesburg"),
    "NG": ("nigeria", "lagos", "abuja"),
    "KE": ("kenya", "nairobi"),
    "EG": ("egypt", "cairo", "alexandria"),
    "SA": ("saudi arabia", "riyadh", "jeddah", "dammam", "neom"),
    "QA": ("qatar", "doha"),
    "KW": ("kuwait",),
    "BH": ("bahrain", "manama"),
    "UA": ("ukraine", "kyiv", "kiev", "lviv"),
    "RO": ("romania", "bucharest", "cluj", "cluj napoca", "iasi", "timisoara"),
    "BG": ("bulgaria", "sofia", "plovdiv"),
    "HU": ("hungary", "budapest"),
    "GR": ("greece", "athens", "thessaloniki"),
    "HR": ("croatia", "zagreb", "split"),
    "RS": ("serbia", "belgrade", "novi sad"),
    "LT": ("lithuania", "vilnius", "kaunas"),
    "LV": ("latvia", "riga"),
    "SK": ("slovakia", "bratislava", "kosice"),
    "SI": ("slovenia", "ljubljana"),
    "PH": ("philippines", "manila", "cebu"),
    "ID": ("indonesia", "jakarta"),
    "VN": ("vietnam", "hanoi", "ho chi minh"),
    "TW": ("taiwan", "taipei", "hsinchu"),
    "HK": ("hong kong",),
    "MY": ("malaysia", "kuala lumpur", "penang"),
    "TH": ("thailand", "bangkok"),
    "CO": ("colombia", "bogotá", "bogota", "medellín", "medellin"),
    "CL": ("chile",),
    "PE": ("peru",),
    "CR": ("costa rica",),
    "MA": ("morocco", "casablanca", "rabat"),
    "TN": ("tunisia", "tunis"),
    "LB": ("lebanon", "beirut"),
    "BD": ("bangladesh", "dhaka"),
    "LK": ("sri lanka", "colombo"),
    "KZ": ("kazakhstan", "almaty"),
    "GH": ("ghana", "accra"),
    "PK": ("pakistan", "lahore", "karachi", "islamabad"),
}

#: Location strings that name no place at all. Only for these is it safe to
#: fall back to scanning the description for a country.
_UNINFORMATIVE = frozenset(
    {
        "", "remote", "in office", "in-office", "hybrid", "onsite", "on site", "on-site",
        "various", "various locations", "multiple locations", "multiple", "global",
        "worldwide", "anywhere", "flexible", "distributed", "tbd", "n a", "unspecified",
        "other", "office", "hq",
    }
)

# Phrases meaning "remote but geographically restricted", which is the single
# most common way a promising listing turns out to be inapplicable.
_EU_WIDE = ("europe", " eu ", "emea", "european union", " eea ", "cet timezone", " cest ")

#: Words that say how you work rather than where.
_PLACELESS = re.compile(
    r"\b(remote|remotely|fully|100|hybrid|home|based|office|in|from|work|working|wfh|first"
    r"|friendly|only|ok|optional|flexible|distributed|various|multiple|locations?|or|and|the"
    r"|on|site|onsite|any|anywhere|worldwide|world|time|timezones?|full|part|global|international|unspecified|other)\b"
)
#: Regions that are not a country, and not one you can work from.
_ELSEWHERE = re.compile(
    r"\b(latam|latin america|south america|north america|americas|apac|asia pacific|africa)\b"
)

_ANYWHERE = ("worldwide", "anywhere in the world", "global", "any location", "fully distributed")

_PHRASE_CACHE = [(cc, tuple(slug(p) for p in hints)) for cc, hints in COUNTRY_HINTS.items()]


_US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california",
    "CO": "colorado", "CT": "connecticut", "DE": "delaware", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa",
    "KS": "kansas", "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland",
    "MA": "massachusetts", "MI": "michigan", "MN": "minnesota", "MS": "mississippi",
    "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada", "NH": "new hampshire",
    "NJ": "new jersey", "NM": "new mexico", "NY": "new york", "NC": "north carolina",
    "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania",
    "RI": "rhode island", "SC": "south carolina", "SD": "south dakota", "TN": "tennessee",
    "TX": "texas", "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "washington",
    "WV": "west virginia", "WI": "wisconsin", "WY": "wyoming", "DC": "district of columbia",
}
_PROVINCES = {
    "ON": "ontario", "QC": "quebec", "BC": "british columbia", "AB": "alberta",
    "MB": "manitoba", "NS": "nova scotia", "NB": "new brunswick", "SK": "saskatchewan",
}
_REGION_NAMES = {
    # The country Georgia is far more often meant than not, outside the US.
    **{name: "US" for name in _US_STATES.values() if name != "georgia"},
    **{name: "CA" for name in (*_PROVINCES.values(), "québec")},
    "new south wales": "AU", "queensland": "AU",
}
#: "Boston, MA", "Austin, TX, US", "San Jose, CA 95134".
_REGION_CODE = re.compile(
    r"^.*?,\s*([A-Z]{2})(?:\s+\d{5})?(?:,?\s*(?:USA?|United States.*|Canada|CAN))?$"
)
_SEPARATOR = re.compile(r"\s*[;|/•\n]\s*|\s+(?:or|and|&)\s+")


def _region(place: str) -> str | None:
    """The country of a US state, Canadian province or similar, if one is named.

    This outranks the city: "Cambridge, MA" is not in England.
    """
    words = f" {slug(place)} "
    for name, country in _REGION_NAMES.items():
        if f" {name} " in words:
            return country
    if re.match(r"\s*(?:USA?|United States)\s*[-,:(]", place):
        return "US"
    match = _REGION_CODE.match(place.strip())
    code = match and match[1]
    if not code or not (code in _US_STATES or code in _PROVINCES):
        return None
    # Some state codes are also country codes: "Berlin, DE", "Toronto, CA".
    # Believe the country when the city is in it. Germany gets the benefit of
    # the doubt, because few postings are in Delaware and many in small towns.
    if code == "DE" or code in _phrases(place):
        return None if code in _phrases(place) else "DE"
    return "US" if code in _US_STATES else "CA"


def _phrases(text: str) -> list[str]:
    hay = f" {slug(text)} "
    # Word-boundary match so 'uk' does not fire inside 'ukraine'.
    return [code for code, phrases in _PHRASE_CACHE if any(f" {p} " in hay for p in phrases)]


def detect_countries(text: str) -> list[str]:
    """Return every country code plausibly referenced by a location string."""
    found: list[str] = []
    for place in _SEPARATOR.split(text or ""):
        if region := _region(place):
            codes = [region]
        else:
            codes = _phrases(place)
            if not codes and re.search(r"\bUSA?\b", place):
                codes = ["US"]
        found += [c for c in codes if c not in found]
    return found


def uninformative_location(location: str) -> bool:
    """True when the location field names no place, only a work arrangement."""
    return slug(location) in _UNINFORMATIVE


def annotate(opp: Opportunity) -> None:
    """Fill in `countries` and flag geographic openness of remote roles."""
    text = f"{opp.location_raw} | {opp.title}"

    # A source that states the country authoritatively is not second-guessed.
    # EURES returns ISO codes directly, and guessing from its location string
    # would be strictly worse -- "DE" matches none of the German hints, so the
    # role would end up with no country at all and be rejected as unlocatable.
    if opp.countries:
        _annotate_remote_flags(opp, text)
        return

    # Where the location names a place it is believed over the title, which may
    # mention another ("Engineer, London Markets" in New York).
    codes = detect_countries(opp.location_raw) or detect_countries(opp.title)

    # Fall back to the description only when the location field named no place
    # at all. If it says "Beijing, China" and we simply do not recognize it,
    # scanning the description would find the company's US offices and
    # confidently mislabel a Beijing role as American.
    if not codes and opp.description and uninformative_location(opp.location_raw):
        codes = detect_countries(opp.description[:600])

    opp.countries = sorted(set(codes))
    _annotate_remote_flags(opp, text)


def _annotate_remote_flags(opp: Opportunity, text: str) -> None:
    """Flag how geographically open a remote role is."""
    hay = f" {slug(text)} "
    opp.enrichment["region_eu_wide"] = any(p in hay for p in _EU_WIDE)
    opp.enrichment["region_anywhere"] = any(p in hay for p in _ANYWHERE)

    # "Remote" with no place named is usually genuinely open. "Remote, Springfield"
    # is not: the place is just one this table does not know. Say so rather than
    # guess, and the role is held back where you can still find it.
    if opp.remote is Remote.REMOTE and not opp.countries:
        place = _PLACELESS.sub(" ", slug(opp.location_raw)).strip()
        opp.enrichment["region_anywhere"] = not _ELSEWHERE.search(hay)
        if place and not opp.enrichment["region_eu_wide"] and not any(
            p in hay for p in _ANYWHERE
        ):
            opp.enrichment["unknown_place"] = opp.location_raw[:40]
