"""Suche nach einem Begriff in Konfigurationen und Build-Logs, benutzt von find_items (bos_list.py).

Jenkins hat keine Volltextsuche. Das Werkzeug liest die Konfiguration und das neueste Log jedes Jobs, mit einem
genannten Job die Logs aller aufbewahrten Builds, neueste zuerst. LibreChat bricht einen Aufruf nach 60 s ab.
"""
from concurrent.futures import ThreadPoolExecutor
import codecs
import datetime
import re
import time
import zoneinfo

from mcp_jenkins.jenkins import rest_endpoint

SECONDS = 45
TIMEOUT = 30
WORKERS = 2
CHUNK = 1024 * 1024
OVERLAP = 4000
NEAR_CHARS = 500
CONTEXT = 120
MAX_HITS = 100
MAX_LISTED = 30
FOLDER_DEPTH = 10
ZONE = zoneinfo.ZoneInfo('Europe/Berlin')
WORD = re.compile(r'[^\W_]+(?:\.[^\W_]+)*')
VERSION = re.compile(r'[vV]?(\d+(?:\.\d+)+)')
# Konfigurationen und Logs enthalten Zugangsdaten im Klartext; sie gehoeren nicht in eine Textstelle.
SECRETS = (
    re.compile(r'(?i)([\w.-]*(?:passw(?:or)?d|passwort|pwd|secret|token|api[_-]?key|credential)[\w.-]*'
               r'(?:</name>[\s\S]{0,200}?<(?:defaultValue|value)>|["\']?\s*[=:>]\s*["\']?))'
               r'(?:(?<=>)[^<\n]+|(?<=")[^"\n]+|(?<=\')[^\'\n]+|[^\s"\'<]+)'),
    re.compile(r'(?i)(--?(?:password|passwd|pwd|pass|token|secret)\s+|\bauthorization:\s*(?:basic|bearer)\s+)\S+'),
    re.compile(r'(://[^/\s:@]+:)[^/\s@]+(?=@)'),
)


class Term:
    """Ein Begriff: ganz (Trennzeichen gleich) oder, mit Version, Name und Version hoechstens NEAR_CHARS entfernt."""

    def __init__(self, term: str) -> None:
        words = WORD.findall(term)
        if not words:
            raise ValueError('term holds no words')
        self.needles = [(m[1] if (m := VERSION.fullmatch(w)) else w).lower() for w in words]
        self.whole = self._regex(words)
        names = [w for w in words if not VERSION.fullmatch(w)]
        versions = [VERSION.fullmatch(w)[1] for w in words if VERSION.fullmatch(w)]
        self.parts = [self._regex(names), *map(self._version, versions)] if names and versions else []

    @staticmethod
    def _version(version: str) -> re.Pattern[str]:
        return re.compile(r'(?<![\d.])' + re.escape(version) + r'(?!\d|\.\d)')

    @staticmethod
    def _regex(words: list[str]) -> re.Pattern[str]:
        end = r'(?!\d|\.\d)' if words[-1][-1].isdigit() else r'(?![^\W_])'
        return re.compile(r'(?<![^\W_])' + r'[\s_/:-]+'.join(map(re.escape, words)) + end, re.IGNORECASE)

    def find(self, text: str) -> tuple[str, int, int] | None:
        low = text.lower()
        if not all(needle in low for needle in self.needles):
            return None
        if match := self.whole.search(text):
            return 'whole', match.start(), match.end()
        best = None
        last: dict[int, tuple[int, int]] = {}
        for start, end, i in sorted((m.start(), m.end(), i) for i, p in enumerate(self.parts) for m in p.finditer(text)):
            last[i] = (start, end)
            if len(last) == len(self.parts):
                left = min(s for s, _ in last.values())
                right = max(e for _, e in last.values())
                if right - left <= NEAR_CHARS and (best is None or right - left < best[2] - best[1]):
                    best = ('near', left, right)
        return best


def passage(text: str, start: int, end: int) -> str:
    left, right = max(0, start - CONTEXT), min(len(text), end + CONTEXT)
    # Zugangsdaten mit weiterer Umgebung ersetzen, damit ein angeschnittener Name nicht seinen Wert stehen laesst
    outer = max(0, left - 300)
    before, inside, after = text[outer:left], text[left:right], text[right:right + 300]
    marked = f'{before}\x00{inside}\x01{after}'
    for secret in SECRETS:
        marked = secret.sub(lambda m: m[1] + '***' + ''.join(c for c in m[0][len(m[1]):] if c in '\x00\x01'), marked)
    marked = marked[marked.find('\x00') + 1:]
    return ' '.join(marked.split('\x01')[0].split())


def search_stream(chunks, term: Term, deadline: float) -> tuple[str, str] | None:
    """Erste Stelle mit dem ganzen Begriff, sonst die engste mit Name und Version; liest nur bis zum ganzen Begriff."""
    decoder = codecs.getincrementaldecoder('utf-8')('replace')
    tail, near, width = '', None, NEAR_CHARS + 1
    for chunk in chunks:
        if time.monotonic() > deadline:
            raise TimeoutError
        text = tail + decoder.decode(chunk)
        if hit := term.find(text):
            kind, start, end = hit
            # Ein Treffer am Ende des Abschnitts kann im naechsten weitergehen (1.2 statt 1.2.2)
            if kind == 'whole' and end < len(text) - CONTEXT:
                return kind, passage(text, start, end)
            if kind == 'near' and end - start < width:
                near, width = passage(text, start, end), end - start
        tail = text[-OVERLAP:]
    if (hit := term.find(tail)) and hit[0] == 'whole':
        return 'whole', passage(tail, hit[1], hit[2])
    return ('near', near) if near else None


def day(timestamp: int | None) -> str | None:
    return datetime.datetime.fromtimestamp(timestamp / 1000, ZONE).strftime('%d.%m.%Y') if timestamp else None


def _jobs(client) -> list[dict]:
    """Alle Jobs aller Ordner mit ihrem neuesten Build."""
    query = 'jobs[name,url,lastBuild[number,timestamp,url]]'
    for _ in range(FOLDER_DEPTH):
        query = f'jobs[name,url,lastBuild[number,timestamp,url],{query}]'
    data = client.request('GET', 'api/json', params={'tree': query}, crumb=False).json()
    found: list[dict] = []

    def walk(items: list[dict], path: tuple[str, ...]) -> None:
        for item in items or []:
            names = (*path, item['name'])
            found.append({'fullname': '/'.join(names), 'url': item.get('url'), 'last': item.get('lastBuild')})
            walk(item.get('jobs'), names)

    walk(data.get('jobs'), ())
    return found


def _builds(client, fullname: str) -> list[dict]:
    response = client.request('GET', f'{client._job_path(fullname)}/api/json',
                              params={'tree': 'allBuilds[number,timestamp,url]{0,2000}'}, crumb=False)
    return response.json().get('allBuilds') or []


def _log_chunks(client, fullname: str, number: int):
    endpoint = rest_endpoint.BUILD_CONSOLE_OUTPUT(job_path=client._job_path(fullname), number=number)
    with client._session.get(client.endpoint_url(endpoint), timeout=client.timeout, stream=True) as response:
        response.raise_for_status()
        yield from response.iter_content(CHUNK)


def search_content(client, text: str, job: str) -> dict:
    term = Term(text)
    deadline = time.monotonic() + SECONDS
    client.timeout = max(getattr(client, 'timeout', 0) or 0, TIMEOUT)
    jobs = _jobs(client)
    if job:
        jobs = [j for j in jobs if j['fullname'].lower() == job.strip().strip('/').lower()]
        if not jobs:
            raise ValueError(f'no job {job!r}; find its full name with content false')
        logs = [(jobs[0], build) for build in _builds(client, jobs[0]['fullname'])]
    else:
        logs = [(j, j['last']) for j in jobs if j['last']]
    logs.sort(key=lambda entry: entry[1].get('timestamp') or 0, reverse=True)
    work = [(j, None) for j in jobs] + logs

    def check(entry):
        item, build = entry
        if time.monotonic() > deadline:
            return entry, None, 'time'
        try:
            if build is None:
                config = client.request('GET', rest_endpoint.ITEM_CONFIG(job_path=client._job_path(item['fullname'])),
                                        crumb=False)
                chunks = iter([config.content])
            else:
                chunks = _log_chunks(client, item['fullname'], build['number'])
            return entry, search_stream(chunks, term, deadline), None
        except TimeoutError:
            return entry, None, 'time'
        except Exception as e:  # noqa: BLE001 - ein Job ohne Zugriff soll die anderen nicht abbrechen
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            return entry, None, f'HTTP {status}' if status else type(e).__name__

    with ThreadPoolExecutor(WORKERS) as pool:
        checked = list(pool.map(check, work))

    hits, not_checked = [], []
    for (item, build), hit, error in checked:
        place = {'fullname': item['fullname'], 'found_in': 'log' if build else 'configuration'}
        if build:
            place |= {'build': build['number'], 'date': day(build.get('timestamp')), 'url': build.get('url')}
        else:
            place['url'] = item['url']
        if error:
            place['place'] = place.pop('found_in')
            not_checked.append({**place, 'reason': error})
        elif hit:
            hits.append({**place, 'match': hit[0], 'passage': hit[1]})
    hits.sort(key=lambda h: h['match'] == 'near')
    result = {
        'configurations_checked': sum(1 for (_, b), _, e in checked if b is None and not e),
        'logs_checked': sum(1 for (_, b), _, e in checked if b and not e),
        'logs_searched': 'all kept builds of the job' if job else 'newest build of each job, no older builds',
        'total': len(hits), 'hits': hits[:MAX_HITS], 'not_checked_total': len(not_checked),
    }
    if not_checked:
        result['not_checked'] = not_checked[:MAX_LISTED]
    return result
