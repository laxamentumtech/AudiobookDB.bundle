# -*- coding: utf-8 -*-
import json
from time import sleep
import time as time_mod

try:
    import urllib.parse as url_parse
except ImportError:  # pragma: no cover - python 2
    import urlparse as url_parse

try:
    from email.utils import parsedate_tz as parse_date_tz
except ImportError:  # pragma: no cover - very old py2 stdlib
    parse_date_tz = None

import calendar

from logging import Logging
from _version import version

# The Plex sandbox does not expose the ``bytes`` name and on Python 2
# ``str`` is bytes; resolve the types at import time.
try:
    BYTES_TYPE = bytes
except NameError:  # pragma: no cover - python 2 sandbox
    BYTES_TYPE = str

try:
    TEXT_TYPE = unicode
except NameError:  # pragma: no cover - python 3
    TEXT_TYPE = str

log = Logging()

# The documented API origin for external integrations (the apex host
# remains a compatibility alias); the CSRF prime must run on this host.
BASE_URL = 'https://api.audiobookdb.org/api'
USER_AGENT = 'AudiobookDB.bundle/' + version + \
    ' (+https://github.com/laxamentumtech/AudiobookDB.bundle)'

# Max total attempts for any call (including the first).
MAX_ATTEMPTS = 4
DEFAULT_RETRY_AFTER = 1
# Server-supplied Retry-After values are clamped to this upper bound.
MAX_RETRY_AFTER = 60
# Shortest free-text query the API accepts; the search builders and
# search() share this threshold so they cannot drift.
MIN_QUERY_LENGTH = 3

# ASIN lookup result categories. A confirmed catalog miss (404) is
# different from a lookup that could not be completed (transport, auth,
# throttling, server, or an unusable response).
LOOKUP_OK = 'ok'
LOOKUP_MISSING = 'missing'
LOOKUP_UNAVAILABLE = 'unavailable'
LOOKUP_AMBIGUOUS = 'ambiguous'
LOOKUP_REJECTED = 'rejected'

# A lookup that gets one of these statuses is definitive for that ID and
# must not consume the remaining retry budget.
ASIN_TERMINAL_STATUSES = (400, 401, 403, 404)

# Image fetches (fetch_bytes) are restricted to HTTPS on these hosts — the
# catalog's image CDN. URLs from the API are data, not instructions: anything
# else (http://, other hosts) is refused before the request is made.
ALLOWED_IMAGE_HOSTS = ('cdn.audiobookdb.org',)


def trusted_image_url(url):
    """
        True when the URL is HTTPS on an allowed image host. Unparseable
        URLs (None, bytes on py3, malformed) are rejected: urlparse raises
        for them and the exception is swallowed here.
    """
    try:
        parts = url_parse.urlparse(url)
    except (AttributeError, ValueError, TypeError):
        return False
    return parts.scheme == 'https' and \
        parts.netloc.lower() in ALLOWED_IMAGE_HOSTS


def decode(body):
    """
        Decodes a JSON body, returning None for malformed JSON and for
        JSON:API error envelopes ({"errors": [...]}).
    """
    if body is None:
        return None
    if isinstance(body, BYTES_TYPE):
        # Undecodable bytes are an unusable response, not a crash: a bad
        # UTF-8 body raises UnicodeDecodeError that would otherwise
        # escape make_request_status and abort the search/update.
        try:
            body = body.decode('utf-8')
        except ValueError:
            return None
    if not body:
        return None
    try:
        data = json.loads(body, encoding='utf-8')
    except (ValueError, AttributeError):
        return None
    if isinstance(data, dict) and 'errors' in data:
        return None
    return data


def retry_after_seconds(response):
    """
        Reads the Retry-After header in both valid forms — a delay-seconds
        integer and an HTTP-date (RFC 9110) — and returns how many seconds to
        wait, clamped to [0, MAX_RETRY_AFTER]. For an HTTP-date the delay is
        the time until that date (epoch - now), so a future date yields the
        server's requested interval. Negative or unparseable values fall back
        to DEFAULT_RETRY_AFTER.
    """
    try:
        headers_map = response.headers or {}
    except AttributeError:
        headers_map = {}
    raw = None
    for key in ('retry-after', 'Retry-After', 'RETRY-AFTER'):
        if key in headers_map:
            raw = headers_map[key]
            break
    if raw is None:
        return DEFAULT_RETRY_AFTER
    text = str(raw).strip()
    delay = None
    try:
        delay = int(text)
    except (ValueError, TypeError):
        # Second form: an HTTP-date, e.g. "Fri, 24 Oct 2026 08:12:00 GMT".
        if parse_date_tz is not None:
            try:
                parsed = parse_date_tz(text)
            except (TypeError, ValueError):
                parsed = None
            if parsed is not None:
                # parsed[0:9] is the (year..daylight) time tuple in GMT
                # (parsedate_tz normalizes the zone into the seconds);
                # timegm reads it as UTC, DST-safe.
                epoch = int(calendar.timegm(parsed[0:9])
                            - (parsed[9] or 0))
                delay = epoch - int(time_mod.time())
    if delay is None or delay < 0:
        delay = DEFAULT_RETRY_AFTER
    if delay > MAX_RETRY_AFTER:
        delay = MAX_RETRY_AFTER
    return delay


def request_with_retries(url, method=None, headers=None, data=None,
                         stop_on_status=()):
    """
        Makes an HTTP call, retrying on failure.

        A 429 sleeps Retry-After (default 1) seconds before the next attempt;
        any other non-2xx status or transport error also retries, except a
        status listed in stop_on_status, which returns immediately. Successful
        responses carry no added delay, and no sleep is performed after the
        final attempt.

        Returns (response, status) on the first 2xx. On failure returns
        (None, status), where status is the last HTTP status, 599 when the
        transport state is unknown, or None when no response was produced.
    """
    response = None
    last_status = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = None
        last_status = None
        try:
            response = HTTP.Request(
                url, method=method, headers=headers or {}, data=data,
                timeout=90
            )
        except Exception as error:
            log.error('API request failed (attempt %d): %s' % (attempt, url))
            # An eager transport raises its coded HTTPError in flight, so
            # there is no response object to read. Recover the status from
            # the exception so a definitive code (e.g. a confirmed 404)
            # is classified by stop_on_status instead of being retried and
            # reported as an unknown transport failure.
            status = http_error_code(error)
            if status is not None:
                last_status = status
                if status in stop_on_status:
                    return (None, status)
                if attempt < MAX_ATTEMPTS:
                    sleep(DEFAULT_RETRY_AFTER)
                continue

        if response is None:
            if attempt < MAX_ATTEMPTS:
                sleep(DEFAULT_RETRY_AFTER)
            continue

        # The status check loads the body exactly once on the lazy
        # transport; the result is decoded by the caller from the
        # same response object.
        status, body = resolve_response_status(response)
        if status is None and body is not None:
            # Lazy transport 2xx: no .status attribute, body loaded.
            return (response, 200)
        if status is None:
            # Lazy transport body load that raised no coded HTTPError:
            # treat as a transport failure.
            log.error('API status unknown (attempt %d): %s' % (
                attempt, url))
            status = 599
        last_status = status
        if 200 <= status < 300:
            return (response, status)
        if status in stop_on_status:
            return (None, status)

        if status == 429:
            # The lazy transport answers a headers-only read with a HEAD
            # request (RuntimeError) until the body is loaded; load it
            # first. A coded HTTPError here is the same 429 the status
            # resolve already saw — never let it mask it.
            try:
                load_response_body(response)
            except Exception:
                pass
            retry_after = retry_after_seconds(response)
            log.warn('API rate limited, retrying in %d seconds: %s' % (
                retry_after, url))
        else:
            log.error('API status %s (attempt %d): %s' % (
                status, attempt, url))
            retry_after = DEFAULT_RETRY_AFTER
        if attempt < MAX_ATTEMPTS:
            sleep(retry_after)

    return (None, last_status)


def make_request(url):
    """
        GETs a URL and returns the decoded JSON object, or None on any
        failure (non-2xx, malformed JSON, JSON:API error envelope).

        The API key is attached per-request — only this,
        make_request_status(), and post_json() ever send it, and only to
        the trusted API origin.
    """
    data, status = make_request_status(url)
    return data


def make_request_status(url, stop_on_status=()):
    """
        GETs a URL and returns (decoded JSON or None, final status).

        stop_on_status ends the retry loop for a definitive status such as
        a confirmed 404. A 2xx whose body is malformed or an error envelope
        returns (None, 200); callers treat that as an unusable response.
    """
    key = api_key()
    headers = {'X-API-Key': key} if key != 'anonymous' else {}
    response, status = request_with_retries(
        url, headers=headers, stop_on_status=stop_on_status)
    if response is None:
        return (None, status)
    return (decode(str(response)), status)


# Image redirects are followed by fetch_bytes() hop by hop, with the
# allowlist re-checked at every hop; a 3xx chain longer than this many
# hops is rejected outright.
MAX_IMAGE_REDIRECTS = 3


def location_header(response):
    """
        Returns the response's Location header value (case-insensitive
        keys), or None when absent.
    """
    # The framework's HTTPHeaderProxy supports indexing and iteration
    # (lower-cased keys) but no .get(); dict-like shims keep .get().
    try:
        headers_map = response.headers
    except Exception:
        headers_map = None
    if headers_map is None:
        return None
    try:
        for key in ('location', 'Location', 'LOCATION'):
            if headers_map.get(key):
                return headers_map[key]
        return None
    except AttributeError:
        for key in headers_map:
            if str(key).lower() == 'location':
                return headers_map[key]
        return None


def fetch_bytes(url):
    """
        GETs a URL and returns the raw response body (bytes), for images.

        The URL comes from catalog data, so it is validated first: only HTTPS
        URLs on the trusted image hosts (ALLOWED_IMAGE_HOSTS) are fetched.
        3xx responses are followed hop by hop here (not by the transport):
        every Location is resolved against the current URL and re-checked
        against the allowlist, and chains longer than MAX_IMAGE_REDIRECTS
        hops are rejected. Raises IOError for an untrusted URL, a redirect
        to an untrusted URL, a redirect loop, or a non-2xx response.

        Residual platform limitation: Plex's HTTP.Request has no option to
        disable redirect following, and on some transports the 3xx hop is
        consumed inside the transport — the final 2xx then arrives without a
        Location header, so the hop-by-hop check cannot see that redirect.
        The initial URL is always pre-validated, and any redirect the
        transport surfaces is enforced here.
    """
    if not trusted_image_url(url):
        raise IOError('Untrusted image URL: ' + str(url))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        hops = 0
        while True:
            response = None
            try:
                response = HTTP.Request(
                    url, method='GET', headers={}, timeout=90
                )
            except Exception:
                log.error('Image request failed (attempt %d): %s'
                          % (attempt, url))
                response = None
            if response is None:
                break
            status, body = resolve_response_status(response)
            if status is None and body is not None:
                # Lazy transport 2xx: no .status attribute, body loaded.
                status = 200
            if status is None:
                log.error('Image status unknown: %s' % url)
                break
            if 200 <= status < 300:
                # str() yields the raw body: py2 bytes (images) must stay
                # bytes; a py3 str body is re-encoded. Never UTF-8-encode
                # image bytes.
                body = str(response)
                try:
                    text_type = unicode
                except NameError:
                    text_type = str
                if isinstance(body, text_type):
                    body = body.encode('utf-8')
                return body
            if 300 <= status < 400:
                if hops >= MAX_IMAGE_REDIRECTS:
                    raise IOError('Too many redirects: ' + str(url))
                # Same lazy-transport contract as the 429 path: a
                # headers-only read before the body loads raises
                # RuntimeError, so load the body first; a coded
                # HTTPError carries the same 3xx already resolved.
                try:
                    load_response_body(response)
                except Exception:
                    pass
                target = location_header(response)
                if not target:
                    raise IOError('Redirect without Location: ' + url)
                target = url_parse.urljoin(url, str(target))
                if not trusted_image_url(target):
                    raise IOError('Redirect to untrusted image URL: '
                                  + target)
                url = target
                hops += 1
                continue
            log.error('Image status %s (attempt %d): %s'
                      % (status, attempt, url))
            break
        if attempt < MAX_ATTEMPTS:
            sleep(DEFAULT_RETRY_AFTER)
    raise IOError('Failed to fetch: ' + url)


def post_json(path, body):
    """
        POSTs a JSON body to BASE_URL + path. Returns the decoded JSON
        object, or None on any failure.
    """
    url = BASE_URL + path
    headers = {
        'Content-Type': 'application/json',
        'User-Agent': USER_AGENT,
        'X-API-Key': api_key(),
    }
    response, status = request_with_retries(
        url, method='POST', headers=headers,
        data=json.dumps(body, ensure_ascii=True)
    )
    if response is None:
        return None
    return decode(str(response))


def api_key():
    """
        Reads the API key from Prefs['api_key'] ('anonymous' when unset).

        The key is attached per-request to calls on the trusted API origin
        only; it is never a global HTTP.Headers default, so image downloads
        and off-origin requests never see it.
    """
    try:
        key = Prefs['api_key']
    except (AttributeError, KeyError):
        return 'anonymous'
    return key or 'anonymous'


def resolve_asin_book(asin):
    """
        Resolves an Audible ASIN to a Book via
        /audiobooks/external/audible/{asin}.

        Returns (book, matchedReleaseId-or-None, status). status is
        LOOKUP_OK, LOOKUP_MISSING for a confirmed 404, or
        LOOKUP_UNAVAILABLE for transport, auth, throttling, server, or an
        unusable response.
    """
    data, status = make_request_status(
        '%s/audiobooks/external/audible/%s' % (BASE_URL, asin),
        ASIN_TERMINAL_STATUSES)
    if status == 404:
        log.info('ASIN %s not in AudiobookDB catalog' % asin)
        return (None, None, LOOKUP_MISSING)
    if status != 200:
        log.warn('ASIN %s lookup unavailable (status %s)' % (
            asin, status))
        return (None, None, LOOKUP_UNAVAILABLE)
    book_id = data.get('id') if isinstance(data, dict) else None
    if not isinstance(book_id, TEXT_TYPE) or not book_id:
        log.warn('ASIN %s lookup returned an unusable response' % asin)
        return (None, None, LOOKUP_UNAVAILABLE)
    matched_release_id = data.get('matchedReleaseId')
    if matched_release_id is not None and (
            not isinstance(matched_release_id, TEXT_TYPE)):
        log.warn('ASIN %s lookup returned an unusable response' % asin)
        return (None, None, LOOKUP_UNAVAILABLE)
    return (data, matched_release_id, LOOKUP_OK)


def resolve_asin_person(asin):
    """
        Resolves an Audible author ASIN to Person hits via
        /people?external=Audible:{asin}&take=2.

        Returns (hits, status). status is LOOKUP_OK when hits is non-empty,
        LOOKUP_MISSING for a confirmed 404 or empty list, and
        LOOKUP_UNAVAILABLE for transport, auth, throttling, server, or an
        unusable response.
    """
    data, status = make_request_status(
        '%s/people?external=Audible%%3A%s&take=2' % (BASE_URL, asin),
        ASIN_TERMINAL_STATUSES)
    if status == 404:
        return ([], LOOKUP_MISSING)
    if status != 200:
        log.warn('ASIN %s people lookup unavailable (status %s)' % (
            asin, status))
        return ([], LOOKUP_UNAVAILABLE)
    if not isinstance(data, list):
        log.warn('ASIN %s people lookup returned an unusable response'
                 % asin)
        return ([], LOOKUP_UNAVAILABLE)
    if not data:
        return ([], LOOKUP_MISSING)
    for hit in data:
        if not isinstance(hit, dict) \
                or not isinstance(hit.get('id'), TEXT_TYPE) \
                or not hit.get('id'):
            # A hit without a usable id cannot be detail-fetched. Reject
            # the whole response rather than drop the entry: silently
            # dropping it could turn an ambiguous response into a
            # singleton that auto-matches.
            log.warn('ASIN %s people lookup returned an unusable response'
                     % asin)
            return ([], LOOKUP_UNAVAILABLE)
    return (data, LOOKUP_OK)


def get_book(book_id, include=None):
    """
        GETs /books/{id}; include appends ?include=<value>.
        Returns the decoded object or None on failure.
    """
    url = '%s/books/%s' % (BASE_URL, book_id)
    if include:
        url += '?include=' + include
    return make_request(url)


def get_release(release_id):
    """
        GETs /releases/{id}. Returns the decoded object or None on failure.
    """
    return make_request('%s/releases/%s' % (BASE_URL, release_id))


def get_person(person_id):
    """
        GETs /people/{id}. Returns the decoded object or None on failure.
    """
    return make_request('%s/people/%s' % (BASE_URL, person_id))


def get_person_status(person_id):
    """
        GETs /people/{id} and returns (decoded object or None, final
        status), so a caller can tell a confirmed 404 from an unavailable
        lookup (transport, server, or an unusable response).
    """
    data, status = make_request_status(
        '%s/people/%s' % (BASE_URL, person_id), ASIN_TERMINAL_STATUSES)
    if status != 200:
        return (None, status)
    person_id_value = data.get('id') if isinstance(data, dict) else None
    external = data.get('external') if isinstance(data, dict) else None
    if not isinstance(person_id_value, TEXT_TYPE) or not person_id_value:
        return (None, status)
    if external is not None:
        if not isinstance(external, list):
            return (None, status)
        for item in external:
            if not isinstance(item, dict):
                return (None, status)
            category = item.get('category')
            if category is not None and not isinstance(category, dict):
                return (None, status)
    return (data, status)


def http_error_code(error):
    """
        The numeric code of a transport HTTP error, or None when the
        exception carries no code.
    """
    try:
        return error.code
    except AttributeError:
        return None


class CodedHTTPError(object):
    """
        A transport HTTP failure that carries a status code but no response
        object. An eager transport raises its coded HTTPError while the
        request is in flight, so there is no response to return; this
        sentinel carries the code so the caller can still observe the
        status (and re-prime on a 403).
    """

    def __init__(self, status):
        self.status = status
        self.body = ''


def coded_http_error_response(error):
    """
        A ``CodedHTTPError`` carrying the exception's status code, or None
        when the exception carries no code.
    """
    code = http_error_code(error)
    if code is None:
        return None
    return CodedHTTPError(code)


def load_response_body(response):
    """
        Loads the response body (Plex's lazy transport loads it on first
        read) and returns it; the transport's HTTPError propagates on a
        non-2xx load.
    """
    return str(response)


def resolve_response_status(response):
    """
        The response's effective status: the .status attribute when the
        transport exposes it, otherwise the HTTPError code a non-2xx
        body load raises (the lazy path reads the body exactly once and
        returns it alongside the status for the caller to decode).
        Returns (status, body-or-None); status is None when the lazy
        body load succeeded without a .status attribute (treat as 200).
    """
    try:
        return response.status, None
    except AttributeError:
        pass
    try:
        body = str(response)
    except Exception as error:
        code = http_error_code(error)
        if code is not None:
            return code, None
        return None, None
    return None, body


def has_api_key():
    """
        True when a real API key is configured; such requests bypass CSRF
        validation upstream, so the anonymous handshake is skipped.
    """
    return api_key() != 'anonymous'


# Prime URL for the anonymous CSRF handshake: the documented
# /stats endpoint, same origin as the search POST. The upstream sets the
# host-scoped csrf_token cookie on every GET, so only the Set-Cookie
# header matters, not the response status.
CSRF_PRIME_URL = BASE_URL + '/stats'

# Process-lifetime cache of the csrf_token value. A per-call handshake would
# prime on every search and burn rate budget; the token is re-primed at
# most once, and only after the server rejects it with a 403.
csrf_token_cached = None
# Bumped on every re-prime: the prime GET is cached by URL in the transport,
# so a stale token must not be read from a cached prime response.
csrf_prime_count = 0


def csrf_cookie_value(response):
    """
        Extracts the csrf_token value from a response's Set-Cookie header
        (case-insensitive key), or None when absent or malformed.

        The header line is "csrf_token=<value>; Path=/; ..." — the value is
        the first ';'-separated segment. A comma fallback covers transports
        that join multiple Set-Cookie values into one header line.
    """
    # The framework's HTTPHeaderProxy supports indexing and iteration
    # (lower-cased keys) but no .get(); dict-like shims keep .get().
    try:
        headers_map = response.headers
    except Exception:
        headers_map = None
    raw = None
    if headers_map is not None:
        try:
            raw = headers_map.get('set-cookie')
        except AttributeError:
            for key in headers_map:
                if str(key).lower() == 'set-cookie':
                    raw = headers_map[key]
                    break
    if not raw:
        return None
    for separator in (';', ','):
        for part in str(raw).split(separator):
            part = part.strip()
            if part.startswith('csrf_token='):
                value = part[len('csrf_token='):]
                if value:
                    return value
    return None


def jar_csrf_token():
    """
        The csrf_token value Plex's cookie jar already holds for the API
        origin, or None. After the first prime the jar presents the
        cookie on later requests, so upstream stops re-setting it — the
        jar, not the Set-Cookie header, is the source of truth for a
        re-prime.
    """
    try:
        cookies = HTTP.CookiesForURL(BASE_URL)
    except Exception:
        return None
    if not cookies:
        return None
    for cookie in cookies:
        try:
            name = cookie.get('name')
        except AttributeError:
            # The framework's CookieObject exposes attributes, not .get().
            name = cookie.name
        if name != 'csrf_token':
            continue
        try:
            value = cookie.get('value')
        except AttributeError:
            # The framework's CookieObject exposes attributes, not .get().
            value = cookie.value
        if value:
            return value
    return None


def csrf_prime():
    """
        GETs the same-origin prime URL (single attempt — a failed handshake
        must stop, not retry) and returns the csrf_token value from the
        response's Set-Cookie header, falling back to the cookie jar (a
        re-prime carries the jar-held cookie, so upstream sets a fresh
        one only when the jar is empty), or None on any failure.

        The body is loaded first: the framework's lazy transport would
        otherwise answer a headers-only read with a HEAD request to a
        GET-only endpoint. Each prime appends a one-off query param so
        the transport's GET cache cannot serve a previous prime
        response (its cookie is the stale one this re-prime exists to
        replace).
    """
    global csrf_prime_count
    csrf_prime_count += 1
    url = CSRF_PRIME_URL + '?csrf=1&nonce=%d' % csrf_prime_count
    try:
        response = HTTP.Request(
            url, method='GET',
            headers={'User-Agent': USER_AGENT}, timeout=90
        )
        load_response_body(response)
    except Exception:
        log.error('CSRF prime request failed')
        return None
    token = csrf_cookie_value(response)
    if not token:
        token = jar_csrf_token()
    if not token:
        log.error('CSRF prime returned no csrf_token cookie')
    return token


def csrf_token():
    """
        Returns the cached csrf token, priming once on first use.
    """
    global csrf_token_cached
    if csrf_token_cached:
        return csrf_token_cached
    csrf_token_cached = csrf_prime()
    return csrf_token_cached


def csrf_invalidate():
    """
        Drops the cached csrf token so the next use re-primes.
    """
    global csrf_token_cached
    csrf_token_cached = None


def search_post_anonymous(body):
    """
        Single anonymous POST of /search carrying the double-submit CSRF
        token: its value in X-CSRF-Token and the matching Cookie header.
        No X-API-Key — the literal 'anonymous' is not a valid key and the
        handshake is what authorizes the request. Returns the raw response,
        or None on transport failure.
    """
    token = csrf_token()
    if not token:
        return None
    headers = {
        'Content-Type': 'application/json',
        'User-Agent': USER_AGENT,
        'X-CSRF-Token': token,
        'Cookie': 'csrf_token=' + token,
    }
    try:
        return HTTP.Request(
            BASE_URL + '/search', method='POST', headers=headers,
            data=json.dumps(body, ensure_ascii=True), timeout=90
        )
    except Exception as error:
        # An eager transport raises its coded HTTPError while the request
        # is in flight, so there is no response to return. Surface the
        # code as a sentinel so the caller can still observe the status
        # (and re-prime on a 403).
        sentinel = coded_http_error_response(error)
        if sentinel is not None:
            return sentinel
        log.error('Search request failed')
        return None


def search(q, type_, filters=None, include_fields=None):
    """
        POSTs /search with body {'q': q, 'type': type_} plus 'filters' and
        'includeFields' when given. Returns the hit array, [] for a
        successful empty result, and None on any HTTP, handshake, or
        response failure. A query shorter than 3 characters with no
        filters returns [] without a request (the API 400s on short q).

        Anonymous callers handshake first: a same-origin GET primes the
        host-scoped csrf_token cookie and the POST sends its value in
        X-CSRF-Token plus the matching Cookie header (double submit). The
        token is cached per process; after a 403 it is re-primed and the
        POST retried exactly once, and every other failure stops without
        repeating the request. A configured API key bypasses CSRF upstream
        and skips the handshake entirely.
    """
    body = {'type': type_}
    if q:
        if len(q) < MIN_QUERY_LENGTH and not filters:
            # The API 400s on short q; skip the request entirely.
            return []
        body['q'] = q
    else:
        if not filters:
            return []
    if filters:
        body['filters'] = filters
    if include_fields:
        # A list/tuple of exact index field names, or a comma-separated
        # string (the wire form of the same parameter).
        if not isinstance(include_fields, (list, tuple)):
            include_fields = str(include_fields).split(',')
        fields = []
        for field in include_fields:
            field = str(field).strip()
            if field:
                fields.append(field)
        if fields:
            body['includeFields'] = fields

    if has_api_key():
        data = post_json('/search', body)
        if not isinstance(data, list):
            return None
        return data

    try:
        response = search_post_anonymous(body)
        if response is None:
            return None
        status, fetched_body = resolve_response_status(response)
        if status is None:
            # Lazy transport 2xx: no .status attribute, body loaded.
            status = 200
        if status == 403:
            # Stale/rotated token: re-prime once and retry once.
            csrf_invalidate()
            response = search_post_anonymous(body)
            if response is None:
                return None
            status, fetched_body = resolve_response_status(response)
            if status is None:
                status = 200
        if not 200 <= status < 300:
            log.error('Search status %s (anonymous)' % status)
            return None
        data = decode(fetched_body if fetched_body is not None
                      else load_response_body(response))
    except Exception:
        log.error('Search request failed (anonymous)')
        return None
    if not isinstance(data, list):
        return None
    return data


def get_ratings(book_id):
    """
        GETs /items/book/{id}/ratings. Returns the chips list, [] on failure.
    """
    data = make_request(
        '%s/items/book/%s/ratings' % (BASE_URL, book_id))
    if not isinstance(data, dict):
        return []
    chips = data.get('chips')
    if not isinstance(chips, list):
        return []
    return chips
