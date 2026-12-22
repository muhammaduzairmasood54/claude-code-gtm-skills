#!/usr/bin/env python3
"""
Lead list QA for company lists and contact (decision-maker) lists.

Usage:
  python qa_check.py LEADS.(csv|xlsx) [options]

Options:
  --blocklist FILE [FILE ...]   Block / inactive / do-not-contact lists (csv, xlsx, txt)
  --out PATH                    Output .xlsx (default: <input>_QA.xlsx next to the input)
  --sheet NAME                  Sheet to read when the input is .xlsx
  --map field=Column ...        Override column detection, e.g. --map email="Work Email"
  --type contacts|companies     Force list type (auto-detected by default)
  --no-domains                  Skip live domain checks (DNS / HTTP / parked / redirects)
  --domain-cache PATH           JSON cache of domain results (default: .domain_cache.json beside output)
  --max-per-account N           Contacts allowed per company before flagging (default 3)
  --parent-map FILE             CSV with columns domain (or company) and parent, to confirm groups
                                (optional column keep=yes marks the row to keep in that group)
  --decisions FILE              Decisions file (csv/xlsx) applied on this run: keep, drop or edit rows.
                                The run writes it back with any new open questions appended.
  --profile FILE                Saved column mapping (json). Loaded if it exists, saved after the run.
  --dry-run                     Only print detected columns and list type, then exit

Several input files can be passed at once; rows found in an earlier list are flagged.
Never modifies the input file. Writes a results workbook, a clean CSV, a decisions
file and a markdown summary per list, and prints a JSON summary to stdout.
"""
import argparse
import json
import os
import re
import socket
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher

try:
    import pandas as pd
except ImportError:
    sys.exit("pandas is required: pip install pandas openpyxl")

try:
    from rapidfuzz import fuzz

    def similarity(a, b):
        return fuzz.ratio(a, b) / 100.0
except ImportError:
    def similarity(a, b):
        return SequenceMatcher(None, a, b).ratio()

try:
    import dns.resolver  # optional, enables MX checks
    HAS_DNSPY = True
except ImportError:
    HAS_DNSPY = False


# =====================================================================
# Editable settings. Adjust these lists to fit your ICP and conventions.
# =====================================================================
MAX_PER_ACCOUNT_DEFAULT = 3

FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in", "ymail.com",
    "hotmail.com", "hotmail.co.uk", "outlook.com", "live.com", "msn.com", "aol.com",
    "icloud.com", "me.com", "mac.com", "protonmail.com", "proton.me", "gmx.com", "gmx.de",
    "gmx.net", "web.de", "mail.com", "zoho.com", "yandex.com", "yandex.ru", "qq.com",
    "163.com", "126.com", "rediffmail.com", "tutanota.com", "fastmail.com", "hey.com",
    "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "bellsouth.net", "cox.net",
    "btinternet.com", "orange.fr", "free.fr", "laposte.net", "libero.it", "t-online.de",
}

ROLE_PREFIXES = {
    "info", "sales", "hello", "hi", "contact", "contactus", "support", "help", "admin",
    "office", "team", "hr", "jobs", "careers", "recruiting", "marketing", "billing",
    "accounts", "accounting", "finance", "enquiries", "inquiries", "enquiry", "inquiry",
    "noreply", "no-reply", "donotreply", "webmaster", "postmaster", "press", "media",
    "legal", "privacy", "service", "customerservice", "orders", "booking", "bookings",
    "reception", "general", "mail", "email", "partners", "partnerships", "invoices", "ops",
}

NAME_PREFIXES = [
    "dr", "mr", "mrs", "ms", "miss", "mx", "prof", "professor", "sir", "dame", "rev",
    "hon", "capt", "col", "maj", "lt", "sgt", "engr", "eng", "atty", "ca", "adv",
]

# Credentials / certifications. Stripped from names only when written in caps,
# with dots, or after a comma, so real surnames like "Do" or "Ma" survive.
CREDENTIALS = {
    "cpa", "cfa", "mba", "phd", "md", "dds", "dmd", "do", "rn", "np", "pa", "pac", "pe",
    "pmp", "esq", "jd", "cfp", "chfc", "clu", "cissp", "cism", "cisa", "shrm", "shrmcp",
    "shrmscp", "phr", "sphr", "csm", "cpm", "leed", "leedap", "ap", "aia", "mph", "msc",
    "ms", "ma", "ba", "bs", "bsc", "llm", "lpc", "lcsw", "cma", "cia", "ea", "frm", "acca",
    "aca", "fca", "ccna", "itil", "pmi", "cpp", "cdp", "cscp", "cpim", "cfe", "crisc",
    "cips", "mcips", "fcca", "cga", "cmc", "pcc", "acc", "mcc", "cpc", "ret", "faia",
    "facs", "facp", "mbbs", "dvm", "pharmd", "edd", "dba", "mcse", "aws", "pmpr", "cqe",
}
GENERATIONAL = {"jr", "sr", "ii", "iii", "iv", "v"}

# Title keywords that usually mean "not a decision maker". Review, not remove.
TITLE_EXCLUDE = [
    r"\bintern(ship)?\b", r"\bstudent\b", r"\bformer\b", r"\bex[- ]", r"\bretired\b",
    r"\bfreelanc", r"\bself[- ]employed\b", r"\bseeking\b", r"\blooking for\b",
    r"\bopen to (work|opportunities)\b", r"\bunemployed\b", r"\bvolunteer\b",
    r"\btrainee\b", r"\bapprentice\b", r"\bassistant\b(?! (vice president|vp|general counsel|director))",
    r"\bjunior\b", r"\bgraduate\b", r"\bin transition\b", r"\bcareer break\b",
]

LEGAL_SUFFIXES = [
    "incorporated", "inc", "llc", "l.l.c", "ltd", "limited", "corp", "corporation", "co",
    "gmbh", "ag", "s.a", "sa", "srl", "s.r.l", "bv", "b.v", "nv", "n.v", "plc", "pty ltd",
    "pty", "pvt ltd", "pvt", "private limited", "llp", "lp", "l.p", "oy", "ab", "kk",
    "sas", "sarl", "spa", "s.p.a", "pllc", "pc", "p.c", "lda", "ltda", "s.l", "sl", "bhd",
    "sdn bhd", "kg", "ug", "as", "a/s", "aps",
]

GENERIC_NAME_WORDS = {
    "the", "global", "group", "international", "american", "national", "united", "first",
    "digital", "solutions", "services", "systems", "consulting", "capital", "partners",
    "health", "healthcare", "medical", "tech", "technologies", "technology", "software",
    "data", "media", "marketing", "financial", "management", "advisors", "advisory",
    "holdings", "industries", "enterprises", "company", "labs", "studio", "agency",
    "network", "energy", "real", "estate", "law", "legal", "north", "south", "east", "west",
    "new", "smart", "pro", "best", "premier", "general", "central", "pacific", "atlantic",
    "city", "county", "state", "home", "care", "bank", "insurance", "logistics", "design",
}

PARKED_MARKERS = [
    "domain is for sale", "this domain may be for sale", "buy this domain",
    "domain for sale", "is for sale!", "make an offer on this domain", "parked free",
    "domain parking", "parkingcrew", "sedoparking", "sedo.com", "hugedomains",
    "afternic", "dan.com", "bodis.com", "this domain has been registered",
    "the domain name is available", "undeveloped.com", "godaddy.com/forsale",
    "domain has expired", "this domain has expired", "renew this domain",
    "website coming soon", "future home of", "account suspended", "this account has been suspended",
]
PARKING_HOSTS = {"sedo.com", "dan.com", "hugedomains.com", "afternic.com", "bodis.com",
                 "parkingcrew.net", "undeveloped.com", "godaddy.com", "domainmarket.com",
                 "buydomains.com", "squadhelp.com", "atom.com", "brandbucket.com"}

# Standing rules: decisions the script makes on its own instead of asking.
RULES = {
    # A --parent-map group where one row is the parent: keep the parent, drop the rest.
    "keep_parent_drop_subsidiary": True,
    # Site times out / errors / returns 401-403-429 but DNS and mail server are fine: keep (info only).
    "keep_bot_blocked": True,
    # Domain redirects to or shows gambling / spam content: remove.
    "drop_hijacked_domains": True,
    # jobs.acme.com / careers.acme.com -> acme.com; careers pages and tracking links in website -> homepage.
    "fix_careers_domains": True,
}

CAREERS_SUBDOMAINS = {"jobs", "careers", "career", "apply", "join", "recruiting", "recruitment",
                      "talent", "hiring", "vacancies", "work", "workwithus"}
CAREERS_PATH_RE = re.compile(r"/(careers?|jobs|vacancies|join-us|work-with-us|recruitment)(/|$)", re.I)
CAREERS_TITLE_RE = re.compile(r"\b(careers (at|with)|jobs at|vacancies|join (our|the) team|work (with|for) us|we'?re hiring)\b"
                              r"|^careers\b|\bcareers$", re.I)
TRACKING_PARAM_RE = re.compile(r"^(utm_|mc_|hsa_|pk_)|^(gclid|fbclid|msclkid|scid|ref|trk|igshid|li_fat_id)$", re.I)
SPAM_MARKERS = ["slot gacor", "slot online", "situs resmi", "situs slot", "judi online", "togel", "bandar slot",
                "casino online", "poker online", "sbobet", "maxwin", "scatter hitam", "slot88", "viagra", "cialis"]
SPAM_RES = [re.compile(r"\b" + re.escape(k) + r"\b", re.I) for k in SPAM_MARKERS]
# Bot-protection pages a site may bounce us to; not a real redirect.
BOT_CHALLENGE_HOSTS = {"perfdrive.com", "captcha-delivery.com", "incapsula.com", "imperva.com", "hcaptcha.com"}

TWO_LEVEL_TLDS = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk", "plc.uk", "com.au", "net.au",
    "org.au", "co.nz", "org.nz", "co.in", "net.in", "org.in", "com.pk", "net.pk", "org.pk",
    "co.za", "com.br", "com.mx", "co.jp", "ne.jp", "com.sg", "com.my", "com.cn", "com.hk",
    "com.tr", "co.il", "com.ar", "com.co", "co.kr", "com.ph", "com.vn", "com.eg", "com.sa",
    "com.ng", "co.id", "com.tw", "com.pe", "com.uy", "com.ec", "co.th", "com.bd", "com.lk",
    "co.ke", "com.gh", "ae.org", "com.qa", "com.kw", "com.om", "com.bh", "co.at", "com.pl",
    # Africa (added: these were read as the domain itself, causing false duplicate/blocklist hits)
    "or.ke", "ac.ke", "go.ke", "ne.ke", "co.tz", "or.tz", "go.tz", "ac.tz", "co.ug", "or.ug", "go.ug",
    "ac.ug", "co.rw", "org.rw", "gov.rw", "co.zm", "org.zm", "gov.zm", "co.zw", "org.zw", "gov.zw",
    "ac.zw", "com.na", "org.na", "gov.na", "co.bw", "org.bw", "co.mw", "com.mw", "org.mw", "co.ls",
    "org.ls", "co.sz", "org.sz", "co.mu", "com.mu", "org.mu", "org.za", "net.za", "gov.za", "ac.za",
    "web.za", "com.ng", "co.mz", "co.ao", "com.et", "co.ss",
}

FIELD_ALIASES = {
    "first_name": ["first name", "firstname", "first", "fname", "given name", "contact first name", "person first name"],
    "last_name": ["last name", "lastname", "last", "lname", "surname", "family name", "contact last name", "person last name"],
    "full_name": ["full name", "fullname", "name", "contact name", "person name", "contact", "lead name"],
    "email": ["email", "email address", "work email", "e-mail", "business email", "verified email", "contact email", "person email", "emails"],
    "email_status": ["email status", "email verification", "verification status", "email validation", "validation status",
                     "email result", "verifier status", "zerobounce status", "mv result", "debounce result", "email verification status"],
    "title": ["title", "job title", "position", "role", "designation", "jobtitle", "person title"],
    "linkedin": ["linkedin", "linkedin url", "linkedin profile", "person linkedin", "person linkedin url", "li url",
                 "linkedin profile url", "profile url", "contact linkedin"],
    "company": ["company", "company name", "organization", "organisation", "account name", "account", "employer",
                "business name", "org name", "company name for emails"],
    "domain": ["domain", "company domain", "website", "company website", "url", "web", "site", "website url",
               "company url", "company domain name"],
    "website": ["website", "company website", "website url", "url", "web", "site", "homepage", "company url"],
    "company_linkedin": ["company linkedin", "company linkedin url", "linkedin company url", "company li", "organization linkedin url"],
    "personalization": ["personalization", "personalisation", "icebreaker", "ice breaker", "first line", "opener",
                        "opening line", "personalized line", "custom line", "intro line", "personalized first line", "p1"],
}

FALLBACK_RULES = [
    ("company_linkedin", lambda h: "linkedin" in h and ("company" in h or "organi" in h)),
    ("linkedin", lambda h: "linkedin" in h and "company" not in h),
    ("email_status", lambda h: "email" in h and any(k in h for k in ("status", "verif", "valid", "result", "deliver"))),
    ("email", lambda h: "email" in h and not any(k in h for k in (
        "status", "verif", "valid", "result", "deliver", "domain", "opt", "sent", "open", "click", "provider", "count"))),
    ("domain", lambda h: ("domain" in h or "website" in h) and "email" not in h),
    ("website", lambda h: "website" in h and "email" not in h),
    ("first_name", lambda h: "first" in h and "name" in h),
    ("last_name", lambda h: "last" in h and "name" in h),
    ("title", lambda h: "title" in h and "company" not in h),
    ("company", lambda h: "company" in h and "name" in h),
    ("personalization", lambda h: any(k in h for k in ("personaliz", "personalis", "icebreaker", "firstline", "opener"))),
]

# code: (severity, label shown in Summary)
FLAG_INFO = {
    # names
    "NAME_MISSING": ("review", "Missing first or last name"),
    "NAME_PREFIX": ("auto-fix", "Name had a title/prefix (Dr, Mr, ...)"),
    "NAME_CREDENTIAL": ("auto-fix", "Name had credentials/certifications (CPA, MBA, ...)"),
    "NAME_NICKNAME": ("auto-fix", "Name had a nickname or bracketed text"),
    "NAME_SPECIAL_CHARS": ("auto-fix", "Name had emojis or special characters"),
    "NAME_CASING": ("auto-fix", "Name casing fixed (ALL CAPS / lowercase)"),
    "NAME_INCOMPLETE": ("review", "Incomplete name (initial only / too short)"),
    "NAME_DIGITS": ("review", "Name contains numbers"),
    "NAME_MULTIWORD": ("review", "First name looks like a full name"),
    "NAME_SAME": ("review", "First and last name are identical"),
    "NAME_SWAPPED": ("review", "First and last name look swapped"),
    "NAME_REVERSED": ("review", "Full name looks like 'Last, First'"),
    "NAME_EMAIL_MISMATCH": ("review", "Email doesn't match the person's name"),
    # email
    "EMAIL_MISSING": ("review", "Missing email"),
    "EMAIL_INVALID": ("remove", "Invalid email syntax"),
    "EMAIL_ROLE": ("review", "Role-based email (info@, sales@, ...)"),
    "EMAIL_FREE": ("review", "Free email provider on a B2B list"),
    "EMAIL_DOMAIN_MISMATCH": ("review", "Email domain differs from company domain"),
    "EMAIL_STATUS_INVALID": ("remove", "Verifier says invalid"),
    "EMAIL_STATUS_RISKY": ("review", "Verifier says catch-all / risky / unknown"),
    "EMAIL_NO_MX": ("remove", "Email domain has no mail server (MX)"),
    # linkedin
    "LI_MALFORMED": ("review", "Malformed LinkedIn URL"),
    "LI_COMPANY_URL": ("review", "Company LinkedIn URL in person column"),
    "LI_SALES_NAV": ("review", "Sales Navigator URL instead of public profile"),
    # title
    "TITLE_MISSING": ("review", "Missing job title"),
    "TITLE_EXCLUDED": ("review", "Title suggests not a decision maker"),
    "TITLE_JUNK": ("review", "Junk job title"),
    # account
    "OVER_CAP": ("review", "Too many contacts at one company"),
    # company / domain
    "COMPANY_MISSING": ("review", "Missing company name"),
    "COMPANY_CLEANED": ("auto-fix", "Company name cleaned (legal suffix / tagline)"),
    "COMPANY_NAME_INCONSISTENT": ("review", "Same domain listed under different company names"),
    "DOMAIN_MISSING": ("review", "Missing company domain"),
    "DOMAIN_INVALID": ("remove", "Invalid domain format"),
    "DOMAIN_FREE": ("remove", "Company domain is a free email provider"),
    "DOMAIN_NORMALIZED": ("auto-fix", "Domain cleaned (http, www, path removed)"),
    "DOMAIN_DEAD": ("remove", "Domain does not resolve (inactive)"),
    "DOMAIN_NO_RESPONSE": ("review", "Website not responding"),
    "DOMAIN_SERVER_ERROR": ("review", "Website returns a server error"),
    "DOMAIN_PARKED": ("remove", "Domain is parked / for sale / expired"),
    "DOMAIN_REDIRECT": ("review", "Domain redirects to a different company domain"),
    "DOMAIN_HIJACKED": ("remove", "Domain shows or redirects to spam / gambling (hijacked or expired)"),
    "DOMAIN_BOT_BLOCKED": ("info", "Site blocks automated checks (DNS and mail server OK)"),
    "DOMAIN_CAREERS": ("auto-fix", "Careers / jobs subdomain replaced with main domain"),
    "DOMAIN_CAREERS_SITE": ("review", "Domain looks like a careers site, not the main site"),
    "WEBSITE_CLEANED": ("auto-fix", "Website cleaned (careers page / tracking removed)"),
    # duplicates and groups
    "DUPLICATE": ("remove", "Duplicate"),
    "POSSIBLE_DUPLICATE": ("review", "Possible duplicate"),
    "DUP_OTHER_LIST": ("review", "Also in another list in this run"),
    "SAME_GROUP": ("review", "Same group / parent company as another row"),
    "SUBSIDIARY": ("remove", "Subsidiary of a parent kept in the list"),
    "PARENT_KEPT": ("info", "Parent company kept; subsidiaries dropped"),
    # decisions file
    "DECISION_DROP": ("remove", "Dropped by decision"),
    "DECISION_KEEP": ("info", "Kept by decision"),
    "DECISION_EDIT": ("auto-fix", "Updated by decision"),
    # block list
    "BLOCKLIST": ("remove", "Found in block / inactive list"),
    "BLOCKLIST_NAME_ONLY": ("review", "Company name matches block list (domain differs)"),
    # structure
    "WHITESPACE": ("auto-fix", "Extra spaces trimmed"),
    "ENCODING": ("auto-fix", "Broken characters fixed (encoding)"),
    "ENCODING_UNFIXED": ("review", "Broken characters (couldn't auto-fix)"),
    # personalization
    "P_EMPTY": ("review", "Personalization line is empty"),
    "P_PLACEHOLDER": ("review", "Personalization has leftover placeholders"),
    "P_AI_ARTIFACT": ("review", "Personalization has AI artifacts"),
    "P_WRONG_COMPANY": ("review", "Personalization mentions a different company"),
    "P_TOO_LONG": ("review", "Personalization line is very long"),
}
SEV_RANK = {"": 0, "info": 0, "auto-fix": 1, "review": 2, "remove": 3}


# =====================================================================
# Helpers
# =====================================================================
def nh(h):
    return re.sub(r"[^a-z0-9]", "", str(h).lower())


def s(v):
    if v is None:
        return ""
    if isinstance(v, float) and v != v:
        return ""
    return str(v)


def collapse(v):
    return re.sub(r"\s+", " ", s(v)).strip()


def norm_text(v):
    v = unicodedata.normalize("NFKD", s(v)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9 ]", " ", v.lower()).split()


def norm_domain(v):
    d = s(v).strip().lower()
    if not d:
        return ""
    if "@" in d and not d.startswith("http"):
        d = d.split("@")[-1]
    d = re.sub(r"^[a-z][a-z0-9+.-]*://", "", d)
    d = re.split(r"[/?#\s]", d)[0].split(":")[0].strip(".")
    if d.startswith("www."):
        d = d[4:]
    return d


DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,63}|xn--[a-z0-9-]+)$")


def root_domain(d):
    if not d:
        return ""
    parts = d.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in TWO_LEVEL_TLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def brand_label(root):
    return root.split(".")[0] if root else ""


EMAIL_RE = re.compile(r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$", re.I)


def li_slug(url):
    m = re.search(r"linkedin\.com/in/([^/?#\s]+)", s(url).lower())
    return m.group(1).rstrip("/") if m else ""


def li_company_slug(url):
    m = re.search(r"linkedin\.com/(company|school|showcase)/([^/?#\s]+)", s(url).lower())
    return m.group(2).rstrip("/") if m else ""


MOJIBAKE_RE = re.compile(r"(Ã.|Â|â€|ï¿½|�)")


def fix_mojibake(v):
    for enc in ("cp1252", "latin-1"):
        try:
            f = v.encode(enc).decode("utf-8")
            if f != v and not MOJIBAKE_RE.search(f):
                return f
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return None


def smart_case(name):
    def cap(w):
        if not w:
            return w
        lw = w.lower()
        if lw.startswith("mc") and len(lw) > 2:
            return "Mc" + lw[2].upper() + lw[3:]
        return lw[0].upper() + lw[1:]
    return "".join(cap(p) for p in re.split(r"([\s\-'’])", name))


def strip_legal_suffix(name):
    n = name.strip()
    changed = True
    while changed:
        changed = False
        for suf in sorted(LEGAL_SUFFIXES, key=len, reverse=True):
            pat = re.compile(r"[,\s]+" + re.escape(suf).replace(r"\ ", r"\s+") + r"\.?$", re.I)
            new = pat.sub("", n).strip()
            if new != n and new:
                if re.search(r"(&|\band)$", new, re.I):  # "Johnson & Co." keeps its Co.
                    continue
                n = new
                changed = True
                break
    return n.rstrip(" ,")


def clean_company(raw):
    c = collapse(raw)
    orig = c
    # taglines after a separator: "Acme | Cloud Payroll", "Acme - We build X"
    c = re.split(r"\s+[|•·–—]\s+|\s+-\s+|:\s+", c)[0].strip() or c
    c = strip_legal_suffix(c)
    if c.isupper() and len(c) > 5 and " " in c:
        c = " ".join(w if len(w) <= 3 else w.capitalize() for w in c.split())
    return c, c != orig


def company_key(name):
    toks = norm_text(strip_legal_suffix(collapse(name)))
    return " ".join(toks)


def careers_root(d):
    """jobs.acme.com -> acme.com; returns '' when d isn't a careers subdomain."""
    root = root_domain(d)
    if d and d != root and d.split(".")[0] in CAREERS_SUBDOMAINS:
        return root
    return ""


def clean_website(url, domain=""):
    """Drop careers paths and tracking parameters; point at `domain` if the host no longer matches it."""
    u = collapse(url)
    if not u:
        return u
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    p = urlsplit(u if re.match(r"^[a-z][a-z0-9+.-]*://", u, re.I) else "http://" + u)
    host = (p.hostname or "").lower()
    if domain and root_domain(host.removeprefix("www.")) != root_domain(domain):
        return f"https://www.{domain}"
    if careers_root(host.removeprefix("www.")):
        return f"https://www.{careers_root(host.removeprefix('www.'))}"
    path = "" if CAREERS_PATH_RE.search(p.path or "") else p.path
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAM_RE.search(k)])
    out = urlunsplit((p.scheme, p.netloc, path, query, ""))
    return out if out.rstrip("/") != u.rstrip("/") else u


def truthy(v):
    return collapse(v).lower() in ("y", "yes", "true", "1", "x", "keep")


DECISION_COLS = ["list", "match", "action", "company", "domain", "website", "linkedin", "note",
                 "row", "current_company", "current_domain", "issue", "suggestion"]


def load_decisions(path):
    if not path or not os.path.exists(path):
        return []
    dfd = read_table(path)
    cols = {nh(c): c for c in dfd.columns}
    out = []
    for _, r in dfd.iterrows():
        d = {k: collapse(r[cols[nh(k)]]) if nh(k) in cols else "" for k in DECISION_COLS}
        d["action"] = d["action"].lower()
        out.append(d)
    return out


# ---------------------------------------------------------------------
# Name cleaning
# ---------------------------------------------------------------------
PREFIX_RE = re.compile(r"^(" + "|".join(NAME_PREFIXES) + r")\.?\s+", re.I)
EMOJI_OR_SPECIAL_RE = re.compile(r"[^\w\s\-'’.]", re.UNICODE)


def is_cred_token(tok_raw):
    t = tok_raw.strip(".,()").replace(".", "").replace("-", "").lower()
    if t in GENERATIONAL:
        return True
    if t in CREDENTIALS:
        letters = re.sub(r"[^A-Za-z]", "", tok_raw)
        return letters.isupper() or "." in tok_raw
    return False


def clean_name(raw, field):
    """Returns (clean, [(code, msg)])."""
    flags = []
    v = collapse(raw)
    if not v:
        return "", [("NAME_MISSING", f"Missing {field.replace('_', ' ')}")]

    new = PREFIX_RE.sub("", v)
    if new != v and new:
        flags.append(("NAME_PREFIX", f"Removed prefix from '{v}'"))
        v = new

    new = re.sub(r"\s*[\(\"“\[][^\)\"”\]]*[\)\"”\]]\s*", " ", v).strip()
    if new != v and new:
        flags.append(("NAME_NICKNAME", f"Removed bracketed text from '{v}'"))
        v = new

    if "," in v:
        head, tail = v.split(",", 1)
        tail_toks = tail.replace(",", " ").split()
        if field == "full_name" and tail_toks and not all(is_cred_token(t) or t.strip(".").lower() in CREDENTIALS for t in tail_toks):
            flags.append(("NAME_REVERSED", f"'{v}' looks like Last, First"))
        elif head.strip():
            flags.append(("NAME_CREDENTIAL", f"Removed '{tail.strip()}' from '{v}'"))
            v = head.strip()

    toks = v.split()
    removed = []
    while len(toks) > 1 and is_cred_token(toks[-1]):
        removed.insert(0, toks.pop())
    if removed:
        flags.append(("NAME_CREDENTIAL", f"Removed '{' '.join(removed)}'"))
        v = " ".join(toks)

    if EMOJI_OR_SPECIAL_RE.search(v):
        new = collapse(EMOJI_OR_SPECIAL_RE.sub(" ", v))
        if new:
            flags.append(("NAME_SPECIAL_CHARS", f"Removed special characters from '{v}'"))
            v = new

    if re.search(r"\d", v):
        flags.append(("NAME_DIGITS", f"'{v}' contains numbers"))

    letters = re.sub(r"[^A-Za-zÀ-ÿ]", "", v)
    if len(letters) <= 1:
        flags.append(("NAME_INCOMPLETE", f"'{v}' is only an initial"))
    else:
        alpha = re.sub(r"[^A-Za-z]", "", v)
        if alpha and (alpha.isupper() and len(alpha) > 1 or alpha.islower()):
            new = smart_case(v)
            if new != v:
                flags.append(("NAME_CASING", f"'{v}' -> '{new}'"))
                v = new

    if field == "first_name" and len(v.split()) >= 3:
        flags.append(("NAME_MULTIWORD", f"First name '{v}' looks like a full name"))
    return v, flags


# =====================================================================
# Column detection and file loading
# =====================================================================
def detect_columns(columns, overrides=None):
    mapping = {}
    used = set()
    normed = {c: nh(c) for c in columns}
    for field, aliases in FIELD_ALIASES.items():
        al = {nh(a) for a in aliases}
        # a column literally called "domain" beats "website" for the domain field
        order = sorted(columns, key=lambda c: "domain" not in normed[c]) if field == "domain" else columns
        for c in order:
            if c not in used and normed[c] in al:
                mapping[field] = c
                used.add(c)
                break
    for field, rule in FALLBACK_RULES:
        if field in mapping:
            continue
        for c in columns:
            if c not in used and rule(normed[c]):
                mapping[field] = c
                used.add(c)
                break
    for k, v in (overrides or {}).items():
        if v == "":
            mapping.pop(k, None)  # --map field= unmaps a field
            continue
        if v not in columns:
            sys.exit(f"--map: column '{v}' not found. Columns: {list(columns)}")
        mapping[k] = v
    return mapping


def read_table(path, sheet=None):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".xlsx", ".xlsm", ".xls"):
        return pd.read_excel(path, sheet_name=sheet or 0, dtype=str, keep_default_na=False)
    if ext == ".txt":
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            vals = [line.strip() for line in f if line.strip()]
        return pd.DataFrame({"value": vals})
    import csv as _csv
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            with open(path, encoding=enc) as f:
                sample = f.read(20000)
            if ext == ".tsv":
                sep = "\t"
            else:
                try:
                    sep = _csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
                except _csv.Error:
                    sep = ","
            return pd.read_csv(path, dtype=str, keep_default_na=False, sep=sep, encoding=enc)
        except UnicodeDecodeError:
            continue
    sys.exit(f"Could not read {path}")


# =====================================================================
# Block list
# =====================================================================
def load_blocklists(paths):
    bl = {"emails": {}, "domains": {}, "linkedin": {}, "companies": {}, "people": {}}
    for p in paths or []:
        src = os.path.basename(p)
        df = read_table(p)
        m = detect_columns(list(df.columns))
        single = len(df.columns) == 1 and not m
        if not m and len(df.columns) >= 1:
            # Headerless or unknown header: classify each value by its shape
            single = True
        cols = list(df.columns) if single else []
        if single and len(df.columns) == 1:
            # header itself may be a value
            hdr = str(df.columns[0])
            df = pd.concat([pd.DataFrame({df.columns[0]: [hdr]}), df], ignore_index=True)
        for _, r in df.iterrows():
            if single:
                for c in cols:
                    v = collapse(r[c])
                    if not v:
                        continue
                    if "linkedin.com/in/" in v.lower():
                        bl["linkedin"][li_slug(v)] = src
                    elif "@" in v:
                        bl["emails"][v.lower()] = src
                    elif DOMAIN_RE.match(norm_domain(v) or "-"):
                        bl["domains"][root_domain(norm_domain(v))] = src
                    else:
                        k = company_key(v)
                        if k:
                            bl["companies"][k] = src
                continue
            em = collapse(r.get(m.get("email", ""), "")).lower() if "email" in m else ""
            if em:
                bl["emails"][em] = src
            dom = norm_domain(r[m["domain"]]) if "domain" in m else ""
            if not dom and em and em.split("@")[-1] not in FREE_EMAIL_DOMAINS:
                dom = em.split("@")[-1]
            if dom:
                if "email" not in m and "linkedin" not in m and "first_name" not in m and "full_name" not in m:
                    bl["domains"][root_domain(dom)] = src  # company-level block list
            if "linkedin" in m and li_slug(r[m["linkedin"]]):
                bl["linkedin"][li_slug(r[m["linkedin"]])] = src
            if "company" in m:
                k = company_key(r[m["company"]])
                if k and "email" not in m and "linkedin" not in m:
                    bl["companies"][k] = src
            fn = collapse(r[m["first_name"]]).lower() if "first_name" in m else ""
            ln = collapse(r[m["last_name"]]).lower() if "last_name" in m else ""
            if "full_name" in m and not fn:
                parts = collapse(r[m["full_name"]]).lower().split()
                fn, ln = (parts[0], parts[-1]) if len(parts) >= 2 else ("", "")
            if fn and ln and dom:
                bl["people"][(fn, ln, root_domain(dom))] = src
    return bl


# =====================================================================
# Live domain checks
# =====================================================================
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE  # liveness check only; we never send data


def resolves(host):
    try:
        socket.getaddrinfo(host, None)
        return True
    except (socket.gaierror, UnicodeError, OSError):
        return False


def has_mx(domain):
    if not HAS_DNSPY:
        return None
    try:
        ans = dns.resolver.resolve(domain, "MX", lifetime=6)
        return len(ans) > 0
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
        return False
    except Exception:
        return None


CACHE_VERSION = 2


def fetch(d, timeout):
    for url in (f"https://{d}", f"http://{d}", f"https://www.{d}"):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*",
                                                   "Accept-Language": "en-GB,en;q=0.9"})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return r.status, r.geturl(), r.read(80000).decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            try:
                body = e.read(40000).decode("utf-8", "ignore")
            except Exception:
                body = ""
            return e.code, e.geturl() or url, body
        except Exception:
            continue
    return None, "", ""


def check_domain(d):
    res = {"domain": d, "status": "ok", "final": "", "code": None, "title": "",
           "checked": int(time.time()), "v": CACHE_VERSION}
    if not (resolves(d) or resolves("www." + d)):
        time.sleep(1.5)  # retry once to avoid false "dead" from a DNS hiccup
        if not (resolves(d) or resolves("www." + d)):
            res["status"] = "no_dns"
            return res
    if HAS_DNSPY:
        res["mx"] = has_mx(d)
    code, final, raw = fetch(d, 10)
    if code is None:
        code, final, raw = fetch(d, 25)  # slow sites get one longer try
    res["code"] = code
    blocked_ok = RULES["keep_bot_blocked"] and res.get("mx") is True
    if code is None:
        res["status"] = "blocked" if blocked_ok else "no_response"
        return res
    body = raw.lower()
    t = re.search(r"<title[^>]*>([^<]{0,200})", raw, re.I)
    res["title"] = collapse(t.group(1)) if t else ""
    # meta refresh / JS redirects
    m = re.search(r"http-equiv=[\"']?refresh[\"']?[^>]*url=([^\"'>\s;]+)", body) or \
        re.search(r"(?:window|document|top)\.location(?:\.href)?\s*=\s*[\"']([^\"']+)[\"']", body)
    if m and m.group(1).startswith("http"):
        final = m.group(1)
    final_root = root_domain(norm_domain(final)) if final else ""
    res["final"] = final_root
    challenge = final_root in BOT_CHALLENGE_HOSTS
    moved = bool(final_root and final_root != root_domain(d)) and not challenge
    title_hits = sum(1 for k in SPAM_RES if k.search(res["title"]))
    body_hits = sum(1 for k in SPAM_RES if k.search(body))
    if RULES["drop_hijacked_domains"] and (title_hits >= 1 or (moved and body_hits >= 2)):
        res["status"] = "hijacked"
    elif final_root in PARKING_HOSTS or any(p in body for p in PARKED_MARKERS):
        res["status"] = "parked"
    elif moved:
        res["status"] = "redirect"
    elif challenge or code >= 500 or code in (401, 403, 429):
        res["status"] = "blocked" if blocked_ok else ("server_error" if code >= 500 else "ok")
    elif CAREERS_TITLE_RE.search(res["title"]):
        res["status"] = "careers"
    return res


def run_domain_checks(domains, cache_path):
    cache = {}
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path) as f:
                cache = json.load(f)
        except Exception:
            cache = {}
    week = 7 * 24 * 3600
    # Only positive results are reused; dead / no-response domains are re-checked every run
    todo = [d for d in domains if d not in cache or time.time() - cache[d].get("checked", 0) > week
            or cache[d].get("v") != CACHE_VERSION or cache[d].get("status") in ("no_dns", "no_response")]
    if todo:
        print(f"Checking {len(todo)} domains ({len(domains) - len(todo)} cached)...", file=sys.stderr)
    done = 0
    with ThreadPoolExecutor(max_workers=32) as ex:
        futs = {ex.submit(check_domain, d): d for d in todo}
        for fut in as_completed(futs):
            d = futs[fut]
            try:
                cache[d] = fut.result()
            except Exception as e:
                cache[d] = {"domain": d, "status": "no_response", "error": str(e), "checked": int(time.time())}
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{len(todo)}", file=sys.stderr)
    if cache_path:
        with open(cache_path, "w") as f:
            json.dump(cache, f)
    return cache


# =====================================================================
# Union-find for groups
# =====================================================================
class UF:
    def __init__(self):
        self.p = {}
        self.reasons = defaultdict(list)

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b, reason):
        ra, rb = self.find(a), self.find(b)
        self.reasons[(a, b)].append(reason)
        if ra != rb:
            self.p[rb] = ra


# =====================================================================
# Main QA
# =====================================================================
def main():
    ap = argparse.ArgumentParser(description="Lead list QA")
    ap.add_argument("input", nargs="+")
    ap.add_argument("--blocklist", nargs="*", default=[])
    ap.add_argument("--out")
    ap.add_argument("--sheet")
    ap.add_argument("--map", nargs="*", default=[])
    ap.add_argument("--type", choices=["contacts", "companies"])
    ap.add_argument("--no-domains", action="store_true")
    ap.add_argument("--domain-cache")
    ap.add_argument("--max-per-account", type=int, default=MAX_PER_ACCOUNT_DEFAULT)
    ap.add_argument("--parent-map")
    ap.add_argument("--decisions")
    ap.add_argument("--profile")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.out and len(a.input) > 1:
        sys.exit("--out works with one input file; drop it to write <input>_QA.xlsx for each list")
    prior = {}  # root domain -> (list name, row) from earlier inputs in this run
    results = [run_one(p, a, prior) for p in a.input]
    print(json.dumps(results[0] if len(results) == 1 else results, indent=2))


def run_one(path, a, prior):
    df = read_table(path, a.sheet)
    profile = {}
    if a.profile and os.path.exists(a.profile):
        with open(a.profile) as f:
            profile = json.load(f)
    overrides = {**profile.get("map", {}), **dict(x.split("=", 1) for x in a.map)}
    overrides = {k: v for k, v in overrides.items() if v == "" or v in df.columns}
    m = detect_columns(list(df.columns), overrides)
    forced = a.type or profile.get("type")
    li_vals = [s(v).lower() for v in df[m["linkedin"]] if s(v)] if "linkedin" in m else []
    li_people = bool(li_vals) and sum("linkedin.com/in/" in v for v in li_vals) > len(li_vals) / 2
    is_contacts = forced == "contacts" or (forced is None and (
        any(k in m for k in ("first_name", "last_name", "email", "title")) or li_people))
    if not is_contacts:
        # company list: a lone "Name" column is the company, a LinkedIn column is the company page
        if "company" not in m and "full_name" in m and "full_name" not in overrides:
            m["company"] = m["full_name"]
        if "linkedin" in m and "linkedin" not in overrides:
            m.setdefault("company_linkedin", m["linkedin"])
        for k in ("first_name", "last_name", "full_name", "email", "email_status", "title", "linkedin", "personalization"):
            if k not in overrides or overrides[k] == "":
                m.pop(k, None)
    list_type = "contacts" if is_contacts else "companies"

    if a.dry_run:
        return {"file": os.path.basename(path), "rows": len(df), "list_type": list_type, "detected_columns": m,
                "unmapped_columns": [c for c in df.columns if c not in m.values()]}

    n = len(df)
    flags = [[] for _ in range(n)]  # (code, severity, msg)
    lname = os.path.basename(path)
    base = os.path.splitext(os.path.abspath(path))[0]
    out = a.out or base + "_QA.xlsx"
    clean_csv = os.path.splitext(out)[0] + "_clean.csv"
    dec_path = a.decisions or os.path.splitext(out)[0].removesuffix("_QA") + "_decisions.csv"
    summary_md = os.path.splitext(out)[0] + "_summary.md"

    def flag(i, code, msg, sev=None):
        flags[i].append((code, sev or FLAG_INFO[code][0], msg))

    # ---- decisions: match on the ORIGINAL values so the same file works on every rerun ----
    orig_dom = [norm_domain(df.iat[i, df.columns.get_loc(m["domain"])]) if "domain" in m else "" for i in range(n)]
    orig_comp = [collapse(df.iat[i, df.columns.get_loc(m["company"])]) if "company" in m else "" for i in range(n)]
    dom_count = Counter(d for d in orig_dom if d)

    def matches(dec, i):
        mv = dec["match"]
        if not mv:
            return False
        rm = re.fullmatch(r"(?:row\s*:?\s*)?(\d+)", mv.strip(), re.I)
        if rm:
            return int(rm.group(1)) == i + 2
        nd = norm_domain(mv)
        if "." in nd and DOMAIN_RE.match(nd):
            return orig_dom[i] == nd
        return bool(company_key(mv)) and company_key(mv) == company_key(orig_comp[i])

    def match_key(i):
        return orig_dom[i] if orig_dom[i] and dom_count[orig_dom[i]] == 1 else f"row:{i + 2}"

    all_decs = load_decisions(dec_path)
    decs = [d for d in all_decs if d["action"] in ("keep", "drop", "edit") and (not d["list"] or d["list"] == lname)]
    dec_for_row = {}
    for i in range(n):
        for dec in decs:
            if matches(dec, i):
                dec_for_row[i] = dec  # last matching line wins
    src = df.copy()
    edit_notes = defaultdict(list)
    fieldmap = {"company": "company", "domain": "domain", "website": "website",
                "linkedin": "linkedin" if is_contacts else "company_linkedin"}
    for i, dec in dec_for_row.items():
        for key, field in fieldmap.items():
            v = dec.get(key, "")
            if not v:
                continue
            if field not in m:
                print(f"WARNING: decision for '{dec['match']}' sets {key} but the list has no {key} column", file=sys.stderr)
                continue
            j = src.columns.get_loc(m[field])
            if s(src.iat[i, j]) != v:
                edit_notes[i].append(f"{key} '{collapse(src.iat[i, j])}' -> '{v}'")
                src.iat[i, j] = v

    get = lambda i, f: collapse(src.iat[i, src.columns.get_loc(m[f])]) if f in m else ""

    # ---- structure: whitespace + encoding (applied to a working copy) ----
    work = src.copy()
    for i in range(n):
        ws_cols, enc_fixed, enc_bad = [], [], []
        for j, c in enumerate(src.columns):
            v = s(src.iat[i, j])
            if not v:
                continue
            if MOJIBAKE_RE.search(v):
                f = fix_mojibake(v)
                if f:
                    enc_fixed.append(c)
                    v = f
                else:
                    enc_bad.append(c)
            cv = collapse(v)
            if cv != v:
                ws_cols.append(c)
            work.iat[i, j] = cv
        if ws_cols:
            flag(i, "WHITESPACE", "Trimmed: " + ", ".join(ws_cols[:4]) + ("..." if len(ws_cols) > 4 else ""))
        if enc_fixed:
            flag(i, "ENCODING", "Fixed: " + ", ".join(enc_fixed))
        if enc_bad:
            flag(i, "ENCODING_UNFIXED", "Check: " + ", ".join(enc_bad))
    get = lambda i, f: s(work.iat[i, work.columns.get_loc(m[f])]) if f in m else ""

    # ---- per-row values ----
    first_c, last_c, comp_c, dom_c, acct = [""] * n, [""] * n, [""] * n, [""] * n, [""] * n
    emails, roots = [""] * n, [""] * n

    for i in range(n):
        # Names
        if is_contacts:
            if "first_name" in m or "last_name" in m:
                fn, ff = clean_name(get(i, "first_name"), "first_name")
                ln, lf = clean_name(get(i, "last_name"), "last_name")
                for code, msg in ff + lf:
                    flag(i, code, msg)
            elif "full_name" in m:
                full, fl = clean_name(get(i, "full_name"), "full_name")
                for code, msg in fl:
                    flag(i, code, msg)
                parts = full.split()
                fn, ln = (parts[0], " ".join(parts[1:])) if len(parts) > 1 else (full, "")
                if full and not ln:
                    flag(i, "NAME_INCOMPLETE", f"'{full}' has no last name")
            else:
                fn = ln = ""
            first_c[i], last_c[i] = fn, ln
            if fn and ln and fn.lower() == ln.lower():
                flag(i, "NAME_SAME", f"'{fn} {ln}'")

        # Email
        em = get(i, "email").lower()
        emails[i] = em
        email_dom = ""
        if is_contacts and "email" in m:
            if not em:
                flag(i, "EMAIL_MISSING", "No email")
            elif not EMAIL_RE.match(em):
                flag(i, "EMAIL_INVALID", f"'{em}'")
            else:
                local, email_dom = em.split("@", 1)
                lclean = re.sub(r"[^a-z]", "", local)
                if local in ROLE_PREFIXES or lclean in ROLE_PREFIXES:
                    flag(i, "EMAIL_ROLE", f"'{em}'")
                if email_dom in FREE_EMAIL_DOMAINS:
                    flag(i, "EMAIL_FREE", f"'{em}'")
                f, l = norm_text(first_c[i]), norm_text(last_c[i])
                f, l = (f[0] if f else ""), (l[-1] if l else "")
                if f and l and local not in ROLE_PREFIXES:
                    parts = re.split(r"[._-]", local)
                    if len(parts) == 2 and parts[0] == l and parts[1] == f and f != l:
                        flag(i, "NAME_SWAPPED", f"Email is {local}@ but name is {first_c[i]} {last_c[i]}")
                    elif not any(x and x in lclean for x in (f, l, f[:3] if len(f) >= 3 else "", l[:4] if len(l) >= 4 else "")) \
                            and not (lclean.startswith(f[0]) and l[:3] in lclean):
                        flag(i, "NAME_EMAIL_MISMATCH", f"{em} vs {first_c[i]} {last_c[i]}")
        if "email_status" in m:
            st = get(i, "email_status").lower()
            if re.search(r"invalid|undeliverable|bounce|bad|do not send|spamtrap|disposable", st):
                flag(i, "EMAIL_STATUS_INVALID", f"Status: {st}")
            elif re.search(r"catch|accept|risky|unknown|unverif|role|greylist", st):
                flag(i, "EMAIL_STATUS_RISKY", f"Status: {st}")

        # LinkedIn
        if "linkedin" in m:
            li = get(i, "linkedin").lower()
            if li:
                if re.search(r"linkedin\.com/(company|school|showcase)/", li):
                    flag(i, "LI_COMPANY_URL", li)
                elif re.search(r"linkedin\.com/(sales|talent|recruiter)/", li):
                    flag(i, "LI_SALES_NAV", li)
                elif not re.search(r"linkedin\.com/in/[^/?#\s]{2,}", li):
                    flag(i, "LI_MALFORMED", li)

        # Title
        if is_contacts and "title" in m:
            t = get(i, "title")
            if not t:
                flag(i, "TITLE_MISSING", "No title")
            elif not re.search(r"[A-Za-z]{2,}", t) or "@" in t or "http" in t.lower():
                flag(i, "TITLE_JUNK", f"'{t}'")
            else:
                for pat in TITLE_EXCLUDE:
                    if re.search(pat, t, re.I):
                        flag(i, "TITLE_EXCLUDED", f"'{t}'")
                        break

        # Company
        if "company" in m:
            raw = get(i, "company")
            if not raw:
                flag(i, "COMPANY_MISSING", "No company name")
            else:
                cc, changed = clean_company(raw)
                comp_c[i] = cc
                if changed:
                    flag(i, "COMPANY_CLEANED", f"'{raw}' -> '{cc}'")

        # Domain
        raw_dom = get(i, "domain")
        d = norm_domain(raw_dom)
        if "domain" in m:
            if not d:
                if email_dom and email_dom not in FREE_EMAIL_DOMAINS:
                    d = email_dom
                else:
                    flag(i, "DOMAIN_MISSING", "No domain")
            elif not DOMAIN_RE.match(d):
                flag(i, "DOMAIN_INVALID", f"'{raw_dom}'")
                d = ""
            else:
                if d != raw_dom.strip().lower():
                    flag(i, "DOMAIN_NORMALIZED", f"'{raw_dom}' -> '{d}'")
                if d in FREE_EMAIL_DOMAINS:
                    flag(i, "DOMAIN_FREE", f"'{d}'")
                    d = ""
                cr = careers_root(d) if RULES["fix_careers_domains"] else ""
                if cr:
                    flag(i, "DOMAIN_CAREERS", f"'{d}' -> '{cr}'")
                    d = cr
        elif email_dom and email_dom not in FREE_EMAIL_DOMAINS:
            d = email_dom
        dom_c[i] = d
        roots[i] = root_domain(d)
        if email_dom and roots[i] and email_dom not in FREE_EMAIL_DOMAINS and root_domain(email_dom) != roots[i]:
            flag(i, "EMAIL_DOMAIN_MISMATCH", f"{email_dom} vs {d}")
        acct[i] = roots[i] or company_key(comp_c[i] or get(i, "company"))

    # ---- website: careers pages, tracking links, follow a changed domain ----
    web_c = [""] * n
    if "website" in m:
        for i in range(n):
            w = get(i, "website")
            dom_moved = bool(dom_c[i]) and root_domain(dom_c[i]) != root_domain(orig_dom[i])
            nw = clean_website(w, dom_c[i] if dom_moved else "") if (RULES["fix_careers_domains"] or dom_moved) else w
            web_c[i] = nw
            if nw != w and w:
                flag(i, "WEBSITE_CLEANED", f"'{w[:80]}' -> '{nw}'")

    # ---- live domain checks ----
    domain_stats = {}
    dom_results = {}
    if not a.no_domains:
        out_dir = os.path.dirname(os.path.abspath(out))
        cache_path = a.domain_cache or os.path.join(out_dir, ".domain_cache.json")
        check_set = sorted({d for d in dom_c if d} | {e.split("@")[1] for e in emails
                                                       if "@" in e and EMAIL_RE.match(e) and e.split("@")[1] not in FREE_EMAIL_DOMAINS})
        canaries = ["google.com", "cloudflare.com", "microsoft.com"]
        if not any(resolves(c) for c in canaries):
            print("WARNING: this machine can't resolve well-known domains (no internet or DNS blocked). "
                  "Skipping live domain checks so nothing is wrongly marked dead.", file=sys.stderr)
            domain_stats = {"skipped": "no internet / DNS"}
            check_set = []
        dom_results = run_domain_checks(check_set, cache_path) if check_set else {}
        if check_set:
            domain_stats = dict(Counter(dom_results[d]["status"] for d in check_set if d in dom_results))
        for i in range(n):
            d = dom_c[i]
            r = dom_results.get(d)
            if r:
                stt = r["status"]
                if stt == "no_dns":
                    flag(i, "DOMAIN_DEAD", d)
                elif stt == "no_response":
                    flag(i, "DOMAIN_NO_RESPONSE", d)
                elif stt == "server_error":
                    flag(i, "DOMAIN_SERVER_ERROR", f"{d} (HTTP {r.get('code')})")
                elif stt == "parked":
                    flag(i, "DOMAIN_PARKED", d)
                elif stt == "redirect":
                    flag(i, "DOMAIN_REDIRECT", f"{d} -> {r['final']}")
                elif stt == "hijacked":
                    flag(i, "DOMAIN_HIJACKED", f"{d} -> {r.get('final') or d}: '{r.get('title', '')[:60]}'")
                elif stt == "blocked":
                    flag(i, "DOMAIN_BOT_BLOCKED", f"{d} ({'HTTP ' + str(r['code']) if r.get('code') else 'timeout'})")
                elif stt == "careers":
                    flag(i, "DOMAIN_CAREERS_SITE", f"{d}: '{r.get('title', '')[:60]}'")
            em = emails[i]
            if "@" in em and EMAIL_RE.match(em):
                er = dom_results.get(em.split("@")[1])
                if er and er.get("mx") is False:
                    flag(i, "EMAIL_NO_MX", em.split("@")[1])
                elif er and er["status"] == "no_dns" and em.split("@")[1] != d:
                    flag(i, "DOMAIN_DEAD", f"Email domain {em.split('@')[1]} doesn't resolve")

    # ---- duplicates ----
    def dup_pass(keyfn, label, code="DUPLICATE"):
        seen = {}
        for i in range(n):
            k = keyfn(i)
            if not k:
                continue
            if k in seen and any(f[0] == code for f in flags[i]):
                continue  # already flagged by an earlier duplicate rule
            if k in seen:
                flag(i, code, f"{label} as row {seen[k] + 2}")
            else:
                seen[k] = i

    if is_contacts:
        dup_pass(lambda i: emails[i] if "@" in emails[i] else "", "Same email")
        if "linkedin" in m:
            dup_pass(lambda i: li_slug(get(i, "linkedin")), "Same LinkedIn")
        dup_pass(lambda i: (first_c[i].lower(), last_c[i].lower(), acct[i])
                 if first_c[i] and last_c[i] and acct[i] else "", "Same name + company")
        # possible dupes: same account, same last name, same first initial, different first name
        bucket = defaultdict(list)
        for i in range(n):
            if first_c[i] and last_c[i] and acct[i]:
                bucket[(acct[i], last_c[i].lower(), first_c[i][0].lower())].append(i)
        for rows in bucket.values():
            names = {first_c[r].lower() for r in rows}
            if len(names) > 1:
                for r in rows[1:]:
                    if not any(f[0] == "DUPLICATE" for f in flags[r]):
                        flag(r, "POSSIBLE_DUPLICATE", f"{first_c[r]} {last_c[r]} vs {first_c[rows[0]]} {last_c[rows[0]]} (row {rows[0] + 2})")
        # inconsistent company names for one domain
        names_by_root = defaultdict(set)
        for i in range(n):
            if roots[i] and comp_c[i]:
                names_by_root[roots[i]].add(company_key(comp_c[i]))
        for i in range(n):
            if roots[i] and len(names_by_root[roots[i]]) > 1:
                others = sorted(names_by_root[roots[i]] - {company_key(comp_c[i])})
                flag(i, "COMPANY_NAME_INCONSISTENT", f"{roots[i]} also listed as: {', '.join(others)[:120]}")
    else:
        dup_pass(lambda i: roots[i], "Same domain")
        if "company_linkedin" in m:
            dup_pass(lambda i: li_company_slug(get(i, "company_linkedin")), "Same company LinkedIn")
        seen = {}
        for i in range(n):
            k = company_key(comp_c[i])
            if not k:
                continue
            if k in seen and roots[seen[k]] != roots[i]:
                if not any(f[0] == "DUPLICATE" for f in flags[i]):
                    flag(i, "POSSIBLE_DUPLICATE", f"Same company name as row {seen[k] + 2} but different domain")
            else:
                seen.setdefault(k, i)

    # ---- rows already in an earlier list of this run ----
    if not is_contacts:
        for i in range(n):
            if roots[i] in prior and not any(f[0] == "DUPLICATE" for f in flags[i]):
                flag(i, "DUP_OTHER_LIST", f"{roots[i]} is in {prior[roots[i]][0]} (row {prior[roots[i]][1]})")

    # ---- groups / parent companies (account level) ----
    acc_rows = defaultdict(list)
    for i in range(n):
        if acct[i]:
            acc_rows[acct[i]].append(i)
    acc_name = {k: (comp_c[v[0]] or get(v[0], "company") or k) for k, v in acc_rows.items()}
    acc_root = {k: roots[v[0]] for k, v in acc_rows.items()}
    # keys a parent map may use for an account: current domain, domain before any fix, company name
    acc_keys = {k: {acc_root[k], root_domain(orig_dom[v[0]]), company_key(acc_name[k]),
                    company_key(orig_comp[v[0]])} - {""} for k, v in acc_rows.items()}
    uf = UF()
    by_brand, by_redirect, by_cli, by_stem, by_parent = (defaultdict(list) for _ in range(5))
    parent_of = {}
    keep_set = set()
    if a.parent_map:
        pm = read_table(a.parent_map)
        pmc = {nh(c): c for c in pm.columns}
        pcol = pmc.get("parent") or pmc.get("parentcompany") or pmc.get("group")
        dcol = pmc.get("domain") or pmc.get("website")
        ccol = pmc.get("company") or pmc.get("companyname")
        kcol = pmc.get("keep") or pmc.get("isparent")
        for _, r in pm.iterrows():
            par = collapse(r[pcol]) if pcol else ""
            if not par:
                continue
            keys = []
            if dcol and norm_domain(r[dcol]):
                keys.append(root_domain(norm_domain(r[dcol])))
            if ccol and company_key(r[ccol]):
                keys.append(company_key(r[ccol]))
            for k in keys:
                parent_of[k] = par
                if kcol and truthy(r[kcol]):
                    keep_set.add(k)

    def is_parent(k, par):
        pk = company_key(par)
        name_toks = company_key(acc_name[k]).split()
        pd_ = norm_domain(par)
        return (pk.replace(" ", "") in (company_key(acc_name[k]).replace(" ", ""), brand_label(acc_root[k]))
                or ("." in pd_ and acc_root[k] == root_domain(pd_))
                or (len(pk.split()) == 1 and name_toks[:1] == [pk]))
    for k in acc_rows:
        root = acc_root[k]
        if root and len(brand_label(root)) >= 4:
            by_brand[brand_label(root)].append(k)
        if root and dom_results.get(root, {}).get("status") == "redirect":
            by_redirect[dom_results[root]["final"]].append(k)
        if root:
            by_redirect[root].append(k)
        if "company_linkedin" in m:
            sl = li_company_slug(get(acc_rows[k][0], "company_linkedin"))
            if sl:
                by_cli[sl].append(k)
        toks = [t for t in company_key(acc_name[k]).split() if t not in GENERIC_NAME_WORDS]
        if toks and len(toks[0]) >= 5:
            by_stem[toks[0]].append(k)
        par = next((parent_of[x] for x in acc_keys[k] if x in parent_of), None)
        if par:
            by_parent[par].append(k)
    for label, idx in (("same brand, different domain ending", by_brand), ("redirects to the same site", by_redirect),
                       ("same company LinkedIn", by_cli), ("shared name stem", by_stem), ("parent", by_parent)):
        for key, ks in idx.items():
            ks = sorted(set(ks))
            for other in ks[1:]:
                reason = f"Parent: {key}" if label == "parent" else label
                uf.union(ks[0], other, reason)
    clusters = defaultdict(list)
    for k in acc_rows:
        clusters[uf.find(k)].append(k)
    group_id = {}
    group_rows = []
    gnum = 0
    for root_k, ks in clusters.items():
        if len(ks) < 2:
            continue
        gnum += 1
        gid = f"G{gnum}"
        reasons = sorted({r for (x, y), rs in uf.reasons.items() if uf.find(x) == root_k for r in rs})
        for k in ks:
            group_id[k] = gid
        # standing rule: a confirmed parent group with the parent in the list keeps the parent only
        pars = {next((parent_of[x] for x in acc_keys[k] if x in parent_of), None) for k in ks}
        keepers = []
        if RULES["keep_parent_drop_subsidiary"] and len(pars) == 1 and None not in pars:
            par = next(iter(pars))
            keepers = [k for k in ks if acc_keys[k] & keep_set] \
                or [k for k in ks if is_parent(k, par)]
        if keepers:
            kept = ", ".join(acc_name[k] for k in keepers)
            dropped = ", ".join(acc_name[k] for k in ks if k not in keepers)
            for k in ks:
                for i in acc_rows[k]:
                    if k in keepers:
                        flag(i, "PARENT_KEPT", f"{gid} {par}: dropped {dropped[:120]}")
                    else:
                        flag(i, "SUBSIDIARY", f"{gid}: part of {par}; kept {kept[:100]}")
            outcome = f"Kept {kept}; dropped {dropped}"
        else:
            for k in ks:
                others = [acc_name[o] for o in ks if o != k]
                for i in acc_rows[k]:
                    flag(i, "SAME_GROUP", f"{gid}: with {', '.join(others)[:120]} ({'; '.join(reasons)})")
            outcome = "Needs a decision"
        group_rows.append({"Group ID": gid, "Companies": " | ".join(acc_name[k] for k in ks),
                           "Domains": " | ".join(acc_root[k] or "-" for k in ks), "Why grouped": "; ".join(reasons),
                           "Outcome": outcome, "Rows": ", ".join(str(i + 2) for k in ks for i in acc_rows[k])})

    # ---- contacts per account ----
    if is_contacts and a.max_per_account > 0:
        for k, rows in acc_rows.items():
            live = [r for r in rows if not any(f[0] == "DUPLICATE" for f in flags[r])]
            if len(live) > a.max_per_account:
                for r in live:
                    flag(r, "OVER_CAP", f"{len(live)} contacts at {acc_name[k]} (cap {a.max_per_account}); keep the best fit")

    # ---- block list ----
    bl = load_blocklists(a.blocklist)
    if a.blocklist:
        for i in range(n):
            em = emails[i]
            hit = None
            if em and em in bl["emails"]:
                hit = f"email in {bl['emails'][em]}"
            elif "linkedin" in m and li_slug(get(i, "linkedin")) in bl["linkedin"]:
                hit = f"LinkedIn in {bl['linkedin'][li_slug(get(i, 'linkedin'))]}"
            elif roots[i] and roots[i] in bl["domains"]:
                hit = f"domain {roots[i]} in {bl['domains'][roots[i]]}"
            elif is_contacts and (first_c[i].lower(), last_c[i].lower(), roots[i]) in bl["people"]:
                hit = f"person in {bl['people'][(first_c[i].lower(), last_c[i].lower(), roots[i])]}"
            if hit:
                flag(i, "BLOCKLIST", hit)
            else:
                ck = company_key(comp_c[i])
                if ck and ck in bl["companies"]:
                    flag(i, "BLOCKLIST", f"company '{comp_c[i]}' in {bl['companies'][ck]}")
        # name-only fuzzy-ish check: company name matches a blocked domain's brand
        blocked_brands = {brand_label(d): d for d in bl["domains"] if len(brand_label(d)) >= 4}
        for i in range(n):
            if any(f[0] == "BLOCKLIST" for f in flags[i]):
                continue
            ck = company_key(comp_c[i]).replace(" ", "")
            if ck and ck in blocked_brands:
                flag(i, "BLOCKLIST_NAME_ONLY", f"'{comp_c[i]}' looks like blocked {blocked_brands[ck]}")

    # ---- personalization ----
    if "personalization" in m:
        names = sorted({c for c in comp_c if len(c) >= 4}, key=len, reverse=True)
        name_re = re.compile(r"\b(" + "|".join(re.escape(x) for x in names[:5000]) + r")\b", re.I) if names else None
        for i in range(n):
            p = get(i, "personalization")
            if not p:
                flag(i, "P_EMPTY", "Empty")
                continue
            if re.search(r"\{\{.*?\}\}|\[[A-Z][^\]]{0,40}\]|<[a-z_ ]+>|\bINSERT\b|\bTODO\b|\bnull\b|\bundefined\b|\bNaN\b", p) \
                    or re.search(r"lorem ipsum|#n/a|#ref!", p.lower()):
                flag(i, "P_PLACEHOLDER", p[:80])
            if re.search(r"as an ai|language model|i'm sorry|i cannot|i can't|here is a|here's a|certainly!|sure!|\bpersonaliz(ed|ation) line\b", p, re.I):
                flag(i, "P_AI_ARTIFACT", p[:80])
            if len(p) > 350:
                flag(i, "P_TOO_LONG", f"{len(p)} characters")
            if name_re and comp_c[i]:
                for found in set(x.lower() for x in name_re.findall(p)):
                    if found != comp_c[i].lower() and found not in comp_c[i].lower() and comp_c[i].lower() not in found:
                        flag(i, "P_WRONG_COMPANY", f"Mentions '{found}' but company is '{comp_c[i]}'")
                        break

    # ---- apply decisions (after every check, so they override flags) ----
    applied = Counter()
    for i, dec in dec_for_row.items():
        note = dec["note"]
        if edit_notes[i]:
            flag(i, "DECISION_EDIT", "; ".join(edit_notes[i]) + (f" ({note})" if note and dec["action"] == "edit" else ""))
        if dec["action"] == "drop":
            flag(i, "DECISION_DROP", note or "dropped")
        elif dec["action"] == "keep":
            flags[i] = [(c, "info", "kept: " + msg) if sv in ("review", "remove") else (c, sv, msg) for c, sv, msg in flags[i]]
            flag(i, "DECISION_KEEP", note or "kept")
        applied[dec["action"]] += 1

    # ---- assemble output ----
    sev_col, flag_col, action_col, grp_col = [], [], [], []
    for i in range(n):
        fl = flags[i]
        worst = max((SEV_RANK[f[1]] for f in fl), default=0)
        sev = {0: "clean", 1: "auto-fix", 2: "review", 3: "remove"}[worst]
        sev_col.append(sev)
        flag_col.append("\n".join(f"[{f[1]}] {FLAG_INFO[f[0]][1]}: {f[2]}" for f in sorted(fl, key=lambda f: -SEV_RANK[f[1]])))
        top = [FLAG_INFO[f[0]][1] for f in fl if SEV_RANK[f[1]] == worst]
        action_col.append({"clean": "Keep", "auto-fix": "Keep (auto-fixed)",
                           "review": "Review: " + "; ".join(dict.fromkeys(top))[:200],
                           "remove": "Remove: " + "; ".join(dict.fromkeys(top))[:200]}[sev])
        grp_col.append(group_id.get(acct[i], ""))

    res = df.copy()
    res.insert(0, "Row", range(2, n + 2))
    res["QA Severity"] = sev_col
    res["Suggested Action"] = action_col
    res["QA Flags"] = flag_col
    res["Group ID"] = grp_col
    if is_contacts and ("first_name" in m or "last_name" in m or "full_name" in m):
        res["First Name (Clean)"] = first_c
        res["Last Name (Clean)"] = last_c
    if "company" in m:
        res["Company (Clean)"] = comp_c
    res["Domain (Clean)"] = dom_c
    if "website" in m:
        res["Website (Clean)"] = web_c

    clean = work.copy()
    for i in range(n):
        if "first_name" in m:
            clean.iat[i, clean.columns.get_loc(m["first_name"])] = first_c[i]
        if "last_name" in m:
            clean.iat[i, clean.columns.get_loc(m["last_name"])] = last_c[i]
        if "company" in m and comp_c[i]:
            clean.iat[i, clean.columns.get_loc(m["company"])] = comp_c[i]
        if "domain" in m and dom_c[i]:
            clean.iat[i, clean.columns.get_loc(m["domain"])] = dom_c[i]
        if "website" in m and web_c[i]:
            clean.iat[i, clean.columns.get_loc(m["website"])] = web_c[i]
    if "full_name" in m and "first_name" not in m:
        clean["First Name"] = first_c
        clean["Last Name"] = last_c
    clean["QA Severity"] = sev_col
    clean["QA Notes"] = action_col
    clean = clean[[x != "remove" for x in sev_col]]

    counts = Counter(f[0] for fl in flags for f in fl)
    rows_by_code = Counter(code for fl in flags for code in {f[0] for f in fl})
    summary = [{"Check": FLAG_INFO[c][1], "Code": c, "Severity": FLAG_INFO[c][0], "Rows flagged": rows_by_code[c]}
               for c in sorted(counts, key=lambda c: (-SEV_RANK[FLAG_INFO[c][0]], -rows_by_code[c]))]
    sev_counts = Counter(sev_col)

    # ---- decisions file: keep every existing line, add each open review row once ----
    def suggest(i):
        codes = {c for c, sv, _ in flags[i] if sv == "review"}
        if "DOMAIN_REDIRECT" in codes:
            tgt = dom_results.get(dom_c[i], {}).get("final", "")
            return f"Redirects to {tgt}. Rebrand: action=edit, domain={tgt} (and new company name). Acquired by another company: action=drop."
        if "SAME_GROUP" in codes:
            return "Same group as another row. Add the group to --parent-map to keep the parent, or keep/drop here."
        if "DOMAIN_CAREERS_SITE" in codes:
            return "Domain is a careers site. Find the main domain: action=edit, domain=<main domain>."
        if codes & {"DOMAIN_NO_RESPONSE", "DOMAIN_SERVER_ERROR"}:
            return "Site down and mail server not confirmed. Keep if the company is active; drop if defunct."
        if "DUP_OTHER_LIST" in codes:
            return "Already in another list. Drop it here or in the other list."
        if "POSSIBLE_DUPLICATE" in codes:
            return "Possible duplicate. Drop one of the rows."
        if "OVER_CAP" in codes:
            return "Too many contacts at this account. Drop the least relevant."
        return "Keep or drop."

    for i in range(n):
        if sev_col[i] != "review":
            continue
        issue = "; ".join(f"{FLAG_INFO[c][1]}: {msg}" for c, sv, msg in flags[i] if sv == "review")
        existing = [d for d in all_decs if (not d["list"] or d["list"] == lname) and matches(d, i)]
        if existing:
            for d in existing:
                if not d["action"]:
                    d.update(issue=issue, suggestion=suggest(i))
            continue
        all_decs.append({"list": lname, "match": match_key(i), "action": "", "company": "", "domain": "", "website": "",
                         "linkedin": "", "note": "", "row": str(i + 2), "current_company": comp_c[i] or get(i, "company"),
                         "current_domain": orig_dom[i], "issue": issue, "suggestion": suggest(i)})
    dec_df = pd.DataFrame(all_decs, columns=DECISION_COLS)
    open_q = int(((dec_df["list"].isin(["", lname])) & (dec_df["action"] == "")).sum()) if len(dec_df) else 0

    overview = pd.DataFrame([
        {"Metric": "Input file", "Value": lname},
        {"Metric": "List type", "Value": list_type},
        {"Metric": "Total rows", "Value": n},
        {"Metric": "Clean (no issues)", "Value": sev_counts.get("clean", 0)},
        {"Metric": "Auto-fixed only", "Value": sev_counts.get("auto-fix", 0)},
        {"Metric": "Needs review", "Value": sev_counts.get("review", 0)},
        {"Metric": "Remove", "Value": sev_counts.get("remove", 0)},
        {"Metric": "Rows in clean list", "Value": len(clean)},
        {"Metric": "Possible company groups", "Value": gnum},
        {"Metric": "Block lists used", "Value": ", ".join(os.path.basename(b) for b in a.blocklist) or "none"},
        {"Metric": "Domain checks", "Value": "skipped" if a.no_domains else json.dumps(domain_stats)},
        {"Metric": "Decisions applied", "Value": json.dumps(dict(applied)) if applied else "none"},
        {"Metric": "Open questions", "Value": open_q},
    ])

    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    _xl = lambda df: df.apply(lambda c: c.map(lambda v: ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v))
    res, clean = _xl(res), _xl(clean)
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        overview.to_excel(xw, sheet_name="Summary", index=False)
        pd.DataFrame(summary or [{"Check": "No issues found"}]).to_excel(xw, sheet_name="Summary", index=False, startrow=len(overview) + 3)
        res.to_excel(xw, sheet_name="QA Results", index=False)
        pd.DataFrame(group_rows or [{"Group ID": "No possible groups found"}]).to_excel(xw, sheet_name="Groups", index=False)
        clean.to_excel(xw, sheet_name="Clean List", index=False)
        dec_df[dec_df["list"].isin(["", lname])].to_excel(xw, sheet_name="Decisions", index=False)
        style_workbook(xw, res)
    clean.to_csv(clean_csv, index=False, encoding="utf-8-sig")
    dec_df.to_csv(dec_path, index=False, encoding="utf-8-sig")
    with open(summary_md, "w", encoding="utf-8") as f:
        f.write(render_summary(lname, n, sev_counts, len(clean), summary, group_rows, applied,
                               dec_df[(dec_df["list"].isin(["", lname])) & (dec_df["action"] == "")], out, clean_csv, dec_path))
    if a.profile:
        with open(a.profile, "w") as f:
            json.dump({"map": m, "type": list_type}, f, indent=2)
    for i in range(n):  # later inputs in this run check against this list
        if roots[i] and sev_col[i] != "remove":
            prior.setdefault(roots[i], (lname, i + 2))

    return {
        "file": lname, "output": out, "clean_csv": clean_csv, "decisions_file": dec_path, "summary_md": summary_md,
        "list_type": list_type, "rows": n,
        "severity": {k: sev_counts.get(k, 0) for k in ("clean", "auto-fix", "review", "remove")},
        "clean_list_rows": len(clean), "groups": gnum, "decisions_applied": dict(applied), "open_questions": open_q,
        "flags": {r["Code"]: r["Rows flagged"] for r in summary},
        "domain_checks": "skipped" if a.no_domains else domain_stats,
        "mx_checks": HAS_DNSPY and not a.no_domains,
        "detected_columns": m,
        "groups_preview": group_rows[:40],
    }


def render_summary(lname, n, sev, clean_n, summary, group_rows, applied, open_df, out, clean_csv, dec_path):
    md = [f"# QA summary: {lname}", "",
          f"{clean_n} of {n} rows are in the clean list. {sev.get('remove', 0)} removed, "
          f"{sev.get('review', 0)} need a decision, {sev.get('auto-fix', 0)} auto-fixed.", ""]
    for title, sevs in (("Removed", ("remove",)), ("Auto-fixed", ("auto-fix",)), ("Kept with a note", ("info",))):
        rows = [r for r in summary if r["Severity"] in sevs]
        if rows:
            md += [f"## {title}", "", "| Check | Rows |", "| --- | --- |"]
            md += [f"| {r['Check']} | {r['Rows flagged']} |" for r in rows] + [""]
    if group_rows:
        md += ["## Company groups", "", "| Companies | Why | Outcome |", "| --- | --- | --- |"]
        md += ["| " + " | ".join(str(g[c]).replace("|", "/") for c in ("Companies", "Why grouped", "Outcome")) + " |"
               for g in group_rows] + [""]
    if applied:
        md += ["## Decisions applied", "", ", ".join(f"{v} {k}" for k, v in applied.items()), ""]
    md += [f"## Open questions ({len(open_df)})", ""]
    if len(open_df):
        md += ["| Row | Company | Domain | Issue | Suggestion |", "| --- | --- | --- | --- | --- |"]
        for _, r in open_df.head(60).iterrows():
            md.append("| " + " | ".join(str(r[c]).replace("|", "/") for c in ("row", "current_company", "current_domain", "issue", "suggestion")) + " |")
        md.append("")
    else:
        md += ["None.", ""]
    md += ["## Files", "", f"- Results: `{out}`", f"- Clean list: `{clean_csv}`", f"- Decisions: `{dec_path}`", ""]
    return "\n".join(md)


def style_workbook(xw, res):
    from openpyxl.styles import Alignment, Font, PatternFill
    fills = {"remove": "FFC7CE", "review": "FFEB9C", "auto-fix": "DDEBF7"}
    wb = xw.book
    ws = wb["QA Results"]
    ws.freeze_panes = "B2"
    for c in ws[1]:
        c.font = Font(bold=True)
    cols = {c.value: c.column for c in ws[1]}
    sev_c = cols.get("QA Severity")
    for row in ws.iter_rows(min_row=2):
        sev = row[sev_c - 1].value
        if sev in fills:
            for c in (row[sev_c - 1], row[cols["Suggested Action"] - 1], row[cols["QA Flags"] - 1]):
                c.fill = PatternFill("solid", fgColor=fills[sev])
        row[cols["QA Flags"] - 1].alignment = Alignment(wrap_text=True, vertical="top")
    from openpyxl.utils import get_column_letter
    for name, width in (("QA Severity", 12), ("Suggested Action", 45), ("QA Flags", 70)):
        if name in cols:
            ws.column_dimensions[get_column_letter(cols[name])].width = width
    ws.auto_filter.ref = ws.dimensions
    for name in ("Summary", "Groups", "Clean List", "Decisions"):
        w = wb[name]
        for c in w[1]:
            c.font = Font(bold=True)
        for col in w.columns:
            w.column_dimensions[col[0].column_letter].width = min(60, max(12, max(len(s(c.value)) for c in col) + 2))
    sm = wb["Summary"]
    for row in sm.iter_rows():
        for c in row:
            if c.value in ("Check", "Metric"):
                for cc in row:
                    cc.font = Font(bold=True)


if __name__ == "__main__":
    main()
