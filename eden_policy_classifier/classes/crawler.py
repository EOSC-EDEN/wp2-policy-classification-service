import json
import re
from urllib.parse import urljoin, urlparse, parse_qs, unquote
import aiohttp
import asyncio
import random
from bs4 import BeautifulSoup
import nltk
from eden_policy_classifier.classes.detector import PolicyDetector

from tldextract import extract
from is_antibot import is_antibot

# HTTP status codes typically returned by WAF / antibot systems.
# archive.org is tried for these codes even if is_antibot detects nothing.
ANTIBOT_STATUS = {401, 403, 406, 429, 503, 999}

# is_antibot also reports pages that merely embed a protection (e.g. reCAPTCHA in a
# contact form). A 200 page therefore only counts as blocked if it additionally has
# hardly any visible text, like a challenge page.
CHALLENGE_MAX_TEXT_CHARS = 1500

WAYBACK_PREFIX = "https://web.archive.org/web/"

# Links in Wayback pages are rewritten, e.g.
#   /web/20240101120000/https://example.org/privacy
#   https://web.archive.org/web/20240101120000im_/https://example.org/logo.png
# -> extract the original URL again
WAYBACK_LINK_RE = re.compile(
    r"^(?:https?:)?(?://web\.archive\.org)?/web/\d{1,14}[a-z_]*/(.+)$", re.I
)
WAYBACK_TOOLBAR_RE = re.compile(
    r"<!--\s*BEGIN WAYBACK TOOLBAR INSERT\s*-->.*?<!--\s*END WAYBACK TOOLBAR INSERT\s*-->",
    re.S | re.I,
)


class PolicyCrawler:
    def __init__(self, reopuri, depth=1, concurrency=5,
                 use_wayback=True, wayback_on_error=True, wayback_concurrency=2,
                 policy_classifier=None):
        self.IGNORE_DOMAIN = ["creativecommons.org"]
        self.reopuri = reopuri
        self.reopuri = self._normalize_url(self.reopuri)
        self.repo_links = {}
        self.policy_links = {}
        self.visited = {self.reopuri}  # initial set
        self.sem = asyncio.Semaphore(concurrency)
        self.depth = depth

        # Wayback fallback
        self.use_wayback = use_wayback
        self.wayback_on_error = wayback_on_error  # also on timeouts / connection errors
        self.wayback_sem = asyncio.Semaphore(wayback_concurrency)  # archive.org rate-limits quickly

        self.stemmer = nltk.stem.SnowballStemmer('english')

        # PolicyDetector is expensive (spaCy en_core_web_lg + PTV download) ->
        # create it once and reuse it for all repositories
        self.policy_classifier = policy_classifier or PolicyDetector()

        self.policy_terms = [
            'act', 'agreement', 'charter', 'code', 'condition', 'constitution',
            'contract', 'declaration', 'directive', 'guide', 'guideline',
            'licence', 'license', 'manual', 'note', 'notice', 'plan', 'policy',
            'principle', 'regulation', 'rule', 'statement', 'statute',
            'strategy', 'term'
        ]
        # some additional terms typically used to indicate terms, policies etc
        self.policy_terms.extend([
            'information', 'intellectual', 'legal', 'liability', 'moderation',
            'permission', 'personal', 'privacy', 'prohibited', 'property',
            'restriction', 'right', 'security', 'share', 'tos', 'tracking',
            'transparency', 'use',
        ])
        self.policy_stems = [self.stemmer.stem(t) for t in self.policy_terms]

    def _normalize_url(self, link: str, base: str = None, filter_query=True):
        """
        Safely completes a relative URL against a base page URL and removes e.g. trailing slashes
        """
        if not link or not isinstance(link, str):
            return None  # skip empty hrefs
        # ignore javascript links or mailto links
        link = link.strip()
        if link.lower().startswith(("javascript:", "mailto:")):
            return None
        # map links from Wayback snapshots back to the original URL
        wb = WAYBACK_LINK_RE.match(link)
        if wb:
            link = wb.group(1)
            if link.startswith("http:/") and not link.startswith("http://"):
                link = "http://" + link[len("http:/"):]
            elif link.startswith("https:/") and not link.startswith("https://"):
                link = "https://" + link[len("https:/"):]
        # resolve relative links against the page they appear on
        normalized_url = urljoin(base or self.reopuri, link)
        parsed = urlparse(normalized_url)
        normalized = parsed._replace(fragment="", query="")
        normalized_url = normalized.geturl().rstrip("/")
        params = parse_qs(parsed.query, keep_blank_values=True)
        if filter_query and ('q' in params or 'query' in params):
            return None
        if not parsed.scheme or not parsed.netloc:
            return None
        return normalized_url

    def _url_to_string(self, url: str):
        # returns a string which consists of word-like entities extracted from a URL
        url = unquote(url)
        url = re.sub(r"[^A-Za-z]+", " ", url)
        url = re.sub(r'([A-Z])', r' \1', url)
        url = re.sub(r"\b\w{1,3}\b", " ", url)
        url = re.sub(r'\s+', r' ', url)
        url = url.replace('https ', '').replace('http ', '')
        return url.lower()

    def _contains_policy_term(self, string: str):
        for word in string.split():
            if self.stemmer.stem(word) in self.policy_stems:
                return True
        return False

    # ------------------------------------------------------------------ #
    # Fetching with antibot detection and Wayback fallback
    # ------------------------------------------------------------------ #

    @staticmethod
    def _response_headers(response):
        # is_antibot expects lowercase header names and all Set-Cookie values
        headers = {k.lower(): v for k, v in response.headers.items()}
        headers["set-cookie"] = response.headers.getall("Set-Cookie", [])
        return headers

    @staticmethod
    def _visible_text_length(html: str) -> int:
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        return len(" ".join(soup.get_text(" ").split()))

    async def _fetch_html(self, session, url, timeout=10):
        """
        Fetches a page live. If it is blocked by antibot measures,
        the latest copy is fetched from the Wayback Machine instead.
        Returns (html, source, fetched_url) or (None, None, None);
        source is "live" or "wayback".
        """
        blocked = False
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
                ctype = response.headers.get("content-type", "")
                status = response.status
                body = await response.text(errors="replace")
                result = is_antibot(
                    headers=self._response_headers(response),
                    html=body,
                    url=str(response.url),  # after redirects, e.g. to a captcha URL
                    status_code=status,
                )

                if 200 <= status < 300:
                    if "text/html" not in ctype:
                        return None, None, None
                    if not (result.detected
                            and self._visible_text_length(body) < CHALLENGE_MAX_TEXT_CHARS):
                        return body, "live", url
                    blocked = True
                    print(f"Antibot challenge ({result.provider}, {result.detection}): {url}")
                elif result.detected or status in ANTIBOT_STATUS:
                    blocked = True
                    print(f"Blocked ({status}, {result.provider or 'unknown'}): {url}")
                else:
                    return None, None, None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            print(f"Error fetching {url}: {e!r}")
            blocked = self.wayback_on_error

        if blocked and self.use_wayback:
            return await self._fetch_from_wayback(session, url)
        return None, None, None

    async def _fetch_from_wayback(self, session, url, timeout=30):
        """
        Requests https://web.archive.org/web/<url>. archive.org redirects to the
        latest snapshot; fetched_url is the snapshot URL after the redirect.
        """
        async with self.wayback_sem:
            await asyncio.sleep(random.uniform(1.0, 2.0))  # don't overload archive.org
            try:
                wayback_url = f"{WAYBACK_PREFIX}{url}"
                async with session.get(wayback_url,
                                       timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                    if r.status != 200:
                        print(f"No Wayback snapshot for {url} ({r.status})")
                        return None, None, None
                    if "text/html" not in r.headers.get("content-type", ""):
                        return None, None, None
                    html = await r.text(errors="replace")
                    snapshot_url = str(r.url)

                # the injected Wayback toolbar contains its own text -> remove it
                # so it is not classified as well
                html = WAYBACK_TOOLBAR_RE.sub("", html)

                print(f"Using Wayback snapshot for {url}: {snapshot_url}")
                return html, "wayback", snapshot_url

            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                print(f"Wayback error for {url}: {e!r}")
                return None, None, None

    # ------------------------------------------------------------------ #

    async def classify(self):
        for found_policy_url, policy_page in self.policy_links.items():
            classified_policy = self.policy_classifier.classify(
                str(policy_page.get("page_content")) + '. ' + policy_page.get("link_text"))
            for cat, match in classified_policy.items():
                for t in match.get("entities", {}):
                    print(found_policy_url, cat, t.get("term"), f"[{policy_page.get('source')}]")

    async def crawl(self):
        self.repo_html = None
        timeout = aiohttp.ClientTimeout(total=30)

        async with aiohttp.ClientSession(
                headers={"User-Agent": "PolicyCrawler/1.0"},
                timeout=timeout
        ) as session:
            html, source, fetched_url = await self._fetch_html(session, self.reopuri, timeout=30)
            if not html:
                print(f"Crawling failed: {self.reopuri}")
                return
            self.repo_html = html
            self.repo_source = source

            await self._crawl_page(session, self.reopuri, self.repo_html, self.depth)
            await self.classify()

    async def _crawl_page(self, session, url, html, level):
        soup = BeautifulSoup(html, "html.parser")
        tasks = []
        for a_href in soup.find_all("a", href=True):
            # url is always the original URL (also for Wayback content),
            # so relative links are resolved correctly
            link_url = self._normalize_url(a_href["href"], base=url)
            link_text = a_href.text.strip()
            if not link_url or 'http' not in link_url:
                continue
            link_domain = extract(link_url).domain
            if link_url in self.visited or link_domain in self.IGNORE_DOMAIN:
                continue
            self.visited.add(link_url)
            self.repo_links[link_url] = link_text
            # check if other policy like links exist in policy like web pages
            is_policy_like = (
                    self._contains_policy_term(self._url_to_string(link_url)) or
                    self._contains_policy_term(link_text.lower())
            )

            if level > 0 and is_policy_like:
                tasks.append(
                    self._fetch_and_crawl(session, link_url, level - 1, link_text)
                )
        if tasks:
            await asyncio.gather(*tasks)

    async def _fetch_and_crawl(self, session, url, level, link_text=""):
        async with self.sem:
            await asyncio.sleep(random.uniform(0.3, 1.2))
            html, source, fetched_url = await self._fetch_html(session, url, timeout=10)

        if not html:
            return

        self.policy_links[url] = {
            "link_text": link_text,
            "page_content": html,
            "source": source,            # "live" or "wayback"
            "fetched_url": fetched_url,  # snapshot URL for Wayback content
        }

        await self._crawl_page(session, url, html, level)