"""Check every firm's job site and alert on new postings that look like
2027 or full-time analyst roles, or 2027 / 2028 summer analyst programs.

Reads the firm list from config/firms.yaml (no Trackr).

Run:  python watcher/watch.py            (normal run: alert on new matches)
      python watcher/watch.py --report   (also write a per-firm health report)
      python watcher/watch.py --quiet    (record new matches without alerting)
A file named data/quiet_next_run makes the next run quiet once, then is removed.
"""
import concurrent.futures as cf
import datetime as dt
import html
import json
import os
import random
import re
import sys
import threading
import time
from urllib.parse import urljoin, urlparse, quote

import requests
import yaml
from bs4 import BeautifulSoup

from sites import board_url, classify

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
CONFIG = os.path.join(ROOT, "config", "firms.yaml")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = 25

# ---------------------------------------------------------------- the filter
YEAR = re.compile(r"(?<!\d)2027(?!\d)|(?<!\d)27届")
LATER = re.compile(r"(?<!\d)20(28|29|30)(?!\d)")
FULLTIME = re.compile(r"full[\s\-]?time|new[\s\-]?grad|graduate (program|programme|analyst|scheme)|campus hire|"
                      r"analyst (program|programme|class)|rotational (program|analyst)|entry[\s\-]level analyst", re.I)
ROLE = re.compile(r"analyst|associate|trader|researcher", re.I)
# Summer analyst programs for summer 2027 or summer 2028 count (Frank, Nov 28, 2026).
SUMMER = re.compile(r"summer|\bintern\b|\binterns\b|internship|实习|暑期|暑假", re.I)
SUMMER_YEAR = re.compile(r"(?<!\d)20(27|28)(?!\d)")
SUMMER_OFF = re.compile(r"\b20(2[0-6]|29|3\d)\b|\b(fall|autumn|spring|winter)\b|off[\s\-]?cycle|\bmba\b|\bphd\b|"
                        r"summer associate|\b(january|february|march|april|may)\b|\bjd\b|law school|high school|sophomore|freshman|first[\s\-]?year|insight|discovery|"
                        r"sneak peek|\bconnect\b|futurefocus|shadow|spring week|open day|virtual", re.I)
# Non-English student schemes and senior roles never count. Insight, co-op and apprenticeship
# programs are left out too. Off-cycle internships have their own rule below.
EXCLUDE = re.compile(r"co-?op|apprentic|\bstage\b|insight|\bmba\b|"
                     r"spring week|ausbildung|werkstudent|working student|praktikum|stagiaire|alternance|"
                     r"duales|studium|bachelor of science|test req|experienced|lateral|senior|vice president|\bvp\b|"
                     r"director|manager|principal|\blead\b|head of|managing|总监|经理|资深|高级|主管|负责人", re.I)

# Off-cycle and seasonal internships count (Frank, Dec 14, 2026): off-cycle, winter, spring, fall,
# month-long and long-term internships, and the Chinese 日常实习 / 寒假实习. Insight weeks, MBA,
# law, sophomore and first-year programs still stay out, and so do engineering and IT internships.
INTERN = re.compile(r"\bintern\b|\binterns\b|internship|实习|\bPTA\b|part[\s\-]?time assistant", re.I)
SUMMER_WORD = re.compile(r"summer|暑期|暑假", re.I)
OFF_TITLE = re.compile(r"off[\s\-]?cycle|\b(seasonal|winter|spring|fall|autumn)\s+(analyst|associate)", re.I)
OFFCYCLE = re.compile(r"off[\s\-]?cycle|\b(fall|autumn|spring|winter)\b|\b\d{1,2}[\s\-]?months?\b|\bsix[\s\-]months?\b|"
                      r"long[\s\-]?term|year[\s\-]?round|seasonal|\b(january|february|march|april|may|june|july|august|"
                      r"september|october|november|december)\b|\bQ[1-4]\b|\b[12]H\b|\bPTA\b|part[\s\-]?time assistant|"
                      r"日常|寒假|长期|全职实习", re.I)
OFF_NEVER = re.compile(r"\b20(1\d|2[0-5]|29|3\d)\b|\bmba\b|\bphd\b|summer associate|\bjd\b|law school|high school|sophomore|"
                       r"freshman|first[\s\-]?year|insight|discovery|sneak peek|\bconnect\b|futurefocus|shadow|"
                       r"spring week|open day|virtual|博士|MBA", re.I)

# Hong Kong and mainland China only (Frank, Dec 14, 2026): graduate, trainee and campus schemes that
# carry no year and no "analyst" in the title, and internships that name no season, which there are
# usually off-cycle.
ASIA_GRAD = re.compile(r"management trainee|graduate trainee|management associate|graduate (program|programme|scheme|"
                       r"development|analyst|associate|hire)|trainee (program|programme)|fresh graduate|"
                       r"campus (recruit|hire|program)|early careers? (program|programme)|"
                       r"\bgraduate\b|\btrainee\b|管培|管理培训生|培训生|应届|校招|校园招聘|留学生|毕业生", re.I)


# AI, data center, power and energy-transition roles. These count even without "2027" or a
# full-time sign, as long as the title is an analyst/associate-level or early-career role and not
# an engineering, trades or IT job. Covers banks, investors, advisors, consultants, developers
# and tech firms alike.
THEME = re.compile(r"data[\s\-]?cent(er|re)s?|digital infra|\bAI\b|artificial intelligence|infrastructure|"
                   r"\binfra\b|energy|power|renewable|solar|\bwind\b|storage|batter(y|ies)|utilit(y|ies)|"
                   r"electrifi|\bgrid\b|transmission|interconnect|decarboni|climate|sustainab|clean[\s\-]?tech|"
                   r"carbon|hydrogen|nuclear|geothermal|project finance|real assets|natural resources|"
                   r"\bP&U\b|\bPUI\b|site (acquisition|selection)|land acquisition|capacity planning", re.I)
THEME_ROLE = re.compile(r"\banalyst\b|\bassociate\b|new[\s\-]?grad|early[\s\-]?career|university grad|"
                        r"graduate|rotation(al)?|development program|leadership program|fellow(ship)?\b", re.I)
THEME_EXCLUDE = re.compile(r"engineer|technician|electrician|mechanic|operator|machinist|lineman|lineworker|"
                           r"scientist|architect|designer|developer advocate|software|\bIT\b|cyber|security|"
                           r"network|cloud|help ?desk|service desk|systems analyst|\bSOC\b|attorney|counsel|"
                           r"paralegal|accountant|accounting|audit|\btax\b|payroll|recruit|\bHR\b|human resources|"
                           r"marketing|nurse|driver|warehouse|automation|^technology\b|\bsr\.?\b|\bIII\b|\bIV\b|"
                           r"工程师|开发|研发|测试|运维|算法|前端|后端|法务|会计|审计|人力|行政|客服|柜员", re.I)


def is_theme(title):
    """True for an early-career AI, data center, power or energy-transition role."""
    t = " ".join(title.split())
    return bool(THEME.search(t) and THEME_ROLE.search(t) and not THEME_EXCLUDE.search(t)
                and not EXCLUDE.search(t) and not SUMMER.search(t) and not LATER.search(t))


def is_summer(title):
    """True for a summer analyst or summer internship for summer 2027 or 2028. A title with no
    year counts too; the 14-day posting filter keeps old ones out."""
    t = " ".join(title.split())
    return bool(SUMMER.search(t) and not SUMMER_OFF.search(t) and not EXCLUDE.search(t)
                and not re.search(r"off[\s\-]?cycle|\bwinter\b", t, re.I)
                and (SUMMER_YEAR.search(t) or SUMMER_WORD.search(t)))


def is_offcycle(title):
    """True for an off-cycle or seasonal internship: an internship title that names a season other
    than summer, a length, a start month or the words off-cycle."""
    t = " ".join(title.split())
    return bool((INTERN.search(t) or OFF_TITLE.search(t)) and OFFCYCLE.search(t) and not OFF_NEVER.search(t)
                and not EXCLUDE.search(t) and not THEME_EXCLUDE.search(t) and not is_summer(t)
                and not re.search(r"assurance|bookkeep|wind farm|plant intern", t, re.I))


def is_asia_extra(title):
    """Extra matches for postings known to be in Hong Kong or mainland China: an internship with no
    season in the title, and graduate or trainee schemes with no year."""
    t = " ".join(title.split())
    if EXCLUDE.search(t) or OFF_NEVER.search(t) or THEME_EXCLUDE.search(t):
        return False
    return bool(INTERN.search(t) or ASIA_GRAD.search(t))


def is_match(title):
    """True for titles that say 2027, that read like a full-time analyst program, that are
    early-career AI / data center / energy roles (is_theme), that are 2027 / 2028 summer
    analyst programs (is_summer), or that are off-cycle internships (is_offcycle). Senior roles
    and insight-style programs are left out."""
    t = " ".join(title.split())
    if SUMMER.search(t) or INTERN.search(t) or OFF_TITLE.search(t):
        return is_summer(t) or is_offcycle(t)
    if EXCLUDE.search(t) or re.search(r"\bwinter\b", t, re.I):
        return False
    if YEAR.search(t):
        return True
    if LATER.search(t):
        return False
    return bool(FULLTIME.search(t) and ROLE.search(t)) or is_theme(t)


def kind_of(title, reg=""):
    """Label for the list: summer, off-cycle, or nothing for full-time and theme roles."""
    if is_summer(title):
        return "summer"
    if is_offcycle(title) or (reg and INTERN.search(title)):
        return "off-cycle"
    return ""


# ---------------------------------------------------------------- location filter
# Keep: United States, mainland China, Hong Kong. A posting with no location
# information is kept, since we can't tell where it is.
HK_WORDS = r"hong kong|hongkong|kowloon|香港|九龙"
CN_WORDS = (r"china|shanghai|beijing|shenzhen|guangzhou|hangzhou|chengdu|suzhou|tianjin|nanjing|wuhan|xi'?an|"
            r"chongqing|qingdao|xiamen|dalian|ningbo|changsha|hefei|zhuhai|foshan|dongguan|wuxi|zhengzhou|jinan|"
            r"中国|内地|大陆|上海|北京|深圳|广州|杭州|成都|苏州|天津|南京|武汉|西安|重庆|青岛|厦门|大连|宁波|长沙|合肥|珠海")
HK_RE = re.compile(HK_WORDS, re.I)
CN_RE = re.compile(CN_WORDS, re.I)
HK_SHORT = re.compile(r"\b(HK|HKG|HKSAR)\b")   # case-sensitive
CN_SHORT = re.compile(r"\b(PRC|SHA|BJS|SZX)\b")  # case-sensitive
US_STATES = ("Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii|Idaho|"
             "Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|"
             "Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|"
             "North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|"
             "Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|District of Columbia")
US_CODES = ("AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|"
            "OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC")
US_CITIES = ("New York|NYC|San Francisco|Chicago|Boston|Houston|Dallas|Charlotte|Los Angeles|Miami|Atlanta|Philadelphia|"
             "Minneapolis|Denver|Seattle|Austin|Pittsburgh|Buffalo|Stamford|Greenwich|Jersey City|Menlo Park|Palo Alto|"
             "Salt Lake City|Columbus|Cleveland|Detroit|Nashville|Richmond|Baltimore|St\\. Louis|Kansas City|Phoenix|"
             "San Diego|Wilmington|Princeton|Newport Beach|Cincinnati|Milwaukee|Omaha|Tampa|Raleigh|Indianapolis|"
             "Little Rock|Des Moines|Hartford|Irvine|Plano|Fort Worth|San Antonio|Tulsa|Broomfield|Akron|Silicon Valley")
ALLOWED = re.compile(
    rf"united states|americas|\b({US_STATES})\b|\b({US_CITIES})\b|"
    rf"{CN_WORDS}|{HK_WORDS}", re.I)
ALLOWED_SHORT = re.compile(r"\b(US|USA|U\.S\.A?|PRC|HK|HKG|HKSAR|SHA|BJS|SZX|NYC)\b")  # case-sensitive
ALLOWED_CODES = re.compile(rf"(?:,\s*|[\s\-/])({US_CODES})(?=$|[\s\-/,)])")
ELSEWHERE = re.compile(
    r"london|united kingdom|\bUK\b|england|scotland|edinburgh|glasgow|ireland|dublin|cork|frankfurt|germany|munich|"
    r"m(?:ü|ue|u)nchen|berlin|hamburg|d(?:ü|ue|u)sseldorf|stuttgart|paris|france|milan|italy|madrid|spain|amsterdam|"
    r"netherlands|z(?:ü|ue|u)rich|geneva|switzerland|luxembourg|brussels|belgium|stockholm|sweden|oslo|norway|"
    r"copenhagen|denmark|helsinki|finland|vienna|austria|warsaw|poland|prague|lisbon|portugal|athens|dubai|abu dhabi|"
    r"\bUAE\b|riyadh|saudi|doha|qatar|tel aviv|israel|mumbai|bangalore|bengaluru|india|delhi|gurgaon|gurugram|"
    r"hyderabad|pune|chennai|singapore|tokyo|japan|seoul|korea|sydney|melbourne|australia|new zealand|auckland|"
    r"toronto|canada|montreal|vancouver|calgary|mexico|s(?:ã|a)o paulo|brazil|buenos aires|bogot|santiago|lima|"
    r"johannesburg|south africa|taipei|taiwan|macau|macao|manila|philippines|jakarta|indonesia|kuala lumpur|malaysia|"
    r"bangkok|thailand|vietnam|budapest|bucharest|krak(?:ó|o)w|northampton|leeds|\bEMEA\b|\bLDN\b|\bAMS\b|"
    r"\bSGP\b|cayman|bermuda|jersey channel|guernsey|\bessen\b|dortmund|cologne|k(?:ö|oe|o)ln|"
    r"morocco|casablanca|egypt|cairo|nigeria|lagos|kenya|nairobi|turkey|istanbul|romania|czech|hungary|greece|"
    r"colombia|chile|peru|argentina|costa rica|pakistan|bangladesh|sri lanka|colombo|ho chi minh|hanoi|"
    r"birmingham,? (uk|england)|manchester|bristol|belfast|wroclaw|sofia|bulgaria|"
    r"\b[dm]\s?/\s?[fwm]\s?/\s?[dfmw]\b", re.I)


def _loc_text(j):
    raw_path = re.sub(r"\b[a-z]{2}[-_][A-Z]{2}\b", " ", urlparse(j.get("url") or "").path)  # drop locales like en-US
    raw = " ".join([j.get("title") or "", str(j.get("location") or ""), raw_path])
    return raw, raw.replace("-", " ").replace("_", " ")


def location_ok(j):
    """Keep postings in the US, mainland China or Hong Kong, plus any whose location is unknown."""
    raw, text = _loc_text(j)
    if ELSEWHERE.search(text):
        # "Americas | Sao Paulo" is not a US posting: the region word alone does not make it one.
        text = re.sub(r"americas", " ", text, flags=re.I)
    if ALLOWED.search(text) or ALLOWED_SHORT.search(text) or ALLOWED_CODES.search(raw):
        return True
    return not ELSEWHERE.search(text)


def region(j):
    """'Hong Kong' or 'China' when the posting says so, else ''. A firm entry may set a default
    region in the config for boards that list no location (j['region_hint'])."""
    _, text = _loc_text(j)
    if HK_RE.search(text) or HK_SHORT.search(text):
        return "Hong Kong"
    if CN_RE.search(text) or CN_SHORT.search(text):
        return "China"
    if ELSEWHERE.search(text):
        return ""
    return j.get("region_hint") or ""


def wanted(j):
    """The title filter, plus the wider Hong Kong and mainland China rule."""
    t = j.get("title") or ""
    if not t:
        return False
    return is_match(t) or bool(region(j) and is_asia_extra(t))


# ---------------------------------------------------------------- http helpers
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})


def get(url, **kw):
    r = S.get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def post(url, **kw):
    r = S.post(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


MAX_AGE_DAYS = 14
TODAY = dt.datetime.now(dt.timezone.utc).date()


def to_date(v):
    """Posting date from epoch ms/s, an ISO string, or Workday's 'Posted 5 Days Ago'. None if unknown."""
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)):
            return dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, dt.timezone.utc).date()
        t = str(v).strip()
        m = re.search(r"posted\s+(today|yesterday|(\d+)\+?\s+days?\s+ago)", t, re.I)
        if m:
            days = 0 if m.group(1).lower() == "today" else 1 if m.group(1).lower() == "yesterday" else int(m.group(2))
            if "+" in t:
                days += 1
            return TODAY - dt.timedelta(days=days)
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", t)
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.search(r"/Date\((\d+)", t)
        if m:
            return dt.datetime.fromtimestamp(int(m.group(1)) / 1000, dt.timezone.utc).date()
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%a %b %d, %Y"):
            try:
                return dt.datetime.strptime(t, fmt).date()
            except ValueError:
                pass
    except (ValueError, OverflowError, OSError):
        return None
    return None


def fresh(posted):
    """False only when the posting date is known and older than MAX_AGE_DAYS."""
    d = dt.date.fromisoformat(posted) if posted else None
    return d is None or (TODAY - d).days <= MAX_AGE_DAYS


def job(title, url, jid=None, loc="", posted=None):
    title = " ".join(html.unescape(title or "").split())
    d = to_date(posted)
    return {"title": title, "url": url, "id": str(jid or url), "location": loc or "",
            "posted": d.isoformat() if d else None}


# ---------------------------------------------------------------- adapters
# Workday answers 429 Too Many Requests when one address sends many requests at once. On Dec 14, 2026
# that cost 117 of 136 boards, all on the wd1, wd3 and wd5 clusters. Requests are now paced per
# cluster, slowed further after any 429, retried, and stopped at a time budget. A board keeps
# whatever its earlier searches returned.
WD_BUDGET_SECONDS = 240
_wd_start = time.time()
_wd_locks = {}
_wd_state = {}
_wd_guard = threading.Lock()


def _wd_cluster(host):
    m = re.search(r"\.(wd\d+)\.", host)
    return m.group(1) if m else host


def wd_post(host, api, body):
    """One request at a time per Workday cluster with a short gap, a longer gap after each refusal,
    and a time budget for the run. Four runs on Dec 15, 2026 read 38, 21, 10 and 12 of about 142
    boards under three different settings, against 19 before any pacing, so the number depends
    mostly on how Workday is treating the shared address GitHub happens to run from. A run never
    reads every board. Reading them all would take a run from another address, such as a
    self-hosted runner. The firm order is shuffled so the boards left out change from run to
    run, and open_now.md carries a board's recent postings over while it cannot be read."""
    cluster = _wd_cluster(host)
    with _wd_guard:
        lock = _wd_locks.setdefault(cluster, threading.Lock())
        st = _wd_state.setdefault(cluster, {"gap": 0.15, "last": 0.0})
    r = None
    for attempt in range(4):
        if time.time() - _wd_start > WD_BUDGET_SECONDS:
            raise RuntimeError("workday time budget used up")
        with lock:
            wait = st["gap"] - (time.time() - st["last"])
            if wait > 0:
                time.sleep(wait)
            r = S.post(api, json=body, headers={"Accept": "application/json"}, timeout=TIMEOUT)
            st["last"] = time.time()
            if r.status_code == 429:
                st["gap"] = min(st["gap"] * 2, 2.0)
                try:
                    pause = float(r.headers.get("Retry-After") or 0)
                except ValueError:
                    pause = 0
                time.sleep(min(pause or 3 * (attempt + 1), 20))
                continue
            if r.status_code < 400:
                st["gap"] = max(st["gap"] * 0.97, 0.1)
        if r.status_code >= 500:
            time.sleep(2)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()
    return r.json()


def a_workday(key):
    host, tenant, site = key.split("|")
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    jobs, seen = [], set()
    # Most useful searches first, since a board that is cut short keeps what it has.
    for q, pages in (("2027", 2), ("Hong Kong", 1), ("intern", 1), ("off-cycle", 1), ("2028", 1),
                     ("analyst program", 1), ("", 1), ("infrastructure", 1)):
        try:
            for page in range(pages):
                body = {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": q}
                data = wd_post(host, api, body)
                posts = data.get("jobPostings", [])
                for p in posts:
                    path = p.get("externalPath", "")
                    if path in seen:
                        continue
                    seen.add(path)
                    jobs.append(job(p.get("title"), f"https://{host}/en-US/{site}{path}", path, p.get("locationsText"),
                                    p.get("postedOn")))
                if len(posts) < 20 or (page + 1) * 20 >= (data.get("total") or 0):
                    break
        except Exception:
            if jobs:
                break
            raise
    return jobs


_oracle_site = {}


def a_oracle(key):
    host, site = key.split("|")
    num = site if re.fullmatch(r"CX(_\d+)?", site) else _oracle_site.get(key)
    if not num:
        page = get(f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/jobs").text
        m = re.search(r"siteNumber\W{1,6}(CX_\d+)", page) or re.search(r"\b(CX_\d+)\b", page)
        if not m:
            raise RuntimeError("oracle siteNumber not found")
        num = _oracle_site[key] = m.group(1)
    jobs = []
    for kw in ("", "2027", "2028", "summer", "intern", "off-cycle", "Hong Kong", "China", "graduate"):
        finder = f"findReqs;siteNumber={num},limit=100,sortBy=POSTING_DATES_DESC"
        if kw:
            finder += f",keyword=\"{kw}\""
        url = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
               f"?onlyData=true&expand=requisitionList&finder={quote(finder, safe=';=,')}")
        items = get(url, headers={"Accept": "application/json"}).json().get("items", [])
        for it in items:
            for r in it.get("requisitionList", []) or []:
                jobs.append(job(r.get("Title"), f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{r.get('Id')}",
                                r.get("Id"), r.get("PrimaryLocation"), r.get("PostedDate")))
    return jobs


def a_greenhouse(board):
    data = get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs").json()
    return [job(j["title"], j.get("absolute_url"), j.get("id"), (j.get("location") or {}).get("name"),
                j.get("first_published")) for j in data.get("jobs", [])]


def a_lever(co):
    data = get(f"https://api.lever.co/v0/postings/{co}?mode=json").json()
    return [job(j.get("text"), j.get("hostedUrl"), j.get("id"), (j.get("categories") or {}).get("location"),
                j.get("createdAt")) for j in data]


def a_ashby(org):
    data = get(f"https://api.ashbyhq.com/posting-api/job-board/{org}").json()
    return [job(j.get("title"), j.get("jobUrl"), j.get("id"), j.get("location"), j.get("publishedAt"))
            for j in data.get("jobs", [])]


def a_smartrecruiters(co):
    data = get(f"https://api.smartrecruiters.com/v1/companies/{co}/postings?limit=100").json()
    return [job(j.get("name"), f"https://jobs.smartrecruiters.com/{co}/{j.get('id')}", j.get("id"),
                ", ".join(filter(None, [(j.get("location") or {}).get("city"), (j.get("location") or {}).get("country")])),
                j.get("releasedDate")) for j in data.get("content", [])]


def a_workable(co):
    data = post(f"https://apply.workable.com/api/v3/accounts/{co}/jobs",
                json={"query": "", "location": [], "department": [], "worktype": [], "remote": []}).json()
    return [job(j.get("title"), f"https://apply.workable.com/{co}/j/{j.get('shortcode')}", j.get("shortcode"),
                ", ".join(filter(None, [(j.get("location") or {}).get("city"), (j.get("location") or {}).get("country")])),
                j.get("published")) for j in data.get("results", [])]


def a_bamboo(host):
    data = get(f"https://{host}/careers/list", headers={"Accept": "application/json"}).json()
    return [job(j.get("jobOpeningName"), f"https://{host}/careers/{j.get('id')}", j.get("id"))
            for j in data.get("result", [])]


def a_breezy(host):
    data = get(f"https://{host}/json").json()
    return [job(j.get("name"), j.get("url"), j.get("id"), (j.get("location") or {}).get("name"), j.get("published_date"))
            for j in data]


def a_ukg(key):
    host, tenant, board = key.split("|")
    base = f"https://{host}/{tenant}/JobBoard/{board}"
    body = {"opportunitySearch": {"Top": 100, "Skip": 0, "QueryString": "",
                                  "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
                                  "Filters": []}, "matchCriteria": {"PreferredJobs": [], "Educations": [],
                                                                    "LicenseAndCertifications": [], "Skills": [],
                                                                    "hasNoLicenses": False, "SkippedSkills": []}}
    data = post(f"{base}/JobBoardView/LoadSearchResults", json=body).json()
    return [job(o.get("Title"), f"{base}/OpportunityDetail?opportunityId={o.get('Id')}", o.get("Id"),
                " ".join(str(((l.get("Address") or {}).get("Country") or {}).get("Name") or "") for l in o.get("Locations") or []),
                o.get("PostedDate")) for o in data.get("opportunities", [])]


def a_adp(cid):
    url = ("https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions"
           f"?cid={cid}&lang=en_US&locale=en_US&$top=100")
    data = get(url, headers={"Accept": "application/json"}).json()
    out = []
    for r in data.get("jobRequisitions", []):
        jid = r.get("itemID")
        out.append(job(r.get("requisitionTitle"),
                       f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={cid}&jobId={jid}",
                       jid, "", r.get("postDate")))
    return out


def a_paylocity(url):
    page = get(url).text
    m = re.search(r"window\.pageData\s*=\s*", page)
    if not m:
        raise RuntimeError("Paylocity page data not found")
    data, _ = json.JSONDecoder().raw_decode(page, m.end())
    return [job(j.get("JobTitle"), f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{j.get('JobId')}", j.get("JobId"),
                (j.get("LocationName") or ""), j.get("PublishedDate")) for j in data.get("Jobs", [])]


def anchors(page, base, href_re=None):
    soup = BeautifulSoup(page, "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href_re and not re.search(href_re, href):
            continue
        text = a.get("title") or a.get_text(" ", strip=True)
        text = re.sub(r"^\d+\s*-\s*", "", text or "")
        if text and 3 < len(text) < 200:
            out.append(job(text, urljoin(base, href)))
    return out


def a_icims(host):
    jobs = []
    for kw in ("", "2027", "2028", "summer", "analyst", "intern"):
        url = f"https://{host}/jobs/search?ss=1&in_iframe=1&searchKeyword={quote(kw)}"
        jobs += anchors(get(url).text, url, r"/jobs/\d+/")
    return jobs


def a_avature(key):
    host, base = key.split("|")
    url = f"https://{host}{base}/SearchJobs?jobRecordsPerPage=100"
    return anchors(get(url).text, url, r"/JobDetail/")


def a_oleeo(url):
    """url is the vacancy-list page. If it lists nothing, try the other board number."""
    targets = [url]
    m = re.search(r"/jobboard/vacancy/(\d+)/adv/$", url)
    if m:
        other = "2" if m.group(1) == "1" else "1"
        targets.append(url[: m.start(1)] + other + "/adv/")
    jobs = []
    for target in targets:
        try:
            jobs += anchors(get(target).text, target, r"/opp/")
        except Exception:
            continue
        if jobs:
            break
    if not jobs:
        raise RuntimeError("no Oleeo vacancies found")
    return jobs


def sf_rows(page, root):
    """SuccessFactors search results: title link plus the row's location and date."""
    soup = BeautifulSoup(page, "html.parser")
    out = []
    for a in soup.select("a.jobTitle-link"):
        row = a.find_parent("tr")
        loc = row.select_one(".jobLocation") if row else None
        date = row.select_one(".jobDate") if row else None
        t = a.get_text(" ", strip=True)
        if t and a.get("href"):
            out.append(job(t, urljoin(root, a["href"]), None, loc.get_text(" ", strip=True) if loc else "",
                           date.get_text(" ", strip=True) if date else None))
    return out


def phenom_jobs(page, base):
    """Phenom career sites embed search results as JSON under eagerLoadRefineSearch."""
    k = '"eagerLoadRefineSearch":'
    i = page.find(k)
    if i < 0:
        return []
    try:
        obj, _ = json.JSONDecoder().raw_decode(page, i + len(k))
    except ValueError:
        return []
    out = []
    for j in ((obj.get("data") or {}).get("jobs") or []):
        jid = j.get("jobId") or j.get("reqId") or j.get("jobSeqNo")
        out.append(job(j.get("title"), f"{base}/job/{jid}", j.get("jobSeqNo") or jid, j.get("location"),
                       j.get("postedDate")))
    return out


def a_site(url):
    """Generic: read the page, follow Phenom / SuccessFactors search if detected,
    otherwise use link and heading text."""
    r = get(url)
    page, final = r.text, r.url
    u = urlparse(final)
    jobs = []
    if "phApp" in page or "eagerLoadRefineSearch" in page:
        m = re.match(r"^/([a-z]{2,6})/([a-z]{2})(/|$)", u.path)
        base = f"{u.scheme}://{u.netloc}" + (f"/{m.group(1)}/{m.group(2)}" if m else "")
        for kw in ("2027", "2028", "summer analyst", "full time analyst", "analyst program", "intern", "off-cycle",
                   "Hong Kong", "graduate"):
            try:
                jobs += phenom_jobs(get(f"{base}/search-results?keywords={quote(kw)}").text, base)
            except Exception:
                pass
        jobs += phenom_jobs(page, base)
        if jobs:
            return jobs
    if "jobTitle-link" in page or "/search/?q=" in page:
        root = f"{u.scheme}://{u.netloc}"
        # A SuccessFactors site can hold a student microsite under its first path piece
        # (apply.careers.hsbc.com/emergingtalent). Search there first, then the main site.
        first = [x for x in u.path.split("/") if x][:1]
        bases = [f"{root}/{first[0]}"] if first and f"/{first[0]}/search/" in page else []
        bases.append(root)
        for base in bases:
            for kw in ("2027", "2028", "summer", "analyst", "intern", "graduate", "trainee", "Hong Kong"):
                try:
                    text = get(f"{base}/search/?q={quote(kw)}&sortColumn=referencedate&sortDirection=desc").text
                    jobs += sf_rows(text, root) or anchors(text, root, r"/job/")
                except Exception:
                    pass
        if jobs:
            return jobs
    jobs = anchors(page, final)
    soup = BeautifulSoup(page, "html.parser")
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "li"]):
        t = tag.get_text(" ", strip=True)
        if t and 3 < len(t) < 160:
            jobs.append(job(t, final, "text:" + t))
    return jobs


GS_QUERY = ("query GetRoles($searchQueryInput: RoleSearchQueryInput!) { roleSearch(searchQueryInput: $searchQueryInput) "
            "{ totalCount items { roleId corporateTitle jobTitle locations { primary city country } } } }")


def a_goldman(_key):
    jobs = []
    for term in ("2027", "2028", "summer analyst", "analyst program", "new analyst", "full time analyst",
                 "off-cycle", "seasonal", "Hong Kong"):
        data = {}
        # Campus roles (role ids ending _GS_CAMPUS) may sit under their own experience value. Ask for
        # it too, and fall back to the old request if the site rejects the value.
        for experiences in (["CAMPUS", "EARLY_CAREER", "PROFESSIONAL"], ["EARLY_CAREER", "PROFESSIONAL"]):
            body = {"operationName": "GetRoles", "query": GS_QUERY, "variables": {"searchQueryInput": {
                "page": {"pageSize": 40, "pageNumber": 0}, "sort": {"sortStrategy": "POSTED_DATE", "sortOrder": "DESC"},
                "filters": [], "experiences": experiences, "searchTerm": term}}}
            try:
                data = post("https://api-higher.gs.com/gateway/api/v1/graphql", json=body,
                            headers={"Origin": "https://higher.gs.com", "Referer": "https://higher.gs.com/"}).json()
            except Exception:
                data = {}
            if ((data.get("data") or {}).get("roleSearch") or {}).get("items") is not None and not data.get("errors"):
                break
        for it in ((data.get("data") or {}).get("roleSearch") or {}).get("items") or []:
            rid = str(it.get("roleId", ""))
            loc = ", ".join(l.get("city") or "" for l in it.get("locations") or [] if l.get("primary"))
            jobs.append(job(f"{it.get('jobTitle')} ({it.get('corporateTitle')})",
                            f"https://higher.gs.com/roles/{rid.split('_')[0]}", rid, loc))
    return jobs


def a_janestreet(_key):
    data = get("https://www.janestreet.com/jobs/main.json").json()
    return [job(f"{j.get('position')} ({j.get('availability')})",
                f"https://www.janestreet.com/join-jane-street/position/{j.get('id')}/", j.get("id"), j.get("city"))
            for j in data]


ADAPTERS = {
    "goldman": a_goldman, "janestreet": a_janestreet,
    "workday": a_workday, "oracle": a_oracle, "greenhouse": a_greenhouse, "lever": a_lever,
    "ashby": a_ashby, "smartrecruiters": a_smartrecruiters, "workable": a_workable, "bamboo": a_bamboo,
    "breezy": a_breezy, "ukg": a_ukg, "adp": a_adp, "paylocity": a_paylocity, "icims": a_icims,
    "avature": a_avature, "oleeo": a_oleeo, "site": a_site,
}


def check_firm(firm):
    res = {"id": firm["id"], "name": firm["name"], "sources": [], "matches": []}
    for src in firm["sources"]:
        fn = ADAPTERS.get(src["kind"])
        entry = {"kind": src["kind"], "key": src["key"], "ok": False, "count": 0, "error": ""}
        if not fn:
            entry["error"] = "no adapter"
            res["sources"].append(entry)
            continue
        try:
            jobs = fn(src["key"])
            entry["ok"], entry["count"] = True, len(jobs)
            for j in jobs:
                if firm.get("region"):
                    j["region_hint"] = firm["region"]
                if j["title"] and wanted(j) and location_ok(j) and fresh(j.get("posted")):
                    j["key"] = f"{firm['id']}|{src['kind']}|{j['id'] if not j['id'].startswith('text:') else j['title'].lower()}"
                    res["matches"].append(j)
        except Exception as e:  # noqa: BLE001
            entry["error"] = f"{type(e).__name__}: {str(e)[:160]}"
        res["sources"].append(entry)
    uniq = {}
    for m in res["matches"]:
        uniq.setdefault(m["key"], m)
    res["matches"] = list(uniq.values())
    return res


# ---------------------------------------------------------------- alerts
def ntfy(topic, title, body, click=None, priority="default"):
    if not topic:
        return
    headers = {"Title": title.encode("utf-8"), "Priority": priority, "Tags": "briefcase"}
    if click:
        headers["Click"] = click
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), headers=headers, timeout=20)
    except Exception as e:  # noqa: BLE001
        print("ntfy failed:", e)


def github_issue(title, body):
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return
    owner = repo.split("/")[0]
    try:
        requests.post(f"https://api.github.com/repos/{repo}/issues",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"title": title, "body": body + f"\n\ncc @{owner}"}, timeout=20)
    except Exception as e:  # noqa: BLE001
        print("issue failed:", e)


def site_link(firm):
    """Best page for checking a firm by hand: its careers homepage, else its first job board."""
    if firm.get("careers_site"):
        return firm["careers_site"]
    for src in firm.get("sources", []):
        return board_url(src["kind"], src["key"])
    return ""


def why_unreadable(sources):
    if not sources:
        return "no job site in the config"
    errs = " ".join(x["error"] for x in sources)
    if "403" in errs or "429" in errs:
        return "site blocks automated checks"
    if "404" in errs:
        return "job-site link is broken or moved"
    if "401" in errs or "422" in errs:
        return "job system refused the request"
    if "Timeout" in errs:
        return "site timed out"
    if "SSLError" in errs or "ConnectionError" in errs:
        return "site couldn't be reached securely"
    return "no postings found (the page may load jobs in a way the watcher can't read)"


# ---------------------------------------------------------------- config
def load_firms():
    """config/firms.yaml -> firms with (kind, key) sources worked out from each address."""
    firms = []
    for e in yaml.safe_load(open(CONFIG)) or []:
        if e.get("watch") is False:
            continue
        homepage = (e.get("homepage") or "").strip()
        sources = []
        for url in e.get("career_sites") or []:
            c = classify(str(url).strip())
            if c and {"kind": c[0], "key": c[1]} not in sources:
                sources.append({"kind": c[0], "key": c[1]})
        if not sources and homepage and classify(homepage):
            c = classify(homepage)
            sources.append({"kind": c[0], "key": c[1]})
        firms.append({"id": str(e["id"]), "name": str(e.get("name") or e["id"]), "careers_site": homepage,
                      "categories": e.get("categories") or [], "sources": sources,
                      "region": str(e.get("region") or "")})
    return firms


# ---------------------------------------------------------------- main
def main():
    report_mode = "--report" in sys.argv
    flag = os.path.join(DATA, "quiet_next_run")
    quiet = "--quiet" in sys.argv or os.path.exists(flag)
    firms = load_firms()
    seen_path = os.path.join(DATA, "seen.json")
    first_run = not os.path.exists(seen_path)
    seen = {} if first_run else json.load(open(seen_path))
    t0 = time.time()
    # A different order each run, so that when Workday cuts a run short the same boards are not
    # always the ones left out.
    random.shuffle(firms)
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(check_firm, firms))
    results.sort(key=lambda r: r["name"].lower())
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    new = []
    for r in results:
        for m in r["matches"]:
            if m["key"] not in seen:
                seen[m["key"]] = {"firm": r["name"], "title": m["title"], "url": m["url"], "first_seen": now,
                                  "posted": m.get("posted"), "location": m.get("location") or "",
                                  "region": region(m), "kind": kind_of(m["title"], region(m))}
                new.append((r["name"], m))
            seen[m["key"]]["last_seen"] = now

    def age_label(m):
        if m.get("posted"):
            return "posted " + dt.date.fromisoformat(m["posted"]).strftime("%b %-d")
        return "first seen " + dt.date.fromisoformat(seen[m["key"]]["first_seen"][:10]).strftime("%b %-d")

    def still_fresh(m):
        if m.get("posted"):
            return fresh(m["posted"])
        return fresh(seen[m["key"]]["first_seen"][:10])

    def carried(r):
        """Postings matched in the last 4 days on a board that could not be read this run. Without
        them the list would lose a firm's postings every time its job site refuses a check."""
        failed = {x["kind"] for x in r["sources"] if not x["ok"]}
        if not failed:
            return []
        have = {m["key"] for m in r["matches"]}
        out = []
        for k, v in seen.items():
            parts = k.split("|", 2)
            if len(parts) < 3 or parts[0] != r["id"] or parts[1] not in failed or k in have:
                continue
            last = (v.get("last_seen") or v.get("first_seen") or "")[:10]
            if last and (TODAY - dt.date.fromisoformat(last)).days <= 4:
                out.append({"key": k, "title": v["title"], "url": v["url"], "posted": v.get("posted"),
                            "location": v.get("location") or ""})
        return out

    current = {}
    for r in results:
        keep = [m for m in r["matches"] + carried(r) if still_fresh(m)]
        if keep:
            current[r["name"]] = sorted(keep, key=lambda m: m.get("posted") or seen[m["key"]]["first_seen"][:10], reverse=True)
    total = sum(len(v) for v in current.values())
    with open(os.path.join(DATA, "open_now.md"), "w") as fh:
        fh.write(f"# Open right now: {total} postings at {len(current)} firms\n\n"
                 "Titles with 2027 or a full-time analyst sign, summer 2027 and summer 2028 analyst programs (tagged summer), "
                 "off-cycle and seasonal internships (tagged off-cycle), plus early-career analyst and associate roles in "
                 "AI, data centers, power and energy transition (tagged AI/energy infra), in the US, mainland China or Hong Kong "
                 "(postings with no location listed are included), posted in the last 14 days. Postings in Hong Kong and mainland "
                 "China are tagged with the place, and there graduate, trainee and campus schemes and internships with no season "
                 "in the title count too. Postings with no posting date count from the day the watcher first saw them. "
                 "Insight weeks, MBA and first-year programs and senior roles are left out. Refreshed on every check.\n\n")
        for f in sorted(current, key=str.lower):
            fh.write(f"## {f}\n" + "".join(
                f"- [{m['title']}]({m['url']}) · {age_label(m)}{' · AI/energy infra' if is_theme(m['title']) else ''}"
                f"{(' · ' + kind_of(m['title'], region(m))) if kind_of(m['title'], region(m)) else ''}"
                f"{(' · ' + region(m)) if region(m) else ''}\n"
                for m in current[f]) + "\n")

    topic = os.environ.get("NTFY_TOPIC", "")
    if quiet:
        print(f"Quiet run: recorded {len(new)} new matches without alerting.")
        if os.path.exists(flag):
            os.remove(flag)
    elif first_run:
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        groups = {}
        for f, m in new:
            groups.setdefault(f, []).append(m)
        link = f"https://github.com/{repo}/blob/main/data/open_now.md" if repo else "data/open_now.md"
        top = sorted(groups.items(), key=lambda x: -len(x[1]))
        github_issue(f"Job watcher is live: {len(new)} matching postings open right now",
                     f"Full list by firm: {link}\n\nFrom now on you'll only get alerts for new postings.\n\n"
                     + "\n".join(f"- **{f}**: {len(ms)}" for f, ms in top))
        ntfy(topic, "Job watcher is live",
             f"{len(new)} matching postings are open across {len(groups)} firms. Tap for the full list. "
             "From now on you'll get a push for each new one.", click=link)
    elif new:
        for firm, m in new[:25]:
            ntfy(topic, f"{firm}: new posting", m["title"], click=m["url"], priority="high")
        if len(new) > 25:
            ntfy(topic, "More new postings", f"{len(new) - 25} more. See the GitHub email.")
        github_issue(f"{len(new)} new posting(s): " + ", ".join(sorted({f for f, _ in new}))[:200],
                     "\n".join(f"- **{f}**: [{m['title']}]({m['url']})" for f, m in new))

    json.dump(seen, open(seen_path, "w"), indent=1, sort_keys=True)

    health = []
    for r in results:
        ok = any(s["ok"] for s in r["sources"])
        total = sum(s["count"] for s in r["sources"])
        health.append({"firm": r["name"], "id": r["id"], "readable": ok and total > 0, "postings_read": total,
                       "matches": len(r["matches"]), "sources": r["sources"],
                       "sample_matches": [m["title"] for m in r["matches"][:5]]})
    if report_mode or first_run:
        json.dump(health, open(os.path.join(DATA, "report.json"), "w"), indent=1)
    by_id = {f["id"]: f for f in firms}
    manual = sorted((h for h in health if not h["readable"]), key=lambda h: h["firm"].lower())
    with open(os.path.join(DATA, "open_now.md"), "a") as fh:
        fh.write(f"## Check these yourself: {len(manual)} firms the watcher can't read\n\n"
                 "Their job sites didn't return postings on this check, so new roles there won't trigger an alert. "
                 "Visit them directly.\n\n")
        for h in manual:
            link = site_link(by_id.get(h["id"], {}))
            shown = f"[careers site]({link})" if link else "no link in the config"
            fh.write(f"- **{h['firm']}** · {shown} · {why_unreadable(h['sources'])}\n")
    good = sum(1 for h in health if h["readable"])
    with open(os.path.join(DATA, "status.md"), "w") as fh:
        fh.write(f"Last run {now}. {good}/{len(health)} firms readable. "
                 f"{len(new)} new matches this run. Took {time.time() - t0:.0f}s.\n")
    print(open(os.path.join(DATA, "status.md")).read())


if __name__ == "__main__":
    main()
